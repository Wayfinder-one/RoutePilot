"""token-factory 令牌目录代理端点：凭据不出进程、单令牌失败不拖垮整批。

测试用 ``httpx.MockTransport`` 模拟 token-factory 管理面与 ``/v1/models``，
断言三件产品契约：

1. 未配置凭据时两个端点都 503 ``token_factory_not_configured``（不泄露细节）；
2. 令牌列表展开子 KEY、过滤禁用/过期，并且响应里绝不出现明文 key；
3. 模型批量端点做 auto/非 openai 过滤、跨令牌去重并集、单令牌失败收集；
4. 目录缓存只存剔除 ``key``/``api_key`` 的非密钥投影（上游行带明文也丢弃）。
"""
from __future__ import annotations

import asyncio
import json

import httpx
from fastapi import Request
from fastapi.testclient import TestClient

from router.api.app import create_app
from router.api.routes_token_factory import token_catalog
from tests.routing_fixtures import admin_session, test_settings


def _token(token_id, *, name=None, department="", status=1, expired_time=-1,
           sub_tokens=None, model_limits_enabled=True, is_system=False,
           user_name=""):
    row = {
        "id": token_id,
        "user_id": 1,
        "user_name": user_name,
        "key": f"sk-masked-{token_id}-xxxxxxxx",
        "token_type": 0,
        "status": status,
        "name": name or f"token-{token_id}",
        "expired_time": expired_time,
        "unlimited_quota": True,
        "model_limits_enabled": model_limits_enabled,
        "model_limits": "/2,/5",
        "department": department,
        "parent_id": 0,
        "is_system": is_system,
    }
    if sub_tokens is not None:
        row["sub_tokens"] = sub_tokens
    return row


def _tf_transport(*, pages=None, models_by_token=None, status=200,
                  key_error=None, models_error=None):
    """Fake token-factory: paginated token list + per-token key + /v1/models."""
    pages = pages or []
    models_by_token = models_by_token or {}
    key_error = key_error or {}
    models_error = models_error or {}

    def handler(request: httpx.Request):
        if request.url.path == "/api/v1/api-gateway/token/":
            if status >= 400:
                return httpx.Response(status, json={"success": False})
            page = int(request.url.params.get("p", "1"))
            items = pages[page - 1] if page - 1 < len(pages) else []
            total = sum(len(page_items) for page_items in pages)
            return httpx.Response(200, json={
                "success": True,
                "data": {"page": page, "page_size": 100, "total": total,
                         "items": items},
            })
        if request.url.path.startswith("/api/v1/api-gateway/token/") \
                and request.url.path.endswith("/key"):
            token_id = int(request.url.path.split("/")[-2])
            if token_id in key_error:
                return httpx.Response(key_error[token_id], json={"message": "boom"})
            return httpx.Response(200, json={
                "success": True, "data": {"key": f"sk-live-{token_id}"}})
        if request.url.path == "/v1/models":
            auth = request.headers.get("authorization", "")
            token_id = int(auth.rsplit("-", 1)[-1]) if auth.rsplit("-", 1)[-1].isdigit() else 0
            if token_id in models_error:
                return httpx.Response(models_error[token_id], json={})
            return httpx.Response(200, json={
                "data": models_by_token.get(token_id, []),
                "object": "list",
            })
        return httpx.Response(404, json={"message": "not found"})

    return httpx.MockTransport(handler)


def make_client(tmp_path, *, transport=None, base_url="http://tf.test:8881",
                admin_token="tf-admin-secret", admin_user_id=0):
    settings = test_settings(
        tmp_path,
        token_factory_base_url=base_url if transport is not None else "",
        token_factory_admin_token=admin_token if transport is not None else "",
        token_factory_admin_user_id=admin_user_id,
        token_factory_timeout_seconds=5.0,
    )
    app = create_app(settings, transport=transport)
    client = TestClient(app)
    # 合并后的外围保留开源账号门（spec §4.3.4/§8）：/admin/token-factory/* 在
    # 公开控制台监听上需要会话；令牌目录代理本身的行为与登录无关。
    admin_session(client)
    return client


def test_tokens_endpoint_reports_unconfigured_as_a_normal_state(tmp_path):
    """未配置是降级状态：列表端点 200 + configured=false，不制造 5xx 噪音。"""
    client = make_client(tmp_path)
    response = client.get("/admin/token-factory/tokens")
    assert response.status_code == 200, response.text
    assert response.json() == {"tokens": [], "base_url": "", "configured": False}

    # 模型端点仍需要配置才能算出并集：未配置是 503。
    models = client.get("/admin/token-factory/models?token_ids=2")
    assert models.status_code == 503, models.text
    assert models.json() == {"detail": "token_factory_not_configured"}


def test_tokens_endpoint_flattens_and_filters(tmp_path):
    transport = _tf_transport(pages=[
        [_token(2, department="国网", user_name="yanshi-user",
                sub_tokens=[_token(4, name="child")]),
         _token(3, department="国网")],
        [_token(5, status=2)],              # 禁用 -> 过滤
        [_token(6, expired_time=1)],        # 过期 -> 过滤
    ])
    client = make_client(tmp_path, transport=transport)
    response = client.get("/admin/token-factory/tokens")
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["base_url"] == "http://tf.test:8881"
    assert body["configured"] is True
    assert [item["id"] for item in body["tokens"]] == [2, 4, 3]
    assert body["tokens"][0]["department"] == "国网"
    assert body["tokens"][0]["user_name"] == "yanshi-user"
    assert body["tokens"][0]["user_id"] == 1
    assert body["tokens"][1]["parent_id"] == 0
    # 明文 key / 管理员凭据都不得出现在响应里。
    assert "sk-masked" not in response.text
    assert "sk-live" not in response.text
    assert "tf-admin-secret" not in response.text


def test_admin_requests_declare_the_access_token_owner(tmp_path):
    """该 fork 的 UserAuth 用 access token 时必须带 ``New-Api-User``，否则 401。"""
    admin_headers = []
    model_headers = []

    def handler(request):
        headers = {key.lower(): value for key, value in request.headers.items()}
        path = request.url.path
        if path == "/api/v1/api-gateway/token/":
            admin_headers.append(headers)
            return httpx.Response(200, json={"success": True, "data": {
                "page": 1, "page_size": 100, "total": 0, "items": []}})
        if path.endswith("/key"):
            admin_headers.append(headers)
            return httpx.Response(200, json={"success": True, "data": {"key": "sk-live"}})
        if path == "/v1/models":
            model_headers.append(headers)
            return httpx.Response(200, json={"data": []})
        return httpx.Response(404, json={"message": "not found"})

    client = make_client(tmp_path, transport=httpx.MockTransport(handler),
                         admin_user_id=18)
    assert client.get("/admin/token-factory/tokens").status_code == 200
    assert client.get("/admin/token-factory/models?token_ids=2").status_code == 200
    assert len(admin_headers) == 2
    for headers in admin_headers:
        assert headers.get("authorization") == "Bearer tf-admin-secret"
        assert headers.get("new-api-user") == "18"
    # /v1/models 用令牌明文 key 鉴权，绝不带管理员凭据或 New-Api-User。
    assert model_headers and model_headers[0].get("authorization") == "Bearer sk-live"
    assert "new-api-user" not in model_headers[0]


def test_admin_requests_omit_the_owner_header_when_unset(tmp_path):
    seen = []

    def handler(request):
        seen.append({key.lower(): value for key, value in request.headers.items()})
        return httpx.Response(200, json={"success": True, "data": {
            "page": 1, "page_size": 100, "total": 0, "items": []}})

    client = make_client(tmp_path, transport=httpx.MockTransport(handler))
    assert client.get("/admin/token-factory/tokens").status_code == 200
    assert "new-api-user" not in seen[0]


def test_settings_read_the_admin_user_id_from_environment(monkeypatch):
    from router.config import Settings
    monkeypatch.delenv("ROUTER_TOKEN_FACTORY_ADMIN_USER_ID", raising=False)
    assert Settings.from_env().token_factory_admin_user_id == 0
    monkeypatch.setenv("ROUTER_TOKEN_FACTORY_ADMIN_USER_ID", "18")
    assert Settings.from_env().token_factory_admin_user_id == 18


def test_tokens_endpoint_maps_auth_failure(tmp_path):
    client = make_client(tmp_path, transport=_tf_transport(status=401))
    response = client.get("/admin/token-factory/tokens")
    assert response.status_code == 502
    assert response.json() == {"detail": "token_factory_auth_failed"}


def test_tokens_endpoint_maps_transport_failure(tmp_path):
    def handler(request):
        raise httpx.ConnectError("boom", request=request)

    client = make_client(tmp_path, transport=httpx.MockTransport(handler))
    response = client.get("/admin/token-factory/tokens")
    assert response.status_code == 502
    assert response.json() == {"detail": "token_factory_unavailable"}


def test_models_endpoint_union_and_filters(tmp_path):
    transport = _tf_transport(models_by_token={
        2: [
            {"id": "auto"},
            {"id": "d1-2b", "supported_endpoint_types": ["systemone"]},
            {"id": "qwen3.8-27b", "supported_endpoint_types": ["openai"]},
            {"id": "qwen3.8-27b", "supported_endpoint_types": ["openai"]},
        ],
        3: [
            {"id": "qwen3.8-27b", "supported_endpoint_types": ["openai"]},
            {"id": "deepseek-v4.1-flash"},   # 缺 endpoint 字段 -> 保留
        ],
    })
    client = make_client(tmp_path, transport=transport)
    response = client.get("/admin/token-factory/models?token_ids=2,3")
    assert response.status_code == 200, response.text
    body = response.json()
    assert [model["id"] for model in body["models"]] == [
        "deepseek-v4.1-flash", "qwen3.8-27b"]
    assert body["models"][1]["tokens"] == [2, 3]
    assert body["failures"] == []
    assert all(item["ok"] for item in body["tokens"])
    assert "sk-live" not in response.text
    assert "tf-admin-secret" not in response.text


def test_models_endpoint_refresh_bypasses_the_cache(tmp_path):
    """refresh=1 才强制重取；普通调用仍命中 30 秒模型缓存。"""
    models = {2: [{"id": "old-model", "supported_endpoint_types": ["openai"]}]}
    client = make_client(tmp_path, transport=_tf_transport(models_by_token=models))
    first = client.get("/admin/token-factory/models?token_ids=2")
    assert [item["id"] for item in first.json()["models"]] == ["old-model"]

    models[2] = [{"id": "new-model", "supported_endpoint_types": ["openai"]}]
    cached = client.get("/admin/token-factory/models?token_ids=2")
    assert [item["id"] for item in cached.json()["models"]] == ["old-model"]

    refreshed = client.get("/admin/token-factory/models?token_ids=2&refresh=1")
    assert [item["id"] for item in refreshed.json()["models"]] == ["new-model"]


def test_models_endpoint_collects_per_token_failures(tmp_path):
    transport = _tf_transport(
        key_error={99: 404},
        models_by_token={2: [{"id": "qwen3.8-27b"}]},
    )
    client = make_client(tmp_path, transport=transport)
    response = client.get("/admin/token-factory/models?token_ids=2,99")
    assert response.status_code == 200, response.text
    body = response.json()
    assert [item["ok"] for item in body["tokens"]] == [True, False]
    assert body["failures"] == [
        {"token_id": 99, "code": "token_not_found", "message": "token_not_found"}]


def test_models_endpoint_maps_models_failure(tmp_path):
    transport = _tf_transport(models_error={2: 500})
    client = make_client(tmp_path, transport=transport)
    response = client.get("/admin/token-factory/models?token_ids=2")
    body = response.json()
    assert body["models"] == []
    assert body["failures"][0]["code"] == "token_models_failed"


def test_models_endpoint_rejects_bad_or_too_many_ids(tmp_path):
    client = make_client(tmp_path, transport=_tf_transport())
    for query, detail in (
        ("token_ids=x", "invalid_token_id"),
        ("token_ids=0", "invalid_token_id"),
        ("token_ids=", "invalid_token_id"),
        ("token_ids=" + ",".join(str(index) for index in range(1, 52)),
         "too_many_token_ids"),
    ):
        response = client.get(f"/admin/token-factory/models?{query}")
        assert response.status_code == 422, (query, response.text)
        assert response.json() == {"detail": detail}


def test_models_endpoint_reports_auto_flag(tmp_path):
    """auto 在过滤前捕获：并集里没有 auto，但该令牌的 auto 可见性必须上报。"""
    transport = _tf_transport(
        pages=[[_token(2, name="routepilot-jev")]],
        models_by_token={2: [{"id": "auto"}, {"id": "qwen3.8-27b"}]})
    client = make_client(tmp_path, transport=transport)
    data = client.get("/admin/token-factory/models?token_ids=2").json()
    assert [model["id"] for model in data["models"]] == ["qwen3.8-27b"]
    assert data["tokens"] == [{"id": 2, "ok": True, "auto": True}]


def test_models_endpoint_auto_false_without_auto_model(tmp_path):
    transport = _tf_transport(
        pages=[[_token(3, name="jev")]],
        models_by_token={3: [{"id": "d1-2b"}]})
    client = make_client(tmp_path, transport=transport)
    data = client.get("/admin/token-factory/models?token_ids=3").json()
    assert data["tokens"] == [{"id": 3, "ok": True, "auto": False}]


def test_models_endpoint_caches_by_token_without_caching_keys(tmp_path):
    calls = {"key": 0}

    base = _tf_transport(models_by_token={2: [{"id": "qwen3.8-27b"}]})

    def handler(request):
        if request.url.path.endswith("/key"):
            calls["key"] += 1
        return base.handler(request)

    client = make_client(tmp_path, transport=httpx.MockTransport(handler))
    for _ in range(3):
        response = client.get("/admin/token-factory/models?token_ids=2")
        assert response.status_code == 200
    # 30 秒内命中模型缓存：key 端点只被调用一次（即使命中缓存也绝不落库）。
    assert calls["key"] == 1
    assert json.loads(response.text)["models"][0]["id"] == "qwen3.8-27b"


def test_token_catalog_caches_a_projection_without_token_keys(tmp_path):
    """目录缓存是剔除密钥的投影：上游行（含子 KEY）带明文 key 也不得入缓存。

    ``token_catalog`` 是所有外围消费方（root 名称解析 / 启用换绑校验收）
    唯一的数据来源；这里走真实 ``_list_tokens`` → 缓存 → 命中路径，断言
    缓存行既保留 Task 5/6 依赖的字段，又不含任何 key/api_key（纵深防御）。
    """
    parent = _token(2, name="routepilot-jev")
    parent["key"] = "sk-should-not-be-cached"
    parent["api_key"] = "ak-should-not-be-cached"
    parent["sub_tokens"] = [_token(4, name="child")]
    parent["sub_tokens"][0]["key"] = "sk-child-should-not-be-cached"
    list_calls = {"count": 0}

    base = _tf_transport(pages=[[parent]])

    def handler(request):
        if request.url.path == "/api/v1/api-gateway/token/":
            list_calls["count"] += 1
        return base.handler(request)

    client = make_client(tmp_path, transport=httpx.MockTransport(handler))
    request = Request({"type": "http", "app": client.app})

    catalog = asyncio.run(token_catalog(request))
    cached = client.app.state.token_catalog_cache["tokens"][1]
    assert catalog is cached
    assert [item["id"] for item in cached] == [2, 4]
    # 密钥字段（含嵌套 sub_tokens 里的）全部消失；非密钥字段原样保留。
    dumped = json.dumps(cached)
    assert "sk-should-not-be-cached" not in dumped
    assert "ak-should-not-be-cached" not in dumped
    assert "sk-child-should-not-be-cached" not in dumped
    assert all("key" not in item and "api_key" not in item for item in cached)
    assert cached[0]["parent_id"] == 0
    assert cached[0]["token_type"] == 0
    assert cached[0]["name"] == "routepilot-jev"
    # 60 秒内命中缓存：消费方拿到同一个投影，且不重新拉取上游列表。
    assert asyncio.run(token_catalog(request)) is cached
    assert list_calls["count"] == 1


# ── main-KEY pagination: only top-level entries advance the page cursor ──────
#
# token-factory 的 ``total`` 是 ``CountMainUserTokens``：只数顶层 KEY。子 KEY 是
# 顶层行的 ``sub_tokens`` 内嵌数据，展平后会让「已收条数」超过 ``total``。若用
# 展平条数判断翻页完成，第一页就会提前停止并漏掉后面所有主 KEY。


def _pagination_transport(pages, *, total):
    requested: list[int] = []

    def handler(request):
        if request.url.path != "/api/v1/api-gateway/token/":
            return httpx.Response(404, json={"message": "not found"})
        page = int(request.url.params.get("p", "1"))
        requested.append(page)
        return httpx.Response(200, json={"success": True, "data": {
            "page": page, "page_size": 100, "total": total,
            "items": pages.get(page, [])}})

    return httpx.MockTransport(handler), requested


def test_main_key_pagination_counts_top_level_entries_only(tmp_path):
    """100 顶层（1 个带子 KEY）+ 第 2 页 1 个：必须继续请求第 2 页。"""
    first = [_token(1000 + index) for index in range(100)]
    first[0] = _token(1000, sub_tokens=[_token(2001, name="child")])
    transport, requested = _pagination_transport(
        {1: first, 2: [_token(2000)]}, total=101)
    client = make_client(tmp_path, transport=transport)

    response = client.get("/admin/token-factory/tokens")

    assert response.status_code == 200, response.text
    ids = [item["id"] for item in response.json()["tokens"]]
    # 展平 101 行（100 顶层 + 1 子）不满足顶层 total=101，必须再取第 2 页。
    assert requested == [1, 2]
    assert 2000 in ids
    assert 2001 in ids
    assert len(ids) == 102


def test_empty_page_before_the_top_level_total_is_a_bad_response(tmp_path):
    """空页但顶层计数未达 ``total``：翻页契约被破坏，不能静默截断。"""
    first = [_token(1000 + index) for index in range(100)]
    first[0] = _token(1000, sub_tokens=[_token(2001, name="child")])
    transport, requested = _pagination_transport({1: first}, total=101)
    client = make_client(tmp_path, transport=transport)

    response = client.get("/admin/token-factory/tokens")

    assert requested == [1, 2]
    assert response.status_code == 502, response.text
    assert response.json() == {"detail": "token_factory_bad_response"}
