"""Task 4：模型 / provider 影响确认、替换删除与确认后的原子画布同步。

真实双画布 fixture（Task 5 可复用同一模式）：provider / model 经真实管理 API
写入 SQLite 目录，两幅自包含画布经 ``POST /admin/trees`` 创建，其中 ``main``
为活动画布。所有断言都直接检查 HTTP 状态、数据库行、画布文件字节、审计行与
已发布快照 revision，而不是只断言响应体。

v8（Task 8）：JEV 目录已迁到 Core 托管（SQLite 双事实源随 schema v8 删除）；
JEV 写的影响确认 / 审计 / 秘密纪律由 ``tests/test_jev_admin.py``（Core 代理
契约）与 ``tests/test_jev_catalog_admin.py``（Core 目录用例）覆盖。本文件只
保留开源仍需要的 Model/Provider 影响链路（spec §4.3.2/§5.2）。
"""
from __future__ import annotations

import copy
import hashlib
import json
from dataclasses import replace as dataclass_replace

import pytest
from fastapi.testclient import TestClient

from router.api import routes_models
from router.api.app import create_app
from router.control.impacts import provider_impacts
from router.core_client import CoreBatchError
from router.routing.graph.model import TargetNode
from router.routing.tree import tree_from_dict
from router.store.db import connect
from router.store.repositories import ChangeRepo, ModelRepo, ProviderRepo
from router.store.routing_trees import GraphStorageError
from tests.routing_fixtures import (
    kernel_state,
    core_app,
    core_app_for,
    portable_tree_dict,
    test_settings,
    admin_session,
)

ZERO_SHA = "0" * 64


# --------------------------------------------------------------------------- #
# 断言辅助
# --------------------------------------------------------------------------- #
def confirmation_from(response) -> dict:
    """把一次 409 影响预览转换为确认载荷。"""
    assert response.status_code == 409, response.text
    detail = response.json()["detail"]
    assert detail["code"] == "impact_confirmation_required"
    return {"trees": [
        {"id": item["id"], "document_sha256": item["document_sha256"]}
        for item in detail["affected_trees"]
    ]}


def _strip_enabled(document: dict) -> dict:
    """管理 DTO 只接受 root_token_id 等普通字段；生命周期 enabled/default 由服务端/启停端点写入。"""
    payload = copy.deepcopy(document)
    payload.pop("enabled", None)
    payload.pop("default", None)
    return payload


def _canvas_bytes(app, tree_id: str) -> bytes:
    return (kernel_state(app).graph_repo.graphs / f"{tree_id}.json").read_bytes()


def _canvas_state(app, tree_ids) -> dict[str, bytes]:
    return {tree_id: _canvas_bytes(app, tree_id) for tree_id in tree_ids}


def _db_row(app, table: str, key_column: str, key):
    conn = connect(app.state.settings.db_path)
    try:
        row = conn.execute(
            f"SELECT * FROM {table} WHERE {key_column} = ?", (key,)).fetchone()
        return dict(row) if row else None
    finally:
        conn.close()


def _count(app, sql: str, params=()) -> int:
    conn = connect(app.state.settings.db_path)
    try:
        return int(conn.execute(sql, params).fetchone()[0])
    finally:
        conn.close()


def _changes(app) -> list[dict]:
    conn = connect(app.state.settings.db_path)
    try:
        return [
            {"kind": row["kind"], "detail": json.loads(row["detail"])}
            for row in conn.execute("SELECT kind, detail FROM changes ORDER BY id")
        ]
    finally:
        conn.close()


def _audit_count(app) -> int:
    return _count(app, "SELECT COUNT(*) FROM changes")


def _tree(app, tree_id: str):
    return kernel_state(app).graph_repo.get(tree_id)


def _target(tree):
    return next(node for node in tree.root.nodes if isinstance(node, TargetNode))


def _runtime_models(tree) -> dict[str, dict]:
    return {entry["id"]: entry for entry in tree.runtime.backends.models}


def _runtime_providers(tree) -> dict[str, dict]:
    return {entry["name"]: entry for entry in tree.runtime.backends.providers}


def _confirmed_put(client, path: str, payload: dict):
    """先取影响预览，再用预览里的基线哈希确认重试。"""
    preview = client.put(path, json=payload)
    if preview.status_code != 409:
        return preview
    return client.put(path, json={
        **payload, "impact_confirmation": confirmation_from(preview)})


# --------------------------------------------------------------------------- #
# 真实双画布 fixture
# --------------------------------------------------------------------------- #
def _fast_and_backup(runtime: dict) -> tuple[dict, dict]:
    fast = copy.deepcopy(runtime["backends"]["models"][0])
    backup = copy.deepcopy(fast)
    backup.update({"id": "backup", "upstream": "backup-upstream"})
    backup["profile"] = {
        "capability": "备份能力",
        "reasoning": {"efforts": {"off": None, "low": "low"}, "default": "off"},
    }
    return fast, backup


@pytest.fixture
def two_canvases(tmp_path):
    # 跨服务目录写：真实 create_app + 进程内内核（共享同一图目录）。内核实例留在
    # ``app.test_kernel`` 供故障注入用例（内核侧图写失败、临时文件清理）。
    # token-factory 保持未配置：root/画布模型校验按契约跳过，画布也不声明 JEV
    # 服务——本文件只覆盖 Model/Provider 影响链路，不依赖凭据目录。
    kernel = core_app(tmp_path)
    app = create_app(
        test_settings(tmp_path, token_factory_base_url="",
                      token_factory_admin_token=""),
        core_transport=core_app_for(tmp_path, app=kernel))
    app.test_kernel = kernel
    client = TestClient(app)
    # 合并后的外围保留开源账号门（spec §4.3.4/§8）：/admin 需要会话。
    admin_session(client)

    seed = portable_tree_dict("seed")
    provider = dict(seed["backends"]["providers"][0])
    provider.pop("name")
    assert client.put("/admin/providers/local", json=provider).status_code == 200

    fast, backup = _fast_and_backup(seed)
    assert client.post("/admin/models", json=fast).status_code == 201
    assert client.post("/admin/models", json=backup).status_code == 201

    main = portable_tree_dict("main")
    main["jev"] = None
    for node in main["root"]["nodes"]:
        if node["type"] == "target":
            node["models"][0]["reasoning"] = "high"
    created = client.post("/admin/trees", json=_strip_enabled(main))
    assert created.status_code == 201, created.text

    other = portable_tree_dict("other")
    other["jev"] = None
    # v7：每张启用图绑定互不相同的主 KEY；default-switch 竞争用例会启用
    # other，必须与 main（5）不同。
    other["root_token_id"] = 6
    other["backends"]["models"] = [copy.deepcopy(backup)]
    for node in other["root"]["nodes"]:
        if node["type"] == "target":
            node["models"] = [{"model": "backup", "reasoning": None}]
    created = client.post("/admin/trees", json=_strip_enabled(other))
    assert created.status_code == 201, created.text

    assert client.post("/admin/trees/main/enable").status_code == 200
    return app, client


# --------------------------------------------------------------------------- #
# 1. 模型更新：未确认零写入，确认后只同步受影响画布
# --------------------------------------------------------------------------- #
def test_model_update_preview_is_pure_then_confirmed_syncs_only_affected(two_canvases):
    app, client = two_canvases
    before = _canvas_state(app, ("main", "other"))
    before_other_sha = _tree(app, "other").document_sha256
    before_row = _db_row(app, "models", "id", "fast")
    before_audit = _audit_count(app)
    before_revision = kernel_state(app).publisher.current.snapshot_revision

    preview = client.put("/admin/models/fast", json={"upstream": "new-upstream"})

    assert preview.status_code == 409
    detail = preview.json()["detail"]
    assert detail["code"] == "impact_confirmation_required"
    assert detail["resource"] == {"kind": "model", "id": "fast"}
    assert detail["replacements"] == []
    assert [item["id"] for item in detail["affected_trees"]] == ["main"]
    impact = detail["affected_trees"][0]
    assert impact["enabled"] is True
    assert impact["document_sha256"] == _tree(app, "main").document_sha256
    assert impact["usage"] == {"targets": ["direct"], "runtime_catalog": True}
    # 两阶段预览：数据库行 / 两个画布文件 / 审计 / 快照都没有任何变化。
    assert _db_row(app, "models", "id", "fast") == before_row
    assert _canvas_state(app, ("main", "other")) == before
    assert _audit_count(app) == before_audit
    assert kernel_state(app).publisher.current.snapshot_revision == before_revision

    confirmed = client.put("/admin/models/fast", json={
        "upstream": "new-upstream",
        "impact_confirmation": confirmation_from(preview),
    })

    assert confirmed.status_code == 200, confirmed.text
    body = confirmed.json()
    assert body["ok"] is True
    assert body["synced_trees"] == ["main"]
    assert body["model"]["upstream"] == "new-upstream"
    # 只改被引用的活动画布；另一幅画布字节与 document_sha256 完全不变。
    assert _canvas_bytes(app, "other") == before["other"]
    assert _tree(app, "other").document_sha256 == before_other_sha
    assert _canvas_bytes(app, "main") != before["main"]
    models = _runtime_models(_tree(app, "main"))
    assert models["fast"]["upstream"] == "new-upstream"
    assert _db_row(app, "models", "id", "fast")["upstream"] == "new-upstream"
    assert kernel_state(app).publisher.current.default_snapshot.backends["fast"].upstream_name == "new-upstream"
    # 恰好一条模型审计行，带同步画布 id。
    changes = _changes(app)
    assert len(changes) == before_audit + 1
    assert changes[-1]["kind"] == "model"
    assert changes[-1]["detail"]["action"] == "update"
    assert changes[-1]["detail"]["synced_trees"] == ["main"]


# --------------------------------------------------------------------------- #
# 2. 模型删除：预览列出替代目录，确认无替代 422，带替代成功替换
# --------------------------------------------------------------------------- #
def test_delete_model_requires_confirmation_replacement_and_syncs_targets(two_canvases):
    app, client = two_canvases
    before = _canvas_state(app, ("main", "other"))
    before_audit = _audit_count(app)

    preview = client.request(
        "DELETE", "/admin/models/fast", json={"replacement_model_id": "backup"})

    assert preview.status_code == 409
    detail = preview.json()["detail"]
    assert detail["code"] == "impact_confirmation_required"
    assert [item["id"] for item in detail["affected_trees"]] == ["main"]
    replacements = detail["replacements"]
    replacement_ids = [item["id"] for item in replacements]
    assert "backup" in replacement_ids
    assert "fast" not in replacement_ids
    assert all(set(item) == {"id", "upstream", "provider"} for item in replacements)
    # 预览不写数据库、不写画布、不写审计。
    assert _db_row(app, "models", "id", "fast") is not None
    assert _canvas_state(app, ("main", "other")) == before
    assert _audit_count(app) == before_audit

    confirmation = confirmation_from(preview)

    # 确认但没有替代模型：target 仍引用它 → 422，仍零写入。
    missing = client.request("DELETE", "/admin/models/fast", json={
        "impact_confirmation": confirmation})
    assert missing.status_code == 422
    assert _db_row(app, "models", "id", "fast") is not None
    assert _canvas_state(app, ("main", "other")) == before
    assert _audit_count(app) == before_audit

    deleted = client.request("DELETE", "/admin/models/fast", json={
        "replacement_model_id": "backup",
        "impact_confirmation": confirmation,
    })

    assert deleted.status_code == 200, deleted.text
    body = deleted.json()
    assert body["deleted"] == "fast"
    assert body["replacement_model_id"] == "backup"
    assert body["synced_trees"] == ["main"]
    main_tree = _tree(app, "main")
    target = _target(main_tree)
    assert [slot.model for slot in target.models] == ["backup"]
    # 旧推理档位 high 不被 backup 支持 → 使用 backup 的默认档位 off。
    assert target.models[0].reasoning == "off"
    models = _runtime_models(main_tree)
    assert "fast" not in models
    assert models["backup"]["upstream"] == "backup-upstream"
    assert "fast" not in kernel_state(app).publisher.current.default_snapshot.backends
    assert _db_row(app, "models", "id", "fast") is None
    assert _canvas_bytes(app, "other") == before["other"]
    changes = _changes(app)
    assert len(changes) == before_audit + 1
    assert changes[-1]["detail"]["action"] == "delete"
    assert changes[-1]["detail"]["synced_trees"] == ["main"]
    assert changes[-1]["detail"]["replacement_model_id"] == "backup"


# --------------------------------------------------------------------------- #
# 3. 过期确认哈希：409 graph_conflict，报告当前哈希，零写入
# --------------------------------------------------------------------------- #
def test_stale_confirmation_hash_returns_graph_conflict_and_writes_nothing(two_canvases):
    app, client = two_canvases
    before = _canvas_state(app, ("main", "other"))
    before_row = _db_row(app, "models", "id", "fast")
    before_audit = _audit_count(app)
    before_revision = kernel_state(app).publisher.current.snapshot_revision

    preview = client.put("/admin/models/fast", json={"upstream": "new-upstream"})
    confirmation = confirmation_from(preview)
    actual = _tree(app, "main").document_sha256
    assert confirmation["trees"][0]["document_sha256"] == actual
    confirmation["trees"][0]["document_sha256"] = ZERO_SHA

    response = client.put("/admin/models/fast", json={
        "upstream": "new-upstream", "impact_confirmation": confirmation})

    assert response.status_code == 409, response.text
    detail = response.json()["detail"]
    assert detail["code"] == "graph_conflict"
    assert detail["actual_document_sha256"] == actual
    assert detail["actual_document_sha256"] != ZERO_SHA
    assert _canvas_state(app, ("main", "other")) == before
    assert _db_row(app, "models", "id", "fast") == before_row
    assert _audit_count(app) == before_audit
    assert kernel_state(app).publisher.current.snapshot_revision == before_revision


# --------------------------------------------------------------------------- #
# 4. target 同时引用 fast/backup：替换后按模型 ID 去重且保留槽位顺序
# --------------------------------------------------------------------------- #
def test_replacement_syncs_every_canvas_referencing_the_model(two_canvases):
    app, client = two_canvases
    seed = portable_tree_dict("seed")
    fast, backup = _fast_and_backup(seed)
    both = portable_tree_dict("both")
    both["backends"]["models"] = [copy.deepcopy(fast), copy.deepcopy(backup)]
    # v7：target 最多一个模型（多槽位去重随 v4 多模型 target 退役）；这幅
    # 画布只引用 fast/high，替换必须同时命中活动画布 main 与这幅草稿。
    for node in both["root"]["nodes"]:
        if node["type"] == "target":
            node["models"] = [{"model": "fast", "reasoning": "high"}]
    created = client.post("/admin/trees", json=_strip_enabled(both))
    assert created.status_code == 201, created.text

    preview = client.request("DELETE", "/admin/models/fast", json={
        "replacement_model_id": "backup"})
    assert preview.status_code == 409
    assert {item["id"] for item in preview.json()["detail"]["affected_trees"]} == {
        "main", "both"}

    deleted = client.request("DELETE", "/admin/models/fast", json={
        "replacement_model_id": "backup",
        "impact_confirmation": confirmation_from(preview)})
    assert deleted.status_code == 200, deleted.text
    assert sorted(deleted.json()["synced_trees"]) == ["both", "main"]

    target = _target(_tree(app, "both"))
    # fast/high 槽位换成 backup；high 不被 backup 支持 → 默认档 off。
    assert [(slot.model, slot.reasoning) for slot in target.models] == [("backup", "off")]


def test_delete_catalog_only_model_needs_no_replacement(two_canvases):
    app, client = two_canvases
    # dangling 只存在于管理目录与一幅画布的运行时目录，没有任何 target 引用。
    assert client.post("/admin/models", json={
        "id": "dangling", "upstream": "dangling-upstream",
        "provider": "local", "profile": {}}).status_code == 201
    catalog_only = portable_tree_dict("catalog-only")
    catalog_only["backends"]["models"] = [
        {"id": "alt-model", "upstream": "alt-upstream", "provider": "local",
         "profile": {}},
        {"id": "dangling", "upstream": "dangling-upstream", "provider": "local",
         "profile": {}},
    ]
    for node in catalog_only["root"]["nodes"]:
        if node["type"] == "target":
            node["models"] = [{"model": "alt-model", "reasoning": None}]
    assert client.post("/admin/trees", json=_strip_enabled(catalog_only)).status_code == 201

    preview = client.delete("/admin/models/dangling")
    assert preview.status_code == 409
    detail = preview.json()["detail"]
    assert [item["id"] for item in detail["affected_trees"]] == ["catalog-only"]
    assert detail["affected_trees"][0]["usage"] == {
        "targets": [], "runtime_catalog": True}

    deleted = client.request("DELETE", "/admin/models/dangling", json={
        "impact_confirmation": confirmation_from(preview)})
    assert deleted.status_code == 200, deleted.text
    models = _runtime_models(_tree(app, "catalog-only"))
    assert "dangling" not in models
    assert "alt-model" in models
    # 删除未被 target 引用的模型不触碰槽位表：模型与显式「不指定」档位原样保留。
    assert [(slot.model, slot.reasoning)
            for slot in _target(_tree(app, "catalog-only")).models] == [
        ("alt-model", None)]


# --------------------------------------------------------------------------- #
# 5. 原子性：图写入中途失败 → 全回滚；候选校验失败 → 422 全回滚
# --------------------------------------------------------------------------- #
def test_graph_write_failure_rolls_back_database_audit_snapshot_and_files(
        two_canvases, monkeypatch):
    """内核批次写第二份文件失败：内核回滚整批，SQLite/审计/发布集都不变。

    跨服务后图写入在内核：故障注入点从外围仓储移到大内核仓储。内核批次自身
    恢复已替换的第一份文件，外围 SQLite 写事务整体回滚，两者不会留下半批。
    """
    app, client = two_canvases
    second = portable_tree_dict("second-fast")
    created = client.post("/admin/trees", json=_strip_enabled(second))
    assert created.status_code == 201, created.text
    tree_ids = ("main", "second-fast", "other")
    before = _canvas_state(app, tree_ids)
    before_row = _db_row(app, "models", "id", "fast")
    before_audit = _audit_count(app)
    before_revision = kernel_state(app).publisher.current.snapshot_revision

    preview = client.put("/admin/models/fast", json={"upstream": "new-upstream"})
    assert preview.status_code == 409
    assert {item["id"]
            for item in preview.json()["detail"]["affected_trees"]} == {
        "main", "second-fast"}
    confirmation = confirmation_from(preview)

    # 故障注入点在企业基线的文件批次协议里：``FileBatch.commit`` 逐份调用
    # 模块级 ``replace_staged``（GraphBatch 只固定错误类型）。
    from router.store import file_batch
    real_replace = file_batch.replace_staged
    calls = {"count": 0}

    def failing_replace(staged_path, path):
        calls["count"] += 1
        if calls["count"] >= 2:            # 第二份文件（默认图最后写）失败
            raise OSError("injected graph write failure")
        return real_replace(staged_path, path)

    monkeypatch.setattr(file_batch, "replace_staged", failing_replace)

    response = client.put("/admin/models/fast", json={
        "upstream": "new-upstream", "impact_confirmation": confirmation})

    assert response.status_code == 503, response.text
    assert response.json()["detail"]["code"] == "graph_storage_error"
    assert calls["count"] == 2
    # 数据库 / 审计 / 快照 / 三个画布文件全部保持原值（含内核已替换的第一份）。
    assert _db_row(app, "models", "id", "fast") == before_row
    assert _audit_count(app) == before_audit
    assert kernel_state(app).publisher.current.snapshot_revision == before_revision
    assert _canvas_state(app, tree_ids) == before


def test_candidate_validation_failure_writes_nothing(tmp_path):
    """provider 推理协议改为 openai 让画布的 null-wire 档位非法 → 422 全回滚。"""
    kernel = core_app(tmp_path)
    app = create_app(
        # token-factory 未配置 + 画布不声明 JEV：启用不依赖凭据目录
        # （与 two_canvases fixture 同一取舍）。
        test_settings(tmp_path, token_factory_base_url="",
                      token_factory_admin_token=""),
        core_transport=core_app_for(tmp_path, app=kernel))
    app.test_kernel = kernel
    client = TestClient(app)
    admin_session(client)
    assert client.put("/admin/providers/local", json={
        "base_url": "http://json-only.test/v1",
        "reasoning_format": "deepseek",
    }).status_code == 200
    fast = {
        "id": "fast", "upstream": "json-upstream", "provider": "local",
        "profile": {"reasoning": {
            "efforts": {"off": None, "high": None}, "default": "high"}},
    }
    assert client.post("/admin/models", json=fast).status_code == 201
    tree = portable_tree_dict("main")
    tree["jev"] = None
    tree["backends"]["providers"][0]["reasoning_format"] = "deepseek"
    tree["backends"]["models"][0] = copy.deepcopy(fast)
    for node in tree["root"]["nodes"]:
        if node["type"] == "target":
            node["models"][0]["reasoning"] = "high"
    assert client.post("/admin/trees", json=_strip_enabled(tree)).status_code == 201
    assert client.post("/admin/trees/main/enable").status_code == 200

    before_file = _canvas_bytes(app, "main")
    before_provider = _db_row(app, "providers", "name", "local")
    before_audit = _audit_count(app)

    preview = client.put("/admin/providers/local", json={
        "base_url": "http://json-only.test/v1", "reasoning_format": "openai"})
    assert preview.status_code == 409
    response = client.put("/admin/providers/local", json={
        "base_url": "http://json-only.test/v1",
        "reasoning_format": "openai",
        "impact_confirmation": confirmation_from(preview),
    })

    assert response.status_code == 422, response.text
    issues = response.json()["detail"]
    assert any(issue["code"] == "reasoning_unsupported" for issue in issues)
    assert _canvas_bytes(app, "main") == before_file
    assert _db_row(app, "providers", "name", "local") == before_provider
    assert _audit_count(app) == before_audit


# --------------------------------------------------------------------------- #
# 6. provider 更新 / 删除
# --------------------------------------------------------------------------- #
def test_provider_update_preview_is_pure_then_confirmed_syncs_affected(two_canvases):
    app, client = two_canvases
    alt = portable_tree_dict("alt")
    alt["backends"]["providers"] = [{
        "name": "alt", "base_url": "http://alt.test/v1", "key_env": "",
        "reasoning_format": "openai",
    }]
    alt["backends"]["models"] = [{
        "id": "alt-model", "upstream": "alt-upstream", "provider": "alt",
        "profile": {},
    }]
    for node in alt["root"]["nodes"]:
        if node["type"] == "target":
            node["models"] = [{"model": "alt-model", "reasoning": None}]
    assert client.post("/admin/trees", json=_strip_enabled(alt)).status_code == 201

    before = _canvas_state(app, ("main", "other", "alt"))
    before_row = _db_row(app, "providers", "name", "local")
    before_audit = _audit_count(app)
    before_revision = kernel_state(app).publisher.current.snapshot_revision

    preview = client.put("/admin/providers/local",
                         json={"base_url": "http://new.test/v1"})

    assert preview.status_code == 409
    detail = preview.json()["detail"]
    assert detail["code"] == "impact_confirmation_required"
    assert detail["resource"] == {"kind": "provider", "name": "local"}
    assert {item["id"] for item in detail["affected_trees"]} == {"main", "other"}
    assert all(item["usage"]["runtime_catalog"] is True
               for item in detail["affected_trees"])
    # provider 影响清单同时给出使用它的画布模型 id（非密钥目录事实）。
    usages = {item["id"]: item["usage"] for item in detail["affected_trees"]}
    assert usages["main"]["models"] == {"use": ["fast"]}
    assert usages["other"]["models"] == {"use": ["backup"]}
    assert _canvas_state(app, ("main", "other", "alt")) == before
    assert _db_row(app, "providers", "name", "local") == before_row
    assert _audit_count(app) == before_audit
    assert kernel_state(app).publisher.current.snapshot_revision == before_revision

    confirmed = client.put("/admin/providers/local", json={
        "base_url": "http://new.test/v1",
        "impact_confirmation": confirmation_from(preview),
    })

    assert confirmed.status_code == 200, confirmed.text
    body = confirmed.json()
    assert body["ok"] is True
    assert sorted(body["synced_trees"]) == ["main", "other"]
    for tree_id in ("main", "other"):
        provider = _runtime_providers(_tree(app, tree_id))["local"]
        assert provider["base_url"] == "http://new.test/v1"
    # 未受影响的画布保持原字节。
    assert _canvas_bytes(app, "alt") == before["alt"]
    assert _db_row(app, "providers", "name", "local")["base_url"] == "http://new.test/v1"
    assert kernel_state(app).publisher.current.default_snapshot.backends["fast"].url == \
        "http://new.test/v1/chat/completions"
    changes = _changes(app)
    assert len(changes) == before_audit + 1
    assert changes[-1]["kind"] == "provider"
    assert sorted(changes[-1]["detail"]["synced_trees"]) == ["main", "other"]


def test_provider_update_with_pending_copy_succeeds_and_syncs_draft(two_canvases):
    """待配置副本（停用、root_token_id=0、空 target/运行时模型，保留 provider）
    被 Provider 影响扫描命中：确认更新必须 200，且副本也同步到新 provider。"""
    app, client = two_canvases
    copied = client.post("/admin/trees/main/copy",
                         json={"id": "draft-copy", "name": "待配置副本"})
    assert copied.status_code == 201, copied.text
    draft_doc = client.get("/admin/trees/draft-copy").json()["tree"]
    assert draft_doc["enabled"] is False and draft_doc["default"] is False
    assert draft_doc["root_token_id"] == 0
    assert draft_doc["backends"]["models"] == []
    assert all(node["models"] == [] for node in draft_doc["root"]["nodes"]
               if node["type"] == "target")
    assert any(provider["name"] == "local"
               for provider in draft_doc["backends"]["providers"])

    before = _canvas_state(app, ("main", "other", "draft-copy"))
    before_revision = kernel_state(app).publisher.current.snapshot_revision

    preview = client.put("/admin/providers/local",
                         json={"base_url": "http://changed.test/v1"})
    assert preview.status_code == 409
    affected = {item["id"]: item
                for item in preview.json()["detail"]["affected_trees"]}
    assert {"main", "other", "draft-copy"} <= set(affected)
    assert affected["draft-copy"]["enabled"] is False
    assert affected["draft-copy"]["usage"]["runtime_catalog"] is True
    assert _canvas_state(app, ("main", "other", "draft-copy")) == before

    confirmed = client.put("/admin/providers/local", json={
        "base_url": "http://changed.test/v1",
        "impact_confirmation": confirmation_from(preview),
    })

    assert confirmed.status_code == 200, confirmed.text
    body = confirmed.json()
    assert sorted(body["synced_trees"]) == ["draft-copy", "main", "other"]
    draft_tree = _tree(app, "draft-copy")
    # 副本仍是停用、未绑 KEY、空 target/运行时模型；只有 provider 目录随目录写更新。
    assert draft_tree.enabled is False and draft_tree.root_token_id == 0
    assert _runtime_models(draft_tree) == {}
    assert list(_target(draft_tree).models) == []
    assert _runtime_providers(draft_tree)["local"]["base_url"] == \
        "http://changed.test/v1"
    assert _canvas_bytes(app, "draft-copy") != before["draft-copy"]
    for tree_id in ("main", "other"):
        assert _runtime_providers(_tree(app, tree_id))["local"]["base_url"] == \
            "http://changed.test/v1"
        assert _canvas_bytes(app, tree_id) != before[tree_id]
    assert kernel_state(app).publisher.current.snapshot_revision != before_revision


def test_model_update_with_empty_target_draft_succeeds_and_syncs_runtime(two_canvases):
    """Model 路径：停用草稿保留运行时模型但 target 模型为空，更新模型时内核批次
    必须按 ``draft_issues`` 接受它并同步运行时目录（保留空 target）。"""
    app, client = two_canvases
    draft = portable_tree_dict("draft-empty-targets")
    draft["jev"] = None
    for node in draft["root"]["nodes"]:
        if node["type"] == "target":
            node["models"] = []
    created = client.post("/admin/trees", json=_strip_enabled(draft))
    assert created.status_code == 201, created.text
    draft_tree = _tree(app, "draft-empty-targets")
    assert draft_tree.enabled is False
    assert set(_runtime_models(draft_tree)) == {"fast"}
    assert list(_target(draft_tree).models) == []

    before_draft = _canvas_bytes(app, "draft-empty-targets")
    before_main = _canvas_bytes(app, "main")
    preview = client.put("/admin/models/fast", json={"upstream": "draft-upstream"})
    assert preview.status_code == 409
    affected = {item["id"]: item
                for item in preview.json()["detail"]["affected_trees"]}
    assert {"main", "draft-empty-targets"} <= set(affected)
    assert affected["draft-empty-targets"]["enabled"] is False
    assert affected["draft-empty-targets"]["usage"] == {
        "targets": [], "runtime_catalog": True}

    confirmed = client.put("/admin/models/fast", json={
        "upstream": "draft-upstream",
        "impact_confirmation": confirmation_from(preview),
    })

    assert confirmed.status_code == 200, confirmed.text
    assert sorted(confirmed.json()["synced_trees"]) == [
        "draft-empty-targets", "main"]
    synced = _tree(app, "draft-empty-targets")
    assert synced.enabled is False
    assert _runtime_models(synced)["fast"]["upstream"] == "draft-upstream"
    assert list(_target(synced).models) == []
    assert _canvas_bytes(app, "draft-empty-targets") != before_draft
    assert _runtime_models(_tree(app, "main"))["fast"]["upstream"] == "draft-upstream"
    assert _canvas_bytes(app, "main") != before_main


def test_provider_delete_is_blocked_by_db_and_canvas_refs_and_never_bypassable(
        two_canvases):
    app, client = two_canvases
    before_row = _db_row(app, "providers", "name", "local")
    before_audit = _audit_count(app)
    before = _canvas_state(app, ("main", "other"))

    blocked = client.delete("/admin/providers/local")
    assert blocked.status_code == 409
    detail = blocked.json()["detail"]
    assert detail["code"] == "provider_referenced"
    assert {"fast", "backup"}.issubset(set(detail["models"]))
    assert {item["id"] for item in detail["affected_trees"]} == {"main", "other"}
    assert _db_row(app, "providers", "name", "local") == before_row
    assert _audit_count(app) == before_audit
    assert _canvas_state(app, ("main", "other")) == before
    # impact_confirmation 不能绕过删除限制。
    forced = client.request("DELETE", "/admin/providers/local", json={
        "impact_confirmation": {"trees": []}})
    assert forced.status_code == 409
    assert forced.json()["detail"]["code"] == "provider_referenced"

    # 只被自包含画布引用（数据库无模型）也必须拒绝，且不可用确认绕过。
    assert client.put("/admin/providers/ghost", json={
        "base_url": "http://ghost.test/v1"}).status_code == 200
    ghost = portable_tree_dict("ghost-canvas")
    ghost["backends"]["providers"] = [{
        "name": "ghost", "base_url": "http://ghost.test/v1", "key_env": "",
        "reasoning_format": "openai",
    }]
    ghost["backends"]["models"] = [{
        "id": "ghost-model", "upstream": "ghost-upstream", "provider": "ghost",
        "profile": {},
    }]
    for node in ghost["root"]["nodes"]:
        if node["type"] == "target":
            node["models"] = [{"model": "ghost-model", "reasoning": None}]
    assert client.post("/admin/trees", json=_strip_enabled(ghost)).status_code == 201

    canvas_blocked = client.delete("/admin/providers/ghost")
    assert canvas_blocked.status_code == 409
    canvas_detail = canvas_blocked.json()["detail"]
    assert canvas_detail["code"] == "provider_referenced"
    assert canvas_detail["models"] == []
    assert [item["id"] for item in canvas_detail["affected_trees"]] == [
        "ghost-canvas"]
    forced = client.request("DELETE", "/admin/providers/ghost", json={
        "impact_confirmation": {"trees": []}})
    assert forced.status_code == 409

    # 只有 provider 目录条目、没有任何画布模型引用它 → 不阻塞删除（spec：
    # 只有数据库模型与画布模型引用才 block）。影响清单仍列出该画布，但删除
    # 只写目录行 + 审计，不改画布字节、不发布快照。
    assert client.put("/admin/providers/bare-prov", json={
        "base_url": "http://bare.test/v1"}).status_code == 200
    bare = portable_tree_dict("bare-canvas")
    bare["backends"]["providers"].append({
        "name": "bare-prov", "base_url": "http://bare.test/v1", "key_env": "",
        "reasoning_format": "openai",
    })
    assert client.post("/admin/trees", json=_strip_enabled(bare)).status_code == 201
    before_bare = _canvas_bytes(app, "bare-canvas")
    before_revision = kernel_state(app).publisher.current.snapshot_revision
    before_audit = _audit_count(app)
    bare_impacts = provider_impacts(kernel_state(app).graph_repo.list(), "bare-prov")
    assert [item["id"] for item in bare_impacts] == ["bare-canvas"]
    assert bare_impacts[0]["usage"]["models"] == {"use": []}
    deleted_bare = client.delete("/admin/providers/bare-prov")
    assert deleted_bare.status_code == 200, deleted_bare.text
    assert _db_row(app, "providers", "name", "bare-prov") is None
    assert _canvas_bytes(app, "bare-canvas") == before_bare
    assert kernel_state(app).publisher.current.snapshot_revision == before_revision
    assert _audit_count(app) == before_audit + 1
    assert _changes(app)[-1]["detail"] == {
        "action": "delete", "name": "bare-prov", "synced_trees": []}

    # 无任何引用 → 直接删除 + 审计，不产生画布同步。
    assert client.put("/admin/providers/tmp-prov", json={
        "base_url": "http://tmp.test/v1"}).status_code == 200
    assert client.delete("/admin/providers/tmp-prov").status_code == 200
    assert _db_row(app, "providers", "name", "tmp-prov") is None
    changes = _changes(app)
    assert changes[-1]["kind"] == "provider"
    assert changes[-1]["detail"]["action"] == "delete"
    assert changes[-1]["detail"]["synced_trees"] == []


# --------------------------------------------------------------------------- #
# 7. 密钥纪律：影响清单 / 替代目录 / 审计都不出现密钥
# --------------------------------------------------------------------------- #
def test_impacts_replacements_and_audit_never_expose_secrets(two_canvases):
    app, client = two_canvases
    secret = "sk-impact-must-not-leak"
    updated = _confirmed_put(client, "/admin/providers/local", {
        "base_url": "http://json-only.test/v1",
        "key_env": "JSON_PROVIDER_API_KEY",
        "api_key": secret,
    })
    assert updated.status_code == 200, updated.text
    assert secret not in updated.text

    model_preview = client.put("/admin/models/fast", json={"upstream": "u2"})
    assert model_preview.status_code == 409
    provider_preview = client.put(
        "/admin/providers/local", json={"base_url": "http://next.test/v1"})
    assert provider_preview.status_code == 409
    delete_preview = client.request(
        "DELETE", "/admin/models/fast", json={"replacement_model_id": "backup"})
    assert delete_preview.status_code == 409

    payloads = "".join([
        model_preview.text,
        provider_preview.text,
        delete_preview.text,
        json.dumps(_changes(app), ensure_ascii=False),
        json.dumps(confirmation_from(model_preview), ensure_ascii=False),
        json.dumps(confirmation_from(provider_preview), ensure_ascii=False),
        json.dumps(confirmation_from(delete_preview), ensure_ascii=False),
    ])
    assert secret not in payloads
    # provider 审计只记录密钥状态机，不记录密钥本身。
    provider_changes = [change for change in _changes(app)
                        if change["kind"] == "provider"]
    assert provider_changes[-1]["detail"]["api_key"] == "set"
    # 画布文件/快照同样不含密钥。
    assert secret not in _canvas_bytes(app, "main").decode("utf-8")
    assert secret not in kernel_state(app).publisher.current.default_snapshot.content


# --------------------------------------------------------------------------- #
# 8. Review round 1：严格候选校验 + 锁内引用复核 + 发布门/基线门
# --------------------------------------------------------------------------- #
#: deepseek 方言下合法（非 off 档 wire 可为 null）、openai 方言下非法（needs_wire）。
DEEPSEEK_ONLY_PROFILE = {"reasoning": {
    "efforts": {"off": None, "high": None}, "default": "high"}}


def _deepseek_only_model(profile=None) -> dict:
    return {
        "id": "fast", "upstream": "json-upstream", "provider": "local",
        "profile": copy.deepcopy(DEEPSEEK_ONLY_PROFILE if profile is None else profile),
    }


def _assert_provider_row_and_key_unchanged(app, name, before_row):
    assert _db_row(app, "providers", "name", name) == before_row


def test_dialect_flip_invalidating_closed_canvas_is_422_and_repo_stays_readable(
        tmp_path):
    """CRITICAL 1：非活动画布的 profile 只在旧 provider 方言下合法。

    确认同步必须在暂存/写盘之前严格解析每份候选（活动与非活动都一样），返回
    422 并整体回滚；fix 前它返回 200 把闭画布写成非法文档，随后
    ``repo.list()`` / ``GET /admin/trees`` 直接 503。
    """
    kernel = core_app(tmp_path)
    app = create_app(
        test_settings(tmp_path, token_factory_base_url="",
                      token_factory_admin_token=""),
        core_transport=core_app_for(tmp_path, app=kernel))
    app.test_kernel = kernel
    client = TestClient(app)
    admin_session(client)
    assert client.put("/admin/providers/local", json={
        "base_url": "http://json-only.test/v1",
        "reasoning_format": "deepseek",
    }).status_code == 200

    active = portable_tree_dict("main")
    active["jev"] = None
    assert client.post("/admin/trees", json=_strip_enabled(active)).status_code == 201
    assert client.post("/admin/trees/main/enable").status_code == 200

    closed = portable_tree_dict("closed")
    closed["backends"]["providers"][0]["reasoning_format"] = "deepseek"
    closed["backends"]["models"][0] = _deepseek_only_model()
    for node in closed["root"]["nodes"]:
        if node["type"] == "target":
            node["models"][0]["reasoning"] = None
    assert client.post("/admin/trees", json=_strip_enabled(closed)).status_code == 201
    assert {tree.id for tree in kernel_state(app).graph_repo.list()} == {"main", "closed"}

    before_provider = _db_row(app, "providers", "name", "local")
    before_files = _canvas_state(app, ("main", "closed"))
    before_audit = _audit_count(app)
    before_revision = kernel_state(app).publisher.current.snapshot_revision

    preview = client.put("/admin/providers/local", json={
        "base_url": "http://json-only.test/v1", "reasoning_format": "openai"})
    assert preview.status_code == 409
    assert {item["id"] for item in preview.json()["detail"]["affected_trees"]} == {
        "main", "closed"}

    response = client.put("/admin/providers/local", json={
        "base_url": "http://json-only.test/v1",
        "reasoning_format": "openai",
        "impact_confirmation": confirmation_from(preview),
    })

    assert response.status_code == 422, response.text
    assert any(issue["code"] == "graph_parse_error"
               for issue in response.json()["detail"])
    _assert_provider_row_and_key_unchanged(app, "local", before_provider)
    assert _canvas_state(app, ("main", "closed")) == before_files
    assert _audit_count(app) == before_audit
    assert kernel_state(app).publisher.current.snapshot_revision == before_revision
    # 所有画布仍可读（fix 前闭画布已被写坏，这里会抛 GraphStorageError）。
    assert {tree.id for tree in kernel_state(app).graph_repo.list()} == {"main", "closed"}
    assert client.get("/admin/trees").status_code == 200


def test_dialect_flip_invalidating_active_canvas_is_422_not_503(tmp_path):
    """CRITICAL 1（活动画布变体）：fix 前候选写盘后重读活动画布抛
    ``GraphStorageError`` → 503；严格候选校验必须在写盘前把它变成 422 并回滚。"""
    kernel = core_app(tmp_path)
    app = create_app(
        test_settings(tmp_path, token_factory_base_url="",
                      token_factory_admin_token=""),
        core_transport=core_app_for(tmp_path, app=kernel))
    app.test_kernel = kernel
    client = TestClient(app)
    admin_session(client)
    assert client.put("/admin/providers/local", json={
        "base_url": "http://json-only.test/v1",
        "reasoning_format": "deepseek",
    }).status_code == 200
    tree = portable_tree_dict("main")
    tree["jev"] = None
    tree["backends"]["providers"][0]["reasoning_format"] = "deepseek"
    tree["backends"]["models"][0] = _deepseek_only_model()
    for node in tree["root"]["nodes"]:
        if node["type"] == "target":
            node["models"][0]["reasoning"] = None
    assert client.post("/admin/trees", json=_strip_enabled(tree)).status_code == 201
    assert client.post("/admin/trees/main/enable").status_code == 200

    before_provider = _db_row(app, "providers", "name", "local")
    before_file = _canvas_bytes(app, "main")
    before_audit = _audit_count(app)
    before_revision = kernel_state(app).publisher.current.snapshot_revision

    preview = client.put("/admin/providers/local", json={
        "base_url": "http://json-only.test/v1", "reasoning_format": "openai"})
    assert preview.status_code == 409
    response = client.put("/admin/providers/local", json={
        "base_url": "http://json-only.test/v1",
        "reasoning_format": "openai",
        "impact_confirmation": confirmation_from(preview),
    })

    assert response.status_code == 422, response.text
    assert any(issue["code"] == "graph_parse_error"
               for issue in response.json()["detail"])
    _assert_provider_row_and_key_unchanged(app, "local", before_provider)
    assert _canvas_bytes(app, "main") == before_file
    assert _audit_count(app) == before_audit
    assert kernel_state(app).publisher.current.snapshot_revision == before_revision
    assert {tree.id for tree in kernel_state(app).graph_repo.list()} == {"main"}


def test_canvas_appearing_between_route_scan_and_commit_returns_graph_conflict(
        two_canvases, monkeypatch):
    """CRITICAL 2：路由层影响扫描之后、提交加锁之前新建的画布若引用被改模型，
    必须在锁内、事务内 recheck 时变成 409 ``graph_conflict``；fix 前数据库会被
    改写而新画布漏同步。"""
    app, client = two_canvases
    before = _canvas_state(app, ("main", "other"))
    before_row = _db_row(app, "models", "id", "fast")
    before_audit = _audit_count(app)
    before_revision = kernel_state(app).publisher.current.snapshot_revision

    preview = client.put("/admin/models/fast", json={"upstream": "new-upstream"})
    confirmation = confirmation_from(preview)

    real_impacts = routes_models.model_impacts
    raced = {"done": False, "sha": None}

    def racing_impacts(trees, model_id):
        impacts = real_impacts(trees, model_id)   # 旧清单：racer 画布还不存在
        if not raced["done"]:
            raced["done"] = True
            created = kernel_state(app).graph_repo.create(
                tree_from_dict(portable_tree_dict("racer")))
            raced["sha"] = created.document_sha256
        return impacts

    monkeypatch.setattr(routes_models, "model_impacts", racing_impacts)

    blocked = client.put("/admin/models/fast", json={
        "upstream": "new-upstream", "impact_confirmation": confirmation})

    assert blocked.status_code == 409, blocked.text
    detail = blocked.json()["detail"]
    assert detail["code"] == "graph_conflict"
    # actual 必须是新出现画布的当前哈希，而不是客户端提交的旧哈希。
    assert detail["actual_document_sha256"] == raced["sha"]
    assert _canvas_state(app, ("main", "other")) == before
    assert _tree(app, "racer").document_sha256 == raced["sha"]
    assert _db_row(app, "models", "id", "fast") == before_row
    assert _audit_count(app) == before_audit
    assert kernel_state(app).publisher.current.snapshot_revision == before_revision


def test_canvas_mutated_between_impact_scan_and_stage_returns_graph_conflict(
        two_canvases, monkeypatch):
    """影响清单生成后、内核批次核对基线前画布被改写 → 409 ``graph_conflict``。

    跨服务后「暂存前基线门」由内核图批次承担：内核发现任一基线过期就整批拒绝，
    SQLite 目录写事务回滚，审计/发布集不变。
    """
    app, client = two_canvases
    preview = client.put("/admin/models/fast", json={"upstream": "new-upstream"})
    confirmation = confirmation_from(preview)
    before = _canvas_state(app, ("main", "other"))
    before_row = _db_row(app, "models", "id", "fast")
    before_audit = _audit_count(app)
    before_revision = kernel_state(app).publisher.current.snapshot_revision

    real_batch = app.state.core.replace_graph_batch
    raced = {}

    async def racing_batch(writes):
        # 目录行已在 SQLite 事务内写入、内核批次尚未执行时，另一个进程改写活动
        # 画布；候选仍以旧 document_sha256 为基线。
        if not raced:
            current = kernel_state(app).graph_repo.get("main")
            replaced = kernel_state(app).graph_repo.update(
                dataclass_replace(current, name="mutated-after-impacts"),
                base_document_sha256=current.document_sha256)
            raced["sha"] = replaced.document_sha256
        return await real_batch(writes)

    monkeypatch.setattr(app.state.core, "replace_graph_batch", racing_batch)

    blocked = client.put("/admin/models/fast", json={
        "upstream": "new-upstream", "impact_confirmation": confirmation})

    assert blocked.status_code == 409, blocked.text
    detail = blocked.json()["detail"]
    assert detail["code"] == "graph_conflict"
    assert detail["actual_document_sha256"] == raced["sha"]
    assert _db_row(app, "models", "id", "fast") == before_row
    assert _audit_count(app) == before_audit
    assert kernel_state(app).publisher.current.snapshot_revision == before_revision
    assert _canvas_bytes(app, "other") == before["other"]


def test_confirmed_write_touching_only_inactive_canvas_keeps_the_route_set(
        two_canvases, monkeypatch):
    """确认写只改了非活动画布：发布的路由集内容/revision 保持不变。

    内核图批次总是按完整启用集合重建（Task 7 语义），但当候选全是草稿时重建
    结果与旧路由集内容一致，因此 revision 不变、活动图的运行配置不被牵连。
    """
    app, client = two_canvases
    before_revision = kernel_state(app).publisher.current.snapshot_revision
    before_main = _canvas_bytes(app, "main")
    before_other = _canvas_bytes(app, "other")

    preview = client.put("/admin/models/backup", json={
        "upstream": "backup-upstream-v2"})
    assert preview.status_code == 409
    assert [item["id"] for item in preview.json()["detail"]["affected_trees"]] == [
        "other"]

    confirmed = client.put("/admin/models/backup", json={
        "upstream": "backup-upstream-v2",
        "impact_confirmation": confirmation_from(preview),
    })

    assert confirmed.status_code == 200, confirmed.text
    assert confirmed.json()["synced_trees"] == ["other"]
    assert kernel_state(app).publisher.current.snapshot_revision == before_revision
    assert _canvas_bytes(app, "main") == before_main
    assert _canvas_bytes(app, "other") != before_other


def test_replacement_model_keeps_supported_reasoning_tier(two_canvases):
    """替换模型声明了旧档位时保留槽位档位（不落到替代模型默认档）。"""
    app, client = two_canvases
    profile = {"reasoning": {
        "efforts": {"off": None, "low": "low", "high": "high"},
        "default": "off"}}
    preview = client.put("/admin/models/backup", json={"profile": profile})
    assert preview.status_code == 409
    updated = client.put("/admin/models/backup", json={
        "profile": profile,
        "impact_confirmation": confirmation_from(preview),
    })
    assert updated.status_code == 200, updated.text
    # main 的槽位是 fast/high；backup 现在支持 high → 保留 high。
    assert _target(_tree(app, "main")).models[0].reasoning == "high"

    delete_preview = client.request(
        "DELETE", "/admin/models/fast", json={"replacement_model_id": "backup"})
    assert delete_preview.status_code == 409
    deleted = client.request("DELETE", "/admin/models/fast", json={
        "replacement_model_id": "backup",
        "impact_confirmation": confirmation_from(delete_preview),
    })
    assert deleted.status_code == 200, deleted.text
    assert [(slot.model, slot.reasoning) for slot in _target(_tree(app, "main")).models] \
        == [("backup", "high")]


def test_replacement_model_provider_inserted_when_absent_from_canvas(two_canvases):
    """替代模型的 provider 不在画布运行时目录里时，同步时补入。"""
    app, client = two_canvases
    assert client.put("/admin/providers/alt-provider", json={
        "base_url": "http://alt.test/v1"}).status_code == 200
    assert client.post("/admin/models", json={
        "id": "alt-model", "upstream": "alt-upstream",
        "provider": "alt-provider", "profile": {}}).status_code == 201
    assert "alt-provider" not in _runtime_providers(_tree(app, "main"))

    delete_preview = client.request(
        "DELETE", "/admin/models/fast", json={"replacement_model_id": "alt-model"})
    assert delete_preview.status_code == 409
    deleted = client.request("DELETE", "/admin/models/fast", json={
        "replacement_model_id": "alt-model",
        "impact_confirmation": confirmation_from(delete_preview),
    })
    assert deleted.status_code == 200, deleted.text

    main = _tree(app, "main")
    assert _runtime_providers(main)["alt-provider"]["base_url"] == \
        "http://alt.test/v1"
    assert _runtime_models(main)["alt-model"]["provider"] == "alt-provider"
    assert [(slot.model, slot.reasoning) for slot in _target(main).models] == [
        ("alt-model", None)]


def test_delete_model_with_unknown_replacement_is_404(two_canvases):
    app, client = two_canvases
    before = _canvas_state(app, ("main", "other"))
    before_audit = _audit_count(app)
    response = client.request(
        "DELETE", "/admin/models/fast", json={"replacement_model_id": "nope"})
    assert response.status_code == 404
    assert _db_row(app, "models", "id", "fast") is not None
    assert _canvas_state(app, ("main", "other")) == before
    assert _audit_count(app) == before_audit


# --------------------------------------------------------------------------- #
# 16. 发布门必须在写锁内决定 + 纯数据库写不读活动指针
# --------------------------------------------------------------------------- #
def _emulate_concurrent_default_switch(app, tree_id):
    """模拟另一副本的默认图切换落盘：只写文件生命周期，不发布内存快照。

    Task 5 起多图独立启停：默认切换写目标图 ``enabled=True, default=True``，
    旧默认图保持启用但改为非默认（再启用一张图不会停用其它图）。
    """
    repo = kernel_state(app).graph_repo
    target = repo.get(tree_id)
    updates = [
        (dataclass_replace(other, enabled=True, default=False),
         other.document_sha256)
        for other in repo.enabled() if other.id != tree_id and other.default
    ]
    updates.append(
        (dataclass_replace(target, enabled=True, default=True),
         target.document_sha256))
    batch = repo.stage_updates(updates)
    batch.commit()
    batch.discard()


def test_default_switch_racing_lock_acquisition_invalidates_stale_confirmation(
        two_canvases):
    """v4：生命周期写会改写目标文件里的 enabled/default，确认哈希随之失效。

    v3 时代切换默认图只写 ``current`` 指针，画布字节不变；v4 文档自带生命周期
    字段，因此「预览后、提交前默认图被切换」必须 409 ``graph_conflict``（实际哈希
    是写后的新哈希），客户端只能重新预览确认。重新确认后内核写入活动画布，外围
    快照刷新必须发布新的默认图，而不是停留在旧的 main。

    跨服务后不再有「提交写锁」可插入并发动作：生命周期写发生在预览与确认之间，
    过期确认会先被 SQLite 事务内的 recheck 拒绝。
    """
    app, client = two_canvases
    preview = client.put("/admin/models/backup", json={"upstream": "raced-upstream"})
    assert preview.status_code == 409, preview.text
    assert [item["id"] for item in preview.json()["detail"]["affected_trees"]] == [
        "other"]
    before_revision = kernel_state(app).publisher.current.snapshot_revision

    # 预览之后、确认之前：另一个副本切换默认图（写文件生命周期，不发布内存快照）。
    _emulate_concurrent_default_switch(app, "other")

    stale = client.put("/admin/models/backup", json={
        "upstream": "raced-upstream",
        "impact_confirmation": confirmation_from(preview),
    })

    assert stale.status_code == 409, stale.text
    assert stale.json()["detail"]["code"] == "graph_conflict"
    # 实际哈希必须是生命周期改写后的新文档哈希，而不是客户端提交的旧哈希。
    assert stale.json()["detail"]["actual_document_sha256"] == hashlib.sha256(
        _canvas_bytes(app, "other")).hexdigest()
    assert kernel_state(app).publisher.current.snapshot_revision == before_revision
    assert _tree(app, "other").enabled is True

    # 重新预览并确认：生命周期已稳定，提交后发布新的默认图。
    preview = client.put("/admin/models/backup", json={"upstream": "raced-upstream"})
    assert preview.status_code == 409, preview.text
    response = client.put("/admin/models/backup", json={
        "upstream": "raced-upstream",
        "impact_confirmation": confirmation_from(preview),
    })

    assert response.status_code == 200, response.text
    assert response.json()["synced_trees"] == ["other"]
    assert kernel_state(app).publisher.current.default_snapshot.tree_id == "other"
    assert kernel_state(app).publisher.current.snapshot_revision != before_revision
    assert kernel_state(app).publisher.current.default_snapshot.backends["backup"].upstream_name == "raced-upstream"
    status = kernel_state(app).publisher.status()
    assert status["default_tree_id"] == "other"
    assert status["enabled_tree_ids"] == ["main", "other"]
    assert status["snapshot_revision"] == kernel_state(app).publisher.current.snapshot_revision
    assert _tree(app, "other").enabled is True
    assert _tree(app, "main").enabled is True
    assert _tree(app, "main").default is False


def test_db_only_write_does_not_read_legacy_current_pointer(two_canvases):
    """与图无关的纯数据库写不得因为盘上遗留的 ``current`` 指针变成 503。

    v4 仓储没有指针；回归锁定旧文件里的垃圾内容不参与任何读取。
    """
    app, client = two_canvases
    (kernel_state(app).graph_repo.root / "current").write_text("bad id!\n", encoding="utf-8")
    before_audit = _audit_count(app)

    response = client.post("/admin/models", json={
        "id": "graph-irrelevant", "upstream": "irrelevant", "provider": "local"})

    assert response.status_code == 201, response.text
    assert _db_row(app, "models", "id", "graph-irrelevant") is not None
    assert _audit_count(app) == before_audit + 1


# --------------------------------------------------------------------------- #
# 17. 锁内重查被引用的目录行：路由层校验后、加锁前被删除 → 专用错误 + 零写入
# --------------------------------------------------------------------------- #
def _db_action(app, action):
    """用独立连接执行「并发请求」的写操作。"""
    conn = connect(app.state.settings.db_path)
    try:
        action(conn)
    finally:
        conn.close()


def _race_before_lock(app, monkeypatch, action):
    """在确认写的 SQLite 写事务开启之前执行一次副作用。

    跨服务后「写锁」是 SQLite 的 ``BEGIN IMMEDIATE``（内核图写由内核批次自己
    串行）；路由层校验与事务内 recheck 之间的并发写用模块级 ``write_transaction``
    的包装注入，语义与旧的 publish 锁等价：副作用发生在 recheck 之前。
    """
    from router.control import remote_catalog_sync as remote

    real_transaction = remote.write_transaction
    done = {"value": False}

    def racing_write_transaction(conn):
        if not done["value"]:
            done["value"] = True
            action()
        return real_transaction(conn)

    monkeypatch.setattr(remote, "write_transaction", racing_write_transaction)
    return done


def test_model_create_rechecks_provider_under_lock(two_canvases, monkeypatch):
    app, client = two_canvases
    assert client.put("/admin/providers/race-prov", json={
        "base_url": "http://race-prov.test/v1"}).status_code == 200
    before = _canvas_state(app, ("main", "other"))
    before_audit = _audit_count(app)
    _race_before_lock(app, monkeypatch, lambda: _db_action(
        app, lambda conn: ProviderRepo(conn).delete("race-prov")))

    response = client.post("/admin/models", json={
        "id": "race-model", "upstream": "race-upstream", "provider": "race-prov"})

    assert response.status_code == 422, response.text
    assert response.json()["detail"] == "unknown provider race-prov"
    assert _db_row(app, "models", "id", "race-model") is None
    assert _audit_count(app) == before_audit
    assert _canvas_state(app, ("main", "other")) == before


def test_model_update_rechecks_new_provider_under_lock(two_canvases, monkeypatch):
    app, client = two_canvases
    assert client.put("/admin/providers/race-prov", json={
        "base_url": "http://race-prov.test/v1"}).status_code == 200
    before_canvas = _canvas_bytes(app, "main")
    before_row = _db_row(app, "models", "id", "fast")
    before_audit = _audit_count(app)
    preview = client.put("/admin/models/fast", json={"provider": "race-prov"})
    confirmation = confirmation_from(preview)
    _race_before_lock(app, monkeypatch, lambda: _db_action(
        app, lambda conn: ProviderRepo(conn).delete("race-prov")))

    response = client.put("/admin/models/fast", json={
        "provider": "race-prov", "impact_confirmation": confirmation})

    assert response.status_code == 422, response.text
    assert response.json()["detail"] == "unknown provider race-prov"
    assert _db_row(app, "models", "id", "fast") == before_row
    assert _canvas_bytes(app, "main") == before_canvas
    assert _audit_count(app) == before_audit


def test_delete_model_rechecks_replacement_under_lock(two_canvases, monkeypatch):
    app, client = two_canvases
    before = _canvas_state(app, ("main", "other"))
    before_audit = _audit_count(app)
    preview = client.delete("/admin/models/fast")
    confirmation = confirmation_from(preview)
    _race_before_lock(app, monkeypatch, lambda: _db_action(
        app, lambda conn: ModelRepo(conn).delete("qwen3-32b")))

    response = client.request("DELETE", "/admin/models/fast", json={
        "replacement_model_id": "qwen3-32b",
        "impact_confirmation": confirmation,
    })

    assert response.status_code == 404, response.text
    assert response.json()["detail"] == "unknown model qwen3-32b"
    assert _db_row(app, "models", "id", "fast") is not None
    assert _canvas_state(app, ("main", "other")) == before
    assert _audit_count(app) == before_audit


# --------------------------------------------------------------------------- #
# 18. 确认同步的提交后原子性：图批次 commit 之后的失败仍整体回滚
# --------------------------------------------------------------------------- #
def test_kernel_publication_failure_rolls_back_the_whole_catalog_write(
        two_canvases, monkeypatch):
    """内核批次落盘后的发布失败：整批回滚 + SQLite 回滚，两侧都不留半份写。

    跨服务后发布发生在内核批次提交的同一次调用里（Task 7 语义）；发布失败让内核
    回滚本批文件，外围收到 503 后回滚 SQLite —— 目录行、审计、画布与快照全部
    保持写入前状态。
    """
    app, client = two_canvases
    before = _canvas_state(app, ("main", "other"))
    before_row = _db_row(app, "models", "id", "fast")
    before_audit = _audit_count(app)
    before_revision = kernel_state(app).publisher.current.snapshot_revision
    preview = client.put("/admin/models/fast", json={"upstream": "new-upstream"})
    confirmation = confirmation_from(preview)

    def fail_publish(prepared):
        raise GraphStorageError("injected snapshot publication failure")

    monkeypatch.setattr(kernel_state(app).publisher, "publish", fail_publish)

    response = client.put("/admin/models/fast", json={
        "upstream": "new-upstream", "impact_confirmation": confirmation})

    assert response.status_code == 503, response.text
    assert response.json()["detail"]["code"] == "graph_storage_error"
    assert _db_row(app, "models", "id", "fast") == before_row
    assert _audit_count(app) == before_audit
    assert kernel_state(app).publisher.current.snapshot_revision == before_revision
    assert _canvas_state(app, ("main", "other")) == before


def test_audit_failure_inside_transaction_rolls_back_everything(
        two_canvases, monkeypatch):
    """事务内审计失败：候选文件恢复、数据库行回滚、快照不发布。"""
    app, client = two_canvases
    before = _canvas_state(app, ("main", "other"))
    before_row = _db_row(app, "models", "id", "fast")
    before_audit = _audit_count(app)
    before_revision = kernel_state(app).publisher.current.snapshot_revision
    preview = client.put("/admin/models/fast", json={"upstream": "new-upstream"})
    confirmation = confirmation_from(preview)

    def failing_record(self, ts, kind, detail):
        raise RuntimeError(f"injected audit failure for {kind}")
    monkeypatch.setattr(ChangeRepo, "record", failing_record)

    failing_client = TestClient(app, raise_server_exceptions=False)
    admin_session(failing_client)
    response = failing_client.put("/admin/models/fast", json={
        "upstream": "new-upstream", "impact_confirmation": confirmation})

    assert response.status_code == 500, response.text
    assert _db_row(app, "models", "id", "fast") == before_row
    assert _audit_count(app) == before_audit
    assert kernel_state(app).publisher.current.snapshot_revision == before_revision
    assert _canvas_state(app, ("main", "other")) == before


def test_reverse_compensation_accepts_pending_copy_candidate(
        two_canvases, monkeypatch):
    """反向补偿批次也包含待配置副本（空 target 模型）：内核必须接受原图并恢复字节。

    修复前 ``_candidate_issues`` 对所有候选走启用级 ``tree_issues``：正向 provider
    同步与反向补偿都会把待配置副本判成 ``target_models_required`` 422，导致目录写
    失败或补偿失败（``catalog_sync_diverged``）。这里在 SQLite 审计处注入失败，
    让内核正向提交后必须走真实反向批次，校验空 target 草稿原图仍被接受。
    """
    app, client = two_canvases
    copied = client.post("/admin/trees/main/copy",
                         json={"id": "draft-copy", "name": "待配置副本"})
    assert copied.status_code == 201, copied.text
    draft_doc = client.get("/admin/trees/draft-copy").json()["tree"]
    assert draft_doc["enabled"] is False and draft_doc["root_token_id"] == 0
    assert draft_doc["backends"]["models"] == []
    assert all(node["models"] == [] for node in draft_doc["root"]["nodes"]
               if node["type"] == "target")

    tree_ids = ("main", "other", "draft-copy")
    before = _canvas_state(app, tree_ids)
    before_row = _db_row(app, "providers", "name", "local")
    before_audit = _audit_count(app)

    preview = client.put("/admin/providers/local",
                         json={"base_url": "http://new.test/v1"})
    assert preview.status_code == 409
    assert "draft-copy" in {item["id"]
                            for item in preview.json()["detail"]["affected_trees"]}
    confirmation = confirmation_from(preview)

    real_batch = app.state.core.replace_graph_batch
    seen: list[list[tuple[str, bool, int]]] = []

    async def spy_batch(writes):
        reply = await real_batch(writes)
        seen.append([(write["tree"].id, write["tree"].enabled,
                      len(_target(write["tree"]).models))
                     for write in writes])
        return reply

    monkeypatch.setattr(app.state.core, "replace_graph_batch", spy_batch)

    def failing_record(self, ts, kind, detail):
        raise RuntimeError(f"injected audit failure for {kind}")

    monkeypatch.setattr(ChangeRepo, "record", failing_record)

    failing_client = TestClient(app, raise_server_exceptions=False)
    admin_session(failing_client)
    response = failing_client.put("/admin/providers/local", json={
        "base_url": "http://new.test/v1", "impact_confirmation": confirmation})

    assert response.status_code == 500, response.text
    # 正向批次 + 反向补偿批次：两次都真实经过内核 graph-batches 校验并通过。
    assert len(seen) == 2
    assert any(item[0] == "draft-copy" for item in seen[0])
    assert any(item[0] == "draft-copy" and item[1] is False and item[2] == 0
               for item in seen[1]), "反向补偿必须带着待配置副本原图，且内核接受空 target 草稿"
    # 内核三幅画布（含待配置副本）全部恢复原字节；SQLite 目录/审计无写入。
    assert _canvas_state(app, tree_ids) == before
    assert _db_row(app, "providers", "name", "local") == before_row
    assert _audit_count(app) == before_audit


def test_compensation_failure_is_503_catalog_sync_diverged_after_db_rollback(
        two_canvases, monkeypatch):
    """内核已提交但 SQLite 失败 → 反向批次补偿；补偿也失败必须显式 503。

    语义：SQLite 已回滚（目录行/审计不存在），外围快照刷新发生在回滚之后；
    ``catalog_sync_diverged`` 提示两侧可能不一致，绝不返回成功。
    """
    app, client = two_canvases
    before_row = _db_row(app, "models", "id", "fast")
    before_audit = _audit_count(app)
    preview = client.put("/admin/models/fast", json={"upstream": "new-upstream"})
    confirmation = confirmation_from(preview)

    real_batch = app.state.core.replace_graph_batch
    calls = {"count": 0}
    db_state_seen = []

    async def batch_with_failing_compensation(writes):
        calls["count"] += 1
        if calls["count"] == 1:
            return await real_batch(writes)
        # 反向补偿发生在 SQLite ROLLBACK 之后：新连接上读不到本次目录写。
        probe = connect(app.state.settings.db_path)
        try:
            row = probe.execute(
                "SELECT upstream FROM models WHERE id = 'fast'").fetchone()
            db_state_seen.append(row["upstream"])
        finally:
            probe.close()
        raise CoreBatchError(503)

    monkeypatch.setattr(
        app.state.core, "replace_graph_batch", batch_with_failing_compensation)

    # 审计在 SQLite 事务内失败 → 内核已提交 → 反向补偿失败 → 分歧。
    def failing_record(self, ts, kind, detail):
        raise RuntimeError(f"injected audit failure for {kind}")

    monkeypatch.setattr(ChangeRepo, "record", failing_record)

    failing_client = TestClient(app, raise_server_exceptions=False)
    admin_session(failing_client)
    response = failing_client.put("/admin/models/fast", json={
        "upstream": "new-upstream", "impact_confirmation": confirmation})

    assert response.status_code == 503, response.text
    assert response.json()["detail"] == {"code": "catalog_sync_diverged"}
    assert calls["count"] == 2
    assert db_state_seen == [before_row["upstream"]]
    assert _db_row(app, "models", "id", "fast") == before_row
    assert _audit_count(app) == before_audit


def test_commit_and_rollback_double_failure_is_503_graph_storage_error_with_journal(
        two_canvases, monkeypatch):
    """内核 commit 失败且自身回滚也失败：503 ``graph_storage_error``、保留恢复日志。

    用户已接受的 Option A 边界（冻结 ``RouteSetCommitter``）：``batch.commit()``
    失败 → ``_rollback(batch)``；回滚本身再失败时内核记录并抛出
    ``GraphStorageError``（「file batch rollback failed; dependent state refresh
    required」），HTTP 层映射 503 ``graph_storage_error``。``CoreClient`` 把该码归为
    **确定提交前拒绝**（``uncertain=False``），外围只回滚 SQLite，不探测、不补偿——
    内核图文件可能半更新。失败的 rollback 保留 ``.routepilot-file-batch.json``，
    下一次内核启动由 ``recover_file_batch()`` 恢复原字节。
    """
    app, client = two_canvases
    kernel_repo = kernel_state(app).graph_repo
    before = _canvas_state(app, ("main", "other"))
    before_row = _db_row(app, "providers", "name", "local")
    before_audit = _audit_count(app)

    preview = client.put("/admin/providers/local",
                         json={"base_url": "http://new.test/v1"})
    confirmation = confirmation_from(preview)

    from router.store import file_batch
    from router.store.file_batch import RECOVERY_JOURNAL, recover_file_batch

    real_replace = file_batch.replace_staged
    calls = {"files": 0, "journal": 0}

    def failing_replace(staged_path, path):
        # 批次先写恢复日志（同走 atomic_write → replace_staged），再逐份替换
        # 画布：第一份成功（非默认图 other 在前），第二份（默认图 main）失败，
        # 回滚第一份时再次走这里也失败 → 真实的 rollback 失败路径。
        if path.name == RECOVERY_JOURNAL:
            calls["journal"] += 1
            return real_replace(staged_path, path)
        calls["files"] += 1
        if calls["files"] >= 2:
            raise OSError("injected commit/rollback failure")
        return real_replace(staged_path, path)

    monkeypatch.setattr(file_batch, "replace_staged", failing_replace)

    response = client.put("/admin/providers/local", json={
        "base_url": "http://new.test/v1", "impact_confirmation": confirmation})

    assert response.status_code == 503, response.text
    detail = response.json()["detail"]
    assert detail["code"] == "graph_storage_error"
    assert "rollback failed" in detail["message"]
    # 第一份提交成功、第二份提交失败、回滚第一份失败：恰好三次文件替换尝试。
    assert calls == {"files": 3, "journal": 1}
    # SQLite 已回滚、无审计行；没有探测/补偿（否则第一份文件会被恢复成原字节）。
    assert _db_row(app, "providers", "name", "local") == before_row
    assert _audit_count(app) == before_audit
    after = _canvas_state(app, ("main", "other"))
    changed = [tree_id for tree_id in ("main", "other")
               if after[tree_id] != before[tree_id]]
    assert len(changed) == 1, "expected a half-updated kernel graph batch (no compensation)"
    # 恢复日志保留在内核图根目录；下一次内核启动会恢复原字节。
    journal = kernel_repo.root / RECOVERY_JOURNAL
    assert journal.is_file()

    # 模拟下一次内核启动：还原 replace_staged 后执行启动恢复。
    monkeypatch.setattr(file_batch, "replace_staged", real_replace)
    assert recover_file_batch(kernel_repo.root) is True
    assert _canvas_state(app, ("main", "other")) == before
    assert not journal.exists()


def test_probe_proving_not_committed_is_503_catalog_write_failed(
        two_canvases, monkeypatch):
    """探测证明内核未提交：503 ``catalog_write_failed``，不能复用 ``graph_batch_committed``。

    ``graph_batch_committed`` 只对「已提交但未确认」诚实。内核答案不确定、而
    三态探测随后看到每张画布仍是原图时，内核根本没应用本批；外围 SQLite 已
    回滚，这个失败是可安全重试的目录写失败，不是一次「已提交」事件。
    """
    app, client = two_canvases
    before_row = _db_row(app, "models", "id", "fast")
    before_audit = _audit_count(app)
    before_canvases = _canvas_state(app, ("main", "other"))
    preview = client.put("/admin/models/fast", json={"upstream": "new-upstream"})
    confirmation = confirmation_from(preview)

    async def committed_but_lost_answer(_writes):
        # 内核答案自称已提交（500 graph_batch_committed），但故障注入下什么都没写：
        # 外围 probe 会看到全原图 → 证明未提交。
        raise CoreBatchError(500, {"detail": {
            "code": "graph_batch_committed",
            "message": "injected committed-but-lost answer"}}, uncertain=True)

    monkeypatch.setattr(
        app.state.core, "replace_graph_batch", committed_but_lost_answer)

    response = client.put("/admin/models/fast", json={
        "upstream": "new-upstream", "impact_confirmation": confirmation})

    assert response.status_code == 503, response.text
    detail = response.json()["detail"]
    assert detail["code"] == "catalog_write_failed", detail
    assert "did not apply" in detail["message"]
    # 「已提交但未确认」/「两侧可能分歧」的码都不得用于已证明未提交的场景。
    assert detail["code"] not in {"graph_batch_committed", "catalog_sync_diverged"}
    assert _db_row(app, "models", "id", "fast") == before_row
    assert _audit_count(app) == before_audit
    assert _canvas_state(app, ("main", "other")) == before_canvases


def test_committed_batch_with_successful_compensation_keeps_its_code(
        two_canvases, monkeypatch):
    """已提交并成功反向补偿：语义不变，仍是 503 ``graph_batch_committed``。

    这条路径与「探测证明未提交」相反（内核确实提交过，只是响应丢失），修复
    第 4 项时不得一起改掉：补偿成功后内核画布已恢复原图，但对外仍须如实报告
    「提交但未确认」而不是可安全重试的目录写失败。
    """
    app, client = two_canvases
    before_row = _db_row(app, "models", "id", "fast")
    before_audit = _audit_count(app)
    before_canvases = _canvas_state(app, ("main", "other"))
    preview = client.put("/admin/models/fast", json={"upstream": "new-upstream"})
    confirmation = confirmation_from(preview)

    real_batch = app.state.core.replace_graph_batch
    calls = {"count": 0}

    async def commit_then_lose_answer(writes):
        calls["count"] += 1
        reply = await real_batch(writes)
        if calls["count"] == 1:
            # 第一次：真实提交后响应丢失（500 graph_batch_committed）。
            raise CoreBatchError(500, {"detail": {
                "code": "graph_batch_committed",
                "message": "injected lost success answer"}}, uncertain=True)
        # 第二次：反向补偿批次，正常落盘恢复原图。
        return reply

    monkeypatch.setattr(
        app.state.core, "replace_graph_batch", commit_then_lose_answer)

    response = client.put("/admin/models/fast", json={
        "upstream": "new-upstream", "impact_confirmation": confirmation})

    assert response.status_code == 503, response.text
    assert response.json()["detail"]["code"] == "graph_batch_committed"
    assert calls["count"] == 2                       # 候选批次 + 反向补偿
    assert _canvas_state(app, ("main", "other")) == before_canvases
    assert _db_row(app, "models", "id", "fast") == before_row
    assert _audit_count(app) == before_audit


# --------------------------------------------------------------------------- #
# 19. 目录影响同步：必须重建「完整启用集合」路由集（多启用图）
# --------------------------------------------------------------------------- #
def _portable_tree_for_provider(tree_id: str, provider: str,
                                base_url: str) -> dict:
    """自包含便携画布，把运行时目录换成指定 provider（用于区分目录影响范围）。"""
    document = portable_tree_dict(tree_id)
    document["jev"] = None  # 不声明 JEV：启用不依赖 token-factory/托管目录。
    document["backends"]["providers"][0].update(
        {"name": provider, "base_url": base_url})
    document["backends"]["models"][0]["provider"] = provider
    return document


@pytest.fixture
def multi_graph_canvases(tmp_path):
    """三张自包含画布：

    - ``main``：启用且默认，provider ``main-local``（不受 ``local`` 目录写影响）；
    - ``finance``：启用非默认，provider ``local``（受 ``local`` 目录写影响）；
    - ``draft``：未启用，provider ``draft-local``（不受 ``local`` 影响）。

    默认图不在受影响候选里，正是旧发布门（只看默认图是否被改写）漏发布的场景。
    """
    kernel = core_app(tmp_path)
    app = create_app(
        test_settings(tmp_path, token_factory_base_url="",
                      token_factory_admin_token=""),
        core_transport=core_app_for(tmp_path, app=kernel))
    app.test_kernel = kernel
    client = TestClient(app)
    admin_session(client)
    # v7：每张启用图绑定互不相同的正整数主 KEY（root_token_conflict）。
    for tree_id, provider, base_url, root_token_id in (
        ("main", "main-local", "http://main-local.test/v1", 5),
        ("finance", "local", "http://json-only.test/v1", 6),
        ("draft", "draft-local", "http://draft-local.test/v1", 7),
    ):
        document = _portable_tree_for_provider(tree_id, provider, base_url)
        document["root_token_id"] = root_token_id
        created = client.post("/admin/trees", json=_strip_enabled(document))
        assert created.status_code == 201, created.text
    assert client.post("/admin/trees/main/enable").status_code == 200
    assert client.post("/admin/trees/finance/enable").status_code == 200
    return app, client


def _confirmed_provider_put(client, name: str, payload: dict):
    """先取 409 影响预览，再带预览里的基线哈希确认重试。"""
    preview = client.put(f"/admin/providers/{name}", json=payload)
    assert preview.status_code == 409, preview.text
    return client.put(f"/admin/providers/{name}", json={
        **payload, "impact_confirmation": confirmation_from(preview)})


def test_catalog_sync_updates_each_enabled_graph_but_not_draft(
        multi_graph_canvases):
    """目录写只改写非默认启用图时，也要重建完整启用路由集并发布。

    旧发布门只在「默认图是候选」时发布：这里默认图 ``main`` 不受 provider
    ``local`` 目录写影响，受影响的是非默认启用图 ``finance``；修复前磁盘画布
    已更新但内存路由集仍是旧快照，直到 reloader 轮询。
    """
    app, client = multi_graph_canvases
    before_set = kernel_state(app).publisher.current
    before_draft = _tree(app, "draft").document_sha256
    assert before_set.default_tree_id == "main"
    assert sorted(before_set.snapshots) == ["finance", "main"]
    assert before_set.snapshots["finance"].backends["fast"].url == \
        "http://json-only.test/v1/chat/completions"

    response = _confirmed_provider_put(client, "local", {
        "base_url": "http://changed.test/v1",
        "reasoning_format": "openai",
    })

    assert response.status_code == 200, response.text
    assert response.json()["synced_trees"] == ["finance"]
    route_set = kernel_state(app).publisher.current
    # 非默认启用图被改写 → 必须发布新的完整路由集（不是只等 reloader 轮询）。
    assert route_set is not before_set
    assert route_set.snapshot_revision != before_set.snapshot_revision
    assert route_set.snapshots["finance"].backends["fast"].url == \
        "http://changed.test/v1/chat/completions"
    # 默认图快照仍来自它自己的画布配置，不被别的图的目录写牵连。
    assert route_set.default_snapshot.tree_id == "main"
    assert route_set.default_snapshot.backends["fast"].url == \
        "http://main-local.test/v1/chat/completions"
    assert kernel_state(app).publisher.status()["snapshot_revision"] == \
        route_set.snapshot_revision
    # 草稿既不在候选里，也不被改写。
    assert kernel_state(app).graph_repo.get("draft").document_sha256 == before_draft


def test_draft_only_catalog_sync_does_not_republish(multi_graph_canvases):
    """只有草稿被目录写影响时：重建的路由集内容与旧路由集完全一致。

    内核图批次按完整启用集合重建（Task 7 语义），但草稿不在启用集合里，因此
    重建结果内容不变——``snapshot_revision`` 与发布集内容都必须保持不变。
    """
    app, client = multi_graph_canvases
    before_revision = kernel_state(app).publisher.current.snapshot_revision
    before_draft = _canvas_bytes(app, "draft")

    response = _confirmed_provider_put(client, "draft-local", {
        "base_url": "http://draft-changed.test/v1",
    })

    assert response.status_code == 200, response.text
    assert response.json()["synced_trees"] == ["draft"]
    assert _canvas_bytes(app, "draft") != before_draft
    assert kernel_state(app).publisher.current.snapshot_revision == before_revision
    assert kernel_state(app).publisher.status()["snapshot_revision"] == before_revision


# --------------------------------------------------------------------------- #
# 20. 图批次暂存后的异常必须撤销暂存文件（隐藏临时文件不得泄漏）
# --------------------------------------------------------------------------- #
def test_kernel_batch_failure_leaves_no_staged_temp_files(
        two_canvases, monkeypatch):
    """内核 ``GraphBatch`` 失败后不得把同目录暂存临时文件留在图目录里。

    跨服务后暂存在内核侧；提交失败由内核回滚批次并丢弃暂存文件，外围 SQLite
    事务回滚、发布集不变。
    """
    app, client = two_canvases
    kernel_repo = kernel_state(app).graph_repo
    before = _canvas_state(app, ("main", "other"))
    before_revision = kernel_state(app).publisher.current.snapshot_revision
    preview = client.put("/admin/models/fast", json={"upstream": "new-upstream"})
    confirmation = confirmation_from(preview)

    from router.store import file_batch

    def failing_replace(staged_path, path):
        raise OSError("injected failure after graph staging")
    monkeypatch.setattr(file_batch, "replace_staged", failing_replace)

    response = client.put("/admin/models/fast", json={
        "upstream": "new-upstream", "impact_confirmation": confirmation})

    assert response.status_code == 503, response.text
    assert response.json()["detail"]["code"] == "graph_storage_error"
    # 暂存文件与已提交画布都没有残留；快照也未发布。
    assert [path.name for path in kernel_repo.graphs.iterdir()
            if path.name.startswith(".")] == []
    assert _canvas_state(app, ("main", "other")) == before
    assert kernel_state(app).publisher.current.snapshot_revision == before_revision
