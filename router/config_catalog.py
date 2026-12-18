"""core.json 全局目录的共享解析（spec §3）：provider + 时段 + 日志后端。

JEV 服务目录已整体迁出（spec §2.1）：服务项、窗口与令牌选择都在 Core PVC 的
``jev-services.json``，由控制台管理。``core.json`` 里残留 ``jev`` 段会让外围
启动失败，避免运维误以为它仍然生效。文件永不携带密钥值——只有环境变量名——
因此可以进 Git 与 ConfigMap。校验规则与 ``router/routing/runtime.py`` 的图内
规则同构：provider 文本字段经同一套 strip/长度/控制字符规则，时段经
``TimePeriod`` 复用图内校验；错误消息措辞独立。未知字段一律拒绝。
"""
from __future__ import annotations

import json
import logging
import math
import re
from dataclasses import dataclass
from urllib.parse import urlsplit

from router.decision_log_limits import (
    DEFAULT_CACHE_BYTES_LIMIT,
    DEFAULT_CACHE_LIMIT,
    VICTORIA_LINE_LIMIT,
    validate_cache_bytes_limit,
    validate_cache_limit,
    validate_victoria_line_limit,
)
from router.reasoning import FORMAT_IDS
from router.routing.conditions import TimePeriod

logger = logging.getLogger(__name__)

_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
_ENV_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")

PROVIDER_FIELDS = frozenset({"name", "base_url", "key_env", "reasoning_format"})
#: 已迁出的段：出现即启动失败（不是忽略），运维必须删掉它。
REMOVED_SECTIONS = ("jev",)
MOVED_MESSAGE = "core.json jev configuration has moved to jev-services.json"
PERIOD_FIELDS = frozenset({"name", "days", "start", "end"})
#: Console 侧决策日志后端：``logging.store`` 的合法值。
LOG_STORE_VALUES = frozenset({"memory", "victorialogs"})
#: ``logging.victorialogs`` 段是 Console 独占字段，未知键 fail-fast。
VICTORIALOGS_FIELDS = frozenset({"url", "timeout_ms", "level", "max_line_size_bytes"})
#: ``logging.victorialogs.timeout_ms`` 缺省值（spec §6 示例）。
VICTORIALOGS_DEFAULT_TIMEOUT_MS = 3000
#: 远端写入级别：``full`` 保留完整事件，``little`` 只写精简投影。
VICTORIALOGS_LEVEL_VALUES = frozenset({"full", "little"})
#: 未配置级别的既有部署必须继续逐字节写完整事件。
VICTORIALOGS_DEFAULT_LEVEL = "full"


def _reject_unknown(where: str, raw: dict, allowed: frozenset[str]) -> None:
    unknown = sorted(set(raw) - allowed)
    if unknown:
        raise ValueError(f"unknown {where} field(s): {', '.join(unknown)}")


def _id(value, field: str) -> str:
    if not isinstance(value, str) or not _ID_RE.fullmatch(value):
        raise ValueError(f"invalid {field}")
    return value


def _text(value, field: str, *, max_len: int) -> str:
    # 与 router/routing/runtime.py::_text 同一套语义：先 strip，再拒绝空串、
    # 超长与控制字符。provider 字典没有下游校验层，必须在入口 fail-fast。
    if not isinstance(value, str):
        raise ValueError(f"{field} must be a string")
    value = value.strip()
    if not value or len(value) > max_len or any(
            ord(char) < 0x20 or ord(char) == 0x7F for char in value):
        raise ValueError(f"{field} is empty, too long, or contains control characters")
    return value


def _number(value, field: str) -> float:
    """接受 int/float（拒绝 bool），返回有限 float；不让 ``"30"`` 之类静默 coerce。"""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"invalid {field}")
    try:
        number = float(value)
    except OverflowError as exc:
        # 超出 float 范围的 int 不能让 OverflowError 逃出 RuntimeError 契约。
        raise ValueError(f"invalid {field}") from exc
    if not math.isfinite(number):
        raise ValueError(f"invalid {field}")
    return number


def _integer(value, field: str) -> int:
    """接受 int（拒绝 bool），返回原值；与 ``JevWindow`` 的图内类型检查一致。"""
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"invalid {field}")
    return value


def parse_providers(raw) -> tuple[dict, ...]:
    """``providers`` 段 → 非密钥 provider 目录（图内规则同构）。"""
    if raw is None:
        return ()
    if not isinstance(raw, list):
        raise ValueError("providers must be a list")
    providers: list[dict] = []
    seen: set[str] = set()
    for item in raw:
        if not isinstance(item, dict):
            raise ValueError("provider must be an object")
        _reject_unknown("provider", item, PROVIDER_FIELDS)
        name = _id(item.get("name"), "provider name")
        if name in seen:
            raise ValueError(f"duplicate provider: {name}")
        seen.add(name)
        key_env = item.get("key_env", "")
        if not isinstance(key_env, str) or (key_env and not _ENV_RE.fullmatch(key_env)):
            raise ValueError("invalid key_env")
        reasoning_format = item.get("reasoning_format", "openai")
        if reasoning_format not in FORMAT_IDS:
            raise ValueError("invalid reasoning_format")
        providers.append({
            "name": name,
            "base_url": _text(item.get("base_url"), "base_url", max_len=500).rstrip("/"),
            "key_env": key_env,
            "reasoning_format": reasoning_format,
        })
    return tuple(providers)


def parse_time_periods(raw) -> tuple[TimePeriod, ...]:
    """``time_periods`` 段 → 时段目录（复用图内 TimePeriod 校验）。"""
    if raw is None:
        return ()
    if not isinstance(raw, list):
        raise ValueError("time_periods must be a list")
    periods: list[TimePeriod] = []
    seen: set[str] = set()
    for item in raw:
        if not isinstance(item, dict):
            raise ValueError("time period must be an object")
        _reject_unknown("time period", item, PERIOD_FIELDS)
        period = TimePeriod.from_dict(item)
        if period.name in seen:
            raise ValueError(f"duplicate period: {period.name}")
        seen.add(period.name)
        periods.append(period)
    return tuple(periods)


@dataclass(frozen=True)
class LogStoreSettings:
    """Console 缓存与可选后台投递（logging.store 不再选择页面数据源）。

    ``logging.type``/``url``/``timeout_ms`` 属于内核 → Console 的传输，由
    ``CoreSettings`` 解析；这里只读 Console 自己的后端字段，缺省 Memory 保持
    既有部署兼容。``cache_limit`` 与 ``cache_bytes_limit`` 是内存缓存的双预算
    （设计 §7.1）：任一超限都淘汰最旧事件。``victorialogs_level`` 只控制
    Console 的远端写入形态，不改变 Core 传输，也不改变缓存里的完整事件。
    ``victorialogs_max_line_size_bytes`` 单独限制最终传输行，超限只丢远端任务。
    """

    store: str = "memory"
    cache_limit: int = DEFAULT_CACHE_LIMIT
    cache_bytes_limit: int = DEFAULT_CACHE_BYTES_LIMIT
    victorialogs_url: str = ""
    victorialogs_timeout_ms: int = VICTORIALOGS_DEFAULT_TIMEOUT_MS
    victorialogs_level: str = VICTORIALOGS_DEFAULT_LEVEL
    victorialogs_max_line_size_bytes: int = VICTORIA_LINE_LIMIT


def parse_log_store(raw) -> LogStoreSettings:
    """``logging`` 段 → Console 日志后端配置；非法值抛 ``ValueError``。

    缺省 memory 只缓存，victorialogs 在缓存之外异步投递，不用于页面读取。
    victorialogs 要求合法 http/https URL，超时为1–10000ms，级别为 ``full`` 或
    ``little``（缺省 ``full``；只控制 Console 远端写入，不改变 Core 传输）。
    logging 顶层的 ``type``/``url``/``timeout_ms`` 是内核字段，这里不校验也不
    消费（Core 同样忽略新增的 ``store``/``victorialogs``）；未知的
    ``victorialogs`` 键必须拒绝，因为该段由 Console 独占。
    """
    if raw is None:
        return LogStoreSettings()
    if not isinstance(raw, dict):
        raise ValueError("logging must be an object")
    cache_limit = validate_cache_limit(raw.get("cache_limit", DEFAULT_CACHE_LIMIT))
    cache_bytes_limit = validate_cache_bytes_limit(
        raw.get("cache_bytes_limit", DEFAULT_CACHE_BYTES_LIMIT))
    store = raw.get("store", "memory")
    if not isinstance(store, str) or store not in LOG_STORE_VALUES:
        raise ValueError("logging.store must be memory or victorialogs")
    raw_victoria = raw.get("victorialogs")
    if raw_victoria is None:
        raw_victoria = {}
    if not isinstance(raw_victoria, dict):
        raise ValueError("logging.victorialogs must be an object")
    _reject_unknown("logging.victorialogs", raw_victoria, VICTORIALOGS_FIELDS)
    max_line_size_bytes = validate_victoria_line_limit(
        raw_victoria.get("max_line_size_bytes", VICTORIA_LINE_LIMIT))
    level = raw_victoria.get("level", VICTORIALOGS_DEFAULT_LEVEL)
    if not isinstance(level, str) or level not in VICTORIALOGS_LEVEL_VALUES:
        raise ValueError("logging.victorialogs.level must be full or little")
    url = raw_victoria.get("url", "")
    if not isinstance(url, str):
        raise ValueError("logging.victorialogs.url must be an http/https URL")
    url = url.strip()
    if url:
        parsed = urlsplit(url)
        if parsed.scheme not in {"http", "https"} or not parsed.netloc:
            raise ValueError("logging.victorialogs.url must be an http/https URL")
        if parsed.username or parsed.password:
            # 设计 §6：VictoriaLogs 凭据只能经 Console Secret 注入
            # （ROUTER_VICTORIALOGS_USERNAME/PASSWORD），绝不写进 core.json。
            raise ValueError(
                "logging.victorialogs.url must not embed credentials; "
                "use ROUTER_VICTORIALOGS_USERNAME/PASSWORD")
    elif store == "victorialogs":
        raise ValueError("logging.victorialogs.url must be an http/https URL")
    timeout_ms = raw_victoria.get("timeout_ms", VICTORIALOGS_DEFAULT_TIMEOUT_MS)
    if (isinstance(timeout_ms, bool) or not isinstance(timeout_ms, int)
            or not 1 <= timeout_ms <= 10_000):
        raise ValueError("logging.victorialogs.timeout_ms must be an integer in [1,10000]")
    return LogStoreSettings(
        store=store,
        cache_limit=cache_limit,
        cache_bytes_limit=cache_bytes_limit,
        victorialogs_url=url,
        victorialogs_timeout_ms=timeout_ms,
        victorialogs_level=level,
        victorialogs_max_line_size_bytes=max_line_size_bytes,
    )


@dataclass(frozen=True)
class PeripheralCatalog:
    """外围启动时加载的完整目录（无数据库，spec §4）。

    JEV 服务不在其中：它是 Core PVC 的托管目录，外围只经 ``/admin/jev*``
    显式代理访问（spec §4.2）。
    """

    providers: tuple[dict, ...] = ()
    time_periods: tuple[TimePeriod, ...] = ()
    logging: LogStoreSettings = LogStoreSettings()

    def period_dicts(self) -> list[dict]:
        return [period.to_dict() for period in self.time_periods]

    def provider(self, name: str) -> dict | None:
        # 返回副本：目录是不可变的启动态数据，调用方不得就地改动。
        return next(
            (dict(item) for item in self.providers if item["name"] == name), None)


def load_peripheral_catalog(path: str) -> PeripheralCatalog:
    """读 provider/时段/日志后端三段：文件缺失 → 空目录 + warning；非法 → RuntimeError。

    外围 ``create_app`` 直接传播 RuntimeError（fail-fast，spec §3.3）；残留的
    ``jev`` 段同样在这里失败（目录已迁到 Core 的 ``jev-services.json``）。
    内核不使用本函数（它只读同一份文件的 server/graphs/logging）。
    """
    try:
        with open(path, encoding="utf-8") as handle:
            raw = json.load(handle)
    except FileNotFoundError:
        logger.warning("catalog config %s not found: starting with an empty catalog", path)
        return PeripheralCatalog()
    except json.JSONDecodeError as exc:
        raise RuntimeError(f"catalog config {path} is not valid JSON: {exc}") from exc
    if not isinstance(raw, dict):
        raise RuntimeError(f"catalog config {path} must be a JSON object")
    for section in REMOVED_SECTIONS:
        if section in raw:
            # 静默忽略会让运维以为旧目录仍然生效：必须启动失败并说明迁移去向。
            raise RuntimeError(f"catalog config {path} is invalid: {MOVED_MESSAGE}")
    try:
        return PeripheralCatalog(
            providers=parse_providers(raw.get("providers")),
            time_periods=parse_time_periods(raw.get("time_periods")),
            logging=parse_log_store(raw.get("logging")),
        )
    except (ValueError, TypeError) as exc:
        # TypeError 兜底：未预见到的类型错误也必须落在 fail-fast 的
        # RuntimeError 契约内，不能冒出裸 TypeError（spec §3.3）。
        raise RuntimeError(f"catalog config {path} is invalid: {exc}") from exc
