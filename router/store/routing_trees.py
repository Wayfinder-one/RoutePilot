from __future__ import annotations

import hashlib
import re
from datetime import datetime, timezone
from pathlib import Path

from router.routing.document import graph_document_bytes, parse_graph_document
from router.routing.graph.model import canonical_json
from router.routing.tree import RoutingTree
from router.store.file_batch import (
    FileBatch,
    FileBatchError,
    atomic_write,
    recover_file_batch,
    stage_file,
)

_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")


class GraphStorageError(RuntimeError):
    pass


class GraphReadOnlyError(GraphStorageError):
    pass


class GraphAlreadyExistsError(GraphStorageError):
    pass


class GraphChangedDuringLoad(GraphStorageError):
    pass


class GraphConflictError(GraphStorageError):
    def __init__(self, actual_document_sha256: str | None):
        super().__init__("graph_conflict")
        self.actual_document_sha256 = actual_document_sha256


class GraphBatch(FileBatch):
    """多图写入批次：预检/暂存全部完成后才逐份替换，失败可整体回滚。

    通用文件协议（同目录暂存、``fsync``、``os.replace``、按目标字节复核回滚）
    来自 :mod:`router.store.file_batch`；本类只把错误类型固定为
    :class:`GraphStorageError`，让图管理面的 503 语义与既有调用方一致。

    提交只替换文件，不在内部自行回滚：调用方负责在自己后续步骤失败时调用
    ``rollback()``，并在回滚失败时刷新快照。调用方是内核控制面的图生命周期
    事务（启停与默认图切换），不再有 HTTP 批次端点。
    """

    error_type = GraphStorageError

    def __init__(self, repo: "RoutingTreeRepo"):
        super().__init__(root=repo.root)
        self.repo = repo


class RoutingTreeRepo:
    """图目录仓储：``graphs/*.json`` 是唯一事实源，生命周期只来自文件内容。

    v7 文档自带 ``enabled`` / ``default``；仓储不再维护 ``current`` 指针，
    也不在读写路径上归一生命周期。新建/复制图的「默认关闭」由
    ``GraphService`` 负责，启停由 ``GraphService`` 通过批次写入文件字段实现。
    """

    def __init__(self, root: str | Path, *, writer: bool = True):
        self.root = Path(root)
        self.graphs = self.root / "graphs"
        self.writer = writer

    def initialize(self) -> None:
        self._require_writer()
        try:
            recover_file_batch(self.root)
        except FileBatchError as exc:
            raise GraphStorageError("file batch recovery failed") from exc
        self.graphs.mkdir(parents=True, exist_ok=True)

    def get(self, tree_id: str) -> RoutingTree | None:
        self._validate_id(tree_id)
        path = self.graphs / f"{tree_id}.json"
        if not path.exists():
            return None
        return self._read_tree(path, tree_id)

    def list(self) -> list[RoutingTree]:
        trees = []
        for path in self.graphs.glob("*.json"):
            tree_id = path.stem
            self._validate_id(tree_id)
            trees.append(self._read_tree(path, tree_id))
        return sorted(trees, key=lambda tree: (tree.updated_at, tree.id))

    def enabled(self) -> list[RoutingTree]:
        """所有 ``enabled=True`` 的图（排序同 ``list()``）。"""
        return [tree for tree in self.list() if tree.enabled]

    def route_fingerprint(self) -> str:
        """路由集指纹：只含启用图的 id/default/文档哈希，草稿修改不改变它。

        启停、默认切换与启用图文件修改都会改变指纹，因此发布器用它判断
        是否需要重载运行集。
        """
        rows = [
            {'id': tree.id, 'default': tree.default, 'sha256': tree.document_sha256}
            for tree in self.enabled()
        ]
        rows.sort(key=lambda row: row['id'])
        return hashlib.sha256(canonical_json(rows).encode('utf-8')).hexdigest()

    def create(self, tree: RoutingTree) -> RoutingTree:
        """按给定 v7 文档原样落盘；生命周期强制由 ``GraphService`` 负责。"""
        self._require_writer()
        self._validate_id(tree.id)
        path = self.graphs / f"{tree.id}.json"
        if path.exists():
            raise GraphAlreadyExistsError(tree.id)
        atomic_write(path, graph_document_bytes(tree))
        return self._read_tree(path, tree.id)

    def update(self, tree: RoutingTree, *, base_document_sha256: str) -> RoutingTree:
        self._require_writer()
        self._validate_id(tree.id)
        path = self.graphs / f"{tree.id}.json"
        try:
            current = path.read_bytes()
        except FileNotFoundError:
            current = None
        actual = hashlib.sha256(current).hexdigest() if current is not None else None
        if not base_document_sha256 or actual != base_document_sha256:
            raise GraphConflictError(actual)
        atomic_write(path, graph_document_bytes(tree))
        return self._read_tree(path, tree.id)

    def delete(self, tree_id: str, *, base_document_sha256: str) -> None:
        """按基线文档哈希删除一张图；缺失文件让 ``FileNotFoundError`` 冒出。

        生命周期与默认图保护属于 ``GraphService``：仓储只核对磁盘字节，确保
        客户端删除的是它看到的那一版文档（不匹配 → ``GraphConflictError``）。
        调用方（``GraphService.delete``）在发布器锁内调用，故读哈希与删除之间
        没有其它图写入方。
        """
        self._require_writer()
        self._validate_id(tree_id)
        path = self.graphs / f"{tree_id}.json"
        current = path.read_bytes()
        actual = hashlib.sha256(current).hexdigest()
        if not base_document_sha256 or actual != base_document_sha256:
            raise GraphConflictError(actual)
        path.unlink()

    def stage_updates(self, updates) -> GraphBatch:
        """预检所有基线哈希并暂存目标文档，返回可提交/回滚的批次。

        顺序固定为非默认图在前、默认图最后。顺序只用于请求内错误定位；
        崩溃后的完整性由恢复日志保证，不依赖文件替换顺序。
        """
        self._require_writer()
        batch = GraphBatch(self)
        try:
            ordered = sorted(updates, key=lambda item: item[0].default)
            for tree, expected_sha256 in ordered:
                self._validate_id(tree.id)
                path = self.graphs / f"{tree.id}.json"
                try:
                    original = path.read_bytes()
                except FileNotFoundError:
                    original = None
                actual = hashlib.sha256(original).hexdigest() if original is not None else None
                if not expected_sha256 or actual != expected_sha256:
                    raise GraphConflictError(actual)
                batch.add(path, graph_document_bytes(tree))
            return batch
        except BaseException:
            batch.discard()
            raise


    def _read_tree(self, path: Path, tree_id: str) -> RoutingTree:
        try:
            content = path.read_bytes()
            modified = datetime.fromtimestamp(path.stat().st_mtime, timezone.utc).isoformat(timespec="seconds")
            return parse_graph_document(
                content,
                tree_id=tree_id,
                updated_at=modified,
                document_sha256=hashlib.sha256(content).hexdigest(),
            )
        except (OSError, UnicodeError, ValueError) as exc:
            raise GraphStorageError(f"invalid graph document: {tree_id}") from exc

    def _require_writer(self) -> None:
        if not self.writer:
            raise GraphReadOnlyError("graph_read_only")

    @staticmethod
    def _validate_id(tree_id: str) -> None:
        if not _ID_RE.fullmatch(tree_id):
            raise GraphStorageError(f"invalid tree id: {tree_id!r}")
