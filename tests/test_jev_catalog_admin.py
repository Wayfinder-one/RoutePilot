"""Core 托管 JEV 目录的管理面契约（spec §6/§7）。

锁定四类行为：

* 目录 CRUD 用 ``base_revision`` 做乐观并发；未知服务 404，重复创建 409；
* 修改被引用服务先返回 409 ``jev_impact_confirmation_required``，确认后用
  「服务端真实引用集 + 浏览器提交的每图基线」复核，任何不一致都是 409；
* 目录同步写全部引用图（v7 字节、无 ``token_id``、``key_env=""``）；只换 Key
  时图字节不变但组合发布指纹变化；
* 草稿试连不写目录、不改图；删除被引用服务是 409 且保留图内 JEV。
"""
import json

import httpx
import pytest
from fastapi.testclient import TestClient

from router.api.core_app import create_core_app
from router.api.routes_jev_services import DEFAULT_TEST_TEXT, PROBE_STATE_TEMPLATE
from router.control.errors import ValidationFailed
from router.control.jev_services import JevCatalogError
from router.core_config import CoreSettings, LogSinkSettings
from router.jev.config import DEFAULT_STATE_TEMPLATE
from router.jev.token_factory import JevCredentialError
from router.routing.graph.validate import Issue
from router.routing.tree import tree_from_dict
from router.store.file_batch import FileBatch, replace_staged
from router.store.routing_trees import GraphChangedDuringLoad, GraphStorageError
from tests.routing_fixtures import default_graph_dir, tree_dict


def service_input(**overrides):
    value = {
        "id": "default", "token_id": 2, "model": "jev-a",
        "timeout_seconds": 10,
        "state_template": DEFAULT_STATE_TEMPLATE,
        "input_tokens": 1024, "context_tokens": 4096,
    }
    value.update(overrides)
    return value


def make_tree(tree_id):
    return tree_from_dict(tree_dict(tree_id, enabled=False, root_token_id=0))


@pytest.fixture
def core_stack(tmp_path):
    calls = []

    def tf_handler(request):
        token_id = int(request.url.path.split("/")[-2])
        return httpx.Response(200, json={"data": {"key": f"key-{token_id}"}})

    def jev_handler(request):
        calls.append(json.loads(request.content))
        return httpx.Response(200, json={
            "answers": {
                "routing_team": {"type": "choice", "probabilities": {
                    "账单退款": 0.85, "技术支持": 0.10, "其他": 0.05}},
                "is_urgent": {"type": "noul", "noul": 0.92},
                "severity": {"type": "score", "score": 2.0,
                             "legend": {"0": 1, "1": 2, "2": 3}},
            },
            "usage": {"input_tokens": 10, "output_tokens": 0},
        })

    settings = CoreSettings(
        graph_dir=default_graph_dir(tmp_path),
        logging=LogSinkSettings(type="disabled"),
        token_factory_base_url="http://tf.test",
        token_factory_admin_token="admin",
    )
    app = create_core_app(
        settings,
        transport=httpx.MockTransport(jev_handler),
        token_factory_transport=httpx.MockTransport(tf_handler),
    )
    app.state.jev_calls = calls
    with TestClient(app) as client:
        yield client, app, app.state.graph_repo


def create_service(client, app, service=None, *, status=201):
    response = client.post("/internal/v1/jev-services", json={
        "service": service_input() if service is None else service,
        "base_revision": app.state.jev_catalog.revision(),
    })
    assert response.status_code == status, response.text
    return response


def confirm_update(client, revision, service, status=200):
    preview = client.put(f"/internal/v1/jev-services/{service['id']}", json={
        "service": service, "base_revision": revision,
    })
    assert preview.status_code == 409, preview.text
    detail = preview.json()["detail"]
    assert detail["code"] == "jev_impact_confirmation_required"
    response = client.put(f"/internal/v1/jev-services/{service['id']}", json={
        "service": service, "base_revision": revision, "impact_confirmed": True,
        "graph_base_documents": {
            row["id"]: row["document_sha256"] for row in detail["graphs"]},
    })
    assert response.status_code == status, response.text
    return response


# --------------------------------------------------------------------------- #
# 目录读 + 校验
# --------------------------------------------------------------------------- #
def test_catalog_reads_start_empty_and_never_echo_a_key(core_stack):
    client, app, _repo = core_stack
    body = client.get("/internal/v1/jev-services").json()
    assert body == {"services": [], "revision": app.state.jev_catalog.revision()}
    created = create_service(client, app)
    payload = created.json()
    assert payload["service"]["token_id"] == 2
    assert payload["revision"] == app.state.jev_catalog.revision()
    # 目录文件与 API 出参都不含密钥材料。
    for text in (created.text, client.get("/internal/v1/jev-services").text,
                 app.state.jev_catalog.path.read_text(encoding="utf-8")):
        assert "key-2" not in text
        assert "api_key" not in text


def test_list_reports_reference_counts(core_stack):
    """列表页的「引用图」列与删除禁用都靠这个计数，不能是 N+1。"""
    client, app, repo = core_stack
    created = create_service(client, app)
    assert created.json()["service"]["id"] == "default"
    body = client.get("/internal/v1/jev-services").json()
    assert body["services"][0]["referenced_trees"] == 0
    repo.create(make_tree("graph-a"))
    repo.create(make_tree("graph-b"))
    rows = client.get("/internal/v1/jev-services").json()["services"]
    assert [row["referenced_trees"] for row in rows] == [2]
    # 计数不进目录文件（它是投影，不是事实源）。
    assert "referenced_trees" not in app.state.jev_catalog.path.read_text(encoding="utf-8")


@pytest.mark.parametrize("bad", [
    {"base_url": "http://evil.test"}, {"key_env": "SECRET"}, {"api_key": "x"},
    {"authorization": "Bearer x"}, {"instructions": "旧版提示词"},
])
def test_write_rejects_unsupported_fields(core_stack, bad):
    client, app, _repo = core_stack
    body = {**service_input(), **bad}
    response = client.post("/internal/v1/jev-services", json={
        "service": body, "base_revision": app.state.jev_catalog.revision()})
    assert response.status_code == 422, response.text
    assert response.json()["detail"]["code"] == "jev_service_invalid"


@pytest.mark.parametrize("bad", [0, -1, True, "2", 2.5])
def test_write_rejects_non_integer_token_id(core_stack, bad):
    client, app, _repo = core_stack
    response = client.post("/internal/v1/jev-services", json={
        "service": service_input(token_id=bad),
        "base_revision": app.state.jev_catalog.revision()})
    assert response.status_code == 422, response.text
    assert "token_id" in response.json()["detail"]["detail"]


def test_write_requires_an_up_to_date_base_revision(core_stack):
    client, app, _repo = core_stack
    created = create_service(client, app)
    stale = created.json()["revision"]
    create_service(client, app, service_input(id="other", token_id=3))
    response = client.post("/internal/v1/jev-services", json={
        "service": service_input(id="third", token_id=4), "base_revision": stale})
    assert response.status_code == 409
    assert response.json()["detail"]["code"] == "jev_catalog_conflict"
    assert app.state.jev_catalog.load().get("third") is None


def test_duplicate_and_unknown_services(core_stack):
    client, app, _repo = core_stack
    create_service(client, app)
    duplicate = client.post("/internal/v1/jev-services", json={
        "service": service_input(), "base_revision": app.state.jev_catalog.revision()})
    assert duplicate.status_code == 409
    assert duplicate.json()["detail"]["code"] == "jev_service_exists"

    unknown = client.put("/internal/v1/jev-services/ghost", json={
        "service": service_input(id="ghost"),
        "base_revision": app.state.jev_catalog.revision()})
    assert unknown.status_code == 404
    assert unknown.json()["detail"]["code"] == "unknown_jev_service"

    missing = client.request("DELETE", "/internal/v1/jev-services/ghost", json={
        "base_revision": app.state.jev_catalog.revision()})
    assert missing.status_code == 404


def test_update_requires_matching_service_id(core_stack):
    client, app, _repo = core_stack
    create_service(client, app)
    response = client.put("/internal/v1/jev-services/other", json={
        "service": service_input(), "base_revision": app.state.jev_catalog.revision()})
    assert response.status_code == 422
    assert response.json()["detail"]["detail"] == "service id mismatch"


# --------------------------------------------------------------------------- #
# 引用图同步 / Key-only / 影响确认
# --------------------------------------------------------------------------- #
def test_update_syncs_all_references_but_key_only_does_not_rewrite_graphs(core_stack):
    client, app, repo = core_stack
    repo.create(make_tree("one"))
    repo.create(make_tree("two"))
    created = create_service(client, app)

    changed = service_input(token_id=3, model="jev-b", input_tokens=2048)
    confirmed = confirm_update(client, created.json()["revision"], changed)
    assert confirmed.json()["updated_trees"] == ["one", "two"]
    assert confirmed.json()["affected_trees"] == ["one", "two"]
    for tree_id in ("one", "two"):
        tree = repo.get(tree_id)
        assert tree.runtime.jev.model == "jev-b"
        assert tree.runtime.jev.key_env == ""
        assert tree.runtime.jev_input_tokens == 2048
        assert "token_id" not in tree.runtime.jev.snapshot_dict()
    # 图文件仍是 v7，字节里没有 token_id / Key。
    for tree_id in ("one", "two"):
        document = json.loads((repo.graphs / f"{tree_id}.json").read_text(encoding="utf-8"))
        assert document["version"] == 7
        assert "token_id" not in document["jev"]
        assert "key-3" not in json.dumps(document)

    before = {tree_id: (repo.graphs / f"{tree_id}.json").read_bytes()
              for tree_id in ("one", "two")}
    fingerprint = app.state.publisher.route_fingerprint()
    key_only = service_input(token_id=4, model="jev-b", input_tokens=2048)
    result = confirm_update(client, confirmed.json()["revision"], key_only)
    assert result.json()["affected_trees"] == ["one", "two"]
    assert result.json()["updated_trees"] == []
    after = {tree_id: (repo.graphs / f"{tree_id}.json").read_bytes()
             for tree_id in ("one", "two")}
    assert after == before
    assert app.state.publisher.route_fingerprint() != fingerprint


def test_unreferenced_update_needs_no_confirmation(core_stack):
    client, app, _repo = core_stack
    created = create_service(client, app)
    response = client.put("/internal/v1/jev-services/default", json={
        "service": service_input(model="jev-c"),
        "base_revision": created.json()["revision"]})
    assert response.status_code == 200, response.text
    assert response.json()["affected_trees"] == []
    assert response.json()["updated_trees"] == []
    assert app.state.jev_catalog.load().get("default").model == "jev-c"


def test_confirmation_rejects_a_stale_or_forged_graph_baseline(core_stack):
    client, app, repo = core_stack
    repo.create(make_tree("one"))
    created = create_service(client, app)
    preview = client.put("/internal/v1/jev-services/default", json={
        "service": service_input(model="jev-b"),
        "base_revision": created.json()["revision"]})
    detail = preview.json()["detail"]

    forged = client.put("/internal/v1/jev-services/default", json={
        "service": service_input(model="jev-b"),
        "base_revision": created.json()["revision"], "impact_confirmed": True,
        "graph_base_documents": {"one": "0" * 64}})
    assert forged.status_code == 409
    assert forged.json()["detail"]["code"] == "jev_catalog_conflict"

    missing = client.put("/internal/v1/jev-services/default", json={
        "service": service_input(model="jev-b"),
        "base_revision": created.json()["revision"], "impact_confirmed": True,
        "graph_base_documents": {}})
    assert missing.status_code == 409
    assert missing.json()["detail"]["code"] == "jev_catalog_conflict"
    # 两次失败都没有落盘：目录仍是 jev-a，图保持原字节（未同步过的图上还是旧快照）。
    assert app.state.jev_catalog.load().get("default").model == "jev-a"
    assert repo.get("one").runtime.jev.model == "NeoHorse-Jev-4B"
    assert detail["graphs"][0]["id"] == "one"


def test_impact_preview_lists_references(core_stack):
    client, app, repo = core_stack
    repo.create(make_tree("one"))
    repo.create(make_tree("two"))
    create_service(client, app)
    body = client.get("/internal/v1/jev-services/default/impact").json()
    assert [row["id"] for row in body["affected_trees"]] == ["one", "two"]
    assert all(set(row) == {"id", "name", "enabled", "document_sha256"}
               for row in body["affected_trees"])
    assert body["service"]["token_id"] == 2


# --------------------------------------------------------------------------- #
# 草稿试连 / 删除保护
# --------------------------------------------------------------------------- #
def test_draft_test_and_delete_guards_do_not_write_references(core_stack):
    client, app, repo = core_stack
    before = app.state.jev_catalog.revision()
    tested = client.post("/internal/v1/jev-services/test", json={
        "service": service_input(id="unsaved"), "text": "probe",
    })
    assert tested.status_code == 200, tested.text
    team = tested.json()["answers"]["routing_team"]
    assert team["selected_key"] == "billing"
    assert team["selected_label"] == "账单退款"
    assert app.state.jev_catalog.revision() == before
    assert app.state.jev_catalog.load().get("unsaved") is None

    created = client.post("/internal/v1/jev-services", json={
        "service": service_input(), "base_revision": before,
    })
    repo.create(make_tree("one"))
    blocked = client.request("DELETE", "/internal/v1/jev-services/default", json={
        "base_revision": created.json()["revision"],
    })
    assert blocked.status_code == 409
    assert blocked.json()["detail"]["code"] == "jev_service_referenced"
    assert [row["id"] for row in blocked.json()["detail"]["graphs"]] == ["one"]
    # 引用保护不会自动清空图内 JEV。
    assert repo.get("one").runtime.jev.id == "default"
    assert app.state.jev_catalog.load().get("default") is not None


def test_draft_test_uses_the_standard_support_ticket_probe(core_stack):
    """试连发标准客服工单：choice + noul + score 三问，并回显请求与答案。"""
    client, app, _repo = core_stack
    tested = client.post("/internal/v1/jev-services/test", json={
        "service": service_input(id="probe")})
    assert tested.status_code == 200, tested.text
    body = tested.json()

    request = body["request"]
    assert request["model"] == "jev-a"
    assert request["state"] == PROBE_STATE_TEMPLATE.format(request=DEFAULT_TEST_TEXT)
    assert set(request["questions"]) == {"routing_team", "is_urgent", "severity"}
    assert set(request["questions"]["routing_team"]["criteria"]) == {
        "账单退款", "技术支持", "其他"}
    assert request["questions"]["severity"]["criteria"] == [1, 2, 3]

    answers = body["answers"]
    assert answers["routing_team"]["selected_key"] == "billing"
    assert answers["routing_team"]["selected_label"] == "账单退款"
    assert answers["routing_team"]["labels"] == {
        "billing": "账单退款", "technical": "技术支持", "other": "其他"}
    assert set(answers["routing_team"]["probabilities"]) == {"billing", "technical", "other"}
    assert answers["is_urgent"]["yes"] == pytest.approx(0.92)
    assert answers["is_urgent"]["no"] == pytest.approx(0.08)
    assert answers["severity"] == {"type": "score", "value": 3.0, "label": "紧急"}

    payload = app.state.jev_calls[-1]
    assert payload["state"] == request["state"]


def test_delete_unreferenced_service_changes_revision_and_fingerprint(core_stack):
    client, app, _repo = core_stack
    created = create_service(client, app)
    fingerprint = app.state.publisher.route_fingerprint()
    response = client.request("DELETE", "/internal/v1/jev-services/default", json={
        "base_revision": created.json()["revision"]})
    assert response.status_code == 200, response.text
    assert app.state.jev_catalog.load().get("default") is None
    assert response.json()["revision"] == app.state.jev_catalog.revision()
    assert app.state.publisher.route_fingerprint() != fingerprint


def test_draft_test_rejects_unknown_bodies_and_never_persists(core_stack):
    client, app, _repo = core_stack
    before = app.state.jev_catalog.revision()
    for bad in ({"base_url": "http://evil.test"}, {"api_key": "leak"},
                {"key_env": "SECRET"}):
        response = client.post("/internal/v1/jev-services/test", json={
            "service": {**service_input(id="draft"), **bad}, "text": "probe"})
        assert response.status_code == 422, response.text
    too_long = client.post("/internal/v1/jev-services/test", json={
        "service": service_input(id="draft"), "text": "x" * 10001})
    assert too_long.status_code == 422
    assert app.state.jev_catalog.revision() == before


def test_draft_test_maps_missing_token_and_jev_failure(core_stack):
    def failing_tf(request):
        return httpx.Response(404, json={"detail": "not found"})

    def failing_jev(request):
        return httpx.Response(500, json={"detail": "boom"})

    app = create_core_app(
        CoreSettings(
            graph_dir=default_graph_dir(core_stack[0].app.state.settings.graph_dir
                                        + "-probe"),
            logging=LogSinkSettings(type="disabled"),
            token_factory_base_url="http://tf.test",
            token_factory_admin_token="admin"),
        transport=httpx.MockTransport(failing_jev),
        token_factory_transport=httpx.MockTransport(failing_tf),
    )
    with TestClient(app) as client:
        missing = client.post("/internal/v1/jev-services/test", json={
            "service": service_input(id="draft", token_id=9), "text": "probe"})
        assert missing.status_code == 422
        assert missing.json()["detail"] == "jev_token_not_found"


def test_draft_test_surfaces_upstream_error_fields(tmp_path):
    """下游 403 时，试连 502 的 payload 要带状态码、脱敏原文与 request id。"""
    def tf_handler(request):
        return httpx.Response(200, json={"data": {"key": "key-2"}})

    def failing_jev(request):
        return httpx.Response(403, json={
            "error": {"message": "This token has no access to model d1-2b"},
            "request_id": "req-403",
        })

    app = create_core_app(
        CoreSettings(
            graph_dir=default_graph_dir(tmp_path / "graphs"),
            logging=LogSinkSettings(type="disabled"),
            token_factory_base_url="http://tf.test",
            token_factory_admin_token="admin"),
        transport=httpx.MockTransport(failing_jev),
        token_factory_transport=httpx.MockTransport(tf_handler),
    )
    with TestClient(app) as client:
        failed = client.post("/internal/v1/jev-services/test", json={
            "service": service_input(id="draft"), "text": "probe"})
    assert failed.status_code == 502, failed.text
    detail = failed.json()["detail"]
    assert detail["code"] == "jev_upstream_error"
    assert detail["upstream_status"] == 403
    assert "no access to model d1-2b" in detail["detail"]
    assert "no access to model d1-2b" in detail["upstream_body"]
    assert detail["request_id"] == "req-403"


def test_enabled_graph_sync_republishes_the_route_set(core_stack):
    """启用图同步后立即可用新模型，且发布状态不 stale。"""
    client, app, repo = core_stack
    # 图引用的服务先存在于目录（否则快照构建会失败），再启用图。
    created = create_service(client, app, service_input(model="jev-a"))
    repo.create(tree_from_dict({**tree_dict("live"), "enabled": True,
                                "default": True, "root_token_id": 5}))
    app.state.publisher.refresh()
    assert app.state.publisher.current.default_snapshot.jev.model == "NeoHorse-Jev-4B"

    result = confirm_update(client, created.json()["revision"],
                            service_input(model="jev-b"))
    assert result.json()["updated_trees"] == ["live"]
    assert result.json()["graph_status"]["stale"] is False
    assert app.state.publisher.current.default_snapshot.jev.model == "jev-b"
    assert app.state.publisher.current.default_snapshot.jev.api_key == "key-2"


def test_batch_failure_restores_old_catalog_and_graphs(core_stack, monkeypatch):
    client, app, repo = core_stack
    created = create_service(client, app, service_input(model="jev-a"))
    good = tree_from_dict({**tree_dict("live"), "enabled": True,
                           "default": True, "root_token_id": 5})
    repo.create(good)
    app.state.publisher.refresh()
    graph_bytes = (repo.graphs / "live.json").read_bytes()
    catalog_bytes = app.state.jev_catalog.path.read_bytes()
    revisions = (app.state.jev_catalog.revision(),
                 app.state.publisher.route_fingerprint())

    def fail_prepare(*args, **kwargs):
        raise RuntimeError("snapshot build failed")

    monkeypatch.setattr(app.state.publisher, "prepare", fail_prepare)
    # 发布装配失败是可捕获失败：批次回滚，HTTP 层是 500（不是半更新）。
    unsafe = TestClient(app, raise_server_exceptions=False)
    response = confirm_update(unsafe, created.json()["revision"],
                              service_input(model="jev-b"), status=500)
    assert response.status_code == 500

    assert (repo.graphs / "live.json").read_bytes() == graph_bytes
    assert app.state.jev_catalog.path.read_bytes() == catalog_bytes
    assert app.state.jev_catalog.revision() == revisions[0]
    assert app.state.publisher.route_fingerprint() == revisions[1]
    assert app.state.publisher.current.default_snapshot.jev.model == "NeoHorse-Jev-4B"
    # 回滚后的 refresh() 重建了旧快照：旧路由集可用且不残留失败标记。
    assert app.state.publisher.status()["stale"] is False
    assert app.state.publisher.status()["last_load_error"] == ""


def _fail_publish_with_issues(app, monkeypatch):
    """让发布装配抛 ValidationFailed（逐图/路由集问题）。"""
    failure = ValidationFailed([Issue("no_default_tree")])

    def fail_prepare(trees, fingerprint):
        raise failure

    monkeypatch.setattr(app.state.publisher, "prepare", fail_prepare)


def _assert_publish_issues(payload):
    """422 与 publish_error 必须共用同一套 Issue 序列化形状。"""
    assert payload["code"] == "route_set_invalid"
    issues = payload["issues"]
    assert isinstance(issues, list) and issues
    issue = issues[0]
    assert issue["code"] == "no_default_tree"
    assert issue["level"] == "hard"
    assert issue["zh"] and issue["en"]
    assert {
        "code", "zh", "en", "node_id", "edge_id", "port", "level", "params",
    } == set(issue)


def test_create_keeps_the_catalog_and_serializes_publish_issues(
        core_stack, monkeypatch):
    """新增服务时发布被 ValidationFailed 拒绝：目录写入保留，响应带 Issue 列表。

    回归：``_publish_error_payload`` 曾调用不存在的 ``Issue.payload()``，让这条
    路径在「目录已写盘」后抛 AttributeError（HTTP 500），响应里反而没有原因。
    """
    client, app, _repo = core_stack
    _fail_publish_with_issues(app, monkeypatch)
    response = create_service(client, app, service_input(id="alpha"))
    assert response.status_code == 201, response.text
    assert app.state.jev_catalog.load().get("alpha") is not None
    _assert_publish_issues(response.json()["publish_error"])


def test_delete_keeps_the_catalog_write_and_serializes_publish_issues(
        core_stack, monkeypatch):
    """删除同样不严格发布：目录已删除，响应仍能说明发布失败的原因。"""
    client, app, _repo = core_stack
    created = create_service(client, app)
    _fail_publish_with_issues(app, monkeypatch)
    response = client.request("DELETE", "/internal/v1/jev-services/default", json={
        "base_revision": created.json()["revision"]})
    assert response.status_code == 200, response.text
    assert app.state.jev_catalog.load().get("default") is None
    _assert_publish_issues(response.json()["publish_error"])


def test_key_only_update_keeps_the_catalog_write_and_serializes_publish_issues(
        core_stack, monkeypatch):
    """Key-only 更新不改图字节；发布失败时也要保留目录写入并返回 Issue。"""
    client, app, repo = core_stack
    created = create_service(client, app)
    repo.create(make_tree("one"))
    graph_bytes = (repo.graphs / "one.json").read_bytes()
    _fail_publish_with_issues(app, monkeypatch)
    result = confirm_update(client, created.json()["revision"],
                            service_input(token_id=3))
    assert result.status_code == 200, result.text
    body = result.json()
    assert body["updated_trees"] == []
    assert (repo.graphs / "one.json").read_bytes() == graph_bytes
    assert app.state.jev_catalog.load().get("default").token_id == 3
    _assert_publish_issues(body["publish_error"])


# --------------------------------------------------------------------------- #
# 提交协议故障矩阵：暂存 / 提交 / 装配 / 指纹 / 发布
#
# 每条故障都断言同一组事实：目标字节是否落盘、旧字节是否保留、已发布路由集
# 是否变化、``last_load_error``、HTTP 返回码。目录写入与引用图共用同一批次，
# 所以「旧字节」同时包含 ``jev-services.json`` 与启用图。
#
# 阶段边界：``commit()`` 阶段的失败一律回滚（可能已部分替换字节）；只有提交
# 成功后的指纹复核 / 装配 / 发布失败才由调用方注入的拒绝谓词裁决——JEV 非严格
# 写入注入的谓词只放行 ``JevCatalogError`` / ``ValidationFailed`` /
# ``JevCredentialError(<500)``，其余（5xx、内部异常、I/O、指纹变化）仍回滚抛出。
# --------------------------------------------------------------------------- #
def _live_default_graph(repo, tree_id="live"):
    """一张引用目录 ``default`` 的启用默认图（快照装配会真的解析目录 Key）。"""
    tree = tree_from_dict({**tree_dict(tree_id), "enabled": True,
                           "default": True, "root_token_id": 5})
    repo.create(tree)
    return tree


def _stored_bytes(app, repo):
    return ((repo.graphs / "live.json").read_bytes(),
            app.state.jev_catalog.path.read_bytes())


def test_stage_failure_keeps_catalog_and_graph_bytes(core_stack, monkeypatch):
    """图暂存失败：目录与图都不落盘、发布集不动、无加载错误。"""
    client, app, repo = core_stack
    created = create_service(client, app, service_input(model="jev-a"))
    _live_default_graph(repo)
    app.state.publisher.refresh()
    before = _stored_bytes(app, repo)
    revision = app.state.publisher.current.snapshot_revision

    def failing_stage(_writes):
        raise GraphStorageError("stage failed")

    monkeypatch.setattr(repo, "stage_updates", failing_stage)
    response = confirm_update(client, created.json()["revision"],
                              service_input(model="jev-b"), status=503)

    assert response.status_code == 503, response.text
    assert response.json()["detail"]["code"] == "graph_storage_error"
    assert _stored_bytes(app, repo) == before
    assert app.state.jev_catalog.load().get("default").model == "jev-a"
    assert repo.get("live").runtime.jev.model != "jev-b"
    assert app.state.publisher.current.snapshot_revision == revision
    assert app.state.publisher.status()["last_load_error"] == ""


class _CommitFailsAfterReplacingOne:
    """commit 阶段故障：替换第一份文件后抛指定异常。

    逐文件替换意味着失败时批次里可能已有部分目标字节落盘；这正是「提交阶段
    失败必须回滚、`keep_rejection` 谓词不参与」的故障形态。
    """

    def __init__(self, batch, failure=None):
        self.batch = batch
        self.failure = failure or GraphStorageError("commit failed")
        self.replaced = []

    def commit(self):
        entry = self.batch.entries[0]
        replace_staged(entry.staged_path, entry.path)
        self.batch.committed_paths.add(entry.path)
        self.replaced.append(entry.path)
        raise self.failure

    def rollback(self):
        self.batch.rollback()

    def discard(self):
        self.batch.discard()

    def __getattr__(self, name):
        # ``catalog.stage()`` 直接调用批次的 ``add()``：包装只替换 commit。
        return getattr(self.batch, name)


def _commit_stage_failure(monkeypatch, repo, failure=None):
    """把批次换成一个「替换一份后失败」的包装，返回批次以便断言确实写过。"""
    real_stage = repo.stage_updates
    holder = {}

    def staged(writes):
        holder["batch"] = _CommitFailsAfterReplacingOne(real_stage(writes), failure)
        return holder["batch"]

    monkeypatch.setattr(repo, "stage_updates", staged)
    return holder


def test_commit_failure_restores_catalog_and_graph_bytes(core_stack, monkeypatch):
    """commit 阶段失败（strict）：已替换的字节回滚，发布集保持旧内容。"""
    client, app, repo = core_stack
    created = create_service(client, app, service_input(model="jev-a"))
    _live_default_graph(repo)
    app.state.publisher.refresh()
    before = _stored_bytes(app, repo)
    revision = app.state.publisher.current.snapshot_revision
    batches = _commit_stage_failure(monkeypatch, repo)

    response = confirm_update(client, created.json()["revision"],
                              service_input(model="jev-b"), status=503)

    assert response.status_code == 503, response.text
    assert response.json()["detail"]["code"] == "graph_storage_error"
    assert batches["batch"].replaced
    assert _stored_bytes(app, repo) == before
    assert app.state.publisher.current.snapshot_revision == revision
    assert app.state.publisher.status()["last_load_error"] == ""


def test_commit_phase_failure_rolls_back_non_strict_writes(core_stack, monkeypatch):
    """``strict_publish=False`` + commit 阶段失败：仍回滚并抛原异常（不是 200）。

    ``keep_rejection`` 谓词只裁决**提交成功之后**的失败；``batch.commit()`` 失败
    可能已替换部分字节，必须恢复旧字节后抛出，不把这种失败伪装成
    「保留 + publish_error」。
    """
    client, app, repo = core_stack
    created = create_service(client, app, service_input(model="jev-a"))
    _live_default_graph(repo)
    app.state.publisher.refresh()
    before = _stored_bytes(app, repo)
    revision = app.state.publisher.current.snapshot_revision
    batches = _commit_stage_failure(monkeypatch, repo)

    response = confirm_update(client, created.json()["revision"],
                              service_input(token_id=3, model="jev-a"), status=503)

    assert response.status_code == 503, response.text
    assert response.json()["detail"]["code"] == "graph_storage_error"
    assert batches["batch"].replaced
    assert _stored_bytes(app, repo) == before
    assert app.state.jev_catalog.load().get("default").token_id == 2
    assert app.state.publisher.current.snapshot_revision == revision


@pytest.mark.parametrize("failure", [
    pytest.param(lambda: ValidationFailed([Issue("no_default_tree")]),
                 id="validation-failed"),
    pytest.param(lambda: JevCatalogError(422, "unknown_jev_service"),
                 id="catalog-4xx"),
])
def test_commit_phase_failure_ignores_the_rejection_predicate(
        core_stack, monkeypatch, failure):
    """谓词本来会放行的异常若出在提交阶段，仍必须回滚并抛出（不是 200）。

    这是 :func:`test_commit_phase_failure_rolls_back_non_strict_writes` 的加固版：
    那里注入的 ``GraphStorageError`` 谓词本来就不放行，测不出「谓词被挪进提交
    阶段分支」。这里注入 ``keep_rejection`` 会返回 ``True`` 的 4xx 异常，断言
    响应仍是 422 + 原 detail、字节恢复、已发布 revision 不变——将来若有人把谓词
    挪到 ``batch.commit()`` 的 ``except`` 里，这条用例必然失败。
    """
    client, app, repo = core_stack
    created = create_service(client, app, service_input(model="jev-a"))
    _live_default_graph(repo)
    app.state.publisher.refresh()
    before = _stored_bytes(app, repo)
    revision = app.state.publisher.current.snapshot_revision
    raised = failure()
    batches = _commit_stage_failure(monkeypatch, repo, raised)

    response = confirm_update(client, created.json()["revision"],
                              service_input(token_id=3, model="jev-a"), status=422)

    assert response.status_code == 422, response.text
    body = response.json()
    assert "publish_error" not in body
    if isinstance(raised, ValidationFailed):
        assert body["detail"][0]["code"] == "no_default_tree"
    else:
        assert body["detail"]["code"] == raised.code
    assert batches["batch"].replaced
    assert _stored_bytes(app, repo) == before
    assert app.state.jev_catalog.load().get("default").token_id == 2
    assert app.state.publisher.current.snapshot_revision == revision


def test_fingerprint_change_during_publish_rolls_back(core_stack, monkeypatch):
    """装配后组合指纹变化：整批回滚（``GraphChangedDuringLoad`` → 503）。"""
    client, app, repo = core_stack
    created = create_service(client, app, service_input(model="jev-a"))
    _live_default_graph(repo)
    app.state.publisher.refresh()
    before = _stored_bytes(app, repo)
    revision = app.state.publisher.current.snapshot_revision
    publisher = app.state.publisher
    real_fingerprint = publisher.route_fingerprint
    calls = []

    def drifting_fingerprint():
        calls.append(1)
        value = real_fingerprint()
        return "0" * 64 if len(calls) == 2 else value

    monkeypatch.setattr(publisher, "route_fingerprint", drifting_fingerprint)
    response = confirm_update(client, created.json()["revision"],
                              service_input(model="jev-b"), status=503)

    assert response.status_code == 503, response.text
    assert "changed during publish" in response.json()["detail"]["message"]
    assert _stored_bytes(app, repo) == before
    assert app.state.publisher.current.snapshot_revision == revision
    assert app.state.publisher.status()["last_load_error"] == ""


def test_publish_success_writes_bytes_and_publishes_the_route_set(core_stack):
    """发布成功：目录与图目标字节落盘、路由集重发、无加载错误。"""
    client, app, repo = core_stack
    created = create_service(client, app, service_input(model="jev-a"))
    _live_default_graph(repo)
    app.state.publisher.refresh()
    before = _stored_bytes(app, repo)
    revision = app.state.publisher.current.snapshot_revision

    result = confirm_update(client, created.json()["revision"],
                            service_input(model="jev-b"))

    assert result.status_code == 200, result.text
    assert result.json()["updated_trees"] == ["live"]
    assert result.json()["graph_status"]["stale"] is False
    assert "publish_error" not in result.json()
    assert _stored_bytes(app, repo) != before
    assert repo.get("live").runtime.jev.model == "jev-b"
    assert app.state.jev_catalog.load().get("default").model == "jev-b"
    published = app.state.publisher.current
    assert published.snapshot_revision != revision
    assert published.default_snapshot.jev.model == "jev-b"
    assert app.state.publisher.status()["last_load_error"] == ""


def _fail_prepare_with(app, monkeypatch, exc):
    """让候选快照装配（提交后阶段）抛指定异常。"""

    def failing_prepare(_trees, _fingerprint):
        raise exc

    monkeypatch.setattr(app.state.publisher, "prepare", failing_prepare)
    return TestClient(app, raise_server_exceptions=False)


@pytest.mark.parametrize("failure, expected_status", [
    pytest.param(lambda: JevCredentialError(503, "token_factory_unavailable"),
                 503, id="credential-5xx"),
    pytest.param(lambda: RuntimeError("snapshot build failed"),
                 500, id="runtime-error"),
    pytest.param(lambda: GraphChangedDuringLoad(
        "catalog or route set changed during publish"), 503, id="graph-changed"),
    pytest.param(lambda: GraphStorageError("publish I/O failed"),
                 503, id="io-error"),
])
def test_non_strict_publish_failure_rolls_back(
        core_stack, monkeypatch, failure, expected_status):
    """非严格写入 + 基础设施/内部失败：整批回滚并抛原异常，绝不返回 200。

    审核前语义：只有 4xx 类拒绝（``JevCatalogError`` / ``ValidationFailed`` /
    ``JevCredentialError(<500)``）允许保留目录写入；token-factory 5xx、内部异常、
    I/O 与指纹变化都必须恢复旧字节并抛出。Key-only 更新不改图字节，但目录写入
    同样回滚——不能落一个「已写盘但没凭据」的目录。

    保留侧见 :func:`test_non_strict_rejection_keeps_the_catalog_and_reports`；
    提交阶段失败见 :func:`test_commit_phase_failure_rolls_back_non_strict_writes`。
    """
    client, app, repo = core_stack
    created = create_service(client, app, service_input(model="jev-a"))
    _live_default_graph(repo)
    app.state.publisher.refresh()
    before = _stored_bytes(app, repo)
    published_revision = app.state.publisher.current.snapshot_revision
    raised = failure()
    unsafe = _fail_prepare_with(app, monkeypatch, raised)

    response = confirm_update(unsafe, created.json()["revision"],
                              service_input(token_id=3, model="jev-a"),
                              status=expected_status)

    assert response.status_code == expected_status, response.text
    if isinstance(raised, JevCredentialError):
        assert response.json()["detail"] == raised.code
    elif isinstance(raised, GraphStorageError):
        assert response.json()["detail"]["code"] == "graph_storage_error"
    assert _stored_bytes(app, repo) == before
    assert app.state.jev_catalog.load().get("default").token_id == 2
    publisher = app.state.publisher
    assert publisher.current.snapshot_revision == published_revision
    # 旧快照继续服务：仍是回滚后的旧 Key。
    assert publisher.current.default_snapshot.jev.api_key == "key-2"
    # 回滚后的 refresh() 重建了旧快照：不残留失败标记。
    assert publisher.status()["last_load_error"] == ""


@pytest.mark.parametrize("failure, expected_code", [
    pytest.param(lambda: JevCredentialError(422, "unknown_jev_service"),
                 "unknown_jev_service", id="credential-4xx"),
    pytest.param(lambda: ValidationFailed([Issue("no_default_tree")]),
                 "route_set_invalid", id="validation-failed"),
    pytest.param(lambda: JevCatalogError(422, "jev_catalog_conflict"),
                 "jev_catalog_conflict", id="catalog-rejection"),
])
def test_non_strict_rejection_keeps_the_catalog_and_reports(
        core_stack, monkeypatch, failure, expected_code):
    """非严格写入 + 可拒绝内容：保留目录写入，返回成功码 + ``publish_error``。

    4xx 类拒绝说明启用集合里还有别的坏图/坏引用，回滚会让「空目录 + 多张引用图」
    永远补不齐服务；保留后运维补齐其余缺失服务即可自然发布。
    """
    client, app, repo = core_stack
    created = create_service(client, app, service_input(model="jev-a"))
    _live_default_graph(repo)
    app.state.publisher.refresh()
    graph_before, catalog_before = _stored_bytes(app, repo)
    published_revision = app.state.publisher.current.snapshot_revision
    raised = failure()
    _fail_prepare_with(app, monkeypatch, raised)

    result = confirm_update(client, created.json()["revision"],
                            service_input(token_id=3, model="jev-a"))

    assert result.status_code == 200, result.text
    body = result.json()
    assert body["updated_trees"] == []
    assert body["publish_error"]["code"] == expected_code
    if isinstance(raised, ValidationFailed):
        _assert_publish_issues(body["publish_error"])
    # Key-only 不写图：图字节保持，目录确实写入了新 token_id。
    assert (repo.graphs / "live.json").read_bytes() == graph_before
    assert app.state.jev_catalog.path.read_bytes() != catalog_before
    assert app.state.jev_catalog.load().get("default").token_id == 3
    assert body["graph_status"]["stale"] is True
    # 失败被记录，但已发布路由集保持不变（没有半发布），旧快照仍用旧 Key。
    publisher = app.state.publisher
    assert publisher.status()["last_load_error"] == str(raised)
    assert publisher.current.snapshot_revision == published_revision
    assert publisher.current.default_snapshot.jev.api_key == "key-2"


def test_non_strict_fingerprint_change_rolls_back(core_stack, monkeypatch):
    """非严格写入 + 组合指纹漂移：整批回滚（``GraphChangedDuringLoad`` → 503）。

    与 :func:`test_fingerprint_change_during_publish_rolls_back` 对称：同一漂移
    在 Key-only 更新（``strict_publish=False``）下也必须回滚，指纹变化不是可保留
    的 4xx 拒绝。
    """
    client, app, repo = core_stack
    created = create_service(client, app, service_input(model="jev-a"))
    _live_default_graph(repo)
    app.state.publisher.refresh()
    before = _stored_bytes(app, repo)
    revision = app.state.publisher.current.snapshot_revision
    publisher = app.state.publisher
    real_fingerprint = publisher.route_fingerprint
    calls = []

    def drifting_fingerprint():
        calls.append(1)
        value = real_fingerprint()
        return "0" * 64 if len(calls) == 2 else value

    monkeypatch.setattr(publisher, "route_fingerprint", drifting_fingerprint)
    response = confirm_update(client, created.json()["revision"],
                              service_input(token_id=3, model="jev-a"),
                              status=503)

    assert response.status_code == 503, response.text
    assert "changed during publish" in response.json()["detail"]["message"]
    assert _stored_bytes(app, repo) == before
    assert app.state.jev_catalog.load().get("default").token_id == 2
    assert publisher.current.snapshot_revision == revision
    assert publisher.status()["last_load_error"] == ""


def test_strict_publish_failure_rolls_back_everything(core_stack, monkeypatch):
    """``strict_publish=True`` + 同一类异常：回滚目录与图，异常照原样抛出。"""
    client, app, repo = core_stack
    created = create_service(client, app, service_input(model="jev-a"))
    _live_default_graph(repo)
    app.state.publisher.refresh()
    before = _stored_bytes(app, repo)
    revision = app.state.publisher.current.snapshot_revision
    failure = JevCredentialError(503, "token_factory_unavailable")

    def failing_prepare(_trees, _fingerprint):
        raise failure

    monkeypatch.setattr(app.state.publisher, "prepare", failing_prepare)
    unsafe = TestClient(app, raise_server_exceptions=False)
    response = confirm_update(unsafe, created.json()["revision"],
                              service_input(model="jev-b"), status=503)

    assert response.status_code == 503, response.text
    assert response.json()["detail"] == "token_factory_unavailable"
    assert _stored_bytes(app, repo) == before
    assert app.state.jev_catalog.load().get("default").model == "jev-a"
    assert app.state.publisher.current.snapshot_revision == revision
    # 旧快照继续服务：仍是目录里的旧 Key，不是回滚后的新配置。
    assert app.state.publisher.current.default_snapshot.jev.api_key == "key-2"


def test_publish_phase_failure_rolls_back_non_strict_writes(
        core_stack, monkeypatch):
    """``publish()`` 失败同样受裁决：非严格写入遇内部异常仍整批回滚并抛出。"""
    client, app, repo = core_stack
    created = create_service(client, app, service_input(model="jev-a"))
    _live_default_graph(repo)
    app.state.publisher.refresh()
    before = _stored_bytes(app, repo)
    revision = app.state.publisher.current.snapshot_revision

    def failing_publish(_prepared):
        raise RuntimeError("publisher exploded")

    monkeypatch.setattr(app.state.publisher, "publish", failing_publish)
    unsafe = TestClient(app, raise_server_exceptions=False)
    response = confirm_update(unsafe, created.json()["revision"],
                              service_input(token_id=3, model="jev-a"),
                              status=500)

    assert response.status_code == 500, response.text
    assert _stored_bytes(app, repo) == before
    assert app.state.jev_catalog.load().get("default").token_id == 2
    assert app.state.publisher.current.snapshot_revision == revision


def test_publish_phase_rejection_keeps_non_strict_writes(
        core_stack, monkeypatch):
    """``publish()`` 抛 4xx 拒绝：谓词同样裁决，保留目录写入并返回 publish_error。"""
    client, app, repo = core_stack
    created = create_service(client, app, service_input(model="jev-a"))
    _live_default_graph(repo)
    app.state.publisher.refresh()
    graph_before = (repo.graphs / "live.json").read_bytes()
    revision = app.state.publisher.current.snapshot_revision

    def failing_publish(_prepared):
        raise JevCredentialError(422, "unknown_jev_service")

    monkeypatch.setattr(app.state.publisher, "publish", failing_publish)
    result = confirm_update(client, created.json()["revision"],
                            service_input(token_id=3, model="jev-a"))

    assert result.status_code == 200, result.text
    body = result.json()
    assert body["publish_error"]["code"] == "unknown_jev_service"
    assert body["graph_status"]["stale"] is True
    assert (repo.graphs / "live.json").read_bytes() == graph_before
    assert app.state.jev_catalog.load().get("default").token_id == 3
    assert app.state.publisher.current.snapshot_revision == revision


def test_publish_phase_failure_rolls_back_strict_writes(core_stack, monkeypatch):
    """同一 ``publish()`` 失败 + ``strict_publish=True``：回滚后抛原异常。"""
    client, app, repo = core_stack
    created = create_service(client, app, service_input(model="jev-a"))
    _live_default_graph(repo)
    app.state.publisher.refresh()
    before = _stored_bytes(app, repo)
    revision = app.state.publisher.current.snapshot_revision

    def failing_publish(_prepared):
        raise RuntimeError("publisher exploded")

    monkeypatch.setattr(app.state.publisher, "publish", failing_publish)
    unsafe = TestClient(app, raise_server_exceptions=False)
    response = confirm_update(unsafe, created.json()["revision"],
                              service_input(model="jev-b"), status=500)

    assert response.status_code == 500, response.text
    assert _stored_bytes(app, repo) == before
    assert app.state.jev_catalog.load().get("default").model == "jev-a"
    assert app.state.publisher.current.snapshot_revision == revision


def test_catalog_stage_uses_a_shared_file_batch(tmp_path):
    """目录与图共用同一批次的暂存/提交语义（未提交时磁盘不变）。"""
    from router.store.jev_services import JevServiceCatalogRepo
    from router.jev.catalog import JevServiceCatalog, ManagedJevService

    repo = JevServiceCatalogRepo(tmp_path)
    repo.initialize()
    before = repo.path.read_bytes()
    batch = FileBatch()
    repo.stage(batch, JevServiceCatalog().upsert(ManagedJevService(
        id="x", token_id=2, base_url="http://tf.test", model="m")), repo.revision())
    assert repo.path.read_bytes() == before      # 只暂存，不写盘
    batch.discard()
    assert repo.path.read_bytes() == before
