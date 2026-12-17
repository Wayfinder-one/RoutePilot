#!/usr/bin/env python3
"""把 v6 决策图文档迁移到 v7（单根流程契约：浮空 condition 自动接 start）。

规则（spec §7）：
- version 6 → 7；文档格式零新增。
- 每个入度为 0 的 condition 加一条 start→in_1 边（id ``e-auto-start-<cond>``，
  冲突追加 -2/-3）；error_fallback 引用的 target 豁免、不自动加边。
- 写盘前逐份跑 v7 ``validate_graph_structure``（真校验器，不自写第二套）；
  仍有不可达节点 → 中止并报告（node_unreachable 清单），不写盘。
- dry-run 默认；``--apply`` 原子替换并保留源文件 mode（新文件 0644）；幂等。
- 报告 JSON 走 stdout（无 --report 参数，落档自行重定向）。

必须在带 v7 代码的环境运行：repo 检出（测试）或 v7 镜像 pod（163 现场）。
"""
from __future__ import annotations

import argparse
import json
import sys
import tempfile
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from router.routing.graph.validate import validate_graph_structure  # noqa: E402

NEW_DOCUMENT_MODE = 0o644


class MigrationError(RuntimeError):
    pass


def _floating_conditions(raw: dict) -> list[str]:
    nodes = {n.get("id"): n for n in raw.get("root", {}).get("nodes", [])}
    indeg = {key: 0 for key in nodes}
    for edge in raw.get("root", {}).get("edges", []):
        if edge.get("target") in indeg:
            indeg[edge["target"]] += 1
    return sorted(key for key, node in nodes.items()
                  if node.get("type") == "condition" and indeg[key] == 0)


def _v7_document(raw: dict) -> dict:
    document = dict(raw)
    document["version"] = 7
    return document


def _auto_edges(raw: dict, taken_ids: set[str]) -> list[dict]:
    edges = []
    for cond in _floating_conditions(raw):
        base = f"e-auto-start-{cond}"
        edge_id = base
        suffix = 2
        while edge_id in taken_ids:
            edge_id = f"{base}-{suffix}"
            suffix += 1
        taken_ids.add(edge_id)
        edges.append({"id": edge_id, "source": "start", "source_port": "out",
                      "target": cond, "target_port": "in_1", "condition": None})
    return edges


def plan_migration(documents: dict[str, dict]) -> dict:
    """纯函数：v6 文档集合 → {documents, skipped, aborted, unresolved, report}。"""
    out: dict = {"documents": {}, "skipped": [], "aborted": "",
                 "unresolved": [], "report": []}
    for tree_id, raw in sorted(documents.items()):
        if not isinstance(raw, dict):
            raise MigrationError(f"{tree_id}: 不是 sr-routing-graph 文档（顶层不是 JSON 对象）")
        if raw.get("version") == 7:
            out["skipped"].append(tree_id)
            out["documents"][tree_id] = raw
            continue
        if raw.get("version") != 6 or raw.get("kind") != "sr-routing-graph":
            raise MigrationError(f"{tree_id}: 不是 v6 sr-routing-graph 文档")
        document = _v7_document(raw)
        taken = {e.get("id") for e in raw.get("root", {}).get("edges", [])}
        document["root"] = dict(raw["root"])
        document["root"]["edges"] = list(raw["root"]["edges"]) + _auto_edges(raw, taken)
        # validate_graph_structure 接受 root 图（raw root / RoutingTree / GraphRoot），
        # 不接受整份导出文档（kind/version 等信封字段会被 tree_from_dict 拒绝）。
        issues = [i for i in validate_graph_structure(document["root"])
                  if i.code == "node_unreachable"]
        if issues:
            out["unresolved"].append({"tree_id": tree_id, "issues": [
                {"node_id": i.node_id, "kind": i.params.get("kind")} for i in issues]})
            out["report"].append({"tree_id": tree_id, "code": "node_unreachable",
                                  "issues": [i.node_id for i in issues]})
            continue
        out["documents"][tree_id] = document
        out["report"].append({"tree_id": tree_id, "code": "migrated",
                               "added_edges": len(_floating_conditions(raw))})
    if out["unresolved"]:
        out["aborted"] = sorted(item["tree_id"] for item in out["unresolved"])[0]
    return out


def _write_atomic(path: Path, content: bytes, mode: int) -> None:
    handle, temp = tempfile.mkstemp(dir=str(path.parent), prefix=path.name + ".",
                                    suffix=".tmp")
    try:
        import os
        with os.fdopen(handle, "wb") as stream:
            stream.write(content)
        os.chmod(temp, mode)
        os.replace(temp, path)
    except BaseException:
        Path(temp).unlink(missing_ok=True)
        raise


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="把 sr-routing-graph v6 文档迁移到 v7（浮空 condition 自动接 start；"
                    "需要 v7 代码环境）")
    parser.add_argument("--graphs-dir", required=True)
    parser.add_argument("--apply", action="store_true",
                        help="写盘（默认 dry-run 只打印计划）")
    args = parser.parse_args(argv)

    directory = Path(args.graphs_dir)
    if not directory.is_dir():
        print(f"错误：--graphs-dir 不存在或不是目录：{directory}", file=sys.stderr)
        return 2
    paths = sorted(directory.glob("*.json"))
    if not paths:
        # 空目录几乎总是路径指错（PVC 未挂载 / release 目录名写错）。dry-run 与
        # --apply 一律失败关闭：空报告被自动化当成「迁移完成」的代价远高于重跑。
        print(f"错误：{directory} 下没有任何 *.json 图文档，"
              "请确认 --graphs-dir 指向正确的图目录", file=sys.stderr)
        return 2
    documents: dict[str, dict] = {}
    for path in paths:
        try:
            documents[path.stem] = json.loads(path.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError) as exc:
            print(f"错误：读取 {path} 失败：{exc}", file=sys.stderr)
            return 2
    try:
        plan = plan_migration(documents)
    except MigrationError as exc:
        print(f"错误：{exc}", file=sys.stderr)
        return 2
    if plan["aborted"]:
        print(json.dumps({"aborted": plan["aborted"],
                          "unresolved": plan["unresolved"]},
                         ensure_ascii=False, indent=2), file=sys.stderr)
        print("中止：存在无法自动修复的不可达节点，人工处理后再跑（见上方清单）",
              file=sys.stderr)
        return 1
    report = json.dumps({"documents": sorted(plan["documents"]),
                         "skipped": plan["skipped"], "report": plan["report"]},
                        ensure_ascii=False, indent=2)
    if not args.apply:
        print(report)
        print("dry-run：加 --apply 写盘", file=sys.stderr)
        return 0
    import os
    # 先写盘、后打印报告：中途写失败时 stdout 不能已经宣告整批迁移成功。
    for tree_id, document in plan["documents"].items():
        if tree_id in plan["skipped"]:
            continue
        path = directory / f"{tree_id}.json"
        mode = os.stat(path).st_mode & 0o777 if path.exists() else NEW_DOCUMENT_MODE
        _write_atomic(path, (json.dumps(document, ensure_ascii=False, indent=2) + "\n").encode(),
                      mode)
    print(report)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
