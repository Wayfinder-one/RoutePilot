/* RoutePilot console · 路由概览（2026-11-27 控制台改版）

   数据全部来自真实管理面，绝不渲染设计图示例数据：
   - GET /admin/overview → window / summary / hourly / models / trees
     （后端聚合同一批「当前缓存窗口」，缺失字段为 null；
       summary.jev_last 是 JEV 模型健康判定源：最近一次调用成功/失败）
   - GET /admin/trees    → 活跃决策组表、环形图组名与「已启用 N / 共 M」
   - GET /admin/jev      → JEV 卡的服务名与配置状态（真实 service.id · model）
   任何请求失败或字段缺失都降级为 — / 空态，不弹错误框；页面不 mock 数据。
   SVG（双轴趋势线 + 决策组占比环形图）是内联手绘，不引图表库。 */
import { api, esc } from './api.js';
import { LANG, onLangChange, t, tf } from './i18n.js';
import './nav.js';

const $ = selector => document.querySelector(selector);
const TOP_N = 5;
const GROUP_COLORS = ['#6d5dd3', '#10b981', '#f59e0b', '#3b82f6', '#14b8a6', '#ec4899', '#8b5cf6'];
const GROUP_TOP_N = 6;
const DONUT_SIZE = 148;
const DONUT_STROKE = 16;
/* 环上百分比标签落在环中心线（半径 66），贴边文字会越出 0..148 的 viewBox 被裁掉。
   viewBox 四周各留 16 单位空白，圆心/半径/dash 数学全部保持 DONUT_SIZE 坐标系不变。 */
const DONUT_PAD = 16;

const state = {
  overview: null,   /* /admin/overview payload, null when unavailable */
  trees: null,      /* t[] from /admin/trees, null when unavailable */
  jev: null,        /* /admin/jev payload, null when unavailable */
  loading: false,
};

/* 最近一轮数据加载完成的本地时刻：页头「更新于」数据源，语言切换重绘不重置。 */
let lastLoadAt = null;

/* ── formatting helpers: null in → em dash out, never a fabricated number ── */
function number(value) {
  return typeof value === 'number' && Number.isFinite(value) ? value : null;
}
function fmtCount(value) {
  const n = number(value);
  if (n == null) return '—';
  return Math.round(n).toLocaleString(LANG === 'zh' ? 'zh-CN' : 'en-US');
}
function fmtMs(value) {
  const n = number(value);
  return n == null ? '—' : n.toFixed(n >= 100 ? 0 : 1) + ' ms';
}
function fmtPercent(value) {
  const n = number(value);
  return n == null ? '—' : n.toFixed(1) + '%';
}
/* route_success_rate 由后端按 0..1 比例返回（实测 1 = 100%）：>1 才当作已是百分比。 */
function fmtRate(value) {
  const n = number(value);
  if (n == null) return '—';
  return (n <= 1 ? n * 100 : n).toFixed(1) + '%';
}
/* Axis maximum rounded up to a readable step, and a compact tick label so a
   fallback axis of 0..1 does not render as 1,1,0,0,0. */
function niceMax(value) {
  if (!(value > 0)) return 1;
  const exponent = Math.pow(10, Math.floor(Math.log10(value)));
  const fraction = value / exponent;
  const step = fraction <= 1 ? 1 : fraction <= 2 ? 2 : fraction <= 4 ? 4 : fraction <= 5 ? 5 : fraction <= 8 ? 8 : 10;
  return step * exponent;
}
function fmtAxis(value) {
  if (value >= 100) return String(Math.round(value));
  if (Number.isInteger(value)) return String(value);
  return String(Number(value.toFixed(2)));
}
/* share may arrive as 0..1 or already as a percentage; count/total is the
   fallback when the backend omits share. */
function sharePercent(share, count, total) {
  const n = number(share);
  if (n != null) return n <= 1 ? n * 100 : n;
  const c = number(count);
  const all = number(total);
  if (c != null && all != null && all > 0) return (c / all) * 100;
  return null;
}

/* ── payload accessors ───────────────────────────────────────────── */
function overview() { return state.overview && typeof state.overview === 'object' ? state.overview : {}; }
function summary() {
  const s = overview().summary;
  return s && typeof s === 'object' ? s : {};
}
function windowLabel() {
  const win = overview().window;
  const limit = win && number(win.ring_limit);
  const kept = win && number(win.ring_size);
  if (limit == null) return t('overview.window');
  return tf('overview.requestsWindow', { kept: kept == null ? '—' : kept, limit: limit });
}
function fmtClock(date) {
  const pad = value => String(value).padStart(2, '0');
  return pad(date.getHours()) + ':' + pad(date.getMinutes()) + ':' + pad(date.getSeconds());
}
function renderUpdatedAt() {
  const el = $('#ovUpdated');
  if (!el) return;
  el.textContent = lastLoadAt
    ? tf('overview.updatedAt', { time: fmtClock(lastLoadAt) })
    : '';
}
function jevServiceLabel() {
  const services = state.jev && Array.isArray(state.jev.services) ? state.jev.services : [];
  const service = services[0];
  if (!service || !service.id) return t('shell.jevUnconfigured');
  return service.model ? service.id + ' · ' + service.model : String(service.id);
}
function enabledTrees() {
  if (!Array.isArray(state.trees)) return [];
  return state.trees.filter(tree => tree && tree.enabled);
}
function treeProjection() {
  const rows = Array.isArray(overview().trees) ? overview().trees : [];
  const map = new Map();
  rows.forEach(row => {
    if (row && row.tree_id != null) map.set(String(row.tree_id), row);
  });
  return map;
}

/* ── render ──────────────────────────────────────────────────────── */
function render() {
  renderUpdatedAt();
  renderKpis();
  renderJevHealth();
  renderTrend();
  renderTopModels();
  renderActiveTrees();
  renderGroups();
}

function renderKpis() {
  const s = summary();
  const win = windowLabel();
  const winShort = t('overview.window');
  const requestCount = number(s.requests);
  setText('#ovKpiRequests', requestCount == null ? '—' : fmtCount(requestCount));
  setText('#ovKpiRequestsSub', windowLabel());

  const trees = Array.isArray(state.trees) ? state.trees : [];
  const enabled = Array.isArray(state.trees) ? enabledTrees().length : null;
  const total = Array.isArray(state.trees) ? trees.length : null;
  const treesSub = enabled == null
    ? '—'
    : tf('overview.kpi.treesSub', { enabled, total, window: winShort });
  setText('#ovKpiTrees', enabled == null ? '—' : fmtCount(enabled));
  setText('#ovKpiTreesSub', treesSub);

  setText('#ovKpiLatency', fmtMs(s.avg_routing_ms));
  setText('#ovKpiLatencySub', tf('overview.kpi.latencySub', { window: winShort }));

  setText('#ovKpiSuccess', fmtRate(s.route_success_rate));
  setText('#ovKpiSuccessSub', tf('overview.kpi.successSub', { window: winShort }));
}

/* ── JEV 模型健康（最近一次调用）────────────────────────────────
   判定只来自 summary.jev_last（后端取「最新一条带 wave 的事件」的最后一个
   wave）与 /admin/jev 目录：最近一次调用成功 = 健康，失败 = ERROR，没有调用 = —。
   不再用窗口失败计数：历史失败不应把之后已经恢复的服务一直标红。
   目录加载失败 / 未配置优先：没有目录就无法把状态诚实归因到具名服务。
   目录请求失败 ≠ 未配置：失败降级为 — + 加载失败，绝不编造「未配置」事实。 */
function jevLastCall(s) {
  const last = s.jev_last;
  if (!last || typeof last !== 'object' || typeof last.failed !== 'boolean') return null;
  return last;
}
/* 事件 ts 是带时区的 ISO 字符串；渲染成本地 HH:MM:SS，不可解析时退回 —。 */
function fmtEventClock(value) {
  const parsed = Date.parse(String(value == null ? '' : value));
  return Number.isFinite(parsed) ? fmtClock(new Date(parsed)) : '—';
}
function renderJevHealth() {
  const card = $('.ov-kpi[data-kpi="jev"]');
  const value = $('#ovKpiJev');
  const sub = $('#ovKpiJevSub');
  if (!card || !value || !sub) return;
  const s = summary();
  const calls = number(s.jev_calls);
  const last = jevLastCall(s);
  const configured = !!(state.jev && Array.isArray(state.jev.services)
    && state.jev.services.some(item => item && item.id));
  card.classList.remove('is-healthy', 'is-error', 'is-muted');
  if (!state.jev) {
    card.classList.add('is-muted');
    value.textContent = '—';
    sub.textContent = t('overview.jev.loadFailSub');
  } else if (!configured) {
    card.classList.add('is-muted');
    value.textContent = t('shell.jevUnconfigured');
    sub.textContent = t('overview.jev.unconfiguredSub');
  } else if (last && last.failed) {
    card.classList.add('is-error');
    value.textContent = 'ERROR';
    sub.textContent = tf('overview.jev.failSub', {
      service: jevServiceLabel(), time: fmtEventClock(last.ts),
    });
  } else if (last) {
    card.classList.add('is-healthy');
    value.textContent = t('overview.jev.ok');
    sub.textContent = tf('overview.jev.okSub', {
      service: jevServiceLabel(), time: fmtEventClock(last.ts),
    });
  } else if (calls === 0) {
    card.classList.add('is-muted');
    value.textContent = '—';
    sub.textContent = tf('overview.jev.noCallsSub', { service: jevServiceLabel() });
  } else {
    /* 有调用计数却缺 jev_last（旧后端/降级 payload）：不知道最近一次结果，不能推断健康。 */
    card.classList.add('is-muted');
    value.textContent = '—';
    sub.textContent = t('overview.jev.unknownSub');
  }
}

function setText(selector, value) {
  const el = $(selector);
  if (el) el.textContent = value;
}

/* ── hourly trend (inline SVG, dual axis, gaps for missing hours) ── */
function hourStart(ts) {
  const date = new Date(ts);
  date.setMinutes(0, 0, 0);
  return date.getTime();
}
function hourlySeries() {
  const rows = Array.isArray(overview().hourly) ? overview().hourly : [];
  const byHour = new Map();
  rows.forEach(row => {
    if (!row || !row.hour) return;
    const parsed = Date.parse(String(row.hour) + ':00');
    if (!Number.isFinite(parsed)) return;
    const key = hourStart(parsed);
    const count = number(row.count);
    const fallback = number(row.fallback);
    if (count == null && fallback == null) return;
    byHour.set(key, { count, fallback });
  });
  const keys = Array.from(byHour.keys()).sort((a, b) => a - b);
  if (!keys.length) return [];
  /* Continuous hour axis: retained sample hours keep their point, hours with no
     retained sample stay null so the line leaves a visible gap (never zero). */
  let start = keys[0];
  const end = keys[keys.length - 1];
  const span = Math.min(Math.round((end - start) / 3600000) + 1, 72);
  if (span > 1) start = end - (span - 1) * 3600000;
  const series = [];
  for (let i = 0; i < span; i += 1) {
    const key = start + i * 3600000;
    const kept = byHour.get(key);
    series.push({ ts: key, count: kept ? kept.count : null, fallback: kept ? kept.fallback : null });
  }
  return series;
}
function hourText(ts, withDate) {
  const date = new Date(ts);
  const pad = value => String(value).padStart(2, '0');
  const hm = pad(date.getHours()) + ':00';
  if (!withDate) return hm;
  return (date.getMonth() + 1) + '/' + date.getDate() + ' ' + hm;
}
function svgLinePath(points) {
  let path = '';
  let pen = false;
  points.forEach(([x, value]) => {
    if (value == null) { pen = false; return; }
    path += (pen ? 'L' : 'M') + x.toFixed(1) + ' ' + value.toFixed(1) + ' ';
    pen = true;
  });
  return path.trim();
}
function svgAreaPath(points, baseY) {
  let path = '';
  let run = [];
  const flush = () => {
    if (!run.length) return;
    path += 'M' + run[0][0].toFixed(1) + ' ' + baseY.toFixed(1) + ' ';
    run.forEach(([x, y]) => { path += 'L' + x.toFixed(1) + ' ' + y.toFixed(1) + ' '; });
    path += 'L' + run[run.length - 1][0].toFixed(1) + ' ' + baseY.toFixed(1) + ' Z ';
    run = [];
  };
  points.forEach(([x, y]) => {
    if (y == null) { flush(); return; }
    run.push([x, y]);
  });
  flush();
  return path.trim();
}
function renderTrend() {
  const host = $('#ovTrend');
  if (!host) return;
  const series = hourlySeries();
  if (!series.length) {
    host.innerHTML = `<div class="ov-empty ov-empty-chart">${esc(t('overview.trendEmpty'))}</div>`;
    return;
  }
  const width = Math.max(320, Math.round(host.clientWidth || 640));
  const height = 232;
  const pad = { l: 40, r: 42, t: 14, b: 28 };
  const plotW = width - pad.l - pad.r;
  const plotH = height - pad.t - pad.b;
  const baseY = pad.t + plotH;
  const requestMax = niceMax(Math.max(0, ...series.map(point => point.count == null ? 0 : point.count)));
  const fallbackMax = niceMax(Math.max(0, ...series.map(point => point.fallback == null ? 0 : point.fallback)));
  const xAt = index => series.length === 1
    ? pad.l + plotW / 2
    : pad.l + (index * plotW) / (series.length - 1);
  const yRequest = value => baseY - (value / requestMax) * plotH;
  const yFallback = value => baseY - (value / fallbackMax) * plotH;
  const requestPoints = series.map((point, index) => [xAt(index), point.count == null ? null : yRequest(point.count)]);
  const fallbackPoints = series.map((point, index) => [xAt(index), point.fallback == null ? null : yFallback(point.fallback)]);

  const ticks = 4;
  let grid = '';
  let leftLabels = '';
  let rightLabels = '';
  for (let i = 0; i <= ticks; i += 1) {
    const y = pad.t + (plotH * i) / ticks;
    grid += `<line class="ov-grid-line" x1="${pad.l}" y1="${y.toFixed(1)}" x2="${(pad.l + plotW).toFixed(1)}" y2="${y.toFixed(1)}"/>`;
    const ratio = 1 - i / ticks;
    leftLabels += `<text class="ov-axis" x="${pad.l - 7}" y="${(y + 3.5).toFixed(1)}" text-anchor="end">${fmtAxis(requestMax * ratio)}</text>`;
    rightLabels += `<text class="ov-axis" x="${pad.l + plotW + 7}" y="${(y + 3.5).toFixed(1)}" text-anchor="start">${fmtAxis(fallbackMax * ratio)}</text>`;
  }

  /* x labels: first / middle / last hour, with the date only when the retained
     samples cross a day boundary. */
  const withDate = new Date(series[0].ts).toDateString() !== new Date(series[series.length - 1].ts).toDateString();
  const xIndexes = Array.from(new Set([0, Math.floor((series.length - 1) / 2), series.length - 1]));
  const xLabels = xIndexes.map(index =>
    `<text class="ov-axis" x="${xAt(index).toFixed(1)}" y="${(height - 8).toFixed(1)}" ` +
    `text-anchor="${index === 0 ? 'start' : index === series.length - 1 ? 'end' : 'middle'}">` +
    `${esc(hourText(series[index].ts, withDate))}</text>`).join('');
  const showDots = series.length <= 24;
  const dots = (points, cls) => showDots
    ? points.map(([x, y]) => y == null ? ''
      : `<circle class="ov-dot ${cls}" cx="${x.toFixed(1)}" cy="${y.toFixed(1)}" r="2.4"/>`).join('')
    : '';
  const label = t('overview.trend') + ' · ' + t('overview.axisRequests') + ' / ' + t('overview.axisFallback');

  host.innerHTML = `
    <div class="ov-legend">
      <span class="ov-legend-item"><i class="ov-swatch req"></i>${esc(t('overview.axisRequests'))}</span>
      <span class="ov-legend-item"><i class="ov-swatch fb"></i>${esc(t('overview.axisFallback'))}</span>
      <span class="ov-legend-hint">${esc(windowLabel())}</span>
    </div>
    <svg class="ov-svg" viewBox="0 0 ${width} ${height}" width="100%" height="${height}"
         role="img" aria-label="${esc(label)}">
      <defs>
        <linearGradient id="ovAreaGrad" x1="0" y1="0" x2="0" y2="1">
          <stop offset="0%" stop-color="#6d5dd3" stop-opacity=".26"/>
          <stop offset="100%" stop-color="#6d5dd3" stop-opacity="0"/>
        </linearGradient>
      </defs>
      ${grid}
      <path class="ov-area" d="${svgAreaPath(requestPoints, baseY)}" fill="url(#ovAreaGrad)"/>
      <path class="ov-line req" d="${svgLinePath(requestPoints)}"/>
      <path class="ov-line fb" d="${svgLinePath(fallbackPoints)}"/>
      ${dots(requestPoints, 'req')}
      ${dots(fallbackPoints, 'fb')}
      ${leftLabels}${rightLabels}${xLabels}
    </svg>`;
}

/* ── hot target models TOP5 ──────────────────────────────────────── */
function renderTopModels() {
  const host = $('#ovTopModels');
  if (!host) return;
  const rows = (Array.isArray(overview().models) ? overview().models : [])
    .filter(row => row && (row.model != null || row.provider != null))
    .slice(0, TOP_N);
  if (!rows.length) {
    host.innerHTML = `<div class="ov-empty">${esc(t('overview.empty'))}</div>`;
    return;
  }
  const total = rows.reduce((sum, row) => sum + (number(row.count) || 0), 0);
  host.innerHTML = rows.map((row, index) => {
    const share = sharePercent(row.share, row.count, total);
    const width = share == null ? 0 : Math.max(2, Math.min(100, share));
    const provider = row.provider == null ? t('overview.unknown') : row.provider;
    return `<div class="ov-rank-item">
      <div class="ov-rank-row">
        <span class="ov-rank-badge r${index + 1}">${index + 1}</span>
        <span class="ov-rank-main">
          <span class="ov-rank-name" title="${esc(row.model || t('overview.unknown'))}">${esc(row.model || t('overview.unknown'))}</span>
          <span class="ov-rank-provider" title="${esc(provider)}">${esc(provider)}</span>
        </span>
        <span class="ov-rank-val">
          <b>${fmtCount(row.count)}</b>
          <span>${share == null ? '—' : fmtPercent(share)}</span>
        </span>
      </div>
      <span class="ov-rank-bar"><i style="width:${width.toFixed(1)}%"></i></span>
    </div>`;
  }).join('');
}

/* ── active decision groups table ────────────────────────────────── */
function renderActiveTrees() {
  const body = $('#ovActiveTrees');
  if (!body) return;
  const proj = treeProjection();
  const trees = enabledTrees();
  const sub = $('#ovTreesSub');
  if (Array.isArray(state.trees) && sub) {
    sub.textContent = tf('overview.activeTreesSub', { enabled: trees.length, total: state.trees.length });
  } else if (sub) {
    sub.textContent = '';
  }
  if (!Array.isArray(state.trees) || !trees.length) {
    body.innerHTML = `<tr><td colspan="5"><div class="ov-empty ov-empty-cell">${esc(t('overview.empty'))}</div></td></tr>`;
    return;
  }
  body.innerHTML = trees.map(tree => {
    const row = proj.get(String(tree.id)) || {};
    const count = number(row.count);
    const failed = number(row.failed);
    const success = count != null && count > 0
      ? fmtPercent(((count - (failed == null ? 0 : failed)) / count) * 100)
      : '—';
    const href = 'routing.html?tree=' + encodeURIComponent(tree.id);
    return `<tr>
      <td>
        <div class="ov-tree-name" title="${esc(tree.name || tree.id)}">${esc(tree.name || tree.id)}</div>
        <div class="ov-tree-id mono" title="${esc(tree.id)}">${esc(tree.id)}</div>
      </td>
      <td class="mono">${count == null ? '—' : fmtCount(count)}</td>
      <td class="mono">${success}</td>
      <td><span class="pill ok"><span class="dot" aria-hidden="true"></span>${esc(t('overview.enabled'))}</span></td>
      <td class="ov-act"><a class="ov-canvas-link" href="${esc(href)}">${esc(t('overview.viewCanvas'))}</a></td>
    </tr>`;
  }).join('');
}

/* ── decision-group share donut ──────────────────────────────────── */
function donutSlices() {
  const rows = (Array.isArray(overview().trees) ? overview().trees : [])
    .map(row => ({
      id: row && typeof row.tree_id === 'string' ? row.tree_id : null,
      count: number(row && row.count) || 0,
    }))
    .sort((a, b) => b.count - a.count);
  if (!rows.length) return { slices: [], total: 0 };
  const total = rows.reduce((sum, row) => sum + row.count, 0);
  const kept = rows.slice(0, GROUP_TOP_N);
  const restCount = rows.slice(GROUP_TOP_N).reduce((sum, row) => sum + row.count, 0);
  const slices = kept.map((row, index) => ({ ...row, color: GROUP_COLORS[index] }));
  if (restCount > 0) {
    slices.push({ id: null, count: restCount,
      color: GROUP_COLORS[GROUP_COLORS.length - 1], other: true });
  }
  return { slices, total };
}

function renderGroups() {
  const host = $('#ovGroups');
  if (!host) return;
  const { slices, total } = donutSlices();
  if (!slices.length) {
    host.innerHTML = `<div class="ov-empty">${esc(t('overview.empty'))}</div>`;
    return;
  }
  const trees = Array.isArray(state.trees) ? state.trees : [];
  const radius = (DONUT_SIZE - DONUT_STROKE) / 2;
  const circumference = 2 * Math.PI * radius;
  let consumed = 0;
  const rings = slices.map(slice => {
    const length = total > 0 ? (slice.count / total) * circumference : 0;
    const circle = `<circle class="ov-donut-slice" cx="${DONUT_SIZE / 2}" cy="${DONUT_SIZE / 2}"
      r="${radius}" stroke="${slice.color}" stroke-dasharray="${length.toFixed(2)} ${(circumference - length).toFixed(2)}"
      stroke-dashoffset="${(-consumed).toFixed(2)}" transform="rotate(-90 ${DONUT_SIZE / 2} ${DONUT_SIZE / 2})"/>`;
    consumed += length;
    return circle;
  }).join('');
  /* 环上百分比只在多分片时叠加；单分片整环一色，百分比留在图例。 */
  let consumedShare = 0;
  const pcts = slices.length > 1 ? slices.map(slice => {
    const share = total > 0 ? slice.count / total : 0;
    const mid = consumedShare + share / 2;
    consumedShare += share;
    if (share < 0.10) return '';
    const angle = mid * 2 * Math.PI - Math.PI / 2;
    const x = DONUT_SIZE / 2 + Math.cos(angle) * radius;
    const y = DONUT_SIZE / 2 + Math.sin(angle) * radius;
    return `<text class="ov-donut-pct" x="${x.toFixed(1)}" y="${y.toFixed(1)}">${fmtPercent(share * 100)}</text>`;
  }).join('') : '';
  const legend = slices.map(slice => {
    const found = slice.id == null ? null
      : trees.find(tree => tree && String(tree.id) === slice.id) || null;
    const label = slice.other ? t('overview.others')
      : slice.id == null ? t('overview.unknown')
      : (found && found.name) || slice.id;
    const share = total > 0 ? (slice.count / total) * 100 : null;
    return `<div class="ov-group-row">
      <span class="ov-group-swatch" style="background:${slice.color}"></span>
      <span class="ov-group-name" title="${esc(label)}">${esc(label)}</span>
      ${found && !found.enabled ? `<span class="ov-group-tag">${esc(t('overview.stoppedTag'))}</span>` : ''}
      <span class="ov-group-val"><b>${fmtCount(slice.count)}</b><span>${share == null ? '—' : fmtPercent(share)}</span></span>
    </div>`;
  }).join('');
  host.innerHTML = `
    <svg class="ov-donut" viewBox="${-DONUT_PAD} ${-DONUT_PAD} ${DONUT_SIZE + 2 * DONUT_PAD} ${DONUT_SIZE + 2 * DONUT_PAD}" role="img"
         aria-label="${esc(t('overview.groups'))}">
      <circle class="ov-donut-track" cx="${DONUT_SIZE / 2}" cy="${DONUT_SIZE / 2}" r="${radius}"/>
      ${rings}${pcts}
      <text class="ov-donut-total" x="${DONUT_SIZE / 2}" y="${DONUT_SIZE / 2 - 7}">${esc(fmtCount(total))}</text>
      <text class="ov-donut-cap" x="${DONUT_SIZE / 2}" y="${DONUT_SIZE / 2 + 11}">${esc(t('overview.kpi.requests'))}</text>
    </svg>
    <div class="ov-group-legend">${legend}</div>`;
}

/* ── load / refresh ─────────────────────────────────────────────── */
async function load() {
  if (state.loading) return;
  state.loading = true;
  /* QA/刷新钩子：进行中为 0，首屏或本次刷新绘制完成后为 1。
     点击刷新时先归零，等待方不会把「上一轮已完成」误当成「本轮已完成」。 */
  document.body.dataset.ovReady = '0';
  const button = $('#ovRefresh');
  if (button) { button.disabled = true; button.setAttribute('aria-busy', 'true'); }
  const [overviewResult, treesResult, jevResult] = await Promise.allSettled([
    api.get('/admin/overview'),
    api.get('/admin/trees'),
    api.get('/admin/jev'),
  ]);
  state.overview = overviewResult.status === 'fulfilled' ? overviewResult.value : null;
  state.trees = treesResult.status === 'fulfilled' && treesResult.value && Array.isArray(treesResult.value.trees)
    ? treesResult.value.trees
    : null;
  state.jev = jevResult.status === 'fulfilled' ? jevResult.value : null;
  /* 页头「更新于」= 最近一次成功完成数据加载的本地时刻：整轮降级（/admin/overview
     失败）不盖新戳，保留上一次成功的时间（首次就失败则留空），不伪造新鲜度。 */
  if (overviewResult.status === 'fulfilled') lastLoadAt = new Date();
  render();
  /* QA hook: the first paint (successful or degraded) is done. */
  document.body.dataset.ovReady = '1';
  if (button) { button.disabled = false; button.removeAttribute('aria-busy'); }
  state.loading = false;
}

function bind() {
  const button = $('#ovRefresh');
  if (button) button.addEventListener('click', () => { load(); });
  let resizeTimer = null;
  window.addEventListener('resize', () => {
    if (resizeTimer) clearTimeout(resizeTimer);
    resizeTimer = setTimeout(() => { renderTrend(); }, 120);
  });
  onLangChange(() => {
    document.title = t('nav.overview') + ' · RoutePilot';
    render();
  });
}

document.title = t('nav.overview') + ' · RoutePilot';
bind();
load();
