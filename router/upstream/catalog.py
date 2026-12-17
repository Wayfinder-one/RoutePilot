"""上游目录：内核快照装配与外围执行共用的非密钥 ``Backend`` 定义。

Provider 凭据只在外围执行时注入（``router.upstream.execution``）：本定义只承载
URL / 上游模型名 / 推理能力 / provider 名等非密钥事实，内核快照与外围执行都
复制它，但任何密钥值都不进入快照。

本模块同时拥有「上游模型名合法性」的唯一判定：空模型会向上游发送空
``model``，``auto`` 会让请求递归回到路由器本身，两者都必须在启用校验、内核
决策与外围执行三处一致地拒绝（design §10.1.1）。
"""
from __future__ import annotations

from dataclasses import dataclass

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
