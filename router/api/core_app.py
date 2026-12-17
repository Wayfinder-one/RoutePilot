"""Standalone decision-kernel application factory.

The kernel owns the graph JSON, graph management (create/update/enable/try),
the managed JEV service catalog, graph execution/JEV selection and the decision
event output.  It deliberately contains **none** of the peripheral capabilities:
no SQLite (no migration or seed), no request-log writer or
maintenance worker, no console static mount, no users/providers/logs/admin
routes and no model upstream execution (``UpstreamProxy`` is never constructed
here).  The only HTTP clients it holds are the asynchronous one used by the JEV
service / decision event sink and a dedicated **synchronous** client for the
token-factory management API (JEV Key resolution during snapshot builds).

``graph management`` reuses the existing tree routes unchanged: they depend only
on the kernel's graph repository and snapshot publisher, so the same handlers run
as-is on the kernel app.  The JEV catalog CRUD routes live here too: the catalog,
the graph files and the published snapshot set share one writer lock and one
file batch, which is only possible inside the process that owns them.

The kernel keeps **no execution circuit breaker**: only the peripheral records
upstream execution results and sends the open models of the current request as
``X-SR-Exclude-Models``; the kernel scheduler filters them from the candidate
list without changing the graph.

Wiring order follows ``create_app()``'s graph/JEV/routing part exactly; the
peripheral-only pieces are simply absent.
"""
from __future__ import annotations

import logging
from contextlib import asynccontextmanager

import httpx
from fastapi import FastAPI
from fastapi.responses import JSONResponse

from router.api.graph_errors import install_graph_error_handlers
from router.api.routes_graph_batches import router as graph_batches_router
from router.api.routes_internal import router as internal_router
from router.api.routes_jev_services import router as jev_services_router
from router.api.routes_trees import router as trees_router
from router.control.jev_services import JevCatalogError
from router.core_config import CoreSettings
from router.decision_log_sink import create_decision_sink
from router.jev.client import JevClient
from router.jev.token_factory import JevCredentialError, JevRuntimeResolver, TokenFactoryKeyClient
from router.routing.affinity import SessionAffinity
from router.routing.graph.evaluator import GraphEvaluator
from router.control.reloader import GraphReloadWorker
from router.routing.scheduler import LoadBalancer
from router.routing.scheduling import ModelScheduler
from router.routing.service import RoutingService
from router.control.publishing import SnapshotPublisher
from router.store.jev_services import JevServiceCatalogRepo
from router.store.routing_trees import RoutingTreeRepo

logger = logging.getLogger(__name__)


def create_core_app(
    settings: CoreSettings,
    *,
    transport: httpx.BaseTransport | None = None,
    token_factory_transport: httpx.BaseTransport | None = None,
) -> FastAPI:
    """Build the decision kernel: graphs + JEV catalog + routing + decision events.

    ``transport`` serves the kernel's asynchronous client (JEV calls, decision
    event sink); ``token_factory_transport`` serves the dedicated synchronous
    token-factory management client.  Tests inject one mock per boundary so the
    two transports can never mask each other.
    """

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        # 事件 sink 的发送 worker 必须先于决策流量启动，关闭时先排空再关 client。
        await app.state.decision_sink.start()
        await app.state.graph_reloader.start()
        try:
            yield
        finally:
            await app.state.graph_reloader.close()
            await app.state.decision_sink.close()
            # 同步 TF client 属于内核进程，不随请求关闭；随 lifespan 释放。
            app.state.jev_key_client.close()
            await app.state.http.aclose()

    app = FastAPI(title="RoutePilot Core", lifespan=lifespan)
    app.state.settings = settings
    app.state.http = httpx.AsyncClient(timeout=60.0, transport=transport)
    # 执行熔断只属于外围（Console 持有上游执行结果）；内核调度只做去重/随机/
    # inflight，并按本次请求的 ``excluded_models`` 排除 Console 已打开的模型。
    app.state.balancer = LoadBalancer()
    app.state.affinity = SessionAffinity()
    app.state.jev_client = JevClient(app.state.http)
    app.state.routing_service = RoutingService(
        GraphEvaluator(app.state.jev_client),
        ModelScheduler(app.state.affinity, app.state.balancer),
    )
    app.state.decision_sink = create_decision_sink(settings.logging, app.state.http)

    # 图 JSON 只由内核写入（全局约束 2）：唯一事实源是图目录，没有数据库回退。
    app.state.graph_repo = RoutingTreeRepo(settings.graph_dir, writer=True)
    app.state.graph_repo.initialize()
    # 托管 JEV 目录与图共用 PVC 根目录：文件不存在时创建合法空目录。
    app.state.jev_catalog = JevServiceCatalogRepo(settings.graph_dir)
    app.state.jev_catalog.initialize()
    # 同步 TF 客户端（快照构建路径）+ 按图 jev.id 查目录的解析器。
    app.state.jev_key_client = TokenFactoryKeyClient(
        settings, transport=token_factory_transport)
    app.state.jev_key_for = JevRuntimeResolver(
        app.state.jev_catalog, app.state.jev_key_client.key)

    app.state.publisher = SnapshotPublisher(
        app.state.graph_repo,
        jev_key_for=app.state.jev_key_for,
        jev_catalog=app.state.jev_catalog,
    )
    try:
        app.state.publisher.refresh()
    except Exception as exc:  # noqa: BLE001 - 启动期故障只记录，进程继续服务
        # 图损坏、目录非法、TF 未配置或 Key 取不到：保留 _last_error 让 /readyz
        # 报告 503，后台 reloader 会在依赖恢复后自动发布快照。
        logger.exception("initial graph snapshot is unavailable")
        app.state.publisher.record_error(exc)
    app.state.graph_reloader = GraphReloadWorker(app.state.publisher)

    install_graph_error_handlers(app)

    @app.exception_handler(JevCredentialError)
    async def jev_credential_handler(request, exc: JevCredentialError):
        """JEV 凭据/目录错误：稳定 code + 服务端映射好的状态码。"""
        return JSONResponse(
            status_code=exc.status_code, content={"detail": exc.code})

    @app.exception_handler(JevCatalogError)
    async def jev_catalog_handler(request, exc: JevCatalogError):
        """目录写用例错误：409/422/404 + 结构化 detail（含影响确认的图列表）。"""
        return JSONResponse(
            status_code=exc.status_code, content={"detail": exc.payload()})

    @app.get("/healthz")
    def healthz():
        return {"ok": True}

    @app.get("/readyz")
    def readyz():
        status = app.state.publisher.status()
        return JSONResponse(status_code=200 if status["ready"] else 503, content=status)

    # 内核图管理：复用现有 trees/try 路由（无 SQLite、无审计）。
    app.include_router(internal_router, prefix="/internal/v1")
    # 托管 JEV 目录的 CRUD/影响确认/草稿测试：与图写入共用内核进程状态。
    app.include_router(jev_services_router, prefix="/internal/v1")
    app.include_router(trees_router, prefix="/internal/v1")
    # 开源保留（spec §5.2 只允许这一份额外挂载）：Model/Provider 目录影响
    # 确认仍用内核条件图批次；其余装配与企业版一致。
    app.include_router(graph_batches_router, prefix="/internal/v1")
    return app
