/* RTDocument · v7 文档编解码与文档级投影
   ------------------------------------------------------------------
   ES module（浏览器 <script type="module"> / Node import 同一份源码）。

   本模块只做纯函数：整份 v7 文档的导入/导出、空白/最小决策组构造、envelope
   访问器与行为 canonical / 脏判定投影；不读 DOM、不发请求、不读图文件。
   依赖方向单向：document → graph / runtime-schema（graph 不反向导入本模块）。
   Python 事实源：router/routing/document.py、router/routing/tree.py
   （tree_from_dict / tree_to_dict / tree_behavior_dict）。

   严格自包含：导入文档必须携带完整四字段运行快照（扁平），导出时无条件平铺；
   缺字段/部分字段一律 graph_parse_error，不再维护「旧文档后补 runtime」分支。
   ------------------------------------------------------------------ */

import {
  clone,
  stableStringify,
  pyFloat,
  isRecord,
  isNonEmptyString,
  isFiniteNumber,
  hasOwnField,
  issue,
  finishIssues,
  RUNTIME_FIELDS,
  normalizeRuntime,
  pickRuntimeFields,
  runtimeOf,
  runtimeView,
  runtimeBehaviorView,
  runtimeBehaviorNumbers,
  findSecretField,
} from './runtime-schema.js';
import {
  KIND,
  VERSION,
  PARSE_ERROR_ZH,
  PARSE_ERROR_EN,
  graphOf,
  normalizeRootTokenId,
  rootTokenIdOf,
  validate,
  validateCanvas,
  layoutPositions,
  dispatchCanvas,
  collectCanvas,
  slotSortKey,
} from './graph.js';

const REJECT_MESSAGE = '只接受 sr-routing-graph v7（本期不做旧格式兼容与转换）';

/* ── 导入契约白名单：未知字段/未知类型/非法时区一律 graph_parse_error / invalid_timezone ── */
/* canvas 是可选顶层字段：画布坐标只出现在文档顶层，节点对象不再携带 position。 */
const IMPORT_FIELDS = [
  'kind', 'version', 'name', 'description', 'root_token_id', 'enabled', 'default',
  'timezone', 'sticky', 'root', 'canvas'
].concat(RUNTIME_FIELDS);

/* ── 1. envelope 访问器 ────────────────────────────────────────────── */

/* 决策组描述：非行为元数据（进 document_sha256，不进 tree_revision）。
   缺省/非字符串一律按空串处理，避免旧服务端回包让整页判成脏草稿。 */
function descriptionOf(tree) {
  const value = isRecord(tree) ? tree.description : '';
  return typeof value === 'string' ? value : '';
}

function envelopeParts(tree) {
  const value = isRecord(tree) ? tree : {};
  const sticky = isRecord(value.sticky) ? value.sticky : {};
  return {
    name: value.name == null ? '' : value.name,
    rootTokenId: rootTokenIdOf(value),
    timezone: isNonEmptyString(value.timezone) ? value.timezone : 'Asia/Shanghai',
    sticky: {
      enabled: sticky.enabled === true,
      ttl_seconds: isFiniteNumber(Number(sticky.ttl_seconds)) ? Number(sticky.ttl_seconds) : 1800
    },
    root: graphOf(value) || { id: 'root', type: 'graph', nodes: [], edges: [] }
  };
}

/* ── 2. 行为 canonical / changeKind ───────────────────────────────── */

/* 已下线的 target 字段：旧文档仍可导入，但不在草稿/导出里继续携带。 */
function stripRemovedTargetFields(root) {
  if (!isRecord(root) || !Array.isArray(root.nodes)) return root;
  root.nodes.forEach(node => {
    if (!isRecord(node) || node.type !== 'target') return;
    delete node.strategy;
    delete node.capability;
  });
  return root;
}

function normalizedNode(node, includeDisplay) {
  const output = { id: String(node.id == null ? '' : node.id), type: node.type };
  if (node.type === 'question') {
    output.question_type = node.question_type;
    /* 与 Python graph_behavior_dict / _node_to_dict 对齐：只投影该问题类型真正
       携带的字段，noul 不出现 options/criteria，choice 不出现 criteria，score 不
       出现 options。agent（实验）同理不投影 instructions：判定指令由服务端固定，
       不参与行为哈希。惰性空字段不进入 behavior，避免语义无变化的编辑 bump revision。 */
    if (node.question_type !== 'agent') output.instructions = node.instructions;
    if (node.question_type === 'choice' && Array.isArray(node.options) && node.options.length) {
      output.options = node.options.map(option => ({
        key: option && option.key,
        label: option && option.label,
        capability: option && option.capability
      }));
    } else if (node.question_type === 'score' && node.criteria != null) {
      output.criteria = Array.isArray(node.criteria)
        ? node.criteria.map(level => (typeof level === 'number' ? pyFloat(level) : level))
        : node.criteria;
    }
  } else if (node.type === 'logic') {
    output.operator = node.operator;
  } else if (node.type === 'condition') {
    output.source = node.source;
    if (Array.isArray(node.contains_any) && node.contains_any.length) {
      output.contains_any = node.contains_any.slice();
    }
    if (Array.isArray(node.periods) && node.periods.length) {
      output.periods = node.periods.slice();
    }
  } else if (node.type === 'target') {
    output.models = (Array.isArray(node.models) ? node.models : []).map(item => ({
      model: item && item.model,
      reasoning: item && item.reasoning != null ? item.reasoning : null
    }));
    output.priority = node.priority;
  }
  if (includeDisplay) {
    output.title = node.title == null ? '' : node.title;
    output.position = isRecord(node.position) &&
      isFiniteNumber(node.position.x) && isFiniteNumber(node.position.y)
      ? { x: node.position.x, y: node.position.y }
      : null;
  }
  return output;
}

function normalizedEdge(edge) {
  const condition = edge.condition;
  return {
    source: edge.source,
    source_port: edge.source_port,
    target: edge.target,
    target_port: edge.target_port,
    condition: condition == null ? null : {
      op: condition.op,
      /* 数值阈值在 Python 侧是 float（1 → "1.0"），布尔 is 保持 true/false。 */
      value: typeof condition.value === 'number' ? pyFloat(condition.value) : condition.value
    }
  };
}

function sortNodes(nodes) {
  return nodes.slice().sort((a, b) => {
    if (a.id < b.id) return -1;
    if (a.id > b.id) return 1;
    return 0;
  });
}

function sortEdges(edges) {
  return edges.slice().sort((a, b) => {
    if (a.target !== b.target) return a.target < b.target ? -1 : 1;
    const slotA = slotSortKey(a.target_port);
    const slotB = slotSortKey(b.target_port);
    if (slotA !== slotB) return slotA - slotB;
    if (a.source !== b.source) return a.source < b.source ? -1 : 1;
    if (a.source_port !== b.source_port) return a.source_port < b.source_port ? -1 : 1;
    return 0;
  });
}

function rootView(graph, includeDisplay) {
  const nodes = Array.isArray(graph.nodes) ? graph.nodes : [];
  const edges = Array.isArray(graph.edges) ? graph.edges : [];
  return {
    type: 'graph',
    error_fallback: graph.error_fallback == null ? null : graph.error_fallback,
    nodes: sortNodes(nodes.filter(node => isRecord(node)).map(node => normalizedNode(node, includeDisplay))),
    edges: sortEdges(edges.filter(edge => isRecord(edge)).map(normalizedEdge))
  };
}

function behaviorCanonical(tree) {
  const parts = envelopeParts(tree);
  const view = {
    root_token_id: parts.rootTokenId,
    timezone: parts.timezone,
    sticky: parts.sticky,
    root: rootView(parts.root, false)
  };
  /* 自包含运行配置属于行为：四字段参与 canonical（与服务端 tree_behavior_dict 同序）。
     整数值数字归一为 int、非整数走 Python repr，保证与 tree_revision_of 逐字节一致。 */
  const runtime = runtimeBehaviorView(tree);
  if (runtime) Object.assign(view, runtimeBehaviorNumbers(runtime));
  return stableStringify(view);
}

function editableCanonical(tree, stripPosition) {
  const parts = envelopeParts(tree);
  const view = rootView(parts.root, true);
  if (stripPosition) {
    view.nodes.forEach(node => { delete node.position; });
  }
  const canonical = {
    name: parts.name,
    description: descriptionOf(tree),
    root_token_id: parts.rootTokenId,
    timezone: parts.timezone,
    sticky: parts.sticky,
    root: view
  };
  /* runtime 变更属于 behavior（不是 display/layout），但必须参与 clean 判定。 */
  const runtime = runtimeBehaviorView(tree);
  if (runtime) canonical.runtime = runtime;
  return stableStringify(canonical);
}

function changeKind(before, after) {
  if (editableCanonical(before, false) === editableCanonical(after, false)) return 'clean';
  if (behaviorCanonical(before) !== behaviorCanonical(after)) return 'behavior';
  if (editableCanonical(before, true) !== editableCanonical(after, true)) return 'display';
  return 'layout';
}

/* ── 3. 完整性守卫 ────────────────────────────────────────────────── */

/* 导出前的完整性守卫：缺字段或部分运行字段 → 抛带字段名的明确错误。
   serialize() 使用它；API 保存 payload 的同等校验由 runtime-schema 的
   validateRuntime/runtimeDocumentView 负责（服务端同样会 422）。 */
function requireCompleteRuntime(value, action) {
  const runtime = runtimeOf(value);
  const missing = RUNTIME_FIELDS.filter(field => !runtime || !hasOwnField(runtime, field));
  if (missing.length) {
    throw new Error('画布缺少运行配置字段（' + action + '）：' + missing.join(', ') +
      '；四字段 backends/jev/jev_window/time_periods 必须成组出现');
  }
  const issues = [];
  const normalized = normalizeRuntime(pickRuntimeFields(runtime), issues);
  if (normalized === null) {
    const first = issues.find(item => item.code === 'graph_parse_error') || issues[0];
    throw new Error('画布运行配置非法（' + action + '）：' + (first ? first.zh : 'invalid runtime'));
  }
  return runtimeView(normalized);
}

/* ── 4. 导出 / 导入 ───────────────────────────────────────────────── */

function serialize(tree) {
  const parts = envelopeParts(tree);
  const description = descriptionOf(tree);
  const document = {
    kind: KIND,
    version: VERSION,
    name: parts.name,
    root_token_id: parts.rootTokenId,
    enabled: isRecord(tree) && tree.enabled === true,
    default: isRecord(tree) && tree.default === true,
    timezone: parts.timezone,
    sticky: parts.sticky,
    root: stripRemovedTargetFields(clone(parts.root))
  };
  /* description 只在非空时出现在导出文档里：空描述与旧文档保持同一字段集，
     parseImport 对缺省 description 仍然合法。 */
  if (description) document.description = description;
  /* 自包含文档：四字段无条件平铺（jev 可为 null）；缺字段/部分字段时抛明确错误，
     与 parseImport、服务端 tree_from_dict 一样不维护「旧文档」导出分支。 */
  Object.assign(document, requireCompleteRuntime(tree, '导出'));
  /* 导出：节点位置收集进顶层 canvas，节点对象只留逻辑字段；没有坐标时不输出 canvas。 */
  return JSON.stringify(collectCanvas(document, { round: true }), null, 2);
}

function parseImport(text) {
  if (typeof text !== 'string') {
    return { ok: false, error: '导入内容必须是 JSON 字符串', issues: [] };
  }
  let data;
  try {
    data = JSON.parse(text);
  } catch (error) {
    return { ok: false, error: 'JSON 解析失败：' + error.message, issues: [] };
  }
  if (!isRecord(data) || data.kind !== KIND || data.version !== VERSION) {
    /* 版本门：固定拒绝文案给用户，同时留一条 graph_parse_error 给调用方按码分流
       （英文逐字对齐内核 `only sr-routing-graph v7 is accepted`）。 */
    return {
      ok: false,
      error: REJECT_MESSAGE,
      issues: [issue('graph_parse_error', REJECT_MESSAGE,
        'only sr-routing-graph v7 is accepted')]
    };
  }
  const unknownImportFields = Object.keys(data).filter(key => IMPORT_FIELDS.indexOf(key) < 0).sort();
  if (unknownImportFields.length) {
    const text = '导入 envelope 含未知字段：' + unknownImportFields.join(', ');
    return {
      ok: false,
      error: text,
      issues: [issue('graph_parse_error', text, 'Import envelope has unknown fields: ' + unknownImportFields.join(', '))],
    };
  }
  /* canvas 与四字段 runtime 都是可选顶层字段：缺失不报，成组规则单独校验。 */
  /* description 是可选元数据：旧导出文档没有它也必须能导入。 */
  const missingImportFields = IMPORT_FIELDS
    .filter(field => field !== 'canvas' && field !== 'description' && RUNTIME_FIELDS.indexOf(field) < 0)
    .filter(field => !Object.prototype.hasOwnProperty.call(data, field)).sort();
  if (missingImportFields.length) {
    const fields = missingImportFields.join(', ');
    return {
      ok: false,
      error: PARSE_ERROR_ZH,
      issues: [issue(
        'graph_parse_error',
        '图解析失败：导入 envelope 缺少必需字段：' + fields,
        'Graph parse failed: import envelope is missing required fields: ' + fields
      )]
    };
  }
  /* v7 envelope：enabled/default 必须是 boolean 且 default => enabled；
     root_token_id 必须能规范化（失败转成 graph_parse_error，绝不让异常中断导入）。
     v5 的多令牌数组字段已从字段表移除：出现即未知字段，导入整体拒绝。 */
  const lifecycleIssues = [];
  if (typeof data.enabled !== 'boolean') {
    lifecycleIssues.push(issue('graph_parse_error', 'enabled 必须是 boolean',
      'enabled must be a boolean'));
  }
  if (typeof data.default !== 'boolean') {
    lifecycleIssues.push(issue('graph_parse_error', 'default 必须是 boolean',
      'default must be a boolean'));
  }
  if (data.default === true && data.enabled !== true) {
    lifecycleIssues.push(issue('graph_parse_error', 'default graph must be enabled',
      'default graph must be enabled'));
  }
  if (Object.prototype.hasOwnProperty.call(data, 'description') &&
      typeof data.description !== 'string') {
    lifecycleIssues.push(issue('graph_parse_error', 'description 必须是字符串',
      'description must be a string'));
  }
  let rootTokenId = 0;
  try {
    rootTokenId = normalizeRootTokenId(data.root_token_id);
  } catch (error) {
    lifecycleIssues.push(issue('graph_parse_error', 'root_token_id 非法：' + error.message,
      'Invalid root_token_id: ' + error.message));
  }
  if (lifecycleIssues.length) {
    return { ok: false, error: PARSE_ERROR_ZH, issues: finishIssues(lifecycleIssues) };
  }
  /* 密钥与派生的密钥状态只存在于服务端：文档任意层级出现即整体拒绝。 */
  const secretField = findSecretField(data);
  if (secretField) {
    const textZh = '导入文档不允许出现密钥字段：' + secretField;
    return {
      ok: false,
      error: textZh,
      issues: [issue(
        'graph_parse_error',
        textZh,
        'Import document must not contain secret fields: ' + secretField
      )]
    };
  }
  const raw = data.root;
  if (!isRecord(raw) || raw.type !== 'graph' || !Array.isArray(raw.nodes) || !Array.isArray(raw.edges)) {
    /* kind/version 正确的 v7 但 root 形状非法：按 §5.2 报 graph_parse_error（zh/en），
       固定拒绝文案只留给旧 jev / version 2 / 错误 kind。 */
    return {
      ok: false,
      error: PARSE_ERROR_ZH,
      issues: [issue('graph_parse_error', PARSE_ERROR_ZH, PARSE_ERROR_EN)]
    };
  }
  const graph = stripRemovedTargetFields(clone(raw));
  graph.id = isNonEmptyString(graph.id) ? graph.id : 'root';
  graph.type = 'graph';
  /* 非对象条目不做静默丢弃：保留在 tree 中交给 validate 报 graph_parse_error。 */
  if (!graph.error_fallback && graph.error_fallback !== null) graph.error_fallback = null;

  /* 严格单格式：节点对象不再接受 position，画布坐标只能来自顶层 canvas。 */
  const legacyPositions = graph.nodes.filter(node =>
    isRecord(node) && Object.prototype.hasOwnProperty.call(node, 'position'));
  if (legacyPositions.length) {
    const ids = legacyPositions.map(node => String(node.id || '')).sort().join(', ');
    return {
      ok: false,
      error: PARSE_ERROR_ZH,
      issues: [issue(
        'graph_parse_error',
        '图解析失败：节点对象不再接受 position 字段（画布坐标请改用顶层 canvas）：' + ids,
        'Graph parse failed: node objects no longer accept a position field (use the top-level canvas): ' + ids
      )]
    };
  }

  /* 四字段必须成组出现（严格自包含）：全缺失或部分缺失都整体拒绝，绝不再接受
     「旧文档」并交给数据库补齐。 */
  const missingRuntime = RUNTIME_FIELDS.filter(field => !hasOwnField(data, field)).sort();
  if (missingRuntime.length) {
    const textZh = '运行配置字段必须成组出现，缺少：' + missingRuntime.join(', ');
    return {
      ok: false,
      error: textZh,
      issues: [issue(
        'graph_parse_error',
        textZh,
        'Runtime fields must appear together; missing: ' + missingRuntime.join(', ')
      )]
    };
  }
  const runtimeIssues = [];
  const runtime = normalizeRuntime(pickRuntimeFields(data), runtimeIssues);
  /* 运行时默认值（jev 缺省键、key_env、reasoning_format）在导入时补齐，
     使 serialize(parseImport(x)) 稳定且行为 canonical 与 Python 一致。 */
  if (runtime === null) {
    return { ok: false, error: PARSE_ERROR_ZH, issues: finishIssues(runtimeIssues) };
  }

  /* canvas 形状/引用校验在分发前完成；坐标集中顶层 canvas，导入时分发回内部 node.position。 */
  const canvasIssues = [];
  validateCanvas(data.canvas, graph, canvasIssues);
  dispatchCanvas({ root: graph, canvas: data.canvas });

  const positions = layoutPositions('dag', graph);
  graph.nodes.forEach(node => {
    if (!isRecord(node)) return;
    const position = node.position;
    const valid = isRecord(position) && isFiniteNumber(position.x) && isFiniteNumber(position.y);
    if (!valid) {
      const fallback = positions[node.id] || { x: 30, y: 30 };
      node.position = { x: fallback.x, y: fallback.y };
    }
  });

  const rawSticky = data.sticky === null ? {} : data.sticky;
  const tree = {
    name: data.name,
    description: typeof data.description === 'string' ? data.description : '',
    root_token_id: rootTokenId,
    enabled: false,
    default: false,
    timezone: data.timezone,
    sticky: rawSticky,
    root: graph,
    /* 导入输出的内部树只带嵌套 runtime；保存/试算时再由 runtimeDocumentView 投影成
       扁平四字段（服务端文档形态），内部不保留任何「无 runtime」中间态。 */
    runtime: runtime
  };
  const issues = finishIssues(canvasIssues.concat(validate(tree)));
  /* 结构错误在应用前拒绝：非对象节点/边或非数组字段会让 renderAll 半途崩溃，
     必须让 applyImport 拿到 ok:false 而不是一个「带 Issue 的成功」。 */
  /* 拒绝文案：存在 graph_parse_error 时沿用固定解析失败文案（既有测试与
     toast 依赖它），其余硬错误（如 invalid_timezone）用其首条 Issue 文案。 */
  const parseError = issues.find(item => item.code === 'graph_parse_error');
  const hard = parseError || issues.find(item => item.level !== 'hint');
  if (hard) return { ok: false, error: parseError ? PARSE_ERROR_ZH : hard.zh, issues: issues };
  /* 合法输入通过校验后再归一 sticky。 */
  tree.sticky = {
    enabled: rawSticky.enabled === true,
    ttl_seconds: rawSticky.ttl_seconds === undefined ? 1800 : rawSticky.ttl_seconds
  };
  return { ok: true, tree: tree, issues: issues };
}

/* ── 5. 新建最小图 ─────────────────────────────────────────────────── */

/* 新建最小图：必须收到完整 runtime（调用方负责），模型也必须在 runtime 快照里
   （Python 保存时 target 引用快照外模型是硬错误）。缺 runtime、runtime 非法或
   模型不在快照里都抛明确错误，不做目录/默认物化。新建决策组走 createBlankTree。 */
function createMinimalTree(model, runtime) {
  const targetModel = isNonEmptyString(model)
    ? model
    : (isRecord(runtime) && isRecord(runtime.backends) &&
        Array.isArray(runtime.backends.models) && runtime.backends.models.length
      ? runtime.backends.models[0].id
      : '');
  const issues = [];
  const normalized = isRecord(runtime)
    ? normalizeRuntime(runtime, issues)
    : null;
  if (normalized === null) {
    const first = issues.find(item => item.code === 'graph_parse_error') || issues[0];
    throw new Error('createMinimalTree 需要完整运行配置：' +
      (first ? first.zh : 'runtime must be a complete backends/jev/jev_window/time_periods object'));
  }
  const known = normalized.backends.models.some(item => item && item.id === targetModel);
  if (!known) {
    throw new Error('运行配置中没有模型 ' + String(targetModel) +
      '：画布 target 必须引用运行配置内的模型（runtime is missing model ' + String(targetModel) + '）');
  }
  return {
    name: '新决策组',
    root_token_id: 0,
    enabled: false,
    default: false,
    timezone: 'Asia/Shanghai',
    sticky: { enabled: false, ttl_seconds: 1800 },
    runtime: normalized,
    root: {
      id: 'root',
      type: 'graph',
      nodes: [
        { id: 'start', type: 'start', position: { x: 40, y: 180 } },
        {
          id: 'target-1',
          type: 'target',
          models: [{ model: targetModel }],
          priority: 1,
          position: { x: 420, y: 180 }
        }
      ],
      edges: [
        {
          id: 'e-start-out-target-1-in_1',
          source: 'start',
          source_port: 'out',
          target: 'target-1',
          target_port: 'in_1',
          condition: null
        }
      ],
      error_fallback: 'target-1'
    }
  };
}

/* 空草稿（spec §6.2）：新建决策组不再依赖模型目录——start→target-1（无模型），
   backends 为空、jev 为 null，时段取全局 JSON 目录。服务端 create 对停用草稿
   接受空 target.models（启用时 target_models_required 仍强制绑模型）。 */
function createBlankTree(periods) {
  return {
    name: '新决策组',
    root_token_id: 0,
    enabled: false,
    default: false,
    timezone: 'Asia/Shanghai',
    sticky: { enabled: false, ttl_seconds: 1800 },
    runtime: {
      backends: { providers: [], models: [] },
      jev: null,
      jev_window: { input_tokens: 1024, context_tokens: 4096 },
      time_periods: (Array.isArray(periods) ? periods : []).filter(item => isRecord(item)),
    },
    root: {
      id: 'root', type: 'graph',
      nodes: [
        { id: 'start', type: 'start', position: { x: 40, y: 180 } },
        { id: 'target-1', type: 'target', models: [], priority: 1, position: { x: 420, y: 180 } },
      ],
      edges: [{
        id: 'e-start-out-target-1-in_1', source: 'start', source_port: 'out',
        target: 'target-1', target_port: 'in_1', condition: null,
      }],
      error_fallback: 'target-1',
    },
  };
}

/* ── 导出 ─────────────────────────────────────────────────────────── */

export {
  REJECT_MESSAGE,
  envelopeParts,
  descriptionOf,
  behaviorCanonical,
  changeKind,
  serialize,
  parseImport,
  createMinimalTree,
  createBlankTree,
};
