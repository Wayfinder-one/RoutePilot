"""Shared request-scoped dependencies.

外围无图仓储：图管理只代理内核（``get_tree_repo`` 由内核应用解析）。开源保留
（spec §4.3）：Provider/Model/时段/审计目录仍在Peripheral SQLite，公开数据面
与固定模型测试对话的执行解析、管理面目录写都经这里的连接依赖。
"""

from __future__ import annotations

import sqlite3
from collections.abc import Iterator

from fastapi import Request

from router.control.remote_catalog_sync import RemoteCatalogSyncService


def get_conn(request: Request) -> Iterator[sqlite3.Connection]:
    from router.store.db import connect
    conn = connect(request.app.state.settings.db_path)
    try:
        yield conn
    finally:
        conn.close()


def get_tree_repo(request: Request):
    """Kernel graph repository (the kernel mounts the tree routes; the peripheral
    only proxies them, so this dependency is resolved on the kernel app only)."""
    return request.app.state.graph_repo


def catalog_service(request: Request,
                    conn: sqlite3.Connection) -> RemoteCatalogSyncService:
    """One catalog write use-case bound to this request's SQLite connection.

    ``app.state.catalog_sync_factory`` is wired by ``create_app()`` so tests can
    reuse the production wiring with an in-process kernel transport.
    """
    return request.app.state.catalog_sync_factory(conn)


async def commit_catalog_write(request: Request, service: RemoteCatalogSyncService,
                               *, db_write, candidates, audit,
                               recheck=None) -> list[str]:
    """Commit one catalog write through the cross-service transaction.

    The SQLite transaction + kernel graph batch + reverse compensation are all
    owned by ``RemoteCatalogSyncService``; the peripheral has no local graph
    snapshot to refresh (the kernel is the only graph writer and the only
    reader that publishes a route set).
    """
    return await service.commit(
        db_write=db_write, candidates=candidates, audit=audit, recheck=recheck)
