"""外围启用/换绑/保存校验：root 资格 + 画布模型 + JEV 凭据（spec §4.2/§7.2）。

root/画布模型的校验只能在持凭据的外围管理面做（内核不查 token-factory 目录）；
JEV 校验则同时存在于两侧：外围在这里先拦（给控制台一套 Issue 信封），内核在
启用/发布时按托管目录再校验一次并 fail-closed。``routes_core_proxy`` 在转发
enable / root-token / 已启用保存之前调用本模块，``routes_jev`` 在转发目录写/
试连之前调用 :func:`guard_jev_service`。

两类校验彼此独立，绝不互相替代：

* **root**：画布 ``root_token_id`` 必须是主 KEY、具备 ``auto``、且画布引用的
  模型都在它的 openai 模型集合里（原有行为不变）；
* **JEV**：画布/表单的 ``jev.id`` 必须能在 Core 托管目录里找到，表单的
  ``token_id`` 必须存在且启用了 ``systemone`` 模型集合里的所选模型。子 KEY 用
  自身 ID（不映射主 KEY），也不要求 ``auto``。

边界规则：

* 失败使用与内核一致的 Issue 信封（``detail`` 为 Issue 数组，复用
  ``issue_presenter``），控制台只有一套 Issue 渲染；
* TF 未配置 → **root/画布模型**校验跳过（允许启用，前端 banner 提示「模型校验
  跳过」）；但目录写/试连直接 503 ``token_factory_not_configured``，且画布声明了
  JEV 时启用也 503——Core 取不到 Key 就没有可发布的快照；
* TF 已配置但不可达 → 503 ``token_factory_unavailable``（fail closed）；
* 目录是预过滤的（只含启用/未过期），所以禁用/过期表现为
  ``root_token_not_found``（spec §7.2 步骤 1 的既定取舍）；
* 目录缓存 60s 而选择器端点不缓存：缓存里找不到 root 时作废并重拉一次
  （只读、不改共享列表），仍找不到才判定 ``root_token_not_found``；重拉
  失败同样 fail closed（503），不允许用旧缓存"证明"不存在；
* 校验前经代理 GET 内核当前文档（外围没有图仓储）；取图 → 校验 → 转发
  不是原子的，管理面操作频率低，接受该窗口，不加锁。
"""
from __future__ import annotations

import logging
from urllib.parse import quote

import httpx
from fastapi import Request
from fastapi.responses import JSONResponse

from router.api.issue_presenter import issues_payload
from router.api.routes_token_factory import (
    TokenFactoryError,
    _token_models_auto,
    token_catalog,
)
from router.routing.graph.validate import Issue


JEV_MODEL_ENDPOINT = "systemone"


def _issues_response(issues: list[Issue], status: int = 422) -> JSONResponse:
    return JSONResponse(status_code=status,
                        content={"detail": issues_payload(issues)})


def _tf_configured(request: Request) -> bool:
    settings = request.app.state.settings
    return bool(settings.token_factory_base_url and
                settings.token_factory_admin_token)


def referenced_models(tree_payload: dict) -> dict[str, str]:
    """画布引用的模型：``逻辑模型 id -> 实际发往上游的模型名``。

    token-factory 的 ``/v1/models`` 返回的是**上游**模型名；图文档里的 ``id``
    是逻辑模型名（响应 ``x-sr-model``、账本、排障都用它），真正发给 provider
    的是 ``backends.models[].upstream``。权限校验必须比对 upstream，否则
    「逻辑名 → 物理上游」的图（如 cd-models 的 13 个数据集模型名）会被误报
    ``model_not_allowed``。缺少 ``upstream`` 的条目回退到 id（旧文档/直连模型）。

    **不含 JEV 服务模型**：``jev.model`` 是独立服务，不要求出现在 root 的
    ``/v1/models`` 里（spec §7.2 步骤 4，漏了会启用误报）。

    画布可能来自**未经验证的请求体**（已启用保存）：结构非法时返回能识别的
    部分而不是抛异常，交给内核按 ``graph_parse_error`` 拒绝——外围校验不能把
    内核的 422 变成 500。
    """
    upstreams: dict[str, str] = {}
    backends = tree_payload.get("backends")
    entries = backends.get("models") if isinstance(backends, dict) else None
    for entry in entries if isinstance(entries, list) else ():
        if not isinstance(entry, dict):
            continue
        model_id = entry.get("id")
        if not isinstance(model_id, str) or not model_id:
            continue
        upstream = entry.get("upstream")
        upstreams[model_id] = (
            upstream.strip() if isinstance(upstream, str) and upstream.strip()
            else model_id)

    models: set[str] = set(upstreams)
    root = tree_payload.get("root")
    nodes = root.get("nodes") if isinstance(root, dict) else None
    for node in nodes if isinstance(nodes, list) else ():
        if not isinstance(node, dict) or node.get("type") != "target":
            continue
        slots = node.get("models")
        for slot in slots if isinstance(slots, list) else ():
            if isinstance(slot, dict) and isinstance(slot.get("model"), str):
                models.add(slot["model"])
    return {model: upstreams.get(model, model) for model in models}


logger = logging.getLogger(__name__)


class _GuardUnavailable(Exception):
    """TF 已配置但不可达：fail closed（503），不转发写操作。"""

    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


async def _catalog_tokens(request: Request) -> list[dict] | None:
    """取令牌目录；TF 调用失败包装成 ``_GuardUnavailable``（fail closed）。"""
    try:
        return await token_catalog(request)
    except TokenFactoryError as exc:
        raise _GuardUnavailable(exc.code) from exc


def _find_root(tokens: list[dict] | None, root_token_id: int) -> dict | None:
    return next((item for item in tokens or () if item.get("id") == root_token_id),
                None)


async def validate_root_binding(request: Request, tree_payload: dict,
                                root_token_id: int) -> list[Issue]:
    """root 资格 + 模型校验（spec §7.2 步骤 1-4）；TF 未配置返回空。"""
    if not _tf_configured(request) or not root_token_id:
        return []
    settings = request.app.state.settings
    tokens = await _catalog_tokens(request)
    if tokens is None:  # 双保险：_tf_configured 已挡，正常到不了这里
        return []
    row = _find_root(tokens, root_token_id)
    if row is None:
        # 目录缓存 60s，而令牌选择器端点不缓存：TF 里刚建的 main KEY 会出现在
        # 选择器里、却在这份缓存里缺席（反之刚删除的 root 也能残留 60s）。
        # 缓存 miss 是「可能过期」而不是「确定不存在」：先作废目录缓存并重拉
        # 一次（只读消费，不修改共享列表），仍缺席才判定 root 不可用。
        request.app.state.token_catalog_cache.pop("tokens", None)
        tokens = await _catalog_tokens(request)
        row = _find_root(tokens, root_token_id)
    if row is None:
        # 目录是预过滤的（只含启用/未过期）：禁用/过期/已删除都落在这一档。
        # 先查目录再取 /v1/models：已删除的 root 不会因 TF key 端点 404 变成 503。
        return [Issue("root_token_not_found",
                      params={"root_token_id": root_token_id})]
    if row.get("parent_id") or row.get("token_type") == 4:
        return [Issue("root_token_is_sub",
                      params={"root_token_id": root_token_id})]
    try:
        models, has_auto = await _token_models_auto(
            request, settings, root_token_id)
    except TokenFactoryError as exc:
        if exc.code == "token_not_found":
            # 目录缓存（60s）与 key 端点之间的删除竞态：TF 明确回答「不存在」
            # 是确定的配置错误 → 422，而不是把确定事实包装成 TF 不可用 503。
            return [Issue("root_token_not_found",
                          params={"root_token_id": root_token_id})]
        raise _GuardUnavailable(exc.code) from exc
    if not has_auto:
        return [Issue("root_token_no_auto",
                      params={"root_token_id": root_token_id})]
    issues: list[Issue] = []
    allowed = set(models)
    for model, upstream in sorted(referenced_models(tree_payload).items()):
        if upstream in allowed:
            continue
        params = {"root_token_id": root_token_id, "model": model}
        if upstream != model:
            params["upstream"] = upstream
        issues.append(Issue("model_not_allowed", params=params))
    return issues


async def guard_jev_service(request: Request, service) -> JSONResponse | None:
    """校验表单/画布的 JEV 凭据与模型（spec §4.2）；通过返回 ``None``。

    ``service`` 是携带 ``token_id`` 与 ``model`` 的非密钥对象（目录行或画布内的
    v7 快照）。TF 未配置时 fail closed（503，没有手工 ID 降级）；令牌不可用或
    模型不在该令牌的 SystemOne 集合里返回双语 Issue 数组，形状与其它 422 一致。
    """
    if not _tf_configured(request):
        return JSONResponse(
            status_code=503, content={"detail": "token_factory_not_configured"})
    if not isinstance(service, dict):
        # 形状非法交给内核的严格 DTO（422）；守卫不猜字段。
        return None
    token_id = service.get("token_id")
    model = service.get("model")
    if isinstance(token_id, bool) or not isinstance(token_id, int) \
            or not 1 <= token_id <= 2 ** 31 - 1:
        return _issues_response([Issue(
            "jev_token_not_found", params={"token_id": token_id})])
    settings = request.app.state.settings
    try:
        tokens = await token_catalog(request)
        row = _find_root(tokens, token_id)
        if row is None:
            # 目录缓存 60s 而选择器端点不缓存：先作废重拉一次再判定不存在。
            request.app.state.token_catalog_cache.pop("tokens", None)
            tokens = await token_catalog(request)
            row = _find_root(tokens, token_id)
        if row is None:
            return _issues_response([Issue(
                "jev_token_not_found", params={"token_id": token_id})])
        # JEV 不要求 auto 权限：只要该 KEY 的 SystemOne 模型集合包含所选模型。
        models, _has_auto = await _token_models_auto(
            request, settings, token_id, endpoint=JEV_MODEL_ENDPOINT)
    except TokenFactoryError as exc:
        if exc.code == "token_not_found":
            return _issues_response([Issue(
                "jev_token_not_found", params={"token_id": token_id})])
        return JSONResponse(status_code=503, content={"detail": exc.code})
    if not isinstance(model, str) or model not in models:
        return _issues_response([Issue("jev_model_not_allowed", params={
            "token_id": token_id, "model": model})])
    return None


async def validate_tree_jev(request: Request, tree_payload) -> JSONResponse | None:
    """按 Core 的托管目录校验画布声明的 ``jev.id``（及其模型）。

    声明为空 → 不校验；服务不在目录 → 422 ``unknown_jev_service``；服务存在时
    用「目录里的凭据/地址」+「画布里的模型」做一次完整 JEV 守卫，因此换模型也
    必须重新满足 SystemOne 集合。TF 未配置时 JEV 仍 fail closed（503）。
    """
    declared = tree_payload.get("jev") if isinstance(tree_payload, dict) else None
    if declared is None:
        return None
    if not isinstance(declared, dict):
        return None  # 形状非法交给内核 graph_parse_error
    service_id = declared.get("id")
    if not isinstance(service_id, str) or not service_id:
        # 缺 id 的快照是图解析错误，交给内核 422 graph_parse_error。
        return None
    if not _tf_configured(request):
        # 没有 token-factory 就没有 Key 来源：JEV 守卫 fail closed（不读目录、
        # 也不做「没有服务就算通过」的降级）。
        return JSONResponse(
            status_code=503, content={"detail": "token_factory_not_configured"})
    try:
        status, body = await request.app.state.core.admin_json(
            "GET", "/jev-services", None)
    except httpx.HTTPError:
        return JSONResponse(status_code=503, content={"detail": "core_unavailable"})
    if status != 200 or not isinstance(body, dict):
        return JSONResponse(status_code=503, content={"detail": "core_unavailable"})
    row = next((item for item in (body.get("services") or ())
                if isinstance(item, dict) and item.get("id") == service_id), None)
    if row is None:
        return _issues_response([Issue(
            "unknown_jev_service", params={"id": service_id})])
    effective = {**row, "model": declared.get("model")}
    return await guard_jev_service(request, effective)


async def _current_tree(request: Request, tree_id: str) -> tuple[int, dict | None]:
    """经代理 GET 内核当前文档；外围没有图仓储（spec §7.2 数据来源）。"""
    status, body = await request.app.state.core.admin_json(
        "GET", "/trees/" + quote(tree_id, safe=""), None)
    tree = body.get("tree") if isinstance(body, dict) else None
    return status, tree if isinstance(tree, dict) else None


async def _guarded(request: Request, tree_id: str, *,
                   root_token_id: int, tree_payload: dict) -> JSONResponse | None:
    try:
        issues = await validate_root_binding(request, tree_payload, root_token_id)
    except _GuardUnavailable as exc:
        # fail closed（spec §7.2）：TF 已配置但调用失败 → 503，码原样透出
        # （unavailable / auth_failed / bad_response / pagination_limit）。
        # 两个 TF 助手都把 transport 错误包成 TokenFactoryError，所以这里
        # 不需要额外的 httpx 分支。
        logger.warning("root token guard failed closed: %s (tree=%s root=%s)",
                       exc.code, tree_id, root_token_id)
        return JSONResponse(status_code=503, content={"detail": exc.code})
    if issues:
        return _issues_response(issues)
    return None


async def guard_enable(request: Request, tree_id: str) -> tuple[JSONResponse | None, str | None]:
    """Validate one document and return its hash as the lifecycle write precondition."""
    try:
        status, tree = await _current_tree(request, tree_id)
    except httpx.HTTPError:
        return JSONResponse(status_code=503, content={"detail": "core_unavailable"}), None
    if status != 200 or tree is None:
        return None, None  # 内核 404/错误由转发原样透传，不在这里重复呈现
    if _tf_configured(request):
        guard = await _guarded(
            request, tree_id,
            root_token_id=int(tree.get("root_token_id") or 0),
            tree_payload=tree)
        if guard is not None:
            return guard, None
    else:
        logger.warning("TF unconfigured: enable root guard skipped (tree=%s)", tree_id)
    guard = await validate_tree_jev(request, tree)
    if guard is not None:
        return guard, None
    document_sha256 = tree.get("document_sha256")
    return None, document_sha256 if isinstance(document_sha256, str) else None


async def guard_root_token_update(request: Request, tree_id: str,
                                  payload: dict | None) -> JSONResponse | None:
    """换绑前校验：新 root 来自请求体，画布来自当前文档（spec §7.2 数据来源）。

    启用图的换绑同时校验**继承的 JEV**：换主 KEY 不会换决策服务，但那张图马上
    就要参与发布，继承的决策服务同样必须拿得到 Key（JEV 校验不因 TF 未配置而降级）。
    """
    if not isinstance(payload, dict):
        return None
    root_token_id = payload.get("root_token_id")
    if not isinstance(root_token_id, int) or isinstance(root_token_id, bool):
        return None  # 类型非法交给内核 422 graph_parse_error
    if not root_token_id:
        return None  # 清空绑定：启用图由内核 root_token_id_required 拒绝
    tree = await _stored_tree(request, tree_id)
    if not tree or not tree.get("enabled"):
        return None  # 停用草稿的换绑不调 TF
    if _tf_configured(request):
        guard = await _guarded(request, tree_id, root_token_id=root_token_id,
                               tree_payload=tree)
        if guard is not None:
            return guard
    else:
        logger.warning(
            "TF unconfigured: root-token rebind guard skipped (tree=%s)", tree_id)
    return await validate_tree_jev(request, tree)


async def guard_tree_update(request: Request, tree_id: str,
                            payload: dict | None) -> JSONResponse | None:
    """已启用保存的校验：按内核 patch 语义合并「请求体 + 已存文档」后校验。

    ``PUT /trees/{id}`` 是部分更新：请求体省略的字段继承已存文档。因此有效
    root、有效画布与有效 JEV 都按「请求体优先、否则已存文档」合成后再校验——
    只换绑、只换画布、只换运行目录、只换决策服务以及纯元数据保存都不会绕过
    校验。判据是「这张图当前是否启用」，不是「补丁是否提到 root」：只要对已
    启用图的任何 PUT，就必须 GET 当前文档并校验有效运行字段。
    """
    if not isinstance(payload, dict):
        return None
    tree = await _stored_tree(request, tree_id)
    if not tree or not tree.get("enabled"):
        return None  # 停用草稿保存不调 TF
    merged_jev = (payload["jev"] if "jev" in payload else tree.get("jev"))
    if _tf_configured(request):
        has_explicit_root = "root_token_id" in payload
        explicit_root = payload.get("root_token_id") if has_explicit_root else None
        if has_explicit_root and (not isinstance(explicit_root, int)
                                  or isinstance(explicit_root, bool)):
            return None  # 类型非法交给内核 422 graph_parse_error
        effective_root = explicit_root if has_explicit_root \
            else tree.get("root_token_id")
        if isinstance(effective_root, int) and not isinstance(effective_root, bool) \
                and effective_root:
            document = {
                "root": payload["root"] if "root" in payload else tree.get("root"),
                "backends": (payload["backends"] if "backends" in payload
                             else tree.get("backends")),
            }
            guard = await _guarded(request, tree_id, root_token_id=effective_root,
                                   tree_payload=document)
            if guard is not None:
                return guard
    else:
        logger.warning(
            "TF unconfigured: enabled-save root guard skipped (tree=%s)", tree_id)
    return await validate_tree_jev(request, {"jev": merged_jev})


async def _stored_tree(request: Request, tree_id: str):
    """尽力读取内核当前文档；读不到返回空 dict（校验随之跳过）。"""
    try:
        status, tree = await _current_tree(request, tree_id)
    except httpx.HTTPError:
        return {}
    return tree if status == 200 and isinstance(tree, dict) else {}
