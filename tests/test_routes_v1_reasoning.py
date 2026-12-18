"""外围执行数据面的推理能力注入：内核决策 → 外围上游请求。

Task 6 起执行目录来自全局 JSON（``app.state.catalog.providers``），推理能力仍由
内核决策携带（画布运行配置里的 provider ``reasoning_format`` + 模型 profile），
外围只按决策的 provider 名/URL 找目录并注入 ``Authorization``。本文件因此改为
「core.json providers 段 + 画布 runtime 里的推理声明」播种，不再调用已删除的
目录写端点（``PUT /admin/providers`` / ``PUT /admin/models``）。
"""
import json
from types import SimpleNamespace

import httpx
import pytest
from fastapi.testclient import TestClient

from router.upstream.runtime_keys import tree_scope
from router.store.db import connect
from tests.routing_fixtures import (
    DEFAULT_INPUT_TOKENS,
    default_graph_dir,
    DEFAULT_CONTEXT_TOKENS,
    DEFAULT_PERIODS,
    default_jev_dict,
    deliver_decision_events,
    kernel_state,
    recording_core_app,
    admin_session,
    seed_execution_catalog,
    split_app,
    test_settings,
    tree_dict,
)

TEXT = "今天天气怎么样"
PROVIDER_BASE_URL = "http://upstream.test/v1"
PROVIDER_KEY_ENV = "REASONING_PROVIDER_API_KEY"
PROVIDER_SECRET = "reasoning-provider-secret"


class Chunks(httpx.AsyncByteStream):
    async def __aiter__(self):
        yield b"data: hi\n\n"


class StreamingTransport(httpx.AsyncBaseTransport):
    def __init__(self):
        self.requests = []

    async def handle_async_request(self, request):
        self.requests.append({"body": json.loads(await request.aread())})
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, stream=Chunks())


def core_config(tmp_path):
    """全局 JSON 目录：只声明 provider 的非密钥事实（Key 走环境变量）。"""
    path = tmp_path / "core.json"
    path.write_text(json.dumps({"providers": [{
        "name": "local", "base_url": PROVIDER_BASE_URL,
        "key_env": PROVIDER_KEY_ENV, "reasoning_format": "openai",
    }]}), encoding="utf-8")
    return path


@pytest.fixture(autouse=True)
def _provider_key(monkeypatch):
    monkeypatch.setenv(PROVIDER_KEY_ENV, PROVIDER_SECRET)


def harness(tmp_path, *, streaming=False):
    """Peripheral app + in-process kernel; the kernel only decides, the
    peripheral performs the (mock) upstream call and its execution is observed."""
    requests = []

    def handler(request):
        requests.append({"body": json.loads(request.content)})
        return httpx.Response(200, json={"choices": [], "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2}})

    transport = StreamingTransport() if streaming else httpx.MockTransport(handler)
    settings = test_settings(
        tmp_path, config_path=str(core_config(tmp_path)))
    graph_dir = default_graph_dir(tmp_path)
    kernel, sink = recording_core_app(graph_dir=graph_dir)
    app = split_app(
        settings=settings, kernel=kernel, transport=transport, graph_dir=graph_dir)
    # 开源保留（spec §4.3.2）：公开 /v1 的执行目录是外围 SQLite。把画布运行配置
    # 声明的 provider/base_url 与逻辑模型（qwen3-8b）种进去，公开入口的
    # sqlite_backend_for_decision 才能解析；Key 走 core.json 声明的 key_env。
    conn = connect(settings.db_path)
    try:
        seed_execution_catalog(
            conn, provider="local", base_url=PROVIDER_BASE_URL,
            key_env=PROVIDER_KEY_ENV,
            models=[("qwen3-8b", "qwen3-8b", "{}")])
    finally:
        conn.close()
    client = TestClient(app)
    # 合并后的外围保留开源账号门（spec §4.3.4/§8）：/admin 调用携带会话。
    admin_session(client)
    return SimpleNamespace(
        app=app, client=client, sink=sink,
        requests=transport.requests if streaming else requests)


def direct_graph(reasoning=None, *, omit_reasoning=False):
    """start → target（qwen3-8b）；直连图不激活问题节点。

    ``omit_reasoning=True`` 模拟控制台保存后的真实产物：目标模型只有 ``model``，
    不带 ``reasoning`` 键（与显式 ``null`` 语义相同，都必须完全透传）。
    """
    model = {"model": "qwen3-8b"}
    if not omit_reasoning:
        model["reasoning"] = reasoning
    return {
        "id": "root", "type": "graph",
        "nodes": [
            {"id": "start", "type": "start"},
            {"id": "direct", "type": "target", "priority": 1,
             "models": [model]},
        ],
        "edges": [{
            "id": "e-start-direct", "source": "start", "source_port": "out",
            "target": "direct", "target_port": "in_1", "condition": None,
        }],
        "error_fallback": "direct",
    }


def runtime(reasoning=None, *, provider_format="openai"):
    """画布运行配置：provider 声明 + 唯一模型的推理 profile（无密钥）。"""
    profile = {} if reasoning is None else {"reasoning": reasoning}
    return {
        "backends": {
            "providers": [{
                "name": "local", "base_url": PROVIDER_BASE_URL, "key_env": "",
                "reasoning_format": provider_format,
            }],
            "models": [{
                "id": "qwen3-8b", "upstream": "qwen3-8b",
                "provider": "local", "profile": profile,
            }],
        },
        "jev": default_jev_dict(),
        "jev_window": {"input_tokens": DEFAULT_INPUT_TOKENS,
                       "context_tokens": DEFAULT_CONTEXT_TOKENS},
        "time_periods": DEFAULT_PERIODS,
    }


def activate(h, *, reasoning=None, provider_format="openai", level=None,
             omit_level=False):
    """保存并启用一棵画布：运行配置（含推理声明）随画布显式提交。"""
    body = tree_dict("default-tree", root=direct_graph(level, omit_reasoning=omit_level))
    body.update(runtime(reasoning, provider_format=provider_format))
    body["root_token_id"] = 5
    body.pop("enabled", None)
    body.pop("default", None)
    client = h.client
    existing = client.get("/admin/trees/default-tree")
    if existing.status_code == 200:
        body["base_document_sha256"] = existing.json()["tree"]["document_sha256"]
        response = client.put("/admin/trees/default-tree", json=body)
    else:
        response = client.post("/admin/trees", json=body)
    assert response.status_code in (200, 201), response.text
    assert client.post("/admin/trees/default-tree/enable").status_code == 200


def chat(client, **body):
    return client.post("/v1/chat/completions", json={"messages": [{"role": "user", "content": TEXT}], **body})


@pytest.mark.parametrize("omit_level", [False, True], ids=["tier-null", "tier-omitted"])
@pytest.mark.parametrize("fields", [
    {
        "reasoning_effort": "client",
        "reasoning": {"effort": "client"},
        "thinking": {"type": "enabled"},
        "enable_thinking": True,
    },
    {
        "reasoning_effort": None,
        "reasoning": None,
        "thinking": None,
        "enable_thinking": None,
        "chat_template_kwargs": {"enable_thinking": None, "keep": 1},
    },
    {},
])
def test_null_reasoning_is_full_passthrough(tmp_path, fields, omit_level):
    h = harness(tmp_path)
    activate(h, omit_level=omit_level)
    response = chat(h.client, **fields)
    assert response.status_code == 200
    assert "x-sr-reasoning" not in response.headers
    sent = h.requests[-1]["body"]
    assert sent["model"] == "qwen3-8b"
    for key in (
        "reasoning_effort", "reasoning", "thinking", "enable_thinking",
        "chat_template_kwargs",
    ):
        if key in fields:
            assert sent[key] == fields[key]
        else:
            assert key not in sent


FORMAT_CASES = [
    ("openai", {"off": None, "high": "high"}, "high", {"reasoning_effort": "high"}),
    ("deepseek", {"off": None, "high": "high"}, "high", {"thinking": {"type": "enabled"}, "reasoning_effort": "high"}),
    ("qwen", {"off": None, "on": None}, "on", {"enable_thinking": True}),
    ("qwen-chat-template", {"off": None, "on": None}, "on", {"chat_template_kwargs": {"keep": 1, "enable_thinking": True}}),
    ("openrouter", {"off": None, "high": "high"}, "high", {"reasoning": {"effort": "high"}}),
    ("zai", {"off": None, "high": "high"}, "high", {"thinking": {"type": "enabled", "clear_thinking": False}, "reasoning_effort": "high"}),
    ("together", {"off": None, "high": "high"}, "high", {"reasoning": {"enabled": True}, "reasoning_effort": "high"}),
    ("string-thinking", {"off": None, "high": "high"}, "high", {"thinking": "high"}),
    ("ant-ling", {"off": None, "high": "high"}, "high", {"reasoning": {"effort": "high"}}),
]


@pytest.mark.parametrize("fmt,efforts,level,expected", FORMAT_CASES)
def test_reasoning_injection_per_format(tmp_path, fmt, efforts, level, expected):
    h = harness(tmp_path)
    activate(h, reasoning={"format": fmt, "efforts": efforts}, level=level)
    response = chat(h.client, reasoning_effort="client", thinking="client", enable_thinking=False, chat_template_kwargs={"keep": 1})
    assert response.status_code == 200, response.text
    assert response.headers["x-sr-reasoning"] == level
    sent = h.requests[-1]["body"]
    for key, value in expected.items():
        assert sent[key] == value, (fmt, key)
    # 决策事件由内核产生（外围不再有请求日志）：投递给外围接收口后读取。
    deliver_decision_events(h.app, h.sink)
    record = h.client.get("/admin/requests/recent").json()["requests"][0]
    assert record["reasoning"] == level
    assert record["tree_id"] == "default-tree"


def test_provider_format_inheritance_and_model_override(tmp_path):
    h = harness(tmp_path)
    activate(h, reasoning={"format": "qwen", "efforts": {"off": None, "on": None}},
             provider_format="deepseek", level="on")
    assert chat(h.client).status_code == 200
    assert h.requests[-1]["body"]["enable_thinking"] is True


def test_streaming_request_injects_reasoning_and_releases(tmp_path):
    h = harness(tmp_path, streaming=True)
    activate(h, reasoning={"efforts": {"off": None, "high": "high"}}, level="high")
    response = chat(h.client, stream=True)
    assert response.status_code == 200
    assert response.headers["x-sr-reasoning"] == "high"
    # 正文首帧是决策元数据 chunk；上游 SSE 内容原样跟在后面。
    metadata_frame, _, payload_frame = response.text.partition("\n\n")
    assert '"system_fingerprint":"routepilot.v1.' in metadata_frame
    assert payload_frame == "data: hi\n\n"
    assert h.requests[-1]["body"]["reasoning_effort"] == "high"
    # 公开 /v1 是 Auto 路由：活动图的 tree.id 为 default-tree。
    assert kernel_state(h.app).balancer.inflight(
        "qwen3-8b", scope=tree_scope("default-tree")) == 0
