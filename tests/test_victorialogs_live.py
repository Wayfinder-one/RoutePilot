"""真实 VictoriaLogs 重启恢复验收（默认跳过，绝不清理远端数据）。

设置 ``ROUTER_VICTORIALOGS_TEST_URL``（可选 ``ROUTER_VICTORIALOGS_USERNAME`` /
``ROUTER_VICTORIALOGS_PASSWORD``）后运行；未设置时本模块整体 skip。测试只用带
随机前缀的事件，不打印正文或凭据，也不删除任何远端日志：远端保留全部事件、
每条 ID 只出现一次，恢复侧按缓存预算只装入最近 3 条。

两个用例分别覆盖：全量事件的重启恢复，以及 ``full`` + ``little`` 混合历史
的重启恢复（最近三条 schema 为 ``[6, 6, 5]``，只有完整事件可回放）。
"""
import asyncio
import os
import uuid
from datetime import datetime, timedelta

import pytest

from router.decision_events import supports_decision_replay
from router.decision_log_delivery import CachedDecisionLogStore, VictoriaLogsSender
from router.decision_log_store_victoria import VictoriaLogsDecisionLogStore
from tests.decision_fixtures import async_test, valid_event

URL = os.environ.get("ROUTER_VICTORIALOGS_TEST_URL", "")
pytestmark = pytest.mark.skipif(not URL, reason="real VictoriaLogs URL is not configured")


def remote():
    return VictoriaLogsDecisionLogStore(
        URL,
        username=os.environ.get("ROUTER_VICTORIALOGS_USERNAME", ""),
        password=os.environ.get("ROUTER_VICTORIALOGS_PASSWORD", ""),
    )


async def wait_ready(store, timeout=30):
    deadline = asyncio.get_running_loop().time() + timeout
    while True:
        if store.recovery.status()["state"] == "ready":
            return
        if asyncio.get_running_loop().time() >= deadline:
            raise AssertionError(store.recovery.status())
        await asyncio.sleep(0.1)


async def wait_visible(*event_ids):
    expected = set(event_ids)
    probe = remote()
    try:
        for _ in range(30):
            visible = await probe.load_recent(20)
            if expected <= {event["id"] for event in visible}:
                return
            await asyncio.sleep(1)
        raise AssertionError("VictoriaLogs did not make all events visible")
    finally:
        await probe.aclose()


@async_test
async def test_real_victorialogs_restart_restores_without_duplicate_insert():
    prefix = "smoke-" + uuid.uuid4().hex
    first_remote = remote()
    # 第二个参数是 cache_bytes_limit，发送器必须用关键字传入（设计 §7.1 双预算）。
    first = CachedDecisionLogStore(3, sender=VictoriaLogsSender(first_remote))
    base = datetime.now().astimezone()
    try:
        await first.start()
        for index in range(5):
            event = valid_event(f"{prefix}-{index}")
            event["ts"] = (base + timedelta(seconds=index)).isoformat(timespec="seconds")
            await first.add(event)
    finally:
        await first.aclose()

    await wait_visible(f"{prefix}-4")

    second_remote = remote()
    second = CachedDecisionLogStore(3, sender=VictoriaLogsSender(second_remote))
    try:
        await second.start()
        await wait_ready(second)
        snapshot = await second.snapshot()
        assert [event["id"] for event in snapshot.events] == [
            f"{prefix}-4", f"{prefix}-3", f"{prefix}-2",
        ]
    finally:
        await second.aclose()

    verifier = remote()
    try:
        rows = await verifier.load_recent(20)
        ids = [event["id"] for event in rows if event["id"].startswith(prefix)]
        assert len(ids) == len(set(ids)) == 5
    finally:
        await verifier.aclose()


@async_test
async def test_real_victorialogs_little_mixed_restart_without_duplicate_insert():
    prefix = "little-smoke-" + uuid.uuid4().hex
    base = datetime.now().astimezone()

    full_remote = remote()
    full_store = CachedDecisionLogStore(3, sender=VictoriaLogsSender(full_remote))
    try:
        await full_store.start()
        full_event = valid_event(f"{prefix}-full")
        full_event["ts"] = base.isoformat(timespec="seconds")
        await full_store.add(full_event)
    finally:
        await full_store.aclose()

    little_remote = remote()
    little_store = CachedDecisionLogStore(
        3, sender=VictoriaLogsSender(little_remote, level="little"))
    try:
        await little_store.start()
        for index in range(2):
            event = valid_event(f"{prefix}-little-{index}")
            event["request"]["analysis_input"] = "界" * 120
            event["ts"] = (base + timedelta(seconds=index + 1)).isoformat(
                timespec="seconds")
            await little_store.add(event)
    finally:
        await little_store.aclose()

    await wait_visible(
        f"{prefix}-full", f"{prefix}-little-0", f"{prefix}-little-1")
    restarted_remote = remote()
    restarted = CachedDecisionLogStore(
        3, sender=VictoriaLogsSender(restarted_remote, level="little"))
    try:
        await restarted.start()
        await wait_ready(restarted)
        events = [event for event in (await restarted.snapshot()).events
                  if event["id"].startswith(prefix)]
        assert [event["id"] for event in events] == [
            f"{prefix}-little-1", f"{prefix}-little-0", f"{prefix}-full"]
        assert [event["schema_version"] for event in events] == [6, 6, 5]
        assert [supports_decision_replay(event) for event in events] == [
            False, False, True]
        assert all(len(event["request"]["analysis_input"]) <= 100
                   for event in events if event["schema_version"] == 6)
        # 完整与精简事件都携带同一份严格事实对象。
        assert [event["request"]["request_facts"] for event in events] == [
            {"has_tool_history": False}] * 3
    finally:
        await restarted.aclose()

    verifier = remote()
    try:
        rows = await verifier.load_recent(20)
        ids = [event["id"] for event in rows if event["id"].startswith(prefix)]
        assert len(ids) == len(set(ids)) == 3
    finally:
        await verifier.aclose()
