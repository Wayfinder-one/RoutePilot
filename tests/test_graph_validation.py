"""Graph v4 校验器测试：结构码表（spec §5.2）+ 启用码表（spec §5.3）+ Task-1 冻结修正。"""
import json
from dataclasses import replace
from pathlib import Path

import pytest

from router.api.issue_presenter import present_issue
from router.routing.graph.model import graph_from_dict, graph_to_dict
from router.routing.graph.validate import (
    EnableContext,
    validate_graph_for_enable,
    validate_graph_structure,
)
from router.routing.tree import tree_from_dict
from tests.routing_fixtures import enable_context, graph_dict, huge_chain_graph, tree_dict

EDGE_ISSUE_CODES = {
    "edge_endpoint_missing",
    "edge_port_missing",
    "slot_conflict",
    "edge_cycle",
    "numeric_edge_condition_missing",
    "numeric_edge_condition_invalid",
    "boolean_edge_condition_invalid",
}


# ───────────────────────────── helpers ─────────────────────────────


def message(issue):
    """Issue is machine-only; bilingual copy comes from the presenter."""
    return present_issue(issue)


def structure(raw):
    return validate_graph_structure(tree_from_dict(tree_dict(root=raw)))


def codes(raw):
    return {issue.code for issue in structure(raw)}


def edge_issue(raw, code):
    """断言 code 恰好出现，且每个该类 issue 的 node_id/edge_id/port 均为非空字符串。"""
    issues = [issue for issue in structure(raw) if issue.code == code]
    assert issues, f"expected issue {code}, got {[i.code for i in structure(raw)]}"
    for issue in issues:
        assert issue.node_id, (issue.code, issue.node_id)
        assert isinstance(issue.edge_id, str) and issue.edge_id, issue
        assert isinstance(issue.port, str) and issue.port, issue
        assert issue.level == "hard"
        assert message(issue)["zh"] and message(issue)["en"]
    return issues[0]


def with_targets(raw, *extra):
    """追加若干 target 节点（priority 依次递增）并从 start 连入，保证 v7 可达。"""
    base = len([node for node in raw["nodes"] if node["type"] == "target"])
    for index, node_id in enumerate(extra, start=1):
        raw["nodes"].append({
            "id": node_id, "type": "target", "priority": base + index, "models": [{"model": "fast", "reasoning": None}],
        })
        raw["edges"].append({
            "id": f"e-start-{node_id}", "source": "start", "source_port": "out",
            "target": node_id, "target_port": "in_1", "condition": None,
        })
    return raw


def with_condition(raw, node):
    """追加一个 condition 节点并从 start 连入（v7 要求每个节点可达）。"""
    raw["nodes"].append(node)
    raw["edges"].append({
        "id": f"e-start-{node['id']}", "source": "start", "source_port": "out",
        "target": node["id"], "target_port": "in_1", "condition": None,
    })
    return raw


def numeric_edge_raw(condition):
    """q 的数值端口 prob.easy → safe，用于数值条件非法性用例。"""
    raw = graph_dict()
    raw["edges"][1] = {
        "id": "e-q-safe", "source": "q", "source_port": "prob.easy",
        "target": "safe", "target_port": "in_1", "condition": condition,
    }
    return raw


def question_chain_raw(length):
    """start → q1 → … → qN 的 noul 问题链 + 兜底 target。"""
    raw = graph_dict()
    raw["nodes"] = [raw["nodes"][0]]  # 只留 start
    raw["edges"] = []
    for index in range(1, length + 1):
        raw["nodes"].append({
            "id": f"q{index}", "type": "question", "question_type": "noul",
            "instructions": "是否复杂",
        })
    raw["nodes"].append({
        "id": "sink", "type": "target", "priority": 1,
        "models": [{"model": "fast", "reasoning": None}],
    })
    previous = "start"
    for index in range(1, length + 1):
        raw["edges"].append({
            "id": f"e-q{index}", "source": previous,
            "source_port": "out" if previous == "start" else "yes",
            "target": f"q{index}", "target_port": "in_1",
            "condition": None if previous == "start" else {"op": "gt", "value": 0.5},
        })
        previous = f"q{index}"
    raw["error_fallback"] = "sink"
    return raw


def score_raw(criteria):
    raw = graph_dict()
    raw["nodes"].append({
        "id": "sc", "type": "question", "question_type": "score",
        "instructions": "评分", "criteria": criteria,
    })
    raw["edges"].append({
        "id": "e-start-sc", "source": "start", "source_port": "out",
        "target": "sc", "target_port": "in_1", "condition": None,
    })
    return raw


def condition_chain_raw(length):
    """start → q1 → cond2 → q2 → cond3 → q3 …：condition 插在问题之间，不消耗链深。"""
    raw = {
        "id": "root", "type": "graph",
        "nodes": [
            {"id": "start", "type": "start"},
            {"id": "sink", "type": "target", "priority": 1,
             "models": [{"model": "fast", "reasoning": None}]},
        ],
        "edges": [],
        "error_fallback": "sink",
    }
    for index in range(1, length + 1):
        raw["nodes"].append({
            "id": f"q{index}", "type": "question", "question_type": "noul",
            "instructions": "是否复杂",
        })
        if index == 1:
            raw["edges"].append({
                "id": "e-start-q1", "source": "start", "source_port": "out",
                "target": "q1", "target_port": "in_1", "condition": None,
            })
            continue
        cond = f"cond{index}"
        raw["nodes"].append({
            "id": cond, "type": "condition", "source": "text",
            "contains_any": ["抢修"],
        })
        raw["edges"].append({
            "id": f"e-q{index - 1}-{cond}", "source": f"q{index - 1}",
            "source_port": "yes", "target": cond, "target_port": "in_1",
            "condition": {"op": "gt", "value": 0.5},
        })
        raw["edges"].append({
            "id": f"e-{cond}-q{index}", "source": cond, "source_port": "out",
            "target": f"q{index}", "target_port": "in_1", "condition": None,
        })
    return raw


def document_with_condition_no_edges():
    """其余节点都连通、只有一个 condition 浮空（v7 必须报 node_unreachable）。"""
    raw = graph_dict()
    raw["nodes"].append({
        "id": "cond", "type": "condition", "source": "text", "contains_any": ["抢修"],
    })
    return raw


def document_with_fallback_only_target():
    """零入边 + error_fallback 指向唯一 target：v7 唯一豁免，必须无 unreachable。"""
    return {
        "id": "root", "type": "graph",
        "nodes": [
            {"id": "start", "type": "start"},
            {"id": "safe", "type": "target", "priority": 1,
             "models": [{"model": "fast", "reasoning": None}]},
        ],
        "edges": [],
        "error_fallback": "safe",
    }


# ─────────────────────── brief-verbatim tests ───────────────────────


def test_reachable_condition_can_activate_question():
    """v7：condition 自身必须从 start 可达；可达后其下游 question 也合法可达。"""
    raw = tree_dict()
    root = raw["root"]
    root["nodes"].insert(1, {"id": "c", "type": "condition", "source": "text", "contains_any": ["抢修"]})
    root["edges"][0].update({"source": "c", "source_port": "out", "id": "e-c-q"})
    root["edges"].insert(0, {
        "id": "e-start-c", "source": "start", "source_port": "out",
        "target": "c", "target_port": "in_1", "condition": None,
    })
    assert validate_graph_structure(tree_from_dict(raw)) == []


def test_invalid_timezone_is_a_structure_error():
    raw = tree_dict()
    raw["timezone"] = "Mars/Olympus"
    assert {i.code for i in validate_graph_structure(tree_from_dict(raw))} == {"invalid_timezone"}


def test_empty_target_models_saved_but_not_enabled():
    raw = tree_dict()
    raw["root"]["nodes"][-1]["models"] = []
    tree = tree_from_dict(raw)
    assert validate_graph_structure(tree) == []
    assert "target_models_required" in {i.code for i in validate_graph_for_enable(tree, enable_context())}


# ───────────────────────── id / endpoint ────────────────────────────


def test_duplicate_node_id():
    raw = graph_dict()
    raw["nodes"].append({
        "id": "q", "type": "question", "question_type": "choice", "instructions": "选择", "options": [
            {"key": "easy", "label": "轻量", "capability": "简单请求"},
            {"key": "strong", "label": "增强", "capability": "复杂请求"},
        ],
    })
    assert codes(raw) == {"duplicate_node_id"}
    issue = next(issue for issue in structure(raw) if issue.code == "duplicate_node_id")
    assert issue.node_id == "q"


def test_duplicate_edge_id():
    raw = graph_dict()
    raw["edges"][1]["id"] = "e-start-q"
    assert codes(raw) == {"duplicate_edge_id"}
    issue = next(issue for issue in structure(raw) if issue.code == "duplicate_edge_id")
    assert issue.edge_id == "e-start-q"


def test_edge_endpoint_missing():
    raw = graph_dict()
    raw["edges"][1]["target"] = "ghost"
    assert codes(raw) == {"edge_endpoint_missing"}
    assert edge_issue(raw, "edge_endpoint_missing").node_id == "ghost"
    raw = graph_dict()
    raw["edges"].append({
        "id": "e-ghost-q", "source": "ghost", "source_port": "out",
        "target": "q", "target_port": "in_2", "condition": None,
    })
    assert codes(raw) == {"edge_endpoint_missing"}
    assert edge_issue(raw, "edge_endpoint_missing").node_id == "ghost"


def test_unknown_output_port_and_dangling_option_edge():
    raw = graph_dict()
    raw["edges"][1]["source_port"] = "selected.ghost"  # 选项删除后的悬空边
    assert codes(raw) == {"edge_port_missing"}
    issue = edge_issue(raw, "edge_port_missing")
    assert issue.node_id == "q" and issue.port == "selected.ghost"


def test_unknown_input_slot():
    raw = graph_dict()
    raw["edges"][0]["target_port"] = "in_0"  # 槽位编号从 in_1 起
    assert codes(raw) == {"edge_port_missing"}
    issue = edge_issue(raw, "edge_port_missing")
    assert issue.node_id == "q" and issue.port == "in_0"
    raw = graph_dict()
    raw["edges"][0]["target_port"] = "slot1"  # 不符合 in_N 格式
    assert codes(raw) == {"edge_port_missing"}
    raw = graph_dict()
    raw["edges"][0]["target_port"] = "in_9"
    assert codes(raw) == set()  # 槽位允许稀疏编号（删除不重排，空槽复用）
    raw = graph_dict()
    raw["edges"][0]["target_port"] = "in_400"
    assert codes(raw) == set()  # 槽位编号上限 = 边限额
    raw = graph_dict()
    raw["edges"][0]["target_port"] = "in_401"  # 超上限编号不得让控制台物化海量槽位行
    assert codes(raw) == {"edge_port_missing"}
    issue = edge_issue(raw, "edge_port_missing")
    assert issue.node_id == "q" and issue.port == "in_401"
    raw = graph_dict()
    raw["edges"][0]["target_port"] = "in_9999"
    assert codes(raw) == {"edge_port_missing"}


def test_edge_into_start_has_no_input_slot():
    raw = graph_dict()
    raw["nodes"].append({"id": "c", "type": "condition", "source": "text", "contains_any": ["抢修"]})
    raw["edges"].append({
        "id": "e-c-start", "source": "c", "source_port": "out",
        "target": "start", "target_port": "in_1", "condition": None,
    })
    # start 没有输入槽位（无边成环）；同时 v7 要求每个节点从 start 可达，
    # 这里用浮空 condition 作边源，所以它自身另报 node_unreachable。
    assert codes(raw) == {"edge_port_missing", "node_unreachable"}


def test_edge_into_condition_is_legal_in_v7():
    raw = graph_dict()
    raw["nodes"].append({
        "id": "cond-x", "type": "condition", "source": "text", "contains_any": ["命中"],
    })
    raw["edges"].append({
        "id": "e-start-cond", "source": "start", "source_port": "out",
        "target": "cond-x", "target_port": "in_1", "condition": None,
    })
    issues = validate_graph_structure(tree_from_dict(tree_dict(root=raw)))
    assert not [i for i in issues if i.code in ("edge_port_missing",)]
    # v7 的入边新形状必须完全干净：condition 有槽位、且已从 start 可达。
    assert {issue.code for issue in issues} == set()


def test_slot_conflict():
    raw = graph_dict()
    raw["edges"].append({
        "id": "e-start-q-2", "source": "start", "source_port": "out",
        "target": "q", "target_port": "in_1", "condition": None,
    })
    assert codes(raw) == {"slot_conflict"}
    issue = edge_issue(raw, "slot_conflict")
    assert issue.node_id == "q" and issue.port == "in_1"


# ─────────────────────────── cycles ─────────────────────────────────


def test_cycle_between_question_and_gate():
    raw = with_targets(graph_dict(), "t2")
    raw["nodes"].append({"id": "gate", "type": "logic", "operator": "and"})
    raw["edges"] = [
        {"id": "e-start-q", "source": "start", "source_port": "out", "target": "q", "target_port": "in_1", "condition": None},
        {"id": "e-start-t2", "source": "start", "source_port": "out", "target": "t2", "target_port": "in_1", "condition": None},
        {"id": "e-q-safe", "source": "q", "source_port": "selected.easy", "target": "safe", "target_port": "in_1", "condition": None},
        {"id": "e-q-gate", "source": "q", "source_port": "prob.strong", "target": "gate", "target_port": "in_1", "condition": {"op": "gt", "value": 0.5}},
        {"id": "e-start-gate", "source": "start", "source_port": "out", "target": "gate", "target_port": "in_2", "condition": None},
        {"id": "e-gate-q", "source": "gate", "source_port": "out", "target": "q", "target_port": "in_2", "condition": None},
    ]
    assert codes(raw) == {"edge_cycle"}
    issue = edge_issue(raw, "edge_cycle")
    assert issue.node_id in {"q", "gate"}  # 回边成环处


def test_self_loop_is_a_cycle():
    raw = graph_dict()
    raw["edges"].append({
        "id": "e-q-q", "source": "q", "source_port": "selected.easy",
        "target": "q", "target_port": "in_2", "condition": None,
    })
    assert codes(raw) == {"edge_cycle"}
    issue = edge_issue(raw, "edge_cycle")
    assert issue.node_id == "q" and issue.edge_id == "e-q-q"


# ─────────────────────── edge conditions ────────────────────────────


def test_numeric_condition_missing():
    raw = numeric_edge_raw(None)
    assert codes(raw) == {"numeric_edge_condition_missing"}
    issue = edge_issue(raw, "numeric_edge_condition_missing")
    assert issue.edge_id == "e-q-safe" and issue.port == "in_1" and issue.node_id == "safe"


def test_numeric_condition_invalid_operator():
    raw = numeric_edge_raw({"op": "is", "value": True})  # 数值端口不能用布尔算子
    assert codes(raw) == {"numeric_edge_condition_invalid"}
    issue = edge_issue(raw, "numeric_edge_condition_invalid")
    assert issue.edge_id == "e-q-safe" and issue.port == "in_1"


def test_numeric_condition_threshold_magnitude():
    raw = numeric_edge_raw({"op": "gt", "value": 10 ** 10})  # |threshold| > 1e9
    assert codes(raw) == {"numeric_edge_condition_invalid"}
    raw = numeric_edge_raw({"op": "gt", "value": 10 ** 9})
    assert codes(raw) == set()  # 恰在 1e9 边界内合法


def test_numeric_condition_non_finite_threshold_defensive():
    raw = numeric_edge_raw({"op": "gt", "value": 0.5})
    tree = tree_from_dict(tree_dict(root=raw))
    condition = tree.root.edges[1].condition
    object.__setattr__(condition, "value", float("nan"))  # 绕过冻结：解析层已拦截，这里只测校验器防御分支
    assert {issue.code for issue in validate_graph_structure(tree)} == {"numeric_edge_condition_invalid"}


def test_boolean_condition_must_be_null_or_is():
    raw = graph_dict()
    raw["edges"][0]["condition"] = {"op": "gt", "value": 0.5}  # 布尔端口 start.out 配数值算子
    assert codes(raw) == {"boolean_edge_condition_invalid"}
    issue = edge_issue(raw, "boolean_edge_condition_invalid")
    assert issue.edge_id == "e-start-q" and issue.port == "in_1"
    raw = graph_dict()
    raw["edges"][0]["condition"] = {"op": "is", "value": False}
    assert codes(raw) == set()  # 合法 is 条件
    assert codes(graph_dict()) == set()  # null 条件（= true）合法


def agent_edge_raw(port="yes", condition=None):
    """start → q-agent；agent 的 yes/no 布尔端口 → safe.in_2，用于 Agent 取反用例。"""
    raw = graph_dict()
    raw["nodes"].append({
        "id": "q-agent", "type": "question", "question_type": "agent",
    })
    raw["edges"].append({
        "id": "e-start-agent", "source": "start", "source_port": "out",
        "target": "q-agent", "target_port": "in_1", "condition": None,
    })
    raw["edges"].append({
        "id": f"e-agent-{port}", "source": "q-agent", "source_port": port,
        "target": "safe", "target_port": "in_2", "condition": condition,
    })
    return raw


def test_negated_agent_edge_is_rejected():
    """Agent yes/no 输出边的 is false 取反 → agent_edge_condition_negated（R1 server guard）。"""
    for port in ("yes", "no"):
        raw = agent_edge_raw(port, {"op": "is", "value": False})
        assert codes(raw) == {"agent_edge_condition_negated"}
        issue = edge_issue(raw, "agent_edge_condition_negated")
        assert issue.edge_id == f"e-agent-{port}"
        assert issue.params["source"] == "q-agent"
        assert issue.params["source_port"] == port
        assert message(issue)["zh"] and message(issue)["en"]


def test_agent_edge_without_negation_stays_valid():
    assert codes(agent_edge_raw("yes", None)) == set()
    assert codes(agent_edge_raw("no", {"op": "is", "value": True})) == set()


def test_non_agent_boolean_negation_stays_valid():
    """非 Agent 布尔源（condition 节点）的 is false 取反语义保持不变。"""
    raw = graph_dict()
    with_condition(raw, {"id": "cond", "type": "condition", "source": "text", "contains_any": ["抢修"]})
    raw["edges"].append({
        "id": "e-cond-safe", "source": "cond", "source_port": "out",
        "target": "safe", "target_port": "in_2", "condition": {"op": "is", "value": False},
    })
    assert codes(raw) == set()


def test_condition_issue_codes_are_machine_driven():
    """Issue 码由 conditions 的机器码决定：改文案不改码，三个码都可达。"""
    from router.routing.graph.conditions import ConditionProblem
    from router.routing.graph.model import Edge
    from router.routing.graph.validate import _CONDITION_ISSUE_CODES, _condition_issue

    edge = Edge("e-q-safe", "q", "prob.strong", "safe", "in_1", None)
    mapping = {
        "numeric_condition_missing": "numeric_edge_condition_missing",
        "numeric_operator_invalid": "numeric_edge_condition_invalid",
        "numeric_threshold_not_finite": "numeric_edge_condition_invalid",
        "numeric_threshold_out_of_range": "numeric_edge_condition_invalid",
        "boolean_operator_invalid": "boolean_edge_condition_invalid",
        "boolean_value_invalid": "boolean_edge_condition_invalid",
        "agent_boolean_negated": "agent_edge_condition_negated",
    }
    for code, issue_code in mapping.items():
        # 同一个机器码配任意改写过的文案 → 同一个 Issue 码。
        assert _condition_issue(edge, ConditionProblem(code, "文案已改写")).code == issue_code
    assert set(_CONDITION_ISSUE_CODES) == set(mapping) | {"source_port_missing"}
    assert set(_CONDITION_ISSUE_CODES.values()) == {
        "numeric_edge_condition_missing",
        "numeric_edge_condition_invalid",
        "boolean_edge_condition_invalid",
        "agent_edge_condition_negated",
    }
    # 三个 Issue 码都能由真实非法图产生。
    assert codes(numeric_edge_raw(None)) == {"numeric_edge_condition_missing"}
    assert codes(numeric_edge_raw({"op": "is", "value": True})) == {"numeric_edge_condition_invalid"}
    raw = graph_dict()
    raw["edges"][0]["condition"] = {"op": "gt", "value": 0.5}
    assert codes(raw) == {"boolean_edge_condition_invalid"}


# ─────────────────────────── logic gates ────────────────────────────


def test_gate_slot_counts():
    for operator, edges in (("and", 0), ("and", 1), ("or", 0), ("or", 1)):
        raw = graph_dict()
        raw["nodes"].append({"id": "gate", "type": "logic", "operator": operator})
        for index in range(edges):
            raw["edges"].append({
                "id": f"e-start-gate-{index}", "source": "start", "source_port": "out",
                "target": "gate", "target_port": f"in_{index + 1}", "condition": None,
            })
        expected = {"logic_slot_count"}
        if edges == 0:
            # 零入边的 gate 同时不可达：v7 由 node_unreachable 兜住，不另立门规则。
            expected.add("node_unreachable")
        assert codes(raw) == expected, (operator, edges)
        issue = next(issue for issue in structure(raw) if issue.code == "logic_slot_count")
        assert issue.node_id == "gate"
    raw = graph_dict()
    raw["nodes"].append({"id": "gate", "type": "logic", "operator": "and"})
    for index in range(2):  # AND 两个入边 → 合法
        raw["edges"].append({
            "id": f"e-start-gate-{index}", "source": "start", "source_port": "out",
            "target": "gate", "target_port": f"in_{index + 1}", "condition": None,
        })
    assert codes(raw) == set()


@pytest.mark.parametrize("operator", ["xor", "not"])
def test_logic_operator_invalid_defensive(operator):
    from router.routing.graph.model import LogicNode

    root = graph_from_dict(graph_dict())
    gate = LogicNode("gate", operator)  # 绕过解析层直接构造：校验器需兜住非法算子
    object.__setattr__(root, "nodes", root.nodes + (gate,))
    issues = validate_graph_structure(root)
    # 直接挂上的 gate 没有边：非法算子之外，v7 还报它不可达。
    assert {issue.code for issue in issues} == {"logic_operator_invalid", "node_unreachable"}
    assert next(issue for issue in issues if issue.code == "logic_operator_invalid").node_id == "gate"


# ───────────────────────── question nodes ───────────────────────────


def test_question_instructions_required():
    raw = graph_dict()
    raw["nodes"][1]["instructions"] = "  "
    assert codes(raw) == {"question_incomplete"}
    assert next(issue for issue in structure(raw) if issue.code == "question_incomplete").node_id == "q"


def test_choice_option_rules():
    raw = graph_dict()
    raw["nodes"][1]["options"] = raw["nodes"][1]["options"][:1]  # < 2 个选项
    assert codes(raw) == {"question_incomplete"}
    raw = graph_dict()
    raw["nodes"][1]["options"][0]["key"] = ""
    raw["edges"][1]["source_port"] = "selected.strong"  # 保持连线不悬空，聚焦选项规则
    assert codes(raw) == {"question_incomplete"}
    raw = graph_dict()
    raw["nodes"][1]["options"][1]["key"] = "easy"
    assert codes(raw) == {"question_incomplete"}  # key 重复
    raw = graph_dict()
    raw["nodes"][1]["options"][0]["label"] = " "
    assert codes(raw) == {"question_incomplete"}
    raw = graph_dict()
    raw["nodes"][1]["options"][1]["label"] = "轻量"
    assert codes(raw) == {"question_incomplete"}  # label 重复
    raw = graph_dict()
    raw["nodes"][1]["options"][0]["capability"] = ""
    assert codes(raw) == {"question_incomplete"}
    for issue in structure(raw):
        assert message(issue)["zh"] and message(issue)["en"]


def test_choice_options_upper_bound_255():
    raw = graph_dict()
    raw["nodes"][1]["options"] = [
        {"key": f"opt{index}", "label": f"选项{index}", "capability": "能力"}
        for index in range(255)
    ]
    raw["edges"][1]["source_port"] = "selected.opt0"  # 保持连线不悬空
    assert codes(raw) == set()  # 255 恰在上限内
    raw["nodes"][1]["options"].append({"key": "extra", "label": "超出", "capability": "能力"})
    raw["nodes"][1]["options"].append({"key": "extra2", "label": "超出2", "capability": "能力"})
    assert codes(raw) == {"limit_exceeded"}
    issue = next(issue for issue in structure(raw) if issue.code == "limit_exceeded")
    assert issue.node_id == "q"


def test_score_criteria_required_and_invalid():
    assert codes(score_raw(None)) == {"score_criteria_required"}
    issue = next(issue for issue in structure(score_raw(None)) if issue.code == "score_criteria_required")
    assert issue.node_id == "sc"
    assert codes(score_raw([1, 10])) == set()
    assert codes(score_raw([1, 5, 10])) == set()
    assert codes(score_raw([1])) == {"score_criteria_invalid"}  # 少于 2 档
    assert codes(score_raw([1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11])) == {"score_criteria_invalid"}  # 多于 10 档
    issue = next(issue for issue in structure(score_raw([1])) if issue.code == "score_criteria_invalid")
    assert issue.node_id == "sc"


# ─────────────────────── reachability / chain ────────────────────────


def test_all_node_types_must_be_reachable_from_start():
    # 摘掉全部边：q、gate、safe 全部不可达（start / error_fallback 除外）
    raw = graph_dict()
    raw["nodes"].append({"id": "gate", "type": "logic", "operator": "and"})
    raw["nodes"].append({
        "id": "fallback", "type": "target", "priority": 2,
        "models": [{"model": "fast", "reasoning": None}],
    })
    raw["edges"] = []
    raw["error_fallback"] = "fallback"
    issues = validate_graph_structure(raw)
    kinds = {i.node_id: i.params["kind"] for i in issues if i.code == "node_unreachable"}
    assert kinds == {"q": "question", "gate": "logic", "safe": "target"}
    assert not [i for i in issues if i.code == "question_unreachable"]


def test_floating_condition_is_unreachable():
    issues = validate_graph_structure(document_with_condition_no_edges())
    assert [(i.code, i.params["kind"]) for i in issues
            if i.code == "node_unreachable"] == [("node_unreachable", "condition")]


def test_node_unreachable_copy_is_frozen_in_both_languages():
    """v7 文案冻结：不可达提示（含 kind 插值）必须逐字稳定，避免静默漂移。"""
    raw = graph_dict()
    raw["nodes"].append({
        "id": "cond", "type": "condition", "source": "text", "contains_any": ["抢修"],
    })
    raw["nodes"].append({"id": "gate", "type": "logic", "operator": "and"})
    issues = {i.node_id: i for i in structure(raw) if i.code == "node_unreachable"}
    assert set(issues) == {"cond", "gate"}
    assert message(issues["cond"]) == {
        "zh": "condition 节点不可达：cond（v7 要求所有节点从 start 可达，兜底目标除外）",
        "en": "condition node is unreachable from start: cond "
              "(v7 requires every node reachable from start, except the fallback target)",
    }
    assert message(issues["gate"]) == {
        "zh": "logic 节点不可达：gate（v7 要求所有节点从 start 可达，兜底目标除外）",
        "en": "logic node is unreachable from start: gate "
              "(v7 requires every node reachable from start, except the fallback target)",
    }


def test_error_fallback_target_is_exempt():
    # 零入边 + root.error_fallback 指向它 → 无任何 unreachable
    issues = validate_graph_structure(document_with_fallback_only_target())
    assert not [i for i in issues if i.code == "node_unreachable"]


def test_condition_chain_depth_counts_questions_only():
    """v7：start=0、condition/logic=max(前驱)、question=max(前驱)+1；condition 不耗波次。"""
    from router.routing.graph.validate import _question_chain_depth

    def depth_of(raw):
        root = graph_from_dict(raw)
        by_id = {node.id: node for node in root.nodes}
        adjacency = {node_id: [] for node_id in by_id}
        preds = {node_id: [] for node_id in by_id}
        for edge in root.edges:
            adjacency[edge.source].append(edge.target)
            preds[edge.target].append(edge.source)
        return _question_chain_depth(by_id, adjacency, preds)

    single = graph_dict()
    single["nodes"].insert(1, {
        "id": "cond", "type": "condition", "source": "text", "contains_any": ["抢修"],
    })
    single["edges"] = [
        {"id": "e-start-cond", "source": "start", "source_port": "out",
         "target": "cond", "target_port": "in_1", "condition": None},
        {"id": "e-cond-q", "source": "cond", "source_port": "out",
         "target": "q", "target_port": "in_1", "condition": None},
        {"id": "e-q-safe", "source": "q", "source_port": "selected.easy",
         "target": "safe", "target_port": "in_1", "condition": None},
    ]
    assert depth_of(single) == 1  # start→condition→question：链深 1
    # question→condition→question 必须计入两波：3 个问题 → 3，而不是旧规则的 1。
    assert depth_of(condition_chain_raw(3)) == 3


def test_node_unreachable_from_start():
    raw = graph_dict()
    raw["edges"] = [raw["edges"][1]]  # 摘掉 start→q，也没有任何 condition 指向 q
    raw["nodes"].append({"id": "cond", "type": "condition", "source": "text", "contains_any": ["抢修"]})
    raw["nodes"].append({"id": "gate", "type": "logic", "operator": "or"})
    raw["nodes"].append({
        "id": "t2", "type": "target", "priority": 2,
        "models": [{"model": "fast", "reasoning": None}],
    })
    kinds = {i.node_id: i.params["kind"] for i in structure(raw) if i.code == "node_unreachable"}
    # 全四种节点类型都报 kind；safe 是 error_fallback 引用的 target，豁免。
    assert kinds == {
        "q": "question", "cond": "condition", "gate": "logic", "t2": "target",
    }
    assert not [i for i in structure(raw) if i.code == "question_unreachable"]


def test_question_chain_depth_limit():
    assert codes(question_chain_raw(8)) == set()  # 恰 8 波合法
    assert codes(question_chain_raw(9)) == {"limit_exceeded"}  # 9 波超限
    issue = next(issue for issue in structure(question_chain_raw(9)) if issue.code == "limit_exceeded")
    assert message(issue)["zh"] and message(issue)["en"]


# ─────────────────────────── targets ────────────────────────────────


def test_duplicate_and_nonpositive_priority():
    raw = with_targets(graph_dict(), "t2")
    raw["nodes"][-1]["priority"] = 1
    assert codes(raw) == {"target_priority_invalid"}
    issue = next(issue for issue in structure(raw) if issue.code == "target_priority_invalid")
    assert issue.node_id == "t2"
    raw = with_targets(graph_dict(), "t0")
    raw["nodes"][-1]["priority"] = 0  # 必须是正整数
    assert codes(raw) == {"target_priority_invalid"}
    assert next(issue for issue in structure(raw) if issue.code == "target_priority_invalid").node_id == "t0"


def test_non_integer_priority_uses_specific_issue_code():
    """§5.2：非整数 priority（如 1.5）应报 target_priority_invalid，而不是笼统的 graph_parse_error。"""
    raw = with_targets(graph_dict(), "t2")
    raw["nodes"][-1]["priority"] = 1.5
    assert codes(raw) == {"target_priority_invalid"}
    issue = next(issue for issue in structure(raw) if issue.code == "target_priority_invalid")
    assert issue.node_id == "t2"
    raw = with_targets(graph_dict(), "t2")
    raw["nodes"][-1]["priority"] = "2"  # 非数字仍属解析错误（解析层保持严格类型）
    issues = validate_graph_structure(tree_dict(root=raw))
    assert {issue.code for issue in issues} == {"graph_parse_error"}


def test_fallback_missing_or_not_target():
    raw = graph_dict()
    raw["error_fallback"] = None
    assert codes(raw) == {"fallback_missing"}
    issue = next(issue for issue in structure(raw) if issue.code == "fallback_missing")
    assert issue.port == "error_fallback"
    raw = graph_dict()
    raw["error_fallback"] = "q"  # 指向 question，不是 target
    assert codes(raw) == {"fallback_missing"}
    assert next(issue for issue in structure(raw) if issue.code == "fallback_missing").node_id == "q"
    raw = graph_dict()
    raw["error_fallback"] = "ghost"  # 指向不存在的节点
    assert codes(raw) == {"fallback_missing"}
    assert next(issue for issue in structure(raw) if issue.code == "fallback_missing").node_id == "ghost"


def test_condition_node_config():
    raw = graph_dict()
    with_condition(raw, {"id": "c", "type": "condition", "source": "text"})  # contains_any 空
    assert codes(raw) == {"condition_config_invalid"}
    assert next(issue for issue in structure(raw) if issue.code == "condition_config_invalid").node_id == "c"
    raw = graph_dict()
    with_condition(raw, {"id": "c", "type": "condition", "source": "periods", "periods": []})
    assert codes(raw) == {"condition_config_invalid"}
    raw = graph_dict()
    with_condition(raw, {"id": "c", "type": "condition", "source": "text", "contains_any": ["抢修"]})
    assert codes(raw) == set()  # 非空 contains_any 合法


def test_blank_condition_keywords_and_periods_are_rejected():
    """§2.3：contains_any 必须是非空字符串数组；空白项是永不匹配的死条件（终审 Important）。"""
    for contains_any in ([""], [" "], ["抢修", ""], ["\t"]):
        raw = graph_dict()
        with_condition(raw, {
            "id": "c", "type": "condition", "source": "text",
            "contains_any": contains_any,
        })
        assert codes(raw) == {"condition_config_invalid"}, contains_any
        issue = next(issue for issue in structure(raw) if issue.code == "condition_config_invalid")
        assert issue.node_id == "c"
        assert message(issue)["zh"] and message(issue)["en"]
    for periods in ([""], [" "], ["peak", " "]):
        raw = graph_dict()
        with_condition(raw, {
            "id": "c", "type": "condition", "source": "periods",
            "periods": periods,
        })
        assert codes(raw) == {"condition_config_invalid"}, periods
        assert next(issue for issue in structure(raw) if issue.code == "condition_config_invalid").node_id == "c"


# ─────────────────────────── limits ─────────────────────────────────


def test_node_limit_exceeded():
    raw = {"id": "root", "type": "graph", "nodes": [
        {"id": "start", "type": "start"},
    ], "edges": [], "error_fallback": "t0"}
    for index in range(200):  # 共 201 个节点 > 200
        node_id = f"t{index}"
        raw["nodes"].append({
            "id": node_id, "type": "target", "priority": index + 1, "models": [{"model": "fast", "reasoning": None}],
        })
        # 每个 target 从 start 连入：v7 下浮空 target 会报 node_unreachable，干扰限额断言。
        raw["edges"].append({
            "id": f"e-start-{node_id}", "source": "start", "source_port": "out",
            "target": node_id, "target_port": "in_1", "condition": None,
        })
    assert codes(raw) == {"limit_exceeded"}
    raw["nodes"].pop()  # 恰 200 个节点合法
    raw["edges"].pop()
    assert codes(raw) == set()


def test_question_limit_exceeded():
    raw = {"id": "root", "type": "graph", "nodes": [
        {"id": "start", "type": "start"},
    ], "edges": [], "error_fallback": "sink"}
    raw["nodes"].append({
        "id": "sink", "type": "target", "priority": 1,
        "models": [{"model": "fast", "reasoning": None}],
    })
    for index in range(33):  # 33 个问题 > 32
        raw["nodes"].append({
            "id": f"q{index}", "type": "question", "question_type": "noul",
            "instructions": "是否复杂",
        })
        raw["edges"].append({
            "id": f"e-start-q{index}", "source": "start", "source_port": "out",
            "target": f"q{index}", "target_port": "in_1", "condition": None,
        })
    assert codes(raw) == {"limit_exceeded"}
    raw["nodes"].pop()
    raw["edges"].pop()
    assert codes(raw) == set()  # 32 个问题合法


def test_huge_chain_returns_limit_exceeded_without_recursion():
    """终审 Critical 回归：1200 节点链必须返回 limit_exceeded，而不是 RecursionError → 500。"""
    issues = validate_graph_structure(huge_chain_graph())  # raw dict：走完整解析 + 校验入口
    assert {issue.code for issue in issues} == {"limit_exceeded"}
    assert all(message(issue)["zh"] and message(issue)["en"] and issue.level == "hard" for issue in issues)


def test_cycle_dfs_is_iterative_beyond_python_recursion_limit():
    """显式栈 DFS：深度远超 Python 递归上限的链也必须正常返回，不依赖调用方兜底。"""
    from router.routing.graph.validate import _cycle_back_edges

    count = 5000  # > sys.getrecursionlimit() (1000)
    adjacency = {
        f"n{index}": [(f"n{index + 1}", f"e{index}", "in_1")]
        for index in range(count - 1)
    }
    adjacency[f"n{count - 1}"] = []
    assert _cycle_back_edges(adjacency) == []

    adjacency[f"n{count - 1}"] = [("n0", "e-cycle", "in_1")]
    assert _cycle_back_edges(adjacency) == [("n0", "e-cycle", "in_1")]


# ─────────────────────── determinism / parse ────────────────────────


def test_issue_list_is_order_independent():
    def build(reverse):
        raw = graph_dict()
        raw["nodes"].append({
            "id": "q", "type": "question", "question_type": "choice", "instructions": "选择", "options": [
                {"key": "easy", "label": "轻量", "capability": "简单请求"},
                {"key": "strong", "label": "增强", "capability": "复杂请求"},
            ],
        })
        raw["edges"].append({
            "id": "e-start-q-2", "source": "start", "source_port": "out",
            "target": "q", "target_port": "in_1", "condition": None,
        })
        raw["edges"][1] = {
            "id": "e-q-safe", "source": "q", "source_port": "prob.easy",
            "target": "safe", "target_port": "in_1", "condition": None,
        }
        if reverse:
            raw["nodes"].reverse()
            raw["edges"].reverse()
        return validate_graph_structure(tree_from_dict(tree_dict(root=raw)))

    forward = build(False)
    backward = build(True)
    assert forward == backward
    assert {issue.code for issue in forward} == {
        "duplicate_node_id", "slot_conflict", "numeric_edge_condition_missing",
    }


def test_graph_parse_error_for_raw_dict():
    issues = validate_graph_structure({"type": "tree"})
    assert {issue.code for issue in issues} == {"graph_parse_error"}
    assert message(issues[0])["zh"] and message(issues[0])["en"]
    issues = validate_graph_structure({"id": "root", "type": "graph", "nodes": [{"id": "s", "type": "start"}], "edges": []})
    assert {issue.code for issue in issues} == {"fallback_missing"}  # 两个兜底都未配置


def test_power_fixture_roundtrip_exact():
    """graph_power fixture 已按序列化默认省略规范化：parse→serialize 必须 exact roundtrip。"""
    raw = json.loads((Path(__file__).with_name("fixtures") / "graph_power.json").read_text(encoding="utf-8"))
    assert graph_to_dict(graph_from_dict(raw)) == raw


# ────────────────────────── enable codes ────────────────────────────


def test_enable_equals_structure_when_clean():
    tree = tree_from_dict(tree_dict())
    assert validate_graph_for_enable(tree, enable_context()) == validate_graph_structure(tree)


@pytest.mark.parametrize("upstream", ["auto", " AUTO ", "Auto", "  ", "\t"])
def test_upstream_model_invalid_is_enable_level(upstream):
    """A blank or ``auto`` upstream can never be enabled.

    The parse layer keeps accepting old documents (so they stay readable and
    repairable), therefore this test builds the tree by replacing the parsed
    runtime entry: the enable gate is the single publication boundary.
    """
    tree = tree_from_dict(tree_dict())
    models = tuple({**entry, "upstream": upstream}
                   for entry in tree.runtime.backends.models)
    tree = replace(tree, runtime=replace(
        tree.runtime, backends=replace(tree.runtime.backends, models=models)))

    issues = validate_graph_for_enable(tree, enable_context())
    invalid = [item for item in issues if item.code == "upstream_model_invalid"]
    assert invalid, issues
    assert invalid[0].level == "hard"
    assert invalid[0].params == {"model": "fast", "upstream": upstream}


def test_concrete_upstream_model_is_accepted():
    tree = tree_from_dict(tree_dict())
    assert "upstream_model_invalid" not in {
        item.code for item in validate_graph_for_enable(tree, enable_context())}


def test_unknown_model_and_reasoning_unsupported():
    raw = graph_dict()
    raw["nodes"][2]["models"] = [{"model": "slow", "reasoning": None}]
    assert codes(raw) == set()
    assert {i.code for i in validate_graph_for_enable(tree_from_dict(tree_dict(root=raw)), enable_context())} == {"unknown_model"}
    raw = graph_dict()
    raw["nodes"][2]["models"][0]["reasoning"] = "high"  # ctx 声明 fast 只支持 None
    assert codes(raw) == set()
    assert {i.code for i in validate_graph_for_enable(tree_from_dict(tree_dict(root=raw)), enable_context())} == {"reasoning_unsupported"}


def test_unknown_period_is_enable_level():
    raw = graph_dict()
    with_condition(raw, {"id": "c", "type": "condition", "source": "periods", "periods": ["holiday"]})
    assert codes(raw) == set()  # 结构级只要求 periods 非空
    issues = validate_graph_for_enable(tree_from_dict(tree_dict(root=raw)), enable_context())
    assert {i.code for i in issues} == {"unknown_period"}
    assert next(i for i in issues if i.code == "unknown_period").node_id == "c"


def test_decision_service_unavailable_requires_questions():
    tree = tree_from_dict(tree_dict())
    context = EnableContext(
        known_models={"fast"},
        model_reasoning={"fast": None},
        known_periods={"peak", "normal", "offpeak"},
        jev_available=False,
    )
    assert "decision_service_unavailable" in {i.code for i in validate_graph_for_enable(tree, context)}
    raw = graph_dict()
    raw["nodes"] = [raw["nodes"][0], raw["nodes"][2]]  # start + target，无问题节点
    raw["edges"] = [{
        "id": "e-start-safe", "source": "start", "source_port": "out",
        "target": "safe", "target_port": "in_1", "condition": None,
    }]
    tree = tree_from_dict(tree_dict(root=raw))
    assert validate_graph_for_enable(tree, context) == []


def test_enable_includes_structure_issues():
    raw = graph_dict()
    raw["nodes"][1]["instructions"] = ""
    tree = tree_from_dict(tree_dict(root=raw))
    enable_codes = {i.code for i in validate_graph_for_enable(tree, enable_context())}
    assert "question_incomplete" in enable_codes
    assert {i.code for i in validate_graph_structure(tree)} <= enable_codes


def test_enable_rejects_wrong_context_type():
    with pytest.raises(TypeError):
        validate_graph_for_enable(tree_from_dict(tree_dict()), None)
