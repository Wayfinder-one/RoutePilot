import json
from copy import deepcopy

import pytest

from router.decision_events import (
    DECISION_FIELDS,
    JEV_FIELDS,
    build_little_decision_event,
    decode_decision_event,
    decode_stored_decision_event,
    encode_decision_event,
    encode_little_decision_event,
    encode_stored_decision_event,
    replay_payload,
    supports_decision_replay,
)
from tests.decision_fixtures import valid_event


def test_little_projection_keeps_key_fields_without_mutating_the_full_event():
    event = valid_event("little")
    event["graph"]["name"] = "默认决策图"
    event["request"]["analysis_input"] = "界" * 100 + "不得保留的正文"
    event["trace"] = [
        {"event": "slot", "detail": "drop"},
        {"event": "activate", "detail": "drop"},
        *[{"event": kind, "detail": {"keep": True}} for kind in (
            "time", "window", "sticky_hit", "schedule", "scheduled",
            "condition", "gate", "wave", "question", "fallback", "final",
            "routing_error",
        )],
    ]
    before = deepcopy(event)

    compact = build_little_decision_event(event)

    assert compact["schema_version"] == 6
    assert compact["event_type"] == "routepilot.decision"
    assert compact["detail_level"] == "little"
    assert compact["graph"] == {"id": event["graph"]["id"], "name": "默认决策图"}
    assert compact["request"] == {
        "analysis_input": "界" * 100,
        "requested_model": "auto",
        "session_hash": event["request"]["session_hash"],
        "request_facts": {"has_tool_history": False},
    }
    assert compact["decision"] == event["decision"]
    assert compact["jev"] == event["jev"]
    assert {item["event"] for item in compact["trace"]} == {
        "time", "window", "sticky_hit", "schedule", "scheduled",
        "condition", "gate", "wave", "question", "fallback", "final",
        "routing_error",
    }
    assert "answers" not in compact and "node_labels" not in compact
    assert "不得保留的正文" not in json.dumps(compact, ensure_ascii=False)
    assert event == before
    assert not supports_decision_replay(compact)
    assert supports_decision_replay(event)


@pytest.mark.parametrize("text,expected", [
    ("短请求", "短请求"),
    ("界" * 100, "界" * 100),
    ("界" * 99 + "🚀" + "尾部", "界" * 99 + "🚀"),
])
def test_little_input_limit_counts_characters_not_utf8_bytes(text, expected):
    event = valid_event("characters")
    event["request"]["analysis_input"] = text
    compact = build_little_decision_event(event)
    assert compact["request"]["analysis_input"] == expected
    assert len(compact["request"]["analysis_input"]) <= 100


def test_little_projection_keeps_agent_question_event_fields():
    # Agent question 事件（spec §9.1）在 little 投影中原样保留：
    # question_type/selected/noul/margin 与互补布尔端口都随事件搬运；
    # little 依旧只有关键事件、没有图回放（supports_decision_replay 为假）。
    event = valid_event("agent-question")
    agent_event = {
        "event": "question", "wave": 1, "node_id": "q-agent",
        "question_type": "agent", "ports": {"yes": True, "no": False},
        "selected": "yes", "noul": 0.86, "margin": 0.72,
        "duration_ms": 12.0, "usage": {},
    }
    event["trace"].append(agent_event)

    compact = build_little_decision_event(event)

    assert agent_event in compact["trace"]
    assert not supports_decision_replay(compact)


def test_little_validation_rejects_long_extra_secret_and_verbose_fields():
    long_input = build_little_decision_event(valid_event("long"))
    long_input["request"]["analysis_input"] = "x" * 101
    with pytest.raises(ValueError, match="100"):
        encode_little_decision_event(long_input)

    extra = build_little_decision_event(valid_event("extra"))
    extra["request"]["text"] = "raw request"
    with pytest.raises(ValueError, match="unexpected request.text"):
        encode_little_decision_event(extra)

    secret = build_little_decision_event(valid_event("secret"))
    secret["decision"]["api_key"] = "must-not-enter-the-log"
    with pytest.raises(ValueError, match="secret"):
        encode_little_decision_event(secret)

    verbose = build_little_decision_event(valid_event("verbose"))
    verbose["trace"] = [{"event": "slot"}]
    with pytest.raises(ValueError, match="trace"):
        encode_little_decision_event(verbose)

    bad_facts = build_little_decision_event(valid_event("bad-facts"))
    bad_facts["request"]["request_facts"] = {"has_tool_history": 1}
    with pytest.raises(ValueError, match="request_facts"):
        encode_little_decision_event(bad_facts)


def test_stored_codec_dispatches_both_schemas_but_live_decoder_rejects_little():
    full = valid_event("full")
    compact = build_little_decision_event(valid_event("little"))

    assert decode_stored_decision_event(encode_stored_decision_event(full)) == full
    assert decode_stored_decision_event(encode_stored_decision_event(compact)) == compact
    assert encode_stored_decision_event(full) == encode_decision_event(full)
    assert encode_stored_decision_event(compact) == encode_little_decision_event(compact)
    with pytest.raises(ValueError, match="unsupported decision event"):
        decode_decision_event(encode_little_decision_event(compact))
    with pytest.raises(ValueError, match="unsupported decision event"):
        decode_stored_decision_event(b"[]")


def test_replay_payload_rejects_little_events():
    compact = build_little_decision_event(valid_event("no-replay"))
    with pytest.raises(ValueError, match="no replay snapshot"):
        replay_payload(compact)


@pytest.mark.parametrize("trace", [[{"event": []}], [{"event": {}}]])
def test_little_validation_rejects_unhashable_trace_events(trace):
    compact = build_little_decision_event(valid_event("unhashable"))
    compact["trace"] = trace
    with pytest.raises(ValueError, match="trace"):
        encode_little_decision_event(compact)


def test_little_projection_drops_malformed_trace_events():
    event = valid_event("malformed-trace")
    event["trace"] = [{"event": []}, {"event": "final"}]
    compact = build_little_decision_event(event)
    assert compact["trace"] == [{"event": "final"}]


def test_little_validation_rejects_non_finite_numbers():
    compact = build_little_decision_event(valid_event("nan"))
    compact["decision"]["routing_ms"] = float("nan")
    with pytest.raises(ValueError, match="JSON"):
        encode_little_decision_event(compact)


def test_little_projection_drops_schema5_extension_fields():
    event = valid_event("extended")
    event["decision"]["future_field"] = {"keep": True}
    event["jev"]["future_field"] = [1, 2]

    compact = build_little_decision_event(event)

    assert set(compact["decision"]) == set(DECISION_FIELDS)
    assert set(compact["jev"]) == set(JEV_FIELDS)
    assert "future_field" not in compact["decision"]
    assert "future_field" not in compact["jev"]
    # 投影只读，不修改调用方的完整事件。
    assert "future_field" in event["decision"]
    assert "future_field" in event["jev"]


def test_build_little_fast_path_matches_the_validated_path():
    event = valid_event("fast-path")
    assert build_little_decision_event(event, validated=True) == \
        build_little_decision_event(event)
