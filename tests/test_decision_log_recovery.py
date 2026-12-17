"""One-shot VictoriaLogs startup recovery: latest window, merge, retry, cancel.

Every remote is a ``httpx.MockTransport`` fake; nothing here talks to a real
VictoriaLogs.  Recovery never re-inserts restored events, live writes are not
blocked by a pending query, and a failed/corrupt batch never loads partially.
"""
import asyncio
import json
from datetime import datetime, timedelta, timezone
from urllib.parse import parse_qs

import httpx
from fastapi.testclient import TestClient

from router.api.app import create_app
from router.config import Settings
from router.decision_events import build_decision_event, build_little_decision_event
from router.decision_log_delivery import CachedDecisionLogStore, VictoriaLogsSender
from router.decision_log_recovery import RETRY_DELAYS, VictoriaLogsRecovery
from router.decision_log_store import MemoryDecisionLogStore
from router.decision_log_store_victoria import VictoriaLogsDecisionLogStore
from tests.decision_fixtures import (
    async_test,
    decision_record,
    decision_snapshot,
    valid_event,
)


def event(event_id):
    item = valid_event(event_id)
    item["request"]["analysis_input"] = event_id
    return item


def make_remote(events):
    insert_requests = []
    rows = [{
        "_time": item["ts"],
        "_msg": json.dumps(item, ensure_ascii=False),
        "event_type": "routepilot.decision",
        "event_id": item["id"],
        "schema_version": item["schema_version"],
    } for item in reversed(events)]

    async def handler(request):
        if request.url.path == "/insert/jsonline":
            insert_requests.append(request)
            return httpx.Response(200)
        if request.url.path == "/select/logsql/query":
            form = parse_qs(request.content.decode("utf-8"))
            limit = int(form["limit"][0])
            body = "".join(json.dumps(row) + "\n" for row in rows[:limit])
            return httpx.Response(200, text=body)
        return httpx.Response(404)

    remote = VictoriaLogsDecisionLogStore(
        "http://logs.test",
        client=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
    )
    remote._test_insert_requests = insert_requests
    return remote


def remote_insert_requests(remote):
    return remote._test_insert_requests


async def wait_status(recovery, expected):
    for _ in range(1000):
        if recovery.status()["state"] == expected:
            return
        await asyncio.sleep(0)
    raise AssertionError(recovery.status())


def make_remote_with_handler(handler):
    return VictoriaLogsDecisionLogStore(
        "http://logs.test",
        client=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
    )


def row(item):
    return {
        "_time": item["ts"],
        "_msg": json.dumps(item, ensure_ascii=False),
        "event_type": "routepilot.decision",
        "event_id": item["id"],
        "schema_version": item["schema_version"],
    }


@async_test
async def test_recovery_loads_latest_without_reinserting():
    remote = make_remote([event("old-1"), event("old-2"), event("old-3")])
    cache = MemoryDecisionLogStore(cache_limit=2)
    recovery = VictoriaLogsRecovery(cache, remote)

    assert recovery.status()["completed_at"] == ""
    await recovery.start()
    await wait_status(recovery, "ready")
    completed_at = recovery.status()["completed_at"]
    snapshot = await cache.snapshot()

    assert [event["id"] for event in snapshot.events] == ["old-3", "old-2"]
    assert recovery.status()["restored_events"] == 2
    assert completed_at.endswith("+00:00")
    assert datetime.fromisoformat(completed_at).utcoffset() == timedelta(0)
    # 完成时间只在成功终态写入；关闭不会清空它。
    await recovery.aclose()
    assert recovery.status()["completed_at"] == completed_at
    assert remote_insert_requests(remote) == []
    await remote.aclose()


@async_test
async def test_live_events_written_during_a_blocked_query_take_precedence():
    entered, release = asyncio.Event(), asyncio.Event()
    insert_requests = []
    remote_old = event("old-1")
    remote_old["ts"] = "2026-11-25T10:00:00+08:00"
    remote_shared = event("shared")
    remote_shared["ts"] = "2026-11-25T10:00:01+08:00"
    remote_shared["request"]["analysis_input"] = "remote-shared-body"
    rows = [row(remote_shared), row(remote_old)]  # newest first

    async def handler(request):
        if request.url.path == "/insert/jsonline":
            insert_requests.append(request)
            return httpx.Response(200)
        if request.url.path == "/select/logsql/query":
            entered.set()
            await release.wait()
            return httpx.Response(
                200, text="".join(json.dumps(item) + "\n" for item in rows))
        return httpx.Response(404)

    remote = make_remote_with_handler(handler)
    store = CachedDecisionLogStore(
        cache_limit=3, sender=VictoriaLogsSender(remote))
    await store.start()
    try:
        await asyncio.wait_for(entered.wait(), 1)

        live_shared = event("shared")
        live_shared["ts"] = "2026-11-25T10:00:05+08:00"
        live_shared["request"]["analysis_input"] = "live-shared-body"
        live_new = event("live-new")
        live_new["ts"] = "2026-11-25T10:00:06+08:00"
        await store.add(live_shared)
        await store.add(live_new)

        release.set()
        await wait_status(store.recovery, "ready")
        snapshot = await store.snapshot()

        assert [item["id"] for item in snapshot.events] == [
            "live-new", "shared", "old-1"]
        # 实时 shared 事件优先，远端同 ID 正文不覆盖它。
        assert snapshot.events[1]["request"]["analysis_input"] == "live-shared-body"
        # 远端旧事件只补剩余预算：一个恢复事件存活。
        assert store.recovery.status()["restored_events"] == 1
    finally:
        release.set()
        await store.aclose()

    delivered = [
        json.loads(json.loads(request.content)["_msg"])["id"]
        for request in insert_requests]
    assert delivered == ["shared", "live-new"]
    assert remote._client.is_closed


@async_test
async def test_failed_query_retries_until_an_empty_result_is_loaded():
    delays = []
    responses = [httpx.Response(503), httpx.Response(200, text="")]

    async def handler(request):
        if request.url.path == "/select/logsql/query":
            return responses.pop(0)
        return httpx.Response(200)

    async def fake_sleep(seconds):
        delays.append(seconds)

    remote = make_remote_with_handler(handler)
    cache = MemoryDecisionLogStore(cache_limit=2)
    recovery = VictoriaLogsRecovery(cache, remote, sleep=fake_sleep)
    await recovery.start()
    try:
        await wait_status(recovery, "ready")
        assert delays == [1]
        assert recovery.status()["attempts"] == 2
        assert recovery.status()["restored_events"] == 0
        assert recovery.status()["last_error"] == ""
        assert (await cache.snapshot()).events == ()
    finally:
        await recovery.aclose()
        await remote.aclose()


@async_test
async def test_a_corrupted_batch_loads_nothing_even_if_other_rows_are_valid():
    delays = []
    corrupt = event("from-corrupt-batch")
    corrupt["graph"]["api_key"] = "secret-never-logged"
    recovered = event("after-retry")
    calls = []

    async def handler(request):
        if request.url.path == "/select/logsql/query":
            calls.append(request)
            if len(calls) == 1:
                body = "".join(
                    json.dumps(item) + "\n"
                    for item in (row(event("from-corrupt-batch")), row(corrupt)))
            else:
                body = json.dumps(row(recovered)) + "\n"
            return httpx.Response(200, text=body)
        return httpx.Response(200)

    async def fake_sleep(seconds):
        delays.append(seconds)

    remote = make_remote_with_handler(handler)
    cache = MemoryDecisionLogStore(cache_limit=5)
    recovery = VictoriaLogsRecovery(cache, remote, sleep=fake_sleep)
    await recovery.start()
    try:
        await wait_status(recovery, "ready")
        # 第一批含合法行也整体作废；重试后的合法批次才装入。
        assert [item["id"] for item in (await cache.snapshot()).events] == [
            "after-retry"]
        assert recovery.status()["attempts"] == 2
        assert recovery.status()["restored_events"] == 1
        assert delays == [1]
    finally:
        await recovery.aclose()
        await remote.aclose()


@async_test
async def test_cancellation_leaves_the_remote_client_open():
    entered, release = asyncio.Event(), asyncio.Event()

    async def handler(request):
        if request.url.path == "/select/logsql/query":
            entered.set()
            await release.wait()
            return httpx.Response(200, text="")
        return httpx.Response(200)

    remote = make_remote_with_handler(handler)
    cache = MemoryDecisionLogStore(cache_limit=3)
    recovery = VictoriaLogsRecovery(cache, remote)
    await recovery.start()
    try:
        await asyncio.wait_for(entered.wait(), 1)
        await asyncio.wait_for(recovery.aclose(), 1)
        assert recovery.status()["state"] == "stopped"
        assert recovery.status()["completed_at"] == ""
        # 客户端归 sender 所有：恢复任务先退出，绝不提前关闭它。
        assert not remote._client.is_closed
    finally:
        release.set()
        await recovery.aclose()
        await remote.aclose()
    assert remote._client.is_closed


@async_test
async def test_retry_delays_back_off_to_thirty_seconds_and_stay_there(caplog):
    delays = []
    done = asyncio.Event()

    async def handler(request):
        raise httpx.ConnectError("never log me: secret analysis text")

    async def fake_sleep(seconds):
        delays.append(seconds)
        if len(delays) >= len(RETRY_DELAYS) + 1:
            done.set()
            await asyncio.Event().wait()

    remote = make_remote_with_handler(handler)
    cache = MemoryDecisionLogStore(cache_limit=2)
    recovery = VictoriaLogsRecovery(cache, remote, sleep=fake_sleep)
    await recovery.start()
    try:
        await asyncio.wait_for(done.wait(), 1)
        assert delays == [1, 2, 5, 10, 30, 30]
        assert recovery.status()["attempts"] == 6
        assert recovery.status()["state"] == "failed_waiting"
        assert recovery.status()["last_error"] == "DecisionLogStoreUnavailable"
        assert recovery.status()["completed_at"] == ""
        assert "never log me" not in caplog.text
        assert "secret analysis text" not in caplog.text
    finally:
        await asyncio.wait_for(recovery.aclose(), 1)
        await remote.aclose()


@async_test
async def test_status_completion_time_is_a_utc_iso_timestamp():
    remote = make_remote([])
    cache = MemoryDecisionLogStore(cache_limit=2)
    recovery = VictoriaLogsRecovery(cache, remote)

    assert recovery.status()["completed_at"] == ""
    await recovery.start()
    try:
        await wait_status(recovery, "ready")
        value = recovery.status()["completed_at"]
    finally:
        await recovery.aclose()
        await remote.aclose()

    parsed = datetime.fromisoformat(value)
    assert parsed.tzinfo is not None
    assert parsed.utcoffset() == timedelta(0)
    # 与 loaded_at 同一口径：UTC、秒级精度、+00:00 后缀。
    assert value.endswith("+00:00") and len(value) == 25


@async_test
async def test_memory_mode_creates_no_recovery_task():
    before = len(asyncio.all_tasks())
    store = CachedDecisionLogStore(cache_limit=5)
    assert store.recovery is None

    await store.start()

    assert len(asyncio.all_tasks()) == before
    await store.aclose()


def restored_event(event_id, *, analysis_input, failed):
    """One complete schema-5 event as the kernel would have stored it."""
    overrides = {"analysis_input": analysis_input}
    if failed:
        overrides.update({
            "error_class": "no_available_backend", "model": None,
            "upstream_model": None, "target_id": None,
            "trace": [{"event": "routing_error", "stage": "schedule",
                       "error_class": "no_available_backend", "message": "none"}],
        })
    return build_decision_event(
        decision_record(event_id, **overrides), decision_snapshot(),
        token_id=None, token_name="", requested_model="auto",
        request_facts={"has_tool_history": False})


def test_recovered_success_and_failure_replays_show_only_the_analysis_input(tmp_path):
    """恢复回来的成功/失败事件都只回放 ``analysis_input``，不重投递。

    恢复批次里的请求正文是窗口裁剪后的分析输入；列表/回放只暴露 schema 5 的
    ``request`` 字段（含完整 ``request_facts``），因此都只能看到这个值。
    """
    windowed = "开头背景…（已截断 2400 字）…结尾诉求"
    completed = restored_event(
        "restored-completed", analysis_input=windowed, failed=False)
    failed = restored_event("restored-failed", analysis_input=windowed, failed=True)

    async def restore():
        remote = make_remote([completed, failed])  # oldest → newest
        cache = MemoryDecisionLogStore(cache_limit=5)
        recovery = VictoriaLogsRecovery(cache, remote)
        await recovery.start()
        try:
            await wait_status(recovery, "ready")
            assert recovery.status()["restored_events"] == 2
            # 恢复只并入缓存：恢复事件绝不重新投递。
            assert remote_insert_requests(remote) == []
        finally:
            await recovery.aclose()
            await remote.aclose()
        return cache

    cache = asyncio.run(restore())
    app = create_app(
        Settings(config_path=str(tmp_path / "missing.json"), user_auth=False), decision_logs=cache)
    with TestClient(app) as client:
        recent = client.get("/admin/requests/recent").json()["requests"]
        assert {item["id"] for item in recent} == {
            "restored-completed", "restored-failed"}
        assert {item["analysis_input"] for item in recent} == {windowed}

        for event_id, status in (("restored-completed", "completed"),
                                 ("restored-failed", "routing_error")):
            response = client.get(f"/admin/requests/{event_id}/replay")
            assert response.status_code == 200, response.text
            replay = response.json()
            assert replay["decision"]["status"] == status
            assert replay["request"]["analysis_input"] == windowed
            # 硬编码 schema 5 请求字段：多一个 ``text``/``messages`` 就失败
            # （从生产常量取键集会让「新增字段」同时改两边而永远绿）。
            assert set(replay["request"]) == {
                "analysis_input", "requested_model", "token_id", "token_name",
                "session_hash", "request_facts"}
            assert replay["request"]["request_facts"] == {
                "has_tool_history": False}
            assert "text" not in replay["request"]
            assert "messages" not in replay["request"]


def test_recovered_little_event_is_listed_but_not_replayable(tmp_path):
    full = restored_event("restored-full", analysis_input="full", failed=False)
    little = build_little_decision_event(
        restored_event("restored-little", analysis_input="界" * 120, failed=False))
    remote = make_remote([little, full])
    store = CachedDecisionLogStore(
        cache_limit=5, sender=VictoriaLogsSender(remote, level="little"))
    app = create_app(
        Settings(config_path=str(tmp_path / "missing.json"), user_auth=False), decision_logs=store)

    with TestClient(app) as client:
        recent = client.get("/admin/requests/recent")
        assert recent.status_code == 200
        records = {item["id"]: item for item in recent.json()["requests"]}
        assert records["restored-full"]["can_replay"] is True
        assert "replay_url" not in records["restored-full"]
        assert records["restored-little"]["can_replay"] is False
        assert "replay_url" not in records["restored-little"]
        assert records["restored-little"]["analysis_input"] == "界" * 100
        assert client.get("/admin/requests/restored-full/replay").status_code == 200
        assert client.get("/admin/requests/restored-little/replay").status_code == 404
        overview = client.get("/admin/overview")
        assert overview.status_code == 200
        assert overview.json()["total"] == 2

    assert remote_insert_requests(remote) == []
