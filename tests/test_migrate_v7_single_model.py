"""v7 单模型迁移：把多模型 target 收敛为逐项显式选择的一个模型。

v7 解析器在 parse 期就拒绝多模型 target（``target.models must contain at most
one model``，见 router/routing/graph/model.py），所以本迁移工具只能在**原始
dict** 上工作：读入带多模型 target 的 v7 文档 → 按 ``tree_id:target_id=model_id``
显式映射收敛 → 对**收敛后的单模型结果**跑 v7 结构校验。契约（spec §7.1 第 4 条）：

1. 每个多模型 target 都必须有显式选择；缺映射、模型不在原 target、未知映射、
   重复冲突或结果非法时整批不写盘，绝不随机保留第一个模型。
2. 输入文档不可变（深拷贝后改写副本）。
3. CLI 默认 dry-run；``--apply`` 才写盘（临时文件 + ``os.replace``，保留源 mode）。
4. 幂等：第二次运行无变化。
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from scripts.migrate_graphs_v7_single_model import select_single_models

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPT = REPO_ROOT / "scripts" / "migrate_graphs_v7_single_model.py"
FIXTURE = REPO_ROOT / "tests" / "fixtures" / "migration" / "v4-multi-model.json"


def _run_cli(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, str(SCRIPT), *args],
        capture_output=True, text=True, timeout=60)


def _multi_model_document() -> dict:
    """与 brief Step 2 相同的多模型 v7 文档（start→target，target 双模型）。"""
    return {"tree": {
        "kind": "sr-routing-graph", "version": 7,
        "root": {
            "id": "root",
            "type": "graph",
            "nodes": [
                {"id": "start", "type": "start"},
                {
                    "id": "target", "type": "target", "priority": 1,
                    "models": [{"model": "a"}, {"model": "b"}],
                },
            ],
            "edges": [{
                "id": "e-start-target", "source": "start", "source_port": "out",
                "target": "target", "target_port": "in_1", "condition": None,
            }],
            "error_fallback": "target",
        },
    }}


# --------------------------------------------------------------------------- #
# brief Step 2 规定的失败测试（逐字）
# --------------------------------------------------------------------------- #
def test_single_model_migration_requires_explicit_valid_choice():
    documents = _multi_model_document()
    with pytest.raises(ValueError, match="missing single-model mapping"):
        select_single_models(documents, {})
    with pytest.raises(ValueError, match="model not in target"):
        select_single_models(documents, {"tree:target": "c"})
    result = select_single_models(documents, {"tree:target": "b"})
    assert result["documents"]["tree"]["root"]["nodes"][1]["models"] == [
        {"model": "b"}
    ]
    assert documents["tree"]["root"]["nodes"][1]["models"] == [
        {"model": "a"}, {"model": "b"}
    ]


# --------------------------------------------------------------------------- #
# 纯函数补充契约
# --------------------------------------------------------------------------- #
def test_unknown_selection_is_rejected():
    documents = _multi_model_document()
    with pytest.raises(ValueError, match="unknown"):
        # tree 存在但 target 不存在
        select_single_models(documents, {"tree:ghost": "b"})
    with pytest.raises(ValueError, match="unknown"):
        # tree 不存在
        select_single_models(documents, {"nope:target": "b"})


def test_report_lists_selected_and_dropped_models():
    documents = _multi_model_document()
    result = select_single_models(documents, {"tree:target": "b"})
    entries = [item for item in result["report"]
               if item.get("code") == "single_model_selected"]
    assert entries == [{"tree_id": "tree", "target_id": "target",
                        "code": "single_model_selected",
                        "selected": "b", "dropped": ["a"]}]


def test_selected_slot_keeps_its_reasoning():
    documents = _multi_model_document()
    documents["tree"]["root"]["nodes"][1]["models"] = [
        {"model": "a", "reasoning": None},
        {"model": "b", "reasoning": "low"},
    ]
    result = select_single_models(documents, {"tree:target": "b"})
    assert result["documents"]["tree"]["root"]["nodes"][1]["models"] == [
        {"model": "b", "reasoning": "low"}
    ]


def test_non_v7_document_is_rejected():
    documents = _multi_model_document()
    documents["tree"]["version"] = 6
    with pytest.raises(ValueError, match="v7"):
        select_single_models(documents, {"tree:target": "b"})


def test_already_single_model_target_needs_no_selection():
    documents = _multi_model_document()
    documents["tree"]["root"]["nodes"][1]["models"] = [{"model": "a"}]
    result = select_single_models(documents, {})
    assert result["documents"]["tree"]["root"]["nodes"][1]["models"] == [
        {"model": "a"}
    ]


# --------------------------------------------------------------------------- #
# CLI 端到端：真实子进程、dry-run 默认、--apply 写盘、幂等、缺映射、权限、写失败
# --------------------------------------------------------------------------- #
def _seed_graphs_dir(tmp_path: Path) -> Path:
    directory = tmp_path / "graphs"
    directory.mkdir()
    (directory / "tree.json").write_text(
        FIXTURE.read_text(encoding="utf-8"), encoding="utf-8")
    return directory


def _read(directory: Path, name: str) -> dict:
    return json.loads((directory / f"{name}.json").read_text(encoding="utf-8"))


def _target_models(document: dict, target_id: str) -> list:
    for node in document["root"]["nodes"]:
        if node.get("id") == target_id:
            return node.get("models") or []
    raise AssertionError(f"target {target_id} not found")


_FULL_MAP = ("--map", "tree:primary=qwen3.8-27b",
             "--map", "tree:secondary=qwen3.8-flash")


def test_cli_dry_run_does_not_write(tmp_path):
    directory = _seed_graphs_dir(tmp_path)
    before = {p.name: p.read_bytes() for p in directory.glob("*.json")}
    proc = _run_cli("--graphs-dir", str(directory), *_FULL_MAP)
    assert proc.returncode == 0, proc.stderr
    after = {p.name: p.read_bytes() for p in directory.glob("*.json")}
    assert after == before, "dry-run 改写了图目录"
    assert "dry-run" in proc.stderr
    report = json.loads(proc.stdout)
    assert sorted(item["target_id"] for item in report["report"]
                  if item.get("code") == "single_model_selected") == \
        ["primary", "secondary"]


def test_cli_apply_collapses_targets_and_preserves_mode(tmp_path):
    directory = _seed_graphs_dir(tmp_path)
    source = directory / "tree.json"
    os.chmod(source, 0o640)
    proc = _run_cli("--graphs-dir", str(directory), *_FULL_MAP, "--apply")
    assert proc.returncode == 0, proc.stderr
    document = _read(directory, "tree")
    assert _target_models(document, "primary") == [{"model": "qwen3.8-27b"}]
    assert _target_models(document, "secondary") == [{"model": "qwen3.8-flash"}]
    assert document["version"] == 7
    mode = source.stat().st_mode & 0o777
    assert mode == 0o640, f"原地升级丢了源文件权限：{oct(mode)}"


def test_cli_second_run_is_noop(tmp_path):
    directory = _seed_graphs_dir(tmp_path)
    first = _run_cli("--graphs-dir", str(directory), *_FULL_MAP, "--apply")
    assert first.returncode == 0, first.stderr
    after_first = {p.name: p.read_bytes() for p in directory.glob("*.json")}
    second = _run_cli("--graphs-dir", str(directory), *_FULL_MAP, "--apply")
    assert second.returncode == 0, second.stderr
    after_second = {p.name: p.read_bytes() for p in directory.glob("*.json")}
    assert after_second == after_first, "第二次运行改写了已迁移的目录"


def test_cli_missing_mapping_aborts_without_writing(tmp_path):
    directory = _seed_graphs_dir(tmp_path)
    before = {p.name: p.read_bytes() for p in directory.glob("*.json")}
    # 只映射 primary，漏掉 secondary 多模型 target → 整批中止、零写盘
    proc = _run_cli("--graphs-dir", str(directory),
                    "--map", "tree:primary=qwen3.8-27b", "--apply")
    assert proc.returncode != 0
    after = {p.name: p.read_bytes() for p in directory.glob("*.json")}
    assert after == before, "缺映射时仍写了盘"
    assert _target_models(_read(directory, "tree"), "secondary") != [
        {"model": "qwen3.8-flash"}
    ]


def test_cli_model_outside_target_aborts_without_writing(tmp_path):
    directory = _seed_graphs_dir(tmp_path)
    before = {p.name: p.read_bytes() for p in directory.glob("*.json")}
    proc = _run_cli("--graphs-dir", str(directory),
                    "--map", "tree:primary=not-in-target",
                    "--map", "tree:secondary=qwen3.8-flash", "--apply")
    assert proc.returncode != 0
    assert "not in target" in proc.stderr
    after = {p.name: p.read_bytes() for p in directory.glob("*.json")}
    assert after == before


@pytest.mark.skipif(os.name != "posix" or hasattr(os, "geteuid") and os.geteuid() == 0,
                    reason="需要非 root 才能用只读目录制造写盘失败")
def test_cli_write_failure_is_reported(tmp_path):
    directory = _seed_graphs_dir(tmp_path)
    os.chmod(directory, 0o555)  # 目录只读：mkstemp 建临时文件必然失败
    try:
        proc = _run_cli("--graphs-dir", str(directory), *_FULL_MAP, "--apply")
        assert proc.returncode != 0
        assert proc.stderr.strip(), "写盘失败必须报告原因"
    finally:
        os.chmod(directory, 0o755)


def test_cli_rejects_conflicting_duplicate_map(tmp_path):
    directory = _seed_graphs_dir(tmp_path)
    proc = _run_cli("--graphs-dir", str(directory),
                    "--map", "tree:primary=qwen3.8-27b",
                    "--map", "tree:primary=deepseek-v4.1-flash",
                    "--map", "tree:secondary=qwen3.8-flash", "--apply")
    assert proc.returncode != 0
    assert "duplicate" in proc.stderr.lower() or "冲突" in proc.stderr


def test_cli_rejects_non_v7_graph(tmp_path):
    directory = tmp_path / "graphs"
    directory.mkdir()
    document = _multi_model_document()["tree"]
    document["version"] = 6
    (directory / "tree.json").write_text(
        json.dumps(document, ensure_ascii=False), encoding="utf-8")
    proc = _run_cli("--graphs-dir", str(directory),
                    "--map", "tree:target=b", "--apply")
    assert proc.returncode != 0
    assert "v7" in proc.stderr
