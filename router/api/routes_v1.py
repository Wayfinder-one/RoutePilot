"""Peripheral data-plane entry: validate, ask the kernel, execute the model call.

RoutePilot performs **no user-request authentication** (design §3).  The two
credential channels are **explicit and never fall back to each other**
(spec §6.3/§8):

* the public ``/v1`` entry (and the admin fixed-model test chat) resolves the
  decided provider against the preserved open-source **SQLite** catalog
  (``sqlite_backend_for_decision``): the upstream credential is the stored /
  environment Provider Key, never the caller's ``Authorization`` and never the
  internal ``X-RoutePilot-Authorization``;
* the trusted internal entry (``resolve_identity=True``) reads **only** the
  ``X-RoutePilot-Authorization`` value the token-factory ``auto`` channel fills
  in, resolves the root identity from it, and restores it verbatim as the
  standard ``Authorization`` via ``backend_for_decision`` (global JSON catalog);
  it never reads or falls back to the channel's own ``Authorization``.

Auto requests ignore the request ``model``; the admin test chat
(``use_requested_model=True``) is the one deliberate fixed-model exception and
resolves a concrete model straight from the SQLite catalog without the kernel.
One executor serves both data-plane endpoints; a server-owned
``DataPlaneEndpoint`` supplies the endpoint-specific upstream path, Core
decision text, upstream body preparation and stream policy.  This module:

1. validates the request (size / JSON / endpoint body / session) and resolves
   the routing key to its **root** through token-factory identity resolution of
   the credential selected for that entry (design §3.4); the kernel only ever
   receives ``X-SR-Token-ID`` = root, so its parser/select/event code is
   unchanged,
2. posts the endpoint's single extracted text (latest user text for chat, the
   prompt for images), the requested-model fact and the endpoint's complete
   strict boolean fact vector (chat tool history; neutral for images) to the
   kernel decision endpoint (``app.state.core.decide``) — the request body and
   its history never cross that boundary and no user credential is forwarded,
3. resolves the decided provider against the entry's catalog at the endpoint's
   path (public: SQLite; internal: global JSON + the selected credential); a
   catalog that disagrees with the kernel decision is a 503
   ``execution_catalog_mismatch`` and no upstream is called,
4. rewrites the request body to the kernel's real model (plus chat-only
   reasoning support) and hands it to ``UpstreamProxy`` (chat JSON/SSE, image
   JSON with its own non-streaming timeout).  The peripheral keeps no execution
   record: the kernel already emitted the decision event.

Presentation, routing and event construction live in the kernel; the scheduling
lease is owned and released by the kernel decision endpoint, while transport and
upstream-response ownership live in ``router.upstream.proxy``.
"""
from __future__ import annotations

import base64
import json
import logging
import time
from collections.abc import Callable
from dataclasses import dataclass

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse, StreamingResponse

from router.api.data_plane_limits import MAX_BODY_BYTES
from router.api.deps import get_conn
from router.api.request_facts import extract_chat_request_facts
from router.api.routes_token_factory import TokenFactoryError
from router.api.token_identity import resolve_request_identity
from router.core_client import CoreDecisionError
from router.upstream.catalog import (
    Backend,
    InvalidUpstreamModel,
    load_backends,
)
from router.upstream.execution import (
    ExecutionCatalogMismatch,
    backend_for_decision,
    sqlite_backend_for_decision,
)
from router.upstream.proxy import (
    ProxyResult,
    ProxyStream,
    UpstreamProxy,
    prepare_upstream_request,
)
from router.upstream.runtime_keys import runtime_model_key, tree_scope

router = APIRouter()
logger = logging.getLogger(__name__)

#: SSE 决策元数据：正文首行的合法 OpenAI chunk（design §10.3.2）。
#: token-factory 的流式路径不复制 Console 的 ``x-sr-*`` 响应头，但会保留
#: ``data:`` chunk，所以决策元数据必须走正文；只改 RoutePilot 与主站。
SSE_METADATA_PREFIX = "routepilot.v1."
#: 元数据只含非密钥决策字段：凭据、请求正文、token 信息一律不进去。
SSE_METADATA_FIELDS = (
    "decision_id", "model", "logical_model", "tree_id", "tree_revision",
    "graph_selection", "selection_reason", "reasoning", "reasoning_warning",
)
#: 一次请求最多排除多少个已熔断模型（硬上限）。每个被排除的模型都必须来自
#: 一次真实决策，所以这个上限同时限制了重决策次数（design §10.3.3）。
MAX_BREAKER_REDECISIONS = 8
# 百分号编码的严格解码只信任 ``%XX`` 形式：裸 ``%`` 或截断的百分号转义都拒绝。

def _error(message: str, status_code: int) -> JSONResponse:
    return JSONResponse(status_code=status_code, content={"error": {"message": message}})


def _json_response(result: ProxyResult) -> JSONResponse:
    """Render a neutral proxy result; the JSON bytes stay Starlette's canonical ones."""
    return JSONResponse(status_code=result.status_code, content=result.content,
                        headers=result.headers)


def _last_user_text(messages: list) -> str:
    for message in reversed(messages):
        if isinstance(message, dict) and message.get("role") == "user":
            content = message.get("content")
            if isinstance(content, str):
                return content
            if isinstance(content, list):
                return " ".join(part.get("text", "") for part in content if isinstance(part, dict))
    return ""


def _kernel_error(exc: CoreDecisionError) -> JSONResponse:
    """Map a kernel decision failure to the same HTTP status + detail.

    The kernel answers with the same flat ``{"error": {"message": ...}}`` body the
    peripheral used to produce locally (400/413/422 validation, 503
    ``no_active_tree``/``no_default_tree``/``no_available_backend``/...), so the
    standalone data plane keeps its existing error contract byte for byte.
    """
    payload = exc.payload
    if isinstance(payload, dict) and payload:
        return JSONResponse(status_code=exc.status_code, content=payload)
    return _error("routing_failed", exc.status_code)


def _decision_metadata_chunk(decision: dict) -> bytes:
    """One legal OpenAI chunk carrying the non-secret decision metadata.

    ``system_fingerprint`` is ``routepilot.v1.`` + unpadded base64url of a JSON
    object with exactly ``SSE_METADATA_FIELDS``.  ``choices`` is empty so a
    plain OpenAI client sees a no-content chunk; the main site decodes and
    hides it.
    """
    metadata = {field: decision.get(field) for field in SSE_METADATA_FIELDS}
    encoded = base64.urlsafe_b64encode(json.dumps(
        metadata, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
    chunk = {
        "id": f"routepilot-{decision['decision_id']}",
        "object": "chat.completion.chunk",
        "created": int(time.time()),
        "model": decision["model"],
        "choices": [],
        "system_fingerprint": SSE_METADATA_PREFIX + encoded.decode("ascii").rstrip("="),
    }
    line = json.dumps(chunk, ensure_ascii=False, separators=(",", ":"))
    return f"data: {line}\n\n".encode("utf-8")


def _auto_headers(decision: dict) -> dict:
    """Response ``x-sr-*`` facts, all read from the kernel decision payload."""
    headers = {
        "x-sr-model": decision["model"],
        "x-sr-selection": decision["selection_reason"],
    }
    if decision.get("tree_id") is not None:
        headers["x-sr-tree-id"] = decision["tree_id"]
    if decision.get("graph_selection") is not None:
        headers["x-sr-graph-selection"] = decision["graph_selection"]
    if decision.get("reasoning_warning"):
        headers["x-sr-reasoning-warning"] = decision["reasoning_warning"]
    elif decision.get("reasoning") is not None:
        headers["x-sr-reasoning"] = decision["reasoning"]
    return headers


class DataPlaneRequestError(Exception):
    """Endpoint-owned request validation failure rendered as ``{"error": ...}``."""

    def __init__(self, message: str, status_code: int = 400):
        super().__init__(message)
        self.message = message
        self.status_code = status_code


@dataclass(frozen=True)
class DataPlaneEndpoint:
    """Server-owned descriptor for one data-plane endpoint.

    ``upstream_path`` is the only endpoint-specific part of the provider URL;
    ``decision_text`` extracts the one body text the kernel may see (the latest
    user text for chat, the prompt for images — never the whole request body),
    ``decision_facts`` derives the complete strict boolean fact vector from the
    same body (chat tool history; neutral for images) and ``prepare_body``
    builds the actual upstream body (rewriting only ``model`` plus chat-only
    reasoning).  ``allow_stream`` keeps SSE on the chat entry and makes any
    image ``stream`` request a validation error.
    """

    upstream_path: str
    decision_text: Callable[[dict], str]
    decision_facts: Callable[[dict], dict[str, bool]]
    prepare_body: Callable[
        [dict, Backend, str | None], tuple[dict, str | None]]
    allow_stream: bool


def _chat_decision_text(body: dict) -> str:
    messages = body.get("messages", [])
    if not isinstance(messages, list):
        raise DataPlaneRequestError("messages_must_be_list")
    return _last_user_text(messages)


CHAT_ENDPOINT = DataPlaneEndpoint(
    upstream_path="/chat/completions",
    decision_text=_chat_decision_text,
    decision_facts=extract_chat_request_facts,
    prepare_body=prepare_upstream_request,
    allow_stream=True,
)


async def _execute(request: Request, body: dict, *, backend, endpoint,
                   reasoning, headers: dict, breaker_key: str,
                   decision: dict | None = None,
                   upstream_timeout_seconds: float | None = None):
    """Prepare the upstream body and run one JSON/SSE exchange (no execution record)."""
    try:
        upstream_body, reasoning_warning = endpoint.prepare_body(
            body, backend, reasoning)
    except InvalidUpstreamModel:
        # 防御性兜底：正常路径已由 backend_for_decision 拒绝。
        return _error("upstream_model_invalid", 503)
    if reasoning_warning:
        headers["x-sr-reasoning-warning"] = reasoning_warning
    elif reasoning is not None:
        headers["x-sr-reasoning"] = reasoning
    proxy = UpstreamProxy(request.app.state.http, request.app.state.breaker)
    if endpoint.allow_stream and body.get("stream"):
        # 只在成功流注入元数据：4xx/5xx/传输错误走 ProxyResult，绝不注入。
        # prefix 由 relay 自己在其 try 内先发，因此早断连仍会走 relay 的
        # finally（关闭上游响应）——绝不在外层再包一层生成器，否则关闭外层
        # 不会启动内层，响应会悬空。
        prefix = (_decision_metadata_chunk(decision)
                  if decision is not None else None)
        streamed = await proxy.stream(
            backend=backend, body=upstream_body, headers=headers,
            breaker_key=breaker_key,
            is_disconnected=request.is_disconnected,
            prefix=prefix,
        )
        if isinstance(streamed, ProxyStream):
            # ``streamed.body`` owns the upstream response; the server closes it.
            return StreamingResponse(
                streamed.body, status_code=streamed.status_code,
                media_type=streamed.media_type, headers=streamed.headers,
            )
        return _json_response(streamed)
    send_options = {}
    if upstream_timeout_seconds is not None:
        send_options["timeout_seconds"] = upstream_timeout_seconds
    return _json_response(await proxy.send(
        backend=backend, body=upstream_body, headers=headers,
        breaker_key=breaker_key, **send_options,
    ))


def _fixed_backend(request: Request, conn, fixed_model: str):
    """Peripheral-local fixed-model resolution; ``(backend, error_response)``.

    固定模型直连是管理目录测试（admin Test chat only）：模型直接在外围 SQLite
    目录解析，不参与选图、不调用内核；目录缺模型 404 ``unknown_model``，熔断
    打开 503 ``no_available_backend``。
    """
    backend = load_backends(conn).get(fixed_model)
    if backend is None:
        return None, _error("unknown_model", 404)
    breaker_key = runtime_model_key("", fixed_model)
    if request.app.state.breaker.is_open(breaker_key):
        return None, _error("no_available_backend", 503)
    return (backend, breaker_key), None


async def run_data_plane(request: Request, *, endpoint: DataPlaneEndpoint,
                         resolve_identity: bool = False,
                         upstream_timeout_seconds: float | None = None,
                         conn=None, use_requested_model: bool = False):
    """Shared data-plane executor (public ``/v1``, admin test chat, internal).

    Auto requests ignore the request ``model`` and ask the kernel; the one
    deliberate exception is the admin fixed-model test chat
    (``use_requested_model=True``): ``"auto"`` still goes through the kernel,
    any other model resolves straight from the peripheral SQLite catalog
    (``load_backends``) and never calls the kernel.  ``endpoint`` is the
    chat/image difference besides the credential channel: it owns the upstream
    path, the Core decision body and the upstream body preparation.

    Credential and identity contract (spec §6.3, design §3.2/§3.4) — the two
    channels are explicit and never fall back to each other:

    * the public entry (``resolve_identity=False``) resolves the decision with
      ``sqlite_backend_for_decision`` against the preserved open-source SQLite
      catalog (``conn``): the upstream credential is the stored/environment
      Provider Key.  The caller's ``Authorization`` and any forged
      ``X-RoutePilot-Authorization`` are never read as credentials here;
    * the internal entry (``resolve_identity=True``) uses **only** the trusted
      ``X-RoutePilot-Authorization`` value that the token-factory ``auto``
      channel's ``header_override`` fills in, and never reads or falls back to
      the channel's own ``Authorization``; the selected value drives identity
      resolution (main KEY → itself, sub KEY → ``parent_id``, unbound → default
      graph) and is restored as the standard ``Authorization`` on the provider
      request via ``backend_for_decision`` (global JSON catalog);
    * neither entry accepts client selection headers (``X-SR-Token-ID`` /
      ``X-SR-Parent-Token-ID`` / ``X-SR-Token-Name``): any of them is a 400
      ``token_header_not_allowed``.  There is no local override path; the
      peripheral no longer derives ``parent || token`` at all.

    The kernel still receives only ``X-SR-Token-ID = root`` plus the display
    ``X-SR-Token-Name``; its parser/select/event contract stays untouched, and
    neither header nor credential is forwarded to it.
    """
    length = request.headers.get("content-length")
    if length and length.isdigit() and int(length) > MAX_BODY_BYTES:
        return _error("request_too_large", 413)
    for header in ("x-sr-token-id", "x-sr-parent-token-id", "x-sr-token-name"):
        if request.headers.get(header) is not None:
            # 选图键只能来自身份解析：客户端永远不能指定 root。
            return _error("token_header_not_allowed", 400)
    if request.headers.get("x-sr-department") is not None:
        # 部门不再是选图键：明确拒绝旧调用方，避免它静默走默认图。
        return _error("department_removed", 400)

    # 凭据来源固定且唯一、两通道绝不互回退（spec §6.3）：内部入口只用
    # X-RoutePilot-Authorization（auto 渠道的 header_override 填入），绝不回退
    # 到渠道自己的 Authorization（design §3.2）；公开入口根本不读凭据头——
    # 上游凭据来自 SQLite Provider 目录（sqlite_backend_for_decision）。
    authorization = ""
    if resolve_identity:
        authorization = request.headers.get("x-routepilot-authorization", "")

    identity = None
    if resolve_identity:
        try:
            identity = await resolve_request_identity(request, authorization)
        except TokenFactoryError as exc:
            # 存在绑定图但 token-factory 未配置/不可达：fail closed 503，
            # 绝不静默落到默认图（design §3.4 步骤 6）。
            logger.warning("token identity resolution failed closed: %s", exc.code)
            return _error(exc.code, 503)
    # 内核只收到解析出的 root 与展示名；没有身份（含缺少自定义头）走默认图。
    root_token_id = identity.root_id if identity is not None else None
    forwarded_name = identity.token_name if identity is not None else ""
    buffer = bytearray()
    async for chunk in request.stream():
        buffer.extend(chunk)
        if len(buffer) > MAX_BODY_BYTES:
            return _error("request_too_large", 413)
    try:
        body = json.loads(bytes(buffer))
    except Exception:
        return _error("invalid_json", 400)
    if not isinstance(body, dict):
        return _error("body_must_be_object", 400)
    try:
        text = endpoint.decision_text(body)
    except DataPlaneRequestError as exc:
        return _error(exc.message, exc.status_code)
    session_id = request.headers.get("x-sr-session-id", "").strip()
    if len(session_id) > 256:
        return _error("invalid_session_id", 400)
    # 单次分析输入的 Console 侧适配：正文本进程只提取一次（由 endpoint 决定是
    # 最新用户文本还是 image prompt），请求事实同样只从这里派生一次；随后跨内核
    # 边界只传 text + requested_model + request_facts（design §4.1）。两者都在
    # 熔断重决策循环外计算，重决策复用同一 dict、不会重复扫描消息体。
    requested_model = body.get("model", "auto")
    if not isinstance(requested_model, str):
        requested_model = ""
    request_facts = endpoint.decision_facts(body)

    # 固定模型直连（仅管理端测试对话）：具体模型走 SQLite 目录，不碰内核。
    if use_requested_model:
        candidate = requested_model.strip()
        if not candidate:
            return _error("invalid_model", 422)
        if candidate != "auto":
            resolved, error = _fixed_backend(request, conn, candidate)
            if error is not None:
                return error
            backend, breaker_key = resolved
            # 固定模型直连是管理目录测试：不参与选图，不输出 x-sr-graph-selection。
            return await _execute(
                request, body, backend=backend, endpoint=endpoint,
                reasoning=None,
                headers={"x-sr-model": candidate, "x-sr-selection": "direct"},
                breaker_key=breaker_key,
                upstream_timeout_seconds=upstream_timeout_seconds,
            )

    # 熔断候选闭环（design §10.3.3）：本进程已打开的模型不能在同一个请求里被
    # 反复选中后直接 503。有界重决策——把已打开集合一次性传给内核，由它在
    # 不改变图的前提下换健康候选；集合不再增长或内核报 no_available_backend
    # 即退出为 503。排除只发生在执行前：执行失败（502）不重试。
    excluded_models: set[str] = set()
    while True:
        try:
            decision = await request.app.state.core.decide(
                text, requested_model,
                request_facts=request_facts,
                token_id=root_token_id, token_name=forwarded_name,
                session_id=session_id,
                request_id=request.headers.get("x-request-id", ""),
                exclude_models=sorted(excluded_models) or None,
            )
        except CoreDecisionError as exc:
            return _kernel_error(exc)
        breaker_key = runtime_model_key(
            tree_scope(decision["tree_id"]), decision["model"])
        if not request.app.state.breaker.is_open(breaker_key):
            break
        logical_model = decision["logical_model"]
        if logical_model in excluded_models:
            # 集合不再变化：内核没有其它健康候选，不能无限重试。
            return _error("no_available_backend", 503)
        excluded_models.add(logical_model)
        if len(excluded_models) >= MAX_BREAKER_REDECISIONS:
            return _error("no_available_backend", 503)
    try:
        if resolve_identity:
            # 可信内部入口：全局 JSON 目录 + 选出的凭据直通（唯一凭据来源）。
            backend = backend_for_decision(
                decision, request.app.state.catalog.providers, authorization,
                upstream_path=endpoint.upstream_path)
        else:
            # 公开入口（开源保留）：SQLite Provider 目录，凭据只来自目录行；
            # 不读任何请求头，两条凭据通道绝不互回退（spec §6.3）。
            backend = sqlite_backend_for_decision(
                decision, conn, upstream_path=endpoint.upstream_path)
    except ExecutionCatalogMismatch:
        # 目录与内核决策不一致：返回 503，不调用上游，也不拿其它 Provider 凭据顶替。
        logger.warning(
            "execution catalog mismatch logical_model=%r provider=%r",
            decision.get("logical_model"), (decision.get("provider") or {}).get("name"))
        return _error("execution_catalog_mismatch", 503)
    except InvalidUpstreamModel:
        # 防御：内核已拒绝空/``auto`` upstream；旧内核或异常决策在这里失败关闭，
        # 绝不把异常模型名写进上游请求（design §10.1.1）。
        logger.warning(
            "invalid upstream model logical_model=%r model=%r",
            decision.get("logical_model"), decision.get("model"))
        return _error("upstream_model_invalid", 503)
    return await _execute(
        request, body, backend=backend, endpoint=endpoint,
        reasoning=decision.get("reasoning"),
        headers=_auto_headers(decision), breaker_key=breaker_key,
        decision=decision, upstream_timeout_seconds=upstream_timeout_seconds,
    )


async def run_chat_completion(request: Request, *, resolve_identity: bool = False,
                              conn=None, use_requested_model: bool = False):
    """Chat data-plane compatibility wrapper over the shared executor."""
    return await run_data_plane(
        request, endpoint=CHAT_ENDPOINT, resolve_identity=resolve_identity,
        conn=conn, use_requested_model=use_requested_model)


@router.post("/chat/completions")
async def chat_completions(request: Request, conn=Depends(get_conn)):
    return await run_chat_completion(request, conn=conn)
