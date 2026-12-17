import asyncio
import json

import pytest
from fastapi.testclient import TestClient

from router.api.app import create_app
from router.api.internal_app import create_internal_app
from router.config import Settings
from router.decision_events import encode_decision_event
from router.decision_log_limits import (
    DEFAULT_CACHE_BYTES_LIMIT,
    MAX_DECISION_EVENT_BYTES,
)
from router.decision_log_store import MemoryDecisionLogStore
from tests.decision_fixtures import valid_event


@pytest.mark.parametrize("capacity", [50, 100])
def test_list_overview_and_replay_share_configured_window(tmp_path, capacity):
    path = tmp_path / "core.json"
    path.write_text(json.dumps({"logging": {"cache_limit": capacity}}))
    app = create_app(Settings(config_path=str(path), user_auth=False))
    with TestClient(app) as reader, TestClient(create_internal_app(app.state.decision_logs)) as writer:
        for i in range(capacity + 1):
            assert writer.post("/internal/v1/decision-logs", json=valid_event(str(i))).status_code == 200
        data = reader.get("/admin/requests/recent").json()
        assert len(data["requests"]) == data["window"]["ring_size"] == capacity
        assert data["window"]["ring_limit"] == capacity
        assert data["window"]["byte_limit"] == DEFAULT_CACHE_BYTES_LIMIT
        assert 0 < data["window"]["ring_bytes"] <= DEFAULT_CACHE_BYTES_LIMIT
        assert data["requests"][0]["id"] == str(capacity)
        # schema 5：列表与回放都只暴露 analysis_input，不再有 request.text。
        assert data["requests"][0]["analysis_input"] == "秘密请求文本"
        assert "text" not in data["requests"][0]
        assert reader.get("/admin/requests/0/replay").status_code == 404
        assert reader.get("/admin/requests/1/replay").status_code == 200
        replay = reader.get("/admin/requests/1/replay").json()
        assert replay["request"]["analysis_input"] == "秘密请求文本"
        assert "text" not in replay["request"]
        limited = reader.get("/admin/requests/recent?limit=3").json()
        assert len(limited["requests"]) == 3
        assert limited["window"] == data["window"]
        assert len(reader.get("/admin/requests/recent?limit=10000").json()["requests"]) == capacity
        overview = reader.get("/admin/overview").json()
        assert overview["total"] == overview["window"]["ring_size"] == capacity
        assert overview["window"] == data["window"]
        assert reader.get("/admin/requests/stats").json() == data["window"]
        for invalid in ("0", "-1", "1.5", "abc"):
            assert reader.get("/admin/requests/recent?limit=" + invalid).status_code == 422


def test_window_metadata_uses_list_snapshot_even_if_new_event_arrives(tmp_path):
    class InterleavedCache(MemoryDecisionLogStore):
        async def snapshot(self):
            snapshot = await super().snapshot()
            await self.add(valid_event("arrived-after-snapshot"))
            return snapshot
    store = InterleavedCache(100)
    asyncio.run(store.add(valid_event("original")))
    app = create_app(Settings(config_path=str(tmp_path / "missing.json"), user_auth=False), decision_logs=store)
    with TestClient(app) as client:
        data = client.get("/admin/requests/recent").json()
        assert [e["id"] for e in data["requests"]] == ["original"]
        assert data["window"]["ring_size"] == 1
        assert len((asyncio.run(store.snapshot())).events) == 2


def test_recent_list_is_compact_and_detail_returns_the_full_trace(tmp_path):
    """列表只下发阶段链；完整 trace/answers/labels 由单条 detail 端点按需读取。"""
    app = create_app(Settings(config_path=str(tmp_path / "missing.json"), user_auth=False))
    event = valid_event("compact")
    event["trace"] = [
        {"event": "final", "kind": "target", "phase": "final",
         "label": {"zh": "目标判定", "en": "Target selected"},
         "cell": {"zh": "目标命中", "en": "Target matched"},
         "summary": {"zh": "最终选择目标 safe。", "en": "Selected target safe."},
         "facts": [[{"zh": "目标", "en": "Target"}, "safe"]], "tone": "hit"},
        {"event": "final", "kind": "target", "phase": "final",
         "label": {"zh": "目标判定", "en": "Target selected"},
         "cell": {"zh": "路由失败", "en": "Routing failed"},
         "summary": {"zh": "兜底后仍失败。", "en": "Still failed."},
         "facts": [[{"zh": "原因", "en": "Reason"}, "none"]], "tone": "bad"},
        {"event": "scheduled", "phase": "schedule",
         "label": {"zh": "模型调度", "en": "Model scheduling"},
         "cell": "fast", "summary": {"zh": "调度 fast。", "en": "Scheduled fast."},
         "facts": [[{"zh": "模型", "en": "Model"}, "fast"]], "tone": "hit"},
    ]
    event["answers"] = {"q": {"value": "yes"}}
    event["node_labels"] = {"q": {"title": "问题", "type": "question"}}
    with TestClient(app) as reader, TestClient(
            create_internal_app(app.state.decision_logs)) as writer:
        assert writer.post(
            "/internal/v1/decision-logs", json=event).status_code == 200

        listed = reader.get("/admin/requests/recent").json()["requests"][0]
        # 列表不再携带详情级字段，只保留折叠行需要的阶段链。
        assert "trace" not in listed
        assert "answers" not in listed
        assert "node_labels" not in listed
        assert [stage["id"] for stage in listed["stages"]] == ["final", "schedule"]
        final = listed["stages"][0]
        assert final["count"] == 2
        assert final["cell"] == {"zh": "路由失败", "en": "Routing failed"}
        assert final["summary"] == {"zh": "兜底后仍失败。", "en": "Still failed."}
        assert final["tone"] == "bad"
        assert "facts" not in final
        # 阶段链之外的行字段仍是既有契约。
        assert listed["route_label"] == {"zh": "目标命中", "en": "Target selected"}
        assert [pair[0]["en"] for pair in listed["fields"]][:2] == [
            "Request ID", "Decision group"]

        detail = reader.get("/admin/requests/compact/detail")
        assert detail.status_code == 200
        body = detail.json()
        assert body["trace"] == event["trace"]
        assert body["answers"] == event["answers"]
        assert body["node_labels"] == event["node_labels"]
        assert body["route_label"] == listed["route_label"]
        assert reader.get("/admin/requests/missing/detail").status_code == 404


def test_restart_does_not_backfill_and_overview_is_empty(tmp_path):
    app = create_app(Settings(config_path=str(tmp_path / "missing.json"), user_auth=False))
    with TestClient(app) as client:
        data = client.get("/admin/requests/recent").json()
        assert data["requests"] == []
        assert data["window"]["ring_size"] == 0
        assert data["window"]["ring_limit"] == 100
        assert data["window"]["ring_bytes"] == 0
        overview = client.get("/admin/overview").json()
        assert overview["total"] == 0
        assert overview["window"]["ring_bytes"] == 0


def test_receiver_accepts_exactly_one_mib_and_answers_413_for_oversize(tmp_path):
    """接收端大小契约：恰好 1MiB 收下并进入列表/回放；越界 413；其他非法 422。

    413 与 422 是两种不同的拒绝语义：前者只表示超过统一事件上限，后者是任何
    其它非法事件；两种拒绝都不能在缓存里留下半条事件。
    """
    path = tmp_path / "core.json"
    path.write_text(json.dumps({"logging": {"cache_limit": 5}}))
    app = create_app(Settings(config_path=str(path), user_auth=False))

    boundary = valid_event("boundary")
    boundary["request"]["analysis_input"] = "分析输入"
    padding = MAX_DECISION_EVENT_BYTES - len(encode_decision_event(boundary))
    boundary["request"]["analysis_input"] += "x" * padding
    encoded = encode_decision_event(boundary)
    assert len(encoded) == MAX_DECISION_EVENT_BYTES

    legacy = valid_event("legacy")
    legacy["schema_version"] = 2
    secret = valid_event("secret")
    secret["graph"]["jev"]["api_key"] = "must-not-enter-the-log"

    with TestClient(app) as reader, TestClient(
            create_internal_app(app.state.decision_logs)) as writer:
        accepted = writer.post(
            "/internal/v1/decision-logs", content=encoded,
            headers={"content-type": "application/json"})
        assert accepted.status_code == 200, accepted.text
        # 恰好 1MiB + 1 byte：只多一个字节也必须 413。
        assert writer.post(
            "/internal/v1/decision-logs", content=encoded + b" ",
            headers={"content-type": "application/json"}).status_code == 413
        # 其它非法事件（坏 JSON / 旧 schema / 密钥字段）统一 422。
        assert writer.post(
            "/internal/v1/decision-logs", content=b"{not json",
            headers={"content-type": "application/json"}).status_code == 422
        assert writer.post(
            "/internal/v1/decision-logs", json=legacy).status_code == 422
        assert writer.post(
            "/internal/v1/decision-logs", json=secret).status_code == 422

        data = reader.get("/admin/requests/recent").json()
        assert [item["id"] for item in data["requests"]] == ["boundary"]
        assert data["requests"][0]["analysis_input"] == boundary["request"]["analysis_input"]
        replay = reader.get("/admin/requests/boundary/replay").json()
        assert replay["request"]["analysis_input"] == boundary["request"]["analysis_input"]
        assert "text" not in replay["request"]
        assert "messages" not in replay["request"]
        # 被拒绝的事件没有进入缓存：既不在列表也不可回放。
        assert reader.get("/admin/requests/legacy/replay").status_code == 404
        assert reader.get("/admin/requests/secret/replay").status_code == 404


@pytest.mark.parametrize("tone", [[], {}])
def test_recent_list_survives_non_string_trace_tone(tmp_path, tone):
    """schema 5 不限制 trace.tone 类型；列表投影必须把非法色调降为默认值。"""
    app = create_app(Settings(config_path=str(tmp_path / "missing.json"), user_auth=False))
    event = valid_event(f"bad-tone-{type(tone).__name__}")
    event["trace"] = [
        {"event": "final", "kind": "target", "phase": "final", "tone": tone},
        {"event": "scheduled", "phase": "schedule", "tone": "hit"},
    ]
    with TestClient(app) as reader, TestClient(
            create_internal_app(app.state.decision_logs)) as writer:
        assert writer.post(
            "/internal/v1/decision-logs", json=event).status_code == 200
        response = reader.get("/admin/requests/recent")
        assert response.status_code == 200, response.text
        stages = response.json()["requests"][0]["stages"]
        assert [stage["id"] for stage in stages] == ["final", "schedule"]
        assert stages[0]["tone"] == ""
        assert stages[1]["tone"] == "hit"
