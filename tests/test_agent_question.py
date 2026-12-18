from copy import deepcopy

import pytest

from router.jev.client import ChoiceAnswer, NoulAnswer
from router.routing.agent import (
    AGENT_INSTRUCTIONS,
    agent_answer_ports,
    agent_decision_question,
)
from router.routing.graph.model import graph_from_dict
from router.routing.graph.ports import Port, output_ports
from router.routing.graph.validate import validate_graph_structure
from router.routing.tree import (
    tree_from_dict,
    tree_revision_of,
    tree_storage_dict,
    tree_to_dict,
)
from tests.routing_fixtures import graph_dict, test_request_facts, tree_dict
from tests.test_graph_evaluator import choice_options, edge, evaluate_custom, node


def agent_tree():
    root = graph_dict()
    root["nodes"].insert(1, {
        "id": "q-agent", "type": "question", "question_type": "agent",
        "title": "Agent 请求判断（实验）",
    })
    root["edges"].append({
        "id": "e-start-agent", "source": "start", "source_port": "out",
        "target": "q-agent", "target_port": "in_1", "condition": None,
    })
    return tree_dict("agent-test", root=root)


def test_agent_document_has_direct_boolean_yes_no_ports():
    tree = tree_from_dict(agent_tree())
    node = next(node for node in tree.root.nodes if node.id == "q-agent")
    assert node.instructions == ""
    assert output_ports(node) == (
        Port("yes", "boolean"),
        Port("no", "boolean"),
    )
    projected = next(node for node in tree_storage_dict(tree)["root"]["nodes"]
                     if node["id"] == "q-agent")
    assert projected == {
        "id": "q-agent", "type": "question", "question_type": "agent",
        "title": "Agent 请求判断（实验）",
    }
    assert tree_to_dict(tree)["root"]["nodes"]


def test_existing_noul_ports_remain_numeric():
    root = graph_from_dict({
        "id": "root", "type": "graph",
        "nodes": [{"id": "q", "type": "question", "question_type": "noul",
                   "instructions": "继续吗？"}],
        "edges": [], "error_fallback": None,
    })
    assert [(port.name, port.kind) for port in output_ports(root.nodes[0])] == [
        ("yes", "number"), ("no", "number")
    ]


@pytest.mark.parametrize("field,value,kind", [
    ("instructions", "custom prompt", "agent_instructions_forbidden"),
    ("options", [{"key": "yes", "label": "是", "capability": "是"}],
     "agent_fields_forbidden"),
    ("criteria", [0, 1], "agent_fields_forbidden"),
])
def test_agent_rejects_custom_configuration(field, value, kind):
    raw = agent_tree()
    node = next(node for node in raw["root"]["nodes"] if node["id"] == "q-agent")
    node[field] = value
    issues = validate_graph_structure(tree_from_dict(raw))
    assert any(issue.code == "question_incomplete"
               and issue.params.get("kind") == kind for issue in issues)


def test_agent_layout_and_question_type_revision_semantics():
    raw = agent_tree()
    before = tree_from_dict(raw)
    # tree_dict() 夹具不携带 tree_revision 字段（仓储保存时才回填），
    # 所以与既有 revision 测试同口径：比较 tree_revision_of 的计算值。
    base = tree_revision_of(before)
    moved = deepcopy(raw)
    moved.setdefault("canvas", {})["q-agent"] = {"x": 999, "y": 999}
    assert tree_revision_of(tree_from_dict(moved)) == base

    changed = deepcopy(raw)
    node = next(node for node in changed["root"]["nodes"] if node["id"] == "q-agent")
    node["question_type"] = "noul"
    node["instructions"] = "继续吗？"
    assert tree_revision_of(tree_from_dict(changed)) != base

# ---------------------------------------------------------------------------
# Task 2: JEV noul 适配层（纯函数）
# ---------------------------------------------------------------------------


def answer(yes):
    return NoulAnswer(yes=yes, no=1 - yes, usage={"input_tokens": 20},
                      duration_ms=12.0)


def test_agent_adapter_uses_existing_noul_and_only_boolean_fact():
    question = agent_decision_question(test_request_facts(True))
    assert question.question_type == "noul"
    assert "has_tool_history=true" in question.instructions
    assert AGENT_INSTRUCTIONS in question.instructions
    for forbidden in ("Read", "iscpUtils.js", "PI-Desktop", "fileBytes"):
        assert forbidden not in question.instructions


@pytest.mark.parametrize("probability,expected", [
    (0.86, {"yes": True, "no": False}),
    (0.14, {"yes": False, "no": True}),
    (0.50, {"yes": False, "no": True}),
])
def test_agent_answer_is_boolean_complementary_argmax(probability, expected):
    assert agent_answer_ports(answer(probability)) == expected


# ---------------------------------------------------------------------------
# Task 2: 图执行用例（两目标拓扑：yes → Agent 目标，no → 非 Agent 目标）
# ---------------------------------------------------------------------------

AGENT_TITLE = "Agent 请求判断（实验）"


def agent_exec_nodes():
    """start → q-agent；yes → agent-target，no → plain-target；safe 为兜底。"""
    return [
        node("start", "start"),
        node("q-agent", "question", question_type="agent", title=AGENT_TITLE),
        node("agent-target", "target", priority=2,
             models=[{"model": "fast", "reasoning": None}]),
        node("plain-target", "target", priority=1,
             models=[{"model": "fast", "reasoning": None}]),
        node("safe-target", "target", priority=0,
             models=[{"model": "fast", "reasoning": None}]),
    ]


def agent_exec_edges():
    return [
        edge("e-start-agent", "start", "out", "q-agent", "in_1"),
        edge("e-agent-yes", "q-agent", "yes", "agent-target", "in_1"),
        edge("e-agent-no", "q-agent", "no", "plain-target", "in_1"),
    ]


def agent_question_event(trace, node_id="q-agent"):
    events = [
        event for event in trace
        if event["event"] == "question" and event["node_id"] == node_id
    ]
    assert len(events) == 1
    return events[0]


def test_agent_yes_and_no_ports_route_to_the_two_connected_targets():
    yes_outcome, _jev, yes_trace = evaluate_custom(
        agent_exec_nodes(), agent_exec_edges(), error_fallback="safe-target",
        scenario={"answers": {"q-agent": {"yes": 0.9}}},
        request_facts=test_request_facts(True),
    )
    assert yes_outcome.target.id == "agent-target"
    assert agent_question_event(yes_trace)["ports"] == {"yes": True, "no": False}

    no_outcome, _jev, no_trace = evaluate_custom(
        agent_exec_nodes(), agent_exec_edges(), error_fallback="safe-target",
        scenario={"answers": {"q-agent": {"yes": 0.2}}},
        request_facts=test_request_facts(True),
    )
    assert no_outcome.target.id == "plain-target"
    assert agent_question_event(no_trace)["ports"] == {"yes": False, "no": True}


def test_negated_agent_edge_is_invalid_at_runtime_not_silently_honored():
    """R1 server guard：is false 取反边在运行时是 invalid（UNKNOWN），
    绝不静默把 yes=true 翻成激活 agent-target（保存/导入路径已被结构校验拒绝）。"""
    edges = [
        edge("e-start-agent", "start", "out", "q-agent", "in_1"),
        edge("e-agent-yes", "q-agent", "yes", "agent-target", "in_1",
             condition={"op": "is", "value": False}),
        edge("e-agent-no", "q-agent", "no", "plain-target", "in_1"),
    ]
    outcome, _jev, trace = evaluate_custom(
        agent_exec_nodes(), edges, error_fallback="safe-target",
        scenario={"answers": {"q-agent": {"yes": 0.9}}},
        request_facts=test_request_facts(True),
    )
    slot = next(event for event in trace
                if event["event"] == "slot" and event["edge_id"] == "e-agent-yes")
    assert slot["status"] == "invalid"
    assert not [event for event in trace
                if event["event"] == "activate" and event["node_id"] == "agent-target"]
    # 无目标被激活 → error fallback，而不是静默反转后的 agent-target。
    assert outcome.target.id == "safe-target"
    assert outcome.kind == "otherwise"


def test_s0231_style_fact_true_high_noul_selects_agent_target_in_one_wave():
    outcome, jev, trace = evaluate_custom(
        agent_exec_nodes(), agent_exec_edges(), error_fallback="safe-target",
        scenario={"answers": {"q-agent": {"yes": 0.93}}},
        text="继续当前任务",
        request_facts=test_request_facts(True),
    )
    assert outcome.target.id == "agent-target"
    assert outcome.kind == "target"
    assert len(outcome.waves) == 1
    assert outcome.waves[0].failed is False
    assert outcome.waves[0].questions == ("q-agent",)
    assert len(jev.calls) == 1
    event = agent_question_event(trace)
    # Agent 专属机器字段（spec §9.1），ports 为互补布尔。
    assert set(event) == {
        "event", "wave", "node_id", "ports", "duration_ms", "usage",
        "question_type", "selected", "noul", "margin",
    }
    assert event["question_type"] == "agent"
    assert event["selected"] == "yes"
    assert event["noul"] == 0.93
    assert event["margin"] == pytest.approx(0.86)
    assert event["ports"] == {"yes": True, "no": False}
    assert event["duration_ms"] == 12.0
    assert event["usage"] == {"input_tokens": 20}
    assert [candidate.target_id for candidate in outcome.candidates] == ["agent-target"]


def test_first_turn_fact_false_high_noul_still_selects_agent_target():
    # 首轮 Agent 没有工具历史，仍由语义判断得出“是”：缺席不是判否规则。
    outcome, _jev, trace = evaluate_custom(
        agent_exec_nodes(), agent_exec_edges(), error_fallback="safe-target",
        scenario={"answers": {"q-agent": {"yes": 0.81}}},
        text="读取这个仓库、修改实现并运行测试",
        request_facts=test_request_facts(False),
    )
    assert outcome.target.id == "agent-target"
    event = agent_question_event(trace)
    assert event["selected"] == "yes"
    assert event["noul"] == 0.81
    assert event["margin"] == pytest.approx(0.62)
    assert event["ports"] == {"yes": True, "no": False}


def test_fact_true_with_low_noul_selects_non_agent_target():
    # 事实只是辅助证据：has_tool_history=true 但 noul 低 → 仍走非 Agent 目标。
    outcome, _jev, trace = evaluate_custom(
        agent_exec_nodes(), agent_exec_edges(), error_fallback="safe-target",
        scenario={"answers": {"q-agent": {"yes": 0.10}}},
        request_facts=test_request_facts(True),
    )
    assert outcome.target.id == "plain-target"
    event = agent_question_event(trace)
    assert event["selected"] == "no"
    assert event["noul"] == 0.10
    assert event["margin"] == pytest.approx(-0.8)
    assert event["ports"] == {"yes": False, "no": True}


def test_no_path_runs_second_wave_and_preserves_existing_choice_answer():
    nodes = [
        node("start", "start"),
        node("q-agent", "question", question_type="agent", title=AGENT_TITLE),
        node("q-model", "question", question_type="choice", instructions="选择能力",
             options=choice_options("easy", "strong")),
        node("agent-target", "target", priority=2,
             models=[{"model": "fast", "reasoning": None}]),
        node("model-target", "target", priority=1,
             models=[{"model": "fast", "reasoning": None}]),
    ]
    edges = [
        edge("e-start-agent", "start", "out", "q-agent", "in_1"),
        edge("e-agent-yes", "q-agent", "yes", "agent-target", "in_1"),
        edge("e-agent-no", "q-agent", "no", "q-model", "in_1"),
        edge("e-model-strong", "q-model", "selected.strong", "model-target", "in_1"),
    ]
    outcome, jev, trace = evaluate_custom(
        nodes, edges, error_fallback="model-target",
        scenario={"answers": {
            "q-agent": {"yes": 0.1},
            "q-model": {"probs": {"easy": 0.25, "strong": 0.75}},
        }},
        request_facts=test_request_facts(False),
    )
    # 否路径继续执行原 q-model：第二波，且既有 choice 答案形状完全保留。
    assert [call["keys"] for call in jev.calls] == [["q-agent"], ["q-model"]]
    assert [(wave.wave, wave.questions, wave.failed) for wave in outcome.waves] == [
        (1, ("q-agent",), False),
        (2, ("q-model",), False),
    ]
    agent_event = agent_question_event(trace)
    assert agent_event["selected"] == "no"
    assert agent_event["noul"] == 0.1
    choice_event = agent_question_event(trace, "q-model")
    assert set(choice_event) == {
        "event", "wave", "node_id", "ports", "duration_ms", "usage",
        "selected", "p_top", "margin",
    }
    assert choice_event["selected"] == "strong"
    assert choice_event["ports"]["prob.strong"] == 0.75
    assert choice_event["ports"]["p_top"] == 0.75
    assert choice_event["ports"]["margin"] == pytest.approx(0.5)
    assert isinstance(outcome.answers["q-agent"], NoulAnswer)
    assert isinstance(outcome.answers["q-model"], ChoiceAnswer)
    assert outcome.target.id == "model-target"
    # yes 端口为 false：Agent 目标从未被激活。
    assert not [
        event for event in trace
        if event["event"] == "activate" and event["node_id"] == "agent-target"
    ]


def test_jev_exception_falls_back_without_agent_answer_and_never_no():
    outcome, jev, trace = evaluate_custom(
        agent_exec_nodes(), agent_exec_edges(), error_fallback="safe-target",
        scenario={"fail": {"wave": 1, "message": "JEV timeout"},
                  "answers": {"q-agent": {"yes": 0.9}}},
        request_facts=test_request_facts(True),
    )
    # JEV 失败走 error fallback：不发 Agent question 事件，no 输出绝不落成 true。
    assert outcome.kind == "error_fallback"
    assert outcome.fallback_reason == "error_fallback"
    assert outcome.failure_reason == "JEV timeout"
    assert outcome.target.id == "safe-target"
    assert outcome.candidates == ()
    assert outcome.answers == {}
    assert outcome.waves[0].failed is True
    assert outcome.waves[0].error == "JEV timeout"
    assert not [event for event in trace if event["event"] == "question"]
    agent_slots = [
        event for event in trace
        if event["event"] == "slot" and event["source"] == "q-agent"
    ]
    assert agent_slots
    assert all(
        slot["status"] == "unknown" and slot["raw"] is None
        for slot in agent_slots
    )
    assert not [
        event for event in trace
        if event["event"] == "activate"
        and event["node_id"] in {"agent-target", "plain-target"}
    ]
    fallback = next(event for event in trace if event["event"] == "fallback")
    assert fallback == {
        "event": "fallback", "target_id": "safe-target", "reason": "JEV timeout",
    }


def test_request_condition_source_is_removed_but_agent_fact_remains():
    raw = tree_dict()
    raw["root"]["nodes"].append({
        "id": "legacy-request", "type": "condition", "source": "request",
        "fact": "has_tool_history",
    })
    raw["root"]["edges"].append({
        "id": "e-legacy", "source": "start", "source_port": "out",
        "target": "legacy-request", "target_port": "in_1", "condition": None,
    })
    with pytest.raises(ValueError, match="source"):
        tree_from_dict(raw)

    question = agent_decision_question(test_request_facts(True))
    assert question.question_type == "noul"
    assert "has_tool_history=true" in question.instructions
    for forbidden in ("Read", "iscpUtils.js", "PI-Desktop", "fileBytes"):
        assert forbidden not in question.instructions


def test_condition_model_has_no_fact_field():
    from dataclasses import fields
    from router.routing.graph.model import ConditionNode

    assert "fact" not in {field.name for field in fields(ConditionNode)}
    raw = graph_dict()
    raw["nodes"].append({
        "id": "legacy-request", "type": "condition", "source": "request",
        "fact": "has_tool_history",
    })
    raw["edges"].append({
        "id": "e-legacy", "source": "start", "source_port": "out",
        "target": "legacy-request", "target_port": "in_1", "condition": None,
    })
    with pytest.raises(ValueError, match="source|fact"):
        graph_from_dict(raw)

    # 合法 text 条件携带已删除的 fact 键：source 检查不拦截，必须由未知字段
    # 拒绝直接报出 fact 本身（fresh 文档：legacy 节点会先抛 source 错误）。
    raw = graph_dict()
    raw["nodes"].append({
        "id": "text-with-fact", "type": "condition", "source": "text",
        "contains_any": ["跳闸"], "fact": "has_tool_history",
    })
    raw["edges"].append({
        "id": "e-text-fact", "source": "start", "source_port": "out",
        "target": "text-with-fact", "target_port": "in_1", "condition": None,
    })
    with pytest.raises(ValueError, match="fact"):
        graph_from_dict(raw)


def test_old_agent_gate_generator_is_removed():
    from pathlib import Path
    assert not Path("out/routepilot-cd/build_agent_gate.py").exists()
