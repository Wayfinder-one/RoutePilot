"""多 JEV 服务的公开配置模型（v7 图快照形状）。

这里只保存可写入画布快照与运行时的非密钥字段：服务 ``id``、连接地址、模型、
超时与提示词模板，以及属于同一服务的输入/上下文窗口。真实密钥值永远不进入
本模型、快照或图文档。

``key_env`` 仅为保持 v7 schema 而保留，**不再参与凭据解析**：图通过 ``jev.id``
关联 Core PVC 的 ``jev-services.json``，内核在构建运行快照时按目录行的
``token_id`` 向 token-factory 取 Key（只进内存 ``JevSettings``）。因此
``ManagedJevService.graph_service()`` 恒写 ``key_env=""``，也不存在
``ROUTER_JEV_API_KEY`` 环境变量回退。凭据不可用时启用校验 fail-closed
（``jev_key_unavailable``）。
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from router.jev.config import DEFAULT_STATE_TEMPLATE, JevSettings
from router.jev.window import JevWindow

#: 历史默认值：仅为 v7 文档字段的缺省值而保留，凭据解析不再读取它。
JEV_KEY_ENV = "ROUTER_JEV_API_KEY"

_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
_ENV_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


@dataclass(frozen=True)
class JevService:
    id: str
    base_url: str
    model: str
    key_env: str = JEV_KEY_ENV
    timeout_seconds: float = 10.0
    state_template: str = DEFAULT_STATE_TEMPLATE
    input_tokens: int = 1024
    context_tokens: int = 4096

    def __post_init__(self):
        if not isinstance(self.id, str) or not _ID_RE.fullmatch(self.id):
            raise ValueError("invalid JEV service id")
        if not isinstance(self.key_env, str) or (
                self.key_env and not _ENV_RE.fullmatch(self.key_env)):
            raise ValueError("invalid JEV key_env")
        settings = self.settings()
        object.__setattr__(self, "base_url", settings.base_url)
        object.__setattr__(self, "timeout_seconds", settings.timeout_seconds)
        JevWindow(self.input_tokens, self.context_tokens)

    def settings(self, *, api_key: str = "") -> JevSettings:
        return JevSettings(
            base_url=self.base_url, model=self.model, api_key=api_key,
            timeout_seconds=self.timeout_seconds,
            state_template=self.state_template,
        )

    def snapshot_dict(self) -> dict:
        # key_env 只是 v7 schema 的形状字段：目录同步恒写空串，凭据由
        # ``jev.id`` → token-factory 解析，本字段不再代表任何环境变量。
        return {
            "id": self.id, "base_url": self.base_url, "model": self.model,
            "key_env": self.key_env, "timeout_seconds": self.timeout_seconds,
            "state_template": self.state_template,
        }

    def window_dict(self) -> dict:
        return {"input_tokens": self.input_tokens, "context_tokens": self.context_tokens}
