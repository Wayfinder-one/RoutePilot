"""Peripheral execution data plane: kernel decision → peripheral upstream call.

Credential contract (design §3, 2026-12-01):

* RoutePilot performs **no user-request authentication**.  The peripheral only
  resolves the kernel decision's **provider** in the global JSON catalog
  (``app.state.catalog.providers``) and rewrites the real ``model`` id;
* the upstream request carries exactly the **inbound** ``Authorization`` value
  (``backend_for_decision(..., authorization)``), verbatim and unprefixed.  A
  request without one reaches the provider without a credential and the
  provider decides the answer;
* the retired shared Provider credential is never read: ``providers[].key_env``
  is still accepted for old documents but no longer resolved, and
  ``ROUTER_GATEWAY_API_KEY`` / the ``key_env`` environment variable is a decoy
  in these tests (a read would fail the header assertions);
* a catalog naming another provider / pointing at another ``base_url`` is a 503
  ``execution_catalog_mismatch`` with no upstream call and no substitute
  credential;
* the logical-model existence check is gone: the kernel enable validation
  (``unknown_model``) is the only owner, so a decision always finds its provider;
* the kernel itself performs no model-upstream call: the mock kernel transport
  in these tests fails the test if any ``/chat/completions`` request reaches it.
"""
from __future__ import annotations

import base64
import json

import httpx
import pytest
from fastapi.testclient import TestClient

from router.upstream.catalog import Backend, InvalidUpstreamModel
from router.upstream.execution import (
    ExecutionCatalogMismatch,
    backend_for_decision,
)
from router.upstream.proxy import prepare_upstream_request
from router.upstream.runtime_keys import runtime_model_key, tree_scope
from router.store.db import connect
from tests.decision_fixtures import decision_payload
from tests.routing_fixtures import (
    default_graph_dir,
    install_graph,
    recording_core_app,
    seed_execution_catalog,
    split_app,
    test_settings,
    tree_dict,
)

SECRET = "peripheral-secret"
KEY_ENV = "PERIPHERAL_API_KEY"
#: The user credential the trusted gateway forwards; it must reach the provider
#: byte for byte (no re-wrapping, no prefix normalization).
RAW_USER_KEY = "user-key-abc123"
AUTHORIZATION = f"Bearer {RAW_USER_KEY}"
#: token-factory auto 渠道把用户原值放进这个专用头，渠道 Authorization 不变。
USER_HEADER = "X-RoutePilot-Authorization"
CHANNEL_AUTHORIZATION = "Bearer channel-own-key"
#: token-factory master API stub: one top-level root KEY bound to the default
#: graph, plus one child KEY of it.
TF_BASE_URL = "http://tf.test"
ROOT_TOKEN_ID = 5
CHILD_TOKEN_ID = 7
CHILD_USER_KEY = "child-key-xyz"
PROVIDERS = (
    {"name": "local", "base_url": "http://upstream.test/v1",
     "key_env": KEY_ENV, "reasoning_format": "openai"},
)


@pytest.fixture(autouse=True)
def _peripheral_key(monkeypatch):
    """Decoy: the retired shared Provider Key is set but must never be read."""
    monkeypatch.setenv(KEY_ENV, SECRET)


def core_config(tmp_path, providers=PROVIDERS):
    """外围全局 JSON 目录：只有 providers 段（无密钥值，只有环境变量名）。"""
    path = tmp_path / "core.json"
    path.write_text(
        json.dumps({"providers": list(providers)}), encoding="utf-8")
    return path


def decision(overrides=None, logical_model="fast", model="real-fast"):
    provider = {"name": "local", "base_url": "http://upstream.test/v1",
                "reasoning_format": "openai"}
    payload = decision_payload(
        logical_model=logical_model, model=model, provider=provider)
    payload.update(overrides or {})
    return payload


# --------------------------------------------------------------------------- #
# backend_for_decision: JSON provider lookup + verbatim Authorization passthrough
# --------------------------------------------------------------------------- #
def test_auto_backend_uses_the_inbound_authorization_and_kernel_model():
    backend = backend_for_decision(decision(), PROVIDERS, AUTHORIZATION)
    assert backend.upstream_name == "real-fast"
    assert backend.url == "http://upstream.test/v1/chat/completions"
    assert backend.headers == {"Authorization": AUTHORIZATION}
    assert backend.provider == "local"


def test_unknown_logical_model_only_needs_the_provider():
    """逻辑模型存在性检查已删除：内核 enable 校验（unknown_model）唯一负责。"""
    backend = backend_for_decision(
        decision(logical_model="no-such-model"), PROVIDERS, AUTHORIZATION)
    assert backend.upstream_name == "real-fast"


@pytest.mark.parametrize("override", [
    # catalog provider name differs from the decision
    {"provider": {"name": "gateway", "base_url": "http://upstream.test/v1",
                  "reasoning_format": "openai"}},
    # catalog provider points at a different upstream than the decision
    {"provider": {"name": "local", "base_url": "http://different.test/v1",
                  "reasoning_format": "openai"}},
])
def test_auto_backend_rejects_catalog_mismatch(override):
    with pytest.raises(
            ExecutionCatalogMismatch, match="execution_catalog_mismatch"):
        backend_for_decision(decision(override), PROVIDERS, AUTHORIZATION)


def test_auto_backend_accepts_a_trailing_slash_on_the_decision_base_url():
    payload = decision({"provider": {
        "name": "local", "base_url": "http://upstream.test/v1/",
        "reasoning_format": "openai"}})
    assert backend_for_decision(
        payload, PROVIDERS, AUTHORIZATION).upstream_name == "real-fast"


def test_missing_authorization_sends_no_credential():
    """No inbound credential: the provider receives no Authorization at all."""
    assert backend_for_decision(decision(), PROVIDERS, "").headers == {}


def test_the_retired_provider_key_env_is_never_read(monkeypatch):
    """A populated ``key_env`` (and the shared gateway key) cannot substitute."""
    monkeypatch.setenv("ROUTER_GATEWAY_API_KEY", "shared-gateway-secret")
    backend = backend_for_decision(decision(), PROVIDERS, "")
    assert backend.headers == {}


@pytest.mark.parametrize("model", ["auto", " AUTO ", "Auto", "  ", "\t"])
def test_backend_for_decision_rejects_a_blank_or_auto_upstream(model):
    """A decision naming a blank/``auto`` upstream is never executed."""
    with pytest.raises(InvalidUpstreamModel):
        backend_for_decision(decision(model=model), PROVIDERS, AUTHORIZATION)


@pytest.mark.parametrize("model", ["auto", " AUTO ", "  "])
def test_invalid_upstream_decision_is_503_without_any_upstream_call(
        tmp_path, model):
    """Route-level defense: 503, no provider request, no rewritten body."""
    peripheral, _kernel, _sink, calls = _split(tmp_path, token_factory=True)
    payload = decision(model=model)

    async def decide(text, requested_model, **_kwargs):
        return payload

    peripheral.state.core.decide = decide
    with TestClient(peripheral) as client:
        response = client.post(
            "/internal/v1/chat/completions",
            headers={"Authorization": AUTHORIZATION},
            json={"model": "auto",
                  "messages": [{"role": "user", "content": "你好"}]})

    assert response.status_code == 503
    assert response.json() == {"error": {"message": "upstream_model_invalid"}}
    assert calls == []


def test_prepare_upstream_request_refuses_an_invalid_model_without_mutation():
    """The rewrite helper never writes a blank/``auto`` model back into the body."""
    backend = Backend(url="http://upstream.test/v1/chat/completions",
                      headers={}, upstream_name="auto")
    body = {"model": "fast", "messages": [{"role": "user", "content": "hi"}]}
    with pytest.raises(InvalidUpstreamModel):
        prepare_upstream_request(body, backend, None)
    assert body == {"model": "fast",
                    "messages": [{"role": "user", "content": "hi"}]}


def test_authorization_is_forwarded_verbatim_without_a_bearer_prefix():
    """The peripheral never normalizes: a raw key or odd case stays as sent."""
    for raw in ("sk-raw-key", "bearer lower-case", "  spaced  "):
        backend = backend_for_decision(decision(), PROVIDERS, raw)
        assert backend.headers == {"Authorization": raw}


# --------------------------------------------------------------------------- #
# Auto request end to end: real in-process kernel, mock peripheral upstream
# --------------------------------------------------------------------------- #
def direct_graph(model="fast"):
    return {
        "id": "root", "type": "graph",
        "nodes": [
            {"id": "start", "type": "start"},
            {"id": "target", "type": "target", "priority": 1,
             "models": [{"model": model, "reasoning": None}]},
        ],
        "edges": [{
            "id": "e-start-target", "source": "start", "source_port": "out",
            "target": "target", "target_port": "in_1", "condition": None,
        }],
        "error_fallback": "target",
    }


def make_upstream(record):
    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content) if request.content else {}
        record.append({
            "url": str(request.url),
            "authorization": request.headers.get("authorization"),
            "model": body.get("model"),
        })
        return httpx.Response(200, json={
            "id": "cmpl-test", "object": "chat.completion", "model": body.get("model"),
            "choices": [{"index": 0, "message": {
                "role": "assistant", "content": "ok"}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
        })
    return httpx.MockTransport(handler)


class _ForbiddenKernelTransport(httpx.AsyncBaseTransport):
    """Fails the test if the kernel performs any external (model upstream) call."""

    def __init__(self):
        self.requests = []

    async def handle_async_request(self, request):
        self.requests.append(str(request.url))
        raise AssertionError(
            f"kernel made an external request: {request.method} {request.url}")


def graph_document(model="fast", upstream="real-fast", root_token_id=5):
    """An enabled default graph whose logical model ``model`` maps to ``upstream``."""
    document = tree_dict("main", root=direct_graph(model),
                         enabled=True, default=True, root_token_id=root_token_id)
    document["backends"]["models"][0]["upstream"] = upstream
    return document


def token_factory_responder(request):
    """Minimal token-factory master API: catalog list + per-id key lookup."""
    if request.url.path.rstrip("/").endswith("/api/v1/api-gateway/token"):
        return httpx.Response(200, json={"data": {"items": [{
            "id": ROOT_TOKEN_ID, "name": "root-key", "status": 1,
            "expired_time": -1, "parent_id": 0, "token_type": 0,
            "sub_tokens": [{
                "id": CHILD_TOKEN_ID, "name": "child-key", "status": 1,
                "expired_time": -1, "parent_id": ROOT_TOKEN_ID,
                "token_type": 4}],
        }], "total": 1}})
    if request.url.path.endswith(
            f"/api/v1/api-gateway/token/{ROOT_TOKEN_ID}/key"):
        return httpx.Response(200, json={"data": {"key": RAW_USER_KEY}})
    if request.url.path.endswith(
            f"/api/v1/api-gateway/token/{CHILD_TOKEN_ID}/key"):
        return httpx.Response(200, json={"data": {"key": CHILD_USER_KEY}})
    return httpx.Response(404, json={"message": "not found"})


def _with_token_factory(transport):
    """Route ``tf.test`` to the stub and everything else to the upstream mock."""
    def handler(request):
        if request.url.host == "tf.test":
            return token_factory_responder(request)
        return transport.handler(request)
    return httpx.MockTransport(handler)


def _peripheral_settings(tmp_path, providers=PROVIDERS, *, token_factory=False):
    # 本文件自带 token-factory stub（``_with_token_factory``）：未开启时显式清空，
    # 避免继承测试默认配置把「未配置 → 503」用例变成「已配置」。
    overrides = {"token_factory_base_url": "", "token_factory_admin_token": ""}
    if token_factory:
        overrides = {"token_factory_base_url": TF_BASE_URL,
                     "token_factory_admin_token": "admin-secret"}
    return test_settings(
        tmp_path, config_path=str(core_config(tmp_path, providers)), **overrides)


def _split(tmp_path, *, upstream_calls=None, kernel_transport=None,
           providers=PROVIDERS, document=None, token_factory=False,
           upstream=None):
    settings = _peripheral_settings(tmp_path, providers,
                                    token_factory=token_factory)
    graph_dir = default_graph_dir(tmp_path)
    calls = upstream_calls if upstream_calls is not None else []
    kernel, sink = recording_core_app(
        graph_dir=graph_dir, transport=kernel_transport)
    install_graph(kernel, document if document is not None else graph_document())
    transport = upstream if upstream is not None else make_upstream(calls)
    if token_factory:
        transport = _with_token_factory(transport)
    peripheral = split_app(
        settings=settings, kernel=kernel, transport=transport,
        graph_dir=graph_dir,
        # transport 已按 host 路由到本文件自己的假 token-factory。
        wrap_token_factory=False)
    # 开源保留（spec §4.3.2）：公开 /v1 的执行目录是外围 SQLite。把所装图文档
    # 运行配置里的 provider/base_url 与逻辑模型种进这个目录，公开入口的
    # sqlite_backend_for_decision 才能解析；内部可信入口仍读 core.json。
    doc = document if document is not None else graph_document()
    runtime_backends = doc["backends"]
    provider_row = runtime_backends["providers"][0]
    conn = connect(settings.db_path)
    try:
        seed_execution_catalog(
            conn, provider=provider_row["name"],
            base_url=provider_row["base_url"], key=SECRET,
            models=[(item["id"], item["upstream"], "{}")
                    for item in runtime_backends["models"]])
    finally:
        conn.close()
    return peripheral, kernel, sink, calls


def test_auto_request_decides_in_kernel_and_executes_in_peripheral(tmp_path):
    kernel_transport = _ForbiddenKernelTransport()
    peripheral, kernel, sink, calls = _split(
        tmp_path, kernel_transport=kernel_transport)

    with TestClient(peripheral) as client:
        response = client.post(
            "/v1/chat/completions",
            # 公开入口即使带着调用方 Authorization 与伪造的内部头，上游也只能
            # 得到 SQLite Provider 凭据（spec §6.3：两通道绝不互回退）。
            headers={"Authorization": AUTHORIZATION,
                     "X-RoutePilot-Authorization": f"Bearer forged-{RAW_USER_KEY}"},
            json={
                "model": "ignored",
                "messages": [{"role": "user", "content": "你好"}],
            })

    assert response.status_code == 200, response.text
    assert response.json()["choices"][0]["message"]["content"] == "ok"
    # 外围确实调用了模型上游：内核决策的真实模型 + SQLite Provider 目录凭据。
    assert [call["model"] for call in calls] == ["real-fast"]
    assert calls[0]["authorization"] == f"Bearer {SECRET}"
    assert calls[0]["url"] == "http://upstream.test/v1/chat/completions"
    # 调用方 Authorization 与被伪造的内部头都到不了上游。
    assert RAW_USER_KEY not in json.dumps(calls)
    assert f"forged-{RAW_USER_KEY}" not in json.dumps(calls)
    # 内核从未调用模型上游（只做决策）。
    assert kernel_transport.requests == []
    # 决策事件由内核产生，响应头全部来自内核决策载荷。
    assert response.headers["x-sr-model"] == "real-fast"
    assert response.headers["x-sr-selection"] == "target"
    assert response.headers["x-sr-tree-id"] == "main"
    assert response.headers["x-sr-graph-selection"] == "default"
    assert len(sink.events) == 1
    assert sink.events[0]["decision"]["model"] == "fast"
    assert sink.events[0]["decision"]["upstream_model"] == "real-fast"
    # 边界契约：内核只收到 Console 提取的最新用户文本，事件里没有消息历史。
    assert sink.events[0]["request"]["analysis_input"] == "你好"
    assert "messages" not in sink.events[0]


def test_internal_entry_forwards_the_user_key_verbatim_without_a_service_token(
        tmp_path):
    """No shared internal token exists: the entry is always mounted and executes.

    The dedicated ``X-RoutePilot-Authorization`` value is the only credential:
    the provider receives it restored as a standard ``Authorization`` byte for
    byte, while the kernel and the decision event never see either form.
    """
    # 默认图绑定 root 5；token-factory 替身把原 KEY 解析到同一个 root，因此
    # 身份解析前后（Task 3）都选到这张默认图。
    peripheral, _kernel, sink, calls = _split(tmp_path, token_factory=True)

    with TestClient(peripheral) as client:
        response = client.post(
            "/internal/v1/chat/completions",
            headers={USER_HEADER: AUTHORIZATION},
            json={"model": "auto",
                  "messages": [{"role": "user", "content": "你好"}]})

    assert response.status_code == 200, response.text
    assert [call["model"] for call in calls] == ["real-fast"]
    assert calls[0]["authorization"] == AUTHORIZATION
    event = json.dumps(sink.events[0], ensure_ascii=False)
    assert "user-key-abc123" not in event
    assert "Authorization" not in event
    assert "authorization" not in event.lower()
    assert "RoutePilot" not in event


def test_internal_entry_without_authorization_calls_the_provider_without_one(
        tmp_path):
    """RoutePilot fabricates no credential: a keyless request stays keyless."""
    peripheral, _kernel, _sink, calls = _split(tmp_path, token_factory=True)

    with TestClient(peripheral) as client:
        response = client.post(
            "/internal/v1/chat/completions",
            json={"model": "auto",
                  "messages": [{"role": "user", "content": "你好"}]})

    assert response.status_code == 200, response.text
    assert [call["model"] for call in calls] == ["real-fast"]
    assert calls[0]["authorization"] is None


def test_internal_entry_resolves_a_main_key_to_its_bound_root(tmp_path):
    """The inbound KEY alone selects the graph: no trusted token header is sent."""
    peripheral, _kernel, sink, _calls = _split(tmp_path, token_factory=True)

    with TestClient(peripheral) as client:
        response = client.post(
            "/internal/v1/chat/completions",
            headers={USER_HEADER: AUTHORIZATION},
            json={"model": "auto",
                  "messages": [{"role": "user", "content": "你好"}]})

    assert response.status_code == 200, response.text
    event = sink.events[0]
    assert event["request"]["token_id"] == ROOT_TOKEN_ID
    assert event["request"]["token_name"] == "root-key"


def test_internal_entry_resolves_a_child_key_to_its_parent_root(tmp_path):
    peripheral, _kernel, sink, _calls = _split(tmp_path, token_factory=True)

    with TestClient(peripheral) as client:
        response = client.post(
            "/internal/v1/chat/completions",
            headers={USER_HEADER: f"Bearer {CHILD_USER_KEY}"},
            json={"model": "auto",
                  "messages": [{"role": "user", "content": "你好"}]})

    assert response.status_code == 200, response.text
    event = sink.events[0]
    # 子 KEY 命中 → root 取 parent_id，展示名取 root 的名称。
    assert event["request"]["token_id"] == ROOT_TOKEN_ID
    assert event["request"]["token_name"] == "root-key"


def test_internal_entry_unbound_key_falls_back_to_the_default_graph(tmp_path):
    peripheral, _kernel, sink, _calls = _split(tmp_path, token_factory=True)

    with TestClient(peripheral) as client:
        response = client.post(
            "/internal/v1/chat/completions",
            headers={USER_HEADER: "Bearer sk-not-in-the-catalog"},
            json={"model": "auto",
                  "messages": [{"role": "user", "content": "你好"}]})

    assert response.status_code == 200, response.text
    assert sink.events[0]["request"]["token_id"] is None


@pytest.mark.parametrize("header", [
    ("X-SR-Token-ID", str(ROOT_TOKEN_ID)),
    ("X-SR-Parent-Token-ID", str(ROOT_TOKEN_ID)),
    ("X-SR-Token-Name", "root-key"),
])
def test_internal_entry_rejects_client_selection_headers(tmp_path, header):
    """选图头在内部入口也被拒绝：root 只能来自身份解析。"""
    peripheral, _kernel, _sink, _calls = _split(tmp_path, token_factory=True)
    name, value = header

    with TestClient(peripheral) as client:
        response = client.post(
            "/internal/v1/chat/completions",
            headers={USER_HEADER: AUTHORIZATION, name: value},
            json={"model": "auto",
                  "messages": [{"role": "user", "content": "你好"}]})

    assert response.status_code == 400
    assert response.json() == {"error": {"message": "token_header_not_allowed"}}


def test_the_custom_credential_header_never_leaks_to_provider_or_event(tmp_path):
    """The dedicated header is consumed in-process: restored, not forwarded."""
    seen = {"headers": {}}

    def upstream(request):
        seen["headers"] = {key.lower(): value for key, value in request.headers.items()}
        return httpx.Response(200, json={
            "id": "cmpl", "object": "chat.completion", "model": "real-fast",
            "choices": [{"index": 0, "message": {"role": "assistant",
                                                 "content": "ok"},
                         "finish_reason": "stop"}],
        })

    peripheral, _kernel, sink, _calls = _split(
        tmp_path, token_factory=True, upstream=httpx.MockTransport(upstream))

    with TestClient(peripheral) as client:
        response = client.post(
            "/internal/v1/chat/completions",
            headers={USER_HEADER: AUTHORIZATION},
            json={"model": "auto",
                  "messages": [{"role": "user", "content": "你好"}]})

    assert response.status_code == 200, response.text
    # 上游只收到恢复后的标准 Authorization，没有自定义头。
    assert seen["headers"]["authorization"] == AUTHORIZATION
    assert "x-routepilot-authorization" not in seen["headers"]
    # 决策事件里既没有凭据值，也没有自定义头名。
    event = json.dumps(sink.events[0], ensure_ascii=False).lower()
    assert "user-key-abc123" not in event
    assert "x-routepilot-authorization" not in event


def test_internal_entry_never_falls_back_to_the_channel_authorization(tmp_path):
    """渠道自己的 Authorization 绝不是用户凭据：不回退、不解析身份。"""
    peripheral, _kernel, sink, calls = _split(tmp_path, token_factory=True)

    with TestClient(peripheral) as client:
        response = client.post(
            "/internal/v1/chat/completions",
            headers={"Authorization": CHANNEL_AUTHORIZATION},
            json={"model": "auto",
                  "messages": [{"role": "user", "content": "你好"}]})

    assert response.status_code == 200, response.text
    assert sink.events[0]["request"]["token_id"] is None
    # 上游拿到的是空凭据（不是渠道 Authorization）。
    assert [call["authorization"] for call in calls] == [None]


def test_an_empty_credential_header_uses_the_default_graph(tmp_path):
    """自定义头存在但为空：没有身份，走默认图，不回退标准 Authorization。"""
    peripheral, _kernel, sink, _calls = _split(tmp_path, token_factory=True)

    with TestClient(peripheral) as client:
        response = client.post(
            "/internal/v1/chat/completions",
            headers={USER_HEADER: "", "Authorization": AUTHORIZATION},
            json={"model": "auto",
                  "messages": [{"role": "user", "content": "你好"}]})

    assert response.status_code == 200, response.text
    assert sink.events[0]["request"]["token_id"] is None


def test_internal_entry_fails_closed_when_token_factory_is_unconfigured(tmp_path):
    """Bound graph + unconfigured token-factory → 503, never the default graph."""
    peripheral, _kernel, _sink, calls = _split(tmp_path)

    with TestClient(peripheral) as client:
        response = client.post(
            "/internal/v1/chat/completions",
            headers={USER_HEADER: AUTHORIZATION},
            json={"model": "auto",
                  "messages": [{"role": "user", "content": "你好"}]})

    assert response.status_code == 503
    assert response.json() == {"error": {"message": "token_factory_not_configured"}}
    assert calls == []


def test_public_v1_never_resolves_the_identity(tmp_path):
    """Public /v1 keeps its contract: no identity resolution, default graph."""
    peripheral, _kernel, sink, _calls = _split(tmp_path, token_factory=True)

    with TestClient(peripheral) as client:
        response = client.post(
            "/v1/chat/completions",
            headers={"Authorization": AUTHORIZATION},
            json={"model": "auto",
                  "messages": [{"role": "user", "content": "你好"}]})

    assert response.status_code == 200, response.text
    assert sink.events[0]["request"]["token_id"] is None


# ── breaker candidate loop: exclude the open model and re-decide ─────────────

def _open_breaker(app, tree_id="main", upstream_model="real-fast"):
    """Open the process breaker for one **runtime** key (upstream model name)."""
    key = runtime_model_key(tree_scope(tree_id), upstream_model)
    for _ in range(app.state.breaker.threshold):
        app.state.breaker.failure(key)


def _stub_decide(peripheral, payloads, seen):
    async def decide(text, requested_model, *, exclude_models=None, **_kwargs):
        seen.append(list(exclude_models or []))
        return payloads[min(len(seen) - 1, len(payloads) - 1)]
    peripheral.state.core.decide = decide


def test_open_breaker_excludes_the_model_and_redecides(tmp_path):
    """A model open in this process is never executed twice in one request."""
    peripheral, _kernel, _sink, calls = _split(tmp_path, token_factory=True)
    seen: list[list[str]] = []
    _stub_decide(peripheral, [
        decision(logical_model="fast", model="real-fast"),
        decision(logical_model="strong", model="real-strong"),
    ], seen)
    _open_breaker(peripheral, upstream_model="real-fast")

    with TestClient(peripheral) as client:
        response = client.post(
            "/internal/v1/chat/completions",
            headers={"Authorization": AUTHORIZATION},
            json={"model": "auto",
                  "messages": [{"role": "user", "content": "你好"}]})

    assert response.status_code == 200, response.text
    # 第一次不带排除集合 → 命中已打开模型 → 带上排除集合重决策 → 执行 B。
    assert seen == [[], ["fast"]]
    assert [call["model"] for call in calls] == ["real-strong"]


def test_all_candidates_open_is_503_without_an_upstream_call(tmp_path):
    peripheral, _kernel, _sink, calls = _split(tmp_path, token_factory=True)
    seen: list[list[str]] = []
    _stub_decide(peripheral, [decision(logical_model="fast", model="real-fast")],
                 seen)
    _open_breaker(peripheral, upstream_model="real-fast")

    with TestClient(peripheral) as client:
        response = client.post(
            "/internal/v1/chat/completions",
            headers={"Authorization": AUTHORIZATION},
            json={"model": "auto",
                  "messages": [{"role": "user", "content": "你好"}]})

    assert response.status_code == 503
    assert response.json() == {"error": {"message": "no_available_backend"}}
    # 集合不再变化（Core 仍返回同一模型）时退出，不无限重试。
    assert seen == [[], ["fast"]]
    assert calls == []


def test_the_breaker_red_decision_cap_is_the_contract_value():
    """design §10.3.3 fixes the hard cap at 8 exclusions per request."""
    from router.api.routes_v1 import MAX_BREAKER_REDECISIONS

    assert MAX_BREAKER_REDECISIONS == 8


def test_redecision_loop_is_bounded_by_the_hard_cap(tmp_path):
    """A kernel that keeps returning fresh open models cannot loop forever."""
    peripheral, _kernel, _sink, calls = _split(tmp_path, token_factory=True)
    seen: list[list[str]] = []
    _stub_decide(peripheral, [
        decision(logical_model=f"m{index}", model=f"real-{index}")
        for index in range(10)
    ], seen)
    for index in range(10):
        _open_breaker(peripheral, upstream_model=f"real-{index}")

    with TestClient(peripheral) as client:
        response = client.post(
            "/internal/v1/chat/completions",
            headers={"Authorization": AUTHORIZATION},
            json={"model": "auto",
                  "messages": [{"role": "user", "content": "你好"}]})

    assert response.status_code == 503
    assert response.json() == {"error": {"message": "no_available_backend"}}
    assert len(seen) == 8
    assert len(seen[-1]) == 7
    assert calls == []


def test_kernel_no_available_backend_stops_the_red_decision_loop(tmp_path):
    from router.core_client import CoreDecisionError

    peripheral, _kernel, _sink, calls = _split(tmp_path, token_factory=True)
    seen: list[list[str]] = []

    async def decide(text, requested_model, *, exclude_models=None, **_kwargs):
        seen.append(list(exclude_models or []))
        raise CoreDecisionError(
            503, {"error": {"message": "no_available_backend"}})

    peripheral.state.core.decide = decide
    with TestClient(peripheral) as client:
        response = client.post(
            "/internal/v1/chat/completions",
            headers={"Authorization": AUTHORIZATION},
            json={"model": "auto",
                  "messages": [{"role": "user", "content": "你好"}]})

    assert response.status_code == 503
    assert response.json() == {"error": {"message": "no_available_backend"}}
    assert seen == [[]]
    assert calls == []


def test_execution_failure_does_not_trigger_a_red_decision(tmp_path):
    """The exclusion is decided before execution only: a 502 is not retried."""
    def failing_upstream(request):
        return httpx.Response(500, json={"error": "boom"})

    peripheral, _kernel, _sink, _calls = _split(
        tmp_path, token_factory=True,
        upstream=httpx.MockTransport(failing_upstream))
    seen: list[list[str]] = []
    _stub_decide(peripheral, [decision(logical_model="fast", model="real-fast")],
                 seen)

    with TestClient(peripheral) as client:
        response = client.post(
            "/internal/v1/chat/completions",
            headers={"Authorization": AUTHORIZATION},
            json={"model": "auto",
                  "messages": [{"role": "user", "content": "你好"}]})

    assert response.status_code == 502
    assert seen == [[]]


# ── SSE decision metadata chunk ─────────────────────────────────────────────

def _sse_stream(events):
    class _Body(httpx.AsyncByteStream):
        async def __aiter__(self):
            for event in events:
                yield event
    return _Body()


def _streaming_split(tmp_path, *, status=200, events=None):
    events = events or (
        b'data: {"choices":[{"delta":{"content":"hi"}}]}\n\n',
        b"data: [DONE]\n\n",
    )

    def handler(request):
        if status >= 400:
            return httpx.Response(status, json={"error": "boom"})
        return httpx.Response(
            200, headers={"content-type": "text/event-stream"},
            stream=_sse_stream(events))

    return _split(tmp_path, token_factory=True,
                  upstream=httpx.MockTransport(handler))


def _sse_lines(text):
    return [line for line in text.split("\n\n") if line.strip()]


def _decode_fingerprint(value):
    encoded = value[len("routepilot.v1."):]
    padded = encoded + "=" * (-len(encoded) % 4)
    return json.loads(base64.urlsafe_b64decode(padded))


def test_stream_starts_with_the_decision_metadata_chunk(tmp_path):
    """The first SSE frame is a legal OpenAI chunk carrying non-secret metadata.

    token-factory's streaming path drops Console response headers but keeps
    ``data:`` chunks, so the metadata must travel in the body.
    """
    peripheral, _kernel, _sink, _calls = _streaming_split(tmp_path)

    with TestClient(peripheral) as client:
        response = client.post(
            "/v1/chat/completions",
            headers={"Authorization": AUTHORIZATION},
            json={"model": "auto", "stream": True,
                  "messages": [{"role": "user", "content": "你好"}]})

    assert response.status_code == 200, response.text
    lines = _sse_lines(response.text)
    assert lines[0].startswith("data: ")
    chunk = json.loads(lines[0][len("data: "):])
    assert chunk["object"] == "chat.completion.chunk"
    assert chunk["choices"] == []
    assert chunk["model"] == "real-fast"
    assert chunk["id"].startswith("routepilot-")
    assert isinstance(chunk["created"], int)

    metadata = _decode_fingerprint(chunk["system_fingerprint"])
    assert set(metadata) == {
        "decision_id", "model", "logical_model", "tree_id", "tree_revision",
        "graph_selection", "selection_reason", "reasoning",
        "reasoning_warning",
    }
    assert metadata["decision_id"] == chunk["id"][len("routepilot-"):]
    assert metadata["model"] == "real-fast"
    assert metadata["logical_model"] == "fast"
    assert metadata["tree_id"] == "main"
    assert metadata["graph_selection"] == "default"

    # 后续上游 chunk 与 [DONE] 原样透传，元数据 chunk 只有一条。
    assert lines[1].startswith('data: {"choices"')
    assert lines[-1] == "data: [DONE]"
    assert sum("system_fingerprint" in line for line in lines) == 1
    # 凭据与请求文本都不进元数据。
    assert AUTHORIZATION not in response.text
    assert "user-key-abc123" not in response.text


@pytest.mark.parametrize("cancel_after", ["prefix", "first_upstream_chunk"])
def test_metadata_relay_closes_the_upstream_when_cancelled(cancel_after):
    """Both cancellation points must unwind the relay's ``finally``.

    The metadata prefix is yielded from inside ``_relay``'s ``try``, so closing
    the stream after the prefix (or after the first upstream chunk) still runs
    the single owner's cleanup: the upstream response is closed.  A wrapper
    generator around the relay would break the first case: its first
    ``__anext__`` returns the prefix **before** starting the inner generator,
    and closing the outer one never starts the inner, so the upstream response
    would leak.
    """
    import asyncio

    from router.upstream.breaker import CircuitBreaker
    from router.upstream.proxy import ProxyStream, UpstreamProxy

    closed: list[bool] = []

    class Body(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield b"data: first\n\n"

        async def aclose(self):
            closed.append(True)

    def handler(request):
        return httpx.Response(
            200, headers={"content-type": "text/event-stream"}, stream=Body())

    async def scenario():
        async with httpx.AsyncClient(
                transport=httpx.MockTransport(handler)) as client:
            proxy = UpstreamProxy(client, CircuitBreaker())
            streamed = await proxy.stream(
                backend=Backend(url="http://upstream.test/v1/chat/completions",
                                headers={}, upstream_name="real-fast"),
                body={}, headers={}, breaker_key="k",
                prefix=b"data: meta\n\n")
            assert isinstance(streamed, ProxyStream)
            assert await streamed.body.__anext__() == b"data: meta\n\n"
            if cancel_after == "first_upstream_chunk":
                assert await streamed.body.__anext__() == b"data: first\n\n"
            await streamed.body.aclose()

    asyncio.run(scenario())
    assert closed == [True]


def test_stream_upstream_error_does_not_inject_the_metadata_chunk(tmp_path):
    peripheral, _kernel, _sink, _calls = _streaming_split(tmp_path, status=400)

    with TestClient(peripheral) as client:
        response = client.post(
            "/v1/chat/completions",
            headers={"Authorization": AUTHORIZATION},
            json={"model": "auto", "stream": True,
                  "messages": [{"role": "user", "content": "你好"}]})

    assert response.status_code == 400
    assert "system_fingerprint" not in response.text


def test_non_streaming_response_has_no_metadata_chunk(tmp_path):
    peripheral, _kernel, _sink, _calls = _split(tmp_path, token_factory=True)

    with TestClient(peripheral) as client:
        response = client.post(
            "/v1/chat/completions",
            headers={"Authorization": AUTHORIZATION},
            json={"model": "auto",
                  "messages": [{"role": "user", "content": "你好"}]})

    assert response.status_code == 200, response.text
    assert "system_fingerprint" not in response.text
    assert response.json()["object"] == "chat.completion"


def test_public_v1_ignores_requested_model(tmp_path):
    """公开数据面永远走内核决策：请求里的 model 不可能覆盖 x-sr-model。"""
    peripheral, _kernel, _sink, calls = _split(tmp_path)

    with TestClient(peripheral) as client:
        response = client.post("/v1/chat/completions", json={
            "model": "some-fixed-model",  # 公开数据面永远走内核决策，忽略请求 model
            "messages": [{"role": "user", "content": "hi"}]})

    assert response.status_code == 200, response.text
    assert response.headers["x-sr-model"] == "real-fast"
    assert [call["model"] for call in calls] == ["real-fast"]


def test_auto_stream_completion_goes_through_the_peripheral_upstream(tmp_path):
    class SseBody(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield b'data: {"choices":[{"delta":{"content":"hi"}}]}\n\n'
            yield b"data: [DONE]\n\n"

    calls = []

    def handler(request):
        calls.append(json.loads(request.content)["model"])
        return httpx.Response(
            200, headers={"content-type": "text/event-stream"}, stream=SseBody())

    settings = _peripheral_settings(tmp_path)
    kernel, _sink = recording_core_app(graph_dir=default_graph_dir(tmp_path))
    install_graph(kernel, graph_document())
    peripheral = split_app(
        settings=settings, kernel=kernel, transport=httpx.MockTransport(handler),
        graph_dir=default_graph_dir(tmp_path))
    # 公开 /v1 的执行目录是 SQLite（开源保留）：种入图声明的 provider/逻辑模型。
    conn = connect(settings.db_path)
    try:
        seed_execution_catalog(
            conn, provider="local", base_url="http://upstream.test/v1",
            key=SECRET, models=[("fast", "real-fast", "{}")])
    finally:
        conn.close()

    with TestClient(peripheral) as client:
        response = client.post("/v1/chat/completions", json={
            "messages": [{"role": "user", "content": "流式"}], "stream": True,
        })

    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/event-stream")
    assert b"[DONE]" in response.content
    assert calls == ["real-fast"]
    assert response.headers["x-sr-model"] == "real-fast"


def test_auto_catalog_mismatch_is_503_without_any_upstream_call(tmp_path):
    # 公开入口的执行目录是 SQLite（开源保留，spec §4.3.2）：把目录 Provider 指向
    # 另一个上游，与内核决策的 provider.base_url 不一致 → 503。
    peripheral, _kernel, sink, calls = _split(tmp_path)
    conn = connect(peripheral.state.settings.db_path)
    try:
        seed_execution_catalog(
            conn, provider="local", base_url="http://other.test/v1",
            key=SECRET, models=[("fast", "real-fast", "{}")])
    finally:
        conn.close()

    with TestClient(peripheral) as client:
        response = client.post("/v1/chat/completions", json={
            "messages": [{"role": "user", "content": "目录不一致"}],
        })

    assert response.status_code == 503
    assert response.json() == {
        "error": {"message": "execution_catalog_mismatch"}}
    assert calls == []
    # 内核已完成决策并发出事件；不一致只影响外围执行。
    assert len(sink.events) == 1


def test_auto_without_a_provider_catalog_is_503(tmp_path):
    # SQLite 目录里没有决策的 provider/逻辑模型：找不到 → 503（公开入口只读 SQLite）。
    peripheral, _kernel, _sink, calls = _split(tmp_path)
    conn = connect(peripheral.state.settings.db_path)
    try:
        conn.execute("DELETE FROM models WHERE id = 'fast'")
        conn.execute("DELETE FROM providers WHERE name = 'local'")
        conn.commit()
    finally:
        conn.close()

    with TestClient(peripheral) as client:
        response = client.post("/v1/chat/completions", json={
            "messages": [{"role": "user", "content": "空目录"}],
        })

    assert response.status_code == 503
    assert response.json() == {
        "error": {"message": "execution_catalog_mismatch"}}
    assert calls == []


def test_kernel_decision_error_keeps_its_status_and_detail(tmp_path):
    """No current graph: the kernel's 503 ``no_active_tree`` reaches the client."""
    settings = _peripheral_settings(tmp_path)
    calls = []
    kernel, sink = recording_core_app(graph_dir=default_graph_dir(tmp_path))
    # No graph installed: the kernel rejects the decision before selection.
    peripheral = split_app(
        settings=settings, kernel=kernel, transport=make_upstream(calls),
        graph_dir=default_graph_dir(tmp_path))

    with TestClient(peripheral) as client:
        response = client.post("/v1/chat/completions", json={
            "messages": [{"role": "user", "content": "无图"}],
        })

    assert response.status_code == 503
    assert response.json() == {"error": {"message": "no_active_tree"}}
    assert calls == []
    assert sink.events == []


def unreachable_kernel_transport():
    async def handler(request):
        raise httpx.ConnectError("kernel down", request=request)

    return httpx.MockTransport(handler)


def test_unreachable_kernel_is_503_core_unavailable(tmp_path):
    settings = _peripheral_settings(tmp_path)
    calls = []
    peripheral = split_app(
        settings=settings, transport=make_upstream(calls),
        core_transport=unreachable_kernel_transport())
    with TestClient(peripheral) as client:
        response = client.post("/v1/chat/completions", json={
            "messages": [{"role": "user", "content": "内核不可达"}],
        })

    assert response.status_code == 503
    assert response.json() == {"error": {"message": "core_unavailable"}}
    assert calls == []


def test_peripheral_readyz_does_not_depend_on_the_kernel(tmp_path):
    settings = test_settings(tmp_path)

    async def handler(request):
        raise httpx.ConnectError("kernel down", request=request)

    peripheral = split_app(
        settings=settings, core_transport=httpx.MockTransport(handler))
    with TestClient(peripheral) as client:
        assert client.get("/healthz").json() == {"ok": True}
        ready = client.get("/readyz")
    assert ready.status_code == 200
    # 开源保留（spec §4.3）：外围就绪只反映 SQLite 已迁移，内核不可达不影响它。
    assert ready.json() == {"ready": True, "database": "ok"}
