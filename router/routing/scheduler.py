from __future__ import annotations

import threading

from router.routing.types import NoAvailableBackend
from router.upstream.runtime_keys import runtime_model_key


class Lease:
    def __init__(self, balancer: "LoadBalancer", model: str, *, runtime_key: str,
                 dry_run: bool = False, selection: dict | None = None):
        self.balancer = balancer
        # ``model`` keeps the logical model id (headers / ledger / lease); only
        # the pre-built runtime key is used to release inflight bookkeeping.
        self.model = model
        self.runtime_key = runtime_key
        self.dry_run = dry_run
        self.selection = selection or {}
        self._released = False

    def release(self) -> None:
        if self._released:
            return
        self._released = True
        if self.dry_run:
            return
        self.balancer._release(self.runtime_key)


class LoadBalancer:
    """Single-model availability snapshots and graph-scoped inflight leases."""

    def __init__(self):
        self._inflight: dict[str, int] = {}
        self._lock = threading.Lock()

    def _selection_locked(self, models: list[str], scope: str) -> dict:
        if len(models) > 1:
            raise ValueError("single-model scheduling accepts at most one model")
        return {
            "available_models": list(models),
            "inflight": {
                model: self._inflight.get(runtime_model_key(scope, model), 0)
                for model in models
            },
        }

    def selection(self, models: list[str], *, scope: str = "") -> dict:
        with self._lock:
            return self._selection_locked(models, scope)

    def acquire(
        self, models: list[str], *, dry_run: bool = False, scope: str = "",
    ) -> Lease:
        with self._lock:
            selection = self._selection_locked(models, scope)
            available = selection["available_models"]
            if not available:
                raise NoAvailableBackend("no available backend", selection=selection)
            model = available[0]
            runtime_key = runtime_model_key(scope, model)
            if not dry_run:
                self._inflight[runtime_key] = self._inflight.get(runtime_key, 0) + 1
            return Lease(
                self, model, runtime_key=runtime_key,
                dry_run=dry_run, selection=selection,
            )

    def inflight(self, model: str, *, scope: str = "") -> int:
        with self._lock:
            return self._inflight.get(runtime_model_key(scope, model), 0)

    def _release(self, runtime_key: str) -> None:
        with self._lock:
            count = self._inflight.get(runtime_key, 0)
            if count <= 1:
                self._inflight.pop(runtime_key, None)
            else:
                self._inflight[runtime_key] = count - 1
