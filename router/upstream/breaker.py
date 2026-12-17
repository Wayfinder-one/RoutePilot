"""按模型的熔断器：纯内存状态机，不含任何数据库或文件 I/O。

熔断状态只存在于 Console 进程：每个进程只保留自己的进程内状态，不存在跨副本
共享或持久化。本模块不导入任何数据库驱动，``is_open()`` 在状态锁内只做算术，
永不等待磁盘；Console 的熔断判定（``routes_v1`` 的有界重决策）只访问内存状态，
Core 调度从不查询任何熔断器。

语义：

* ``failure()`` 在计数达到阈值后的 **每一次** 失败都重新计时
  （``self._opened_at[model] = time.monotonic()``）：半开探针失败必须重新关上
  电路。
* ``success()`` 清空该模型的失败计数、开启时间与在途探针标记。
* 半开是**严格单探针**：窗口结束后 ``is_open`` 只放行一个探针
  （记录在 ``_probe_at``），并发请求继续被阻断，直到 ``success()`` /
  ``failure()`` 结束探针；探针若一直不回报，``probe_timeout``（略高于 60s
  上游超时）后由下一个调用者接替。
* 进程内单副本状态机：没有跨副本导入/导出，``failure()``/``success()``/
  ``is_open()`` 之外没有对外状态接口。
"""

from __future__ import annotations

import threading
import time


class CircuitBreaker:
    """Per-model circuit breaker; process-local failure counts only."""

    #: Max lifetime of a half-open probe; slightly above the 60s upstream
    #: request timeout so a wedged probe cannot lock the circuit forever.
    probe_timeout: float = 65.0

    def __init__(self, threshold: int = 3, half_open_after: float = 300.0):
        self.threshold = threshold
        self.half_open_after = half_open_after
        self._failures: dict[str, int] = {}
        self._opened_at: dict[str, float] = {}
        self._probe_at: dict[str, float] = {}     # in-flight half-open probe
        self._lock = threading.Lock()

    def _admit_probe(self, model: str, now: float) -> bool:
        """Half-open gate: True if THIS request may proceed as the probe."""
        probe_at = self._probe_at.get(model)
        if probe_at is not None and now - probe_at < self.probe_timeout:
            return False
        self._probe_at[model] = now
        return True

    def is_open(self, model: str) -> bool:
        with self._lock:
            if self._failures.get(model, 0) >= self.threshold:
                now = time.monotonic()
                if now - self._opened_at.get(model, 0.0) < self.half_open_after:
                    return True
                # Window elapsed: admit one probe, keep blocking the rest so a
                # recovering upstream is not flooded the instant it wakes up.
                return not self._admit_probe(model, now)
            return False

    def failure(self, model: str) -> None:
        with self._lock:
            count = self._failures.get(model, 0) + 1
            self._failures[model] = count
            if count >= self.threshold:
                # Re-arm from NOW on every failure at/above the threshold: the
                # first crossing opens the circuit, and a failed half-open
                # probe closes it again, so the timer must restart for the
                # next half_open window.
                self._opened_at[model] = time.monotonic()
                self._probe_at.pop(model, None)

    def success(self, model: str) -> None:
        with self._lock:
            self._failures.pop(model, None)
            self._opened_at.pop(model, None)
            self._probe_at.pop(model, None)
