/* RoutePilot 控制台 QA · 画布编辑用例（Task 10/12/14：骨架、视口、节点/连线、条件、历史、导入导出、保存/启用、树切换、响应式）
   ------------------------------------------------------------------
   本文件只注册用例，不启动服务，也不持有页面状态：真实启动、mock、浏览器、
   管理面 API 与 teardown 全部由 ../console_qa.mjs 提供（同一进程内单页顺序执行）。
   入口：`npm run check:console`（全量）或 `QA_ONLY=<正则> node scripts/console_qa.mjs`；
   也可单独执行：`node scripts/console_qa/canvas.mjs`。
   ------------------------------------------------------------------ */

import assert from 'node:assert/strict';
import path from 'node:path';
import {
  BASELINE,
  BASELINE_RUNTIME,
  EXAMPLE,
  EXAMPLE_ROOT,
  EXAMPLE_EDGES,
  EXAMPLE_NODES,
  EXAMPLE_START,
  EXAMPLE_TARGETS,
  HISTORY_LIMIT,
  MIN_K,
  JEV_MODEL,
  MOD,
  S1_NOW,
  mockState,
  TREE_ID,
  api,
  appSnapshot,
  assertIncludes,
  beforeUnloadBlocked,
  blankPoint,
  clearToasts,
  clickCanvasAction,
  clickEdge,
  clickNode,
  danglingEdgeIds,
  draftStatus,
  dragLibraryItem,
  dragNodeBy,
  dragPort,
  edgeOf,
  ensureBaselineTree,
  expectHttpStatusError,
  expectedHttpStatusErrors,
  expectNever,
  exportViaUi,
  issueCodes,
  mockBase,
  openCanvas,
  openEdgeConditionPop,
  openIssuesPanel,
  page,
  portPoint,
  prepareTryCanvas,
  resetExpectedHttpStatusErrors,
  routerBase,
  runIfMain,
  runTrySample,
  saveNow,
  screenshot,
  serverTree,
  setImportPayload,
  test,
  toastText,
  treeRuntimeFields,
  bindTreeRoot,
  trySnapshot,
  waitCondPop,
  waitConfirmDialog,
  waitEdgeCondition,
  waitFor,
  waitForDecisionLogs,
  showInspectorTab,
  waitInspectorBranch,
  waitToastIncludes
} from '../console_qa.mjs';

/* v6：启用图必须绑定主 KEY。QA 环境没有 token-factory，这里按主 KEY 选择器
   写回草稿的同一路径（app.change('root-token', …)）绑定后立即保存，再让用例去启用。 */
async function bindDraftRoot(rootTokenId) {
  await page.evaluate(async root => {
    const { app } = await import('/console/routing/app.js');
    app.change('root-token', tree => { tree.root_token_id = root; });
  }, rootTokenId);
  await saveNow();
}

/* 空草稿契约（spec §6.2）：新建组不带任何模型，而普通保存仍要求 target 有模型
   （422 target_models_required）。QA 没有 token-factory，无法从主 KEY 拉模型，
   因此这里把基线快照的 provider/模型写进当前草稿并给 target 挂一个模型——与画布
   选择模型时「把模型补进运行快照」的路径同效，用于继续走保存/启用生命周期。 */
async function injectBaselineModel(modelId) {
  /* 普通保存走「完整画布校验」：除 target 模型外还要求 JEV 与服务目录同源，
     因此这里整份四字段快照一起写进草稿（等价于绑主 KEY 后在画布内选模型+服务）。 */
  await page.evaluate(async payload => {
    const { app } = await import('/console/routing/app.js');
    app.change('models', tree => {
      tree.runtime.backends = JSON.parse(JSON.stringify(payload.backends));
      tree.runtime.jev = JSON.parse(JSON.stringify(payload.jev));
      tree.runtime.jev_window = JSON.parse(JSON.stringify(payload.jev_window));
      tree.runtime.time_periods = JSON.parse(JSON.stringify(payload.time_periods));
      const target = tree.root.nodes.find(node => node.type === 'target');
      if (target) {
        target.models = [{ model: payload.modelId, reasoning: null }];
      }
    });
  }, {
    ...runtimeDocumentFields(BASELINE_RUNTIME),
    modelId: modelId || BASELINE_RUNTIME.backends.models[0].id,
  });
}

/* 严格自包含 v7 文档：导入/保存只接受带完整四字段运行快照的文档。
   以仓库示例文档（EXAMPLE）为基线构造，可按用例覆盖 name/sticky/root 等字段。 */
/* 内部运行快照 → 导入文档的扁平四字段（Node 侧 helper）。 */
function runtimeDocumentFields(runtime) {
  return {
    backends: JSON.parse(JSON.stringify(runtime.backends)),
    jev: JSON.parse(JSON.stringify(runtime.jev)),
    jev_window: JSON.parse(JSON.stringify(runtime.jev_window)),
    time_periods: JSON.parse(JSON.stringify(runtime.time_periods))
  };
}

function strictDocument(overrides) {
  const document = {
    kind: 'sr-routing-graph',
    version: 7,
    name: EXAMPLE.name,
    root_token_id: EXAMPLE.root_token_id || 0,
    enabled: EXAMPLE.enabled === true,
    default: EXAMPLE.default === true,
    timezone: EXAMPLE.timezone,
    sticky: EXAMPLE.sticky,
    root: JSON.parse(JSON.stringify(EXAMPLE_ROOT)),
    backends: JSON.parse(JSON.stringify(EXAMPLE.backends)),
    jev: JSON.parse(JSON.stringify(EXAMPLE.jev)),
    jev_window: JSON.parse(JSON.stringify(EXAMPLE.jev_window)),
    time_periods: JSON.parse(JSON.stringify(EXAMPLE.time_periods))
  };
  if (EXAMPLE.canvas) document.canvas = JSON.parse(JSON.stringify(EXAMPLE.canvas));
  return Object.assign(document, overrides || {});
}

/* 导入被拒的 toast 必须带具体原因：解析/运行配置契约错误没有节点位置，只报
   「导入失败：」前缀或「N 个校验问题」计数会把真正的原因藏起来。这里断言完整
   的本地化拒绝文案；若实现退回泛化文案，waitToastIncludes 会超时而失败。 */
async function expectImportReason(reason) {
  assert.ok(reason && reason.trim(), 'expected import reason is empty');
  const generic = await page.evaluate(async () => {
    const { tf } = await import('/console/i18n.js');
    return {
      prefix: tf('cv.toastImportRejected', { err: '__REASON__' }).split('__REASON__')[0].trim(),
      count: tf('cv.toastImportIssues', { n: 1 }).trim()
    };
  });
  assert.notEqual(reason.trim(), generic.prefix, 'the asserted reason is only the generic prefix');
  const expected = await page.evaluate(async text => {
    const { tf } = await import('/console/i18n.js');
    return tf('cv.toastImportRejected', { err: text });
  }, reason);
  await waitToastIncludes(expected);
  const actual = (await toastText()).trim();
  assert.ok(actual.includes(reason), 'import rejection dropped the specific reason: ' + actual);
  assert.notEqual(actual, generic.count,
    'import rejection still showed only the generic issue count: ' + actual);
  assert.notEqual(actual, generic.prefix,
    'import rejection still showed only the generic prefix: ' + actual);
}

/* 与页面同一份 document.js 计算「导入会给出的具体原因」：UI 必须把它显示出来，
   而不是丢掉原因只报问题数量（断言的判别点在 UI 装配，不在文案字面）。 */
async function parseImportReason(document) {
  const reason = await page.evaluate(async payload => {
    const RTDocument = await import('/console/routing/document.js');
    const result = RTDocument.parseImport(JSON.stringify(payload));
    const issues = Array.isArray(result.issues) ? result.issues : [];
    const issue = issues.find(item => item.code === 'graph_parse_error') || issues[0] || null;
    return (issue && issue.zh) || result.error || '';
  }, document);
  assert.ok(reason, 'parseImport produced no reason for the rejected document');
  return reason;
}

test('Task 10 · canvas skeleton renders the graph with no page overflow', async () => {
  await openCanvas();
  const metrics = await page.evaluate(() => ({
    nodes: document.querySelectorAll('#cvStage [data-node-id]').length,
    edges: document.querySelectorAll('#cvEdges path.rtc-edge').length,
    groups: document.querySelectorAll('#cvPalBody .rtc-pgroup').length,
    inspector: !!document.getElementById('cvInspector'),
    minimap: !!document.getElementById('cvMinimap'),
    trybar: !!document.getElementById('cvTryBar'),
    zoom: document.getElementById('cvZoomLabel').textContent,
    miniNodes: document.querySelectorAll('#cvMinimapSvg .rtc-mini-node').length,
    miniView: document.querySelectorAll('#cvMinimapSvg .rtc-mini-view').length,
    scrollW: document.documentElement.scrollWidth,
    clientW: document.documentElement.clientWidth,
    scrollH: document.documentElement.scrollHeight,
    innerH: window.innerHeight
}));
  assert.equal(metrics.nodes, EXAMPLE_NODES);
  assert.equal(metrics.edges, EXAMPLE_EDGES);
  assert.equal(metrics.groups, 4);
  assert.ok(metrics.inspector && metrics.minimap && metrics.trybar);
  assert.match(metrics.zoom, /^\d+%$/);
  assert.equal(metrics.miniNodes, EXAMPLE_NODES);
  assert.equal(metrics.miniView, 1);
  assert.equal(HISTORY_LIMIT, 100, 'draft history limit changed');
  assert.ok(metrics.scrollW <= metrics.clientW + 1, `horizontal overflow: ${metrics.scrollW} > ${metrics.clientW}`);
  assert.ok(metrics.scrollH <= metrics.innerH + 1, `vertical page scroll: ${metrics.scrollH} > ${metrics.innerH}`);
  const emptySlot = await page.evaluate(() => {
    const row = document.querySelector('#cvNodes .rtc-slot.is-empty');
    if (!row) return null;
    const id = row.querySelector('.rtc-slot-id');
    return {
      id: id ? id.textContent.trim() : '',
      addChips: document.querySelectorAll('#cvNodes .rtc-slot-add').length,
      display: getComputedStyle(row).display,
      border: getComputedStyle(row).borderTopStyle,
      title: row.getAttribute('title') || ''
};
});
  assert.ok(emptySlot, 'empty slot placeholder missing');
  assert.match(emptySlot.id, /^in_\d+$/);
  assert.equal(emptySlot.addChips, 0, 'canvas must not offer slot-add chips (inspector owns adding)');
  assert.equal(emptySlot.display, 'none', 'empty slots must stay hidden at rest');
  assert.equal(emptySlot.border, 'dashed');
  assert.match(emptySlot.title, /检查器|inspector/);
  const english = await page.evaluate(async () => {
    const { setLang, t, tf } = await import('/console/i18n.js');

    setLang('en');
    const node = document.querySelector('[data-node-id="and-power"]');
    const chip = node.querySelector('[data-cond-edge]');
    const out = {
      badge: node.querySelector('.rtc-badge').textContent.trim(),
      chip: chip ? chip.textContent.trim() : ''
};
    setLang('zh');
    return out;

});
  assert.equal(english.badge, 'AND', 'logic operator name leaked graph.js Chinese into the EN card');
  assert.equal(english.chip, '> 0.65', 'numeric condition chip is not rendered from the port type');
  await screenshot('task10-canvas-1440.png');

  await page.setViewportSize({ width: 1280, height: 800 });
  await page.waitForFunction(() => window.innerWidth === 1280 &&
    document.getElementById('cvPalette').getBoundingClientRect().width > 0 &&
    document.getElementById('cvInspector').getBoundingClientRect().width > 0);
  const narrow = await page.evaluate(() => ({
    scrollW: document.documentElement.scrollWidth,
    clientW: document.documentElement.clientWidth,
    scrollH: document.documentElement.scrollHeight,
    innerH: window.innerHeight,
    paletteVisible: document.getElementById('cvPalette').getBoundingClientRect().width > 0,
    inspectorVisible: document.getElementById('cvInspector').getBoundingClientRect().width > 0
}));
  assert.ok(narrow.scrollW <= narrow.clientW + 1, `1280 horizontal overflow: ${narrow.scrollW} > ${narrow.clientW}`);
  assert.ok(narrow.scrollH <= narrow.innerH + 1, `1280 page scroll: ${narrow.scrollH} > ${narrow.innerH}`);
  assert.ok(narrow.paletteVisible && narrow.inspectorVisible);
  await screenshot('task10-canvas-1280.png');
  await page.locator('[data-act="zoom-reset"]').click();
  await page.waitForFunction(() => document.querySelector('#cvZoomLabel').textContent === '100%' &&
    /scale\(1\)/.test(document.getElementById('cvWorld').style.transform));
  await screenshot('task10-canvas-100.png');
  await page.setViewportSize({ width: 1440, height: 960 });
});

test('P0 toolbar exposes every editing action inline, with no More menu', async () => {
  await ensureBaselineTree();
  await openCanvas();
  /* 用户明确要求编辑动作全部平铺在顶栏（2026-11-23）：撤销 / 重做 / 自动整理 /
     保存草稿 / 新建 / 导入 / 导出都在首屏一键可达，不能再有「更多」折叠入口。 */
  assert.equal(await page.locator('#cvMore, #cvMoreBtn').count(), 0,
    'the overflow menu must be gone');
  const tools = await page.evaluate(() =>
    Array.from(document.querySelectorAll('.rtc-tools > button')).map(element => element.id));
  assert.deepEqual(tools, ['cvUndo', 'cvRedo', 'cvAutoLayout', 'cvSave', 'cvNewTree',
                           'cvImport', 'cvExport', 'cvDefault', 'cvDisable'],
    'the editing actions changed or lost their inline order');
  for (const id of ['cvUndo', 'cvRedo', 'cvAutoLayout', 'cvSave', 'cvNewTree',
                    'cvImport', 'cvExport', 'cvTryBtn', 'cvEnable', 'cvIssuesBtn']) {
    assert.equal(await page.locator('#' + id).isVisible(), true, id + ' must be visible');
  }
  /* 停用只在已启用的决策组上出现（基线组是已启用状态）。 */
  const lifecycle = await page.evaluate(async () => {
    const { app } = await import('/console/routing/app.js');
    return {
      enabled: !!(app.tree && app.tree.enabled),
      isDefault: !!(app.tree && app.tree.default)
    };
  });
  assert.equal(await page.locator('#cvDisable').count(), 1, 'disable must stay in the toolbar');
  assert.equal(await page.locator('#cvDisable').isVisible(), lifecycle.enabled,
    'the disable action must follow the lifecycle state');
  /* 多图生命周期：默认图隐藏「设为默认」，非默认的启用图才显示；默认 pill 相反。 */
  assert.equal(lifecycle.isDefault, true, 'the baseline graph must be the default graph');
  assert.equal(await page.locator('#cvDefault').count(), 1, 'set-default must stay in the toolbar');
  assert.equal(await page.locator('#cvDefault').isVisible(), lifecycle.enabled && !lifecycle.isDefault,
    'the set-default action must follow the multi-graph lifecycle');
  assert.equal(await page.locator('#cvDefaultPill').count(), 1, 'the default pill is missing');
  assert.equal(await page.locator('#cvDefaultPill').isVisible(), lifecycle.isDefault,
    'the default pill must follow the multi-graph lifecycle');
  /* 决策组下拉框标出默认图（默认标记来自 enabled/default，不由唯一启用图推导）。 */
  const defaultMark = await page.evaluate(async () => {
    const { t } = await import('/console/i18n.js');
    const option = Array.from(document.querySelectorAll('#cvTreeSelect option'))
      .find(item => item.value === document.querySelector('#cvTreeSelect').value);
    return { expect: t('cv.treeDefault'), label: option ? option.textContent : '' };
  });
  assert.ok(defaultMark.label.includes(defaultMark.expect),
    'the tree selector does not mark the default graph: ' + defaultMark.label);
  assert.equal(await page.locator('#cvLifecycle').count(), 1, 'the lifecycle badge is missing');
  assert.equal(await page.locator('#cvLifecycle').isVisible(), true, 'the lifecycle badge must be visible');
  assert.equal(await page.locator('#cvRevision, #cvEnabled, #cvClean, #cvDirty').count(), 0,
    'legacy status badges must be gone');
  /* 平铺后动作区不能溢出：1280×800 是部署文档承诺的最小基线。 */
  const overflow = await page.evaluate(() => {
    const actions = document.querySelector('.rtc-actions');
    return { actions: actions.scrollWidth - actions.clientWidth,
             page: document.documentElement.scrollWidth - document.documentElement.clientWidth };
  });
  assert.ok(overflow.actions <= 1, 'the action row overflows horizontally: ' + overflow.actions);
  assert.ok(overflow.page <= 1, 'the page overflows horizontally: ' + overflow.page);

  await clickCanvasAction('cvAutoLayout');
  assert.ok(await page.evaluate(async () => {
    const { app } = await import('/console/routing/app.js');
    return !!(app && app.graph);
  }), 'an inline action must work without opening a menu');
});

test('Task 10 · blank drag, space+drag and middle-button drag all pan the viewport', async () => {
  await openCanvas();
  const start = await page.evaluate(async () => {
    const { app, store } = await import('/console/routing/app.js');
    return (app.kit.getViewport());
});
  let point = await blankPoint();
  assert.ok(point, 'no blank canvas point found');
  await page.mouse.move(point.x, point.y);
  await page.mouse.down();
  await page.mouse.move(point.x + 60, point.y + 30, { steps: 6 });
  await page.mouse.up();
  let viewport = await page.evaluate(async () => {
    const { app, store } = await import('/console/routing/app.js');
    return (app.kit.getViewport());
});
  assert.ok(Math.abs((viewport.tx - start.tx) - 60) < 2, `blank pan tx ${viewport.tx - start.tx} != 60`);
  assert.ok(Math.abs((viewport.ty - start.ty) - 30) < 2, `blank pan ty ${viewport.ty - start.ty} != 30`);
  assert.equal(Math.round(viewport.k * 1000), Math.round(start.k * 1000));
  assert.equal(await page.evaluate(async () => {
    const { app, store } = await import('/console/routing/app.js');
    return (app.kind());
}), 'clean');

  const beforeSpace = viewport;
  point = await blankPoint();
  await page.keyboard.down('Space');
  await page.mouse.move(point.x, point.y);
  await page.mouse.down();
  await page.mouse.move(point.x - 40, point.y + 25, { steps: 6 });
  await page.mouse.up();
  await page.keyboard.up('Space');
  viewport = await page.evaluate(async () => {
    const { app, store } = await import('/console/routing/app.js');
    return (app.kit.getViewport());
});
  assert.ok(Math.abs((viewport.tx - beforeSpace.tx) + 40) < 2, `space pan tx ${viewport.tx - beforeSpace.tx} != -40`);
  assert.ok(Math.abs((viewport.ty - beforeSpace.ty) - 25) < 2, `space pan ty ${viewport.ty - beforeSpace.ty} != 25`);

  const beforeMiddle = viewport;
  point = await blankPoint();
  await page.mouse.move(point.x, point.y);
  await page.mouse.down({ button: 'middle' });
  await page.mouse.move(point.x + 35, point.y - 20, { steps: 6 });
  await page.mouse.up({ button: 'middle' });
  viewport = await page.evaluate(async () => {
    const { app, store } = await import('/console/routing/app.js');
    return (app.kit.getViewport());
});
  assert.ok(Math.abs((viewport.tx - beforeMiddle.tx) - 35) < 2, `middle pan tx ${viewport.tx - beforeMiddle.tx} != 35`);
  assert.ok(Math.abs((viewport.ty - beforeMiddle.ty) + 20) < 2, `middle pan ty ${viewport.ty - beforeMiddle.ty} != -20`);

  /* 空格仍是按钮的原生激活键：焦点在顶栏按钮上时不能开始平移。 */
  await page.focus('#cvIssuesBtn');
  await page.keyboard.press('Space');
  await page.waitForFunction(() => !document.getElementById('cvIssues').hidden, null, { timeout: 2000 });
  assert.deepEqual(await page.evaluate(async () => {
    const { app, store } = await import('/console/routing/app.js');
    return (app.kit.getViewport());
}), viewport,
    'Space on a focused toolbar button started space-pan instead of activating the button');
  await page.keyboard.press('Escape');
  assert.equal(await page.locator('#cvIssues').isHidden(), true);
});

test('7.4-01-pan-zoom-fit-reset', async () => {
  await openCanvas();
  /* 平移（空白拖拽）也属于本条验收。 */
  const panStart = await page.evaluate(async () => {
    const { app, store } = await import('/console/routing/app.js');
    return (app.kit.getViewport());
});
  const blank = await blankPoint();
  assert.ok(blank, 'no blank canvas point for pan');
  await page.mouse.move(blank.x, blank.y);
  await page.mouse.down();
  await page.mouse.move(blank.x + 30, blank.y + 20, { steps: 5 });
  await page.mouse.up();
  const panned = await page.evaluate(async () => {
    const { app, store } = await import('/console/routing/app.js');
    return (app.kit.getViewport());
});
  assert.ok(Math.abs((panned.tx - panStart.tx) - 30) < 2, 'blank pan did not move X');
  assert.ok(Math.abs((panned.ty - panStart.ty) - 20) < 2, 'blank pan did not move Y');
  assert.equal(Math.round(panned.k * 1000), Math.round(panStart.k * 1000));

  const box = await page.locator('#cvStage').boundingBox();
  /* 输入坐标取整：浏览器输入管线会量化小数坐标，锚点断言（1e-6）会因此假红。 */
  const point = { x: Math.round(box.x + box.width / 2), y: Math.round(box.y + box.height / 2) };
  const labelBefore = await page.locator('#cvZoomLabel').textContent();
  const worldBefore = await page.evaluate(async ([x, y]) => {
    const { app, store } = await import('/console/routing/app.js');
    return (app.kit.screenToWorld(x, y));
}, [point.x, point.y]);
  await page.mouse.move(point.x, point.y);
  await page.mouse.wheel(0, -240);
  await page.waitForFunction(previous => document.querySelector('#cvZoomLabel').textContent !== previous, labelBefore);
  const worldAfter = await page.evaluate(async ([x, y]) => {
    const { app, store } = await import('/console/routing/app.js');
    return (app.kit.screenToWorld(x, y));
}, [point.x, point.y]);
  assert.ok(Math.abs(worldAfter.x - worldBefore.x) < 1e-6, 'wheel zoom X anchor moved');
  assert.ok(Math.abs(worldAfter.y - worldBefore.y) < 1e-6, 'wheel zoom Y anchor moved');
  const labelZoomed = await page.locator('#cvZoomLabel').textContent();
  assert.notEqual(labelZoomed, labelBefore);

  await page.locator('[data-act="zoom-out"]').click();
  await page.waitForFunction(previous => document.querySelector('#cvZoomLabel').textContent !== previous, labelZoomed);
  const labelOut = await page.locator('#cvZoomLabel').textContent();
  await page.locator('[data-act="zoom-in"]').click();
  await page.waitForFunction(previous => document.querySelector('#cvZoomLabel').textContent !== previous, labelOut);

  await page.locator('[data-act="zoom-reset"]').click();
  await page.waitForFunction(() => document.querySelector('#cvZoomLabel').textContent === '100%');
  await page.locator('[data-act="zoom-fit"]').click();
  const inside = await page.waitForFunction(() => {
    const stage = document.getElementById('cvStage').getBoundingClientRect();
    const nodes = Array.from(document.querySelectorAll('#cvStage [data-node-id]'));
    return nodes.length > 0 && nodes.every(el => {
      const rect = el.getBoundingClientRect();
      return rect.left >= stage.left - 1 && rect.right <= stage.right + 1 &&
        rect.top >= stage.top - 1 && rect.bottom <= stage.bottom + 1;
});
}, null, { timeout: 3000 });
  assert.equal(await inside.jsonValue(), true, 'fit left some nodes outside the stage');
});

test('Task 10 · Esc closes the quick-create overlay before clearing the selection', async () => {
  await openCanvas();
  await clickNode('and-power');
  const selected = await page.evaluate(async () => {
    const { app, store } = await import('/console/routing/app.js');
    return (app.kit.getSelection());
});
  assert.deepEqual(selected, { kind: 'node', id: 'and-power' });
  const point = await blankPoint();
  await dragPort('capability', 'prob.easy', point);
  await page.waitForFunction(() => !document.getElementById('cvQuick').hidden, null, { timeout: 3000 });
  await page.keyboard.press('Escape');
  assert.equal(await page.locator('#cvQuick').isHidden(), true);
  assert.deepEqual(await page.evaluate(async () => {
    const { app, store } = await import('/console/routing/app.js');
    return (app.kit.getSelection());
}), selected);
  await page.keyboard.press('Escape');
  assert.deepEqual(await page.evaluate(async () => {
    const { app, store } = await import('/console/routing/app.js');
    return (app.kit.getSelection());
}), { kind: null, id: null });
});

test('7.4-02-node-drag-live-layout-only', async () => {
  await openCanvas();
  const path = page.locator('#cvEdges path.rtc-edge[data-edge-id="e-start-capability"]');
  const originalD = await path.getAttribute('d');
  const originalPosition = await page.evaluate(async () => {
    const { app, store } = await import('/console/routing/app.js');

    const node = app.graph.nodes.find(item => item.id === 'start');
    return { x: node.position.x, y: node.position.y };

});
  const box = await page.locator('[data-node-id="start"]').boundingBox();
  const start = { x: box.x + box.width / 2, y: box.y + 11 };
  await page.mouse.move(start.x, start.y);
  await page.mouse.down();
  await page.mouse.move(start.x + 70, start.y + 50, { steps: 6 });
  const duringD = await path.getAttribute('d');
  assert.notEqual(duringD, originalD, 'edge path did not change during node drag');
  await page.mouse.up();
  const movedD = await path.getAttribute('d');
  assert.notEqual(movedD, originalD, 'edge path did not change after node drag');
  const movedPosition = await page.evaluate(async () => {
    const { app, store } = await import('/console/routing/app.js');

    const node = app.graph.nodes.find(item => item.id === 'start');
    return { x: node.position.x, y: node.position.y };

});
  assert.notDeepEqual(movedPosition, originalPosition);
  const dirty = await draftStatus();
  assert.equal(dirty.visible, true);
  assert.equal(dirty.kind, 'layout');
  assert.equal(dirty.state, 'unpublished');
  let snapshot = await appSnapshot();
  assert.deepEqual(snapshot.history, { undo: true, redo: false });

  const expectPosition = async expected => {
    await waitFor(async value => {
    const { app, store } = await import('/console/routing/app.js');

      const node = app.graph.nodes.find(item => item.id === 'start');
      return node && node.position.x === value.x && node.position.y === value.y;

}, expected);
};

  await clickCanvasAction('cvUndo');
  await expectPosition(originalPosition);
  snapshot = await appSnapshot();
  assert.equal(snapshot.kind, 'clean');
  assert.deepEqual(snapshot.history, { undo: false, redo: true });

  await clickCanvasAction('cvRedo');
  await expectPosition(movedPosition);

  await page.keyboard.press(`${MOD}+z`);
  await expectPosition(originalPosition);
  await page.keyboard.press(`${MOD}+Shift+z`);
  await expectPosition(movedPosition);
});

test('7.4-03-node-library-four-groups', async () => {
  await openCanvas();
  assert.equal(await page.locator('[data-lib-kind="logic-not"]').count(), 0,
    'the node library still exposes a NOT entry');
  const actions = [
    { kind: 'question-choice', how: 'click', match: node => node.type === 'question' && node.question_type === 'choice' },
    { kind: 'question-noul', how: 'drag', match: node => node.type === 'question' && node.question_type === 'noul' },
    { kind: 'logic-and', how: 'click', match: node => node.type === 'logic' && node.operator === 'and' },
    { kind: 'logic-or', how: 'drag', match: node => node.type === 'logic' && node.operator === 'or' },
    { kind: 'condition-text', how: 'click', match: node => node.type === 'condition' && node.source === 'text' },
    { kind: 'condition-periods', how: 'drag', match: node => node.type === 'condition' && node.source === 'periods' },
    { kind: 'target', how: 'click', match: node => node.type === 'target' },
    { kind: 'target', how: 'drag', match: node => node.type === 'target' }
  ];
  for (const action of actions) {
    const before = await appSnapshot();
    if (action.how === 'click') {
      await page.locator(`[data-lib-kind="${action.kind}"]`).click();
} else {
      const point = await blankPoint();
      assert.ok(point, 'no blank drop point for node library drag');
      await dragLibraryItem(action.kind, point);
}
    const after = await appSnapshot();
    const known = new Set(before.nodes.map(node => node.id));
    const added = after.nodes.filter(node => !known.has(node.id));
    assert.equal(added.length, 1, `${action.kind} (${action.how}) added ${added.length} nodes`);
    assert.ok(action.match(added[0]), `${action.kind} (${action.how}) created ${JSON.stringify(added[0])}`);
}
});

test('7.4-05-numeric-default-and-boolean-true', async () => {
  await openCanvas();
  const before = await appSnapshot();
  assert.equal(await page.locator('#cvCondPop').isHidden(), true);
  const target = { node: 'and-power', port: 'in_3' };
  await dragPort('capability', 'prob.strong', target, {
    beforeUp: async () => {
      const classes = await page.evaluate(() => ({
        empty: document.querySelector('[data-node-id="and-power"] [data-port-id="in_3"]').classList.contains('is-compatible'),
        occupied: document.querySelector('[data-node-id="and-power"] [data-port-id="in_1"]').classList.contains('is-compatible')
}));
      assert.equal(classes.empty, true, 'empty target slot was not highlighted as compatible');
      assert.equal(classes.occupied, false, 'occupied slot was highlighted as compatible');
}
});
  const after = await appSnapshot();
  assert.equal(after.edges.length, before.edges.length + 1);
  const edge = after.edges.find(item => item.target === 'and-power' && item.target_port === 'in_3');
  assert.ok(edge, 'new edge not found on and-power.in_3');
  assert.equal(edge.source, 'capability');
  assert.equal(edge.source_port, 'prob.strong');
  assert.deepEqual(edge.condition, { op: 'gt', value: 0.5 });
  const chipText = await page.locator(`#cvNodes [data-cond-edge="${edge.id}"]`).textContent();
  assert.equal(chipText.trim(), '> 0.5');
  const pop = await page.evaluate(() => ({
    hidden: document.getElementById('cvCondPop').hidden,
    edgeId: document.getElementById('cvCondPop').dataset.edgeId
}));
  assert.equal(pop.hidden, false, 'condition editor did not open for a numeric edge');
  assert.equal(pop.edgeId, edge.id);

  await clickCanvasAction('cvUndo');
  let undone = await appSnapshot();
  assert.equal(undone.edges.length, before.edges.length, 'one undo did not remove the numeric edge');
  await clickCanvasAction('cvRedo');
  const redone = await appSnapshot();
  assert.equal(redone.edges.length, before.edges.length + 1, 'redo did not restore the numeric edge');

  /* 布尔线的默认条件：null（= true），且不打开条件浮层。 */
  await openCanvas();
  await dragPort('start', 'out', { node: 'capability', port: 'in_2' });
  const booleanEdge = (await appSnapshot()).edges.find(item =>
    item.source === 'start' && item.target === 'capability' && item.target_port === 'in_2');
  assert.ok(booleanEdge, 'boolean edge was not created');
  assert.equal(booleanEdge.condition, null, 'boolean edge did not default to null (passes through)');
  const startSlot = page.locator(`#cvNodes [data-edge="${booleanEdge.id}"]`);
  assert.equal(await startSlot.locator('[data-cond-edge]').count(), 0);
  assert.equal(await startSlot.locator('[data-start-condition]').count(), 0,
    'the start slot still renders a condition chip');
  assert.equal(await page.evaluate(async id => {
    const RTCondPop = await import('/console/routing/condpop.js');
    return (RTCondPop.open(id));
}, booleanEdge.id), false);
  assert.equal(await page.locator('#cvCondPop').isHidden(), true,
    'boolean edge opened the comparison editor');
});

test('Task 10 · a boolean edge defaults to condition null and does not open the condition editor', async () => {
  await openCanvas();
  const before = await appSnapshot();
  await dragPort('start', 'out', { node: 'and-power', port: 'in_3' });
  const after = await appSnapshot();
  assert.equal(after.edges.length, before.edges.length + 1);
  const edge = after.edges.find(item => item.target === 'and-power' && item.target_port === 'in_3');
  assert.ok(edge, 'boolean edge not created');
  assert.equal(edge.condition, null);
  const startSlot = page.locator(`#cvNodes [data-edge="${edge.id}"]`);
  assert.equal(await startSlot.locator('[data-cond-edge]').count(), 0);
  assert.equal(await startSlot.locator('[data-start-condition]').count(), 0,
    'the start slot still renders a condition chip');
  assert.equal(await page.evaluate(async id => {
    const RTCondPop = await import('/console/routing/condpop.js');
    return (RTCondPop.open(id));
}, edge.id), false);
  assert.equal(await page.locator('#cvCondPop').isHidden(), true);
});

test('Task 10 · a noul question output connects to an AND gate slot', async () => {
  await openCanvas();
  /* 复现用户反馈：noul 的 yes/no 输出端口拖到与门空槽位必须能建立数值连线。 */
  const domainBox = await page.locator('[data-node-id="domain"]').boundingBox();
  assert.ok(domainBox, 'domain node not visible');
  const idsBefore = await page.evaluate(async () => {
    const { app, store } = await import('/console/routing/app.js');
    return (app.graph.nodes.map(node => node.id));
});
  await dragLibraryItem('logic-and', {
    x: domainBox.x + domainBox.width + 220,
    y: domainBox.y + 120,
});
  const andId = await page.evaluate(async ids => {
    const { app, store } = await import('/console/routing/app.js');

    const created = app.graph.nodes.filter(node =>
      node.type === 'logic' && node.operator === 'and' && !ids.includes(node.id));
    return created.length ? created[created.length - 1].id : null;

}, idsBefore);
  assert.ok(andId, 'AND gate was not created from the library');

  await dragPort('domain', 'yes', { node: andId, port: 'in_1' });
  const edge = (await appSnapshot()).edges.find(item =>
    item.source === 'domain' && item.source_port === 'yes' &&
    item.target === andId && item.target_port === 'in_1');
  assert.ok(edge, 'noul yes → AND in_1 edge was not created');
  assert.deepEqual(edge.condition, { op: 'gt', value: 0.5 }, 'numeric edge did not default to gt 0.5');
  const chipText = await page.locator(`#cvNodes [data-cond-edge="${edge.id}"]`).textContent();
  assert.equal(chipText.replace(/\s+/g, ''), '>0.5');

  /* 几何回归：汇总行输出端口必须吸附卡片右缘（不能回到行内左侧被误读成开关）。 */
  const portGeo = await page.evaluate(() => {
    const card = document.querySelector('[data-node-id="domain"]').getBoundingClientRect();
    const port = document.querySelector(
      '[data-node-id="domain"] [data-port-id="yes"][data-port-dir="out"]').getBoundingClientRect();
    return { cardRight: card.right, portCx: port.x + port.width / 2 };
});
  assert.ok(Math.abs(portGeo.cardRight - portGeo.portCx) <= 9,
    `noul yes port is not on the card right edge (card ${portGeo.cardRight}, port ${portGeo.portCx})`);
  const optPortGeo = await page.evaluate(() => {
    const card = document.querySelector('[data-node-id="capability"]').getBoundingClientRect();
    const port = document.querySelector(
      '[data-node-id="capability"] [data-port-id="selected.easy"][data-port-dir="out"]').getBoundingClientRect();
    const cardCx = card.x + card.width / 2;
    return { cardRight: card.right, portCx: port.x + port.width / 2, cardCx };
});
  assert.ok(optPortGeo.portCx > optPortGeo.cardCx,
    'choice option output port is not in the right-edge zone');
});

test('condition popup closes with Esc in edge context', async () => {
  await openCanvas();
  const edgeId = 'e-cap-strong-and-power';
  await openEdgeConditionPop(edgeId);
  const pop = await page.evaluate(() => ({
    hidden: document.getElementById('cvCondPop').hidden,
    edgeId: document.getElementById('cvCondPop').dataset.edgeId
}));
  assert.equal(pop.hidden, false);
  assert.equal(pop.edgeId, edgeId);
  await page.keyboard.press('Escape');
  assert.equal(await page.locator('#cvCondPop').isHidden(), true);
});

test('edge-owned conditions · card and node summaries stay read-only and sync from edge editor', async () => {
  await openCanvas();
  const edgeId = 'e-cap-strong-and-power';
  const original = (await edgeOf(edgeId)).condition;
  const label = page.locator(`#cvNodes [data-cond-edge="${edgeId}"]`);

  assert.equal(await label.evaluate(element => element.tagName), 'SPAN');
  assert.equal(await label.evaluate(element => getComputedStyle(element).cursor), 'default');
  await label.click();
  await expectNever(() => !document.getElementById('cvCondPop').hidden,
    'card condition summary opened the condition editor');
  assert.deepEqual((await edgeOf(edgeId)).condition, original);

  await clickEdge(edgeId);
  await waitInspectorBranch('edge', edgeId);
  await showInspectorTab('body');
  await page.locator('#cvInspectorBody [data-cond-field="op"]').selectOption('neq');
  await page.locator('#cvInspectorBody [data-cond-field="value"]').fill('0.7');
  await page.locator('#cvInspectorBody [data-act="ins-save-edge"]').click();
  await waitEdgeCondition(edgeId, { op: 'neq', value: 0.7 });
  assert.equal((await label.textContent()).trim(), '≠ 0.7');

  await clickNode('and-power');
  await waitInspectorBranch('node', 'and-power');
  await showInspectorTab('link');
  const inspectorSummary = page.locator(`#cvInspectorBody [data-cond-edge="${edgeId}"]`);
  assert.equal(await inspectorSummary.evaluate(element => element.tagName), 'SPAN');
  assert.equal((await inspectorSummary.textContent()).trim(), '≠ 0.7');

  await clickCanvasAction('cvUndo');
  await waitEdgeCondition(edgeId, original);
});

test('7.4-04-port-type-and-reject-reasons', async () => {
  await openCanvas();
  const before = await appSnapshot();
  const cases = [
    { source: 'capability', port: 'prob.easy', node: 'and-power', slot: 'in_1', pattern: /占用/ },
    { source: 'capability', port: 'prob.easy', node: 'capability', slot: 'in_2', pattern: /自身/ },
    { source: 'and-power', port: 'out', node: 'capability', slot: 'in_2', pattern: /环/ },
    { source: 'start', port: 'out', node: 'capability', slot: 'in_1', pattern: /已存在/ }
  ];
  for (const item of cases) {
    await clearToasts();
    await dragPort(item.source, item.port, { node: item.node, port: item.slot }, {
      beforeUp: async () => {
        const compatible = await page.evaluate(([node, slot]) =>
          document.querySelector(`[data-node-id="${node}"] [data-port-id="${slot}"]`).classList.contains('is-compatible'),
        [item.node, item.slot]);
        assert.equal(compatible, false, `${item.node}.${item.slot} should not be compatible`);
}
});
    await page.waitForFunction(() => document.getElementById('cvToast').textContent.trim().length > 0, null, { timeout: 3000 });
    const text = await toastText();
    assert.match(text, item.pattern, `wrong toast for ${item.source}.${item.port} → ${item.node}.${item.slot}: ${text}`);
    const now = await appSnapshot();
    assert.equal(now.edges.length, before.edges.length, 'invalid drop changed the edge count');
}

  /* v7（Task 4）：condition 也有输入槽位。示例图的 cond-text.in_1 已被 start 占用，
     拖到已占用的条件槽位仍要按「占用」拒绝，且不建边。 */
  await clearToasts();
  const condInbound = (await appSnapshot()).edges.find(edge => edge.target === 'cond-text');
  assert.ok(condInbound && condInbound.target_port === 'in_1',
    'fixture precondition: cond-text.in_1 must already be occupied by its start edge');
  await dragPort('capability', 'prob.easy', { node: 'cond-text', port: 'in_1' }, {
    beforeUp: async () => {
      const compatible = await page.evaluate(() =>
        document.querySelector('[data-node-id="cond-text"] [data-port-id="in_1"]').classList.contains('is-compatible'));
      assert.equal(compatible, false, 'an occupied condition slot was highlighted as compatible');
}
});
  await page.waitForFunction(() => document.getElementById('cvToast').textContent.trim().length > 0, null, { timeout: 3000 });
  assert.match(await toastText(), /占用/,
    'dragging onto an occupied condition slot did not report the slot-conflict reason');
  assert.equal((await appSnapshot()).edges.length, before.edges.length,
    'an occupied condition slot accepted a second edge');
});

test('v7 · dragging start onto an empty condition input slot creates the edge', async () => {
  await ensureBaselineTree();
  await openCanvas();
  /* 示例图两个条件节点已各有 start 入边；这里从库里新建一个条件，in_1 才是空槽位。 */
  const point = await blankPoint();
  assert.ok(point, 'no blank canvas point for the condition drop');
  const idsBefore = await page.evaluate(async () => {
    const { app } = await import('/console/routing/app.js');
    return (app.graph.nodes.map(node => node.id));
});
  await dragLibraryItem('condition-text', point);
  const condId = await page.evaluate(async ids => {
    const { app } = await import('/console/routing/app.js');
    const created = app.graph.nodes.filter(node =>
      node.type === 'condition' && node.source === 'text' && !ids.includes(node.id));
    return (created.length ? created[created.length - 1].id : null);
}, idsBefore);
  assert.ok(condId, 'the condition node was not created from the library');
  /* v7 前置：条件卡片必须渲染输入槽的 DOM 锚点，否则这条拖线会被画布静默丢弃。 */
  assert.equal(await page.locator(
    `[data-node-id="${condId}"] [data-port-id="in_1"][data-port-dir="in"]`).count(), 1,
  'the condition card does not render an in_1 input-slot port anchor');
  const emptyRow = page.locator(`[data-node-id="${condId}"] .rtc-slot[data-slot="in_1"]`);
  assert.equal(await emptyRow.getAttribute('data-edge'), null,
    'the new condition slot must start empty');
  const before = await appSnapshot();
  await dragPort('start', 'out', { node: condId, port: 'in_1' }, {
    beforeUp: async () => {
      const state = await page.evaluate(id => {
        const slot = document.querySelector(`[data-node-id="${id}"] [data-port-id="in_1"][data-port-dir="in"]`);
        return {
          compatible: !!slot && slot.classList.contains('is-compatible'),
          incompatible: !!slot && slot.classList.contains('is-incompatible')
};
}, condId);
      assert.equal(state.compatible, true, 'the empty condition slot was not highlighted as compatible');
      assert.equal(state.incompatible, false, 'the empty condition slot was highlighted as incompatible');
}
});
  const after = await appSnapshot();
  assert.equal(after.edges.length, before.edges.length + 1,
    'drag start → condition did not add exactly one edge');
  const edge = after.edges.find(item =>
    item.source === 'start' && item.target === condId && item.target_port === 'in_1');
  assert.ok(edge, 'drag start → condition in_1 did not create the edge');
  assert.equal(edge.source_port, 'out');
  assert.equal(edge.condition, null, 'a boolean start edge must not carry a comparison condition');
  /* 槽位行必须从「空槽」换成真实边（DOM 断言，不只查 store）。 */
  const occupiedRow = page.locator(`[data-node-id="${condId}"] .rtc-slot[data-slot="in_1"]`);
  assert.equal(await occupiedRow.getAttribute('data-edge'), edge.id,
    'the condition card did not render the occupied slot row for the new edge');
  assert.equal(await occupiedRow.locator('.rtc-slot-src').getAttribute('title'),
    `start.out → ${condId}.in_1`, 'the slot row does not describe the start source');
  const wired = await page.evaluate(async () => {
    const { app } = await import('/console/routing/app.js');
    return (app.issues.filter(issue => issue.code === 'node_unreachable').map(issue => issue.node_id));
});
  assert.deepEqual(wired, [], 'the wired condition is still reported as unreachable');
});

test('v7 · a floating condition save is rejected as node_unreachable and succeeds once start feeds it', async () => {
  await ensureBaselineTree();
  await openCanvas();
  const point = await blankPoint();
  assert.ok(point, 'no blank canvas point for the condition drop');
  const idsBefore = await page.evaluate(async () => {
    const { app } = await import('/console/routing/app.js');
    return (app.graph.nodes.map(node => node.id));
});
  await dragLibraryItem('condition-text', point);
  const condId = await page.evaluate(async ids => {
    const { app } = await import('/console/routing/app.js');
    const created = app.graph.nodes.filter(node =>
      node.type === 'condition' && node.source === 'text' && !ids.includes(node.id));
    return (created.length ? created[created.length - 1].id : null);
}, idsBefore);
  assert.ok(condId, 'the condition node was not created from the library');

  /* 第一步：浮空 condition 保存必须被服务端 node_unreachable 拒绝（PUT 422）。 */
  expectHttpStatusError({ url: /\/admin\/trees\/power-priority$/, status: /422/ });
  try {
    await clearToasts();
    await clickCanvasAction('cvSave');
    await waitFor(async id => {
      const { app } = await import('/console/routing/app.js');
      /* 只有拿到服务端 422 issue 才会同时出现「校验条展开 + 该节点不可达」。 */
      return (!document.getElementById('cvIssues').hidden &&
        app.issues.some(issue => issue.code === 'node_unreachable' && issue.node_id === id));
}, condId, { timeout: 8000 });
    await page.waitForTimeout(300);
    assert.equal(expectedHttpStatusErrors.length, 0,
      'the scoped 422 for the floating condition save was not observed at PUT /admin/trees/power-priority');
} finally {
    resetExpectedHttpStatusErrors();
}
  const rejection = await page.evaluate(async id => {
    const { app } = await import('/console/routing/app.js');
    const issue = app.issues.find(item => item.code === 'node_unreachable' && item.node_id === id);
    return (issue ? {
      level: issue.level,
      kind: issue.params && issue.params.kind,
      zh: issue.zh,
      kindOfDraft: app.kind()
} : null);
}, condId);
  assert.ok(rejection, 'the floating condition produced no node_unreachable issue');
  assert.equal(rejection.level, 'hard');
  assert.equal(rejection.kind, 'condition', 'node_unreachable must carry params.kind=condition');
  assert.match(rejection.zh, new RegExp('condition 节点不可达：' + condId),
    'the rejection text does not name the floating condition: ' + rejection.zh);
  assert.match(rejection.zh, /v7 要求所有节点从 start 可达/,
    'the rejection text does not state the v7 single-root rule: ' + rejection.zh);
  /* 用户可见：保存失败 toast（N 个校验问题）+ 校验条里的同一条文案。 */
  await waitToastIncludes(await page.evaluate(async () => {
    const { tf } = await import('/console/i18n.js');
    return (tf('cv.toastSaveIssues', { n: 1 }));
}));
  assert.equal(await page.locator('#cvIssues').isVisible(), true,
    'a rejected floating save did not reveal the validation bar');
  const panelText = await page.locator('#cvIssues').innerText();
  assert.ok(panelText.includes('condition 节点不可达：' + condId),
    'the validation bar hid the unreachable condition: ' + panelText);
  assert.equal(rejection.kindOfDraft, 'behavior', 'a rejected save cleaned the draft');

  /* 第二步：把 start 拖到条件输入槽后，同一份草稿必须保存成功。 */
  await dragPort('start', 'out', { node: condId, port: 'in_1' });
  await waitFor(async id => {
    const { app } = await import('/console/routing/app.js');
    return (app.graph.edges.some(edge => edge.source === 'start' && edge.target === id) &&
      !app.issues.some(issue => issue.code === 'node_unreachable'));
}, condId, { timeout: 4000 });
  await saveNow();
  const treeId = await page.evaluate(async () => {
    const { app } = await import('/console/routing/app.js');
    return (app.treeId);
});
  const saved = await serverTree(treeId);
  const savedEdge = saved.root.edges.find(edge => edge.source === 'start' && edge.target === condId);
  assert.ok(savedEdge, 'the saved document lost the start → condition edge');
  assert.equal(savedEdge.source_port, 'out');
  assert.equal(savedEdge.target_port, 'in_1');
  assert.equal(savedEdge.condition, null);
  assert.equal(saved.root.nodes.some(node => node.id === condId), true,
    'the saved document lost the condition node');
  await ensureBaselineTree();
});

test('Task 10 · output dropped on blank opens quick-create; dropping on an illegal node only cancels', async () => {
  await openCanvas();
  const before = await appSnapshot();
  const point = await blankPoint();
  assert.ok(point);
  await dragPort('capability', 'prob.easy', point);
  await page.waitForFunction(() => !document.getElementById('cvQuick').hidden, null, { timeout: 3000 });
  assert.equal(await page.locator('#cvQuick [data-qkind="logic-and"]').count(), 1);
  await page.locator('#cvQuick [data-qkind="logic-and"]').click();
  let after = await appSnapshot();
  assert.equal(after.nodes.length, before.nodes.length + 1);
  assert.equal(after.edges.length, before.edges.length + 1);
  const node = after.nodes.find(item => !before.nodes.some(previous => previous.id === item.id));
  assert.ok(node && node.type === 'logic' && node.operator === 'and');
  const edge = after.edges.find(item => item.target === node.id);
  assert.ok(edge, 'quick-created node has no edge');
  assert.equal(edge.source, 'capability');
  assert.equal(edge.source_port, 'prob.easy');
  assert.equal(edge.target_port, 'in_1');
  assert.deepEqual(edge.condition, { op: 'gt', value: 0.5 });

  await openCanvas();
  const beforeCancel = await appSnapshot();
  const nodeBox = await page.locator('[data-node-id="and-power"]').boundingBox();
  await dragPort('capability', 'prob.easy', { x: nodeBox.x + nodeBox.width / 2, y: nodeBox.y + 12 });
  await expectNever(() => !document.getElementById('cvQuick').hidden,
    'quick-create opened for a drop on an illegal node');
  assert.equal(await page.locator('#cvQuick').isHidden(), true);
  const afterCancel = await appSnapshot();
  assert.equal(afterCancel.nodes.length, beforeCancel.nodes.length);
  assert.equal(afterCancel.edges.length, beforeCancel.edges.length);
});

test('7.4-10-delete-confirm-and-slot-reuse', async () => {
  await openCanvas();
  await clickNode('and-power');
  let selection = await page.evaluate(async () => {
    const { app, store } = await import('/console/routing/app.js');
    return (app.kit.getSelection());
});
  assert.deepEqual(selection, { kind: 'node', id: 'and-power' });
  await page.keyboard.press('Delete');
  await page.waitForFunction(() => !document.getElementById('cvDeleteModal').hidden, null, { timeout: 3000 });
  assert.equal(await page.locator('#cvDeleteBody li').count(), 3);
  const dialogText = await page.locator('#cvDeleteBody').innerText();
  assert.match(dialogText, /单选题/);
  assert.match(dialogText, /是否问题-1/);
  assert.match(dialogText, /模型目标-2/);
  await page.locator('[data-act="delete-confirm"]').click();
  await page.waitForFunction(() => !document.querySelector('[data-node-id="and-power"]'));
  let snapshot = await appSnapshot();
  assert.equal(snapshot.nodes.some(node => node.id === 'and-power'), false);
  assert.equal(snapshot.edges.filter(edge => edge.source === 'and-power' || edge.target === 'and-power').length, 0);

  await openCanvas();
  await clickNode('cond-text');
  await page.keyboard.press('Delete');
  await page.waitForFunction(() => !document.getElementById('cvDeleteModal').hidden, null, { timeout: 3000 });
  await page.locator('[data-act="delete-confirm"]').click();
  await page.waitForFunction(() => !document.querySelector('[data-node-id="cond-text"]'));
  snapshot = await appSnapshot();
  let orEdges = snapshot.edges.filter(edge => edge.target === 'or-ctx');
  assert.equal(orEdges.length, 1);
  assert.equal(orEdges[0].target_port, 'in_2');
  assert.equal(orEdges[0].source, 'cond-peak');

  await dragPort('cond-peak', 'out', { node: 'or-ctx', port: 'in_1' });
  snapshot = await appSnapshot();
  const reused = snapshot.edges.find(edge => edge.target === 'or-ctx' && edge.target_port === 'in_1');
  assert.ok(reused, 'new edge did not reuse the freed in_1 slot');
  assert.equal(reused.source, 'cond-peak');
  orEdges = snapshot.edges.filter(edge => edge.target === 'or-ctx');
  assert.equal(orEdges.length, 2);
  assert.ok(orEdges.some(edge => edge.target_port === 'in_2' && edge.source === 'cond-peak'), 'existing in_2 edge was renumbered');
});

test('Task 10 · auto layout is layout-only and a second run adds no history entry', async () => {
  await openCanvas();
  const before = await page.evaluate(async () => {
    const { app, store } = await import('/console/routing/app.js');
    return (Object.fromEntries(app.graph.nodes.map(node => [node.id, { x: node.position.x, y: node.position.y }])));
});
  const expected = await page.evaluate(async () => {
    const { app, store } = await import('/console/routing/app.js');
const RTGraph = await import('/console/routing/graph.js');
    return (RTGraph.layoutPositions('dag', app.graph));
});
  assert.equal(Object.keys(expected).length, Object.keys(before).length);

  await clickCanvasAction('cvAutoLayout');
  await waitFor(async positions => {
    const { app, store } = await import('/console/routing/app.js');

    const nodes = app.graph.nodes;
    return nodes.length === Object.keys(positions).length &&
      nodes.every(node => node.position.x === positions[node.id].x && node.position.y === positions[node.id].y);

}, expected, { timeout: 3000 });

  const laidOut = await page.evaluate(async () => {
    const { app, store } = await import('/console/routing/app.js');
    return (({
    positions: Object.fromEntries(app.graph.nodes.map(node => [node.id, { x: node.position.x, y: node.position.y }])),
    edges: app.graph.edges.map(edge => ({ source: edge.source, target: edge.target })),
    kind: app.kind(),
    lifecycle: {
      state: document.getElementById('cvLifecycle').dataset.state,
      visible: !!(document.getElementById('cvLifecycle').offsetWidth ||
        document.getElementById('cvLifecycle').offsetHeight ||
        document.getElementById('cvLifecycle').getClientRects().length)
    },
    history: { undo: store.canUndo, redo: store.canRedo }
}));
});
  const moved = Object.keys(laidOut.positions)
    .filter(id => laidOut.positions[id].x !== before[id].x || laidOut.positions[id].y !== before[id].y);
  assert.equal(moved.length, Object.keys(before).length, 'auto layout did not move every node');
  assert.equal(laidOut.kind, 'layout', 'auto layout must not dirty behavior');
  assert.deepEqual(laidOut.lifecycle, { state: 'unpublished', visible: true });
  assert.deepEqual(laidOut.history, { undo: true, redo: false });
  laidOut.edges.forEach(edge => {
    assert.ok(laidOut.positions[edge.target].x > laidOut.positions[edge.source].x,
      `${edge.source} -> ${edge.target} is not laid out left-to-right`);
});

  /* 第二次自动整理是 no-op：不得再入栈。若入了空历史，下面一次 undo 会退到同样的布局。 */
  await clickCanvasAction('cvAutoLayout');
  await clickCanvasAction('cvUndo');
  await waitFor(async positions => {
    const { app, store } = await import('/console/routing/app.js');

    const nodes = app.graph.nodes;
    return nodes.length === Object.keys(positions).length &&
      nodes.every(node => node.position.x === positions[node.id].x && node.position.y === positions[node.id].y);

}, before, { timeout: 3000 });
  const undone = await page.evaluate(async () => {
    const { app, store } = await import('/console/routing/app.js');
    return (({
    kind: app.kind(),
    state: document.getElementById('cvLifecycle').dataset.state,
    history: { undo: store.canUndo, redo: store.canRedo }
}));
});
  assert.equal(undone.kind, 'clean', 'undo after a no-op layout did not restore the saved positions');
  assert.equal(undone.state, 'running');
  assert.deepEqual(undone.history, { undo: false, redo: true });
});

test('Task 10 · edge delete confirm lists the edge, removes it and undo restores it', async () => {
  await openCanvas();
  const edgeId = 'e-selected-strong-strong';
  const before = await appSnapshot();
  assert.equal(before.edges.some(edge => edge.id === edgeId), true);
  await clickEdge(edgeId);
  assert.deepEqual(await page.evaluate(async () => {
    const { app, store } = await import('/console/routing/app.js');
    return (app.kit.getSelection());
}), { kind: 'edge', id: edgeId });
  await page.keyboard.press('Delete');
  await page.waitForFunction(() => !document.getElementById('cvDeleteModal').hidden, null, { timeout: 3000 });
  assert.equal(await page.locator('#cvDeleteBody li').count(), 1);
  const dialogText = await page.locator('#cvDeleteBody').innerText();
  assert.match(dialogText, /单选题/);
  assert.match(dialogText, /selected\.strong/);
  assert.match(dialogText, /模型目标-3/);
  assert.match(dialogText, /in_1/);

  await page.locator('[data-act="delete-confirm"]').click();
  await waitFor(async id => {
    const { app, store } = await import('/console/routing/app.js');
    return (!app.graph.edges.some(edge => edge.id === id));
}, edgeId);
  assert.equal(await page.locator(`#cvEdges path.rtc-edge[data-edge-id="${edgeId}"]`).count(), 0);
  const removed = await appSnapshot();
  assert.equal(removed.edges.length, before.edges.length - 1);
  assert.equal(removed.edges.some(edge => edge.id === edgeId), false);

  await clickCanvasAction('cvUndo');
  await waitFor(async id => {
    const { app, store } = await import('/console/routing/app.js');
    return (app.graph.edges.some(edge => edge.id === id));
}, edgeId);
  const restored = await appSnapshot();
  const edge = restored.edges.find(item => item.id === edgeId);
  assert.ok(edge, 'undo did not restore the deleted edge');
  assert.equal(edge.source, 'capability');
  assert.equal(edge.source_port, 'selected.strong');
  assert.equal(edge.target, 'strong-target');
  assert.equal(edge.target_port, 'in_1');
  assert.equal(edge.condition, null);
  assert.equal(restored.kind, 'clean');
});

test('Task 10 · Delete/Backspace do nothing while an input is focused', async () => {
  await openCanvas();
  const before = await appSnapshot();
  await clickNode('and-power');
  await page.locator('#cvTryInput').click();
  await page.keyboard.press('Backspace');
  await page.keyboard.press('Delete');
  await expectNever(() => !document.getElementById('cvDeleteModal').hidden,
    'Delete key opened the confirm modal while an input was focused');
  assert.equal(await page.locator('#cvDeleteModal').isHidden(), true);
  const after = await appSnapshot();
  assert.equal(after.nodes.length, before.nodes.length);
});

test('7.4-06-condition-edit-edge-context-dirty-undo', async () => {
  await openCanvas();
  const edgeId = 'e-cap-strong-and-power';
  await openEdgeConditionPop(edgeId);

  const operators = await page.evaluate(() => Array.from(
    document.querySelectorAll('#cvCondPop [data-cond-field="op"] option'))
    .map(option => [option.value, option.textContent.trim()]));
  assert.deepEqual(operators.map(item => item[0]), ['gt', 'gte', 'lt', 'lte', 'eq', 'neq'],
    'numeric operator dropdown does not expose the six canonical ops in order');
  assert.deepEqual(operators.map(item => item[1]), ['>', '≥', '<', '≤', '=', '≠']);
  assert.equal(await page.locator('#cvCondPop [data-cond-field="op"]').inputValue(), 'gt');
  assert.equal(await page.locator('#cvCondPop [data-cond-field="value"]').inputValue(), '0.65');
  await screenshot('condition-editing-1440.png');

  /* NaN / Infinity / empty / |v| > 1e9 must stay in the editor and write nothing. */
  const historyBefore = (await appSnapshot()).history;
  for (const raw of ['', '   ', 'NaN', 'Infinity', '1e10', '-1000000001', 'abc']) {
    await page.locator('#cvCondPop [data-cond-field="op"]').selectOption('gt');
    await page.locator('#cvCondPop [data-cond-field="value"]').fill(raw);
    await page.locator('#cvCondPop [data-act="cond-confirm"]').click();
    assert.equal(await page.locator('#cvCondPop').isHidden(), false, `bad threshold ${JSON.stringify(raw)} closed the editor`);
    const message = (await page.locator('#cvCondPop [data-cond-error]').textContent()).trim();
    assert.ok(message.length > 0, `bad threshold ${JSON.stringify(raw)} produced no inline error`);
    const current = (await edgeOf(edgeId)).condition;
    assert.deepEqual(current, { op: 'gt', value: 0.65 }, `bad threshold ${JSON.stringify(raw)} wrote the condition`);
    assert.deepEqual((await appSnapshot()).history, historyBefore, 'a rejected condition entered the history stack');
}

  /* Valid path through the line-context popup component. */
  await page.locator('#cvCondPop [data-cond-field="op"]').selectOption('lte');
  await page.locator('#cvCondPop [data-cond-field="value"]').fill('0.42');
  await page.locator('#cvCondPop [data-act="cond-confirm"]').click();
  await waitFor(async id => {
    const { app, store } = await import('/console/routing/app.js');

    const edge = app.graph.edges.find(item => item.id === id);
    return edge && edge.condition && edge.condition.op === 'lte' && edge.condition.value === 0.42;

}, edgeId);
  assert.equal(await page.locator('#cvCondPop').isHidden(), true);
  const chipText = (await page.locator(`#cvNodes [data-cond-edge="${edgeId}"]`).textContent()).trim();
  assert.equal(chipText, '≤ 0.42');
  let snapshot = await appSnapshot();
  assert.equal(snapshot.kind, 'behavior', 'condition confirm did not mark the draft behavior-dirty');
  assert.deepEqual(snapshot.history, { undo: true, redo: false });
  await clickCanvasAction('cvUndo');
  await waitEdgeCondition(edgeId, { op: 'gt', value: 0.65 });
  snapshot = await appSnapshot();
  assert.equal(snapshot.kind, 'clean');
  assert.deepEqual(snapshot.history, { undo: false, redo: true }, 'one confirm must be exactly one history entry');

  /* The inspector edge branch uses the exact same form contract and commit path. */
  await openCanvas();
  await clickEdge(edgeId);
  await waitInspectorBranch('edge', edgeId);
  assert.equal(await page.locator('#cvInspectorBody [data-ins-branch="edge"]').getAttribute('data-edge-type'), 'number');
  const typeLabel = await page.evaluate(async () => {
    const { setLang, t, tf } = await import('/console/i18n.js');

    const rows = Array.from(document.querySelectorAll('#cvInspectorBody .rtc-ins-row'));
    const row = rows.find(item => item.querySelector('span') &&
      item.querySelector('span').textContent.trim() === t('cv.ins.type'));
    return row && row.querySelector('b') ? row.querySelector('b').textContent.trim() : '';

});
  assert.equal(typeLabel, await page.evaluate(async () => {
    const { setLang, t, tf } = await import('/console/i18n.js');
    return (t('cv.ins.typeNumber'));
}),
    'edge inspector did not label the rendered edge type');

  /* Bad numbers must be rejected through the inspector entry too (same contract). */
  const inspectorHistoryBefore = (await appSnapshot()).history;
  await showInspectorTab('body');
  for (const raw of ['', '   ', 'NaN', 'Infinity', '1e10', '-1000000001', 'abc']) {
    await page.locator('#cvInspectorBody [data-cond-field="op"]').selectOption('gt');
    await page.locator('#cvInspectorBody [data-cond-field="value"]').fill(raw);
    await page.locator('#cvInspectorBody [data-act="ins-save-edge"]').click();
    const message = (await page.locator('#cvInspectorBody [data-ins-error]').textContent()).trim();
    const expected = await page.evaluate(async key => {
    const { setLang, t, tf } = await import('/console/i18n.js');
    return (t(key));
},
      raw.trim() === '' ? 'cv.cond.needValue' : 'cv.cond.badValue');
    assert.equal(message, expected, `inspector accepted/reworded bad threshold ${JSON.stringify(raw)}`);
    assert.deepEqual(await edgeOf(edgeId), {
      id: edgeId,
      source: 'capability',
      source_port: 'prob.strong',
      target: 'and-power',
      target_port: 'in_1',
      condition: { op: 'gt', value: 0.65 }
}, `inspector bad threshold ${JSON.stringify(raw)} wrote the condition`);
    assert.deepEqual((await appSnapshot()).history, inspectorHistoryBefore,
      'a rejected inspector condition entered the history stack');
}

  await page.locator('#cvInspectorBody [data-cond-field="op"]').selectOption('neq');
  await page.locator('#cvInspectorBody [data-cond-field="value"]').fill('0.7');
  await page.locator('#cvInspectorBody [data-act="ins-save-edge"]').click();
  await waitEdgeCondition(edgeId, { op: 'neq', value: 0.7 });
  assert.equal((await page.locator(`#cvNodes [data-cond-edge="${edgeId}"]`).textContent()).trim(), '≠ 0.7');
  snapshot = await appSnapshot();
  assert.equal(snapshot.kind, 'behavior');
  await clickCanvasAction('cvUndo');
  await waitEdgeCondition(edgeId, { op: 'gt', value: 0.65 });
  assert.deepEqual((await appSnapshot()).history, { undo: false, redo: true });
});

test('Task 11 · boolean condition editor and edge inspector share semantics', async () => {
  await openCanvas();
  const edgeId = 'e-selected-easy-light';
  /* 取反是「复选框 + 文字」一行：.field 的纵向布局与 input{width:100%} 会把它
     拉成上下两行、复选框横跨整个表单（2026-12-04 用户截图报告）。 */
  async function assertNegateInline(selector, where) {
    const row = await page.evaluate(sel => {
      const label = document.querySelector(sel);
      const box = label.querySelector('input');
      const text = label.querySelector('span');
      const a = box.getBoundingClientRect();
      const b = text.getBoundingClientRect();
      return {
        sameRow: Math.abs((a.top + a.height / 2) - (b.top + b.height / 2)) <= 2,
        inline: b.left >= a.right - 1,
        width: a.width
      };
    }, selector);
    assert.equal(row.sameRow, true, where + ' negate checkbox and its label are on different rows');
    assert.equal(row.inline, true, where + ' negate label is not placed after the checkbox');
    assert.ok(row.width < 30, where + ' negate checkbox is stretched to the form width');
  }

  await openEdgeConditionPop(edgeId);
  assert.equal(await page.locator('#cvCondPop [data-cond-field="bool"]').count(), 0);
  assert.equal(await page.locator('#cvCondPop [data-cond-field="negate"]').count(), 1);
  assert.equal(await page.locator('#cvCondPop [data-cond-field="negate"]').isChecked(), false);
  await assertNegateInline('#cvCondPop .rtc-cond-negate', 'edge popup');

  await page.locator('#cvCondPop [data-cond-field="negate"]').check();
  await page.locator('#cvCondPop [data-act="cond-cancel"]').click();
  assert.equal(await page.locator('#cvCondPop').isHidden(), true);
  assert.equal((await edgeOf(edgeId)).condition, null);
  assert.deepEqual((await appSnapshot()).history, { undo: false, redo: false });
  assert.equal((await appSnapshot()).kind, 'clean');

  await openEdgeConditionPop(edgeId);
  await page.locator('#cvCondPop [data-cond-field="negate"]').check();
  await page.keyboard.press('Escape');
  assert.equal(await page.locator('#cvCondPop').isHidden(), true);
  assert.equal((await edgeOf(edgeId)).condition, null);
  assert.equal((await appSnapshot()).kind, 'clean');

  await openEdgeConditionPop(edgeId);
  await page.locator('#cvCondPop [data-cond-field="negate"]').check();
  await page.locator('#cvCondPop [data-act="cond-confirm"]').click();
  await waitEdgeCondition(edgeId, { op: 'is', value: false });
  assert.equal(await page.evaluate(async id => {
    const { app, store } = await import('/console/routing/app.js');
const RTCondPop = await import('/console/routing/condpop.js');

    const edge = app.graph.edges.find(item => item.id === id);
    return RTCondPop.conditionText(edge);

}, edgeId), await page.evaluate(async () => {
    const { setLang, t, tf } = await import('/console/i18n.js');
    return (t('cv.cond.negated'));
}));

  await openEdgeConditionPop(edgeId);
  assert.equal(await page.locator('#cvCondPop [data-cond-field="negate"]').isChecked(), true);
  await page.locator('#cvCondPop [data-cond-field="negate"]').uncheck();
  await page.locator('#cvCondPop [data-act="cond-confirm"]').click();
  await waitEdgeCondition(edgeId, null);
  assert.equal(await page.evaluate(async id => {
    const { app, store } = await import('/console/routing/app.js');
const RTCondPop = await import('/console/routing/condpop.js');

    const edge = app.graph.edges.find(item => item.id === id);
    return RTCondPop.conditionText(edge);

}, edgeId), await page.evaluate(async () => {
    const { setLang, t, tf } = await import('/console/i18n.js');
    return (t('cv.cond.direct'));
}));

  await openCanvas();
  await clickEdge(edgeId);
  await waitInspectorBranch('edge', edgeId);
  assert.equal(await page.locator(
    '#cvInspectorBody [data-ins-branch="edge"]'
  ).getAttribute('data-edge-type'), 'boolean');
  await showInspectorTab('body');
  await assertNegateInline('#cvInspectorBody .rtc-cond-negate', 'edge inspector');
  await page.locator('#cvInspectorBody [data-cond-field="negate"]').check();
  await page.locator('#cvInspectorBody [data-act="ins-save-edge"]').click();
  await waitEdgeCondition(edgeId, { op: 'is', value: false });
  assert.equal((await appSnapshot()).kind, 'behavior');
  await clickCanvasAction('cvUndo');
  await waitEdgeCondition(edgeId, null);
  assert.deepEqual((await appSnapshot()).history, { undo: false, redo: true });

  const startEdge = (await appSnapshot()).edges.find(edge => edge.source === 'start');
  const startView = await page.evaluate(async id => {
    const { app, store } = await import('/console/routing/app.js');
const RTCondPop = await import('/console/routing/condpop.js');

    const edge = app.graph.edges.find(item => item.id === id);
    return {
      canEdit: RTCondPop.canEditCondition(edge),
      label: RTCondPop.conditionText(edge),
      opened: RTCondPop.open(id)
};

}, startEdge.id);
  assert.equal(startView.canEdit, false);
  assert.equal(startView.label, '', 'the start edge must not describe a condition');
  assert.equal(startView.opened, false);
});

test('Task 11 · validate-bar edge and graph issues locate and open the same condition editor / graph settings', async () => {
  await openCanvas();
  const edgeId = 'e-clarify-deep';
  await page.evaluate(async id => {
    const { app, store } = await import('/console/routing/app.js');

    app.change('behavior', tree => {
      tree.root.edges.find(edge => edge.id === id).condition = { op: 'bogus', value: 1 };
});

}, edgeId);
  await waitFor(async id => {
    const { app, store } = await import('/console/routing/app.js');
    return (app.issues.some(issue =>
    issue.edge_id === id && issue.code === 'numeric_edge_condition_invalid'));
}, edgeId);
  assert.equal((await issueCodes()).filter(code => code === 'numeric_edge_condition_invalid').length, 1);

  await openIssuesPanel();
  await page.locator('#cvIssues [data-issue-edge="e-clarify-deep"]').click();
  await waitCondPop(edgeId);
  assert.deepEqual(await page.evaluate(async () => {
    const { app, store } = await import('/console/routing/app.js');
    return (app.kit.getSelection());
}), { kind: 'edge', id: edgeId });
  await page.locator('#cvCondPop [data-cond-field="op"]').selectOption('gt');
  await page.locator('#cvCondPop [data-cond-field="value"]').fill('0.61');
  await page.locator('#cvCondPop [data-act="cond-confirm"]').click();
  await waitFor(async () => {
    const { app, store } = await import('/console/routing/app.js');
    return (!app.issues.some(issue => issue.code === 'numeric_edge_condition_invalid'));
});
  assert.equal(await page.locator('#cvCondPop').isHidden(), true);

  /* Graph-level issue opens graph settings and can be fixed there. */
  await page.evaluate(async () => {
    const { app, store } = await import('/console/routing/app.js');

    app.change('behavior', tree => { tree.root.error_fallback = null; });

});
  await waitFor(async () => {
    const { app, store } = await import('/console/routing/app.js');
    return (app.issues.some(issue => issue.code === 'fallback_missing'));
});
  await page.locator('#cvIssuesBtn').click();
  if (await page.locator('#cvIssues').isHidden()) await page.locator('#cvIssuesBtn').click();
  await page.locator('#cvIssues [data-issue-graph="1"]').first().click();
  assert.equal(await page.evaluate(() =>
    document.getElementById('cvInspector').classList.contains('is-focus')), true,
  'graph issue locate did not light up the inspector');
  assert.equal(await page.evaluate(() => {
    const style = getComputedStyle(document.getElementById('cvInspector'));
    return style.outlineStyle + ' ' + style.outlineWidth;
}), 'solid 2px', 'is-focus has no visible token-based focus ring');
  await waitInspectorBranch('graph', 'root');
  assert.deepEqual(await page.evaluate(async () => {
    const { app, store } = await import('/console/routing/app.js');
    return (app.kit.getSelection());
}), { kind: null, id: null });
  await showInspectorTab('body');
  await page.locator('#cvInspectorBody [data-field="fallback"]').selectOption('standard-target');
  await page.locator('#cvInspectorBody [data-act="ins-save-graph"]').click();
  await waitFor(async () => {
    const { app, store } = await import('/console/routing/app.js');
    return (!app.issues.some(issue => issue.code === 'fallback_missing'));
});
  assert.equal(await page.evaluate(async () => {
    const { app, store } = await import('/console/routing/app.js');
    return (app.graph.error_fallback);
}), 'standard-target');
  await clickCanvasAction('cvUndo');
  await waitFor(async () => {
    const { app, store } = await import('/console/routing/app.js');
    return (app.graph.error_fallback === null);
});
});

test('review-chinese-node-names', async () => {
  await openCanvas();
  const names = await page.evaluate(() => {
    const title = id => {
      const card = document.querySelector('#cvNodes [data-node-id="' + id + '"] .rtc-title');
      return card ? card.textContent.trim() : null;
};
    const firstSlot = document.querySelector('#cvNodes [data-node-id="capability"] .rtc-slot');
    return {
      capability: title('capability'),
      domain: title('domain'),
      clarify: title('clarify'),
      slotSource: firstSlot ? firstSlot.innerText : '',
      idTooltip: document.querySelector('#cvNodes [data-node-id="capability"] .rtc-title').getAttribute('title'),
};
});
  assert.equal(names.capability, '单选题', 'choice question card title is not Chinese');
  assert.equal(names.domain, '是否问题-1', 'first noul card title is not Chinese');
  assert.equal(names.clarify, '是否问题-2', 'second noul card title is not Chinese');
  assert.match(names.slotSource, /开始/, 'slot source label is not Chinese');
  assert.equal(names.idTooltip, 'capability', 'raw node id is not kept in the tooltip');

  await clickNode('capability');
  await page.waitForFunction(() =>
    document.getElementById('cvInspectorSub').textContent.trim() === '单选题');
});

test('option-delete-cascades-edges', async () => {
  await openCanvas();
  await clickNode('capability');
  await waitInspectorBranch('node', 'capability');
  await showInspectorTab('body');
  await page.locator('#cvInspectorBody [data-opt-row="strong"] [data-act="opt-delete"]').click();
  await page.waitForFunction(() => !document.getElementById('cvDeleteModal').hidden, null, { timeout: 3000 });
  assert.equal(await page.locator('#cvDeleteBody li').count(), 3);
  const dialog = await page.locator('#cvDeleteBody').innerText();
  assert.match(dialog, /selected\.strong/);
  assert.match(dialog, /prob\.strong/);
  assert.match(dialog, /模型目标-3/);
  assert.match(dialog, /与门-2/);
  await page.locator('[data-act="delete-confirm"]').click();
  await waitFor(async () => {
    const { app, store } = await import('/console/routing/app.js');
    return (!app.graph.nodes.find(node => node.id === 'capability')
    .options.some(option => option.key === 'strong'));
});
  assert.equal(await page.locator('#cvNodes [data-node-id="capability"] [data-optkey="strong"]').count(), 0);
  assert.deepEqual(await danglingEdgeIds(), []);
  assert.equal((await issueCodes()).includes('edge_port_missing'), false);
  assert.equal(await page.evaluate(async () => {
    const { app, store } = await import('/console/routing/app.js');
    return (app.graph.edges.some(edge =>
    edge.source === 'capability' && (edge.source_port === 'selected.strong' || edge.source_port === 'prob.strong')));
}), false);

  await clickCanvasAction('cvUndo');
  await waitFor(async () => {
    const { app, store } = await import('/console/routing/app.js');
    return (app.graph.nodes.find(node => node.id === 'capability')
    .options.some(option => option.key === 'strong'));
});
  const restored = await appSnapshot();
  const restoredEdges = restored.edges.filter(edge => edge.source === 'capability' &&
    (edge.source_port === 'selected.strong' || edge.source_port === 'prob.strong'));
  assert.equal(restoredEdges.length, 3, 'one undo did not restore all option edges');
  assert.equal(restoredEdges.find(edge => edge.source_port === 'prob.strong').condition.value, 0.65);
  assert.equal(restoredEdges.find(edge => edge.source_port === 'selected.strong').condition, null);
  assert.deepEqual(await danglingEdgeIds(), []);
  assert.equal(restored.kind, 'clean');
});

test('Task 12 · moving a node saves layout-only: revision unchanged, coordinates persist, lifecycle unpublished', async () => {
  const baseline = await ensureBaselineTree();
  await openCanvas();
  const moved = await dragNodeBy('start', 66, 38);
  const badge = await draftStatus();
  assert.equal(badge.visible, true);
  assert.equal(badge.kind, 'layout');
  assert.equal(badge.state, 'unpublished', 'a layout edit is still an unpublished change');
  assert.equal(badge.text, await page.evaluate(async () => {
    const { setLang, t, tf } = await import('/console/i18n.js');
    return (t('cv.status.unpublished'));
}));

  await saveNow();
  const saved = await page.evaluate(async () => {
    const { app, store } = await import('/console/routing/app.js');
    return (({
    kind: app.kind(),
    revision: app.tree.tree_revision,
    savedRevision: app.saved.tree_revision,
    state: document.getElementById('cvLifecycle').dataset.state
}));
});
  assert.equal(saved.kind, 'clean');
  assert.equal(saved.revision, baseline.tree_revision, 'layout-only save changed the local revision');
  assert.equal(saved.savedRevision, baseline.tree_revision);
  assert.equal(saved.state, 'running');

  const server = await serverTree(TREE_ID);
  assert.equal(server.tree_revision, baseline.tree_revision,
    'a position-only save changed the server tree_revision');
  /* 画布坐标在文档顶层 canvas（节点对象不再带 position）。 */
  const start = server.canvas.start;
  assert.ok(start, 'the saved document is missing canvas.start');
  assert.ok(Math.abs(start.x - moved.x) < 0.01, 'saved X coordinate differs from the draft');
  assert.ok(Math.abs(start.y - moved.y) < 0.01, 'saved Y coordinate differs from the draft');
});

test('Task 12 · save clears dirty while the undo history stays usable', async () => {
  await ensureBaselineTree();
  await openCanvas();
  await page.evaluate(async () => {
    const { app, store } = await import('/console/routing/app.js');
    return (app.kit.clearSelection());
});
  await waitInspectorBranch('graph', 'root');
  await showInspectorTab('body');
  await page.locator('#cvInspectorBody [data-field="name"]').fill('保存后仍可撤销');
  await page.locator('#cvInspectorBody [data-act="ins-save-graph"]').click();
  await waitFor(async () => {
    const { app, store } = await import('/console/routing/app.js');
    return (app.tree.name === '保存后仍可撤销' && app.kind() === 'display');
});
  const beforeSave = await draftStatus();
  assert.equal(beforeSave.visible, true);
  assert.equal(beforeSave.state, 'unpublished');
  assert.equal(beforeSave.text, await page.evaluate(async () => {
    const { setLang, t, tf } = await import('/console/i18n.js');
    return (t('cv.status.unpublished'));
}));

  await saveNow();
  const after = await page.evaluate(async () => {
    const { app, store } = await import('/console/routing/app.js');
    return (({
    kind: app.kind(),
    canUndo: store.canUndo,
    canRedo: store.canRedo,
    revision: app.tree.tree_revision,
    savedRevision: app.saved.tree_revision,
    state: document.getElementById('cvLifecycle').dataset.state
}));
});
  assert.equal(after.kind, 'clean');
  assert.equal(after.canUndo, true, 'save cleared the undo history');
  assert.equal(after.canRedo, false);
  assert.equal(after.state, 'running');
  assert.equal(after.revision, after.savedRevision);
  assert.equal((await serverTree(TREE_ID)).name, '保存后仍可撤销');

  await clickCanvasAction('cvUndo');
  await waitFor(async expected => {
    const { app, store } = await import('/console/routing/app.js');
    return (app.tree.name === expected);
}, BASELINE.name);
  const undone = await draftStatus();
  assert.equal(undone.kind, 'display', 'undoing a save did not mark the draft dirty again');
  assert.equal(undone.state, 'unpublished', 'undoing a save did not repaint the lifecycle badge');
});

test('shared graph · stale save keeps the local draft and reports a conflict', async () => {
  await ensureBaselineTree();
  await openCanvas();
  await clearToasts();
  const baseline = await serverTree(TREE_ID);
  let sentBase = '';
  const matcher = '**/admin/trees/' + TREE_ID;
  await page.route(matcher, async route => {
    if (route.request().method() === 'PUT') {
      sentBase = route.request().postDataJSON().base_document_sha256;
      await route.fulfill({
        status: 409,
        contentType: 'application/json',
        body: JSON.stringify({ detail: { code: 'graph_conflict', actual_document_sha256: 'f'.repeat(64) } }),
});
      return;
}
    await route.continue();
});
  try {
    expectHttpStatusError({ url: new RegExp('/admin/trees/' + TREE_ID + '$'), status: /409/ });
    await page.evaluate(async () => {
    const { app, store } = await import('/console/routing/app.js');
    return (app.change('display', tree => { tree.name = '保留这份本地草稿'; }));
});
    await clickCanvasAction('cvSave');
    await page.waitForFunction(() => document.getElementById('cvToast').textContent.includes('其他修改'));
    assert.match(await toastText(), /其他修改/);
    assert.equal(sentBase, baseline.document_sha256);
    assert.equal(await page.evaluate(async () => {
    const { app, store } = await import('/console/routing/app.js');
    return (app.tree.name);
}), '保留这份本地草稿');
    assert.notEqual(await page.evaluate(async () => {
    const { app, store } = await import('/console/routing/app.js');
    return (app.changeKind);
}), 'clean');
    assert.equal(await page.evaluate(async () => {
    const { app, store } = await import('/console/routing/app.js');
    return (app.saved.document_sha256);
}), baseline.document_sha256);
    assert.equal(expectedHttpStatusErrors.length, 0);
} finally {
    resetExpectedHttpStatusErrors();
    await page.unroute(matcher);
    await ensureBaselineTree();
}
});

test('Task 12 · unsaved switch-group asks one shared confirmation and beforeunload guards only dirty drafts', async () => {
  await ensureBaselineTree();
  const otherId = 'qa-switch-group';
  const existing = await api('GET', '/admin/trees');
  if (!existing.trees.some(tree => tree.id === otherId)) {
    await api('POST', '/admin/trees/' + TREE_ID + '/copy', { id: otherId, name: 'QA 切换组' });
}
  await openCanvas();
  /* clean 草稿不得 preventDefault；dirty 草稿必须 preventDefault（且只在 dirty 时）。 */
  let blocked = await beforeUnloadBlocked();
  assert.equal(blocked, false, 'a clean tree blocked beforeunload');

  await dragNodeBy('start', 40, 30);
  blocked = await beforeUnloadBlocked();
  assert.equal(blocked, true, 'a dirty draft did not prevent the beforeunload default');

  const select = page.locator('#cvTreeSelect');
  await select.selectOption(otherId);
  const dialog = await waitConfirmDialog();
  assert.ok(dialog.includes(await page.evaluate(async () => {
    const { setLang, t, tf } = await import('/console/i18n.js');
    return (t('cv.confirmSwitchTitle'));
})),
    'switch confirmation is not the shared dirty dialog');
  await page.locator('#cvConfirmBody [data-act="confirm-cancel"]').click();
  await page.waitForFunction(() => document.getElementById('cvConfirmModal').hidden);
  assert.equal(await page.evaluate(async () => {
    const { app, store } = await import('/console/routing/app.js');
    return (app.treeId);
}), TREE_ID);
  assert.equal(await select.inputValue(), TREE_ID);
  const switchedDirty = await draftStatus();
  assert.equal(switchedDirty.kind, 'layout');
  assert.equal(switchedDirty.state, 'unpublished');

  await select.selectOption(otherId);
  await waitConfirmDialog();
  await page.locator('#cvConfirmBody [data-act="confirm-discard"]').click();
  await waitFor(async id => {
    const { app, store } = await import('/console/routing/app.js');
    return (app.treeId === id && app.changeKind === 'clean');
},
    otherId, { timeout: 8000 });
  assert.equal(await page.evaluate(async () => {
    const { app, store } = await import('/console/routing/app.js');
    return (app.tree.name);
}), 'QA 切换组');
  blocked = await beforeUnloadBlocked();
  assert.equal(blocked, false, 'the clean switched tree still prevented beforeunload');
  await ensureBaselineTree();
});

test('minimal-new-group-template', async () => {
  await ensureBaselineTree();
  await openCanvas();
  await clickCanvasAction('cvNewTree');
  await waitFor(async () => {
    const { app, store } = await import('/console/routing/app.js');
    return (app.saved === null && app.kind() !== 'clean');
});
  const draft = await page.evaluate(async () => {
    const { app, store } = await import('/console/routing/app.js');
const RTGraph = await import('/console/routing/graph.js');
    return (({
    id: app.tree.id,
    treeId: app.treeId,
    kind: app.kind(),
    types: app.graph.nodes.map(node => node.type).sort(),
    edges: app.graph.edges.map(edge => [edge.source, edge.source_port, edge.target, edge.target_port]),
    fallback: app.graph.error_fallback,
    target: (app.graph.nodes.find(node => node.type === 'target') || {}).id,
    finite: app.graph.nodes.every(node =>
      RTGraph && node.position && Number.isFinite(node.position.x) && Number.isFinite(node.position.y))
}));
});
  assert.equal(draft.kind, 'behavior');
  assert.match(draft.id, /^[a-z0-9]{12}$/, 'new tree id is not the 12-char UUID slice');
  assert.deepEqual(draft.types, ['start', 'target']);
  assert.equal(draft.edges.length, 1);
  assert.deepEqual(draft.edges[0], ['start', 'out', draft.target, 'in_1']);
  assert.equal(draft.fallback, draft.target, 'fallback model does not point at the target');
  assert.equal(draft.finite, true, 'new tree nodes have no finite coordinates');

  const primaryUi = () => page.evaluate(async () => {
    const { t } = await import('/console/i18n.js');
    const badge = document.getElementById('cvLifecycle');
    return {
      label: document.getElementById('cvEnableLabel').textContent.trim(),
      saveLabel: document.querySelector('#cvSave span[data-i18n]').textContent.trim(),
      save: t('cv.save'),
      published: t('cv.published'),
      enable: t('cv.enable'),
      state: badge && badge.dataset.state,
      disabled: document.getElementById('cvEnable').disabled,
      saveDisabled: document.getElementById('cvSave').disabled,
      disableHidden: document.getElementById('cvDisable').hidden
    };
});
  let ui = await primaryUi();
  /* 核心版本操作只有两个：独立的保存按钮 + 只表达启用与否的主按钮。 */
  assert.equal(await page.locator('#cvSave').textContent(), ui.save,
    'the standalone save button must read Save');
  assert.equal(ui.saveLabel, ui.save);
  assert.equal(ui.saveDisabled, false, 'a new draft must be savable');
  assert.equal(ui.label, ui.enable, 'a new draft must offer enable, not save-and-enable');
  assert.equal(ui.disabled, false, 'a new draft must offer a clickable Enable');
  assert.equal(ui.state, 'draft', 'an unsaved draft must be projected as draft');
  assert.equal(ui.disableHidden, true, 'a disabled draft must not offer disable');

  /* 新建走 POST create：空草稿合法，首次保存即可落盘（停用态）。 */
  await saveNow();
  const saved = await page.evaluate(async () => {
    const { app, store } = await import('/console/routing/app.js');
    return (({
    id: app.treeId,
    savedId: app.saved.id,
    enabled: app.tree.enabled,
    kind: app.kind()
}));
});
  assert.equal(saved.id, draft.id);
  assert.equal(saved.savedId, draft.id);
  assert.equal(saved.enabled, false);
  assert.equal(saved.kind, 'clean');
  const server = await serverTree(draft.id);
  assert.equal(server.enabled, false);
  assert.equal(server.root.nodes.length, 2);
  assert.equal(server.root.edges.length, 1);

  ui = await primaryUi();
  assert.equal(ui.label, ui.enable, 'a saved clean disabled draft must offer enable');
  assert.equal(ui.state, 'disabled', 'a saved clean disabled draft must be projected as disabled');
  assert.equal(ui.disableHidden, true, 'a disabled draft must not offer disable');

  /* v6：启用图必须绑定主 KEY。QA 没有 token-factory，按主 KEY 选择器写回
     草稿的同一路径（app.change('root-token', …)）绑定一个测试主 KEY。 */
  await page.evaluate(async () => {
    const { app } = await import('/console/routing/app.js');
    app.change('root-token', tree => { tree.root_token_id = 7; });
  });
  /* 普通保存走完整画布校验（target 模型 + JEV 目录）：空草稿必须补齐才能 PUT。 */
  await injectBaselineModel();
  await saveNow();

  await clickCanvasAction('cvEnable');
  await waitFor(async () => {
    const { app, store } = await import('/console/routing/app.js');
    return (app.tree.enabled === true && app.changeKind === 'clean');
}, null, { timeout: 8000 });
  ui = await primaryUi();
  assert.equal(ui.label, ui.published, 'a clean enabled group must read as published');
  assert.equal(ui.state, 'running', 'an enabled clean group must be projected as running');
  assert.equal(ui.disabled, true, 'published is a state, not a repeatable action');
  assert.equal(ui.saveLabel, ui.save, 'the standalone save button keeps its label when enabled');
  assert.equal(ui.saveDisabled, false, 'a clean enabled group can still be saved');
  /* 多图生命周期（Task 8）：启用新图只追加一张启用图，原基线图继续启用并保持
     默认。草稿是 enabled && !default，绝非「启用即默认」——若把 enabled 当
     default，下一次普通保存会被 409 graph_conflict 拒绝。 */
  const enabled = await serverTree(draft.id);
  assert.equal(enabled.enabled, true);
  assert.equal(enabled.default, false, 'a later-enabled graph must not steal default');
  const list = await api('GET', '/admin/trees');
  assert.equal(list.trees.find(tree => tree.id === draft.id).enabled, true);
  const baseline = list.trees.find(tree => tree.id === TREE_ID);
  assert.equal(baseline.enabled, true, 'enabling a draft must not disable the baseline graph');
  assert.equal(baseline.default, true, 'the baseline graph must stay the default graph');
  const multi = await page.evaluate(async () => {
    const { app } = await import('/console/routing/app.js');
    return {
      enabled: !!(app.tree && app.tree.enabled),
      isDefault: !!(app.tree && app.tree.default),
      savedDefault: !!(app.saved && app.saved.default),
      savedHash: app.saved ? app.saved.document_sha256 : '',
      documentHash: app.tree ? app.tree.document_sha256 : ''
    };
  });
  assert.equal(multi.enabled, true);
  assert.equal(multi.isDefault, false, 'enabling a second graph must not mark it default');
  assert.equal(multi.savedDefault, false, 'the save baseline kept the wrong default flag');
  /* 生命周期写改了文档字节：保存基线必须从回包同步 hash，否则下一次保存 409。 */
  assert.equal(multi.savedHash, multi.documentHash,
    'the lifecycle response did not refresh the save baseline hash');
  assert.equal(multi.savedHash, enabled.document_sha256);
  assert.equal(await page.locator('#cvDefault').isVisible(), true,
    'a non-default enabled graph must offer "set as default"');
  assert.equal(await page.locator('#cvDefaultPill').isVisible(), false,
    'a non-default graph must not show the default pill');

  assert.equal(await page.locator('#cvDisable').isVisible(), true,
    'an enabled group must expose disable inline in the toolbar');
  await clickCanvasAction('cvDisable');
  await waitFor(async () => {
    const { app, store } = await import('/console/routing/app.js');
    return (app.tree.enabled === false && app.changeKind === 'clean');
}, null, { timeout: 8000 });
  ui = await primaryUi();
  assert.equal(ui.label, ui.enable, 'a clean disabled group must offer enable again');
  assert.equal(ui.state, 'disabled', 'disabling a clean saved group must project disabled');
  assert.equal(ui.disableHidden, true, 'a disabled group must hide the disable action');
  assert.equal((await serverTree(draft.id)).enabled, false, 'disable did not reach the server');
  assert.equal(await page.locator('#cvDefault').isVisible(), false,
    'a disabled group must not offer "set as default"');
  await ensureBaselineTree();
});

test('multi-graph lifecycle: default switch survives a save and disables into an empty route set', async () => {
  /* brief 的真实浏览器场景（Task 8）：多图同时启用、默认切换、切默认后立即保存
     不得 409 graph_conflict、停用非默认图成功、停用最后一张默认图后路由集为空。 */
  const MAIN = 'main';
  const FINANCE = 'finance';
  const listedTree = async id =>
    (await api('GET', '/admin/trees')).trees.find(tree => tree.id === id);
  try {
    await ensureBaselineTree();
    /* 从零启用图（合法空路由集）开始：先建两张关闭副本，再停用唯一启用图。
       这样第一张启用的图自动成为默认，正好复现 brief 的 main/finance 场景。 */
    const existing = (await api('GET', '/admin/trees')).trees;
    for (const [id, name] of [[MAIN, '主图'], [FINANCE, '财务图']]) {
      if (!existing.some(tree => tree.id === id)) {
        await api('POST', '/admin/trees/' + TREE_ID + '/copy', { id, name });
      }
    }
    /* 副本继承基线主 KEY 5：先换成互不相同的主 KEY，否则第二张图启用即冲突。 */
    await bindTreeRoot(MAIN, 5);
    await bindTreeRoot(FINANCE, 2);
    await api('POST', '/admin/trees/' + TREE_ID + '/disable');
    const emptyStart = await api('GET', '/admin/trees');
    assert.deepEqual(emptyStart.graph_status.enabled_tree_ids, [],
      'disabling the last enabled graph must publish an empty route set');
    assert.equal(emptyStart.graph_status.default_tree_id, null);

    await openCanvas();
    const select = page.locator('#cvTreeSelect');

    /* 1) 启用 main：空路由集里的第一张启用图自动成为默认图。 */
    await select.selectOption(MAIN);
    await waitFor(async id => {
      const { app } = await import('/console/routing/app.js');
      return (app.treeId === id && app.changeKind === 'clean');
}, MAIN, { timeout: 8000 });
    await clickCanvasAction('cvEnable');
    await waitFor(async () => {
      const { app } = await import('/console/routing/app.js');
      return (app.tree && app.tree.enabled === true && app.tree.default === true);
}, null, { timeout: 8000 });
    assert.equal((await listedTree(MAIN)).default, true,
      'the first enabled graph must become the default graph');

    /* 2) 启用 finance：两者都保持启用，main 仍是默认。 */
    await select.selectOption(FINANCE);
    await waitFor(async id => {
      const { app } = await import('/console/routing/app.js');
      return (app.treeId === id && app.changeKind === 'clean');
}, FINANCE, { timeout: 8000 });
    await clickCanvasAction('cvEnable');
    await waitFor(async () => {
      const { app } = await import('/console/routing/app.js');
      return (app.tree && app.tree.enabled === true && app.tree.default === false);
}, null, { timeout: 8000 });
    const multi = await page.evaluate(async () => {
      const { app } = await import('/console/routing/app.js');
      return {
        enabled: !!(app.tree && app.tree.enabled),
        isDefault: !!(app.tree && app.tree.default),
        savedDefault: !!(app.saved && app.saved.default)
      };
    });
    assert.equal(multi.enabled, true);
    assert.equal(multi.isDefault, false, 'enabling the second graph claimed default');
    assert.equal(multi.savedDefault, false, 'the save baseline claimed default for a non-default graph');
    const mainTree = await listedTree(MAIN);
    const financeTree = await listedTree(FINANCE);
    assert.equal(mainTree.enabled, true, 'enabling finance disabled the already-enabled main graph');
    assert.equal(mainTree.default, true, 'enabling finance stole default from main');
    assert.equal(financeTree.enabled, true);
    assert.equal(financeTree.default, false);
    assert.equal(await page.locator('#cvDefault').isVisible(), true,
      'a non-default enabled graph must offer "set as default"');
    assert.equal(await page.locator('#cvDefaultPill').isVisible(), false,
      'a non-default graph must not show the default pill');

    /* 3) 点击 finance 的「设为默认」：finance 默认、main 降级，但两者仍启用。 */
    const hashBeforeDefault = await page.evaluate(async () => {
      const { app } = await import('/console/routing/app.js');
      return app.saved.document_sha256;
    });
    await clearToasts();
    await clickCanvasAction('cvDefault');
    await waitFor(async () => {
      const { app } = await import('/console/routing/app.js');
      return (app.tree && app.tree.enabled === true && app.tree.default === true);
}, null, { timeout: 8000 });
    await waitToastIncludes(await page.evaluate(async () => {
      const { t } = await import('/console/i18n.js');
      return t('cv.toastDefault');
}));
    const switchedMain = await listedTree(MAIN);
    const switchedFinance = await listedTree(FINANCE);
    assert.equal(switchedFinance.default, true, 'the default switch did not reach the server');
    assert.equal(switchedFinance.enabled, true);
    assert.equal(switchedMain.default, false, 'the old default graph was not demoted');
    assert.equal(switchedMain.enabled, true, 'the old default graph must stay enabled');
    const multiAfterSwitch = await page.evaluate(async () => {
      const { app } = await import('/console/routing/app.js');
      const select = document.querySelector('#cvTreeSelect');
      const option = Array.from(select.options).find(item => item.value === select.value);
      const { t } = await import('/console/i18n.js');
      return {
        kind: app.kind(),
        isDefault: !!(app.tree && app.tree.default),
        savedDefault: !!(app.saved && app.saved.default),
        savedHash: app.saved.document_sha256,
        documentHash: app.tree.document_sha256,
        defaultMark: t('cv.treeDefault'),
        optionLabel: option ? option.textContent : ''
      };
    });
    assert.equal(multiAfterSwitch.kind, 'clean',
      'a lifecycle response must not dirty the draft');
    assert.equal(multiAfterSwitch.isDefault, true);
    assert.equal(multiAfterSwitch.savedDefault, true);
    /* default 切换会改写目标文档字节：保存基线必须从回包刷新 document_sha256。 */
    assert.notEqual(multiAfterSwitch.savedHash, hashBeforeDefault,
      'the default switch did not change the document hash');
    assert.equal(multiAfterSwitch.savedHash, multiAfterSwitch.documentHash,
      'the save baseline was not refreshed from the default response');
    assert.equal(multiAfterSwitch.savedHash, switchedFinance.document_sha256);
    assert.ok(multiAfterSwitch.optionLabel.includes(multiAfterSwitch.defaultMark),
      'the tree selector does not mark the new default graph');
    assert.equal(await page.locator('#cvDefault').isVisible(), false,
      'the default graph must hide "set as default"');
    assert.equal(await page.locator('#cvDefaultPill').isVisible(), true,
      'the default graph must show the default pill');

    /* 4) 立即再保存当前图：基线已刷新，不能出现 409 graph_conflict。 */
    await clearToasts();
    await saveNow();
    await waitToastIncludes(await page.evaluate(async () => {
      const { t } = await import('/console/i18n.js');
      return t('cv.toastSaved');
}));
    const savedAgain = await page.evaluate(async () => {
      const { app } = await import('/console/routing/app.js');
      const { t } = await import('/console/i18n.js');
      return { kind: app.kind(), hash: app.saved.document_sha256, conflict: t('cv.toastSaveConflict') };
    });
    assert.equal(savedAgain.kind, 'clean');
    assert.equal((await toastText()).includes(savedAgain.conflict), false,
      'the save right after a default switch was rejected with graph_conflict');
    assert.equal(savedAgain.hash, (await serverTree(FINANCE)).document_sha256,
      'the save baseline drifted from the server document');

    /* 5) 启动选择默认图：受控列表把非默认的 main 放在 finance 前面。 */
    const listRoute = async route => {
      const real = await api('GET', '/admin/trees');
      const main = real.trees.find(tree => tree.id === MAIN);
      const finance = real.trees.find(tree => tree.id === FINANCE);
      const others = real.trees.filter(tree => tree.id !== MAIN && tree.id !== FINANCE);
      await route.fulfill({
        status: 200,
        contentType: 'application/json',
        body: JSON.stringify({ ...real, trees: [main, finance, ...others] })
});
};
    await page.route(/\/admin\/trees$/, listRoute);
    try {
      await openCanvas();
    } finally {
      await page.unroute(/\/admin\/trees$/, listRoute);
    }
    assert.equal(await page.evaluate(async () => {
      const { app } = await import('/console/routing/app.js');
      return app.treeId;
}), FINANCE, 'boot must select the default graph, not the first enabled graph');

    /* 6) 停用非默认的 main 成功；再停用默认的 finance（最后一张启用图）→ 空路由集。 */
    await select.selectOption(MAIN);
    await waitFor(async id => {
      const { app } = await import('/console/routing/app.js');
      return (app.treeId === id && app.changeKind === 'clean' && app.tree.enabled === true);
}, MAIN, { timeout: 8000 });
    assert.equal(await page.locator('#cvDisable').isVisible(), true);
    await clickCanvasAction('cvDisable');
    await waitFor(async () => {
      const { app } = await import('/console/routing/app.js');
      return (app.tree && app.tree.enabled === false && app.tree.default === false);
}, null, { timeout: 8000 });
    assert.equal((await listedTree(MAIN)).enabled, false, 'disabling a non-default graph failed');
    assert.equal((await listedTree(FINANCE)).enabled, true,
      'disabling the non-default graph also disabled the default graph');
    assert.equal((await listedTree(FINANCE)).default, true);

    await select.selectOption(FINANCE);
    await waitFor(async id => {
      const { app } = await import('/console/routing/app.js');
      return (app.treeId === id && app.changeKind === 'clean' && app.tree.enabled === true);
}, FINANCE, { timeout: 8000 });
    await clickCanvasAction('cvDisable');
    await waitFor(async () => {
      const { app } = await import('/console/routing/app.js');
      return (app.tree && app.tree.enabled === false);
}, null, { timeout: 8000 });
    const empty = await api('GET', '/admin/trees');
    assert.ok(empty.trees.every(tree => tree.enabled === false),
      'disabling the last default graph left an enabled graph behind');
    assert.deepEqual(empty.graph_status.enabled_tree_ids, [],
      'the route set is not empty after disabling the last enabled graph');
    assert.equal(empty.graph_status.default_tree_id, null);
    const disabledUi = await page.evaluate(async () => {
      const { app } = await import('/console/routing/app.js');
      return {
        enabled: !!(app.tree && app.tree.enabled),
        isDefault: !!(app.tree && app.tree.default),
        state: document.getElementById('cvLifecycle').dataset.state,
        defaultHidden: document.getElementById('cvDefault').hidden,
        pillHidden: document.getElementById('cvDefaultPill').hidden
      };
    });
    assert.equal(disabledUi.enabled, false);
    assert.equal(disabledUi.isDefault, false);
    assert.equal(disabledUi.state, 'disabled');
    assert.equal(disabledUi.defaultHidden, true);
    assert.equal(disabledUi.pillHidden, true);
  } finally {
    await ensureBaselineTree();
  }
});
test('multi-graph lifecycle: disabling the default graph with other graphs enabled prompts for a default switch', async () => {
  /* Fix wave 1（设计 §6.2/§8）：默认图还有其它启用图时不能直接停用，必须先切默认图。
     两条路径都在真实浏览器里锁住：
     1) 前端拦截：页面列表已知两张图启用 → 点默认图的停用不发 /disable 请求，
        只弹本地化「先切换默认图」提示；
     2) 服务端竞态：页面加载后另一会话启用了第二张图（页面列表过期）→ 前端预检查
        放行 → 服务端 409 default_graph_required → 同一提示，绝不把结构化 detail
        当原始 JSON 显示；服务器状态与 snapshot_revision 均保持不变。 */
  const MAIN = 'main';
  const FINANCE = 'finance';
  const treesPayload = () => api('GET', '/admin/trees');
  const listedTree = async id => (await treesPayload()).trees.find(tree => tree.id === id);
  const publishedRevision = async () => (await treesPayload()).graph_status.snapshot_revision;
  try {
    await ensureBaselineTree();
    const existing = (await treesPayload()).trees;
    for (const [id, name] of [[MAIN, '主图'], [FINANCE, '财务图']]) {
      if (!existing.some(tree => tree.id === id)) {
        await api('POST', '/admin/trees/' + TREE_ID + '/copy', { id, name });
      }
    }
    /* 副本继承基线主 KEY 5：换成互不相同的主 KEY，两张图才能同时启用。 */
    await bindTreeRoot(MAIN, 5);
    await bindTreeRoot(FINANCE, 2);
    /* 清空路由集后先启用 main（第一张启用图自动成为默认），再启用 finance。 */
    await api('POST', '/admin/trees/' + TREE_ID + '/disable');
    await api('POST', '/admin/trees/' + MAIN + '/enable');
    await api('POST', '/admin/trees/' + FINANCE + '/enable');
    assert.equal((await listedTree(MAIN)).default, true);
    assert.equal((await listedTree(FINANCE)).enabled, true);

    await openCanvas();
    const blockedCopy = await page.evaluate(async () => {
      const { t } = await import('/console/i18n.js');
      return t('cv.toastDisableDefaultBlocked');
    });
    await waitFor(async id => {
      const { app } = await import('/console/routing/app.js');
      return (app.treeId === id && app.changeKind === 'clean' &&
        !!(app.tree && app.tree.enabled && app.tree.default));
    }, MAIN, { timeout: 8000 });
    assert.equal(await page.evaluate(async () => {
      const { app } = await import('/console/routing/app.js');
      return app.trees.filter(tree => tree.enabled).length;
    }), 2, 'the console must see both enabled graphs before the guard check');

    /* 1) 前端拦截：默认图 + 另一张启用图 → 不发写请求，只弹切换默认图提示。 */
    const writes = [];
    const onRequest = request => {
      if (request.method() === 'POST' &&
        new RegExp('/admin/trees/' + MAIN + '/(?:disable|default)$').test(request.url())) {
        writes.push(request.method() + ' ' + request.url());
      }
    };
    page.on('request', onRequest);
    let revisionBeforeGuard;
    try {
      revisionBeforeGuard = await publishedRevision();
      await clearToasts();
      await clickCanvasAction('cvDisable');
      await waitToastIncludes(blockedCopy);
    } finally {
      page.off('request', onRequest);
    }
    await page.waitForTimeout(120);
    assert.deepEqual(writes, [], 'the blocked disable still sent a write request');
    assert.equal(await toastText(), blockedCopy,
      'the blocked disable did not use the localized switch prompt');
    assert.equal((await toastText()).includes('default_graph_required'), false,
      'the raw backend JSON leaked into the toast');
    assert.equal(await publishedRevision(), revisionBeforeGuard,
      'the blocked disable changed the published route set');
    const mainAfterGuard = await listedTree(MAIN);
    assert.equal(mainAfterGuard.enabled, true, 'the blocked disable disabled the default graph');
    assert.equal(mainAfterGuard.default, true, 'the blocked disable dropped the default flag');
    const uiAfterGuard = await page.evaluate(async () => {
      const { app } = await import('/console/routing/app.js');
      return {
        enabled: !!(app.tree && app.tree.enabled),
        isDefault: !!(app.tree && app.tree.default),
        saving: !!app.saving,
        state: document.getElementById('cvLifecycle').dataset.state
      };
    });
    assert.equal(uiAfterGuard.enabled, true);
    assert.equal(uiAfterGuard.isDefault, true);
    assert.equal(uiAfterGuard.saving, false);
    assert.equal(uiAfterGuard.state, 'running');

    /* 2) 服务端竞态：页面加载时只有 main 启用，随后另一会话启用 finance。 */
    await api('POST', '/admin/trees/' + FINANCE + '/disable');
    await openCanvas();
    await waitFor(async id => {
      const { app } = await import('/console/routing/app.js');
      return (app.treeId === id && app.changeKind === 'clean');
    }, MAIN, { timeout: 8000 });
    assert.deepEqual(await page.evaluate(async () => {
      const { app } = await import('/console/routing/app.js');
      return app.trees.filter(tree => tree.enabled).map(tree => tree.id);
    }), [MAIN], 'the page must start from a one-enabled-graph view for the race');
    await api('POST', '/admin/trees/' + FINANCE + '/enable');
    const revisionBeforeRace = await publishedRevision();
    assert.equal((await listedTree(MAIN)).default, true,
      'the race setup must keep main as the default graph');
    expectHttpStatusError({ url: new RegExp('/admin/trees/' + MAIN + '/disable$'), status: /409/ });
    await clearToasts();
    await clickCanvasAction('cvDisable');
    await waitToastIncludes(blockedCopy);
    await page.waitForTimeout(300);
    assert.equal(expectedHttpStatusErrors.length, 0,
      'the 409 default_graph_required console error was not observed at the expected URL/status');
    assert.equal(await toastText(), blockedCopy,
      'the 409 rejection did not use the localized switch prompt');
    assert.equal((await toastText()).includes('default_graph_required'), false,
      'the structured 409 detail leaked into the toast as raw JSON');
    assert.equal(await publishedRevision(), revisionBeforeRace,
      'the rejected disable changed the published route set');
    const mainAfterRace = await listedTree(MAIN);
    assert.equal(mainAfterRace.enabled, true, 'the rejected disable disabled the default graph');
    assert.equal(mainAfterRace.default, true, 'the rejected disable dropped the default flag');
    assert.equal(await page.evaluate(async () => {
      const { app } = await import('/console/routing/app.js');
      return !!app.saving;
    }), false, 'a rejected disable left the console stuck in the saving state');
  } finally {
    resetExpectedHttpStatusErrors();
    await ensureBaselineTree();
  }
});
test('Task 2 fix · a saved disabled group with local edits reads disabled, not draft', async () => {
  /* 未启用优先：只要落过盘（store.saved），本地脏改动不再把生命周期降级成
     「草稿未保存」；脏状态由独立的保存按钮表达，主按钮只表达启用状态。 */
  try {
    await ensureBaselineTree();
    await openCanvas();
    await clickCanvasAction('cvDisable');
    await waitFor(async () => {
    const { app, store } = await import('/console/routing/app.js');
      return (app.tree.enabled === false && app.changeKind === 'clean');
}, null, { timeout: 8000 });
    const saved = await page.evaluate(async () => {
    const { app, store } = await import('/console/routing/app.js');
      return (app.saved ? { enabled: app.saved.enabled } : null);
});
    assert.equal(saved && saved.enabled, false,
      'disable must keep store.saved; the dirty-disabled regression needs that precondition');

    await dragNodeBy('start', 24, 14);
    await waitFor(async () => {
    const { app, store } = await import('/console/routing/app.js');
      return (app.changeKind !== 'clean');
});

    const state = await page.locator('#cvLifecycle').getAttribute('data-state');
    const label = (await page.locator('#cvLifecycleLabel').textContent()).trim();
    assert.equal(state, 'disabled',
      `a saved disabled group with local edits must read disabled, got ${state} / ${label}`);
    assert.equal(label, await page.evaluate(async () => {
    const { t } = await import('/console/i18n.js');
      return (t('cv.status.disabled'));
}), 'a saved disabled group must use the disabled label even while dirty');
    assert.equal((await page.locator('#cvEnableLabel').textContent()).trim(),
      await page.evaluate(async () => {
    const { t } = await import('/console/i18n.js');
        return (t('cv.enable'));
}), 'a dirty disabled group must offer enable, not save-and-enable');
    assert.equal(await page.locator('#cvEnable').isDisabled(), false,
      'a dirty disabled group still needs a clickable Enable');
    assert.equal((await page.locator('#cvSave span[data-i18n]').textContent()).trim(),
      await page.evaluate(async () => {
    const { t } = await import('/console/i18n.js');
        return (t('cv.save'));
}), 'the standalone save button must keep the Save label while dirty');
} finally {
    await ensureBaselineTree();
}
});

test('Task 2 fix · language switch repaints the JS-owned lifecycle and primary labels', async () => {
  /* #cvEnableLabel 不再带 data-i18n：setLang 只能靠 onLangChange 重绘，
     这里保证切语言后标签仍与当前生命周期一致，而不是残留旧语言。
     期望 key 从 #cvLifecycle 的 data-state（以及主按钮当前 zh 文案）推导，
     基线 fixture 换状态时不会退化成一条误导的「语言切换没有重绘」失败。 */
  try {
    await ensureBaselineTree();
    await openCanvas();
    /* 先固定 zh，再从 #cvLifecycle 的 data-state 推导期望：
       启用两态（running / unpublished）的主按钮只表达「已启用」→ cv.published；
       未启用（disabled）与从未保存（draft）一律是「启用」→ cv.enable。
       主按钮不再兼任保存，所以 state 足以唯一确定文案。 */
    const base = await page.evaluate(async () => {
      const { setLang, t } = await import('/console/i18n.js');
      setLang('zh');
      const state = document.getElementById('cvLifecycle').dataset.state;
      const lifecycleKey = 'cv.status.' + state;
      const primary = document.getElementById('cvEnableLabel').textContent.trim();
      const candidates = ['cv.published', 'cv.enable'];
      const primaryFromState = {
        running: 'cv.published',
        unpublished: 'cv.published',
        draft: 'cv.enable',
        disabled: 'cv.enable'
      }[state] || null;
      return {
        state,
        lifecycleKey,
        lifecycle: document.getElementById('cvLifecycleLabel').textContent.trim(),
        lifecycleText: t(lifecycleKey),
        primary,
        primaryFromState,
        primaryKey: candidates.find(key => t(key) === primary) || null
      };
    });
    assert.equal(base.lifecycle, base.lifecycleText,
      `the lifecycle label does not match its own data-state (${base.state}) in zh`);
    assert.ok(base.primaryKey,
      `the primary label (${base.primary}) does not match any known key`);
    if (base.primaryFromState) {
      assert.equal(base.primaryKey, base.primaryFromState,
        `the ${base.state} state must offer ${base.primaryFromState}, got ${base.primaryKey}`);
    }

    const labels = () => page.evaluate(async ([lifecycleKey, primaryKey]) => {
      const { t } = await import('/console/i18n.js');
      return {
        lifecycle: document.getElementById('cvLifecycleLabel').textContent.trim(),
        primary: document.getElementById('cvEnableLabel').textContent.trim(),
        expectedLifecycle: t(lifecycleKey),
        expectedPrimary: t(primaryKey)
      };
    }, [base.lifecycleKey, base.primaryKey]);

    await page.evaluate(async () => {
      const { setLang } = await import('/console/i18n.js');
      setLang('en');
    });
    let ui = await labels();
    assert.equal(ui.lifecycle, ui.expectedLifecycle,
      'language switch did not repaint the lifecycle label');
    assert.equal(ui.primary, ui.expectedPrimary,
      'language switch did not repaint the JS-owned primary label');

    await page.evaluate(async () => {
      const { setLang } = await import('/console/i18n.js');
      setLang('zh');
    });
    ui = await labels();
    assert.equal(ui.lifecycle, ui.expectedLifecycle,
      'switching back to zh did not repaint the lifecycle label');
    assert.equal(ui.primary, ui.expectedPrimary,
      'switching back to zh did not repaint the JS-owned primary label');
  } finally {
    await page.evaluate(async () => {
      const { setLang } = await import('/console/i18n.js');
      setLang('zh');
    });
  }
});

test('Task 2 fix · an English session never paints the primary label in Chinese', async () => {
  /* 首屏主按钮不再有中文静态种子：app.js 在模块加载时同步 paintLifecycle()。
     从 document-start 起记录 #cvEnableLabel 的每一个非空值，证明 en 会话
     哪怕一帧都不会出现中文，且 pre-boot 值（store.tree 仍是 null = 未启用）
     本身已是英文 cv.enable。 */
  try {
    await ensureBaselineTree();
    /* 首条用例单跑时页面还是 about:blank，写不了 session/localStorage；
       先落到同源页面，再设置 en 预设并武装探针（真正的带探针加载在 openCanvas）。 */
    await page.goto(routerBase + '/console/routing.html');
    await page.addInitScript(() => {
      let armed = false;
      try { armed = sessionStorage.getItem('qa-cv-en-probe') === '1'; } catch (error) { armed = false; }
      if (!armed) return;
      window.__cvEnableLabelSeen = [];
      const record = () => {
        const el = document.getElementById('cvEnableLabel');
        if (!el) return;
        const seen = window.__cvEnableLabelSeen;
        const text = el.textContent.trim();
        if (seen[seen.length - 1] !== text) seen.push(text);
      };
      new MutationObserver(record).observe(document, { childList: true, subtree: true, characterData: true });
      document.addEventListener('DOMContentLoaded', record);
    });
    /* 语言在 i18n 模块求值前就落到 localStorage；init script 只在本用例武装。 */
    await page.evaluate(() => {
      sessionStorage.setItem('qa-cv-en-probe', '1');
      localStorage.setItem('router_lang', 'en');
    });
    await openCanvas();
    const observed = await page.evaluate(async () => {
      const { t } = await import('/console/i18n.js');
      return {
        lang: document.documentElement.lang,
        enable: t('cv.enable'),
        seen: (window.__cvEnableLabelSeen || []).slice()
      };
    });
    assert.equal(observed.lang, 'en', 'the en preset did not reach the page');
    assert.notEqual(observed.enable, 'cv.enable', 'missing en translation for cv.enable');
    const seen = observed.seen.filter(Boolean);
    assert.ok(seen.length > 0, 'the probe never observed a non-empty primary label');
    seen.forEach(text => assert.doesNotMatch(text, /[\u4e00-\u9fff]/,
      'an English session rendered a Chinese primary label: ' + text));
    assert.equal(seen[0], observed.enable,
      'the pre-boot primary label is not the localized cv.enable');
  } finally {
    await page.evaluate(async () => {
      const { setLang } = await import('/console/i18n.js');
      setLang('zh');
      sessionStorage.removeItem('qa-cv-en-probe');
    });
  }
});

test('7.4-13-save-enable-unsaved-badge', async () => {
  await ensureBaselineTree();
  await openCanvas();
  /* 未保存提示：布局改动仍是未发布修改；保存后生命周期回到运行中。 */
  await dragNodeBy('start', 26, 16);
  let badge = await draftStatus();
  assert.equal(badge.visible, true, 'a dirty draft did not show the lifecycle badge');
  assert.equal(badge.kind, 'layout');
  assert.equal(badge.state, 'unpublished');
  assert.equal(badge.text, await page.evaluate(async () => {
    const { setLang, t, tf } = await import('/console/i18n.js');
    return (t('cv.status.unpublished'));
}));
  assert.equal((await page.locator('#cvEnableLabel').textContent()).trim(),
    await page.evaluate(async () => {
    const { setLang, t, tf } = await import('/console/i18n.js');
    return (t('cv.published'));
}), 'an enabled dirty group must keep the primary on the Enabled state');
  assert.equal(await page.locator('#cvEnable').isDisabled(), true,
    'an enabled graph cannot be enabled again from the primary');
  assert.equal((await page.locator('#cvSave span[data-i18n]').textContent()).trim(),
    await page.evaluate(async () => {
    const { setLang, t, tf } = await import('/console/i18n.js');
    return (t('cv.save'));
}), 'the standalone save button owns the save action');
  /* 保存只由独立按钮触发：主按钮在启用状态是禁用的。 */
  await page.locator('#cvSave').click();
  await waitFor(async () => {
    const { app } = await import('/console/routing/app.js');
    return (app.changeKind === 'clean');
});
  badge = await draftStatus();
  assert.equal(await page.locator('#cvLifecycle').getAttribute('data-state'), 'running',
    'the standalone save did not return the lifecycle to running');
  assert.equal(await page.evaluate(async () => {
    const { app, store } = await import('/console/routing/app.js');
    return (app.kind());
}), 'clean');
  const requests = [];
  const onRequest = request => {
    const url = new URL(request.url());
    if (request.method() === 'POST' && url.pathname === '/admin/trees') requests.push('create');
    if (request.method() === 'POST' && /\/admin\/trees\/[^/]+\/enable$/.test(url.pathname)) requests.push('enable');
};
  page.on('request', onRequest);
  try {
    await clickCanvasAction('cvNewTree');
    await waitFor(async () => {
    const { app, store } = await import('/console/routing/app.js');
    return (app.saved === null);
});
    await bindDraftRoot(8);
    /* 空草稿保存/启用都要求 target 有模型：先注入基线模型再启用。 */
    await injectBaselineModel();
    await clickCanvasAction('cvEnable');
    await waitFor(async () => {
    const { app, store } = await import('/console/routing/app.js');
    return (app.tree.enabled === true && app.changeKind === 'clean');
},
      null, { timeout: 10000 });
    assert.deepEqual(requests, ['create', 'enable'], 'enable did not auto-save the dirty new tree first');
    assert.equal((await draftStatus()).state, 'running');
    const server = await serverTree(await page.evaluate(async () => {
    const { app, store } = await import('/console/routing/app.js');
    return (app.treeId);
}));
    assert.equal(server.enabled, true);
} finally {
    page.off('request', onRequest);
    await ensureBaselineTree();
}
});

test('Task 12 · an enabled dirty draft saves via the standalone button and never re-enables', async () => {
  await ensureBaselineTree();
  await openCanvas();
  await dragNodeBy('start', 30, 20);
  /* 已启用图的主按钮只表达「已启用」且禁用；脏改动只由独立保存按钮落盘，
     点击主按钮既不会再发 /enable，也不该是保存的入口。 */
  const primary = await page.evaluate(async () => {
    const { t } = await import('/console/i18n.js');
    return {
      label: document.getElementById('cvEnableLabel').textContent.trim(),
      expected: t('cv.published'),
      disabled: document.getElementById('cvEnable').disabled,
      saveLabel: document.querySelector('#cvSave span[data-i18n]').textContent.trim(),
      expectedSave: t('cv.save')
    };
});
  assert.equal(primary.label, primary.expected,
    'an enabled dirty group must read Enabled on the primary');
  assert.equal(primary.disabled, true,
    'an enabled graph must not offer enable again');
  assert.equal(primary.saveLabel, primary.expectedSave,
    'the standalone save button must own the save action');
  const requests = [];
  const onRequest = request => {
    const url = new URL(request.url());
    if (request.method() === 'PUT' && url.pathname === '/admin/trees/' + TREE_ID) requests.push('save');
    if (request.method() === 'POST' && /\/admin\/trees\/[^/]+\/enable$/.test(url.pathname)) requests.push('enable');
};
  page.on('request', onRequest);
  try {
    await clickCanvasAction('cvSave');
    await waitFor(async () => {
    const { app, store } = await import('/console/routing/app.js');
    return (app.changeKind === 'clean');
});
    await waitToastIncludes(await page.evaluate(async () => {
    const { setLang, t, tf } = await import('/console/i18n.js');
    return (t('cv.toastSaved'));
}));
    await page.waitForTimeout(250);
    assert.deepEqual(requests, ['save'],
      'saving an enabled draft re-enabled the tree instead of only saving it');
    assert.equal((await draftStatus()).state, 'running');
    assert.equal((await serverTree(TREE_ID)).enabled, true);
} finally {
    page.off('request', onRequest);
    await ensureBaselineTree();
}
});

test('Task 12 · a boot fallback draft saves as a new UUID-slice tree, not "local"', async () => {
  const emptyTreeList = async route => {
    if (route.request().method() !== 'GET') { await route.continue(); return; }
    await route.fulfill({
      status: 200,
      contentType: 'application/json',
      body: JSON.stringify({ trees: [], snapshot_revision: '' })
});
};
  const treeListRoute = url => url.pathname === '/admin/trees';
  await page.route(treeListRoute, emptyTreeList);
  try {
    await openCanvas();
    const draft = await page.evaluate(async () => {
    const { app, store } = await import('/console/routing/app.js');
    return (({
      treeId: app.treeId,
      tree: app.tree.id,
      saved: app.saved,
      kind: app.kind(),
      nodes: app.graph.nodes.length,
      runtime: app.tree.runtime
}));
});
    assert.equal(draft.saved, null);
    assert.equal(draft.treeId, draft.tree, 'boot fallback envelope id differs from the draft tree id');
    assert.match(draft.treeId, /^[0-9a-f]{12}$/, 'boot fallback id is not a frontend UUID slice: ' + draft.treeId);
    assert.notEqual(draft.treeId, 'local');
    assert.equal(draft.nodes, 2);
    assert.equal(draft.kind, 'behavior');
    /* 严格自包含 + 空草稿契约（spec §6.2）：boot 兜底草稿不再从目录物化模型，
       而是空草稿（models=[]、空 providers、jev:null），四字段仍然齐全。 */
    assert.deepEqual(Object.keys(draft.runtime).sort(),
      ['backends', 'jev', 'jev_window', 'time_periods']);
    assert.deepEqual(draft.runtime.backends.models, [],
      'the blank fallback draft must not carry model entries');
    assert.deepEqual(draft.runtime.backends.providers, [],
      'the blank fallback draft must not carry provider entries');
    assert.equal(draft.runtime.jev, null, 'the blank fallback draft must not bind a JEV service');
    const draftTargets = await page.evaluate(async () => {
      const { app } = await import('/console/routing/app.js');
      return app.graph.nodes.filter(node => node.type === 'target').map(node => node.models || []);
    });
    draftTargets.forEach(models => assert.deepEqual(models, [],
      'a blank fallback draft target must not list models'));

    const posted = page.waitForRequest(request =>
      request.method() === 'POST' && new URL(request.url()).pathname === '/admin/trees');
    await clickCanvasAction('cvSave');
    const request = await posted;
    const payload = request.postDataJSON();
    assert.match(payload.id, /^[0-9a-f]{12}$/, 'POST /admin/trees did not use the UUID-slice id');
    assert.equal(payload.id, draft.treeId);
    /* 保存无条件携带四字段完整快照：绝不发送 runtime:null，也不省略运行字段。 */
    assert.equal(Object.prototype.hasOwnProperty.call(payload, 'runtime'), false,
      'save payload sent the removed runtime control field');
    ['backends', 'jev', 'jev_window', 'time_periods'].forEach(field => {
      assert.equal(Object.prototype.hasOwnProperty.call(payload, field), true,
        'a strict draft save dropped the ' + field + ' runtime field');
});
    assert.deepEqual(payload.backends, draft.runtime.backends);
    assert.deepEqual(payload.jev_window, draft.runtime.jev_window);
    await waitFor(async id => {
    const { app, store } = await import('/console/routing/app.js');
    return (app.changeKind === 'clean' && app.treeId === id);
},
      draft.treeId, { timeout: 8000 });
    const listed = (await api('GET', '/admin/trees')).trees.find(tree => tree.id === draft.treeId);
    assert.ok(listed, 'boot fallback save did not create a tree with the draft id');
    assert.equal(listed.enabled, false);
    /* 保存回包的快照同步进草稿与基线：刚保存就必须 clean。 */
    const saved = await page.evaluate(async () => {
      const { app } = await import('/console/routing/app.js');
      return (({ kind: app.kind(), runtime: app.tree.runtime, savedRuntime: app.saved.jev_window }));
});
    assert.equal(saved.kind, 'clean', 'the saved snapshot was not synced into the draft');
    assert.deepEqual(saved.runtime.backends, draft.runtime.backends);
    assert.deepEqual(saved.savedRuntime, draft.runtime.jev_window);
} finally {
    await page.unroute(treeListRoute, emptyTreeList);
    await ensureBaselineTree();
}
});

test('Task 12 · export downloads the complete v7 envelope including timezone and sticky', async () => {
  const baseline = await ensureBaselineTree();
  await openCanvas();
  const download = await exportViaUi();
  assert.equal(download.name, TREE_ID + '.sr-routing-graph-v7.json');
  const parsed = JSON.parse(download.text);
  assert.equal(parsed.kind, 'sr-routing-graph');
  assert.equal(parsed.version, 7);
  assert.equal(parsed.root_token_id, 5);
  /* 生命周期随服务端：基线组是启用图，导出必须保留 enabled/default=true。 */
  assert.equal(parsed.enabled, baseline.enabled === true);
  assert.equal(parsed.default, baseline.default === true);
  assert.equal(parsed.default, parsed.enabled);
  assert.equal(parsed.name, baseline.name);
  assert.equal(parsed.timezone, BASELINE.timezone);
  assert.deepEqual(parsed.sticky, BASELINE.sticky);
  assert.equal(parsed.root.nodes.length, EXAMPLE_NODES);
  assert.equal(parsed.root.edges.length, EXAMPLE_EDGES);
  assert.equal(parsed.root.otherwise_target, undefined);
  assert.equal(parsed.root.error_fallback, EXAMPLE_TARGETS.fallback);
  /* 自包含文档：导出的 v7 文件必须带四运行字段（与保存 payload 同一形状），
     且服务端密钥/密钥状态不得出现在文件里。 */
  ['backends', 'jev', 'jev_window', 'time_periods'].forEach(field => {
    assert.ok(Object.prototype.hasOwnProperty.call(parsed, field),
      'exported document is missing the ' + field + ' runtime field');
});
  assert.equal(parsed.backends.providers.length >= 1, true, 'exported runtime has no providers');
  assert.equal(parsed.time_periods.map(period => period.name).join(','), 'peak,normal,offpeak');
  assert.equal(JSON.stringify(parsed).includes('"api_key"'), false,
    'exported document leaked a server-side api_key field');
  assert.equal(JSON.stringify(parsed).includes('"key_present"'), false,
    'exported document leaked a server-side key_present field');
  const exported = await draftStatus();
  assert.equal(exported.kind, 'clean', 'export mutated the draft');
  assert.equal(exported.state, 'running', 'export left the lifecycle badge dirty');
});

test('envelope-roundtrip-preserves-revision', async () => {
  const baseline = await ensureBaselineTree();
  await openCanvas();
  const source = await exportViaUi();
  /* 源文档的 canonical 必须走 parseImport 的整树投影：手工拼 {name,...,root}
     会丢掉四运行字段，导入后的整树 canonical 就永远不相等。 */
  const sourceCanonical = await page.evaluate(async text => {
    const RTDocument = await import('/console/routing/document.js');

    const parsed = RTDocument.parseImport(text);
    return parsed.ok ? RTDocument.behaviorCanonical(parsed.tree) : null;

}, source.text);
  assert.ok(sourceCanonical, 'the exported document no longer parses as a self-contained v7 document');
  const parsedSource = JSON.parse(source.text);

  await clickCanvasAction('cvNewTree');
  await waitFor(async () => {
    const { app, store } = await import('/console/routing/app.js');
    return (app.saved === null && app.graph.nodes.length === 2);
});
  const newDraft = await page.evaluate(async () => {
    const { app, store } = await import('/console/routing/app.js');
    return ({ id: app.treeId, runtime: app.tree.runtime });
});
  const newId = newDraft.id;
  /* 严格契约：新建草稿自带完整四字段快照（撤销导入后回到这份快照，而不是 null）。 */
  assert.deepEqual(Object.keys(newDraft.runtime).sort(),
    ['backends', 'jev', 'jev_window', 'time_periods']);
  await setImportPayload(source.text);
  await waitFor(async expected => {
    const { app, store } = await import('/console/routing/app.js');
    return (app.graph.nodes.length === expected.nodes && app.graph.edges.length === expected.edges);
},
  { nodes: EXAMPLE_NODES, edges: EXAMPLE_EDGES }, { timeout: 8000 });
  const imported = await page.evaluate(async () => {
    const { app, store } = await import('/console/routing/app.js');
const RTDocument = await import('/console/routing/document.js');
    return (({
    id: app.treeId,
    treeId: app.tree.id,
    name: app.tree.name,
    timezone: app.tree.timezone,
    sticky: app.tree.sticky,
    runtime: app.tree.runtime,
    kind: app.kind(),
    canonical: RTDocument.behaviorCanonical(app.tree),
    canUndo: store.canUndo
}));
});
  assert.equal(imported.id, newId, 'import replaced the target group id');
  assert.equal(imported.treeId, newId);
  assert.equal(imported.name, JSON.parse(source.text).name);
  assert.equal(imported.timezone, BASELINE.timezone);
  assert.deepEqual(imported.sticky, BASELINE.sticky);
  assert.ok(imported.runtime, 'import did not restore the self-contained runtime');
  assert.deepEqual(imported.runtime.time_periods.map(period => period.name), ['peak', 'normal', 'offpeak']);
  assert.equal(imported.canonical, sourceCanonical, 'import round-trip changed the behavior canonical');
  assert.equal(imported.kind, 'behavior');
  assert.equal(imported.canUndo, true);

  /* 保存回服务端：行为 canonical 相同 ⇒ 服务端 tree_revision 必须与导出源一致。 */
  await saveNow();
  const roundTripped = await serverTree(newId);
  assert.equal(roundTripped.tree_revision, baseline.tree_revision,
    'export → import → save changed the behavior revision');
  assert.equal(roundTripped.root.nodes.length, EXAMPLE_NODES);
  assert.equal(roundTripped.root.edges.length, EXAMPLE_EDGES);
  /* 导入文档自带的 runtime 必须原样进保存 payload/服务端文档，不能退回活动树的配置。 */
  assert.deepEqual(roundTripped.time_periods.map(period => period.name), ['peak', 'normal', 'offpeak']);
  assert.deepEqual(roundTripped.backends.providers.map(provider => [provider.name, provider.base_url]),
    parsedSource.backends.providers.map(provider => [provider.name, provider.base_url]));
  assert.equal(Object.prototype.hasOwnProperty.call(roundTripped, 'jev'), true);

  await clickCanvasAction('cvUndo');
  await waitFor(async () => {
    const { app, store } = await import('/console/routing/app.js');
    return (app.graph.nodes.length === 2);
});
  const undone = await page.evaluate(async () => {
    const { app, store } = await import('/console/routing/app.js');
    return { edges: app.graph.edges.length, runtime: app.tree.runtime };
});
  assert.equal(undone.edges, 1, 'one undo did not restore the pre-import draft');
  assert.deepEqual(undone.runtime, newDraft.runtime,
    'undo did not restore the pre-import draft runtime snapshot');
});

test('Task C2 · save carries the runtime and the saved response becomes the draft baseline', async () => {
  const baseline = await ensureBaselineTree();
  await openCanvas();
  const draftRuntime = await page.evaluate(async () => {
    const { app } = await import('/console/routing/app.js');
    return app.tree.runtime;
  });
  assert.ok(draftRuntime, 'the server tree loaded into the draft has no runtime');

  /* 制造一次 display 改动再保存：PUT payload 必须同时带四运行字段与文档指纹。 */
  await page.evaluate(async () => {
    const { app } = await import('/console/routing/app.js');
    return (app.change('display', tree => { tree.name = '保存携带运行配置'; }));
});
  const captured = page.waitForRequest(request =>
    request.method() === 'PUT' && new URL(request.url()).pathname === '/admin/trees/' + TREE_ID);
  await saveNow();
  const payload = (await captured).postDataJSON();
  ['backends', 'jev', 'jev_window', 'time_periods'].forEach(field => {
    assert.ok(Object.prototype.hasOwnProperty.call(payload, field),
      'save payload dropped the ' + field + ' runtime field');
});
  assert.deepEqual(payload.time_periods.map(period => period.name), ['peak', 'normal', 'offpeak']);
  assert.deepEqual(payload.backends.models.map(model => model.id).sort(),
    draftRuntime.backends.models.map(model => model.id).sort(),
    'save payload sent a different runtime model catalog than the draft');
  assert.equal(payload.base_document_sha256, baseline.document_sha256);

  /* 回包里服务端物化的 runtime 必须写回草稿与基线：刚保存就必须 clean。 */
  const afterSave = await page.evaluate(async () => {
    const { app } = await import('/console/routing/app.js');
    return (({
    kind: app.kind(),
    runtime: app.tree.runtime,
    savedBackends: app.saved.backends,
    savedJev: app.saved.jev,
    savedWindow: app.saved.jev_window,
    savedPeriods: app.saved.time_periods
}));
});
  assert.equal(afterSave.kind, 'clean', 'a save with runtime left the draft dirty');
  assert.ok(afterSave.runtime, 'the saved response runtime was not synced into the draft');
  assert.deepEqual(afterSave.runtime.time_periods.map(period => period.name), ['peak', 'normal', 'offpeak']);
  assert.deepEqual(afterSave.savedBackends.models.map(model => model.id).sort(),
    afterSave.runtime.backends.models.map(model => model.id).sort());
  assert.deepEqual(afterSave.savedPeriods.map(period => period.name), ['peak', 'normal', 'offpeak']);
  assert.ok(afterSave.savedJev && typeof afterSave.savedJev.base_url === 'string');
  assert.ok(afterSave.savedWindow && Number.isInteger(afterSave.savedWindow.input_tokens));

  const savedServer = await serverTree(TREE_ID);
  assert.deepEqual(savedServer.time_periods.map(period => period.name), ['peak', 'normal', 'offpeak']);
  assert.equal(savedServer.backends.providers[0].base_url,
    draftRuntime.backends.providers[0].base_url,
    'saving changed the runtime provider endpoint');
  await ensureBaselineTree();
});

test('Task C2 · import replaces the runtime and the imported runtime reaches save, enable and export', async () => {
  await ensureBaselineTree();
  await openCanvas();
  const source = JSON.parse((await exportViaUi()).text);
  assert.ok(source.jev, 'the exported document has no jev runtime section');

  /* 自包含文档：导入必须整组替换 runtime（jev.model 是可观测差异）。 */
  const patched = JSON.parse(JSON.stringify(source));
  patched.name = '导入带自定义运行配置';
  /* 换成一个该 Key 在 SystemOne 集合里、且与基线不同的模型：启用图保存会真实
     校验 JEV 模型权限（qa-imported-runtime 会被 422 jev_model_not_allowed 拒绝）。 */
  patched.jev.model = JEV_MODEL;
  await setImportPayload(patched, 'self-contained-runtime.json');
  await waitFor(async expected => {
    const { app } = await import('/console/routing/app.js');
    return !!(app.tree.runtime && app.tree.runtime.jev &&
      app.tree.runtime.jev.model === expected);
  }, JEV_MODEL, { timeout: 8000 });
  const imported = await page.evaluate(async () => {
    const { app, store } = await import('/console/routing/app.js');
    return (({
    kind: app.kind(),
    canUndo: store.canUndo,
    runtime: app.tree.runtime
}));
});
  assert.equal(imported.kind, 'behavior', 'importing a document with a different runtime is not a behavior change');
  assert.equal(imported.canUndo, true, 'import did not become a single history entry');
  assert.deepEqual(imported.runtime.time_periods.map(period => period.name), ['peak', 'normal', 'offpeak']);
  assert.deepEqual(imported.runtime.backends.models.map(model => model.id).sort(),
    source.backends.models.map(model => model.id).sort(),
    'import dropped or reshaped the document runtime models');

  /* 保存：导入的 runtime 必须原样进 payload 与服务端文档。 */
  const captured = page.waitForRequest(request =>
    request.method() === 'PUT' && new URL(request.url()).pathname === '/admin/trees/' + TREE_ID);
  await saveNow();
  const payload = (await captured).postDataJSON();
  assert.equal(payload.jev.model, JEV_MODEL, 'the imported runtime did not reach the save payload');
  assert.equal(Array.isArray(payload.backends.models), true);
  const savedServer = await serverTree(TREE_ID);
  assert.equal(savedServer.jev.model, JEV_MODEL);
  assert.equal(await page.evaluate(async () => {
    const { app } = await import('/console/routing/app.js');
    return (app.kind());
}), 'clean');

  /* 启用：停用后重新启用，服务端用刚保存的 runtime 走完整启用校验，再导出。
     停用后 boot 会回退到别的组（或列表首个组），必须显式切回 TREE_ID 再启用。 */
  await api('POST', '/admin/trees/' + TREE_ID + '/disable');
  await openCanvas();
  const enableSelect = page.locator('#cvTreeSelect');
  if ((await enableSelect.inputValue()) !== TREE_ID) {
    await enableSelect.selectOption(TREE_ID);
    await waitFor(async id => {
    const { app } = await import('/console/routing/app.js');
    return (app.treeId === id && app.changeKind === 'clean');
},
      TREE_ID, { timeout: 8000 });
}
  await clickCanvasAction('cvEnable');
  await waitFor(async () => {
    const { app } = await import('/console/routing/app.js');
    return (app.tree.enabled === true);
}, null, { timeout: 8000 });
  const enabledServer = await serverTree(TREE_ID);
  assert.equal(enabledServer.enabled, true);
  assert.equal(enabledServer.jev.model, JEV_MODEL);
  const selfContainedExport = JSON.parse((await exportViaUi()).text);
  ['backends', 'jev', 'jev_window', 'time_periods'].forEach(field => {
    assert.ok(Object.prototype.hasOwnProperty.call(selfContainedExport, field),
      'the enabled tree export dropped the ' + field + ' runtime field');
  });
  assert.equal(selfContainedExport.jev.model, JEV_MODEL);

  /* 旧文档（无四运行字段）：严格契约下必须被拒绝，草稿保持上一份自包含快照。 */
  const legacy = JSON.parse(JSON.stringify(source));
  ['backends', 'jev', 'jev_window', 'time_periods'].forEach(field => { delete legacy[field]; });
  legacy.name = '导入旧文档';
  const beforeLegacy = await page.evaluate(async () => {
    const { app } = await import('/console/routing/app.js');
    return ({ name: app.tree.name, runtime: app.tree.runtime });
});
  await clearToasts();
  await setImportPayload(legacy, 'legacy-document.json');
  /* 拒绝原因必须点名缺哪组字段：只显示「导入失败：」前缀或「1 个校验问题」不算数。 */
  await expectImportReason('运行配置字段必须成组出现，缺少：backends, jev, jev_window, time_periods');
  const legacyState = await page.evaluate(async () => {
    const { app } = await import('/console/routing/app.js');
    return ({
    kind: app.kind(),
    runtime: app.tree.runtime,
    name: app.tree.name
});
});
  /* 被拒的旧文档不得替换草稿：name/runtime 都保持导入前的值。 */
  assert.equal(legacyState.name, beforeLegacy.name,
    'a rejected legacy import replaced the draft name');
  assert.equal(legacyState.kind, 'clean',
    'a rejected legacy import left the draft dirty');
  assert.ok(legacyState.runtime, 'a rejected legacy import cleared the runtime snapshot');
  assert.deepEqual(legacyState.runtime.backends, beforeLegacy.runtime.backends);
  assert.equal(await page.evaluate(async () => {
    const { app } = await import('/console/routing/app.js');
    return app.issues.every(issue => issue.level === 'hint');
}), true, 'a rejected legacy import leaked hard issues into the draft validation bar');

  /* 保存仍然只发送完整四字段：不存在 runtime:null 这条旧分支。 */
  const legacySave = page.waitForRequest(request =>
    request.method() === 'PUT' && new URL(request.url()).pathname === '/admin/trees/' + TREE_ID);
  await saveNow();
  const legacyPayload = (await legacySave).postDataJSON();
  assert.equal(Object.prototype.hasOwnProperty.call(legacyPayload, 'runtime'), false,
    'saving sent the removed runtime control field');
  ['backends', 'jev', 'jev_window', 'time_periods'].forEach(field => {
    assert.equal(Object.prototype.hasOwnProperty.call(legacyPayload, field), true,
      'saving dropped the ' + field + ' runtime field');
});
  const legacyServer = await serverTree(TREE_ID);
  const expectedRuntimeSnapshot = {};
  ['backends', 'jev', 'jev_window', 'time_periods'].forEach(field => {
    expectedRuntimeSnapshot[field] = beforeLegacy.runtime[field];
  });
  assert.deepEqual(treeRuntimeFields(legacyServer), expectedRuntimeSnapshot,
    'the stored canvas runtime drifted from the imported self-contained snapshot');
  await ensureBaselineTree();
});

test('Task C2 · inspector models come from the canvas snapshot and periods from its runtime', async () => {
  await ensureBaselineTree();
  const baseline = await serverTree(TREE_ID);
  /* 自包含树：模型/时段全部来自这份文档的 runtime（目录没有模型段可物化）。 */
  const runtime = {
    backends: {
      providers: JSON.parse(JSON.stringify(baseline.backends.providers)),
      models: JSON.parse(JSON.stringify(baseline.backends.models))
        .filter(model => model.id !== 'tierless-model')
        .concat([{
          id: 'runtime-only-model',
          upstream: 'runtime-only-model',
          provider: 'local',
          profile: {
            domains: [],
            tier: 'small',
            capability: '只存在于这份文档 runtime 里的模型',
            reasoning: { efforts: { low: 'low', medium: 'medium', high: 'high' }, default: 'low' }
}
}])
},
    jev: JSON.parse(JSON.stringify(baseline.jev)),
    jev_window: JSON.parse(JSON.stringify(baseline.jev_window)),
    time_periods: JSON.parse(JSON.stringify(baseline.time_periods)).filter(period => period.name === 'peak')
};
  const RUNTIME_TREE_ID = 'qa-runtime-catalog';
  await api('POST', '/admin/trees', {
    id: RUNTIME_TREE_ID,
    name: '自带运行配置的决策组',
    timezone: BASELINE.timezone,
    sticky: BASELINE.sticky,
    root: EXAMPLE_ROOT,
    canvas: EXAMPLE.canvas,
    ...runtime
});
  await openCanvas();
  const switched = await page.evaluate(async id => {
    const { app } = await import('/console/routing/app.js');
    return (app.selectTree(id));
}, RUNTIME_TREE_ID);
  assert.equal(switched, true, 'switching to the self-contained tree was rejected');
  await waitFor(async id => {
    const { app } = await import('/console/routing/app.js');
    return (app.treeId === id && app.booted && app.kind() === 'clean');
}, RUNTIME_TREE_ID, { timeout: 8000 });

  /* 目标节点：模型下拉 = 主 KEY 的 token 模型（QA 未配置 token-factory，为空）
     + 当前画布内嵌模型。runtime-only-model 只存在于这份快照，必须仍可编辑。 */
  await clickNode('power-target');
  await waitInspectorBranch('node', 'power-target');
  /* 未绑定主 KEY 的画布：模型来源问号必须缺席，cv.ins.rootEmpty 警示必须常驻。 */
  assert.equal(await page.locator('#cvInspectorBody [data-help="cv.ins.modelSourceHint"]').count(), 0,
    'an unbound canvas still shows the model-source help trigger');
  assert.equal(await page.evaluate(async () => {
    const { t } = await import('/console/i18n.js');
    return Array.from(document.querySelectorAll('#cvInspectorBody .rtc-ins-note'))
      .some(node => node.textContent.includes(t('cv.ins.rootEmpty')));
  }), true, 'the unbound main KEY warning is not visible');
  await showInspectorTab('body');
  const modelOptions = await page.evaluate(() => Array.from(
    document.querySelectorAll('#cvInspectorBody [data-model-field="model"] option'))
    .map(option => ({ value: option.value, disabled: option.disabled })));
  assert.deepEqual(modelOptions.map(option => option.value), ['qwen3.8-flash-sft'],
    'an unbound canvas must keep only the current model: ' +
    JSON.stringify(modelOptions));
  assert.equal(modelOptions[0].disabled, true,
    'the current value must not be re-selectable without a main KEY catalog');
  /* 未绑定主 KEY（token 目录为空）：当前值以「当前值」分组出现，不在画布快照
     里其余旧模型全部隐藏；字段本身仍可编辑。 */
  const fallbackOption = await page.evaluate(() => {
    const option = document.querySelector('#cvInspectorBody [data-model-field="model"] option');
    return option ? {
      source: option.getAttribute('data-model-source'),
      currentOnly: option.getAttribute('data-model-current-only') === '1',
      inGroup: option.closest('optgroup') !== null,
    } : null;
  });
  assert.ok(fallbackOption, 'the canvas-snapshot current value is missing from the dropdown');
  assert.equal(fallbackOption.source, 'snapshot');
  assert.equal(fallbackOption.currentOnly, true);
  assert.equal(fallbackOption.inGroup, true);
  /* 控制台已隐藏推理档位：声明了 low/medium/high 的模型也不再渲染档位控件。 */
  assert.equal(await page.locator('#cvInspectorBody [data-model-field="reasoning"]').count(), 0,
    'the hidden reasoning tier editor must not be rendered for a declared model');

  /* 时段节点：复选框只列画布 runtime 的时段（core.json 目录还有 normal/offpeak）。 */
  await clickNode('cond-peak');
  await waitInspectorBranch('node', 'cond-peak');
  assert.deepEqual(await page.evaluate(() => Array.from(
    document.querySelectorAll('#cvInspectorBody [data-field="periods"] input')).map(input => input.value)),
    ['peak'], 'inspector periods did not come from the canvas runtime');

  /* 新建草稿（空草稿契约）：没有模型可选、runtime 模型为空，时段取 core.json 目录。 */
  await clickCanvasAction('cvNewTree');
  await waitFor(async () => {
    const { app } = await import('/console/routing/app.js');
    return (app.saved === null && app.graph.nodes.length === 2);
});
  await clickNode('target-1');
  await waitInspectorBranch('node', 'target-1');
  const draftState = await page.evaluate(async () => {
    const { app } = await import('/console/routing/app.js');
    return {
      options: Array.from(document.querySelectorAll(
        '#cvInspectorBody [data-model-field="model"] option')).map(option => option.value),
      models: app.tree.runtime.backends.models.map(model => model.id),
      periods: app.tree.runtime.time_periods.map(period => period.name),
    };
  });
  assert.deepEqual(draftState.models, [],
    'a new blank draft must not inherit model entries from any catalog');
  assert.deepEqual(draftState.options, [],
    'a new blank draft must not offer models before a main KEY is bound: ' +
    draftState.options.join(','));
  assert.deepEqual(draftState.periods, ['peak', 'normal', 'offpeak'],
    'a new blank draft did not take the periods from the core.json catalog');
  await ensureBaselineTree();
});

test('7.4-14-import-export-v7-only', async () => {
  const baseline = await ensureBaselineTree();
  await openCanvas();
  /* 导出只产出 sr-routing-graph v7；导入下面只接受同一格式。 */
  const exported = await exportViaUi();
  const exportedDoc = JSON.parse(exported.text);
  assert.equal(exportedDoc.kind, 'sr-routing-graph');
  assert.equal(exportedDoc.version, 7);
  assert.equal(exportedDoc.root_token_id, 5);
  assert.equal(exportedDoc.enabled, baseline.enabled === true);
  assert.equal(exportedDoc.default, baseline.default === true);
  assert.equal(exportedDoc.root.type, 'graph');
  await dragNodeBy('start', 36, 24);

  /* 未保存时先弹共享确认框；取消后不选文件、草稿保持。 */
  await clickCanvasAction('cvImport');
  const dialog = await waitConfirmDialog();
  assert.ok(dialog.includes(await page.evaluate(async () => {
    const { setLang, t, tf } = await import('/console/i18n.js');
    return (t('cv.confirmImportTitle'));
})),
    'import did not reuse the shared dirty dialog');
  await page.locator('#cvConfirmBody [data-act="confirm-cancel"]').click();
  await page.waitForFunction(() => document.getElementById('cvConfirmModal').hidden);
  const keptDirty = await draftStatus();
  assert.equal(keptDirty.kind, 'layout');
  assert.equal(keptDirty.state, 'unpublished');

  const rejection = await page.evaluate(async () => {
    const RTDocument = await import('/console/routing/document.js');
    return (RTDocument.REJECT_MESSAGE);
});
  const keptBefore = await page.evaluate(async () => {
    const { app, store } = await import('/console/routing/app.js');

    const node = app.graph.nodes.find(item => item.id === 'start');
    return { x: node.position.x, y: node.position.y };

});
  await setImportPayload({ root: { type: 'jev', nodes: [], edges: [] }, version: 1 }, 'legacy-jev.json');
  await waitToastIncludes(rejection);
  const kept = await page.evaluate(async () => {
    const { app, store } = await import('/console/routing/app.js');

    const node = app.graph.nodes.find(item => item.id === 'start');
    return { x: node.position.x, y: node.position.y, kind: app.kind() };

});
  assert.deepEqual({ x: kept.x, y: kept.y }, keptBefore, 'a rejected legacy import replaced the draft');
  assert.equal(kept.kind, 'layout');
  assert.equal(await page.evaluate(async () => {
    const { app, store } = await import('/console/routing/app.js');
    return (app.graph.nodes.length);
}), EXAMPLE_NODES);

  /* 正确 kind、version=2：同一固定拒绝文案。 */
  await clearToasts();
  const source = await exportViaUi();
  const version2 = JSON.parse(source.text);
  version2.version = 2;
  await clearToasts();
  await setImportPayload(version2, 'version-2.json');
  await waitToastIncludes(rejection);
  assert.deepEqual(await page.evaluate(async () => {
    const { app, store } = await import('/console/routing/app.js');

    const node = app.graph.nodes.find(item => item.id === 'start');
    return { x: node.position.x, y: node.position.y };

}), keptBefore, 'a rejected version-2 import replaced the draft');
});

test('shared graph · missing required envelope field keeps the draft', async () => {
  await ensureBaselineTree();
  await openCanvas();
  const draft = () => page.evaluate(async () => {
    const { app, store } = await import('/console/routing/app.js');
    return (({
    name: app.tree.name,
    timezone: app.tree.timezone,
    sticky: app.tree.sticky,
    kind: app.kind(),
    nodes: app.graph.nodes.length,
    edges: app.graph.edges.length
}));
});
  const before = await draft();
  const document = JSON.parse((await exportViaUi()).text);
  delete document.sticky;

  await setImportPayload(document, 'missing-sticky.json');
  /* 缺必需字段是解析级拒绝：原因必须点名缺失字段，而不是只报校验问题数量。 */
  await expectImportReason('图解析失败：导入 envelope 缺少必需字段：sticky');

  assert.deepEqual(await draft(), before, 'a document missing sticky replaced the local draft');
});

test('Task 12 · a v7 document with a malformed root reports graph_parse_error and keeps the draft', async () => {
  await ensureBaselineTree();
  await openCanvas();
  await dragNodeBy('start', 34, 22);
  const draftOf = () => page.evaluate(async () => {
    const { app, store } = await import('/console/routing/app.js');

    const node = app.graph.nodes.find(item => item.id === 'start');
    return {
      start: { x: node.position.x, y: node.position.y },
      kind: app.kind(),
      nodes: app.graph.nodes.length,
      edges: app.graph.edges.length
};

});
  const kept = await draftOf();

  await clearToasts();
  await setImportPayload(strictDocument({
    name: 'v7 但 root 非法',
    timezone: BASELINE.timezone,
    sticky: BASELINE.sticky,
    root: { type: 'jev', branches: [] }
}), 'malformed-v7.json');

  /* root 形状非法没有节点位置：必须显示解析原因本身，而不是「N 个校验问题」。 */
  await expectImportReason('图解析失败：root 不符合 sr-routing-graph v7 结构（未知字段或类型非法）');
  const issues = await page.evaluate(async () => {
    const { app, store } = await import('/console/routing/app.js');
    return (app.issues.map(issue => ({
    code: issue.code, level: issue.level, zh: issue.zh, en: issue.en,
    node_id: issue.node_id, edge_id: issue.edge_id, port: issue.port
})));
});
  /* 被拒文件的 Issue 不能留在校验条：否则「定位」会指向草稿里不存在的节点。
     校验条恢复为当前草稿的 4 条提示（§5.3）。 */
  assert.deepEqual(issues.map(issue => issue.code), ['hint', 'hint', 'hint', 'hint'],
    'a malformed v7 import leaked its parse issue into the draft validation bar');
  assert.equal(issues.every(issue => issue.level === 'hint'), true);
  assert.deepEqual(issues.map(issue => [issue.node_id, issue.edge_id]),
    [['', ''], ['', ''], ['', ''], ['', '']]);
  assert.equal(await page.locator('#cvIssues .rtc-issue.is-hard').count(), 0,
    'the validation bar rendered the rejected file as a hard issue');
  assert.equal(await page.locator('#cvIssues [data-locate]').count(), 0,
    'the rejected file left locatable issues pointing at draft nodes');
  assert.deepEqual(await draftOf(), kept, 'a malformed v7 import changed the draft');
});

test('Task 12 · a valid v7 import without positions lays every node out with finite coordinates', async () => {
  await ensureBaselineTree();
  await openCanvas();
  const stripped = JSON.parse(JSON.stringify(EXAMPLE_ROOT));
  stripped.nodes.forEach(node => { delete node.position; });
  await setImportPayload(strictDocument({
    name: BASELINE.name,
    timezone: BASELINE.timezone,
    sticky: BASELINE.sticky,
    root: stripped,
    /* 没有顶层 canvas：节点坐标必须由共享 DAG 布局补齐。 */
    canvas: undefined
}), 'missing-positions.json');
  await waitFor(async expected => {
    const { app, store } = await import('/console/routing/app.js');
    return (app.graph.nodes.length === expected && app.graph.nodes.every(node =>
      node.position && Number.isFinite(node.position.x) && Number.isFinite(node.position.y)));
},
  EXAMPLE_NODES, { timeout: 8000 });
  const result = await page.evaluate(async () => {
    const { app, store } = await import('/console/routing/app.js');
const RTGraph = await import('/console/routing/graph.js');
    return (({
    kind: app.kind(),
    runtime: app.tree.runtime,
    issues: app.issues.filter(issue => issue.level !== 'hint').map(issue => issue.code),
    nodes: app.graph.nodes.map(node => ({ id: node.id, x: node.position.x, y: node.position.y })),
    expected: RTGraph.layoutPositions('dag', {
      nodes: app.graph.nodes, edges: app.graph.edges
})
}));
});
  assert.deepEqual(result.issues, [], 'position-less valid v7 import failed structure validation');
  result.nodes.forEach(node => {
    assert.ok(Number.isFinite(node.x) && Number.isFinite(node.y), `${node.id} has no finite position`);
    assert.deepEqual({ x: node.x, y: node.y }, result.expected[node.id],
      `${node.id} was not placed by the shared DAG layout`);
});
  /* 完整自包含文档的 runtime 必须原样进入草稿；示例文档端点与 mock 基线不同，
     所以相对已保存基线是 behavior 变更，缺坐标的自动补位本身仍是 layout 级别的。 */
  assert.deepEqual(Object.keys(result.runtime || {}).sort(),
    ['backends', 'jev', 'jev_window', 'time_periods']);
  assert.equal(result.runtime.jev.id, EXAMPLE.jev.id);
  assert.deepEqual(result.runtime.backends.providers,
    JSON.parse(JSON.stringify(EXAMPLE.backends.providers)));
  assert.equal(result.kind, 'behavior', 'importing a self-contained document must replace the runtime');
});

test('7.4-12-auto-layout-layout-only', async () => {
  const baseline = await ensureBaselineTree();
  await openCanvas();
  await dragNodeBy('start', 70, 45);
  const expected = await page.evaluate(async () => {
    const { app, store } = await import('/console/routing/app.js');
const RTGraph = await import('/console/routing/graph.js');
    return (RTGraph.layoutPositions('dag', app.graph));
});
  await clickCanvasAction('cvAutoLayout');
  await waitFor(async positions => {
    const { app, store } = await import('/console/routing/app.js');
    return (app.graph.nodes.every(node => {
    const next = positions[node.id];
    return next && node.position.x === next.x && node.position.y === next.y;
}));
}, expected, { timeout: 4000 });
  const laidOut = await page.evaluate(async () => {
    const { app, store } = await import('/console/routing/app.js');
    return (({
    kind: app.kind(),
    state: document.getElementById('cvLifecycle').dataset.state,
    positions: Object.fromEntries(app.graph.nodes.map(node =>
      [node.id, { x: node.position.x, y: node.position.y }]))
}));
});
  assert.equal(laidOut.kind, 'layout');
  assert.equal(laidOut.state, 'unpublished');

  await saveNow();
  const server = await serverTree(TREE_ID);
  assert.equal(server.tree_revision, baseline.tree_revision,
    'auto layout leaked into the server behavior revision');
  server.root.nodes.forEach(node => {
    const position = laidOut.positions[node.id];
    assert.ok(position, `${node.id} missing from the client layout`);
    const saved = server.canvas[node.id];
    assert.ok(saved, `${node.id} missing from the saved canvas`);
    assert.ok(Math.abs(saved.x - position.x) < 0.01, `${node.id} saved X differs from the DAG layout`);
    assert.ok(Math.abs(saved.y - position.y) < 0.01, `${node.id} saved Y differs from the DAG layout`);
});
});

test('7.4-15-validation-bar-and-locate', async () => {
  await ensureBaselineTree();
  await openCanvas();
  /* 用禁用中的新组（enable 才会先保存）；导入示例文档，让 422 Issue 有可定位的节点/边。 */
  await clickCanvasAction('cvNewTree');
  await waitFor(async () => {
    const { app, store } = await import('/console/routing/app.js');
    return (app.saved === null && app.graph.nodes.length === 2);
});
  const targetId = await page.evaluate(async () => {
    const { app, store } = await import('/console/routing/app.js');
    return (app.treeId);
});
  /* 新建草稿未保存（behavior dirty）：导入先弹共享丢弃确认，确认后再选文件。 */
  await clickCanvasAction('cvImport');
  await waitConfirmDialog();
  await page.locator('#cvConfirmBody [data-act="confirm-discard"]').click();
  await setImportPayload(EXAMPLE, 'example-graph.json');
  await waitFor(async expected => {
    const { app, store } = await import('/console/routing/app.js');
    return (app.graph.nodes.length === expected.nodes &&
    app.graph.edges.length === expected.edges &&
    app.graph.nodes.some(node => node.id === 'deep-target'));
},
  { nodes: EXAMPLE_NODES, edges: EXAMPLE_EDGES }, { timeout: 8000 });
  await saveNow();
  assert.equal(await page.evaluate(async () => {
    const { app, store } = await import('/console/routing/app.js');
    return (app.tree.enabled);
}), false,
    'the fixture tree must start disabled so enable really runs');
  await dragNodeBy('start', 40, 30);
  const issuesPayload = [
    { code: 'invalid_timezone', level: 'hard', zh: '时区无效（QA）', en: 'Invalid timezone (QA)', node_id: '', edge_id: '', port: '' },
    { code: 'question_incomplete', level: 'hard', zh: '问题节点不完整（QA）', en: 'Incomplete question (QA)', node_id: 'capability', edge_id: '', port: '' },
    { code: 'numeric_edge_condition_invalid', level: 'hard', zh: '槽位条件非法（QA）', en: 'Invalid slot condition (QA)', node_id: 'deep-target', edge_id: 'e-clarify-deep', port: 'in_1' },
    { code: 'fallback_missing', level: 'hard', zh: '兜底缺失（QA）', en: 'Missing fallback (QA)', node_id: '', edge_id: '', port: 'error_fallback' }
  ];
  const enableRequests = [];
  const onRequest = request => {
    if (request.method() === 'POST' && /\/admin\/trees\/[^/]+\/enable$/.test(new URL(request.url()).pathname)) {
      enableRequests.push(request.url());
}
};
  const putHandler = async route => {
    const url = new URL(route.request().url());
    if (route.request().method() === 'PUT' && url.pathname === '/admin/trees/' + targetId) {
      await route.fulfill({
        status: 422,
        contentType: 'application/json',
        body: JSON.stringify({ detail: issuesPayload })
});
      return;
}
    await route.continue();
};
  page.on('request', onRequest);
  await page.route('**/admin/trees/**', putHandler);
  try {
    /* 只允许这一条故意 422：URL 精确到本用例的新组，状态必须是 422。 */
    expectHttpStatusError({ url: new RegExp('/admin/trees/' + targetId + '$'), status: /422/ });
    await clickCanvasAction('cvEnable');
    await waitFor(async () => {
    const { app, store } = await import('/console/routing/app.js');
    return (app.issues.length === 8 &&
      !document.getElementById('cvIssues').hidden);
}, null, { timeout: 8000 });
    await page.waitForTimeout(300);
    assert.equal(expectedHttpStatusErrors.length, 0,
      'the scoped 422 console error was not observed at the expected URL/status');
    assert.equal(enableRequests.length, 0, 'enable was sent even though the save failed');
    assert.equal(await page.evaluate(async () => {
    const { app, store } = await import('/console/routing/app.js');
    return (app.tree.enabled);
}), false);
    assert.deepEqual(await page.evaluate(async () => {
    const { app, store } = await import('/console/routing/app.js');
    return (app.issues.filter(issue => issue.level !== 'hint')
      .map(issue => issue.code));
}),
      ['invalid_timezone', 'question_incomplete', 'numeric_edge_condition_invalid', 'fallback_missing']);
    /* §5.3：服务端 4 个错误必须与当前草稿的 4 条提示合并显示。 */
    assert.equal(await page.evaluate(async () => {
    const { app, store } = await import('/console/routing/app.js');
    return (app.issues.filter(issue => issue.level === 'hint').length);
}),
      4, 'the 422 issues dropped the 4 RTGraph hints');
    assert.equal(await page.evaluate(async () => {
    const { app, store } = await import('/console/routing/app.js');
const RTGraph = await import('/console/routing/graph.js');
    return (RTGraph.validate(app.tree.root)
      .filter(issue => issue.level === 'hint').length);
}), 4);
    assert.equal(await page.evaluate(async () => {
    const { app, store } = await import('/console/routing/app.js');
    return (app.issues.every(issue =>
      issue.level === 'hint' || issue.level === 'hard'));
}), true);

    /* 保存被 422 驳回时，画布上的问题节点 / 边 / 槽位同步标红（不等用户点「定位」）。 */
    assert.equal(await page.locator('#cvNodes [data-node-id="capability"].is-issue-target').count(), 1,
      'the 422 node issue was not painted red on the canvas');
    assert.equal(await page.locator(
      '#cvNodes [data-node-id="deep-target"] .rtc-slot[data-slot="in_1"].is-issue-target').count(), 1,
      'the slot behind the invalid edge issue was not painted red');
    assert.equal(await page.evaluate(() => {
      const path = document.querySelector('#cvEdges path.rtc-edge[data-edge-id="e-clarify-deep"]');
      return !!path && path.classList.contains('is-issue-target') &&
        getComputedStyle(path).stroke === 'rgb(185, 28, 28)';
}), true, 'the invalid edge was not stroked red');
    assert.equal(await page.evaluate(() => {
      const node = document.querySelector('#cvNodes [data-node-id="capability"]');
      return getComputedStyle(node).borderColor;
}), 'rgb(185, 28, 28)', 'the invalid node border is not red');

    /* 节点定位：选中并居中 */
    await page.locator('#cvIssues [data-issue-node="capability"]').click();
    assert.deepEqual(await page.evaluate(async () => {
    const { app, store } = await import('/console/routing/app.js');
    return (app.kit.getSelection());
}),
      { kind: 'node', id: 'capability' });
    assert.equal(await page.evaluate(() => {
      const stage = document.getElementById('cvStage').getBoundingClientRect();
      const rect = document.querySelector('[data-node-id="capability"]').getBoundingClientRect();
      return Math.abs(rect.left + rect.width / 2 - (stage.left + stage.width / 2)) < 60 &&
        Math.abs(rect.top + rect.height / 2 - (stage.top + stage.height / 2)) < 60;
}), true, 'node issue locate did not center the node');
    /* 等保存失败 toast 自然消失，截一张干净的「校验错误 + 已定位节点」证据图。 */
    await page.waitForTimeout(4300);
    await screenshot('validation-error-locating-1440.png');

    /* 边 / 槽位定位：Issue 保留 slot 字段，选中边并打开同一条件浮层 */
    const slotIssue = await page.evaluate(async () => {
    const { app, store } = await import('/console/routing/app.js');
    return (app.issues.find(issue => issue.code === 'numeric_edge_condition_invalid'));
});
    assert.equal(slotIssue.port, 'in_1', 'the slot issue lost its port');
    await page.locator('#cvIssues [data-issue-edge="e-clarify-deep"]').click();
    await waitCondPop('e-clarify-deep');
    assert.deepEqual(await page.evaluate(async () => {
    const { app, store } = await import('/console/routing/app.js');
    return (app.kit.getSelection());
}),
      { kind: 'edge', id: 'e-clarify-deep' });

    /* 图级定位：条件浮层此刻仍开着；定位必须自己关掉它并聚焦检查器图设置。 */
    await page.locator('#cvIssues [data-issue-graph="1"]').first().click();
    assert.equal(await page.evaluate(() => document.getElementById('cvCondPop').hidden), true,
      'graph-level locate left the condition popup open');
    assert.deepEqual(await page.evaluate(async () => {
    const { app, store } = await import('/console/routing/app.js');
    return (app.kit.getSelection());
}), { kind: null, id: null });
    assert.equal(await page.evaluate(() =>
      document.getElementById('cvInspector').classList.contains('is-focus')), true);
    await waitInspectorBranch('graph', 'root');

    /* Task 14：试算/收起会把检查器折叠起来；图级定位必须重新展开图设置，
       否则「定位」只把焦点送进一个不可见的面板。 */
    await page.evaluate(async () => {
    const { app, store } = await import('/console/routing/app.js');
    return (app.collapsePanels());
});
    await page.waitForFunction(() =>
      document.getElementById('cvInspector').classList.contains('is-collapsed'));
    await page.locator('#cvIssues [data-issue-graph="1"]').first().click();
    assert.equal(await page.evaluate(() =>
      document.getElementById('cvInspector').classList.contains('is-collapsed')), false,
    'graph-level locate left the collapsed inspector hidden');
    await waitInspectorBranch('graph', 'root');
    assert.equal(await page.evaluate(() =>
      document.getElementById('cvInspector').classList.contains('is-focus')), true);
} finally {
    resetExpectedHttpStatusErrors();
    page.off('request', onRequest);
    await page.unroute('**/admin/trees/**', putHandler);
    await ensureBaselineTree();
}
});

test('Task 12 · an imported graph saves, enables and survives a page refresh with a consistent revision', async () => {
  await ensureBaselineTree();
  await openCanvas();
  await clickCanvasAction('cvNewTree');
  await waitFor(async () => {
    const { app, store } = await import('/console/routing/app.js');
    return (app.saved === null && app.graph.nodes.length === 2);
});
  const newId = await page.evaluate(async () => {
    const { app, store } = await import('/console/routing/app.js');
    return (app.treeId);
});
  /* 新建草稿未保存（behavior dirty）：导入先弹共享丢弃确认，确认后再选文件。
     导入的文档就是示例 fixture（含顶层 canvas），整图替换后的图与旧的「载入示例」一致。 */
  await clickCanvasAction('cvImport');
  await waitConfirmDialog();
  await page.locator('#cvConfirmBody [data-act="confirm-discard"]').click();
  await setImportPayload(EXAMPLE, 'example-graph.json');
  /* 新建草稿是 2 个节点：必须等导入文档真正替换后再保存。 */
  await waitFor(async expected => {
    const { app, store } = await import('/console/routing/app.js');
    return (app.graph.nodes.length === expected.nodes &&
    app.graph.edges.length === expected.edges &&
    app.graph.nodes.some(node => node.id === 'deep-target'));
},
  { nodes: EXAMPLE_NODES, edges: EXAMPLE_EDGES }, { timeout: 8000 });
  await saveNow();
  /* v6：启用图必须绑定主 KEY；绑定的保存发生在下面捕获 revision 之前，
     因此「启用不改变 revision」仍是被验证的那条契约。 */
  await bindDraftRoot(10);

  const savedServer = await serverTree(newId);
  assert.equal(savedServer.enabled, false);
  assert.equal(savedServer.root.nodes.length, EXAMPLE_NODES);
  assert.equal(savedServer.root.edges.length, EXAMPLE_EDGES);
  assert.equal(savedServer.root_token_id, 10);
  const revision = savedServer.tree_revision;

  await clickCanvasAction('cvEnable');
  await waitFor(async () => {
    const { app, store } = await import('/console/routing/app.js');
    return (app.tree.enabled === true);
}, null, { timeout: 8000 });
  const enabledServer = await serverTree(newId);
  assert.equal(enabledServer.enabled, true);
  assert.equal(enabledServer.tree_revision, revision, 'enabling the imported graph changed its revision');

  /* Task 8 多图语义：启用不再停用其它图（基线图仍启用且仍是默认图），boot 优先
     打开默认图。把刚启用的导入图设为默认后再刷新，才应该回到它 —— 旧断言
     「启用后它就是唯一的启用图」已过时。 */
  await api('POST', '/admin/trees/' + encodeURIComponent(newId) + '/default');
  await openCanvas();
  const after = await page.evaluate(async () => {
    const { app, store } = await import('/console/routing/app.js');
    return (({
    treeId: app.treeId,
    revision: app.tree.tree_revision,
    enabled: app.tree.enabled,
    nodes: app.graph.nodes.length,
    edges: app.graph.edges.length,
    kind: app.kind()
}));
});
  const status = await draftStatus();
  assert.equal(after.treeId, newId, 'refresh booted a different tree than the enabled one');
  assert.equal(after.revision, revision, 'refreshed tree revision differs from the GET revision');
  assert.equal(after.enabled, true);
  assert.equal(after.nodes, EXAMPLE_NODES);
  assert.equal(after.edges, EXAMPLE_EDGES);
  assert.equal(after.kind, 'clean');
  assert.equal(status.state, 'running');
  assert.ok(status.revision.includes(revision.slice(0, 10)),
    'lifecycle badge title does not show the refreshed revision');
  assert.equal((await serverTree(newId)).tree_revision, revision);
  await ensureBaselineTree();
});

test('7.4-11-undo-redo-buttons-and-keyboard', async () => {
  await ensureBaselineTree();
  await openCanvas();
  const original = await page.evaluate(async () => {
    const { app, store } = await import('/console/routing/app.js');

    const node = app.graph.nodes.find(item => item.id === 'start');
    return { x: node.position.x, y: node.position.y };

});
  const moved = await dragNodeBy('start', 46, 26);
  assert.notDeepEqual(moved, original);
  assert.equal(await page.evaluate(async () => {
    const { app, store } = await import('/console/routing/app.js');
    return (store.canUndo);
}), true);
  const expectStart = position => waitFor(async expected => {
    const { app, store } = await import('/console/routing/app.js');

    const node = app.graph.nodes.find(item => item.id === 'start');
    return node && node.position.x === expected.x && node.position.y === expected.y;

}, position, { timeout: 4000 });

  await clickCanvasAction('cvUndo');
  await expectStart(original);
  await clickCanvasAction('cvRedo');
  await expectStart(moved);
  await page.keyboard.press(`${MOD}+z`);
  await expectStart(original);
  await page.keyboard.press(`${MOD}+Shift+z`);
  await expectStart(moved);
});

test('quick-create-compatible-node', async () => {
  await ensureBaselineTree();
  await openCanvas();
  const before = await appSnapshot();
  const point = await blankPoint();
  assert.ok(point, 'no blank canvas point for quick create');
  await dragPort('capability', 'prob.easy', point);
  await page.waitForFunction(() => !document.getElementById('cvQuick').hidden, null, { timeout: 3000 });
  const menu = await page.evaluate(async () => {
    const { app, store } = await import('/console/routing/app.js');
    return (({
    kinds: Array.from(document.querySelectorAll('#cvQuick [data-qkind]')).map(el => el.dataset.qkind),
    head: document.querySelector('#cvQuick .rtc-quick-h').textContent,
    quick: app.quick
      ? { source: app.quick.sourceNodeId, port: app.quick.sourcePort }
      : null
}));
});
  /* 快速创建只列出「有输入槽位、且当前输出类型可连」的节点；条件/起点不在列。 */
  assert.deepEqual(menu.kinds, [
    'question-choice', 'question-noul', 'question-agent', 'question-score',
    'logic-and', 'logic-or', 'target'
  ]);
  assert.deepEqual(menu.quick, { source: 'capability', port: 'prob.easy' });
  assertIncludes(menu.head, 'capability');

  await page.locator('#cvQuick [data-qkind="target"]').click();
  const after = await appSnapshot();
  assert.equal(after.nodes.length, before.nodes.length + 1);
  assert.equal(after.edges.length, before.edges.length + 1);
  const created = after.nodes.find(node => !before.nodes.some(previous => previous.id === node.id));
  assert.equal(created.type, 'target');
  const createdModels = await page.evaluate(async id => {
    const { app } = await import('/console/routing/app.js');
    const RTGraph = await import('/console/routing/graph.js');
    return JSON.parse(JSON.stringify(RTGraph.findNode(app.graph, id).models));
  }, created.id);
  assert.equal(createdModels.length, 1);
  assert.equal(Object.prototype.hasOwnProperty.call(createdModels[0], 'reasoning'), false,
    'a new target must not inherit the model profile default reasoning tier');
  assert.equal(await page.evaluate(async id => {
    const { app, store } = await import('/console/routing/app.js');
const RTGraph = await import('/console/routing/graph.js');
    return (RTGraph.findNode(app.graph, id).priority);
}, created.id), 6,
  'a new target must take max(priority) + 1 under higher-wins');
  const edge = after.edges.find(item => item.target === created.id);
  assert.equal(edge.source, 'capability');
  assert.equal(edge.source_port, 'prob.easy');
  assert.equal(edge.target_port, 'in_1');
  assert.deepEqual(edge.condition, { op: 'gt', value: 0.5 });
  assert.equal(await page.locator('#cvQuick').isHidden(), true);
  assert.deepEqual(await page.evaluate(async () => {
    const { app, store } = await import('/console/routing/app.js');
    return (app.kit.getSelection());
}), { kind: 'edge', id: edge.id });
  assert.equal(await page.locator('#cvCondPop').isHidden(), false,
    'quick-creating from a numeric port did not open the condition editor');
  await page.keyboard.press('Escape');

  /* 布尔源：同一份兼容清单；新边默认 = true 且不弹比较编辑器。 */
  await openCanvas();
  const boolBefore = await appSnapshot();
  const boolPoint = await blankPoint();
  await dragPort('start', 'out', boolPoint);
  await page.waitForFunction(() => !document.getElementById('cvQuick').hidden, null, { timeout: 3000 });
  assert.deepEqual(await page.evaluate(() =>
    Array.from(document.querySelectorAll('#cvQuick [data-qkind]')).map(el => el.dataset.qkind)), [
    'question-choice', 'question-noul', 'question-agent', 'question-score',
    'logic-and', 'logic-or', 'target'
  ]);
  await page.locator('#cvQuick [data-qkind="question-noul"]').click();
  const boolAfter = await appSnapshot();
  const boolNode = boolAfter.nodes.find(node => !boolBefore.nodes.some(previous => previous.id === node.id));
  assert.equal(boolNode.type, 'question');
  assert.equal(boolNode.question_type, 'noul');
  const boolEdge = boolAfter.edges.find(item => item.target === boolNode.id);
  assert.ok(boolEdge, 'boolean quick create did not connect the new node');
  assert.equal(boolEdge.condition, null);
  assert.equal(await page.locator('#cvCondPop').isHidden(), true);
});

test('200-node-400-edge-smoke', async () => {
  await ensureBaselineTree();
  await openCanvas();
  const doc = await page.evaluate(async () => {
    const RTGraph = await import('/console/routing/graph.js');
    const { app } = await import('/console/routing/app.js');

    const G = RTGraph;
    /* 严格自包含：用基线画布的快照作为文档 runtime（模型 deepseek-v3 在快照内）。 */
    const runtime = JSON.parse(JSON.stringify(app.tree.runtime));
    const graph = {
      id: 'root', type: 'graph', nodes: [], edges: [],
      error_fallback: 't67'
};
    graph.nodes.push({ id: 'start', type: 'start' });
    graph.nodes.push({ id: 'cond', type: 'condition', source: 'text', contains_any: ['故障'] });
    for (let i = 0; i < 32; i += 1) {
      graph.nodes.push({
        id: 'q' + i, type: 'question', question_type: 'choice',
        instructions: '极限图问题 ' + i + '：请选择最合适的能力档位。',
        options: [
          { key: 'easy', label: '轻量', capability: '简单问答' },
          { key: 'strong', label: '增强', capability: '复杂分析' }
        ]
});
}
    for (let i = 0; i < 98; i += 1) {
      graph.nodes.push({ id: 'l' + i, type: 'logic', operator: 'or' });
}
    for (let i = 0; i < 68; i += 1) {
      graph.nodes.push({
        id: 't' + i, type: 'target',
        models: [{ model: 'deepseek-v3', reasoning: 'high' }], priority: i + 1
});
}
    let seq = 0;
    const addEdge = (source, sourcePort, target, targetPort) => {
      seq += 1;
      graph.edges.push({
        id: 'e' + seq, source, source_port: sourcePort,
        target, target_port: targetPort, condition: null
});
};
    /* v7 单根：condition 必须由 start 喂入。这里把 q0 改成「start→condition→q0」的条件
       分支：start 出边仍是 32 条（31 个问题 + condition），q0 仍只有 1 条入边。
       196：每个 OR 门由两个问题的 selected 端口各接一条。 */
    for (let i = 0; i < 32; i += 1) {
      if (i === 0) {
        addEdge('start', 'out', 'cond', G.nextSlot(graph, 'cond'));
        addEdge('cond', 'out', 'q0', G.nextSlot(graph, 'q0'));
      } else {
        addEdge('start', 'out', 'q' + i, G.nextSlot(graph, 'q' + i));
      }
    }
    for (let i = 0; i < 98; i += 1) {
      const logic = 'l' + i;
      addEdge('q' + ((2 * i) % 32), 'selected.easy', logic, G.nextSlot(graph, logic));
      addEdge('q' + ((2 * i + 1) % 32), 'selected.strong', logic, G.nextSlot(graph, logic));
}
    /* 68：前 68 个门 → target[i]；103：再按固定公式补齐到 400 边
       （v6 的 104 减 1：多出的 start→condition 边占掉了极限图的一条边预算）。 */
    for (let i = 0; i < 68; i += 1) {
      addEdge('l' + i, 'out', 't' + i, G.nextSlot(graph, 't' + i));
}
    for (let i = 0; i < 103; i += 1) {
      const target = 't' + ((7 * i + 1) % 68);
      addEdge('l' + (i % 98), 'out', target, G.nextSlot(graph, target));
}
    return {
      kind: 'sr-routing-graph', version: 7, name: '极限图 200 节点 / 400 边',
      root_token_id: 0, enabled: false, default: false,
      timezone: 'Asia/Shanghai', sticky: { enabled: false, ttl_seconds: 1800 }, root: graph,
      backends: runtime.backends,
      jev: runtime.jev,
      jev_window: runtime.jev_window,
      time_periods: runtime.time_periods
};

});
  assert.equal(doc.root.nodes.length, 200, 'generator did not make 200 nodes');
  assert.equal(doc.root.edges.length, 400, 'generator did not make 400 edges');

  await setImportPayload(doc, 'extreme-200-400.json');
  await waitFor(async () => {
    const { app, store } = await import('/console/routing/app.js');
    return (app.graph.nodes.length === 200 &&
    app.graph.edges.length === 400);
}, null, { timeout: 20000 });
  await page.waitForFunction(() =>
    document.querySelectorAll('#cvStage [data-node-id]').length === 200 &&
    document.querySelectorAll('#cvEdges path.rtc-edge').length === 400, null, { timeout: 20000 });

  const counts = await page.evaluate(async () => {
    const { app, store } = await import('/console/routing/app.js');

    const graph = app.graph;
    const byType = {};
    graph.nodes.forEach(node => { byType[node.type] = (byType[node.type] || 0) + 1; });
    return {
      byType,
      nodes: graph.nodes.length,
      edges: graph.edges.length,
      startOut: graph.edges.filter(edge => edge.source === 'start').length,
      questionIn: graph.edges.filter(edge => edge.target.charAt(0) === 'q').length,
      logicIn: graph.edges.filter(edge => edge.target.charAt(0) === 'l').length,
      targetIn: graph.edges.filter(edge => edge.target.charAt(0) === 't').length,
      domNodes: document.querySelectorAll('#cvStage [data-node-id]').length,
      domEdges: document.querySelectorAll('#cvEdges path.rtc-edge').length,
      logicInputs: graph.nodes.filter(node => node.type === 'logic').map(node => ({
        id: node.id,
        inputs: graph.edges.filter(edge => edge.target === node.id).length
})),
      hard: app.issues.filter(issue => issue.level !== 'hint').map(issue => issue.code),
      limit: app.issues.filter(issue => issue.code === 'limit_exceeded').length,
      priorities: graph.nodes.filter(node => node.type === 'target')
        .map(node => node.priority).sort((a, b) => a - b),
      fallbacks: [graph.error_fallback]
};

});
  assert.deepEqual(counts.byType, { start: 1, condition: 1, question: 32, logic: 98, target: 68 });
  assert.equal(counts.nodes, 200);
  assert.equal(counts.edges, 400);
  assert.equal(counts.startOut, 32);
  assert.equal(counts.questionIn, 32);
  assert.equal(counts.logicIn, 196);
  /* 不只看总数：每个 OR 门必须恰好 2 条输入，生成器的取模错误不会被 196 掩盖。 */
  assert.equal(counts.logicInputs.length, 98);
  const wrongGates = counts.logicInputs.filter(gate => gate.inputs !== 2);
  assert.deepEqual(wrongGates, [],
    'OR gates with a slot count other than 2: ' + JSON.stringify(wrongGates.slice(0, 5)));
  assert.equal(counts.targetIn, 171);
  assert.equal(counts.domNodes, 200, 'the DOM did not render 200 node cards');
  assert.equal(counts.domEdges, 400, 'the DOM did not render 400 edge paths');
  assert.equal(counts.limit, 0, 'the 200/400 graph reported limit_exceeded');
  assert.deepEqual(counts.hard, [], 'the extreme graph failed structural validation');
  assert.deepEqual(counts.priorities, Array.from({ length: 68 }, (_, index) => index + 1));
  assert.deepEqual(counts.fallbacks, ['t67']);

  /* 平移 / 滚轮缩放 / fit 仍有响应；不设置任何未经验证的帧率指标。 */
  const center = await page.evaluate(async () => {
    const { app, store } = await import('/console/routing/app.js');

    const stage = document.getElementById('cvStage').getBoundingClientRect();
    const area = app.kit.safeArea(20);
    return { x: stage.left + area.x + area.w / 2, y: stage.top + area.y + area.h / 2 };

});
  const viewport = await page.evaluate(async () => {
    const { app, store } = await import('/console/routing/app.js');
    return (app.kit.getViewport());
});
  await page.mouse.move(center.x, center.y);
  await page.mouse.down({ button: 'middle' });
  await page.mouse.move(center.x + 44, center.y + 26, { steps: 6 });
  await page.mouse.up({ button: 'middle' });
  const panned = await page.evaluate(async () => {
    const { app, store } = await import('/console/routing/app.js');
    return (app.kit.getViewport());
});
  assert.ok(Math.abs((panned.tx - viewport.tx) - 44) < 2, 'extreme graph ignored a pan');
  assert.ok(Math.abs((panned.ty - viewport.ty) - 26) < 2, 'extreme graph ignored a pan');
  const labelBefore = await page.locator('#cvZoomLabel').textContent();
  await page.mouse.move(center.x, center.y);
  await page.mouse.wheel(0, -240);
  await page.waitForFunction(previous => document.querySelector('#cvZoomLabel').textContent !== previous,
    labelBefore, { timeout: 3000 });
  const zoomed = await page.evaluate(async () => {
    const { app, store } = await import('/console/routing/app.js');
    return (app.kit.getViewport());
});
  assert.ok(zoomed.k > panned.k, 'wheel zoom did not react on the extreme graph');
  await page.locator('[data-act="zoom-fit"]').click();
  await waitFor(async () => {
    const { app, store } = await import('/console/routing/app.js');

    const current = app.kit.getViewport();
    return Number.isFinite(current.tx) && Number.isFinite(current.ty) && current.k > 0;

}, null, { timeout: 3000 });
  const fitted = await page.evaluate(async () => {
    const { app, store } = await import('/console/routing/app.js');
    return (({
    viewport: app.kit.getViewport(),
}));
});
  assert.equal(Math.round(fitted.viewport.k * 1000), Math.round(MIN_K * 1000),
    'the 200-node graph should clamp fit at the minimum zoom');
  await page.locator('[data-act="zoom-reset"]').click();
  await page.waitForFunction(() => document.querySelector('#cvZoomLabel').textContent === '100%');
  await screenshot('extreme-200-400.png');
});

test('condition-only-question-is-valid', async () => {
  await ensureBaselineTree();
  await openCanvas();
  assert.ok(BASELINE_RUNTIME, 'bootstrap did not capture the baseline runtime');
  /* 严格自包含：导入文档必须自带四字段；这份图会真的启用并 /admin/try，
     所以用 QA 基线的 mock 快照（而不是仓库示例的 127.0.0.1 端点）。 */
  const doc = Object.assign({
    kind: 'sr-routing-graph',
    version: 7,
    root_token_id: 9, enabled: false, default: false,
    name: '条件可达性图',
    timezone: 'Asia/Shanghai',
    sticky: { enabled: false, ttl_seconds: 1800 },
    root: {
      id: 'root',
      type: 'graph',
      nodes: [
        { id: 'start', type: 'start' },
        { id: 'cond-gate', type: 'condition', source: 'text', contains_any: ['故障'] },
        {
          id: 'cond-q', type: 'question', question_type: 'choice',
          instructions: '仅由第 0 阶段条件节点触发的问题。',
          options: [
            { key: 'easy', label: '轻量', capability: '简单问答' },
            { key: 'strong', label: '增强', capability: '复杂分析' }
          ]
},
        { id: 'target-cond', type: 'target', models: [{ model: 'qwen3-8b' }], priority: 1 }
      ],
      edges: [
        /* v7 单根：condition 不再是根，必须由 start 喂入；问题仍只由条件节点触发。 */
        {
          id: 'e-start-cond-gate', source: 'start', source_port: 'out',
          target: 'cond-gate', target_port: 'in_1', condition: null
},
        {
          id: 'e-cond-q', source: 'cond-gate', source_port: 'out',
          target: 'cond-q', target_port: 'in_1', condition: null
},
        {
          id: 'e-q-target', source: 'cond-q', source_port: 'selected.easy',
          target: 'target-cond', target_port: 'in_1', condition: null
}
      ],
      error_fallback: 'target-cond'
}
}, JSON.parse(JSON.stringify(BASELINE_RUNTIME)));
  /* 新建未启用的组再导入：保存走 POST /admin/trees，不会覆盖已启用的基线组。 */
  await clickCanvasAction('cvNewTree');
  await waitFor(async () => {
    const { app, store } = await import('/console/routing/app.js');
    return (app.saved === null && app.graph.nodes.length === 2);
});
  await setImportPayload(doc, 'condition-only.json');
  await waitFor(async () => {
    const { app, store } = await import('/console/routing/app.js');
    return (app.graph.nodes.length === 4 && app.graph.edges.length === 3);
});
  const imported = await page.evaluate(async () => {
    const { app, store } = await import('/console/routing/app.js');
    return (({
    hard: app.issues.filter(issue => issue.level !== 'hint').map(issue => issue.code),
    questionSources: app.graph.edges
      .filter(edge => edge.target === 'cond-q').map(edge => edge.source),
    startOut: app.graph.edges.filter(edge => edge.source === 'start').length,
    startTargets: app.graph.edges.filter(edge => edge.source === 'start').map(edge => edge.target)
}));
});
  assert.deepEqual(imported.hard, [], 'condition-only reachability was rejected by the client validator');
  assert.deepEqual(imported.questionSources, ['cond-gate'],
    'the fixture question must be fed by the condition node only');
  assert.equal(imported.startOut, 1,
    'v7 单根：start 必须且只能把流程喂给条件节点');
  assert.deepEqual(imported.startTargets, ['cond-gate'],
    'the fixture start edge must feed the condition, so the question stays condition-only');

  await saveNow();
  const treeId = await page.evaluate(async () => {
    const { app, store } = await import('/console/routing/app.js');
    return (app.treeId);
});
  const saved = await serverTree(treeId);
  assert.equal(saved.enabled, false);
  assert.equal(saved.root.nodes.length, 4);
  assert.equal(saved.root.edges.length, 3);
  /* 落盘文档必须真的带上 start→condition 边（不只是本地草稿里有）。 */
  const persistedStartEdge = saved.root.edges.find(edge => edge.source === 'start');
  assert.ok(persistedStartEdge, 'the saved document lost the start → condition edge');
  assert.equal(persistedStartEdge.target, 'cond-gate');
  assert.equal(persistedStartEdge.target_port, 'in_1');
  assert.equal(persistedStartEdge.condition, null);
  assert.match(saved.tree_revision, /^[0-9a-f]{64}$/);
  assert.equal(saved.root.error_fallback, 'target-cond');

  /* 只由第 0 阶段条件触发的问题也必须能被真链路执行：启用后走 /admin/try。
     严格 try DTO 必须带完整 request_facts（该图不引用事实，取 false 向量）。 */
  await api('POST', '/admin/trees/' + encodeURIComponent(treeId) + '/enable');
  const tried = await api('POST', '/admin/try', {
    tree_id: treeId,
    text: '10kV 线路故障，请安排抢修。',
    now: S1_NOW,
    request_facts: { has_tool_history: false },
});
  assert.deepEqual(tried.request_facts, { has_tool_history: false },
    'the live try response did not echo the complete request facts');
  assert.equal(tried.outcome.type, 'hit', 'a condition-only question did not route');
  assert.equal(tried.outcome.target_id, 'target-cond',
    'the condition-only question did not reach its selected.easy target');
  assert.equal(tried.outcome.waves.length, 1, 'the condition-only graph needed more than one wave');
  await ensureBaselineTree();
});

test('layout-persists-across-save-and-reload', async () => {
  const baseline = await ensureBaselineTree();
  await openCanvas();
  const moved = await dragNodeBy('start', 54, 32);
  await saveNow();
  const saved = await page.evaluate(async () => {
    const { app, store } = await import('/console/routing/app.js');
    return (({
    revision: app.tree.tree_revision,
    positions: Object.fromEntries(app.graph.nodes.map(node =>
      [node.id, { x: node.position.x, y: node.position.y }]))
}));
});
  assert.equal(saved.revision, baseline.tree_revision, 'a layout-only save changed the revision');

  await page.reload();
  await page.waitForSelector('#cvStage [data-node-id]', { timeout: 20000 });
  await waitFor(async () => {
    const { app, store } = await import('/console/routing/app.js');
    return (app && app.booted && app.kit);
});
  await waitFor(async () => {
    const { app, store } = await import('/console/routing/app.js');
    return (app.changeKind === 'clean');
});
  const after = await page.evaluate(async () => {
    const { app, store } = await import('/console/routing/app.js');
    return (({
    revision: app.tree.tree_revision,
    kind: app.kind(),
    state: document.getElementById('cvLifecycle').dataset.state,
    positions: Object.fromEntries(app.graph.nodes.map(node =>
      [node.id, { x: node.position.x, y: node.position.y }]))
}));
});
  assert.equal(after.revision, saved.revision, 'reload changed the tree revision');
  assert.equal(after.kind, 'clean');
  assert.equal(after.state, 'running');
  Object.keys(saved.positions).forEach(id => {
    assert.ok(after.positions[id], `${id} disappeared after reload`);
    assert.ok(Math.abs(after.positions[id].x - saved.positions[id].x) < 0.01, `${id} X moved after reload`);
    assert.ok(Math.abs(after.positions[id].y - saved.positions[id].y) < 0.01, `${id} Y moved after reload`);
});
  assert.ok(Math.abs(after.positions.start.x - moved.x) < 0.01, 'the dragged layout was not persisted');
});

test('Task 14 · a malformed v7 import with non-array fields is rejected before applying', async () => {
  await ensureBaselineTree();
  await openCanvas();
  const draftOf = () => page.evaluate(async () => {
    const { app, store } = await import('/console/routing/app.js');
    return (({
    nodes: app.graph.nodes.map(node => node.id),
    edges: app.graph.edges.map(edge => edge.id),
    models: app.graph.nodes.find(node => node.type === 'target').models,
    kind: app.kind()
}));
});
  const kept = await draftOf();
  await clearToasts();

  /* models: 5 曾在 cards.js 里直接 .map 崩溃：parseImport 必须在应用前拒绝。 */
  const malformed = JSON.parse(JSON.stringify(EXAMPLE_ROOT));
  malformed.nodes.find(node => node.type === 'target').models = 5;
  const probe = await page.evaluate(async payload => {
    const RTDocument = await import('/console/routing/document.js');

    const result = RTDocument.parseImport(JSON.stringify(payload));
    return {
      ok: result.ok,
      error: result.error,
      codes: (result.issues || []).map(issue => issue.code),
      zh: (result.issues || []).map(issue => issue.zh).join(' '),
      reason: ((result.issues || []).find(issue => issue.code === 'graph_parse_error') || {}).zh || ''
};

}, strictDocument({
    name: '非法 models',
    timezone: BASELINE.timezone, sticky: BASELINE.sticky, root: malformed
}));
  assert.equal(probe.ok, false, 'parseImport accepted a non-array models field');
  assert.ok(probe.codes.includes('graph_parse_error'), 'missing graph_parse_error issue');
  assert.match(probe.zh, /models/);

  await clearToasts();
  await setImportPayload(strictDocument({
    name: '非法 models',
    timezone: BASELINE.timezone, sticky: BASELINE.sticky, root: malformed
}), 'malformed-models.json');
  /* 被拒文件不得只报「1 个校验问题」：必须点名非数组的 models 字段。 */
  await expectImportReason(probe.reason);
  assert.deepEqual(await draftOf(), kept, 'a rejected malformed v7 import changed the draft');
  assert.equal(await page.evaluate(async () => {
    const { app, store } = await import('/console/routing/app.js');
    return (app.issues.every(issue => issue.level === 'hint'));
}), true,
    'the rejected file leaked hard issues into the current draft validation bar');
});

test('Task 14 · the only start node cannot be deleted', async () => {
  await ensureBaselineTree();
  await openCanvas();
  await clearToasts();
  await clickNode('start');
  await waitFor(async () => {
    const { app, store } = await import('/console/routing/app.js');
    return (app.kit.getSelection().kind === 'node' &&
    app.kit.getSelection().id === 'start');
});
  const before = await page.evaluate(async () => {
    const { app, store } = await import('/console/routing/app.js');
    return (({
    nodes: app.graph.nodes.length,
    undo: store.canUndo
}));
});
  await page.keyboard.press('Delete');
  await waitToastIncludes(await page.evaluate(async () => {
    const { setLang, t, tf } = await import('/console/i18n.js');
    return (t('cv.deleteStartBlocked'));
}));
  assert.equal(await page.evaluate(() => document.getElementById('cvDeleteModal').hidden), true,
    'the delete dialog opened for the start node');
  assert.deepEqual(await page.evaluate(async () => {
    const { app, store } = await import('/console/routing/app.js');
    return (({
    nodes: app.graph.nodes.length,
    hasStart: app.graph.nodes.some(node => node.id === 'start'),
    undo: store.canUndo
}));
}), { nodes: before.nodes, hasStart: true, undo: before.undo },
  'a start-node delete mutated the draft or pushed history');

  /* 检查器删除按钮走同一个 requestDelete 守卫。 */
  await clearToasts();
  await waitInspectorBranch('node', 'start');
  await page.locator('#cvInspectorBody [data-act="ins-delete-node"]').click();
  await waitToastIncludes(await page.evaluate(async () => {
    const { setLang, t, tf } = await import('/console/i18n.js');
    return (t('cv.deleteStartBlocked'));
}));
  assert.equal(await page.evaluate(() => document.getElementById('cvDeleteModal').hidden), true,
    'the inspector delete button opened the dialog for the start node');
});

test('Task 14 · an in-flight save is busy, blocks switching and discards a stale envelope', async () => {
  await ensureBaselineTree();
  await openCanvas();
  await dragNodeBy('start', 22, 12);
  let release = null;
  const gate = new Promise(resolve => { release = resolve; });
  const matcher = url => url.pathname === '/admin/trees/' + TREE_ID;
  await page.route(matcher, async route => { await gate; await route.continue(); });
  try {
    await clickCanvasAction('cvSave');
    await waitFor(async () => {
    const { app, store } = await import('/console/routing/app.js');
    return (app.saving === true);
}, null, { timeout: 5000 });
    const busy = await page.evaluate(async () => {
    const { app, store } = await import('/console/routing/app.js');
const { setLang, t, tf } = await import('/console/i18n.js');
    return (({
      saving: app.saving,
      disabled: document.getElementById('cvSave').disabled,
      ariaBusy: document.getElementById('cvSave').getAttribute('aria-busy'),
      label: document.querySelector('#cvSave span[data-i18n]').textContent,
      expectedLabel: t('cv.saving'),
      newDisabled: document.getElementById('cvNewTree').disabled,
      importDisabled: document.getElementById('cvImport').disabled,
      primaryBusy: document.getElementById('cvEnable').getAttribute('aria-busy'),
      primaryDisabled: document.getElementById('cvEnable').disabled,
      primaryLabel: document.getElementById('cvEnableLabel').textContent,
      expectedSaving: t('cv.saving')
}));
});
    assert.equal(busy.saving, true);
    assert.equal(busy.disabled, true, 'the save button stayed enabled while saving');
    assert.equal(busy.ariaBusy, 'true', 'the save button did not expose aria-busy');
    assert.equal(busy.label, busy.expectedLabel, 'the save button did not show the busy label');
    assert.equal(busy.newDisabled, true, 'New stayed enabled while saving');
    assert.equal(busy.importDisabled, true, 'Import stayed enabled while saving');
    assert.equal(busy.primaryBusy, 'true', 'the primary action did not expose aria-busy while saving');
    assert.equal(busy.primaryDisabled, true, 'the primary action stayed enabled while saving');
    assert.equal(busy.primaryLabel, busy.expectedSaving, 'the primary action did not show the busy label');

    /* 保存回包落地前切换草稿必须被拒绝。 */
    const switched = await page.evaluate(async () => {
    const { app, store } = await import('/console/routing/app.js');
    return (app.selectTree('other-tree'));
});
    assert.equal(switched, false, 'selectTree allowed a switch while saving');
    assert.equal(await page.evaluate(async () => {
    const { app, store } = await import('/console/routing/app.js');
    return (app.lastToast);
}),
      await page.evaluate(async () => {
    const { setLang, t, tf } = await import('/console/i18n.js');
    return (t('cv.toastSavingBlocked'));
}));

    /* 即使有代码绕过 selectTree 直接 loadTree，旧回包也不能写进新草稿。 */
    const raced = await page.evaluate(async () => {
    const { app, store } = await import('/console/routing/app.js');
const RTDocument = await import('/console/routing/document.js');

      const other = RTDocument.createMinimalTree('qwen3-8b', app.tree.runtime);
      other.id = 'stale-race';
      other.name = 'raced tree';
      app.loadTree(other, true);
      return { id: app.treeId, name: app.tree.name };

});
    assert.deepEqual(raced, { id: 'stale-race', name: 'raced tree' });
    release();
    await waitFor(async () => {
    const { app, store } = await import('/console/routing/app.js');
    return (app.saving === false);
}, null, { timeout: 8000 });
    const after = await page.evaluate(async () => {
    const { app, store } = await import('/console/routing/app.js');
    return (({
      id: app.treeId,
      name: app.tree.name,
      revision: app.tree.tree_revision || '',
      savedId: app.saved && app.saved.id
}));
});
    assert.deepEqual(after, { id: 'stale-race', name: 'raced tree', revision: '', savedId: 'stale-race' },
      'a stale save envelope was applied to the freshly loaded draft');
} finally {
    release();
}
  await page.unroute(matcher);
  await ensureBaselineTree();
});

test('Task 8 · out-of-order tree switches keep the newest selection', async () => {
  await ensureBaselineTree();
  await openCanvas();
  const baseline = await serverTree(TREE_ID);
  const treeFor = (id, name) => Object.assign({}, JSON.parse(JSON.stringify(baseline)), { id, name });
  const OLD_ID = 'qa-switch-old';
  const NEW_ID = 'qa-switch-new';
  const matcher = url => url.pathname === '/admin/trees/' + OLD_ID ||
    url.pathname === '/admin/trees/' + NEW_ID;
  const pending = [];
  await page.route(matcher, async route => {
    if (route.request().method() !== 'GET') { await route.continue(); return; }
    pending.push({
      id: decodeURIComponent(route.request().url().split('/').pop()),
      route: route,
      done: false
    });
  });
  try {
    await page.evaluate(async ids => {
      const { app } = await import('/console/routing/app.js');
      /* 不 await：两次选择必须同时在途，才能制造逆序回包。 */
      window.__switchRace = [app.selectTree(ids[0]), app.selectTree(ids[1])];
    }, [OLD_ID, NEW_ID]);
    const deadline = Date.now() + 5000;
    while (pending.length < 2 && Date.now() < deadline) {
      await new Promise(resolve => setTimeout(resolve, 25));
    }
    assert.deepEqual(pending.map(item => item.id), [OLD_ID, NEW_ID],
      'the two tree switches were not issued in order');

    /* 新选择先回包，旧选择后回包：旧回包必须被 loadSeq 丢弃。 */
    await pending[1].route.fulfill({
      status: 200,
      contentType: 'application/json',
      body: JSON.stringify({ tree: treeFor(NEW_ID, 'newer selection') })
    });
    pending[1].done = true;
    await waitFor(async id => {
      const { app } = await import('/console/routing/app.js');
      return app.treeId === id;
    }, NEW_ID, { timeout: 5000 });
    await pending[0].route.fulfill({
      status: 200,
      contentType: 'application/json',
      body: JSON.stringify({ tree: treeFor(OLD_ID, 'older selection') })
    });
    pending[0].done = true;

    const results = await page.evaluate(async () => {
      const values = await Promise.all(window.__switchRace);
      delete window.__switchRace;
      return values;
    });
    const after = await page.evaluate(async () => {
      const { app } = await import('/console/routing/app.js');
      return { id: app.treeId, name: app.tree.name };
    });
    assert.deepEqual(results, [false, true],
      'a stale tree switch did not report itself as discarded');
    assert.deepEqual(after, { id: NEW_ID, name: 'newer selection' },
      'a slower older tree response overwrote the newer selection');
  } finally {
    for (const item of pending) {
      if (item.done) continue;
      item.done = true;
      try { await item.route.abort(); } catch (error) { /* already gone */ }
    }
    await page.unroute(matcher);
    await ensureBaselineTree();
    await openCanvas();
  }
});

test('Task 8 · a tree switch that loses to an import of the example document is discarded', async () => {
  await ensureBaselineTree();
  await openCanvas();
  const baseline = await serverTree(TREE_ID);
  const STALE_ID = 'qa-example-import-stale';
  const matcher = url => url.pathname === '/admin/trees/' + STALE_ID;
  let pending = null;
  await page.route(matcher, route => {
    if (route.request().method() !== 'GET') return route.continue();
    pending = route;
  });
  try {
    await page.evaluate(async id => {
      const { app } = await import('/console/routing/app.js');
      window.__exampleImportRace = app.selectTree(id);
    }, STALE_ID);
    const deadline = Date.now() + 5000;
    while (!pending && Date.now() < deadline) await new Promise(resolve => setTimeout(resolve, 25));
    assert.ok(pending, 'the tree switch GET was not issued');

    /* 基线草稿是 clean 的：导入不弹丢弃确认，直接在文件选择器里放示例文档。
       导入同样整图替换并在应用前 bump loadSeq（applyImport）。 */
    const chooser = page.waitForEvent('filechooser');
    await clickCanvasAction('cvImport');
    await (await chooser).setFiles({
      name: 'example-graph.json',
      mimeType: 'application/json',
      buffer: Buffer.from(JSON.stringify(EXAMPLE))
    });
    await waitFor(async expected => {
      const { app } = await import('/console/routing/app.js');
      const node = app.graph && app.graph.nodes.find(item => item.id === 'start');
      /* 示例文档自带 local runtime：相对已保存的 mock 基线是 behavior dirty。 */
      return app.treeId === expected.id && app.tree.name === expected.name &&
        app.kind() === 'behavior' && !!node &&
        node.position.x === expected.start.x && node.position.y === expected.start.y;
    }, { id: TREE_ID, name: EXAMPLE.name, start: EXAMPLE_START }, { timeout: 8000 });

    /* 导入已落地，旧 switch 的回包现在才到：必须被 loadSeq 丢弃。 */
    const stale = Object.assign(JSON.parse(JSON.stringify(baseline)), {
      id: STALE_ID,
      name: 'stale example response'
    });
    await pending.fulfill({
      status: 200,
      contentType: 'application/json',
      body: JSON.stringify({ tree: stale })
    });
    pending = null;
    const results = await page.evaluate(async () => {
      const value = await window.__exampleImportRace;
      delete window.__exampleImportRace;
      return [value];
    });
    assert.deepEqual(results, [false],
      'a switch that lost to an example document import did not report itself as discarded');
    const after = await page.evaluate(async () => {
      const { app } = await import('/console/routing/app.js');
      const node = app.graph.nodes.find(item => item.id === 'start');
      return {
        id: app.treeId,
        name: app.tree.name,
        kind: app.kind(),
        nodes: app.graph.nodes.length,
        edges: app.graph.edges.length,
        start: { x: node.position.x, y: node.position.y }
      };
    });
    assert.deepEqual(after, {
      id: TREE_ID,
      name: EXAMPLE.name,
      kind: 'behavior',
      nodes: EXAMPLE_NODES,
      edges: EXAMPLE_EDGES,
      start: EXAMPLE_START
    }, 'a stale tree switch overwrote the imported example graph');
  } finally {
    if (pending) {
      try { await pending.abort(); } catch (error) { /* already gone */ }
    }
    await page.unroute(matcher);
    await ensureBaselineTree();
    await openCanvas();
  }
});

test('Task 8 · a tree switch that loses to Import is discarded', async () => {
  await ensureBaselineTree();
  await openCanvas();
  const baseline = await serverTree(TREE_ID);
  const source = JSON.parse((await exportViaUi()).text);
  source.name = 'import beats stale switch';
  const STALE_ID = 'qa-import-stale';
  const matcher = url => url.pathname === '/admin/trees/' + STALE_ID;
  let pending = null;
  await page.route(matcher, route => {
    if (route.request().method() !== 'GET') return route.continue();
    pending = route;
  });
  try {
    await page.evaluate(async id => {
      const { app } = await import('/console/routing/app.js');
      window.__importRace = app.selectTree(id);
    }, STALE_ID);
    const deadline = Date.now() + 5000;
    while (!pending && Date.now() < deadline) await new Promise(resolve => setTimeout(resolve, 25));
    assert.ok(pending, 'the tree switch GET was not issued');

    await setImportPayload(source, 'import-race.json');
    await waitFor(async name => {
      const { app } = await import('/console/routing/app.js');
      return app.tree.name === name;
    }, source.name, { timeout: 8000 });

    const stale = Object.assign(JSON.parse(JSON.stringify(baseline)), {
      id: STALE_ID,
      name: 'stale import response'
    });
    await pending.fulfill({
      status: 200,
      contentType: 'application/json',
      body: JSON.stringify({ tree: stale })
    });
    pending = null;
    const results = await page.evaluate(async () => {
      const value = await window.__importRace;
      delete window.__importRace;
      return [value];
    });
    assert.deepEqual(results, [false],
      'a switch that lost to an import did not report itself as discarded');
    const after = await page.evaluate(async () => {
      const { app } = await import('/console/routing/app.js');
      return {
        id: app.treeId,
        name: app.tree.name,
        nodes: app.graph.nodes.length,
        edges: app.graph.edges.length
      };
    });
    assert.deepEqual(after, {
      id: TREE_ID,
      name: source.name,
      nodes: EXAMPLE_NODES,
      edges: EXAMPLE_EDGES
    }, 'a stale tree switch overwrote the imported graph');
  } finally {
    if (pending) {
      try { await pending.abort(); } catch (error) { /* already gone */ }
    }
    await page.unroute(matcher);
    await ensureBaselineTree();
    await openCanvas();
  }
});

test('Task 8 · a stale tree switch failure stays silent', async () => {
  await ensureBaselineTree();
  await openCanvas();
  const source = JSON.parse((await exportViaUi()).text);
  source.name = 'import wins over stale failure';
  const STALE_ID = 'qa-stale-fail';
  const matcher = url => url.pathname === '/admin/trees/' + STALE_ID;
  let pending = null;
  await page.route(matcher, route => {
    if (route.request().method() !== 'GET') return route.continue();
    pending = route;
  });
  const loadFailPrefix = await page.evaluate(async () => {
    const { t } = await import('/console/i18n.js');
    return t('cv.toastLoadFail').split('{err}')[0];
  });
  expectHttpStatusError({ url: new RegExp('/admin/trees/' + STALE_ID + '$'), status: /500/ });
  try {
    await page.evaluate(async id => {
      const { app } = await import('/console/routing/app.js');
      window.__staleFail = app.selectTree(id);
    }, STALE_ID);
    const deadline = Date.now() + 5000;
    while (!pending && Date.now() < deadline) await new Promise(resolve => setTimeout(resolve, 25));
    assert.ok(pending, 'the tree switch GET was not issued');

    await setImportPayload(source, 'import-stale-fail.json');
    await waitFor(async name => {
      const { app } = await import('/console/routing/app.js');
      return app.tree.name === name;
    }, source.name, { timeout: 8000 });

    await clearToasts();
    await pending.fulfill({
      status: 500,
      contentType: 'application/json',
      body: JSON.stringify({ detail: 'stale switch must stay silent' })
    });
    pending = null;
    const results = await page.evaluate(async () => {
      const value = await window.__staleFail;
      delete window.__staleFail;
      return [value];
    });
    assert.deepEqual(results, [false],
      'a stale tree switch failure did not report itself as discarded');
    assert.equal((await toastText()).includes(loadFailPrefix), false,
      'a stale tree switch failure still showed a load-error toast');
    assert.equal(await page.evaluate(async () => {
      const { app } = await import('/console/routing/app.js');
      return app.tree.name;
    }), source.name, 'a stale tree switch failure mutated the imported draft');
  } finally {
    if (pending) {
      try { await pending.abort(); } catch (error) { /* already gone */ }
    }
    await page.unroute(matcher);
    resetExpectedHttpStatusErrors();
    await ensureBaselineTree();
    await openCanvas();
  }
});

test('Task 8 · cancelling New keeps an in-flight tree switch', async () => {
  await ensureBaselineTree();
  await openCanvas();
  /* 需要 dirty 草稿，New 才会弹丢弃确认框。 */
  await dragNodeBy('start', 24, 14);
  const baseline = await serverTree(TREE_ID);
  const RACE_ID = 'qa-new-cancel';
  const matcher = url => url.pathname === '/admin/trees/' + RACE_ID;
  let pending = null;
  await page.route(matcher, route => {
    if (route.request().method() !== 'GET') return route.continue();
    pending = route;
  });
  try {
    await page.evaluate(async id => {
      const { app } = await import('/console/routing/app.js');
      window.__newCancelRace = app.selectTree(id);
    }, RACE_ID);
    await waitConfirmDialog();
    await page.locator('#cvConfirmBody [data-act="confirm-discard"]').click();
    const deadline = Date.now() + 5000;
    while (!pending && Date.now() < deadline) await new Promise(resolve => setTimeout(resolve, 25));
    assert.ok(pending, 'the tree switch GET was not issued');

    /* 取消 New 不能动 loadSeq：在途 switch 仍是用户最后一次有效选择。 */
    await clickCanvasAction('cvNewTree');
    const dialog = await waitConfirmDialog();
    assert.ok(dialog.length > 0, 'New did not ask before replacing the dirty draft');
    await page.locator('#cvConfirmBody [data-act="confirm-cancel"]').click();
    await page.waitForFunction(() => document.getElementById('cvConfirmModal').hidden);

    const selection = Object.assign(JSON.parse(JSON.stringify(baseline)), {
      id: RACE_ID,
      name: 'cancel-safe selection'
    });
    await pending.fulfill({
      status: 200,
      contentType: 'application/json',
      body: JSON.stringify({ tree: selection })
    });
    pending = null;
    const results = await page.evaluate(async () => {
      const value = await window.__newCancelRace;
      delete window.__newCancelRace;
      return [value];
    });
    assert.deepEqual(results, [true],
      'cancelling New invalidated an in-flight tree switch');
    const after = await page.evaluate(async () => {
      const { app } = await import('/console/routing/app.js');
      return { id: app.treeId, name: app.tree.name };
    });
    assert.deepEqual(after, { id: RACE_ID, name: 'cancel-safe selection' },
      'the in-flight switch did not win after New was cancelled');
  } finally {
    if (pending) {
      try { await pending.abort(); } catch (error) { /* already gone */ }
    }
    await page.unroute(matcher);
    await ensureBaselineTree();
    await openCanvas();
  }
});

test('Task 14 · New and Import stay inert until the canvas is booted', async () => {
  let release = () => {};
  const gate = new Promise(resolve => { release = resolve; });
  const hold = async route => {
    await gate;
    try { await route.continue(); } catch (error) { /* the test already unrouted it */ }
};
  await page.route('**/admin/trees', hold);
  try {
    await page.goto(routerBase + '/console/routing.html');
    await waitFor(async () => {
    const { app, store } = await import('/console/routing/app.js');
    return (app && app.kit && !app.booted);
},
      null, { timeout: 10000 });
    const notReady = await page.evaluate(async () => {
    const { setLang, t, tf } = await import('/console/i18n.js');
    return (t('cv.toastNotReady'));
});
    for (const id of ['cvNewTree', 'cvImport']) {
      await clearToasts();
      await clickCanvasAction(id);
      await waitToastIncludes(notReady);
      assert.equal(await page.evaluate(async () => {
    const { app, store } = await import('/console/routing/app.js');
    return (app.tree);
}), null,
        `#${id} mutated the draft before boot`);
      assert.equal(await page.evaluate(() => document.getElementById('cvConfirmModal').hidden), true,
        `#${id} opened a confirm dialog before boot`);
}
    /* 早到的 change() 是安全的 false，不 clone(null)、不抛异常。 */
    const changeResult = await page.evaluate(async () => {
    const { app, store } = await import('/console/routing/app.js');
    return (app.change('behavior', () => { throw new Error('mutate must not run before boot'); }));
});
    assert.equal(changeResult, false, 'change() before boot did not return false');
} finally {
    release();
}
  await waitFor(async () => {
    const { app, store } = await import('/console/routing/app.js');
    return (app.booted && app.tree);
}, null, { timeout: 15000 });
  await page.unroute('**/admin/trees');
});

test('7.4-20-responsive-keyboard-and-visual', async () => {
  await ensureBaselineTree();
  await page.setViewportSize({ width: 1440, height: 960 });
  await openCanvas();
  const metrics = () => page.evaluate(() => ({
    scrollWidth: document.documentElement.scrollWidth,
    clientWidth: document.documentElement.clientWidth,
    scrollHeight: document.documentElement.scrollHeight,
    clientHeight: document.documentElement.clientHeight
}));
  let size = await metrics();
  assert.ok(size.scrollWidth <= size.clientWidth + 1,
    `1440 horizontal overflow: ${size.scrollWidth} > ${size.clientWidth}`);
  assert.ok(size.scrollHeight <= size.clientHeight + 1,
    `1440 vertical overflow: ${size.scrollHeight} > ${size.clientHeight}`);
  await screenshot('canvas-default-1440.png');

  /* fit 使用安全区：选中节点不能被节点库/检查器/缩放条/试算台/小地图盖住。 */
  await clickNode('deep-target');
  const fitInfo = await page.evaluate(async () => {
    const { app, store } = await import('/console/routing/app.js');

    app.kit.fit({ padding: 24 });
    const stage = document.getElementById('cvStage').getBoundingClientRect();
    const area = app.kit.safeArea(12);
    const rect = document.querySelector('[data-node-id="deep-target"]').getBoundingClientRect();
    const node = {
      left: rect.left - stage.left,
      top: rect.top - stage.top,
      right: rect.right - stage.left,
      bottom: rect.bottom - stage.top
};
    const overlays = ['cvPalette', 'cvInspector', 'cvZoom', 'cvTryBar', 'cvMinimap']
      .map(id => {
        const el = document.getElementById(id);
        if (!el || el.hidden) return null;
        const box = el.getBoundingClientRect();
        return {
          id, left: box.left, top: box.top,
          right: box.right, bottom: box.bottom
};
}).filter(Boolean);
    return { area, node, selection: app.kit.getSelection(), overlays, stage: { left: stage.left, top: stage.top } };

});
  assert.deepEqual(fitInfo.selection, { kind: 'node', id: 'deep-target' });
  assert.ok(fitInfo.node.left >= fitInfo.area.x - 1 &&
    fitInfo.node.right <= fitInfo.area.x + fitInfo.area.w + 1,
  'fit placed the selected node outside the safe area horizontally');
  assert.ok(fitInfo.node.top >= fitInfo.area.y - 1 &&
    fitInfo.node.bottom <= fitInfo.area.y + fitInfo.area.h + 1,
  'fit placed the selected node outside the safe area vertically');
  const covered = fitInfo.overlays.some(box => {
    const rect = {
      left: fitInfo.stage.left + fitInfo.node.left,
      top: fitInfo.stage.top + fitInfo.node.top,
      right: fitInfo.stage.left + fitInfo.node.right,
      bottom: fitInfo.stage.top + fitInfo.node.bottom
};
    return rect.left < box.right && rect.right > box.left &&
      rect.top < box.bottom && rect.bottom > box.top;
});
  assert.equal(covered, false, 'the selected node is covered by an overlay after fit');

  /* Tab 导航：每个落点都有可见 focus 态。 */
  await page.evaluate(() => {
    if (document.activeElement && document.activeElement.blur) document.activeElement.blur();
});
  const focusStates = [];
  for (let index = 0; index < 6; index += 1) {
    await page.keyboard.press('Tab');
    focusStates.push(await page.evaluate(() => {
      const el = document.activeElement;
      const style = getComputedStyle(el);
      return {
        tag: el.tagName,
        id: el.id,
        focusVisible: el.matches(':focus-visible'),
        outline: style.outlineStyle !== 'none' && style.outlineWidth !== '0px',
        shadow: style.boxShadow !== 'none'
};
}));
}
  focusStates.forEach((state, index) => {
    assert.equal(state.focusVisible, true, `Tab stop ${index} (${state.tag}#${state.id}) is not focus-visible`);
    assert.ok(state.outline || state.shadow,
      `Tab stop ${index} (${state.tag}#${state.id}) has no visible focus state`);
});

  /* 删除确认：焦点入场、Tab 圈定、Esc 关闭并把焦点还给触发按钮。 */
  await clickNode('capability');
  await waitInspectorBranch('node', 'capability');
  await showInspectorTab('adv');
  const trigger = '#cvInspectorBody [data-act="ins-delete-node"]';
  await page.locator(trigger).click();
  await page.waitForFunction(() => !document.getElementById('cvDeleteModal').hidden);
  const initial = await page.evaluate(() => ({
    inside: document.getElementById('cvDeleteBody').contains(document.activeElement),
    act: document.activeElement.dataset ? document.activeElement.dataset.act : ''
}));
  assert.equal(initial.inside, true, 'the delete dialog did not move focus inside');
  assert.equal(initial.act, 'delete-cancel');
  /* 真正的环绕：从 confirm 按 Tab 回到 cancel，从 cancel 按 Shift+Tab 回到
     confirm。只来回按 Tab/Shift+Tab 而不跨过首尾，证明不了焦点陷阱。 */
  await page.keyboard.press('Tab');
  assert.equal(await page.evaluate(() => document.activeElement.dataset.act), 'delete-confirm',
    'Tab from the cancel button did not reach the confirm button');
  await page.keyboard.press('Tab');
  assert.equal(await page.evaluate(() => document.activeElement.dataset.act), 'delete-cancel',
    'Tab from the last control did not wrap forward to the first');
  await page.keyboard.press('Shift+Tab');
  assert.equal(await page.evaluate(() => document.activeElement.dataset.act), 'delete-confirm',
    'Shift+Tab from the first control did not wrap backward to the last');
  await page.keyboard.press('Shift+Tab');
  assert.equal(await page.evaluate(() => document.activeElement.dataset.act), 'delete-cancel');
  for (let index = 0; index < 5; index += 1) {
    await page.keyboard.press('Tab');
    assert.equal(await page.evaluate(() =>
      document.getElementById('cvDeleteBody').contains(document.activeElement)), true,
    'Tab escaped the delete dialog');
    await page.keyboard.press('Shift+Tab');
    assert.equal(await page.evaluate(() =>
      document.getElementById('cvDeleteBody').contains(document.activeElement)), true,
    'Shift+Tab escaped the delete dialog');
}
  await page.keyboard.press('Escape');
  await page.waitForFunction(() => document.getElementById('cvDeleteModal').hidden);
  const restored = await page.evaluate(async () => {
    const { app, store } = await import('/console/routing/app.js');
    return (({
    act: document.activeElement.dataset ? document.activeElement.dataset.act : '',
    insideInspector: document.getElementById('cvInspectorBody').contains(document.activeElement),
    selection: app.kit.getSelection()
}));
});
  assert.equal(restored.act, 'ins-delete-node', 'Esc did not return focus to the delete trigger');
  assert.equal(restored.insideInspector, true);
  assert.deepEqual(restored.selection, { kind: 'node', id: 'capability' });

  /* 1280×800：同一页无水平/垂直溢出，两个面板仍可见。 */
  await page.setViewportSize({ width: 1280, height: 800 });
  await openCanvas();
  size = await metrics();
  assert.ok(size.scrollWidth <= size.clientWidth + 1,
    `1280 horizontal overflow: ${size.scrollWidth} > ${size.clientWidth}`);
  assert.ok(size.scrollHeight <= size.clientHeight + 1,
    `1280 vertical overflow: ${size.scrollHeight} > ${size.clientHeight}`);
  const narrow = await page.evaluate(() => ({
    palette: document.getElementById('cvPalette').getBoundingClientRect().width > 0,
    inspector: document.getElementById('cvInspector').getBoundingClientRect().width > 0,
    zoom: /^\d+%$/.test(document.getElementById('cvZoomLabel').textContent)
}));
  assert.deepEqual(narrow, { palette: true, inspector: true, zoom: true });
  await screenshot('canvas-1280.png');
  await page.setViewportSize({ width: 1440, height: 960 });
});

test('7.4-21-chinese-product-and-actionable-errors', async () => {
  await ensureBaselineTree();
  await openCanvas();
  const language = await page.evaluate(() => ({
    lang: document.documentElement.lang,
    save: document.getElementById('cvSave').textContent.trim(),
    palette: document.querySelector('#cvPalette .rtc-pal-t span').textContent.trim(),
    tryRun: document.getElementById('cvTryRun').textContent.trim(),
    rawKey: /cv\.[a-zA-Z]/.test(document.body.textContent)
}));
  assert.equal(language.lang, 'zh-CN');
  assert.equal(language.rawKey, false, 'the Chinese page leaked raw i18n keys');
  assert.match(language.save, /保存/);
  assert.match(language.palette, /节点/);
  assert.match(language.tryRun, /试算|运行/);

  /* 具体可操作：被占用槽位的拒绝点名「空槽位 / 下一个 in_N」，且不落边。 */
  await clearToasts();
  const before = (await appSnapshot()).edges.length;
  await dragPort('capability', 'prob.easy', { node: 'and-power', port: 'in_1' });
  await waitToastIncludes('空槽位');
  const occupied = await toastText();
  assert.match(occupied, /占用|已连接/);
  assert.match(occupied, /in_N/);
  assert.equal((await appSnapshot()).edges.length, before);

  /* 槽位条件的错误同样具体：文案来自词典、指出阈值非法，且不写回。 */
  const edgeId = 'e-cap-strong-and-power';
  const original = (await edgeOf(edgeId)).condition;
  await openEdgeConditionPop(edgeId);
  await page.locator('#cvCondPop [data-cond-field="value"]').fill('NaN');
  await page.locator('#cvCondPop [data-act="cond-confirm"]').click();
  assert.equal((await page.locator('#cvCondPop [data-cond-error]').textContent()).trim(),
    await page.evaluate(async () => {
    const { setLang, t, tf } = await import('/console/i18n.js');
    return (t('cv.cond.badValue'));
}));
  assert.deepEqual((await edgeOf(edgeId)).condition, original);
  await page.keyboard.press('Escape');
  assert.equal(await page.locator('#cvCondPop').isHidden(), true);

  /* 校验错误带节点/边/槽位定位字段，可直接跳到出问题的位置。 */
  await page.evaluate(async () => {
    const { app, store } = await import('/console/routing/app.js');

    app.change('behavior', tree => {
      tree.root.edges.find(edge => edge.id === 'e-clarify-deep').condition = { op: 'bogus', value: 1 };
});

});
  const issue = await page.evaluate(async () => {
    const { app, store } = await import('/console/routing/app.js');

    const found = app.issues.find(item => item.code === 'numeric_edge_condition_invalid');
    return found ? {
      zh: found.zh, edge: found.edge_id, node: found.node_id, port: found.port
} : null;

});
  assert.ok(issue, 'invalid slot condition produced no located issue');
  assert.match(issue.zh, /算子|阈值|条件/);
  assert.equal(issue.edge, 'e-clarify-deep');
  assert.equal(issue.node, 'deep-target');
  assert.equal(issue.port, 'in_1');
});

test('review-long-instruction-is-clamped-without-overlap', async () => {
  await ensureBaselineTree();
  await openCanvas();
  const long = '你是一个模型路由器。下面是一条用户请求，请根据每个模型的能力说明选择最合适的模型。'.repeat(4);
  await page.evaluate(async text => {
    const { app, store } = await import('/console/routing/app.js');
const RTGraph = await import('/console/routing/graph.js');

    app.change('behavior', tree => {
      RTGraph.findNode(tree.root, 'capability').instructions = text;
});

}, long);
  const metrics = await page.evaluate(() => {
    const card = document.querySelector('[data-node-id="capability"]');
    const instr = card.querySelector('.rtc-instr');
    const inner = instr.querySelector('.rtc-instr-t');
    const slot = card.querySelector('.rtc-slot');
    const cs = getComputedStyle(inner);
    const instrBox = instr.getBoundingClientRect();
    const innerBox = inner.getBoundingClientRect();
    const instrStyle = getComputedStyle(instr);
    return {
      clamp: String(cs.webkitLineClamp || cs.lineClamp || ''),
      overflow: cs.overflow,
      title: instr.getAttribute('title') || '',
      innerH: innerBox.height,
      innerScrollH: inner.scrollHeight,
      lineH: parseFloat(instrStyle.lineHeight),
      instrBottom: instrBox.bottom,
      slotTop: slot ? slot.getBoundingClientRect().top : null
};
});
  assert.equal(metrics.clamp, '2', 'instruction clamp is not two lines');
  assert.equal(metrics.overflow, 'hidden');
  assert.ok(metrics.innerH <= metrics.lineH * 2 + 1,
    `instruction exceeds two lines (${metrics.innerH}px > ${metrics.lineH * 2}px)`);
  assert.ok(metrics.innerScrollH > metrics.innerH,
    'instruction was not actually truncated (no clipped content)');
  assert.ok(metrics.title.length > 66, 'full instruction is not reachable via the title tooltip');
  if (metrics.slotTop != null) {
    assert.ok(metrics.instrBottom <= metrics.slotTop + 0.5,
      'instruction text overlaps the slot row');
}
});

test('review-empty-slots-hidden-until-drag', async () => {
  await ensureBaselineTree();
  await openCanvas();
  const hidden = await page.evaluate(() => {
    const ghosts = Array.from(document.querySelectorAll('#cvNodes .rtc-slot--ghost'));
    return {
      count: ghosts.length,
      visible: ghosts.filter(row => getComputedStyle(row).display !== 'none').length
};
});
  assert.ok(hidden.count > 0, 'test precondition: expected at least one empty slot in the graph');
  assert.equal(hidden.visible, 0, 'empty slots must be hidden at rest');
  const from = await portPoint('capability', 'prob.easy', 'out');
  await page.mouse.move(from.x, from.y);
  await page.mouse.down();
  await page.mouse.move(from.x + 24, from.y + 12, { steps: 4 });
  const during = await page.evaluate(() => {
    const ghosts = Array.from(document.querySelectorAll('#cvNodes .rtc-slot--ghost'));
    return {
      visible: ghosts.filter(row => getComputedStyle(row).display !== 'none').length,
      stage: document.getElementById('cvStage').classList.contains('is-edge-drag')
};
});
  assert.ok(during.stage, 'edge drag state was not set');
  assert.ok(during.visible > 0, 'empty slots were not revealed while dragging an edge');
  await page.mouse.up();
  const after = await page.evaluate(() => ({
    visible: Array.from(document.querySelectorAll('#cvNodes .rtc-slot--ghost'))
      .filter(row => getComputedStyle(row).display !== 'none').length,
    stage: document.getElementById('cvStage').classList.contains('is-edge-drag')
}));
  assert.equal(after.visible, 0, 'empty slots stayed visible after the drag ended');
  assert.equal(after.stage, false, 'edge drag state was not cleared');
});

test('review-slot-limit-import-preserves-draft', async () => {
  await ensureBaselineTree();
  await openCanvas();
  const before = await page.evaluate(async () => {
    const { app, store } = await import('/console/routing/app.js');
    return (({
    nodes: app.graph.nodes.map(node => node.id),
    edges: app.graph.edges.map(edge => [edge.id, edge.target_port]),
    slots: document.querySelectorAll('#cvNodes .rtc-slot').length,
}));
});
  const root = JSON.parse(JSON.stringify(EXAMPLE_ROOT));
  root.edges[0].target_port = 'in_9999';
  const invalidSlotDocument = strictDocument({
    name: '非法槽位',
    timezone: BASELINE.timezone, sticky: BASELINE.sticky, root,
  });
  await clearToasts();
  await setImportPayload(invalidSlotDocument, 'invalid-slot-in-9999.json');
  /* 被拒原因必须点名不存在的槽位，而不是只报校验问题数量。 */
  await expectImportReason(await parseImportReason(invalidSlotDocument));
  const after = await page.evaluate(async () => {
    const { app, store } = await import('/console/routing/app.js');
    return (({
    nodes: app.graph.nodes.map(node => node.id),
    edges: app.graph.edges.map(edge => [edge.id, edge.target_port]),
    slots: document.querySelectorAll('#cvNodes .rtc-slot').length,
}));
});
  assert.deepEqual(after, before, 'invalid slot import replaced the draft or allocated new slot rows');
});

test('review-import-contract-rejects-before-draft-replacement', async () => {
  await ensureBaselineTree();
  await openCanvas();
  const base = await page.evaluate(async () => {
    const RTDocument = await import('/console/routing/document.js');
    const { app } = await import('/console/routing/app.js');
    return (RTDocument.createMinimalTree('qwen3.8-flash-sft', app.tree.runtime));
});
  const kept = await page.evaluate(async () => {
    const { app, store } = await import('/console/routing/app.js');
    return (JSON.stringify(app.tree));
});
  const invalid = [];
  const badType = JSON.parse(JSON.stringify(base));
  badType.root.nodes.push({ id: 'q-review', type: 'question', question_type: 'unsupported', instructions: '非法类型' });
  badType.root.edges.push({
    id: 'e-q-review', source: 'start', source_port: 'out',
    target: 'q-review', target_port: 'in_1', condition: null,
});
  invalid.push(badType);
  const unknown = JSON.parse(JSON.stringify(base));
  unknown.root.legacy = true;
  invalid.push(unknown);
  const badZone = JSON.parse(JSON.stringify(base));
  badZone.timezone = 'Mars/Olympus';
  invalid.push(badZone);

  for (const tree of invalid) {
    await clearToasts();
    const document = Object.assign({
      kind: 'sr-routing-graph', version: 7, name: tree.name,
      root_token_id: 0, enabled: false, default: false,
      timezone: tree.timezone, sticky: tree.sticky, root: tree.root,
}, runtimeDocumentFields(base.runtime));
    await setImportPayload(document, 'invalid-contract.json');
    /* 每种非法契约都要显示它自己的具体原因（未知类型/未知字段/非法时区）。 */
    await expectImportReason(await parseImportReason(document));
    assert.equal(await page.evaluate(async () => {
    const { app, store } = await import('/console/routing/app.js');
    return (JSON.stringify(app.tree));
}), kept);
}
});

test('review-import-envelope-types-preserve-draft', async () => {
  await ensureBaselineTree();
  await openCanvas();
  const base = await page.evaluate(async () => {
    const RTDocument = await import('/console/routing/document.js');
    const { app } = await import('/console/routing/app.js');
    return (RTDocument.createMinimalTree('qwen3.8-flash-sft', app.tree.runtime));
});
  const kept = await page.evaluate(async () => {
    const { app, store } = await import('/console/routing/app.js');
    return (JSON.stringify(app.tree));
});
  const invalid = [];
  const badSticky = JSON.parse(JSON.stringify(base));
  badSticky.sticky.enabled = 'yes';
  invalid.push(badSticky);
  const badTimezone = JSON.parse(JSON.stringify(base));
  badTimezone.timezone = 123;
  invalid.push(badTimezone);

  for (const tree of invalid) {
    await clearToasts();
    const document = Object.assign({
      kind: 'sr-routing-graph', version: 7, name: tree.name,
      root_token_id: 0, enabled: false, default: false,
      timezone: tree.timezone, sticky: tree.sticky, root: tree.root,
}, runtimeDocumentFields(base.runtime));
    await setImportPayload(document, 'invalid-envelope-value.json');
    /* envelope 字段类型非法同样要显示具体原因（sticky.enabled / timezone）。 */
    await expectImportReason(await parseImportReason(document));
    assert.equal(await page.evaluate(async () => {
    const { app, store } = await import('/console/routing/app.js');
    return (JSON.stringify(app.tree));
}), kept);
}
});

test('review-pointer-cancel-restores-node-without-history', async () => {
  await ensureBaselineTree();
  await openCanvas();
  const original = await page.evaluate(async () => {
    const { app, store } = await import('/console/routing/app.js');

    const node = app.graph.nodes.find(item => item.id === 'start');
    return { x: node.position.x, y: node.position.y, kind: app.kind() };

});
  const box = await page.locator('[data-node-id="start"]').boundingBox();
  const point = { x: box.x + box.width / 2, y: box.y + 11 };
  await page.mouse.move(point.x, point.y);
  await page.mouse.down();
  await page.mouse.move(point.x + 70, point.y + 50, { steps: 6 });
  await page.locator('#cvStage').dispatchEvent('pointercancel', {
    pointerId: 1, pointerType: 'mouse', clientX: point.x + 70, clientY: point.y + 50,
});
  await page.mouse.up();
  await waitFor(async expected => {
    const { app, store } = await import('/console/routing/app.js');

    const node = app.graph.nodes.find(item => item.id === 'start');
    return node.position.x === expected.x && node.position.y === expected.y;

}, original);
  const after = await page.evaluate(async () => {
    const { app, store } = await import('/console/routing/app.js');
    return (({
    kind: app.kind(), undo: store.canUndo, redo: store.canRedo,
}));
});
  assert.equal(original.kind, 'clean');
  assert.deepEqual(after, { kind: 'clean', undo: false, redo: false });
});

test('boolean condition guidance is bilingual and has no expected-value syntax', async () => {
  await openCanvas();
  await openIssuesPanel();

  async function guidance() {
    return page.evaluate(() => ({
      legend: document.querySelector('[data-i18n="cv.legendBool"]').textContent.trim(),
      issues: document.getElementById('cvIssues').textContent.replace(/\s+/g, ' ').trim(),
      slotTitle: document.querySelector(
        '#cvNodes [data-node-id="capability"] [data-port][data-port-dir="in"][data-port-id="in_1"]'
      ).getAttribute('title')
}));
}

  const zh = await guidance();
  assert.equal(zh.legend, '布尔线 · 默认直接通过');
  assert.match(zh.issues, /直接通过/);
  assert.match(zh.issues, /取反/);
  assert.doesNotMatch([zh.legend, zh.issues, zh.slotTitle].join('\n'), /= (?:true|false)/);

  await page.evaluate(async () => {
    const { setLang, t, tf } = await import('/console/i18n.js');
    return (setLang('en'));
});
  try {
    const en = await guidance();
    assert.equal(en.legend, 'Boolean edge · passes through by default');
    assert.match(en.issues, /pass(?:es)? through/i);
    assert.match(en.issues, /negat/i);
    assert.doesNotMatch([en.legend, en.issues, en.slotTitle].join('\n'), /= (?:true|false)/);
    await screenshot('boolean-condition-guidance-en-1440.png');
} finally {
    await page.evaluate(async () => {
    const { setLang, t, tf } = await import('/console/i18n.js');
    return (setLang('zh'));
});
}
});

test('boolean start is read-only and legacy negation needs an explicit clear', async () => {
  await openCanvas();
  const startEdge = (await appSnapshot()).edges.find(edge => edge.source === 'start');
  let slot = page.locator(`#cvNodes [data-edge="${startEdge.id}"]`);
  assert.equal(await slot.locator('[data-cond-edge]').count(), 0);
  assert.equal(await slot.locator('[data-start-condition]').count(), 0,
    'the read-only start slot still renders a condition chip');
  assert.equal(await slot.getAttribute('tabindex'), null,
    'the condition-less start slot retained the removed node-condition focus hook');
  await screenshot('boolean-start-readonly-1440.png');

  await clickEdge(startEdge.id);
  await waitInspectorBranch('edge', startEdge.id);
  assert.equal(await page.locator('#cvInspectorBody [data-act="ins-save-edge"]').count(), 0);
  assert.equal(await page.locator('#cvInspectorBody [data-cond-field="negate"]').count(), 0);

  await page.evaluate(async id => {
    const { app, store } = await import('/console/routing/app.js');

    app.change('behavior', tree => {
      const edge = tree.root.edges.find(item => item.id === id);
      edge.condition = { op: 'is', value: false };
});

}, startEdge.id);
  slot = page.locator(`#cvNodes [data-edge="${startEdge.id}"]`);
  assert.equal((await slot.locator('[data-cond-edge]').textContent()).trim(),
    await page.evaluate(async () => {
    const { setLang, t, tf } = await import('/console/i18n.js');
    return (t('cv.cond.negated'));
}));
  await openEdgeConditionPop(startEdge.id);
  assert.equal(await page.locator('#cvCondPop [data-cond-field="negate"]').isChecked(), true);
  await page.locator('#cvCondPop [data-cond-field="negate"]').uncheck();
  await page.locator('#cvCondPop [data-act="cond-confirm"]').click();
  await waitEdgeCondition(startEdge.id, null);
  assert.equal(await slot.locator('[data-cond-edge]').count(), 0);
  assert.equal(await slot.locator('[data-start-condition]').count(), 0,
    'clearing the negation brought the start condition chip back');
  assert.equal(await slot.getAttribute('tabindex'), null,
    'the condition-less start slot retained the removed node-condition focus hook');
  await clickCanvasAction('cvUndo');
  await waitEdgeCondition(startEdge.id, { op: 'is', value: false });
});

test('the start slot carries no condition chip and no hover feedback', async () => {
  await openCanvas();
  const startEdge = (await appSnapshot()).edges.find(edge => edge.source === 'start');
  const slot = page.locator(`#cvNodes [data-edge="${startEdge.id}"]`);
  assert.equal(await slot.locator('[data-start-condition], [data-cond-edge]').count(), 0,
    'the start slot still exposes a condition control');
  const style = () => slot.evaluate(element => {
    const value = getComputedStyle(element);
    return { backgroundColor: value.backgroundColor, cursor: value.cursor };
});

  await page.mouse.move(0, 0);
  const resting = await style();
  assert.notEqual(resting.cursor, 'pointer', 'the start slot looks clickable');
  await slot.hover();
  assert.deepEqual(await style(), resting);
});

test('condition popup does not restore focus through a removed node condition trigger', async () => {
  await openCanvas();
  const startEdge = (await appSnapshot()).edges.find(edge => edge.source === 'start');
  await page.evaluate(async id => {
    const { app } = await import('/console/routing/app.js');
    app.change('behavior', tree => {
      tree.root.edges.find(edge => edge.id === id).condition = { op: 'is', value: false };
    });
  }, startEdge.id);

  const result = await page.evaluate(async id => {
    const { app } = await import('/console/routing/app.js');
    const RTCondPop = await import('/console/routing/condpop.js');
    const trigger = document.createElement('button');
    trigger.dataset.condEdge = id;
    document.body.appendChild(trigger);
    trigger.focus();
    const opened = RTCondPop.open(id);
    app.change('behavior', tree => {
      tree.root.edges.find(edge => edge.id === id).condition = null;
    });
    trigger.remove();
    RTCondPop.close();
    const active = document.activeElement;
    return {
      opened,
      edge: active && active.dataset ? active.dataset.edge || active.dataset.condEdge || '' : ''
    };
  }, startEdge.id);
  assert.equal(result.opened, true);
  assert.equal(result.edge, '', 'closing the popup restored focus to a node-only legacy target');
});

test('clearing legacy start negation uses the edge inspector with keyboard', async () => {
  await openCanvas();
  const startEdge = (await appSnapshot()).edges.find(edge => edge.source === 'start');
  await page.evaluate(async id => {
    const { app } = await import('/console/routing/app.js');
    app.change('behavior', tree => {
      tree.root.edges.find(edge => edge.id === id).condition = { op: 'is', value: false };
    });
  }, startEdge.id);

  await clickEdge(startEdge.id);
  await waitInspectorBranch('edge', startEdge.id);
  await showInspectorTab('body');
  const negate = page.locator('#cvInspectorBody [data-cond-field="negate"]');
  assert.equal(await negate.isChecked(), true);
  await negate.focus();
  await page.keyboard.press('Space');
  assert.equal(await negate.isChecked(), false);
  await page.locator('#cvInspectorBody [data-act="ins-save-edge"]').focus();
  await page.keyboard.press('Enter');
  await waitEdgeCondition(startEdge.id, null);
  assert.equal(await page.locator(`#cvNodes [data-cond-edge="${startEdge.id}"]`).count(), 0);

  await clickCanvasAction('cvUndo');
  await waitEdgeCondition(startEdge.id, { op: 'is', value: false });
});

test('replay condition labels omit the start edge and keep direct/negated text', async () => {
  await prepareTryCanvas();
  const edges = (await appSnapshot()).edges;
  const startEdge = edges.find(edge => edge.source === 'start');
  const conditionEdge = edges.find(edge => edge.source === 'cond-text');
  await runTrySample(0);
  const startTitle = await page.locator(`#cvNodes [data-edge="${startEdge.id}"]`).getAttribute('title');
  assert.doesNotMatch(startTitle, /总是通过|Always passes/,
    'the start slot still describes an always-pass condition');
  assert.doesNotMatch(startTitle, /= true/);
  assert.doesNotMatch(startTitle, / {2,}/,
    'the start slot title keeps a gap where the condition label used to be');

  await page.evaluate(async id => {
    const { app, store } = await import('/console/routing/app.js');

    app.change('behavior', tree => {
      tree.root.edges.find(item => item.id === id).condition = { op: 'is', value: false };
});

}, conditionEdge.id);
  await runTrySample(0);
  const negatedTitle = await page.locator(`#cvNodes [data-edge="${conditionEdge.id}"]`).getAttribute('title');
  assert.match(negatedTitle, /取反/);
  assert.doesNotMatch(negatedTitle, /= false/);

  await page.evaluate(async id => {
    const { app, store } = await import('/console/routing/app.js');

    app.change('behavior', tree => {
      tree.root.edges.find(item => item.id === id).condition = null;
});

}, conditionEdge.id);
  await runTrySample(0);
  const directTitle = await page.locator(`#cvNodes [data-edge="${conditionEdge.id}"]`).getAttribute('title');
  assert.match(directTitle, /直接通过/);
  assert.doesNotMatch(directTitle, /= true/);
});

test('boolean deletion and connection feedback use the new labels', async () => {
  await openCanvas();
  const edgeId = 'e-selected-easy-light';
  await page.evaluate(async id => {
    const { app, store } = await import('/console/routing/app.js');

    app.change('behavior', tree => {
      tree.root.edges.find(item => item.id === id).condition = { op: 'is', value: false };
});

}, edgeId);
  await clickEdge(edgeId);
  await waitInspectorBranch('edge', edgeId);
  await showInspectorTab('adv');
  await page.locator('#cvInspectorBody [data-act="ins-delete-edge"]').click();
  await page.waitForFunction(() => !document.getElementById('cvDeleteModal').hidden);
  const deletion = await page.locator('#cvDeleteBody').innerText();
  assert.match(deletion, /取反/);
  assert.doesNotMatch(deletion, /= (?:true|false)/);
  await page.locator('#cvDeleteBody [data-act="delete-cancel"]').click();
  await page.waitForFunction(() => document.getElementById('cvDeleteModal').hidden);

  await openCanvas();
  await clearToasts();
  await dragPort('cond-text', 'out', { node: 'capability', port: 'in_2' });
  const expected = await page.evaluate(async () => {
    const { setLang, t, tf } = await import('/console/i18n.js');
    return (t('cv.toastBoolDefault'));
});
  await waitToastIncludes(expected);
  assert.doesNotMatch(await toastText(), /= (?:true|false)/);
});

test('numeric unset and English boolean condition labels stay explicit', async () => {
  await openCanvas();
  const numericEdge = 'e-clarify-deep';
  await page.evaluate(async id => {
    const { app, store } = await import('/console/routing/app.js');

    app.change('behavior', tree => {
      tree.root.edges.find(item => item.id === id).condition = null;
});

}, numericEdge);
  assert.equal(
    (await page.locator(`#cvNodes [data-cond-edge="${numericEdge}"]`).textContent()).trim(),
    await page.evaluate(async () => {
    const { setLang, t, tf } = await import('/console/i18n.js');
    return (t('cv.cond.unset'));
})
  );

  await openCanvas();
  await page.evaluate(async () => {
    const { setLang, t, tf } = await import('/console/i18n.js');
    return (setLang('en'));
});
  try {
    const edges = (await appSnapshot()).edges;
    const startEdge = edges.find(edge => edge.source === 'start');
    const directEdge = edges.find(edge => edge.id === 'e-cond-text-or');
    assert.equal(
      await page.locator(`#cvNodes [data-edge="${startEdge.id}"] [data-start-condition]`).count(),
      0,
      'the start slot still renders an English condition chip'
    );
    const chip = page.locator(`#cvNodes [data-cond-edge="${directEdge.id}"]`);
    assert.equal((await chip.textContent()).trim(), 'Pass through');
    await openEdgeConditionPop(directEdge.id);
    assert.equal(
      (await page.locator('#cvCondPop .rtc-cond-negate span').textContent()).trim(),
      'Negate'
    );
    assert.equal(await page.locator('#cvCondPop [data-cond-field="bool"]').count(), 0);
    await screenshot('en-boolean-condition-1440.png');
} finally {
    await page.keyboard.press('Escape');
    await page.evaluate(async () => {
    const { setLang, t, tf } = await import('/console/i18n.js');
    return (setLang('zh'));
});
    await page.waitForFunction(() => document.documentElement.lang === 'zh-CN');
}
});



test('P0 route-check copy is consistent in Chinese and English', async () => {
  await ensureBaselineTree();
  await openCanvas();
  for (const lang of ['zh', 'en']) {
    await page.evaluate(async next => {
      const { setLang } = await import('/console/i18n.js');
      setLang(next);
    }, lang);
    const copy = await page.evaluate(async () => {
      const { t } = await import('/console/i18n.js');
      return {
        top: document.getElementById('cvTryBtn').textContent.trim(),
        run: document.getElementById('cvTryRun').textContent.trim(),
        placeholder: document.getElementById('cvTryInput').placeholder,
        expectedTop: t('cv.try'),
        expectedRun: t('cv.tryRun'),
        bar: document.getElementById('cvTryBar').textContent.replace(/\s+/g, ' ').trim()
      };
    });
    assert.equal(copy.top, copy.expectedTop);
    assert.equal(copy.run, copy.expectedRun);
    if (lang === 'zh') {
      assert.equal(copy.top, '检查路由');
      assert.equal(copy.run, '运行检查');
      assert.match(copy.placeholder, /检查路由/);
      assert.doesNotMatch(copy.bar, /试算/);
    } else {
      assert.equal(copy.top, 'Check routing');
      assert.equal(copy.run, 'Run check');
      assert.match(copy.placeholder, /check routing/i);
      assert.doesNotMatch(copy.bar, /Try run|Run try/);
    }
  }
  await page.evaluate(async () => {
    const { setLang } = await import('/console/i18n.js');
    setLang('zh');
  });
});


test('Task 9 · draft try-run always exercises the current canvas', async () => {
  /* 路由集试算范围已移除：检查路由只有当前草稿一条路径。默认图 main(fast) +
     主 KEY 图 finance(strong) 由真实管理 API 建立（自包含运行快照，无问题节点
     因此不触发 JEV）。当前画布切到 finance：草稿回放必须命中 finance 的目标、
     高亮 finance 的节点，绝不回退默认图；payload 必须是自包含草稿 envelope
     （无 root_token_id / tree_id）。 */
  const MAIN = 'main';
  const FINANCE = 'finance';
  const MAIN_TOKEN = 5;
  const FINANCE_TOKEN = 2;
  const directDocument = (id, model, rootTokenId) => {
    const start = id + '-start';
    const target = id + '-target';
    const edge = id + '-edge';
    return {
      id: id,
      name: id === MAIN ? '默认图' : '财务图',
      root_token_id: rootTokenId,
      timezone: 'Asia/Shanghai',
      sticky: { enabled: false, ttl_seconds: 1800 },
      root: {
        id: 'root', type: 'graph',
        nodes: [
          { id: start, type: 'start', title: id + ' 起始节点' },
          { id: target, type: 'target', title: id + ' 独立目标', priority: 1,
            models: [{ model: model, reasoning: null }] }
        ],
        edges: [{
          id: edge, source: start, source_port: 'out',
          target: target, target_port: 'in_1', condition: null
        }],
        error_fallback: target
      },
      backends: {
        providers: [{
          name: 'local', base_url: mockBase + '/v1', key_env: '', reasoning_format: 'openai'
        }],
        models: [{ id: model, upstream: model, provider: 'local', profile: {} }]
      },
      jev: null,
      jev_window: { input_tokens: 1024, context_tokens: 4096 },
      time_periods: []
    };
  };
  const ensureDirectGraph = async (id, model, rootTokenId) => {
    /* 早前的多图生命周期用例会用同一 id 复制示例图（并留下停用状态）：这里把文档
       整体改写成自包含的直连图（fast/strong + 令牌绑定），而不是因为 id 已存在就跳过。 */
    const doc = directDocument(id, model, rootTokenId);
    const listed = (await api('GET', '/admin/trees')).trees;
    if (!listed.some(tree => tree.id === id)) {
      await api('POST', '/admin/trees', doc);
      return;
    }
    const existing = await serverTree(id);
    await api('PUT', '/admin/trees/' + id, {
      ...doc,
      base_document_sha256: existing.document_sha256
    });
  };
  const canvasState = () => page.evaluate(async () => {
    const { app } = await import('/console/routing/app.js');
    const RTSchema = await import('/console/routing/runtime-schema.js');
    return {
      canonical: RTSchema.stableStringify(app.tree),
      dirty: app.changeKind,
      replayNodes: document.querySelectorAll('#cvNodes .is-replay').length,
      finalEdges: document.querySelectorAll('#cvEdges .is-final-edge').length
    };
  });
  const resultFinalLabel = () => page.evaluate(() => {
    const el = document.querySelector('#cvTryResult .rtc-try-final');
    return el ? el.textContent.trim() : '';
  });
  const resultActions = () => page.evaluate(() => {
    const waves = document.getElementById('cvTryWavesBtn');
    return {
      rerun: !!document.getElementById('cvTryRerun'),
      clear: !!document.getElementById('cvTryClear'),
      waves: !!waves,
      wavesVisible: !!(waves && (waves.offsetWidth || waves.offsetHeight ||
        waves.getClientRects().length))
    };
  });
  try {
    await ensureBaselineTree();
    await ensureDirectGraph(MAIN, 'fast', MAIN_TOKEN);
    await ensureDirectGraph(FINANCE, 'strong', FINANCE_TOKEN);

    /* 路由集 = main(默认, root 5) + finance(root 2)：先停用基线图得到合法空路由集，
       再按「第一张启用图自动默认」启用 main，最后启用 finance。 */
    await api('POST', '/admin/trees/' + TREE_ID + '/disable');
    await api('POST', '/admin/trees/' + MAIN + '/enable');
    await api('POST', '/admin/trees/' + FINANCE + '/enable');
    const routeSet = await api('GET', '/admin/trees');
    assert.equal(routeSet.graph_status.default_tree_id, MAIN);
    assert.deepEqual(routeSet.graph_status.enabled_tree_ids.slice().sort(), [FINANCE, MAIN]);

    /* boot 打开默认图 main；切到 finance，让草稿试算测「当前画布 ≠ 默认图」。 */
    await openCanvas();
    await waitFor(async id => {
      const { app } = await import('/console/routing/app.js');
      return app.treeId === id && app.changeKind === 'clean';
    }, MAIN, { timeout: 10000 });
    await page.locator('#cvTreeSelect').selectOption(FINANCE);
    await waitFor(async id => {
      const { app } = await import('/console/routing/app.js');
      return app.treeId === id && app.changeKind === 'clean' && !!(app.tree && app.tree.enabled);
    }, FINANCE, { timeout: 10000 });

    const cleanCanvas = await canvasState();
    assert.equal(cleanCanvas.dirty, 'clean');
    assert.equal(cleanCanvas.replayNodes, 0);
    assert.equal(cleanCanvas.finalEdges, 0);

    /* 草稿试算：payload 是自包含画布 envelope，绝不携带 root_token_id / tree_id。 */
    const captured = [];
    const matcher = url => url.pathname === '/admin/try';
    const handler = async route => {
      captured.push(route.request().postDataJSON());
      await route.continue();
    };
    await page.route(matcher, handler);
    try {
      await page.locator('#cvTryInput').fill('草稿画布试算');
      await page.locator('#cvTryRun').click();
      await waitFor(async text => {
        const { app } = await import('/console/routing/app.js');
        return !app.tryRunning && app.replay && app.replay.text === text;
      }, '草稿画布试算', { timeout: 15000 });
    } finally {
      await page.unroute(matcher, handler);
    }

    /* 结果描述当前画布：基线图是草稿快照 id（draft）、模型 strong，
       绝不是默认图 main(fast)。 */
    const snap = await trySnapshot();
    assertIncludes(snap.resultText, 'draft',
      'the draft try must report the draft snapshot id');
    assertIncludes(snap.resultText, 'strong',
      'the draft try did not exercise the current canvas (finance/strong)');
    assert.equal(snap.resultText.includes('fast'), false,
      'the draft try fell back to the default graph main(fast)');
    assert.equal(snap.resultText.includes(MAIN + '-target'), false,
      'the draft result leaked the default-graph target');

    /* 回放作用于当前画布：高亮、最终边、中文节点名都来自 finance。 */
    const draftCanvas = await canvasState();
    assert.ok(draftCanvas.replayNodes > 0,
      'the draft replay stopped highlighting the current canvas nodes');
    assert.ok(draftCanvas.finalEdges > 0,
      'the draft replay stopped highlighting the final edge on the current canvas');
    assert.equal(await resultFinalLabel(), FINANCE + ' 独立目标',
      'the draft replay must keep rendering node names from the current canvas');
    assert.equal(draftCanvas.dirty, 'clean', 'the draft replay dirtied the current canvas');
    const draftActions = await resultActions();
    assert.equal(draftActions.wavesVisible, true,
      'the draft replay lost the by-waves layout action');

    const draftPayload = captured[captured.length - 1];
    assert.ok(draftPayload && draftPayload.root, 'the draft try payload lost the canvas root');
    assert.equal(Object.prototype.hasOwnProperty.call(draftPayload, 'root_token_id'), false,
      'the draft try payload must not send a root_token_id');
    assert.equal(Object.prototype.hasOwnProperty.call(draftPayload, 'tree_id'), false,
      'the draft try payload must stay a self-contained canvas envelope');

    /* 按波次整理仍然工作：只改布局、把节点排进波次列，并清掉陈旧回放。 */
    const positionsBefore = await page.evaluate(async () => {
      const { app } = await import('/console/routing/app.js');
      return Object.fromEntries(app.graph.nodes.map(node => [node.id,
        { x: node.position.x, y: node.position.y }]));
    });
    const waveToasts = await page.evaluate(async () => {
      const { t } = await import('/console/i18n.js');
      return { done: t('cv.tryWavesLayoutDone'), same: t('cv.tryWavesLayoutSame') };
    });
    await page.locator('#cvTryWavesBtn').click();
    await page.waitForFunction(expected => {
      const text = document.getElementById('cvToast').textContent;
      return text.indexOf(expected.done) >= 0 || text.indexOf(expected.same) >= 0;
    }, waveToasts, { timeout: 8000 });
    const waveToast = await toastText();
    assert.ok(waveToast.includes(waveToasts.done) || waveToast.includes(waveToasts.same),
      'by-waves layout no longer reports success for a draft replay: ' + waveToast);
    const afterWaves = await page.evaluate(async () => {
      const { app } = await import('/console/routing/app.js');
      return {
        positions: Object.fromEntries(app.graph.nodes.map(node => [node.id,
          { x: node.position.x, y: node.position.y }])),
        kind: app.changeKind,
        replay: app.replay,
        resultHidden: document.getElementById('cvTryResult').hidden
      };
    });
    assert.equal(afterWaves.kind, 'layout', 'by-waves layout was not a layout-only edit');
    assert.equal(afterWaves.replay, null, 'by-waves layout left a stale draft replay');
    assert.equal(afterWaves.resultHidden, true, 'by-waves layout left the draft result panel open');
    const startAfter = afterWaves.positions[FINANCE + '-start'];
    const targetAfter = afterWaves.positions[FINANCE + '-target'];
    assert.ok(startAfter && targetAfter, 'by-waves layout dropped a canvas node');
    assert.equal(startAfter.x, targetAfter.x,
      'by-waves layout did not put wave-0 nodes in the same column');
    assert.notEqual(startAfter.y, targetAfter.y,
      'by-waves layout stacked wave-0 nodes on top of each other');
    const startBefore = positionsBefore[FINANCE + '-start'];
    const targetBefore = positionsBefore[FINANCE + '-target'];
    assert.ok(startAfter.x !== startBefore.x || startAfter.y !== startBefore.y ||
      targetAfter.x !== targetBefore.x || targetAfter.y !== targetBefore.y,
      'by-waves layout did not move any node');
  } finally {
    await ensureBaselineTree();
  }
});

/* ══ 2026-11-27 控制台重构 · 画布专项 ═══════════════════════════════════
   ?tree 导航 / 返回列表 / 决策组描述 / 渠道动态模型 / 渠道失败可见。
   ──────────────────────────────────────────────────────────────────── */

/* openCanvas 的带查询参数版本：URL 路由参数只有在真实导航时才生效。 */
async function openCanvasAt(query) {
  await page.goto(routerBase + '/console/routing.html' + (query || ''));
  await page.waitForSelector('#cvStage [data-node-id]', { timeout: 20000 });
  await waitFor(async () => {
    const { app } = await import('/console/routing/app.js');
    return !!(app && app.booted && app.kit);
  });
  await page.waitForTimeout(180);
}

test('Task 4 · routing.html?tree=<id> opens that group, syncs the URL and links back to the list', async () => {
  await ensureBaselineTree();
  const baseline = await serverTree(TREE_ID);
  const runtime = treeRuntimeFields(baseline);
  const PARAM_TREE_ID = 'qa-tree-param';
  await api('POST', '/admin/trees', {
    id: PARAM_TREE_ID,
    name: '参数打开决策组',
    description: '来自决策管理列表的描述',
    timezone: BASELINE.timezone,
    sticky: BASELINE.sticky,
    root: JSON.parse(JSON.stringify(EXAMPLE_ROOT)),
    canvas: EXAMPLE.canvas,
    ...runtime
  });
  await openCanvasAt('?tree=' + encodeURIComponent(PARAM_TREE_ID));
  const opened = await page.evaluate(() => {
    const back = document.getElementById('cvBack');
    return {
      selected: document.getElementById('cvTreeSelect').value,
      description: document.getElementById('cvDescription').value,
      savedAt: document.getElementById('cvSavedAt').textContent.trim(),
      backHref: back ? back.getAttribute('href') : null,
      backVisible: !!back && back.getBoundingClientRect().width > 0,
      search: window.location.search
    };
  });
  const appTreeId = await page.evaluate(async () => {
    const { app } = await import('/console/routing/app.js');
    return app.treeId;
  });
  assert.equal(appTreeId, PARAM_TREE_ID, '?tree did not open the requested decision group');
  assert.equal(opened.selected, PARAM_TREE_ID, 'the tree selector does not show the ?tree group');
  assert.equal(opened.description, '来自决策管理列表的描述',
    'the decision-group description from GET /admin/trees was not loaded');
  assert.match(opened.savedAt, /保存|saved/i, 'the saved-at time pill is missing');
  assert.equal(opened.backHref, 'decisions.html', '#cvBack must link back to the decision list');
  assert.equal(opened.backVisible, true, '#cvBack is not visible');
  assert.ok(opened.search.includes('tree=' + encodeURIComponent(PARAM_TREE_ID)),
    '?tree was dropped from the URL after boot: ' + opened.search);

  /* 切到默认组后地址栏同步；再切回 ?tree 组验证双向同步。 */
  const fallback = await page.evaluate(async () => {
    const { app } = await import('/console/routing/app.js');
    const target = app.trees.find(tree => tree.default) || app.trees[0];
    return { id: target.id, switched: await app.selectTree(target.id) };
  });
  assert.equal(fallback.switched, true, 'switching back to the default group was rejected');
  await waitFor(async id => {
    const { app } = await import('/console/routing/app.js');
    return app.treeId === id && app.changeKind === 'clean';
  }, fallback.id, { timeout: 8000 });
  const afterSwitch = await page.evaluate(() => window.location.search);
  assert.ok(afterSwitch.includes('tree=' + encodeURIComponent(fallback.id)),
    'switching groups did not sync the ?tree parameter: ' + afterSwitch);
  /* 切组后描述必须跟着新组刷新（不能把上一组的描述留在输入框里）。 */
  const defaultDescription = (await api('GET', '/admin/trees/' + fallback.id)).tree.description || '';
  assert.equal(await page.locator('#cvDescription').inputValue(), defaultDescription,
    'switching decision groups did not refresh the description input');
  await ensureBaselineTree();
});

test('Task 4 · an unknown ?tree falls back to the default group with a visible hint', async () => {
  await ensureBaselineTree();
  await openCanvasAt('?tree=qa-missing-tree');
  const state = await page.evaluate(async () => {
    const { app } = await import('/console/routing/app.js');
    return {
      treeId: app.treeId,
      isDefault: !!(app.tree && app.tree.default),
      toast: document.getElementById('cvToast').textContent.replace(/\s+/g, ' ').trim(),
      nodes: document.querySelectorAll('#cvStage [data-node-id]').length
    };
  });
  assert.equal(state.isDefault, true, 'an unknown ?tree did not fall back to the default group');
  assert.ok(state.nodes > 0, 'the canvas is empty after falling back from an unknown ?tree');
  assert.ok(state.toast.includes('qa-missing-tree'),
    'the unknown ?tree fallback did not mention the requested id: ' + state.toast);
  await ensureBaselineTree();
});

test('Task 4 · the decision-group description saves through PUT and reads back after reload', async () => {
  await ensureBaselineTree();
  await openCanvas();
  const copy = 'QA 决策组描述 · ' + Date.now();
  await page.locator('#cvDescription').fill(copy);
  await page.locator('#cvDescription').press('Tab');
  await waitFor(async value => {
    const { app } = await import('/console/routing/app.js');
    return app.tree.description === value && app.changeKind !== 'clean';
  }, copy, { timeout: 8000 });
  await page.locator('#cvSave').click();
  await waitFor(async () => {
    const { app } = await import('/console/routing/app.js');
    return app.changeKind === 'clean';
  }, null, { timeout: 15000 });
  const stored = (await api('GET', '/admin/trees/' + TREE_ID)).tree;
  assert.equal(stored.description, copy,
    'description did not reach PUT /admin/trees (server GET: ' + JSON.stringify(stored.description) + ')');
  /* 刷新页面：描述从 GET 回读，而不是只停留在本地草稿。 */
  await openCanvas();
  assert.equal(await page.locator('#cvDescription').inputValue(), copy,
    'the saved description was not restored from GET /admin/trees');
  /* 清空描述（显式空串）并保存，避免污染后续基线用例。 */
  await page.locator('#cvDescription').fill('');
  await page.locator('#cvDescription').press('Tab');
  await waitFor(async () => {
    const { app } = await import('/console/routing/app.js');
    return app.tree.description === '' && app.changeKind !== 'clean';
  }, null, { timeout: 8000 });
  await page.locator('#cvSave').click();
  await waitFor(async () => {
    const { app } = await import('/console/routing/app.js');
    return app.changeKind === 'clean';
  }, null, { timeout: 15000 });
  assert.equal((await api('GET', '/admin/trees/' + TREE_ID)).tree.description, '');
});

test('Task 2 · embedded snapshot models appear in the target dropdown and embed without weight', async () => {
  /* 无状态契约（spec §5.2/§6.3）：渠道 /models 发现端点已删除，模型下拉只来自
     绑定主 KEY 的 token-factory 目录与画布内嵌快照。 */
  const discovery = await fetch(routerBase + '/admin/fetch-models?provider=local');
  assert.equal(discovery.status, 404,
    'the removed channel model discovery endpoint is still served');
  await ensureBaselineTree();
  await openCanvas();
  await waitFor(async () => {
    const { app } = await import('/console/routing/app.js');
    return ((app.catalog && app.catalog.modelOptions) || []).length > 0;
  }, null, { timeout: 15000 });
  const catalog = await page.evaluate(async () => {
    const { app } = await import('/console/routing/app.js');
    return {
      modelOptions: (app.catalog.modelOptions || []).map(option => option.id),
      tokenFactoryConfigured: app.catalog.tokenFactoryConfigured,
    };
  });
  assert.equal(catalog.tokenFactoryConfigured, true,
    'the QA deployment must configure the token-factory (JEV keys come from it)');
  /* 主 KEY 的可用模型进入下拉（auto 仍被排除），内嵌快照模型同时可见。 */
  assert.equal(catalog.modelOptions.includes('auto'), false,
    'the model source leaked the auto channel into the dropdown');
  for (const model of ['qwen3-8b', 'qwen3-32b', 'deepseek-v3', 'qwen3.8-flash-sft']) {
    assert.ok(catalog.modelOptions.includes(model),
      'the bound main KEY model is missing from the catalog: ' + catalog.modelOptions.join(','));
  }

  /* 检查器下拉：只有画布内嵌快照模型，且不带任何权重/密钥字段。 */
  await clickNode('power-target');
  await waitInspectorBranch('node', 'power-target');
  await showInspectorTab('body');
  const dropdown = await page.evaluate(() => Array.from(
    document.querySelectorAll('#cvInspectorBody [data-model-field="model"] option'))
    .map(option => ({ value: option.value, source: option.getAttribute('data-model-source') })));
  const values = dropdown.map(option => option.value);
  for (const model of ['qwen3-8b', 'qwen3-32b', 'deepseek-v3', 'qwen3.8-flash-sft']) {
    assert.ok(values.includes(model),
      'an embedded canvas model is missing from the Inspector dropdown: ' + values.join(','));
  }
  assert.equal(values.includes('mock-upstream'), false,
    'a channel-discovered model leaked back into the dropdown: ' + values.join(','));
  /* 选项来源只能是「主 KEY 可用」或「画布内嵌快照」两种（都不再由渠道模型发现
     提供）。QA 基线的主 KEY 目录覆盖了这四个内嵌模型，所以这里应全部是 token。 */
  dropdown.forEach(option => assert.equal(option.source, 'token',
    'unexpected model option source: ' + option.source + ' (' + option.value + ')'));

  /* 选中并提交内嵌模型：只写非密钥字段，快照绝不含 weight。 */
  await page.locator('#cvInspectorBody [data-model-field="model"]').first()
    .selectOption('qwen3-8b');
  await page.locator('#cvInspectorBody [data-act="ins-save-node"]').click();
  await waitFor(async () => {
    const { app } = await import('/console/routing/app.js');
    const target = app.graph.nodes.find(node => node.id === 'power-target');
    return (target.models || []).some(item => item.model === 'qwen3-8b');
  }, null, { timeout: 8000 });
  const embedded = await page.evaluate(async () => {
    const { app } = await import('/console/routing/app.js');
    const target = app.graph.nodes.find(node => node.id === 'power-target');
    const model = app.tree.runtime.backends.models.find(item => item.id === 'qwen3-8b');
    const provider = app.tree.runtime.backends.providers
      .find(item => item.name === (model && model.provider));
    return { targetModels: target.models, model: model, provider: provider, snapshot: app.tree.runtime };
  });
  assert.equal(embedded.model.upstream, 'qwen3-8b');
  assert.equal(embedded.model.provider, 'local');
  assert.equal(embedded.model.profile && typeof embedded.model.profile === 'object', true);
  ['weight', 'api_key', 'key_source', 'key_present'].forEach(field => {
    assert.equal(field in embedded.model, false,
      'the embedded model carries the forbidden field: ' + field);
});
  ['api_key', 'key_source', 'key_present'].forEach(field => {
    assert.equal(field in (embedded.provider || {}), false,
      'the embedded provider carries a secret/derived field: ' + field);
});
  assert.equal(/"weight"\s*:/.test(JSON.stringify(embedded.snapshot)), false,
    'the canvas runtime snapshot now contains a weight field');
});

test('Task 2 · an unavailable model source shows a visible hint and the canvas stays usable', async () => {
  /* 无状态契约（spec §6.3/§7.2）：模型来源是绑定主 KEY 的 token-factory 目录与画布
     内嵌快照。主 KEY 的 ``/v1/models`` 失败时必须给出可见 banner，画布照常可编辑，
     检查器退回画布内嵌模型。

     用一个**从未被拉取过**的令牌（9999）承载失败，避免 30s 模型缓存把故障屏蔽。 */
  await ensureBaselineTree();
  const baseline = await serverTree(TREE_ID);
  const TREE2 = 'qa-model-source';
  const payload = {
    id: TREE2, name: 'QA model source', description: '',
    root_token_id: 9999,
    root: JSON.parse(JSON.stringify(baseline.root)),
    canvas: JSON.parse(JSON.stringify(baseline.canvas || {})),
    timezone: baseline.timezone,
    sticky: baseline.sticky,
    backends: JSON.parse(JSON.stringify(baseline.backends)),
    jev: JSON.parse(JSON.stringify(baseline.jev)),
    jev_window: JSON.parse(JSON.stringify(baseline.jev_window)),
    time_periods: JSON.parse(JSON.stringify(baseline.time_periods)),
  };
  mockState.modelsFailStatus = 500;
  await api('POST', '/admin/trees', payload);
  try {
    await page.goto(routerBase + '/console/routing.html?tree=' + TREE2);
    await page.waitForSelector('#cvStage [data-node-id]', { timeout: 20000 });
    await page.waitForFunction(() => {
      const host = document.getElementById('cvModelNotice');
      return host && host.hidden === false && host.dataset.failures === 'token';
    }, null, { timeout: 20000 });
    const notice = await page.evaluate(() => {
      const host = document.getElementById('cvModelNotice');
      return {
        hidden: host.hidden,
        failures: host.dataset.failures || '',
        text: host.textContent.replace(/\s+/g, ' ').trim(),
        nodes: document.querySelectorAll('#cvStage [data-node-id]').length,
      };
    });
    assert.equal(notice.hidden, false, 'an unavailable model source produced no visible canvas hint');
    assert.equal(notice.failures, 'token',
      'the failure banner is not in the token-failure state: ' + notice.text);
    assert.match(notice.text, /#9999/, 'the banner does not name the failing main KEY: ' + notice.text);
    assert.ok(notice.nodes > 0, 'the canvas lost its nodes when the model source was unavailable');

    /* 画布仍可编辑：选中 target 节点，模型下拉退回画布内嵌模型。 */
    await clickNode('power-target');
    await waitInspectorBranch('node', 'power-target');
    const inspector = await page.evaluate(() => {
      const select = document.querySelector('#cvInspectorBody [data-model-field="model"]');
      return {
        options: select ? Array.from(select.options).map(option => ({
          value: option.value,
          disabled: option.disabled,
        })) : [],
        editable: !!document.querySelector('#cvInspectorBody [data-field="priority"]'),
      };
    });
    assert.equal(inspector.editable, true, 'the inspector lost its edit fields');
    assert.deepEqual(inspector.options.map(option => option.value), ['qwen3.8-flash-sft'],
      'an unavailable source must keep the current model only: ' +
      JSON.stringify(inspector.options));
    assert.equal(inspector.options[0].disabled, true,
      'the current value must stay disabled without a usable main KEY catalog');
  } finally {
    mockState.modelsFailStatus = null;
    const stored = await serverTree(TREE2);
    if (stored) {
      await api('DELETE', '/admin/trees/' + TREE2, {
        base_document_sha256: stored.document_sha256,
      });
    }
    await ensureBaselineTree();
  }
});

/* ── Task 10 · 请求事实开关的端到端浏览器验收 ───────────────────────────
   从节点库拖出（注册表生成的）请求条件 → 连 start→condition→true/false 两个
   target → 两种事实状态各跑一次真实 /admin/try → 保存并重新打开页面确认持久
   化 → 真实数据面请求产生持久事件 → 打开日志回放确认事实只读展示且工具载荷
   不进入页面（Task 9 的试算控件/回放用例不覆盖「画布内新建请求条件」这条链）。 */
test('Task 10 · palette request-fact condition runs both fact states after save/reload and a log replay', async () => {
  const MESSAGES = [
    { role: 'system', content: 'You are PI-Desktop, a coding agent' },
    { role: 'assistant', content: null, tool_calls: [
      { type: 'function', function: { name: 'Read', arguments: '{}' } },
      { type: 'function', function: { name: 'Read', arguments: '{}' } }
    ] },
    { role: 'tool', content: 'common/igp/iscpUtils.js' },
    { role: 'user', content: '继续当前任务\n---\n所以现在这个需求跑完了么' }
  ];
  const LATEST = MESSAGES[3].content;
  const FACT_URL = 'condition.request.has_tool_history';
  const divergent = (left, right) => {
    for (let index = 0; index < Math.max(left.length, right.length); index += 1) {
      if (left[index] !== right[index]) return true;
    }
    return false;
  };
  await prepareTryCanvas();
  try {
    /* 1. 节点库拖出请求事实条件（kind 由事实注册表生成，不是手写节点）。 */
    const point = await blankPoint();
    assert.ok(point, 'no blank canvas point for the request-fact condition');
    const beforeNodes = (await appSnapshot()).nodes.map(node => node.id);
    await dragLibraryItem(FACT_URL, point);
    const factNode = await page.evaluate(async previous => {
      const { app } = await import('/console/routing/app.js');
      const node = app.graph.nodes.find(item => item.type === 'condition'
        && item.source === 'request' && !previous.includes(item.id));
      return node ? { id: node.id, fact: node.fact } : null;
    }, beforeNodes);
    assert.ok(factNode, 'the palette did not create a request-fact condition node');
    assert.equal(factNode.fact, 'has_tool_history');

    /* 2. 连线：start → condition；true → deep-target；false → standard-target（取反）。 */
    await dragPort('start', 'out', { node: factNode.id, port: 'in_1' });
    await dragPort(factNode.id, 'out', { node: 'deep-target', port: 'in_2' });
    await dragPort(factNode.id, 'out', { node: 'standard-target', port: 'in_2' });
    const wired = await appSnapshot();
    const trueEdge = wired.edges.find(edge =>
      edge.source === factNode.id && edge.target === 'deep-target');
    const falseEdge = wired.edges.find(edge =>
      edge.source === factNode.id && edge.target === 'standard-target');
    assert.ok(trueEdge, 'the true branch edge was not created');
    assert.ok(falseEdge, 'the false branch edge was not created');
    assert.equal(trueEdge.condition, null, 'the true branch must pass through');
    await clickEdge(falseEdge.id);
    await waitInspectorBranch('edge', falseEdge.id);
    await showInspectorTab('body');
    await page.locator('#cvInspectorBody [data-cond-field="negate"]').check();
    await page.locator('#cvInspectorBody [data-act="ins-save-edge"]').click();
    await waitEdgeCondition(falseEdge.id, { op: 'is', value: false });

    /* 3. 两种事实状态各跑一次真实 /admin/try：条件节点求值必须来自请求事实。 */
    const tryPost = request => request.method() === 'POST'
      && new URL(request.url()).pathname === '/admin/try';
    const replayFacts = () => page.evaluate(async () => {
      const { app } = await import('/console/routing/app.js');
      return app.replay && !app.tryRunning && app.replay.requestFacts
        ? app.replay.requestFacts : null;
    });
    const runWithFact = async (hasToolHistory, text) => {
      const control = page.locator('#cvTryFact-has_tool_history');
      if (hasToolHistory) await control.check();
      else await control.uncheck();
      const waited = page.waitForRequest(tryPost);
      await page.locator('#cvTryInput').fill(text);
      await page.locator('#cvTryRun').click();
      const payload = (await waited).postDataJSON();
      await waitFor(async () => {
        const { app } = await import('/console/routing/app.js');
        return !!(app.replay && !app.tryRunning);
      }, null, { timeout: 15000 });
      return { payload, facts: await replayFacts(), snap: await trySnapshot() };
    };
    const hit = await runWithFact(true, '带工具历史的请求');
    assert.deepEqual(hit.payload.request_facts, { has_tool_history: true });
    assert.deepEqual(hit.facts, { has_tool_history: true });
    assert.deepEqual(hit.snap.nodeStates[factNode.id].ports, { out: true },
      'the request-fact condition did not evaluate true');
    const miss = await runWithFact(false, '没有工具历史的请求');
    assert.deepEqual(miss.payload.request_facts, { has_tool_history: false });
    assert.deepEqual(miss.facts, { has_tool_history: false });
    assert.deepEqual(miss.snap.nodeStates[factNode.id].ports, { out: false },
      'the request-fact condition did not evaluate false');

    /* 4. 保存 → 重新打开页面：节点、入边与两个分支条件都真实持久化。 */
    await saveNow();
    await openCanvas();
    const reloaded = await page.evaluate(async () => {
      const { app } = await import('/console/routing/app.js');
      const node = app.graph.nodes.find(item => item.type === 'condition'
        && item.source === 'request' && item.fact === 'has_tool_history');
      if (!node) return null;
      return {
        id: node.id,
        inbound: app.graph.edges.filter(edge => edge.target === node.id)
          .map(edge => ({ source: edge.source, port: edge.target_port })),
        branches: app.graph.edges.filter(edge => edge.source === node.id)
          .map(edge => ({ target: edge.target, condition: edge.condition }))
      };
    });
    assert.ok(reloaded, 'the request-fact condition did not survive save/reload');
    assert.equal(reloaded.id, factNode.id, 'the saved condition changed node id');
    assert.deepEqual(reloaded.inbound, [{ source: 'start', port: 'in_1' }]);
    assert.deepEqual(reloaded.branches.map(branch => branch.target).sort(),
      ['deep-target', 'standard-target']);
    assert.deepEqual(reloaded.branches.find(branch => branch.target === 'deep-target').condition,
      null);
    assert.deepEqual(reloaded.branches.find(branch => branch.target === 'standard-target').condition,
      { op: 'is', value: false });

    /* 5. 真实数据面请求带工具历史 → 持久事件 → 打开日志回放。 */
    await api('POST', '/v1/chat/completions', {
      model: 'auto', messages: MESSAGES, stream: false
    });
    const logs = await waitForDecisionLogs(rows =>
      rows.some(row => row.request_facts
        && row.request_facts.has_tool_history === true));
    const decision = logs.find(row => row.request_facts
      && row.request_facts.has_tool_history === true);
    await page.goto(routerBase + '/console/routing.html?request='
      + encodeURIComponent(decision.id));
    await page.waitForSelector('#cvNodes .rtc-node', { timeout: 15000 });
    await waitFor(async () => {
      const { app } = await import('/console/routing/app.js');
      return !!(app.booted && app.replay);
    }, null, { timeout: 15000 });
    const replay = await page.evaluate(async nodeId => {
      const { app } = await import('/console/routing/app.js');
      const input = document.getElementById('cvTryFact-has_tool_history');
      return {
        replayMode: document.body.classList.contains('is-log-replay'),
        facts: app.replay.request ? app.replay.request.request_facts : null,
        analysisInput: app.replay.request ? app.replay.request.analysis_input : null,
        checked: input ? input.checked : null,
        disabled: input ? input.disabled : null,
        ports: app.replay.nodeStates[nodeId] ? app.replay.nodeStates[nodeId].ports : null,
        text: document.body.innerText
      };
    }, reloaded.id);
    assert.equal(replay.replayMode, true, 'the log page did not boot as a replay');
    assert.deepEqual(replay.facts, { has_tool_history: true });
    assert.equal(replay.analysisInput, LATEST,
      'the replay analysis input is not the single latest user text');
    assert.equal(replay.checked, true,
      'the log replay did not show the persisted tool-history fact');
    assert.equal(replay.disabled, true,
      'the log replay fact control stayed editable');
    assert.deepEqual(replay.ports, { out: true },
      'the condition state did not come from the persisted trace');
    /* 事实说明文案本身会提到 tool_calls（注册表帮助文本，不是数据泄漏）。 */
    for (const marker of ['PI-Desktop', 'Read', 'iscpUtils.js', 'common/igp']) {
      assert.equal(replay.text.includes(marker), false,
        'tool payload leaked into the log replay page: ' + marker);
    }
    /* 两个分支确实不同（防止「取反没写进去」的假绿）。 */
    assert.equal(divergent(
      reloaded.branches.map(branch => JSON.stringify(branch.condition)),
      reloaded.branches.map(() => 'null')), true,
      'both branches carry the same condition');
  } finally {
    await ensureBaselineTree();
  }
});

/* ── Task 5 · Agent 请求判断（实验）：卡片 / 只读检查器 / 布尔直出连线 ─────
   spec §6.1–§6.2 / §8.1–§8.2：卡片显示固定名称「Agent 请求判断（实验）」与备注
   「判断是否是 agent 请求（实验）」，输出恰好 是/否 两个布尔直出端口（不是 noul
   的 P(yes)/P(no) 数值契约）；连线沿用默认布尔条件（不弹阈值编辑器、不需要
   「is true」）；检查器只有通用标题 + 只读实验说明；保存并重载后直出边原样持久化。 */

/* 节点库拖拽的落点必须同时满足两件事，否则节点会全部叠在世界原点 (0,0)：
   1) 卡片落在拖拽点左上 (110,50) 世界像素处，makeNode 把负坐标夹到 0，所以拖拽点
      的世界坐标必须 ≥ (110,50)；
   2) blankPoint 只看一个像素：连续两次会给出相邻点，而卡片约 250×150 世界像素，
      彼此盖住端口，后面的连线拖拽就会落到别的卡片上（静默取消）。
   这里按卡片足迹取样判空白，并由调用方强制落点间隔。 */
async function libraryDropPoint(minX, minY) {
  return page.evaluate(async ([minX, minY]) => {
    const { app } = await import('/console/routing/app.js');
    const stageEl = document.getElementById('cvStage');
    const rect = stageEl.getBoundingClientRect();
    const k = app.kit.getViewport().k;
    const blank = (x, y) => {
      if (x < rect.left || x > rect.right || y < rect.top || y > rect.bottom) return false;
      const el = document.elementFromPoint(x, y);
      if (!el) return false;
      if (el.closest('[data-node-id]') || el.closest('.rtc-overlay') ||
          el.closest('.rtc-edge-hit')) return false;
      return el === stageEl || stageEl.contains(el);
    };
    /* 卡片足迹：拖拽点左上 (110,50) 世界像素，按最大卡片尺寸取样五个点。 */
    const cardBlank = (x, y) => {
      const left = x - 110 * k;
      const top = y - 50 * k;
      const width = 250 * k;
      const height = 150 * k;
      return blank(left, top) && blank(left + width, top) &&
        blank(left, top + height) && blank(left + width, top + height) &&
        blank(left + width / 2, top + height / 2);
    };
    for (let y = Math.max(rect.top + 14, minY); y < rect.bottom - 150; y += 16) {
      for (let x = Math.max(rect.left + 14, minX); x < rect.right - 14; x += 16) {
        const world = app.kit.screenToWorld(x, y);
        if (world.x < 130 || world.y < 70) continue;
        if (!blank(x, y) || !cardBlank(x, y)) continue;
        return { x: x, y: y };
      }
    }
    return null;
  }, [minX, minY]);
}

/* 拖出节点并等它真的画进 DOM：下一次落点计算依赖 elementFromPoint，
   DOM 未落盘会让空白判断看到旧画面。 */
async function dropNodeFromLibrary(kind, point) {
  const before = (await appSnapshot()).nodes.map(node => node.id);
  await dragLibraryItem(kind, point);
  const id = await page.evaluate(async ids => {
    const { app } = await import('/console/routing/app.js');
    const created = app.graph.nodes.filter(node => !ids.includes(node.id));
    return created.length ? created[created.length - 1].id : null;
  }, before);
  assert.ok(id, 'dragging ' + kind + ' from the library did not create a node');
  await page.waitForFunction(value => {
    const el = document.querySelector('#cvNodes [data-node-id="' + value + '"]');
    if (!el) return false;
    const rect = el.getBoundingClientRect();
    return rect.width > 1 && rect.height > 1;
  }, id, { timeout: 5000 });
  return id;
}

/* 卡片可见事实：名称 / 备注 / 是·否 行 / 端口类型 / 结果位；noulContract 证明
   agent 卡片没有复用 noulCard 的数值概率契约。 */
async function agentCardView(nodeId) {
  return page.evaluate(id => {
    const el = document.querySelector('#cvNodes [data-node-id="' + id + '"]');
    if (!el) return null;
    const text = value => String(value == null ? '' : value).replace(/\s+/g, ' ').trim();
    return {
      classes: el.className,
      title: text((el.querySelector('.rtc-title') || {}).textContent),
      badge: text((el.querySelector('.rtc-badge') || {}).textContent),
      desc: text((el.querySelector('.rtc-instr') || {}).textContent),
      rows: Array.prototype.map.call(el.querySelectorAll('.rtc-sump[data-agent]'), row => ({
        key: row.dataset.agent,
        label: text((row.querySelector('i') || {}).textContent),
        portType: (row.querySelector('[data-port]') || { dataset: {} }).dataset.portType,
        selected: row.classList.contains('is-sel')
      })),
      result: text((el.querySelector('[data-live="agent"]') || {}).textContent),
      noulContract: /P\(yes\)|P\(no\)/.test(el.textContent)
    };
  }, nodeId);
}

test('Agent 请求判断（实验）· card, read-only inspector and boolean wiring', async () => {
  await ensureBaselineTree();
  await openCanvas();
  /* 1 · 节点库「问题」组拖出 Agent 请求判断（实验）：工厂只产出契约字段。
        三个节点（agent + 两个 target）落在互相不覆盖的空白点：落点间隔由
        libraryDropPoint 的足迹判断与下面的 minX/minY 一起保证。 */
  const first = await libraryDropPoint(0, 0);
  assert.ok(first, 'no blank library drop point for the agent node');
  const agentId = await dropNodeFromLibrary('question-agent', first);
  const second = await libraryDropPoint(first.x + 240, first.y - 40);
  assert.ok(second, 'no blank library drop point for the first target');
  const yesTarget = await dropNodeFromLibrary('target', second);
  const third = await libraryDropPoint(first.x + 240, first.y + 170);
  assert.ok(third, 'no blank library drop point for the second target');
  const noTarget = await dropNodeFromLibrary('target', third);

  const factory = await page.evaluate(async id => {
    const { app } = await import('/console/routing/app.js');
    const RTGraph = await import('/console/routing/graph.js');
    const node = RTGraph.findNode(app.graph, id);
    return {
      fields: Object.keys(node).filter(key => key !== 'position').sort(),
      instructions: node.instructions === undefined ? null : node.instructions,
      outputs: RTGraph.portsOf(node, app.graph)
        .filter(port => port.dir === 'out')
        .map(port => port.id + ':' + port.type)
    };
  }, agentId);
  assert.deepEqual(factory.outputs, ['yes:boolean', 'no:boolean'],
    'the agent node must expose exactly two complementary boolean ports');
  assert.equal(factory.instructions, null, 'the agent factory must not seed instructions');
  assert.equal(factory.fields.includes('options'), false, 'the agent factory must not seed options');
  assert.equal(factory.fields.includes('criteria'), false, 'the agent factory must not seed criteria');
  assert.equal(factory.fields.includes('models'), false, 'the agent node must not create a model target');

  /* 2 · 卡片：固定名称 + 备注 + 是/否 直出（不是 noul 数值契约）。 */
  const card = await agentCardView(agentId);
  assert.ok(card, 'the agent card is missing from the canvas');
  assert.equal(card.title, 'Agent 请求判断（实验）');
  assert.equal(card.desc, '判断是否是 agent 请求（实验）');
  assert.deepEqual(card.rows.map(row => row.key), ['yes', 'no']);
  assert.deepEqual(card.rows.map(row => row.label), ['是', '否']);
  assert.deepEqual(card.rows.map(row => row.portType), ['boolean', 'boolean']);
  assert.equal(card.noulContract, false,
    'the agent card still renders the noul P(yes)/P(no) numeric contract');

  /* 3 · 是/否 各接一个用户自连 target：默认布尔条件，不弹阈值编辑器。 */
  assert.ok(yesTarget && noTarget && yesTarget !== noTarget, 'two targets were not created');
  await dragPort('start', 'out', { node: agentId, port: 'in_1' });
  await dragPort(agentId, 'yes', { node: yesTarget, port: 'in_1' });
  await dragPort(agentId, 'no', { node: noTarget, port: 'in_1' });
  const wired = await appSnapshot();
  const feedEdge = wired.edges.find(edge => edge.source === 'start' && edge.target === agentId);
  const yesEdge = wired.edges.find(edge => edge.source === agentId && edge.source_port === 'yes');
  const noEdge = wired.edges.find(edge => edge.source === agentId && edge.source_port === 'no');
  assert.ok(feedEdge, 'start did not feed the agent node');
  assert.ok(yesEdge && yesEdge.target === yesTarget, 'the yes port did not connect to its target');
  assert.ok(noEdge && noEdge.target === noTarget, 'the no port did not connect to its target');
  for (const edge of [feedEdge, yesEdge, noEdge]) {
    assert.equal(edge.target_port, 'in_1', 'a direct edge did not land on the first slot');
    assert.equal(edge.condition, null,
      'a boolean agent edge must keep the default condition (no threshold)');
  }
  assert.equal(await page.locator('#cvCondPop').isHidden(), true,
    'a default boolean agent edge opened the condition editor');
  /* 没有数值阈值编辑器：直出边是布尔边，检查器只给布尔语义，不给 op/value 控件。 */
  await clickEdge(yesEdge.id);
  await waitInspectorBranch('edge', yesEdge.id);
  assert.equal(await page.locator(
    '#cvInspectorBody [data-cond-field="value"], #cvInspectorBody [data-cond-field="op"]').count(),
  0, 'a numeric threshold editor appeared for the agent yes edge');
  const edgeType = await page.evaluate(async ([id, agentId]) => {
    const { app } = await import('/console/routing/app.js');
    const RTGraph = await import('/console/routing/graph.js');
    const edge = app.graph.edges.find(item => item.id === id);
    const source = RTGraph.findNode(app.graph, agentId);
    return {
      type: RTGraph.edgeType(edge, app.graph),
      portType: (RTGraph.portOf(source, edge.source_port, app.graph) || {}).type
    };
  }, [yesEdge.id, agentId]);
  assert.equal(edgeType.portType, 'boolean', 'the agent yes port is not boolean');
  assert.equal(edgeType.type, 'boolean', 'the agent yes edge is not a boolean edge');

  /* 4 · 检查器：只有通用标题 + 只读实验说明，没有任何判定配置控件。 */
  await clickNode(agentId);
  await waitInspectorBranch('node', agentId);
  await showInspectorTab('body');
  const inspector = await page.evaluate(() => {
    const pane = document.getElementById('cvInsPane-body');
    const count = selector => pane.querySelectorAll(selector).length;
    const text = value => String(value == null ? '' : value).replace(/\s+/g, ' ').trim();
    return {
      title: count('[data-field="title"]'),
      instructions: count('[data-field="instructions"]') + count('textarea'),
      options: count('[data-opt-row]') + count('[data-act="opt-add"]'),
      criteria: count('[data-field="criteria"]'),
      fact: count('[data-field="fact"]') + count('[data-fact-hint]'),
      model: count('[data-model-field]') + count('[data-model-row]'),
      priority: count('[data-field="priority"]'),
      keywords: count('[data-field="keywords"]') + count('[data-field="periods"]'),
      operator: count('[data-field="operator"]'),
      select: count('select'),
      text: text(pane.textContent),
      pill: text(document.getElementById('cvInspectorPill').textContent)
    };
  });
  assert.ok(inspector.title >= 1, 'the common title field must stay editable on the agent node');
  assert.equal(inspector.instructions, 0, 'the agent inspector still exposes prompt editing');
  assert.equal(inspector.options, 0, 'the agent inspector still exposes an option editor');
  assert.equal(inspector.criteria, 0, 'the agent inspector still exposes a criteria editor');
  assert.equal(inspector.fact, 0, 'the agent inspector still exposes a request-fact selector');
  assert.equal(inspector.model, 0, 'the agent inspector still exposes model selection');
  assert.equal(inspector.priority, 0, 'the agent inspector still exposes target priority');
  assert.equal(inspector.keywords, 0, 'the agent inspector still exposes keyword/period controls');
  assert.equal(inspector.operator, 0, 'the agent inspector still exposes an operator control');
  assert.equal(inspector.select, 0, 'the agent body pane still renders a dropdown control');
  assertIncludes(inspector.text, 'Agent 请求判断（实验）', 'the inspector lost the agent name');
  assertIncludes(inspector.text, '判断是否是 agent 请求（实验）',
    'the inspector lost the agent description');
  assertIncludes(inspector.text, '插件身份认证',
    'the inspector does not explain that this is a probability judgment, not plugin identity');
  assert.notEqual(inspector.pill, '打分',
    'the agent node still falls back to the score-question label');

  /* 5 · 保存并重载：节点与两条直出边原样持久化（条件仍是默认布尔）。 */
  await saveNow();
  const saved = await serverTree(TREE_ID);
  const savedAgent = (saved.root.nodes || []).find(node => node.id === agentId);
  assert.ok(savedAgent, 'the agent node disappeared from the saved document');
  assert.equal(savedAgent.question_type, 'agent');
  assert.ok(!savedAgent.instructions,
    'the saved agent document carries custom instructions (' + savedAgent.instructions + ')');
  assert.equal(savedAgent.options == null || savedAgent.options.length === 0, true,
    'the saved agent document carries options');

  await page.reload();
  await page.waitForSelector('#cvStage [data-node-id]', { timeout: 20000 });
  await waitFor(async () => {
    const { app } = await import('/console/routing/app.js');
    return !!(app && app.booted && app.kit && app.changeKind === 'clean');
  }, null, { timeout: 10000 });
  const reloaded = await appSnapshot();
  const reloadedAgent = reloaded.nodes.find(node => node.id === agentId);
  assert.ok(reloadedAgent && reloadedAgent.question_type === 'agent',
    'the agent node did not survive the reload');
  for (const edge of [yesEdge, noEdge]) {
    const persisted = reloaded.edges.find(item => item.id === edge.id);
    assert.ok(persisted, 'edge ' + edge.id + ' disappeared after reload');
    assert.equal(persisted.source_port, edge.source_port);
    assert.equal(persisted.target, edge.target);
    assert.equal(persisted.condition, null,
      'a reloaded boolean agent edge gained a threshold condition');
  }
  const reloadedCard = await agentCardView(agentId);
  assert.equal(reloadedCard.title, 'Agent 请求判断（实验）');
  assert.equal(reloadedCard.desc, '判断是否是 agent 请求（实验）');
  assert.deepEqual(reloadedCard.rows.map(row => row.label), ['是', '否']);
});

/* ── 用户评审 Important 2 · Agent 是/否 边不可取反 ─────────────────────
   spec §3.2.1「输出端口与连线」：Agent 是/否 输出边直接表达端口语义，用户不需要——也不应该能够——
   把它们取反。条件编辑器对 Agent 源边隐藏「取反」复选框（也不给数值阈值编辑器：
   这是布尔边），只读说明替代；唯一提交路径拒绝 {op:'is', value:false}，损坏草稿
   也写不进去。对照组：noul 数值边仍有 算子/阈值 编辑器，非 Agent 布尔边
   （条件节点出边）仍有「取反」并可提交取反——既有行为不受影响。
   a11y：Agent 边没有可聚焦的复选框，浮层打开与 refresh() 重绘后焦点必须落在
   只读说明上（tabindex="-1"），不能留在浮层之外。 */

test('agent edge · negate hidden on yes/no edges and negated condition rejected', async () => {
  await ensureBaselineTree();
  await openCanvas();
  try {
    /* 1 · 拖出 Agent 节点 + target，接 start → agent → target：yes 边是测试对象。
          target 工厂自带默认模型、全图可达，后面的保存才能通过启用级校验。 */
    const first = await libraryDropPoint(0, 0);
    assert.ok(first, 'no blank library drop point for the agent node');
    const agentId = await dropNodeFromLibrary('question-agent', first);
    const second = await libraryDropPoint(first.x + 240, first.y - 40);
    assert.ok(second, 'no blank library drop point for the agent target');
    const agentTarget = await dropNodeFromLibrary('target', second);
    await dragPort('start', 'out', { node: agentId, port: 'in_1' });
    await dragPort(agentId, 'yes', { node: agentTarget, port: 'in_1' });
    const wired = await appSnapshot();
    const agentEdge = wired.edges.find(edge =>
      edge.source === agentId && edge.source_port === 'yes');
    assert.ok(agentEdge, 'the agent yes edge was not created');
    assert.equal(agentEdge.condition, null,
      'the new agent yes edge must default to a null condition');

    /* 2 · 条件浮层：没有「取反」复选框、没有数值阈值编辑器，只有只读说明。 */
    await openEdgeConditionPop(agentEdge.id);
    assert.equal(await page.locator('#cvCondPop [data-cond-field="negate"]').count(), 0,
      'the agent yes/no edge still offers the negate checkbox');
    assert.equal(await page.locator(
      '#cvCondPop [data-cond-field="op"], #cvCondPop [data-cond-field="value"]').count(), 0,
      'the agent yes/no edge still offers the numeric threshold editor');
    assert.equal(await page.locator('#cvCondPop [data-cond-agent-note]').count(), 1,
      'the agent edge condition editor has no read-only port-semantics note');
    const note = (await page.locator('#cvCondPop [data-cond-agent-note]').first().textContent() || '').trim();
    const expectedNote = await page.evaluate(async () => {
      const { t } = await import('/console/i18n.js');
      return t('cv.cond.agentDirect');
    });
    assert.equal(note, expectedNote,
      'the read-only note text does not match cv.cond.agentDirect');

    /* 2b · a11y：Agent 边没有「取反」复选框可聚焦，浮层打开后焦点必须留在
          dialog 内部——落在只读说明上，且该说明不进 Tab 序列（tabindex="-1"）。 */
    const focus = await page.evaluate(() => {
      const pop = document.getElementById('cvCondPop');
      const active = document.activeElement;
      return {
        insidePop: !!(pop && active && pop.contains(active)),
        isNote: !!(active && active.matches && active.matches('#cvCondPop [data-cond-agent-note]')),
        tabIndex: active && active.getAttribute ? active.getAttribute('tabindex') : ''
      };
    });
    assert.equal(focus.insidePop, true,
      'opening the agent-edge condition popup left focus outside the dialog');
    assert.equal(focus.isNote, true,
      'the agent-edge condition popup did not focus the read-only port-semantics note');
    assert.equal(focus.tabIndex, '-1',
      'the focused agent note is in the tab order instead of tabindex="-1"');

    /* 2c · refresh() 重绘同一份表单后，焦点同样回到只读说明（同一处修复）。 */
    const afterRefresh = await page.evaluate(async () => {
      const RTCondPop = await import('/console/routing/condpop.js');
      RTCondPop.refresh();
      const active = document.activeElement;
      return !!(active && active.matches && active.matches('#cvCondPop [data-cond-agent-note]'));
    });
    assert.equal(afterRefresh, true,
      'refresh() repainted the agent-edge condition popup without refocusing the note');

    /* 3 · 连线检查器边分支同样没有「取反」复选框（同一份 formHTML）。 */
    assert.equal(await page.locator('#cvInspectorBody [data-cond-field="negate"]').count(), 0,
      'the agent edge inspector still offers the negate checkbox');

    /* 4 · readForm 在 Agent 边上永远读不出取反（即使表单被注入过控件）。 */
    const formRead = await page.evaluate(async edgeId => {
      const { app } = await import('/console/routing/app.js');
      const RTCondPop = await import('/console/routing/condpop.js');
      const edge = app.graph.edges.find(item => item.id === edgeId);
      const form = document.querySelector('#cvCondPop [data-cond-form="pop"]');
      return RTCondPop.readForm(form, edge, app.graph);
    }, agentEdge.id);
    assert.deepEqual(formRead, { ok: true, condition: null },
      'readForm produced a negated or numeric condition for the agent edge');

    /* 5 · 浮层确认不改写条件：边保持直出（condition null），不产生历史项。 */
    const historyBefore = (await appSnapshot()).history;
    await page.locator('#cvCondPop [data-act="cond-confirm"]').click();
    await waitEdgeCondition(agentEdge.id, null);
    assert.equal(await page.locator('#cvCondPop').isHidden(), true,
      'the condition popup did not close after confirming an unchanged agent edge');
    const historyAfter = (await appSnapshot()).history;
    assert.deepEqual(historyAfter, historyBefore,
      'confirming an unchanged agent edge pushed a history entry');

    /* 6 · 唯一提交路径拒绝 Agent 边上的取反条件（损坏草稿也写不进去）：
          {op:'is', value:false} → error(cv.cond.agentNegateForbidden)；
          null / {op:'is', value:true} → 归一为直出（null）。 */
    const guard = await page.evaluate(async edgeId => {
      const { app } = await import('/console/routing/app.js');
      const RTCondPop = await import('/console/routing/condpop.js');
      const { t } = await import('/console/i18n.js');
      const edge = app.graph.edges.find(item => item.id === edgeId);
      const negated = { op: 'is', value: false };
      const direct = { op: 'is', value: true };
      return {
        commitNegated: RTCondPop.validateAndCommit(edgeId, negated),
        normNegated: RTCondPop.normaliseCondition(edge, negated, app.graph),
        normDirect: RTCondPop.normaliseCondition(edge, direct, app.graph),
        normNull: RTCondPop.normaliseCondition(edge, null, app.graph),
        forbidden: t('cv.cond.agentNegateForbidden'),
        conditionAfter: edge.condition
      };
    }, agentEdge.id);
    assert.equal(guard.commitNegated.ok, false,
      'validateAndCommit accepted a negated condition on the agent yes edge');
    assert.equal(guard.commitNegated.message, guard.forbidden,
      'the rejected-commit message is not the agent-negate i18n message');
    assert.equal(guard.normNegated.ok, false,
      'normaliseCondition accepted a negated condition on the agent yes edge');
    assert.equal(guard.normNegated.message, guard.forbidden,
      'the normalise rejection message is not the agent-negate i18n message');
    assert.equal(guard.normDirect.ok && guard.normDirect.condition === null, true,
      'normaliseCondition did not normalize {op:is,value:true} to direct (null)');
    assert.equal(guard.normNull.ok && guard.normNull.condition === null, true,
      'normaliseCondition did not keep null direct on the agent yes edge');
    assert.equal(guard.conditionAfter, null,
      'the agent yes edge condition changed after rejected commits');

    /* 7 · 对照组：noul 数值边仍有 算子/阈值 编辑器，没有「取反」。 */
    await openEdgeConditionPop('e-domain-and-power');
    assert.equal(await page.locator('#cvCondPop [data-cond-field="op"]').count(), 1,
      'the noul numeric edge lost its operator editor');
    assert.equal(await page.locator('#cvCondPop [data-cond-field="value"]').count(), 1,
      'the noul numeric edge lost its threshold editor');
    assert.equal(await page.locator('#cvCondPop [data-cond-field="negate"]').count(), 0,
      'the noul numeric edge gained a negate checkbox');
    await page.locator('#cvCondPop [data-act="cond-cancel"]').click();

    /* 8 · 对照组：非 Agent 布尔边（条件节点出边）仍有「取反」，且取反可提交。 */
    await openEdgeConditionPop('e-cond-text-or');
    assert.equal(await page.locator('#cvCondPop [data-cond-field="negate"]').count(), 1,
      'the condition-node boolean edge lost its negate checkbox');
    await page.locator('#cvCondPop [data-cond-field="negate"]').check();
    await page.locator('#cvCondPop [data-act="cond-confirm"]').click();
    await waitEdgeCondition('e-cond-text-or', { op: 'is', value: false });

    /* 9 · 保存通过（草稿转 clean，后续用例的页面导航不受 beforeunload 影响）。 */
    await saveNow();
  } finally {
    await ensureBaselineTree();
  }
});

await runIfMain(import.meta.url);

test('reasoning UI · target model rows hide tier controls and hints', async () => {
  /* 无状态契约：画布内嵌快照是模型元数据唯一来源；用一份自带 runtime 的树覆盖
     「模型未声明推理档位」的行内提示（不依赖已删除的模型目录）。 */
  await ensureBaselineTree();
  const baseline = await serverTree(TREE_ID);
  const TREE2 = 'qa-no-reasoning';
  const blankRoot = {
    id: 'root', type: 'graph',
    nodes: [
      { id: 'start', type: 'start' },
      { id: 'target-1', type: 'target',
        models: [{ model: 'deepseek-v3', reasoning: 'high' }], priority: 1 }
    ],
    edges: [{
      id: 'e-start-out-target-1-in_1', source: 'start', source_port: 'out',
      target: 'target-1', target_port: 'in_1', condition: null
    }],
    error_fallback: 'target-1'
  };
  const blankCanvas = { start: { x: 40, y: 180 }, 'target-1': { x: 420, y: 180 } };
  const runtime = {
    backends: {
      providers: JSON.parse(JSON.stringify(baseline.backends.providers)),
      models: [
        { id: 'plain-model', upstream: 'plain-model', provider: 'local', profile: {} },
        JSON.parse(JSON.stringify(baseline.backends.models.find(model => model.id === 'deepseek-v3')))
      ]
    },
    jev: JSON.parse(JSON.stringify(baseline.jev)),
    jev_window: JSON.parse(JSON.stringify(baseline.jev_window)),
    time_periods: JSON.parse(JSON.stringify(baseline.time_periods))
  };
  await api('POST', '/admin/trees', {
    id: TREE2, name: '无推理档位模型组',
    timezone: BASELINE.timezone, sticky: BASELINE.sticky,
    root: blankRoot, canvas: blankCanvas, ...runtime
  });
  await openCanvas();
  assert.equal(await page.evaluate(async id => {
    const { app } = await import('/console/routing/app.js');
    return app.selectTree(id);
  }, TREE2), true, 'switching to the no-reasoning tree was rejected');
  await waitFor(async id => {
    const { app } = await import('/console/routing/app.js');
    return app.treeId === id && app.booted;
  }, TREE2, { timeout: 8000 });

  await clickNode('target-1');
  await waitInspectorBranch('node', 'target-1');
  await showInspectorTab('body');
  const modelSelect = page.locator('#cvInspectorBody [data-model-row] [data-model-field="model"]').first();
  const reasoningSelect = page.locator('#cvInspectorBody [data-model-row] [data-model-field="reasoning"]').first();
  const reasoningHints = page.locator('#cvInspectorBody [data-reasoning-hint]');

  assert.equal(await reasoningSelect.count(), 0);
  /* 未绑定主 KEY：当前值保留为禁用的「当前值」项，不能再选别的快照模型；
     但当前行仍不渲染推理档位控件/提示。 */
  assert.equal(await modelSelect.inputValue(), 'deepseek-v3');
  const currentOption = page.locator(
    '#cvInspectorBody [data-model-row] option[data-model-current-only="1"]');
  assert.equal(await currentOption.count(), 1,
    'current-only option missing: ' + await page.evaluate(() =>
      document.querySelector('#cvInspectorBody [data-model-row]')?.innerHTML || ''));
  const currentState = await currentOption.evaluate(el => ({
    outer: el.outerHTML, disabled: el.disabled, hasAttr: el.hasAttribute('disabled'),
  }));
  assert.equal(currentState.disabled, true,
    'current-only option is not disabled: ' + JSON.stringify(currentState));
  assert.equal(await reasoningSelect.count(), 0);
  assert.equal(await reasoningHints.count(), 0);
});
