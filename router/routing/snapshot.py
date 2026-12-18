from __future__ import annotations

import copy
import hashlib
from collections.abc import Iterable
from dataclasses import dataclass, replace
from types import MappingProxyType
from typing import Mapping

from router.jev.config import JevSettings
from router.jev.window import (
    DEFAULT_CONTEXT_TOKENS,
    DEFAULT_INPUT_TOKENS,
)
from router.routing.conditions import TimePeriod
from router.routing.graph.compiled import CompiledGraph
from router.routing.graph.model import canonical_json
from router.routing.route_set import route_set_indices
from router.routing.tree import RoutingTree, tree_behavior_dict, tree_revision_of
from router.routing.types import NoActiveTreeError, NoDefaultTreeError, RoutingMiss
from router.upstream.catalog import Backend


@dataclass(frozen=True)
class RoutingSnapshot:
    tree: RoutingTree | None
    backends: Mapping[str, Backend]
    time_periods: tuple[TimePeriod, ...]
    jev: JevSettings | None
    capabilities: Mapping[str, str]
    tree_revision: str
    snapshot_revision: str
    content: str
    jev_input_tokens: int = DEFAULT_INPUT_TOKENS
    jev_context_tokens: int = DEFAULT_CONTEXT_TOKENS
    # 通过启用校验后才编译的不可变拓扑；未校验的草稿/测试快照为 None。
    compiled: CompiledGraph | None = None

    @property
    def tree_id(self) -> str | None:
        return self.tree.id if self.tree is not None else None

    def require_compiled(self) -> CompiledGraph:
        """Return the immutable topology compiled for this snapshot.

        Snapshots published for an enabled graph always carry one.  A caller
        that built a snapshot by hand must pass ``compile_graph(root)``; this
        error makes the missing step explicit instead of silently rebuilding
        per-request indexes.
        """
        if self.compiled is None:
            raise RoutingMiss(
                "snapshot has no compiled graph; build it with compile_graph(root)"
            )
        return self.compiled


def _snapshot_backend(backend: Backend) -> Backend:
    """Detach a backend's mutable leaves before publishing it.

    ``Backend`` is frozen, but ``headers`` / ``reasoning`` are dicts. Copying
    them here means the MappingProxy only wraps snapshot-owned values, never
    mutable state still reachable from a live catalog result.
    """
    return replace(backend, headers=dict(backend.headers),
                   reasoning=copy.deepcopy(backend.reasoning))


def _backend_document(backends: Mapping[str, Backend]) -> list[dict]:
    return [
        {
            "id": model_id,
            "url": backend.url,
            "upstream": backend.upstream_name,
            "provider": backend.provider,
            "reasoning": backend.reasoning,
        }
        for model_id, backend in sorted(backends.items())
    ]


def build_snapshot(
    *,
    tree: RoutingTree | None,
    backends: Mapping[str, Backend],
    time_periods: list[TimePeriod],
    jev: JevSettings | None,
    capabilities: Mapping[str, str],
    jev_input_tokens: int = DEFAULT_INPUT_TOKENS,
    jev_context_tokens: int = DEFAULT_CONTEXT_TOKENS,
    compiled: CompiledGraph | None = None,
) -> RoutingSnapshot:
    revision = tree_revision_of(tree) if tree is not None else ""
    if tree is not None and tree.tree_revision != revision:
        tree = replace(tree, tree_revision=revision)
    backend_map = MappingProxyType({
        model_id: _snapshot_backend(backend)
        for model_id, backend in backends.items()})
    period_tuple = tuple(time_periods)
    capability_map = MappingProxyType(dict(capabilities))
    document = {
        "tree_id": tree.id if tree is not None else None,
        "tree": tree_behavior_dict(tree) if tree is not None else None,
        "tree_revision": revision,
        "backends": _backend_document(backend_map),
        "time_periods": [period.to_dict() for period in period_tuple],
        "jev": jev.behavior_dict() if jev is not None else None,
        "jev_window": {
            "context_tokens": jev_context_tokens,
            "input_tokens": jev_input_tokens,
        },
        "capabilities": dict(sorted(capability_map.items())),
    }
    content = canonical_json(document)
    snapshot_revision = hashlib.sha256(content.encode("utf-8")).hexdigest()
    return RoutingSnapshot(
        tree=tree,
        backends=backend_map,
        time_periods=period_tuple,
        jev=jev,
        capabilities=capability_map,
        tree_revision=revision,
        snapshot_revision=snapshot_revision,
        content=content,
        jev_input_tokens=jev_input_tokens,
        jev_context_tokens=jev_context_tokens,
        compiled=compiled,
    )


@dataclass(frozen=True)
class RouteSetSelection:
    """一次按 root 选图的结果：``reason`` 为 ``token`` / ``default``。"""

    snapshot: RoutingSnapshot
    reason: str


@dataclass(frozen=True)
class RoutingSnapshotSet:
    """不可变发布单元：所有启用图的快照 + 默认图/root 索引。

    ``snapshots`` / ``root_tree_ids`` 用 ``MappingProxyType`` 固定；
    ``content`` 只含非密钥版本信息（默认图 id、排序后的 root 映射、每图
    ``snapshot_revision``），``snapshot_revision`` 是它的 sha256。
    """

    snapshots: Mapping[str, RoutingSnapshot]
    default_tree_id: str | None
    root_tree_ids: Mapping[int, str]
    snapshot_revision: str
    content: str
    fingerprint: str

    @property
    def default_snapshot(self) -> RoutingSnapshot | None:
        """默认启用图的快照；零启用图返回 ``None``。"""
        return self.snapshots.get(self.default_tree_id) if self.default_tree_id else None

    def select(self, root_token_id: int | None = None) -> RouteSetSelection:
        """按 root 选图：精确命中绑定图，否则回退默认图。

        外围已把 ``parent_token_id || token_id`` 解析成 root（spec §5.1），
        内核只按收到的 id 精确匹配。未绑定 root 回退默认图；``None`` 表示
        请求没有可信令牌头。零启用图抛 ``NoActiveTreeError``；有启用图但
        缺默认图（不变量损坏）抛 ``NoDefaultTreeError``。
        """
        if not self.snapshots:
            raise NoActiveTreeError('no routing tree is enabled')
        tree_id = (self.root_tree_ids.get(root_token_id)
                   if root_token_id is not None else None)
        if tree_id is not None:
            return RouteSetSelection(self.snapshots[tree_id], 'token')
        if self.default_tree_id is None:
            raise NoDefaultTreeError('no default routing tree is enabled')
        return RouteSetSelection(self.snapshots[self.default_tree_id], 'default')


def assemble_snapshot_set(
        snapshots: Iterable[RoutingSnapshot], fingerprint: str) -> RoutingSnapshotSet:
    """把各启用图快照装配成不可变路由集（集合不变量在装配点校验）。

    路由集成员必须都带树且都是**启用**图：空 Auto 快照与停用草稿都不属于
    路由集（``select()`` 只会选启用图，混入停用图会让它被当作可服务图）。
    ``RouteSetInvariantError`` 由调用方决定如何呈现：控制层的加载/发布边界
    会把它转成存储错误。
    """
    ordered = list(snapshots)
    if any(item.tree is None for item in ordered):
        raise ValueError('routing snapshot set requires snapshots with a tree')
    disabled = sorted(item.tree.id for item in ordered if not item.tree.enabled)
    if disabled:
        raise ValueError(
            'routing snapshot set requires enabled graphs only: '
            + ', '.join(disabled))
    ordered.sort(key=lambda item: item.tree.id)
    default_id, mapping = route_set_indices([item.tree for item in ordered])
    root_tree_ids = dict(sorted(mapping.items()))
    document = {
        'default_tree_id': default_id,
        'root_tree_ids': root_tree_ids,
        'snapshots': {item.tree_id: item.snapshot_revision for item in ordered},
    }
    content = canonical_json(document)
    revision = hashlib.sha256(content.encode('utf-8')).hexdigest()
    return RoutingSnapshotSet(
        snapshots=MappingProxyType({item.tree_id: item for item in ordered}),
        default_tree_id=default_id,
        root_tree_ids=MappingProxyType(root_tree_ids),
        snapshot_revision=revision,
        content=content,
        fingerprint=fingerprint,
    )
