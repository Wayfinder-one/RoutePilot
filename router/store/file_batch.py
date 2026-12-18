"""通用文件批次：同目录暂存 → 原子替换 → 请求内回滚与崩溃恢复。

图文档与 JEV 服务目录共用一套协议。单文件替换始终是原子可见的；多文件提交
先写恢复日志，进程异常退出后在下次初始化时恢复上一份完整字节。恢复日志只含
图与目录本身的非密钥内容，不引入第二个运行时事实源：正常完成后立即删除。
"""
from __future__ import annotations

import base64
import json
import os
import tempfile
from dataclasses import dataclass
from pathlib import Path


class FileBatchError(RuntimeError):
    """批次写入/回滚失败；调用方按自身错误语义重新包装或直接映射。"""


@dataclass(frozen=True)
class StagedFile:
    """一份待替换的文件：原字节（新建时为 ``None``）、目标字节与暂存路径。"""

    path: Path
    original_bytes: bytes | None
    target_bytes: bytes
    staged_path: Path


RECOVERY_JOURNAL = ".routepilot-file-batch.json"
_RECOVERY_VERSION = 1


def _fsync_directory(path: Path) -> None:
    descriptor = os.open(path, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def stage_file(path: Path, content: bytes) -> Path:
    """同目录暂存完整内容并 fsync；失败时清理临时文件。"""
    fd, temporary = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        return Path(temporary)
    except BaseException:
        try:
            os.unlink(temporary)
        except FileNotFoundError:
            pass
        raise


def replace_staged(staged_path: Path, path: Path) -> None:
    """原子可见地把暂存内容替换到目标路径，并持久化目录项。"""
    os.replace(staged_path, path)
    _fsync_directory(path.parent)


def atomic_write(path: Path, content: bytes) -> None:
    """单文件原子写：暂存 → 替换；失败时清理暂存文件。"""
    staged = stage_file(path, content)
    try:
        replace_staged(staged, path)
    except BaseException:
        try:
            staged.unlink()
        except FileNotFoundError:
            pass
        raise


def _journal_path(root: Path) -> Path:
    return root / RECOVERY_JOURNAL


def _relative_target(root: Path, path: Path) -> str:
    try:
        relative = path.resolve().relative_to(root.resolve())
    except ValueError as exc:
        raise FileBatchError(f"file batch target escapes graph root: {path}") from exc
    if not relative.parts or relative == Path("."):
        raise FileBatchError("file batch target must be a file below graph root")
    return relative.as_posix()


def _recovery_target(root: Path, value) -> Path:
    if not isinstance(value, str) or not value:
        raise FileBatchError("invalid file batch recovery path")
    relative = Path(value)
    if relative.is_absolute() or ".." in relative.parts:
        raise FileBatchError("invalid file batch recovery path")
    return _journal_path(root).parent.joinpath(relative)


def _write_recovery_journal(root: Path, entries: list[StagedFile]) -> None:
    root.mkdir(parents=True, exist_ok=True)
    payload = {
        "version": _RECOVERY_VERSION,
        "entries": [{
            "path": _relative_target(root, entry.path),
            "original": (None if entry.original_bytes is None else
                         base64.b64encode(entry.original_bytes).decode("ascii")),
            "target": base64.b64encode(entry.target_bytes).decode("ascii"),
        } for entry in entries],
    }
    encoded = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    atomic_write(_journal_path(root), encoded)


def _delete_recovery_journal(root: Path) -> None:
    try:
        _journal_path(root).unlink()
    except FileNotFoundError:
        return
    _fsync_directory(root)


def _decode_bytes(value, *, optional: bool) -> bytes | None:
    if value is None and optional:
        return None
    if not isinstance(value, str):
        raise FileBatchError("invalid file batch recovery bytes")
    try:
        return base64.b64decode(value.encode("ascii"), validate=True)
    except (ValueError, UnicodeError) as exc:
        raise FileBatchError("invalid file batch recovery bytes") from exc


def recover_file_batch(root: str | Path) -> bool:
    """Recover the previous complete bytes after an interrupted batch.

    Files already restored by an earlier attempt are skipped. A third-party change
    is never overwritten: it leaves the journal in place and fails initialization.
    """
    root = Path(root)
    journal = _journal_path(root)
    try:
        raw = json.loads(journal.read_bytes())
    except FileNotFoundError:
        return False
    except (OSError, UnicodeError, ValueError, RecursionError) as exc:
        raise FileBatchError("invalid file batch recovery journal") from exc
    if not isinstance(raw, dict) or raw.get("version") != _RECOVERY_VERSION \
            or set(raw) != {"version", "entries"} or not isinstance(raw["entries"], list):
        raise FileBatchError("invalid file batch recovery journal")

    seen: set[str] = set()
    for item in raw["entries"]:
        if not isinstance(item, dict) or set(item) != {"path", "original", "target"}:
            raise FileBatchError("invalid file batch recovery entry")
        path = _recovery_target(root, item["path"])
        key = str(path)
        if key in seen:
            raise FileBatchError("duplicate file batch recovery target")
        seen.add(key)
        original = _decode_bytes(item["original"], optional=True)
        target = _decode_bytes(item["target"], optional=False)
        try:
            current = path.read_bytes()
        except FileNotFoundError:
            current = None
        if current == original:
            continue
        if current != target:
            raise FileBatchError(f"file changed during crash recovery: {path.name}")
        if original is None:
            path.unlink()
            _fsync_directory(path.parent)
        else:
            atomic_write(path, original)
    _delete_recovery_journal(root)
    return True


class FileBatch:
    """同目录多文件批次：``add()`` 暂存，``commit()`` 替换，``rollback()`` 恢复。"""

    #: 本批次抛出的错误类型；子类替换成自己的存储错误。
    error_type: type[RuntimeError] = FileBatchError

    def __init__(self, *, root: str | Path | None = None) -> None:
        self.entries: list[StagedFile] = []
        self.committed_paths: set[Path] = set()
        self.root = Path(root) if root is not None else None
        self._active = True
        self._preserve_recovery_journal = False

    @property
    def active(self) -> bool:
        return self._active

    def add(self, path: str | Path, content: bytes) -> None:
        """把一份目标内容加入批次；不触碰目标文件（只读取原字节用于回滚）。"""
        if not self._active:
            raise self.error_type("file batch is closed")
        target = Path(path)
        try:
            original: bytes | None = target.read_bytes()
        except FileNotFoundError:
            original = None
        staged = stage_file(target, content)
        self.entries.append(StagedFile(target, original, content, staged))

    def commit(self) -> None:
        if not self._active:
            raise self.error_type("file batch is closed")
        try:
            if self.root is not None and self.entries:
                _write_recovery_journal(self.root, self.entries)
            for entry in self.entries:
                replace_staged(entry.staged_path, entry.path)
                self.committed_paths.add(entry.path)
        except OSError as exc:
            raise self.error_type("file batch write failed") from exc

    def rollback(self) -> None:
        """恢复本批次已替换的文件；只覆盖仍等于本批次目标字节的文件。"""
        if not self._active:
            return
        failures: list[tuple[Path, BaseException]] = []
        for entry in reversed(self.entries):
            if entry.path not in self.committed_paths:
                continue
            try:
                current = entry.path.read_bytes()
                if current != entry.target_bytes:
                    raise self.error_type(
                        f"file changed during rollback: {entry.path.name}")
                if entry.original_bytes is None:
                    entry.path.unlink()
                    _fsync_directory(entry.path.parent)
                else:
                    atomic_write(entry.path, entry.original_bytes)
                self.committed_paths.remove(entry.path)
            except (OSError, RuntimeError) as exc:
                failures.append((entry.path, exc))
        self._preserve_recovery_journal = bool(failures)
        self.discard()
        if failures:
            raise self.error_type(
                "file batch rollback failed; dependent state refresh required"
            ) from failures[0][1]

    def discard(self) -> None:
        """丢弃暂存文件；正常结束删除恢复日志，回滚失败时保留给下次启动。"""
        if not self._active:
            return
        self._active = False
        for entry in self.entries:
            try:
                entry.staged_path.unlink()
            except FileNotFoundError:
                pass
        if self.root is not None and not self._preserve_recovery_journal:
            _delete_recovery_journal(self.root)
