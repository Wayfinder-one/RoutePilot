"""启用图快照的构建、加载与发布。

本模块位于控制层：它负责把仓储里的启用图装配成路由快照（含启用校验、拓扑
编译与 JEV Key 解析）、维护组合发布指纹并持有「当前已发布路由集」。``routing``
领域层只保留纯快照值与路由集装配，不再反向依赖本层。
"""
from __future__ import annotations

import hashlib
import threading
from collections.abc import Iterable
from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import datetime, timezone

from router.control.runtime import (
    enable_context_for_runtime,
    snapshot_parts,
)
from router.routing.graph.compiled import compile_graph
from router.routing.graph.model import canonical_json
from router.routing.graph.validate import validate_graph_for_enable
from router.routing.route_set import RouteSetInvariantError
from router.routing.snapshot import (
    RoutingSnapshot,
    RoutingSnapshotSet,
    assemble_snapshot_set,
    build_snapshot,
)
from router.routing.tree import RoutingTree
from router.store.routing_trees import (
    GraphChangedDuringLoad,
    GraphStorageError,
    RoutingTreeRepo,
)


def build_snapshot_for_tree(
        tree: RoutingTree | None, *, jev_key_for=None) -> RoutingSnapshot:
    """单图运行快照：唯一来源是画布内嵌运行配置 + 托管服务目录里的 Key。

    - ``tree is None``：空 Auto 快照（没有启用图时没有隐式数据库装配）。
    - ``tree is not None``：先按图内 ``jev.id`` 解析一次 Key，用「Key 是否可用」
      做启用校验 → 编译 → 装配快照。``jev_key_for`` 是唯一凭据来源（由调用方
      注入的解析器），装配不打开 SQLite、也不读取环境变量。

    Key 只解析一次：校验用的可用性与 ``JevSettings.api_key`` 必须是同一份解析
    结果，绝不为同一服务重复调用 token-factory。
    """
    if tree is None:
        return build_snapshot(
            tree=None,
            backends={},
            time_periods=[],
            jev=None,
            capabilities={},
        )
    service = tree.runtime.jev
    key = jev_key_for(service) if service is not None and callable(jev_key_for) else ""
    issues = validate_graph_for_enable(
        tree,
        enable_context_for_runtime(
            tree.runtime, jev_key_available=(service is None or bool(key))),
    )
    if issues:
        codes = ",".join(sorted({issue.code for issue in issues}))
        raise GraphStorageError(f"invalid enabled graph: {codes}")
    # 只有通过启用校验的图才编译静态拓扑；重复 id / 未知端口已在上述校验中拒绝。
    compiled = compile_graph(tree.root)
    return build_snapshot(
        tree=tree,
        **snapshot_parts(tree.runtime, jev_key_for=lambda _service: key),
        compiled=compiled,
    )


def build_snapshot_set_for_trees(
        trees: Iterable[RoutingTree], fingerprint: str, *,
        jev_key_for=None) -> RoutingSnapshotSet:
    """对每份启用图执行启用校验/编译/装配，再装配成路由集。"""
    return assemble_snapshot_set(
        [build_snapshot_for_tree(tree, jev_key_for=jev_key_for) for tree in trees],
        fingerprint)


def invalid_route_set_error(exc: RouteSetInvariantError) -> GraphStorageError:
    """装配边界的统一错误映射：路由集不变量损坏 → 存储错误（HTTP 503）。

    ``assemble_snapshot_set()`` 是纯函数，继续抛 ``RouteSetInvariantError``；
    凡是在加载/发布边界把磁盘或候选树交给它（或直接索引启用集合）的地方都经
    这里转换，避免损坏的 standalone JSON 把管理写路径打成 500。
    """
    return GraphStorageError(f"invalid route set: {exc.code}")


def combined_route_fingerprint(graph_fingerprint: str,
                               catalog_revision: str) -> str:
    """组合发布指纹：图路由集 + JEV 服务目录。

    只改 Key（``token_id``）时图字节与 ``tree_revision`` 都不变，但目录 revision
    会变；把两者一起哈希，发布器才会重建受影响快照。
    """
    content = canonical_json({
        "graphs": graph_fingerprint,
        "jev_catalog": catalog_revision,
    })
    return hashlib.sha256(content.encode("utf-8")).hexdigest()


def load_snapshot_set(
        repo: RoutingTreeRepo, *, jev_key_for=None,
        fingerprint: str) -> RoutingSnapshotSet:
    """从磁盘扫描结果构造完整启用路由集。

    ``fingerprint`` 是调用方按 :func:`combined_route_fingerprint` 算好的组合
    指纹（图 + JEV 目录）：本函数绝不退回 graph-only 指纹，否则 Key-only 变更
    会被当成「没有变化」。集合不变量（恰好一张默认图、主 KEY 唯一）在装配边界
    转成 ``GraphStorageError``：发布器保留旧路由集并报告 ``stale``，而不是把
    损坏文件打成 500。装配不打开 SQLite：``jev_key_for`` 由调用方显式传入。
    """
    try:
        return build_snapshot_set_for_trees(
            repo.enabled(), fingerprint, jev_key_for=jev_key_for)
    except RouteSetInvariantError as exc:
        raise invalid_route_set_error(exc) from exc


@dataclass(frozen=True)
class PreparedRouteSet:
    """待发布的路由集及其指纹（COMMIT 前复核用）。"""

    snapshot_set: RoutingSnapshotSet
    fingerprint: str


class SnapshotPublisher:
    """启用路由集的唯一发布器：图路由集 + JEV 服务目录的组合指纹。

    ``current`` 是发布器自己持有的当前路由集：**生产写入点只有** ``publish()``，
    决策端点、图管理 revision 与 JEV 服务都只从这里读取。测试可以就地注入快照，
    但那样 ``_fingerprint`` / ``loaded_at`` / ``last_load_error`` 仍描述上一次真正
    发布的集合，``status()`` 的两个 revision 字段会不一致——不要把注入当发布。

    ``jev_catalog`` 为 ``None`` 时目录 revision 按空串参与哈希（只出现在不装
    目录的单元测试里）；生产进程始终注入 ``JevServiceCatalogRepo``，因此只改
    Key 也会改变发布指纹并触发快照重建。``jev_key_for`` 是快照构建唯一的 JEV
    凭据来源，由装配方显式注入。
    """

    def __init__(self, trees: RoutingTreeRepo, *, jev_key_for,
                 jev_catalog=None):
        self.trees = trees
        self.jev_key_for = jev_key_for
        self.jev_catalog = jev_catalog
        self.current: RoutingSnapshotSet | None = None
        self._lock = threading.RLock()
        self._fingerprint: str | None = None
        self._loaded_at = ""
        self._last_error = ""

    def catalog_revision(self) -> str:
        if self.jev_catalog is None:
            return ""
        return self.jev_catalog.revision()

    def route_fingerprint(self) -> str:
        """组合发布指纹（图 + 目录）；所有 prepare/refresh 判断只认这一份。"""
        return combined_route_fingerprint(
            self.trees.route_fingerprint(), self.catalog_revision())

    def record_error(self, exc: BaseException) -> None:
        """记录最近一次加载错误（``status()["stale"]`` 的唯一来源）。

        启动期与后台重载失败都走这里：已发布快照继续服务，``/readyz`` 在从未
        成功发布过时返回 503。
        """
        self._last_error = str(exc)

    @contextmanager
    def locked(self):
        with self._lock:
            yield self

    def prepare(self, trees: Iterable[RoutingTree],
                fingerprint: str) -> PreparedRouteSet:
        """装配候选路由集；不变量损坏在装配边界转成 ``GraphStorageError``。

        候选树可能来自手装的 standalone JSON（如启用图但没有默认图），
        与 ``load_snapshot_set()`` 一样走存储错误（503），而不是把
        GraphService 的写路径打成 500。不打开任何存储：JEV Key 只来自
        构造时注入的 ``jev_key_for``。
        """
        try:
            snapshot_set = build_snapshot_set_for_trees(
                trees, fingerprint, jev_key_for=self.jev_key_for)
        except RouteSetInvariantError as exc:
            raise invalid_route_set_error(exc) from exc
        return PreparedRouteSet(snapshot_set, fingerprint)

    def publish(self, prepared: PreparedRouteSet) -> RoutingSnapshotSet:
        with self._lock:
            snapshot_set = prepared.snapshot_set
            if snapshot_set.fingerprint != prepared.fingerprint:
                # GraphService 的候选路由集在写盘前只能带占位指纹；发布是唯一
                # 确定「发布时指纹」的点，必须把它盖到集合上，发布状态里的
                # 集合指纹才与 ``status()["route_fingerprint"]`` 一致。
                snapshot_set = replace(snapshot_set, fingerprint=prepared.fingerprint)
            self.current = snapshot_set
            self._fingerprint = prepared.fingerprint
            self._loaded_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
            self._last_error = ""
            return snapshot_set

    def refresh(self) -> RoutingSnapshotSet:
        with self._lock:
            try:
                fingerprint = self.route_fingerprint()
                route_set = load_snapshot_set(
                    self.trees, jev_key_for=self.jev_key_for,
                    fingerprint=fingerprint)
                if self.route_fingerprint() != fingerprint:
                    raise GraphChangedDuringLoad(
                        "catalog or graphs changed while building snapshot")
                return self.publish(PreparedRouteSet(route_set, fingerprint))
            except Exception as exc:
                self.record_error(exc)
                raise

    def refresh_if_changed(self) -> RoutingSnapshotSet | None:
        with self._lock:
            try:
                if self._fingerprint is not None \
                        and self.route_fingerprint() == self._fingerprint:
                    # 文件恢复成最后成功内容时，指纹不变，也必须清除旧读取错误。
                    self._last_error = ""
                    return self.current
                return self.refresh()
            except Exception as exc:
                self.record_error(exc)
                raise

    def status(self) -> dict:
        route_set = self.current
        return {
            "ready": route_set is not None,
            "stale": bool(self._last_error),
            "default_tree_id": route_set.default_tree_id if route_set is not None else None,
            "enabled_tree_ids": sorted(route_set.snapshots) if route_set is not None else [],
            "snapshot_revision": route_set.snapshot_revision if route_set is not None else "",
            "route_fingerprint": self._fingerprint or "",
            "loaded_at": self._loaded_at,
            "last_load_error": self._last_error,
        }
