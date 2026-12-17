from types import SimpleNamespace

import pytest

from router.routing.agent import agent_answer_ports
from router.routing.document import VERSION
from router.routing.graph.model import graph_from_dict
from router.routing.request_facts import RequestFacts


def test_v7_single_model_and_strict_facts():
    assert VERSION == 7
    with pytest.raises(ValueError, match="at most one model"):
        graph_from_dict({
            "id": "root",
            "type": "graph",
            "nodes": [{
                "id": "safe",
                "type": "target",
                "priority": 1,
                "models": [
                    {"model": "a", "reasoning": None},
                    {"model": "b", "reasoning": None},
                ],
            }],
            "edges": [],
            "error_fallback": "safe",
        })
    with pytest.raises(ValueError, match="invalid_request_facts"):
        RequestFacts.from_dict({})
    with pytest.raises(ValueError, match="invalid_request_facts"):
        RequestFacts.from_dict({"has_tool_history": 1})


def test_agent_tie_is_deterministic_no():
    assert agent_answer_ports(SimpleNamespace(yes=0.5, no=0.5)) == {
        "yes": False,
        "no": True,
    }
