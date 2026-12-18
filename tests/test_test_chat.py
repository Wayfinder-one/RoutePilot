"""Admin Test chat endpoint: Auto routing vs fixed direct model.

``POST /admin/test/chat/completions`` shares the real ``/v1/chat/completions``
executor.  Auto keeps the full routing path (graph + JEV + sticky); a fixed
model skips graph/JEV/sticky and resolves through the SQLite catalog
(``load_backends``) instead of the active canvas snapshot, but still uses the
LoadBalancer lease, the CircuitBreaker, the UpstreamProxy and the request log.

v7 契约（spec §4.3/§6）：部门选图已随 v4 路由模型退役——``x-sr-department``
在共享执行器里一律 400 ``department_removed``（与公开数据面完全一致，空值与
畸形编码同样拒绝）；固定模型直连完全跳过路由集选择与内核。管理端测试对话
需要登录会话（开源账号门，spec §4.3.4/§8）。
"""
import json
from urllib.parse import quote

import httpx
from fastapi.testclient import TestClient

from router.store.routing_trees import RoutingTreeRepo
from tests.routing_fixtures import (
    admin_session,
    default_graph_dir,
    kernel_state,
    split_app_for,
    test_settings,
)
from tests.test_app import (
    TryHandler,
    composed_try_app,
)


class _SseBody(httpx.AsyncByteStream):
    """Minimal async SSE body: a buffered ``httpx.Response`` cannot be re-streamed."""

    async def __aiter__(self):
        yield 'data: {"choices":[{"delta":{"content":"第一段"}}]}\n\n'.encode()
        yield 'data: {"choices":[{"delta":{"content":"第二段"}}]}\n\n'.encode()
        yield b'data: {"choices":[{"delta":{},"finish_reason":"stop"}]}\n\n'
        yield b"data: [DONE]\n\n"


def test_admin_auto_runs_graph_and_reports_selected_model(tmp_path):
    handler = TryHandler()
    app = composed_try_app(tmp_path, handler)
    with TestClient(app) as client:
        admin_session(client)
        response = client.post("/admin/test/chat/completions", json={
            "model": "auto",
            "messages": [{"role": "user", "content": "你好"}],
        })
    assert response.status_code == 200, response.text
    assert response.headers["x-sr-model"] == "qwen3-8b"
    assert response.headers["x-sr-selection"] == "target"
    assert handler.jev_paths == ["/v1/systemone"]


def test_admin_fixed_model_bypasses_jev_and_uses_selected_backend(tmp_path):
    handler = TryHandler()
    app = composed_try_app(tmp_path, handler)
    with TestClient(app) as client:
        admin_session(client)
        response = client.post("/admin/test/chat/completions", json={
            "model": "qwen3-32b",
            "messages": [{"role": "user", "content": "直接测试"}],
        })
    assert response.status_code == 200, response.text
    assert response.headers["x-sr-model"] == "qwen3-32b"
    assert response.headers["x-sr-selection"] == "direct"
    assert handler.jev_paths == []
    # 固定模型直连不经过内核：内核调度器没有任何 inflight 记录。
    assert kernel_state(app).balancer.inflight("qwen3-32b") == 0


def test_admin_fixed_model_preserves_multimodal_content(tmp_path):
    seen = []

    def handler(request):
        if request.url.host == "jev.test":
            return httpx.Response(200, json={"answers": {}})
        seen.append(json.loads(request.content))
        return httpx.Response(200, json={
            "choices": [{"message": {"role": "assistant", "content": "ok"}}],
        })

    app = composed_try_app(tmp_path, handler)
    content = [
        {"type": "text", "text": "查看图片"},
        {"type": "image_url", "image_url": {"url": "data:image/png;base64,iVBORw0KGgo="}},
    ]
    with TestClient(app) as client:
        admin_session(client)
        response = client.post("/admin/test/chat/completions", json={
            "model": "qwen3-32b", "messages": [{"role": "user", "content": content}],
        })
    assert response.status_code == 200
    assert seen[0]["model"] == "qwen3-32b"
    assert seen[0]["messages"][0]["content"] == content


def test_admin_fixed_model_open_breaker_is_503_without_upstream_call(tmp_path):
    """Open circuit for the fixed model: 503 and neither JEV nor upstream is hit."""
    calls = []

    def handler(request):
        calls.append(request.url.host)
        if request.url.host == "jev.test":
            return httpx.Response(200, json={"answers": {}})
        return httpx.Response(200, json={"choices": []})

    app = composed_try_app(tmp_path, handler)
    for _ in range(app.state.breaker.threshold):
        app.state.breaker.failure("qwen3-32b")
    with TestClient(app) as client:
        admin_session(client)
        response = client.post("/admin/test/chat/completions", json={
            "model": "qwen3-32b",
            "messages": [{"role": "user", "content": "直接测试"}],
        })
    assert response.status_code == 503, response.text
    assert response.json() == {"error": {"message": "no_available_backend"}}
    assert calls == []


def test_admin_fixed_model_keeps_no_decision_log(tmp_path):
    """Fixed-model admin chat is a peripheral catalog test: no decision event is
    emitted (the kernel is not called at all) and nothing enters the memory log."""
    app = composed_try_app(tmp_path, TryHandler())
    with TestClient(app) as client:
        admin_session(client)
        response = client.post("/admin/test/chat/completions", json={
            "model": "qwen3-32b",
            "messages": [{"role": "user", "content": "记录"}],
        })
        recent = client.get("/admin/requests/recent").json()["requests"]
        stats = client.get("/admin/requests/stats").json()
    assert response.status_code == 200, response.text
    assert recent == []
    assert stats["ring_size"] == 0


def test_admin_fixed_model_streams_sse_and_releases_lease(tmp_path):
    """stream=true reuses the proxy tail: SSE relay, direct headers, lease freed."""

    def handler(request):
        if request.url.host == "jev.test":
            return httpx.Response(200, json={"answers": {}})
        return httpx.Response(
            200, headers={"content-type": "text/event-stream"}, stream=_SseBody())

    app = composed_try_app(tmp_path, handler)
    with TestClient(app) as client:
        admin_session(client)
        response = client.post("/admin/test/chat/completions", json={
            "model": "qwen3-32b",
            "messages": [{"role": "user", "content": "流式"}],
            "stream": True,
        })
    assert response.status_code == 200, response.text
    assert response.headers["content-type"].startswith("text/event-stream")
    assert response.headers["x-sr-selection"] == "direct"
    assert response.headers["x-sr-model"] == "qwen3-32b"
    assert "第一段" in response.text
    assert "第二段" in response.text
    assert kernel_state(app).balancer.inflight("qwen3-32b") == 0


def test_admin_test_rejects_unknown_model(tmp_path):
    app = composed_try_app(tmp_path, TryHandler())
    with TestClient(app) as client:
        admin_session(client)
        response = client.post("/admin/test/chat/completions", json={
            "model": "missing", "messages": [{"role": "user", "content": "hi"}],
        })
    assert response.status_code == 404
    assert response.json() == {"error": {"message": "unknown_model"}}


def test_admin_fixed_model_works_without_an_active_snapshot(tmp_path):
    """固定模型直连是目录测试：画布文件损坏、路由集不可用也能工作。"""
    settings = test_settings(tmp_path)
    repo = RoutingTreeRepo(default_graph_dir(tmp_path))
    repo.initialize()
    # 启用文档损坏：启动路由集构造失败，内核 publisher 从未发布快照。
    (repo.graphs / "main.json").write_bytes(b"{broken")
    seen = []

    def handler(request):
        seen.append(request)
        return httpx.Response(200, json={
            "choices": [{"message": {"role": "assistant", "content": "ok"}}],
        })

    app = split_app_for(settings=settings, transport=httpx.MockTransport(handler))
    assert kernel_state(app).publisher.current is None
    with TestClient(app) as client:
        admin_session(client)
        response = client.post("/admin/test/chat/completions", json={
            "model": "qwen3-8b",
            "messages": [{"role": "user", "content": "无快照直连"}],
        })

    assert response.status_code == 200, response.text
    assert response.headers["x-sr-model"] == "qwen3-8b"
    assert response.headers["x-sr-selection"] == "direct"
    assert seen and seen[-1].url.path.endswith("/chat/completions")


# ── 管理端测试对话：部门 Header 已退役（v7 契约） ────────────────────────

FINANCE_DEPARTMENT = quote("财务部", safe="")


def test_admin_chat_rejects_department_header_like_public_plane(tmp_path):
    """部门不再是选图键：合法/空/畸形 ``x-sr-department`` 一律 400，且零外呼。"""
    calls = []

    def handler(request):
        calls.append(request.url.host)
        return httpx.Response(200, json={"choices": []})

    app = composed_try_app(tmp_path, handler)
    with TestClient(app) as client:
        admin_session(client)
        for value in (FINANCE_DEPARTMENT, "", "%zz"):
            response = client.post("/admin/test/chat/completions", json={
                "model": "auto",
                "messages": [{"role": "user", "content": "部门请求"}],
            }, headers={"x-sr-department": value})
            assert response.status_code == 400, response.text
            assert response.json() == {"error": {"message": "department_removed"}}
    # 拒绝发生在路由/执行之前：JEV 与上游都没有被调用。
    assert calls == []


def test_admin_fixed_model_chat_reports_no_graph_selection_headers(tmp_path):
    """固定模型直连是目录测试：响应没有选图头，也不产生内核决策事件。"""
    handler = TryHandler()
    app = composed_try_app(tmp_path, handler)
    with TestClient(app) as client:
        admin_session(client)
        response = client.post("/admin/test/chat/completions", json={
            "model": "qwen3-32b",
            "messages": [{"role": "user", "content": "直连测试"}],
        })
        recent = client.get("/admin/requests/recent").json()["requests"]

    assert response.status_code == 200, response.text
    assert response.headers["x-sr-model"] == "qwen3-32b"
    assert response.headers["x-sr-selection"] == "direct"
    assert "x-sr-graph-selection" not in response.headers
    assert "x-sr-tree-id" not in response.headers
    assert handler.jev_paths == []
    # 固定模型直连不产生内核决策事件。
    assert recent == []
