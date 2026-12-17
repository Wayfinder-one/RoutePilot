"""Single-model availability, graph-scoped inflight and idempotent leases."""
import pytest

from router.routing.scheduler import LoadBalancer
from router.routing.types import NoAvailableBackend
from router.upstream.runtime_keys import runtime_model_key, tree_scope


def test_single_model_acquire_and_idempotent_release():
    balancer = LoadBalancer()
    lease = balancer.acquire(["a"])
    assert lease.model == "a"
    assert balancer.inflight("a") == 1
    lease.release()
    lease.release()
    assert balancer.inflight("a") == 0


def test_dry_run_never_changes_counts():
    balancer = LoadBalancer()
    lease = balancer.acquire(["a"], dry_run=True)
    lease.release()
    assert balancer.inflight("a") == 0


def test_empty_target_fails_closed():
    with pytest.raises(NoAvailableBackend):
        LoadBalancer().acquire([])


def test_multiple_models_are_rejected_instead_of_choosing_one():
    balancer = LoadBalancer()
    with pytest.raises(ValueError, match="at most one model"):
        balancer.acquire(["a", "b"])
    assert balancer.inflight("a") == 0
    assert balancer.inflight("b") == 0


def test_selection_snapshot_is_taken_before_increment():
    balancer = LoadBalancer()
    held = balancer.acquire(["a"])
    preview = balancer.acquire(["a"], dry_run=True)
    assert held.selection == {"available_models": ["a"], "inflight": {"a": 0}}
    assert preview.selection == {"available_models": ["a"], "inflight": {"a": 1}}
    preview.release()
    held.release()


def test_selection_snapshot_is_available_when_acquire_fails():
    with pytest.raises(NoAvailableBackend) as caught:
        LoadBalancer().acquire([])
    assert caught.value.selection == {"available_models": [], "inflight": {}}


def test_load_balancer_has_no_breaker_or_random_state():
    balancer = LoadBalancer()
    assert not hasattr(balancer, "breaker")
    assert not hasattr(balancer, "_rng")


def test_same_model_has_independent_inflight_per_tree():
    balancer = LoadBalancer()
    main = tree_scope("main")
    finance = tree_scope("finance")
    first = balancer.acquire(["shared"], scope=main)
    second = balancer.acquire(["shared"], scope=finance)
    assert balancer.inflight("shared", scope=main) == 1
    assert balancer.inflight("shared", scope=finance) == 1
    first.release()
    assert balancer.inflight("shared", scope=main) == 0
    assert balancer.inflight("shared", scope=finance) == 1
    second.release()


def test_tree_scope_rejects_an_empty_or_non_string_tree_id():
    for value in ("", None, 0):
        with pytest.raises(ValueError, match="tree_id must be nonempty"):
            tree_scope(value)


def test_runtime_model_key_keeps_the_bare_model_for_the_empty_scope():
    assert runtime_model_key("", "shared") == "shared"
    assert runtime_model_key(tree_scope("main"), "shared") == "tree:main:shared"
