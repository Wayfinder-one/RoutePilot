"""Graph v7 数据模型：五类节点、边、条件与两个序列化视图（storage/behavior）。"""
from __future__ import annotations

import hashlib
import json
import math
from dataclasses import dataclass

from router.routing.codec import (
    finite_number,
    optional_text_field,
    optional_title,
    reject_unknown_fields,
    slot_sort_key,
    text_field,
)


@dataclass(frozen=True)
class Position:
    x: float
    y: float

    def __post_init__(self):
        for name in ("x", "y"):
            value = finite_number(getattr(self, name), f"position.{name}")
            object.__setattr__(self, name, value)


@dataclass(frozen=True)
class ModelTarget:
    model: str
    reasoning: str | None = None


@dataclass(frozen=True)
class QuestionOption:
    key: str
    label: str
    capability: str


@dataclass(frozen=True)
class StartNode:
    id: str
    title: str | None = None
    position: Position | None = None


@dataclass(frozen=True)
class QuestionNode:
    id: str
    question_type: str
    instructions: str
    options: tuple[QuestionOption, ...] = ()
    criteria: tuple[float, ...] | None = None
    title: str | None = None
    position: Position | None = None


@dataclass(frozen=True)
class LogicNode:
    id: str
    operator: str
    title: str | None = None
    position: Position | None = None


@dataclass(frozen=True)
class ConditionNode:
    id: str
    source: str
    contains_any: tuple[str, ...] = ()
    periods: tuple[str, ...] = ()
    title: str | None = None
    position: Position | None = None


@dataclass(frozen=True)
class TargetNode:
    id: str
    models: tuple[ModelTarget, ...]
    priority: int
    title: str | None = None
    position: Position | None = None


GraphNode = StartNode | QuestionNode | LogicNode | ConditionNode | TargetNode


@dataclass(frozen=True)
class Condition:
    op: str
    value: float | bool

    def __post_init__(self):
        numeric = {"gt", "gte", "lt", "lte", "eq", "neq"}
        if self.op not in numeric | {"is"}:
            raise ValueError(f"condition.op must be one of gt/gte/lt/lte/eq/neq/is, got {self.op!r}")
        if self.op == "is":
            if not isinstance(self.value, bool):
                raise ValueError(f"condition.value must be a boolean for op is, got {self.value!r}")
            return
        try:
            value = finite_number(self.value, "condition.value")
        except ValueError:
            raise ValueError(
                f"condition.value must be a finite number for op {self.op}, got {self.value!r}"
            ) from None
        object.__setattr__(self, "value", value)


@dataclass(frozen=True)
class Edge:
    id: str
    source: str
    source_port: str
    target: str
    target_port: str
    condition: Condition | None = None


@dataclass(frozen=True)
class GraphRoot:
    id: str
    nodes: tuple[GraphNode, ...] = ()
    edges: tuple[Edge, ...] = ()
    error_fallback: str | None = None


#: question_type 含实验 `agent`（Agent 请求判断，决策图规范 §3.2.1）：判定指令服务端
#: 固定、文档不携带 instructions/options/criteria，输出互补布尔端口；wire 协议适配为 noul。
_QUESTION_TYPES = ("choice", "noul", "score", "agent")
_LOGIC_OPERATORS = ("and", "or")
_CONDITION_SOURCES = ("text", "periods")


def _position(canvas: dict, node_id: str, kind: str) -> Position | None:
    raw_position = canvas.get(node_id)
    if raw_position is None:
        return None
    if not isinstance(raw_position, dict):
        raise ValueError(f"canvas.{node_id} must be an object with x/y")
    reject_unknown_fields(f"canvas.{node_id}", raw_position, {"x", "y"})
    return Position(
        finite_number(raw_position.get("x"), f"canvas.{node_id}.x"),
        finite_number(raw_position.get("y"), f"canvas.{node_id}.y"),
    )


def _node_id(raw: dict) -> str:
    return text_field(raw.get("id"), "node id")


def _condition_from_dict(raw) -> Condition | None:
    if raw is None:
        return None
    if not isinstance(raw, dict):
        raise ValueError("edge condition must be an object")
    reject_unknown_fields("edge condition", raw, {"op", "value"})
    op = raw.get("op")
    if op == "is":
        value = raw.get("value")
        if not isinstance(value, bool):
            raise ValueError("condition.value must be a boolean for op is")
        return Condition(op, value)
    return Condition(text_field(op, "condition.op"), finite_number(raw.get("value"), "condition.value"))


def _model_target_from_dict(raw) -> ModelTarget:
    if not isinstance(raw, dict):
        raise ValueError("target model must be an object")
    reject_unknown_fields("target model", raw, {"model", "reasoning"})
    reasoning = raw.get("reasoning")
    if reasoning is not None and not isinstance(reasoning, str):
        raise ValueError("target model reasoning must be a string")
    return ModelTarget(text_field(raw.get("model"), "target model name"), reasoning)


def _option_from_dict(raw) -> QuestionOption:
    if not isinstance(raw, dict):
        raise ValueError("question option must be an object")
    reject_unknown_fields("question option", raw, {"key", "label", "capability"})
    for field in ("key", "label", "capability"):
        if not isinstance(raw.get(field), str):
            raise ValueError(f"question option {field} must be a string")
    return QuestionOption(raw["key"], raw["label"], raw["capability"])


def _criteria_from_dict(raw) -> tuple[float, ...]:
    if not isinstance(raw, list):
        raise ValueError("score criteria must be a list of finite numbers")
    return tuple(finite_number(level, "score criteria level") for level in raw)


def _string_list(raw, field: str) -> tuple[str, ...]:
    if not isinstance(raw, list):
        raise ValueError(f"{field} must be a list of strings")
    return tuple(optional_text_field(item, f"{field} item") for item in raw)


def _node_from_dict(raw, canvas: dict) -> GraphNode:
    if not isinstance(raw, dict):
        raise ValueError("node must be an object")
    node_type = raw.get("type")
    if node_type == "start":
        reject_unknown_fields("start node", raw, {"id", "type", "title"})
        node_id = _node_id(raw)
        return StartNode(node_id, optional_title(raw, "start"), _position(canvas, node_id, "start"))
    if node_type == "question":
        reject_unknown_fields(
            "question node",
            raw,
            {"id", "type", "question_type", "instructions", "title", "options",
             "criteria"},
        )
        node_id = _node_id(raw)
        question_type = raw.get("question_type")
        if question_type not in _QUESTION_TYPES:
            raise ValueError(f"question.question_type must be one of {'/'.join(_QUESTION_TYPES)}, got {question_type!r}")
        options = raw.get("options", [])
        if not isinstance(options, list):
            raise ValueError("question.options must be a list")
        criteria = raw.get("criteria")
        # 每类问题只接受自己的配置字段（spec §2.3）：惰性字段若进入 behavior canonical，
        # 语义无变化的编辑也会 bump revision、让粘性失效（违反 §2.8）。
        # agent 是例外：跨类型字段不在解析层拒绝，而是放进节点交给语义校验
        # 报 question_incomplete（agent_instructions_forbidden / agent_fields_forbidden）。
        if question_type not in ("choice", "agent") and options:
            raise ValueError(f"{question_type} question must not declare options")
        if question_type not in ("score", "agent") and criteria is not None:
            raise ValueError(f"{question_type} question must not declare criteria")
        instructions = raw.get("instructions")
        if instructions is None and question_type == "agent":
            # Agent 指令由服务端固定：文档省略 instructions 时按空串构造。
            instructions = ""
        return QuestionNode(
            node_id,
            question_type,
            optional_text_field(instructions, "question.instructions"),
            tuple(_option_from_dict(option) for option in options),
            _criteria_from_dict(criteria) if criteria is not None else None,
            optional_title(raw, "question"),
            _position(canvas, node_id, "question"),
        )
    if node_type == "logic":
        reject_unknown_fields("logic node", raw, {"id", "type", "operator", "title"})
        node_id = _node_id(raw)
        operator = raw.get("operator")
        if operator not in _LOGIC_OPERATORS:
            raise ValueError(f"logic.operator must be one of {'/'.join(_LOGIC_OPERATORS)}, got {operator!r}")
        return LogicNode(node_id, operator, optional_title(raw, "logic"), _position(canvas, node_id, "logic"))
    if node_type == "condition":
        node_id = _node_id(raw)
        # source 成员检查先于未知字段拒绝：已下线的 request 节点（常同时携带
        # 已删除的 fact 键）必须报出 source 错误，而不是笼统的未知字段。
        source = raw.get("source")
        if source not in _CONDITION_SOURCES:
            raise ValueError(f"condition.source must be one of {'/'.join(_CONDITION_SOURCES)}, got {source!r}")
        reject_unknown_fields(
            "condition node",
            raw,
            {"id", "type", "source", "contains_any", "periods", "title"},
        )
        return ConditionNode(
            id=node_id,
            source=source,
            contains_any=_string_list(raw.get("contains_any", []), "condition.contains_any"),
            periods=_string_list(raw.get("periods", []), "condition.periods"),
            title=optional_title(raw, "condition"),
            position=_position(canvas, node_id, "condition"),
        )
    if node_type == "target":
        # strategy / capability 已下线：仍接受旧文档里的这两个键（读取时忽略），
        # 以免已保存的画布在新版本里变成非法文件；保存与导出不再写回。
        reject_unknown_fields(
            "target node",
            raw,
            {"id", "type", "models", "priority", "strategy", "capability", "title"},
        )
        node_id = _node_id(raw)
        models = raw.get("models", [])
        if not isinstance(models, list):
            raise ValueError("target.models must be a list")
        if len(models) > 1:
            raise ValueError("target.models must contain at most one model")
        priority = raw.get("priority")
        # 类型在这里保持「数字」层校验（bool/非数字/非有限 → 解析错误）；
        # 整数性留给 validate，好让 §5.2 的 target_priority_invalid 覆盖 1.5 这类值。
        if isinstance(priority, bool) or not isinstance(priority, (int, float)):
            raise ValueError("target.priority must be an integer")
        if isinstance(priority, float) and not math.isfinite(priority):
            raise ValueError("target.priority must be an integer")
        return TargetNode(
            id=node_id,
            models=tuple(_model_target_from_dict(model) for model in models),
            priority=priority,
            title=optional_title(raw, "target"),
            position=_position(canvas, node_id, "target"),
        )
    raise ValueError(f"unknown node type {node_type!r}")


def _edge_from_dict(raw) -> Edge:
    if not isinstance(raw, dict):
        raise ValueError("edge must be an object")
    reject_unknown_fields(
        "edge", raw, {"id", "source", "source_port", "target", "target_port", "condition"},
    )
    return Edge(
        text_field(raw.get("id"), "edge id"),
        text_field(raw.get("source"), "edge source"),
        text_field(raw.get("source_port"), "edge source_port"),
        text_field(raw.get("target"), "edge target"),
        text_field(raw.get("target_port"), "edge target_port"),
        _condition_from_dict(raw.get("condition")),
    )


def _fallback_ref(raw: dict) -> str | None:
    value = raw.get("error_fallback")
    if value is None:
        return None
    return text_field(value, "graph error_fallback")


def graph_from_dict(raw, canvas: dict | None = None) -> GraphRoot:
    if not isinstance(raw, dict):
        raise ValueError("graph must be an object")
    if canvas is None:
        canvas = {}
    if not isinstance(canvas, dict):
        raise ValueError("canvas must be an object")
    reject_unknown_fields(
        "graph", raw, {"id", "type", "nodes", "edges", "error_fallback"},
    )
    if raw.get("type") != "graph":
        raise ValueError(f"graph.type must be 'graph', got {raw.get('type')!r}")
    nodes = raw.get("nodes", [])
    edges = raw.get("edges", [])
    if not isinstance(nodes, list):
        raise ValueError("graph.nodes must be a list")
    if not isinstance(edges, list):
        raise ValueError("graph.edges must be a list")
    root = GraphRoot(
        text_field(raw.get("id"), "graph id"),
        tuple(_node_from_dict(node, canvas) for node in nodes),
        tuple(_edge_from_dict(edge) for edge in edges),
        _fallback_ref(raw),
    )
    unknown_canvas = sorted(set(canvas) - {node.id for node in root.nodes})
    if unknown_canvas:
        raise ValueError(f"canvas references unknown nodes: {', '.join(unknown_canvas)}")
    return root


def _node_to_dict(node: GraphNode) -> dict:
    if isinstance(node, StartNode):
        result: dict = {"id": node.id, "type": "start"}
    elif isinstance(node, QuestionNode):
        result = {"id": node.id, "type": "question", "question_type": node.question_type}
        # agent 不投影 instructions/options/criteria：存储 JSON 只保留契约字段。
        if node.question_type != "agent":
            result["instructions"] = node.instructions
        if node.question_type == "choice" and node.options:
            result["options"] = [{"key": option.key, "label": option.label, "capability": option.capability} for option in node.options]
        if node.question_type == "score" and node.criteria is not None:
            result["criteria"] = list(node.criteria)
    elif isinstance(node, LogicNode):
        result = {"id": node.id, "type": "logic", "operator": node.operator}
    elif isinstance(node, ConditionNode):
        result = {"id": node.id, "type": "condition", "source": node.source}
        if node.contains_any:
            result["contains_any"] = list(node.contains_any)
        if node.periods:
            result["periods"] = list(node.periods)
    elif isinstance(node, TargetNode):
        result = {
            "id": node.id,
            "type": "target",
            "models": [{"model": item.model, "reasoning": item.reasoning} for item in node.models],
            "priority": node.priority,
        }
    else:
        raise TypeError(f"unsupported node {node!r}")
    if node.title is not None:
        result["title"] = node.title
    return result


def _edge_to_dict(edge: Edge) -> dict:
    condition = edge.condition
    return {
        "id": edge.id,
        "source": edge.source,
        "source_port": edge.source_port,
        "target": edge.target,
        "target_port": edge.target_port,
        "condition": None if condition is None else {"op": condition.op, "value": condition.value},
    }


def graph_to_dict(root: GraphRoot) -> dict:
    return {
        "id": root.id,
        "type": "graph",
        "nodes": [_node_to_dict(node) for node in root.nodes],
        "edges": [_edge_to_dict(edge) for edge in root.edges],
        "error_fallback": root.error_fallback,
    }


def canvas_to_dict(root: GraphRoot) -> dict:
    return {
        node.id: {"x": node.position.x, "y": node.position.y}
        for node in root.nodes
        if node.position is not None
    }


def _node_behavior_dict(node: GraphNode) -> dict:
    if isinstance(node, StartNode):
        return {"id": node.id, "type": "start"}
    if isinstance(node, QuestionNode):
        result = {"id": node.id, "type": "question", "question_type": node.question_type}
        # 只把该类型的语义字段写进 behavior：解析层已禁止跨类型字段，
        # 这里再按类型投影一次，防止直接构造的节点制造惰性 revision 变化。
        # agent 同理不投影 instructions：服务端固定指令不参与行为哈希。
        if node.question_type != "agent":
            result["instructions"] = node.instructions
        if node.question_type == "choice" and node.options:
            result["options"] = [{"key": option.key, "label": option.label, "capability": option.capability} for option in node.options]
        if node.question_type == "score" and node.criteria is not None:
            result["criteria"] = list(node.criteria)
        return result
    if isinstance(node, LogicNode):
        return {"id": node.id, "type": "logic", "operator": node.operator}
    if isinstance(node, ConditionNode):
        result = {"id": node.id, "type": "condition", "source": node.source}
        if node.contains_any:
            result["contains_any"] = list(node.contains_any)
        if node.periods:
            result["periods"] = list(node.periods)
        return result
    if isinstance(node, TargetNode):
        return {
            "id": node.id,
            "type": "target",
            "models": [{"model": item.model, "reasoning": item.reasoning} for item in node.models],
            "priority": node.priority,
        }
    raise TypeError(f"unsupported node {node!r}")


def _edge_behavior_dict(edge: Edge) -> dict:
    condition = edge.condition
    return {
        "source": edge.source,
        "source_port": edge.source_port,
        "target": edge.target,
        "target_port": edge.target_port,
        "condition": None if condition is None else {"op": condition.op, "value": condition.value},
    }


def graph_behavior_dict(root: GraphRoot) -> dict:
    return {
        "type": "graph",
        "error_fallback": root.error_fallback,
        "nodes": [_node_behavior_dict(node) for node in sorted(root.nodes, key=lambda node: node.id)],
        "edges": [_edge_behavior_dict(edge) for edge in sorted(
            root.edges,
            key=lambda edge: (edge.target, slot_sort_key(edge.target_port), edge.source, edge.source_port),
        )],
    }


def canonical_json(value) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)


def graph_revision_of(root: GraphRoot) -> str:
    """Behavior revision of a graph root; tree envelopes use ``tree_revision_of``."""
    if not isinstance(root, GraphRoot):
        raise TypeError(
            f"graph_revision_of expects a GraphRoot, got {type(root).__name__}"
        )
    payload = graph_behavior_dict(root)
    return hashlib.sha256(canonical_json(payload).encode("utf-8")).hexdigest()
