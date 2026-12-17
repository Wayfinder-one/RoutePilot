"""Core 侧 JEV 凭据解析：token-factory 同步取 Key + 按图 ``jev.id`` 查目录。

设计要点（spec §3.1/§4.1）：

* Key 只在**快照构建/重建**时解析；正式决策热路径只消费已发布快照，不调用
  token-factory 管理面。
* 客户端不缓存 Key，也不把 Key 写进日志、异常消息、缓存或任何返回值之外的
  地方；请求头里只有管理面 access token。
* 解析器每次调用都重新读目录：``jev-services.json`` 的 revision 参与组合发布
  指纹，目录一变，下一次 ``prepare()``/``refresh()`` 就会用新 ``token_id`` 取
  Key，因此不能持有目录或 Key 的进程内缓存。
* 图内 ``jev.key_env`` 不再参与凭据解析（v7 schema 保留该字段）；目录缺失该
  ``id`` 时 fail-closed（422 ``unknown_jev_service``），绝不回退环境变量。
"""
from __future__ import annotations

import httpx

from router.jev.service import JevService


class JevCredentialError(RuntimeError):
    """取 Key / 查目录失败：``status_code`` + ``code`` 是唯一对外的机器契约。

    消息只含稳定 code，绝不含响应体、URL 或 Key，避免调用方把它写进日志或
    响应时泄漏外部服务细节。
    """

    def __init__(self, status_code: int, code: str):
        super().__init__(code)
        self.status_code = int(status_code)
        self.code = code


class TokenFactoryKeyClient:
    """同步 token-factory 管理客户端：只提供「按令牌 ID 取明文 Key」。

    与 Console 的异步代理刻意分开：Core 的调用点在同步的快照装配路径上（发布
    锁内），异步 client 无法复用；两者用各自的 transport 注入口，测试可以只
    mock 其中一个。
    """

    def __init__(self, settings, *, transport: httpx.BaseTransport | None = None):
        self.base_url = str(getattr(settings, "token_factory_base_url", "") or "").rstrip("/")
        self.admin_token = str(getattr(settings, "token_factory_admin_token", "") or "")
        self.admin_user_id = getattr(settings, "token_factory_admin_user_id", 0) or 0
        self.timeout = getattr(settings, "token_factory_timeout_seconds", 10.0) or 10.0
        self.http = httpx.Client(transport=transport)

    @property
    def configured(self) -> bool:
        return bool(self.base_url and self.admin_token)

    def _headers(self) -> dict[str, str]:
        headers = {"Authorization": f"Bearer {self.admin_token}"}
        if self.admin_user_id:
            headers["New-Api-User"] = str(self.admin_user_id)
        return headers

    def key(self, token_id: int) -> str:
        """按令牌 ID 取明文 Key；失败一律抛 ``JevCredentialError``。"""
        if not self.configured:
            raise JevCredentialError(503, "token_factory_not_configured")
        try:
            response = self.http.post(
                f"{self.base_url}/api/v1/api-gateway/token/{token_id}/key",
                headers=self._headers(), timeout=self.timeout)
        except httpx.HTTPError as exc:
            raise JevCredentialError(503, "token_factory_unavailable") from exc
        if response.status_code == 404:
            # 令牌目录里已没有这个 ID：确定的配置错误，不是服务不可用。
            raise JevCredentialError(422, "jev_token_not_found")
        if response.status_code >= 400:
            raise JevCredentialError(503, "token_factory_unavailable")
        try:
            payload = response.json()
        except ValueError as exc:
            raise JevCredentialError(502, "token_factory_bad_response") from exc
        data = payload.get("data") if isinstance(payload, dict) else None
        key = data.get("key") if isinstance(data, dict) else None
        if not isinstance(key, str) or not key:
            raise JevCredentialError(502, "token_factory_bad_response")
        return key

    def close(self) -> None:
        self.http.close()


class JevRuntimeResolver:
    """图内 v7 JEV 快照 → token-factory Key。

    ``catalog`` 可以是 :class:`~router.store.jev_services.JevServiceCatalogRepo`
    （每次调用重新 ``load()``）或已加载的 ``JevServiceCatalog``。未在目录登记的
    服务直接失败：图里的旧凭据（``key_env``）永远不是回退来源。
    """

    def __init__(self, catalog, key_for_token):
        self.catalog = catalog
        self.key_for_token = key_for_token

    def __call__(self, service: JevService | None) -> str:
        if service is None:
            return ""
        # 仓储每次调用重新加载目录（目录 revision 已参与发布指纹，不能缓存）。
        catalog = self.catalog.load() if hasattr(self.catalog, "load") else self.catalog
        managed = catalog.get(service.id)
        if managed is None:
            raise JevCredentialError(422, "unknown_jev_service")
        return self.key_for_token(managed.token_id)
