"""自包含决策事件：构造、校验、列表投影与回放投影。

每次实际路由决策产出一个自包含 JSON 对象，内嵌本次实际使用的完整当前图
文档（envelope + 画布 + 非密钥运行配置）、请求决策值、JEV 答案、回放 trace
与节点标签。事件**不生成** ``graph_snapshot_id``/``snapshot_revision``：回放
只读同一条事件里的 ``graph``/``trace``，不依赖当前图或任何快照表，因此图后来
修改或删除都不影响历史回放。

事件有两种存储形态：schema 5 是 Core 实时传输与外围内存缓存的完整事件，
schema 6 little 是外围在 VictoriaLogs 编码边界生成的精简历史。内部实时
接收口和运行期事件仍然只接受 schema 5；只有 VictoriaLogs 启动恢复会解码
schema 5/6 混合历史，且恢复查询先在 LogsQL 侧按外层 ``schema_version`` 过滤，
旧 schema 3/4 行永远不会到达解码器。精简记录没有内嵌图，因此不提供决策路径
回放。两种形态的 ``request`` 都携带同一份严格 ``request_facts`` 对象。

外围内存日志复用这里的两个投影：``summary_payload()`` 给最近列表（不含整图），
``replay_payload()`` 给单条回放（``tree``/``trace``/``request`` 全部来自同一条
事件）。

事件只记录决策本身，不记录 newapi 渠道、计费、模型上游状态或 Token 用量；
``SECRET_KEYS`` 的键名扫描 + ``json.dumps(allow_nan=False)`` 是可序列化与
「不含密钥字段」的唯一校验入口——``key_env`` 只是 v7 schema 的形状字段，允许保留。

本模块属于内核：只依赖路由领域模型（``router.routing.tree`` 与严格事实
``router.routing.request_facts``），不访问 SQLite、FastAPI 或模型上游。
"""
from __future__ import annotations

import json
from copy import deepcopy
from datetime import datetime

from router.decision_log_limits import MAX_DECISION_EVENT_BYTES
from router.routing.request_facts import RequestFacts
from router.routing.tree import tree_to_dict

#: 按键名归一化（casefold、去掉 ``_``/``-``）后命中的密钥字段名。
SECRET_KEYS = {"apikey", "authorization", "keypresent", "keysource"}
EVENT_TYPE = "routepilot.decision"
SCHEMA_VERSION = 5
#: VictoriaLogs 精简历史：与 schema 5 共用 ``event_type`` 流。
LITTLE_SCHEMA_VERSION = 6
LITTLE_DETAIL_LEVEL = "little"
LITTLE_EVENT_FIELDS = (
    "schema_version", "event_type", "detail_level", "id", "ts", "graph",
    "request", "decision", "jev", "trace",
)
LITTLE_REQUEST_FIELDS = (
    "analysis_input", "requested_model", "session_hash", "request_facts",
)
LITTLE_GRAPH_FIELDS = ("id", "name")
#: 精简 trace 只保留关键过程；slot/activate 等完整路径证据被丢弃。
LITTLE_TRACE_EVENTS = frozenset({
    "time", "window", "sticky_hit", "schedule", "scheduled", "condition",
    "gate", "wave", "question", "fallback", "final", "routing_error",
})


class DecisionEventTooLarge(ValueError):
    """One encoded decision event (or its VictoriaLogs line) exceeds its budget."""


def build_decision_event(
        record, snapshot, *, token_id, token_name, requested_model,
        request_facts):
    """Build one self-contained ``routepilot.decision`` event from a decision record.

    ``record`` is the existing ``_decision_record()`` machine record (non-secret
    fields only); ``snapshot`` is the snapshot the decision was actually made
    against, so its ``tree`` is embedded in full.  ``token_id`` / ``token_name``
    and ``requested_model`` are request facts the record does not carry.
    ``request_facts`` is the complete strict boolean fact vector; it is
    normalised once at this boundary so every stored event carries the same
    canonical object (no runtime default, no optional fact).
    """
    facts = RequestFacts.from_dict(request_facts).to_dict()
    return validate_decision_event({
        "schema_version": SCHEMA_VERSION,
        "event_type": EVENT_TYPE,
        "id": record["id"],
        "ts": record["ts"],
        "request": {
            "analysis_input": record.get("analysis_input") or "",
            "requested_model": requested_model,
            "token_id": token_id,
            "token_name": token_name,
            "session_hash": record.get("session_hash"),
            "request_facts": facts,
        },
        "graph": tree_to_dict(snapshot.tree),
        "decision": {
            "status": "routing_error" if record.get("error_class") else "completed",
            "model": record.get("model"),
            "upstream_model": record.get("upstream_model"),
            "target_id": record.get("target_id"),
            "tree_id": record.get("tree_id"),
            "tree_revision": record.get("tree_revision"),
            "graph_selection": record.get("graph_selection"),
            "selection_reason": record.get("selection_reason"),
            "fallback_reason": record.get("fallback_reason"),
            "sticky_hit": record.get("sticky_hit", 0),
            "policy_path": record.get("policy_path"),
            "reasoning": record.get("reasoning"),
            "reasoning_warning": record.get("reasoning_warning"),
            "routing_ms": record.get("routing_ms"),
            "waves": record.get("waves", 0),
        },
        "jev": {
            "model": record.get("jev_model"), "choice": record.get("jev_choice"),
            "top": record.get("jev_top"), "margin": record.get("jev_margin"),
            "ms": record.get("jev_ms"),
            "probabilities": dict(record.get("jev_probabilities") or {}),
        },
        # 事件必须自包含：trace/answers/labels 拷贝一份，后续执行结果回写同一
        # record 时不得反向污染已存储的可回放事件。
        "answers": dict(record.get("answers") or {}),
        "trace": list(record.get("trace") or []),
        "node_labels": dict(record.get("node_labels") or {}),
    })


def validate_decision_event(value):
    """Validate and return ``value`` (the single event-shape/secret gate).

    Rejects anything that is not a schema 5 ``routepilot.decision`` object, any
    missing required field the read projections index directly (a structurally
    incomplete event must never enter the memory log), an out-of-bounds ``id``
    or non-ISO/non-tz-aware ``ts``, a non-string ``analysis_input``, any dict key
    anywhere in the tree that names a secret field, and values that cannot be
    sent as one canonical JSON object.
    """
    if not isinstance(value, dict) or not isinstance(value.get("graph"), dict):
        raise ValueError("decision event requires graph")
    if value.get("event_type") != EVENT_TYPE or value.get("schema_version") != SCHEMA_VERSION:
        raise ValueError("unsupported decision event")
    _require_event_shape(value)
    return _validate_event_content(value)


def _validate_event_content(value):
    """The shared secret-scan + canonical-JSON gate for every stored form."""

    def walk(item):
        if isinstance(item, dict):
            for key, child in item.items():
                normalized = key.casefold().replace("_", "").replace("-", "")
                if normalized in SECRET_KEYS:
                    raise ValueError("secret field in decision event")
                walk(child)
        elif isinstance(item, list):
            for child in item:
                walk(child)

    walk(value)
    json.dumps(value, ensure_ascii=False, allow_nan=False)
    return value


def _encode_validated_event(validated: dict) -> bytes:
    payload = json.dumps(
        validated, ensure_ascii=False, allow_nan=False,
    ).encode("utf-8")
    if len(payload) > MAX_DECISION_EVENT_BYTES:
        raise DecisionEventTooLarge("decision event exceeds 1MiB")
    return payload


def encode_decision_event(event: dict) -> bytes:
    """The single full-event encoding: validate, then UTF-8 JSON with a hard bound.

    Core delivery and the live receiver reuse this result for full events;
    full-level VictoriaLogs lines and full-event cache accounting use the same
    bytes, so no caller can apply a different JSON/size dialect (design §6.1).
    """
    return _encode_validated_event(validate_decision_event(event))


def encode_little_decision_event(event: dict, *, validated: bool = False) -> bytes:
    """Encode one schema 6 compact event; still under the shared 1MiB bound.

    ``validated=True`` is the internal delivery fast path for the object just
    returned by :func:`build_little_decision_event`: the schema/secret/JSON pass
    already ran there, so only the byte bound is applied here.
    """
    if not validated:
        validate_little_decision_event(event)
    return _encode_validated_event(event)


def encode_stored_decision_event(event: dict) -> bytes:
    """Encode a stored event by its own schema (schema 5 or schema 6 little)."""
    if isinstance(event, dict) and event.get("schema_version") == SCHEMA_VERSION:
        return encode_decision_event(event)
    if isinstance(event, dict) and event.get("schema_version") == LITTLE_SCHEMA_VERSION:
        return encode_little_decision_event(event)
    raise ValueError("unsupported decision event")


def _decode_event_json(payload: bytes) -> object:
    if len(payload) > MAX_DECISION_EVENT_BYTES:
        raise DecisionEventTooLarge("decision event exceeds 1MiB")
    try:
        return json.loads(payload)
    except (UnicodeDecodeError, ValueError) as exc:
        raise ValueError("invalid decision event JSON") from exc


def decode_decision_event(payload: bytes) -> dict:
    """Decode one wire event back into a validated schema 5 event (live receiver)."""
    return validate_decision_event(_decode_event_json(payload))


def decode_stored_decision_event(payload: bytes) -> dict:
    """Decode a stored VictoriaLogs event: schema 5 full or schema 6 little.

    Only current schemas are accepted; an old schema 3/4 payload raises
    ``unsupported decision event`` (recovery also excludes those rows server
    side, so they never reach this decoder).
    """
    event = _decode_event_json(payload)
    if not isinstance(event, dict):
        raise ValueError("unsupported decision event")
    if event.get("schema_version") == SCHEMA_VERSION:
        return validate_decision_event(event)
    if event.get("schema_version") == LITTLE_SCHEMA_VERSION:
        return validate_little_decision_event(event)
    raise ValueError("unsupported decision event")


def _require_non_empty_text(event: dict, field: str) -> None:
    value = event.get(field)
    if not isinstance(value, str) or not value:
        raise ValueError(f"decision event requires non-empty {field}")


def _require_iso_timestamp(event: dict) -> None:
    """``ts`` is the VictoriaLogs ``_time``: bounded, tz-aware, parseable."""
    value = event.get("ts")
    if not isinstance(value, str) or not value:
        raise ValueError("decision event requires non-empty ts")
    if len(value) > 64:
        raise ValueError("decision event ts exceeds 64 characters")
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError as exc:
        raise ValueError(
            "decision event ts must be an ISO 8601 timestamp") from exc
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise ValueError("decision event ts must carry a timezone")


def _require_object(event: dict, field: str) -> dict:
    value = event.get(field)
    if not isinstance(value, dict):
        raise ValueError(f"decision event requires {field} object")
    return value


def _require_keys(value: dict, field: str, keys: tuple[str, ...]) -> None:
    missing = [key for key in keys if key not in value]
    if missing:
        raise ValueError(f"decision event requires {field}." + ", ".join(missing))


def _require_exact_keys(value: dict, field: str, keys: tuple[str, ...]) -> None:
    """Required keys must be present *and* no other key may ride along.

    ``replay_payload()`` returns ``event["request"]`` verbatim, so an extra key
    (e.g. the removed schema 2 ``request.text``) would be accepted, cached and
    replayed even though schema 5 is contractually exactly these six fields.
    """
    _require_keys(value, field, keys)
    unexpected = [str(key) for key in value if key not in keys]
    if unexpected:
        raise ValueError(
            f"decision event has unexpected {field}." + ", ".join(unexpected))


def _require_valid_request_facts(request: dict) -> None:
    """The stored fact vector is the complete strict object, checked once here.

    A missing/partial/non-boolean/extra-key vector must never enter the log:
    later consumers read the fact registry blindly, so an invalid object would be
    either silently misread or a read-time 500.  The canonical ``to_dict()``
    normalisation happens only at the construction boundary.
    """
    try:
        RequestFacts.from_dict(request["request_facts"])
    except ValueError as exc:
        raise ValueError(
            "decision event requires valid request.request_facts") from exc


#: 外围列表/回放投影直接索引的字段：缺一个就会让读取端点 500，因此必须在入队前校验。
REQUEST_FIELDS = (
    "analysis_input", "requested_model", "token_id", "token_name",
    "session_hash", "request_facts",
)
DECISION_FIELDS = (
    "status", "model", "upstream_model", "target_id", "tree_id", "tree_revision",
    "graph_selection", "selection_reason", "fallback_reason", "sticky_hit",
    "policy_path", "reasoning", "reasoning_warning", "routing_ms", "waves",
)
JEV_FIELDS = ("model", "choice", "top", "margin", "ms", "probabilities")


def _require_event_shape(event: dict) -> None:
    """Design §7.2: required structure is checked before an event is stored.

    ``summary_payload()``/``replay_payload()``/``DecisionLogStore.get()`` index
    these fields directly; a hand-crafted event missing any of them would
    otherwise be accepted and turn the read endpoints into 500s.
    """
    _require_non_empty_text(event, "id")
    if len(event["id"]) > 128:
        raise ValueError("decision event id exceeds 128 characters")
    _require_iso_timestamp(event)
    graph = event["graph"]
    graph_id = graph.get("id")
    if not isinstance(graph_id, str) or not graph_id:
        raise ValueError("decision event requires non-empty graph.id")
    root = graph.get("root")
    if not isinstance(root, dict):
        raise ValueError("decision event requires graph.root object")
    if not isinstance(root.get("nodes"), list):
        raise ValueError("decision event requires graph.root.nodes list")
    request = _require_object(event, "request")
    # ``replay_payload()`` returns this object verbatim: schema 5's request is
    # exactly these six fields, no ``text``/``messages`` compatibility key.
    _require_exact_keys(request, "request", REQUEST_FIELDS)
    if not isinstance(request["analysis_input"], str):
        raise ValueError("decision event requires request.analysis_input string")
    _require_valid_request_facts(request)
    decision = _require_object(event, "decision")
    _require_keys(decision, "decision", DECISION_FIELDS)
    jev = _require_object(event, "jev")
    _require_keys(jev, "jev", JEV_FIELDS)
    for field in ("answers", "node_labels"):
        _require_object(event, field)
    if not isinstance(event.get("trace"), list):
        raise ValueError("decision event requires trace list")


def validate_little_decision_event(value):
    """Validate one schema 6 compact event (VictoriaLogs history only).

    Deliberately stricter than schema 5 where it matters for size honesty: the
    request is exactly the four retained fields, ``analysis_input`` is capped at
    100 characters, and the trace may only contain the key-step events.  The
    shared secret/JSON gate still runs so compact history can never hide a
    credential or a NaN.
    """
    if not isinstance(value, dict):
        raise ValueError("unsupported decision event")
    if (value.get("event_type") != EVENT_TYPE
            or value.get("schema_version") != LITTLE_SCHEMA_VERSION
            or value.get("detail_level") != LITTLE_DETAIL_LEVEL):
        raise ValueError("unsupported decision event")
    # 密钥扫描先于结构检查：带密钥字段的投影必须报 "secret"，不能被
    # "unexpected decision.api_key" 这种形状错误掩盖。
    _validate_event_content(value)
    _require_exact_keys(value, "event", LITTLE_EVENT_FIELDS)
    _require_non_empty_text(value, "id")
    if len(value["id"]) > 128:
        raise ValueError("decision event id exceeds 128 characters")
    _require_iso_timestamp(value)
    graph = _require_object(value, "graph")
    _require_exact_keys(graph, "graph", LITTLE_GRAPH_FIELDS)
    if not isinstance(graph["id"], str) or not graph["id"]:
        raise ValueError("decision event requires non-empty graph.id")
    if not isinstance(graph["name"], str):
        raise ValueError("decision event requires graph.name string")
    request = _require_object(value, "request")
    _require_exact_keys(request, "request", LITTLE_REQUEST_FIELDS)
    if not isinstance(request["analysis_input"], str):
        raise ValueError("decision event requires request.analysis_input string")
    _require_valid_request_facts(request)
    if len(request["analysis_input"]) > 100:
        raise ValueError("little decision event analysis_input exceeds 100 characters")
    decision = _require_object(value, "decision")
    _require_exact_keys(decision, "decision", DECISION_FIELDS)
    jev = _require_object(value, "jev")
    _require_exact_keys(jev, "jev", JEV_FIELDS)
    trace = value["trace"]
    if not isinstance(trace, list) or any(
            not isinstance(item, dict) or not isinstance(item.get("event"), str)
            or item.get("event") not in LITTLE_TRACE_EVENTS
            for item in trace):
        raise ValueError("little decision event contains invalid trace")
    return value


def build_little_decision_event(event: dict, *, validated: bool = False) -> dict:
    """Project one complete schema 5 event onto the schema 6 compact form.

    The full event is validated first (unless the internal ``validated=True``
    fast path is used by a caller that just produced its canonical encoding) and
    never mutated.  The projection is a whitelist: it keeps the graph id/name, the
    first 100 characters of ``analysis_input``, exactly the schema 5 decision/JEV
    fields and the key trace events.  Schema 5 extension fields are dropped here
    instead of being copied into schema 6 and rejected by its exact-key check.
    """
    full = event if validated else validate_decision_event(event)
    compact = {
        "schema_version": LITTLE_SCHEMA_VERSION,
        "event_type": EVENT_TYPE,
        "detail_level": LITTLE_DETAIL_LEVEL,
        "id": full["id"],
        "ts": full["ts"],
        "graph": {
            "id": full["graph"]["id"],
            "name": full["graph"].get("name", ""),
        },
        "request": {
            "analysis_input": full["request"]["analysis_input"][:100],
            "requested_model": full["request"]["requested_model"],
            "session_hash": full["request"]["session_hash"],
            # 拷贝一份事实对象：改投影不能改到已存储的完整事件。
            "request_facts": deepcopy(full["request"]["request_facts"]),
        },
        "decision": {
            key: deepcopy(full["decision"][key]) for key in DECISION_FIELDS
        },
        "jev": {
            key: deepcopy(full["jev"][key]) for key in JEV_FIELDS
        },
        "trace": [
            deepcopy(item) for item in full["trace"]
            if isinstance(item, dict) and isinstance(item.get("event"), str)
            and item.get("event") in LITTLE_TRACE_EVENTS
        ],
    }
    return validate_little_decision_event(compact)


def supports_decision_replay(event: dict) -> bool:
    """Only schema 5 carries the embedded graph a decision-path replay needs."""
    return isinstance(event, dict) and event.get("schema_version") == SCHEMA_VERSION


def summary_payload(event):
    """The full row projection of one full or little stored event (no graph).

    The graph itself is read by :func:`replay_payload` for one event at a time.
    This is also what the single-row detail endpoint returns: the recent list
    strips the trace/answers/labels and reduces the trace to its display stages
    (``router.api.routes_logs._list_payload``), so a page load never carries the
    whole window's detail.  ``can_replay`` is the explicit capability flag every
    summary carries; a caller must never infer it from the id itself.  A schema 6
    little record has no embedded graph, so it reports ``can_replay=False`` and
    also carries ``detail_level``.  The peripheral is a pure API: summaries carry
    no UI link (``replay_url`` was removed together with the console).
    """
    decision = event["decision"]
    jev = event["jev"]
    request = event["request"]
    payload = {
        "id": event["id"], "ts": event["ts"],
        "analysis_input": request["analysis_input"],
        # 拷贝一份事实对象：列表/详情投影的调用方改不到已存储的事件。
        "request_facts": deepcopy(request["request_facts"]),
        "decision": "route", "model": decision["model"],
        "upstream_model": decision["upstream_model"],
        "target_id": decision["target_id"], "tree_id": decision["tree_id"],
        "tree_revision": decision["tree_revision"],
        "graph_selection": decision["graph_selection"],
        "selection_reason": decision["selection_reason"],
        "fallback_reason": decision["fallback_reason"],
        "sticky_hit": decision["sticky_hit"],
        "session_hash": request["session_hash"],
        "policy_path": decision["policy_path"],
        "reasoning": decision["reasoning"],
        "reasoning_warning": decision["reasoning_warning"],
        "routing_ms": decision["routing_ms"], "waves": decision["waves"],
        "outcome_state": decision["status"],
        "jev_model": jev["model"], "jev_choice": jev["choice"],
        "jev_top": jev["top"], "jev_margin": jev["margin"], "jev_ms": jev["ms"],
        "jev_probabilities": jev["probabilities"],
        "trace": event["trace"], "answers": event.get("answers", {}),
        "node_labels": event.get("node_labels", {}),
    }
    payload["can_replay"] = supports_decision_replay(event)
    if not payload["can_replay"]:
        payload["detail_level"] = LITTLE_DETAIL_LEVEL
    return payload


def replay_payload(event):
    """The replay projection: ``tree``/``trace``/``request`` from the same event.

    The embedded ``graph`` is the graph the decision actually used, so replay
    keeps working after the current graph is later edited or deleted and never
    reads the current graph or any snapshot table.  Only schema 5 events carry
    that graph; a schema 6 little record has no replay snapshot.
    """
    if not supports_decision_replay(event):
        raise ValueError("decision event has no replay snapshot")
    return {
        "request_id": event["id"], "tree": event["graph"],
        "trace": event["trace"], "request": event["request"],
        "decision": event["decision"], "answers": event["answers"],
        "node_labels": event["node_labels"],
    }
