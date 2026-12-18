"""JEV 输入窗口：token 估算/截断、服务窗口/设置校验与路由引擎截断。

窗口现在是 JEV 服务目录的一部分（``input_tokens``/``context_tokens``，来自
core.json ``jev.services``）；旧独立窗口端点与旧图/无活动图的数据库回退读取
都已删除。目录 API 投影由 ``tests/test_jev_admin.py`` 覆盖；本文件保留纯窗口
逻辑、``JevService``/``JevWindow`` 的服务级校验边界（原先由已删除的
``ConfigurationService`` 写路径钉住）与路由引擎截断的回归。
"""
import asyncio
import json

import pytest

from router.jev.client import ChoiceAnswer
from router.jev.config import DEFAULT_STATE_TEMPLATE, JevSettings
from router.jev.service import JEV_KEY_ENV, JevService
from router.jev.window import (
    DEFAULT_CONTEXT_TOKENS,
    DEFAULT_INPUT_TOKENS,
    MAX_TOKENS,
    MIN_CONTEXT_TOKENS,
    MIN_INPUT_TOKENS,
    apply_window,
    estimate_tokens,
)
from router.routing.graph.compiled import compile_graph
from router.routing.graph.evaluator import GraphEvaluator
from router.routing.snapshot import build_snapshot
from router.routing.tree import tree_from_dict
from router.routing.types import RoutingRequest
from router.upstream.catalog import Backend
from tests.routing_fixtures import test_request_facts, tree_dict


# ── window 单元测试 ────────────────────────────────────────────────────


def test_estimate_tokens_counts_cjk_as_one_and_ascii_as_quarter():
    assert estimate_tokens("") == 0
    assert estimate_tokens("你好") == 2
    assert estimate_tokens("abcd") == 1
    assert estimate_tokens("你好abcd") == 3          # 2 + ceil(4/4)
    assert estimate_tokens("你好abcd") < estimate_tokens("你好你好")


def test_apply_window_keeps_short_text_untouched():
    text = "帮我写一段关于秋天的短文案"
    result = apply_window(text, 1024)
    assert result.truncated is False
    assert result.text == text
    assert result.tokens_before == result.tokens_after == estimate_tokens(text)


@pytest.mark.parametrize("budget", [MIN_INPUT_TOKENS, 512, 1024])
def test_apply_window_truncates_to_budget_and_keeps_head_and_tail(budget):
    head = "开头背景：国网营销数字化改造项目。"
    tail = "结尾诉求：请给出分阶段纠偏措施。"
    body = "计量采集、电价电费核算、供电服务工单、新能源并网四个子系统。" * 300
    result = apply_window(head + body + tail, budget)
    assert result.truncated is True
    assert result.tokens_before > budget
    assert result.tokens_after <= budget
    assert result.text.startswith(head[:6])
    assert result.text.endswith(tail[-6:])
    assert "已截断" in result.text


def test_apply_window_floors_below_minimum_budget():
    text = "字" * 5000
    result = apply_window(text, 10)
    assert result.truncated is True
    assert result.tokens_after <= MIN_INPUT_TOKENS


# ── JEV 服务窗口/设置：服务级校验边界（原 ConfigurationService 段迁移）───

def _service(**overrides) -> JevService:
    values = {"id": "svc", "base_url": "http://jev.test", "model": "d1-2B"}
    values.update(overrides)
    return JevService(**values)


def test_jev_service_defaults_pin_the_default_window():
    """默认 input/context 窗口与 key_env 固定值：不传窗口时的服务事实。"""
    service = _service()
    assert (service.input_tokens, service.context_tokens) == (
        DEFAULT_INPUT_TOKENS, DEFAULT_CONTEXT_TOKENS)
    assert service.window_dict() == {
        "input_tokens": DEFAULT_INPUT_TOKENS,
        "context_tokens": DEFAULT_CONTEXT_TOKENS,
    }
    assert service.key_env == JEV_KEY_ENV
    # 窗口是服务行的一部分，不进入（画布/事件的）服务快照投影。
    assert "input_tokens" not in service.snapshot_dict()
    assert "context_tokens" not in service.snapshot_dict()


@pytest.mark.parametrize(("input_tokens", "context_tokens", "message"), [
    (MIN_INPUT_TOKENS - 1, DEFAULT_CONTEXT_TOKENS, "input_tokens 必须"),
    (True, DEFAULT_CONTEXT_TOKENS, "必须是整数"),
    (DEFAULT_INPUT_TOKENS, MIN_CONTEXT_TOKENS - 1, "context_tokens 必须"),
    (MAX_TOKENS + 1, MAX_TOKENS, "input_tokens 必须"),
    (DEFAULT_INPUT_TOKENS, MAX_TOKENS + 1, "context_tokens 必须"),
    # 合法范围但输入窗口大于上下文窗口：必须拒绝（prompt 不可能装下）。
    (2048, DEFAULT_INPUT_TOKENS, "cannot exceed context_tokens"),
])
def test_jev_service_window_bounds_are_rejected(
        input_tokens, context_tokens, message):
    with pytest.raises(ValueError, match=message):
        _service(input_tokens=input_tokens, context_tokens=context_tokens)


@pytest.mark.parametrize(("overrides", "message"), [
    ({"id": "bad id"}, "invalid JEV service id"),
    ({"key_env": "BAD-ENV"}, "invalid JEV key_env"),
    ({"base_url": "ftp://jev.test"}, "base_url must be an http/https URL"),
    ({"base_url": "http://jev.test?x=1"}, "base_url must be an http/https URL"),
    ({"model": "   "}, "model must be nonempty"),
    ({"timeout_seconds": 0.0}, "timeout_seconds must be in"),
    ({"timeout_seconds": 300}, "timeout_seconds must be in"),
    ({"state_template": "no placeholder"},
     "state_template must contain exactly one"),
])
def test_jev_service_settings_construction_errors(overrides, message):
    """``JevService.settings()`` 是服务级校验入口：非法字段在构造时即拒绝。"""
    with pytest.raises(ValueError, match=message):
        _service(**overrides)


def test_jev_service_settings_normalizes_base_url_and_keeps_key_out_of_snapshot():
    service = _service(base_url="http://jev.test/", timeout_seconds=5)
    settings = service.settings(api_key="secret-key")
    assert settings.base_url == "http://jev.test"
    assert settings.timeout_seconds == 5.0
    assert isinstance(settings.timeout_seconds, float)
    assert settings.api_key == "secret-key"
    # 密钥只存在于显式入参构造的 JevSettings：默认构造与环境都拿不到它，
    # 服务的快照/窗口投影里更没有密钥材料。
    assert service.settings().api_key == ""
    rendered = json.dumps(
        {"snapshot": service.snapshot_dict(), "window": service.window_dict()},
        ensure_ascii=False)
    assert "secret-key" not in rendered
    assert "api_key" not in rendered


# ── 路由引擎：截断生效 + trace ─────────────────────────────────────────

class GraphJev:
    """Graph v3 决策服务替身：一次 choose_many 返回本波全部问题答案。"""

    def __init__(self):
        self.calls = []

    async def choose_many(self, settings, text, questions):
        self.calls.append({"text": text, "questions": list(questions)})
        return {
            node_id: ChoiceAnswer(
                {"easy": 0.3, "strong": 0.7}, ["strong", "easy"], 0.7, 0.4,
                {"input_tokens": 5}, 8.0,
            )
            for node_id in questions
        }


def _snapshot(*, input_tokens=MIN_INPUT_TOKENS, context_tokens=DEFAULT_CONTEXT_TOKENS):
    jev_settings = JevSettings("http://jev.test", "d1-2B", "", 5, DEFAULT_STATE_TEMPLATE)
    tree = tree_from_dict(tree_dict(enabled=True))
    return build_snapshot(
        tree=tree,
        backends={"fast": Backend(url="http://fast.test", headers={}, upstream_name="fast")},
        time_periods=[],
        jev=jev_settings,
        capabilities={"fast": "简单请求"},
        jev_input_tokens=input_tokens,
        jev_context_tokens=context_tokens,
        compiled=compile_graph(tree.root),
    )


def test_evaluator_truncates_jev_input_and_traces_it():
    snap = _snapshot(input_tokens=MIN_INPUT_TOKENS)
    jev = GraphJev()
    trace = []
    asyncio.run(GraphEvaluator(jev).evaluate(
        snap, RoutingRequest.from_text(
            snap, "国网营销数字化改造项目背景。" * 500,
            request_facts=test_request_facts(), session_id="s1"),
        trace_sink=trace,
    ))

    sent = jev.calls[0]["text"]
    assert estimate_tokens(sent) <= MIN_INPUT_TOKENS
    window_events = [item for item in trace if item["event"] == "window"]
    assert len(window_events) == 1
    assert window_events[0]["truncated"] is True
    assert window_events[0]["tokens_before"] > MIN_INPUT_TOKENS


def test_evaluator_leaves_short_input_alone():
    snap = _snapshot()
    jev = GraphJev()
    trace = []
    asyncio.run(GraphEvaluator(jev).evaluate(
        snap, RoutingRequest.from_text(
            snap, "你好", request_facts=test_request_facts(),
            session_id="s2"),
        trace_sink=trace,
    ))

    assert jev.calls[0]["text"] == "你好"
    # 冻结契约：window 事件总会发出，未截断时 truncated=False 且 token 前后一致。
    window_events = [item for item in trace if item["event"] == "window"]
    assert len(window_events) == 1
    assert window_events[0]["truncated"] is False
    assert window_events[0]["tokens_before"] == window_events[0]["tokens_after"]
