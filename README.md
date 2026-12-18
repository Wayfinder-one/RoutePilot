# RoutePilot

**Natural-language-driven intelligent routing for LLM traffic.**

English | [简体中文](README.zh-CN.md)

RoutePilot is an intelligent routing system built from one repository and shipped as **two deployable services**:

- **`routepilot-core` (decision kernel)** — owns the versioned decision graphs and the managed JEV service catalog, makes every routing decision (graph execution, decision service/JEV, reasonings, session affinity) and emits one self-contained decision event per real decision. It never calls a model upstream and holds no SQLite database, console or people data. Start it with `python -m router core`.
- **`routepilot-console` (peripheral)** — the optional user-facing service: console, login/people, SQLite configuration catalog (providers, models, time periods, audit), graph- and JEV-catalog management proxy to the kernel, the standalone OpenAI-compatible `/v1` data plane and the volatile decision-event log. Start it with `python -m router peripheral`.

Deploy both for a complete standalone service, or deploy only the kernel as the decision component behind a trusted gateway. Graphs are edited, validated, dry-run, saved and enabled in the console; every graph request is authenticated by the peripheral and executed by the kernel.

**This open-source build is the full product, not the enterprise pure-API shell.** It keeps the built-in Console, login/accounts, the SQLite catalog (Provider/Model/time periods/audit), the public standalone data plane and `POST /internal/v1/graph-batches` (used by the Model/Provider impact-confirmation sync). What it shares with the enterprise build is the decision kernel: the same `sr-routing-graph` v7 graphs, the same managed-JEV/token-factory credential model, the same strict decision DTO and the same decision-event schemas.

The current graph format is **`sr-routing-graph` v7**: one main-KEY binding (`root_token_id`) per graph instead of department mappings, **exactly one model per target** (no multi-model random pick), an experimental `agent` question node, and single-root reachability (every node must be reachable from `start`). Older formats (v4 and earlier, with `departments` or multi-model targets) are rejected at parse time — they are not migrated in place; use the offline migration scripts described in [Migrating to v7](#migrating-to-v7).

![RoutePilot decision canvas](assets/routepilot/en/routing-canvas.png)

## Features

| Area | Capability |
|---|---|
| Services | Kernel (`python -m router core`) and optional peripheral (`python -m router peripheral`) from one image; the kernel owns the graph/JEV-catalog JSON and all decisions, the peripheral owns console/SQLite/execution |
| Entry points | Public peripheral `POST /v1/chat/completions` and `POST /v1/images/generations` (standalone form); trusted internal `POST /internal/v1/chat/completions` / `POST /internal/v1/images/generations` (`X-RoutePilot-Authorization` only); kernel `POST /internal/v1/route-decision`; JSON and SSE; `x-sr-model` / `x-sr-selection` / `x-sr-tree-id` / `x-sr-graph-selection` / `x-sr-reasoning*` response headers |
| Routing policy | Visual decision graph: request conditions, decision-service questions (`choice` / `noul` / `score` / experimental `agent`), logic gates, single-model targets |
| Route set | Several decision graphs can be enabled at once; exactly one default graph serves the public `/v1`; each enabled graph binds one token-factory main KEY (`root_token_id`) and trusted-entry requests are routed to the graph bound to their resolved root |
| Decision service | Managed JEV catalog on the kernel: `choice` / `noul` / `score` questions batched per wave, sent to a `systemone`-compatible service; each catalog entry selects a token-factory `token_id`, and the kernel resolves the real key only at snapshot build time |
| Target selection | Priority competition among activated targets; one fallback target `error_fallback`; **one model per target** — multi-model targets are rejected, never randomly reduced |
| Backend selection | Whole-session sticky short-circuits before graph evaluation and JEV; bounded re-decision with `X-SR-Exclude-Models`; Auto isolates circuit breaking and inflight per graph+model; fixed-model direct stays independent |
| Portable canvases | Every saved v7 canvas embeds its lifecycle markers, `root_token_id`, `description` and complete non-secret run configuration, so one JSON file restores it on an empty database |
| Check routing | `/admin/try` executes the same graph and trace format against a draft (a saved canvas or a supplied root) without touching affinity, inflight counters or upstream models; it requires the complete strict `request_facts` object; drift between the canvas and the SQLite database catalog (providers/models/time periods) or the Core-managed JEV catalog is reported as hints only |
| Operations | Volatile decision-event log (schema 5, default window 100 events / 64 MiB) with eviction/replay, optional VictoriaLogs delivery and startup recovery, confidence distribution, model/provider catalog, time periods, audit history, role-based users |
| Console | Bilingual (zh/en) native ES Modules, no build step |

## Request chains

**Standalone public entry (kernel + peripheral).** The peripheral answers the OpenAI-compatible endpoint and asks the kernel for exactly one decision:

```text
client
  → peripheral POST /v1/chat/completions        (SQLite/env Provider credentials)
  → peripheral extracts the latest user text + strict request facts
  → kernel   POST /internal/v1/route-decision   (body: text + requested_model + request_facts only)
  → peripheral rewrites the request model to the kernel's real model
  → peripheral resolves the Provider Key from its own SQLite catalog
  → model upstream
  → peripheral passes JSON / SSE through (first SSE frame carries routepilot.v1.* decision metadata)

kernel decision event → peripheral internal listener POST /internal/v1/decision-logs
                      → in-memory cache (100 events / 64 MiB by default) + optional VictoriaLogs delivery
```

The kernel boundary carries **only** `text`, `requested_model` and the strict boolean `request_facts` object — never `messages`, never a user `Authorization`, never Provider keys. The public entry always routes through the **default** graph and rejects client selection headers.

**Trusted internal entry (gateway form).** A trusted gateway (for example the token-factory `auto` channel) puts the user's original credential into the dedicated `X-RoutePilot-Authorization` header and calls the peripheral's internal chat/image entry over the cluster network:

```text
gateway (auto channel)
  → peripheral POST /internal/v1/chat/completions   (X-RoutePilot-Authorization: <original user credential>)
  → peripheral resolves the root identity from token-factory (main KEY → itself; sub KEY → parent_id)
  → kernel   POST /internal/v1/route-decision       (X-SR-Token-ID: <root>; still no messages/Authorization)
  → graph bound to that root_token_id serves the decision (unbound KEY → default graph)
  → peripheral restores the credential as the standard Authorization and calls the model upstream
```

The two credential channels are explicit and **never fall back to each other**: the public entry uses the SQLite/env Provider catalog, the trusted entry uses only `X-RoutePilot-Authorization`. Neither entry sends user credentials or `messages` to the kernel. RoutePilot performs no user-request authentication on the internal entry — its boundary is the network policy/Service in front of it; the ingress must not expose that path to untrusted sources.

Fixed-model requests bypass the kernel entirely (admin test chat). If no valid decision is produced, the data plane returns 503 and never sends `auto` upstream. The kernel never becomes a model upstream.

Steps inside every decision (executed by the kernel):

1. Pick the graph: the trusted root token selects the enabled graph bound to its `root_token_id`; an unbound token (or the public entry) uses the default graph.
2. Sticky shortcut: a valid session-affinity hit (same graph revision, same target, model still available and not excluded) short-circuits **before** graph evaluation and JEV; an invalidated entry is dropped and normal evaluation proceeds.
3. Build the single `analysis_input` once (input-window truncation); conditions and JEV both consume it.
4. Evaluate request conditions (time period, text keywords) and logic gates to a fixed point; a condition is evaluated only when a real incoming edge reaches it, at most once per request.
5. Activate the first question wave; all questions in one wave are merged into one decision-service call. A failed wave voids every candidate accumulated so far.
6. Select the highest-priority activated target; otherwise use `error_fallback`. Each target carries exactly one model.
7. Schedule: only registered, non-excluded models are eligible; `X-SR-Exclude-Models` (open breakers of the current request) bounds re-decision; every return path releases the scheduling lease.
8. Emit one self-contained schema-5 decision event (best effort) with the full graph and trace; trace events carry their `wave`.

`unknown` never activates a question or target. A numeric comparison against an unknown value stays unknown.

## Architecture

| Layer | Path | Responsibility |
|---|---|---|
| Kernel app | `router/api/core_app.py`, `router/api/routes_decision.py` | `create_core_app()`: graph management `/internal/v1/trees*`, decision `/internal/v1/route-decision`, atomic batches `/internal/v1/graph-batches`, managed JEV catalog `/internal/v1/jev-services*`, `/healthz`, `/readyz`; no SQLite/console/upstream |
| Peripheral app | `router/api/app.py`, `router/api/internal_app.py`, `router/api/routes_core_proxy.py` | `create_app()`: console, login/people, catalog APIs, graph/JEV management proxy to the kernel, standalone `/v1` data plane, trusted internal entries, token catalog; `create_internal_app()`: the kernel event-receiver listener only |
| Cross-service clients | `router/core_client.py`, `router/api/routes_v1.py`, `router/upstream/execution.py` | Kernel decision/management HTTP client; the two explicit execution-catalog channels (public SQLite vs trusted `X-RoutePilot-Authorization`) |
| Decision events | `router/decision_events.py`, `router/decision_log_sink.py`, `router/decision_log_delivery.py`, `router/decision_log_store.py`, `router/decision_log_store_victoria.py`, `router/decision_log_recovery.py` | Self-contained event schema 5/6 + validation, kernel best-effort async sink, peripheral in-memory cache (dual budget), bounded VictoriaLogs delivery and one-shot startup recovery |
| API | `router/api/` | DTO parsing, exception-to-HTTP mapping, presenters |
| Control plane | `router/control/` | Kernel graph/JEV-catalog write use cases, shared commit protocol (`route_set_commit.py`), file batches, publishing, background reload, impact lists, cross-service catalog compensation |
| Routing domain | `router/routing/` | Graph model + validation, compiled topology, evaluator (fixed point, waves), scheduler, sticky affinity, immutable route-set snapshots, strict request facts, experimental agent adapter |
| Decision service | `router/jev/` | `systemone` client, managed catalog value objects (`catalog.py`), token-factory key resolution (`token_factory.py`), service settings, input window |
| Upstream | `router/upstream/` | Fixed-model catalog, peripheral proxy transport and execution breaker, the two credential-channel resolvers |
| Storage | `router/store/` | Peripheral SQLite schema (v8)/repositories, kernel graph-file and JEV-catalog repositories, file batches |
| Console | `router/console/` | Bilingual native ES Module UI (peripheral-only) |
| Runtime entry | `router/__main__.py` | `python -m router core|peripheral` |

Boundaries:

- The kernel is the only writer of its PVC root: graph JSON under `<graph_dir>/graphs/` and the managed JEV catalog `<graph_dir>/jev-services.json`. The peripheral never mounts or writes that directory; every graph/JEV-catalog change is proxied over HTTP. The peripheral is the only writer of its own SQLite database.
- The kernel reads no SQLite, calls no model upstream, holds no execution circuit breaker, and imports neither the peripheral data plane nor `router.store.db`. The kernel decision DTO is strictly `{text, requested_model, request_facts}`; `messages` or any unknown field is a 400 `invalid_decision_request`.
- The kernel resolves managed-JEV keys only through the catalog `token_id` → token-factory management API, at snapshot build time; the plaintext key exists only in the in-memory `JevSettings` of that build. There is no JEV key environment variable, no SQLite JEV storage and no fallback of any kind.
- A catalog write that can touch graphs commits in two phases: the peripheral re-checks the impact list, asks the kernel to atomically replace every confirmed canvas in one conditional batch (`POST /internal/v1/graph-batches`: baseline check → strict validation → route-set validation → one commit/publish), then commits its own SQLite rows. If the SQLite commit fails after the kernel committed, the peripheral compensates with a reverse batch built on the new base hashes; a failed compensation is a hard 503 `catalog_sync_diverged` (never a silent partial update). See [Known limitations](#known-limitations) for the accepted double-failure edge case.
- `compile_graph()` runs once per enabled graph in a published route set. The kernel request path reads `snapshot.require_compiled()` and never rebuilds indexes or opens SQLite.
- Each real kernel decision builds one self-contained schema-5 event and hands it to a bounded async queue: best-effort HTTP delivery with a short timeout, drop counters for observability, no disk retry and no effect on the decision response. `logging.type=disabled` makes the sink a no-op.
- The decision-log pages read **only** the peripheral in-memory cache. `logging.store=victorialogs` adds bounded background delivery to the external store plus one startup recovery merge; it never becomes a page read source and never blocks decisions or readiness.
- Session affinity and kernel scheduling/inflight counters are process-local; the peripheral has its own execution-side circuit breaker and sends the open models of the current request as `X-SR-Exclude-Models` for a bounded re-decision.

## Console

![Overview](assets/routepilot/en/overview.png)

One `<script type="module">` entry per page, no application globals, no CommonJS. The console is served by the **peripheral** only (`/console/`); the kernel process has no static mount.

| Page | Content |
|---|---|
| Overview | Routing overview: request count, active decision groups, decision latency, success rate and JEV statistics over the retained cache window |
| Test | Admin-only model test chat: Auto-only smart routing through the active route set, SSE streaming, in-memory multi-turn history, image/text/audio/file attachments, safe multimodal rendering |
| Decision groups | Canvas editor, multi-graph lifecycle (enable/disable, set as default, default marker), main-KEY binding (`root_token_id`) in graph settings, layout and runtime settings (timezone/sticky/fallback, JEV selection, refresh runtime from the catalog), inspector, validation, routing checks, import/export |
| Log management | Recent decisions with model, target, candidates, waves, JEV probabilities, reasoning, decision-only latency, replayable trace; NDJSON export of the retained window |
| Decision services | Managed JEV catalog (kernel fact source): service list, create/edit/delete with token selection, per-service standard connection test, state template, timeout and the per-service input/context window |
| Models | Model registry and provider catalog; Connect models onboards a catalog provider and its models in one save. Edits and deletes that affect saved canvases preview the impact list and synchronize only after confirmation |
| Users | Admin/viewer accounts, passwords, roles, status |

### Common paths

- The decision-group toolbar shows every editing action directly: undo/redo, auto-layout, **Save**, New, Import, Export and (for an enabled group) **Disable**, next to **Check routing**, the primary button and the issue counter. The core version operations are **Save** and **Enable**: saving an enabled graph takes effect for later requests immediately, saving a disabled draft leaves the running route set untouched, and enabling a graph with unsaved edits saves it first. **Disable** and **Set as default** are separate lifecycle controls. Several groups can be enabled at once and the selector marks the default graph; **Disable** is blocked for the default graph while another enabled group remains — switch the default first.
- Graph settings bind the graph to one token-factory **main KEY** (`root_token_id`) through the token picker. The binding is validated on enable/rebind: the root must exist, must be enabled, and (when token-factory is configured) must carry `auto` plus every model the canvas references. An enabled graph without a positive, unique `root_token_id` is rejected (`root_token_id_required` / `root_token_conflict`).
- Graph settings (inspector) select the JEV service from the managed catalog and apply **JEV + its window** in one history step; **Refresh runtime config from database** rebuilds the draft's `backends`/`jev`/`jev_window`/`time_periods` from the catalog. Neither action writes the server.
- On the Models page, **Connect models** is the default entry and a preset catalog onboards the provider and its models in one save. Model IDs are generated automatically. The preset dialog's Advanced holds only connection details and slot IDs; manual IDs, reasoning declarations, tiers, domains and provider protocol settings live in the custom form's Advanced.
- The **Decision services** page manages the kernel-hosted catalog. There is **no key input and no address input**: `base_url` is generated by the kernel from its own token-factory configuration, and the only credential-related field is the token-factory `token_id` selected through the token picker. The **Test connection** button runs the kernel's standard probe (a fixed customer-service ticket with one `choice`, one `noul` and one `score` question) against the draft's `token_id`, fetching the key on the spot; nothing secret reaches the browser.
- Editing or deleting a model, provider or JEV service that a canvas references raises a two-step confirmation; a resource that no canvas references is written immediately. The first write returns 409 with every affected canvas (name, id, enabled, current `document_sha256`, usage); confirming sends those exact hashes back and the server synchronizes only the affected canvases. After a confirmed sync, reload every already-open canvas — open drafts are not updated in place.

### Model test chat

![Test chat](assets/routepilot/en/test.png)

The test page (`/console/test.html`) is an admin-only model test chat. Every Auto request goes to `/admin/test/chat/completions`, and the message metadata names the upstream model that actually served it (`Auto → <model>`) using the `x-sr-model` response header.

- **Auto smart routing** — evaluates the active route set exactly like `/v1/chat/completions`: the default graph, or — on the trusted internal entry — the graph bound to the resolved root. The decision graph, JEV waves, sticky and the single-model target all apply. The page offers no fixed-model bypass for Auto traffic, so test traffic always takes the real routing path; fixed-model direct calls remain available through `POST /admin/test/chat/completions` (`x-sr-selection: direct`, resolved through the SQLite catalog, no graph headers). The retired department probe is gone: `x-sr-department` is rejected with `400 department_removed` exactly like the public data plane.
- **Streaming** — answers stream over SSE; Stop aborts the stream and keeps the partial answer, and Copy / Retry / Regenerate act on the message. A stream counts as complete only when the upstream ends it cleanly — an early EOF is marked incomplete and a provider error is shown inline in the conversation, never silently passed off as a complete answer.
- **Multi-turn history** — the in-memory transcript is resent as wire-format `messages`, replayed losslessly from the raw assistant message (message-level media renders but never re-enters history); New Chat aborts any in-flight reply, clears the conversation and rotates the session id.
- **Attachments** — text files are read as text and sent as content parts; images, audio and other files are read to data URLs. A file whose estimated size would break the 10 MiB request limit is rejected inline before it is read, and the exact whole-body size (history + Base64) is checked again before sending.
- **Multimodal output** — text renders as safe Markdown; images, audio, video and files use native players or download links; unknown parts stay folded as inspectable JSON. Model-provided HTML is shown as text and active URL schemes are dropped, so nothing executes.
- **Memory only** — conversations and attachments live in the page; a refresh clears them, and the server stores neither chat history nor uploaded files.

### Editor and execution zone

The routing page is split into two zones.

**Editor zone** — canvas, node library, inspector, validation:

- Drag nodes from the library and pan/zoom; auto-layout and undo/redo sit directly in the toolbar.
- Typed wires; a numeric output dropped into an input slot creates a default condition.
- Each input slot is an OR input with its own edge condition.
- Dropping an output onto empty canvas opens a picker of compatible node types; choosing one creates the node there and connects it automatically (Esc cancels).
- The lifecycle badge has exactly four states — Running, Unsaved changes, Disabled, Unsaved draft. A saved but disabled group reads Disabled even with local edits (disabled wins), and Unsaved draft is reserved for a group that was never saved.
- Graph settings hold the **main-KEY binding** (`root_token_id`, selected from the token-factory token picker) instead of the removed department mapping. The inspector's **Apply** commits to the local draft only; everything that writes to the server lives in the toolbar.
- Target cards show display name, the single bound model, fallback role and its priority. Multi-model targets are not representable in v7.

**Execution zone** — docked below the canvas:

- Input field, sample prompts, run button, and **Check routing**: the check runs against the current draft — a saved canvas (via its `tree_id`, inheriting its stored main-KEY binding) or a supplied `root` — and never touches affinity, inflight counters or upstream models. The request must carry the complete strict `request_facts` object.
- Result: final target, model, candidates with priorities, selection reason, waves and call count, plus the draft's `tree_id` / `tree_revision` / `snapshot_revision`.
- Execution trace: one card per wave with hit conditions, plus the full request timeline.

The routing check highlights the winning path wave by wave and can arrange the nodes by waves; the canvas keeps the replay because the check describes the current draft. Selecting a trace row pans the canvas to the corresponding edge or node; editing entry points are the canvas and inspector.

![Routing-check replay](assets/routepilot/en/try-run.png)

### Decision log

![Calculation log](assets/routepilot/en/logs.png)

The decision log is the peripheral's **volatile in-memory cache**: the kernel emits one complete schema-5 `routepilot.decision` event per real decision (best effort), the peripheral validates it and keeps the newest events under two budgets — by default **100 events and 64 MiB** of encoded bytes (configurable via `logging.cache_limit` / `logging.cache_bytes_limit` in the shared `core.json`). Exceeding either budget evicts the oldest events. Nothing is written to SQLite, nothing survives a restart, and evicting or restarting is final — an evicted event's replay then returns 404.

Each event is self-contained: `schema_version` (`5`), `event_type` (`routepilot.decision`), `id` / `ts`, the request facts (analysis input, requested model, token id/name, session hash, the strict `request_facts` object), the **complete graph document actually used** (non-secret run configuration included), the decision values (status, logical/real model, target, graph/path selection reasons, fallback, stickiness, policy path, reasoning, timings, wave count), the JEV facts and answers, the full replay trace (events carry their `wave`) and node labels. It carries no Provider key, no JEV key, no `Authorization` and no raw `messages`; secret-looking key names (`api_key`, `authorization`, `key_present`, `key_source`, case/separator-insensitive) are rejected wherever they appear. Only decisions are recorded — never gateway channel/billing, model-upstream state or token usage.

Expanded rows show the calculation stages in order: input preparation, initial computation, per-wave JEV, candidates and final pick, model scheduling. Latency is decision time only — entering the kernel to selecting the model — and never includes upstream generation. A `routing_error` event keeps the partial process up to the failure point and still embeds the selected graph; requests rejected before graph selection (bad parameters) produce no replayable event.

Replay pages keep working exactly as before: `routing.html?request=<decision id>` loads the event's own `graph` and `trace` through the existing `controller.loadTree()` / `rebuildTryRun()` path. Because the graph is embedded in the event, editing or deleting the current graph later does not change a retained replay. Every list/replay payload carries the explicit `can_replay` capability flag: `true` for retained schema-5 events, `false` for restored schema-6 little records (they have no embedded graph, so their replay answers 404). The list request goes to `GET /admin/requests/recent` (summaries plus the cache `window` metadata — never full graphs), one expanded row to `GET /admin/requests/{id}/detail`, and the single replay to `GET /admin/requests/{id}/replay`. The retained window can also be exported as canonical VictoriaLogs NDJSON (`POST /admin/requests/export`).

### Decision events and logging configuration

The kernel decides its event sink through its `config.json`; the peripheral decides its log backend through the **same** file:

- `logging.type = "routepilot"` (default for the standalone form): the kernel sends events asynchronously to `logging.url` (the peripheral's internal receiver), with `timeout_ms` (default 1000). Delivery is best effort: bounded queue, short timeout, drop counters, failures never affect the decision response.
- `logging.type = "disabled"`: explicitly produce no event output. Decisions keep working and no event copies are kept.
- `logging.store = "memory"` (default): the peripheral keeps the bounded in-memory cache only.
- `logging.store = "victorialogs"`: additionally enables bounded background delivery to VictoriaLogs and a one-shot startup recovery that merges the remote window back into the cache. `logging.victorialogs` holds `url`, `timeout_ms`, `level` (`full` = schema 5, `little` = schema 6 — the default is `full`) and `max_line_size_bytes`. VictoriaLogs credentials come only from `ROUTER_VICTORIALOGS_USERNAME` / `ROUTER_VICTORIALOGS_PASSWORD` — never from `core.json`. These fields are Console-only; the kernel ignores them.
- A remote line over its limit only drops the remote task (counter + warning); the in-memory event is kept, never truncated and never auto-converted to little.
- **Real-instance verification boundary:** the live VictoriaLogs test only runs when `ROUTER_VICTORIALOGS_TEST_URL` is set; without it the suite reports the external environment as **unverified**. A mock result is never presented as a real-instance verification.

## Decision graph

### Nodes

| Type | Purpose | Inputs | Outputs |
|---|---|---|---|
| `start` | Request entry, always true | — | boolean |
| `question` | Decision-service question: `choice`, `noul`, `score`, or experimental `agent` | Slots `in_1..in_n` (OR: any true slot activates; the type comes from the incoming edge's source port) | choice: `prob.*`, `selected.*`, `p_top`, `margin`; noul: `yes`, `no`; score: `value`; agent: `yes`, `no` (boolean, complementary) |
| `logic` | Three-valued gate: `and`, `or` | Slots `in_1..in_n`, one edge condition per slot, at least two | boolean |
| `condition` | Request condition: time period or text keywords | — | boolean |
| `target` | Model target: **exactly one model**, reasoning, priority | Slots `in_1..in_n` (OR) | — |

The experimental `agent` node asks the decision service a fixed server-side instruction (is this an Agent-workflow request?) over the `noul` wire type; `has_tool_history` is appended as machine evidence only and never maps directly to yes/no. The canvas exposes no prompt editing for it.

### Conditions

Conditions live on edges:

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

| Upstream output | Condition | Evaluation |
|---|---|---|
| number | `gt` / `gte` / `lt` / `lte` / `eq` / `neq` + finite threshold | Value comparison; unknown propagates as unknown |
| boolean | `null` (equivalent to `= true`) or `{ "op": "is", "value": true \| false }` | Boolean expectation |

- Slots do not declare a type: validity depends only on the source port (number vs boolean). A numeric output can feed any slot as long as the edge carries a comparison.
- One output can feed multiple slots; every slot keeps its own condition.
- Two slots of an AND gate can express a range, e.g. `> 0.3` and `< 0.8`.
- Each input slot accepts one edge. Slot numbers are stable; released slots are reusable.
- `and` / `or` require at least two slots. Question and target slots are OR (true activates; unknown does not).
- Use boolean-output negation or the complementary numeric comparison for the opposite test; there is no standalone NOT node.

### Execution rules

- Questions execute in waves; one wave is one decision-service call. A question executes at most once per request.
- A failed wave writes no ports and discards **every** candidate accumulated by earlier waves, then falls back.
- Target priorities are unique; the larger number wins. Ties in candidate ordering break on target id.
- `error_fallback` handles a normal run with no activated target, and a decision call that fails, times out or returns an invalid answer.
- The fallback reference must point to an existing target and is exempt from start-reachability validation; **every other node must be reachable from `start`** (floating conditions are rejected with `node_unreachable`; the v6→v7 migration auto-connects them).

### Limits

| Item | Limit |
|---|---:|
| Nodes | 200 |
| Edges | 400 |
| Question nodes | 32 |
| Question chain depth | 8 waves |
| Options per choice question | 255 |
| Score criteria | 2–10 finite values |

### Graph document

A v7 document is a complete, portable canvas: its lifecycle markers (`enabled`/`default`), its main-KEY binding (`root_token_id`), its optional `description`, the graph and its four required run fields. Lifecycle is persisted inside every document — there is no `current` pointer. New and copied documents are always saved with `enabled: false, default: false`, and importing only replaces the draft (it never changes lifecycle). The first graph enabled through the lifecycle API automatically becomes the default graph.

```json
{
  "kind": "sr-routing-graph",
  "version": 7,
  "name": "Example canvas",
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
      { "id": "start", "type": "start", "title": "Start" },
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

Only `sr-routing-graph` v7 is accepted. Version-6-and-earlier documents, non-v7 `kind` values, unknown node types and unknown envelope/node/edge fields are rejected before they replace a draft or a published snapshot; so is a document that carries only some (or none) of the four run fields, a `default: true` without `enabled: true`, a `departments` field (removed in v7) or a target with more than one model. Parse failures surface as `graph_parse_error`; structural problems (start count, ports/slots, cycles, reachability, priorities, the fallback) carry their own Issue codes. The console runs the same validation before applying an import. `jev: null` is always structurally legal; a canvas with question nodes is rejected at enable time with `decision_service_unavailable`.

`root_token_id` is a JSON integer in `[0, 2^31-1]`; `0` means unbound and is legal only for disabled drafts. An enabled graph must carry a positive `root_token_id` that is unique across all enabled graphs (route-set invariants `root_token_id_required` / `root_token_conflict`). The binding participates in `tree_revision`; `description` does not.

Lifecycle rules live in [Multi-graph route sets](#multi-graph-route-sets): exactly one default graph while any graph is enabled, zero enabled graphs is a legal empty route set, and disabling the default graph while others stay enabled returns `409 default_graph_required`.

See the [decision-graph specification](docs/决策图规范.md) for the full field tables, issue codes and execution details (Chinese).

The four run fields are described in the table below and in the specification. Every saved canvas embeds them — `backends` (providers + models), `jev` (the selected managed-service profile, `null` only without question nodes), `jev_window` (that service's window) and `time_periods` — and a document carrying only some of them is rejected; there is no database fallback that fills the missing fields. Secret and derived-key fields (`api_key`, `authorization`, `key_present`, `key_source`, case/`-`/`_`-insensitive) are rejected at any depth inside the run fields. The graph-embedded `jev.key_env` is a schema-shaped field fixed to the empty string in v7: it no longer participates in credential resolution (see [Decision service (JEV)](#decision-service-jev)).

`tree_revision` is the SHA-256 of canonical JSON over `{root_token_id, timezone, sticky, root}` plus the four run fields, with nodes sorted by id, edges by `(target, slot, source, source_port)`. Python and the console produce the same canonical form; the console uses it to classify edits, and `tree_revision` is computed by the server. Display-only changes and lifecycle changes do not affect it: node titles, positions, node/edge array order, edge ids, `id`, `name`, `description`, `enabled` and `default` are all excluded. The order of question options, score criteria, `target.models`, catalog providers/models and time periods **does** participate, because it changes runtime behaviour.

## Multi-graph route sets

Every decision group is one v7 JSON file carrying `root_token_id`, `enabled` and `default`; files on disk are the only lifecycle source (there is no `current` pointer). The **enabled** graphs form the published route set:

- **Snapshot set.** All enabled graphs are validated and compiled together on load. Any invalid enabled graph skips the whole publish: a previously published route set keeps serving and `/readyz` reports `stale: true` with `last_load_error`; if no publish ever succeeded, `/readyz` is not ready (503).
- **Unique default.** While any graph is enabled there is exactly one default graph. The first graph enabled through the API automatically becomes the default; later enables keep it. `POST /admin/trees/{id}/default` switches the default atomically. Disabling the default while another enabled graph remains returns `409 {"detail":{"code":"default_graph_required","tree_id":"…"}}`; disable the last enabled graph and the route set becomes empty — `/readyz` is still ready, and `/v1` answers `503 no_active_tree`.
- **Main-KEY binding.** An enabled graph's `root_token_id` must be positive and unique across enabled graphs. A trusted internal request whose resolved root matches a binding is served by that graph; an unbound token (or any public `/v1` request) uses the default graph. The removed `departments` mapping has no replacement other than this binding: department-based graph selection does not exist in v7.
- **Public data plane is default-only.** `POST /v1/chat/completions` always uses the default graph and rejects client selection headers (`x-sr-token-id` / `x-sr-parent-token-id` / `x-sr-token-name` → `400 token_header_not_allowed`) and the retired `x-sr-department` header (`400 department_removed`). Auto routing reports the chosen graph through `x-sr-tree-id` and `x-sr-graph-selection` (`token` / `default`).
- **Lifecycle is server state.** New and copied documents are always stored as `enabled: false, default: false`. Importing only replaces the draft. Only the dedicated endpoints change lifecycle; an ordinary save may change `root_token_id`/`description` but can never write `enabled`/`default`.
- **Route-set revision.** `snapshot_revision` is the SHA-256 of the canonical `{default_tree_id, root_token_tree_ids, per-graph snapshot revisions}`; `route_fingerprint` covers the enabled ids, their default flags and their document hashes, so draft-only edits never reload anything. Both are exposed with `default_tree_id` and `enabled_tree_ids` in `graph_status` (the `/readyz` object and every tree-list response).

## Models and reasoning

![Models](assets/routepilot/en/models.png)

A model slot used by the graph maps to an upstream model id and a provider. **A target carries exactly one model** — v7 rejects multi-model targets at parse time, and the offline `migrate_graphs_v7_single_model.py` converges legacy multi-model documents only through explicit per-target choices (never a random keep-first). The **catalog** (peripheral SQLite) is the management source for the console dropdowns and for fixed-model direct requests; each **enabled graph's embedded canvas run configuration** is the only source for the kernel decision. The peripheral joins the kernel decision with its own catalog through `router/upstream/execution.py` — a model missing from the execution catalog, or a catalog provider/base URL that drifted from the kernel decision, returns 503 `execution_catalog_mismatch` without calling any upstream.

Providers define the OpenAI-compatible base URL, API-key environment variable and reasoning dialect. Model profiles declare:

- reasoning support and default level;
- level-to-wire mapping for `off`, `on`, `minimal`, `low`, `medium`, `high`, `xhigh`, `max`;
- capability notes and catalog metadata.

Reasoning dialects: OpenAI, DeepSeek, Qwen, Qwen chat template, OpenRouter, Z.ai, Together, string-thinking, Ant Ling. An unsupported requested level is forwarded without reasoning injection and the response carries `x-sr-reasoning-warning`.

`GET /admin/models` returns `profile` as a JSON object; the database stores it as JSON text. The console and the admin catalog endpoints always read SQLite — they never project an enabled graph's canvas, and a catalog write never rewrites a canvas on its own. Saving a canvas **selects** models: the chosen model and its provider are added to the snapshot; a model with the same ID already in the snapshot is not overwritten by normal target editing (drift is reported by the check hints, and replaced only by an explicit refresh or a confirmed catalog sync).

A provider API key never appears in a response: the projection exposes `key_present` and `key_source` (`stored` / `env` / `none`) only.

Deleting or updating a model or provider that a saved canvas references is a two-step operation: the first write returns 409 `impact_confirmation_required` with every affected canvas and its current `document_sha256`; the confirmed retry synchronizes only those canvases (one conditional kernel batch, then the SQLite commit — see the Architecture boundaries). Deleting a model still referenced by a target requires a replacement model; deleting a provider that a database model or a canvas model still references is always rejected (`provider_referenced`).

One pre-upgrade data check worth knowing: Python's JSON reader accepts `NaN`/`Infinity`, so an old `models.profile` row can hold non-JSON numbers. The strict catalog response then fails with 500 (and a confirmed sync that re-projects the row returns 422), while `/admin/try` drift checks stay unaffected. Locate candidates with `sqlite3 router.db "SELECT id, profile FROM models WHERE json_valid(profile) = 0;"` and repair the rows through `PUT /admin/models/{id}` (or, as a last resort on a backed-up database, direct SQL) before upgrading.

## Decision service (JEV)

![Decision services (JEV catalog)](assets/routepilot/en/jev.png)

The decision service exposes `POST /v1/systemone`; typical deployments use NeoHorse or vLLM. Since v7 the service catalog is **managed by the kernel**: it lives in `jev-services.json` at the kernel PVC root (catalog kind `routepilot-jev-services`, version 1), the console page only proxies it, and the peripheral has no JEV client, no JEV rows and no key material at all.

- **Catalog entry fields.** `id`, `token_id`, `model`, `timeout_seconds`, `state_template`, `input_tokens`, `context_tokens` — plus the `base_url` the kernel generates from its own token-factory configuration. There is **no key field and no address input**: `api_key`, `key_env` and `authorization` are unknown fields (422), and service-level `instructions` no longer exist.
- **Keys come from token-factory, by `token_id` only.** The catalog stores the selected token-factory token id; the kernel fetches the plaintext key from the token-factory management API (`POST /api/v1/api-gateway/token/{id}/key`) **at snapshot build time**, and the key exists only in the in-memory `JevSettings` of that build. There is no JEV key environment variable, no SQLite storage, no console input and no environment fallback of any kind. A graph selects one service (`jev.id`) and embeds the seven writable v7 snapshot fields; `token_id` never enters the graph JSON.
- **Token-factory not configured vs unreachable — different semantics.** With no base URL/admin token configured, enable/rebind **skips remote qualification** (root existence, `auto`, model-set checks) but still requires a positive, unique `root_token_id`; internal identity resolution and managed-JEV operations fail closed with 503 `token_factory_not_configured`; the console token catalog degrades gracefully (200 + `configured: false`) so a healthy deployment without token-factory does not emit 5xx. Once configured but unreachable, every operation that needs it **fails closed** (503 `token_factory_unavailable`): identity resolution never silently drops to the default graph, and no operation ever falls back to old credentials or a default graph.
- **Test connection** runs in the kernel: the console proxies the draft (non-secret fields + `token_id`) to the kernel's `POST /internal/v1/jev-services/test`, which fetches the key for that draft's `token_id` on the spot and runs the standard probe — a fixed customer-service ticket answered with one `choice` (team), one `noul` (urgency) and one `score` (severity). The response carries the downstream status, request id and de-identified raw text; keys, `Authorization` and admin credentials never appear in it. A new service can be tested before it is saved.
- Deleting a service that graphs reference is rejected (`jev_service_referenced`) — it is never auto-cleared from graphs; updating a referenced service synchronizes the affected graphs (JEV profile + window) after impact confirmation. A Key-only change (`token_id`) does not alter graph bytes but changes the catalog revision and the combined publish fingerprint.

## Access and operations

- Email/password login, scrypt hashing, opaque bearer sessions — all in the peripheral. The kernel exposes no login, people, session or `/admin/*` API.
- `admin` can edit graphs (through the kernel proxy), models, providers, JEV services and users; `viewer` is read-only.
- The last active admin cannot be demoted, disabled or deleted.
- User and configuration changes are recorded in the peripheral audit log.
- Graph files are content-addressed by SHA-256 for save conflicts and reload checks; the graph store keeps no version history. Historical replay instead uses the graph embedded in each retained decision event.
- Peripheral control-plane state is SQLite (WAL, schema v8): people, sessions, providers, model catalog, time periods and change records only. The v8 schema **dropped** the old `jev_services` table and the persistent `breaker` table — JEV administration is kernel-managed and the execution breaker is process-local. That drop is gated: on the first start that migrates a v7 database it runs only after the peripheral has verified that Core's JEV catalog already covers every legacy `jev_services` id and that Core `/readyz` reports a ready, non-stale snapshot; otherwise startup is refused and the database stays at schema v7 with the legacy tables intact. Routing graphs and the JEV catalog are JSON files owned by the kernel.
- Session affinity and kernel scheduling/inflight counters are process-local; the peripheral execution breaker is process-local too.

## Graph storage (kernel-owned)

Graphs are stored **only** as JSON files, never in SQLite, and only the kernel writes them. Each decision group is one v7 document at `<graphs.directory>/graphs/{tree_id}.json`; the managed JEV catalog is `<graphs.directory>/jev-services.json` — the configured directory is the **PVC root** holding both artifacts. Lifecycle comes from the document's own `enabled`/`default` fields; there is no database fallback. Every document **must** carry its own run configuration (`backends`, `jev`, `jev_window`, `time_periods`), because a saved canvas is the only runtime source for a decision.

- **Single writer: the kernel.** The peripheral never mounts or writes the directory; every graph/JEV-catalog change is proxied over HTTP to `/internal/v1/trees*` and `/internal/v1/jev-services*`. A process manager must run exactly one kernel writer against one graph directory.
- The kernel validates and compiles **every** enabled graph when it loads or publishes the route set; any invalid enabled graph skips the publish, a previously published set keeps serving, and `/readyz` reports `stale: true` with `last_load_error`.
- Enable/disable, default switches, root rebinding and catalog-driven multi-graph updates are atomic: a conditional batch stages all candidate files, validates the resulting enabled set (including the root-binding invariants), then commits and republishes the complete enabled set; a failure rolls back the batch.
- Writes are atomic through temporary files with mode `0600`; the kernel process (uid 10001 in the image) must own the directory.
- Kubernetes: one PVC for the kernel root (`/data/graphs` in the open-source compose form), `Recreate` strategy. Docker standalone: named volume `core-graphs` for the kernel root, separate `console-data` volume for peripheral SQLite.
- A stale save returns 409 `graph_conflict`; imports only change the draft.
- Kernel `/healthz` is liveness; `/readyz` reports route-set readiness and exposes `default_tree_id`, `enabled_tree_ids`, `snapshot_revision` and `route_fingerprint`; 503 means not ready, and a later reload failure keeps the existing route set with `"stale": true`. Peripheral `/readyz` reports only its own SQLite state — an unreachable kernel is a data-plane error, not a readiness failure, so operators can still open the console.

## Migrating to v7

The v4→v7 upgrade is a deliberate breaking change: v4 online parsing, department graph selection, multi-model targets, the SQLite JEV catalog and any JEV environment-key fallback are **not** kept as runtime compatibility paths. Migrations run **offline on copies**, are **dry-run by default** (`--apply`/`--write` to write), require **explicit mappings** (never guess) and must be **backed up first**. Run them in this fixed order:

```text
migrate_v4_to_v5_graphs.py        departments → token ids   (--map 部门=令牌ID, --default-token; --write)
migrate_graphs_v5_to_v6.py        token ids → root_token_id (--token-root-map + --assume-valid offline; --apply)
migrate_graphs_v6_to_v7.py        floating conditions auto-connected to start; reachability validated (--apply)
migrate_graphs_v7_single_model.py multi-model targets → one explicit model each (--map tree-id:target-id=model-id; --apply)
migrate_sqlite_jev_to_core.py     SQLite JEV catalog → Core jev-services.json (--map service-id=token-id; --apply)
```

- **Back up first.** Copy the SQLite database (`router.db` with `-wal`/`-shm`) and the whole kernel graph directory before any migration step.
- **v4→v5** replaces the removed `departments` field with token ids: every department needs an explicit `--map 部门=令牌ID`; unmapped departments, cross-graph token conflicts or multiple defaults abort the whole batch (exit 2, nothing written). An enabled graph without any token needs `--default-token`.
- **v5→v6** resolves tokens to roots: offline runs must supply the complete `--token-root-map` and `--assume-valid` (skipping online qualification explicitly); enabled graphs with multiple roots are split per the enterprise rules (primary keeps the id and default flag, copies get `<tree_id>-r<root>`), and any failing copy is reported.
- **v6→v7** auto-connects every floating condition to `start` (`e-auto-start-<cond>` edges) and then runs the real v7 structural validator; any remaining unreachable node aborts the batch. File modes are preserved; re-running is a no-op.
- **v7 single-model** converges documents that still carry multi-model targets: **every** multi-model target needs an explicit `--map tree-id:target-id=model-id` choice. Missing mappings, models not in the original target, duplicates or an illegal result abort the whole batch — the tool **never** randomly keeps the first model. Dropped models are listed in the report for audit.
- **SQLite JEV → Core catalog** (`migrate_sqlite_jev_to_core.py`) exports the legacy SQLite `jev_services` rows into a new `jev-services.json`: it reads a **read-only copy** of the database, never reads or emits the old `api_key`, takes `base_url` from the specified token-factory address and requires an explicit `--map service-id=token-id` for every service. Service-level `instructions` do not enter the new catalog: the legacy factory default is not custom and retires silently, while dry-run lists each genuinely custom instruction and `--apply` with custom instructions requires the explicit `--confirm-retire-instructions` flag. The output is validated through `JevServiceCatalog.from_dict` before it may be written. The SQLite side (schema v8 drop of `jev_services`/`breaker`) happens on the next peripheral start, but only after the migration gate confirms Core: the Core catalog must cover every legacy `jev_services` id and `/readyz` must report `ready: true` with no `stale`/`last_load_error`. If that verification fails the peripheral refuses to start and the database stays at schema v7 with `jev_services`/`breaker` intact; once the drop has run (schema v8) the gate never runs again. Accounts, Provider, Model, time periods, audit and sessions are untouched. Old in-memory decision events cannot be migrated; the new cache starts empty.
- **After migrating**, start the kernel first (migrated directory + token-factory environment) and wait until its `/readyz` reports `ready: true` with no `stale`/`last_load_error`; only then start the peripheral (`ROUTER_CORE_URL` + its SQLite) — a v7 database that still holds legacy `jev_services` rows is upgraded to schema v8 only after this gate passes. Then re-enable graphs through the console. Every stored canvas must already be a full v7 document; older files are rejected, never adopted or migrated implicitly.

The example configurations in this repository are already v7: `configs/default_routing_tree.json`, `configs/production_routing_tree.json` and the five `configs/cases/case-*.json` demo cases (single-model targets, `root_token_id` bindings, JEV `token_id` from the case manifest). `scripts/apply_default_routing_tree.py` and `scripts/demo/apply_cases.py` apply them through the admin API (they never bypass impact confirmation; a 409 prints the affected canvases and stops unless `--confirm-sync` is given). Restore-from-one-file flow: start with an empty database and an empty kernel directory, import the JSON into a decision group, run a routing check, enable it (the first enabled graph becomes default), and provide Provider keys through the peripheral environment/SQLite — the kernel needs no JEV key at all.

## Credentials and entry points

JSON never stores keys, and every secret has exactly one owner and one resolution path:

| Secret | Owner and resolution |
|---|---|
| Provider API key (public `/v1`, fixed-model direct) | **Peripheral only.** The execution catalog resolves it for the standalone data plane: the SQLite provider's stored key **only when `name` and the normalized `base_url` both match** the kernel decision, otherwise none; then `os.environ[key_env]` of the peripheral process. It never enters the kernel request, the decision event or any graph response. |
| Provider credential (trusted internal entry) | **The gateway's user credential only.** Read from `X-RoutePilot-Authorization`, restored verbatim as the standard `Authorization` for the upstream call; the provider and its `base_url` come from the `core.json` provider projection (`app.state.catalog.providers`), not SQLite. The entry never reads the channel's own `Authorization` and never falls back to the SQLite/env catalog. |
| Managed-JEV key | **Kernel only, from token-factory.** Resolved per catalog `token_id` at snapshot build time; plaintext lives only in that build's memory. No environment variable, no SQLite, no console input, no fallback. |

The two credential channels are explicit and **never implicitly cross-fall back**: a public request can never borrow the internal credential, and an internal request can never borrow a Provider key. The kernel receives neither: its decision DTO is `{text, requested_model, request_facts}` only, and `Authorization` is never read — it can neither be forwarded nor enter the decision event. Logs, exceptions, cache keys and identity caches never contain plaintext keys (identity caches store SHA-256 digests only).

## Known limitations

- **Cross-service catalog commit: the accepted double-failure edge cases.** A catalog write commits the kernel graph batch first and the peripheral SQLite rows second. This is a **known, accepted edge case, not a common failure** (the normal paths are all-or-nothing: baseline rejection, validation rejection, clean compensation). Two distinct double-failure paths are possible:
  - **Compensation double failure → 503 `catalog_sync_diverged`.** The kernel batch committed, the peripheral SQLite commit failed, and the compensating reverse batch built on the new base hashes also failed. SQLite is rolled back; the kernel stays at the **committed candidate state** (not half-updated). Reconcile the kernel graph state manually (compare `document_sha256` of the affected canvases against the console's impact list) before retrying or continuing.
  - **Accepted commit/rollback double failure → 503 `graph_storage_error`** (frozen enterprise `RouteSetCommitter` protocol). The kernel's batch commit — or the publish immediately after it — fails, and the kernel's own rollback also fails. The kernel answers 503 `graph_storage_error`; `CoreClient` classifies that as a definite pre-commit rejection, so the peripheral rolls SQLite back and does **not** probe or compensate. The kernel graph files may be left **half-updated**. The file-batch recovery journal (`.routepilot-file-batch.json`) is kept and the next kernel start attempts to restore the original bytes; if a third-party change blocks that recovery, the kernel refuses to start. There is no automatic cross-service reconciliation loop in this iteration — a deliberate non-goal. Operators who see `graph_storage_error` on a catalog batch write must **verify the kernel graph directory state** (compare `document_sha256` of the affected canvases against the console's impact list) before retrying; do not rely on the SQLite rollback alone.
- **Cross-service catalog commit crash window.** A SIGKILL between the two commits leaves the kernel graphs ahead of SQLite until the next catalog write; kernel graphs are the base of that next batch, and standalone execution fails closed with 503 `execution_catalog_mismatch` until both sides agree.
- **v7→v8 migration gate: scope and startup blocking.** The gate checks that Core's JEV catalog covers every legacy `jev_services` id and that Core's overall snapshot assembly is ready (`/readyz` `ready: true`, not `stale`, no `last_load_error`). It does not resolve per-entry token reachability for services that no enabled graph references (Core fetches keys only for services referenced by enabled graphs at snapshot build). The two verification GETs run synchronously inside the v7→v8 SQLite migration transaction, so on a large legacy database the first peripheral start can wait up to `2 × ROUTER_CORE_TIMEOUT_SECONDS` while holding the SQLite write lock — a one-time cost before any request is served.
- **Decision-log receiver is network-boundary-only, on its own listener.** `POST /internal/v1/decision-logs` has no shared token, but it is served only by the peripheral's separate internal listener (`ROUTER_INTERNAL_HOST`/`ROUTER_INTERNAL_PORT`, default `127.0.0.1:8402`; container port 8400 in compose, never published) while the public console port answers 404 for it. Firewall that internal port in non-compose deployments. The receiver accepts events up to 1 MiB each (413 `request_too_large` beyond) into the dual-budget cache.
- **Expired console sessions are no longer purged automatically.** The old `MaintenanceWorker` is no longer wired into the peripheral app, so expired `user_sessions` rows accumulate in SQLite until manual cleanup.
- **Legacy short non-whitespace admin passwords are not auto-flagged.** The startup gate (and `ROUTER_ADMIN_FORCE_RESET=1`) only treats publicly-known passwords *other than the configured `ROUTER_ADMIN_PASSWORD`*, blank and whitespace-only passwords as compromised (space runs of 1–16 spaces are in scope; other whitespace runs are not). Operators should rotate such accounts deliberately.
- **The APISIX + newapi deployment form is not part of this repository.** Its plugin contract, cluster manifests and acceptance drills are maintained in the internal distribution; this public tree ships the standalone kernel + console form and the trusted-gateway internal entries.

## Quick start

```bash
python3.11 -m venv .venv
.venv/bin/pip install -r requirements.txt
```

**Standalone: kernel + peripheral.** The kernel reads `config.json` through `ROUTER_CONFIG` (start from `configs/core.example.json` — it already defaults to `logging.store = "memory"` — but point `graphs.directory` at a writable local directory and use `logging.type=disabled` unless a peripheral receiver is reachable); the peripheral needs `ROUTER_CORE_URL` and its SQLite path. There is no JEV key to configure — managed JEV resolves keys from token-factory by catalog `token_id` (optional; graphs without JEV work without it):

```bash
# Terminal 1 — decision kernel (default port 8400)
cat > /tmp/routepilot-core.json <<'EOF'
{"server": {"host": "127.0.0.1", "port": 8400},
 "graphs": {"directory": "/tmp/routepilot-graphs"},
 "logging": {"type": "disabled"}}
EOF
ROUTER_CONFIG=/tmp/routepilot-core.json \
.venv/bin/python -m router core

# Terminal 2 — peripheral: public console 8401 + internal event listener 8402
ROUTER_CORE_URL=http://127.0.0.1:8400 \
ROUTER_DB=/tmp/routepilot.db \
ROUTER_HOST=127.0.0.1 ROUTER_PORT=8401 \
ROUTER_INTERNAL_HOST=127.0.0.1 ROUTER_INTERNAL_PORT=8402 \
ROUTER_ADMIN_EMAIL='admin@example.com' ROUTER_ADMIN_PASSWORD='<strong-password>' \
.venv/bin/python -m router peripheral
```

Console: `http://127.0.0.1:8401/console/`. The complete standalone form is composed in `scripts/docker/compose.yml` (see [Deployment](#deployment-docker-compose)).

The peripheral process runs **two listeners**: the public console/`/admin`/`/v1` listener (`ROUTER_HOST`/`ROUTER_PORT`) and a separate internal listener (`ROUTER_INTERNAL_HOST`/`ROUTER_INTERNAL_PORT`, `127.0.0.1:8402` by default) that serves only `POST /internal/v1/decision-logs` and `/healthz` for the kernel event feed. In compose the internal listener is container port 8400 and is **not published**; point the kernel at `http://console:8400/internal/v1/decision-logs`. For the local layout above set the kernel `logging` block to `{"type": "routepilot", "url": "http://127.0.0.1:8402/internal/v1/decision-logs", "timeout_ms": 1000}`. In a non-compose deployment, firewall the internal port so only the kernel host can reach it.

**First deployment seeds `admin@test.com` / `1qaz@WSX`.** Leaving `ROUTER_ADMIN_EMAIL` / `ROUTER_ADMIN_PASSWORD` unset (or empty, for the email) is supported on every bind, including containers on `0.0.0.0`; compose uses the same defaults. Only the password *shape* is guarded on a non-loopback bind: empty, whitespace-only or shorter than 8 characters refuses to start (the same rule the user API enforces via `router/password_policy.py`). A private deployment overrides both variables; a legacy database that still accepts a public/blank password *other than* the configured `ROUTER_ADMIN_PASSWORD` refuses to start, and the operator can either change those passwords locally or explicitly authorize `ROUTER_ADMIN_FORCE_RESET=1`, which resets all such accounts to `ROUTER_ADMIN_PASSWORD` (one batch transaction) and revokes their sessions. This stale-account check is a strictly read-only preflight that runs **before** the destructive schema migrations (v6→v7, and the gated v7→v8), so a refused start leaves the old database intact.

**Kernel only (behind a trusted gateway).** No SQLite, no console, no model upstream, no decision-log receiver. Use a `config.json` with `logging.type=disabled` and the graph directory on a persistent volume; optionally configure the token-factory environment so managed JEV and root identity work:

```bash
ROUTER_CONFIG=/etc/routepilot/config.json \
.venv/bin/python -m router core
```

The first peripheral start against an empty users table seeds the admin account. An empty graph directory is a legal empty route set: the kernel `/readyz` is ready, but decisions answer 503 `no_default_tree`/`no_active_tree` until a graph is enabled. Create or import a canvas through the console, then enable it; the first enabled graph becomes the default graph. Existing v4-or-earlier installations: read [Migrating to v7](#migrating-to-v7) first.

## Deployment (Docker Compose)

The v7 standalone deployment is the two-service compose in `scripts/docker/compose.yml`:

- **`core`** — the decision kernel. Mounts `core-config.json` read-only and the **`core-graphs` volume at `/data/graphs`**, which is the Core PVC root: graph JSON under `graphs/` and the managed JEV catalog `jev-services.json` both live under this one volume. Token-factory management credentials come from the environment (`ROUTER_TOKEN_FACTORY_BASE_URL` / `ROUTER_TOKEN_FACTORY_ADMIN_TOKEN` / `ROUTER_TOKEN_FACTORY_ADMIN_USER_ID`); there is **no JEV key anywhere** in the deployment.
- **`console`** — console/SQLite/standalone data plane. Mounts the **same** `core-config.json` read-only (logging store, plus the provider projection read only by the trusted internal entries — the v7 "same core.json as the kernel" model; the public standalone data plane, time periods and the `/try` drift hints use the peripheral SQLite catalog) and its own `console-data` volume for SQLite. It runs two listeners: the public one published **only on host loopback** (`127.0.0.1:8401` by default) and the internal event receiver on container port 8400, **never published**.
- **Upgrading a v7 database that still has legacy JEV rows.** Start the `core` service first with the migrated catalog and token-factory environment and wait until `GET /readyz` reports `ready: true` (not `stale`, no `last_load_error`) and the catalog covers every legacy `jev_services` id; then start/recreate `console`. Until that verification passes, the peripheral's first start refuses to drop the legacy tables and exits — under compose that is a restart loop that ends as soon as Core is ready. A database already at schema v8 never runs the gate again.
- **Optional VictoriaLogs** — a profile-gated `victorialogs` service (`docker compose --profile victorialogs up -d`) with its own volume. The shipped `configs/core.example.json` defaults to `logging.store = "memory"` (safe, no external dependency) and includes the optional `logging.victorialogs` block pointing at the neutral compose service name `http://victorialogs:9428`; the kernel ignores both. To enable it, set `"store": "victorialogs"` **inside the `logging` block** of `core-config.json`, start the profile service, and set `ROUTER_VICTORIALOGS_USERNAME`/`ROUTER_VICTORIALOGS_PASSWORD` only when the store needs Basic auth. Default `docker compose up` has no dependency on it.
- **Secrets** — token-factory admin credentials and the admin account come from the shell/CI secret store via the environment (`env.compose.example` documents every variable, non-secret values only). An empty token-factory base URL means "not configured": the token catalog and managed-JEV key lookup answer 503 while graphs without JEV keep serving.
- **`docker-build.sh` guards** — release images build only from a clean `main` checkout: the script refuses to run off-branch, with a dirty worktree, or with untracked runtime sources (`router/`, `configs/`, `scripts/docker/`, `scripts/apply_default_routing_tree.py`), before any rsync/SSH step. The image installs from the pinned `requirements.lock`.

```bash
cp scripts/docker/env.compose.example .env   # then edit the non-secret values
docker compose --env-file .env -f scripts/docker/compose.yml up -d
```

## Configuration

The **kernel** is configured by `config.json` (path via `ROUTER_CONFIG`, default `config.json`). It contains no secret values. A leftover `jev` section makes the kernel **refuse to start** (the JEV catalog moved to `jev-services.json`) — operators must remove it explicitly:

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

The sample URL targets the compose peripheral service's **internal** listener (`console:8400`), matching `configs/core.example.json` and `scripts/docker/core-config.json`; that container port is never published. In the local Quick start layout the console's internal listener defaults to `127.0.0.1:8402`, so use `http://127.0.0.1:8402/internal/v1/decision-logs`; the public 8401 console port answers 404 for the receiver. When no receiver is reachable keep `logging.type=disabled`.

`configs/core.example.json` ships with `logging.store = "memory"` — the safe, no-external-dependency default — and keeps the optional `logging.victorialogs` block pointing at the neutral compose service name `http://victorialogs:9428` (timeout 3000 ms, 256 KiB client line budget, level `little`). To enable VictoriaLogs, set `"store": "victorialogs"` **inside the `logging` block** (not at the top level), start the `victorialogs` profile service, and supply credentials only through `ROUTER_VICTORIALOGS_USERNAME` / `ROUTER_VICTORIALOGS_PASSWORD`.

| Kernel `config.json` field | Default | Purpose |
|---|---|---|
| `server.host` / `server.port` | `0.0.0.0` / `8400` | Kernel listener |
| `graphs.directory` | `./routing-graph` | The **only** graph/JEV-catalog root; the kernel is its single writer (`graphs/` + `jev-services.json`; `/data/graphs` in compose) |
| `logging.type` | `disabled` | `routepilot` (send events to the peripheral receiver) or `disabled`; a `jev` section is rejected |
| `logging.url` | — | Event receiver URL, required for `logging.type=routepilot` (http/https) |
| `logging.timeout_ms` | `1000` | Per-event HTTP timeout, 1–10000 |
| `logging.store` | `memory` | Console-side log backend: `memory` or `victorialogs` (the kernel ignores this and the `victorialogs` block) |
| `logging.cache_limit` / `logging.cache_bytes_limit` | `100` / `67108864` | Console cache dual budget (events / encoded bytes) |
| `logging.victorialogs.*` | — | Console-only: `url`, `timeout_ms`, `level` (`full`/`little`), `max_line_size_bytes`; credentials never go here |

Kernel environment: `ROUTER_CONFIG` plus the token-factory management plane — `ROUTER_TOKEN_FACTORY_BASE_URL`, `ROUTER_TOKEN_FACTORY_ADMIN_TOKEN`, `ROUTER_TOKEN_FACTORY_ADMIN_USER_ID`, `ROUTER_TOKEN_FACTORY_TIMEOUT_SECONDS` (all optional; empty base URL = not configured). The kernel honours no `ROUTER_HOST/PORT/DB/GRAPH_DIR` variables, opens no SQLite and reads **no JEV key variable**.

The **peripheral** uses environment variables (plus the same `core.json` via `ROUTER_CONFIG`: the trusted-entry provider projection and the logging store; its public data plane, time periods and drift hints come from the SQLite catalog):

| Variable | Default | Purpose |
|---|---|---|
| `ROUTER_CORE_URL` | `http://127.0.0.1:8400` | Kernel base URL for graph/JEV management and decisions |
| `ROUTER_CORE_TIMEOUT_SECONDS` | `60` | Kernel HTTP timeout |
| `ROUTER_DB` | `router.db` | Peripheral SQLite: people, sessions, providers, model catalog, time periods, change records |
| `ROUTER_CONFIG` | `config.json` | The same core.json as the kernel: trusted-entry provider projection + logging store |
| `ROUTER_HOST` / `ROUTER_PORT` | `127.0.0.1` / `8400` | Public peripheral listener: console, `/admin`, `/v1` (compose publishes only `127.0.0.1:8401`) |
| `ROUTER_INTERNAL_HOST` / `ROUTER_INTERNAL_PORT` | `127.0.0.1` / `8402` | Internal kernel event-receiver listener: only `/internal/v1/decision-logs` + `/healthz`, never published (compose: container port 8400) |
| `ROUTER_TOKEN_FACTORY_BASE_URL` / `ROUTER_TOKEN_FACTORY_ADMIN_TOKEN` / `ROUTER_TOKEN_FACTORY_ADMIN_USER_ID` | empty / empty / `0` | Token-factory management plane for the console token catalog and root qualification; empty = not configured (endpoints degrade or 503 per operation) |
| `ROUTER_VICTORIALOGS_USERNAME` / `ROUTER_VICTORIALOGS_PASSWORD` | empty | VictoriaLogs Basic auth, only read when `logging.store=victorialogs`; never in core.json |
| `ROUTER_USER_AUTH` | `true` | Console authentication |
| `ROUTER_ADMIN_EMAIL` / `ROUTER_ADMIN_PASSWORD` | `admin@test.com` / `1qaz@WSX` | First-run admin account; the built-in default works on every bind, override both for a private deployment. On a non-loopback bind the password must still be at least 8 characters and not whitespace-only |
| `ROUTER_ADMIN_FORCE_RESET` | `false` | Explicitly authorizes the one-shot, batch-atomic reset of existing active accounts whose stored hash still accepts a public password other than the configured `ROUTER_ADMIN_PASSWORD`, an empty password or a password made only of spaces (to `ROUTER_ADMIN_PASSWORD`, revoking their sessions); non-loopback bind only |
| `ROUTER_SESSION_TTL_HOURS` | `168` | Console session lifetime |
| `ROUTER_IMAGE_UPSTREAM_TIMEOUT_SECONDS` | `300` | Sync image-generation upstream timeout (1–3600) |

The peripheral process holds **no JEV key and no JEV client**: JEV administration is proxied to the kernel, and the kernel's only key source is token-factory. The retired `ROUTER_JEV_URL`, `ROUTER_JEV_MODEL`, `ROUTER_JEV_TIMEOUT` and `ROUTER_SESSION_MAX_ENTRIES` variables are ignored — no `Settings` field reads them. `ROUTER_GRAPH_DIR` / `ROUTER_GRAPH_WRITER` are **rejected** at startup: the peripheral no longer reads or writes graph files; configure `graphs.directory` in the kernel `core.json` instead.

## API

Full field tables, request/response examples and the impact-confirmation flow live in the [backend API reference](docs/后端接口说明.md) (Chinese).

- **Kernel:** `POST /internal/v1/route-decision`, `/internal/v1/trees*` (including `PUT /trees/{id}/root-token`), `/internal/v1/try`, `POST /internal/v1/graph-batches`, `/internal/v1/jev-services*` (including `POST /jev-services/test`), `/healthz`, `/readyz`. No auth middleware and no console; protect it with the network boundary.
- **Peripheral:** the console and `/admin/*` APIs (trees/JEV proxies, token catalog, models, providers, time periods, users, logs), the standalone `POST /v1/chat/completions` + `/v1/images/generations`, the trusted internal `POST /internal/v1/chat/completions` + `/internal/v1/images/generations` (`X-RoutePilot-Authorization` only), and `POST /internal/v1/decision-logs` on the separate internal listener.
- `/v1/*`, `/healthz`, `/readyz` and `/console/*` need no auth; every other `/admin/*` route needs `Authorization: Bearer <token>`.
- `POST /admin/login` is the only public admin endpoint: email and password exchange for a token. Sessions default to 168 hours; logout, a password change or deleting the user revokes them.
- `viewer` can read only (`/admin/users*` is off-limits too); writes and user management need `admin`. With `ROUTER_USER_AUTH=0` everything is open and requests run as the service account.
- Data-plane errors are `{"error":{"message":"<machine code>"}}`; admin errors are `{"detail": ...}`, where graph/config validation failures carry an Issue array.
- `POST /v1/chat/completions` asks the kernel for a decision and always routes through the default graph; the `x-sr-session-id` header drives stickiness; client selection headers are rejected (`400 token_header_not_allowed`) and the retired `x-sr-department` header is rejected (`400 department_removed`). `x-sr-model` / `x-sr-selection` / `x-sr-tree-id` / `x-sr-graph-selection` / `x-sr-reasoning*` report the kernel decision. A kernel decision whose model/provider the peripheral catalog cannot execute returns 503 `execution_catalog_mismatch` without calling any upstream.

| Method and path | Service | Auth | Purpose |
|---|---|---|---|
| `POST /internal/v1/route-decision` | kernel | network boundary | One routing decision: real model, logical model, non-secret provider facts, tree/reasoning metadata; body `{text, requested_model, request_facts}` only |
| `POST /internal/v1/graph-batches` | kernel | network boundary | Atomic conditional multi-graph replacement used by peripheral catalog writes |
| `/internal/v1/trees*`, `/internal/v1/try` | kernel | network boundary | Graph management and dry-run (the peripheral proxies its `/admin/trees*`, `/admin/try` here) |
| `/internal/v1/jev-services*` | kernel | network boundary | Managed JEV catalog CRUD, impact preview and the standard draft connection test |
| `GET /healthz` / `GET /readyz` | both | public | Liveness / readiness (kernel: route set + `stale`; peripheral: SQLite) |
| `POST /v1/chat/completions`, `POST /v1/images/generations` | peripheral | public | Standalone data plane: kernel decision → peripheral Provider key → model upstream; chat JSON/SSE, image sync JSON |
| `POST /internal/v1/chat/completions`, `POST /internal/v1/images/generations` | peripheral | network boundary | Trusted gateway entries: `X-RoutePilot-Authorization` only, root identity → bound graph |
| `POST /internal/v1/decision-logs` | peripheral (internal listener) | network boundary | Kernel decision-event receiver (validated, schema 5, ≤1 MiB/event) |
| `GET /admin/requests/recent`, `/requests/{id}/detail`, `/requests/{id}/replay`, `POST /admin/requests/export` | peripheral | viewer | Memory decision-log list/detail/replay and NDJSON export |
| `POST /admin/login` / `POST /admin/logout` | peripheral | public / signed in | Console session |
| `GET /admin/me`, `POST /admin/me/password` | peripheral | signed in | Current user, password change |
| `GET/POST /admin/trees`, `GET/PUT/DELETE /admin/trees/{id}` | peripheral proxy | read / admin | Decision groups; create is always closed |
| `PUT /admin/trees/{id}/root-token` | peripheral proxy | admin | Main-KEY binding for one group |
| `POST /admin/trees/{id}/copy`, `/enable`, `/disable`, `/default` | peripheral proxy | admin | Copy and multi-graph lifecycle (first enable becomes default; default switch) |
| `POST /admin/try` | peripheral proxy | admin | Routing check against a draft graph (saved canvas or supplied root); requires `request_facts` |
| `POST /admin/test/chat/completions` | peripheral | admin | Test chat; `model=auto` asks the kernel, anything else is a fixed direct call through the peripheral catalog |
| `GET/POST /admin/models`, `GET/PUT/DELETE /admin/models/{id}` | peripheral | read / admin | Model registry; update/delete preview a 409 impact list and sync confirmed canvases |
| `GET /admin/model-catalog`, `POST /admin/fetch-models` | peripheral | read / admin | Provider presets, upstream model discovery |
| `GET /admin/providers`, `PUT/DELETE /admin/providers/{name}` | peripheral | read / admin | Providers; update previews a 409 impact list, delete is blocked while referenced |
| `GET/POST /admin/jev`, `GET/PUT/DELETE /admin/jev/{id}`, `GET /admin/jev/{id}/impact`, `POST /admin/jev/test` | peripheral proxy | read / admin | Managed JEV catalog (kernel fact source; window + `token_id` belong to each service) |
| `GET /admin/token-factory/tokens`, `GET /admin/token-factory/models` | peripheral | read / admin | Read-only token-factory token catalog (no keys) and per-token model availability |
| `GET/PUT /admin/time-periods` | peripheral | read / admin | Time periods |
| `GET /admin/requests/stats`, `GET /admin/overview`, `GET /admin/changes` | peripheral | viewer | Cache-window stats/overview, audit history |
| `GET/POST /admin/users`, `PUT/DELETE /admin/users/{id}`, `POST /admin/users/{id}/password` | peripheral | admin | Users |

### Errors

Data-plane (peripheral `/v1` and the internal entries):

| Status | Error `message` | Meaning |
|---|---|---|
| 400 | `invalid_json` / `body_must_be_object` / `messages_must_be_list` / `invalid_session_id` | Malformed body or session header |
| 400 | `token_header_not_allowed` | Client sent `x-sr-token-id` / `x-sr-parent-token-id` / `x-sr-token-name` |
| 400 | `department_removed` | Request carried the retired `x-sr-department` header |
| 400 | `invalid_decision_request` / `text_must_be_string` / `request_facts_required` / `invalid_request_facts` | Kernel decision DTO violations (kernel endpoint) |
| 413 | `request_too_large` | Body exceeds 10 MiB (data plane) or an event exceeds 1 MiB (log receiver) |
| 502 | `upstream_error` | Upstream 5xx or network failure |
| 503 | `execution_catalog_mismatch` | Kernel decision names a model/provider the execution catalog cannot handle; no upstream call |
| 503 | `no_valid_snapshot` | Kernel has never assembled a route set |
| 503 | `no_active_tree` | Empty route set: no enabled decision group |
| 503 | `no_default_tree` | Enabled graphs exist but none is the default graph |
| 503 | `no_available_backend` | All backends of the selected target unavailable |
| 503 | `upstream_model_invalid` | Empty/`auto` upstream model (fail closed) |
| 503 | `routing_failed` / `routing_invariant_violation` | Internal routing failure (kernel) |
| 503 | `core_unavailable` | The peripheral cannot reach the kernel |
| 503 | `token_factory_not_configured` / `token_factory_unavailable` | Identity/JEV operations while token-factory is not configured / configured but unreachable |

Admin:

| Status | Error | Meaning |
|---|---|---|
| 401 / 403 | `unauthorized…` / `forbidden…` | Not signed in / viewer write |
| 404 | `unknown request` | Decision event evicted from the cache, lost after a restart, or a schema-6 little record (never replayable) |
| 404 | `unknown tree <id>` | Graph id does not exist in the kernel |
| 409 | `default_graph_required` | Disabling the default graph while other graphs stay enabled |
| 409 | `graph_conflict` | Baseline or impact-list document hash is stale |
| 409 | `impact_confirmation_required` | Model/provider/JEV write affects canvases; confirm the listed document hashes |
| 409 | `provider_referenced` | Provider still used by a database model or a canvas model |
| 409 | `jev_service_referenced` | JEV service still referenced by graphs |
| 409 | string `tree <id> already exists` | Duplicate graph id (create/copy); plain string detail, no `code` |
| 422 | Issue array | Graph/config validation failed |
| 422 | `unknown_jev_service` / `jev_token_not_found` | Graph references an unregistered JEV service / its token no longer exists |
| 503 | `graph_storage_error` | Kernel graph storage unreadable/write failed, the loaded route set violates invariants, or a catalog batch's kernel commit/rollback double failure left graph files possibly half-updated (recovery journal kept for next-start restore; see Known limitations) |
| 503 | `core_unavailable` | Kernel unreachable while proxying graph management |
| 503 | `catalog_sync_diverged` | Kernel graph batch committed, but the peripheral SQLite commit **and** its compensating reverse batch failed; SQLite rolled back, kernel stays at the committed candidate state; reconcile kernel state manually (see Known limitations) |
| 503 | `catalog_write_failed` | Probe proved the kernel did not apply the batch; SQLite rolled back, safe to retry |
| 502 | string | JEV test or upstream model discovery failed |

Upstream 4xx responses pass through with their status and body; `/admin/test/chat/completions` additionally returns `404 unknown_model` and `422 invalid_model`.

Configuration endpoints: `/admin/models`, `/admin/providers`, `/admin/time-periods`. There is no generic `/admin/settings` API and no standalone JEV-window endpoint: the window lives on each managed JEV service.

## Tests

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

- `pytest` collects `tests/` (`testpaths` in `pyproject.toml`), runs the unit, contract and migration suites, starts no browser and does not collect `experiments/`. The real-HTTP acceptance suites are `tests/test_service_split_e2e.py` (two-app kernel+peripheral: graph lifecycle, `auto` decision, execution, JSON/SSE, event → cache → recent/replay → eviction, restart clearing the log), `tests/test_self_contained_e2e.py`, `tests/test_jev_managed_e2e.py` (managed JEV catalog, token-factory key resolution, standard connection test) and `tests/test_image_generations.py`.
- The VictoriaLogs live test (`tests/test_victorialogs_live.py`) only runs when `ROUTER_VICTORIALOGS_TEST_URL` is set; without it the external environment is reported as **unverified** — a mock is never presented as a real instance.
- Migration tests (`tests/test_migrate_v4_v5.py`, `test_migrate_v5_v6.py`, `test_migrate_v6_v7.py`, `test_migrate_v7_single_model.py`, `test_migrate_sqlite_jev_to_core.py`) cover dry-run/apply/no-op, missing mappings, multi-root splits, unreachable nodes, multi-model targets, instruction retirement and repeat runs.
- `node --test` runs the ES-module suites: graph/canonical behavior, draft state, the runtime helpers used by graph settings and impact confirmation, and the cross-runtime contract fixtures (`tests/fixtures/graph_contracts.json`).
- `npm run check:console` runs all Node test suites and the Playwright acceptance matrix against a temporary database, mock decision service and mock upstream. Screenshots are off by default; `QA_SCREENSHOTS=1` regenerates them. `QA_ONLY=<regex>` selects cases. Set `CHROME=/path/to/chrome` when Chromium is not in the default cache.
- `QA_ONLY=README node scripts/console_qa/readme_shots.mjs` regenerates the README screenshots in `assets/routepilot/{zh,en}/` from the same QA demo environment (real kernel/peripheral, mock upstream and token-factory, both locales). It is a manual asset tool and is not part of `npm run check:console`; `QA_ONLY=README` restricts the run to its own case, so the overview and log screenshots show exactly the deterministic 6 decisions it issues itself (the test-chat turns are captured last and do not enter that window).
- `.venv/bin/python scripts/i18n_dead_keys.py` lists console-dictionary keys that no page references (exit code 1 when any exist); it is a CI lint and is not part of the Playwright matrix.
- `docker compose -f scripts/docker/compose.yml config` statically validates the two-service deployment (services, volumes, healthchecks, no secret values). It uses the built-in first-deployment admin defaults when `ROUTER_ADMIN_EMAIL`/`ROUTER_ADMIN_PASSWORD` are absent (compose interpolates them with `${VAR:-default}`), so it renders without an env file; override both for a private deployment.

Experiments are standalone and excluded from the default run:

```bash
.venv/bin/python -m pytest -q experiments/jev-batch/test_spike_jev_batch.py
.venv/bin/python experiments/jev-batch/spike_jev_batch.py --samples /path/to/samples.jsonl --scenario all --dry-run
```

## Project layout

```
router/
  api/                 FastAPI apps (core_app/create_app/create_internal_app), routes, DTOs, exception mapping, proxy wiring, presenters
  control/             kernel graph/JEV-catalog writes, shared commit protocol, cross-service catalog compensation, impact lists, enable validation
  routing/
    graph/             graph model, validation, conditions, compiler, evaluator (fixed point, waves)
    service.py         sticky shortcut → evaluate → schedule orchestration
    scheduling.py      lease acquisition, exclusion filtering, sticky writes
    affinity.py        session-affinity LRU
    snapshot.py        immutable route-set snapshot assembly and compiled topology
    route_set.py       route-set invariants: default graph and root-token index
    tree.py            tree envelope codec and revision
    document.py        v7 graph document codec (kind/version/fields)
    request_facts.py   strict request-fact registry (has_tool_history)
    agent.py           experimental agent-node adapter (fixed instruction, boolean ports)
  decision_events.py   self-contained decision event schema 5/6, validation and projections
  decision_log_sink.py kernel best-effort async event sink (routepilot / disabled)
  decision_log_delivery.py peripheral cache + bounded VictoriaLogs delivery
  decision_log_store.py peripheral in-memory cache (dual budget)
  decision_log_store_victoria.py VictoriaLogs transport/query adapter
  decision_log_recovery.py one-shot startup recovery (schema 5/6 merge)
  core_client.py       peripheral → kernel HTTP client (decision and management)
  core_config.py       kernel config.json loader (jev section rejected)
  config_catalog.py    shared core.json catalog parsing (providers/periods/logging store)
  jev/                 systemone client, managed catalog value objects, token-factory key resolution, input window
  upstream/            execution catalog join (two credential channels), proxy transport, breaker
  store/               peripheral SQLite schema v8/repositories, kernel graph-file + JEV-catalog repositories, file batches
  console/             bilingual native ES Module console (peripheral-only)
configs/               v7 example decision groups + core.example.json; configs/cases/ holds the five portable demo cases
docs/                  design and operations notes; 后端接口说明.md and 决策图规范.md are the reference docs
tests/                 pytest suite and contract fixtures
scripts/               migration scripts, Node contract tests, Playwright QA + README screenshot retake, docker deployment helpers
experiments/jev-batch/ standalone JEV batch spike (historical)
assets/routepilot/     README screenshots
```
