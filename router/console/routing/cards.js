/* RTCards · 节点卡片渲染（规格 §6.5）
 ------------------------------------------------------------------
 本任务只做只读卡片：start / question(choice|noul|score|agent) / logic / condition / target。
 卡片只产出 DOM，不绑定事件；port / slot 带 canvas.js 的 data-* 契约；条件摘要只读，
   data-cond-edge 仅标识所属连线，不作为节点卡片编辑入口：
   node: data-node-id, data-node-type
   port: data-port, data-node, data-port-id, data-port-dir, data-port-type
   slot: data-slot（槽位行与输入端口各一份）
 ------------------------------------------------------------------ */
import * as RTGraph from './graph.js';
import { REASONING_UI_ENABLED } from './features.js';
import { requestFactDefinition } from './request-facts.js';
import { t, tf } from '../i18n.js';
import { conditionText as conditionTextOf } from './condpop.js';

const esc = value => String(value == null ? '' : value)
  .replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;')
  .replace(/"/g, '&quot;').replace(/'/g, '&#39;');

function icon(name, cls) {
  return '<svg class="rtc-ic' + (cls ? ' ' + cls : '') + '" aria-hidden="true"><use href="#ri-' + name + '"/></svg>';
}

function snippet(text, length) {
  const value = String(text == null ? '' : text).replace(/\s+/g, ' ').trim();
  if (!value) return '';
  return value.length > length ? value.slice(0, length) + '…' : value;
}

/* 请求条件（source=request）的名称来自事实注册表；其它来源仍用 source 后缀的
   历史 i18n key（text/periods）。 */
function conditionName(node) {
  if (node.source === 'request') {
    const definition = requestFactDefinition(node.fact);
    return definition ? t(definition.titleKey) : t('cv.card.requestFact');
  }
  return t('cv.name.condition.' + (node.source || 'text'));
}

/* 中文显示名：优先用户填写的 title，否则按类型生成（同类节点多于一个时带序号）。
   原始 id 仍保留在 tooltip 与 data 属性里，便于排障与定位。 */
function nodeName(node, graph) {
  if (!node || typeof node !== 'object') return '';
  const title = typeof node.title === 'string' ? node.title.trim() : '';
  if (title && title !== node.id) return title;
  const nodes = graph && Array.isArray(graph.nodes) ? graph.nodes : [];
  const withIndex = (base, sameKind) => {
    const peers = nodes.filter(item => item && sameKind(item));
    return peers.length > 1 ? base + '-' + (peers.indexOf(node) + 1) : base;
  };
  switch (node.type) {
    case 'start':
      return t('cv.name.start');
    case 'question':
      return withIndex(t('cv.name.question.' + (node.question_type || 'choice')),
        item => item.type === 'question' && item.question_type === node.question_type);
    case 'logic':
      return withIndex(t('cv.name.logic.' + (node.operator || 'and')),
        item => item.type === 'logic' && item.operator === node.operator);
    case 'condition':
      return withIndex(conditionName(node),
        item => item.type === 'condition' && item.source === node.source);
    case 'target':
      /* 目标卡自身展示模型名；名称用于引用（回放/弹窗/槽位来源），带序号区分。 */
      return withIndex(t('cv.name.target'), item => item.type === 'target');
    default:
      return node.id;
  }
}

function portHTML(node, port, options) {
  if (!port) return '';
  const opts = options || {};
  const kind = port.type === 'number' ? 'num' : 'bool';
  const side = opts.side || (port.dir === 'out' ? 'right' : 'left');
  return '<span class="rtc-port rtc-port--' + kind + ' rtc-port--' + side + '"' +
    ' data-port data-node="' + esc(node.id) + '"' +
    ' data-port-id="' + esc(port.id) + '"' +
    ' data-port-dir="' + esc(port.dir) + '"' +
    ' data-port-type="' + esc(port.type) + '"' +
    (port.slot ? ' data-slot="' + esc(port.id) + '"' : '') +
    ' title="' + esc(port.label + ' · ' + port.desc) + '"></span>';
}

function incomingEdge(graph, nodeId, portId) {
  return graph.edges.find(edge => edge.target === nodeId && edge.target_port === portId) || null;
}

function sourceLabel(graph, edge) {
  const source = RTGraph.findNode(graph, edge.source);
  const port = source ? RTGraph.portOf(source, edge.source_port, graph) : null;
  let label = edge.source_port;
  if (port) label = port.short && port.short !== 'true' ? port.short : port.id;
  return (source ? nodeName(source, graph) : edge.source) + ' · ' + label;
}

function sourceTitle(edge) {
  return edge.source + '.' + edge.source_port + ' → ' + edge.target + '.' + edge.target_port;
}

function conditionText(graph, edge) {
  return conditionTextOf(edge, graph);
}

function slotRow(graph, node, port) {
  const edge = incomingEdge(graph, node.id, port.id);
  if (!edge) {
    return '<div class="rtc-slot is-empty rtc-slot--ghost" data-slot="' + esc(port.id) + '"' +
      ' title="' + esc(tf('cv.slot.addTitle', { slot: port.id })) + '">' +
      portHTML(node, port, { side: 'left' }) +
      '<span class="rtc-slot-id">' + esc(port.id) + '</span>' +
      '</div>';
  }
  const kind = RTGraph.edgeType(edge, graph);
  /* 开始节点的默认边没有条件文案（conditionText 为空）：不渲染条件标记，
     槽位行只留来源与状态，不保留节点侧条件编辑或焦点入口。 */
  const condition = conditionText(graph, edge);
  const conditionControl = !condition ? ''
    : '<span class="rtc-cond' + (kind === 'number' ? ' is-num' : '') + ' is-static"' +
      ' data-cond-edge="' + esc(edge.id) + '">' + esc(condition) + '</span>';
  return '<div class="rtc-slot' + (kind === 'number' ? ' is-num' : '') + '"' +
    ' data-slot="' + esc(port.id) + '" data-edge="' + esc(edge.id) + '">' +
    portHTML(node, port, { side: 'left' }) +
    '<span class="rtc-slot-id">' + esc(port.id) + '</span>' +
    '<span class="rtc-slot-src" title="' + esc(sourceTitle(edge)) + '">' + esc(sourceLabel(graph, edge)) + '</span>' +
    conditionControl +
    '<span class="rtc-live" data-live="slot.' + esc(port.id) + '"></span>' +
    '</div>';
}

function visibleSlots(graph, node) {
  return RTGraph.portsOf(node, graph).filter(port => port.slot);
}

function slotsHTML(graph, node) {
  const slots = visibleSlots(graph, node);
  if (!slots.length) return '';
  return '<div class="rtc-slots">' + slots.map(port => slotRow(graph, node, port)).join('') + '</div>';
}

function header(node, options) {
  const opts = options || {};
  return '<div class="rtc-card-h">' +
    (opts.icon ? '<span class="rtc-ico">' + icon(opts.icon) + '</span>' : '') +
    (opts.symbol ? '<span class="rtc-card-sym">' + esc(opts.symbol) + '</span>' : '') +
    '<b class="rtc-title' + (opts.textTitle ? ' rtc-title--txt' : '') + '" title="' + esc(node.id) + '">' +
    esc(opts.title || node.id) + '</b>' +
    (opts.badge ? '<span class="rtc-badge">' + esc(opts.badge) + '</span>' : '') +
    '<span class="rtc-live" data-live="state"></span>' +
    (opts.tail || '') +
    '</div>';
}

function nodeWrap(node, typeClass, inner) {
  const extra = [];
  if (node.title) extra.push('data-title="' + esc(node.title) + '"');
  if (node.question_type) extra.push('data-question-type="' + esc(node.question_type) + '"');
  if (node.operator) extra.push('data-operator="' + esc(node.operator) + '"');
  return '<div class="rtc-node rtc-node--' + esc(node.type) + ' rtc-node--' + typeClass + '"' +
    ' data-node-id="' + esc(node.id) + '" data-node-type="' + esc(node.type) + '" ' +
    extra.join(' ') + '>' + inner + '</div>';
}

function startCard(graph, node) {
  const port = RTGraph.portsOf(node, graph).find(item => item.dir === 'out');
  return nodeWrap(node, 'start',
    '<div class="rtc-card-h rtc-start">' +
    '<span class="rtc-ico">' + icon('start') + '</span>' +
    '<span class="rtc-start-txt"><b>' + esc(t('cv.card.start')) + '</b>' +
    '<span>' + esc(t('cv.card.startOut')) + '</span></span>' +
    '<span class="rtc-live" data-live="state"></span>' +
    portHTML(node, port, { side: 'right' }) +
    '</div>');
}

function choiceCard(graph, node) {
  const ports = RTGraph.portsOf(node, graph);
  const byId = id => ports.find(port => port.id === id);
  const rows = (Array.isArray(node.options) ? node.options : []).filter(option => option && typeof option === 'object').map(option => {
    const selected = byId('selected.' + option.key);
    const prob = byId('prob.' + option.key);
    return '<div class="rtc-opt" data-optkey="' + esc(option.key) + '">' +
      '<div class="rtc-opt-l">' +
      '<span class="rtc-opt-n"><b>' + esc(option.label) + '</b>' +
      '<span class="rtc-opt-p" data-live="prob.' + esc(option.key) + '">—</span></span>' +
      '</div>' +
      '<div class="rtc-oports">' +
      '<span class="rtc-oport">' + portHTML(node, selected, { side: 'right' }) + '<i>' + esc(t('cv.card.selected')) + '</i></span>' +
      '<span class="rtc-oport">' + portHTML(node, prob, { side: 'right' }) + '<i>' + esc(t('cv.card.prob')) + '</i></span>' +
      '</div></div>';
  }).join('');
  return nodeWrap(node, 'choice',
    header(node, { icon: 'question', badge: t('cv.card.choice'), title: nodeName(node, graph) }) +
    '<div class="rtc-instr" title="' + esc(node.instructions || '') + '"><span class="rtc-instr-t">' + esc(snippet(node.instructions, 66)) + '</span></div>' +
    slotsHTML(graph, node) +
    '<div class="rtc-opts">' + rows + '</div>');
}

function noulCard(graph, node) {
  const ports = RTGraph.portsOf(node, graph);
  const yes = ports.find(port => port.id === 'yes');
  const no = ports.find(port => port.id === 'no');
  return nodeWrap(node, 'noul',
    header(node, { icon: 'question', badge: t('cv.card.noul'), title: nodeName(node, graph) }) +
    '<div class="rtc-instr" title="' + esc(node.instructions || '') + '"><span class="rtc-instr-t">' + esc(snippet(node.instructions, 66)) + '</span></div>' +
    slotsHTML(graph, node) +
    '<div class="rtc-qfoot rtc-qfoot--rows">' +
    '<span class="rtc-sump">' + portHTML(node, yes, { side: 'right' }) +
    '<i>yes · P(yes)</i><b data-live="yes">—</b></span>' +
    '<span class="rtc-sump">' + portHTML(node, no, { side: 'right' }) +
    '<i>no · 1-P(yes)</i><b data-live="no">—</b></span>' +
    '</div>');
}

/* Agent 请求判断（实验）的卡片名称：用户自定义 title 优先，否则逐字用
   cv.node.question-agent（「Agent 请求判断（实验）」，spec §8.2 的强制验收文案）。
   同类多于一个时带序号，规则与 nodeName 一致；原始 id 仍留在 tooltip 与 data 属性。 */
function agentCardName(node, graph) {
  const title = typeof node.title === 'string' ? node.title.trim() : '';
  if (title && title !== node.id) return title;
  const nodes = graph && Array.isArray(graph.nodes) ? graph.nodes : [];
  const peers = nodes.filter(item => item && item.type === 'question' &&
    item.question_type === 'agent');
  const base = t('cv.node.question-agent');
  return peers.length > 1 ? base + '-' + (peers.indexOf(node) + 1) : base;
}

/* Agent（实验，spec §6.1 / §8.2）：备注是固定文案，输出恰好 是/否 两个布尔直出
   端口 + 一个结果位（回放/试算由 tryrun.js 写 data-live="agent"）。
   不复用 noulCard：P(yes)/P(no) 数值契约是另一种公开语义，agent 是二值 argmax。 */
function agentCard(graph, node) {
  const ports = RTGraph.portsOf(node, graph);
  const yes = ports.find(port => port.id === 'yes');
  const no = ports.find(port => port.id === 'no');
  const row = (port, labelKey, key) =>
    '<span class="rtc-sump" data-agent="' + key + '">' +
    portHTML(node, port, { side: 'right' }) +
    '<i>' + esc(t(labelKey)) + '</i></span>';
  return nodeWrap(node, 'agent',
    header(node, {
      icon: 'question',
      badge: t('cv.card.agent'),
      title: agentCardName(node, graph)
    }) +
    '<div class="rtc-instr">' + esc(t('cv.desc.question-agent')) + '</div>' +
    slotsHTML(graph, node) +
    '<div class="rtc-qfoot rtc-qfoot--rows">' +
    row(yes, 'cv.card.agentYes', 'yes') +
    row(no, 'cv.card.agentNo', 'no') +
    '<b class="rtc-agent-res" data-live="agent">—</b>' +
    '</div>');
}

function scoreCard(graph, node) {
  const value = RTGraph.portsOf(node, graph).find(port => port.id === 'value');
  const levels = Array.isArray(node.criteria) ? node.criteria.join(' / ') : '';
  return nodeWrap(node, 'score',
    header(node, { icon: 'question', badge: t('cv.card.score'), title: nodeName(node, graph) }) +
    '<div class="rtc-instr" title="' + esc(node.instructions || '') + '"><span class="rtc-instr-t">' + esc(snippet(node.instructions, 66)) + '</span></div>' +
    slotsHTML(graph, node) +
    '<div class="rtc-qfoot rtc-qfoot--rows">' +
    '<span class="rtc-sump">' + portHTML(node, value, { side: 'right' }) +
    '<i>value</i><b data-live="value">—</b></span>' +
    (levels ? '<span class="rtc-criteria" title="' + esc(levels) + '">criteria ' + esc(levels) + '</span>' : '') +
    '</div>');
}

function logicCard(graph, node) {
  const ports = RTGraph.portsOf(node, graph);
  const output = ports.find(port => port.dir === 'out');
  const logic = RTGraph.LOGIC[node.operator] || { symbol: '?' };
  const key = 'cv.op.' + node.operator;
  const translated = t(key);
  const name = translated === key ? (logic.name || node.operator) : translated;
  return nodeWrap(node, 'logic',
    header(node, {
      symbol: logic.symbol,
      textTitle: true,
      title: String(name).split(' ')[0] || name,
      badge: name,
      tail: '<span class="rtc-gate" data-live="value"></span>' + portHTML(node, output, { side: 'right' })
    }) + slotsHTML(graph, node));
}

/* 请求条件卡（source=request）：标题 / 说明来自事实注册表，不经过时段分支，
   也不渲染「未配置」占位 chip。未知 fact 只可能来自被拒绝的导入（防御性回退）。 */
function requestConditionCard(graph, node) {
  const port = RTGraph.portsOf(node, graph).find(item => item.dir === 'out');
  const definition = requestFactDefinition(node.fact);
  const title = definition ? t(definition.titleKey) : t('cv.card.requestFact');
  const description = definition ? t(definition.descriptionKey) : '';
  return nodeWrap(node, 'condition',
    header(node, {
      icon: 'condition',
      textTitle: true,
      title: title,
      badge: t('cv.card.requestFact')
    }) +
    '<div class="rtc-cond-body">' +
    '<span class="rtc-kw" data-fact="' + esc(node.fact == null ? '' : node.fact) + '">' +
    esc(title) + '</span></div>' +
    (description ? '<div class="rtc-cond-note">' + esc(description) + '</div>' : '') +
    slotsHTML(graph, node) +
    portHTML(node, port, { side: 'right' }));
}

function conditionCard(graph, node) {
  if (node.source === 'request') return requestConditionCard(graph, node);
  const port = RTGraph.portsOf(node, graph).find(item => item.dir === 'out');
  const isText = node.source === 'text';
  const chips = isText
    ? (Array.isArray(node.contains_any) ? node.contains_any : [])
      .map(word => '<span class="rtc-kw" data-kw="' + esc(word) + '">' + esc(word) + '</span>').join('')
    : (Array.isArray(node.periods) ? node.periods : [])
      .map(period => '<span class="rtc-kw" data-period="' + esc(period) + '">' + esc(period) + '</span>').join('');
  return nodeWrap(node, 'condition',
    header(node, {
      icon: 'condition',
      textTitle: true,
      title: t('cv.card.condition'),
      badge: isText ? t('cv.card.text') : t('cv.card.periods')
    }) +
    '<div class="rtc-cond-body">' + (chips || '<span class="rtc-kw is-empty">' + esc(t('cv.card.noCondition')) + '</span>') + '</div>' +
    '<div class="rtc-cond-note">' + esc(t('cv.card.conditionAuto')) + '</div>' +
    slotsHTML(graph, node) +
    portHTML(node, port, { side: 'right' }));
}

function targetCard(graph, node) {
  const models = (Array.isArray(node.models) ? node.models : [])
    .filter(item => item && typeof item === 'object')
    .map(item => {
      const reasoning = REASONING_UI_ENABLED && item && item.reasoning
        ? ' · ' + item.reasoning
        : '';
      return (item && item.model ? item.model : '—') + reasoning;
    });
  const roles = [];
  if (graph.error_fallback === node.id) {
    roles.push('<span class="rtc-fb rtc-fb--fallback" title="' +
      esc(t('cv.card.fallbackTitle')) + '">' + esc(t('cv.card.fallback')) + '</span>');
  }
  return nodeWrap(node, 'target',
    '<div class="rtc-card-h">' +
    '<span class="rtc-ico">' + icon('target') + '</span>' +
    '<b class="rtc-tname" title="' + esc(node.id) + '">' + esc(nodeName(node, graph)) + '</b>' +
    '<span class="rtc-prio">priority p' + esc(node.priority) + '</span>' +
    '</div>' +
    '<div class="rtc-tbody">' +
    (roles.length ? '<div class="rtc-tmeta rtc-tmeta--roles">' + roles.join('') + '</div>' : '') +
    '<div class="rtc-tmeta"><span>' + esc(models.join(' / ') || t('cv.card.noModels')) + '</span>' +
    (models.length > 1 ? '<span>' + esc(t('cv.card.random')) + '</span>' : '') +
    '</div>' +
    '</div>' +
    slotsHTML(graph, node) +
    '<div class="rtc-tfoot"><span class="rtc-tstate" data-live="state">' +
    esc(t('cv.card.noRun')) + '</span></div>');
}

function nodeCard(graph, node) {
  switch (node.type) {
    case 'start': return startCard(graph, node);
    case 'question':
      if (node.question_type === 'choice') return choiceCard(graph, node);
      if (node.question_type === 'score') return scoreCard(graph, node);
      /* agent（实验）必须在 noul 兜底之前分流：noul 的 yes/no 是数值端口 +
         阈值边，agent 是互补布尔 + 默认布尔边（spec §6.1 / §6.2）。 */
      if (node.question_type === 'agent') return agentCard(graph, node);
      return noulCard(graph, node);
    case 'logic': return logicCard(graph, node);
    case 'condition': return conditionCard(graph, node);
    case 'target': return targetCard(graph, node);
    default:
      return '<div class="rtc-node" data-node-id="' + esc(node.id) + '" data-node-type="' + esc(node.type || '') + '">' +
        esc(node.id) + '</div>';
  }
}

function render(graph, layer) {
  if (!layer) return 0;
  const nodes = graph && Array.isArray(graph.nodes) ? graph.nodes.filter(node => node && typeof node === 'object') : [];
  layer.innerHTML = nodes.map(node => nodeCard(graph, node)).join('');
  return nodes.length;
}

export {
  render,
  nodeCard,
  nodeName,
  portHTML,
  snippet,
  esc as escape
};
