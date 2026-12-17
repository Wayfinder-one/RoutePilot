"""Peripheral extractors that derive request facts from an upstream Chat body.

Extraction is a peripheral (data-plane) responsibility: the vector is decided
here and only the resulting booleans cross into Core.  The extractors return one
boolean per registered fact and must never read, copy, log or transmit tool
names, arguments, results, file paths, system prompts or message content --
``extract_has_tool_history`` only inspects message roles and whether
``tool_calls`` is a non-empty list.  ``validate_extractor_registry`` fails fast
when this registry drifts from :data:`REQUEST_FACT_KEYS`, and is asserted once
when the peripheral app is built, never on a request.
"""
from __future__ import annotations

from router.routing.request_facts import REQUEST_FACT_KEYS


def extract_has_tool_history(body: dict) -> bool:
    messages = body.get("messages", [])
    if not isinstance(messages, list):
        return False
    for message in messages:
        if not isinstance(message, dict):
            continue
        if message.get("role") == "tool":
            return True
        tool_calls = message.get("tool_calls")
        if isinstance(tool_calls, list) and tool_calls:
            return True
    return False


CHAT_FACT_EXTRACTORS = {
    "has_tool_history": extract_has_tool_history,
}


def validate_extractor_registry(keys=None) -> None:
    actual = tuple(CHAT_FACT_EXTRACTORS) if keys is None else tuple(keys)
    if actual != REQUEST_FACT_KEYS:
        raise RuntimeError("request fact extractor registry mismatch")


def extract_chat_request_facts(body: dict) -> dict[str, bool]:
    return {key: extractor(body) for key, extractor in CHAT_FACT_EXTRACTORS.items()}


def neutral_request_facts() -> dict[str, bool]:
    return {key: False for key in REQUEST_FACT_KEYS}
