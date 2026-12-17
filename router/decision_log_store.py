"""外围决策日志的统一异步存储接口与内存实现。

内核只输出事件、不保存最近日志；外围接收端把通过校验的完整事件交给一个
``DecisionLogStore``。默认实现及其投递包装共享同一异步接口：

* :class:`MemoryDecisionLogStore`：默认缓存100条 / 64MiB 完整事件，容量可配置；
  不写磁盘、重启不恢复、超过任一预算淘汰最旧事件；
* :class:`~router.decision_log_delivery.CachedDecisionLogStore`：在同一缓存之上
  可选地异步投递，页面读取仍只走缓存；
* :class:`~router.decision_log_store_victoria.VictoriaLogsDecisionLogStore` 是
  低层传输/查询适配（仅用于投递与启动恢复），不实现本 ABC。

内存实现有两个预算（设计 §7.1）：条数（``cache_limit``）与统一编码后的字节数
（``cache_bytes_limit``）。每次写入后持续淘汰最旧事件，直到两个预算同时满足；
最小字节预算 1MiB 保证任意一条合法事件都能进入空缓存。缓存字节只取
:func:`router.decision_events.encode_stored_decision_event` 的返回长度（按事件自身
schema 编码），不再另立口径。

事件完成校验和写入后视为不可变（设计 §7.2）：``add()`` 接管事件所有权、深拷贝
一次并返回缓存持有的那个受管副本；投递包装只借用它做同步扇出（队列里保存的是
编码后的 bytes，不形成第二条持久化引用）。``snapshot()`` 只在锁内复制 entry 引用
并按 newest-first 组织成 tuple，列表和概览投影直接读同一份快照、不深拷贝任何
事件；``get()`` 只为单条回放深拷贝一条事件，防止调用方改动内部数据。

``merge_restored()``（设计 §8.3）把启动恢复的远端批次并入同一缓存：批次在锁外
按各自 schema 编码，锁内按 ID 去重（实时事件优先、完整事件优先），按事件时间
倒序合并，再应用同一双预算；恢复事件不经过发送器，也不整体替换缓存。恢复批次
可以同时包含 schema 5 完整事件与 schema 6 little 精简事件。

回放由 :func:`router.decision_events.replay_payload` 读取同一条事件里的
``graph``/``trace``/``request``，因此历史回放不依赖当前图或任何快照表；两种后端都返回完整事件，语义一致。

内存实现的并发约定：``add()`` 在事件循环的异步接收端执行，而读取端点虽然现在也
是异步路由，仍在同一事件循环里串行访问 ``deque``；但测试和多线程调用方可能从别的
线程调用，淘汰最旧事件时读迭代会撞上写淘汰（CPython 抛
``RuntimeError: deque mutated during iteration``）。因此所有读写都用同一把
``threading.RLock`` 串行化：每次读取在锁内取到稳定快照；锁顺序固定为“先校验/
编码、后加锁”，持锁时间只覆盖 deque 操作本身。

本模块属于外围：只依赖内核的事件编码函数，不访问 SQLite、FastAPI 或模型上游。
"""
from __future__ import annotations

import threading
from abc import ABC, abstractmethod
from collections import deque
from copy import deepcopy
from dataclasses import dataclass
from datetime import datetime

from router.decision_events import (
    encode_decision_event,
    encode_stored_decision_event,
    supports_decision_replay,
)
from router.decision_log_limits import (
    DEFAULT_CACHE_BYTES_LIMIT,
    DEFAULT_CACHE_LIMIT,
    validate_cache_bytes_limit,
    validate_cache_limit,
)

#: 兼容既有测试的非默认缓存容量；生产默认见 :data:`DEFAULT_CACHE_LIMIT`。
STORE_LIMIT = 20


class DecisionLogStoreUnavailable(RuntimeError):
    """外部决策日志存储不可用（非 2xx、超时、传输或损坏响应）。

    路由层把它映射为 503 ``decision_log_store_unavailable``：绝不退化成空列表、
    伪造 404，也绝不回退到内存实现（spec §7）。
    """


@dataclass(frozen=True)
class _EventEntry:
    """One retained event and its canonical encoded size (never re-serialised)."""

    event: dict
    size: int


def _merge_sort_key(entry: _EventEntry) -> tuple[datetime, str]:
    """Newest-first merge order: parsed ``ts`` then ``id``, both descending."""
    return (datetime.fromisoformat(entry.event["ts"]), entry.event["id"])


def _restored_priority(entry: _EventEntry) -> tuple[bool, tuple[datetime, str]]:
    """Same-ID remote conflict: a full event beats any little duplicate.

    Only after the full/little preference do newer ``ts`` ties decide, so a
    little record can never shadow the replayable full history for one request.
    """
    return (supports_decision_replay(entry.event), _merge_sort_key(entry))


@dataclass(frozen=True)
class DecisionLogSnapshot:
    """One stable view of the retained window; ``events`` are internal references.

    Callers may read but never mutate ``events``: list/overview projections are
    built straight from this snapshot, so a full-cache deep copy would defeat the
    whole point (设计 §7.2).  Only :meth:`MemoryDecisionLogStore.get` copies one
    event for replay.
    """

    events: tuple[dict, ...]
    started_at: str
    ring_limit: int
    ring_bytes: int
    byte_limit: int

    @property
    def ring_size(self) -> int:
        return len(self.events)

    def stats(self) -> dict:
        return {
            "started_at": self.started_at,
            "ring_size": self.ring_size,
            "ring_limit": self.ring_limit,
            "ring_bytes": self.ring_bytes,
            "byte_limit": self.byte_limit,
        }


class DecisionLogStore(ABC):
    """统一异步读取/写入接口；实现由 ``create_app()`` 按 core.json 选择。

    ``add()`` 负责对完整事件执行校验（直接编码时由
    :func:`encode_decision_event` 完成）：结构或密钥扫描失败抛 ``ValueError``
    （路由层 422 且不写任何后端）；外部存储失败抛
    :class:`DecisionLogStoreUnavailable`（路由层 503）。
    """

    @abstractmethod
    async def add(self, event: dict, *, encoded: bytes | None = None) -> dict:
        """Validate, take ownership, store and return the one managed event.

        The return value is the managed copy the store retained: a delivery
        wrapper may read it synchronously for its own fan-out, but must not keep
        it (queues store encoded bytes, never a second reference to the event).

        ``encoded`` is the canonical encoding of ``event`` produced by
        :func:`router.decision_events.encode_decision_event` (which already
        validated it); a caller that produced those bytes hands them over so
        the same event is not validated/serialised again.
        """

    @abstractmethod
    async def snapshot(self) -> DecisionLogSnapshot:
        """The retained window as one stable, newest-first snapshot."""

    @abstractmethod
    async def get(self, event_id: str) -> dict | None:
        """The stored event with ``event_id``, or ``None`` (unknown/evicted)."""

    @abstractmethod
    async def stats(self, snapshot: DecisionLogSnapshot | None = None) -> dict:
        """``{started_at, ring_size, ring_limit, ring_bytes, byte_limit}``.

        ``snapshot`` lets a caller that already took a snapshot project the
        **same** window instead of reading a second, potentially newer one: two
        independent reads can interleave and produce a self-contradictory
        response (``total=19`` next to ``ring_size=100``, the configured window).
        """

    async def start(self) -> None:
        """Start optional background delivery; memory stores have no worker."""

    async def aclose(self) -> None:
        """Release the client owned by the store (no-op for the memory store)."""


class MemoryDecisionLogStore(DecisionLogStore):
    """Recent decision events under a count and a byte budget, newest last."""

    def __init__(self, cache_limit: int = DEFAULT_CACHE_LIMIT,
                 cache_bytes_limit: int = DEFAULT_CACHE_BYTES_LIMIT) -> None:
        self._cache_limit = validate_cache_limit(cache_limit)
        self._cache_bytes_limit = validate_cache_bytes_limit(cache_bytes_limit)
        #: 不用 ``maxlen`` 自动淘汰：两个预算要一起满足，且字节数必须同步扣减。
        self._events: deque[_EventEntry] = deque()
        #: 当前缓存事件总字节数（统一编码长度之和）；只由持锁的写入维护。
        self._ring_bytes = 0
        #: 读写共用一把可重入锁：add() 与 snapshot()/get()/stats() 互为临界区。
        self._lock = threading.RLock()
        #: 内存日志的起始时刻（重启即重置）；``/overview`` 只统计保留的事件。
        self.started_at = datetime.now().astimezone().isoformat(timespec="seconds")

    async def add(self, event: dict, *, encoded: bytes | None = None) -> dict:
        """Take ownership of a full event, then evict oldest until both budgets hold.

        One deep copy + one canonical encoding happen outside the lock; when the
        caller already produced ``encoded`` those bytes are reused for the size
        instead of validating the same event again. Returns the managed copy the
        cache now holds.
        """
        managed = deepcopy(event)
        size = len(encoded) if encoded is not None else len(
            encode_decision_event(managed))
        # 校验/编码可能很慢（内嵌整图），放在临界区之外；只有 deque 变更需要持锁。
        with self._lock:
            self._events.append(_EventEntry(managed, size))
            self._ring_bytes += size
            self._trim_locked()
        return managed

    async def merge_restored(self, events: list[dict]) -> int:
        """Merge one fully validated remote batch under both budgets (设计 §8.3).

        Ordering is deliberate:

        1. every restored event is copied and encoded **outside** the lock (the
           batch is already validated by ``load_recent()``; the encoding follows
           the event's own schema and is also what bounds it);
        2. inside the lock, live entries form ``live_by_id``;
        3. duplicate restored ids keep the full event first, then the newest
           (parsed ``ts`` then ``id``);
        4. only ids absent from ``live_by_id`` are candidates, so a live event is
           never replaced by a restored one;
        5. the merged window is sorted by parsed ``ts`` then ``id`` descending,
           stored back as a newest-last deque, and trimmed so older restored
           entries can never push newer live ones out;
        6. the number of restored entries still retained is returned.

        Restored events never touch the sender (no re-insert, no ``emit()``).
        """
        prepared: list[_EventEntry] = []
        for event in events:
            owned = deepcopy(event)
            encoded = encode_stored_decision_event(owned)
            prepared.append(_EventEntry(owned, len(encoded)))
        # 合法空结果：恢复成功且缓存保持原样（不重排、不重算预算）。
        if not prepared:
            return 0
        with self._lock:
            live_by_id = {entry.event["id"]: entry for entry in self._events}
            remote_by_id: dict[str, _EventEntry] = {}
            for entry in prepared:
                previous = remote_by_id.get(entry.event["id"])
                if (previous is None
                        or _restored_priority(entry) > _restored_priority(previous)):
                    remote_by_id[entry.event["id"]] = entry
            restored_ids = {
                event_id for event_id in remote_by_id
                if event_id not in live_by_id}
            merged = list(self._events)
            merged.extend(
                remote_by_id[event_id] for event_id in restored_ids)
            merged.sort(key=_merge_sort_key, reverse=True)
            self._events.clear()
            self._events.extend(reversed(merged))
            self._ring_bytes = sum(entry.size for entry in self._events)
            self._trim_locked()
            return sum(
                1 for entry in self._events
                if entry.event["id"] in restored_ids)

    def _trim_locked(self) -> None:
        """Evict oldest until both budgets hold; a legal single event always fits.

        比较必须是 ``>``：最小字节预算 1MiB 与合法事件上限 1MiB 相等时，刚加入的
        那条事件不能被淘汰（空缓存必须容得下任意一条合法事件，设计 §6.1/§7.1）。
        """
        while self._events and (
            len(self._events) > self._cache_limit
            or self._ring_bytes > self._cache_bytes_limit
        ):
            removed = self._events.popleft()
            self._ring_bytes -= removed.size

    async def snapshot(self) -> DecisionLogSnapshot:
        """Copy entry references only (newest first); events are never deep-copied."""
        with self._lock:
            return DecisionLogSnapshot(
                events=tuple(entry.event for entry in reversed(self._events)),
                started_at=self.started_at,
                ring_limit=self._cache_limit,
                ring_bytes=self._ring_bytes,
                byte_limit=self._cache_bytes_limit,
            )

    async def get(self, event_id: str) -> dict | None:
        """The retained event with ``event_id``, or ``None`` (evicted/unknown)."""
        with self._lock:
            event = next(
                (entry.event for entry in self._events if entry.event["id"] == event_id),
                None)
        # 回放调用方拿到的是独立副本：单条事件深拷贝，绝不影响缓存内部数据。
        return deepcopy(event) if event is not None else None

    async def stats(self, snapshot: DecisionLogSnapshot | None = None) -> dict:
        return (snapshot if snapshot is not None else await self.snapshot()).stats()
