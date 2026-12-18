# RoutePilot

**自然语言驱动的智能路由。**

[English](README.md) | 简体中文

RoutePilot 由同一仓库构建、以**两个可独立部署的服务**交付：

- **`routepilot-core`（决策内核）** —— 持有带版本的决策图与托管 JEV 服务目录，完成每一次路由决策（图执行、决策服务/JEV、推理档位、会话粘性），并为每次真实决策产出一条自包含决策事件。它从不调用模型上游，也不持有 SQLite、控制台或人员数据。用 `python -m router core` 启动。
- **`routepilot-console`（外围服务）** —— 可选的面向前端服务：控制台、登录/人员、SQLite 配置目录（提供方、模型、时段、审计）、图与 JEV 目录管理到内核的代理、standalone 兼容 OpenAI 的 `/v1` 数据面，以及易失的决策事件日志。用 `python -m router peripheral` 启动。

两个服务一起部署即完整独立服务；只部署内核则作为可信网关之后的决策组件。决策图在内置控制台中编辑、校验、检查路由、保存与启用；所有图请求由外围鉴权后交给内核执行。

**开源构建是完整产品，不是企业纯 API 外壳。** 它保留内置 Console、登录/账号、SQLite 目录（Provider/Model/时段/审计）、公开 standalone 数据面与 `POST /internal/v1/graph-batches`（Model/Provider 影响确认同步仍在使用）。它与企业版共享的是决策内核：同一份 `sr-routing-graph` v7 图、同一套托管 JEV/token-factory 凭据模型、同一份严格决策 DTO 与同一套决策事件 schema。

当前图格式为 **`sr-routing-graph` v7**：每张图一个主 KEY 绑定（`root_token_id`）取代部门映射、**每个 target 恰好一个模型**（不再有多模型随机选择）、实验性 `agent` 问题节点，以及单根可达性（所有节点必须从 `start` 可达）。旧格式（v4 及更早，带 `departments` 或多模型 target）在解析期即被拒绝——不做就地迁移；请使用[迁移到 v7](#迁移到-v7) 一节描述的离线迁移脚本。

![RoutePilot 决策画布](assets/routepilot/zh/routing-canvas.png)

## 能力

| 分类 | 能力 |
|---|---|
| 服务形态 | 同一镜像提供内核（`python -m router core`）与可选外围（`python -m router peripheral`）；内核持有图/JEV 目录 JSON 与全部决策，外围负责控制台/SQLite/执行 |
| 入口 | 外围公开 `POST /v1/chat/completions` 与 `POST /v1/images/generations`（standalone 形态）；可信内部 `POST /internal/v1/chat/completions` / `/internal/v1/images/generations`（仅 `X-RoutePilot-Authorization`）；内核 `POST /internal/v1/route-decision`；支持 JSON 与 SSE；响应头 `x-sr-model` / `x-sr-selection` / `x-sr-tree-id` / `x-sr-graph-selection` / `x-sr-reasoning*` |
| 路由策略 | 可视化决策图：输入条件、决策服务问题（`choice` / `noul` / `score` / 实验 `agent`）、逻辑门、单模型目标 |
| 路由集 | 可同时启用多张决策图；公开 `/v1` 只使用唯一默认图；每张启用图绑定一个 token-factory 主 KEY（`root_token_id`），可信入口请求按解析出的 root 命中绑定的图 |
| 决策服务 | 内核托管的 JEV 目录：`choice` / `noul` / `score` 问题按波次合并调用 `systemone` 兼容服务；每个目录项选择 token-factory `token_id`，内核只在快照构建时解析真实 Key |
| 目标选择 | 已激活目标按优先级竞争；统一兜底目标 `error_fallback`；**每个 target 一个模型**——多模型 target 被拒绝，绝不随机缩减 |
| 后端选择 | 整会话粘性在图执行与 JEV 之前短路；`X-SR-Exclude-Models` 有界重决策；Auto 按图与模型隔离熔断和 inflight；固定模型直连独立 |
| 可移植画布 | 每份已保存的 v7 画布自带生命周期标记、`root_token_id`、`description` 与完整非密钥运行配置，单份 JSON 即可在空数据库实例上恢复 |
| 检查路由 | 调用 `/admin/try`，对草稿（已存画布或给定 root）复用同一图执行器与同一轨迹格式，不改变粘性、inflight 与上游模型；要求携带完整严格 `request_facts` 对象；画布与 SQLite 数据库目录（提供方/模型/时段）以及内核托管 JEV 目录的差异只作为提示展示 |
| 运维 | 易失决策事件日志（schema 5，默认窗口 100 条 / 64 MiB）淘汰/回放、可选 VictoriaLogs 投递与启动恢复、置信度分布、模型/提供方目录、时段、审计历史、角色化用户 |
| 控制台 | 中英双语原生 ES Modules，无构建步骤 |

## 请求链路

**standalone 公开入口（内核 + 外围）。** 外围对外提供兼容 OpenAI 的端点，并向内核索取唯一一次决策：

```text
客户端
  → 外围 POST /v1/chat/completions        （SQLite/环境 Provider 凭据）
  → 外围提取最新一条用户文本 + 严格请求事实
  → 内核 POST /internal/v1/route-decision   （请求体仅 text + requested_model + request_facts）
  → 外围把请求 model 改写为内核给出的真实模型
  → 外围从自己的 SQLite 目录解析 Provider Key
  → 模型上游
  → 外围透传 JSON / SSE（SSE 首帧携带 routepilot.v1.* 决策元数据）

内核决策事件 → 外围内部监听 POST /internal/v1/decision-logs
            → 内存缓存（默认 100 条 / 64 MiB）+ 可选 VictoriaLogs 投递
```

内核边界只携带 `text`、`requested_model` 与严格布尔 `request_facts` 对象——**绝不**携带 `messages`、用户 `Authorization` 或 Provider Key。公开入口永远走**默认图**，并拒绝客户端选图头。

**可信内部入口（网关形态）。** 可信网关（例如 token-factory 的 `auto` 渠道）把用户原始凭据放进专用的 `X-RoutePilot-Authorization` 头，经集群网络调用外围的内部 chat/image 入口：

```text
网关（auto 渠道）
  → 外围 POST /internal/v1/chat/completions   （X-RoutePilot-Authorization: <用户原始凭据>）
  → 外围经 token-factory 解析 root 身份（主 KEY → 自身；子 KEY → parent_id）
  → 内核 POST /internal/v1/route-decision       （X-SR-Token-ID: <root>；仍无 messages/Authorization）
  → 绑定该 root_token_id 的图完成决策（未绑定 KEY → 默认图）
  → 外围把凭据恢复为标准 Authorization 并调用模型上游
```

两条凭据通道是显式的、**绝不互相回退**：公开入口使用 SQLite/环境 Provider 目录，可信入口只读 `X-RoutePilot-Authorization`。两条入口都不会把用户凭据或 `messages` 发给内核。RoutePilot 在内部入口不做用户请求鉴权——它的边界是前置的网络策略/Service；ingress 绝不能把该路径暴露给不可信来源。

固定模型请求完全绕过内核（管理端测试对话）。没有有效决策时数据面返回 503，绝不把 `auto` 发给上游；内核不会成为模型上游。

每次决策内部（由内核执行）：

1. 选图：可信 root 令牌命中绑定其 `root_token_id` 的启用图；未绑定令牌（或公开入口）使用默认图。
2. 粘性短路：有效的会话粘性命中（同图 revision、同 target、模型仍可用且未被排除）在图求值与 JEV **之前**短路；失效条目被丢弃后正常求值。
3. 只构造一次 `analysis_input`（输入窗口截断）；条件与 JEV 都消费它。
4. 定点求值请求条件（时段、文本关键词）与逻辑门；condition 只在被真实入边到达时求值，每请求至多一次。
5. 激活第一波问题；同一波内的问题合并为一次决策服务调用。失败波次清空此前累积的全部候选。
6. 选择优先级最高的已激活目标；否则使用 `error_fallback`。每个 target 恰好一个模型。
7. 调度：只有已注册、未排除的模型可入选；`X-SR-Exclude-Models`（本次请求已打开的熔断）限定重决策；任何返回路径都释放调度租约。
8. best-effort 产出一条自包含 schema-5 决策事件（内嵌完整图与 trace；trace 事件带 `wave`）。

`unknown` 不会激活问题或目标；与 `unknown` 比较的数值条件保持 `unknown`。

## 架构

| 层 | 路径 | 职责 |
|---|---|---|
| 内核应用 | `router/api/core_app.py`、`router/api/routes_decision.py` | `create_core_app()`：图管理 `/internal/v1/trees*`、决策 `/internal/v1/route-decision`、原子批次 `/internal/v1/graph-batches`、托管 JEV 目录 `/internal/v1/jev-services*`、`/healthz`、`/readyz`；无 SQLite/控制台/上游 |
| 外围应用 | `router/api/app.py`、`router/api/internal_app.py`、`router/api/routes_core_proxy.py` | `create_app()`：控制台、登录/人员、目录 API、图/JEV 管理代理、standalone `/v1` 数据面、可信内部入口、令牌目录；`create_internal_app()`：仅内核事件接收监听 |
| 跨服务客户端 | `router/core_client.py`、`router/api/routes_v1.py`、`router/upstream/execution.py` | 内核决策/管理 HTTP 客户端；两条显式执行目录通道（公开 SQLite vs 可信 `X-RoutePilot-Authorization`） |
| 决策事件 | `router/decision_events.py`、`router/decision_log_sink.py`、`router/decision_log_delivery.py`、`router/decision_log_store.py`、`router/decision_log_store_victoria.py`、`router/decision_log_recovery.py` | 自包含事件 schema 5/6 + 校验、内核 best-effort 异步 sink、外围内存缓存（双预算）、有界 VictoriaLogs 投递与一次性启动恢复 |
| API | `router/api/` | DTO 解析、异常到 HTTP 映射、展示层 |
| 控制面 | `router/control/` | 内核图/JEV 目录写用例、共享提交协议（`route_set_commit.py`）、文件批次、发布、后台重载、影响清单、跨服务目录补偿 |
| 路由领域 | `router/routing/` | 图模型 + 校验、编译后拓扑、求值器（定点、波次）、调度、粘性、不可变路由集快照、严格请求事实、实验 agent 适配 |
| 决策服务 | `router/jev/` | `systemone` 客户端、托管目录值对象（`catalog.py`）、token-factory 取 Key（`token_factory.py`）、服务设置、输入窗口 |
| 上游 | `router/upstream/` | 固定模型目录、外围代理传输与执行熔断、两条凭据通道解析器 |
| 存储 | `router/store/` | 外围 SQLite schema（v8）/仓储、内核图文件与 JEV 目录仓储、文件批次 |
| 控制台 | `router/console/` | 中英双语原生 ES Module 界面（仅外围） |
| 运行时入口 | `router/__main__.py` | `python -m router core|peripheral` |

边界约束：

- 内核是其 PVC 根目录的唯一写者：图 JSON 在 `<graph_dir>/graphs/`，托管 JEV 目录在 `<graph_dir>/jev-services.json`。外围从不挂载或写入该目录；所有图/JEV 目录变更都经 HTTP 代理。外围是自己 SQLite 的唯一写者。
- 内核不读 SQLite、不调用模型上游、不持有执行熔断，也不导入外围数据面或 `router.store.db`。内核决策 DTO 严格为 `{text, requested_model, request_facts}`；`messages` 或任何未知字段都是 400 `invalid_decision_request`。
- 内核只通过目录 `token_id` → token-factory 管理 API 解析托管 JEV Key，且只发生在快照构建时；明文 Key 只存在于该次构建的内存 `JevSettings` 中。没有 JEV Key 环境变量、没有 SQLite JEV 存储、没有任何回退。
- 可能触及图的目录写分两阶段提交：外围重算影响清单，要求内核用**一个条件批次**原子替换全部已确认画布（`POST /internal/v1/graph-batches`：基线校验 → 严格校验 → 路由集校验 → 一次提交/发布），然后提交自己的 SQLite 行。若内核已提交而 SQLite 提交失败，外围按新的基线哈希发反向批次补偿；补偿失败是显式 503 `catalog_sync_diverged`（绝不静默留下部分更新）。可接受的双重失败边界见[已知限制](#已知限制)。
- `compile_graph()` 对每个已发布路由集里的每张启用图各执行一次；内核请求路径读取 `snapshot.require_compiled()`，不重建索引，不访问 SQLite。
- 每次真实决策构造一条自包含 schema-5 事件并交给有界异步队列：短超时 best-effort HTTP 投递、丢弃计数只用于观测、不落盘重试、不影响决策响应。`logging.type=disabled` 时 sink 是 no-op。
- 决策日志页面**只读**外围内存缓存。`logging.store=victorialogs` 只是额外启用有界后台投递与一次性启动恢复合并；它永远不是页面读取源，也不阻塞决策或就绪。
- 会话粘性与内核调度/inflight 计数为进程内状态；外围另有自己的执行侧熔断器，并把本次请求已打开的模型作为 `X-SR-Exclude-Models` 发出以做有界重决策。

## 控制台

![路由概览](assets/routepilot/zh/overview.png)

每个页面只有一个 `<script type="module">` 入口，无应用全局变量，无 CommonJS。控制台只由**外围**提供（`/console/`）；内核进程没有静态资源挂载。

| 页面 | 内容 |
|---|---|
| 路由概览 | 路由概览：当前缓存窗口内的请求数、活跃决策组、决策耗时、成功率与 JEV 统计 |
| 测试 | 仅管理员可用的模型测试对话：Auto 智能路由（当前生效路由集）、SSE 流式、内存内多轮历史、图片/文本/音频/文件附件、安全多模态渲染 |
| 决策组管理 | 画布编辑、多图生命周期（启用/停用、设为默认、默认标记）、图设置里的主 KEY 绑定（`root_token_id`）、布局与运行配置（时区/粘性/兜底、JEV 选择、从目录刷新运行配置）、检查器、校验、检查路由、导入导出 |
| 日志管理 | 最近决策的模型、目标、候选、波次、JEV 概率、推理档位、决策耗时与可回放轨迹；保留窗口的 NDJSON 导出 |
| 决策服务管理 | 托管 JEV 目录（内核事实源）：服务列表、带令牌选择的新建/编辑/删除、逐服务标准连接测试、State 模板、超时和该服务自己的输入/上下文窗口 |
| 模型 | 模型注册表与提供方目录；以“接入模型”从预置目录一次接入提供方与模型。影响已保存画布的编辑/删除会先展示影响清单，确认后才同步 |
| 用户管理 | 管理员/只读账号、密码、角色、状态 |

### 常用路径

- 决策组顶栏把编辑动作全部平铺：撤销/重做、自动整理、“保存”、新建、导入、导出，已启用的组还有“停用”，与“检查路由”、主按钮和问题计数并排。核心版本操作只有“保存”和“启用”：启用图保存后立即对后续请求生效，草稿保存不影响运行中的路由集，启用有未保存修改的图时先保存再启用。“停用”与“设为默认”是独立的生命周期操作。可以同时启用多张图，选择器会标出默认图；默认图在仍有其它启用图时不能直接“停用”——需先切换默认图。
- 图设置通过令牌选择器把图绑定到一个 token-factory **主 KEY**（`root_token_id`）。绑定在启用/换绑时校验：root 必须存在、处于启用状态，且（token-factory 已配置时）必须具备 `auto` 并覆盖画布引用的全部模型。启用图缺少正整数且唯一的 `root_token_id` 会被拒绝（`root_token_id_required` / `root_token_conflict`）。
- 图设置（检查器）从托管目录选择 JEV 服务，并在同一个历史项里应用 **JEV 与其窗口**；“从目录刷新运行配置”按目录重建草稿的 `backends`/`jev`/`jev_window`/`time_periods`。两者都只改本地草稿，不写服务端。
- 模型页的“接入模型”是默认入口，可从预置目录一次完成提供方与模型接入；模型 ID 自动生成。预置弹窗的高级选项只放连接信息与模型位 ID，手工 ID、推理声明、档位、领域和提供方协议配置在自定义表单的高级选项里。
- “决策服务管理”页管理内核托管的目录。页面**没有密钥输入，也没有地址输入**：`base_url` 由内核按自己的 token-factory 配置生成，唯一与凭据相关的字段是通过令牌选择器选中的 token-factory `token_id`。**测试连接**按钮用草稿的 `token_id` 现场取 Key，运行内核的标准探针（固定客服工单 + 一个 `choice`、一个 `noul`、一个 `score`）；任何秘密都不会到达浏览器。
- 编辑或删除仍被画布引用的模型、提供方或 JEV 服务会进入两步确认；没有被任何画布引用的资源会立即写入。第一次写入返回 409，列出每幅受影响画布（名称、id、启用状态、当前 `document_sha256`、使用位置）；确认后原样带回这些哈希，服务端只同步受影响的画布。确认同步成功后，已打开的画布需要重新加载——本地草稿不会被就地更新。

### 模型测试对话

![测试对话](assets/routepilot/zh/test.png)

测试页（`/console/test.html`）是仅管理员可用的模型测试对话。每个 Auto 请求发送到 `/admin/test/chat/completions`；消息元信息根据响应头 `x-sr-model` 显示本次实际命中的模型（`Auto → <模型>`）。

- **Auto 智能路由**：与 `/v1/chat/completions` 一样评估当前生效路由集：默认图，或——可信内部入口上——绑定到解析出的 root 的图。决策图、JEV 波次、粘性与单模型 target 全部生效。页面不为 Auto 流量提供固定模型旁路，测试流量始终经过真实路由；固定模型直连仍只通过 `POST /admin/test/chat/completions` 提供（`x-sr-selection: direct`，经 SQLite 目录解析，没有图响应头）。已退役的部门探针随部门选图一并移除：`x-sr-department` 与公开数据面一样以 `400 department_removed` 拒绝。
- **流式回复**：回答通过 SSE 逐块返回；停止会中止流并保留已生成内容，复制 / 重试 / 重新生成作用于该条消息。只有上游正常收尾才算完成——提前断流会标记为未完成，提供方错误就地显示在对话里，不会冒充完整回答。
- **多轮历史**：内存中的对话以 wire-format `messages` 重发，并从原始 assistant 消息无损回放（消息级媒体只渲染、绝不回流进历史）；新建对话会中止在途回复、清空对话并轮换会话 id。
- **附件**：文本文件按原文读取并作为 content part 发送；图片、音频等其他文件在浏览器内读成 data URL。预估体积会超出 10 MiB 请求上限的文件在读取前就地拒绝，发送前还会对完整 JSON 请求体（含历史与 Base64）做精确复检。
- **多模态输出**：文本按安全 Markdown 渲染；图片、音频、视频与文件使用原生播放器或下载链接；未知 part 折叠为可检查的 JSON。模型提供的 HTML 只作为文本显示，活动 URL scheme 被丢弃，不会执行。
- **仅内存**：对话与附件只存在于页面中，刷新即清空，服务端不保存聊天历史与上传文件。

### 编辑区与执行区

路由页分为两个区域。

**编辑区** —— 画布、节点库、检查器、校验：

- 从节点库拖拽建节点、平移缩放；自动整理与撤销重做直接放在顶栏。
- 类型化连线；数值输出拖入输入槽位时生成默认条件。
- 每个输入槽位是一个 OR 输入，各自持有边条件。
- 输出拖到空白处会打开兼容节点选择器；点选后在该位置创建节点并自动连线（Esc 取消）。
- 生命周期徽标只显示四种状态：运行中、有未保存修改、未启用、草稿未保存。已保存但未启用的组即使有本地改动也显示“未启用”（未启用优先），“草稿未保存”只用于从未保存的新草稿。
- 图设置里是**主 KEY 绑定**（`root_token_id`，从 token-factory 令牌选择器选取），取代已删除的部门映射。检查器的“应用”只提交到本地草稿；写服务端的动作都在顶栏。
- 目标卡片显示展示名、唯一绑定的模型、兜底角色与优先级。v7 中多模型 target 不可表达。

**执行区** —— 停靠在画布下方：

- 输入框、样例提示词、运行按钮，以及**检查路由**：检查针对当前草稿——已存画布（经其 `tree_id`，继承已存主 KEY 绑定）或给定的 `root`——绝不触碰粘性、inflight 与上游模型。请求必须携带完整严格 `request_facts` 对象。
- 结论：最终目标、模型、候选与优先级、选择原因、波次与调用次数，以及草稿的 `tree_id` / `tree_revision` / `snapshot_revision`。
- 执行轨迹：每波一张命中条件卡片，以及完整请求时间线。

检查路由按波次高亮命中路径，并可“按波次整理”节点；画布保留回放，因为检查描述的就是当前草稿。点击轨迹行会把画布定位到对应连线或节点；编辑入口位于画布与检查器。

![检查路由回放](assets/routepilot/zh/try-run.png)

### 计算日志

![计算日志](assets/routepilot/zh/logs.png)

计算日志是外围的**易失内存缓存**：内核每次真实决策都产出一条完整的 schema-5 `routepilot.decision` 事件（best-effort），外围校验后在两个预算内保留最新事件——默认 **100 条且 64 MiB** 编码字节（可用共享 `core.json` 的 `logging.cache_limit` / `logging.cache_bytes_limit` 配置）。任一预算超限都会淘汰最旧事件。不写 SQLite、重启不恢复、淘汰即终结——被挤掉的事件回放返回 404。

每条事件都是自包含的：`schema_version`（`5`）、`event_type`（`routepilot.decision`）、`id` / `ts`、请求事实（分析输入、请求模型、令牌 id/名称、会话哈希、严格 `request_facts` 对象）、**本次实际使用的完整图文档**（含非密钥运行配置）、决策值（状态、逻辑/真实模型、目标、选图与选路原因、兜底、粘性、策略路径、推理、耗时、波次数）、JEV 事实与答案、完整回放 trace（事件带 `wave`）与节点标签。事件不含 Provider Key、JEV Key、`Authorization`，也不含原始 `messages`；任何层级出现 `api_key`/`authorization`/`key_present`/`key_source` 之类键名（忽略大小写与分隔符）即整条拒绝。事件只记录决策本身——绝不记录网关渠道/计费、模型上游状态或 Token 用量。

展开行按阶段呈现计算过程：输入准备、初始计算、逐轮 JEV、候选与最终选择、模型调度。耗时只统计决策阶段（进入内核到选出模型），不含上游生成。`routing_error` 事件保留失败前的部分过程，并仍内嵌已选中的图；选图之前因参数非法被拒绝的请求不会产生可回放事件。

回放页面与以前完全一致：`routing.html?request=<决策 id>` 通过既有 `controller.loadTree()` / `rebuildTryRun()` 路径读取该事件自己的 `graph` 与 `trace`。由于图内嵌在事件里，事后修改或删除当前图不会改变仍保留的回放。每个列表/回放载荷都带显式的 `can_replay` 能力标记：保留的 schema-5 事件为 `true`，恢复的 schema-6 little 记录为 `false`（没有内嵌图，回放返回 404）。列表请求走 `GET /admin/requests/recent`（摘要 + 缓存 `window` 元数据——绝不下发整图），单行展开走 `GET /admin/requests/{id}/detail`，单条回放走 `GET /admin/requests/{id}/replay`。保留窗口还可以导出为规范 VictoriaLogs NDJSON（`POST /admin/requests/export`）。

### 决策事件与日志配置

内核通过自己的 `config.json` 决定事件去向；外围通过**同一份**文件决定日志后端：

- `logging.type = "routepilot"`（standalone 形态的默认值）：内核异步把事件发到 `logging.url`（外围内部接收口），`timeout_ms` 默认 1000。投递是 best-effort：有界队列、短超时、丢弃计数只用于观测，失败绝不影响决策响应。
- `logging.type = "disabled"`：显式不输出事件。决策照常工作，不保留任何事件副本。
- `logging.store = "memory"`（默认）：外围只保留有界内存缓存。
- `logging.store = "victorialogs"`：额外启用有界后台投递到 VictoriaLogs，以及一次性启动恢复把远端窗口并回缓存。`logging.victorialogs` 含 `url`、`timeout_ms`、`level`（`full` = schema 5，`little` = schema 6；默认 `full`）与 `max_line_size_bytes`。VictoriaLogs 凭据只来自 `ROUTER_VICTORIALOGS_USERNAME` / `ROUTER_VICTORIALOGS_PASSWORD`——绝不写进 `core.json`。这些字段是 Console 独占的；内核忽略它们。
- 远端行超限只丢远端任务（计数 + 告警）；内存事件保留，绝不截断、绝不自动转 little。
- **真实实例验证边界：** VictoriaLogs 的 live 测试只在设置 `ROUTER_VICTORIALOGS_TEST_URL` 时执行；未设置时套件把外部环境报告为**未验证**。mock 结果绝不冒充真实实例验证。

## 决策图

### 节点

| 类型 | 用途 | 输入 | 输出 |
|---|---|---|---|
| `start` | 请求入口，恒为真 | — | 布尔 |
| `question` | 决策服务问题：`choice`、`noul`、`score`，或实验 `agent` | 槽位 `in_1..in_n`（OR，任一为 true 即激活；类型由入边源端口决定） | choice：`prob.*`、`selected.*`、`p_top`、`margin`；noul：`yes`、`no`；score：`value`；agent：`yes`、`no`（布尔，互补） |
| `logic` | 三值逻辑门：`and`、`or` | 槽位 `in_1..in_n`，每槽一条边条件，至少两条 | 布尔 |
| `condition` | 输入条件：时段或文本关键词 | — | 布尔 |
| `target` | 模型目标：**恰好一个模型**、推理档位、优先级 | 槽位 `in_1..in_n`（OR） | — |

实验 `agent` 节点用服务端固定判定指令（该请求是否属于 Agent 工作流？）按 `noul` wire 类型询问决策服务；`has_tool_history` 只作为机器证据附加，绝不直接映射为是/否。画布不暴露它的提示词编辑。

### 条件

条件挂在边上：

```json
{
  "id": "e-cap-strong-and-power",
  "source": "capability",
  "source_port": "prob.strong",
  "target": "and-power",
  "target_port": "in_1",
  "condition": { "op": "gt", "value": 0.65 }
}
```

| 上游输出 | 条件 | 求值 |
|---|---|---|
| 数值 | `gt` / `gte` / `lt` / `lte` / `eq` / `neq` + 有限阈值 | 数值比较；unknown 按 unknown 传播 |
| 布尔 | `null`（等价 `= true`）或 `{ "op": "is", "value": true \| false }` | 布尔期望 |

- 槽位本身不声明类型：合法性只看源端口是数值还是布尔；数值输出可接任意槽位，只要该边带比较条件。
- 一个输出可接入多个槽位，每个槽位保留各自条件。
- AND 门的两个槽位可表达区间，例如 `> 0.3` 与 `< 0.8`。
- 每个输入槽位只接一条边；槽位编号稳定，释放后可复用。
- `and` / `or` 至少两个槽位。问题与目标的槽位为 OR（true 才激活，unknown 不激活）。
- 反向判断使用布尔输出取反，或使用数值比较的反向算子；不提供独立 NOT 节点。

### 执行规则

- 问题按波次执行，一波即一次决策服务调用；同一问题在一次请求里最多执行一次。
- 失败波次不写入任何端口，并清空此前所有波次累积的全部候选，然后进入兜底。
- 目标优先级唯一，数值大者胜出；候选排序的次键是 target id 字典序。
- `error_fallback` 同时处理「正常运行但无激活目标」与「决策调用失败、超时或返回非法答案」。
- 兜底引用必须指向存在的目标，且豁免 start 可达性校验；**其余所有节点必须从 `start` 可达**（浮空 condition 以 `node_unreachable` 拒绝；v6→v7 迁移会自动为它们接上 start 边）。

### 限额

| 项目 | 上限 |
|---|---:|
| 节点 | 200 |
| 连线 | 400 |
| 问题节点 | 32 |
| 问题链深度 | 8 波 |
| 单选问题选项 | 255 |
| 打分条件 | 2–10 个有限数值 |

### 图文档

v7 文档就是完整、可移植的画布：生命周期标记（`enabled`/`default`）、主 KEY 绑定（`root_token_id`）、可选 `description`、图结构加四个必填运行字段。生命周期持久化在每份文档里——不再有 `current` 指针。新建与复制的文档一律以 `enabled: false, default: false` 保存；导入只替换草稿内容、不改生命周期。通过生命周期 API 启用的第一张图会自动成为默认图。

```json
{
  "kind": "sr-routing-graph",
  "version": 7,
  "name": "示例画布",
  "description": "",
  "root_token_id": 0,
  "enabled": false,
  "default": false,
  "timezone": "Asia/Shanghai",
  "sticky": { "enabled": true, "ttl_seconds": 1800 },
  "root": {
    "id": "root",
    "type": "graph",
    "error_fallback": "safe-target",
    "nodes": [
      { "id": "start", "type": "start", "title": "开始" },
      { "id": "safe-target", "type": "target", "priority": 1,
        "models": [ { "model": "qwen3-8b", "reasoning": null } ] }
    ],
    "edges": [
      { "id": "e-start-safe", "source": "start", "source_port": "out",
        "target": "safe-target", "target_port": "in_1", "condition": null }
    ]
  },
  "backends": {
    "providers": [
      { "name": "local", "base_url": "http://127.0.0.1:8000/v1",
        "key_env": "LOCAL_API_KEY", "reasoning_format": "openai" }
    ],
    "models": [
      { "id": "qwen3-8b", "upstream": "qwen3-8b", "provider": "local", "profile": {} }
    ]
  },
  "jev": null,
  "jev_window": { "input_tokens": 1024, "context_tokens": 4096 },
  "time_periods": []
}
```

只接受 `sr-routing-graph` v7。v6 及更早的文档、非 v7 的 `kind`、未知节点类型，以及未知的 envelope/节点/边字段，都会在覆盖草稿或已发布快照之前被拒绝；只带部分（或完全不带）四个运行字段的文档、`default: true` 而 `enabled: false`、带 `departments` 字段（v7 已删除）或 target 带多于一个模型的文档同样被拒绝。解析失败（未知字段、类型错误、缺字段）以 `graph_parse_error` 返回；start 数量、端口/槽位、环、可达性、优先级与兜底等结构问题返回各自的 Issue code。控制台在导入时执行同一套校验。`jev: null` 在结构上始终合法；含问题节点的图在启用校验时会因 `decision_service_unavailable` 被拒绝。

`root_token_id` 是 `[0, 2^31-1]` 的 JSON 整数；`0` 表示未绑定，只对停用草稿合法。启用图必须携带正整数 `root_token_id`，且在所有启用图中唯一（路由集不变量 `root_token_id_required` / `root_token_conflict`）。绑定参与 `tree_revision`；`description` 不参与。

生命周期规则见[多图路由集](#多图路由集)：有启用图时恰好一张默认图；零启用图为合法空路由集；停用默认图而仍有其它启用图返回 `409 default_graph_required`。

完整字段表、问题码与执行细节见[决策图规范](docs/决策图规范.md)。

四个运行字段见下表与规范文档。每份已保存画布都内嵌它们——`backends`（提供方 + 模型）、`jev`（所选托管服务档案，只有没有问题节点时才为 `null`）、`jev_window`（该服务的窗口）与 `time_periods`——只带其中一部分的文档被拒绝；不存在从数据库补齐缺字段的回退。密钥与派生密钥字段（`api_key`、`authorization`、`key_present`、`key_source`，忽略大小写与 `-`/`_`）出现在运行字段任意层级都会被拒绝。图内嵌的 `jev.key_env` 在 v7 是固定为空串的 schema 形状字段：它不再参与凭据解析（见[决策服务（JEV）](#决策服务jev)）。

`tree_revision` 是 `{root_token_id, timezone, sticky, root}` 加四个运行字段的 canonical JSON 的 SHA-256：节点按 id 排序，边按 `(target, slot, source, source_port)` 排序。Python 与控制台产生同一 canonical 形式；控制台用它判定编辑类型，`tree_revision` 由服务端计算。展示变化与生命周期都不影响该值：节点标题、坐标、节点/边数组顺序、边 id，以及 `id`、`name`、`description`、`enabled`、`default` 都被排除。问题选项、评分档位、`target.models`、提供方/模型目录与时段数组的顺序**参与**该值——它们改变运行行为。

## 多图路由集

每个决策组都是带 `root_token_id`、`enabled`、`default` 的一份 v7 JSON 文件；磁盘文件是生命周期的唯一来源（没有 `current` 指针）。所有**启用图**组成已发布路由集：

- **快照集**：载入时所有启用图一起校验并编译。任一启用图不可用就跳过整个发布：已有一份成功发布的路由集时它继续服务，`/readyz` 报告 `stale: true` 并给出 `last_load_error`；从未成功发布过则 `/readyz` 未就绪（503）。
- **唯一默认图**：有启用图时恰好一张默认图。通过 API 启用的第一张图自动成为默认图；之后再启用别的图不改变默认图。`POST /admin/trees/{id}/default` 原子切换默认图。默认图之外仍有启用图时停用默认图返回 `409 {"detail":{"code":"default_graph_required","tree_id":"…"}}`；停用最后一张启用图后路由集为空——`/readyz` 仍就绪，`/v1` 返回 `503 no_active_tree`。
- **主 KEY 绑定**：启用图的 `root_token_id` 必须为正整数且在启用图之间唯一。可信内部请求解析出的 root 命中绑定时由该图服务；未绑定令牌（或任何公开 `/v1` 请求）使用默认图。已删除的 `departments` 映射没有别的替代，只有这个绑定：v7 不存在按部门选图。
- **公开数据面只用默认图**：`POST /v1/chat/completions` 永远使用默认图，并拒绝客户端选图头（`x-sr-token-id` / `x-sr-parent-token-id` / `x-sr-token-name` → `400 token_header_not_allowed`）与已退役的 `x-sr-department` 头（`400 department_removed`）。Auto 路由用 `x-sr-tree-id` 与 `x-sr-graph-selection`（`token` / `default`）报告选中的图。
- **生命周期是服务端状态**：新建与复制的文档一律保存为 `enabled: false, default: false`。导入只替换草稿。只有专用端点能改生命周期；普通保存可以改 `root_token_id`/`description`，但永远写不了 `enabled`/`default`。
- **路由集 revision**：`snapshot_revision` 是 canonical `{default_tree_id, root_token_tree_ids, 每图 snapshot_revision}` 的 SHA-256；`route_fingerprint` 覆盖启用图 id、默认标记与文档哈希，所以只改草稿永远不会触发重载。两者与 `default_tree_id`、`enabled_tree_ids` 一起暴露在 `graph_status`（`/readyz` 对象与每个决策组列表响应）。

## 模型与推理

![模型](assets/routepilot/zh/models.png)

决策图引用的模型槽位映射到上游模型 id 与提供方。**一个 target 恰好一个模型**——v7 在解析期拒绝多模型 target，离线 `migrate_graphs_v7_single_model.py` 也只能通过逐项显式选择收敛遗留多模型文档（绝不随机保留第一个）。**数据库目录**（外围 SQLite）是控制台下拉框与固定模型直连的管理事实源；**每张启用图内嵌的画布运行配置**是内核决策的唯一事实源。外围通过 `router/upstream/execution.py` 把内核决策与自己目录组合——执行目录里缺少该逻辑模型、或目录提供方/base_url 与内核决策不一致时返回 503 `execution_catalog_mismatch`，不调用任何上游。

提供方定义 OpenAI 兼容 base URL、API Key 环境变量与推理方言。模型 profile 声明：

- 是否支持推理及默认档位；
- `off`、`on`、`minimal`、`low`、`medium`、`high`、`xhigh`、`max` 的档位到协议拼写映射；
- 能力说明与目录元数据。

推理方言：OpenAI、DeepSeek、Qwen、Qwen chat template、OpenRouter、Z.ai、Together、string-thinking、Ant Ling。请求了不支持的档位时不注入推理，响应头携带 `x-sr-reasoning-warning`。

`GET /admin/models` 返回的 `profile` 为 JSON 对象；数据库以 JSON 文本存储。控制台与管理目录接口永远只读 SQLite——不会投影任何启用图的画布，目录写也不会自行重写任何画布。保存画布时才**选择**模型：所选模型及其提供方被加入快照；快照里已有同 ID 模型时，普通 target 编辑不会覆盖它（差异由检查提示报告，只有显式刷新或确认后的目录同步才会替换）。

提供方 API Key 从不出现在响应中：投影只暴露 `key_present` 与 `key_source`（`stored` / `env` / `none`）。

删除或更新仍被已保存画布引用的模型/提供方是两步操作：第一次写入返回 409 `impact_confirmation_required`，携带每幅受影响画布与其当前 `document_sha256`；确认后的重试只同步这些画布（一个条件内核批次，然后 SQLite 提交——见架构边界）。被 target 引用的模型删除时必须提供替代模型；被数据库模型或画布模型引用的提供方删除永远被拒绝（`provider_referenced`）。

一项值得知道的升级前数据检查：Python 的 JSON 读取器接受 `NaN`/`Infinity`，旧 `models.profile` 行可能存有非 JSON 数值。严格的目录响应随后会 500（需要重新投影该行的确认同步返回 422），而 `/admin/try` 的差异检查不受影响。用 `sqlite3 router.db "SELECT id, profile FROM models WHERE json_valid(profile) = 0;"` 定位候选行，升级前通过 `PUT /admin/models/{id}`（或备份后直接 SQL，作为最后手段）修好这些行。

## 决策服务（JEV）

![决策服务（JEV 目录）](assets/routepilot/zh/jev.png)

决策服务提供 `POST /v1/systemone`，常见部署为 NeoHorse 或 vLLM。v7 起服务目录由**内核托管**：它位于内核 PVC 根目录的 `jev-services.json`（目录 kind `routepilot-jev-services`，version 1），控制台页面只做代理，外围没有 JEV 客户端、没有 JEV 表、也没有任何密钥材料。

- **目录条目字段。** `id`、`token_id`、`model`、`timeout_seconds`、`state_template`、`input_tokens`、`context_tokens`——加上内核按自己的 token-factory 配置生成的 `base_url`。**没有密钥字段，也没有地址输入**：`api_key`、`key_env`、`authorization` 都是未知字段（422），服务级 `instructions` 已不存在。
- **Key 只来自 token-factory，且只按 `token_id`。** 目录保存选中的 token-factory 令牌 ID；内核在**快照构建时**经 token-factory 管理 API（`POST /api/v1/api-gateway/token/{id}/key`）取明文 Key，Key 只存在于该次构建的内存 `JevSettings` 中。没有 JEV Key 环境变量、没有 SQLite 存储、没有控制台输入、没有任何环境回退。图选择一个服务（`jev.id`）并内嵌七个可写的 v7 快照字段；`token_id` 永不进入图 JSON。
- **token-factory 未配置与不可达是不同语义。** 未配置 base URL/管理令牌时，启用/换绑**跳过远端资格校验**（root 存在性、`auto`、模型集合），但仍要求正整数且唯一的 `root_token_id`；内部身份解析与托管 JEV 操作 fail closed，返回 503 `token_factory_not_configured`；控制台令牌目录优雅降级（200 + `configured: false`），没接 token-factory 的健康部署不会冒 5xx。一旦已配置但不可达，所有需要它的操作**fail closed**（503 `token_factory_unavailable`）：身份解析绝不静默落到默认图，任何操作也绝不回退旧凭据或默认图。
- **测试连接**在内核执行：控制台把草稿（非密钥字段 + `token_id`）代理到内核 `POST /internal/v1/jev-services/test`，内核为该草稿的 `token_id` 现场取 Key 并运行标准探针——固定客服工单，用一个 `choice`（团队）、一个 `noul`（紧急度）、一个 `score`（严重度）作答。响应携带下游状态码、request id 与脱敏原文；Key、`Authorization` 与管理凭据绝不出现在其中。新服务无需先保存即可试连。
- 删除仍被图引用的服务会被拒绝（`jev_service_referenced`）——绝不自动从图里清空；更新被引用的服务在影响确认后同步受影响图（JEV 档案 + 窗口）。只改 Key（`token_id`）不改图字节，但改变目录 revision 与组合发布指纹。

## 账号与运维

- 邮箱口令登录，scrypt 哈希，不透明 bearer 会话——全部在外围。内核没有登录、人员、会话或 `/admin/*` API。
- `admin` 可编辑图（经内核代理）、模型、提供方、JEV 服务目录与用户；`viewer` 只读。
- 最后一个启用的管理员不能被降级、停用或删除。
- 用户与配置变更写入外围审计日志。
- 图文件以 SHA-256 内容寻址，用于保存冲突与重载校验；图存储不保留版本历史。历史回放改用每条保留决策事件内嵌的图。
- 外围控制面状态存于 SQLite（WAL，schema v8），只含人员、会话、提供方、模型目录、时段与变更记录。v8 schema **删除了**旧的 `jev_services` 表与持久 `breaker` 表——JEV 管理归内核，执行熔断是进程内状态；这次删除有门禁：首次把 v7 库迁移到 v8 时，外围会先确认内核 JEV 目录已覆盖每个旧 `jev_services` id 且内核 `/readyz` 报告就绪、非 stale 的快照，否则拒绝启动，库停在 schema v7、旧表保持完整。路由图与 JEV 目录是内核持有的 JSON 文件。
- 会话粘性与内核调度/inflight 计数为进程内状态；外围执行侧熔断器同样是进程内状态。

## 图存储（内核独占）

图**只**以 JSON 文件存储，永不进 SQLite，且只由内核写入。每个决策组是 `<graphs.directory>/graphs/{tree_id}.json` 下的一份 v7 文档；托管 JEV 目录是 `<graphs.directory>/jev-services.json`——配置的目录就是同时承载两者的 **PVC 根目录**。生命周期来自文档自己的 `enabled`/`default` 字段；没有数据库回退。每份文档**必须**自带运行配置（`backends`、`jev`、`jev_window`、`time_periods`），因为已保存画布是决策唯一的运行时来源。

- **唯一写者：内核。** 外围从不挂载或写入该目录；所有图/JEV 目录变更都经 HTTP 代理到 `/internal/v1/trees*` 与 `/internal/v1/jev-services*`。进程管理必须保证同一图目录只有一个内核写者。
- 内核在载入或发布路由集时校验并编译**每一张**启用图；任一启用图非法时跳过发布，旧的已发布路由集继续服务，`/readyz` 报告 `stale: true` 与 `last_load_error`。
- 启停、默认切换、root 换绑与目录驱动的多图更新都是原子的：条件批次暂存全部候选文件、校验结果启用集合（含 root 绑定不变量），然后一次提交并重发布完整启用集合；失败回滚整批。
- 写入通过临时文件原子替换，权限 `0600`；内核进程（镜像内 uid 10001）必须拥有该目录。
- Kubernetes：内核根目录使用一个 PVC（开源 compose 形态为 `/data/graphs`），`Recreate` 策略。Docker standalone：内核使用 named volume `core-graphs` 作为根目录，外围 SQLite 使用独立的 `console-data` 卷。
- 过期保存返回 409 `graph_conflict`；导入只改草稿。
- 内核 `/healthz` 为存活探针；`/readyz` 报告路由集就绪状态并暴露 `default_tree_id`、`enabled_tree_ids`、`snapshot_revision` 与 `route_fingerprint`；503 表示未就绪，后续重载失败会保留现有路由集并标记 `"stale": true`。外围 `/readyz` 只报告自己的 SQLite 状态——内核不可达是数据面错误而不是就绪失败，运维仍能打开控制台检查配置。

## 迁移到 v7

v4→v7 升级是有意的破坏性变更：v4 在线解析、部门选图、多模型 target、SQLite JEV 目录与任何 JEV 环境 Key 回退都**不**保留为运行期兼容路径。迁移只针对**离线副本**、**默认 dry-run**（`--apply`/`--write` 才写盘）、要求**显式映射**（绝不猜），并且必须**先备份**。按以下固定顺序执行：

```text
migrate_v4_to_v5_graphs.py        departments → 令牌 ID   （--map 部门=令牌ID、--default-token；--write）
migrate_graphs_v5_to_v6.py        令牌 ID → root_token_id （离线须 --token-root-map + --assume-valid；--apply）
migrate_graphs_v6_to_v7.py        浮空 condition 自动接 start；可达性校验（--apply）
migrate_graphs_v7_single_model.py 多模型 target → 逐项显式单模型（--map tree-id:target-id=model-id；--apply）
migrate_sqlite_jev_to_core.py     SQLite JEV 目录 → Core jev-services.json（--map service-id=token-id；--apply）
```

- **先备份。** 任何迁移步骤前，复制 SQLite 数据库（`router.db` 连同 `-wal`/`-shm`）与整个内核图目录。
- **v4→v5** 用令牌 ID 取代已删除的 `departments` 字段：每个部门都要有显式 `--map 部门=令牌ID`；缺映射、跨图令牌冲突或多默认图时整批中止（exit 2，不写盘）。仍处启用态却没有任何令牌的图需要 `--default-token`。
- **v5→v6** 把令牌解析为 root：离线运行必须提供完整 `--token-root-map` 与 `--assume-valid`（显式跳过线上资格检查）；多 root 启用图按企业规则拆分（primary 保留 id 与 default 标志，副本为 `<tree_id>-r<root>`），失败副本逐个报告。
- **v6→v7** 为每个浮空 condition 自动接 `start` 边（`e-auto-start-<cond>`），然后运行真正的 v7 结构校验器；仍有不可达节点即中止整批。保留文件权限；重复运行是 no-op。
- **v7 单模型** 收敛仍带多模型 target 的文档：**每个**多模型 target 都必须有显式 `--map tree-id:target-id=model-id` 选择。缺映射、模型不在原 target、重复冲突或结果非法时整批不写盘——该工具**绝不**随机保留第一个模型。被弃用的模型逐项列入报告供审计。
- **SQLite JEV → Core 目录**（`migrate_sqlite_jev_to_core.py`）把旧 SQLite `jev_services` 行导出为新的 `jev-services.json`：它读取数据库的**只读副本**，绝不读取或输出旧 `api_key`，`base_url` 取指定的 token-factory 地址，且每个服务都要有显式 `--map service-id=token-id`。服务级 `instructions` 不进入新目录：旧版出厂默认不算自定义指令，会静默退役；dry-run 列出每项真正自定义的指令，含自定义指令的 `--apply` 必须显式 `--confirm-retire-instructions`。输出先经 `JevServiceCatalog.from_dict` 校验才允许写盘。SQLite 侧（schema v8 删除 `jev_services`/`breaker`）在外围下次启动时执行，但必须先过迁移门禁：内核目录要覆盖每个旧 `jev_services` id，且 `/readyz` 报告 `ready: true`、没有 `stale`/`last_load_error`。校验不通过时外围拒绝启动，库停在 schema v7、`jev_services`/`breaker` 保持完整；删除完成（schema v8）后该门禁不再触发。账号、Provider、Model、时段、审计与会话保持不变。旧内存决策事件无法迁移；新缓存从空开始。
- **迁移之后**，先启动内核（挂迁移后的目录 + token-factory 环境）并等待 `/readyz` 报告 `ready: true` 且无 `stale`/`last_load_error`，再启动外围（`ROUTER_CORE_URL` + 自己的 SQLite）——仍带旧 `jev_services` 行的 v7 库只有通过这道门禁才会升级到 schema v8。然后通过控制台重新启用图。每份已存画布必须已经是完整 v7 文档；更旧的文件会被拒绝，永远不会被隐式接管或迁移。

本仓库的示例配置已经是 v7：`configs/default_routing_tree.json`、`configs/production_routing_tree.json` 与五个 `configs/cases/case-*.json` 演示案例（单模型 target、`root_token_id` 绑定、JEV `token_id` 来自案例 manifest）。`scripts/apply_default_routing_tree.py` 与 `scripts/demo/apply_cases.py` 通过管理 API 应用它们（绝不绕过影响确认；409 会打印受影响画布并停止，除非给 `--confirm-sync`）。单文件恢复流程：空数据库 + 空内核目录启动，把 JSON 导入决策组，跑检查路由，启用它（第一张启用图成为默认图），Provider Key 经外围环境/SQLite 提供——内核完全不需要 JEV Key。

## 凭据与入口

JSON 从不保存密钥，每种密钥只有一个归属与一条解析路径：

| 密钥 | 归属与解析 |
|---|---|
| Provider API Key（公开 `/v1`、固定模型直连） | **只属于外围。** 执行目录为 standalone 数据面解析它：仅当 SQLite 提供方的 `name` 与规范化 `base_url` **都匹配**内核决策时复用其已存密钥，否则为空；再取外围进程的 `os.environ[key_env]`。它绝不进入内核请求、决策事件或任何图响应。 |
| Provider 凭据（可信内部入口） | **只用网关的用户凭据。** 从 `X-RoutePilot-Authorization` 读取，原样恢复为标准 `Authorization` 调用上游；Provider 与 `base_url` 取自 `core.json` 的 provider 投影（`app.state.catalog.providers`），不是 SQLite。该入口绝不读取渠道自身的 `Authorization`，也绝不回退 SQLite/环境目录。 |
| 托管 JEV Key | **只属于内核，来自 token-factory。** 按目录 `token_id` 在快照构建时解析；明文只存活于该次构建的内存。没有环境变量、没有 SQLite、没有控制台输入、没有回退。 |

两条凭据通道是显式的、**绝不互相隐式回退**：公开请求永远借不到内部凭据，内部请求也永远借不到 Provider Key。内核两者都收不到：它的决策 DTO 只有 `{text, requested_model, request_facts}`，且绝不读取 `Authorization`——它既不能被转发，也不能进入决策事件。日志、异常、缓存键与身份缓存都不含明文 Key（身份缓存只存 SHA-256 摘要）。

## 已知限制

- **跨服务目录提交：已接受的两种双重失败边界。** 目录写先提交内核图批次、再提交外围 SQLite 行。这是**已知、已接受的边界情形，不是常见故障**（正常路径都是全有或全无：基线拒绝、校验拒绝、干净补偿）。可能出现两种不同的双重失败路径：
  - **补偿双重失败 → 503 `catalog_sync_diverged`。** 内核批次已提交，外围 SQLite 提交失败，且按新基线哈希发出的反向补偿批次也失败：SQLite 已回滚，内核保持在**已提交的候选状态**（不是半更新）。重试或继续之前，应人工核对内核图状态（把受影响画布的 `document_sha256` 与控制台影响清单比对）。
  - **已接受的提交/回滚双重失败 → 503 `graph_storage_error`**（冻结的企业 `RouteSetCommitter` 协议）。内核批次提交——或紧随其后的发布——失败，且内核自己的回滚也失败：内核返回 503 `graph_storage_error`；`CoreClient` 把该错误归类为确定的提交前拒绝，因此外围回滚 SQLite，**不**探测、**不**补偿，内核图文件可能**半更新**。文件批次恢复日志（`.routepilot-file-batch.json`）会保留，下一次内核启动会尝试恢复原始字节；若第三方改动阻碍恢复，内核拒绝启动。本迭代没有自动的跨服务核对/对账循环——这是有意的非目标。运维在目录批次写中看到 `graph_storage_error` 时，必须先**核对内核图目录状态**（把受影响画布的 `document_sha256` 与控制台影响清单比对）再重试；不能只依赖 SQLite 回滚。
- **跨服务目录提交的崩溃窗口。** 若在两次提交之间被 SIGKILL，内核图会领先 SQLite，直到下一次目录写才对齐；内核图是下一批次的基线，而对齐前 standalone 执行会以 503 `execution_catalog_mismatch` 失败关闭。
- **v7→v8 迁移门禁的范围与启动阻塞。** 门禁校验内核 JEV 目录覆盖每个旧 `jev_services` id，以及内核整体快照装配就绪（`/readyz` 的 `ready: true`、非 `stale`、无 `last_load_error`）。它不检查没有任何启用图引用的服务的 token 可达性（内核只在快照构建时为启用图引用的服务取 Key）。两次校验 GET 在 v7→v8 的 SQLite 迁移事务内同步执行，所以旧库很大时外围首次启动最多等待 `2 × ROUTER_CORE_TIMEOUT_SECONDS` 且期间持有 SQLite 写锁——这是开始服务请求前的一次性成本。
- **决策日志接收口只靠网络边界保护，但已独立监听。** `POST /internal/v1/decision-logs` 没有共享 Token，但它只由外围的独立内部监听提供（`ROUTER_INTERNAL_HOST`/`ROUTER_INTERNAL_PORT`，默认 `127.0.0.1:8402`；compose 中为容器端口 8400，永不发布），公开控制台端口对该路径返回 404。非 compose 部署必须用防火墙限制该内部端口的来源。接收口单条事件上限 1 MiB（超限 413 `request_too_large`），写入双预算缓存。
- **过期控制台会话不再自动清理。** 外围应用已不再接入旧的 `MaintenanceWorker`，过期 `user_sessions` 行会留在 SQLite，直到人工清理。
- **旧的短（非空白）管理员口令不会自动被判定为公开凭据。** 启动门（以及 `ROUTER_ADMIN_FORCE_RESET=1`）只把「公开已知（当前配置的 `ROUTER_ADMIN_PASSWORD` 除外）/ 空白 / 纯空白」口令当作已泄露（1–16 个连续空格在扫描范围内；其它空白串不在）。运维应主动轮换这类账号。
- **APISIX + newapi 部署形态不在本仓库。** 其插件契约、集群清单与验收演练由内部发行维护；本公开树提供 standalone 内核 + 外围形态与可信网关内部入口。

## 快速开始

```bash
python3.11 -m venv .venv
.venv/bin/pip install -r requirements.txt
```

**独立形态：内核 + 外围。** 内核通过 `ROUTER_CONFIG` 读取 `config.json`（可从 `configs/core.example.json` 起步——它已默认 `logging.store = "memory"`——但要把 `graphs.directory` 指向本机可写目录，并且在没有外围接收口时使用 `logging.type=disabled`）；外围需要 `ROUTER_CORE_URL` 与自己的 SQLite 路径。没有 JEV Key 需要配置——托管 JEV 按目录 `token_id` 从 token-factory 取 Key（可选；不含 JEV 的图不需要它）：

```bash
# 终端 1 —— 决策内核（默认端口 8400）
cat > /tmp/routepilot-core.json <<'EOF'
{"server": {"host": "127.0.0.1", "port": 8400},
 "graphs": {"directory": "/tmp/routepilot-graphs"},
 "logging": {"type": "disabled"}}
EOF
ROUTER_CONFIG=/tmp/routepilot-core.json \
.venv/bin/python -m router core

# 终端 2 —— 外围：公开控制台 8401 + 内部事件监听 8402
ROUTER_CORE_URL=http://127.0.0.1:8400 \
ROUTER_DB=/tmp/routepilot.db \
ROUTER_HOST=127.0.0.1 ROUTER_PORT=8401 \
ROUTER_INTERNAL_HOST=127.0.0.1 ROUTER_INTERNAL_PORT=8402 \
ROUTER_ADMIN_EMAIL='admin@example.com' ROUTER_ADMIN_PASSWORD='<strong-password>' \
.venv/bin/python -m router peripheral
```

控制台：`http://127.0.0.1:8401/console/`。完整 standalone 形态由 `scripts/docker/compose.yml` 组装（见[部署](#部署docker-compose)）。

外围进程运行**两个监听**：公开的控制台/`/admin`/`/v1` 监听（`ROUTER_HOST`/`ROUTER_PORT`），以及独立的内部监听（`ROUTER_INTERNAL_HOST`/`ROUTER_INTERNAL_PORT`，默认 `127.0.0.1:8402`），后者只提供内核事件通道的 `POST /internal/v1/decision-logs` 与 `/healthz`。compose 中内部监听是容器端口 8400，**不发布到主机**；内核应指向 `http://console:8400/internal/v1/decision-logs`。本机形态则把内核 `logging` 块设为 `{"type": "routepilot", "url": "http://127.0.0.1:8402/internal/v1/decision-logs", "timeout_ms": 1000}`。非 compose 部署必须用防火墙把内部端口限定为只允许内核主机访问。

**首次部署默认写入 `admin@test.com` / `1qaz@WSX`。** 不设置 `ROUTER_ADMIN_EMAIL` / `ROUTER_ADMIN_PASSWORD` 时，任何绑定（包括容器里的 `0.0.0.0`）都直接使用这组默认值，compose 形态同样有默认值。非 loopback 绑定下只守卫口令的**形状**：空、纯空白或短于 8 个字符会拒绝启动（与用户 API 共用 `router/password_policy.py`）。私有部署可显式覆盖这两个变量；若旧库仍接受**不是**当前 `ROUTER_ADMIN_PASSWORD` 的公开/空白口令，启动会被拒绝，操作员可本机改密，或显式授权 `ROUTER_ADMIN_FORCE_RESET=1` 把这些账号批量重置为 `ROUTER_ADMIN_PASSWORD` 并吊销会话。该检查是**严格只读 preflight**，位于破坏性的 schema 迁移（v6→v7 与带门禁的 v7→v8）**之前**：被拒绝的启动不会动旧库。

**只部署内核（接可信网关）。** 无 SQLite、无控制台、无模型上游、无决策日志接收端。使用 `logging.type=disabled` 的 `config.json`，图目录挂持久卷；可选配置 token-factory 环境以支持托管 JEV 与 root 身份：

```bash
ROUTER_CONFIG=/etc/routepilot/config.json \
.venv/bin/python -m router core
```

外围首次对空用户表启动时写入管理员账号。空图目录是合法的空路由集：内核 `/readyz` 就绪，但在启用图之前决策会返回 503 `no_default_tree`/`no_active_tree`。通过控制台新建或导入画布后再启用；第一张启用的图成为默认图。v4 及更早的既有部署请先读[迁移到 v7](#迁移到-v7)。

## 部署（Docker Compose）

v7 standalone 部署是 `scripts/docker/compose.yml` 的双服务 compose：

- **`core`** —— 决策内核。只读挂载 `core-config.json` 与 **`core-graphs` 卷到 `/data/graphs`**，该卷就是 Core PVC 根目录：图 JSON（`graphs/`）与托管 JEV 目录 `jev-services.json` 都在这一个卷下。token-factory 管理凭据来自环境（`ROUTER_TOKEN_FACTORY_BASE_URL` / `ROUTER_TOKEN_FACTORY_ADMIN_TOKEN` / `ROUTER_TOKEN_FACTORY_ADMIN_USER_ID`）；部署中**任何地方都没有 JEV Key**。
- **`console`** —— 控制台/SQLite/standalone 数据面。只读挂载**同一份** `core-config.json`（日志存储，以及只供可信内部入口使用的 provider 投影——v7「与内核同一份 core.json」模型；公开 standalone 数据面、时段与 `/try` 漂移提示使用外围 SQLite 目录）与自己的 `console-data` 卷（SQLite）。它运行两个监听：公开监听**只发布到宿主回环**（默认 `127.0.0.1:8401`），内部事件接收监听是容器端口 8400、**永不发布**。
- **升级仍带旧 JEV 行的 v7 库。** 先启动 `core`（迁移后的目录 + token-factory 环境），等 `GET /readyz` 报告 `ready: true`（非 `stale`、无 `last_load_error`）且目录覆盖每个旧 `jev_services` id，再启动/重建 `console`。在验证通过之前，外围首次启动会拒绝删除旧表并退出——compose 下表现为重启循环，Core 就绪后即结束。已是 schema v8 的库不会再触发该门禁。
- **可选 VictoriaLogs** —— profile 门控的 `victorialogs` 服务（`docker compose --profile victorialogs up -d`），自带卷。随仓库提供的 `configs/core.example.json` 默认 `logging.store = "memory"`（安全、无外部依赖），并包含可选的 `logging.victorialogs` 块，指向中立的 compose 服务名 `http://victorialogs:9428`；内核忽略这两者。启用方式：**在 `core-config.json` 的 `logging` 块内**设置 `"store": "victorialogs"`，启动该 profile 服务，并仅在存储需要 Basic auth 时设置 `ROUTER_VICTORIALOGS_USERNAME`/`ROUTER_VICTORIALOGS_PASSWORD`。默认 `docker compose up` 不依赖它。
- **密钥** —— token-factory 管理凭据与管理员账号经环境从 shell/CI 密钥库注入（`env.compose.example` 记录全部变量，只含非秘密值）。token-factory base URL 为空即「未配置」：令牌目录与托管 JEV 取 Key 返回 503，不含 JEV 的图照常服务。
- **`docker-build.sh` 守卫** —— 发布镜像只能从干净的 `main` 检出版本构建：脚本在任何 rsync/SSH 步骤之前拒绝离分支、脏工作区或存在未跟踪运行时源（`router/`、`configs/`、`scripts/docker/`、`scripts/apply_default_routing_tree.py`）的构建。镜像从锁定的 `requirements.lock` 安装依赖。

```bash
cp scripts/docker/env.compose.example .env   # 然后修改非秘密值
docker compose --env-file .env -f scripts/docker/compose.yml up -d
```

## 配置项

**内核**由 `config.json` 配置（路径经 `ROUTER_CONFIG`，默认 `config.json`）。配置不含任何密钥值。残留的 `jev` 段会让内核**拒绝启动**（JEV 目录已迁到 `jev-services.json`）——运维必须显式删除它：

```json
{
  "server": {"host": "0.0.0.0", "port": 8400},
  "graphs": {"directory": "/data/graphs"},
  "logging": {
    "type": "routepilot",
    "url": "http://console:8400/internal/v1/decision-logs",
    "timeout_ms": 1000
  }
}
```

示例地址指向 compose 中 peripheral 服务的**内部**监听（`console:8400`），与 `configs/core.example.json`、`scripts/docker/core-config.json` 一致；该容器端口永不发布。本机快速开始形态下外围内部监听默认为 `127.0.0.1:8402`，应使用 `http://127.0.0.1:8402/internal/v1/decision-logs`；公开的 8401 控制台端口对该路径返回 404。没有可达接收口时保持 `logging.type=disabled`。

`configs/core.example.json` 随仓库默认 `logging.store = "memory"`——安全、不依赖外部服务——并保留可选的 `logging.victorialogs` 块，指向中立的 compose 服务名 `http://victorialogs:9428`（超时 3000 ms、客户端单行预算 256 KiB、level 为 `little`）。要启用 VictoriaLogs，**在 `logging` 块内**（不是顶层）设置 `"store": "victorialogs"`，启动 `victorialogs` profile 服务，并只通过 `ROUTER_VICTORIALOGS_USERNAME` / `ROUTER_VICTORIALOGS_PASSWORD` 提供凭据。

| 内核 `config.json` 字段 | 默认值 | 说明 |
|---|---|---|
| `server.host` / `server.port` | `0.0.0.0` / `8400` | 内核监听地址/端口 |
| `graphs.directory` | `./routing-graph` | **唯一**图/JEV 目录根；内核是其单写者（`graphs/` + `jev-services.json`；compose 为 `/data/graphs`） |
| `logging.type` | `disabled` | `routepilot`（发往外围接收口）或 `disabled`；`jev` 段被拒绝 |
| `logging.url` | — | 事件接收地址；`logging.type=routepilot` 时必填（http/https） |
| `logging.timeout_ms` | `1000` | 单条事件 HTTP 超时，范围 1–10000 |
| `logging.store` | `memory` | Console 侧日志后端：`memory` 或 `victorialogs`（内核忽略该项与 `victorialogs` 块） |
| `logging.cache_limit` / `logging.cache_bytes_limit` | `100` / `67108864` | Console 缓存双预算（条数 / 编码字节） |
| `logging.victorialogs.*` | — | Console 独占：`url`、`timeout_ms`、`level`（`full`/`little`）、`max_line_size_bytes`；凭据绝不写在这里 |

内核环境变量：`ROUTER_CONFIG` 加 token-factory 管理面——`ROUTER_TOKEN_FACTORY_BASE_URL`、`ROUTER_TOKEN_FACTORY_ADMIN_TOKEN`、`ROUTER_TOKEN_FACTORY_ADMIN_USER_ID`、`ROUTER_TOKEN_FACTORY_TIMEOUT_SECONDS`（全部可选；base URL 为空 = 未配置）。内核不识别 `ROUTER_HOST/PORT/DB/GRAPH_DIR`，不打开 SQLite，也**不读取任何 JEV Key 变量**。

**外围**使用环境变量（外加经 `ROUTER_CONFIG` 的同一份 `core.json`：可信内部入口的 provider 投影与日志存储；公开数据面、时段与漂移提示来自自己的 SQLite 目录）：

| 环境变量 | 默认值 | 说明 |
|---|---|---|
| `ROUTER_CORE_URL` | `http://127.0.0.1:8400` | 内核地址（图/JEV 管理与决策） |
| `ROUTER_CORE_TIMEOUT_SECONDS` | `60` | 内核 HTTP 超时 |
| `ROUTER_DB` | `router.db` | 外围 SQLite：人员、会话、提供方、模型目录、时段、变更记录 |
| `ROUTER_CONFIG` | `config.json` | 与内核同一份 core.json：可信内部入口的 provider 投影 + 日志存储 |
| `ROUTER_HOST` / `ROUTER_PORT` | `127.0.0.1` / `8400` | 外围公开监听：控制台、`/admin`、`/v1`（compose 只发布 `127.0.0.1:8401`） |
| `ROUTER_INTERNAL_HOST` / `ROUTER_INTERNAL_PORT` | `127.0.0.1` / `8402` | 内核事件接收专用内部监听：只有 `/internal/v1/decision-logs` 与 `/healthz`，永不发布（compose：容器端口 8400） |
| `ROUTER_TOKEN_FACTORY_BASE_URL` / `ROUTER_TOKEN_FACTORY_ADMIN_TOKEN` / `ROUTER_TOKEN_FACTORY_ADMIN_USER_ID` | 空 / 空 / `0` | 控制台令牌目录与 root 资格校验用的 token-factory 管理面；为空 = 未配置（端点按操作语义降级或 503） |
| `ROUTER_VICTORIALOGS_USERNAME` / `ROUTER_VICTORIALOGS_PASSWORD` | 空 | VictoriaLogs Basic auth，仅在 `logging.store=victorialogs` 时读取；绝不进 core.json |
| `ROUTER_USER_AUTH` | `true` | 控制台登录开关 |
| `ROUTER_ADMIN_EMAIL` / `ROUTER_ADMIN_PASSWORD` | `admin@test.com` / `1qaz@WSX` | 首次启动的管理员账号；内置默认值在所有绑定上都可用，私有部署请覆盖两者；非 loopback 绑定下口令仍需至少 8 个字符且不能是纯空白 |
| `ROUTER_ADMIN_FORCE_RESET` | `false` | 显式授权一次性、整批原子的重置：仍接受「非当前 `ROUTER_ADMIN_PASSWORD` 的公开口令」、空口令或纯空格口令的既有 active 账号改为 `ROUTER_ADMIN_PASSWORD` 并吊销其会话；仅非 loopback 绑定生效 |
| `ROUTER_SESSION_TTL_HOURS` | `168` | 控制台会话有效期 |
| `ROUTER_IMAGE_UPSTREAM_TIMEOUT_SECONDS` | `300` | 同步图片生成的上游超时（1–3600） |

外围进程**不持有任何 JEV Key，也没有 JEV 客户端**：JEV 管理代理到内核，内核唯一的 Key 来源是 token-factory。已退役的 `ROUTER_JEV_URL`、`ROUTER_JEV_MODEL`、`ROUTER_JEV_TIMEOUT` 与 `ROUTER_SESSION_MAX_ENTRIES` 会被忽略——没有任何 `Settings` 字段读取它们。`ROUTER_GRAPH_DIR` / `ROUTER_GRAPH_WRITER` 则会在启动时被**显式拒绝**：外围不再读写图文件，请改为在内核 `core.json` 配置 `graphs.directory`。

## API

完整字段、请求/响应示例与影响确认流程见[后端接口说明](docs/后端接口说明.md)。

- **内核：** `POST /internal/v1/route-decision`、`/internal/v1/trees*`（含 `PUT /trees/{id}/root-token`）、`/internal/v1/try`、`POST /internal/v1/graph-batches`、`/internal/v1/jev-services*`（含 `POST /jev-services/test`）、`/healthz`、`/readyz`。没有鉴权中间件，也没有控制台；用网络边界保护它。
- **外围：** 控制台与 `/admin/*` API（trees/JEV 代理、令牌目录、模型、提供方、时段、用户、日志）、standalone `POST /v1/chat/completions` + `/v1/images/generations`、可信内部 `POST /internal/v1/chat/completions` + `/internal/v1/images/generations`（仅 `X-RoutePilot-Authorization`），以及独立内部监听上的 `POST /internal/v1/decision-logs`。
- `/v1/*`、`/healthz`、`/readyz` 与 `/console/*` 不需要鉴权；其余 `/admin/*` 需要 `Authorization: Bearer <token>`。
- `POST /admin/login` 是唯一公开的管理面端点：用邮箱与口令换 token；会话默认 168 小时，登出、改密或删用户会吊销会话。
- `viewer` 只能读（`/admin/users*` 也不行）；所有写操作与用户管理需要 `admin`。`ROUTER_USER_AUTH=0` 时完全开放，按服务账号处理。
- 数据面错误是 `{"error":{"message":"<机器码>"}}`；管理面错误是 `{"detail": ...}`，其中图/配置校验失败为 Issue 数组。
- `POST /v1/chat/completions` 先向内核索取决策，始终按内核启用路由集的默认图路由；请求头 `x-sr-session-id` 参与粘性；客户端选图头被拒绝（`400 token_header_not_allowed`），已退役的 `x-sr-department` 头被拒绝（`400 department_removed`）。响应头 `x-sr-model` / `x-sr-selection` / `x-sr-tree-id` / `x-sr-graph-selection` / `x-sr-reasoning*` 说明内核决策。若内核决策的模型/提供方在外围目录中无法执行，返回 503 `execution_catalog_mismatch`，不调用任何上游。

| 方法与路径 | 服务 | 权限 | 用途 |
|---|---|---|---|
| `POST /internal/v1/route-decision` | 内核 | 网络边界 | 一次路由决策：真实模型、逻辑模型、非密钥提供方信息、图/推理元数据；请求体仅 `{text, requested_model, request_facts}` |
| `POST /internal/v1/graph-batches` | 内核 | 网络边界 | 外围目录写使用的原子条件多图替换 |
| `/internal/v1/trees*`、`/internal/v1/try` | 内核 | 网络边界 | 图管理与 dry-run（外围把自己的 `/admin/trees*`、`/admin/try` 代理到这里） |
| `/internal/v1/jev-services*` | 内核 | 网络边界 | 托管 JEV 目录 CRUD、影响预览与标准草稿试连 |
| `GET /healthz` / `GET /readyz` | 两者 | 公开 | 存活 / 就绪（内核：路由集 + `stale`；外围：SQLite） |
| `POST /v1/chat/completions`、`POST /v1/images/generations` | 外围 | 公开 | standalone 数据面：内核决策 → 外围 Provider Key → 模型上游；chat JSON/SSE、image 同步 JSON |
| `POST /internal/v1/chat/completions`、`POST /internal/v1/images/generations` | 外围 | 网络边界 | 可信网关入口：仅 `X-RoutePilot-Authorization`，root 身份 → 绑定图 |
| `POST /internal/v1/decision-logs` | 外围（内部监听） | 网络边界 | 内核决策事件接收口（校验、schema 5、单条 ≤1 MiB） |
| `GET /admin/requests/recent`、`/requests/{id}/detail`、`/requests/{id}/replay`、`POST /admin/requests/export` | 外围 | viewer | 内存决策日志列表/详情/回放与 NDJSON 导出 |
| `POST /admin/login` / `POST /admin/logout` | 外围 | 公开 / 登录用户 | 控制台会话 |
| `GET /admin/me`、`POST /admin/me/password` | 外围 | 登录用户 | 当前用户、修改口令 |
| `GET/POST /admin/trees`、`GET/PUT/DELETE /admin/trees/{id}` | 外围代理 | 读 / admin | 决策组；新建一律关闭 |
| `PUT /admin/trees/{id}/root-token` | 外围代理 | admin | 单张图的主 KEY 绑定 |
| `POST /admin/trees/{id}/copy`、`/enable`、`/disable`、`/default` | 外围代理 | admin | 复制与多图生命周期（第一张启用图自动默认；默认图切换） |
| `POST /admin/try` | 外围代理 | admin | 针对草稿图（已存画布或给定 root）的检查路由；要求 `request_facts` |
| `POST /admin/test/chat/completions` | 外围 | admin | 模型测试对话；`model=auto` 问内核，其他值经外围目录固定直连 |
| `GET/POST /admin/models`、`GET/PUT/DELETE /admin/models/{id}` | 外围 | 读 / admin | 模型注册表；更新/删除先返回 409 影响清单，确认后同步画布 |
| `GET /admin/model-catalog`、`POST /admin/fetch-models` | 外围 | 读 / admin | 提供方预设、上游模型发现 |
| `GET /admin/providers`、`PUT/DELETE /admin/providers/{name}` | 外围 | 读 / admin | 提供方；更新先返回 409 影响清单，仍被引用时不可删除 |
| `GET/POST /admin/jev`、`GET/PUT/DELETE /admin/jev/{id}`、`GET /admin/jev/{id}/impact`、`POST /admin/jev/test` | 外围代理 | 读 / admin | 托管 JEV 目录（内核事实源；窗口 + `token_id` 属于各服务） |
| `GET /admin/token-factory/tokens`、`GET /admin/token-factory/models` | 外围 | 读 / admin | 只读 token-factory 令牌目录（无 Key）与逐令牌可用模型 |
| `GET/PUT /admin/time-periods` | 外围 | 读 / admin | 时段 |
| `GET /admin/requests/stats`、`GET /admin/overview`、`GET /admin/changes` | 外围 | viewer | 缓存窗口统计/概览、审计历史 |
| `GET/POST /admin/users`、`PUT/DELETE /admin/users/{id}`、`POST /admin/users/{id}/password` | 外围 | admin | 用户 |

### 错误

数据面（外围 `/v1` 与内部入口）：

| 状态 | 错误 `message` | 含义 |
|---|---|---|
| 400 | `invalid_json` / `body_must_be_object` / `messages_must_be_list` / `invalid_session_id` | 请求体或会话头格式错误 |
| 400 | `token_header_not_allowed` | 客户端带了 `x-sr-token-id` / `x-sr-parent-token-id` / `x-sr-token-name` |
| 400 | `department_removed` | 请求带了已退役的 `x-sr-department` 头 |
| 400 | `invalid_decision_request` / `text_must_be_string` / `request_facts_required` / `invalid_request_facts` | 内核决策 DTO 违规（内核端点） |
| 413 | `request_too_large` | 请求体超过 10 MiB（数据面）或事件超过 1 MiB（日志接收口） |
| 502 | `upstream_error` | 上游 5xx 或网络失败 |
| 503 | `execution_catalog_mismatch` | 内核决策的模型/提供方无法用执行目录执行；不调用上游 |
| 503 | `no_valid_snapshot` | 内核从未成功装配过路由集 |
| 503 | `no_active_tree` | 空路由集：没有已启用决策组 |
| 503 | `no_default_tree` | 有启用图但缺少默认图 |
| 503 | `no_available_backend` | 所选目标的全部后端不可用 |
| 503 | `upstream_model_invalid` | 空/`auto` upstream（失败关闭） |
| 503 | `routing_failed` / `routing_invariant_violation` | 路由内部失败（内核） |
| 503 | `core_unavailable` | 外围无法连接内核 |
| 503 | `token_factory_not_configured` / `token_factory_unavailable` | token-factory 未配置 / 已配置但不可达时的身份/JEV 操作 |

管理面：

| 状态 | 错误 | 含义 |
|---|---|---|
| 401 / 403 | `unauthorized…` / `forbidden…` | 未登录 / viewer 写操作 |
| 404 | `unknown request` | 决策事件已被缓存淘汰、随重启丢失，或是 schema-6 little 记录（永不可回放） |
| 404 | `unknown tree <id>` | 内核里不存在该图 id |
| 409 | `default_graph_required` | 仍有其它启用图时停用默认图 |
| 409 | `graph_conflict` | 基线或影响清单的文档哈希已过期 |
| 409 | `impact_confirmation_required` | 模型/提供方/JEV 写入影响画布，需确认清单里的文档哈希 |
| 409 | `provider_referenced` | 提供方仍被数据库模型或画布模型引用 |
| 409 | `jev_service_referenced` | JEV 服务仍被图引用 |
| 409 | 字符串 `tree <id> already exists` | 图 id 重复（新建/复制）；`detail` 为纯字符串，无 `code` |
| 422 | Issue 数组 | 图/配置校验失败 |
| 422 | `unknown_jev_service` / `jev_token_not_found` | 图引用了未登记的 JEV 服务 / 其令牌已不存在 |
| 503 | `graph_storage_error` | 内核图存储不可读/写入失败、载入的路由集违反不变量，或目录批次的内核提交/回滚双重失败导致图文件可能半更新（恢复日志保留供下次启动恢复；见已知限制） |
| 503 | `core_unavailable` | 代理图管理时内核不可达 |
| 503 | `catalog_sync_diverged` | 内核图批次已提交，但外围 SQLite 提交**及其**反向补偿批次都失败；SQLite 已回滚，内核停留在已提交的候选状态；需人工核对内核状态（见已知限制） |
| 503 | `catalog_write_failed` | 探测证明内核未应用本批；SQLite 已回滚，可安全重试 |
| 502 | 字符串 | JEV 测试或上游模型发现失败 |

上游 4xx 响应按原状态码与响应体透传；`/admin/test/chat/completions` 另有 `404 unknown_model`、`422 invalid_model`。

配置接口：`/admin/models`、`/admin/providers`、`/admin/time-periods`。不存在通用 `/admin/settings` 接口，也不存在独立的 JEV 窗口端点：窗口属于每个托管 JEV 服务。

## 测试

```bash
.venv/bin/python -m pytest -q
node --test scripts/console_chat_test.mjs
node --test scripts/console_graph_test.mjs scripts/console_draft_test.mjs \
    scripts/console_runtime_test.mjs scripts/graph_contract_test.mjs \
    scripts/console_impact_test.mjs
npm install
npm run check:console
.venv/bin/python scripts/i18n_dead_keys.py
ROUTER_ADMIN_EMAIL=x ROUTER_ADMIN_PASSWORD=y \
  docker compose -f scripts/docker/compose.yml config
```

- `pytest` 收集 `tests/`（`pyproject.toml` 的 `testpaths`），运行单元、契约与迁移测试，不启动浏览器，也不收集 `experiments/`。真实 HTTP 验收套件：`tests/test_service_split_e2e.py`（双 app 内核+外围：图生命周期、`auto` 决策、执行、JSON/SSE、事件 → 缓存 → recent/replay → 淘汰、重启清空日志）、`tests/test_self_contained_e2e.py`、`tests/test_jev_managed_e2e.py`（托管 JEV 目录、token-factory 取 Key、标准试连）与 `tests/test_image_generations.py`。
- VictoriaLogs live 测试（`tests/test_victorialogs_live.py`）只在设置 `ROUTER_VICTORIALOGS_TEST_URL` 时执行；未设置时外部环境报告为**未验证**——mock 绝不冒充真实实例。
- 迁移测试（`tests/test_migrate_v4_v5.py`、`test_migrate_v5_v6.py`、`test_migrate_v6_v7.py`、`test_migrate_v7_single_model.py`、`test_migrate_sqlite_jev_to_core.py`）覆盖 dry-run/apply/no-op、缺映射、多 root 拆分、不可达节点、多模型 target、指令退役与重复运行。
- `node --test` 运行 ES Module 套件：图与 canonical 行为、草稿状态、图设置与影响确认用到的运行配置纯函数、跨运行时契约 fixture（`tests/fixtures/graph_contracts.json`）。
- `npm run check:console` 运行全部 Node 测试套件，并在临时数据库、模拟决策服务与模拟上游上运行 Playwright 验收矩阵。截图默认关闭，`QA_SCREENSHOTS=1` 重新生成。`QA_ONLY=<正则>` 选择用例。Chromium 不在默认缓存时设置 `CHROME=/path/to/chrome`。
- `QA_ONLY=README node scripts/console_qa/readme_shots.mjs` 用同一套 QA demo 环境（真实内核/外围、mock 上游与 token-factory、中英两套语言）重拍 `assets/routepilot/{zh,en}/` 下的 README 截图。它是手动资产工具，不属于 `npm run check:console`；`QA_ONLY=README` 只跑它自己的用例，因此概览与日志截图里就是它自己发出的确定 6 条决策（test 对话放在最后拍，不进入这份窗口）。
- `.venv/bin/python scripts/i18n_dead_keys.py` 列出控制台词典中已无页面引用的 key（存在死 key 时 exit 1），用于删除无用翻译；它是 CI lint，不属于 Playwright 矩阵。
- `docker compose -f scripts/docker/compose.yml config` 静态校验双服务部署（服务、卷、健康检查、不输出密钥值）。`ROUTER_ADMIN_EMAIL`/`ROUTER_ADMIN_PASSWORD` 缺失时使用内置首次部署默认值（compose 以 `${VAR:-default}` 插值），因此无 env 文件也能渲染；私有部署请覆盖两者。

实验代码独立运行，不进入默认套件：

```bash
.venv/bin/python -m pytest -q experiments/jev-batch/test_spike_jev_batch.py
.venv/bin/python experiments/jev-batch/spike_jev_batch.py --samples /path/to/samples.jsonl --scenario all --dry-run
```

## 项目结构

```
router/
  api/                 FastAPI 应用（core_app/create_app/create_internal_app）、路由、DTO、异常映射、代理装配、展示层
  control/             内核图/JEV 目录写、共享提交协议、跨服务目录补偿、影响清单、启用校验
  routing/
    graph/             图模型、校验、条件、编译器、求值器（定点、波次）
    service.py         粘性短路 → 求值 → 调度编排
    scheduling.py      租约获取、排除过滤、粘性写入
    affinity.py        会话粘性 LRU
    snapshot.py        不可变路由集快照装配与编译后拓扑
    route_set.py       路由集不变量：默认图与 root 令牌索引
    tree.py            树 envelope 编解码与 revision
    document.py        v7 图图文档编解码（kind/version/字段）
    request_facts.py   严格请求事实注册表（has_tool_history）
    agent.py           实验 agent 节点适配（固定指令、布尔端口）
  decision_events.py   自包含决策事件 schema 5/6、校验与投影
  decision_log_sink.py 内核 best-effort 异步事件 sink（routepilot / disabled）
  decision_log_delivery.py 外围缓存 + 有界 VictoriaLogs 投递
  decision_log_store.py 外围内存缓存（双预算）
  decision_log_store_victoria.py VictoriaLogs 传输/查询适配
  decision_log_recovery.py 一次性启动恢复（schema 5/6 合并）
  core_client.py       外围 → 内核 HTTP 客户端（决策与管理）
  core_config.py       内核 config.json 加载器（拒绝 jev 段）
  config_catalog.py    共享 core.json 目录解析（providers/时段/日志存储）
  jev/                 systemone 客户端、托管目录值对象、token-factory 取 Key、输入窗口
  upstream/            执行目录 join（两条凭据通道）、代理传输、熔断器
  store/               外围 SQLite schema v8/仓储、内核图文件 + JEV 目录仓储、文件批次
  console/             中英双语原生 ES Module 控制台（仅外围）
configs/               v7 示例决策组 + core.example.json；configs/cases/ 为五份可移植演示案例
docs/                  设计与运维记录；后端接口说明.md、决策图规范.md 为对外参考
tests/                 pytest 套件与契约 fixture
scripts/               迁移脚本、Node 契约测试、Playwright QA 与 README 截图重拍、docker 部署助手
experiments/jev-batch/ 独立 JEV 批量 spike（历史）
assets/routepilot/     README 截图
```
