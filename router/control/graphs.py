"""决策组（graph）写用例：CRUD、主 KEY 绑定与多图生命周期。

v7 文档自带 ``enabled`` / ``default`` / ``root_token_id``，仓储只按文件内容扫描：
本服务是生命周期的唯一写入方。

- `create`：强制 ``enabled=False, default=False``（生命周期是服务端状态）→
  草稿校验（`draft_issues`）→ 文档写入；不发布快照。
- `copy`：源图与候选副本都使用 `draft_issues`；副本强制关闭、``root_token_id=0``、
  所有 target/runtime 模型为空；锁内一次 ``create``，不发布、不改源图。
- `update`：锁内按 root 优先合并已存 envelope → 主 KEY 补丁 → 停用图使用
  `draft_issues`；已启用图使用完整 `tree_issues`，并经
  ``_commit_enabled_changes()`` 校验和发布整个启用集合；纯草稿更新只写文件、
  不发布。
- `enable`：第一张启用图自动成为默认图，后续启用只设 ``enabled=True``；
  已启用图是 200 无操作（不写盘）。候选路由集在写盘前校验（主 KEY 冲突/默认图
  缺失都不落盘）。
- `disable`：已停用图是 200 无操作；默认图之外仍有启用图时抛
  ``DefaultGraphRequired``（409）；否则写 ``enabled=False, default=False``
  并发布剩余（可能为空）路由集。
- `set_default`：目标设 ``enabled=True, default=True``，旧默认图保持启用但改为
  非默认，同一批次原子提交。
- `set_root_token`：复用普通更新路径，只提交 ``root_token_id`` 补丁。
- `delete`：只允许删除 ``enabled=False && default=False`` 的组；启用/默认组抛
  ``TreeDeleteNotAllowed``（路由层映射结构化 409），基线哈希不匹配抛
  ``GraphConflictError``；只删文件，不发布路由集。
- `description`：展示元数据，参与文档字节/``document_sha256``，但
  ``tree_behavior_dict``/``tree_revision`` 不含它。

所有启用集合写入共用一个助手 ``_commit_enabled_changes()``：校验写入树的启用级
问题 → ``route_set_indices(candidate_enabled)``（主 KEY 冲突/默认图缺失绝不落盘）→
``stage_updates`` 只暂存实际写盘的图 → 交给共享的
:class:`~router.control.route_set_commit.RouteSetCommitter`（提交 → 候选快照
装配 → 指纹复核 → 发布；失败整批回滚并抛出）。这里只保留图领域的策略：提交
协议本身不判断「哪些失败可以保留」——图从不保留失败写入。

发布是纯内存替换（`SnapshotPublisher.publish`），绝不改文件或数据库；
服务抛出的异常由 API 层映射（ValidationFailed→422、GraphConflictError→409、
MissingError→404、DefaultGraphRequired→409、GraphReadOnlyError/GraphStorageError→503）。
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from dataclasses import replace as dataclass_replace

from router.control.errors import (
    AlreadyExists,
    DefaultGraphRequired,
    MissingError,
    ValidationFailed,
)
from router.control.route_set_commit import RouteSetCommitter
from router.control.validation import draft_issues, tree_issues
from router.routing.graph.validate import Issue
from router.routing.route_set import RouteSetInvariantError, route_set_indices
from router.routing.graph.model import canvas_to_dict, graph_to_dict
from router.routing.runtime import RUNTIME_FIELDS, runtime_to_dict
from router.routing.tree import RoutingTree, tree_from_dict
from router.store.routing_trees import (
    GraphAlreadyExistsError,
    GraphConflictError,
    RoutingTreeRepo,
)

_SHA256_RE = re.compile(r"[0-9a-f]{64}")


class _Unset:
    """「字段缺失」哨兵：必须与显式 null（``None``）区分。"""

    __slots__ = ()

    def __repr__(self) -> str:
        return "UNSET"


UNSET = _Unset()


class TreeDeleteNotAllowed(Exception):
    """已启用/默认决策组禁止删除；API 路由层映射为结构化 409。

    生命周期是服务端状态：``default`` 一定 ``enabled``，判断顺序固定为
    default → enabled，保证客户端拿到的 ``reason`` 稳定（"default" | "enabled"）。
    """

    def __init__(self, tree_id: str, reason: str):
        super().__init__(f"tree {tree_id} cannot be deleted: {reason}")
        self.tree_id = tree_id
        self.reason = reason


def graph_parse_failed(exc: Exception) -> list[Issue]:
    return [Issue("graph_parse_error", params={"detail": str(exc)})]


def _route_set_issue(exc: RouteSetInvariantError) -> Issue:
    """路由集不变量错误 → 422 Issue。

    ``root_token_conflict`` 携带 root 与涉事图 id；``root_token_id_required``
    只携带图 id（没有具体令牌可指）；``no_default_tree`` 携带默认图候选。
    """
    if exc.code == "root_token_id_required":
        return Issue(exc.code, params={"tree_ids": list(exc.tree_ids)})
    return Issue(exc.code, params={
        "root_token_id": exc.root_token_id,
        "tree_ids": list(exc.tree_ids),
    })


@dataclass(frozen=True)
class GraphPatch:
    """PUT /admin/trees/{id} 的显式载荷。

    字段缺失（``UNSET``）= 继承已存值（spec §2.8 合并）；显式 null（``None``）
    原样交给 ``tree_from_dict``，沿用 dict 载荷语义：root/timezone 解析
    失败 → 422 Issue，sticky → 默认粘性配置。name 的显式 null 由路由折算成 ""
    （清空名称）。

    四个扁平运行字段同样是补丁字段：缺失继承已存画布的运行配置，显式值覆盖。
    不存在任何运行配置控制字段或「按数据库物化」中间契约。

    ``description`` 是展示元数据补丁：缺失继承已存描述，显式值覆盖；它参与
    ``document_sha256`` 但不进入 ``tree_revision``。

    ``root_token_id`` 是普通保存可写的第三个字段（与 ``PUT /root-token`` 共用
    同一条合并/校验/发布路径）；``enabled/default`` 是服务端生命周期，只能通过
    专用启停/默认图端点写入，``_envelope()`` 永远从已存文档继承。

    原始 API 的扁平 PATCH 中，若 ``jev`` 改为不同的非空服务 ID，必须在同一请求
    显式携带对应的 ``jev_window``；服务端拒绝继承旧服务窗口。相同服务 ID 的
    非窗口字段更新可以继承窗口，``jev: null`` 由图校验决定。主站画布/检查器
    与目录确认同步始终把服务快照和窗口成对替换。
    """

    name: str | None | _Unset = UNSET
    #: 展示元数据；缺失继承已存描述，显式值覆盖（``null`` 由路由层归一为 ""）。
    description: str | _Unset = UNSET
    root: dict | None | _Unset = UNSET
    canvas: dict | None | _Unset = UNSET
    sticky: dict | None | _Unset = UNSET
    timezone: str | None | _Unset = UNSET
    root_token_id: int | None | _Unset = UNSET
    backends: dict | None | _Unset = UNSET
    jev: dict | None | _Unset = UNSET
    jev_window: dict | None | _Unset = UNSET
    time_periods: list | None | _Unset = UNSET


def _copy_as_draft(source: RoutingTree, new_id: str, new_name: str) -> RoutingTree:
    """构造待配置副本；所有序列化投影都生成新对象，不修改 source。"""
    root = graph_to_dict(source.root)
    for node in root["nodes"]:
        if node["type"] == "target":
            node["models"] = []
    runtime = runtime_to_dict(source.runtime)
    runtime["backends"]["models"] = []
    return tree_from_dict({
        "id": new_id,
        "name": new_name,
        "description": source.description,
        "enabled": False,
        "default": False,
        "root_token_id": 0,
        "timezone": source.timezone,
        "sticky": {
            "enabled": source.sticky.enabled,
            "ttl_seconds": source.sticky.ttl_seconds,
        },
        "root": root,
        "canvas": canvas_to_dict(source.root),
        **runtime,
    })


class GraphService:
    def __init__(self, trees: RoutingTreeRepo, publisher):
        self.trees = trees
        self.publisher = publisher
        self.committer = RouteSetCommitter(publisher)

    # ── CRUD ────────────────────────────────────────────────────────────
    def create(self, tree: RoutingTree) -> RoutingTree:
        # 生命周期是服务端状态：新建图一律关闭、非默认（仓储只按给定文档落盘）。
        tree = dataclass_replace(tree, enabled=False, default=False)
        # 新建即停用草稿：与复制、停用图普通保存共用 draft_issues；
        # 空 target 可以落盘，完整 target/root 校验由启用门执行。
        issues = draft_issues(tree)
        if issues:
            raise ValidationFailed(issues)
        with self.publisher.locked():
            try:
                created = self.trees.create(tree)
            except GraphAlreadyExistsError:
                raise AlreadyExists(f"tree {tree.id} already exists") from None
        return created

    def update(self, tree_id: str, patch: GraphPatch,
               *, base_document_sha256) -> RoutingTree:
        """普通保存：合并 envelope 后写盘；只有启用图更新才重算并发布路由集。

        生命周期字段只能由 ``_envelope()`` 从已存文档继承，普通保存永远不能写
        ``enabled/default``。校验按**已存生命周期**分档：停用图使用
        ``draft_issues``（允许空 target/未绑 KEY，只写文件、不发布）；已启用图
        使用完整 ``tree_issues`` 并走启用集合提交助手：主 KEY 冲突/默认图缺失
        在写盘前拒绝。
        """
        with self.publisher.locked():
            current = self.trees.get(tree_id)
            if current is None:
                raise MissingError(f"unknown tree {tree_id}")
            tree = self._envelope(current, patch)
            if not isinstance(base_document_sha256, str) \
                    or not _SHA256_RE.fullmatch(base_document_sha256):
                raise GraphConflictError(current.document_sha256)
            issues = tree_issues(tree) if current.enabled else draft_issues(tree)
            if issues:
                raise ValidationFailed(issues)
            if not current.enabled:
                return self.trees.update(
                    tree, base_document_sha256=base_document_sha256)
            candidate_enabled = [
                tree if item.id == tree_id else item
                for item in self.trees.enabled()]
            self._commit_enabled_changes(
                # 客户端基线哈希交给 stage_updates 复核：过期即 409 graph_conflict，
                # 文件字节保持不变（草稿路径走 repo.update 的同一套基线检查）。
                [(tree, base_document_sha256)],
                candidate_enabled=candidate_enabled,
            )
            return self.trees.get(tree_id)

    def copy(self, tree_id: str, new_id: str, new_name: str) -> RoutingTree:
        """创建停用、未绑 KEY、空模型的副本；不发布快照或修改源图。"""
        with self.publisher.locked():
            source = self.trees.get(tree_id)
            if source is None:
                raise MissingError(f"unknown tree {tree_id}")
            issues = draft_issues(source)
            if issues:
                raise ValidationFailed(issues)
            candidate = _copy_as_draft(source, new_id, new_name)
            issues = draft_issues(candidate)
            if issues:
                raise ValidationFailed(issues)
            try:
                copied = self.trees.create(candidate)
            except GraphAlreadyExistsError:
                raise AlreadyExists(f"tree {new_id} already exists") from None
        return copied

    # ── 多图生命周期：独立启停、默认图事务 ─────────────────────────────
    def delete(self, tree_id: str, *, base_document_sha256) -> None:
        """删除一张停用且非默认的图；不触发启用路由集发布。

        只有 ``enabled=False && default=False`` 的组可删除（``default`` 必
        ``enabled``，因此先判默认再判启用）。基线哈希在仓储锁内复核：
        文件已变/哈希非法 → ``GraphConflictError(actual)``（409 graph_conflict）；
        组不存在（含并发删除后的重复删除）→ ``MissingError``（404）。
        """
        with self.publisher.locked():
            current = self.trees.get(tree_id)
            if current is None:
                raise MissingError(f"unknown tree {tree_id}")
            if current.default:
                raise TreeDeleteNotAllowed(tree_id, "default")
            if current.enabled:
                raise TreeDeleteNotAllowed(tree_id, "enabled")
            try:
                self.trees.delete(
                    tree_id, base_document_sha256=base_document_sha256)
            except FileNotFoundError:
                raise MissingError(f"unknown tree {tree_id}") from None

    def enable(self, tree_id: str, *, base_document_sha256) -> None:
        """只启用目标图，不影响其它启用图；第一张启用图同时成为默认图。

        已启用图是幂等的 200 无操作（不写盘、不发布）。启用校验与候选路由集
        （主 KEY 唯一/默认图唯一）都在 ``stage_updates()`` 之前完成，冲突绝不落盘。
        """
        with self.publisher.locked():
            tree = self.trees.get(tree_id)
            if tree is None:
                raise MissingError(f"unknown tree {tree_id}")
            self._require_lifecycle_baseline(tree, base_document_sha256)
            if tree.enabled:
                return
            issues = tree_issues(tree)
            if issues:
                raise ValidationFailed(issues)
            enabled = self.trees.enabled()
            updated = dataclass_replace(tree, enabled=True, default=not enabled)
            self._commit_enabled_changes(
                [(updated, tree.document_sha256)],
                candidate_enabled=[updated, *enabled],
            )

    def disable(self, tree_id: str) -> None:
        """只停用目标图；已停用图是幂等的 200 无操作。

        默认图之外仍有启用图时禁止直接停用（必须先 ``set_default`` 切换），
        服务抛 ``DefaultGraphRequired``（API 映射 409）；停用最后一张启用图后
        发布空路由集（合法：``/readyz`` 保持 ready，公开 ``/v1`` 返回 503
        ``no_active_tree``）。
        """
        with self.publisher.locked():
            tree = self.trees.get(tree_id)
            if tree is None:
                raise MissingError(f"unknown tree {tree_id}")
            if not tree.enabled:
                return
            enabled = self.trees.enabled()
            remaining = [item for item in enabled if item.id != tree_id]
            if tree.default and remaining:
                raise DefaultGraphRequired(tree_id)
            disabled = dataclass_replace(tree, enabled=False, default=False)
            self._commit_enabled_changes(
                [(disabled, tree.document_sha256)],
                candidate_enabled=remaining,
            )

    def set_default(self, tree_id: str, *, base_document_sha256) -> None:
        """把目标图设为默认并启用；旧默认图保持启用但改为非默认（原子批次）。

        已是默认图时幂等 200（不写盘、不发布）。新旧两份文档在同一个
        ``stage_updates`` 批次里提交，失败时整批回滚。
        """
        with self.publisher.locked():
            tree = self.trees.get(tree_id)
            if tree is None:
                raise MissingError(f"unknown tree {tree_id}")
            self._require_lifecycle_baseline(tree, base_document_sha256)
            if tree.default:
                return
            enabled = self.trees.enabled()
            previous_defaults = [
                item for item in enabled if item.default and item.id != tree_id]
            updated = dataclass_replace(tree, enabled=True, default=True)
            writes = [(updated, tree.document_sha256)]
            for old in previous_defaults:
                writes.append((
                    dataclass_replace(old, enabled=True, default=False),
                    old.document_sha256,
                ))
            candidate_enabled = [
                dataclass_replace(item, enabled=True, default=False)
                for item in enabled if item.id != tree_id
            ]
            candidate_enabled.append(updated)
            self._commit_enabled_changes(
                writes,
                candidate_enabled=candidate_enabled,
            )

    def set_root_token(self, tree_id: str, root_token_id,
                       *, base_document_sha256) -> RoutingTree:
        """主 KEY 绑定设置：复用普通保存路径，只提交 ``root_token_id`` 补丁。

        与 ``update()`` 完全共享校验/写入/发布；生命周期字段永不通过该路径写入。
        """
        return self.update(
            tree_id,
            GraphPatch(root_token_id=root_token_id),
            base_document_sha256=base_document_sha256,
        )

    # ── 内部 ────────────────────────────────────────────────────────────
    @staticmethod
    def _require_lifecycle_baseline(tree: RoutingTree, base_document_sha256) -> None:
        if not isinstance(base_document_sha256, str) \
                or not _SHA256_RE.fullmatch(base_document_sha256) \
                or base_document_sha256 != tree.document_sha256:
            raise GraphConflictError(tree.document_sha256)

    def _commit_enabled_changes(self, writes, *, candidate_enabled):
        """启用集合写入的唯一提交点：领域校验 → 暂存 → 共享提交协议。

        ``writes`` 只含实际写盘的图（目标树, 当前文档哈希）；``candidate_enabled``
        是变更后的完整启用集合，用于写盘前校验路由集不变量。任何校验失败都在
        ``stage_updates()`` 之前抛出，磁盘与已发布快照保持原样。之后的提交/装配/
        指纹/发布/回滚全部交给 :class:`RouteSetCommitter`（不注入拒绝谓词，发布
        失败一律回滚）：候选快照不可构建或指纹变化都整批回滚，绝不发布半份路由集。
        """
        with self.publisher.locked():
            for tree, _expected_sha in writes:
                issues = tree_issues(tree)
                if issues:
                    raise ValidationFailed(issues)
            try:
                route_set_indices(candidate_enabled)
            except RouteSetInvariantError as exc:
                raise ValidationFailed([_route_set_issue(exc)]) from exc
            batch = self.trees.stage_updates(writes)
            return self.committer.commit(batch)

    @staticmethod
    def _envelope(current: RoutingTree, patch: GraphPatch) -> RoutingTree:
        """enabled/default 是外部状态：持久化 envelope 与已存画布一致（启停走专用端点）。

        patch 缺失（``UNSET``）的字段继承 current；显式 null 原样交给
        ``tree_from_dict``，按字段契约解析。
        四个运行字段同样按补丁合并：缺失 = 继承已存画布运行配置，显式值 = 覆盖
        （显式 null 交给解析器按字段语义拒绝）。
        """
        if patch.canvas is UNSET:
            canvas = None if patch.root is not UNSET else canvas_to_dict(current.root)
        else:
            canvas = patch.canvas
        stored_runtime = runtime_to_dict(current.runtime)
        payload = {
            "id": current.id,
            "name": current.name if patch.name is UNSET else patch.name,
            "description": (current.description if patch.description is UNSET
                            else patch.description),
            "enabled": current.enabled,
            "default": current.default,
            "root_token_id": (current.root_token_id
                              if patch.root_token_id is UNSET
                              else patch.root_token_id),
            "root": graph_to_dict(current.root) if patch.root is UNSET else patch.root,
            "canvas": canvas,
            "sticky": ({"enabled": current.sticky.enabled,
                        "ttl_seconds": current.sticky.ttl_seconds}
                       if patch.sticky is UNSET else patch.sticky),
            "timezone": current.timezone if patch.timezone is UNSET else patch.timezone,
        }
        for field in RUNTIME_FIELDS:
            payload[field] = stored_runtime[field] if getattr(patch, field) is UNSET \
                else getattr(patch, field)
        if patch.jev_window is UNSET and isinstance(patch.jev, dict):
            new_service_id = patch.jev.get("id")
            current_service_id = (
                current.runtime.jev.id if current.runtime.jev is not None else None)
            if isinstance(new_service_id, str) and new_service_id \
                    and new_service_id != current_service_id:
                raise ValidationFailed(graph_parse_failed(ValueError(
                    "jev_window is required when changing JEV service id")))
        try:
            return tree_from_dict(payload)
        except ValueError as exc:
            raise ValidationFailed(graph_parse_failed(exc)) from exc
