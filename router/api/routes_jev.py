"""公共 ``/admin/jev*``：Core 托管目录的显式代理 + SystemOne 凭据守卫（spec §4.2/§6）。

Console 保持**无持久状态**：目录只存在于 Core PVC，这里每个请求都转发到 Core 的
``/internal/v1/jev-services*``，并把 Core 的状态码与结构化 detail 原样返回（409
影响确认、409 引用保护、409 目录冲突、422 服务字段非法都是同一条路径）。

写路由（POST/PUT/DELETE/test）在转发前先做凭据校验（:func:`guard_jev_service`）：

* 未配置 token-factory → 503 ``token_factory_not_configured``（没有手工 ID 降级）；
* 令牌不存在/停用/过期 → 422 ``jev_token_not_found``；
* 模型不在该 Key 的 ``systemone`` 集合 → 422 ``jev_model_not_allowed``；
* 不要求 ``auto`` 权限，也不把子 KEY 映射到主 KEY：用实际选中的那份凭据。

管理角色门（admin/viewer）由 ``create_app`` 的 ``/admin`` 中间件统一执行：
viewer 的目录写/删/试连一律 403，到不了 Core。Core 提交成功的目录写同时落一条
外围 ``changes`` 审计行（开源保留，spec §4.3.4；best-effort，绝不影响已提交的
写入）：只记 action/id/model/token_id/changed_fields/synced_trees 这些非密钥
事实，**绝不**把 token-factory 管理 token 或任何明文 Key 写进审计。

浏览器 ``Authorization`` 永不转发给 Core（Core 只信集群边界）；``/admin/jev*``
的会话/角色门在外围 ``/admin`` 中间件（见上），代理本身不再做第二套鉴权。
"""
from __future__ import annotations

import json
import logging
import sqlite3

import httpx
from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import JSONResponse

from router.api.deps import get_conn
from router.api.issue_presenter import issues_payload
from router.api.root_token_guard import guard_jev_service
from router.routing.graph.validate import Issue
from router.store.repositories import ChangeRepo, now_iso

router = APIRouter()
logger = logging.getLogger(__name__)


async def _payload(request: Request):
    raw = await request.body()
    if not raw:
        return None
    try:
        return json.loads(raw)
    except ValueError:
        raise HTTPException(400, detail="invalid_json") from None


async def _forward(request: Request, method: str, path: str, payload=None, *,
                   conn: sqlite3.Connection | None = None, audit=None):
    """原样转发到 Core；非对象回包包在 ``detail`` 下，传输失败统一 503。

    ``audit`` 非空且 Core 返回 2xx 时，把 ``audit(payload, body)`` 给出的
    ``(action, detail)`` 写成一条外围 ``changes`` 行（kind ``jev``）。
    """
    try:
        status, body = await request.app.state.core.admin_json(method, path, payload)
    except httpx.HTTPError:
        logger.exception("kernel JEV catalog request failed: %s %s", method, path)
        return JSONResponse(
            status_code=503, content={"detail": {"code": "core_unavailable"}})
    if audit is not None and 200 <= status < 300:
        action, detail = audit(payload, body)
        _record_audit(conn, action, detail)
    if not isinstance(body, dict):
        body = {"detail": body}
    return JSONResponse(status_code=status, content=body)


def _record_audit(conn: sqlite3.Connection | None, action: str, detail: dict) -> None:
    """Append one peripheral ``changes`` row (kind ``jev``), best-effort.

    The kernel already committed the catalog write: an audit failure must never
    turn the proxied write into an error (same policy as the graph proxy's
    ``_record_audit``).  Callers pass non-secret facts only — never the
    token-factory admin token and never a plaintext service key.
    """
    if conn is None:
        return
    try:
        ChangeRepo(conn).record(now_iso(), "jev", {"action": action, **detail})
    except Exception:  # noqa: BLE001 - best-effort audit, never fail the write
        logger.exception(
            "proxied JEV change committed but peripheral audit write failed: %s",
            action)


def _issues_response(issues: list[Issue], status: int = 422) -> JSONResponse:
    return JSONResponse(status_code=status, content={"detail": issues_payload(issues)})


def _service_body(payload) -> dict | None:
    """从写请求里取出待校验的服务对象（形状非法交给 Core 422）。"""
    if not isinstance(payload, dict):
        return None
    service = payload.get("service")
    return service if isinstance(service, dict) else None


def _committed_service(payload, body) -> dict:
    """Core 写响应里的服务条目（删除响应为 ``None``）；缺省回退请求体。"""
    service = body.get("service") if isinstance(body, dict) else None
    if isinstance(service, dict):
        return service
    requested = _service_body(payload)
    return requested if requested is not None else {}


def _synced_trees(body) -> list:
    """Core 响应里实际同步改写的图 id（新增/删除恒为空列表）。"""
    updated = body.get("updated_trees") if isinstance(body, dict) else None
    return list(updated) if isinstance(updated, list) else []


def _audit_create(payload, body):
    service = _committed_service(payload, body)
    return "create", {
        "id": service.get("id", ""),
        "model": service.get("model", ""),
        "token_id": service.get("token_id"),
        "synced_trees": _synced_trees(body),
    }


def _audit_update(payload, body):
    service = _committed_service(payload, body)
    changed = body.get("changed_fields") if isinstance(body, dict) else None
    return "update", {
        "id": service.get("id", ""),
        "model": service.get("model", ""),
        "token_id": service.get("token_id"),
        "changed_fields": list(changed) if isinstance(changed, list) else [],
        "synced_trees": _synced_trees(body),
    }


@router.get("/jev")
async def get_jev(request: Request):
    return await _forward(request, "GET", "/jev-services")


@router.get("/jev/{service_id}/impact")
async def jev_impact(service_id: str, request: Request):
    from urllib.parse import quote

    return await _forward(
        request, "GET", "/jev-services/" + quote(service_id, safe="") + "/impact")


@router.post("/jev", status_code=201)
async def create_jev(request: Request,
                     conn: sqlite3.Connection = Depends(get_conn)):
    payload = await _payload(request)
    guard = await guard_jev_service(request, _service_body(payload))
    if guard is not None:
        return guard
    return await _forward(
        request, "POST", "/jev-services", payload, conn=conn,
        audit=_audit_create)


@router.put("/jev/{service_id}")
async def update_jev(service_id: str, request: Request,
                     conn: sqlite3.Connection = Depends(get_conn)):
    from urllib.parse import quote

    payload = await _payload(request)
    service = _service_body(payload)
    if service is not None and service.get("id") != service_id:
        return _issues_response([Issue(
            "jev_service_invalid", params={"detail": "service id mismatch"})])
    guard = await guard_jev_service(request, service)
    if guard is not None:
        return guard
    return await _forward(
        request, "PUT", "/jev-services/" + quote(service_id, safe=""), payload,
        conn=conn, audit=_audit_update)


@router.delete("/jev/{service_id}")
async def delete_jev(service_id: str, request: Request,
                     conn: sqlite3.Connection = Depends(get_conn)):
    """删除只做转发：Core 才是引用保护的判定方（不需要模型拉取）。"""
    from urllib.parse import quote

    payload = await _payload(request)
    return await _forward(
        request, "DELETE", "/jev-services/" + quote(service_id, safe=""), payload,
        conn=conn,
        audit=lambda payload, body: (
            "delete", {"id": service_id, "synced_trees": _synced_trees(body)}))


@router.post("/jev/test")
async def test_jev(request: Request):
    """草稿试连：校验草稿的 Key/模型后转发给 Core（Key 只在 Core 内存里）。"""
    payload = await _payload(request)
    guard = await guard_jev_service(request, _service_body(payload))
    if guard is not None:
        return guard
    return await _forward(request, "POST", "/jev-services/test", payload)
