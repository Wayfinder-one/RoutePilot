"""有界 best-effort 事件队列：只依赖注入的 ``encode`` 与 ``post``。

Core 的决策事件 sink 与 Console 的 VictoriaLogs sender 共用这一段队列/worker/
关闭逻辑，但都不把自己的 schema 带进来：``encode(item)`` 把调用方认为不透明的
条目编码成 bytes，``post(payload)`` 投递这些 bytes。队列只保存 ``encode`` 返回的
不可变 bytes，不持有事件对象。

* 队列同时受条数（``queue_limit``）与字节（``queue_bytes_limit``）约束，单条另受
  ``event_bytes_limit`` 约束。``emit()`` 同步且永不阻塞、永不抛异常：放不下的
  条目只累加 ``dropped_events``（按原因分到 ``dropped_oversize`` /
  ``dropped_invalid``），并把 ``EmitResult`` 返回给所有者做自己的观测。
* 失败不重试：``post`` 正常返回计 ``sent_events``，抛任何异常只计
  ``failed_events``（取消也算这一次没发出去），不向上抛。
* ``close()`` 先停止接收新条目，再排空当前批次；整个排空只有一个整体 deadline
  （``close_timeout_seconds``），因为单次 ``post`` 超时是逐条预算，逐条等待会让
  关闭时间随队列长度线性放大。到期后取消 worker、把仍在队列里的条目计为
  dropped，并正常返回。``close()`` 可重复调用；未 ``start()`` 就 ``close()``
  仍会排空已接收批次。

本模块不 import 决策事件 schema，也不 import VictoriaLogs：登记/行格式/HTTP
状态语义全部属于所有者。
"""
from __future__ import annotations

import asyncio
from enum import Enum

#: 队列条数上限。
QUEUE_LIMIT = 1000
#: 队列内存的字节预算：条目内嵌整图，只限条数仍可能占用数 GiB。
QUEUE_BYTES_LIMIT = 8 * 1024 * 1024
#: 关闭时排空队列的整体 deadline（不是每次 post 的超时）。
CLOSE_TIMEOUT_SECONDS = 5.0

#: 队列中的关闭哨兵：close() 在所有已接收条目之后入队，worker 收到即退出。
_STOP = object()


class EmitResult(str, Enum):
    """``emit()`` 的结果：入队成功，或所有者可观测的丢弃原因。"""

    QUEUED = "queued"
    DROPPED = "dropped"
    OVERSIZE = "oversize"
    INVALID = "invalid"


class OversizeEvent(Exception):
    """所有者注入的 ``encode`` 拒绝条目：它超过了单条预算，没有 payload 字节。

    ``size`` 是所有者已经算出的字节数（不知道时为 0），dispatcher 直接记入
    ``dropped_bytes``，绝不为了计数重新序列化条目。
    """

    def __init__(self, size: int = 0) -> None:
        super().__init__("event exceeds its single-item budget")
        self.size = size


class BoundedEventDispatcher:
    """One bounded byte queue, one worker, one overall shutdown deadline."""

    def __init__(self, encode, post, *, queue_limit: int = QUEUE_LIMIT,
                 queue_bytes_limit: int = QUEUE_BYTES_LIMIT,
                 event_bytes_limit: int,
                 close_timeout_seconds: float = CLOSE_TIMEOUT_SECONDS) -> None:
        self._encode = encode
        self._post = post
        #: 上限只决定队列/关闭的硬边界，测试可替换为小值做确定性验证。
        self.queue_bytes_limit = queue_bytes_limit
        #: 单条 payload 的上限由所有者（事件或行预算）决定。
        self.event_bytes_limit = event_bytes_limit
        self.close_timeout_seconds = close_timeout_seconds
        self._queue: asyncio.Queue = asyncio.Queue(maxsize=queue_limit)
        self._worker: asyncio.Task | None = None
        self._closed = False
        #: 当前仍在队列里的 payload 字节数（入队加、出队减）。
        self._queued_bytes = 0
        #: 运行观测计数：只增不减，不保留任何事件内容。
        self.dropped_events = 0
        self.dropped_bytes = 0
        self.dropped_oversize = 0
        self.dropped_invalid = 0
        self.failed_events = 0
        self.sent_events = 0

    @property
    def queued_bytes(self) -> int:
        """Bytes currently sitting in the queue."""
        return self._queued_bytes

    @property
    def queued_events(self) -> int:
        """Items currently sitting in the queue."""
        return self._queue.qsize()

    async def start(self) -> None:
        """Start the delivery worker (idempotent; never restarts after close)."""
        if self._worker is not None or self._closed:
            return
        self._worker = asyncio.create_task(self._run(), name="decision-event-sink")

    def emit(self, item) -> EmitResult:
        """Encode one item and enqueue its bytes without ever blocking.

        ``item`` 对 dispatcher 不透明、原样交给 ``encode``：所有者可以借它携带
        自己的编码线索（例如已算好的规范字节），dispatcher 只认编码结果。
        """
        if self._closed:
            self.dropped_events += 1
            return EmitResult.DROPPED
        # 字节口径只算一次：编码结果既入队也用于丢弃计数，worker 直接投递它。
        try:
            payload = self._encode(item)
        except OversizeEvent as exc:
            self.dropped_events += 1
            self.dropped_oversize += 1
            self.dropped_bytes += exc.size
            return EmitResult.OVERSIZE
        except Exception:
            # 不可序列化/不合规的条目同样只是 best-effort 丢弃，绝不影响调用方。
            self.dropped_events += 1
            self.dropped_invalid += 1
            return EmitResult.INVALID
        size = len(payload)
        if size > self.event_bytes_limit:
            reason = EmitResult.OVERSIZE
        elif self._queued_bytes + size <= self.queue_bytes_limit:
            try:
                self._queue.put_nowait((payload, size))
            except asyncio.QueueFull:
                reason = EmitResult.DROPPED
            else:
                self._queued_bytes += size
                return EmitResult.QUEUED
        else:
            reason = EmitResult.DROPPED
        self.dropped_events += 1
        if reason is EmitResult.OVERSIZE:
            self.dropped_oversize += 1
        self.dropped_bytes += size
        return reason

    async def close(self) -> None:
        """Stop accepting items, then drain the batch already queued.

        整个排空过程共用一个 ``close_timeout_seconds`` deadline；到期后取消
        worker、把仍在队列中的条目计为 dropped，不向调用方抛异常。
        """
        if self._closed:
            return
        self._closed = True
        worker = self._worker
        if worker is None:
            # close() 前没 start()：仍要按语义排空已接收的批次。
            worker = asyncio.create_task(self._run(), name="decision-event-sink")
            self._worker = worker
        try:
            await asyncio.wait_for(
                self._drain_and_stop(worker),
                timeout=self.close_timeout_seconds)
        except asyncio.TimeoutError:
            await self._abort(worker)
        finally:
            self._worker = None

    async def _drain_and_stop(self, worker) -> None:
        try:
            self._queue.put_nowait(_STOP)
        except asyncio.QueueFull:
            # 队列满时等待 worker 腾出一格；整体等待仍受 close() 的 deadline 约束。
            await self._queue.put(_STOP)
        await worker

    async def _abort(self, worker) -> None:
        """Cancel the worker and account every item still queued as dropped."""
        worker.cancel()
        # return_exceptions 只吸收 worker 自身的 CancelledError，不吞外层取消。
        await asyncio.gather(worker, return_exceptions=True)
        while True:
            try:
                item = self._queue.get_nowait()
            except asyncio.QueueEmpty:
                break
            try:
                if item is _STOP:
                    continue
                _payload, size = item
                self._queued_bytes -= size
                self.dropped_events += 1
                self.dropped_bytes += size
            finally:
                self._queue.task_done()
        self._queued_bytes = 0

    async def _run(self) -> None:
        while True:
            item = await self._queue.get()
            try:
                if item is _STOP:
                    return
                payload, size = item
                # 出队即释放字节配额，使配额反映“队列里还在排队的 payload”。
                self._queued_bytes -= size
                try:
                    await self._post(payload)
                except asyncio.CancelledError:
                    # 关闭 deadline 触发：这一条没发出去，按失败计数后继续传播取消。
                    self.failed_events += 1
                    raise
                except Exception:
                    # 所有者用异常表示这次投递失败（非 2xx/传输错误等）；不重试。
                    self.failed_events += 1
                else:
                    self.sent_events += 1
            finally:
                self._queue.task_done()
