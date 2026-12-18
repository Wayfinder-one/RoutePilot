#!/usr/bin/env python3
"""把 v4 决策图文档迁移到 v5（departments → token_ids）。

v5 的选图键是 token-factory 令牌 ID，不再有 ``departments`` 字段。线上/旧导出
的图都是 v4，本脚本把目录里的文档一次性改写为 v5，并在写盘前校验整份路由集
不变量（启用图必须绑定令牌、令牌全局唯一、唯一默认图）。

用法::

    # 只看计划，不写盘（默认）
    python scripts/migrate_v4_to_v5_graphs.py \
        --dir routing-graph/graphs \
        --map 财务部=2 --map 法务部=3 --map 运检部=2 --map 调度中心=3

    # 确认后写盘（原子替换，逐文件校验）
    python scripts/migrate_v4_to_v5_graphs.py --dir routing-graph/graphs \
        --map ... --write

规则：

- 部门 → 令牌映射由 ``--map`` 显式给出：一个部门映射到一个令牌 ID；多个部门可以
  映射到同一个令牌（合并）；**没有映射的部门直接报错**，绝不猜。
- 没绑定任何部门的图仍是 ``token_ids: []``；如果它还处于启用态，必须用
  ``--default-token`` 指定一个兜底令牌，否则脚本报错（v5 不允许启用图无令牌）。
- 全有或全无：任何一份文档不合法（结构、映射缺失、跨图令牌冲突、多默认图），
  脚本只在内存里算出结果并不写盘，退出码 2。
- ``--write`` 用 canonical v5 序列化覆盖原文件（保持 ``kind/version/...`` 字段
  顺序、2 空格缩进、末尾换行），因此第二次运行是 no-op。
"""
from __future__ import annotations

import argparse
import json
import os
import stat
import sys
import tempfile
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
KIND = "sr-routing-graph"
MAX_TOKEN_ID = 2 ** 31 - 1


class MigrationError(Exception):
    """迁移前置条件不满足：整批不写盘。"""


def parse_map(values: list[str]) -> dict[str, int]:
    mapping: dict[str, int] = {}
    for raw in values:
        department, sep, token = raw.partition("=")
        department = department.strip()
        if not sep or not department:
            raise MigrationError(f"--map 需要 部门=令牌ID 形式，收到：{raw!r}")
        try:
            token_id = int(token.strip())
        except ValueError:
            raise MigrationError(f"--map 的令牌 ID 不是整数：{raw!r}") from None
        if not 1 <= token_id <= MAX_TOKEN_ID:
            raise MigrationError(f"--map 的令牌 ID 超出 1..{MAX_TOKEN_ID}：{raw!r}")
        if mapping.get(department, token_id) != token_id:
            raise MigrationError(
                f"部门 {department!r} 被映射到两个不同令牌（{mapping[department]} / {token_id}）")
        mapping[department] = token_id
    if not mapping:
        raise MigrationError("至少需要一个 --map 部门=令牌ID")
    return mapping


def token_ids_for(raw_departments, mapping: dict[str, int], *, tree_id: str) -> list[int]:
    if raw_departments is None:
        return []
    if not isinstance(raw_departments, list):
        raise MigrationError(f"{tree_id}: departments 不是数组")
    tokens: set[int] = set()
    for department in raw_departments:
        if not isinstance(department, str):
            raise MigrationError(f"{tree_id}: departments 含非字符串项 {department!r}")
        key = department.strip()
        if not key:
            continue
        if key not in mapping:
            raise MigrationError(
                f"{tree_id}: 部门 {key!r} 没有 --map 映射；先补映射再迁移（不会静默丢弃）")
        tokens.add(mapping[key])
    return sorted(tokens)


def migrate_document(path: Path, raw: dict, mapping: dict[str, int],
                     default_token: int | None) -> tuple[dict, bool]:
    """返回 (v5 文档 dict, 是否发生变化)。已经是 v5 的文档原样返回。"""
    tree_id = path.stem
    if raw.get("kind") != KIND:
        raise MigrationError(f"{tree_id}: kind 不是 {KIND}")
    version = raw.get("version")
    if version == 5:
        return raw, False
    if version != 4:
        raise MigrationError(f"{tree_id}: 只支持 v4 → v5，收到 version={version!r}")
    if "token_ids" in raw:
        raise MigrationError(f"{tree_id}: v4 文档不应含 token_ids")
    document = {key: value for key, value in raw.items() if key != "departments"}
    token_ids = token_ids_for(raw.get("departments"), mapping, tree_id=tree_id)
    enabled = raw.get("enabled") is True
    if enabled and not token_ids:
        if default_token is None:
            raise MigrationError(
                f"{tree_id}: 该图处于启用态且没有部门映射；请用 --default-token 指定兜底令牌")
        token_ids = [default_token]
    document["version"] = 5
    document["token_ids"] = token_ids
    return document, True


def validate_route_set(documents: dict[str, dict]) -> None:
    """按服务端同一组不变量校验整批文档：唯一默认、启用图有令牌、令牌不重复。"""
    defaults: list[str] = []
    bound: dict[int, list[str]] = {}
    for tree_id, document in documents.items():
        enabled = document.get("enabled") is True
        if document.get("default") is True:
            if not enabled:
                raise MigrationError(f"{tree_id}: default=true 但 enabled=false")
            defaults.append(tree_id)
        token_ids = document.get("token_ids") or []
        if not isinstance(token_ids, list):
            raise MigrationError(f"{tree_id}: token_ids 不是数组")
        if enabled and not token_ids:
            raise MigrationError(f"{tree_id}: 启用图必须至少绑定一个令牌")
        if enabled:
            for token_id in token_ids:
                bound.setdefault(token_id, []).append(tree_id)
    if len(defaults) > 1:
        raise MigrationError("发现多张默认图：" + "、".join(sorted(defaults)))
    conflicts = {token: trees for token, trees in bound.items() if len(trees) > 1}
    if conflicts:
        detail = "; ".join(
            f"#{token} → {', '.join(sorted(trees))}" for token, trees in sorted(conflicts.items()))
        raise MigrationError("令牌被多张启用图共用：" + detail)


def canonical_bytes(tree_id: str, document: dict, path: Path) -> bytes:
    """v5 冻结序列化：迁移工具不再依赖运行时文档解析器（v6 已不认 v5）。"""
    payload = dict(document)
    payload.setdefault("description", "")
    required = ("kind", "version", "name", "enabled", "default", "token_ids",
                "timezone", "sticky", "root")
    missing = [field for field in required if field not in payload]
    if missing:
        raise MigrationError(f"{tree_id}: 迁移后文档缺少字段 {missing}")
    if payload.get("version") != 5:
        raise MigrationError(f"{tree_id}: 迁移后 version 必须是 5")
    return (json.dumps(payload, ensure_ascii=False, indent=2,
                       allow_nan=False) + "\n").encode("utf-8")


def write_atomic(path: Path, content: bytes) -> None:
    # mkstemp 默认 0600：迁移必须沿用源文件权限，否则以其它 UID 运行的 core
    # （如容器里的 10001）会读不到图文档。
    mode = stat.S_IMODE(path.stat().st_mode)
    handle, temp = tempfile.mkstemp(dir=str(path.parent), prefix=path.name + ".", suffix=".tmp")
    try:
        with os.fdopen(handle, "wb") as stream:
            stream.write(content)
        os.chmod(temp, mode)
        os.replace(temp, path)
    except BaseException:
        Path(temp).unlink(missing_ok=True)
        raise


def collect(paths: list[Path], directory: Path | None) -> list[Path]:
    files = list(paths)
    if directory is not None:
        if not directory.is_dir():
            raise MigrationError(f"--dir 不是目录：{directory}")
        files.extend(sorted(directory.glob("*.json")))
    unique = sorted({path.resolve() for path in files})
    if not unique:
        raise MigrationError("没有找到任何 .json 图文档（用 --dir 或直接列出文件）")
    return unique


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="把 sr-routing-graph v4 文档迁移到 v5（departments → token_ids）")
    parser.add_argument("files", nargs="*", type=Path, help="要迁移的图文档（可省略）")
    parser.add_argument("--dir", type=Path, default=None, help="图文档目录（*.json）")
    parser.add_argument("--map", dest="maps", action="append", default=[], metavar="部门=令牌ID",
                        help="部门 → 令牌映射；可重复")
    parser.add_argument("--default-token", type=int, default=None,
                        help="给「启用但没有部门」的图用的兜底令牌 ID")
    parser.add_argument("--write", action="store_true", help="确认写盘（默认只打印计划）")
    parser.add_argument("--json", action="store_true", help="以 JSON 输出计划（便于脚本调用）")
    args = parser.parse_args(argv)

    try:
        mapping = parse_map(args.maps)
        if args.default_token is not None and not 1 <= args.default_token <= MAX_TOKEN_ID:
            raise MigrationError(f"--default-token 超出 1..{MAX_TOKEN_ID}")
        paths = collect(args.files, args.dir)
        documents: dict[str, dict] = {}
        changed: dict[str, bool] = {}
        raw_of: dict[str, dict] = {}
        for path in paths:
            try:
                raw = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError) as exc:
                raise MigrationError(f"{path.name}: 读取/解析失败：{exc}") from exc
            if not isinstance(raw, dict):
                raise MigrationError(f"{path.name}: 文档必须是 JSON 对象")
            tree_id = path.stem
            if tree_id in documents:
                raise MigrationError(f"重复的图 ID：{tree_id}")
            document, did_change = migrate_document(path, raw, mapping, args.default_token)
            documents[tree_id] = document
            changed[tree_id] = did_change
            raw_of[tree_id] = raw
        validate_route_set(documents)
        outputs = {tree_id: canonical_bytes(tree_id, document, Path(tree_id + ".json"))
                   for tree_id, document in documents.items()}
    except MigrationError as exc:
        print(f"迁移中止（未写盘）：{exc}", file=sys.stderr)
        return 2

    plan = []
    for path in paths:
        tree_id = path.stem
        raw = raw_of[tree_id]
        plan.append({
            "file": str(path),
            "tree_id": tree_id,
            "from_version": raw.get("version"),
            "departments": raw.get("departments") or [],
            "token_ids": documents[tree_id].get("token_ids", []),
            "enabled": documents[tree_id].get("enabled") is True,
            "changed": changed[tree_id],
        })
    if args.json:
        print(json.dumps({"write": bool(args.write), "plan": plan}, ensure_ascii=False, indent=2))
    else:
        for item in plan:
            state = "改写" if item["changed"] else "跳过（已是 v5）"
            print(f"{state}: {item['tree_id']}  departments={item['departments']}"
                  f" → token_ids={item['token_ids']}"
                  f"{'  [启用]' if item['enabled'] else ''}")
        print(f"共 {len(plan)} 份文档，{sum(1 for item in plan if item['changed'])} 份需要改写；"
              f"{'已写盘' if args.write else '未写盘（加 --write 生效）'}")
    if not args.write:
        return 0
    for path in paths:
        tree_id = path.stem
        if not changed[tree_id]:
            continue
        write_atomic(path, outputs[tree_id])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
