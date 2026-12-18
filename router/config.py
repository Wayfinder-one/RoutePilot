from __future__ import annotations

import math
import os
from dataclasses import dataclass, field


#: 首次部署的默认管理员凭据：未设置 ROUTER_ADMIN_EMAIL / ROUTER_ADMIN_PASSWORD
#: 时直接写入新库，容器里的 0.0.0.0 绑定也一样可用。生产可显式覆盖；
#: 旧库若仍保留**另一套**公开口令，由启动时的 stale 账号扫描处理。
DEFAULT_ADMIN_EMAIL = "admin@test.com"
DEFAULT_ADMIN_PASSWORD = "1qaz@WSX"

#: 用户口令最小长度：唯一来源在 ``router.password_policy``，这里 re-export 以
#: 保持既有的 ``from router.config import MIN_ADMIN_PASSWORD_LENGTH`` 不变
#: （启动守卫 / 用户 API / 测试都依赖这个公开名，数字只定义一次）。
#: import 必须放在 DEFAULT_ADMIN_PASSWORD 之后：password_policy 反过来从本
#: 模块读取公开默认口令，两个导入顺序都要能完成初始化。
from router.password_policy import (  # noqa: E402
    MIN_PASSWORD_LENGTH as MIN_ADMIN_PASSWORD_LENGTH,
)

#: 允许使用默认管理员凭据的绑定主机（仅本机回环）。
LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})


def _flag(name: str, default: bool = False) -> bool:
    raw = os.environ.get(name)
    return default if raw is None else raw.strip().lower() in ("1", "true", "yes", "on")


@dataclass(frozen=True)
class Settings:
    db_path: str = "router.db"
    #: 公开监听（控制台 + /admin + /v1），默认只绑定本机回环。
    host: str = "127.0.0.1"
    port: int = 8400
    #: 内部监听（仅内核事件接收口 /internal/v1/decision-logs + /healthz），
    #: 与公开监听分离，部署时不应发布到主机。
    internal_host: str = "127.0.0.1"
    internal_port: int = 8402
    # I6：JEV Key 只属于内核（CoreSettings.jev_api_key_env / 内核进程环境变量），
    # 外围 Settings 不读取、也不持有任何 JEV 密钥或密钥变量名。v7 的外围也没有
    # JEV 客户端（JEV 管理经内核），所以 ``ROUTER_JEV_URL/MODEL/TIMEOUT`` 与
    # 会话容量 ``ROUTER_SESSION_MAX_ENTRIES`` 均已退役、不再读取：会话容量在
    # Core 的 SessionAffinity 装配点使用自己的默认值。
    # 外围也没有图客户端：图 JSON 归内核，``graph_dir``/``graph_writer`` 已退役
    # （内核图目录是 core.json 的 ``graphs.directory``）；``ROUTER_GRAPH_DIR`` /
    # ``ROUTER_GRAPH_WRITER`` 在 :meth:`from_env` 显式拒绝，绝不静默忽略。
    user_auth: bool = True
    admin_email: str = DEFAULT_ADMIN_EMAIL
    admin_password: str = DEFAULT_ADMIN_PASSWORD
    #: C2：显式授权把旧库里仍接受公开默认/空口令的管理员账号重置为
    #: ``admin_password`` 并吊销其会话（仅在非 loopback 绑定启动时生效）。
    admin_force_reset: bool = False
    session_ttl_hours: int = 168
    # 决策内核的内部 API（图管理 + 决策）；外围不再直接写图 JSON。
    core_url: str = "http://127.0.0.1:8400"
    core_timeout_seconds: float = 60.0
    #: 同步图片生成的上游超时（秒）：图片不流式，客户端 60s 超时不够用。
    image_upstream_timeout_seconds: float = 300.0
    #: token-factory 管理面（列令牌 / 取令牌可用模型）。ADMIN_TOKEN 只从环境
    #: 变量/Secret 读取：不写 SQLite、不进日志、不回显；未配置时相关端点 503。
    token_factory_base_url: str = ""
    token_factory_admin_token: str = field(default="", repr=False)
    #: 管理 access token 所属的 token-factory 用户 ID。该 fork 的 UserAuth 在
    #: 用 access token 鉴权时要求同时带 ``New-Api-User`` 头（防跨用户使用）；
    #: 0 表示不发送（老版本/直连 X-User-ID 的部署不需要）。
    token_factory_admin_user_id: int = 0
    token_factory_timeout_seconds: float = 10.0
    #: VictoriaLogs 可选 Basic Auth（只在 Console 侧读取；URL/超时属于 core.json
    #: 的 ``logging.victorialogs``，凭据绝不写进 core.json）。
    victorialogs_username: str = ""
    victorialogs_password: str = field(default="", repr=False)
    #: 全局 JSON（与内核同一份 core.json）：providers/jev.services/time_periods。
    config_path: str = "config.json"

    def __post_init__(self):
        value = self.image_upstream_timeout_seconds
        if (isinstance(value, bool) or not isinstance(value, (int, float))
                or not math.isfinite(value) or not 1 <= float(value) <= 3600):
            raise ValueError(
                "ROUTER_IMAGE_UPSTREAM_TIMEOUT_SECONDS must be a finite number "
                "in [1, 3600]")

    @staticmethod
    def from_env() -> "Settings":
        retired_graph_env = [
            name for name in ("ROUTER_GRAPH_DIR", "ROUTER_GRAPH_WRITER")
            if os.environ.get(name, "").strip()
        ]
        if retired_graph_env:
            verb = "is" if len(retired_graph_env) == 1 else "are"
            raise RuntimeError(
                f"{' / '.join(retired_graph_env)} {verb} retired: the peripheral "
                "no longer reads or writes graph files; configure "
                "graphs.directory in core.json for the kernel")
        return Settings(
            db_path=os.environ.get("ROUTER_DB", "router.db"),
            host=os.environ.get("ROUTER_HOST", "127.0.0.1"),
            port=int(os.environ.get("ROUTER_PORT", "8400")),
            internal_host=os.environ.get("ROUTER_INTERNAL_HOST", "127.0.0.1"),
            internal_port=int(os.environ.get("ROUTER_INTERNAL_PORT", "8402")),
            user_auth=_flag("ROUTER_USER_AUTH", True),
            admin_email=os.environ.get(
                "ROUTER_ADMIN_EMAIL", DEFAULT_ADMIN_EMAIL),
            admin_password=os.environ.get(
                "ROUTER_ADMIN_PASSWORD", DEFAULT_ADMIN_PASSWORD),
            admin_force_reset=_flag("ROUTER_ADMIN_FORCE_RESET"),
            session_ttl_hours=int(os.environ.get("ROUTER_SESSION_TTL_HOURS", "168")),
            core_url=os.environ.get("ROUTER_CORE_URL", "http://127.0.0.1:8400"),
            core_timeout_seconds=float(
                os.environ.get("ROUTER_CORE_TIMEOUT_SECONDS", "60")),
            image_upstream_timeout_seconds=float(
                os.environ.get("ROUTER_IMAGE_UPSTREAM_TIMEOUT_SECONDS", "300")),
            token_factory_base_url=os.environ.get(
                "ROUTER_TOKEN_FACTORY_BASE_URL", "").strip(),
            token_factory_admin_token=os.environ.get(
                "ROUTER_TOKEN_FACTORY_ADMIN_TOKEN", "").strip(),
            token_factory_admin_user_id=int(
                os.environ.get("ROUTER_TOKEN_FACTORY_ADMIN_USER_ID", "0") or 0),
            token_factory_timeout_seconds=float(
                os.environ.get("ROUTER_TOKEN_FACTORY_TIMEOUT_SECONDS", "10")),
            victorialogs_username=os.environ.get(
                "ROUTER_VICTORIALOGS_USERNAME", "").strip(),
            victorialogs_password=os.environ.get(
                "ROUTER_VICTORIALOGS_PASSWORD", ""),
            config_path=os.environ.get("ROUTER_CONFIG", "config.json"),
        )
