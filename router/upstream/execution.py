"""外围执行目录：把一次内核决策变成一次上游调用。

两个**显式**入口，对应 spec §6.3 的两条凭据通道，绝不互相隐式回退：

* :func:`backend_for_decision` —— 可信内部入口（``/internal/v1/...``）专用。
  内核决策携带非密钥 provider 事实（name/base_url）；外围在全局 JSON 目录
  （``app.state.catalog.providers``）里确认 provider 与 ``base_url`` 一致
  （不一致是 503 ``execution_catalog_mismatch``：不调用上游、不拿其它渠道
  凭据顶替），再把调用方从 ``X-RoutePilot-Authorization`` 选出的凭据原样
  恢复成唯一上游 ``Authorization``（design §3.2）。本函数不读 SQLite、不读
  任何环境变量；旧文档里的 ``providers[*].key_env`` 仍被解析（兼容存量
  core.json），但**不再用于模型执行**。
* :func:`sqlite_backend_for_decision` —— 开源公开入口（``/v1`` 与固定模型
  测试对话）专用（spec §4.3.2）。同样的目录一致性核对，但 provider 目录来自
  外围 SQLite（models ⋈ providers），凭据是目录里存的/环境声明的 Provider
  Key；本函数不读任何请求头（包括内部专用的 ``X-RoutePilot-Authorization``）。

上游端点由调用方以服务端描述符传入：chat 用默认的 ``/chat/completions``，
同步图片生成传 ``/images/generations``；只有路径可变，provider 来源仍必须
与目录逐字一致。

凭据直通（design §3.2）：RoutePilot 不做用户请求鉴权，也不持有共享 Provider
Key。``backend_for_decision(payload, providers, authorization)`` 的第三个参数
是调用方从入站请求头取出的原始值（含 ``Bearer `` 前缀，逐字节转发，不做任何
规范化）；空串表示无凭据，按无凭据请求交给 Provider，由 Provider 按自身规则
响应。

逻辑模型存在性只由内核启用校验（``unknown_model``）负责，内部入口的外围执行
不检查模型目录，这是有意的语义放宽（spec §5.2）。

决策里的 ``reasoning`` 是选中的档位字符串，``Backend.reasoning`` 需要的是
归一化能力 dict，因此从内核决策的 ``reasoning_capability`` 取
（spec §6.4「reasoning 照旧来自内核决策」）。
"""
from __future__ import annotations

import sqlite3
from dataclasses import replace

from router.upstream.catalog import (
    Backend,
    InvalidUpstreamModel,
    is_valid_upstream_model,
    load_backends,
)


class ExecutionCatalogMismatch(RuntimeError):
    """外围执行目录无法执行该内核决策。"""


def sqlite_backend_for_decision(
        payload: dict, conn: sqlite3.Connection, *,
        upstream_path: str = "/chat/completions") -> Backend:
    """Resolve one kernel decision against the peripheral SQLite catalog.

    开源公开入口（``/v1`` chat/image 与固定模型测试对话）的唯一执行解析：
    决策的 ``logical_model`` 在外围 SQLite 目录（models ⋈ providers）里解析，
    provider 名与 ``base_url`` 必须与内核决策逐字一致（不一致是
    ``ExecutionCatalogMismatch``：不调用上游、不拿其它 Provider 凭据顶替）。

    凭据只来自目录行：存储的 ``api_key`` 优先，其次 ``key_env`` 声明的环境
    变量；两者皆空 = 无凭据请求。本函数**不读任何请求头**——内部专用的
    ``X-RoutePilot-Authorization`` 与公开入口的标准 ``Authorization`` 都到
    不了这里（spec §6.3：两条凭据通道绝不互相回退）。

    推理能力与内部入口同源：取内核决策的 ``reasoning_capability``（画布运行
    配置归一化后的结果），两条通道的 reasoning 行为一致；SQLite 模型 profile
    的推理声明只服务没有决策的固定模型直连（``load_backends``）。

    ``upstream_path`` 是服务端描述符：chat 保持默认 ``/chat/completions``，
    图片路由传 ``/images/generations``；只有路径可变，provider 来源仍必须
    与目录逐字一致。

    Raises ``InvalidUpstreamModel`` for a blank/``auto`` upstream before the
    ``Backend`` (and therefore the credential header) is produced.
    """
    template = load_backends(conn).get(payload["logical_model"])
    provider = payload["provider"]
    if template is None or template.provider != provider["name"]:
        raise ExecutionCatalogMismatch("execution_catalog_mismatch")
    expected_base = provider["base_url"].rstrip("/")
    # ``load_backends`` 的模板 URL 固定是 ``<base>/chat/completions``；目录
    # 一致性核对的是 provider 来源（base_url），不是拼好的 chat 路径。
    template_base = template.url[: -len("/chat/completions")]
    if template_base != expected_base:
        raise ExecutionCatalogMismatch("execution_catalog_mismatch")
    upstream_name = payload["model"]
    if not is_valid_upstream_model(upstream_name):
        raise InvalidUpstreamModel("upstream_model_invalid")
    return replace(template, url=expected_base + upstream_path,
                   upstream_name=upstream_name,
                   reasoning=payload.get("reasoning_capability"))


def backend_for_decision(
        payload: dict, providers, authorization: str, *,
        upstream_path: str = "/chat/completions") -> Backend:
    """Resolve one kernel decision against the global JSON catalog (internal).

    可信内部入口（``/internal/v1/...``）专用：``authorization`` 是调用方从
    ``X-RoutePilot-Authorization`` 选出的凭据原值（无凭据时为空串），逐字节
    恢复成上游标准 ``Authorization``，绝不回退渠道自己的 ``Authorization``
    （spec §6.3）。它是本函数产生的**唯一**凭据：``key_env`` 永不解析、不读
    任何环境变量。公开 ``/v1`` 入口不调用本函数——它走
    :func:`sqlite_backend_for_decision`（SQLite Provider 凭据），两个通道
    互不回退。

    ``upstream_path`` is a server-owned endpoint descriptor: chat keeps the
    default ``/chat/completions`` while the image route passes
    ``/images/generations``.  Only the path may vary; the provider origin still
    has to match the catalog entry exactly.

    Raises ``InvalidUpstreamModel`` for a blank/``auto`` upstream before the
    ``Backend`` (and therefore the credential header) is produced.
    """
    provider = payload["provider"]
    base_url = provider["base_url"].rstrip("/")
    row = next(
        (item for item in providers if item["name"] == provider["name"]), None)
    if row is None or row["base_url"].rstrip("/") != base_url:
        raise ExecutionCatalogMismatch("execution_catalog_mismatch")
    upstream_name = payload["model"]
    if not is_valid_upstream_model(upstream_name):
        raise InvalidUpstreamModel("upstream_model_invalid")
    headers = {"Authorization": authorization} if authorization else {}
    return Backend(
        url=base_url + upstream_path,
        headers=headers,
        upstream_name=upstream_name,
        reasoning=payload.get("reasoning_capability"),
        provider=provider["name"],
    )
