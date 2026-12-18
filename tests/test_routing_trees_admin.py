"""`/admin/trees` graph CRUD：保存载荷、校验分档、部门与多图生命周期语义。

Task 7 的 CRUD/校验分档用例，加上 Task 5 的部门设置、独立启停、默认图事务与
``_commit_enabled_changes()`` 回滚语义。
"""
from __future__ import annotations

import copy
import zlib
import json
from dataclasses import replace
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

from router.api.app import create_app
from router.api.routes_trees import TryIn, draft_tree
from router.routing.tree import tree_from_dict
from router.store.file_batch import replace_staged
from router.store.routing_trees import GraphStorageError
from tests.routing_fixtures import (
    GRAPH_CANVAS,
    admin_session,
    core_app,
    core_app_for,
    default_graph_dir,
    kernel_state,
    graph_dict,
    huge_chain_graph,
    runtime_dict,
    runtime_for_models,
    peripheral_transport,
    test_settings,
    tree_dict,
)


@pytest.fixture
def app(tmp_path):
    # 图管理经外围代理写入进程内内核；断言通过 app.test_kernel 读内核状态。
    kernel = core_app(tmp_path)
    peripheral = create_app(
        test_settings(tmp_path),
        # 假 token-factory 按托管目录应答凭据守卫；其余请求交给 JEV/上游 mock。
        transport=peripheral_transport(
            httpx.MockTransport(
                lambda request: httpx.Response(200, json={"answers": {}})),
            default_graph_dir(tmp_path)),
        core_transport=core_app_for(tmp_path, app=kernel),
    )
    peripheral.test_kernel = kernel
    return peripheral


@pytest.fixture
def client(app):
    # 开源保留账号门（spec §4.3.4）：/admin 写路径像浏览器一样带真实会话。
    client = TestClient(app)
    admin_session(client)
    return client


def create_tree(client, raw):
    """管理 DTO 只接受 root_token_id；生命周期 enabled/default 由服务端/启停端点写入。"""
    payload = {key: value for key, value in raw.items()
               if key not in ("enabled", "default")}
    return client.post("/admin/trees", json=payload)


def save_tree(client, payload, tree_id="main"):
    current = client.get(f"/admin/trees/{tree_id}").json()["tree"]
    body = dict(payload)
    body["base_document_sha256"] = current["document_sha256"]
    return client.put(f"/admin/trees/{tree_id}", json=body)


def graph_with_model(model="qwen3-8b"):
    root = graph_dict()
    for node in root["nodes"]:
        if node["type"] == "target":
            node["models"] = [{"model": model, "reasoning": None}]
    return root


def token_for(tree_id):
    """每张测试图默认绑一个稳定且互不相同的令牌（同令牌跨启用图会被拒绝）。"""
    return zlib.crc32(tree_id.encode("utf-8")) % 1_000_000 + 1


def tree_doc(tree_id="main", *, root=None, root_token_id=None, **kwargs):
    """自包含测试文档：默认绑一个按 tree_id 派生的稳定 root 令牌。

    v6 启用要求每张启用图绑定一个 root 令牌，测试里普遍 create 完就 enable，
    默认绑定让这些用例保持原意；需要空绑定时显式传 ``root_token_id=0``。
    """
    return tree_dict(tree_id, root=root,
                     root_token_id=(token_for(tree_id) if root_token_id is None
                                    else root_token_id), **kwargs)


def create_portable_tree(client, tree_id, root_token_id=None):
    raw = tree_doc(tree_id, root=graph_with_model("fast"),
                    root_token_id=(token_for(tree_id) if root_token_id is None
                                   else root_token_id))
    raw.update(runtime_dict())
    response = create_tree(client, raw)
    assert response.status_code == 201, response.text


def _canvas_state(app, tree_ids):
    """画布文件字节 + document_sha256：目录写不得改动任何已存画布。"""
    repo = kernel_state(app).graph_repo
    return {
        tree_id: ((repo.graphs / f"{tree_id}.json").read_bytes(),
                  repo.get(tree_id).document_sha256)
        for tree_id in tree_ids
    }


def test_stale_browser_save_returns_409_and_keeps_file(client):
    create_payload = tree_doc()
    create_payload.pop("enabled")
    create_payload.pop("default")
    created = client.post("/admin/trees", json=create_payload).json()["tree"]
    payload = tree_doc()
    payload.pop("enabled")
    payload.pop("default")
    payload["base_document_sha256"] = created["document_sha256"]
    payload["name"] = "第一次修改"
    assert client.put("/admin/trees/main", json=payload).status_code == 200

    payload["name"] = "过期修改"
    conflict = client.put("/admin/trees/main", json=payload)
    assert conflict.status_code == 409
    assert conflict.json()["detail"]["code"] == "graph_conflict"
    assert client.get("/admin/trees/main").json()["tree"]["name"] == "第一次修改"


def test_graph_crud_roundtrip_copy_enable_disable(client, app):
    # 新画布必须自带运行快照：root 与运行目录同时构造。
    raw = tree_doc(sticky={"enabled": True, "ttl_seconds": 1800},
                    root=graph_with_model())
    raw["canvas"] = {key: dict(value) for key, value in GRAPH_CANVAS.items()}
    raw["root"]["nodes"][0]["title"] = "请求入口"
    raw["canvas"]["start"] = {"x": 40, "y": 60}
    target = next(node for node in raw["root"]["nodes"] if node["type"] == "target")
    target["title"] = "展示说明"

    response = create_tree(client, raw)
    assert response.status_code == 201, response.text
    created = response.json()["tree"]
    assert created["enabled"] is False
    assert created["sticky"] == {"enabled": True, "ttl_seconds": 1800}
    assert create_tree(client, raw).status_code == 409

    saved = client.get("/admin/trees/main").json()["tree"]
    assert saved["canvas"]["start"] == {"x": 40, "y": 60}
    assert saved["root"]["nodes"][0]["title"] == "请求入口"
    saved_target = next(node for node in saved["root"]["nodes"] if node["type"] == "target")
    assert saved_target["title"] == "展示说明"
    assert saved["canvas"]["q"] == {"x": 200, "y": 0}

    updated_root = copy.deepcopy(saved["root"])
    updated_root["nodes"][1]["instructions"] = "重新选择能力"
    updated_canvas = copy.deepcopy(saved["canvas"])
    updated_canvas["safe"] = {"x": 400, "y": 200}
    response = save_tree(client, {"name": "改名", "root": updated_root, "canvas": updated_canvas})
    assert response.status_code == 200, response.text
    saved = client.get("/admin/trees/main").json()["tree"]
    assert saved["name"] == "改名"
    assert saved["root"]["nodes"][1]["instructions"] == "重新选择能力"
    assert saved["canvas"]["safe"] == {"x": 400, "y": 200}
    assert client.put("/admin/trees/main", json={"enabled": True}).status_code == 422

    source_before = _canvas_state(app, ("main",))
    published_before_copy = kernel_state(app).publisher.current.snapshot_revision

    copied = client.post("/admin/trees/main/copy", json={"id": "copy", "name": "副本"})
    assert copied.status_code == 201, copied.text
    copied_tree = copied.json()["tree"]
    assert copied_tree["id"] == "copy"
    assert copied_tree["name"] == "副本"
    assert copied_tree["enabled"] is False and copied_tree["default"] is False
    assert copied_tree["root_token_id"] == 0

    expected_root = copy.deepcopy(saved["root"])
    for node in expected_root["nodes"]:
        if node["type"] == "target":
            node["models"] = []
    assert copied_tree["root"] == expected_root
    assert copied_tree["root"]["error_fallback"] == saved["root"]["error_fallback"]
    assert copied_tree["canvas"] == saved["canvas"]
    # 复制保留 providers 和其他运行配置，但 KEY 与模型引用必须清空。
    assert copied_tree["backends"]["models"] == []
    assert copied_tree["backends"]["providers"] == saved["backends"]["providers"]
    for field in ("description", "timezone", "sticky", "jev", "jev_window", "time_periods"):
        assert copied_tree[field] == saved[field], field

    assert copied.json()["snapshot_revision"] == published_before_copy
    assert _canvas_state(app, ("main",)) == source_before

    enabled = client.post("/admin/trees/main/enable")
    assert enabled.status_code == 200, enabled.text
    assert kernel_state(app).publisher.current.default_snapshot.tree_id == "main"
    assert [tree["id"] for tree in enabled.json()["trees"] if tree["enabled"]] == ["main"]
    assert enabled.json()["snapshot_revision"] == kernel_state(app).publisher.current.snapshot_revision

    disabled = client.post("/admin/trees/main/disable")
    assert disabled.status_code == 200, disabled.text
    assert kernel_state(app).publisher.current.snapshots == {}
    assert not any(tree["enabled"] for tree in disabled.json()["trees"])


def test_copy_rejects_invalid_source_without_file(client, app):
    raw = tree_doc("invalid-source")
    raw["root"] = graph_with_model("not-in-snapshot")
    # 模拟修复前允许落盘的历史数据：target 模型不在该画布运行目录里。
    # 仓储只用于播种，公开 create/update 仍必须拒绝这类新写入。
    kernel_state(app).graph_repo.create(tree_from_dict(raw))
    source_before = _canvas_state(app, ("invalid-source",))
    target = kernel_state(app).graph_repo.graphs / "invalid-copy.json"
    assert not target.exists()

    response = client.post("/admin/trees/invalid-source/copy", json={
        "id": "invalid-copy", "name": "无效副本",
    })

    assert response.status_code == 422, response.text
    assert any(issue["code"] == "unknown_model" for issue in response.json()["detail"])
    assert not target.exists()
    assert _canvas_state(app, ("invalid-source",)) == source_before


def test_save_uses_lifecycle_specific_validation(client, app):
    assert create_tree(client, tree_doc(root=graph_with_model())).status_code == 201
    before = client.get("/admin/trees/main").json()["tree"]

    response = save_tree(client, {"root": graph_with_model("ghost")})
    assert response.status_code == 422, response.text
    assert any(issue["code"] == "unknown_model" for issue in response.json()["detail"])
    assert client.get("/admin/trees/main").json()["tree"] == before

    root = graph_with_model()
    for node in root["nodes"]:
        if node["type"] == "target":
            node["models"] = []
    response = save_tree(client, {"root": root})
    assert response.status_code == 200, response.text
    saved = client.get("/admin/trees/main").json()["tree"]
    assert saved["enabled"] is False
    assert all(not node["models"] for node in saved["root"]["nodes"]
               if node["type"] == "target")

    invalid_root = graph_with_model()
    invalid_root["nodes"] = [node for node in invalid_root["nodes"]
                             if node["type"] != "start"]
    response = save_tree(client, {"root": invalid_root})
    assert response.status_code == 422, response.text
    assert any(issue["code"] == "start_count" for issue in response.json()["detail"])
    assert client.get("/admin/trees/main").json()["tree"] == saved

    assert save_tree(client, {"root": graph_with_model()}).status_code == 200
    assert client.post("/admin/trees/main/enable").status_code == 200
    published = kernel_state(app).publisher.current.snapshot_revision

    response = save_tree(client, {"root": graph_with_model("ghost")})
    assert response.status_code == 422, response.text
    # 已启用图的保存先过外围 root/JEV 守卫（TF 已配置），因此未知模型既可能被
    # 外围判成 ``model_not_allowed``，也可能被内核判成 ``unknown_model``；两者
    # 的共同契约是「拒绝且不改变已存文档/已发布快照」。
    assert {issue["code"] for issue in response.json()["detail"]} & {
        "unknown_model", "model_not_allowed"}, response.json()["detail"]
    assert kernel_state(app).publisher.current.snapshot_revision == published

    root = graph_with_model()
    for node in root["nodes"]:
        if node["type"] == "target":
            node["models"] = []
    response = save_tree(client, {"root": root})
    assert response.status_code == 422, response.text
    assert any(issue["code"] == "target_models_required"
               for issue in response.json()["detail"])
    assert kernel_state(app).publisher.current.snapshot_revision == published

    root = graph_with_model()
    root["nodes"] = [node for node in root["nodes"] if node["type"] != "start"]
    response = save_tree(client, {"root": root})
    assert response.status_code == 422, response.text
    assert any(issue["code"] == "start_count" for issue in response.json()["detail"])
    assert kernel_state(app).publisher.current.snapshot_revision == published


def blank_draft_doc(tree_id="blank-draft"):
    """新建决策组的空草稿（spec §6.2）：start→target-1（无模型）、空 backends、
    jev 为 null、时段来自 JSON 目录（此处为空目录）。"""
    root = {
        "id": "root", "type": "graph",
        "nodes": [
            {"id": "start", "type": "start"},
            {"id": "target-1", "type": "target", "models": [], "priority": 1},
        ],
        "edges": [{
            "id": "e-start-out-target-1-in_1", "source": "start",
            "source_port": "out", "target": "target-1", "target_port": "in_1",
            "condition": None,
        }],
        "error_fallback": "target-1",
    }
    raw = tree_dict(tree_id, root=root, runtime={
        "backends": {"providers": [], "models": []},
        "jev": None,
        "jev_window": {"input_tokens": 1024, "context_tokens": 4096},
        "time_periods": [],
    })
    raw["canvas"] = {
        "start": {"x": 40, "y": 180},
        "target-1": {"x": 420, "y": 180},
    }
    return raw


def test_create_accepts_a_blank_disabled_draft(client):
    """POST 空草稿合法（spec §6.2）：停用草稿允许空 target.models；
    服务端仍然强制 enabled=False/default=False，启用校验留到 enable。"""
    response = create_tree(client, blank_draft_doc())

    assert response.status_code == 201, response.text
    tree = response.json()["tree"]
    assert tree["enabled"] is False
    assert tree["default"] is False
    target = next(node for node in tree["root"]["nodes"] if node["type"] == "target")
    assert target["models"] == []
    assert tree["backends"] == {"providers": [], "models": []}
    assert tree["jev"] is None
    assert [item["id"] for item in client.get("/admin/trees").json()["trees"]] == [
        "blank-draft"]


def test_update_blank_disabled_draft_allows_empty_target_models(client):
    """停用草稿的普通保存与新建一致：允许空 KEY/target，重新读取仍为空。"""
    raw = blank_draft_doc()
    raw["root_token_id"] = 0
    assert create_tree(client, raw).status_code == 201
    current = client.get("/admin/trees/blank-draft").json()["tree"]

    response = client.put("/admin/trees/blank-draft", json={
        "base_document_sha256": current["document_sha256"],
        "name": "改名", "root_token_id": 0,
    })

    assert response.status_code == 200, response.text
    saved = client.get("/admin/trees/blank-draft").json()["tree"]
    assert saved["name"] == "改名"
    assert saved["root_token_id"] == 0
    assert saved["enabled"] is False and saved["default"] is False
    target = next(node for node in saved["root"]["nodes"] if node["type"] == "target")
    assert target["models"] == []


def test_copy_accepts_blank_disabled_draft_and_resets_binding(client):
    """只有空 target 的合法草稿可以复制；副本统一回到未绑 KEY 状态。"""
    raw = blank_draft_doc()
    raw["root_token_id"] = 7
    assert create_tree(client, raw).status_code == 201

    response = client.post("/admin/trees/blank-draft/copy", json={
        "id": "blank-copy", "name": "空草稿副本",
    })

    assert response.status_code == 201, response.text
    copied = response.json()["tree"]
    assert copied["root_token_id"] == 0
    assert copied["enabled"] is False and copied["default"] is False
    assert copied["backends"]["models"] == []
    assert all(node["models"] == [] for node in copied["root"]["nodes"]
               if node["type"] == "target")
    assert copied["root"]["error_fallback"] == "target-1"


def test_copied_draft_can_be_enabled_after_reconfiguration(client):
    """副本重新绑定 KEY、恢复所需模型快照并配置 target 后可以启用。"""
    assert create_tree(client, tree_doc(root=graph_with_model())).status_code == 201
    source = client.get("/admin/trees/main").json()["tree"]
    assert client.post("/admin/trees/main/copy", json={
        "id": "copy", "name": "副本",
    }).status_code == 201

    response = save_tree(client, {
        "root_token_id": token_for("copy"),
        "root": graph_with_model(),
        "backends": source["backends"],
    }, tree_id="copy")
    assert response.status_code == 200, response.text

    enabled = client.post("/admin/trees/copy/enable")
    assert enabled.status_code == 200, enabled.text
    copied = client.get("/admin/trees/copy").json()["tree"]
    assert copied["enabled"] is True and copied["default"] is True
    assert copied["root_token_id"] == token_for("copy")
    assert client.get("/admin/trees/main").json()["tree"]["enabled"] is False


def test_enable_blank_draft_requires_target_models(client, app):
    """启用空草稿仍被服务端拦住：target_models_required，生命周期不变。"""
    raw = blank_draft_doc()
    kernel_state(app).graph_repo.create(tree_from_dict(raw))

    response = client.post("/admin/trees/blank-draft/enable")

    assert response.status_code == 422, response.text
    assert any(issue["code"] == "target_models_required"
               for issue in response.json()["detail"])
    tree = client.get("/admin/trees/blank-draft").json()["tree"]
    assert tree["enabled"] is False
    assert tree["default"] is False


ISSUE_KEYS = {"code", "zh", "en", "node_id", "edge_id", "port", "level",
              "params"}


def test_parse_failures_are_issue_arrays(client):
    # 必须携带完整运行字段，否则解析器在「四字段必须成组」处就拒绝，永远走不到
    # 坏 root 的图解析错误。这里断言具体的解析 detail，证明坏节点/旧类型确实被解析。
    response = create_tree(client, tree_doc("bad", root={
        "id": "root", "type": "graph",
        "nodes": [{"id": "n", "type": "bogus"}], "edges": [],
    }))
    assert response.status_code == 422, response.text
    detail = response.json()["detail"]
    assert isinstance(detail, list) and detail
    issue = detail[0]
    assert set(issue) == ISSUE_KEYS
    assert issue["code"] == "graph_parse_error"
    assert issue["level"] == "hard"
    assert issue["zh"] and issue["en"]
    assert "unknown node type 'bogus'" in issue["zh"]
    assert "unknown node type 'bogus'" in issue["en"]
    assert "runtime fields must appear together" not in issue["zh"]
    assert client.get("/admin/trees").json()["trees"] == []

    response = create_tree(client, tree_doc("old", root={"id": "x", "type": "jev"}))
    assert response.status_code == 422, response.text
    legacy = response.json()["detail"][0]
    assert set(legacy) == ISSUE_KEYS
    assert legacy["code"] == "graph_parse_error"
    assert "graph.type must be 'graph', got 'jev'" in legacy["zh"]
    assert "runtime fields must appear together" not in legacy["zh"]
    assert client.get("/admin/trees").json()["trees"] == []


def test_structure_failures_are_issue_arrays_with_locators(client):
    root = graph_with_model()
    root["nodes"].append({"id": "start-2", "type": "start"})
    response = create_tree(client, tree_doc(root=root))
    assert response.status_code == 422, response.text
    detail = response.json()["detail"]
    assert isinstance(detail, list)
    assert all(set(issue) == ISSUE_KEYS for issue in detail)
    assert any(issue["code"] == "start_count" for issue in detail)

    root = graph_with_model()
    root["edges"].append({
        "id": "e-ghost", "source": "start", "source_port": "out",
        "target": "ghost", "target_port": "in_1", "condition": None,
    })
    response = create_tree(client, tree_doc(root=root))
    assert response.status_code == 422, response.text
    issue = next(item for item in response.json()["detail"]
                 if item["code"] == "edge_endpoint_missing")
    assert issue["node_id"] == "ghost"
    assert issue["edge_id"] == "e-ghost"
    assert issue["port"] == "in_1"


def test_negated_agent_edge_is_rejected_on_save(client):
    """R1 server guard：直连 POST /trees 的取反 Agent 边必须 422（Issue 数组），
    而不是带着 agent_edge_condition_negated 之外的静默语义落盘。"""
    root = graph_with_model()
    root["nodes"].append({
        "id": "q-agent", "type": "question", "question_type": "agent",
    })
    root["edges"].append({
        "id": "e-start-agent", "source": "start", "source_port": "out",
        "target": "q-agent", "target_port": "in_1", "condition": None,
    })
    root["edges"].append({
        "id": "e-agent-yes", "source": "q-agent", "source_port": "yes",
        "target": "safe", "target_port": "in_2", "condition": {"op": "is", "value": False},
    })
    response = create_tree(client, tree_doc(root=root))
    assert response.status_code == 422, response.text
    detail = response.json()["detail"]
    assert isinstance(detail, list)
    issue = next(item for item in detail
                 if item["code"] == "agent_edge_condition_negated")
    assert set(issue) == ISSUE_KEYS
    assert issue["edge_id"] == "e-agent-yes"
    assert issue["params"]["source"] == "q-agent"
    assert issue["params"]["source_port"] == "yes"
    assert client.get("/admin/trees").json()["trees"] == []


def test_huge_chain_payload_is_422_on_create_and_update(client):
    """终审 Critical 回归：POST/PUT 1200 节点链必须是 422 + Issue 数组，绝不 500。"""
    response = create_tree(client, tree_doc("huge", root=huge_chain_graph()))
    assert response.status_code == 422, response.text
    detail = response.json()["detail"]
    assert isinstance(detail, list) and detail
    assert all(set(issue) == ISSUE_KEYS for issue in detail)
    assert any(issue["code"] == "limit_exceeded" for issue in detail)
    assert client.get("/admin/trees").json()["trees"] == []

    assert create_tree(client, tree_doc(root=graph_with_model())).status_code == 201
    response = save_tree(client, {"root": huge_chain_graph()})
    assert response.status_code == 422, response.text
    assert any(issue["code"] == "limit_exceeded" for issue in response.json()["detail"])
    assert client.get("/admin/trees/main").json()["tree"]["root"]["nodes"][0]["id"] == "start"


def test_invalid_timezone_rejected_on_create_and_update(client):
    raw = tree_doc(root=graph_with_model())
    raw["timezone"] = "Mars/Olympus"
    response = create_tree(client, raw)
    assert response.status_code == 422, response.text
    issue = next(item for item in response.json()["detail"] if item["code"] == "invalid_timezone")
    assert set(issue) == ISSUE_KEYS
    assert client.get("/admin/trees").json()["trees"] == []

    assert create_tree(client, tree_doc(root=graph_with_model())).status_code == 201
    response = save_tree(client, {"timezone": "Mars/Olympus"})
    assert response.status_code == 422
    assert any(issue["code"] == "invalid_timezone" for issue in response.json()["detail"])
    assert client.get("/admin/trees/main").json()["tree"]["timezone"] == "Asia/Shanghai"


# ── 显式 null 语义（base 428a35d 回归） ────────────────────────────────
# DTO 迁移后 `None` 曾同时表示「字段缺失」与「显式 null」，把 base 的 null 行为
# 退化成「继承」。以下用例锁定 base 对五个字段的原始语义。

def test_update_explicit_id_null_is_tree_id_mismatch(client):
    assert create_tree(client, tree_doc(root=graph_with_model())).status_code == 201
    response = save_tree(client, {"id": None})
    assert response.status_code == 422, response.text
    assert response.json()["detail"] == "tree id mismatch"
    assert client.get("/admin/trees/main").json()["tree"]["id"] == "main"


def test_update_explicit_name_null_clears_name(client):
    assert create_tree(client, tree_doc(root=graph_with_model())).status_code == 201
    assert client.get("/admin/trees/main").json()["tree"]["name"] == "测试图"

    response = save_tree(client, {"name": None})

    assert response.status_code == 200, response.text
    assert response.json()["tree"]["name"] == ""
    assert client.get("/admin/trees/main").json()["tree"]["name"] == ""


def test_update_explicit_root_null_is_parse_error(client):
    assert create_tree(client, tree_doc(root=graph_with_model())).status_code == 201
    before = client.get("/admin/trees/main").json()["tree"]

    response = save_tree(client, {"root": None})

    assert response.status_code == 422, response.text
    detail = response.json()["detail"]
    assert isinstance(detail, list) and len(detail) == 1
    issue = detail[0]
    assert set(issue) == ISSUE_KEYS
    assert issue["code"] == "graph_parse_error"
    assert issue["zh"] == (
        "图解析失败：root 不符合 sr-routing-graph v7 结构（graph must be an object）")
    assert client.get("/admin/trees/main").json()["tree"] == before


def test_update_explicit_timezone_null_is_parse_error(client):
    assert create_tree(client, tree_doc(root=graph_with_model())).status_code == 201
    before = client.get("/admin/trees/main").json()["tree"]

    response = save_tree(client, {"timezone": None})

    assert response.status_code == 422, response.text
    detail = response.json()["detail"]
    assert isinstance(detail, list) and len(detail) == 1
    issue = detail[0]
    assert set(issue) == ISSUE_KEYS
    assert issue["code"] == "graph_parse_error"
    assert issue["zh"] == (
        "图解析失败：root 不符合 sr-routing-graph v7 结构（timezone must be a nonempty string）")
    assert client.get("/admin/trees/main").json()["tree"] == before


def test_update_explicit_sticky_null_resets_to_default(client):
    raw = tree_doc(
        root=graph_with_model(), sticky={"enabled": True, "ttl_seconds": 900})
    assert create_tree(client, raw).status_code == 201

    response = save_tree(client, {"sticky": None})

    assert response.status_code == 200, response.text
    assert response.json()["tree"]["sticky"] == {"enabled": False, "ttl_seconds": 1800}
    assert client.get("/admin/trees/main").json()["tree"]["sticky"] == {
        "enabled": False, "ttl_seconds": 1800}


@pytest.mark.parametrize(("field", "message"), [
    ("backends", "backends must be an object"),
    ("jev_window", "jev_window must be an object"),
    ("time_periods", "time_periods must be a list"),
])
def test_update_explicit_null_flat_runtime_field_is_parse_error(client, field, message):
    """四个扁平运行字段的显式 null 交给解析器，按字段类型 422，且画布不变。"""
    assert create_tree(client, tree_doc(root=graph_with_model())).status_code == 201
    before = client.get("/admin/trees/main").json()["tree"]

    response = save_tree(client, {field: None})

    assert response.status_code == 422, response.text
    detail = response.json()["detail"]
    assert isinstance(detail, list) and len(detail) == 1
    issue = detail[0]
    assert set(issue) == ISSUE_KEYS
    assert issue["code"] == "graph_parse_error"
    assert message in issue["zh"]
    assert client.get("/admin/trees/main").json()["tree"] == before


def test_update_explicit_jev_null_is_rejected_for_question_graph(client):
    assert create_tree(client, tree_doc(root=graph_with_model())).status_code == 201
    before = client.get("/admin/trees/main").json()["tree"]

    response = save_tree(client, {"jev": None})

    assert response.status_code == 422, response.text
    assert any(issue["code"] == "decision_service_unavailable"
               for issue in response.json()["detail"])
    assert client.get("/admin/trees/main").json()["tree"] == before


def test_create_question_graph_without_jev_is_rejected(client):
    raw = tree_doc(root=graph_with_model())
    raw["jev"] = None

    response = create_tree(client, raw)

    assert response.status_code == 422, response.text
    assert any(issue["code"] == "decision_service_unavailable"
               for issue in response.json()["detail"])
    assert client.get("/admin/trees").json()["trees"] == []


def test_update_absent_fields_inherit_existing_values(client):
    """缺失字段仍走 patch 继承（控制台按部分字段保存时依赖此语义）。"""
    raw = tree_doc(
        root=graph_with_model(), sticky={"enabled": True, "ttl_seconds": 900})
    raw["timezone"] = "UTC"
    assert create_tree(client, raw).status_code == 201
    before = client.get("/admin/trees/main").json()["tree"]

    response = save_tree(client, {})

    assert response.status_code == 200, response.text
    after = client.get("/admin/trees/main").json()["tree"]
    for field in ("name", "timezone", "sticky", "root"):
        assert after[field] == before[field]


def test_enable_keeps_existing_graphs_enabled_and_default(client, app):
    """多图独立启停：启用 b 不再停用 a，a 仍是默认图。"""
    for tree_id in ("a", "b"):
        assert create_tree(client, tree_doc(tree_id, root=graph_with_model())).status_code == 201

    assert client.post("/admin/trees/a/enable").status_code == 200
    assert kernel_state(app).publisher.current.default_snapshot.tree_id == "a"
    response = client.post("/admin/trees/b/enable")
    assert response.status_code == 200, response.text
    assert kernel_state(app).publisher.current.default_snapshot.tree_id == "a"
    assert sorted(kernel_state(app).publisher.current.snapshots) == ["a", "b"]
    assert [tree["id"] for tree in response.json()["trees"] if tree["enabled"]] == ["a", "b"]
    assert client.get("/admin/trees/a").json()["tree"]["enabled"] is True
    assert client.get("/admin/trees/a").json()["tree"]["default"] is True

    assert client.post("/admin/trees/b/disable").status_code == 200
    assert sorted(kernel_state(app).publisher.current.snapshots) == ["a"]
    assert kernel_state(app).publisher.current.default_tree_id == "a"


def test_enable_publishes_candidate_snapshot_exactly_once(app, client, monkeypatch):
    """Task 2 契约（Task 1 review carry-forward）：启用图必须且只能发布**一次**
    候选快照 —— 走真实 SnapshotPublisher，禁止提交后再 refresh 的第二次发布。"""
    assert create_tree(client, tree_doc(root=graph_with_model())).status_code == 201
    publisher = kernel_state(app).publisher
    before_revision = kernel_state(app).publisher.current.snapshot_revision
    published = []
    real_publish = publisher.publish

    def counting_publish(prepared):
        published.append(prepared)
        return real_publish(prepared)

    monkeypatch.setattr(publisher, "publish", counting_publish)

    response = client.post("/admin/trees/main/enable")

    assert response.status_code == 200, response.text
    assert len(published) == 1
    assert kernel_state(app).publisher.current.default_snapshot.tree_id == "main"
    assert kernel_state(app).publisher.current.snapshot_revision != before_revision
    assert response.json()["snapshot_revision"] == kernel_state(app).publisher.current.snapshot_revision
    status = publisher.status()
    assert status["default_tree_id"] == "main"
    assert status["enabled_tree_ids"] == ["main"]
    assert status["stale"] is False
    assert status["snapshot_revision"] == kernel_state(app).publisher.current.snapshot_revision
    # 候选路由集指纹与发布器一致（组合指纹 = 图路由集 + JEV 目录 revision）。
    assert status["route_fingerprint"] == publisher.route_fingerprint()


def test_enable_disable_unknown_tree_is_404(client):
    assert client.post("/admin/trees/missing/enable").status_code == 404
    assert client.post("/admin/trees/missing/disable").status_code == 404


def test_enable_prepares_candidate_before_writing(client, app, monkeypatch):
    """候选快照构造失败（不可构建）时绝不落盘，文档生命周期保持关闭。"""
    assert create_tree(client, tree_doc(root=graph_with_model())).status_code == 201
    repo = kernel_state(app).graph_repo
    before = (repo.graphs / "main.json").read_bytes()

    def failing_prepare(_trees, _fingerprint):
        raise GraphStorageError("candidate snapshot is unbuildable")

    monkeypatch.setattr(kernel_state(app).publisher, "prepare", failing_prepare)
    response = client.post("/admin/trees/main/enable")

    assert response.status_code == 503, response.text
    assert response.json()["detail"]["code"] == "graph_storage_error"
    assert (repo.graphs / "main.json").read_bytes() == before
    assert kernel_state(app).publisher.status()["enabled_tree_ids"] == []
    assert kernel_state(app).publisher.status()["last_load_error"] == ""


def test_update_enabled_prepares_candidate_before_writing(client, app, monkeypatch):
    """启用图更新的候选快照构造失败时，文件与已发布快照都不变。"""
    assert create_tree(client, tree_doc(root=graph_with_model())).status_code == 201
    assert client.post("/admin/trees/main/enable").status_code == 200
    repo = kernel_state(app).graph_repo
    saved = client.get("/admin/trees/main").json()["tree"]
    before = (repo.graphs / "main.json").read_bytes()
    revision = kernel_state(app).publisher.current.snapshot_revision

    def failing_prepare(_trees, _fingerprint):
        raise GraphStorageError("candidate snapshot is unbuildable")

    monkeypatch.setattr(kernel_state(app).publisher, "prepare", failing_prepare)
    response = client.put("/admin/trees/main", json={
        "sticky": {"enabled": True, "ttl_seconds": 60},
        "base_document_sha256": saved["document_sha256"],
    })

    assert response.status_code == 503, response.text
    assert (repo.graphs / "main.json").read_bytes() == before
    assert kernel_state(app).publisher.current.snapshot_revision == revision
    assert kernel_state(app).publisher.status()["last_load_error"] == ""


# --------------------------------------------------------------------------- #
# 提交协议故障矩阵：暂存 / 提交 / 装配 / 指纹 / 发布
#
# 每条故障都断言同一组事实：目标字节是否落盘、旧字节是否保留、已发布路由集
# 是否变化、``last_load_error``、HTTP 返回码。Graph 的启用集合写入不传
# ``keep_rejection``（默认）：任何发布失败都回滚并抛出原异常。
# --------------------------------------------------------------------------- #
def _stored_bytes(app, *tree_ids):
    repo = kernel_state(app).graph_repo
    return {tree_id: (repo.graphs / f"{tree_id}.json").read_bytes()
            for tree_id in tree_ids}


def test_stage_failure_keeps_bytes_and_published_route_set(client, app, monkeypatch):
    """暂存失败：目标字节不落盘、旧字节不变、发布集不动、无加载错误。"""
    assert create_tree(client, tree_doc(root=graph_with_model())).status_code == 201
    repo = kernel_state(app).graph_repo
    publisher = kernel_state(app).publisher
    before = _stored_bytes(app, "main")
    published = publisher.current

    def failing_stage(_writes):
        raise GraphStorageError("stage failed")

    monkeypatch.setattr(repo, "stage_updates", failing_stage)
    response = client.post("/admin/trees/main/enable")

    assert response.status_code == 503, response.text
    assert response.json()["detail"]["code"] == "graph_storage_error"
    assert _stored_bytes(app, "main") == before
    assert repo.get("main").enabled is False       # 目标字节从未出现
    assert publisher.current is published
    assert publisher.status()["enabled_tree_ids"] == []
    assert publisher.status()["last_load_error"] == ""


def test_commit_failure_restores_the_bytes_replaced_before_it(client, app, monkeypatch):
    """commit 中途失败：已替换的字节回滚成旧值，发布集与加载错误都不动。"""
    for tree_id in ("main", "finance"):
        create_portable_tree(client, tree_id)
    assert client.post("/admin/trees/main/enable").status_code == 200
    assert client.post("/admin/trees/finance/enable").status_code == 200
    repo = kernel_state(app).graph_repo
    publisher = kernel_state(app).publisher
    before = _stored_bytes(app, "main", "finance")
    published = publisher.current
    real_stage = repo.stage_updates
    replaced = []

    class FailingCommit:
        """替换第一份文件后就失败的批次：验证调用方回滚已提交字节。"""

        def __init__(self, batch):
            self.batch = batch

        def commit(self):
            entry = self.batch.entries[0]
            replace_staged(entry.staged_path, entry.path)
            self.batch.committed_paths.add(entry.path)
            replaced.append(entry.path)
            raise GraphStorageError("commit failed")

        def rollback(self):
            self.batch.rollback()

        def discard(self):
            self.batch.discard()

        def __getattr__(self, name):
            return getattr(self.batch, name)

    monkeypatch.setattr(repo, "stage_updates",
                        lambda writes: FailingCommit(real_stage(writes)))
    response = client.post("/admin/trees/finance/default")

    assert response.status_code == 503, response.text
    assert response.json()["detail"]["code"] == "graph_storage_error"
    assert replaced                                  # 故障前确实写过目标字节
    assert _stored_bytes(app, "main", "finance") == before
    assert repo.get("finance").default is False
    assert publisher.current is published
    assert publisher.status()["last_load_error"] == ""


def test_fingerprint_change_during_publish_rolls_back(client, app, monkeypatch):
    """装配后组合指纹变化：整批回滚（``GraphChangedDuringLoad`` → 503）。"""
    create_portable_tree(client, "main")
    assert client.post("/admin/trees/main/enable").status_code == 200
    repo = kernel_state(app).graph_repo
    publisher = kernel_state(app).publisher
    saved = client.get("/admin/trees/main").json()["tree"]
    before = _stored_bytes(app, "main")
    published = publisher.current
    real_fingerprint = publisher.route_fingerprint
    calls = []

    def drifting_fingerprint():
        calls.append(1)
        value = real_fingerprint()
        return "0" * 64 if len(calls) == 2 else value

    monkeypatch.setattr(publisher, "route_fingerprint", drifting_fingerprint)
    response = client.put("/admin/trees/main", json={
        "sticky": {"enabled": True, "ttl_seconds": 60},
        "base_document_sha256": saved["document_sha256"],
    })

    assert response.status_code == 503, response.text
    assert "changed during publish" in response.json()["detail"]["message"]
    assert len(calls) == 2          # prepare 之后必须复核一次组合指纹
    assert _stored_bytes(app, "main") == before
    assert repo.get("main").sticky.ttl_seconds == saved["sticky"]["ttl_seconds"]
    assert publisher.current is published
    assert publisher.status()["last_load_error"] == ""


def test_publish_success_writes_bytes_and_publishes_the_route_set(client, app):
    """发布成功：目标字节落盘、旧字节被替换、路由集替换、无加载错误。"""
    create_portable_tree(client, "main")
    repo = kernel_state(app).graph_repo
    publisher = kernel_state(app).publisher
    before = _stored_bytes(app, "main")
    revision = publisher.current.snapshot_revision

    response = client.post("/admin/trees/main/enable")

    assert response.status_code == 200, response.text
    assert _stored_bytes(app, "main") != before
    stored = repo.get("main")
    assert stored.enabled is True and stored.default is True
    published = publisher.current
    assert sorted(published.snapshots) == ["main"]
    assert published.default_tree_id == "main"
    assert published.snapshot_revision != revision
    assert response.json()["snapshot_revision"] == published.snapshot_revision
    assert publisher.status()["enabled_tree_ids"] == ["main"]
    assert publisher.status()["last_load_error"] == ""


def test_tree_dtos_reject_unknown_fields(client):
    """Task 2 Step 3：graph 写用例的 DTO 同样 ``extra="forbid"``。

    旧实现用 ``dict`` body 并在路由里挑字段，未知字段被静默忽略（dry-run 甚至
    照常返回 200）；现在必须在进入 GraphService 之前 422。"""
    assert create_tree(client, tree_doc(root=graph_with_model())).status_code == 201
    cases = [
        ("post", "/admin/trees", {"id": "extra-tree", "name": "X", "root": graph_with_model()}),
        ("put", "/admin/trees/main", {"name": "X"}),
        ("post", "/admin/trees/main/copy", {"id": "copy-x", "name": "X"}),
        ("post", "/admin/try", {"root": graph_with_model(), "text": "hi"}),
    ]
    for method, path, payload in cases:
        response = getattr(client, method)(path, json={**payload, "bogus": 1})
        assert response.status_code == 422, (path, response.text)
        assert any(item["type"] == "extra_forbidden"
                   for item in response.json()["detail"]), path
    assert client.get("/admin/trees/extra-tree").status_code == 404


# --------------------------------------------------------------------------- #
# 密钥通道：树写 API 与旧库物化都不得让 profile 元数据里的密钥进入 JSON
# --------------------------------------------------------------------------- #
SECRET_KEY_SPELLINGS = ["api_key", "API-KEY", "authorization", "key_present", "key_source"]


def _graph_bytes(app):
    graph_dir = Path(kernel_state(app).settings.graph_dir, "graphs")
    return {path.name: path.read_bytes() for path in graph_dir.glob("*.json")}


@pytest.mark.parametrize("key", SECRET_KEY_SPELLINGS)
def test_tree_writes_reject_nested_profile_secrets(client, app, key):
    """POST/PUT 带嵌套密钥 → 422 graph_parse_error，原图响应与文件字节不变。"""
    create_portable_tree(client, "main")
    before_tree = client.get("/admin/trees/main").json()["tree"]
    before_files = _graph_bytes(app)

    payload = tree_doc("nested", root=graph_with_model("fast"))
    payload.update(runtime_dict())
    payload.pop("enabled")
    payload.pop("default")
    payload["backends"]["models"][0]["profile"]["metadata"] = [
        {"tier": "x", key: "review-secret"}]
    created = client.post("/admin/trees", json=payload)
    assert created.status_code == 422, created.text
    assert created.json()["detail"][0]["code"] == "graph_parse_error"
    assert "review-secret" not in created.text

    runtime = runtime_dict()
    runtime["backends"]["models"][0]["profile"]["metadata"] = [{key: "review-secret"}]
    updated = save_tree(client, runtime)
    assert updated.status_code == 422, updated.text
    assert updated.json()["detail"][0]["code"] == "graph_parse_error"
    assert "review-secret" not in updated.text

    assert client.get("/admin/trees/main").json()["tree"] == before_tree
    assert _graph_bytes(app) == before_files
    assert not (Path(kernel_state(app).settings.graph_dir) / "graphs" / "nested.json").exists()


def test_update_jev_service_change_requires_matching_window(client):
    assert create_tree(client, tree_doc(root=graph_with_model())).status_code == 201
    before = client.get("/admin/trees/main").json()["tree"]
    new_jev = copy.deepcopy(before["jev"])
    new_jev["id"] = "other-service"

    response = save_tree(client, {"jev": new_jev})

    assert response.status_code == 422, response.text
    issue = response.json()["detail"][0]
    assert issue["code"] == "graph_parse_error"
    assert "jev_window is required when changing JEV service id" in issue["zh"]
    assert client.get("/admin/trees/main").json()["tree"] == before


def test_update_jev_service_change_accepts_service_and_matching_window(client):
    assert create_tree(client, tree_doc(root=graph_with_model())).status_code == 201
    before = client.get("/admin/trees/main").json()["tree"]
    new_jev = copy.deepcopy(before["jev"])
    new_jev["id"] = "other-service"
    new_window = {"input_tokens": 2048, "context_tokens": 8192}

    response = save_tree(client, {"jev": new_jev, "jev_window": new_window})

    assert response.status_code == 200, response.text
    assert response.json()["tree"]["jev"]["id"] == "other-service"
    assert response.json()["tree"]["jev_window"] == new_window


def test_update_same_jev_without_window_keeps_stored_window(client):
    assert create_tree(client, tree_doc(root=graph_with_model())).status_code == 201
    before = client.get("/admin/trees/main").json()["tree"]
    changed = copy.deepcopy(before["jev"])
    changed["state_template"] = "只修改同一服务的模板：{request}"

    response = save_tree(client, {"jev": changed})

    assert response.status_code == 200, response.text
    assert response.json()["tree"]["jev"]["state_template"] == "只修改同一服务的模板：{request}"
    assert response.json()["tree"]["jev_window"] == before["jev_window"]


def test_clear_jev_without_questions_does_not_require_window(client):
    assert create_tree(client, tree_doc(root=_direct_graph("fast"))).status_code == 201

    response = save_tree(client, {"jev": None})

    assert response.status_code == 200, response.text
    assert response.json()["tree"]["jev"] is None


# --------------------------------------------------------------------------- #
# 运行字段按补丁合并：缺失继承已存画布，显式值覆盖
# --------------------------------------------------------------------------- #
def _direct_graph(model_id):
    return {
        "id": "root", "type": "graph",
        "nodes": [
            {"id": "start", "type": "start"},
            {"id": "direct", "type": "target", "priority": 1,
             "models": [{"model": model_id, "reasoning": None}]},
        ],
        "edges": [{"id": "e-start-direct", "source": "start", "source_port": "out",
                   "target": "direct", "target_port": "in_1", "condition": None}],
        "error_fallback": "direct",
    }


def _portable_payload(tree_id, model_id):
    raw = tree_doc(tree_id, root=_direct_graph(model_id))
    raw.update(runtime_for_models([model_id]))
    raw.pop("enabled")
    raw.pop("default")
    return raw


def _active_and_inactive(client):
    """活动图 a（active-model）+ 非活动图 b（old-model），两者内嵌配置不同。"""
    assert create_tree(client, _portable_payload("a", "active-model")).status_code == 201
    assert client.post("/admin/trees/a/enable").status_code == 200
    assert create_tree(client, _portable_payload("b", "old-model")).status_code == 201
    active = client.get("/admin/trees/a").json()["tree"]
    inactive = client.get("/admin/trees/b").json()["tree"]
    return active, inactive


def _model_ids(tree):
    return [model["id"] for model in tree["backends"]["models"]]


def test_update_without_runtime_inherits_every_stored_runtime_field(client):
    _active, inactive = _active_and_inactive(client)

    response = save_tree(client, {"root": inactive["root"]}, tree_id="b")

    assert response.status_code == 200, response.text
    assert _model_ids(response.json()["tree"]) == ["old-model"]
    assert response.json()["tree"]["jev"] == inactive["jev"]
    assert response.json()["tree"]["jev_window"] == inactive["jev_window"]

    # 只给部分运行字段：给出的覆盖，其余继承已存画布。
    partial = save_tree(client, {"jev_window": {"input_tokens": 2048, "context_tokens": 4096}},
                        tree_id="b")
    assert partial.status_code == 200, partial.text
    assert partial.json()["tree"]["jev_window"] == {
        "input_tokens": 2048, "context_tokens": 4096}
    assert partial.json()["tree"]["jev"] == inactive["jev"]


def test_update_with_full_flat_runtime_fields_replaces_snapshot(client):
    _active, _inactive = _active_and_inactive(client)
    runtime = runtime_for_models(["replaced-model"])

    response = save_tree(client, {"root": _direct_graph("replaced-model"), **runtime},
                         tree_id="b")

    assert response.status_code == 200, response.text
    assert _model_ids(response.json()["tree"]) == ["replaced-model"]


# ── v6：root_token_id 可写、生命周期不可写 ───────────────────────────


def test_put_accepts_root_token_id_but_lifecycle_is_not_writable(client):
    create_tree(client, tree_doc(root=graph_with_model(), root_token_id=0))
    created = client.get("/admin/trees/main").json()["tree"]
    assert created["root_token_id"] == 0
    assert created["enabled"] is False and created["default"] is False

    updated = client.put("/admin/trees/main", json={
        "root_token_id": 2,
        "base_document_sha256": created["document_sha256"],
    })
    assert updated.status_code == 200, updated.text
    assert updated.json()["tree"]["root_token_id"] == 2
    assert updated.json()["tree"]["enabled"] is False
    assert updated.json()["tree"]["default"] is False

    # 生命周期是服务端状态：普通 PUT 不能写 enabled/default。
    current = client.get("/admin/trees/main").json()["tree"]
    for lifecycle in ({"enabled": True}, {"default": True}):
        assert client.put("/admin/trees/main", json={
            **lifecycle, "base_document_sha256": current["document_sha256"],
        }).status_code == 422


def test_create_accepts_root_token_id_and_forces_lifecycle_off(client):
    raw = tree_doc(root=graph_with_model(), root_token_id=2)
    raw.pop("enabled")
    raw.pop("default")
    created = client.post("/admin/trees", json=raw)
    assert created.status_code == 201, created.text
    assert created.json()["tree"]["root_token_id"] == 2
    assert created.json()["tree"]["enabled"] is False
    assert created.json()["tree"]["default"] is False

    # root_token_id 只接受 JSON 整数：字符串在唯一解析入口被拒绝。
    invalid = tree_doc("dupe", root=graph_with_model())
    invalid.pop("enabled")
    invalid.pop("default")
    invalid["root_token_id"] = "2"
    response = client.post("/admin/trees", json=invalid)
    assert response.status_code == 422, response.text
    assert any(issue["code"] == "graph_parse_error" for issue in response.json()["detail"])


def test_enable_disable_persists_lifecycle_in_document(client, app):
    assert create_tree(client, tree_doc(root=graph_with_model())).status_code == 201
    assert client.post("/admin/trees/main/enable").status_code == 200
    enabled = client.get("/admin/trees/main").json()["tree"]
    assert enabled["enabled"] is True and enabled["default"] is True
    document = json.loads(
        (Path(kernel_state(app).settings.graph_dir) / "graphs" / "main.json").read_text(encoding="utf-8"))
    assert document["enabled"] is True and document["default"] is True

    assert client.post("/admin/trees/main/disable").status_code == 200
    disabled = client.get("/admin/trees/main").json()["tree"]
    assert disabled["enabled"] is False and disabled["default"] is False
    document = json.loads(
        (Path(kernel_state(app).settings.graph_dir) / "graphs" / "main.json").read_text(encoding="utf-8"))
    assert document["enabled"] is False and document["default"] is False


# --------------------------------------------------------------------------- #
# Fix wave 1：发布指纹与损坏路由集的错误映射
# --------------------------------------------------------------------------- #
def test_lifecycle_writes_stamp_published_route_set_fingerprint(client, app):
    """Finding 1 回归：发布的路由集 ``fingerprint`` 必须等于发布时使用的指纹。

    GraphService 在写盘前用占位指纹装配候选路由集，``_publish_candidate()``
    只给外层 ``PreparedRouteSet`` 换标签；发布点必须把同一个指纹同步盖到
    ``RoutingSnapshotSet`` 上，否则 ``kernel_state(app).publisher.current.fingerprint`` 会
    一直停在占位空串，而 ``status()["route_fingerprint"]`` 却是正确值。
    """
    assert create_tree(client, tree_doc(root=graph_with_model())).status_code == 201
    publisher = kernel_state(app).publisher

    response = client.post("/admin/trees/main/enable")
    assert response.status_code == 200, response.text
    published = kernel_state(app).publisher.current
    assert published.fingerprint
    assert published.fingerprint == publisher.route_fingerprint()
    assert publisher.status()["route_fingerprint"] == publisher.route_fingerprint()

    response = client.post("/admin/trees/main/disable")
    assert response.status_code == 200, response.text
    published = kernel_state(app).publisher.current
    assert published.snapshots == {}
    assert published.fingerprint == publisher.route_fingerprint()
    assert publisher.status()["route_fingerprint"] == publisher.route_fingerprint()


def _install_enabled_tree_without_default(app, tree_id):
    """手装 standalone JSON：启用图但没有默认图（本项目支持直接编辑文件）。

    仓储只按给定 v4 文档原样落盘，生命周期不变量只由装配边界校验。
    """
    repo = kernel_state(app).graph_repo
    current = repo.get(tree_id)
    assert current is not None
    repo.update(replace(current, enabled=True, default=False),
                base_document_sha256=current.document_sha256)


def test_update_on_invalid_route_set_is_422_issue_not_500(client, app):
    """手装 standalone JSON 造成「有启用图但没有默认图」时，启用图保存必须在
    写盘前拒绝候选路由集：Task 5 起映射为 422 Issue（不再走 503 存储错误）。"""
    assert create_tree(client, tree_doc(root=graph_with_model())).status_code == 201
    assert client.post("/admin/trees/main/enable").status_code == 200
    _install_enabled_tree_without_default(app, "main")
    current = client.get("/admin/trees/main").json()["tree"]
    before = _canvas_state(app, ("main",))

    response = client.put("/admin/trees/main", json={
        "name": "改名", "base_document_sha256": current["document_sha256"]})

    assert response.status_code == 422, response.text
    issue = response.json()["detail"][0]
    assert issue["code"] == "no_default_tree"
    assert issue["zh"] and issue["en"]
    assert _canvas_state(app, ("main",)) == before


def test_disable_default_while_other_enabled_is_structured_409(client, app):
    """默认图之外仍有启用图时禁止直接停用默认图（Task 5 规则）。

    与「剩余集合不变量损坏」不同，这里在构造候选之前就以
    ``default_graph_required`` 拒绝，文件与已发布快照都不变。
    """
    for tree_id in ("a", "b"):
        assert create_tree(
            client, tree_doc(tree_id, root=graph_with_model())).status_code == 201
    assert client.post("/admin/trees/a/enable").status_code == 200
    assert client.post("/admin/trees/b/enable").status_code == 200
    before = _canvas_state(app, ("a", "b"))
    revision = kernel_state(app).publisher.current.snapshot_revision

    response = client.post("/admin/trees/a/disable")

    assert response.status_code == 409, response.text
    assert response.json() == {
        "detail": {"code": "default_graph_required", "tree_id": "a"}}
    assert _canvas_state(app, ("a", "b")) == before
    assert kernel_state(app).publisher.current.snapshot_revision == revision


def test_disable_non_default_with_invalid_remaining_route_set_is_422(client, app):
    """非默认图停用后若剩余集合缺默认图（手装损坏），拒绝为 422 Issue。"""
    for tree_id in ("a", "b"):
        assert create_tree(
            client, tree_doc(tree_id, root=graph_with_model())).status_code == 201
    # 手装：a、b 都启用且都非默认（集合不变量已损坏）。
    _install_enabled_tree_without_default(app, "a")
    _install_enabled_tree_without_default(app, "b")
    before = _canvas_state(app, ("a", "b"))

    response = client.post("/admin/trees/a/disable")

    assert response.status_code == 422, response.text
    issue = response.json()["detail"][0]
    assert issue["code"] == "no_default_tree"
    assert _canvas_state(app, ("a", "b")) == before


# --------------------------------------------------------------------------- #
# Task 5：主 KEY 绑定与多图生命周期（独立启停 / 默认图事务）
# --------------------------------------------------------------------------- #
def test_enable_requires_root_token(client):
    """每张启用图都必须绑定一个主 KEY：停用草稿允许 0，启用前被拒绝。"""
    assert create_tree(client, tree_doc(
        root=graph_with_model(), root_token_id=0)).status_code == 201
    response = client.post("/admin/trees/main/enable")
    assert response.status_code == 422, response.text
    issue = response.json()["detail"][0]
    assert issue["code"] == "root_token_id_required"
    assert issue["params"]["tree_ids"] == ["main"]
    assert issue["zh"] and issue["en"]
    assert client.get("/admin/trees/main").json()["tree"]["enabled"] is False


def test_set_root_token_route_and_conflict(client, app):
    """PUT /root-token 绑定后启用成功；启用图换绑成已占用的 root 被拒绝。"""
    for tree_id in ("main", "finance"):
        assert create_tree(client, tree_doc(
            tree_id, root=graph_with_model("fast"),
            root_token_id=0)).status_code == 201
    main = client.get("/admin/trees/main").json()["tree"]
    bound = client.put("/admin/trees/main/root-token", json={
        "root_token_id": 2, "base_document_sha256": main["document_sha256"]})
    assert bound.status_code == 200, bound.text
    assert bound.json()["tree"]["root_token_id"] == 2
    assert bound.json()["warnings"] == []
    assert client.post("/admin/trees/main/enable").status_code == 200

    finance = client.get("/admin/trees/finance").json()["tree"]
    assert client.put("/admin/trees/finance/root-token", json={
        "root_token_id": token_for("finance"),
        "base_document_sha256": finance["document_sha256"]}).status_code == 200
    assert client.post("/admin/trees/finance/enable").status_code == 200
    before = _canvas_state(app, ("main", "finance"))

    finance = client.get("/admin/trees/finance").json()["tree"]
    response = client.put("/admin/trees/finance/root-token", json={
        "root_token_id": 2, "base_document_sha256": finance["document_sha256"]})

    assert response.status_code == 422, response.text
    issue = response.json()["detail"][0]
    assert issue["code"] == "root_token_conflict"
    assert issue["params"]["root_token_id"] == 2
    assert sorted(issue["params"]["tree_ids"]) == ["finance", "main"]
    assert _canvas_state(app, ("main", "finance")) == before


def test_root_token_multi_enable_default_and_disable_rules(client):
    """多图同时启用、主 KEY 换绑、默认切换与默认图停用限制的完整场景。"""
    create_portable_tree(client, "main")
    create_portable_tree(client, "finance")
    assert client.post("/admin/trees/main/enable").status_code == 200
    assert client.post("/admin/trees/finance/enable").status_code == 200

    trees = {item["id"]: item for item in client.get("/admin/trees").json()["trees"]}
    assert trees["main"]["default"] is True
    assert trees["finance"]["enabled"] is True and trees["finance"]["default"] is False

    response = client.put("/admin/trees/finance/root-token", json={
        "root_token_id": 2,
        "base_document_sha256": trees["finance"]["document_sha256"],
    })
    assert response.status_code == 200, response.text
    assert response.json()["tree"]["root_token_id"] == 2

    response = client.put("/admin/trees/main/root-token", json={
        "root_token_id": 2,
        "base_document_sha256": trees["main"]["document_sha256"],
    })
    assert response.status_code == 422, response.text
    assert response.json()["detail"][0]["code"] == "root_token_conflict"

    assert client.post("/admin/trees/main/disable").status_code == 409
    assert client.post("/admin/trees/finance/default").status_code == 200
    trees = {item["id"]: item for item in client.get("/admin/trees").json()["trees"]}
    assert trees["main"]["enabled"] is True and trees["main"]["default"] is False
    assert trees["finance"]["enabled"] is True and trees["finance"]["default"] is True

    assert client.post("/admin/trees/main/disable").status_code == 200
    assert client.post("/admin/trees/finance/disable").status_code == 200
    assert client.get("/admin/trees").json()["graph_status"]["enabled_tree_ids"] == []


def test_root_token_hash_conflict_keeps_file(client, app):
    """过期 base_document_sha256 → 409 graph_conflict，文件字节保持原样。"""
    create_portable_tree(client, "main")
    assert client.post("/admin/trees/main/enable").status_code == 200
    before = _canvas_state(app, ("main",))

    response = client.put("/admin/trees/main/root-token", json={
        "root_token_id": 2, "base_document_sha256": "0" * 64})

    assert response.status_code == 409, response.text
    detail = response.json()["detail"]
    assert detail["code"] == "graph_conflict"
    assert detail["actual_document_sha256"] == before["main"][1]
    assert _canvas_state(app, ("main",)) == before


def test_root_token_update_returns_route_set_payload(client, app):
    create_portable_tree(client, "main")
    create_portable_tree(client, "finance")
    assert client.post("/admin/trees/main/enable").status_code == 200
    assert client.post("/admin/trees/finance/enable").status_code == 200
    finance = client.get("/admin/trees/finance").json()["tree"]

    response = client.put("/admin/trees/finance/root-token", json={
        "root_token_id": 2,
        "base_document_sha256": finance["document_sha256"],
    })

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["tree"]["root_token_id"] == 2
    assert body["snapshot_revision"] == kernel_state(app).publisher.current.snapshot_revision
    assert body["graph_status"] == kernel_state(app).publisher.status()
    assert body["warnings"] == []
    root_tree_ids = kernel_state(app).publisher.current.root_tree_ids
    assert root_tree_ids[2] == "finance"


def test_root_token_conflict_on_ordinary_update_keeps_files(client, app):
    """普通 PUT 同样可以改主 KEY 绑定，但跨启用图冲突必须在写盘前拒绝。"""
    create_portable_tree(client, "main")
    create_portable_tree(client, "finance")
    assert client.post("/admin/trees/main/enable").status_code == 200
    assert client.post("/admin/trees/finance/enable").status_code == 200
    finance = client.get("/admin/trees/finance").json()["tree"]
    assert client.put("/admin/trees/finance/root-token", json={
        "root_token_id": 2,
        "base_document_sha256": finance["document_sha256"],
    }).status_code == 200
    before = _canvas_state(app, ("main", "finance"))

    response = client.put("/admin/trees/main", json={
        "root_token_id": 2,
        "base_document_sha256": before["main"][1],
    })

    assert response.status_code == 422, response.text
    issue = response.json()["detail"][0]
    assert issue["code"] == "root_token_conflict"
    assert issue["params"]["root_token_id"] == 2
    assert sorted(issue["params"]["tree_ids"]) == ["finance", "main"]
    assert issue["zh"] and issue["en"]
    assert _canvas_state(app, ("main", "finance")) == before


def test_root_token_draft_may_repeat_but_enable_rejects_conflict(client, app):
    """停用草稿之间允许主 KEY 重复；启用时与已启用图冲突必须在写盘前拒绝。"""
    create_portable_tree(client, "main")
    assert client.post("/admin/trees/main/enable").status_code == 200
    main = client.get("/admin/trees/main").json()["tree"]
    assert client.put("/admin/trees/main/root-token", json={
        "root_token_id": 2,
        "base_document_sha256": main["document_sha256"],
    }).status_code == 200

    raw = tree_doc("finance", root=graph_with_model("fast"), root_token_id=2)
    raw.update(runtime_dict())
    assert create_tree(client, raw).status_code == 201
    before = _canvas_state(app, ("finance",))

    response = client.post("/admin/trees/finance/enable")

    assert response.status_code == 422, response.text
    issue = response.json()["detail"][0]
    assert issue["code"] == "root_token_conflict"
    assert issue["params"]["root_token_id"] == 2
    assert _canvas_state(app, ("finance",)) == before
    finance = client.get("/admin/trees/finance").json()["tree"]
    assert finance["enabled"] is False and finance["default"] is False


def test_root_token_payload_rejects_unknown_fields_and_invalid_values(client):
    create_portable_tree(client, "main")
    current = client.get("/admin/trees/main").json()["tree"]

    extra = client.put("/admin/trees/main/root-token", json={
        "root_token_id": 0, "base_document_sha256": current["document_sha256"],
        "bogus": 1,
    })
    assert extra.status_code == 422, extra.text
    assert any(item["type"] == "extra_forbidden" for item in extra.json()["detail"])

    invalid = client.put("/admin/trees/main/root-token", json={
        "root_token_id": "财务部", "base_document_sha256": current["document_sha256"],
    })
    assert invalid.status_code == 422, invalid.text
    assert invalid.json()["detail"][0]["code"] == "graph_parse_error"


def test_first_enable_becomes_default_and_later_enables_keep_it(client, app):
    for tree_id in ("first", "second", "third"):
        create_portable_tree(client, tree_id)
    for tree_id in ("first", "second", "third"):
        assert client.post(f"/admin/trees/{tree_id}/enable").status_code == 200

    trees = {item["id"]: item for item in client.get("/admin/trees").json()["trees"]}
    assert trees["first"]["enabled"] is True and trees["first"]["default"] is True
    assert trees["second"]["enabled"] is True and trees["second"]["default"] is False
    assert trees["third"]["enabled"] is True and trees["third"]["default"] is False
    assert kernel_state(app).publisher.current.default_tree_id == "first"
    assert sorted(kernel_state(app).publisher.current.snapshots) == ["first", "second", "third"]
    assert kernel_state(app).publisher.status()["enabled_tree_ids"] == ["first", "second", "third"]


def test_enable_already_enabled_is_noop_without_write(client, app, monkeypatch):
    create_portable_tree(client, "main")
    assert client.post("/admin/trees/main/enable").status_code == 200
    before = _canvas_state(app, ("main",))
    published = []
    real_publish = kernel_state(app).publisher.publish

    def counting_publish(prepared):
        published.append(prepared)
        return real_publish(prepared)

    monkeypatch.setattr(kernel_state(app).publisher, "publish", counting_publish)

    def fail(*_args, **_kwargs):
        raise AssertionError("already-enabled tree must not be rewritten")

    monkeypatch.setattr(kernel_state(app).graph_repo, "stage_updates", fail)
    monkeypatch.setattr(kernel_state(app).graph_repo, "update", fail)

    response = client.post("/admin/trees/main/enable")

    assert response.status_code == 200, response.text
    assert published == []
    assert _canvas_state(app, ("main",)) == before


def test_disable_already_disabled_is_noop_without_write(client, app, monkeypatch):
    create_portable_tree(client, "main")
    before = _canvas_state(app, ("main",))
    published = []
    real_publish = kernel_state(app).publisher.publish

    def counting_publish(prepared):
        published.append(prepared)
        return real_publish(prepared)

    monkeypatch.setattr(kernel_state(app).publisher, "publish", counting_publish)

    def fail(*_args, **_kwargs):
        raise AssertionError("already-disabled tree must not be rewritten")

    monkeypatch.setattr(kernel_state(app).graph_repo, "stage_updates", fail)
    monkeypatch.setattr(kernel_state(app).graph_repo, "update", fail)

    response = client.post("/admin/trees/main/disable")

    assert response.status_code == 200, response.text
    assert published == []
    assert _canvas_state(app, ("main",)) == before
    assert client.get("/admin/trees/main").json()["tree"]["enabled"] is False


def test_disable_default_while_other_enabled_is_409_and_keeps_files(client, app):
    for tree_id in ("main", "finance"):
        create_portable_tree(client, tree_id)
    assert client.post("/admin/trees/main/enable").status_code == 200
    assert client.post("/admin/trees/finance/enable").status_code == 200
    before = _canvas_state(app, ("main", "finance"))
    revision = kernel_state(app).publisher.current.snapshot_revision

    response = client.post("/admin/trees/main/disable")

    assert response.status_code == 409, response.text
    assert response.json() == {
        "detail": {"code": "default_graph_required", "tree_id": "main"}}
    assert _canvas_state(app, ("main", "finance")) == before
    assert kernel_state(app).publisher.current.snapshot_revision == revision


def test_set_default_switches_default_and_enables_target(client, app):
    for tree_id in ("main", "finance"):
        create_portable_tree(client, tree_id)
    assert client.post("/admin/trees/main/enable").status_code == 200
    assert client.post("/admin/trees/finance/enable").status_code == 200
    create_portable_tree(client, "draft")

    response = client.post("/admin/trees/draft/default")

    assert response.status_code == 200, response.text
    trees = {item["id"]: item for item in response.json()["trees"]}
    assert trees["draft"]["enabled"] is True and trees["draft"]["default"] is True
    assert trees["main"]["enabled"] is True and trees["main"]["default"] is False
    assert trees["finance"]["enabled"] is True and trees["finance"]["default"] is False
    assert kernel_state(app).publisher.current.default_tree_id == "draft"
    assert sorted(kernel_state(app).publisher.current.snapshots) == ["draft", "finance", "main"]
    assert response.json()["snapshot_revision"] == kernel_state(app).publisher.current.snapshot_revision


def test_set_default_already_default_is_noop_without_write(client, app, monkeypatch):
    create_portable_tree(client, "main")
    assert client.post("/admin/trees/main/enable").status_code == 200
    before = _canvas_state(app, ("main",))
    published = []
    real_publish = kernel_state(app).publisher.publish

    def counting_publish(prepared):
        published.append(prepared)
        return real_publish(prepared)

    monkeypatch.setattr(kernel_state(app).publisher, "publish", counting_publish)

    def fail(*_args, **_kwargs):
        raise AssertionError("already-default tree must not be rewritten")

    monkeypatch.setattr(kernel_state(app).graph_repo, "stage_updates", fail)
    monkeypatch.setattr(kernel_state(app).graph_repo, "update", fail)

    response = client.post("/admin/trees/main/default")

    assert response.status_code == 200, response.text
    assert published == []
    assert _canvas_state(app, ("main",)) == before


def test_lifecycle_unknown_tree_is_404(client):
    assert client.post("/admin/trees/missing/enable").status_code == 404
    assert client.post("/admin/trees/missing/disable").status_code == 404
    assert client.post("/admin/trees/missing/default").status_code == 404
    response = client.put("/admin/trees/missing/root-token",
                          json={"root_token_id": 0})
    assert response.status_code == 404, response.text


def test_enable_invalid_graph_is_422_and_keeps_file(client, app):
    raw = tree_doc("broken", root=graph_with_model("ghost"))
    raw.update(runtime_dict())
    kernel_state(app).graph_repo.create(tree_from_dict(raw))
    before = _canvas_state(app, ("broken",))

    response = client.post("/admin/trees/broken/enable")

    assert response.status_code == 422, response.text
    assert any(issue["code"] == "unknown_model" for issue in response.json()["detail"])
    assert _canvas_state(app, ("broken",)) == before
    assert client.get("/admin/trees/broken").json()["tree"]["enabled"] is False


def test_last_disable_publishes_empty_route_set_and_public_v1_is_503(client, app):
    create_portable_tree(client, "main")
    assert client.post("/admin/trees/main/enable").status_code == 200
    assert client.get("/readyz").status_code == 200

    assert client.post("/admin/trees/main/disable").status_code == 200

    # 外围 /readyz 只反映外围自身（SQLite 已迁移）；路由集就绪状态属于内核。
    ready = client.get("/readyz")
    assert ready.status_code == 200, ready.text
    assert ready.json()["ready"] is True
    kernel_ready = TestClient(app.test_kernel).get("/readyz")
    assert kernel_ready.status_code == 200, kernel_ready.text
    assert kernel_ready.json()["enabled_tree_ids"] == []
    assert kernel_ready.json()["default_tree_id"] is None
    assert kernel_state(app).publisher.current.snapshots == {}
    response = client.post("/v1/chat/completions", json={
        "messages": [{"role": "user", "content": "你好"}]})
    assert response.status_code == 503, response.text
    assert response.json()["error"]["message"] == "no_active_tree"


def test_update_enabled_graph_republishes_whole_enabled_set(client, app):
    """启用图普通保存要重算整个启用集合；纯草稿保存不发布。"""
    for tree_id in ("main", "finance"):
        create_portable_tree(client, tree_id)
    assert client.post("/admin/trees/main/enable").status_code == 200
    assert client.post("/admin/trees/finance/enable").status_code == 200
    revision = kernel_state(app).publisher.current.snapshot_revision

    bindings = client.put("/admin/trees/finance/root-token", json={
        "root_token_id": 2,
        "base_document_sha256":
            client.get("/admin/trees/finance").json()["tree"]["document_sha256"],
    })
    assert bindings.status_code == 200, bindings.text
    assert kernel_state(app).publisher.current.snapshot_revision != revision
    root_tree_ids = kernel_state(app).publisher.current.root_tree_ids
    assert root_tree_ids[2] == "finance"

    create_portable_tree(client, "draft")
    draft_revision = kernel_state(app).publisher.current.snapshot_revision
    draft_row = client.get("/admin/trees/draft").json()["tree"]
    assert client.put("/admin/trees/draft", json={
        "name": "纯草稿改名",
        "base_document_sha256": draft_row["document_sha256"],
    }).status_code == 200
    assert kernel_state(app).publisher.current.snapshot_revision == draft_revision
    assert kernel_state(app).publisher.current.default_tree_id == "main"


# --------------------------------------------------------------------------- #
# Task 1: description 元数据（不进入 tree_revision）
# --------------------------------------------------------------------------- #
def test_create_saves_description_and_defaults_to_empty(client):
    assert create_tree(client, tree_doc("plain", root=graph_with_model())).status_code == 201
    raw = tree_doc("described", root=graph_with_model())
    raw["description"] = "财务部门专用路由"
    assert create_tree(client, raw).status_code == 201

    trees = {item["id"]: item for item in client.get("/admin/trees").json()["trees"]}
    assert trees["plain"]["description"] == ""
    assert trees["described"]["description"] == "财务部门专用路由"


def test_create_explicit_null_description_normalizes_to_empty(client):
    raw = tree_doc(root=graph_with_model())
    raw["description"] = None
    assert create_tree(client, raw).status_code == 201
    assert client.get("/admin/trees/main").json()["tree"]["description"] == ""


def test_update_description_inherits_overrides_and_null_clears(client):
    raw = tree_doc(root=graph_with_model())
    raw["description"] = "旧描述"
    assert create_tree(client, raw).status_code == 201
    before = client.get("/admin/trees/main").json()["tree"]

    inherited = save_tree(client, {"name": "改名"})
    assert inherited.status_code == 200, inherited.text
    assert inherited.json()["tree"]["description"] == "旧描述"

    overridden = save_tree(client, {"description": "新描述"})
    assert overridden.status_code == 200, overridden.text
    assert overridden.json()["tree"]["description"] == "新描述"
    # 描述只改文档哈希，不改变路由行为 revision。
    assert overridden.json()["tree"]["tree_revision"] == before["tree_revision"]
    assert overridden.json()["tree"]["document_sha256"] != before["document_sha256"]

    cleared = save_tree(client, {"description": None})
    assert cleared.status_code == 200, cleared.text
    assert cleared.json()["tree"]["description"] == ""
    assert cleared.json()["tree"]["tree_revision"] == before["tree_revision"]


def test_description_survives_export_and_import(client):
    raw = tree_doc(root=graph_with_model())
    raw["description"] = "可导入的图"
    assert create_tree(client, raw).status_code == 201
    exported = client.get("/admin/trees/main").json()["tree"]
    assert exported["description"] == "可导入的图"
    # 前端导入：把导出的 envelope 投影成 POST 载荷（去掉服务端字段与生命周期）。
    imported = dict(exported, id="imported", name="导入副本")
    for field in ("enabled", "default", "tree_revision", "updated_at",
                  "document_sha256"):
        imported.pop(field)
    response = client.post("/admin/trees", json=imported)
    assert response.status_code == 201, response.text
    assert response.json()["tree"]["description"] == "可导入的图"


def test_draft_tree_inherits_stored_description(client, app):
    raw = tree_doc(root=graph_with_model())
    raw["description"] = "试算继承"
    assert create_tree(client, raw).status_code == 201
    stored = kernel_state(app).graph_repo.get("main")
    draft = draft_tree(TryIn(tree_id="main", text="你好"), stored)
    assert draft.description == "试算继承"
    # root-only 草稿没有已存图：描述取默认空串。
    root_only = draft_tree(
        TryIn(root=graph_dict(), text="你好", **runtime_for_models(["fast"])), None)
    assert root_only.description == ""


# --------------------------------------------------------------------------- #
# Task 1: DELETE /admin/trees/{tree_id}
# --------------------------------------------------------------------------- #
def _delete_tree(client, tree_id, base_document_sha256):
    return client.request(
        "DELETE", f"/admin/trees/{tree_id}",
        json={"base_document_sha256": base_document_sha256})


def test_delete_disabled_non_default_tree(client, app):
    create_portable_tree(client, "main")
    tree = client.get("/admin/trees/main").json()["tree"]
    response = _delete_tree(client, "main", tree["document_sha256"])
    assert response.status_code == 200, response.text
    assert response.json() == {"deleted": "main"}
    assert kernel_state(app).graph_repo.get("main") is None
    assert client.get("/admin/trees/main").status_code == 404
    assert client.get("/admin/trees").json()["trees"] == []
    # 重复删除：404（无审计存储，也不再留下第二行）。
    assert _delete_tree(client, "main", tree["document_sha256"]).status_code == 404


def test_delete_unknown_tree_is_404(client):
    assert _delete_tree(client, "ghost", "0" * 64).status_code == 404


def test_delete_stale_or_invalid_sha_is_409_and_keeps_the_file(client, app):
    create_portable_tree(client, "main")
    tree = client.get("/admin/trees/main").json()["tree"]
    path = kernel_state(app).graph_repo.graphs / "main.json"
    before = path.read_bytes()
    stale = _delete_tree(client, "main", "0" * 64)
    assert stale.status_code == 409
    assert stale.json()["detail"] == {
        "code": "graph_conflict", "actual_document_sha256": tree["document_sha256"]}
    for bad in (None, "", "not-a-sha"):
        response = _delete_tree(client, "main", bad)
        assert response.status_code == 409
        assert response.json()["detail"]["code"] == "graph_conflict"
    assert path.read_bytes() == before
    assert client.get("/admin/trees/main").status_code == 200


def test_delete_rejects_enabled_and_default_trees(client, app):
    create_portable_tree(client, "main")
    create_portable_tree(client, "second")
    assert client.post("/admin/trees/main/enable").status_code == 200
    assert client.post("/admin/trees/second/enable").status_code == 200
    default_tree = client.get("/admin/trees/main").json()["tree"]
    enabled_tree = client.get("/admin/trees/second").json()["tree"]

    blocked_default = _delete_tree(client, "main", default_tree["document_sha256"])
    assert blocked_default.status_code == 409
    assert blocked_default.json() == {"detail": {
        "code": "tree_delete_not_allowed", "tree_id": "main", "reason": "default"}}
    blocked_enabled = _delete_tree(client, "second", enabled_tree["document_sha256"])
    assert blocked_enabled.status_code == 409
    assert blocked_enabled.json() == {"detail": {
        "code": "tree_delete_not_allowed", "tree_id": "second", "reason": "enabled"}}
    assert kernel_state(app).graph_repo.get("main") is not None
    assert kernel_state(app).graph_repo.get("second") is not None


def test_delete_body_requires_only_the_base_document_sha(client, app):
    create_portable_tree(client, "main")
    tree = client.get("/admin/trees/main").json()["tree"]
    extra = client.request(
        "DELETE", "/admin/trees/main",
        json={"base_document_sha256": tree["document_sha256"], "force": True})
    assert extra.status_code == 422
    assert client.request("DELETE", "/admin/trees/main").status_code == 422
    assert client.get("/admin/trees/main").status_code == 200


def test_create_rejects_multi_model_target_with_explicit_error(client):
    raw = tree_doc()
    raw["root"]["nodes"][-1]["models"] = [
        {"model": "fast", "reasoning": None},
        {"model": "slow", "reasoning": None},
    ]
    response = create_tree(client, raw)
    assert response.status_code == 422
    assert "target.models must contain at most one model" in response.text
