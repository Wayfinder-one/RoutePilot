"""VictoriaLogs 启动恢复：一次性的后台查询、合并与退避重试。

只有 ``logging.store=victorialogs`` 时才会创建本对象（由
:class:`~router.decision_log_delivery.CachedDecisionLogStore` 在 sender 之后
启动、在 sender 之前关闭）。恢复在后台运行，不阻塞 readiness、日志接收、
实时缓存或页面读取；成功一次即结束，不做周期或按需回源。

失败按 ``1s → 2s → 5s → 10s → 30s → 之后每 30s`` 退避重试，直到成功或进程
关闭。``status()`` 只暴露
``state/attempts/restored_events/last_error/completed_at``：``completed_at``
是成功装入那一批的 UTC ISO-8601 完成时间（秒级），失败/取消/未完成时为空串。
``last_error`` 仅是异常类型，日志也只记录尝试次数与类型，绝不输出分析正文、
完整请求、VictoriaLogs 响应正文或凭据（设计 §8.4）。
"""
from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timezone

logger = logging.getLogger(__name__)

#: 失败退避序列；尝试次数超过序列长度后保持最后一项（30 秒）。
RETRY_DELAYS = (1, 2, 5, 10, 30)


class VictoriaLogsRecovery:
    """One-shot retry loop that merges recent remote events into the cache."""

    def __init__(self, cache, remote, *, sleep=asyncio.sleep):
        self.cache = cache
        self.remote = remote
        self._sleep = sleep
        self._task: asyncio.Task | None = None
        self._closed = False
        self._state = "idle"
        self._attempts = 0
        self._restored_events = 0
        self._last_error = ""
        self._completed_at = ""

    async def start(self) -> None:
        """Start the single background attempt loop (idempotent, no-op if closed)."""
        if self._closed or self._task is not None:
            return
        self._task = asyncio.create_task(
            self._run(), name="decision-log-recovery")

    async def aclose(self) -> None:
        """Cancel and await the loop; safe to call repeatedly or before start()."""
        self._closed = True
        task = self._task
        if task is not None and not task.done():
            task.cancel()
        if task is not None:
            await asyncio.gather(task, return_exceptions=True)
        self._state = "stopped"

    def status(self) -> dict:
        """A fresh status dict without exception bodies or request content."""
        return {
            "state": self._state,
            "attempts": self._attempts,
            "restored_events": self._restored_events,
            "last_error": self._last_error,
            "completed_at": self._completed_at,
        }

    async def _run(self) -> None:
        try:
            while True:
                self._attempts += 1
                self._state = "restoring"
                try:
                    limit = (await self.cache.snapshot()).ring_limit
                    events = await self.remote.load_recent(limit)
                    restored = await self.cache.merge_restored(events)
                except asyncio.CancelledError:
                    raise
                except Exception as exc:  # noqa: BLE001 - 失败只影响恢复本身
                    # 只记录异常类型：正文/响应/凭据都不进日志（设计 §8.4）。
                    self._state = "failed_waiting"
                    self._last_error = type(exc).__name__
                    logger.warning(
                        "VictoriaLogs recovery attempt %d failed (%s); retrying",
                        self._attempts, self._last_error)
                    await self._sleep(
                        RETRY_DELAYS[min(self._attempts - 1, 4)])
                    continue
                self._restored_events = restored
                self._last_error = ""
                self._completed_at = datetime.now(timezone.utc).isoformat(
                    timespec="seconds")
                self._state = "ready"
                return
        finally:
            # 成功是一次性任务的终态；只有取消/失败退出才落到 stopped。
            if self._state != "ready":
                self._state = "stopped"
