/* Shared application shell (2026-11-27 console redesign).

   Every console page imports this module; it injects the deep-purple top bar
   and the fixed left navigation (路由概览 / 决策组管理 / 日志管理 / 决策服务管理 /
   测试 / 模型 / 用户管理), then moves the page's original <body> content into
   <div class="shell-main">.
   Resulting DOM:

     <body data-page="…">
       <header class="top">…</header>
       <div class="shell">
         <aside class="side">…</aside>
         <div class="shell-main">…the page's original content…</div>
       </div>
     </body>

   <script>/<style>/<link>/<template> stay where they are.

   Console identity (open-source accounts): the top bar shows the signed-in
   user (GET /admin/me) with a 用户管理 / 退出 dropdown; the 用户管理 side item
   is admin-only and starts hidden (fail closed — a viewer never sees admin UI
   flash in). When user_auth is off the service identity (role=admin) is shown
   and nothing bounces. In embed mode (?embed=1) the shell keeps the enterprise
   behavior: no top bar and no identity probe — the parent frame owns the
   session. The JEV pill and the search box use real data (GET /admin/jev,
   GET /admin/trees); any failure only leaves a neutral, honest state — no
   invented environment, version or status. */
import { api, consoleHref } from './api.js';
import { LANG, onLangChange, setLang, t, tf } from './i18n.js';

/* 主站以同源 iframe 嵌入时（?embed=1）不画原顶栏：侧栏四项与页面内容照常，
   纵向高度交给 iframe viewport（布局见 shared.css 的 body.is-embedded 规则）。 */
const EMBED = new URLSearchParams(window.location.search).get('embed') === '1';
document.body.classList.toggle('is-embedded', EMBED);

/* embed 模式必须跨页面保持：侧栏与页面内的相对 .html 链接不带查询串，
   直接跳转会丢掉 ?embed=1，iframe 里就会重新长出原顶栏。点击阶段统一补参数
   （href 属性保持原样，独立的 Console 不受影响；同源 .html 才处理）。 */
if (EMBED) {
  document.addEventListener('click', event => {
    const link = event.target && event.target.closest
      ? event.target.closest('a[href]') : null;
    if (!link || event.defaultPrevented || event.button !== 0 ||
        event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return;
    let target;
    try { target = new URL(link.getAttribute('href'), window.location.href); } catch (error) { return; }
    if (target.origin !== window.location.origin) return;
    if (!/\.html$/.test(target.pathname)) return;
    if (target.searchParams.get('embed') === '1') return;
    target.searchParams.set('embed', '1');
    link.setAttribute('href', target.toString());
  }, true);
}

const PAGE = document.body.dataset.page || '';
const NAV_PAGE = resolveNavPage(PAGE);

/* Page → highlighted side-navigation item. data-page wins; the path is a
   fallback for pages that do not set it yet. routing is the canvas opened from
   the decision-group list, so it highlights 决策组管理 as well. */
function resolveNavPage(page) {
  if (page === 'routing' || page === 'decisions') return 'decisions';
  if (page === 'logs') return 'logs';
  if (page === 'jev') return 'jev';
  if (page === 'test') return 'test';
  if (page === 'models') return 'models';
  if (page === 'users') return 'users';
  if (page === 'overview' || page === 'index') return 'overview';
  const path = (window.location.pathname || '').split('/').pop() || '';
  if (path === 'routing.html' || path === 'decisions.html') return 'decisions';
  if (path === 'logs.html') return 'logs';
  if (path === 'jev.html') return 'jev';
  if (path === 'test.html') return 'test';
  if (path === 'models.html') return 'models';
  if (path === 'users.html') return 'users';
  if (path === 'index.html' || path === '') return 'overview';
  return '';
}

const SIDE_ITEMS = [
  {
    key: 'overview', href: 'index.html', label: 'nav.overview',
    icon: '<svg viewBox="0 0 16 16" aria-hidden="true">' +
      '<rect x="2.2" y="2.2" width="5" height="5" rx="1.2"/>' +
      '<rect x="8.8" y="2.2" width="5" height="5" rx="1.2"/>' +
      '<rect x="2.2" y="8.8" width="5" height="5" rx="1.2"/>' +
      '<rect x="8.8" y="8.8" width="5" height="5" rx="1.2"/></svg>',
  },
  {
    key: 'decisions', href: 'decisions.html', label: 'nav.decisions',
    icon: '<svg viewBox="0 0 16 16" aria-hidden="true">' +
      '<circle cx="8" cy="3.1" r="1.7"/><circle cx="3.4" cy="12.4" r="1.7"/>' +
      '<circle cx="12.6" cy="12.4" r="1.7"/>' +
      '<path d="M8 4.8v3.3M8 8.1H3.4v2.6M8 8.1h4.6v2.6"/></svg>',
  },
  {
    key: 'logs', href: 'logs.html', label: 'nav.logsNav',
    icon: '<svg viewBox="0 0 16 16" aria-hidden="true">' +
      '<path d="M4 2.6h6.2L13 5.4v8H4z"/><path d="M10 2.8v2.8h2.8"/>' +
      '<path d="M6.2 8.2h4.6M6.2 10.6h4.6"/></svg>',
  },
  {
    key: 'jev', href: 'jev.html', label: 'nav.jevNav',
    icon: '<svg viewBox="0 0 16 16" aria-hidden="true">' +
      '<circle cx="8" cy="8" r="5.6"/><path d="M8 5.2v3l2 1.4"/></svg>',
  },
  {
    key: 'test', href: 'test.html', label: 'nav.test',
    icon: '<svg viewBox="0 0 16 16" aria-hidden="true">' +
      '<path d="M2.5 3.2h11v7.2H8.2l-3.5 2.7v-2.7H2.5z"/>' +
      '<path d="M5.3 6.8h5.4"/></svg>',
  },
  {
    key: 'models', href: 'models.html', label: 'nav.models',
    icon: '<svg viewBox="0 0 16 16" aria-hidden="true">' +
      '<path d="M8 1.9l5.3 3v6.2l-5.3 3-5.3-3V4.9z"/>' +
      '<path d="M2.7 4.9L8 7.9l5.3-3M8 7.9v6.1"/></svg>',
  },
  {
    key: 'users', href: 'users.html', label: 'nav.users', adminOnly: true,
    icon: '<svg viewBox="0 0 16 16" aria-hidden="true">' +
      '<circle cx="8" cy="5.2" r="2.5"/>' +
      '<path d="M3.4 13.4c.5-2.3 2.4-3.6 4.6-3.6s4.1 1.3 4.6 3.6"/></svg>',
  },
];

/* Searchable destinations. Decision groups come from the real GET /admin/trees
   (loaded lazily on first focus) and open the canvas with ?tree=<id>. */
const SEARCH_PAGES = [
  { href: 'index.html', label: 'nav.overview' },
  { href: 'decisions.html', label: 'nav.decisions' },
  { href: 'logs.html', label: 'nav.logsNav' },
  { href: 'jev.html', label: 'nav.jevNav' },
  { href: 'test.html', label: 'nav.test' },
  { href: 'models.html', label: 'nav.models' },
  { href: 'users.html', label: 'nav.users' },
];

/* Shell state (declared before buildShell runs; module-level let/const are in
   the temporal dead zone until their declaration executes). */
let envHost = '';
let jevState = { ready: false, service: null };
let searchTrees = null;
let searchActive = -1;
let searchResults = [];
let barRef = null;
/* Signed-in identity (GET /admin/me); null until the probe answers or fails.
   Everything identity-driven stays hidden while it is null (fail closed). */
let me = null;

buildShell();

function createTopBar() {
  const bar = document.createElement('header');
  bar.className = 'top';
  bar.innerHTML = `
    <a class="brand" href="index.html" aria-label="RoutePilot">
      <span class="mark" aria-hidden="true">SR</span>
      <span class="brand-name" data-i18n="shell.brand"></span>
    </a>
    <span class="product-switch" data-i18n-title="shell.product">
      <span class="ps-name" data-i18n="shell.product"></span>
      <span class="ps-caret" aria-hidden="true">⌄</span>
    </span>
    <span class="top-spacer"></span>
    <div class="top-search" id="topSearchWrap">
      <svg class="ts-ic" viewBox="0 0 16 16" aria-hidden="true">
        <circle cx="7" cy="7" r="4"/><path d="M10 10l3.4 3.4"/>
      </svg>
      <input id="topSearch" type="search" autocomplete="off" spellcheck="false"
             role="combobox" aria-expanded="false" aria-controls="topSearchPop"
             data-i18n-placeholder="shell.search" data-i18n-title="shell.searchHint">
      <kbd class="top-kbd" aria-hidden="true">K</kbd>
      <div class="search-pop" id="topSearchPop" role="listbox" hidden></div>
    </div>
    <span class="pill top-env" id="envPill">
      <span class="dot" aria-hidden="true"></span><span id="envHost"></span>
    </span>
    <span class="pill top-jev is-off" id="jevPill">
      <span class="dot" aria-hidden="true"></span><span id="jevText"></span>
    </span>
    <span class="userbox" id="userBox" hidden>
      <button type="button" class="user-trigger" id="userTrigger"
              aria-haspopup="true" aria-expanded="false">
        <span class="u-ico" aria-hidden="true">👤</span>
        <span class="pill user-email" id="userEmail"></span>
        <span class="pill" id="userRole"></span>
        <span class="u-caret" aria-hidden="true">▾</span>
      </button>
      <div class="usermenu" id="userMenu" hidden>
        <a href="users.html" id="menuUsers" data-i18n="nav.users" hidden></a>
        <button type="button" id="logoutBtn" data-i18n="nav.logout"></button>
      </div>
    </span>
    <span class="langtog">
      <button type="button" data-lang="zh">中文</button>
      <button type="button" data-lang="en">EN</button>
    </span>`;
  return bar;
}

function createSideBar() {
  const side = document.createElement('aside');
  side.className = 'side';
  side.innerHTML = `
    <div class="side-title" data-i18n="shell.sideTitle"></div>
    <nav class="side-nav">${SIDE_ITEMS.map(item => `
      <a class="side-item${item.key === NAV_PAGE ? ' on' : ''}"
         href="${item.href}"${item.key === NAV_PAGE ? ' aria-current="page"' : ''}${item.adminOnly ? ' data-admin-only hidden' : ''}>
        <span class="si-ic">${item.icon}</span>
        <span class="si-label" data-i18n="${item.label}"></span>
      </a>`).join('')}
    </nav>`;
  return side;
}

function buildShell() {
  const bar = EMBED ? null : createTopBar();
  const side = createSideBar();
  const main = document.createElement('div');
  main.className = 'shell-main';
  const shell = document.createElement('div');
  shell.className = 'shell';
  shell.append(side, main);

  /* Page content keeps its existing markup; only the shell wrappers are new.
     Script / style / link / template nodes stay direct body children so the
     single module entry contract is untouched. */
  const KEEP = new Set(['SCRIPT', 'STYLE', 'LINK', 'TEMPLATE']);
  Array.from(document.body.childNodes).forEach(node => {
    if (node.nodeType === 1 && KEEP.has(node.tagName)) return;
    main.appendChild(node);
  });
  if (bar) document.body.append(bar);
  document.body.append(shell);

  if (bar) {
    barRef = bar;
    bindLang(bar);
    bindSearch(bar);
    paintEnv(bar);
    paintJev(bar);
  }
  sideInView(side);

  /* 模块在 </body> 前加载，DOM 已就绪：先同步画一次首屏文案。 */
  setLang(LANG);
}

/* ── language toggle ─────────────────────────────────────────────── */
function bindLang(bar) {
  bar.querySelectorAll('.langtog button').forEach(button => {
    button.addEventListener('click', () => setLang(button.dataset.lang));
  });
}

/* ── environment pill: the real host, never a hard-coded “production” ── */
function paintEnv(bar) {
  const pill = bar.querySelector('#envPill');
  const host = bar.querySelector('#envHost');
  if (!pill || !host) return;
  envHost = window.location.host || window.location.hostname || 'local';
  host.textContent = envHost;
  pill.title = tf('shell.envTitle', { host: envHost });
}

/* ── JEV pill: real service.id + model from GET /admin/jev, else 未配置 ── */
function paintJev(bar) {
  const pill = bar.querySelector('#jevPill');
  const text = bar.querySelector('#jevText');
  if (!pill || !text) return;
  const service = jevState.service;
  pill.classList.toggle('is-off', !service);
  if (service) {
    const name = service.model ? service.id + ' · ' + service.model : String(service.id);
    text.textContent = name;
    pill.title = tf('shell.jevTitle', { service: name }) + ' · ' + t('shell.jevConfigured');
  } else {
    text.textContent = t('shell.jevUnconfigured');
    pill.title = tf('shell.jevTitle', { service: t('shell.jevUnconfigured') });
  }
}
function initJev(bar) {
  api.get('/admin/jev').then(body => {
    const services = body && Array.isArray(body.services) ? body.services : [];
    jevState = { ready: true, service: services[0] || null };
    paintJev(bar);
  }).catch(() => {
    jevState = { ready: true, service: null };
    paintJev(bar);
  });
}

/* ── console identity (open-source accounts): user chip + admin-only items ── */
function paintUser() {
  const box = document.getElementById('userBox');
  const menuUsers = document.getElementById('menuUsers');
  const email = document.getElementById('userEmail');
  const role = document.getElementById('userRole');
  if (!box || !email || !role) return;
  if (!me) { box.hidden = true; return; }
  const name = me.email || t('nav.service');
  email.textContent = name;
  email.title = name;
  role.textContent = me.role === 'admin' ? t('users.roleAdmin') : t('users.roleViewer');
  role.classList.toggle('indigo', me.role === 'admin');
  box.hidden = false;
  const admin = me.role === 'admin';
  if (menuUsers) menuUsers.hidden = !admin;
  /* 用户管理侧栏项只给 admin：身份未知前保持 hidden（fail closed）。 */
  document.querySelectorAll('.side-item[data-admin-only]').forEach(item => {
    item.hidden = !admin;
  });
}

function toggleUserMenu(open) {
  const menu = document.getElementById('userMenu');
  const trigger = document.getElementById('userTrigger');
  if (!menu || !trigger) return;
  const show = open == null ? menu.hidden : open;
  menu.hidden = !show;
  trigger.setAttribute('aria-expanded', show ? 'true' : 'false');
}

function initUser() {
  const trigger = document.getElementById('userTrigger');
  if (trigger) trigger.addEventListener('click', event => {
    event.stopPropagation();
    toggleUserMenu();
  });
  document.addEventListener('click', event => {
    if (!event.target.closest('.userbox')) toggleUserMenu(false);
  });
  document.addEventListener('keydown', event => {
    if (event.key === 'Escape') toggleUserMenu(false);
  });
  const logout = document.getElementById('logoutBtn');
  if (logout) logout.addEventListener('click', async () => {
    logout.disabled = true;
    try { await api.logout(); } catch (error) { api.setToken(''); }
    window.location.href = consoleHref('login.html');
  });
  api.me().then(data => { me = data; paintUser(); }).catch(() => {
    /* 401 → api.js 已清令牌并处理跳转（embed 下只通知父页面）；其他失败
       保持顶栏原样（无用户芯片），不伪造身份。 */
  });
}

/* ── search: pages + real decision groups, K focuses the box ──────── */
function bindSearch(bar) {
  const wrap = bar.querySelector('#topSearchWrap');
  const input = bar.querySelector('#topSearch');
  const pop = bar.querySelector('#topSearchPop');
  if (!wrap || !input || !pop) return;

  const close = () => {
    pop.hidden = true;
    searchActive = -1;
    input.setAttribute('aria-expanded', 'false');
  };
  const open = () => {
    renderSearch(input.value);
    input.setAttribute('aria-expanded', 'true');
  };
  const choose = index => {
    const hit = searchResults[index];
    if (!hit) return;
    window.location.href = consoleHref(hit.href);
  };
  const renderSearch = query => {
    const q = String(query || '').trim().toLowerCase();
    const pages = SEARCH_PAGES
      .map(item => ({ href: item.href, label: t(item.label), kind: 'page' }))
      .filter(item => !q || item.label.toLowerCase().includes(q) ||
        item.href.toLowerCase().includes(q));
    const trees = (searchTrees || [])
      .map(tree => ({
        href: 'routing.html?tree=' + encodeURIComponent(tree.id),
        label: tree.name || tree.id,
        sub: tree.id,
        kind: 'tree',
      }))
      .filter(item => !q || String(item.label).toLowerCase().includes(q) ||
        String(item.sub).toLowerCase().includes(q));
    searchResults = pages.concat(trees).slice(0, 12);
    searchActive = searchResults.length ? 0 : -1;
    if (!searchResults.length) {
      pop.innerHTML = `<div class="search-empty">${escapeHtml(t('shell.searchEmpty'))}</div>`;
    } else {
      const pageItems = searchResults.filter(item => item.kind === 'page');
      const treeItems = searchResults.filter(item => item.kind === 'tree');
      let index = 0;
      pop.innerHTML = [
        pageItems.length ? `<div class="search-group">${escapeHtml(t('shell.searchPages'))}</div>` : '',
        ...pageItems.map(item => searchRow(item, index++)),
        treeItems.length ? `<div class="search-group">${escapeHtml(t('shell.searchTrees'))}</div>` : '',
        ...treeItems.map(item => searchRow(item, index++)),
      ].join('');
    }
    pop.querySelectorAll('[data-search-index]').forEach(el => {
      el.addEventListener('mousedown', event => {
        event.preventDefault();
        choose(Number(el.dataset.searchIndex));
      });
    });
    markSearchActive();
    pop.hidden = false;
  };
  const markSearchActive = () => {
    pop.querySelectorAll('.search-item').forEach((el, i) =>
      el.classList.toggle('on', i === searchActive));
  };
  const move = delta => {
    if (!searchResults.length) return;
    searchActive = (searchActive + delta + searchResults.length) % searchResults.length;
    markSearchActive();
  };

  input.addEventListener('focus', () => {
    if (searchTrees === null) {
      searchTrees = [];
      api.get('/admin/trees').then(body => {
        searchTrees = body && Array.isArray(body.trees) ? body.trees : [];
        if (document.activeElement === input && !pop.hidden) renderSearch(input.value);
      }).catch(() => { searchTrees = []; });
    }
    open();
  });
  input.addEventListener('input', () => open());
  input.addEventListener('keydown', event => {
    if (event.key === 'ArrowDown') { event.preventDefault(); move(1); }
    else if (event.key === 'ArrowUp') { event.preventDefault(); move(-1); }
    else if (event.key === 'Enter') { event.preventDefault(); choose(searchActive); }
    else if (event.key === 'Escape') { event.preventDefault(); input.blur(); close(); }
  });
  document.addEventListener('click', event => {
    if (!wrap.contains(event.target)) close();
  });
  document.addEventListener('keydown', event => {
    if (event.key === 'Escape') { close(); return; }
    if (event.key.toLowerCase() !== 'k' || event.metaKey || event.ctrlKey || event.altKey) return;
    const target = event.target;
    if (target && (target.isContentEditable ||
      /^(INPUT|TEXTAREA|SELECT)$/.test(target.tagName))) return;
    event.preventDefault();
    input.focus();
  });
}

function searchRow(item, index) {
  const sub = item.kind === 'tree' && item.sub && item.sub !== item.label
    ? `<span class="sr-sub">${escapeHtml(item.sub)}</span>` : '';
  return `<button type="button" class="search-item" role="option" data-search-index="${index}">
    <span class="sr-label">${escapeHtml(item.label)}</span>${sub}</button>`;
}

function escapeHtml(value) {
  return String(value == null ? '' : value)
    .replace(/[&<>"]/g, c => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;' }[c]));
}

/* ── keep the current side item in view when the side nav scrolls ── */
function sideInView(side) {
  requestAnimationFrame(() => {
    const current = side.querySelector('.side-item.on');
    if (!current) return;
    const nav = side.querySelector('.side-nav');
    if (!nav || nav.scrollWidth <= nav.clientWidth) return;
    const box = nav.getBoundingClientRect();
    nav.scrollLeft += current.getBoundingClientRect().left - box.left - 8;
  });
}

onLangChange(() => {
  paintEnv(barRef || document);
  paintJev(barRef || document);
  paintUser();
  const input = document.getElementById('topSearch');
  const pop = document.getElementById('topSearchPop');
  if (input && pop && !pop.hidden) input.dispatchEvent(new Event('input'));
});

/* embed 模式没有顶栏：身份芯片与用户管理入口都不画（父页面负责会话）。 */
if (barRef) {
  initJev(barRef);
  initUser();
}
