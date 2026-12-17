/* RTCondPop · 输入槽位条件编辑器（规格 §6.6–§6.7）
   ------------------------------------------------------------------
   连线上下文共用同一套表单与提交路径：
     · 新建数值边 / 校验问题定位 → open(edgeId)
     · 连线检查器边分支 → formHTML / readForm / validateAndCommit
   节点检查器与节点卡片只复用 conditionText 展示摘要，不打开编辑器。
   打开时保存 condition 副本；取消、Esc、点击关闭都不写草稿。
   确认时把 draft 交给 validateAndCommit：校验通过才调用 store.change('behavior', …)，
   因此一次确认只产生一个历史项。图里不存在「正在编辑的半成品条件」。

   ES module：app.js 在装配时调用 configureCondPop({ store, getGraph, nodeName })；
   纯函数显式接收 graph，cards.js / inspector.js 直接复用。
   ------------------------------------------------------------------ */
import * as RTGraph from './graph.js';
import { stableStringify } from './runtime-schema.js';
import { t } from '../i18n.js';

let deps = null;
export function configureCondPop(next) { deps = next || null; }
const graphNow = () => (deps && typeof deps.getGraph === 'function' ? deps.getGraph() : null);
const nodeNameOf = (node, graph) => (deps && typeof deps.nodeName === 'function'
  ? deps.nodeName(node, graph) : (node && node.id));
const esc = value => String(value == null ? '' : value)
  .replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;')
  .replace(/"/g, '&quot;').replace(/'/g, '&#39;');
const clone = value => (value == null ? value : JSON.parse(JSON.stringify(value)));

/* 任务书给定的校验片段（逐字保留）。UI 文案仍走 i18n：见 messageFor()。 */
function numericCondition(op, raw) {
  if (raw.trim() === '') return { ok: false, message: '请输入阈值。' };
  const value = Number(raw);
  if (!Number.isFinite(value) || Math.abs(value) > 1e9) {
    return { ok: false, message: '阈值必须是有限数值，且绝对值不超过 1e9。' };
  }
  return { ok: true, condition: { op, value } };
}

const MESSAGE_KEYS = {
  '请输入阈值。': 'cv.cond.needValue',
  '阈值必须是有限数值，且绝对值不超过 1e9。': 'cv.cond.badValue'
};

function messageFor(result) {
  if (!result || result.ok) return '';
  const key = MESSAGE_KEYS[result.message];
  return key ? t(key) : (result.message || t('cv.cond.invalid'));
}

function error(message) {
  return { ok: false, message: message };
}

function edgeOf(edgeId, graph) {
  const value = graph || graphNow();
  if (!value || !Array.isArray(value.edges)) return null;
  return value.edges.find(edge => edge && edge.id === edgeId) || null;
}

function edgeType(edge, graph) {
  return RTGraph.edgeType(edge, graph || graphNow());
}

function isStartEdge(edge, graph) {
  const value = graph || graphNow();
  const source = edge && RTGraph.findNode(value, edge.source);
  return !!(source && source.type === 'start');
}

/* Agent（实验）节点的源边：是/否 输出端口直接表达端口语义（spec §3.2.1
   「输出端口与连线」），用户不需要——也不应该能够——取反。指向 Agent 节点的
   入边 source 不是 agent 节点，天然不受影响。 */
function isAgentSourceEdge(edge, graph) {
  const value = graph || graphNow();
  const source = edge && RTGraph.findNode(value, edge.source);
  return !!(source && source.type === 'question' && source.question_type === 'agent');
}

function canEditCondition(edge, graph) {
  if (!edge) return false;
  if (edgeType(edge, graph) === 'number') return true;
  return !isStartEdge(edge, graph) || edge.condition != null;
}

function conditionLabel(condition, { start = false } = {}) {
  /* 开始节点的默认出边（condition 为 null 或 is:true）没有可描述的条件：
     返回空串，让各渲染点整块跳过条件标记，不再显示「总是通过」。 */
  if (condition == null) return start ? '' : t('cv.cond.direct');
  if (condition.op === 'is' && typeof condition.value === 'boolean') {
    if (condition.value === false) return t('cv.cond.negated');
    return start ? '' : t('cv.cond.direct');
  }
  const symbol = RTGraph.OP[condition.op];
  if (symbol && Number.isFinite(Number(condition.value))) {
    return symbol + ' ' + Number(condition.value);
  }
  return t('cv.cond.invalid');
}

function conditionText(edge, graph) {
  if (!edge) return '';
  if (edgeType(edge, graph) === 'number') {
    if (!edge.condition) return t('cv.cond.unset');
    return conditionLabel(edge.condition, { start: false });
  }
  return conditionLabel(edge.condition, { start: isStartEdge(edge, graph) });
}

function booleanValueOf(condition) {
  if (condition == null) return true;
  if (condition && condition.op === 'is' && typeof condition.value === 'boolean') return condition.value;
  return undefined;
}

function sameCondition(edge, next, graph) {
  if (RTGraph.edgeType(edge, graph || graphNow()) === 'number') {
    return stableStringify(edge.condition == null ? null : edge.condition) ===
      stableStringify(next);
  }
  return booleanValueOf(edge.condition) === booleanValueOf(next);
}

/* ── 表单渲染（检查器复用） ─────────────────────────────────────── */

function formHTML(edge, graph) {
  if (!edge) return '';
  const type = edgeType(edge, graph);
  const condition = edge.condition;
  if (type === 'number') {
    const validOp = condition && RTGraph.NUM_OPS.indexOf(condition.op) >= 0 ? condition.op : 'gt';
    const value = condition && Number.isFinite(Number(condition.value)) ? String(Number(condition.value)) : '0.5';
    return '<div class="field-row rtc-cond-fields">' +
      '<label class="field"><span>' + esc(t('cv.condOp')) + '</span>' +
      '<select data-cond-field="op" aria-label="' + esc(t('cv.condOp')) + '">' +
      RTGraph.NUM_OPS.map(op =>
        '<option value="' + esc(op) + '"' + (op === validOp ? ' selected' : '') + '>' +
        esc(RTGraph.OP[op]) + '</option>').join('') +
      '</select></label>' +
      '<label class="field"><span>' + esc(t('cv.condValue')) + '</span>' +
      '<input type="text" inputmode="decimal" data-cond-field="value" value="' + esc(value) +
      '" aria-label="' + esc(t('cv.condValue')) + '"></label>' +
      '</div>';
  }
  /* 开始节点的默认出边不可编辑，也没有条件文案可展示。 */
  if (!canEditCondition(edge, graph)) return '';
  /* Agent 是/否 输出边直接表达端口语义（spec §3.2.1「输出端口与连线」）：
     不提供「取反」复选框，只给只读说明；normaliseCondition 会在提交路径上
     同样拒绝取反。 */
  if (isAgentSourceEdge(edge, graph)) {
    /* tabindex="-1"：只读说明不进 Tab 序列，但能被程序聚焦——Agent 边没有
       「取反」复选框可聚焦，浮层需要一个留在 dialog 内的焦点元素（a11y）。 */
    return '<p class="rtc-condpop-hint" data-cond-agent-note tabindex="-1">' +
      esc(t('cv.cond.agentDirect')) + '</p>';
  }
  const negated = booleanValueOf(condition) === false;
  /* .rtc-check 是控制台既有的「复选框 + 文字同行」组件；用 .field 会被
     label.field 的纵向布局和 input{width:100%} 拉成上下两行、复选框横跨表单。 */
  return '<label class="rtc-check rtc-cond-negate">' +
    '<input type="checkbox" data-cond-field="negate" aria-label="' + esc(t('cv.condNegate')) + '"' +
    (negated ? ' checked' : '') + '><span>' + esc(t('cv.condNegate')) + '</span></label>';
}

/* 读取表单 → draft；不写草稿。scope 可以是元素或选择器。 */
function readForm(scope, edge, graph) {
  const container = typeof scope === 'string' ? document.querySelector(scope) : scope;
  if (!container || !edge) return error(t('cv.cond.invalid'));
  if (edgeType(edge, graph) === 'number') {
    const opElement = container.querySelector('[data-cond-field="op"]');
    const valueElement = container.querySelector('[data-cond-field="value"]');
    const op = opElement ? opElement.value : '';
    if (RTGraph.NUM_OPS.indexOf(op) < 0) return error(t('cv.cond.invalid'));
    const result = numericCondition(op, valueElement ? valueElement.value : '');
    if (!result.ok) return error(messageFor(result));
    return { ok: true, condition: result.condition };
  }
  if (!canEditCondition(edge, graph)) return { ok: true, condition: null };
  /* Agent 是/否 边没有取反控件：表单读取永远得到直出（null）条件。 */
  if (isAgentSourceEdge(edge, graph)) return { ok: true, condition: null };
  const negateElement = container.querySelector('[data-cond-field="negate"]');
  const negated = !!(negateElement && negateElement.checked);
  return { ok: true, condition: negated ? { op: 'is', value: false } : null };
}

function normaliseCondition(edge, condition, graph) {
  if (!edge) return error(t('cv.cond.edgeMissing'));
  if (edgeType(edge, graph) === 'number') {
    if (!condition || typeof condition !== 'object') return error(t('cv.cond.invalid'));
    if (RTGraph.NUM_OPS.indexOf(condition.op) < 0) return error(t('cv.cond.invalid'));
    const value = condition.value;
    if (typeof value !== 'number' || !Number.isFinite(value) || Math.abs(value) > RTGraph.THRESHOLD_LIMIT) {
      return error(t('cv.cond.badValue'));
    }
    return { ok: true, condition: { op: condition.op, value: value } };
  }
  /* Agent 是/否 输出边直接表达端口语义（spec §3.2.1「输出端口与连线」）：
     null / {op:'is', value:true} 都归一为直出；取反一律拒绝——即使损坏草稿带着
     {op:'is', value:false} 走唯一提交路径，也写不进图（服务端对同一条件的强制
     拒绝见 §6.3 `agent_edge_condition_negated`）。其余畸形条件仍按非法处理。 */
  if (isAgentSourceEdge(edge, graph)) {
    if (condition == null) return { ok: true, condition: null };
    if (condition && condition.op === 'is' && condition.value === true) {
      return { ok: true, condition: null };
    }
    if (condition && condition.op === 'is' && condition.value === false) {
      return error(t('cv.cond.agentNegateForbidden'));
    }
    return error(t('cv.cond.invalid'));
  }
  if (condition == null) return { ok: true, condition: null };
  if (condition && condition.op === 'is' && typeof condition.value === 'boolean') {
    return { ok: true, condition: condition.value ? null : { op: 'is', value: false } };
  }
  return error(t('cv.cond.invalid'));
}

/* ── 唯一提交路径 ───────────────────────────────────────────────── */

function validateAndCommit(edgeId, draftCondition) {
  const graph = graphNow();
  const edge = edgeOf(edgeId, graph);
  if (!deps || !deps.store || !edge) return error(t('cv.cond.edgeMissing'));
  const check = normaliseCondition(edge, draftCondition, graph);
  if (!check.ok) return check;
  if (sameCondition(edge, check.condition, graph)) {
    close();
    return { ok: true, changed: false };
  }
  /* store.change() 在运行锁/保存锁下返回 false：绝不能当作「已保存」关掉浮层。 */
  const committed = deps.store.change('behavior', tree => {
    const target = (tree.root.edges || []).find(item => item && item.id === edgeId);
    if (target) target.condition = clone(check.condition);
  });
  if (committed === false) return error(t('cv.saveBlocked'));
  close();
  return { ok: true, changed: true };
}

function showError(scope, message) {
  const container = typeof scope === 'string' ? document.querySelector(scope) : scope;
  if (!container) return;
  const box = container.querySelector('[data-cond-error]');
  if (!box) return;
  box.textContent = String(message == null ? '' : message);
  box.hidden = false;
}

function clearError(scope) {
  const container = typeof scope === 'string' ? document.querySelector(scope) : scope;
  if (!container) return;
  const box = container.querySelector('[data-cond-error]');
  if (!box) return;
  box.textContent = '';
  box.hidden = true;
}

/* ── 浮层 ───────────────────────────────────────────────────────── */

let state = null;

function element() {
  return document.getElementById('cvCondPop');
}

function paint(edge) {
  const pop = element();
  if (!pop) return;
  const graph = graphNow();
  const type = edgeType(edge, graph);
  const nameOf = id => {
    const node = graph ? RTGraph.findNode(graph, id) : null;
    return node ? nodeNameOf(node, graph) : id;
  };
  const path = nameOf(edge.source) + '.' + edge.source_port + ' → ' +
    nameOf(edge.target) + '.' + edge.target_port;
  pop.dataset.edgeId = edge.id;
  pop.dataset.edgeType = type;
  pop.setAttribute('role', 'dialog');
  pop.setAttribute('aria-label', t('cv.condTitle'));
  pop.innerHTML =
    '<form class="rtc-cond-form" data-cond-form="pop" novalidate>' +
    '<div class="rtc-condpop-h">' +
    '<span>' + esc(t('cv.condTitle')) + '</span>' +
    '<span class="rtc-condpop-path" title="' + esc(path) + '">' + esc(path) + '</span>' +
    '<button type="button" class="btn ghost sm rtc-condclose" data-act="cond-close" aria-label="' +
    esc(t('cv.condClose')) + '">' +
    '<svg class="rtc-ic" aria-hidden="true"><use href="#ri-close"/></svg></button>' +
    '</div>' +
    '<div class="rtc-condpop-body">' +
    '<p class="rtc-condpop-hint">' + esc(t('cv.condHint')) + '</p>' +
    '<div class="rtc-cond-fields">' + formHTML(edge) + '</div>' +
    '<div class="rtc-cond-error" data-cond-error role="alert" hidden></div>' +
    '<div class="rtc-dialog-acts">' +
    '<button type="button" class="btn sm" data-act="cond-cancel">' + esc(t('cv.condCancel')) + '</button>' +
    '<button type="submit" class="btn sm pri" data-act="cond-confirm">' + esc(t('cv.condConfirm')) + '</button>' +
    '</div></div></form>';
}

function triggerInfo(pop) {
  const active = document.activeElement;
  if (!active || active === document.body || active === pop || typeof active.focus !== 'function') return null;
  if (active.closest && active.closest('#cvCondPop')) return null;
  return { element: active };
}

/* 关闭后把焦点还给仍在文档中的触发元素（a11y §6.11）。若提交导致原元素
   被重绘替换，不把焦点转移到节点上的只读条件摘要或槽位行。 */
function restoreTrigger(info) {
  if (!info) return;
  const target = info.element && info.element.isConnected ? info.element : null;
  if (target && typeof target.focus === 'function' && target !== document.activeElement) {
    target.focus({ preventScroll: true });
  }
}

/* 浮层内的焦点目标。数值边聚焦阈值输入；布尔边聚焦「取反」复选框。Agent 源边
   不渲染复选框（spec §3.2.1「输出端口与连线」：是/否 端口直出、不允许取反），
   改聚焦只读说明（tabindex="-1"，可程序聚焦但不进 Tab 序列），保证 role="dialog"
   浮层打开后焦点始终落在浮层内部。 */
function focusTarget(pop, type) {
  if (type === 'number') return pop.querySelector('[data-cond-field="value"]');
  return pop.querySelector('[data-cond-field="negate"]') ||
    pop.querySelector('[data-cond-agent-note]');
}

function open(edgeId) {
  const graph = graphNow();
  const edge = edgeOf(edgeId, graph);
  if (!edge) return false;
  if (!canEditCondition(edge, graph)) return false;
  const pop = element();
  if (!pop) return false;
  const trigger = triggerInfo(pop);
  paint(edge);
  pop.hidden = false;
  state = {
    edgeId: edgeId,
    original: clone(edge.condition == null ? null : edge.condition),
    trigger: trigger
  };
  const focus = focusTarget(pop, edgeType(edge, graph));
  if (focus) focus.focus();
  return true;
}

function close() {
  const pop = element();
  const restore = state ? state.trigger : null;
  if (pop) {
    pop.hidden = true;
    if (state) delete pop.dataset.edgeId;
  }
  state = null;
  restoreTrigger(restore);
}

function isOpen() {
  const pop = element();
  return !!(pop && !pop.hidden && state);
}

function refresh() {
  if (!state) return;
  const graph = graphNow();
  const edge = edgeOf(state.edgeId, graph);
  if (!edge) { close(); return; }
  const pop = element();
  if (!pop) return;
  const hadFocus = pop.contains(document.activeElement);
  paint(edge);
  if (hadFocus) {
    const focus = focusTarget(pop, edgeType(edge, graph));
    if (focus) focus.focus();
  }
}

/* 打开时保存副本；取消/Esc 不写，关闭时把焦点还给触发元素。 */
function cancel() {
  close();
}

function onSubmit(event) {
  const form = event.target.closest('[data-cond-form="pop"]');
  if (!form) return;
  event.preventDefault();
  const graph = graphNow();
  const edge = edgeOf(state && state.edgeId, graph);
  if (!edge) { close(); return; }
  const draft = readForm(form, edge, graph);
  if (!draft.ok) {
    showError(form, draft.message);
    return;
  }
  const result = validateAndCommit(edge.id, draft.condition);
  if (!result.ok) showError(form, result.message);
}

function onClick(event) {
  const action = event.target.closest('[data-act]');
  if (!action) return;
  if (!action.closest('#cvCondPop')) return;
  const name = action.dataset.act;
  if (name === 'cond-close' || name === 'cond-cancel') cancel();
}

function onKeyDown(event) {
  if (!state) return;
  if (event.key === 'Escape') {
    event.stopPropagation();
    close();
  }
}

function bind() {
  const pop = element();
  if (!pop || pop.dataset.bound === '1') return;
  pop.dataset.bound = '1';
  pop.addEventListener('click', onClick);
  pop.addEventListener('submit', onSubmit);
  pop.addEventListener('keydown', onKeyDown);
}

/* Node 侧导入纯函数（cards/inspector 复用）时没有 DOM：浮层绑定只在浏览器执行。 */
if (typeof document !== 'undefined') bind();

function currentEdgeId() {
  return state ? state.edgeId : '';
}

export {
  open,
  close,
  cancel,
  isOpen,
  refresh,
  isStartEdge,
  canEditCondition,
  conditionLabel,
  conditionText,
  formHTML,
  readForm,
  normaliseCondition,
  validateAndCommit,
  showError,
  clearError,
  numericCondition,
  currentEdgeId,
  isAgentSourceEdge
};
