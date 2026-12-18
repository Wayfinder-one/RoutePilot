"""decision-only kernel API: contract fields, validation, events and lease release.

These tests pin the kernel's single data-plane endpoint.  The endpoint must:

* return exactly the non-secret decision contract both APISIX and the
  peripheral consume;
* accept no gateway token and never read the user ``Authorization`` (the
  decision event must not carry it either);
* keep the existing request-size/JSON/token/session validation, accept only the
  ``{"text", "requested_model", "request_facts"}`` DTO (an old ``messages`` body
  is a 400) and require a complete, strict boolean facts object;
* emit one self-contained decision event per selected graph — including
  ``status=routing_error`` for a failure after graph selection;
* release the scheduling lease on every return path.
"""
import json
from dataclasses import replace
from urllib.parse import quote

import httpx
import pytest
from fastapi.testclient import TestClient

from router.api.core_app import create_core_app
from router.api.routes_decision import provider_payload
from router.jev.window import apply_window
from router.routing.runtime import runtime_from_dict
from router.routing.types import NoAvailableBackend
from tests.decision_fixtures import kernel_app
from router.routing.snapshot import assemble_snapshot_set
from router.routing.tree import tree_from_dict
from tests.routing_fixtures import default_jev_dict, runtime_dict, tree_dict
from tests.test_core_app import (
    RecordingSink,
    forbidden_http,
    publish_token_graph,
    publish_enabled_graph,
)

#: ``reasoning`` = 选中档位（x-sr-reasoning 头）；``reasoning_capability`` =
#: 归一化能力 dict（外围执行注入请求体用）。两者都非密钥。
DECISION_FIELDS = {
    "decision_id", "model", "logical_model", "provider", "reasoning",
    "reasoning_capability", "reasoning_warning", "tree_id", "tree_revision",
    "target_id", "selection_reason", "graph_selection",
}


def make_kernel(tmp_path):
    app = kernel_app(
        tmp_path, transport=httpx.MockTransport(forbidden_http))
    sink = RecordingSink()
    app.state.decision_sink = sink
    return app, TestClient(app), sink


def decision_request(client, *, headers=None, json_body=None):
    body = {"text": "你好", "request_facts": {"has_tool_history": False}}
    if json_body is not None:
        body = json_body
    return client.post("/internal/v1/route-decision", json=body, headers=headers or {})


def test_route_decision_returns_exactly_the_decision_contract(tmp_path):
    app, client, sink = make_kernel(tmp_path)
    publish_enabled_graph(app, "main", upstream="real-fast")
    response = decision_request(client)
    assert response.status_code == 200
    payload = response.json()
    assert set(payload) == DECISION_FIELDS
    assert payload["model"] == "real-fast"
    assert payload["logical_model"] == "fast"
    assert payload["provider"] == {
        "name": "local",
        "base_url": "http://upstream.test/v1",
        "reasoning_format": "openai",
    }
    assert payload["reasoning"] is None
    assert payload["reasoning_capability"] is None
    assert payload["reasoning_warning"] is None
    assert payload["tree_id"] == "main"
    assert payload["tree_revision"]
    assert payload["target_id"] == "target"
    assert payload["selection_reason"] == "target"
    assert payload["graph_selection"] == "default"
    assert isinstance(payload["decision_id"], str) and payload["decision_id"]
    assert len(sink.events) == 1
    # Provider credentials are never part of the decision contract.
    assert "key_env" not in json.dumps(payload)


def test_route_decision_carries_the_normalized_reasoning_capability(tmp_path):
    """决策同时给出选中档位与归一化能力：外围执行不再读模型目录。"""
    app, client, sink = make_kernel(tmp_path)
    root = {
        "id": "root", "type": "graph",
        "nodes": [
            {"id": "start", "type": "start"},
            {"id": "target", "type": "target", "priority": 1,
             "models": [{"model": "fast", "reasoning": "high"}]},
        ],
        "edges": [{"id": "e", "source": "start", "source_port": "out",
                   "target": "target", "target_port": "in_1",
                   "condition": None}],
        "error_fallback": "target",
    }
    document = tree_dict("main", root=root, enabled=True, default=True,
                         root_token_id=5)
    document.update(runtime_dict())
    # 目录里只有默认服务行（make_kernel 预写）：图引用的服务必须在目录中。
    document["jev"] = default_jev_dict()
    app.state.graph_repo.create(tree_from_dict(document))
    app.state.publisher.refresh()

    response = decision_request(client)
    assert response.status_code == 200, response.text
    payload = response.json()
    # 档位仍单独给出（响应头与事件契约不变）。
    assert payload["reasoning"] == "high"
    assert payload["reasoning_warning"] is None
    # 能力是 snapshot 里的归一化声明（非密钥、JSON 可序列化）。
    assert payload["reasoning_capability"] == {
        "declared": True, "supported": True, "format": "openai",
        "efforts": [{"id": "off", "wire": None},
                    {"id": "high", "wire": "high"}],
        "default": "off", "supports_reasoning_effort": True,
    }
    assert "key_env" not in json.dumps(payload["reasoning_capability"])
    # 决策事件不含能力副本（事件契约保持原样）。
    assert sink.events[0]["decision"]["reasoning"] == "high"


def test_route_decision_ignores_requested_model_but_records_it(tmp_path):
    app, client, sink = make_kernel(tmp_path)
    publish_enabled_graph(app, "main", upstream="real-fast")
    response = decision_request(
        client, json_body={
            "text": "你好", "requested_model": "requested-strong",
            "request_facts": {"has_tool_history": False},
        })
    assert response.status_code == 200
    assert response.json()["model"] == "real-fast"
    assert response.json()["logical_model"] == "fast"
    assert sink.events[0]["request"]["requested_model"] == "requested-strong"


def test_route_decision_still_decides_with_a_non_string_requested_model(tmp_path):
    """The kernel ignores the request model, so a malformed one cannot 500."""
    app, client, sink = make_kernel(tmp_path)
    publish_enabled_graph(app, "main", upstream="real-fast")
    response = decision_request(
        client, json_body={
            "text": "你好", "requested_model": {"not": "a string"},
            "request_facts": {"has_tool_history": False},
        })
    assert response.status_code == 200
    assert response.json()["model"] == "real-fast"
    assert sink.events[0]["request"]["requested_model"] == ""


def test_route_decision_never_reads_authorization(tmp_path):
    app, client, sink = make_kernel(tmp_path)
    publish_enabled_graph(app, "main", upstream="real-fast")
    response = decision_request(
        client, headers={"Authorization": "Bearer super-secret-user-token"})
    assert response.status_code == 200
    event = json.dumps(sink.events[0], ensure_ascii=False)
    assert "super-secret-user-token" not in event
    assert "authorization" not in event.lower()
    assert "api_key" not in event


def test_route_decision_decodes_trusted_token_header(tmp_path):
    app, client, sink = make_kernel(tmp_path)
    publish_enabled_graph(app, "main", upstream="real-fast")
    response = decision_request(
        client, headers={"X-SR-Token-ID": "999",
                         "X-SR-Token-Name": quote("财务部 / 华东", safe="")})
    assert response.status_code == 200
    # 未绑定令牌回退默认图，但令牌事实仍进入决策事件。
    assert response.json()["graph_selection"] == "default"
    event = sink.events[0]
    assert event["schema_version"] == 5
    assert event["request"]["token_id"] == 999
    assert event["request"]["token_name"] == "财务部 / 华东"
    assert event["request"]["request_facts"] == {"has_tool_history": False}
    assert "department" not in event["request"]


def test_route_decision_selects_the_token_graph(tmp_path):
    app, client, sink = make_kernel(tmp_path)
    publish_enabled_graph(app, "main", upstream="real-fast")
    publish_token_graph(
        app, "finance", upstream="real-finance", root_token_id=2)
    response = decision_request(
        client, headers={"X-SR-Token-ID": "2"})
    assert response.status_code == 200
    payload = response.json()
    assert payload["graph_selection"] == "token"
    assert payload["tree_id"] == "finance"
    assert payload["model"] == "real-finance"
    event = sink.events[0]
    assert event["graph"]["id"] == "finance"
    assert event["decision"]["graph_selection"] == "token"


def test_route_decision_rejects_invalid_json_and_non_object_bodies(tmp_path):
    app, client, sink = make_kernel(tmp_path)
    publish_enabled_graph(app, "main", upstream="real-fast")
    for content, message in ((b"{not json", "invalid_json"),
                             (b"[]", "body_must_be_object")):
        response = client.post("/internal/v1/route-decision", content=content)
        assert response.status_code == 400
        assert response.json() == {"error": {"message": message}}
    assert sink.events == []


@pytest.mark.parametrize("body, message", [
    ({}, "text_must_be_string"),
    ({"text": None}, "text_must_be_string"),
    ({"text": 5}, "text_must_be_string"),
    ({"text": ["你好"]}, "text_must_be_string"),
    # 旧 ``messages`` 报文（以及与它一起出现的 ``model``）一律是未知字段。
    ({"model": "auto", "messages": [{"role": "user", "content": "你好"}]},
     "invalid_decision_request"),
    ({"messages": []}, "invalid_decision_request"),
    ({"text": "你好", "messages": []}, "invalid_decision_request"),
    ({"text": "你好", "unknown": 1}, "invalid_decision_request"),
])
def test_route_decision_rejects_anything_but_the_text_dto(
        tmp_path, body, message):
    """缺失/非字符串 ``text`` 与任何未知字段（含旧 ``messages``）都是 400。"""
    app, client, sink = make_kernel(tmp_path)
    publish_enabled_graph(app, "main", upstream="real-fast")
    response = decision_request(client, json_body=body)
    assert response.status_code == 400
    assert response.json() == {"error": {"message": message}}
    assert sink.events == []


@pytest.mark.parametrize("body,message", [
    ({"text": "你好"}, "request_facts_required"),
    ({"text": "你好", "request_facts": None}, "invalid_request_facts"),
    ({"text": "你好", "request_facts": {}}, "invalid_request_facts"),
    ({"text": "你好", "request_facts": {"has_tool_history": 1}}, "invalid_request_facts"),
    ({"text": "你好", "request_facts": {"has_tool_history": False, "x": True}},
     "invalid_request_facts"),
])
def test_route_decision_requires_strict_request_facts(tmp_path, body, message):
    """事实 DTO 是必需的完整对象：缺失/显式 null/部分/非布尔/多余键一律 400。"""
    _app, client, _sink = make_kernel(tmp_path)
    response = decision_request(client, json_body=body)
    assert response.status_code == 400
    assert response.json()["error"]["message"] == message


def test_rejected_dtos_never_reach_the_sink_while_a_valid_one_does(tmp_path):
    """缺 text / 旧 messages DTO / 未知字段：400 且零事件；sink 本身仍是活的。

    「sink 没有事件」单独看可能是接收器根本没接线：紧接着的合法决策必须恰好
    产生一条事件，空 sink 才是有效证据。
    """
    app, client, sink = make_kernel(tmp_path)
    publish_enabled_graph(app, "main", upstream="real-fast")
    for body, message in (
        ({}, "text_must_be_string"),
        ({"model": "auto", "messages": [{"role": "user", "content": "你好"}]},
         "invalid_decision_request"),
        ({"text": "你好", "unknown": 1}, "invalid_decision_request"),
    ):
        response = decision_request(client, json_body=body)
        assert response.status_code == 400, response.text
        assert response.json() == {"error": {"message": message}}
    assert sink.events == []

    assert decision_request(client).status_code == 200
    assert len(sink.events) == 1
    assert sink.events[0]["request"]["analysis_input"] == "你好"


def test_route_decision_rejects_overlong_session_id(tmp_path):
    app, client, sink = make_kernel(tmp_path)
    publish_enabled_graph(app, "main", upstream="real-fast")
    response = decision_request(client, headers={"X-SR-Session-Id": "s" * 257})
    assert response.status_code == 400
    assert response.json() == {"error": {"message": "invalid_session_id"}}
    assert sink.events == []


#: 长输入：中段关键词会被窗口丢弃，最终模型仍收到完整历史（这里只关心内核事件）。
LONG_TEXT = "无关铺垫" * 500 + "抢修" + "收尾说明" * 500


def _expected_analysis_input(app, text):
    snapshot = app.state.publisher.current.default_snapshot
    return apply_window(text, snapshot.jev_input_tokens).text


def test_decision_event_records_the_windowed_analysis_input(tmp_path):
    """成功事件里的 ``request.analysis_input`` 是唯一分析输入（截断后），不是原始正文。"""
    app, client, sink = make_kernel(tmp_path)
    publish_enabled_graph(app, "main", upstream="real-fast")
    response = decision_request(
        client, json_body={"text": LONG_TEXT, "request_facts": {"has_tool_history": False}})
    assert response.status_code == 200, response.text

    stored = sink.events[0]["request"]["analysis_input"]
    assert stored == _expected_analysis_input(app, LONG_TEXT)
    assert stored != LONG_TEXT
    assert "抢修" not in stored


def test_routing_error_event_carries_the_same_analysis_input(tmp_path):
    """失败路径不回退到原始 ``text``：与成功路径共用同一个 analysis_input。"""
    app, client, sink = make_kernel(tmp_path)
    publish_enabled_graph(app, "main", upstream="real-fast")

    response = decision_request(
        client, headers={"X-SR-Exclude-Models": "fast"},
        json_body={"text": LONG_TEXT, "request_facts": {"has_tool_history": False}})

    assert response.status_code == 503
    assert response.json() == {"error": {"message": "no_available_backend"}}
    event = sink.events[0]
    assert event["decision"]["status"] == "routing_error"
    assert event["request"]["analysis_input"] == _expected_analysis_input(app, LONG_TEXT)
    # 成功与失败事件携带同一份严格事实对象。
    assert event["request"]["request_facts"] == {"has_tool_history": False}


def test_scheduler_failure_after_the_snapshot_is_selected_keeps_the_analysis_input(
        tmp_path, monkeypatch):
    """选定快照后调度器抛 ``NoAvailableBackend``：失败事件仍是同一个 analysis_input。"""
    app, client, sink = make_kernel(tmp_path)
    publish_enabled_graph(app, "main", upstream="real-fast")
    seen = {}

    async def no_backend(snapshot, routing_request, *, now=None, dry_run=False,
                         trace_sink=None):
        # 调度器在快照选定之后失败：路由引擎从未产出决策。
        seen["analysis_input"] = routing_request.analysis_input
        raise NoAvailableBackend("no backend for this snapshot")

    monkeypatch.setattr(app.state.routing_service, "route", no_backend)

    response = decision_request(
        client, json_body={"text": LONG_TEXT, "request_facts": {"has_tool_history": False}})

    assert response.status_code == 503
    assert response.json() == {"error": {"message": "no_available_backend"}}
    expected = _expected_analysis_input(app, LONG_TEXT)
    assert expected != LONG_TEXT
    assert seen["analysis_input"] == expected
    event = sink.events[0]
    assert event["decision"]["status"] == "routing_error"
    assert event["decision"]["model"] is None
    # 图已选定，因此事件可回放；请求正文仍是窗口后的分析输入。
    assert event["graph"]["id"] == "main"
    assert event["decision"]["graph_selection"] == "default"
    assert event["request"]["analysis_input"] == expected
    failure = [item for item in event["trace"]
               if item.get("event") == "routing_error"]
    assert failure and failure[0]["error_class"] == "no_available_backend"
    assert failure[0]["stage"] == "schedule"


def test_route_decision_rejects_invalid_token_id(tmp_path):
    app, client, sink = make_kernel(tmp_path)
    publish_enabled_graph(app, "main", upstream="real-fast")
    for raw in ("%zz", "+2", "2.0", "0", "abc"):
        response = decision_request(
            client, headers={"X-SR-Token-ID": raw})
        assert response.status_code == 400
        assert response.json() == {"error": {"message": "invalid_token_id"}}
    assert sink.events == []


def test_route_decision_rejects_bodies_over_ten_mebibytes(tmp_path):
    app, client, sink = make_kernel(tmp_path)
    publish_enabled_graph(app, "main", upstream="real-fast")
    oversized = {"text": "x" * (10 * 1024 * 1024)}
    response = client.post("/internal/v1/route-decision", json=oversized)
    assert response.status_code == 413
    assert response.json() == {"error": {"message": "request_too_large"}}
    assert sink.events == []


def test_route_decision_returns_503_before_selecting_any_graph(tmp_path):
    app, client, sink = make_kernel(tmp_path)
    response = decision_request(client)
    assert response.status_code == 503
    assert response.json() == {"error": {"message": "no_active_tree"}}
    # No graph was selected: there is nothing replayable to emit.
    assert sink.events == []


def _publish_snapshot_with_upstream(app, upstream):
    """Swap the published snapshot's backend map, bypassing the enable gate.

    The enable validation (``validate_graph_for_enable``) now rejects blank/auto
    upstreams, so the defensive Core branch can only be reached by a graph that
    skipped it (repository write, old on-disk document).
    """
    base = app.state.publisher.current.default_snapshot
    backend = replace(base.backends["fast"], upstream_name=upstream)
    broken = replace(base, backends={**base.backends, "fast": backend})
    app.state.publisher.current = assemble_snapshot_set(
        [broken], fingerprint="broken")


def test_route_decision_emits_routing_error_event_after_graph_selection(tmp_path):
    app, client, sink = make_kernel(tmp_path)
    publish_enabled_graph(app, "main", upstream="real-fast")
    response = decision_request(
        client, headers={"X-SR-Exclude-Models": "fast"})
    assert response.status_code == 503
    assert response.json() == {"error": {"message": "no_available_backend"}}
    assert len(sink.events) == 1
    event = sink.events[0]
    assert event["decision"]["status"] == "routing_error"
    assert event["decision"]["model"] is None
    assert event["graph"]["id"] == "main"
    assert event["decision"]["graph_selection"] == "default"
    assert any(item.get("event") == "routing_error" for item in event["trace"])


def test_route_decision_rejects_an_auto_upstream_model(tmp_path):
    """Defense in depth: a graph whose upstream is the Auto sentinel never executes.

    The enable gate already refuses such documents; a repository write that
    bypasses it must still fail closed at decision time with the same code, one
    ``routing_error`` event and a released lease.
    """
    app, client, sink = make_kernel(tmp_path)
    publish_enabled_graph(app, "main", upstream="real-fast")
    _publish_snapshot_with_upstream(app, "auto")

    response = decision_request(client)

    assert response.status_code == 503
    assert response.json() == {"error": {"message": "upstream_model_invalid"}}
    assert len(sink.events) == 1
    event = sink.events[0]
    assert event["decision"]["status"] == "routing_error"
    assert event["decision"]["model"] is None
    failure = [item for item in event["trace"]
               if item.get("event") == "routing_error"]
    assert failure and failure[0]["error_class"] == "upstream_model_invalid"
    assert failure[0]["stage"] == "schedule"
    assert app.state.balancer.inflight("fast", scope="tree:main") == 0


# ── breaker exclusion: ``X-SR-Exclude-Models`` ──────────────────────────────

def test_excluded_models_are_filtered_and_marked_in_the_schedule_trace(tmp_path):
    """An exclusion the target cannot avoid is a 503 with an explainable trace."""
    app, client, sink = make_kernel(tmp_path)
    publish_enabled_graph(app, "main", upstream="real-fast")

    response = decision_request(
        client, headers={"X-SR-Exclude-Models": "fast"})

    assert response.status_code == 503
    assert response.json() == {"error": {"message": "no_available_backend"}}
    assert len(sink.events) == 1
    schedule = [item for item in sink.events[0]["trace"]
                if item.get("event") == "schedule"]
    assert schedule, sink.events[0]["trace"]
    # 回放可解释：被熔断排除的模型在 unavailable 里带专用原因。
    assert schedule[0]["unavailable"] == {"fast": "breaker_excluded"}


def test_excluding_another_model_keeps_the_decision_and_leaves_no_state(tmp_path):
    app, client, _sink = make_kernel(tmp_path)
    publish_enabled_graph(app, "main", upstream="real-fast")

    excluded = decision_request(
        client, headers={"X-SR-Exclude-Models": "slow,strong"})
    assert excluded.status_code == 200, excluded.text
    assert excluded.json()["model"] == "real-fast"
    # 排除集合只作用于本次请求：下一次请求不受影响，图也不变。
    again = decision_request(client)
    assert again.status_code == 200, again.text
    assert again.json()["model"] == "real-fast"
    trees = client.get("/internal/v1/trees").json()["trees"]
    assert [item["id"] for item in trees] == ["main"]


@pytest.mark.parametrize("raw", [
    "a,,b", "a,b,", ",a", " a", "a ", "x" * 65,
    ",".join(f"m{index}" for index in range(65)),
])
def test_route_decision_rejects_malformed_exclusion_headers(tmp_path, raw):
    app, client, _sink = make_kernel(tmp_path)
    publish_enabled_graph(app, "main", upstream="real-fast")
    response = decision_request(
        client, headers={"X-SR-Exclude-Models": raw})
    assert response.status_code == 400
    assert response.json() == {"error": {"message": "invalid_exclude_models"}}


def test_route_decision_accepts_the_maximum_exclusion_count(tmp_path):
    app, client, _sink = make_kernel(tmp_path)
    publish_enabled_graph(app, "main", upstream="real-fast")
    raw = ",".join(f"m{index}" for index in range(64))
    response = decision_request(
        client, headers={"X-SR-Exclude-Models": raw})
    assert response.status_code == 200, response.text


def _sticky_root():
    return {
        "id": "root", "type": "graph",
        "nodes": [
            {"id": "start", "type": "start"},
            {"id": "target", "type": "target", "priority": 1,
             "models": [{"model": "fast", "reasoning": None}]},
        ],
        "edges": [{"id": "e", "source": "start", "source_port": "out",
                   "target": "target", "target_port": "in_1", "condition": None}],
        "error_fallback": "target",
    }


def test_sticky_never_revives_an_excluded_model(tmp_path):
    app, client, sink = make_kernel(tmp_path)
    document = tree_dict(
        "main", root=_sticky_root(), enabled=True, default=True,
        root_token_id=5, sticky={"enabled": True, "ttl_seconds": 1800})
    app.state.graph_repo.create(tree_from_dict(document))
    app.state.publisher.refresh()

    session = {"X-SR-Session-Id": "sticky-session"}
    first = decision_request(client, headers=session)
    assert first.status_code == 200, first.text
    assert first.json()["logical_model"] == "fast"

    second = decision_request(
        client, headers={**session, "X-SR-Exclude-Models": "fast"})
    assert second.status_code == 503
    assert second.json()["error"]["message"] == "no_available_backend"
    schedule = [item for item in sink.events[-1]["trace"]
                if item.get("event") == "schedule"]
    assert schedule[-1]["unavailable"] == {"fast": "breaker_excluded"}
    assert schedule[-1]["registered_models"] == ["fast"]

    assert sink.events[-1].get("sticky_hit", 0) == 0
    assert len(app.state.affinity) == 0

    third = decision_request(client, headers=session)
    assert third.status_code == 200, third.text
    assert third.json()["logical_model"] == "fast"
    assert third.json()["selection_reason"] == "target"
    assert len(app.state.affinity) == 1


def test_route_decision_releases_the_scheduling_lease_on_success(tmp_path):
    app, client, _sink = make_kernel(tmp_path)
    publish_enabled_graph(app, "main", upstream="real-fast")
    assert decision_request(client).status_code == 200
    assert app.state.balancer.inflight("fast", scope="tree:main") == 0


def test_route_decision_releases_the_scheduling_lease_on_routing_error(tmp_path):
    app, client, _sink = make_kernel(tmp_path)
    publish_enabled_graph(app, "main", upstream="real-fast")
    assert decision_request(
        client, headers={"X-SR-Exclude-Models": "fast"}).status_code == 503
    assert app.state.balancer.inflight("fast", scope="tree:main") == 0


def test_route_decision_releases_the_scheduling_lease_on_response_failure(tmp_path):
    app, _client, sink = make_kernel(tmp_path)
    publish_enabled_graph(app, "main", upstream="real-fast")

    def explode(event):
        raise RuntimeError("event sink exploded")

    sink.emit = explode
    client = TestClient(app, raise_server_exceptions=False)
    response = decision_request(client)
    assert response.status_code == 500
    assert app.state.balancer.inflight("fast", scope="tree:main") == 0


def test_decision_event_trace_is_presented_for_replay(tmp_path):
    app, client, sink = make_kernel(tmp_path)
    publish_enabled_graph(app, "main", upstream="real-fast")
    assert decision_request(client).status_code == 200
    event = sink.events[0]
    assert event["trace"]
    assert all("phase" in item for item in event["trace"])
    assert "snapshot_revision" not in event["decision"]
    assert "graph_snapshot_id" not in json.dumps(event)


def test_provider_payload_returns_only_non_secret_provider_fields():
    runtime = runtime_from_dict(runtime_dict())
    assert provider_payload(runtime, "local") == {
        "name": "local",
        "base_url": "http://json-only.test/v1",
        "reasoning_format": "openai",
    }
