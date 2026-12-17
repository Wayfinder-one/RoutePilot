import asyncio
import json
import re
from datetime import datetime, timezone

import pytest
from fastapi.testclient import TestClient

from router.api.app import create_app
from router.config import Settings
from router.decision_log_store import MemoryDecisionLogStore
from router.decision_events import build_little_decision_event
from router.decision_log_store_victoria import encode_victoria_event
from tests.decision_fixtures import valid_event


def make_app(tmp_path, events, store=None, level="full"):
    store = store or MemoryDecisionLogStore(cache_limit=1000)
    for event in events:
        asyncio.run(store.add(event))
    config_path = tmp_path / "core.json"
    if level != "full":
        config_path.write_text(json.dumps({
            "logging": {"victorialogs": {"level": level}},
        }), encoding="utf-8")
    app = create_app(
        # 会话门不是本文件用例钉的目标（门由 test_admin_open.py 钉住）。
        Settings(config_path=str(config_path), user_auth=False),
        decision_logs=store,
    )
    return app, store


def test_selected_export_uses_snapshot_order_and_canonical_lines(tmp_path):
    events = [valid_event(event_id) for event_id in ("first", "second", "third")]
    events[0]["request"]["analysis_input"] = '引号 " 反斜杠 \\ 换行\n中文'
    app, _ = make_app(tmp_path, events)

    before = datetime.now(timezone.utc).replace(microsecond=0)
    with TestClient(app) as client:
        response = client.post(
            "/admin/requests/export",
            json={"ids": ["first", "third"]},
        )
    after = datetime.now(timezone.utc).replace(microsecond=0)

    assert response.status_code == 200, response.text
    assert response.headers["content-type"] == "application/x-ndjson; charset=utf-8"
    assert response.headers["cache-control"] == "no-store"
    assert response.headers["x-routepilot-event-count"] == "2"
    assert response.headers["x-routepilot-missing-ids"] == "0"
    assert response.content == b"".join(
        encode_victoria_event(event) for event in (events[2], events[0])
    )
    assert response.content.endswith(b"\n")
    assert not response.content.startswith(b"\xef\xbb\xbf")

    disposition = response.headers["content-disposition"]
    match = re.fullmatch(
        r'attachment; filename="routepilot-decision-logs-(\d{8}T\d{6}Z)\.ndjson"',
        disposition,
    )
    assert match is not None
    stamp = datetime.strptime(match.group(1), "%Y%m%dT%H%M%SZ").replace(
        tzinfo=timezone.utc
    )
    assert before <= stamp <= after

    rows = [json.loads(line) for line in response.content.splitlines()]
    assert [row["event_id"] for row in rows] == ["third", "first"]
    assert all(set(row) == {
        "_time", "_msg", "event_type", "event_id", "schema_version"} for row in rows)
    assert [row["schema_version"] for row in rows] == [5, 5]


@pytest.mark.parametrize("payload", [{}, {"ids": None}])
def test_omitted_or_null_ids_export_the_whole_snapshot(tmp_path, payload):
    events = [valid_event("old"), valid_event("new")]
    app, _ = make_app(tmp_path, events)
    with TestClient(app) as client:
        response = client.post("/admin/requests/export", json=payload)
    assert response.status_code == 200
    assert response.content == b"".join(
        encode_victoria_event(event) for event in reversed(events)
    )
    assert response.headers["x-routepilot-event-count"] == "2"
    assert response.headers["x-routepilot-missing-ids"] == "0"


def test_empty_cache_is_a_zero_count_empty_download(tmp_path):
    app, _ = make_app(tmp_path, [])
    with TestClient(app) as client:
        response = client.post("/admin/requests/export", json={})
    assert response.status_code == 200
    assert response.content == b""
    assert response.headers["x-routepilot-event-count"] == "0"
    assert response.headers["x-routepilot-missing-ids"] == "0"


def test_duplicate_ids_are_deduplicated_for_selection_and_missing_count(tmp_path):
    events = [valid_event("first"), valid_event("third")]
    app, _ = make_app(tmp_path, events)
    with TestClient(app) as client:
        response = client.post(
            "/admin/requests/export",
            json={"ids": ["first", "first", "gone", "gone", "other", "third"]},
        )
    assert response.status_code == 200
    assert response.headers["x-routepilot-event-count"] == "2"
    assert response.headers["x-routepilot-missing-ids"] == "2"
    assert [json.loads(line)["event_id"] for line in response.content.splitlines()] == [
        "third", "first"
    ]


def test_all_missing_ids_still_return_200_without_lines(tmp_path):
    app, _ = make_app(tmp_path, [valid_event("kept")])
    with TestClient(app) as client:
        response = client.post(
            "/admin/requests/export", json={"ids": ["gone", "gone"]}
        )
    assert response.status_code == 200
    assert response.content == b""
    assert response.headers["x-routepilot-event-count"] == "0"
    assert response.headers["x-routepilot-missing-ids"] == "1"


def test_empty_array_has_a_dedicated_400(tmp_path):
    app, _ = make_app(tmp_path, [])
    with TestClient(app) as client:
        response = client.post("/admin/requests/export", json={"ids": []})
    assert response.status_code == 400
    assert response.json() == {"detail": "empty_selection"}


@pytest.mark.parametrize(
    "payload",
    [
        {"ids": [""]},
        {"ids": ["x" * 129]},
        {"ids": [1]},
        {"ids": ["valid"], "unexpected": True},
    ],
)
def test_invalid_selection_is_422(tmp_path, payload):
    app, _ = make_app(tmp_path, [valid_event("valid")])
    with TestClient(app) as client:
        response = client.post("/admin/requests/export", json=payload)
    assert response.status_code == 422


def test_raw_id_array_limit_is_checked_before_deduplication(tmp_path):
    app, _ = make_app(tmp_path, [valid_event("kept")])
    with TestClient(app) as client:
        accepted = client.post(
            "/admin/requests/export", json={"ids": ["kept"] * 1000}
        )
        rejected = client.post(
            "/admin/requests/export", json={"ids": ["kept"] * 1001}
        )
    assert accepted.status_code == 200
    assert accepted.headers["x-routepilot-event-count"] == "1"
    assert rejected.status_code == 422


def test_export_takes_one_snapshot_and_does_not_mutate_the_cache(tmp_path):
    class CountingStore(MemoryDecisionLogStore):
        def __init__(self):
            super().__init__(cache_limit=1000)
            self.snapshot_calls = 0

        async def snapshot(self):
            self.snapshot_calls += 1
            return await super().snapshot()

    store = CountingStore()
    app, store = make_app(tmp_path, [valid_event("kept")], store=store)
    before = asyncio.run(store.snapshot())
    store.snapshot_calls = 0
    with TestClient(app) as client:
        response = client.post("/admin/requests/export", json={"ids": ["kept"]})
        assert response.status_code == 200
        assert store.snapshot_calls == 1
    after = asyncio.run(store.snapshot())
    assert after.events == before.events
    assert after.stats() == before.stats()


def test_little_export_matches_remote_encoding(tmp_path):
    event = valid_event("little-export")
    event["request"]["analysis_input"] = "界" * 120
    app, _ = make_app(tmp_path, [event], level="little")

    with TestClient(app) as client:
        response = client.post("/admin/requests/export", json={})

    assert response.status_code == 200
    assert response.content == encode_victoria_event(event, level="little")
    assert json.loads(json.loads(response.content)["_msg"])["schema_version"] == 6
    assert json.loads(response.content)["schema_version"] == 6


def test_recovered_little_export_stays_little_in_full_mode(tmp_path):
    compact = build_little_decision_event(valid_event("historical-little"))
    store = MemoryDecisionLogStore(cache_limit=1000)
    asyncio.run(store.merge_restored([compact]))
    app, _ = make_app(tmp_path, [], store=store, level="full")

    with TestClient(app) as client:
        response = client.post("/admin/requests/export", json={})

    assert response.status_code == 200
    assert response.content == encode_victoria_event(compact, level="full")
    assert json.loads(json.loads(response.content)["_msg"])["schema_version"] == 6
    assert json.loads(response.content)["schema_version"] == 6


def test_little_export_projects_schema5_extension_fields(tmp_path):
    event = valid_event("extended-export")
    event["decision"]["future_field"] = "must-not-leak"
    event["jev"]["future_field"] = {"nested": True}
    app, _ = make_app(tmp_path, [event], level="little")

    with TestClient(app) as client:
        response = client.post("/admin/requests/export", json={})

    assert response.status_code == 200
    compact = json.loads(json.loads(response.content)["_msg"])
    assert compact["schema_version"] == 6
    assert "future_field" not in compact["decision"]
    assert "future_field" not in compact["jev"]
