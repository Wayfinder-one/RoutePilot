"""Self-contained decision events: complete current graph, no snapshot ids, no secrets."""
import copy
import json

import pytest

from router.decision_events import (
    EVENT_TYPE,
    DecisionEventTooLarge,
    build_decision_event,
    build_little_decision_event,
    decode_decision_event,
    encode_decision_event,
    replay_payload,
    summary_payload,
    validate_decision_event,
)
from router.decision_log_limits import MAX_DECISION_EVENT_BYTES
from tests.decision_fixtures import (
    decision_record,
    decision_snapshot,
    valid_event,
)


def pad_event_to_size(event, target):
    missing = target - len(encode_decision_event(event))
    assert missing >= 0
    event["request"]["analysis_input"] += "x" * missing
    assert len(encode_decision_event(event)) == target


def test_exact_event_limit_round_trips_and_oversize_is_explicit():
    event = valid_event("boundary")
    pad_event_to_size(event, MAX_DECISION_EVENT_BYTES)
    assert decode_decision_event(encode_decision_event(event)) == event

    event["request"]["analysis_input"] += "x"
    with pytest.raises(DecisionEventTooLarge):
        encode_decision_event(event)


def test_full_and_little_events_carry_the_same_tool_history_fact():
    full = valid_event("facts")
    assert full["schema_version"] == 5
    assert full["request"]["request_facts"] == {"has_tool_history": False}
    assert set(full["request"]) == {
        "analysis_input", "requested_model", "token_id", "token_name",
        "session_hash", "request_facts",
    }
    compact = build_little_decision_event(full)
    assert compact["schema_version"] == 6
    assert compact["request"] == {
        "analysis_input": full["request"]["analysis_input"],
        "requested_model": "auto",
        "session_hash": full["request"]["session_hash"],
        "request_facts": {"has_tool_history": False},
    }
    assert summary_payload(full)["request_facts"] == {"has_tool_history": False}
    assert replay_payload(full)["request"]["request_facts"] == {
        "has_tool_history": False
    }


@pytest.mark.parametrize("bad", [None, {}, {"has_tool_history": 1},
                                 {"has_tool_history": False, "extra": True}])
def test_event_rejects_invalid_request_facts(bad):
    event = valid_event("bad-facts")
    event["request"]["request_facts"] = bad
    with pytest.raises(ValueError, match="request_facts"):
        validate_decision_event(event)


def test_projections_deep_copy_request_facts_so_callers_cannot_mutate_the_event():
    """列表/回放投影必须拷贝事实对象：改投影不能改到已存储的事件。"""
    event = valid_event("facts-copy")
    summary = summary_payload(event)
    compact = build_little_decision_event(event)

    summary["request_facts"]["has_tool_history"] = True
    compact["request"]["request_facts"]["has_tool_history"] = True

    assert event["request"]["request_facts"] == {"has_tool_history": False}
    assert summary_payload(event)["request_facts"] == {"has_tool_history": False}
    assert build_little_decision_event(event)["request"]["request_facts"] == {
        "has_tool_history": False}


def test_schema_two_is_rejected():
    event = valid_event("old")
    event["schema_version"] = 2
    with pytest.raises(ValueError, match="unsupported decision event"):
        encode_decision_event(event)


def test_schema_five_request_with_raw_text_key_is_rejected():
    """schema 5 的 ``request`` 恰为六个字段：多带一个旧 ``text`` 也必须整条拒绝。"""
    event = valid_event("raw-text")
    event["request"]["text"] = event["request"]["analysis_input"]
    with pytest.raises(ValueError, match=r"unexpected request\.text"):
        encode_decision_event(event)


def test_schema_five_request_with_any_unexpected_key_is_rejected():
    event = valid_event("extra-key")
    event["request"]["messages"] = []
    with pytest.raises(ValueError, match=r"unexpected request\.messages"):
        validate_decision_event(event)


def test_missing_request_field_keeps_the_missing_error_message():
    event = valid_event()
    event["request"].pop("session_hash")
    with pytest.raises(ValueError, match=r"requires request\.session_hash"):
        validate_decision_event(event)


def test_decode_rejects_malformed_oversize_and_non_object_payloads():
    with pytest.raises(ValueError, match="invalid decision event JSON"):
        decode_decision_event(b"{not json")
    with pytest.raises(DecisionEventTooLarge):
        decode_decision_event(b"x" * (MAX_DECISION_EVENT_BYTES + 1))
    with pytest.raises(ValueError, match="graph"):
        decode_decision_event(b"[]")


def test_id_ts_and_analysis_input_bounds_are_enforced():
    event = valid_event("x" * 128)
    assert validate_decision_event(event) is event

    event = valid_event("long")
    event["id"] = "x" * 129
    with pytest.raises(ValueError, match="128"):
        validate_decision_event(event)

    event = valid_event()
    event["request"]["analysis_input"] = None
    with pytest.raises(ValueError, match="analysis_input"):
        validate_decision_event(event)

    event = valid_event()
    event["ts"] = "2026-11-25T10:00:00"
    with pytest.raises(ValueError, match="timezone"):
        validate_decision_event(event)

    event["ts"] = "not-a-timestamp"
    with pytest.raises(ValueError, match="ISO 8601"):
        validate_decision_event(event)

    event["ts"] = "2026-11-25T10:00:00+08:00" + "0" * 40
    with pytest.raises(ValueError, match="64"):
        validate_decision_event(event)


def test_event_embeds_current_graph_and_decision_without_snapshot_ids():
    event = build_decision_event(
        decision_record("r1"), decision_snapshot(), token_id=2, token_name="财务部",
        requested_model="auto", request_facts={"has_tool_history": True})
    assert event["event_type"] == "routepilot.decision"
    assert event["graph"]["id"] == "main"
    assert event["graph"]["root"]["nodes"]
    assert event["request"] == {
        "analysis_input": "秘密请求文本", "requested_model": "auto",
        "token_id": 2, "token_name": "财务部", "session_hash": "h" * 64,
        "request_facts": {"has_tool_history": True},
    }
    assert event["decision"]["model"] == "fast"
    assert event["trace"]
    assert "graph_snapshot_id" not in event
    assert "snapshot_revision" not in event["decision"]


def test_event_validation_rejects_missing_graph_and_secret_fields():
    event = build_decision_event(
        decision_record("r1"), decision_snapshot(), token_id=None, token_name="",
        requested_model="auto", request_facts={"has_tool_history": False})
    event["graph"]["jev"]["api_key"] = "forbidden"
    with pytest.raises(ValueError, match="secret"):
        validate_decision_event(event)
    del event["graph"]
    with pytest.raises(ValueError, match="graph"):
        validate_decision_event(event)


def test_graph_document_is_complete_and_carries_no_key_values():
    event = valid_event()
    graph = event["graph"]
    # 完整当前图：envelope + 画布 + 自包含运行字段（非密钥）。
    assert {"id", "root", "canvas", "backends", "jev", "jev_window",
            "time_periods", "tree_revision", "updated_at"} <= set(graph)
    assert graph["root"]["id"] == "root"
    assert graph["backends"]["models"][0]["id"] == "fast"
    assert graph["jev"] is not None
    # key_env 只是环境变量名（允许保留），任何键名都不能是密钥字段。
    assert graph["jev"]["key_env"] == ""
    assert "api_key" not in json.dumps(event, ensure_ascii=False)


def test_event_is_json_serialisable_so_one_post_carries_one_object():
    event = valid_event()
    assert json.loads(json.dumps(event, ensure_ascii=False)) == event


def test_routing_error_decision_keeps_the_selected_graph():
    event = build_decision_event(
        decision_record("r1", error_class="routing_failed",
                        model=None, upstream_model=None),
        decision_snapshot(), token_id=None, token_name="", requested_model="auto",
        request_facts={"has_tool_history": False})
    assert event["decision"]["status"] == "routing_error"
    assert event["decision"]["model"] is None
    assert event["graph"]["id"] == "main"


def test_validate_rejects_unsupported_event_type_or_version():
    event = valid_event()
    event["event_type"] = "routepilot.other"
    with pytest.raises(ValueError, match="unsupported"):
        validate_decision_event(event)
    event = valid_event()
    event["schema_version"] = 1
    with pytest.raises(ValueError, match="unsupported"):
        validate_decision_event(event)


def test_validate_rejects_secrets_at_any_depth_including_lists():
    event = valid_event()
    event["trace"].append({"event": "headers",
                           "request_headers": {"Authorization": "Bearer secret"}})
    with pytest.raises(ValueError, match="secret"):
        validate_decision_event(event)
    event = valid_event()
    event["answers"] = {"q": [{"key_present": True}]}
    with pytest.raises(ValueError, match="secret"):
        validate_decision_event(event)


def test_validate_rejects_non_serialisable_and_non_object_events():
    with pytest.raises(ValueError, match="graph"):
        validate_decision_event([])
    event = valid_event()
    event["decision"]["routing_ms"] = float("nan")
    with pytest.raises(ValueError):
        validate_decision_event(event)


def test_event_type_constant_is_the_admin_contract():
    assert EVENT_TYPE == "routepilot.decision"


def test_validate_rejects_structurally_incomplete_events():
    """Design §7.2: required fields are checked before an event can be stored.

    A structurally incomplete event must never enter the memory log: the read
    projections index these fields directly, so validation is the only gate that
    keeps ``/admin/requests/recent`` and replay from raising on a bad event.
    """
    def mutated(mutate):
        event = copy.deepcopy(valid_event())
        mutate(event)
        return event

    probes = [
        (lambda event: event.pop("id"), r"non-empty id"),
        (lambda event: event.__setitem__("id", 7), r"non-empty id"),
        (lambda event: event.__setitem__("ts", ""), r"non-empty ts"),
        (lambda event: event["graph"].pop("id"), r"graph\.id"),
        (lambda event: event["graph"].__setitem__("root", []), r"graph\.root"),
        (lambda event: event["graph"]["root"].__setitem__("nodes", {}),
         r"graph\.root\.nodes"),
        (lambda event: event["request"].pop("analysis_input"), r"request"),
        (lambda event: event["decision"].pop("status"), r"decision"),
        (lambda event: event["jev"].pop("probabilities"), r"jev"),
        (lambda event: event.__setitem__("answers", []), r"answers"),
        (lambda event: event.__setitem__("trace", {}), r"trace"),
        (lambda event: event.__setitem__("node_labels", []), r"node_labels"),
    ]
    for mutate, match in probes:
        with pytest.raises(ValueError, match=match):
            validate_decision_event(mutated(mutate))


def test_build_decision_event_output_still_validates_unchanged():
    event = build_decision_event(
        decision_record("shape"), decision_snapshot(),
        token_id=None, token_name="", requested_model="auto",
        request_facts={"has_tool_history": False})
    assert validate_decision_event(event) is event
