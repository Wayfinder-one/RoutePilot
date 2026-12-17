/* RTApp · 决策组画布页装配（规格 §6.1–§6.3 / §6.10–§6.12）
   ------------------------------------------------------------------
   本文件只做 DOM 装配、事件绑定与渲染：
     · DraftStore 持有草稿、保存基线与撤销历史；
     · RoutingController 持有保存/启停/切换/导入导出的 API 编排与唯一 saving；
     · canvas / cards / inspector / condpop / tryrun 各自成模块，通过
       configure*() 接收 store 与显式函数依赖（不使用 window 桥接）。
   所有编辑仍走一次 store.change(kind, mutate) = 一个历史项。
   ------------------------------------------------------------------ */
import './i18n-extra.js';
import '../nav.js';
import { api, apiErrText } from '../api.js';
import { LANG, onLangChange, t, tf } from '../i18n.js';
import * as RTGraph from './graph.js';
import {
  NODE_LIBRARY_GROUPS,
  NODE_LIBRARY_ITEMS,
  createLibraryNode,
  libraryItem,
} from './node-library.js';
import { runtimeBehaviorView } from './runtime-schema.js';
import { DraftStore } from './draft.js';
import { RoutingController } from './controller.js';
import { REASONING_UI_ENABLED } from './features.js';
import { embedRuntimeModel } from './runtime.js';
import { escape as esc, nodeName, render as renderCards } from './cards.js';
import { create as createCanvas } from './canvas.js';
import {
  configureCondPop,
  close as closeCondPop,
  conditionText,
  isOpen as isCondPopOpen,
  open as openCondPop,
  refresh as refreshCondPop,
} from './condpop.js';
import {
  configureInspector,
  hasUnsavedChanges as inspectorHasUnsaved,
  render as renderInspectorBranch,
  setModelRefreshPending
} from './inspector.js';
import { initHelp } from './help.js';
import {
  driftedModels,
  inspectorModels as buildInspectorModels,
  runtimeModels as buildRuntimeModels,
  selectableModels as buildSelectableModels,
  tokenCatalogOptions as buildTokenCatalogOptions,
  tokenFactoryProvider,
} from './model-catalog.js';
import {
  applyRootToken,
  countClearedModels,
  fetchTokenModels,
  fetchTokens,
  rootModelSource,
  rootPickerMode,
} from '../token-factory.js';
import { MANUAL_ROOT_OPTION } from '../token-picker.js';
import { rebuild } from './replay.js';
import {
  apply as applyTryRun,
  configureTryRun,
  current as currentReplay,
  init as initTryRun,
  refresh as refreshTryRun,
  reset as resetTryRun,
  showReplayFacts
} from './tryrun.js';

const $ = (sel, scope) => (scope || document).querySelector(sel);
/* 决策回放：URL 带 ?request=<id> 时进入只读回放，不装配任何编辑入口。 */
const REPLAY_REQUEST = new URLSearchParams(window.location.search).get('request') || '';
/* 决策管理列表用 routing.html?tree=<id> 打开指定组；?request= 只读回放优先级最高，
   两种参数同时出现时只进入回放，不打开可编辑画布。 */
const TREE_PARAM = new URLSearchParams(window.location.search).get('tree') || '';
const isLogReplay = () => REPLAY_REQUEST !== '';
const clone = value => JSON.parse(JSON.stringify(value));
const icon = (name, cls) =>
  '<svg class="rtc-ic' + (cls ? ' ' + cls : '') + '" aria-hidden="true"><use href="#ri-' + name + '"/></svg>';

/* ── 节点目录（节点库注册表 + 快速创建共用） ──────────────────────
   分组顺序、图标、文案与节点工厂全部来自 node-library.js：新增节点种类或
   请求事实只改注册表，装配层不再维护第二份目录和 per-kind 分支。
   快速创建只认显式的 quick 元数据，不再按 kind 前缀/名字过滤。 */
const QUICK_KINDS = NODE_LIBRARY_ITEMS.filter(item => item.quick);

function catalogItem(kind) {
  return libraryItem(kind);
}

function kindLabel(kind) {
  const item = catalogItem(kind);
  return item ? t(item.labelKey) : kind;
}

/* ── 目录：只读 JSON 目录（/admin/providers、/admin/jev、/admin/time-periods）
   与当前树内嵌运行快照 ──────────────────────────────────────────────────
   严格自包含画布的编辑语义：
     · 检查器「模型」下拉来自画布绑定的主 KEY（token-factory 的 `/v1/models`）
       与画布内嵌模型（选择 target 模型时把 token 模型投影补进画布快照；同 ID
       已存在时不覆盖，目录差异只作为 /admin/try 的检查提示）；
     · 「JEV」下拉来自只读 JEV 目录（应用时原子替换 runtime.jev/jev_window）；
     · 时段复选框以画布 runtime.time_periods 为准 —— 画布引用未声明的时段会被
       服务端拒绝，所以不能拿全局时段目录当选项源。
   目录在 boot 时并行加载（app.catalog），新画布创建前必须 await。 */
function currentRuntime() {
  if (!store.tree) return null;
  return runtimeBehaviorView(store.tree);
}

/* 纯函数模块的输入由组合根提供：runtime 取当前画布快照，catalog 取 app.catalog。 */
const runtimeModels = () => buildRuntimeModels(currentRuntime());
const inspectorModels = () => buildInspectorModels(currentRuntime(), app.catalog);

function boundRootTokenId() {
  const tree = store.tree;
  if (!tree) return 0;
  return RTGraph.rootTokenIdOf(tree);
}

/* 时段选项只认画布运行快照：引用未声明时段会被服务端校验拒绝。 */
function effectivePeriods() {
  const runtime = currentRuntime();
  if (!runtime) return [];
  return (Array.isArray(runtime.time_periods) ? runtime.time_periods : [])
    .map(period => (period && period.name) || '')
    .filter(Boolean);
}

/* 新建 target 的默认模型：优先画布快照里已有的模型（不改快照即可执行），
   否则用检查器下拉（主 KEY 模型或内嵌模型）的第一个（由调用方在同一次 change
   里补进快照）。 */
function defaultModelId() {
  const runtimeModelsList = runtimeModels() || [];
  if (runtimeModelsList.length) return runtimeModelsList[0].id;
  const models = inspectorModels();
  return models.length ? models[0].id : '';
}

function reasoningFor(modelId) {
  const runtimeModel = (runtimeModels() || []).find(item => item && item.id === modelId);
  const model = runtimeModel || inspectorModels().find(item => item && item.id === modelId);
  if (!model) return null;
  const reasoning = model.reasoning ||
    (model.profile && typeof model.profile === 'object' ? model.profile.reasoning : null);
  if (!reasoning || reasoning.declared === false || reasoning.supported === false) return null;
  return reasoning.default || null;
}

/* 把 target 引用的模型及其 provider 的非密钥目录信息补进画布快照。
   token 模型选项优先（materializeTokenModel 物化）；快照里已有的同 ID 模型
   保持不变（addRuntimeModel 不覆盖），目录漂移只做检查提示。 */
function targetModelIds(node) {
  if (!node || node.type !== 'target' || !Array.isArray(node.models)) return [];
  return node.models.map(item => item && item.model).filter(Boolean);
}

function embedRuntimeModels(tree, modelIds) {
  if (!tree || !tree.runtime || !modelIds || !modelIds.length) return;
  modelIds.forEach(id => {
    try {
      tree.runtime = embedRuntimeModel(tree.runtime, id, app.catalog);
    } catch (error) {
      /* 目录缺 provider 时保持快照不变：检查器提交路径会给出可操作错误。 */
    }
  });
}

function nextPriority(graph) {
  let priority = 1;
  (graph.nodes || []).forEach(node => {
    if (node.type === 'target' && Number.isInteger(node.priority) && node.priority >= priority) {
      priority = node.priority + 1;
    }
  });
  return priority;
}

function uniqueNodeId(prefix, graph, forced) {
  if (forced) return forced;
  let index = 1;
  while ((graph.nodes || []).some(node => node.id === prefix + '-' + index)) index += 1;
  return prefix + '-' + index;
}

/* 装配层只负责 context：唯一 id、画布坐标、当前语言下的默认值，以及
   target 专属的模型 / 推理档位 / priority。节点形状由注册表工厂决定，
   未注册的 kind 返回 null（快速创建探测与拖入入口都靠它判否）。
   target 专属默认值只在 kind === 'target' 时计算：空模型目录下这也是
   defaultModelId() 唯一一次被调用，其它节点不会白算一遍模型目录。 */
function makeNode(kind, position, graph, forcedId) {
  const item = libraryItem(kind);
  if (!item) return null;
  const point = {
    x: Math.max(0, Math.round(position && position.x ? position.x : 40)),
    y: Math.max(0, Math.round(position && position.y ? position.y : 40))
  };
  const context = {
    id: uniqueNodeId(item.idPrefix || kind, graph, forcedId),
    position: point,
    firstPeriod: effectivePeriods()[0] || 'peak',
    defaults: {
      questionChoice: t('cv.default.questionChoice'),
      optionA: t('cv.default.optionA'), optionB: t('cv.default.optionB'),
      capabilityA: t('cv.default.capabilityA'), capabilityB: t('cv.default.capabilityB'),
      questionNoul: t('cv.default.questionNoul'),
      questionScore: t('cv.default.questionScore'), keyword: t('cv.default.keyword')
    }
  };
  if (kind === 'target') {
    const model = defaultModelId();
    context.defaultModel = model;
    context.reasoning = REASONING_UI_ENABLED ? reasoningFor(model) : null;
    context.priority = nextPriority(graph);
  }
  return createLibraryNode(kind, context);
}

/* ── 草稿 Store / 视图状态 ─────────────────────────────────────── */
const store = new DraftStore();

let stage = null;
let world = null;
let nodesLayer = null;
let svg = null;
let libDrag = null;
let ghost = null;
let toastSeq = 0;
/* 检查器里有未提交输入：焦点仍在表单控件内，或本次渲染后发生过 input/change。 */
let inspectorDirty = false;
/* 保存/启用被 422 驳回后，画布上的红色标注要闪一次再常驻。 */
let issueFlashPending = false;
/* 共享的「丢弃草稿」确认框；null = 未打开。 */
let confirmState = null;

/* 装配层暴露给模块与测试观察的只读视图；没有 window 全局。 */
const app = {
  kit: null,
  /* 只读目录（/admin/providers、/admin/jev、/admin/time-periods）+ 主 KEY 模型
     目录。catalogReady 是 boot 里创建的 Promise：新画布创建前必须 await。 */
  catalog: {
    providers: [], services: [], periods: [],
    /* token 模型物化选项（refreshTokenModels 产出；空数组=尚未拉取）。 */
    modelOptions: []
  },
  catalogReady: null,
  models: [],
  periods: [],
  issues: [],
  issueRows: [],
  selection: { kind: null, id: null },
  quick: null,
  viewport: { k: 1, tx: 0, ty: 0 },
  booted: false,
  lastToast: '',
  palCollapsed: false,
  inspCollapsed: false,
  palSearch: '',
  mini: null,
  controller: null,
  get tree() { return store.tree; },
  get graph() { return store.graph; },
  get treeId() { return app.controller ? app.controller.treeId : ''; },
  get trees() { return app.controller ? app.controller.trees : []; },
  get saved() { return store.saved; },
  get tryRunning() { return store.tryRunning; },
  get saving() { return store.saving; },
  get changeKind() { return store.dirtyKind; },
  get replay() { return currentReplay(); },
  kind() { return store.dirtyKind; },
  change: (kind, mutate) => change(kind, mutate),
  render: () => renderAll(),
  toast: (message, tone) => toast(message, tone),
  collapsePanels: () => collapsePanels(),
  updateToolbar: () => updateToolbar(),
  locateIssue: issue => locateIssue(issue),
  requestDelete: selection => requestDelete(selection),
  selectTree: id => app.controller.selectTree(id),
  loadTree: (raw, saved) => app.controller.loadTree(raw, saved),
};

const hooks = {
  toast: (message, tone) => toast(message, tone),
  askDiscard: (reason, copy) => askDiscard(reason, copy),
  render: () => renderAll(),
  renderIssues: () => renderIssues(),
  revealIssues: () => revealIssues(),
  refreshDirty: () => refreshDirty(),
  syncSaving: () => updateToolbar(),
  setIssues: issues => { app.issues = issues; },
  isInspectorEditing: () => inspectorEditing(),
  fitAfterReplace: () => fitAfterReplace(),
  renderTreeSelect: () => renderTreeSelect(),
  getCatalog: () => app.catalog,
  change: (kind, mutate) => app.change(kind, mutate),
};

const controller = new RoutingController({ store, hooks });
app.controller = controller;

/* ── 草稿订阅：Store 是唯一写入路径，装配层只负责重绘 ─────────── */
function refreshIssues() {
  app.issues = store.tree ? RTGraph.validate(store.tree.root) : [];
}

function handleStoreEvent(event) {
  if (event.type === 'saved') {
    refreshDirty();
    updateToolbar();
    renderSavedAt();
    renderDescription();
    return;
  }
  if (event.type === 'load') {
    app.quick = null;
    if (app.kit) app.kit.attachGraph(store.graph);
    resetTryRun();
    refreshIssues();
    renderAll();
    refreshDirty();
    /* 换了一张画布：模型下拉跟着新的主 KEY 换来源（目录就绪后才会发请求）。 */
    syncTokenModelsWithTree();
    /* 卡片渲染完成后才能测量尺寸：和旧 loadTree 一样在下一帧 fit。 */
    requestAnimationFrame(() => {
      if (!store.tree || !app.kit) return;
      app.kit.fit();
      renderMinimap();
    });
    return;
  }
  if (event.type === 'undo' || event.type === 'redo') {
    if (app.kit) app.kit.attachGraph(store.graph);
    refreshIssues();
    dropReplay();
    renderAll();
    refreshDirty();
    /* 撤销/重做可能撤回主 KEY 绑定：模型来源同步回草稿里的 root。 */
    syncTokenModelsWithTree();
    toast(event.type === 'undo' ? t('cv.toastUndo') : t('cv.toastRedo'));
    return;
  }
  refreshIssues();
  dropReplay();
  renderAll();
  refreshDirty();
  /* 导入/普通编辑可能改写主 KEY 绑定。 */
  syncTokenModelsWithTree();
}

store.subscribe(handleStoreEvent);

function inspectorEditing() {
  if (inspectorDirty) return true;
  const body = document.getElementById('cvInspectorBody');
  const active = document.activeElement;
  return !!(body && active && body.contains(active) &&
    /^(INPUT|TEXTAREA|SELECT)$/.test(active.tagName || ''));
}

function bindInspectorEditState() {
  const body = document.getElementById('cvInspectorBody');
  if (!body || body.dataset.editBound === '1') return;
  body.dataset.editBound = '1';
  const mark = () => { inspectorDirty = true; };
  body.addEventListener('input', mark);
  body.addEventListener('change', mark);
}

/* ── 渲染：节点库 ─────────────────────────────────────────────── */
function renderPalette() {
  const body = $('#cvPalBody');
  const palette = $('#cvPalette');
  if (!body || !palette) return;
  const keyword = app.palSearch.trim().toLowerCase();
  const search = $('#cvPalSearch');
  if (search) search.placeholder = t('cv.paletteSearch');
  const html = NODE_LIBRARY_GROUPS.map(group => {
    const items = group.items.filter(item => {
      if (!keyword) return true;
      return (t(group.labelKey) + ' ' + t(item.labelKey) + ' ' + t(item.descKey)).toLowerCase().indexOf(keyword) >= 0;
    });
    if (!items.length) return '';
    return '<div class="rtc-pgroup" data-group="' + esc(group.id) + '">' +
      '<div class="rtc-pg-h"><span class="rtc-pg-dot rtc-tone--' + esc(group.tone) + '"></span>' +
      esc(t(group.labelKey)) + '</div>' +
      items.map(item =>
        '<button type="button" class="rtc-pitem" draggable="false" data-lib-kind="' + esc(item.kind) + '"' +
        ' data-lib-group="' + esc(group.id) + '">' +
        '<span class="rtc-pico rtc-tone--' + esc(group.tone) + '">' + icon(item.icon) + '</span>' +
        '<span class="rtc-pitem-l"><span class="rtc-pnm">' + esc(t(item.labelKey)) + '</span>' +
        '<span class="rtc-pdesc">' + esc(t(item.descKey)) + '</span></span></button>').join('') +
      '</div>';
  }).join('');
  body.innerHTML = html || '<div class="rtc-pal-empty">' + esc(t('cv.paletteEmpty')) + '</div>';
  palette.classList.toggle('is-collapsed', app.palCollapsed);
  const mini = $('#cvPalMini');
  if (mini) {
    mini.innerHTML = NODE_LIBRARY_GROUPS.map(group =>
      '<button type="button" data-pal-group="' + esc(group.id) + '" title="' + esc(t(group.labelKey)) + '">' +
      icon(group.items[0].icon) + '</button>').join('');
  }
  body.scrollTop = 0;
}

/* ── 渲染：检查器（三分支由 inspector.js 生成） ──────────────── */
function renderInspector(force) {
  /* 决策回放只读：检查器不生成表单，避免出现任何可提交的编辑控件。 */
  if (isLogReplay()) {
    const body = document.getElementById('cvInspectorBody');
    if (body) body.innerHTML = '';
    inspectorDirty = false;
    return;
  }
  const selection = app.kit ? app.kit.getSelection() : app.selection;
  const rendered = renderInspectorBranch(selection, { force: !!force });
  /* 新 DOM 里没有未提交输入；只有下一次 input/change 才会重新置脏。
     rendered === false 表示检查器为保住未提交输入跳过了重绘，脏标记必须留着。 */
  if (rendered !== false) inspectorDirty = false;
}

/* ── 渲染：校验条 ─────────────────────────────────────────────── */
function issueCounts() {
  const issues = app.issues || [];
  return {
    hard: issues.filter(issue => issue.level !== 'hint'),
    hints: issues.filter(issue => issue.level === 'hint')
  };
}

function renderIssues() {
  const counts = issueCounts();
  const text = tf('cv.issuesCount', { errors: counts.hard.length, hints: counts.hints.length });
  const label = $('#cvIssueText');
  if (label) label.textContent = text;
  const button = $('#cvIssuesBtn');
  if (button) {
    button.classList.toggle('bad', counts.hard.length > 0);
    button.classList.toggle('warn', counts.hard.length === 0 && counts.hints.length > 0);
    button.setAttribute('aria-expanded', String(!$('#cvIssues').hidden));
  }
  const panel = $('#cvIssues');
  if (!panel) return;
  const rows = counts.hard.concat(counts.hints);
  /* 校验条点击按行号取回原始 Issue（服务端 422 与本地 validate 共用同一份定位规则）。 */
  app.issueRows = rows;
  /* 画布上的红色标注和校验条同一份数据：面板收起时标记仍然保留。 */
  paintIssueTargets(rows, { flash: issueFlashPending });
  issueFlashPending = false;
  if (panel.hidden) { panel.innerHTML = ''; return; }
  const lang = (typeof LANG === 'string' && LANG === 'en') ? 'en' : 'zh';
  panel.innerHTML = rows.map((issue, index) => {
    const title = (lang === 'en' && issue.en)
      ? issue.en
      : (issue.zh || issue.msg || issue.en || issue.code || '');
    const target = issueTarget(issue);
    const attrs = target
      ? (target.kind === 'graph'
        ? ' data-issue-graph="1"'
        : target.kind === 'edge'
          ? ' data-issue-edge="' + esc(target.id) + '"'
          : ' data-issue-node="' + esc(target.id) + '"') + ' data-issue-idx="' + index + '"'
      : '';
    return '<div class="rtc-issue ' + (issue.level === 'hint' ? 'is-hint' : 'is-hard') + '">' +
      '<span class="rtc-idot"></span><span class="rtc-issue-text">' + esc(title) + '</span>' +
      (attrs ? '<button type="button" class="rtc-issue-locate" data-locate="1"' + attrs + '>' +
        esc(t('cv.issueLocate')) + '</button>' : '') +
      '</div>';
  }).join('') || '<div class="rtc-issue is-ok">' + esc(t('cv.issueNone')) + '</div>';
}

/* ── 校验定位：edge_id + port → node_id → 图设置（§5.1 / §6.10） ── */
/* 这些码的修复入口在检查器「图设置」，即使服务端顺手带了 node_id（如兜底指向）也不选节点。 */
const GRAPH_LEVEL_CODES = {
  invalid_timezone: true,
  fallback_missing: true,
  graph_parse_error: true,
  limit_exceeded: true,
  decision_service_unavailable: true,
  start_count: true
};

function issueTarget(issue) {
  if (!issue || issue.level === 'hint') return null;
  if (issue.edge_id) return { kind: 'edge', id: String(issue.edge_id), port: String(issue.port || '') };
  if (!GRAPH_LEVEL_CODES[issue.code] && issue.node_id) return { kind: 'node', id: String(issue.node_id) };
  return { kind: 'graph' };
}

function focusInspector() {
  const inspector = $('#cvInspector');
  if (!inspector) return;
  inspector.classList.add('is-focus');
  setTimeout(() => inspector.classList.remove('is-focus'), 900);
}

/* 试算运行前自动收起节点库与检查器；结束后保持收起，用户可手动展开（§0-10）。 */
function applyInspectorCollapsed() {
  const inspector = $('#cvInspector');
  if (!inspector) return;
  inspector.classList.toggle('is-collapsed', !!app.inspCollapsed);
  const toggle = $('#cvInspToggle');
  if (toggle) toggle.setAttribute('aria-expanded', String(!app.inspCollapsed));
}

function collapsePanels() {
  app.palCollapsed = true;
  renderPalette();
  const search = $('#cvPalSearch');
  if (search) search.disabled = true;
  app.inspCollapsed = true;
  applyInspectorCollapsed();
}

function locateIssue(issue) {
  const target = issueTarget(issue);
  if (!target) return false;
  if (target.kind === 'edge') {
    const edge = ((store.graph && store.graph.edges) || []).find(item => item && item.id === target.id);
    if (!edge) return false;
    app.kit.focusEdge(target.id);
    openCondPop(target.id);
    return true;
  }
  if (target.kind === 'node') {
    if (!RTGraph.findNode(store.graph, target.id)) return false;
    app.kit.focusNode(target.id);
    return true;
  }
  /* 图级定位要聚焦检查器图设置：先关掉可能还开着的输入槽条件浮层，
     否则浮层会盖住检查器。 */
  if (isCondPopOpen()) closeCondPop();
  /* 试算/收起会把检查器折叠起来：图级定位必须重新展开，否则焦点落在
     一个不可见的「图设置」上，用户看不到修复入口。 */
  app.inspCollapsed = false;
  applyInspectorCollapsed();
  app.kit.clearSelection();
  focusInspector();
  return true;
}

function revealIssues() {
  const panel = $('#cvIssues');
  if (!panel) return;
  panel.hidden = false;
  issueFlashPending = true;
  renderIssues();
  const button = $('#cvIssuesBtn');
  if (button) button.setAttribute('aria-expanded', 'true');
}

/* ── 校验命中：把 issue 目标涂成红色（节点 / 边 / 槽位） ───────── */
function cssEscape(value) {
  if (typeof CSS !== 'undefined' && CSS.escape) return CSS.escape(String(value));
  return String(value).replace(/["\\]/g, '\\$&');
}

function clearIssueTargets() {
  const marked = document.querySelectorAll('.is-issue-target');
  for (let index = 0; index < marked.length; index += 1) {
    marked[index].classList.remove('is-issue-target', 'is-issue-flash');
  }
}

function issueTargetElements(target) {
  const elements = [];
  if (!target) return elements;
  if (target.kind === 'node') {
    const node = document.querySelector('#cvNodes [data-node-id="' + cssEscape(target.id) + '"]');
    if (node) elements.push(node);
    return elements;
  }
  if (target.kind !== 'edge') return elements;
  const path = app.kit && app.kit.edgeEl ? app.kit.edgeEl(target.id) : null;
  if (path) elements.push(path);
  const edge = ((store.graph && store.graph.edges) || []).find(item => item && item.id === target.id);
  if (!edge) return elements;
  const node = document.querySelector('#cvNodes [data-node-id="' + cssEscape(edge.target) + '"]');
  const slot = node && node.querySelector('.rtc-slot[data-slot="' + cssEscape(edge.target_port) + '"]');
  if (slot) elements.push(slot);
  return elements;
}

function paintIssueTargets(rows, options) {
  if (!app.kit) return;
  clearIssueTargets();
  const flash = !!(options && options.flash);
  (rows || []).forEach(issue => {
    const target = issueTarget(issue);
    if (!target) return;
    issueTargetElements(target).forEach(el => {
      el.classList.add('is-issue-target');
      if (!flash) return;
      el.classList.add('is-issue-flash');
      setTimeout(() => el.classList.remove('is-issue-flash'), 2200);
    });
  });
}

/* ── 渲染：小地图（只读 graph positions/viewport，不写 dirty） ── */
const MINI_W = 168;
const MINI_H = 104;
const MINI_PAD = 8;

function nodeBoxSize(node) {
  const el = app.kit ? app.kit.nodeEl(node.id) : null;
  return {
    w: el ? el.offsetWidth : 220,
    h: el ? el.offsetHeight : 100
  };
}

function renderMinimap() {
  const svgEl = $('#cvMinimapSvg');
  if (!svgEl) return;
  const graph = store.graph;
  if (!graph || !graph.nodes || !graph.nodes.length) {
    svgEl.innerHTML = '';
    app.mini = null;
    return;
  }
  let minX = Infinity;
  let minY = Infinity;
  let maxX = -Infinity;
  let maxY = -Infinity;
  graph.nodes.forEach(node => {
    const size = nodeBoxSize(node);
    minX = Math.min(minX, node.position.x);
    minY = Math.min(minY, node.position.y);
    maxX = Math.max(maxX, node.position.x + size.w);
    maxY = Math.max(maxY, node.position.y + size.h);
  });
  const width = Math.max(1, maxX - minX);
  const height = Math.max(1, maxY - minY);
  const scale = Math.min((MINI_W - MINI_PAD * 2) / width, (MINI_H - MINI_PAD * 2) / height);
  const ox = MINI_PAD + ((MINI_W - MINI_PAD * 2) - width * scale) / 2;
  const oy = MINI_PAD + ((MINI_H - MINI_PAD * 2) - height * scale) / 2;
  app.mini = { scale: scale, ox: ox, oy: oy, minX: minX, minY: minY };
  const mapX = x => ox + (x - minX) * scale;
  const mapY = y => oy + (y - minY) * scale;

  let html = graph.nodes.map(node => {
    const size = nodeBoxSize(node);
    return '<rect class="rtc-mini-node" data-type="' + esc(node.type) + '" x="' + mapX(node.position.x).toFixed(1) +
      '" y="' + mapY(node.position.y).toFixed(1) + '" width="' + Math.max(3, size.w * scale).toFixed(1) +
      '" height="' + Math.max(2, size.h * scale).toFixed(1) + '" rx="1.5"></rect>';
  }).join('');

  if (app.kit && stage) {
    const rect = stage.getBoundingClientRect();
    const a = app.kit.screenToWorld(rect.left, rect.top);
    const b = app.kit.screenToWorld(rect.right, rect.bottom);
    const x = mapX(Math.max(a.x, minX));
    const y = mapY(Math.max(a.y, minY));
    const w = Math.max(2, (Math.min(b.x, maxX) - Math.max(a.x, minX)) * scale);
    const h = Math.max(2, (Math.min(b.y, maxY) - Math.max(a.y, minY)) * scale);
    html += '<rect class="rtc-mini-view" x="' + x.toFixed(1) + '" y="' + y.toFixed(1) +
      '" width="' + w.toFixed(1) + '" height="' + h.toFixed(1) + '" rx="2"></rect>';
  }
  svgEl.innerHTML = html;
}

function onMinimapClick(event) {
  if (!app.mini) return;
  const rect = $('#cvMinimapSvg').getBoundingClientRect();
  const px = event.clientX - rect.left;
  const py = event.clientY - rect.top;
  const worldX = app.mini.minX + (px - app.mini.ox) / app.mini.scale;
  const worldY = app.mini.minY + (py - app.mini.oy) / app.mini.scale;
  let best = null;
  let bestDistance = Infinity;
  store.graph.nodes.forEach(node => {
    const size = nodeBoxSize(node);
    const dx = node.position.x + size.w / 2 - worldX;
    const dy = node.position.y + size.h / 2 - worldY;
    const distance = dx * dx + dy * dy;
    if (distance < bestDistance) { bestDistance = distance; best = node; }
  });
  if (best) app.kit.focusNode(best.id, { scale: app.viewport.k });
}

/* ── 渲染：全部 ───────────────────────────────────────────────── */
function renderAll() {
  if (!store.tree || !app.kit) return;
  app.kit.attachGraph(store.graph);
  renderCards(store.graph, nodesLayer);
  app.kit.sync();
  renderIssues();
  renderInspector();
  renderMinimap();
  updateToolbar();
  renderModelNotice();
  renderSavedAt();
  renderDescription();
  if (isCondPopOpen()) refreshCondPop();
  /* 语言切换/重绘后重新点亮回放；apply 只读 trace，不重新求值。 */
  if (currentReplay()) applyTryRun(currentReplay());
}

/* ── 主 KEY 模型状态 / 已保存时间 / 决策组描述 ──────────────────
   · 主 KEY 模型拉取失败必须可见：顶部提示列出失败令牌，画布保持可用；
   · 已保存时间来自服务端 updated_at（新草稿显示「未保存」）；
   · 描述是可选非行为元数据：从 tree.description 读、随 PUT 提交。 */
function renderModelNotice() {
  const host = $('#cvModelNotice');
  if (!host) return;
  const catalog = app.catalog || {};
  const hide = () => {
    host.hidden = true;
    host.innerHTML = '';
    delete host.dataset.failures;
  };
  if (isLogReplay()) {
    hide();
    return;
  }
  const show = (tone, titleHtml, bodyHtml) => {
    host.hidden = false;
    host.dataset.failures = tone;
    host.innerHTML = icon('alert', 'rtc-modelnotice-ic') +
      '<span class="rtc-modelnotice-t">' + titleHtml + '</span>' +
      (bodyHtml ? '<span class="rtc-modelnotice-list">' + bodyHtml + '</span>' : '');
  };
  /* 主 KEY 模型拉取失败优先展示：模型来源就是绑定的主 KEY。 */
  const tokenFailures = catalog.tokenFailures || [];
  if (tokenFailures.length) {
    show('token', esc(t(catalog.tokenFailuresStale
      ? 'cv.modelNotice.refreshFailed' : 'cv.modelNotice.tokenTitle')),
      tokenFailures.map(item => '<span class="rtc-modelnotice-item">' +
        esc('#' + (item.token_id == null ? '?' : item.token_id) + ' ' +
          String(item.code || '') + ' ' + String(item.message || '')) + '</span>').join(''));
    return;
  }
  /* 未配置 token-factory：启用允许但模型校验被跳过（spec §7.2/§8.1）。 */
  if (catalog.tokenFactoryConfigured === false) {
    show('skipped', esc(t('cv.root.skipBanner')), '');
    return;
  }
  /* 权限漂移：画布内嵌但不在主 KEY 可用列表里的模型（只提示，不阻断编辑）。 */
  const rootTokenId = boundRootTokenId();
  if (rootTokenId) {
    const drift = driftedModels(store.tree, catalog.tokenUnion || []);
    if (drift.length) {
      show('drift', esc(tf('cv.root.driftBanner', {
        count: drift.length, id: rootTokenId, models: drift.join(', ')
      })), '');
      return;
    }
  }
  /* 没有 token 失败、未配置或漂移：没有任何模型状态要展示。 */
  hide();
}

function savedAtText() {
  const saved = store.saved;
  const updated = saved && saved.updated_at ? String(saved.updated_at) : '';
  if (!updated) return t('cv.notSaved');
  const date = new Date(updated);
  if (Number.isNaN(date.getTime())) return tf('cv.savedAt', { time: updated });
  const pad = number => (number < 10 ? '0' : '') + number;
  const time = pad(date.getHours()) + ':' + pad(date.getMinutes());
  const today = new Date();
  const sameDay = date.getFullYear() === today.getFullYear() &&
    date.getMonth() === today.getMonth() && date.getDate() === today.getDate();
  const day = sameDay ? '' : (date.getFullYear() + '-' + pad(date.getMonth() + 1) + '-' +
    pad(date.getDate()) + ' ');
  return tf('cv.savedAt', { time: day + time });
}

function renderSavedAt() {
  const host = $('#cvSavedAt');
  if (!host) return;
  if (isLogReplay()) {
    host.hidden = true;
    return;
  }
  host.hidden = false;
  host.dataset.state = store.saved && store.saved.updated_at ? 'saved' : 'draft';
  host.textContent = savedAtText();
}

function renderDescription() {
  const input = $('#cvDescription');
  if (!input) return;
  if (isLogReplay()) {
    input.hidden = true;
    return;
  }
  input.hidden = false;
  input.placeholder = t('cv.descriptionPlaceholder');
  input.setAttribute('aria-label', t('cv.descriptionAria'));
  /* 用户正在输入时不覆盖：切组/保存/语言切换后的重绘不能打断编辑。 */
  if (document.activeElement === input) return;
  input.value = store.tree && typeof store.tree.description === 'string'
    ? store.tree.description : '';
}

/* ?tree=<id> 与当前决策组保持同步：只同步「已落盘的决策组」，新草稿的本地
   UUID 不会出现在地址栏里；回放页（?request=）不改写 URL。 */
function syncTreeParam() {
  if (isLogReplay()) return;
  const id = controller && controller.treeId ? String(controller.treeId) : '';
  const known = !!(id && (controller.trees || []).some(tree => tree && tree.id === id));
  const keep = known && store.saved ? id : '';
  try {
    const url = new URL(window.location.href);
    if (keep) url.searchParams.set('tree', keep);
    else url.searchParams.delete('tree');
    const next = url.pathname + (url.search || '') + url.hash;
    const current = window.location.pathname + window.location.search + window.location.hash;
    if (next !== current) {
      window.history.replaceState(window.history.state, '', next);
    }
  } catch (error) {
    /* 某些内嵌/沙箱环境不允许 history：?tree 只是导航提示，失败不影响画布。 */
  }
}

function bindDescription() {
  const input = $('#cvDescription');
  if (!input) return;
  const commit = () => {
    if (!app.booted || !store.tree || isLogReplay() || store.saving || store.tryRunning) return;
    const value = String(input.value || '');
    const current = typeof store.tree.description === 'string' ? store.tree.description : '';
    if (value === current) return;
    /* 一次提交 = 一个历史项（输入过程不逐键写草稿，撤销可整体回退）。 */
    change('display', tree => { tree.description = value; });
    refreshDirty();
    renderSavedAt();
  };
  input.addEventListener('change', commit);
  input.addEventListener('blur', commit);
}

function updateToolbar() {
  const undo = $('#cvUndo');
  const redo = $('#cvRedo');
  const busy = !!store.tryRunning || !!store.saving;
  if (undo) {
    undo.disabled = busy || !store.canUndo;
    undo.title = t('cv.undoTitle');
  }
  if (redo) {
    redo.disabled = busy || !store.canRedo;
    redo.title = t('cv.redoTitle');
  }
  ['cvAutoLayout', 'cvSave', 'cvEnable', 'cvNewTree', 'cvImport', 'cvExport', 'cvTryBtn',
    'cvDisable', 'cvDefault']
    .forEach(id => {
      const button = document.getElementById(id);
      if (button) button.disabled = busy;
    });
  /* 保存/启用请求在途：顶栏的 #cvSave 仍要显示忙碌文案，
     主按钮的 aria-busy 由 paintLifecycle() 统一暴露。 */
  const save = $('#cvSave');
  if (save) {
    save.setAttribute('aria-busy', String(!!store.saving));
    save.classList.toggle('is-saving', !!store.saving);
    const label = save.querySelector('span[data-i18n]');
    if (label) label.textContent = store.saving ? t('cv.saving') : t('cv.save');
  }
  const disable = $('#cvDisable');
  if (disable) disable.hidden = !(store.tree && store.tree.enabled);
  /* 多图生命周期：默认可切换，但默认图本身不再提供「设为默认」；设默认隐含
     启用，所以只在已启用且非默认的图上显示（禁用图先走主按钮启用）。
     默认 pill 与按钮互补：当前图是默认图时显示。 */
  const defaultButton = $('#cvDefault');
  if (defaultButton) {
    defaultButton.hidden = !(store.tree && store.tree.enabled && !store.tree.default);
  }
  const defaultPill = $('#cvDefaultPill');
  if (defaultPill) {
    /* 只读日志回放不宣传实时生命周期（与隐藏 #cvLifecycle 同一原则）。 */
    defaultPill.hidden = isLogReplay() || !(store.tree && store.tree.default);
  }
  /* 回放 pill 只在日志回放时出现（「决策回放 · 只读」）。可编辑画布不再显示
     revision 徽标：保存时间已由 #cvSavedAt 表达，版本号留在生命周期 pill 的
     title 里，画布顶部不重复暴露一个「快照」入口。 */
  const snapshotBadge = $('#cvSnapshotBadge');
  if (snapshotBadge) {
    if (isLogReplay()) {
      snapshotBadge.hidden = false;
      snapshotBadge.textContent = t('cv.snapshotBadge');
      snapshotBadge.dataset.mode = 'replay';
    } else {
      snapshotBadge.hidden = true;
      snapshotBadge.textContent = '';
      snapshotBadge.dataset.mode = '';
    }
  }
  paintLifecycle();
}

/* 顶栏状态只由 store 的持久化视图投影：启用与否 + 草稿是否干净 + 是否落过盘。
   dirtyKind 仍保留 behavior/layout/display 分类，供保存语义与 beforeunload 使用；
   这里只把它折叠成用户需要看的四种生命周期，不再另设第五种“仅布局”状态。
   未启用优先：只要落过盘（store.saved）就显示 disabled，无论草稿是否有本地
   改动（脏状态由独立的保存按钮表达，主按钮只表达启用状态）；draft 只留给从未
   保存过的新草稿。 */
function lifecycleState() {
  const enabled = !!(store.tree && store.tree.enabled);
  const clean = store.dirtyKind === 'clean';
  if (enabled) return clean ? 'running' : 'unpublished';
  return store.saved ? 'disabled' : 'draft';
}

function paintLifecycle() {
  const state = lifecycleState();
  const badge = $('#cvLifecycle');
  const label = $('#cvLifecycleLabel');
  if (label) label.textContent = t('cv.status.' + state);
  if (badge) {
    badge.dataset.state = state;
    badge.classList.toggle('ok', state === 'running');
    badge.classList.toggle('warn', state === 'unpublished' || state === 'draft');
    const revision = store.tree && store.tree.tree_revision;
    badge.title = revision ? tf('cv.revision', { rev: String(revision).slice(0, 10) }) : t('cv.unpublished');
  }
  const enabled = !!(store.tree && store.tree.enabled);
  /* 主按钮只表达启用生命周期：未启用 →「启用」，已启用 →「已启用」（禁用），
     保存在途 →「保存中…」。保存是独立的 #cvSave，不在这里兼任。 */
  const primaryKey = store.saving
    ? 'cv.saving'
    : enabled
      ? 'cv.published'
      : 'cv.enable';
  const primary = $('#cvEnable');
  const primaryLabel = $('#cvEnableLabel');
  if (primaryLabel) primaryLabel.textContent = t(primaryKey);
  if (primary) {
    primary.setAttribute('aria-busy', String(!!store.saving));
    primary.disabled = !!store.tryRunning || !!store.saving || enabled;
  }
}

function refreshDirty() {
  if (!store.tree) return;
  updateToolbar();
}

/* ── 历史 / 编辑入口 ─────────────────────────────────────────── */
/* 任何一次编辑/恢复都先清掉回放：陈旧高亮不能再指向旧结果（§6.8）。 */
function dropReplay() {
  resetTryRun();
}

function change(kind, mutate) {
  /* 画布还没装配好（boot 早期 / 服务端树缺失）时不能改：clone(null)/mutate
     会抛错，调用方也拿不到明确的 false。 */
  if (!store.tree) return false;
  if (store.tryRunning) {
    toast(t('cv.tryEditBlocked'), 'warn');
    return false;
  }
  return store.change(kind, mutate);
}

/* ── 渲染：toast ──────────────────────────────────────────────── */
function toast(message, tone) {
  const host = $('#cvToast');
  if (!host) return;
  toastSeq += 1;
  const item = document.createElement('div');
  item.className = 'rtc-toast' + (tone ? ' is-' + tone : '');
  item.dataset.toast = String(toastSeq);
  item.innerHTML = icon(tone === 'warn' || tone === 'error' ? 'alert' : 'check') + '<span></span>';
  item.querySelector('span').textContent = String(message == null ? '' : message);
  host.appendChild(item);
  app.lastToast = String(message == null ? '' : message);
  host.dataset.last = app.lastToast;
  setTimeout(() => { if (item.parentNode) item.parentNode.removeChild(item); }, 4200);
}

/* ── 删除确认（节点 / 边 / choice 选项共用级联清单） ──────────── */
/* 焦点管理：打开时记录触发按钮并把焦点移入对话框，Tab 在框内循环；
   Esc / 取消关闭后把焦点还给触发按钮（键盘可达性，规格 §6.11）。 */
let deleteTrigger = null;

function deleteFocusables() {
  const body = $('#cvDeleteBody');
  if (!body) return [];
  return Array.prototype.slice.call(
    body.querySelectorAll('button, [href], input, select, textarea, [tabindex]:not([tabindex="-1"])')
  ).filter(el => !el.disabled && el.getClientRects().length > 0);
}

function restoreDeleteFocus() {
  const trigger = deleteTrigger;
  deleteTrigger = null;
  if (trigger && document.contains(trigger) && typeof trigger.focus === 'function') {
    trigger.focus();
    return;
  }
  const fallback = $('#cvEnable');
  /* 主按钮在「已启用且无改动」时是禁用的（Enabled 只是一个状态），focus()
     落在禁用按钮上是空操作、焦点会掉回 body，所以再退到常驻可聚焦的控件。 */
  if (fallback && !fallback.disabled) { fallback.focus(); return; }
  const alwaysFocusable = $('#cvIssuesBtn');
  if (alwaysFocusable) alwaysFocusable.focus();
}

function onDeleteKeydown(event) {
  const modal = $('#cvDeleteModal');
  if (!modal || modal.hidden) return;
  if (event.key === 'Escape') {
    event.preventDefault();
    event.stopPropagation();
    hideDelete();
    return;
  }
  if (event.key !== 'Tab') return;
  const items = deleteFocusables();
  if (!items.length) { event.preventDefault(); return; }
  const first = items[0];
  const last = items[items.length - 1];
  const active = document.activeElement;
  const inside = !!active && $('#cvDeleteBody').contains(active);
  if (event.shiftKey) {
    if (!inside || active === first) { event.preventDefault(); last.focus(); }
  } else if (!inside || active === last) {
    event.preventDefault();
    first.focus();
  }
}

function requestDelete(selection) {
  if (store.tryRunning) { toast(t('cv.tryEditBlocked'), 'warn'); return; }
  if (!selection || !selection.kind) return;
  const modal = $('#cvDeleteModal');
  if (!modal) return;
  const graph = store.graph;
  let title = '';
  let edges = [];
  let nodeId = '';
  let key = '';
  if (selection.kind === 'node') {
    const node = RTGraph.findNode(graph, selection.id);
    if (!node) return;
    /* start 是图入口且节点库不能再创建：允许删除会让草稿永久无法启用。 */
    if (node.type === 'start') {
      toast(t('cv.deleteStartBlocked'), 'warn');
      return;
    }
    edges = (graph.edges || []).filter(edge => edge.source === selection.id || edge.target === selection.id);
    title = tf('cv.deleteNode', { id: nodeName(node, graph) });
  } else if (selection.kind === 'edge') {
    const edge = (graph.edges || []).find(item => item.id === selection.id);
    if (!edge) return;
    edges = [edge];
    title = t('cv.deleteEdgeTitle');
  } else if (selection.kind === 'option') {
    const node = RTGraph.findNode(graph, selection.nodeId);
    const option = node && (node.options || []).find(item => item.key === selection.key);
    if (!node || !option) return;
    const ports = ['selected.' + selection.key, 'prob.' + selection.key];
    edges = (graph.edges || []).filter(edge => edge.source === selection.nodeId && ports.indexOf(edge.source_port) >= 0);
    title = tf('cv.deleteOption', { label: option.label, key: selection.key });
    nodeId = selection.nodeId;
    key = selection.key;
  } else {
    return;
  }
  const rows = edges.map(edge => {
    const type = RTGraph.edgeType(edge, graph);
    const condition = type === 'number' || (edge.condition && edge.condition.op === 'is')
      ? ' · ' + conditionText(edge, graph)
      : '';
    const sourceNode = RTGraph.findNode(graph, edge.source);
    const targetNode = RTGraph.findNode(graph, edge.target);
    const sourceName = sourceNode ? nodeName(sourceNode, graph) : edge.source;
    const targetName = targetNode ? nodeName(targetNode, graph) : edge.target;
    return '<li>' + esc(sourceName + ' · ' + edge.source_port + ' → ' +
      targetName + ' · ' + edge.target_port + condition) + '</li>';
  }).join('');
  const body = $('#cvDeleteBody');
  body.innerHTML = '<h3>' + esc(t('cv.deleteTitle')) + '</h3>' +
    '<p class="rtc-dialog-lead">' + esc(title) + '</p>' +
    (rows ? '<p class="rtc-dialog-lead">' + esc(tf('cv.deleteAffected', { n: edges.length })) + '</p>' +
      '<ul class="rtc-delete-list">' + rows + '</ul>' : '') +
    '<p class="rtc-dialog-note">' + esc(t('cv.deleteSlotNote')) + '</p>' +
    '<div class="rtc-dialog-acts">' +
    '<button type="button" class="btn sm" data-act="delete-cancel">' + esc(t('cv.deleteCancel')) + '</button>' +
    '<button type="button" class="btn sm danger" data-act="delete-confirm">' + esc(t('cv.deleteOk')) + '</button>' +
    '</div>';
  deleteTrigger = document.activeElement && document.activeElement !== document.body
    ? document.activeElement
    : null;
  modal.hidden = false;
  modal.dataset.kind = selection.kind;
  modal.dataset.id = selection.id || '';
  modal.dataset.nodeId = nodeId;
  modal.dataset.key = key;
  body.setAttribute('aria-label', t('cv.deleteTitle'));
  const cancel = body.querySelector('[data-act="delete-cancel"]');
  if (cancel) cancel.focus();
}

function hideDelete(options) {
  const modal = $('#cvDeleteModal');
  if (modal) modal.hidden = true;
  if (!options || options.restore !== false) restoreDeleteFocus();
  else deleteTrigger = null;
}

function confirmDelete() {
  const modal = $('#cvDeleteModal');
  if (!modal || modal.hidden) return;
  const kind = modal.dataset.kind;
  const id = modal.dataset.id;
  const nodeId = modal.dataset.nodeId;
  const key = modal.dataset.key;
  hideDelete({ restore: false });
  if (!kind) return;
  /* 弹窗打开后目标可能已被撤销/重做移除：先在快照上试删，避免推入空历史。 */
  const probe = store.tree ? clone(store.tree) : null;
  const check = kind === 'node'
    ? RTGraph.removeNode(probe && probe.root, id)
    : kind === 'edge'
      ? RTGraph.removeEdge(probe && probe.root, id)
      : RTGraph.removeOption(probe && probe.root, nodeId, key);
  if (!check.ok) return;
  let cleared = [];
  let removed = false;
  change('behavior', tree => {
    let result;
    if (kind === 'node') result = RTGraph.removeNode(tree.root, id);
    else if (kind === 'edge') result = RTGraph.removeEdge(tree.root, id);
    else result = RTGraph.removeOption(tree.root, nodeId, key);
    if (result.ok) {
      removed = true;
      cleared = result.fallbackCleared || [];
    }
  });
  if (!removed) return;
  if (kind === 'option') {
    const selection = app.kit.getSelection();
    if (selection.kind !== 'node' || selection.id !== nodeId) app.kit.select('node', nodeId, true);
  } else {
    app.kit.clearSelection();
  }
  if (cleared.length) toast(t('cv.toastFallbackCleared'), 'warn');
  else toast(t('cv.toastDeleted'));
  /* 确认删除后触发按钮可能随卡片重绘消失：回到顶栏的稳定焦点位。 */
  const enable = $('#cvEnable');
  if (enable && document.contains(enable)) enable.focus();
}

/* ── 快速创建（输出端口拖到空白） ─────────────────────────────── */
function quickCandidate(kind, context) {
  const probe = makeNode(kind, { x: 0, y: 0 }, store.graph, '__quick_probe');
  if (!probe) return false;
  const tmp = {
    id: store.graph.id || 'root', type: 'graph',
    nodes: (store.graph.nodes || []).concat([probe]),
    edges: store.graph.edges || [],
    error_fallback: store.graph.error_fallback
  };
  const targetPort = RTGraph.nextSlot(tmp, '__quick_probe');
  const hasPort = RTGraph.portsOf(probe, tmp).some(port => port.dir === 'in' && port.id === targetPort);
  if (!hasPort) return false;
  return RTGraph.canConnect(tmp, {
    source: context.sourceNodeId,
    source_port: context.sourcePort,
    target: '__quick_probe',
    target_port: targetPort
  }).ok;
}

function openQuickMenu(context) {
  const menu = $('#cvQuick');
  if (!menu) return false;
  app.quick = context;
  const sourceNode = RTGraph.findNode(store.graph, context.sourceNodeId);
  const sourcePort = sourceNode ? RTGraph.portOf(sourceNode, context.sourcePort, store.graph) : null;
  const candidates = QUICK_KINDS.filter(item => quickCandidate(item.kind, context));
  const head = '<div class="rtc-quick-h">' + icon('plus') + '<span>' + esc(t('cv.quickTitle')) + '</span>' +
    '<small>' + esc(context.sourceNodeId + ' · ' + (sourcePort ? sourcePort.label : context.sourcePort)) + '</small></div>';
  const list = candidates.length
    ? candidates.map(item => {
      const group = NODE_LIBRARY_GROUPS.find(entry => entry.items.indexOf(item) >= 0);
      return '<button type="button" class="rtc-qitem" data-qkind="' + esc(item.kind) + '">' +
        '<span class="rtc-qico rtc-tone--' + esc(group ? group.tone : 'question') + '">' + icon(item.icon) + '</span>' +
        '<span class="rtc-qitem-l"><span class="rtc-qnm">' + esc(t(item.labelKey)) + '</span>' +
        '<span class="rtc-qdesc">' + esc(t(item.descKey)) + '</span></span></button>';
    }).join('')
    : '<div class="rtc-quick-empty">' + esc(t('cv.quickEmpty')) + '</div>';
  menu.innerHTML = head + list + '<div class="rtc-quick-f">' + esc(t('cv.quickHint')) + '</div>';
  menu.hidden = false;
  menu.style.visibility = 'hidden';
  const width = menu.offsetWidth || 272;
  const height = menu.offsetHeight || 220;
  menu.style.left = Math.max(8, Math.min(window.innerWidth - width - 10, context.clientX + 12)) + 'px';
  menu.style.top = Math.max(8, Math.min(window.innerHeight - height - 10, context.clientY + 12)) + 'px';
  menu.style.visibility = '';
  return true;
}

function closeQuick() {
  const menu = $('#cvQuick');
  if (menu) menu.hidden = true;
  app.quick = null;
}

function createQuick(kind) {
  const context = app.quick;
  closeQuick();
  if (!context) return;
  let createdNode = null;
  let createdEdge = null;
  change('behavior', tree => {
    createdNode = makeNode(kind, { x: context.x + 24, y: context.y - 40 }, tree.root);
    if (!createdNode) return;
    tree.root.nodes.push(createdNode);
    embedRuntimeModels(tree, targetModelIds(createdNode));
    const result = RTGraph.addEdge(tree.root, {
      source: context.sourceNodeId,
      source_port: context.sourcePort,
      target: createdNode.id,
      target_port: 'in_1'
    });
    if (result.ok) createdEdge = result.edge;
  });
  if (!createdNode) return;
  if (createdEdge) {
    app.kit.select('edge', createdEdge.id);
    if (RTGraph.edgeType(createdEdge, store.graph) === 'number') openCondPop(createdEdge.id);
    toast(tf('cv.toastQuickCreated', { label: kindLabel(kind) }));
  } else {
    toast(t('cv.toastConnectFail'), 'warn');
  }
}

/* ── 节点库创建（点击 / 拖入） ───────────────────────────────── */
function createFromLibrary(kind, position) {
  if (!app.booted || store.tryRunning) return;
  let created = null;
  change('behavior', tree => {
    created = makeNode(kind, position, tree.root);
    if (created) {
      tree.root.nodes.push(created);
      /* 新 target 引用的模型（及其 provider）必须在同一次历史项里补进画布快照。 */
      embedRuntimeModels(tree, targetModelIds(created));
    }
  });
  if (!created) return;
  app.kit.select('node', created.id);
  toast(tf('cv.toastNodeCreated', { label: kindLabel(kind) }));
}

function pointCreatable(clientX, clientY) {
  if (!stage) return false;
  const rect = stage.getBoundingClientRect();
  if (clientX < rect.left || clientX > rect.right || clientY < rect.top || clientY > rect.bottom) return false;
  const el = document.elementFromPoint(clientX, clientY);
  if (el && el.closest && el.closest('.rtc-overlay')) return false;
  return true;
}

function showGhost(label) {
  hideGhost();
  ghost = document.createElement('div');
  ghost.className = 'rtc-drag-ghost';
  ghost.textContent = label;
  document.body.appendChild(ghost);
}

function moveGhost(clientX, clientY) {
  if (!ghost) return;
  ghost.style.left = (clientX + 14) + 'px';
  ghost.style.top = (clientY + 14) + 'px';
}

function hideGhost() {
  if (ghost && ghost.parentNode) ghost.parentNode.removeChild(ghost);
  ghost = null;
}

function endLibraryDrag() {
  document.removeEventListener('pointermove', onLibraryMove);
  document.removeEventListener('pointerup', onLibraryUp);
  document.removeEventListener('pointercancel', onLibraryCancel);
}

function onLibraryMove(event) {
  if (!libDrag) return;
  const dx = event.clientX - libDrag.startX;
  const dy = event.clientY - libDrag.startY;
  if (!libDrag.moved && Math.sqrt(dx * dx + dy * dy) > 4) {
    libDrag.moved = true;
    showGhost(libDrag.label);
  }
  if (libDrag.moved) {
    moveGhost(event.clientX, event.clientY);
    if (stage) stage.classList.toggle('is-drop-target', pointCreatable(event.clientX, event.clientY));
  }
}

function onLibraryUp(event) {
  endLibraryDrag();
  const drag = libDrag;
  libDrag = null;
  hideGhost();
  if (stage) stage.classList.remove('is-drop-target');
  if (!drag) return;
  if (drag.moved) {
    if (!pointCreatable(event.clientX, event.clientY)) return;
    const point = app.kit.screenToWorld(event.clientX, event.clientY);
    createFromLibrary(drag.kind, { x: point.x - 110, y: point.y - 50 });
    return;
  }
  const rect = stage.getBoundingClientRect();
  const point = app.kit.screenToWorld(rect.left + rect.width / 2, rect.top + rect.height / 2);
  const offset = ((store.graph && store.graph.nodes.length) || 0) % 5 * 26;
  createFromLibrary(drag.kind, { x: point.x - 110 + offset, y: point.y - 50 + offset });
}

function onLibraryCancel() {
  endLibraryDrag();
  libDrag = null;
  hideGhost();
  if (stage) stage.classList.remove('is-drop-target');
}

function onLibraryDown(event) {
  const item = event.target.closest('[data-lib-kind]');
  if (!item || event.button !== 0) return;
  if (store.tryRunning) return;
  if (!app.booted) {
    toast(t('cv.toastNotReady'), 'warn');
    return;
  }
  event.preventDefault();
  const labelNode = item.querySelector('.rtc-pnm');
  libDrag = {
    kind: item.dataset.libKind,
    label: labelNode ? labelNode.textContent : item.dataset.libKind,
    startX: event.clientX,
    startY: event.clientY,
    moved: false
  };
  document.addEventListener('pointermove', onLibraryMove);
  document.addEventListener('pointerup', onLibraryUp);
  document.addEventListener('pointercancel', onLibraryCancel);
}

/* ── 视口 / 选中回调 ──────────────────────────────────────────── */
function onViewport(viewport) {
  app.viewport = viewport;
  const label = $('#cvZoomLabel');
  if (label) label.textContent = Math.round(viewport.k * 100) + '%';
  renderMinimap();
}

function currentSelection() {
  return app.kit ? app.kit.getSelection() : app.selection;
}

/* 选中/展开 target 检查器时强制刷新模型：checker 里只保留目录模型 + 当前值。 */
function refreshTargetModels(selection) {
  if (app.inspCollapsed) return;
  if (!selection || selection.kind !== 'node') return;
  const node = RTGraph.findNode(store.graph, selection.id);
  if (!node || node.type !== 'target') return;
  refreshTokenModels({ force: true, keepOnFailure: true });
}

/* 切换选中时若检查器有未提交输入：先确认，不静默丢弃（2026-12-04 用户决定）。
   kit 在回调前已经改了自己的选中，因此取消时要用 silent 把它退回原目标，
   检查器 DOM 原样保留，未提交输入不丢。 */
function onSelect(selection) {
  const next = selection || { kind: null, id: null };
  const prev = app.selection || { kind: null, id: null };
  if (prev.kind === next.kind && prev.id === next.id) {
    app.selection = next;
    renderInspector();
    return;
  }
  if (!inspectorHasUnsaved()) {
    app.selection = next;
    refreshTargetModels(next);
    renderInspector();
    return;
  }
  askDiscard('select', {
    title: 'cv.confirmInspectorTitle',
    body: 'cv.confirmInspectorBody',
    action: 'cv.confirmInspectorDiscard',
    danger: true
  }).then(ok => {
    if (ok) {
      app.selection = next;
      refreshTargetModels(next);
      /* 用户已确认丢弃：必须强制重绘，否则守卫会把旧面板留在原处。 */
      renderInspector(true);
      return;
    }
    if (!app.kit) return;
    app.kit.select(prev.kind, prev.id, true);
  });
}

function onInvalid(reason) {
  const mapping = [
    { re: /自身/, key: 'cv.errSelf' },
    { re: /环/, key: 'cv.errCycle' },
    { re: /已存在/, key: 'cv.errDuplicate' },
    { re: /已连接一条线|已连接/, key: 'cv.errOccupied' },
    { re: /端口不存在/, key: 'cv.errPort' },
    { re: /连线已取消|Connection cancelled/, key: 'cv.cancelConnect' }
  ];
  let key = 'cv.errGeneric';
  for (let index = 0; index < mapping.length; index += 1) {
    if (mapping[index].re.test(reason)) { key = mapping[index].key; break; }
  }
  toast(key === 'cv.errGeneric' ? tf(key, { reason: reason }) : t(key), 'warn');
}

function onEdgeCreated(edge) {
  if (!edge) return;
  app.kit.select('edge', edge.id);
  if (RTGraph.edgeType(edge, store.graph) === 'number') {
    openCondPop(edge.id);
  } else {
    toast(t('cv.toastBoolDefault'));
  }
}

function closeOverlays() {
  if (confirmState) { settleConfirm(false); return true; }
  if (app.quick) { closeQuick(); return true; }
  const pop = $('#cvCondPop');
  if (pop && !pop.hidden) { closeCondPop(); return true; }
  const modal = $('#cvDeleteModal');
  if (modal && !modal.hidden) { hideDelete(); return true; }
  const issues = $('#cvIssues');
  if (issues && !issues.hidden) { issues.hidden = true; renderIssues(); return true; }
  return false;
}

/* ── 丢弃草稿确认（切组 / 导入 / 新建共用） ─────────────────────── */
const CONFIRM_TITLES = {
  switch: 'cv.confirmSwitchTitle',
  import: 'cv.confirmImportTitle',
  new: 'cv.confirmNewTitle'
};

function askDiscard(reason, copy) {
  return new Promise(resolve => {
    const modal = $('#cvConfirmModal');
    const body = $('#cvConfirmBody');
    if (!modal || !body) { resolve(true); return; }
    if (confirmState) { confirmState.resolve(false); confirmState = null; }
    const text = copy || {
      title: CONFIRM_TITLES[reason] || 'cv.confirmSwitchTitle',
      body: 'cv.confirmDirtyBody',
      action: 'cv.confirmDiscard'
    };
    const title = t(text.title);
    body.innerHTML = '<h3>' + esc(title) + '</h3>' +
      '<p class="rtc-dialog-lead">' + esc(t(text.body)) + '</p>' +
      '<div class="rtc-dialog-acts">' +
      '<button type="button" class="btn sm" data-act="confirm-cancel">' + esc(t('cv.confirmCancel')) + '</button>' +
      '<button type="button" class="btn sm ' + (copy && !copy.danger ? 'pri' : 'danger') +
      '" data-act="confirm-discard">' + esc(t(text.action)) + '</button>' +
      '</div>';
    body.setAttribute('aria-label', title);
    modal.hidden = false;
    confirmState = { resolve: resolve };
    const cancel = body.querySelector('[data-act="confirm-cancel"]');
    if (cancel) cancel.focus();
  });
}

function settleConfirm(ok) {
  const state = confirmState;
  confirmState = null;
  const modal = $('#cvConfirmModal');
  if (modal) modal.hidden = true;
  if (state) state.resolve(!!ok);
}

/* 导入替换整张图后回到「看得见全图」的视口（保持检查器/节点库安全区）。 */
function fitAfterReplace() {
  if (!app.kit || typeof app.kit.fit !== 'function') return;
  app.kit.fit({ padding: 24 });
  renderMinimap();
}

/* 自动整理：DAG 分层只写 position；fit 走画布安全区（避开节点库/检查器/小地图/试算台）。 */
function autoLayout() {
  if (!store.graph || store.tryRunning) return false;
  const positions = RTGraph.layoutPositions('dag', store.graph);
  const moved = (store.graph.nodes || []).some(node => {
    const next = positions[node.id];
    const current = node.position || {};
    return !!next && (next.x !== current.x || next.y !== current.y);
  });
  if (moved) {
    change('layout', tree => {
      tree.root.nodes.forEach(node => {
        if (positions[node.id]) node.position = { x: positions[node.id].x, y: positions[node.id].y };
      });
    });
  }
  app.kit.fit({ padding: 24 });
  toast(t('cv.toastAutoLayout'));
  return moved;
}

/* ── 顶栏动作 ─────────────────────────────────────────────────── */
function bindToolbar() {
  $('#cvUndo').addEventListener('click', () => {
    if (!store.undo()) toast(t('cv.toastNothingUndo'), 'warn');
  });
  $('#cvRedo').addEventListener('click', () => {
    if (!store.redo()) toast(t('cv.toastNothingRedo'), 'warn');
  });
  $('#cvAutoLayout').addEventListener('click', autoLayout);
  /* boot 完成（store.tree 已装配）前，替换整张图的入口一律拒绝：
     newTree/import 都会写草稿，此时 change() 没有可操作对象。 */
  const requireBooted = action => function () {
    if (!app.booted) {
      toast(t('cv.toastNotReady'), 'warn');
      return false;
    }
    return action.apply(null, arguments);
  };
  const actions = {
    /* 新建画布等只读目录就绪以取 JSON 时段；目录加载失败也照常建空草稿（时段降级为空）。 */
    cvNewTree: requireBooted(async () => {
      try { await app.catalogReady; } catch (error) { /* 目录失败也建空草稿，时段为空 */ }
      return controller.newTree();
    }),
    cvImport: requireBooted(() => controller.openImport()),
    cvExport: () => controller.exportTree(),
    cvSave: () => controller.save(),
    cvEnable: () => controller.enable(),
    cvDefault: () => controller.setDefault(),
    cvDisable: () => controller.disable()
  };
  Object.keys(actions).forEach(id => {
    const button = document.getElementById(id);
    if (button) button.addEventListener('click', () => { actions[id](); });
  });
  $('#cvIssuesBtn').addEventListener('click', () => {
    const panel = $('#cvIssues');
    panel.hidden = !panel.hidden;
    renderIssues();
    const button = $('#cvIssuesBtn');
    if (button) button.setAttribute('aria-expanded', String(!panel.hidden));
  });
  $('#cvIssues').addEventListener('click', event => {
    const locate = event.target.closest('[data-locate]');
    if (!locate) return;
    const issue = (app.issueRows || [])[Number(locate.dataset.issueIdx)];
    if (issue) locateIssue(issue);
  });
}

function bindViewport() {
  $('#cvZoom').addEventListener('click', event => {
    const act = event.target.closest('[data-act]');
    if (!act) return;
    if (act.dataset.act === 'zoom-out') app.kit.zoomBy(1 / 1.2);
    else if (act.dataset.act === 'zoom-in') app.kit.zoomBy(1.2);
    else if (act.dataset.act === 'zoom-reset') app.kit.setZoom(1);
    else if (act.dataset.act === 'zoom-fit') app.kit.fit();
  });
  $('#cvMinimap').addEventListener('click', onMinimapClick);
}

function bindPalette() {
  $('#cvPalToggle').addEventListener('click', () => {
    app.palCollapsed = !app.palCollapsed;
    $('#cvPalette').classList.toggle('is-collapsed', app.palCollapsed);
    $('#cvPalSearch').disabled = app.palCollapsed;
  });
  $('#cvPalSearch').addEventListener('input', event => {
    app.palSearch = event.target.value || '';
    renderPalette();
  });
  $('#cvPalMini').addEventListener('click', () => {
    app.palCollapsed = false;
    renderPalette();
    $('#cvPalSearch').disabled = false;
  });
  $('#cvPalBody').addEventListener('pointerdown', onLibraryDown);
}

function bindTreeSelect() {
  $('#cvTreeSelect').addEventListener('change', async event => {
    const id = event.target.value;
    if (!id || id === controller.treeId) return;
    /* 选择框立刻回到当前组；确认/加载成功后再由 loadTree 重建选项。 */
    event.target.value = controller.treeId;
    await controller.selectTree(id);
  });
}

function bindOverlays() {
  $('#cvQuick').addEventListener('click', event => {
    const item = event.target.closest('[data-qkind]');
    if (item) createQuick(item.dataset.qkind);
  });
  document.addEventListener('pointerdown', event => {
    if (app.quick && !event.target.closest('#cvQuick')) closeQuick();
  }, true);
  $('#cvDeleteModal').addEventListener('click', event => {
    if (event.target === $('#cvDeleteModal')) { hideDelete(); return; }
    const act = event.target.closest('[data-act]');
    if (!act) return;
    if (act.dataset.act === 'delete-cancel') hideDelete();
    else if (act.dataset.act === 'delete-confirm') confirmDelete();
  });
  $('#cvDeleteModal').addEventListener('keydown', onDeleteKeydown);
  const confirmModal = $('#cvConfirmModal');
  if (confirmModal) {
    confirmModal.addEventListener('click', event => {
      if (event.target === confirmModal) { settleConfirm(false); return; }
      const act = event.target.closest('[data-act]');
      if (!act) return;
      if (act.dataset.act === 'confirm-cancel') settleConfirm(false);
      else if (act.dataset.act === 'confirm-discard') settleConfirm(true);
    });
  }
  const importFile = $('#cvImportFile');
  if (importFile) importFile.addEventListener('change', event => controller.onImportFile(event));
}

/* 试算台、样例 chips 与画布回放全部由 tryrun.js 实现。 */
function bindTryBar() {
  initTryRun();
}

function renderTreeSelect() {
  const select = $('#cvTreeSelect');
  if (!select) return;
  /* 多图生命周期：默认图加「默认」标记。当前编辑图由 controller.treeId 决定，
     不再从唯一 enabled 图推导（可同时启用多张图）。 */
  const label = tree => esc(tree.name || tree.id) + (tree.default ? esc(t('cv.treeDefault')) : '');
  const options = (controller.trees || []).map(tree =>
    '<option value="' + esc(tree.id) + '">' + label(tree) + '</option>').join('');
  select.innerHTML = options;
  if (controller.treeId && !(controller.trees || []).some(tree => tree.id === controller.treeId)) {
    select.innerHTML += '<option value="' + esc(controller.treeId) + '">' +
      esc(store.tree.name || controller.treeId) + '</option>';
  }
  select.value = controller.treeId;
  /* 切组/保存/启用后同步 ?tree 与「已保存时间」。 */
  syncTreeParam();
  renderSavedAt();
}

function bindInspectorToggle() {
  const toggle = $('#cvInspToggle');
  if (toggle) {
    toggle.addEventListener('click', () => {
      app.inspCollapsed = !app.inspCollapsed;
      applyInspectorCollapsed();
      if (!app.inspCollapsed) refreshTargetModels(currentSelection());
    });
  }
  /* 节点编辑卡片的关闭按钮：收起检查器（选择保留，重新展开即可继续编辑）。 */
  const close = $('#cvInspClose');
  if (close) {
    close.addEventListener('click', () => {
      app.inspCollapsed = true;
      applyInspectorCollapsed();
    });
  }
  applyInspectorCollapsed();
}

function bindEvents() {
  bindInspectorEditState();
  bindDescription();
  bindToolbar();
  bindViewport();
  bindPalette();
  bindInspectorToggle();
  bindTreeSelect();
  bindOverlays();
  bindTryBar();
  /* 只有存在未保存改动（clean 之外）时才拦截关闭/刷新。 */
  window.addEventListener('beforeunload', event => {
    if (!store.tree || store.dirtyKind === 'clean') return;
    event.preventDefault();
    event.returnValue = '';
  });
  onLangChange(() => {
    if (!app.booted) return;
    renderPalette();
    /* 决策组下拉框的「默认」标记是 UI 文案（组名本身是数据），语言切换必须重绘。 */
    renderTreeSelect();
    renderDescription();
    refreshTryRun();
    renderAll();
    refreshDirty();
  });
}

/* ── 创建画布 + 模块装配 ──────────────────────────────────────── */
function createKit() {
  stage = $('#cvStage');
  world = $('#cvWorld');
  nodesLayer = $('#cvNodes');
  svg = $('#cvEdges');
  app.kit = createCanvas({
    stage: stage,
    world: world,
    nodesLayer: nodesLayer,
    svg: svg,
    store: store,
    callbacks: {
      onSelect: onSelect,
      onInvalid: onInvalid,
      onQuickCreate: openQuickMenu,
      onViewport: onViewport,
      onEdgeCreated: onEdgeCreated,
      onDeleteRequest: requestDelete,
      onEscape: closeOverlays
    }
  });
  app.kit.init();
  configureCondPop({ store: store, getGraph: () => store.graph, nodeName: nodeName });
  configureInspector({
    store: store,
    getGraph: () => store.graph,
    getTree: () => store.tree,
    /* 模型目录来自主 KEY 的 token-factory 目录（选择时补进画布快照）；时段来自
       画布运行快照。 */
    getModels: () => inspectorModels(),
    getSelectableModels: selectedId =>
      buildSelectableModels(currentRuntime(), app.catalog, selectedId),
    isModelRefreshPending: () => !!(app.catalog && app.catalog.modelRefreshPending),
    getTokens: () => (app.catalog && app.catalog.tokens) || [],
    pickRoot: requested => openRootTokenPickerFlow(requested),
    getPeriods: () => effectivePeriods(),
    getProviders: () => (app.catalog && app.catalog.providers) || [],
    getJevServices: () => (app.catalog && app.catalog.services) || [],
    getCatalog: () => app.catalog,
    getSelection: () => (app.kit ? app.kit.getSelection() : app.selection),
    requestDelete: selection => requestDelete(selection),
    addEdge: draft => app.kit.addEdge(draft),
    toast: (message, tone) => toast(message, tone),
    /* 检查器「还原」/「放弃修改并刷新」：走 app 的重绘路径并强制重绘
       （否则会被「保住未提交输入」的守卫跳过），顺带把 inspectorDirty 置回 false。 */
    rerenderInspector: () => renderInspector(true),
    /* 下游输出行的点击定位。 */
    select: (kind, id) => { if (app.kit) app.kit.select(kind, id); },
  });
  configureTryRun({
    store: store,
    getKit: () => app.kit,
    getBooted: () => app.booted,
    change: (kind, mutate) => app.change(kind, mutate),
    toast: (message, tone) => app.toast(message, tone),
    render: () => app.render(),
    collapsePanels: () => app.collapsePanels(),
    updateToolbar: () => updateToolbar(),
    readOnly: isLogReplay(),
  });
}

/* ── 决策回放 (只读) ────────────────────────────────────────────── */
function showReplayHeader(result) {
  const badge = $('#cvSnapshotBadge');
  if (badge) badge.hidden = false;
  const select = $('#cvTreeSelect');
  if (select) {
    select.disabled = true;
    select.title = t('cv.snapshotBadge');
  }
}

/* 回放问题放回画布原有的「试算问题」输入位：只读展示本次分析输入。 */
function showReplayRequest(result) {
  const text = result && result.request
    ? String(result.request.analysis_input || '') : '';
  if (!text) return '';
  const input = $('#cvTryInput');
  if (input) {
    input.value = text;
    input.readOnly = true;
    input.title = text;
  }
  document.body.classList.add('has-replay-request');
  return text;
}

async function bootLogReplay() {
  document.body.classList.add('is-log-replay');
  bindViewport();
  onLangChange(() => {
    if (!app.booted) return;
    refreshTryRun();
  });
  try {
    /* 回放只读同一条决策事件里的树与 trace，不读当前图或任何快照表。 */
    const result = await api.get(
      '/admin/requests/' + encodeURIComponent(REPLAY_REQUEST) + '/replay');
    const tree = result && result.tree;
    if (!tree || !tree.root) throw new Error('decision log has no graph');
    controller.loadTree(tree, true);
    showReplayHeader(result);
    const replayText = showReplayRequest(result);
    /* 回放只来自同一条决策事件：request 元数据（含严格 request_facts）随对象
       搬运，但绝不参与节点/边状态推导。 */
    const replay = rebuild(result.trace || [], store.graph, result.request);
    replay.trace = Array.isArray(result.trace) ? result.trace : [];
    /* 回放对象带上请求正文：复制/导出等观察入口与普通试算保持同一字段。 */
    replay.text = replayText;
    if (replayText) {
      replay.request = Object.assign({}, replay.request || {}, { text: replayText });
    }
    applyTryRun(replay);
    /* 请求事实来自持久化事件本身：回填只读请求面板，不重新执行也不改画布。 */
    replay.requestFacts = showReplayFacts(
      replay.request && replay.request.request_facts);
    app.kit.setLocked(true);
    app.booted = true;
    requestAnimationFrame(() => {
      if (!app.kit) return;
      app.kit.fit({ padding: 24 });
      renderMinimap();
    });
  } catch (error) {
    app.booted = true;
    toast(error.status === 404 ? t('cv.snapshotNotCached')
      : tf('cv.snapshotLoadFail', { err: apiErrText(error) }), 'error');
  }
}

/* ── token-factory 主 KEY 目录与模型来源 ────────────────────────────
   一张画布只绑一个主 KEY。模型下拉来自该主 KEY 的 `/v1/models`
   （后端代持管理凭据，浏览器只拿非密钥投影）。未绑定主 KEY、未配置
   token-factory 或拉取失败时退回画布内嵌模型，画布编辑不受阻；启用/换绑的
   权限校验由外围 fail closed（spec §7.2），控制台只负责应用时先检查 auto。 */

/* token-factory 的模型目录（tokenUnion）是画布唯一的新模型来源：
   每次落地都同步物化选项，检查器提交 target 模型时据此补运行快照。 */
function syncTokenUnion(models, failures) {
  const catalog = app.catalog;
  if (!catalog) return;
  catalog.tokenUnion = Array.isArray(models) ? models : [];
  catalog.tokenFailures = Array.isArray(failures) ? failures : [];
  catalog.modelOptions = buildTokenCatalogOptions(catalog);
}

async function loadTokenCatalog() {
  if (!app.catalog) return;
  try {
    const data = await fetchTokens();
    app.catalog.tokens = data.tokens || [];
    app.catalog.tokenFactoryBaseUrl = data.baseUrl || '';
    app.catalog.tokenFactoryConfigured = data.configured !== false;
    app.catalog.tokenFactoryError = '';
  } catch (error) {
    app.catalog.tokens = [];
    app.catalog.tokenFactoryBaseUrl = '';
    app.catalog.tokenFactoryError = apiErrText(error);
  }
}

/* 模型刷新序号：并发刷新只允许最后一次结果落地（切图/换绑/撤销竞态）。 */
let tokenModelsSeq = 0;

/* 按画布绑定的主 KEY 刷新可用模型；force = 绕过服务端 30 秒模型缓存，
   keepOnFailure = 失败时沿用上一次成功列表（不阻断编辑）。
   app.catalog.tokenUnion 是模型下拉的令牌来源。 */
async function refreshTokenModels(options) {
  const opts = options || {};
  const force = opts.force === true;
  const keepOnFailure = opts.keepOnFailure === true;
  const catalog = app.catalog;
  if (!catalog) return;
  const seq = ++tokenModelsSeq;
  const rootTokenId = boundRootTokenId();
  if (force) {
    catalog.modelRefreshPending = true;
    setModelRefreshPending(true);
  }
  const settle = () => {
    if (seq !== tokenModelsSeq) return;
    /* 无论成功/失败都结束 pending；被更新的刷新取代时由最新一次负责收起。 */
    catalog.modelRefreshPending = false;
    setModelRefreshPending(false);
    catalog.tokenUnionRootTokenId = rootTokenId;
    renderModelNotice();
    if (app.booted && store.tree && !inspectorEditing()) renderInspector();
  };
  const keepPrevious = () => keepOnFailure &&
    catalog.tokenUnionRootTokenId === rootTokenId &&
    Array.isArray(catalog.tokenUnion) && catalog.tokenUnion.length > 0;
  const recordFailure = failures => {
    if (keepPrevious()) {
      catalog.tokenFailures = failures;
      catalog.tokenFailuresStale = true;
      return;
    }
    syncTokenUnion([], failures);
    catalog.tokenFailuresStale = false;
  };
  /* 未配置 token-factory / 未绑定主 KEY：没有模型来源，只保留当前值。 */
  if (catalog.tokenFactoryConfigured === false || !rootTokenId) {
    syncTokenUnion([], []);
    catalog.tokenFailuresStale = false;
    settle();
    return;
  }
  try {
    const payload = await fetchTokenModels([rootTokenId], 'openai', { refresh: force });
    if (seq !== tokenModelsSeq) return;
    const source = rootModelSource(payload);
    if (!source.ok) {
      recordFailure(source.failures || [{
        token_id: rootTokenId, code: 'root_token_' + source.reason, message: ''
      }]);
    } else {
      syncTokenUnion(source.models, []);
      catalog.tokenFailuresStale = false;
    }
  } catch (error) {
    if (seq !== tokenModelsSeq) return;
    recordFailure([{
      token_id: rootTokenId, code: 'token_models_unavailable',
      message: apiErrText(error)
    }]);
  }
  settle();
}

/* 草稿换了绑定的主 KEY（打开其它画布 / 导入 / 撤销）：模型来源跟着换。
   tokenUnionRootTokenId 是「当前下拉属于哪个 root」；目录尚未加载时跳过。 */
function syncTokenModelsWithTree() {
  const catalog = app.catalog;
  if (!catalog || store.tree == null || catalog.tokenUnionRootTokenId == null) return;
  if (catalog.tokenUnionRootTokenId === boundRootTokenId()) return;
  refreshTokenModels({ force: true });
}

/* 主 KEY 换绑：下拉直选一个令牌 id，或选末项 MANUAL_ROOT_OPTION 打开令牌弹层
   手工输入（目录缺失 / 跨实例导入 / spec §8.1 降级）。
   流程不变：拉目录 → 先拉该 root 的模型 → 校验 auto → 确认清空 → 一次 change 写回。
   返回 true = 已写回草稿，false = 用户取消或就地失败（检查器据此把下拉退回现值）；
   目录/装配层面的硬错误继续抛出，由检查器显示在表单里。 */
async function openRootTokenPickerFlow(requested) {
  await loadTokenCatalog();
  const catalog = app.catalog || {};
  const mode = rootPickerMode(catalog);
  if (mode.error) {
    throw new Error(tf('cv.root.unavailable', { err: mode.error }));
  }
  let selected = requested;
  if (selected === MANUAL_ROOT_OPTION) {
    const { openRootTokenPicker: open } = await import('../token-picker.js');
    selected = await open({ tokens: catalog.tokens || [], selected: boundRootTokenId() });
    if (!selected) return false;
  }
  /* 下拉的 option.value 永远是字符串：先归一成正整数再交给画布的硬校验。 */
  const requestedId = Number(selected);
  if (!Number.isInteger(requestedId) || requestedId <= 0) return false;
  const rootTokenId = RTGraph.normalizeRootTokenId(requestedId);
  if (rootTokenId === boundRootTokenId()) return false;
  const counts = countClearedModels(store.tree);
  const total = counts.targets + counts.runtime;
  if (mode.degraded) {
    /* 未配置 token-factory：无法校验模型/auto，只能绑定（spec §8.1 降级边界）。 */
    const confirmed = window.confirm(tf('cv.root.clearConfirm', {
      models: total, id: rootTokenId, loaded: 0
    }));
    if (!confirmed) return false;
    if (app.change('root-token', tree => applyRootToken(tree, rootTokenId)) === false) return false;
    syncTokenUnion([], []);
    catalog.tokenUnionRootTokenId = rootTokenId;
    renderModelNotice();
    /* 主 KEY 已写回草稿：强制重绘，别被「保护未提交输入」的守卫拦下，
       否则下拉会停在 __manual__ 而草稿已经换了 root。 */
    renderInspector(true);
    return true;
  }
  let payload;
  try {
    payload = await fetchTokenModels([rootTokenId], 'openai', { refresh: true });
  } catch (error) {
    toast(tf('cv.root.fetchFailed', { detail: apiErrText(error) }), 'error');
    return false;
  }
  const source = rootModelSource(payload);
  if (!source.ok) {
    if (source.reason === 'failures') {
      const detail = source.failures.map(item => '#' + item.token_id + ' ' + item.code).join(', ');
      toast(tf('cv.root.fetchFailed', { detail: detail }), 'error');
    } else {
      toast(tf('cv.root.noAuto', { id: rootTokenId }), 'error');
    }
    return false;
  }
  let provider;
  try {
    provider = tokenFactoryProvider(
      catalog.providers || [], catalog.tokenFactoryBaseUrl);
  } catch (error) {
    if (error && error.code === 'token_factory_provider_ambiguous') {
      throw new Error(t('cv.root.providerAmbiguous'));
    }
    throw error;
  }
  if (!provider) throw new Error(t('cv.root.providerMissing'));
  const confirmed = window.confirm(tf('cv.root.clearConfirm', {
    models: total, id: rootTokenId, loaded: source.models.length
  }));
  if (!confirmed) return false;
  if (app.change('root-token', tree => applyRootToken(tree, rootTokenId)) === false) return false;
  syncTokenUnion(source.models, []);
  catalog.tokenUnionRootTokenId = rootTokenId;
  renderModelNotice();
  /* 主 KEY 已写回草稿：强制重绘，别被「保护未提交输入」的守卫拦下，
     否则下拉会停在 __manual__ 而草稿已经换了 root。 */
  renderInspector(true);
  return true;
}

/* 只读目录：providers / JEV 服务 / 时段。三个端点相互独立，任一失败只让对应
   目录为空（不阻断画布加载）；新画布创建前必须 await 这个 Promise。
   JSON 目录没有模型：画布模型的唯一来源是绑定主 KEY 的 token-factory 目录
   （后台拉取到 app.catalog.tokenUnion/modelOptions），以及当前树的内嵌快照。 */
async function loadCatalog() {
  const [providers, services, periods] = await Promise.all([
    api.get('/admin/providers').then(result => result.providers || []).catch(() => []),
    api.get('/admin/jev').then(result => result.services || []).catch(() => []),
    api.get('/admin/time-periods').then(result => result.periods || []).catch(() => [])
  ]);
  app.catalog = {
    providers: Array.isArray(providers) ? providers : [],
    services: Array.isArray(services) ? services : [],
    periods: Array.isArray(periods) ? periods : [],
    tokenFailuresStale: false,
    modelRefreshPending: false,
    /* token 模型物化选项（先空，refreshTokenModels 拉取后落地）；检查器与
       embedRuntimeModel 消费它，空数组时回退画布内嵌模型。 */
    modelOptions: [],
    /* token-factory 主 KEY 目录（画布绑定的唯一模型来源）；失败只降级不阻断。 */
    tokens: [],
    tokenFactoryBaseUrl: '',
    tokenFactoryConfigured: null,
    tokenFactoryError: '',
    /* 绑定的主 KEY 可用模型与拉取失败；tokenUnionRootTokenId = 当前下拉属于哪个 root
       （null = 目录尚未加载，0 = 未绑定）。 */
    tokenUnion: [],
    tokenFailures: [],
    tokenUnionRootTokenId: null
  };
  app.periods = app.catalog.periods
    .map(period => (period && period.name) || '')
    .filter(Boolean);
  /* 后台拉取：不阻塞只读目录与首屏渲染。令牌目录同样后台加载。 */
  loadTokenCatalog().then(() => refreshTokenModels());
  return app.catalog;
}

/* boot 兜底 / 新建：创建新画布等只读目录就绪以取 JSON 时段（失败则空草稿时段为空）；
   controller.newDraftTree() 造空草稿不再依赖模型目录。 */
async function loadDraftTree() {
  try {
    await app.catalogReady;
  } catch (error) { /* 目录加载失败时由 newDraftTree 给出明确错误 */ }
  try {
    controller.loadTree(controller.newDraftTree(), false);
    return true;
  } catch (error) {
    toast(String(error && error.message ? error.message : error), 'error');
    return false;
  }
}

async function boot() {
  initHelp();
  createKit();
  if (isLogReplay()) return bootLogReplay();
  bindEvents();
  renderPalette();
  /* 目录与决策组解耦：目录抖动不能清空已加载的草稿；只有「新建画布」需要目录。 */
  app.catalogReady = loadCatalog();
  try {
    const treeResult = await api.get('/admin/trees');
    controller.trees = treeResult.trees || [];
    controller.snapshotRevision = treeResult.snapshot_revision || '';
    renderTreeSelect();
    /* 路由参数：?request=<id> 已在更早分支进入只读回放；?tree=<id> 优先于默认图。
       未知 id 回落到默认图并明确提示（不能静默打开别的组）。 */
    let preferred = null;
    if (TREE_PARAM) {
      preferred = controller.trees.find(tree => tree && tree.id === TREE_PARAM) || null;
      if (!preferred) toast(tf('cv.treeMissing', { id: TREE_PARAM }), 'warn');
    }
    /* 多图生命周期：没有 ?tree 时启动优先打开默认图（公开 /v1 使用的图），没有
       默认图时退回列表第一张。不能用「第一张 enabled 图」推导 —— 有多张启用图时
       顺序不代表默认关系，而且第一张启用的图未必是默认图。 */
    if (!preferred) preferred = controller.trees.find(tree => tree && tree.default) || controller.trees[0];
    if (preferred) {
      const result = await api.get('/admin/trees/' + encodeURIComponent(preferred.id));
      const tree = result && result.tree;
      if (tree && tree.root) controller.loadTree(tree, true);
      else await loadDraftTree();
    } else {
      await loadDraftTree();
    }
  } catch (error) {
    controller.trees = [];
    toast(tf('cv.toastLoadFail', { err: apiErrText(error) }), 'error');
    await loadDraftTree();
  }
  /* 树加载完成即解锁画布与节点库；目录只影响检查器选项与新画布。 */
  app.booted = true;
  await app.catalogReady;
  if (!store.tree) return;
  /* 目录晚到：重绘一次让检查器的下拉框拿到最新选项。
     若用户正在检查器里编辑，跳过这次重绘（下一次选择/保存自然带上新目录），
     否则会清掉还没提交的输入。 */
  if (inspectorEditing()) return;
  renderAll();
  refreshDirty();
}

/* 模块在 </body> 前加载，DOM 已就绪：先同步画一次首屏文案，再进入异步 boot。
   #cvEnableLabel 没有静态种子也没有 data-i18n（唯一 owner 是 paintLifecycle）,
   此时 store.tree 仍是 null，函数会落到 markup 声明的 draft / cv.enable；
   语言已由 nav.js 的 setLang(LANG) 在 import 阶段定好，所以英文会话从第一帧
   起就是英文，而不是先闪一帧中文再被 boot 后的 paintLifecycle 覆盖。 */
paintLifecycle();
boot();

/* 装配层视图对象（无 window 全局）：供模块间回调与测试观察使用。 */
export { app, store, controller, change, renderAll, toast, updateToolbar };
