"""`/v1/chat/completions` 真链路：MockTransport 分流 `/v1/systemone` 与假 OpenAI 上游。

覆盖 M1 验收矩阵（spec §7.2）：selected 直连、数值 AND、两波追问、统一兜底模型、
决策失败（缺答案 key / 非法概率 / timeout）、同波合并一次调用、粘性二次请求
仍然执行被激活的问题再 preferred 调度、移动节点不改变 revision、首选 target
被 Console 执行熔断排除后返回 503 且不调用次优上游、流式/非流式/取消的 lease
释放、SQLite waves 与内存 answers 的边界，以及 `x-sr-selection` 取值集合。
"""
from __future__ import annotations

import ast
import asyncio
import copy
import json
import time
from dataclasses import replace
from pathlib import Path
from urllib.parse import quote

import httpx
import pytest

from router.api.request_presenter import present_record
from router.api.routes_decision import decode_token_id, decode_token_name
from router.decision_events import replay_payload, summary_payload
from router.jev.config import DEFAULT_STATE_TEMPLATE, JevSettings
from router.jev.window import apply_window
from router.routing.conditions import TimePeriod
from router.routing.graph.compiled import compile_graph
from router.routing.graph.evaluator import GraphEvaluator
from router.routing.tree import tree_from_dict
from router.routing.scheduler import LoadBalancer
from router.routing.scheduling import ModelScheduler
from router.routing.service import RoutingService
from router.routing.snapshot import assemble_snapshot_set, build_snapshot
from router.upstream.breaker import CircuitBreaker
from router.upstream.catalog import Backend
from router.upstream.runtime_keys import runtime_model_key, tree_scope
from router.store.db import connect
from tests.decision_fixtures import decision_payload
from tests.routing_fixtures import (
    DEFAULT_PROVIDER_BASE_URL,
    core_app_for,
    default_graph_dir,
    deliver_decision_events,
    install_graph,
    kernel_state,
    recording_core_app,
    seed_execution_catalog,
    split_app,
    test_settings,
    tree_dict,
)


JEV_SETTINGS = JevSettings(
    "http://jev.test", "NeoHorse-Jev-4B", "secret", 5,
    DEFAULT_STATE_TEMPLATE,
)
SELECTION_VALUES = {"target", "sticky", "otherwise", "error_fallback"}
MODELS = ("fast", "strong", "power", "strong-a", "safe")
CAPABILITIES = {model: f"{model} 能力" for model in MODELS}
#: ``make_app`` 默认图 tree.id = "main"；Auto 调度的作用域必须与之一致。
MAIN_SCOPE = tree_scope("main")


class RecordingBalancer(LoadBalancer):
    def __init__(self):
        super().__init__()
        self.calls = []

    def acquire(self, models, *, dry_run=False, scope=''):
        self.calls.append({
            "models": list(models), "dry_run": dry_run, "scope": scope,
        })
        return super().acquire(models, dry_run=dry_run, scope=scope)


class BlockingTransport(httpx.AsyncBaseTransport):
    """所有请求都挂起，用于客户端取消路径。"""

    def __init__(self):
        self.started = asyncio.Event()

    async def handle_async_request(self, request):
        self.started.set()
        await asyncio.Event().wait()
        raise AssertionError("unreachable")


class DecisionDtoRecorder(httpx.AsyncBaseTransport):
    """记录 Console → Core 的真实决策 DTO，再把请求交给进程内内核 ASGI app。"""

    def __init__(self, kernel, decisions):
        self.decisions = decisions
        self._inner = core_app_for(app=kernel)

    async def handle_async_request(self, request):
        if request.url.path == "/internal/v1/route-decision":
            self.decisions.append(json.loads(request.content))
        return await self._inner.handle_async_request(request)

    async def aclose(self):
        await self._inner.aclose()


# ── graph fixtures ──────────────────────────────────────────────────────


def _start():
    return {"id": "start", "type": "start"}


def _target(node_id, priority, models):
    return {"id": node_id, "type": "target", "priority": priority,
            "models": [{"model": model, "reasoning": None} for model in models]}


def _edge(edge_id, source, source_port, target, target_port, condition=None):
    return {"id": edge_id, "source": source, "source_port": source_port,
            "target": target, "target_port": target_port, "condition": condition}


def _graph(nodes, edges, *, error="safe"):
    return {"id": "root", "type": "graph", "nodes": nodes, "edges": edges,
            "error_fallback": error}


def switch_graph():
    """start → choice(fast/strong) → 两个 target；safe 兜底。"""
    return _graph(
        [
            _start(),
            {"id": "q", "type": "question", "question_type": "choice",
             "instructions": "选择能力档位",
             "options": [
                 {"key": "fast", "label": "轻量模型", "capability": "简单请求"},
                 {"key": "strong", "label": "增强模型", "capability": "复杂请求"},
             ]},
            _target("fast-target", 1, ("fast",)),
            _target("strong-target", 2, ("strong-a",)),
            _target("safe", 3, ("safe",)),
        ],
        [
            _edge("e-start-q", "start", "out", "q", "in_1"),
            _edge("e-q-fast", "q", "selected.fast", "fast-target", "in_1"),
            _edge("e-q-strong", "q", "selected.strong", "strong-target", "in_1"),
        ],
    )


def no_target_graph():
    """只有 selected.fast 连到 target；选 strong 时没有任何 target 激活。"""
    graph = switch_graph()
    graph["edges"] = [
        _edge("e-start-q", "start", "out", "q", "in_1"),
        _edge("e-q-fast", "q", "selected.fast", "fast-target", "in_1"),
    ]
    return graph


def direct_graph():
    """start → target，无问题节点（不触碰决策服务）。"""
    return _graph(
        [_start(), _target("direct", 1, ("safe",))],
        [_edge("e-start-direct", "start", "out", "direct", "in_1")],
        error="direct",
    )


def period_condition_graph():
    """direct_graph 再加一个真实时段条件（condition/source=periods）。"""
    return _graph(
        [
            _start(),
            {"id": "cond-peak", "type": "condition", "source": "periods",
             "periods": ["peak"]},
            _target("direct", 1, ("safe",)),
        ],
        [
            _edge("e-start-direct", "start", "out", "direct", "in_1"),
            _edge("e-start-cond-peak", "start", "out", "cond-peak", "in_1"),
            _edge("e-cond-direct", "cond-peak", "out", "direct", "in_2"),
        ],
        error="direct",
    )


def all_day_peak():
    # start == end 在 matching_periods 里表示全天生效（HH:MM 不允许 24:00）。
    return [TimePeriod("peak", (0, 1, 2, 3, 4, 5, 6), "00:00", "00:00")]


def two_question_graph():
    """同一波两个问题：choice + noul，数值 AND 组合到 power-target。"""
    return _graph(
        [
            _start(),
            {"id": "q-cap", "type": "question", "question_type": "choice",
             "instructions": "选择能力档位",
             "options": [
                 {"key": "fast", "label": "轻量模型", "capability": "简单请求"},
                 {"key": "strong", "label": "增强模型", "capability": "复杂请求"},
             ]},
            {"id": "q-domain", "type": "question", "question_type": "noul",
             "instructions": "是否需要电力业务知识？"},
            {"id": "and-power", "type": "logic", "operator": "and"},
            _target("power-target", 4, ("power",)),
            _target("strong-target", 2, ("strong-a",)),
            _target("fast-target", 2, ("fast",)),
            _target("safe", 1, ("safe",)),
        ],
        [
            _edge("e-start-cap", "start", "out", "q-cap", "in_1"),
            _edge("e-start-domain", "start", "out", "q-domain", "in_1"),
            _edge("e-cap-and", "q-cap", "prob.strong", "and-power", "in_1",
                  {"op": "gt", "value": 0.65}),
            _edge("e-domain-and", "q-domain", "yes", "and-power", "in_2",
                  {"op": "gt", "value": 0.7}),
            _edge("e-and-power", "and-power", "out", "power-target", "in_1"),
            _edge("e-cap-strong", "q-cap", "selected.strong", "strong-target", "in_1"),
            _edge("e-cap-fast", "q-cap", "selected.fast", "fast-target", "in_1"),
        ],
    )


def two_wave_graph():
    """第一波 choice；高置信 strong 再激活第二波 noul 追问。"""
    return _graph(
        [
            _start(),
            {"id": "q-cap", "type": "question", "question_type": "choice",
             "instructions": "选择能力档位",
             "options": [
                 {"key": "fast", "label": "轻量模型", "capability": "简单请求"},
                 {"key": "strong", "label": "增强模型", "capability": "复杂请求"},
             ]},
            {"id": "q-clarify", "type": "question", "question_type": "noul",
             "instructions": "是否需要更深入处理？"},
            _target("strong-target", 1, ("strong-a",)),
            _target("fast-target", 2, ("fast",)),
            _target("safe", 3, ("safe",)),
        ],
        [
            _edge("e-start-cap", "start", "out", "q-cap", "in_1"),
            _edge("e-cap-strong", "q-cap", "selected.strong", "strong-target", "in_1"),
            _edge("e-cap-fast", "q-cap", "selected.fast", "fast-target", "in_1"),
            _edge("e-cap-clarify", "q-cap", "prob.strong", "q-clarify", "in_1",
                  {"op": "gte", "value": 0.5}),
            _edge("e-clarify-strong", "q-clarify", "yes", "strong-target", "in_2",
                  {"op": "gt", "value": 0.5}),
        ],
    )


def priority_graph():
    """selected.strong 同时激活 p4 power-target 与 p3 strong-target（数字越大越优先）。"""
    return _graph(
        [
            _start(),
            {"id": "q", "type": "question", "question_type": "choice",
             "instructions": "选择能力档位",
             "options": [
                 {"key": "fast", "label": "轻量模型", "capability": "简单请求"},
                 {"key": "strong", "label": "增强模型", "capability": "复杂请求"},
             ]},
            _target("power-target", 4, ("power",)),
            _target("strong-target", 3, ("strong-a",)),
            _target("fast-target", 2, ("fast",)),
            _target("safe", 1, ("safe",)),
        ],
        [
            _edge("e-start-q", "start", "out", "q", "in_1"),
            _edge("e-q-power", "q", "selected.strong", "power-target", "in_1"),
            _edge("e-q-strong", "q", "selected.strong", "strong-target", "in_1"),
            _edge("e-q-fast", "q", "selected.fast", "fast-target", "in_1"),
        ],
    )


# ── harness ────────────────────────────────────────────────────────────


def make_app(tmp_path, handler, *, root=None, active=True, sticky=None, transport=None,
             time_periods=None, settings=None, core_transport_factory=None):
    """Peripheral app + in-process kernel running the real routing service.

    The kernel owns the route set and executes the decision; the peripheral only
    executes the model call (mock ``handler``) and receives the decision event.
    The test route set is built directly (like the pre-split harness) so these
    data-plane cases can keep their exact graphs; kernel-side enable validation is
    covered by the kernel tests.  ``app.test_kernel`` / ``app.test_sink`` expose
    the kernel state and the captured decisions.
    """
    settings = settings if settings is not None else test_settings(tmp_path)
    # 外围执行目录只剩全局 JSON（core.json providers 段）：测试画布运行配置
    # 声明的 provider ``local`` 与该段一致；Key 由环境变量注入（本文件不断言）。
    config_path = tmp_path / "core.json"
    config_path.write_text(json.dumps({"providers": [{
        "name": "local", "base_url": DEFAULT_PROVIDER_BASE_URL,
        "key_env": "", "reasoning_format": "openai",
    }]}), encoding="utf-8")
    settings = replace(settings, config_path=str(config_path))
    graph_dir = default_graph_dir(tmp_path)

    def kernel_only_handler(request):
        raise AssertionError(
            f"kernel made an external request: {request.method} {request.url}")

    kernel, sink = recording_core_app(
        graph_dir=graph_dir,
        transport=(httpx.MockTransport(handler) if handler is not None
                   else httpx.MockTransport(kernel_only_handler)),
    )
    kernel.state.balancer = RecordingBalancer()
    kernel.state.routing_service = RoutingService(
        GraphEvaluator(kernel.state.jev_client),
        ModelScheduler(kernel.state.affinity, kernel.state.balancer),
    )
    backends = {
        model: Backend(
            url=f"http://{model}.test/v1/chat/completions",
            headers={}, upstream_name=model, provider="local",
        )
        for model in MODELS
    }
    if active:
        tree = tree_from_dict(tree_dict(
            "main",
            root=root or switch_graph(),
            sticky=sticky or {"enabled": False, "ttl_seconds": 1800},
            enabled=True, default=True, root_token_id=5,
        ))
        snapshot = build_snapshot(
            tree=tree, backends=backends,
            time_periods=[] if time_periods is None else time_periods,
            jev=JEV_SETTINGS, capabilities=CAPABILITIES,
            compiled=compile_graph(tree.root),
        )
        kernel.state.publisher.current = assemble_snapshot_set(
            [snapshot], fingerprint="test")
    else:
        kernel.state.publisher.current = assemble_snapshot_set(
            [], fingerprint="empty")
    if transport is None:
        transport = httpx.MockTransport(handler)
    # ``core_transport_factory`` 让用例在真实内核 ASGI 边界上观察 Console 发出的
    # 决策 DTO（默认仍由 split_app 用同一个内核 app 构造传输层）。
    app = split_app(
        settings=settings, kernel=kernel, transport=transport, graph_dir=graph_dir,
        core_transport=(core_transport_factory(kernel)
                        if core_transport_factory is not None else None),
        # 本文件的 handler 就是自己的假 token-factory：不要再包一层托管目录 mock。
        wrap_token_factory=False)
    app.test_sink = sink
    # 开源保留（spec §4.3.2）：公开 /v1 的执行目录是外围 SQLite。把画布运行配置
    # 声明的 provider/base_url 与逻辑模型种进去，公开入口的
    # sqlite_backend_for_decision 才能解析出 Backend（内部入口仍读 core.json）。
    conn = connect(settings.db_path)
    try:
        seed_execution_catalog(
            conn, base_url=DEFAULT_PROVIDER_BASE_URL,
            models=[(model, model, "{}") for model in MODELS])
    finally:
        conn.close()
    return app


def payload(text="请求", *, stream=False):
    return {"model": "ignored", "messages": [{"role": "user", "content": text}], "stream": stream}


def choice(*, fast=0.2, strong=0.8):
    return {"type": "choice", "probabilities": {"轻量模型": fast, "增强模型": strong}}


def noul(yes):
    return {"type": "noul", "noul": yes}


def upstream_ok(request):
    model = json.loads(request.content)["model"]
    return httpx.Response(200, json={
        "model": model,
        "choices": [],
        "usage": {"prompt_tokens": 1, "completion_tokens": 2, "total_tokens": 3},
    })


class Harness:
    """按 host 分流：jev.test → 决策服务应答；其余 → 假 OpenAI 上游。"""

    def __init__(self, answers, *, jev_failure=None):
        self.answers = answers
        self.jev_failure = jev_failure
        self.jev_requests = []
        self.upstream_models = []
        #: 完整上游报文：验收「完整历史逐字段到达最终模型」用真实请求体。
        self.upstream_bodies = []

    def __call__(self, request):
        if request.url.host == "jev.test":
            self.jev_requests.append(json.loads(request.content))
            if self.jev_failure is not None:
                raise self.jev_failure
            return httpx.Response(200, json={"answers": self.answers, "usage": {"input_tokens": 10}})
        body = json.loads(request.content)
        self.upstream_models.append(body["model"])
        self.upstream_bodies.append(body)
        return upstream_ok(request)


async def post(app, body=None, *, headers=None, path="/v1/chat/completions"):
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://router.test",
    ) as client:
        return await client.post(path, json=body or payload(), headers=headers)


def recent(app):
    """Presented summary of the last kernel decision event.

    The peripheral keeps no request log after the split: every decision fact is
    read from the kernel's complete event (same projection the console list
    endpoint uses).
    """
    return present_record(summary_payload(app.test_sink.events[-1]))


def last_event(app):
    return app.test_sink.events[-1]


# ── selected direct / numeric AND / waves ──────────────────────────────


def test_selected_target_uses_real_systemone_chain(tmp_path):
    async def scenario():
        har = Harness({"q": choice(fast=0.9, strong=0.1)})
        app = make_app(tmp_path, har, root=switch_graph())
        response = await post(app)
        assert response.status_code == 200
        assert response.headers["x-sr-selection"] == "target"
        assert response.headers["x-sr-model"] == "fast"
        assert response.headers["x-sr-selection"] in SELECTION_VALUES
        assert len(har.jev_requests) == 1
        assert list(har.jev_requests[0]["questions"]) == ["q"]
        assert har.upstream_models == ["fast"]
        record = recent(app)
        assert record["selection_reason"] == "target"
        assert record["jev_model"] == "NeoHorse-Jev-4B"
        assert record["jev_choice"] == "fast"
        assert record["jev_top"] == pytest.approx(0.9)
        assert record["jev_margin"] == pytest.approx(0.8)
        assert record["jev_probabilities"] == {
            "fast": pytest.approx(0.9), "strong": pytest.approx(0.1),
        }
        assert record["waves"] == 1
        assert record["answers"]["q"]["probabilities"]["fast"] == pytest.approx(0.9)
        assert record["route_label"] == {"zh": "目标命中", "en": "Target selected"}
        assert [pair[0]["en"] for pair in record["metrics"]] == [
            "Decision time", "Decision model time", "Waves"]
        assert record["metrics"][0][1].endswith("ms")
        assert record["metrics"][2][1] == 1
        assert record["fields"][0] == [{"zh": "请求 ID", "en": "Request ID"}, record["id"]]
        # 外围不再记录执行结果：决策事件只描述路由决策本身。
        assert record["outcome_state"] == "completed"
        assert "request_outcome" not in [
            event["event"] for event in record["trace"]]
        assert len(app.test_sink.events) == 1
        assert kernel_state(app).balancer.inflight("fast", scope=MAIN_SCOPE) == 0

    asyncio.run(scenario())


def test_numeric_and_merges_two_questions_into_one_systemone_call(tmp_path):
    async def scenario():
        har = Harness({"q-cap": choice(fast=0.1, strong=0.9), "q-domain": noul(0.95)})
        app = make_app(tmp_path, har, root=two_question_graph())
        response = await post(app)
        assert response.status_code == 200
        assert response.headers["x-sr-selection"] == "target"
        assert response.headers["x-sr-model"] == "power"
        # 同波两个问题只收到一次 systemone 请求，问题按 node_id 排序合并。
        assert len(har.jev_requests) == 1
        assert list(har.jev_requests[0]["questions"]) == ["q-cap", "q-domain"]
        assert har.upstream_models == ["power"]
        record = recent(app)
        assert record["waves"] == 1
        assert set(record["answers"]) == {"q-cap", "q-domain"}
        question_events = [event for event in record["trace"] if event["event"] == "question"]
        assert [event["node_id"] for event in question_events] == ["q-cap", "q-domain"]
        # 兼容列取第一波按 node_id 排序后的首个 ChoiceAnswer。
        assert record["jev_choice"] == "strong"
        assert record["jev_top"] == pytest.approx(0.9)
        assert record["jev_ms"] == pytest.approx(record["answers"]["q-cap"]["duration_ms"])
        # 决策事件自包含：answers/trace 只在事件里，不再有 SQLite 请求账本列。
        assert set(last_event(app)["answers"]) == {"q-cap", "q-domain"}
        assert "answers" in recent(app) and "trace" in recent(app)
        assert kernel_state(app).balancer.inflight("power", scope=MAIN_SCOPE) == 0

    asyncio.run(scenario())


def test_two_wave_clarify_calls_systemone_once_per_wave_and_logs_wave_count(tmp_path):
    async def scenario():
        har = Harness({"q-cap": choice(fast=0.1, strong=0.9), "q-clarify": noul(0.9)})
        app = make_app(tmp_path, har, root=two_wave_graph())
        response = await post(app)
        assert response.status_code == 200
        assert response.headers["x-sr-selection"] == "target"
        # strong-target 有两个模型：选择是随机的，只断言落在该目标内。
        model = response.headers["x-sr-model"]
        assert model == "strong-a"
        assert [list(request["questions"]) for request in har.jev_requests] == [
            ["q-cap"], ["q-clarify"],
        ]
        assert har.upstream_models == [model]
        record = recent(app)
        assert record["waves"] == 2
        assert record["jev_choice"] == "strong"
        assert record["jev_ms"] == pytest.approx(record["answers"]["q-cap"]["duration_ms"])
        wave_events = [event for event in record["trace"] if event["event"] == "wave"]
        assert [event["wave"] for event in wave_events] == [1, 2]
        assert set(record["answers"]) == {"q-cap", "q-clarify"}
        assert kernel_state(app).balancer.inflight(model, scope=MAIN_SCOPE) == 0

    asyncio.run(scenario())


def test_fallback_model_when_no_target_activates(tmp_path):
    async def scenario():
        har = Harness({"q": choice(fast=0.1, strong=0.9)})
        app = make_app(tmp_path, har, root=no_target_graph())
        response = await post(app)
        assert response.status_code == 200
        assert response.headers["x-sr-selection"] == "error_fallback"
        assert response.headers["x-sr-model"] == "safe"
        assert har.upstream_models == ["safe"]
        record = recent(app)
        assert record["selection_reason"] == "error_fallback"
        assert record["fallback_reason"] == "error_fallback"
        assert record["route_label"] == {"zh": "默认目标兜底", "en": "Default target fallback"}
        assert record["jev_choice"] == "strong"
        # 决策事件自包含：波次计数只来自事件本身，不再写 SQLite 请求账本。
        assert last_event(app)["decision"]["waves"] == 1

    asyncio.run(scenario())


# ── error_fallback 三态 ────────────────────────────────────────────────


def test_missing_answer_key_uses_error_fallback(tmp_path):
    async def scenario():
        har = Harness({})
        app = make_app(tmp_path, har, root=switch_graph())
        response = await post(app)
        assert response.status_code == 200
        assert response.headers["x-sr-selection"] == "error_fallback"
        assert response.headers["x-sr-model"] == "safe"
        assert har.upstream_models == ["safe"]
        record = recent(app)
        assert record["selection_reason"] == "error_fallback"
        assert record["fallback_reason"] == "error_fallback"
        assert record["jev_choice"] is None
        assert record["jev_top"] is None and record["jev_margin"] is None
        assert record["waves"] == 1
        failed = [event for event in record["trace"] if event["event"] == "wave"]
        assert failed[0]["failed"] is True and failed[0]["error"]
        assert kernel_state(app).balancer.inflight("safe", scope=MAIN_SCOPE) == 0

    asyncio.run(scenario())


def test_invalid_probabilities_use_error_fallback(tmp_path):
    async def scenario():
        har = Harness({"q": {"type": "choice", "probabilities": {"轻量模型": 0.9, "增强模型": 0.9}}})
        app = make_app(tmp_path, har, root=switch_graph())
        response = await post(app)
        assert response.status_code == 200
        assert response.headers["x-sr-selection"] == "error_fallback"
        assert response.headers["x-sr-model"] == "safe"
        assert har.upstream_models == ["safe"]

    asyncio.run(scenario())


def test_timeout_uses_error_fallback(tmp_path):
    async def scenario():
        har = Harness({}, jev_failure=httpx.ReadTimeout("timed out"))
        app = make_app(tmp_path, har, root=switch_graph())
        response = await post(app)
        assert response.status_code == 200
        assert response.headers["x-sr-selection"] == "error_fallback"
        assert response.headers["x-sr-model"] == "safe"
        assert har.upstream_models == ["safe"]
        assert recent(app)["fallback_reason"] == "error_fallback"

    asyncio.run(scenario())


# ── sticky / revision / circuit breaker ────────────────────────────────


def test_sticky_second_request_short_circuits_across_targets(tmp_path):
    async def scenario():
        har = Harness({"q": choice(fast=0.1, strong=0.9)})
        app = make_app(
            tmp_path, har, root=switch_graph(),
            sticky={"enabled": True, "ttl_seconds": 1800},
        )
        headers = {"x-sr-session-id": "session-1"}
        first = await post(app, headers=headers)
        assert first.status_code == 200
        assert first.headers["x-sr-model"] == "strong-a"
        assert first.headers["x-sr-selection"] == "target"
        assert kernel_state(app).balancer.inflight("strong-a", scope=MAIN_SCOPE) == 0
        first_revision = kernel_state(app).publisher.current.default_snapshot.tree_revision

        moved = copy.deepcopy(switch_graph())
        moved_canvas = {
            node["id"]: {"x": 40 + index * 100, "y": 60 + index * 80}
            for index, node in enumerate(moved["nodes"])
        }
        moved_tree = tree_from_dict(tree_dict(
            "main", root=moved, canvas=moved_canvas,
            sticky={"enabled": True, "ttl_seconds": 1800},
            enabled=True, default=True, root_token_id=5,
        ))
        moved_snapshot = build_snapshot(
            tree=moved_tree,
            backends=kernel_state(app).publisher.current.default_snapshot.backends,
            time_periods=[], jev=JEV_SETTINGS, capabilities=CAPABILITIES,
            compiled=compile_graph(moved_tree.root),
        )
        assert moved_snapshot.tree_revision == first_revision
        kernel_state(app).publisher.current = assemble_snapshot_set(
            [moved_snapshot], fingerprint="moved")

        # 若重新跑图，这次应选 fast；真正会话粘性必须仍走 strong-a，且不再问 JEV。
        har.answers = {"q": choice(fast=0.9, strong=0.1)}
        second = await post(app, headers=headers)
        assert second.status_code == 200
        assert second.headers["x-sr-model"] == "strong-a"
        assert second.headers["x-sr-selection"] == "sticky"
        assert [list(request["questions"]) for request in har.jev_requests] == [["q"]]
        assert har.upstream_models == ["strong-a", "strong-a"]
        record = recent(app)
        assert record["sticky_hit"] == 1
        assert record["selection_reason"] == "sticky"
        assert record["target_id"] == "strong-target"
        assert record["answers"] == {}
        assert record["waves"] == 0
        assert record["jev_model"] is None
        assert record["fallback_reason"] is None
        assert [event["event"] for event in record["trace"][-4:]] == [
            "final", "sticky_hit", "schedule", "scheduled",
        ]
        assert record["trace"][-4]["kind"] == "sticky"

    asyncio.run(scenario())

def test_execution_breaker_excludes_target_without_calling_next_upstream(tmp_path):
    async def scenario():
        har = Harness({"q": choice(fast=0.1, strong=0.9)})
        app = make_app(tmp_path, har, root=priority_graph())
        # 执行熔断只属于 Console：打开 power 的运行键后，Console 带排除集合重决策；
        # 内核在最终 target 内没有其它候选，直接 503。
        key = runtime_model_key(MAIN_SCOPE, "power")
        for _ in range(app.state.breaker.threshold):
            app.state.breaker.failure(key)
        assert app.state.breaker.is_open(key) is True
        assert app.state.breaker.is_open("power") is False
        response = await post(app)
        assert response.status_code == 503
        assert response.json()["error"]["message"] == "no_available_backend"
        # p1 power-target 被排除后直接 503，不静默改选 p2 strong-target 上游。
        assert har.upstream_models == []
        assert kernel_state(app).balancer.inflight("power", scope=MAIN_SCOPE) == 0
        assert kernel_state(app).balancer.inflight("strong-a", scope=MAIN_SCOPE) == 0
        # 决策事件（内核产生）完整保留调度失败 trace；执行结果本就不在事件里。
        event = last_event(app)
        record = recent(app)
        assert record["outcome_state"] == "routing_error"
        assert [item["event"] for item in event["trace"][-2:]] == [
            "schedule", "routing_error"]
        assert event["trace"][-2]["unavailable"] == {"power": "breaker_excluded"}
        assert event["trace"][-1]["stage"] == "schedule"
        assert event["trace"][-1]["error_class"] == "no_available_backend"
        assert record["routing_ms"] > 0
        assert record["target_id"] == "power-target"
        assert record["selection_reason"] == "target"
        assert record["policy_path"] == "power-target"
        assert record["fallback_reason"] is None

    asyncio.run(scenario())


# ── node labels / routing failure logs ────────────────────────────────


def test_live_log_uses_node_titles_from_the_serving_snapshot(tmp_path):
    async def scenario():
        root = switch_graph()
        next(item for item in root["nodes"] if item["id"] == "q")["title"] = "能力选择"
        app = make_app(tmp_path, Harness({"q": choice()}), root=root)
        response = await post(app)

        assert response.status_code == 200
        record = recent(app)
        assert record["node_labels"]["q"] == {"title": "能力选择", "type": "question"}
        assert record["node_labels"]["fast-target"]["type"] == "target"
        assert any(event["event"] == "schedule" for event in record["trace"])

    asyncio.run(scenario())


def test_no_active_tree_is_rejected_before_any_replayable_event(tmp_path):
    async def scenario():
        app = make_app(tmp_path, lambda request: httpx.Response(500), active=False)
        response = await post(app)

        assert response.status_code == 503
        assert response.json()["error"]["message"] == "no_active_tree"
        # 内核在选图之前拒绝：不产生可回放事件，外围内存日志保持为空（设计 §7.1）。
        assert app.test_sink.events == []
        assert list((await app.state.decision_logs.snapshot()).events) == []

    asyncio.run(scenario())


def test_invalid_json_does_not_create_a_calculation_log(tmp_path):
    async def scenario():
        app = make_app(tmp_path, lambda request: httpx.Response(500), root=direct_graph())
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://router.test",
        ) as client:
            response = await client.post(
                "/v1/chat/completions", content="{",
                headers={"content-type": "application/json"},
            )
        assert response.status_code == 400
        assert app.test_sink.events == []
        assert list((await app.state.decision_logs.snapshot()).events) == []

    asyncio.run(scenario())


def test_invariant_failure_keeps_partial_graph_trace(tmp_path):
    async def scenario():
        root = _graph([_start()], [], error="ghost")
        app = make_app(tmp_path, lambda request: httpx.Response(500), root=root)
        response = await post(app)

        assert response.status_code == 503
        assert response.json()["error"]["message"] == "routing_invariant_violation"
        record = recent(app)
        assert record["outcome_state"] == "routing_error"
        assert [event["event"] for event in record["trace"][:2]] == ["time", "window"]
        assert record["trace"][-1]["error_class"] == "routing_invariant_violation"
        assert record["trace"][-1]["stage"] == "graph"
        assert record["target_id"] is None
        assert record["selection_reason"] is None
        assert record["policy_path"] is None
        assert record["fallback_reason"] is None

    asyncio.run(scenario())


def test_no_candidate_schedule_failure_preserves_fallback_target(tmp_path):
    async def scenario():
        har = Harness({"q": choice(fast=0.1, strong=0.9)})
        app = make_app(tmp_path, har, root=no_target_graph())
        # Console 的执行熔断打开 safe 的运行键；内核按排除集合重决策后没有候选。
        for _ in range(app.state.breaker.threshold):
            app.state.breaker.failure(runtime_model_key(MAIN_SCOPE, "safe"))
        # 熔断只作用于 Auto 图的运行键；裸键属于固定模型直连，必须保持关闭。
        assert app.state.breaker.is_open("safe") is False

        response = await post(app)

        assert response.status_code == 503
        assert response.json()["error"]["message"] == "no_available_backend"
        assert har.upstream_models == []
        record = recent(app)
        final = next(event for event in record["trace"] if event["event"] == "final")
        assert final["kind"] == "otherwise"
        assert record["outcome_state"] == "routing_error"
        assert record["target_id"] == "safe"
        assert record["selection_reason"] == "error_fallback"
        assert record["policy_path"] == "safe"
        assert record["fallback_reason"] == "error_fallback"

        # 决策事件自包含：失败决策的目标/原因都在事件本身（外围不再写请求账本）。
        assert last_event(app)["decision"]["status"] == "routing_error"
        assert last_event(app)["decision"]["target_id"] == "safe"

    asyncio.run(scenario())


def test_unknown_routing_failure_uses_a_safe_console_message(tmp_path):
    class BrokenEngine:
        async def route(self, snapshot, request, *, trace_sink=None):
            trace_sink.append({
                "event": "time", "active_periods": [], "timezone": "Asia/Shanghai",
            })
            raise ValueError("sensitive internal detail")

    async def scenario():
        app = make_app(tmp_path, lambda request: httpx.Response(500), root=direct_graph())
        kernel_state(app).routing_service = BrokenEngine()
        response = await post(app)

        assert response.status_code == 503
        assert response.json()["error"]["message"] == "routing_failed"
        record = recent(app)
        failure = record["trace"][-1]
        assert failure["event"] == "routing_error"
        assert failure["error_class"] == "routing_failed"
        assert failure["message"] == "routing failed"
        assert "sensitive internal detail" not in json.dumps(
            last_event(app), ensure_ascii=False)

    asyncio.run(scenario())


def test_missing_snapshot_creates_a_snapshot_stage_failure(tmp_path):
    async def scenario():
        app = make_app(tmp_path, lambda request: httpx.Response(500), root=direct_graph())
        kernel_state(app).publisher.current = None
        response = await post(app)

        assert response.status_code == 503
        assert response.json()["error"]["message"] == "no_valid_snapshot"
        # 选图前失败：内核不产生可回放事件。
        assert app.test_sink.events == []

    asyncio.run(scenario())


# ── trace presentation: time phase follows the graph, not the deployment ─


def test_time_event_stays_initial_when_no_period_condition_ran(tmp_path):
    """部署配置了时段，但本图没有时段条件：time 事件仍属于「初始计算」。"""

    async def scenario():
        app = make_app(tmp_path, Harness({}), root=direct_graph(),
                       time_periods=all_day_peak())
        response = await post(app)

        assert response.status_code == 200
        trace = recent(app)["trace"]
        time_event = trace[0]
        assert time_event["event"] == "time"
        assert time_event["phase"] == "initial"
        assert time_event["label"] == {"zh": "初始计算", "en": "Initial evaluation"}
        assert kernel_state(app).balancer.inflight("safe", scope=MAIN_SCOPE) == 0

    asyncio.run(scenario())


def test_time_event_is_period_when_a_real_period_condition_ran(tmp_path):
    async def scenario():
        app = make_app(tmp_path, Harness({}), root=period_condition_graph(),
                       time_periods=all_day_peak())
        response = await post(app)

        assert response.status_code == 200
        trace = recent(app)["trace"]
        time_event = trace[0]
        assert time_event["event"] == "time"
        assert time_event["phase"] == "period"
        assert time_event["label"] == {"zh": "时段判断", "en": "Time period"}
        condition = next(event for event in trace if event["event"] == "condition")
        assert condition["source"] == "periods"
        assert condition["value"] is True
        assert condition["phase"] == "period"
        assert kernel_state(app).balancer.inflight("safe", scope=MAIN_SCOPE) == 0

    asyncio.run(scenario())


# ── upstream / lease / stream paths ────────────────────────────────────


def test_no_active_tree_fails_before_any_http_call(tmp_path):
    async def scenario():
        calls = []

        def handler(request):
            calls.append(request)
            return httpx.Response(500)

        app = make_app(tmp_path, handler, active=False)
        response = await post(app)
        assert response.status_code == 503
        assert response.json()["error"]["message"] == "no_active_tree"
        assert calls == []

    asyncio.run(scenario())


def test_stream_completion_relays_sse_without_execution_record(tmp_path):
    async def scenario():
        jev_calls = []

        def handler(request):
            if request.url.host == "jev.test":
                jev_calls.append(request)
                raise AssertionError("direct target must skip JEV")
            body = b'data: {"choices":[]}\n\ndata: {"usage":{"prompt_tokens":1,"completion_tokens":2,"total_tokens":3}}\n\ndata: [DONE]\n\n'

            class Chunks(httpx.AsyncByteStream):
                async def __aiter__(self):
                    yield body

            return httpx.Response(200, headers={"content-type": "text/event-stream"}, stream=Chunks())

        app = make_app(tmp_path, handler, root=direct_graph())
        response = await post(app, payload(stream=True))
        assert response.status_code == 200
        assert b"[DONE]" in response.content
        assert jev_calls == []
        assert kernel_state(app).balancer.inflight("safe", scope=MAIN_SCOPE) == 0
        record = recent(app)
        assert record["outcome_state"] == "completed"
        assert record["answers"] == {}
        # 外围不再记录执行结果（token/outcome），事件只描述决策。
        assert "total_tokens" not in record
        assert "request_outcome" not in [item["event"] for item in record["trace"]]

    asyncio.run(scenario())


def test_stream_upstream_error_closes_response_once(tmp_path):
    """stream=true + 上游 5xx：JSON 502 返回、上游响应关闭一次、内核租约已释放。"""
    closes = []

    class ErrorStream(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield b'{"error":"down"}'

        async def aclose(self):
            closes.append(True)

    def handler(request):
        return httpx.Response(
            503, headers={"content-type": "application/json"}, stream=ErrorStream(),
        )

    async def scenario():
        app = make_app(tmp_path, handler, root=direct_graph())
        response = await post(app, payload(stream=True))

        # 客户端可见的响应仍是现有 handler 的 upstream_error 映射。
        assert response.status_code == 502
        assert response.headers["content-type"] == "application/json"
        assert response.headers["x-sr-model"] == "safe"
        assert response.headers["x-sr-selection"] == "target"
        assert response.json() == {"error": {"message": "upstream_error"}}
        # 上游响应恰好关闭一次；内核决策租约在内核返回决策时已释放。
        assert closes == [True]
        assert kernel_state(app).balancer.inflight("safe", scope=MAIN_SCOPE) == 0

        # 执行失败不再回写内核事件：事件仍是决策成功；上游熔断键属于外围执行层，
        # 带图作用域（裸模型键只属于固定模型直连），达到阈值后打开。
        for _ in range(2):
            assert (await post(app, payload(stream=True))).status_code == 502
        assert app.state.breaker.is_open(
            runtime_model_key(tree_scope("main"), "safe")) is True
        assert app.state.breaker.is_open("safe") is False
        assert closes == [True, True, True]
        assert recent(app)["outcome_state"] == "completed"

    asyncio.run(scenario())


def test_stream_body_iterates_after_the_kernel_decision_returns(tmp_path):
    """决策与执行分离：第二个分片未到之前 inflight 必须已是 0（租约归内核决策）。"""
    closes = []
    gate = None

    class GatedStream(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield b"data: first\n\n"
            await gate.wait()
            yield b"data: second\n\n"

        async def aclose(self):
            closes.append(True)

    async def scenario():
        nonlocal gate
        gate = asyncio.Event()

        def handler(request):
            return httpx.Response(
                200, headers={"content-type": "text/event-stream"}, stream=GatedStream(),
            )

        app = make_app(tmp_path, handler, root=direct_graph())
        request_body = json.dumps(payload(stream=True)).encode()
        request_started = False
        messages = asyncio.Queue()

        async def receive():
            nonlocal request_started
            if not request_started:
                request_started = True
                return {"type": "http.request", "body": request_body, "more_body": False}
            await asyncio.Event().wait()  # 客户端在测试期间保持连接。

        async def send(message):
            await messages.put(message)

        scope = {
            "type": "http",
            "asgi": {"version": "3.0", "spec_version": "2.3"},
            "http_version": "1.1",
            "method": "POST",
            "scheme": "http",
            "path": "/v1/chat/completions",
            "raw_path": b"/v1/chat/completions",
            "query_string": b"",
            "root_path": "",
            "headers": [
                (b"host", b"router.test"),
                (b"content-type", b"application/json"),
            ],
            "client": ("127.0.0.1", 1234),
            "server": ("router.test", 80),
        }
        task = asyncio.create_task(app(scope, receive, send))
        try:
            while True:
                message = await asyncio.wait_for(messages.get(), 2)
                if message["type"] == "http.response.start":
                    assert message["status"] == 200
                elif message["type"] == "http.response.body" and message.get("body"):
                    first = message["body"]
                    break
            # 正文首帧是决策元数据 chunk（design §10.3.2）：它不是上游内容，
            # 因此先校验形状，再读第一个真正的上游分片。
            assert first.startswith(b"data: ")
            assert b'"system_fingerprint":"routepilot.v1.' in first
            assert kernel_state(app).balancer.inflight("safe", scope=MAIN_SCOPE) == 0
            # 第一个 SSE 分片随后原样到达，第二个仍被上游 gate 挡住：内核决策
            # 租约早已释放（决策与执行分离），上游响应由外围 relay 持有。
            relayed = await asyncio.wait_for(messages.get(), 2)
            assert relayed["type"] == "http.response.body"
            assert relayed["body"] == b"data: first\n\n"
            assert kernel_state(app).balancer.inflight("safe", scope=MAIN_SCOPE) == 0
            gate.set()
            chunks = [relayed["body"]]
            while True:
                message = await asyncio.wait_for(messages.get(), 2)
                if message["type"] == "http.response.body":
                    chunks.append(message.get("body", b""))
                    if not message.get("more_body", False):
                        break
            await asyncio.wait_for(task, 2)
        finally:
            if not task.done():
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)

        assert b"".join(chunks) == b"data: first\n\ndata: second\n\n"
        assert closes == [True]
        assert kernel_state(app).balancer.inflight("safe", scope=MAIN_SCOPE) == 0
        assert recent(app)["outcome_state"] == "completed"

    asyncio.run(scenario())


def test_upstream_5xx_maps_to_502_and_releases_lease(tmp_path):
    async def scenario():
        def handler(request):
            return httpx.Response(503, json={"error": "down"})

        app = make_app(tmp_path, handler, root=direct_graph())
        response = await post(app)
        assert response.status_code == 502
        assert kernel_state(app).balancer.inflight("safe", scope=MAIN_SCOPE) == 0
        # 上游 5xx 只影响外围执行（不写日志）；决策事件仍是成功决策。
        record = recent(app)
        assert record["outcome_state"] == "completed"
        assert "request_outcome" not in [item["event"] for item in record["trace"]]

    asyncio.run(scenario())


def test_cancellation_during_upstream_keeps_the_decision_and_kernel_lease(tmp_path):
    async def scenario():
        transport = BlockingTransport()
        app = make_app(tmp_path, None, root=direct_graph(), transport=transport)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://router.test",
        ) as client:
            task = asyncio.create_task(client.post("/v1/chat/completions", json=payload()))
            await asyncio.wait_for(transport.started.wait(), 1)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        # 客户端取消只中止外围上游执行；内核决策已完成且租约已释放，事件是决策。
        assert kernel_state(app).balancer.inflight("safe", scope=MAIN_SCOPE) == 0
        assert recent(app)["outcome_state"] == "completed"

    asyncio.run(scenario())


def test_stream_disconnect_does_not_count_as_upstream_failure(tmp_path):
    from router.upstream.proxy import UpstreamProxy

    class Response:
        status_code = 200

        def __init__(self):
            self.closed = False

        async def aiter_raw(self):
            yield b"data: first\n\n"
            await asyncio.Event().wait()

        async def aclose(self):
            self.closed = True

    class Breaker:
        """Records breaker calls; a disconnect must not reach failure()."""

        def __init__(self):
            self.failures = []
            self.successes = []

        def failure(self, model):
            self.failures.append(model)

        def success(self, model):
            self.successes.append(model)

    async def scenario():
        response = Response()
        proxy = UpstreamProxy(client=None, breaker=Breaker())
        generator = proxy._relay(
            response, breaker_key="safe", is_disconnected=None)
        assert await generator.__anext__() == b"data: first\n\n"
        await generator.aclose()
        assert response.closed is True
        assert proxy.breaker.failures == []  # client disconnect is not an upstream fault

    asyncio.run(scenario())


def test_mid_stream_upstream_error_counts_in_breaker(tmp_path):
    from router.upstream.proxy import UpstreamProxy

    class Response:
        status_code = 200

        def __init__(self):
            self.closes = 0

        async def aiter_raw(self):
            yield b"data: first\n\n"
            raise httpx.ReadError("upstream stream died")

        async def aclose(self):
            self.closes += 1

    async def scenario():
        response = Response()
        proxy = UpstreamProxy(client=None, breaker=CircuitBreaker(threshold=1))
        generator = proxy._relay(
            response, breaker_key="safe", is_disconnected=None)
        assert await generator.__anext__() == b"data: first\n\n"
        with pytest.raises(httpx.ReadError):
            await generator.__anext__()
        assert proxy.breaker.is_open("safe") is True
        assert response.closes == 1

    asyncio.run(scenario())


def test_stream_generator_closes_response_once(tmp_path):
    from router.upstream.proxy import UpstreamProxy

    class Response:
        status_code = 200

        def __init__(self):
            self.closes = 0

        async def aiter_raw(self):
            yield b"data: a\n\n"
            yield b"data: b\n\n"

        async def aclose(self):
            self.closes += 1

    class Breaker:
        def failure(self, model):
            raise AssertionError("a clean stream must not trip the breaker")

    async def scenario():
        response = Response()
        proxy = UpstreamProxy(client=None, breaker=Breaker())
        generator = proxy._relay(
            response, breaker_key="safe", is_disconnected=None)
        chunks = [chunk async for chunk in generator]
        assert chunks == [b"data: a\n\n", b"data: b\n\n"]
        assert response.closes == 1

    asyncio.run(scenario())


def test_invalid_json_is_a_client_error(tmp_path):
    async def scenario():
        app = make_app(tmp_path, lambda request: httpx.Response(500), root=direct_graph())
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://router.test",
        ) as client:
            response = await client.post(
                "/v1/chat/completions", content="{",
                headers={"content-type": "application/json"},
            )
        assert response.status_code == 400
        assert response.json()["error"]["message"] == "invalid_json"

    asyncio.run(scenario())


def test_real_request_produces_a_self_contained_decision_event(tmp_path):
    """One real Auto request: the kernel emits one replayable, self-contained event.

    The split removed SQLite decision-log snapshots; replay reads the graph/trace
    embedded in the same event (design §7).
    """
    async def scenario():
        har = Harness({"q": choice(fast=0.9, strong=0.1)})
        app = make_app(tmp_path, har, root=direct_graph())
        response = await post(app)
        assert response.status_code == 200

        event = last_event(app)
        replay = replay_payload(event)
        assert replay["tree"]["root"]["type"] == "graph"
        assert replay["trace"] == event["trace"]
        assert event["request"]["analysis_input"] == "请求"
        assert "graph_snapshot_id" not in event
        assert "snapshot_revision" not in event["request"]

        # 内存日志接收口：投递后可回放，且回放与当前图无关。
        deliver_decision_events(app, app.test_sink)
        assert await app.state.decision_logs.get(event["id"]) is not None
        assert (await app.state.decision_logs.snapshot()).events[0]["graph"] == event["graph"]

    asyncio.run(scenario())


def test_only_the_latest_text_crosses_to_the_kernel_while_upstream_keeps_history(
        tmp_path):
    """边界对照：Console → Core 的 DTO 只有最新文本；最终上游仍收完整历史。

    同一请求同时验证两侧：内核 DTO 逐键相等且没有 ``messages``，上游报文
    ``messages`` 逐字段相等，决策事件只保留窗口后的 ``analysis_input``。
    """
    async def scenario():
        har = Harness({"q": choice(fast=0.9, strong=0.1)})
        decisions = []
        app = make_app(
            tmp_path, har, root=direct_graph(),
            core_transport_factory=lambda kernel: DecisionDtoRecorder(kernel, decisions))

        old_user = {"role": "user", "content": "旧对话不能进入内核日志"}
        latest = "开头背景" + "中间不应完整落盘" * 300 + "结尾诉求"
        messages = [old_user, {"role": "assistant", "content": "旧回答"},
                    {"role": "user", "content": latest}]

        response = await post(
            app, {"model": "auto", "messages": messages, "stream": False})

        assert response.status_code == 200, response.text
        # 1. 内核 DTO：只有最新用户文本、requested_model 与完整严格事实对象。
        assert decisions == [{
            "text": latest, "requested_model": "auto",
            "request_facts": {"has_tool_history": False},
        }]
        assert "messages" not in decisions[0]
        # 2. 上游执行报文逐字段相等（模型名被改写，历史原样保留）。
        assert har.upstream_bodies[-1] == {
            "model": "safe", "messages": messages, "stream": False}
        # 3. 决策事件只保存窗口后的分析输入。
        window = apply_window(
            latest, kernel_state(app).publisher.current.default_snapshot.jev_input_tokens)
        assert window.truncated
        event = last_event(app)
        assert event["request"]["analysis_input"] == window.text
        serialized = json.dumps(event, ensure_ascii=False)
        assert old_user["content"] not in serialized
        assert latest not in serialized

    asyncio.run(scenario())


#: S0231 的真实形状：系统提示 + 工具调用 + 工具结果 + 用户继续追问。
#: 四种敏感标记故意分别落在工具名、参数、工具结果与系统提示里。
S0231_MESSAGES = [
    {"role": "system", "content": "You are PI-Desktop, a coding agent"},
    {"role": "assistant", "content": None, "tool_calls": [
        {"type": "function",
         "function": {"name": "Read", "arguments": "{\"file_path\": \"iscpUtils.js\"}"}},
    ]},
    {"role": "tool", "content": "common/igw/iscpUtils.js fileBytes=BAh7"},
    {"role": "user", "content": "继续当前任务\n---\n所以现在这个需求跑完了么"},
]


def test_s0231_tool_history_fact_crosses_without_tool_payloads(tmp_path):
    """S0231：只把 ``has_tool_history=true`` 交给内核，上游仍收完整历史。

    直接 target 图隔离提取：决策 DTO 逐键相等且只有事实布尔；最终上游报文
    ``messages`` 逐字段相等（工具历史不被裁剪、也不新增 ``[TOOLS]`` 文本）；
    序列化后的决策 DTO 不含任何工具名/参数/结果/系统提示片段。
    """
    async def scenario():
        har = Harness({})
        decisions = []
        app = make_app(
            tmp_path, har, root=direct_graph(),
            core_transport_factory=lambda kernel: DecisionDtoRecorder(kernel, decisions))
        messages = S0231_MESSAGES

        response = await post(
            app, {"model": "auto", "messages": messages, "stream": False})

        assert response.status_code == 200, response.text
        assert decisions == [{
            "text": "继续当前任务\n---\n所以现在这个需求跑完了么",
            "requested_model": "auto",
            "request_facts": {"has_tool_history": True},
        }]
        # 上游执行报文保留完整工具历史：事实只跨决策边界，正文不裁剪。
        assert har.upstream_bodies[-1]["messages"] == messages
        serialized = json.dumps(decisions)
        for forbidden in ("Read", "iscpUtils.js", "PI-Desktop", "fileBytes"):
            assert forbidden not in serialized

    asyncio.run(scenario())


def test_breaker_redecision_reuses_the_same_request_facts(tmp_path):
    """熔断重决策复用同一个事实 dict（只提取一次，不重扫消息体）。"""
    async def scenario():
        har = Harness({})
        app = make_app(tmp_path, har, root=direct_graph())
        seen = []
        payloads = [
            decision_payload(model="real-fast", logical_model="fast"),
            decision_payload(model="real-strong", logical_model="strong"),
        ]

        async def decide(text, requested_model, *, request_facts,
                         exclude_models=None, **kwargs):
            seen.append((list(exclude_models or []), request_facts))
            return payloads[len(seen) - 1]

        app.state.core.decide = decide
        key = runtime_model_key(MAIN_SCOPE, "real-fast")
        for _ in range(app.state.breaker.threshold):
            app.state.breaker.failure(key)

        messages = [
            {"role": "user", "content": "继续"},
            {"role": "tool", "content": "工具结果不能离开外围"},
            {"role": "user", "content": "继续当前任务"},
        ]
        response = await post(app, {"model": "auto", "messages": messages})

        assert response.status_code == 200, response.text
        assert [item[0] for item in seen] == [[], ["fast"]]
        # 每次重决策都携带同一个事实 dict（身份相同），且从未把消息体发出去。
        assert seen[0][1] == {"has_tool_history": True}
        assert seen[0][1] is seen[1][1]

    asyncio.run(scenario())


# ── standalone data plane: default graph + trusted token header ────────


def encode_token_name(value):
    return quote(value, safe='')


# ── 数据面凭据与身份：X-RoutePilot-Authorization（design §3.2 / §3.4） ──
#
# token-factory auto 渠道把用户原 Authorization 写进专用头
# ``X-RoutePilot-Authorization``，渠道自己的 Authorization 保持不变。Console
# 内部入口**只**读这个头，绝不回退到渠道 Authorization。选图头
# （``X-SR-Token-*``）在公开与内部两个入口都被拒绝：root 只能来自身份解析。

ROOT_TOKEN_ID = 2
CHILD_TOKEN_ID = 7
ROOT_KEY_VALUE = "user-key-root-2"
CHILD_KEY_VALUE = "user-key-child-7"
ROOT_AUTHORIZATION = f"Bearer {ROOT_KEY_VALUE}"
CHILD_AUTHORIZATION = f"Bearer {CHILD_KEY_VALUE}"
UNBOUND_AUTHORIZATION = "Bearer user-key-unbound"
CHANNEL_AUTHORIZATION = "Bearer channel-own-key"
TRUSTED_CHAT_PATH = "/internal/v1/chat/completions"
SELECTION_HEADERS = ("x-sr-token-id", "x-sr-parent-token-id", "x-sr-token-name")


def _catalog_tokens():
    """token-factory 目录：顶层 root(2) + 它的子 KEY(7)。"""
    return [{
        "id": ROOT_TOKEN_ID, "name": "routepilot-jev", "status": 1,
        "expired_time": -1, "parent_id": 0, "token_type": 0,
        "sub_tokens": [{
            "id": CHILD_TOKEN_ID, "name": "child-key", "status": 1,
            "expired_time": -1, "parent_id": ROOT_TOKEN_ID, "token_type": 4,
        }],
    }]


class IdentityHarness(Harness):
    """Harness + 假 token-factory（目录 + 按 ID 取 key）。"""

    def __init__(self, answers, *, tokens=None, key_map=None):
        super().__init__(answers)
        self.tokens = _catalog_tokens() if tokens is None else tokens
        self.key_map = ({ROOT_TOKEN_ID: ROOT_KEY_VALUE,
                         CHILD_TOKEN_ID: CHILD_KEY_VALUE}
                        if key_map is None else key_map)
        self.catalog_requests = 0
        self.key_requests = []

    def __call__(self, request):
        if request.url.host == "tf.test":
            path = request.url.path
            if path.rstrip("/").endswith("/api/v1/api-gateway/token"):
                self.catalog_requests += 1
                return httpx.Response(200, json={"data": {
                    "items": self.tokens, "total": len(self.tokens)}})
            if path.endswith("/key"):
                token_id = int(path.split("/")[-2])
                self.key_requests.append(token_id)
                return httpx.Response(200, json={
                    "data": {"key": self.key_map.get(token_id, "")}})
            return httpx.Response(404, json={"message": "not found"})
        return super().__call__(request)


def identity_settings(tmp_path):
    return test_settings(
        tmp_path,
        token_factory_base_url="http://tf.test",
        token_factory_admin_token="admin-secret",
    )


def make_identity_app(tmp_path, handler, *, root=None):
    """内部入口 app：真实组合根 + 假 token-factory + 两张已启用绑定图。

    内核的 ``GET /trees`` 读的是图仓储，因此这里把主图（root 5）与 finance 图
    （root 2）真实写入仓储并发布，身份解析才能看到「已启用且绑定 root」的集合。
    """
    app = make_app(tmp_path, handler, root=root,
                   settings=identity_settings(tmp_path))
    sticky = {"enabled": False, "ttl_seconds": 1800}
    install_graph(app.test_kernel, tree_dict(
        "main", root=(root or switch_graph()), enabled=True, default=True,
        root_token_id=5, sticky=sticky))
    install_graph(app.test_kernel, tree_dict(
        "finance", root=switch_graph(), enabled=True, default=False,
        root_token_id=ROOT_TOKEN_ID, sticky=sticky))
    return app


async def post_internal(app, body=None, *, headers=None):
    return await post(app, body, headers=dict(headers or {}),
                      path=TRUSTED_CHAT_PATH)


@pytest.mark.parametrize("header", SELECTION_HEADERS)
def test_public_v1_rejects_client_selection_headers(tmp_path, header):
    """公开 /v1 永远不接受客户端选图头。"""
    async def scenario():
        app = make_app(tmp_path, lambda request: httpx.Response(500),
                       root=direct_graph())
        response = await post(
            app, payload(), headers={header: "2" if header != "x-sr-token-name" else "x"}
        )
        assert response.status_code == 400
        assert response.json() == {'error': {'message': 'token_header_not_allowed'}}

    asyncio.run(scenario())


def test_public_v1_rejects_retired_department_header(tmp_path):
    async def scenario():
        app = make_app(tmp_path, lambda request: httpx.Response(500),
                       root=direct_graph())
        response = await post(
            app,
            {'model': 'fast', 'messages': [{'role': 'user', 'content': '你好'}]},
            headers={'x-sr-department': encode_token_name('财务部')},
        )

        # 部门不再是选图键：明确拒绝，绝不静默降级到默认图。
        assert response.status_code == 400
        assert response.json() == {'error': {'message': 'department_removed'}}

    asyncio.run(scenario())


def test_public_chat_uses_explicit_sqlite_execution_adapter():
    """公开 chat 入口显式走 SQLite 执行适配，且源码里不出现内部专用凭据头。

    结构守卫（spec §6.3）：公开 ``chat_completions`` 的函数体绝不读
    ``X-RoutePilot-Authorization``（那是可信内部入口的唯一凭据），而公开入口
    的 Provider 解析必须显式调用 ``sqlite_backend_for_decision``。两条凭据通道
    在源码层面就是分开的，没有任何隐式回退的入口。
    """
    source = Path("router/api/routes_v1.py").read_text()
    tree = ast.parse(source)
    public = next(
        node for node in tree.body
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
        and node.name == "chat_completions"
    )
    public_source = ast.get_source_segment(source, public)
    assert "X-RoutePilot-Authorization" not in public_source
    assert "sqlite_backend_for_decision" in source


def test_public_chat_upstream_gets_sqlite_provider_credential_only(tmp_path):
    """公开请求同时带标准 Authorization 与伪造 X-RoutePilot-Authorization 时，
    上游只能得到 SQLite/环境 Provider 凭据（spec §6.3/§8）。"""
    async def scenario():
        seen = []

        def handler(request):
            seen.append(request.headers.get("authorization"))
            return upstream_ok(request)

        app = make_app(tmp_path, handler, root=direct_graph())
        # 用一把可识别的 SQLite Provider key 重种公开执行目录：上游若拿到它，
        # 就证明凭据来自 SQLite 而不是任何入站头。
        conn = connect(app.state.settings.db_path)
        try:
            seed_execution_catalog(
                conn, base_url=DEFAULT_PROVIDER_BASE_URL,
                key="sqlite-provider-key",
                models=[(model, model, "{}") for model in MODELS])
        finally:
            conn.close()
        response = await post(app, payload(), headers={
            "Authorization": "Bearer caller-user-key",
            "X-RoutePilot-Authorization": "Bearer forged-internal-key",
        })
        assert response.status_code == 200, response.text
        # 到达上游的唯一凭据是 SQLite Provider key：调用方 Authorization 与被伪造
        # 的内部头都被忽略，且两者都不出现在任何上游请求里。
        assert seen == ["Bearer sqlite-provider-key"]
        leaked = json.dumps(seen)
        assert "caller-user-key" not in leaked
        assert "forged-internal-key" not in leaked

    asyncio.run(scenario())


@pytest.mark.parametrize("header", SELECTION_HEADERS)
def test_internal_entry_rejects_client_selection_headers(tmp_path, header):
    """内部入口同样拒绝选图头：root 只能来自身份解析。"""
    async def scenario():
        app = make_identity_app(tmp_path, IdentityHarness({}))
        response = await post_internal(
            app,
            {'model': 'auto', 'messages': [{'role': 'user', 'content': '你好'}]},
            headers={'x-routepilot-authorization': ROOT_AUTHORIZATION,
                     header: "2" if header != "x-sr-token-name" else "x"},
        )
        assert response.status_code == 400
        assert response.json() == {'error': {'message': 'token_header_not_allowed'}}

    asyncio.run(scenario())


def test_internal_entry_never_uses_the_channel_authorization(tmp_path):
    """只有渠道自己的 Authorization 时不得回退：走默认图、零 token-factory 调用。"""
    async def scenario():
        har = IdentityHarness({'q': choice(fast=0.9, strong=0.1)})
        app = make_identity_app(tmp_path, har)
        response = await post_internal(
            app,
            {'model': 'auto', 'messages': [{'role': 'user', 'content': '你好'}]},
            headers={'authorization': CHANNEL_AUTHORIZATION},
        )

        assert response.status_code == 200, response.text
        assert response.headers['x-sr-tree-id'] == 'main'
        assert har.catalog_requests == 0 and har.key_requests == []
        assert last_event(app)['request']['token_id'] is None

    asyncio.run(scenario())


def test_internal_entry_resolves_a_main_key_to_the_bound_root_graph(tmp_path):
    """自定义头里的主 KEY → root 2 → 选到 2 绑定的 finance 图。"""
    async def scenario():
        har = IdentityHarness({'q': choice(fast=0.9, strong=0.1)})
        app = make_identity_app(tmp_path, har)
        response = await post_internal(
            app,
            {'model': 'auto', 'messages': [{'role': 'user', 'content': '你好'}]},
            headers={'x-routepilot-authorization': ROOT_AUTHORIZATION},
        )

        assert response.status_code == 200, response.text
        assert response.headers['x-sr-tree-id'] == 'finance'
        assert response.headers['x-sr-graph-selection'] == 'token'
        event = last_event(app)
        assert event['request']['token_id'] == ROOT_TOKEN_ID
        assert event['request']['token_name'] == 'routepilot-jev'

    asyncio.run(scenario())


def test_internal_entry_resolves_a_child_key_to_the_parent_root_graph(tmp_path):
    """子 KEY(7) 命中 → root 取 parent_id=2 → 同一张 finance 图。"""
    async def scenario():
        har = IdentityHarness({'q': choice(fast=0.9, strong=0.1)})
        app = make_identity_app(tmp_path, har)
        response = await post_internal(
            app,
            {'model': 'auto', 'messages': [{'role': 'user', 'content': '你好'}]},
            headers={'x-routepilot-authorization': CHILD_AUTHORIZATION},
        )

        assert response.status_code == 200, response.text
        assert response.headers['x-sr-tree-id'] == 'finance'
        event = last_event(app)
        assert event['request']['token_id'] == ROOT_TOKEN_ID
        assert event['request']['token_name'] == 'routepilot-jev'

    asyncio.run(scenario())


def test_internal_entry_unbound_key_uses_the_default_graph(tmp_path):
    async def scenario():
        har = IdentityHarness({'q': choice(fast=0.9, strong=0.1)})
        app = make_identity_app(tmp_path, har)
        response = await post_internal(
            app,
            {'model': 'auto', 'messages': [{'role': 'user', 'content': '你好'}]},
            headers={'x-routepilot-authorization': UNBOUND_AUTHORIZATION},
        )

        assert response.status_code == 200, response.text
        assert response.headers['x-sr-tree-id'] == 'main'
        assert last_event(app)['request']['token_id'] is None

    asyncio.run(scenario())


def test_execution_breaker_scope_isolates_main_from_finance(tmp_path):
    """Console 的执行熔断按图作用域隔离：main 的键不阻断 finance 图。

    执行熔断只属于外围；main 的键打开后 Console 只把该图选中的模型排除，
    内核不共享任何熔断状态。
    """
    async def scenario():
        har = IdentityHarness({})
        app = make_identity_app(tmp_path, har)
        # 默认图与 root 2 绑定的图使用同一 safe 逻辑模型与同一运行目录。
        assert kernel_state(app).publisher.current.root_tree_ids == {
            5: 'main', ROOT_TOKEN_ID: 'finance'}

        # 只打开 main 图的运行键：finance 图的同名模型不受影响。
        main_key = runtime_model_key(MAIN_SCOPE, 'safe')
        for _ in range(app.state.breaker.threshold):
            app.state.breaker.failure(main_key)
        assert app.state.breaker.is_open(main_key) is True
        # 裸键属于固定模型直连，不能被 Auto 污染。
        assert app.state.breaker.is_open('safe') is False

        default = await post(app, payload())
        assert default.status_code == 503
        assert default.json()['error']['message'] == 'no_available_backend'
        # main 的模型被排除后内核没有候选：没有任何上游执行。
        assert kernel_state(app).balancer.inflight("safe", scope=MAIN_SCOPE) == 0

        finance_response = await post_internal(
            app, {**payload(), 'model': 'auto'},
            headers={'x-routepilot-authorization': ROOT_AUTHORIZATION})
        assert finance_response.status_code == 200, finance_response.text
        assert finance_response.headers['x-sr-tree-id'] == 'finance'

    asyncio.run(scenario())


def test_decode_token_id_accepts_positive_integers():
    assert decode_token_id(None) is None
    assert decode_token_id('') is None
    assert decode_token_id('2') == 2
    assert decode_token_id('42') == 42
    assert decode_token_id('2147483647') == 2 ** 31 - 1


@pytest.mark.parametrize('raw', [
    '+2', '-2', '2.0', '0', 'abc', '  ', '2a', '2147483648', '9' * 11,
])
def test_decode_token_id_rejects_malformed_values(raw):
    with pytest.raises(ValueError, match='invalid_token_id'):
        decode_token_id(raw)


def test_decode_token_name_is_display_only_and_never_raises():
    assert decode_token_name(None) == ''
    assert decode_token_name('') == ''
    assert decode_token_name(encode_token_name(' 国网 ')) == '国网'
    # 展示字段：非法编码/控制字符折叠为空，超长截断，绝不阻断请求。
    assert decode_token_name('%zz') == ''
    assert decode_token_name('%E4') == ''
    assert decode_token_name('a%01b') == ''
    assert len(decode_token_name('x' * 1000)) == 256
