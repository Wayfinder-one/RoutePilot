from __future__ import annotations

import hashlib
from collections.abc import Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from router.jev.client import JevAnswer
from router.jev.window import WindowResult, apply_window
from router.routing.graph.model import TargetNode
from router.routing.request_facts import RequestFacts

if TYPE_CHECKING:  # 快照模块运行时依赖本模块，类型只在注解里引用以避免循环导入。
    from router.routing.snapshot import RoutingSnapshot


class NoActiveTreeError(RuntimeError):
    pass


class NoDefaultTreeError(RuntimeError):
    pass


class RoutingMiss(RuntimeError):
    pass


class NoAvailableBackend(RuntimeError):
    def __init__(self, message, *, selection=None):
        super().__init__(message)
        self.selection = selection or {}


@dataclass(frozen=True)
class RoutingRequest:
    """One decision's analysis input: the windowed text plus non-body metadata.

    ``analysis_input`` 是 ``apply_window()`` 的输出，也是 JEV、文本条件、成功日志与
    失败日志共用的唯一正文；时段条件读活动时段快照，它们都不读取这份正文。原始
    ``text`` 不进入请求，也不落事件（design §4.2）。请求只能由 :meth:`from_text`
    构造——``apply_window`` 对每次决策恰好执行一次。

    ``request_facts`` 是调用方（外围）提取并跨内核边界传入的完整、严格布尔
    事实对象：它没有默认值，也不允许 Optional/缺省回退（spec：真实决策 DTO 与
    ``/try`` DTO 都必须显式携带全部事实）。condition 求值不读取它（condition
    只有 text/periods 两种来源）；它只作为实验 Agent 问题节点的辅助证据
    （:mod:`router.routing.agent`）与决策事件的 provenance。
    """

    analysis_input: str
    window: WindowResult
    request_facts: RequestFacts
    session_id: str = ""
    #: 本次请求要排除的逻辑模型 ID（Console 已熔断的候选）。只影响候选过滤，
    #: 不改变图、不跨请求持久化（design §10.3.3）。
    excluded_models: frozenset[str] = frozenset()

    @classmethod
    def from_text(
        cls,
        snapshot: "RoutingSnapshot",
        text: str,
        *,
        request_facts: RequestFacts,
        session_id: str = "",
        excluded_models: frozenset[str] = frozenset(),
    ) -> "RoutingRequest":
        """Build the single analysis input of one decision (``apply_window`` once)."""
        window = apply_window(text, snapshot.jev_input_tokens)
        return cls(
            analysis_input=window.text,
            window=window,
            request_facts=request_facts,
            session_id=session_id,
            excluded_models=excluded_models,
        )


@dataclass(frozen=True)
class Candidate:
    """A target node activated by at least one true input slot."""

    target_id: str
    priority: int
    via_node: str
    via_port: str
    wave: int


@dataclass(frozen=True)
class WaveTrace:
    """One merged ``/v1/systemone`` decision call (spec §3.8)."""

    wave: int
    questions: tuple[str, ...]
    duration_ms: float
    failed: bool = False
    error: str | None = None


@dataclass
class RoutingDecision:
    model: str
    target: TargetNode
    reasoning: str | None
    policy_path: str
    trace: list[dict]
    sticky_hit: bool
    selection_reason: str
    session_hash: str | None
    lease: Any
    candidates: tuple[Candidate, ...]
    waves: tuple[WaveTrace, ...]
    answers: Mapping[str, JevAnswer]
    fallback_reason: str | None

    @property
    def target_id(self) -> str:
        return self.target.id

    def release(self) -> None:
        # ``Lease.release`` is the single idempotent release point.
        self.lease.release()


def session_digest(session_id: str) -> str | None:
    if not session_id:
        return None
    return hashlib.sha256(session_id.encode("utf-8")).hexdigest()
