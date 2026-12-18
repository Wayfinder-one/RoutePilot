from dataclasses import FrozenInstanceError
from pathlib import Path

import pytest

from router.routing.snapshot import build_snapshot
from router.upstream.breaker import CircuitBreaker
from router.upstream.catalog import Backend


def test_backend_is_frozen():
    backend = Backend(url="http://u", headers={}, upstream_name="m")
    with pytest.raises(FrozenInstanceError):
        backend.upstream_name = "other"


def test_snapshot_copies_backend_mutable_leaves():
    headers = {"Authorization": "Bearer k"}
    reasoning = {"declared": True, "supported": True, "format": "openai",
                 "efforts": [{"id": "high", "wire": "high"}]}
    backend = Backend(url="http://u", headers=headers, upstream_name="m",
                      reasoning=reasoning)
    snapshot = build_snapshot(tree=None, backends={"m": backend},
                              time_periods=[], jev=None, capabilities={})
    published = snapshot.backends["m"]
    assert published is not backend
    assert published == backend
    assert published.headers is not headers
    assert published.reasoning is not reasoning
    assert published.reasoning["efforts"] is not reasoning["efforts"]
    # Later edits to the catalog result cannot leak into the published snapshot.
    headers["Authorization"] = "Bearer changed"
    reasoning["efforts"].append({"id": "off", "wire": None})
    assert published.headers["Authorization"] == "Bearer k"
    assert len(published.reasoning["efforts"]) == 1


def test_circuit_breaker():
    cb = CircuitBreaker(threshold=3, half_open_after=300.0)
    cb.failure("m"); cb.failure("m")
    assert not cb.is_open("m")
    cb.failure("m")
    assert cb.is_open("m")
    cb.success("m")
    assert not cb.is_open("m")


def test_half_open_after_window():
    cb = CircuitBreaker(threshold=1, half_open_after=0.0)
    cb.failure("m")
    assert not cb.is_open("m")         # window elapsed -> one probe allowed


def test_breaker_without_worker_stays_process_local():
    cb = CircuitBreaker(threshold=3, half_open_after=300.0)
    for _ in range(3):
        cb.failure("m")
    assert cb.is_open("m")
    cb.success("m")
    assert not cb.is_open("m")


def test_breaker_state_machine_has_no_storage():
    """The pure state machine carries no sqlite import and no db_path knob."""
    import inspect

    import router.upstream.breaker as breaker_module

    assert not hasattr(breaker_module, "sqlite3")
    assert not hasattr(CircuitBreaker, "_db_read")
    assert not hasattr(CircuitBreaker, "_db_write")
    assert "db_path" not in inspect.signature(CircuitBreaker).parameters
    assert "db_sync_seconds" not in inspect.signature(CircuitBreaker).parameters


def test_is_open_and_failure_never_open_the_database(monkeypatch):
    """is_open()/failure()/success() must stay pure memory: sqlite is poisoned."""
    import sqlite3 as sqlite_module

    def boom(*args, **kwargs):
        raise AssertionError("circuit breaker touched sqlite")
    monkeypatch.setattr(sqlite_module, "connect", boom)

    cb = CircuitBreaker(threshold=1, half_open_after=300.0)
    for _ in range(5):
        cb.failure("m")
        assert cb.is_open("m") is True
    cb.success("m")
    assert cb.is_open("m") is False


# --------------------------------------------------------------------------- #
# 2026-10-21 audit P0 2.2 / P2 4.3: failure() must re-arm the open clock.
# --------------------------------------------------------------------------- #
def test_failed_probe_rearms_the_circuit():
    """P0 2.2: after the half-open window a failed probe must close the circuit
    again. The old setdefault kept the ORIGINAL opened_at, so one elapsed
    window permanently disarmed the breaker."""
    import time

    cb = CircuitBreaker(threshold=3, half_open_after=0.05)
    cb.failure("m"); cb.failure("m"); cb.failure("m")
    assert cb.is_open("m") is True
    time.sleep(0.06)
    assert cb.is_open("m") is False              # window elapsed -> probe
    cb.failure("m")                              # probe failed
    assert cb.is_open("m") is True               # circuit re-armed


# --------------------------------------------------------------------------- #
# P3-29: half-open admits a TRUE single probe — concurrent requests stay
# blocked until the probe concludes (success/failure) or times out.
# --------------------------------------------------------------------------- #
def _open_circuit(cb, model="m", failures=3):
    for _ in range(failures):
        cb.failure(model)


def test_half_open_admits_exactly_one_probe():
    cb = CircuitBreaker(threshold=3, half_open_after=300.0)
    _open_circuit(cb)
    assert cb.is_open("m") is True
    cb._opened_at["m"] -= 400.0                  # window elapsed
    results = [cb.is_open("m") for _ in range(5)]
    assert results == [False, True, True, True, True]


def test_probe_success_fully_recovers():
    cb = CircuitBreaker(threshold=3, half_open_after=300.0)
    _open_circuit(cb)
    cb._opened_at["m"] -= 400.0
    assert cb.is_open("m") is False              # probe admitted
    cb.success("m")
    assert cb.is_open("m") is False
    assert cb.is_open("m") is False              # recovered, not more probes


def test_failed_probe_recloses_and_retimes_window():
    import time

    cb = CircuitBreaker(threshold=3, half_open_after=300.0)
    _open_circuit(cb)
    cb._opened_at["m"] -= 400.0
    assert cb.is_open("m") is False              # probe admitted
    cb.failure("m")                              # probe failed
    assert cb.is_open("m") is True               # re-closed ...
    assert time.monotonic() - cb._opened_at["m"] < 1.0   # ... window re-timed


def test_timed_out_probe_allows_a_replacement():
    cb = CircuitBreaker(threshold=3, half_open_after=300.0)
    _open_circuit(cb)
    cb._opened_at["m"] -= 400.0
    assert cb.is_open("m") is False              # first probe
    assert cb.is_open("m") is True               # still in flight
    cb._probe_at["m"] -= cb.probe_timeout + 1.0  # probe wedged past timeout
    assert cb.is_open("m") is False              # replacement probe admitted
    assert cb.is_open("m") is True


def test_app_lifespan_keeps_only_a_volatile_execution_breaker(tmp_path):
    """The peripheral only keeps a volatile execution breaker (no storage).

    Cross-replica quarantine was removed by the core/peripheral split: the kernel
    decides, the peripheral just executes (Task 7 removed the stores entirely).
    """
    from fastapi.testclient import TestClient

    from router.api.app import create_app
    from tests.routing_fixtures import test_settings

    settings = test_settings(tmp_path)
    app = create_app(settings)
    assert not hasattr(app.state, "maintenance")
    assert app.state.breaker.is_open("fast") is False
    with TestClient(app) as client:
        assert client.get("/healthz").json() == {"ok": True}


def test_transport_has_no_outcome_sink_or_lease_plumbing():
    """传输层只做熔断、上游结果与响应生命周期；租约归 Core 决策端点。

    outcome 记录与租约释放都已从上游传输移除，旧符号不得以空实现/兼容层
    回潮（它们会让读者以为传输层仍在记录执行结果或管理租约）。
    """
    source = Path("router/upstream/proxy.py").read_text(encoding="utf-8")
    for marker in ("OutcomeSink", "DiscardOutcome", "_SseUsage",
                   "release_once", "usage_sniffer", "MAX_SSE_LINE_BYTES"):
        assert marker not in source, marker
