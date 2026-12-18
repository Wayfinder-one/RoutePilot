"""托管 JEV 目录的双服务端到端（spec §11.3）。

本用例用真实的 Console + Core 工厂与一个假 token-factory 走完整链路（pytest 没有
浏览器，因此控制台侧的动作走页面同款的 ``/admin/jev*`` 代理端点，而不是点击 DOM）：

1. 目录里的服务选择的是**实际 Key**（含子 KEY，不映射主 KEY）；
2. 两张图引用该服务（一张启用），决策请求带着该 Key 打到 ``/v1/systemone``，
   提示词/窗口来自服务目录；
3. 修改窗口/提示词/模型 → 影响确认 → 两张图同步，启用图立即用新配置；
4. 只换 Key → 图字节不变，但运行快照改用新 Key；
5. 重启 Core → 目录与快照从 PVC 和 token-factory 重建，Console 无持久状态；
6. token-factory / 图校验故障 → 无半更新、无密钥泄漏。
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
from router.routing.tree import tree_from_dict
from tests.routing_fixtures import (
    admin_session,
    core_app_for,
    default_graph_dir,
    test_settings,
    tree_dict,
)

JEV_BASE_URL = "http://jev.test"
KEY_A = "sk-qa-key-a"
KEY_B = "sk-qa-key-b"
KEY_SUB = "sk-qa-key-sub"


class TokenFactory:
    """假 token-factory：令牌目录 + 取 Key + ``/v1/models``（按 Bearer 区分令牌）。"""

    def __init__(self, *, tokens=None, models=None):
        self.tokens = tokens if tokens is not None else [
            {"id": 2, "name": "jev-main", "status": 1, "expired_time": -1,
             "parent_id": 0, "token_type": 0,
             "sub_tokens": [{"id": 3, "name": "jev-child", "status": 1,
                             "expired_time": -1, "parent_id": 2,
                             "token_type": 4}]},
            {"id": 5, "name": "canvas-root", "status": 1, "expired_time": -1,
             "parent_id": 0, "token_type": 0},
        ]
        self.models = models if models is not None else {
            2: [{"id": "jev-a", "supported_endpoint_types": ["systemone"]},
                {"id": "jev-b", "supported_endpoint_types": ["systemone"]},
                {"id": "fast", "supported_endpoint_types": ["openai"]}],
            3: [{"id": "jev-a", "supported_endpoint_types": ["systemone"]},
                {"id": "jev-b", "supported_endpoint_types": ["systemone"]}],
            5: [{"id": "auto", "supported_endpoint_types": ["openai"]},
                {"id": "fast", "supported_endpoint_types": ["openai"]}],
        }
        self.keys = {2: KEY_A, 3: KEY_SUB, 5: "sk-canvas-root"}
        self.key_requests: list[int] = []
        self.fail_key = False
        self.fail_models = False

    # ── 传输层（Core 是同步 client，Console 是异步 client） ──────────────
    def _payload(self, path: str):
        if path == "/api/v1/api-gateway/token/":
            return 200, {"success": True, "data": {
                "page": 1, "page_size": 100, "total": len(self.tokens),
                "items": self.tokens}}
        if path.startswith("/api/v1/api-gateway/token/") and path.endswith("/key"):
            if self.fail_key:
                return 503, {"message": "down"}
            token_id = int(path.split("/")[-2])
            self.key_requests.append(token_id)
            if token_id not in self.keys:
                return 404, {"message": "not found"}
            return 200, {"success": True, "data": {"key": self.keys[token_id]}}
        if path == "/v1/models":
            return None, None
        return 404, {"message": "not found"}

    def sync_transport(self):
        def handler(request: httpx.Request) -> httpx.Response:
            status, body = self._payload(request.url.path)
            return httpx.Response(status, json=body)

        return httpx.MockTransport(handler)

    def async_transport(self):
        state = self

        def handler(request: httpx.Request) -> httpx.Response:
            path = request.url.path
            if path == "/v1/models":
                if state.fail_models:
                    return httpx.Response(500, json={"message": "down"})
                auth = request.headers.get("authorization", "")
                token_id = 0
                for candidate, key in state.keys.items():
                    if auth == "Bearer " + key:
                        token_id = candidate
                return httpx.Response(200, json={
                    "object": "list", "data": state.models.get(token_id, [])})
            status, body = state._payload(path)
            return httpx.Response(status, json=body)

        return httpx.MockTransport(handler)


class JevUpstream:
    """假决策服务：记录 Authorization/模型/state，按脚本返回 choice 答案。"""

    def __init__(self):
        self.calls: list[dict] = []
        self.fail = False

    def transport(self):
        state = self

        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path != "/v1/systemone":
                return httpx.Response(404, json={"detail": "not found"})
            body = json.loads(request.content or b"{}")
            state.calls.append({
                "authorization": request.headers.get("authorization", ""),
                "model": body.get("model", ""),
                "state": body.get("state", ""),
            })
            if state.fail:
                return httpx.Response(502, json={"detail": "jev down"})
            answers = {}
            for key, question in (body.get("questions") or {}).items():
                if question.get("type") == "choice":
                    labels = list((question.get("criteria") or {}).keys())
                    share = 1.0 / len(labels) if labels else 1.0
                    answers[key] = {
                        "type": "choice",
                        "probabilities": {label: share for label in labels}}
                elif question.get("type") == "noul":
                    answers[key] = {"type": "noul", "noul": 0.5}
                else:
                    levels = question.get("criteria") or [0, 1]
                    answers[key] = {
                        "type": "score",
                        "score": float(len(levels) - 1),
                        "legend": {str(index): level
                                   for index, level in enumerate(levels)},
                    }
            return httpx.Response(200, json={
                "answers": answers,
                "usage": {"input_tokens": 12, "output_tokens": 0},
            })

        return httpx.MockTransport(handler)


def service_body(**overrides):
    value = {
        "id": "svc", "token_id": 2, "model": "jev-a", "timeout_seconds": 10,
        "state_template": "{request}",
        "input_tokens": 1024, "context_tokens": 4096,
    }
    value.update(overrides)
    return value


def graph_document(tree_id: str, *, model: str = "jev-a"):
    raw = tree_dict(tree_id)
    raw["jev"] = {
        "id": "svc", "base_url": JEV_BASE_URL, "model": model, "key_env": "",
        "timeout_seconds": 10,
        "state_template": "{request}",
    }
    raw["jev_window"] = {"input_tokens": 1024, "context_tokens": 4096}
    raw.pop("enabled", None)
    raw.pop("default", None)
    return raw


class Stack:
    def __init__(self, tmp_path, *, token_factory, jev):
        self.tmp_path = tmp_path
        self.graph_dir = default_graph_dir(tmp_path)
        self.token_factory = token_factory
        self.jev = jev
        self.settings = CoreSettings(
            graph_dir=self.graph_dir,
            logging=LogSinkSettings(type="disabled"),
            token_factory_base_url="http://token-factory.test",
            token_factory_admin_token="qa-admin",
        )
        self.kernel = self._kernel()
        config_path = tmp_path / "core.json"
        config_path.write_text(json.dumps({"providers": [{
            "name": "local", "base_url": "http://upstream.test/v1",
            "key_env": "", "reasoning_format": "openai"}]}), encoding="utf-8")
        self.console = create_app(
            test_settings(tmp_path, config_path=str(config_path)),
            transport=token_factory.async_transport(),
            core_transport=core_app_for(tmp_path, app=self.kernel),
        )
        self.client = TestClient(self.console, raise_server_exceptions=False)
        # 开源保留账号门（spec §4.3.4）：控制台侧的 /admin/jev* 代理像浏览器
        # 一样带真实 /admin/login 会话。
        admin_session(self.client)
        self.kernel_client = TestClient(self.kernel, raise_server_exceptions=False)

    def _kernel(self):
        return create_core_app(
            self.settings,
            transport=self.jev.transport(),
            token_factory_transport=self.token_factory.sync_transport(),
        )

    def restart_core(self):
        """模拟 Core 重启：同一 PVC 重新装配，目录与快照必须自恢复。"""
        self.kernel = self._kernel()
        self.console = create_app(
            test_settings(self.tmp_path,
                          config_path=str(self.tmp_path / "core.json")),
            transport=self.token_factory.async_transport(),
            core_transport=core_app_for(self.tmp_path, app=self.kernel),
        )
        self.client = TestClient(self.console, raise_server_exceptions=False)
        admin_session(self.client)
        self.kernel_client = TestClient(self.kernel, raise_server_exceptions=False)


@pytest.fixture
def stack(tmp_path):
    token_factory = TokenFactory()
    jev = JevUpstream()
    built = Stack(tmp_path, token_factory=token_factory, jev=jev)
    created = built.client.post("/admin/jev", json={
        "service": service_body(),
        "base_revision": built.client.get("/admin/jev").json()["revision"],
    })
    assert created.status_code == 201, created.text
    yield built, token_factory, jev


def create_graph(stack, tree_id, *, model="jev-a"):
    created = stack.client.post("/admin/trees", json={
        **graph_document(tree_id, model=model), "root_token_id": 5})
    assert created.status_code == 201, created.text
    return created.json()["tree"]


def confirm_update(client, revision, body):
    preview = client.put("/admin/jev/svc", json={
        "service": body, "base_revision": revision})
    assert preview.status_code == 409, preview.text
    detail = preview.json()["detail"]
    assert detail["code"] == "jev_impact_confirmation_required"
    response = client.put("/admin/jev/svc", json={
        "service": body, "base_revision": revision, "impact_confirmed": True,
        "graph_base_documents": {
            row["id"]: row["document_sha256"] for row in detail["graphs"]},
    })
    return response, detail


# --------------------------------------------------------------------------- #
# 1. 实际 Key + SystemOne 模型 + 草稿试连
# --------------------------------------------------------------------------- #
def test_catalog_uses_the_actual_selected_key_including_subkeys(stack):
    built, token_factory, jev = stack
    # 子 KEY 用自身 ID：目录保存 3，取 Key 就打 #3。
    created = built.client.post("/admin/jev", json={
        "service": service_body(id="sub-svc", token_id=3, model="jev-b"),
        "base_revision": built.client.get("/admin/jev").json()["revision"],
    })
    assert created.status_code == 201, created.text
    assert created.json()["service"]["token_id"] == 3

    token_factory.key_requests.clear()
    tested = built.client.post("/admin/jev/test", json={
        "service": service_body(id="sub-svc", token_id=3, model="jev-b"),
        "text": "probe",
    })
    assert tested.status_code == 200, tested.text
    assert token_factory.key_requests == [3], \
        "the sub KEY was mapped to its parent instead of using its own id"
    assert jev.calls[-1]["authorization"] == "Bearer " + KEY_SUB
    assert jev.calls[-1]["model"] == "jev-b"


def test_draft_test_before_saving_a_brand_new_service(stack):
    built, _token_factory, jev = stack
    before = built.client.get("/admin/jev").json()
    response = built.client.post("/admin/jev/test", json={
        "service": service_body(id="new-draft"), "text": "你好"})
    assert response.status_code == 200, response.text
    assert response.json()["answers"]["routing_team"]["selected_key"]
    assert "sk-qa-key" not in response.text
    assert built.client.get("/admin/jev").json() == before


# --------------------------------------------------------------------------- #
# 2. 同步全部引用图 + Key-only + 运行快照
# --------------------------------------------------------------------------- #
def test_update_syncs_every_reference_and_publishes_the_new_runtime(stack):
    built, token_factory, jev = stack
    create_graph(built, "one")
    create_graph(built, "two")
    enable = built.client.post("/admin/trees/one/enable")
    assert enable.status_code == 200, enable.text
    revision = built.client.get("/admin/jev").json()["revision"]

    changed = service_body(
        token_id=3, model="jev-b", input_tokens=2048,
        state_template="【请求】{request}")
    confirmed, detail = confirm_update(built.client, revision, changed)
    assert confirmed.status_code == 200, confirmed.text
    assert confirmed.json()["updated_trees"] == ["one", "two"]
    assert sorted(row["id"] for row in detail["graphs"]) == ["one", "two"]

    for tree_id in ("one", "two"):
        tree = built.kernel.state.graph_repo.get(tree_id)
        assert tree.runtime.jev.model == "jev-b"
        assert tree.runtime.jev_input_tokens == 2048
        assert "token_id" not in tree.runtime.jev.snapshot_dict()

    # 启用图立即使用新配置：快照里的 Key 是子 KEY（#3），模板来自目录。
    snapshot = built.kernel.state.publisher.current.default_snapshot
    assert snapshot.jev.api_key == KEY_SUB
    assert "sk-qa-key" not in snapshot.content

    token_factory.key_requests.clear()
    jev.calls.clear()
    tried = built.client.post("/admin/try", json={
        "tree_id": "one", "text": "帮我分析这段复杂代码",
        "now": "2026-11-20T10:00:00+08:00",
        "request_facts": {"has_tool_history": False},
    })
    assert tried.status_code == 200, tried.text
    assert token_factory.key_requests == [3]
    assert jev.calls[-1]["authorization"] == "Bearer " + KEY_SUB
    assert "帮我分析这段复杂代码" in jev.calls[-1]["state"]


def test_key_only_update_keeps_graph_bytes_and_republishes_the_snapshot(stack):
    built, token_factory, jev = stack
    create_graph(built, "one")
    assert built.client.post("/admin/trees/one/enable").status_code == 200
    before_bytes = (built.kernel.state.graph_repo.graphs / "one.json").read_bytes()
    before_content = built.kernel.state.publisher.current.default_snapshot.content

    revision = built.client.get("/admin/jev").json()["revision"]
    confirmed, _detail = confirm_update(
        built.client, revision, service_body(token_id=3, model="jev-a"))
    assert confirmed.status_code == 200, confirmed.text
    assert confirmed.json()["updated_trees"] == []
    assert (built.kernel.state.graph_repo.graphs / "one.json").read_bytes() == \
        before_bytes

    snapshot = built.kernel.state.publisher.current.default_snapshot
    assert snapshot.jev.api_key == KEY_SUB
    # 快照内容（版本信息）不变，但内存里的 Key 换了：只改 Key 不是图变更。
    assert snapshot.content == before_content

    token_factory.key_requests.clear()
    jev.calls.clear()
    built.client.post("/admin/try", json={
        "tree_id": "one", "text": "你好", "now": "2026-11-20T10:00:00+08:00",
        "request_facts": {"has_tool_history": False},
    })
    assert token_factory.key_requests == [3]
    assert jev.calls[-1]["authorization"] == "Bearer " + KEY_SUB


def test_enabled_graph_publishes_when_the_catalog_changes_under_it(stack):
    """Key-only 更新后发布器必须重建快照（组合指纹包含目录 revision）。"""
    built, _token_factory, _jev = stack
    create_graph(built, "one")
    assert built.client.post("/admin/trees/one/enable").status_code == 200
    fingerprint = built.kernel.state.publisher.route_fingerprint()
    revision = built.client.get("/admin/jev").json()["revision"]
    confirmed, _detail = confirm_update(
        built.client, revision, service_body(token_id=3, model="jev-a"))
    assert confirmed.status_code == 200
    assert built.kernel.state.publisher.route_fingerprint() != fingerprint
    assert built.kernel.state.publisher.status()["stale"] is False


# --------------------------------------------------------------------------- #
# 3. 重启恢复 + 失败语义
# --------------------------------------------------------------------------- #
def test_restart_rebuilds_the_catalog_and_the_snapshot(stack):
    built, token_factory, _jev = stack
    create_graph(built, "one")
    assert built.client.post("/admin/trees/one/enable").status_code == 200
    revision = built.client.get("/admin/jev").json()["revision"]

    built.restart_core()
    assert built.client.get("/admin/jev").json()["revision"] == revision
    snapshot = built.kernel.state.publisher.current.default_snapshot
    assert snapshot.jev.api_key == KEY_A
    assert snapshot.jev.model == "jev-a"
    # 目录仍在 PVC 上：Console 侧没有任何持久状态。
    assert json.loads((built.tmp_path / "routing-graph" / "jev-services.json")
                      .read_text(encoding="utf-8"))["services"][0]["id"] == "svc"


def test_token_factory_failure_leaves_no_half_update(stack):
    built, token_factory, _jev = stack
    create_graph(built, "one")
    revision = built.client.get("/admin/jev").json()["revision"]
    graph_before = (built.kernel.state.graph_repo.graphs / "one.json").read_bytes()

    token_factory.fail_key = True
    try:
        response, _detail = confirm_update(
            built.client, revision, service_body(model="jev-b"))
        assert response.status_code == 200, response.text
        # 停用图不发布快照：目录与图仍然同批次落盘，没有半更新。
        assert (built.kernel.state.graph_repo.graphs / "one.json").read_bytes() != graph_before
        assert built.client.get("/admin/jev").json()["services"][0]["model"] == "jev-b"
        assert "sk-qa-key" not in \
            (built.tmp_path / "routing-graph" / "jev-services.json").read_text(
                encoding="utf-8")
    finally:
        token_factory.fail_key = False


def test_failed_publish_rolls_back_both_files(stack, monkeypatch):
    built, token_factory, _jev = stack
    create_graph(built, "one")
    assert built.client.post("/admin/trees/one/enable").status_code == 200
    revision = built.client.get("/admin/jev").json()["revision"]
    graph_before = (built.kernel.state.graph_repo.graphs / "one.json").read_bytes()
    catalog_before = (built.tmp_path / "routing-graph" / "jev-services.json").read_bytes()

    def fail_prepare(*args, **kwargs):
        raise RuntimeError("snapshot build failed")

    monkeypatch.setattr(built.kernel.state.publisher, "prepare", fail_prepare)
    preview = built.client.put("/admin/jev/svc", json={
        "service": service_body(model="jev-b"), "base_revision": revision})
    assert preview.status_code == 409
    detail = preview.json()["detail"]
    response = built.client.put("/admin/jev/svc", json={
        "service": service_body(model="jev-b"), "base_revision": revision,
        "impact_confirmed": True,
        "graph_base_documents": {
            row["id"]: row["document_sha256"] for row in detail["graphs"]}})
    assert response.status_code == 500
    assert (built.kernel.state.graph_repo.graphs / "one.json").read_bytes() == graph_before
    assert (built.tmp_path / "routing-graph" / "jev-services.json").read_bytes() == catalog_before
    assert built.kernel.state.publisher.current.default_snapshot.jev.model == "jev-a"


def _break_kernel_token_factory(built):
    """只打断 Core 的同步 token-factory 客户端（Console 的异步客户端仍正常）。

    这是 Core 在快照装配里解析 Key 的真实故障形态：``prepare()`` 抛
    ``JevCredentialError(503, "token_factory_unavailable")``，而不是发布器被
    monkeypatch 掉。
    """
    built.kernel.state.jev_key_client.http = httpx.Client(
        transport=httpx.MockTransport(
            lambda request: httpx.Response(503, json={"message": "down"})))


def test_strict_update_rolls_back_when_core_cannot_resolve_keys(stack):
    """``strict_publish=True``（改写引用图）+ 基础设施 5xx：整批回滚后抛 503。"""
    built, _token_factory, _jev = stack
    create_graph(built, "one")
    assert built.client.post("/admin/trees/one/enable").status_code == 200
    graph_path = built.kernel.state.graph_repo.graphs / "one.json"
    catalog_path = built.tmp_path / "routing-graph" / "jev-services.json"
    graph_before = graph_path.read_bytes()
    catalog_before = catalog_path.read_bytes()
    revision = built.client.get("/admin/jev").json()["revision"]

    _break_kernel_token_factory(built)
    response, _detail = confirm_update(
        built.client, revision, service_body(model="jev-b"))

    assert response.status_code == 503, response.text
    assert response.json()["detail"] == "token_factory_unavailable"
    assert graph_path.read_bytes() == graph_before
    assert catalog_path.read_bytes() == catalog_before
    assert built.kernel.state.publisher.current.default_snapshot.jev.model == "jev-a"


def test_key_only_update_rolls_back_when_core_cannot_resolve_keys(stack):
    """``strict_publish=False``（Key-only）+ 同一故障：整批回滚后抛 503。

    与紧邻的 strict 用例对称：token-factory 5xx 不是可保留的 4xx 拒绝，目录
    写入与图字节都必须恢复旧内容，已发布快照继续用旧 Key。
    """
    built, _token_factory, _jev = stack
    create_graph(built, "one")
    assert built.client.post("/admin/trees/one/enable").status_code == 200
    graph_path = built.kernel.state.graph_repo.graphs / "one.json"
    catalog_path = built.tmp_path / "routing-graph" / "jev-services.json"
    graph_before = graph_path.read_bytes()
    catalog_before = catalog_path.read_bytes()
    revision = built.client.get("/admin/jev").json()["revision"]

    _break_kernel_token_factory(built)
    response, _detail = confirm_update(
        built.client, revision, service_body(token_id=3, model="jev-a"))

    assert response.status_code == 503, response.text
    assert response.json()["detail"] == "token_factory_unavailable"
    assert graph_path.read_bytes() == graph_before
    assert catalog_path.read_bytes() == catalog_before
    assert built.client.get("/admin/jev").json()["services"][0]["token_id"] == 2
    assert built.kernel.state.publisher.current.default_snapshot.jev.api_key == KEY_A


def test_unknown_service_and_deleted_graph_are_fail_closed(stack):
    built, _token_factory, _jev = stack
    create_graph(built, "one")
    # 目录删除被引用服务 → 409，图内 JEV 保持原样。
    revision = built.client.get("/admin/jev").json()["revision"]
    blocked = built.client.request("DELETE", "/admin/jev/svc", json={
        "base_revision": revision})
    assert blocked.status_code == 409
    assert blocked.json()["detail"]["code"] == "jev_service_referenced"
    assert built.kernel.state.graph_repo.get("one").runtime.jev.id == "svc"

    # 图引用目录里不存在的服务 → 试算/启用 fail closed（422 unknown_jev_service）。
    document = graph_document("ghost", model="jev-a")
    document["jev"]["id"] = "ghost"
    created = built.client.post("/admin/trees", json={
        **document, "root_token_id": 5})
    assert created.status_code == 201, created.text
    enabled = built.client.post("/admin/trees/ghost/enable")
    assert enabled.status_code in (422, 503), enabled.text
    assert "unknown_jev_service" in enabled.text or "jev_key_unavailable" in enabled.text


# --------------------------------------------------------------------------- #
# 4. 存量升级：目录被清空后必须能逐个恢复，而不是永远发布失败
# --------------------------------------------------------------------------- #
def test_empty_catalog_after_upgrade_recovers_one_service_at_a_time(tmp_path):
    """存量图仍引用旧服务、目录却为空（升级未预置）时的恢复路径。

    两张启用图分别引用 ``alpha`` / ``beta``；升级后目录空 → Core 不就绪。
    创建 ``alpha`` 时整组快照仍缺 ``beta``，但目录写入必须保留（否则第二次创建
    也会被第一次的失败回滚，永远补不齐）；补齐 ``beta`` 后自动就绪。
    """
    token_factory = TokenFactory()
    # 两张启用图不能共用一个主 KEY（root_token_conflict），#3 是子 KEY
    # （root_token_is_sub）：另起一个主 KEY #9，并把画布模型与 auto 加进它的集合。
    token_factory.tokens.append({"id": 9, "name": "second-root", "status": 1,
                                 "expired_time": -1, "parent_id": 0,
                                 "token_type": 0})
    token_factory.models[9] = [
        {"id": "auto", "supported_endpoint_types": ["openai"]},
        *token_factory.models[2],
    ]
    token_factory.keys[9] = "sk-qa-second-root"
    jev = JevUpstream()
    built = Stack(tmp_path, token_factory=token_factory, jev=jev)

    for service_id in ("alpha", "beta"):
        created = built.client.post("/admin/jev", json={
            "service": service_body(id=service_id),
            "base_revision": built.client.get("/admin/jev").json()["revision"],
        })
        assert created.status_code == 201, created.text

    for tree_id, service_id, root in (("one", "alpha", 5), ("two", "beta", 9)):
        document = graph_document(tree_id)
        document["jev"]["id"] = service_id
        created = built.client.post("/admin/trees", json={
            **document, "root_token_id": root})
        assert created.status_code == 201, created.text
        assert built.client.post(
            f"/admin/trees/{tree_id}/enable").status_code == 200
    # 就绪看的是**内核**的 /readyz（Console 的 readyz 只表示配置可加载）。
    assert built.kernel_client.get("/readyz").status_code == 200

    # 模拟「升级后没有任何预置目录」：删掉文件并重启 Core。
    (tmp_path / "routing-graph" / "jev-services.json").unlink()
    built.restart_core()
    assert built.client.get("/admin/jev").json()["services"] == []
    ready = built.kernel_client.get("/readyz")
    assert ready.status_code == 503
    assert "unknown_jev_service" in ready.text

    # 逐个补：第一个服务的目录写入必须保留（快照仍缺另一张图的服务）。
    first = built.client.post("/admin/jev", json={
        "service": service_body(id="alpha"),
        "base_revision": built.client.get("/admin/jev").json()["revision"],
    })
    assert first.status_code == 201, first.text
    assert first.json()["graph_status"]["ready"] is False
    assert first.json()["publish_error"]["code"] == "unknown_jev_service"
    assert [row["id"] for row in built.client.get("/admin/jev").json()["services"]] \
        == ["alpha"]

    # Key-only 更新同样不改图字节：发布仍失败时应保留目录写入（而不是回滚）。
    # 有引用图时（哪怕只换 Key）先走影响确认，再提交。
    key_only = built.client.put("/admin/jev/alpha", json={
        "service": service_body(id="alpha", token_id=3),
        "base_revision": built.client.get("/admin/jev").json()["revision"],
        "impact_confirmed": True,
        "graph_base_documents": {"one": built.client.get(
            "/admin/trees/one").json()["tree"]["document_sha256"]},
    })
    assert key_only.status_code == 200, key_only.text
    assert key_only.json()["updated_trees"] == []
    assert key_only.json()["publish_error"]["code"] == "unknown_jev_service"
    assert built.client.get("/admin/jev").json()["services"][0]["token_id"] == 3

    # 第二个服务补齐后自然就绪，图字节不变（目录值与原图一致）。
    second = built.client.post("/admin/jev", json={
        "service": service_body(id="beta"),
        "base_revision": built.client.get("/admin/jev").json()["revision"],
    })
    assert second.status_code == 201, second.text
    assert second.json()["graph_status"]["ready"] is True
    assert "publish_error" not in second.json()
    assert built.kernel_client.get("/readyz").status_code == 200
    snapshot = built.kernel.state.publisher.current.default_snapshot
    # alpha 已被 Key-only 更新到子 KEY #3，默认图（case-default 的等价物）用的就是它。
    assert snapshot.jev.api_key == KEY_SUB
