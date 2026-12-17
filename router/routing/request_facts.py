"""Strict, immutable request facts shared by the Core kernel and the peripheral.

Request facts are a closed, per-fact-typed set: a fact is a single boolean derived
from the upstream Chat Completions body and is never a free-form bag of values.
The immutable value object (:class:`RequestFacts`) is the only shape later layers
may carry across the decision boundary; it always holds **every** registered fact
(no partial or default-filled instances), so a newer producer and an older
consumer cannot silently disagree about a missing key.  The registry
(:data:`REQUEST_FACT_KEYS`) is the single source of truth for names and order.

Retained responsibilities: facts cross the boundary as a strict DTO member, serve
as auxiliary structural evidence for the experimental ``agent`` question node
(:mod:`router.routing.agent` appends a machine-generated ``has_tool_history``
fact sentence to the fixed JEV instructions), and are carried verbatim in
decision events (schema 5/6) as provenance for replay/log presentation.
Graph conditions never read facts -- ``source`` is only ``text``/``periods``;
``boolean()`` exists for fact consumers, and its ``unknown_request_fact`` error
guards the registry, not a condition schema.
"""
from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from types import MappingProxyType

REQUEST_FACT_KEYS = ("has_tool_history",)


@dataclass(frozen=True)
class RequestFacts:
    values: Mapping[str, bool]

    def __post_init__(self):
        raw = dict(self.values) if isinstance(self.values, Mapping) else {}
        if (len(raw) != len(REQUEST_FACT_KEYS)
                or set(raw) != set(REQUEST_FACT_KEYS)
                or any(type(raw[key]) is not bool for key in REQUEST_FACT_KEYS)):
            raise ValueError("invalid_request_facts")
        object.__setattr__(self, "values", MappingProxyType(raw))

    @classmethod
    def from_dict(cls, raw) -> "RequestFacts":
        if not isinstance(raw, dict):
            raise ValueError("invalid_request_facts")
        return cls(raw)

    def boolean(self, fact: str) -> bool:
        if fact not in REQUEST_FACT_KEYS:
            raise ValueError("unknown_request_fact")
        return self.values[fact]

    def to_dict(self) -> dict[str, bool]:
        return {key: self.values[key] for key in REQUEST_FACT_KEYS}
