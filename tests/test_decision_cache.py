"""Configurable full-event cache: defaults, eviction, isolation and app wiring.

The cache has two budgets (count and encoded bytes) and one stable snapshot: every
list/overview projection is built from the **same** snapshot without deep-copying
the retained events.  Only ``add()`` (ownership transfer) and ``get()`` (one
replay) may copy an event.
"""
import asyncio
import json
from copy import deepcopy
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

from router.api.app import create_app
from router.api.internal_app import create_service_apps
from router.config import Settings
from router.config_catalog import load_peripheral_catalog, parse_log_store
from router.decision_events import encode_decision_event, replay_payload
from router.decision_log_limits import MAX_DECISION_EVENT_BYTES, MIB
from router.decision_log_store import MemoryDecisionLogStore
from tests.decision_fixtures import async_test, valid_event


def pad_event(event, target):
    event["request"]["analysis_input"] += "x" * (
        target - len(encode_decision_event(event)))
    return event


@pytest.mark.parametrize("raw", [None, {}, {"store": "memory"}])
def test_default_limit(raw):
    settings = parse_log_store(raw)
    assert settings.cache_limit == 100
    assert settings.cache_bytes_limit == 64 * MIB


@pytest.mark.parametrize("value", [1, 50, 100, 1000])
def test_valid_limit(value):
    assert parse_log_store({"cache_limit": value}).cache_limit == value
    store = MemoryDecisionLogStore(value)
    assert asyncio.run(store.snapshot()).ring_limit == value


@pytest.mark.parametrize("value", [True, False, "100", 1.5, None, 0, -1, 1001])
def test_invalid_limit(value):
    with pytest.raises(ValueError, match="logging.cache_limit"):
        parse_log_store({"cache_limit": value})
    with pytest.raises(ValueError, match="logging.cache_limit"):
        MemoryDecisionLogStore(value)


@pytest.mark.parametrize("value", [MIB, 32 * MIB, 64 * MIB])
def test_valid_bytes_limit(value):
    assert parse_log_store({"cache_bytes_limit": value}).cache_bytes_limit == value
    store = MemoryDecisionLogStore(cache_bytes_limit=value)
    assert asyncio.run(store.snapshot()).byte_limit == value


@pytest.mark.parametrize(
    "value", [True, False, "100", 1.5, None, 0, MIB - 1, 64 * MIB + 1])
def test_invalid_bytes_limit(value):
    with pytest.raises(ValueError, match="logging.cache_bytes_limit"):
        parse_log_store({"cache_bytes_limit": value})
    with pytest.raises(ValueError, match="logging.cache_bytes_limit"):
        MemoryDecisionLogStore(cache_bytes_limit=value)


@async_test
async def test_default_hundred_complete_events_and_eviction():
    store = MemoryDecisionLogStore()
    for index in range(101):
        await store.add(valid_event(str(index)))
    events = list((await store.snapshot()).events)
    assert [e["id"] for e in events] == [str(i) for i in range(100, 0, -1)]
    assert await store.get("0") is None
    assert replay_payload(await store.get("1"))["tree"] == events[-1]["graph"]
    assert (await store.stats())["ring_size"] == 100
    assert (await store.stats())["ring_limit"] == 100
    assert (await store.stats())["byte_limit"] == 64 * MIB
    assert list((await MemoryDecisionLogStore().snapshot()).events) == []


@async_test
async def test_configured_windows_are_independent():
    small, large = MemoryDecisionLogStore(1), MemoryDecisionLogStore(50)
    for index in range(51):
        event = valid_event(str(index))
        await small.add(event)
        await large.add(event)
    assert len((await small.snapshot()).events) == 1
    assert len((await large.snapshot()).events) == 50
    assert (await large.stats())["ring_limit"] == 50
    assert await large.get("0") is None
    assert await large.get("1") is not None


@async_test
async def test_byte_budget_evicts_oldest_and_reports_same_snapshot_stats():
    store = MemoryDecisionLogStore(cache_limit=100, cache_bytes_limit=MIB)
    first = pad_event(valid_event("first"), 600_000)
    second = pad_event(valid_event("second"), 600_000)
    third = pad_event(valid_event("third"), 100_000)

    await store.add(first)
    await store.add(second)
    snapshot = await store.snapshot()
    assert [event["id"] for event in snapshot.events] == ["second"]
    assert snapshot.ring_bytes == len(encode_decision_event(second))

    await store.add(third)
    snapshot = await store.snapshot()
    assert [event["id"] for event in snapshot.events] == ["third", "second"]
    assert snapshot.ring_bytes == (
        len(encode_decision_event(second)) + len(encode_decision_event(third)))
    assert snapshot.stats()["byte_limit"] == MIB


@async_test
async def test_minimum_byte_budget_accepts_maximum_event():
    store = MemoryDecisionLogStore(cache_bytes_limit=MIB)
    event = pad_event(valid_event("maximum"), MAX_DECISION_EVENT_BYTES)
    await store.add(event)
    snapshot = await store.snapshot()
    assert [item["id"] for item in snapshot.events] == ["maximum"]
    assert snapshot.ring_bytes == MAX_DECISION_EVENT_BYTES


@async_test
async def test_input_and_get_copies_cannot_mutate_history():
    store = MemoryDecisionLogStore()
    event = valid_event("immutable")
    expected = replay_payload(json.loads(json.dumps(event)))
    await store.add(event)
    event["graph"]["name"] = "input changed"
    event["trace"].append({"event": "changed"})
    first = await store.get("immutable")
    assert replay_payload(first) == expected
    first["graph"]["name"] = "get changed"
    # snapshot.events 是只读约定的内部引用：读取方不得修改（因此不深拷贝）。
    # 这里只验证写入输入与 get() 的单条拷贝都不会改动历史。
    assert replay_payload(await store.get("immutable")) == expected
    broken = valid_event("bad")
    broken["graph"]["api_key"] = "secret"
    with pytest.raises(ValueError):
        await store.add(broken)
    assert len((await store.snapshot()).events) == 1


@async_test
async def test_snapshot_is_the_retained_newest_first_window():
    store = MemoryDecisionLogStore(cache_limit=20)
    for index in range(5):
        await store.add(valid_event(id=f"e{index}"))
    assert [item["id"] for item in (await store.snapshot()).events] == [
        "e4", "e3", "e2", "e1", "e0"]
    assert (await store.snapshot()).stats() == {
        "started_at": store.started_at,
        "ring_size": 5,
        "ring_limit": 20,
        "ring_bytes": sum(
            len(encode_decision_event(valid_event(id=f"e{index}")))
            for index in range(5)),
        "byte_limit": 64 * MIB,
    }


@async_test
async def test_config_file_is_loaded_once_and_apps_share_cache(tmp_path):
    path = tmp_path / "core.json"
    path.write_text(json.dumps(
        {"logging": {"cache_limit": 50, "cache_bytes_limit": 32 * MIB}}))
    public, internal = create_service_apps(Settings(config_path=str(path)))
    store = public.state.decision_logs
    assert internal.state.decision_logs is store
    stats = await store.stats()
    assert stats["ring_limit"] == 50
    assert stats["byte_limit"] == 32 * MIB
    path.write_text(json.dumps({"logging": {"cache_limit": 1}}))
    assert (await store.stats())["ring_limit"] == 50
    restarted, _ = create_service_apps(Settings(config_path=str(path)))
    restarted_stats = await restarted.state.decision_logs.stats()
    assert restarted_stats["ring_limit"] == 1
    assert restarted_stats["byte_limit"] == 64 * MIB
    assert list((await restarted.state.decision_logs.snapshot()).events) == []


def test_bad_config_file_fails_startup(tmp_path):
    path = tmp_path / "core.json"
    path.write_text(json.dumps({"logging": {"cache_limit": 0}}))
    with pytest.raises(RuntimeError, match="logging.cache_limit"):
        load_peripheral_catalog(str(path))
    path.write_text(json.dumps({"logging": {"cache_bytes_limit": MIB - 1}}))
    with pytest.raises(RuntimeError, match="logging.cache_bytes_limit"):
        load_peripheral_catalog(str(path))


def test_receiver_and_public_api_use_same_hundred_event_cache(tmp_path):
    public, internal = create_service_apps(Settings(config_path=str(tmp_path / "missing.json"), user_auth=False))
    with TestClient(public) as reader, TestClient(internal) as writer:
        for index in range(101):
            assert writer.post("/internal/v1/decision-logs", json=valid_event(str(index))).status_code == 200
        stats = reader.get("/admin/requests/stats").json()
        assert stats["ring_limit"] == stats["ring_size"] == 100
        assert stats["byte_limit"] == 64 * MIB
        assert stats["ring_bytes"] > 0
        assert len(reader.get("/admin/requests/recent?limit=100").json()["requests"]) == 100
        # Default API now returns the full configured cache window.
        assert len(reader.get("/admin/requests/recent").json()["requests"]) == 100
        assert reader.get("/admin/requests/0/replay").status_code == 404
        assert reader.get("/admin/requests/1/replay").status_code == 200


def test_snapshot_list_stats_and_overview_never_deepcopy_events(tmp_path):
    """Read projections repackage the snapshot; only add()/get() copy an event."""
    app = create_app(Settings(config_path=str(tmp_path / "missing.json"), user_auth=False))
    with TestClient(app) as client:
        store = app.state.decision_logs
        with patch("router.decision_log_store.deepcopy", wraps=deepcopy) as spy:
            asyncio.run(store.add(valid_event("kept")))
            assert spy.call_count == 1  # 写入时接管事件所有权
            spy.reset_mock()

            snapshot = asyncio.run(store.snapshot())
            assert [event["id"] for event in snapshot.events] == ["kept"]
            assert spy.call_count == 0

            for endpoint in ("/admin/requests/recent", "/admin/requests/stats",
                             "/admin/overview"):
                assert client.get(endpoint).status_code == 200
            assert spy.call_count == 0

            assert asyncio.run(store.get("kept"))["id"] == "kept"
            assert spy.call_count == 1
