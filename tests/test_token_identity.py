"""原用户 KEY → 主/子 KEY 身份解析（design §3.4）与数据面接线。

覆盖 spec §3.4 全部分支：

* 主 KEY 命中自身、子 KEY 命中 ``parent_id``、未绑定 KEY → ``None``（默认图）；
* 无任何「已启用且绑定 root」的图 → **零** token-factory 调用；
* 存在绑定图但 token-factory 未配置/不可达/取 key 失败 → ``TokenFactoryError``
  （路由层 503 fail closed，不降级为默认图）；
* 缓存命中时零 token-factory 调用；失败负缓存 10s；
* 明文 key 不出现在缓存键、日志、异常消息或身份对象里。
"""
from __future__ import annotations

import asyncio
import time
from pathlib import Path

import httpx
import pytest

from router.api.app import create_app
from router.api.routes_token_factory import TokenFactoryError
from router.api.token_identity import (
    IDENTITY_CACHE_TTL_SECONDS,
    TokenIdentity,
    key_digest,
    normalize_key,
    resolve_request_identity,
)
from tests.routing_fixtures import test_settings

ROOT_ID = 2
CHILD_ID = 7
ROOT_KEY = "sk-live-root-2"
CHILD_KEY = "sk-live-child-7"
UNBOUND_KEY = "sk-live-unbound-9"


# --------------------------------------------------------------------------- #
# stubs: kernel /trees + token-factory catalog & key lookup
# --------------------------------------------------------------------------- #
def _token(token_id, name, *, parent_id=0, sub_tokens=None):
    row = {"id": token_id, "name": name, "status": 1, "expired_time": -1,
           "parent_id": parent_id, "token_type": 0}
    if sub_tokens is not None:
        row["sub_tokens"] = sub_tokens
    return row


def catalog_tokens():
    """One main KEY (#2) with one child KEY (#7)."""
    return [_token(ROOT_ID, "root-key",
                   sub_tokens=[_token(CHILD_ID, "child-key", parent_id=ROOT_ID)])]


def keys():
    return {ROOT_ID: ROOT_KEY, CHILD_ID: CHILD_KEY}


class Calls:
    def __init__(self):
        self.list = 0
        self.key: list[int] = []
        self.trees = 0


def tf_transport(*, tokens=None, key_map=None, calls=None, list_status=200,
                 key_status=None):
    tokens = catalog_tokens() if tokens is None else tokens
    key_map = keys() if key_map is None else key_map
    key_status = key_status or {}
    calls = calls if calls is not None else Calls()

    def handler(request):
        if request.url.path == "/api/v1/api-gateway/token/":
            calls.list += 1
            if list_status >= 400:
                return httpx.Response(list_status, json={"message": "boom"})
            return httpx.Response(200, json={"success": True, "data": {
                "page": 1, "page_size": 100, "total": len(tokens),
                "items": tokens}})
        if request.url.path.startswith("/api/v1/api-gateway/token/") \
                and request.url.path.endswith("/key"):
            token_id = int(request.url.path.split("/")[-2])
            calls.key.append(token_id)
            status = key_status.get(token_id, 200)
            if status >= 400:
                return httpx.Response(status, json={"message": "boom"})
            return httpx.Response(200, json={
                "success": True, "data": {"key": key_map.get(token_id, "")}})
        return httpx.Response(404, json={"message": "not found"})

    return httpx.MockTransport(handler), calls


def core_transport(*, trees=None, calls=None):
    trees = ([{"id": "main", "enabled": True, "root_token_id": ROOT_ID}]
             if trees is None else trees)
    calls = calls if calls is not None else Calls()

    def handler(request):
        if request.url.path == "/internal/v1/trees":
            calls.trees += 1
            return httpx.Response(200, json={"trees": trees})
        return httpx.Response(404, json={"detail": "not found"})

    return httpx.MockTransport(handler), calls


def make_app(tmp_path, *, tokens=None, key_map=None, trees=None,
             tf_configured=True, tf=None, core=None, calls=None):
    calls = calls if calls is not None else Calls()
    # 合并后的外围一律使用 SQLite：db_path 落在 tmp_path 下，用例可能传入一个
    # 尚不存在的子目录（如 tmp_path / "failing"）作为独立实例的根，这里先建好。
    Path(tmp_path).mkdir(parents=True, exist_ok=True)
    tf_transport_ = tf if tf is not None else tf_transport(
        tokens=tokens, key_map=key_map, calls=calls)[0]
    core_transport_ = core if core is not None else core_transport(
        trees=trees, calls=calls)[0]
    settings = test_settings(
        tmp_path,
        core_url="http://core.test",
        token_factory_base_url="http://tf.test" if tf_configured else "",
        token_factory_admin_token="admin-secret" if tf_configured else "",
    )
    app = create_app(settings, transport=tf_transport_,
                     core_transport=core_transport_)
    return app, calls


class StubRequest:
    """只有 ``app.state`` 的最小 Request 替身（凭据是显式参数）。"""

    def __init__(self, app):
        self.app = app


def resolve(app, authorization):
    return asyncio.run(
        resolve_request_identity(StubRequest(app), authorization or ""))


# --------------------------------------------------------------------------- #
# 1. key normalization / digest
# --------------------------------------------------------------------------- #
def test_normalize_key_strips_bearer_and_optional_sk_prefix():
    assert normalize_key("Bearer live-root-2") == "live-root-2"
    assert normalize_key("bearer live-root-2") == "live-root-2"
    assert normalize_key("  BEARER   live-root-2  ") == "live-root-2"
    assert normalize_key("  live-root-2 ") == "live-root-2"
    assert normalize_key("") == ""
    assert normalize_key("Bearer   ") == ""
    # token-factory 的 /key 返回裸 key，客户端发 sk-<key>：两侧归一到裸 key。
    assert normalize_key("sk-live-root-2") == "live-root-2"
    assert normalize_key("Bearer sk-live-root-2") == "live-root-2"
    assert normalize_key("live-root-2") == "live-root-2"
    # 只去掉一个前缀，key 其余部分原样保留（含大小写）。
    assert normalize_key("Bearer sk-sk-AbC") == "sk-AbC"
    assert normalize_key("sk-") == ""


def test_digest_is_the_only_cache_representation():
    digest = key_digest(ROOT_KEY)
    assert len(digest) == 64 and all(char in "0123456789abcdef" for char in digest)
    # 同一 KEY 稳定、不同 KEY 不同（缓存命中/区分都依赖这两条）。
    assert digest == key_digest(ROOT_KEY)
    assert digest != key_digest(CHILD_KEY)


# --------------------------------------------------------------------------- #
# 2. resolution branches
# --------------------------------------------------------------------------- #
def test_main_key_resolves_to_itself(tmp_path):
    app, _calls = make_app(tmp_path)
    assert resolve(app, f"Bearer {ROOT_KEY}") == TokenIdentity(
        token_id=ROOT_ID, root_id=ROOT_ID, token_name="root-key")


def test_child_key_resolves_to_its_parent_root(tmp_path):
    app, _calls = make_app(tmp_path)
    assert resolve(app, f"Bearer {CHILD_KEY}") == TokenIdentity(
        token_id=CHILD_ID, root_id=ROOT_ID, token_name="root-key")


BARE_KEYS = {ROOT_ID: "live-root-2", CHILD_ID: "live-child-7"}


@pytest.mark.parametrize("client_value, expected", [
    # 真实现网形态：token-factory /key 返回裸 key，客户端发 sk-<key>。
    ("Bearer sk-live-root-2", ROOT_ID),
    ("sk-live-root-2", ROOT_ID),
    # 客户端直接发裸 key（旧版工具/裸 key 调试）同样命中。
    ("Bearer live-root-2", ROOT_ID),
    # 子 KEY 走同一条归一规则，仍取 parent_id 作为 root。
    ("Bearer sk-live-child-7", CHILD_ID),
])
def test_client_sk_prefixed_key_matches_bare_stored_key(
        tmp_path, client_value, expected):
    """回归：/key 返回裸 key 时 ``sk-`` 前缀不能让身份解析整体未命中。

    曾因此所有网关请求都静默落到默认图（case-default），而不是主 KEY 绑定的图。
    """
    transport, _calls = tf_transport(key_map=BARE_KEYS)
    app, _ = make_app(tmp_path, tf=transport)
    assert resolve(app, client_value) == TokenIdentity(
        token_id=expected, root_id=ROOT_ID, token_name="root-key")


def test_unbound_key_returns_none(tmp_path):
    app, _calls = make_app(tmp_path)
    assert resolve(app, f"Bearer {UNBOUND_KEY}") is None


def test_missing_authorization_never_touches_the_token_factory(tmp_path):
    app, calls = make_app(tmp_path)
    assert resolve(app, None) is None
    assert calls.list == 0 and calls.key == []


def test_no_bound_enabled_graph_skips_the_token_factory(tmp_path):
    """集合为空 → 直接默认图，零 token-factory 调用（spec §3.4 步骤 2）。"""
    app, calls = make_app(tmp_path, trees=[
        {"id": "main", "enabled": True, "root_token_id": 0},
        {"id": "draft", "enabled": False, "root_token_id": ROOT_ID},
    ])
    assert resolve(app, f"Bearer {ROOT_KEY}") is None
    assert calls.list == 0 and calls.key == []


def test_deleted_key_is_a_plain_miss_not_a_failure(tmp_path):
    """key 端点 404 = 目录与 key 端点之间的删除竞态：明确未命中。"""
    transport, calls = tf_transport(key_status={CHILD_ID: 404})
    app, _ = make_app(tmp_path, tf=transport, calls=calls)
    assert resolve(app, f"Bearer {CHILD_KEY}") is None


# --------------------------------------------------------------------------- #
# 3. fail-closed branches
# --------------------------------------------------------------------------- #
def test_unconfigured_token_factory_fails_closed(tmp_path):
    app, calls = make_app(tmp_path, tf_configured=False)
    with pytest.raises(TokenFactoryError) as excinfo:
        resolve(app, f"Bearer {ROOT_KEY}")
    assert excinfo.value.code == "token_factory_not_configured"
    assert calls.list == 0


def test_unreachable_token_factory_fails_closed(tmp_path):
    def boom(request):
        raise httpx.ConnectError("connection refused", request=request)

    app, _calls = make_app(tmp_path, tf=httpx.MockTransport(boom))
    with pytest.raises(TokenFactoryError) as excinfo:
        resolve(app, f"Bearer {ROOT_KEY}")
    assert excinfo.value.code == "token_factory_unavailable"


def test_catalog_failure_fails_closed(tmp_path):
    transport, calls = tf_transport(list_status=500)
    app, _ = make_app(tmp_path, tf=transport, calls=calls)
    with pytest.raises(TokenFactoryError) as excinfo:
        resolve(app, f"Bearer {ROOT_KEY}")
    assert excinfo.value.code == "token_factory_bad_response"


@pytest.mark.parametrize("body", [
    ["not", "an", "object"],            # 顶层是数组
    {"data": "not-an-object"},          # data 不是对象
    {"data": {"items": "nope"}},        # items 不是数组
    {"data": {"items": [], "total": "x"}},  # total 不是整数
])
def test_malformed_token_factory_200_fails_closed(tmp_path, body):
    """A 200 with an unusable shape must be a TF error (503), never a 500."""

    def handler(request):
        if request.url.path == "/api/v1/api-gateway/token/":
            return httpx.Response(200, json=body)
        return httpx.Response(404, json={"message": "not found"})

    app, _ = make_app(tmp_path, tf=httpx.MockTransport(handler))
    with pytest.raises(TokenFactoryError) as excinfo:
        resolve(app, f"Bearer {ROOT_KEY}")
    assert excinfo.value.code == "token_factory_bad_response"


def test_key_lookup_failure_fails_closed_instead_of_defaulting(tmp_path):
    """任一候选取 key 因 TF 故障失败 → 整体 fail closed，不降级默认图。"""
    transport, calls = tf_transport(key_status={CHILD_ID: 500})
    app, _ = make_app(tmp_path, tf=transport, calls=calls)
    with pytest.raises(TokenFactoryError) as excinfo:
        resolve(app, f"Bearer {ROOT_KEY}")
    assert excinfo.value.code == "token_key_failed"


def test_unreachable_kernel_fails_closed(tmp_path):
    def boom(request):
        raise httpx.ConnectError("connection refused", request=request)

    app, _calls = make_app(tmp_path, core=httpx.MockTransport(boom))
    with pytest.raises(TokenFactoryError) as excinfo:
        resolve(app, f"Bearer {ROOT_KEY}")
    assert excinfo.value.code == "core_unavailable"


# --------------------------------------------------------------------------- #
# 4. caches
# --------------------------------------------------------------------------- #
def test_identity_cache_avoids_repeated_key_lookups(tmp_path):
    app, calls = make_app(tmp_path)

    async def twice():
        request = StubRequest(app)
        first = await resolve_request_identity(request, f"Bearer {ROOT_KEY}")
        second = await resolve_request_identity(request, f"Bearer {ROOT_KEY}")
        return first, second

    first, second = asyncio.run(twice())
    assert first == second
    assert calls.list == 1
    assert calls.key.count(ROOT_ID) == 1


def test_failure_backoff_avoids_a_retry_storm(tmp_path):
    transport, calls = tf_transport(list_status=500)
    app, _ = make_app(tmp_path, tf=transport, calls=calls)

    async def twice():
        request = StubRequest(app)
        with pytest.raises(TokenFactoryError):
            await resolve_request_identity(request, f"Bearer {ROOT_KEY}")
        with pytest.raises(TokenFactoryError):
            await resolve_request_identity(request, f"Bearer {ROOT_KEY}")

    asyncio.run(twice())
    # 负缓存窗口内直接失败关闭：token-factory 只被打了第一次。
    assert calls.list == 1


def test_a_failure_for_one_key_does_not_invalidate_a_cached_identity(tmp_path):
    """The 10s failure backoff must not shadow identities already resolved."""
    state = {"fail_child": False}
    base_transport, calls = tf_transport()

    def handler(request):
        if state["fail_child"] and request.url.path.endswith(
                f"/api/v1/api-gateway/token/{CHILD_ID}/key"):
            return httpx.Response(500, json={"message": "boom"})
        return base_transport.handler(request)

    app, _ = make_app(tmp_path, tf=httpx.MockTransport(handler), calls=calls)

    async def scenario():
        first = await resolve_request_identity(
            StubRequest(app), f"Bearer {ROOT_KEY}")
        # 批量解析现在会同时缓存子 KEY；先让子 KEY 过期失效，才能验证故障退避。
        app.state.token_identity_cache.pop(key_digest(normalize_key(CHILD_KEY)), None)
        state["fail_child"] = True
        with pytest.raises(TokenFactoryError):
            await resolve_request_identity(StubRequest(app), f"Bearer {CHILD_KEY}")
        state["fail_child"] = False
        return first, await resolve_request_identity(
            StubRequest(app), f"Bearer {ROOT_KEY}")

    first, again = asyncio.run(scenario())
    assert first == again == TokenIdentity(
        token_id=ROOT_ID, root_id=ROOT_ID, token_name="root-key")


def test_disabled_parent_key_cannot_be_revived_by_an_enabled_child(tmp_path):
    """A disabled main KEY removes its sub-KEYs from graph selection too.

    ``_list_tokens`` flattens ``sub_tokens`` before filtering rows, so a
    disabled parent disappears while its still-enabled child stays in the
    catalog.  Identity resolution must confirm the root itself is an enabled
    top-level row.
    """
    tokens = catalog_tokens()
    tokens[0]["status"] = 2          # disabled main KEY, enabled child inside
    transport, calls = tf_transport(tokens=tokens)
    app, _ = make_app(tmp_path, tf=transport, calls=calls)

    assert resolve(app, f"Bearer {CHILD_KEY}") is None


def test_failure_backoff_does_not_reject_a_cached_identity(tmp_path):
    """A process-wide backoff must never shadow an identity already resolved."""
    app, _calls = make_app(tmp_path)
    first = resolve(app, f"Bearer {ROOT_KEY}")
    assert first is not None

    app.state.token_identity_failed_until = time.monotonic() + 10
    assert resolve(app, f"Bearer {ROOT_KEY}") == first


def test_unbound_identity_is_cached_for_ten_seconds(tmp_path):
    """An unbound KEY must not re-scan the whole catalog on every request."""
    app, calls = make_app(tmp_path)

    assert resolve(app, f"Bearer {UNBOUND_KEY}") is None
    assert resolve(app, f"Bearer {UNBOUND_KEY}") is None

    assert calls.list == 1          # 目录只读一次
    assert len(calls.key) == 2      # 两个候选各取一次 key，第二次命中负缓存


def test_expired_miss_cache_entry_is_removed_and_rechecked(tmp_path, monkeypatch):
    app, calls = make_app(tmp_path)
    assert resolve(app, f"Bearer {UNBOUND_KEY}") is None
    lookups = len(calls.key)
    assert lookups == 2

    # 负缓存过期：条目必须被删除并重新解析（目录本身有 60s 缓存，所以这里
    # 的可观测证据是「重新按 ID 取 key」，不是再列一次目录）。
    monkeypatch.setattr(
        "router.api.token_identity.IDENTITY_MISS_CACHE_TTL_SECONDS", 0.0)
    assert resolve(app, f"Bearer {UNBOUND_KEY}") is None
    assert len(calls.key) == lookups + 2
    assert len(app.state.token_identity_miss_cache) == 1


def test_miss_cache_is_bounded_and_evicts_the_oldest(tmp_path, monkeypatch):
    """The negative cache is capped; the oldest entry goes first."""
    from router.api import token_identity

    assert token_identity.IDENTITY_MISS_CACHE_MAX_ENTRIES == 1024
    monkeypatch.setattr(
        token_identity, "IDENTITY_MISS_CACHE_MAX_ENTRIES", 2)
    app, _calls = make_app(tmp_path)

    for key in ("sk-unbound-1", "sk-unbound-2", "sk-unbound-3"):
        assert resolve(app, f"Bearer {key}") is None

    misses = app.state.token_identity_miss_cache
    assert len(misses) == 2
    assert key_digest(normalize_key("sk-unbound-1")) not in misses
    assert key_digest(normalize_key("sk-unbound-3")) in misses


def test_a_resolved_key_leaves_the_miss_cache(tmp_path):
    """A KEY that later resolves must not stay negatively cached."""
    app, _calls = make_app(tmp_path)
    assert resolve(app, f"Bearer {UNBOUND_KEY}") is None
    assert key_digest(normalize_key(UNBOUND_KEY)) \
        in app.state.token_identity_miss_cache

    # 主 KEY 解析成功后，它自己的负缓存条目必须消失。
    assert resolve(app, f"Bearer {ROOT_KEY}") is not None
    assert key_digest(normalize_key(ROOT_KEY)) \
        not in app.state.token_identity_miss_cache


def test_bound_root_set_is_cached(tmp_path):
    app, calls = make_app(tmp_path)

    async def twice():
        await resolve_request_identity(StubRequest(app), f"Bearer {ROOT_KEY}")
        await resolve_request_identity(StubRequest(app), f"Bearer {CHILD_KEY}")

    asyncio.run(twice())
    assert calls.trees == 1


# --------------------------------------------------------------------------- #
# 5. no plaintext key anywhere
# --------------------------------------------------------------------------- #
def test_plaintext_key_never_enters_caches_or_errors(tmp_path):
    app, _calls = make_app(tmp_path)
    assert resolve(app, f"Bearer {ROOT_KEY}") is not None
    cache = app.state.token_identity_cache
    assert set(cache) == {
        key_digest(normalize_key(ROOT_KEY)),
        key_digest(normalize_key(CHILD_KEY)),
    }
    rendered = repr(cache) + repr(list(cache.values()))
    assert ROOT_KEY not in rendered

    failing, _ = make_app(tmp_path / "failing", tf_configured=False)
    with pytest.raises(TokenFactoryError) as excinfo:
        resolve(failing, f"Bearer {ROOT_KEY}")
    assert ROOT_KEY not in str(excinfo.value)
    assert ROOT_KEY not in repr(excinfo.value)


def test_identity_cache_ttl_matches_the_contract():
    """缓存 60 秒：令牌改绑后最多 60 秒生效（design §3.4）。"""
    assert IDENTITY_CACHE_TTL_SECONDS == 60.0


def test_concurrent_cold_requests_share_one_identity_resolution(tmp_path):
    base_transport, calls = tf_transport()

    async def delayed(request):
        await asyncio.sleep(0.02)
        return base_transport.handler(request)

    app, _ = make_app(tmp_path, tf=httpx.MockTransport(delayed), calls=calls)

    async def scenario():
        return await asyncio.gather(
            resolve_request_identity(StubRequest(app), f"Bearer {ROOT_KEY}"),
            resolve_request_identity(StubRequest(app), f"Bearer {ROOT_KEY}"),
        )

    first, second = asyncio.run(scenario())
    assert first == second == TokenIdentity(
        token_id=ROOT_ID, root_id=ROOT_ID, token_name="root-key")
    assert calls.list == 1
    assert calls.key.count(ROOT_ID) == 1


def test_successful_batch_resolution_caches_sibling_identity(tmp_path):
    app, calls = make_app(tmp_path)

    async def scenario():
        root = await resolve_request_identity(StubRequest(app), f"Bearer {ROOT_KEY}")
        child = await resolve_request_identity(StubRequest(app), f"Bearer {CHILD_KEY}")
        return root, child

    root, child = asyncio.run(scenario())
    assert root.root_id == child.root_id == ROOT_ID
    assert child.token_id == CHILD_ID
    assert calls.key == [ROOT_ID, CHILD_ID]
