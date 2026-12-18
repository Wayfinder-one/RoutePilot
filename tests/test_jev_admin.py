"""公共 ``/admin/jev*`` 契约：Core 显式代理 + SystemOne 凭据守卫（spec §4.2/§6）。

真实 Console + 进程内 Core（ASGI transport），只 mock 外部 token-factory：

* 目录读写全部落到 Core 的 ``jev-services.json``，Console 不保存任何状态；
* 写/试连前由 Console 校验 Key 与 SystemOne 模型集合，Core 的状态码与结构化
  detail 原样透传（影响确认 409、引用保护 409、服务非法 422）；
* SystemOne 模型集合与浏览器决策图的 OpenAI 集合缓存隔离、都不含 ``auto``；
* 子 KEY 用自身 ID（不映射主 KEY），也不要求 ``auto`` 权限；
* token-factory 未配置时写/试连 503，图启用 fail closed。
"""
from __future__ import annotations

import json

import httpx
import pytest
from fastapi.testclient import TestClient

from router.api.app import create_app
from router.api.core_app import create_core_app
from router.core_config import CoreSettings, LogSinkSettings
from router.jev.config import DEFAULT_STATE_TEMPLATE
from tests.routing_fixtures import (
    admin_session,
    core_app_for,
    default_graph_dir,
    test_settings,
    write_managed_jev_catalog,
)

TF_BASE_URL = "http://tf.test:8881"


def _token(token_id, *, name=None, parent_id=0, token_type=0, status=1,
           expired_time=-1, sub_tokens=None):
    row = {
        "id": token_id, "user_id": 1, "key": f"sk-masked-{token_id}-xxxxxxxx",
        "token_type": token_type, "status": status,
        "name": name or f"token-{token_id}", "expired_time": expired_time,
        "unlimited_quota": True, "model_limits_enabled": True,
        "model_limits": "", "department": "", "parent_id": parent_id,
        "is_system": False,
    }
    if sub_tokens is not None:
        row["sub_tokens"] = sub_tokens
    return row


def _model(model_id, endpoints):
    return {"id": model_id, "supported_endpoint_types": list(endpoints)}


def _tf_transport(*, tokens, models_by_token, list_error=None, key_error=None):
    """Fake token-factory 管理面：令牌目录 + 取 Key + ``/v1/models``。

    ``/v1/models`` 按 Bearer ``sk-live-<id>`` 区分令牌，返回该令牌的模型行
    （含 ``supported_endpoint_types``），因此 endpoint 过滤可以被真实验证。
    """
    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/api/v1/api-gateway/token/":
            if list_error is not None:
                return httpx.Response(list_error, json={"success": False})
            return httpx.Response(200, json={"success": True, "data": {
                "page": 1, "page_size": 100, "total": len(tokens),
                "items": tokens}})
        if path.startswith("/api/v1/api-gateway/token/") and path.endswith("/key"):
            token_id = int(path.split("/")[-2])
            if key_error is not None:
                return httpx.Response(key_error, json={"message": "boom"})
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


def _kernel_key_transport(*, key_error=None):
    def handler(request: httpx.Request) -> httpx.Response:
        if key_error is not None:
            return httpx.Response(key_error, json={"message": "boom"})
        token_id = int(request.url.path.split("/")[-2])
        return httpx.Response(200, json={"data": {"key": f"sk-live-{token_id}"}})

    return httpx.MockTransport(handler)


def make_jev_admin_client(tmp_path, *, tokens=(), models_by_token=None,
                          configured=True, jev_rows=(), key_error=None,
                          list_error=None):
    """真实 Console + 进程内 Core；外部 token-factory 全部 mock。"""
    models_by_token = models_by_token or {}
    graph_dir = default_graph_dir(tmp_path)
    write_managed_jev_catalog(graph_dir, list(jev_rows))
    kernel = create_core_app(
        CoreSettings(
            graph_dir=graph_dir,
            logging=LogSinkSettings(type="disabled"),
            token_factory_base_url=TF_BASE_URL if configured else "",
            token_factory_admin_token="admin-secret" if configured else "",
            token_factory_timeout_seconds=5.0,
        ),
        transport=httpx.MockTransport(lambda request: httpx.Response(
            200, json={"answers": {
                "routing_team": {"type": "choice", "probabilities": {
                    "账单退款": 0.85, "技术支持": 0.10, "其他": 0.05}},
                "is_urgent": {"type": "noul", "noul": 0.92},
                "severity": {"type": "score", "score": 2.0,
                             "legend": {"0": 1, "1": 2, "2": 3}},
            }, "usage": {"input_tokens": 10, "output_tokens": 0}})),
        token_factory_transport=_kernel_key_transport(key_error=key_error),
    )
    overrides = {}
    if not configured:
        overrides = {"token_factory_base_url": "", "token_factory_admin_token": ""}
    settings = test_settings(
        tmp_path, config_path=str(tmp_path / "core.json"), **overrides)
    app = create_app(
        settings,
        transport=_tf_transport(
            tokens=list(tokens), models_by_token=models_by_token,
            list_error=list_error),
        core_transport=core_app_for(tmp_path, app=kernel),
    )
    app.test_kernel = kernel
    client = TestClient(app)
    # 合并后的外围保留开源账号门（spec §4.3.4/§8）：/admin/jev* 与
    # /admin/token-factory/* 在公开控制台监听上需要会话；JEV Core 代理与
    # SystemOne 凭据守卫的行为与登录无关。
    admin_session(client)
    return client, app


def service_body(**overrides):
    value = {
        "id": "jev-a", "token_id": 2, "model": "d1-2b",
        "timeout_seconds": 10,
        "state_template": DEFAULT_STATE_TEMPLATE,
        "input_tokens": 1024, "context_tokens": 4096,
    }
    value.update(overrides)
    return value


# --------------------------------------------------------------------------- #
# SystemOne 模型目录：endpoint 过滤 + 缓存隔离
# --------------------------------------------------------------------------- #
def test_systemone_models_have_separate_cache_and_ignore_auto(tmp_path):
    transport = _tf_transport(
        tokens=[_token(3)], models_by_token={3: [
            _model("openai-only", ["openai"]),
            _model("systemone-only", ["systemone"]),
            _model("both", ["openai", "systemone"]),
            _model("auto", ["openai", "systemone"]),
        ]})
    client = TestClient(create_app(test_settings(tmp_path), transport=transport))
    admin_session(client)
    openai = client.get("/admin/token-factory/models?token_ids=3")
    systemone = client.get(
        "/admin/token-factory/models?token_ids=3&endpoint=systemone")
    assert openai.status_code == systemone.status_code == 200
    assert [item["id"] for item in openai.json()["models"]] == ["both", "openai-only"]
    assert [item["id"] for item in systemone.json()["models"]] == ["both", "systemone-only"]
    # ``auto`` 在过滤前捕获：该 Key 的模型表里出现 auto → 可见性为 True；但两个
    # endpoint 的模型列表都不含 auto（JEV 页面也不提供 auto 选项）。
    assert systemone.json()["tokens"] == [{"id": 3, "ok": True, "auto": True}]
    invalid = client.get("/admin/token-factory/models?token_ids=3&endpoint=other")
    assert invalid.status_code == 422
    assert invalid.json() == {"detail": "invalid_endpoint"}


def test_model_cache_is_keyed_by_token_and_endpoint(tmp_path):
    client, app = make_jev_admin_client(
        tmp_path, tokens=[_token(3)], models_by_token={3: [
            _model("openai-only", ["openai"]), _model("d1-2b", ["systemone"])]})
    client.get("/admin/token-factory/models?token_ids=3")
    client.get("/admin/token-factory/models?token_ids=3&endpoint=systemone")
    assert sorted(app.state.token_model_cache) == [(3, "openai"), (3, "systemone")]


# --------------------------------------------------------------------------- #
# 目录读写：显式代理 + 子 KEY
# --------------------------------------------------------------------------- #
def test_catalog_read_and_write_go_through_the_kernel(tmp_path):
    client, app = make_jev_admin_client(
        tmp_path, tokens=[_token(2)], models_by_token={2: [
            _model("d1-2b", ["systemone"])]})
    empty = client.get("/admin/jev").json()
    assert empty["services"] == [] and empty["revision"]

    created = client.post("/admin/jev", json={
        "service": service_body(), "base_revision": empty["revision"]})
    assert created.status_code == 201, created.text
    payload = created.json()
    assert payload["service"]["token_id"] == 2
    assert payload["service"]["base_url"] == TF_BASE_URL   # 由 Core 配置生成
    assert payload["affected_trees"] == [] and payload["updated_trees"] == []
    assert app.test_kernel.state.jev_catalog.load().get("jev-a") is not None

    listed = client.get("/admin/jev").json()
    assert [item["id"] for item in listed["services"]] == ["jev-a"]
    assert "key_env" not in listed["services"][0]
    assert "sk-live" not in listed_text(client)


def test_jev_write_rejects_retired_instructions_field(tmp_path):
    client, _app = make_jev_admin_client(
        tmp_path, tokens=[_token(2)], models_by_token={2: [
            _model("d1-2b", ["systemone"])]})
    revision = client.get("/admin/jev").json()["revision"]

    response = client.post("/admin/jev", json={
        "service": service_body(instructions="legacy prompt"),
        "base_revision": revision,
    })

    assert response.status_code == 422, response.text
    assert response.json()["detail"]["code"] == "jev_service_invalid"
    assert client.get("/admin/jev").json()["services"] == []


def listed_text(client) -> str:
    return client.get("/admin/jev").text


def test_jev_write_allows_actual_subkey_without_auto(tmp_path):
    child = _token(3, name="child", parent_id=2, token_type=4)
    client, _app = make_jev_admin_client(
        tmp_path, tokens=[_token(2, sub_tokens=[child])],
        models_by_token={3: [_model("d1-2b", ["systemone"])]})
    revision = client.get("/admin/jev").json()["revision"]

    response = client.post("/admin/jev", json={
        "service": service_body(id="subkey-jev", token_id=3, model="d1-2b"),
        "base_revision": revision,
    })
    assert response.status_code == 201, response.text
    assert response.json()["service"]["token_id"] == 3


def test_jev_write_rejects_a_model_outside_the_systemone_set(tmp_path):
    client, _app = make_jev_admin_client(
        tmp_path, tokens=[_token(2)],
        models_by_token={2: [_model("openai-only", ["openai"])]})
    response = client.post("/admin/jev", json={
        "service": service_body(model="openai-only"),
        "base_revision": client.get("/admin/jev").json()["revision"]})
    assert response.status_code == 422, response.text
    assert response.json()["detail"][0]["code"] == "jev_model_not_allowed"


def test_jev_write_rejects_an_unknown_or_expired_token(tmp_path):
    client, _app = make_jev_admin_client(
        tmp_path, tokens=[_token(2, status=2)], models_by_token={})
    response = client.post("/admin/jev", json={
        "service": service_body(), "base_revision": ""})
    assert response.status_code == 422, response.text
    assert response.json()["detail"][0]["code"] == "jev_token_not_found"


def test_jev_test_endpoint_tests_the_draft_without_persisting(tmp_path):
    client, app = make_jev_admin_client(
        tmp_path, tokens=[_token(2)], models_by_token={2: [
            _model("d1-2b", ["systemone"])]},
        jev_rows=[{
            "id": "default", "token_id": 2, "base_url": TF_BASE_URL,
            "model": "d1-2b", "timeout_seconds": 10,
                "state_template": DEFAULT_STATE_TEMPLATE,
            "input_tokens": 1024, "context_tokens": 4096}])
    before = client.get("/admin/jev").json()
    response = client.post("/admin/jev/test", json={
        "service": service_body(id="draft"), "text": "probe"})
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["answers"]["routing_team"]["selected_key"] == "billing"
    assert body["answers"]["routing_team"]["selected_label"] == "账单退款"
    assert body["answers"]["is_urgent"]["yes"] == 0.92
    assert body["answers"]["severity"]["label"] == "紧急"
    assert "sk-live-2" not in response.text
    assert client.get("/admin/jev").json() == before
    assert client.post("/admin/jev/draft/test", json={"text": "x"}).status_code == 404


def test_old_per_service_test_route_is_gone(tmp_path):
    client, _app = make_jev_admin_client(tmp_path)
    assert client.post("/admin/jev/s1/test", json={"text": "x"}).status_code == 404


# --------------------------------------------------------------------------- #
# 失败语义：TF 未配置 / 不可用 / 内核 409 透传
# --------------------------------------------------------------------------- #
def test_jev_writes_and_tests_are_503_without_token_factory(tmp_path):
    client, _app = make_jev_admin_client(tmp_path, configured=False)
    body = {"service": service_body(), "base_revision": ""}
    for response in (
            client.post("/admin/jev", json=body),
            client.put("/admin/jev/jev-a", json=body),
            client.post("/admin/jev/test", json={
                "service": service_body(), "text": "probe"}),
    ):
        assert response.status_code == 503, response.text
        assert response.json() == {"detail": "token_factory_not_configured"}
    # 读不需要 token-factory（目录本身在 Core）。
    assert client.get("/admin/jev").status_code == 200


def test_jev_write_fails_closed_when_token_factory_is_down(tmp_path):
    client, _app = make_jev_admin_client(
        tmp_path, tokens=[_token(2)], list_error=500)
    response = client.post("/admin/jev", json={
        "service": service_body(), "base_revision": ""})
    assert response.status_code == 503
    assert response.json() == {"detail": "token_factory_bad_response"}


def test_impact_confirmation_and_delete_protection_pass_through(tmp_path):
    client, app = make_jev_admin_client(
        tmp_path, tokens=[_token(2), _token(4)],
        models_by_token={2: [_model("d1-2b", ["systemone"])],
                         4: [_model("d1-2b", ["systemone"])]})
    created = client.post("/admin/jev", json={
        "service": service_body(),
        "base_revision": client.get("/admin/jev").json()["revision"]})
    assert created.status_code == 201, created.text

    repo = app.test_kernel.state.graph_repo
    from router.routing.tree import tree_from_dict
    from tests.routing_fixtures import tree_dict

    referencing = tree_dict("ref-tree")
    referencing["jev"] = {**referencing["jev"], "id": "jev-a"}
    repo.create(tree_from_dict(referencing))

    impact = client.put("/admin/jev/jev-a", json={
        "service": service_body(token_id=4), "base_revision": created.json()["revision"]})
    assert impact.status_code == 409, impact.text
    detail = impact.json()["detail"]
    assert detail["code"] == "jev_impact_confirmation_required"
    assert [row["id"] for row in detail["graphs"]] == ["ref-tree"]

    blocked = client.request("DELETE", "/admin/jev/jev-a", json={
        "base_revision": created.json()["revision"]})
    assert blocked.status_code == 409, blocked.text
    assert blocked.json()["detail"]["code"] == "jev_service_referenced"


# --------------------------------------------------------------------------- #
# 图启用/保存的 JEV 守卫
# --------------------------------------------------------------------------- #
def _tree_payload(tree_id="guarded", *, jev_id="default", model="d1-2b"):
    from tests.routing_fixtures import tree_dict

    document = tree_dict(tree_id)
    document["jev"] = {
        "id": jev_id, "base_url": TF_BASE_URL, "model": model, "key_env": "",
        "timeout_seconds": 10,
        "state_template": DEFAULT_STATE_TEMPLATE,
    }
    document.pop("enabled")
    document.pop("default")
    return document


JEV_ROW = {
    "id": "default", "token_id": 2, "base_url": TF_BASE_URL, "model": "d1-2b",
    "timeout_seconds": 10,
    "state_template": DEFAULT_STATE_TEMPLATE,
    "input_tokens": 1024, "context_tokens": 4096,
}


def test_enable_passes_with_a_valid_jev_credential(tmp_path):
    client, _app = make_jev_admin_client(
        tmp_path, tokens=[_token(2)], models_by_token={2: [
            _model("auto", ["openai"]), _model("d1-2b", ["systemone"]),
            _model("fast", ["openai", "systemone"])]},
        jev_rows=[JEV_ROW])
    created = client.post("/admin/trees", json={
        **_tree_payload(), "root_token_id": 2})
    assert created.status_code == 201, created.text
    enabled = client.post("/admin/trees/guarded/enable")
    assert enabled.status_code == 200, enabled.text


def test_enable_blocks_unknown_jev_service(tmp_path):
    client, _app = make_jev_admin_client(
        tmp_path, tokens=[_token(2)], models_by_token={2: [
            _model("auto", ["openai"]), _model("fast", ["openai", "systemone"])]},
        jev_rows=[JEV_ROW])
    created = client.post("/admin/trees", json={
        **_tree_payload(jev_id="ghost"), "root_token_id": 2})
    assert created.status_code == 201, created.text
    blocked = client.post("/admin/trees/guarded/enable")
    assert blocked.status_code == 422, blocked.text
    assert blocked.json()["detail"][0]["code"] == "unknown_jev_service"


def test_enable_blocks_a_model_outside_the_systemone_set(tmp_path):
    client, _app = make_jev_admin_client(
        tmp_path, tokens=[_token(2)], models_by_token={2: [
            _model("auto", ["openai"]), _model("fast", ["openai"])]},
        jev_rows=[JEV_ROW])
    created = client.post("/admin/trees", json={
        **_tree_payload(model="fast"), "root_token_id": 2})
    assert created.status_code == 201, created.text
    blocked = client.post("/admin/trees/guarded/enable")
    assert blocked.status_code == 422, blocked.text
    assert blocked.json()["detail"][0]["code"] == "jev_model_not_allowed"


def test_enable_fails_closed_on_jev_without_token_factory(tmp_path):
    client, _app = make_jev_admin_client(
        tmp_path, configured=False, jev_rows=[JEV_ROW])
    created = client.post("/admin/trees", json={
        **_tree_payload(), "root_token_id": 0})
    assert created.status_code == 201, created.text
    blocked = client.post("/admin/trees/guarded/enable")
    assert blocked.status_code == 503, blocked.text
    assert blocked.json() == {"detail": "token_factory_not_configured"}


def test_enable_without_a_jev_declaration_needs_no_token_factory(tmp_path):
    """无问题节点、无 JEV 的服务不需要 token-factory 也能启用。"""
    client, _app = make_jev_admin_client(tmp_path, configured=False)
    document = _tree_payload()
    document["jev"] = None
    document["root"] = {
        "id": "root", "type": "graph",
        "nodes": [
            {"id": "start", "type": "start"},
            {"id": "target", "type": "target", "priority": 1,
             "models": [{"model": "fast", "reasoning": None}]},
        ],
        "edges": [{
            "id": "e-start-target", "source": "start", "source_port": "out",
            "target": "target", "target_port": "in_1", "condition": None,
        }],
        "error_fallback": "target",
    }
    # 画布布局属于 envelope 顶层；换了 root 后旧布局会引用不存在的节点。
    document.pop("canvas", None)
    created = client.post("/admin/trees", json={**document, "root_token_id": 2})
    assert created.status_code == 201, created.text
    enabled = client.post("/admin/trees/guarded/enable")
    assert enabled.status_code == 200, enabled.text


# --------------------------------------------------------------------------- #
# 外围审计与角色门（spec §4.3.4）：代理写成功后记录 changes，绝不落密钥
# --------------------------------------------------------------------------- #
def _jev_audit(app) -> list[dict]:
    """外围 SQLite ``changes`` 里 kind=jev 的审计行（最新在前）。"""
    from router.store.db import connect as db_connect
    from router.store.repositories import ChangeRepo
    conn = db_connect(app.state.settings.db_path)
    try:
        return [row for row in ChangeRepo(conn).list(limit=200)
                if row["kind"] == "jev"]
    finally:
        conn.close()


def test_successful_jev_writes_are_audited_without_secrets(tmp_path):
    client, app = make_jev_admin_client(
        tmp_path, tokens=[_token(2)], models_by_token={2: [
            _model("d1-2b", ["systemone"])]})
    assert _jev_audit(app) == []

    revision = client.get("/admin/jev").json()["revision"]
    created = client.post("/admin/jev", json={
        "service": service_body(), "base_revision": revision})
    assert created.status_code == 201, created.text

    rows = _jev_audit(app)
    assert len(rows) == 1
    detail = rows[0]["detail"]
    assert detail["action"] == "create"
    assert detail["id"] == "jev-a"
    assert detail["model"] == "d1-2b"
    assert detail["token_id"] == 2
    assert detail["synced_trees"] == []
    # 审计只记非密钥事实：token-factory 管理 token 与明文 Key 绝不落库。
    text = json.dumps(detail, ensure_ascii=False)
    assert "sk-live" not in text
    assert "admin-secret" not in text

    updated = client.put("/admin/jev/jev-a", json={
        "service": service_body(timeout_seconds=20),
        "base_revision": created.json()["revision"]})
    assert updated.status_code == 200, updated.text
    rows = _jev_audit(app)
    assert len(rows) == 2
    update_detail = rows[0]["detail"]
    assert update_detail["action"] == "update"
    assert update_detail["id"] == "jev-a"
    assert "timeout_seconds" in update_detail["changed_fields"]
    assert "sk-live" not in json.dumps(update_detail, ensure_ascii=False)

    deleted = client.request("DELETE", "/admin/jev/jev-a", json={
        "base_revision": updated.json()["revision"]})
    assert deleted.status_code == 200, deleted.text
    rows = _jev_audit(app)
    assert len(rows) == 3
    assert rows[0]["detail"]["action"] == "delete"
    assert rows[0]["detail"]["id"] == "jev-a"


def test_failed_jev_writes_do_not_audit(tmp_path):
    """422/409/503 的失败写不产生审计行：目录没变就没有「变更」可记。"""
    client, app = make_jev_admin_client(
        tmp_path, tokens=[_token(2)], models_by_token={2: [
            _model("d1-2b", ["systemone"])]})
    revision = client.get("/admin/jev").json()["revision"]
    rejected = client.post("/admin/jev", json={
        "service": service_body(instructions="legacy prompt"),
        "base_revision": revision})
    assert rejected.status_code == 422, rejected.text
    assert _jev_audit(app) == []

    created = client.post("/admin/jev", json={
        "service": service_body(), "base_revision": revision})
    assert created.status_code == 201, created.text
    audit_before = len(_jev_audit(app))
    stale = client.put("/admin/jev/jev-a", json={
        "service": service_body(), "base_revision": "stale-revision"})
    assert stale.status_code == 409, stale.text
    assert len(_jev_audit(app)) == audit_before


def test_viewer_can_read_but_not_write_jev_catalog(tmp_path):
    """viewer 角色门在代理之前生效：读目录可以，写/删一律 403。"""
    client, app = make_jev_admin_client(
        tmp_path, tokens=[_token(2)], models_by_token={2: [
            _model("d1-2b", ["systemone"])]})
    created_user = client.post("/admin/users", json={
        "email": "viewer@test.com", "password": "password-1",
        "role": "viewer"})
    assert created_user.status_code == 201, created_user.text
    login = client.post("/admin/login", json={
        "email": "viewer@test.com", "password": "password-1"})
    assert login.status_code == 200, login.text
    viewer = TestClient(app)
    viewer.headers["Authorization"] = f"Bearer {login.json()['token']}"

    assert viewer.get("/admin/jev").status_code == 200
    body = {"service": service_body(), "base_revision": ""}
    assert viewer.post("/admin/jev", json=body).status_code == 403
    assert viewer.put("/admin/jev/jev-a", json=body).status_code == 403
    assert viewer.request(
        "DELETE", "/admin/jev/jev-a", json=body).status_code == 403
    assert viewer.post("/admin/jev/test", json={
        "service": service_body(), "text": "probe"}).status_code == 403
    # 被拒绝的写不留下任何目录或审计副作用。
    assert client.get("/admin/jev").json()["services"] == []
    assert _jev_audit(app) == []
