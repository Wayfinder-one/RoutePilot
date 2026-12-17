/* RoutePilot console · 路由决策日志（当前配置缓存窗口）
   ------------------------------------------------------------------
   本页是「日志管理」主路径：每次请求的路由过程可追溯；完整记录支持决策路径回放，精简恢复记录只展示关键过程。
   数据来自决策日志后端（GET /admin/requests/recent，当前配置缓存窗口；
   Memory 与 VictoriaLogs 共用同一契约，页面不区分也不猜测后端）：
   - 工具条：请求 ID / 会话哈希搜索、决策组、结果（成功/兜底/失败）、时间范围；
   - 表格：时间、请求 ID + 决策组药丸、路由路径（阶段徽标箭头链）、目标模型、
     延迟 mini 条、结果、展开详情 + 决策路径只读回放；
   - 列表行只带服务端折叠好的 stages 链；展开某一行时才按 id 读取
     GET /admin/requests/{id}/detail，拿到该条完整 trace 后沿用事件驱动的
     stages()/detailHtml()：阶段集合、顺序、证据与原始字段全部来自 trace，
     前端不硬编码阶段，也不为首屏搬运整个窗口的详情；
   - NDJSON 导出只提交当前筛选结果的全部 id；服务端从同一缓存快照生成
     当前版本 VictoriaLogs 编码行，前端不拼装任何事件字段。

   数据诚实：所有统计与筛选只覆盖当前最近窗口，页面明确标注；空数据用 — / 空态，
   不补零、不伪造全天全量指标。会话只有 hash，因此搜索占位明确写「会话哈希」。
   ------------------------------------------------------------------ */
import { api, apiErrText, consoleUrl, esc, toast } from './api.js';
import { LANG, onLangChange, registerI18n, t, tf } from './i18n.js';
import './nav.js';

const LOGS_I18N = {
  zh: {
    'logs.title': '路由决策日志',
    'logs.headSub': '从入参到最终模型，按配置保留完整或关键决策过程。',
    'logs.exportLogs': '导出日志',
    'logs.exportTitle': '每条请求一行 NDJSON：由当前版本编码器生成，与当前 VictoriaLogs 投递级别一致；little 只含精简字段，已恢复的精简历史保持原样。',
    'logs.exporting': '导出中…',
    'logs.toolsTitle': '日志筛选',
    'logs.searchPh': '搜索请求 ID / 会话哈希',
    'logs.groupLabel': '决策组筛选',
    'logs.allGroups': '全部决策组',
    'logs.resultLabel': '结果筛选',
    'logs.allResults': '全部结果',
    'logs.result.ok': '成功',
    'logs.result.fallback': '兜底',
    'logs.result.failed': '失败',
    'logs.rangeLabel': '时间范围筛选',
    'logs.allRanges': '全部范围',
    'logs.range.1h': '最近 1 小时',
    'logs.range.24h': '最近 24 小时',
    'logs.apply': '查询',
    'logs.reset': '重置',
    'logs.th.time': '时间',
    'logs.th.request': '请求 ID',
    'logs.th.path': '路由路径',
    'logs.th.model': '目标模型',
    'logs.th.latency': '延迟',
    'logs.th.result': '结果',
    'logs.th.actions': '操作',
    'logs.expandDetail': '展开详情',
    'logs.collapseDetail': '收起详情',
    'logs.pathBtn': '决策路径',
    'logs.groupUnknown': '未知决策组',
    'logs.windowShort': '当前缓存窗口',
    'logs.windowNote': '当前缓存 {kept}/{limit} 条；筛选与统计仅覆盖缓存。完整历史请到 VictoriaLogs 查询。VictoriaLogs 模式会恢复最近可见日志；精简历史仅保留关键过程，不提供决策路径回放。',
    'logs.footCount': '共 {n} 条记录 · 每页 {size} 条',
    'logs.footFiltered': '筛选后 {n} / {total} 条',
    'logs.pagerLabel': '日志分页',
    'logs.prev': '上一页',
    'logs.next': '下一页',
    'logs.export.empty': '当前筛选结果为空，没有可导出的记录。',
    'logs.export.done': '已导出 {count} 条',
    'logs.export.doneMissing': '已导出 {count} 条；{missing} 条已不在缓存窗口，未导出',
    'logs.export.failed': '导出失败：{reason}',
    'logs.detailLoading': '加载详情…',
    'logs.detailFailed': '详情加载失败：{reason}',
    'logs.dateUnknown': '—',
  },
  en: {
    'logs.title': 'Routing decision logs',
    'logs.headSub': 'Trace decisions from input to final model, with full or key-step history controlled by configuration.',
    'logs.exportLogs': 'Export logs',
    'logs.exportTitle': 'One NDJSON row per request: encoded by the current version and matched to the configured VictoriaLogs level. Little rows are compact; restored compact history stays compact.',
    'logs.exporting': 'Exporting…',
    'logs.toolsTitle': 'Log filters',
    'logs.searchPh': 'Search request ID / session hash',
    'logs.groupLabel': 'Filter by decision group',
    'logs.allGroups': 'All decision groups',
    'logs.resultLabel': 'Filter by result',
    'logs.allResults': 'All results',
    'logs.result.ok': 'Success',
    'logs.result.fallback': 'Fallback',
    'logs.result.failed': 'Failed',
    'logs.rangeLabel': 'Filter by time range',
    'logs.allRanges': 'All time',
    'logs.range.1h': 'Last hour',
    'logs.range.24h': 'Last 24 hours',
    'logs.apply': 'Query',
    'logs.reset': 'Reset',
    'logs.th.time': 'Time',
    'logs.th.request': 'Request ID',
    'logs.th.path': 'Routing path',
    'logs.th.model': 'Target model',
    'logs.th.latency': 'Latency',
    'logs.th.result': 'Result',
    'logs.th.actions': 'Actions',
    'logs.expandDetail': 'Expand details',
    'logs.collapseDetail': 'Collapse details',
    'logs.pathBtn': 'Decision path',
    'logs.groupUnknown': 'Unknown decision group',
    'logs.windowShort': 'Current cache window',
    'logs.windowNote': 'Cached {kept}/{limit}. Filters and stats cover this cache only. VictoriaLogs restores the recent visible window; restored little records retain key steps but do not provide decision-path replay.',
    'logs.footCount': '{n} records · {size} per page',
    'logs.footFiltered': 'Filtered {n} / {total}',
    'logs.pagerLabel': 'Log pagination',
    'logs.prev': 'Previous',
    'logs.next': 'Next',
    'logs.export.empty': 'The current filter result is empty; nothing to export.',
    'logs.export.done': 'Exported {count} records',
    'logs.export.doneMissing': 'Exported {count} records; {missing} records are no longer in the cache window and were not exported',
    'logs.export.failed': 'Export failed: {reason}',
    'logs.detailLoading': 'Loading details…',
    'logs.detailFailed': 'Could not load details: {reason}',
    'logs.dateUnknown': '—',
  }
};
registerI18n(LOGS_I18N);

const $ = selector => document.querySelector(selector);
const PAGE_SIZE = 6;
/* 结果分类（兜底 / 异常）：只供当前列表的结果筛选使用。 */
const FILTERS = {
  fallback: record => events(record).some(e => e.event === 'fallback' || e.phase === 'fallback' ||
      (e.event === 'final' && e.kind !== 'target')) ||
    ['error_fallback', 'fallback', 'otherwise'].includes(record.selection_reason),
  error: record => record.outcome_state === 'routing_error' || record.outcome_state === 'upstream_error',
};
const TONES = { '': 0, hit: 1, warn: 2, bad: 3 };
/* 展开详情的状态文案沿用既有键（服务端 route_label 是同一套词汇）。 */
const OUTCOME = {
  completed: ['logs.out.completed', 'hit'],
  routing_error: ['logs.out.routing', 'bad'],
  upstream_error: ['logs.out.upstream', 'bad'],
  client_disconnected: ['logs.out.disconnected', 'warn'],
  cancelled: ['logs.out.cancelled', 'warn'],
  incomplete: ['logs.out.incomplete', ''],
};

let requests = [];
let trees = [];
let treeNames = new Map();
let windowInfo = { kept: 0, limit: null };
let page = 1;
let loadError = '';
const applied = { q: '', group: '', result: 'all', range: 'all' };
const openIds = new Set();
/* 展开过的单条详情：事件不可变，按 id 复用；列表刷新不会重复搬运同一份 trace。 */
const detailCache = new Map();

/* ── 通用格式化 ─────────────────────────────────────────────────────── */
function display(value) {
  if (value == null || value === '') return '—';
  if (Array.isArray(value)) return value.map(display).join(', ');
  if (typeof value === 'object') {
    if ('zh' in value || 'en' in value) {
      const current = value[LANG];
      return display(current != null && current !== '' ? current : (value.zh || value.en));
    }
    try { return JSON.stringify(value); } catch (_) { return String(value); }
  }
  return String(value);
}
function safe(value) { return esc(display(value)); }
function ms(value) {
  if (value == null || value === '') return '—';
  const n = Number(value);
  return Number.isFinite(n) ? (n >= 1000 ? (n / 1000).toFixed(2) + 's' : Math.round(n) + 'ms') : '—';
}
function events(record) {
  return Array.isArray(record.trace) ? record.trace.filter(e => e && typeof e === 'object') : [];
}
function stages(record) {
  /* 新列表只带服务端折叠的 stages（无 events）；展开行拿到 trace 后再按事件
     重建，阶段头需要逐条事件。旧响应/夹具仍可能直接带 trace，两者都支持。 */
  if (Array.isArray(record.stages) &&
      (!Array.isArray(record.trace) || record.trace.length === 0)) {
    return record.stages;
  }
  const groups = new Map();
  events(record).forEach(event => {
    /* The API presenter attaches phase/label/cell/summary/facts to every trace
       event; a raw machine event here means "no displayed stage". */
    if (!event.phase) return;
    const id = String(event.phase);
    if (!groups.has(id)) groups.set(id, { id, label: event.label ?? id, cell: '—',
      summary: '—', facts: [], tone: '', count: 0, events: [] });
    const group = groups.get(id);
    group.count += 1;
    group.events.push(event);
    if (event.label != null) group.label = event.label;
    if (event.cell != null && event.cell !== '') group.cell = event.cell;
    if (event.summary != null && event.summary !== '') group.summary = event.summary;
    if (Array.isArray(event.facts) && event.facts.length) group.facts = event.facts.slice(0, 3);
    const tone = Object.prototype.hasOwnProperty.call(TONES, event.tone) ? event.tone : '';
    if (TONES[tone] > TONES[group.tone]) group.tone = tone;
  });
  return [...groups.values()];
}
function isFallback(record) { return FILTERS.fallback(record); }
function isError(record) { return FILTERS.error(record); }
function outcomeOf(record) {
  if (isError(record)) return { key: 'logs.result.failed', tone: 'bad', kind: 'failed' };
  if (record.outcome_state === 'completed') {
    return isFallback(record)
      ? { key: 'logs.result.fallback', tone: 'warn', kind: 'fallback' }
      : { key: 'logs.result.ok', tone: 'ok', kind: 'success' };
  }
  const [oldKey, tone] = OUTCOME[record.outcome_state] || OUTCOME.incomplete;
  return { key: oldKey, tone: tone || 'warn', kind: 'other' };
}
function timeParts(ts) {
  const fallback = { date: '', clock: String(ts == null ? '' : ts) };
  if (!ts) return { date: t('logs.dateUnknown'), clock: '—' };
  const date = new Date(ts);
  if (Number.isNaN(date.getTime())) {
    return { date: t('logs.dateUnknown'), clock: fallback.clock.slice(11, 19) || fallback.clock.slice(0, 19) };
  }
  const locale = LANG === 'zh' ? 'zh-CN' : 'en-US';
  return {
    date: date.toLocaleDateString(locale, { month: '2-digit', day: '2-digit' }),
    clock: date.toLocaleTimeString(locale, { hour12: false })
  };
}
function groupLabel(treeId) {
  /* 决策组药丸：tree_id 映射名称；未知组回落显示 id（不是伪装成某个组名）。 */
  if (treeId == null || treeId === '') return t('logs.groupUnknown');
  const id = String(treeId);
  return treeNames.get(id) || id;
}
function latencyTone(value) {
  const n = Number(value);
  if (!Number.isFinite(n)) return '';
  if (n < 100) return 'ok';
  if (n < 500) return 'warn';
  return 'bad';
}

/* ── 过滤 ───────────────────────────────────────────────────────────── */
function matchesSearch(record) {
  const q = applied.q.trim().toLowerCase();
  if (!q) return true;
  const id = String(record.id == null ? '' : record.id).toLowerCase();
  const session = String(record.session_hash == null ? '' : record.session_hash).toLowerCase();
  return id.includes(q) || session.includes(q);
}
function matchesGroup(record) {
  if (!applied.group) return true;
  return String(record.tree_id == null ? '' : record.tree_id) === applied.group;
}
function matchesResult(record) {
  if (applied.result === 'success') return record.outcome_state === 'completed' && !isFallback(record);
  if (applied.result === 'fallback') return isFallback(record);
  if (applied.result === 'failed') return isError(record);
  return true;
}
function matchesRange(record) {
  if (applied.range === 'all') return true;
  const span = applied.range === '1h' ? 3600 * 1000 : 24 * 3600 * 1000;
  const when = new Date(record.ts).getTime();
  if (!Number.isFinite(when)) return false;
  return Date.now() - when <= span;
}
function filteredRecords() {
  return requests.filter(record =>
    matchesSearch(record) && matchesGroup(record) &&
    matchesResult(record) && matchesRange(record));
}
function pageCount() {
  return Math.max(1, Math.ceil(filteredRecords().length / PAGE_SIZE));
}
function clampPage() {
  const pages = pageCount();
  if (page > pages) page = pages;
  if (page < 1) page = 1;
}

/* ── 窗口说明 ───────────────────────────────────────────────────────── */
function renderWindowNote() {
  /* 缓存窗口口径默认收成工具条末尾的小问号：悬停/聚焦时由 data-tip 展开整段，
     aria-label 同步同一段文字，键盘与读屏用户不必依赖鼠标。 */
  const kept = windowInfo.kept == null ? requests.length : windowInfo.kept;
  const limit = windowInfo.limit == null ? '—' : windowInfo.limit;
  const note = $('#windowNote');
  if (!note) return;
  const text = tf('logs.windowNote', { kept, limit });
  note.dataset.tip = text;
  note.setAttribute('aria-label', text);
}

/* ── 表格行 ─────────────────────────────────────────────────────────── */
function chainHtml(path) {
  /* 折叠行只画路由决策路径：上游执行结果既不是计算步骤，也会挤掉决策节点；
     执行结果由行首状态点、行结果和详情的「执行结果」阶段表达。 */
  const decision = path.filter(stage => stage.id !== 'outcome');
  if (!decision.length) return '<span class="lg-path-empty">' + esc(t('logs.traceEmpty')) + '</span>';
  const description = decision.map(s => display(s.label) + ': ' + display(s.summary)).join(' → ');
  return '<span class="lg-chain" role="img" aria-label="' + esc(description) + '">' +
    decision.map((stage, index) => (index ? '<span class="lg-sep" aria-hidden="true">›</span>' : '') +
      '<span class="lg-node ' + stage.tone + '" title="' + safe(stage.label) + ' · ' + safe(stage.summary) + '">' +
      '<em>' + safe(stage.label) + '</em><b>' + safe(stage.cell) + '</b></span>').join('') + '</span>';
}
function decisionTitle(record) {
  if (record.routing_ms == null) return '';
  let title = t('logs.stat.latency') + ' ' + ms(record.routing_ms);
  if (record.jev_ms != null) title += ' · ' + t('logs.decisionModel') + ' ' + ms(record.jev_ms);
  return title;
}
function replayHtml(record) {
  /* v7：服务端 summary 不再下发 replay_url（随 Console 一起删除）。可回放性只认
     决策事件投影里的 can_replay；回放地址由 record.id 在客户端拼成
     routing.html?request=<id>（与 app.js 的 REPLAY_REQUEST 是同一入口）。
     can_replay 非 true 或缺 id 的旧/降级记录不给按钮，也不凭空拼地址。 */
  if (record.can_replay !== true || record.id == null || record.id === '') {
    return '<span class="lg-snap-empty" aria-hidden="true"></span>';
  }
  const path = '/console/routing.html?request=' + encodeURIComponent(String(record.id));
  return '<a class="lg-snap-btn" href="' + esc(consoleUrl(path)) + '" title="' + esc(t('logs.pathBtn')) +
    '" aria-label="' + esc(t('logs.pathBtn')) + '">' +
    '<span class="lg-snap-label">' + esc(t('logs.pathBtn')) + '</span>' +
    '<svg class="lg-snap-ic" viewBox="0 0 16 16" aria-hidden="true" focusable="false">' +
    '<path d="M5.3 10.7 10.7 5.3M6.6 5.3h4.1v4.1"></path></svg></a>';
}
function rowHtml(record, path, open) {
  const status = OUTCOME[record.outcome_state] || OUTCOME.incomplete;
  const result = outcomeOf(record);
  const when = timeParts(record.ts);
  const text = String(record.analysis_input || '').replace(/\s+/g, ' ').trim();
  const latency = record.routing_ms == null || record.routing_ms === '' ? null : Number(record.routing_ms);
  const latencyText = ms(record.routing_ms);
  const width = Number.isFinite(latency) ? Math.max(6, Math.min(100, (latency / 1000) * 100)) : 0;
  const treeId = record.tree_id == null ? '' : String(record.tree_id);
  return '<div class="lg-row" title="' + esc(text) + '">' +
    '<span class="lg-time" title="' + esc(String(record.ts || '')) + '">' +
    '<span class="lg-date">' + safe(when.date) + '</span><span class="lg-clock">' + safe(when.clock) + '</span></span>' +
    '<span class="lg-req"><span class="lg-id mono">' + safe(record.id) + '</span>' +
    '<span class="lg-group-pill" title="' + safe(treeId) + '">' + safe(groupLabel(treeId)) + '</span></span>' +
    '<span class="lg-path-cell">' + chainHtml(path) + '</span>' +
    '<span class="lg-model">' + safe(record.model) + '</span>' +
    '<span class="lg-lat ' + latencyTone(latency) + '" title="' + esc(decisionTitle(record)) + '">' +
    '<i class="lg-bar" aria-hidden="true" style="width:' + width + '%"></i>' +
    '<b>' + esc(latencyText) + '</b></span>' +
    '<span class="lg-result"><span class="lg-outcome ' + result.tone + '">' + esc(t(result.key)) + '</span></span>' +
    '<span class="lg-actions">' +
    '<button type="button" class="lg-expand-btn" aria-expanded="' + open +
    '" aria-controls="detail-' + safe(record.id) + '">' + esc(t(open ? 'logs.collapseDetail' : 'logs.expandDetail')) +
    '<span aria-hidden="true">›</span></button>' + replayHtml(record) + '</span>' +
    '<span class="sr-only">' + esc(t(status[0])) + '</span></div>';
}
function pairsHtml(items, className) {
  return (Array.isArray(items) ? items : []).filter(pair => Array.isArray(pair) && pair.length >= 2)
    .map(([key, value]) => '<span class="' + className + '"><b>' + safe(key) + '</b>' + safe(value) + '</span>').join('');
}
function eventHtml(event) {
  const tone = Object.prototype.hasOwnProperty.call(TONES, event.tone) ? event.tone : '';
  const status = String(event.status ?? '');
  const muted = event.event === 'slot' && (status === 'false' || status === 'unknown');
  const kind = event.kind_label != null ? safe(event.kind_label) : '';
  const facts = Array.isArray(event.facts) ? event.facts : [];
  return '<div class="lg-event ' + tone + (muted ? ' is-muted' : '') + '">' +
    '<div class="lg-rail-cell"></div><div class="lg-event-spacer"></div>' +
    '<div class="lg-event-main">' +
      (kind ? '<span class="lg-event-kind">' + kind + '</span>' : '') +
      safe(event.summary) + '</div>' +
    '<div class="lg-evidence">' + (pairsHtml(facts, 'lg-evidence-pair') || '—') + '</div>' +
    '<div class="lg-event-spacer"></div></div>';
}
function stageHtml(stage, index) {
  const branch = stage.tone === 'warn' || stage.tone === 'bad' ? ' branch' : '';
  const rows = (stage.events || []).map(eventHtml).join('');
  return '<div class="lg-stage ' + stage.tone + branch + '">' +
    '<div class="lg-stage-h">' +
      '<div class="lg-rail-cell"><span class="lg-pin">' + (index + 1) + '</span></div>' +
      '<div class="lg-stage-name"><b>' + safe(stage.label) + '</b><small>' + safe(stage.id) +
      ' · ' + esc(tf('logs.eventCount', { count: stage.count })) + '</small></div>' +
      '<div class="lg-stage-spacer"></div><div class="lg-stage-spacer"></div>' +
      '<div class="lg-stage-count">' + stage.count + '</div>' +
    '</div>' + rows + '</div>';
}
function detailHtml(record, path) {
  const status = OUTCOME[record.outcome_state] || OUTCOME.incomplete;
  /* route_label/metrics/fields are produced by the API presenter for both live
     and SQLite-restored rows; the console renders them verbatim. */
  const route = record.route_label != null ? safe(record.route_label) : esc(t(status[0]));
  const metrics = Array.isArray(record.metrics) ? record.metrics : [];
  const fields = Array.isArray(record.fields) ? record.fields : [];
  return '<div class="lg-detail-head"><span class="lg-route">' + route + '</span>' +
    '<span class="lg-status ' + status[1] + '">' + esc(t(status[0])) + '</span>' +
    '<span class="lg-detail-metrics">' + pairsHtml(metrics, 'lg-metric') + '</span></div>' +
    '<div class="lg-rail" role="group" aria-label="' + esc(t('logs.path')) + '">' +
    '<div class="lg-rail-head" aria-hidden="true"><span></span><span>' + esc(t('logs.stage')) +
    '</span><span>' + esc(t('logs.computation')) + '</span><span>' + esc(t('logs.evidence')) +
    '</span><span>' + esc(t('logs.events')) + '</span></div>' +
    (path.length ? path.map(stageHtml).join('') : '<div class="lg-none">' + esc(t('logs.traceEmpty')) + '</div>') +
    '</div><details class="lg-raw"><summary>' + esc(t('logs.raw')) + '</summary>' +
    '<div class="lg-raw-grid">' + (pairsHtml(fields, 'lg-raw-pair') || '—') + '</div></details>';
}
/* 服务端列表已带 stages 或 replay 入口时，才值得为这一行再取一次详情；
   旧响应/夹具没有 trace 也没有这两者，按空详情渲染即可（不凭空请求）。 */
function hasDetailSource(record) {
  return Array.isArray(record.stages) || record.can_replay === true;
}

function detailOf(record) {
  const id = String(record.id);
  if (detailCache.has(id)) {
    Object.assign(record, detailCache.get(id));
    return Promise.resolve(record);
  }
  if (!record.__detail) {
    record.__detail = api.get('/admin/requests/' + encodeURIComponent(id) + '/detail')
      .then(detail => {
        detailCache.set(id, detail);
        Object.assign(record, detail);
        return record;
      })
      .catch(error => {
        /* 失败不缓存：再次展开时允许重试。 */
        delete record.__detail;
        throw error;
      });
  }
  return record.__detail;
}

function paintDetail(item, record) {
  const panel = item.querySelector('.lg-expand');
  if (!panel || panel.dataset.ready === '1') return;
  if (!Array.isArray(record.trace) && hasDetailSource(record)) {
    panel.innerHTML = '<div class="lg-list-empty">' +
      esc(t('logs.detailLoading')) + '</div>';
    detailOf(record).then(() => {
      if (!panel.isConnected) return;
      panel.innerHTML = detailHtml(record, stages(record));
      panel.dataset.ready = '1';
    }).catch(error => {
      if (!panel.isConnected) return;
      if (error && error.status === 404) {
        /* 列表快照与展开之间被淘汰：与没有回放快照的精简记录同口径。 */
        record.trace = [];
        delete record.stages;
        panel.innerHTML = detailHtml(record, stages(record));
        panel.dataset.ready = '1';
        return;
      }
      panel.innerHTML = '<div class="lg-list-empty">' +
        esc(tf('logs.detailFailed', { reason: apiErrText(error) })) + '</div>';
    });
    return;
  }
  if (!Array.isArray(record.trace)) record.trace = [];
  panel.innerHTML = detailHtml(record, stages(record));
  panel.dataset.ready = '1';
}

/* ── 分页 / 渲染 ────────────────────────────────────────────────────── */
function renderPager(total) {
  const host = $('#pager');
  if (!host) return;
  const pages = pageCount();
  const buttons = [];
  buttons.push('<button type="button" class="btn sm" data-page="' + (page - 1) + '"' +
    ' data-page-prev' + (page <= 1 ? ' disabled' : '') + '>' + esc(t('logs.prev')) + '</button>');
  for (let index = 1; index <= pages; index += 1) {
    buttons.push('<button type="button" class="btn sm lg2-page-btn' +
      (index === page ? ' is-on' : '') + '" data-page="' + index + '"' +
      (index === page ? ' aria-current="page"' : '') + '>' + index + '</button>');
  }
  buttons.push('<button type="button" class="btn sm" data-page="' + (page + 1) + '"' +
    ' data-page-next' + (page >= pages ? ' disabled' : '') + '>' + esc(t('logs.next')) + '</button>');
  host.innerHTML = buttons.join('');
  host.setAttribute('aria-label', t('logs.pagerLabel'));
  const foot = $('#footCount');
  if (foot) {
    foot.textContent = tf('logs.footCount', { n: total, size: PAGE_SIZE }) +
      (total !== requests.length ? ' · ' + tf('logs.footFiltered', { n: total, total: requests.length }) : '');
  }
}
function render() {
  clampPage();
  const rows = filteredRecords();
  const start = (page - 1) * PAGE_SIZE;
  const visible = rows.slice(start, start + PAGE_SIZE);
  renderWindowNote();
  const list = $('#list');
  if (list) {
    if (loadError) {
      list.innerHTML = '<div class="lg-list-empty">' + esc(loadError) + '</div>';
    } else {
      list.innerHTML = visible.map(record => {
        const open = openIds.has(String(record.id));
        return '<article class="lg-item' + (open ? ' open' : '') + '" data-id="' + safe(record.id) + '">' +
          rowHtml(record, stages(record), open) + '<div class="lg-expand" id="detail-' +
          safe(record.id) + '"' + (open ? '' : ' hidden') + '></div></article>';
      }).join('') || '<div class="lg-list-empty">' +
        esc(t(requests.length ? 'logs.emptyFilter' : 'logs.empty')) + '</div>';
    }
  }
  document.querySelectorAll('#list .lg-item.open').forEach(item => {
    const record = requests.find(entry => String(entry.id) === item.dataset.id);
    if (record) paintDetail(item, record);
  });
  renderPager(rows.length);
  markClippedChains();
}
/* 路径列是摘要而不是滚动区：超出时给右侧一道渐隐，读者不会以为最后一个
   阶段被裁坏了；完整阶段仍在展开区里。窗口变化后要重新判定。 */
function markClippedChains() {
  document.querySelectorAll('#list .lg-chain').forEach(chain => {
    chain.classList.toggle('is-clipped', chain.scrollWidth > chain.clientWidth + 1);
  });
}
function toggle(item) {
  if (!item) return;
  const id = item.dataset.id;
  const opening = !openIds.has(id);
  if (opening) openIds.add(id); else openIds.delete(id);
  item.classList.toggle('open', opening);
  const button = item.querySelector('.lg-expand-btn');
  if (button) {
    button.setAttribute('aria-expanded', String(opening));
    const label = t(opening ? 'logs.collapseDetail' : 'logs.expandDetail');
    button.firstChild.textContent = label;
  }
  const panel = item.querySelector('.lg-expand');
  if (panel) panel.hidden = !opening;
  if (opening) {
    const record = requests.find(entry => String(entry.id) === id);
    if (record) paintDetail(item, record);
  }
  markClippedChains();
}

/* ── NDJSON 导出（服务端编码当前筛选结果的全部 id） ────────────────── */
function downloadLogs(text, headers) {
  const disposition = headers.get('Content-Disposition') || '';
  const match = /filename="([^"]+\.ndjson)"/.exec(disposition);
  const blob = new Blob([text], { type: 'application/x-ndjson;charset=utf-8' });
  const url = URL.createObjectURL(blob);
  const link = document.createElement('a');
  link.href = url;
  link.download = match ? match[1] : 'routepilot-decision-logs.ndjson';
  document.body.appendChild(link);
  link.click();
  link.remove();
  setTimeout(() => URL.revokeObjectURL(url), 1000);
}

async function exportLogs() {
  const button = $('#exportLogs');
  if (button.disabled) return;
  const ids = filteredRecords().map(record => String(record.id));
  if (!ids.length) {
    const list = $('#list');
    if (list) list.innerHTML = '<div class="lg-list-empty">' +
      esc(t('logs.export.empty')) + '</div>';
    return;
  }

  button.disabled = true;
  button.textContent = t('logs.exporting');
  try {
    const { text, headers } = await api.text(
      'POST', '/admin/requests/export', { ids }, { timeoutMs: 60000 }
    );
    /* 响应头是服务端计数，但 body 才是事实：头缺失/非数字时按实际行数兜底，
       200 + 非空 body 仍要下载，toast 也绝不显示 NaN。 */
    const headerText = name => {
      const value = headers.get(name);
      return value != null && value.trim() !== '' ? value : null;
    };
    const numeric = value => (value == null ? null : (Number.isFinite(Number(value)) ? Number(value) : null));
    const rawCount = numeric(headerText('X-RoutePilot-Event-Count'));
    const bodyCount = text.trimEnd().split('\n').filter(Boolean).length;
    const count = rawCount == null ? bodyCount : rawCount;
    const missing = numeric(headerText('X-RoutePilot-Missing-Ids')) ?? 0;
    if (count > 0) downloadLogs(text, headers);
    toast(tf(missing > 0 ? 'logs.export.doneMissing' : 'logs.export.done', {
      count, missing,
    }), 5000);
  } catch (error) {
    toast(tf('logs.export.failed', { reason: apiErrText(error) }), 5000);
  } finally {
    button.disabled = false;
    button.textContent = t('logs.exportLogs');
  }
}

/* ── 筛选控件 ───────────────────────────────────────────────────────── */
function renderGroupOptions() {
  const select = $('#groupSelect');
  if (!select) return;
  const current = applied.group;
  const options = ['<option value="">' + esc(t('logs.allGroups')) + '</option>'];
  trees.forEach(tree => {
    options.push('<option value="' + esc(tree.id) + '">' + esc(tree.name || tree.id) + '</option>');
  });
  select.innerHTML = options.join('');
  select.value = current;
  if (select.value !== current) {
    applied.group = '';
    select.value = '';
  }
}
function readControls() {
  applied.q = $('#searchInput') ? $('#searchInput').value : '';
  applied.group = $('#groupSelect') ? $('#groupSelect').value : '';
  applied.result = $('#resultSelect') ? $('#resultSelect').value : 'all';
  applied.range = $('#rangeSelect') ? $('#rangeSelect').value : 'all';
}
function applyFilters() {
  readControls();
  page = 1;
  render();
}
function resetFilters() {
  const search = $('#searchInput');
  if (search) search.value = '';
  const groupSelect = $('#groupSelect');
  const resultSelect = $('#resultSelect');
  const rangeSelect = $('#rangeSelect');
  if (groupSelect) groupSelect.value = '';
  if (resultSelect) resultSelect.value = 'all';
  if (rangeSelect) rangeSelect.value = 'all';
  applied.q = ''; applied.group = ''; applied.result = 'all'; applied.range = 'all';
  page = 1;
  render();
}

/* ── 加载真实数据 ──────────────────────────────────────────────────── */
async function load() {
  try {
    const [recent, treeList] = await Promise.all([
      api.get('/admin/requests/recent'),
      api.get('/admin/trees').catch(() => null),
    ]);
    requests = Array.isArray(recent.requests) ? recent.requests : [];
    windowInfo = {
      kept: recent.window && Number.isFinite(recent.window.ring_size) ? recent.window.ring_size : requests.length,
      limit: recent.window && Number.isFinite(recent.window.ring_limit) ? recent.window.ring_limit : null,
    };
    trees = treeList && Array.isArray(treeList.trees) ? treeList.trees : [];
    treeNames = new Map(trees.map(tree => [String(tree.id), tree.name || tree.id]));
    loadError = '';
    for (const id of [...openIds]) {
      if (!requests.some(record => String(record.id) === id)) {
        openIds.delete(id);
        detailCache.delete(id);
      }
    }
    renderGroupOptions();
    clampPage();
    render();
  } catch (error) {
    requests = [];
    windowInfo = { kept: 0, limit: null };
    page = 1;
    trees = [];
    treeNames = new Map();
    openIds.clear();
    loadError = apiErrText(error);
    renderGroupOptions();
    render();
  }
}

/* ── 事件绑定 ──────────────────────────────────────────────────────── */
$('#refresh').addEventListener('click', load);
$('#applyBtn').addEventListener('click', applyFilters);
$('#resetBtn').addEventListener('click', resetFilters);
$('#exportLogs').addEventListener('click', exportLogs);
const search = $('#searchInput');
if (search) search.addEventListener('keydown', event => {
  if (event.key === 'Enter') { event.preventDefault(); applyFilters(); }
});
$('#pager').addEventListener('click', event => {
  const button = event.target.closest('button[data-page]');
  if (!button || button.disabled) return;
  const target = Number(button.dataset.page);
  if (!Number.isFinite(target)) return;
  page = target;
  clampPage();
  render();
});
$('#list').addEventListener('click', event => {
  /* 决策路径链接自己导航，不能顺带折叠/展开这一行。 */
  if (event.target.closest('.lg-snap-btn')) return;
  const row = event.target.closest('.lg-row');
  if (row) {
    toggle(row.closest('.lg-item'));
    return;
  }
  const button = event.target.closest('.lg-expand-btn');
  if (button) toggle(button.closest('.lg-item'));
});
window.addEventListener('resize', markClippedChains);
onLangChange(() => {
  renderGroupOptions();
  render();
  const exportButton = $('#exportLogs');
  if (exportButton && exportButton.disabled) exportButton.textContent = t('logs.exporting');
});
load();
