"""原用户 KEY → token-factory 主/子 KEY 身份解析（design §3.4）。

token-factory **不改代码**：Console 用 auto 渠道写入 ``X-RoutePilot-Authorization``
的用户原 ``Authorization`` 值主动解析身份，
只用 token-factory master 现有两个管理面接口：

* ``GET /api/v1/api-gateway/token/``：顶层 KEY 分页列表，子 KEY 内嵌在
  ``sub_tokens``（复用 ``routes_token_factory.token_catalog`` 的 60s 目录缓存）；
* ``POST /api/v1/api-gateway/token/{id}/key``：按 ID 取完整 key（复用
  ``routes_token_factory.token_key``）。该接口返回的是**不带** ``sk-`` 前缀的
  存储值，而客户端凭据一律是 ``sk-<key>``；两侧比对前必须去掉这一可选前缀
  （见 :func:`normalize_key`），否则所有请求都会静默落默认图。

**不使用** ``GET /token/search?token=``：该接口是 LIKE 匹配且把 key 放进 URL
查询串，会进入网关访问日志。

解析流程（仅内部执行入口）：

1. 从调用方选出的凭据值（内部入口的 ``X-RoutePilot-Authorization``）提取
   Bearer key；缺失 → 不解析身份（``None``）。
2. 经 ``CoreClient.admin_json("GET", "/trees")`` 读取「已启用且绑定了
   ``root_token_id``」的图集合（15s 缓存）。集合为空 → 直接默认图，**零**
   token-factory 调用。
3. ``sha256(规范化 key)`` 查进程内身份缓存（60s）；命中即用。
4. 未命中：以绑定 root 集合为候选，从目录缓存取各 root 及其 sub_tokens 的
   ``(id, parent_id, name)``，并发按 ID 取 key，得到值后立即转 hash 比对；
   明文 key 只存活于局部变量。
5. 主 KEY 命中 → root 是它自己；子 KEY 命中 → root 取该行 ``parent_id``；
   都未命中 → 未绑定 KEY（``None``，调用方走默认图）。
6. 存在绑定图但 token-factory 未配置/不可达 → 抛 ``TokenFactoryError``
   （路由层 503 fail closed，不静默落到默认图）；失败后 10s 退避避免重试风暴。
   明确的「未绑定」结果单独缓存 10 秒（最多 1024 项、按插入顺序淘汰），避免
   未绑定 KEY 每个请求都重新扫一遍令牌目录。

边界：缓存键是 SHA-256 摘要，缓存值只有 ``{token_id, root_id, token_name}``；
明文 key 不出现在应用日志、决策事件、两种日志后端或任何缓存里。
"""
from __future__ import annotations

import asyncio
import hashlib
import time
from dataclasses import dataclass

import httpx
from fastapi import Request

from router.api.routes_token_factory import (
    MODEL_CONCURRENCY,
    TokenFactoryError,
    token_catalog,
    token_key,
)

#: 身份缓存 TTL：命中后 60s 内同一 key 不再调用 token-factory。
IDENTITY_CACHE_TTL_SECONDS = 60.0
#: 「已启用且绑定了 root」的图集合缓存：数据面热路径不每次读内核文档。
BOUND_ROOTS_CACHE_TTL_SECONDS = 15.0
#: 「未绑定 KEY」的短 TTL 负缓存：目录命中但没有任何 key 匹配时缓存 10 秒，
#: 避免未绑定 KEY 每个请求都重新扫一遍令牌目录（调用放大）。
IDENTITY_MISS_CACHE_TTL_SECONDS = 10.0
#: 负缓存的容量上限：超出后按插入顺序淘汰最旧条目（有界内存）。
IDENTITY_MISS_CACHE_MAX_ENTRIES = 1024
#: token-factory 故障后的负缓存窗口（秒）：避免每个请求都付一次超时。
IDENTITY_FAILURE_BACKOFF_SECONDS = 10.0

@dataclass(frozen=True)
class TokenIdentity:
    """一次成功解析的身份；``token_name`` 是 **root** 的展示名。"""

    token_id: int
    root_id: int
    token_name: str = ""


#: OpenAI 兼容客户端凭据前缀：token-factory 的存储 key **不含**它（管理面
#: ``/token/{id}/key`` 直接返回原值），而客户端发送的 ``Authorization`` 一律是
#: ``sk-<key>``；token-factory 校验时自己也先 ``TrimPrefix(token, "sk-")``。
KEY_PREFIX = "sk-"


def normalize_key(authorization: str) -> str:
    """把 ``Authorization`` 值规范化成纯 key。

    规范化两步：大小写不敏感地去掉 ``Bearer`` 前缀；再去掉可选的 ``sk-``
    前缀。两侧（入站 header 与 token-factory 返回的 key）必须用同一规则，
    否则 ``Bearer x`` / ``sk-x`` 与 ``x`` 会被当成三个不同的 key——真实现网
    的 token-factory 返回裸 key、客户端发送 ``sk-<key>``，两侧不归一会让
    身份解析永远未命中，所有请求静默落到默认图。
    """
    value = (authorization or "").strip()
    parts = value.split(None, 1)
    if parts and parts[0].casefold() == "bearer":
        value = parts[1].strip() if len(parts) > 1 else ""
    if value.startswith(KEY_PREFIX):
        value = value[len(KEY_PREFIX):]
    return value


def key_digest(key: str) -> str:
    """缓存键：只保留 SHA-256 摘要，明文 key 不进任何缓存。"""
    return hashlib.sha256(key.encode("utf-8")).hexdigest()


def _record_failure(state) -> None:
    state.token_identity_failed_until = (
        time.monotonic() + IDENTITY_FAILURE_BACKOFF_SECONDS)


def _bound_roots_from_trees(body) -> frozenset[int]:
    """从内核 ``/trees`` 响应提取「已启用且绑定 root」的 root 集合。"""
    trees = body.get("trees") if isinstance(body, dict) else None
    roots: set[int] = set()
    for item in trees if isinstance(trees, list) else ():
        if not isinstance(item, dict) or not item.get("enabled"):
            continue
        root_token_id = item.get("root_token_id")
        if isinstance(root_token_id, int) and not isinstance(root_token_id, bool) \
                and root_token_id > 0:
            roots.add(root_token_id)
    return frozenset(roots)


async def bound_root_ids(request: Request) -> frozenset[int]:
    """当前文档里「已启用且绑定 root」的 root 集合（15s 缓存）。

    内核不可达/回答异常抛 ``TokenFactoryError('core_unavailable')``：调用方
    随后本来就会因内核不可用失败，但这里先失败关闭，绝不把「读不到绑定集合」
    当成「没有绑定图」而静默走默认图。
    """
    cache = request.app.state.bound_roots_cache
    hit = cache.get("roots")
    if hit and time.monotonic() - hit[0] < BOUND_ROOTS_CACHE_TTL_SECONDS:
        return hit[1]
    try:
        status, body = await request.app.state.core.admin_json("GET", "/trees")
    except httpx.HTTPError as exc:
        raise TokenFactoryError(
            "core_unavailable", f"{type(exc).__name__}") from exc
    if status != 200 or not isinstance(body, dict):
        raise TokenFactoryError("core_unavailable", "kernel tree list unavailable")
    roots = _bound_roots_from_trees(body)
    cache["roots"] = (time.monotonic(), roots)
    return roots


async def _resolve_by_catalog(request: Request, settings, digest: str,
                              roots: frozenset[int]) -> TokenIdentity | None:
    """Resolve one batch and cache every non-secret identity it proves."""
    tokens = await token_catalog(request)
    if not tokens:
        return None
    candidates = [
        item for item in tokens
        if isinstance(item.get("id"), int)
        and (item["id"] in roots or item.get("parent_id") in roots)
    ]
    if not candidates:
        return None
    names = {
        item["id"]: item.get("name")
        for item in tokens if isinstance(item.get("id"), int)
    }
    enabled_roots = {
        item["id"] for item in tokens
        if isinstance(item.get("id"), int) and not item.get("parent_id")
    }
    semaphore = asyncio.Semaphore(MODEL_CONCURRENCY)

    async def matches(item: dict) -> tuple[dict, str] | None:
        async with semaphore:
            try:
                raw = await token_key(request, settings, item["id"])
            except TokenFactoryError as exc:
                if exc.code == "token_not_found":
                    return None
                raise
        return item, key_digest(normalize_key(raw))

    results = await asyncio.gather(
        *(matches(item) for item in candidates), return_exceptions=True)
    for result in results:
        if isinstance(result, BaseException):
            raise result

    identities: dict[str, TokenIdentity] = {}
    resolved_at = time.monotonic()
    for result in results:
        if result is None:
            continue
        item, candidate_digest = result
        token_id = item["id"]
        parent_id = item.get("parent_id")
        root_id = parent_id if isinstance(parent_id, int) and parent_id else token_id
        if root_id not in enabled_roots:
            continue
        name = names.get(root_id)
        identity = TokenIdentity(
            token_id=token_id, root_id=root_id,
            token_name=name if isinstance(name, str) else "")
        identities[candidate_digest] = identity
        request.app.state.token_identity_cache[candidate_digest] = (
            resolved_at, identity)
        request.app.state.token_identity_miss_cache.pop(candidate_digest, None)
    return identities.get(digest)


async def _resolve_uncached(request: Request, digest: str,
                            roots: frozenset[int]) -> TokenIdentity | None:
    state = request.app.state
    now = time.monotonic()
    hit = state.token_identity_cache.get(digest)
    if hit and now - hit[0] < IDENTITY_CACHE_TTL_SECONDS:
        return hit[1]
    misses = state.token_identity_miss_cache
    miss_at = misses.get(digest)
    if miss_at is not None:
        if now - miss_at < IDENTITY_MISS_CACHE_TTL_SECONDS:
            return None
        del misses[digest]
    if now < getattr(state, "token_identity_failed_until", 0.0):
        raise TokenFactoryError("token_factory_unavailable")
    settings = state.settings
    if not settings.token_factory_base_url or not settings.token_factory_admin_token:
        _record_failure(state)
        raise TokenFactoryError("token_factory_not_configured")
    try:
        identity = await _resolve_by_catalog(request, settings, digest, roots)
    except TokenFactoryError:
        _record_failure(state)
        raise
    if identity is None:
        if len(misses) >= IDENTITY_MISS_CACHE_MAX_ENTRIES:
            del misses[next(iter(misses))]
        misses[digest] = time.monotonic()
    else:
        state.token_identity_cache[digest] = (time.monotonic(), identity)
        misses.pop(digest, None)
    return identity


async def resolve_request_identity(request: Request,
                                   authorization: str) -> TokenIdentity | None:
    """Resolve a credential, sharing cold work only by its SHA-256 digest."""
    key = normalize_key(authorization)
    if not key:
        return None
    roots = await bound_root_ids(request)
    if not roots:
        return None
    state = request.app.state
    now = time.monotonic()
    digest = key_digest(key)
    hit = state.token_identity_cache.get(digest)
    if hit and now - hit[0] < IDENTITY_CACHE_TTL_SECONDS:
        return hit[1]
    miss_at = state.token_identity_miss_cache.get(digest)
    if miss_at is not None and now - miss_at < IDENTITY_MISS_CACHE_TTL_SECONDS:
        return None

    inflight = state.token_identity_inflight
    task = inflight.get(digest)
    if task is None:
        task = asyncio.create_task(_resolve_uncached(request, digest, roots))
        inflight[digest] = task
    try:
        return await asyncio.shield(task)
    finally:
        if task.done() and inflight.get(digest) is task:
            del inflight[digest]
