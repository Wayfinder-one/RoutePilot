# RoutePilot 开源版内核与企业集成契约同步 Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 将 GitHub 开源版的 Core、企业集成适配和迁移链路升级到 Gitee `dev=e9b5167`，同时保留开源 Console、账号和必要的 SQLite 目录能力。

**Architecture:** 以固定企业提交回移纯路由领域、Core 写/读路径和托管 JEV，以开源适配层承接认证、SQLite Model/Provider、公开 standalone 凭据和 `/graph-batches`。Console 从企业纯 API 化前的最终合并树 `7c49c40` 回移，再应用之后的单模型 target、移除 request-fact condition 等契约变化。

**Tech Stack:** Python 3.11+、FastAPI、httpx、SQLite、pytest、原生 ES Modules、Node `node:test`、Playwright Core、Docker Compose。

## Global Constraints

- 开源基线固定为 `e8ab10dbf1b48460aeabba8e865c685e84f16e99`；企业基线固定为 `e9b51673f77f978e98a93d757da23dfc03216560`，不得在执行中静默换成移动分支头。
- Console 回移基线固定为 `7c49c40c046d2140b3782c7f508317fbac038204`；必须继续应用其后的 `867b3cf`、`1695517`、`1be74aa`、`4b87339`、`5aff9ad` 和最新 JEV 修复。
- 只接受 `sr-routing-graph` v7、实时决策事件 schema 5、VictoriaLogs little schema 6；不做 v4 在线回退或 schema 1–4 恢复。
- 保留开源 Console、登录/账号、口令安全修复、Provider/Model/时段/审计、公开 standalone 与 `/graph-batches`；不导入企业“全部删除”的产品裁剪。
- Core 不读取 SQLite、不调用模型上游、不持有执行熔断；`router/routing` 不 import `router.control` 或 `router.store`。
- Core 决策请求只能包含 `text`、`requested_model`、`request_facts`，不得传 `messages` 或用户 `Authorization`。
- target 最多一个模型；sticky 命中在图/JEV 前短路；执行熔断只能通过 `X-SR-Exclude-Models` 做本次有界排除。
- 托管 JEV 只通过目录 `token_id` 向 token-factory 取 Key；不得恢复 `ROUTER_JEV_API_KEY` 或 SQLite Key 回退。
- 内部入口只使用 `X-RoutePilot-Authorization`；公开入口保留开源 Provider 凭据适配；两个凭据通道不得互相隐式回退。
- 默认内存窗口为 100 条/64 MiB，单事件上限 1 MiB；日志和异常不得包含明文 Key、Authorization、原始 `messages` 或工具参数/结果。
- 所有迁移默认 dry-run；生产写盘必须基于备份副本和显式映射，缺映射时不得猜测。
- 每个任务先写/回移失败测试，再实现；任务内目标测试必须全绿才能提交。中间阶段的旧模块失败必须在下一任务继续处理，最终全量门禁不能以“历史失败”豁免。
- 不修改用户当前脏工作区；实施从独立 worktree 开始。提交只包含本任务文件，不纳入截图、DB、日志、`node_modules`、缓存或评测产物。

---

## 文件地图

每个执行 shell 开始都先进入 worktree 并重新设置基线，不能依赖上一任务的环境变量：

```bash
cd /Users/yuansu/work/smart-router/.worktrees/routepilot-core-parity
export OPEN_SOURCE=e8ab10dbf1b48460aeabba8e865c685e84f16e99
export ENTERPRISE=e9b51673f77f978e98a93d757da23dfc03216560
export CONSOLE_BASE=7c49c40c046d2140b3782c7f508317fbac038204
```

| 文件组 | 责任 | 同步来源 |
|---|---|---|
| `router/routing/**`、`router/jev/{client,config,serialization,service,window}.py` | v7 图、请求事实、Agent、调度、JEV 值对象 | `$ENTERPRISE` 精确回移 |
| `router/control/**`、`router/store/{file_batch,routing_trees,jev_services}.py` | 图/JEV 写事务、发布、重载、文件存储 | `$ENTERPRISE`；`impacts.py`/`remote_catalog_sync.py` 合并开源 |
| `router/api/{core_app,routes_decision,routes_trees,routes_jev_services}.py` | Core 装配与内部 API | `$ENTERPRISE`；Core 额外挂载开源 graph batch |
| `router/core_client.py`、`router/api/{routes_v1,routes_images,routes_internal_chat,token_identity,routes_token_factory,root_token_guard}.py` | 决策、身份、执行适配 | 企业接口 + 开源 batch/公开凭据合并 |
| `router/decision_*.py`、`router/api/{routes_logs,internal_app}.py` | schema 5/6、内存、投递、恢复 | `$ENTERPRISE`，保留开源管理鉴权装配 |
| `router/store/{db,repositories}.py`、`router/api/routes_{models,users,jev}.py` | 开源 SQLite 与管理面 | 开源基线升级；JEV 改代理 Core |
| `router/console/**`、`scripts/console*.mjs`、`scripts/graph_contract_test.mjs` | 内置管理界面与浏览器/契约测试 | `$CONSOLE_BASE` + 后续企业契约 |
| `scripts/migrate*py` | 图和 JEV 离线迁移 | `$ENTERPRISE` + 两个开源专项脚本 |
| `tests/**`、`configs/**`、README、Compose | 回归证据、示例与发布说明 | 按任务合并，不整树覆盖 |

## Task 1: 建立隔离工作区并固定验收基线

**Files:**
- Modify: `.gitignore`
- Create: `docs/superpowers/specs/2026-12-17-open-source-core-parity-design.md`
- Create: `docs/superpowers/plans/2026-12-17-open-source-core-parity.md`

**Interfaces:**
- Produces: 环境变量 `OPEN_SOURCE`、`ENTERPRISE`、`CONSOLE_BASE` 对应的三个不可变提交；后续任务都在同一 worktree 和分支执行。

- [ ] **Step 1: 按 worktree 技能创建隔离环境**

在原仓库根目录执行；若目录已存在，先确认它属于本任务且没有未提交内容，不删除他人 worktree。

```bash
git remote get-url github >/dev/null 2>&1 || git remote add github https://github.com/Wayfinder-one/RoutePilot.git
git remote get-url gitee >/dev/null 2>&1 || git remote add gitee https://gitee.com/hnu-huxiangyun/routepilot.git
git fetch github main
git fetch gitee dev
export OPEN_SOURCE=e8ab10dbf1b48460aeabba8e865c685e84f16e99
export ENTERPRISE=e9b51673f77f978e98a93d757da23dfc03216560
export CONSOLE_BASE=7c49c40c046d2140b3782c7f508317fbac038204
git cat-file -e "$OPEN_SOURCE^{commit}"
git cat-file -e "$ENTERPRISE^{commit}"
git cat-file -e "$CONSOLE_BASE^{commit}"
git worktree add .worktrees/routepilot-core-parity "$OPEN_SOURCE"
cd .worktrees/routepilot-core-parity
git switch -c feat/open-source-core-parity-e9b5167
```

Expected: 三个提交均存在，新分支基于开源基线，`git status --short` 无输出。

- [ ] **Step 2: 建立测试环境并运行未修改基线**

```bash
python3.11 -m venv .venv
.venv/bin/pip install -r requirements.txt pytest
npm install
.venv/bin/python -m pytest -q
npm run check:console
```

Expected: 两条命令 exit 0。若 pristine 基线失败，停止实施并报告具体失败；不得通过后续同步掩盖或顺手修改无关失败。

- [ ] **Step 3: 把批准后的 spec 和 plan 放入目标仓库**

从本设计所在工作区复制文件。开源基线的 `.gitignore` 含 `docs/`，把它精确改为以下两行，只放开规划文档目录，其他文档子目录仍保持忽略：

```gitignore
docs/*
!docs/superpowers/
```

然后检查目标分支状态：

```bash
cp /Users/yuansu/work/smart-router/docs/superpowers/specs/2026-12-17-open-source-core-parity-design.md docs/superpowers/specs/
cp /Users/yuansu/work/smart-router/docs/superpowers/plans/2026-12-17-open-source-core-parity.md docs/superpowers/plans/
git diff --check
```

Expected: 目标仓库存在两份文档；若评审已修改文档，以批准版为准，并同步更新本计划中的固定决策。

- [ ] **Step 4: Commit**

```bash
git add .gitignore docs/superpowers/specs/2026-12-17-open-source-core-parity-design.md docs/superpowers/plans/2026-12-17-open-source-core-parity.md
git commit -m "docs: specify open-source core parity upgrade"
```

## Task 2: 回移图 v7、请求事实与单模型路由领域

**Files:**
- Modify: `router/routing/**`
- Modify: `router/jev/client.py`, `config.py`, `serialization.py`, `service.py`, `window.py`
- Modify: `router/config.py`（只合入企业新增字段，保留开源 DB/认证字段）
- Modify: `tests/routing_fixtures.py`, `tests/decision_fixtures.py`
- Test: `tests/test_open_source_v7_contract.py`
- Test: `tests/test_graph_{model,document,validation,conditions,evaluator,contract}.py`, `test_agent_question.py`, `test_request_facts.py`, `test_session_affinity.py`, `test_model_lease.py`, `test_route_set.py`

**Interfaces:**
- Produces: `router.routing.document.VERSION == 7`。
- Produces: `RequestFacts.from_dict(raw: dict) -> RequestFacts`，唯一事实键为 `has_tool_history`。
- Produces: `agent_answer_ports(answer) -> dict[str, bool]`，0.5 平局选择 `no`。
- Produces: `RoutingRequest.from_text(snapshot, text, *, request_facts, session_id="", excluded_models=frozenset())`。
- Produces: `LoadBalancer()` 无 breaker 参数，单模型 `selection/acquire/release` 契约。

- [ ] **Step 1: 写开源同步的专项失败测试**

创建 `tests/test_open_source_v7_contract.py`：

```python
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
```

- [ ] **Step 2: 回移企业领域测试并验证当前实现失败**

```bash
git restore --source="$ENTERPRISE" -- \
  tests/routing_fixtures.py tests/decision_fixtures.py \
  tests/test_graph_model.py tests/test_graph_document.py \
  tests/test_graph_validation.py tests/test_graph_conditions.py \
  tests/test_graph_evaluator.py tests/test_graph_contract.py \
  tests/test_agent_question.py tests/test_request_facts.py \
  tests/test_session_affinity.py tests/test_model_lease.py tests/test_route_set.py
.venv/bin/python -m pytest -q tests/test_open_source_v7_contract.py
```

Expected: FAIL；开源基线没有 `router.routing.agent`，并且仍接受多模型 target。若错误来自测试环境而不是契约差异，先修正环境，不改测试期望。

- [ ] **Step 3: 精确回移领域实现并合并 Settings**

```bash
git restore --source="$ENTERPRISE" -- \
  router/routing \
  router/jev/client.py router/jev/config.py router/jev/serialization.py \
  router/jev/service.py router/jev/window.py
```

在 `router/config.py` 合入下列企业字段，保留 `db_path`、账号、会话、公开监听和开源默认管理员策略；默认值与企业版一致：

```python
image_upstream_timeout_seconds: float = 300.0
token_factory_base_url: str = ""
token_factory_admin_token: str = field(default="", repr=False)
token_factory_admin_user_id: int = 0
token_factory_timeout_seconds: float = 10.0
victorialogs_username: str = ""
victorialogs_password: str = field(default="", repr=False)
config_path: str = "config.json"
```

`from_env()` 必须分别读取 `ROUTER_IMAGE_UPSTREAM_TIMEOUT_SECONDS`、`ROUTER_TOKEN_FACTORY_*`、`ROUTER_VICTORIALOGS_*`、`ROUTER_CONFIG`；图片超时校验为有限数 `[1,3600]`。保留 `field` 的现有 import，不增加依赖。

- [ ] **Step 4: 运行领域契约测试**

```bash
.venv/bin/python -m pytest -q \
  tests/test_open_source_v7_contract.py tests/test_graph_model.py \
  tests/test_graph_document.py tests/test_graph_validation.py \
  tests/test_graph_conditions.py tests/test_graph_evaluator.py \
  tests/test_graph_contract.py tests/test_agent_question.py \
  tests/test_request_facts.py tests/test_session_affinity.py \
  tests/test_model_lease.py tests/test_route_set.py
```

Expected: PASS，无 skipped 契约用例。`tests/routing_fixtures.py` 的 `tree_dict()` 必须输出 v7/root_token_id，不能保留 departments。

- [ ] **Step 5: Commit**

```bash
git add router/routing router/jev router/config.py tests/routing_fixtures.py tests/decision_fixtures.py tests/test_open_source_v7_contract.py tests/test_graph_model.py tests/test_graph_document.py tests/test_graph_validation.py tests/test_graph_conditions.py tests/test_graph_evaluator.py tests/test_graph_contract.py tests/test_agent_question.py tests/test_request_facts.py tests/test_session_affinity.py tests/test_model_lease.py tests/test_route_set.py
git commit -m "feat!: align routing domain with graph v7"
```

## Task 3: 回移 Core 图写路径、托管 JEV 与发布装配

**Files:**
- Modify: `router/control/{errors,graphs,validation,publishing,reloader,route_set_commit,jev_services}.py`
- Modify: `router/store/{file_batch,routing_trees,jev_services}.py`
- Modify: `router/jev/{catalog,token_factory}.py`
- Modify: `router/api/{core_app,graph_errors,issue_presenter,routes_internal,routes_jev_services,routes_trees}.py`
- Modify: `router/core_config.py`
- Test: `tests/test_{architecture,core_app,core_config,routing_trees_admin,routing_tree_repository,runtime_consistency,graph_reloader,graph_multi_replica,jev_catalog,jev_catalog_admin,jev_key_resolution,jev_managed_e2e}.py`

**Interfaces:**
- Produces: `SnapshotPublisher(trees, *, jev_key_for, jev_catalog=None)`，属性 `current` 持有路由集。
- Produces: `RouteSetCommitter.commit(batch, keep_rejection=None)`。
- Produces: `JevServiceCatalogRepo(root).initialize/load/revision/stage`。
- Produces: `TokenFactoryKeyClient.key(token_id: int) -> str`，只返回局部明文 Key。
- Produces: `GraphService(trees, publisher)`；生命周期写需要 `base_document_sha256` 的方法保持企业签名。
- Consumes: Task 2 的 v7 模型、Settings 和 fixtures。

- [ ] **Step 1: 回移 Core 写路径测试并确认失败**

```bash
git restore --source="$ENTERPRISE" -- \
  tests/test_architecture.py tests/test_core_app.py tests/test_core_config.py \
  tests/test_routing_trees_admin.py tests/test_routing_tree_repository.py \
  tests/test_runtime_consistency.py tests/test_graph_reloader.py \
  tests/test_graph_multi_replica.py tests/test_jev_catalog.py \
  tests/test_jev_catalog_admin.py tests/test_jev_key_resolution.py \
  tests/test_jev_managed_e2e.py
.venv/bin/python -m pytest -q tests/test_core_app.py tests/test_jev_catalog.py
```

Expected: FAIL，缺失 `router.control.publishing`、`router.jev.catalog` 或新 CoreSettings 字段。

- [ ] **Step 2: 回移实现，暂不恢复旧 SQLite JEV 仓储**

```bash
git restore --source="$ENTERPRISE" -- \
  router/control/errors.py router/control/graphs.py \
  router/control/validation.py router/control/publishing.py \
  router/control/reloader.py router/control/route_set_commit.py \
  router/control/jev_services.py \
  router/store/file_batch.py router/store/routing_trees.py \
  router/store/jev_services.py router/jev/catalog.py router/jev/token_factory.py \
  router/api/core_app.py router/api/graph_errors.py \
  router/api/issue_presenter.py router/api/routes_internal.py \
  router/api/routes_jev_services.py router/api/routes_trees.py \
  router/core_config.py
```

`router/store/jev_services.py` 现在是 Core JSON 仓储，不再定义 `JevServiceRepo`。不得为让旧 `routes_jev.py` 暂时可 import 而加回 SQLite 双实现；Task 8 会完成管理面迁移。

- [ ] **Step 3: 运行 Core 写路径和最新 JEV 脱敏测试**

```bash
.venv/bin/python -m pytest -q \
  tests/test_core_app.py tests/test_core_config.py \
  tests/test_routing_trees_admin.py tests/test_routing_tree_repository.py \
  tests/test_runtime_consistency.py tests/test_graph_reloader.py \
  tests/test_graph_multi_replica.py tests/test_jev_catalog.py \
  tests/test_jev_catalog_admin.py tests/test_jev_key_resolution.py \
  tests/test_jev_managed_e2e.py
```

Expected: PASS。必须包含 `3a286ed`、`d97be99`、`e9b5167` 对应的 downstream status/body、Bearer JSON 定界符和试连错误契约，不能只同步到更早 JEV 版本。

- [ ] **Step 4: 检查 Core 隔离与图复制/删除语义**

```bash
.venv/bin/python -m pytest -q tests/test_architecture.py::test_core_assembly_has_no_breaker_and_graph_service_takes_no_audit
.venv/bin/python -m pytest -q tests/test_routing_trees_admin.py -k 'copy or delete or root_token or baseline'
```

Expected: PASS；Core 无 `state.breaker`，副本是停用、root=0、空模型的待配置草稿，启用/默认图不可删除。

- [ ] **Step 5: Commit**

```bash
git add router/control router/store/file_batch.py router/store/routing_trees.py router/store/jev_services.py router/jev router/api/core_app.py router/api/graph_errors.py router/api/issue_presenter.py router/api/routes_internal.py router/api/routes_jev_services.py router/api/routes_trees.py router/core_config.py tests/test_architecture.py tests/test_core_app.py tests/test_core_config.py tests/test_routing_trees_admin.py tests/test_routing_tree_repository.py tests/test_runtime_consistency.py tests/test_graph_reloader.py tests/test_graph_multi_replica.py tests/test_jev_catalog.py tests/test_jev_catalog_admin.py tests/test_jev_key_resolution.py tests/test_jev_managed_e2e.py
git commit -m "feat: align core publishing and managed JEV"
```

## Task 4: 回移严格决策 API、sticky 与 schema 5 事件

**Files:**
- Modify: `router/api/{data_plane_limits,request_presenter,routes_decision,trace_presenter}.py`
- Modify: `router/{decision_events,decision_event_dispatcher,decision_log_limits,decision_log_sink,reasoning,request_outcome}.py`
- Modify: `router/upstream/{catalog,runtime_keys}.py`
- Test: `tests/test_{route_decision,decision_events,decision_log_sink,routing_service,routing_snapshot,graph_runtime,graph_try_api,trace_presenter,request_presenter,agent_trace_presenter}.py`

**Interfaces:**
- Produces: Core DTO 字段集 `frozenset({"text", "requested_model", "request_facts"})`。
- Produces: `decode_excluded_models(raw) -> frozenset[str]`，最多 64 个、每个最多 64 字符。
- Produces: `build_decision_event(record, snapshot, *, token_id, token_name, requested_model, request_facts) -> dict`，`SCHEMA_VERSION=5`。
- Produces: sticky 图前短路及 lease `finally` 释放。

- [ ] **Step 1: 回移失败测试**

```bash
git restore --source="$ENTERPRISE" -- \
  tests/test_route_decision.py tests/test_decision_events.py \
  tests/test_decision_log_sink.py tests/test_routing_service.py \
  tests/test_routing_snapshot.py tests/test_graph_runtime.py \
  tests/test_graph_try_api.py tests/test_trace_presenter.py \
  tests/test_request_presenter.py tests/test_agent_trace_presenter.py
.venv/bin/python -m pytest -q tests/test_route_decision.py tests/test_decision_events.py
```

Expected: FAIL；旧 API 仍接受消息体/department，事件仍是 schema 1。

- [ ] **Step 2: 回移决策与事件实现**

```bash
git restore --source="$ENTERPRISE" -- \
  router/api/data_plane_limits.py router/api/request_presenter.py \
  router/api/routes_decision.py router/api/trace_presenter.py \
  router/decision_events.py router/decision_event_dispatcher.py \
  router/decision_log_limits.py router/decision_log_sink.py \
  router/reasoning.py router/request_outcome.py \
  router/upstream/catalog.py router/upstream/runtime_keys.py
```

确认 `routes_decision.py` 不 import `routes_v1` 或 `upstream.proxy`；成功和失败事件都只保存 `analysis_input`，不能新增 `request.text` 或 `messages` 字段。

- [ ] **Step 3: 运行决策、事件和 sticky 回归**

```bash
.venv/bin/python -m pytest -q \
  tests/test_route_decision.py tests/test_decision_events.py \
  tests/test_decision_log_sink.py tests/test_routing_service.py \
  tests/test_routing_snapshot.py tests/test_graph_runtime.py \
  tests/test_graph_try_api.py tests/test_trace_presenter.py \
  tests/test_request_presenter.py tests/test_agent_trace_presenter.py \
  tests/test_session_affinity.py tests/test_model_lease.py
```

Expected: PASS。重点验证 sticky 第二次请求 JEV 次数不增加、排除 sticky 模型后正常重决策、异常路径 inflight 归零。

- [ ] **Step 4: 运行架构隔离测试**

在 Task 3 已回移的企业架构守卫上，保留 Task 8 仍需要的开源 DB/Console 例外；不得删除以下断言：

```python
def test_decision_endpoint_never_imports_peripheral_entry_or_transport():
    offenders = _imported_modules(
        ast.parse(Path("router/api/routes_decision.py").read_text()),
        package="router.api",
    )
    assert not any(
        module == "router.api.routes_v1"
        or module.startswith("router.api.routes_v1.")
        or module == "router.upstream.proxy"
        or module.startswith("router.upstream.proxy.")
        for module in offenders
    )
```

Run:

```bash
.venv/bin/python -m pytest -q tests/test_architecture.py -k 'decision_endpoint or routing_domain or core_assembly'
```

Expected: PASS。只为开源保留模块添加最小、具体的断言调整，禁止放宽 Core 隔离规则。

- [ ] **Step 5: Commit**

```bash
git add router/api/data_plane_limits.py router/api/request_presenter.py router/api/routes_decision.py router/api/trace_presenter.py router/decision_events.py router/decision_event_dispatcher.py router/decision_log_limits.py router/decision_log_sink.py router/reasoning.py router/request_outcome.py router/upstream/catalog.py router/upstream/runtime_keys.py tests/test_route_decision.py tests/test_decision_events.py tests/test_decision_log_sink.py tests/test_routing_service.py tests/test_routing_snapshot.py tests/test_graph_runtime.py tests/test_graph_try_api.py tests/test_trace_presenter.py tests/test_request_presenter.py tests/test_agent_trace_presenter.py tests/test_architecture.py
git commit -m "feat!: align decision boundary and event schema"
```

## Task 5: 保留并迁移开源 `/graph-batches` 与目录补偿

**Files:**
- Modify: `router/api/core_app.py`
- Modify: `router/api/routes_graph_batches.py`
- Modify: `router/core_client.py`
- Modify: `router/control/{consistency,impacts,remote_catalog_sync}.py`
- Test: `tests/test_{catalog_impacts,remote_catalog_sync,core_client,core_graph_proxy}.py`

**Interfaces:**
- Preserves: `POST /internal/v1/graph-batches`，请求由 `{"writes":[{"tree": tree_to_dict(tree), "base_document_sha256": tree.document_sha256}]}` 序列化得到。
- Preserves: `CoreClient.list_graphs() -> list[RoutingTree]`。
- Preserves: `CoreClient.replace_graph_batch(writes) -> dict`；`CoreBatchError.uncertain` 的传输/响应分类不得删除。
- Produces: 新批次内部只使用 `RoutingTreeRepo.stage_updates`、`FileBatch`、`RouteSetCommitter`；不恢复旧 SnapshotPublisher API。
- Consumes: Task 3 的发布协议和 Task 4 的 CoreClient 决策边界；本任务暂不改变 `decide` 签名。

- [ ] **Step 1: 写 graph batch 使用新提交协议的失败测试**

在 `tests/test_core_graph_proxy.py` 增加（若文件顶部尚未导入 `Path`，同时添加 `from pathlib import Path`）：

```python
def test_graph_batch_route_uses_route_set_committer():
    source = Path("router/api/routes_graph_batches.py").read_text()
    assert "RouteSetCommitter" in source
    assert "stage_updates" in source
    assert "SnapshotPublisher(app" not in source
    assert "graph_batch_committed" in source
```

保留开源 `test_remote_catalog_sync.py` 中的“连接失败=未提交、读超时=不确定、成功后响应损坏=已提交未确认、反向补偿失败=`catalog_sync_diverged`”场景，并把它们更新为 v7 `tree_dict()`。

- [ ] **Step 2: 运行测试确认旧实现不满足新发布协议**

```bash
.venv/bin/python -m pytest -q tests/test_core_graph_proxy.py tests/test_remote_catalog_sync.py
```

Expected: FAIL，旧 batch 仍直接调用已移除的发布器/仓储接口，或 v7 文档断言失败。

- [ ] **Step 3: 合并开源 batch 与企业 CoreClient**

在企业 `router/core_client.py` 上恢复开源的 `CoreGraphError`、`CoreBatchError`、`list_graphs`、`replace_graph_batch` 及传输分类函数；不得恢复旧 `decide(body, *, department="", session_id="", request_id="")`。

本任务结束后，`list_graphs`、`replace_graph_batch`、`admin_json` 三个方法必须同时存在，名称、参数和返回类型与上方 Interfaces 完全一致。

将 `routes_graph_batches.py` 的候选校验、基线复核、写入、发布和 `graph_batch_committed` 响应映射改为 Task 3 接口，并在 `core_app.py` 仅增加：

```python
from router.api.routes_graph_batches import router as graph_batches_router
app.include_router(graph_batches_router, prefix="/internal/v1")
```

`impacts.py` 对 target 的单模型替换不得重新引入随机多模型列表；`remote_catalog_sync.py` 仍执行“重算影响 → Core 批次 → SQLite 事务 → 必要时反向补偿”。

- [ ] **Step 4: 运行目录同步与隔离回归**

```bash
.venv/bin/python -m pytest -q \
  tests/test_catalog_impacts.py tests/test_remote_catalog_sync.py \
  tests/test_core_client.py tests/test_core_graph_proxy.py \
  tests/test_routing_trees_admin.py
```

Expected: PASS；Model/Provider 同步保留，JEV 不再走这套 SQLite 同步路径。

- [ ] **Step 5: Commit**

```bash
git add router/api/core_app.py router/api/routes_graph_batches.py router/core_client.py router/control/consistency.py router/control/impacts.py router/control/remote_catalog_sync.py tests/test_catalog_impacts.py tests/test_remote_catalog_sync.py tests/test_core_client.py tests/test_core_graph_proxy.py
git commit -m "feat: preserve open-source catalog batches on core v7"
```

## Task 6: 升级 Peripheral 决策、身份、chat/image 与执行适配

**Files:**
- Modify: `router/core_client.py`
- Modify: `router/api/{request_facts,routes_v1,routes_images,routes_internal_chat,routes_test,token_identity,routes_token_factory,root_token_guard,routes_core_proxy,routes_jev}.py`
- Modify: `router/api/app.py`, `router/api/deps.py`, `router/config.py`
- Modify: `router/upstream/{execution,proxy,breaker}.py`
- Delete: `router/upstream/{breaker_store,breaker_worker}.py`
- Test: `tests/test_{request_facts,token_identity,token_factory_routes,internal_gateway,peripheral_data_plane,routes_v1_reasoning,v1,image_generations,upstream,admin_open,core_graph_proxy,jev_admin,jev_catalog_admin}.py`

**Interfaces:**
- Produces: `CoreClient.decide(text, requested_model, *, request_facts, token_id=None, token_name="", session_id="", request_id="", exclude_models=None)`。
- Produces: `extract_chat_request_facts(body) -> {"has_tool_history": bool}` 与 `neutral_request_facts()`。
- Produces: 企业版 `backend_for_decision(payload, providers, authorization, *, upstream_path="/chat/completions")` 用于内部入口。
- Preserves: 开源公开入口的 SQLite Provider 解析，独立命名为 `sqlite_backend_for_decision(payload, conn, *, upstream_path="/chat/completions")`，支持 chat/image 路径且不读内部专用头。
- Produces: `/v1/chat/completions`、`/internal/v1/chat/completions`、两个 `/images/generations`；保留 `/admin/test/chat/completions`。

- [ ] **Step 1: 回移企业适配测试并加入公开入口隔离断言**

```bash
git restore --source="$ENTERPRISE" -- \
  tests/test_request_facts.py tests/test_token_identity.py \
  tests/test_token_factory_routes.py tests/test_internal_gateway.py \
  tests/test_peripheral_data_plane.py tests/test_routes_v1_reasoning.py \
  tests/test_v1.py tests/test_image_generations.py tests/test_upstream.py \
  tests/test_admin_open.py tests/test_jev_admin.py \
  tests/test_jev_catalog_admin.py
```

在 `tests/test_v1.py` 保留/新增（文件顶部使用 `import ast` 和 `from pathlib import Path`）：

```python
def test_public_chat_uses_explicit_sqlite_execution_adapter():
    source = Path("router/api/routes_v1.py").read_text()
    tree = ast.parse(source)
    public = next(
        node for node in tree.body
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
        and node.name == "chat_completions"
    )
    public_source = ast.get_source_segment(source, public)
    assert "X-RoutePilot-Authorization" not in public_source
    assert "sqlite_backend_for_decision" in source
```

同时保留真实 HTTP 断言：公开请求即使同时携带标准 `Authorization` 和伪造的 `X-RoutePilot-Authorization`，上游也只能得到 SQLite/环境 Provider 凭据。`tests/test_internal_gateway.py` 保留企业断言：内部路径绝不回退渠道 `Authorization`。

- [ ] **Step 2: 运行测试确认旧 DTO/身份适配失败**

```bash
.venv/bin/python -m pytest -q tests/test_internal_gateway.py tests/test_peripheral_data_plane.py tests/test_v1.py
```

Expected: FAIL；旧 `decide` 仍发送 messages/department，图片和专用身份入口不完整。

- [ ] **Step 3: 回移企业适配并合并开源执行函数**

```bash
git restore --source="$ENTERPRISE" -- \
  router/api/request_facts.py router/api/routes_v1.py \
  router/api/routes_images.py router/api/routes_internal_chat.py \
  router/api/token_identity.py router/api/routes_token_factory.py \
  router/api/root_token_guard.py router/api/routes_core_proxy.py \
  router/api/routes_jev.py router/api/data_plane_limits.py \
  router/upstream/proxy.py router/upstream/breaker.py \
  router/upstream/execution.py
```

将 Task 5 的 batch 方法保留在 `core_client.py`，使用上述 `decide` 新签名。把开源基线的 SQLite join 逻辑命名为 `sqlite_backend_for_decision`，扩展 `upstream_path`，并让公开 `/v1` 和固定模型测试显式调用它；内部入口只调用企业版 `backend_for_decision`。

`app.py`/`deps.py` 必须保留开源认证、SQLite、Console 和审计装配，同时增加企业 token catalog/identity caches、内部 chat/image、托管 JEV 代理和 logging store。`routes_core_proxy.py` 保留 root guard，同时保留开源 `/graph-batches` 管理调用所需的审计/目录提示；浏览器 Authorization 不转发 Core。

- [ ] **Step 4: 删除持久 breaker 并运行数据面契约测试**

```bash
git rm router/upstream/breaker_store.py router/upstream/breaker_worker.py
.venv/bin/python -m pytest -q \
  tests/test_request_facts.py tests/test_token_identity.py \
  tests/test_token_factory_routes.py tests/test_internal_gateway.py \
  tests/test_peripheral_data_plane.py tests/test_routes_v1_reasoning.py \
  tests/test_v1.py tests/test_image_generations.py tests/test_upstream.py \
  tests/test_admin_open.py tests/test_core_graph_proxy.py \
  tests/test_jev_admin.py tests/test_jev_catalog_admin.py
```

Expected: PASS；chat JSON/SSE、image JSON、主/子 KEY、未绑定默认图、token-factory fail closed、排除模型、公开/内部凭据隔离全部覆盖。

- [ ] **Step 5: Commit**

```bash
git add -A router/core_client.py router/api router/upstream router/config.py tests/test_request_facts.py tests/test_token_identity.py tests/test_token_factory_routes.py tests/test_internal_gateway.py tests/test_peripheral_data_plane.py tests/test_routes_v1_reasoning.py tests/test_v1.py tests/test_image_generations.py tests/test_upstream.py tests/test_admin_open.py tests/test_core_graph_proxy.py tests/test_jev_admin.py tests/test_jev_catalog_admin.py
git commit -m "feat: align peripheral identity and execution adapters"
```

## Task 7: 升级内存日志、VictoriaLogs 与回放适配

**Files:**
- Modify: `router/{decision_log_delivery,decision_log_recovery,decision_log_store,decision_log_store_victoria}.py`
- Modify: `router/api/{internal_app,routes_logs,app}.py`, `router/config.py`, `router/core_config.py`
- Test: `tests/test_{decision_cache,decision_event_little,decision_log_delivery,decision_log_export_api,decision_log_limits,decision_log_recovery,decision_log_store,decision_log_store_victoria,log_cache_window_api,victorialogs_live}.py`

**Interfaces:**
- Produces: 默认 `cache_limit=100`、`cache_bytes_limit=64*1024*1024` 的同一进程内窗口。
- Produces: `encode_decision_event`、`encode_little_decision_event`、`decode_stored_decision_event`。
- Produces: schema 5 `can_replay=True`、schema 6 `can_replay=False`；列表和回放只读内存。
- Produces: 可选 VictoriaLogs full/little、恢复、行上限、Basic Auth 环境变量，不改变开源 `/admin` 角色权限。

- [ ] **Step 1: 回移日志测试并确认失败**

```bash
git restore --source="$ENTERPRISE" -- \
  tests/test_decision_cache.py tests/test_decision_event_little.py \
  tests/test_decision_log_delivery.py tests/test_decision_log_export_api.py \
  tests/test_decision_log_limits.py tests/test_decision_log_recovery.py \
  tests/test_decision_log_store.py tests/test_decision_log_store_victoria.py \
  tests/test_log_cache_window_api.py tests/test_victorialogs_live.py
.venv/bin/python -m pytest -q tests/test_decision_log_store.py tests/test_decision_log_store_victoria.py
```

Expected: FAIL；开源基线只有 20 条 deque/schema 1，没有 little/recovery。

- [ ] **Step 2: 回移实现并合入开源应用装配**

```bash
git restore --source="$ENTERPRISE" -- \
  router/decision_log_delivery.py router/decision_log_recovery.py \
  router/decision_log_store.py router/decision_log_store_victoria.py \
  router/api/internal_app.py router/api/routes_logs.py \
  router/core_config.py
```

`app.py` 初始化/关闭日志 store 的顺序与企业版一致，但不移除 SQLite、账号或 Console。`core_config.py` 若与 Task 3 冲突，以企业版为准；`router/config.py` 继续保留 Task 2 的开源字段与 VictoriaLogs Basic Auth。

- [ ] **Step 3: 运行日志契约测试**

```bash
.venv/bin/python -m pytest -q \
  tests/test_decision_cache.py tests/test_decision_event_little.py \
  tests/test_decision_log_delivery.py tests/test_decision_log_export_api.py \
  tests/test_decision_log_limits.py tests/test_decision_log_recovery.py \
  tests/test_decision_log_store.py tests/test_decision_log_store_victoria.py \
  tests/test_log_cache_window_api.py tests/test_decision_events.py
```

Expected: PASS；恢复不重复投递、实时优先、完整优先、little 不可回放、1 MiB/远端行上限和后台失败隔离均有断言。

- [ ] **Step 4: 明确外部环境验证边界**

```bash
.venv/bin/python -m pytest -q tests/test_victorialogs_live.py -rs
```

Expected: 未设置 `ROUTER_VICTORIALOGS_TEST_URL` 时明确 SKIP；若已设置开发实例则必须 PASS。最终报告只能把实际运行结果写为“真实 VictoriaLogs 已验证”或“外部环境未验证”。

- [ ] **Step 5: Commit**

```bash
git add router/decision_log_delivery.py router/decision_log_recovery.py router/decision_log_store.py router/decision_log_store_victoria.py router/api/internal_app.py router/api/routes_logs.py router/api/app.py router/config.py router/core_config.py tests/test_decision_cache.py tests/test_decision_event_little.py tests/test_decision_log_delivery.py tests/test_decision_log_export_api.py tests/test_decision_log_limits.py tests/test_decision_log_recovery.py tests/test_decision_log_store.py tests/test_decision_log_store_victoria.py tests/test_log_cache_window_api.py tests/test_victorialogs_live.py
git commit -m "feat: align decision log storage and recovery"
```

## Task 8: 升级开源 SQLite schema 与管理面，移除 JEV 双事实源

**Files:**
- Modify: `router/store/{db,repositories}.py`
- Modify: `router/api/{routes_jev,routes_models,routes_users,routes_test,deps,app}.py`
- Modify: `router/control/{impacts,remote_catalog_sync}.py`
- Delete: SQLite `jev_services` 与 `breaker` 表及旧 JEV 播种/仓储引用
- Test: `tests/test_{db,repositories,admin_auth,admin_models,catalog_impacts,remote_catalog_sync,jev_admin,users,test_chat}.py`

**Interfaces:**
- Produces: `SCHEMA_VERSION=8`；既有 v1–v7 连续升级链不跳过。
- Produces: v7→v8 仅删除 `jev_services`、`breaker` 和对应索引/残留引用，保留其他表和行。
- Produces: `/admin/jev*` 全部代理 Core `/internal/v1/jev-services*`，不再读写 SQLite JEV。
- Preserves: 管理员/viewer 权限、最后管理员保护、口令 preflight、Model/Provider 影响确认、固定模型测试。

- [ ] **Step 1: 写 v8 非破坏范围失败测试**

在 `tests/test_db.py` 的现有导入中加入 `_upgrade_v7_to_v8`，并增加：

```python
def test_v8_drops_only_retired_runtime_tables():
    assert SCHEMA_VERSION == 8
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.execute("CREATE TABLE schema_migrations (version INTEGER PRIMARY KEY)")
    conn.execute("INSERT INTO schema_migrations VALUES (7)")
    for table in ("users", "providers", "models", "time_periods", "changes"):
        conn.execute(f"CREATE TABLE {table} (id TEXT)")
        conn.execute(f"INSERT INTO {table} VALUES ('kept')")
    conn.execute("CREATE TABLE jev_services (id TEXT)")
    conn.execute("CREATE TABLE breaker (model TEXT)")
    _upgrade_v7_to_v8(conn)
    names = {row[0] for row in conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table'")}
    assert "jev_services" not in names
    assert "breaker" not in names
    for table in ("users", "providers", "models", "time_periods", "changes"):
        assert conn.execute(f"SELECT id FROM {table}").fetchone()[0] == "kept"
```

函数名沿用现有 `_upgrade_v6_to_v7` 的命名方式，不得另写绕过启动链的迁移入口。

- [ ] **Step 2: 运行旧管理面测试并确认双事实源失败**

```bash
.venv/bin/python -m pytest -q tests/test_db.py tests/test_jev_admin.py tests/test_admin_models.py
```

Expected: FAIL；schema 仍为 7，JEV API 仍引用已删除的 SQLite `JevServiceRepo`。

- [ ] **Step 3: 实现 v8 和 Core JEV 管理代理**

v8 迁移的事务语义沿用既有 `_in_transaction`：

```python
def _upgrade_v7_to_v8(conn: sqlite3.Connection) -> None:
    conn.execute("DROP TABLE IF EXISTS jev_services")
    conn.execute("DROP TABLE IF EXISTS breaker")
    conn.execute("INSERT INTO schema_migrations VALUES (?)", (8,))
```

同时把 `_upgrade_v6_to_v7` 末尾的版本插入从 `(SCHEMA_VERSION,)` 改成字面量 `(7,)`；在 `_UPGRADE_STEPS` 注册 `7: (_upgrade_v6_to_v7, {"jev_services"}, False)` 和 `8: (_upgrade_v7_to_v8, set(), False)`；把循环改为 `range(applied + 1, SCHEMA_VERSION + 1)` 并删除循环后的特殊 v6→v7 调用。这样 v1–v8 每一步仍各有一个事务和版本行，fresh v8 不经过历史步骤。

从 fresh `SCHEMA` 移除两张表，从 `repositories.py`、启动播种和 `deps.py` 删除旧 JEV/breaker 引用。`routes_jev.py` 使用 Task 6 的企业 Core 代理形状，并在外围继续执行管理角色检查和审计；不得把 admin token 或令牌明文 Key 写入审计。

保留并运行 GitHub 独有的管理员安全修复与 legacy graph migration guard，不能用企业无 DB 版本覆盖它们。

- [ ] **Step 4: 运行 SQLite、账号和目录管理回归**

```bash
.venv/bin/python -m pytest -q \
  tests/test_db.py tests/test_repositories.py tests/test_admin_auth.py \
  tests/test_admin_models.py tests/test_catalog_impacts.py \
  tests/test_remote_catalog_sync.py tests/test_jev_admin.py \
  tests/test_users.py tests/test_test_chat.py
```

Expected: PASS；v1–v8 升级链、公开/空白/默认口令门、最后管理员、Model/Provider 补偿、Core JEV 代理均有覆盖。

- [ ] **Step 5: Commit**

```bash
git add router/store/db.py router/store/repositories.py router/api/routes_jev.py router/api/routes_models.py router/api/routes_users.py router/api/routes_test.py router/api/deps.py router/api/app.py router/control/impacts.py router/control/remote_catalog_sync.py tests/test_db.py tests/test_repositories.py tests/test_admin_auth.py tests/test_admin_models.py tests/test_catalog_impacts.py tests/test_remote_catalog_sync.py tests/test_jev_admin.py tests/test_users.py tests/test_test_chat.py
git commit -m "feat!: move open-source JEV administration to core"
```

## Task 9: 回移并适配开源 Console 与 Node/Playwright 契约

**Files:**
- Modify: `router/console/**`
- Modify: `scripts/console*.mjs`, `scripts/graph_contract_test.mjs`, `scripts/i18n_dead_keys.py`
- Modify: `package.json`, `package-lock.json`
- Modify: `tests/fixtures/graph_contracts.json`, `tests/fixtures/routing_graph_example.json`
- Test: `scripts/console_*_test.mjs`, `scripts/console_qa/**`

**Interfaces:**
- Produces: JS `QUESTION_TYPES = ['choice','noul','score','agent']`。
- Produces: condition `source` 仅 `text`/`periods`，节点字段不包含 `fact`；Agent yes/no 边不可 negated。
- Produces: target 编辑、canonical、导入导出最多一个模型；复制图显示待配置草稿。
- Produces: 主 KEY 选择/手动 ID、强制模型刷新、托管 JEV 列表→详情、标准试连、schema 5/6 日志与 `can_replay`。
- Preserves: 开源登录、用户、Model/Provider、固定模型测试对话和中英文案。

- [ ] **Step 1: 从正确合并树回移 Console 与测试**

```bash
git restore --source="$CONSOLE_BASE" -- \
  router/console scripts/console_qa.mjs scripts/console_qa \
  scripts/console_graph_test.mjs scripts/console_draft_test.mjs \
  scripts/console_runtime_test.mjs scripts/graph_contract_test.mjs \
  scripts/console_impact_test.mjs scripts/console_chat_test.mjs \
  scripts/console_node_library_test.mjs scripts/console_token_models_test.mjs \
  scripts/console_token_picker_test.mjs scripts/console_jev_form_test.mjs \
  scripts/console_base_path_test.mjs scripts/console_cache_window_test.mjs \
  scripts/i18n_dead_keys.py package.json package-lock.json
npm install
npm run check:console
```

Expected: FAIL 于后续契约差异；至少单模型 target、移除 request-fact condition 和最新 Core 响应形状需要继续修改。若失败来自浏览器缺失，按项目既有 `CHROME` 配置安装/指向 Chromium，不跳过 QA。

- [ ] **Step 2: 写最终契约的 Node 失败断言**

在 `scripts/console_graph_test.mjs` 使用文件已有的 `minimalTree`、`targetOf`、`importText` helper 和真实公开校验入口加入：

```javascript
test('v7 target accepts at most one model', () => {
  const tree = minimalTree();
  targetOf(tree.root).models.push({ model: 'qwen3-32b', reasoning: null });
  const parsed = RTDocument.parseImport(importText(tree));
  assert.equal(parsed.ok, false);
  assert.ok(parsed.issues.some(issue => issue.code === 'graph_parse_error'));
});

test('request facts cannot be condition nodes', () => {
  const tree = minimalTree();
  tree.root.nodes.push({
    id: 'legacy-request', type: 'condition', source: 'request',
    fact: 'has_tool_history'
  });
  const parsed = RTDocument.parseImport(importText(tree));
  assert.equal(parsed.ok, false);
  assert.ok(parsed.issues.some(issue => issue.code === 'graph_parse_error'));
});
```

保留 `$CONSOLE_BASE` 已有的 `agent yes/no edges cannot be negated` 和 `validate flags negated agent edges with the dedicated issue code` 两组测试，断言码固定为 `agent_edge_condition_negated`。不得另写 `normalizeNode` 或第二套 edge validator。

- [ ] **Step 3: 应用删除 Console 之后的契约变化**

逐提交审查并移植 Console 相关差异：

```bash
git show 867b3cf -- router/console scripts
git show 1695517 -- router/console scripts
git show 1be74aa -- router/console scripts
git show 4b87339 -- router/console scripts
git show 5aff9ad -- router/console scripts
```

这些提交可能不含 Console 文件；此时必须在 `$CONSOLE_BASE` 页面上实现同等最终行为：删除 request-fact 条件编辑/展示、target 只能选一个模型、sticky 轨迹表示图前命中、复制后 root=0 且模型为空、图保存/启用基线和错误载荷与 Core 一致。保留 Agent 节点、主 KEY 模型刷新和 `can_replay`，不得退回 `20b744` 的较早页面。

`7c49c40` 的 QA 基座假设无状态 Peripheral，不能直接作为最终开源基座。将开源基线中的登录、用户、Model/Provider、固定模型 testchat 启动与断言合回 `scripts/console_qa.mjs` 和 `scripts/console_qa/`，保留企业 Canvas/JEV/Logs/Overview/Embed 用例。`package.json` 的 `check:console` 必须同时包含开源 chat/impact 与企业新增契约套件：

```json
{
  "scripts": {
    "check:console": "node --test scripts/console_chat_test.mjs && node --test scripts/console_graph_test.mjs scripts/console_draft_test.mjs scripts/console_runtime_test.mjs scripts/graph_contract_test.mjs scripts/console_impact_test.mjs scripts/console_node_library_test.mjs scripts/console_token_models_test.mjs scripts/console_token_picker_test.mjs scripts/console_jev_form_test.mjs && node --test scripts/console_base_path_test.mjs scripts/console_cache_window_test.mjs && node scripts/console_qa.mjs"
  }
}
```

- [ ] **Step 4: 运行 Node、契约 fixture 和浏览器矩阵**

```bash
node --test scripts/console_graph_test.mjs scripts/console_draft_test.mjs scripts/console_runtime_test.mjs scripts/graph_contract_test.mjs scripts/console_impact_test.mjs
npm run check:console
.venv/bin/python scripts/i18n_dead_keys.py
```

Expected: 全部 PASS；Playwright 覆盖登录、v7 编辑、Agent、单模型、主 KEY、JEV CRUD/试连、日志回放/不可回放、chat JSON/SSE 和公开/内部元数据。

- [ ] **Step 5: Commit**

```bash
git add router/console scripts package.json package-lock.json tests/fixtures/graph_contracts.json tests/fixtures/routing_graph_example.json
git commit -m "feat: adapt open-source console to core v7"
```

## Task 10: 提供图与 JEV 的可审计离线迁移

**Files:**
- Create: `scripts/migrate_v4_to_v5_graphs.py`, `scripts/migrate_graphs_v5_to_v6.py`, `scripts/migrate_graphs_v6_to_v7.py`, `scripts/migrate_jev_services_v1.py`
- Create: `scripts/migrate_graphs_v7_single_model.py`
- Create: `scripts/migrate_sqlite_jev_to_core.py`
- Create: `tests/fixtures/migration/v4-multi-model.json`
- Test: `tests/test_{migrate_v4_v5,migrate_v5_v6,migrate_v6_v7,migrate_jev_services_v1,migrate_v7_single_model,migrate_sqlite_jev_to_core}.py`

**Interfaces:**
- Produces: `select_single_models(documents: dict[str, dict], selections: dict[str, str]) -> {"documents": dict[str, dict], "report": list[dict]}`；选择键为 `tree_id:target_id`。
- Produces: `build_core_catalog(rows, *, token_by_service, token_factory_base_url) -> dict`，只输出目录 v1 非密钥字段。
- Produces: 所有 CLI 默认 dry-run；图单模型和 SQLite JEV 迁移只有 `--apply` 才写输出，退役自定义服务指令还需 `--confirm-retire-instructions`。

- [ ] **Step 1: 回移企业迁移实现和测试**

```bash
git restore --source="$ENTERPRISE" -- \
  scripts/migrate_v4_to_v5_graphs.py scripts/migrate_graphs_v5_to_v6.py \
  scripts/migrate_graphs_v6_to_v7.py scripts/migrate_jev_services_v1.py \
  tests/test_migrate_v4_v5.py tests/test_migrate_v5_v6.py \
  tests/test_migrate_v6_v7.py tests/test_migrate_jev_services_v1.py
.venv/bin/python -m pytest -q tests/test_migrate_v4_v5.py tests/test_migrate_v5_v6.py tests/test_migrate_v6_v7.py tests/test_migrate_jev_services_v1.py
```

Expected: PASS。开源基线的 `.gitignore` 含 `scripts/`，把它改为 `scripts/*`，并只增加以下六条精确 unignore 规则，不放开整个目录：

```gitignore
!scripts/migrate_v4_to_v5_graphs.py
!scripts/migrate_graphs_v5_to_v6.py
!scripts/migrate_graphs_v6_to_v7.py
!scripts/migrate_jev_services_v1.py
!scripts/migrate_graphs_v7_single_model.py
!scripts/migrate_sqlite_jev_to_core.py
```

- [ ] **Step 2: 写多模型迁移的失败测试**

```python
import pytest

from scripts.migrate_graphs_v7_single_model import select_single_models


def test_single_model_migration_requires_explicit_valid_choice():
    documents = {"tree": {
        "kind": "sr-routing-graph", "version": 7,
        "root": {
            "id": "root",
            "type": "graph",
            "nodes": [
                {"id": "start", "type": "start"},
                {
                    "id": "target", "type": "target", "priority": 1,
                    "models": [{"model": "a"}, {"model": "b"}],
                },
            ],
            "edges": [{
                "id": "e-start-target", "source": "start", "source_port": "out",
                "target": "target", "target_port": "in_1", "condition": None,
            }],
            "error_fallback": "target",
        },
    }}
    with pytest.raises(ValueError, match="missing single-model mapping"):
        select_single_models(documents, {})
    with pytest.raises(ValueError, match="model not in target"):
        select_single_models(documents, {"tree:target": "c"})
    result = select_single_models(documents, {"tree:target": "b"})
    assert result["documents"]["tree"]["root"]["nodes"][1]["models"] == [
        {"model": "b"}
    ]
    assert documents["tree"]["root"]["nodes"][1]["models"] == [
        {"model": "a"}, {"model": "b"}
    ]
```

- [ ] **Step 3: 实现单模型迁移，保持输入不可变与写盘边界**

实现 `select_single_models` 深拷贝输入、拒绝缺失/未知/重复映射、验证 choice 属于原 target，并调用 v7 结构校验。CLI：

```bash
.venv/bin/python scripts/migrate_graphs_v7_single_model.py \
  --graphs-dir /path/to/graph-copy \
  --map tree:target=b
# 审核 dry-run 报告后才允许：
.venv/bin/python scripts/migrate_graphs_v7_single_model.py \
  --graphs-dir /path/to/graph-copy \
  --map tree:target=b --apply
```

写盘使用临时文件 + `os.replace`，保留源 mode，第二次运行无变化；任一文档失败时不得写任何文件。

- [ ] **Step 4: 写并实现 SQLite JEV 导出测试和迁移**

在 `tests/test_migrate_sqlite_jev_to_core.py` 顶部加入 `import json`、`import pytest` 和 `from scripts.migrate_sqlite_jev_to_core import build_core_catalog`，失败测试至少断言：

```python
def test_jev_export_has_explicit_tokens_and_no_secrets():
    rows = [{
        "id": "default", "base_url": "http://old", "model": "d1",
        "timeout_seconds": 10.0, "instructions": "custom",
        "state_template": "{request}", "input_tokens": 1024,
        "context_tokens": 4096, "api_key": "must-not-leak",
    }]
    catalog = build_core_catalog(
        rows,
        token_by_service={"default": 7},
        token_factory_base_url="http://token-factory.test",
    )
    service = catalog["services"][0]
    assert service["token_id"] == 7
    assert service["base_url"] == "http://token-factory.test"
    assert "instructions" not in service
    assert "must-not-leak" not in json.dumps(catalog)
    with pytest.raises(ValueError, match="missing token mapping"):
        build_core_catalog(
            rows, token_by_service={},
            token_factory_base_url="http://token-factory.test",
        )
```

实现只读 SQLite 副本，不读取 `api_key` 列到输出；默认 dry-run 报告所有自定义 `instructions`。没有 `--confirm-retire-instructions` 时，包含非默认指令的 `--apply` 必须 exit 2 且不写输出。输出经 `JevServiceCatalog.from_dict` 验证。

- [ ] **Step 5: 运行全部迁移与 CLI 幂等测试**

```bash
.venv/bin/python -m pytest -q \
  tests/test_migrate_v4_v5.py tests/test_migrate_v5_v6.py \
  tests/test_migrate_v6_v7.py tests/test_migrate_jev_services_v1.py \
  tests/test_migrate_v7_single_model.py tests/test_migrate_sqlite_jev_to_core.py
```

Expected: PASS；测试通过 `subprocess.run` 调用真实 CLI，覆盖 dry-run 不写盘、apply、第二次 no-op、缺失映射、权限保留与写失败报告。

- [ ] **Step 6: Commit**

```bash
git add .gitignore scripts/migrate_v4_to_v5_graphs.py scripts/migrate_graphs_v5_to_v6.py scripts/migrate_graphs_v6_to_v7.py scripts/migrate_jev_services_v1.py scripts/migrate_graphs_v7_single_model.py scripts/migrate_sqlite_jev_to_core.py tests/fixtures/migration tests/test_migrate_v4_v5.py tests/test_migrate_v5_v6.py tests/test_migrate_v6_v7.py tests/test_migrate_jev_services_v1.py tests/test_migrate_v7_single_model.py tests/test_migrate_sqlite_jev_to_core.py
git commit -m "feat: add auditable open-source v7 migrations"
```

## Task 11: 更新示例/部署文档并执行最终一致性验收

**Files:**
- Modify: `configs/**`, `scripts/docker/**`, `Dockerfile`, `requirements.lock`, `pyproject.toml`
- Modify: `README.md`, `README.zh-CN.md`, `docs/决策图规范.md`, `docs/后端接口说明.md`, `docs/部署与配置.md`
- Modify: `scripts/apply_cases.py`, `scripts/apply_default_routing_tree.py`
- Test: `tests/test_{case_documents,config,config_catalog,docker_build_contract,service_split_e2e,self_contained_e2e,jev_managed_e2e,image_generations,decision_log_store_victoria}.py`

**Interfaces:**
- Produces: 开源两服务部署仍含 Console/SQLite 卷，同时新增 Core 图/JEV PVC、token-factory 环境、内部监听和可选 VictoriaLogs。
- Produces: 所有示例为 v7 单模型 target；文档无 departments、多模型随机、schema 1、20 条日志或 JEV env Key 回退。
- Produces: 固定提交源码差异审计、全量 Python/Node/Compose 和真实 HTTP 验收结果。

- [ ] **Step 1: 更新示例与文档失败测试**

回移/合并配置契约测试并运行：

```bash
git restore --source="$ENTERPRISE" -- \
  tests/test_case_documents.py tests/test_config.py \
  tests/test_config_catalog.py tests/test_docker_build_contract.py
.venv/bin/python -m pytest -q tests/test_case_documents.py tests/test_docker_build_contract.py
```

Expected: FAIL；开源示例仍是 v4/多模型，Compose 尚未表达新 Core/JEV/token-factory 边界。随后合并开源 Console/SQLite 卷与账号安全要求，不照搬企业纯 API 文档。

- [ ] **Step 2: 更新配置、案例、容器和公开文档**

```bash
git restore --source="$ENTERPRISE" -- requirements.lock configs/jev-services.example.json
.venv/bin/pip install -r requirements.lock pytest
```

将 `configs/default_routing_tree.json`、`production_routing_tree.json`、`configs/cases/*.json` 迁移为合法 v7；token ID 使用明确的演示值，Provider/base_url 使用非生产示例。更新应用脚本以支持 root binding、单模型和 Core JEV。

README 必须同时说清：

- 开源 Console/账号/SQLite 保留，不是企业纯 API 外壳；
- v4→v7、部门→root、多模型显式选择、SQLite JEV→Core 的备份和迁移顺序；
- token-factory 未配置/不可达的不同语义；
- 公开与内部凭据入口、无 messages/Authorization 到 Core；
- schema 5/6、100 条/64 MiB、VictoriaLogs 和真实实例未验证边界。

- [ ] **Step 3: 运行全量标准门禁**

```bash
.venv/bin/python -m pytest -q
npm run check:console
.venv/bin/python scripts/i18n_dead_keys.py
docker compose -f scripts/docker/compose.yml config
git diff --check "$OPEN_SOURCE..HEAD"
```

Expected: 全部 exit 0；无 skip 的必需契约测试。只有显式外部环境测试可按既有规则 skip，并在交付说明列出。

- [ ] **Step 4: 运行真实 HTTP 端到端门禁**

```bash
.venv/bin/python -m pytest -q \
  tests/test_service_split_e2e.py tests/test_self_contained_e2e.py \
  tests/test_jev_managed_e2e.py tests/test_image_generations.py \
  tests/test_decision_log_store_victoria.py -v
```

Expected: PASS，覆盖真实 Core/Peripheral HTTP，而非仅 import；chat JSON/SSE、image、主/子 KEY、sticky 图前短路、熔断排除、schema 5/6、回放和淘汰全部有实际请求证据。

- [ ] **Step 5: 审核核心一致集合与有意差异**

```bash
git diff --exit-code "$ENTERPRISE" -- \
  router/routing router/jev \
  router/control/errors.py router/control/graphs.py \
  router/control/validation.py router/control/publishing.py \
  router/control/reloader.py router/control/route_set_commit.py \
  router/control/jev_services.py \
  router/store/file_batch.py router/store/routing_trees.py \
  router/store/jev_services.py \
  router/api/data_plane_limits.py router/api/request_facts.py \
  router/api/routes_decision.py router/api/routes_jev_services.py \
  router/api/routes_trees.py router/core_config.py \
  router/decision_events.py router/decision_event_dispatcher.py \
  router/decision_log_limits.py
```

Expected: 无输出、exit 0。若确实需要修复企业基线之后发现的问题，先在企业侧建立新固定提交并更新 spec/plan 基线；不得在开源侧制造未声明分叉。

审查合并差异：

```bash
git diff "$ENTERPRISE" -- \
  router/api/core_app.py router/core_client.py \
  router/api/routes_graph_batches.py router/control/consistency.py \
  router/control/impacts.py router/control/remote_catalog_sync.py \
  router/upstream/execution.py router/api/app.py router/config.py
```

Expected: 每处差异都能映射到 spec §5.2 的开源保留能力；无旧部门、旧 JEV、旧事件或旧发布回退。

- [ ] **Step 6: 检查迁移和交付工作区**

在测试创建的离线副本上再次运行全部迁移 dry-run/apply/no-op；随后：

```bash
.venv/bin/python -m pytest -q tests/test_migrate_v4_v5.py tests/test_migrate_v5_v6.py tests/test_migrate_v6_v7.py tests/test_migrate_v7_single_model.py tests/test_migrate_sqlite_jev_to_core.py
git status --short
```

Expected: 迁移测试 PASS；`git status --short` 无测试生成物。只删除本任务产生的临时日志、截图、DB 和缓存，不动用户既有文件。

- [ ] **Step 7: Commit**

```bash
git add configs scripts/docker Dockerfile requirements.lock pyproject.toml README.md README.zh-CN.md docs scripts/apply_cases.py scripts/apply_default_routing_tree.py tests/test_case_documents.py tests/test_config.py tests/test_config_catalog.py tests/test_docker_build_contract.py
git commit -m "docs: release open-source core parity upgrade"
```

再执行 `git add -u` 纳入 Step 3–6 对既有文件的修复，并用 `git diff --cached --name-only` 审核暂存清单；最终 `git status --short` 必须为空，且不能包含用户或测试产物。

---

## 最终交付证据模板

实施完成时在交付说明中填写实际命令结果，不预先宣称通过：

| 证据 | 必须记录的内容 |
|---|---|
| 固定基线 | 三个提交 SHA、目标分支、worktree 路径 |
| Python | 全量 pytest 的 passed/skipped/failed 数字与命令 |
| Console | Node 与 Playwright 实际结果、Chromium 来源 |
| Core diff | 一致集合 exit 0；合并差异逐文件对应 spec §5.2 |
| E2E | chat JSON/SSE、image、主/子 KEY、sticky、熔断、日志、Console 场景 |
| 迁移 | dry-run/apply/no-op、映射报告、权限和启动验证 |
| 外部环境 | VictoriaLogs 真实实例已验证或未验证；token-factory/JEV 使用真实 HTTP mock 还是开发实例 |
| 工作区 | 最终 `git status --short` 为空；未纳入任何密钥、DB、日志或截图 |
