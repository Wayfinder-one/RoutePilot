"""公共 ``/admin/jev*``：Core 托管目录的显式代理 + SystemOne 凭据守卫（spec §4.2/§6）。

Console 保持**无持久状态**：目录只存在于 Core PVC，这里每个请求都转发到 Core 的
``/internal/v1/jev-services*``，并把 Core 的状态码与结构化 detail 原样返回（409
影响确认、409 引用保护、409 目录冲突、422 服务字段非法都是同一条路径）。

写路由（POST/PUT/DELETE/test）在转发前先做凭据校验（:func:`guard_jev_service`）：

* 未配置 token-factory → 503 ``token_factory_not_configured``（没有手工 ID 降级）；
* 令牌不存在/停用/过期 → 422 ``jev_token_not_found``；
* 模型不在该 Key 的 ``systemone`` 集合 → 422 ``jev_model_not_allowed``；
* 不要求 ``auto`` 权限，也不把子 KEY 映射到主 KEY：用实际选中的那份凭据。

浏览器 ``Authorization`` 永不转发：管理面鉴权在 ingress/集群层。
"""
from __future__ import annotations

import json
import logging

import httpx
from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse

from router.api.issue_presenter import issues_payload
from router.api.root_token_guard import guard_jev_service
from router.routing.graph.validate import Issue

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


def _issues_response(issues: list[Issue], status: int = 422) -> JSONResponse:
    return JSONResponse(status_code=status, content={"detail": issues_payload(issues)})


async def _forward(request: Request, method: str, path: str, payload=None):
    """原样转发到 Core；非对象回包包在 ``detail`` 下，传输失败统一 503。"""
    try:
        status, body = await request.app.state.core.admin_json(method, path, payload)
    except httpx.HTTPError:
        logger.exception("kernel JEV catalog request failed: %s %s", method, path)
        return JSONResponse(
            status_code=503, content={"detail": {"code": "core_unavailable"}})
    if not isinstance(body, dict):
        body = {"detail": body}
    return JSONResponse(status_code=status, content=body)


def _service_body(payload) -> dict | None:
    """从写请求里取出待校验的服务对象（形状非法交给 Core 422）。"""
    if not isinstance(payload, dict):
        return None
    service = payload.get("service")
    return service if isinstance(service, dict) else None


@router.get("/jev")
async def get_jev(request: Request):
    return await _forward(request, "GET", "/jev-services")


@router.get("/jev/{service_id}/impact")
async def jev_impact(service_id: str, request: Request):
    from urllib.parse import quote

    return await _forward(
        request, "GET", "/jev-services/" + quote(service_id, safe="") + "/impact")


@router.post("/jev", status_code=201)
async def create_jev(request: Request):
    payload = await _payload(request)
    guard = await guard_jev_service(request, _service_body(payload))
    if guard is not None:
        return guard
    return await _forward(request, "POST", "/jev-services", payload)


@router.put("/jev/{service_id}")
async def update_jev(service_id: str, request: Request):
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
        request, "PUT", "/jev-services/" + quote(service_id, safe=""), payload)


@router.delete("/jev/{service_id}")
async def delete_jev(service_id: str, request: Request):
    """删除只做转发：Core 才是引用保护的判定方（不需要模型拉取）。"""
    from urllib.parse import quote

    payload = await _payload(request)
    return await _forward(
        request, "DELETE", "/jev-services/" + quote(service_id, safe=""), payload)


@router.post("/jev/test")
async def test_jev(request: Request):
    """草稿试连：校验草稿的 Key/模型后转发给 Core（Key 只在 Core 内存里）。"""
    payload = await _payload(request)
    guard = await guard_jev_service(request, _service_body(payload))
    if guard is not None:
        return guard
    return await _forward(request, "POST", "/jev-services/test", payload)
