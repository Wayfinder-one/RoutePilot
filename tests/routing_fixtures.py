import json
from pathlib import Path

import httpx

from router.config import DEFAULT_ADMIN_EMAIL, DEFAULT_ADMIN_PASSWORD, Settings
from router.jev.config import DEFAULT_STATE_TEMPLATE
from router.jev.window import DEFAULT_CONTEXT_TOKENS, DEFAULT_INPUT_TOKENS
from router.routing.graph.validate import EnableContext
from router.routing.request_facts import RequestFacts


def test_request_facts(value=False):
    """测试专用 RequestFacts 构造器；生产代码不得有任何事实默认值。"""
    return RequestFacts({"has_tool_history": value})


test_request_facts.__test__ = False


def test_settings(tmp_path, **overrides):
    """无状态外围配置：只有监听/内核边界/token-factory/全局 JSON 字段。

    默认带一套 token-factory 管理面配置：Core/Console 的 JEV 凭据都来自它，
    测试用 :class:`TokenFactoryMockTransport` 应答（不访问网络）。


    ``config_path`` 默认指向 ``tmp_path`` 下不存在的 core.json（确定性空目录 +
    warning），不再依赖 CWD 里恰好有没有 ``config.json``；需要真实目录的用例
    显式覆盖 ``config_path``。
    """
    values = {
        "config_path": str(Path(tmp_path) / "core.json"),
        # 合并后的外围一律使用 SQLite（公开执行目录 + 账号 + 审计）：默认把库
        # 落在 tmp_path 下，避免所有用例共享 CWD 的 router.db 相互污染（一个
        # 用例 DROP 审计表会弄坏另一个用例的 best-effort 审计）。显式传 db_path
        # 的用例不受影响。
        "db_path": str(Path(tmp_path) / "router.db"),
        # 图目录同理隔离到 tmp_path：与 default_graph_dir(tmp_path) 一致，
        # prepare_active_tree 等直接用 settings.graph_dir 的用例不再共享 CWD 的
        # ./routing-graph（否则先跑的用例留下的 main.json 会让后跑的
        # GraphAlreadyExistsError）。显式传 graph_dir 的用例不受影响。
        "graph_dir": str(Path(tmp_path) / "routing-graph"),
        "token_factory_base_url": "http://token-factory.test",
        "token_factory_admin_token": "test-admin-token",
    }
    values.update(overrides)
    return Settings(**values)


test_settings.__test__ = False


def enable_context():
    return EnableContext(
        known_models={"fast"},
        model_reasoning={"fast": None},
        known_periods={"peak", "normal", "offpeak"},
        jev_available=True,
    )


#: 默认 fixture 的布局坐标；画布坐标属于 envelope 顶层 ``canvas``，不属于节点。
GRAPH_CANVAS = {
    "start": {"x": 0, "y": 0},
    "q": {"x": 200, "y": 0},
    "safe": {"x": 400, "y": 0},
}

#: 默认 fixture 的运行画布：provider/model/时段都随 root 的 target 引用自动生成，
#: 保证 ``tree_dict()`` 返回的文档严格自包含（四个运行字段齐全）。
DEFAULT_PROVIDER = "local"
DEFAULT_PROVIDER_BASE_URL = "http://upstream.test/v1"
DEFAULT_PERIODS = [
    {"name": "peak", "days": [0, 1, 2, 3, 4], "start": "09:00", "end": "18:00"},
    {"name": "normal", "days": [0, 1, 2, 3, 4, 5, 6], "start": "00:00", "end": "00:00"},
    {"name": "offpeak", "days": [0, 1, 2, 3, 4, 5, 6], "start": "18:00", "end": "09:00"},
]


def graph_dict():
    return {
        "id": "root", "type": "graph",
        "nodes": [
            {"id": "start", "type": "start"},
            {"id": "q", "type": "question", "question_type": "choice", "instructions": "选择", "options": [
                {"key": "easy", "label": "轻量", "capability": "简单请求"},
                {"key": "strong", "label": "增强", "capability": "复杂请求"},
            ]},
            {"id": "safe", "type": "target", "priority": 1, "models": [{"model": "fast", "reasoning": None}]},
        ],
        "edges": [
            {"id": "e-start-q", "source": "start", "source_port": "out", "target": "q", "target_port": "in_1", "condition": None},
            {"id": "e-q-safe", "source": "q", "source_port": "selected.easy", "target": "safe", "target_port": "in_1", "condition": None},
        ],
        "error_fallback": "safe",
    }


def _target_model_ids(root) -> list[str]:
    """root 里所有 target 引用的模型 id（保持首次出现顺序、去重）。"""
    ids: list[str] = []
    for node in (root or {}).get("nodes") or ():
        if not isinstance(node, dict) or node.get("type") != "target":
            continue
        for slot in node.get("models") or ():
            model = slot.get("model") if isinstance(slot, dict) else slot
            if isinstance(model, str) and model not in ids:
                ids.append(model)
    return ids


def default_jev_dict() -> dict:
    """默认 JEV 服务（非密钥字段）：与托管目录的默认行同端点/模型/id。

    ``key_env`` 固定为空串：v7 schema 保留该字段，但它不再提供凭据；Key 由
    Core 按 ``jev.id`` 查 ``jev-services.json`` 后向 token-factory 取回。
    """
    return {
        "id": "default",
        "base_url": "http://jev.test",
        "model": "NeoHorse-Jev-4B",
        "key_env": "",
        "timeout_seconds": 10.0,
        "state_template": DEFAULT_STATE_TEMPLATE,
    }


def runtime_for_models(model_ids, *, base_url=DEFAULT_PROVIDER_BASE_URL,
                       provider=DEFAULT_PROVIDER, jev=None, periods=None) -> dict:
    """按模型 id 生成一组自包含运行字段（默认 provider 与 JEV 非密钥配置）。"""
    return {
        "backends": {
            "providers": [{
                "name": provider, "base_url": base_url, "key_env": "",
                "reasoning_format": "openai",
            }],
            "models": [
                {"id": model_id, "upstream": model_id, "provider": provider,
                 "profile": {}}
                for model_id in model_ids
            ],
        },
        "jev": default_jev_dict() if jev is None else jev,
        "jev_window": {
            "input_tokens": DEFAULT_INPUT_TOKENS,
            "context_tokens": DEFAULT_CONTEXT_TOKENS,
        },
        "time_periods": DEFAULT_PERIODS if periods is None else periods,
    }


def tree_dict(tree_id="main", *, root=None, enabled=False, default=False,
              root_token_id=0, sticky=None, canvas=None, runtime=None):
    """自包含决策组文档：root 的 target 模型自动进入运行目录。

    严格契约下不存在「无运行字段」的树文档；需要测试缺字段拒绝时显式删除字段。
    """
    default_root = root is None
    if default_root:
        root = graph_dict()
    raw = {
        "id": tree_id, "name": "测试图", "description": "", "enabled": enabled,
        "default": default,
        "root_token_id": root_token_id,
        "timezone": "Asia/Shanghai",
        "sticky": sticky or {"enabled": False, "ttl_seconds": 1800},
        "root": root,
    }
    if canvas is None and default_root:
        canvas = {node_id: dict(coords) for node_id, coords in GRAPH_CANVAS.items()}
    if canvas:
        raw["canvas"] = canvas
    raw.update(runtime_for_models(_target_model_ids(root)) if runtime is None else runtime)
    return raw


def runtime_dict(**overrides):
    raw = {
        "backends": {
            "providers": [{
                "name": "local",
                "base_url": "http://json-only.test/v1",
                "key_env": "JSON_PROVIDER_API_KEY",
                "reasoning_format": "openai",
            }],
            "models": [{
                "id": "fast",
                "upstream": "json-upstream",
                "provider": "local",
                "profile": {
                    "capability": "来自 JSON 的能力",
                    "domains": ["json"],
                    "reasoning": {
                        "efforts": {"off": None, "high": "high"},
                        "default": "off",
                    },
                },
            }],
        },
        "jev": {
            "id": "json-jev-service",
            "base_url": "http://jev-json.test",
            "model": "json-jev",
            "key_env": "",
            "timeout_seconds": 5.0,
                "state_template": DEFAULT_STATE_TEMPLATE,
        },
        "jev_window": {"input_tokens": 1024, "context_tokens": 4096},
        "time_periods": [
            {"name": "peak", "days": [0, 1, 2, 3, 4], "start": "09:00", "end": "18:00"},
            {"name": "normal", "days": [0, 1, 2, 3, 4, 5, 6], "start": "00:00", "end": "00:00"},
            {"name": "offpeak", "days": [0, 1, 2, 3, 4, 5, 6], "start": "18:00", "end": "09:00"},
        ],
    }
    raw.update(overrides)
    return raw


def portable_tree_dict(tree_id="portable", *, root=None, root_token_id=5):
    """自包含决策组文档：四组运行字段齐全，root 引用 runtime_dict 里的 fast 模型。

    默认绑定主 KEY 5：v6 启用要求每张启用图绑定一个 root 令牌，测试里普遍直接
    ``enable`` 这份文档，绑定默认值让它们继续成立。
    """
    if root is None:
        root = {
            "id": "root", "type": "graph",
            "nodes": [
                {"id": "start", "type": "start"},
                {"id": "direct", "type": "target", "priority": 1,
                 "models": [{"model": "fast", "reasoning": None}]},
            ],
            "edges": [{
                "id": "e-start-direct", "source": "start", "source_port": "out",
                "target": "direct", "target_port": "in_1", "condition": None,
            }],
            "error_fallback": "direct",
        }
    raw = tree_dict(tree_id, root=root, root_token_id=root_token_id)
    raw.update(runtime_dict())
    return raw


def default_tree(repo):
    """测试辅助：扫描仓储得到默认启用图（路由集默认图）。"""
    from router.routing.route_set import route_set_indices
    trees = repo.enabled()
    default_id, _ = route_set_indices(trees)
    if default_id is None:
        return None
    return next(tree for tree in trees if tree.id == default_id)


def huge_chain_graph(count=1200):
    """n0 → n1 → … 的 target 链（默认 1200 节点/1199 边），用于极限图限额回归。

    节点与边都超过 spec §2.7 限额，校验必须在任何 DFS 之前返回 limit_exceeded。
    """
    raw = {
        "id": "root", "type": "graph",
        "nodes": [{"id": "n0", "type": "start"}],
        "edges": [],
        "error_fallback": f"n{count - 1}",
    }
    for index in range(1, count):
        raw["nodes"].append({
            "id": f"n{index}", "type": "target", "priority": index,
            "models": [{"model": "fast", "reasoning": None}],
        })
        raw["edges"].append({
            "id": f"e{index}", "source": f"n{index - 1}", "source_port": "out",
            "target": f"n{index}", "target_port": "in_1",
        })
    return raw


# --------------------------------------------------------------------------- #
# 跨服务测试：进程内内核（Task 7 起目录写需要内核图批次）
# --------------------------------------------------------------------------- #
class _KernelTransport(httpx.AsyncBaseTransport):
    """把内核 ASGI app 暴露成 ``CoreClient`` 可用的 in-process transport。

    关闭时顺带关掉内核自建的 ``AsyncClient``：测试不启动内核 lifespan，避免
    每个测试泄漏一个未关闭的 HTTP 客户端。
    """

    def __init__(self, app):
        self.app = app
        self._inner = httpx.ASGITransport(app=app)

    async def handle_async_request(self, request):
        return await self._inner.handle_async_request(request)

    async def aclose(self):
        await self._inner.aclose()
        http = getattr(self.app.state, "http", None)
        if http is not None:
            await http.aclose()
        # 同步 token-factory 客户端由内核 lifespan 关闭；测试不启动 lifespan。
        key_client = getattr(self.app.state, "jev_key_client", None)
        if key_client is not None:
            key_client.close()


def default_graph_dir(base) -> str:
    """测试布局的内核图目录（``<base>/routing-graph``）。"""
    return str(Path(base) / "routing-graph")


#: 托管目录的默认服务行：与 :func:`default_jev_dict` 同 id/端点/模型/窗口。
DEFAULT_MANAGED_SERVICE = {
    "id": "default", "token_id": 2, "base_url": "http://jev.test",
    "model": "NeoHorse-Jev-4B", "timeout_seconds": 10,
    "state_template": DEFAULT_STATE_TEMPLATE,
    "input_tokens": DEFAULT_INPUT_TOKENS,
    "context_tokens": DEFAULT_CONTEXT_TOKENS,
}


#: :func:`runtime_dict` 的 JEV 服务（json-only 夹具）也要能在目录里解析到 Key。
JSON_MANAGED_SERVICE = {
    "id": "json-jev-service", "token_id": 3, "base_url": "http://jev-json.test",
    "model": "json-jev", "timeout_seconds": 5.0,
    "state_template": DEFAULT_STATE_TEMPLATE,
    "input_tokens": DEFAULT_INPUT_TOKENS,
    "context_tokens": DEFAULT_CONTEXT_TOKENS,
}


def default_managed_services() -> list[dict]:
    """默认托管目录：同时覆盖 ``tree_dict()`` 与 ``runtime_dict()`` 的 JEV 服务 id。"""
    return [dict(DEFAULT_MANAGED_SERVICE), dict(JSON_MANAGED_SERVICE)]


def write_managed_jev_catalog(graph_dir, services=None) -> Path:
    """写 ``<graph_dir>/jev-services.json``；缺省覆盖两个夹具服务（传 ``[]`` 清空）。"""
    root = Path(graph_dir)
    root.mkdir(parents=True, exist_ok=True)
    rows = default_managed_services() if services is None else list(services)
    path = root / "jev-services.json"
    path.write_text(
        json.dumps({"kind": "routepilot-jev-services", "version": 1,
                    "services": rows}, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8")
    return path


def managed_catalog_rows(graph_dir) -> list[dict]:
    """读 ``<graph_dir>/jev-services.json`` 的服务行（缺失/非法 → 空列表）。"""
    path = Path(graph_dir) / "jev-services.json"
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    rows = raw.get("services") if isinstance(raw, dict) else None
    return [item for item in rows or [] if isinstance(item, dict)]


class TokenFactoryMockTransport(httpx.AsyncBaseTransport):
    """按「托管目录 + 图引用」动态应答 token-factory，其余请求转发给用例 transport。

    Console 的凭据守卫（root / JEV）在启用、换绑、已启用保存前会读令牌目录与
    ``/v1/models``，这些调用与模型上游共用 ``app.state.http``。这个假 TF 保证
    测试不必为每个用例单独再 mock 一遍管理面：目录行与图里出现的 ``token_id``
    都能解析，图引用的模型都声明支持 openai+systemone；模型上游 / JEV 请求仍
    交给用例自己的 transport。
    """

    def __init__(self, inner, graph_dir, *, key: str = "test-jev-key"):
        self.inner = inner
        self.graph_dir = Path(graph_dir)
        self.key = key
        self.requests: list[httpx.Request] = []

    def _documents(self) -> list[dict]:
        documents = []
        for path in sorted((self.graph_dir / "graphs").glob("*.json")):
            try:
                documents.append(json.loads(path.read_text(encoding="utf-8")))
            except (OSError, ValueError):
                continue
        return documents

    def _token_rows(self) -> list[dict]:
        ids = {row["token_id"] for row in managed_catalog_rows(self.graph_dir)
               if isinstance(row.get("token_id"), int)}
        for document in self._documents():
            root = document.get("root_token_id")
            if isinstance(root, int) and not isinstance(root, bool) and root:
                ids.add(root)
        return [{"id": token_id, "name": f"token-{token_id}", "status": 1,
                 "expired_time": -1, "parent_id": 0, "token_type": 0,
                 "sub_tokens": []} for token_id in sorted(ids)]

    def _models(self) -> list[str]:
        models = {row["model"] for row in managed_catalog_rows(self.graph_dir)
                  if isinstance(row.get("model"), str)}
        for document in self._documents():
            # 与 root 守卫同一口径：KEY 的 /v1/models 只列实际上游名；
            # 逻辑 id 只有在没有 upstream 映射时才回退成上游名。
            upstreams: dict[str, str] = {}
            for entry in ((document.get("backends") or {}).get("models") or ()):
                if not isinstance(entry, dict):
                    continue
                model_id = entry.get("id")
                if not isinstance(model_id, str):
                    continue
                upstream = entry.get("upstream")
                effective = (upstream.strip()
                             if isinstance(upstream, str) and upstream.strip()
                             else model_id)
                upstreams[model_id] = effective
                models.add(effective)
            for node in (document.get("root") or {}).get("nodes") or ():
                if not isinstance(node, dict) or node.get("type") != "target":
                    continue
                for slot in node.get("models") or ():
                    model = slot.get("model") if isinstance(slot, dict) else slot
                    if isinstance(model, str):
                        models.add(upstreams.get(model, model))
        return sorted(models)

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        self.requests.append(request)
        if path == "/api/v1/api-gateway/token/":
            rows = self._token_rows()
            return httpx.Response(200, json={"data": {
                "page": 1, "page_size": 100, "total": len(rows), "items": rows}})
        if path.startswith("/api/v1/api-gateway/token/") and path.endswith("/key"):
            return httpx.Response(200, json={"data": {"key": self.key}})
        if path == "/v1/models":
            data = [{"id": "auto", "supported_endpoint_types": ["openai"]}]
            data += [{"id": model,
                      "supported_endpoint_types": ["openai", "systemone"]}
                     for model in self._models()]
            return httpx.Response(200, json={"data": data, "object": "list"})
        return await self.inner.handle_async_request(request)

    async def aclose(self) -> None:
        await self.inner.aclose()


def peripheral_transport(inner, graph_dir):
    """包一层 token-factory 假服务（``inner`` 为 ``None`` 时只应答 TF）。"""
    return TokenFactoryMockTransport(
        inner if inner is not None else httpx.MockTransport(
            lambda request: httpx.Response(404, json={"detail": "not found"})),
        graph_dir)


def seed_execution_catalog(conn, *, provider="local",
                           base_url=DEFAULT_PROVIDER_BASE_URL,
                           key="", key_env="", reasoning_format="openai",
                           models=None) -> None:
    """Upsert one provider + its models into the peripheral SQLite catalog.

    Idempotent (``INSERT OR REPLACE``): safe to call after ``create_app`` has
    already seeded the default ``local`` provider.  ``models`` is a list of
    ``(model_id, upstream, profile_json)`` triples; the default mirrors the
    graph fixture model ids with ``upstream == model_id`` and an empty profile.

    开源保留（spec §4.3.2）：公开 ``/v1`` 与固定模型测试对话的执行目录是外围
    SQLite（``sqlite_backend_for_decision`` / ``load_backends``）。数据面测试把
    发布的图所声明的 provider/base_url/逻辑模型种进这个目录，公开入口才能解析
    出 Backend；内部可信入口走全局 JSON 目录，不读它。
    """
    rows = models if models is not None else [
        (model, model, "{}") for model in ("fast", "strong", "power", "safe")
    ]
    conn.execute(
        "INSERT OR REPLACE INTO providers "
        "(name, base_url, key_env, reasoning_format, api_key) "
        "VALUES (?, ?, ?, ?, ?)",
        (provider, base_url, key_env, reasoning_format, key))
    for model_id, upstream, profile in rows:
        conn.execute(
            "INSERT OR REPLACE INTO models (id, upstream, provider, profile) "
            "VALUES (?, ?, ?, ?)",
            (model_id, upstream, provider, profile))
    conn.commit()


def admin_session(client, *, email=DEFAULT_ADMIN_EMAIL,
                  password=DEFAULT_ADMIN_PASSWORD) -> str:
    """用播种的管理员登录并把会话头挂到 ``client`` 上，返回 token。

    合并后的外围保留开源账号门（spec §4.3.4/§8：管理面继续由开源认证/角色
    保护）；针对它回移的企业测试必须像浏览器一样携带会话。登录走真实
    ``/admin/login`` 路径：装配坏了（口令守卫/播种缺失）会在这里大声失败。
    """
    response = client.post(
        "/admin/login", json={"email": email, "password": password})
    assert response.status_code == 200, response.text
    token = response.json()["token"]
    client.headers["Authorization"] = f"Bearer {token}"
    return token


def token_factory_handler(key: str = "test-jev-key"):
    """token-factory 管理面 mock：任何按 ID 取 Key 的请求都返回同一个测试 Key。

    测试 Key 只是可用性标记：断言里绝不出现它，从而能证明它没有泄漏进图、
    目录、API 出参或决策事件。
    """
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.startswith("/api/v1/api-gateway/token/"):
            return httpx.Response(200, json={"data": {"key": key}})
        return httpx.Response(404, json={"detail": "not found"})
    return httpx.MockTransport(handler)


def core_app(base=None, *, graph_dir=None, transport=None,
             jev_services=None, token_factory_transport=None):
    """A real ``create_core_app`` over the peripheral's graph directory.

    Pre-seeds the managed JEV catalog with :data:`DEFAULT_MANAGED_SERVICE` (pass
    ``jev_services=[]`` for a genuinely empty catalog) and gives the kernel a
    token-factory mock, so graphs carrying the default JEV service resolve a
    credential without a network fixture in every test.
    """
    from router.api.core_app import create_core_app
    from router.core_config import CoreSettings, LogSinkSettings

    directory = str(graph_dir) if graph_dir is not None else default_graph_dir(base)
    # 已经预写目录的用例保留自己的行（Core 生产路径也是「缺失才创建空目录」）。
    if not (Path(directory) / "jev-services.json").exists():
        write_managed_jev_catalog(directory, jev_services)
    return create_core_app(
        CoreSettings(
            graph_dir=directory, logging=LogSinkSettings(type="disabled"),
            token_factory_base_url="http://token-factory.test",
            token_factory_admin_token="test-admin-token",
        ),
        transport=transport,
        token_factory_transport=(
            token_factory_transport if token_factory_transport is not None
            else token_factory_handler()),
    )


class RecordingSink:
    """Synchronous in-memory decision-event sink for split-app tests.

    The kernel emits through ``app.state.decision_sink``; tests substitute this
    object to observe the exact event that a real peripheral would receive.
    """

    def __init__(self):
        self.events = []

    def emit(self, event):
        self.events.append(event)

    async def start(self):
        pass

    async def close(self):
        pass


def recording_core_app(base=None, *, graph_dir=None, transport=None):
    """Kernel app + substituted ``RecordingSink`` (``(app, sink)``)."""
    kernel = core_app(base, graph_dir=graph_dir, transport=transport)
    sink = RecordingSink()
    kernel.state.decision_sink = sink
    return kernel, sink


def split_app(base=None, *, kernel=None, settings=None, transport=None,
              graph_dir=None, core_transport=None, wrap_token_factory=True):
    """Peripheral app wired to an in-process kernel (``core_transport``).

    ``base`` is the directory whose graph directory is ``<base>/routing-graph``;
    pass ``settings`` for a custom peripheral config and ``graph_dir`` when the
    kernel graph directory is not ``<base>/routing-graph``.  ``core_transport``
    overrides the kernel transport entirely (unreachable-kernel /
    forbidden-call tests); the kernel app itself stays reachable from tests as
    ``app.test_kernel`` (never read by the application itself).
    """
    from router.api.internal_app import create_service_apps

    settings = settings if settings is not None else test_settings(base)
    if core_transport is None:
        if graph_dir is None:
            if base is not None:
                graph_dir = default_graph_dir(base)
            else:
                # 基线契约：显式 ``settings`` 自带图目录（test_settings 落在
                # tmp_path 下），无需再传 base/graph_dir。
                graph_dir = settings.graph_dir
        core_transport = core_app_for(graph_dir=graph_dir, app=kernel)
    # Mirror the production wiring: the public console app and the internal
    # event receiver are two apps sharing one decision-log store.
    peripheral_graph_dir = graph_dir
    if peripheral_graph_dir is None:
        peripheral_graph_dir = (
            default_graph_dir(base) if base is not None
            else str(Path(settings.config_path).parent / "routing-graph"))
    app, internal = create_service_apps(
        settings,
        transport=(transport if wrap_token_factory is False
                   else peripheral_transport(transport, peripheral_graph_dir)),
        core_transport=core_transport)
    app.test_kernel = kernel
    app.test_internal = internal
    return app


def split_app_for(base=None, *, settings=None, transport=None,
                  kernel_transport=None, graph_dir=None,
                  wrap_token_factory=True):
    """Peripheral app backed by a fresh in-process kernel over the same directory.

    ``transport`` serves the peripheral's model-upstream client; ``kernel_transport``
    serves the kernel's own HTTP client (JEV calls).  Graph files already written
    to the kernel graph directory (``<base>/routing-graph`` unless overridden by
    ``graph_dir``) are loaded by the kernel at construction.
    """
    settings = settings if settings is not None else test_settings(base)
    if graph_dir is None:
        if base is not None:
            graph_dir = default_graph_dir(base)
        else:
            # 基线契约：显式 ``settings`` 自带图目录（与 ``split_app`` 一致）。
            graph_dir = settings.graph_dir
    kernel = core_app(graph_dir=graph_dir, transport=kernel_transport)
    return split_app(
        settings=settings, kernel=kernel, transport=transport,
        graph_dir=graph_dir, wrap_token_factory=wrap_token_factory)


def kernel_state(app):
    """State of the in-process kernel behind a split-test peripheral app.

    Graph/routing assertions belong to the kernel after the split: tests keep
    using the peripheral ``app`` for HTTP, and reach the kernel app explicitly
    (``app.test_kernel`` / ``app.state.kernel_app``) for the route set, graph
    repository and graph publisher.
    """
    kernel = getattr(app, "test_kernel", None)
    if kernel is None:
        kernel = app.state.kernel_app
    return kernel.state


def install_graph(kernel, document):
    """Create or replace one graph document in the kernel and republish it."""
    from router.routing.tree import tree_from_dict

    repo = kernel.state.graph_repo
    tree = tree_from_dict(document)
    current = repo.get(tree.id)
    if current is None:
        repo.create(tree)
    else:
        repo.update(tree, base_document_sha256=current.document_sha256)
    kernel.state.publisher.refresh()
    return tree


def remove_graph(kernel, tree_id: str) -> None:
    """Delete one graph file from the kernel store and republish."""
    path = Path(kernel.state.settings.graph_dir) / "graphs" / f"{tree_id}.json"
    path.unlink(missing_ok=True)
    kernel.state.publisher.refresh()


def deliver_decision_events(peripheral, sink) -> list[dict]:
    """Feed captured kernel events into the peripheral's internal receiver.

    Equivalent to the kernel sink's real POST to the internal listener (which the
    dedicated end-to-end test exercises with live lifespans); the public console
    app itself no longer mounts the receiver path.
    """
    from fastapi.testclient import TestClient

    from router.api.internal_app import create_internal_app

    internal = getattr(peripheral, "test_internal", None)
    receiver = internal or create_internal_app(peripheral.state.decision_logs)
    received = []
    with TestClient(receiver) as client:
        for event in sink.events:
            response = client.post("/internal/v1/decision-logs", json=event)
            assert response.status_code == 200, response.text
            received.append(event)
    return received


def core_app_for(base=None, *, graph_dir=None, app=None,
                 transport=None) -> httpx.AsyncBaseTransport:
    """In-process kernel transport for ``create_app(..., core_transport=...)``.

    ``base`` is the directory passed to :func:`test_settings` (graph directory =
    ``<base>/routing-graph``); pass ``graph_dir``/``app`` for custom layouts and
    for tests that need to inject kernel-side faults.  ``transport`` is the
    kernel's own HTTP transport (JEV / decision-event calls), which lets a test
    observe requests the kernel — not the peripheral — makes.
    """
    kernel = app if app is not None else core_app(
        base, graph_dir=graph_dir, transport=transport)
    return _KernelTransport(kernel)
