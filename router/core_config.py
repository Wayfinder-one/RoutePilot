"""内核启动配置：`core.json` 的 server/graphs/logging + token-factory 管理面。

JEV 服务目录已从 ``core.json`` 整体移出（spec §2.1）：服务项、窗口与选中的
token-factory 令牌都在 Core PVC 的 ``jev-services.json`` 里，由控制台管理。
``core.json`` 里残留 ``jev`` 段会让启动失败，而不是被静默忽略——运维必须明确
知道它已经不再生效。

token-factory 管理凭据只从环境变量/Secret 读取（与 Console 同名同义），因此
``from_file()`` 不需要任何字段，``from_environment()`` 用 ``dataclasses.replace``
在同一份文件配置上注入环境值。
"""
from __future__ import annotations

import json
import os
from dataclasses import dataclass, field, replace
from urllib.parse import urlsplit

#: ``core.json`` 里不再允许出现的段：JEV 目录已迁移到 ``jev-services.json``。
REMOVED_SECTIONS = ("jev",)
MOVED_MESSAGE = "core.json jev configuration has moved to jev-services.json"


@dataclass(frozen=True)
class LogSinkSettings:
    type: str = "disabled"
    url: str = ""
    timeout_ms: int = 1000


@dataclass(frozen=True)
class CoreSettings:
    host: str = "0.0.0.0"
    port: int = 8400
    graph_dir: str = "./routing-graph"
    logging: LogSinkSettings = LogSinkSettings()
    #: token-factory 管理面（Core 侧只在快照构建/重建时按目录 ``token_id`` 取
    #: JEV Key）。凭据只来自环境变量/Secret，绝不写入 ``core.json``。
    token_factory_base_url: str = ""
    token_factory_admin_token: str = field(default="", repr=False)
    #: 管理 access token 所属的 token-factory 用户 ID（该 fork 的 ``UserAuth``
    #: 用 access token 鉴权时要求 ``New-Api-User``）；0 表示不发送。
    token_factory_admin_user_id: int = 0
    token_factory_timeout_seconds: float = 10.0

    @staticmethod
    def from_file(path: str) -> "CoreSettings":
        with open(path, encoding="utf-8") as handle:
            raw = json.load(handle)
        if not isinstance(raw, dict):
            raise ValueError("config must be an object")
        for section in REMOVED_SECTIONS:
            if section in raw:
                raise ValueError(MOVED_MESSAGE)
        server = raw.get("server") or {}
        graphs = raw.get("graphs") or {}
        logging = raw.get("logging") or {"type": "disabled"}
        sink = LogSinkSettings(
            type=logging.get("type", "disabled"),
            url=logging.get("url", ""),
            timeout_ms=logging.get("timeout_ms", 1000),
        )
        if sink.type not in {"routepilot", "disabled"}:
            raise ValueError("logging.type must be routepilot or disabled")
        if sink.type == "routepilot":
            parsed = urlsplit(sink.url)
            if parsed.scheme not in {"http", "https"} or not parsed.netloc:
                raise ValueError("logging.url must be an http/https URL")
        if not 1 <= sink.timeout_ms <= 10_000:
            raise ValueError("logging.timeout_ms must be in [1,10000]")
        return CoreSettings(
            host=server.get("host", "0.0.0.0"),
            port=int(server.get("port", 8400)),
            graph_dir=graphs.get("directory", "./routing-graph"),
            logging=sink,
        )


def from_environment() -> CoreSettings:
    """文件配置 + token-factory 环境变量（Core 与 Console 同名同义）。"""
    settings = CoreSettings.from_file(
        os.environ.get("ROUTER_CONFIG", "config.json"))
    return replace(
        settings,
        token_factory_base_url=os.environ.get(
            "ROUTER_TOKEN_FACTORY_BASE_URL", "").strip(),
        token_factory_admin_token=os.environ.get(
            "ROUTER_TOKEN_FACTORY_ADMIN_TOKEN", "").strip(),
        token_factory_admin_user_id=int(
            os.environ.get("ROUTER_TOKEN_FACTORY_ADMIN_USER_ID", "0") or 0),
        token_factory_timeout_seconds=float(
            os.environ.get("ROUTER_TOKEN_FACTORY_TIMEOUT_SECONDS", "10")),
    )
