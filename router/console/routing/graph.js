/* RTGraph · 画布 v7 纯函数层（规格 §2.2–§2.8 / §5 / §6.1）
   ------------------------------------------------------------------
   ES module（浏览器 <script type="module"> / Node import 同一份源码）。

   约束：
   · 只做纯函数（不读 DOM、不读 window.MOCK、不发请求），可被 node 直测；
   · 所有函数显式接收 graph（root：{id,type,nodes,edges,error_fallback}）
     或完整 envelope（{name,root_token_id,enabled,default,timezone,sticky,root}）；
   · 算法移植自 docs/od-design/routing-canvas-2026-11-02/mock.js，但去掉了固定场景与组状态；
   · 运行配置 schema/规范化在 runtime-schema.js，整份 v7 文档编解码在 document.js；
     本模块不反向导入 document.js。
   ------------------------------------------------------------------ */

import {
  isRecord,
  isNonEmptyString,
  isFiniteNumber,
  issue,
  finishIssues,
  RUNTIME_FIELDS,
  addRuntimeEnvelopeIssues,
} from './runtime-schema.js';
/* 请求事实是 Core 与画布共用的封闭注册表：条件节点的 source=request +
   fact 只允许注册表里的 id（展示元数据同样来自这里，图契约不维护第二份）。 */
import { REQUEST_FACT_IDS } from './request-facts.js';

const VERSION = 7;
const KIND = 'sr-routing-graph';
const LIMITS = {
  nodes: 200,
  edges: 400,
  questions: 32,
  waves: 8,
  options: 255,
  criteriaMin: 2,
  criteriaMax: 10
};
const THRESHOLD_LIMIT = 1e9;
const NUM_OPS = ['gt', 'gte', 'lt', 'lte', 'eq', 'neq'];
const OP = { gt: '>', gte: '≥', lt: '<', lte: '≤', eq: '=', neq: '≠' };
const LOGIC = {
  and: { symbol: '∧', name: '与 AND' },
  or: { symbol: '∨', name: '或 OR' }
};
const NODE_TYPES = ['start', 'question', 'logic', 'condition', 'target'];
const NODE_ORDER = { start: 0, condition: 1, question: 2, logic: 3, target: 4 };
const PARSE_ERROR_ZH = '图解析失败：root 不符合 sr-routing-graph v7 结构（未知字段或类型非法）';
const PARSE_ERROR_EN = 'Graph parse failed: root does not conform to the sr-routing-graph v7 structure (unknown fields or invalid types)';
const HINTS = [
  '比较条件写在输入槽位上：数值线拖进任何布尔槽位后，点条件即可改成 > 0.75 这类阈值，不需要再放比较门。',
  '同一数值端口可以连到同一个判断门的两个槽位，分别写 > 0.3 与 < 0.8，就是区间条件。',
  '布尔槽位不写条件即为直接通过；要反向判断可以开启取反。',
  '条件阈值 0.65 / 0.70 / 0.60 是示例值：上线前请按实际问题独立校准。'
];
const HINT_EN = [
  'Comparison conditions live on input slots: drop a numeric edge into any boolean slot and edit the threshold (for example > 0.75); no separate comparison node is needed.',
  'Fan the same numeric output into two slots of one AND gate with > 0.3 and < 0.8 to express a range condition.',
  'A boolean slot without a condition passes through directly; enable negation for the opposite test.',
  'Thresholds 0.65 / 0.70 / 0.60 are examples: calibrate them for the real questions before enabling the graph.'
];

const P = (id, dir, type, extra) => Object.assign({ id, dir, type }, extra);
/* 这些节点字段的线上契约是数组；对象/数字会让卡片渲染 .map 直接抛错，
   因此 validate 视为结构错误（graph_parse_error），文档导入据此拒绝。 */
const ARRAY_NODE_FIELDS = ['models', 'options', 'contains_any', 'periods'];


function slotIndex(port) {
  const match = /^in_([1-9][0-9]*)$/.exec(typeof port === 'string' ? port : '');
  if (!match) return null;
  const index = Number(match[1]);
  return Number.isSafeInteger(index) && index <= LIMITS.edges ? index : null;
}

function slotSortKey(port) {
  const index = slotIndex(port);
  return index === null ? Number.MAX_SAFE_INTEGER : index;
}


/* ── 1. 图访问与端口 ───────────────────────────────────────────────── */

function graphOf(value) {
  if (isRecord(value)) {
    if (value.type === 'graph' && Array.isArray(value.nodes) && Array.isArray(value.edges)) return value;
    if (isRecord(value.root) && value.root.type === 'graph' &&
        Array.isArray(value.root.nodes) && Array.isArray(value.root.edges)) return value.root;
  }
  return null;
}

function findNode(graph, nodeId) {
  if (!graph || !Array.isArray(graph.nodes)) return null;
  return graph.nodes.find(node => node && node.id === nodeId) || null;
}

function edgesOf(graph) {
  return graph && Array.isArray(graph.edges) ? graph.edges.filter(edge => isRecord(edge)) : [];
}

function slotPorts(node, graphValue) {
  const used = edgesOf(graphValue)
    .filter(edge => edge.target === node.id)
    .map(edge => edge.target_port);
  let minSlots = 1;
  if (node.type === 'logic') minSlots = 2;
  let maxUsed = 0;
  used.forEach(port => {
    const index = slotIndex(port);
    if (index !== null) maxUsed = Math.max(maxUsed, index);
  });
  const total = Math.min(LIMITS.edges, Math.max(minSlots, maxUsed + 1));
  const isOr = node.type === 'question' || node.type === 'target';
  const slots = [];
  for (let index = 1; index <= total; index += 1) {
    const id = 'in_' + index;
    slots.push(P(id, 'in', 'boolean', {
      label: id,
      short: id,
      slot: true,
      occupied: used.indexOf(id) >= 0,
      desc: node.type === 'condition'
        ? '布尔输入槽位（任一真边到达即求值）。数值线必须配置比较条件；布尔线默认直接通过。'
        : isOr
          ? '布尔输入槽位（多个槽位按 OR）。数值线需要配置比较条件；布尔线默认直接通过。'
          : '布尔输入槽位，先按条件求值，再参与 ' + (LOGIC[node.operator] ? LOGIC[node.operator].name : '逻辑') + '；数值线必须配置比较条件。'
    }));
  }
  return slots;
}

function portsOf(node, graphValue) {
  if (!node || typeof node !== 'object') return [];
  switch (node.type) {
    case 'start':
      return [P('out', 'out', 'boolean', {
        label: 'out', short: 'true', desc: '恒为 true：连到哪些问题，哪些就是第一批问题'
      })];
    case 'question': {
      const list = slotPorts(node, graphValue);
      if (node.question_type === 'choice') {
        (Array.isArray(node.options) ? node.options : []).forEach(option => {
          const key = option && option.key;
          const label = option && option.label;
          list.push(P('selected.' + key, 'out', 'boolean', {
            label: '选中 · ' + label, short: '选中', group: 'option:' + key,
            optionLabel: label, desc: '「' + label + '」是否为本次最终选中项（true/false）'
          }));
          list.push(P('prob.' + key, 'out', 'number', {
            label: '置信度 · ' + label, short: '置信度', group: 'option:' + key,
            optionLabel: label, desc: '「' + label + '」的归一化概率 [0,1]；连入布尔槽位时需要写比较条件'
          }));
        });
        list.push(P('p_top', 'out', 'number', {
          label: 'p_top', short: 'p_top', group: 'summary', desc: '最高答案概率 [0,1]'
        }));
        list.push(P('margin', 'out', 'number', {
          label: 'margin', short: 'margin', group: 'summary', desc: '前两名概率差 [0,1]'
        }));
      } else if (node.question_type === 'noul') {
        list.push(P('yes', 'out', 'number', {
          label: 'yes · P(yes)', short: 'yes', group: 'summary',
          desc: 'P(yes)，范围 [0,1]；连入布尔槽位时需要写条件，例如 > 0.6'
        }));
        list.push(P('no', 'out', 'number', {
          label: 'no · 1-P(yes)', short: 'no', group: 'summary', desc: '1 - P(yes)，范围 [0,1]'
        }));
      } else if (node.question_type === 'score') {
        list.push(P('value', 'out', 'number', {
          label: 'value', short: 'value', group: 'summary',
          desc: '决策服务返回的有限数值（不归一化）'
        }));
      } else if (node.question_type === 'agent') {
        /* Agent（实验）：恰好两个互补布尔端口，不暴露阈值（spec §6.1）。
           noul 的数值 yes/no 端口保持不变，只有 agent 是二值 argmax。 */
        list.push(P('yes', 'out', 'boolean', {
          label: 'yes · 是', short: 'yes', group: 'summary',
          desc: '本次请求判定为 Agent 请求（argmax；0.5 平票确定性取否）'
        }));
        list.push(P('no', 'out', 'boolean', {
          label: 'no · 否', short: 'no', group: 'summary',
          desc: '与 yes 互补：本次请求不是 Agent 请求（JEV 失败不走这里）'
        }));
      }
      return list;
    }
    case 'logic': {
      const list = slotPorts(node, graphValue);
      list.push(P('out', 'out', 'boolean', {
        label: 'out', short: 'out', desc: '三值逻辑输出：true / false / unknown'
      }));
      return list;
    }
    case 'condition': {
      const list = slotPorts(node, graphValue);
      list.push(P('out', 'out', 'boolean', {
        label: 'out', short: 'out',
        desc: '被真边到达时求值（每请求至多一次）；命中为 true'
      }));
      return list;
    }
    case 'target':
      return slotPorts(node, graphValue);
    default:
      return [];
  }
}

function portOf(node, portId, graphValue) {
  return portsOf(node, graphValue).find(port => port.id === portId) || null;
}

function portDesc(node, portId, graphValue) {
  const port = portOf(node, portId, graphValue);
  return port ? port.desc : '';
}

function sourcePortOf(graphValue, edge) {
  const source = findNode(graphValue, edge.source);
  return source ? portOf(source, edge.source_port, graphValue) : null;
}

function edgeType(edge, graphValue) {
  const port = sourcePortOf(graphValue, edge);
  return port && port.type === 'number' ? 'number' : 'boolean';
}

function logicName(node) {
  return node && LOGIC[node.operator] ? LOGIC[node.operator].name : '逻辑门';
}

function nodeLabel(node) {
  if (!node) return '';
  if (node.type === 'start') return '开始';
  if (node.type === 'question') {
    if (node.question_type === 'choice') return '单选问题';
    if (node.question_type === 'noul') return '是否问题';
    /* agent 是实验类型：不落入打分问题的兜底分支。 */
    if (node.question_type === 'agent') return 'Agent 请求判断';
    return '打分问题';
  }
  if (node.type === 'logic') return LOGIC[node.operator] ? LOGIC[node.operator].name : '判断门';
  /* 条件来源是封闭枚举：非 text 不再一律当「时间段」（request 条件显示为请求事实）。 */
  if (node.type === 'condition') {
    if (node.source === 'text') return '文本关键词';
    if (node.source === 'periods') return '时间段';
    return '请求事实';
  }
  if (node.type === 'target') return node.title || node.id;
  return node.type;
}

/* ── 2. 槽位条件（六算子 + boolean + 三值） ───────────────────────── */

function conditionInvalidReason(edge, graphValue) {
  const source = findNode(graphValue, edge.source);
  const port = source ? portOf(source, edge.source_port, graphValue) : null;
  if (!port) return '来源端口不存在';
  const condition = edge.condition;
  if (port.type === 'number') {
    if (condition == null || typeof condition !== 'object') return '数值输入必须配置比较条件';
    if (NUM_OPS.indexOf(condition.op) < 0) return '比较算子必须是 > ≥ < ≤ = ≠ 之一';
    if (typeof condition.value !== 'number' || !Number.isFinite(condition.value)) return '比较阈值必须是有限数值';
    if (Math.abs(condition.value) > THRESHOLD_LIMIT) return '比较阈值绝对值不能超过 1e9';
    return null;
  }
  if (condition == null) return null;
  if (condition.op !== 'is' || typeof condition.value !== 'boolean') {
    return '布尔输入条件只支持默认通过与取反';
  }
  /* Agent（实验）的 yes/no 输出端口直接表达端口语义：取反边由服务端拒绝
     （spec §3.2.1 / §6.3，Issue agent_edge_condition_negated）。与 Python
     router/routing/graph/conditions.py 的 agent_boolean_negated 对齐；
     只影响 agent 源边，其它布尔源的取反语义保持不变。 */
  if (source.type === 'question' && source.question_type === 'agent' && condition.value === false) {
    return 'Agent 是/否输出端口直接表达端口语义，不允许取反';
  }
  return null;
}

function defaultCondition(sourceType) {
  return sourceType === 'number' ? { op: 'gt', value: 0.5 } : null;
}

function conditionLabel(edge, graphValue) {
  const type = edgeType(edge, graphValue);
  const condition = edge.condition;
  if (type === 'boolean') {
    if (!condition) return '= true';
    if (condition.op === 'is' && typeof condition.value === 'boolean') {
      return condition.value ? '= true' : '= false';
    }
    return '条件非法';
  }
  if (!condition || !OP[condition.op] || !isFiniteNumber(Number(condition.value))) return '未配置条件';
  return OP[condition.op] + ' ' + Number(condition.value);
}

function evaluateCondition(edge, graphValue, value) {
  const reason = conditionInvalidReason(edge, graphValue);
  if (reason) return { status: 'invalid', result: 'unknown', reason: reason };
  if (value === 'unknown' || value == null) return { status: 'unknown', result: 'unknown' };
  if (edgeType(edge, graphValue) === 'number') {
    if (typeof value !== 'number' || !Number.isFinite(value)) {
      return { status: 'invalid', result: 'unknown', reason: '数值输入必须是有限数值' };
    }
    const right = Number(edge.condition.value);
    let result;
    switch (edge.condition.op) {
      case 'gt': result = value > right; break;
      case 'gte': result = value >= right; break;
      case 'lt': result = value < right; break;
      case 'lte': result = value <= right; break;
      case 'eq': result = value === right; break;
      case 'neq': result = value !== right; break;
      default: result = 'unknown';
    }
    return result === 'unknown'
      ? { status: 'unknown', result: 'unknown' }
      : { status: result ? 'true' : 'false', result: result };
  }
  if (typeof value !== 'boolean') {
    return { status: 'invalid', result: 'unknown', reason: '布尔输入必须是 true / false' };
  }
  if (!edge.condition) return { status: value ? 'true' : 'false', result: value };
  const expected = !!edge.condition.value;
  return { status: value === expected ? 'true' : 'false', result: value === expected };
}

/* ── 3. 连线合法性（§2.4 / §2.6） ─────────────────────────────────── */

function reaches(graphValue, from, to, seen) {
  if (from === to) return true;
  const visited = seen || Object.create(null);
  if (visited[from]) return false;
  visited[from] = true;
  return edgesOf(graphValue).filter(edge => edge.source === from)
    .some(edge => reaches(graphValue, edge.target, to, visited));
}

function canConnect(graphValue, draft) {
  if (!isRecord(graphValue) || !Array.isArray(graphValue.nodes) || !Array.isArray(graphValue.edges)) {
    return { ok: false, reason: '图数据非法' };
  }
  const source = findNode(graphValue, draft.source);
  const target = findNode(graphValue, draft.target);
  if (!source || !target) return { ok: false, reason: '节点不存在' };
  if (source.id === target.id) return { ok: false, reason: '不能连接到节点自身' };
  const sourcePort = portOf(source, draft.source_port, graphValue);
  const targetPort = portOf(target, draft.target_port, graphValue);
  if (!sourcePort || !targetPort) return { ok: false, reason: '端口不存在（节点配置可能已变更）' };
  if (sourcePort.dir !== 'out' || targetPort.dir !== 'in') {
    return { ok: false, reason: '只能从输出端口连到输入槽位' };
  }
  if (!targetPort.slot) return { ok: false, reason: '目标不是输入槽位' };

  /* 导入会保留非对象条目交给 validate 报错；探测连线时不能因此抛异常。 */
  const edges = edgesOf(graphValue);
  const duplicated = edges.some(edge =>
    edge.source === draft.source && edge.source_port === draft.source_port &&
    edge.target === draft.target && edge.target_port === draft.target_port);
  if (duplicated) return { ok: false, reason: '这条连线已存在' };

  const occupied = edges.some(edge =>
    edge.target === draft.target && edge.target_port === draft.target_port);
  if (occupied) {
    return { ok: false, reason: '该输入槽位已连接一条线，请使用空槽位（数值线可以连到同一个节点的下一个 in_N）' };
  }

  if (sourcePort.type !== 'number' && sourcePort.type !== 'boolean') {
    return { ok: false, reason: '未知的输出类型' };
  }
  if (reaches(graphValue, target.id, source.id)) {
    return { ok: false, reason: '这条连线会形成环，图必须是有向无环图' };
  }
  return { ok: true };
}

function nextSlot(graphValue, nodeId) {
  const used = edgesOf(graphValue)
    .filter(edge => edge.target === nodeId)
    .map(edge => edge.target_port);
  for (let index = 1; index <= LIMITS.edges; index += 1) {
    if (used.indexOf('in_' + index) < 0) return 'in_' + index;
  }
  return null;
}

function addEdge(graphValue, draft) {
  const check = canConnect(graphValue, draft);
  if (!check.ok) return { ok: false, reason: check.reason };
  const source = findNode(graphValue, draft.source);
  const sourcePort = portOf(source, draft.source_port, graphValue);
  const type = sourcePort.type;
  let condition = draft.condition;
  if (condition === undefined) condition = defaultCondition(type);
  const base = 'e-' + draft.source + '-' + String(draft.source_port).replace(/\./g, '-') +
    '-' + draft.target + '-' + draft.target_port;
  let id = base;
  let suffix = 2;
  while (graphValue.edges.some(edge => edge.id === id)) {
    id = base + '-' + suffix;
    suffix += 1;
  }
  const edge = {
    id: id,
    source: draft.source,
    source_port: draft.source_port,
    target: draft.target,
    target_port: draft.target_port,
    condition: condition
  };
  graphValue.edges.push(edge);
  return { ok: true, edge: edge };
}

/* ── 4. 图编辑操作（原子、无悬空边） ───────────────────────────────── */

function removeEdge(graphValue, edgeId) {
  if (!graphValue || !Array.isArray(graphValue.edges)) return { ok: false, reason: '图数据非法' };
  const index = graphValue.edges.findIndex(edge => edge.id === edgeId);
  if (index < 0) return { ok: false, reason: '连线不存在：' + edgeId };
  const edge = graphValue.edges.splice(index, 1)[0];
  return { ok: true, edge: edge };
}

function removeNode(graphValue, nodeId) {
  if (!graphValue || !Array.isArray(graphValue.nodes) || !Array.isArray(graphValue.edges)) {
    return { ok: false, reason: '图数据非法' };
  }
  const index = graphValue.nodes.findIndex(node => node && node.id === nodeId);
  if (index < 0) return { ok: false, reason: '节点不存在：' + nodeId };
  const node = graphValue.nodes.splice(index, 1)[0];
  const removed = [];
  for (let cursor = graphValue.edges.length - 1; cursor >= 0; cursor -= 1) {
    const edge = graphValue.edges[cursor];
    if (edge.source === nodeId || edge.target === nodeId) removed.unshift(graphValue.edges.splice(cursor, 1)[0]);
  }
  const fallbackCleared = [];
  if (graphValue.error_fallback === nodeId) {
    graphValue.error_fallback = null;
    fallbackCleared.push('error_fallback');
  }
  return { ok: true, node: node, edges: removed, fallbackCleared: fallbackCleared };
}

function removeOption(graphValue, nodeId, key) {
  const node = findNode(graphValue, nodeId);
  if (!node) return { ok: false, reason: '节点不存在：' + nodeId };
  if (node.type !== 'question' || node.question_type !== 'choice') {
    return { ok: false, reason: '只有 choice 问题有选项' };
  }
  const options = Array.isArray(node.options) ? node.options : [];
  const index = options.findIndex(option => option && option.key === key);
  if (index < 0) return { ok: false, reason: '选项不存在：' + key };
  const option = options.splice(index, 1)[0];
  const ports = ['selected.' + key, 'prob.' + key];
  const removed = [];
  for (let cursor = graphValue.edges.length - 1; cursor >= 0; cursor -= 1) {
    const edge = graphValue.edges[cursor];
    if (edge.source === nodeId && ports.indexOf(edge.source_port) >= 0) {
      removed.unshift(graphValue.edges.splice(cursor, 1)[0]);
    }
  }
  return { ok: true, option: option, edges: removed };
}

function renameOptionKey(graphValue, nodeId, oldKey, newKey) {
  const node = findNode(graphValue, nodeId);
  if (!node) return { ok: false, reason: '节点不存在：' + nodeId };
  if (node.type !== 'question' || node.question_type !== 'choice') {
    return { ok: false, reason: '只有 choice 问题有选项' };
  }
  const options = Array.isArray(node.options) ? node.options : [];
  const option = options.find(item => item && item.key === oldKey);
  if (!option) return { ok: false, reason: '选项不存在：' + oldKey };
  if (typeof newKey !== 'string' || newKey.trim() === '') {
    return { ok: false, reason: '选项 key 不能为空' };
  }
  const value = newKey.trim();
  if (/\s/.test(value)) return { ok: false, reason: '选项 key 不能包含空白字符' };
  if (value.indexOf('.') >= 0) return { ok: false, reason: '选项 key 不能包含句点（端口名分隔符）' };
  if (value.length > 64) return { ok: false, reason: '选项 key 不能超过 64 个字符' };
  if (value === oldKey) return { ok: true, key: value, edges: [] };
  if (options.some(item => item && item.key === value)) {
    return { ok: false, reason: '选项 key 已存在：' + value };
  }
  option.key = value;
  /* 端口名来自用户输入（如 constructor / toString）：用无原型对象避免命中原型链。 */
  const mapping = Object.create(null);
  mapping['selected.' + oldKey] = 'selected.' + value;
  mapping['prob.' + oldKey] = 'prob.' + value;
  const updated = [];
  edgesOf(graphValue).forEach(edge => {
    if (edge.source === nodeId && Object.prototype.hasOwnProperty.call(mapping, edge.source_port)) {
      edge.source_port = mapping[edge.source_port];
      updated.push(edge);
    }
  });
  return { ok: true, key: value, edges: updated };
}

/* ── 5. 校验（§5；客户端即时反馈，Issue 形状与 422 detail 一致） ───── */


function hintIssues() {
  return HINTS.map((text, index) => ({
    code: 'hint',
    level: 'hint',
    zh: text,
    en: HINT_EN[index],
    node_id: '',
    edge_id: '',
    port: ''
  }));
}

/* source=request 条件的三类配置错误文案（第四类 unexpected_request_fact 反向约束
   由 text/periods 分支独立报出）。kind 与 Python validate.py 完全一致。 */
function requestFactIssueMessages(kind, node) {
  const id = node.id;
  if (kind === 'unknown_request_fact') {
    const fact = String(node.fact == null ? '' : node.fact);
    return {
      zh: '条件节点配置非法：未知请求事实 ' + fact + '（' + id + '）',
      en: 'Invalid condition node: unknown request fact ' + fact + ' (' + id + ')'
    };
  }
  if (kind === 'request_fact_config_forbidden') {
    return {
      zh: '条件节点配置非法：source=request 不允许 contains_any / periods（' + id + '）',
      en: 'Invalid condition node: source=request must not carry contains_any / periods (' + id + ')'
    };
  }
  return {
    zh: '条件节点配置非法：source=request 需要 fact（' + id + '）',
    en: 'Invalid condition node: source=request requires a fact (' + id + ')'
  };
}

/* Agent（实验）节点的语义拒绝文案：与 Python validate.py 的
   agent_instructions_forbidden / agent_fields_forbidden 一一对应。 */
function agentQuestionIssueMessages(kind, node) {
  const id = node.id;
  if (kind === 'agent_instructions_forbidden') {
    return {
      zh: 'Agent 问题节点配置非法：判定指令由服务端固定，不允许自定义 instructions（' + id + '）',
      en: 'Invalid agent question: the judgment instruction is server-owned and must not carry custom instructions (' + id + ')'
    };
  }
  return {
    zh: 'Agent 问题节点配置非法：不允许 options / criteria（' + id + '）',
    en: 'Invalid agent question: must not carry options / criteria (' + id + ')'
  };
}


/* 运行配置 schema/校验在 runtime-schema.js：严格解析与旧文档控制字段拒绝都由
   validateRuntime 负责，本模块的图结构校验不再维护运行配置路径。 */
/* API envelope 是内部树形态：runtime 以嵌套对象携带；扁平四字段也接受（Python tree_to_dict）。 */
const ENVELOPE_FIELDS = [
  'id', 'name', 'description', 'enabled', 'default', 'root_token_id', 'timezone', 'sticky',
  'root', 'tree_revision', 'updated_at', 'runtime', 'document_sha256'
].concat(RUNTIME_FIELDS);
const ROOT_FIELDS = ['id', 'type', 'nodes', 'edges', 'error_fallback'];
/* 导入文档的节点契约：只有逻辑字段。内部草稿节点仍保留 position 工作状态。 */
const NODE_FIELDS = {
  start: ['id', 'type', 'title'],
  question: ['id', 'type', 'question_type', 'instructions', 'title', 'options', 'criteria'],
  logic: ['id', 'type', 'operator', 'title'],
  condition: ['id', 'type', 'source', 'contains_any', 'periods', 'title'],
  /* strategy / capability 已下线；仍允许旧文档携带（读取时忽略，导出时丢弃）。 */
  target: ['id', 'type', 'models', 'priority', 'strategy', 'capability', 'title'],
};
const EDGE_FIELDS = ['id', 'source', 'source_port', 'target', 'target_port', 'condition'];
const QUESTION_TYPES = ['choice', 'noul', 'score', 'agent'];

function isTimeZone(value) {
  if (!isNonEmptyString(value)) return false;
  try {
    new Intl.DateTimeFormat('en-US', { timeZone: value }).format(new Date());
    return true;
  } catch (error) {
    return false;
  }
}

function addUnknownFields(value, allowed, label, issues, nodeId) {
  if (!isRecord(value)) return;
  const unknown = Object.keys(value).filter(key => allowed.indexOf(key) < 0).sort();
  if (!unknown.length) return;
  issues.push(issue(
    'graph_parse_error',
    label + ' 含未知字段：' + unknown.join(', '),
    label + ' has unknown fields: ' + unknown.join(', '),
    { node_id: nodeId || '' }
  ));
}

/* 画布坐标集中在文档顶层 canvas：{node_id: {x, y}}，引用不存在的节点一律拒绝。 */
function validateCanvas(value, graph, issues) {
  if (value === undefined) return;
  if (!isRecord(value)) {
    issues.push(issue('graph_parse_error', 'canvas 必须是对象', 'canvas must be an object'));
    return;
  }
  const nodeIds = new Set((Array.isArray(graph.nodes) ? graph.nodes : [])
    .filter(isRecord)
    .map(node => (isNonEmptyString(node.id) ? node.id : ''))
    .filter(Boolean));
  Object.keys(value).forEach(nodeId => {
    if (!nodeIds.has(nodeId)) {
      issues.push(issue('graph_parse_error', 'canvas 引用了不存在的节点：' + nodeId,
        'canvas references an unknown node: ' + nodeId, { node_id: nodeId }));
      return;
    }
    const coords = value[nodeId];
    if (!isRecord(coords)) {
      issues.push(issue('graph_parse_error', 'canvas.' + nodeId + ' 必须是 {x,y} 对象',
        'canvas.' + nodeId + ' must be an {x,y} object', { node_id: nodeId }));
      return;
    }
    addUnknownFields(coords, ['x', 'y'], 'canvas.' + nodeId, issues, nodeId);
    if (!isFiniteNumber(coords.x) || !isFiniteNumber(coords.y)) {
      issues.push(issue('graph_parse_error', 'canvas.' + nodeId + ' 的 x/y 必须是有限数值',
        'canvas.' + nodeId + '.x/y must be finite numbers', { node_id: nodeId }));
    }
  });
}

function validateContract(value, graph, issues) {
  addUnknownFields(graph, ROOT_FIELDS, 'graph', issues, '');
  validateCanvas(value.canvas, graph, issues);
  graph.nodes.filter(isRecord).forEach(node => {
    const allowed = Object.prototype.hasOwnProperty.call(NODE_FIELDS, node.type) ? NODE_FIELDS[node.type] : null;
    /* NODE_FIELDS 是文档契约（节点不含 position）；内部草稿保留 node.position
       工作状态，因此内部校验放行它，文档级严格性由 document.parseImport 在分发前检查。 */
    if (allowed) {
      addUnknownFields(node, allowed.concat('position'), node.type + ' node', issues, String(node.id || ''));
    }
    if (node.type === 'question' && QUESTION_TYPES.indexOf(node.question_type) < 0) {
      issues.push(issue('graph_parse_error', '未知问题类型：' + String(node.question_type),
        'Unknown question type: ' + String(node.question_type), { node_id: String(node.id || '') }));
    }
    if (node.type === 'condition' && ['text', 'periods'].indexOf(node.source) < 0) {
      issues.push(issue('graph_parse_error', '未知条件来源：' + String(node.source),
        'Unknown condition source: ' + String(node.source), { node_id: String(node.id || '') }));
    }
    (Array.isArray(node.options) ? node.options : []).filter(isRecord).forEach(option => {
      addUnknownFields(option, ['key', 'label', 'capability'], 'question option', issues, String(node.id || ''));
    });
    (Array.isArray(node.models) ? node.models : []).filter(isRecord).forEach(model => {
      addUnknownFields(model, ['model', 'reasoning'], 'target model', issues, String(node.id || ''));
    });
    /* v7 收口：target 最多一个模型（与 Python model.py「at most one model」一致）。 */
    if (node.type === 'target' && Array.isArray(node.models) && node.models.length > 1) {
      issues.push(issue('graph_parse_error', 'target 最多一个模型',
        'target accepts at most one model', { node_id: String(node.id || '') }));
    }
  });
  graph.edges.filter(isRecord).forEach(edge => {
    addUnknownFields(edge, EDGE_FIELDS, 'edge', issues, String(edge.target || ''));
    if (isRecord(edge.condition)) {
      addUnknownFields(edge.condition, ['op', 'value'], 'edge condition', issues, String(edge.target || ''));
    }
  });
  if (value !== graph && isRecord(value) && isRecord(value.root)) {
    addUnknownFields(value, ENVELOPE_FIELDS, 'tree', issues, '');
    if (typeof value.name !== 'string') {
      issues.push(issue('graph_parse_error', 'tree.name 必须是字符串', 'tree.name must be a string'));
    }
    /* description 是可选非行为元数据（进 document_sha256，不进 tree_revision）：
       缺省合法；出现时必须是字符串，null 只允许出现在 PUT 请求体里。 */
    if (Object.prototype.hasOwnProperty.call(value, 'description') &&
        typeof value.description !== 'string') {
      issues.push(issue('graph_parse_error', 'tree.description 必须是字符串',
        'tree.description must be a string'));
    }
    if (Object.prototype.hasOwnProperty.call(value, 'enabled') && typeof value.enabled !== 'boolean') {
      issues.push(issue('graph_parse_error', 'enabled 必须是 boolean', 'enabled must be a boolean'));
    }
    if (Object.prototype.hasOwnProperty.call(value, 'default') && typeof value.default !== 'boolean') {
      issues.push(issue('graph_parse_error', 'default 必须是 boolean', 'default must be a boolean'));
    }
    if (value.default === true && value.enabled !== true) {
      issues.push(issue('graph_parse_error', 'default graph must be enabled',
        'default graph must be enabled'));
    }
    if (Object.prototype.hasOwnProperty.call(value, 'root_token_id')) {
      try {
        normalizeRootTokenId(value.root_token_id);
      } catch (error) {
        issues.push(issue('graph_parse_error', 'root_token_id 非法：' + error.message,
          'Invalid root_token_id: ' + error.message));
      }
    }
    if (!isNonEmptyString(value.timezone)) {
      issues.push(issue('graph_parse_error', 'timezone 必须是非空字符串', 'timezone must be a nonempty string'));
    } else if (!isTimeZone(value.timezone)) {
      issues.push(issue('invalid_timezone', '时区非法：' + value.timezone,
        'Invalid timezone: ' + value.timezone));
    }
    if (!isRecord(value.sticky)) {
      issues.push(issue('graph_parse_error', 'sticky 必须是对象', 'sticky must be an object'));
    } else {
      addUnknownFields(value.sticky, ['enabled', 'ttl_seconds'], 'sticky', issues, '');
      if (Object.prototype.hasOwnProperty.call(value.sticky, 'enabled') &&
          typeof value.sticky.enabled !== 'boolean') {
        issues.push(issue('graph_parse_error', 'sticky.enabled 必须是 boolean',
          'sticky.enabled must be a boolean'));
      }
      if (Object.prototype.hasOwnProperty.call(value.sticky, 'ttl_seconds') &&
          (!Number.isInteger(value.sticky.ttl_seconds) ||
           value.sticky.ttl_seconds < 1 || value.sticky.ttl_seconds > 31536000)) {
        issues.push(issue('graph_parse_error', 'sticky.ttl_seconds 必须是 [1,31536000] 内的整数',
          'sticky.ttl_seconds must be an integer in [1,31536000]'));
      }
    }
    addRuntimeEnvelopeIssues(value, issues);
  }
}

function validate(value) {
  const graph = graphOf(value);
  if (!graph) {
    return finishIssues([issue('graph_parse_error', PARSE_ERROR_ZH, PARSE_ERROR_EN)]);
  }
  const issues = [];
  const nodes = graph.nodes.filter(node => isRecord(node));
  const edges = graph.edges.filter(edge => isRecord(edge));
  if (nodes.length !== graph.nodes.length) {
    issues.push(issue('graph_parse_error', '存在非法节点（不是对象）', 'Invalid node entry (not an object)'));
  }
  if (edges.length !== graph.edges.length) {
    issues.push(issue('graph_parse_error', '存在非法连线（不是对象）', 'Invalid edge entry (not an object)'));
  }
  validateContract(value, graph, issues);

  /* 用户数据做 key 的映射一律用无原型对象，避免 constructor / __proto__ 误判。 */
  const byId = Object.create(null);
  const duplicates = Object.create(null);
  nodes.forEach(node => {
    if (!isNonEmptyString(node.id)) {
      issues.push(issue('graph_parse_error', '节点缺少非空 id', 'Node is missing a non-empty id'));
      return;
    }
    if (byId[node.id]) {
      duplicates[node.id] = true;
      return;
    }
    byId[node.id] = node;
  });
  Object.keys(duplicates).sort().forEach(id => {
    issues.push(issue('duplicate_node_id', '节点 id 重复：' + id, 'Duplicate node id: ' + id, { node_id: id }));
  });

  const edgeIds = Object.create(null);
  edges.forEach(edge => {
    if (!isNonEmptyString(edge.id)) {
      issues.push(issue('graph_parse_error', '连线缺少非空 id', 'Edge is missing a non-empty id'));
      return;
    }
    if (edgeIds[edge.id]) {
      issues.push(issue('duplicate_edge_id', '边 id 重复：' + edge.id, 'Duplicate edge id: ' + edge.id, { edge_id: edge.id }));
    }
    edgeIds[edge.id] = true;
  });

  const startCount = nodes.filter(node => node.type === 'start').length;
  if (startCount !== 1) {
    issues.push(issue(
      'start_count',
      'start 节点数量必须为 1（当前 ' + startCount + ' 个）',
      'Exactly one start node is required (found ' + startCount + ')'
    ));
  }

  nodes.forEach(node => {
    /* 字段类型属于结构契约：非数组的同名字段先报 graph_parse_error，
       避免后续 renderAll 在 cards.js 里 .map 崩溃（半应用状态）。 */
    ARRAY_NODE_FIELDS.forEach(field => {
      if (Object.prototype.hasOwnProperty.call(node, field) && !Array.isArray(node[field])) {
        const id = String(node.id == null ? '' : node.id);
        issues.push(issue(
          'graph_parse_error',
          '节点字段 ' + field + ' 必须是数组（' + id + '）',
          'Node field ' + field + ' must be an array (' + id + ')',
          { node_id: id }
        ));
      }
    });
    if (NODE_TYPES.indexOf(node.type) < 0) {
      issues.push(issue(
        'graph_parse_error',
        '未知节点类型：' + String(node.type) + '（本期只支持 start / question / logic / condition / target）',
        'Unknown node type: ' + String(node.type),
        { node_id: String(node.id || '') }
      ));
      return;
    }
    if (node.type === 'condition') {
      if (node.source === 'text' && (!Array.isArray(node.contains_any) || node.contains_any.length === 0)) {
        issues.push(issue(
          'condition_config_invalid',
          '条件节点配置非法：source=text 需要非空 contains_any（' + node.id + '）',
          'Invalid condition node: source=text requires a non-empty contains_any (' + node.id + ')',
          { node_id: node.id }
        ));
      }
      if (node.source === 'periods' && (!Array.isArray(node.periods) || node.periods.length === 0)) {
        issues.push(issue(
          'condition_config_invalid',
          '条件节点配置非法：source=periods 需要非空时段列表（' + node.id + '）',
          'Invalid condition node: source=periods requires a non-empty period list (' + node.id + ')',
          { node_id: node.id }
        ));
      }
      /* request 条件统一走事实注册表：与 Python
         router/routing/graph/validate.py 的四类 condition_config_invalid 逐字对齐
         （code + params.kind / params.fact），不做 per-fact 分支。 */
      if (node.source === 'request') {
        let kind = null;
        if (!node.fact) {
          kind = 'request_fact_required';
        } else if (REQUEST_FACT_IDS.indexOf(node.fact) < 0) {
          kind = 'unknown_request_fact';
        } else if ((Array.isArray(node.contains_any) && node.contains_any.length) ||
                   (Array.isArray(node.periods) && node.periods.length)) {
          kind = 'request_fact_config_forbidden';
        }
        if (kind) {
          const messages = requestFactIssueMessages(kind, node);
          issues.push(issue(
            'condition_config_invalid',
            messages.zh,
            messages.en,
            { node_id: node.id, params: { kind: kind, fact: node.fact || '' } }
          ));
        }
      } else if (node.fact != null) {
        /* 反向约束：text / periods 条件不得携带 fact（Python 的
           unexpected_request_fact），同样保留 fact 参数便于客户端排序定位。 */
        issues.push(issue(
          'condition_config_invalid',
          '条件节点配置非法：source=' + String(node.source) + ' 不允许携带 fact（' + node.id + '）',
          'Invalid condition node: source=' + String(node.source) + ' must not carry a fact (' + node.id + ')',
          { node_id: node.id, params: { kind: 'unexpected_request_fact', fact: node.fact } }
        ));
      }
    }
    if (node.type === 'question') {
      /* agent（实验）：判定指令由服务端固定，文档携带自定义 instructions /
         options / criteria 一律拒绝。语义码与 Python
         router/routing/graph/validate.py 的 question_incomplete + params.kind
         逐字对齐（agent_instructions_forbidden / agent_fields_forbidden）。 */
      if (node.question_type === 'agent') {
        let kind = null;
        if (isNonEmptyString(node.instructions) && node.instructions.trim()) {
          kind = 'agent_instructions_forbidden';
        } else if ((Array.isArray(node.options) && node.options.length) ||
                   node.criteria != null) {
          kind = 'agent_fields_forbidden';
        }
        if (kind) {
          const messages = agentQuestionIssueMessages(kind, node);
          issues.push(issue(
            'question_incomplete',
            messages.zh,
            messages.en,
            { node_id: node.id, params: { kind: kind } }
          ));
        }
      } else if (!isNonEmptyString(node.instructions)) {
        issues.push(issue(
          'question_incomplete',
          '问题说明不能为空：' + node.id,
          'Question instructions must not be empty: ' + node.id,
          { node_id: node.id }
        ));
      }
      if (node.question_type === 'choice') {
        const options = Array.isArray(node.options) ? node.options : [];
        if (options.length < 2) {
          issues.push(issue(
            'question_incomplete',
            'choice 选项至少需要 2 个（当前 ' + options.length + ' 个）：' + node.id,
            'A choice question needs at least 2 options (found ' + options.length + '): ' + node.id,
            { node_id: node.id }
          ));
        }
        if (options.length > LIMITS.options) {
          issues.push(issue(
            'limit_exceeded',
            '选项数量超过上限 ' + LIMITS.options + '（当前 ' + options.length + ' 个）：' + node.id,
            'Too many options: limit is ' + LIMITS.options + ' (found ' + options.length + '): ' + node.id,
            { node_id: node.id }
          ));
        }
        const keys = Object.create(null);
        const labels = Object.create(null);
        options.forEach(option => {
          if (!isRecord(option)) {
            issues.push(issue('question_incomplete', '选项必须是对象：' + node.id, 'Option must be an object: ' + node.id, { node_id: node.id }));
            return;
          }
          const key = option.key;
          if (!isNonEmptyString(key)) {
            issues.push(issue('question_incomplete', '选项 key 不能为空：' + node.id, 'Option key must not be empty: ' + node.id, { node_id: node.id }));
          } else if (keys[key]) {
            issues.push(issue('question_incomplete', '选项 key 重复：' + key + '（' + node.id + '）', 'Duplicate option key: ' + key + ' (' + node.id + ')', { node_id: node.id }));
          }
          if (isNonEmptyString(key)) keys[key] = true;
          const label = option.label;
          if (!isNonEmptyString(label)) {
            issues.push(issue('question_incomplete', '选项 label 不能为空：' + String(key) + '（' + node.id + '）', 'Option label must not be empty: ' + String(key) + ' (' + node.id + ')', { node_id: node.id }));
          } else if (labels[label]) {
            issues.push(issue('question_incomplete', '选项 label 重复：' + label + '（' + node.id + '）', 'Duplicate option label: ' + label + ' (' + node.id + ')', { node_id: node.id }));
          }
          if (isNonEmptyString(label)) labels[label] = true;
          if (!isNonEmptyString(option.capability)) {
            issues.push(issue('question_incomplete', '选项 capability 不能为空：' + String(key) + '（' + node.id + '）', 'Option capability must not be empty: ' + String(key) + ' (' + node.id + ')', { node_id: node.id }));
          }
        });
      }
      if (node.question_type === 'score') {
        if (node.criteria == null) {
          issues.push(issue(
            'score_criteria_required',
            'score 问题必须配置评分档 criteria：' + node.id,
            'A score question requires criteria levels: ' + node.id,
            { node_id: node.id }
          ));
        } else {
          const levels = node.criteria;
          const broken = !Array.isArray(levels) ||
            levels.length < LIMITS.criteriaMin || levels.length > LIMITS.criteriaMax ||
            levels.some(level => !isFiniteNumber(level));
          if (broken) {
            issues.push(issue(
              'score_criteria_invalid',
              'score 的 criteria 必须是 ' + LIMITS.criteriaMin + '–' + LIMITS.criteriaMax + ' 个有限数值：' + node.id,
              'Score criteria must be ' + LIMITS.criteriaMin + ' to ' + LIMITS.criteriaMax + ' finite numbers: ' + node.id,
              { node_id: node.id }
            ));
          }
        }
      }
    }
    if (node.type === 'logic' && !LOGIC[node.operator]) {
      issues.push(issue(
        'logic_operator_invalid',
        '判断门算子非法：' + String(node.operator) + '（' + node.id + '）',
        'Invalid logic operator: ' + String(node.operator) + ' (' + node.id + ')',
        { node_id: node.id }
      ));
    }
    if (node.type === 'target') {
      if (typeof node.priority !== 'number' || !Number.isInteger(node.priority) || node.priority < 1) {
        issues.push(issue(
          'target_priority_invalid',
          'target priority 必须是正整数：' + node.id,
          'Target priority must be a positive integer: ' + node.id,
          { node_id: node.id }
        ));
      }
    }
  });

  const priorities = Object.create(null);
  nodes.filter(node => node.type === 'target').forEach(node => {
    if (typeof node.priority !== 'number' || !Number.isInteger(node.priority)) return;
    if (priorities[node.priority]) {
      issues.push(issue(
        'target_priority_invalid',
        'target priority 必须唯一：' + node.id,
        'Target priority must be unique: ' + node.id,
        { node_id: node.id }
      ));
    }
    priorities[node.priority] = true;
  });

  const fallback = graph.error_fallback;
  if (!isNonEmptyString(fallback)) {
    issues.push(issue(
      'fallback_missing',
      '兜底模型未配置：没有 target 激活或决策失败时需要兜底目标',
      'Fallback model is not configured: a fallback target is required when no target activates or a decision fails',
      { port: 'error_fallback' }
    ));
  } else {
    const node = byId[fallback];
    if (!node) {
      issues.push(issue('fallback_missing', '兜底模型指向的节点不存在：' + fallback, 'Fallback model points to a missing node: ' + fallback, { node_id: fallback, port: 'error_fallback' }));
    } else if (node.type !== 'target') {
      issues.push(issue('fallback_missing', '兜底模型必须指向 target 节点：' + fallback, 'Fallback model must point to a target node: ' + fallback, { node_id: fallback, port: 'error_fallback' }));
    }
  }

  const adjacency = Object.create(null);
  const backAdjacency = Object.create(null);
  nodes.forEach(node => {
    if (!isNonEmptyString(node.id)) return;
    adjacency[node.id] = [];
    backAdjacency[node.id] = [];
  });
  const incomingCount = Object.create(null);
  const slotGroups = Object.create(null);
  edges.forEach(edge => {
    const source = byId[edge.source];
    const target = byId[edge.target];
    if (!source) {
      issues.push(issue(
        'edge_endpoint_missing',
        '边的起点节点不存在：' + String(edge.source) + '（' + String(edge.id) + '）',
        'Edge source node does not exist: ' + String(edge.source) + ' (' + String(edge.id) + ')',
        { node_id: String(edge.source || ''), edge_id: String(edge.id || ''), port: String(edge.source_port || '') }
      ));
    }
    if (!target) {
      issues.push(issue(
        'edge_endpoint_missing',
        '边的目标节点不存在：' + String(edge.target) + '（' + String(edge.id) + '）',
        'Edge target node does not exist: ' + String(edge.target) + ' (' + String(edge.id) + ')',
        { node_id: String(edge.target || ''), edge_id: String(edge.id || ''), port: String(edge.target_port || '') }
      ));
    }
    if (!source || !target) return;

    if (adjacency[edge.source]) adjacency[edge.source].push(edge.target);
    if (backAdjacency[edge.source]) {
      backAdjacency[edge.source].push({
        target: edge.target,
        edge_id: String(edge.id || ''),
        port: String(edge.target_port || '')
      });
    }
    incomingCount[edge.target] = (incomingCount[edge.target] || 0) + 1;

    const sourcePort = portOf(source, edge.source_port, graph);
    const targetPort = portOf(target, edge.target_port, graph);
    /* v7：condition 与 logic/target 一样有输入槽（start 仍不可入边）。 */
    const slotOk = target.type !== 'start' &&
      targetPort !== null && targetPort.slot === true;
    if (!sourcePort || sourcePort.dir !== 'out') {
      issues.push(issue(
        'edge_port_missing',
        '输出端口不存在：' + edge.source + '.' + String(edge.source_port) + '（' + String(edge.id) + '）',
        'Output port does not exist: ' + edge.source + '.' + String(edge.source_port) + ' (' + String(edge.id) + ')',
        { node_id: edge.source, edge_id: String(edge.id || ''), port: String(edge.source_port || '') }
      ));
    }
    if (!slotOk) {
      issues.push(issue(
        'edge_port_missing',
        '输入槽位不存在：' + edge.target + '.' + String(edge.target_port) + '（' + String(edge.id) + '）',
        'Input slot does not exist: ' + edge.target + '.' + String(edge.target_port) + ' (' + String(edge.id) + ')',
        { node_id: edge.target, edge_id: String(edge.id || ''), port: String(edge.target_port || '') }
      ));
    }
    if (slotOk) {
      const slotKey = edge.target + '::' + edge.target_port;
      (slotGroups[slotKey] = slotGroups[slotKey] || []).push(edge.id);
    }
    if (sourcePort && sourcePort.dir === 'out' && slotOk) {
      const reason = conditionInvalidReason(edge, graph);
      if (reason) {
        const tail = edge.source + '.' + edge.source_port + ' → ' + edge.target + '.' + edge.target_port;
        /* Agent yes/no 输出边的取反是独立语义缺陷：与 Python validate.py 的
           agent_edge_condition_negated 对齐，不与普通布尔条件非法混为一码。 */
        const negatedAgent = source.type === 'question' && source.question_type === 'agent' &&
          edge.condition && edge.condition.op === 'is' && edge.condition.value === false;
        const code = negatedAgent
          ? 'agent_edge_condition_negated'
          : sourcePort.type === 'number'
            ? (edge.condition == null ? 'numeric_edge_condition_missing' : 'numeric_edge_condition_invalid')
            : 'boolean_edge_condition_invalid';
        issues.push(issue(code, reason + '：' + tail, 'Invalid slot condition (' + reason + '): ' + tail, {
          node_id: edge.target, edge_id: String(edge.id || ''), port: String(edge.target_port || '')
        }));
      }
    }
  });

  Object.keys(slotGroups).sort().forEach(slotKey => {
    const ids = slotGroups[slotKey];
    if (ids.length < 2) return;
    const parts = slotKey.split('::');
    const keeper = ids.slice().sort()[0];
    ids.slice().sort().forEach(edgeId => {
      if (edgeId === keeper) return;
      issues.push(issue(
        'slot_conflict',
        '同一槽位存在多条入边：' + parts[0] + '.' + parts[1],
        'Multiple incoming edges on the same slot: ' + parts[0] + '.' + parts[1],
        { node_id: parts[0], edge_id: String(edgeId || ''), port: parts[1] }
      ));
    });
  });

  /* 环检测：DFS 回边；回边保留 edge_id / 目标槽位，Issue 可定位（§5.1 / §6.10）。 */
  const state = Object.create(null);
  const backEdges = [];
  function visit(nodeId) {
    state[nodeId] = 1;
    (backAdjacency[nodeId] || []).slice().sort((a, b) => {
      if (a.target !== b.target) return a.target < b.target ? -1 : 1;
      if (a.edge_id !== b.edge_id) return a.edge_id < b.edge_id ? -1 : 1;
      if (a.port !== b.port) return a.port < b.port ? -1 : 1;
      return 0;
    }).forEach(edge => {
      const current = state[edge.target] || 0;
      if (current === 1) {
        backEdges.push(edge);
      } else if (current === 0) {
        visit(edge.target);
      }
    });
    state[nodeId] = 2;
  }
  Object.keys(adjacency).sort().forEach(nodeId => {
    if (!state[nodeId]) visit(nodeId);
  });
  backEdges.forEach(back => {
    issues.push(issue(
      'edge_cycle',
      '图中有环：' + back.target,
      'The graph contains a cycle at ' + back.target,
      { node_id: back.target, edge_id: back.edge_id, port: back.port }
    ));
  });

  nodes.forEach(node => {
    if (node.type !== 'logic') return;
    const count = incomingCount[node.id] || 0;
    if ((node.operator === 'and' || node.operator === 'or') && count < 2) {
      issues.push(issue(
        'logic_slot_count',
        'AND / OR 至少需要 2 个输入（当前 ' + count + ' 个）：' + node.id,
        'AND / OR need at least 2 inputs (found ' + count + '): ' + node.id,
        { node_id: node.id }
      ));
    }
  });

  /* 可达性（v7 单根）：BFS 种子只剩 start；除 error_fallback 引用的 target 外，
     任何不可达节点（condition/question/logic/target）都报 node_unreachable。 */
  const fallbackId = typeof graph.error_fallback === 'string' ? graph.error_fallback : null;
  const sources = nodes.filter(node => node.type === 'start').map(node => node.id);
  const reachable = Object.create(null);
  const queue = sources.slice();
  while (queue.length) {
    const nodeId = queue.pop();
    if (reachable[nodeId] || !adjacency[nodeId]) continue;
    reachable[nodeId] = true;
    adjacency[nodeId].forEach(target => { if (adjacency[target] !== undefined) queue.push(target); });
  }
  nodes.forEach(node => {
    if (node.id === fallbackId || reachable[node.id]) return;
    issues.push(issue(
      'node_unreachable',
      node.type + ' 节点不可达：' + node.id + '（v7 要求所有节点从 start 可达，兜底目标除外）',
      node.type + ' node is unreachable from start: ' + node.id + ' (v7 requires every node reachable from start, except the fallback target)',
      { node_id: node.id, params: { node_id: node.id, kind: node.type } }
    ));
  });

  if (graph.nodes.length > LIMITS.nodes) {
    issues.push(issue('limit_exceeded', '节点数超过上限 ' + LIMITS.nodes + '（当前 ' + graph.nodes.length + ' 个）', 'Too many nodes: limit is ' + LIMITS.nodes + ' (found ' + graph.nodes.length + ')'));
  }
  if (graph.edges.length > LIMITS.edges) {
    issues.push(issue('limit_exceeded', '边数超过上限 ' + LIMITS.edges + '（当前 ' + graph.edges.length + ' 条）', 'Too many edges: limit is ' + LIMITS.edges + ' (found ' + graph.edges.length + ')'));
  }
  const questionCount = nodes.filter(node => node.type === 'question').length;
  if (questionCount > LIMITS.questions) {
    issues.push(issue('limit_exceeded', '问题节点超过上限 ' + LIMITS.questions + '（当前 ' + questionCount + ' 个）', 'Too many question nodes: limit is ' + LIMITS.questions + ' (found ' + questionCount + ')'));
  }
  const chain = questionChainDepth(nodes, adjacency);
  if (chain > LIMITS.waves) {
    issues.push(issue('limit_exceeded', '最长问题链 ' + chain + ' 波，超过上限 ' + LIMITS.waves + ' 波', 'Longest question chain is ' + chain + ' waves, limit is ' + LIMITS.waves));
  }

  return finishIssues(issues).concat(hintIssues());
}

function questionChainDepth(nodes, adjacency) {
  const byId = Object.create(null);
  nodes.forEach(node => { if (isNonEmptyString(node.id)) byId[node.id] = node; });
  const indegree = Object.create(null);
  Object.keys(byId).forEach(id => { indegree[id] = 0; });
  Object.keys(adjacency).forEach(source => {
    adjacency[source].forEach(target => {
      if (indegree[target] !== undefined) indegree[target] += 1;
    });
  });
  const queue = Object.keys(indegree).filter(id => indegree[id] === 0).sort();
  const order = [];
  for (let index = 0; index < queue.length; index += 1) {
    const id = queue[index];
    order.push(id);
    (adjacency[id] || []).forEach(target => {
      if (indegree[target] === undefined) return;
      indegree[target] -= 1;
      if (indegree[target] === 0) queue.push(target);
    });
  }
  const depth = Object.create(null);
  order.forEach(id => {
    const node = byId[id];
    const preds = Object.keys(adjacency).filter(source => adjacency[source].indexOf(id) >= 0);
    const maxPred = preds.reduce((max, source) => Math.max(max, depth[source] || 0), 0);
    if (node.type === 'start') depth[id] = 0;
    else if (node.type === 'question') depth[id] = maxPred + 1;
    else depth[id] = maxPred;   /* v7：condition 与 logic 同规则，不耗 JEV 波次 */
  });
  return Object.keys(byId)
    .filter(id => byId[id].type === 'question')
    .reduce((max, id) => Math.max(max, depth[id] || 0), 0);
}



/* 主 KEY 绑定规范化：唯一实现。导入、API envelope 与 document.createMinimalTree 共用；
   与 router/routing/tree.py 的 _root_token_id_from_dict 校验逐字对齐：
   JSON 整数、0..2147483647、缺失按 0（0 = 未绑定，只对停用草稿合法）。 */
function normalizeRootTokenId(value) {
  if (value === undefined || value === null) return 0;
  if (typeof value !== 'number' || !Number.isInteger(value) ||
      value < 0 || value > 2147483647) {
    throw new Error('root_token_id must be an integer in [0,2147483647]');
  }
  return value;
}

function rootTokenIdOf(tree) {
  try {
    return normalizeRootTokenId(isRecord(tree) ? tree.root_token_id : undefined);
  } catch (error) {
    return 0;
  }
}


/* ── 6. 自动布局（DAG 分层；只写 position） ────────────────────────── */

function layoutPositions(mode, graphValue) {
  const graph = graphOf(graphValue) || graphValue || { nodes: [], edges: [] };
  const nodes = (Array.isArray(graph.nodes) ? graph.nodes : []).filter(node => isRecord(node) && isNonEmptyString(node.id));
  const adjacency = Object.create(null);
  const indegree = Object.create(null);
  nodes.forEach(node => {
    adjacency[node.id] = [];
    indegree[node.id] = 0;
  });
  edgesOf(graph).forEach(edge => {
    if (adjacency[edge.source] && indegree[edge.target] !== undefined) {
      adjacency[edge.source].push(edge.target);
      indegree[edge.target] += 1;
    }
  });
  const depth = Object.create(null);
  nodes.forEach(node => { depth[node.id] = 0; });
  const queue = Object.keys(indegree).filter(id => indegree[id] === 0).sort();
  for (let cursor = 0; cursor < queue.length; cursor += 1) {
    const id = queue[cursor];
    adjacency[id].forEach(target => {
      depth[target] = Math.max(depth[target], depth[id] + 1);
      indegree[target] -= 1;
      if (indegree[target] === 0) queue.push(target);
    });
  }
  const columns = Object.create(null);
  nodes.forEach(node => {
    const column = Number.isFinite(depth[node.id]) ? depth[node.id] : 0;
    (columns[column] = columns[column] || []).push(node);
  });
  const positions = Object.create(null);
  Object.keys(columns).map(Number).sort((a, b) => a - b).forEach(column => {
    columns[column].sort((a, b) => {
      const orderA = NODE_ORDER[a.type] == null ? 9 : NODE_ORDER[a.type];
      const orderB = NODE_ORDER[b.type] == null ? 9 : NODE_ORDER[b.type];
      if (orderA !== orderB) return orderA - orderB;
      return a.id < b.id ? -1 : a.id > b.id ? 1 : 0;
    });
    columns[column].forEach((node, index) => {
      positions[node.id] = { x: 30 + column * 220, y: 30 + index * 118 };
    });
  });
  return positions;
}

/* ── 7. 文档边界（顶层 canvas ↔ 内部 node.position） ───────────────── */

/* 顶层 canvas → 内部 node.position（文件文档与 API envelope 共用同一边界）。 */
function dispatchCanvas(tree) {
  const canvas = isRecord(tree) && isRecord(tree.canvas) ? tree.canvas : {};
  const root = isRecord(tree) && isRecord(tree.root) ? tree.root : { nodes: [] };
  (Array.isArray(root.nodes) ? root.nodes : []).forEach(node => {
    if (!isRecord(node)) return;
    /* 节点 id 来自用户数据：用 hasOwnProperty 避免 constructor / __proto__ 命中原型链。 */
    const coords = isNonEmptyString(node.id) &&
      Object.prototype.hasOwnProperty.call(canvas, node.id) ? canvas[node.id] : null;
    if (isRecord(coords) && isFiniteNumber(coords.x) && isFiniteNumber(coords.y)) {
      node.position = { x: coords.x, y: coords.y };
    }
  });
  return tree;
}

/* 内部 node.position → 顶层 canvas（导出前调用；就地修改并返回 tree）。 */
/* 顶层 canvas 收集器。`round` 只用于文件导出（document.serialize 的整洁格式）；
   API 保存必须保留原始数值——服务端原样存回，取整会让回包坐标与草稿不一致，
   草稿永远判成 layout dirty。 */
function collectCanvas(tree, options) {
  const round = !!(options && options.round);
  const root = isRecord(tree) && isRecord(tree.root) ? tree.root : null;
  /* 节点 id 来自用户数据：用无原型对象，避免 __proto__ 之类的 id 丢失坐标。 */
  const canvas = Object.create(null);
  if (root && Array.isArray(root.nodes)) {
    root.nodes.forEach(node => {
      if (!isRecord(node)) return;
      const position = node.position;
      if (isNonEmptyString(node.id) && isRecord(position) &&
          isFiniteNumber(position.x) && isFiniteNumber(position.y)) {
        canvas[node.id] = round
          ? { x: Math.round(position.x), y: Math.round(position.y) }
          : { x: position.x, y: position.y };
      }
      delete node.position;
    });
  }
  if (Object.keys(canvas).length) tree.canvas = canvas; else delete tree.canvas;
  return tree;
}


/* ── 8. 导出 ──────────────────────────────────────────────────────── */

export {
  VERSION,
  KIND,
  LIMITS,
  NUM_OPS,
  OP,
  LOGIC,
  NODE_TYPES,
  HINTS,
  THRESHOLD_LIMIT,
  PARSE_ERROR_ZH,
  PARSE_ERROR_EN,
  normalizeRootTokenId,
  rootTokenIdOf,
  graphOf,
  findNode,
  portsOf,
  portOf,
  portDesc,
  nodeLabel,
  logicName,
  edgeType,
  conditionLabel,
  conditionInvalidReason,
  defaultCondition,
  evaluateCondition,
  canConnect,
  isTimeZone,
  nextSlot,
  slotSortKey,
  addEdge,
  removeEdge,
  removeNode,
  removeOption,
  renameOptionKey,
  validate,
  validateCanvas,
  layoutPositions,
  dispatchCanvas,
  collectCanvas,
};
