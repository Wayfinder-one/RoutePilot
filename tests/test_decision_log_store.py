"""外围 20 条完整决策事件内存日志：容量、易失与回放来源。

Global Constraint 4/5/6：内核只输出事件；外围把通过校验的完整事件放进受条数/
字节双预算约束的内存缓存，不写任何存储、重启不恢复、超限淘汰最旧事件；回放只读
同一条事件里的 ``graph``/``trace``/``request``，不依赖当前图或任何快照表。

存储接口是异步的（Memory / Cached 同一契约，VictoriaLogs 是低层传输适配）：
纯 store 用例用 ``tests.decision_fixtures.async_test`` 包成协程；通过
``TestClient`` 走端点的用例保持同步，只有直接读 store 的断言用
``asyncio.run`` 适配。
"""

import asyncio
import json
from pathlib import Path
import sys
import threading
import time
from collections import deque

import pytest
from fastapi.testclient import TestClient

import router.decision_log_store as decision_log_store_module
from router.api.app import create_app
from router.api.internal_app import create_internal_app, create_service_apps
from router.api.routes_logs import CONF_BUCKETS
from router.decision_events import (
    build_decision_event,
    build_little_decision_event,
    encode_decision_event,
    encode_stored_decision_event,
    replay_payload,
    summary_payload,
)
from router.decision_log_limits import DEFAULT_CACHE_BYTES_LIMIT
from router.decision_log_store import STORE_LIMIT, MemoryDecisionLogStore
from tests.decision_fixtures import (
    async_test,
    decision_record,
    decision_snapshot,
    valid_event,
)
from tests.routing_fixtures import (
    install_graph,
    remove_graph,
    split_app_for,
    test_settings,
    tree_dict,
)


def _event(event_id, *, ts="2026-11-25T10:00:00+08:00", model="fast",
           sticky_hit=0, top=0.9):
    """One valid decision event with the list/overview facts varied."""
    event = valid_event(id=event_id)
    event["ts"] = ts
    event["decision"]["model"] = model
    event["decision"]["sticky_hit"] = sticky_hit
    event["jev"]["top"] = top
    return event


def _receive(client, event):
    return client.post("/internal/v1/decision-logs", json=event)


def _service_apps(tmp_path, **overrides):
    """Public console app + internal receiver app sharing one decision-log store."""
    # 会话门不是本文件用例钉的目标（门由 test_admin_open.py/test_admin.py 钉住）：
    # user_auth=False 保持企业版用例对 /admin 的原始访问方式。
    settings = test_settings(tmp_path, user_auth=False, **overrides)
    # Existing twenty-event contract cases now explicitly configure that window.
    config = Path(settings.config_path)
    if not config.exists():
        config.write_text(json.dumps({"logging": {"cache_limit": 20}}), encoding="utf-8")
    return create_service_apps(settings)


def _clients(tmp_path, **overrides):
    public_app, internal_app = _service_apps(tmp_path, **overrides)
    return public_app, internal_app, TestClient(public_app), TestClient(internal_app)


def _internal_client_for(public_app):
    """Internal receiver app over the public app's store (for split_app fixtures)."""
    return TestClient(create_internal_app(public_app.state.decision_logs))


# 同步测试/线程里调用异步 store 的统一桥：每次调用一个独立事件循环。
def _add(store, event):
    asyncio.run(store.add(event))


def _events(store):
    """Newest-first retained events from one stable snapshot."""
    return list(asyncio.run(store.snapshot()).events)


def _get(store, event_id):
    return asyncio.run(store.get(event_id))


def _stats(store):
    return asyncio.run(store.stats())


@async_test
async def test_store_keeps_only_twenty_complete_events():
    store = MemoryDecisionLogStore(cache_limit=20)
    for index in range(21):
        await store.add(valid_event(id=f"e{index}"))
    assert [item["id"] for item in (await store.snapshot()).events] == [
        f"e{i}" for i in range(20, 0, -1)]
    assert await store.get("e0") is None
    assert (await store.get("e1"))["graph"]["id"] == "main"
    assert list((await MemoryDecisionLogStore(cache_limit=20).snapshot()).events) == []


@async_test
async def test_restore_prefers_full_duplicate_and_accounts_for_each_actual_schema():
    full = _event("shared", ts="2026-11-25T10:00:00+08:00")
    newer_little = build_little_decision_event(
        _event("shared", ts="2026-11-25T10:00:05+08:00"))
    only_little = build_little_decision_event(
        _event("only-little", ts="2026-11-25T10:00:03+08:00"))
    cache = MemoryDecisionLogStore(cache_limit=5)

    restored = await cache.merge_restored([newer_little, full, only_little])
    snapshot = await cache.snapshot()
    by_id = {event["id"]: event for event in snapshot.events}

    assert restored == 2
    assert by_id["shared"] == full
    assert by_id["shared"]["schema_version"] == 5
    assert by_id["only-little"]["schema_version"] == 6
    assert snapshot.ring_bytes == sum(
        len(encode_stored_decision_event(event)) for event in snapshot.events)


@async_test
async def test_live_full_event_wins_over_restored_little_duplicate():
    live = _event("shared-live")
    remote_little = build_little_decision_event(_event("shared-live"))
    cache = MemoryDecisionLogStore(cache_limit=5)
    await cache.add(live)

    assert await cache.merge_restored([remote_little]) == 0
    assert (await cache.get("shared-live")) == live


@async_test
async def test_replay_uses_graph_inside_same_log_event(tmp_path):
    store = MemoryDecisionLogStore(cache_limit=20)
    event = valid_event(id="replay-me")
    event["graph"]["name"] = "日志里的旧图"
    await store.add(event)
    replay = replay_payload(await store.get("replay-me"))
    assert replay["tree"]["name"] == "日志里的旧图"
    assert replay["trace"] == event["trace"]
    assert replay["request"]["analysis_input"] == event["request"]["analysis_input"]


@async_test
async def test_store_rejects_invalid_events_and_keeps_existing_ones():
    store = MemoryDecisionLogStore(cache_limit=20)
    await store.add(valid_event(id="kept"))
    broken = valid_event(id="broken")
    del broken["graph"]
    with pytest.raises(ValueError, match="graph"):
        await store.add(broken)
    secret = valid_event(id="secret")
    secret["graph"]["jev"]["api_key"] = "must-not-enter-the-log"
    with pytest.raises(ValueError, match="secret"):
        await store.add(secret)
    assert [item["id"] for item in (await store.snapshot()).events] == ["kept"]


@async_test
async def test_store_rejects_structurally_incomplete_events():
    """Design §7.2: required fields are validated before the deque insert."""
    store = MemoryDecisionLogStore(cache_limit=20)
    # 评审探针：只有 schema/type/graph={} 的事件此前会被当成“完整事件”收下。
    probe = {"schema_version": 1, "event_type": "routepilot.decision", "graph": {}}
    with pytest.raises(ValueError):
        await store.add(probe)
    no_request = valid_event(id="incomplete")
    del no_request["request"]
    with pytest.raises(ValueError, match="request"):
        await store.add(no_request)
    assert list((await store.snapshot()).events) == []


def test_receiver_rejects_incomplete_events_and_keeps_the_log_readable(tmp_path):
    public_app, _, public_client, internal_client = _clients(tmp_path)
    assert _receive(internal_client, _event("good-before-probe")).status_code == 200
    # 坏事件：422 且不进入 deque，已保留事件与读取端点都不受影响。
    probe = {"schema_version": 1, "event_type": "routepilot.decision", "graph": {}}
    assert _receive(internal_client, probe).status_code == 422
    listed = public_client.get("/admin/requests/recent")
    assert listed.status_code == 200
    assert [item["id"] for item in listed.json()["requests"]] == ["good-before-probe"]
    assert public_client.get(
        "/admin/requests/good-before-probe/replay").status_code == 200
    assert [event["id"] for event in asyncio.run(
        public_app.state.decision_logs.snapshot()).events] == ["good-before-probe"]


@async_test
async def test_stored_event_is_not_mutated_by_a_later_outcome_refresh():
    """The memory event is a decision-time snapshot, not a live record alias.

    The transitional peripheral bridge stores the event before the execution
    result is appended to the same request record; the retained replay must keep
    the decision-time trace (the kernel emits no execution result at all).
    """
    record = decision_record("immutable")
    store = MemoryDecisionLogStore(cache_limit=20)
    await store.add(build_decision_event(
        record, decision_snapshot(), token_id=None, token_name="",
        requested_model="auto",
        request_facts={"has_tool_history": False}))
    before = list((await store.get("immutable"))["trace"])
    record["trace"].append({"event": "request_outcome", "phase": "outcome"})
    assert (await store.get("immutable"))["trace"] == before


@async_test
async def test_add_returns_the_managed_event_after_one_deep_copy(monkeypatch):
    """所有权契约：深拷贝一次、写入并返回缓存持有的那个受管事件。"""
    copies = []
    original = decision_log_store_module.deepcopy

    def counting(value):
        copies.append(value)
        return original(value)

    monkeypatch.setattr(decision_log_store_module, "deepcopy", counting)
    store = MemoryDecisionLogStore(cache_limit=20)
    event = valid_event(id="owned")
    managed = await store.add(event)

    assert len(copies) == 1
    assert managed is not event
    assert managed is (await store.snapshot()).events[0]
    # get() 仍然只为单条回放深拷贝一份独立副本。
    assert await store.get("owned") is not managed
    event["graph"]["name"] = "mutated after acceptance"
    assert (await store.get("owned"))["graph"]["name"] != "mutated after acceptance"


@async_test
async def test_snapshot_is_newest_first():
    store = MemoryDecisionLogStore(cache_limit=20)
    for index in range(5):
        await store.add(valid_event(id=f"e{index}"))
    assert [item["id"] for item in (await store.snapshot()).events] == [
        "e4", "e3", "e2", "e1", "e0"]
    assert (await store.snapshot()).stats()["ring_size"] == 5


def test_summary_projection_never_ships_the_embedded_graph():
    event = _event("summary-1")
    summary = summary_payload(event)
    assert summary["can_replay"] is True
    assert "replay_url" not in summary
    assert summary["analysis_input"] == event["request"]["analysis_input"]
    assert summary["outcome_state"] == "completed"
    assert summary["model"] == "fast"
    assert summary["trace"] == event["trace"]
    assert "graph" not in summary and "root" not in summary and "canvas" not in summary


def test_little_summary_reports_can_replay_false_and_has_no_replay_url():
    compact = build_little_decision_event(_event("little-summary"))
    summary = summary_payload(compact)

    assert summary["id"] == "little-summary"
    assert summary["can_replay"] is False
    assert summary["detail_level"] == "little"
    assert summary["trace"] == compact["trace"]
    assert summary["answers"] == {} and summary["node_labels"] == {}
    assert "replay_url" not in summary
    assert "graph" not in summary


def test_replay_projection_is_the_complete_single_event():
    event = _event("replay-1")
    replay = replay_payload(event)
    assert set(replay) == {
        "request_id", "tree", "trace", "request", "decision", "answers", "node_labels"}
    assert replay["request_id"] == "replay-1"
    assert replay["tree"] == event["graph"]
    assert replay["request"] == event["request"]
    assert replay["decision"] == event["decision"]


def test_receiver_stores_the_event_without_a_console_login(tmp_path):
    _, _, public_client, internal_client = _clients(tmp_path)
    # The management surface has no RoutePilot login: read it directly.
    event = _event("from-kernel")
    response = _receive(internal_client, event)
    assert response.status_code == 200, response.text
    listed = public_client.get("/admin/requests/recent").json()
    assert [item["id"] for item in listed["requests"]] == ["from-kernel"]


def test_receiver_rejects_malformed_events_without_storing(tmp_path, monkeypatch):
    public_app, _, _, internal_client = _clients(tmp_path)
    # 非法 JSON 与非法事件同属 422：接收端只用 decode_decision_event 解码。
    assert internal_client.post(
        "/internal/v1/decision-logs", content=b"{not json",
        headers={"content-type": "application/json"}).status_code == 422
    assert internal_client.post(
        "/internal/v1/decision-logs", json=[]).status_code == 422
    assert internal_client.post(
        "/internal/v1/decision-logs", json={"event_type": "routepilot.other"}
    ).status_code == 422
    secret = _event("secret-event")
    secret["graph"]["jev"]["api_key"] = "must-not-enter-the-log"
    assert _receive(internal_client, secret).status_code == 422
    assert asyncio.run(public_app.state.decision_logs.snapshot()).events == ()
    # 请求大小上限：内核事件内嵌整图，但不能成为无界接收器。
    monkeypatch.setattr("router.api.routes_logs.MAX_DECISION_EVENT_BYTES", 32)
    assert _receive(internal_client, _event("too-large")).status_code == 413
    assert asyncio.run(public_app.state.decision_logs.snapshot()).events == ()


def test_receiver_accepts_schema5_extension_fields(tmp_path):
    _, _, public_client, internal_client = _clients(tmp_path)
    event = _event("extended-input")
    event["decision"]["future_field"] = {"keep": True}
    event["jev"]["future_field"] = 1.5

    assert _receive(internal_client, event).status_code == 200
    listed = public_client.get("/admin/requests/recent").json()["requests"]
    assert [item["id"] for item in listed] == ["extended-input"]


def test_internal_receiver_still_rejects_little_events(tmp_path):
    _, _, public_client, internal_client = _clients(tmp_path)
    compact = build_little_decision_event(_event("little-input"))

    assert _receive(internal_client, compact).status_code == 422
    assert public_client.get("/admin/requests/recent").json()["requests"] == []


def test_recent_returns_summaries_with_presenter_fields(tmp_path):
    _, _, public_client, internal_client = _clients(tmp_path)
    for index in range(2):
        assert _receive(internal_client, _event(f"recent-{index}")).status_code == 200
    response = public_client.get("/admin/requests/recent")
    assert response.status_code == 200
    body = response.json()
    assert [item["id"] for item in body["requests"]] == ["recent-1", "recent-0"]
    first = body["requests"][0]
    assert first["can_replay"] is True
    assert "replay_url" not in first
    assert "graph" not in first and "root" not in first
    assert '"canvas"' not in response.text
    # 列表仍带页面需要的展示字段（presenter 生成，不在事件里存两份）。
    assert first["route_label"] == {"zh": "目标命中", "en": "Target selected"}
    assert [pair[0]["en"] for pair in first["metrics"]] == [
        "Decision time", "Decision model time", "Waves"]
    assert [pair[0]["en"] for pair in first["fields"]][:2] == [
        "Request ID", "Decision group"]


def test_replay_serves_the_events_own_graph_after_the_current_graph_moved(tmp_path):
    app = split_app_for(tmp_path, settings=test_settings(tmp_path, user_auth=False))
    install_graph(app.test_kernel, tree_dict(
        "main", enabled=True, default=True, root_token_id=5))
    client = TestClient(app)
    internal_client = _internal_client_for(app)

    logged = _event("old-graph")
    logged["graph"]["name"] = "日志里的旧图"
    # 内核事件只投递到独立内部监听，绝不经过公开控制台监听。
    assert _receive(internal_client, logged).status_code == 200

    # 当前图后来被修改（经外围代理写入内核）：历史回放仍只读日志事件里的旧图。
    current = client.get("/admin/trees/main").json()["tree"]
    moved = client.put("/admin/trees/main", json={
        "name": "后来的当前图",
        "base_document_sha256": current["document_sha256"],
    })
    assert moved.status_code == 200, moved.text
    # 当前图确实已经改了：回放若读当前图就必然拿到新名字。
    assert client.get("/admin/trees/main").json()["tree"]["name"] == "后来的当前图"

    replay = client.get("/admin/requests/old-graph/replay")
    assert replay.status_code == 200, replay.text
    body = replay.json()
    # 回放只读事件里的旧图，绝不读当前图或任何快照表。
    assert body["tree"]["name"] == "日志里的旧图"
    assert body["tree"] == logged["graph"]
    assert body["trace"] == logged["trace"]
    assert body["request"]["analysis_input"] == logged["request"]["analysis_input"]


def test_replay_survives_deleting_the_current_graph(tmp_path):
    """Spec §4.3: 当前图被删除后，回放仍返回事件内嵌的旧图。"""
    app = split_app_for(tmp_path, settings=test_settings(tmp_path, user_auth=False))
    install_graph(app.test_kernel, tree_dict(
        "main", enabled=True, default=True, root_token_id=5))
    client = TestClient(app)
    internal_client = _internal_client_for(app)

    logged = _event("deleted-graph")
    logged["graph"]["name"] = "已删除前的图"
    assert _receive(internal_client, logged).status_code == 200

    remove_graph(app.test_kernel, "main")
    assert client.get("/admin/trees/main").status_code == 404

    replay = client.get("/admin/requests/deleted-graph/replay")
    assert replay.status_code == 200, replay.text
    body = replay.json()
    assert body["tree"] == logged["graph"]
    assert body["tree"]["name"] == "已删除前的图"
    assert body["trace"] == logged["trace"]


def test_evicted_and_unknown_replays_are_404(tmp_path):
    _, _, public_client, internal_client = _clients(tmp_path)
    for index in range(21):
        assert _receive(internal_client, _event(f"e{index}")).status_code == 200
    assert public_client.get("/admin/requests/e0/replay").status_code == 404
    assert public_client.get("/admin/requests/e1/replay").status_code == 200
    missing = public_client.get("/admin/requests/never-existed/replay")
    assert missing.status_code == 404
    assert missing.json() == {"detail": "unknown request"}


def test_restart_clears_the_memory_decision_logs(tmp_path):
    settings = test_settings(tmp_path, user_auth=False)
    public_app, internal_app = create_service_apps(settings)
    first_public = TestClient(public_app)
    first_internal = TestClient(internal_app)
    assert _receive(first_internal, _event("volatile")).status_code == 200
    assert first_public.get("/admin/requests/volatile/replay").status_code == 200
    # 同一目录重启：日志只存在内存，重启即清空，绝不从任何存储恢复。
    restarted = TestClient(create_app(settings))
    assert restarted.get("/admin/requests/recent").json()["requests"] == []
    assert restarted.get("/admin/requests/volatile/replay").status_code == 404


def test_overview_only_counts_the_retained_events(tmp_path):
    _, _, public_client, internal_client = _clients(tmp_path)
    for event in (
        _event("d1", ts="2026-11-24T10:00:00+08:00", model="fast", sticky_hit=1),
        _event("d2", ts="2026-11-25T10:00:00+08:00", model="fast"),
        _event("d3", ts="2026-11-25T11:00:00+08:00", model="strong", top=0.2),
    ):
        assert _receive(internal_client, event).status_code == 200
    overview = public_client.get("/admin/overview").json()
    assert overview["total"] == 3
    assert overview["sticky"] == 1
    assert overview["daily"] == [
        {"d": "2026-11-24", "count": 1}, {"d": "2026-11-25", "count": 2}]
    assert overview["routes"] == [
        {"model": "fast", "count": 2}, {"model": "strong", "count": 1}]
    assert "confidence_since" in overview
    assert sum(bucket["count"] for bucket in overview["confidence"]) == 3
    # 第 21 条淘汰最旧事件后，统计只覆盖当前保留的 20 条。
    for index in range(19):
        assert _receive(internal_client, _event(f"roll-{index}")).status_code == 200
    retained = public_client.get("/admin/overview").json()
    assert retained["total"] == 20
    assert retained["daily"] == [{"d": "2026-11-25", "count": 20}]

    stats = public_client.get("/admin/requests/stats").json()
    assert stats["ring_size"] == 20
    assert stats["ring_limit"] == 20


def test_changes_endpoint_reads_the_peripheral_audit_ledger(tmp_path):
    """开源保留（spec §4.3.2/§4.3.4）：``/admin/changes`` 读 SQLite 审计账本。

    企业版没有 SQLite、也就没有这个端点；但合并后的开源外围必须保留审计读侧
    （基线 README 的公开 API 表与 test_admin_models 的审计断言都依赖它）。
    决策日志（/admin/requests/*）只读内存窗口，与本端点互不相干。
    """
    _, _, public_client, _ = _clients(tmp_path)
    response = public_client.get("/admin/changes")
    assert response.status_code == 200, response.text
    assert isinstance(response.json()["changes"], list)


def test_receiver_is_isolated_on_the_internal_listener(tmp_path):
    """I5: the kernel feed lives on its own app/listener, never on the console."""
    public_app, internal_app, public_client, internal_client = _clients(tmp_path)
    # 公开控制台监听上根本没有接收口：路径级隔离，而不是靠 401 挡。
    assert public_client.post(
        "/internal/v1/decision-logs", json=_event("host-injection")).status_code == 404
    assert public_client.get("/internal/v1/decision-logs").status_code == 404
    # 内部监听只有接收口和 /healthz：没有控制台、没有 /admin、没有 /v1。
    assert internal_client.get("/healthz").json() == {"ok": True}
    assert internal_client.get("/console/index.html").status_code == 404
    assert internal_client.get("/admin/requests/recent").status_code == 404
    assert internal_client.get("/v1/models").status_code == 404
    # 两个应用共享同一个内存 store：公开面仍能读内部接收的事件。
    assert public_app.state.decision_logs is internal_app.state.decision_logs
    assert _receive(internal_client, _event("from-kernel")).status_code == 200
    listed = public_client.get("/admin/requests/recent").json()["requests"]
    assert [item["id"] for item in listed] == ["from-kernel"]
    assert public_client.get("/admin/requests/from-kernel/replay").status_code == 200


# ---------------------------------------------------------------------------
# I4：add() 在事件循环接收端执行，snapshot()/get()/stats() 在 FastAPI 线程池执行；
# 第 21 条淘汰最旧事件时，读迭代可能撞上写淘汰而抛
# ``RuntimeError: deque mutated during iteration``。以下测试覆盖真实并发读写。
# ---------------------------------------------------------------------------


class _MutationWindowDeque(deque):
    """在迭代窗口中间打开一次真实可被并发 append 命中的空档。

    旧实现直接迭代 ``store._events``（无锁）：另一个线程在这个空档里 append
    并淘汰最旧事件，CPython 下一次 ``next()`` 就会抛
    ``RuntimeError: deque mutated during iteration``。新实现把整个读取投影放在
    store 锁内，写线程在窗口期间被挡住，因此迭代器不会失效。

    这是对私有 ``_events`` 的测试探针（生产代码无此子类）：它把旧竞态放大成
    确定性复现，因为小 deque 的纯 C 迭代窗口短到难以稳定命中。
    """

    def __init__(self):
        super().__init__()
        self.mutation_window = threading.Event()

    def _window(self, iterator):
        first = next(iterator)  # 先取一条，再让写线程执行 append + 淘汰
        self.mutation_window.set()
        time.sleep(0.2)
        yield first
        yield from iterator  # 旧实现：这里抛 deque mutated during iteration

    def __iter__(self):
        return self._window(super().__iter__())

    def __reversed__(self):
        return self._window(super().__reversed__())


def _install_mutation_window(store):
    """把 store 的 deque 换成带窗口探针的同语义 deque（容量仍由 store 预算决定）。"""
    window = _MutationWindowDeque()
    # 构造阶段用 C 层 extend，避免触发探针自身（探针只在读取投影时开门）。
    deque.extend(window, store._events)
    store._events = window
    return window


def _append_until(window, store, first, stop):
    assert window.mutation_window.wait(timeout=5.0), "reader never entered its window"
    for index in range(first, stop):
        _add(store, valid_event(id=f"w{index:03d}"))


def _run_pair(reader, writer):
    reader_thread = threading.Thread(target=reader, name="store-reader")
    writer_thread = threading.Thread(target=writer, name="store-writer")
    reader_thread.start()
    writer_thread.start()
    reader_thread.join(10.0)
    writer_thread.join(10.0)
    assert not reader_thread.is_alive(), "reader deadlocked"
    assert not writer_thread.is_alive(), "writer deadlocked"


def test_snapshot_projection_is_synchronised_with_concurrent_appends():
    """旧实现：写线程在迭代窗口内 append/淘汰 → list(reversed()) 抛 RuntimeError。"""
    store = MemoryDecisionLogStore(cache_limit=20)
    for index in range(10):
        _add(store, valid_event(id=f"e{index:03d}"))
    window = _install_mutation_window(store)
    errors, snapshots = [], []

    def reader():
        try:
            snapshots.append(_events(store))
        except BaseException as exc:  # noqa: BLE001 - 旧实现抛 RuntimeError
            errors.append(exc)

    _run_pair(
        reader,
        lambda: _append_until(window, store, first=10, stop=40),
    )
    assert errors == [], f"snapshot() raced with add(): {errors!r}"
    # 锁保护下的读取得到稳定快照：只含读取开始前保留的事件，且仍是 20 条上限内。
    assert [event["id"] for event in snapshots[0]] == [
        f"e{index:03d}" for index in range(9, -1, -1)]
    # 读锁释放后写入才生效：之后的读取看到最新 20 条（新→旧）。
    assert [event["id"] for event in _events(store)] == [
        f"w{index:03d}" for index in range(39, 19, -1)]


def test_get_projection_is_synchronised_with_concurrent_appends():
    """旧实现的 get() 用生成器 next(...) 逐条迭代，最容易被写淘汰打中。"""
    store = MemoryDecisionLogStore(cache_limit=20)
    for index in range(10):
        _add(store, valid_event(id=f"e{index:03d}"))
    window = _install_mutation_window(store)
    errors, results = [], []

    def reader():
        try:
            # 未知 ID 迫使 get() 走完整个 deque，正好跨过窗口里的淘汰。
            results.append(_get(store, "missing-id"))
        except BaseException as exc:  # noqa: BLE001 - 旧实现抛 RuntimeError
            errors.append(exc)

    _run_pair(
        reader,
        lambda: _append_until(window, store, first=10, stop=40),
    )
    assert errors == [], f"get() raced with add(): {errors!r}"
    assert results == [None]


def test_concurrent_readers_and_writer_never_raise_or_tear_snapshots():
    """真实多线程压力：4 个读线程持续 snapshot()/get()/stats()，1 个写线程追加淘汰。

    旧实现没有锁，读者会撞上 ``deque mutated during iteration``；修好后每个
    snapshot() 都是稳定快照：≤20 条、严格新→旧、且是连续的一段保留窗口。
    """
    store = MemoryDecisionLogStore(cache_limit=20)
    for index in range(STORE_LIMIT):
        _add(store, valid_event(id=f"{index:06d}"))

    errors: list[BaseException] = []
    violations: list[str] = []
    stop = threading.Event()
    reader_count = 4
    writer_total = 400
    barrier = threading.Barrier(reader_count + 1)
    previous_switch = sys.getswitchinterval()
    sys.setswitchinterval(1e-6)  # 放大线程切换，让旧竞态在压力下稳定暴露
    try:
        def reader():
            try:
                barrier.wait(timeout=10.0)
            except threading.BrokenBarrierError:
                return
            while not stop.is_set():
                try:
                    events = _events(store)
                    stats = _stats(store)
                    _get(store, f"{0:06d}")
                    _get(store, "missing-id")
                except BaseException as exc:  # noqa: BLE001 - 旧实现抛 RuntimeError
                    errors.append(exc)
                    return
                ids = [event["id"] for event in events]
                if len(ids) > STORE_LIMIT:
                    violations.append(f"snapshot() returned {len(ids)} events")
                expected = [] if not ids else [
                    f"{number:06d}"
                    for number in range(int(ids[0]), int(ids[0]) - len(ids), -1)]
                if ids != expected:
                    violations.append(f"torn snapshot: {ids[:3]}...{ids[-3:]}")
                if stats["ring_size"] != STORE_LIMIT or stats["ring_limit"] != STORE_LIMIT:
                    violations.append(f"inconsistent stats: {stats}")

        def writer():
            try:
                barrier.wait(timeout=10.0)
            except threading.BrokenBarrierError:
                return
            try:
                for index in range(STORE_LIMIT, STORE_LIMIT + writer_total):
                    _add(store, valid_event(id=f"{index:06d}"))
            finally:
                stop.set()

        threads = [threading.Thread(target=reader, name=f"store-reader-{index}")
                   for index in range(reader_count)]
        writer_thread = threading.Thread(target=writer, name="store-writer")
        for thread in threads:
            thread.start()
        writer_thread.start()
        for thread in threads:
            thread.join(30.0)
        writer_thread.join(30.0)
        assert all(not thread.is_alive() for thread in threads), "readers deadlocked"
        assert not writer_thread.is_alive(), "writer deadlocked"
    finally:
        stop.set()
        sys.setswitchinterval(previous_switch)

    assert errors == [], f"concurrent read/write raised: {errors!r}"
    assert violations == [], f"inconsistent snapshots: {violations[:5]!r}"
    assert _stats(store)["ring_size"] == STORE_LIMIT


# --------------------------------------------------------------------------- #
# /admin/overview：最近 20 条事件的真实窗口聚合（Task 3）
# --------------------------------------------------------------------------- #
def _decision_event(event_id, *, ts="2026-11-25T10:00:00+08:00", model="fast",
                    routing_ms=10.0, status="completed", fallback_reason=None,
                    selection_reason="target", top=0.9, tree_id="main",
                    graph_models=None):
    """One valid event with the overview projection facts varied."""
    event = _event(event_id, ts=ts, model=model, top=top)
    event["decision"]["routing_ms"] = routing_ms
    event["decision"]["status"] = status
    event["decision"]["fallback_reason"] = fallback_reason
    event["decision"]["selection_reason"] = selection_reason
    event["decision"]["tree_id"] = tree_id
    if graph_models is not None:
        event["graph"]["backends"]["models"] = list(graph_models)
    return event


def test_overview_projects_the_same_retained_window(tmp_path):
    public_app, _, public_client, internal_client = _clients(tmp_path)
    for event in (
        _decision_event("w1", ts="2026-11-25T10:05:00+08:00", model="fast",
                        routing_ms=20.0, top=0.9),
        _decision_event("w2", ts="2026-11-25T10:45:00+08:00", model="fast",
                        routing_ms=40.0, selection_reason="otherwise",
                        tree_id="second"),
        _decision_event("w3", ts="2026-11-25T11:10:00+08:00", model="strong",
                        routing_ms=None, status="routing_error", top=None),
    ):
        assert _receive(internal_client, event).status_code == 200

    overview = public_client.get("/admin/overview").json()
    assert overview["window"] == {
        "ring_limit": 20, "ring_size": 3,
        "started_at": public_app.state.decision_logs.started_at,
        "ring_bytes": sum(len(encode_decision_event(event)) for event in (
            _decision_event("w1", ts="2026-11-25T10:05:00+08:00", model="fast",
                            routing_ms=20.0, top=0.9),
            _decision_event("w2", ts="2026-11-25T10:45:00+08:00", model="fast",
                            routing_ms=40.0, selection_reason="otherwise",
                            tree_id="second"),
            _decision_event("w3", ts="2026-11-25T11:10:00+08:00", model="strong",
                            routing_ms=None, status="routing_error", top=None),
        )),
        "byte_limit": DEFAULT_CACHE_BYTES_LIMIT}
    assert overview["summary"] == {
        "requests": 3,
        "avg_routing_ms": 30.0,
        "success": 2,
        "failed": 1,
        "fallback": 1,
        "route_success_rate": 2 / 3,
        "jev_avg_top": 0.9,
        "jev_calls": 0,
        "jev_failures": 0,
        "jev_last": None,
    }
    # 只出现保留样本里真实存在的小时；不补零。
    assert overview["hourly"] == [
        {"hour": "2026-11-25T10", "count": 2, "fallback": 1},
        {"hour": "2026-11-25T11", "count": 1, "fallback": 0},
    ]
    # provider 由事件内嵌图反查；strong 不在图目录里 → null，不编造。
    assert overview["models"] == [
        {"model": "fast", "provider": "local", "count": 2, "share": 2 / 3},
        {"model": "strong", "provider": None, "count": 1, "share": 1 / 3},
    ]
    assert overview["providers"] == [
        {"provider": "local", "count": 2, "share": 2 / 3},
        {"provider": None, "count": 1, "share": 1 / 3},
    ]
    assert overview["trees"] == [
        {"tree_id": "main", "count": 2, "failed": 1},
        {"tree_id": "second", "count": 1, "failed": 0},
    ]
    # 原有字段保持不变，并与新投影来自同一批事件。
    assert overview["total"] == 3
    assert overview["daily"] == [{"d": "2026-11-25", "count": 3}]
    assert overview["routes"] == [
        {"model": "fast", "count": 2}, {"model": "strong", "count": 1}]
    # w3 的 jev.top 是 null：置信度分桶只累计有效样本，原语义不变。
    assert sum(bucket["count"] for bucket in overview["confidence"]) == 2
    assert overview["confidence_since"] == public_app.state.decision_logs.started_at


def test_overview_empty_window_has_zero_counts_and_null_averages(tmp_path):
    public_app, _, public_client, _ = _clients(tmp_path)
    overview = public_client.get("/admin/overview").json()
    assert overview["window"] == {
        "ring_limit": 20, "ring_size": 0,
        "started_at": public_app.state.decision_logs.started_at,
        "ring_bytes": 0, "byte_limit": DEFAULT_CACHE_BYTES_LIMIT}
    assert overview["summary"] == {
        "requests": 0, "avg_routing_ms": None, "success": 0, "failed": 0,
        "fallback": 0, "route_success_rate": None, "jev_avg_top": None,
        "jev_calls": 0, "jev_failures": 0, "jev_last": None}
    assert overview["hourly"] == []
    assert overview["models"] == []
    assert overview["providers"] == []
    assert overview["trees"] == []
    # 原字段继续存在：0 样本是空列表/全零分桶，而不是编造的默认值。
    assert overview["total"] == 0
    assert overview["sticky"] == 0
    assert overview["daily"] == []
    assert overview["routes"] == []
    assert [bucket["count"] for bucket in overview["confidence"]] == [0] * CONF_BUCKETS
    assert overview["confidence_since"] == public_app.state.decision_logs.started_at


def test_overview_averages_skip_unusable_samples_and_sort_ties(tmp_path):
    _, _, public_client, internal_client = _clients(tmp_path)
    events = [
        # selection_reason=error_fallback 被计为兜底；无可用 routing_ms/top。
        _decision_event("a1", model="zeta", routing_ms=None, top=None,
                        selection_reason="error_fallback", tree_id="t"),
        # 可转 float 的字符串样本计入；provider 从内嵌图反查为 local。
        _decision_event("a2", model="alpha", routing_ms="12", top="0.5",
                        tree_id="t",
                        graph_models=[{"id": "alpha", "provider": "local"}]),
        # fallback_reason 为真同样计兜底；True 不是有效数值样本。
        _decision_event("a3", model="zeta", routing_ms="n/a", top=True,
                        fallback_reason="no_candidate", tree_id="t"),
        _decision_event("a4", model="alpha", routing_ms=18.0, top=0.7,
                        status="routing_error", tree_id="t",
                        graph_models=[{"id": "alpha", "provider": "local"}]),
    ]
    for event in events:
        assert _receive(internal_client, event).status_code == 200

    overview = public_client.get("/admin/overview").json()
    summary = overview["summary"]
    assert summary["requests"] == 4
    assert summary["avg_routing_ms"] == 15.0
    assert summary["success"] == 3 and summary["failed"] == 1
    assert summary["fallback"] == 2
    assert summary["route_success_rate"] == 0.75
    assert summary["jev_avg_top"] == (0.5 + 0.7) / 2
    # 同 count 按 model 升序；provider 缺失保留 null。
    assert overview["models"] == [
        {"model": "alpha", "provider": "local", "count": 2, "share": 0.5},
        {"model": "zeta", "provider": None, "count": 2, "share": 0.5},
    ]
    assert overview["providers"] == [
        {"provider": "local", "count": 2, "share": 0.5},
        {"provider": None, "count": 2, "share": 0.5},
    ]
    assert overview["trees"] == [{"tree_id": "t", "count": 4, "failed": 1}]
    assert overview["hourly"] == [
        {"hour": "2026-11-25T10", "count": 4, "fallback": 2}]


def test_overview_counts_jev_wave_calls_and_failures(tmp_path):
    """summary.jev_calls/jev_failures 按 trace 的 wave 事件计数：1 wave = 1 次
    choose_many 决策服务调用尝试；JEV 未配置时不发 HTTP 请求，但该 wave 仍计失败。"""
    _, _, public_client, internal_client = _clients(tmp_path)
    waves = {
        "f1": [{"event": "wave", "wave": 1, "duration_ms": 120.0,
                "failed": True, "error": "JEV returned HTTP 503"}],
        "f2": [
            {"event": "wave", "wave": 1, "duration_ms": 104.0,
             "failed": False, "error": None},
            {"event": "wave", "wave": 2, "duration_ms": 18.0,
             "failed": False, "error": None},
        ],
        "f3": [],
    }
    for event_id, wave_items in waves.items():
        event = _decision_event(event_id)
        event["trace"] = wave_items + [
            {"event": "final", "kind": "target", "model": "fast"}]
        assert _receive(internal_client, event).status_code == 200

    summary = public_client.get("/admin/overview").json()["summary"]
    assert summary["jev_calls"] == 3
    assert summary["jev_failures"] == 1
    # 最新事件 f3 没有 wave：健康回溯到最近一次真实调用（f2 的最后一个 wave，成功）。
    assert summary["jev_last"] == {
        "ts": "2026-11-25T10:00:00+08:00", "failed": False}


def test_overview_jev_health_follows_the_latest_call_not_window_totals(tmp_path):
    """健康只看最近一次调用：旧失败不被累计成 ERROR，最新一次失败立刻变 ERROR。"""
    _, _, public_client, internal_client = _clients(tmp_path)

    def event(event_id, ts, failed):
        item = _decision_event(event_id, ts=ts)
        item["trace"] = [
            {"event": "wave", "wave": 1, "duration_ms": 9.0,
             "failed": failed,
             "error": "JEV returned HTTP 503" if failed else None},
            {"event": "final", "kind": "target", "model": "fast"},
        ]
        return item

    for item in (
        event("old-fail", "2026-11-25T10:00:00+08:00", True),
        event("new-ok", "2026-11-25T10:01:00+08:00", False),
    ):
        assert _receive(internal_client, item).status_code == 200

    summary = public_client.get("/admin/overview").json()["summary"]
    assert summary["jev_calls"] == 2
    assert summary["jev_failures"] == 1
    assert summary["jev_last"] == {
        "ts": "2026-11-25T10:01:00+08:00", "failed": False}

    assert _receive(
        internal_client,
        event("latest-fail", "2026-11-25T10:02:00+08:00", True),
    ).status_code == 200
    summary = public_client.get("/admin/overview").json()["summary"]
    assert summary["jev_calls"] == 3
    assert summary["jev_failures"] == 2
    assert summary["jev_last"] == {
        "ts": "2026-11-25T10:02:00+08:00", "failed": True}
