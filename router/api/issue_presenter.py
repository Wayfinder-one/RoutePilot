"""Bilingual console copy for graph validation ``Issue`` values.

Validators are machine-only: an ``Issue`` carries ``code`` + locators +
``params`` and no human text.  This module is the single place that renders
that machine fact into the ``zh``/``en`` pair the console (and the 422 payload)
has always received, so validators and domain code never maintain UI copy.
"""
from __future__ import annotations

from router.routing.graph.validate import Issue


def _text(zh: str, en: str) -> dict[str, str]:
    return {"zh": zh, "en": en}


def _param(issue: Issue, name: str, default=""):
    return (issue.params or {}).get(name, default)


def _edge_tail(issue: Issue) -> str:
    """``source.port → target.port`` in the exact shape the validators used."""
    return (f"{_param(issue, 'source')}.{_param(issue, 'source_port')}"
            f" → {_param(issue, 'target')}.{_param(issue, 'target_port')}")


def present_issue(issue: Issue) -> dict[str, str]:
    """Render one machine ``Issue`` into the console's bilingual message."""
    code = issue.code
    kind = _param(issue, "kind")
    node_id = issue.node_id
    edge_id = issue.edge_id
    port = issue.port

    if code == "graph_parse_error":
        detail = _param(issue, "detail")
        if detail:
            return _text(
                f"图解析失败：root 不符合 sr-routing-graph v7 结构（{detail}）",
                f"Graph parse failed: root does not conform to the sr-routing-graph v7 structure ({detail})",
            )
        return _text(
            "图解析失败：root 不符合 sr-routing-graph v7 结构（未知字段或类型非法）",
            "Graph parse failed: root does not conform to the sr-routing-graph v7 structure (unknown fields or invalid types)",
        )
    if code == "invalid_timezone":
        timezone = _param(issue, "timezone")
        return _text(f"时区非法：{timezone} 不是可用的 IANA 时区",
                     f"Invalid timezone: {timezone} is not a usable IANA timezone")
    if code == "limit_exceeded":
        limit = _param(issue, "limit")
        count = _param(issue, "count")
        if kind == "nodes":
            return _text(f"节点数超过上限 {limit}（当前 {count} 个）",
                         f"Too many nodes: limit is {limit} (found {count})")
        if kind == "edges":
            return _text(f"边数超过上限 {limit}（当前 {count} 条）",
                         f"Too many edges: limit is {limit} (found {count})")
        if kind == "options":
            return _text(f"选项数量超过上限 {limit}（当前 {count} 个）：{node_id}",
                         f"Too many options: limit is {limit} (found {count}): {node_id}")
        if kind == "questions":
            return _text(f"问题节点超过上限 {limit}（当前 {count} 个）",
                         f"Too many question nodes: limit is {limit} (found {count})")
        if kind == "chain":
            return _text(f"最长问题链 {count} 波，超过上限 {limit} 波",
                         f"Longest question chain is {count} waves, limit is {limit}")
    if code == "duplicate_node_id":
        return _text(f"节点 id 重复：{node_id}", f"Duplicate node id: {node_id}")
    if code == "duplicate_edge_id":
        return _text(f"边 id 重复：{edge_id}", f"Duplicate edge id: {edge_id}")
    if code == "start_count":
        count = _param(issue, "count")
        return _text(f"start 节点数量必须为 1（当前 {count} 个）",
                     f"Exactly one start node is required (found {count})")
    if code == "logic_operator_invalid":
        operator = _param(issue, "operator")
        return _text(f"判断门算子非法：{operator}（{node_id}）",
                     f"Invalid logic operator: {operator} ({node_id})")
    if code == "condition_config_invalid":
        if kind == "text_missing_contains":
            return _text(
                f"条件节点配置非法：source=text 需要非空 contains_any（{node_id}）",
                f"Invalid condition node: source=text requires a non-empty contains_any ({node_id})",
            )
        if kind == "text_blank_contains":
            return _text(
                f"条件节点配置非法：contains_any 不能含空白关键词（{node_id}）",
                f"Invalid condition node: contains_any must not contain blank keywords ({node_id})",
            )
        if kind == "periods_missing":
            return _text(
                f"条件节点配置非法：source=periods 需要非空时段列表（{node_id}）",
                f"Invalid condition node: source=periods requires a non-empty period list ({node_id})",
            )
        if kind == "periods_blank":
            return _text(
                f"条件节点配置非法：periods 不能含空白时段名（{node_id}）",
                f"Invalid condition node: periods must not contain blank period names ({node_id})",
            )
    if code == "question_incomplete":
        if kind == "instructions":
            return _text(f"问题说明不能为空：{node_id}",
                         f"Question instructions must not be empty: {node_id}")
        if kind == "choice_min_options":
            count = _param(issue, "count")
            return _text(f"choice 选项至少需要 2 个（当前 {count} 个）：{node_id}",
                         f"A choice question needs at least 2 options (found {count}): {node_id}")
        if kind == "option_key_empty":
            return _text(f"选项 key 不能为空：{node_id}",
                         f"Option key must not be empty: {node_id}")
        if kind == "option_key_duplicate":
            key = _param(issue, "key")
            return _text(f"选项 key 重复：{key}（{node_id}）",
                         f"Duplicate option key: {key} ({node_id})")
        if kind == "option_label_empty":
            key = _param(issue, "key")
            return _text(f"选项 label 不能为空：{key}（{node_id}）",
                         f"Option label must not be empty: {key} ({node_id})")
        if kind == "option_label_duplicate":
            label = _param(issue, "label")
            return _text(f"选项 label 重复：{label}（{node_id}）",
                         f"Duplicate option label: {label} ({node_id})")
        if kind == "option_capability_empty":
            key = _param(issue, "key")
            return _text(f"选项 capability 不能为空：{key}（{node_id}）",
                         f"Option capability must not be empty: {key} ({node_id})")
    if code == "score_criteria_required":
        return _text(f"score 问题必须配置评分档 criteria：{node_id}",
                     f"A score question requires criteria levels: {node_id}")
    if code == "score_criteria_invalid":
        lower = _param(issue, "min")
        upper = _param(issue, "max")
        return _text(
            f"score 的 criteria 必须是 {lower}–{upper} 个有限数值：{node_id}",
            f"Score criteria must be {lower} to {upper} finite numbers: {node_id}",
        )
    if code == "target_priority_invalid":
        if kind == "not_integer":
            return _text(f"target priority 必须是整数：{node_id}",
                         f"Target priority must be an integer: {node_id}")
        if kind == "non_positive":
            return _text(f"target priority 必须是正整数：{node_id}",
                         f"Target priority must be a positive integer: {node_id}")
        if kind == "duplicate":
            return _text(f"target priority 必须唯一：{node_id}",
                         f"Target priority must be unique: {node_id}")
    if code == "fallback_missing":
        if kind == "unset":
            return _text(
                "兜底模型未配置：没有 target 激活或决策失败时需要兜底目标",
                "Fallback model is not configured: a fallback target is required when no target activates or a decision fails",
            )
        if kind == "missing_node":
            return _text(f"兜底模型指向的节点不存在：{node_id}",
                         f"Fallback model points to a missing node: {node_id}")
        if kind == "not_target":
            return _text(f"兜底模型必须指向 target 节点：{node_id}",
                         f"Fallback model must point to a target node: {node_id}")
    if code == "edge_endpoint_missing":
        if kind == "source":
            return _text(f"边的起点节点不存在：{node_id}（{edge_id}）",
                         f"Edge source node does not exist: {node_id} ({edge_id})")
        if kind == "target":
            return _text(f"边的目标节点不存在：{node_id}（{edge_id}）",
                         f"Edge target node does not exist: {node_id} ({edge_id})")
    if code == "edge_port_missing":
        if kind == "source":
            return _text(f"输出端口不存在：{node_id}.{port}（{edge_id}）",
                         f"Output port does not exist: {node_id}.{port} ({edge_id})")
        if kind == "target":
            return _text(f"输入槽位不存在：{node_id}.{port}（{edge_id}）",
                         f"Input slot does not exist: {node_id}.{port} ({edge_id})")
    if code == "numeric_edge_condition_missing":
        tail = _edge_tail(issue)
        return _text(f"数值输入必须配置比较条件：{tail}",
                     f"Numeric input requires a comparison condition: {tail}")
    if code == "numeric_edge_condition_invalid":
        tail = _edge_tail(issue)
        return _text(f"数值比较条件非法（算子非法、阈值非有限或量级超限）：{tail}",
                     f"Invalid numeric condition (bad operator, non-finite or out-of-range threshold): {tail}")
    if code == "boolean_edge_condition_invalid":
        tail = _edge_tail(issue)
        return _text(f"布尔边条件既不能为空（= true）也不能是非法 is 条件：{tail}",
                     f"Boolean edge condition must be null (=true) or a valid is condition: {tail}")
    if code == "agent_edge_condition_negated":
        tail = _edge_tail(issue)
        return _text(
            f"Agent 是/否输出端口直接表达端口语义，不允许取反（is false）：{tail}",
            f"Agent yes/no output ports express their port semantics directly and "
            f"cannot be negated (is false): {tail}",
        )
    if code == "slot_conflict":
        return _text(f"同一槽位存在多条入边：{node_id}.{port}",
                     f"Multiple incoming edges on the same slot: {node_id}.{port}")
    if code == "edge_cycle":
        return _text(f"图中有环：{node_id}", f"The graph contains a cycle at {node_id}")
    if code == "logic_slot_count":
        count = _param(issue, "count")
        if kind == "and_or":
            return _text(f"AND / OR 至少需要 2 个输入（当前 {count} 个）：{node_id}",
                         f"AND / OR need at least 2 inputs (found {count}): {node_id}")
    if code == "node_unreachable":
        return _text(
            f"{kind} 节点不可达：{node_id}（v7 要求所有节点从 start 可达，兜底目标除外）",
            f"{kind} node is unreachable from start: {node_id} (v7 requires every node reachable from start, except the fallback target)",
        )
    if code == "target_models_required":
        return _text(f"target 未配置任何模型：{node_id}",
                     f"Target has no models configured: {node_id}")
    if code == "unknown_model":
        model = _param(issue, "model")
        return _text(f"目标引用了未登记模型：{model}（{node_id}）",
                     f"Target references an unknown model: {model} ({node_id})")
    if code == "upstream_model_invalid":
        # params 仍携带 upstream 原值供机器消费；文案只指出规则，避免把空白
        # 值渲染成空括号。
        model = _param(issue, "model")
        return _text(
            f"模型 {model} 的上游模型名为空或为 auto：必须填写真实上游模型名",
            f"Model {model} has a blank or auto upstream model name: "
            "a concrete upstream model id is required",
        )
    if code == "reasoning_unsupported":
        model = _param(issue, "model")
        efforts = _param(issue, "efforts")
        reasoning = _param(issue, "reasoning")
        return _text(
            f"模型不支持所选推理档位：{model} 支持 {efforts!r}，目标配置 {reasoning!r}（{node_id}）",
            f"Model does not support the selected reasoning tier: {model} supports {efforts!r}, target uses {reasoning!r} ({node_id})",
        )
    if code == "unknown_period":
        period = _param(issue, "period")
        return _text(f"条件引用未定义时段：{period}（{node_id}）",
                     f"Condition references an undefined period: {period} ({node_id})")
    if code == "decision_service_unavailable":
        return _text(
            "图包含问题节点，但决策服务（JEV）未配置或不可用",
            "The graph contains question nodes but the decision service (JEV) is not configured or unavailable",
        )
    if code == "jev_key_unavailable":
        service_id = _param(issue, "service_id")
        return _text(
            f"决策服务 {service_id} 的 token-factory Key 不可用："
            "请检查服务目录的令牌与 token-factory 配置后重试",
            f"The token-factory key for decision service {service_id} is unavailable: "
            "check the catalog token and the token-factory configuration and retry",
        )
    if code == "runtime_mismatch":
        # 只给定位，不把画布/目录值拼进文案：值可能很长（instructions/state_template），
        # 详细值由 params 交给控制台按字段展示（敏感字段在 consistency 侧已过滤）。
        resource = _param(issue, "resource")
        kind = {"provider": "provider", "model": "model", "jev": "JEV",
                "jev_window": "JEV", "period": "period"}.get(resource, resource)
        if resource in ("jev", "jev_window"):
            source_zh, source_en = "Core 托管 JEV 目录", "Core-managed JEV catalog"
        else:
            source_zh, source_en = "SQLite 数据库目录", "SQLite database catalog"
        resource_id = _param(issue, "id")
        field = _param(issue, "field")
        return _text(
            f"画布与 {source_zh}不一致：{kind} {resource_id} 的 {field}（仅提示，不阻断执行）",
            f"Canvas and {source_en} differ: {kind} {resource_id} field {field} (hint only, execution unaffected)",
        )
    if code == "root_token_conflict":
        # 跨启用图的主 KEY 唯一性冲突：root 与涉事图 id 都是控制台定位所需。
        root_token_id = _param(issue, "root_token_id")
        tree_ids = list(_param(issue, "tree_ids") or ())
        joined_zh = "、".join(str(item) for item in tree_ids)
        joined_en = ", ".join(str(item) for item in tree_ids)
        return _text(
            f"主 KEY 冲突：#{root_token_id} 已绑定其他启用图（{joined_zh}）",
            f"Main KEY conflict: #{root_token_id} is already bound to another enabled graph ({joined_en})",
        )
    if code == "root_token_id_required":
        # 每张启用图（含默认图）都必须绑定一个主 KEY：默认图没有绑定就没有模型来源。
        tree_ids = list(_param(issue, "tree_ids") or ())
        joined_zh = "、".join(str(item) for item in tree_ids)
        joined_en = ", ".join(str(item) for item in tree_ids)
        return _text(
            f"启用图必须绑定一个主 KEY（{joined_zh}）",
            f"An enabled graph must bind one main KEY ({joined_en})",
        )
    if code == "root_token_not_found":
        root_token_id = _param(issue, "root_token_id")
        return _text(
            f"主 KEY 不存在或不可用：#{root_token_id}",
            f"Main KEY not found or unusable: #{root_token_id}",
        )
    if code == "root_token_is_sub":
        root_token_id = _param(issue, "root_token_id")
        return _text(
            f"#{root_token_id} 是子 KEY，不能作为画布主 KEY",
            f"#{root_token_id} is a sub KEY and cannot be a canvas main KEY",
        )
    if code == "root_token_no_auto":
        root_token_id = _param(issue, "root_token_id")
        return _text(
            f"主 KEY #{root_token_id} 没有 auto 渠道权限，无法服务 auto 流量",
            f"Main KEY #{root_token_id} has no access to the auto channel and cannot serve auto traffic",
        )
    if code == "model_not_allowed":
        model = _param(issue, "model")
        upstream = _param(issue, "upstream")
        root_token_id = _param(issue, "root_token_id")
        if upstream and upstream != model:
            return _text(
                f"模型 {model}（上游 {upstream}）不在主 KEY #{root_token_id} 的可用列表",
                f"Model {model} (upstream {upstream}) is not available to main KEY #{root_token_id}",
            )
        return _text(
            f"模型 {model} 不在主 KEY #{root_token_id} 的可用列表",
            f"Model {model} is not available to main KEY #{root_token_id}",
        )
    if code == "no_default_tree":
        return _text(
            "启用集合缺少默认图：有启用图时必须恰好一张默认图",
            "No default tree: exactly one default graph is required while graphs are enabled",
        )
    # Defensive: an unmapped code must still render deterministically.
    return _text(code, code)


def issues_payload(issues) -> list[dict]:
    """Issue 列表 → spec §5 的 422/警告载荷（dict of 双语字段 + 机器定位 + params）。

    Issue 本身只存机器字段；中文/英文在这里由 issue_presenter 统一生成。
    除既有的 code/zh/en/node_id/edge_id/port/level 外，``params`` 原样透出给
    控制台（如 ``runtime_mismatch`` 的 resource/id/field 与
    canvas/catalog 两侧值）；敏感字段已在 consistency 侧过滤，呈现层不再改写。
    """
    payload = []
    for issue in issues:
        message = present_issue(issue)
        payload.append({
            "code": issue.code,
            "zh": message["zh"],
            "en": message["en"],
            "node_id": issue.node_id,
            "edge_id": issue.edge_id,
            "port": issue.port,
            "level": issue.level,
            "params": dict(issue.params or {}),
        })
    return payload
