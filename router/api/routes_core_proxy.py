"""Peripheral graph-management proxy to the decision kernel.

The kernel owns the graph JSON and its management API (``/internal/v1/trees*``
and ``/internal/v1/try``).  ``create_app()`` mounts this router at ``/admin`` in
place of the old local tree routes: the peripheral has no graph repository or
publisher any more, so every graph request must cross this boundary.

Design rules:

* exactly the eleven routes below are proxied — no catch-all, so a new kernel
  management route is a conscious change here (and a visible one in the API);
* ``/try`` is the one deliberate exception to "reply verbatim": the kernel owns
  no catalog rows, so the peripheral re-attaches the read-only
  canvas-vs-catalog drift hints (``runtime_mismatch``, hint level) to the
  kernel's ``warnings``.  Providers/models/time periods are compared against
  the peripheral SQLite catalog and JEV against the Core-managed catalog (the
  optional ``core.json`` projection is not a comparison source).  This is the
  only place the comparison can run after the split, and a comparison failure
  is dropped instead of failing the dry-run;
* the request JSON body is forwarded untouched (validation, including the 422
  issue arrays, belongs to the kernel) and the kernel status/body are returned
  verbatim (a non-object body is wrapped under ``detail``);
* 鉴权位于外围之外（ingress/集群层），浏览器 Authorization 不转发给内核: this module never
  reads the browser ``Authorization`` header and never sends it to the kernel;
* 开源保留（spec §4.3.4）：每次成功的变更写一条外围 ``changes`` 审计行（内核没有
  SQLite）——尽力而为，审计失败绝不使代理写失败；``GET`` 与 dry-run ``/try`` 不写
  审计行。图本身仍只由内核写：外围数据库里没有任何图快照。
"""
from __future__ import annotations

import json
import logging
import sqlite3
from urllib.parse import quote

import httpx
from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import JSONResponse

from router.api.deps import get_conn
from router.api.issue_presenter import issues_payload
from router.api.root_token_guard import (
    guard_enable,
    guard_root_token_update,
    guard_tree_update,
)
from router.control.consistency import load_sqlite_catalog, runtime_mismatch_issues
from router.routing.runtime import runtime_from_dict
from router.store.repositories import ChangeRepo, now_iso

router = APIRouter()
logger = logging.getLogger(__name__)


# --------------------------------------------------------------------------- #
# Transport helpers
# --------------------------------------------------------------------------- #
async def _payload(request: Request):
    """Forward the request JSON body verbatim; an empty body means "no body"."""
    raw = await request.body()
    if not raw:
        return None
    try:
        return json.loads(raw)
    except ValueError:
        # Malformed JSON is not a kernel decision: reject it at the boundary.
        raise HTTPException(400, detail="invalid_json") from None


def _json_response(status_code: int, body) -> JSONResponse:
    """Kernel reply → peripheral reply verbatim; wrap a non-object body."""
    if not isinstance(body, dict):
        body = {"detail": body}
    return JSONResponse(status_code=status_code, content=body)


_READ_REQUEST_BODY = object()


async def _forward(request: Request, method: str, path: str, *,
                   payload=_READ_REQUEST_BODY, conn=None,
                   audit=None) -> JSONResponse:
    """Proxy one management call at ``path`` and audit a successful mutation.

    The kernel is the only graph writer; the only local write is the best-effort
    ``changes`` audit row (open-source preservation, spec §4.3.4).
    """
    if payload is _READ_REQUEST_BODY:
        payload = None if method == "GET" else await _payload(request)
    try:
        status, body = await request.app.state.core.admin_json(
            method, path, payload)
    except httpx.HTTPError:
        # The kernel is the only graph writer: without it, management is
        # unavailable (the same 503 class as the kernel's own graph errors).
        logger.exception("kernel graph request failed: %s %s", method, path)
        return JSONResponse(
            status_code=503, content={"detail": {"code": "core_unavailable"}})
    if audit is not None and 200 <= status < 300:
        action, detail = audit(payload, body)
        _record_audit(conn, action, detail)
    return _json_response(status, body)


def _record_audit(conn, action: str, detail: dict) -> None:
    """Append one peripheral ``changes`` row (kind ``tree``), mirroring local ops.

    The kernel already committed the graph: an audit failure must never turn the
    proxied write into an error, so it is logged and dropped here (same policy as
    the catalog routes' audit callback).
    """
    if conn is None:
        return
    try:
        ChangeRepo(conn).record(now_iso(), "tree", {"action": action, **detail})
    except Exception:  # noqa: BLE001 - best-effort audit, never fail the write
        logger.exception(
            "proxied graph change committed but peripheral audit write failed: %s",
            action)


def _tree_path(tree_id: str) -> str:
    return "/trees/" + quote(tree_id, safe="")


def _core_tree_id(body) -> str:
    """Tree id reported by the kernel answer (empty when it reported none)."""
    tree = body.get("tree") if isinstance(body, dict) else None
    tree_id = tree.get("id") if isinstance(tree, dict) else None
    return tree_id if isinstance(tree_id, str) else ""


def _core_tree_revision(body) -> str:
    tree = body.get("tree") if isinstance(body, dict) else None
    revision = tree.get("tree_revision") if isinstance(tree, dict) else None
    return revision if isinstance(revision, str) else ""


def _requested_id(payload) -> str:
    tree_id = payload.get("id") if isinstance(payload, dict) else None
    return tree_id if isinstance(tree_id, str) else ""


# --------------------------------------------------------------------------- #
# The eleven proxied management routes
# --------------------------------------------------------------------------- #
@router.get("/trees")
async def list_trees(request: Request):
    return await _forward(request, "GET", "/trees")


@router.post("/trees")
async def create_tree(request: Request,
                      conn: sqlite3.Connection = Depends(get_conn)):
    return await _forward(
        request, "POST", "/trees", conn=conn,
        audit=lambda payload, body: (
            "create", {"id": _core_tree_id(body) or _requested_id(payload)}))


@router.get("/trees/{tree_id}")
async def get_tree(tree_id: str, request: Request):
    return await _forward(request, "GET", _tree_path(tree_id))


@router.put("/trees/{tree_id}")
async def update_tree(
        tree_id: str, request: Request,
        conn: sqlite3.Connection = Depends(get_conn)):
    # 已启用图的保存（请求体带画布/root 变更）先做外围校验；请求体读一次，
    # 转发复用（Starlette 缓存 body，重复读取无害）。
    payload = await _payload(request)
    guard = await guard_tree_update(request, tree_id, payload)
    if guard is not None:
        return guard
    return await _forward(
        request, "PUT", _tree_path(tree_id), conn=conn,
        audit=lambda payload, body: (
            "update",
            {"id": tree_id, "tree_revision": _core_tree_revision(body)}))


@router.delete("/trees/{tree_id}")
async def delete_tree(
        tree_id: str, request: Request,
        conn: sqlite3.Connection = Depends(get_conn)):
    # DELETE 的请求体同样原样转发（内核按 base_document_sha256 做并发基线核对）。
    return await _forward(
        request, "DELETE", _tree_path(tree_id), conn=conn,
        audit=lambda payload, body: ("delete", {"id": tree_id}))


@router.post("/trees/{tree_id}/copy")
async def copy_tree(
        tree_id: str, request: Request,
        conn: sqlite3.Connection = Depends(get_conn)):
    return await _forward(
        request, "POST", _tree_path(tree_id) + "/copy", conn=conn,
        audit=lambda payload, body: (
            "copy", {"source": tree_id,
                     "id": _core_tree_id(body) or _requested_id(payload)}))


@router.post("/trees/{tree_id}/enable")
async def enable_tree(
        tree_id: str, request: Request,
        conn: sqlite3.Connection = Depends(get_conn)):
    # 启用前校验 main KEY 资格与画布模型（spec §7.2）：TF 未配置时放行，
    # TF 不可达时 fail closed，绝不把校验失败的启用转发给内核。
    guard, base_document_sha256 = await guard_enable(request, tree_id)
    if guard is not None:
        return guard
    payload = ({"base_document_sha256": base_document_sha256}
               if base_document_sha256 else None)
    return await _forward(
        request, "POST", _tree_path(tree_id) + "/enable", payload=payload,
        conn=conn, audit=lambda payload, body: ("enable", {"id": tree_id}))


@router.post("/trees/{tree_id}/disable")
async def disable_tree(
        tree_id: str, request: Request,
        conn: sqlite3.Connection = Depends(get_conn)):
    return await _forward(
        request, "POST", _tree_path(tree_id) + "/disable", conn=conn,
        audit=lambda payload, body: ("disable", {"id": tree_id}))


@router.put("/trees/{tree_id}/root-token")
async def update_root_token(
        tree_id: str, request: Request,
        conn: sqlite3.Connection = Depends(get_conn)):
    # 主 KEY 绑定设置与普通保存共用同一条内核写入路径。
    # 换绑先校验新 root（来自请求体）与当前画布（来自内核文档），spec §7.2。
    payload = await _payload(request)
    guard = await guard_root_token_update(request, tree_id, payload)
    if guard is not None:
        return guard
    return await _forward(
        request, "PUT", _tree_path(tree_id) + "/root-token", conn=conn,
        audit=lambda payload, body: (
            "update",
            {"id": tree_id, "tree_revision": _core_tree_revision(body)}))


@router.post("/trees/{tree_id}/default")
async def set_default(
        tree_id: str, request: Request,
        conn: sqlite3.Connection = Depends(get_conn)):
    # 设为默认会启用目标图（内核 set_default = enabled=True, default=True），
    # 与 /enable 跨越同一条「enabled ⇒ validated」边界（spec §7.2）：停用草稿
    # 被设为默认时同样必须先校验其绑定 root 与画布模型，否则绕过校验直接启用。
    # 校验读的是内核当前文档（含待启用的绑定/画布），通过后才转发写操作。
    guard, base_document_sha256 = await guard_enable(request, tree_id)
    if guard is not None:
        return guard
    payload = ({"base_document_sha256": base_document_sha256}
               if base_document_sha256 else None)
    return await _forward(
        request, "POST", _tree_path(tree_id) + "/default", payload=payload,
        conn=conn, audit=lambda payload, body: ("set_default", {"id": tree_id}))


@router.post("/try")
async def try_tree(request: Request):
    """Dry-run via the kernel; re-attach the peripheral catalog drift hints."""
    payload = await _payload(request)
    try:
        status, body = await request.app.state.core.admin_json(
            "POST", "/try", payload)
    except httpx.HTTPError:
        logger.exception("kernel graph request failed: POST /try")
        return JSONResponse(
            status_code=503, content={"detail": {"code": "core_unavailable"}})
    if status == 200 and isinstance(body, dict) and isinstance(payload, dict):
        await _merge_runtime_mismatch(request, body)
    return _json_response(status, body)


async def _merge_runtime_mismatch(request: Request, body: dict) -> None:
    """Compare the kernel's effective runtime with the SQLite + Core catalogs."""
    if not isinstance(body.get("warnings"), list) or body.get("runtime") is None:
        return
    try:
        runtime = runtime_from_dict(body["runtime"])
        catalog = _sqlite_catalog(request)
        issues = runtime_mismatch_issues(
            catalog, runtime, await _jev_services(request))
        if issues:
            body["warnings"] = body["warnings"] + issues_payload(issues)
    except Exception:  # noqa: BLE001 - hints are best-effort by contract
        logger.exception("peripheral /try drift comparison failed")


def _sqlite_catalog(request: Request):
    """Best-effort peripheral SQLite catalog snapshot for drift hints.

    Read failure (missing/corrupt database, migration gap) is logged and turns
    into ``None`` so the provider/model/period sections are skipped while the
    Core JEV comparison still runs; it can never fail ``/admin/try``.
    """
    try:
        return load_sqlite_catalog(request.app.state.settings.db_path)
    except Exception:  # noqa: BLE001 - hints are best-effort by contract
        logger.warning(
            "peripheral SQLite catalog read failed; skipping database drift hints",
            exc_info=True)
        return None


async def _jev_services(request: Request) -> list[dict] | None:
    """动态 JEV 目录（Core 托管）。

    ``None`` 表示这次没读到目录（Core 不可用 / 非 200 / 形状不对）：调用方必须
    跳过 JEV 比较，绝不能把「读不到」当成「目录为空」——否则会凭空生成
    ``runtime_mismatch`` 的 ``jev.id`` hint。空列表才表示目录确实为空。
    """
    try:
        status, body = await request.app.state.core.admin_json(
            "GET", "/jev-services", None)
    except httpx.HTTPError:
        return None
    if status != 200 or not isinstance(body, dict):
        return None
    services = body.get("services")
    if not isinstance(services, list):
        return None
    return [item for item in services if isinstance(item, dict)]
