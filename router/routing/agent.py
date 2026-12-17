"""实验 Agent 节点的 JEV noul 适配层：固定判定指令、机器事实句与布尔端口。

内置判定指令所有请求共用同一实验版本（spec §5.3），画布不暴露提示词编辑；
``has_tool_history`` 只以机器事实句附加在指令之后（spec §5.2），是辅助证据，
绝不直接映射为“是”，其缺席也不构成“否”规则。适配后的问题保持现有 noul
wire 类型，回复沿用 ``NoulAnswer``；输出端口取 argmax，0.5 平局确定性地选
“否”，两个端口始终互补。本模块不设阈值、工具名规则或事实捷径。
"""
from __future__ import annotations

from router.jev.client import DecisionQuestion, NoulAnswer
from router.routing.request_facts import RequestFacts

AGENT_INSTRUCTIONS = (
    "判断该请求是否需要、或已经处于 Agent 工作流。\n"
    "Agent 工作流包括多步执行、调用工具、读取或修改文件、运行命令或操作外部系统。\n"
    "普通问答、翻译、总结、纯文本分析、一次性内容或代码生成，且不需要上述操作的，"
    "不是 Agent 请求。\n"
    "请求结构事实 has_tool_history 只表示历史中存在工具调用，必须结合请求语义判断，"
    "不能单独决定结果。\n"
    "按 noul 语义返回“是”的概率。"
)


def agent_decision_question(request_facts: RequestFacts) -> DecisionQuestion:
    history = request_facts.boolean("has_tool_history")
    return DecisionQuestion(
        "noul",
        f"{AGENT_INSTRUCTIONS}\n请求结构事实：has_tool_history={str(history).lower()}",
    )


def agent_answer_ports(answer: NoulAnswer) -> dict[str, bool]:
    yes = answer.yes > answer.no
    return {"yes": yes, "no": not yes}