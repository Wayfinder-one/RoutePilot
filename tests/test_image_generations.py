from __future__ import annotations

import json
from types import SimpleNamespace

import httpx
import pytest
from fastapi.testclient import TestClient

from router.api.app import create_app
from router.config import Settings
from router.upstream.breaker import CircuitBreaker
from router.upstream.catalog import Backend, InvalidUpstreamModel
from router.upstream.execution import (
    ExecutionCatalogMismatch,
    backend_for_decision,
)
from router.upstream.proxy import (
    UpstreamProxy,
    prepare_image_upstream_request,
)
from router.upstream.runtime_keys import runtime_model_key, tree_scope
from router.store.db import connect
from tests.decision_fixtures import async_test, decision_payload
from tests.routing_fixtures import (
    DEFAULT_PROVIDER_BASE_URL,
    default_graph_dir,
    install_graph,
    recording_core_app,
    seed_execution_catalog,
    split_app,
    test_settings,
    tree_dict,
)

PROVIDERS = ({
    "name": "local",
    "base_url": DEFAULT_PROVIDER_BASE_URL,
    "key_env": "",
    "reasoning_format": "openai",
},)
ROOT_KEY = "root-image-key"
CHILD_KEY = "child-image-key"
#: 公开 /v1 图片入口的 SQLite Provider 凭据（开源保留，spec §4.3.2）：上游只能
#: 得到它，得不到调用方 Authorization，也得不到内部 X-RoutePilot-Authorization。
PUBLIC_SQLITE_KEY = "public-image-sqlite-key"
AUTHORIZATION = f"Bearer {ROOT_KEY}"
CHANNEL_AUTHORIZATION = "Bearer channel-own-key"
USER_HEADER = "X-RoutePilot-Authorization"
PROMPT = "帮我画一张戴帽子的橘猫"
IMAGE_URL = "https://images.test/generated.png"


def image_decision(**overrides):
    payload = decision_payload(
        model="qwen-image-3.0",
        logical_model="image",
        provider={
            "name": "local",
            "base_url": DEFAULT_PROVIDER_BASE_URL,
            "reasoning_format": "openai",
        },
    )
    payload.update(overrides)
    return payload


def test_image_backend_uses_explicit_path_and_chat_default_is_unchanged():
    image = backend_for_decision(
        image_decision(), PROVIDERS, AUTHORIZATION,
        upstream_path="/images/generations",
    )
    chat = backend_for_decision(image_decision(), PROVIDERS, AUTHORIZATION)
    assert image.url == DEFAULT_PROVIDER_BASE_URL + "/images/generations"
    assert chat.url == DEFAULT_PROVIDER_BASE_URL + "/chat/completions"
    assert image.headers == {"Authorization": AUTHORIZATION}
    assert image.upstream_name == "qwen-image-3.0"


def test_image_backend_still_rejects_catalog_mismatch():
    payload = image_decision(provider={
        "name": "local",
        "base_url": "http://different.test/v1",
        "reasoning_format": "openai",
    })
    with pytest.raises(ExecutionCatalogMismatch):
        backend_for_decision(
            payload, PROVIDERS, AUTHORIZATION,
            upstream_path="/images/generations",
        )


def test_prepare_image_request_rewrites_only_model_and_preserves_falsey_values():
    backend = Backend(
        url=DEFAULT_PROVIDER_BASE_URL + "/images/generations",
        headers={},
        upstream_name="qwen-image-3.0",
        reasoning={"declared": True, "supported": True},
    )
    body = {
        "model": "auto",
        "prompt": PROMPT,
        "size": "1024x1024",
        "n": 0,
        "watermark": False,
        "reasoning_effort": "client-value",
        "vendor_extension": {"keep": 0},
    }
    original = dict(body)
    rewritten, warning = prepare_image_upstream_request(body, backend, "high")
    assert rewritten == {
        **original,
        "model": "qwen-image-3.0",
    }
    assert warning is None
    assert body == original


@pytest.mark.parametrize("model", ["auto", " AUTO ", "", "  "])
def test_prepare_image_request_rejects_invalid_model_without_mutation(model):
    backend = Backend(
        url=DEFAULT_PROVIDER_BASE_URL + "/images/generations",
        headers={},
        upstream_name=model,
    )
    body = {"model": "auto", "prompt": PROMPT}
    with pytest.raises(InvalidUpstreamModel):
        prepare_image_upstream_request(body, backend, None)
    assert body == {"model": "auto", "prompt": PROMPT}


def test_image_timeout_setting_defaults_and_reads_environment(monkeypatch):
    monkeypatch.delenv("ROUTER_IMAGE_UPSTREAM_TIMEOUT_SECONDS", raising=False)
    assert Settings.from_env().image_upstream_timeout_seconds == 300.0
    monkeypatch.setenv("ROUTER_IMAGE_UPSTREAM_TIMEOUT_SECONDS", "12.5")
    assert Settings.from_env().image_upstream_timeout_seconds == 12.5


@pytest.mark.parametrize("value", ["0", "-1", "3601", "nan", "inf", "bad"])
def test_image_timeout_setting_rejects_invalid_environment(monkeypatch, value):
    monkeypatch.setenv("ROUTER_IMAGE_UPSTREAM_TIMEOUT_SECONDS", value)
    with pytest.raises(ValueError):
        Settings.from_env()


@async_test
async def test_proxy_send_applies_per_request_timeout():
    seen = {}

    def handler(request):
        seen["timeout"] = request.extensions.get("timeout")
        return httpx.Response(200, json={"created": 1, "data": []})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        proxy = UpstreamProxy(client, CircuitBreaker())
        result = await proxy.send(
            backend=Backend(
                url="http://upstream.test/v1/images/generations",
                headers={}, upstream_name="qwen-image-3.0"),
            body={"model": "qwen-image-3.0", "prompt": PROMPT},
            headers={}, breaker_key="image",
            timeout_seconds=12.5,
        )
    assert result.status_code == 200
    assert seen["timeout"]["read"] == 12.5


@async_test
async def test_proxy_send_timeout_maps_to_502_and_records_breaker_failure():
    def handler(request):
        raise httpx.ReadTimeout("image upstream is slow", request=request)

    breaker = CircuitBreaker(threshold=1)
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        proxy = UpstreamProxy(client, breaker)
        result = await proxy.send(
            backend=Backend(
                url="http://upstream.test/v1/images/generations",
                headers={}, upstream_name="qwen-image-3.0"),
            body={"model": "qwen-image-3.0", "prompt": PROMPT},
            headers={}, breaker_key="image-timeout",
            timeout_seconds=1.0,
        )
    assert result.status_code == 502
    assert result.content == {"error": {"message": "upstream_error"}}
    assert breaker.is_open("image-timeout") is True


def direct_image_document():
    root = {
        "id": "root", "type": "graph",
        "nodes": [
            {"id": "start", "type": "start"},
            {"id": "t-image", "type": "target", "priority": 200,
             "models": [{"model": "image", "reasoning": None}]},
        ],
        "edges": [{
            "id": "e-start-image", "source": "start", "source_port": "out",
            "target": "t-image", "target_port": "in_1", "condition": None,
        }],
        "error_fallback": "t-image",
    }
    document = tree_dict(
        "main", root=root, enabled=True, default=True, root_token_id=5)
    document["backends"]["models"][0]["upstream"] = "qwen-image-3.0"
    return document


def token_factory_responder(request):
    path = request.url.path
    if path == "/api/v1/api-gateway/token/":
        return httpx.Response(200, json={"data": {
            "items": [{
                "id": 5, "name": "root-image", "status": 1,
                "expired_time": -1, "parent_id": 0, "token_type": 0,
                "sub_tokens": [{
                    "id": 7, "name": "child-image", "status": 1,
                    "expired_time": -1, "parent_id": 5, "token_type": 4,
                }],
            }],
            "total": 1,
        }})
    if path.endswith("/api/v1/api-gateway/token/5/key"):
        return httpx.Response(200, json={"data": {"key": ROOT_KEY}})
    if path.endswith("/api/v1/api-gateway/token/7/key"):
        return httpx.Response(200, json={"data": {"key": CHILD_KEY}})
    return httpx.Response(404, json={"message": "not found"})


def image_stack(tmp_path, *, token_factory=False, upstream_handler=None,
                kernel_handler=None, document=None):
    config_path = tmp_path / "core.json"
    config_path.write_text(json.dumps({"providers": list(PROVIDERS)}), encoding="utf-8")
    overrides = {"token_factory_base_url": "", "token_factory_admin_token": ""}
    if token_factory:
        overrides = {
            "token_factory_base_url": "http://tf.test",
            "token_factory_admin_token": "admin-secret",
        }
    settings = test_settings(
        tmp_path, config_path=str(config_path), **overrides)
    graph_dir = default_graph_dir(tmp_path)

    def forbidden_kernel_call(request):
        raise AssertionError(
            f"unexpected kernel external call: {request.method} {request.url}")

    kernel, sink = recording_core_app(
        graph_dir=graph_dir,
        transport=httpx.MockTransport(kernel_handler or forbidden_kernel_call),
    )
    install_graph(kernel, document or direct_image_document())
    calls = []

    def transport_handler(request):
        if token_factory and request.url.host == "tf.test":
            return token_factory_responder(request)
        body = json.loads(request.content) if request.content else {}
        calls.append({
            "url": str(request.url),
            "body": body,
            "authorization": request.headers.get("authorization"),
            "routepilot_authorization": request.headers.get(
                "x-routepilot-authorization"),
        })
        if upstream_handler is not None:
            return upstream_handler(request)
        return httpx.Response(200, json={
            "created": 1760000000,
            "data": [{"url": IMAGE_URL}],
        })

    app = split_app(
        settings=settings,
        kernel=kernel,
        transport=httpx.MockTransport(transport_handler),
        graph_dir=graph_dir,
        wrap_token_factory=False,
    )
    # 开源保留（spec §4.3.2）：公开 /v1 图片入口的执行目录是外围 SQLite。把所装
    # 图文档运行配置里的 provider/base_url 与逻辑模型种进去，公开入口的
    # sqlite_backend_for_decision（upstream_path=/images/generations）才能解析；
    # 内部可信入口仍读 core.json + X-RoutePilot-Authorization。
    doc = document or direct_image_document()
    runtime_backends = doc["backends"]
    provider_row = runtime_backends["providers"][0]
    conn = connect(settings.db_path)
    try:
        seed_execution_catalog(
            conn, provider=provider_row["name"],
            base_url=provider_row["base_url"], key=PUBLIC_SQLITE_KEY,
            models=[(item["id"], item["upstream"], "{}")
                    for item in runtime_backends["models"]])
    finally:
        conn.close()
    return SimpleNamespace(app=app, sink=sink, calls=calls)


@pytest.mark.parametrize("response_data", [
    [{"url": IMAGE_URL}],
    [{"b64_json": "aGVsbG8="}],
])
def test_public_image_generation_routes_prompt_and_preserves_response(
        tmp_path, response_data):
    def upstream_handler(request):
        return httpx.Response(200, json={
            "created": 1760000000,
            "data": response_data,
        })

    stack = image_stack(tmp_path, upstream_handler=upstream_handler)
    decision_dtos = []
    original_decide = stack.app.state.core.decide

    async def recording_decide(text, requested_model, *, request_facts, **kwargs):
        decision_dtos.append((text, requested_model, request_facts))
        return await original_decide(
            text, requested_model, request_facts=request_facts, **kwargs)

    stack.app.state.core.decide = recording_decide
    request_body = {
        "model": "auto",
        "prompt": PROMPT,
        "size": "1024x1024",
        "n": 0,
        "watermark": False,
        "vendor_extension": {"keep": 0},
    }
    with TestClient(stack.app) as client:
        response = client.post(
            "/v1/images/generations",
            headers={
                "Authorization": AUTHORIZATION,
                # 伪造的内部头：公开入口绝不把它当凭据（spec §6.3 两通道不回退）。
                "X-RoutePilot-Authorization": f"Bearer forged-{ROOT_KEY}",
                "X-SR-Session-Id": "image-session",
            },
            json=request_body,
        )
    assert response.status_code == 200, response.text
    assert response.json()["data"] == response_data
    assert response.headers["x-sr-model"] == "qwen-image-3.0"
    assert response.headers["x-sr-selection"] == "target"
    assert response.headers["x-sr-tree-id"] == "main"
    assert response.headers["x-sr-graph-selection"] == "default"
    # 跨内核边界只有 image prompt + requested_model + 中性事实：没有 messages、
    # 没有 model 键，prompt 逐字节不变。
    assert decision_dtos == [
        (PROMPT, "auto", {"has_tool_history": False})]
    assert len(stack.calls) == 1
    sent = stack.calls[0]
    assert sent["url"] == DEFAULT_PROVIDER_BASE_URL + "/images/generations"
    # 公开图片入口的上游凭据只来自 SQLite Provider 目录：调用方 Authorization 与
    # 伪造的内部头都被忽略（开源保留，spec §4.3.2/§6.3）。
    assert sent["authorization"] == f"Bearer {PUBLIC_SQLITE_KEY}"
    assert sent["routepilot_authorization"] is None
    assert ROOT_KEY not in json.dumps(sent)
    assert f"forged-{ROOT_KEY}" not in json.dumps(sent)
    assert sent["body"] == {**request_body, "model": "qwen-image-3.0"}
    assert len(stack.sink.events) == 1
    event = stack.sink.events[0]
    assert event["request"]["analysis_input"] == PROMPT
    assert event["request"]["requested_model"] == "auto"
    assert event["request"]["token_id"] is None
    assert event["request"]["session_hash"] is not None
    serialized_event = json.dumps(event)
    assert IMAGE_URL not in serialized_event
    assert "aGVsbG8=" not in serialized_event
    assert ROOT_KEY not in serialized_event


@pytest.mark.parametrize("body,message", [
    ([], "body_must_be_object"),
    ({"model": "auto"}, "prompt_required"),
    ({"prompt": None}, "prompt_required"),
    ({"prompt": 7}, "prompt_required"),
    ({"prompt": " \n\t "}, "prompt_required"),
    ({"prompt": PROMPT, "stream": True}, "image_stream_not_supported"),
    ({"prompt": PROMPT, "stream": 1}, "image_stream_not_supported"),
    ({"prompt": PROMPT, "callback_url": ""}, "image_async_not_supported"),
    ({"prompt": PROMPT, "callback_url": "https://callback.test"},
     "image_async_not_supported"),
])
def test_public_image_validation_rejects_before_decision(tmp_path, body, message):
    stack = image_stack(tmp_path)
    with TestClient(stack.app) as client:
        response = client.post("/v1/images/generations", json=body)
    assert response.status_code == 400
    assert response.json() == {"error": {"message": message}}
    assert stack.calls == []
    assert stack.sink.events == []


def test_public_image_rejects_invalid_json(tmp_path):
    stack = image_stack(tmp_path)
    with TestClient(stack.app) as client:
        response = client.post("/v1/images/generations", content=b"{not-json")
    assert response.status_code == 400
    assert response.json() == {"error": {"message": "invalid_json"}}
    assert stack.calls == []
    assert stack.sink.events == []


def test_internal_image_resolves_main_key_and_restores_only_user_credential(tmp_path):
    stack = image_stack(tmp_path, token_factory=True)
    with TestClient(stack.app) as client:
        response = client.post(
            "/internal/v1/images/generations",
            headers={
                USER_HEADER: AUTHORIZATION,
                "Authorization": CHANNEL_AUTHORIZATION,
            },
            json={"model": "auto", "prompt": PROMPT},
        )
    assert response.status_code == 200, response.text
    assert response.headers["x-sr-graph-selection"] == "token"
    assert len(stack.calls) == 1
    assert stack.calls[0]["authorization"] == AUTHORIZATION
    assert stack.calls[0]["routepilot_authorization"] is None
    event = stack.sink.events[0]
    assert event["request"]["token_id"] == 5
    assert event["request"]["token_name"] == "root-image"
    serialized = json.dumps(event).lower()
    assert ROOT_KEY.lower() not in serialized
    assert "authorization" not in serialized


def test_internal_image_resolves_child_key_to_parent_root(tmp_path):
    stack = image_stack(tmp_path, token_factory=True)
    with TestClient(stack.app) as client:
        response = client.post(
            "/internal/v1/images/generations",
            headers={USER_HEADER: f"Bearer {CHILD_KEY}"},
            json={"model": "auto", "prompt": PROMPT},
        )
    assert response.status_code == 200, response.text
    assert stack.calls[0]["authorization"] == f"Bearer {CHILD_KEY}"
    event = stack.sink.events[0]
    assert event["request"]["token_id"] == 5
    assert event["request"]["token_name"] == "root-image"


def test_internal_image_never_falls_back_to_channel_authorization(tmp_path):
    stack = image_stack(tmp_path, token_factory=True)
    with TestClient(stack.app) as client:
        response = client.post(
            "/internal/v1/images/generations",
            headers={"Authorization": CHANNEL_AUTHORIZATION},
            json={"model": "auto", "prompt": PROMPT},
        )
    assert response.status_code == 200, response.text
    assert stack.calls[0]["authorization"] is None
    assert stack.sink.events[0]["request"]["token_id"] is None


def test_internal_image_fails_closed_when_identity_backend_is_unconfigured(tmp_path):
    stack = image_stack(tmp_path, token_factory=False)
    with TestClient(stack.app) as client:
        response = client.post(
            "/internal/v1/images/generations",
            headers={USER_HEADER: AUTHORIZATION},
            json={"model": "auto", "prompt": PROMPT},
        )
    assert response.status_code == 503
    assert response.json() == {
        "error": {"message": "token_factory_not_configured"}}
    assert stack.calls == []
    assert stack.sink.events == []


def test_only_explicit_image_routes_are_mounted(tmp_path):
    stack = image_stack(tmp_path)
    with TestClient(stack.app) as client:
        assert client.get("/v1/images/generations").status_code == 405
        assert client.get("/internal/v1/images/generations").status_code == 405
        for path in (
            "/v1/images/edits",
            "/v1/images/variations",
            "/v1/videos",
            "/v1/responses",
        ):
            assert client.post(path, json={"model": "auto"}).status_code == 404
    assert stack.calls == []
    assert stack.sink.events == []


@pytest.mark.parametrize("header", [
    ("X-SR-Token-ID", "5"),
    ("X-SR-Parent-Token-ID", "5"),
    ("X-SR-Token-Name", "root-image"),
    ("X-SR-Department", "deprecated"),
])
def test_image_entries_reject_client_selection_headers(tmp_path, header):
    stack = image_stack(tmp_path)
    name, value = header
    with TestClient(stack.app) as client:
        for path in ("/v1/images/generations", "/internal/v1/images/generations"):
            response = client.post(
                path, headers={name: value},
                json={"model": "auto", "prompt": PROMPT})
            assert response.status_code == 400
            expected = ("department_removed" if name == "X-SR-Department"
                        else "token_header_not_allowed")
            assert response.json() == {"error": {"message": expected}}
    assert stack.calls == []
    assert stack.sink.events == []


def test_image_entries_enforce_body_and_session_limits(tmp_path):
    stack = image_stack(tmp_path)
    with TestClient(stack.app) as client:
        too_large = client.post(
            "/v1/images/generations",
            content=b"{}",
            headers={"Content-Length": str(10 * 1024 * 1024 + 1)},
        )
        bad_session = client.post(
            "/v1/images/generations",
            headers={"X-SR-Session-Id": "s" * 257},
            json={"model": "auto", "prompt": PROMPT},
        )
    assert too_large.status_code == 413
    assert too_large.json() == {"error": {"message": "request_too_large"}}
    assert bad_session.status_code == 400
    assert bad_session.json() == {"error": {"message": "invalid_session_id"}}
    assert stack.calls == []
    assert stack.sink.events == []


def test_image_breaker_redecides_before_execution(tmp_path):
    stack = image_stack(tmp_path)
    # 熔断用例的 stub 决策用逻辑模型 image-a/image-b：把它们种进公开执行目录
    # （SQLite），否则重决策选中的 image-b 无法被 sqlite_backend_for_decision 解析。
    conn = connect(stack.app.state.settings.db_path)
    try:
        seed_execution_catalog(
            conn, provider="local", base_url=DEFAULT_PROVIDER_BASE_URL,
            key=PUBLIC_SQLITE_KEY,
            models=[("image-a", "qwen-image-a", "{}"),
                    ("image-b", "qwen-image-b", "{}")])
    finally:
        conn.close()
    seen = []

    async def decide(text, requested_model, *, request_facts,
                     exclude_models=None, **kwargs):
        seen.append((list(exclude_models or []), request_facts))
        if len(seen) == 1:
            return image_decision(
                model="qwen-image-a", logical_model="image-a")
        return image_decision(
            model="qwen-image-b", logical_model="image-b")

    stack.app.state.core.decide = decide
    key = runtime_model_key(tree_scope("main"), "qwen-image-a")
    for _ in range(stack.app.state.breaker.threshold):
        stack.app.state.breaker.failure(key)
    with TestClient(stack.app) as client:
        response = client.post(
            "/v1/images/generations",
            json={"model": "auto", "prompt": PROMPT})
    assert response.status_code == 200, response.text
    assert response.headers["x-sr-model"] == "qwen-image-b"
    assert [item[0] for item in seen] == [[], ["image-a"]]
    # 图片请求没有工具历史：两次重决策携带同一份中性事实 dict。
    assert seen[0][1] == {"has_tool_history": False}
    assert seen[0][1] is seen[1][1]
    assert [call["body"]["model"] for call in stack.calls] == ["qwen-image-b"]


@pytest.mark.parametrize("override,message", [
    ({"model": "auto"}, "upstream_model_invalid"),
    ({"provider": {
        "name": "local", "base_url": "http://different.test/v1",
        "reasoning_format": "openai",
    }}, "execution_catalog_mismatch"),
])
def test_image_decision_execution_defenses_fail_before_upstream(
        tmp_path, override, message):
    stack = image_stack(tmp_path)

    async def decide(text, requested_model, **kwargs):
        return image_decision(**override)

    stack.app.state.core.decide = decide
    with TestClient(stack.app) as client:
        response = client.post(
            "/v1/images/generations",
            json={"model": "auto", "prompt": PROMPT})
    assert response.status_code == 503
    assert response.json() == {"error": {"message": message}}
    assert stack.calls == []


@pytest.mark.parametrize("status", [400, 500])
def test_image_upstream_status_is_never_retried(tmp_path, status):
    def upstream_handler(request):
        return httpx.Response(
            status, json={"error": {"message": f"upstream-{status}"}})

    stack = image_stack(tmp_path, upstream_handler=upstream_handler)
    with TestClient(stack.app) as client:
        response = client.post(
            "/v1/images/generations",
            json={"model": "auto", "prompt": PROMPT})
    assert response.status_code == (400 if status == 400 else 502)
    expected_message = "upstream-400" if status == 400 else "upstream_error"
    assert response.json() == {"error": {"message": expected_message}}
    assert len(stack.calls) == 1
    assert len(stack.sink.events) == 1


def test_image_transport_failure_is_not_retried(tmp_path):
    def upstream_handler(request):
        raise httpx.ReadTimeout("slow image", request=request)

    stack = image_stack(tmp_path, upstream_handler=upstream_handler)
    with TestClient(stack.app) as client:
        response = client.post(
            "/v1/images/generations",
            json={"model": "auto", "prompt": PROMPT})
    assert response.status_code == 502
    assert response.json() == {"error": {"message": "upstream_error"}}
    assert len(stack.calls) == 1
    assert len(stack.sink.events) == 1


def noul_image_document():
    root = {
        "id": "root", "type": "graph",
        "nodes": [
            {"id": "start", "type": "start"},
            {"id": "q-image", "type": "question", "question_type": "noul",
             "instructions": "是否文生图"},
            {"id": "t-image", "type": "target", "priority": 200,
             "models": [{"model": "image", "reasoning": None}]},
        ],
        "edges": [
            {"id": "e-start-q", "source": "start", "source_port": "out",
             "target": "q-image", "target_port": "in_1", "condition": None},
            {"id": "e-q-image", "source": "q-image", "source_port": "yes",
             "target": "t-image", "target_port": "in_1",
             "condition": {"op": "gt", "value": 0.5}},
        ],
        "error_fallback": "t-image",
    }
    document = tree_dict(
        "main", root=root, enabled=True, default=True, root_token_id=5)
    document["backends"]["models"][0]["upstream"] = "qwen-image-3.0"
    return document


def test_image_prompt_reaches_real_core_jev_client(tmp_path):
    jev_requests = []

    def kernel_handler(request):
        assert request.url.path == "/v1/systemone"
        jev_requests.append(json.loads(request.content))
        return httpx.Response(200, json={
            "answers": {"q-image": {"type": "noul", "noul": 0.989}},
            "usage": {"input_tokens": 10},
        })

    stack = image_stack(
        tmp_path,
        document=noul_image_document(),
        kernel_handler=kernel_handler,
    )
    with TestClient(stack.app) as client:
        response = client.post(
            "/v1/images/generations",
            json={"model": "auto", "prompt": PROMPT, "size": "1024x1024"})
    assert response.status_code == 200, response.text
    assert len(jev_requests) == 1
    assert PROMPT in jev_requests[0]["state"]
    assert list(jev_requests[0]["questions"]) == ["q-image"]
    assert stack.sink.events[0]["request"]["analysis_input"] == PROMPT
    assert stack.calls[0]["body"]["model"] == "qwen-image-3.0"
