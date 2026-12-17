"""Core JEV 服务目录仓储：``jev-services.json`` 的初始化、读取与批次写入。

目录文件与图共用一个 PVC 根目录（图在 ``<root>/graphs/``，目录在
``<root>/jev-services.json``），因此它天然随图一起持久化、一起备份。仓储只做
三件事：合法空目录的初始化、严格解析、以及把目标内容交给调用方的
:class:`~router.store.file_batch.FileBatch`。

并发控制用「目录内容 revision」：``revision()`` 对严格加载后的非密钥目录做
``canonical_json`` 再取 SHA-256，因此文件格式（缩进/键序）不影响它。``stage()``
在把文件加入批次前复核 ``base_revision``，不匹配即抛
:class:`JevCatalogConflict`（控制层映射 409 ``jev_catalog_conflict``），绝不自行
提交——目录与引用图必须在同一批次里原子提交/回滚。
"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path

from router.jev.catalog import JevServiceCatalog
from router.routing.graph.model import canonical_json
from router.store.file_batch import FileBatch, atomic_write, recover_file_batch

#: 目录文件名（位于 Core 图目录的父目录，即 PVC 根目录）。
FILENAME = "jev-services.json"


class JevCatalogConflict(RuntimeError):
    """目录 revision 与调用方基线不一致；``actual_revision`` 是服务端现值。"""

    def __init__(self, actual_revision: str):
        super().__init__("jev_catalog_conflict")
        self.actual_revision = actual_revision


class JevCatalogStorageError(RuntimeError):
    """目录文件缺失/不可读/内容非法：控制层映射为 503（与图存储错误同档）。"""


def catalog_revision(catalog: JevServiceCatalog) -> str:
    """目录内容的 SHA-256（非密钥、与文件格式无关）。"""
    content = canonical_json(catalog.to_dict())
    return hashlib.sha256(content.encode("utf-8")).hexdigest()


def catalog_bytes(catalog: JevServiceCatalog) -> bytes:
    """目录文件的唯一序列化入口：稳定缩进、UTF-8、禁止 NaN。"""
    text = json.dumps(
        catalog.to_dict(), ensure_ascii=False, indent=2, allow_nan=False) + "\n"
    return text.encode("utf-8")


class JevServiceCatalogRepo:
    """``jev-services.json`` 仓储；``root`` 与 ``RoutingTreeRepo.root`` 同源。"""

    def __init__(self, root: str | Path, *, writer: bool = True):
        self.root = Path(root)
        self.path = self.root / FILENAME
        self.writer = writer

    def initialize(self) -> None:
        """创建目录根（若缺失）与合法空目录文件（若缺失）；幂等。"""
        if not self.writer:
            raise JevCatalogStorageError("jev_catalog_read_only")
        recover_file_batch(self.root)
        self.root.mkdir(parents=True, exist_ok=True)
        if not self.path.exists():
            atomic_write(self.path, catalog_bytes(JevServiceCatalog()))

    def load(self) -> JevServiceCatalog:
        """严格加载目录；文件缺失视为空目录（``initialize()`` 尚未跑过）。"""
        try:
            content = self.path.read_bytes()
        except FileNotFoundError:
            return JevServiceCatalog()
        except OSError as exc:
            raise JevCatalogStorageError("jev_catalog_unreadable") from exc
        try:
            raw = json.loads(content.decode("utf-8"))
        except (UnicodeDecodeError, ValueError, RecursionError) as exc:
            raise JevCatalogStorageError("invalid JEV service catalog") from exc
        try:
            return JevServiceCatalog.from_dict(raw)
        except (TypeError, ValueError) as exc:
            raise JevCatalogStorageError("invalid JEV service catalog") from exc

    def revision(self) -> str:
        """非密钥目录内容的 SHA-256：参与组合发布指纹与乐观并发控制。"""
        return catalog_revision(self.load())

    def stage(self, batch: FileBatch, catalog: JevServiceCatalog,
              base_revision: str) -> None:
        """复核基线后把候选目录加入调用方批次；不提交、不写盘。"""
        if not self.writer:
            raise JevCatalogStorageError("jev_catalog_read_only")
        current = self.revision()
        if not isinstance(base_revision, str) or base_revision != current:
            raise JevCatalogConflict(current)
        self.root.mkdir(parents=True, exist_ok=True)
        batch.add(self.path, catalog_bytes(catalog))
