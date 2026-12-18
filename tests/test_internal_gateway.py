"""Internal decision boundary: no gateway token, no Authorization forwarding.

The ``X-SR-Gateway-Token`` era is over.  APISIX and the peripheral authenticate
the user *before* the decision sub-request; the kernel itself accepts no token,
reads no ``Authorization`` header, and therefore cannot leak the user key into
the decision event it emits.  The old internal chat forwarding is gone.
"""
import json

import httpx
import pytest
from fastapi.testclient import TestClient

from router.api.app import create_app
from router.api.core_app import create_core_app
from router.core_client import CoreDecisionError
from tests.decision_fixtures import kernel_app
from tests.routing_fixtures import test_settings
from tests.test_core_app import (
    RecordingSink,
    forbidden_http,
    publish_enabled_graph,
)


def kernel_client(tmp_path):
    app = kernel_app(
        tmp_path, transport=httpx.MockTransport(forbidden_http))
    sink = RecordingSink()
    app.state.decision_sink = sink
    publish_enabled_graph(app, "main", upstream="real-fast")
    return TestClient(app), sink


def peripheral_client(tmp_path):
    app = create_app(
        test_settings(tmp_path),
        transport=httpx.MockTransport(lambda request: httpx.Response(503)),
        core_transport=httpx.MockTransport(
            lambda request: httpx.Response(
                503, json={"error": {"message": "no_active_tree"}})),
    )
    return TestClient(app)


def _kernel_stub(request):
    """No bound enabled graph (empty tree list); every decision call fails 503."""
    if request.url.path == "/internal/v1/trees":
        return httpx.Response(200, json={"trees": []})
    return httpx.Response(503, json={"error": {"message": "no_active_tree"}})


def test_internal_decision_needs_no_gateway_token(tmp_path):
    client, sink = kernel_client(tmp_path)
    response = client.post("/internal/v1/route-decision",
        json={"text": "你好", "request_facts": {"has_tool_history": False}})
    assert response.status_code == 200
    assert response.json()["model"] == "real-fast"
    assert response.json()["logical_model"] == "fast"
    assert len(sink.events) == 1


def test_authorization_never_enters_the_decision_event(tmp_path):
    client, sink = kernel_client(tmp_path)
    response = client.post(
        "/internal/v1/route-decision",
        headers={"Authorization": "Bearer user-key-must-not-leak"},
        json={"text": "你好", "request_facts": {"has_tool_history": False}},
    )
    assert response.status_code == 200
    event = json.dumps(sink.events[0], ensure_ascii=False)
    assert "user-key-must-not-leak" not in event
    assert "Authorization" not in event
    assert "authorization" not in event.lower()


def test_internal_chat_is_mounted_without_any_service_token(tmp_path):
    """No shared service token exists any more: the entry is always mounted.

    It is not a 404 ("entry disabled") and not a 401 ("wrong token"): the
    request reaches the kernel decision boundary unauthenticated, exactly like
    the public data plane.  The network boundary, not a bearer check, is what
    protects it.
    """
    client = peripheral_client(tmp_path)
    response = client.post("/internal/v1/chat/completions", json={
        "model": "auto", "messages": [{"role": "user", "content": "你好"}],
    })
    assert response.status_code == 503
    assert response.json() == {"error": {"message": "no_active_tree"}}


SELECTION_HEADERS = (
    ("X-SR-Token-ID", "2"),
    ("X-SR-Parent-Token-ID", "2"),
    ("X-SR-Token-Name", "%E5%9B%BD%E7%BD%91"),
)


@pytest.mark.parametrize("header, value", SELECTION_HEADERS)
def test_internal_chat_rejects_every_client_selection_header(tmp_path, header, value):
    """root 只能来自身份解析：内部入口不再接受任何选图头（含本地开发路径）。"""
    client = peripheral_client(tmp_path)
    response = client.post(
        "/internal/v1/chat/completions",
        headers={header: value, "X-RoutePilot-Authorization": "Bearer user-key"},
        json={"model": "auto", "messages": [{"role": "user", "content": "你好"}]},
    )
    assert response.status_code == 400
    assert response.json() == {"error": {"message": "token_header_not_allowed"}}


def _identity_peripheral_client(tmp_path, *, tokens):
    """Peripheral with a token-factory stub: returns (client, catalog_calls)."""
    calls = {"catalog": 0}

    def handler(request):
        if request.url.host != "tf.test":
            return httpx.Response(503, json={"error": {"message": "no_active_tree"}})
        calls["catalog"] += 1
        return httpx.Response(200, json={"data": {
            "items": tokens, "total": len(tokens)}})

    settings = test_settings(
        tmp_path,
        token_factory_base_url="http://tf.test",
        token_factory_admin_token="admin-secret",
    )
    app = create_app(
        settings,
        transport=httpx.MockTransport(handler),
        core_transport=httpx.MockTransport(_kernel_stub),
    )
    return TestClient(app), calls


def test_internal_chat_never_falls_back_to_the_channel_authorization(tmp_path):
    """只有渠道自己的 Authorization：不回退、不解析身份、不调用 token-factory。

    内核图集为空（_kernel_stub 的 /trees 返回空列表），所以这里能同时证明
    「没有把渠道 Authorization 当用户凭据」与「入口照常挂载、走到内核」。
    """
    tokens = [{"id": 2, "name": "root-key", "status": 1, "expired_time": -1,
               "parent_id": 0, "token_type": 0}]
    client, calls = _identity_peripheral_client(tmp_path, tokens=tokens)
    response = client.post(
        "/internal/v1/chat/completions",
        headers={"Authorization": "Bearer channel-own-key"},
        json={"model": "auto", "messages": [{"role": "user", "content": "你好"}]},
    )
    assert response.status_code == 503
    assert response.json() == {"error": {"message": "no_active_tree"}}
    assert calls["catalog"] == 0


def test_retired_internal_service_token_setting_is_gone(tmp_path):
    """The retired field must not exist on Settings, so no code can read it."""
    from router.config import Settings

    assert not hasattr(Settings(), "internal_service_token")
    assert not hasattr(test_settings(tmp_path), "internal_service_token")


def test_public_v1_rejects_forged_token_header(tmp_path):
    """The public /v1 entry must keep refusing the selection key."""
    client = peripheral_client(tmp_path)
    response = client.post(
        "/v1/chat/completions",
        headers={"X-SR-Token-ID": "2"},
        json={"model": "auto", "messages": [{"role": "user", "content": "你好"}]})
    assert response.status_code == 400
    assert response.json() == {"error": {"message": "token_header_not_allowed"}}


def test_public_v1_rejects_retired_department_header(tmp_path):
    """Department is no longer a selection key: reject instead of silently defaulting."""
    client = peripheral_client(tmp_path)
    response = client.post(
        "/v1/chat/completions",
        headers={"X-SR-Department": "%E8%B4%A2%E5%8A%A1%E9%83%A8"},
        json={"model": "auto", "messages": [{"role": "user", "content": "你好"}]})
    assert response.status_code == 400
    assert response.json() == {"error": {"message": "department_removed"}}


@pytest.mark.parametrize("header, value", SELECTION_HEADERS)
def test_public_v1_rejects_every_client_selection_header(tmp_path, header, value):
    """公开 /v1 与内部入口同一约束：客户端永远不能指定 root。"""
    client = peripheral_client(tmp_path)
    response = client.post(
        "/v1/chat/completions",
        headers={header: value},
        json={"model": "auto", "messages": [{"role": "user", "content": "你好"}]},
    )
    assert response.status_code == 400
    assert response.json() == {"error": {"message": "token_header_not_allowed"}}
