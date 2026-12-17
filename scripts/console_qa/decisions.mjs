/* RoutePilot 控制台 QA · 决策组管理列表页（decisions.html：搜索/筛选/分页/新增/删除/打开画布）
   ------------------------------------------------------------------
   本文件只注册用例，不启动服务、不持有页面状态：真实启动、mock、浏览器、管理面
   API 与 teardown 全部由 ../console_qa.mjs 提供（同一进程内单页顺序执行）。
   入口：`node scripts/console_qa/decisions.mjs`（单跑）或由 lead 在
   scripts/console_qa.mjs 的 main() 里 import（全量）。

   用例分两段：
   · decisions-mock:* 用 page.route 固定夹具，覆盖列表/搜索/筛选/分页/空态/错误态/
     新增校验与 payload/删除二次确认/409/中英切换/三种宽度无横向溢出；
   · decisions-live:* 打真实后端（description、DELETE /admin/trees/{id}、
     GET /admin/overview 的 trees 字段）。后端未就绪时用
     `QA_ONLY='decisions-mock' node scripts/console_qa/decisions.mjs` 先跑第一段。

   数据诚实：夹具里的树是 QA 自造结构，只用于验证“页面如实渲染这些字段”；请求列
   永远标「请求（最近窗口）」并注明当前缓存窗口内的决策事件，overview 缺 trees 字段时断言 —。 */

import assert from 'node:assert/strict';
import fsp from 'node:fs/promises';
import os from 'node:os';
import path from 'node:path';
import {
  BASELINE_RUNTIME,
  EXAMPLE_ROOT,
  S1_TEXT,
  TREE_ID,
  api,
  assertIncludes,
  expectHttpStatusError,
  page,
  qaToken,
  routerBase,
  runIfMain,
  test,
  waitFor,
  waitForDecisionLogs,
} from '../console_qa.mjs';
import * as RTGraph from '../../router/console/routing/graph.js';
import * as RTDocument from '../../router/console/routing/document.js';

const SHOT_DIR = path.join(os.tmpdir(), 'smart-router-decisions-qa');
const PAGE_SIZE = 6;

/* ── 通用小工具 ───────────────────────────────────────────── */
const clone = value => JSON.parse(JSON.stringify(value));
const sleep = ms => new Promise(resolve => setTimeout(resolve, ms));

function jsonResponse(body, status = 200) {
  return {
    status,
    contentType: 'application/json; charset=utf-8',
    body: JSON.stringify(body),
  };
}

function treePayload(trees) {
  return { trees, snapshot_revision: 'mock-snapshot', graph_status: {} };
}

/* ── 夹具：8 个决策组，字段与 GET /admin/trees 的真实出参同形 ───────── */
function graphOf(nodes, edges = []) {
  const target = nodes.find(node => node.type === 'target');
  return {
    id: 'root',
    type: 'graph',
    nodes,
    edges,
    error_fallback: target ? target.id : null,
  };
}

function baseTree(id, patch) {
  return {
    id,
    name: '决策组 ' + id,
    description: '',
    root_token_id: 0,
    enabled: false,
    default: false,
    updated_at: '2026-11-27T09:15:00+08:00',
    document_sha256: 'sha-' + id,
    tree_revision: 'rev-' + id,
    root: graphOf([
      { id: 'start', type: 'start' },
      { id: 'target-1', type: 'target', models: [{ model: 'qwen3-8b', reasoning: null }], priority: 1 },
    ]),
    backends: { providers: [], models: [] },
    jev: null,
    jev_window: { input_tokens: 1024, context_tokens: 4096 },
    time_periods: [],
    ...patch,
  };
}

function fixtureTrees() {
  return [
    baseTree('power-priority', {
      name: '电力抢修优先组',
      description: '电力抢修工单的自动分流',
      root_token_id: 2,
      enabled: true,
      default: true,
      updated_at: '2026-11-27T10:00:00+08:00',
      root: graphOf([
        { id: 'start', type: 'start' },
        {
          id: 'capability',
          type: 'question',
          question_type: 'choice',
          instructions: '这条请求需要哪个能力档位？',
          options: [
            { key: 'light', label: '轻量', capability: 'light' },
            { key: 'strong', label: '增强', capability: 'strong' },
          ],
        },
        { id: 'target-1', type: 'target', models: [{ model: 'qwen3-8b', reasoning: null }], priority: 1 },
        {
          id: 'target-2',
          type: 'target',
          models: [
            { model: 'deepseek-v3', reasoning: null },
            { model: 'qwen3-32b', reasoning: null },
          ],
          priority: 2,
        },
      ]),
    }),
    baseTree('contract-review', {
      name: '合同审阅组',
      description: '合同文本审阅与风险提示',
      root_token_id: 4,
      enabled: true,
      updated_at: '2026-11-27T09:50:00+08:00',
    }),
    baseTree('finance-audit-group-7', {
      name: '财务审计组',
      description: '财务单据审计',
      root_token_id: 5,
      updated_at: '2026-11-27T09:40:00+08:00',
    }),
    baseTree('customer-service', {
      name: '客服问答组',
      updated_at: '',
    }),
    baseTree('ops-dispatch', {
      name: '运维调度组',
      description: '运维工单调度',
      root_token_id: 6,
      enabled: true,
      updated_at: '2026-11-27T09:20:00+08:00',
    }),
    baseTree('risk-review', {
      name: '风险复核组',
      description: '高风险请求复核',
      root_token_id: 7,
      updated_at: '2026-11-27T09:10:00+08:00',
    }),
    baseTree('model-bench', {
      name: '模型评测组',
      description: 'AB 评测',
      updated_at: '2026-11-27T09:00:00+08:00',
    }),
    baseTree('legacy-group', {
      name: '历史兼容组',
      description: '旧版本兼容',
      updated_at: '2026-11-27T08:50:00+08:00',
    }),
  ];
}

const OVERVIEW_TREES = {
  trees: [
    { tree_id: 'power-priority', count: 12, failed: 0 },
    { tree_id: 'contract-review', count: 3, failed: 1 },
  ],
};

/* ── page.route mock：GET/POST /admin/trees、GET/DELETE /admin/trees/:id、
      GET /admin/overview。所有 handler 在 finally 里 unroute。 ───────── */
async function installListMock(options = {}) {
  const state = {
    trees: (options.trees || []).map(clone),
    overview: options.overview === undefined ? { trees: [] } : clone(options.overview),
    overviews: options.overviews || null,
    listCalls: 0,
    deletes: [],
    posts: [],
    treeFailures: options.treeFailures || 0,
    deleteResponse: options.deleteResponse || null,
    createResponse: options.createResponse || null,
  };
  const treesPattern = '**/admin/trees';
  const itemPattern = '**/admin/trees/*';
  const overviewPattern = '**/admin/overview';

  const treeHandler = async route => {
    const request = route.request();
    const method = request.method();
    if (method === 'GET') {
      state.listCalls += 1;
      if (state.treeFailures > 0) {
        state.treeFailures -= 1;
        return route.fulfill(jsonResponse({ detail: 'mock tree failure' }, 500));
      }
      return route.fulfill(jsonResponse(treePayload(state.trees)));
    }
    if (method === 'POST') {
      const body = request.postDataJSON();
      state.posts.push(body);
      if (state.createResponse) {
        return route.fulfill(jsonResponse(state.createResponse(body), 201));
      }
      return route.fulfill(jsonResponse({
        tree: { id: body.id || 'mock-created-tree', name: body.name, enabled: false, default: false },
        snapshot_revision: 'mock-snapshot',
      }, 201));
    }
    return route.continue();
  };

  const itemHandler = async route => {
    const request = route.request();
    const method = request.method();
    const id = decodeURIComponent(new URL(request.url()).pathname.split('/').pop());
    if (method === 'GET') {
      const tree = state.trees.find(item => item.id === id);
      return tree
        ? route.fulfill(jsonResponse({ tree }))
        : route.fulfill(jsonResponse({ detail: 'unknown tree ' + id }, 404));
    }
    if (method === 'DELETE') {
      state.deletes.push({ id, body: request.postDataJSON() });
      if (state.deleteResponse) return route.fulfill(state.deleteResponse(state.deletes.length, id));
      state.trees = state.trees.filter(item => item.id !== id);
      return route.fulfill(jsonResponse({ deleted: id }));
    }
    return route.continue();
  };

  const overviewHandler = async route => {
    if (route.request().method() !== 'GET') return route.continue();
    let body = state.overviews
      ? state.overviews[Math.min(state.overviews.length - 1, state.listCalls)]
      : state.overview;
    if (body === undefined) body = { trees: [] };
    return route.fulfill(jsonResponse(body));
  };

  await page.route(treesPattern, treeHandler);
  await page.route(itemPattern, itemHandler);
  await page.route(overviewPattern, overviewHandler);
  return {
    state,
    async stop() {
      await page.unroute(treesPattern, treeHandler);
      await page.unroute(itemPattern, itemHandler);
      await page.unroute(overviewPattern, overviewHandler);
    },
  };
}

/* ── 页面读取助手 ─────────────────────────────────────────── */
async function ensureLang(lang) {
  const expected = lang === 'zh' ? 'zh-CN' : 'en';
  const current = await page.evaluate(() => document.documentElement.lang);
  if (current === expected) return;
  await page.locator('.langtog button[data-lang="' + lang + '"]').click();
  await page.waitForFunction(value => document.documentElement.lang === value, expected, { timeout: 5000 });
}

async function ensureZh() { await ensureLang('zh'); }

async function openDecisionsPage() {
  await page.goto(routerBase + '/console/decisions.html');
  await waitFor(() => {
    const loading = document.getElementById('decisionsLoading');
    return !!loading && loading.hidden === true;
  }, null, { timeout: 20000 });
  await ensureZh();
}

async function rows() {
  return page.evaluate(() => Array.from(document.querySelectorAll('#decisionsBody tr')).map(row => {
    const cells = Array.from(row.children).map(cell => cell.textContent.replace(/\s+/g, ' ').trim());
    const link = row.querySelector('[data-open-tree]');
    const del = row.querySelector('[data-delete-tree]');
    const status = row.querySelector('.dc-status');
    return {
      id: row.dataset.treeId,
      cells,
      openHref: link ? link.getAttribute('href') : '',
      deleteDisabled: del ? del.disabled : null,
      deleteTitle: del ? (del.getAttribute('title') || '') : '',
      statusClass: status ? status.className : '',
    };
  }));
}

async function rowIds() { return (await rows()).map(row => row.id); }
async function headers() {
  return page.evaluate(() => Array.from(document.querySelectorAll('#decisionsTable thead th'))
    .map(th => th.textContent.trim()));
}
async function textOf(id) {
  return page.evaluate(elementId => {
    const element = document.getElementById(elementId);
    return element ? element.textContent.replace(/\s+/g, ' ').trim() : '';
  }, id);
}
async function summaryText() { return textOf('decisionsSummary'); }
async function footerText() { return textOf('decisionsFootText'); }
async function emptyVisible() {
  return page.evaluate(() => {
    const empty = document.getElementById('decisionsEmpty');
    return !!empty && !empty.hidden;
  });
}
async function fillQuery(value, status) {
  await page.locator('#decisionsSearch').fill(value);
  if (status) await page.locator('#decisionsStatus').selectOption(status);
  await page.locator('#decisionsQuery').click();
  await sleep(30);
}

async function clickDeleteFor(id) {
  await page.locator('[data-delete-tree="' + id + '"]').click();
  await page.waitForSelector('#decisionsDeleteModal:not([hidden])', { timeout: 4000 });
}

async function typeDeleteId(value) {
  await page.locator('#ddInput').fill(value);
  await sleep(20);
}

/* ── 真实后端助手（decisions-live 用） ─────────────────────── */
async function raw(method, apiPath, body) {
  const init = { method, headers: {} };
  /* 登录必需的界面：/admin/* 一律要求 Bearer 会话（qaToken 由基座登录后导出）。 */
  init.headers['authorization'] = 'Bearer ' + qaToken;
  if (body !== undefined) {
    init.headers['content-type'] = 'application/json';
    init.body = JSON.stringify(body);
  }
  const response = await fetch(routerBase + apiPath, init);
  let data = null;
  try { data = await response.json(); } catch (error) { /* non-JSON error body */ }
  return { status: response.status, data };
}

async function liveCreatePayload(id, options = {}) {
  /* 空草稿契约（spec §6.2）：新建组不依赖任何模型目录。联调中需要「可启用」的图时
     显式带上示例图（routing/example.json）的四运行字段（渠道指向 QA mock，模型/目标同源）。 */
  const periods = ((await api('GET', '/admin/time-periods')).periods) || [];
  assert.ok(periods.length, 'the QA core.json catalog has no time periods');
  const withRuntime = options.withRuntime !== false;
  const draft = RTDocument.createBlankTree(periods);
  const root = withRuntime ? clone(EXAMPLE_ROOT) : draft.root;
  const payload = RTGraph.collectCanvas(clone({
    name: options.name || '联调决策组',
    description: options.description || '',
    root_token_id: options.root_token_id || 0,
    timezone: draft.timezone,
    sticky: draft.sticky,
    root,
  }));
  assert.ok(BASELINE_RUNTIME, 'bootstrap did not capture the baseline runtime');
  const runtime = clone(BASELINE_RUNTIME);
  if (withRuntime) {
    Object.assign(payload, runtime);
  } else {
    payload.backends = { providers: [], models: [] };
    payload.jev = null;
    payload.jev_window = { input_tokens: 1024, context_tokens: 4096 };
    payload.time_periods = periods;
  }
  payload.description = options.description || '';
  if (id) payload.id = id;
  return payload;
}

async function cleanupTrees(ids) {
  for (const id of ids) {
    try {
      const current = await raw('GET', '/admin/trees/' + encodeURIComponent(id));
      if (current.status !== 200 || !current.data || !current.data.tree) continue;
      if (current.data.tree.enabled) {
        await raw('POST', '/admin/trees/' + encodeURIComponent(id) + '/disable');
      }
      const latest = await raw('GET', '/admin/trees/' + encodeURIComponent(id));
      if (latest.status !== 200 || !latest.data || !latest.data.tree) continue;
      await raw('DELETE', '/admin/trees/' + encodeURIComponent(id), {
        base_document_sha256: latest.data.tree.document_sha256,
      });
    } catch (error) { /* 清理失败不影响断言结果；临时库随 QA teardown 丢弃 */ }
  }
}

async function waitForOverview(predicate, timeout = 15000) {
  const deadline = Date.now() + timeout;
  let last = null;
  while (Date.now() < deadline) {
    const response = await raw('GET', '/admin/overview');
    last = response.status === 200 ? response.data : null;
    if (last && predicate(last)) return last;
    await sleep(150);
  }
  throw new Error('GET /admin/overview did not reach the expected state: ' + JSON.stringify(last));
}

/* ════════════════════════════════════════════════════════════════════
   第一段：page.route 夹具（不依赖后端新字段）
   ════════════════════════════════════════════════════════════════════ */

test('decisions-mock: 列表渲染 8 列、每页 6 条与分页', async () => {
  const mock = await installListMock({ trees: fixtureTrees(), overview: OVERVIEW_TREES });
  try {
    await openDecisionsPage();

    assert.deepEqual(await headers(), ['决策组', '描述', '规则', '模型', '请求（最近窗口）', '更新时间', '状态', '操作']);
    assertIncludes(await summaryText(), '已启用 3 个 · 共 8 个决策组');
    assertIncludes(await footerText(), '共 8 个决策组');
    assertIncludes(await footerText(), '每页 6 条');

    assert.deepEqual(await rowIds(),
      ['power-priority', 'contract-review', 'finance-audit-group-7',
        'ops-dispatch', 'risk-review', 'model-bench']);

    /* 第一页：上一页禁用，当前页 1 高亮。 */
    assert.equal(await page.locator('#decisionsPager [data-page="prev"]').isDisabled(), true);
    assert.equal(await page.locator('#decisionsPager [data-page="1"]').getAttribute('aria-current'), 'page');

    await page.locator('#decisionsPager [data-page="2"]').click();
    await waitFor(() => document.querySelectorAll('#decisionsBody tr').length === 2, null, { timeout: 4000 });
    assert.deepEqual(await rowIds(), ['legacy-group', 'customer-service']);
    assert.equal(await page.locator('#decisionsPager [data-page="2"]').getAttribute('aria-current'), 'page');
    assert.equal(await page.locator('#decisionsPager [data-page="next"]').isDisabled(), true);
    assertIncludes(await footerText(), '共 8 个决策组');

    await page.locator('#decisionsPager [data-page="prev"]').click();
    await waitFor(() => document.querySelectorAll('#decisionsBody tr').length === 6, null, { timeout: 4000 });
    assert.equal(await page.locator('#decisionsPager [data-page="1"]').getAttribute('aria-current'), 'page');
  } finally {
    await mock.stop();
  }
});

test('decisions-mock: 规则数取非 start 节点、模型数取 target 唯一模型、请求取最近窗口', async () => {
  const mock = await installListMock({ trees: fixtureTrees(), overview: OVERVIEW_TREES });
  try {
    await openDecisionsPage();
    let list = await rows();
    const power = list.find(row => row.id === 'power-priority');
    assert.ok(power, 'power-priority row missing');
    assert.equal(power.cells[2], '3', 'the rule count is not the number of non-start nodes');
    assert.equal(power.cells[3], '3', 'the model count is not the number of unique target models');
    assert.equal(power.cells[4], '12', 'the request count does not come from overview.trees');

    const contract = list.find(row => row.id === 'contract-review');
    assert.equal(contract.cells[4], '3');

    /* overview.trees 里没有的组 = 该最近窗口内 0 次请求（真实 0，不是 —）。 */
    const dispatch = list.find(row => row.id === 'ops-dispatch');
    assert.equal(dispatch.cells[4], '0');

    /* 没有 updated_at 的组排在第二页并如实显示 —。 */
    await page.locator('#decisionsPager [data-page="2"]').click();
    await waitFor(() => document.querySelectorAll('#decisionsBody tr').length === 2, null, { timeout: 4000 });
    const service = (await rows()).find(row => row.id === 'customer-service');
    assert.ok(service, 'customer-service row missing on page 2');
    assert.equal(service.cells[5], '—', 'a tree without updated_at must render —');
  } finally {
    await mock.stop();
  }
});

test('decisions-mock: 请求列标「请求（最近窗口）」并注明当前缓存窗口内的决策事件，缺字段降级为 —', async () => {
  const first = await installListMock({ trees: fixtureTrees(), overview: OVERVIEW_TREES });
  try {
    await openDecisionsPage();
    assert.equal((await headers())[4], '请求（最近窗口）');
    const note = await textOf('decisionsMemNote');
    assertIncludes(note, '当前缓存窗口内的决策事件');
    /* 公共文案不得宣称某个具体日志后端：Memory 与 VictoriaLogs 共用同一接口。 */
    for (const forbidden of ['内存', 'in-memory', '重启清空', 'cleared on restart']) {
      assert.ok(!note.includes(forbidden),
        'the public decision-group note must not claim a backend: ' + note);
    }
    /* 英文标签必须同样只描述窗口，不能说成 memory。 */
    await ensureLang('en');
    assert.equal((await headers())[4], 'Requests (recent window)');
    assert.ok(!(await textOf('decisionsMemNote')).includes('memory'),
      'the English decision-group note must not claim a backend');
    await ensureLang('zh');
  } finally {
    await first.stop();
  }

  /* 后端还没给 overview.trees：绝不能拿别的统计冒充，整列 —。 */
  const second = await installListMock({
    trees: fixtureTrees(),
    overview: { total: 0, routes: [], daily: [] },
  });
  try {
    await openDecisionsPage();
    const list = await rows();
    assert.equal(list.length, PAGE_SIZE);
    list.forEach(row => assert.equal(row.cells[4], '—',
      'request count must be — when overview.trees is absent, got ' + row.cells[4]));
    assertIncludes(await summaryText(), '已启用 3 个 · 共 8 个决策组');
  } finally {
    await second.stop();
  }
});

test('decisions-mock: 搜索覆盖名称/描述/ID/令牌绑定且大小写不敏感', async () => {
  const mock = await installListMock({ trees: fixtureTrees(), overview: OVERVIEW_TREES });
  try {
    await openDecisionsPage();

    await fillQuery('抢修');
    assert.deepEqual(await rowIds(), ['power-priority']);

    await fillQuery('风险');
    assert.deepEqual(await rowIds(), ['contract-review', 'risk-review']);

    await fillQuery('audit-group-7');
    assert.deepEqual(await rowIds(), ['finance-audit-group-7']);

    /* v6：部门不再是图字段，搜索命中主 KEY 绑定（目录不可用时显示 `#id（已删除）`）。 */
    await fillQuery('#4');
    assert.deepEqual(await rowIds(), ['contract-review']);

    /* 大小写不敏感：id 用大写也能命中。 */
    await fillQuery('LEGACY-GROUP');
    assert.deepEqual(await rowIds(), ['legacy-group']);

    await fillQuery('不存在的东西');
    assert.equal((await rowIds()).length, 0);
    assert.equal(await emptyVisible(), true);
  } finally {
    await mock.stop();
  }
});

test('decisions-mock: 状态筛选与重置只作用于查询结果', async () => {
  const mock = await installListMock({ trees: fixtureTrees(), overview: OVERVIEW_TREES });
  try {
    await openDecisionsPage();

    await fillQuery('', 'enabled');
    let list = await rows();
    assert.equal(list.length, 3);
    list.forEach(row => assertIncludes(row.cells[6], '已启用'));

    await fillQuery('', 'disabled');
    list = await rows();
    assert.equal(list.length, 5);
    list.forEach(row => assertIncludes(row.cells[6], '已停用'));
    assert.equal((await rows())[0].id, 'finance-audit-group-7');

    await fillQuery('电力', 'all');
    assert.deepEqual(await rowIds(), ['power-priority']);

    await page.locator('#decisionsReset').click();
    await sleep(30);
    assert.equal(await page.locator('#decisionsSearch').inputValue(), '');
    assert.equal(await page.locator('#decisionsStatus').inputValue(), 'all');
    assert.equal((await rowIds()).length, PAGE_SIZE);
    assertIncludes(await footerText(), '共 8 个决策组');
  } finally {
    await mock.stop();
  }
});

test('decisions-mock: 空列表与无匹配是两种空态文案', async () => {
  const none = await installListMock({ trees: [], overview: { trees: [] } });
  try {
    await openDecisionsPage();
    assert.equal(await emptyVisible(), true);
    assert.equal(await textOf('decisionsEmptyTitle'), '还没有决策组');
    assertIncludes(await textOf('decisionsEmptyHint'), '新增决策组');
    assert.equal(await page.locator('#decisionsPager [data-page]').count(), 0,
      'an empty list must not render pagination buttons');
  } finally {
    await none.stop();
  }

  const matchless = await installListMock({ trees: fixtureTrees(), overview: OVERVIEW_TREES });
  try {
    await openDecisionsPage();
    await fillQuery('zzz-not-a-real-group');
    assert.equal(await emptyVisible(), true);
    assert.equal(await textOf('decisionsEmptyTitle'), '没有匹配的决策组');
    assertIncludes(await textOf('decisionsEmptyHint'), '调整搜索或筛选条件');
  } finally {
    await matchless.stop();
  }
});

test('decisions-mock: 状态药丸与更新时间按真实字段渲染', async () => {
  const mock = await installListMock({ trees: fixtureTrees(), overview: OVERVIEW_TREES });
  try {
    await openDecisionsPage();
    const list = await rows();
    const power = list.find(row => row.id === 'power-priority');
    assert.equal(power.cells[6], '已启用');
    assert.match(power.statusClass, /\bon\b/);
    assert.match(power.cells[5], /^\d{4}-\d{2}-\d{2} \d{2}:\d{2}$/,
      'updated_at is not rendered as YYYY-MM-DD HH:mm: ' + power.cells[5]);
    const audit = list.find(row => row.id === 'finance-audit-group-7');
    assert.equal(audit.cells[6], '已停用');
    assert.match(audit.statusClass, /\boff\b/);
    /* 空描述如实显示 —，不能编造文案。 */
    await page.locator('#decisionsPager [data-page="2"]').click();
    await waitFor(() => document.querySelectorAll('#decisionsBody tr').length === 2, null, { timeout: 4000 });
    const service = (await rows()).find(row => row.id === 'customer-service');
    assert.ok(service, 'customer-service row missing on page 2');
    assert.equal(service.cells[1], '—');
  } finally {
    await mock.stop();
  }
});

test('decisions-mock: 打开画布链接带正确 tree id', async () => {
  const mock = await installListMock({ trees: fixtureTrees(), overview: OVERVIEW_TREES });
  const routingPattern = '**/routing.html*';
  const routingHandler = route => route.fulfill({
    status: 200,
    contentType: 'text/html; charset=utf-8',
    body: '<!DOCTYPE html><html><head><link rel="icon" href="data:,"></head><body>mocked canvas</body></html>',
  });
  try {
    await openDecisionsPage();
    const list = await rows();
    assert.equal(list.length, PAGE_SIZE);
    list.forEach(row => assert.equal(row.openHref, 'routing.html?tree=' + row.id,
      'the canvas link does not carry the tree id for ' + row.id));

    await page.route(routingPattern, routingHandler);
    await Promise.all([
      page.waitForURL(/\/console\/routing\.html\?tree=contract-review$/, { timeout: 10000 }),
      page.locator('[data-open-tree="contract-review"]').click(),
    ]);
    assert.equal(new URL(page.url()).searchParams.get('tree'), 'contract-review');
  } finally {
    await page.unroute(routingPattern, routingHandler);
    await mock.stop();
  }
});

test('decisions-mock: 已启用/默认组删除入口被禁用且不发请求', async () => {
  const mock = await installListMock({ trees: fixtureTrees(), overview: OVERVIEW_TREES });
  try {
    await openDecisionsPage();
    const list = await rows();
    const power = list.find(row => row.id === 'power-priority');
    const contract = list.find(row => row.id === 'contract-review');
    const audit = list.find(row => row.id === 'finance-audit-group-7');
    assert.equal(power.deleteDisabled, true, 'the default group still offers delete');
    assert.equal(contract.deleteDisabled, true, 'an enabled group still offers delete');
    assertIncludes(power.deleteTitle, '停用');
    assert.equal(audit.deleteDisabled, false, 'a disabled non-default group must be deletable');

    /* 禁用按钮上的点击（含合成 click）都不能打开确认框或发 DELETE。 */
    await page.evaluate(() => {
      const button = document.querySelector('[data-delete-tree="power-priority"]');
      button.dispatchEvent(new MouseEvent('click', { bubbles: true }));
    });
    await sleep(60);
    assert.equal(await page.evaluate(() => document.getElementById('decisionsDeleteModal').hidden), true);
    assert.equal(mock.state.deletes.length, 0, 'a blocked delete still issued DELETE');
  } finally {
    await mock.stop();
  }
});

test('decisions-mock: 停用组删除必须输入完整 tree id，确认后删除并刷新列表', async () => {
  const mock = await installListMock({ trees: fixtureTrees(), overview: OVERVIEW_TREES });
  try {
    await openDecisionsPage();
    await clickDeleteFor('finance-audit-group-7');

    assertIncludes(await textOf('ddBody'), '财务审计组');
    assertIncludes(await textOf('ddBody'), 'finance-audit-group-7');
    assertIncludes(await textOf('ddTitle'), '删除决策组');
    assert.equal(await page.locator('#ddInput').getAttribute('placeholder'), 'finance-audit-group-7');
    assert.equal(await page.locator('#ddConfirm').isDisabled(), true);

    /* 错 id / 部分 id：确认按钮保持禁用，且不会发 DELETE。 */
    await typeDeleteId('finance-audit');
    assertIncludes(await textOf('ddMatch'), 'ID 不一致');
    assert.equal(await page.locator('#ddConfirm').isDisabled(), true);
    await page.evaluate(() => document.getElementById('ddConfirm').click());
    await sleep(60);
    assert.equal(mock.state.deletes.length, 0, 'a mismatched id still issued DELETE');

    await typeDeleteId('finance-audit-group-7');
    assertIncludes(await textOf('ddMatch'), 'ID 一致');
    assert.equal(await page.locator('#ddConfirm').isDisabled(), false);
    await page.locator('#ddConfirm').click();

    await page.waitForSelector('.toast', { timeout: 4000 });
    assertIncludes(await page.locator('.toast').first().textContent(), '已删除决策组');
    await waitFor(() => !document.querySelector('[data-tree-id="finance-audit-group-7"]'),
      null, { timeout: 6000 });
    assert.equal(await page.evaluate(() => document.getElementById('decisionsDeleteModal').hidden), true,
      'the delete dialog stayed open after a successful delete');
    assert.equal(mock.state.deletes.length, 1);
    assert.equal(mock.state.deletes[0].id, 'finance-audit-group-7');
    assert.equal(mock.state.deletes[0].body.base_document_sha256, 'sha-finance-audit-group-7');
    assertIncludes(await footerText(), '共 7 个决策组');
  } finally {
    await mock.stop();
  }
});

test('decisions-mock: 409 tree_delete_not_allowed / graph_conflict / 404 给出可执行提示', async () => {
  const notAllowed = await installListMock({
    trees: fixtureTrees(),
    overview: OVERVIEW_TREES,
    deleteResponse: () => jsonResponse({
      detail: { code: 'tree_delete_not_allowed', message: 'tree is enabled or default' },
    }, 409),
  });
  expectHttpStatusError({ url: /\/admin\/trees\/[^/]+$/, status: /409/ });
  try {
    await openDecisionsPage();
    await clickDeleteFor('finance-audit-group-7');
    await typeDeleteId('finance-audit-group-7');
    await page.locator('#ddConfirm').click();
    await page.waitForSelector('.toast', { timeout: 4000 });
    assertIncludes(await page.locator('.toast').first().textContent(), '停用或切换默认图');
    await page.waitForFunction(() => document.getElementById('decisionsDeleteModal').hidden);
  } finally {
    await notAllowed.stop();
  }

  const conflict = await installListMock({
    trees: fixtureTrees(),
    overview: OVERVIEW_TREES,
    deleteResponse: () => jsonResponse({
      detail: { code: 'graph_conflict', message: 'stale document sha' },
    }, 409),
  });
  expectHttpStatusError({ url: /\/admin\/trees\/[^/]+$/, status: /409/ });
  try {
    await openDecisionsPage();
    await clickDeleteFor('finance-audit-group-7');
    await typeDeleteId('finance-audit-group-7');
    await page.locator('#ddConfirm').click();
    await page.waitForSelector('.toast', { timeout: 4000 });
    assertIncludes(await page.locator('.toast').first().textContent(), '刷新后重试');
  } finally {
    await conflict.stop();
  }

  const gone = await installListMock({
    trees: fixtureTrees(),
    overview: OVERVIEW_TREES,
    deleteResponse: () => jsonResponse({ detail: 'unknown tree' }, 404),
  });
  expectHttpStatusError({ url: /\/admin\/trees\/[^/]+$/, status: /404/ });
  try {
    await openDecisionsPage();
    await clickDeleteFor('finance-audit-group-7');
    await typeDeleteId('finance-audit-group-7');
    await page.locator('#ddConfirm').click();
    await page.waitForSelector('.toast', { timeout: 4000 });
    assertIncludes(await page.locator('.toast').first().textContent(), '不存在，列表已刷新');
    await waitFor(() => document.getElementById('decisionsDeleteModal').hidden, null, { timeout: 4000 });
  } finally {
    await gone.stop();
  }
});

test('decisions-mock: 列表加载失败显示错误文本并可重试', async () => {
  const mock = await installListMock({ trees: fixtureTrees(), overview: OVERVIEW_TREES, treeFailures: 1 });
  expectHttpStatusError({ url: /\/admin\/trees$/, status: /500/ });
  try {
    await openDecisionsPage();
    const errorVisible = await page.evaluate(() => {
      const error = document.getElementById('decisionsError');
      return !!error && !error.hidden;
    });
    assert.equal(errorVisible, true, 'a failed GET /admin/trees did not surface the error state');
    assertIncludes(await textOf('decisionsErrorText'), '加载失败');
    assert.equal(await page.locator('#decisionsBody tr').count(), 0);

    await page.locator('#decisionsRetry').click();
    await waitFor(() => document.querySelectorAll('#decisionsBody tr').length === 6,
      null, { timeout: 8000 });
    const stillError = await page.evaluate(() => !document.getElementById('decisionsError').hidden);
    assert.equal(stillError, false, 'the retry did not clear the error state');
  } finally {
    await mock.stop();
  }
});

test('decisions-mock: 新增表单校验名称为空/ID 非法时都不提交', async () => {
  const mock = await installListMock({ trees: fixtureTrees(), overview: OVERVIEW_TREES });
  try {
    await openDecisionsPage();
    await page.locator('#decisionsNew').click();
    await page.waitForSelector('#decisionsNewModal:not([hidden])');
    assertIncludes(await page.locator('#dnTitle').textContent(), '新增决策组');

    await page.locator('#dnSave').click();
    await sleep(50);
    assertIncludes(await textOf('dnMsg'), '请填写名称');
    assert.equal(mock.state.posts.length, 0, 'an empty name still issued POST');

    await page.locator('#dnName').fill('联调测试组');
    await page.locator('#dnId').fill('bad id!');
    await page.locator('#dnSave').click();
    await sleep(50);
    assertIncludes(await textOf('dnMsg'), 'ID 格式不合法');
    assert.equal(mock.state.posts.length, 0, 'an invalid id still issued POST');

    /* 新建弹层不再采集令牌绑定：绑定只在画布里完成（单一入口）。 */

    await page.locator('#decisionsNewModal [data-close]').first().click();
    await page.waitForFunction(() => document.getElementById('decisionsNewModal').hidden);
  } finally {
    await mock.stop();
  }
});

test('decisions-mock: 新增成功后 POST 完整最小图并跳 routing.html?tree=<id>', async () => {
  const mock = await installListMock({
    trees: fixtureTrees(),
    overview: OVERVIEW_TREES,
    createResponse: body => ({
      tree: {
        id: body.id || 'mock-created-tree',
        name: body.name,
        description: body.description,
        enabled: false,
        default: false,
      },
      snapshot_revision: 'mock-snapshot',
    }),
  });
  const routingPattern = '**/routing.html*';
  const routingHandler = route => route.fulfill({
    status: 200,
    contentType: 'text/html; charset=utf-8',
    body: '<!DOCTYPE html><html><head><link rel="icon" href="data:,"></head><body>mocked canvas</body></html>',
  });
  try {
    await openDecisionsPage();
    await page.locator('#decisionsNew').click();
    await page.waitForSelector('#decisionsNewModal:not([hidden])');
    await page.locator('#dnName').fill('联调测试组');
    await page.locator('#dnId').fill('qa-created');
    await page.locator('#dnDescription').fill('创建流程联调');
    await page.route(routingPattern, routingHandler);
    await Promise.all([
      page.waitForURL(/\/console\/routing\.html\?tree=qa-created$/, { timeout: 15000 }),
      page.locator('#dnSave').click(),
    ]);

    assert.equal(mock.state.posts.length, 1, 'the new group was not POSTed exactly once');
    const payload = mock.state.posts[0];
    assert.equal(payload.id, 'qa-created');
    assert.equal(payload.name, '联调测试组');
    assert.equal(payload.description, '创建流程联调');
    assert.equal(payload.root_token_id, 0, 'a new draft starts unbound; the main KEY is picked in the canvas');
    for (const field of ['backends', 'jev', 'jev_window', 'time_periods']) {
      assert.ok(field in payload, 'POST /admin/trees is missing runtime field ' + field);
    }
    assert.equal('runtime' in payload, false, 'the POST body still nests runtime');
    assert.ok(payload.root && Array.isArray(payload.root.nodes));
    const nodeTypes = payload.root.nodes.map(node => node.type);
    assert.ok(nodeTypes.includes('start') && nodeTypes.includes('target'),
      'the minimal graph is missing start/target nodes: ' + nodeTypes.join(','));
    payload.root.nodes.forEach(node => assert.equal('position' in node, false,
      'node positions leaked into the document root instead of canvas'));
    assert.ok(payload.canvas && Object.keys(payload.canvas).length >= 2,
      'the POST body has no top-level canvas coordinates');
    const modelIds = (payload.backends.models || []).map(model => model.id);
    payload.root.nodes.filter(node => node.type === 'target').forEach(node => {
      (node.models || []).forEach(model => assert.ok(modelIds.includes(model.model),
        'a target references a model outside the runtime snapshot: ' + model.model));
    });
    assert.equal(JSON.stringify(payload).includes('api_key'), false,
      'the POST body leaked an api_key');
    assert.equal(JSON.stringify(payload).includes('weight'), false,
      'the POST body leaked a weight field');
  } finally {
    await page.unroute(routingPattern, routingHandler);
    await mock.stop();
  }
});

test('decisions-mock: 新增即空草稿——不依赖模型目录也能提交', async () => {
  /* Task 11 契约：新建不读模型/渠道目录，直接 POST 完整 v7 空草稿
     （models=[]、jev=null、target 无模型）；模型在画布绑定主 KEY 后再选。 */
  const mock = await installListMock({
    trees: fixtureTrees(),
    overview: OVERVIEW_TREES,
    createResponse: body => ({
      tree: { id: body.id || 'mock-blank-tree', name: body.name, enabled: false, default: false },
      snapshot_revision: 'mock-snapshot',
    }),
  });
  const periodsPattern = '**/admin/time-periods*';
  const periodsHandler = route => route.fulfill(jsonResponse({
    periods: [{ name: 'peak', days: [0], start: '08:00', end: '11:00' }],
    now: '2026-11-02T04:00:00+00:00',
  }));
  const routingPattern = '**/routing.html*';
  const routingHandler = route => route.fulfill({
    status: 200,
    contentType: 'text/html; charset=utf-8',
    body: '<!DOCTYPE html><html><head><link rel="icon" href="data:,"></head><body>mocked canvas</body></html>',
  });
  try {
    await page.route(periodsPattern, periodsHandler);
    await page.route(routingPattern, routingHandler);
    await openDecisionsPage();
    await page.locator('#decisionsNew').click();
    await page.waitForSelector('#decisionsNewModal:not([hidden])');
    await page.locator('#dnName').fill('空草稿联调组');
    await Promise.all([
      page.waitForURL(/\/console\/routing\.html\?tree=/, { timeout: 15000 }),
      page.locator('#dnSave').click(),
    ]);
    assert.equal(mock.state.posts.length, 1, 'the blank draft was not POSTed exactly once');
    const payload = mock.state.posts[0];
    assert.deepEqual(payload.backends.models, [],
      'a new blank draft must not carry model entries: ' + JSON.stringify(payload.backends));
    assert.deepEqual(payload.backends.providers, [],
      'a new blank draft must not carry provider entries');
    assert.equal(payload.jev, null, 'a new blank draft must not bind a decision service');
    assert.deepEqual(payload.time_periods.map(period => period.name), ['peak'],
      'the blank draft did not read the time periods from the global JSON catalog');
    assert.equal(payload.root_token_id, 0, 'a new draft starts unbound');
    const targets = payload.root.nodes.filter(node => node.type === 'target');
    assert.ok(targets.length >= 1, 'the blank draft has no target node');
    targets.forEach(node => assert.deepEqual(node.models, [],
      'a blank draft target must not list models: ' + JSON.stringify(node.models)));
    assert.equal(JSON.stringify(payload).includes('api_key'), false,
      'the POST body leaked an api_key');
  } finally {
    await page.unroute(routingPattern, routingHandler);
    await page.unroute(periodsPattern, periodsHandler);
    await mock.stop();
  }
});

test('decisions-mock: 中英切换覆盖页头、表头、页脚与新增弹窗', async () => {
  const mock = await installListMock({ trees: fixtureTrees(), overview: OVERVIEW_TREES });
  try {
    await openDecisionsPage();
    await ensureLang('en');
    const english = await page.evaluate(() => ({
      h1: document.querySelector('.pagehead h1').textContent.replace(/\s+/g, ' ').trim(),
      headers: Array.from(document.querySelectorAll('#decisionsTable thead th')).map(th => th.textContent.trim()),
      footer: document.getElementById('decisionsFootText').textContent.replace(/\s+/g, ' ').trim(),
      summary: document.getElementById('decisionsSummary').textContent.replace(/\s+/g, ' ').trim(),
      note: document.getElementById('decisionsMemNote').textContent.trim(),
      newButton: document.getElementById('decisionsNew').textContent.trim(),
    }));
    assertIncludes(english.h1, 'Decision groups');
    assert.deepEqual(english.headers,
      ['Decision group', 'Description', 'Rules', 'Models', 'Requests (recent window)', 'Updated', 'Status', 'Actions']);
    assertIncludes(english.footer, 'decision groups');
    assertIncludes(english.summary, '3 enabled');
    assertIncludes(english.note, 'current cached decision events');
    assertIncludes(english.newButton, 'New decision group');

    await page.locator('#decisionsNew').click();
    await page.waitForSelector('#decisionsNewModal:not([hidden])');
    assertIncludes(await page.locator('#dnTitle').textContent(), 'New decision group');
    assertIncludes(await page.locator('#dnSave').textContent(), 'Create');
    await page.locator('#decisionsNewModal [data-close]').first().click();
    await page.waitForFunction(() => document.getElementById('decisionsNewModal').hidden);

    await ensureLang('zh');
    assertIncludes(await page.locator('.pagehead h1').textContent(), '决策组管理');
    assert.deepEqual(await headers(), ['决策组', '描述', '规则', '模型', '请求（最近窗口）', '更新时间', '状态', '操作']);
    assertIncludes(await footerText(), '共 8 个决策组');
  } finally {
    await mock.stop();
  }
});

test('decisions-mock: 1440/1920/390 宽度无页面级横向溢出并输出截图', async () => {
  const mock = await installListMock({ trees: fixtureTrees(), overview: OVERVIEW_TREES });
  await fsp.mkdir(SHOT_DIR, { recursive: true });
  const shots = [];
  try {
    await page.setViewportSize({ width: 1440, height: 900 });
    await openDecisionsPage();
    const measure = () => page.evaluate(() => ({
      scrollWidth: document.documentElement.scrollWidth,
      clientWidth: document.documentElement.clientWidth,
      bodyWidth: document.body.scrollWidth,
      tableScroll: (() => {
        const wrap = document.getElementById('decisionsTableWrap');
        return wrap ? { scrollWidth: wrap.scrollWidth, clientWidth: wrap.clientWidth } : null;
      })(),
      pageVisible: (() => {
        const root = document.getElementById('decisionsPage');
        return !!root && root.getBoundingClientRect().width > 0;
      })(),
    }));

    for (const size of [{ width: 1440, height: 900 }, { width: 1920, height: 1080 }, { width: 390, height: 844 }]) {
      await page.setViewportSize(size);
      await sleep(120);
      const metrics = await measure();
      assert.equal(metrics.pageVisible, true, 'the decisions page root is not visible at ' + size.width);
      assert.ok(metrics.scrollWidth <= metrics.clientWidth + 1,
        size.width + 'px horizontal overflow: ' + metrics.scrollWidth + ' > ' + metrics.clientWidth);
      assert.ok(metrics.bodyWidth <= metrics.clientWidth + 1,
        size.width + 'px body overflow: ' + metrics.bodyWidth + ' > ' + metrics.clientWidth);
      if (size.width <= 390) {
        assert.ok(metrics.tableScroll && metrics.tableScroll.scrollWidth >= metrics.tableScroll.clientWidth,
          'the narrow layout must keep horizontal scrolling inside the table container');
      }
      const shot = path.join(SHOT_DIR, 'decisions-' + size.width + 'x' + size.height + '.png');
      await page.screenshot({ path: shot });
      shots.push(shot);
    }

    /* 英文文案更长：1440 下同样不能产生页面级横向溢出。 */
    await ensureLang('en');
    await sleep(60);
    const englishMetrics = await measure();
    assert.ok(englishMetrics.scrollWidth <= englishMetrics.clientWidth + 1,
      'English layout horizontal overflow: ' + englishMetrics.scrollWidth + ' > ' + englishMetrics.clientWidth);
    await ensureLang('zh');

    /* 弹窗证据（新增表单 / 删除二次确认），并顺带验证 Esc 关闭。 */
    await page.setViewportSize({ width: 1440, height: 900 });
    await sleep(120);
    await page.locator('#decisionsNew').click();
    await page.waitForSelector('#decisionsNewModal:not([hidden])');
    await page.locator('#dnName').focus();
    const newShot = path.join(SHOT_DIR, 'decisions-new-modal-1440x900.png');
    await page.screenshot({ path: newShot });
    shots.push(newShot);
    await page.keyboard.press('Escape');
    await page.waitForFunction(() => document.getElementById('decisionsNewModal').hidden);

    await page.locator('[data-delete-tree="finance-audit-group-7"]').click();
    await page.waitForSelector('#decisionsDeleteModal:not([hidden])');
    await page.locator('#ddInput').fill('finance-audit');
    await sleep(40);
    const deleteShot = path.join(SHOT_DIR, 'decisions-delete-modal-1440x900.png');
    await page.screenshot({ path: deleteShot });
    shots.push(deleteShot);
    await page.keyboard.press('Escape');
    await page.waitForFunction(() => document.getElementById('decisionsDeleteModal').hidden);

    console.log('[decisions-qa] screenshots: ' + shots.join(' , '));
  } finally {
    await page.setViewportSize({ width: 1440, height: 960 });
    await mock.stop();
  }
});

/* ════════════════════════════════════════════════════════════════════
   第二段：真实后端（description / DELETE / overview.trees）
   ════════════════════════════════════════════════════════════════════ */

test('decisions-live: 后端契约 description + overview.trees + 安全删除', async () => {
  const suffix = Date.now().toString(36);
  const created = [];
  try {
    const description = '端到端联调描述 ' + suffix;
    const id = 'qa-dec-' + suffix;
    const body = await liveCreatePayload(id, {
      name: '联调决策组 ' + suffix,
      description,
      root_token_id: 2,
    });
    created.push(id);
    const createdResponse = await raw('POST', '/admin/trees', body);
    assert.equal(createdResponse.status, 201,
      'POST /admin/trees rejected the complete payload: ' + JSON.stringify(createdResponse.data));
    assert.equal(createdResponse.data.tree.description, description,
      'the created tree lost its description (backend Task 1 missing?)');

    const list = await raw('GET', '/admin/trees');
    assert.equal(list.status, 200);
    const stored = (list.data.trees || []).find(tree => tree.id === id);
    assert.ok(stored, 'the created tree is missing from GET /admin/trees');
    assert.equal(stored.description, description, 'GET /admin/trees lost the description');

    /* overview.trees：字段缺失时页面的“请求（最近窗口）”列无法成立，必须在这里失败。 */
    const overview = await raw('GET', '/admin/overview');
    assert.equal(overview.status, 200);
    assert.ok(Array.isArray(overview.data.trees),
      'GET /admin/overview has no trees field (backend Task 3 missing?)');
    overview.data.trees.forEach(item => {
      assert.equal(typeof item.tree_id, 'string', 'overview.trees item has no tree_id');
      assert.equal(typeof item.count, 'number', 'overview.trees item has no numeric count');
    });

    /* 启用组删除被后端拒绝：409 tree_delete_not_allowed。 */
    const enabledId = 'qa-dec-enabled-' + suffix;
    /* v6：要启用的图必须绑定主 KEY（11 与其它 QA 用例的绑定不重叠）。 */
    const enabledBody = await liveCreatePayload(enabledId, {
      name: '联调启用组 ' + suffix, root_token_id: 11
    });
    created.push(enabledId);
    const enabledCreated = await raw('POST', '/admin/trees', enabledBody);
    assert.equal(enabledCreated.status, 201, JSON.stringify(enabledCreated.data));
    assert.equal((await raw('POST', '/admin/trees/' + encodeURIComponent(enabledId) + '/enable')).status, 200);
    const enabledTree = (await raw('GET', '/admin/trees/' + encodeURIComponent(enabledId))).data.tree;
    const blocked = await raw('DELETE', '/admin/trees/' + encodeURIComponent(enabledId), {
      base_document_sha256: enabledTree.document_sha256,
    });
    assert.equal(blocked.status, 409, 'an enabled group was deleted: ' + JSON.stringify(blocked.data));
    assert.equal(blocked.data.detail.code, 'tree_delete_not_allowed');

    /* 停用后：错误 SHA → 409 graph_conflict；正确 SHA → 200；重复删除 → 404。 */
    assert.equal((await raw('POST', '/admin/trees/' + encodeURIComponent(enabledId) + '/disable')).status, 200);
    const disabledTree = (await raw('GET', '/admin/trees/' + encodeURIComponent(enabledId))).data.tree;
    const stale = await raw('DELETE', '/admin/trees/' + encodeURIComponent(enabledId), {
      base_document_sha256: 'f'.repeat(64),
    });
    assert.equal(stale.status, 409, 'a stale document sha was accepted');
    assert.equal(stale.data.detail.code, 'graph_conflict');
    const removed = await raw('DELETE', '/admin/trees/' + encodeURIComponent(enabledId), {
      base_document_sha256: disabledTree.document_sha256,
    });
    assert.equal(removed.status, 200, 'DELETE /admin/trees/{id} failed: ' + JSON.stringify(removed.data));
    assert.equal(removed.data.deleted, enabledId);
    assert.equal((await raw('GET', '/admin/trees/' + encodeURIComponent(enabledId))).status, 404);

    /* 新建的停用组同样能删。 */
    const current = (await raw('GET', '/admin/trees/' + encodeURIComponent(id))).data.tree;
    assert.equal((await raw('DELETE', '/admin/trees/' + encodeURIComponent(id), {
      base_document_sha256: current.document_sha256,
    })).status, 200);
  } finally {
    await cleanupTrees(created);
  }
});

test('decisions-live: 真实页面显示描述与最近窗口请求数，并经 UI 删除停用组', async () => {
  const suffix = Date.now().toString(36);
  const id = 'qa-dec-page-' + suffix;
  const description = '页面联调描述 ' + suffix;
  const created = [id];
  try {
    const body = await liveCreatePayload(id, {
      name: '页面联调组 ' + suffix,
      description,
      root_token_id: 2,
    });
    const createdResponse = await raw('POST', '/admin/trees', body);
    assert.equal(createdResponse.status, 201, JSON.stringify(createdResponse.data));

    /* 产生一条真实决策事件：最近窗口里默认组才有请求数。 */
    await api('POST', '/v1/chat/completions', {
      model: 'ignored',
      messages: [{ role: 'user', content: S1_TEXT }],
      stream: false,
    });
    await waitForDecisionLogs();
    await waitForOverview(overview => Array.isArray(overview.trees)
      && overview.trees.some(item => item.tree_id === TREE_ID && item.count >= 1));

    await openDecisionsPage();
    assert.equal(await page.locator('#decisionsBody tr').count() > 0, true);

    /* 真实 description 出现在列表里。 */
    await fillQuery(description);
    await waitFor(() => document.querySelectorAll('#decisionsBody tr').length === 1,
      null, { timeout: 5000 });
    const row = (await rows())[0];
    assert.equal(row.id, id);
    assertIncludes(row.cells.join(' '), description);

    /* 默认组（power-priority）的请求数来自真实 overview.trees，不是 —。 */
    await fillQuery(TREE_ID);
    const baseline = (await rows()).find(item => item.id === TREE_ID);
    assert.ok(baseline, 'the baseline tree row is missing');
    assert.match(baseline.cells[4], /^[1-9]\d*$/,
      'the memory-window request count of the baseline tree is not rendered: ' + baseline.cells[4]);

    /* UI 删除：停用 + 非默认组，输入完整 id 后 DELETE 真实生效。 */
    await fillQuery(id);
    await waitFor(() => document.querySelectorAll('#decisionsBody tr').length === 1,
      null, { timeout: 5000 });
    await clickDeleteFor(id);
    assert.equal(await page.locator('#ddConfirm').isDisabled(), true);
    await typeDeleteId('wrong-id');
    assert.equal(await page.locator('#ddConfirm').isDisabled(), true);
    await typeDeleteId(id);
    assert.equal(await page.locator('#ddConfirm').isDisabled(), false);
    await page.locator('#ddConfirm').click();
    await waitFor(treeId => !document.querySelector('[data-tree-id="' + treeId + '"]'), id,
      { timeout: 8000 });
    assert.equal((await raw('GET', '/admin/trees/' + encodeURIComponent(id))).status, 404,
      'the tree still exists after deleting it through the list UI');
  } finally {
    await cleanupTrees(created);
  }
});

test('decisions-live: 新增决策组走真实目录 + POST，并跳转 routing.html?tree=<id>', async () => {
  const suffix = Date.now().toString(36);
  const id = 'qa-dec-new-' + suffix;
  const name = '联调新增组 ' + suffix;
  const created = [id];
  const routingPattern = '**/routing.html*';
  const routingHandler = route => route.fulfill({
    status: 200,
    contentType: 'text/html; charset=utf-8',
    body: '<!DOCTYPE html><html><head><link rel="icon" href="data:,"></head><body>mocked canvas</body></html>',
  });
  let navigated = '';
  try {
    await openDecisionsPage();
    await page.route(routingPattern, routingHandler);
    await page.locator('#decisionsNew').click();
    await page.waitForSelector('#decisionsNewModal:not([hidden])');
    await page.locator('#dnName').fill(name);
    await page.locator('#dnId').fill(id);
    await page.locator('#dnDescription').fill('真实新增流程');
    await Promise.all([
      page.waitForURL(/\/console\/routing\.html\?tree=/, { timeout: 20000 }),
      page.locator('#dnSave').click(),
    ]);
    navigated = page.url();

    const stored = await raw('GET', '/admin/trees/' + encodeURIComponent(id));
    assert.equal(stored.status, 200,
      'the new group was not created with the requested id: ' + JSON.stringify(stored.data));
    const tree = stored.data.tree;
    assert.equal(tree.name, name);
    assert.equal(tree.description, '真实新增流程');
    assert.equal(tree.root_token_id, 0, 'a new draft starts unbound; the main KEY is picked in the canvas');
    assert.equal(tree.enabled, false);
    assert.equal(tree.default, false);
    for (const field of ['backends', 'jev', 'jev_window', 'time_periods']) {
      assert.ok(field in tree, 'the created tree is missing runtime field ' + field);
    }
    assert.ok(Array.isArray(tree.root.nodes) && tree.root.nodes.some(node => node.type === 'target'));
    assert.equal(JSON.stringify(tree).includes('weight'), false);
    assert.equal(JSON.stringify(tree).includes('api_key'), false);
  } finally {
    await page.unroute(routingPattern, routingHandler);
    await cleanupTrees(created);
  }
  assertIncludes(navigated, 'routing.html?tree=' + id);
});

test('decisions-live: 打开画布进入真实 routing.html?tree=<id> 并载入该组', async () => {
  await openDecisionsPage();
  await fillQuery(TREE_ID);
  const row = (await rows()).find(item => item.id === TREE_ID);
  assert.ok(row, 'the baseline decision group is missing from the live list');

  await Promise.all([
    page.waitForURL(/\/console\/routing\.html\?tree=/, { timeout: 25000 }),
    page.locator('[data-open-tree="' + TREE_ID + '"]').click(),
  ]);
  assert.equal(new URL(page.url()).searchParams.get('tree'), TREE_ID,
    'opening the canvas lost the ?tree=<id> parameter');
  await page.waitForSelector('#cvStage [data-node-id]', { timeout: 25000 });
  const loaded = await page.evaluate(async () => {
    const { app } = await import('/console/routing/app.js');
    return { treeId: app.treeId, booted: !!app.booted };
  });
  assert.equal(loaded.booted, true, 'the canvas did not boot from ?tree=<id>');
  assert.equal(loaded.treeId, TREE_ID, 'the canvas opened a different decision group');
});

await runIfMain(import.meta.url);
