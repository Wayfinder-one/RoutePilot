"""Peripheral decision-log read API and the kernel event receiver.

The peripheral always reads recent stored events (full schema 5 or compact
schema 6 little) from its configured memory cache, under two budgets
(``cache_limit`` events / ``cache_bytes_limit`` bytes, 100 / 64MiB by default).
logging.store=victorialogs adds background delivery and one-shot startup
recovery, never remote page reads. Lists and overview cover the configured cache
window.
The public API keeps its paths and response
shapes and the ``ring_size``/``ring_limit``/``ring_bytes``/``byte_limit`` fields
never disclose which store is behind them.  There is no database and no graph
snapshot table.
Everything here is a projection of the store's recent window:

* ``GET /admin/requests/recent`` returns the list projection (no embedded graph,
  no per-request trace): each row carries a compact ``stages`` chain for the
  table, and the full trace is read only for the one row the operator expands;
* ``GET /admin/requests/{id}/detail`` returns one row's complete presentation
  (trace/answers/node_labels) from the same retained event;
* ``GET /admin/requests/{id}/replay`` returns ``tree``/``trace``/``request`` all
  read from the same stored event;
* ``GET /admin/overview`` counts the retained window events only;
* ``GET /admin/changes`` keeps reading the peripheral change repository (it is
  the open-source audit ledger, spec §4.3.2/§4.3.4 — not a decision log);
* ``POST /admin/requests/export`` exports canonical VictoriaLogs NDJSON lines
  from one retained-window snapshot at the configured detail level;
  selection/eviction never triggers readback.
* ``POST /internal/v1/decision-logs`` is the kernel's event feed.  It is mounted
  only on the peripheral's separate internal listener
  (``router.api.internal_app``), outside ``/admin`` on purpose: the kernel posts
  events without any user credential, and the public console listener answers 404
  for this path.  Events over ``MAX_DECISION_EVENT_BYTES`` are 413, any other
  invalid event is 422.

Evicted/unknown replays are 404; a retained little record answers the same 404
because it carries no replay snapshot. Remote delivery failure never changes
cache reads. The cache is volatile: memory mode restarts empty, while
VictoriaLogs mode merges the newest already-visible events back once at startup
(restored events are never re-delivered). Runtime evictions are not re-fetched.
The legacy store-unavailable exception mapping remains for explicitly injected
stores.
"""
from __future__ import annotations

import json
import math
import sqlite3
from datetime import datetime, timezone
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from pydantic import BaseModel, ConfigDict, Field, StringConstraints

from router.api.deps import get_conn
from router.api.request_presenter import present_record, stage_summary
from router.decision_events import (
    DecisionEventTooLarge,
    decode_decision_event,
    replay_payload,
    summary_payload,
    supports_decision_replay,
)
from router.decision_log_limits import MAX_CACHE_LIMIT, MAX_DECISION_EVENT_BYTES
from router.decision_log_store_victoria import encode_victoria_event
from router.store.repositories import ChangeRepo

router = APIRouter()
#: 内核 → 外围的事件接收口；由外围应用单独挂载到 ``/internal/v1``（不在 /admin 管理面，也不做身份校验）。
internal_router = APIRouter()

#: 与旧 request logger 相同的置信度分桶（概览只统计保留的事件）。
CONF_BUCKETS = 5
#: 决策没走正常 target 选择时的 selection_reason（与 fallback_reason 一起计兜底）。
FALLBACK_SELECTION_REASONS = frozenset({"error_fallback", "fallback", "otherwise"})
#: 导出选择上限等于缓存条数上限；限制在去重前对原始 ids 数组执行。
MAX_EXPORT_IDS = MAX_CACHE_LIMIT
ExportId = Annotated[str, StringConstraints(min_length=1, max_length=128)]


class ExportSelectionIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    ids: list[ExportId] | None = Field(default=None, max_length=MAX_EXPORT_IDS)


@internal_router.post("/decision-logs")
async def receive_decision_log(request: Request):
    """Decode one kernel event with the shared bound and hand it to the log store."""
    length = request.headers.get("content-length")
    if length and length.isdigit() and int(length) > MAX_DECISION_EVENT_BYTES:
        raise HTTPException(413, detail="request_too_large")
    buffer = bytearray()
    async for chunk in request.stream():
        buffer.extend(chunk)
        if len(buffer) > MAX_DECISION_EVENT_BYTES:
            raise HTTPException(413, detail="request_too_large")
    try:
        event = decode_decision_event(bytes(buffer))
    except DecisionEventTooLarge:
        # 超过统一事件上限：413，不再使用独立的 10MiB 决策事件上限。
        raise HTTPException(413, detail="request_too_large") from None
    except ValueError:
        # JSON 解析、schema 5、结构与密钥扫描失败都属于同一个 422。
        raise HTTPException(422, detail="invalid_decision_event") from None
    try:
        await request.app.state.decision_logs.add(event)
    except ValueError:
        # 结构/版本/密钥校验失败的事件整体拒绝，不给最近列表留半条脏事件。
        raise HTTPException(422, detail="invalid_decision_event") from None
    return {"ok": True}


def _json_response(payload) -> Response:
    """Serialise one already-plain payload without FastAPI's recursive encoder.

    ``jsonable_encoder`` walks the whole response in Python (about 70 ms for a
    1 MiB list on the deployment pod); every field here is a dict/list/str/number
    produced by the presenters, so the stdlib encoder is both safe and much
    faster.  ``no-store`` keeps a refreshed window out of the browser cache.
    """
    body = json.dumps(
        payload, ensure_ascii=False, separators=(",", ":"), allow_nan=False,
    ).encode("utf-8")
    return Response(
        content=body,
        media_type="application/json",
        headers={"Cache-Control": "no-store"},
    )


def _list_payload(event: dict) -> dict:
    """The list projection: decision facts + compact stage chain, no trace.

    ``present_record`` needs the trace to label ``otherwise``/``error_fallback``
    correctly, so the full projection is built first and only then reduced.
    ``answers``/``node_labels`` are detail-only and are never read by the list.
    """
    payload = present_record(summary_payload(event))
    trace = payload.pop("trace", [])
    payload.pop("answers", None)
    payload.pop("node_labels", None)
    payload["stages"] = stage_summary(trace)
    return payload


@router.get("/requests/recent")
async def recent_requests(request: Request, limit: int | None = Query(default=None, ge=1)):
    """Recent decision events, newest first, as compact page-ready summaries.

    The list and its ``window`` metadata come from **one** snapshot: no second
    cache read and no deep copy of the retained events (设计 §7.2).  Rows carry
    the collapsed ``stages`` chain instead of the full trace; opening one row
    reads just that event from ``/admin/requests/{id}/detail``.
    """
    snapshot = await request.app.state.decision_logs.snapshot()
    window = snapshot.stats()
    events = snapshot.events if limit is None else snapshot.events[:limit]
    return _json_response({
        "requests": [_list_payload(event) for event in events],
        "window": window,
    })


@router.get("/requests/{request_id:path}/detail")
async def request_detail(request_id: str, request: Request):
    """One row's full presentation, read from the same retained event.

    This is the lazy follow-up to the compact list: only the expanded row pays
    for its complete trace (and little-record key steps), never the whole page.
    An evicted/unknown id is 404, matching replay.
    """
    event = await request.app.state.decision_logs.get(request_id)
    if event is None:
        raise HTTPException(404, detail="unknown request")
    return _json_response(present_record(summary_payload(event)))


@router.post(
    "/requests/export",
    response_class=Response,
    responses={200: {"content": {"application/x-ndjson": {}}}},
)
async def export_decision_logs(payload: ExportSelectionIn, request: Request):
    """Export canonical VictoriaLogs NDJSON lines from one retained-window snapshot.

    Every line follows the current ``logging.victorialogs.level``: in ``little``
    mode live events are projected onto schema 6, while restored schema 6 history
    is always exported as-is (never promoted to a full event).
    """
    if payload.ids is not None and not payload.ids:
        raise HTTPException(400, detail="empty_selection")

    snapshot = await request.app.state.decision_logs.snapshot()
    if payload.ids is None:
        selected = snapshot.events
        missing = 0
    else:
        requested = set(payload.ids)
        selected = tuple(
            event for event in snapshot.events if event["id"] in requested
        )
        found = {event["id"] for event in selected}
        missing = len(requested - found)

    level = request.app.state.catalog.logging.victorialogs_level
    body = b"".join(
        encode_victoria_event(event, level=level) for event in selected)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    return Response(
        content=body,
        media_type="application/x-ndjson; charset=utf-8",
        headers={
            "Content-Disposition": (
                'attachment; filename="routepilot-decision-logs-'
                f'{stamp}.ndjson"'
            ),
            "Cache-Control": "no-store",
            "X-RoutePilot-Event-Count": str(len(selected)),
            "X-RoutePilot-Missing-Ids": str(missing),
        },
    )


@router.get("/requests/{request_id:path}/replay")
async def request_replay(request_id: str, request: Request):
    """One replay from the event's own graph/trace/request (never the current tree).

    A missing/evicted event and a retained schema 6 little record both answer 404
    ``unknown request``: the external contract stays identical, but a little
    record never had a replay snapshot to begin with.
    """
    event = await request.app.state.decision_logs.get(request_id)
    if event is None or not supports_decision_replay(event):
        raise HTTPException(404, detail="unknown request")
    return replay_payload(event)


@router.get("/requests/stats")
async def request_stats(request: Request):
    snapshot = await request.app.state.decision_logs.snapshot()
    return snapshot.stats()


#: 开源保留（spec §4.3.2/§4.3.4）：``changes`` 审计账本的读侧。它不属于决策日志
#: （决策日志只读内存窗口），而是 Peripheral SQLite 的目录/用户/JEV 代理写审计。
@router.get("/changes")
def get_changes(limit: int = 50, conn: sqlite3.Connection = Depends(get_conn)):
    return {"changes": ChangeRepo(conn).list(limit)}


@router.get("/overview")
async def get_overview(request: Request):
    """Overview: counts/statistics over the store's retained recent window.

    Every field is a projection of the **same** full-cache snapshot, never of
    separate reads and never of a zero-filled time series: the window only
    contains hours/models that actually appear in the retained events.
    ``snapshot.stats()`` supplies ``started_at`` / ``ring_size`` / ``ring_limit``
    / ``ring_bytes`` / ``byte_limit`` for that snapshot and the cache start.
    ``routing_ms``/``jev.top`` averages only count usable numeric samples
    (``null``, booleans and non-numeric strings are skipped); with no samples
    they are ``null`` instead of a fabricated 0.  ``summary.jev_calls``/
    ``jev_failures`` count the window's trace ``wave`` events: one wave = one
    ``choose_many`` decision-service call attempt, and a truthy ``failed`` flag
    marks a failed attempt.  When JEV is unconfigured no HTTP request is sent
    but the wave still fails, so ``jev_failures`` counts it.
    ``summary.jev_last`` is the health verdict source: the newest retained event
    that contains a wave, and that event's **last** wave (requests are read
    newest first), so the console can report the most recent call instead of
    turning any old failure into ERROR.  A window with no wave at all keeps it
    ``null``.  Provider lookup uses the graph embedded in each event; a model
    missing from that graph stays ``null`` rather than inventing one.
    """
    # 同一个稳定快照：事件与 window 统计一起取出，避免第二次读取插进新事件后
    # 出现 total=19 与 window.ring_size=100（配置窗口）自相矛盾的响应，也不深拷贝任何事件。
    snapshot = await request.app.state.decision_logs.snapshot()
    events = snapshot.events
    window = snapshot.stats()

    daily: dict[str, int] = {}
    routes: dict[str, int] = {}
    confidence = [0] * CONF_BUCKETS
    sticky = 0
    hourly: dict[str, dict[str, int]] = {}
    models: dict[str | None, dict] = {}
    providers: dict[str | None, int] = {}
    trees: dict[str | None, dict] = {}
    routing_samples: list[float] = []
    top_samples: list[float] = []
    jev_calls = 0
    jev_failures = 0
    jev_last: dict | None = None
    success = failed = fallback_count = 0

    for event in events:
        ts = str(event.get("ts") or "")
        day = ts[:10]
        if day:
            daily[day] = daily.get(day, 0) + 1
        decision = event["decision"]
        model = decision.get("model")
        routes[model or "(none)"] = routes.get(model or "(none)", 0) + 1
        if decision.get("sticky_hit"):
            sticky += 1
        top = _numeric_sample(event["jev"].get("top"))
        if top is not None:
            top_samples.append(top)
            index = min(CONF_BUCKETS - 1, max(0, int(top * CONF_BUCKETS)))
            confidence[index] += 1

        status = decision.get("status")
        if status == "completed":
            success += 1
        elif status == "routing_error":
            failed += 1
        is_fallback = _is_fallback(decision)
        if is_fallback:
            fallback_count += 1

        routing_ms = _numeric_sample(decision.get("routing_ms"))
        if routing_ms is not None:
            routing_samples.append(routing_ms)

        # 1 个 wave 事件 = 1 次 choose_many（决策服务）调用尝试；JEV 未配置时
        # 不发 HTTP 请求，但该 wave 仍记 failed，所以 jev_failures 会计入。
        # failed 为真即计失败（jev_calls 含失败的尝试）。
        waves = [
            item for item in event["trace"]
            if isinstance(item, dict) and item.get("event") == "wave"
        ]
        jev_calls += len(waves)
        jev_failures += sum(1 for item in waves if item.get("failed"))
        # 事件按新到旧遍历：第一段 wave 就是最近一次决策服务调用所在的请求；
        # 同一请求内取最后一个 wave（重试后的结果）作为该请求的最终调用结果。
        if jev_last is None and waves:
            jev_last = {
                "ts": ts or None,
                "failed": bool(waves[-1].get("failed")),
            }

        hour = ts[:13]
        if hour:
            bucket = hourly.setdefault(hour, {"count": 0, "fallback": 0})
            bucket["count"] += 1
            bucket["fallback"] += int(is_fallback)

        model_key = model if isinstance(model, str) else None
        provider = _event_provider(event, model_key)
        entry = models.setdefault(model_key, {"count": 0, "provider": None})
        entry["count"] += 1
        if entry["provider"] is None and provider is not None:
            entry["provider"] = provider
        providers[provider] = providers.get(provider, 0) + 1

        tree_id = decision.get("tree_id")
        tree_key = tree_id if isinstance(tree_id, str) else None
        tree = trees.setdefault(tree_key, {"count": 0, "failed": 0})
        tree["count"] += 1
        tree["failed"] += int(status == "routing_error")

    requests = len(events)
    return {
        # ── 原有字段（保持原有语义与排序） ──────────────────────────────
        "daily": [{"d": day, "count": daily[day]} for day in sorted(daily)],
        "routes": [
            {"model": model, "count": count}
            for model, count in sorted(routes.items(), key=lambda item: -item[1])
        ],
        "total": requests,
        "sticky": sticky,
        "confidence": [
            {"lo": index / CONF_BUCKETS, "hi": (index + 1) / CONF_BUCKETS,
             "count": confidence[index]}
            for index in range(CONF_BUCKETS)
        ],
        "confidence_since": window["started_at"],
        # ── 真实窗口聚合（同一批事件；无样本为 null，不补零） ────────────
        "window": window,
        "summary": {
            "requests": requests,
            "avg_routing_ms": _mean(routing_samples),
            "success": success,
            "failed": failed,
            "fallback": fallback_count,
            "route_success_rate": (success / requests) if requests else None,
            "jev_avg_top": _mean(top_samples),
            "jev_calls": jev_calls,
            "jev_failures": jev_failures,
            "jev_last": jev_last,
        },
        "hourly": [
            {"hour": hour, "count": hourly[hour]["count"],
             "fallback": hourly[hour]["fallback"]}
            for hour in sorted(hourly)
        ],
        "models": [
            {"model": model, "provider": entry["provider"],
             "count": entry["count"],
             "share": entry["count"] / requests if requests else None}
            for model, entry in sorted(
                models.items(), key=lambda item: (
                    -item[1]["count"], item[0] is None, item[0] or ""))
        ],
        "providers": [
            {"provider": provider, "count": count,
             "share": count / requests if requests else None}
            for provider, count in sorted(
                providers.items(), key=lambda item: (
                    -item[1], item[0] is None, item[0] or ""))
        ],
        "trees": [
            {"tree_id": tree_id, "count": entry["count"],
             "failed": entry["failed"]}
            for tree_id, entry in sorted(
                trees.items(), key=lambda item: (
                    -item[1]["count"], item[0] is None, item[0] or ""))
        ],
    }


def _numeric_sample(value) -> float | None:
    """可转 float 的统计样本；``null``、布尔与非数值字符串返回 ``None``。"""
    if value is None or isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return number if math.isfinite(number) else None


def _mean(samples: list[float]) -> float | None:
    return sum(samples) / len(samples) if samples else None


def _is_fallback(decision: dict) -> bool:
    """兜底：显式 fallback_reason 为真，或选择原因落在兜底集合里。"""
    return bool(decision.get("fallback_reason")) \
        or decision.get("selection_reason") in FALLBACK_SELECTION_REASONS


def _event_provider(event: dict, model: str | None) -> str | None:
    """从事件内嵌图 ``backends.models`` 反查模型的实际 provider（缺失 null）。"""
    if not model:
        return None
    graph = event.get("graph")
    backends = graph.get("backends") if isinstance(graph, dict) else None
    entries = backends.get("models") if isinstance(backends, dict) else None
    if not isinstance(entries, list):
        return None
    for entry in entries:
        if not isinstance(entry, dict) or entry.get("id") != model:
            continue
        provider = entry.get("provider")
        return provider if isinstance(provider, str) else None
    return None
