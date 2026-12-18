# RoutePilot 开源版内核与企业集成契约同步设计

- 状态：评审稿；仅设计，未实施代码同步
- 日期：2026-12-17
- 目标仓库：`https://github.com/Wayfinder-one/RoutePilot`
- 行为基准：`https://gitee.com/hnu-huxiangyun/routepilot` 的 `dev` 分支

## 1. 背景与基线

本地仓库已同时配置两个远端。本文使用以下固定提交，不使用会随时间移动的“最新版”：

| 角色 | 引用 | 提交 | 提交时间 |
|---|---|---|---|
| 开源目标基线 | `github/main` | `e8ab10dbf1b48460aeabba8e865c685e84f16e99` | 2026-11-26 |
| 企业行为基线 | `origin/dev` | `e9b51673f77f978e98a93d757da23dfc03216560` | 2026-12-11 |
| 共同祖先 | merge-base | `5f9dd5c80f83c8fb9b251fc8eb5da1a70251c533` | — |

两个分支分别有 48 和 338 个原始提交；按 patch 等价去重后仍有 19 和 309 个提交。开源版当前是图 v4、决策事件 schema 1；企业版当前是图 v7、实时事件 schema 5 与 VictoriaLogs 精简事件 schema 6。企业版 `origin/main=f56056f` 不含 `dev` 上最新的三项 JEV 错误透传/脱敏修复，因此本设计选择 `origin/dev`，并在同步时包含 `3a286ed`、`d97be99`、`e9b5167`。

“升级到一致”在本文中指：**同一份 v7 图、同一份请求事实与同一运行状态下，内核决策、内部 API、企业集成适配和失败语义一致；不要求两个仓库的产品外壳和全部文件相同。**

## 2. 已确认的假设

以下假设用于消除需求歧义，评审时可修改；实施以批准后的版本为准。

1. 保留开源版内置 Console、登录/账号、SQLite 中的 Provider/Model/时段/审计，以及固定模型测试对话。企业版“删除 Console、删除全部 SQLite”的提交不直接套用。
2. 接受一次破坏性大版本升级：图 v4 在线解析兼容、部门选图、多模型 target、SQLite JEV 目录和 `ROUTER_JEV_API_KEY` 回退均不保留为运行期兼容路径。
3. 企业集成所需的 token-factory、主/子 KEY、主 KEY 选图、托管 JEV、内部 chat/image 入口、schema 5/6 日志全部进入开源版。
4. token-factory 未配置时，仍允许显式保存正整数 `root_token_id` 和使用无问题节点的图；托管 JEV 的新建、试连与快照凭据解析按企业版 fail closed，不回退环境变量。token-factory 已配置但不可达时，需要它的操作绝不静默走默认图或旧凭据。
5. 开源公开 `/v1` 保留 SQLite/环境变量 Provider 凭据适配；新增的可信内部入口严格使用 `X-RoutePilot-Authorization`。两种入口共用同一内核决策，且都不把用户凭据或 `messages` 发给内核。
6. 不导入主站前端、企业部署 overlay、私有 163/APISIX 清单、训练实验或企业文档产物；开源已有公开部署资料和账号安全修复必须保留。
7. 没有生产图目录、SQLite 或 VictoriaLogs 实例可用于本次设计验证。实施验收使用真实 HTTP 双进程/双应用与可控的 token-factory、JEV、模型上游替身；生产迁移只能先 dry-run，备份后由运维显式执行。

## 3. 方案比较与选择

| 方案 | 优点 | 主要问题 | 结论 |
|---|---|---|---|
| A. 企业版整树覆盖 | 最快得到源码级一致 | 删除开源 Console、账号和目录；破坏公开 standalone 产品形态 | 不采用 |
| B. 逐提交 cherry-pick 数百个提交 | 保留提交叙事 | 同一服务拆分在两侧已有不同实现；跨 v4–v7、状态移除与后续反转会产生大量冲突和中间坏态 | 不作为主策略，仅用于定位修复来源 |
| C. 固定企业提交，按契约分层回移并合并开源适配 | 内核可精确比对；每一步有测试；能明确保留开源能力 | 需要维护少量有意差异和专项迁移 | **采用** |

## 4. 范围

### 4.1 必须同步的内核行为

| 编号 | 契约 | 验收要点 |
|---|---|---|
| K1 | `sr-routing-graph` v7 | `root_token_id`、`description`、严格字段、condition 输入槽、start 可达性、定点求值、实验 `agent` 布尔端口；拒绝 `departments`、request-fact condition 和多模型 target |
| K2 | 路由调度 | 每次只构造一次 `analysis_input`；严格 `request_facts`；target 单模型；整会话 sticky 在图/JEV 前短路；排除模型后有界重决策；租约幂等释放 |
| K3 | 图与快照发布 | Core 是图唯一写者；发布器显式持有当前路由集；完整启用集合校验；文件批次回滚；组合指纹；后台重载；`/readyz` stale/错误状态 |
| K4 | 图生命周期 | 草稿/启用分档校验；主 KEY 绑定、换绑和冲突；启停/默认切换基线；待配置副本；仅停用非默认图可删除 |
| K5 | 托管 JEV | Core PVC 根目录 `jev-services.json`；严格目录 v1；目录 revision；影响确认；目录和引用图同事务；token_id 取 Key；无服务级 `instructions`；标准试连与脱敏错误 |
| K6 | Core 内部 API | `/internal/v1/route-decision`、`/trees*`、`/jev-services*`、`/try`、健康探针的 DTO、状态码和错误体与企业基线一致 |

### 4.2 必须同步的内核适配

| 编号 | 契约 | 验收要点 |
|---|---|---|
| A1 | 决策输入适配 | Peripheral 只提取最新一条 `role=user` 文本一次；Core DTO 仅 `text`、`requested_model`、`request_facts`；`messages` 和未知字段返回 400 |
| A2 | 请求事实 | 仅注册 `has_tool_history`；由 tool role 或非空 `tool_calls` 派生严格布尔值；不传工具名、参数、结果、路径或系统提示；图片使用中性事实向量 |
| A3 | 身份与选图 | 主 KEY 命中自身，子 KEY 映射 `parent_id`；未绑定走默认图；存在绑定图而 token-factory 未配置/不可达时 fail closed；身份缓存只存 SHA-256 摘要 |
| A4 | 数据面执行 | 内部 chat JSON/SSE 与同步 image JSON；只改写 `model`；内部专用凭据头恢复为标准 `Authorization`；拒绝空/`auto` upstream；执行熔断经 `X-SR-Exclude-Models` 排除 |
| A5 | 决策事件 | Core 实时只发 schema 5；自包含图和 trace；事件最大 1 MiB；原始 `text`/`messages` 不落事件；内存窗口默认 100 条/64 MiB；`can_replay` 明确 |
| A6 | VictoriaLogs | 可选 full/little；little 为 schema 6；有界后台队列；行上限；启动一次性恢复 schema 5/6；实时优先、完整优先、按 ID 去重；页面不回源；失败不阻塞 readiness |
| A7 | Core 隔离 | Core 不调用模型上游、不持有执行熔断、不 import Peripheral 数据面或传输、不读取 SQLite/账号；JEV 与事件 sink 的客户端按生命周期关闭 |

### 4.3 明确保留的开源适配

1. `router/console/`、账号/会话、口令安全启动门和既有管理员安全修复。
2. SQLite 的 Provider、Model、时段、审计、设置；公开 `/v1` 与固定模型测试对话继续使用这些目录。
3. `POST /internal/v1/graph-batches` 及 `CoreClient.list_graphs/replace_graph_batch`：它们仍服务于开源 Model/Provider 影响确认，不得因企业版已删除而误删。实现必须改用新的 `FileBatch` 与 `RouteSetCommitter`，不再恢复旧发布路径。
4. 管理面鉴权、审计和目录差异提示保留在外围代理，不注入 `router/routing`，也不让 Core 依赖 SQLite。
5. 公开 APISIX/newapi 文档与开源已有隔离验收继续保留；其选图契约改为可信主 KEY，不再新增部门回退。

### 4.4 非目标

- 不追求 README、Console、SQLite schema、部署清单或所有文件与企业版相同。
- 不引入主站 UI，不重设计 Console 视觉，不迁移企业 PPT/PDF/DOCX。
- 不自动迁移或清理生产 VictoriaLogs，不读取 schema 1–4 的历史行。
- 不保留 v4 在线解析、部门选图、多模型随机调度、request-fact condition、SQLite JEV 双写或 JEV 环境 Key 回退。
- 不同步 `experiments/`、`out/`、企业私有部署脚本，不修复与本升级无关的既有失败。

## 5. 目标架构与有意差异

```text
开源 Console / 管理 API / 公开 standalone API / 可信内部 API
                         │
                开源 Peripheral 适配
       账号与 SQLite 目录 │ 请求事实 │ token 身份 │ 执行与日志
                         │ 仅 text + facts；无 messages / Authorization
                         ▼
                企业版同构 RoutePilot Core
       v7 图 │ 发布器 │ JEV 目录 │ 路由/粘性/租约 │ schema 5 事件
                         │
             token-factory / systemone JEV
```

### 5.1 源码级一致集合

以下路径原则上与 `e9b5167` 无差异；后续若必须改，需在评审中记录原因和行为测试：

- `router/routing/**`
- `router/jev/**`
- `router/control/errors.py`、`graphs.py`、`validation.py`、`publishing.py`、`reloader.py`、`route_set_commit.py`、`jev_services.py`
- `router/store/file_batch.py`、`routing_trees.py`、`jev_services.py`
- `router/api/data_plane_limits.py`、`request_facts.py`、`routes_decision.py`、`routes_jev_services.py`、`routes_trees.py`
- `router/core_config.py`、`decision_events.py`、`decision_event_dispatcher.py`、`decision_log_limits.py`

### 5.2 允许合并差异的适配集合

- `router/api/core_app.py`：只允许额外挂载开源保留的 `graph-batches`，其余装配与企业版一致。
- `router/core_client.py`：企业版决策签名之外，保留开源 `list_graphs`、`replace_graph_batch` 与不确定提交补偿分类。
- `router/api/routes_graph_batches.py`、`router/control/{consistency,impacts,remote_catalog_sync}.py`：仅开源目录同步使用，适配 v7 与新发布协议。
- `router/config.py`、`router/api/app.py`、`routes_v1.py`、`routes_test.py`：合并企业字段，同时保留开源认证、DB、Console 与公开执行配置。
- `router/upstream/execution.py`：企业版内部凭据直通与开源公开 Provider 凭据解析分成两个显式入口，禁止隐式互回退。
- `router/console/**` 与对应 Node/Playwright 测试：只适配新契约，不照搬企业版删除操作。

除上述清单外的差异必须解释，不能用“开源版特殊”作为笼统理由。

## 6. 关键行为契约

### 6.1 决策与粘性

- Core 收到完整严格事实后才选图和构造 `RoutingRequest`；窗口裁剪、文本条件、JEV、成功/失败事件使用同一个 `analysis_input`。
- sticky 命中有效 target + model 且未被排除时，不执行图和 JEV；失效或不可用时只失效该条目，再正常求值。
- target 最多一个模型；已注册、未排除的模型才能获取租约；所有成功和异常返回路径都释放租约。
- Core 不感知上游结果。Peripheral 执行熔断只通过本次请求的有界排除集合影响重决策，不直接改成 503，也不修改图。

### 6.2 token-factory 与 JEV

- 启用图的 `root_token_id` 必须为 `1..2**31-1` 且在启用集合中唯一；默认图负责未命中兜底。草稿可用 `0`。
- token-factory 未配置时，启用/换绑跳过远端资格与模型集合检查，但仍要求正整数且唯一的 `root_token_id`；内部身份解析和托管 JEV 返回 503 `token_factory_not_configured`。一旦配置但调用失败，相关启用/换绑/身份/JEV 操作 fail closed。
- 目录条目的 `base_url` 来自 Core 的 token-factory 地址；`token_id` 是目录字段，不进入图；真实 Key 只在快照构建/试连的局部内存中存在。
- 修改会同步全部引用图；Key-only 修改不改图字节，但改变目录 revision 和组合发布指纹。4xx 发布拒绝与 5xx/IO 回滚语义严格沿用企业基线。
- 删除被引用服务返回 `jev_service_referenced`，不自动清空图 JEV；过期目录或图基线返回 409。
- 试连返回下游状态码、request id 和脱敏原文；Bearer 脱敏不得吞掉 JSON 定界符，不得输出 Key、Authorization 或管理凭据。

### 6.3 开源公开入口与可信内部入口

| 行为 | 公开 `/v1` | 可信 `/internal/v1` |
|---|---|---|
| 选图 | 默认图 | 主/子 KEY 解析为 root 后选图，未绑定走默认图 |
| 上游凭据 | 开源 SQLite/环境 Provider 适配 | 只读 `X-RoutePilot-Authorization`，绝不回退渠道 `Authorization` |
| 客户端选图头 | 拒绝 `X-SR-Token-*`，返回 `token_header_not_allowed` | 由 Peripheral 生成可信头，客户端不能伪造 |
| chat | JSON/SSE；流首帧携带 `routepilot.v1` 元数据 | 与企业版一致 |
| image | 同步非流式 JSON，复用 Auto 决策 | 与企业版一致 |
| Core 入参 | 最新用户文本或图片 prompt + 严格 facts；无 messages、无凭据 | 相同 |

### 6.4 日志

- 内存始终保存完整 schema 5；little 只在 VictoriaLogs 编码边界生成 schema 6。
- `full` 是代码缺省；开源示例可显式 `little`。`logging.store` 不决定页面读取源。
- 恢复只接收 schema 5/6；精简记录 `can_replay=false`，直接回放 404；淘汰/未知记录同样 404。
- 实时接收超 1 MiB 返回 413 `request_too_large`；远端行超限只丢远端任务、保留内存事件并计数告警，不截断、不自动转 little。
- 队列满、远端不可用和恢复失败不影响路由决策；日志不输出正文、密钥或凭据。

## 7. 数据迁移

### 7.1 图 v4 → v7

迁移只针对离线副本，顺序固定：

1. `migrate_v4_to_v5_graphs.py`：用显式 `--map 部门=令牌ID` 和必要的 `--default-token`；缺映射、冲突或多默认图时整批不写。
2. `migrate_graphs_v5_to_v6.py`：解析 token → root；多 root 启用图按企业规则拆分；离线必须同时提供完整 `--token-root-map` 与 `--assume-valid`，明确跳过线上资格检查。
3. `migrate_graphs_v6_to_v7.py`：浮空 condition 自动接 start；其他不可达节点中止。
4. 新增 `migrate_graphs_v7_single_model.py`：版本保持 v7，逐项要求 `--map tree-id:target-id=model-id`；每个多模型 target 都必须有显式选择，未映射、模型不在原 target、重复冲突或结果非法时不写盘。不得随机保留第一个模型。

每一步默认 dry-run，`--apply`/`--write` 才写；写前备份，保留文件权限，重复运行应幂等。任何自动拆分或弃用模型都在报告中列出。

### 7.2 SQLite JEV → Core 目录

新增 `scripts/migrate_sqlite_jev_to_core.py`：

- 输入只读 SQLite 副本、输出新 `jev-services.json`，以及重复的 `--map service-id=token-id`；所有待迁移服务必须显式映射。
- 输出 `routepilot-jev-services` v1，`base_url` 取指定 token-factory 地址；不读取或输出旧 `api_key`，不输出 Authorization。
- 服务级 `instructions` 不再进入新目录。dry-run 列出每项非默认指令；只有显式 `--confirm-retire-instructions` 才允许应用，问题节点自己的 `instructions` 不受影响。
- 输出先经 `JevServiceCatalog.from_dict` 和 Core 快照装配验证，再允许 SQLite schema v8 删除旧 `jev_services` 与持久 breaker 表。账号、Provider、Model、时段、审计、会话保持不变。
- 旧内存决策事件无法持久迁移；新内存窗口从空开始，旧 VictoriaLogs 不自动读取或清理。

## 8. 错误与安全要求

- 非法决策 DTO：`invalid_decision_request`、`text_must_be_string`、`request_facts_required`、`invalid_request_facts` 均为 400；`/try` 对应 422。
- 身份失败：`token_factory_not_configured` / `token_factory_unavailable` 为 503；未绑定凭据不是错误，走默认图；空/`auto` upstream 为 503 `upstream_model_invalid`。
- 图冲突、JEV 影响确认、目录冲突和生命周期冲突保持结构化 409/422，不把旧错误折叠成字符串或 500。
- Core 请求头不得出现用户 `Authorization`；日志、异常、缓存键和测试断言不得泄露明文 Key。测试使用可识别的假密钥并断言其不出现在任何输出中。
- 管理面继续由开源认证/角色保护；内部事件和 Core 端口仍依赖独立监听及网络边界，不新增“默认公开”的监听。

## 9. 测试与验收

### 9.1 自动化门禁

1. 企业版 Core/契约测试移植并通过：图、求值、Agent、调度、发布、JEV、身份、chat/image、schema 5/6、恢复、架构隔离。
2. 开源既有回归通过：账号/口令、SQLite 升级、Model/Provider 影响同步、Console Node 与 Playwright、公开 standalone JSON/SSE。
3. 迁移测试覆盖缺映射、多 root 拆分、不可达节点、多模型 target、非法 token_id、指令退役、重复执行、写盘失败与权限保留。
4. 全量命令：
   - `.venv/bin/python -m pytest -q`
   - `npm run check:console`
   - `docker compose -f scripts/docker/compose.yml config`
5. 核心一致集合与 `e9b5167` 做路径级 diff；仅第 5.2 节允许差异，且开源保留路径有对应回归测试。

### 9.2 真实 HTTP 端到端场景

必须运行 Core 与 Peripheral 的真实 HTTP 链路，不能只 import 或编译：

1. 建图 → 绑定主 KEY → 启用 → 主 KEY/子 KEY/未绑定 KEY 决策 → chat JSON 与 SSE → image JSON。
2. sticky 第二次请求不调用 JEV；熔断排除后有界重决策；所有租约归零。
3. JEV 新增/更新/Key-only/影响确认/删除保护/试连；验证 4xx 保留规则、5xx/IO 回滚和错误脱敏。
4. schema 5 实时事件 → recent/replay → 双预算淘汰；schema 6 little 恢复后不可回放；VictoriaLogs 不可用不影响决策。
5. 开源 Console 登录、编辑 v7、单模型 target、Agent 节点、主 KEY、JEV、日志与公开 `/v1`；管理 API 不泄露凭据。
6. 在复制数据上完成全部 dry-run 和 apply，启动新版本，验证图路由与旧账号/Model/Provider 数据仍可用。

真实 VictoriaLogs 用例只有设置 `ROUTER_VICTORIALOGS_TEST_URL` 后才执行；未执行时报告为“外部环境未验证”，不能用 mock 结果冒充真实实例验收。

## 10. 完成定义

只有同时满足以下条件才算同步完成：

- K1–K6、A1–A7 均有通过的自动化测试；开源保留能力未回归。
- 核心一致集合通过固定提交 diff 审核，有意差异全部落在第 5.2 节。
- 图和 JEV 迁移工具在副本上 dry-run、apply、二次幂等运行及启动验收通过。
- 两条 chat 入口、图片、sticky、熔断、日志与 Console 的真实 HTTP 场景通过。
- 全量 Python/Node/Compose 门禁通过；无新增测试产物或临时文件进入提交。
- 文档明确破坏性变化、token-factory 配置、备份/回滚和未验证的外部环境；不以“核心代码已复制”替代端到端完成结论。
