"""画布运行快照 vs 目录：只读差异提示（spec §4.2/§4.3.4/§6.3）。

开源混合事实源（``/admin/try`` 的 ``runtime_mismatch`` hint）：

* provider / model / 时段来自外围 **SQLite 数据库目录**（``providers`` /
  ``models`` / ``time_periods`` 表）；``core.json`` 是可选的共享配置投影，
  **不再是**漂移比较的来源；
* JEV 服务来自 **Core 托管**的 ``jev-services.json``（``/admin/jev`` 代理）。

覆盖：

1. 审计最小复现：SQLite 目录与画布逐字段一致，而 ``core.json`` 缺失或未同步
   （providers/时段与画布不同）时，``/admin/try`` 不报任何 false drift
   （``warnings == []``），单元调用同样返回 ``[]``；
2. 反过来，SQLite 目录未同步而 ``core.json`` 与画布一致时，漂移按 SQLite 报告，
   ``core.json`` 的值不进入 ``params``；
3. 逐字段精确比较 provider（base_url/key_env/reasoning_format）、model
   （upstream/provider/profile 叶子，含 capability 规整与非法旧 profile 降级）、
   时段（days/start/end）与 JEV（base_url/model/timeout_seconds/state_template
   + 窗口）；缺失资源按紧凑/逐字段定位 hint 报告；目录里多出来的资源不算冲突；
   JEV **不比较** ``key_env`` 与目录专有的 ``token_id``；
4. SQLite 不可读（缺库/坏表）时只跳过 provider/model/时段提示并记日志，JEV 仍
   继续比较；读不到 JEV 目录（``None``）才跳过 JEV；空列表 ``[]`` 是真实空目录；
5. 提示不改变执行配置（试算仍严格用画布快照，目录只读、不物化）；
6. 真实密钥值（含 SQLite ``providers.api_key``）不出现在响应、差异 params 或
   画布文件字节里；``NaN``/``Infinity`` 等旧库值被 JSON 安全归一化；
7. 呈现层 ``issue_presenter`` 按来源区分 SQLite 数据库目录与 Core 托管 JEV 目录，
   且永远是 hint；图引用的 JEV 服务不在托管目录 → 试算 fail closed。
"""
from __future__ import annotations

import copy
import json
import logging
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from router.api.issue_presenter import issues_payload
from router.control import consistency
from router.control.consistency import (
    SqliteCatalog,
    load_sqlite_catalog,
    runtime_mismatch_issues,
)
from router.jev.config import DEFAULT_STATE_TEMPLATE
from router.routing.graph.validate import Issue
from router.store.db import connect
from router.store.repositories import TimePeriodRepo
from tests.routing_fixtures import (
    admin_session,
    default_graph_dir,
    default_tree,
    kernel_state,
    portable_tree_dict,
    seed_execution_catalog,
    test_settings,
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
#: 画布快照声明的 fast 模型 profile（runtime 解析后的校验形态）。
CANVAS_MODEL_PROFILE = {
    "capability": "来自 JSON 的能力",
    "domains": ["json"],
    "reasoning": {
        "efforts": {"off": None, "high": "high"},
        "default": "off",
    },
}
CANVAS_PERIODS = [
    {"name": "peak", "days": [0, 1, 2, 3, 4], "start": "09:00", "end": "18:00"},
    {"name": "normal", "days": [0, 1, 2, 3, 4, 5, 6], "start": "00:00", "end": "00:00"},
    {"name": "offpeak", "days": [0, 1, 2, 3, 4, 5, 6], "start": "18:00", "end": "09:00"},
]
#: SQLite ``providers.api_key`` 里真实存着的密钥样本：任何响应/params 都不得出现。
STORED_PROVIDER_KEY = "sk-sqlite-stored-provider-secret"


def unsynced_core_json() -> dict:
    """与画布不一致的可选 ``core.json`` 投影（providers/时段都故意不同）。"""
    return {
        "providers": [{
            "name": "local", "base_url": "http://catalog.test/v1",
            "key_env": "CATALOG_PROVIDER_KEY", "reasoning_format": "deepseek",
        }],
        "time_periods": [
            {"name": "old", "days": [0, 1], "start": "10:00", "end": "11:00"},
        ],
    }


def managed_jev_rows() -> list[dict]:
    """与画布 JEV 快照逐字段一致的 Core 托管目录行（token_id 只属于目录）。"""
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


def _seed_matching_sqlite(settings) -> None:
    """把画布声明的 provider/model/时段写进外围 SQLite（含真实存储的 api_key）。"""
    conn = connect(settings.db_path)
    try:
        seed_execution_catalog(
            conn,
            provider=CANVAS_PROVIDER["name"],
            base_url=CANVAS_PROVIDER["base_url"],
            key=STORED_PROVIDER_KEY,
            key_env=CANVAS_PROVIDER["key_env"],
            reasoning_format=CANVAS_PROVIDER["reasoning_format"],
            models=[("fast", "json-upstream", json.dumps(CANVAS_MODEL_PROFILE,
                                                        ensure_ascii=False))],
        )
        TimePeriodRepo(conn).save(copy.deepcopy(CANVAS_PERIODS))
    finally:
        conn.close()


def _instance(path, monkeypatch, *, core_json=None, sqlite=True,
              document=None, jev_rows=None):
    """外围 app + 进程内内核：可选 core.json + SQLite 目录 + 自包含画布 + 托管目录。

    ``sqlite=True``（默认）把 SQLite 目录种成与画布逐字段一致；``sqlite=False``
    保留 ``create_app`` 播种的未同步默认目录（preset provider/默认模型/默认时段）。
    ``core_json`` 只写文件；漂移比较不再读取它。
    """
    path = Path(path)
    path.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("JSON_PROVIDER_API_KEY", ENV_SECRET)
    config_path = path / "core.json"
    if core_json is not None:
        config_path.write_text(json.dumps(core_json, ensure_ascii=False),
                               encoding="utf-8")
    settings = test_settings(path, config_path=str(config_path))
    graph_dir = default_graph_dir(path)
    document = document if document is not None else _portable_document()
    _install_document(graph_dir, document)
    rows = managed_jev_rows() if jev_rows is None else jev_rows
    calls = {"jev": [], "upstream": []}
    app = _split_app(
        settings, graph_dir, calls,
        [json.loads(json.dumps(document, ensure_ascii=False))], jev_rows=rows)
    if sqlite:
        _seed_matching_sqlite(settings)
    # 开源保留账号门（spec §4.3.4）：/admin 读路径像浏览器一样带真实会话。
    client = TestClient(app)
    admin_session(client)
    return SimpleNamespace(
        settings=settings, graph_dir=graph_dir,
        app=app, client=client, calls=calls)


def _runtime(instance):
    return default_tree(kernel_state(instance.app).graph_repo).runtime


def _catalog(instance) -> SqliteCatalog:
    catalog = load_sqlite_catalog(instance.settings.db_path)
    assert catalog is not None, "test fixture SQLite catalog must be readable"
    return catalog


def _issues(instance, *, jev_rows=None, catalog=...):
    """单元调用：SQLite 快照（默认现读） + 画布 runtime + 托管 JEV 行。"""
    if catalog is ...:
        catalog = _catalog(instance)
    if jev_rows is None:
        jev_rows = managed_jev_rows()
    return runtime_mismatch_issues(catalog, _runtime(instance), jev_rows)


def _sql(instance, statement: str, params=()) -> None:
    conn = connect(instance.settings.db_path)
    try:
        conn.execute(statement, params)
        conn.commit()
    finally:
        conn.close()


def _update_provider(instance, **fields) -> None:
    columns = ", ".join(f"{field} = ?" for field in fields)
    _sql(instance, f"UPDATE providers SET {columns} WHERE name = 'local'",
         tuple(fields.values()))


def _delete_provider(instance, name: str = "local") -> None:
    _sql(instance, "DELETE FROM providers WHERE name = ?", (name,))


def _update_model(instance, model_id: str = "fast", **fields) -> None:
    columns = ", ".join(f"{field} = ?" for field in fields)
    _sql(instance, f"UPDATE models SET {columns} WHERE id = ?",
         (*fields.values(), model_id))


def _delete_model(instance, model_id: str = "fast") -> None:
    _sql(instance, "DELETE FROM models WHERE id = ?", (model_id,))


def _write_model_profile(instance, profile_text: str,
                         model_id: str = "fast") -> None:
    _update_model(instance, model_id=model_id, profile=profile_text)


def _save_periods(instance, periods: list[dict]) -> None:
    conn = connect(instance.settings.db_path)
    try:
        TimePeriodRepo(conn).save(copy.deepcopy(periods))
    finally:
        conn.close()


def _drift_issues(body) -> list[dict]:
    return [item for item in body["warnings"] if item["code"] == "runtime_mismatch"]


def _issue_keys(issues) -> set[tuple[str, str, str]]:
    return {
        (issue.params["resource"], issue.params["id"], issue.params["field"])
        for issue in issues
    }


def _payload_keys(items) -> set[tuple[str, str, str]]:
    return {
        (item["params"]["resource"], item["params"]["id"], item["params"]["field"])
        for item in items
    }


# ── 1. 审计最小复现：SQLite 与画布一致、core.json 缺失/未同步 → 无漂移 ─────

@pytest.mark.parametrize(
    "core_json",
    [None, unsynced_core_json()],
    ids=["core-json-absent", "core-json-unsynced"],
)
def test_sqlite_matching_canvas_without_synced_core_json_reports_no_drift(
        tmp_path, monkeypatch, core_json):
    """审计 Important #3 的最小复现：目录事实源是 SQLite，不是 core.json。"""
    instance = _instance(tmp_path, monkeypatch, core_json=core_json)

    response = instance.client.post("/admin/try", json=TRY_BODY)
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["warnings"] == []
    assert body["outcome"]["model"] == "fast"

    # 单元调用：SQLite 快照与画布逐字段一致 + Core JEV 目录一致 → 空列表。
    assert runtime_mismatch_issues(
        _catalog(instance), _runtime(instance), managed_jev_rows()) == []
    # 没有 SQLite 快照时只跳过 SQLite 三段；JEV 仍比较且一致 → 空列表。
    assert runtime_mismatch_issues(
        None, _runtime(instance), managed_jev_rows()) == []


def test_drift_compares_sqlite_and_ignores_unsynced_core_json(
        tmp_path, monkeypatch):
    """SQLite 与画布不一致（且 core.json 也不同）→ 按 SQLite 报告，core.json 不参与。"""
    instance = _instance(tmp_path, monkeypatch, core_json=unsynced_core_json(),
                         sqlite=False)
    response = instance.client.post("/admin/try", json=TRY_BODY)
    assert response.status_code == 200, response.text
    drifts = _drift_issues(response.json())
    keys = _payload_keys(drifts)

    # SQLite 默认行：provider local 的 base_url 是 preset 值、key_env 为空；
    # 没有 fast 模型；时段是默认的 白天/夜间/周末 → 全是数据库目录漂移。
    assert ("provider", "local", "base_url") in keys
    assert ("provider", "local", "key_env") in keys
    assert {
        ("model", "fast", "upstream"),
        ("model", "fast", "provider"),
        ("model", "fast", "profile"),
    } <= keys
    assert {
        ("period", "peak", "name"),
        ("period", "normal", "name"),
        ("period", "offpeak", "name"),
    } <= keys
    assert not [item for item in drifts
                if item["params"]["resource"] in ("jev", "jev_window")]

    conn = connect(instance.settings.db_path)
    try:
        stored_base_url = conn.execute(
            "SELECT base_url FROM providers WHERE name = 'local'"
        ).fetchone()["base_url"]
    finally:
        conn.close()
    provider_base = next(
        item for item in drifts
        if item["params"]["resource"] == "provider"
        and item["params"]["field"] == "base_url")
    assert provider_base["params"]["canvas"] == CANVAS_PROVIDER["base_url"]
    # 目录侧是 SQLite 实际值，不是 core.json 的 http://catalog.test/v1。
    assert provider_base["params"]["catalog"] == stored_base_url
    assert provider_base["params"]["catalog"] != "http://catalog.test/v1"


def test_load_sqlite_catalog_reads_rows_and_drops_provider_secret(
        tmp_path, monkeypatch):
    instance = _instance(tmp_path, monkeypatch)
    conn = connect(instance.settings.db_path)
    try:
        stored = conn.execute(
            "SELECT api_key FROM providers WHERE name = 'local'").fetchone()
        default_model_ids = [row["id"] for row in conn.execute(
            "SELECT id FROM models ORDER BY id")]
    finally:
        conn.close()
    # 数据库里确实存着真实密钥（证明下面的脱敏不是拿空值糊弄）。
    assert stored["api_key"] == STORED_PROVIDER_KEY

    catalog = _catalog(instance)
    assert isinstance(catalog, SqliteCatalog)
    assert catalog.providers == ({
        "name": "local",
        "base_url": CANVAS_PROVIDER["base_url"],
        "key_env": CANVAS_PROVIDER["key_env"],
        "reasoning_format": "openai",
    },)
    assert "api_key" not in catalog.providers[0]
    assert STORED_PROVIDER_KEY not in json.dumps(catalog.providers)
    assert "fast" in [row["id"] for row in catalog.models]
    assert set(catalog.models[0]) == {"id", "upstream", "provider", "profile"}
    assert default_model_ids  # create_app 播种了默认模型，fast 是追加的
    assert catalog.time_periods == tuple(CANVAS_PERIODS)

    # 缺文件 / 非 SQLite 文件 → None（不创建新库，不抛错）。
    missing = tmp_path / "missing.db"
    assert load_sqlite_catalog(missing) is None
    assert not missing.exists()
    corrupt = tmp_path / "corrupt.db"
    corrupt.write_text("definitely not sqlite", encoding="utf-8")
    assert load_sqlite_catalog(corrupt) is None


def test_manual_sqlite_catalog_snapshot_is_accepted(tmp_path, monkeypatch):
    """轻量快照也可由调用方手工构造（行是普通 dict，profile 可为已解析 dict）。"""
    instance = _instance(tmp_path, monkeypatch)
    matching = SqliteCatalog(
        providers=({
            "name": "local",
            "base_url": CANVAS_PROVIDER["base_url"],
            "key_env": CANVAS_PROVIDER["key_env"],
            "reasoning_format": "openai",
        },),
        models=({
            "id": "fast", "upstream": "json-upstream", "provider": "local",
            "profile": CANVAS_MODEL_PROFILE,
        },),
        time_periods=tuple(CANVAS_PERIODS),
    )
    assert runtime_mismatch_issues(
        matching, _runtime(instance), managed_jev_rows()) == []

    drifted = SqliteCatalog(
        providers=({
            "name": "local", "base_url": "http://manual-drift.test/v1",
            "key_env": "", "reasoning_format": "openai", "api_key": "sk-never",
        },),
        models=matching.models,
        time_periods=matching.time_periods,
    )
    issues = runtime_mismatch_issues(
        drifted, _runtime(instance), managed_jev_rows())
    assert _issue_keys(issues) == {
        ("provider", "local", "base_url"),
        ("provider", "local", "key_env"),
    }
    dumped = json.dumps(issues_payload(issues), ensure_ascii=False,
                        allow_nan=False)
    assert "sk-never" not in dumped
    assert "api_key" not in dumped


# ── 2. provider 逐字段比较 ────────────────────────────────────────────────

@pytest.mark.parametrize(
    ("field", "catalog_value"),
    [
        ("base_url", "http://catalog-drift.test/v1"),
        ("key_env", "OTHER_PROVIDER_KEY"),
        ("reasoning_format", "deepseek"),
    ],
)
def test_provider_field_drift_reports_exact_values(
        tmp_path, monkeypatch, field, catalog_value):
    instance = _instance(tmp_path, monkeypatch)
    _update_provider(instance, **{field: catalog_value})

    issues = _issues(instance)
    # provider 的 reasoning_format 变了也不影响 profile 归一化（用画布 provider
    # 的 format 两侧归一化），所以只应有这一条字段提示。
    assert len(issues) == 1, [
        (issue.params["resource"], issue.params["field"]) for issue in issues
    ]
    issue = issues[0]
    assert issue.code == "runtime_mismatch"
    assert issue.level == "hint"
    assert issue.params == {
        "resource": "provider",
        "id": "local",
        "field": field,
        "canvas": CANVAS_PROVIDER[field],
        "catalog": catalog_value,
    }

    response = instance.client.post("/admin/try", json=TRY_BODY)
    assert response.status_code == 200, response.text
    drifts = _drift_issues(response.json())
    assert len(drifts) == 1
    assert drifts[0]["params"] == issue.params
    assert drifts[0]["level"] == "hint"


def test_provider_missing_reports_one_base_url_hint(tmp_path, monkeypatch):
    instance = _instance(tmp_path, monkeypatch)
    _delete_provider(instance)

    issues = _issues(instance)
    assert len(issues) == 1
    assert _issue_keys(issues) == {("provider", "local", "base_url")}
    assert issues[0].params["canvas"] == CANVAS_PROVIDER["base_url"]
    assert issues[0].params["catalog"] is None

    response = instance.client.post("/admin/try", json=TRY_BODY)
    assert response.status_code == 200, response.text
    assert _payload_keys(_drift_issues(response.json())) == {
        ("provider", "local", "base_url")}


def test_provider_base_url_trailing_slash_is_normalized(tmp_path, monkeypatch):
    instance = _instance(tmp_path, monkeypatch)
    _update_provider(instance, base_url=CANVAS_PROVIDER["base_url"] + "/")

    assert _issues(instance) == []
    response = instance.client.post("/admin/try", json=TRY_BODY)
    assert response.status_code == 200, response.text
    assert response.json()["warnings"] == []


# ── 3. model 比较（恢复）：upstream/provider/profile 叶子 ──────────────────

@pytest.mark.parametrize(
    ("field", "catalog_value"),
    [("upstream", "other-upstream"), ("provider", "other-provider")],
)
def test_model_upstream_and_provider_drift_reports_exact_values(
        tmp_path, monkeypatch, field, catalog_value):
    instance = _instance(tmp_path, monkeypatch)
    _update_model(instance, **{field: catalog_value})

    issues = _issues(instance)
    assert len(issues) == 1, [
        (issue.params["resource"], issue.params["field"]) for issue in issues
    ]
    issue = issues[0]
    assert issue.params == {
        "resource": "model",
        "id": "fast",
        "field": field,
        "canvas": {"upstream": "json-upstream", "provider": "local"}[field],
        "catalog": catalog_value,
    }

    response = instance.client.post("/admin/try", json=TRY_BODY)
    assert response.status_code == 200, response.text
    drifts = _drift_issues(response.json())
    assert len(drifts) == 1
    assert drifts[0]["params"]["resource"] == "model"
    assert drifts[0]["params"]["field"] == field


def test_model_profile_leaf_drift_reports_profile_path(tmp_path, monkeypatch):
    """profile 按叶子比较：capability 与 reasoning 子字段各自定位到 profile.<path>。"""
    instance = _instance(tmp_path, monkeypatch)
    mutated = copy.deepcopy(CANVAS_MODEL_PROFILE)
    mutated["capability"] = "SQLite 侧能力"
    mutated["domains"] = ["other"]
    mutated["reasoning"]["default"] = "high"
    mutated["reasoning"]["efforts"]["high"] = "max"
    _write_model_profile(instance, json.dumps(mutated, ensure_ascii=False))

    issues = _issues(instance)
    by_field = {issue.params["field"]: issue for issue in issues}
    assert set(by_field) == {
        "profile.capability",
        "profile.domains",
        "profile.reasoning.default",
        "profile.reasoning.efforts.high",
    }, sorted(by_field)
    assert by_field["profile.capability"].params["canvas"] == \
        CANVAS_MODEL_PROFILE["capability"]
    assert by_field["profile.capability"].params["catalog"] == "SQLite 侧能力"
    assert by_field["profile.domains"].params["canvas"] == ["json"]
    assert by_field["profile.domains"].params["catalog"] == ["other"]
    assert by_field["profile.reasoning.default"].params["canvas"] == "off"
    assert by_field["profile.reasoning.default"].params["catalog"] == "high"
    assert by_field["profile.reasoning.efforts.high"].params["canvas"] == "high"
    assert by_field["profile.reasoning.efforts.high"].params["catalog"] == "max"
    assert all(issue.params["resource"] == "model"
               and issue.params["id"] == "fast"
               and issue.level == "hint" for issue in issues)

    response = instance.client.post("/admin/try", json=TRY_BODY)
    assert response.status_code == 200, response.text
    assert _payload_keys(_drift_issues(response.json())) == {
        ("model", "fast", field) for field in by_field}


def test_equivalent_profile_projection_reports_no_model_drift(
        tmp_path, monkeypatch):
    """SQLite profile 经与画布同一套 validate/normalize 投影后等价 → 不报漂移。"""
    instance = _instance(tmp_path, monkeypatch)
    # capability 两侧空白被 strip、reasoning 键顺序不同、整体键顺序不同 →
    # 投影后与画布 runtime 完全一致。
    equivalent = {
        "reasoning": {
            "default": "off",
            "efforts": {"high": "high", "off": None},
        },
        "domains": ["json"],
        "capability": f"  {CANVAS_MODEL_PROFILE['capability']}  ",
    }
    _write_model_profile(instance, json.dumps(equivalent, ensure_ascii=False))

    assert _issues(instance) == []
    response = instance.client.post("/admin/try", json=TRY_BODY)
    assert response.status_code == 200, response.text
    assert response.json()["warnings"] == []


def test_model_missing_in_sqlite_reports_upstream_provider_and_profile(
        tmp_path, monkeypatch):
    instance = _instance(tmp_path, monkeypatch)
    _delete_model(instance)

    issues = _issues(instance)
    assert len(issues) == 3
    assert _issue_keys(issues) == {
        ("model", "fast", "upstream"),
        ("model", "fast", "provider"),
        ("model", "fast", "profile"),
    }
    by_field = {issue.params["field"]: issue for issue in issues}
    assert by_field["upstream"].params["canvas"] == "json-upstream"
    assert by_field["provider"].params["canvas"] == "local"
    assert by_field["profile"].params["canvas"] == \
        _runtime(instance).backends.models[0]["profile"]
    assert all(issue.params["catalog"] is None for issue in issues)
    assert all(issue.level == "hint" for issue in issues)

    response = instance.client.post("/admin/try", json=TRY_BODY)
    assert response.status_code == 200, response.text
    assert _payload_keys(_drift_issues(response.json())) == {
        ("model", "fast", "upstream"),
        ("model", "fast", "provider"),
        ("model", "fast", "profile"),
    }


def test_extra_sqlite_model_is_not_a_conflict(tmp_path, monkeypatch):
    instance = _instance(tmp_path, monkeypatch)
    _sql(instance,
         "INSERT OR REPLACE INTO models (id, upstream, provider, profile) "
         "VALUES ('extra-sqlite-model', 'extra', 'local', '{}')")

    assert _issues(instance) == []
    response = instance.client.post("/admin/try", json=TRY_BODY)
    assert response.status_code == 200, response.text
    assert response.json()["warnings"] == []


@pytest.mark.parametrize("profile_text", ["{not-json", "[]", "", '{"reasoning": "bad"}'])
def test_invalid_legacy_profile_json_in_sqlite_does_not_crash(
        tmp_path, monkeypatch, profile_text):
    """损坏/非对象/非法 reasoning 的旧 profile 行只降级为差异提示，不把 /try 打挂。"""
    instance = _instance(tmp_path, monkeypatch)
    _write_model_profile(instance, profile_text)

    issues = _issues(instance)
    assert issues, "invalid SQLite profile must surface as profile drift hints"
    assert all(issue.params["resource"] == "model"
               and issue.params["field"].startswith("profile")
               and issue.level == "hint" for issue in issues)

    response = instance.client.post("/admin/try", json=TRY_BODY)
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["outcome"]["model"] == "fast"
    drifts = _drift_issues(body)
    assert drifts and all(item["level"] == "hint" for item in drifts)


def test_legacy_nan_profile_values_are_json_safe(tmp_path, monkeypatch):
    """旧库 ``models.profile`` 里的 NaN 归一化为 "NaN"，params 仍可严格 JSON 序列化。"""
    instance = _instance(tmp_path, monkeypatch)
    _write_model_profile(
        instance,
        '{"domains": [], "tier": "small", "capability": NaN}')

    issues = _issues(instance)
    assert issues
    payload = issues_payload(issues)
    # allow_nan=False：任何未归一化的 NaN/Infinity 都会在这里失败。
    json.dumps(payload, ensure_ascii=False, allow_nan=False)
    capability = next(item for item in payload
                      if item["params"]["field"] == "profile.capability")
    assert capability["params"]["catalog"] == "NaN"

    response = instance.client.post("/admin/try", json=TRY_BODY)
    assert response.status_code == 200, response.text
    json.dumps(response.json(), ensure_ascii=False, allow_nan=False)


def test_model_profile_secret_fields_are_redacted(tmp_path, monkeypatch):
    """profile 里的 api_key/authorization 类键被跳过/脱敏，值永不进入提示。"""
    instance = _instance(tmp_path, monkeypatch)
    secret_profile = copy.deepcopy(CANVAS_MODEL_PROFILE)
    secret_profile["metadata"] = {
        "authorization": "Bearer sk-profile-auth-secret",
        "api_key": "sk-profile-api-secret",
        "note": "leak-check",
    }
    _write_model_profile(
        instance, json.dumps(secret_profile, ensure_ascii=False))

    issues = _issues(instance)
    assert _issue_keys(issues) == {("model", "fast", "profile.metadata.note")}
    dumped = json.dumps(issues_payload(issues), ensure_ascii=False,
                        allow_nan=False)
    for needle in ("sk-profile-auth-secret", "sk-profile-api-secret",
                   "authorization", "api_key"):
        assert needle not in dumped

    response = instance.client.post("/admin/try", json=TRY_BODY)
    assert response.status_code == 200, response.text
    assert "sk-profile-auth-secret" not in response.text
    assert "sk-profile-api-secret" not in response.text


# ── 4. 时段逐字段比较 ─────────────────────────────────────────────────────

@pytest.mark.parametrize(
    ("rid", "field", "catalog_value"),
    [
        ("peak", "days", [0, 1, 2, 3, 4, 5, 6]),
        ("peak", "start", "10:00"),
        ("peak", "end", "19:00"),
    ],
)
def test_period_field_drift_reports_exact_values(
        tmp_path, monkeypatch, rid, field, catalog_value):
    instance = _instance(tmp_path, monkeypatch)
    periods = copy.deepcopy(CANVAS_PERIODS)
    target = next(item for item in periods if item["name"] == rid)
    target[field] = catalog_value
    _save_periods(instance, periods)

    issues = _issues(instance)
    assert len(issues) == 1, [
        (issue.params["resource"], issue.params["id"], issue.params["field"])
        for issue in issues
    ]
    issue = issues[0]
    canvas_period = next(item for item in CANVAS_PERIODS if item["name"] == rid)
    assert issue.params == {
        "resource": "period",
        "id": rid,
        "field": field,
        "canvas": canvas_period[field],
        "catalog": catalog_value,
    }

    response = instance.client.post("/admin/try", json=TRY_BODY)
    assert response.status_code == 200, response.text
    drifts = _drift_issues(response.json())
    assert len(drifts) == 1
    assert drifts[0]["params"] == issue.params


def test_period_missing_reports_one_name_hint(tmp_path, monkeypatch):
    instance = _instance(tmp_path, monkeypatch)
    _save_periods(instance, [item for item in CANVAS_PERIODS
                             if item["name"] != "offpeak"])

    issues = _issues(instance)
    assert len(issues) == 1
    assert _issue_keys(issues) == {("period", "offpeak", "name")}
    assert issues[0].params["canvas"] == "offpeak"
    assert issues[0].params["catalog"] is None

    response = instance.client.post("/admin/try", json=TRY_BODY)
    assert response.status_code == 200, response.text
    assert _payload_keys(_drift_issues(response.json())) == {
        ("period", "offpeak", "name")}


def test_extra_sqlite_period_is_not_a_conflict(tmp_path, monkeypatch):
    instance = _instance(tmp_path, monkeypatch)
    _save_periods(instance, [*CANVAS_PERIODS, {
        "name": "weekend", "days": [5, 6], "start": "00:00", "end": "00:00",
    }])

    assert _issues(instance) == []
    response = instance.client.post("/admin/try", json=TRY_BODY)
    assert response.status_code == 200, response.text
    assert response.json()["warnings"] == []


# ── 5. JEV（Core 托管目录）与窗口 ──────────────────────────────────────────

@pytest.mark.parametrize(
    ("resource", "field", "catalog_value"),
    [
        ("jev", "base_url", "http://catalog-jev.test"),
        ("jev", "model", "other-model"),
        ("jev", "timeout_seconds", 7.5),
        ("jev", "state_template", "【请求】{request}"),
        ("jev_window", "input_tokens", 2048),
        ("jev_window", "context_tokens", 8192),
    ],
)
def test_jev_field_and_window_drift_reports_exact_values(
        tmp_path, monkeypatch, resource, field, catalog_value):
    instance = _instance(tmp_path, monkeypatch)
    rows = managed_jev_rows()
    rows[0][field] = catalog_value

    issues = _issues(instance, jev_rows=rows)
    assert len(issues) == 1, [
        (issue.params["resource"], issue.params["field"]) for issue in issues
    ]
    issue = issues[0]
    canvas_value = {
        ("jev", "base_url"): JEV_ORIGIN,
        ("jev", "model"): "json-jev",
        ("jev", "timeout_seconds"): 5.0,
        ("jev", "state_template"): DEFAULT_STATE_TEMPLATE,
        ("jev_window", "input_tokens"): 1024,
        ("jev_window", "context_tokens"): 4096,
    }[(resource, field)]
    assert issue.params == {
        "resource": resource,
        "id": "json-jev-service",
        "field": field,
        "canvas": canvas_value,
        "catalog": catalog_value,
    }
    assert issue.level == "hint"


def test_jev_missing_service_reports_one_id_hint(tmp_path, monkeypatch):
    instance = _instance(tmp_path, monkeypatch, jev_rows=[])
    issues = runtime_mismatch_issues(
        _catalog(instance), _runtime(instance), [])
    assert len(issues) == 1
    assert _issue_keys(issues) == {("jev", "json-jev-service", "id")}
    assert issues[0].params["canvas"] == "json-jev-service"
    assert issues[0].params["catalog"] is None


def test_unreadable_jev_catalog_skips_jev_comparison(tmp_path, monkeypatch):
    """读不到目录（None）必须跳过 JEV 比较，不能被当成「目录为空」造假 hint。"""
    instance = _instance(tmp_path, monkeypatch)
    catalog = _catalog(instance)
    runtime = _runtime(instance)
    assert runtime_mismatch_issues(catalog, runtime, None) == []
    assert runtime_mismatch_issues(catalog, runtime, managed_jev_rows()) == []
    # 目录确实为空（[]）时才报 jev.id hint。
    empty = runtime_mismatch_issues(catalog, runtime, [])
    assert [issue.params["resource"] for issue in empty] == ["jev"]
    # 即使 SQLite 目录不可读（None），JEV 仍继续比较并报告漂移。
    drifted_rows = managed_jev_rows()
    drifted_rows[0]["model"] = "other-model"
    only_jev = runtime_mismatch_issues(None, runtime, drifted_rows)
    assert _issue_keys(only_jev) == {("jev", "json-jev-service", "model")}


def test_jev_comparison_ignores_key_env_and_token_id(tmp_path, monkeypatch):
    """``key_env`` 不再是凭据来源，``token_id`` 只属于目录：两者都不参与比较。"""
    instance = _instance(tmp_path, monkeypatch)
    rows = managed_jev_rows()
    rows[0]["token_id"] = 999
    rows[0]["key_env"] = "OLD_ROUTER_JEV_KEY"
    assert _issues(instance, jev_rows=rows) == []


# ── 6. SQLite 不可读：只跳过数据库三段，JEV 仍继续（/try 仍 200） ─────────

def test_broken_sqlite_skips_database_hints_but_still_compares_jev(
        tmp_path, monkeypatch):
    rows = managed_jev_rows()
    rows[0]["model"] = "other-model"
    instance = _instance(tmp_path, monkeypatch, jev_rows=rows)
    _sql(instance, "DROP TABLE providers")
    # 缺表 → 整个 SQLite 快照不可读（返回 None 并记 warning），绝不部分比较。
    assert load_sqlite_catalog(instance.settings.db_path) is None

    response = instance.client.post("/admin/try", json=TRY_BODY)
    assert response.status_code == 200, response.text
    body = response.json()
    drifts = _drift_issues(body)
    assert [(item["params"]["resource"], item["params"]["field"])
            for item in drifts] == [("jev", "model")]
    assert drifts[0]["params"]["canvas"] == "json-jev"
    assert drifts[0]["params"]["catalog"] == "other-model"
    assert all(item["level"] == "hint" for item in drifts)
    # 执行仍来自画布。
    assert body["outcome"]["model"] == "fast"
    assert instance.calls["upstream"] == []


def test_guarded_section_skips_only_the_failing_section_and_warns_once(
        tmp_path, monkeypatch, caplog):
    """单段比较意外抛错只丢该段 hint；每段只告警一次。"""
    instance = _instance(tmp_path, monkeypatch)
    _update_model(instance, upstream="sqlite-upstream")

    def boom(catalog, runtime):
        raise RuntimeError("provider comparison exploded")

    monkeypatch.setattr(consistency, "_provider_issues", boom)
    consistency._warned_sections.discard("provider")
    with caplog.at_level(logging.WARNING, logger="router.control.consistency"):
        issues = runtime_mismatch_issues(
            _catalog(instance), _runtime(instance), managed_jev_rows())
        again = runtime_mismatch_issues(
            _catalog(instance), _runtime(instance), managed_jev_rows())
    # provider 段被跳过，model 段仍产出漂移提示。
    assert _issue_keys(issues) == {("model", "fast", "upstream")}
    assert _issue_keys(again) == {("model", "fast", "upstream")}
    warnings = [record for record in caplog.records
                if "'provider'" in record.getMessage()
                and "drift check" in record.getMessage()]
    assert len(warnings) == 1


# ── 7. 提示不改变执行；全量草稿；密钥纪律 ─────────────────────────────────

def test_drift_does_not_change_execution(tmp_path, monkeypatch):
    drift = _instance(tmp_path / "drift", monkeypatch)
    _update_provider(drift, base_url="http://drift-catalog.test/v1")
    drift_response = drift.client.post("/admin/try", json=TRY_BODY)
    assert drift_response.status_code == 200, drift_response.text
    drift_body = drift_response.json()
    assert _drift_issues(drift_body), "SQLite drift must report hints"
    assert drift.calls["jev"], "drifted run did not call the canvas JEV"

    clean = _instance(tmp_path / "clean", monkeypatch)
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
    assert drift.calls["upstream"] == [] and clean.calls["upstream"] == []


def test_full_draft_without_tree_id_reports_draft_runtime_drift(
        tmp_path, monkeypatch):
    instance = _instance(tmp_path, monkeypatch)
    # 让 SQLite provider base_url 漂移：草稿里的运行资源仍按画布声明报告。
    _update_provider(instance, base_url="http://catalog-drift.test/v1")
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
    assert len(drifts) == 1
    assert drifts[0]["params"] == {
        "resource": "provider",
        "id": "local",
        "field": "base_url",
        "canvas": CANVAS_PROVIDER["base_url"],
        "catalog": "http://catalog-drift.test/v1",
    }
    assert drifts[0]["level"] == "hint"

    # 执行严格来自草稿：模型/JEV/目标都使用草稿运行字段，dry-run 不调用上游。
    assert payload["outcome"]["model"] == "fast"
    assert payload["outcome"]["target_id"] == "fast-target"
    assert instance.calls["jev"] and instance.calls["jev"][0]["model"] == "json-jev"
    assert instance.calls["upstream"] == []


@pytest.mark.parametrize("present", [True, False])
def test_provider_key_env_is_never_resolved(tmp_path, monkeypatch, present):
    """Setting or clearing the declared env var changes nothing at all."""
    document = _portable_document()
    document["backends"]["providers"][0]["key_env"] = "ROUTER_UNSET_PROVIDER_KEY"
    if present:
        monkeypatch.setenv("ROUTER_UNSET_PROVIDER_KEY", "sk-peripheral-secret")
    else:
        monkeypatch.delenv("ROUTER_UNSET_PROVIDER_KEY", raising=False)
    instance = _instance(tmp_path, monkeypatch, document=document,
                         core_json=unsynced_core_json())
    _update_provider(instance, key_env="ROUTER_UNSET_PROVIDER_KEY")

    response = instance.client.post("/admin/try", json=TRY_BODY)
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["warnings"] == []
    # 执行仍用画布快照。
    assert body["outcome"]["model"] == "fast"
    assert instance.calls["jev"] and instance.calls["jev"][0]["model"] == "json-jev"


def test_secret_values_never_leak_into_drift_payloads(tmp_path, monkeypatch):
    instance = _instance(tmp_path, monkeypatch)
    # 制造 provider 漂移（hint 会带 canvas/catalog 两侧值），SQLite 里同时存着
    # 真实 provider key；两者都不得进入响应或 params。
    _update_provider(instance, base_url=CANVAS_PROVIDER["base_url"] + "-drift",
                     reasoning_format="deepseek")
    response = instance.client.post("/admin/try", json=TRY_BODY)
    assert response.status_code == 200, response.text
    assert ENV_SECRET not in response.text
    assert STORED_PROVIDER_KEY not in response.text

    drifts = _drift_issues(response.json())
    assert drifts, "drifted SQLite catalog must produce hints"
    for item in drifts:
        dumped = json.dumps(item, ensure_ascii=False, allow_nan=False)
        assert ENV_SECRET not in dumped
        assert STORED_PROVIDER_KEY not in dumped
        for needle in ("api_key", "authorization", "key_present", "key_source"):
            assert needle not in dumped

    issues = _issues(instance)
    payload_dump = json.dumps(issues_payload(issues), ensure_ascii=False,
                              allow_nan=False)
    assert STORED_PROVIDER_KEY not in payload_dump
    assert ENV_SECRET not in payload_dump

    graph_files = list(Path(instance.graph_dir, "graphs").glob("*.json"))
    assert graph_files, "no canvas file was written"
    for path in graph_files:
        assert ENV_SECRET.encode() not in path.read_bytes()
        assert STORED_PROVIDER_KEY.encode() not in path.read_bytes()
    catalog = (Path(instance.graph_dir) / "jev-services.json").read_bytes()
    assert ENV_SECRET.encode() not in catalog
    assert STORED_PROVIDER_KEY.encode() not in catalog
    assert b"api_key" not in catalog


def test_safe_value_redacts_secrets_and_normalizes_json_values():
    deep = {"leaf": "value"}
    for _ in range(consistency._MAX_SAFE_DEPTH + 5):
        deep = {"nested": deep}
    value = consistency._safe_value({
        "api_key": "sk-secret",
        "Authorization": "Bearer secret",
        "key_present": True,
        "key_source": "stored",
        "monkey": "kept",            # 不做包含 key 的模糊匹配
        "numbers": [float("nan"), float("inf"), float("-inf")],
        "deep": deep,
        "object": object(),
        (1, 2): "tuple-key",
    })
    assert "api_key" not in value
    assert "Authorization" not in value
    assert "key_present" not in value
    assert "key_source" not in value
    assert value["monkey"] == "kept"
    assert value["numbers"] == ["NaN", "Infinity", "-Infinity"]
    assert value["(1, 2)"] == "tuple-key"
    rendered = json.dumps(value, ensure_ascii=False, allow_nan=False)
    assert "<nested too deep>" in rendered
    assert "sk-secret" not in rendered and "Bearer secret" not in rendered


@pytest.mark.parametrize(
    ("resource", "field"),
    [
        ("provider", "api_key"),
        ("provider", "name"),
        ("model", "profile.api_key"),
        ("model", "profile.metadata.authorization"),
        ("model", "profile.metadata.key_present"),
        ("jev", "key_env"),
        ("period", "api_key"),
    ],
)
def test_hint_whitelist_rejects_secret_or_unknown_fields(resource, field):
    with pytest.raises(ValueError):
        consistency._hint(resource, "x", field, "canvas", "catalog")


# ── 8. 呈现层：params 透出，level 永远是 hint；按来源区分文案 ─────────────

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
    assert "SQLite 数据库目录" in presented["zh"]
    assert "SQLite database catalog" in presented["en"]
    assert "仅提示，不阻断执行" in presented["zh"]
    assert "hint only" in presented["en"]
    assert "全局 JSON" not in presented["zh"]
    assert "global JSON" not in presented["en"]
    assert presented["params"] == {
        "resource": "provider", "id": "local", "field": "base_url",
        "canvas": "http://canvas.test/v1", "catalog": None,
    }


@pytest.mark.parametrize(
    ("resource", "field", "zh_source", "en_source", "kind"),
    [
        ("provider", "base_url", "SQLite 数据库目录", "SQLite database catalog", "provider"),
        ("model", "profile.capability", "SQLite 数据库目录", "SQLite database catalog", "model"),
        ("period", "start", "SQLite 数据库目录", "SQLite database catalog", "period"),
        ("jev", "model", "Core 托管 JEV 目录", "Core-managed JEV catalog", "JEV"),
        ("jev_window", "input_tokens", "Core 托管 JEV 目录", "Core-managed JEV catalog", "JEV"),
    ],
)
def test_issues_payload_wording_distinguishes_catalog_sources(
        resource, field, zh_source, en_source, kind):
    issue = Issue(
        code="runtime_mismatch", level="hint",
        params={"resource": resource, "id": "rid", "field": field,
                "canvas": "canvas-value", "catalog": "catalog-value"})
    presented = issues_payload([issue])[0]
    assert presented["level"] == "hint"
    assert zh_source in presented["zh"]
    assert en_source in presented["en"]
    assert f"{kind} rid" in presented["zh"]
    assert f"{kind} rid" in presented["en"]
    assert "仅提示，不阻断执行" in presented["zh"]
    assert "hint only" in presented["en"]
    if resource in ("jev", "jev_window"):
        assert "SQLite" not in presented["zh"] and "SQLite" not in presented["en"]
    else:
        assert "JEV" not in presented["zh"] and "JEV" not in presented["en"]
    assert presented["zh"] != presented["en"]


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


# ── 9. 目录里没有该服务：试算 fail closed ────────────────────────────────

def test_try_fails_closed_when_the_jev_service_is_not_in_the_catalog(
        tmp_path, monkeypatch):
    instance = _instance(tmp_path, monkeypatch, jev_rows=[])
    response = instance.client.post("/admin/try", json=TRY_BODY)
    assert response.status_code == 422, response.text
    assert response.json()["detail"] == "unknown_jev_service"
    assert instance.calls["jev"] == []
