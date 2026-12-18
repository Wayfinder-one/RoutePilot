"""画布运行快照 vs 目录的只读一致性检查（spec §4.2/§4.3.4/§6.3）。

开源混合事实源（``/admin/try`` 的 ``runtime_mismatch`` hint）：

* **provider / model / 时段** 对比外围 **SQLite 数据库目录**（``providers`` /
  ``models`` / ``time_periods`` 表）；
* **JEV** 对比 **Core 托管**的动态目录（``/internal/v1/jev-services`` 代理的
  ``jev-services.json``）。

比较只遍历画布声明的资源：目录存在但画布未声明的额外 provider / model / 时段 /
JEV 服务不算冲突；提示为 hint，不改变执行配置——试算/执行仍严格用画布快照。
``core.json`` 的可选投影（``app.state.catalog``）不参与这里的比较。

SQLite 访问由 :func:`load_sqlite_catalog` 在 ``/admin/try`` 之前完成，返回一份
轻量只读快照 :class:`SqliteCatalog`；``None`` 表示 SQLite 不可读，只跳过
provider/model/时段提示，JEV 仍尽力比较。本模块不直接打开数据库连接。

JEV 比较字段为 ``base_url/model/timeout_seconds/state_template`` 与窗口；
**不比较** ``key_env``（v7 schema 保留但不再是凭据来源）与目录专有的
``token_id``（它根本不在图里）。

密钥纪律：比较只读取白名单里的非密钥字段（provider 的 ``base_url/key_env/
reasoning_format``、model 的 ``upstream/provider/profile``、时段四字段、JEV
上述字段）；``providers.api_key`` 在装载快照时即被投影掉，永不进入比较。
``params`` 里的值再经过一次递归脱敏（固定密钥字段集合，与
``router.routing.runtime`` 相同）与 JSON 安全归一化（``NaN``/``Infinity`` 等
非 JSON 标量、非 JSON 类型、非字符串对象键都转成可序列化形态），
``api_key`` / ``authorization`` / ``key_present`` / ``key_source`` 永远不会出现在
Issue、params、响应或日志中。脱敏与深度收口共用同一次递归，病态深嵌套不会
在脱敏副本阶段先抛 ``RecursionError``；超深子树退化为固定标记。
"""
from __future__ import annotations

import logging
import math
import sqlite3
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

from router.reasoning import ReasoningError, validate_model_profile
from router.routing.graph.validate import Issue
from router.routing.runtime import GraphRuntime
from router.store.db import connect
from router.store.repositories import ModelRepo, ProviderRepo, TimePeriodRepo
from router.upstream.catalog import parse_profile_text

#: 提示的 resource 取值（控制台按它选择资源类型文案）。
RESOURCE_KINDS = ("provider", "model", "jev", "jev_window", "period")
PROVIDER_FIELDS = ("base_url", "key_env", "reasoning_format")
#: 缺失 model 时逐字段定位；present 时比较 upstream/provider 与 profile 叶子。
MODEL_FIELDS = ("upstream", "provider")
MODEL_PROFILE_FIELD = "profile"
#: JEV 画布/目录比较字段：``key_env`` 不再参与（它不再是凭据来源），``token_id``
#: 只存在于目录、永不进入图，因此两者都不比较。
JEV_FIELDS = ("base_url", "model", "timeout_seconds", "state_template")
JEV_WINDOW_FIELDS = ("input_tokens", "context_tokens")
PERIOD_FIELDS = ("days", "start", "end")

#: 与 ``router.routing.runtime`` 同一份固定密钥字段集合（小写、去掉 ``-``/``_``）。
#: 只拒绝固定集合，不做「包含 key」的模糊匹配。
_SECRET_KEYS = frozenset({"apikey", "authorization", "keypresent", "keysource"})
#: 递归 JSON 安全化的最大深度：超过后退化为固定标记，绝不让只读检查打挂。
_MAX_SAFE_DEPTH = 64
#: profile 叶子遍历的深度上限：与 JSON 安全化一致，防止病态嵌套栈溢出。
_MAX_PROFILE_DEPTH = 64

_ABSENT = object()

logger = logging.getLogger(__name__)

#: 已记录过失败提示的检查分段（每段只告警一次，避免坏行刷日志）。
_warned_sections: set[str] = set()

#: 装载快照时只投影非密钥列：``providers.api_key`` 永不进入 SqliteCatalog。
_PROVIDER_COLUMNS = ("name", "base_url", "key_env", "reasoning_format")
_MODEL_COLUMNS = ("id", "upstream", "provider", "profile")
_PERIOD_COLUMNS = ("name", "days", "start", "end")


@dataclass(frozen=True)
class SqliteCatalog:
    """外围 SQLite 目录的只读快照（行是普通 dict，不含任何密钥值）。"""

    providers: tuple[dict, ...] = ()
    models: tuple[dict, ...] = ()
    time_periods: tuple[dict, ...] = ()


def _project_row(row, columns) -> dict:
    if not isinstance(row, Mapping):
        return {}
    return {column: row.get(column) for column in columns}


def load_sqlite_catalog(db_path: str | Path) -> SqliteCatalog | None:
    """读取外围 SQLite 的 provider/model/时段快照；不可读时返回 ``None``。

    只读：打开连接（``connect()``）后分别用 ``ProviderRepo.list()`` /
    ``ModelRepo.list()`` / ``TimePeriodRepo.load()`` 取行，再关闭连接。缺文件、
    缺表、损坏的 ``time_periods.days`` JSON 等读取失败都降级为 ``None`` 并记一条
    warning——``/admin/try`` 只跳过 provider/model/时段提示，JEV 仍继续比较。

    provider 行在这里就投影成非密钥列：``api_key`` 连内存快照都不会进入。
    """
    try:
        path = str(db_path)
    except Exception:  # noqa: BLE001 - unreadable path is just "no SQLite catalog"
        return None
    if path != ":memory:" and not Path(path).is_file():
        return None
    conn: sqlite3.Connection | None = None
    try:
        conn = connect(path)
        return SqliteCatalog(
            providers=tuple(
                _project_row(row, _PROVIDER_COLUMNS)
                for row in ProviderRepo(conn).list()),
            models=tuple(
                _project_row(row, _MODEL_COLUMNS)
                for row in ModelRepo(conn).list()),
            time_periods=tuple(
                _project_row(row, _PERIOD_COLUMNS)
                for row in TimePeriodRepo(conn).load()),
        )
    except Exception:  # noqa: BLE001 - any read failure only skips SQLite hints
        logger.warning(
            "peripheral SQLite catalog unreadable at %s; skipping database "
            "drift hints and keeping the Core JEV comparison",
            path, exc_info=True)
        return None
    finally:
        if conn is not None:
            conn.close()


# --------------------------------------------------------------------------- #
# Hint construction: whitelist + secret redaction + JSON-safe normalization
# --------------------------------------------------------------------------- #
def _is_secret_name(name: str) -> bool:
    return name.casefold().replace("-", "").replace("_", "") in _SECRET_KEYS


def _secret_path(path: str) -> bool:
    return any(_is_secret_name(part) for part in path.split("."))


def _allowed_field(resource_kind: str, field: str) -> bool:
    """白名单：只有这些字段/路径允许进入 params（绝不接受密钥字段）。"""
    if field and _secret_path(field):
        return False
    if resource_kind == "provider":
        return field in PROVIDER_FIELDS
    if resource_kind == "model":
        return field in MODEL_FIELDS or field == MODEL_PROFILE_FIELD \
            or field.startswith(MODEL_PROFILE_FIELD + ".")
    if resource_kind == "jev":
        # ``id`` 只用于缺失服务的定位提示；存在时只比较 JEV_FIELDS。
        return field == "id" or field in JEV_FIELDS
    if resource_kind == "jev_window":
        return field in JEV_WINDOW_FIELDS
    if resource_kind == "period":
        # ``name`` 只用于缺失时段的定位提示；存在时只比较 PERIOD_FIELDS。
        return field == "name" or field in PERIOD_FIELDS
    return False


def _safe_value(value, depth: int = 0):
    """递归脱敏 + JSON 安全化副本：密钥键被剔除，其余值可安全进响应。

    脱敏与深度收口在**同一次**递归里完成：超过 ``_MAX_SAFE_DEPTH`` 的子树直接
    退化为固定标记（不用 ``repr``：敌意深嵌套下 repr 也可能递归爆栈）。
    """
    if depth > _MAX_SAFE_DEPTH:
        return "<nested too deep>"
    if value is None or isinstance(value, (str, bool, int)):
        return value
    if isinstance(value, float):
        if math.isfinite(value):
            return value
        if math.isnan(value):
            return "NaN"
        return "Infinity" if value > 0 else "-Infinity"
    if isinstance(value, Mapping):
        return {
            key if isinstance(key, str) else str(key): _safe_value(item, depth + 1)
            for key, item in value.items()
            if not (isinstance(key, str) and _is_secret_name(key))
        }
    if isinstance(value, (list, tuple)):
        return [_safe_value(item, depth + 1) for item in value]
    return str(value)


def _hint(resource: str, rid: str, field: str, canvas, catalog) -> Issue:
    """构造一条 ``runtime_mismatch`` hint；只接受白名单字段。

    唯一允许把画布/目录值放进 Issue 的入口：字段不在白名单（或路径里出现密钥
    键名）直接抛 ``ValueError``；值再过一次递归脱敏 + JSON 安全归一化，保证真实
    密钥与旧库里的非 JSON 标量（``NaN``/``Infinity``）都不会进入 params/响应/日志。
    """
    if resource not in RESOURCE_KINDS:
        raise ValueError(f"unknown runtime_mismatch resource kind: {resource!r}")
    if not _allowed_field(resource, field):
        raise ValueError(f"runtime_mismatch field is not allowed: {field!r}")
    return Issue(
        code="runtime_mismatch",
        level="hint",
        params={
            "resource": resource,
            "id": _safe_value(rid),
            "field": field,
            "canvas": _safe_value(canvas),
            "catalog": _safe_value(catalog),
        },
    )


# --------------------------------------------------------------------------- #
# Profile projection: the same normalize/validate rules as the canvas runtime
# --------------------------------------------------------------------------- #
def _project_profile(profile, provider_format: str) -> dict:
    """与画布 ``runtime._models`` 相同的 profile 投影（校验 + capability 规整）。

    数据库行可能是更新前写入的非法声明：校验失败时退化为原始 dict，让叶子比较
    给出真实差异，而不是让只读检查在 ``/admin/try`` 上抛错。
    """
    raw = dict(profile) if isinstance(profile, Mapping) else {}
    try:
        validated = validate_model_profile(raw, provider_format)
    except (ReasoningError, ValueError, TypeError):
        validated = raw
    capability = validated.get("capability")
    if isinstance(capability, str):
        capability = capability.strip()
        if capability:
            validated["capability"] = capability
        else:
            validated.pop("capability", None)
    elif capability is None:
        validated.pop("capability", None)
    return validated


def _walk_profile_leaves(canvas, database, path: str, out: list,
                         depth: int = 0) -> None:
    """把两个 profile 投影按叶子字段比较，差异追加到 ``out``（``(path, c, d)``）。"""
    if _secret_path(path):
        return
    if depth > _MAX_PROFILE_DEPTH:
        canvas_value = None if canvas is _ABSENT else _safe_value(canvas)
        database_value = None if database is _ABSENT else _safe_value(database)
        if (canvas is _ABSENT) != (database is _ABSENT) \
                or canvas_value != database_value:
            out.append((path, canvas_value, database_value))
        return
    if isinstance(canvas, Mapping) and isinstance(database, Mapping):
        keys = set(canvas) | set(database)
        for key in sorted(keys, key=str):
            key_text = key if isinstance(key, str) else str(key)
            if _is_secret_name(key_text):
                continue
            child = f"{path}.{key_text}" if path else key_text
            if _secret_path(child):
                continue
            _walk_profile_leaves(
                canvas.get(key, _ABSENT), database.get(key, _ABSENT),
                child, out, depth + 1)
        return
    if canvas is _ABSENT and isinstance(database, Mapping):
        for key in sorted(database, key=str):
            key_text = key if isinstance(key, str) else str(key)
            if _is_secret_name(key_text):
                continue
            child = f"{path}.{key_text}" if path else key_text
            if _secret_path(child):
                continue
            _walk_profile_leaves(
                _ABSENT, database[key], child, out, depth + 1)
        return
    if database is _ABSENT and isinstance(canvas, Mapping):
        for key in sorted(canvas, key=str):
            key_text = key if isinstance(key, str) else str(key)
            if _is_secret_name(key_text):
                continue
            child = f"{path}.{key_text}" if path else key_text
            if _secret_path(child):
                continue
            _walk_profile_leaves(
                canvas[key], _ABSENT, child, out, depth + 1)
        return
    canvas_value = None if canvas is _ABSENT else canvas
    database_value = None if database is _ABSENT else database
    if (canvas is _ABSENT) != (database is _ABSENT) \
            or canvas_value != database_value:
        out.append((path, canvas_value, database_value))


def _model_profile_issues(model: Mapping, current: Mapping,
                          provider_format: str) -> list[Issue]:
    """profile 逐叶子比较：画布投影 vs SQLite 投影（同一 normalize/validate 规则）。

    两侧都用画布该模型 provider 的 ``reasoning_format``：这正是画布解析 profile 时
    使用的投影。provider 的 format 本身若不同，已由 provider 的逐字段提示单独报告。
    损坏/非 JSON 的 SQLite profile 由 ``parse_profile_text`` 降级为空对象，不会抛错。
    """
    raw_profile = current.get("profile")
    if isinstance(raw_profile, Mapping):
        # 装载器给的是 SQLite 的 JSON 文本；手工构造的快照也接受已解析的 dict。
        database_raw = dict(raw_profile)
    else:
        try:
            database_raw = parse_profile_text(raw_profile)
        except RecursionError:
            # 极端损坏的 JSON 嵌套：按空对象处理，绝不让只读检查把 /admin/try 打挂。
            database_raw = {}
    try:
        canvas_profile = _project_profile(model.get("profile"), provider_format)
        database_profile = _project_profile(database_raw, provider_format)
        diffs: list[tuple[str, object, object]] = []
        _walk_profile_leaves(canvas_profile, database_profile, "", diffs)
    except RecursionError:
        canvas_safe = _safe_value(model.get("profile"))
        database_safe = _safe_value(database_raw)
        diffs = [("", canvas_safe, database_safe)] \
            if canvas_safe != database_safe else []
    return [
        _hint("model", model["id"],
              f"{MODEL_PROFILE_FIELD}.{path}" if path else MODEL_PROFILE_FIELD,
              canvas_value, database_value)
        for path, canvas_value, database_value in diffs
    ]


# --------------------------------------------------------------------------- #
# Per-section comparisons (each runs inside _guarded_section)
# --------------------------------------------------------------------------- #
def _provider_issues(catalog: SqliteCatalog, runtime: GraphRuntime) -> list[Issue]:
    rows = {row.get("name"): row for row in catalog.providers
            if isinstance(row, Mapping)}
    issues: list[Issue] = []
    for provider in runtime.backends.providers:
        row = rows.get(provider["name"])
        if row is None:
            # 缺失的 provider 只报一条定位 hint（与时段/服务的紧凑风格一致）。
            issues.append(_hint("provider", provider["name"], "base_url",
                                provider.get("base_url"), None))
            continue
        for field in PROVIDER_FIELDS:
            canvas_value = provider.get(field)
            database_value = row.get(field)
            if field == "base_url":
                # 当前行为：仅目录侧去掉末尾斜杠（画布 runtime 解析时已 strip）。
                database_value = (database_value or "").rstrip("/")
            if canvas_value != database_value:
                issues.append(_hint("provider", provider["name"], field,
                                    canvas_value, database_value))
    return issues


def _model_issues(catalog: SqliteCatalog, runtime: GraphRuntime) -> list[Issue]:
    rows = {row.get("id"): row for row in catalog.models
            if isinstance(row, Mapping)}
    canvas_formats = {
        provider["name"]: provider.get("reasoning_format") or "openai"
        for provider in runtime.backends.providers
    }
    issues: list[Issue] = []
    for model in runtime.backends.models:
        row = rows.get(model["id"])
        if row is None:
            for field in (*MODEL_FIELDS, MODEL_PROFILE_FIELD):
                issues.append(_hint("model", model["id"], field,
                                    model.get(field), None))
            continue
        for field in MODEL_FIELDS:
            canvas_value = model.get(field)
            database_value = row.get(field)
            if canvas_value != database_value:
                issues.append(_hint("model", model["id"], field,
                                    canvas_value, database_value))
        # 画布 provider 一定存在（runtime 解析已校验引用），所以这里一定有格式。
        provider_format = canvas_formats.get(model.get("provider")) or "openai"
        issues.extend(_model_profile_issues(model, row, provider_format))
    return issues


def _period_issues(catalog: SqliteCatalog, runtime: GraphRuntime) -> list[Issue]:
    rows = {row.get("name"): row for row in catalog.time_periods
            if isinstance(row, Mapping)}
    issues: list[Issue] = []
    for period in runtime.time_periods:
        row = rows.get(period.name)
        if row is None:
            issues.append(_hint("period", period.name, "name",
                                period.name, None))
            continue
        canvas = period.to_dict()
        for field in PERIOD_FIELDS:
            canvas_value = canvas[field]
            database_value = row.get(field)
            if canvas_value != database_value:
                issues.append(_hint("period", period.name, field,
                                    canvas_value, database_value))
    return issues


def _jev_issues(jev_services, runtime: GraphRuntime) -> list[Issue]:
    """JEV：画布快照 vs Core 托管目录行（含窗口）。"""
    declared = runtime.jev
    if declared is None:
        return []
    services = {item.get("id"): item for item in jev_services
                if isinstance(item, Mapping)}
    issues: list[Issue] = []
    row = services.get(declared.id)
    if row is None:
        issues.append(_hint("jev", declared.id, "id", declared.id, None))
        return issues
    for field in JEV_FIELDS:
        canvas_value = getattr(declared, field)
        database_value = row.get(field)
        if field == "base_url":
            database_value = (database_value or "").rstrip("/")
        if canvas_value != database_value:
            issues.append(_hint("jev", declared.id, field,
                                canvas_value, database_value))
    canvas_window = {"input_tokens": runtime.jev_input_tokens,
                     "context_tokens": runtime.jev_context_tokens}
    for field, value in canvas_window.items():
        database_value = row.get(field)
        if value != database_value:
            issues.append(_hint("jev_window", declared.id, field,
                                value, database_value))
    return issues


def _guarded_section(name: str, check) -> list[Issue]:
    """执行一段只读比较；意外异常只跳过该段 hint，绝不把 /admin/try 打挂。

    坏行/非 JSON 值应在 ``parse_profile_text`` / ``_safe_value`` 里被处理；这里是
    最后一道防线：任何未预期错误记录一次 warning（每段仅一次）后返回空列表，
    执行配置仍来自画布。
    """
    try:
        return check()
    except Exception:  # noqa: BLE001 - 只读提示的失败绝不能升级为接口错误
        if name not in _warned_sections:
            _warned_sections.add(name)
            logger.warning(
                "runtime catalog drift check %r failed; skipping its hints",
                name, exc_info=True)
        return []


def runtime_mismatch_issues(catalog: SqliteCatalog | None,
                            runtime: GraphRuntime,
                            jev_services=()) -> list[Issue]:
    """比较画布与目录，返回 hint 级 Issue 列表。

    ``catalog`` 是 :func:`load_sqlite_catalog` 返回的 SQLite 快照；``None`` 表示
    这次没读到 SQLite 目录，跳过 provider/model/时段比较（JEV 仍继续）。

    ``jev_services`` 是 Core 返回的托管服务行：``None`` 表示这次没读到目录，
    整段 JEV 比较跳过（读不到 ≠ 目录为空）；空列表才表示目录确实为空。
    ``None`` 或 ``[]`` 都只影响 JEV，不跳过 SQLite 三段。

    遍历顺序固定：provider → model → period → jev（各自按画布声明顺序）；同一
    画布/目录得到相同输出。比较层面的任何意外异常都降级为「跳过该段提示」
    （见 ``_guarded_section``），因为本函数只做只读提示，绝不阻断 ``/admin/try``。
    """
    issues: list[Issue] = []
    if catalog is not None:
        for name, check in (
            ("provider", lambda: _provider_issues(catalog, runtime)),
            ("model", lambda: _model_issues(catalog, runtime)),
            ("period", lambda: _period_issues(catalog, runtime)),
        ):
            issues.extend(_guarded_section(name, check))
    if jev_services is not None:
        issues.extend(_guarded_section(
            "jev", lambda: _jev_issues(jev_services, runtime)))
    return issues
