#!/usr/bin/env python3
"""把旧 SQLite ``jev_services`` 导出为 Core 托管的 JEV 服务目录（只读、可审计）。

外围曾是 JEV 的双事实源之一：SQLite ``jev_services``（含旧 ``api_key``）+ 持久
``breaker``。Core 接管后，JEV 只通过目录 ``token_id` 向 token-factory 取 Key。本
脚本把旧目录一次性导出为 Core 的 ``jev-services.json``（``routepilot-jev-services``
v1），规则（spec §7.2）：

- 输入是**只读 SQLite 副本**：先复制到临时目录再以 ``mode=ro`` 打开，源库绝不改写。
- 输出只含目录 v1 的非密钥字段（``SERVICE_FIELDS`` 白名单）；**绝不读取或输出**
  旧 ``api_key`` / ``key_env`` / Authorization。
- ``base_url`` 取指定的 token-factory 地址（``--token-factory-base-url``），不是旧行
  的 base_url；``token_id`` 来自逐项显式 ``--map service-id=token-id``，每个待迁移
  服务都必须映射，缺映射即整批中止。
- 服务级 ``instructions`` 不再进入新目录。旧版外围的出厂默认指令
  （``LEGACY_DEFAULT_INSTRUCTIONS``）不是自定义配置：空字符串/纯空白与旧版默认值都
  不需要确认。只有运维真正写过的自定义指令才在 dry-run 的 ``retire_instructions``
  中列出，且含自定义指令的 ``--apply`` 必须显式 ``--confirm-retire-instructions``，
  否则 exit 2 且不写输出。
- 输出先经 ``JevServiceCatalog.from_dict`` 严格校验（build_core_catalog 内部即校验），
  校验通过才允许写盘；SQLite schema v8 删除旧 ``jev_services``/``breaker`` 是
  ``router/store/db.py`` 的后续步骤，本脚本只产出并校验目录、不触碰库表。
- 默认 dry-run；``--apply`` 才写盘（临时文件 + ``os.replace``，已存在则保留 mode）。
  幂等：输出内容未变化时第二次运行不再改写。
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import sqlite3
import sys
import tempfile
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from router.jev.catalog import (  # noqa: E402
    CATALOG_KIND, CATALOG_VERSION, JevServiceCatalog)

#: 新建输出文件的权限（已存在则沿用源 mode）。
NEW_DOCUMENT_MODE = 0o644

#: 从旧 jev_services 读取的非密钥列——绝不含 api_key / key_env / base_url / updated_at。
#: ``instructions`` 读入只用于退役检查，build_core_catalog 不会把它写进目录。
_SOURCE_COLUMNS = ("id", "model", "timeout_seconds", "state_template",
                   "input_tokens", "context_tokens", "instructions")

#: 旧版外围的出厂服务级指令（OSS baseline ``e8ab10db`` ``router/jev/config.py``
#: ``DEFAULT_INSTRUCTIONS``）。旧库里的这一行只是默认值而非运维自定义配置，退役
#: 它不需要 ``--confirm-retire-instructions``。
LEGACY_DEFAULT_INSTRUCTIONS = (
    "你是一个模型路由器。下面是一条用户请求，请根据每个模型的能力说明，"
    "选择最合适处理这条请求的模型。"
)


class MigrationError(RuntimeError):
    pass


def build_core_catalog(rows: list[dict], *, token_by_service: dict[str, int],
                       token_factory_base_url: str) -> dict:
    """纯函数：旧 jev_services 行 → Core 目录 v1 dict（只含非密钥字段）。

    ``token_by_service`` 把服务 id 映射到 token-factory 令牌 id；任何服务缺映射都
    抛 ``ValueError``（整批失败）。``base_url`` 一律取 ``token_factory_base_url``。
    返回的目录在返回前已经 ``JevServiceCatalog.from_dict`` 严格校验。
    """
    services: list[dict] = []
    for row in rows:
        service_id = row.get("id")
        if not isinstance(service_id, str) or not service_id.strip():
            raise ValueError(f"invalid JEV service id: {service_id!r}")
        if service_id not in token_by_service:
            raise ValueError(
                f"missing token mapping for JEV service {service_id!r}；"
                f"必须显式 --map {service_id}=<token-id>")
        services.append({
            "id": service_id,
            "token_id": token_by_service[service_id],
            "base_url": token_factory_base_url,
            "model": row.get("model"),
            "timeout_seconds": row.get("timeout_seconds"),
            "state_template": row.get("state_template"),
            "input_tokens": row.get("input_tokens"),
            "context_tokens": row.get("context_tokens"),
        })
    services.sort(key=lambda item: item["id"])
    catalog = {"kind": CATALOG_KIND, "version": CATALOG_VERSION,
               "services": services}
    # 输出必须先通过目录严格校验（kind/version/字段白名单/令牌范围/窗口/模板）。
    JevServiceCatalog.from_dict(catalog)
    return catalog


def _is_custom_instruction(instructions: object) -> bool:
    """非默认指令 = 去空白后非空，且不等于旧版出厂默认指令。

    空指令没有内容可退役；旧版默认 ``LEGACY_DEFAULT_INSTRUCTIONS`` 是出厂值，老库
    通常原样保留，不应要求运维显式确认。只有真正自定义过的指令才需要确认退役。
    """
    if not isinstance(instructions, str):
        return False
    stripped = instructions.strip()
    return bool(stripped) and stripped != LEGACY_DEFAULT_INSTRUCTIONS


def _read_jev_rows(db_path: str) -> list[dict]:
    """只读 SQLite 副本里读取 jev_services 的非密钥列（绝不读 api_key）。"""
    source = Path(db_path)
    if not source.is_file():
        raise MigrationError(f"--db 不存在或不是文件：{db_path}")
    with tempfile.TemporaryDirectory() as tmpdir:
        copy_path = Path(tmpdir) / "jev-source.sqlite"
        shutil.copy(source, copy_path)
        for suffix in ("-wal", "-shm"):
            extra = Path(str(source) + suffix)
            if extra.exists():
                shutil.copy(extra, Path(str(copy_path) + suffix))
        conn = sqlite3.connect(f"file:{copy_path}?mode=ro", uri=True)
        conn.row_factory = sqlite3.Row
        try:
            tables = {row[0] for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'")}
            if "jev_services" not in tables:
                raise MigrationError("源 SQLite 没有 jev_services 表")
            columns = {row[1] for row in conn.execute("PRAGMA table_info(jev_services)")}
            missing = [name for name in _SOURCE_COLUMNS if name not in columns]
            if missing:
                raise MigrationError(
                    f"jev_services 缺少列：{', '.join(missing)}")
            select = ", ".join(_SOURCE_COLUMNS)
            return [dict(row) for row in conn.execute(
                f"SELECT {select} FROM jev_services ORDER BY id")]
        finally:
            conn.close()


def _parse_token_maps(map_args: list[str]) -> dict[str, int]:
    token_by_service: dict[str, int] = {}
    for item in map_args or []:
        service_id, sep, value = item.partition("=")
        if not sep or not service_id or not value:
            raise MigrationError(f"--map 需要 service-id=token-id 格式，得到 {item!r}")
        if service_id in token_by_service:
            raise MigrationError(f"duplicate --map：{service_id!r} 出现多次（重复冲突）")
        try:
            token_id = int(value)
        except ValueError:
            raise MigrationError(
                f"--map {service_id!r} 的 token-id 必须是整数，得到 {value!r}") from None
        token_by_service[service_id] = token_id
    return token_by_service


def _write_atomic(path: Path, content: bytes, mode: int) -> None:
    handle, temp = tempfile.mkstemp(dir=str(path.parent), prefix=path.name + ".",
                                    suffix=".tmp")
    try:
        with os.fdopen(handle, "wb") as stream:
            stream.write(content)
        os.chmod(temp, mode)
        os.replace(temp, path)
    except BaseException:
        Path(temp).unlink(missing_ok=True)
        raise


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="把旧 SQLite jev_services 导出为 Core JEV 服务目录 "
                    "jev-services.json（默认 dry-run，--apply 才写盘）")
    parser.add_argument("--db", required=True, help="源 SQLite 路径（只读副本读取）")
    parser.add_argument("--output", required=True, help="输出 jev-services.json 路径")
    parser.add_argument("--token-factory-base-url", required=True,
                        help="目录 base_url 统一取的 token-factory 地址")
    parser.add_argument("--map", action="append", default=[],
                        metavar="SERVICE=TOKEN_ID",
                        help="服务→令牌显式映射，可重复；每个服务都必须给出")
    parser.add_argument("--apply", action="store_true",
                        help="写盘（默认 dry-run 只打印计划）")
    parser.add_argument("--confirm-retire-instructions", action="store_true",
                        help="确认退役自定义服务级 instructions（含自定义指令时必需；"
                             "旧版默认指令不算）")
    args = parser.parse_args(argv)

    try:
        rows = _read_jev_rows(args.db)
        token_by_service = _parse_token_maps(args.map)
    except MigrationError as exc:
        print(f"错误：{exc}", file=sys.stderr)
        return 2

    custom = [(row["id"], row.get("instructions") or "") for row in rows
              if _is_custom_instruction(row.get("instructions"))]

    try:
        catalog = build_core_catalog(
            rows, token_by_service=token_by_service,
            token_factory_base_url=args.token_factory_base_url)
    except ValueError as exc:
        print(f"错误：{exc}", file=sys.stderr)
        return 2

    report = json.dumps({
        "output": str(args.output),
        "services": [{"service_id": item["id"], "token_id": item["token_id"],
                      "base_url": item["base_url"]} for item in catalog["services"]],
        "report": [{"service_id": service_id, "code": "retire_instructions",
                    "instructions": instructions} for service_id, instructions in custom],
    }, ensure_ascii=False, indent=2)

    if not args.apply:
        print(report)
        if custom:
            print(f"dry-run：{len(custom)} 个服务带自定义 instructions，将不再进入新目录；"
                  "确认后加 --apply --confirm-retire-instructions 才会写盘", file=sys.stderr)
        else:
            print("dry-run：加 --apply 写盘", file=sys.stderr)
        return 0

    if custom and not args.confirm_retire_instructions:
        names = ", ".join(service_id for service_id, _ in custom)
        print(f"错误：{len(custom)} 个服务带自定义 instructions（{names}），"
              "退役它们需要显式 --confirm-retire-instructions；未写盘", file=sys.stderr)
        return 2

    content = (json.dumps(catalog, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    output = Path(args.output)
    try:
        if output.exists():
            if output.read_bytes() == content:
                print(report)  # 内容未变化：幂等 no-op
                return 0
            mode = output.stat().st_mode & 0o777
        else:
            mode = NEW_DOCUMENT_MODE
        _write_atomic(output, content, mode)
    except OSError as exc:
        print(f"错误：写盘失败 {output}：{exc}", file=sys.stderr)
        return 2
    print(report)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
