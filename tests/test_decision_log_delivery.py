import asyncio
import inspect
import json

import httpx
import pytest

import router.decision_log_delivery as delivery_module
import router.decision_log_store as decision_log_store
from router.api.internal_app import create_service_apps
from router.config import Settings
from router.core_config import LogSinkSettings
from router.decision_events import encode_decision_event, replay_payload
from router.decision_log_delivery import CachedDecisionLogStore, VictoriaLogsSender
from router.decision_log_limits import MAX_DECISION_EVENT_BYTES, VICTORIA_LINE_LIMIT
from router.decision_log_sink import DecisionEventSink
from router.decision_log_store_victoria import VictoriaLogsDecisionLogStore, encode_victoria_event
from tests.decision_fixtures import async_test, valid_event


def make_store(handler, cache_limit=100, cache_bytes_limit=None):
    remote = VictoriaLogsDecisionLogStore(
        "http://logs.test:9428", timeout_ms=37, username="writer", password="password",
        client=httpx.AsyncClient(transport=httpx.MockTransport(handler)))
    budgets = {} if cache_bytes_limit is None else {"cache_bytes_limit": cache_bytes_limit}
    return CachedDecisionLogStore(
        cache_limit, sender=VictoriaLogsSender(remote), **budgets)


def event_at_limit(event_id):
    """One valid event whose single encoded form is exactly ``MAX_DECISION_EVENT_BYTES``."""
    event = valid_event(event_id)
    event["request"]["analysis_input"] += "x" * (
        MAX_DECISION_EVENT_BYTES - len(encode_decision_event(event)))
    assert len(encode_decision_event(event)) == MAX_DECISION_EVENT_BYTES
    return event


@async_test
async def test_public_remote_budget_counts_final_utf8_line_and_preserves_cache(caplog):
    limit = 262144
    sent = []

    async def handler(request):
        sent.append(request)
        return httpx.Response(204)

    remote = VictoriaLogsDecisionLogStore(
        "http://public.test:9428", client=httpx.AsyncClient(
            transport=httpx.MockTransport(handler)))
    store = CachedDecisionLogStore(sender=VictoriaLogsSender(
        remote, max_line_size_bytes=limit))
    accepted = valid_event("wire-at-limit")
    accepted["request"]["analysis_input"] = '中文"\\\n'
    accepted["request"]["analysis_input"] += "x" * (
        limit - len(encode_victoria_event(accepted)))
    boundary = encode_victoria_event(accepted)
    assert boundary.endswith(b"\n") and len(boundary) == limit
    oversized = json.loads(json.dumps(accepted))
    oversized["id"] = "wire-over-max"  # same length as wire-at-limit
    oversized["request"]["analysis_input"] += "x"
    assert len(encode_victoria_event(oversized)) == limit + 1
    try:
        await store.add(accepted)
        await store.add(oversized)
        assert store.sender.queued_events == 1
        assert store.sender.dropped_oversize == store.sender.dropped_events == 1
        assert store.sender.dropped_bytes == limit + 1
        assert store.sender.failed_events == 0
        assert (await store.stats())["ring_size"] == 2
        assert await store.get(oversized["id"]) == oversized
        assert replay_payload(await store.get(oversized["id"])) == replay_payload(oversized)
        assert "oversize=1" in caplog.text and "line_limit=262144" in caplog.text
        assert "wire-over-max" not in caplog.text and "中文" not in caplog.text
    finally:
        await store.aclose()
    assert store.sender.sent_events == 1
    assert len(sent) == 1 and sent[0].content == boundary
    assert json.loads(json.loads(boundary)["_msg"]) == accepted


@async_test
async def test_remote_budget_checks_wrapper_expansion_not_raw_event():
    async def handler(request):
        pytest.fail("An oversized wire line must never reach HTTP transport")

    store = make_store(handler)
    store.sender.event_bytes_limit = 262144
    event = valid_event("escaping")
    event["request"]["analysis_input"] = '"' * 70000
    assert len(encode_decision_event(event)) < 262144
    assert len(encode_victoria_event(event)) > 262144
    try:
        await store.add(event)
        assert store.sender.dropped_oversize == 1
        assert store.sender.queued_events == 0
        assert await store.get(event["id"]) == event
    finally:
        await store.aclose()
    assert store.sender.sent_events == 0


@async_test
async def test_cache_eviction_does_not_cancel_any_of_101_deliveries():
    sent = []
    async def handler(request):
        assert request.url.path == "/insert/jsonline", "cache reads must never query remotely"
        sent.append(request)
        return httpx.Response(200)
    store = make_store(handler)
    first = valid_event("0")
    expected = replay_payload(json.loads(json.dumps(first)))
    await store.add(first)
    first["graph"]["name"] = "mutated after acceptance"
    for i in range(1, 101):
        await store.add(valid_event(str(i)))
    assert not sent
    assert len((await store.snapshot()).events) == 100
    assert await store.get("0") is None
    assert (await store.stats())["ring_size"] == 100
    await store.aclose()  # flush even when start wasn't called explicitly
    assert len(sent) == store.sender.sent_events == 101
    restored = json.loads(json.loads(sent[0].content)["_msg"])
    assert replay_payload(restored) == expected
    assert dict(sent[0].url.params) == {
        "_time_field": "_time", "_msg_field": "_msg", "_stream_fields": "event_type"}
    assert sent[0].extensions["timeout"]["read"] == 0.037
    assert sent[0].headers["content-type"] == "application/stream+json"
    assert sent[0].headers["authorization"].startswith("Basic ")
    assert store.sender.remote._client.is_closed
    await store.aclose()
    assert store.sender.queued_bytes == 0


@async_test
async def test_production_factory_lifespan_receiver_and_reads_do_not_wait_for_remote(tmp_path, monkeypatch):
    entered, release = asyncio.Event(), asyncio.Event()
    sent = []
    async def handler(request):
        if request.url.path == "/insert/jsonline":
            sent.append(request)
            return httpx.Response(200)
        if request.url.path == "/select/logsql/query":
            entered.set()
            await release.wait()
            return httpx.Response(200, text="")
        return httpx.Response(404)
    remote = VictoriaLogsDecisionLogStore(
        "http://logs.test", client=httpx.AsyncClient(transport=httpx.MockTransport(handler)))
    monkeypatch.setattr("router.api.app.VictoriaLogsDecisionLogStore", lambda *a, **k: remote)
    path = tmp_path / "core.json"
    path.write_text(json.dumps({"logging": {"store": "victorialogs", "cache_limit": 50,
        "victorialogs": {"url": "http://logs.test"}}}))
    public, internal = create_service_apps(Settings(config_path=str(path), user_auth=False))
    store = public.state.decision_logs
    assert internal.state.decision_logs is store
    async with public.router.lifespan_context(public):
        worker = store.sender.dispatcher._worker
        await store.start()
        assert store.sender.dispatcher._worker is worker
        try:
            await asyncio.wait_for(entered.wait(), 1)
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=public), base_url="http://public") as reader:
                ready = await asyncio.wait_for(reader.get("/readyz"), 1)
                assert ready.status_code == 200
                async with httpx.AsyncClient(transport=httpx.ASGITransport(app=internal), base_url="http://internal") as writer:
                    accepted = await writer.post(
                        "/internal/v1/decision-logs", json=valid_event("live"))
                    assert accepted.status_code == 200
                assert (await asyncio.wait_for(
                    reader.get("/admin/requests/live/replay"), 1)).status_code == 200
        finally:
            release.set()
    assert store.sender.failed_events == 0
    assert store.sender.sent_events == 1
    assert remote._client.is_closed
    assert await store.get("live") is not None
    assert len(sent) == 1


@pytest.mark.parametrize("failure", [503, 302, "timeout", "connection"])
@async_test
async def test_no_retry_and_failed_delivery_keeps_cached_replay(failure):
    calls = []
    async def handler(request):
        calls.append(request)
        if failure == "timeout":
            raise httpx.ReadTimeout("never log secret payload", request=request)
        if failure == "connection":
            raise httpx.ConnectError("down", request=request)
        return httpx.Response(failure)
    store = make_store(handler)
    await store.start()
    await store.add(valid_event("kept"))
    await store.aclose()
    assert len(calls) == 1
    assert store.sender.failed_events == 1
    assert await store.get("kept") is not None
    assert (await store.stats())["ring_size"] == 1


@async_test
async def test_one_mib_event_is_accepted_by_core_and_survives_the_victorialogs_line():
    """跨层边界：Core 接受恰好 1MiB，Console 的包装行超过 1MiB 仍必须投递。"""
    sent = []
    async def handler(request):
        sent.append(request)
        return httpx.Response(204)

    event = event_at_limit("boundary")
    line = encode_victoria_event(event)
    assert len(line) > MAX_DECISION_EVENT_BYTES
    assert len(line) <= VICTORIA_LINE_LIMIT

    core_http = httpx.AsyncClient(
        transport=httpx.MockTransport(lambda request: httpx.Response(204)))
    core_sink = DecisionEventSink(
        LogSinkSettings(type="routepilot", url="http://console/logs", timeout_ms=1000),
        core_http)
    await core_sink.start()
    core_sink.emit(event)
    assert core_sink.queued_events == 1
    assert core_sink.dropped_events == 0
    await core_sink.close()
    await core_http.aclose()

    store = make_store(handler)
    await store.add(event)
    assert store.sender.dropped_oversize == 0
    assert store.sender.queued_events == 1
    assert len((await store.get("boundary"))["request"]["analysis_input"]) > 0
    await store.aclose()
    assert store.sender.sent_events == 1
    assert len(sent) == 1
    assert sent[0].content == line


@async_test
async def test_event_over_the_one_mib_limit_is_rejected_before_cache_or_delivery():
    """The unified encoding is also the cache's accounting unit (设计 §6.1/§7.1).

    An event that cannot be encoded within 1MiB is not a legal event: the Console
    receive path already answers 413 for it, so ``add()`` rejects it instead of
    caching a size it can never measure.  The sender keeps its own oversize
    accounting as a defensive guard.
    """
    sent = []
    async def handler(request):
        sent.append(request)
        return httpx.Response(204)
    store = make_store(handler)
    event = event_at_limit("edge")
    await store.add(event)
    event["request"]["analysis_input"] += "x"
    with pytest.raises(ValueError):
        encode_decision_event(event)
    with pytest.raises(ValueError):
        await store.add(event)
    assert store.sender.dropped_oversize == 0
    assert (await store.snapshot()).stats()["ring_size"] == 1
    assert len((await store.get("edge"))["request"]["analysis_input"]) > 0

    # 发送器的兜底仍在：越过计算上界只计数告警，绝不静默改变预算（设计 §6.2）。
    store.sender.emit(event)
    assert store.sender.dropped_oversize == 1
    await store.aclose()
    assert len(sent) == 1
    assert len(sent[0].content) <= VICTORIA_LINE_LIMIT


@async_test
async def test_cached_add_validates_and_encodes_once(monkeypatch):
    """接收路径只编码一次：cache 与 sender 复用同一份规范字节（设计 §6.1）。

    旧路径在 Console 接收链上校验四次（decode → cached add → cache.add →
    VictoriaLogs 编码）；``encoded=`` 线程化后只剩 decode 与这一次统一编码。
    """
    async def handler(request):
        return httpx.Response(204)
    delivery_encodes, cache_encodes, victoria_encodes = [], [], []
    monkeypatch.setattr(
        "router.decision_log_delivery.encode_decision_event",
        lambda event: (delivery_encodes.append(event), encode_decision_event(event))[1])
    monkeypatch.setattr(
        "router.decision_log_store.encode_decision_event",
        lambda event: (cache_encodes.append(event), b"")[1])
    monkeypatch.setattr(
        "router.decision_log_store_victoria.encode_decision_event",
        lambda event: (victoria_encodes.append(event), b"")[1])
    store = make_store(handler)
    await store.add(valid_event("once"))
    assert len(delivery_encodes) == 1
    assert cache_encodes == victoria_encodes == []
    assert (await store.snapshot()).stats()["ring_size"] == 1
    await store.aclose()


@pytest.mark.parametrize("constraint", ["bytes", "count"])
@async_test
async def test_queue_saturation_drops_new_delivery_not_cached_events(constraint):
    async def handler(request):
        return httpx.Response(200)
    store = make_store(handler)
    event = valid_event("one")
    if constraint == "bytes":
        store.sender.queue_bytes_limit = len(encode_victoria_event(event))
    else:
        store.sender.dispatcher._queue = asyncio.Queue(maxsize=1)
    await store.add(event)
    await store.add(valid_event("two"))
    assert store.sender.queued_events == 1
    assert store.sender.dropped_events == 1
    assert (await store.stats())["ring_size"] == 2
    assert await store.get("two") is not None
    await store.aclose()
    assert store.sender.sent_events == 1


@async_test
async def test_invalid_event_rejected_without_cache_or_queue_changes():
    async def handler(request):
        raise AssertionError("no HTTP expected")
    store = make_store(handler)
    event = valid_event("bad")
    event["graph"]["api_key"] = "must never be cached or sent"
    with pytest.raises(ValueError):
        await store.add(event)
    assert list((await store.snapshot()).events) == []
    assert store.sender.queued_events == 0
    await store.aclose()


@async_test
async def test_bounded_shutdown_accounts_inflight_and_pending():
    started = asyncio.Event()
    async def handler(request):
        started.set()
        await asyncio.Event().wait()
    store = make_store(handler)
    store.sender.close_timeout_seconds = 0.05
    await store.start()
    for i in range(3):
        await store.add(valid_event(str(i)))
    await asyncio.wait_for(started.wait(), 1)
    await asyncio.wait_for(store.aclose(), 1)
    assert store.sender.failed_events == 1
    assert store.sender.dropped_events == 2
    assert store.sender.queued_bytes == store.sender.queued_events == 0
    assert store.sender.dispatcher._worker is None
    assert store.sender.remote._client.is_closed
    assert len((await store.snapshot()).events) == 3
    await store.aclose()


@async_test
async def test_closed_sender_still_allows_cache_and_no_new_worker():
    async def handler(request):
        return httpx.Response(200)
    store = make_store(handler)
    await store.aclose()
    await store.add(valid_event("late"))
    await store.start()
    assert await store.get("late") is not None
    assert store.sender.dropped_events == 1
    assert store.sender.dispatcher._worker is None


@async_test
async def test_concurrent_close_waits_for_one_drain_before_client_close():
    sent = []
    async def handler(request):
        await asyncio.sleep(0)
        sent.append(request)
        return httpx.Response(200)
    store = make_store(handler)
    for i in range(3):
        await store.add(valid_event(str(i)))
    await asyncio.gather(store.aclose(), store.aclose())
    assert store.sender.sent_events == len(sent) == 3
    assert store.sender.remote._client.is_closed


# ---------------------------------------------------------------------------
# Task 6：VictoriaLogsSender 组合 dispatcher，且每条事件只深拷贝一次。
# ---------------------------------------------------------------------------


def test_victoria_sender_composes_a_dispatcher_instead_of_inheriting_the_sink():
    """守卫：sender 只组合 dispatcher，不继承 Core sink，也不伪造 LogSinkSettings。"""
    assert not issubclass(VictoriaLogsSender, DecisionEventSink)
    source = inspect.getsource(delivery_module)
    assert "from copy import deepcopy" not in source
    assert not hasattr(delivery_module, "deepcopy")
    assert "LogSinkSettings" not in source
    assert "deepcopy" not in inspect.getsource(CachedDecisionLogStore.add)


@async_test
async def test_victoria_sender_owns_the_core_bounded_dispatcher():
    remote = VictoriaLogsDecisionLogStore(
        "http://logs.test",
        client=httpx.AsyncClient(
            transport=httpx.MockTransport(lambda request: httpx.Response(204))))
    try:
        sender = VictoriaLogsSender(remote)
        assert hasattr(sender, "dispatcher")
        assert sender.dispatcher.__class__.__module__ == (
            "router.decision_event_dispatcher")
        assert sender.dispatcher.__class__.__name__ == "BoundedEventDispatcher"
        # 可观测接口仍从 sender 读到（委托同一个 dispatcher）。
        assert sender.queued_events == sender.dispatcher.queued_events == 0
        assert sender.dropped_events == 0
        sender.queue_bytes_limit = 123
        sender.close_timeout_seconds = 0.5
        assert sender.dispatcher.queue_bytes_limit == 123
        assert sender.dispatcher.close_timeout_seconds == 0.5
    finally:
        await remote.aclose()


@async_test
async def test_victorialogs_mode_deep_copies_each_event_exactly_once(monkeypatch):
    """VictoriaLogs 模式：cache 持有唯一受管副本，sender 复用它、不再复制。"""
    copies = []
    original = decision_log_store.deepcopy

    def counting(value):
        copies.append(value)
        return original(value)

    monkeypatch.setattr(decision_log_store, "deepcopy", counting)
    sent = []

    async def handler(request):
        sent.append(request)
        return httpx.Response(204)

    store = make_store(handler)
    event = valid_event("single-copy")
    managed = await store.add(event)

    assert len(copies) == 1
    assert managed is not event
    # add() 返回的就是缓存当前持有的那个受管对象。
    assert managed is (await store.snapshot()).events[0]

    # 调用方在 add() 返回后修改原事件：缓存与已入队的行都不受影响。
    event["graph"]["name"] = "mutated after acceptance"
    assert (await store.snapshot()).events[0]["graph"]["name"] != (
        "mutated after acceptance")
    await store.aclose()
    assert len(copies) == 1
    assert store.sender.sent_events == 1
    delivered = json.loads(json.loads(sent[0].content)["_msg"])
    assert delivered["graph"]["name"] != "mutated after acceptance"


@async_test
async def test_little_delivery_compacts_only_the_remote_copy():
    sent = []

    async def handler(request):
        if request.url.path == "/insert/jsonline":
            sent.append(request)
        return httpx.Response(200)

    remote = VictoriaLogsDecisionLogStore(
        "http://logs.test:9428",
        client=httpx.AsyncClient(transport=httpx.MockTransport(handler)))
    store = CachedDecisionLogStore(
        sender=VictoriaLogsSender(remote, level="little"))
    event = valid_event("live-little")
    event["request"]["analysis_input"] = "界" * 120
    event["trace"].append({"event": "slot", "detail": "remote-only-reduction"})

    try:
        await store.start()
        await store.add(event)
        cached = await store.get("live-little")
        assert cached == event
        assert cached["request"]["analysis_input"] == "界" * 120
        assert cached["trace"][-1]["event"] == "slot"
        assert replay_payload(cached)["tree"] == event["graph"]
    finally:
        await store.aclose()

    assert len(sent) == 1
    compact = json.loads(json.loads(sent[0].content)["_msg"])
    assert compact["schema_version"] == 6
    assert compact["request"]["analysis_input"] == "界" * 100
    assert compact["request"]["request_facts"] == {"has_tool_history": False}
    assert all(item["event"] != "slot" for item in compact["trace"])
