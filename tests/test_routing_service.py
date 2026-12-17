"""RoutingService / ModelScheduler：图前会话粘性、单模型 Lease 与失效重决策。

图语义断言在 test_graph_evaluator.py；本文件覆盖 lookup →（miss 时 evaluate）→
acquire → put_if_absent 的次序、跨 target 保持、排除、dry-run、inflight 和 trace 契约。
"""
from __future__ import annotations

import asyncio

import pytest

from router.routing.graph.evaluator import GraphEvaluator
from router.routing.scheduler import LoadBalancer
from router.routing.scheduling import ModelScheduler
from router.routing.service import RoutingService
from router.routing.types import NoAvailableBackend, RoutingRequest
from router.upstream.runtime_keys import tree_scope
from tests.routing_fixtures import test_request_facts
from tests.test_graph_evaluator import (
    FakeJev,
    MODELS,
    NOW,
    SCENARIO_BY_ID,
    RecordingAffinity,
    RecordingBalancer,
    custom_tree,
    edge,
    make_snapshot,
    node,
    power_tree,
    run_scenario,
)


#: ``run_scenario`` 默认 power_tree 的 tree.id；Auto 调度作用域必须与它一致。
POWER_SCOPE = tree_scope("power-priority")
#: ``custom_tree`` 的 tree.id：粘性/重试测试使用的自定义图作用域。
CUSTOM_SCOPE = tree_scope("custom")


def test_route_composes_evaluator_then_scheduler_and_collects_shared_trace():
    decision, jev, balancer, _affinity = run_scenario("s1")

    assert [call["keys"] for call in jev.calls] == [["capability", "domain"]]
    assert decision.target.id == "power-target"
    assert decision.model == "qwen3.8-flash-sft"
    assert decision.reasoning == "high"
    assert decision.policy_path == "power-target"
    assert decision.sticky_hit is False
    assert decision.selection_reason == "target"
    assert [event["event"] for event in decision.trace[-3:]] == ["final", "schedule", "scheduled"]
    # RoutingService owns the shared list: evaluator events survive even without a caller sink.
    assert decision.trace[0]["event"] == "time"
    assert balancer.calls[-1]["models"] == ["qwen3.8-flash-sft"]


# 五场景矩阵的模型/推理契约：base 428a35d 的 tests/test_graph_scenarios.py 字面断言了
# s1–s3 的最终模型与推理档位；s4/s5 的模型有字面断言，推理档位则由未变更的
# tests/fixtures/graph_power.json 固定（deep-target=high / light-target=low）。
@pytest.mark.parametrize(
    ("scenario_id", "model", "reasoning", "selection_reason"),
    [
        ("s1", "qwen3.8-flash-sft", "high", "target"),
        ("s2", "qwen3-8b", "low", "target"),
        ("s3", "deepseek-v3", "high", "target"),
        ("s4", "deepseek-v3", "high", "target"),
        ("s5", "qwen3-8b", "low", "error_fallback"),
    ],
)
def test_scenario_matrix_schedules_expected_model_and_reasoning(
    scenario_id, model, reasoning, selection_reason,
):
    decision, _jev, balancer, _affinity = run_scenario(scenario_id)

    assert decision.model == model
    assert decision.reasoning == reasoning
    assert decision.selection_reason == selection_reason
    assert balancer.calls[-1]["models"] == [model]
    assert decision.trace[-1] == {
        "event": "scheduled",
        "model": model,
        "reason": selection_reason,
        "dry_run": False,
    }
    decision.release()


def test_schedule_trace_uses_actual_selection_and_preserves_event_order():
    decision, _jev, _balancer, _affinity = run_scenario("s1")
    schedule = next(event for event in decision.trace if event["event"] == "schedule")

    assert schedule == {
        "event": "schedule",
        "target_id": "power-target",
        "configured_models": ["qwen3.8-flash-sft"],
        "registered_models": ["qwen3.8-flash-sft"],
        "available_models": ["qwen3.8-flash-sft"],
        "unavailable": {},
        "inflight": {"qwen3.8-flash-sft": 0},
        "sticky": {"status": "disabled", "preferred_model": None},
    }


def test_schedule_trace_marks_no_session_and_sticky_miss():
    tree = power_tree(sticky={"enabled": True, "ttl_seconds": 60})
    no_session, *_rest = run_scenario("s1", tree=tree)
    miss, *_rest = run_scenario("s1", tree=tree, session_id="new-session")

    assert next(e for e in no_session.trace if e["event"] == "schedule")["sticky"] == {
        "status": "no_session", "preferred_model": None,
    }
    assert next(e for e in miss.trace if e["event"] == "schedule")["sticky"] == {
        "status": "miss", "preferred_model": None,
    }


def test_second_request_short_circuits_before_questions():
    tree = power_tree(sticky={"enabled": True, "ttl_seconds": 60})
    affinity = RecordingAffinity()
    balancer = RecordingBalancer()
    first, _jev1, _balancer1, _affinity1 = run_scenario(
        "s1", tree=tree, affinity=affinity, balancer=balancer,
        session_id="session-1",
    )
    first.release()

    second, jev2, _balancer2, _affinity2 = run_scenario(
        "s1", tree=tree, affinity=affinity, balancer=balancer,
        session_id="session-1",
    )
    assert jev2.calls == []
    assert second.sticky_hit is True
    assert second.selection_reason == "sticky"
    assert second.model == first.model
    assert second.target.id == first.target.id
    assert second.waves == ()
    assert second.answers == {}
    assert second.fallback_reason is None
    assert [event["event"] for event in second.trace] == [
        "final", "sticky_hit", "schedule", "scheduled",
    ]
    assert second.trace[0]["kind"] == "sticky"
    assert affinity.gets[-1]["touch"] is True
    assert len(affinity.puts) == 1
    second.release()


def test_sticky_keeps_first_target_when_next_graph_result_would_change():
    tree = power_tree(sticky={"enabled": True, "ttl_seconds": 60})
    affinity = RecordingAffinity()
    first, _jev1, _balancer1, _affinity1 = run_scenario(
        "s1", tree=tree, affinity=affinity, session_id="cross-target",
    )
    assert first.target.id == "power-target"
    first.release()

    second, jev2, _balancer2, _affinity2 = run_scenario(
        "s2", tree=tree, affinity=affinity, session_id="cross-target",
    )
    assert jev2.calls == []
    assert second.target.id == "power-target"
    assert second.model == first.model
    assert second.reasoning == first.reasoning == "high"
    assert second.sticky_hit is True
    second.release()


def test_error_fallback_sticky_keeps_fallback_reason():
    tree = power_tree(sticky={"enabled": True, "ttl_seconds": 60})
    affinity = RecordingAffinity()
    balancer = RecordingBalancer()

    first, _jev, _balancer, _affinity = run_scenario(
        "s5", tree=tree, affinity=affinity, balancer=balancer, session_id="fallback-session",
    )
    assert first.selection_reason == "error_fallback"
    assert first.fallback_reason == "error_fallback"
    assert first.target.id == "light-target"
    first.release()

    second, jev2, _balancer2, _affinity2 = run_scenario(
        "s5", tree=tree, affinity=affinity, balancer=balancer, session_id="fallback-session",
    )
    assert jev2.calls == []
    assert second.selection_reason == "sticky"
    assert second.sticky_hit is True
    assert second.fallback_reason is None
    assert second.waves == ()
    assert second.answers == {}
    assert second.target.id == "light-target"
    assert second.model == "qwen3-8b"
    second.release()


def test_no_candidate_fallback_sticky_keeps_cause():
    nodes = [
        node("start", "start"),
        node("t-safe", "target", priority=1, models=[{"model": "deepseek-v3"}]),
    ]
    tree_sticky = {"enabled": True, "ttl_seconds": 60}
    affinity = RecordingAffinity()
    balancer = RecordingBalancer()

    first, jev, _balancer, _affinity = run_scenario(
        "s1", tree=custom_tree(nodes, [], error_fallback="t-safe", sticky=tree_sticky),
        session_id="otherwise-session", affinity=affinity, balancer=balancer,
    )
    assert jev.calls == []
    assert first.selection_reason == "error_fallback"
    assert first.fallback_reason == "error_fallback"
    assert first.candidates == ()
    final_event = next(event for event in first.trace if event["event"] == "final")
    assert final_event["kind"] == "otherwise"
    assert final_event["candidates"] == []
    first.release()

    second, _jev2, _balancer2, _affinity2 = run_scenario(
        "s1", tree=custom_tree(nodes, [], error_fallback="t-safe", sticky=tree_sticky),
        session_id="otherwise-session", affinity=affinity, balancer=balancer,
    )
    assert second.selection_reason == "sticky"
    assert second.sticky_hit is True
    assert second.fallback_reason is None
    assert second.model == "deepseek-v3"
    second.release()


def test_dry_run_writes_nothing_and_trace_matches_decision():
    tree = power_tree(sticky={"enabled": True, "ttl_seconds": 60})
    affinity = RecordingAffinity()
    balancer = RecordingBalancer()

    decision, jev, _balancer, _affinity = run_scenario(
        "s1", tree=tree, dry_run=True, session_id="dry-session",
        affinity=affinity, balancer=balancer,
    )
    assert len(jev.calls) == 1
    assert affinity.puts == []
    assert affinity.gets and affinity.gets[-1]["touch"] is False
    assert balancer.calls[-1]["dry_run"] is True
    # Auto 调度必须把图作用域传给 LoadBalancer：裸键断言会漏掉跨图共享缺陷。
    assert balancer.calls[-1]["scope"] == POWER_SCOPE
    assert all(balancer.inflight(model, scope=POWER_SCOPE) == 0 for model in MODELS)
    scheduled = [event for event in decision.trace if event["event"] == "scheduled"]
    assert scheduled[-1]["dry_run"] is True

    final_event = next(event for event in decision.trace if event["event"] == "final")
    assert final_event["candidates"] == [
        {
            "target_id": candidate.target_id,
            "priority": candidate.priority,
            "via_node": candidate.via_node,
            "via_port": candidate.via_port,
            "wave": candidate.wave,
        }
        for candidate in decision.candidates
    ]
    wave_events = [event for event in decision.trace if event["event"] == "wave"]
    assert [
        (event["wave"], tuple(event["questions"]), event["failed"], event["error"])
        for event in wave_events
    ] == [
        (wave.wave, wave.questions, wave.failed, wave.error)
        for wave in decision.waves
    ]
    assert [(wave.wave, wave.questions) for wave in decision.waves] == [(1, ("capability", "domain"))]
    assert {(event["wave"], event["node_id"], event["via_port"])
            for event in decision.trace if event["event"] == "activate"} == {
        (0, "capability", "in_1"),
        (0, "domain", "in_1"),
        (1, "power-target", "in_1"),
        (1, "strong-target", "in_1"),
    }
    decision.release()
    decision.release()
    assert all(balancer.inflight(model, scope=POWER_SCOPE) == 0 for model in MODELS)


def test_excluded_target_model_does_not_fall_to_next_priority():
    balancer = RecordingBalancer()
    with pytest.raises(NoAvailableBackend):
        run_scenario(
            "s1", balancer=balancer,
            excluded_models=frozenset({"qwen3.8-flash-sft"}),
        )
    # 只在最终 target 内调度；没有任何 acquire 尝试，更不会改选 strong-target(p3)。
    assert balancer.calls == []


def test_fallback_model_without_backend_fails_closed():
    nodes = [
        node("start", "start"),
        node("t-safe", "target", priority=1, models=[{"model": "unregistered-model"}]),
    ]
    balancer = RecordingBalancer()
    with pytest.raises(NoAvailableBackend):
        run_scenario(
            "s1", tree=custom_tree(nodes, [], error_fallback="t-safe"), balancer=balancer,
        )
    assert balancer.calls == []


def test_all_models_excluded_fails_after_lookup_without_acquire_or_write():
    trace = []
    balancer = RecordingBalancer()
    affinity = RecordingAffinity()
    tree = power_tree(sticky={"enabled": True, "ttl_seconds": 60})

    with pytest.raises(NoAvailableBackend):
        run_scenario(
            "s1", tree=tree, session_id="session-1", balancer=balancer,
            affinity=affinity, trace_sink=trace,
            excluded_models=frozenset({"qwen3.8-flash-sft"}),
        )

    assert balancer.calls == []
    assert len(affinity.gets) == 1
    assert affinity.gets[0]["touch"] is True
    assert affinity.puts == []
    assert trace[-1]["event"] == "schedule"
    assert trace[-1]["available_models"] == []
    assert trace[-1]["unavailable"] == {
        "qwen3.8-flash-sft": "breaker_excluded",
    }
    assert trace[-1]["sticky"] == {"status": "miss", "preferred_model": None}


def test_sticky_shared_model_keeps_original_target_reasoning():
    nodes = [
        node("start", "start"),
        node("q", "question", question_type="choice", instructions="选择能力",
             options=[
                 {"key": "easy", "label": "EASY", "capability": "easy capability"},
                 {"key": "strong", "label": "STRONG", "capability": "strong capability"},
             ]),
        node("t-low", "target", priority=1,
             models=[{"model": "qwen3-8b", "reasoning": "low"}]),
        node("t-high", "target", priority=5,
             models=[{"model": "qwen3-8b", "reasoning": "high"}]),
    ]
    edges = [
        edge("e-start-q", "start", "out", "q", "in_1"),
        edge("e-q-low", "q", "selected.easy", "t-low", "in_1"),
        edge("e-q-high", "q", "selected.strong", "t-high", "in_1"),
    ]
    scenario = {"answers": {"q": {"probs": {"easy": 0.1, "strong": 0.9}}}}
    affinity = RecordingAffinity()
    balancer = RecordingBalancer()
    tree = custom_tree(nodes, edges, error_fallback="t-low",
                       sticky={"enabled": True, "ttl_seconds": 60})

    first, _jev1, _balancer1, _affinity1 = run_scenario(
        "s1", tree=tree, scenario=scenario, session_id="shared-model",
        affinity=affinity, balancer=balancer, text="请求", now=NOW,
    )
    assert first.target.id == "t-high"
    assert first.model == "qwen3-8b"
    assert first.reasoning == "high"
    assert affinity.puts[-1]["target_id"] == "t-high"
    first.release()

    second, jev2, _balancer2, _affinity2 = run_scenario(
        "s1", tree=tree,
        scenario={"answers": {"q": {"probs": {"easy": 0.9, "strong": 0.1}}}},
        session_id="shared-model", affinity=affinity, balancer=balancer,
        text="请求", now=NOW,
    )
    assert jev2.calls == []
    assert second.target.id == "t-high"
    assert second.model == "qwen3-8b"
    assert second.reasoning == "high"
    assert second.sticky_hit is True
    assert second.selection_reason == "sticky"
    second.release()


def test_release_is_idempotent_and_lease_is_the_only_release_point():
    decision, _jev, balancer, _affinity = run_scenario("s1")
    assert not hasattr(decision, "_released")
    assert balancer.inflight(decision.model, scope=POWER_SCOPE) == 1

    decision.release()
    decision.release()
    assert balancer.inflight(decision.model, scope=POWER_SCOPE) == 0


def test_expired_session_re_runs_graph_and_replaces_affinity():
    clock = [0.0]
    affinity = RecordingAffinity(clock=lambda: clock[0])
    tree = power_tree(sticky={"enabled": True, "ttl_seconds": 60})
    first, _jev1, _balancer1, _affinity1 = run_scenario(
        "s1", tree=tree, affinity=affinity, session_id="expiry",
    )
    first.release()
    clock[0] = 61

    second, jev2, _balancer2, _affinity2 = run_scenario(
        "s2", tree=tree, affinity=affinity, session_id="expiry",
    )
    assert len(jev2.calls) == 1
    assert second.sticky_hit is False
    assert second.selection_reason == "target"
    assert second.target.id == "light-target"
    assert len(affinity.puts) == 2
    second.release()


class FailFirstAcquireBalancer(RecordingBalancer):
    def acquire(self, models, *, dry_run=False, scope=""):
        self.calls.append({
            "models": list(models), "dry_run": dry_run, "scope": scope,
        })
        if len(self.calls) == 1:
            raise NoAvailableBackend(
                "sticky lease lost", selection=self.selection(models, scope=scope))
        return LoadBalancer.acquire(self, models, dry_run=dry_run, scope=scope)


def test_sticky_lease_race_redecides_once_without_duplicate_final():
    tree = power_tree(sticky={"enabled": True, "ttl_seconds": 60})
    snapshot = make_snapshot(tree)
    affinity = RecordingAffinity()
    assert affinity.put_if_absent(
        "race", "qwen3.8-flash-sft", target_id="power-target",
        tree_revision=snapshot.tree_revision, ttl_seconds=60,
    ) is True
    balancer = FailFirstAcquireBalancer()
    jev = FakeJev(SCENARIO_BY_ID["s1"])
    service = RoutingService(GraphEvaluator(jev), ModelScheduler(affinity, balancer))
    trace = []

    decision = asyncio.run(service.route(
        snapshot,
        RoutingRequest.from_text(
            snapshot, "请求", request_facts=test_request_facts(), session_id="race"),
        now=NOW, trace_sink=trace,
    ))
    assert decision.sticky_hit is False
    assert decision.selection_reason == "target"
    assert decision.model == "qwen3.8-flash-sft"
    assert len(jev.calls) == 1
    assert len(balancer.calls) == 2
    assert [call["scope"] for call in balancer.calls] == [POWER_SCOPE, POWER_SCOPE]
    assert [event["event"] for event in trace].count("final") == 1
    assert not [event for event in trace if event["event"] == "sticky_hit"]
    schedule = next(event for event in trace if event["event"] == "schedule")
    assert schedule["sticky"] == {"status": "unavailable", "preferred_model": None}
    decision.release()


@pytest.mark.parametrize("kind", ["missing_target", "model_mismatch", "unregistered"])
@pytest.mark.parametrize("dry_run", [False, True])
def test_lookup_rejects_stale_snapshot_entry_and_only_real_requests_invalidate(
    kind, dry_run,
):
    sticky = {"enabled": True, "ttl_seconds": 60}
    if kind == "unregistered":
        nodes = [
            node("start", "start"),
            node("t", "target", priority=1, models=[{"model": "missing"}]),
        ]
        tree = custom_tree(
            nodes,
            [edge("e", "start", "out", "t", "in_1")],
            error_fallback="t", sticky=sticky,
        )
        target_id, model = "t", "missing"
    else:
        tree = power_tree(sticky=sticky)
        target_id = "deleted" if kind == "missing_target" else "power-target"
        model = "qwen3.8-flash-sft" if kind == "missing_target" else "qwen3-8b"
    snapshot = make_snapshot(tree)
    affinity = RecordingAffinity()
    assert affinity.put_if_absent(
        "stale", model, target_id=target_id,
        tree_revision=snapshot.tree_revision, ttl_seconds=60,
    ) is True
    request = RoutingRequest.from_text(
        snapshot, "请求", request_facts=test_request_facts(), session_id="stale")

    selection = ModelScheduler(affinity, RecordingBalancer()).lookup_sticky(
        snapshot=snapshot, request=request, dry_run=dry_run)
    assert selection is None
    assert len(affinity) == (1 if dry_run else 0)
    assert affinity.gets[-1]["touch"] is not dry_run


def test_tree_revision_change_re_runs_graph_and_starts_new_affinity():
    affinity = RecordingAffinity()
    first_tree = power_tree(sticky={"enabled": True, "ttl_seconds": 60})
    first, _jev1, _balancer1, _affinity1 = run_scenario(
        "s1", tree=first_tree, affinity=affinity, session_id="revision",
    )
    first.release()
    changed_tree = power_tree(sticky={"enabled": True, "ttl_seconds": 120})

    second, jev2, _balancer2, _affinity2 = run_scenario(
        "s2", tree=changed_tree, affinity=affinity, session_id="revision",
    )
    assert len(jev2.calls) == 1
    assert second.sticky_hit is False
    assert second.target.id == "light-target"
    assert second.selection_reason == "target"
    assert len(affinity.puts) == 2
    second.release()
