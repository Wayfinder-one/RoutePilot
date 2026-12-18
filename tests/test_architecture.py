"""导入方向回归 + 已移除运行时符号守卫。"""
import ast
import inspect
from pathlib import Path

#: 严格自包含画布后不得再出现的旧运行时符号（代码、注释与用户文案都算）。
#: 只扫 ``router/``（API 与领域层都在这棵树下）；不含迁移脚本与测试，因为它们
#: 允许在文档里描述历史，而生产代码不允许再有这些路径。
FORBIDDEN_RUNTIME_MARKERS = (
    "runtime: null",
    "runtime:null",
    "_materialize",
    "effective_runtime",
    "runtime_for_tree",
    "build_enable_context",
    "JevConfigRepo",
    "/admin/jev/window",
    "_validate_runtime_control",
    "runtime_from_db",
    "read_jev_window",
    "first_jev_settings",
    "effective_jev",
    "effective_window",
    "effective_periods",
    "sync_db_from_runtime",
    "stored_jev_key",
    "_sync_graph_runtimes",
    "_seed_db_from_active_runtime",
    "MODEL_SPECS",
)

#: 窄豁免表（文件, 标记）。每一项都是「严格解析器把被拒绝的旧形态写进报错
#: 文案/注释」——出现只是为了拒绝它，不是仍在使用旧行为。
#:
#: 不要为「仍有旧行为」的代码增加豁免；先改代码，再改这张表。守卫同时断言
#: 每个豁免项仍真实出现，避免删掉发生后留下无意义的宽豁免。
#:
#: 控制台前端已移除，当前没有豁免项。
ALLOWED_RUNTIME_MARKERS: set[tuple[str, str]] = set()


def test_lower_layers_never_import_api():
    roots = [
        Path("router/control"), Path("router/routing"),
        Path("router/upstream"), Path("router/store"),
    ]
    paths = [path for root in roots
             for path in ([root] if root.is_file() else root.rglob("*.py"))]
    offenders = []
    for path in paths:
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom):
                modules = [node.module or ""]
            elif isinstance(node, ast.Import):
                modules = [alias.name for alias in node.names]
            else:
                continue
            if any(module == "router.api" or module.startswith("router.api.")
                   for module in modules):
                offenders.append(str(path))
    assert offenders == []


#: 内核决策入口只能做决策：它不得依赖外围数据面入口（``routes_v1``）或上游
#: 传输（``upstream.proxy``）。请求体上限这类共享校验语义必须来自中立的限制
#: 模块，而不是回指某一个入口。
FORBIDDEN_DECISION_IMPORTS = (
    "router.api.routes_v1",
    "router.upstream.proxy",
)


def _imported_modules(tree: ast.AST, package: str = "") -> set[str]:
    """每个 import 语句实际引入的模块名（含 ``from X import Y`` 的 ``X.Y``）。

    ``package`` 是源文件所属包（如 ``router.api``）；给出后相对导入按 level
    解析成绝对名，``from . import routes_v1`` 才会被识别成
    ``router.api.routes_v1`` —— 否则守卫对最自然的包内写法形同虚设。
    """
    modules: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            modules.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            if node.level:
                parts = package.split(".") if package else []
                base = ".".join(part for part in
                                parts[:len(parts) - node.level + 1] + [node.module]
                                if part)
            else:
                base = node.module or ""
            if base:
                modules.add(base)
            modules.update(f"{base}.{alias.name}" if base else alias.name
                           for alias in node.names)
    return modules


def test_import_resolution_follows_relative_levels():
    """守卫自检：包内相对导入必须解析成绝对模块名才是有效守卫。"""
    resolved = _imported_modules(
        ast.parse("from . import routes_v1\nfrom .routes_v1 import MAX_BODY_BYTES"),
        package="router.api")
    assert "router.api.routes_v1" in resolved
    assert "router.api.routes_v1.MAX_BODY_BYTES" in resolved
    parent = _imported_modules(ast.parse("from ..upstream import proxy"),
                               package="router.api")
    assert "router.upstream.proxy" in parent


def test_decision_endpoint_never_imports_peripheral_entry_or_transport():
    path = Path("router/api/routes_decision.py")
    tree = ast.parse(path.read_text(encoding="utf-8"))
    offenders = sorted(
        module for module in _imported_modules(tree, package="router.api")
        if any(module == forbidden or module.startswith(forbidden + ".")
               for forbidden in FORBIDDEN_DECISION_IMPORTS))
    assert offenders == [], (
        "内核决策入口不得依赖外围入口或上游传输：这会把决策拉回执行侧："
        + ", ".join(offenders))


def test_sqlite_decision_log_writer_is_deleted():
    """v7 起外围没有 SQLite 决策日志 writer / 图快照序列化模块（只留内存事件）。"""
    assert not Path("router/request_logging.py").exists()
    assert not Path("router/request_snapshots.py").exists()
    for path in Path("router").rglob("*.py"):
        text = path.read_text(encoding="utf-8")
        assert "RequestLogger" not in text, path
        assert "router.request_snapshots" not in text, path
        assert "router.request_logging" not in text, path


def test_no_legacy_runtime_fallback_symbols():
    hits: set[tuple[str, str]] = set()
    for path in sorted(Path("router").rglob("*.py")):
        text = path.read_text(encoding="utf-8")
        for marker in FORBIDDEN_RUNTIME_MARKERS:
            if marker in text:
                hits.add((path.as_posix(), marker))
    unexpected = sorted(hits - ALLOWED_RUNTIME_MARKERS)
    assert unexpected == [], (
        "旧运行时路径的符号仍有残留（改成当前行为，或说明为何必须保留）："
        + ", ".join(f"{path}: {marker}" for path, marker in unexpected))
    stale_allowlist = sorted(ALLOWED_RUNTIME_MARKERS - hits)
    assert stale_allowlist == [], (
        "豁免表里的条目已不存在，请删除以免扩大豁免范围："
        + ", ".join(f"{path}: {marker}" for path, marker in stale_allowlist))


# --------------------------------------------------------------------------- #
# Task 3：死代码 / 重复错误映射 / Core 空熔断器的结构守卫
# --------------------------------------------------------------------------- #

#: 本任务删除的四个死函数：``router/`` 源码里不得再有定义、导入或调用。
#: 用 AST 而不是字符串搜索，避免普通注释或用户文案里的同名单词误触发。
REMOVED_ROUTER_SYMBOLS = (
    "candidate_document_issues",
    "enabled_tree_issues",
    "without_runtime_secret_fields",
    "_unavailable",
)


def _router_python_sources():
    return sorted(Path("router").rglob("*.py"))


def _dead_symbol_hits() -> set[tuple[str, str]]:
    hits: set[tuple[str, str]] = set()
    for path in _router_python_sources():
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) \
                    and node.name in REMOVED_ROUTER_SYMBOLS:
                hits.add((path.as_posix(), f"def {node.name}"))
            elif isinstance(node, ast.ImportFrom):
                for alias in node.names:
                    if alias.name in REMOVED_ROUTER_SYMBOLS:
                        hits.add((path.as_posix(), f"import {alias.name}"))
            elif isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load) \
                    and node.id in REMOVED_ROUTER_SYMBOLS:
                hits.add((path.as_posix(), f"use {node.id}"))
    return hits


#: 审计回调守卫的 **Core** 扫描范围。开源外围合法携带 ``changes`` 审计
#: （spec §4.3.4：管理面鉴权、审计和目录差异提示保留在外围代理）——
#: ``router/api/routes_*``、``router/store`` 以及 §5.2 的开源目录同步模块
#: （``control/{consistency,impacts,remote_catalog_sync}.py``）都**不在**扫描内；
#: Core（routing/jev 领域、Core 控制模块、Core 应用装配）必须保持无审计回调。
_AUDIT_GUARD_EXCLUDED_CONTROL = frozenset({
    "consistency.py", "impacts.py", "remote_catalog_sync.py",
})
_CORE_ASSEMBLY_SOURCES = (
    "router/api/core_app.py",
    "router/api/routes_decision.py",
    "router/api/routes_trees.py",
    "router/api/routes_jev_services.py",
    "router/api/routes_graph_batches.py",
    "router/api/internal_app.py",
)


def _audit_guard_sources() -> list[Path]:
    """Core 模块的 ``.py`` 源文件（审计回调守卫的扫描集合）。"""
    paths: list[Path] = []
    for root in (Path("router/routing"), Path("router/jev")):
        paths.extend(root.rglob("*.py"))
    for path in Path("router/control").rglob("*.py"):
        if path.name not in _AUDIT_GUARD_EXCLUDED_CONTROL:
            paths.append(path)
    paths.extend(Path(name) for name in _CORE_ASSEMBLY_SOURCES)
    # 守卫不能因为 cwd 不对而空转：扫描集合必须真的存在且覆盖 Core 装配。
    assert len(paths) > 20, f"Core 审计扫描路径为空或过少：{paths}"
    return sorted(paths)


def _audit_callback_hits() -> set[tuple[str, str]]:
    """审计回调是 ``GraphService`` 的私有状态：定义、``self.audit`` 或 ``audit=``
    都算残留——但只在 **Core** 模块里是残留。开源外围的 ``changes`` 审计是
    spec §4.3.4 明确保留的能力，不在守卫范围内（见 :func:`_audit_guard_sources`）。
    """
    hits: set[tuple[str, str]] = set()
    for path in _audit_guard_sources():
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) \
                    and node.name == "_audit":
                hits.add((path.as_posix(), "def _audit"))
            elif isinstance(node, ast.Attribute) and node.attr in {"audit", "_audit"} \
                    and isinstance(node.value, ast.Name) and node.value.id == "self":
                hits.add((path.as_posix(), f"self.{node.attr}"))
            elif isinstance(node, ast.Call) \
                    and any(keyword.arg == "audit" for keyword in node.keywords):
                hits.add((path.as_posix(), "audit= keyword"))
    return hits


def test_removed_dead_symbols_never_reappear():
    assert _dead_symbol_hits() == set(), "已删除的死函数仍被定义/导入/调用"
    assert _audit_callback_hits() == set(), "已删除的审计回调仍在源码中"
    # 守卫自检：同一 AST 规则必须能识别被删除的形态，否则守卫形同虚设。
    probe = ast.parse(
        "def _unavailable(exc):\n"
        "    return exc\n"
        "def _audit(self, action):\n"
        "    self.audit(action)\n"
        "GraphService(trees, publisher, audit=callback)\n")
    names = {
        node.name for node in ast.walk(probe)
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))}
    assert "_unavailable" in names and "_audit" in names
    assert any(
        isinstance(node, ast.Call)
        and any(keyword.arg == "audit" for keyword in node.keywords)
        for node in ast.walk(probe))


def test_core_assembly_has_no_breaker_and_graph_service_takes_no_audit(tmp_path):
    from router.control.graphs import GraphService
    from router.routing.scheduler import LoadBalancer
    from tests.routing_fixtures import core_app

    kernel = core_app(tmp_path)
    assert not hasattr(kernel.state, "breaker")
    assert isinstance(kernel.state.balancer, LoadBalancer)
    assert not hasattr(kernel.state.balancer, "breaker")
    parameters = inspect.signature(LoadBalancer).parameters
    assert list(parameters) == []
    assert list(inspect.signature(GraphService).parameters) == ["trees", "publisher"]
    # 发布器自己持有当前路由集：装配不再写一份独立的 app.state.snapshot_set。
    assert not hasattr(kernel.state, "snapshot_set")
    assert kernel.state.publisher.current is not None


# --------------------------------------------------------------------------- #
# Task 4：发布器 / 重载器移出 routing 领域层
# --------------------------------------------------------------------------- #

#: routing 领域层只做纯快照与路由集装配；启用图构建、仓储加载、发布与重载
#: 属于控制层。反向依赖会把领域值对象拉回进程装配与文件存储。
FORBIDDEN_ROUTING_IMPORTS = ("router.control", "router.store")


def _routing_domain_offenders() -> list[str]:
    """递归扫描 ``router/routing/``（含 ``graph/`` 子包）里的越界导入。"""
    paths = sorted(Path("router/routing").rglob("*.py"))
    # 守卫不能因为 cwd 不对而空转：路径集合必须真的存在。
    assert len(paths) > 10, f"routing 扫描路径为空或过少：{paths}"
    offenders: list[str] = []
    for path in paths:
        package = ".".join(path.parent.parts)
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for module in sorted(_imported_modules(tree, package=package)):
            if any(module == forbidden or module.startswith(forbidden + ".")
                   for forbidden in FORBIDDEN_ROUTING_IMPORTS):
                offenders.append(f"{path.as_posix()}: {module}")
    return offenders


def test_routing_domain_never_imports_control_or_store():
    offenders = _routing_domain_offenders()
    assert offenders == [], (
        "routing 领域层不得依赖控制层/存储层，发布器属于 control："
        + ", ".join(offenders))
    # 守卫自检：``graph/`` 子包里的相对导入必须解析成绝对名后才能命中规则
    # （``from ...control.reloader import ...`` 在 router.routing.graph 下）。
    probe = _imported_modules(
        ast.parse("from ...control.reloader import GraphReloadWorker\n"
                  "from ...store.routing_trees import RoutingTreeRepo"),
        package="router.routing.graph")
    assert "router.control.reloader" in probe
    assert "router.store.routing_trees" in probe


def test_publisher_and_reloader_take_no_app():
    from router.control.publishing import SnapshotPublisher
    from router.control.reloader import GraphReloadWorker

    publisher = inspect.signature(SnapshotPublisher).parameters
    assert list(publisher) == ["trees", "jev_key_for", "jev_catalog"]
    assert "app" not in publisher
    assert publisher["trees"].kind is inspect.Parameter.POSITIONAL_OR_KEYWORD
    assert publisher["jev_key_for"].kind is inspect.Parameter.KEYWORD_ONLY
    assert publisher["jev_key_for"].default is inspect.Parameter.empty
    assert publisher["jev_catalog"].kind is inspect.Parameter.KEYWORD_ONLY
    assert publisher["jev_catalog"].default is None

    worker = inspect.signature(GraphReloadWorker).parameters
    assert list(worker) == ["publisher", "poll_seconds"]
    assert "app" not in worker
    assert worker["poll_seconds"].default == 2.0


def test_routing_snapshot_never_reexports_publishing_symbols():
    """迁移后不得留兼容 re-export，也不得在 routing 里保留重载器模块。"""
    import router.routing.snapshot as snapshot_module

    for symbol in (
        "SnapshotPublisher",
        "PreparedRouteSet",
        "build_snapshot_for_tree",
        "build_snapshot_set_for_trees",
        "load_snapshot_set",
        "invalid_route_set_error",
        "combined_route_fingerprint",
    ):
        assert not hasattr(snapshot_module, symbol), symbol
    assert not Path("router/routing/reloader.py").exists()


def test_graph_error_mapping_core_isolation_and_peripheral_catalog_sync(tmp_path):
    import router.core_client as core_client_module

    from router.api.app import create_app
    from router.control.errors import (
        AlreadyExists,
        DefaultGraphRequired,
        MissingError,
        ValidationFailed,
    )
    from router.control.impacts import ReferencedByError
    from router.decision_log_store import DecisionLogStoreUnavailable
    from router.store.routing_trees import (
        GraphAlreadyExistsError,
        GraphConflictError,
        GraphReadOnlyError,
        GraphStorageError,
    )
    from tests.routing_fixtures import core_app, test_settings

    graph_errors = (
        GraphConflictError, GraphAlreadyExistsError, GraphReadOnlyError,
        GraphStorageError, ValidationFailed, MissingError, AlreadyExists,
        DefaultGraphRequired,
    )
    peripheral = create_app(test_settings(tmp_path))
    # 开源保留（spec §4.3.4/§8）：外围目录同步（routes_models/users/time 经
    # RemoteCatalogSyncService + graph-batches 补偿）会在本地抛出这些错误，app 级
    # 处理器把它们映射成结构化 409/422/503，绝不折叠成 500。企业版「外围只原样
    # 转发、不注册任何图异常处理器」的产品裁剪没有导入。GraphReadOnlyError 是内核
    # 独有的只读守卫，外围不注册。
    catalog_sync_errors = (
        GraphConflictError, GraphAlreadyExistsError, GraphStorageError,
        ValidationFailed, MissingError, AlreadyExists, DefaultGraphRequired,
    )
    assert all(exc in peripheral.exception_handlers
               for exc in catalog_sync_errors)
    assert GraphReadOnlyError not in peripheral.exception_handlers
    assert ReferencedByError in peripheral.exception_handlers
    # CoreGraphError 是开源保留符号（§5.2：core_client 为 /graph-batches 保留
    # list_graphs/replace_graph_batch + CoreGraphError），不再是「已删除」守卫的
    # 对象；周边 Core 隔离断言（下方内核独占图错误映射）原样保留。
    assert hasattr(core_client_module, "CoreGraphError")
    assert DecisionLogStoreUnavailable in peripheral.exception_handlers
    # 真正的 Core 隔离点：内核仍然独占图错误映射——每一个图错误都有内核处理器，
    # 内核内部 API 永远返回结构化 graph_* 码。
    kernel = core_app(tmp_path)
    assert [exc.__name__ for exc in graph_errors
            if exc not in kernel.exception_handlers] == []
