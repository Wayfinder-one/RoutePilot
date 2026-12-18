"""v4 → v5 图文档迁移脚本：显式映射、整批校验、全有或全无。

迁移是升级路径的一部分：服务端只接受 v5，线上存量 v4 文档必须先转换。测试
锁定四类产品契约：

1. 部门 → 令牌是**显式映射**：没有映射的部门必须报错，绝不静默丢弃；
2. 整批不变量与服务端一致：启用图必须有令牌、令牌唯一、唯一默认图；
3. 全有或全无：任何一份文档不合法时一份都不写；
4. 幂等：第二次运行是 no-op，且写盘结果是 canonical v5。
"""
from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPT = REPO_ROOT / "scripts" / "migrate_v4_to_v5_graphs.py"


def v4_document(*, name="图", departments=None, enabled=False, default=False,
                description="") -> dict:
    """最小合法 v4 文档（root 是 start→target 的直连图）。"""
    return {
        "kind": "sr-routing-graph",
        "version": 4,
        "name": name,
        "description": description,
        "departments": list(departments or []),
        "enabled": enabled,
        "default": default,
        "timezone": "Asia/Shanghai",
        "sticky": {"enabled": False, "ttl_seconds": 1800},
        "root": {
            "id": "root",
            "type": "graph",
            "nodes": [
                {"id": "start", "type": "start"},
                {"id": "t1", "type": "target", "priority": 1,
                 "models": [{"model": "fast", "reasoning": None}]},
            ],
            "edges": [{"id": "e1", "source": "start", "source_port": "out",
                       "target": "t1", "target_port": "in_1", "condition": None}],
            "error_fallback": "t1",
        },
        "backends": {
            "providers": [{"name": "local", "base_url": "http://xf/v1",
                           "key_env": "", "reasoning_format": "openai"}],
            "models": [{"id": "fast", "upstream": "fast", "provider": "local",
                        "profile": {}}],
        },
        "jev": None,
        "jev_window": {"input_tokens": 1024, "context_tokens": 4096},
        "time_periods": [],
    }


def write(path: Path, document: dict) -> Path:
    path.write_text(json.dumps(document, ensure_ascii=False, indent=2) + "\n",
                    encoding="utf-8")
    return path


def run(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run([sys.executable, str(SCRIPT), *args],
                          capture_output=True, text=True, cwd=REPO_ROOT)


def test_dry_run_prints_the_plan_without_touching_files(tmp_path):
    path = write(tmp_path / "finance.json",
                 v4_document(departments=["财务部", "法务部"], enabled=True, default=True))
    before = path.read_text(encoding="utf-8")

    result = run("--dir", str(tmp_path), "--map", "财务部=2", "--map", "法务部=3")
    assert result.returncode == 0, result.stderr
    assert "改写" in result.stdout and "未写盘" in result.stdout
    assert "token_ids=[2, 3]" in result.stdout
    assert path.read_text(encoding="utf-8") == before, "dry-run rewrote the file"


def test_write_produces_canonical_v5_and_is_idempotent(tmp_path):
    path = write(tmp_path / "finance.json",
                 v4_document(name="财务图", departments=["财务部", "法务部"], enabled=True))
    result = run("--dir", str(tmp_path), "--map", "财务部=2", "--map", "法务部=3", "--write")
    assert result.returncode == 0, result.stderr

    document = json.loads(path.read_text(encoding="utf-8"))
    assert document["version"] == 5
    assert document["token_ids"] == [2, 3]
    assert "departments" not in document
    assert document["name"] == "财务图"
    assert document["enabled"] is True

    # 迁移工具冻结为 v5 语义（v6 运行时不再解析 v5）：直接断言迁移后的 dict
    # 形状——version/token_ids 保留 v5，departments 已删除。
    assert document["version"] == 5
    assert document["token_ids"] == [2, 3]
    assert "departments" not in document

    first = path.read_bytes()
    second = run("--dir", str(tmp_path), "--map", "财务部=2", "--map", "法务部=3", "--write")
    assert second.returncode == 0, second.stderr
    assert "跳过（已是 v5）" in second.stdout
    assert path.read_bytes() == first, "the second run rewrote an already-v5 file"


@pytest.mark.parametrize("mode", [0o640, 0o600, 0o644])
def test_write_preserves_source_file_mode(tmp_path, mode):
    """迁移写盘保留源文件权限：``mkstemp`` 默认 0600，不能让 core（其它 UID）读不到图。"""
    path = write(tmp_path / "finance.json",
                 v4_document(departments=["财务部"], enabled=True, default=True))
    os.chmod(path, mode)

    result = run("--dir", str(tmp_path), "--map", "财务部=2", "--write")

    assert result.returncode == 0, result.stderr
    actual = stat.S_IMODE(path.stat().st_mode)
    assert actual == mode, f"migration dropped source file mode: {oct(actual)}"
    document = json.loads(path.read_text(encoding="utf-8"))
    assert document["version"] == 5
    assert document["token_ids"] == [2]


def test_unmapped_department_aborts_without_writing(tmp_path):
    path = write(tmp_path / "power.json",
                 v4_document(departments=["运检部", "调度中心"]))
    before = path.read_text(encoding="utf-8")

    result = run("--dir", str(tmp_path), "--map", "运检部=2", "--write")
    assert result.returncode == 2
    assert "调度中心" in result.stderr and "--map" in result.stderr
    assert path.read_text(encoding="utf-8") == before, "a failed run wrote a file"


def test_enabled_graph_without_departments_requires_default_token(tmp_path):
    write(tmp_path / "main.json", v4_document(enabled=True, default=True))
    result = run("--dir", str(tmp_path), "--map", "财务部=2", "--write")
    assert result.returncode == 2
    assert "--default-token" in result.stderr

    result = run("--dir", str(tmp_path), "--map", "财务部=2",
                 "--default-token", "5", "--write")
    assert result.returncode == 0, result.stderr
    document = json.loads((tmp_path / "main.json").read_text(encoding="utf-8"))
    assert document["token_ids"] == [5]


def test_route_set_invariants_are_checked_across_files(tmp_path):
    write(tmp_path / "a.json", v4_document(name="A", departments=["财务部"],
                                           enabled=True, default=True))
    write(tmp_path / "b.json", v4_document(name="B", departments=["法务部"], enabled=True))

    # 两个部门映射到同一个令牌 → 与同时启用的两张图冲突。
    result = run("--dir", str(tmp_path), "--map", "财务部=2", "--map", "法务部=2", "--write")
    assert result.returncode == 2
    assert "令牌被多张启用图共用" in result.stderr

    # 两张默认图同样非法。
    write(tmp_path / "b.json", v4_document(name="B", departments=["法务部"],
                                           enabled=True, default=True))
    result = run("--dir", str(tmp_path), "--map", "财务部=2", "--map", "法务部=3", "--write")
    assert result.returncode == 2
    assert "多张默认图" in result.stderr


def test_default_graph_must_stay_enabled(tmp_path):
    write(tmp_path / "a.json", v4_document(enabled=False, default=True))
    result = run("--dir", str(tmp_path), "--map", "财务部=2", "--write")
    assert result.returncode == 2
    assert "default=true 但 enabled=false" in result.stderr


def test_v5_documents_are_skipped_and_version_is_validated(tmp_path):
    document = v4_document()
    document["version"] = 5
    document["token_ids"] = [7]
    document.pop("departments")
    write(tmp_path / "already.json", document)
    result = run("--dir", str(tmp_path), "--map", "财务部=2")
    assert result.returncode == 0, result.stderr
    assert "跳过（已是 v5）" in result.stdout

    broken = v4_document()
    broken["version"] = 3
    write(tmp_path / "old.json", broken)
    result = run("--dir", str(tmp_path), "--map", "财务部=2")
    assert result.returncode == 2
    assert "只支持 v4 → v5" in result.stderr


def test_duplicate_map_target_is_rejected(tmp_path):
    result = run("--dir", str(tmp_path), "--map", "财务部=2", "--map", "财务部=3")
    assert result.returncode == 2
    assert "两个不同令牌" in result.stderr


@pytest.mark.parametrize("args, message", [
    (["--map", "财务部"], "部门=令牌ID"),
    (["--map", "财务部=x"], "不是整数"),
    (["--map", "财务部=0"], "超出"),
    (["--map", "=2"], "部门=令牌ID"),
])
def test_invalid_map_forms_are_rejected(args, message, tmp_path):
    write(tmp_path / "a.json", v4_document())
    result = run("--dir", str(tmp_path), *args)
    assert result.returncode == 2
    assert message in result.stderr
