"""无状态端到端：只有一份自包含画布 JSON 也能完整运行。

覆盖：
1. 无本地存储（仅图目录里一份自包含 JSON）启动快照；
2. ``/admin/try`` 的 backend URL、upstream、capability、JEV、窗口、时段全部来自 JSON；
3. ``/v1/chat/completions`` Auto 路由真实到达 JSON 指定的 mock 上游；开源保留的
   公开入口执行凭据只来自外围 SQLite 目录行（spec §6.3：调用方 ``Authorization``
   与 ``key_env`` 环境变量都不被读取，两条凭据通道绝不互回退）；
5. 导出 bytes 在第二个实例恢复后结果一致；
6. 文件 / API envelope / tree / snapshot content 中均无密钥样本；
7. Task 11 最终验收：JSON 选择 ``jev-a`` + ``fast`` 后真实 mock JEV/模型调用成功、
   导出字节单独复制即可复现同一 ``tree_revision``/快照内容、Auto 只读 JSON
   （执行目录也只读发布图声明 + SQLite 目录）、全流程无密钥材料泄漏。
"""
from __future__ import annotations

import copy
import json
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from fastapi.testclient import TestClient

from router.jev.config import DEFAULT_STATE_TEMPLATE
from router.control.publishing import build_snapshot_for_tree
from router.store.db import connect, migrate
from router.store.routing_trees import RoutingTreeRepo
from tests.routing_fixtures import (
    admin_session,
    seed_execution_catalog,
    write_managed_jev_catalog,
    default_graph_dir,
    default_tree,
    kernel_state,
    portable_tree_dict,
    split_app_for,
    test_settings,
)
from router.routing.tree import tree_from_dict

UPSTREAM_ORIGIN = "http://json-only.test"
JEV_ORIGIN = "http://jev-json.test"
#: Decoy: the retired shared Provider Key env is still exported by these tests,
#: so any read of it (instead of the SQLite catalog credential) fails an assertion.
ENV_SECRET = "sk-env-json-secret"
#: The only data-plane credential the public entry may use: the seeded SQLite
#: Provider catalog row (spec §6.3 — the caller's Authorization never reaches
#: the upstream through the public entry).
USER_AUTHORIZATION = "Bearer caller-key"
EXEC_CATALOG_KEY = "sk-exec-catalog-demo"
PERIODS = ("peak", "normal", "offpeak")



def self_contained_root():
    """start → 时段条件(peak) → 二选一问题 → 目标(fast)。

    条件节点用来证明时段来自 JSON；问题节点用来逼出 JEV 调用并暴露 profile
    的 capability 说明；目标引用 runtime 里的 fast 模型。
    """
    return {
        "id": "root", "type": "graph",
        "nodes": [
            {"id": "start", "type": "start"},
            {"id": "cond-peak", "type": "condition", "source": "periods",
             "periods": ["peak"]},
            {"id": "q", "type": "question", "question_type": "choice",
             "instructions": "选择能力档位。",
             "options": [
                 {"key": "off", "label": "轻量", "capability": "快速问答"},
                 {"key": "high", "label": "增强", "capability": "复杂分析"},
             ]},
            {"id": "fast-target", "type": "target", "priority": 1,
             "models": [{"model": "fast", "reasoning": "high"}]},
        ],
        "edges": [
            {"id": "e-start-q", "source": "start", "source_port": "out",
             "target": "q", "target_port": "in_1", "condition": None},
            {"id": "e-start-cond-peak", "source": "start", "source_port": "out",
             "target": "cond-peak", "target_port": "in_1", "condition": None},
            {"id": "e-cond-q", "source": "cond-peak", "source_port": "out",
             "target": "q", "target_port": "in_2", "condition": None},
            {"id": "e-q-off", "source": "q", "source_port": "selected.off",
             "target": "fast-target", "target_port": "in_1", "condition": None},
            {"id": "e-q-high", "source": "q", "source_port": "selected.high",
             "target": "fast-target", "target_port": "in_2", "condition": None},
        ],
        "error_fallback": "fast-target",
    }


def _portable_document(tree_id="portable"):
    document = portable_tree_dict(tree_id, root=self_contained_root())
    # fixture 的 runtime 模型 id 是 fast；保证 root 引用的 reasoning 档位在 profile 内。
    document["backends"]["models"][0].setdefault("profile", {})
    return document


def _acceptance_document(tree_id="portable"):
    """Task 11 验收画布：JEV 目录服务 id 为 ``jev-a``（ID 属于画布快照）。"""
    document = _portable_document(tree_id)
    document["jev"]["id"] = "jev-a"
    return document


def _mock_transport(calls):
    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        body = json.loads(request.content) if request.content else {}
        if url.startswith(JEV_ORIGIN):
            calls["jev"].append(body)
            answers = {}
            for node_id, question in (body.get("questions") or {}).items():
                criteria = question.get("criteria") or {}
                labels = list(criteria) or ["候选 A", "候选 B"]
                share = 1.0 / len(labels)
                answers[node_id] = {
                    "type": question.get("type"),
                    "probabilities": {label: share for label in labels},
                }
            return httpx.Response(200, json={
                "answers": answers,
                "usage": {"input_tokens": 7, "output_tokens": 0},
            })
        calls["upstream"].append({
            "url": url,
            "authorization": request.headers.get("authorization"),
            "body": body,
        })
        return httpx.Response(200, json={
            "id": "cmpl-json", "object": "chat.completion", "model": body.get("model"),
            "choices": [{
                "index": 0,
                "message": {"role": "assistant", "content": "来自 JSON 上游的回复"},
                "finish_reason": "stop",
            }],
            "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
        })
    return httpx.MockTransport(handler)


def _catalog_settings(path):
    """外围执行目录只剩 core.json：providers 段的 base_url/key_env 与画布一致。

    Key 不落文件：只声明环境变量名，执行时从环境读取（本地无 Key 时为空凭据）。
    """
    config_path = Path(path) / "core.json"
    config_path.write_text(json.dumps({"providers": [{
        "name": "local", "base_url": UPSTREAM_ORIGIN + "/v1",
        "key_env": "JSON_PROVIDER_API_KEY", "reasoning_format": "openai",
    }]}), encoding="utf-8")
    return test_settings(path, config_path=str(config_path))


def seed_public_execution_catalog(settings, document):
    """开源保留（spec §4.3.2/§6.3）：公开 ``/v1`` 的执行目录是外围 SQLite。

    把所装画布运行配置里的 provider/base_url 与逻辑模型种进这个目录，公开入口
    的 ``sqlite_backend_for_decision`` 才能解析出 Backend；凭据只来自目录行
    （演示 Key），调用方 ``Authorization`` 与 ``key_env`` 环境变量都不参与。
    内部可信入口仍读 core.json，两条通道互不回退。
    """
    backends = document["backends"]
    provider_row = backends["providers"][0]
    conn = connect(settings.db_path)
    try:
        migrate(conn)
        seed_execution_catalog(
            conn, provider=provider_row["name"],
            base_url=provider_row["base_url"], key=EXEC_CATALOG_KEY,
            models=[(item["id"], item["upstream"], "{}")
                    for item in backends["models"]])
    finally:
        conn.close()


def _install_document(graph_dir, document, *, enable: bool = True) -> None:
    repo = RoutingTreeRepo(graph_dir)
    repo.initialize()
    payload = dict(document)
    if enable:
        payload.update({"enabled": True, "default": True})
    repo.create(tree_from_dict(payload))


def _managed_rows_for_documents(documents) -> list[dict]:
    """把画布声明的 v7 JEV 快照投影成托管目录行（token_id 只属于目录）。"""
    rows = []
    seen = set()
    for document in documents:
        jev = document.get("jev")
        if not isinstance(jev, dict) or jev.get("id") in seen:
            continue
        seen.add(jev["id"])
        window = document.get("jev_window") or {}
        rows.append({
            "id": jev["id"], "token_id": 2, "base_url": jev["base_url"],
            "model": jev["model"],
            "timeout_seconds": jev.get("timeout_seconds", 10),
            "state_template": jev["state_template"],
            "input_tokens": window.get("input_tokens", 1024),
            "context_tokens": window.get("context_tokens", 4096),
        })
    return rows


def _split_app(settings, graph_dir, calls, documents=(), jev_rows=None):
    """Peripheral app + in-process kernel; both share the mock JEV/upstream handler.

    After the core/peripheral split the kernel performs the JEV calls (and the
    decision events) while the peripheral performs the model-upstream calls, so
    the same recording handler feeds both HTTP clients.
    """
    # 托管 JEV 目录必须先于内核构造落地：启用图引用的服务要能解析到 Key。
    if jev_rows is None:
        rows = _managed_rows_for_documents(documents) or None
    else:
        rows = list(jev_rows)
    write_managed_jev_catalog(graph_dir, rows)
    return split_app_for(
        settings=settings, graph_dir=graph_dir,
        transport=_mock_transport(calls),
        kernel_transport=_mock_transport(calls))


def _instance(path, monkeypatch, documents=(), *, active_id: str | None = None):
    """无状态实例：只装给定的自包含画布 + core.json，mock JEV/上游。"""
    monkeypatch.setenv("JSON_PROVIDER_API_KEY", ENV_SECRET)
    path = Path(path)
    path.mkdir(parents=True, exist_ok=True)
    settings = _catalog_settings(path)
    graph_dir = default_graph_dir(path)
    installed = list(documents) or [_portable_document()]
    if documents:
        repo = RoutingTreeRepo(graph_dir)
        repo.initialize()
        active = active_id or documents[-1]["id"]
        for document in documents:
            payload = dict(document)
            is_active = document["id"] == active
            payload["enabled"] = is_active
            payload["default"] = is_active
            repo.create(tree_from_dict(payload))
    seed_public_execution_catalog(settings, installed[-1])
    calls = {"jev": [], "upstream": []}
    app = _split_app(settings, graph_dir, calls, installed)
    # 开源保留账号门（spec §4.3.4）：/admin 路径像浏览器一样带真实会话。
    client = TestClient(app)
    admin_session(client)
    return SimpleNamespace(
        settings=settings, graph_dir=graph_dir,
        app=app, client=client, calls=calls)


def _instance_from_export(path, monkeypatch, tree_id: str, payload: bytes):
    """第二个实例：唯一输入是第一个实例导出的画布文件字节。"""
    monkeypatch.setenv("JSON_PROVIDER_API_KEY", ENV_SECRET)
    path = Path(path)
    path.mkdir(parents=True, exist_ok=True)
    settings = _catalog_settings(path)
    graph_dir = default_graph_dir(path)
    repo = RoutingTreeRepo(graph_dir)
    repo.initialize()
    (repo.graphs / f"{tree_id}.json").write_bytes(payload)
    document = json.loads(payload)
    seed_public_execution_catalog(settings, document)
    calls = {"jev": [], "upstream": []}
    # 第二个实例只有导出的画布字节 + 自己的托管目录（目录不随画布导出）。
    app = _split_app(settings, graph_dir, calls, [document])
    client = TestClient(app)
    admin_session(client)
    return SimpleNamespace(
        settings=settings, graph_dir=graph_dir,
        app=app, client=client, calls=calls)


@pytest.fixture
def json_only(tmp_path, monkeypatch):
    """没有本地存储 + 只含一份自包含 JSON 的图目录 + mock JEV/上游。"""
    monkeypatch.setenv("JSON_PROVIDER_API_KEY", ENV_SECRET)
    settings = _catalog_settings(tmp_path)
    graph_dir = default_graph_dir(tmp_path)
    document = _portable_document()
    _install_document(graph_dir, document)
    seed_public_execution_catalog(settings, document)
    calls = {"jev": [], "upstream": []}
    app = _split_app(settings, graph_dir, calls)
    # 开源保留账号门（spec §4.3.4）：/admin 路径像浏览器一样带真实会话。
    client = TestClient(app)
    admin_session(client)
    return app, client, graph_dir, calls


def test_empty_database_snapshot_reads_everything_from_json(json_only):
    app, client, _graph_dir, _calls = json_only

    assert kernel_state(app).publisher.current.default_snapshot.tree_id == "portable"
    backend = kernel_state(app).publisher.current.default_snapshot.backends["fast"]
    assert backend.url == UPSTREAM_ORIGIN + "/v1/chat/completions"
    assert backend.upstream_name == "json-upstream"
    assert backend.provider == "local"
    assert kernel_state(app).publisher.current.default_snapshot.capabilities["fast"] == "来自 JSON 的能力"
    assert kernel_state(app).publisher.current.default_snapshot.jev.base_url == JEV_ORIGIN
    assert kernel_state(app).publisher.current.default_snapshot.jev.model == "json-jev"
    assert (kernel_state(app).publisher.current.default_snapshot.jev_input_tokens,
            kernel_state(app).publisher.current.default_snapshot.jev_context_tokens) == (1024, 4096)
    assert [period.name for period in kernel_state(app).publisher.current.default_snapshot.time_periods] == list(PERIODS)

    # 管理面目录是开源保留的 SQLite 目录（不是 core.json 投影）：providers 是
    # 种入的公开执行目录行（key_present/key_source 只是派生状态，无密钥值）；
    # 时段表在全新实例上播种默认三条；JEV 来自 Core 托管目录（夹具两条服务）。
    assert client.get("/admin/providers").json()["providers"] == [{
        "name": "local", "base_url": UPSTREAM_ORIGIN + "/v1",
        "key_env": "", "reasoning_format": "openai",
        "key_present": True, "key_source": "stored",
    }]
    jev = client.get("/admin/jev").json()
    assert [item["id"] for item in jev["services"]] == [
        "default", "json-jev-service"]
    assert jev["revision"]
    assert [period["name"] for period in
            client.get("/admin/time-periods").json()["periods"]] == [
        "白天", "夜间", "周末"]


def test_admin_try_uses_json_backends_jev_window_and_periods(json_only):
    app, client, _settings, calls = json_only

    long_text = "帮我分析这段复杂代码。" * 400
    response = client.post("/admin/try", json={
        "tree_id": "portable",
        "text": long_text,
        "now": "2026-11-20T10:00:00+08:00",   # 周五 10:00 → peak
        "request_facts": {"has_tool_history": False},
    })

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["outcome"]["model"] == "fast"
    assert body["outcome"]["target_id"] == "fast-target"
    # 开源混合目录：provider/model/时段对比 SQLite，JEV 对比 Core 托管目录。
    # 这个夹具只把执行目录（provider base_url 与 fast 模型）种进 SQLite，没有同步
    # key_env / model profile / 时段；JEV 托管目录与画布一致。差异只是 hint 级提示，
    # 不阻塞执行；精确字段由 tests/test_runtime_consistency.py 覆盖。
    assert body["warnings"]
    assert {item["code"] for item in body["warnings"]} == {"runtime_mismatch"}
    assert all(item["level"] == "hint" for item in body["warnings"])
    drifts = {(item["params"]["resource"], item["params"]["field"])
              for item in body["warnings"]}
    assert ("provider", "key_env") in drifts
    assert ("model", "profile.capability") in drifts
    assert ("period", "name") in drifts
    assert not [item for item in body["warnings"]
                if item["params"]["resource"] in ("jev", "jev_window")]
    # 时段来自 JSON：trace 的 time 事件列出活动时段，条件节点命中 peak。
    time_events = [item for item in body["trace"] if item["event"] == "time"]
    assert time_events and "peak" in time_events[0].get("active_periods", [])
    condition_events = [item for item in body["trace"] if item["event"] == "condition"]
    assert any("peak" in (item.get("matched") or []) for item in condition_events)
    # 窗口来自 JSON（input_tokens=1024）：超长输入被截断并记录在 trace。
    window_events = [item for item in body["trace"] if item["event"] == "window"]
    assert window_events and window_events[0]["truncated"] is True
    assert window_events[0]["tokens_after"] <= kernel_state(app).publisher.current.default_snapshot.jev_input_tokens
    # JEV 调用来自 JSON 的 base_url / model / state_template，输入经过 JSON 窗口约束。
    assert calls["jev"], "graph question did not call the JSON-configured JEV"
    sent = calls["jev"][0]
    assert sent["model"] == "json-jev"
    assert sent["questions"], "JEV request carried no questions"
    assert "已截断" in sent["state"]
    assert sent["state"].startswith(DEFAULT_STATE_TEMPLATE.split("{request}")[0])


def test_auto_routing_reaches_the_json_mock_upstream(json_only):
    """Auto 决策来自 JSON 画布；公开执行目录（SQLite）种入画布声明的
    provider/base_url/模型后由外围调用上游。"""
    _app, client, _graph_dir, calls = json_only
    # 开源保留（spec §4.3.2/§6.3）：公开 /v1 的执行目录是外围 SQLite——画布声明的
    # provider/base_url/逻辑模型必须与目录行逐字一致，否则 503
    # execution_catalog_mismatch（不调用上游）。

    response = client.post(
        "/v1/chat/completions",
        headers={"Authorization": USER_AUTHORIZATION},
        json={"messages": [{"role": "user", "content": "帮我分析这段复杂代码"}]},
    )

    assert response.status_code == 200, response.text
    assert response.json()["choices"][0]["message"]["content"] == "来自 JSON 上游的回复"
    assert calls["upstream"], "Auto routing never reached the JSON upstream"
    upstream = calls["upstream"][-1]
    assert upstream["url"] == UPSTREAM_ORIGIN + "/v1/chat/completions"
    assert upstream["body"]["model"] == "json-upstream"
    # 公开入口的凭据只来自种入的 SQLite 目录行；调用方 Authorization 与
    # key_env 环境变量都不被读取（spec §6.3：两通道绝不互回退）。
    assert upstream["authorization"] == f"Bearer {EXEC_CATALOG_KEY}"
    assert upstream["authorization"] != USER_AUTHORIZATION
    assert ENV_SECRET not in (upstream["authorization"] or "")


def _export_bytes(graph_dir, tree_id: str = "portable") -> bytes:
    path = Path(graph_dir) / "graphs" / f"{tree_id}.json"
    return path.read_bytes()


def test_exported_json_restores_in_a_second_empty_database(tmp_path, monkeypatch):
    monkeypatch.setenv("JSON_PROVIDER_API_KEY", ENV_SECRET)
    (tmp_path / "first").mkdir()
    first = test_settings(tmp_path / "first")
    first_graphs = default_graph_dir(tmp_path / "first")
    _install_document(first_graphs, _portable_document())
    calls_one = {"jev": [], "upstream": []}
    app_one = _split_app(first, first_graphs, calls_one)

    exported = _export_bytes(first_graphs)
    assert b"api_key" not in exported
    assert ENV_SECRET.encode() not in exported

    (tmp_path / "second").mkdir()
    second = test_settings(tmp_path / "second")
    second_graphs = default_graph_dir(tmp_path / "second")
    repo = RoutingTreeRepo(second_graphs)
    repo.initialize()
    (repo.graphs / "portable.json").write_bytes(exported)
    calls_two = {"jev": [], "upstream": []}
    app_two = _split_app(second, second_graphs, calls_two)

    assert kernel_state(app_two).publisher.current.default_snapshot.tree_revision == kernel_state(app_one).publisher.current.default_snapshot.tree_revision
    assert kernel_state(app_two).publisher.current.default_snapshot.content == kernel_state(app_one).publisher.current.default_snapshot.content
    assert kernel_state(app_two).publisher.current.default_snapshot.backends["fast"].url == \
        kernel_state(app_one).publisher.current.default_snapshot.backends["fast"].url
    assert kernel_state(app_two).publisher.current.default_snapshot.jev.model == kernel_state(app_one).publisher.current.default_snapshot.jev.model

    client_two = TestClient(app_two)
    admin_session(client_two)
    response = client_two.post("/admin/try", json={
        "tree_id": "portable", "text": "帮我分析这段复杂代码",
        "now": "2026-11-20T10:00:00+08:00",
        "request_facts": {"has_tool_history": False},
    })
    assert response.status_code == 200, response.text
    assert response.json()["outcome"]["model"] == "fast"
    assert response.json()["tree_revision"] == kernel_state(app_one).publisher.current.default_snapshot.tree_revision


def test_no_secret_leaks_into_files_api_or_snapshot(json_only):
    app, client, graph_dir, _calls = json_only

    exported = _export_bytes(graph_dir).decode("utf-8")
    for marker in ("api_key", "key_source", "key_present", ENV_SECRET):
        assert marker not in exported, marker

    tree_payload = client.get("/admin/trees").text
    provider_payload = client.get("/admin/providers").text
    jev_payload = client.get("/admin/jev").text
    for payload in (tree_payload, provider_payload, jev_payload):
        assert ENV_SECRET not in payload
        assert "api_key\":" not in payload
    provider = client.get("/admin/providers").json()["providers"][0]
    # SQLite 目录投影只含非密钥字段 + key_present/key_source 派生状态：
    # 没有任何 api_key 值；种入行的 key_env 为空（诱饵环境变量不参与）。
    assert provider == {
        "name": "local", "base_url": UPSTREAM_ORIGIN + "/v1",
        "key_env": "", "reasoning_format": "openai",
        "key_present": True, "key_source": "stored",
    }

    assert ENV_SECRET not in kernel_state(app).publisher.current.default_snapshot.content
    assert "api_key" not in kernel_state(app).publisher.current.default_snapshot.content


def _create_payload(tree_id):
    """POST /admin/trees 的 DTO 不接受 enabled/default：从文档 fixture 里去掉。"""
    document = _portable_document(tree_id)
    document.pop("enabled", None)
    document.pop("default", None)
    return document


def test_nested_profile_secrets_are_rejected_and_never_exported(json_only):
    """合法 profile 元数据照常保存；嵌套密钥经 POST/PUT/旧库物化都进不了 JSON。"""
    app, client, settings, _calls = json_only
    repo = kernel_state(app).graph_repo
    before = {path.name: path.read_bytes() for path in repo.graphs.glob("*.json")}

    # 合法元数据：不影响主流程，并原样写进文件。
    document = _create_payload("meta-tree")
    document["backends"]["models"][0]["profile"]["metadata"] = {
        "domains": ["json"], "tier": "small", "labels": [{"tier": "keep-me"}],
    }
    created = client.post("/admin/trees", json=document)
    assert created.status_code == 201, created.text
    stored = (repo.graphs / "meta-tree.json").read_text(encoding="utf-8")
    assert "keep-me" in stored

    # POST：大小写/连字符变体的嵌套密钥全部 422，不写文件。
    for key in ("api_key", "API-KEY", "authorization", "key_present", "key_source"):
        hostile = _create_payload("hostile")
        hostile["backends"]["models"][0]["profile"]["metadata"] = [{key: "review-secret"}]
        response = client.post("/admin/trees", json=hostile)
        assert response.status_code == 422, (key, response.text)
        assert "secret field is not allowed" in response.text
        assert "review-secret" not in response.text
        assert not (repo.graphs / "hostile.json").exists()

    # PUT：同一份文档拒绝后，活动图字节与响应都不含样本。
    current = client.get("/admin/trees/portable").json()["tree"]
    hostile_runtime = copy.deepcopy({
        field: current[field]
        for field in ("backends", "jev", "jev_window", "time_periods")
    })
    hostile_runtime["backends"]["models"][0]["profile"]["metadata"] = [
        {"authorization": "review-secret"}]
    updated = client.put("/admin/trees/portable", json={
        **hostile_runtime, "base_document_sha256": current["document_sha256"]})
    assert updated.status_code == 422, updated.text
    assert "secret field is not allowed" in updated.text
    assert "review-secret" not in updated.text
    assert (repo.graphs / "portable.json").read_bytes() == before["portable.json"]

    for path in repo.graphs.glob("*.json"):
        assert "review-secret" not in path.read_text(encoding="utf-8"), path.name
    assert ENV_SECRET not in kernel_state(app).publisher.current.default_snapshot.content


def test_graph_snapshot_does_not_change_when_local_state_changes(json_only):
    """已保存画布的快照是唯一运行事实源：core.json 或无关键怎么改都不改变它。"""
    app, _client, graph_dir, _calls = json_only
    before = kernel_state(app).publisher.current.default_snapshot.content
    tree = default_tree(kernel_state(app).graph_repo)
    (Path(graph_dir) / "core.json").write_text(
        json.dumps({"providers": [{"name": "other", "base_url": "http://other.test/v1"}]}),
        encoding="utf-8")
    (Path(graph_dir) / "notes.json").write_text("{}", encoding="utf-8")
    after = build_snapshot_for_tree(tree, jev_key_for=lambda service: "test-jev-key")
    assert after.content == before
    assert kernel_state(app).publisher.current.default_snapshot.content == before


# ────────────────────────────────────────────────────────────────────────��──
# Task 11 最终验收（计划 Step 1）：真实双实例、目录影响确认与全流程密钥扫描
# ────────────────────────────────────────────────────────────────────────��──
def test_acceptance_json_selects_jev_a_and_fast_and_calls_succeed(tmp_path, monkeypatch):
    """① 第一个空库实例只凭 JSON 选中 jev-a + fast，真实 mock JEV/模型调用成功。"""
    instance = _instance(tmp_path / "first", monkeypatch,
                         documents=[_acceptance_document()])
    app, client, calls = instance.app, instance.client, instance.calls
    snapshot = kernel_state(app).publisher.current.default_snapshot

    tree = default_tree(kernel_state(app).graph_repo)
    assert tree.runtime.jev.id == "jev-a"
    assert [model["id"] for model in tree.runtime.backends.models] == ["fast"]
    assert (tree.runtime.jev_input_tokens, tree.runtime.jev_context_tokens) == (1024, 4096)
    assert snapshot.backends["fast"].url == UPSTREAM_ORIGIN + "/v1/chat/completions"
    assert snapshot.jev.base_url == JEV_ORIGIN and snapshot.jev.model == "json-jev"

    # 真实调用 1：/admin/try 的问题节点到达 JSON 里的 jev-a 端点。
    tried = client.post("/admin/try", json={
        "tree_id": "portable", "text": "帮我分析这段复杂代码",
        "now": "2026-11-20T10:00:00+08:00",
        "request_facts": {"has_tool_history": False},
    })
    assert tried.status_code == 200, tried.text
    assert tried.json()["outcome"]["model"] == "fast"
    assert calls["jev"], "JEV 调用没有到达 JSON 声明的 jev-a 端点"
    assert calls["jev"][0]["model"] == "json-jev"

    # 真实调用 2：公开执行目录（SQLite）种入画布声明的 provider/base_url/模型后，
    # Auto 路由到达 JSON 声明的上游；凭据只来自目录行（演示 Key）。
    answered = client.post(
        "/v1/chat/completions",
        headers={"Authorization": USER_AUTHORIZATION},
        json={"messages": [{"role": "user", "content": "帮我分析这段复杂代码"}]})
    assert answered.status_code == 200, answered.text
    assert calls["upstream"], "Auto 路由没有到达 JSON 上游"
    assert calls["upstream"][-1]["url"] == UPSTREAM_ORIGIN + "/v1/chat/completions"
    assert calls["upstream"][-1]["body"]["model"] == "json-upstream"
    # 公开入口的凭据只来自 SQLite 目录行；调用方 Authorization 从不进入
    # 上游/内核/决策事件（spec §6.3：两通道绝不互回退）。
    assert calls["upstream"][-1]["authorization"] == f"Bearer {EXEC_CATALOG_KEY}"
    assert calls["upstream"][-1]["authorization"] != USER_AUTHORIZATION


def test_acceptance_exported_bytes_alone_reproduce_the_snapshot(tmp_path, monkeypatch):
    """② 第二个空库实例只复制导出字节：tree_revision 与快照内容逐字节一致。"""
    first = _instance(tmp_path / "first", monkeypatch,
                      documents=[_acceptance_document()])
    exported = _export_bytes(first.graph_dir)
    assert b"api_key" not in exported and ENV_SECRET.encode() not in exported
    second = _instance_from_export(
        tmp_path / "second", monkeypatch, "portable", exported)

    first_snapshot = kernel_state(first.app).publisher.current.default_snapshot
    second_snapshot = kernel_state(second.app).publisher.current.default_snapshot
    assert second_snapshot is not None
    assert second_snapshot.tree_revision == first_snapshot.tree_revision
    assert second_snapshot.content == first_snapshot.content
    assert second_snapshot.snapshot_revision == first_snapshot.snapshot_revision
    assert default_tree(kernel_state(second.app).graph_repo).runtime.jev.id == "jev-a"

    # 只凭字节复制出来的实例也能真实执行：画布（图/运行配置）来自字节，
    # 外围执行目录（core.json 的 Provider）是独立配置，需与画布声明一致。
    answered = second.client.post(
        "/v1/chat/completions",
        headers={"Authorization": USER_AUTHORIZATION},
        json={"messages": [{"role": "user", "content": "帮我分析这段复杂代码"}]})
    assert answered.status_code == 200, answered.text
    assert second.calls["upstream"][-1]["url"] == UPSTREAM_ORIGIN + "/v1/chat/completions"


def test_acceptance_auto_reads_json_catalog_only(tmp_path, monkeypatch):
    """③ 第二个实例：Auto 的决策与上游地址只读画布 JSON；执行凭据来自种入的
    SQLite 目录行（无本地存储目录，开源保留公开入口）。"""
    first = _instance(tmp_path / "first", monkeypatch,
                      documents=[_acceptance_document()])
    exported = _export_bytes(first.graph_dir)
    second = _instance_from_export(
        tmp_path / "second", monkeypatch, "portable", exported)

    # Auto：决策与上游地址来自画布 JSON；开源保留（spec §4.3.2）的执行目录是
    # 外围 SQLite，凭据只来自目录行；没有任何 token 身份/内核数据库参与。
    auto = second.client.post(
        "/v1/chat/completions",
        headers={"Authorization": USER_AUTHORIZATION},
        json={"messages": [{"role": "user", "content": "帮我分析这段复杂代码"}]})
    assert auto.status_code == 200, auto.text
    assert second.calls["upstream"][-1]["url"] == UPSTREAM_ORIGIN + "/v1/chat/completions"
    assert second.calls["upstream"][-1]["body"]["model"] == "json-upstream"
    # 凭据来自 SQLite 目录行；调用方 Authorization 与 key_env 环境变量都不参与。
    assert second.calls["upstream"][-1]["authorization"] == f"Bearer {EXEC_CATALOG_KEY}"
    assert second.calls["upstream"][-1]["authorization"] != USER_AUTHORIZATION
    assert ENV_SECRET not in (second.calls["upstream"][-1]["authorization"] or "")
    assert second.calls["jev"], "Auto 没有使用 JSON 声明的 jev-a"
    assert second.calls["jev"][0]["model"] == "json-jev"


def test_acceptance_whole_flow_never_leaks_secret_material(tmp_path, monkeypatch):
    """⑥ 全流程（try + Auto + 目录读取）不把密钥材料写进文件/API/快照内容。"""
    monkeypatch.setenv("JSON_PROVIDER_API_KEY", ENV_SECRET)
    # 退役的 ROUTER_JEV_API_KEY 仍作为诱饵导出：v7 不再读取它（JEV Key 由内核
    # 按托管目录 token_id 向 token-factory 解析），它不进入任何快照/事件/文件。
    monkeypatch.setenv("ROUTER_JEV_API_KEY", "test-jev-key")
    base = tmp_path / "secrets"
    base.mkdir()
    settings = _catalog_settings(base)
    graph_dir = default_graph_dir(base)
    document = _portable_document()
    _install_document(graph_dir, document)
    seed_public_execution_catalog(settings, document)
    calls = {"jev": [], "upstream": []}
    app = _split_app(settings, graph_dir, calls)
    # 开源保留账号门（spec §4.3.4）：/admin 路径像浏览器一样带真实会话。
    client = TestClient(app)
    admin_session(client)

    # 内核快照不持有 Provider Key；JEV Key 由内核按托管目录 token_id 向
    # token-factory 解析（测试 mock 返回 test-jev-key），且（见下方断言）
    # 不进入快照内容/事件/文件。
    snapshot = kernel_state(app).publisher.current.default_snapshot
    assert snapshot.backends["fast"].headers == {}
    assert snapshot.jev.api_key == "test-jev-key"

    tried = client.post("/admin/try", json={
        "tree_id": "portable", "text": "帮我分析这段复杂代码",
        "request_facts": {"has_tool_history": False},
    })
    assert tried.status_code == 200, tried.text
    answered = client.post(
        "/v1/chat/completions",
        headers={"Authorization": USER_AUTHORIZATION},
        json={"messages": [{"role": "user", "content": "帮我分析这段复杂代码"}]})
    assert answered.status_code == 200, answered.text
    # 公开入口的凭据只来自种入的 SQLite 目录行；调用方 Authorization 与
    # 退役的共享 Provider Key 环境变量即使在场也不会被读取。
    assert calls["upstream"][-1]["authorization"] == f"Bearer {EXEC_CATALOG_KEY}"
    assert calls["upstream"][-1]["authorization"] != USER_AUTHORIZATION
    assert ENV_SECRET not in (calls["upstream"][-1]["authorization"] or "")

    # 两个环境变量值都必须永不出现：Provider Key（执行侧诱饵）与 JEV Key
    # （内核按托管目录 token_id 解析）。两者都不进快照/事件/文件。
    secrets = (ENV_SECRET, "test-jev-key")
    derived = ("api_key", "authorization", "key_present", "key_source")

    # 1) 图目录的所有文件（画布 JSON + current）不含密钥或派生密钥字段。
    for path in sorted(Path(graph_dir).rglob("*")):
        if not path.is_file():
            continue
        text = path.read_text(encoding="utf-8")
        for secret in secrets:
            assert secret not in text, path
        for name in derived:
            assert name not in text, (path, name)

    # 2) 图 API / 检查路由的响应不含密钥或派生密钥字段。
    for payload in (client.get("/admin/trees").text,
                    client.get("/admin/trees/portable").text,
                    tried.text):
        for secret in secrets:
            assert secret not in payload
        for name in derived:
            assert name not in payload

    # 3) 目录 API 不回显密钥材料（key_present/key_source 是允许的派生状态）。
    for path in ("/admin/providers", "/admin/jev", "/admin/requests/recent"):
        payload = client.get(path).text
        for secret in secrets:
            assert secret not in payload, path
        assert '"api_key"' not in payload, path
        assert "authorization" not in payload.lower(), path

    # 4) 已发布快照内容不含密钥材料。
    for secret in secrets:
        assert secret not in kernel_state(app).publisher.current.default_snapshot.content
    for name in derived:
        assert name not in kernel_state(app).publisher.current.default_snapshot.content
