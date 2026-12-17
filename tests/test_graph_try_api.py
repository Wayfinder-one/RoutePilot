"""`POST /admin/try`：完整 graph envelope 草稿试算（spec §4.3，Task 7）。

覆盖 root 优先 envelope 合并矩阵、root-only 默认值、draft 标记、三类 answers 的
序列化、complete outcome（candidates/waves/selection_reason/fallback_reason）、
503 语义，以及草稿试算的副作用不变量（不落库、不发布 snapshot、不写
affinity/inflight、不读已存 root）。

请求必须带 ``tree_id`` 或 ``root``：两者都不带 → 422 ``try needs root or
tree_id``；``root_token_id`` 不是 try 字段（DTO 未知字段一律拒绝）。
"""
from __future__ import annotations

import copy
import json

import httpx
import pytest
from fastapi.testclient import TestClient

from router.jev.window import MIN_INPUT_TOKENS, estimate_tokens
from router.routing.graph.evaluator import GraphEvaluator
from router.routing.scheduling import ModelScheduler
from router.routing.service import RoutingService
from router.store.db import connect
from router.store.repositories import TimePeriodRepo
from router.store.routing_trees import RoutingTreeRepo
from router.upstream.runtime_keys import tree_scope
from tests.routing_fixtures import (
    admin_session,
    kernel_state,
    split_app_for,
    graph_dict,
    huge_chain_graph,
    runtime_dict,
    test_settings,
)


_DISPLAY_FIELDS = {"phase", "label", "cell", "summary", "facts", "tone", "kind_label"}


def _machine_event(event):
    return {key: value for key, value in event.items() if key not in _DISPLAY_FIELDS}
from tests.test_graph_evaluator import (
    POWER_GRAPH,
    SCENARIO_BY_ID,
    SCENARIO_DATA,
    FakeJev,
    RecordingAffinity,
    RecordingBalancer,
    run_scenario,
)

MODELS = ("qwen3-8b", "qwen3-32b", "deepseek-v3")


def handler(request: httpx.Request) -> httpx.Response:
    return httpx.Response(200, json={"answers": {}, "usage": {}})


@pytest.fixture
def app(tmp_path):
    # 外围代理 + 进程内内核：/admin/try 与图管理都由内核执行，JEV 调用走 mock handler。
    return split_app_for(
        tmp_path,
        transport=httpx.MockTransport(handler),
        kernel_transport=httpx.MockTransport(handler),
    )


@pytest.fixture
def client(app):
    c = TestClient(app)
    # 合并后的外围保留开源账号门（spec §4.3.4/§8）：/admin/try 等管理面需要会话。
    admin_session(c)
    return c


# ── graph fixtures ─────────────────────────────────────────────────────

def three_answer_graph() -> dict:
    """一个波次内同时触发 choice / noul / score 三类问题与三个候选 target。"""
    return {
        "id": "root", "type": "graph",
        "nodes": [
            {"id": "start", "type": "start"},
            {"id": "q-choice", "type": "question", "question_type": "choice",
             "instructions": "选择能力",
             "options": [
                 {"key": "easy", "label": "轻量模型", "capability": "简单请求"},
                 {"key": "strong", "label": "增强模型", "capability": "复杂请求"},
             ]},
            {"id": "q-noul", "type": "question", "question_type": "noul",
             "instructions": "是否需要电力知识？"},
            {"id": "q-score", "type": "question", "question_type": "score",
             "instructions": "难度评分", "criteria": [1, 10]},
            {"id": "t-choice", "type": "target", "priority": 4, "title": "轻量目标",
             "models": [{"model": "qwen3-8b", "reasoning": None}]},
            {"id": "t-noul", "type": "target", "priority": 3,
             "models": [{"model": "qwen3-32b", "reasoning": None}]},
            {"id": "t-score", "type": "target", "priority": 2,
             "models": [{"model": "deepseek-v3", "reasoning": None}]},
            {"id": "safe", "type": "target", "priority": 1,
             "models": [{"model": "qwen3-8b", "reasoning": None}]},
        ],
        "edges": [
            {"id": "e-start-choice", "source": "start", "source_port": "out",
             "target": "q-choice", "target_port": "in_1", "condition": None},
            {"id": "e-start-noul", "source": "start", "source_port": "out",
             "target": "q-noul", "target_port": "in_1", "condition": None},
            {"id": "e-start-score", "source": "start", "source_port": "out",
             "target": "q-score", "target_port": "in_1", "condition": None},
            {"id": "e-choice-target", "source": "q-choice", "source_port": "selected.strong",
             "target": "t-choice", "target_port": "in_1", "condition": None},
            {"id": "e-noul-target", "source": "q-noul", "source_port": "yes",
             "target": "t-noul", "target_port": "in_1", "condition": {"op": "gt", "value": 0.5}},
            {"id": "e-score-target", "source": "q-score", "source_port": "value",
             "target": "t-score", "target_port": "in_1", "condition": {"op": "gte", "value": 5}},
        ],
        "error_fallback": "safe",
    }


THREE_ANSWERS = {
    "answers": {
        "q-choice": {"probs": {"easy": 0.15, "strong": 0.85}},
        "q-noul": {"yes": 0.9},
        "q-score": {"value": 7.5},
    },
}


class CapturingService:
    """记录每次 route 的 snapshot（合并结果），其余委托真实组合根。"""

    def __init__(self, inner):
        self.inner = inner
        self.snapshots = []
        self.calls = 0

    async def route(self, snapshot, request, *, now=None, dry_run=False, trace_sink=None):
        self.calls += 1
        self.snapshots.append(snapshot)
        return await self.inner.route(
            snapshot, request, now=now, dry_run=dry_run, trace_sink=trace_sink,
        )


def catalog_runtime(app):
    """草稿运行字段：测试模型集 + 外围目录（provider/时段）+ 内核托管 JEV 目录。

    JEV 已不在 core.json：服务行来自内核的 ``jev-services.json``，按 ``jev.id``
    投影成 v7 快照（``token_id`` 不进入画布）。
    """
    runtime = models_runtime(*MODELS)
    catalog = app.state.catalog
    if catalog.providers:
        runtime["backends"]["providers"] = [dict(item) for item in catalog.providers]
    services = kernel_state(app).jev_catalog.load().services
    if services:
        service = services[0]
        runtime["jev"] = service.graph_service().snapshot_dict()
        runtime["jev_window"] = {
            "input_tokens": service.input_tokens,
            "context_tokens": service.context_tokens,
        }
    if catalog.time_periods:
        runtime["time_periods"] = catalog.period_dicts()
    return runtime


def models_runtime(*model_ids):
    runtime = runtime_dict()
    runtime["backends"]["models"] = [
        {"id": model_id, "upstream": model_id, "provider": "local", "profile": {}}
        for model_id in model_ids
    ]
    return runtime


def root_payload(app, root, *, text="你好", **extra):
    """root-only 草稿必须携带完整运行字段（不再从数据库生成隐式快照）。"""
    return {**catalog_runtime(app), "root": root, "text": text,
            "request_facts": {"has_tool_history": False}, **extra}


def install_engine(app, scenario=None):
    jev = FakeJev(THREE_ANSWERS if scenario is None else scenario)
    affinity = RecordingAffinity()
    balancer = RecordingBalancer()
    kernel_state(app).affinity = affinity
    kernel_state(app).balancer = balancer
    kernel_state(app).routing_service = CapturingService(
        RoutingService(GraphEvaluator(jev), ModelScheduler(affinity, balancer)),
    )
    return kernel_state(app).routing_service, jev, balancer, affinity


def row_counts(app) -> dict:
    """已存画布文件字节：草稿试算不得落盘或改写任何文档（无数据库可写）。"""
    repo = kernel_state(app).graph_repo
    return {
        path.name: path.read_bytes()
        for path in sorted(repo.graphs.glob("*.json"))
    }


def create_stored_tree(client, *, root=None, tree_id="main", timezone="Asia/Shanghai",
                       sticky=None, name="测试图"):
    """创建已存画布：保存现在执行画布自身完整校验，运行目录必须覆盖 root 的模型。"""
    resolved_root = graph_dict() if root is None else root
    runtime = models_runtime(*MODELS)
    known = set(MODELS)
    for node in resolved_root.get("nodes") or ():
        if not isinstance(node, dict) or node.get("type") != "target":
            continue
        for slot in node.get("models") or ():
            model_id = slot.get("model") if isinstance(slot, dict) else slot
            if isinstance(model_id, str) and model_id not in known:
                known.add(model_id)
                runtime["backends"]["models"].append({
                    "id": model_id, "upstream": model_id,
                    "provider": "local", "profile": {},
                })
    response = client.post("/admin/trees", json={
        "id": tree_id,
        "name": name,
        "root": resolved_root,
        "timezone": timezone,
        "sticky": sticky or {"enabled": True, "ttl_seconds": 1800},
        **runtime,
    })
    assert response.status_code == 201, response.text
    return response.json()["tree"]


def portable_graph(model="fast"):
    return {
        "id": "root", "type": "graph",
        "nodes": [
            {"id": "start", "type": "start"},
            {"id": "target", "type": "target", "priority": 1,
             "models": [{"model": model, "reasoning": None}]},
        ],
        "edges": [{
            "id": "e-start-target", "source": "start", "source_port": "out",
            "target": "target", "target_port": "in_1", "condition": None,
        }],
        "error_fallback": "target",
    }


def portable_envelope(tree_id="portable", *, root_token_id=5):
    return {
        "id": tree_id,
        "name": "便携配置",
        "root_token_id": root_token_id,
        "root": portable_graph(),
        "timezone": "Asia/Shanghai",
        "sticky": {"enabled": False, "ttl_seconds": 1800},
        **runtime_dict(),
    }


def test_create_tree_roundtrips_embedded_runtime_without_keys(client, app):
    response = client.post("/admin/trees", json=portable_envelope())

    assert response.status_code == 201, response.text
    tree = response.json()["tree"]
    assert tree["backends"]["models"][0]["upstream"] == "json-upstream"
    assert tree["jev"]["model"] == "json-jev"
    assert "api_key" not in json.dumps(tree)
    stored = kernel_state(app).graph_repo.get("portable")
    assert stored.runtime is not None
    assert stored.runtime.backends.models[0]["upstream"] == "json-upstream"


def test_create_without_runtime_fields_is_rejected(client):
    payload = portable_envelope("legacy")
    for field in runtime_dict():
        payload.pop(field)
    payload["root"] = portable_graph("qwen3-8b")

    response = client.post("/admin/trees", json=payload)

    assert response.status_code == 422, response.text
    assert response.json()["detail"][0]["code"] == "graph_parse_error"
    assert "runtime fields must appear together" in response.text
    assert client.get("/admin/trees/legacy").status_code == 404


def test_partial_runtime_create_returns_graph_parse_error(client):
    payload = portable_envelope("partial")
    for field in ("jev", "jev_window", "time_periods"):
        payload.pop(field)

    response = client.post("/admin/trees", json=payload)

    assert response.status_code == 422
    assert "graph_parse_error" in response.text


def test_try_uses_embedded_runtime_for_unsaved_draft(client, app):
    engine, _jev, _balancer, _affinity = install_engine(app)
    payload = portable_envelope()
    payload.pop("id")
    payload.pop("name")
    # 草稿 envelope 不含主 KEY 绑定：root_token_id 不是 try 字段（extra="forbid"）。
    payload.pop("root_token_id")

    response = client.post("/admin/try", json={
        **payload, "text": "你好", "session_id": "",
        "request_facts": {"has_tool_history": False},
    })

    assert response.status_code == 200, response.text
    snapshot = engine.snapshots[-1]
    assert snapshot.backends["fast"].url == "http://json-only.test/v1/chat/completions"
    assert snapshot.capabilities == {"fast": "来自 JSON 的能力"}
    assert snapshot.jev.model == "json-jev"


def test_try_without_runtime_inherits_stored_tree(client, app):
    created = client.post("/admin/trees", json=portable_envelope())
    assert created.status_code == 201, created.text
    engine, _jev, _balancer, _affinity = install_engine(app)

    response = client.post("/admin/try", json={
        "tree_id": "portable", "text": "你好",
        "request_facts": {"has_tool_history": False}})

    assert response.status_code == 200, response.text
    assert engine.snapshots[-1].jev.model == "json-jev"
    assert engine.snapshots[-1].backends["fast"].upstream_name == "json-upstream"


def test_root_only_try_without_runtime_fields_is_422(client, app):
    """无 tree_id 且无完整运行字段的草稿检查绝不回退数据库生成隐式快照。"""
    created = client.post("/admin/trees", json=portable_envelope())
    assert created.status_code == 201, created.text
    assert client.post("/admin/trees/portable/enable").status_code == 200
    engine, _jev, _balancer, _affinity = install_engine(app)

    response = client.post("/admin/try", json={"root": portable_graph(), "text": "你好"})

    assert response.status_code == 422, response.text
    assert response.json()["detail"][0]["code"] == "graph_parse_error"
    assert "runtime fields must appear together" in response.text
    assert engine.calls == 0


def test_root_only_try_accepts_a_full_self_contained_envelope(client, app):
    engine, _jev, _balancer, _affinity = install_engine(app)
    payload = portable_envelope()
    payload.pop("id")
    payload.pop("name")
    payload.pop("root_token_id")

    response = client.post("/admin/try", json={
        **payload, "root": portable_graph(), "text": "你好",
        "request_facts": {"has_tool_history": False}})

    assert response.status_code == 200, response.text
    assert engine.snapshots[-1].jev.model == "json-jev"
    assert engine.snapshots[-1].capabilities == {"fast": "来自 JSON 的能力"}


# ── 真实 core.json：catalog_runtime() 的三条投影分支 ─────────────────────

def _catalog_file(tmp_path) -> str:
    """core.json：providers + time_periods（JEV 目录已迁到内核的 jev-services.json）。"""
    path = tmp_path / "core.json"
    path.write_text(json.dumps({
        "providers": [{
            "name": "local", "base_url": "http://catalog.test/v1",
            "key_env": "CATALOG_PROVIDER_KEY", "reasoning_format": "openai",
        }],
        "time_periods": [
            {"name": "白天", "days": [0, 1, 2, 3, 4], "start": "09:00", "end": "18:00"},
        ],
    }, ensure_ascii=False), encoding="utf-8")
    return str(path)


@pytest.fixture
def catalog_app(tmp_path):
    """外围 + core.json：``catalog_runtime()`` 的 provider/JEV/时段分支都生效。"""
    settings = test_settings(tmp_path, config_path=_catalog_file(tmp_path))
    return split_app_for(
        tmp_path, settings=settings,
        transport=httpx.MockTransport(handler),
        kernel_transport=httpx.MockTransport(handler),
    )


def _scenario_catalog_file(tmp_path) -> str:
    """场景目录 core.json：graph_power 的生效时段（JEV 目录在 jev-services.json）。"""
    path = tmp_path / "scenario-core.json"
    path.write_text(json.dumps({
        "time_periods": SCENARIO_DATA["periods"],
    }, ensure_ascii=False), encoding="utf-8")
    return str(path)


@pytest.fixture
def scenario_app(tmp_path):
    """外围 + 场景 core.json：目录携带 default 服务与场景生效时段。"""
    settings = test_settings(tmp_path, config_path=_scenario_catalog_file(tmp_path))
    app = split_app_for(
        tmp_path, settings=settings,
        transport=httpx.MockTransport(handler),
        kernel_transport=httpx.MockTransport(handler),
    )
    # 开源保留（spec §4.3.2）：/admin/time-periods 管理面读 SQLite。把场景生效
    # 时段同时写进 SQLite，管理视图与 core.json 目录投影（try 快照用）保持一致。
    conn = connect(settings.db_path)
    try:
        TimePeriodRepo(conn).save(SCENARIO_DATA["periods"])
    finally:
        conn.close()
    return app


def test_catalog_runtime_projects_the_global_json_catalog(catalog_app):
    """真实 core.json → 草稿运行字段：provider/时段来自外围目录，JEV 来自内核目录。"""
    runtime = catalog_runtime(catalog_app)
    assert runtime["backends"]["providers"] == [{
        "name": "local", "base_url": "http://catalog.test/v1",
        "key_env": "CATALOG_PROVIDER_KEY", "reasoning_format": "openai",
    }]
    jev = runtime["jev"]
    assert jev["id"] == "default"
    assert jev["key_env"] == ""
    assert "token_id" not in jev
    assert runtime["jev_window"] == {"input_tokens": 1024, "context_tokens": 4096}
    assert runtime["time_periods"] == [{
        "name": "白天", "days": [0, 1, 2, 3, 4],
        "start": "09:00", "end": "18:00"}]


def test_try_root_draft_builds_snapshot_from_the_catalog_projection(catalog_app):
    """root-only 试算的快照使用目录投影的 provider/JEV/窗口/时段。"""
    engine, *_rest = install_engine(catalog_app)
    client = TestClient(catalog_app)
    admin_session(client)

    response = client.post(
        "/admin/try", json=root_payload(catalog_app, three_answer_graph()))

    assert response.status_code == 200, response.text
    snapshot = engine.snapshots[-1]
    assert snapshot.backends["qwen3-8b"].url == \
        "http://catalog.test/v1/chat/completions"
    assert (snapshot.jev.base_url, snapshot.jev.model) == (
        "http://jev.test", "NeoHorse-Jev-4B")
    # Key 由内核按托管目录的 token_id 解析（试算不落盘、也不发无 Key 请求）。
    assert snapshot.jev.api_key == "test-jev-key"
    assert (snapshot.jev_input_tokens, snapshot.jev_context_tokens) == (1024, 4096)
    assert [period.name for period in snapshot.time_periods] == ["白天"]


def test_try_rejects_root_token_id_as_unknown_field(client):
    """root_token_id 已从 TryIn 删除：extra="forbid" 下作为未知字段拒绝。

    DTO 校验先于 handler：tree_id 不存在也无妨，404 不会被触达。"""
    response = client.post('/admin/try', json={
        'tree_id': 'main', 'root_token_id': 2, 'text': '你好'})

    assert response.status_code == 422, response.text
    assert 'root_token_id' in response.text


# ── 副作用不变量 ───────────────────────────────────────────────────────

def test_root_draft_is_side_effect_free_and_marks_draft(client, app):
    engine, _jev, balancer, affinity = install_engine(app)
    before_snapshot = kernel_state(app).publisher.current
    before_revision = before_snapshot.snapshot_revision
    before_counts = row_counts(app)

    response = client.post("/admin/try", json=root_payload(
        app, three_answer_graph(), text="抢修工单", session_id="try-session",
        sticky={"enabled": True, "ttl_seconds": 1800},
    ))

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["draft"] is True
    assert body["tree_id"] == "draft"
    assert body["outcome"]["target_id"] == "t-choice"
    assert engine.calls == 1

    # 不发布 snapshot（对象与 revision 都不变）
    assert kernel_state(app).publisher.current is before_snapshot
    assert kernel_state(app).publisher.current.snapshot_revision == before_revision
    # 不落库
    assert row_counts(app) == before_counts
    # 不写粘性：只读 affinity（dry-run touch=False），绝不 put
    assert len(affinity) == 0
    assert affinity.puts == []
    assert affinity.gets and all(item["touch"] is False for item in affinity.gets)
    # dry-run 不计 inflight（root-only 草稿图的 tree.id 是 "draft"）
    assert balancer.calls and all(item["dry_run"] is True for item in balancer.calls)
    assert all(item["scope"] == tree_scope("draft") for item in balancer.calls)
    assert all(balancer.inflight(model, scope=tree_scope("draft")) == 0 for model in MODELS)


def test_root_only_defaults_and_does_not_read_stored_trees(client, app, monkeypatch):
    engine, _jev, _balancer, _affinity = install_engine(app)

    def forbidden(self, tree_id):
        raise AssertionError("root-only try must not read stored routing trees")

    monkeypatch.setattr(RoutingTreeRepo, "get", forbidden)

    response = client.post("/admin/try", json=root_payload(app, three_answer_graph()))

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["draft"] is True
    assert body["tree_id"] == "draft"
    draft = engine.snapshots[0].tree
    assert draft.id == "draft"
    assert draft.name == ""
    assert draft.timezone == "Asia/Shanghai"
    assert draft.sticky.enabled is False
    assert draft.sticky.ttl_seconds == 1800


def test_try_uses_draft_jev_window_without_publishing(client, app, monkeypatch):
    engine, jev, _balancer, _affinity = install_engine(app)
    published_before = kernel_state(app).publisher.current.snapshot_revision
    payload = root_payload(app, three_answer_graph())
    payload["jev_window"] = {
        "input_tokens": MIN_INPUT_TOKENS, "context_tokens": 4096,
    }

    long_text = "国网营销数字化改造项目背景。" * 500
    response = client.post("/admin/try", json={**payload, "text": long_text})

    assert response.status_code == 200, response.text
    window = next(event for event in response.json()["trace"] if event["event"] == "window")
    assert window["truncated"] is True
    assert window["tokens_after"] <= MIN_INPUT_TOKENS
    assert window["tokens_before"] > MIN_INPUT_TOKENS
    assert estimate_tokens(jev.calls[0]["text"]) <= MIN_INPUT_TOKENS
    assert kernel_state(app).publisher.current.snapshot_revision == published_before


# ── envelope 合并矩阵 ─────────────────────────────────────────────────

@pytest.mark.parametrize(
    ("fragment", "expected_timezone", "expected_sticky"),
    [
        ({}, "Asia/Shanghai", {"enabled": True, "ttl_seconds": 1800}),
        ({"timezone": "UTC"}, "UTC", {"enabled": True, "ttl_seconds": 1800}),
        ({"sticky": {"enabled": False, "ttl_seconds": 60}}, "Asia/Shanghai",
         {"enabled": False, "ttl_seconds": 60}),
        ({"timezone": "UTC", "sticky": {"enabled": False, "ttl_seconds": 60}}, "UTC",
         {"enabled": False, "ttl_seconds": 60}),
    ],
)
def test_envelope_explicit_fields_override_and_missing_fields_inherit(
    client, app, fragment, expected_timezone, expected_sticky,
):
    engine, _jev, _balancer, _affinity = install_engine(app)
    create_stored_tree(client)

    response = client.post("/admin/try", json={
        "root": three_answer_graph(),
        "tree_id": "main",
        "text": "抢修",
        "request_facts": {"has_tool_history": False},
        **fragment,
    })

    assert response.status_code == 200, response.text
    body = response.json()
    draft = engine.snapshots[0].tree
    assert draft.id == "main"
    assert draft.name == "测试图"
    assert draft.timezone == expected_timezone
    assert {"enabled": draft.sticky.enabled, "ttl_seconds": draft.sticky.ttl_seconds} == expected_sticky
    # root 覆盖已存图：不继承已存 root
    assert {node.id for node in draft.root.nodes} == {
        "start", "q-choice", "q-noul", "q-score",
        "t-choice", "t-noul", "t-score", "safe",
    }
    assert body["draft"] is True
    assert body["trace"][0]["timezone"] == expected_timezone


def test_tree_id_only_uses_stored_envelope_and_is_not_draft(client, app):
    engine, _jev, balancer, affinity = install_engine(app)
    create_stored_tree(
        client, root=three_answer_graph(), timezone="UTC",
        sticky={"enabled": True, "ttl_seconds": 1800},
    )

    response = client.post("/admin/try", json={
        "tree_id": "main", "text": "抢修", "session_id": "tree-session",
        "request_facts": {"has_tool_history": False},
    })

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["draft"] is False
    assert body["tree_id"] == "main"
    stored = client.get("/admin/trees/main").json()["tree"]
    assert body["runtime"] == {
        field: stored[field]
        for field in ("backends", "jev", "jev_window", "time_periods")
    }
    assert body["outcome"]["target_id"] == "t-choice"
    draft = engine.snapshots[0].tree
    assert draft.id == "main"
    assert draft.timezone == "UTC"
    assert draft.sticky.enabled is True
    # dry-run：即使 sticky enabled + session_id 也不写粘性、不计 inflight
    assert affinity.puts == []
    assert len(affinity) == 0
    assert all(item["dry_run"] is True for item in balancer.calls)
    # /admin/try 不发布路由集：存储画布仍是草稿，启用集合保持为空。
    assert kernel_state(app).publisher.current.snapshots == {}


def test_try_unknown_tree_id_is_404_and_skips_engine(client, app):
    engine, *_rest = install_engine(app)
    response = client.post("/admin/try", json={"tree_id": "nope", "text": "你好"})
    assert response.status_code == 404
    assert engine.calls == 0


# ── 响应序列化 ─────────────────────────────────────────────────────────

def test_try_serializes_all_answer_types_and_complete_outcome(client, app):
    _engine, _jev, _balancer, _affinity = install_engine(app)

    response = client.post("/admin/try", json=root_payload(app, three_answer_graph(), text="抢修工单"))

    assert response.status_code == 200, response.text
    body = response.json()
    answers = body["answers"]
    assert set(answers) == {"q-choice", "q-noul", "q-score"}

    choice = answers["q-choice"]
    assert set(choice) == {"probabilities", "ranking", "p_top", "margin", "usage", "duration_ms"}
    assert choice["probabilities"] == {"easy": 0.15, "strong": 0.85}
    assert choice["ranking"] == ["strong", "easy"]
    assert choice["p_top"] == pytest.approx(0.85)
    assert choice["margin"] == pytest.approx(0.7)
    assert choice["usage"] == {"input_tokens": 20}
    assert choice["duration_ms"] == 12.0

    noul = answers["q-noul"]
    assert set(noul) == {"yes", "no", "usage", "duration_ms"}
    assert noul["yes"] == pytest.approx(0.9)
    assert noul["no"] == pytest.approx(0.1)
    assert noul["usage"] == {"input_tokens": 20}
    assert noul["duration_ms"] == 12.0

    score = answers["q-score"]
    assert set(score) == {"value", "usage", "duration_ms"}
    assert score["value"] == 7.5
    assert score["usage"] == {"input_tokens": 20}
    assert score["duration_ms"] == 12.0

    outcome = body["outcome"]
    assert outcome["type"] == "hit"
    assert outcome["target_id"] == "t-choice"
    assert outcome["model"] == "qwen3-8b"
    assert outcome["policy_path"] == "t-choice"
    assert outcome["selection_reason"] == "target"
    assert outcome["fallback_reason"] is None
    assert outcome["candidates"] == [
        {"target_id": "t-choice", "priority": 4, "via_node": "q-choice", "via_port": "in_1", "wave": 1},
        {"target_id": "t-noul", "priority": 3, "via_node": "q-noul", "via_port": "in_1", "wave": 1},
        {"target_id": "t-score", "priority": 2, "via_node": "q-score", "via_port": "in_1", "wave": 1},
    ]
    assert outcome["waves"] == [{
        "wave": 1,
        "questions": ["q-choice", "q-noul", "q-score"],
        "duration_ms": 12.0,
        "failed": False,
        "error": None,
    }]
    assert _machine_event(body["trace"][-1]) == {
        "event": "scheduled", "model": "qwen3-8b", "reason": "target", "dry_run": True,
    }
    assert body["draft"] is True
    assert isinstance(body["warnings"], list)
    assert all(set(issue) == {"code", "zh", "en", "node_id", "edge_id", "port",
                              "level", "params"}
               for issue in body["warnings"])


def test_try_fixed_peak_scenario_matches_engine(scenario_app):
    app = scenario_app
    client = TestClient(app)
    admin_session(client)
    # 托管目录（jev-services.json）与场景时段：确认目录投影。
    services = client.get("/admin/jev").json()["services"]
    assert [service["id"] for service in services] == ["default", "json-jev-service"]
    assert all("token_id" in service and "key_env" not in service
               for service in services)
    assert client.get("/admin/time-periods").json()["periods"] == SCENARIO_DATA["periods"]
    install_engine(app, SCENARIO_BY_ID["s3"])
    scenario = SCENARIO_BY_ID["s3"]

    runtime = catalog_runtime(app)
    response = client.post("/admin/try", json={
        **runtime,
        "root": copy.deepcopy(POWER_GRAPH),
        "text": scenario["text"],
        "now": scenario["now"],
        "request_facts": {"has_tool_history": False},
    })

    assert response.status_code == 200, response.text
    body = response.json()
    expected = scenario["expected"]
    assert body["draft"] is True
    assert body["outcome"]["target_id"] == expected["final"] == "deep-target"
    assert len(body["outcome"]["candidates"]) == expected["candidates"] == 2
    assert len(body["outcome"]["waves"]) == expected["waves"] == 2
    assert body["outcome"]["selection_reason"] == "target"
    assert body["outcome"]["fallback_reason"] is None
    assert _machine_event(body["trace"][0]) == {
        "event": "time", "active_periods": ["peak"], "timezone": "Asia/Shanghai",
    }
    # 真实时段条件参与计算：time 与 condition 事件都归入「时段判断」阶段。
    assert body["trace"][0]["phase"] == "period"
    assert body["trace"][0]["label"] == {"zh": "时段判断", "en": "Time period"}
    assert body["trace"][-1]["event"] == "scheduled"
    assert body["trace"][-1]["dry_run"] is True
    # 启用级校验只作为 warnings 返回：未登记模型不阻塞试算
    assert any(issue["code"] == "unknown_model" for issue in body["warnings"])

    reference, *_rest = run_scenario("s3")
    assert body["outcome"]["target_id"] == reference.target.id
    assert [item["target_id"] for item in body["outcome"]["candidates"]] == [
        candidate.target_id for candidate in reference.candidates
    ]
    assert body["outcome"]["waves"][-1]["questions"] == list(reference.waves[-1].questions)


def test_try_without_period_condition_keeps_time_event_initial(scenario_app):
    """部署有生效时段，但草稿图从不判断时段：time 事件必须留在「初始计算」。"""
    app = scenario_app
    client = TestClient(app)
    admin_session(client)
    install_engine(app)

    response = client.post("/admin/try", json=root_payload(app, three_answer_graph()))

    assert response.status_code == 200, response.text
    body = response.json()
    assert _machine_event(body["trace"][0])["event"] == "time"
    assert body["trace"][0]["phase"] == "initial"
    assert body["trace"][0]["label"] == {"zh": "初始计算", "en": "Initial evaluation"}
    # 没有任何 condition/source=periods 事件。
    assert not [
        event for event in body["trace"]
        if event["event"] == "condition" and event["source"] == "periods"
    ]


# ── 422 / 503 ─────────────────────────────────────────────────────────

ISSUE_KEYS = {"code", "zh", "en", "node_id", "edge_id", "port", "level",
              "params"}


def test_try_parse_error_is_issue_array_and_skips_engine(client, app):
    engine, *_rest = install_engine(app)
    # root-only 草稿必须带完整运行字段：否则先在「四字段成组」处 422，坏节点从未被
    # 解析。这里断言坏节点的具体解析 detail，证明进入的是图解析路径。
    response = client.post("/admin/try", json=root_payload(app, {
        "id": "root", "type": "graph",
        "nodes": [{"id": "n", "type": "bogus"}], "edges": [],
    }, text="你好"))
    assert response.status_code == 422, response.text
    detail = response.json()["detail"]
    assert isinstance(detail, list) and detail
    issue = detail[0]
    assert set(issue) == ISSUE_KEYS
    assert issue["code"] == "graph_parse_error"
    assert issue["level"] == "hard"
    assert issue["zh"] and issue["en"]
    assert "unknown node type 'bogus'" in issue["zh"]
    assert "runtime fields must appear together" not in issue["zh"]
    assert engine.calls == 0


def test_try_structure_errors_are_issue_arrays_with_locators(client, app):
    engine, *_rest = install_engine(app)
    root = three_answer_graph()
    root["nodes"].append({"id": "start-2", "type": "start"})
    response = client.post("/admin/try", json=root_payload(app, root))
    assert response.status_code == 422, response.text
    detail = response.json()["detail"]
    assert isinstance(detail, list)
    assert any(issue["code"] == "start_count" for issue in detail)
    assert all(set(issue) == ISSUE_KEYS for issue in detail)
    assert engine.calls == 0

    broken = {
        "id": "root", "type": "graph",
        "nodes": [
            {"id": "start", "type": "start"},
            {"id": "safe", "type": "target", "priority": 1,
             "models": [{"model": "qwen3-8b", "reasoning": None}]},
        ],
        "edges": [
            {"id": "e-ghost", "source": "start", "source_port": "out",
             "target": "ghost", "target_port": "in_1", "condition": None},
        ],
        "error_fallback": "safe",
    }
    response = client.post("/admin/try", json=root_payload(app, broken))
    assert response.status_code == 422, response.text
    issue = next(item for item in response.json()["detail"]
                 if item["code"] == "edge_endpoint_missing")
    assert issue["node_id"] == "ghost"
    assert issue["edge_id"] == "e-ghost"
    assert issue["port"] == "in_1"
    assert engine.calls == 0


def test_try_huge_chain_returns_422_limit_issue_not_500(client, app):
    """终审 Critical 回归：1200 节点链的草稿试算必须 422 + Issue 数组，绝不 500。"""
    engine, *_rest = install_engine(app)
    response = client.post("/admin/try", json=root_payload(app, huge_chain_graph()))
    assert response.status_code == 422, response.text
    detail = response.json()["detail"]
    assert isinstance(detail, list) and detail
    assert all(set(issue) == ISSUE_KEYS for issue in detail)
    assert any(issue["code"] == "limit_exceeded" for issue in detail)
    assert engine.calls == 0


def test_try_invalid_timezone_is_422_without_entering_engine(client, app):
    engine, *_rest = install_engine(app)
    before_snapshot = kernel_state(app).publisher.current.snapshot_revision
    before_counts = row_counts(app)

    response = client.post("/admin/try", json=root_payload(
        app, three_answer_graph(), timezone="Mars/Olympus"))

    assert response.status_code == 422, response.text
    detail = response.json()["detail"]
    assert isinstance(detail, list)
    issue = next(item for item in detail if item["code"] == "invalid_timezone")
    assert set(issue) == ISSUE_KEYS
    assert engine.calls == 0
    assert kernel_state(app).publisher.current.snapshot_revision == before_snapshot
    assert row_counts(app) == before_counts


# ── 显式 null 语义（base 428a35d 回归） ────────────────────────────────

def test_try_explicit_timezone_null_is_parse_error_not_inherited(client, app):
    engine, *_rest = install_engine(app)
    create_stored_tree(client, timezone="UTC")

    response = client.post("/admin/try", json={
        "root": three_answer_graph(), "tree_id": "main", "text": "抢修", "timezone": None,
    })

    assert response.status_code == 422, response.text
    issue = response.json()["detail"][0]
    assert issue["code"] == "graph_parse_error"
    assert issue["zh"] == (
        "图解析失败：root 不符合 sr-routing-graph v7 结构（timezone must be a nonempty string）")
    assert engine.calls == 0


def test_try_explicit_sticky_null_resets_to_default_not_inherited(client, app):
    engine, *_rest = install_engine(app)
    create_stored_tree(client, sticky={"enabled": True, "ttl_seconds": 900})

    response = client.post("/admin/try", json={
        "root": three_answer_graph(), "tree_id": "main", "text": "抢修",
        "sticky": None, "request_facts": {"has_tool_history": False},
    })

    assert response.status_code == 200, response.text
    draft = engine.snapshots[0].tree
    assert draft.sticky.enabled is False
    assert draft.sticky.ttl_seconds == 1800


def test_try_without_tree_id_or_root_is_422(client, app):
    """无 tree_id/root：草稿合并的既有 guard 直接 422，不再走路由集。"""
    engine, *_rest = install_engine(app)
    response = client.post("/admin/try", json={"text": "你好"})
    assert response.status_code == 422
    assert response.json()["detail"] == "try needs root or tree_id"
    assert engine.calls == 0


def test_try_no_available_backend_is_still_503(client, app):
    engine, *_rest = install_engine(app)
    before_snapshot = kernel_state(app).publisher.current.snapshot_revision
    before_counts = row_counts(app)
    root = three_answer_graph()
    for node in root["nodes"]:
        if node["type"] == "target":
            node["models"] = []

    response = client.post("/admin/try", json=root_payload(app, root, text="抢修"))

    assert response.status_code == 503, response.text
    assert engine.calls == 1
    assert kernel_state(app).publisher.current.snapshot_revision == before_snapshot
    assert row_counts(app) == before_counts


# ── 展示层（Task 7）：/admin/try 与 /v1 共用同一 trace presenter ────────


def test_try_trace_events_carry_presentation_fields(client, app):
    _engine, _jev, _balancer, _affinity = install_engine(app)

    response = client.post("/admin/try", json=root_payload(app, three_answer_graph(), text="抢修工单"))

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["trace"]
    for event in body["trace"]:
        assert _DISPLAY_FIELDS <= set(event), event["event"]
        for field in ("label", "summary"):
            assert event[field]["zh"] and event[field]["en"]
        assert event["cell"] not in (None, "")
        assert isinstance(event["facts"], list)
        assert event["phase"]
    assert body["trace"][-1]["event"] == "scheduled"
    assert body["trace"][-1]["phase"] == "schedule"


# ── Agent 实验节点试算（Task 3：展示 是/否 + P(yes) + margin；失败不编造答案） ──

def agent_try_graph() -> dict:
    """start → q-agent；yes → t-agent，no → t-plain；safe 为兜底。"""
    return {
        "id": "root", "type": "graph",
        "nodes": [
            {"id": "start", "type": "start"},
            {"id": "q-agent", "type": "question", "question_type": "agent",
             "title": "Agent 请求判断（实验）"},
            {"id": "t-agent", "type": "target", "priority": 3,
             "models": [{"model": "qwen3-8b", "reasoning": None}]},
            {"id": "t-plain", "type": "target", "priority": 2,
             "models": [{"model": "qwen3-8b", "reasoning": None}]},
            {"id": "safe", "type": "target", "priority": 1,
             "models": [{"model": "qwen3-8b", "reasoning": None}]},
        ],
        "edges": [
            {"id": "e-start-agent", "source": "start", "source_port": "out",
             "target": "q-agent", "target_port": "in_1", "condition": None},
            {"id": "e-agent-yes", "source": "q-agent", "source_port": "yes",
             "target": "t-agent", "target_port": "in_1", "condition": None},
            {"id": "e-agent-no", "source": "q-agent", "source_port": "no",
             "target": "t-plain", "target_port": "in_1", "condition": None},
        ],
        "error_fallback": "safe",
    }


def test_try_agent_question_is_presented_as_binary_answer(client, app):
    install_engine(app, {"answers": {"q-agent": {"yes": 0.86}}})

    response = client.post("/admin/try", json=root_payload(
        app, agent_try_graph(), request_facts={"has_tool_history": True}))

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["outcome"]["target_id"] == "t-agent"
    assert body["outcome"]["selection_reason"] == "target"
    question = next(event for event in body["trace"]
                    if event["event"] == "question")
    # Task 2 的机器字段原样穿过 API 边界（spec §9.1），展示层只追加字段。
    assert _machine_event(question) == {
        "event": "question", "wave": 1, "node_id": "q-agent",
        "question_type": "agent", "ports": {"yes": True, "no": False},
        "selected": "yes", "noul": 0.86, "margin": pytest.approx(0.72),
        "duration_ms": 12.0, "usage": {"input_tokens": 20},
    }
    display = json.dumps({key: question[key] for key in _DISPLAY_FIELDS},
                         ensure_ascii=False)
    assert "是" in display
    assert "0.86" in display
    assert "0.72" in display


def test_try_failed_agent_wave_never_presents_yes_or_no(client, app):
    install_engine(app, {
        "fail": {"wave": 1, "message": "JEV timeout"},
        "answers": {"q-agent": {"yes": 0.9}},
    })

    response = client.post("/admin/try", json=root_payload(app, agent_try_graph()))

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["outcome"]["target_id"] == "safe"
    assert body["outcome"]["fallback_reason"] == "error_fallback"
    trace = body["trace"]
    # JEV 失败不发 question 事件：失败波次展示路由失败/兜底，绝不显示 是/否。
    assert not [event for event in trace if event["event"] == "question"]
    wave = next(event for event in trace if event["event"] == "wave")
    assert wave["cell"] == {"zh": "调用失败", "en": "Call failed"}
    assert wave["tone"] == "bad"
    final = next(event for event in trace if event["event"] == "final")
    assert final["kind"] == "error_fallback"
    for event in trace:
        if event["event"] not in {"wave", "fallback", "final"}:
            continue
        display = json.dumps({key: event[key] for key in _DISPLAY_FIELDS},
                             ensure_ascii=False)
        assert "是" not in display, event["event"]
        assert "否" not in display, event["event"]


def test_try_rejects_removed_runtime_control_field(client):
    """草稿 DTO 不接受已删除的运行配置控制字段：未知字段必须 422。"""
    payload = portable_envelope()
    payload.pop("id")
    payload.pop("name")

    response = client.post("/admin/try", json={
        **payload, "runtime": None, "text": "你好"})

    assert response.status_code == 422, response.text
    assert any(item["type"] == "extra_forbidden" for item in response.json()["detail"])


# ── 严格 request_facts DTO（Task 3）────────────────────────────────────


@pytest.mark.parametrize(("mutate", "detail"), [
    (lambda payload: payload.pop("request_facts"), "request_facts_required"),
    (lambda payload: payload.update(request_facts=None), "invalid_request_facts"),
    (lambda payload: payload.update(request_facts={}), "invalid_request_facts"),
    (lambda payload: payload.update(request_facts={"has_tool_history": 1}),
     "invalid_request_facts"),
    (lambda payload: payload.update(
        request_facts={"has_tool_history": False, "x": True}),
     "invalid_request_facts"),
])
def test_try_requires_strict_request_facts(client, app, mutate, detail):
    """缺失/显式 null/部分/非布尔/多余键：422，且不进入引擎。"""
    engine, *_rest = install_engine(app)
    payload = root_payload(app, three_answer_graph())
    mutate(payload)

    response = client.post("/admin/try", json=payload)

    assert response.status_code == 422, response.text
    assert response.json()["detail"] == detail
    assert engine.calls == 0


def test_try_success_echoes_normalized_request_facts(client, app):
    _engine, _jev, _balancer, _affinity = install_engine(app)

    response = client.post("/admin/try", json=root_payload(
        app, three_answer_graph(), request_facts={"has_tool_history": True}))

    assert response.status_code == 200, response.text
    assert response.json()["request_facts"] == {"has_tool_history": True}

    plain = client.post("/admin/try", json=root_payload(app, three_answer_graph()))

    assert plain.status_code == 200, plain.text
    assert plain.json()["request_facts"] == {"has_tool_history": False}


def test_tree_id_try_hits_existing_sticky_without_touch_or_write(client, app):
    engine, jev, balancer, affinity = install_engine(app)
    create_stored_tree(
        client, root=three_answer_graph(), timezone="UTC",
        sticky={"enabled": True, "ttl_seconds": 1800},
    )
    payload = {
        "tree_id": "main", "text": "抢修", "session_id": "tree-session",
        "request_facts": {"has_tool_history": False},
    }
    first = client.post("/admin/try", json=payload)
    assert first.status_code == 200, first.text
    snapshot = engine.snapshots[0]
    assert affinity.put_if_absent(
        "tree-session", "qwen3-8b", target_id="t-choice",
        tree_revision=snapshot.tree_revision, ttl_seconds=1800,
    ) is True
    affinity.puts.clear()
    before = affinity.get(
        "tree-session", tree_revision=snapshot.tree_revision, touch=False)

    second = client.post("/admin/try", json=payload)
    assert second.status_code == 200, second.text
    body = second.json()
    assert body["outcome"]["sticky_hit"] is True
    assert body["outcome"]["selection_reason"] == "sticky"
    assert body["outcome"]["target_id"] == "t-choice"
    assert body["outcome"]["candidates"] == []
    assert body["outcome"]["waves"] == []
    assert body["answers"] == {}
    assert [event["event"] for event in body["trace"]] == [
        "final", "sticky_hit", "schedule", "scheduled",
    ]
    after = affinity.get(
        "tree-session", tree_revision=snapshot.tree_revision, touch=False)
    assert after is before
    assert after.expires_at == before.expires_at
    assert affinity.puts == []
    assert all(item["touch"] is False for item in affinity.gets)
    assert balancer.calls[-1]["dry_run"] is True
    assert len(jev.calls) == 1
