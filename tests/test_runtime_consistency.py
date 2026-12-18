"""画布运行快照 vs 运行时目录：只读差异提示（spec §4.2/§6.3）。

目录分成两处事实源：

* provider / 时段来自外围的 ``core.json``（``app.state.catalog``）；
* JEV 服务来自 **Core 托管**的 ``jev-services.json``（``/admin/jev`` 代理）。

覆盖：

1. 外围目录缺失（core.json 不存在）时，``/admin/try`` 仍 200，只对「画布声明
   了」的 provider/时段逐个报告 ``runtime_mismatch`` hint（``catalog: null``），
   执行完全来自画布；
2. 目录里多出来的 provider/时段不算冲突；**模型不比较**（JSON 没有模型目录）；
3. 逐字段精确比较 provider（base_url/key_env/reasoning_format）、JEV
   （base_url/model/timeout_seconds/…/state_template）、JEV 窗口与时段；缺失
   资源只报一条定位 hint。JEV **不比较** ``key_env``（不再是凭据来源）与目录
   专有的 ``token_id``（它根本不在图里）；
4. provider 的 ``key_env`` 仍作为**字段**参与画布/目录比较（兼容存量文档），
   但不再解析其环境变量；
5. 提示不改变执行配置（试算仍严格用画布快照 + 目录凭据，目录只读、不物化）；
6. 真实密钥值不出现在响应、差异 params 或画布文件字节里；
7. 图引用的 JEV 服务不在托管目录 → 试算 fail closed（422 ``unknown_jev_service``）。
"""
from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from router.api.issue_presenter import issues_payload
from router.control.consistency import runtime_mismatch_issues
from router.jev.config import DEFAULT_STATE_TEMPLATE
from router.routing.graph.validate import Issue
from tests.routing_fixtures import (
    admin_session,
    default_graph_dir,
    default_tree,
    kernel_state,
    portable_tree_dict,
    test_settings,
    write_managed_jev_catalog,
)
from tests.test_self_contained_e2e import (
    ENV_SECRET,
    JEV_ORIGIN,
    UPSTREAM_ORIGIN,
    _install_document,
    _portable_document,
    _split_app,
    self_contained_root,
)

TRY_BODY = {
    "tree_id": "portable",
    "text": "帮我分析这段复杂代码",
    "now": "2026-11-20T10:00:00+08:00",
    "request_facts": {"has_tool_history": False},
}

#: 画布快照声明的 provider（来自 ``tests.routing_fixtures.runtime_dict``）。
CANVAS_PROVIDER = {
    "name": "local",
    "base_url": UPSTREAM_ORIGIN + "/v1",
    "key_env": "JSON_PROVIDER_API_KEY",
    "reasoning_format": "openai",
}


def canvas_catalog() -> dict:
    """与画布快照逐字段一致的外围 core.json（provider + 时段，无 JEV 段）。"""
    return {
        "providers": [dict(CANVAS_PROVIDER)],
        "time_periods": [
            {"name": "peak", "days": [0, 1, 2, 3, 4], "start": "09:00", "end": "18:00"},
            {"name": "normal", "days": [0, 1, 2, 3, 4, 5, 6], "start": "00:00", "end": "00:00"},
            {"name": "offpeak", "days": [0, 1, 2, 3, 4, 5, 6], "start": "18:00", "end": "09:00"},
        ],
    }


def managed_jev_rows() -> list[dict]:
    """与画布 JEV 快照逐字段一致的托管目录行（token_id 只属于目录）。"""
    return [{
        "id": "json-jev-service",
        "token_id": 2,
        "base_url": JEV_ORIGIN,
        "model": "json-jev",
        "timeout_seconds": 5.0,
        "state_template": DEFAULT_STATE_TEMPLATE,
        "input_tokens": 1024,
        "context_tokens": 4096,
    }]


def _instance(path, monkeypatch, *, catalog=None, document=None, jev_rows=None):
    """外围 app + 进程内内核：core.json（可缺省）+ 一份自包含画布 + 托管目录。"""
    path = Path(path)
    path.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("JSON_PROVIDER_API_KEY", ENV_SECRET)
    config_path = path / "core.json"
    if catalog is not None:
        config_path.write_text(json.dumps(catalog, ensure_ascii=False), encoding="utf-8")
    settings = test_settings(path, config_path=str(config_path))
    graph_dir = default_graph_dir(path)
    _install_document(
        graph_dir, document if document is not None else _portable_document())
    rows = managed_jev_rows() if jev_rows is None else jev_rows
    calls = {"jev": [], "upstream": []}
    app = _split_app(settings, graph_dir, calls, [json.loads(
        json.dumps(document if document is not None else _portable_document()))],
        jev_rows=rows)
    # 开源保留账号门（spec §4.3.4）：/admin 读路径像浏览器一样带真实会话。
    client = TestClient(app)
    admin_session(client)
    return SimpleNamespace(
        settings=settings, graph_dir=graph_dir,
        app=app, client=client, calls=calls)


def _runtime(instance):
    return default_tree(kernel_state(instance.app).graph_repo).runtime


def _drift_issues(body) -> list[dict]:
    return [item for item in body["warnings"] if item["code"] == "runtime_mismatch"]


def _issue_keys(issues) -> set[tuple[str, str, str]]:
    return {
        (issue.params["resource"], issue.params["id"], issue.params["field"])
        for issue in issues
    }


# ── 1. 外围目录缺失：逐资源提示，执行仍来自画布 ──────────────────────────

def test_empty_catalog_reports_canvas_only_drift_and_uses_canvas(tmp_path, monkeypatch):
    instance = _instance(tmp_path, monkeypatch, catalog=None)
    response = instance.client.post("/admin/try", json=TRY_BODY)
    assert response.status_code == 200, response.text
    body = response.json()

    assert {item["code"] for item in body["warnings"]} == {"runtime_mismatch"}
    drifts = _drift_issues(body)
    assert all(item["level"] == "hint" for item in drifts)
    # 画布声明的每个资源只报一条定位 hint：provider base_url + 三个时段名。
    # JEV 服务在托管目录里存在，因此不报 id 提示。
    assert {
        (item["params"]["resource"], item["params"]["id"], item["params"]["field"])
        for item in drifts
    } == {
        ("provider", "local", "base_url"),
        ("period", "peak", "name"),
        ("period", "normal", "name"),
        ("period", "offpeak", "name"),
    }
    assert len(drifts) == 4
    # 空目录：目录侧值全部是 null；模型不比较（没有 model 资源）。
    assert all(item["params"]["catalog"] is None for item in drifts)
    assert not [item for item in drifts if item["params"]["resource"] == "model"]

    # 执行仍严格来自画布：模型引用 fast 与目录 JEV，dry-run 不调用模型上游。
    assert body["outcome"]["model"] == "fast"
    assert body["outcome"]["target_id"] == "fast-target"
    assert instance.calls["jev"] and instance.calls["jev"][0]["model"] == "json-jev"
    assert instance.calls["upstream"] == []


# ── 2. 目录额外资源不误报；模型不比较 ────────────────────────────────────

def test_extra_catalog_resources_do_not_warn(tmp_path, monkeypatch):
    catalog = canvas_catalog()
    catalog["providers"].append({
        "name": "extra", "base_url": "http://extra.test/v1",
        "key_env": "", "reasoning_format": "openai",
    })
    catalog["time_periods"].append({
        "name": "weekend", "days": [5, 6], "start": "00:00", "end": "00:00",
    })
    instance = _instance(tmp_path, monkeypatch, catalog=catalog)

    response = instance.client.post("/admin/try", json=TRY_BODY)
    assert response.status_code == 200, response.text
    assert response.json()["warnings"] == []


# ── 3. 逐字段精确比较 ────────────────────────────────────────────────────

@pytest.mark.parametrize(
    ("resource", "rid", "field", "canvas_value", "catalog_value"),
    [
        ("provider", "local", "base_url",
         "http://json-only.test/v1", "http://catalog.test/v1"),
        ("provider", "local", "key_env",
         "JSON_PROVIDER_API_KEY", "OTHER_PROVIDER_KEY"),
        ("provider", "local", "reasoning_format", "openai", "deepseek"),
        ("jev", "json-jev-service", "base_url",
         "http://jev-json.test", "http://catalog-jev.test"),
        ("jev", "json-jev-service", "model", "json-jev", "other-model"),
        ("jev", "json-jev-service", "timeout_seconds", 5.0, 7.5),
        ("jev", "json-jev-service", "state_template",
         DEFAULT_STATE_TEMPLATE, "【请求】{request}"),
        ("jev_window", "json-jev-service", "input_tokens", 1024, 2048),
        ("jev_window", "json-jev-service", "context_tokens", 4096, 8192),
        ("period", "peak", "start", "09:00", "10:00"),
        ("period", "normal", "days", [0, 1, 2, 3, 4, 5, 6], [0, 1, 2, 3, 4]),
    ],
)
def test_mismatch_reports_exact_field_values(
        tmp_path, monkeypatch, resource, rid, field, canvas_value, catalog_value):
    catalog = canvas_catalog()
    rows = managed_jev_rows()
    if resource == "provider":
        catalog["providers"][0][field] = catalog_value
    elif resource in ("jev", "jev_window"):
        rows[0][field] = catalog_value
    else:
        row = next(
            item for item in catalog["time_periods"] if item["name"] == rid)
        row[field] = catalog_value
    instance = _instance(tmp_path, monkeypatch, catalog=catalog, jev_rows=rows)

    issues = runtime_mismatch_issues(
        instance.app.state.catalog, _runtime(instance), rows)
    # 只有一个字段被改，提示必须精确到这一条，不多不少。
    assert len(issues) == 1, [
        (issue.params["resource"], issue.params["id"], issue.params["field"])
        for issue in issues
    ]
    issue = issues[0]
    assert issue.code == "runtime_mismatch"
    assert issue.level == "hint"
    assert issue.params["resource"] == resource
    assert issue.params["id"] == rid
    assert issue.params["field"] == field
    assert issue.params["canvas"] == canvas_value
    assert issue.params["catalog"] == catalog_value


def test_missing_resources_report_one_locating_hint_each(tmp_path, monkeypatch):
    instance = _instance(tmp_path, monkeypatch, catalog=None, jev_rows=[])

    issues = runtime_mismatch_issues(
        instance.app.state.catalog, _runtime(instance), [])
    assert len(issues) == 5
    assert _issue_keys(issues) == {
        ("provider", "local", "base_url"),
        ("jev", "json-jev-service", "id"),
        ("period", "peak", "name"),
        ("period", "normal", "name"),
        ("period", "offpeak", "name"),
    }
    assert all(issue.level == "hint" for issue in issues)
    assert all(issue.params["catalog"] is None for issue in issues)


def test_unreadable_catalog_skips_jev_comparison(tmp_path, monkeypatch):
    """读不到目录（None）必须跳过 JEV 比较，不能被当成「目录为空」造假 hint。"""
    instance = _instance(tmp_path, monkeypatch, catalog=canvas_catalog(),
                         jev_rows=managed_jev_rows())
    readable = runtime_mismatch_issues(
        instance.app.state.catalog, _runtime(instance), managed_jev_rows())
    unreadable = runtime_mismatch_issues(
        instance.app.state.catalog, _runtime(instance), None)
    assert unreadable == [], unreadable
    assert readable == []
    # 目录确实为空（[]）时才报 jev.id hint。
    empty = runtime_mismatch_issues(
        instance.app.state.catalog, _runtime(instance), [])
    assert [issue.params["resource"] for issue in empty] == ["jev"]


def test_provider_base_url_trailing_slash_is_normalized(tmp_path, monkeypatch):
    catalog = canvas_catalog()
    catalog["providers"][0]["base_url"] = UPSTREAM_ORIGIN + "/v1/"
    instance = _instance(tmp_path, monkeypatch, catalog=catalog)

    assert runtime_mismatch_issues(
        instance.app.state.catalog, _runtime(instance),
        managed_jev_rows()) == []


def test_jev_comparison_ignores_key_env_and_token_id(tmp_path, monkeypatch):
    """``key_env`` 不再是凭据来源，``token_id`` 只属于目录：两者都不参与比较。"""
    rows = managed_jev_rows()
    instance = _instance(tmp_path, monkeypatch, catalog=canvas_catalog(),
                         jev_rows=rows)
    rows[0]["token_id"] = 999
    assert runtime_mismatch_issues(
        instance.app.state.catalog, _runtime(instance), rows) == []
    # 目录行里的 key_env（旧文档可能残留）也不参与比较。
    rows[0]["key_env"] = "OLD_ROUTER_JEV_KEY"
    assert runtime_mismatch_issues(
        instance.app.state.catalog, _runtime(instance), rows) == []


# ── 4. provider key_env：只是兼容字段，环境变量不再被解析 ────────────────

@pytest.mark.parametrize("present", [True, False])
def test_provider_key_env_is_never_resolved(tmp_path, monkeypatch, present):
    """Setting or clearing the declared env var changes nothing at all."""
    document = _portable_document()
    document["backends"]["providers"][0]["key_env"] = "ROUTER_UNSET_PROVIDER_KEY"
    catalog = canvas_catalog()
    catalog["providers"][0]["key_env"] = "ROUTER_UNSET_PROVIDER_KEY"
    if present:
        monkeypatch.setenv("ROUTER_UNSET_PROVIDER_KEY", "sk-peripheral-secret")
    else:
        monkeypatch.delenv("ROUTER_UNSET_PROVIDER_KEY", raising=False)
    instance = _instance(tmp_path, monkeypatch, catalog=catalog, document=document)

    response = instance.client.post("/admin/try", json=TRY_BODY)
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["warnings"] == []
    # 执行仍用画布快照。
    assert body["outcome"]["model"] == "fast"
    assert instance.calls["jev"] and instance.calls["jev"][0]["model"] == "json-jev"


# ── 5. 提示不改变执行 ────────────────────────────────────────────────────

def test_drift_does_not_change_execution(tmp_path, monkeypatch):
    drift = _instance(tmp_path / "drift", monkeypatch, catalog=None)
    drift_body = drift.client.post("/admin/try", json=TRY_BODY).json()
    assert _drift_issues(drift_body), "empty catalog must report drift"
    assert drift.calls["jev"], "drifted run did not call the canvas JEV"

    clean = _instance(tmp_path / "clean", monkeypatch, catalog=canvas_catalog())
    clean_response = clean.client.post("/admin/try", json=TRY_BODY)
    assert clean_response.status_code == 200, clean_response.text
    clean_body = clean_response.json()
    assert clean_body["warnings"] == []

    assert drift_body["outcome"]["model"] == clean_body["outcome"]["model"] == "fast"
    assert drift_body["outcome"]["target_id"] == clean_body["outcome"]["target_id"]
    assert drift_body["outcome"]["candidates"] == clean_body["outcome"]["candidates"]
    assert len(drift.calls["jev"]) == 1
    assert len(clean.calls["jev"]) == 1
    assert drift.calls["jev"][0]["model"] == clean.calls["jev"][0]["model"] == "json-jev"


# ── 6. 真实密钥值永不进入响应 / params / 画布文件 ────────────────────────

def test_secret_values_never_leak_into_drift_payloads(tmp_path, monkeypatch):
    instance = _instance(tmp_path, monkeypatch, catalog=None)
    response = instance.client.post("/admin/try", json=TRY_BODY)
    assert response.status_code == 200, response.text
    assert ENV_SECRET not in response.text

    drifts = _drift_issues(response.json())
    assert drifts, "empty catalog must produce hints"
    for item in drifts:
        dumped = json.dumps(item, ensure_ascii=False)
        assert ENV_SECRET not in dumped
        for needle in ("api_key", "authorization", "key_present", "key_source"):
            assert needle not in dumped

    graph_files = list(Path(instance.graph_dir, "graphs").glob("*.json"))
    assert graph_files, "no canvas file was written"
    for path in graph_files:
        assert ENV_SECRET.encode() not in path.read_bytes()
    catalog = (Path(instance.graph_dir) / "jev-services.json").read_bytes()
    assert ENV_SECRET.encode() not in catalog
    assert b"api_key" not in catalog


# ── 7. 呈现层：params 透出，level 永远是 hint；新 hint 双语文案 ──────────

def test_issues_payload_exposes_params_and_drift_is_hint():
    issue = Issue(
        code="runtime_mismatch", level="hint",
        params={
            "resource": "provider", "id": "local", "field": "base_url",
            "canvas": "http://canvas.test/v1", "catalog": None,
        })
    payload = issues_payload([issue])
    assert len(payload) == 1
    presented = payload[0]
    assert presented["code"] == "runtime_mismatch"
    assert presented["level"] == "hint"
    assert presented["node_id"] == ""
    assert presented["edge_id"] == ""
    assert presented["port"] == ""
    assert "local" in presented["zh"] and "base_url" in presented["zh"]
    assert "local" in presented["en"] and "base_url" in presented["en"]
    assert "全局 JSON" in presented["zh"]
    assert "global JSON" in presented["en"]
    assert presented["params"] == {
        "resource": "provider", "id": "local", "field": "base_url",
        "canvas": "http://canvas.test/v1", "catalog": None,
    }


def test_issues_payload_renders_jev_key_unavailable_bilingual():
    """启用校验 fail-closed 的文案：让用户知道是哪个服务的凭据不可用。"""
    issue = Issue(code="jev_key_unavailable",
                  params={"service_id": "json-jev-service"})
    presented = issues_payload([issue])[0]
    assert presented["code"] == "jev_key_unavailable"
    assert "json-jev-service" in presented["zh"]
    assert "json-jev-service" in presented["en"]
    assert presented["zh"] != "jev_key_unavailable"
    assert presented["en"] != "jev_key_unavailable"
    assert presented["zh"] != presented["en"]
    assert presented["params"] == {"service_id": "json-jev-service"}


# ── 8. 无 tree_id 的完整草稿：提示引用草稿运行资源，执行严格来自草稿 ────

def test_full_draft_without_tree_id_reports_draft_runtime_drift(tmp_path, monkeypatch):
    instance = _instance(tmp_path, monkeypatch, catalog=None)
    document = portable_tree_dict("portable", root=self_contained_root())
    # 不传 tree_id，也不依赖已存画布：四个运行字段完整给出（自包含草稿）。
    body = {
        "root": document["root"],
        "timezone": document["timezone"],
        "sticky": document["sticky"],
        "backends": document["backends"],
        "jev": document["jev"],
        "jev_window": document["jev_window"],
        "time_periods": document["time_periods"],
        "text": "帮我分析这段复杂代码",
        "now": "2026-11-20T10:00:00+08:00",
        "request_facts": {"has_tool_history": False},
    }
    response = instance.client.post("/admin/try", json=body)
    assert response.status_code == 200, response.text
    payload = response.json()

    assert payload["draft"] is True
    assert payload["tree_id"] == "draft"
    drifts = _drift_issues(payload)
    assert len(drifts) == 4
    assert {
        (item["params"]["resource"], item["params"]["id"], item["params"]["field"])
        for item in drifts
    } == {
        ("provider", "local", "base_url"),
        ("period", "peak", "name"),
        ("period", "normal", "name"),
        ("period", "offpeak", "name"),
    }
    assert all(item["params"]["catalog"] is None for item in drifts)
    assert all(item["level"] == "hint" for item in drifts)

    # 执行严格来自草稿：模型/JEV/目标都使用草稿运行字段，dry-run 不调用上游。
    assert payload["outcome"]["model"] == "fast"
    assert payload["outcome"]["target_id"] == "fast-target"
    assert instance.calls["jev"] and instance.calls["jev"][0]["model"] == "json-jev"
    assert instance.calls["upstream"] == []


# ── 9. 目录里没有该服务：试算 fail closed ────────────────────────────────

def test_try_fails_closed_when_the_jev_service_is_not_in_the_catalog(
        tmp_path, monkeypatch):
    instance = _instance(tmp_path, monkeypatch, catalog=None, jev_rows=[])
    response = instance.client.post("/admin/try", json=TRY_BODY)
    assert response.status_code == 422, response.text
    assert response.json()["detail"] == "unknown_jev_service"
    assert instance.calls["jev"] == []
