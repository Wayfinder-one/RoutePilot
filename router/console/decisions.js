/* 决策管理列表页（decisions.html）
   ------------------------------------------------------------------
   ES module（原生，无框架无构建）。本页只做四件事：
   1) 列表：GET /admin/trees（全部决策组）+ GET /admin/overview 的 trees
      （{tree_id,count,failed}，当前缓存窗口内的决策事件的请求数；后端未提供该字段时
      请求列降级为 —，绝不拿别的统计冒充）。
   2) 搜索（名称/描述/ID/部门，大小写不敏感）+ 状态筛选，全部在前端内存完成，
      查询按钮触发、重置清空；分页在过滤结果上（每页 6 条）。
   3) 新增：空草稿（RTDocument.createBlankTree）——时段取全局 JSON 目录
      （GET /admin/time-periods），start→target-1 无模型、jev 为 null →
      POST /admin/trees（含 description）→ 跳 routing.html?tree=<id>，进画布
      先绑主 KEY、再选模型；启用时服务端照旧强制 target 有模型。
   4) 删除：仅 enabled=false && default=false 开放；二次确认必须输入完整 tree
      id；DELETE /admin/trees/<id> body {base_document_sha256}；409
      tree_delete_not_allowed / graph_conflict / 404 分别给出可执行提示并刷新。

   文案：本模块自带 decisions.* 中英字典并经 registerI18n 注册（不修改 i18n.js）；
   语言切换时由 onLangChange 重新渲染动态部分。应用壳（顶栏/侧栏）由 nav.js 注入。 */

import './nav.js';

import { api, apiErrText, esc, toast, consoleHref } from './api.js';
import { LANG, onLangChange, registerI18n, tf } from './i18n.js';
import * as RTGraph from './routing/graph.js';
import * as RTDocument from './routing/document.js';
import * as RTSchema from './routing/runtime-schema.js';
import { clone } from './routing/runtime-schema.js';

/* ── 文案（中英双语；键前缀 decisions. 避免与既有词典重名） ─────────── */
const MESSAGES = {
  zh: {
    'decisions.subtitle': '按业务场景组织的路由规则集合，支持可视化编排与发布。',
    'decisions.newGroup': '＋ 新增决策组',
    'decisions.searchPlaceholder': '搜索名称/描述/ID/主 KEY',
    'decisions.statusAll': '全部状态',
    'decisions.statusEnabled': '已启用',
    'decisions.statusDisabled': '已停用',
    'decisions.query': '查询',
    'decisions.reset': '重置',
    'decisions.summary': '已启用 {enabled} 个 · 共 {total} 个决策组',
    'decisions.memNote': '请求数为当前缓存窗口内的决策事件',
    'decisions.col.group': '决策组',
    'decisions.col.description': '描述',
    'decisions.col.rules': '规则',
    'decisions.col.models': '模型',
    'decisions.col.requests': '请求（最近窗口）',
    'decisions.col.updated': '更新时间',
    'decisions.col.status': '状态',
    'decisions.col.actions': '操作',
    'decisions.loading': '加载中…',
    'decisions.retry': '重试',
    'decisions.dash': '—',
    'decisions.openCanvas': '打开画布',
    'decisions.delete': '删除',
    'decisions.delete.locked': '已启用或默认决策组不可删除，请先停用或切换默认图',
    'decisions.footer': '共 {total} 个决策组 · 每页 {size} 条',
    'decisions.pagerPrev': '上一页',
    'decisions.pagerNext': '下一页',
    'decisions.enabledPill': '已启用',
    'decisions.disabledPill': '已停用',
    'decisions.empty.title': '还没有决策组',
    'decisions.empty.hint': '点击右上角「新增决策组」创建第一个决策组。',
    'decisions.noMatch.title': '没有匹配的决策组',
    'decisions.noMatch.hint': '调整搜索或筛选条件后重试。',
    'decisions.loadFail': '加载失败：{err}',
    'decisions.loadFailShape': '返回数据格式不正确',
    'decisions.httpError': '服务返回 HTTP {status}',
    'decisions.unknownError': '未知错误',
    'decisions.new.title': '新增决策组',
    'decisions.new.name': '名称',
    'decisions.new.namePlaceholder': '例如：电力抢修优先组',
    'decisions.new.id': 'ID（可选）',
    'decisions.new.idPlaceholder': 'power-priority',
    'decisions.new.idHint': '留空由后端生成；以字母或数字开头，仅允许字母、数字与 . _ -，最长 64 位。',
    'decisions.new.description': '描述',
    'decisions.new.descriptionPlaceholder': '这个决策组负责哪类业务场景？',
    'decisions.new.catalogNote': '创建即空草稿：时段等运行配置来自全局 JSON 目录；进画布后先绑定主 KEY 再选模型，启用时目标必须配有模型。',
    'decisions.new.save': '创建并打开画布',
    'decisions.new.creating': '创建中…',
    'decisions.new.nameRequired': '请填写名称',
    'decisions.new.idInvalid': 'ID 格式不合法：需以字母或数字开头，仅含字母、数字与 . _ -，长度不超过 64。',
    'decisions.new.fail': '创建失败：{err}',
    'decisions.new.done': '已创建决策组「{name}」',
    'decisions.delete.title': '删除决策组',
    'decisions.delete.body': '将永久删除 {name}（{id}），此操作不可撤销。',
    'decisions.delete.warn': '仅已停用且非默认的决策组可以删除。',
    'decisions.delete.inputLabel': '输入完整决策组 ID 以确认',
    'decisions.delete.mismatch': 'ID 不一致，删除按钮已禁用',
    'decisions.delete.match': 'ID 一致，可以删除',
    'decisions.delete.confirm': '确认删除',
    'decisions.delete.deleting': '删除中…',
    'decisions.delete.fail': '删除失败：{err}',
    'decisions.delete.notAllowed': '已启用或默认决策组不能删除，请先停用或切换默认图',
    'decisions.delete.conflict': '决策组已被修改，请刷新后重试',
    'decisions.delete.gone': '决策组已不存在，列表已刷新',
    'decisions.delete.done': '已删除决策组「{name}」',
  },
  en: {
    'decisions.subtitle': 'Routing rule sets organized by business scenario, with visual orchestration and publishing.',
    'decisions.newGroup': '+ New decision group',
    'decisions.searchPlaceholder': 'Search name / description / ID / main KEY',
    'decisions.statusAll': 'All statuses',
    'decisions.statusEnabled': 'Enabled',
    'decisions.statusDisabled': 'Disabled',
    'decisions.query': 'Search',
    'decisions.reset': 'Reset',
    'decisions.summary': '{enabled} enabled · {total} decision groups',
    'decisions.memNote': 'Request counts cover the current cached decision events',
    'decisions.col.group': 'Decision group',
    'decisions.col.description': 'Description',
    'decisions.col.rules': 'Rules',
    'decisions.col.models': 'Models',
    'decisions.col.requests': 'Requests (recent window)',
    'decisions.col.updated': 'Updated',
    'decisions.col.status': 'Status',
    'decisions.col.actions': 'Actions',
    'decisions.loading': 'Loading…',
    'decisions.retry': 'Retry',
    'decisions.dash': '—',
    'decisions.openCanvas': 'Open canvas',
    'decisions.delete': 'Delete',
    'decisions.delete.locked': 'Enabled or default groups cannot be deleted. Disable it or switch the default graph first.',
    'decisions.footer': '{total} decision groups · {size} per page',
    'decisions.pagerPrev': 'Previous page',
    'decisions.pagerNext': 'Next page',
    'decisions.enabledPill': 'Enabled',
    'decisions.disabledPill': 'Disabled',
    'decisions.empty.title': 'No decision groups yet',
    'decisions.empty.hint': 'Use "New decision group" in the top-right corner to create the first one.',
    'decisions.noMatch.title': 'No matching decision groups',
    'decisions.noMatch.hint': 'Adjust the search or status filter and try again.',
    'decisions.loadFail': 'Failed to load: {err}',
    'decisions.loadFailShape': 'The server returned an unexpected shape',
    'decisions.httpError': 'The service returned HTTP {status}',
    'decisions.unknownError': 'Unknown error',
    'decisions.new.title': 'New decision group',
    'decisions.new.name': 'Name',
    'decisions.new.namePlaceholder': 'e.g. Power outage triage',
    'decisions.new.id': 'ID (optional)',
    'decisions.new.idPlaceholder': 'power-priority',
    'decisions.new.idHint': 'Leave empty to let the server generate it. Must start with a letter or digit; only letters, digits and . _ - up to 64 chars.',
    'decisions.new.description': 'Description',
    'decisions.new.descriptionPlaceholder': 'What business scenario does this group cover?',
    'decisions.new.catalogNote': 'Creates a blank draft: runtime entries such as time periods come from the global JSON catalog; bind a main KEY and pick models in the canvas, and targets must have models before enabling.',
    'decisions.new.save': 'Create & open canvas',
    'decisions.new.creating': 'Creating…',
    'decisions.new.nameRequired': 'Name is required',
    'decisions.new.idInvalid': 'Invalid ID: start with a letter or digit and use only letters, digits and . _ - (max 64 chars).',
    'decisions.new.fail': 'Create failed: {err}',
    'decisions.new.done': 'Created decision group "{name}"',
    'decisions.delete.title': 'Delete decision group',
    'decisions.delete.body': 'This permanently deletes {name} ({id}). This cannot be undone.',
    'decisions.delete.warn': 'Only disabled, non-default groups can be deleted.',
    'decisions.delete.inputLabel': 'Type the full decision-group ID to confirm',
    'decisions.delete.mismatch': 'ID does not match; the delete button is disabled',
    'decisions.delete.match': 'ID matches; deletion is allowed',
    'decisions.delete.confirm': 'Delete',
    'decisions.delete.deleting': 'Deleting…',
    'decisions.delete.fail': 'Delete failed: {err}',
    'decisions.delete.notAllowed': 'Enabled or default groups cannot be deleted. Disable it or switch the default graph first.',
    'decisions.delete.conflict': 'The group changed on the server. Refresh and try again.',
    'decisions.delete.gone': 'The group no longer exists; the list was refreshed.',
    'decisions.delete.done': 'Deleted decision group "{name}"',
  },
};

function tr(key, vars) {
  const dict = MESSAGES[LANG] || MESSAGES.zh;
  let text = dict[key] != null ? dict[key] : (MESSAGES.zh[key] != null ? MESSAGES.zh[key] : key);
  Object.keys(vars || {}).forEach(name => {
    text = text.split('{' + name + '}').join(String(vars[name]));
  });
  return text;
}

const PAGE_SIZE = 6;
/* 与后端 routes_trees._ID_RE 完全一致：空值表示由后端生成。 */
const ID_RE = /^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$/;

/* ── 状态 ─────────────────────────────────────────────────── */
const state = {
  trees: [],
  requestCounts: new Map(),
  hasRequestData: false,
  loading: true,
  error: '',
  applied: { q: '', status: 'all' },
  page: 1,
  newBusy: false,
  deleteBusy: false,
  deleteTarget: null,
  lastFocus: null,
};

const $ = id => document.getElementById(id);
const dom = {
  search: $('decisionsSearch'),
  status: $('decisionsStatus'),
  query: $('decisionsQuery'),
  reset: $('decisionsReset'),
  summary: $('decisionsSummary'),
  tableWrap: $('decisionsTableWrap'),
  body: $('decisionsBody'),
  empty: $('decisionsEmpty'),
  emptyTitle: $('decisionsEmptyTitle'),
  emptyHint: $('decisionsEmptyHint'),
  error: $('decisionsError'),
  errorText: $('decisionsErrorText'),
  retry: $('decisionsRetry'),
  loading: $('decisionsLoading'),
  footText: $('decisionsFootText'),
  pager: $('decisionsPager'),
  newButton: $('decisionsNew'),
  newModal: $('decisionsNewModal'),
  newName: $('dnName'),
  newId: $('dnId'),
  newDescription: $('dnDescription'),
  newSave: $('dnSave'),
  newMsg: $('dnMsg'),
  deleteModal: $('decisionsDeleteModal'),
  deleteBody: $('ddBody'),
  deleteHint: $('ddMatch'),
  deleteInput: $('ddInput'),
  deleteConfirm: $('ddConfirm'),
  deleteMsg: $('ddMsg'),
};

/* ── 数据投影（规则数 / 模型数 / 请求数都来自真实字段，缺失为 —） ───── */
function treesSorted() {
  return state.trees.slice().sort((left, right) => {
    const updated = String(right.updated_at || '').localeCompare(String(left.updated_at || ''));
    if (updated !== 0) return updated;
    return String(left.id || '').localeCompare(String(right.id || ''));
  });
}

function displayName(tree) {
  const name = tree && typeof tree.name === 'string' ? tree.name.trim() : '';
  if (name) return name;
  return tree && tree.id != null ? String(tree.id) : '';
}

/* 主 KEY chip（spec §8.4）：单值 `名称 (#id)`；目录里查不到的主 KEY
   （已删除 / 跨实例导入）显示 `#id（已删除）`。0 = 草稿未绑定，不渲染 chip。 */
function rootTokenRow(tree) {
  const rootTokenId = RTGraph.rootTokenIdOf(tree);
  if (!rootTokenId) return null;
  return { id: rootTokenId, token: TOKEN_NAMES.get(rootTokenId) || null };
}

function rootTokenLabel(tree) {
  const row = rootTokenRow(tree);
  if (!row) return '';
  const token = row.token;
  if (!token) return tf('cv.root.deleted', { id: row.id });
  return token.name ? token.name + ' (#' + row.id + ')' : '#' + row.id;
}

/* 搜索命中的部门文本：主 KEY 名、ID、部门都参与过滤（spec §8.4）。 */
function rootTokenSearchText(tree) {
  const row = rootTokenRow(tree);
  if (!row) return '';
  return [rootTokenLabel(tree), row.token ? row.token.department : ''].join(' ');
}

const TOKEN_NAMES = new Map();

function nodesOf(tree) {
  const root = tree && tree.root;
  return root && Array.isArray(root.nodes) ? root.nodes : null;
}

/* 规则 = 非 start 节点数（与服务端图结构一致；无法计算时为 null → —）。 */
function ruleCount(tree) {
  const nodes = nodesOf(tree);
  if (!nodes) return null;
  return nodes.filter(node => node && node.type !== 'start').length;
}

/* 模型 = target 节点里唯一 model 的数量。 */
function modelCount(tree) {
  const nodes = nodesOf(tree);
  if (!nodes) return null;
  const unique = new Set();
  nodes.forEach(node => {
    if (!node || node.type !== 'target' || !Array.isArray(node.models)) return;
    node.models.forEach(item => {
      if (item && item.model != null && String(item.model) !== '') unique.add(String(item.model));
    });
  });
  return unique.size;
}

/* 请求数只来自 /admin/overview 的 trees 字段（当前缓存窗口内的决策事件）。
   该字段缺失时返回 null → 页面显示 —，不伪造统计口径。 */
function requestCount(tree) {
  if (!state.hasRequestData) return null;
  const key = String(tree && tree.id);
  return state.requestCounts.has(key) ? state.requestCounts.get(key) : 0;
}

function canDelete(tree) {
  return !!tree && tree.enabled !== true && tree.default !== true;
}

function pad2(value) { return String(value).padStart(2, '0'); }
function fmtUpdated(value) {
  if (!value) return '—';
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) return String(value);
  return date.getFullYear() + '-' + pad2(date.getMonth() + 1) + '-' + pad2(date.getDate()) +
    ' ' + pad2(date.getHours()) + ':' + pad2(date.getMinutes());
}

function errText(error) {
  if (!error) return tr('decisions.unknownError');
  if (error.timeout) return apiErrText(error);
  if (error.status && !error.detail) return tr('decisions.httpError', { status: error.status });
  return apiErrText(error) || tr('decisions.unknownError');
}

/* ── 过滤 / 分页（内存） ─────────────────────────────────── */
function filteredTrees() {
  const query = state.applied.q.trim().toLowerCase();
  const status = state.applied.status;
  return treesSorted().filter(tree => {
    if (status === 'enabled' && tree.enabled !== true) return false;
    if (status === 'disabled' && tree.enabled === true) return false;
    if (!query) return true;
    const haystack = [tree.name, tree.description, tree.id, rootTokenSearchText(tree)]
      .map(value => (value == null ? '' : String(value)))
      .join('\n')
      .toLowerCase();
    return haystack.indexOf(query) >= 0;
  });
}

function pageCount(total) { return Math.max(1, Math.ceil(total / PAGE_SIZE)); }

function pageNumbers(pages) {
  if (pages <= 7) return Array.from({ length: pages }, (_, index) => index + 1);
  const wanted = new Set([1, pages, state.page - 1, state.page, state.page + 1]);
  const sorted = Array.from(wanted).filter(value => value >= 1 && value <= pages).sort((a, b) => a - b);
  const output = [];
  let previous = 0;
  sorted.forEach(value => {
    if (previous && value - previous > 1) output.push('…');
    output.push(value);
    previous = value;
  });
  return output;
}

/* ── 渲染 ─────────────────────────────────────────────────── */
function rowHtml(tree) {
  const id = String(tree && tree.id != null ? tree.id : '');
  const name = displayName(tree);
  const initial = (Array.from(name || id)[0] || '·').toUpperCase();
  const rootToken = rootTokenLabel(tree);
  const rules = ruleCount(tree);
  const models = modelCount(tree);
  const requests = requestCount(tree);
  const enabled = tree && tree.enabled === true;
  const deletable = canDelete(tree);
  const description = tree && typeof tree.description === 'string' ? tree.description.trim() : '';
  const subtitle = rootToken
    ? `<span class="dc-gsep">·</span><span class="dc-gdept" title="${esc(rootToken)}">${esc(rootToken)}</span>`
    : '';
  const deleteTitle = deletable ? '' : ` title="${esc(tr('decisions.delete.locked'))}"`;
  return '<tr data-tree-id="' + esc(id) + '">'
    + '<td><div class="dc-group">'
    + `<span class="dc-avatar" aria-hidden="true">${esc(initial)}</span>`
    + '<div class="dc-gtext">'
    + `<span class="dc-gname" title="${esc(name)}">${esc(name)}</span>`
    + `<span class="dc-gsub"><code class="dc-gid" title="${esc(id)}">${esc(id)}</code>${subtitle}</span>`
    + '</div></div></td>'
    + `<td><div class="dc-desc${description ? '' : ' is-empty'}">${description ? esc(description) : esc(tr('decisions.dash'))}</div></td>`
    + `<td class="dc-col-num"><span class="dc-num${rules == null ? ' is-empty' : ''}">${rules == null ? esc(tr('decisions.dash')) : rules}</span></td>`
    + `<td class="dc-col-num"><span class="dc-num${models == null ? ' is-empty' : ''}">${models == null ? esc(tr('decisions.dash')) : models}</span></td>`
    + `<td class="dc-col-num"><span class="dc-num${requests == null ? ' is-empty' : ''}" title="${esc(tr('decisions.memNote'))}">${requests == null ? esc(tr('decisions.dash')) : requests}</span></td>`
    + `<td><span class="dc-time">${esc(fmtUpdated(tree && tree.updated_at))}</span></td>`
    + '<td>' + (enabled
      ? `<span class="dc-status on"><i></i>${esc(tr('decisions.enabledPill'))}</span>`
      : `<span class="dc-status off"><i></i>${esc(tr('decisions.disabledPill'))}</span>`)
    + '</td>'
    + '<td class="dc-col-actions"><div class="dc-actions">'
    + `<a class="dc-link" href="routing.html?tree=${encodeURIComponent(id)}" data-open-tree="${esc(id)}">${esc(tr('decisions.openCanvas'))}</a>`
    + `<button type="button" class="dc-link dc-danger" data-delete-tree="${esc(id)}"${deletable ? '' : ' disabled'}${deleteTitle}>${esc(tr('decisions.delete'))}</button>`
    + '</div></td>'
    + '</tr>';
}

function renderPager(total) {
  const pages = pageCount(total);
  if (total === 0 || pages <= 1) {
    dom.pager.innerHTML = '';
    return;
  }
  const items = [];
  items.push('<button type="button" class="dc-page-btn dc-arrow" data-page="prev"'
    + (state.page <= 1 ? ' disabled' : '')
    + ` aria-label="${esc(tr('decisions.pagerPrev'))}">‹</button>`);
  pageNumbers(pages).forEach(item => {
    if (item === '…') {
      items.push('<span class="dc-page-gap">…</span>');
      return;
    }
    items.push(`<button type="button" class="dc-page-btn${item === state.page ? ' on' : ''}"`
      + ` data-page="${item}"${item === state.page ? ' aria-current="page"' : ''}>${item}</button>`);
  });
  items.push('<button type="button" class="dc-page-btn dc-arrow" data-page="next"'
    + (state.page >= pages ? ' disabled' : '')
    + ` aria-label="${esc(tr('decisions.pagerNext'))}">›</button>`);
  dom.pager.innerHTML = items.join('');
}

function render() {
  const all = state.trees;
  const filtered = filteredTrees();
  const total = filtered.length;
  const pages = pageCount(total);
  if (state.page > pages) state.page = pages;
  if (state.page < 1) state.page = 1;
  const start = (state.page - 1) * PAGE_SIZE;
  const pageTrees = filtered.slice(start, start + PAGE_SIZE);

  const enabledTotal = all.filter(tree => tree.enabled === true).length;
  dom.summary.textContent = tr('decisions.summary', { enabled: enabledTotal, total: all.length });

  dom.body.innerHTML = pageTrees.map(rowHtml).join('');

  const empty = total === 0;
  dom.loading.hidden = !state.loading;
  dom.tableWrap.hidden = state.loading || !!state.error || empty;
  dom.empty.hidden = state.loading || !!state.error || !empty;
  dom.error.hidden = state.loading || !state.error;
  if (empty) {
    const noneAtAll = all.length === 0;
    dom.emptyTitle.textContent = tr(noneAtAll ? 'decisions.empty.title' : 'decisions.noMatch.title');
    dom.emptyHint.textContent = tr(noneAtAll ? 'decisions.empty.hint' : 'decisions.noMatch.hint');
  }
  if (state.error) dom.errorText.textContent = tr('decisions.loadFail', { err: state.error });
  dom.footText.textContent = tr('decisions.footer', { total, size: PAGE_SIZE });
  renderPager(total);
  document.title = 'RoutePilot · ' + tr('nav.decisions');
}

/* ── 列表加载（trees 失败 → 错误态；overview 失败/缺字段 → 请求列 —） ── */
function applyOverview(result) {
  const body = result && result.status === 'fulfilled' ? result.value : null;
  const rows = body && Array.isArray(body.trees) ? body.trees : null;
  state.requestCounts = new Map();
  state.hasRequestData = false;
  if (!rows) return;
  rows.forEach(item => {
    if (!item || item.tree_id == null) return;
    const count = Number(item.count);
    state.requestCounts.set(String(item.tree_id), Number.isFinite(count) && count > 0 ? Math.floor(count) : 0);
  });
  state.hasRequestData = true;
}

/* 主 KEY 目录只用于把 ID 渲染成「名称 (#id)」并参与部门搜索：
   失败就显示 #id，不阻断列表。 */
async function loadTokenNames() {
  try {
    const data = await api.get('/admin/token-factory/tokens');
    (data.tokens || []).forEach(token => {
      if (token && token.id != null) {
        TOKEN_NAMES.set(Number(token.id), {
          name: String(token.name || ''),
          department: String(token.department || ''),
        });
      }
    });
  } catch (error) {
    TOKEN_NAMES.clear();
  }
}

async function load() {
  state.loading = true;
  state.error = '';
  render();
  let treesResult;
  let overviewResult;
  try {
    [treesResult, overviewResult] = await Promise.allSettled([
      api.get('/admin/trees'),
      api.get('/admin/overview'),
      loadTokenNames(),
    ]);
  } catch (error) {
    treesResult = { status: 'rejected', reason: error };
    overviewResult = { status: 'rejected', reason: error };
  }
  if (treesResult.status === 'fulfilled'
      && treesResult.value && Array.isArray(treesResult.value.trees)) {
    state.trees = treesResult.value.trees.filter(tree => tree && typeof tree === 'object');
  } else if (treesResult.status === 'rejected') {
    state.trees = [];
    state.error = errText(treesResult.reason);
  } else {
    state.trees = [];
    state.error = tr('decisions.loadFailShape');
  }
  applyOverview(overviewResult);
  state.loading = false;
  render();
}

/* ── 搜索 / 筛选 / 分页交互 ─────────────────────────────── */
function applyFilters() {
  state.applied = { q: dom.search.value, status: dom.status.value };
  state.page = 1;
  render();
}

function resetFilters() {
  dom.search.value = '';
  dom.status.value = 'all';
  applyFilters();
}

function onPagerClick(event) {
  const button = event.target.closest('[data-page]');
  if (!button || button.disabled) return;
  const value = button.dataset.page;
  const pages = pageCount(filteredTrees().length);
  if (value === 'prev') state.page = Math.max(1, state.page - 1);
  else if (value === 'next') state.page = Math.min(pages, state.page + 1);
  else state.page = Math.min(pages, Math.max(1, Number(value) || 1));
  render();
}

/* ── 模态通用 ─────────────────────────────────────────────── */
function openModal(modal) {
  state.lastFocus = document.activeElement;
  modal.hidden = false;
  document.body.classList.add('modal-open');
}
function closeModal(modal) {
  modal.hidden = true;
  if (dom.newModal.hidden && dom.deleteModal.hidden) document.body.classList.remove('modal-open');
  if (state.lastFocus && typeof state.lastFocus.focus === 'function') {
    try { state.lastFocus.focus(); } catch (error) { /* detached opener is fine */ }
  }
  state.lastFocus = null;
}
function anyModalOpen() { return !dom.newModal.hidden || !dom.deleteModal.hidden; }

/* ── 新增决策组 ───────────────────────────────────────────── */
function setNewMessage(text, tone) {
  dom.newMsg.textContent = text || '';
  dom.newMsg.className = 'dc-modal-msg' + (tone ? ' ' + tone : '');
}
function setNewBusy(busy) {
  state.newBusy = busy;
  dom.newSave.disabled = busy;
  dom.newSave.textContent = busy ? tr('decisions.new.creating') : tr('decisions.new.save');
}

function openNewModal() {
  dom.newName.value = '';
  dom.newId.value = '';
  dom.newDescription.value = '';
  setNewMessage('');
  setNewBusy(false);
  openModal(dom.newModal);
  dom.newName.focus();
}

function closeNewModal() {
  closeModal(dom.newModal);
  setNewBusy(false);
}

/* 保存 payload：与画布保存同一形态（坐标进顶层 canvas；四运行字段扁平；
   description 是 envelope 元数据，不进入 tree_revision）。新草稿未绑定主 KEY：
   root_token_id = 0（停用草稿合法，进画布后再选主 KEY）。 */
function buildCreatePayload(tree, name, description, id) {
  const payload = RTGraph.collectCanvas(clone({
    name,
    description,
    root_token_id: 0,
    timezone: tree.timezone,
    sticky: tree.sticky,
    root: tree.root,
  }));
  Object.assign(payload, RTSchema.runtimeDocumentView(tree));
  payload.description = description;
  if (id) payload.id = id;
  return payload;
}

async function submitNew() {
  if (state.newBusy) return;
  const name = dom.newName.value.trim();
  const id = dom.newId.value.trim();
  const description = dom.newDescription.value.trim();
  if (!name) { setNewMessage(tr('decisions.new.nameRequired'), 'bad'); dom.newName.focus(); return; }
  if (id && !ID_RE.test(id)) { setNewMessage(tr('decisions.new.idInvalid'), 'bad'); dom.newId.focus(); return; }
  /* 新建时主 KEY 留空：画布图设置里的主 KEY 下拉是唯一绑定入口（它同时负责拉
     模型与清空确认），避免两处入口语义漂移。 */
  setNewBusy(true);
  setNewMessage('');
  try {
    /* 空草稿（spec §6.2）：不依赖任何模型目录——模型来源是 token-factory 与
       画布内嵌，建组后进画布先绑主 KEY、再选模型；时段取全局 JSON 目录，
       拉取失败降级为空（停用草稿合法，启用前再补）。 */
    const periods = await api.get('/admin/time-periods')
      .then(result => (result && result.periods) || []).catch(() => []);
    const tree = RTDocument.createBlankTree(periods);
    const payload = buildCreatePayload(tree, name, description, id);
    const result = await api.post('/admin/trees', payload);
    const saved = result && result.tree;
    if (!saved || saved.id == null || saved.id === '') throw new Error(tr('decisions.loadFailShape'));
    const savedId = String(saved.id);
    closeNewModal();
    toast(tr('decisions.new.done', { name: saved.name || name }));
    window.location.href = consoleHref('routing.html?tree=' + encodeURIComponent(savedId));
  } catch (error) {
    setNewMessage(tr('decisions.new.fail', { err: errText(error) }), 'bad');
  } finally {
    setNewBusy(false);
  }
}

/* ── 删除决策组 ───────────────────────────────────────────── */
function setDeleteMessage(text, tone) {
  dom.deleteMsg.textContent = text || '';
  dom.deleteMsg.className = 'dc-modal-msg' + (tone ? ' ' + tone : '');
}
function setDeleteMatch(text, tone) {
  dom.deleteHint.textContent = text || '';
  dom.deleteHint.className = 'dc-del-match' + (tone ? ' ' + tone : '');
}
function setDeleteBusy(busy) {
  state.deleteBusy = busy;
  dom.deleteConfirm.disabled = busy || !deleteMatchOk();
  dom.deleteConfirm.textContent = busy ? tr('decisions.delete.deleting') : tr('decisions.delete.confirm');
  dom.deleteInput.disabled = busy;
}
function deleteMatchOk() {
  const tree = state.deleteTarget;
  if (!tree) return false;
  return dom.deleteInput.value.trim() === String(tree.id);
}
function reviewDeleteMatch() {
  const tree = state.deleteTarget;
  if (!tree) return;
  const typed = dom.deleteInput.value.trim();
  const target = String(tree.id);
  if (!typed) {
    dom.deleteConfirm.disabled = true;
    setDeleteMatch(tr('decisions.delete.inputLabel'));
    return;
  }
  if (typed !== target) {
    dom.deleteConfirm.disabled = true;
    setDeleteMatch(tr('decisions.delete.mismatch'), 'bad');
    return;
  }
  dom.deleteConfirm.disabled = false;
  setDeleteMatch(tr('decisions.delete.match'), 'ok');
}

function openDeleteModal(tree) {
  if (!canDelete(tree)) return;
  state.deleteTarget = tree;
  dom.deleteBody.innerHTML = tr('decisions.delete.body', {
    name: '<b>' + esc(displayName(tree)) + '</b>',
    id: '<code>' + esc(String(tree.id)) + '</code>',
  });
  dom.deleteInput.value = '';
  dom.deleteInput.placeholder = String(tree.id);
  setDeleteMatch('');
  setDeleteMessage('');
  setDeleteBusy(false);
  openModal(dom.deleteModal);
  dom.deleteInput.focus();
}

function closeDeleteModal() {
  state.deleteTarget = null;
  closeModal(dom.deleteModal);
  setDeleteBusy(false);
}

async function confirmDelete() {
  const tree = state.deleteTarget;
  if (!tree || state.deleteBusy) return;
  if (!deleteMatchOk()) return;
  setDeleteBusy(true);
  setDeleteMessage('');
  const name = displayName(tree);
  try {
    await api.req('DELETE', '/admin/trees/' + encodeURIComponent(String(tree.id)), {
      base_document_sha256: tree.document_sha256 || '',
    });
    closeDeleteModal();
    toast(tr('decisions.delete.done', { name }));
    await load();
  } catch (error) {
    const detail = error && error.detail;
    const code = detail && typeof detail === 'object' ? detail.code : '';
    if (error && error.status === 409 && code === 'tree_delete_not_allowed') {
      closeDeleteModal();
      toast(tr('decisions.delete.notAllowed'));
      await load();
    } else if (error && error.status === 409) {
      closeDeleteModal();
      toast(tr('decisions.delete.conflict'));
      await load();
    } else if (error && error.status === 404) {
      closeDeleteModal();
      toast(tr('decisions.delete.gone'));
      await load();
    } else {
      setDeleteMessage(tr('decisions.delete.fail', { err: errText(error) }), 'bad');
    }
  } finally {
    setDeleteBusy(false);
  }
}

/* ── 事件绑定 ─────────────────────────────────────────────── */
function findTree(id) {
  return state.trees.find(tree => String(tree.id) === String(id)) || null;
}

function bindEvents() {
  dom.query.addEventListener('click', applyFilters);
  dom.reset.addEventListener('click', resetFilters);
  dom.search.addEventListener('keydown', event => {
    if (event.key === 'Enter') {
      event.preventDefault();
      applyFilters();
    }
  });
  dom.pager.addEventListener('click', onPagerClick);
  dom.retry.addEventListener('click', () => { load(); });

  dom.body.addEventListener('click', event => {
    const button = event.target.closest('[data-delete-tree]');
    if (!button || button.disabled) return;
    const tree = findTree(button.dataset.deleteTree);
    if (tree) openDeleteModal(tree);
  });

  dom.newButton.addEventListener('click', openNewModal);
  dom.newSave.addEventListener('click', submitNew);
  dom.newName.addEventListener('keydown', event => {
    if (event.key === 'Enter') { event.preventDefault(); submitNew(); }
  });

  dom.deleteInput.addEventListener('input', reviewDeleteMatch);
  dom.deleteInput.addEventListener('keydown', event => {
    if (event.key === 'Enter' && !dom.deleteConfirm.disabled) { event.preventDefault(); confirmDelete(); }
  });
  dom.deleteConfirm.addEventListener('click', confirmDelete);

  document.addEventListener('click', event => {
    const closer = event.target.closest('[data-close]');
    if (!closer) return;
    const modal = $(closer.dataset.close);
    if (!modal) return;
    if (modal === dom.newModal) closeNewModal();
    else if (modal === dom.deleteModal) closeDeleteModal();
    else closeModal(modal);
  });
  document.querySelectorAll('.dc-modal').forEach(modal => {
    modal.addEventListener('mousedown', event => {
      if (event.target !== modal) return;
      if (modal === dom.newModal) closeNewModal();
      else if (modal === dom.deleteModal) closeDeleteModal();
    });
  });
  document.addEventListener('keydown', event => {
    if (event.key !== 'Escape' || !anyModalOpen()) return;
    if (!dom.deleteModal.hidden) closeDeleteModal();
    else if (!dom.newModal.hidden) closeNewModal();
  });
}

/* ── 启动 ─────────────────────────────────────────────────── */
function paintLanguage() {
  document.title = 'RoutePilot · ' + tr('nav.decisions');
  render();
}

registerI18n(MESSAGES);
onLangChange(paintLanguage);
bindEvents();
render();
load();
