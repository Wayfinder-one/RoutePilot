"""Core 托管的 JEV 服务目录：唯一事实源的非密钥值对象。

目录文件是 Core PVC 根目录（图目录的父目录）里的 ``jev-services.json``，图仍为
v7 并通过 ``jev.id`` 关联服务。两者职责严格分离：

* 目录持有 ``token_id``（选中的 token-factory Key）与窗口等**目录专有**字段；
* 图内 v7 快照只有七个可写字段，``token_id`` 永不进入图 JSON；
* 真实 Key 既不在目录里也不在图里：Core 在构建运行快照时按
  ``jev.id → token_id → token-factory 管理 API`` 取 Key，明文只存在于内存
  ``JevSettings``。

:meth:`ManagedJevService.graph_service` 是目录到图快照的**唯一**投影：它固定写
``key_env=""``（v7 schema 保留该字段但不再参与凭据解析），因此目录的
``token_id/input_tokens/context_tokens`` 不可能泄进图序列化。
"""
from __future__ import annotations

from dataclasses import dataclass

from router.jev.config import DEFAULT_STATE_TEMPLATE
from router.jev.service import JevService
from router.jev.window import JevWindow
from router.routing.codec import reject_unknown_fields

#: 目录条目的可序列化字段：严格白名单，``key_env``/``api_key`` 一律拒绝。
SERVICE_FIELDS = frozenset({
    "id", "token_id", "base_url", "model", "timeout_seconds",
    "state_template", "input_tokens", "context_tokens",
})

#: 目录文档的顶层字段。
CATALOG_FIELDS = frozenset({"kind", "version", "services"})

CATALOG_KIND = "routepilot-jev-services"
CATALOG_VERSION = 1


@dataclass(frozen=True)
class ManagedJevService:
    """一条托管 JEV 服务：v7 图快照字段 + 目录专有字段。

    ``token_id`` 是 token-factory 令牌 ID（主 KEY 或子 KEY 本身，绝不做主子
    映射）；它只在目录、JEV 管理 API 与取 Key 请求里出现。其余字段复用
    ``JevService`` / ``JevWindow`` 的既有校验（地址、模型、超时、提示词模板与
    窗口），错误消息也沿用它们。
    """

    id: str
    token_id: int
    base_url: str
    model: str
    timeout_seconds: float = 10.0
    state_template: str = DEFAULT_STATE_TEMPLATE
    input_tokens: int = 1024
    context_tokens: int = 4096

    def __post_init__(self) -> None:
        if isinstance(self.token_id, bool) or not isinstance(self.token_id, int) \
                or not 1 <= self.token_id <= 2 ** 31 - 1:
            raise ValueError("token_id must be an integer in [1,2**31-1]")
        # 复用图内校验：id/base_url/model/超时/提示词模板由 JevService 负责，
        # 窗口由 JevWindow 负责（含 input_tokens <= context_tokens）。
        projected = self.graph_service()
        # 目录值必须与图投影逐字段一致（否则每次漂移比较都会报 base_url 提示）：
        # 采用 JevService 的归一结果（去尾斜杠、超时转 float）作为目录值。
        object.__setattr__(self, "base_url", projected.base_url)
        object.__setattr__(self, "timeout_seconds", projected.timeout_seconds)
        JevWindow(self.input_tokens, self.context_tokens)

    def graph_service(self) -> JevService:
        """投影为 v7 图快照：``key_env`` 固定为空串，``token_id`` 不进入图。"""
        return JevService(
            id=self.id,
            base_url=self.base_url,
            model=self.model,
            key_env="",
            timeout_seconds=self.timeout_seconds,
            state_template=self.state_template,
            input_tokens=self.input_tokens,
            context_tokens=self.context_tokens,
        )

    def to_dict(self) -> dict:
        return {field: getattr(self, field) for field in (
            "id",
            "token_id",
            "base_url",
            "model",
            "timeout_seconds",
            "state_template",
            "input_tokens",
            "context_tokens",
        )}


@dataclass(frozen=True)
class JevServiceCatalog:
    """不可变服务目录；按 ``id`` 排序保证序列化与 revision 稳定。"""

    services: tuple[ManagedJevService, ...] = ()

    def get(self, service_id: str) -> ManagedJevService | None:
        return next(
            (item for item in self.services if item.id == service_id), None)

    def upsert(self, service: ManagedJevService) -> "JevServiceCatalog":
        rows = [item for item in self.services if item.id != service.id]
        rows.append(service)
        return JevServiceCatalog(
            tuple(sorted(rows, key=lambda item: item.id)))

    def remove(self, service_id: str) -> "JevServiceCatalog":
        return JevServiceCatalog(tuple(
            item for item in self.services if item.id != service_id))

    def to_dict(self) -> dict:
        return {
            "kind": CATALOG_KIND,
            "version": CATALOG_VERSION,
            "services": [item.to_dict() for item in self.services],
        }

    @staticmethod
    def from_dict(raw) -> "JevServiceCatalog":
        """严格解析：kind/version 精确匹配、未知字段/重复 id 一律拒绝。"""
        if not isinstance(raw, dict) or raw.get("kind") != CATALOG_KIND:
            raise ValueError("invalid JEV service catalog kind/version")
        # ``True == 1``：必须显式排除 bool，否则 ``version: true`` 会被当成 1。
        version = raw.get("version")
        if type(version) is not int or version != CATALOG_VERSION:
            raise ValueError("invalid JEV service catalog kind/version")
        reject_unknown_fields("JEV catalog", raw, CATALOG_FIELDS)
        rows = raw.get("services")
        if not isinstance(rows, list):
            raise ValueError("JEV catalog services must be a list")
        services: list[ManagedJevService] = []
        for row in rows:
            if not isinstance(row, dict):
                raise ValueError("JEV catalog service must be an object")
            reject_unknown_fields("JEV catalog service", row, SERVICE_FIELDS)
            services.append(ManagedJevService(**row))
        if len({item.id for item in services}) != len(services):
            raise ValueError("duplicate JEV service id")
        return JevServiceCatalog(
            tuple(sorted(services, key=lambda item: item.id)))
