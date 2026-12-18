"""托管 JEV 目录值对象、持久化与通用文件批次契约（Task 1）。

这里锁定三件事：

* 目录 JSON 只含非密钥字段，``token_id`` 不进入 v7 图快照；
* 目录 revision 由内容决定，批次写入后变化；
* 通用文件批次可恢复旧字节、删除本批次新建的文件、丢弃暂存文件。
"""
import json

import pytest

from router.jev.catalog import (
    CATALOG_KIND,
    CATALOG_VERSION,
    JevServiceCatalog,
    ManagedJevService,
)
from router.jev.config import DEFAULT_STATE_TEMPLATE
from router.store.file_batch import FileBatch
from router.store.jev_services import (
    JevCatalogConflict,
    JevCatalogStorageError,
    JevServiceCatalogRepo,
)


def service(token_id=2):
    return ManagedJevService(
        id="jev-main", token_id=token_id,
        base_url="http://token-factory.test", model="jev-1.13.0",
        timeout_seconds=10,
        state_template="{request}", input_tokens=1024, context_tokens=4096,
    )


def test_catalog_round_trip_projects_v7_without_token_id(tmp_path):
    repo = JevServiceCatalogRepo(tmp_path)
    repo.initialize()
    assert repo.load().services == ()
    original = repo.revision()
    catalog = JevServiceCatalog().upsert(service())
    batch = FileBatch()
    repo.stage(batch, catalog, original)
    batch.commit()
    batch.discard()
    assert repo.load().get("jev-main") == service()
    assert repo.revision() != original
    graph = service().graph_service()
    assert graph.key_env == ""
    assert "token_id" not in graph.snapshot_dict()
    assert "api_key" not in (tmp_path / "jev-services.json").read_text()


def test_empty_catalog_is_created_on_initialize(tmp_path):
    repo = JevServiceCatalogRepo(tmp_path)
    assert not repo.path.exists()
    repo.initialize()
    raw = json.loads(repo.path.read_text(encoding="utf-8"))
    assert raw == {"kind": "routepilot-jev-services", "version": 1,
                   "services": []}
    repo.initialize()          # 幂等：已有文件不被覆盖
    assert json.loads(repo.path.read_text(encoding="utf-8")) == raw


def test_catalog_round_trip_preserves_every_field():
    catalog = JevServiceCatalog().upsert(service()).upsert(ManagedJevService(
        id="jev-second", token_id=7, base_url="http://tf.test/",
        model="d1-2b", timeout_seconds=3.5,
        state_template=DEFAULT_STATE_TEMPLATE,
        input_tokens=2048, context_tokens=8192,
    ))
    loaded = JevServiceCatalog.from_dict(catalog.to_dict())
    assert loaded == catalog
    assert [item.id for item in loaded.services] == ["jev-main", "jev-second"]
    # base_url 由 JevService 归一（去尾斜杠）：目录值对象必须与图投影一致。
    assert loaded.get("jev-second").base_url == "http://tf.test"


def test_catalog_rejects_unknown_fields_and_duplicates(tmp_path):
    raw = JevServiceCatalog().upsert(service()).to_dict()
    broken = {**raw, "services": [{**raw["services"][0], "key_env": ""}]}
    with pytest.raises(ValueError, match="unknown fields"):
        JevServiceCatalog.from_dict(broken)
    with pytest.raises(ValueError, match="unknown fields"):
        JevServiceCatalog.from_dict({**raw, "extra": 1})
    with pytest.raises(ValueError, match="duplicate"):
        JevServiceCatalog.from_dict(
            {**raw, "services": raw["services"] + raw["services"]})
    with pytest.raises(ValueError, match="kind/version"):
        JevServiceCatalog.from_dict({**raw, "version": 2})


def test_stage_requires_matching_base_revision(tmp_path):
    repo = JevServiceCatalogRepo(tmp_path)
    repo.initialize()
    stale = repo.revision()
    catalog = JevServiceCatalog().upsert(service())
    batch = FileBatch()
    repo.stage(batch, catalog, stale)
    batch.commit()
    batch.discard()

    with pytest.raises(JevCatalogConflict) as conflict:
        JevServiceCatalogRepo(tmp_path).stage(FileBatch(), catalog, stale)
    assert conflict.value.actual_revision == repo.revision()
    # 冲突不得留下暂存文件或改动目录文件。
    assert (tmp_path / "jev-services.json").read_text(encoding="utf-8") \
        == repo.path.read_text(encoding="utf-8")
    assert list(tmp_path.glob(".jev-services.json.*")) == []


def test_invalid_catalog_file_raises_storage_error(tmp_path):
    repo = JevServiceCatalogRepo(tmp_path)
    repo.initialize()
    repo.path.write_text("{broken", encoding="utf-8")
    with pytest.raises(JevCatalogStorageError):
        repo.load()
    with pytest.raises(JevCatalogStorageError):
        repo.revision()


def test_batch_rollback_restores_old_and_removes_new_files(tmp_path):
    old = tmp_path / "old.json"
    new = tmp_path / "new.json"
    old.write_text("old")
    batch = FileBatch()
    batch.add(old, b"new")
    batch.add(new, b"created")
    batch.commit()
    batch.rollback()
    assert old.read_text() == "old"
    assert not new.exists()


def test_batch_rollback_keeps_files_changed_by_another_writer(tmp_path):
    old = tmp_path / "old.json"
    old.write_text("old")
    batch = FileBatch()
    batch.add(old, b"batch")
    batch.commit()
    old.write_bytes(b"external")
    with pytest.raises(RuntimeError, match="rollback failed"):
        batch.rollback()
    assert old.read_bytes() == b"external"


def test_batch_discard_removes_staged_files_only(tmp_path):
    target = tmp_path / "target.json"
    target.write_text("old")
    batch = FileBatch()
    batch.add(target, b"new")
    batch.discard()
    assert list(tmp_path.glob(".target.json.*")) == []
    assert target.read_text() == "old"
    with pytest.raises(RuntimeError, match="closed"):
        batch.add(target, b"again")


@pytest.mark.parametrize("token_id", [True, 0, -1, "2", 2.5])
def test_token_id_is_strict(token_id):
    with pytest.raises(ValueError, match="token_id"):
        ManagedJevService(**{**service().__dict__, "token_id": token_id})


def test_window_and_template_are_validated(tmp_path):
    with pytest.raises(ValueError, match="input_tokens"):
        ManagedJevService(**{**service().__dict__, "input_tokens": 4096,
                             "context_tokens": 1024})
    with pytest.raises(ValueError, match="state_template"):
        ManagedJevService(**{**service().__dict__, "state_template": "{question}"})


@pytest.mark.parametrize("version", [True, False, 1.0, "1", 2, None])
def test_catalog_version_is_a_strict_int(version):
    """``version: true`` 不能因为 ``True == 1`` 被当成合法版本。"""
    with pytest.raises(ValueError, match="kind/version"):
        JevServiceCatalog.from_dict(
            {"kind": CATALOG_KIND, "version": version, "services": []})


def test_catalog_version_accepts_only_the_exact_int():
    catalog = JevServiceCatalog.from_dict(
        {"kind": CATALOG_KIND, "version": CATALOG_VERSION, "services": []})
    assert list(catalog.services) == []


def test_catalog_rejects_retired_instructions():
    raw = JevServiceCatalog().upsert(service()).to_dict()
    raw["services"][0]["instructions"] = "旧版提示词"
    with pytest.raises(ValueError, match="unknown fields.*instructions"):
        JevServiceCatalog.from_dict(raw)
