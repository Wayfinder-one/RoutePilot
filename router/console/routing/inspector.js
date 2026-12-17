/* RTInspector · 三分支检查器（规格 §6.6）
   ------------------------------------------------------------------
   render(selection)：
     · node  → 按节点类型生成配置字段（问题/选项/关键词/时段/算子/模型/priority…）
     · edge  → 两端只读 + 类型 + 条件表单（复用 condpop） + 删除
     · graph → 名称 / 主 KEY / 时区 / 粘性 / 兜底模型 + 限额
   所有写入走 store.change：一次表单提交 = 一个历史项，不在 keystroke 上写草稿。
   选项 key 改名在提交前用探针快照预演（renameOptionKey）：先改到唯一临时 key
   再落到最终 key，因此同一次保存里的互换也能成功；冲突时留在编辑器并给出具体原因。
   提交/删除以本次渲染写在 data-ins-branch / data-ins-id 上的目标为准（旧调用方回退
   kit 选中）；删除节点/边/选项交给 requestDelete 的确认框（级联清单在那里生成）。

   ES module：app.js 装配时调用 configureInspector({ store, getGraph, getTree,
   getModels, getPeriods, getProviders, getJevServices, getCatalog, getTokens,
   getSelection, requestDelete, addEdge, toast, pickRoot })：
     · getModels 来自主 KEY 与画布内嵌模型目录（target 提交时补进画布快照）；
     · getPeriods 来自画布 runtime（画布不能引用未声明时段）；
     · getJevServices/getCatalog 用于图设置的 JEV 选择与「从全局 JSON 刷新运行配置」；
     · getTokens 返回 token-factory 令牌目录（[{id,name,department,...}]），图设置的
       主 KEY 下拉按它生成选项（可选主 KEY / 同名归属 / 已删除占位）；
     · pickRoot 由 app.js 装配：下拉选中后拉模型、确认清空、写回草稿，取消返回 false。
   ------------------------------------------------------------------ */
import './i18n-extra.js';
import * as RTGraph from './graph.js';
import { clone, stableStringify } from './runtime-schema.js';
import { REASONING_UI_ENABLED } from './features.js';
import { embedRuntimeModel, refreshRuntime, selectJev } from './runtime.js';
import { REQUEST_FACT_DEFINITIONS, REQUEST_FACT_IDS, requestFactDefinition } from './request-facts.js';
import { t, tf } from '../i18n.js';
import { MANUAL_ROOT_OPTION, buildRootPickerRows } from '../token-picker.js';
import { nodeName } from './cards.js';
import { helpButton } from './help.js';
import {
  canEditCondition,
  conditionText as conditionTextOf,
  formHTML,
  readForm,
  validateAndCommit
} from './condpop.js';

let deps = null;
export function configureInspector(next) { deps = next || null; }
const graphNow = () => (deps && typeof deps.getGraph === 'function' ? deps.getGraph() : null);
const treeNow = () => (deps && typeof deps.getTree === 'function' ? deps.getTree() : null);
const modelsNow = () => (deps && typeof deps.getModels === 'function' ? deps.getModels() : []);
const selectableModelsNow = selectedId =>
  (deps && typeof deps.getSelectableModels === 'function'
    ? deps.getSelectableModels(selectedId) : modelsNow());
const modelRefreshing = () =>
  !!(deps && typeof deps.isModelRefreshPending === 'function' &&
    deps.isModelRefreshPending());
const periodsNow = () => (deps && typeof deps.getPeriods === 'function' ? deps.getPeriods() : []);
const servicesNow = () => (deps && typeof deps.getJevServices === 'function' ? deps.getJevServices() : []);
const catalogNow = () => (deps && typeof deps.getCatalog === 'function' ? deps.getCatalog() : null);
const tokensNow = () => (deps && typeof deps.getTokens === 'function' ? deps.getTokens() || [] : []);
const toastNow = (message, tone) => { if (deps && deps.toast) deps.toast(message, tone); };
const selectionNow = () => (deps && typeof deps.getSelection === 'function'
  ? deps.getSelection() : { kind: null, id: null });
const requestDelete = selection => { if (deps && deps.requestDelete) deps.requestDelete(selection); };
const addEdge = draft => (deps && deps.addEdge ? deps.addEdge(draft) : null);
const esc = value => String(value == null ? '' : value)
  .replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;')
  .replace(/"/g, '&quot;').replace(/'/g, '&#39;');
const error = message => ({ ok: false, message: message });

const COMMON_TIMEZONES = [
  'Asia/Shanghai', 'Asia/Tokyo', 'Asia/Singapore', 'Asia/Kolkata', 'Europe/London',
  'Europe/Berlin', 'America/New_York', 'America/Chicago', 'America/Los_Angeles', 'UTC'
];

let bound = false;

/* 页签分栏（方案 B · 2026-12-04）：render() 每次整段重绘，选中页签与未保存基线
   必须放在模块级状态里，不能依赖 DOM 存活。 */
const TAB_KEYS = ['link', 'body', 'adv'];
let activeTab = 'link';
let dirtyBase = null;

/* ── 小工具 ─────────────────────────────────────────────────────── */

function nodeOf(id) {
  const graph = graphNow();
  return graph ? RTGraph.findNode(graph, id) : null;
}

function selectionOf() {
  return selectionNow();
}

/* 提交/删除以「当前渲染出来的分支」为准：render(selection) 把目标写在
   data-ins-branch / data-ins-id 上，避免 kit 选中在渲染后被静默改动时
   保存或删除写错节点。没有分支标记的旧调用方仍回退到 kit 选中。 */
function branchTarget(element) {
  const branch = element && element.closest ? element.closest('[data-ins-branch]') : null;
  if (branch && branch.dataset.insBranch && branch.dataset.insId) {
    return { kind: branch.dataset.insBranch, id: branch.dataset.insId };
  }
  const selected = selectionOf();
  return { kind: selected.kind, id: selected.id };
}

function findModel(id) {
  return modelsNow().find(model => model && model.id === id) || null;
}

function reasoningOf(model) {
  if (!model) return { efforts: [], default: null };
  let reasoning = model.reasoning;
  if (!reasoning && model.profile && typeof model.profile === 'object') reasoning = model.profile.reasoning;
  if (!reasoning || reasoning.declared === false || reasoning.supported === false) {
    return { efforts: [], default: null };
  }
  const efforts = Array.isArray(reasoning.efforts)
    ? reasoning.efforts.map(item => (typeof item === 'string' ? item : item && item.id)).filter(Boolean)
    : [];
  return { efforts: efforts, default: reasoning.default || null };
}

/* 条件来源标签：request 用事实注册表翻译，text/periods 沿用历史 key。
   未知来源防御性回退到「请求事实」，保证检查器永远有可读标签。 */
function conditionSourceLabel(node) {
  if (node.source === 'request') {
    const definition = requestFactDefinition(node.fact);
    return definition ? t(definition.titleKey) : t('cv.card.requestFact');
  }
  return node.source === 'periods' ? t('cv.card.periods') : t('cv.card.text');
}

function nodeKindLabel(node) {
  if (!node) return '';
  if (node.type === 'start') return t('cv.card.start');
  if (node.type === 'question') {
    if (node.question_type === 'choice') return t('cv.card.choice');
    if (node.question_type === 'noul') return t('cv.card.noul');
    /* agent（实验）既不是打分问题也不是 noul：标签独立，避免落进打分兜底。 */
    if (node.question_type === 'agent') return t('cv.card.agent');
    return t('cv.card.score');
  }
  if (node.type === 'logic') return t('cv.op.' + node.operator);
  if (node.type === 'condition') return conditionSourceLabel(node);
  if (node.type === 'target') return t('cv.node.target');
  return node.type;
}

function portLabel(node, portId) {
  if (!node) return portId;
  const port = RTGraph.portOf(node, portId, graphNow());
  if (!port) return portId;
  return port.label + ' · ' + portId;
}

function conditionText(edge) {
  return conditionTextOf(edge, graphNow());
}

/* 页签 key 三分支统一为 link / body / adv，模块级 activeTab 才能跨分支沿用；
   文案按分支分别给（边的「条件」、图设置的「概览/设置/运行」）。 */
const TAB_LABEL_KEYS = {
  node: { link: 'cv.ins.tabLink', body: 'cv.ins.tabBody', adv: 'cv.ins.tabAdv' },
  edge: { link: 'cv.ins.tabEdgeLink', body: 'cv.ins.tabEdgeBody', adv: 'cv.ins.tabAdv' },
  graph: { link: 'cv.ins.tabGraphLink', body: 'cv.ins.tabGraphBody', adv: 'cv.ins.tabGraphAdv' }
};

function tabLabel(branch, key) {
  const labels = TAB_LABEL_KEYS[branch] || TAB_LABEL_KEYS.node;
  return t(labels[key] || 'cv.ins.tab' + key.charAt(0).toUpperCase() + key.slice(1));
}

/* start 节点没有输入槽位、也只有标题一个可编辑字段：不渲染页签栏，保持单栏。 */
function tabsFor(node) {
  return node && node.type === 'start' ? [] : TAB_KEYS.slice();
}

/* 页签计数：连接 = 输入槽位数（含空槽位）；内容 = 该类型的主要条目数。 */
function tabCounts(node) {
  const graph = graphNow();
  const counts = { link: null, body: null, adv: null };
  if (graph) counts.link = RTGraph.portsOf(node, graph).filter(port => port.slot).length;
  if (node.type === 'question' && node.question_type === 'choice') {
    counts.body = (node.options || []).length;
  } else if (node.type === 'question' && node.question_type === 'score') {
    counts.body = (node.criteria || []).length;
  } else if (node.type === 'condition') {
    counts.body = node.source === 'text'
      ? (node.contains_any || []).length
      : node.source === 'periods'
        ? (node.periods || []).length
        : (requestFactDefinition(node.fact) ? 1 : 0);
  } else if (node.type === 'target') {
    counts.body = (node.models || []).filter(item => item && item.model).length;
  }
  return counts;
}

function fieldValue(form, name) {
  const element = form.querySelector('[data-field="' + name + '"]');
  if (!element) return '';
  if (element.type === 'checkbox') return element.checked;
  return element.value;
}

/* ── 输入槽位（规格 §2.5：槽位不是节点显式字段，入边决定占用） ──
   画布卡片不再提供「+ 槽位」入口；添加输入槽位 = 在检查器里新增一条入边。 */
/* 图标：复用 routing.html 的 #ri-* sprite，不引入外部资源。 */
const icon = name => '<svg class="rtc-ic" aria-hidden="true"><use href="#ri-' + name + '"/></svg>';

/* 来源节点与端口分开返回：槽位卡片渲染成「来源节点 → 端口」两段。 */
function slotSourceParts(graph, edge) {
  const source = RTGraph.findNode(graph, edge.source);
  const port = source ? RTGraph.portOf(source, edge.source_port, graph) : null;
  let label = edge.source_port;
  if (port) label = port.short && port.short !== 'true' ? port.short : port.id;
  return { name: source ? nodeName(source, graph) : edge.source, port: label };
}

function slotPortOptions(graph, node) {
  const groups = [];
  (graph.nodes || []).forEach(item => {
    if (!item || item.id === node.id) return;
    const ports = RTGraph.portsOf(item, graph).filter(port => port.dir === 'out');
    if (!ports.length) return;
    groups.push('<optgroup label="' + esc(item.title || item.id) + '">' +
      ports.map(port => {
        const typeLabel = port.type === 'number' ? t('cv.ins.typeNumber') : t('cv.ins.typeBoolean');
        return '<option value="' + esc(JSON.stringify([item.id, port.id])) + '">' +
          esc(port.label || port.id) + ' (' + esc(typeLabel) + ')</option>';
      }).join('') + '</optgroup>');
  });
  return groups.join('');
}

function slotsSection(node) {
  const graph = graphNow();
  if (!graph) return '';
  const ports = RTGraph.portsOf(node, graph).filter(port => port.slot);
  if (!ports.length) return '';
  const hasSource = (graph.nodes || []).some(item => item && item.id !== node.id &&
    RTGraph.portsOf(item, graph).some(port => port.dir === 'out'));
  const rows = ports.map(port => {
    const edge = (graph.edges || []).find(item => item && item.target === node.id && item.target_port === port.id);
    if (!edge) {
      return '<div class="rtc-ins-slot-wrap" data-slot-wrap="' + esc(port.id) + '">' +
        '<div class="rtc-ins-slot is-empty" data-slot-row="' + esc(port.id) + '">' +
        '<span class="rtc-ins-port is-ghost">' + esc(port.id) + '</span>' +
        '<div class="rtc-ins-slot-main"><div class="rtc-ins-slot-line mut">' +
        esc(t(hasSource ? 'cv.ins.slotUnconnected' : 'cv.ins.slotNoSource')) + '</div></div>' +
        (hasSource
          ? '<button type="button" class="btn sm" data-act="ins-slot-add" data-slot="' + esc(port.id) + '">' +
            icon('plus') + esc(t('cv.ins.slotLink')) + '</button>'
          : '') +
        '</div>' +
        (hasSource
          ? '<div class="rtc-ins-slot-picker" data-slot-picker="' + esc(port.id) + '" hidden>' +
            '<label class="field">' + esc(t('cv.ins.slotSource')) +
            '<select data-slot-source aria-label="' + esc(t('cv.ins.slotSource')) + '">' +
            slotPortOptions(graph, node) + '</select></label>' +
            '<button type="button" class="btn sm pri" data-act="ins-slot-create" data-slot="' + esc(port.id) + '">' +
            esc(t('cv.ins.slotConfirm')) + '</button></div>'
          : '') +
        '</div>';
    }
    const condition = conditionText(edge);
    const parts = slotSourceParts(graph, edge);
    const type = RTGraph.edgeType(edge, graph);
    const typeLabel = type === 'number' ? t('cv.ins.typeNumber') : t('cv.ins.typeBoolean');
    const conditionChip = !condition
      ? '<span class="mut">' + esc(t('cv.ins.slotNoCondition')) + '</span>'
      : '<span class="rtc-ins-cond is-static" data-cond-edge="' + esc(edge.id) + '">' +
        esc(condition) + '</span>';
    return '<div class="rtc-ins-slot" data-slot-wrap="' + esc(port.id) + '" data-slot-row="' + esc(port.id) + '">' +
      '<span class="rtc-ins-port">' + esc(port.id) + '</span>' +
      '<div class="rtc-ins-slot-main">' +
      '<div class="rtc-ins-slot-line">' + esc(parts.name) + icon('chev') +
      '<span class="mono">' + esc(parts.port) + '</span></div>' +
      '<div class="rtc-ins-slot-sub"><span class="rtc-ins-linetype">' + esc(typeLabel) + '</span>' +
      conditionChip + '</div></div>' +
      '<button type="button" class="rtc-ins-icon is-danger" data-act="ins-slot-remove" data-edge="' + esc(edge.id) +
      '" title="' + esc(t('cv.ins.slotUnlink')) + '" aria-label="' +
      esc(tf('cv.ins.slotUnlinkAria', { slot: port.id })) + '">' + icon('close') + '</button></div>';
  }).join('');
  /* 按端口总数判断，保持改造前行为：slotPorts 总会预留一个空槽位，
     因此单输入节点也会显示 OR 说明（2026-12-04 用户决定不改变条件）。 */
  const help = (node.type === 'question' || node.type === 'target') && ports.length > 1
    ? helpButton('cv.slot.orNote')
    : '';
  return '<div class="rtc-ins-sec"><div class="rtc-ins-sh">' + esc(t('cv.ins.upstream')) + help + '</div>' +
    '<div class="rtc-ins-slots">' + rows + '</div></div>';
}

function optionRows(form) {
  return Array.from(form.querySelectorAll('[data-opt-row]')).map(row => ({
    orig: row.dataset.optOrig || '',
    key: (row.querySelector('[data-opt-field="key"]') || {}).value || '',
    label: (row.querySelector('[data-opt-field="label"]') || {}).value || '',
    capability: (row.querySelector('[data-opt-field="capability"]') || {}).value || ''
  }));
}

function modelRows(form) {
  return Array.from(form.querySelectorAll('[data-model-row]')).map(row => ({
    model: (row.querySelector('[data-model-field="model"]') || {}).value || '',
    reasoning: REASONING_UI_ENABLED
      ? (row.querySelector('[data-model-field="reasoning"]') || {}).value || ''
      : ''
  }));
}

/* ── 节点表单片段 ───────────────────────────────────────────────── */

function optionRowHTML(option, orig) {
  const key = option.key == null ? '' : String(option.key);
  const label = option.label == null ? '' : option.label;
  /* 摘要行（key · label · 删除）+ 折叠的编辑区：三字段仍常驻 DOM，
     只是默认 hidden，因此 optionRows(form) 与一次提交语义都不受影响。 */
  return '<div class="rtc-opt-edit" data-opt-row="' + esc(key) + '" data-opt-orig="' + esc(orig) +
    '" data-opt-key="' + esc(orig) + '">' +
    '<div class="rtc-opt-head" data-opt-toggle>' +
    '<svg class="rtc-ic caret" aria-hidden="true"><use href="#ri-chev"/></svg>' +
    '<span class="rtc-opt-key">' + esc(key) + '</span>' +
    '<span class="rtc-opt-label">' + esc(label) + '</span>' +
    '<button type="button" class="rtc-ins-icon is-danger" data-act="opt-delete" data-opt-key="' + esc(key) +
    '" title="' + esc(t('cv.ins.optionDelete')) + '" aria-label="' +
    esc(tf('cv.ins.optionDeleteAria', { key: key })) + '">' + icon('close') + '</button>' +
    '</div>' +
    '<div class="rtc-opt-body" hidden>' +
    '<div class="field-row">' +
    '<label class="field">' + esc(t('cv.ins.optionKey')) +
    '<input type="text" data-opt-field="key" value="' + esc(key) + '" aria-label="' + esc(t('cv.ins.optionKey')) + '"></label>' +
    '<label class="field">' + esc(t('cv.ins.optionLabel')) +
    '<input type="text" data-opt-field="label" value="' + esc(label) +
    '" aria-label="' + esc(t('cv.ins.optionLabel')) + '"></label>' +
    '</div>' +
    '<label class="field">' + esc(t('cv.ins.optionCapability')) +
    '<textarea rows="2" data-opt-field="capability" aria-label="' + esc(t('cv.ins.optionCapability')) + '">' +
    esc(option.capability == null ? '' : option.capability) + '</textarea></label>' +
    '</div></div>';
}

/* 折叠摘要要跟着输入实时更新，否则展开改完再折叠会看到旧文案。 */
function syncOptionHead(row) {
  const key = row.querySelector('[data-opt-field="key"]');
  const label = row.querySelector('[data-opt-field="label"]');
  const headKey = row.querySelector('.rtc-opt-key');
  const headLabel = row.querySelector('.rtc-opt-label');
  if (key && headKey) headKey.textContent = key.value;
  if (label && headLabel) headLabel.textContent = label.value;
}

function reasoningOptionsHTML(model, selected) {
  const info = reasoningOf(model);
  const values = info.efforts.slice();
  const value = selected || '';
  if (value && values.indexOf(value) < 0) values.push(value);
  return '<option value="">' + esc(t('cv.ins.reasoningNone')) + '</option>' +
    values.map(id => '<option value="' + esc(id) + '"' + (id === value ? ' selected' : '') + '>' +
      esc(id) + '</option>').join('');
}

function reasoningHintHTML(modelId, reasoning) {
  const model = findModel(modelId);
  if (!model || (reasoning && reasoning.length)) return '';
  if (reasoningOf(model).efforts.length) return '';
  /* 未声明推理档位的模型只能选「不指定」：给出可操作的提示，避免看起来像界面缺陷。 */
  return '<div class="rtc-model-hint" data-reasoning-hint>' +
    esc(t('cv.ins.reasoningUndeclared')) + '</div>';
}

function modelRowHTML(item) {
  const modelId = (item && item.model) || '';
  const known = !!findModel(modelId);
  const options = modelOptionGroups(modelId);
  /* selectableModels 已经把当前值合成进选项；只有依赖未接线时才需要额外补一条。 */
  const selectableIds = new Set(selectableModelsNow(modelId).map(model => model && model.id));
  const extra = !known && modelId && !selectableIds.has(modelId)
    ? '<option value="' + esc(modelId) + '" selected data-model-source="snapshot">' +
      esc(modelId) + '</option>' : '';
  const reasoning = item && item.reasoning ? item.reasoning : '';
  const reasoningEditor = REASONING_UI_ENABLED
    ? '<label class="field">' + esc(t('cv.ins.reasoning')) +
      '<select data-model-field="reasoning" aria-label="' + esc(t('cv.ins.reasoning')) + '">' +
      reasoningOptionsHTML(findModel(modelId), reasoning) + '</select></label>'
    : '';
  const reasoningHint = REASONING_UI_ENABLED ? reasoningHintHTML(modelId, reasoning) : '';
  const refreshing = modelRefreshing();
  return '<div class="rtc-model-edit" data-model-row>' +
    '<label class="field">' + esc(t('cv.ins.model')) +
    '<select data-model-field="model" aria-label="' + esc(t('cv.ins.model')) + '"' +
    (refreshing ? ' disabled' : '') + '>' +
    options + extra + '</select></label>' +
    reasoningEditor +
    '<button type="button" class="btn sm ghost" data-act="model-remove" aria-label="' +
    esc(t('cv.ins.modelRemove')) + '">' + esc(t('cv.ins.modelRemove')) + '</button>' +
    (refreshing ? '<div class="rtc-model-hint" data-model-refreshing>' +
      esc(t('cv.ins.modelRefreshing')) + '</div>' : '') +
    reasoningHint +
    '</div>';
}

function fieldsForNode(node) {
  const startHelp = node.type === 'start' ? helpButton('cv.ins.startNote') : '';
  let html = '<div class="rtc-ins-sec"><div class="rtc-ins-sh">' + esc(t('cv.ins.node')) + startHelp + '</div>' +
    '<label class="field">' + esc(t('cv.ins.titleField')) +
    '<input type="text" data-field="title" value="' + esc(node.title || '') + '" aria-label="' +
    esc(t('cv.ins.titleField')) + '"></label></div>';

  if (node.type === 'start') {
    return html;
  }

  if (node.type === 'question') {
    /* Agent（实验，spec §8.2）：只读判定说明 + 实验提示。判定指令由服务端固定，
       所以这里绝不渲染 data-field="instructions"，也没有选项 / 判定标准 / 关键词 /
       时段 / 事实 / 模型 / 优先级控件；通用标题仍走上面的 title 字段。 */
    if (node.question_type === 'agent') {
      return html +
        '<div class="rtc-ins-sec"><div class="rtc-ins-sh">' +
        esc(t('cv.node.question-agent')) + '</div>' +
        '<div class="rtc-ins-note">' + esc(t('cv.desc.question-agent')) + '</div>' +
        '<div class="rtc-ins-note">' + esc(t('cv.ins.agentExplain')) + '</div>' +
        '<div class="rtc-ins-note">' + esc(t('cv.ins.agentFixed')) + '</div>' +
        '</div>';
    }
    html += '<div class="rtc-ins-sec"><div class="rtc-ins-sh">' + esc(t('cv.ins.question')) + '</div>' +
      '<label class="field">' + esc(t('cv.ins.instructions')) +
      '<textarea rows="3" data-field="instructions" aria-label="' + esc(t('cv.ins.instructions')) + '">' +
      esc(node.instructions || '') + '</textarea></label>';
    if (node.question_type === 'choice') {
      html += '<div class="rtc-ins-sh">' + esc(t('cv.ins.options')) + '</div>' +
        '<div data-opt-rows>' + (node.options || []).map(option => optionRowHTML(option, option.key)).join('') +
        '</div><button type="button" class="btn sm" data-act="opt-add">' +
        esc(t('cv.ins.optionAdd')) + '</button>';
    } else if (node.question_type === 'score') {
      html += '<label class="field">' + esc(t('cv.ins.criteria')) +
        '<input type="text" data-field="criteria" value="' + esc((node.criteria || []).join(', ')) +
        '" aria-label="' + esc(t('cv.ins.criteria')) + '"></label>';
    }
    html += '</div>';
  } else if (node.type === 'logic') {
    html += '<div class="rtc-ins-sec"><div class="rtc-ins-sh">' + esc(t('cv.ins.logic')) + '</div>' +
      '<label class="field">' + esc(t('cv.ins.operator')) +
      '<select data-field="operator" aria-label="' + esc(t('cv.ins.operator')) + '">' +
      ['and', 'or'].map(operator =>
        '<option value="' + esc(operator) + '"' + (node.operator === operator ? ' selected' : '') + '>' +
        esc(t('cv.op.' + operator)) + '</option>').join('') +
      '</select></label></div>';
  } else if (node.type === 'condition') {
    const requestFact = node.source === 'request';
    html += '<div class="rtc-ins-sec"><div class="rtc-ins-sh">' +
      esc(requestFact ? t('cv.card.requestFact') : conditionSourceLabel(node)) + '</div>';
    if (node.source === 'text') {
      html += '<label class="field">' + esc(t('cv.ins.keywords')) +
        '<textarea rows="2" data-field="keywords" aria-label="' + esc(t('cv.ins.keywords')) + '">' +
        esc((node.contains_any || []).join(', ')) + '</textarea></label>';
    } else if (node.source === 'periods') {
      const names = periodsNow().slice();
      (node.periods || []).forEach(name => { if (names.indexOf(name) < 0) names.push(name); });
      html += '<div class="rtc-ins-checks" data-field="periods">' +
        names.map(name => '<label class="rtc-check"><input type="checkbox" value="' + esc(name) + '"' +
          ((node.periods || []).indexOf(name) >= 0 ? ' checked' : '') + '> ' + esc(name) + '</label>').join('') +
        '</div>';
    } else {
      /* request 条件：下拉项完全由事实注册表生成（selected 按 node.fact），
         提交时只写 node.fact；false 语义提示随当前事实翻译。 */
      const definition = requestFactDefinition(node.fact);
      const options = REQUEST_FACT_DEFINITIONS.map(item =>
        '<option value="' + esc(item.id) + '"' +
        (node.fact === item.id ? ' selected' : '') + '>' +
        esc(t(item.titleKey)) + '</option>').join('');
      html += '<label class="field">' + esc(t('cv.ins.requestFact')) +
        '<select data-field="fact" aria-label="' + esc(t('cv.ins.requestFact')) + '">' +
        options + '</select></label>' +
        (definition
          ? '<div class="rtc-ins-note" data-fact-hint="' + esc(definition.id) + '">' +
            esc(t(definition.falseHintKey)) + '</div>'
          : '');
    }
    html += '</div>';
  } else if (node.type === 'target') {
    const models = (node.models && node.models.length) ? node.models : [{ model: '', reasoning: '' }];
    const rootBound = !!RTGraph.rootTokenIdOf(treeNow());
    const modelHelp = rootBound ? helpButton('cv.ins.modelSourceHint') : '';
    const sourceWarning = rootBound
      ? ''
      : '<div class="rtc-ins-note">' + esc(t('cv.ins.rootEmpty')) + '</div>';
    html += '<div class="rtc-ins-sec"><div class="rtc-ins-sh">' + esc(t('cv.ins.models')) + modelHelp + '</div>' +
      sourceWarning +
      '<div data-model-rows>' + models.map(modelRowHTML).join('') + '</div>' +
      '<label class="field">' + esc(t('cv.ins.priority')) +
      '<input type="number" min="1" step="1" data-field="priority" value="' +
      esc(node.priority == null ? 1 : node.priority) + '" aria-label="' + esc(t('cv.ins.priority')) + '"></label></div>';
  }
  return html;
}

/* 下游输出（只读）：本节点出口连到哪些节点。补齐路由语义，排障时不必在画布上找。 */
function downstreamSection(node) {
  const graph = graphNow();
  if (!graph) return '';
  const edges = (graph.edges || []).filter(edge => edge && edge.source === node.id);
  const rows = edges.map(edge => {
    const target = RTGraph.findNode(graph, edge.target);
    return '<button type="button" class="rtc-ins-slot is-stack is-link" data-act="ins-select-edge" data-edge="' +
      esc(edge.id) + '" title="' + esc(t('cv.ins.locateEdge')) + '">' +
      '<span class="rtc-ins-port is-out">' + esc(edge.source_port) + '</span>' +
      '<span class="rtc-ins-slot-src">' +
      esc((target ? nodeName(target, graph) : edge.target) + ' · ' + edge.target_port) + '</span></button>';
  }).join('');
  return '<div class="rtc-ins-sec"><div class="rtc-ins-sh">' + esc(t('cv.ins.downstream')) +
    '<span class="rtc-ins-count">' + edges.length + '</span></div>' +
    (rows || '<div class="rtc-ins-empty">' + esc(t('cv.ins.noDownstream')) + '</div>') + '</div>';
}

/* 高级页：只读信息 + 危险操作。类型信息只在头部 pill 出现一次，ID 不再占据可编辑
   字段区；删除节点从首屏移到这里（仍走 requestDelete 的级联确认框）。 */
function advancedSection(node) {
  const graph = graphNow();
  const edges = (graph && graph.edges) || [];
  const outPorts = graph ? RTGraph.portsOf(node, graph).filter(port => port.dir === 'out') : [];
  const inCount = edges.filter(edge => edge && edge.target === node.id).length;
  const outCount = edges.filter(edge => edge && edge.source === node.id).length;
  const typeText = [node.type, node.question_type || node.operator || node.source || '']
    .filter(Boolean).join(' / ');
  return '<div class="rtc-ins-sec"><div class="rtc-ins-sh">' + esc(t('cv.ins.readonly')) + '</div>' +
    '<div class="rtc-ins-row"><span>' + esc(t('cv.ins.id')) + '</span><b class="mono">' +
    esc(node.id) + '</b><button type="button" class="btn sm ghost" data-act="ins-copy-id">' +
    esc(t('cv.ins.copyId')) + '</button></div>' +
    '<div class="rtc-ins-row"><span>' + esc(t('cv.ins.nodeType')) + '</span><b>' +
    esc(typeText + '（' + nodeKindLabel(node) + '）') + '</b></div>' +
    '<div class="rtc-ins-row is-wrap"><span>' + esc(t('cv.ins.outPorts')) + '</span><b>' +
    esc(outPorts.map(port => port.id).join(' · ') || '—') + '</b></div></div>' +
    '<div class="rtc-ins-sec"><div class="rtc-ins-sh">' + esc(t('cv.ins.dangerZone')) + '</div>' +
    '<div class="rtc-ins-danger"><p>' +
    esc(tf('cv.ins.deleteNodeHint', { in: inCount, out: outCount })) + '</p>' +
    '<button type="button" class="btn sm danger" data-act="ins-delete-node">' +
    esc(t('cv.ins.deleteNode')) + '</button></div></div>';
}

function tabsHTML(branch, keys, counts) {
  return '<div class="rtc-ins-tabs" role="tablist">' + keys.map((key, index) => {
    const count = counts ? counts[key] : null;
    return '<button type="button" class="rtc-ins-tab' + (index === 0 ? ' is-on' : '') + '" role="tab"' +
      ' id="cvInsTab-' + key + '" aria-controls="cvInsPane-' + key + '"' +
      ' aria-selected="' + (index === 0 ? 'true' : 'false') + '"' +
      ' tabindex="' + (index === 0 ? '0' : '-1') + '" data-ins-tab="' + key + '">' +
      esc(tabLabel(branch, key)) +
      (count == null ? '' : '<span class="rtc-ins-tab-cnt">' + count + '</span>') +
      '<span class="rtc-ins-tab-dot" data-tab-dirty hidden title="' +
      esc(t('cv.ins.tabDirtyAria')) + '"></span></button>';
  }).join('') + '</div>';
}

function panesHTML(keys, panes) {
  return keys.map((key, index) => '<div class="rtc-ins-pane" role="tabpanel" id="cvInsPane-' + key + '"' +
    ' aria-labelledby="cvInsTab-' + key + '" data-ins-pane="' + key + '"' +
    (index === 0 ? '' : ' hidden') + '>' + (panes[key] || '') + '</div>').join('');
}

function applyTabs(root, key) {
  root.querySelectorAll('[data-ins-tab]').forEach(tab => {
    const on = tab.dataset.insTab === key;
    tab.classList.toggle('is-on', on);
    tab.setAttribute('aria-selected', String(on));
    tab.tabIndex = on ? 0 : -1;
  });
  root.querySelectorAll('[data-ins-pane]').forEach(pane => {
    pane.hidden = pane.dataset.insPane !== key;
  });
}

/* 记住的页签在当前分支不可用时回落到第一个页签（不同节点类型的页签集合一致，
   只有 start 节点完全没有页签）。 */
function resolveTab(root) {
  const available = Array.from(root.querySelectorAll('[data-ins-tab]'))
    .map(tab => tab.dataset.insTab);
  if (!available.length) return '';
  if (available.indexOf(activeTab) < 0) activeTab = available[0];
  return activeTab;
}

/* ── 未保存状态 ───────────────────────────────────────────────────
   渲染后拍一次表单快照；input/change/增删行后按索引逐项比对，得出变更数量与
   涉及的页签。快照与当前 DOM 永远同源，因此「改回原值」会重新变干净。 */
function controlPath(element) {
  const pane = element.closest('[data-ins-pane]');
  const tab = pane ? pane.dataset.insPane : 'all';
  const row = element.closest('[data-opt-row],[data-model-row]');
  let rowKey = '';
  if (row && row.parentNode) {
    const siblings = Array.from(row.parentNode.children).filter(item =>
      item.hasAttribute('data-opt-row') || item.hasAttribute('data-model-row'));
    rowKey = '@' + siblings.indexOf(row);
  }
  const field = element.dataset.field || element.dataset.insField || element.dataset.optField ||
    element.dataset.modelField || element.dataset.condField || '';
  return tab + '/' + field + rowKey + '/' + (element.type === 'checkbox' ? element.value : '');
}

function snapshot(form) {
  const controls = Array.from(form.querySelectorAll(
    '[data-field],[data-ins-field],[data-opt-field],[data-model-field],[data-cond-field],' +
    '[data-field="periods"] input'
  )).filter(element => element.matches('input,textarea,select'));
  const items = controls.map(element => {
    const pane = element.closest('[data-ins-pane]');
    return {
      path: controlPath(element),
      tab: pane ? pane.dataset.insPane : 'all',
      value: element.type === 'checkbox'
        ? String(element.checked)
        : String(element.value == null ? '' : element.value)
    };
  });
  items.push({ path: 'rows/opt', tab: 'body', value: String(form.querySelectorAll('[data-opt-row]').length) });
  items.push({ path: 'rows/model', tab: 'body', value: String(form.querySelectorAll('[data-model-row]').length) });
  return items;
}

function diffSnapshot(base, now) {
  const result = { count: 0, tabs: new Set() };
  if (!base || !now) return result;
  const total = Math.max(base.length, now.length);
  for (let index = 0; index < total; index += 1) {
    const before = base[index];
    const after = now[index];
    if (!before || !after || before.path !== after.path || before.value !== after.value) {
      result.count += 1;
      result.tabs.add((after || before).tab);
    }
  }
  return result;
}

function applyDirtyState(root) {
  const form = root.querySelector('[data-ins-form]') || root;
  const diff = diffSnapshot(dirtyBase, snapshot(form));
  const status = form.querySelector('[data-ins-status]');
  if (status) {
    status.textContent = diff.count ? tf('cv.ins.dirty', { n: diff.count }) : t('cv.ins.clean');
    status.classList.toggle('is-dirty', diff.count > 0);
  }
  const revert = form.querySelector('[data-act="ins-revert"]');
  if (revert) revert.disabled = diff.count === 0;
  form.querySelectorAll('[data-ins-tab]').forEach(tab => {
    const dot = tab.querySelector('[data-tab-dirty]');
    if (dot) dot.hidden = !diff.tabs.has(tab.dataset.insTab);
  });
  return diff;
}

/* 检查器自身提交触发的重绘必须照常进行（否则面板会停在刚提交的旧值上）；
   其余来源（拖节点、连线、撤销…）的重绘在有未提交输入时被 render() 跳过。 */
let selfCommit = false;

function commit(kind, mutate) {
  selfCommit = true;
  try { return deps.store.change(kind, mutate); } finally { selfCommit = false; }
}

function markStale(body) {
  if (body.querySelector('[data-ins-stale]')) return;
  body.insertAdjacentHTML('afterbegin',
    '<div class="rtc-ins-stale" data-ins-stale role="status"><span>' + esc(t('cv.ins.staleBody')) +
    '</span><button type="button" class="btn sm" data-act="ins-stale-refresh">' +
    esc(t('cv.ins.staleRefresh')) + '</button></div>');
}

function clearStale(body) {
  const banner = body.querySelector('[data-ins-stale]');
  if (banner) banner.remove();
}

/* 复制节点 ID：内网 http 下 navigator.clipboard 不可用，必须留 execCommand 兜底。 */
function copyText(text) {
  const value = String(text == null ? '' : text);
  const done = ok => toastNow(ok ? tf('cv.ins.copied', { id: value }) : t('cv.ins.copyFailed'), ok ? '' : 'warn');
  const fallback = () => {
    const area = document.createElement('textarea');
    area.value = value;
    area.setAttribute('readonly', '');
    area.style.position = 'fixed';
    area.style.opacity = '0';
    document.body.appendChild(area);
    area.select();
    let ok = false;
    try { ok = document.execCommand('copy'); } catch (error) { ok = false; }
    document.body.removeChild(area);
    done(ok);
  };
  if (navigator.clipboard && window.isSecureContext) {
    navigator.clipboard.writeText(value).then(() => done(true), fallback);
    return;
  }
  fallback();
}

/* 供装配层在切换选中前判断是否需要确认：与面板内的未保存计数同一套 diff。 */
function hasUnsavedChanges() {
  const root = currentBranch();
  if (!root || !dirtyBase) return false;
  const form = root.querySelector('[data-ins-form]') || root;
  return diffSnapshot(dirtyBase, snapshot(form)).count > 0;
}

/* 每次 render 之后调用：套用记住的页签并重置未保存基线。 */
function afterRender(body) {
  const root = body.querySelector('[data-ins-branch]');
  if (!root) { dirtyBase = null; return; }
  const key = resolveTab(root);
  if (key) applyTabs(root, key);
  const form = root.querySelector('[data-ins-form]');
  dirtyBase = form ? snapshot(form) : null;
  applyDirtyState(root);
}

function formTail(saveAction, extraActions, showSave = true) {
  return '<div class="rtc-ins-foot">' +
    '<div class="rtc-ins-error" data-ins-error role="alert" hidden></div>' +
    '<div class="rtc-ins-foot-row">' +
    '<span class="rtc-ins-status" data-ins-status>' + esc(t('cv.ins.clean')) + '</span>' +
    (extraActions || '') +
    '<button type="button" class="btn sm" data-act="ins-revert" title="' +
    esc(t('cv.ins.revertTitle')) + '" disabled>' + esc(t('cv.ins.revert')) + '</button>' +
    (showSave
      ? '<button type="submit" class="btn sm pri" data-act="' + saveAction + '">' +
        esc(t('cv.ins.apply')) + '</button>'
      : '') +
    '</div></div>';
}

function nodeBranch(node) {
  const open = '<div class="rtc-ins" data-ins-branch="node" data-ins-id="' + esc(node.id) +
    '" data-ins-node-type="' + esc(node.type) + '"><form data-ins-form="node" novalidate>';
  if (!tabsFor(node).length) {
    return open + fieldsForNode(node) + advancedSection(node) +
      formTail('ins-save-node') + '</form></div>';
  }
  const panes = {
    link: slotsSection(node) + downstreamSection(node),
    body: fieldsForNode(node),
    adv: advancedSection(node)
  };
  return open + tabsHTML('node', TAB_KEYS, tabCounts(node)) + panesHTML(TAB_KEYS, panes) +
    formTail('ins-save-node') + '</form></div>';
}

function edgeBranch(edge) {
  const graph = graphNow();
  const source = RTGraph.findNode(graph, edge.source);
  const target = RTGraph.findNode(graph, edge.target);
  const type = RTGraph.edgeType(edge, graph);
  const typeLabel = type === 'number' ? t('cv.ins.typeNumber') : t('cv.ins.typeBoolean');
  const editable = canEditCondition(edge, graph);
  /* 开始节点的默认边既不可编辑、也没有条件文案：整块条件区域都不渲染。 */
  const condition = conditionText(edge);
  const panes = {
    link: '<div class="rtc-ins-sec"><div class="rtc-ins-sh">' + esc(t('cv.ins.edge')) + '</div>' +
      '<div class="rtc-ins-row"><span>' + esc(t('cv.ins.source')) + '</span><b title="' +
      esc(edge.source + '.' + edge.source_port) + '">' +
      esc((source ? nodeName(source, graph) : edge.source) + ' · ' +
        portLabel(source, edge.source_port)) + '</b></div>' +
      '<div class="rtc-ins-row"><span>' + esc(t('cv.ins.target')) + '</span><b title="' +
      esc(edge.target + '.' + edge.target_port) + '">' +
      esc((target ? nodeName(target, graph) : edge.target) + ' · ' +
        edge.target_port) + '</b></div>' +
      '<div class="rtc-ins-row"><span>' + esc(t('cv.ins.type')) + '</span><b>' + esc(typeLabel) + '</b></div>' +
      (condition
        ? '<div class="rtc-ins-row"><span>' + esc(t('cv.ins.condition')) + '</span><b data-edge-condition>' +
          esc(condition) + '</b></div>'
        : '') +
      '</div>',
    body: editable
      ? '<div class="rtc-ins-sec"><div class="rtc-ins-sh">' + esc(t('cv.ins.condition')) + '</div>' +
        '<div class="rtc-cond-fields" data-cond-fields>' + formHTML(edge, graph) + '</div>' +
        '<div class="rtc-cond-error" data-cond-error role="alert" hidden></div></div>'
      : '',
    adv: '<div class="rtc-ins-sec"><div class="rtc-ins-sh">' + esc(t('cv.ins.dangerZone')) + '</div>' +
      '<div class="rtc-ins-danger"><p>' + esc(t('cv.ins.deleteEdgeHint')) + '</p>' +
      '<button type="button" class="btn sm danger" data-act="ins-delete-edge">' +
      esc(t('cv.ins.deleteEdge')) + '</button></div></div>'
  };
  /* 条件不可编辑（开始节点的默认边等）时不渲染「条件」页签。 */
  const keys = editable ? ['link', 'body', 'adv'] : ['link', 'adv'];
  return '<div class="rtc-ins" data-ins-branch="edge" data-ins-id="' + esc(edge.id) +
    '" data-edge-type="' + esc(type) + '">' +
    '<form data-ins-form="edge" novalidate>' +
    tabsHTML('edge', keys, null) + panesHTML(keys, panes) +
    formTail('ins-save-edge', '', editable) +
    '</form></div>';
}

/* 图设置里的 JEV 选择：选项来自 Core 托管的 JEV 服务目录（jev-services.json，id · 模型 · 地址），
   「不使用 JEV」值为空串。画布当前 JEV 若已从目录删除，额外保留一个当前值选项，
   避免打开设置就把漂移中的快照静默清空。 */
function currentJevId(tree) {
  return tree && tree.runtime && tree.runtime.jev && tree.runtime.jev.id
    ? tree.runtime.jev.id : '';
}

function jevOptionsHTML(tree) {
  const current = currentJevId(tree);
  const options = ['<option value=""' + (current ? '' : ' selected') + '>' +
    esc(t('cv.ins.jevNone')) + '</option>'];
  let known = false;
  servicesNow().forEach(service => {
    if (!service || !service.id) return;
    if (service.id === current) known = true;
    const label = [service.id, service.model, service.base_url].filter(Boolean).join(' · ');
    options.push('<option value="' + esc(service.id) + '"' +
      (service.id === current ? ' selected' : '') + '>' + esc(label) + '</option>');
  });
  if (current && !known) {
    const model = tree && tree.runtime && tree.runtime.jev ? tree.runtime.jev.model : '';
    const label = [current, model].filter(Boolean).join(' · ');
    options.push('<option value="' + esc(current) + '" selected>' +
      esc(tf('cv.ins.jevMissingOption', { label: label })) + '</option>');
  }
  return options.join('');
}

/* 运行快照摘要：让用户看清当前画布声明的是哪一份目录（而非数据库目录）。 */
function runtimeSummary(tree) {
  const runtime = tree && tree.runtime;
  if (!runtime) return t('cv.ins.errRuntimeMissing');
  const backends = runtime.backends || {};
  const providers = Array.isArray(backends.providers) ? backends.providers.length : 0;
  const models = Array.isArray(backends.models) ? backends.models.length : 0;
  const periods = Array.isArray(runtime.time_periods) ? runtime.time_periods.length : 0;
  const window = runtime.jev_window || {};
  return tf('cv.ins.runtimeSummary', {
    providers: providers,
    models: models,
    periods: periods,
    input: window.input_tokens == null ? '—' : window.input_tokens,
    context: window.context_tokens == null ? '—' : window.context_tokens
  });
}

/* target 提交：把所选模型（及 provider）的非密钥信息补进画布快照。
   token-factory 模型选项优先（materializeTokenModel 物化），其次兼容旧快照条目；
   同 ID 已存在时不覆盖旧快照（目录漂移只作为检查提示），也不会重新拉取上游。
   返回 {ok, missing}：无法物化且快照内不存在的模型由提交方给出可操作错误。 */
function embedTargetModels(tree, modelIds) {
  if (!tree || !tree.runtime) return { ok: true, missing: [] };
  const catalog = catalogNow() || {};
  const missing = [];
  (modelIds || []).forEach(id => {
    if (!id) return;
    const backends = tree.runtime.backends || {};
    const models = Array.isArray(backends.models) ? backends.models : [];
    /* 旧图快照里已声明的模型直接沿用，不需要（也不允许）用目录覆盖。 */
    if (models.some(item => item && item.id === id)) return;
    let embedded = null;
    try {
      embedded = embedRuntimeModel(tree.runtime, id, catalog);
    } catch (error) {
      embedded = null;
    }
    const nextModels = embedded && embedded.backends && Array.isArray(embedded.backends.models)
      ? embedded.backends.models : [];
    if (!nextModels.some(item => item && item.id === id)) {
      missing.push(id);
      return;
    }
    tree.runtime = embedded;
  });
  return { ok: missing.length === 0, missing: missing };
}

/* 模型来源分组：主 KEY 可用 / 当前画布快照。 */
function modelSourceLabel(source) {
  return source === 'token' ? t('cv.root.modelSource') : t('cv.modelSource.snapshot');
}

function modelOptionGroups(selectedId) {
  const models = selectableModelsNow(selectedId);
  const order = ['token', 'snapshot'];
  const groups = [];
  const used = new Set();
  order.forEach(source => {
    const items = models.filter(model => model && model.id && model.source === source);
    if (!items.length) return;
    const label = source === 'snapshot' && items.every(model => model.currentOnly)
      ? t('cv.modelSource.current') : modelSourceLabel(source);
    const body = items.map(model => {
      used.add(model.id);
      /* 当前值不在主 KEY 目录时只用于查看，不能重新选中；其余历史快照不出现。 */
      const detail = model.currentOnly ? ' · ' + t('cv.ins.modelCurrentOnly')
        : model.outOfList ? ' · ' + t('cv.root.modelOutOfList') : '';
      const currentAttrs = model.currentOnly
        ? ' data-model-current-only="1" disabled' : '';
      return '<option value="' + esc(model.id) + '" data-model-source="' + esc(source) + '"' +
        currentAttrs + (model.id === selectedId ? ' selected' : '') + '>' +
        esc(model.id + detail) + '</option>';
    }).join('');
    groups.push('<optgroup label="' + esc(label) + '">' + body + '</optgroup>');
  });
  /* 兜底：来源字段缺失的模型也要出现在下拉里，不能因为分组丢掉可选项。 */
  const rest = models.filter(model => model && model.id && !used.has(model.id));
  if (rest.length) {
    groups.push(rest.map(model => '<option value="' + esc(model.id) + '"' +
      (model.id === selectedId ? ' selected' : '') + '>' + esc(model.id) + '</option>').join(''));
  }
  return groups.join('');
}

function statCell(value, label) {
  return '<div class="rtc-statcell"><b>' + esc(value) + '</b><span>' + esc(label) + '</span></div>';
}

function limitRow(name, used, limit) {
  return '<div class="rtc-ins-row" data-limit="' + esc(name) + '"><span>' +
    esc(t('cv.ins.limit' + name.charAt(0).toUpperCase() + name.slice(1))) + '</span><b>' +
    esc(tf('cv.ins.limitValue', { used: used, limit: limit })) + '</b></div>';
}

function graphBranch(graph, tree) {
  const nodes = (graph.nodes || []).length;
  const edges = (graph.edges || []).length;
  const questions = (graph.nodes || []).filter(node => node.type === 'question').length;
  const limits = RTGraph.LIMITS;
  const targets = (graph.nodes || []).filter(node => node.type === 'target');
  const targetOptions = selected => '<option value="">' + esc(t('cv.ins.none')) + '</option>' +
    targets.map(node => {
      const models = (Array.isArray(node.models) ? node.models : [])
        .filter(item => item && typeof item === 'object' && item.model)
        .map(item => item.model +
          (REASONING_UI_ENABLED && item.reasoning ? ' · ' + item.reasoning : ''));
      const modelText = models.join(' / ') || t('cv.card.noModels');
      const name = nodeName(node, graph);
      return '<option value="' + esc(node.id) + '"' +
        (node.id === selected ? ' selected' : '') +
        ' title="' + esc(node.id + ' · ' + modelText) + '">' +
        esc(name + ' · ' + modelText) + '</option>';
    }).join('');
  const zones = COMMON_TIMEZONES.slice();
  try {
    if (typeof Intl.supportedValuesOf === 'function') {
      Intl.supportedValuesOf('timeZone').forEach(zone => { if (zones.indexOf(zone) < 0) zones.push(zone); });
    }
  } catch (error) { /* 浏览器不支持时只用常用时区 */ }
  const currentZone = (tree && tree.timezone) || 'Asia/Shanghai';
  if (zones.indexOf(currentZone) < 0) zones.push(currentZone);
  const sticky = (tree && tree.sticky) || { enabled: false, ttl_seconds: 1800 };
  const panes = {
    link: '<div class="rtc-ins-sec"><div class="rtc-ins-sh">' + esc(t('cv.inspectorStats')) + '</div>' +
      '<div class="rtc-statgrid">' + statCell(nodes, t('cv.inspectorNodes')) +
      statCell(edges, t('cv.inspectorEdges')) + statCell(questions, t('cv.inspectorQuestions')) + '</div></div>' +
      '<div class="rtc-ins-sec"><div class="rtc-ins-sh">' + esc(t('cv.ins.limits')) + '</div>' +
      limitRow('nodes', nodes, limits.nodes) + limitRow('edges', edges, limits.edges) +
      limitRow('questions', questions, limits.questions) +
      '<div class="rtc-ins-row" data-limit="waves"><span>' + esc(t('cv.ins.limitWaves')) + '</span><b>' +
      esc(tf('cv.ins.limitWavesValue', { limit: limits.waves })) + '</b></div></div>',
    body: '<div class="rtc-ins-sec"><div class="rtc-ins-sh">' + esc(t('cv.inspectorGraph')) + '</div>' +
    '<label class="field">' + esc(t('cv.ins.graphName')) +
    '<input type="text" data-field="name" value="' + esc((tree && tree.name) || '') +
    '" aria-label="' + esc(t('cv.ins.graphName')) + '"></label>' +
    /* 主 KEY 绑定：一张画布只绑一个主 KEY，它的 auto 请求与全部子 KEY 都命中
       这张图。控件与兜底模型/决策服务同一形态（行内下拉）；选中即走 app.js 的
       「拉模型 → 确认清空 → 写回草稿」，末项保留手工输入作为降级入口。 */
    '<div class="field rtc-ins-field">' +
    '<div class="rtc-ins-field-head"><label for="cvRootSelect">' + esc(t('cv.ins.root')) + '</label>' +
    helpButton('cv.ins.rootHint') + '</div>' +
    '<select id="cvRootSelect" data-field="root" aria-label="' + esc(t('cv.ins.root')) + '">' +
    rootSelectOptionsHTML(tree) + '</select></div>' +
    '<label class="field">' + esc(t('cv.ins.timezone')) +
    '<input type="text" list="cvTzList" data-field="timezone" value="' + esc(currentZone) +
    '" aria-label="' + esc(t('cv.ins.timezone')) + '">' +
    '<datalist id="cvTzList">' + zones.map(zone => '<option value="' + esc(zone) + '"></option>').join('') +
    '</datalist></label>' +
    '<label class="rtc-check"><input type="checkbox" data-field="sticky"' +
    (sticky.enabled ? ' checked' : '') + '> ' + esc(t('cv.ins.sticky')) + '</label>' +
    '<label class="field">' + esc(t('cv.ins.stickyTtl')) +
    '<input type="number" min="1" step="1" data-field="stickyTtl" value="' +
    esc(sticky.ttl_seconds == null ? 1800 : sticky.ttl_seconds) + '" aria-label="' +
    esc(t('cv.ins.stickyTtl')) + '"></label>' +
    '<label class="field">' + esc(t('cv.ins.fallback')) +
    '<select data-field="fallback" aria-label="' + esc(t('cv.ins.fallback')) + '">' +
    targetOptions(graph.error_fallback) + '</select></label></div>',
    adv: '<div class="rtc-ins-sec"><div class="rtc-ins-sh">' + esc(t('cv.ins.runtime')) + '</div>' +
    '<label class="field">' + esc(t('cv.ins.jev')) +
    '<select data-field="jev" aria-label="' + esc(t('cv.ins.jev')) + '">' +
    jevOptionsHTML(tree) + '</select></label>' +
    '<div class="rtc-ins-note" data-runtime-summary>' + esc(runtimeSummary(tree)) + '</div>' +
    '<button type="button" class="btn sm" data-act="ins-refresh-runtime">' +
    esc(t('cv.ins.refreshRuntime')) + '</button></div>'
  };
  return '<div class="rtc-ins" data-ins-branch="graph" data-ins-id="root">' +
    '<form data-ins-form="graph" novalidate>' +
    tabsHTML('graph', TAB_KEYS, null) + panesHTML(TAB_KEYS, panes) +
    formTail('ins-save-graph') + '</form></div>';
}

/* ── render ─────────────────────────────────────────────────────── */

function render(selection, options) {
  const body = document.getElementById('cvInspectorBody');
  if (!body) return false;
  bind();
  /* 画布被别处改动（拖节点、连线、快速创建、撤销…）时不能清掉未提交输入：
     跳过重绘并提示，由用户决定「应用 / 还原 / 放弃修改并刷新」。
     检查器自身提交（selfCommit）与显式 force（还原、确认丢弃）照常重绘。 */
  if (!(options && options.force) && !selfCommit && hasUnsavedChanges()) {
    markStale(body);
    return false;
  }
  clearStale(body);
  paint(body, selection || selectionOf());
  return true;
}

function paint(body, selected) {
  const graph = graphNow();
  if (!graph) {
    body.innerHTML = '<div class="rtc-ins-note">' + esc(t('cv.ins.notReady')) + '</div>';
    dirtyBase = null;
    return;
  }
  const sub = document.getElementById('cvInspectorSub');
  const pill = document.getElementById('cvInspectorPill');
  const setPill = text => {
    if (!pill) return;
    if (text) { pill.hidden = false; pill.textContent = text; }
    else { pill.hidden = true; pill.textContent = ''; }
  };
  if (selected && selected.kind === 'node') {
    const node = nodeOf(selected.id);
    if (node) {
      body.innerHTML = nodeBranch(node);
      afterRender(body);
      if (sub) sub.textContent = nodeName(node, graph);
      /* 节点编辑卡片标题旁的 pill：target 显示模型数，其余显示节点类型。 */
      if (node.type === 'target') {
        const count = (Array.isArray(node.models) ? node.models : [])
          .filter(item => item && item.model).length;
        setPill(tf('cv.inspectorPill', { n: count }));
      } else {
        setPill(nodeKindLabel(node));
      }
      return;
    }
  }
  if (selected && selected.kind === 'edge') {
    const edge = (graph.edges || []).find(item => item && item.id === selected.id);
    if (edge) {
      body.innerHTML = edgeBranch(edge);
      afterRender(body);
      if (sub) sub.textContent = edge.id;
      setPill(t('cv.ins.edge'));
      return;
    }
  }
  body.innerHTML = graphBranch(graph, treeNow());
  afterRender(body);
  if (sub) sub.textContent = 'root';
  setPill('');
}

/* ── 提交：节点 ─────────────────────────────────────────────────── */

/* 两阶段改名：先把所有变更行改成唯一临时 key，再统一落到最终 key。
   这样同一次保存里的 key 互换（easy→strong、strong→light）不会因为
   「新 key 仍被后一行占用」而误报：只要最终 key 集合唯一就能成功。
   预校验负责空 key / 空白 / 句点 / 最终重复；阶段 2 的失败是真冲突，
   优先点名占用最终 key 的选项。 */
function applyOptionRows(treeRoot, node, rows) {
  const keys = Object.create(null);
  const labels = Object.create(null);
  const options = node.options || [];
  for (let index = 0; index < rows.length; index += 1) {
    const row = rows[index];
    const key = row.key.trim();
    if (!key) return error(t('cv.ins.errOptionKey'));
    if (/\s/.test(key) || key.indexOf('.') >= 0 || key.length > 64) {
      return error(t('cv.ins.errOptionKeyInvalid'));
    }
    if (keys[key]) return error(tf('cv.ins.errOptionKeyExists', { key: key }));
    keys[key] = true;
    const label = row.label.trim();
    if (!label) return error(t('cv.ins.errOptionLabel'));
    if (labels[label]) return error(tf('cv.ins.errOptionLabelDup', { label: label }));
    labels[label] = true;
    if (!row.capability.trim()) return error(t('cv.ins.errOptionCapability'));
    if (row.orig && !options.some(option => option && option.key === row.orig)) {
      return error(t('cv.ins.errOptionRename'));
    }
  }
  const plan = rows.filter(row => row.orig && row.orig !== row.key.trim());
  const reserved = Object.create(null);
  options.forEach(option => { if (option && option.key) reserved[option.key] = true; });
  rows.forEach(row => { reserved[row.key.trim()] = true; });
  let tempSeq = 0;
  const nextTempKey = () => {
    let key;
    do { tempSeq += 1; key = '__opt_tmp_' + tempSeq; } while (reserved[key]);
    reserved[key] = true;
    return key;
  };
  /* 阶段 1：变更行旧 key → 唯一临时 key，避免新 key 被尚未改名的行占用。 */
  for (let index = 0; index < plan.length; index += 1) {
    const temp = nextTempKey();
    plan[index].temp = temp;
    const renamed = RTGraph.renameOptionKey(treeRoot, node.id, plan[index].orig, temp);
    if (!renamed.ok) return error(t('cv.ins.errOptionRename'));
  }
  /* 阶段 2：临时 key → 最终 key；最终 key 已被占用时给出具体占用 key。 */
  for (let index = 0; index < plan.length; index += 1) {
    const key = plan[index].key.trim();
    const renamed = RTGraph.renameOptionKey(treeRoot, node.id, plan[index].temp, key);
    if (!renamed.ok) {
      const blocker = (node.options || []).find(option => option && option.key === key);
      if (blocker) return error(tf('cv.ins.errOptionKeyExists', { key: key }));
      return error(t('cv.ins.errOptionRename'));
    }
  }
  for (let index = 0; index < rows.length; index += 1) {
    const row = rows[index];
    const key = row.key.trim();
    const label = row.label.trim();
    const capability = row.capability.trim();
    if (row.orig) {
      const option = (node.options || []).find(item => item && item.key === key);
      if (!option) return error(t('cv.ins.errOptionRename'));
      option.label = label;
      option.capability = capability;
    } else {
      node.options = node.options || [];
      node.options.push({ key: key, label: label, capability: capability });
    }
  }
  return { ok: true };
}

function applyNodeValues(treeRoot, nodeId, values) {
  const node = RTGraph.findNode(treeRoot, nodeId);
  if (!node) return error(t('cv.ins.nodeMissing'));
  if (values.title !== undefined) {
    const title = String(values.title || '').trim();
    if (title) node.title = title;
    else delete node.title;
  }
  if (node.type === 'start') return { ok: true };

  if (node.type === 'question') {
    /* Agent（实验）：表单没有 instructions 字段（判定指令服务端固定），这里只跳过
       「自定义说明非空」这一条；choice / noul / score 的校验完全不变。 */
    if (node.question_type === 'agent') return { ok: true };
    const instructions = String(values.instructions || '').trim();
    if (!instructions) return error(t('cv.ins.errInstructions'));
    node.instructions = instructions;
    if (node.question_type === 'choice') {
      const applied = applyOptionRows(treeRoot, node, values.options || []);
      if (!applied.ok) return applied;
    } else if (node.question_type === 'score') {
      const parts = String(values.criteria || '').split(/[,，\s]+/).filter(Boolean);
      const levels = parts.map(Number);
      if (levels.length < RTGraph.LIMITS.criteriaMin || levels.length > RTGraph.LIMITS.criteriaMax ||
          levels.some(level => !Number.isFinite(level))) {
        return error(t('cv.ins.errCriteria'));
      }
      node.criteria = levels;
    }
  } else if (node.type === 'logic') {
    if (['and', 'or'].indexOf(values.operator) < 0) return error(t('cv.ins.errOperator'));
    node.operator = values.operator;
  } else if (node.type === 'condition') {
    if (node.source === 'text') {
      const words = String(values.keywords || '').split(/[,，\n]+/).map(word => word.trim()).filter(Boolean);
      if (!words.length) return error(t('cv.ins.errKeywords'));
      node.contains_any = words;
    } else if (node.source === 'periods') {
      const periods = values.periods || [];
      if (!periods.length) return error(t('cv.ins.errPeriods'));
      node.periods = periods.slice();
    } else {
      /* 事实选择只能来自注册表：未知 id 在写历史项之前拒绝（probe 与真实提交
         走同一函数，绝不会把非法 fact 写进草稿）。 */
      if (REQUEST_FACT_IDS.indexOf(values.fact) < 0) return error(t('cv.ins.errFact'));
      node.fact = values.fact;
    }
  } else if (node.type === 'target') {
    const models = (values.models || []).filter(item => item.model);
    if (!models.length) return error(t('cv.ins.errModels'));
    node.models = models.map(item => (item.reasoning
      ? { model: item.model, reasoning: item.reasoning }
      : { model: item.model }));
    const priority = Number(values.priority);
    if (!Number.isInteger(priority) || priority < 1) return error(t('cv.ins.errPriority'));
    const duplicate = (treeRoot.nodes || []).some(item =>
      item && item.type === 'target' && item.id !== node.id && item.priority === priority);
    if (duplicate) return error(tf('cv.ins.errPriorityDup', { value: priority }));
    node.priority = priority;
  }
  return { ok: true };
}

function submitNode(form) {
  const target = branchTarget(form);
  if (target.kind !== 'node') return error(t('cv.ins.nodeMissing'));
  const node = nodeOf(target.id);
  if (!node) return error(t('cv.ins.nodeMissing'));
  const values = {
    title: fieldValue(form, 'title'),
    instructions: fieldValue(form, 'instructions'),
    criteria: fieldValue(form, 'criteria'),
    operator: fieldValue(form, 'operator'),
    keywords: fieldValue(form, 'keywords'),
    fact: fieldValue(form, 'fact'),
    priority: fieldValue(form, 'priority'),
    options: optionRows(form),
    models: modelRows(form),
    periods: Array.from(form.querySelectorAll('[data-field="periods"] input:checked'))
      .map(input => input.value)
  };
  const probe = clone(treeNow());
  const check = applyNodeValues(probe.root, target.id, values);
  if (!check.ok) return check;
  /* target 模型来自渠道实时目录（token-factory 主 KEY）：所选模型（及 provider）必须在同一次
     历史项里补进画布快照；同 ID 已存在时不被目录覆盖。无法物化的新模型给出可操作
     错误，而不是保存一个引用快照外模型的草稿（服务端会 422）。 */
  const isTarget = node.type === 'target';
  if (isTarget) {
    const embedded = embedTargetModels(probe, (values.models || []).map(item => item.model));
    if (!embedded.ok) {
      return error(tf('cv.ins.modelUnavailable', { id: embedded.missing.join(', ') }));
    }
  }
  const before = node;
  const after = RTGraph.findNode(probe.root, target.id);
  const runtimeChanged = stableStringify(probe.runtime) !==
    stableStringify(treeNow().runtime);
  /* no-op 提交不产生历史项（与 RTCondPop 的 sameCondition 跳过一致）。 */
  if (before && after && !runtimeChanged &&
      stableStringify(before) === stableStringify(after)) {
    return { ok: true, changed: false };
  }
  /* store.change() 在运行锁/保存锁下返回 false：留在编辑器并报错，不能假成功。 */
  if (commit('behavior', tree => {
    applyNodeValues(tree.root, target.id, values);
    if (isTarget && probe.runtime) tree.runtime = clone(probe.runtime);
  }) === false) return error(t('cv.saveBlocked'));
  return { ok: true, changed: true };
}

/* ── 提交：边（复用 RTCondPop 唯一提交路径） ─────────────────────── */

function submitEdge(form) {
  const target = branchTarget(form);
  if (target.kind !== 'edge') return error(t('cv.cond.edgeMissing'));
  const graph = graphNow();
  const edge = (graph.edges || []).find(item => item && item.id === target.id);
  if (!edge) return error(t('cv.cond.edgeMissing'));
  const draft = readForm(form, edge, graph);
  if (!draft.ok) return draft;
  /* 条件提交走 condpop 的唯一提交路径；它内部同样会触发重绘。 */
  selfCommit = true;
  let result;
  try { result = validateAndCommit(edge.id, draft.condition); } finally { selfCommit = false; }
  return result.ok ? { ok: true, changed: result.changed !== false } : result;
}

/* ── 提交：图设置 ───────────────────────────────────────────────── */

function isTimeZone(value) {
  return RTGraph.isTimeZone(value);
}

/* 同名令牌在下拉里只能靠人区分：补一个短归属（用户），完整归属留给 title。 */
function ownerLabel(token) {
  const user = String((token && token.user_name) || '').trim();
  if (user) return user;
  const id = Number(token && token.user_id);
  return id > 0 ? '#' + id : '';
}

/* 主 KEY 下拉选项：与兜底模型/决策服务同一形态（行内 `<select>`）。
   · 目录里的可选主 KEY 显示 `名称 (#id)`；同名令牌补所属用户，避免只能靠 id
     区分（多个 system_default）；
   · 目录里查不到的已绑定 ID（已删除 / 跨实例导入）仍要有一个选中项，标成
     `#id（已删除）`，否则下拉会静默跳到别的令牌上；
   · 草稿未绑定（0）显示空值占位：启用前必须选择；
   · 末项是手工输入入口（MANUAL_ROOT_OPTION）：目录缺失或需要填目录外的 ID 时
     打开令牌弹层，仍走同一套子 KEY → 主 KEY 映射规则（spec §8.1）。 */
function rootSelectOptionsHTML(tree) {
  const rootTokenId = RTGraph.rootTokenIdOf(tree);
  const rows = buildRootPickerRows(tokensNow(), rootTokenId);
  const nameCounts = new Map();
  rows.forEach(row => {
    const name = String((row.token && row.token.name) || '');
    nameCounts.set(name, (nameCounts.get(name) || 0) + 1);
  });
  const options = [];
  if (!rootTokenId) {
    options.push('<option value="" selected>' + esc(t('cv.ins.rootNone')) + '</option>');
  }
  rows.forEach(row => {
    const name = String((row.token && row.token.name) || '');
    const owner = ownerLabel(row.token);
    const label = nameCounts.get(name) > 1 && owner ? row.label + ' · ' + owner : row.label;
    options.push('<option value="' + esc(row.id) + '" data-root-token-id="' + esc(row.id) + '"' +
      (row.selected ? ' selected' : '') + ' title="' + esc(row.owner) + '">' +
      esc(label) + '</option>');
  });
  if (rootTokenId && !rows.some(row => row.selected)) {
    options.push('<option value="' + esc(rootTokenId) + '" data-root-token-id="' +
      esc(rootTokenId) + '" selected>' + esc(tf('cv.root.deleted', { id: rootTokenId })) +
      '</option>');
  }
  options.push('<option value="' + esc(MANUAL_ROOT_OPTION) + '">' +
    esc(t('cv.ins.rootManual')) + '</option>');
  return options.join('');
}

function submitGraph(form) {
  const graph = graphNow();
  const tree = treeNow();
  const name = String(fieldValue(form, 'name') || '').trim();
  if (!name) return error(t('cv.ins.errName'));
  /* 主 KEY 绑定由主 KEY 下拉直接写进草稿（它同时负责拉模型与清空确认），
     提交时只读草稿现值；普通保存不会覆盖它。 */
  let rootTokenId;
  try {
    rootTokenId = RTGraph.normalizeRootTokenId(tree && tree.root_token_id);
  } catch (saveError) {
    return error(tf('cv.ins.errTokens', {
      err: String(saveError && saveError.message ? saveError.message : saveError)
    }));
  }
  const timezone = String(fieldValue(form, 'timezone') || '').trim();
  if (!isTimeZone(timezone)) return error(tf('cv.ins.errTimezone', { value: timezone }));
  const ttl = Number(fieldValue(form, 'stickyTtl'));
  if (!Number.isInteger(ttl) || ttl < 1) return error(t('cv.ins.errStickyTtl'));
  const targetIds = (graph.nodes || []).filter(node => node.type === 'target').map(node => node.id);
  const fallback = String(fieldValue(form, 'fallback') || '') || null;
  if (fallback && targetIds.indexOf(fallback) < 0) return error(t('cv.ins.errFallback'));
  const sticky = { enabled: !!fieldValue(form, 'sticky'), ttl_seconds: ttl };
  if (!tree || !tree.runtime) return error(t('cv.ins.errRuntimeMissing'));

  /* JEV 选择：只有「所选 id 与当前快照不同」时才替换 JEV 快照与窗口（同 ID 不静默
     覆盖画布快照，JSON 漂移留给「从全局 JSON 刷新」或 /admin/try 的检查提示）。 */
  const jevId = String(fieldValue(form, 'jev') || '');
  const currentId = currentJevId(tree);
  let runtime = tree.runtime;
  if (jevId !== currentId) {
    if (!jevId) {
      runtime = selectJev(tree.runtime, null);
    } else {
      const service = servicesNow().find(item => item && item.id === jevId);
      if (!service) return error(tf('cv.ins.errJevUnknown', { id: jevId }));
      runtime = selectJev(tree.runtime, service);
    }
  }
  /* 存在问题节点时 JEV 不能为空：本地与服务端启用校验同一条硬规则。 */
  const questions = (graph.nodes || []).filter(node => node.type === 'question').length;
  if (questions && !runtime.jev) return error(t('cv.ins.errJevRequired'));

  const committed = {
    name: name,
    root_token_id: rootTokenId,
    timezone: timezone,
    sticky: sticky,
    fallback: fallback,
    jevId: runtime.jev ? runtime.jev.id : null,
    window: runtime.jev_window
  };
  const previous = {
    name: tree.name,
    root_token_id: RTGraph.normalizeRootTokenId(tree.root_token_id),
    timezone: tree.timezone,
    sticky: tree.sticky,
    fallback: graph.error_fallback,
    jevId: tree.runtime.jev ? tree.runtime.jev.id : null,
    window: tree.runtime.jev_window
  };
  /* no-op 提交不产生历史项（与 RTCondPop 的 sameCondition 跳过一致）。 */
  if (stableStringify(previous) === stableStringify(committed)) {
    return { ok: true, changed: false };
  }
  /* 名称/主 KEY/时区/粘性/兜底与新 JEV（含窗口）写在同一个历史项里。 */
  if (commit('behavior', draft => {
    draft.name = name;
    draft.root_token_id = rootTokenId;
    draft.timezone = timezone;
    draft.sticky = sticky;
    draft.root.error_fallback = fallback;
    draft.runtime = clone(runtime);
  }) === false) return error(t('cv.saveBlocked'));
  return { ok: true, changed: true };
}

function showError(form, message) {
  const container = form.closest('[data-ins-branch]') || form;
  const box = container.querySelector('[data-ins-error]');
  if (!box) return;
  box.textContent = String(message == null ? '' : message);
  box.hidden = false;
}

function fieldNameOf(element) {
  if (!element || !element.dataset) return '';
  return element.dataset.field || element.dataset.insField ||
    element.dataset.optField || element.dataset.modelField || '';
}

/* 成功提交后整段检查器会重绘：把焦点放回同名控件（没有同名控件时回到该分支
   第一个输入框），键盘用户不必 Tab 重找。 */
function restoreFocus(kind, fieldName) {
  const body = document.getElementById('cvInspectorBody');
  if (!body) return;
  const branch = body.querySelector('[data-ins-branch="' + kind + '"]') || body;
  const controls = Array.prototype.slice.call(
    branch.querySelectorAll('[data-field],[data-ins-field],[data-opt-field],[data-model-field]')
  ).filter(el => !el.disabled && el.getClientRects().length > 0);
  const match = fieldName ? controls.find(el => fieldNameOf(el) === fieldName) : null;
  const target = match || controls[0];
  if (target && typeof target.focus === 'function') target.focus({ preventScroll: true });
}

function onSubmit(event) {
  const form = event.target.closest('[data-ins-form]');
  if (!form) return;
  event.preventDefault();
  const kind = form.dataset.insForm;
  const fieldName = fieldNameOf(document.activeElement);
  const branch = currentBranch();
  const diff = branch ? applyDirtyState(branch) : { count: 0, tabs: new Set() };
  const result = kind === 'node' ? submitNode(form)
    : kind === 'edge' ? submitEdge(form)
      : submitGraph(form);
  if (!result.ok) { showError(form, result.message); return; }
  /* 每次「应用」都给可见反馈：隐藏页签的字段同样会被提交，跨页签时点明涉及
     哪些页签；单页签和「没有改动」也要提示，否则用户会以为按钮没生效。 */
  if (result.changed === false) {
    toastNow(t('cv.ins.noChanges'));
  } else if (diff.tabs.size > 1) {
    toastNow(tf('cv.ins.submittedTabs', {
      tabs: Array.from(diff.tabs).map(key => tabLabel(kind, key)).join(' / ')
    }));
  } else {
    toastNow(t('cv.ins.applied'));
  }
  restoreFocus(kind, fieldName);
}

/* ── 交互 ───────────────────────────────────────────────────────── */

function onClick(event) {
  const tab = event.target.closest('[data-ins-tab]');
  if (tab && tab.closest('#cvInspectorBody')) {
    activeTab = tab.dataset.insTab;
    const root = tab.closest('[data-ins-branch]');
    if (root) applyTabs(root, activeTab);
    return;
  }
  const toggle = event.target.closest('[data-opt-toggle]');
  if (toggle && toggle.closest('#cvInspectorBody') && !event.target.closest('[data-act]')) {
    const row = toggle.closest('[data-opt-row]');
    const body = row && row.querySelector('.rtc-opt-body');
    if (body) {
      body.hidden = !body.hidden;
      row.classList.toggle('is-open', !body.hidden);
    }
    return;
  }
  const action = event.target.closest('[data-act]');
  if (!action || !action.closest('#cvInspectorBody')) return;
  const name = action.dataset.act;
  const target = branchTarget(action);
  if (name === 'ins-revert') {
    /* 还原必须走装配层的重绘路径：app.js 的 renderInspector 会顺带把它的
       inspectorDirty 置回 false，否则「目录晚到」会被误判成用户正在编辑。 */
    if (deps && typeof deps.rerenderInspector === 'function') deps.rerenderInspector();
    else render(selectionOf());
    return;
  }
  if (name === 'ins-stale-refresh') {
    if (deps && typeof deps.rerenderInspector === 'function') deps.rerenderInspector();
    else render(selectionOf(), { force: true });
    return;
  }
  if (name === 'ins-select-edge') {
    const edgeId = action.dataset.edge;
    if (edgeId && deps && typeof deps.select === 'function') deps.select('edge', edgeId);
    return;
  }
  if (name === 'ins-copy-id') {
    copyText(target.id || '');
    return;
  }
  if (name === 'ins-delete-node') {
    if (target.kind === 'node' && target.id) requestDelete({ kind: 'node', id: target.id });
    return;
  }
  if (name === 'ins-delete-edge') {
    if (target.kind === 'edge' && target.id) requestDelete({ kind: 'edge', id: target.id });
    return;
  }
  if (name === 'ins-refresh-runtime') {
    /* 「从全局 JSON 刷新运行配置」（spec §6.3）：只重建画布声明的 provider/JEV/时段
       条目，模型条目原样保留（JSON 无模型目录）；目录缺少画布声明的资源（含条件
       节点引用的时段）时给出明确错误并保持草稿不变（不静默删除引用）。 */
    const tree = treeNow();
    const form = action.closest('[data-ins-form]');
    const fail = message => showError(form, message);
    if (!tree || !tree.runtime) { fail(t('cv.ins.errRuntimeMissing')); return; }
    let next = null;
    try {
      next = refreshRuntime(tree.runtime, catalogNow(), graphNow());
    } catch (error) {
      fail(String(error && error.message ? error.message : error));
      return;
    }
    const questions = ((graphNow() && graphNow().nodes) || [])
      .filter(item => item && item.type === 'question').length;
    if (questions && !next.jev) { fail(t('cv.ins.errJevRequired')); return; }
    if (stableStringify(next) === stableStringify(tree.runtime)) {
      toastNow(t('cv.ins.runtimeUnchanged'));
      return;
    }
    if (commit('behavior', draft => { draft.runtime = next; }) === false) {
      fail(t('cv.saveBlocked'));
      return;
    }
    toastNow(t('cv.ins.runtimeRefreshed'));
    return;
  }
  if (name === 'ins-slot-add') {
    const wrap = action.closest('[data-slot-wrap]');
    const picker = wrap && wrap.querySelector('[data-slot-picker]');
    if (!picker) return;
    picker.hidden = false;
    action.hidden = true;
    const select = picker.querySelector('[data-slot-source]');
    if (select) select.focus();
    return;
  }
  if (name === 'ins-slot-create') {
    const wrap = action.closest('[data-slot-wrap]');
    const select = wrap && wrap.querySelector('[data-slot-source]');
    const value = select ? String(select.value || '') : '';
    if (!value || target.kind !== 'node' || !target.id) return;
    let parts = null;
    try { parts = JSON.parse(value); } catch (error) { parts = null; }
    if (!Array.isArray(parts) || parts.length !== 2 || !parts[0] || !parts[1]) return;
    addEdge({
      source: parts[0],
      source_port: parts[1],
      target: target.id,
      target_port: action.dataset.slot
    });
    return;
  }
  if (name === 'ins-slot-remove') {
    const edgeId = action.dataset.edge;
    if (edgeId) requestDelete({ kind: 'edge', id: edgeId });
    return;
  }
  if (name === 'opt-add') {
    const rows = document.querySelector('#cvInspectorBody [data-opt-rows]');
    if (!rows) return;
    const used = new Set(Array.from(rows.querySelectorAll('[data-opt-row]')).map(row => row.dataset.optRow));
    let index = 1;
    while (used.has('opt' + index)) index += 1;
    const option = {
      key: 'opt' + index,
      label: tf('cv.ins.newOptionLabel', { n: index }),
      capability: t('cv.ins.newOptionCapability')
    };
    rows.insertAdjacentHTML('beforeend', optionRowHTML(option, ''));
    const added = rows.querySelector('[data-opt-row]:last-child');
    if (added) {
      added.dataset.optNew = '1';
      /* 新行默认展开并聚焦 key：否则用户看到一行空摘要不知道要改什么。 */
      const body = added.querySelector('.rtc-opt-body');
      if (body) { body.hidden = false; added.classList.add('is-open'); }
      const keyField = added.querySelector('[data-opt-field="key"]');
      if (keyField) keyField.focus();
    }
    return;
  }
  if (name === 'opt-delete') {
    const row = action.closest('[data-opt-row]');
    if (!row) return;
    if (!row.dataset.optOrig) {
      row.parentNode.removeChild(row);
      return;
    }
    const nodeId = target.kind === 'node' ? target.id : '';
    const key = row.dataset.optKey || row.dataset.optOrig;
    if (!nodeId || !key) return;
    requestDelete({ kind: 'option', nodeId: nodeId, key: key });
    return;
  }
  if (name === 'model-remove') {
    const row = action.closest('[data-model-row]');
    if (!row) return;
    const rows = row.parentNode;
    if (rows && rows.querySelectorAll('[data-model-row]').length <= 1) {
      showError(row.closest('[data-ins-form]') || row, t('cv.ins.errModels'));
      return;
    }
    row.parentNode.removeChild(row);
  }
}

/* 主 KEY 换绑：下拉选中即交给装配层（拉模型 → 确认清空 → 写回草稿）。末项是手工
   输入入口，由装配层打开令牌弹层；取消或失败时把下拉退回画布现值 —— 控件不能显示
   一个没写进草稿的令牌。 */
function applyRootSelection(select) {
  const bound = String(RTGraph.rootTokenIdOf(treeNow()) || '');
  const revert = () => { select.value = bound; };
  const pick = deps && typeof deps.pickRoot === 'function' ? deps.pickRoot : null;
  if (!pick) {
    toastNow(t('cv.ins.rootUnavailable'), 'warn');
    revert();
    return;
  }
  const form = select.closest('[data-ins-form]') || select;
  const fail = message => showError(form, String(message == null ? '' : message));
  let pending;
  try {
    pending = pick(String(select.value || ''));
  } catch (error) {
    revert();
    fail(error && error.message ? error.message : error);
    return;
  }
  Promise.resolve(pending).then(applied => {
    /* true = 已写回草稿（装配层已重绘）；false = 用户取消或拉取失败。 */
    if (applied !== true) revert();
  }).catch(error => {
    revert();
    fail(error && error.message ? error.message : error);
  });
}

function onChange(event) {
  const rootSelect = event.target.closest('[data-field="root"]');
  if (rootSelect) {
    applyRootSelection(rootSelect);
    return;
  }
  if (!REASONING_UI_ENABLED) return;
  const select = event.target.closest('[data-model-field="model"]');
  if (!select) return;
  const row = select.closest('[data-model-row]');
  if (!row) return;
  const reasoning = row.querySelector('[data-model-field="reasoning"]');
  if (!reasoning) return;
  const model = findModel(select.value);
  const info = reasoningOf(model);
  reasoning.innerHTML = reasoningOptionsHTML(model, info.default || '');
  /* 提示随所选模型即时更新：未声明推理档位的模型只能选「不指定」。 */
  const stale = row.querySelector('[data-reasoning-hint]');
  if (stale) stale.remove();
  const hint = reasoningHintHTML(select.value, '');
  if (hint) row.insertAdjacentHTML('beforeend', hint);
}

/* 页签键盘导航：左右方向键 / Home / End 在 tablist 内循环切换并跟随焦点。 */
function onKeydown(event) {
  const tab = event.target.closest('[data-ins-tab]');
  if (!tab || !tab.closest('#cvInspectorBody')) return;
  if (['ArrowLeft', 'ArrowRight', 'Home', 'End'].indexOf(event.key) < 0) return;
  const tabs = Array.from(tab.parentNode.querySelectorAll('[data-ins-tab]'));
  const index = tabs.indexOf(tab);
  if (index < 0) return;
  event.preventDefault();
  let next = index;
  if (event.key === 'ArrowLeft') next = (index - 1 + tabs.length) % tabs.length;
  else if (event.key === 'ArrowRight') next = (index + 1) % tabs.length;
  else if (event.key === 'Home') next = 0;
  else next = tabs.length - 1;
  activeTab = tabs[next].dataset.insTab;
  const root = tab.closest('[data-ins-branch]');
  if (root) applyTabs(root, activeTab);
  tabs[next].focus();
}

/* 当前渲染出来的分支。删除行之后 event.target 已脱离 DOM，不能再用
   closest('[data-ins-branch]') 定位，必须从检查器容器里取。 */
function currentBranch() {
  const body = document.getElementById('cvInspectorBody');
  return body ? body.querySelector('[data-ins-branch]') : null;
}

function onDirtyEvent(event) {
  const root = currentBranch();
  if (!root) return;
  const field = event && event.target && event.target.closest
    ? event.target.closest('[data-opt-field]') : null;
  const row = field ? field.closest('[data-opt-row]') : null;
  if (row) syncOptionHead(row);
  applyDirtyState(root);
}

/* opt-add / opt-delete / model-add / model-remove 直接改 DOM：点击处理之后
   再刷新一次未保存状态。 */
function onAfterClick() {
  const root = currentBranch();
  if (root) applyDirtyState(root);
}

function bind() {
  if (bound) return;
  const body = document.getElementById('cvInspectorBody');
  if (!body) return;
  bound = true;
  body.addEventListener('click', onClick);
  body.addEventListener('click', onAfterClick);
  body.addEventListener('submit', onSubmit);
  body.addEventListener('change', onChange);
  body.addEventListener('change', onDirtyEvent);
  body.addEventListener('input', onDirtyEvent);
  body.addEventListener('keydown', onKeydown);
}

/* Node 侧导入纯函数时没有 DOM：事件绑定只在浏览器执行。 */
if (typeof document !== 'undefined') bind();

/* 强制刷新在飞/结束时就地切换模型下拉的禁用态：检查器有未提交输入时 app 不会
   整张重绘，这里保证 select 不会卡在 disabled。 */
export function setModelRefreshPending(pending) {
  const on = !!pending;
  const body = document.getElementById('cvInspectorBody');
  if (!body) return;
  body.querySelectorAll('[data-model-field="model"]').forEach(select => {
    select.disabled = on;
  });
  body.querySelectorAll('[data-model-refreshing]').forEach(node => node.remove());
  if (!on) return;
  body.querySelectorAll('[data-model-row]').forEach(row => {
    if (row.querySelector('[data-model-refreshing]')) return;
    row.insertAdjacentHTML('beforeend',
      '<div class="rtc-model-hint" data-model-refreshing>' +
      esc(t('cv.ins.modelRefreshing')) + '</div>');
  });
}

export { render, applyNodeValues, isTimeZone, hasUnsavedChanges };
