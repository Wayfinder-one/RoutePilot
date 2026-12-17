"""Route orchestration: sticky shortcut, otherwise graph then scheduling."""
from __future__ import annotations

from router.routing.graph.evaluator import GraphEvaluator
from router.routing.scheduling import ModelScheduler
from router.routing.snapshot import RoutingSnapshot
from router.routing.types import NoAvailableBackend, RoutingDecision, RoutingRequest


class RoutingService:
    def __init__(self, evaluator: GraphEvaluator, scheduler: ModelScheduler):
        self.evaluator = evaluator
        self.scheduler = scheduler

    async def route(
        self,
        snapshot: RoutingSnapshot,
        request: RoutingRequest,
        *,
        now=None,
        dry_run: bool = False,
        trace_sink: list[dict] | None = None,
    ) -> RoutingDecision:
        events: list[dict] = [] if trace_sink is None else trace_sink
        sticky = self.scheduler.lookup_sticky(
            snapshot=snapshot, request=request, dry_run=dry_run,
        )
        if sticky is not None:
            checkpoint = len(events)
            try:
                return self.scheduler.schedule(
                    snapshot=snapshot,
                    request=request,
                    outcome=sticky.outcome,
                    dry_run=dry_run,
                    trace_sink=events,
                    sticky=sticky,
                )
            except NoAvailableBackend:
                del events[checkpoint:]
                self.scheduler.invalidate_sticky(
                    request=request, selection=sticky, dry_run=dry_run,
                )
                outcome = await self.evaluator.evaluate(
                    snapshot, request, now=now, trace_sink=events,
                )
                return self.scheduler.schedule(
                    snapshot=snapshot,
                    request=request,
                    outcome=outcome,
                    dry_run=dry_run,
                    trace_sink=events,
                    sticky_status="unavailable",
                )
        outcome = await self.evaluator.evaluate(
            snapshot, request, now=now, trace_sink=events,
        )
        return self.scheduler.schedule(
            snapshot=snapshot,
            request=request,
            outcome=outcome,
            dry_run=dry_run,
            trace_sink=events,
        )
