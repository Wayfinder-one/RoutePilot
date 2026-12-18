"""Decision-only API: the kernel's single data-plane endpoint.

``POST /internal/v1/route-decision`` runs exactly one routing decision against
the graph selected for the trusted token id and returns the non-secret
decision contract both callers consume (the peripheral extracts the latest user
text and resolves the provider credential itself).

Boundary rules enforced here:

* the request DTO is ``{"text", "requested_model", "request_facts"}`` only: no
  ``messages`` ever crosses the kernel boundary, the facts object is required and
  strict (missing/null/partial/invalid is a 400), and one
  ``RoutingRequest.from_text()`` builds the single analysis input JEV,
  conditions and both logs consume;
* no model upstream call: the kernel only derives the non-secret
  ``reasoning_warning`` code from the backend capability and never builds a
  provider request;
* no user credential: ``Authorization`` is never read, so it can neither be
  forwarded nor enter the decision event;
* one self-contained event per selected graph: success events and
  ``status=routing_error`` events both carry the current graph; requests
  rejected before graph selection produce no replayable event;
* every return path releases the scheduling lease (``finally``).
"""
from __future__ import annotations

import json
import logging
import re
import time
import uuid
from datetime import datetime
from urllib.parse import unquote_to_bytes

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

# 请求体上限属于数据面共享校验语义：外围在转发前先做一次，内核仍独立校验
# （内核不信任外围入站校验）。常量放中立模块，避免内核回指外围数据面入口。
from router.api.data_plane_limits import MAX_BODY_BYTES
from router.api.request_presenter import OUTCOME_ROUTING_ERROR, node_labels
# 内核只接收 Console 已提取好的单条分析输入，因此这里不再有「最后一条用户
# 文本」提取逻辑。选图头的严格解码只属于内核：Console 不再接受客户端提供的
# 选图头，只发送自己解析出的 root。
from router.api.trace_presenter import present_trace
from router.decision_events import build_decision_event
from router.jev.client import ChoiceAnswer
from router.jev.serialization import answer_to_dict
from router.reasoning import reasoning_support_warning
from router.request_outcome import OUTCOME_INCOMPLETE
from router.routing.request_facts import RequestFacts
from router.routing.types import (
    NoActiveTreeError,
    NoAvailableBackend,
    NoDefaultTreeError,
    RoutingMiss,
    RoutingRequest,
    session_digest,
)
from router.upstream.catalog import is_valid_upstream_model

router = APIRouter()
logger = logging.getLogger(__name__)

#: 选图头解码的字节约束：``X-SR-Token-ID`` 是十进制正整数，``X-SR-Token-Name``
#: 是百分号编码的展示名。
_BAD_PERCENT = re.compile(r"%(?![0-9A-Fa-f]{2})")
_TOKEN_ID_RE = re.compile(r"[0-9]{1,10}")
TOKEN_NAME_MAX_CHARS = 256


def decode_token_id(raw: str | None) -> int | None:
    """严格解码 ``X-SR-Token-ID``（Console 解析出的 root；内核唯一选图键）。

    ``None``/空串表示「没有令牌上下文」，返回 ``None``。只接受十进制正整数；
    符号、空白、超长或越界都是 ``ValueError('invalid_token_id')``，由调用方
    映射成 400。该值决定内核选图，因此校验必须严格且唯一。
    """
    if raw is None or raw == '':
        return None
    # 不做 strip：前导/尾随空格是调用方编码错误，静默接受会让“严格头解析”
    # 与幂等性都失真（同一语义两种写法）。
    if raw != raw.strip() or not _TOKEN_ID_RE.fullmatch(raw):
        raise ValueError('invalid_token_id')
    number = int(raw)
    if not 1 <= number <= 2 ** 31 - 1:
        raise ValueError('invalid_token_id')
    return number


def decode_token_name(raw: str | None) -> str:
    """解码 ``X-SR-Token-Name``（展示字段，只进决策事件）。

    展示字段不能影响路由可用性：非法百分号转义、非 UTF-8 字节或过长输入都
    折叠为空串（或截断到 ``TOKEN_NAME_MAX_CHARS``），绝不抛错。
    """
    if raw is None or raw == '':
        return ''
    if len(raw) > 4 * TOKEN_NAME_MAX_CHARS + 64 or _BAD_PERCENT.search(raw):
        return ''
    try:
        value = unquote_to_bytes(raw).decode('utf-8').strip()
    except (UnicodeDecodeError, ValueError):
        return ''
    if any(ord(c) < 0x20 or ord(c) == 0x7F for c in value):
        return ''
    return value[:TOKEN_NAME_MAX_CHARS]


#: 一次决策最多排除的逻辑模型数：Console 的熔断集合有界，超限是调用方错误。
MAX_EXCLUDED_MODELS = 64
#: 单个逻辑模型 ID 的最大字符数（与图内 ``_ID_RE`` 的上限一致）。
MAX_MODEL_ID_CHARS = 64


def decode_excluded_models(raw: str | None) -> frozenset[str]:
    """严格解码 ``X-SR-Exclude-Models``（逗号分隔的逻辑模型 ID）。

    空串/缺失 → 空集合。每一项必须非空、无首尾空白、无控制字符/逗号且不超过
    64 字符；整表不超过 64 项。任何偏差都是 ``ValueError``，由调用方映射 400：
    这个头影响候选集合，静默丢弃会让「排除」变成无声的失效。
    """
    if raw is None or raw == "":
        return frozenset()
    parts = raw.split(",")
    if len(parts) > MAX_EXCLUDED_MODELS:
        raise ValueError("too_many_excluded_models")
    out: set[str] = set()
    for part in parts:
        if not part or part != part.strip():
            raise ValueError("invalid_excluded_model")
        if len(part) > MAX_MODEL_ID_CHARS:
            raise ValueError("invalid_excluded_model")
        if any(ord(char) < 0x20 or ord(char) == 0x7F for char in part):
            raise ValueError("invalid_excluded_model")
        out.add(part)
    return frozenset(out)



def _first_wave_choice(decision):
    """第一波按 node_id 排序后的首个 ChoiceAnswer（日志兼容列，spec §3.8）。"""
    first_wave = decision.waves[0] if decision.waves else None
    if first_wave is None:
        return None
    for node_id in sorted(first_wave.questions):
        answer = decision.answers.get(node_id)
        if isinstance(answer, ChoiceAnswer):
            return answer
    return None


def _decision_record(decision, snapshot, analysis_input: str, reasoning_warning,
                     routing_ms: float, started: float) -> dict:
    """Initial record for a completed routing decision (machine fields only).

    The trace is presented here (idempotently) so the decision event carries the
    replay-ready events the console renders, without a second presentation step.
    """
    first_wave = decision.waves[0] if decision.waves else None
    answer = _first_wave_choice(decision)
    return {
        "id": uuid.uuid4().hex,
        "ts": datetime.now().astimezone().isoformat(timespec="seconds"),
        "analysis_input": analysis_input,
        "decision": "route",
        "model": decision.model,
        "target_id": decision.target_id,
        "tree_id": snapshot.tree_id,
        "tree_revision": snapshot.tree_revision,
        "policy_path": decision.policy_path,
        "selection_reason": decision.selection_reason,
        "fallback_reason": decision.fallback_reason,
        "sticky_hit": 1 if decision.sticky_hit else 0,
        "session_hash": decision.session_hash,
        "jev_model": snapshot.jev.model if first_wave is not None and snapshot.jev else None,
        "jev_choice": answer.selected_key if answer else None,
        "jev_top": answer.p_top if answer else None,
        "jev_margin": answer.margin if answer else None,
        "jev_ms": first_wave.duration_ms if first_wave is not None else None,
        "jev_probabilities": dict(answer.probabilities) if answer else None,
        "waves": len(decision.waves),
        "answers": {node_id: answer_to_dict(value) for node_id, value in decision.answers.items()},
        "reasoning": decision.reasoning,
        "reasoning_warning": reasoning_warning,
        "routing_ms": routing_ms,
        "latency_ms": (time.monotonic() - started) * 1000.0,
        "trace": present_trace(list(decision.trace)),
        "node_labels": node_labels(snapshot),
        "upstream_model": None,
        "upstream_status": None,
        "upstream_ms": None,
        "ttft_ms": None,
        "total_ms": None,
        "prompt_tokens": None,
        "completion_tokens": None,
        "total_tokens": None,
        "error_class": None,
        "outcome_state": OUTCOME_INCOMPLETE,
    }


def _routing_failure_record(snapshot, analysis_input, session_id, trace, *,
                            error_class, routing_ms, total_ms):
    # 调度失败 ≠ 图没有决策：恢复 trace 中最后一个 final 的目标元数据；
    # 无 final（图前失败）时保持 None，不从 sticky/schedule 推断成功结论。
    final = next(
        (
            event for event in reversed(trace)
            if isinstance(event, dict) and event.get("event") == "final"
        ),
        None,
    )
    target_id = final.get("target_id") if final is not None else None
    final_kind = final.get("kind") if final is not None else None
    if final_kind == "target":
        selection_reason = "target"
        fallback_reason = None
    elif final_kind in {"otherwise", "error_fallback"}:
        selection_reason = "error_fallback"
        fallback_reason = "error_fallback"
    else:
        selection_reason = None
        fallback_reason = None
    return {
        "id": uuid.uuid4().hex,
        "ts": datetime.now().astimezone().isoformat(timespec="seconds"),
        "analysis_input": analysis_input,
        "decision": "route",
        "model": None,
        "target_id": target_id,
        "tree_id": getattr(snapshot, "tree_id", None),
        "tree_revision": getattr(snapshot, "tree_revision", None),
        "policy_path": target_id,
        "selection_reason": selection_reason,
        "fallback_reason": fallback_reason,
        "sticky_hit": 0,
        "session_hash": session_digest(session_id),
        "jev_model": snapshot.jev.model if snapshot is not None and snapshot.jev else None,
        "waves": sum(event.get("event") == "wave" for event in trace),
        "answers": {},
        "routing_ms": routing_ms,
        "latency_ms": total_ms,
        "total_ms": total_ms,
        "trace": present_trace(list(trace)),
        "node_labels": node_labels(snapshot),
        "outcome_state": OUTCOME_ROUTING_ERROR,
        "error_class": error_class,
    }


class DecisionRequestError(Exception):
    """A decision request rejected before any graph is selected."""

    def __init__(self, message: str, status_code: int):
        super().__init__(message)
        self.message = message
        self.status_code = status_code


def _error(message: str, status_code: int) -> JSONResponse:
    return JSONResponse(status_code=status_code, content={"error": {"message": message}})


def provider_payload(runtime, provider_name: str) -> dict:
    """Non-secret provider facts the caller needs to resolve execution.

    Only ``name``/``base_url``/``reasoning_format`` may cross the kernel
    boundary: provider keys and ``key_env`` stay on the execution side.
    """
    provider = next(
        item for item in runtime.backends.providers if item["name"] == provider_name)
    return {
        "name": provider["name"], "base_url": provider["base_url"],
        "reasoning_format": provider["reasoning_format"],
    }


#: 决策 DTO 的完整字段集：Console 只发送已提取好的单条用户文本、被请求的模型
#: 与完整的严格事实对象。出现 ``messages`` 或任何其他键都是调用方仍在使用旧
#: 报文，一律 400，不做回退。
DECISION_REQUEST_FIELDS = frozenset({"text", "requested_model", "request_facts"})


async def read_decision_request(request: Request):
    """Validate one decision request and return its facts (no body).

    The kernel decision DTO is ``{"text": ..., "requested_model": ...,
    "request_facts": {...}}``: the single latest user text, the request model
    fact and the complete strict boolean fact vector, never the message history
    (design §4.1).  Keeps the data-plane validation the kernel decision path
    always had: 10 MiB body, JSON object, strictly decoded trusted token
    id/name and the 256-char session id.  ``Authorization`` is deliberately not
    read: the kernel receives no user key.

    ``requested_model`` defaults to ``auto`` and normalises a non-string value
    to ``""``: the kernel ignores it for routing, so a malformed value cannot
    fail the decision, but it must not enter the validated event as non-text.
    """
    length = request.headers.get("content-length")
    if length and length.isdigit() and int(length) > MAX_BODY_BYTES:
        raise DecisionRequestError("request_too_large", 413)
    try:
        token_id = decode_token_id(request.headers.get("x-sr-token-id"))
    except ValueError as exc:
        raise DecisionRequestError("invalid_token_id", 400) from exc
    token_name = decode_token_name(request.headers.get("x-sr-token-name"))
    try:
        excluded_models = decode_excluded_models(
            request.headers.get("x-sr-exclude-models"))
    except ValueError as exc:
        raise DecisionRequestError("invalid_exclude_models", 400) from exc
    buffer = bytearray()
    async for chunk in request.stream():
        buffer.extend(chunk)
        if len(buffer) > MAX_BODY_BYTES:
            raise DecisionRequestError("request_too_large", 413)
    try:
        body = json.loads(bytes(buffer))
    except Exception as exc:
        raise DecisionRequestError("invalid_json", 400) from exc
    if not isinstance(body, dict):
        raise DecisionRequestError("body_must_be_object", 400)
    # 未知字段优先于正文校验：旧 ``messages`` 报文必须得到 ``invalid_decision_request``，
    # 而不是被误读成「缺少 text」。
    if set(body) - DECISION_REQUEST_FIELDS:
        raise DecisionRequestError("invalid_decision_request", 400)
    text = body.get("text")
    if not isinstance(text, str):
        raise DecisionRequestError("text_must_be_string", 400)
    # 事实对象是必需 DTO 成员：缺失与显式 null 语义不同（前者 required、后者
    # invalid），两者都不是「用默认值补齐」——真实决策不存在事实默认值。
    if "request_facts" not in body:
        raise DecisionRequestError("request_facts_required", 400)
    try:
        request_facts = RequestFacts.from_dict(body["request_facts"])
    except ValueError as exc:
        raise DecisionRequestError("invalid_request_facts", 400) from exc
    requested_model = body.get("requested_model", "auto")
    if not isinstance(requested_model, str):
        requested_model = ""
    session_id = request.headers.get("x-sr-session-id", "").strip()
    if len(session_id) > 256:
        raise DecisionRequestError("invalid_session_id", 400)
    return (text, requested_model, token_id, token_name, session_id,
            excluded_models, request_facts)


@router.post("/route-decision")
async def route_decision(request: Request):
    try:
        (text, requested_model, token_id, token_name, session_id,
         excluded_models, request_facts) = await read_decision_request(request)
    except DecisionRequestError as exc:
        return _error(exc.message, exc.status_code)

    route_set = request.app.state.publisher.current
    if route_set is None:
        return _error("no_valid_snapshot", 503)
    try:
        selection = route_set.select(token_id)
    except NoActiveTreeError:
        return _error("no_active_tree", 503)
    except NoDefaultTreeError:
        return _error("no_default_tree", 503)
    snapshot = selection.snapshot
    trace: list[dict] = []
    started = time.monotonic()
    decision = None
    # 单次分析输入：选定快照后、进入路由引擎前构造，apply_window 恰好执行一次；
    # 之后 JEV、文本条件、成功与失败事件都只消费这一个 analysis_input（时段条件读
    # 活动时段快照，均不再读取原始 text；design §4.2）。request_facts 不供 condition
    # 求值（condition 只有 text/periods），只作实验 Agent 问题节点的辅助证据与事件
    # provenance。构造发生在计时起点之后：窗口裁剪仍属于本次决策耗时。
    routing_request = RoutingRequest.from_text(
        snapshot,
        text,
        request_facts=request_facts,
        session_id=session_id,
        excluded_models=excluded_models,
    )
    analysis_input = routing_request.analysis_input

    def fail(error_class: str, status_code: int, stage: str, message: str):
        """Emit the ``routing_error`` event for the already-selected graph."""
        trace.append({
            "event": "routing_error",
            "stage": stage,
            "error_class": error_class,
            "message": message,
        })
        total_ms = (time.monotonic() - started) * 1000.0
        record = _routing_failure_record(
            snapshot, analysis_input, session_id, trace,
            error_class=error_class, routing_ms=total_ms, total_ms=total_ms,
        )
        record["graph_selection"] = selection.reason
        record["upstream_model"] = None
        request.app.state.decision_sink.emit(build_decision_event(
            record, snapshot, token_id=token_id, token_name=token_name,
            requested_model=requested_model,
            request_facts=routing_request.request_facts.to_dict()))
        return _error(error_class, status_code)

    try:
        try:
            decision = await request.app.state.routing_service.route(
                snapshot,
                routing_request,
                trace_sink=trace)
        except NoActiveTreeError as exc:
            return fail("no_active_tree", 503, "graph", str(exc))
        except NoAvailableBackend as exc:
            return fail("no_available_backend", 503, "schedule", str(exc))
        except RoutingMiss as exc:
            return fail("routing_invariant_violation", 503, "graph", str(exc))
        except Exception:
            logger.exception("kernel routing failed")
            return fail("routing_failed", 503, "graph", "routing failed")
        backend = snapshot.backends.get(decision.model)
        if backend is None:
            # 防御性不变式：正常引擎不可达，decision.model 必来自同一快照。
            return fail("no_available_backend", 503, "schedule",
                        "decision model is not registered in the snapshot")
        if not is_valid_upstream_model(backend.upstream_name):
            # 防御：启用校验已拒绝空/``auto`` upstream 的图；绕过它写入的文档
            # 在这里失败关闭，绝不把异常模型名交给任何调用方（design §10.1.1）。
            return fail("upstream_model_invalid", 503, "schedule",
                        f"model {decision.model!r} has a blank or auto upstream model name")
        # 纯内存推理兼容性判定：只派生稳定告警码，不写请求体、不复制方言规则；
        # 真正的模型与推理字段由外围执行侧在发请求前写入。
        reasoning_warning = reasoning_support_warning(
            backend.reasoning, decision.reasoning)
        if reasoning_warning is not None:
            # 保留原 fallback 可观测性：只含非密钥的模型/档位事实，不含凭据与
            # 请求正文。
            logger.warning("reasoning fallback model=%s level=%s: %s",
                           backend.upstream_name, decision.reasoning,
                           reasoning_warning)
        record = _decision_record(
            decision, snapshot, analysis_input, reasoning_warning,
            (time.monotonic() - started) * 1000.0, started)
        record["graph_selection"] = selection.reason
        record["upstream_model"] = backend.upstream_name
        result = {
            "decision_id": record["id"], "model": backend.upstream_name,
            "logical_model": decision.model,
            "provider": provider_payload(snapshot.tree.runtime, backend.provider),
            "reasoning": decision.reasoning,
            # 归一化推理能力（非密钥）：外围执行注入请求体需要它，决策的
            # ``reasoning`` 仍是选中档位（x-sr-reasoning 头照旧）。
            "reasoning_capability": backend.reasoning,
            "reasoning_warning": reasoning_warning,
            "tree_id": snapshot.tree_id, "tree_revision": snapshot.tree_revision,
            "target_id": decision.target_id,
            "selection_reason": decision.selection_reason,
            "graph_selection": selection.reason,
        }
        request.app.state.decision_sink.emit(build_decision_event(
            record, snapshot, token_id=token_id, token_name=token_name,
            requested_model=requested_model,
            request_facts=routing_request.request_facts.to_dict()))
        return result
    finally:
        if decision is not None:
            decision.release()
