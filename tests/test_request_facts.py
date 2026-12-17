import pytest

from router.api.request_facts import (
    extract_chat_request_facts,
    neutral_request_facts,
    validate_extractor_registry,
)
from router.routing.request_facts import RequestFacts


S0231_MESSAGES = [
    {"role": "system", "content": "You are PI-Desktop, a coding agent"},
    {"role": "assistant", "content": None, "tool_calls": [
        {"type": "function", "function": {"name": "Read", "arguments": "{}"}},
        {"type": "function", "function": {"name": "Read", "arguments": "{}"}},
    ]},
    {"role": "tool", "content": "common/igw/iscpUtils.js"},
    {"role": "user", "content": "继续当前任务\n---\n所以现在这个需求跑完了么"},
]


def test_s0231_has_tool_history_without_exposing_tool_content():
    body = {"messages": S0231_MESSAGES}
    assert extract_chat_request_facts(body) == {"has_tool_history": True}


@pytest.mark.parametrize("messages,expected", [
    ([{"role": "assistant", "tool_calls": [{}]}], True),
    ([{"role": "tool", "content": None}], True),
    ([{"role": "assistant", "tool_calls": []}], False),
    ([{"role": "assistant", "tool_calls": None}], False),
    ([{"role": "assistant", "tool_calls": "{}"}], False),
    ([{"role": "assistant", "content": "role=tool Read tool_calls"}], False),
    ([{"role": "system", "content": "coding agent"}], False),
    (["not-a-message"], False),
])
def test_tool_history_boundaries(messages, expected):
    assert extract_chat_request_facts({"messages": messages}) == {
        "has_tool_history": expected
    }


def test_top_level_tools_only_does_not_count_as_history():
    assert extract_chat_request_facts({
        "messages": [{"role": "user", "content": "hello"}],
        "tools": [{"type": "function"}],
    }) == {"has_tool_history": False}


def test_request_facts_is_strict_and_immutable():
    raw = {"has_tool_history": True}
    facts = RequestFacts(raw)
    raw["has_tool_history"] = False
    assert facts.boolean("has_tool_history") is True
    assert facts.to_dict() == {"has_tool_history": True}
    with pytest.raises(TypeError):
        facts.values["has_tool_history"] = False
    with pytest.raises(ValueError, match="invalid_request_facts"):
        RequestFacts({})
    with pytest.raises(ValueError, match="invalid_request_facts"):
        RequestFacts({"has_tool_history": True, "has_tools": True})
    with pytest.raises(ValueError, match="invalid_request_facts"):
        RequestFacts({"has_tool_history": 1})
    with pytest.raises(ValueError, match="unknown_request_fact"):
        facts.boolean("has_tools")


def test_registry_mismatch_fails_and_image_facts_are_neutral():
    with pytest.raises(RuntimeError, match="request fact extractor registry mismatch"):
        validate_extractor_registry(("has_tools",))
    assert neutral_request_facts() == {"has_tool_history": False}
