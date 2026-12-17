"""画布运行配置装配与 JEV 凭据注入。

运行配置只有一个事实源：已保存画布的四个扁平运行字段（``backends`` / ``jev`` /
``jev_window`` / ``time_periods``）。本模块不包含任何「旧图/无启用图 → 数据库」
的过渡回退，也不打开 SQLite、不读取环境变量里的密钥：装配只使用调用方显式传入
的 ``jev_key_for(service)`` 解析器。

密钥纪律：``JevService`` 只保存非密钥字段；Provider Key 由执行层在调用模型上游时
注入，不进入内核快照。JEV 明文 Key 由 Core 在快照构建时按
``jev.id → jev-services.json → token_id → token-factory`` 解析，只进入内存
``JevSettings``；任何密钥都不进入 JSON、快照或 API 出参。

``key_env`` 是 v7 文档形状的一部分（固定写 ``""``），**不再参与凭据解析**：
本模块既不读 ``os.environ``，也不从它推导「Key 是否可用」。
"""
from __future__ import annotations

from router.reasoning import normalize_reasoning
from router.routing.graph.validate import EnableContext
from router.routing.runtime import GraphRuntime
from router.upstream.catalog import Backend


def enable_context_for_runtime(
        runtime: GraphRuntime, *, jev_key_available: bool | None = None
) -> EnableContext:
    """装配启用校验上下文。

    ``jev_key_available`` 只有**已经解析过凭据的调用方**（运行快照构建）才传：
    ``None`` 表示「尚未/无需解析」，此时不声明 ``jev_service_id``，校验器也就
    不会报告 ``jev_key_unavailable``。普通结构校验、草稿校验与试算都不查询
    token-factory（管理面调用只发生在保存/启用/发布路径）。
    """
    formats = {
        provider["name"]: provider.get("reasoning_format") or "openai"
        for provider in runtime.backends.providers
    }
    service = runtime.jev
    resolved = jev_key_available is not None
    return EnableContext(
        known_models={model["id"] for model in runtime.backends.models},
        model_reasoning={
            model["id"]: normalize_reasoning(
                model.get("profile"), formats.get(model.get("provider"), "openai"))
            for model in runtime.backends.models
        },
        known_periods={period.name for period in runtime.time_periods},
        jev_available=service is not None,
        jev_service_id=service.id if (service is not None and resolved) else "",
        jev_key_available=bool(jev_key_available),
    )


def snapshot_parts(runtime: GraphRuntime, *, jev_key_for=None) -> dict:
    """按画布运行配置装配快照零件；JEV Key 由调用方传入的解析器注入。

    ``jev_key_for(service)`` 是唯一凭据来源；装配本身不读取任何密钥值，也不
    触碰 token-factory。调用方（``build_snapshot_for_tree``）保证每个服务只解析
    一次，再把同一个 Key 交给这里。
    """
    resolve = jev_key_for if callable(jev_key_for) else (lambda service: "")
    providers = {provider["name"]: provider for provider in runtime.backends.providers}
    backends = {}
    capabilities = {}
    for model in runtime.backends.models:
        provider = providers[model["provider"]]
        profile = model.get("profile") or {}
        reasoning = normalize_reasoning(profile, provider["reasoning_format"])
        if reasoning is not None and (
                not reasoning.get("declared") or not reasoning.get("supported")):
            reasoning = None
        backends[model["id"]] = Backend(
            url=f"{provider['base_url']}/chat/completions",
            headers={},
            upstream_name=model["upstream"],
            reasoning=reasoning,
            provider=provider["name"],
        )
        capability = profile.get("capability")
        capabilities[model["id"]] = capability.strip() if isinstance(capability, str) else ""
    service = runtime.jev
    return {
        "backends": backends,
        "capabilities": capabilities,
        "jev": service.settings(api_key=resolve(service)) if service is not None else None,
        "jev_input_tokens": runtime.jev_input_tokens,
        "jev_context_tokens": runtime.jev_context_tokens,
        "time_periods": list(runtime.time_periods),
    }
