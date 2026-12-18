#!/usr/bin/env python3
"""把 v5 决策图文档迁移到 v6（token_ids → root_token_id；多 root 自动拆分）。

规则（spec §10.1）：

- 停用草稿：单 root 直迁；零/多 root → ``root_token_id: 0``（草稿不拆分，
  避免产生一堆未启用的副本）。
- 启用图：单 root 直迁；多 root 自动拆分——primary = 去重后最小 root，保留
  原 tree_id 与 default 标志；其余副本 id = ``<tree_id>-r<root>`` 且
  ``default: false``；每个副本先继承 enabled，再逐个校验（root 资格 + auto +
  模型 ⊆ root 可用），失败副本置 disabled 并报告原因；primary 失败且原图是
  默认图 → 中止（不能留下 disabled 的默认图）。
- root 解析：``--token-root-map``（离线，token id → root id）或 TF 目录的
  ``parent_id``；校验（资格/auto/模型）需 TF，除非 ``--assume-valid``。
  只有**启用图**会取 root 的明文 key 调 ``/v1/models``；停用草稿只解析 root、
  不取 key、不校验——草稿可能绑定已删除/过期的令牌，不能因此卡住整批迁移。
- TF 客户端自带 ``Authorization: Bearer <admin token>`` + ``New-Api-User``；
  取 root 明文 key 调 ``/v1/models`` 时 key 只在局部变量存活、不落日志。
- 令牌目录最多翻 ``MAX_CATALOG_PAGES`` 页；翻满仍取不完必须显式失败，
  不能返回截断目录（截断会让 ``_root_of`` 静默把子 KEY 当成 root）。
- 默认 dry-run；``--apply`` 才写盘（原子替换）；幂等（v6 目标已存在且内容
  一致则跳过；原 v5 已不存在则跳过）。写盘前校验启用图的 root 唯一、非 0 且
  恰好一张默认图——与内核路由集不变量一致（v6 解析器本身不 import，脚本
  保持独立可执行）。
- 写盘保留文件权限：原地升级沿用源文件 mode（``mkstemp`` 默认 0600 +
  ``os.replace`` 会把文件变成 0600，若 core 进程 UID 不同就读不到图）；
  新建拆分副本固定 0644（owner/group/other 可读）。

``plan_migration`` 是纯函数：输入文档 dict、root 映射、令牌目录与每个 root 的
``(models, has_auto)``，输出 ``{documents, deleted, skipped, aborted, report}``。
``documents`` 里的每份文档额外带 ``issues``（规划期校验结果，仅内存报告，
写盘前剥离）供调用方/测试读取；``report`` 是与内核 Issue 码同名的原因列表。
"""
from __future__ import annotations

import argparse
import json
import os
import stat
import sys
import tempfile
import time
import urllib.request
from pathlib import Path

KIND = "sr-routing-graph"
VERSION = 6
#: 新建文档的权限：迁移进程与 core 进程可能是不同 UID，必须 other-readable。
NEW_DOCUMENT_MODE = 0o644
#: 令牌目录翻页上限与每页条数：与外围 token-factory 客户端（MAX_TOKEN_PAGES /
#: PAGE_SIZE）保持一致；翻满上限仍取不完必须失败，不能静默截断。
MAX_CATALOG_PAGES = 20
CATALOG_PAGE_SIZE = 100
#: 只存在于迁移计划、绝不能写进 v6 文档的字段：``issues`` 是规划期报告，
#: ``id`` 是旧导出/信封可能残留的外部状态（v6 文档由文件名承载 tree id）。
PLAN_ONLY_FIELDS = frozenset({"issues", "id"})
#: 写盘前逐份自检的最小 v6 字段集（与文档解析器的必填字段一致）。
REQUIRED_FIELDS = ("kind", "version", "name", "enabled", "default",
                   "root_token_id", "timezone", "sticky", "root")


class MigrationError(RuntimeError):
    """迁移前置条件不满足：整批不写盘。"""


class WriteError(MigrationError):
    """写盘阶段失败：此前完成的文件已按文件原子落盘，修复后可幂等重跑。"""


# ── TF 只读客户端（env 驱动；测试 monkeypatch 这两个函数） ─────────────
def _tf_credentials() -> tuple[str, dict[str, str]] | None:
    """(base_url, headers)；未配置返回 None。admin token 只进请求头。"""
    base = os.environ.get("ROUTER_TOKEN_FACTORY_BASE_URL", "").rstrip("/")
    token = os.environ.get("ROUTER_TOKEN_FACTORY_ADMIN_TOKEN", "")
    if not base or not token:
        return None
    headers = {"Authorization": f"Bearer {token}"}
    user_id = os.environ.get("ROUTER_TOKEN_FACTORY_ADMIN_USER_ID", "")
    if user_id:
        headers["New-Api-User"] = user_id       # 该 fork 的管理面硬要求
    return base, headers


def fetch_token_catalog() -> list[dict] | None:
    """翻页拉取令牌目录（只读）；凭据未配置返回 None。

    目录是预过滤的：只保留启用（``status == 1``）且未过期的令牌。
    ``sub_tokens`` 一并展开——v5 文档可能绑定了子 KEY，root 要解析到父 KEY。
    """
    credentials = _tf_credentials()
    if credentials is None:
        return None
    base, headers = credentials
    out: list[dict] = []
    fetched = 0                     # 只数顶层令牌：sub_tokens 不占分页额度
    total = 0
    for page in range(1, MAX_CATALOG_PAGES + 1):
        url = (f"{base}/api/v1/api-gateway/token/?p={page}"
               f"&page_size={CATALOG_PAGE_SIZE}")
        with urllib.request.urlopen(urllib.request.Request(url, headers=headers),
                                    timeout=10) as response:
            payload = json.load(response)
        data = payload.get("data") if isinstance(payload, dict) else None
        if not isinstance(data, dict):
            raise MigrationError("TF 目录响应格式错误：data 不是对象")
        items = data.get("items") or []
        if not isinstance(items, list):
            raise MigrationError("TF 目录响应格式错误：items 不是数组")
        for item in items:
            if not isinstance(item, dict):
                continue
            out.append(item)
            for sub in item.get("sub_tokens") or []:
                if isinstance(sub, dict):
                    out.append(sub)
        fetched += len(items)
        total = int(data.get("total") or 0)
        if not items or fetched >= total:
            break
    else:
        # 与外围 token-factory 客户端同一守门：翻满上限仍有剩余就 fail closed。
        # 返回截断目录会让子 KEY 的 parent 不在目录里，``_root_of`` 静默把
        # 子 KEY 当成 root，迁移结果看似成功却绑错图。
        raise MigrationError(
            f"token factory pagination limit：令牌目录超过 {MAX_CATALOG_PAGES} 页"
            f"（page_size={CATALOG_PAGE_SIZE}，已取 {fetched} / total={total}），"
            f"拒绝返回截断目录")
    now = time.time()

    def _usable(row: dict) -> bool:
        if row.get("status") != 1:
            return False
        expired = row.get("expired_time")
        if expired in (-1, None):
            return True
        try:
            return float(expired) > now
        except (TypeError, ValueError):
            return False        # 过期时间无法识别的行按不可用处理（fail closed）

    return [row for row in out if isinstance(row, dict) and _usable(row)]


def fetch_root_models(root_token_id: int) -> tuple[list[str], bool] | None:
    """返回 ``(过滤后模型, auto 可见性)``；凭据未配置返回 None。

    明文 key 只在本函数的局部变量里存活：不写日志、不进报告、不落盘。
    """
    credentials = _tf_credentials()
    if credentials is None:
        return None
    base, headers = credentials
    request = urllib.request.Request(
        f"{base}/api/v1/api-gateway/token/{root_token_id}/key", data=b"",
        headers=headers, method="POST")
    with urllib.request.urlopen(request, timeout=10) as response:
        payload = json.load(response)
    data = payload.get("data") if isinstance(payload, dict) else None
    key = data.get("key") if isinstance(data, dict) else None
    if not isinstance(key, str) or not key:
        raise MigrationError(f"token {root_token_id}: empty key")
    models_request = urllib.request.Request(
        f"{base}/v1/models", headers={"Authorization": f"Bearer {key}"})
    with urllib.request.urlopen(models_request, timeout=10) as response:
        payload = json.load(response)
    items = payload.get("data") if isinstance(payload, dict) else None
    if not isinstance(items, list):
        raise MigrationError(f"token {root_token_id}: /v1/models 响应格式错误")
    models, has_auto = [], False
    for item in items:
        if not isinstance(item, dict) or not isinstance(item.get("id"), str):
            continue
        if item["id"] == "auto":
            has_auto = True
            continue
        endpoints = item.get("supported_endpoint_types")
        if isinstance(endpoints, list) and endpoints and "openai" not in endpoints:
            continue
        if item["id"] not in models:
            models.append(item["id"])
    return models, has_auto


# ── 纯规划：文档 dict → 迁移计划（测试直接调用） ───────────────────────
def _validated_token_ids(tree_id: str, raw: dict) -> list[int]:
    token_ids = raw.get("token_ids")
    if not isinstance(token_ids, list):
        raise MigrationError(f"{tree_id}: token_ids 不是数组")
    normalized: list[int] = []
    for token_id in token_ids:
        if not isinstance(token_id, int) or isinstance(token_id, bool) or token_id <= 0:
            raise MigrationError(f"{tree_id}: token_ids 含非法令牌 ID {token_id!r}")
        normalized.append(token_id)
    return normalized


def _root_of(token_id: int, token_root_map: dict[str, int],
             catalog: list[dict] | None) -> int:
    mapped = token_root_map.get(str(token_id))
    if mapped is not None:
        return int(mapped)
    if catalog is not None:
        row = next((item for item in catalog if item.get("id") == token_id), None)
        if row is not None and row.get("parent_id"):
            return int(row["parent_id"])
    return int(token_id)


def _payload(document: dict) -> dict:
    """剥离规划期字段（外部 ``id`` / ``issues``），得到可写盘的文档内容。"""
    return {key: value for key, value in document.items()
            if key not in PLAN_ONLY_FIELDS}


def _referenced_models(raw: dict) -> set[str]:
    """画布引用的模型：全部 target 的 ``models[].model`` + ``backends.models[].id``。

    与内核外围的启用校验（spec §7.2 步骤 4）同一定义；**不含 JEV 服务模型**
    （``jev.model`` 是独立服务，不要求出现在 root 的 ``/v1/models`` 里）。
    """
    models: set[str] = set()
    root = raw.get("root")
    nodes = root.get("nodes") if isinstance(root, dict) else None
    for node in nodes if isinstance(nodes, list) else ():
        if not isinstance(node, dict) or node.get("type") != "target":
            continue
        slots = node.get("models")
        for slot in slots if isinstance(slots, list) else ():
            if isinstance(slot, dict) and isinstance(slot.get("model"), str):
                models.add(slot["model"])
    backends = raw.get("backends")
    entries = backends.get("models") if isinstance(backends, dict) else None
    for entry in entries if isinstance(entries, list) else ():
        if isinstance(entry, dict) and isinstance(entry.get("id"), str):
            models.add(entry["id"])
    return models


def _validate_copy(root: int, catalog, root_models, raw: dict) -> list[dict]:
    """单个 root 副本的启用校验（root 资格 + auto + 模型子集）。

    未配置 TF（离线 ``--assume-valid``）时返回空列表：不校验。
    """
    if catalog is None or root_models is None:
        return []       # --assume-valid / 未配置：显式承担未校验风险
    row = next((item for item in catalog if item.get("id") == root), None)
    if row is None:
        return [{"code": "root_token_not_found", "root_token_id": root}]
    if row.get("parent_id") or row.get("token_type") == 4:
        return [{"code": "root_token_is_sub", "root_token_id": root}]
    models, has_auto = root_models.get(root, ([], False))
    if not has_auto:
        return [{"code": "root_token_no_auto", "root_token_id": root}]
    available = set(models)
    return [{"code": "model_not_allowed", "root_token_id": root, "model": model}
            for model in sorted(_referenced_models(raw) - available)]


def _v6_document(raw: dict, root_token_id: int) -> dict:
    """v5 文档 → v6 文档（去 token_ids/外部 id，写 version 与 root_token_id）。"""
    document = _payload(raw)
    document.pop("token_ids", None)
    document["version"] = VERSION
    document["root_token_id"] = int(root_token_id)
    return document


def _add_document(out: dict, tree_id: str, document: dict) -> None:
    if tree_id in out["documents"]:
        raise MigrationError(
            f"{tree_id}: 迁移目标 id 冲突（已有同 id 文档），拒绝覆盖")
    out["documents"][tree_id] = document


def plan_migration(documents: dict[str, dict], *, token_root_map: dict,
                   catalog: list[dict] | None,
                   root_models: dict[int, tuple[list[str], bool]] | None) -> dict:
    """纯函数：v5 文档集合 → {documents, deleted, skipped, aborted, report}。"""
    out: dict = {"documents": {}, "deleted": [], "skipped": [],
                 "aborted": "", "report": []}
    unverified = catalog is None or root_models is None
    for tree_id, raw in sorted(documents.items()):
        if not isinstance(raw, dict):
            raise MigrationError(f"{tree_id}: 文档必须是 JSON 对象")
        if raw.get("kind") != KIND:
            raise MigrationError(f"{tree_id}: kind 不是 {KIND}")
        if raw.get("version") == VERSION and "token_ids" not in raw:
            existing = out["documents"].get(tree_id)
            if existing is not None:
                # 中途状态：本轮的拆分副本已经写盘，目录里还有同 id 的 v6 文件。
                # 内容一致才允许（幂等），不一致拒绝覆盖。
                if _payload(existing) != _payload(raw):
                    raise MigrationError(
                        f"{tree_id}: 与本次拆分目标内容冲突，拒绝覆盖（未写盘）")
                out["skipped"].append(tree_id)      # 已有同一份 v6，跳过
                continue
            out["skipped"].append(tree_id)          # 幂等：已是 v6
            out["documents"][tree_id] = raw
            continue
        if raw.get("version") != 5 or "token_ids" not in raw:
            raise MigrationError(f"{tree_id}: 不是 v5 文档（version/token_ids 缺失）")
        roots = sorted({_root_of(int(token_id), token_root_map, catalog)
                        for token_id in _validated_token_ids(tree_id, raw)})
        if not raw.get("enabled"):
            root = roots[0] if len(roots) == 1 else 0
            document = _v6_document(raw, root)
            document["issues"] = []
            _add_document(out, tree_id, document)
            if len(roots) > 1:
                out["report"].append(
                    {"tree_id": tree_id, "code": "draft_multi_root",
                     "roots": roots})
            continue
        if not roots:
            out["aborted"] = tree_id
            out["report"].append({"tree_id": tree_id, "code": "enabled_no_root"})
            continue
        if len(roots) == 1:
            issues = _validate_copy(roots[0], catalog, root_models, raw)
            document = _v6_document(raw, roots[0])
            document["issues"] = issues
            entry = {"tree_id": tree_id, "code": "migrated",
                     "root_token_id": roots[0], "issues": issues}
            if unverified:
                entry["unverified"] = True
            if issues:
                if raw.get("default"):
                    out["aborted"] = tree_id        # disabled 默认图不可接受
                    entry["code"] = "default_primary_invalid"
                    out["report"].append(entry)
                    continue
                document["enabled"] = False
            _add_document(out, tree_id, document)
            out["report"].append(entry)
            continue
        # 多 root：自动拆分；primary = 最小 root，保留原 tree_id 与 default。
        primary_root = roots[0]
        primary_issues = _validate_copy(primary_root, catalog, root_models, raw)
        if primary_issues and raw.get("default"):
            out["aborted"] = tree_id
            entry = {"tree_id": tree_id, "code": "default_primary_invalid",
                     "root_token_id": primary_root, "issues": primary_issues}
            if unverified:
                entry["unverified"] = True
            out["report"].append(entry)
            continue
        primary = _v6_document(raw, primary_root)
        primary["issues"] = primary_issues
        if primary_issues:
            primary["enabled"] = False
        primary_entry = {"tree_id": tree_id, "code": "split_primary",
                         "root_token_id": primary_root, "issues": primary_issues}
        if unverified:
            primary_entry["unverified"] = True
        _add_document(out, tree_id, primary)
        out["report"].append(primary_entry)
        for root in roots[1:]:
            copy = _v6_document(raw, root)
            copy["default"] = False
            issues = _validate_copy(root, catalog, root_models, raw)
            copy["issues"] = issues
            if issues:
                copy["enabled"] = False
            copy_id = f"{tree_id}-r{root}"
            _add_document(out, copy_id, copy)
            copy_entry = {"tree_id": copy_id, "code": "split",
                          "root_token_id": root, "issues": issues}
            if unverified:
                copy_entry["unverified"] = True
            out["report"].append(copy_entry)
        out["deleted"].append(tree_id)   # 拆分后原 v5 文档由主流程删除/覆盖
    return out


# ── CLI：读目录 → 规划 → 校验 → （--apply）原子写盘 ─────────────────────
def _parse_token_root_map(raw: str) -> dict[str, int]:
    try:
        value = json.loads(raw)
    except ValueError as exc:
        raise MigrationError(f"--token-root-map 不是合法 JSON：{exc}") from None
    if not isinstance(value, dict):
        raise MigrationError("--token-root-map 必须是 JSON 对象（token id → root id）")
    mapping: dict[str, int] = {}
    for key, root in value.items():
        if isinstance(root, bool):
            raise MigrationError(
                f"--token-root-map 含非法映射 {key!r} → {root!r}（必须是正整数）")
        try:
            token_id = int(str(key))
            root_id = int(root)
        except (TypeError, ValueError):
            raise MigrationError(
                f"--token-root-map 含非法映射 {key!r} → {root!r}") from None
        if token_id <= 0 or root_id <= 0:
            raise MigrationError(
                f"--token-root-map 的映射必须是正整数：{key!r} → {root!r}")
        mapping[str(token_id)] = root_id
    return mapping


def _load_documents(directory: Path) -> dict[str, dict]:
    if not directory.is_dir():
        raise MigrationError(f"--graphs-dir 不是目录：{directory}")
    documents: dict[str, dict] = {}
    for path in sorted(directory.glob("*.json")):
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise MigrationError(f"{path.name}: 读取/解析失败：{exc}") from None
        if not isinstance(raw, dict):
            raise MigrationError(f"{path.name}: 文档必须是 JSON 对象")
        documents[path.stem] = raw
    if not documents:
        raise MigrationError(f"{directory}: 没有找到任何 *.json 图文档")
    return documents


def _require_complete_map(documents: dict[str, dict],
                          token_root_map: dict[str, int]) -> None:
    """离线迁移：每个 v5 绑定的令牌都必须有显式 root 映射，不能猜。"""
    missing = set()
    for tree_id, raw in documents.items():
        if raw.get("version") != 5 or "token_ids" not in raw:
            continue
        for token_id in _validated_token_ids(tree_id, raw):
            if str(token_id) not in token_root_map:
                missing.add(token_id)
    if missing:
        raise MigrationError(
            "--assume-valid 离线迁移缺少 token → root 映射："
            + ", ".join(str(item) for item in sorted(missing)))


def _fetch_models_by_root(documents: dict[str, dict],
                          token_root_map: dict[str, int],
                          catalog: list[dict]) -> dict[int, tuple[list[str], bool]]:
    """只为**启用图**的 root 取 ``/v1/models`` 与 auto 可见性。

    停用草稿只由 ``_root_of``（catalog/map）解析 root，不取明文 key、不校验：
    草稿可能绑定已删除/过期的令牌，取 key 会失败，不能让它卡住整批一次性迁移。
    """
    roots = set()
    for tree_id, raw in documents.items():
        if raw.get("version") != 5 or "token_ids" not in raw:
            continue
        if not raw.get("enabled"):
            continue        # 停用草稿：规划期只解析 root，不取 key/不校验
        for token_id in _validated_token_ids(tree_id, raw):
            roots.add(_root_of(token_id, token_root_map, catalog))
    models_by_root = {}
    for root in sorted(roots):
        try:
            fetched = fetch_root_models(root)
        except MigrationError:
            raise
        except (OSError, ValueError) as exc:
            raise MigrationError(
                f"root {root}: TF 取模型/auto 失败：{exc}") from None
        if fetched is None:
            raise MigrationError(
                f"root {root}: TF 未返回模型/auto 信息（检查 "
                f"ROUTER_TOKEN_FACTORY_* 配置）")
        models_by_root[root] = fetched
    return models_by_root


def _validate_route_set(documents: dict[str, dict]) -> None:
    """写盘前校验启用图不变量（与内核 route_set_indices 同义）。"""
    enabled = {tree_id: _payload(document) for tree_id, document in documents.items()
               if document.get("enabled") is True}
    if enabled:
        defaults = [tree_id for tree_id, document in enabled.items()
                    if document.get("default") is True]
        if len(defaults) != 1:
            raise MigrationError(
                "启用图必须恰好有一张默认图，实际："
                + ("、".join(sorted(defaults)) or "无"))
    bound: dict[int, str] = {}
    for tree_id, document in sorted(enabled.items()):
        root = document.get("root_token_id")
        if not isinstance(root, int) or isinstance(root, bool) or root <= 0:
            raise MigrationError(
                f"{tree_id}: 启用图的 root_token_id 必须是正整数，实际 {root!r}")
        if root in bound:
            raise MigrationError(
                f"root {root} 被多张启用图共用：{bound[root]} / {tree_id}"
                f"（root_token_conflict）")
        bound[root] = tree_id


def _document_payload(tree_id: str, document: dict) -> dict:
    payload = _payload(document)
    if payload.get("kind") != KIND:
        raise MigrationError(f"{tree_id}: 迁移后 kind 不是 {KIND}")
    version = payload.get("version")
    if isinstance(version, bool) or version != VERSION:
        raise MigrationError(f"{tree_id}: 迁移后 version 不是 {VERSION}")
    if "token_ids" in payload:
        raise MigrationError(f"{tree_id}: 迁移后仍残留 token_ids")
    missing = [field for field in REQUIRED_FIELDS if field not in payload]
    if missing:
        raise MigrationError(f"{tree_id}: 迁移后文档缺少字段 {missing}")
    root = payload.get("root_token_id")
    if not isinstance(root, int) or isinstance(root, bool) or root < 0:
        raise MigrationError(
            f"{tree_id}: root_token_id 必须是 >= 0 的整数，实际 {root!r}")
    return payload


def _serialize(payload: dict) -> bytes:
    try:
        text = json.dumps(payload, ensure_ascii=False, indent=2, allow_nan=False) + "\n"
    except (TypeError, ValueError) as exc:
        raise MigrationError(f"迁移后文档无法序列化为 JSON：{exc}") from None
    return text.encode("utf-8")


def _write_atomic(path: Path, content: bytes, mode: int) -> None:
    """临时文件 + ``os.replace`` 原子替换；显式设置目标权限（不继承 0600）。"""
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


def _prepare_writes(plan: dict) -> dict[str, tuple[dict, bytes]]:
    """把计划文档整理成待写内容；dry-run 与 --apply 共用同一套逐份校验。"""
    prepared: dict[str, tuple[dict, bytes]] = {}
    for tree_id, document in plan["documents"].items():
        if tree_id in plan["skipped"]:
            continue
        payload = _document_payload(tree_id, document)
        prepared[tree_id] = (payload, _serialize(payload))
    return prepared


def _write_plan(directory: Path, plan: dict,
                prepared: dict[str, tuple[dict, bytes]],
                source_ids: set[str]) -> int:
    """原子写盘；返回实际写入份数。冲突预检全部通过后才动盘。"""
    # 先写拆分副本、再写原地升级的源文档：任何崩溃窗口都能通过重跑修复
    # （副本先落盘、源 v5 后消失 → 重跑识别「副本已存在」并补完 primary）。
    ordered = sorted(prepared, key=lambda key: (key in source_ids, key))
    for tree_id in ordered:                       # 冲突预检：全部通过才动盘
        path = directory / f"{tree_id}.json"
        if not path.exists() or tree_id in source_ids:
            continue        # 源文档原地升级；副本目标不存在 → 直接写
        try:
            current = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise MigrationError(
                f"{path.name}: 既有目标无法解析，拒绝覆盖：{exc}") from None
        if current != prepared[tree_id][0]:
            raise MigrationError(
                f"{tree_id}: 目标已存在且内容不同，拒绝覆盖（未写盘）")
    written = 0
    for tree_id in ordered:
        _payload, content = prepared[tree_id]
        path = directory / f"{tree_id}.json"
        try:
            exists = path.exists()
            if exists and path.read_bytes() == content:
                continue
            # 原地升级沿用源文件 mode（典型 0644）；新副本必须 other-readable，
            # 否则不同 UID 的 core 进程读不到图、readyz 起不来。
            mode = stat.S_IMODE(path.stat().st_mode) if exists else NEW_DOCUMENT_MODE
            _write_atomic(path, content, mode)
        except OSError as exc:
            raise WriteError(
                f"{path}: 写盘失败（{exc}）。此前已完成的文件已逐个原子落盘，"
                f"本文件未被替换；修复后重跑可幂等补完") from None
        written += 1
    for tree_id in plan["deleted"]:
        if tree_id in prepared:
            continue                              # 原地升级已覆盖源文件
        try:
            (directory / f"{tree_id}.json").unlink(missing_ok=True)
        except OSError as exc:
            raise WriteError(
                f"{tree_id}.json: 删除旧版源文档失败（{exc}）。此前已完成的"
                f"文件已原子落盘") from None
    return written


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="把 sr-routing-graph v5 文档迁移到 v6（token_ids → "
                    "root_token_id；启用图多 root 自动拆分）")
    parser.add_argument("--graphs-dir", required=True)
    parser.add_argument("--apply", action="store_true",
                        help="写盘（默认 dry-run 只打印计划）")
    parser.add_argument("--token-root-map", default="{}",
                        help="离线 root 解析：JSON，token id → root id")
    parser.add_argument("--assume-valid", action="store_true",
                        help="跳过 TF 资格/模型校验（显式承担未校验风险）")
    args = parser.parse_args(argv)

    try:
        token_root_map = _parse_token_root_map(args.token_root_map)
        directory = Path(args.graphs_dir)
        documents = _load_documents(directory)
        for tree_id, raw in documents.items():
            if raw.get("version") == 5 and "token_ids" in raw:
                _validated_token_ids(tree_id, raw)

        if args.assume_valid:
            if not token_root_map:
                raise MigrationError(
                    "--assume-valid 必须同时提供 --token-root-map：离线环境没有 "
                    "TF 目录，root 只能由显式映射给出")
            _require_complete_map(documents, token_root_map)
            catalog = None
            root_models = None
        else:
            try:
                catalog = fetch_token_catalog()
            except MigrationError:
                raise
            except (OSError, ValueError) as exc:
                raise MigrationError(f"TF 目录读取失败：{exc}") from None
            if catalog is None:
                raise MigrationError(
                    "TF 未配置：资格/模型校验无法进行。离线环境请同时提供 "
                    "--token-root-map 并显式加 --assume-valid 承担未校验风险")
            root_models = _fetch_models_by_root(documents, token_root_map, catalog)

        plan = plan_migration(documents, token_root_map=token_root_map,
                              catalog=catalog, root_models=root_models)
        if plan["aborted"]:
            print("中止：迁移会产生不可接受的默认图/启用图，人工处理后再跑", file=sys.stderr)
            print(json.dumps(plan["report"], ensure_ascii=False, indent=2),
                  file=sys.stderr)
            return 1
        _validate_route_set(plan["documents"])
        # dry-run 与 --apply 共用同一套逐份输出校验：dry-run 不能返回 0 而
        # --apply 在写盘阶段才发现文档缺字段。
        prepared = _prepare_writes(plan)

        print(json.dumps({"documents": sorted(plan["documents"]),
                          "deleted": plan["deleted"],
                          "skipped": plan["skipped"],
                          "report": plan["report"]},
                         ensure_ascii=False, indent=2))
        if not args.apply:
            print("dry-run：加 --apply 写盘", file=sys.stderr)
            return 0
        written = _write_plan(directory, plan, prepared, set(documents))
        print(f"已写盘 {written} 份 v6 文档（原 v5 原地升级/自动拆分完成）",
              file=sys.stderr)
        return 0
    except WriteError as exc:
        # 原子是逐文件的：失败前完成的文件已在磁盘上，措辞不能再说「未写盘」。
        print(f"迁移中止（部分文件已落盘）：{exc}", file=sys.stderr)
        return 2
    except MigrationError as exc:
        print(f"迁移中止（未写盘）：{exc}", file=sys.stderr)
        return 2
    except (OSError, ValueError) as exc:          # 兜底：绝不把半成品留成 traceback
        print(f"迁移中止（未写盘）：{exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
