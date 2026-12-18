"""v6 → v7 图文档迁移脚本：浮空 condition 自动接 start、兜底豁免、写盘守门。

v7 的单根流程契约要求所有节点都能从 ``start`` 到达；线上 163 的 v6 图目录里，
condition 从 v7 起是普通输入节点（``in_1`` 槽位），旧图里的 condition 往往没有
任何入边（v6 只把它们当条件边的源），直接升版本会被 ``node_unreachable`` 拒绝。
``scripts/migrate_graphs_v6_to_v7.py`` 一次性补 ``start → in_1`` 边并写回。

测试锁定的产品契约：

1. 每个入度为 0 的 condition 补一条 ``e-auto-start-<cond>`` 边（冲突追加 -2/-3）。
2. ``error_fallback`` 引用的零入边 target 豁免、不自动加边。
3. 补边后仍有不可达节点 → 整批中止、报告 ``node_unreachable``、一个字节都不写
   （dry-run 与 ``--apply`` 表现一致）。
4. dry-run 默认；``--apply`` 原子替换并保留源文件 mode（新文件 0644）；幂等。
5. 报告 JSON 走 stdout；非 v6 / 非 ``sr-routing-graph`` 文档抛 ``MigrationError``。

``scripts/`` 不是 Python 包：这里把脚本目录加入 ``sys.path``，再按 brief 的
``import migrate_graphs_v6_to_v7 as mig`` 导入（与 ``tests/test_migrate_v5_v6.py``
同一模式）。v6→v7 是纯图结构迁移：不碰 token factory，不需要任何 env patch。
"""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPTS = REPO_ROOT / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import migrate_graphs_v6_to_v7 as mig  # noqa: E402  (scripts/ 不是包，先补 sys.path)


# --------------------------------------------------------------------------- #
# brief 规定的契约测试（v6 文档搭建沿用 tests/test_migrate_v5_v6.py 的轻量形状）
# --------------------------------------------------------------------------- #
def _v6(tree_id, *, conds=(), enabled=False, default=False):
    nodes = [{"id": "start", "type": "start"}]
    edges = [{"id": "e-start-q", "source": "start", "source_port": "out",
              "target": "q", "target_port": "in_1", "condition": None}]
    nodes.append({"id": "q", "type": "question", "question_type": "noul",
                  "instructions": "x"})
    nodes.append({"id": "t", "type": "target", "models": [{"model": "fast"}],
                  "priority": 100})
    edges.append({"id": "e-q-t", "source": "q", "source_port": "yes",
                  "target": "t", "target_port": "in_1", "condition": None})
    for cond in conds:
        nodes.append({"id": cond, "type": "condition", "source": "text",
                      "contains_any": ["命中"]})
    return {"kind": "sr-routing-graph", "version": 6, "name": tree_id,
            "description": "", "root_token_id": 2, "enabled": enabled,
            "default": default, "timezone": "Asia/Shanghai",
            "sticky": {"enabled": False, "ttl_seconds": 1800},
            "root": {"id": "root", "type": "graph", "error_fallback": "t",
                     "nodes": nodes, "edges": edges},
            "backends": {"providers": [], "models": []}, "jev": None,
            "jev_window": {"input_tokens": 2048, "context_tokens": 4096},
            "time_periods": []}


def test_floating_conditions_get_start_edges():
    docs = {"case-grid": _v6("case-grid", conds=("c-a", "c-b"), enabled=True)}
    plan = mig.plan_migration(docs)
    doc = plan["documents"]["case-grid"]
    assert doc["version"] == 7
    auto = [e for e in doc["root"]["edges"] if e["id"].startswith("e-auto-start-")]
    assert sorted(e["target"] for e in auto) == ["c-a", "c-b"]
    assert all(e["source"] == "start" and e["target_port"] == "in_1"
               for e in auto)


def test_fallback_target_is_exempt_without_edges():
    # error_fallback 引用的零入边 target：不加边、无 unreachable
    docs = {"case-difficulty": _v6("case-difficulty")}
    plan = mig.plan_migration(docs)
    assert plan["documents"]["case-difficulty"]["version"] == 7
    assert not plan["unresolved"]


def test_unreachable_island_aborts_without_writing():
    # 一座不含 condition 的死岛（gate 无入边且非 error_fallback）→ abort + 报告
    doc = _v6("island")
    doc["root"]["nodes"].append({"id": "g-dead", "type": "logic", "operator": "and"})
    docs = {"island": doc}
    plan = mig.plan_migration(docs)
    assert plan["aborted"] == "island"
    assert any(item["code"] == "node_unreachable" for item in plan["report"])


def test_edge_id_collision_gets_deterministic_suffix():
    doc = _v6("grid", conds=("c-a",))
    doc["root"]["edges"].append({"id": "e-auto-start-c-a", "source": "q",
                                 "source_port": "yes", "target": "t",
                                 "target_port": "in_2", "condition": None})
    plan = mig.plan_migration({"grid": doc})
    ids = [e["id"] for e in plan["documents"]["grid"]["root"]["edges"]]
    assert "e-auto-start-c-a-2" in ids


def test_idempotent_on_v7_without_floating_conditions():
    docs = {"done": _v6("done")}
    first = mig.plan_migration(docs)
    second = mig.plan_migration(first["documents"])
    assert second["skipped"] == ["done"]


@pytest.mark.skipif(os.name != "posix", reason="POSIX 权限位在非 POSIX 平台无意义")
def test_apply_preserves_source_mode(tmp_path):
    # POSIX-only（skipif os.name != "posix"）：v6 源文件 chmod 0640，
    # --apply 原地升级后 mode 仍是 0640（v5→v6 复审抓过 mkstemp 0600 回归）。
    path = tmp_path / "case-grid.json"
    path.write_text(json.dumps(_v6("case-grid", conds=("c-a",)), ensure_ascii=False), encoding="utf-8")
    os.chmod(path, 0o640)
    rc = mig.main(["--graphs-dir", str(tmp_path), "--apply"])
    assert rc == 0
    assert (os.stat(path).st_mode & 0o777) == 0o640
    doc = json.loads(path.read_text(encoding="utf-8"))
    assert doc["version"] == 7
    assert any(e["id"] == "e-auto-start-c-a" for e in doc["root"]["edges"])


# --------------------------------------------------------------------------- #
# 补充契约：中止不写盘（两种模式）、dry-run 报告、CLI 幂等、错误兜底豁免、
# 原子写入的 mode 语义（新文件 0644）
# --------------------------------------------------------------------------- #
def _write_directory(directory, documents):
    for tree_id, document in documents.items():
        (directory / f"{tree_id}.json").write_text(
            json.dumps(document, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8")


def _read_directory(directory):
    return {path.stem: json.loads(path.read_text(encoding="utf-8"))
            for path in sorted(directory.glob("*.json"))}


def _island_documents():
    document = _v6("island")
    document["root"]["nodes"].append(
        {"id": "g-dead", "type": "logic", "operator": "and"})
    return {"island": document}


def test_aborted_plan_leaves_files_untouched(tmp_path, capsys):
    # 死岛图：main 返回 1，目录字节不变（dry-run 与 --apply 同样不写）
    _write_directory(tmp_path, _island_documents())
    before = {path.name: path.read_bytes() for path in tmp_path.glob("*.json")}

    assert mig.main(["--graphs-dir", str(tmp_path)]) == 1
    dry_captured = capsys.readouterr()
    assert "中止" in dry_captured.err
    assert '"unresolved"' in dry_captured.err and "g-dead" in dry_captured.err
    assert dry_captured.out == ""              # 中止时报告走 stderr，stdout 不撒谎

    assert mig.main(["--graphs-dir", str(tmp_path), "--apply"]) == 1
    apply_error = capsys.readouterr().err
    assert "中止" in apply_error

    after = {path.name: path.read_bytes() for path in tmp_path.glob("*.json")}
    assert after == before, "中止时目录被改写了"
    assert _read_directory(tmp_path)["island"]["version"] == 6


def test_dry_run_prints_report_and_leaves_directory_untouched(tmp_path, capsys):
    _write_directory(tmp_path, {"case-grid": _v6("case-grid", conds=("c-a",))})
    before = {path.name: path.read_bytes() for path in tmp_path.glob("*.json")}

    assert mig.main(["--graphs-dir", str(tmp_path)]) == 0

    captured = capsys.readouterr()
    report = json.loads(captured.out)          # 报告是 stdout 上唯一的 JSON
    assert report["documents"] == ["case-grid"]
    assert report["skipped"] == []
    assert [item["code"] for item in report["report"]] == ["migrated"]
    assert report["report"][0]["added_edges"] == 1
    assert "dry-run" in captured.err
    after = {path.name: path.read_bytes() for path in tmp_path.glob("*.json")}
    assert after == before


def test_apply_then_rerun_skips_and_keeps_bytes(tmp_path, capsys):
    _write_directory(tmp_path, {"case-grid": _v6("case-grid", conds=("c-a", "c-b"))})

    assert mig.main(["--graphs-dir", str(tmp_path), "--apply"]) == 0
    first = _read_directory(tmp_path)["case-grid"]
    assert first["version"] == 7
    assert sorted(e["target"] for e in first["root"]["edges"]
                  if e["id"].startswith("e-auto-start-")) == ["c-a", "c-b"]
    capsys.readouterr()

    before = {path.name: path.read_bytes() for path in tmp_path.glob("*.json")}
    assert mig.main(["--graphs-dir", str(tmp_path), "--apply"]) == 0
    captured = capsys.readouterr()
    assert json.loads(captured.out)["skipped"] == ["case-grid"]
    assert json.loads(captured.out)["report"] == []
    after = {path.name: path.read_bytes() for path in tmp_path.glob("*.json")}
    assert after == before, "第二次 --apply 改写了已迁移的目录"


def test_zero_degree_fallback_target_is_not_auto_edged():
    """真正零入边的兜底 target：不加边也能迁移（error_fallback 豁免）。"""
    document = _v6("fallback-only")
    document["root"]["edges"] = [
        edge for edge in document["root"]["edges"] if edge["id"] != "e-q-t"]
    plan = mig.plan_migration({"fallback-only": document})
    assert plan["aborted"] == ""
    assert not plan["unresolved"]
    edges = plan["documents"]["fallback-only"]["root"]["edges"]
    assert all(e["target"] != "t" for e in edges)
    assert not any(e["id"].startswith("e-auto-start-") for e in edges)


def test_non_v6_document_is_rejected():
    with pytest.raises(mig.MigrationError):
        mig.plan_migration({"old": {"kind": "sr-routing-graph", "version": 5}})
    with pytest.raises(mig.MigrationError):
        mig.plan_migration({"other": {"kind": "something-else", "version": 6}})


@pytest.mark.skipif(os.name != "posix", reason="POSIX 权限位在非 POSIX 平台无意义")
def test_write_atomic_uses_requested_mode_for_new_files(tmp_path):
    """mkstemp 默认 0600：新文件必须显式 chmod 成调用方给的 mode（0644）。"""
    target = tmp_path / "fresh.json"
    mig._write_atomic(target, b"{}\n", mig.NEW_DOCUMENT_MODE)
    assert (target.stat().st_mode & 0o777) == 0o644
    assert target.read_bytes() == b"{}\n"
    assert list(tmp_path.glob("*.tmp")) == []


# --------------------------------------------------------------------------- #
# CLI 失败关闭：坏目录 / 空目录 / 坏 JSON / 非图 JSON 一律 exit 2、stdout 不撒谎
# --------------------------------------------------------------------------- #
def test_missing_directory_returns_2_in_both_modes(tmp_path, capsys):
    """--graphs-dir 指错（PVC 未挂载 / 路径拼错）不能伪装成空迁移成功。"""
    missing = tmp_path / "missing"
    for extra in ([], ["--apply"]):
        assert mig.main(["--graphs-dir", str(missing)] + extra) == 2
        captured = capsys.readouterr()
        assert captured.out == "", "missing directory must not print a success report"
        assert str(missing) in captured.err


def test_empty_directory_fails_closed_in_both_modes(tmp_path, capsys):
    """空目录 = 指向错误部署目录，dry-run 也按失败处理，避免假成功。"""
    for extra in ([], ["--apply"]):
        assert mig.main(["--graphs-dir", str(tmp_path)] + extra) == 2
        captured = capsys.readouterr()
        assert captured.out == ""
        assert str(tmp_path) in captured.err
        assert "*.json" in captured.err


@pytest.mark.parametrize("stray_payload", ['{"kind": "not-a-graph"}', '[]'])
def test_stray_non_graph_json_fails_closed_without_writing(tmp_path, capsys, stray_payload):
    _write_directory(tmp_path, {"case-grid": _v6("case-grid", conds=("c-a",))})
    (tmp_path / "stray.json").write_text(stray_payload, encoding="utf-8")
    assert mig.main(["--graphs-dir", str(tmp_path), "--apply"]) == 2
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "stray" in captured.err and "不是" in captured.err
    assert _read_directory(tmp_path)["case-grid"]["version"] == 6


def test_invalid_json_fails_closed_without_writing(tmp_path, capsys):
    _write_directory(tmp_path, {"case-grid": _v6("case-grid")})
    (tmp_path / "broken.json").write_text("{not json", encoding="utf-8")
    assert mig.main(["--graphs-dir", str(tmp_path), "--apply"]) == 2
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "broken.json" in captured.err
    assert json.loads((tmp_path / "case-grid.json").read_text(encoding="utf-8"))["version"] == 6


def test_apply_prints_report_only_after_every_write(tmp_path, capsys, monkeypatch):
    """写盘循环中途失败时，stdout 不能已经宣告整批迁移成功。"""
    _write_directory(tmp_path, {"first": _v6("first"), "second": _v6("second")})
    real_write = mig._write_atomic
    written = []

    def flaky_write(path, content, mode):
        written.append(path.name)
        if len(written) == 2:
            raise OSError("disk full")
        real_write(path, content, mode)

    monkeypatch.setattr(mig, "_write_atomic", flaky_write)
    with pytest.raises(OSError, match="disk full"):
        mig.main(["--graphs-dir", str(tmp_path), "--apply"])

    captured = capsys.readouterr()
    assert captured.out == "", "apply report was printed before the write loop finished"
    assert written == ["first.json", "second.json"]
    assert _read_directory(tmp_path)["first"]["version"] == 7
    assert _read_directory(tmp_path)["second"]["version"] == 6, "unwritten file must stay v6"
