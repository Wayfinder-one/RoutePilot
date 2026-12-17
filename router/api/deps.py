"""Shared request-scoped dependencies.

外围无数据库：这里只剩内核图仓库依赖（内核应用解析；外围只代理图管理）。
"""

from __future__ import annotations

from fastapi import Request


def get_tree_repo(request: Request):
    """Kernel graph repository (the kernel mounts the tree routes; the peripheral
    only proxies them, so this dependency is resolved on the kernel app only)."""
    return request.app.state.graph_repo
