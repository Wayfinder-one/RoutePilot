#!/usr/bin/env python3
"""把 v7 决策图里仍带多模型 target 的文档收敛为逐项显式选择的单模型。

v7 解析器在 parse 期就拒绝多模型 target（``target.models must contain at most
one model``），因此本工具只能在**原始 JSON dict** 上工作：读入带多模型 target
的 v7 文档 → 按 ``tree_id:target_id=model_id`` 显式映射逐项收敛 → 对收敛后的
单模型结果跑真正的 v7 结构校验（``validate_graph_structure``）。规则（spec
§7.1 第 4 条）：

- 版本保持 v7；每个多模型 target 都必须有显式选择。
- 缺映射、模型不在原 target、未知映射、重复冲突或结果非法 → 整批不写盘，
  绝不随机保留第一个模型。
- 输入文档深拷贝后改写副本，原 dict 不可变。
- 默认 dry-run；``--apply`` 才写盘（临时文件 + ``os.replace``，原地升级保留源
  文件 mode，新文件 0644）。幂等：已收敛的文档第二次运行不再改写。
- 被弃用的模型逐项列入报告（``dropped``），供审计。

必须在带 v7 代码的环境运行：repo 检出（测试）或 v7 镜像 pod（163 现场）。
"""
from __future__ import annotations

import argparse
import copy
import json
import os
import sys
import tempfile
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from router.routing.graph.validate import validate_graph_structure  # noqa: E402

#: 新建文档的权限（原地升级沿用源 mode，这里只是兜底）。
NEW_DOCUMENT_MODE = 0o644


class MigrationError(RuntimeError):
    pass


def _validate_selection_keys(documents: dict[str, dict],
                             selections: dict[str, str]) -> None:
    """每个 ``tree:target`` 选择键都必须指向真实存在的 target 节点。"""
    for key in selections:
        parts = key.split(":")
        if len(parts) != 2:
            raise ValueError(
                f"unknown single-model mapping {key!r}: 需要 tree_id:target_id 格式")
        tree_id, target_id = parts
        document = documents.get(tree_id)
        if not isinstance(document, dict):
            raise ValueError(
                f"unknown single-model mapping {key!r}: 找不到图 {tree_id!r}")
        root = document.get("root")
        nodes = root.get("nodes", []) if isinstance(root, dict) else []
        node = next((n for n in nodes if isinstance(n, dict)
                     and n.get("id") == target_id), None)
        if node is None:
            raise ValueError(
                f"unknown single-model mapping {key!r}: 图 {tree_id!r} 中找不到 "
                f"target {target_id!r}")
        if node.get("type") != "target":
            raise ValueError(
                f"unknown single-model mapping {key!r}: {target_id!r} 不是 target 节点")


def _migrate_document(tree_id: str, raw: dict, selections: dict[str, str],
                      report: list[dict]) -> dict:
    """单份 v7 文档 → 单模型副本；多模型 target 逐项收敛并校验结果。"""
    if not isinstance(raw, dict):
        raise ValueError(f"{tree_id}: 文档顶层不是 JSON 对象")
    if raw.get("kind") != "sr-routing-graph":
        raise ValueError(f"{tree_id}: 不是 sr-routing-graph 文档")
    version = raw.get("version")
    if isinstance(version, bool) or version != 7:
        raise ValueError(
            f"{tree_id}: 单模型迁移只接受 v7 sr-routing-graph 文档"
            f"（实际 version={version!r}）；请先走 v4→v5→v6→v7 迁移链")
    document = copy.deepcopy(raw)
    root = document.get("root")
    if not isinstance(root, dict) or not isinstance(root.get("nodes"), list):
        raise ValueError(f"{tree_id}: 文档缺少 root.nodes")
    for node in root["nodes"]:
        if not isinstance(node, dict) or node.get("type") != "target":
            continue
        target_id = node.get("id")
        models = node.get("models") or []
        key = f"{tree_id}:{target_id}"
        if len(models) > 1:
            if key not in selections:
                raise ValueError(
                    f"{tree_id}: missing single-model mapping：target {target_id!r} "
                    f"仍有 {len(models)} 个模型，必须显式 --map {tree_id}:{target_id}=<model>")
            chosen = selections[key]
            slot = next((m for m in models if isinstance(m, dict)
                         and m.get("model") == chosen), None)
            if slot is None:
                raise ValueError(
                    f"{tree_id}: model not in target: {chosen!r}"
                    f"（target {target_id!r} 只含 "
                    f"{[m.get('model') for m in models if isinstance(m, dict)]}）")
            dropped = [m.get("model") for m in models
                       if isinstance(m, dict) and m.get("model") != chosen]
            node["models"] = [copy.deepcopy(slot)]
            report.append({"tree_id": tree_id, "target_id": target_id,
                           "code": "single_model_selected",
                           "selected": chosen, "dropped": dropped})
        elif key in selections:
            # 已是单模型：显式选择必须与现存模型一致（幂等重跑不误报）。
            chosen = selections[key]
            if not any(isinstance(m, dict) and m.get("model") == chosen
                       for m in models):
                raise ValueError(
                    f"{tree_id}: model not in target: {chosen!r}"
                    f"（target {target_id!r} 只含 "
                    f"{[m.get('model') for m in models if isinstance(m, dict)]}）")
    # 收敛结果必须仍是合法 v7（真校验器，不自写第二套）；非法 → 整批不写。
    issues = validate_graph_structure(root)
    if issues:
        codes = sorted({issue.code for issue in issues})
        raise ValueError(
            f"{tree_id}: 收敛后的文档不是合法 v7（{', '.join(codes)}），不写盘")
    return document


def select_single_models(documents: dict[str, dict],
                         selections: dict[str, str]) -> dict:
    """纯函数：多模型 v7 文档集合 → {"documents", "report"}。

    ``selections`` 的键是 ``tree_id:target_id``、值是 model id。任何缺失/未知/
    冲突映射或非法结果都抛 ``ValueError``（整批失败，调用方不得写盘）。输入
    ``documents`` 不被修改。
    """
    _validate_selection_keys(documents, selections)
    migrated: dict[str, dict] = {}
    report: list[dict] = []
    for tree_id, raw in sorted(documents.items()):
        migrated[tree_id] = _migrate_document(tree_id, raw, selections, report)
    return {"documents": migrated, "report": report}


def _parse_maps(map_args: list[str]) -> dict[str, str]:
    selections: dict[str, str] = {}
    for item in map_args or []:
        key, sep, value = item.partition("=")
        if not sep or not key or not value:
            raise MigrationError(f"--map 需要 tree:target=model 格式，得到 {item!r}")
        if key in selections:
            raise MigrationError(
                f"duplicate --map：{key!r} 出现多次（重复冲突的映射）")
        selections[key] = value
    return selections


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
        description="把 v7 决策图的多模型 target 收敛为逐项显式选择的单模型"
                    "（默认 dry-run，--apply 才写盘）")
    parser.add_argument("--graphs-dir", required=True,
                        help="v7 图文档目录（tree_id = 文件名主干）")
    parser.add_argument("--map", action="append", default=[], metavar="TREE:TARGET=MODEL",
                        help="显式单模型选择，可重复；每个多模型 target 都必须给出")
    parser.add_argument("--apply", action="store_true",
                        help="写盘（默认 dry-run 只打印计划）")
    args = parser.parse_args(argv)

    directory = Path(args.graphs_dir)
    if not directory.is_dir():
        print(f"错误：--graphs-dir 不存在或不是目录：{directory}", file=sys.stderr)
        return 2
    paths = sorted(directory.glob("*.json"))
    if not paths:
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
        selections = _parse_maps(args.map)
        result = select_single_models(documents, selections)
    except (MigrationError, ValueError) as exc:
        print(f"错误：{exc}", file=sys.stderr)
        return 2

    report = json.dumps({"documents": sorted(result["documents"]),
                         "report": result["report"]},
                        ensure_ascii=False, indent=2)
    if not args.apply:
        print(report)
        print("dry-run：审核上方报告后加 --apply 写盘", file=sys.stderr)
        return 0

    # 先整体规划成功（select_single_models 已对全批校验）才写盘；逐文件原子替换、
    # 保留源 mode。已收敛（与磁盘内容一致）的文档跳过 → 第二次运行无变化。
    for tree_id, document in result["documents"].items():
        if document == documents[tree_id]:
            continue
        path = directory / f"{tree_id}.json"
        mode = os.stat(path).st_mode & 0o777 if path.exists() else NEW_DOCUMENT_MODE
        try:
            _write_atomic(path,
                          (json.dumps(document, ensure_ascii=False, indent=2) + "\n").encode("utf-8"),
                          mode)
        except OSError as exc:
            print(f"错误：写盘失败 {path.name}：{exc}", file=sys.stderr)
            return 2
    print(report)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
