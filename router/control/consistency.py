"""画布运行快照 vs 运行时目录的只读一致性检查（spec §4.2/§6.3）。

无数据库：比较只遍历画布声明的资源与两份目录——provider/时段来自外围的
``core.json`` 投影，JEV 来自 **Core 托管的动态目录**（``/admin/jev`` 代理的
``jev-services.json``）；**模型不比较**（模型由 token-factory 与画布内嵌负责）。
目录存在但画布未声明的项不算冲突；提示为 hint，不改变执行配置——试算/执行仍
严格用画布快照。

JEV 比较字段为 ``base_url/model/timeout_seconds/state_template`` 与窗口；**不比较** ``key_env``（v7 schema 保留但不再是凭据来源）与目录专有的
``token_id``（它根本不在图里）。
"""
from __future__ import annotations

from router.routing.graph.validate import Issue
from router.routing.runtime import GraphRuntime

PROVIDER_FIELDS = ("base_url", "key_env", "reasoning_format")
#: JEV 画布/目录比较字段：``key_env`` 不再参与（它不再是凭据来源），``token_id``
#: 只存在于目录、永不进入图，因此两者都不比较。
JEV_FIELDS = ("base_url", "model", "timeout_seconds", "state_template")
PERIOD_FIELDS = ("days", "start", "end")


def _hint(resource: str, rid: str, field: str, canvas, catalog) -> Issue:
    return Issue(
        "runtime_mismatch", level="hint",
        params={"resource": resource, "id": rid, "field": field,
                "canvas": canvas, "catalog": catalog},
    )


def runtime_mismatch_issues(catalog, runtime: GraphRuntime,
                            jev_services=()) -> list[Issue]:
    """比较画布与目录。

    ``jev_services`` 是 Core 返回的托管服务行：``None`` 表示这次没读到目录，
    整段 JEV 比较跳过（读不到 ≠ 目录为空）；空列表才表示目录确实为空。
    """
    issues: list[Issue] = []
    catalog_providers = {item["name"]: item for item in catalog.providers}
    for provider in runtime.backends.providers:
        row = catalog_providers.get(provider["name"])
        if row is None:
            issues.append(_hint("provider", provider["name"], "base_url",
                                provider.get("base_url"), None))
        else:
            for field in PROVIDER_FIELDS:
                canvas = provider.get(field)
                value = row.get(field)
                if field == "base_url":
                    value = (value or "").rstrip("/")
                if canvas != value:
                    issues.append(_hint("provider", provider["name"], field,
                                        canvas, value))
    if jev_services is None:
        return issues
    declared = runtime.jev
    services = {item.get("id"): item for item in jev_services
                if isinstance(item, dict)}
    if declared is not None:
        row = services.get(declared.id)
        if row is None:
            issues.append(_hint("jev", declared.id, "id", declared.id, None))
        else:
            for field in JEV_FIELDS:
                canvas = getattr(declared, field)
                value = row.get(field)
                if field == "base_url":
                    value = (value or "").rstrip("/")
                if canvas != value:
                    issues.append(_hint("jev", declared.id, field, canvas, value))
            canvas_window = {"input_tokens": runtime.jev_input_tokens,
                             "context_tokens": runtime.jev_context_tokens}
            for field, value in canvas_window.items():
                if value != row.get(field):
                    issues.append(_hint("jev_window", declared.id, field,
                                        value, row.get(field)))
    catalog_periods = {period.name: period for period in catalog.time_periods}
    for period in runtime.time_periods:
        row = catalog_periods.get(period.name)
        if row is None:
            issues.append(_hint("period", period.name, "name", period.name, None))
            continue
        canvas = period.to_dict()
        value = row.to_dict()
        for field in PERIOD_FIELDS:
            if canvas[field] != value[field]:
                issues.append(_hint("period", period.name, field,
                                    canvas[field], value[field]))
    return issues
