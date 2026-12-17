"""Peripheral graph-management proxy: ten explicit routes, verbatim kernel replies.

Task 6 keeps the local graph routes mounted in ``create_app()`` (the mount swap
plus the console two-service harness belongs to Task 8), so this file exercises
the proxy router in a dedicated app that mirrors the peripheral boundary: the
real ``_install_admin_auth`` middleware, one SQLite connection for the audit row
and an injected ``CoreClient`` transport.

Pinned contract:

* exactly ten explicit routes are proxied (no catch-all): method, path and JSON
  body reach the kernel unchanged, and the kernel status/body come back verbatim
  (409 ``graph_conflict``, 422 issue arrays, 503 ``graph_storage_error`` ...);
* a non-dict kernel body is wrapped under ``detail``;
* the browser session credential never becomes a kernel ``Authorization`` header;
* the real admin middleware still rejects unauthenticated proxy calls with 401;
* each successful mutation appends one peripheral ``changes`` row, and an audit
  failure can never fail the proxied write;
* the real ``create_app`` wires ``app.state.core`` on its own HTTP client (the
  browser ``transport`` is not reused), closes it in the lifespan, stops mounting
  the kernel decision endpoint, and moves the decision-log receiver off the
  public listener onto the peripheral's internal app.
"""
import json
from contextlib import asynccontextmanager
from pathlib import Path

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from router.api.app import _install_admin_auth, create_app
from router.api.internal_app import create_internal_app
from router.api.root_token_guard import referenced_models
from router.api.routes_core_proxy import router as core_proxy_router
from router.config import Settings
from router.core_client import CoreClient
from router.store.db import connect, migrate
from router.store.repositories import ChangeRepo, SessionRepo, UserRepo
from tests.decision_fixtures import async_test, valid_event
from tests.routing_fixtures import test_settings

TREE = {
    "id": "main", "name": "", "enabled": False, "default": False,
    "departments": [], "tree_revision": "t" * 64, "document_sha256": "a" * 64,
}
TREE_REVISION = TREE["tree_revision"]


def tree_body(**overrides):
    return {"tree": dict(TREE, **overrides)}


class FakeCore:
    """Async transport handler standing in for the kernel HTTP API."""

    def __init__(self, replies=None):
        self.calls: list[dict] = []
        self.replies = dict(replies or {})

    def reply(self, method, path, status, body):
        self.replies[(method, path)] = (status, body)

    async def __call__(self, request):
        self.calls.append({
            "method": request.method,
            "path": request.url.path,
            "headers": dict(request.headers),
            "body": json.loads(request.content) if request.content else None,
        })
        # 未声明的路径按「内核里没有该文档」处理：凭据守卫读到 404 就交给转发
        # 路径本身，测试不需要为每个守卫预备一次 GET。
        status, payload = self.replies.get(
            (request.method, request.url.path),
            (404, {"detail": "not found"}))
        return httpx.Response(status, json=payload)


def proxy_app(tmp_path, handler, *, user_auth=False, settings_overrides=None,
              tf_transport=None) -> FastAPI:
    """Dedicated peripheral app: real admin gate + proxy router mounted at /admin.

    ``settings_overrides``/``tf_transport`` wire the optional token-factory
    boundary exactly like ``create_app`` does: the root guard calls
    token-factory through ``app.state.http`` and reads the kernel document
    through ``app.state.core``.  Default = TF configured by ``test_settings``;
    guard-degradation cases pass ``token_factory_base_url=""`` explicitly.
    """
    overrides = dict(settings_overrides or {})
    settings = test_settings(tmp_path, user_auth=user_auth, **overrides)
    conn = connect(settings.db_path)
    try:
        migrate(conn)
        if user_auth:
            UserRepo(conn).seed_admin(settings.admin_email, settings.admin_password)
    finally:
        conn.close()

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        try:
            yield
        finally:
            await app.state.core.aclose()
            await app.state.http.aclose()

    app = FastAPI(lifespan=lifespan)
    app.state.settings = settings
    # Same wiring as create_app: the client owns its HTTP client, fed here by a
    # MockTransport so every kernel call is observable.
    app.state.core = CoreClient(
        settings.core_url,
        http=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
        timeout_seconds=settings.core_timeout_seconds,
    )
    # The root guard reads the token catalog through app.state.http (the same
    # client routes_token_factory uses) and caches it here; create_app wires
    # these, so the dedicated proxy app mirrors them.
    app.state.http = httpx.AsyncClient(transport=tf_transport, timeout=10.0)
    app.state.token_model_cache = {}
    app.state.token_catalog_cache = {}
    _install_admin_auth(app, settings)
    app.include_router(core_proxy_router, prefix="/admin")
    return app


def _core_path(peripheral_path: str) -> str:
    return "/internal/v1" + peripheral_path.removeprefix("/admin")


def _new_session_token(app: FastAPI) -> str:
    conn = connect(app.state.settings.db_path)
    try:
        admin = UserRepo(conn).list()[0]
        token, _expires_at = SessionRepo(conn).create(admin["id"], ttl_hours=1)
    finally:
        conn.close()
    return token


def _changes(app: FastAPI) -> list[dict]:
    conn = connect(app.state.settings.db_path)
    try:
        return ChangeRepo(conn).list()
    finally:
        conn.close()


# --------------------------------------------------------------------------- #
# Ten explicit routes: path/method/body in, status/body out — nothing else.
# --------------------------------------------------------------------------- #
PARITY_CASES = [
    ("GET", "/admin/trees", None, 200,
     {"trees": [TREE], "snapshot_revision": "", "graph_status": {"ready": True}}),
    ("POST", "/admin/trees", {"name": "main"}, 201, tree_body()),
    ("GET", "/admin/trees/main", None, 200, tree_body()),
    ("PUT", "/admin/trees/main", {"name": "内核图", "base_document_sha256": "a" * 64},
     200, tree_body(name="内核图")),
    ("DELETE", "/admin/trees/main", {"base_document_sha256": "a" * 64}, 200,
     {"deleted": "main"}),
    ("POST", "/admin/trees/main/copy", {"id": "copy"}, 201, tree_body(id="copy")),
    ("POST", "/admin/trees/main/enable", None, 200, {"trees": [TREE]}),
    ("POST", "/admin/trees/main/disable", None, 200, {"trees": []}),
    ("PUT", "/admin/trees/main/root-token", {"root_token_id": 2},
     200, tree_body(root_token_id=2)),
    ("POST", "/admin/trees/main/default", None, 200, {"trees": [TREE]}),
    ("POST", "/admin/try", {"tree_id": "main", "text": "你好"}, 200,
     {"outcome": {"type": "hit", "model": "real-fast"}, "draft": False}),
]


@pytest.mark.parametrize("method,path,body,status,expected", PARITY_CASES)
def test_proxy_forwards_each_management_route_verbatim(
        tmp_path, method, path, body, status, expected):
    core_path = _core_path(path)
    fake = FakeCore({(method, core_path): (status, expected)})
    app = proxy_app(tmp_path, fake)
    with TestClient(app) as client:
        response = client.request(method, path, json=body)
    assert response.status_code == status, response.text
    assert response.json() == expected
    # 被转发的写是 (method, core_path) 那一次调用；root guard 可能对启用/换绑/
    # 已启用保存先做一次只读的当前文档 GET（spec §7.2 的外围校验数据来源）。
    forwarded = [call for call in fake.calls
                 if (call["method"], call["path"]) == (method, core_path)]
    assert len(forwarded) == 1
    assert forwarded[0]["body"] == body
    for extra in fake.calls:
        if (extra["method"], extra["path"]) != (method, core_path):
            # 守卫的额外调用只能是只读文档读取，绝不是第二次写。
            assert extra["method"] == "GET", extra


ERROR_CASES = [
    ("PUT", "/admin/trees/main", {"name": "x"},
     409, {"detail": {
         "code": "graph_conflict", "actual_document_sha256": "b" * 64}}),
    ("PUT", "/admin/trees/main/root-token", {"root_token_id": 2},
     422, {"detail": [{
         "code": "graph_parse_error", "zh": "图解析失败", "en": "Graph parse failed",
         "node_id": None, "edge_id": None, "port": None, "level": "error",
         "params": {}}]}),
    ("POST", "/admin/trees/main/disable", None,
     503, {"detail": {"code": "graph_storage_error", "message": "read only"}}),
    ("POST", "/admin/try", {"text": "你好"}, 503, {"detail": "no_active_tree"}),
]


@pytest.mark.parametrize("method,path,body,status,expected", ERROR_CASES)
def test_proxy_preserves_kernel_error_status_and_detail(
        tmp_path, method, path, body, status, expected):
    core_path = _core_path(path)
    fake = FakeCore({(method, core_path): (status, expected)})
    app = proxy_app(tmp_path, fake)
    with TestClient(app) as client:
        response = client.request(method, path, json=body)
    assert response.status_code == status
    assert response.json() == expected


def test_proxy_wraps_a_non_dict_kernel_body_under_detail(tmp_path):
    fake = FakeCore({("GET", "/internal/v1/trees"): (200, ["unexpected"])})
    app = proxy_app(tmp_path, fake)
    with TestClient(app) as client:
        response = client.get("/admin/trees")
    assert response.status_code == 200
    assert response.json() == {"detail": ["unexpected"]}


def test_proxy_answers_503_when_the_kernel_is_unreachable(tmp_path):
    async def unreachable(request):
        raise httpx.ConnectError("kernel down", request=request)

    app = proxy_app(tmp_path, unreachable)
    with TestClient(app) as client:
        response = client.get("/admin/trees")
    assert response.status_code == 503
    assert response.json() == {"detail": {"code": "core_unavailable"}}


def test_proxy_exposes_exactly_the_eleven_management_routes():
    """No catch-all: the mounted surface is the explicit management contract.

    v7 内核契约：``/departments`` 已随部门选图退役，换成 ``/root-token``（主 KEY
    绑定）与 ``DELETE /trees/{id}``；仍是显式十一条，没有 catch-all。
    """
    registered = {
        (method, route.path)
        for route in core_proxy_router.routes
        for method in route.methods
    }
    assert registered == {
        ("GET", "/trees"),
        ("POST", "/trees"),
        ("GET", "/trees/{tree_id}"),
        ("PUT", "/trees/{tree_id}"),
        ("DELETE", "/trees/{tree_id}"),
        ("POST", "/trees/{tree_id}/copy"),
        ("POST", "/trees/{tree_id}/enable"),
        ("POST", "/trees/{tree_id}/disable"),
        ("PUT", "/trees/{tree_id}/root-token"),
        ("POST", "/trees/{tree_id}/default"),
        ("POST", "/try"),
    }


def test_proxy_is_not_a_catch_all(tmp_path):
    fake = FakeCore()
    app = proxy_app(tmp_path, fake)
    with TestClient(app) as client:
        # A peripheral-only path stays 404 and a non-proxied method stays 405:
        # neither is forwarded to the kernel.  (DELETE /trees/{id} IS proxied in
        # v7, so the 405 probe uses a method the proxy never mounts.)
        assert client.get("/admin/models").status_code == 404
        assert client.patch("/admin/trees/main").status_code == 405
    assert fake.calls == []


# --------------------------------------------------------------------------- #
# Peripheral audit rows: one ``changes`` row per successful mutation.
# --------------------------------------------------------------------------- #
AUDIT_CASES = [
    ("POST", "/admin/trees", {"name": "main"}, 201, tree_body(),
     "create", {"id": "main"}),
    ("PUT", "/admin/trees/main", {"name": "x"}, 200, tree_body(name="x"),
     "update", {"id": "main", "tree_revision": TREE_REVISION}),
    ("PUT", "/admin/trees/main/root-token", {"root_token_id": 2}, 200,
     tree_body(root_token_id=2),
     "update", {"id": "main", "tree_revision": TREE_REVISION}),
    ("DELETE", "/admin/trees/main", {"base_document_sha256": "a" * 64}, 200,
     {"deleted": "main"}, "delete", {"id": "main"}),
    ("POST", "/admin/trees/main/copy", {"id": "copy"}, 201,
     tree_body(id="copy"), "copy", {"source": "main", "id": "copy"}),
    ("POST", "/admin/trees/main/enable", None, 200, {"trees": [TREE]},
     "enable", {"id": "main"}),
    ("POST", "/admin/trees/main/disable", None, 200, {"trees": []},
     "disable", {"id": "main"}),
    ("POST", "/admin/trees/main/default", None, 200, {"trees": [TREE]},
     "set_default", {"id": "main"}),
]


@pytest.mark.parametrize(
    "method,path,body,status,core_body,action,detail", AUDIT_CASES)
def test_successful_mutation_records_one_peripheral_audit_row(
        tmp_path, method, path, body, status, core_body, action, detail):
    core_path = _core_path(path)
    fake = FakeCore({(method, core_path): (status, core_body)})
    app = proxy_app(tmp_path, fake)
    with TestClient(app) as client:
        response = client.request(method, path, json=body)
    assert response.status_code == status
    assert response.json() == core_body
    rows = _changes(app)
    assert len(rows) == 1
    assert rows[0]["kind"] == "tree"
    assert rows[0]["detail"] == {"action": action, **detail}


def test_reads_and_dry_run_write_no_audit_row(tmp_path):
    fake = FakeCore()
    fake.reply("GET", "/internal/v1/trees", 200, {"trees": []})
    fake.reply("GET", "/internal/v1/trees/main", 200, tree_body())
    fake.reply("POST", "/internal/v1/try", 200, {"outcome": {"type": "hit"}})
    app = proxy_app(tmp_path, fake)
    with TestClient(app) as client:
        assert client.get("/admin/trees").status_code == 200
        assert client.get("/admin/trees/main").status_code == 200
        assert client.post("/admin/try", json={"text": "你好"}).status_code == 200
    assert _changes(app) == []


def test_kernel_error_writes_no_audit_row(tmp_path):
    fake = FakeCore({("POST", "/internal/v1/trees"): (
        409, {"detail": {"code": "graph_already_exists", "tree_id": "main"}})})
    app = proxy_app(tmp_path, fake)
    with TestClient(app) as client:
        response = client.post("/admin/trees", json={"id": "main"})
    assert response.status_code == 409
    assert _changes(app) == []


def test_audit_failure_never_fails_the_proxied_write(tmp_path):
    fake = FakeCore({("POST", "/internal/v1/trees"): (201, tree_body())})
    app = proxy_app(tmp_path, fake)
    conn = connect(app.state.settings.db_path)
    try:
        conn.execute("DROP TABLE changes")
        conn.commit()
    finally:
        conn.close()
    with TestClient(app) as client:
        response = client.post("/admin/trees", json={"name": "main"})
    # The peripheral audit row failed, but the kernel write already happened and
    # its reply is returned unchanged.
    assert response.status_code == 201
    assert response.json() == tree_body()
    assert len(fake.calls) == 1


# --------------------------------------------------------------------------- #
# Real admin auth gate in front of the proxy: 401 without a session.
# --------------------------------------------------------------------------- #
def test_proxy_requires_a_real_admin_session(tmp_path):
    fake = FakeCore()
    fake.reply("GET", "/internal/v1/trees", 200, {"trees": []})
    app = proxy_app(tmp_path, fake, user_auth=True)
    token = _new_session_token(app)
    with TestClient(app) as client:
        unauthorized = client.get("/admin/trees")
        assert unauthorized.status_code == 401
        assert unauthorized.json() == {
            "detail": "unauthorized: /admin requires login"}
        assert unauthorized.headers["www-authenticate"] == "Bearer"
        assert fake.calls == []

        authorized = client.get(
            "/admin/trees", headers={"Authorization": f"Bearer {token}"})
        assert authorized.status_code == 200
        assert authorized.json() == {"trees": []}
    assert len(fake.calls) == 1


def test_browser_session_credential_is_never_forwarded_to_the_kernel(tmp_path):
    fake = FakeCore()
    fake.reply("POST", "/internal/v1/trees", 201, tree_body())
    app = proxy_app(tmp_path, fake, user_auth=True)
    token = _new_session_token(app)
    with TestClient(app) as client:
        response = client.post(
            "/admin/trees",
            headers={"Authorization": f"Bearer {token}"},
            json={"name": "main"},
        )
    assert response.status_code == 201
    assert len(fake.calls) == 1
    headers = fake.calls[0]["headers"]
    assert "authorization" not in headers
    assert "cookie" not in headers
    assert token not in json.dumps(headers)


# --------------------------------------------------------------------------- #
# Real create_app wiring (local graph mounts stay until Task 8's swap).
# --------------------------------------------------------------------------- #
def test_create_app_builds_an_independent_core_client(tmp_path):
    core_calls = []

    async def core_handler(request):
        core_calls.append(str(request.url))
        return httpx.Response(200, json={"trees": []})

    app = create_app(
        test_settings(
            # user_auth=False：本用例钉的是 CoreClient 独立装配，不是会话门
            # （会话门由 test_proxy_requires_a_real_admin_session 钉住）。
            tmp_path, core_url="http://kernel:8400", core_timeout_seconds=7.5,
            user_auth=False),
        transport=httpx.MockTransport(
            lambda request: httpx.Response(200, json={"choices": []})),
        core_transport=httpx.MockTransport(core_handler),
    )
    assert isinstance(app.state.core, CoreClient)
    assert app.state.core.base_url == "http://kernel:8400"
    assert app.state.core.timeout_seconds == 7.5
    # The core client owns a separate AsyncClient: the browser/provider transport
    # (and its pool) is never shared with the kernel management plane.
    assert app.state.core.http is not app.state.http
    with TestClient(app) as client:
        # create_app mounts the graph proxy: the same call reaches the kernel
        # management plane through the dedicated client.
        assert client.get("/admin/trees").json()["trees"] == []
        assert core_calls == ["http://kernel:8400/internal/v1/trees"]
    assert app.state.core.http.is_closed
    assert app.state.http.is_closed


@async_test
async def test_create_app_core_client_uses_the_injected_core_transport(tmp_path):
    """The production wiring really routes management calls through core_transport."""
    core_calls = []

    async def core_handler(request):
        core_calls.append((request.method, request.url.path))
        return httpx.Response(
            200, json={"trees": [], "graph_status": {"ready": True}})

    app = create_app(
        test_settings(tmp_path, core_url="http://kernel:8400"),
        transport=httpx.MockTransport(
            lambda request: httpx.Response(200, json={"choices": []})),
        core_transport=httpx.MockTransport(core_handler),
    )
    try:
        status, body = await app.state.core.admin_json("GET", "/trees")
    finally:
        await app.state.core.aclose()
        await app.state.http.aclose()
    assert status == 200
    assert body == {"trees": [], "graph_status": {"ready": True}}
    assert core_calls == [("GET", "/internal/v1/trees")]


def test_peripheral_does_not_mount_the_kernel_decision_endpoint(tmp_path):
    app = create_app(
        test_settings(tmp_path),
        transport=httpx.MockTransport(
            lambda request: httpx.Response(200, json={"choices": []})),
    )
    client = TestClient(app)
    decision = client.post(
        "/internal/v1/route-decision",
        json={"model": "auto", "messages": [{"role": "user", "content": "你好"}]})
    assert decision.status_code == 404
    # I5: the decision-log receiver is not on the public console listener at all;
    # the kernel posts to the peripheral's separate internal listener.
    assert client.post(
        "/internal/v1/decision-logs", json=valid_event()).status_code == 404
    internal = TestClient(create_internal_app(app.state.decision_logs))
    received = internal.post("/internal/v1/decision-logs", json=valid_event())
    assert received.status_code == 200
    assert received.json() == {"ok": True}


def test_settings_core_defaults_and_environment(monkeypatch):
    for name in ("ROUTER_CORE_URL", "ROUTER_CORE_TIMEOUT_SECONDS"):
        monkeypatch.delenv(name, raising=False)
    settings = Settings.from_env()
    assert settings.core_url == "http://127.0.0.1:8400"
    assert settings.core_timeout_seconds == 60.0

    monkeypatch.setenv("ROUTER_CORE_URL", "http://kernel:9000")
    monkeypatch.setenv("ROUTER_CORE_TIMEOUT_SECONDS", "4.5")
    settings = Settings.from_env()
    assert settings.core_url == "http://kernel:9000"
    assert settings.core_timeout_seconds == 4.5


# --------------------------------------------------------------------------- #
# 开源保留的内核图批次端点：必须走 v7 新提交协议（Task 5）。
# --------------------------------------------------------------------------- #
def test_graph_batch_route_uses_route_set_committer():
    source = Path("router/api/routes_graph_batches.py").read_text()
    assert "RouteSetCommitter" in source
    assert "stage_updates" in source
    assert "SnapshotPublisher(app" not in source
    assert "graph_batch_committed" in source


# --------------------------------------------------------------------------- #
# Root guard (spec §7.2): enable / root-token / enabled-save are validated
# against the bound main KEY before the write reaches the kernel.  The guard is
# preserved by the merged proxy; these cases pin that it is real (fail closed),
# not a no-op.  A fake token-factory keeps it deterministic; the 422 uses the
# kernel's Issue envelope so the console keeps one renderer.
# --------------------------------------------------------------------------- #
TF_SETTINGS = {
    "token_factory_base_url": "http://tf.test:8881",
    "token_factory_admin_token": "tf-admin-secret",
    "token_factory_timeout_seconds": 5.0,
}


def _tf_token(token_id, *, parent_id=0, token_type=0, status=1,
              expired_time=-1, sub_tokens=None):
    """One token-factory list row (same shape as tests/test_token_factory_routes)."""
    row = {
        "id": token_id, "user_id": 1, "key": f"sk-masked-{token_id}-xxxxxxxx",
        "token_type": token_type, "status": status, "name": f"token-{token_id}",
        "expired_time": expired_time, "unlimited_quota": True,
        "model_limits_enabled": True, "model_limits": "/2,/5",
        "department": "", "parent_id": parent_id, "is_system": False,
    }
    if sub_tokens is not None:
        row["sub_tokens"] = sub_tokens
    return row


def _tf_models(*model_ids: str) -> list[dict]:
    return [{"id": model_id, "object": "model",
             "supported_endpoint_types": ["openai", "systemone"]}
            for model_id in model_ids]


def _tf_transport(tokens, models_by_token, *, list_status=200, down=False):
    """Fake token-factory: paginated token list + per-token key + /v1/models."""
    def handler(request: httpx.Request):
        if down:
            raise httpx.ConnectError("token-factory down", request=request)
        path = request.url.path
        if path == "/api/v1/api-gateway/token/":
            if list_status >= 400:
                return httpx.Response(list_status, json={"success": False})
            return httpx.Response(200, json={"success": True, "data": {
                "page": 1, "page_size": 100, "total": len(tokens),
                "items": tokens,
            }})
        if path.startswith("/api/v1/api-gateway/token/") and path.endswith("/key"):
            token_id = int(path.split("/")[-2])
            return httpx.Response(200, json={
                "success": True, "data": {"key": f"sk-live-{token_id}"}})
        if path == "/v1/models":
            auth = request.headers.get("authorization", "")
            suffix = auth.rsplit("-", 1)[-1]
            token_id = int(suffix) if suffix.isdigit() else 0
            return httpx.Response(200, json={
                "data": models_by_token.get(token_id, []), "object": "list"})
        return httpx.Response(404, json={"message": "not found"})
    return httpx.MockTransport(handler)


def tree_document(*, tree_id="grid", enabled=True, root_token_id=7,
                  targets=(("d1-2b",),)) -> dict:
    """Kernel ``GET /trees/{id}`` reply: a full v7 document for the guard."""
    nodes = [{"id": "start", "type": "start"}]
    run_models: list[dict] = []
    for index, models in enumerate(targets):
        nodes.append({
            "id": f"target{index}", "type": "target", "priority": index + 1,
            "models": [{"model": model, "reasoning": None} for model in models],
        })
        run_models.extend({"id": model} for model in models)
    return {"tree": {
        "id": tree_id, "name": "", "enabled": enabled, "default": False,
        "root_token_id": root_token_id, "time_periods": [],
        "jev_window": {"input_tokens": 0, "context_tokens": 0},
        "jev": None,
        "backends": {"providers": [], "models": run_models},
        "root": {"id": "root", "type": "graph", "nodes": nodes, "edges": []},
        "tree_revision": "t" * 64, "document_sha256": "a" * 64,
    }}


def _guarded_app(tmp_path, fake, *, tokens=None, models_by_token=None,
                 list_status=200, down=False, tf_configured=True) -> FastAPI:
    """Proxy app with token-factory configured (guard active) or not."""
    overrides = dict(TF_SETTINGS) if tf_configured else {
        "token_factory_base_url": "", "token_factory_admin_token": ""}
    return proxy_app(
        tmp_path, fake, settings_overrides=overrides,
        tf_transport=_tf_transport(
            tokens or [], models_by_token or {},
            list_status=list_status, down=down),
    )


def _core_calls(fake: FakeCore) -> list[tuple[str, str]]:
    return [(call["method"], call["path"]) for call in fake.calls]


def test_referenced_models_covers_targets_and_run_models_but_not_jev():
    """JEV is a separate service: its model must never join the root check."""
    document = tree_document(targets=(("d1-2b", "qwen3.8-27b"),))["tree"]
    assert referenced_models(document) == {
        "d1-2b": "d1-2b", "qwen3.8-27b": "qwen3.8-27b"}


def test_enable_blocked_when_root_is_sub_key(tmp_path):
    """A sub KEY (parent_id != 0) can never be a canvas main KEY (fail closed)."""
    fake = FakeCore({
        ("GET", "/internal/v1/trees/grid"): (200, tree_document(root_token_id=7)),
    })
    app = _guarded_app(
        tmp_path, fake,
        tokens=[_tf_token(2, sub_tokens=[_tf_token(7, parent_id=2)])],
        models_by_token={7: _tf_models("d1-2b", "auto")})
    with TestClient(app) as client:
        response = client.post("/admin/trees/grid/enable")
    assert response.status_code == 422, response.text
    issue = response.json()["detail"][0]
    assert issue["code"] == "root_token_is_sub"
    assert issue["params"] == {"root_token_id": 7}
    # Fail closed: the enable write is never forwarded after a guard rejection.
    assert _core_calls(fake) == [("GET", "/internal/v1/trees/grid")]


def test_enable_blocked_without_auto(tmp_path):
    """The raw /v1/models must contain auto (captured pre-filter)."""
    fake = FakeCore({
        ("GET", "/internal/v1/trees/grid"): (200, tree_document(root_token_id=3)),
    })
    app = _guarded_app(
        tmp_path, fake, tokens=[_tf_token(3)],
        models_by_token={3: _tf_models("d1-2b")})
    with TestClient(app) as client:
        response = client.post("/admin/trees/grid/enable")
    assert response.status_code == 422, response.text
    issue = response.json()["detail"][0]
    assert issue["code"] == "root_token_no_auto"
    assert issue["params"] == {"root_token_id": 3}
    assert _core_calls(fake) == [("GET", "/internal/v1/trees/grid")]


def test_enable_allows_logical_model_whose_upstream_is_allowed(tmp_path):
    """The KEY qualifies upstreams; the canvas logical id maps to its upstream."""
    fake = FakeCore({
        ("GET", "/internal/v1/trees/grid"): (
            200, tree_document(root_token_id=2, targets=(("d1-2b",),))),
        ("POST", "/internal/v1/trees/grid/enable"): (200, {"trees": []}),
    })
    app = _guarded_app(
        tmp_path, fake, tokens=[_tf_token(2)],
        models_by_token={2: _tf_models("d1-2b", "auto")})
    with TestClient(app) as client:
        response = client.post("/admin/trees/grid/enable")
    assert response.status_code == 200, response.text
    # Guard passed → the enable write is forwarded (with the document baseline).
    assert ("POST", "/internal/v1/trees/grid/enable") in _core_calls(fake)


def test_enable_fails_closed_when_tf_unreachable(tmp_path, caplog):
    """TF configured but down → 503 with the TF error code; write not forwarded."""
    fake = FakeCore({
        ("GET", "/internal/v1/trees/grid"): (200, tree_document(root_token_id=2)),
    })
    app = _guarded_app(tmp_path, fake, tokens=[_tf_token(2)],
                       models_by_token={2: _tf_models("d1-2b", "auto")},
                       down=True)
    with TestClient(app) as client:
        response = client.post("/admin/trees/grid/enable")
    assert response.status_code == 503, response.text
    assert response.json() == {"detail": "token_factory_unavailable"}
    assert _core_calls(fake) == [("GET", "/internal/v1/trees/grid")]


def test_enable_skips_root_guard_when_tf_unconfigured(tmp_path, caplog):
    """TF unconfigured → root/model guard skips (enable allowed), warning logged."""
    fake = FakeCore({
        ("GET", "/internal/v1/trees/grid"): (200, tree_document(root_token_id=2)),
        ("POST", "/internal/v1/trees/grid/enable"): (200, {"trees": []}),
    })
    app = _guarded_app(tmp_path, fake, tf_configured=False)
    with TestClient(app) as client:
        response = client.post("/admin/trees/grid/enable")
    assert response.status_code == 200, response.text
    assert ("POST", "/internal/v1/trees/grid/enable") in _core_calls(fake)
    assert "TF unconfigured: enable root guard skipped" in caplog.text
