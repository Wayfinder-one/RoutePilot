"""Session-level sticky lookup, single-model leases and affinity writes."""
from __future__ import annotations

from dataclasses import dataclass
from types import MappingProxyType

from router.routing.affinity import AffinityEntry
from router.routing.graph.evaluator import GraphOutcome
from router.routing.graph.model import TargetNode
from router.routing.snapshot import RoutingSnapshot
from router.routing.types import (
    NoAvailableBackend,
    RoutingDecision,
    RoutingRequest,
    session_digest,
)
from router.upstream.runtime_keys import tree_scope


@dataclass(frozen=True)
class StickySelection:
    entry: AffinityEntry
    outcome: GraphOutcome


class ModelScheduler:
    def __init__(self, affinity, balancer):
        self.affinity = affinity
        self.balancer = balancer

    def lookup_sticky(
        self, *, snapshot: RoutingSnapshot, request: RoutingRequest, dry_run: bool,
    ) -> StickySelection | None:
        tree = snapshot.tree
        if tree is None or not tree.sticky.enabled or not request.session_id:
            return None
        entry = self.affinity.get(
            request.session_id,
            tree_revision=snapshot.tree_revision,
            touch=not dry_run,
        )
        if entry is None:
            return None
        target = snapshot.require_compiled().nodes.get(entry.target_id)
        if (
            not isinstance(target, TargetNode)
            or len(target.models) != 1
            or target.models[0].model != entry.model
            or entry.model not in snapshot.backends
            or entry.model in request.excluded_models
        ):
            if not dry_run:
                self.affinity.invalidate(request.session_id, expected=entry)
            return None
        outcome = GraphOutcome(
            target=target,
            candidates=(),
            waves=(),
            answers=MappingProxyType({}),
            fallback_reason=None,
            failure_reason=None,
        )
        return StickySelection(entry=entry, outcome=outcome)

    def invalidate_sticky(
        self, *, request: RoutingRequest, selection: StickySelection, dry_run: bool,
    ) -> None:
        if not dry_run:
            self.affinity.invalidate(request.session_id, expected=selection.entry)

    def schedule(
        self,
        *,
        snapshot: RoutingSnapshot,
        request: RoutingRequest,
        outcome: GraphOutcome,
        dry_run: bool,
        trace_sink: list[dict] | None,
        sticky: StickySelection | None = None,
        sticky_status: str | None = None,
    ) -> RoutingDecision:
        events: list[dict] = [] if trace_sink is None else trace_sink
        tree = snapshot.tree
        scope = tree_scope(tree.id)
        target = outcome.target
        configured_models = [item.model for item in target.models]
        excluded = request.excluded_models
        registered = [
            item.model for item in target.models if item.model in snapshot.backends
        ]
        models = [model for model in registered if model not in excluded]
        unregistered = {
            model: "unregistered"
            for model in configured_models if model not in snapshot.backends
        }
        breaker_excluded = {
            model: "breaker_excluded"
            for model in configured_models
            if model in snapshot.backends and model in excluded
        }
        policy_path = target.id
        preferred = sticky.entry.model if sticky is not None else None
        sticky_hit = sticky is not None
        if sticky_status is not None:
            pass
        elif sticky_hit:
            sticky_status = "hit"
        elif not tree.sticky.enabled:
            sticky_status = "disabled"
        elif not request.session_id:
            sticky_status = "no_session"
        else:
            sticky_status = "miss"
        selection_reason = "sticky" if sticky_hit else outcome.selection_reason

        def append_schedule(selection):
            events.append({
                "event": "schedule",
                "target_id": target.id,
                "configured_models": list(configured_models),
                "registered_models": list(registered),
                "available_models": list(selection.get("available_models", [])),
                "unavailable": {
                    **unregistered,
                    **breaker_excluded,
                    **selection.get("unavailable", {}),
                },
                "inflight": dict(selection.get("inflight", {})),
                "sticky": {
                    "status": sticky_status,
                    "preferred_model": preferred,
                },
            })

        initial_selection = self.balancer.selection(models, scope=scope)
        if not initial_selection["available_models"]:
            append_schedule(initial_selection)
            raise NoAvailableBackend(
                f"target {target.id!r} has no available backend")
        try:
            lease = self.balancer.acquire(models, dry_run=dry_run, scope=scope)
        except NoAvailableBackend as exc:
            append_schedule(exc.selection)
            raise

        if sticky_hit:
            events.append({
                "event": "final",
                "target_id": target.id,
                "kind": "sticky",
                "candidates": [],
                "priority": target.priority,
            })
            events.append({"event": "sticky_hit", "model": lease.model})
        append_schedule(lease.selection)
        model = lease.model
        reasoning = next(
            (item.reasoning for item in target.models if item.model == model),
            None,
        )
        if (
            sticky is None
            and tree.sticky.enabled
            and request.session_id
            and not dry_run
        ):
            self.affinity.put_if_absent(
                request.session_id,
                model,
                target_id=target.id,
                tree_revision=snapshot.tree_revision,
                ttl_seconds=tree.sticky.ttl_seconds,
            )
        events.append({
            "event": "scheduled",
            "model": model,
            "reason": selection_reason,
            "dry_run": dry_run,
        })
        return RoutingDecision(
            model=model,
            target=target,
            reasoning=reasoning,
            policy_path=policy_path,
            trace=events,
            sticky_hit=sticky_hit,
            selection_reason=selection_reason,
            session_hash=session_digest(request.session_id),
            lease=lease,
            candidates=outcome.candidates,
            waves=outcome.waves,
            answers=dict(outcome.answers),
            fallback_reason=outcome.fallback_reason,
        )
