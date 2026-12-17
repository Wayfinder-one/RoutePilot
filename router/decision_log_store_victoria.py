"""VictoriaLogs 低层传输/格式适配：后台发送写入，启动恢复有界读取。

本类**不实现** :class:`~router.decision_log_store.DecisionLogStore`：Console
页面只读内存缓存快照（设计 §7.2），远端只承担两件事——后台发送器通过
:meth:`write_line` 投递统一编码行，启动恢复通过 :meth:`load_recent` 一次性
读取最近窗口。这里没有页面读取接口（``recent``/``get``/``stats``/``add``），
恢复窗口不再固定 20 条：条数由调用方按 ``cache_limit`` 传入，只受
:meth:`load_recent` 的 1～1000 上界约束。

恢复读取的契约（设计 §8.2）：``load_recent(limit)`` 只接受 1～1000 的整数，
查询先按外层 ``schema_version`` 只选当前 schema 5/6 行（``CURRENT_SCHEMA_FILTER``），
再取 ``cache_limit`` 条按 ``_time`` 倒序的事件；NDJSON 的每一行都经
:func:`router.decision_events.decode_stored_decision_event` 做结构、事件
大小和密钥校验，接受 schema 5 完整事件与 schema 6 little 精简事件；任意一行
非法即整批抛 :class:`~router.decision_log_store.DecisionLogStoreUnavailable`，
绝不返回半批结果。升级前的 schema 3/4 行没有外层 ``schema_version`` 字段，在
LogsQL 侧就被排除，绝不进入解码器。合法空响应视为成功。内部实时接收口的
schema 5 限定不在本模块，仍由
:func:`router.decision_events.decode_decision_event` 负责。

错误语义：写入/查询非 2xx、超时、传输错误、损坏响应一律抛
``DecisionLogStoreUnavailable``；绝不返回空列表、绝不伪造 404，也绝不回退
内存实现。``httpx.AsyncClient`` 由应用生命周期统一 ``aclose()``；本模块不创建
后台任务、不重试、不缓存。
"""
from __future__ import annotations

import json

import httpx

from router.decision_events import (
    EVENT_TYPE,
    LITTLE_SCHEMA_VERSION,
    SCHEMA_VERSION,
    DecisionEventTooLarge,
    build_little_decision_event,
    decode_stored_decision_event,
    encode_decision_event,
    encode_little_decision_event,
    encode_stored_decision_event,
)
from router.decision_log_limits import MAX_DECISION_EVENT_BYTES, VICTORIA_LINE_LIMIT
from router.decision_log_store import DecisionLogStoreUnavailable

#: 固定流边界：发送与恢复读取都限定在这条流内。
STREAM_FILTER = f'{{event_type="{EVENT_TYPE}"}}'
#: 恢复读取的当前 schema 边界：升级前的 3/4 行没有外层 ``schema_version``，
#: 由 LogsQL 在解码前排除；解码器本身也只接受这两个版本。
CURRENT_SCHEMA_FILTER = (
    f"(schema_version:={SCHEMA_VERSION} OR "
    f"schema_version:={LITTLE_SCHEMA_VERSION})"
)


def encode_victoria_event(
        event: dict, encoded_event: bytes | None = None, *, level: str = "full") -> bytes:
    """Wrap one event as a bounded NDJSON VictoriaLogs line at the given level.

    ``level="little"`` projects a live schema 5 event onto the schema 6 compact
    form; an event that is already schema 6 always stays compact regardless of
    the configured level (restored history is never silently promoted to full).
    ``encoded_event`` lets a caller that just produced the canonical bytes reuse
    them instead of validating/serialising the event again; the raw-event bound
    is re-checked here because that argument may come from a different call path.

    The outer line carries the ``schema_version`` of the event actually stored
    (6 for every compact line, 5 for a full line), so recovery can select the
    current schemas before decoding and pre-upgrade rows stay invisible.
    """
    if level not in {"full", "little"}:
        raise ValueError("VictoriaLogs level must be full or little")
    schema_version = event.get("schema_version") if isinstance(event, dict) else None
    if schema_version == LITTLE_SCHEMA_VERSION:
        stored_schema_version = LITTLE_SCHEMA_VERSION
        encoded = (encoded_event if encoded_event is not None
                   else encode_stored_decision_event(event))
    elif level == "little":
        stored_schema_version = LITTLE_SCHEMA_VERSION
        # encoded_event (when present) is the canonical full encoding, so the
        # full event was already validated; only the projection needs the gate.
        compact = build_little_decision_event(
            event, validated=encoded_event is not None)
        encoded = encode_little_decision_event(compact, validated=True)
    else:
        stored_schema_version = SCHEMA_VERSION
        encoded = (encoded_event if encoded_event is not None
                   else encode_decision_event(event))
    if len(encoded) > MAX_DECISION_EVENT_BYTES:
        raise DecisionEventTooLarge("decision event exceeds 1MiB")
    line = json.dumps({
        "_time": event["ts"],
        "_msg": encoded.decode("utf-8"),
        "event_type": EVENT_TYPE,
        "event_id": event["id"],
        "schema_version": stored_schema_version,
    }, ensure_ascii=False, allow_nan=False).encode("utf-8") + b"\n"
    if len(line) > VICTORIA_LINE_LIMIT:
        raise DecisionEventTooLarge("VictoriaLogs line exceeds computed bound")
    return line


class VictoriaLogsDecisionLogStore:
    """Decision events stored in an external VictoriaLogs: write + recovery read.

    Transport/format adapter only: the sender posts canonical lines through
    :meth:`write_line`, and startup recovery queries the newest window through
    :meth:`load_recent`.  The client is owned by the application lifecycle.
    """

    def __init__(
        self,
        url: str,
        *,
        timeout_ms: int = 3000,
        username: str = "",
        password: str = "",
        client: httpx.AsyncClient | None = None,
    ) -> None:
        self._base_url = url.rstrip("/")
        self._timeout_seconds = timeout_ms / 1000
        #: 注入的 client 也归 store 所有：应用生命周期关闭这一份。
        self._client = client or httpx.AsyncClient(timeout=self._timeout_seconds)
        #: 可选 Basic Auth；用户名缺省表示不带 Authorization 头。
        self._auth = (username, password) if username else None

    # ------------------------------------------------------------------ write
    async def write_line(self, line: bytes) -> None:
        """Send already encoded wire bytes (used by the background sender)."""
        response = await self._post(
            "/insert/jsonline",
            params={
                "_time_field": "_time",
                "_msg_field": "_msg",
                "_stream_fields": "event_type",
            },
            content=line,
            headers={"Content-Type": "application/stream+json"},
        )
        if not response.is_success:
            raise DecisionLogStoreUnavailable(
                f"victorialogs insert HTTP {response.status_code}")

    # ------------------------------------------------------------------- read
    async def load_recent(self, limit: int) -> list[dict]:
        """Newest-first events from the stream, bounded to ``limit`` (1..1000).

        The whole batch is decoded and validated before this returns; one bad
        row makes the batch fail instead of loading a partial result.
        """
        if (isinstance(limit, bool) or not isinstance(limit, int)
                or not 1 <= limit <= 1000):
            raise ValueError("recovery limit must be an integer in [1,1000]")
        query = (
            f'{STREAM_FILTER} {CURRENT_SCHEMA_FILTER} -_msg:"" '
            f'| sort by (_time) desc | limit {limit}'
        )
        return await self._query(query, limit)

    async def aclose(self) -> None:
        await self._client.aclose()

    # ---------------------------------------------------------------- helpers
    async def _post(self, path: str, **kwargs) -> httpx.Response:
        try:
            return await self._client.post(
                f"{self._base_url}{path}",
                timeout=self._timeout_seconds,
                auth=self._auth,
                **kwargs,
            )
        except Exception as exc:  # noqa: BLE001 - 任何客户端失败都是存储不可用
            # 超时、传输错误、以及生命周期末尾 client 已关闭（RuntimeError）：
            # 一律按存储不可用处理（路由层 503），绝不让裸异常变成 500。
            raise DecisionLogStoreUnavailable(
                f"victorialogs {path} request failed: {type(exc).__name__}") from exc

    async def _query(self, query: str, limit: int) -> list[dict]:
        """Run LogsQL and decode NDJSON rows back into validated complete events."""
        response = await self._post(
            "/select/logsql/query",
            data={"query": query, "limit": str(limit)},
        )
        if not response.is_success:
            raise DecisionLogStoreUnavailable(
                f"victorialogs query HTTP {response.status_code}")
        rows = []
        for line in response.text.splitlines():
            if not line.strip():
                continue
            try:
                parsed = json.loads(line)
            except ValueError as exc:
                raise DecisionLogStoreUnavailable(
                    "victorialogs returned malformed NDJSON") from exc
            rows.append(self._decode_row(parsed))
        # 服务端已按 _time 倒序并 limit；这里再排序/截断，保证窗口语义不依赖
        # 服务端是否遵守 limit 参数。
        rows.sort(key=lambda pair: pair[0], reverse=True)
        return [event for _time, event in rows[:limit]]

    @staticmethod
    def _decode_row(row) -> tuple[str, dict]:
        if not isinstance(row, dict) or not isinstance(row.get("_time"), str):
            raise DecisionLogStoreUnavailable(
                "victorialogs returned a row without _time")
        raw = row.get("_msg")
        if not isinstance(raw, str):
            raise DecisionLogStoreUnavailable(
                "victorialogs returned a row without _msg")
        try:
            event = decode_stored_decision_event(raw.encode("utf-8"))
        except ValueError as exc:
            # 损坏/越界/越权事件按存储不可用处理：绝不返回半条或伪造事件。
            raise DecisionLogStoreUnavailable(
                "victorialogs returned an invalid decision event") from exc
        return row["_time"], event
