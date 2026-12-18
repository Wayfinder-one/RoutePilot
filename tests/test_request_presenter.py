"""Decision-record presentation tests: stored facts -> console detail fields.

The record presenter is the only place a stored decision row becomes the
console's ordered label pairs.  Request facts are the strict boolean vector of
the decision DTO, so the presenter reads them from the record: there is no
runtime default here.
"""
from __future__ import annotations

import pytest

from router.api.request_presenter import present_record
from router.decision_events import summary_payload
from tests.decision_fixtures import valid_event


def _field(record, zh):
    return next(pair for pair in record["fields"] if pair[0]["zh"] == zh)


def test_request_facts_are_shown_in_log_detail_fields():
    record = summary_payload(valid_event("present-facts"))
    record["request_facts"] = {"has_tool_history": True}
    presented = present_record(record)
    pair = next(pair for pair in presented["fields"] if pair[0]["zh"] == "工具调用历史")
    assert pair[1] == "有"


def test_no_tool_history_is_shown_as_no_with_a_bilingual_label():
    presented = present_record(summary_payload(valid_event("present-no-facts")))
    pair = _field(presented, "工具调用历史")
    assert pair[0] == {"zh": "工具调用历史", "en": "Tool history"}
    assert pair[1] == "无"


def test_present_record_requires_the_stored_request_facts():
    # 严格决策 DTO 的完整事实对象是必需成员：presenter 不提供运行时默认值。
    with pytest.raises(KeyError):
        present_record({"outcome_state": "completed", "selection_reason": "target"})
