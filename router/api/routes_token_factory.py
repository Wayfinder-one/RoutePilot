"""token-factory 令牌目录代理：列表与令牌可用模型（只读，凭据不出进程）。

边界（设计 §7）：

- token-factory 管理员凭据只从 Settings（环境变量/Secret）读取；令牌明文 key
  只在一次请求的局部变量里存活：不写 SQLite、不进日志、不回显、不缓存 key。
- 模型按令牌缓存 30 秒、令牌目录缓存 60 秒（均 ``time.monotonic``）；缓存里
  只有模型名/``auto`` 可见性与不含 key 的目录行，从未有过明文 key。
- 令牌列表端点本身不缓存；``token_catalog`` 是给外围只读消费（root 名称解析、
  启用/换绑资格校验）的 60 秒缓存包装。
- 单令牌失败不拖垮整批：``failures`` 收集错误，前端据此阻止「应用并清空」。
- 浏览器只访问本模块的两个只读端点，永远接触不到管理员凭据或明文令牌 key。
- 管理面请求带 ``Authorization: Bearer <access token>``；该 fork 还要求
  ``New-Api-User: <用户ID>``（``ROUTER_TOKEN_FACTORY_ADMIN_USER_ID``），否则 401。
"""
from __future__ import annotations

import asyncio
import time

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

router = APIRouter()

#: 一次请求最多解析的令牌数：控制台一次应用不会超过这个数，超限直接 422。
MAX_TOKEN_IDS_PER_REQUEST = 50
#: 令牌列表翻页上限（token-factory 的 page_size 上限是 100）。
MAX_TOKEN_PAGES = 20
PAGE_SIZE = 100
#: 令牌模型内存缓存 TTL；key 永不缓存。
MODEL_CACHE_TTL_SECONDS = 30.0
MODEL_CONCURRENCY = 8
#: 令牌目录缓存 TTL（root 名称解析 + 启用/换绑资格校验共用；不缓存 key）。
CATALOG_CACHE_TTL_SECONDS = 60.0


class TokenFactoryError(Exception):
    """token-factory 调用失败：``code`` 是稳定的机器可读错误码。"""

    def __init__(self, code: str, message: str = ""):
        super().__init__(message or code)
        self.code = code
        self.message = message or code


def _settings(request: Request):
    settings = request.app.state.settings
    if not settings.token_factory_base_url or not settings.token_factory_admin_token:
        raise TokenFactoryError("token_factory_not_configured")
    return settings


def _admin_headers(settings) -> dict[str, str]:
    """管理面请求头：Bearer access token + （可选的）``New-Api-User``。

    该 token-factory fork 的 ``UserAuth`` 用 access token 鉴权时要求同时声明
    令牌所属用户 ID（``New-Api-User``），否则 401；老部署不需要该头，因此只在
    配置了用户 ID 时发送。
    """
    headers = {"Authorization": f"Bearer {settings.token_factory_admin_token}"}
    if settings.token_factory_admin_user_id:
        headers["New-Api-User"] = str(settings.token_factory_admin_user_id)
    return headers


def _error(exc: TokenFactoryError, status: int) -> JSONResponse:
    return JSONResponse(status_code=status, content={"detail": exc.code})


ENDPOINT_OPENAI = "openai"
ENDPOINT_SYSTEMONE = "systemone"
MODEL_ENDPOINTS = frozenset({ENDPOINT_OPENAI, ENDPOINT_SYSTEMONE})


def _model_allowed(item: dict, endpoint: str = ENDPOINT_OPENAI) -> bool:
    """过滤：丢弃 ``auto``（防递归）与明确不支持该 endpoint 的模型；字段缺失保留。

    ``endpoint`` 缺省 ``openai``：决策图（root 主 KEY）的既有行为不变；JEV 页面
    显式传 ``systemone``，只保留该 Key 声明支持 SystemOne 的模型。
    """
    if item.get("id") == "auto":
        return False
    endpoints = item.get("supported_endpoint_types")
    if isinstance(endpoints, list) and endpoints and endpoint not in endpoints:
        return False
    return True


async def _list_tokens(request: Request, settings) -> list[dict]:
    """翻页拉取全部令牌（含子 KEY），只保留启用且未过期的条目。

    翻页完成条件只累计每页**顶层** KEY 数与 ``total`` 比较：token-factory 的
    ``GetAllTokens`` 用 ``CountMainUserTokens`` 作为 ``total``，只数顶层行；
    ``sub_tokens`` 只是顶层行的内嵌数据，展平后会让「已收条数」超过 ``total``。
    用展平条数判断会在第一页就提前停止，漏掉后面所有主 KEY。
    """
    base = settings.token_factory_base_url.rstrip("/")
    headers = _admin_headers(settings)
    out: list[dict] = []
    total = None
    top_level_count = 0
    for page in range(1, MAX_TOKEN_PAGES + 1):
        try:
            response = await request.app.state.http.get(
                f"{base}/api/v1/api-gateway/token/",
                params={"p": page, "page_size": PAGE_SIZE},
                headers=headers,
                timeout=settings.token_factory_timeout_seconds)
        except Exception as exc:  # httpx transport error (import kept local)
            raise TokenFactoryError(
                "token_factory_unavailable", f"{type(exc).__name__}") from exc
        if response.status_code in (401, 403):
            raise TokenFactoryError("token_factory_auth_failed")
        if response.status_code >= 400:
            raise TokenFactoryError(
                "token_factory_bad_response",
                f"token list HTTP {response.status_code}")
        try:
            payload = response.json()
        except ValueError:
            raise TokenFactoryError("token_factory_bad_response") from None
        data = payload.get("data") if isinstance(payload, dict) else None
        if not isinstance(data, dict):
            raise TokenFactoryError("token_factory_bad_response")
        items = data.get("items")
        if items is None:
            items = []
        if not isinstance(items, list):
            raise TokenFactoryError("token_factory_bad_response")
        if total is None:
            try:
                total = int(data.get("total") or 0)
            except (TypeError, ValueError):
                # 畸形 total 不能逃逸成 500：契约是 fail closed 的 TF 错误。
                raise TokenFactoryError("token_factory_bad_response") from None
        if not items:
            if total and top_level_count < total:
                # 上游声称还有数据却返回空页：翻页契约被破坏，不能静默截断。
                raise TokenFactoryError("token_factory_bad_response")
            break
        for item in items:
            if not isinstance(item, dict):
                continue
            top_level_count += 1
            out.append(item)
            for sub in item.get("sub_tokens") or []:
                if isinstance(sub, dict):
                    out.append(sub)
        if total and top_level_count >= total:
            break
    else:
        raise TokenFactoryError("token_factory_pagination_limit")
    now = time.time()
    return [item for item in out
            if item.get("status") == 1
            and (item.get("expired_time") in (-1, None)
                 or item["expired_time"] > now)]


#: 目录缓存/消费方永远不应看到的密钥字段：上游列表行若意外带明文也要剔除。
_SECRET_ROW_FIELDS = frozenset({"key", "api_key"})


def _strip_secret_fields(value):
    """递归复制目录数据并剔除密钥字段（含嵌套的 ``sub_tokens`` 行）。

    ``_list_tokens`` 原样转发上游行；缓存前必须做非密钥投影：即使上游将来
    把明文 ``key`` 放回列表响应，也只会被本函数丢弃，不进 60 秒目录缓存，
    更不会到消费方（root 名称解析 / 资格校验）手里。
    """
    if isinstance(value, dict):
        return {name: _strip_secret_fields(item)
                for name, item in value.items()
                if name not in _SECRET_ROW_FIELDS}
    if isinstance(value, list):
        return [_strip_secret_fields(item) for item in value]
    return value


async def token_catalog(request: Request) -> list[dict] | None:
    """全部启用令牌的扁平目录（含子 KEY）；未配置 TF 返回 ``None``。

    供两处只读消费（spec §5.4/§7.2）：外围 root 名称解析（展示）与
    启用/换绑资格校验。缓存 60 秒；缓存的是剔除 ``key``/``api_key`` 的
    非密钥投影（上游行本身不含明文 key，这里是纵深防御）。
    TF 调用失败向上抛 ``TokenFactoryError``，由调用方决定呈现。
    """
    settings = request.app.state.settings
    if not settings.token_factory_base_url or not settings.token_factory_admin_token:
        return None
    cache = request.app.state.token_catalog_cache
    hit = cache.get("tokens")
    if hit and time.monotonic() - hit[0] < CATALOG_CACHE_TTL_SECONDS:
        return hit[1]
    catalog = [_strip_secret_fields(item)
               for item in await _list_tokens(request, settings)]
    cache["tokens"] = (time.monotonic(), catalog)
    return catalog


async def token_key(request: Request, settings, token_id: int) -> str:
    """按 ID 取一个令牌的完整 key（明文只在本函数返回值里存活）。

    只读复用：令牌可用模型查询与数据面身份解析都走这里。调用方用完立即丢弃，
    不缓存、不写日志、不进异常消息。
    """
    base = settings.token_factory_base_url.rstrip("/")
    admin_headers = _admin_headers(settings)
    try:
        key_response = await request.app.state.http.post(
            f"{base}/api/v1/api-gateway/token/{token_id}/key",
            headers=admin_headers,
            timeout=settings.token_factory_timeout_seconds)
    except Exception as exc:
        raise TokenFactoryError(
            "token_factory_unavailable", f"{type(exc).__name__}") from exc
    if key_response.status_code == 404:
        raise TokenFactoryError("token_not_found")
    if key_response.status_code in (401, 403):
        raise TokenFactoryError("token_auth_failed")
    if key_response.status_code >= 400:
        raise TokenFactoryError(
            "token_key_failed", f"key HTTP {key_response.status_code}")
    try:
        payload = key_response.json()
    except ValueError:
        raise TokenFactoryError("token_key_failed") from None
    data = payload.get("data") if isinstance(payload, dict) else None
    key = data.get("key") if isinstance(data, dict) else None
    if not isinstance(key, str) or not key:
        raise TokenFactoryError("token_key_failed")
    return key


async def _token_models_auto(request: Request, settings, token_id: int,
                             endpoint: str = ENDPOINT_OPENAI
                             ) -> tuple[list[str], bool]:
    """取一个令牌的（过滤后）可用模型与 auto 可见性。

    ``auto`` 在过滤**前**捕获（spec §7.1）：过滤后的列表推不出 auto。
    缓存键必须包含 ``(token_id, endpoint)``：OpenAI 与 SystemOne 的模型集合互不
    污染（同一个 Key 在两种用途下的可用模型不同）。明文 key 只在本函数局部存活，
    用完即弃；缓存的是 (models, has_auto)。
    """
    if endpoint not in MODEL_ENDPOINTS:
        raise TokenFactoryError("invalid_token_model_endpoint")
    cache = request.app.state.token_model_cache
    cache_key = (token_id, endpoint)
    hit = cache.get(cache_key)
    if hit and time.monotonic() - hit[0] < MODEL_CACHE_TTL_SECONDS:
        return hit[1]
    base = settings.token_factory_base_url.rstrip("/")
    key = await token_key(request, settings, token_id)
    try:
        models_response = await request.app.state.http.get(
            f"{base}/v1/models",
            headers={"Authorization": f"Bearer {key}"},
            timeout=settings.token_factory_timeout_seconds)
    except Exception as exc:
        raise TokenFactoryError(
            "token_factory_unavailable", f"{type(exc).__name__}") from exc
    if models_response.status_code in (401, 403):
        raise TokenFactoryError("token_auth_failed")
    if models_response.status_code >= 400:
        raise TokenFactoryError(
            "token_models_failed", f"models HTTP {models_response.status_code}")
    try:
        payload = models_response.json()
    except ValueError:
        raise TokenFactoryError("token_models_failed") from None
    items = payload.get("data") if isinstance(payload, dict) else None
    if not isinstance(items, list):
        raise TokenFactoryError("token_models_failed")
    models: list[str] = []
    seen: set[str] = set()
    has_auto = False
    for item in items:
        if not isinstance(item, dict) or not isinstance(item.get("id"), str):
            continue
        if item["id"] == "auto":
            has_auto = True     # 捕获后仍被 _model_allowed 丢弃，两者独立。
            continue
        if not _model_allowed(item, endpoint) or item["id"] in seen:
            continue
        seen.add(item["id"])
        models.append(item["id"])
    result = (models, has_auto)
    cache[cache_key] = (time.monotonic(), result)
    return result


@router.get("/token-factory/tokens")
async def token_factory_tokens(request: Request):
    """列出 token-factory 令牌（不含 key），供控制台令牌选择器使用。

    未配置 token-factory 是**正常降级状态**而不是服务错误：返回 200 +
    ``configured: false``，控制台据此显示「未配置」提示。若这里返 503，
    一个没接 token-factory 的健康部署会持续在浏览器/监控里冒出 5xx。
    """
    settings = request.app.state.settings
    if not settings.token_factory_base_url or not settings.token_factory_admin_token:
        return {"tokens": [], "base_url": "", "configured": False}
    try:
        tokens = await _list_tokens(request, settings)
    except TokenFactoryError as exc:
        return _error(exc, 502)
    return {
        "tokens": [{
            "id": item.get("id"),
            "name": item.get("name") or "",
            # 归属用户 + 部门：同名令牌（多个 system_default）靠这两个字段区分。
            "user_id": item.get("user_id") or 0,
            "user_name": item.get("user_name") or "",
            "department": item.get("department") or "",
            "token_type": item.get("token_type"),
            "parent_id": item.get("parent_id") or 0,
            "is_system": bool(item.get("is_system")),
            "model_limits_enabled": bool(item.get("model_limits_enabled")),
            "expired_time": item.get("expired_time"),
        } for item in tokens],
        "base_url": settings.token_factory_base_url.rstrip("/"),
        "configured": True,
    }


@router.get("/token-factory/models")
async def token_factory_models(token_ids: str, request: Request,
                               endpoint: str = ENDPOINT_OPENAI,
                               refresh: bool = False):
    """批量返回令牌可用模型并集；单令牌失败收集进 ``failures`` 而不是整体失败。

    ``endpoint`` 缺省 ``openai``（决策图行为不变）；JEV 页面传 ``systemone``。
    非法值 422，不做静默回退。
    """
    if endpoint not in MODEL_ENDPOINTS:
        return JSONResponse(status_code=422, content={"detail": "invalid_endpoint"})
    raw = (token_ids or "").strip()
    ids: list[int] = []
    for part in raw.split(",") if raw else []:
        value = part.strip()
        if not value.isdigit() or not 1 <= int(value) <= 2 ** 31 - 1:
            return JSONResponse(status_code=422, content={"detail": "invalid_token_id"})
        candidate = int(value)
        if candidate not in ids:
            ids.append(candidate)
    if not ids:
        return JSONResponse(status_code=422, content={"detail": "invalid_token_id"})
    if len(ids) > MAX_TOKEN_IDS_PER_REQUEST:
        return JSONResponse(status_code=422, content={"detail": "too_many_token_ids"})
    try:
        settings = _settings(request)
    except TokenFactoryError as exc:
        return _error(exc, 503)

    async def guarded(
            token_id: int) -> tuple[int, list[str] | None, bool, dict | None]:
        try:
            if refresh:
                # 强制刷新只失效该 (令牌, endpoint) 的模型列表缓存；令牌 key 本来
                # 就不缓存，下一次 _token_models_auto 会重新取 key + /v1/models。
                request.app.state.token_model_cache.pop((token_id, endpoint), None)
            models, has_auto = await _token_models_auto(
                request, settings, token_id, endpoint)
            return token_id, models, has_auto, None
        except TokenFactoryError as exc:
            return token_id, None, False, {"token_id": token_id, "code": exc.code,
                                           "message": exc.message}

    semaphore = asyncio.Semaphore(MODEL_CONCURRENCY)

    async def bounded(token_id: int):
        async with semaphore:
            return await guarded(token_id)

    results = await asyncio.gather(*(bounded(token_id) for token_id in ids))
    failures = [failure for _, _, _, failure in results if failure]
    union: dict[str, dict] = {}
    for token_id, models, _, _ in results:
        if models is None:
            continue
        for model_id in models:
            entry = union.setdefault(
                model_id, {"id": model_id, "name": model_id, "tokens": []})
            entry["tokens"].append(token_id)
    return {
        "models": [union[key] for key in sorted(union)],
        "tokens": [{"id": token_id, "ok": models is not None, "auto": has_auto}
                   for token_id, models, has_auto, _ in results],
        "failures": failures,
    }
