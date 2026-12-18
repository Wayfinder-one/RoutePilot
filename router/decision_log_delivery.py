"""Console cache-first delivery; remote storage is never a page read source."""
import asyncio
import logging
import time

from router.decision_event_dispatcher import (
    BoundedEventDispatcher, EmitResult, OversizeEvent,
)
from router.decision_events import DecisionEventTooLarge, encode_decision_event
from router.decision_log_limits import (
    DEFAULT_CACHE_BYTES_LIMIT, DEFAULT_CACHE_LIMIT, VICTORIA_LINE_LIMIT,
    validate_victoria_line_limit,
)
from router.decision_log_recovery import VictoriaLogsRecovery
from router.decision_log_store import (
    DecisionLogSnapshot, DecisionLogStore, MemoryDecisionLogStore,
)
from router.decision_log_store_victoria import (
    VictoriaLogsDecisionLogStore, encode_victoria_event,
)

logger = logging.getLogger(__name__)


class VictoriaLogsSender:
    """Wrap validated events as VictoriaLogs lines and write them best-effort.

    The sender owns a :class:`BoundedEventDispatcher` for the bounded queue, the
    single worker, the counters and the five-second shutdown budget; it adds only
    the line encoding, the remote ``write_line`` and the 30-second rate-limited
    warning. ``level="little"`` projects only the **remote** copy onto the
    compact schema 6 form: the managed cache event and the ``encoded_event``
    handed over by the receive path stay the complete schema 5 event. The
    default single-line bound is ``VICTORIA_LINE_LIMIT``. A smaller remote
    budget may reject a wrapped line while retaining the complete cached event.
    """

    def __init__(self, remote: VictoriaLogsDecisionLogStore, *, level: str = "full",
                 max_line_size_bytes: int = VICTORIA_LINE_LIMIT):
        self.remote = remote
        self.level = level
        self.dispatcher = BoundedEventDispatcher(
            self._encode, self._post,
            event_bytes_limit=validate_victoria_line_limit(max_line_size_bytes))
        self._next_warning = 0.0
        self._remote_closed = False
        self._close_task: asyncio.Task | None = None

    @property
    def queued_bytes(self) -> int:
        return self.dispatcher.queued_bytes

    @property
    def queued_events(self) -> int:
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

    def _encode(self, item) -> bytes:
        event, encoded_event = item
        try:
            return encode_victoria_event(event, encoded_event, level=self.level)
        except DecisionEventTooLarge:
            # 行越界：dispatcher 只记 dropped_oversize，不重算任何字节。
            raise OversizeEvent() from None

    def _warn(self, reason: str) -> None:
        now = time.monotonic()
        if now >= self._next_warning:
            self._next_warning = now + 30
            logger.warning(
                "VictoriaLogs delivery %s; failed=%d dropped=%d queued=%d bytes=%d "
                "oversize=%d dropped_bytes=%d line_limit=%d",
                reason, self.failed_events, self.dropped_events,
                self.queued_events, self.queued_bytes, self.dropped_oversize,
                self.dropped_bytes, self.event_bytes_limit)

    def emit(self, event: dict, *, encoded_event: bytes | None = None) -> None:
        """Enqueue one already validated event; reuse its canonical encoding.

        ``encoded_event`` is :func:`encode_decision_event`'s output for the same
        event: the receive path produces it once for cache accounting and hands
        it over, so this sender never validates/serialises the event again.
        """
        result = self.dispatcher.emit((event, encoded_event))
        if result is EmitResult.OVERSIZE:
            # 行预算越界（编码期或单条上限）：计数并告警，绝不静默改变预算（设计 §6.2）。
            self._warn("oversize")
        elif result is EmitResult.INVALID:
            self._warn("invalid")
        elif result is EmitResult.DROPPED:
            self._warn("dropped")

    async def _post(self, payload: bytes) -> None:
        try:
            await self.remote.write_line(payload)
        except Exception:
            self._warn("failed")
            raise

    async def start(self) -> None:
        await self.dispatcher.start()

    async def close(self) -> None:
        if self._close_task is None:
            self._close_task = asyncio.create_task(self._close_once())
        await asyncio.shield(self._close_task)

    async def _close_once(self) -> None:
        previous = self.dropped_events
        try:
            await self.dispatcher.close()
        finally:
            if self.dropped_events > previous:
                self._warn("shutdown dropped")
            if not self._remote_closed:
                self._remote_closed = True
                await self.remote.aclose()


class CachedDecisionLogStore(DecisionLogStore):
    """Always cache full events; optionally enqueue remote delivery, no readback.

    In VictoriaLogs mode the same instance also owns the one-shot startup
    recovery: it starts **after** the sender (so live delivery is already
    draining) and is stopped **before** the sender closes its remote client.
    Memory mode has no sender, so it creates no recovery and issues no query.
    A sender configured with ``level="little"`` still receives the complete
    schema 5 event and its canonical encoding: only the remote line is compact.
    """

    def __init__(self, cache_limit: int = DEFAULT_CACHE_LIMIT,
                 cache_bytes_limit: int = DEFAULT_CACHE_BYTES_LIMIT,
                 sender: VictoriaLogsSender | None = None):
        self.cache = MemoryDecisionLogStore(cache_limit, cache_bytes_limit)
        self.sender = sender
        self.recovery = (
            VictoriaLogsRecovery(self.cache, sender.remote)
            if sender is not None else None)

    async def start(self) -> None:
        if self.sender is not None:
            await self.sender.start()
            await self.recovery.start()

    async def add(self, event: dict, *, encoded: bytes | None = None) -> dict:
        """Cache the single managed copy, fan out synchronously, return it.

        ``encoded`` is the canonical encoding of ``event`` when the caller already
        produced it (it validated the event); otherwise this store produces it
        exactly once here. The cache takes the one deep copy and returns the
        event it retained; the sender reuses that same object and the same bytes
        for its line, so a caller mutating the original after ``add()`` returns
        can never change what is cached or delivered.
        """
        encoded = encoded if encoded is not None else encode_decision_event(event)
        managed = await self.cache.add(event, encoded=encoded)
        if self.sender is not None:
            self.sender.emit(managed, encoded_event=encoded)
        return managed

    async def snapshot(self) -> DecisionLogSnapshot:
        return await self.cache.snapshot()

    async def get(self, event_id: str) -> dict | None:
        return await self.cache.get(event_id)

    async def stats(self, snapshot: DecisionLogSnapshot | None = None) -> dict:
        return await self.cache.stats(snapshot)

    async def aclose(self) -> None:
        # 恢复必须先退出，之后才能排空发送队列并关闭远端客户端。
        if self.recovery is not None:
            await self.recovery.aclose()
        if self.sender is not None:
            await self.sender.close()
