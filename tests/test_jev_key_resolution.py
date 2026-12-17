"""JEV 凭据解析与组合发布指纹（spec §5.3/§3.1）。

锁定四件事：

* Key 只来自「图内 ``jev.id`` → 托管目录 ``token_id`` → token-factory」，
  环境变量（旧 ``ROUTER_JEV_API_KEY``）永远不是来源；
* 同步 TF 客户端把失败归一为稳定 code，且 Key 不进入异常消息；
* 组合发布指纹只在目录 revision 变化时也变化（Key-only 更新能触发重建）；
* 启用校验的「Key 不可用」用目录服务 id 报告，而不是环境变量名。
"""
import hashlib
import json
from types import SimpleNamespace

import httpx
import pytest
from fastapi.testclient import TestClient

from router.api.core_app import create_core_app
from router.control.runtime import snapshot_parts
from router.control.validation import tree_issues
from router.core_config import CoreSettings, LogSinkSettings
from router.jev.catalog import JevServiceCatalog, ManagedJevService
from router.jev.config import DEFAULT_STATE_TEMPLATE
from router.jev.service import JevService
from router.jev.token_factory import (
    JevCredentialError,
    JevRuntimeResolver,
    TokenFactoryKeyClient,
)
from router.control.publishing import (
    build_snapshot_for_tree,
    combined_route_fingerprint,
)
from router.routing.tree import tree_from_dict
from router.store.jev_services import JevServiceCatalogRepo
from router.store.routing_trees import RoutingTreeRepo
from tests.routing_fixtures import (
    default_graph_dir,
    tree_dict,
    write_managed_jev_catalog,
)

TOKEN_FACTORY_SETTINGS = CoreSettings(
    token_factory_base_url="http://tf.test",
    token_factory_admin_token="admin-token",
    token_factory_admin_user_id=18,
)


def managed(token_id=12, **overrides):
    values = {
        "id": "svc", "token_id": token_id, "base_url": "http://tf.test",
        "model": "m", "state_template": "{request}",
    }
    values.update(overrides)
    return ManagedJevService(**values)


def test_resolver_uses_catalog_token_id_and_never_environment(monkeypatch):
    monkeypatch.setenv("ROUTER_JEV_API_KEY", "forbidden-old-key")
    catalog = JevServiceCatalog().upsert(managed())
    resolver = JevRuntimeResolver(catalog, lambda token_id: f"key-{token_id}")
    service = JevService(id="svc", base_url="http://tf.test", model="m",
                         key_env="ROUTER_JEV_API_KEY",
                         state_template="{request}")
    assert resolver(service) == "key-12"
    assert resolver(None) == ""


def test_resolver_fails_closed_for_unknown_service():
    resolver = JevRuntimeResolver(JevServiceCatalog(), lambda token_id: "k")
    service = JevService(id="ghost", base_url="http://tf.test", model="m")
    with pytest.raises(JevCredentialError) as error:
        resolver(service)
    assert (error.value.status_code, error.value.code) == (422, "unknown_jev_service")


def test_combined_fingerprint_changes_when_only_catalog_revision_changes():
    graphs = hashlib.sha256(b"graphs").hexdigest()
    first = hashlib.sha256(b"catalog-a").hexdigest()
    second = hashlib.sha256(b"catalog-b").hexdigest()
    assert combined_route_fingerprint(graphs, first) != \
        combined_route_fingerprint(graphs, second)
    assert combined_route_fingerprint(graphs, first) == \
        combined_route_fingerprint(graphs, first)


def test_token_factory_client_sends_admin_headers_and_returns_key():
    requests = []

    def handler(request):
        requests.append(request)
        return httpx.Response(200, json={"data": {"key": "plain-secret"}})

    client = TokenFactoryKeyClient(
        TOKEN_FACTORY_SETTINGS, transport=httpx.MockTransport(handler))
    assert client.key(7) == "plain-secret"
    assert requests[0].url.path == "/api/v1/api-gateway/token/7/key"
    assert requests[0].headers["authorization"] == "Bearer admin-token"
    assert requests[0].headers["new-api-user"] == "18"
    client.close()


@pytest.mark.parametrize("status, expected", [
    (404, (422, "jev_token_not_found")),
    (401, (503, "token_factory_unavailable")),
    (500, (503, "token_factory_unavailable")),
])
def test_token_factory_client_maps_http_failures(status, expected):
    client = TokenFactoryKeyClient(
        TOKEN_FACTORY_SETTINGS,
        transport=httpx.MockTransport(lambda request: httpx.Response(status)))
    with pytest.raises(JevCredentialError) as error:
        client.key(7)
    assert (error.value.status_code, error.value.code) == expected
    client.close()


def test_token_factory_client_never_leaks_key_or_body_in_errors():
    def handler(request):
        raise httpx.ConnectError("boom", request=request)

    client = TokenFactoryKeyClient(
        TOKEN_FACTORY_SETTINGS, transport=httpx.MockTransport(handler))
    with pytest.raises(JevCredentialError) as error:
        client.key(7)
    assert "boom" not in str(error.value)
    assert str(error.value) == "token_factory_unavailable"
    client.close()


def test_token_factory_client_requires_configuration():
    client = TokenFactoryKeyClient(
        CoreSettings(), transport=httpx.MockTransport(lambda request: None))
    with pytest.raises(JevCredentialError) as error:
        client.key(1)
    assert (error.value.status_code, error.value.code) == \
        (503, "token_factory_not_configured")
    client.close()


def test_snapshot_resolves_the_key_once_and_reports_catalog_service():
    calls = []

    def resolver(service):
        calls.append(service.id)
        return "resolved-once"

    tree = tree_from_dict({**tree_dict("main"), "enabled": True,
                           "root_token_id": 5})
    snapshot = build_snapshot_for_tree(tree, jev_key_for=resolver)
    assert calls == ["default"]
    assert snapshot.jev.api_key == "resolved-once"
    assert "resolved-once" not in snapshot.content


def test_snapshot_without_key_fails_closed_with_service_id():
    tree = tree_from_dict({**tree_dict("main"), "enabled": True,
                           "root_token_id": 5})
    with pytest.raises(Exception) as error:
        build_snapshot_for_tree(tree, jev_key_for=lambda service: "")
    assert "jev_key_unavailable" in str(error.value)


def test_enable_context_without_resolution_skips_key_check():
    """普通结构/草稿校验不查询 TF：没有解析结果时不报 Key 不可用。"""
    tree = tree_from_dict(tree_dict("main"))
    assert tree_issues(tree) == []


def test_snapshot_parts_uses_the_resolver_for_the_service_only():
    tree = tree_from_dict(tree_dict("main"))
    seen = []

    def resolver(service):
        seen.append(service)
        return "k"

    parts = snapshot_parts(tree.runtime, jev_key_for=resolver)
    assert [service.id for service in seen] == ["default"]
    assert parts["jev"].api_key == "k"


# ── 内核装配：目录 + 同步 TF client + 组合指纹 ─────────────────────────

def _kernel(tmp_path, *, tf_handler=None, graph=True):
    """内核 app；图文件在构造前写好，让启动期 refresh 就是真实装配路径。"""
    graph_dir = default_graph_dir(tmp_path)
    write_managed_jev_catalog(graph_dir)
    if graph:
        repository = RoutingTreeRepo(graph_dir)
        repository.initialize()
        repository.create(tree_from_dict({
            **tree_dict("main", enabled=True, default=True),
            "root_token_id": 5}))
    settings = CoreSettings(
        graph_dir=graph_dir, logging=LogSinkSettings(type="disabled"),
        token_factory_base_url="http://tf.test",
        token_factory_admin_token="admin-token",
    )
    handler = tf_handler or (
        lambda request: httpx.Response(200, json={"data": {"key": "kernel-key"}}))
    return create_core_app(
        settings, transport=httpx.MockTransport(
            lambda request: httpx.Response(200, json={
                "answers": {"route": {"type": "choice",
                                      "probabilities": {"候选 A": 1.0}}},
                "usage": {"input_tokens": 1, "output_tokens": 0}})),
        token_factory_transport=httpx.MockTransport(handler))


def test_kernel_wires_catalog_resolver_and_combined_fingerprint(tmp_path):
    app = _kernel(tmp_path)
    assert app.state.jev_catalog.load().get("default").token_id == 2
    snapshot = app.state.publisher.current.default_snapshot
    assert snapshot.jev.api_key == "kernel-key"
    # 组合指纹不等于图修订集指纹：目录 revision 也参与。
    assert app.state.publisher.route_fingerprint() != \
        app.state.graph_repo.route_fingerprint()
    assert app.state.publisher.status()["ready"] is True


def test_kernel_startup_survives_unavailable_token_factory(tmp_path):
    def handler(request):
        raise httpx.ConnectError("down", request=request)

    app = _kernel(tmp_path, tf_handler=handler)
    assert app.state.publisher.status()["ready"] is False
    assert app.state.publisher.status()["stale"] is True
    with TestClient(app, raise_server_exceptions=False) as client:
        assert client.get("/readyz").status_code == 503
        # 依赖恢复后后台重载能发布快照（同一个 Key 客户端仍然可用）。
        app.state.jev_key_client.http = httpx.Client(
            transport=httpx.MockTransport(
                lambda request: httpx.Response(200, json={"data": {"key": "late"}})))
        assert client.get("/readyz").status_code == 503
        app.state.publisher.refresh()
        assert client.get("/readyz").status_code == 200


def test_kernel_refresh_rebuilds_when_only_catalog_credentials_change(tmp_path):
    app = _kernel(tmp_path)
    before = app.state.publisher.current
    catalog = JevServiceCatalogRepo(app.state.settings.graph_dir)
    current = catalog.load().get("default")
    repository = RoutingTreeRepo(app.state.settings.graph_dir)
    before_bytes = (repository.graphs / "main.json").read_bytes()
    # Key-only：直接把目录里的 token_id 换掉（token 12 → 4）。
    catalog.initialize()
    from router.store.file_batch import FileBatch
    batch = FileBatch()
    catalog.stage(batch, catalog.load().upsert(
        ManagedJevService(**{**current.to_dict(), "token_id": 4})), catalog.revision())
    batch.commit()
    batch.discard()
    assert app.state.publisher.refresh_if_changed() is not None
    assert app.state.publisher.current is not before
    assert (repository.graphs / "main.json").read_bytes() == before_bytes


def test_kernel_catalog_file_and_graph_document_never_carry_the_key(tmp_path):
    app = _kernel(tmp_path)
    catalog_text = (app.state.jev_catalog.path).read_text(encoding="utf-8")
    graph_text = (app.state.graph_repo.graphs / "main.json").read_text(encoding="utf-8")
    for text in (catalog_text, graph_text):
        assert "kernel-key" not in text
        assert "api_key" not in text
    assert json.loads(graph_text)["jev"]["key_env"] == ""
    assert "token_id" not in json.loads(graph_text)["jev"]
