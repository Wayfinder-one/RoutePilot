import asyncio
import copy
import hashlib
import inspect
import json
from dataclasses import replace
from types import MappingProxyType, SimpleNamespace

import pytest

from router.control.validation import tree_issues
from router.routing.document import graph_document_bytes
from router.routing.graph.compiled import CompiledGraph, edge_order_key, compile_graph
from router.routing.graph.model import canonical_json, graph_from_dict
from router.routing.route_set import RouteSetInvariantError
from router.routing.tree import tree_from_dict
from router.control.publishing import (
    SnapshotPublisher,
    build_snapshot_for_tree,
    load_snapshot_set,
)
from router.control.reloader import GraphReloadWorker
from router.routing.snapshot import assemble_snapshot_set
from router.routing.types import NoActiveTreeError, NoDefaultTreeError
from router.store.routing_trees import GraphStorageError, RoutingTreeRepo
from tests.routing_fixtures import graph_dict, runtime_dict, tree_dict


def load_set(repo):
    """按组合指纹加载启用路由集；JEV Key 用测试解析器（不访问 token-factory）。"""
    return load_snapshot_set(
        repo, fingerprint=repo.route_fingerprint(),
        jev_key_for=lambda service: "jev-secret")


def stored_catalog_runtime():
    """自包含画布运行配置（目录已无存储；只是测试用的固定端点集合）。"""
    values = runtime_dict()
    values["backends"]["providers"][0]["base_url"] = "http://upstream.test/v1"
    values["backends"]["providers"][0]["key_env"] = ""
    values["backends"]["models"] = [
        {"id": "fast", "upstream": "fast", "provider": "local",
         "profile": {"capability": "fast 能力"}},
        {"id": "standard", "upstream": "standard", "provider": "local",
         "profile": {"capability": "standard 能力"}},
    ]
    values["jev"] = {
        "id": "default",
        "base_url": "http://jev.test",
        "model": "NeoHorse-Jev-4B",
        "key_env": "ROUTER_JEV_API_KEY",
        "timeout_seconds": 5.0,
        "state_template": runtime_dict()["jev"]["state_template"],
    }
    return values


def direct_graph(model):
    return {
        "id": "root", "type": "graph",
        "nodes": [
            {"id": "start", "type": "start"},
            {"id": "target", "type": "target", "priority": 1,
             "models": [{"model": model, "reasoning": None}]},
        ],
        "edges": [{
            "id": "e-start-target", "source": "start", "source_port": "out",
            "target": "target", "target_port": "in_1", "condition": None,
        }],
        "error_fallback": "target",
    }


@pytest.fixture
def repo(tmp_path):
    repository = RoutingTreeRepo(str(tmp_path / "routing-graph"))
    repository.initialize()
    raw = tree_dict(root=direct_graph("fast"))
    raw.update(stored_catalog_runtime())
    repository.create(tree_from_dict({
        **raw, "enabled": True, "default": True, "root_token_id": 5}))
    return repository


@pytest.fixture
def app(repo):
    # 内核运行态只带发布器：仓储 + 显式 Key 解析器，装配不打开任何存储。
    instance = SimpleNamespace(state=SimpleNamespace())
    instance.state.publisher = SnapshotPublisher(
        repo, jev_key_for=lambda service: "jev-secret")
    instance.state.publisher.refresh()
    return instance


@pytest.fixture
def publisher(app):
    return app.state.publisher


def test_snapshot_parts_build_decision_backends_without_sqlite(monkeypatch):
    from router.control.runtime import snapshot_parts
    from router.routing.runtime import runtime_from_dict
    from tests.routing_fixtures import runtime_dict

    monkeypatch.setenv("ROUTE_PILOT_UPSTREAM_API_KEY", "must-not-be-used")
    parts = snapshot_parts(
        runtime_from_dict(runtime_dict()), jev_key_for=lambda service: "jev-secret")
    assert parts["backends"]["fast"].headers == {}
    assert parts["backends"]["fast"].upstream_name == "json-upstream"
    assert parts["jev"].api_key == "jev-secret"
    assert "api_key" not in parts["jev"].behavior_dict()


def test_graph_service_needs_only_repository_and_publisher(repo, publisher):
    from router.control.graphs import GraphService
    service = GraphService(repo, publisher)
    assert list(inspect.signature(GraphService).parameters) == ["trees", "publisher"]
    assert not hasattr(service, "audit")


def test_snapshot_loads_canvas_config_and_revision_excludes_secrets(repo):
    snapshot = load_set(repo).default_snapshot
    assert snapshot.tree.id == "main"
    # 内核快照不持有 Provider Key：后端 headers 恒为空；JEV Key 只在内存。
    assert snapshot.backends["fast"].headers == {}
    assert snapshot.jev.api_key == "jev-secret"   # 注入的解析器值
    assert "jev-secret" not in snapshot.content
    assert snapshot.capabilities == {"fast": "fast 能力", "standard": "standard 能力"}
    assert snapshot.jev.model == "NeoHorse-Jev-4B"
    assert "upstream-secret" not in snapshot.content
    assert "jev-secret" not in snapshot.content
    assert snapshot.tree_revision == snapshot.tree.tree_revision


def portable_tree(values=None, tree_id='main', enabled=True, default=True,
                  root_token_id=5):
    """自包含测试图：默认就是启用中的默认图（可改成草稿/绑定 root 令牌图）。"""
    raw = tree_dict(tree_id, root=direct_graph("fast"), enabled=enabled,
                    default=default, root_token_id=root_token_id)
    raw.update(runtime_dict() if values is None else values)
    return tree_from_dict(raw)


def test_snapshot_set_selects_by_root_then_default():
    main = build_snapshot_for_tree(portable_tree(), jev_key_for=lambda service: "jev-secret")
    grid_raw = tree_dict('grid', enabled=True, root_token_id=2)
    grid_raw.update(stored_catalog_runtime())
    grid = build_snapshot_for_tree(tree_from_dict(grid_raw), jev_key_for=lambda service: "jev-secret")
    route_set = assemble_snapshot_set([main, grid], fingerprint='fp')
    assert route_set.select(2).snapshot.tree_id == 'grid'
    assert route_set.select(2).snapshot is grid
    assert route_set.select(2).reason == 'token'
    assert route_set.select(5).snapshot is main
    assert route_set.select(5).reason == 'token'
    # 外围已把子 KEY 解析成 root；内核只按收到的 id 精确匹配，未命中回退默认图。
    assert route_set.select(7).snapshot is main
    assert route_set.select(7).reason == 'default'
    assert route_set.select(None).snapshot is main
    assert route_set.select(None).reason == 'default'


def test_snapshot_set_distinguishes_empty_and_missing_default():
    empty = assemble_snapshot_set([], fingerprint='empty')
    with pytest.raises(NoActiveTreeError):
        empty.select(None)

    valid = assemble_snapshot_set([build_snapshot_for_tree(portable_tree(), jev_key_for=lambda service: "jev-secret")], fingerprint='valid')
    broken = replace(valid, default_tree_id=None)
    with pytest.raises(NoDefaultTreeError):
        broken.select(None)

    raw = tree_dict('main', enabled=True, default=False)
    raw.update(stored_catalog_runtime())
    with pytest.raises(RouteSetInvariantError) as missing:
        assemble_snapshot_set(
            [build_snapshot_for_tree(tree_from_dict(raw), jev_key_for=lambda service: "jev-secret")], fingerprint='broken')
    assert missing.value.code == 'no_default_tree'


def test_snapshot_set_rejects_disabled_tree():
    """路由集只装启用图：手工传入停用图快照必须被拒绝，绝不静默发布。

    ``assemble_snapshot_set()`` 的契约是「全部启用图」，此前只是隐含依赖调用
    方过滤；缺默认图/部门冲突有路由集不变量兜底，但一张停用图能混进集合让
    ``select()`` 选出它。
    """
    enabled = build_snapshot_for_tree(portable_tree(), jev_key_for=lambda service: "jev-secret")
    disabled = build_snapshot_for_tree(
        portable_tree(tree_id='draft', enabled=False, default=False), jev_key_for=lambda service: "jev-secret")

    with pytest.raises(ValueError) as rejected:
        assemble_snapshot_set([enabled, disabled], fingerprint='fp')
    assert 'enabled' in str(rejected.value)


def test_snapshot_set_content_is_version_only_and_revision_hashes_it():
    main = build_snapshot_for_tree(portable_tree(), jev_key_for=lambda service: "jev-secret")
    finance_raw = tree_dict('finance', enabled=True, root_token_id=2)
    finance_raw.update(stored_catalog_runtime())
    finance = build_snapshot_for_tree(tree_from_dict(finance_raw), jev_key_for=lambda service: "jev-secret")

    route_set = assemble_snapshot_set([finance, main], fingerprint='fp')

    document = {
        'default_tree_id': 'main',
        'root_tree_ids': {2: 'finance', 5: 'main'},
        'snapshots': {
            'finance': finance.snapshot_revision,
            'main': main.snapshot_revision,
        },
    }
    assert route_set.content == canonical_json(document)
    assert route_set.snapshot_revision == hashlib.sha256(
        route_set.content.encode('utf-8')).hexdigest()
    assert route_set.fingerprint == 'fp'
    # 路由集内容只含版本信息：密钥样本不得出现。
    assert 'upstream-secret' not in route_set.content
    assert 'jev-secret' not in route_set.content


def test_publisher_status_exposes_route_set_schema(repo, app):
    status = app.state.publisher.status()

    # 发布器用构造时注入的 Key 解析器装配 JEV 密钥（不读 SQLite/环境变量）。
    assert app.state.publisher.current.default_snapshot.jev.api_key == "jev-secret"
    assert set(status) == {
        'ready', 'stale', 'default_tree_id', 'enabled_tree_ids',
        'snapshot_revision', 'route_fingerprint', 'loaded_at', 'last_load_error',
    }
    assert status['ready'] is True
    assert status['stale'] is False
    assert status['default_tree_id'] == 'main'
    assert status['enabled_tree_ids'] == ['main']
    assert status['snapshot_revision'] == app.state.publisher.current.snapshot_revision
    assert status['route_fingerprint'] == app.state.publisher.route_fingerprint()
    assert status['last_load_error'] == ''


def test_embedded_runtime_drives_snapshot_instead_of_database():
    snapshot = build_snapshot_for_tree(
        portable_tree(), jev_key_for=lambda service: "test-jev-key")

    assert set(snapshot.backends) == {"fast"}
    assert snapshot.backends["fast"].url == "http://json-only.test/v1/chat/completions"
    assert snapshot.backends["fast"].upstream_name == "json-upstream"
    assert snapshot.backends["fast"].headers == {}
    assert snapshot.capabilities == {"fast": "来自 JSON 的能力"}
    assert snapshot.jev.base_url == "http://jev-json.test"
    assert snapshot.jev.model == "json-jev"
    # 未显式注入时 Key 为空：装配不读环境变量，也不猜测目录。
    assert snapshot.jev.api_key == "test-jev-key"
    assert "test-jev-key" not in snapshot.content
    assert snapshot.jev_input_tokens == 1024
    assert snapshot.jev_context_tokens == 4096
    assert {period.name for period in snapshot.time_periods} == {"peak", "normal", "offpeak"}


def test_matching_embedded_endpoints_never_reuse_stored_catalog_keys():
    """端点匹配也不会魔法注入密钥：唯一密钥来源是显式入参。"""
    values = runtime_dict()
    values["backends"]["providers"][0]["base_url"] = "http://upstream.test/v1/"
    values["jev"]["id"] = "default"
    values["jev"]["base_url"] = "http://jev.test/"
    values["jev"]["model"] = "NeoHorse-Jev-4B"

    snapshot = build_snapshot_for_tree(
        portable_tree(values), jev_key_for=lambda service: "test-jev-key")

    assert snapshot.backends["fast"].headers == {}
    assert snapshot.jev.api_key == "test-jev-key"
    assert "upstream-secret" not in snapshot.content
    assert "jev-secret" not in snapshot.content


def test_environment_keys_never_enter_snapshot_without_explicit_value(monkeypatch):
    """JEV/Provider 环境变量不再被装配读取：只有显式 ``jev_api_key`` 值生效。"""
    monkeypatch.setenv("JSON_PROVIDER_API_KEY", "json-provider-env-secret")
    monkeypatch.setenv("ROUTER_JEV_API_KEY", "json-jev-env-secret")

    snapshot = build_snapshot_for_tree(
        portable_tree(), jev_key_for=lambda service: "test-jev-key")

    assert snapshot.backends["fast"].headers == {}
    assert snapshot.jev.api_key == "test-jev-key"
    assert "upstream-secret" not in snapshot.content
    assert "test-jev-key" not in snapshot.content


def test_jev_key_env_never_supplies_a_credential(monkeypatch):
    """回归锁定：``key_env`` 不再提供凭据，环境变量也不会被装配读取。

    图内声明的 ``JEV_B_API_KEY`` 与全局 ``ROUTER_JEV_API_KEY`` 都在环境里；快照
    的 Key 仍然只来自显式注入的解析器（目录 token_id → token-factory）。
    """
    monkeypatch.setenv("ROUTER_JEV_API_KEY", "global-router-jev-secret")
    monkeypatch.setenv("JEV_B_API_KEY", "jev-b-env-secret")
    values = runtime_dict()
    values["jev"] = {
        "id": "jev-b",
        "base_url": "http://jev-b-canvas.test",
        "model": "jev-b-canvas-model",
        "key_env": "JEV_B_API_KEY",
        "timeout_seconds": 5.0,
        "state_template": runtime_dict()["jev"]["state_template"],
    }

    snapshot = build_snapshot_for_tree(
        portable_tree(values), jev_key_for=lambda service: "catalog-key")

    assert snapshot.tree.runtime.jev.id == "jev-b"
    assert snapshot.jev.base_url == "http://jev-b-canvas.test"
    assert snapshot.jev.model == "jev-b-canvas-model"
    assert snapshot.jev.api_key == "catalog-key"
    assert "jev-b-env-secret" not in snapshot.content
    assert "global-router-jev-secret" not in snapshot.content


def test_snapshot_without_resolved_key_fails_closed():
    """目录里没有该服务/取不到 Key 时绝不发布无 Key 快照。"""
    with pytest.raises(GraphStorageError, match="jev_key_unavailable"):
        build_snapshot_for_tree(portable_tree(), jev_key_for=lambda service: "")


def test_embedded_empty_catalog_rejects_model_even_when_database_has_it():
    values = runtime_dict()
    values["backends"]["models"] = []

    issues = tree_issues(portable_tree(values))

    assert "unknown_model" in {issue.code for issue in issues}


def test_embedded_null_jev_rejects_questions_even_when_database_has_jev():
    raw = tree_dict()
    raw.update(runtime_dict(jev=None))
    tree = tree_from_dict(raw)

    issues = tree_issues(tree)

    assert "decision_service_unavailable" in {issue.code for issue in issues}


def test_graph_snapshot_does_not_change_when_unrelated_files_change(repo):
    """严格自包含：图目录之外的无关文件怎么改都不改变活动画布快照。"""
    publisher = SnapshotPublisher(
        repo, jev_key_for=lambda service: "jev-secret")
    first = publisher.refresh()
    # 非图文件（全局 JSON 副本、笔记）落在图目录根部：快照只由 graphs/*.json 派生。
    (repo.graphs.parent / "core.json").write_text(
        json.dumps({"providers": [{"name": "other", "base_url": "http://other.test/v1"}]}),
        encoding="utf-8")
    (repo.graphs.parent / "notes.json").write_text("{}", encoding="utf-8")
    second = publisher.refresh()
    assert second.content == first.content
    assert second.snapshot_revision == first.snapshot_revision
    assert second.default_snapshot.backends["fast"].upstream_name == "fast"
    assert publisher.current is second


def test_load_snapshot_set_uses_default_enabled_tree_not_non_default(repo):
    """非默认启用图也进路由集，但默认选图仍取默认图。"""
    raw = tree_dict("other", root=direct_graph("fast"))
    raw.update(stored_catalog_runtime())
    repo.create(tree_from_dict({
        **raw, "enabled": True, "default": False, "root_token_id": 2}))

    route_set = load_set(repo)

    assert sorted(route_set.snapshots) == ["main", "other"]
    assert route_set.default_tree_id == "main"
    assert route_set.default_snapshot.tree.id == "main"
    assert isinstance(route_set.snapshots, MappingProxyType)
    assert isinstance(route_set.root_tree_ids, MappingProxyType)
    assert route_set.root_tree_ids == {2: "other", 5: "main"}


def test_no_active_tree_is_a_valid_empty_snapshot_set(tmp_path):
    """零启用图是合法空路由集：装配不打开 SQLite。"""
    repo = RoutingTreeRepo(str(tmp_path / "routing-graph"))
    repo.initialize()
    route_set = load_set(repo)
    assert route_set.snapshots == {}
    assert route_set.default_tree_id is None
    assert route_set.default_snapshot is None
    assert route_set.root_tree_ids == {}
    assert route_set.snapshot_revision  # content hash of the empty route set


def test_bad_new_file_keeps_old_snapshot_set_and_recovers_after_repair(repo, app):
    original = app.state.publisher.current
    path = repo.root / "graphs" / "main.json"
    path.write_bytes(b"{broken")
    try:
        with pytest.raises(GraphStorageError):
            app.state.publisher.refresh()
        assert app.state.publisher.current is original
        assert app.state.publisher.status()["stale"] is True
    finally:
        path.write_bytes(graph_document_bytes(original.default_snapshot.tree))
    app.state.publisher.refresh_if_changed()
    assert app.state.publisher.status()["stale"] is False


def test_corrupt_graph_file_marks_stale_and_recovers(repo, app):
    """路由集扫描读失败：保留旧快照并报告 stale，修复后恢复。"""
    original = app.state.publisher.current
    path = repo.root / "graphs" / "main.json"
    content = path.read_bytes()
    path.write_bytes(b"{broken")

    with pytest.raises(GraphStorageError, match="invalid graph document: main"):
        app.state.publisher.refresh_if_changed()

    assert app.state.publisher.current is original
    status = app.state.publisher.status()
    assert status["ready"] is True
    assert status["stale"] is True
    assert "invalid graph document: main" in status["last_load_error"]

    path.write_bytes(content)
    app.state.publisher.refresh_if_changed()
    recovered = app.state.publisher.status()
    assert recovered["stale"] is False
    assert recovered["last_load_error"] == ""
    assert recovered["snapshot_revision"] == status["snapshot_revision"]


def test_invalid_route_set_marks_stale_and_recovers(repo, app):
    """集合不变量失败（有启用图但没有默认图）在装配边界转成存储错误。"""
    original = app.state.publisher.current
    path = repo.root / "graphs" / "main.json"
    content = path.read_bytes()
    raw = tree_dict(root=direct_graph("fast"), enabled=True, default=False,
                    root_token_id=5)
    raw.update(stored_catalog_runtime())
    path.write_bytes(graph_document_bytes(tree_from_dict(raw)))

    with pytest.raises(GraphStorageError, match="invalid route set: no_default_tree"):
        app.state.publisher.refresh_if_changed()

    assert app.state.publisher.current is original
    status = app.state.publisher.status()
    assert status["ready"] is True
    assert status["stale"] is True
    assert "no_default_tree" in status["last_load_error"]

    path.write_bytes(content)
    app.state.publisher.refresh_if_changed()
    recovered = app.state.publisher.status()
    assert recovered["stale"] is False
    assert recovered["last_load_error"] == ""
    assert recovered["snapshot_revision"] == status["snapshot_revision"]


def test_publisher_prepare_maps_invalid_route_set_to_storage_error(repo, app):
    """装配边界回归：``prepare()`` 必须把不变量损坏转成存储错误（503 路径）。

    ``assemble_snapshot_set()`` 保持纯函数语义（继续抛 ``RouteSetInvariantError``），
    由发布器/加载器在边界统一映射为 ``GraphStorageError``，损坏的路由集不会
    把 GraphService 的 update/enable/disable 打成 500。
    """
    broken = portable_tree(enabled=True, default=False)

    with pytest.raises(GraphStorageError, match="invalid route set: no_default_tree"):
        app.state.publisher.prepare([broken], "")

    with pytest.raises(RouteSetInvariantError) as invariant:
        assemble_snapshot_set(
            [build_snapshot_for_tree(
                broken, jev_key_for=lambda service: "test-jev-key")],
            fingerprint="")
    assert invariant.value.code == "no_default_tree"


def test_publisher_publish_stamps_route_set_fingerprint(repo, app):
    """发布的路由集指纹必须等于发布时使用的指纹。"""
    prepared = app.state.publisher.prepare([portable_tree()], "")

    fingerprint = app.state.publisher.route_fingerprint()
    published = app.state.publisher.publish(
        replace(prepared, fingerprint=fingerprint))

    assert published.fingerprint == fingerprint
    assert app.state.publisher.current.fingerprint == fingerprint
    assert app.state.publisher.status()["route_fingerprint"] == fingerprint
    # 组合指纹不等于图 RSS 指纹：目录 revision 也参与哈希。
    assert fingerprint != repo.route_fingerprint()


def test_worker_polls_once_and_skips_unchanged_fingerprint(repo, app, monkeypatch):
    calls = 0
    import router.control.publishing as publishing_module
    original_load = publishing_module.load_snapshot_set

    def counted_load(*args, **kwargs):
        nonlocal calls
        calls += 1
        return original_load(*args, **kwargs)

    monkeypatch.setattr(publishing_module, "load_snapshot_set", counted_load)
    updated = tree_from_dict(tree_dict(
        root=direct_graph("fast"), sticky={"enabled": True, "ttl_seconds": 60},
        enabled=True, default=True, root_token_id=5,
    ))
    repo.update(updated, base_document_sha256=repo.get("main").document_sha256)
    worker = GraphReloadWorker(app.state.publisher, poll_seconds=0.01)
    asyncio.run(worker.poll_once())
    asyncio.run(worker.poll_once())
    assert calls == 1
    assert app.state.publisher.current.default_snapshot.tree.sticky.ttl_seconds == 60
    status = app.state.publisher.status()
    assert status["default_tree_id"] == "main"
    assert status["enabled_tree_ids"] == ["main"]
    assert status["snapshot_revision"] == app.state.publisher.current.snapshot_revision


def test_worker_real_background_loop_loads_change(repo, app):
    updated = tree_from_dict(tree_dict(
        root=direct_graph("fast"), sticky={"enabled": True, "ttl_seconds": 60},
        enabled=True, default=True, root_token_id=5,
    ))
    repo.update(updated, base_document_sha256=repo.get("main").document_sha256)

    async def scenario():
        worker = GraphReloadWorker(app.state.publisher, poll_seconds=0.01)
        await worker.start()
        try:
            for _ in range(100):
                if app.state.publisher.current.default_snapshot.tree.sticky.ttl_seconds == 60:
                    return
                await asyncio.sleep(0.01)
            raise AssertionError("background reload did not converge within one second")
        finally:
            await worker.close()

    asyncio.run(scenario())


def test_compile_graph_sorts_immutable_topology():
    raw = graph_dict()
    raw["nodes"].reverse()
    raw["edges"].reverse()
    root = graph_from_dict(raw)
    compiled = compile_graph(root)

    assert isinstance(compiled, CompiledGraph)
    assert compiled.root is root
    assert compiled.node_order == ("q", "safe", "start")
    assert set(compiled.nodes) == set(compiled.node_order)
    assert compiled.edges == tuple(sorted(root.edges, key=edge_order_key))
    assert compiled.incoming["q"] == tuple(edge for edge in compiled.edges if edge.target == "q")
    assert [edge.id for edge in compiled.incoming["q"]] == ["e-start-q"]
    assert compiled.incoming["start"] == ()
    assert set(compiled.ports["q"]) == {
        "selected.easy", "selected.strong", "prob.easy", "prob.strong", "p_top", "margin",
    }
    assert compiled.ports["safe"] == {}
    for value in (compiled.nodes, compiled.incoming, compiled.ports):
        assert isinstance(value, MappingProxyType)
    with pytest.raises(TypeError):
        compiled.nodes["extra"] = None


def test_published_snapshot_compiles_after_enable_validation(repo):
    snapshot = load_set(repo).default_snapshot
    compiled = snapshot.compiled
    assert isinstance(compiled, CompiledGraph)
    assert compiled.root is snapshot.tree.root
    assert compiled.node_order == ("start", "target")
    assert compiled.edges == tuple(sorted(snapshot.tree.root.edges, key=edge_order_key))
    assert compiled.incoming["target"] == compiled.edges
    assert set(compiled.ports["target"]) == set()


def test_invalid_active_graph_is_rejected_before_compilation(repo, app):
    original = app.state.publisher.current
    raw = tree_dict(enabled=True, default=True, root_token_id=5)
    raw["root"]["nodes"].append(copy.deepcopy(raw["root"]["nodes"][1]))  # duplicate node id q
    path = repo.root / "graphs" / "main.json"
    path.write_bytes(graph_document_bytes(tree_from_dict(raw)))

    with pytest.raises(GraphStorageError, match="duplicate_node_id"):
        app.state.publisher.refresh()
    assert app.state.publisher.current is original
