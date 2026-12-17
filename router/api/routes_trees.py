"""决策组管理面：graph CRUD、启停/默认图、主 KEY 绑定、安全删除与完整 envelope 草稿试算。

写用例全部在 `router.control.graphs.GraphService`：API 只做 DTO 解析
与异常映射（ValidationFailed/GraphConflictError/MissingError/
DefaultGraphRequired 由 app 级处理器映射）。所有校验失败统一返回 `Issue` 数组
（spec §5）；默认图停用限制返回结构化 409。
`DELETE /admin/trees/{tree_id}` 只删除停用且非默认的组：body 携带
`base_document_sha256` 做并发基线核对，启用/默认组返回结构化 409
`tree_delete_not_allowed`，未知/重复删除 404。
`POST /admin/try` 只有一条草稿路径：请求必须带 `tree_id`/`root`（两者都不带 →
422 `try needs root or tree_id`），按 spec §4.3 的 root 优先 envelope 合并后
dry-run。请求还必须携带完整的严格 `request_facts`（缺失 → 422
`request_facts_required`；显式 null/非法 → 422 `invalid_request_facts`），成功响应
回显归一化事实。不落库、不发布 snapshot、不写粘性、不计 inflight。
"""
from __future__ import annotations

import asyncio
import re
import uuid
from datetime import datetime
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, ConfigDict

from router.api.deps import get_tree_repo
from router.api.trace_presenter import present_trace
from router.control.graphs import (
    GraphPatch,
    GraphService,
    TreeDeleteNotAllowed,
    graph_parse_failed,
)
from router.api.issue_presenter import issues_payload
from router.control.runtime import snapshot_parts
from router.control.validation import tree_issues
from router.jev.serialization import answer_to_dict
from router.routing.graph.compiled import compile_graph
from router.routing.graph.model import canvas_to_dict, graph_to_dict
from router.routing.graph.validate import validate_graph_structure
from router.routing.request_facts import RequestFacts
from router.routing.runtime import RUNTIME_FIELDS, runtime_to_dict
from router.routing.tree import RoutingTree, Sticky, tree_from_dict, tree_to_dict
from router.routing.snapshot import build_snapshot
from router.routing.types import (
    NoAvailableBackend,
    RoutingMiss,
    RoutingRequest,
)
from router.store.routing_trees import RoutingTreeRepo

router = APIRouter()
_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")


def _new_id() -> str:
    return uuid.uuid4().hex[:12]


def _service(request: Request, trees: RoutingTreeRepo) -> GraphService:
    """内核图服务：图仓储 + 发布器。"""
    return GraphService(trees, request.app.state.publisher)


def _clean_id(raw) -> str:
    value = _new_id() if raw is None else raw
    if not isinstance(value, str) or not _ID_RE.match(value):
        raise HTTPException(422, detail="invalid tree id")
    return value


def _clean_name(raw) -> str:
    if raw is None:
        return ""
    if not isinstance(raw, str):
        raise HTTPException(422, detail="tree name must be a string")
    return raw.strip()


def _clean_description(raw) -> str:
    """展示元数据归一：缺失/显式 null 都是 ""，非字符串 422。

    ``None``（POST 缺省或显式 null）与 PUT 显式 null 的清空语义都收敛到空串，
    避免 ``description`` 成为第二个可空 envelope 字段。
    """
    if raw is None:
        return ""
    if not isinstance(raw, str):
        raise HTTPException(422, detail="tree description must be a string")
    return raw


def _tree_or_404(trees: RoutingTreeRepo, tree_id: str) -> RoutingTree:
    tree = trees.get(tree_id)
    if tree is None:
        raise HTTPException(404, detail=f"unknown tree {tree_id}")
    return tree


def _published_revision(request: Request) -> str:
    return getattr(request.app.state.publisher.current, "snapshot_revision", "")


def _trees_payload(request: Request, trees: RoutingTreeRepo) -> dict:
    return {
        "trees": [tree_to_dict(tree) for tree in trees.list()],
        "snapshot_revision": _published_revision(request),
        "graph_status": request.app.state.publisher.status(),
    }


class TreeUpsertIn(BaseModel):
    """POST/PUT /admin/trees 的 DTO：未知字段一律拒绝；id/name/root/sticky/
    timezone 的类型校验保留原文案（_clean_id/_clean_name/图解析）。

    PUT 时字段缺失 = 继承已存值；PUT 的显式 null 按字段契约处理（name
    清空、root/timezone 解析失败 422、sticky 重置为默认、id → 422 tree id
    mismatch）；POST 的 null 语义同样按字段契约处理（如 id=null 生成新 id）。路由用
    ``model_fields_set`` 区分字段缺失与显式 null。

    ``description`` 是展示元数据：POST 缺失/显式 null 都归一为 ""；PUT 缺失
    继承、显式 null 清空为 ""。它进入存储与 ``document_sha256``，但不进入
    ``tree_revision``。

    四个扁平运行字段``backends`` / ``jev`` / ``jev_window`` / ``time_periods``
    是画布快照的一部分，必须成组出现；不存在运行配置控制字段，也不存在服务端
    按数据库补齐运行配置的兼容路径。"""

    model_config = ConfigDict(extra="forbid")

    id: Any = None
    name: Any = None
    description: Any = None
    root: Any = None
    canvas: Any = None
    sticky: Any = None
    timezone: Any = None
    root_token_id: Any = None
    backends: Any = None
    jev: Any = None
    jev_window: Any = None
    time_periods: Any = None
    base_document_sha256: Any = None


class TreeCopyIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: Any = None
    name: Any = None


class TreeDeleteIn(BaseModel):
    """DELETE /admin/trees/{tree_id} 的 DTO：未知字段一律拒绝。

    只接受客户端看到的 ``base_document_sha256``（乐观并发基线）；生命周期
    （启用/默认）由服务端判断，客户端不能通过 body 绕过。
    """

    model_config = ConfigDict(extra="forbid")

    base_document_sha256: Any = None


class TreeLifecycleIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    base_document_sha256: Any = None


class RootTokenUpdateIn(BaseModel):
    """PUT /admin/trees/{tree_id}/root-token 的 DTO：未知字段一律拒绝。

    root_token_id 的类型/范围校验与普通保存共用 ``tree_from_dict``（非法值 →
    422 ``graph_parse_error``）；``base_document_sha256`` 与普通保存同语义
    （过期/非法 → 409 ``graph_conflict``）。显式省略/置空 root_token_id 按
    ``0``（清空绑定）；启用图清空绑定会被路由集不变量拒绝（422
    ``root_token_id_required``）。
    """

    model_config = ConfigDict(extra="forbid")

    root_token_id: Any = None
    base_document_sha256: Any = None


class TryIn(BaseModel):
    """POST /admin/try 的 DTO：未知字段一律拒绝。

    ``tree_id``/``root`` 至少提供一个（缺失时 ``draft_tree`` 422）。草稿的主
    KEY 绑定不来自请求：只继承已存画布。timezone/sticky 的显式 null 按字段
    契约处理（timezone null 交给图解析 → 422，sticky null 重置为默认粘性
    配置）；字段缺失才继承已存值。``request_facts`` 是必需成员：显式 null 是
    「非法」而不是「缺失」，两者分别映射 422 的不同 detail。"""

    model_config = ConfigDict(extra="forbid")

    tree_id: Any = None
    root: Any = None
    canvas: Any = None
    timezone: Any = None
    sticky: Any = None
    backends: Any = None
    jev: Any = None
    jev_window: Any = None
    time_periods: Any = None
    text: Any = None
    session_id: Any = None
    now: Any = None
    #: 完整严格事实对象；``Any`` 只是为了让 Pydantic 收到原始值再交给
    #: ``RequestFacts.from_dict`` 严格校验。DTO 里必须显式出现（缺失 → 422
    #: ``request_facts_required``；显式 null/非法 → 422 ``invalid_request_facts``）。
    request_facts: Any = None


@router.get("/trees")
def get_trees(request: Request, trees: RoutingTreeRepo = Depends(get_tree_repo)):
    return _trees_payload(request, trees)


def _runtime_payload(body: "TreeUpsertIn | TryIn", fields: set[str]) -> dict:
    """从 DTO 里挑出显式给出的四个扁平运行字段（缺失字段不参与合并）。"""
    return {
        field: getattr(body, field)
        for field in RUNTIME_FIELDS
        if field in fields
    }


@router.post("/trees", status_code=201)
def create_tree(
    body: TreeUpsertIn, request: Request,
    trees: RoutingTreeRepo = Depends(get_tree_repo),
):
    payload = {
        "id": _clean_id(body.id), "name": _clean_name(body.name),
        # 描述是展示元数据：缺失与显式 null 都落成 ""（POST 无继承来源）。
        "description": _clean_description(
            body.description if "description" in body.model_fields_set else None),
        # 生命周期是服务端状态：新建图一律关闭、非默认，客户端不能写入。
        "enabled": False, "default": False,
        "root": body.root, "canvas": body.canvas, "sticky": body.sticky,
    }
    if "timezone" in body.model_fields_set:
        payload["timezone"] = body.timezone
    if "root_token_id" in body.model_fields_set:
        payload["root_token_id"] = body.root_token_id
    payload.update(_runtime_payload(body, body.model_fields_set))
    tree = _parse_tree(payload)
    created = _service(request, trees).create(tree)
    return {"tree": tree_to_dict(created), "snapshot_revision": _published_revision(request)}


@router.get("/trees/{tree_id}")
def get_tree(tree_id: str, trees: RoutingTreeRepo = Depends(get_tree_repo)):
    return {"tree": tree_to_dict(_tree_or_404(trees, tree_id))}


def _parse_tree(raw: dict) -> RoutingTree:
    try:
        return tree_from_dict(raw)
    except ValueError as exc:
        raise HTTPException(422, detail=issues_payload(graph_parse_failed(exc))) from exc


@router.put("/trees/{tree_id}")
def update_tree(
    tree_id: str, body: TreeUpsertIn, request: Request,
    trees: RoutingTreeRepo = Depends(get_tree_repo),
):
    fields = body.model_fields_set
    # 显式 null 也算提供：`"id" in fields` 同样触发 mismatch（→ 422）。
    if "id" in fields and body.id != tree_id:
        raise HTTPException(422, detail="tree id mismatch")
    changes: dict[str, Any] = {}
    if "name" in fields:
        changes["name"] = _clean_name(body.name)  # 显式 null → ""（清空名称）
    if "description" in fields:
        # 缺失继承已存描述；显式 null 清空为 ""（不把 null 送进 envelope 解析）。
        changes["description"] = _clean_description(body.description)
    for field in ("root", "canvas", "sticky", "timezone", "root_token_id"):
        if field in fields:
            changes[field] = getattr(body, field)
    changes.update(_runtime_payload(body, fields))
    updated = _service(request, trees).update(
        tree_id, GraphPatch(**changes), base_document_sha256=body.base_document_sha256)
    return {
        "tree": tree_to_dict(updated),
        "snapshot_revision": _published_revision(request),
        "graph_status": request.app.state.publisher.status(),
        "warnings": [],
    }


@router.post("/trees/{tree_id}/copy", status_code=201)
def copy_tree(
    tree_id: str, body: TreeCopyIn, request: Request,
    trees: RoutingTreeRepo = Depends(get_tree_repo),
):
    copied = _service(request, trees).copy(
        tree_id, _clean_id(body.id), _clean_name(body.name))
    return {"tree": tree_to_dict(copied), "snapshot_revision": _published_revision(request)}


@router.delete("/trees/{tree_id}")
def delete_tree(
    tree_id: str, body: TreeDeleteIn, request: Request,
    trees: RoutingTreeRepo = Depends(get_tree_repo),
):
    """删除一张停用且非默认的决策组；不发布路由集。

    成功返回 ``{"deleted": "<id>"}``；未知/重复删除 404；启用或默认组结构化
    409 ``{"code": "tree_delete_not_allowed", "tree_id", "reason"}``；基线哈希
    过期/非法 409 ``graph_conflict``。
    """
    try:
        _service(request, trees).delete(
            tree_id, base_document_sha256=body.base_document_sha256)
    except TreeDeleteNotAllowed as exc:
        raise HTTPException(409, detail={
            "code": "tree_delete_not_allowed",
            "tree_id": exc.tree_id,
            "reason": exc.reason,
        }) from exc
    return {"deleted": tree_id}


@router.post("/trees/{tree_id}/enable")
def enable_tree(
    tree_id: str, request: Request,
    body: TreeLifecycleIn | None = None,
    trees: RoutingTreeRepo = Depends(get_tree_repo),
):
    _service(request, trees).enable(
        tree_id,
        base_document_sha256=getattr(body, "base_document_sha256", None))
    return _trees_payload(request, trees)


@router.post("/trees/{tree_id}/disable")
def disable_tree(
    tree_id: str, request: Request,
    trees: RoutingTreeRepo = Depends(get_tree_repo),
):
    _service(request, trees).disable(tree_id)
    return _trees_payload(request, trees)


@router.put("/trees/{tree_id}/root-token")
def update_root_token(
    tree_id: str, body: RootTokenUpdateIn, request: Request,
    trees: RoutingTreeRepo = Depends(get_tree_repo),
):
    """主 KEY 绑定设置：与普通保存共用校验/写入/发布路径。

    返回更新后的 tree、路由集 snapshot_revision、发布器 graph_status 与
    warnings（主 KEY 设置不产生警告，保留字段与普通保存一致）。
    """
    updated = _service(request, trees).set_root_token(
        tree_id, body.root_token_id,
        base_document_sha256=body.base_document_sha256)
    return {
        "tree": tree_to_dict(updated),
        "snapshot_revision": _published_revision(request),
        "graph_status": request.app.state.publisher.status(),
        "warnings": [],
    }


@router.post("/trees/{tree_id}/default")
def set_default(
    tree_id: str, request: Request,
    body: TreeLifecycleIn | None = None,
    trees: RoutingTreeRepo = Depends(get_tree_repo),
):
    """默认图事务：目标设默认并启用，旧默认图保持启用但改为非默认。"""
    _service(request, trees).set_default(
        tree_id,
        base_document_sha256=getattr(body, "base_document_sha256", None))
    return _trees_payload(request, trees)


def draft_tree(body: TryIn, stored: RoutingTree | None) -> RoutingTree:
    """按 spec §4.3 合并 envelope：root 优先；显式字段覆盖，缺失字段继承已存值。

    显式 null 与缺失不同：timezone null 原样交给图解析 → 422，sticky null
    重置为默认粘性配置。

    运行配置只有两个来源：草稿显式携带的完整四字段，或已存画布的快照。缺任何一个
    运行字段都拒绝（部分字段绝不从数据库补齐）；既没有 tree_id 也没有完整运行
    字段的 root-only 草稿同样拒绝。
    """
    root = body.root
    if root is None and stored is None:
        raise HTTPException(422, detail="try needs root or tree_id")
    fields = body.model_fields_set
    sticky_default = stored.sticky if stored else Sticky()
    timezone_default = stored.timezone if stored else "Asia/Shanghai"
    if "canvas" in fields:
        canvas = body.canvas
    elif root is None:
        canvas = canvas_to_dict(stored.root)
    else:
        canvas = None
    payload = {
        "id": stored.id if stored else "draft",
        "name": stored.name if stored else "",
        # 草稿只继承已存描述；TryIn 不携带描述（草稿试算不写盘、不回写元数据）。
        "description": stored.description if stored else "",
        "enabled": False, "default": False,
        # TryIn 没有 root_token_id 字段且 extra="forbid"：草稿绑定只继承已存图。
        "root_token_id": (stored.root_token_id if stored else 0),
        "root": root if root is not None else graph_to_dict(stored.root),
        "canvas": canvas,
        "timezone": body.timezone if "timezone" in fields else timezone_default,
        "sticky": body.sticky if "sticky" in fields else {
            "enabled": sticky_default.enabled, "ttl_seconds": sticky_default.ttl_seconds,
        },
    }
    runtime_fields = fields & RUNTIME_FIELDS
    if runtime_fields:
        payload.update({
            field: getattr(body, field) for field in runtime_fields
        })
    elif stored is not None:
        payload.update(runtime_to_dict(stored.runtime))
    try:
        return tree_from_dict(payload)
    except ValueError as exc:
        raise HTTPException(422, detail=issues_payload(graph_parse_failed(exc))) from exc


def _try_snapshot(request: Request, tree: RoutingTree):
    """草稿快照：运行配置完全来自草稿 envelope / 已存画布，不读任何运行时目录。

    JEV Key 由 ``app.state.jev_key_for`` 按图内 ``jev.id`` 查托管目录后解析
    （spec §5.3）：这是同步的 token-factory 调用，必须在线程里执行（见
    ``try_tree``），否则会阻塞事件循环。
    """
    return build_snapshot(
        tree=tree,
        **snapshot_parts(tree.runtime, jev_key_for=request.app.state.jev_key_for),
        compiled=compile_graph(tree.root),
    )


def _candidate_payload(candidate) -> dict:
    return {
        "target_id": candidate.target_id,
        "priority": candidate.priority,
        "via_node": candidate.via_node,
        "via_port": candidate.via_port,
        "wave": candidate.wave,
    }


def _wave_payload(wave) -> dict:
    return {
        "wave": wave.wave,
        "questions": list(wave.questions),
        "duration_ms": wave.duration_ms,
        "failed": wave.failed,
        "error": wave.error,
    }


@router.post("/try")
async def try_tree(
    body: TryIn, request: Request,
    trees: RoutingTreeRepo = Depends(get_tree_repo),
):
    """试算：按 spec §4.3 合并草稿 envelope 后 dry-run。

    请求必须带 ``tree_id`` 或 ``root``：两者都不带时 ``draft_tree`` 的既有
    guard 返回 422 ``try needs root or tree_id``。启用级问题只作为 warnings
    返回，不阻塞试算。
    """
    tree_id = body.tree_id
    stored = None
    if tree_id is not None:
        if not isinstance(tree_id, str) or not tree_id:
            raise HTTPException(422, detail="try tree_id must be a nonempty string")
        stored = _tree_or_404(trees, tree_id)
    tree = draft_tree(body, stored)
    # 结构校验是编译静态拓扑的前提；启用级问题只作为 warnings 返回，不阻塞试算（spec §4.3）。
    issues = validate_graph_structure(tree)
    if issues:
        raise HTTPException(422, detail=issues_payload(issues))
    # 启用级问题只作为 warnings 返回，不阻塞试算（spec §4.3）。
    # 内核没有全局 JSON 目录：画布与外围目录的差异由外围代理在 /try 响应上补齐
    # （routes_core_proxy），内核只报画布自身的启用级问题。
    warnings = issues_payload(tree_issues(tree))
    # 同步 TF 取 Key 放进线程：事件循环上的管理面请求不能被外部 HTTP 阻塞。
    snapshot = await asyncio.to_thread(_try_snapshot, request, tree)
    text = body.text
    if not isinstance(text, str):
        raise HTTPException(422, detail="try text must be a string")
    # 事实对象是必需 DTO 成员：缺失与显式 null 语义不同（前者 required、后者
    # invalid）。这里绝不回退默认值，也不接受部分/多余/非布尔事实。
    if "request_facts" not in body.model_fields_set:
        raise HTTPException(422, detail="request_facts_required")
    try:
        request_facts = RequestFacts.from_dict(body.request_facts)
    except ValueError as exc:
        raise HTTPException(422, detail="invalid_request_facts") from exc
    session_id = body.session_id if "session_id" in body.model_fields_set else ""
    if not isinstance(session_id, str) or len(session_id) > 256:
        raise HTTPException(422, detail="invalid session_id")
    now = None
    if body.now is not None:
        try:
            now = datetime.fromisoformat(body.now)
        except (TypeError, ValueError) as exc:
            raise HTTPException(422, detail="now must be an ISO datetime") from exc
    trace: list[dict] = []
    try:
        decision = await request.app.state.routing_service.route(
            snapshot,
            # 画布试跑必须经过同一个分析输入构造函数（design §4.2），仍不写决策日志。
            RoutingRequest.from_text(
                snapshot, text, request_facts=request_facts,
                session_id=session_id),
            now=now, dry_run=True, trace_sink=trace,
        )
    except (RoutingMiss, NoAvailableBackend) as exc:
        raise HTTPException(503, detail=str(exc)) from exc
    trace[:] = present_trace(trace)
    try:
        return {
            "outcome": {
                "type": "hit",
                "model": decision.model,
                "target_id": decision.target_id,
                "reasoning": decision.reasoning,
                "selection_reason": decision.selection_reason,
                "fallback_reason": decision.fallback_reason,
                "sticky_hit": decision.sticky_hit,
                "policy_path": decision.policy_path,
                "candidates": [_candidate_payload(candidate) for candidate in decision.candidates],
                "waves": [_wave_payload(wave) for wave in decision.waves],
            },
            "answers": {node_id: answer_to_dict(answer) for node_id, answer in decision.answers.items()},
            "request_facts": request_facts.to_dict(),
            "trace": decision.trace,
            "tree_id": snapshot.tree_id,
            "tree_revision": snapshot.tree_revision,
            "snapshot_revision": snapshot.snapshot_revision,
            "runtime": runtime_to_dict(tree.runtime),
            "warnings": warnings,
            "draft": body.root is not None,
        }
    finally:
        decision.release()
