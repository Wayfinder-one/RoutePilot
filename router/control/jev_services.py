"""托管 JEV 服务的写用例：CRUD、影响确认、引用图同步与发布事务（spec §6/§7）。

目录（``jev-services.json``）与所有引用它的决策图必须在**同一写者锁、同一文件
批次**里提交：先校验目录 revision、真实引用集与每张图的基线哈希，再暂存全部
目标文件，然后交给共享的 :class:`~router.control.route_set_commit.RouteSetCommitter`
（提交 → 装配候选快照 → 复核组合发布指纹 → 发布完整路由集）。

发布失败按 ``strict_publish`` 决定是否注入拒绝谓词（JEV 唯一的领域决定）：

* ``strict_publish=True``（会改写引用图字节的修改）→ 不注入谓词（默认）：整批
  回滚，旧目录 / 旧图 / 旧已发布快照保持不变，原异常照原样抛出；回滚后额外执行
  ``publisher.refresh()`` 重建旧快照（JEV 特有的恢复策略，失败只记录，不掩盖
  原异常）。
* ``strict_publish=False``（Key-only / 新增 / 删除，不改写任何图字节）→ 注入
  :func:`_route_set_rejection`：**提交成功后**的失败只有 4xx 类拒绝
  （``JevCatalogError``、``ValidationFailed``、``JevCredentialError(<500)``）
  允许保留已提交的目录写入、把异常记进发布器，并在成功响应里返回
  ``publish_error``；token-factory 5xx、其它内部异常、I/O 与发布指纹漂移仍整批
  回滚并抛原异常。

保留 4xx 的理由：这些写入不改图字节，回滚会让「空目录 + 多张引用图」永远补不齐
服务（每次创建都被另一张图的 ``unknown_jev_service`` 回滚）；失败信息通过
``publish_error`` / ``graph_status.last_load_error`` 暴露给运维。基础设施故障则
必须回滚，绝不落一个「已写盘但没凭据」的目录，也不把 5xx 伪装成成功。

**阶段边界**：``batch.commit()`` 阶段的失败不受 ``strict_publish`` 影响——提交可能
已经替换了批次里的部分文件，两条路径都回滚旧字节、丢弃暂存文件并抛出原异常。
谓词只裁决「提交已成功之后」的失败。

同步语义（A 语义）：

* 目录里除 ``token_id`` 之外的字段变化 → 改写**全部**引用图（启用图重新校验并
  进入候选路由集，停用图只落盘）；``updated_trees`` 列出实际改写的图。
* 只改 ``token_id``（Key-only）→ 不改任何图字节、不改 ``tree_revision``，但目录
  revision 变化会改变组合发布指纹，从而重建受影响快照。
* 有引用图的修改一律要求两阶段影响确认（哪怕最终只改 Key）：首次请求返回 409
  ``jev_impact_confirmation_required`` 与图和基线哈希，确认后重新计算真实引用集
  并核对浏览器提交的基线。
* 删除只允许零引用；被引用时 409 ``jev_service_referenced``，绝不自动清空图内
  JEV（那会让启用图静默失去决策服务）。
"""
from __future__ import annotations

import logging
from dataclasses import replace

from router.control.errors import ValidationFailed
from router.control.graphs import _route_set_issue
from router.control.route_set_commit import (
    PublishRejection,
    RouteSetCommitter,
)
from router.control.validation import tree_issues
from router.jev.catalog import JevServiceCatalog, ManagedJevService
from router.jev.token_factory import JevCredentialError
from router.routing.route_set import RouteSetInvariantError, route_set_indices
from router.routing.tree import RoutingTree
from router.store.jev_services import (
    JevCatalogConflict,
    JevServiceCatalogRepo,
    catalog_revision,
)
from router.store.routing_trees import RoutingTreeRepo

logger = logging.getLogger(__name__)

#: 目录变更字段的报告顺序（``token_id`` 在前：它是最常见的单独变更）。
CHANGED_FIELD_ORDER = (
    "token_id", "base_url", "model", "timeout_seconds",
    "state_template", "input_tokens", "context_tokens",
)

#: 需要同步进图的字段：``token_id`` 不在其中（它只属于目录）。
GRAPH_SYNC_FIELDS = tuple(
    field for field in CHANGED_FIELD_ORDER if field != "token_id")


class JevCatalogError(Exception):
    """目录写用例的稳定错误：``status_code`` + ``code``（+ 可选附加字段）。"""

    def __init__(self, status_code: int, code: str, **extra):
        super().__init__(code)
        self.status_code = int(status_code)
        self.code = code
        self.extra = extra

    def payload(self) -> dict:
        return {"code": self.code, **self.extra}


class JevImpactRequired(JevCatalogError):
    """修改被引用服务但未确认影响：409 + 当前目录 revision 与受影响图列表。"""

    def __init__(self, revision: str, service: ManagedJevService,
                 graphs: list[dict], changed_fields: list[str]):
        super().__init__(
            409, "jev_impact_confirmation_required",
            revision=revision,
            service=service.to_dict(),
            graphs=graphs,
            changed_fields=changed_fields,
        )
        self.revision = revision
        self.graphs = graphs
        self.changed_fields = changed_fields


class JevServiceReferenced(JevCatalogError):
    """服务仍被引用：409 + 引用图列表（不自动解除引用）。"""

    def __init__(self, service_id: str, graphs: list[dict]):
        super().__init__(
            409, "jev_service_referenced", service_id=service_id, graphs=graphs)
        self.graphs = graphs


def graph_summary(tree: RoutingTree) -> dict:
    """影响确认/删除保护共用的图描述（不含文档内容）。"""
    return {
        "id": tree.id,
        "name": tree.name,
        "enabled": bool(tree.enabled),
        "document_sha256": tree.document_sha256,
    }


def affected_trees(trees: RoutingTreeRepo, service_id: str) -> list[RoutingTree]:
    """全部引用某服务的图（按 id 排序；含停用图）。"""
    rows = [
        tree for tree in trees.list()
        if tree.runtime.jev is not None and tree.runtime.jev.id == service_id
    ]
    return sorted(rows, key=lambda tree: tree.id)


def apply_service(tree: RoutingTree, managed: ManagedJevService) -> RoutingTree:
    """把目录服务投影进画布运行配置（v7 快照 + 目录窗口）。"""
    runtime = replace(
        tree.runtime,
        jev=managed.graph_service(),
        jev_input_tokens=managed.input_tokens,
        jev_context_tokens=managed.context_tokens,
    )
    return replace(tree, runtime=runtime)


def changed_fields(before: ManagedJevService,
                   after: ManagedJevService) -> list[str]:
    return [field for field in CHANGED_FIELD_ORDER
            if getattr(before, field) != getattr(after, field)]


def graphs_changed(before: ManagedJevService,
                   after: ManagedJevService) -> bool:
    """除 ``token_id`` 外是否有需要同步进图的字段变化。"""
    return any(getattr(before, field) != getattr(after, field)
               for field in GRAPH_SYNC_FIELDS)


def validate_confirmation(revision: str, service: ManagedJevService,
                          affected: list[RoutingTree], confirmed: bool,
                          graph_base_documents: dict | None,
                          fields: list[str] | None = None) -> list[str]:
    """两阶段影响确认：未确认 → 409；基线不一致 → 409（不信任浏览器列表）。"""
    if not affected:
        return []
    expected = {item.id: item.document_sha256 for item in affected}
    if not confirmed:
        raise JevImpactRequired(
            revision=revision, service=service,
            graphs=[graph_summary(item) for item in affected],
            changed_fields=list(fields or []),
        )
    if not isinstance(graph_base_documents, dict) \
            or graph_base_documents != expected:
        # 浏览器提交的图列表/基线不可信：引用集或字节已变，要求刷新重试。
        raise JevCatalogError(409, "jev_catalog_conflict")
    return sorted(expected)


def validate_candidate_route_set(trees: list[RoutingTree]) -> None:
    """启用候选集的完整校验：逐图启用级 Issue + 路由集不变量。"""
    for tree in trees:
        issues = tree_issues(tree)
        if issues:
            raise ValidationFailed(issues)
    try:
        route_set_indices(trees)
    except RouteSetInvariantError as exc:
        raise ValidationFailed([_route_set_issue(exc)]) from exc


class JevCatalogService:
    """目录写用例：目录仓储 + 图仓储 + 发布器三者的唯一事务边界。"""

    def __init__(self, trees: RoutingTreeRepo, publisher,
                 catalog: JevServiceCatalogRepo):
        self.trees = trees
        self.publisher = publisher
        self.catalog = catalog
        self.committer = RouteSetCommitter(publisher)

    # ── 读 ──────────────────────────────────────────────────────────────
    def list(self) -> dict:
        """目录 + 每行的引用图数量（列表页据此展示与禁用删除，避免 N+1）。"""
        catalog = self.catalog.load()
        counts: dict[str, int] = {}
        for tree in self.trees.list():
            jev = tree.runtime.jev
            if jev is not None:
                counts[jev.id] = counts.get(jev.id, 0) + 1
        services = []
        for item in catalog.services:
            row = item.to_dict()
            row["referenced_trees"] = counts.get(item.id, 0)
            services.append(row)
        return {
            "services": services,
            "revision": catalog_revision(catalog),
        }

    def impact(self, service_id: str) -> dict:
        """影响预览：服务 + 全部引用图（不写任何文件）。"""
        catalog = self.catalog.load()
        service = catalog.get(service_id)
        if service is None:
            raise JevCatalogError(404, "unknown_jev_service", id=service_id)
        return {
            "service": service.to_dict(),
            "affected_trees": [graph_summary(item)
                               for item in affected_trees(self.trees, service_id)],
            "revision": catalog_revision(catalog),
        }

    # ── 写 ──────────────────────────────────────────────────────────────
    def create(self, service: ManagedJevService, base_revision: str) -> dict:
        with self.publisher.locked():
            catalog = self._load(base_revision)
            if catalog.get(service.id) is not None:
                raise JevCatalogError(
                    409, "jev_service_exists", id=service.id)
            candidate = catalog.upsert(service)
            result = self._commit(candidate, base_revision, writes=[],
                                  strict_publish=False)
            return {
                **result,
                "service": service.to_dict(),
                "affected_trees": [], "updated_trees": [],
            }

    def update(self, service_id: str, draft: ManagedJevService,
               base_revision: str, *, impact_confirmed: bool = False,
               graph_base_documents: dict | None = None) -> dict:
        with self.publisher.locked():
            catalog = self._load(base_revision)
            current = catalog.get(service_id)
            if current is None:
                raise JevCatalogError(404, "unknown_jev_service", id=service_id)
            if draft.id != service_id:
                raise JevCatalogError(
                    422, "jev_service_invalid", detail="service id mismatch",
                    id=service_id)
            affected = affected_trees(self.trees, service_id)
            fields = changed_fields(current, draft)
            validate_confirmation(
                base_revision, draft, affected, impact_confirmed,
                graph_base_documents, fields)
            write_graphs = graphs_changed(current, draft)
            writes = ([(apply_service(tree, draft), tree.document_sha256)
                       for tree in affected] if write_graphs else [])
            updated = [item.id for item in affected] if write_graphs else []
            candidate = catalog.upsert(draft)
            # 只有真正改写图字节的修改才整批回滚；Key-only 更新（writes 为空）
            # 与新增/删除同类：4xx 拒绝保留目录，5xx/IO 仍回滚（见模块 docstring）。
            result = self._commit(candidate, base_revision, writes=writes,
                                  candidate_enabled=self._candidate_enabled(
                                      affected, draft, write_graphs),
                                  strict_publish=write_graphs)
            return {
                **result,
                "service": draft.to_dict(),
                "affected_trees": [item.id for item in affected],
                "updated_trees": updated,
                "changed_fields": fields,
            }

    def delete(self, service_id: str, base_revision: str) -> dict:
        with self.publisher.locked():
            catalog = self._load(base_revision)
            if catalog.get(service_id) is None:
                raise JevCatalogError(404, "unknown_jev_service", id=service_id)
            affected = affected_trees(self.trees, service_id)
            if affected:
                raise JevServiceReferenced(
                    service_id, [graph_summary(item) for item in affected])
            candidate = catalog.remove(service_id)
            result = self._commit(candidate, base_revision, writes=[],
                                  strict_publish=False)
            return {
                **result,
                "service": None,
                "affected_trees": [], "updated_trees": [],
            }

    # ── 内部 ────────────────────────────────────────────────────────────
    def _load(self, base_revision: str) -> JevServiceCatalog:
        catalog = self.catalog.load()
        actual = catalog_revision(catalog)
        if not isinstance(base_revision, str) or base_revision != actual:
            raise JevCatalogError(
                409, "jev_catalog_conflict", actual_revision=actual)
        return catalog

    def _candidate_enabled(self, affected: list[RoutingTree],
                           draft: ManagedJevService,
                           write_graphs: bool) -> list[RoutingTree]:
        """变更后的启用集合；只有真正改写图时才需要逐图替换候选文档。"""
        enabled = self.trees.enabled()
        if not write_graphs:
            return enabled
        ids = {item.id for item in affected}
        return [apply_service(item, draft) if item.id in ids else item
                for item in enabled]

    def _commit(self, candidate: JevServiceCatalog, base_revision: str, *,
                writes, candidate_enabled: list[RoutingTree] | None = None,
                strict_publish: bool = True) -> dict:
        """同批次提交目录（+ 可选图），复核组合指纹后发布完整路由集。

        ``strict_publish`` 是领域开关，只决定是否向提交协议注入拒绝谓词（不传
        无语义布尔的提交协议）：

        * ``True``（默认，用于**会改写图**的修改）→ 不注入谓词：发布失败整批
          回滚，原异常抛出；
        * ``False``（Key-only 更新与新增/删除，不改任何图字节）→ 注入
          :func:`_route_set_rejection`：只有 4xx 类拒绝保留目录写入，失败记进
          发布器并原样返回 ``publish_error``，让人工补齐其余缺失服务后自然发布。
          否则空目录 + 多张启用图引用不同服务时无法逐个恢复（每次创建都会被另一
          张图的 ``unknown_jev_service`` 回滚）。5xx / 内部异常 / IO / 指纹漂移
          仍回滚并抛出。
        """
        if candidate_enabled is None:
            candidate_enabled = self.trees.enabled()
        if writes:
            validate_candidate_route_set(candidate_enabled)
        batch = self.trees.stage_updates(writes)
        try:
            self.catalog.stage(batch, candidate, base_revision)
        except JevCatalogConflict as exc:
            batch.discard()
            raise JevCatalogError(
                409, "jev_catalog_conflict", actual_revision=exc.actual_revision) from exc
        keep_rejection = None if strict_publish else _route_set_rejection
        try:
            outcome = self.committer.commit(batch, keep_rejection=keep_rejection)
        except BaseException:
            # 回滚已由提交协议完成；JEV 特有恢复：用旧目录 + 旧图重建旧快照。
            self._refresh_after_rollback()
            raise
        if isinstance(outcome, PublishRejection):
            return {
                "revision": catalog_revision(candidate),
                "snapshot_revision": getattr(
                    self.publisher.current, "snapshot_revision", ""),
                "graph_status": outcome.status,
                "publish_error": _publish_error_payload(outcome.error),
            }
        return {
            "revision": catalog_revision(candidate),
            "snapshot_revision": getattr(
                self.publisher.current, "snapshot_revision", ""),
            "graph_status": self.publisher.status(),
        }

    def _refresh_after_rollback(self) -> None:
        """JEV 特有恢复：回滚后用旧目录 + 旧图重建旧快照。

        Graph 写入回滚后直接抛出（后台重载会在越过指纹后跟上）；JEV 的目录
        Key 只在这里参与快照，回滚后必须显式刷新。刷新失败只记录错误，绝不
        掩盖原始异常。
        """
        try:
            self.publisher.refresh()
        except Exception as exc:  # noqa: BLE001 - 原始错误更重要
            logger.exception("snapshot refresh after JEV rollback failed")
            self.publisher.record_error(exc)


def _route_set_rejection(exc: BaseException) -> bool:
    """这次发布失败是否只说明「启用集合里还有别的坏图」。

    4xx 类拒绝（``JevCatalogError``、``JevCredentialError(<500)``、逐图/集合
    ``ValidationFailed``）说明图或目录引用本身不成立，保留目录写入让运维补齐；
    5xx（token-factory 不可用/响应异常）、I/O 与并发指纹变化一律视为基础设施
    失败，仍走整批回滚，避免落一个「已写盘但没凭据」的目录。
    """
    if isinstance(exc, (JevCatalogError, ValidationFailed)):
        return True
    return isinstance(exc, JevCredentialError) and exc.status_code < 500


def _publish_error_payload(exc: BaseException) -> dict:
    """发布失败的紧凑描述（目录写入已保留，响应里告诉运维缺什么）。

    ``issues`` 保留 ``Issue`` 机器对象（不在此生成文案）：控制层不依赖 API
    的文案呈现，响应路由会用 ``api.issue_presenter.issues_payload`` 统一渲染。
    """
    if isinstance(exc, JevCatalogError):
        return exc.payload()
    if isinstance(exc, JevCredentialError):
        return {"code": exc.code}
    issues = getattr(exc, "issues", None)
    payload: dict = {"code": "route_set_invalid", "message": str(exc)}
    if issues:
        payload["issues"] = list(issues)
    return payload
