"""路由集合的不变量：默认启用图与 root（主 KEY）→ 图映射（纯函数，不触碰存储）。

v7 文档自带 ``enabled`` / ``default`` / ``root_token_id``，仓储只按文件内容扫描。
路由集合的不变量在这里一次性表达：

- 有启用图时恰好一张默认图；零启用图合法（返回 ``None``）。
- **每张启用图（含默认图）绑定一个主 KEY**：非默认图缺了它永远选不到，
  默认图缺了它没有模型来源（spec §4.2）。
- 同一 root 在所有启用图之间唯一，默认图负责兜底。

本模块只做索引，不构造快照；``RoutingSnapshotSet`` 在装配时调用它，并在
``RouteSetInvariantError`` 上决定如何呈现（由调用方——控制层的加载/发布边界
转成存储错误），避免损坏的文件把请求打成 500。
"""
from __future__ import annotations

from collections.abc import Iterable

from router.routing.tree import RoutingTree


class RouteSetInvariantError(ValueError):
    """路由集合不变量被破坏：``no_default_tree`` / ``root_token_id_required`` / ``root_token_conflict``。"""

    def __init__(self, code, *, root_token_id=0, tree_ids=()):
        super().__init__(code)
        self.code = code
        self.root_token_id = root_token_id
        self.tree_ids = tuple(tree_ids)


def route_set_indices(trees: Iterable[RoutingTree]) -> tuple[str | None, dict[int, str]]:
    """返回 ``(默认图 id, root → 图 id 映射)``；零启用图返回 ``(None, {})``。"""
    enabled = list(trees)
    defaults = [tree.id for tree in enabled if tree.default]
    if enabled and len(defaults) != 1:
        raise RouteSetInvariantError('no_default_tree', tree_ids=defaults)
    default = defaults[0] if defaults else None
    mapping: dict[int, str] = {}
    for tree in sorted(enabled, key=lambda item: item.id):
        if not tree.root_token_id:
            raise RouteSetInvariantError(
                'root_token_id_required', tree_ids=(tree.id,))
        if tree.root_token_id in mapping:
            raise RouteSetInvariantError(
                'root_token_conflict', root_token_id=tree.root_token_id,
                tree_ids=(mapping[tree.root_token_id], tree.id))
        mapping[tree.root_token_id] = tree.id
    return default, mapping
