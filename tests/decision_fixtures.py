"""Shared decision-event fixtures for the core/peripheral split tasks.

One real snapshot/record/event shape (no hand-rolled per-test variants) so the
kernel, the sink and the later peripheral log store all consume the same
contract.  ``async_test`` wraps coroutines with ``asyncio.run`` instead of
adding a pytest-asyncio dependency.
"""
import asyncio
import functools

from router.core_config import CoreSettings
from router.decision_events import build_decision_event
from router.routing.snapshot import build_snapshot
from router.routing.tree import tree_from_dict
from router.upstream.catalog import Backend
from tests.routing_fixtures import tree_dict


def async_test(function):
    @functools.wraps(function)
    def run(*args, **kwargs):
        return asyncio.run(function(*args, **kwargs))
    return run


def decision_snapshot():
    tree = tree_from_dict(tree_dict("main", enabled=True, default=True))
    backend = Backend(
        url="http://upstream.test/v1/chat/completions", headers={},
        upstream_name="real-fast", provider="local")
    return build_snapshot(
        tree=tree, backends={"fast": backend}, time_periods=[], jev=None,
        capabilities={"fast": "快速模型"})


def decision_record(event_id="e1", **overrides):
    value = {
        "id": event_id, "ts": "2026-11-25T10:00:00+08:00",
        # 记录内部键是 analysis_input（截断后的分析输入）；schema 5 的
        # build_decision_event() 原样写入 request.analysis_input。
        "analysis_input": "秘密请求文本", "model": "fast", "upstream_model": "real-fast",
        "target_id": "safe", "tree_id": "main", "tree_revision": "t" * 64,
        "graph_selection": "default", "selection_reason": "target",
        "fallback_reason": None, "sticky_hit": 0, "session_hash": "h" * 64,
        "policy_path": "start/safe", "reasoning": None,
        "reasoning_warning": None, "routing_ms": 15.0, "waves": 0,
        "trace": [{"event": "final", "kind": "target", "model": "fast"}],
        "answers": {}, "node_labels": {},
    }
    value.update(overrides)
    return value


def valid_event(id="e1"):
    return build_decision_event(
        decision_record(id), decision_snapshot(),
        token_id=None, token_name="", requested_model="auto",
        request_facts={"has_tool_history": False})


def decision_payload(**overrides):
    value = {
        "decision_id": "e1", "model": "real-fast", "logical_model": "fast",
        "provider": {"name": "local", "base_url": "http://upstream.test/v1",
                     "reasoning_format": "openai"},
        "reasoning": None, "reasoning_capability": None,
        "reasoning_warning": None,
        "tree_id": "main", "tree_revision": "t" * 64,
        "target_id": "safe", "selection_reason": "target",
        "graph_selection": "default",
    }
    value.update(overrides)
    return value


def core_settings(tmp_path, **overrides):
    """Kernel settings with the token-factory management plane configured.

    JEV credentials now come from ``jev-services.json`` → token-factory, so every
    kernel test needs both a base URL/admin token and a resolvable Key (see
    :func:`kernel_app`).
    """
    values = {
        "graph_dir": str(tmp_path / "graphs"),
        "token_factory_base_url": "http://token-factory.test",
        "token_factory_admin_token": "test-admin-token",
    }
    values.update(overrides)
    return CoreSettings(**values)


def kernel_app(tmp_path, *, transport=None, settings=None,
               token_factory_transport=None):
    """``create_core_app`` with a pre-seeded managed JEV catalog and TF mock.

    The default catalog row matches ``tree_dict()``'s default JEV service
    (``id="default"``), so every graph fixture resolves a credential without a
    bespoke network fixture.
    """
    from router.api.core_app import create_core_app
    from tests.routing_fixtures import token_factory_handler, write_managed_jev_catalog

    target = settings if settings is not None else core_settings(tmp_path)
    write_managed_jev_catalog(target.graph_dir)
    return create_core_app(
        target, transport=transport,
        token_factory_transport=(
            token_factory_transport if token_factory_transport is not None
            else token_factory_handler()))
