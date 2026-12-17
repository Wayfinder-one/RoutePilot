"""控制面启用校验：EnableContext 构造与图的启用级 Issue 列表（spec §5）。

所有管理路由与控制面服务统一使用本公开入口。校验器不做递归遍历，因此这里
只透传 Issue 列表（空列表 = 无问题）；由调用方决定如何呈现（API 422 / 服务层回滚）。

两个入口按生命周期分档：``tree_issues`` 是完整启用级校验（已启用图保存、启用、
导入等），``draft_issues`` 在此基础上只放宽 ``target_models_required``，服务
新建、复制与停用图普通保存（2026-12-07 草稿分阶段校验设计）。

启用校验的事实源只有一个：画布自身的运行配置（``tree.runtime``）。数据库目录
不参与启用判断；数据库与画布的差异只由检查提示（runtime_mismatch，后续单元）
报告，不改变校验/执行结果。
"""
from __future__ import annotations

from router.control.runtime import enable_context_for_runtime
from router.routing.graph.validate import Issue, validate_graph_for_enable
from router.routing.tree import RoutingTree


def tree_issues(tree: RoutingTree) -> list[Issue]:
    """启用级校验任意树（active/草稿/已存关闭树共此入口）。

    不需要数据库连接：启用上下文完全来自画布内嵌运行配置。
    """
    return validate_graph_for_enable(tree, enable_context_for_runtime(tree.runtime))


def draft_issues(tree: RoutingTree) -> list[Issue]:
    """新建、复制与停用图普通保存共用的草稿校验。

    停用草稿允许空 ``target.models``，因此只过滤
    ``target_models_required``；未知模型、时段、JEV、推理档位和其他结构/
    运行配置错误照旧。已启用图保存与启用使用完整 ``tree_issues``。
    """
    return [issue for issue in tree_issues(tree)
            if issue.code != "target_models_required"]
