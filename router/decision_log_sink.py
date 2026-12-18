"""决策事件输出 sink：``logging.type=routepilot`` 的 best-effort 异步 HTTP 输出。

内核只输出决策事件，不保存最近日志。本模块是唯一输出
实现：``routepilot`` 把事件 POST 到配置的外部日志接口，``disabled`` 表示显式
关闭并丢弃事件。语义固定为 best-effort：

* ``emit()`` 同步且永不阻塞、永不抛异常：事件用
  :func:`router.decision_events.encode_decision_event` 编码一次，编码后的 bytes
  进入 :class:`router.decision_event_dispatcher.BoundedEventDispatcher` 的队列。
  队列条数/字节上限、单条 ``MAX_DECISION_EVENT_BYTES`` 上限、丢弃/失败/成功计数
  和五秒整体关闭预算都由该 dispatcher 持有；sink 只提供编码、HTTP 投递与本模块
  的观测名。
* 后台 worker 直接 POST 队列里的那些 bytes（``content=payload``，
  ``Content-Type: application/json``），不做第二次序列化，超时取
  ``settings.timeout_ms / 1000``；连接错误或非 2xx 只累加 ``failed_events``，
  不重试、不落盘、不把异常抛回调用方。
* sink 不保留任何最近事件副本：最近日志只存在于 Console 的决策日志缓存
  （双预算，默认 100 条 / 64MiB；VictoriaLogs 模式启动时恢复最近可见窗口）。

本模块属于内核：不读 SQLite、不依赖 FastAPI；HTTP 客户端由调用方注入。
"""
from __future__ import annotations

import json

from router.decision_event_dispatcher import (
    BoundedEventDispatcher,
    OversizeEvent,
    CLOSE_TIMEOUT_SECONDS as DISPATCHER_CLOSE_TIMEOUT_SECONDS,
    QUEUE_BYTES_LIMIT as DISPATCHER_QUEUE_BYTES_LIMIT,
    QUEUE_LIMIT as DISPATCHER_QUEUE_LIMIT,
)
from router.decision_events import DecisionEventTooLarge, encode_decision_event
from router.decision_log_limits import MAX_DECISION_EVENT_BYTES

#: 队列内存的字节预算；构造时读取本模块名字（测试可替换为小值）。
QUEUE_BYTES_LIMIT = DISPATCHER_QUEUE_BYTES_LIMIT
#: 关闭时排空队列的整体 deadline；构造时读取本模块名字（同上）。
CLOSE_TIMEOUT_SECONDS = DISPATCHER_CLOSE_TIMEOUT_SECONDS


def _encoded_size(event: dict) -> int:
    """与 ``encode_decision_event`` 相同的字节口径（仅编码拒绝时用于观测计数）。"""
    return len(json.dumps(event, ensure_ascii=False, allow_nan=False).encode("utf-8"))


class DecisionEventSink:
    """Bounded, non-blocking, best-effort decision event sink.

    ``type="disabled"`` 的 sink 不接收事件、不启动 worker，``emit()`` 直接返回。
    Failed/dropped 只作为运行观测计数，不构成内核日志系统，也不回放事件。
    """

    #: 队列条数上限。
    QUEUE_LIMIT = DISPATCHER_QUEUE_LIMIT

    def __init__(self, settings, http):
        if settings.type not in {"routepilot", "disabled"}:
            raise ValueError(
                "logging.type must be routepilot or disabled, "
                f"got {settings.type!r}")
        self.type = settings.type
        self.url = settings.url
        self.timeout_seconds = settings.timeout_ms / 1000.0
        self._http = http
        self.dispatcher = BoundedEventDispatcher(
            self._encode, self._post,
            queue_limit=self.QUEUE_LIMIT,
            queue_bytes_limit=QUEUE_BYTES_LIMIT,
            event_bytes_limit=MAX_DECISION_EVENT_BYTES,
            close_timeout_seconds=CLOSE_TIMEOUT_SECONDS,
        )

    @property
    def enabled(self) -> bool:
        return self.type == "routepilot"

    @property
    def queued_bytes(self) -> int:
        """Bytes currently sitting in the queue (0 for a disabled sink)."""
        return self.dispatcher.queued_bytes

    @property
    def queued_events(self) -> int:
        """Events currently sitting in the queue (0 for a disabled sink)."""
        return self.dispatcher.queued_events

    @property
    def queue_bytes_limit(self) -> int:
        return self.dispatcher.queue_bytes_limit

    @queue_bytes_limit.setter
    def queue_bytes_limit(self, value: int) -> None:
        self.dispatcher.queue_bytes_limit = value

    @property
    def event_bytes_limit(self) -> int:
        return self.dispatcher.event_bytes_limit

    @event_bytes_limit.setter
    def event_bytes_limit(self, value: int) -> None:
        self.dispatcher.event_bytes_limit = value

    @property
    def close_timeout_seconds(self) -> float:
        return self.dispatcher.close_timeout_seconds

    @close_timeout_seconds.setter
    def close_timeout_seconds(self, value: float) -> None:
        self.dispatcher.close_timeout_seconds = value

    @property
    def dropped_events(self) -> int:
        return self.dispatcher.dropped_events

    @property
    def dropped_bytes(self) -> int:
        return self.dispatcher.dropped_bytes

    @property
    def dropped_oversize(self) -> int:
        return self.dispatcher.dropped_oversize

    @property
    def dropped_invalid(self) -> int:
        return self.dispatcher.dropped_invalid

    @property
    def failed_events(self) -> int:
        return self.dispatcher.failed_events

    @property
    def sent_events(self) -> int:
        return self.dispatcher.sent_events

    async def start(self) -> None:
        """Start the delivery worker (idempotent; disabled sinks stay inert)."""
        if self.enabled:
            await self.dispatcher.start()

    def emit(self, event: dict) -> None:
        """Encode one event once and enqueue its bytes without ever blocking."""
        if self.enabled:
            self.dispatcher.emit(event)

    async def close(self) -> None:
        """Stop accepting events, then drain the batch already queued."""
        if self.enabled:
            await self.dispatcher.close()

    def _encode(self, event: dict) -> bytes:
        try:
            return encode_decision_event(event)
        except DecisionEventTooLarge:
            # 编码越界：把同口径字节数交给 dispatcher 记 dropped_bytes。
            raise OversizeEvent(size=_encoded_size(event)) from None

    async def _post(self, payload: bytes) -> None:
        response = await self._http.post(
            self.url, content=payload,
            headers={"Content-Type": "application/json"},
            timeout=self.timeout_seconds)
        if response.status_code >= 300:
            # 非 2xx 只算一次失败；dispatcher 计数后继续处理下一条。
            raise RuntimeError(f"decision log POST HTTP {response.status_code}")


def create_decision_sink(settings, http):
    """Build the sink for the configured ``logging.type`` (routepilot/disabled)."""
    return DecisionEventSink(settings, http)
