"""Core 托管 JEV 服务目录的管理面（spec §6）。

端点全部在 ``/internal/v1`` 下，由 Console 的 ``/admin/jev*`` 显式代理：

* ``GET    /jev-services``               目录 + revision
* ``POST   /jev-services``               新增（携带 ``base_revision``）
* ``PUT    /jev-services/{id}``          修改（影响确认 / 全部引用图同步）
* ``DELETE /jev-services/{id}``          删除（只允许零引用）
* ``GET    /jev-services/{id}/impact``   只读影响预览
* ``POST   /jev-services/test``          表单草稿试连（不写目录、不改图）

请求 DTO 一律 ``extra="forbid"``；``service`` 只接受 8 个非密钥字段——``base_url``
由 Core 按自己的 token-factory 配置生成，``key_env``/``api_key``/``authorization``
一律 422，浏览器永远选不了地址或凭据。试连用草稿的 ``token_id`` 现场取 Key，
因此新增服务无需先保存。
"""
from __future__ import annotations

import asyncio
from dataclasses import replace

from fastapi import APIRouter, Request
from pydantic import BaseModel, ConfigDict, Field

from router.api.issue_presenter import issues_payload
from router.control.jev_services import JevCatalogError, JevCatalogService
from router.jev.catalog import ManagedJevService
from router.jev.client import (
    ChoiceAnswer, DecisionQuestion, JevCandidate, JevError, NoulAnswer,
    ScoreAnswer, build_payload,
)
from router.jev.token_factory import JevCredentialError

router = APIRouter()

TEST_TEXT_LIMIT = 10000
#: 标准探针：一张中文客服工单，工单留言可换，其余问题与候选固定（与任何图无关）。
DEFAULT_TEST_TEXT = "同一订单被扣款两次，请立即退还多扣的款项。"
PROBE_STATE_TEMPLATE = (
    "【客服工单】\n"
    "工单号：T-1024\n"
    "客户留言：\n{request}\n\n"
    "【任务】请回答下面的路由问题。"
)
PROBE_TEAM_CANDIDATES = (
    JevCandidate("billing", "账单退款", "重复扣款、退款、发票、支付与账单相关的问题。"),
    JevCandidate("technical", "技术支持", "系统故障、接口集成、账号与技术相关的问题。"),
    JevCandidate("other", "其他", "不属于账单退款或技术支持的问题。"),
)
#: 三类问题一次发完：choice 选团队、noul 判紧急、score 评严重度。
PROBE_QUESTIONS = {
    "routing_team": DecisionQuestion(
        "choice", "这张客服工单应该由哪个团队处理？", PROBE_TEAM_CANDIDATES),
    "is_urgent": DecisionQuestion(
        "noul", "客户是否明确表达紧急，或要求立即处理？"),
    "severity": DecisionQuestion(
        "score", "问题严重程度如何？1=常规，2=需要尽快处理，3=紧急。",
        criteria=(1, 2, 3)),
}
PROBE_SEVERITY_LABELS = {1: "常规", 2: "需要尽快处理", 3: "紧急"}

#: 写请求允许的服务字段：目录专有的 ``token_id`` + v7 快照的可写字段。
INPUT_FIELDS = frozenset({
    "id", "token_id", "model", "timeout_seconds",
    "state_template", "input_tokens", "context_tokens",
})


class JevServiceWriteIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    service: dict
    base_revision: str
    impact_confirmed: bool = False
    graph_base_documents: dict[str, str] = Field(default_factory=dict)


class JevServiceDeleteIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    base_revision: str


class JevDraftTestIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    service: dict
    text: str = DEFAULT_TEST_TEXT


def _catalog_service(request: Request) -> JevCatalogService:
    return JevCatalogService(
        request.app.state.graph_repo,
        request.app.state.publisher,
        request.app.state.jev_catalog,
    )


def _rendered_result(result: dict) -> dict:
    """把 ``publish_error.issues``（机器 ``Issue``）渲染成控制台双语载荷。

    控制层只带机器字段（它不依赖 ``router.api``）；响应形状与 422 的
    ``detail`` 共用 ``issues_payload``，避免再出现私造的 ``Issue.payload()``。
    """
    failure = result.get("publish_error")
    issues = failure.get("issues") if isinstance(failure, dict) else None
    if not isinstance(issues, list) or not issues:
        return result
    return {
        **result,
        "publish_error": {**failure, "issues": issues_payload(issues)},
    }


def _service_from_payload(request: Request, raw) -> ManagedJevService:
    """严格构造目录条目；``base_url`` 只来自 Core 配置。"""
    if not isinstance(raw, dict):
        raise JevCatalogError(
            422, "jev_service_invalid", detail="service must be an object")
    unknown = sorted(set(raw) - INPUT_FIELDS)
    if unknown:
        raise JevCatalogError(
            422, "jev_service_invalid",
            detail="unknown field(s): " + ", ".join(unknown))
    base_url = (request.app.state.settings.token_factory_base_url or "").rstrip("/")
    if not base_url:
        # 没有 token-factory 就没有 Key 来源：不允许先存一个注定不可用的服务。
        raise JevCatalogError(503, "token_factory_not_configured")
    try:
        return ManagedJevService(base_url=base_url, **raw)
    except TypeError as exc:
        raise JevCatalogError(
            422, "jev_service_invalid", detail=str(exc)) from exc
    except ValueError as exc:
        raise JevCatalogError(
            422, "jev_service_invalid", detail=str(exc)) from exc


@router.get("/jev-services")
def list_jev_services(request: Request):
    return _catalog_service(request).list()


@router.post("/jev-services", status_code=201)
def create_jev_service(body: JevServiceWriteIn, request: Request):
    service = _service_from_payload(request, body.service)
    return _rendered_result(
        _catalog_service(request).create(service, body.base_revision))


@router.get("/jev-services/{service_id}/impact")
def jev_service_impact(service_id: str, request: Request):
    return _catalog_service(request).impact(service_id)


@router.put("/jev-services/{service_id}")
def update_jev_service(service_id: str, body: JevServiceWriteIn,
                       request: Request):
    service = _service_from_payload(request, body.service)
    if service.id != service_id:
        raise JevCatalogError(
            422, "jev_service_invalid", detail="service id mismatch",
            id=service_id)
    return _rendered_result(_catalog_service(request).update(
        service_id, service, body.base_revision,
        impact_confirmed=body.impact_confirmed,
        graph_base_documents=body.graph_base_documents,
    ))


@router.delete("/jev-services/{service_id}")
def delete_jev_service(service_id: str, body: JevServiceDeleteIn,
                       request: Request):
    return _rendered_result(
        _catalog_service(request).delete(service_id, body.base_revision))


def _probe_answers_payload(answers: dict) -> dict:
    """把三类已解析答案渲染成控制台可展示的 JSON（含选中项的中文标签）。"""
    payload = {}
    for key, question in PROBE_QUESTIONS.items():
        answer = answers.get(key)
        if isinstance(answer, ChoiceAnswer) and question.question_type == "choice":
            labels = {candidate.key: candidate.label for candidate in question.options}
            payload[key] = {
                "type": "choice",
                "selected_key": answer.selected_key,
                "selected_label": labels[answer.selected_key],
                "labels": labels,
                "probabilities": answer.probabilities,
                "p_top": answer.p_top,
                "margin": answer.margin,
            }
        elif isinstance(answer, NoulAnswer) and question.question_type == "noul":
            payload[key] = {"type": "noul", "yes": answer.yes, "no": answer.no}
        elif isinstance(answer, ScoreAnswer) and question.question_type == "score":
            level = int(round(answer.value))
            payload[key] = {
                "type": "score",
                "value": answer.value,
                "label": PROBE_SEVERITY_LABELS.get(level),
            }
        else:
            raise JevCatalogError(502, "jev_bad_response")
    return payload


@router.post("/jev-services/test")
async def test_jev_service_draft(body: JevDraftTestIn, request: Request) -> dict:
    """草稿试连：用表单里的 ``token_id`` 现场取 Key，不写目录、不改图。

    发的是标准中文客服工单：``state`` 由固定工单模板生成，问题固定为
    choice / noul / score 三问；响应回显完整请求与三类答案，便于控制台展示。
    """
    service = _service_from_payload(request, body.service)
    if len(body.text) > TEST_TEXT_LIMIT:
        raise JevCatalogError(
            422, "jev_service_invalid",
            detail=f"text must be at most {TEST_TEXT_LIMIT} characters")
    # 同步 TF 客户端不阻塞事件循环：取 Key 与 JEV 调用各自在线程里跑。
    key = await asyncio.to_thread(request.app.state.jev_key_client.key, service.token_id)
    try:
        jev_settings = service.graph_service().settings(api_key=key)
        probe_settings = replace(jev_settings, state_template=PROBE_STATE_TEMPLATE)
    except ValueError as exc:
        raise JevCatalogError(
            422, "jev_service_invalid", detail=str(exc)) from exc
    try:
        answers = await request.app.state.jev_client.choose_many(
            probe_settings, body.text, PROBE_QUESTIONS)
    except JevError as exc:
        extra = {}
        if exc.status_code is not None:
            extra["upstream_status"] = exc.status_code
        if exc.upstream_body:
            extra["upstream_body"] = exc.upstream_body
        if exc.request_id:
            extra["request_id"] = exc.request_id
        raise JevCatalogError(
            502, "jev_upstream_error", detail=str(exc), **extra) from exc
    first = next(iter(answers.values()))
    return {
        "request": build_payload(probe_settings, body.text, PROBE_QUESTIONS),
        "answers": _probe_answers_payload(answers),
        "usage": first.usage,
        "duration_ms": first.duration_ms,
    }
