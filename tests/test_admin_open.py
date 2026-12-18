"""The open-source peripheral ``/admin`` keeps its account gate (spec §4.3.4/§8).

The enterprise "open admin" product cut is **not** imported (Global Constraints:
保留开源 Console、登录/账号、口令安全修复、Provider/Model/时段/审计).  The merged
peripheral therefore preserves the open-source account/session system, the
console static mount and the SQLite catalog behind ``/admin``.  This file pins
the merged-app contract that corresponds to the enterprise file's security
boundary:

* every ``/admin`` business endpoint requires an open-source session (401
  without one; it answers with its business payload once logged in);
* the account endpoints are **preserved, not retired**: ``/admin/login`` mints
  a session, ``/admin/me`` reads it back, ``/admin/users`` is admin-only;
* the console static mount is preserved (``/console/index.html``, ``/``
  redirect);
* the browser session credential is never forwarded to the kernel — the
  anti-leak boundary the enterprise file also pinned (the graph proxy never
  sends it to Core);
* ``/v1`` is the data plane: it keeps its business answer, never a RoutePilot
  401/403;
* with ``user_auth=False`` the gate is explicitly off (login is refused, no
  session is ever minted) — the "open admin" mode survives only as an explicit
  configuration.
"""

import httpx
from fastapi.testclient import TestClient

from router.api.app import create_app
from tests.routing_fixtures import (
    admin_session,
    core_app_for,
    portable_tree_dict,
    test_settings,
)

#: Business endpoints that must answer 401 without a session and their business
#: payload once logged in (never 401/403 for an authenticated admin).
GATED_BUSINESS_PATHS = (
    "/admin/trees",
    "/admin/jev",
    "/admin/providers",
    "/admin/models",
    "/admin/time-periods",
    "/admin/requests/recent",
)


def _app(tmp_path, **overrides):
    """Real peripheral app with a fake model upstream and the in-process kernel."""
    return create_app(
        test_settings(tmp_path, **overrides),
        transport=httpx.MockTransport(
            lambda r: httpx.Response(200, json={"choices": []})),
        core_transport=core_app_for(tmp_path))


def test_admin_business_apis_require_a_console_session(tmp_path):
    """业务面全部要会话：无凭据 401；登录后给业务答案（不是 401/403）。"""
    app = _app(tmp_path)
    anon = TestClient(app)
    for path in GATED_BUSINESS_PATHS:
        response = anon.get(path)
        assert response.status_code == 401, path
        assert response.json() == {"detail": "unauthorized: /admin requires login"}

    client = TestClient(app)
    admin_session(client)
    for path in GATED_BUSINESS_PATHS:
        response = client.get(path)
        assert response.status_code == 200, (path, response.text)


def test_account_endpoints_are_preserved_not_retired(tmp_path):
    """开源账号/会话保留：login 签发、me 回读、users 仅 admin（企业裁剪未导入）。"""
    app = _app(tmp_path)
    client = TestClient(app)
    token = admin_session(client)
    assert token

    me = client.get("/admin/me")
    assert me.status_code == 200, me.text
    assert me.json()["email"]

    users = client.get("/admin/users")
    assert users.status_code == 200, users.text

    # 未认证的 /admin/users 仍被会话门挡住（角色门保留）。
    assert TestClient(app).get("/admin/users").status_code == 401


def test_browser_session_credential_is_never_forwarded_to_the_kernel(tmp_path):
    """浏览器会话 Authorization 绝不转发给 Core（anti-leak 边界，企业文件同样钉住）。"""
    seen = []

    async def kernel_handler(request):
        seen.append(dict(request.headers))
        return httpx.Response(200, json={"trees": []})

    app = create_app(
        test_settings(tmp_path),
        transport=httpx.MockTransport(
            lambda r: httpx.Response(200, json={"choices": []})),
        core_transport=httpx.MockTransport(kernel_handler))
    client = TestClient(app)
    admin_session(client)
    payload = portable_tree_dict("leak-probe")
    payload.pop("enabled")
    payload.pop("default")
    created = client.post("/admin/trees", json=payload)
    assert created.status_code == 200, created.text
    assert len(seen) == 1
    headers = seen[0]
    assert "authorization" not in headers
    assert "cookie" not in headers


def test_console_mount_is_preserved(tmp_path):
    """开源 Console 静态挂载保留（spec §4.3.1），根路径重定向到控制台。"""
    client = TestClient(_app(tmp_path))
    assert client.get("/console/index.html").status_code == 200
    root = client.get("/", follow_redirects=False)
    assert root.status_code in (301, 302, 307)
    assert root.headers["location"].endswith("/console/index.html")


def test_v1_data_plane_is_not_gated_by_admin_auth(tmp_path):
    """/v1 是数据面：业务答案（无启用图 → 503），绝不是 RoutePilot 401/403。"""
    client = TestClient(_app(tmp_path))
    r = client.post("/v1/chat/completions",
                    json={"model": "auto",
                          "messages": [{"role": "user", "content": "hi"}]})
    assert r.status_code not in (401, 403)
    assert r.status_code == 503


def test_user_auth_disabled_opens_admin_explicitly(tmp_path):
    """user_auth=False：门显式关闭（开放管理只作为显式配置存在）。"""
    app = _app(tmp_path, user_auth=False)
    client = TestClient(app)
    # 无登录门：业务面直接回答。
    assert client.get("/admin/trees").status_code == 200
    # 用户体系关闭时登录接口形同虚设：401，绝不签发永远用不上的会话。
    assert client.post("/admin/login", json={
        "email": "admin@test.com", "password": "1qaz@WSX"}).status_code == 401
