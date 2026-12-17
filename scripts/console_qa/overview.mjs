/* RoutePilot 控制台 QA · 路由概览页（index.html）与新版应用壳
   ------------------------------------------------------------------
   本文件只注册用例，不启动服务、不持有页面状态：真实 router、浏览器、
   管理面 API 与 teardown 全部由 ../console_qa.mjs 提供（同一进程内单页顺序执行）。
   入口：`QA_ONLY='overview' node scripts/console_qa.mjs`（全量时由 main() 注册）；
         也可单独执行：`node scripts/console_qa/overview.mjs`。
   覆盖：
   * 深紫顶栏 + 左侧七项导航（路由概览 / 决策组管理 / 日志管理 / 决策服务管理 /
     测试 / 模型 / 用户管理）与当前页高亮；用户管理项仅 admin 身份探针应答后显示；
   * 登录必需的壳：用户芯片（GET /admin/me → 邮箱 + 角色）与退出入口；
   * 5 张 KPI 卡、双轴趋势 SVG、TOP5、活跃决策组表、决策组请求占比环形图、刷新按钮；
   * 真实 /admin/overview 契约渲染；字段缺失时 — / 空态降级；
   * 空 payload 与契约 payload 的确定性渲染（路由拦截，不改后端）；
   * 环形图数据路径：null 组 → 未知、停用组 → 已停用、>6 组 → 其他、图例降序；
   * 1440×900 / 1920×1080 / 390×844 无横向溢出；中英切换重绘；
   * 页面源码不含设计图示例数字/版本；开源账号页面（test/models/users/login）已恢复。
   ------------------------------------------------------------------ */

import path from 'node:path';
import assert from 'node:assert/strict';
import {
  ROOT,
  TREE_ID,
  WRITE_SHOTS,
  api,
  expectHttpStatusError,
  page,
  QA_ADMIN_EMAIL,
  resetExpectedHttpStatusErrors,
  routerBase,
  runIfMain,
  test,
  waitFor,
  waitForDecisionLogs,
} from '../console_qa.mjs';

/* routerBase 是基座的 live binding，只有用例执行时才有值：不要在模块顶层拼 URL。 */
function overviewUrl() { return routerBase + '/console/index.html'; }
function consoleUrl(name) { return routerBase + '/console/' + name; }

/* 设计图里的示例值一律不得出现在页面源码中（计划 Global Constraints）。 */
const DESIGN_SAMPLE_MARKERS = ['128,437', '99.97', '0.872', 'v3.2'];

/* 空窗口 payload：字段存在但全部为 null/空数组（后端空事件口径）。 */
const EMPTY_OVERVIEW = {
  window: { ring_limit: 100, ring_size: 0, started_at: null },
  summary: {
    requests: null, avg_routing_ms: null, success: null, failed: null,
    fallback: null, route_success_rate: null, jev_avg_top: null,
    jev_calls: 0, jev_failures: 0, jev_last: null,
  },
  hourly: [], models: [], providers: [], trees: [],
};

/* 契约 payload：只用于渲染路径的确定性断言，不改后端、不写库。 */
const SYNTHETIC_OVERVIEW = {
  window: { ring_limit: 50, ring_size: 2, started_at: '2026-01-01T00:00:00+08:00' },
  summary: {
    requests: 2, avg_routing_ms: 30, success: 2, failed: 0, fallback: 1,
    route_success_rate: 1, jev_avg_top: 0.75,
    jev_calls: 2, jev_failures: 0,
    jev_last: { ts: '2026-01-01T10:00:00+08:00', failed: false },
  },
  hourly: [
    { hour: '2026-01-01T09', count: 1, fallback: 0 },
    { hour: '2026-01-01T10', count: 1, fallback: 1 },
  ],
  models: [
    { model: 'qa-target-a', provider: 'qa-provider-a', count: 2, share: 1 },
    { model: 'qa-target-b', provider: 'qa-provider-b', count: 1, share: 0.5 },
    { model: 'qa-target-c', provider: null, count: 1, share: 0.5 },
    { model: 'qa-target-d', provider: 'qa-provider-a', count: 0, share: 0 },
    { model: 'qa-target-e', provider: 'qa-provider-a', count: 0, share: 0 },
    { model: 'qa-target-f', provider: 'qa-provider-a', count: 0, share: 0 },
  ],
  providers: [
    { provider: 'qa-provider-a', count: 2, share: 0.5 },
    { provider: 'qa-provider-b', count: 1, share: 0.25 },
    { provider: null, count: 1, share: 0.25 },
  ],
  trees: [
    { tree_id: TREE_ID, count: 1, failed: 0 },
    { tree_id: 'qa-second-group', count: 1, failed: 0 },
  ],
};

async function rememberLanguage(lang) {
  /* 同源 storage 只有在真实页面上下文里才可写；about:blank 不行。 */
  if (!page.url().startsWith(routerBase)) {
    await page.goto(consoleUrl('index.html'));
  }
  await page.evaluate(value => localStorage.setItem('router_lang', value), lang);
}

/* 打开概览页并等到第一次真实渲染结束（成功或降级都算 ready）。 */
async function openOverview({ lang = 'zh', waitReady = true } = {}) {
  await rememberLanguage(lang);
  await page.goto(overviewUrl());
  await page.waitForSelector('#ovKpis .ov-kpi', { timeout: 15000 });
  if (waitReady) {
    await page.waitForSelector('body[data-ov-ready="1"]', { timeout: 15000 });
  }
}

/* 等身份探针（GET /admin/me）应答：admin-only 的用户管理侧栏项在探针给出
   admin 角色前保持 hidden（fail closed）。QA 会话是 admin，探针必然应答。 */
async function waitIdentityProbe() {
  await page.waitForSelector('.side-item[data-admin-only]:not([hidden])', { timeout: 15000 });
}

async function withOverviewRoute(payload, fn) {
  const pattern = '**/admin/overview';
  await page.route(pattern, route => route.fulfill({
    status: 200,
    contentType: 'application/json',
    body: JSON.stringify(payload),
  }));
  try {
    await fn();
  } finally {
    await page.unroute(pattern);
  }
}

function hasWindowContract(payload) {
  return Boolean(payload && typeof payload === 'object'
    && payload.window && typeof payload.window === 'object'
    && payload.summary && typeof payload.summary === 'object'
    && Array.isArray(payload.hourly));
}

/* ── 壳与 KPI 骨架 ─────────────────────────────────────────────────── */

test('overview shell renders top bar, seven side items and five KPI cards', async () => {
  await openOverview();
  await waitIdentityProbe();
  assert.equal(await page.locator('body').getAttribute('data-page'), 'overview');
  assert.equal(await page.locator('#ovKpis .ov-kpi').count(), 5,
    'the overview must render exactly five KPI cards');

  /* 顶栏：深紫壳、品牌、语言开关、搜索框、环境/JEV 状态（工具菜单已退役）。 */
  assert.equal(await page.locator('header.top').count(), 1, 'the app shell top bar is missing');
  assert.equal(await page.locator('.top .brand .mark').innerText(), 'SR');
  assert.equal(await page.locator('.top .langtog button[data-lang]').count(), 2,
    'the visible .langtog language switch must stay available on every shell page');
  assert.equal(await page.locator('#topSearch').count(), 1, 'the top search box is missing');
  assert.equal(await page.locator('#envHost').innerText(),
    new URL(routerBase).host,
    'the environment pill must show the real host, not a hard-coded environment name');
  assert.equal(await page.locator('.top nav').count(), 0,
    'the removed top-bar page tabs must not come back');

  /* 左侧栏：七项（9a 加回 测试/模型/用户管理）、顺序，只有主标签（不显示右侧
     提示词），当前页高亮；用户管理项在 admin 身份探针应答后可见。 */
  const labels = await page.locator('.side a .si-label').allInnerTexts();
  assert.deepEqual(labels,
    ['路由概览', '决策组管理', '日志管理', '决策服务管理', '测试', '模型', '用户管理'],
    'side navigation labels are wrong: ' + JSON.stringify(labels));
  assert.equal(await page.locator('.side a .si-tag').count(), 0,
    'side navigation must not render secondary hint labels');
  const hrefs = await page.locator('.side a').evaluateAll(nodes =>
    nodes.map(node => node.getAttribute('href')));
  assert.deepEqual(hrefs,
    ['index.html', 'decisions.html', 'logs.html', 'jev.html',
     'test.html', 'models.html', 'users.html']);
  const current = await page.locator('.side a.on');
  assert.equal(await current.count(), 1, 'exactly one side item must be highlighted');
  assert.match(await current.innerText(), /路由概览/);

  /* 概览页的 QA 钩子与页头刷新按钮。 */
  for (const selector of ['#ovTrend', '#ovTopModels', '#ovActiveTrees', '#ovGroups']) {
    assert.equal(await page.locator(selector).count(), 1, selector + ' is missing');
  }
  assert.equal(await page.locator('#ovRefresh').count(), 1, 'the refresh button is missing');
  assert.match(await page.locator('#ovRefresh').innerText(), /刷新/);
  /* 页头药丸已退役：窗口口径留在 KPI 脚注；「更新于」是本地 HH:MM:SS。 */
  assert.equal(await page.locator('#ovWindow').count(), 0,
    'the #ovWindow pill must be gone; the window label lives in KPI footnotes');
  assert.match(await page.locator('#ovUpdated').innerText(), /更新于 \d{2}:\d{2}:\d{2}/,
    'the updated-at stamp must render a local HH:MM:SS clock');
  /* JEV 药丸来自真实 /admin/jev：已配置时显示 service.id · model，否则显示未配置。 */
  const jevPill = await page.locator('#jevPill').innerText();
  assert.match(jevPill, /·|未配置/, 'the JEV pill must show a real service or 未配置: ' + jevPill);
});

test('overview pagehead aligns the title with the content column', async () => {
  for (const width of [1440, 1920]) {
    await page.setViewportSize({ width, height: 900 });
    await openOverview();
    const fit = await page.evaluate(() => {
      const title = document.querySelector('.pagehead h1').getBoundingClientRect();
      const card = document.querySelector('.ov-kpi').getBoundingClientRect();
      const bar = getComputedStyle(document.querySelector('.ph-title'), '::before');
      const head = getComputedStyle(document.querySelector('.pagehead'));
      return { titleX: title.x, cardX: card.x, barWidth: bar.width,
        borderBottom: head.borderBottomWidth };
    });
    assert.ok(Math.abs(fit.titleX - fit.cardX) <= 1,
      `${width}: title x ${fit.titleX} != first card x ${fit.cardX}`);
    assert.equal(fit.barWidth, '3px', 'the accent bar must be a 3px ::before');
    assert.equal(fit.borderBottom, '1px', 'the pagehead must carry the divider');
  }
});

test('overview keeps the two cards of each grid row at the same height', async () => {
  for (const width of [1440, 1920]) {
    await page.setViewportSize({ width, height: 900 });
    await openOverview();
    const rows = await page.evaluate(() => Array.from(document.querySelectorAll('.ov-grid > section'))
      .map(node => {
        const rect = node.getBoundingClientRect();
        return {
          cls: node.className,
          top: rect.top,
          height: rect.height,
          marginTop: getComputedStyle(node).marginTop
        };
      }));
    assert.equal(rows.length, 4, 'the overview grid must hold four cards');
    /* 行 1 = 趋势图 + TOP5，行 2 = 活跃决策组 + 占比。`shared.css` 的
       `.card + .card{margin-top:12px}` 放进栅格后会把第 2 张卡片整体下推 12px、
       高度也比同行少 12px；同一行必须同顶同高。 */
    [[rows[0], rows[1]], [rows[2], rows[3]]].forEach(([first, second], index) => {
      assert.equal(second.marginTop, '0px',
        `${width}: row ${index + 1} card kept the stacked-card margin: ` + second.cls);
      assert.ok(Math.abs(first.top - second.top) <= 1,
        `${width}: row ${index + 1} tops differ (${first.top} vs ${second.top})`);
      assert.ok(Math.abs(first.height - second.height) <= 1,
        `${width}: row ${index + 1} heights differ (${first.height} vs ${second.height})`);
    });
  }
});

test('overview remaining pages inherit the shell and highlight their own side item', async () => {
  await page.goto(consoleUrl('jev.html'));
  await page.waitForSelector('header.top', { timeout: 15000 });
  assert.equal(await page.locator('.side a').count(), 7,
    'jev.html did not get the seven-item side navigation');
  assert.equal(await page.locator('.shell-main').count(), 1,
    'jev.html content was not moved into .shell-main');
  assert.equal(await page.locator('.pagehead .crumb').innerText(), '智能路由',
    'jev.html pagehead crumb must be the shared shell.brand');
  const jevCurrent = await page.locator('.side a.on').innerText();
  assert.match(jevCurrent, /决策服务管理/, 'jev.html must highlight 决策服务管理');
  const overflow = await page.evaluate(() =>
    document.documentElement.scrollWidth - window.innerWidth);
  assert.ok(overflow <= 1, 'jev.html overflows horizontally inside the shell: ' + overflow);

  await page.goto(consoleUrl('logs.html'));
  await page.waitForSelector('header.top', { timeout: 15000 });
  assert.equal(await page.locator('.pagehead .crumb').innerText(), '智能路由',
    'logs.html pagehead crumb must be the shared shell.brand');
  const logsCurrent = await page.locator('.side a.on').innerText();
  assert.match(logsCurrent, /日志管理/, 'logs.html must highlight 日志管理');

  /* 决策组管理页由并列任务实现：存在时校验其高亮，缺失时不伪装成通过。 */
  const decisions = await fetch(consoleUrl('decisions.html'));
  if (decisions.ok) {
    await page.goto(consoleUrl('decisions.html'));
    await page.waitForSelector('header.top', { timeout: 15000 });
    assert.equal(await page.locator('.pagehead .crumb').innerText(), '智能路由',
      'decisions.html pagehead crumb must be the shared shell.brand');
    const decisionsCurrent = await page.locator('.side a.on').innerText();
    assert.match(decisionsCurrent, /决策组管理/, 'decisions.html must highlight 决策组管理');
  } else {
    console.log('[overview] decisions.html is not available yet; side highlight will be covered after integration');
  }
});

/* ── 概览内容：真实接口 + 空数据/契约数据的确定性渲染 ─────────────── */

test('overview refresh button really re-fetches /admin/overview', async () => {
  await openOverview();
  const response = page.waitForResponse(
    res => new URL(res.url()).pathname === '/admin/overview' && res.request().method() === 'GET',
    { timeout: 15000 });
  await page.locator('#ovRefresh').click();
  await response;
  /* data-ov-ready 在点击时先归零、本次绘制完成后才回到 1：等它 + 按钮恢复可点，
     不会把上一轮已完成状态误当成这一轮已完成。 */
  await page.waitForSelector('body[data-ov-ready="1"]');
  await page.waitForFunction(() => !document.getElementById('ovRefresh').disabled,
    null, { timeout: 15000 });
  assert.equal(await page.locator('#ovRefresh').isDisabled(), false,
    'the refresh button stayed disabled after a successful reload');
});

test('overview renders the real decision-event window payload when the endpoint is ready', async () => {
  /* 先制造一条真实决策事件，保证窗口里至少有一个样本；再读同一接口的字段。 */
  await api('POST', '/v1/chat/completions', {
    model: 'ignored',
    messages: [{ role: 'user', content: 'overview window sample' }],
    stream: false,
  });
  await waitForDecisionLogs();
  let payload = null;
  try {
    payload = await api('GET', '/admin/overview');
  } catch (error) {
    payload = null;
  }
  await openOverview();
  if (!hasWindowContract(payload)) {
    /* 后端窗口契约尚未上线时，页面必须诚实降级为 — 而不是报错或编造数据。 */
    console.log('[overview] /admin/overview window contract not available yet; asserting — degradation only');
    assert.equal(await page.locator('#ovKpiRequests').innerText(), '—');
    const cells = await page.locator('#ovActiveTrees td.mono').allInnerTexts();
    assert.ok(cells.length > 0 && cells.every(cell => cell.trim() === '—'),
      'without a tree projection the request/success cells must stay em dashes: ' + JSON.stringify(cells));
    assert.equal(await page.locator('#ovTopModels .ov-empty').count(), 1);
    assert.equal(await page.locator('#ovGroups .ov-empty').count(), 1);
    return;
  }
  assert.ok(payload.summary.requests >= 1,
    'a real request was made but the overview window summary did not count it');
  assert.ok(Array.isArray(payload.hourly) && payload.hourly.length >= 1,
    'the overview must expose hourly samples for the retained events');
  const rendered = {
    text: await page.locator('#ovKpiRequests').innerText(),
    trend: await page.locator('#ovTrend svg').count(),
    window: await page.locator('#ovKpiRequestsSub').innerText(),
  };
  assert.equal(rendered.trend, 1, 'the hourly trend SVG did not render from real samples');
  assert.equal(rendered.text, Math.round(payload.summary.requests).toLocaleString('zh-CN'),
    'the request KPI does not match the real /admin/overview summary');
  assert.match(rendered.window, /当前缓存窗口/,
    'the KPI window footnote is missing: ' + rendered.window);
  assert.ok(rendered.window.includes(`${payload.window.ring_size}/${payload.window.ring_limit}`),
    'the window must report the actual configured capacity and cached count');
  /* 公共文案不得宣称某个具体日志后端：Memory 与 VictoriaLogs 共用同一接口。 */
  for (const forbidden of ['内存', 'in-memory', '重启清空', 'cleared on restart']) {
    assert.ok(!rendered.window.includes(forbidden),
      'the public window label must not claim a backend: ' + rendered.window);
  }
  /* 有真实 jev_last 时，卡片必须与最近一次调用的成败一致。 */
  if (payload.summary && payload.summary.jev_last) {
    const expected = payload.summary.jev_last.failed ? 'ERROR' : '健康';
    assert.equal(await page.locator('#ovKpiJev').innerText(), expected,
      'the JEV card must follow the latest call, not the window totals');
  }
  assert.ok(await page.locator('#ovTopModels .ov-rank-item').count() <= 5,
    'the target-model ranking must cap at five rows');
});

test('overview degrades to em dashes and empty states for an empty window', async () => {
  await withOverviewRoute(EMPTY_OVERVIEW, async () => {
    await openOverview();
    /* 「活跃决策组」来自 GET /admin/trees，与最近窗口无关：窗口为空时它仍是真实
       的启用数量，其余四张窗口 KPI 才必须全部为 —。 */
    const trees = await api('GET', '/admin/trees');
    const enabled = (trees.trees || []).filter(tree => tree.enabled).length;
    const values = await page.locator('#ovKpis .ov-kpi-v').allInnerTexts();
    assert.deepEqual(values, ['—', String(enabled), '—', '—', '—'],
      'empty window values must render as an em dash: ' + JSON.stringify(values));
    assert.match(await page.locator('#ovKpiJevSub').innerText(), /最近窗口无决策模型调用/);
    assert.equal(await page.locator('#ovTrend .ov-empty').count(), 1,
      'an empty hourly window must render the empty state, not a fake chart');
    assert.equal(await page.locator('#ovTopModels .ov-empty').count(), 1);
    assert.equal(await page.locator('#ovGroups .ov-empty').count(), 1);
    /* 活跃组清单来自 /admin/trees：有启用组时行还在，但窗口列必须是 —；
       没有启用组时才显示空态。两种都不能编造请求数。 */
    if (enabled > 0) {
      const cells = await page.locator('#ovActiveTrees td.mono').allInnerTexts();
      assert.ok(cells.length > 0 && cells.every(cell => cell.trim() === '—'),
        'the active-group request/success cells must stay em dashes: ' + JSON.stringify(cells));
    } else {
      const tableText = await page.locator('#ovActiveTrees').innerText();
      assert.match(tableText, /暂无数据/, 'the active-group table must show an empty state');
    }
    assert.equal(await page.locator('.toast').count(), 0,
      'a missing overview payload must not raise an error toast');
  });
});

test('overview renders the documented window contract (KPIs, dual-axis chart, TOP5, share)', async () => {
  await withOverviewRoute(SYNTHETIC_OVERVIEW, async () => {
    await openOverview();
    assert.equal(await page.locator('#ovKpiRequests').innerText(), '2');
    /* KPI 标题属于确定性契约，不依赖真实后端窗口里有没有样本。 */
    assert.equal(await page.locator('.ov-kpi[data-kpi="latency"] .ov-kpi-h').innerText(),
      '平均决策耗时', 'the latency KPI must carry the decision-time title');
    assert.equal(await page.locator('#ovKpiLatency').innerText(), '30.0 ms');
    assert.equal(await page.locator('#ovKpiSuccess').innerText(), '100.0%');
    assert.equal(await page.locator('#ovKpiJev').innerText(), '健康');
    assert.equal(await page.locator('.ov-kpi[data-kpi="jev"].is-healthy').count(), 1);
    assert.match(await page.locator('#ovKpiJevSub').innerText(),
      /最近一次调用成功/);
    assert.match(await page.locator('#ovKpiRequestsSub').innerText(),
      /当前缓存窗口 · 已保留 2\/50 条/,
      'the window footnote must show the retained ring size');

    /* 双轴趋势：两条折线 + 渐变面积，图例标注请求/兜底。 */
    assert.equal(await page.locator('#ovTrend svg').count(), 1);
    assert.equal(await page.locator('#ovTrend .ov-line.req').count(), 1);
    assert.equal(await page.locator('#ovTrend .ov-line.fb').count(), 1);
    assert.match(await page.locator('#ovTrend .ov-legend').innerText(), /请求数[\s\S]*兜底数/);

    /* TOP5 最多 5 行；排名字母从 1 开始；模型与供应商来自 payload。 */
    const rows = page.locator('#ovTopModels .ov-rank-item');
    assert.equal(await rows.count(), 5, 'TOP5 must cap at five rows even when more models exist');
    assert.deepEqual(await page.locator('#ovTopModels .ov-rank-badge').allInnerTexts(),
      ['1', '2', '3', '4', '5']);
    const topText = await page.locator('#ovTopModels').innerText();
    assert.match(topText, /qa-target-a/);
    assert.match(topText, /qa-provider-a/);
    assert.match(topText, /未知/, 'a model without a provider must be labelled 未知');

    /* 决策组请求占比环形图：两分片各 50%，环上百分比 + 图例 + 中心总数。 */
    assert.equal(await page.locator('#ovGroups .ov-donut-slice').count(), 2);
    assert.equal(await page.locator('#ovGroups .ov-donut-pct').count(), 2);
    /* 环上百分比标签必须真的落在 SVG 视口内：viewBox 一旦贴边，左右两个
       50% 标签会被裁成 "0.0%"/"50.0"（屏幕上看不见，只数元素是测不出来的）。
       这里用真实 getBoundingClientRect 比对标签盒与 .ov-donut 外框（±1px）。 */
    const labelFit = await page.evaluate(() => {
      const svg = document.querySelector('#ovGroups .ov-donut');
      const box = svg.getBoundingClientRect();
      return [...svg.querySelectorAll('.ov-donut-pct')].map(node => {
        const rect = node.getBoundingClientRect();
        return {
          text: node.textContent,
          left: rect.left, right: rect.right, top: rect.top, bottom: rect.bottom,
          boxLeft: box.left, boxRight: box.right, boxTop: box.top, boxBottom: box.bottom,
        };
      });
    });
    assert.equal(labelFit.length, 2,
      'the 50/50 fixture must render one on-ring label per slice');
    for (const label of labelFit) {
      assert.ok(label.left >= label.boxLeft - 1 && label.right <= label.boxRight + 1,
        `on-ring label ${label.text} is clipped by the SVG viewport horizontally: `
        + `label [${label.left.toFixed(1)}, ${label.right.toFixed(1)}] `
        + `outside svg [${label.boxLeft.toFixed(1)}, ${label.boxRight.toFixed(1)}]`);
      assert.ok(label.top >= label.boxTop - 1 && label.bottom <= label.boxBottom + 1,
        `on-ring label ${label.text} is clipped by the SVG viewport vertically: `
        + `label [${label.top.toFixed(1)}, ${label.bottom.toFixed(1)}] `
        + `outside svg [${label.boxTop.toFixed(1)}, ${label.boxBottom.toFixed(1)}]`);
    }
    /* 中心总数是 SVG <text>：Playwright 的 innerText() 只接受 HTMLElement，
       SVG 会抛 "Node is not an HTMLElement"，所以这里读 textContent。 */
    assert.equal(await page.locator('#ovGroups .ov-donut-total').textContent(), '2');
    assert.equal(await page.locator('#ovGroups .ov-group-row').count(), 2);
    const groupText = await page.locator('#ovGroups').innerText();
    assert.match(groupText, /50\.0%/);
    assert.match(groupText, /qa-second-group/,
      'a tree id missing from /admin/trees must fall back to the raw id');

    /* 活跃决策组表：启用的组 + 最近窗口请求数 + 成功率 + 查看画布。 */
    const treeRow = page.locator('#ovActiveTrees tr', { hasText: TREE_ID });
    assert.equal(await treeRow.count(), 1, 'the enabled decision group is missing from the table');
    /* 活跃组计数来自真实 GET /admin/trees，不写死夹具数量。 */
    const realTrees = await api('GET', '/admin/trees');
    const enabledCount = (realTrees.trees || []).filter(tree => tree.enabled).length;
    assert.equal(await page.locator('#ovTreesSub').innerText(),
      `已启用 ${enabledCount} / 共 ${realTrees.trees.length}`);
    const treeText = await treeRow.innerText();
    assert.match(treeText, /100\.0%/, 'the group success rate was not derived from count/failed');
    const canvasLink = treeRow.locator('.ov-canvas-link');
    assert.equal(await canvasLink.getAttribute('href'), 'routing.html?tree=' + TREE_ID);
  });
});

test('overview group donut hides the on-ring label for a single full slice', async () => {
  await withOverviewRoute({
    ...SYNTHETIC_OVERVIEW,
    trees: [{ tree_id: TREE_ID, count: 2, failed: 0 }],
  }, async () => {
    await openOverview();
    assert.equal(await page.locator('#ovGroups .ov-donut-slice').count(), 1);
    assert.equal(await page.locator('#ovGroups .ov-donut-pct').count(), 0,
      'a single full-ring slice must not carry an on-ring percentage');
    assert.match(await page.locator('#ovGroups').innerText(), /100\.0%/);
  });
});

test('overview group donut covers unknown, disabled, others and descending order', async () => {
  /* /admin/trees 只提供组名与启用状态：用路由夹具造一个停用组，
     不改后端、不在真实目录里建组。 */
  const treesPattern = '**/admin/trees';
  await page.route(treesPattern, route => route.fulfill({
    status: 200,
    contentType: 'application/json',
    body: JSON.stringify({
      trees: [
        { id: TREE_ID, name: '电力优先决策组', enabled: true },
        { id: 'qa-stopped-group', name: '历史停用组', enabled: false },
      ],
      graph_status: { default_tree_id: TREE_ID, enabled_tree_ids: [TREE_ID] },
    }),
  }));
  try {
    await withOverviewRoute({
      ...SYNTHETIC_OVERVIEW,
      window: { ...SYNTHETIC_OVERVIEW.window, ring_size: 20 },
      /* 7 行合计 20 次请求：success/failed/rate 与 requests 保持一致，
         不留下「总请求 20 但成功 2」的自相矛盾夹具。 */
      summary: {
        ...SYNTHETIC_OVERVIEW.summary,
        requests: 20, success: 20, failed: 0, route_success_rate: 1,
      },
      /* 7 行不同计数：前 6 行各占一片，第 7 行并入「其他」；按计数降序。 */
      trees: [
        { tree_id: TREE_ID, count: 7, failed: 0 },
        { tree_id: 'qa-stopped-group', count: 5, failed: 0 },
        { tree_id: null, count: 3, failed: 0 },
        { tree_id: 'qa-fourth-group', count: 2, failed: 0 },
        { tree_id: 'qa-fifth-group', count: 1, failed: 0 },
        { tree_id: 'qa-sixth-group', count: 1, failed: 0 },
        { tree_id: 'qa-seventh-group', count: 1, failed: 0 },
      ],
    }, async () => {
      await openOverview();
      assert.equal(await page.locator('#ovGroups .ov-donut-slice').count(), 7,
        'top 6 rows plus the 其他 bucket must become seven ring slices');
      const rows = await page.locator('#ovGroups .ov-group-row').evaluateAll(nodes =>
        nodes.map(node => ({
          name: node.querySelector('.ov-group-name').textContent,
          count: Number(node.querySelector('.ov-group-val b').textContent.replace(/,/g, '')),
          tag: node.querySelector('.ov-group-tag')
            ? node.querySelector('.ov-group-tag').textContent : null,
        })));
      assert.equal(rows.length, 7,
        'the legend must show every slice: ' + JSON.stringify(rows));
      /* 降序：首行即最大计数，后续计数单调不增。 */
      assert.equal(rows[0].name, '电力优先决策组',
        'the first legend row must be the largest group: ' + JSON.stringify(rows[0]));
      assert.equal(rows[0].count, 7);
      assert.deepEqual(rows.map(row => row.count), [7, 5, 3, 2, 1, 1, 1],
        'the legend must be sorted by count descending: ' + JSON.stringify(rows));
      /* null tree_id → 未知。 */
      const unknown = rows.filter(row => row.name === '未知');
      assert.equal(unknown.length, 1,
        'a null tree_id must be labelled 未知: ' + JSON.stringify(rows));
      assert.equal(unknown[0].count, 3);
      /* /admin/trees 里 enabled=false 的组 → 「已停用」标签（且只有它有标签）。 */
      const stopped = rows.filter(row => row.name === '历史停用组');
      assert.equal(stopped.length, 1,
        'a tree disabled in /admin/trees must still be named from the catalog: ' + JSON.stringify(rows));
      assert.equal(stopped[0].tag, '已停用',
        'a group disabled in /admin/trees must carry the 已停用 tag: ' + JSON.stringify(stopped[0]));
      assert.equal(rows.filter(row => row.tag).length, 1,
        'only the disabled group may carry a tag: ' + JSON.stringify(rows));
      /* >6 组：第 7 行起的计数归入「其他」。 */
      assert.equal(rows[6].name, '其他',
        'rows beyond the top 6 must be merged into 其他: ' + JSON.stringify(rows));
      assert.equal(rows[6].count, 1);
      assert.equal(rows.filter(row => row.name === '其他').length, 1);
    });
  } finally {
    await page.unroute(treesPattern);
  }
});

test('overview JEV health card follows the latest call, not the window totals', async () => {
  /* 历史失败（12/35）但最近一次调用成功：必须是绿色健康。 */
  await withOverviewRoute({
    ...SYNTHETIC_OVERVIEW,
    summary: {
      ...SYNTHETIC_OVERVIEW.summary, jev_calls: 35, jev_failures: 12,
      jev_last: { ts: '2026-01-01T10:00:00+08:00', failed: false },
    },
  }, async () => {
    await openOverview();
    assert.equal(await page.locator('#ovKpiJev').innerText(), '健康',
      'a successful latest call must win over old failures in the window');
    assert.equal(await page.locator('.ov-kpi[data-kpi="jev"].is-healthy').count(), 1);
    assert.match(await page.locator('#ovKpiJevSub').innerText(), /最近一次调用成功/);
  });
  /* 最近一次调用失败：ERROR，即使之前有成功调用。 */
  await withOverviewRoute({
    ...SYNTHETIC_OVERVIEW,
    summary: {
      ...SYNTHETIC_OVERVIEW.summary, jev_calls: 35, jev_failures: 12,
      jev_last: { ts: '2026-01-01T10:30:00+08:00', failed: true },
    },
  }, async () => {
    await openOverview();
    assert.equal(await page.locator('#ovKpiJev').innerText(), 'ERROR');
    assert.equal(await page.locator('.ov-kpi[data-kpi="jev"].is-error').count(), 1);
    assert.match(await page.locator('#ovKpiJevSub').innerText(), /最近一次调用失败/);
  });
  /* 未配置：目录为空。 */
  const jevPattern = '**/admin/jev';
  await page.route(jevPattern, route => route.fulfill({
    status: 200, contentType: 'application/json', body: JSON.stringify({ services: [] }),
  }));
  try {
    await withOverviewRoute(SYNTHETIC_OVERVIEW, async () => {
      await openOverview();
      assert.equal(await page.locator('#ovKpiJev').innerText(), '未配置');
      assert.equal(await page.locator('.ov-kpi[data-kpi="jev"].is-muted').count(), 1);
      assert.match(await page.locator('#ovKpiJevSub').innerText(), /core\.json 未配置 jev\.services/);
    });
  } finally {
    await page.unroute(jevPattern);
  }
  /* 目录请求失败：降级为 —，不编造「未配置」。
     同时带上失败的最新调用，钉住优先级：没有目录就无法把失败归因到具名服务，
     所以「目录加载失败」必须压过 ERROR，而不是显示半截归因的红色状态。
     abort 会让浏览器记录资源加载失败（概览卡与顶栏 JEV 药丸各请求一次）：
     每次 abort 前登记一条预期 console error，避免被全局错误守卫误判为页面缺陷。 */
  await page.route(jevPattern, route => {
    expectHttpStatusError({ url: /\/admin\/jev$/, status: /net::ERR_FAILED/ });
    route.abort();
  });
  try {
    await withOverviewRoute({
      ...SYNTHETIC_OVERVIEW,
      summary: {
        ...SYNTHETIC_OVERVIEW.summary, jev_failures: 1,
        jev_last: { ts: '2026-01-01T10:30:00+08:00', failed: true },
      },
    }, async () => {
      await openOverview();
      assert.equal(await page.locator('#ovKpiJev').innerText(), '—',
        'a failed catalog request must win over the observed failure count (no fabricated attribution)');
      assert.equal(await page.locator('.ov-kpi[data-kpi="jev"].is-muted').count(), 1);
      assert.match(await page.locator('#ovKpiJevSub').innerText(), /JEV 目录加载失败/);
    });
  } finally {
    await page.unroute(jevPattern);
    resetExpectedHttpStatusErrors();
  }
});

test('overview JEV card stays unknown when the latest-call verdict is missing', async () => {
  /* 全缺：旧版 /admin/overview（或降级 payload）没有 jev_calls/jev_failures/jev_last 时，
     「不知道」绝不能画成「无调用」或「全部成功」。真实 /admin/jev 保留，
     证明这是「目录已加载、最近调用结果未知」的未知态，不是未配置态。 */
  const withoutVerdict = {
    ...SYNTHETIC_OVERVIEW,
    summary: { ...SYNTHETIC_OVERVIEW.summary },
  };
  delete withoutVerdict.summary.jev_calls;
  delete withoutVerdict.summary.jev_failures;
  delete withoutVerdict.summary.jev_last;
  await withOverviewRoute(withoutVerdict, async () => {
    await openOverview();
    assert.equal(await page.locator('#ovKpiJev').innerText(), '—',
      'a missing latest-call verdict must degrade to an em dash, never to a healthy verdict');
    assert.equal(await page.locator('.ov-kpi[data-kpi="jev"].is-muted').count(), 1);
    assert.equal(await page.locator('.ov-kpi[data-kpi="jev"].is-healthy').count(), 0);
    assert.match(await page.locator('#ovKpiJevSub').innerText(), /最近一次调用结果不可用/);
  });
  /* 半缺：有调用计数但没有 jev_last。计数不能代替最近一次调用的成败，
     否则会退化成绿色的「健康」——同样是编造的结论。 */
  const partialVerdict = {
    ...SYNTHETIC_OVERVIEW,
    summary: { ...SYNTHETIC_OVERVIEW.summary, jev_calls: 2, jev_failures: 0 },
  };
  delete partialVerdict.summary.jev_last;
  await withOverviewRoute(partialVerdict, async () => {
    await openOverview();
    assert.equal(await page.locator('#ovKpiJev').innerText(), '—');
    assert.equal(await page.locator('.ov-kpi[data-kpi="jev"].is-muted').count(), 1);
    assert.equal(await page.locator('.ov-kpi[data-kpi="jev"].is-healthy').count(), 0,
      'window totals must not be interpreted as the latest call outcome');
    assert.match(await page.locator('#ovKpiJevSub').innerText(), /最近一次调用结果不可用/);
  });
});

/* ── 语言、示例数据与响应式 ────────────────────────────────────────── */

test('overview language toggle repaints KPI titles and side navigation', async () => {
  await openOverview({ lang: 'zh' });
  /* 七项侧栏包含 admin-only 的用户管理项：等身份探针应答后再比较标签
     （hidden 的项没有渲染文本，allInnerTexts 会漏掉它）。 */
  await waitIdentityProbe();
  const zhFirst = await page.locator('.ov-kpi-h').first().innerText();
  assert.equal(zhFirst, '请求数');
  const zhStamp = await page.locator('#ovUpdated').innerText();
  assert.match(zhStamp, /更新于 \d{2}:\d{2}:\d{2}/,
    'the zh updated-at stamp must be local HH:MM:SS: ' + zhStamp);
  const stampClock = zhStamp.match(/(\d{2}:\d{2}:\d{2})/)[1];
  await page.locator('.langtog button[data-lang="en"]').click();
  await page.waitForFunction(() => document.documentElement.lang === 'en');
  await waitFor(() => document.querySelector('.ov-kpi-h').textContent === 'Requests');
  assert.equal(await page.locator('.ov-kpi-h').first().innerText(), 'Requests');
  assert.equal(await page.locator('#ovRefresh').innerText(), 'Refresh');
  await waitFor(() => /Updated \d{2}:\d{2}:\d{2}/
    .test(document.getElementById('ovUpdated').textContent || ''));
  const enStamp = await page.locator('#ovUpdated').innerText();
  assert.match(enStamp, /Updated \d{2}:\d{2}:\d{2}/);
  assert.equal(enStamp.match(/(\d{2}:\d{2}:\d{2})/)[1], stampClock,
    'switching language must repaint the updated-at stamp, not reset it');
  assert.deepEqual(await page.locator('.side a .si-label').allInnerTexts(),
    ['Overview', 'Decision groups', 'Log management', 'Decision services',
     'Test', 'Models', 'Users'],
    'the side navigation did not switch to English');
  await page.locator('.langtog button[data-lang="zh"]').click();
  await page.waitForFunction(() => document.documentElement.lang === 'zh-CN');
  await waitFor(() => document.querySelector('.ov-kpi-h').textContent === '请求数');
  await waitFor(() => /更新于 \d{2}:\d{2}:\d{2}/
    .test(document.getElementById('ovUpdated').textContent || ''));
  const zhAgain = await page.locator('#ovUpdated').innerText();
  assert.match(zhAgain, /更新于 \d{2}:\d{2}:\d{2}/);
  assert.equal(zhAgain.match(/(\d{2}:\d{2}:\d{2})/)[1], stampClock,
    'switching back to zh must keep the same updated-at timestamp');
});

test('overview source contains no design-mock numbers or versions', async () => {
  for (const file of ['index.html', 'overview.js', 'overview.css']) {
    const response = await fetch(consoleUrl(file));
    assert.equal(response.status, 200, file + ' is not served');
    const text = await response.text();
    for (const marker of DESIGN_SAMPLE_MARKERS) {
      assert.equal(text.includes(marker), false,
        file + ' still hard-codes the design mock value ' + JSON.stringify(marker));
    }
  }
  await openOverview();
  const bodyText = await page.locator('body').innerText();
  for (const marker of DESIGN_SAMPLE_MARKERS) {
    assert.equal(bodyText.includes(marker), false,
      'the rendered overview exposes the design mock value ' + JSON.stringify(marker));
  }
});

test('overview has no horizontal overflow at 1440×900, 1920×1080 and 390×844', async () => {
  await openOverview();
  const bands = [
    { name: '1440x900', width: 1440, height: 900 },
    { name: '1920x1080', width: 1920, height: 1080 },
    { name: '390x844', width: 390, height: 844 },
  ];
  try {
    for (const band of bands) {
      await page.setViewportSize({ width: band.width, height: band.height });
      await page.waitForTimeout(150);
      const fit = await page.evaluate(() => ({
        innerWidth: window.innerWidth,
        documentWidth: document.documentElement.scrollWidth,
        bodyWidth: document.body.scrollWidth,
        topWidth: document.querySelector('header.top').scrollWidth,
      }));
      assert.ok(fit.documentWidth <= fit.innerWidth + 1,
        `${band.name} overflows horizontally: ${JSON.stringify(fit)}`);
      assert.ok(fit.bodyWidth <= fit.innerWidth + 1,
        `${band.name} body overflows horizontally: ${JSON.stringify(fit)}`);
      assert.ok(fit.topWidth <= fit.innerWidth + 1,
        `${band.name} top bar overflows horizontally: ${JSON.stringify(fit)}`);
      /* 窄屏侧栏变成横向滚动条：自身可滚动，但不能撑破页面。 */
      if (band.width <= 900) {
        const side = await page.evaluate(() => {
          const nav = document.querySelector('.side .side-nav');
          return { scrollWidth: nav.scrollWidth, clientWidth: nav.clientWidth };
        });
        assert.ok(side.scrollWidth >= side.clientWidth,
          `${band.name}: the side navigation lost its horizontal layout`);
      }
    }
  } finally {
    await page.setViewportSize({ width: 1440, height: 960 });
  }
});

/* ── 首页职责与账号页面（9a 回归）──────────────────────────────────── */

test('overview index is the dashboard; account pages are back and the identity chip probes /admin/me', async () => {
  /* 身份芯片探针发生在页面加载时：先登记监听，再打开概览页。 */
  const meRequests = [];
  const onRequest = request => {
    if (new URL(request.url()).pathname === '/admin/me') {
      meRequests.push({
        url: request.url(),
        authorization: request.headers()['authorization'] || '',
      });
    }
  };
  page.on('request', onRequest);
  try {
    await openOverview();
    assert.equal(await page.locator('#testStatus').count(), 0,
      'the dashboard must not keep the old test-chat DOM (Test Chat lives on test.html)');
    assert.equal(await page.locator('#testMessages').count(), 0);

    /* 9a 界面回归：测试对话/模型页重新被服务（Test Chat 在 test.html，不在首页）。 */
    for (const name of ['test.html', 'models.html', 'test.js', 'models.js']) {
      const response = await fetch(consoleUrl(name));
      assert.equal(response.status, 200,
        name + ' must be served again in the open-source console');
    }

    /* 登录必需的壳：用户芯片请求 GET /admin/me（带 Bearer 会话），应答后显示
       邮箱 + 角色 + 用户管理/退出入口；工具菜单仍然退役。 */
    await waitIdentityProbe();
    assert.equal(await page.locator('#toolBox').count(), 0,
      'the removed tool menu must not come back');
    assert.equal(await page.locator('#toolTrigger').count(), 0,
      'the removed tool menu trigger must not come back');
    await page.waitForSelector('#userBox:not([hidden])', { timeout: 15000 });
    assert.equal(await page.locator('#userEmail').innerText(), QA_ADMIN_EMAIL,
      'the identity chip must show the signed-in admin email');
    assert.equal(await page.locator('#logoutBtn').count(), 1,
      'the logout entry must exist in the user menu');
    /* 用户菜单默认收起：打开后 admin 会话必须看到 用户管理 + 退出。 */
    await page.locator('#userTrigger').click();
    await page.waitForSelector('#userMenu:not([hidden])', { timeout: 4000 });
    assert.equal(await page.locator('#menuUsers').isVisible(), true,
      'the admin session must see the 用户管理 menu entry');
    assert.equal(await page.locator('#logoutBtn').isVisible(), true,
      'the admin session must see the 退出 menu entry');

    assert.ok(meRequests.length >= 1,
      'the dashboard identity chip must probe GET /admin/me');
    for (const request of meRequests) {
      assert.match(request.authorization, /^Bearer /,
        'the /admin/me probe must carry the Bearer session token');
    }
  } finally {
    page.off('request', onRequest);
  }
});

test('overview README asset retake (QA_SCREENSHOTS=1 only)', async () => {
  /* 契约用例已经制造真实事件：直接对真实渲染补拍 assets/routepilot/{zh,en}/overview.png。
     截图前先断言捕获的是真实数据态（请求数不是 —、图例非空），绝不用降级画面
     覆盖已提交资产；固定 sleep 换成确定性的「更新于」+ 图例等待。 */
  if (!WRITE_SHOTS) return;
  for (const lang of ['zh', 'en']) {
    await rememberLanguage(lang);
    await page.setViewportSize({ width: 1440, height: 1000 });
    await page.goto(overviewUrl());
    await page.waitForSelector('body[data-ov-ready="1"]', { timeout: 15000 });
    const stamp = lang === 'zh' ? /更新于 \d{2}:\d{2}:\d{2}/ : /Updated \d{2}:\d{2}:\d{2}/;
    await page.waitForFunction(
      source => new RegExp(source).test(
        (document.getElementById('ovUpdated') || {}).textContent || ''),
      stamp.source,
      { timeout: 15000 });
    await page.waitForSelector('#ovGroups .ov-group-row', { timeout: 15000 });
    assert.notEqual(await page.locator('#ovKpiRequests').innerText(), '—',
      'refusing to overwrite the README asset with a degraded request KPI');
    assert.ok(await page.locator('#ovGroups .ov-group-row').count() >= 1,
      'refusing to overwrite the README asset with an empty donut legend');
    const target = path.join(ROOT, 'assets', 'routepilot', lang, 'overview.png');
    await page.screenshot({ path: target });
    console.log('[overview] README asset →', target);
  }
});

await runIfMain(import.meta.url);
