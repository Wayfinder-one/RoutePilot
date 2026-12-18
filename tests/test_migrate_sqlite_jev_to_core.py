"""SQLite JEV → Core 目录迁移测试。

旧 SQLite ``jev_services``（外围双事实源）一次性导出为 Core 托管目录
``jev-services.json``（``routepilot-jev-services`` v1）。契约（spec §7.2）：

1. 只读 SQLite 副本；输出只含目录 v1 的非密钥字段；绝不读取/输出旧 ``api_key``
   或 Authorization。
2. ``base_url`` 取指定的 token-factory 地址（不是旧行的 base_url）；``token_id``
   来自逐项显式 ``--map service-id=token-id``，缺映射即中止。
3. 服务级 ``instructions`` 不进入新目录；dry-run 只列出每项自定义指令（旧版默认
   指令不算）；含自定义指令的 ``--apply`` 必须 ``--confirm-retire-instructions``，
   否则 exit 2 且不写。
4. 输出先经 ``JevServiceCatalog.from_dict`` 验证；默认 dry-run，``--apply`` 才写。
"""
from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

from scripts.migrate_sqlite_jev_to_core import (
    LEGACY_DEFAULT_INSTRUCTIONS,
    build_core_catalog,
)

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPT = REPO_ROOT / "scripts" / "migrate_sqlite_jev_to_core.py"

# v6 形态的 jev_services（含旧 api_key 列）——用来证明迁移绝不读取/泄露它。
JEV_SERVICES_DDL = """
CREATE TABLE jev_services (
    id TEXT PRIMARY KEY,
    base_url TEXT NOT NULL,
    model TEXT NOT NULL,
    key_env TEXT NOT NULL DEFAULT '',
    api_key TEXT NOT NULL DEFAULT '',
    timeout_seconds REAL NOT NULL,
    instructions TEXT NOT NULL,
    state_template TEXT NOT NULL,
    input_tokens INTEGER NOT NULL,
    context_tokens INTEGER NOT NULL,
    updated_at TEXT NOT NULL
)
"""

SECRET_KEY = "sk-OLDJEV-must-not-leak-000"


def _row(service_id: str, *, instructions: str = "", **overrides) -> dict:
    row = {
        "id": service_id,
        "base_url": "http://old-jev.example.invalid",
        "model": "d1-2b",
        "key_env": "ROUTER_JEV_API_KEY",
        "api_key": SECRET_KEY,
        "timeout_seconds": 10.0,
        "instructions": instructions,
        "state_template": "【待判断的用户请求】\n{request}",
        "input_tokens": 1024,
        "context_tokens": 4096,
        "updated_at": "2026-12-01T00:00:00+00:00",
    }
    row.update(overrides)
    return row


def _create_db(path: Path, rows: list[dict]) -> None:
    conn = sqlite3.connect(path)
    try:
        conn.execute(JEV_SERVICES_DDL)
        for row in rows:
            conn.execute(
                "INSERT INTO jev_services (id, base_url, model, key_env, api_key, "
                "timeout_seconds, instructions, state_template, input_tokens, "
                "context_tokens, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (row["id"], row["base_url"], row["model"], row["key_env"],
                 row["api_key"], row["timeout_seconds"], row["instructions"],
                 row["state_template"], row["input_tokens"], row["context_tokens"],
                 row["updated_at"]))
        conn.commit()
    finally:
        conn.close()


def _run_cli(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, str(SCRIPT), *args],
        capture_output=True, text=True, timeout=60)


# --------------------------------------------------------------------------- #
# brief Step 4 规定的失败测试（逐字）
# --------------------------------------------------------------------------- #
def test_jev_export_has_explicit_tokens_and_no_secrets():
    rows = [{
        "id": "default", "base_url": "http://old", "model": "d1",
        "timeout_seconds": 10.0, "instructions": "custom",
        "state_template": "{request}", "input_tokens": 1024,
        "context_tokens": 4096, "api_key": "must-not-leak",
    }]
    catalog = build_core_catalog(
        rows,
        token_by_service={"default": 7},
        token_factory_base_url="http://token-factory.test",
    )
    service = catalog["services"][0]
    assert service["token_id"] == 7
    assert service["base_url"] == "http://token-factory.test"
    assert "instructions" not in service
    assert "must-not-leak" not in json.dumps(catalog)
    with pytest.raises(ValueError, match="missing token mapping"):
        build_core_catalog(
            rows, token_by_service={},
            token_factory_base_url="http://token-factory.test",
        )


# --------------------------------------------------------------------------- #
# 纯函数补充契约
# --------------------------------------------------------------------------- #
def test_catalog_passes_jev_service_catalog_validation():
    from router.jev.catalog import JevServiceCatalog
    rows = [_row("default"), _row("secondary", model="d1-2b")]
    catalog = build_core_catalog(
        rows, token_by_service={"default": 7, "secondary": 8},
        token_factory_base_url="http://token-factory.test")
    parsed = JevServiceCatalog.from_dict(catalog)  # 不得抛错
    assert parsed.get("default").token_id == 7
    assert catalog["kind"] == "routepilot-jev-services"
    assert catalog["version"] == 1


def test_catalog_drops_instructions_and_old_base_url():
    rows = [_row("default", instructions="a custom instruction")]
    catalog = build_core_catalog(
        rows, token_by_service={"default": 7},
        token_factory_base_url="http://token-factory.test")
    service = catalog["services"][0]
    assert "instructions" not in service
    assert service["base_url"] == "http://token-factory.test"
    assert "old-jev" not in json.dumps(catalog)
    assert SECRET_KEY not in json.dumps(catalog)


# --------------------------------------------------------------------------- #
# CLI 端到端：真实子进程、dry-run 默认、--apply、退役指令门禁、缺映射、幂等
# --------------------------------------------------------------------------- #
def _cli_args(db: Path, output: Path, *extra: str) -> list[str]:
    return ["--db", str(db), "--output", str(output),
            "--token-factory-base-url", "http://token-factory.test", *extra]


def test_cli_dry_run_reports_custom_instructions_and_does_not_write(tmp_path):
    db = tmp_path / "source.db"
    _create_db(db, [_row("default", instructions="route hard questions to d1")])
    output = tmp_path / "jev-services.json"
    proc = _run_cli(*_cli_args(db, output, "--map", "default=7"))
    assert proc.returncode == 0, proc.stderr
    assert not output.exists(), "dry-run 不得写输出"
    assert "dry-run" in proc.stderr
    report = json.loads(proc.stdout)
    retired = [item for item in report["report"]
               if item.get("code") == "retire_instructions"]
    assert [item["service_id"] for item in retired] == ["default"]


def test_cli_apply_writes_catalog_without_secrets(tmp_path):
    db = tmp_path / "source.db"
    _create_db(db, [_row("default")])  # 默认（空）指令：无需退役确认
    output = tmp_path / "jev-services.json"
    proc = _run_cli(*_cli_args(db, output, "--map", "default=7", "--apply"))
    assert proc.returncode == 0, proc.stderr
    assert output.exists()
    catalog = json.loads(output.read_text(encoding="utf-8"))
    assert catalog["kind"] == "routepilot-jev-services"
    assert catalog["version"] == 1
    service = catalog["services"][0]
    assert service["token_id"] == 7
    assert service["base_url"] == "http://token-factory.test"
    text = output.read_text(encoding="utf-8")
    assert SECRET_KEY not in text
    assert "instructions" not in service
    assert "old-jev" not in text


def test_legacy_default_instructions_is_the_exact_oss_baseline_string():
    """旧版出厂默认指令必须与 OSS baseline 逐字一致（老库普遍原样保留）。"""
    assert LEGACY_DEFAULT_INSTRUCTIONS == (
        "你是一个模型路由器。下面是一条用户请求，请根据每个模型的能力说明，"
        "选择最合适处理这条请求的模型。")


def test_cli_legacy_default_instructions_need_no_retire_confirmation(tmp_path):
    """旧版默认 instructions（含前后空白）不算自定义：dry-run 不报退役，
    ``--apply`` 不带 ``--confirm-retire-instructions`` 也能写盘。"""
    db = tmp_path / "source.db"
    _create_db(db, [_row(
        "default", instructions=f"  {LEGACY_DEFAULT_INSTRUCTIONS} \n")])
    output = tmp_path / "jev-services.json"

    dry = _run_cli(*_cli_args(db, output, "--map", "default=7"))
    assert dry.returncode == 0, dry.stderr
    assert not output.exists(), "dry-run 不得写输出"
    report = json.loads(dry.stdout)
    assert report["report"] == [], "旧版默认指令不得出现在 retire_instructions 报告"
    assert "retire_instructions" not in dry.stdout

    applied = _run_cli(*_cli_args(db, output, "--map", "default=7", "--apply"))
    assert applied.returncode == 0, applied.stderr
    assert output.exists()
    catalog = json.loads(output.read_text(encoding="utf-8"))
    assert catalog["kind"] == "routepilot-jev-services"
    assert catalog["services"][0]["token_id"] == 7
    assert "instructions" not in catalog["services"][0]
    assert SECRET_KEY not in output.read_text(encoding="utf-8")


def test_cli_apply_requires_confirm_retire_for_custom_instructions(tmp_path):
    db = tmp_path / "source.db"
    _create_db(db, [_row("default", instructions="keep me")])
    output = tmp_path / "jev-services.json"
    proc = _run_cli(*_cli_args(db, output, "--map", "default=7", "--apply"))
    assert proc.returncode == 2
    assert not output.exists(), "未确认退役指令时不得写输出"
    assert "--confirm-retire-instructions" in proc.stderr


def test_cli_apply_with_confirm_retire_writes(tmp_path):
    db = tmp_path / "source.db"
    _create_db(db, [_row("default", instructions="keep me")])
    output = tmp_path / "jev-services.json"
    proc = _run_cli(*_cli_args(db, output, "--map", "default=7",
                               "--apply", "--confirm-retire-instructions"))
    assert proc.returncode == 0, proc.stderr
    assert output.exists()
    service = json.loads(output.read_text(encoding="utf-8"))["services"][0]
    assert "instructions" not in service
    assert SECRET_KEY not in output.read_text(encoding="utf-8")


def test_cli_missing_token_mapping_aborts_without_writing(tmp_path):
    db = tmp_path / "source.db"
    _create_db(db, [_row("default"), _row("secondary")])
    output = tmp_path / "jev-services.json"
    # 只映射 default，漏掉 secondary → 中止、零输出
    proc = _run_cli(*_cli_args(db, output, "--map", "default=7", "--apply"))
    assert proc.returncode != 0
    assert not output.exists()
    assert "missing token mapping" in proc.stderr


def test_cli_second_run_is_noop(tmp_path):
    db = tmp_path / "source.db"
    _create_db(db, [_row("default")])
    output = tmp_path / "jev-services.json"
    first = _run_cli(*_cli_args(db, output, "--map", "default=7", "--apply"))
    assert first.returncode == 0, first.stderr
    after_first = output.read_bytes()
    second = _run_cli(*_cli_args(db, output, "--map", "default=7", "--apply"))
    assert second.returncode == 0, second.stderr
    assert output.read_bytes() == after_first, "第二次运行改写了已生成的目录文件"


def test_cli_preserves_existing_output_mode(tmp_path):
    db = tmp_path / "source.db"
    _create_db(db, [_row("default")])
    output = tmp_path / "jev-services.json"
    output.write_text("{}", encoding="utf-8")
    os.chmod(output, 0o640)
    proc = _run_cli(*_cli_args(db, output, "--map", "default=7", "--apply"))
    assert proc.returncode == 0, proc.stderr
    assert output.stat().st_mode & 0o777 == 0o640


@pytest.mark.skipif(os.name != "posix" or hasattr(os, "geteuid") and os.geteuid() == 0,
                    reason="需要非 root 才能用只读目录制造写盘失败")
def test_cli_write_failure_is_reported(tmp_path):
    db = tmp_path / "source.db"
    _create_db(db, [_row("default")])
    out_dir = tmp_path / "out"
    out_dir.mkdir()
    output = out_dir / "jev-services.json"
    os.chmod(out_dir, 0o555)  # 目录只读：mkstemp 建临时文件必然失败
    try:
        proc = _run_cli(*_cli_args(db, output, "--map", "default=7", "--apply"))
        assert proc.returncode != 0
        assert proc.stderr.strip(), "写盘失败必须报告原因"
    finally:
        os.chmod(out_dir, 0o755)
