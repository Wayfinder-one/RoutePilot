/* 决策服务列表页（与「决策管理 / 日志管理」同构：列表 → 点行进入配置页）。
   ------------------------------------------------------------------
   数据是 Core 托管的目录投影（`GET /admin/jev`，Console 显式代理）：每行带
   `referenced_trees`（Core 计算的引用图数量），因此列表能直接展示「引用图」
   并在有引用时禁用删除，不需要逐行再请求影响预览。

   交互：整行可点 / 回车进入配置页；删除只允许零引用（服务端 409 也兜底）；
   搜索按 id 与模型过滤；空态区分「目录为空」与「没有匹配」。
   ------------------------------------------------------------------ */
import { apiErrText, consoleHref, esc } from './api.js';
import { onLangChange, registerI18n, t, tf } from './i18n.js';

const LIST_I18N = {
  zh: {
    'jev.searchPlaceholder': '搜索服务 ID / 模型',
    'jev.refresh': '刷新',
    'jev.loading': '正在加载服务目录…',
    'jev.col.id': '服务 ID',
    'jev.col.model': '模型',
    'jev.col.key': 'Key',
    'jev.col.window': '窗口（输入 / 上下文）',
    'jev.col.timeout': '超时',
    'jev.col.refs': '引用图',
    'jev.col.actions': '操作',
    'jev.emptyTitle': '还没有决策服务',
    'jev.emptyHint': '点右上「新增决策服务」，用 token-factory 的 Key 建一个。',
    'jev.noMatchTitle': '没有匹配的服务',
    'jev.noMatchHint': '换个关键词，或清空搜索框。',
    'jev.meta': '共 {total} 个服务 · 目录 revision {revision}',
    'jev.metaFiltered': '匹配 {shown} / {total} 个服务',
    'jev.refsNone': '未引用',
    'jev.refsSome': '{count} 张',
    'jev.open': '配置',
    'jev.deleteBlocked': '仍有决策图引用，不能删除',
    'jev.confirmDelete': '删除决策服务 {id}？此操作会写入 Core 的目录文件。',
    'jev.deleteFailed': '删除失败：{err}',
    'jev.loadFailed': '目录加载失败：{err}',
    'jev.source': '配置来源：Core 托管的 jev-services.json（Console 无持久状态）。',
  },
  en: {
    'jev.searchPlaceholder': 'Search service ID / model',
    'jev.refresh': 'Refresh',
    'jev.loading': 'Loading the service directory…',
    'jev.col.id': 'Service ID',
    'jev.col.model': 'Model',
    'jev.col.key': 'Key',
    'jev.col.window': 'Window (input / context)',
    'jev.col.timeout': 'Timeout',
    'jev.col.refs': 'Graphs',
    'jev.col.actions': 'Actions',
    'jev.emptyTitle': 'No decision services yet',
    'jev.emptyHint': 'Use "New decision service" above and pick a token-factory key.',
    'jev.noMatchTitle': 'No matching service',
    'jev.noMatchHint': 'Try another keyword, or clear the search box.',
    'jev.meta': '{total} services · catalog revision {revision}',
    'jev.metaFiltered': '{shown} of {total} services',
    'jev.refsNone': 'none',
    'jev.refsSome': '{count}',
    'jev.open': 'Configure',
    'jev.deleteBlocked': 'Referenced by decision graphs; cannot delete',
    'jev.confirmDelete': 'Delete decision service {id}? This writes the Core catalog file.',
    'jev.deleteFailed': 'Delete failed: {err}',
    'jev.loadFailed': 'Could not load the directory: {err}',
    'jev.source': 'Source: the Core-managed jev-services.json (the console keeps no state).',
  },
};
registerI18n(LIST_I18N);

const dom = {};
let actions = {};
let catalog = { services: [], revision: '' };
let query = '';
let loaded = false;

function $(id) {
  return document.getElementById(id);
}

function detailHref(id) {
  return consoleHref('jev-detail.html?id=' + encodeURIComponent(id));
}

function serviceMatches(service) {
  if (!query) return true;
  const needle = query.toLowerCase();
  return String(service.id || '').toLowerCase().includes(needle)
    || String(service.model || '').toLowerCase().includes(needle);
}

function renderRows() {
  const rows = catalog.services.filter(serviceMatches);
  dom.rows.innerHTML = rows.map(service => {
    const refs = Number(service.referenced_trees) || 0;
    const refsText = refs
      ? tf('jev.refsSome', { count: refs }) : t('jev.refsNone');
    const blocked = refs > 0;
    return `<tr data-jev-service-id="${esc(service.id)}" tabindex="0">
      <td><span class="jev-svc-id">${esc(service.id)}</span></td>
      <td><span class="jev-svc-model">${esc(service.model || '')}</span></td>
      <td><span class="jev-mono">#${esc(service.token_id == null ? '—' : service.token_id)}</span></td>
      <td><span class="jev-mono">${esc(service.input_tokens)} / ${esc(service.context_tokens)}</span></td>
      <td><span class="jev-mono">${esc(service.timeout_seconds)}s</span></td>
      <td class="jev-col-num"><span class="jev-refs${blocked ? ' is-on' : ''}">${esc(refsText)}</span></td>
      <td class="jev-col-actions"><div class="jev-row-actions">
        <a href="${detailHref(service.id)}" data-open-service="${esc(service.id)}">${esc(t('jev.open'))}</a>
        <button type="button" class="jev-row-del" data-delete-service="${esc(service.id)}"
          ${blocked ? `disabled title="${esc(t('jev.deleteBlocked'))}"` : ''}>${esc(t('jev.delete'))}</button>
      </div></td></tr>`;
  }).join('');

  const none = rows.length === 0;
  dom.tableWrap.hidden = none;
  dom.empty.hidden = !none;
  if (none) {
    const emptyDir = catalog.services.length === 0;
    dom.emptyTitle.textContent = t(emptyDir ? 'jev.emptyTitle' : 'jev.noMatchTitle');
    dom.emptyHint.textContent = t(emptyDir ? 'jev.emptyHint' : 'jev.noMatchHint');
  }
  const total = catalog.services.length;
  dom.meta.textContent = query
    ? tf('jev.metaFiltered', { shown: rows.length, total })
    : tf('jev.meta', { total, revision: String(catalog.revision).slice(0, 8) });
}

function renderLoading() {
  dom.loading.hidden = loaded;
  if (!loaded) {
    dom.tableWrap.hidden = true;
    dom.empty.hidden = true;
  }
}

async function reload() {
  loaded = false;
  renderLoading();
  try {
    const body = await actions.listServices();
    catalog = { services: body.services || [], revision: body.revision || '' };
    loaded = true;
    renderLoading();
    renderRows();
  } catch (error) {
    loaded = true;
    renderLoading();
    catalog = { services: [], revision: '' };
    dom.rows.innerHTML = '';
    dom.tableWrap.hidden = true;
    dom.empty.hidden = false;
    dom.emptyTitle.textContent = t('jev.loadFailed', { err: '' }).replace(/[：:]\s*$/, '');
    dom.emptyHint.textContent = apiErrText(error);
    dom.meta.textContent = '';
  }
}

async function deleteService(id) {
  if (!window.confirm(tf('jev.confirmDelete', { id }))) return;
  try {
    await actions.deleteService(id, catalog.revision);
    await reload();
  } catch (error) {
    const detail = error && error.detail;
    if (error && error.status === 409 && detail && Array.isArray(detail.graphs)) {
      window.alert(t('jev.deleteBlocked') + '\n' + detail.graphs
        .map(row => row.id).join(', '));
      return;
    }
    window.alert(tf('jev.deleteFailed', { err: apiErrText(error) }));
  }
}

export function initJevListView(api) {
  actions = api;
  dom.rows = $('jevRows');
  dom.tableWrap = $('jevTableWrap');
  dom.empty = $('jevEmpty');
  dom.emptyTitle = $('jevEmptyTitle');
  dom.emptyHint = $('jevEmptyHint');
  dom.loading = $('jevLoading');
  dom.meta = $('jevMeta');
  dom.search = $('jevSearch');
  dom.refresh = $('jevRefresh');
  dom.new = $('jevNew');
  if (!dom.rows || !dom.new) return;

  const title = 'RoutePilot · ' + t('nav.jevNav');
  if (document.title !== title) document.title = title;

  dom.new.addEventListener('click', () => {
    window.location.href = consoleHref('jev-detail.html');
  });
  dom.refresh.addEventListener('click', () => { reload(); });
  dom.search.addEventListener('input', () => {
    query = dom.search.value.trim();
    if (loaded) renderRows();
  });

  /* 行点击进入配置页；行内操作按钮/链接自己处理，不触发整行跳转。 */
  dom.rows.addEventListener('click', event => {
    const del = event.target.closest('[data-delete-service]');
    if (del) {
      deleteService(del.getAttribute('data-delete-service'));
      return;
    }
    if (event.target.closest('[data-open-service]')) return;
    const row = event.target.closest('[data-jev-service-id]');
    if (row) window.location.href = detailHref(row.getAttribute('data-jev-service-id'));
  });
  dom.rows.addEventListener('keydown', event => {
    if (event.key !== 'Enter' && event.key !== ' ') return;
    if (event.target.closest('[data-delete-service]')) return;
    const row = event.target.closest('[data-jev-service-id]');
    if (!row) return;
    event.preventDefault();
    window.location.href = detailHref(row.getAttribute('data-jev-service-id'));
  });

  onLangChange(() => {
    if (loaded) renderRows();
  });

  reload();
}

/* 单入口纪律（jev-list.js 是唯一 <script type="module">）。 */
export const JEV_LIST_ENTRY = 'jev-list.js';
