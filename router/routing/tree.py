"""决策组 envelope（Sticky / RoutingTree）与 tree_* 序列化视图；图模型在 router.routing.graph.model。

``RoutingTree.description`` 是可选的展示元数据：进入存储/出参与
``document_sha256``，但不参与 ``tree_behavior_dict``（``tree_revision`` 不变）。
"""
from __future__ import annotations

import hashlib
from dataclasses import dataclass

from router.routing.codec import optional_text_field, reject_unknown_fields, text_field
from router.routing.graph.model import (
    GraphRoot,
    canvas_to_dict,
    canonical_json,
    graph_behavior_dict,
    graph_from_dict,
    graph_to_dict,
)
from router.routing.runtime import (
    RUNTIME_FIELDS,
    GraphRuntime,
    runtime_behavior_dict,
    runtime_from_dict,
    runtime_to_dict,
)

__all__ = [
    "RoutingTree",
    "Sticky",
    "tree_behavior_dict",
    "tree_from_dict",
    "tree_revision_of",
    "tree_storage_dict",
    "tree_to_dict",
]


@dataclass(frozen=True)
class Sticky:
    enabled: bool = False
    ttl_seconds: int = 1800


@dataclass(frozen=True)
class RoutingTree:
    id: str
    name: str
    enabled: bool
    root: GraphRoot
    runtime: GraphRuntime
    #: 展示元数据（决策组描述）：进入存储/出参与文档哈希，但不进入行为 revision。
    description: str = ""
    #: token-factory 主 KEY 绑定：外围把请求解析成 root 后按此精确选图。
    #: 0 = 未绑定，只对停用草稿合法（启用图由 route_set_indices 拒绝）。
    root_token_id: int = 0
    default: bool = False
    sticky: Sticky = Sticky()
    timezone: str = "Asia/Shanghai"
    tree_revision: str = ""
    updated_at: str = ""
    document_sha256: str = ""


def _root_token_id_from_dict(raw) -> int:
    """唯一的 root 绑定规范化入口：JSON 整数、0..2**31-1、缺失按 0。

    与主站画布前端的 ``normalizeRootTokenId`` 逐条对齐：前端本地结果必须与
    服务端回包一致，否则会制造假 dirty。
    """
    if raw is None:
        return 0
    if isinstance(raw, bool) or not isinstance(raw, int):
        raise ValueError("root_token_id must be an integer")
    if not 0 <= raw <= 2 ** 31 - 1:
        raise ValueError("root token id out of range")
    return raw


def _sticky_from_dict(raw) -> Sticky:
    if raw is None:
        return Sticky()
    if not isinstance(raw, dict):
        raise ValueError("sticky must be an object")
    reject_unknown_fields("sticky", raw, {"enabled", "ttl_seconds"})
    enabled = raw.get("enabled", False)
    ttl = raw.get("ttl_seconds", 1800)
    if not isinstance(enabled, bool):
        raise ValueError("sticky.enabled must be a boolean")
    if isinstance(ttl, bool) or not isinstance(ttl, int) or not 1 <= ttl <= 31536000:
        raise ValueError("sticky.ttl_seconds must be an integer in [1,31536000]")
    return Sticky(enabled, ttl)


def tree_from_dict(raw) -> RoutingTree:
    if not isinstance(raw, dict):
        raise ValueError("tree must be an object")
    reject_unknown_fields(
        "tree",
        raw,
        {"id", "name", "description", "enabled", "default", "root_token_id",
         "timezone", "sticky", "root", "canvas", "tree_revision", "updated_at",
         "document_sha256", *RUNTIME_FIELDS},
    )
    runtime_fields = set(raw) & RUNTIME_FIELDS
    if runtime_fields != RUNTIME_FIELDS:
        raise ValueError("runtime fields must appear together")
    enabled = raw.get("enabled", False)
    if not isinstance(enabled, bool):
        raise ValueError("enabled must be a boolean")
    default = raw.get("default", False)
    if not isinstance(default, bool):
        raise ValueError("default must be a boolean")
    if default and not enabled:
        raise ValueError("default graph must be enabled")
    return RoutingTree(
        id=text_field(raw.get("id"), "tree id"),
        name=optional_text_field(raw.get("name", ""), "tree name"),
        enabled=enabled,
        root=graph_from_dict(raw.get("root"), raw.get("canvas")),
        description=optional_text_field(raw.get("description", ""), "description"),
        root_token_id=_root_token_id_from_dict(raw.get("root_token_id")),
        default=default,
        sticky=_sticky_from_dict(raw.get("sticky")),
        timezone=text_field(raw.get("timezone", "Asia/Shanghai"), "timezone"),
        runtime=runtime_from_dict(raw),
        tree_revision=optional_text_field(raw.get("tree_revision", ""), "tree_revision"),
        updated_at=optional_text_field(raw.get("updated_at", ""), "updated_at"),
        document_sha256=optional_text_field(raw.get("document_sha256", ""), "document_sha256"),
    )


def tree_storage_dict(tree: RoutingTree) -> dict:
    document = {
        "id": tree.id,
        "name": tree.name,
        "description": tree.description,
        "enabled": tree.enabled,
        "default": tree.default,
        "root_token_id": tree.root_token_id,
        "timezone": tree.timezone,
        "sticky": {"enabled": tree.sticky.enabled, "ttl_seconds": tree.sticky.ttl_seconds},
        "root": graph_to_dict(tree.root),
    }
    canvas = canvas_to_dict(tree.root)
    if canvas:
        document["canvas"] = canvas
    document.update(runtime_to_dict(tree.runtime))
    return document


def tree_behavior_dict(tree: RoutingTree) -> dict:
    document = {
        "root_token_id": tree.root_token_id,
        "timezone": tree.timezone,
        "sticky": {"enabled": tree.sticky.enabled, "ttl_seconds": tree.sticky.ttl_seconds},
        "root": graph_behavior_dict(tree.root),
    }
    document.update(runtime_behavior_dict(tree.runtime))
    return document


def tree_to_dict(tree: RoutingTree) -> dict:
    return {
        **tree_storage_dict(tree),
        "tree_revision": tree.tree_revision,
        "updated_at": tree.updated_at,
        "document_sha256": tree.document_sha256,
    }


def tree_revision_of(tree: RoutingTree) -> str:
    payload = canonical_json(tree_behavior_dict(tree)).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()
