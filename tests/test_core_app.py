"""The standalone decision kernel: no SQLite, no console, no model upstream.

Every assertion here is a kernel boundary held by the core/peripheral split:

* the decision endpoint never calls a model upstream (no ``/chat/completions``
  request leaves the kernel, whatever the request body asks for);
* constructing and serving the kernel never opens SQLite — including the
  complete graph-management API (create/update/root-token/copy/enable/default/
  disable/try), which the kernel owns without any database;
* the console and the people/provider/log APIs do not exist on the kernel;
* the configured ``logging.routepilot`` sink is wired to the kernel's HTTP
  client, so one decision really produces one event POST.
"""
import hashlib
import json
from urllib.parse import quote

import httpx
import pytest
from fastapi.testclient import TestClient

from router.api.core_app import create_core_app
from router.core_config import CoreSettings, LogSinkSettings
from router.jev.service import JevService
from router.routing.document import graph_document_bytes
from router.routing.tree import tree_from_dict
from router.store.routing_trees import GraphStorageError, RoutingTreeRepo
from tests.decision_fixtures import core_settings, kernel_app
from tests.routing_fixtures import tree_dict


class RecordingSink:
    """Deterministic in-memory decision sink for kernel tests (synchronous)."""

    def __init__(self):
        self.events = []

    def emit(self, event):
        self.events.append(event)


#: Core isolation guard scope: the routing/jev domain, the Core control modules
#: (excluding the §5.2 open-source catalog-sync trio the peripheral uses) and the
#: Core app assembly must stay free of any database driver.  The open-source
#: peripheral (``router/store``, ``router/api/routes_*``, ``router/upstream``
#: execution) legitimately keeps the SQLite Provider/Model/时段/audit catalog
#: (spec §4.3.2), so the enterprise "no sqlite3 anywhere in router/" guard is
#: scoped to the Core for the merged architecture — the genuine rule
#: "Core 不读取 SQLite" (spec §4.2 A7) is preserved exactly, not weakened.
_SQLITE_GUARD_EXCLUDED_CONTROL = frozenset({
    "consistency.py", "impacts.py", "remote_catalog_sync.py",
})
_SQLITE_GUARD_CORE_ASSEMBLY = (
    "api/core_app.py",
    "api/routes_decision.py",
    "api/routes_trees.py",
    "api/routes_jev_services.py",
    "api/routes_graph_batches.py",
    "api/internal_app.py",
)


def assert_no_sqlite_modules():
    """Core isolation: no database driver references in the Core modules."""
    from pathlib import Path

    import router

    root = Path(router.__file__).parent
    candidates = []
    for sub in ("routing", "jev"):
        candidates.extend((root / sub).rglob("*.py"))
    for path in (root / "control").rglob("*.py"):
        if path.name not in _SQLITE_GUARD_EXCLUDED_CONTROL:
            candidates.append(path)
    candidates.extend(root / name for name in _SQLITE_GUARD_CORE_ASSEMBLY)
    # The guard must not spin idle on a wrong cwd: the scan set has to exist.
    assert len(candidates) > 20, f"Core SQLite scan set empty or too small"
    offenders = [
        path for path in candidates
        if "sqlite" + "3" in path.read_text(encoding="utf-8")
    ]
    assert offenders == [], offenders


async def forbidden_http(request):
    raise AssertionError("kernel made an unexpected external request")


def _graph_document(tree_id, *, upstream, enabled=True, default=True,
                    root_token_id=5):
    root = {
        "id": "root", "type": "graph",
        "nodes": [
            {"id": "start", "type": "start"},
            {"id": "target", "type": "target", "priority": 1,
             "models": [{"model": "fast", "reasoning": None}]},
        ],
        "edges": [{"id": "e", "source": "start", "source_port": "out",
                   "target": "target", "target_port": "in_1", "condition": None}],
        "error_fallback": "target",
    }
    document = tree_dict(
        tree_id, root=root, enabled=enabled, default=default,
        root_token_id=root_token_id)
    document["backends"]["models"][0]["upstream"] = upstream
    return document


def publish_enabled_graph(app, tree_id, *, upstream):
    document = _graph_document(tree_id, upstream=upstream)
    app.state.graph_repo.create(tree_from_dict(document))
    app.state.publisher.refresh()


#: ``POST /internal/v1/trees`` DTO fields: life cycle (enabled/default) is
#: server state, so the input document deliberately excludes it.
TREE_INPUT_FIELDS = (
    "id", "name", "root", "canvas", "sticky", "timezone", "root_token_id",
    "backends", "jev", "jev_window", "time_periods",
)


def tree_input(tree_id, *, upstream="real-fast"):
    """A self-contained graph document accepted by the kernel's graph API."""
    document = _graph_document(tree_id, upstream=upstream)
    return {key: document[key] for key in TREE_INPUT_FIELDS if key in document}


def lifecycle(client, tree_id, action):
    current = client.get(f"/internal/v1/trees/{tree_id}").json()["tree"]
    return client.post(f"/internal/v1/trees/{tree_id}/{action}", json={
        "base_document_sha256": current["document_sha256"],
    })


def publish_token_graph(app, tree_id, *, upstream, root_token_id):
    """Extra enabled graph selected by root token, never the default one."""
    document = _graph_document(
        tree_id, upstream=upstream, default=False, root_token_id=root_token_id)
    app.state.graph_repo.create(tree_from_dict(document))
    app.state.publisher.refresh()


def test_core_decision_does_not_call_model_upstream(tmp_path, monkeypatch):
    upstream_calls = []

    async def transport(request):
        if request.url.path.endswith("/chat/completions"):
            upstream_calls.append(request)
            return httpx.Response(500, json={"error": "must not execute"})
        return httpx.Response(200, json={"answers": {}})

    app = kernel_app(tmp_path, transport=httpx.MockTransport(transport))
    publish_enabled_graph(app, "main", upstream="real-fast")
    client = TestClient(app)
    response = client.post("/internal/v1/route-decision",
        json={"text": "你好", "request_facts": {"has_tool_history": False}})
    assert response.status_code == 200
    assert response.json()["model"] == "real-fast"
    assert response.json()["logical_model"] == "fast"
    assert upstream_calls == []
    assert client.get("/console/index.html").status_code == 404
    assert client.get("/admin/users").status_code == 404


def test_core_needs_no_sqlite(tmp_path):
    assert_no_sqlite_modules()
    app = kernel_app(tmp_path, transport=httpx.MockTransport(forbidden_http))
    assert TestClient(app).get("/readyz").status_code in {200, 503}


def test_core_decision_path_never_touches_sqlite(tmp_path):
    assert_no_sqlite_modules()
    app = kernel_app(tmp_path, transport=httpx.MockTransport(forbidden_http))
    publish_enabled_graph(app, "main", upstream="real-fast")
    response = TestClient(app).post(
        "/internal/v1/route-decision",
        json={"text": "你好", "request_facts": {"has_tool_history": False}})
    assert response.status_code == 200
    assert response.json()["model"] == "real-fast"


def test_core_resolves_the_jev_key_from_the_managed_catalog(tmp_path, monkeypatch):
    """Key 只来自目录 ``token_id`` → token-factory；环境变量不再是来源。"""
    monkeypatch.setenv("ROUTER_JEV_API_KEY", "forbidden-old-key")
    app = kernel_app(tmp_path, transport=httpx.MockTransport(forbidden_http))
    service = JevService(id="default", base_url="http://jev.test", model="m")
    assert app.state.jev_key_for(service) == "test-jev-key"
    assert "forbidden-old-key" not in repr(app.state.jev_catalog.load())


def test_core_fails_closed_for_service_missing_from_the_catalog(tmp_path):
    from router.jev.token_factory import JevCredentialError

    app = kernel_app(tmp_path, transport=httpx.MockTransport(forbidden_http))
    service = JevService(id="ghost", base_url="http://jev.test", model="m")
    with pytest.raises(JevCredentialError) as error:
        app.state.jev_key_for(service)
    assert (error.value.status_code, error.value.code) == (422, "unknown_jev_service")


def test_core_decision_serves_no_peripheral_routes(tmp_path):
    """Only the kernel surface exists: health, readiness and the decision API."""
    app = kernel_app(tmp_path, transport=httpx.MockTransport(forbidden_http))
    publish_enabled_graph(app, "main", upstream="real-fast")
    client = TestClient(app)
    assert client.get("/healthz").json() == {"ok": True}
    assert client.get("/readyz").status_code == 200
    for method, path in (
        ("get", "/console/index.html"),
        ("get", "/admin/users"),
        ("get", "/admin/providers"),
        ("get", "/admin/models"),
        ("get", "/admin/requests/recent"),
        ("get", "/admin/logs"),
        ("post", "/v1/chat/completions"),
        ("post", "/internal/v1/chat/completions"),
    ):
        if method == "get":
            response = client.get(path)
        else:
            response = client.post(
                path, json={"model": "auto", "messages": []})
        assert response.status_code == 404, (method, path)


def test_core_app_delivers_one_decision_event_to_the_configured_sink(tmp_path):
    posts = []

    async def transport(request):
        posts.append(request)
        return httpx.Response(200, json={"ok": True})

    settings = core_settings(tmp_path, logging=LogSinkSettings(
        type="routepilot",
        url="http://console:8400/internal/v1/decision-logs",
        timeout_ms=100,
    ))
    app = kernel_app(tmp_path, settings=settings,
                     transport=httpx.MockTransport(transport))
    publish_enabled_graph(app, "main", upstream="real-fast")
    # The sink worker only runs under the app lifespan: one event drains on exit.
    with TestClient(app) as client:
        response = client.post("/internal/v1/route-decision",
            json={"text": "你好", "request_facts": {"has_tool_history": False}})
        assert response.status_code == 200
    assert len(posts) == 1
    assert str(posts[0].url) == "http://console:8400/internal/v1/decision-logs"
    event = json.loads(posts[0].content)
    assert event["event_type"] == "routepilot.decision"
    assert event["graph"]["id"] == "main"
    assert event["request"]["analysis_input"] == "你好"
    assert app.state.decision_sink.sent_events == 1


def test_kernel_owns_graph_management_without_sqlite(tmp_path):
    """create → list/get → update → root token → enable, then decide on it."""
    assert_no_sqlite_modules()
    app = kernel_app(tmp_path, transport=httpx.MockTransport(forbidden_http))
    client = TestClient(app)

    created = client.post("/internal/v1/trees", json=tree_input("main"))
    assert created.status_code == 201, created.text
    created_tree = created.json()["tree"]
    assert created_tree["id"] == "main"
    assert created_tree["enabled"] is False
    assert created_tree["default"] is False

    listed = client.get("/internal/v1/trees")
    assert listed.status_code == 200
    assert [tree["id"] for tree in listed.json()["trees"]] == ["main"]
    assert listed.json()["graph_status"]["ready"] is True

    fetched = client.get("/internal/v1/trees/main")
    assert fetched.status_code == 200
    assert fetched.json()["tree"]["id"] == "main"

    updated = client.put("/internal/v1/trees/main", json={
        "name": "内核图", "base_document_sha256": created_tree["document_sha256"]})
    assert updated.status_code == 200, updated.text
    assert updated.json()["tree"]["name"] == "内核图"
    updated_tree = updated.json()["tree"]

    bindings = client.put("/internal/v1/trees/main/root-token", json={
        "root_token_id": 2,
        "base_document_sha256": updated_tree["document_sha256"]})
    assert bindings.status_code == 200, bindings.text
    assert bindings.json()["tree"]["root_token_id"] == 2

    enabled = lifecycle(client, "main", "enable")
    assert enabled.status_code == 200, enabled.text
    trees = {tree["id"]: tree for tree in enabled.json()["trees"]}
    assert trees["main"]["enabled"] is True
    assert trees["main"]["default"] is True

    decision = client.post("/internal/v1/route-decision",
        json={"text": "你好", "request_facts": {"has_tool_history": False}})
    assert decision.status_code == 200
    assert decision.json()["tree_id"] == "main"
    assert decision.json()["model"] == "real-fast"
    assert decision.json()["graph_selection"] == "default"

    token_decision = client.post(
        "/internal/v1/route-decision",
        headers={"X-SR-Token-ID": "2"},
        json={"text": "你好", "request_facts": {"has_tool_history": False}})
    assert token_decision.status_code == 200
    assert token_decision.json()["tree_id"] == "main"
    assert token_decision.json()["graph_selection"] == "token"


def test_kernel_copy_default_and_disable_graphs_without_sqlite(tmp_path):
    """copy → set_default → decision follows it → disable rules + 409 mapping."""
    assert_no_sqlite_modules()
    app = kernel_app(tmp_path, transport=httpx.MockTransport(forbidden_http))
    client = TestClient(app)
    assert client.post(
        "/internal/v1/trees", json=tree_input("main")).status_code == 201
    assert lifecycle(client, "main", "enable").status_code == 200

    copied = client.post(
        "/internal/v1/trees/main/copy", json={"id": "copy", "name": "副本"})
    assert copied.status_code == 201, copied.text
    assert copied.json()["tree"]["id"] == "copy"
    assert copied.json()["tree"]["enabled"] is False
    # 2026-12-07 起复制只创建「待配置副本」：主 KEY 与 target/runtime 模型都被
    # 清空（docs/superpowers/specs/2026-12-07-canvas-copy-draft-enable-design.md）。
    # 这里把源图的完整配置重新保存到副本上并换一个独立主 KEY，再让它成为默认图。
    source = tree_input("main")
    rebuilt = client.put("/internal/v1/trees/copy", json={
        "root_token_id": 6,
        "root": source["root"],
        "backends": source["backends"],
        "base_document_sha256": copied.json()["tree"]["document_sha256"],
    })
    assert rebuilt.status_code == 200, rebuilt.text

    default = lifecycle(client, "copy", "default")
    assert default.status_code == 200, default.text
    trees = {tree["id"]: tree for tree in default.json()["trees"]}
    assert trees["copy"]["default"] is True
    assert trees["copy"]["enabled"] is True
    assert trees["main"]["default"] is False
    assert trees["main"]["enabled"] is True

    decision = client.post("/internal/v1/route-decision",
        json={"text": "你好", "request_facts": {"has_tool_history": False}})
    assert decision.status_code == 200
    assert decision.json()["tree_id"] == "copy"

    # The default graph cannot be disabled while another enabled graph remains.
    blocked = client.post("/internal/v1/trees/copy/disable")
    assert blocked.status_code == 409
    assert blocked.json()["detail"]["code"] == "default_graph_required"

    assert client.post("/internal/v1/trees/main/disable").status_code == 200
    assert client.post("/internal/v1/trees/copy/disable").status_code == 200
    assert client.post(
        "/internal/v1/route-decision",
        json={"text": "你好", "request_facts": {"has_tool_history": False}},
    ).status_code == 503


def test_kernel_enable_rejects_a_stale_document_baseline(tmp_path):
    app = kernel_app(tmp_path, transport=httpx.MockTransport(forbidden_http))
    client = TestClient(app)
    assert client.post("/internal/v1/trees", json=tree_input("main")).status_code == 201

    conflict = client.post("/internal/v1/trees/main/enable", json={
        "base_document_sha256": "0" * 64,
    })

    assert conflict.status_code == 409, conflict.text
    assert conflict.json()["detail"]["code"] == "graph_conflict"
    assert client.get("/internal/v1/trees/main").json()["tree"]["enabled"] is False


def test_kernel_try_dry_run_without_sqlite(tmp_path):
    """Draft try works without SQLite and never logs events; text-only is 422."""
    assert_no_sqlite_modules()
    app = kernel_app(tmp_path, transport=httpx.MockTransport(forbidden_http))
    sink = RecordingSink()
    app.state.decision_sink = sink
    client = TestClient(app)

    # No graph published yet: the draft guard answers 422 without touching the engine.
    no_graph = client.post("/internal/v1/try",
        json={"text": "你好", "request_facts": {"has_tool_history": False}})
    assert no_graph.status_code == 422
    assert no_graph.json()["detail"] == "try needs root or tree_id"

    document = _graph_document("main", upstream="real-fast")
    draft = client.post("/internal/v1/try", json={
        "root": document["root"],
        "backends": document["backends"],
        "jev": document["jev"],
        "jev_window": document["jev_window"],
        "time_periods": document["time_periods"],
        "text": "你好",
        "request_facts": {"has_tool_history": False},
    })
    assert draft.status_code == 200, draft.text
    payload = draft.json()
    assert payload["outcome"]["type"] == "hit"
    assert payload["outcome"]["model"] == "fast"
    assert payload["draft"] is True
    assert payload["warnings"] == []
    # 管理面试算不是真实决策：不产生决策事件。
    assert sink.events == []

    assert client.post(
        "/internal/v1/trees", json=tree_input("main")).status_code == 201
    assert lifecycle(client, "main", "enable").status_code == 200
    # 启用图不改变 try 契约：text-only 依旧 422，按图选择只属于生产决策端点。
    still = client.post("/internal/v1/try",
        json={"text": "你好", "request_facts": {"has_tool_history": False}})
    assert still.status_code == 422
    assert still.json()["detail"] == "try needs root or tree_id"
    assert sink.events == []


# --------------------------------------------------------------------------- #
# Retired kernel JEV-test contract: the managed catalog API replaces it
# --------------------------------------------------------------------------- #
def test_retired_jev_test_route_is_gone(tmp_path):
    """``POST /internal/v1/jev-test`` 已删除；目录管理面在 ``/jev-services*``。"""
    app = kernel_app(tmp_path, transport=httpx.MockTransport(forbidden_http))
    response = TestClient(app).post(
        "/internal/v1/jev-test", json={"service_id": "default", "text": "hi"})
    assert response.status_code == 404
