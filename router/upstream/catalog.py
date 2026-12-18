"""上游目录：内核快照装配与外围执行共用的非密钥 ``Backend`` 定义。

Provider 凭据只在外围执行时注入（``router.upstream.execution``）：本定义只承载
URL / 上游模型名 / 推理能力 / provider 名等非密钥事实，内核快照与外围执行都
复制它，但任何密钥值都不进入快照。

本模块同时拥有「上游模型名合法性」的唯一判定：空模型会向上游发送空
``model``，``auto`` 会让请求递归回到路由器本身，两者都必须在启用校验、内核
决策与外围执行三处一致地拒绝（design §10.1.1）。

开源保留（spec §4.3.2）：外围 SQLite 目录（models ⋈ providers）仍是公开
``/v1`` 与固定模型测试对话的执行目录，:func:`load_backends` 是它的唯一装配
入口；内核决策本身不读 SQLite。:func:`sqlite_backend_for_decision`
（``router.upstream.execution``）在公开入口把一次内核决策解析成这里的
``Backend``；内部可信入口则走全局 JSON 目录（``backend_for_decision``）。
两个凭据通道互不回退。

``Backend`` 是 frozen dataclass：快照构造时复制 ``headers``/``reasoning``，
发布后的 MappingProxy 里不再包着可被写者顺手改掉的可变对象。
"""
from __future__ import annotations

import json
import os
import sqlite3
from dataclasses import dataclass

from router.reasoning import normalize_reasoning

#: 逻辑模型选路用的哨兵值；真实上游模型绝不能等于它（大小写不敏感）。
AUTO_MODEL = "auto"


class InvalidUpstreamModel(RuntimeError):
    """The decision/backend names a blank or ``auto`` upstream model.

    Such a request must never reach a provider: an empty ``model`` is a
    protocol error and ``auto`` would recurse into the router.  The enable gate
    rejects these documents; this is the runtime-side defense (design §10.1.1).
    """


def is_valid_upstream_model(name) -> bool:
    """Whether ``name`` is a concrete upstream model id.

    Invalid means: not a string, blank after ``strip()``, or the ``auto``
    sentinel in any case/whitespace spelling.  Callers reject rather than
    rewrite so an abnormal decision can never reach a provider.
    """
    if not isinstance(name, str):
        return False
    stripped = name.strip()
    return bool(stripped) and stripped.casefold() != AUTO_MODEL


@dataclass(frozen=True)
class Backend:
    url: str
    headers: dict
    upstream_name: str
    #: 归一化后的推理能力（§3.2）；None = 未声明/明确不支持 → 热路径透传。
    reasoning: dict | None = None
    provider: str = ""


def _headers_for(key_env: str, api_key: str = "") -> dict:
    # Stored key wins over the environment (contract §5.3); empty both = no auth.
    key = api_key or (os.environ.get(key_env, "") if key_env else "")
    return {"Authorization": f"Bearer {key}"} if key else {}


def _reasoning_capability(profile_text: str | None,
                          provider_format: str) -> dict | None:
    """Parse profile JSON + normalize; unusable/illegal declarations -> None.

    仅由 :func:`load_backends` / :func:`sqlite_backend_for_decision` 在装配外围
    SQLite 目录时调用：固定模型直连需要完整的 Backend（含 ``reasoning``）；
    公开 Auto 路径同样经该目录取 Provider 与推理能力，不在决策热路径上重复
    解析。损坏/非法的旧声明绝不能阻止服务启动，因此回退为「未声明」。
    """
    if not profile_text:
        return None
    try:
        profile = json.loads(profile_text)
    except (TypeError, ValueError):
        return None
    normalized = normalize_reasoning(profile, provider_format)
    if not normalized or not normalized.get("declared") \
            or not normalized.get("supported"):
        return None
    return normalized


def load_backends(conn: sqlite3.Connection) -> dict[str, Backend]:
    """Build the model_id -> Backend catalog for the peripheral execution paths.

    The peripheral uses it for fixed-model direct requests (a missing model or
    provider row simply makes the key absent, and the direct handler answers 404
    ``unknown_model``); the public Auto execution path resolves the decision's
    logical model through :func:`router.upstream.execution.sqlite_backend_for_decision`,
    which applies the same models ⋈ providers join.  The kernel never calls
    this; decisions read the published canvas snapshot only.
    """
    rows = conn.execute(
        "SELECT m.id AS id, m.upstream AS upstream, m.provider AS provider, "
        "       m.profile AS profile, p.base_url AS base_url, "
        "       p.key_env AS key_env, p.api_key AS api_key, "
        "       p.reasoning_format AS reasoning_format "
        "FROM models m JOIN providers p ON m.provider = p.name")
    return {r["id"]: Backend(
        url=f"{r['base_url']}/chat/completions",
        headers=_headers_for(r["key_env"], r["api_key"] or ""),
        upstream_name=r["upstream"],
        reasoning=_reasoning_capability(r["profile"], r["reasoning_format"]),
        provider=r["provider"])
        for r in rows}


def parse_profile_text(text: str | None) -> dict:
    """models.profile JSON text -> dict; empty/broken JSON behaves as undeclared."""
    if not text:
        return {}
    try:
        parsed = json.loads(text)
    except (TypeError, ValueError):
        return {}
    return parsed if isinstance(parsed, dict) else {}
