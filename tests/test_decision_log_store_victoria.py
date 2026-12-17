"""VictoriaLogs 决策日志后端契约（spec §5 / §8.2）。

全部用 ``httpx.MockTransport`` 模拟 VictoriaLogs，不依赖外部实例：

* 插入 URL、NDJSON 单行、``_time/_msg/event_type/event_id/schema_version``
  字段、``_stream_fields`` 参数与超时；
* 有界最新读取：1～1000 的 ``limit``、倒序、无 20 条 cap；恢复查询先按外层
  ``schema_version`` 只选当前 schema 5/6 行，再整批 NDJSON 通过 schema 5/6 校验
  （任意一行非法即失败，旧 3/4 行永远不进入解码器）；
* ``_msg`` 往返后 graph/trace/request 完全一致；
* 写入/查询失败、超时、损坏响应 → ``DecisionLogStoreUnavailable``，路由层 503
  ``decision_log_store_unavailable``，无 Memory 回退；
* 新 store 实例（服务重启）仍从同一 VictoriaLogs 读取历史事件；
* ``logging.store``/``logging.victorialogs`` 非法配置在 ``create_app`` 启动时 fail-fast。
"""
from __future__ import annotations

import asyncio
import base64
import json
import re
from urllib.parse import parse_qs

import httpx
import pytest
from fastapi.testclient import TestClient

from router.api.app import create_app
from router.api.internal_app import create_internal_app
from router.decision_events import (
    DecisionEventTooLarge,
    build_little_decision_event,
    decode_stored_decision_event,
    encode_decision_event,
)
from router.decision_log_limits import (
    DEFAULT_CACHE_BYTES_LIMIT, MAX_DECISION_EVENT_BYTES,
)
from router.decision_log_store import (
    STORE_LIMIT,
    DecisionLogStoreUnavailable,
    MemoryDecisionLogStore,
)
from router.decision_log_store_victoria import (
    VictoriaLogsDecisionLogStore, encode_victoria_event,
)
from tests.decision_fixtures import async_test, valid_event
from tests.routing_fixtures import test_settings

BASE = "http://vlogs.test:9428"
STREAM_FILTER = '{event_type="routepilot.decision"}'
#: 硬编码当前 schema 过滤串（不从生产常量拼）：保证契约变更必须同时改测试。
CURRENT_SCHEMA_FILTER = "(schema_version:=5 OR schema_version:=6)"


# --------------------------------------------------------------------------- #
# Minimal VictoriaLogs mock: jsonline insert + LogsQL query (only our query shape)
# --------------------------------------------------------------------------- #
def _row(event: dict, *, time: str | None = None) -> dict:
    return {
        "_time": time if time is not None else event["ts"],
        "_msg": json.dumps(event, ensure_ascii=False, allow_nan=False),
        "event_type": "routepilot.decision",
        "event_id": event["id"],
        "schema_version": event["schema_version"],
        "_stream": '{"event_type":"routepilot.decision"}',
    }


def _old_row(event: dict, *, schema_version: int) -> dict:
    """One pre-upgrade row: old 3/4 payload, no outer ``schema_version`` field."""
    event = json.loads(json.dumps(event))
    event["schema_version"] = schema_version
    event["request"].pop("request_facts")
    return {
        "_time": event["ts"],
        "_msg": json.dumps(event, ensure_ascii=False, allow_nan=False),
        "event_type": "routepilot.decision",
        "event_id": event["id"],
        "_stream": '{"event_type":"routepilot.decision"}',
    }


class FakeVictoriaLogs:
    """Tiny LogsQL subset: stream filter, sort + limit."""

    def __init__(self) -> None:
        self.rows: list[dict] = []
        self.insert_requests: list[httpx.Request] = []
        self.query_requests: list[httpx.Request] = []
        self.insert_failure: Exception | None = None
        self.query_failure: Exception | None = None
        self.insert_status = 200
        self.query_status = 200
        #: 覆盖 NDJSON 响应（模拟损坏/越权/缺字段的服务端）。
        self.query_body: str | None = None

    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self._handle)

    def _handle(self, request: httpx.Request) -> httpx.Response:
        if request.url.path == "/insert/jsonline":
            self.insert_requests.append(request)
            if self.insert_failure is not None:
                raise self.insert_failure
            if self.insert_status >= 400:
                return httpx.Response(self.insert_status, json={"error": "insert"})
            for line in request.content.decode("utf-8").splitlines():
                if line.strip():
                    self.rows.append(json.loads(line))
            return httpx.Response(200, json={})
        if request.url.path == "/select/logsql/query":
            self.query_requests.append(request)
            if self.query_failure is not None:
                raise self.query_failure
            if self.query_status >= 400:
                return httpx.Response(self.query_status, json={"error": "query"})
            body = self.query_body
            if body is None:
                body = self._select(request)
            return httpx.Response(200, text=body)
        return httpx.Response(404)

    def _select(self, request: httpx.Request) -> str:
        form = parse_qs(request.content.decode("utf-8"))
        query = (form.get("query") or [""])[0]
        limit = int((form.get("limit") or ["1000"])[0])
        rows = list(self.rows)
        if STREAM_FILTER in query:
            rows = [
                row for row in rows
                if row.get("event_type") == "routepilot.decision"]
        if CURRENT_SCHEMA_FILTER in query:
            # 恢复查询先在服务端按外层 versions 过滤：旧 3/4 行没有该字段。
            rows = [row for row in rows
                    if row.get("schema_version") in (5, 6)]
        if '-_msg:""' in query:
            # VictoriaLogs 删除任务会留下只有 _time/_stream 的空行。
            rows = [row for row in rows if row.get("_msg", "") != ""]
        if "sort by (_time) desc" in query:
            rows.sort(key=lambda row: row["_time"], reverse=True)
        pipe_limit = re.search(r"\| limit (\d+)", query)
        if pipe_limit:
            limit = min(limit, int(pipe_limit.group(1)))
        selected = rows[:limit]
        return "".join(json.dumps(row) + "\n" for row in selected)

    # ------------------------------------------------------------- assertions
    def single_query(self) -> str:
        return parse_qs(self.query_requests[-1].content.decode("utf-8"))["query"][0]

    def query_limit(self) -> str:
        return parse_qs(self.query_requests[-1].content.decode("utf-8"))["limit"][0]


def _store(fake: FakeVictoriaLogs, *, timeout_ms: int = 3000,
           username: str = "", password: str = "") -> VictoriaLogsDecisionLogStore:
    client = httpx.AsyncClient(
        transport=fake.transport(), timeout=timeout_ms / 1000)
    return VictoriaLogsDecisionLogStore(
        BASE,
        timeout_ms=timeout_ms,
        username=username,
        password=password,
        client=client,
    )


def _event(event_id: str, *, minute: int = 0) -> dict:
    event = valid_event(id=event_id)
    event["ts"] = f"2026-11-25T10:{minute:02d}:00+08:00"
    return event


# --------------------------------------------------------------------------- #
# 插入契约
# --------------------------------------------------------------------------- #
@async_test
async def test_insert_posts_one_ndjson_line_with_the_complete_event_in_msg():
    fake = FakeVictoriaLogs()
    store = _store(fake, timeout_ms=2500)
    event = _event("insert-1")
    try:
        await store.write_line(encode_victoria_event(event))
    finally:
        await store.aclose()

    (request,) = fake.insert_requests
    assert request.method == "POST"
    assert str(request.url).split("?")[0] == BASE + "/insert/jsonline"
    assert dict(request.url.params) == {
        "_time_field": "_time",
        "_msg_field": "_msg",
        "_stream_fields": "event_type",
    }
    assert request.headers["content-type"] == "application/stream+json"
    # 超时来自 logging.victorialogs.timeout_ms。
    assert request.extensions["timeout"]["read"] == 2.5
    lines = request.content.decode("utf-8").splitlines()
    assert len(lines) == 1
    payload = json.loads(lines[0])
    assert payload["_time"] == event["ts"]
    assert payload["event_type"] == "routepilot.decision"
    assert payload["event_id"] == "insert-1"
    assert payload["schema_version"] == 5
    # 完整事件只在 _msg 里，不展开成独立字段。
    assert json.loads(payload["_msg"]) == event
    assert set(payload) == {
        "_time", "_msg", "event_type", "event_id", "schema_version"}
    assert fake.rows == [payload]


def test_encode_reuses_validated_event_bytes_and_rechecks_the_bound():
    """Console 不再二次校验/二次序列化：复用 Core 编码结果，只重算行上界。"""
    event = _event("reuse")
    encoded = encode_decision_event(event)
    assert encode_victoria_event(event, encoded) == encode_victoria_event(event)
    with pytest.raises(DecisionEventTooLarge, match="1MiB"):
        encode_victoria_event(event, b"x" * (MAX_DECISION_EVENT_BYTES + 1))


def test_write_line_encoding_validates_the_event_before_anything_is_sent():
    fake = FakeVictoriaLogs()
    broken = valid_event(id="broken")
    del broken["graph"]
    secret = valid_event(id="secret")
    secret["graph"]["jev"]["api_key"] = "must-not-enter-the-log"
    with pytest.raises(ValueError, match="graph"):
        encode_victoria_event(broken)
    with pytest.raises(ValueError, match="secret"):
        encode_victoria_event(secret)
    assert fake.insert_requests == []
    assert fake.rows == []


def test_little_line_is_compact_and_full_default_is_byte_identical():
    event = _event("level")
    event["request"]["analysis_input"] = "界" * 120
    encoded = encode_decision_event(event)

    assert encode_victoria_event(event, encoded, level="full") == \
        encode_victoria_event(event, encoded)
    line = encode_victoria_event(event, encoded, level="little")
    outer = json.loads(line)
    compact = json.loads(outer["_msg"])

    assert compact["schema_version"] == 6
    assert compact["detail_level"] == "little"
    assert compact["request"]["analysis_input"] == "界" * 100
    assert compact["request"]["request_facts"] == {"has_tool_history": False}
    assert compact["graph"] == {
        "id": event["graph"]["id"], "name": event["graph"].get("name", "")}
    # 行上的 schema 是实际写入的 little schema 6，不是调用方的完整事件 schema 5。
    assert outer["schema_version"] == 6
    assert set(outer) == {
        "_time", "_msg", "event_type", "event_id", "schema_version"}
    assert outer["event_type"] == "routepilot.decision"
    with pytest.raises(ValueError, match="level"):
        encode_victoria_event(event, level="compact")


def test_encoded_outer_line_carries_the_current_schema_version():
    outer = json.loads(encode_victoria_event(valid_event("versioned")))
    assert outer["schema_version"] == 5
    assert set(outer) == {
        "_time", "_msg", "event_type", "event_id", "schema_version"}
    assert json.loads(outer["_msg"])["schema_version"] == 5

    little_outer = json.loads(encode_victoria_event(
        valid_event("little-versioned"), level="little"))
    assert little_outer["schema_version"] == 6
    assert json.loads(little_outer["_msg"])["schema_version"] == 6


@async_test
async def test_load_recent_decodes_full_and_little_rows():
    full = _event("full-history", minute=2)
    little = build_little_decision_event(_event("little-history", minute=1))
    fake = FakeVictoriaLogs()
    fake.rows = [_row(full), _row(little)]
    store = _store(fake)
    try:
        recent = await store.load_recent(2)
    finally:
        await store.aclose()

    assert [event["id"] for event in recent] == ["full-history", "little-history"]
    assert [event["schema_version"] for event in recent] == [5, 6]
    assert [event["request"]["request_facts"] for event in recent] == [
        {"has_tool_history": False}, {"has_tool_history": False}]


@async_test
async def test_load_recent_selects_only_current_schemas_before_decoding():
    """旧 3/4 行没有外层 schema_version：服务端过滤后它们永不到达解码器。

    旧行 ``_msg`` 本身也是旧 schema（无 ``request_facts``），一旦漏进解码器就会
    让整批抛 ``DecisionLogStoreUnavailable``，所以「恢复成功」即是过滤生效的证明。
    """
    current_full = _event("current-full", minute=3)
    current_little = build_little_decision_event(_event("current-little", minute=2))
    fake = FakeVictoriaLogs()
    fake.rows = [
        _row(current_full),
        _row(current_little),
        _old_row(_event("old-full", minute=1), schema_version=3),
        _old_row(build_little_decision_event(_event("old-little")), schema_version=4),
    ]
    store = _store(fake)
    try:
        recent = await store.load_recent(10)
    finally:
        await store.aclose()

    assert [event["id"] for event in recent] == ["current-full", "current-little"]
    assert [event["schema_version"] for event in recent] == [5, 6]
    query = fake.single_query()
    assert CURRENT_SCHEMA_FILTER in query
    assert query == (
        f'{STREAM_FILTER} {CURRENT_SCHEMA_FILTER} -_msg:"" '
        '| sort by (_time) desc | limit 10')


def test_stored_decoder_rejects_direct_old_schema_payloads():
    """行过滤是服务端口径；直接喂旧 3/4 payload 也不能被解码器接受。"""
    old_full = valid_event("old-direct-full")
    old_full["schema_version"] = 3
    old_full["request"].pop("request_facts")
    with pytest.raises(ValueError, match="unsupported decision event"):
        decode_stored_decision_event(
            json.dumps(old_full, ensure_ascii=False).encode("utf-8"))

    old_little = build_little_decision_event(valid_event("old-direct-little"))
    old_little["schema_version"] = 4
    old_little["request"].pop("request_facts")
    with pytest.raises(ValueError, match="unsupported decision event"):
        decode_stored_decision_event(
            json.dumps(old_little, ensure_ascii=False).encode("utf-8"))


def test_little_line_projects_schema5_extension_fields():
    event = _event("extended-level")
    event["decision"]["future_field"] = "drop"
    event["jev"]["future_field"] = {"drop": True}
    line = encode_victoria_event(event, level="little")
    compact = json.loads(json.loads(line)["_msg"])

    assert compact["schema_version"] == 6
    assert "future_field" not in compact["decision"]
    assert "future_field" not in compact["jev"]


def test_recovered_little_line_is_never_promoted_to_full():
    little = build_little_decision_event(_event("little-export"))
    assert encode_victoria_event(little, level="full") == \
        encode_victoria_event(little, level="little")


@async_test
async def test_corrupt_little_row_fails_the_whole_recovery_batch():
    little = build_little_decision_event(_event("bad-little"))
    little["trace"] = [{"event": []}]
    fake = FakeVictoriaLogs()
    fake.query_body = json.dumps(_row(little)) + "\n"
    store = _store(fake)
    try:
        with pytest.raises(DecisionLogStoreUnavailable):
            await store.load_recent(1)
    finally:
        await store.aclose()


# --------------------------------------------------------------------------- #
# 恢复读取契约：有界、倒序、整批校验，无页面读接口
# --------------------------------------------------------------------------- #
@async_test
async def test_load_recent_queries_the_bounded_latest_window():
    fake = FakeVictoriaLogs()
    events = [_event(f"e{index:02d}", minute=index) for index in range(25)]
    # 服务端返回旧→新且不守 limit：store 自己倒序并截断，窗口语义不依赖服务端。
    fake.query_body = "".join(
        json.dumps(_row(event)) + "\n" for event in events)
    store = _store(fake)
    try:
        recent = await store.load_recent(99)
        limited = await store.load_recent(3)
        for invalid in (0, -1, 1001, True, "3", 1.5):
            with pytest.raises(ValueError, match="recovery limit"):
                await store.load_recent(invalid)
    finally:
        await store.aclose()

    # 99 不再被旧的 20 条 cap 截断；非法 limit 在发查询前就被拒绝。
    assert [item["id"] for item in recent] == [
        f"e{index:02d}" for index in range(24, -1, -1)]
    assert [item["id"] for item in limited] == ["e24", "e23", "e22"]
    assert len(fake.query_requests) == 2
    first = parse_qs(fake.query_requests[0].content.decode("utf-8"))
    assert first["query"] == [
        f'{STREAM_FILTER} {CURRENT_SCHEMA_FILTER} -_msg:"" '
        '| sort by (_time) desc | limit 99']
    assert first["limit"] == ["99"]
    assert fake.query_requests[0].method == "POST"
    assert str(fake.query_requests[0].url).split("?")[0] == (
        BASE + "/select/logsql/query")
    second = parse_qs(fake.query_requests[1].content.decode("utf-8"))
    assert second["query"] == [
        f'{STREAM_FILTER} {CURRENT_SCHEMA_FILTER} -_msg:"" '
        '| sort by (_time) desc | limit 3']
    assert second["limit"] == ["3"]


@async_test
async def test_load_recent_skips_deletion_residue_rows_without_msg():
    fake = FakeVictoriaLogs()
    event = _event("kept", minute=4)
    # 删除任务遗留的空行：只有 _time/_stream，没有 _msg；不能当成损坏响应。
    fake.rows = [
        {"_time": "2026-11-25T02:03:00Z", "_stream": "{}",
         "event_type": "routepilot.decision"},
        _row(event),
    ]
    store = _store(fake)
    try:
        recent = await store.load_recent(20)
    finally:
        await store.aclose()
    assert [item["id"] for item in recent] == ["kept"]
    assert '-_msg:""' in fake.single_query()


def test_remote_store_exposes_only_write_recovery_and_lifecycle():
    """页面读取只属于内存缓存：远端类不得再保留 recent/get/stats/add。"""
    for name in ("recent", "get", "stats", "add", "started_at"):
        assert not hasattr(VictoriaLogsDecisionLogStore, name), name


@async_test
async def test_msg_round_trip_preserves_graph_trace_and_request():
    fake = FakeVictoriaLogs()
    store = _store(fake)
    event = _event("round-trip", minute=9)
    event["graph"]["name"] = "日志里的旧图"
    event["request"]["analysis_input"] = "包含中文与 emoji 🚀 的请求"
    event["trace"].append({"event": "custom", "detail": {"k": [1, 2.5, None]}})
    try:
        await store.write_line(encode_victoria_event(event))
        [got] = await store.load_recent(1)
    finally:
        await store.aclose()

    assert got == event
    assert got["graph"] == event["graph"]
    assert got["trace"] == event["trace"]
    assert got["request"] == event["request"]


# --------------------------------------------------------------------------- #
# 错误语义：存储不可用，绝不空列表/404/内存回退
# --------------------------------------------------------------------------- #
@async_test
async def test_query_failure_corruption_and_timeout_are_store_unavailable():
    fake = FakeVictoriaLogs()
    store = _store(fake)
    cases = [
        ("query_status", 503),
        ("query_failure", httpx.ConnectError("victorialogs is down")),
        ("query_failure", httpx.ReadTimeout("victorialogs is slow")),
        ("query_body", "{not ndjson\n"),
        ("query_body", json.dumps({"_time": "t", "_msg": "{}"}) + "\n"),
        ("query_body", json.dumps({"_time": "t", "_msg": "{oops"}) + "\n"),
        ("query_body", json.dumps({"_time": "t", "event_id": "x"}) + "\n"),
        ("query_body", json.dumps({"_msg": "{}"}) + "\n"),
        ("query_body", json.dumps({"x": []}) + "\n"),
    ]
    try:
        for attribute, value in cases:
            fake.query_status = 200
            fake.query_failure = None
            fake.query_body = None
            setattr(fake, attribute, value)
            with pytest.raises(DecisionLogStoreUnavailable):
                await store.load_recent(1)
    finally:
        await store.aclose()


@async_test
async def test_write_failure_is_store_unavailable_and_never_falls_back_to_memory():
    fake = FakeVictoriaLogs()
    store = _store(fake)
    event = _event("write-failure")
    try:
        for attribute, value in [
            ("insert_status", 500),
            ("insert_failure", httpx.ConnectError("victorialogs is down")),
            ("insert_failure", httpx.WriteTimeout("victorialogs is slow")),
        ]:
            fake.insert_status = 200
            fake.insert_failure = None
            setattr(fake, attribute, value)
            with pytest.raises(DecisionLogStoreUnavailable):
                await store.write_line(encode_victoria_event(event))
        assert fake.rows == []
        # 没有内存回退：写入失败后事件既不在 VictoriaLogs 也不在本地。
        fake.insert_status = 200
        fake.insert_failure = None
        assert await store.load_recent(20) == []
    finally:
        await store.aclose()


# --------------------------------------------------------------------------- #
# 路由映射：503 decision_log_store_unavailable，未知事件仍 404
# --------------------------------------------------------------------------- #
def _clients(store, tmp_path):
    # 会话门不是本文件用例钉的目标（门由 test_admin_open.py 钉住）。
    public_app = create_app(test_settings(tmp_path, user_auth=False), decision_logs=store)
    internal_app = create_internal_app(store)
    return TestClient(public_app), TestClient(internal_app)


class _FlakyStore(MemoryDecisionLogStore):
    """Explicitly injected store whose backend can go down (503 mapping probe).

    页面只读本地快照（设计 §7.2），所以这里不再把远端 VictoriaLogs 当作页面
    数据源：503 映射用一个读取/写入会失败的注入 store 验证。
    """

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.down = False

    def _check(self) -> None:
        if self.down:
            raise DecisionLogStoreUnavailable("backend down")

    async def add(self, event, *, encoded=None):
        self._check()
        return await super().add(event, encoded=encoded)

    async def snapshot(self):
        self._check()
        return await super().snapshot()

    async def get(self, event_id):
        self._check()
        return await super().get(event_id)


def test_routes_return_503_when_the_store_cannot_serve_and_never_fake_empty(tmp_path):
    store = _FlakyStore(cache_limit=STORE_LIMIT)
    public_client, internal_client = _clients(store, tmp_path)
    event = _event("route-event")
    # 概览 summary 的 JEV 计数来自 trace 的 wave 事件：1 成功 + 1 失败。
    event["trace"] = [
        {"event": "wave", "wave": 1, "duration_ms": 104.0,
         "failed": False, "error": None},
        {"event": "wave", "wave": 2, "duration_ms": 98.0,
         "failed": True, "error": "JEV returned HTTP 503"},
    ] + event["trace"]
    try:
        # 写入失败：接收口 503，不是 200，也不是 422。
        store.down = True
        received = internal_client.post(
            "/internal/v1/decision-logs", json=event)
        assert received.status_code == 503
        assert received.json() == {"detail": "decision_log_store_unavailable"}

        # 读取失败：列表/回放/统计/概览全部 503，绝不返回空列表或伪造 404。
        for path in (
            "/admin/requests/recent",
            "/admin/requests/route-event/detail",
            "/admin/requests/route-event/replay",
            "/admin/requests/never-existed/detail",
            "/admin/requests/never-existed/replay",
            "/admin/requests/stats",
            "/admin/overview",
        ):
            response = public_client.get(path)
            assert response.status_code == 503, (path, response.text)
            assert response.json() == {
                "detail": "decision_log_store_unavailable"}

        # 恢复后同一个 store 正常写入/读取。
        store.down = False
        assert internal_client.post(
            "/internal/v1/decision-logs", json=event).status_code == 200
        assert [item["id"] for item in asyncio.run(
            store.snapshot()).events] == ["route-event"]
        recent = public_client.get("/admin/requests/recent")
        assert recent.status_code == 200
        assert [item["id"] for item in recent.json()["requests"]] == [
            "route-event"]
        detail = public_client.get("/admin/requests/route-event/detail")
        assert detail.status_code == 200
        assert detail.json()["trace"] == event["trace"]
        replay = public_client.get("/admin/requests/route-event/replay")
        assert replay.status_code == 200
        assert replay.json()["tree"] == event["graph"]
        stats = public_client.get("/admin/requests/stats").json()
        assert stats == {
            "started_at": store.started_at,
            "ring_size": 1,
            "ring_limit": STORE_LIMIT,
            "ring_bytes": len(encode_decision_event(event)),
            "byte_limit": DEFAULT_CACHE_BYTES_LIMIT,
        }
        overview = public_client.get("/admin/overview")
        assert overview.status_code == 200
        assert overview.json()["total"] == 1
        assert overview.json()["window"] == stats
        # 与 Memory 后端同一口径：wave 事件逐条计数，failed 才计失败。
        assert overview.json()["summary"]["jev_calls"] == 2
        assert overview.json()["summary"]["jev_failures"] == 1
        # 健康只看最近一次调用：同一请求的最后一个 wave 失败。
        assert overview.json()["summary"]["jev_last"] == {
            "ts": event["ts"], "failed": True}
        missing = public_client.get("/admin/requests/never-existed/replay")
        assert missing.status_code == 404
        assert missing.json() == {"detail": "unknown request"}
    finally:
        asyncio.run(store.aclose())


# --------------------------------------------------------------------------- #
# 重启可见性、Basic Auth
# --------------------------------------------------------------------------- #
@async_test
async def test_new_store_instance_reads_history_from_the_same_victorialogs():
    fake = FakeVictoriaLogs()
    event = _event("persisted", minute=3)
    first = _store(fake)
    await first.write_line(encode_victoria_event(event))
    await first.aclose()

    # 新进程（新 store → 同一 VictoriaLogs）仍能读到历史事件与它的内嵌图。
    restarted = _store(fake)
    try:
        assert [item["id"] for item in await restarted.load_recent(20)] == [
            "persisted"]
    finally:
        await restarted.aclose()


@async_test
async def test_a_closed_client_is_reported_as_store_unavailable():
    """Shutdown races must map to 503, not to a bare RuntimeError (500)."""
    fake = FakeVictoriaLogs()
    store = _store(fake)
    await store.aclose()

    with pytest.raises(DecisionLogStoreUnavailable):
        await store.write_line(encode_victoria_event(_event("e1")))
    with pytest.raises(DecisionLogStoreUnavailable):
        await store.load_recent(1)


@async_test
async def test_basic_auth_is_only_sent_when_a_username_is_configured():
    fake = FakeVictoriaLogs()
    store = _store(fake, username="vlogs", password="p@ss:word")
    try:
        await store.write_line(encode_victoria_event(_event("auth")))
        await store.load_recent(1)
    finally:
        await store.aclose()
    expected = "Basic " + base64.b64encode(b"vlogs:p@ss:word").decode()
    assert fake.insert_requests[0].headers["authorization"] == expected
    assert fake.query_requests[0].headers["authorization"] == expected

    fake2 = FakeVictoriaLogs()
    store2 = _store(fake2)
    try:
        await store2.write_line(encode_victoria_event(_event("no-auth")))
    finally:
        await store2.aclose()
    assert "authorization" not in fake2.insert_requests[0].headers


# --------------------------------------------------------------------------- #
# 配置：非法即启动失败；缺省 Memory；合法 VictoriaLogs 装配
# --------------------------------------------------------------------------- #
def _write_logging(tmp_path, logging) -> str:
    path = tmp_path / "core.json"
    path.write_text(json.dumps({"logging": logging}), encoding="utf-8")
    return str(path)


@pytest.mark.parametrize("logging", [
    {"store": "victorialogs"},
    {"store": "victorialogs", "victorialogs": {}},
    {"store": "victorialogs", "victorialogs": {"url": ""}},
    {"store": "victorialogs", "victorialogs": {"url": "ftp://vlogs:9428"}},
    {"store": "victorialogs", "victorialogs": {"url": "not a url"}},
    # 设计 §6：凭据只能经 Console Secret 注入，绝不写进 core.json。
    {"store": "victorialogs",
     "victorialogs": {"url": "http://user:pass@vlogs.test:9428"}},
    {"store": "victorialogs", "victorialogs": {"url": BASE, "timeout_ms": 0}},
    {"store": "victorialogs", "victorialogs": {"url": BASE, "timeout_ms": 10_001}},
    {"store": "victorialogs", "victorialogs": {"url": BASE, "timeout_ms": "3000"}},
    {"store": "victorialogs", "victorialogs": {"url": BASE, "timeout_ms": True}},
    {"store": "victorialogs", "victorialogs": {"url": BASE, "token": "leak"}},
    {"store": "elastic"},
    {"store": None},
    {"store": ["memory"]},
    {"store": "memory", "victorialogs": {"url": "ftp://vlogs:9428"}},
    {"store": "memory", "victorialogs": {"timeout_ms": 10_001}},
    [],
])
def test_invalid_log_store_config_fails_fast(tmp_path, logging):
    path = _write_logging(tmp_path, logging)
    with pytest.raises(RuntimeError, match="invalid"):
        create_app(test_settings(tmp_path, config_path=path))


def test_victorialogs_level_is_wired_to_sender(tmp_path):
    path = _write_logging(tmp_path, {
        "store": "victorialogs",
        "victorialogs": {"url": BASE, "level": "little", "max_line_size_bytes": 262144},
    })
    app = create_app(test_settings(tmp_path, config_path=path))
    assert app.state.decision_logs.sender.level == "little"
    assert app.state.decision_logs.sender.event_bytes_limit == 262144


def test_log_store_defaults_to_memory_and_wires_victorialogs_from_config(tmp_path, monkeypatch):
    # 缺省/缺失 logging：Memory 保持既有部署兼容。
    app = create_app(test_settings(tmp_path))
    assert isinstance(app.state.decision_logs, MemoryDecisionLogStore)

    captured: dict = {}

    class SpyStore:
        def __init__(self, url, **kwargs):
            captured["url"] = url
            captured.update(kwargs)

        async def load_recent(self, limit):
            return []

        async def aclose(self):
            return None

    monkeypatch.setattr(
        "router.api.app.VictoriaLogsDecisionLogStore", SpyStore)
    path = _write_logging(tmp_path, {
        "type": "routepilot",
        "url": "http://console:8400/internal/v1/decision-logs",
        "timeout_ms": 1000,
        "store": "victorialogs",
        "victorialogs": {"url": BASE, "timeout_ms": 1500},
    })
    settings = test_settings(
        tmp_path, config_path=path,
        victorialogs_username="vlogs", victorialogs_password="secret-pass")
    app = create_app(settings)
    from router.decision_log_delivery import CachedDecisionLogStore
    assert isinstance(app.state.decision_logs, CachedDecisionLogStore)
    assert isinstance(app.state.decision_logs.sender.remote, SpyStore)
    assert app.state.decision_logs.sender.level == "full"
    # URL/超时只来自 core.json；凭据只来自 Settings（Secret/环境变量）。
    assert captured == {
        "url": BASE,
        "timeout_ms": 1500,
        "username": "vlogs",
        "password": "secret-pass",
    }
    # 公开 app 的 lifespan 统一关闭 store 使用的客户端。
    with TestClient(app) as client:
        assert client.get("/healthz").json() == {"ok": True}
