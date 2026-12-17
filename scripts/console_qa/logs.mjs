/* RoutePilot 控制台 QA · 计算日志页用例（logs.html：分阶段计算视图、失败 trace、移动端布局）
   ------------------------------------------------------------------
   本文件只注册用例，不启动服务，也不持有页面状态：真实启动、mock、浏览器、
   管理面 API 与 teardown 全部由 ../console_qa.mjs 提供（同一进程内单页顺序执行）。
   入口：`npm run check:console`（全量）或 `QA_ONLY=<正则> node scripts/console_qa.mjs`；
   也可单独执行：`node scripts/console_qa/logs.mjs`。
   ------------------------------------------------------------------ */

import assert from 'node:assert/strict';
import fs from 'node:fs';
import {
  EXAMPLE,
  EXAMPLE_ROOT,
  MOD,
  S1_TEXT,
  TREE_ID,
  api,
  assertIncludes,
  expectHttpStatusError,
  page,
  restartRouter,
  resetExpectedHttpStatusErrors,
  routerBase,
  runIfMain,
  test,
  waitFor,
  waitForDecisionLogs
} from '../console_qa.mjs';

test('calculation-log renders staged process from a real request', async () => {
  await api('POST', '/v1/chat/completions', {
    model: 'ignored',
    messages: [{ role: 'user', content: S1_TEXT }],
    stream: false,
});
  await waitForDecisionLogs();
  await page.goto(routerBase + '/console/logs.html');
  await page.waitForSelector('.lg-row');
  await page.locator('.lg-row').first().click();
  await page.waitForSelector('.lg-item.open .lg-rail');

  const open = page.locator('.lg-item.open');
  /* 计算日志展示契约：只渲染 trace 里实际出现的阶段，阶段 id 即引擎的 phase。
     决策日志是内核决策事件的回放：它只记录决策（选图/选路/调度），不记录上游
     执行结果，因此没有 request_outcome 阶段（执行结果回写属于后续任务）。 */
  const phases = (await open.locator('.lg-stage-name small').allInnerTexts())
    .map(text => text.split(' · ')[0]);
  assert.deepEqual(phases,
    ['period', 'initial', 'condition', 'jev-wave-1', 'final', 'schedule']);
  assert.equal(await open.locator('.lg-stage').count(), 6);
  assert.equal(await open.locator('.lg-status').count(), 1);
  assertIncludes(await open.innerText(), 'power-target');
  assertIncludes(await open.innerText(), 'qwen3.8-flash-sft');

  /* 计算日志只统计决策耗时（routing_ms + jev_ms），不把上游状态或端到端
     总耗时混进智能路由的口径。页头 KPI 指标条已整体移除：决策耗时口径只留在
     行内延迟列的 title 与展开详情的 metrics 里。 */
  const labels = await page.evaluate(async () => {
    const { t } = await import('/console/i18n.js');
    return { latency: t('logs.stat.latency'), model: t('logs.decisionModel') };
  });
  assert.equal(await page.locator('#kpis, .headmeta .lg-kpis').count(), 0,
    'the header KPI strip is back');
  const latencyTitle = await page.locator('.lg-item .lg-lat').first().getAttribute('title');
  assertIncludes(latencyTitle, labels.latency);
  assert.equal(/总耗时|Total time/.test(latencyTitle), false,
    'the row latency title reports end-to-end time: ' + latencyTitle);
  const metrics = (await open.locator('.lg-detail-metrics').innerText()).replace(/\s+/g, ' ');
  assertIncludes(metrics, labels.latency);
  assertIncludes(metrics, labels.model);
  assert.equal(/总耗时|Total time|上游状态|Upstream status/.test(metrics), false,
    'expanded metrics still report upstream/end-to-end facts: ' + metrics);

  /* 折叠行的计算路径只画路由决策，不画上游执行结果。 */
  const chain = (await page.locator('.lg-item .lg-chain').first().innerText()).replace(/\s+/g, ' ');
  assert.equal(/执行结果/.test(chain), false, 'the collapsed path still includes the execution result');
});

test('calculation-log-phase-order-matches-engine', async () => {
  await api('POST', '/v1/chat/completions', {
    model: 'ignored',
    messages: [{ role: 'user', content: S1_TEXT }],
    stream: false,
});
  await waitForDecisionLogs();
  await page.goto(routerBase + '/console/logs.html');
  await page.locator('.lg-row').first().click();
  await page.waitForSelector('.lg-item.open .lg-rail');
  const phases = (await page.locator('.lg-item.open .lg-stage-name small').allInnerTexts())
    .map(text => text.split(' · ')[0]);
  const at = phase => phases.indexOf(phase);

  /* 阶段顺序 = 引擎 trace 的首现顺序，不允许按配置重新排序或合成。 */
  assert.ok(at('initial') >= 0 && at('condition') > at('initial'));
  assert.ok(at('jev-wave-1') > at('condition'));
  assert.ok(at('final') > at('jev-wave-1'));
  assert.ok(at('schedule') > at('final'));
  /* 内核只输出决策事件：回放里不得凭空出现执行结果阶段。 */
  assert.equal(at('outcome'), -1, 'a decision event replay carried an execution result');
});

test('calculation-log renders every trace stage inline', async () => {
  await page.goto(routerBase + '/console/logs.html');
  await page.locator('.lg-row').first().click();
  await page.waitForSelector('.lg-item.open .lg-rail');
  const open = page.locator('.lg-item.open');

  /* 阶段全部直接展开，不再有按需展开的槽位折叠区；只有技术事实保留在 <details> 里。 */
  assert.ok(await open.locator('.lg-stage').count() > 0);
  assert.equal(await open.locator('.lg-rail details').count(), 0);
  assert.equal(await open.locator('details.lg-raw').count(), 1);
  assert.equal(await open.locator('details.lg-raw').getAttribute('open'), null);
});

test('calculation-log keeps two request details open together', async () => {
  await api('POST', '/v1/chat/completions', {
    model: 'ignored', messages: [{ role: 'user', content: S1_TEXT }], stream: false,
});
  await waitForDecisionLogs();
  await page.goto(routerBase + '/console/logs.html');
  await page.locator('.lg-row').nth(0).click();
  await page.locator('.lg-row').nth(1).click();
  assert.equal(await page.locator('.lg-item.open').count(), 2);
});

test('calculation-log restored row states that detail is absent', async () => {
  const matcher = '**/admin/requests/recent';
  await page.route(matcher, route => route.fulfill({
    status: 200,
    contentType: 'application/json',
    body: JSON.stringify({ requests: [{
      id: 'restored', ts: '2026-11-04T10:00:00+08:00', analysis_input: '',
      model: 'fast', outcome_state: 'completed', total_ms: 1200,
      routing_ms: 4, waves: 1,
}] }),
}));
  try {
    await page.goto(routerBase + '/console/logs.html');
    await page.locator('.lg-row').first().click();
    /* 计算日志不再区分「历史记录」：没有 trace 的记录统一显示 traceEmpty。 */
    const expected = await page.evaluate(async () => {
    const { setLang, t, tf } = await import('/console/i18n.js');
    return (t('logs.traceEmpty'));
});
    assertIncludes(await page.locator('.lg-item.open').innerText(), expected);
    /* 没有 replay_url 的旧行：折叠行也不能显示回放按钮，原文字阶段视图继续可用。 */
    assert.equal(await page.locator('.lg-item[data-id="restored"] .lg-snap-btn').count(), 0,
      'a log row without a replay link still offered a replay button');
    /* 耗时列取决策耗时 routing_ms，不是端到端 total_ms（延迟列 = 决策耗时）。 */
    assertIncludes(await page.locator('.lg-item[data-id="restored"] .lg-lat').innerText(), '4ms');
    const latencyHead = await page.evaluate(async () => {
      const { t } = await import('/console/i18n.js');
      return t('logs.th.latency');
    });
    assertIncludes(await page.locator('.lg-thead').innerText(), latencyHead);
} finally {
    await page.unroute(matcher);
}
});

test('calculation-log separates routing failure from a complete trace', async () => {
  const matcher = '**/admin/requests/recent';
  await page.route(matcher, route => route.fulfill({
    status: 200,
    contentType: 'application/json',
    body: JSON.stringify({ requests: [
      {
        id: 'failed', ts: '2026-11-04T10:00:00+08:00', analysis_input: '失败请求',
        model: null, outcome_state: 'routing_error', error_class: 'no_available_backend',
        routing_ms: 4, total_ms: 4, trace: [{
          event: 'routing_error', stage: 'schedule',
          error_class: 'no_available_backend', message: 'none',
          phase: 'routing_error',
          label: { zh: '路由中止', en: 'Routing stopped' },
          cell: { zh: '路由失败', en: 'Routing failed' },
          summary: { zh: '路由失败', en: 'Routing failed' },
          facts: [[{ zh: '原因', en: 'Reason' }, 'no_available_backend']],
          tone: 'bad',
}],
},
      {
        id: 'scheduled', ts: '2026-11-04T10:00:01+08:00', analysis_input: '完整记录',
        model: 'fast', outcome_state: 'completed', routing_ms: 4, total_ms: 10,
        route_label: { zh: '目标命中', en: 'Target selected' },
        trace: [
          { event: 'final', target_id: 'safe', kind: 'target', candidates: [], priority: 1,
            phase: 'final',
            label: { zh: '目标判定', en: 'Target selected' },
            cell: { zh: '目标命中', en: 'Target matched' },
            summary: { zh: '最终选择目标 safe。', en: 'Selected target safe.' },
            facts: [[{ zh: '目标', en: 'Target' }, 'safe']], tone: 'hit' },
          { event: 'scheduled', model: 'fast', reason: 'target', dry_run: false,
            phase: 'schedule',
            label: { zh: '模型调度', en: 'Model scheduling' },
            cell: 'fast',
            summary: { zh: '最终调度模型 fast。', en: 'Scheduled model fast.' },
            facts: [[{ zh: '模型', en: 'Model' }, 'fast']], tone: 'hit' },
        ],
},
    ] }),
}));
  try {
    await page.goto(routerBase + '/console/logs.html');
    await page.locator('.lg-item[data-id="failed"] .lg-row').click();
    assert.equal(await page.locator('.lg-item[data-id="failed"] .lg-execution').count(), 0);
    /* 服务端 presenter 已给出 phase 与文案；控制台只渲染这些字段。 */
    const routingFailed = await page.evaluate(async () => {
    const { setLang, t, tf } = await import('/console/i18n.js');
    return (t('logs.out.routing'));
});
    assertIncludes(await page.locator('.lg-item[data-id="failed"]').innerText(), routingFailed);
    assert.equal(await page.locator('.lg-item[data-id="failed"] .lg-status.bad').count(), 1);
    await page.locator('.lg-item[data-id="scheduled"] .lg-row').click();
    assertIncludes(await page.locator('.lg-item[data-id="scheduled"]').innerText(), '模型调度');
    assert.equal(await page.locator('.lg-item[data-id="scheduled"] .lg-status.bad').count(), 0);
} finally {
    await page.unroute(matcher);
}
});

test('calculation-log renders the server route label verbatim', async () => {
  const matcher = '**/admin/requests/recent';
  const finalEvent = {
    event: 'final', target_id: 'safe', kind: 'target', candidates: [], priority: 1,
    phase: 'final',
    label: { zh: '目标判定', en: 'Target selected' },
    cell: { zh: '目标命中', en: 'Target matched' },
    summary: { zh: '最终选择目标 safe。', en: 'Selected target safe.' },
    facts: [[{ zh: '目标', en: 'Target' }, 'safe']], tone: 'hit',
};
  const makeRecord = (id, routeLabel) => ({
    id,
    ts: '2026-11-04T10:00:00+08:00',
    analysis_input: id,
    model: 'fast',
    target_id: 'safe',
    selection_reason: 'target',
    sticky_hit: 0,
    outcome_state: 'completed',
    routing_ms: 4,
    total_ms: 10,
    waves: 1,
    route_label: routeLabel,
    trace: [finalEvent],
});
  await page.route(matcher, route => route.fulfill({
    status: 200,
    contentType: 'application/json',
    body: JSON.stringify({ requests: [
      makeRecord('affinity', { zh: '会话粘性直达', en: 'Session affinity' }),
      makeRecord('fallback', { zh: '默认目标兜底', en: 'Default target fallback' }),
    ] }),
}));

  try {
    await page.goto(routerBase + '/console/logs.html');
    for (const id of ['affinity', 'fallback']) {
      await page.locator(`.lg-item[data-id="${id}"] .lg-row`).click();
}

    const routeOf = id => page.locator(`.lg-item[data-id="${id}"] .lg-route`).innerText();
    /* route_label 由服务端 presenter 生成，控制台不再按 selection_reason 猜测。 */
    assert.equal(await routeOf('affinity'), { zh: '会话粘性直达', en: 'Session affinity' }.zh);
    assert.equal(await routeOf('fallback'), { zh: '默认目标兜底', en: 'Default target fallback' }.zh);
    /* 阶段依据仍来自 presenter 给出的 facts。 */
    assertIncludes(await page.locator('.lg-item[data-id="affinity"]').innerText(), '目标判定');
} finally {
    await page.unroute(matcher);
}
});

test('calculation-log shows JEV values and comparisons without clicking a stage', async () => {
  await api('POST', '/v1/chat/completions', {
    model: 'ignored',
    messages: [{ role: 'user', content: S1_TEXT }],
    stream: false,
  });
  await waitForDecisionLogs();
  await page.goto(routerBase + '/console/logs.html');
  await page.locator('.lg-row').first().click();
  await page.waitForSelector('.lg-item.open .lg-rail');

  const open = page.locator('.lg-item.open');
  const rail = open.locator('.lg-rail');
  const text = (await rail.innerText()).replace(/\s+/g, ' ');
  /* 不点任何阶段：事件行必须已经在 DOM 里。 */
  assert.ok(await open.locator('.lg-event').count() > 7,
    'the detail still collapses events into one row per phase');
  assertIncludes(text, '0.84 > 0.65 → true');
  assertIncludes(text, '0.92 > 0.7 → true');
  assertIncludes(text, 'p_top 0.84');
  assertIncludes(text, 'strong 0.84');
  assertIncludes(text, 'AND');
  assertIncludes(text, 'power-target p5');
  assertIncludes(text, 'strong-target p3');
  assertIncludes(text, 'power-target 胜出');
  assertIncludes(text, '→ false');

  const kinds = await open.locator('.lg-event-kind').allInnerTexts();
  assert.ok(kinds.includes('槽位'), 'event rows have no type label');
  assert.ok(kinds.includes('问题'), 'question rows are missing');
  assert.ok(kinds.includes('门'), 'gate rows are missing');
});

test('calculation-log mobile keeps the main conclusion within the viewport', async () => {
  await page.setViewportSize({ width: 390, height: 844 });
  try {
    await page.goto(routerBase + '/console/logs.html');
    await page.locator('.lg-row').first().click();
    /* 详情由单条端点懒加载：移动端布局要在完整 rail 出现后再量。 */
    await page.waitForSelector('.lg-item.open .lg-rail');
    assert.equal(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth), true);
} finally {
    await page.setViewportSize({ width: 1280, height: 800 });
}
});


/* ── 重构后的日志表格：筛选 / 分页 / NDJSON 导出（固定 fixture，页面路由截获） ──
   真实服务仍由基座启动；这里只截获列表/统计端点与导出 POST，构造混合样本验证前端表格行为：
   成功 / 兜底 / 失败、跨小时范围、决策组映射与分页边界。 */
function logFixture() {
  const now = Date.now();
  const at = minutes => new Date(now - minutes * 60000).toISOString();
  const trace = kind => [
    { event: 'final', kind, target_id: 'target-a', priority: 1, candidates: [],
      phase: 'final',
      label: { zh: '目标判定', en: 'Target selected' },
      cell: { zh: '目标命中', en: 'Target matched' },
      summary: { zh: '最终选择目标 target-a。', en: 'Selected target-a.' },
      facts: [[{ zh: '目标', en: 'Target' }, 'target-a']], tone: 'hit' },
    { event: 'scheduled', model: 'gpt-fast', reason: 'target',
      phase: 'schedule',
      label: { zh: '模型调度', en: 'Model scheduling' }, cell: 'gpt-fast',
      summary: { zh: '最终调度模型 gpt-fast。', en: 'Scheduled model gpt-fast.' },
      facts: [[{ zh: '模型', en: 'Model' }, 'gpt-fast']], tone: 'hit' },
  ];
  const make = (id, extra) => ({
    id,
    ts: at(1),
    analysis_input: '请求文本 ' + id,
    model: 'gpt-fast',
    tree_id: 'tree-a',
    session_hash: 'sess-' + id,
    outcome_state: 'completed',
    routing_ms: 24,
    jev_ms: 5,
    waves: 1,
    selection_reason: 'target',
    replay_url: '/console/routing.html?request=' + encodeURIComponent(id),
    trace: trace('target'),
    metrics: [], fields: [],
    ...extra,
  });
  return [
    make('log-a1', { ts: at(1) }),
    make('log-a2', { ts: at(2), routing_ms: 48 }),
    make('log-b1', { ts: at(3), tree_id: 'tree-b', trace: trace('otherwise'),
      selection_reason: 'otherwise' }),
    make('log-c1', { ts: at(4), tree_id: 'tree-b', outcome_state: 'routing_error',
      model: null, routing_ms: null, trace: [{
        event: 'routing_error', stage: 'schedule', error_class: 'no_available_backend',
        phase: 'routing_error', label: { zh: '路由中止', en: 'Routing stopped' },
        cell: { zh: '路由失败', en: 'Routing failed' },
        summary: { zh: '路由失败', en: 'Routing failed' }, facts: [], tone: 'bad',
      }] }),
    make('log-d1', { ts: at(30) }),
    make('log-e1', { ts: at(90) }),
    make('log-f1', { ts: at(25 * 60) }),
    make('log-g1', { ts: at(5), tree_id: 'tree-b', outcome_state: 'upstream_error',
      routing_ms: null }),
  ];
}

const LOG_TREES = {
  trees: [
    { id: 'tree-a', name: '电力优先决策组', enabled: true, default: true },
    { id: 'tree-b', name: '默认决策组', enabled: false, default: false },
  ],
  graph_status: { default_tree_id: 'tree-a', enabled_tree_ids: ['tree-a'] },
};

async function routeLogFixture(requests, trees, cacheLimit = 100) {
  await page.route('**/admin/requests/recent', route => route.fulfill({
    status: 200, contentType: 'application/json',
    body: JSON.stringify({ requests, window: { ring_size: requests.length, ring_limit: cacheLimit, started_at: null } }),
  }));
  await page.route('**/admin/requests/stats', route => route.fulfill({
    status: 200, contentType: 'application/json',
    body: JSON.stringify({ ring_size: requests.length, ring_limit: 20, started_at: null }),
  }));
  await page.route('**/admin/trees', route => route.fulfill({
    status: 200, contentType: 'application/json',
    body: JSON.stringify(trees || LOG_TREES),
  }));
}

async function unrouteLogFixture() {
  for (const matcher of ['**/admin/requests/recent', '**/admin/requests/stats', '**/admin/trees']) {
    await page.unroute(matcher);
  }
}

async function applyLogFilters() {
  await page.locator('#applyBtn').click();
  await page.waitForTimeout(60);
}

/* 计数口径在页脚（#footCount）：未筛选时只有「共 N 条记录」；有筛选时追加
   「筛选后 N / 总数 条」。快捷筛选行退役后，这里承接原来的 #countPill 断言。 */
async function logCounts() {
  const text = await page.locator('#footCount').innerText();
  const pair = text.match(/(\d+)\s*\/\s*(\d+)/);
  if (pair) return { shown: Number(pair[1]), total: Number(pair[2]) };
  const single = Number((text.match(/\d+/) || [NaN])[0]);
  return { shown: single, total: single };
}

test('logs table exposes the redesigned seven columns and six-row pagination', async () => {
  await routeLogFixture(logFixture());
  try {
    await page.goto(routerBase + '/console/logs.html');
    await page.waitForSelector('.lg-item[data-id="log-a1"]');
    const labels = await page.evaluate(async () => {
      const { t } = await import('/console/i18n.js');
      return {
        head: ['time', 'request', 'path', 'model', 'latency', 'result', 'actions']
          .map(key => t('logs.th.' + key)),
        success: t('logs.result.ok'),
        fallback: t('logs.result.fallback'),
        failed: t('logs.result.failed'),
        allGroups: t('logs.allGroups'),
      };
    });
    const headText = (await page.locator('.lg-thead').innerText()).replace(/\s+/g, ' ');
    for (const label of labels.head) assertIncludes(headText, label);
    const headCount = await page.locator('.lg-thead > span').count();
    assert.equal(headCount, 7, 'the log table did not expose seven columns');

    /* 第一页 6 条（前端分页），页脚口径明确。 */
    assert.equal(await page.locator('.lg-item').count(), 6);
    assert.deepEqual(await logCounts(), { shown: 8, total: 8 });
    const foot = await page.locator('#footCount').innerText();
    assertIncludes(foot, '8');
    assertIncludes(foot, '6');
    /* 缓存口径收进工具条末尾的小问号：正文在 data-tip，悬停才展开。 */
    const note = await page.locator('#windowNote').getAttribute('data-tip');
    assert.match(note, /100/, 'the decision-event window limit is not stated: ' + note);
    /* 公共标签只描述缓存窗口与 VictoriaLogs 恢复口径，并明确精简历史无回放。 */
    assertIncludes(note, 'VictoriaLogs');
    assertIncludes(note, '精简历史');
    assert.equal(await page.locator('#windowNote').getAttribute('aria-label'), note,
      'the help trigger does not expose the same note to assistive tech');

    /* 行内信息：等宽请求 ID、决策组药丸、阶段链、模型、延迟、结果药丸。 */
    const first = page.locator('.lg-item[data-id="log-a1"]');
    assert.equal(await first.locator('.lg-id').innerText(), 'log-a1');
    /* 列表正文只来自 schema 5 的 analysis_input（夹具与页面都不再用 request.text）。 */
    assert.equal(await first.locator('.lg-row').getAttribute('title'), '请求文本 log-a1',
      'the recent-list row did not render the analysis_input');
    assert.equal(await first.locator('.lg-group-pill').innerText(), '电力优先决策组');
    assert.ok(await first.locator('.lg-chain .lg-node').count() >= 2,
      'the routing path chain lost its stage badges');
    assert.equal(await first.locator('.lg-model').innerText(), 'gpt-fast');
    assertIncludes(await first.locator('.lg-lat').innerText(), '24ms');
    assert.ok(await first.locator('.lg-lat .lg-bar').count() === 1,
      'the latency cell lost its mini bar');
    assert.equal(await first.locator('.lg-outcome.ok').innerText(), labels.success);

    /* 兜底 / 失败用不同色调的结果药丸。 */
    assert.equal(await page.locator('.lg-item[data-id="log-b1"] .lg-outcome.warn').innerText(),
      labels.fallback);
    assert.equal(await page.locator('.lg-item[data-id="log-c1"] .lg-outcome.bad').innerText(),
      labels.failed);
    /* 未知决策组回落显示 id，不伪装成某个组名。 */
    assert.equal(await page.locator('.lg-item[data-id="log-a1"] .lg-group-pill').getAttribute('title'),
      'tree-a');

    /* 分页边界：第 2 页 2 条，末页 next 禁用，回到第 1 页 prev 禁用。 */
    await page.locator('#pager .lg2-page-btn[data-page="2"]').click();
    await page.waitForTimeout(60);
    assert.equal(await page.locator('.lg-item').count(), 2);
    assert.equal(await page.locator('#pager [data-page-next]').isDisabled(), true,
      'the next-page button is enabled on the last page');
    assert.equal(await page.locator('#pager [data-page-prev]').isDisabled(), false);
    await page.locator('#pager [data-page-prev]').click();
    await page.waitForTimeout(60);
    assert.equal(await page.locator('#pager [data-page-prev]').isDisabled(), true,
      'the previous-page button is enabled on the first page');
  } finally {
    await unrouteLogFixture();
  }
});

test('logs cache window note hides behind a hover help affordance', async () => {
  await routeLogFixture(logFixture());
  try {
    await page.goto(routerBase + '/console/logs.html');
    await page.waitForSelector('.lg-item');
    const trigger = page.locator('#windowNote');
    /* 页面上只剩一个小问号：整段缓存口径收进 data-tip，悬停/聚焦才展开。 */
    assert.equal((await trigger.innerText()).trim(), '?',
      'the cache window note is still printed inline');
    const tip = await trigger.getAttribute('data-tip');
    assert.match(tip, /8\/100/, 'the help text lost the live cache counters: ' + tip);

    const tooltip = () => page.evaluate(() => {
      const style = getComputedStyle(document.querySelector('#windowNote'), '::after');
      return { content: style.content, visibility: style.visibility, opacity: style.opacity };
    });
    const idle = await tooltip();
    assert.equal(idle.visibility, 'hidden', 'the tooltip is visible before hovering');
    assert.equal(idle.content, JSON.stringify(tip),
      'the tooltip is not driven by the data-tip text: ' + idle.content);

    const box = await trigger.boundingBox();
    assert.ok(box.width <= 24 && box.height <= 24, 'the help trigger is no longer a small icon');
    const viewportWidth = await page.evaluate(() => window.innerWidth);
    assert.ok(box.x + box.width <= viewportWidth, 'the help trigger overflows the viewport');

    await trigger.hover();
    await waitFor(() => getComputedStyle(document.querySelector('#windowNote'), '::after').visibility === 'visible');
    await waitFor(() => Number(getComputedStyle(document.querySelector('#windowNote'), '::after').opacity) > 0.9);
  } finally {
    await unrouteLogFixture();
  }
});

test('logs filters combine search, decision group, result and memory time range', async () => {
  await routeLogFixture(logFixture());
  try {
    await page.goto(routerBase + '/console/logs.html');
    await page.waitForSelector('.lg-item[data-id="log-a1"]');

    /* 搜索请求 ID。 */
    await page.locator('#searchInput').fill('log-a');
    await applyLogFilters();
    assert.equal(await page.locator('.lg-item').count(), 2);
    assert.deepEqual(await logCounts(), { shown: 2, total: 8 });

    /* 搜索会话哈希（数据只有 hash，页面占位也明确写会话哈希）。 */
    await page.locator('#searchInput').fill('sess-log-b1');
    await applyLogFilters();
    assert.equal(await page.locator('.lg-item').count(), 1);
    assert.equal(await page.locator('.lg-item').first().locator('.lg-id').innerText(), 'log-b1');

    /* 清空搜索 + 决策组筛选。 */
    await page.locator('#resetBtn').click();
    await page.waitForTimeout(60);
    await page.locator('#groupSelect').selectOption('tree-b');
    await applyLogFilters();
    assert.equal(await page.locator('.lg-item').count(), 3);

    /* 结果：兜底 / 失败 / 成功。 */
    await page.locator('#resetBtn').click();
    await page.waitForTimeout(60);
    await page.locator('#resultSelect').selectOption('fallback');
    await applyLogFilters();
    assert.equal(await page.locator('.lg-item').count(), 1);
    await page.locator('#resultSelect').selectOption('failed');
    await applyLogFilters();
    assert.equal(await page.locator('.lg-item').count(), 2);
    await page.locator('#resultSelect').selectOption('success');
    await applyLogFilters();
    assert.equal(await page.locator('.lg-item').count(), 5);

    /* 快捷筛选行（JEV 选择 / 粘性命中 / 兜底 / 异常 + 阶段数分布）已从页面移除：
       筛选只由搜索 / 决策组 / 结果 / 时间范围四个控件承担。 */
    await page.locator('#resultSelect').selectOption('all');
    await applyLogFilters();
    assert.equal(await page.locator('#filter, #countPill, #spread').count(), 0,
      'the retired quick-filter row is still rendered');

    /* 范围：最近 1 小时 / 24 小时只过滤当前窗口事件的 ts，并明确窗口口径。 */
    await page.locator('#resetBtn').click();
    await page.waitForTimeout(60);
    await page.locator('#rangeSelect').selectOption('1h');
    await applyLogFilters();
    assert.equal(await page.locator('.lg-item').count(), 6);
    assert.deepEqual(await logCounts(), { shown: 6, total: 8 });
    await page.locator('#rangeSelect').selectOption('24h');
    await applyLogFilters();
    /* 8 条里只有 25 小时前的那条落在 24 小时窗口外；第 1 页只渲染 6 条，
       口径看页脚，行数看分页。 */
    assert.deepEqual(await logCounts(), { shown: 7, total: 8 });
    assert.equal(await page.locator('.lg-item').count(), 6);

    /* 组合：决策组 + 结果 + 范围一起生效。 */
    await page.locator('#groupSelect').selectOption('tree-b');
    await page.locator('#resultSelect').selectOption('failed');
    await page.locator('#rangeSelect').selectOption('24h');
    await applyLogFilters();
    assert.equal(await page.locator('.lg-item').count(), 2);

    /* 空态：筛选无结果时明确提示，不是空白列表。 */
    await page.locator('#resetBtn').click();
    await page.waitForTimeout(60);
    await page.locator('#searchInput').fill('不存在的请求');
    await applyLogFilters();
    assert.equal(await page.locator('.lg-item').count(), 0);
    const empty = await page.locator('.lg-list-empty').innerText();
    assert.ok(empty.trim().length > 0, 'an empty filter result rendered no empty state');

    /* 重置恢复全部 8 条且清空控件。 */
    await page.locator('#resetBtn').click();
    await page.waitForTimeout(60);
    assert.equal(await page.locator('.lg-item').count(), 6);
    assert.equal(await page.locator('#searchInput').inputValue(), '');
    assert.equal(await page.locator('#groupSelect').inputValue(), '');
    assert.deepEqual(await logCounts(), { shown: 8, total: 8 });
  } finally {
    await unrouteLogFixture();
  }
});

test('logs export downloads server NDJSON for all filtered ids', async () => {
  const requests = logFixture();
  const calls = [];
  await routeLogFixture(requests);
  await page.route('**/admin/requests/export', route => {
    const payload = route.request().postDataJSON();
    calls.push(payload);
    const exportedIds = payload.ids.filter(id => id !== 'log-b1');
    const lines = exportedIds.map(id => JSON.stringify({
      _time: '2026-12-03T08:15:00Z',
      _msg: JSON.stringify({ id }),
      event_type: 'routepilot.decision',
      event_id: id,
      schema_version: 5,
    }));
    return route.fulfill({
      status: 200,
      contentType: 'application/x-ndjson; charset=utf-8',
      headers: {
        'Content-Disposition': 'attachment; filename="routepilot-decision-logs-20261203T081500Z.ndjson"',
        'X-RoutePilot-Event-Count': String(exportedIds.length),
        'X-RoutePilot-Missing-Ids': String(payload.ids.length - exportedIds.length),
      },
      body: lines.length ? lines.join('\n') + '\n' : '',
    });
  });
  const downloadLogs = async () => {
    const pending = page.waitForEvent('download', { timeout: 10000 });
    await page.locator('#exportLogs').click();
    const download = await pending;
    const file = await download.path();
    assert.ok(file, 'the NDJSON download has no local path');
    return {
      name: download.suggestedFilename(),
      text: fs.readFileSync(file, 'utf8'),
    };
  };
  try {
    await page.goto(routerBase + '/console/logs.html');
    await page.waitForSelector('.lg-item[data-id="log-a1"]');
    assert.match(await page.locator('#exportLogs').getAttribute('title'), /投递级别一致/);

    const all = await downloadLogs();
    assert.equal(calls[0].ids.length, requests.length);
    assert.ok(calls[0].ids.length > 6, 'only the visible page was exported');
    assert.equal(all.name, 'routepilot-decision-logs-20261203T081500Z.ndjson');
    assert.equal(all.text.charCodeAt(0) === 0xFEFF, false);
    assert.equal(all.text.endsWith('\n'), true);
    assert.deepEqual(
      all.text.trimEnd().split('\n').map(line => JSON.parse(line).event_id),
      calls[0].ids.filter(id => id !== 'log-b1'),
    );
    await page.waitForFunction(() =>
      Array.from(document.querySelectorAll('.toast'))
        .some(element => element.textContent.includes('1 条已不在缓存窗口')));
    assert.equal(await page.locator('#exportLogs').isDisabled(), false);

    await page.locator('#searchInput').fill('log-a');
    await applyLogFilters();
    const filtered = await downloadLogs();
    assert.deepEqual(calls[1], { ids: ['log-a1', 'log-a2'] });
    assert.deepEqual(
      filtered.text.trimEnd().split('\n').map(line => JSON.parse(line).event_id),
      ['log-a1', 'log-a2'],
    );
  } finally {
    await page.unroute('**/admin/requests/export');
    await unrouteLogFixture();
  }
});

test('logs export handles empty, evicted and failed selections', async () => {
  const requests = logFixture().slice(0, 2);
  let mode = 'zero';
  let calls = 0;
  let downloads = 0;
  const onDownload = () => { downloads += 1; };
  page.on('download', onDownload);
  await routeLogFixture(requests);
  await page.route('**/admin/requests/export', async route => {
    calls += 1;
    if (mode === 'fail') {
      await new Promise(resolve => setTimeout(resolve, 100));
      return route.fulfill({
        status: 502,
        contentType: 'text/plain; charset=utf-8',
        body: 'upstream export unavailable',
      });
    }
    return route.fulfill({
      status: 200,
      contentType: 'application/x-ndjson; charset=utf-8',
      headers: {
        'Content-Disposition': 'attachment; filename="routepilot-decision-logs-20261203T081500Z.ndjson"',
        'X-RoutePilot-Event-Count': '0',
        'X-RoutePilot-Missing-Ids': '2',
      },
      body: '',
    });
  });
  try {
    await page.goto(routerBase + '/console/logs.html');
    await page.waitForSelector('.lg-item[data-id="log-a1"]');
    await page.evaluate(async () => {
      const { api } = await import('/console/api.js');
      const original = api.text;
      window.__exportTimeouts = [];
      api.text = function(method, path, body, opts) {
        window.__exportTimeouts.push(opts && opts.timeoutMs);
        return original.call(this, method, path, body, opts);
      };
    });

    await page.locator('#searchInput').fill('not-present');
    await applyLogFilters();
    await page.locator('#exportLogs').click();
    assert.equal(calls, 0, 'an empty filter result sent an export request');
    assert.match(await page.locator('#list').innerText(), /没有可导出的记录/);

    await page.locator('#resetBtn').click();
    await page.locator('#exportLogs').click();
    await page.waitForFunction(() =>
      Array.from(document.querySelectorAll('.toast'))
        .some(element => element.textContent.includes('已导出 0 条')));
    assert.equal(downloads, 0, 'a zero-count response created a download');

    /* 导出失败用例故意返回 502：按基座契约声明这一次预期内的 HTTP 错误，
       否则 Chromium 的 "Failed to load resource" console error 会判整轮失败。 */
    expectHttpStatusError({ url: /\/admin\/requests\/export$/, status: /502/ });
    mode = 'fail';
    await page.locator('#exportLogs').click();
    assert.equal(await page.locator('#exportLogs').isDisabled(), true);
    await page.waitForFunction(() =>
      Array.from(document.querySelectorAll('.toast'))
        .some(element => element.textContent.includes('upstream export unavailable')));
    await page.waitForFunction(() => !document.querySelector('#exportLogs').disabled);
    assert.equal(downloads, 0);
    assert.equal(calls, 2);
    assert.deepEqual(await page.evaluate(() => window.__exportTimeouts), [60000, 60000]);
  } finally {
    page.off('download', onDownload);
    await page.unroute('**/admin/requests/export');
    await unrouteLogFixture();
    resetExpectedHttpStatusErrors();
  }
});

test('logs export downloads real decision events from the running router', async () => {
  await api('POST', '/v1/chat/completions', {
    model: MOD,
    messages: [{ role: 'user', content: S1_TEXT }],
    stream: false,
  });
  await waitForDecisionLogs();
  await page.goto(routerBase + '/console/logs.html');
  await page.waitForSelector('.lg-item');
  const visibleId = await page.locator('.lg-item').first().getAttribute('data-id');
  const pending = page.waitForEvent('download', { timeout: 10000 });
  await page.locator('#exportLogs').click();
  const download = await pending;
  const file = await download.path();
  assert.ok(file, 'the real NDJSON download has no local path');
  assert.match(
    download.suggestedFilename(),
    /^routepilot-decision-logs-\d{8}T\d{6}Z\.ndjson$/,
  );
  const text = fs.readFileSync(file, 'utf8');
  assert.equal(text.charCodeAt(0) === 0xFEFF, false);
  assert.equal(text.endsWith('\n'), true);
  const rows = text.trimEnd().split('\n').filter(Boolean).map(line => JSON.parse(line));
  assert.ok(rows.length > 0);
  assert.ok(rows.some(row => row.event_id === visibleId));
  for (const row of rows) {
    assert.deepEqual(
      Object.keys(row).sort(),
      ['_msg', '_time', 'event_id', 'event_type', 'schema_version'],
    );
    assert.equal(row.event_type, 'routepilot.decision');
    const event = JSON.parse(row._msg);
    assert.equal(event.schema_version, 5);
    assert.equal(row.schema_version, 5);
    assert.equal(event.id, row.event_id);
    assert.equal(event.ts, row._time);
  }
});

test('logs refresh refetches recent decisions and keeps the memory window label', async () => {
  let calls = 0;
  let payload = logFixture();
  await page.route('**/admin/requests/recent', route => {
    calls += 1;
    route.fulfill({ status: 200, contentType: 'application/json',
      body: JSON.stringify({ requests: payload, window: { ring_size: payload.length, ring_limit: 100, started_at: null } }) });
  });
  await page.route('**/admin/requests/stats', route => route.fulfill({
    status: 200, contentType: 'application/json',
    body: JSON.stringify({ ring_size: payload.length, ring_limit: 20, started_at: null }),
  }));
  await page.route('**/admin/trees', route => route.fulfill({
    status: 200, contentType: 'application/json', body: JSON.stringify(LOG_TREES),
  }));
  try {
    await page.goto(routerBase + '/console/logs.html');
    await page.waitForSelector('.lg-item[data-id="log-a1"]');
    const before = calls;
    payload = [payload[0]];
    await page.locator('#refresh').click();
    await page.waitForFunction(() => document.querySelectorAll('.lg-item').length === 1,
      null, { timeout: 8000 });
    assert.ok(calls > before, 'the refresh button did not refetch /admin/requests/recent');
    const note = await page.locator('#windowNote').getAttribute('data-tip');
    assert.match(note, /1\/100/, 'the cache window label did not follow the fresh snapshot: ' + note);
    assert.deepEqual(await logCounts(), { shown: 1, total: 1 });
  } finally {
    for (const matcher of ['**/admin/requests/recent', '**/admin/requests/stats', '**/admin/trees']) {
      await page.unroute(matcher);
    }
  }
});

/* 回放接口被 page.route() 截获后的固定 tree envelope：直接复用示例图，
   保证节点/边 id 与事件顺序一一对应。严格契约：tree envelope 必须带完整四字段
   运行快照（只读回放不会执行，但控制器加载时仍会校验）。 */
function replayTree() {
  return {
    id: 'partial-tree',
    name: EXAMPLE.name,
    timezone: EXAMPLE.timezone,
    sticky: EXAMPLE.sticky,
    root: EXAMPLE_ROOT,
    canvas: EXAMPLE.canvas,
    backends: JSON.parse(JSON.stringify(EXAMPLE.backends)),
    jev: JSON.parse(JSON.stringify(EXAMPLE.jev)),
    jev_window: JSON.parse(JSON.stringify(EXAMPLE.jev_window)),
    time_periods: JSON.parse(JSON.stringify(EXAMPLE.time_periods))
  };
}

function fulfillReplay(requestId, trace, request) {
  return {
    request_id: requestId,
    tree: replayTree(),
    trace,
    request
  };
}


test('decision replay replays a partial trace without a final event', async () => {
  const matcher = '**/admin/requests/partial/replay';
  const trace = [
    { event: 'condition', node_id: 'cond-text', value: true,
      matched: ['跳闸'], source: 'text' },
    { event: 'slot', node_id: 'or-ctx', port: 'in_1', edge_id: 'e-cond-text-or',
      source: 'cond-text', source_port: 'out', raw: true, condition: null,
      status: 'true', wave: 0 },
    { event: 'wave', wave: 1, questions: ['capability', 'domain'],
      duration_ms: 12.0, failed: false, error: null },
    { event: 'routing_error', stage: 'schedule',
      error_class: 'no_available_backend', message: 'none' }
  ];
  await page.route(matcher, route => route.fulfill({
    status: 200,
    contentType: 'application/json',
    body: JSON.stringify(fulfillReplay('partial', trace, {
      id: 'partial', ts: '2026-11-20T10:00:00+08:00', analysis_input: '部分回放',
      decision: 'route', model: null, outcome_state: 'routing_error',
      selection_reason: null
    }))
  }));
  try {
    await page.goto(routerBase + '/console/routing.html?request=partial');
    await page.waitForSelector('#cvNodes .rtc-node', { timeout: 15000 });
    await waitFor(async () => {
      const { app } = await import('/console/routing/app.js');
      return !!(app.booted && app.replay);
    });

    /* 状态绘制与最终结论解耦：没有 final 也要画出已命中的条件和边。 */
    assert.ok(await page.locator('#cvNodes .rtc-node.is-replay').count() > 0,
      'a partial replay painted no node state');
    assert.equal(await page.locator('#cvNodes .rtc-node.is-final').count(), 0,
      'a partial replay invented a final target');
    assert.equal(await page.locator('#cvNodes .rtc-node.is-fallback').count(), 0,
      'a partial replay invented a fallback target');
    assert.match(await page.locator('#cvTryResult').innerText(), /路由失败|Routing failed/);

    const opened = await page.evaluate(async () => {
      const { app } = await import('/console/routing/app.js');
      const condition = document.querySelector('#cvNodes [data-node-id="cond-text"]');
      const edge = document.querySelector('#cvEdges path.rtc-edge[data-edge-id="e-cond-text-or"]');
      return {
        locked: app.kit.isLocked(),
        replayMode: document.body.classList.contains('is-log-replay'),
        final: app.replay ? app.replay.final : 'missing',
        error: app.replay ? app.replay.error : null,
        conditionReplay: condition.classList.contains('is-replay'),
        edgeExists: !!edge,
        edgeClass: edge ? edge.className.baseVal : ''
      };
    });
    assert.equal(opened.final, null, 'a partial replay produced a final outcome');
    assert.equal(opened.error.error_class, 'no_available_backend');
    assert.equal(opened.error.stage, 'schedule');
    assert.equal(opened.conditionReplay, true, 'the hit condition was not painted');
    assert.equal(opened.edgeExists, true, 'the replay canvas lost its edges');
    assert.match(opened.edgeClass, /is-true/, 'the hit edge was not painted');
    assert.equal(opened.locked, true);
    assert.equal(opened.replayMode, true);
  } finally {
    await page.unroute(matcher);
  }
});

test('decision replay with an empty trace keeps the static graph and invents nothing', async () => {
  const matcher = '**/admin/requests/direct-only/replay';
  await page.route(matcher, route => route.fulfill({
    status: 200,
    contentType: 'application/json',
    body: JSON.stringify(fulfillReplay('direct-only', [], {
      id: 'direct-only', ts: '2026-11-20T10:00:00+08:00', analysis_input: '固定模型',
      decision: 'test', model: 'qwen3.8-flash-sft', outcome_state: 'completed',
      selection_reason: 'direct'
    }))
  }));
  try {
    await page.goto(routerBase + '/console/routing.html?request=direct-only');
    await page.waitForSelector('#cvNodes .rtc-node', { timeout: 15000 });
    await waitFor(async () => {
      const { app } = await import('/console/routing/app.js');
      return !!(app.booted && app.replay);
    });

    /* 空 trace 只能显示静态图：不得伪造 final、失败结论或执行轨迹。 */
    assert.ok(await page.locator('#cvNodes .rtc-node').count() > 0);
    assert.equal(await page.locator('#cvNodes .rtc-node.is-replay').count(), 0,
      'an empty trace painted replay node state');
    assert.equal(await page.locator('#cvEdges .rtc-edge.is-unknown').count(), 0,
      'an empty trace painted unknown edge state');
    assert.equal(await page.locator('#cvNodes .rtc-node.is-final').count(), 0);
    assert.equal(await page.locator('#cvNodes .rtc-node.is-fallback').count(), 0);
    assert.equal(await page.locator('#cvTryResult').isHidden(), true,
      'an empty trace rendered a conclusion');
    const empty = await page.evaluate(async () => {
      const { app } = await import('/console/routing/app.js');
      return {
        final: app.replay ? app.replay.final : 'missing',
        error: app.replay ? app.replay.error : 'missing',
        locked: app.kit.isLocked()
      };
    });
    assert.equal(empty.final, null);
    assert.equal(empty.error, null);
    assert.equal(empty.locked, true);
  } finally {
    await page.unroute(matcher);
  }
});

test('decision replay shows the windowed analysis input from the event', async () => {
  const matcher = '**/admin/requests/windowed/replay';
  const analysisInput = '开头背景…（已截断 2400 字）…结尾诉求';
  await page.route(matcher, route => route.fulfill({
    status: 200,
    contentType: 'application/json',
    body: JSON.stringify(fulfillReplay('windowed', [], {
      analysis_input: analysisInput, requested_model: 'auto', token_id: null,
      token_name: '', session_hash: null
    }))
  }));
  try {
    await page.goto(routerBase + '/console/routing.html?request=windowed');
    await page.waitForSelector('#cvNodes .rtc-node', { timeout: 15000 });
    await waitFor(async () => {
      const { app } = await import('/console/routing/app.js');
      return !!(app.booted && app.replay);
    });

    /* 只读请求位展示事件里的 analysis_input（窗口后的文本），不回退其它字段。 */
    assert.equal(await page.locator('#cvTryInput').inputValue(), analysisInput,
      'the replay did not show the request.analysis_input');
    const replayText = await page.evaluate(async () => {
      const { app } = await import('/console/routing/app.js');
      return app.replay.text;
    });
    assert.equal(replayText, analysisInput,
      'the replay object lost the event analysis_input');
  } finally {
    await page.unroute(matcher);
  }
});

/* ── Task 9 · 只读回放携带请求事实 ─────────────────────────────────────
   持久化事件（schema 5）的 request.request_facts 是严格 DTO 成员：回放页必须
   只读展示该事实，且事实只是元数据——条件状态仍只来自 trace 事件。 */
test('Task 9 · decision replay shows persisted request facts read-only', async () => {
  const matcher = '**/admin/requests/facts-readonly/replay';
  const requestFacts = { has_tool_history: true };
  /* trace 里条件事件为 false：事实为 true 时也绝不能把条件画成命中。 */
  const trace = [
    { event: 'condition', node_id: 'cond-text', value: false, matched: [], source: 'text' }
  ];
  await page.route(matcher, route => route.fulfill({
    status: 200,
    contentType: 'application/json',
    body: JSON.stringify(fulfillReplay('facts-readonly', trace, {
      id: 'facts-readonly', ts: '2026-11-20T10:00:00+08:00',
      analysis_input: '带工具历史的历史请求', requested_model: 'auto',
      token_id: null, token_name: '', session_hash: null,
      request_facts: requestFacts
    }))
  }));
  const tryRequests = [];
  const trackTry = request => {
    if (request.method() === 'POST' && new URL(request.url()).pathname === '/admin/try') {
      tryRequests.push(request.url());
    }
  };
  page.on('request', trackTry);
  try {
    await page.goto(routerBase + '/console/routing.html?request=facts-readonly');
    await page.waitForSelector('#cvNodes .rtc-node', { timeout: 15000 });
    await waitFor(async () => {
      const { app } = await import('/console/routing/app.js');
      return !!(app.booted && app.replay);
    });

    const state = await page.evaluate(async () => {
      const { app } = await import('/console/routing/app.js');
      const input = document.getElementById('cvTryFact-has_tool_history');
      const runButton = document.getElementById('cvTryRun');
      return {
        replayMode: document.body.classList.contains('is-log-replay'),
        controls: document.querySelectorAll('#cvTryFacts [data-try-fact]').length,
        checked: input ? input.checked : null,
        disabled: input ? input.disabled : null,
        visible: !!(input && (input.offsetWidth || input.offsetHeight)),
        replayFacts: app.replay.requestFacts || null,
        requestFacts: app.replay.request ? app.replay.request.request_facts : null,
        conditionPorts: app.replay.nodeStates['cond-text'].ports,
        rerunButtons: document.querySelectorAll('[data-try-act="rerun"]').length,
        runHidden: !runButton || getComputedStyle(runButton).display === 'none'
      };
    });
    assert.equal(state.replayMode, true, 'the page did not boot as a read-only replay');
    assert.equal(state.controls, 1, 'the replay did not render the generated fact control');
    assert.equal(state.checked, true, 'the replay did not show the persisted true fact');
    assert.equal(state.disabled, true, 'replay request fact controls stayed editable');
    assert.equal(state.visible, true, 'the replay fact control is hidden');
    assert.deepEqual(state.replayFacts, requestFacts,
      'the replay object lost the persisted request facts');
    assert.deepEqual(state.requestFacts, requestFacts,
      'the replay request panel lost the persisted request facts');
    /* 事实只是元数据：条件状态来自 trace 事件（false），不是请求事实（true）。 */
    assert.deepEqual(state.conditionPorts, { out: false },
      'condition state was derived from request facts instead of the trace');
    assert.equal(state.rerunButtons, 0, 'a read-only replay rendered a rerun button');
    assert.equal(state.runHidden, true, 'a read-only replay exposed the run button');

    /* 只读模式拒绝程序化重跑，且绝不向 /admin/try 发请求。 */
    const rerunResult = await page.evaluate(async () => {
      const RTTryRun = await import('/console/routing/tryrun.js');
      return RTTryRun.rerun();
    });
    assert.equal(rerunResult, false, 'a read-only replay permitted rerun');
    await page.waitForTimeout(150);
    assert.deepEqual(tryRequests, [], 'a read-only replay issued /admin/try');
  } finally {
    page.off('request', trackTry);
    await page.unroute(matcher);
  }
});

test('decision replay without graph events keeps static graph for empty and outcome-only traces', async () => {
  for (const [requestId, trace] of [
    ['direct-empty', []],
    ['direct-outcome', [{ event: 'request_outcome', outcome_state: 'completed' }]],
  ]) {
    const matcher = `**/admin/requests/${requestId}/replay`;
    await page.route(matcher, route => route.fulfill({
      status: 200,
      contentType: 'application/json',
      body: JSON.stringify(fulfillReplay(requestId, trace, {
        id: requestId, decision: 'test', model: 'qwen3.8-flash-sft',
        outcome_state: 'completed', selection_reason: 'direct'
      }))
    }));
    try {
      await page.goto(routerBase + '/console/routing.html?request=' + requestId);
      await page.waitForSelector('#cvNodes .rtc-node');
      await waitFor(async () => {
        const { app } = await import('/console/routing/app.js');
        return !!(app.booted && app.replay);
      });
      /* direct 请求没有图事件：不得把全部节点涂成回放、把全部边标为 unknown。 */
      assert.equal(await page.locator('#cvNodes .rtc-node.is-replay').count(), 0,
        requestId + ' painted replay nodes without a graph event');
      assert.equal(await page.locator('#cvEdges .rtc-edge.is-unknown').count(), 0,
        requestId + ' painted unknown edges without a graph event');
      assert.equal(await page.locator('#cvNodes .rtc-node.is-final').count(), 0);
      assert.equal(await page.locator('#cvTryResult').isHidden(), true);
      const replay = await page.evaluate(async () => {
        const { app } = await import('/console/routing/app.js');
        return {
          hasGraphEvents: app.replay.hasGraphEvents,
          final: app.replay.final,
          error: app.replay.error,
          locked: app.kit.isLocked()
        };
      });
      assert.deepEqual(replay, {
        hasGraphEvents: false, final: null, error: null, locked: true
      });
    } finally {
      await page.unroute(matcher);
    }
  }
});

test('decision replay shows final and later routing error', async () => {
  const requestId = 'final-then-error';
  const matcher = `**/admin/requests/${requestId}/replay`;
  const trace = [
    { event: 'final', target_id: 'power-target', kind: 'target', priority: 5,
      candidates: [] },
    { event: 'scheduled', model: 'qwen3.8-flash-sft', reason: 'target' },
    { event: 'routing_error', stage: 'upstream', error_class: 'upstream_error',
      message: 'upstream timed out' }
  ];
  await page.route(matcher, route => route.fulfill({
    status: 200,
    contentType: 'application/json',
    body: JSON.stringify(fulfillReplay(requestId, trace, {
      id: requestId, decision: 'route', model: 'qwen3.8-flash-sft',
      outcome_state: 'upstream_error', selection_reason: 'target'
    }))
  }));
  try {
    await page.goto(routerBase + '/console/routing.html?request=' + requestId);
    await page.waitForSelector('#cvNodes [data-node-id="power-target"].is-final');
    await waitFor(async () => {
      const { app } = await import('/console/routing/app.js');
      return !!(app.booted && app.replay && app.replay.error);
    });
    /* final 已命中后上游失败：目标路径保留，失败事实独立可见。 */
    assert.equal(await page.locator('#cvTryResult [data-routing-error]').count(), 1);
    const text = await page.locator('#cvTryResult').innerText();
    assert.match(text, /路由失败|Routing failed/);
    assert.match(text, /upstream/);
    assert.match(text, /upstream_error/);
    assert.match(text, /upstream timed out/);
    const result = await page.evaluate(async () => {
      const { app } = await import('/console/routing/app.js');
      return {
        final: app.replay.final.target_id,
        error: app.replay.error,
        datasetFinal: document.getElementById('cvTryResult').dataset.final,
        datasetError: document.getElementById('cvTryResult').dataset.error,
        locked: app.kit.isLocked()
      };
    });
    assert.equal(result.final, 'power-target');
    assert.equal(result.error.stage, 'upstream');
    assert.equal(result.error.error_class, 'upstream_error');
    assert.equal(result.datasetFinal, 'power-target');
    assert.equal(result.datasetError, 'routing_error');
    assert.equal(result.locked, true);
  } finally {
    await page.unroute(matcher);
  }
});

test('calculation-log replay link opens a read-only decision replay', async () => {
  await api('POST', '/v1/chat/completions', {
    model: 'ignored',
    messages: [{ role: 'user', content: S1_TEXT }],
    stream: false,
  });
  await waitForDecisionLogs();
  await page.goto(routerBase + '/console/logs.html');
  /* 回放入口在折叠行上，不需要先展开计算过程。 */
  const link = page.locator('.lg-item .lg-snap-btn').first();
  await link.waitFor({ state: 'visible' });
  assert.equal(await page.locator('.lg-item.open').count(), 0,
    'the replay button required expanding the row first');
  /* 「显眼」是需求本身：入口必须是一个填了底色的按钮，而不是一排灰字。 */
  const skin = await link.evaluate(element => {
    const style = getComputedStyle(element);
    return { background: style.backgroundColor, color: style.color, border: style.borderTopColor };
  });
  assert.notEqual(skin.background, 'rgba(0, 0, 0, 0)',
    'the replay entry is not painted as a button');
  assert.notEqual(skin.color, skin.background, 'the replay button text does not contrast with its fill');
  /* 方框图标会被误认成单选/复选：回放入口不能画任何矩形框。 */
  assert.equal(await link.locator('svg rect').count(), 0,
    'the replay icon still draws a box that reads as a radio button');
  /* 表头必须和列内容同向对齐：模型左、决策耗时右。 */
  const alignment = await page.evaluate(() => {
    const heads = document.querySelectorAll('.lg-thead span');
    const row = document.querySelector('.lg-row');
    return {
      headModel: getComputedStyle(heads[3]).textAlign,
      cellModel: getComputedStyle(row.querySelector('.lg-model')).textAlign,
      headLat: getComputedStyle(heads[4]).textAlign,
      cellLat: getComputedStyle(row.querySelector('.lg-lat')).textAlign,
    };
  });
  assert.equal(alignment.headModel, alignment.cellModel,
    'the model header is not aligned with the model column');
  assert.equal(alignment.headLat, alignment.cellLat,
    'the decision-time header is not aligned with the decision-time column');
  const href = await link.getAttribute('href');
  assert.match(href, /^\/console\/routing\.html\?request=.+/);
  await Promise.all([page.waitForURL(/routing\.html\?request=/), link.click()]);
  await page.waitForSelector('#cvNodes [data-node-id="power-target"].is-final', { timeout: 15000 });

  const opened = await page.evaluate(async () => {
    const { app } = await import('/console/routing/app.js');
    const css = selector => {
      const el = document.querySelector(selector);
      return el ? getComputedStyle(el).display : 'missing';
    };
    const start = app.graph.nodes.find(node => node.id === 'start').position;
    return {
      final: app.replay ? app.replay.final.target_id : null,
      locked: app.kit.isLocked(),
      replayMode: document.body.classList.contains('is-log-replay'),
      badgeHidden: document.getElementById('cvSnapshotBadge').hidden,
      palette: css('#cvPalette'),
      inspector: css('#cvInspector'),
      actions: css('.rtc-actions'),
      lifecycle: css('#cvLifecycle'),
      tryRow: css('.rtc-try-row'),
      chips: css('#cvTryChips'),
      runButton: css('#cvTryRun'),
      playIcon: css('.rtc-try-ico'),
      rerun: !!document.getElementById('cvTryRerun'),
      clear: !!document.getElementById('cvTryClear'),
      selectDisabled: document.getElementById('cvTreeSelect').disabled,
      requestInput: document.getElementById('cvTryInput'),
      inputValue: document.getElementById('cvTryInput').value,
      inputReadOnly: document.getElementById('cvTryInput').readOnly,
      replayText: app.replay ? app.replay.text : null,
      inspectorBody: document.getElementById('cvInspectorBody').innerHTML,
      zoomVisible: getComputedStyle(document.getElementById('cvZoom')).display,
      position: { x: start.x, y: start.y },
    };
  });
  assert.equal(opened.final, 'power-target');
  assert.equal(opened.locked, true, 'the replay canvas is not locked');
  assert.equal(opened.replayMode, true);
  assert.equal(opened.badgeHidden, false, 'the read-only badge is missing');
  assert.equal(await page.locator('#cvSnapshotBadge').isVisible(), true,
    'the replay badge is not visible');
  assert.match(await page.locator('#cvSnapshotBadge').innerText(), /只读|read-only/,
    'the replay badge does not say the replay is read-only');
  /* No save, enable or editing affordance may survive in replay mode. */
  for (const id of ['cvSave', 'cvEnable', 'cvAutoLayout', 'cvUndo', 'cvTryBtn', 'cvDisable']) {
    assert.equal(await page.locator('#' + id).isVisible(), false,
      `replay mode still exposes #${id}`);
  }
  for (const key of ['palette', 'inspector', 'actions', 'lifecycle', 'chips']) {
    assert.equal(opened[key], 'none', `replay mode still shows ${key}`);
  }
  /* 回放问题放回画布原有的试算问题输入位：只读、无运行按钮/图标/样例。 */
  assert.notEqual(opened.tryRow, 'none', 'replay mode hid the logged request question');
  assert.equal(opened.runButton, 'none', 'replay mode shows the try-run button');
  assert.equal(opened.playIcon, 'none', 'replay mode shows the try-run icon');
  assert.equal(opened.rerun, false, 'replay mode offers rerun');
  assert.equal(opened.clear, false, 'replay mode offers clear');
  assert.equal(opened.selectDisabled, true, 'the replay group selector is still enabled');
  assert.equal(opened.inputValue, S1_TEXT, 'the replay question is not in the try input');
  assert.equal(opened.inputReadOnly, true, 'the replay try input is editable');
  assert.equal(opened.replayText, S1_TEXT, 'the replay does not carry the logged request text');
  assert.equal(opened.inspectorBody, '', 'replay mode rendered inspector forms');
  assert.notEqual(opened.zoomVisible, 'none', 'replay mode lost the zoom controls');

  /* 拖动 start 节点：只读画布只能选中，不能改坐标。 */
  const box = await page.locator('#cvNodes [data-node-id="start"]').boundingBox();
  const centerX = box.x + box.width / 2;
  const centerY = box.y + box.height / 2;
  await page.mouse.move(centerX, centerY);
  await page.mouse.down();
  await page.mouse.move(centerX + 90, centerY + 50, { steps: 6 });
  await page.mouse.up();
  const dragged = await page.evaluate(async () => {
    const { app } = await import('/console/routing/app.js');
    const start = app.graph.nodes.find(node => node.id === 'start').position;
    return { x: start.x, y: start.y };
  });
  assert.deepEqual(dragged, opened.position, 'a decision replay allowed dragging a node');

  /* 完整只读：拖线、Delete/Backspace、撤销、条件 chip 和保存都不能改图或发写请求。 */
  const graphBefore = await page.evaluate(async () => {
    const { app } = await import('/console/routing/app.js');
    return JSON.stringify(app.tree);
  });
  const writes = [];
  const onWrite = request => {
    if (request.method() === 'GET') return;
    if (!request.url().startsWith(routerBase)) return;
    writes.push(request.method() + ' ' + request.url());
  };
  page.on('request', onWrite);
  try {
    /* 输出端口拖到输入端口：只读画布不能新增连线。 */
    const from = await page.locator(
      '#cvNodes [data-node-id="start"] [data-port][data-port-dir="out"]').first().boundingBox();
    const to = await page.locator(
      '#cvNodes [data-node-id="capability"] [data-port][data-port-dir="in"]').first().boundingBox();
    assert.ok(from && to, 'replay canvas lost its connection ports');
    await page.mouse.move(from.x + from.width / 2, from.y + from.height / 2);
    await page.mouse.down();
    await page.mouse.move(to.x + to.width / 2, to.y + to.height / 2, { steps: 10 });
    await page.mouse.up();

    /* 选中节点后 Delete/Backspace 与撤销都不能改图。 */
    const target = await page.locator('#cvNodes [data-node-id="power-target"]').boundingBox();
    await page.mouse.click(target.x + 24, target.y + 12);
    await page.keyboard.press('Delete');
    await page.keyboard.press('Backspace');
    await page.keyboard.press(MOD + '+z');
    await page.waitForTimeout(60);

    /* 条件摘要始终保持只读，回放时也不得打开编辑器。 */
    const chip = page.locator('#cvNodes [data-cond-edge]').first();
    if (await chip.count()) {
      await chip.click();
      assert.equal(await page.evaluate(() => document.getElementById('cvCondPop').hidden), true,
        'a decision replay opened the condition editor');
    }
  } finally {
    page.off('request', onWrite);
  }
  const graphAfter = await page.evaluate(async () => {
    const { app } = await import('/console/routing/app.js');
    return JSON.stringify(app.tree);
  });
  assert.equal(graphAfter, graphBefore, 'a read-only interaction changed the graph JSON');
  assert.deepEqual(writes, [], 'a read-only interaction issued a write request');
  assert.equal(await page.evaluate(
    () => getComputedStyle(document.getElementById('cvInspector')).display), 'none',
  'replay mode rendered the inspector after selection');
  assert.equal(await page.evaluate(
    () => getComputedStyle(document.querySelector('.rtc-actions')).display), 'none',
  'the replay still offers toolbar actions');

  /* 刷新同一 URL 仍能回放：图来自决策事件内嵌的旧图，不依赖当前编辑中的 tree。 */
  await page.reload();
  await page.waitForSelector('#cvNodes [data-node-id="power-target"].is-final', { timeout: 15000 });
  const reloaded = await page.evaluate(async () => {
    const { app } = await import('/console/routing/app.js');
    return {
      final: app.replay ? app.replay.final.target_id : null,
      locked: app.kit.isLocked(),
      replayMode: document.body.classList.contains('is-log-replay'),
      inputValue: document.getElementById('cvTryInput').value,
      inputReadOnly: document.getElementById('cvTryInput').readOnly,
    };
  });
  assert.equal(reloaded.final, 'power-target');
  assert.equal(reloaded.locked, true);
  assert.equal(reloaded.replayMode, true);
  assert.equal(reloaded.inputValue, S1_TEXT, 'a reload lost the replay question');
  assert.equal(reloaded.inputReadOnly, true);

  /* 节点上的条件摘要在普通编辑态也只读；回放同样不得弹出编辑器。 */
  const chip = page.locator('#cvNodes [data-cond-edge]').first();
  if (await chip.count()) {
    await chip.click();
    assert.equal(await page.evaluate(() => document.getElementById('cvCondPop').hidden), true,
      'a decision replay opened the condition editor');
  }
  assert.equal(await page.evaluate(
    () => getComputedStyle(document.querySelector('.rtc-actions')).display), 'none',
  'the replay still offers toolbar actions');
});

test('decision replay keeps the events own graph and the memory log is volatile', async () => {
  await api('POST', '/v1/chat/completions', {
    model: 'ignored',
    messages: [{ role: 'user', content: S1_TEXT }],
    stream: false,
  });
  await waitForDecisionLogs();
  await page.goto(routerBase + '/console/logs.html');
  const link = page.locator('.lg-item .lg-snap-btn').first();
  await link.waitFor({ state: 'visible' });
  const href = await link.getAttribute('href');
  assert.match(href, /^\/console\/routing\.html\?request=.+/);
  await Promise.all([page.waitForURL(/routing\.html\?request=/), link.click()]);
  await page.waitForSelector('#cvNodes [data-node-id="power-target"].is-final', { timeout: 15000 });
  const requestId = new URL(page.url()).searchParams.get('request');
  assert.ok(requestId, 'the replay URL lost the decision id');

  const readReplay = () => page.evaluate(async () => {
    const { app } = await import('/console/routing/app.js');
    const stable = value => JSON.stringify(value, (key, item) =>
      item && typeof item === 'object' && !Array.isArray(item)
        ? Object.keys(item).sort().reduce((sorted, name) => {
            sorted[name] = item[name];
            return sorted;
          }, {})
        : item);
    const start = app.graph.nodes.find(node => node.id === 'start').position;
    return {
      final: app.replay.final.target_id,
      trace: app.replay.trace,
      tree: stable(app.tree),
      position: { x: start.x, y: start.y },
      requestText: document.getElementById('cvTryInput').value,
    };
  });
  const before = await readReplay();
  assert.equal(before.requestText, S1_TEXT, 'the decision replay lost the request text');

  /* 当前 tree 后来被改动：仍在内存里的旧决策事件回放必须保持请求发生时的图
     （回放只读事件内嵌的 graph，不读当前图或快照表）。 */
  const current = (await api('GET', '/admin/trees/' + TREE_ID)).tree;
  const movedCanvas = JSON.parse(JSON.stringify(current.canvas));
  movedCanvas.start = {
    x: movedCanvas.start.x + 70,
    y: movedCanvas.start.y + 40,
  };
  try {
    const moved = await api('PUT', '/admin/trees/' + TREE_ID, {
      root: current.root,
      canvas: movedCanvas,
      base_document_sha256: current.document_sha256,
    });
    assert.notDeepEqual(moved.tree.canvas.start, before.position,
      'the tree edit did not move the edited graph');
    await page.reload();
    await page.waitForSelector('#cvNodes [data-node-id="power-target"].is-final', { timeout: 15000 });
    const replayed = await readReplay();
    assert.deepEqual(replayed.position, before.position,
      'the decision replay picked up a later tree edit');
    assert.equal(replayed.tree, before.tree,
      'the decision replay tree changed after a later edit');
    assert.equal(replayed.final, before.final);
    assert.equal(replayed.requestText, S1_TEXT);
  } finally {
    /* 恢复基线图，后续用例继续使用同一 QA 进程。 */
    const latest = (await api('GET', '/admin/trees/' + TREE_ID)).tree;
    await api('PUT', '/admin/trees/' + TREE_ID, {
      root: latest.root,
      canvas: current.canvas,
      base_document_sha256: latest.document_sha256,
    });
  }

  /* 真实进程重启：内存决策日志清空，列表为空、旧回放 404，绝不从 SQLite 恢复。 */
  await restartRouter();
  const retained = await api('GET', '/admin/requests/recent');
  assert.deepEqual(retained.requests, [],
    'the restarted router restored the volatile decision logs from the database');
  const stats = await api('GET', '/admin/requests/stats');
  assert.equal(stats.ring_size, 0, 'the restarted router kept an in-memory decision log');
  assert.equal(stats.ring_limit, 100);
  assert.equal(retained.window.ring_limit, stats.ring_limit);
  assert.equal(retained.window.ring_size, stats.ring_size);

  /* 回放接口对已清空的决策日志返回 404：这是本用例预期的网络错误。 */
  expectHttpStatusError({
    url: /\/admin\/requests\/[^/]+\/replay$/,
    status: /404/,
  });
  await page.reload();
  await page.waitForSelector('#cvToast .rtc-toast', { timeout: 15000 });
  const cleared = await page.evaluate(async () => {
    const { app } = await import('/console/routing/app.js');
    const toast = document.getElementById('cvToast');
    return {
      booted: app.booted,
      replay: app.replay ? 'present' : null,
      nodes: document.querySelectorAll('#cvNodes .rtc-node').length,
      toast: toast ? toast.innerText : '',
    };
  });
  assert.equal(cleared.replay, null,
    'the restarted router replayed a decision log that is no longer in memory');
  assert.equal(cleared.nodes, 0,
    'the replay page loaded a graph after the volatile log was cleared');
  assert.match(cleared.toast, /决策回放|Decision replay/,
    'a missing decision log did not surface a replay load error: ' + cleared.toast);
});

/* ── Task 5 · Agent 请求判断（实验）：持久化回放只读画真实答案 ───────────
   spec §8.3 / §9.1：回放只从同一条决策事件的 question trace 恢复 是/否 答案、
   P(yes) 与边状态，绝不从 request_facts 推导（下面故意让事件答案是「否」而事实
   has_tool_history=true）；只读回放不能重跑，也绝不再发 /admin/try。 */

function agentReplayTree(agentId) {
  const target = (id, priority) => ({
    id: id, type: 'target', models: [{ model: 'deepseek-v3' }], priority: priority
  });
  const edge = (id, source, sourcePort, node, port) => ({
    id: id, source: source, source_port: sourcePort,
    target: node, target_port: port, condition: null
  });
  return {
    id: 'agent-replay-tree',
    name: 'Agent 实验决策组',
    timezone: EXAMPLE.timezone,
    sticky: EXAMPLE.sticky,
    root: {
      id: 'root', type: 'graph',
      nodes: [
        { id: 'start', type: 'start' },
        { id: agentId, type: 'question', question_type: 'agent' },
        target('agent-yes', 1),
        target('agent-no', 2)
      ],
      edges: [
        edge('e-start-agent', 'start', 'out', agentId, 'in_1'),
        edge('e-agent-yes', agentId, 'yes', 'agent-yes', 'in_1'),
        edge('e-agent-no', agentId, 'no', 'agent-no', 'in_1')
      ],
      error_fallback: 'agent-no'
    },
    canvas: {
      start: { x: 40, y: 220 },
      [agentId]: { x: 340, y: 220 },
      'agent-yes': { x: 660, y: 140 },
      'agent-no': { x: 660, y: 300 }
    },
    backends: JSON.parse(JSON.stringify(EXAMPLE.backends)),
    jev: JSON.parse(JSON.stringify(EXAMPLE.jev)),
    jev_window: JSON.parse(JSON.stringify(EXAMPLE.jev_window)),
    time_periods: JSON.parse(JSON.stringify(EXAMPLE.time_periods))
  };
}

/* 一条持久化决策事件的 trace：question 事件带 agent 专属机器字段
   （question_type / selected / noul / margin），端口是互补布尔。 */
function agentReplayTrace(agentId, answer) {
  const yes = answer === 'yes';
  const winner = yes ? 'agent-yes' : 'agent-no';
  return [
    { event: 'time', timezone: 'Asia/Shanghai', active_periods: [] },
    { event: 'wave', wave: 1, questions: [agentId], duration_ms: 12, failed: false, error: null },
    {
      event: 'question', wave: 1, node_id: agentId, question_type: 'agent',
      ports: { yes: yes, no: !yes }, selected: answer,
      noul: yes ? 0.91 : 0.42, margin: yes ? 0.82 : -0.16,
      duration_ms: 12, usage: {}
    },
    {
      event: 'slot', node_id: agentId, port: 'in_1', edge_id: 'e-start-agent',
      source: 'start', source_port: 'out', raw: true, condition: null,
      status: 'true', wave: 0
    },
    {
      event: 'slot', node_id: 'agent-yes', port: 'in_1', edge_id: 'e-agent-yes',
      source: agentId, source_port: 'yes', raw: yes, condition: null,
      status: yes ? 'true' : 'false', wave: 1
    },
    {
      event: 'slot', node_id: 'agent-no', port: 'in_1', edge_id: 'e-agent-no',
      source: agentId, source_port: 'no', raw: !yes, condition: null,
      status: yes ? 'false' : 'true', wave: 1
    },
    {
      event: 'activate', node_id: winner, wave: 1,
      via_port: yes ? 'yes' : 'no', via_node: agentId
    },
    {
      event: 'final', target_id: winner, kind: 'target',
      priority: yes ? 1 : 2,
      candidates: [{
        target_id: winner, priority: yes ? 1 : 2,
        via_node: agentId, via_port: yes ? 'yes' : 'no', wave: 1
      }]
    }
  ];
}

test('Agent 请求判断（实验）· persisted replay paints the answer read-only', async () => {
  const agentId = 'agent-q';
  /* 两条事件的答案与事实故意不一致：has_tool_history=true 的事件答案是「否」，
     回放必须照抄事件答案，绝不把结构事实推成「是」。 */
  const cases = [
    { id: 'agent-replay-yes', answer: 'yes', label: '是', prob: '0.91', target: 'agent-yes', selected: [true, false] },
    { id: 'agent-replay-no', answer: 'no', label: '否', prob: '0.42', target: 'agent-no', selected: [false, true] }
  ];
  const tryRequests = [];
  const onRequest = request => {
    const path = new URL(request.url()).pathname;
    if (path.indexOf('/admin/try') === 0) tryRequests.push(path);
  };
  page.on('request', onRequest);
  try {
    for (const item of cases) {
      const matcher = '**/admin/requests/' + item.id + '/replay';
      await page.route(matcher, route => route.fulfill({
        status: 200,
        contentType: 'application/json',
        body: JSON.stringify({
          request_id: item.id,
          tree: agentReplayTree(agentId),
          trace: agentReplayTrace(agentId, item.answer),
          request: {
            id: item.id, ts: '2026-12-05T10:00:00+08:00',
            analysis_input: '请按这份巡检清单逐项执行并汇总结果。',
            decision: 'route', model: null, outcome_state: 'completed',
            selection_reason: null,
            request_facts: { has_tool_history: true }
          }
        })
      }));
      try {
        await page.goto(routerBase + '/console/routing.html?request=' + item.id);
        await page.waitForSelector('#cvNodes .rtc-node', { timeout: 15000 });
        await waitFor(async () => {
          const { app } = await import('/console/routing/app.js');
          return !!(app.booted && app.replay);
        });
        const view = await page.evaluate(async id => {
          const { app } = await import('/console/routing/app.js');
          const text = value => String(value == null ? '' : value).replace(/\s+/g, ' ').trim();
          const el = document.querySelector('#cvNodes [data-node-id="' + id + '"]');
          const display = selector => {
            const node = document.querySelector(selector);
            return node ? getComputedStyle(node).display : 'missing';
          };
          const factInput = document.getElementById('cvTryFact-has_tool_history');
          return {
            title: el ? text((el.querySelector('.rtc-title') || {}).textContent) : '',
            desc: el ? text((el.querySelector('.rtc-instr') || {}).textContent) : '',
            result: el ? text((el.querySelector('[data-live="agent"]') || {}).textContent) : '',
            cardText: el ? text(el.textContent) : '',
            rows: el ? Array.prototype.map.call(el.querySelectorAll('.rtc-sump[data-agent]'),
              row => row.dataset.agent + ':' + row.classList.contains('is-sel')) : [],
            final: app.replay && app.replay.final ? app.replay.final.target_id : null,
            locked: app.kit.isLocked(),
            replayMode: document.body.classList.contains('is-log-replay'),
            badgeHidden: document.getElementById('cvSnapshotBadge').hidden,
            rerun: !!document.getElementById('cvTryRerun'),
            clear: !!document.getElementById('cvTryClear'),
            runButton: display('#cvTryRun'),
            inspector: display('#cvInspector'),
            inspectorBody: document.getElementById('cvInspectorBody').innerHTML,
            inputReadOnly: document.getElementById('cvTryInput').readOnly,
            factDisabled: factInput ? factInput.disabled : null,
            bodyText: text(document.body.textContent)
          };
        }, agentId);
        assert.equal(view.title, 'Agent 请求判断（实验）',
          'the replayed agent card lost its visible name');
        assert.equal(view.desc, '判断是否是 agent 请求（实验）');
        assertIncludes(view.result, item.label,
          'the replay did not paint the persisted answer (' + item.answer + '): ' + view.result);
        assertIncludes(view.result, item.prob, 'the replay lost P(yes)');
        assert.deepEqual(view.rows, ['yes:' + item.selected[0], 'no:' + item.selected[1]],
          'the replay did not mark the persisted selected port');
        assert.equal(view.final, item.target, 'the replay did not restore the final target');
        /* 只读：锁画布、只读徽标、无重跑/清除/试算按钮、检查器不渲染、事实控件锁定。 */
        assert.equal(view.locked, true, 'the replay canvas is not locked');
        assert.equal(view.replayMode, true, 'the replay page is not in log-replay mode');
        assert.equal(view.badgeHidden, false, 'the read-only badge is missing');
        assert.equal(view.rerun, false, 'the read-only replay offers rerun');
        assert.equal(view.clear, false, 'the read-only replay offers clear');
        assert.equal(view.runButton, 'none', 'the read-only replay shows the try-run button');
        assert.equal(view.inspector, 'none', 'the read-only replay renders the inspector');
        assert.equal(view.inspectorBody, '', 'the read-only replay rendered inspector forms');
        assert.equal(view.inputReadOnly, true, 'the replay request input is editable');
        assert.equal(view.factDisabled, true, 'the replay request-fact controls are editable');
        /* 隐私：回放 DOM 里绝不出现工具名 / 参数 / 结果 / 路径 / 系统提示词。 */
        assert.equal(/tool_calls|iscputils|read_file|\/Users\/|system prompt/i.test(view.cardText),
          false, 'the replayed agent card leaked tool content: ' + view.cardText);
      } finally {
        await page.unroute(matcher);
      }
    }
    assert.deepEqual(tryRequests, [],
      'the read-only replay issued /admin/try requests: ' + tryRequests.join(', '));
  } finally {
    page.off('request', onRequest);
  }
});

await runIfMain(import.meta.url);
