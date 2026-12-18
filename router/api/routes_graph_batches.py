"""Kernel-side atomic multi-graph batch: ``POST /internal/v1/graph-batches``.

开源保留能力（spec §4.3.3）：外围拥有 SQLite（目录），内核拥有图 JSON；一笔目录写
可能同时触碰多份图文档。本端点给外围一个条件批次，使两个存储不会被批次本身写成
半更新状态。提交协议与 v7 图生命周期写入（``GraphService``）完全一致：

1. 严格校验每份候选（启用候选走启用级 ``tree_issues``，停用草稿走
   ``draft_issues``——只放宽空 target 模型；随后 ``graph_document_bytes`` 即将
   写出的字节必须可被仓库原样读回）——任一非法候选整批 422，一个文件都不动；
2. 候选写入后的完整启用集合必须能装配成合法路由集（``route_set_indices``：恰好
   一张默认图、主 KEY 唯一且必填）——不变量破坏在写盘前 422；
3. ``RoutingTreeRepo.stage_updates`` 在发布锁内复核全部基线 ``document_sha256``
   并暂存目标文档——任一哈希过期整批 409 ``graph_conflict``，且尚未改写任何文件；
4. ``RouteSetCommitter.commit`` 完成提交 → 候选快照装配 → 指纹复核 → 发布；任何
   失败整批回滚（恢复原字节）并抛出原异常，绝不发布半份路由集。

成功响应是 ``{"trees": [tree_to_dict(committed document), ...]}``（请求顺序）；
每份文档携带新的 ``document_sha256``，外围 SQLite 提交失败后可用新基线哈希做反向
补偿。

提交后的失败绝不伪装成「未提交」：

* 响应从内存中的候选 + 已提交字节的 SHA-256 构造，**不**重读 ``repo.get()``，
  因此提交后的读取/序列化抖动不会产出普通 500；
* 若构造响应仍然意外失败，路由回答 500
  ``{"detail": {"code": "graph_batch_committed", ...}}``——显式的「已提交但未
  确认」信号，让 ``CoreClient`` 探测并补偿，而不是把 SQLite 回滚得好像什么都没写。

``writes: []`` 是显式的 no-op 成功：外围从不发空批次（纯 SQLite 目录写会跳过），
把它当作 no-op 让 wire 契约保持完备，而不是发明一个错误分支。
"""
from __future__ import annotations

import hashlib
import logging
from dataclasses import replace
from typing import Any

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, ConfigDict

from router.api.issue_presenter import issues_payload
from router.control.errors import ValidationFailed
from router.control.graphs import graph_parse_failed
from router.control.route_set_commit import RouteSetCommitter
from router.control.validation import draft_issues, tree_issues
from router.routing.document import graph_document_bytes, parse_graph_document
from router.routing.graph.validate import Issue
from router.routing.route_set import RouteSetInvariantError, route_set_indices
from router.routing.tree import (
    RoutingTree,
    tree_from_dict,
    tree_revision_of,
    tree_to_dict,
)
from router.store.routing_trees import RoutingTreeRepo

logger = logging.getLogger(__name__)

router = APIRouter()

#: 单条批次写只允许这两个字段（未知字段=客户端 bug，立即 422）。
_WRITE_FIELDS = {"tree", "base_document_sha256"}


class GraphBatchIn(BaseModel):
    """``{"writes": [{"tree": <tree_to_dict>, "base_document_sha256": <sha>}]}``。"""

    model_config = ConfigDict(extra="forbid")

    writes: Any = None


def _reject(message: str) -> None:
    """请求结构非法 → 422 Issue 数组（与图校验共用同一载荷形状）。"""
    raise HTTPException(
        422,
        detail=issues_payload(
            [Issue("graph_parse_error", params={"detail": message})]),
    )


def _parse_writes(raw) -> list[tuple[RoutingTree, str]]:
    """解析并做请求级校验；返回 ``(候选画布, 基线哈希)`` 列表（保持请求顺序）。"""
    if not isinstance(raw, list):
        _reject("graph batch writes must be a list")
    writes: list[tuple[RoutingTree, str]] = []
    seen: set[str] = set()
    for index, item in enumerate(raw):
        if not isinstance(item, dict):
            _reject(f"writes[{index}] must be an object")
        unknown = sorted(set(item) - _WRITE_FIELDS)
        if unknown:
            _reject(f"writes[{index}] has unknown fields: {', '.join(unknown)}")
        base = item.get("base_document_sha256")
        if not isinstance(base, str) or not base:
            _reject(f"writes[{index}].base_document_sha256 must be a nonempty string")
        document = item.get("tree")
        if not isinstance(document, dict):
            _reject(f"writes[{index}].tree must be an object")
        try:
            candidate = tree_from_dict(document)
        except (TypeError, ValueError) as exc:
            raise ValidationFailed(graph_parse_failed(exc)) from exc
        if candidate.id in seen:
            _reject(f"duplicate tree in graph batch: {candidate.id}")
        seen.add(candidate.id)
        writes.append((candidate, base))
    return writes


def _candidate_issues(candidate: RoutingTree) -> list[Issue]:
    """严格校验一份候选画布：按生命周期分档合法且写出的字节可被仓库原样读回。

    与 ``GraphService.update`` 同一分档（mirror ``graphs.py``）：

    * 启用候选做启用级 ``tree_issues``（能给出可定位的推理档位/时段/JEV issue，
      空 target 模型仍是 ``target_models_required`` 422）；
    * 停用草稿（含待配置副本：``enabled=false``、``root_token_id=0``、target
      models 为空）做 ``draft_issues``——只过滤 ``target_models_required``，
      未知模型/provider/时段/JEV/推理档位等仍被拒绝。

    随后对**所有**候选按 ``graph_document_bytes`` 即将写出的字节做一次完整 v7
    文档解析。校验不会用候选的 provider 推理协议重新校验模型 profile；只靠
    issue 校验会让「provider 协议翻转后非启用候选 profile 非法」这类候选直接
    落盘，随后 ``trees.list()`` 抛 ``GraphStorageError``。
    """
    issues = tree_issues(candidate) if candidate.enabled else draft_issues(candidate)
    if issues:
        return issues
    try:
        # 校验「即将写出的字节」：仓储按给定 v7 文档原样落盘，因此直接解析
        # 这份文档，保证提交后仓库可读回。
        parse_graph_document(
            graph_document_bytes(candidate),
            tree_id=candidate.id,
            updated_at=candidate.updated_at,
            document_sha256=candidate.document_sha256,
        )
    except (ValueError, TypeError) as exc:
        return graph_parse_failed(exc)
    return []


def _route_set_issue(exc: RouteSetInvariantError) -> Issue:
    """路由集不变量错误 → 422 Issue（与 ``GraphService`` 的映射一致）。

    ``root_token_conflict`` 携带 root 与涉事图 id；``root_token_id_required``
    只携带图 id（没有具体令牌可指）；``no_default_tree`` 携带默认图候选。
    """
    if exc.code == "root_token_id_required":
        return Issue(exc.code, params={"tree_ids": list(exc.tree_ids)})
    return Issue(exc.code, params={
        "root_token_id": exc.root_token_id,
        "tree_ids": list(exc.tree_ids),
    })


def _resulting_enabled(repo: RoutingTreeRepo,
                       candidates: list[RoutingTree]) -> list[RoutingTree]:
    """候选写入后的完整启用集合（排序与 ``enabled()`` 一致：按 id）。"""
    by_id = {candidate.id: candidate for candidate in candidates}
    resulting = [by_id.get(tree.id, tree) for tree in repo.list()]
    return sorted((tree for tree in resulting if tree.enabled),
                  key=lambda tree: tree.id)


def _committed_documents(updates: list[tuple[RoutingTree, str]]
                         ) -> list[RoutingTree]:
    """提交后的内存文档：候选内容 + 已提交字节的 SHA-256（不重读文件）。"""
    committed: list[RoutingTree] = []
    for candidate, _base in updates:
        content = graph_document_bytes(candidate)
        committed.append(replace(
            candidate,
            tree_revision=tree_revision_of(candidate),
            document_sha256=hashlib.sha256(content).hexdigest(),
        ))
    return committed


@router.post("/graph-batches")
def replace_graph_batch(body: GraphBatchIn, request: Request):
    writes = _parse_writes(body.writes)
    if not writes:
        return {"trees": []}

    repo: RoutingTreeRepo = request.app.state.graph_repo
    publisher = request.app.state.publisher
    committer = RouteSetCommitter(publisher)
    # 一个发布锁：候选校验、路由集校验、基线暂存、提交与发布处于同一临界区，
    # 内核是唯一图写者（全局约束 2）。
    with publisher.locked():
        # 严格候选校验：任一份非法 → 422，且文件一个都没动。
        for candidate, _base in writes:
            issues = _candidate_issues(candidate)
            if issues:
                raise ValidationFailed(issues)
        # 结果启用集合必须能装配成完整路由集（启用校验 + 默认图/主 KEY 不变量）；
        # 提交前校验保证失败时不会先落盘再发现无法发布。
        try:
            route_set_indices(
                _resulting_enabled(repo, [candidate for candidate, _ in writes]))
        except RouteSetInvariantError as exc:
            raise ValidationFailed([_route_set_issue(exc)]) from exc
        # 基线门：stage_updates 复核全部基线哈希并暂存目标文档；任一过期 →
        # 整批 409，且尚未改写任何文件。
        batch = repo.stage_updates(writes)
        # 提交 → 装配 → 指纹复核 → 发布；任何失败整批回滚并抛出原异常
        # （不注入拒绝谓词：图从不保留失败写入）。
        committer.commit(batch)
        # 以下全是提交后的步骤：失败绝不能再产生「未提交」的答案。
        try:
            committed = _committed_documents(writes)
            return {"trees": [tree_to_dict(tree) for tree in committed]}
        except Exception as exc:  # noqa: BLE001 - 提交后必须显式回答不确定
            logger.critical(
                "kernel graph batch %s was committed and published, but its "
                "response could not be built: %s",
                [candidate.id for candidate, _base in writes], exc,
                exc_info=exc)
            raise HTTPException(500, detail={
                "code": "graph_batch_committed",
                "message": (
                    "graph batch was committed and published but its response "
                    f"could not be built: {exc}"),
            }) from exc
