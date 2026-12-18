/* RoutePilot 控制台 QA · 检查器用例（Task 11/12：节点/边/图设置、连线条件编辑、选项重命名、校验定位与 API 超时）
   ------------------------------------------------------------------
   本文件只注册用例，不启动服务，也不持有页面状态：真实启动、mock、浏览器、
   管理面 API 与 teardown 全部由 ../console_qa.mjs 提供（同一进程内单页顺序执行）。
   入口：`npm run check:console`（全量）或 `QA_ONLY=<正则> node scripts/console_qa.mjs`；
   也可单独执行：`node scripts/console_qa/inspector.mjs`。
   ------------------------------------------------------------------ */

import assert from 'node:assert/strict';
import path from 'node:path';
import {
  BASELINE,
  EXAMPLE_EDGES,
  EXAMPLE_NODES,
  SECONDARY_JEV_ID,
  TREE_ID,
  api,
  appSnapshot,
  blankPoint,
  clickCanvasAction,
  clickEdge,
  clickNode,
  clearToasts,
  configureCopiedTreeAsBaseline,
  danglingEdgeIds,
  draftStatus,
  dragPort,
  edgeOf,
  ensureBaselineTree,
  expectHttpStatusError,
  expectNever,
  issueCodes,
  mockBase,
  openCanvas,
  openEdgeConditionPop,
  openIssuesPanel,
  QA_ORPHAN_TOKEN_ID,
  QA_SUB_TOKEN_ID,
  page,
  qaRootTokenIds,
  resetExpectedHttpStatusErrors,
  routerBase,
  runIfMain,
  saveNow,
  screenshot,
  serverTree,
  test,
  toastText,
  waitFor,
  expandOptionRow,
  showInspectorTab,
  waitInspectorBranch,
  waitToastIncludes
} from '../console_qa.mjs';

test('7.4-07-selected-edge-inspector', async () => {
  await openCanvas();
  const edgeId = 'e-cap-strong-and-power';
  await clickEdge(edgeId);
  await waitInspectorBranch('edge', edgeId);
  const text = await page.locator('#cvInspectorBody').innerText();
  assert.match(text, /单选题/);
  assert.match(text, /prob\.strong/);
  assert.match(text, /与门-2/);
  assert.match(text, /in_1/);
  assert.match(text, /> 0\.65/);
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
    'numeric edge inspector did not label the edge type');

  await showInspectorTab('adv');
  await page.locator('#cvInspectorBody [data-act="ins-delete-edge"]').click();
  await page.waitForFunction(() => !document.getElementById('cvDeleteModal').hidden, null, { timeout: 3000 });
  assert.equal(await page.locator('#cvDeleteBody li').count(), 1);
  const dialog = await page.locator('#cvDeleteBody').innerText();
  assert.match(dialog, /单选题/);
  assert.match(dialog, /prob\.strong/);
  assert.match(dialog, /与门-2/);
  assert.match(dialog, /in_1/);
  await page.locator('[data-act="delete-confirm"]').click();
  await waitFor(async id => {
    const { app, store } = await import('/console/routing/app.js');
    return (!app.graph.edges.some(edge => edge.id === id));
}, edgeId);
  assert.equal(await page.locator(`#cvEdges path.rtc-edge[data-edge-id="${edgeId}"]`).count(), 0);
  assert.deepEqual(await danglingEdgeIds(), []);
  assert.equal((await issueCodes()).includes('edge_port_missing'), false);

  await clickCanvasAction('cvUndo');
  await waitFor(async id => {
    const { app, store } = await import('/console/routing/app.js');
    return (app.graph.edges.some(edge => edge.id === id));
}, edgeId);
  const restored = await edgeOf(edgeId);
  assert.deepEqual(restored.condition, { op: 'gt', value: 0.65 });
  assert.equal(restored.target, 'and-power');
  assert.equal(restored.target_port, 'in_1');
  assert.equal((await appSnapshot()).kind, 'clean');
});

test('edge-owned conditions · node inspector condition summary is read-only', async () => {
  await openCanvas();
  const edgeId = 'e-cap-strong-and-power';
  const before = (await edgeOf(edgeId)).condition;
  await clickNode('and-power');
  await waitInspectorBranch('node', 'and-power');
  await showInspectorTab('link');

  const summary = page.locator(`#cvInspectorBody [data-cond-edge="${edgeId}"]`);
  assert.equal(await summary.count(), 1);
  assert.equal(await summary.evaluate(element => element.tagName), 'SPAN');
  assert.equal(await summary.getAttribute('data-act'), null);
  assert.equal(await summary.evaluate(element => getComputedStyle(element).cursor), 'default');
  assert.ok(await page.locator('#cvInspectorBody [data-act="ins-slot-remove"]').count(),
    'condition ownership change removed connection management');

  await summary.click();
  await expectNever(() => !document.getElementById('cvCondPop').hidden,
    'node inspector condition summary opened the condition editor');
  assert.deepEqual((await edgeOf(edgeId)).condition, before);
});

test('7.4-08-logic-slot-rows', async () => {
  await openCanvas();
  const before = await appSnapshot();
  await page.locator('[data-lib-kind="logic-and"]').click();
  const andId = await page.evaluate(async known => {
    const { app, store } = await import('/console/routing/app.js');

    const node = app.graph.nodes.find(item =>
      item.type === 'logic' && item.operator === 'and' && known.indexOf(item.id) < 0);
    return node && node.id;

}, before.nodes.map(node => node.id));
  assert.ok(andId, 'AND node was not created');
  await waitFor(async id => {
    const { app, store } = await import('/console/routing/app.js');
    return (app.issues.some(issue =>
    issue.node_id === id && issue.code === 'logic_slot_count'));
}, andId);
  assert.equal(await page.locator(`#cvNodes [data-node-id="${andId}"] .rtc-slot`).count(), 2,
    'a new AND gate must render both input rows');
  assert.equal(await page.locator('#cvNodes [data-node-id="and-power"] .rtc-slot').count(), 3,
    'AND renders its two occupied rows plus the next free slot');
  assert.equal(await page.locator('#cvNodes [data-node-id="or-ctx"]').getAttribute('data-operator'), 'or');
  const orRows = page.locator('#cvNodes [data-node-id="or-ctx"] .rtc-slot');
  assert.equal(await orRows.count(), 3, 'OR renders its two occupied rows plus the next free slot');
  assert.match(await orRows.nth(0).innerText(), /文本条件/);
  assert.match(await orRows.nth(0).innerText(), /in_1/);
  assert.match(await orRows.nth(1).innerText(), /时段条件/);
  assert.match(await orRows.nth(1).innerText(), /in_2/);
  assert.equal(await orRows.nth(2).locator('.rtc-slot-add').count(), 0,
    'empty slot rows no longer render an add chip');
  assert.match(await orRows.nth(2).getAttribute('title'), /检查器|inspector/,
    'the third OR row is the next empty slot');

  /* The AND node was just created (selected + centered): clear selection and pan it
     far off-center so the locate click is the only reason it becomes selected/centered. */
  await page.evaluate(async () => {
    const { app, store } = await import('/console/routing/app.js');

    app.kit.clearSelection();
    app.kit.zoomBy(0.5);

});
  const blank = await blankPoint();
  assert.ok(blank, 'no blank stage point available for panning');
  await page.mouse.move(blank.x, blank.y);
  await page.mouse.down();
  await page.mouse.move(blank.x - 320, blank.y + 190, { steps: 10 });
  await page.mouse.up();
  await page.evaluate(async () => {
    const { app, store } = await import('/console/routing/app.js');
    return (app.kit.clearSelection());
});
  assert.deepEqual(await page.evaluate(async () => {
    const { app, store } = await import('/console/routing/app.js');
    return (app.kit.getSelection());
}), { kind: null, id: null });
  const offCenter = await page.evaluate(id => {
    const stage = document.getElementById('cvStage').getBoundingClientRect();
    const rect = document.querySelector(`[data-node-id="${id}"]`).getBoundingClientRect();
    return Math.hypot(
      rect.left + rect.width / 2 - (stage.left + stage.width / 2),
      rect.top + rect.height / 2 - (stage.top + stage.height / 2));
}, andId);
  assert.ok(offCenter > 120, `AND node was not moved off-center before locate: ${offCenter}px`);

  await openIssuesPanel();
  await page.locator(`#cvIssues [data-issue-node="${andId}"]`).first().click();
  assert.deepEqual(await page.evaluate(async () => {
    const { app, store } = await import('/console/routing/app.js');
    return (app.kit.getSelection());
}), { kind: 'node', id: andId });
  const centered = await page.evaluate(id => {
    const stage = document.getElementById('cvStage').getBoundingClientRect();
    const rect = document.querySelector(`[data-node-id="${id}"]`).getBoundingClientRect();
    return Math.abs(rect.left + rect.width / 2 - (stage.left + stage.width / 2)) < 60 &&
      Math.abs(rect.top + rect.height / 2 - (stage.top + stage.height / 2)) < 60;
}, andId);
  assert.equal(centered, true, 'node issue locate did not center the node');

  await clickNode('and-power');
  await waitInspectorBranch('node', 'and-power');
  assert.deepEqual(await page.locator(
    '#cvInspectorBody [data-field="operator"] option').evaluateAll(
      options => options.map(option => option.value)), ['and', 'or']);
});

test('7.4-09-question-target-rows', async () => {
  await openCanvas();
  await dragPort('cond-text', 'out', { node: 'capability', port: 'in_2' });
  await waitFor(async () => {
    const { app, store } = await import('/console/routing/app.js');
    return (app.graph.edges.some(edge =>
    edge.target === 'capability' && edge.target_port === 'in_2'));
});

  assert.equal(await page.locator('#cvNodes [data-node-id="capability"] .rtc-slot').count(), 3);
  assert.equal(await page.locator('#cvNodes [data-node-id="capability"] .rtc-slots-note').count(), 0,
    'the OR explanation note is still rendered on the card');
  const rows = page.locator('#cvNodes [data-node-id="capability"] .rtc-slot');
  assert.match(await rows.nth(0).innerText(), /开始/);
  assert.match(await rows.nth(0).innerText(), /in_1/);
  assert.equal(await rows.nth(0).locator('[data-start-condition]').count(), 0,
    'the start slot still renders a condition chip');
  assert.doesNotMatch(await rows.nth(0).innerText(), /总是通过|Always passes/);
  assert.match(await rows.nth(1).innerText(), /文本条件/);
  assert.equal((await rows.nth(1).locator('[data-cond-edge]').textContent()).trim(),
    await page.evaluate(async () => {
    const { setLang, t, tf } = await import('/console/i18n.js');
    return (t('cv.cond.direct'));
}));

  const conditionEdgeId = await rows.nth(1).locator('[data-cond-edge]').getAttribute('data-cond-edge');
  await openEdgeConditionPop(conditionEdgeId);
  await page.locator('#cvCondPop [data-cond-field="negate"]').check();
  await page.locator('#cvCondPop [data-act="cond-confirm"]').click();
  await waitFor(async () => {
    const { setLang, t, tf } = await import('/console/i18n.js');

    const row = document.querySelectorAll('#cvNodes [data-node-id="capability"] .rtc-slot')[1];
    return row && row.querySelector('[data-cond-edge]').textContent.trim() === t('cv.cond.negated');

});

  await dragPort('cond-text', 'out', { node: 'strong-target', port: 'in_2' });
  await waitFor(async () => {
    const { app, store } = await import('/console/routing/app.js');
    return (app.graph.edges.some(edge =>
    edge.target === 'strong-target' && edge.target_port === 'in_2'));
});
  assert.equal(await page.locator('#cvNodes [data-node-id="strong-target"] .rtc-slot').count(), 3);
  assert.equal(await page.locator('#cvNodes [data-node-id="strong-target"] .rtc-slots-note').count(), 0,
    'the OR explanation note is still rendered on the target card');
  const targetRows = page.locator('#cvNodes [data-node-id="strong-target"] .rtc-slot');
  assert.match(await targetRows.nth(0).innerText(), /单选题|置信度/);
  assert.match(await targetRows.nth(1).innerText(), /文本条件/);
});

test('Task 11 · option key rename syncs selected/prob source ports and conflicts stay in the editor', async () => {
  await openCanvas();
  await clickNode('capability');
  await waitInspectorBranch('node', 'capability');
  const historyBefore = (await appSnapshot()).history;

  await showInspectorTab('body');
  await expandOptionRow('easy');
  await page.locator('#cvInspectorBody [data-opt-row="easy"] [data-opt-field="key"]').fill('strong');
  await page.locator('#cvInspectorBody [data-act="ins-save-node"]').click();
  await page.waitForFunction(() => {
    const error = document.querySelector('#cvInspectorBody [data-ins-error]');
    return error && !error.hidden && error.textContent.trim().length > 0;
});
  const conflict = (await page.locator('#cvInspectorBody [data-ins-error]').textContent()).trim();
  assert.match(conflict, /已存在|already exists/i);
  assert.match(conflict, /strong/, 'conflict message does not name the blocking option key');
  let snapshot = await appSnapshot();
  assert.deepEqual(snapshot.history, historyBefore, 'conflicting rename pushed history');
  assert.equal(await page.evaluate(async () => {
    const { app, store } = await import('/console/routing/app.js');
const RTGraph = await import('/console/routing/graph.js');
    return (!!RTGraph.findNode(app.graph, 'capability')
    .options.find(option => option.key === 'easy'));
}), true);
  assert.equal(snapshot.edges.find(edge => edge.id === 'e-selected-easy-light').source_port, 'selected.easy');

  await expandOptionRow('easy');
  await page.locator('#cvInspectorBody [data-opt-row="easy"] [data-opt-field="key"]').fill('light');
  await page.locator('#cvInspectorBody [data-act="ins-save-node"]').click();
  await waitFor(async () => {
    const { app, store } = await import('/console/routing/app.js');
    return (app.graph.edges.some(edge => edge.source_port === 'selected.light'));
});
  snapshot = await appSnapshot();
  assert.equal(snapshot.edges.find(edge => edge.id === 'e-selected-easy-light').source_port, 'selected.light');
  assert.equal(snapshot.edges.find(edge => edge.id === 'e-selected-easy-light').condition, null);
  const ports = await page.evaluate(async () => {
    const { app, store } = await import('/console/routing/app.js');
const RTGraph = await import('/console/routing/graph.js');
    return (RTGraph.portsOf(
    RTGraph.findNode(app.graph, 'capability'), app.graph).map(port => port.id));
});
  assert.ok(ports.includes('selected.light') && ports.includes('prob.light'));
  assert.equal(ports.includes('selected.easy'), false);
  assert.equal(await page.locator('#cvNodes [data-node-id="capability"] [data-optkey="light"]').count(), 1);

  await clickCanvasAction('cvUndo');
  await waitFor(async () => {
    const { app, store } = await import('/console/routing/app.js');
    return (app.graph.edges.some(edge => edge.source_port === 'selected.easy'));
});
  snapshot = await appSnapshot();
  assert.equal(await page.evaluate(async () => {
    const { app, store } = await import('/console/routing/app.js');
const RTGraph = await import('/console/routing/graph.js');
    return (RTGraph.findNode(app.graph, 'capability')
    .options.some(option => option.key === 'easy'));
}), true);
  assert.equal(snapshot.edges.some(edge => edge.source_port === 'selected.light'), false);
});

test('Task 11 · swapping two option keys in one save renames every row and follows source ports', async () => {
  await openCanvas();
  await clickNode('capability');
  await waitInspectorBranch('node', 'capability');

  /* easy→strong and strong→light in the same save: every final key is unique, but
     row 1's new key is still held by row 2 until it moves. Two-phase rename must win. */
  await showInspectorTab('body');
  await expandOptionRow('easy');
  await expandOptionRow('strong');
  await page.locator('#cvInspectorBody [data-opt-row="easy"] [data-opt-field="key"]').fill('strong');
  await page.locator('#cvInspectorBody [data-opt-row="strong"] [data-opt-field="key"]').fill('light');
  await page.locator('#cvInspectorBody [data-act="ins-save-node"]').click();
  await waitFor(async () => {
    const { app, store } = await import('/console/routing/app.js');
const RTGraph = await import('/console/routing/graph.js');

    const node = RTGraph.findNode(app.graph, 'capability');
    return node && node.options[0].key === 'strong' && node.options[2].key === 'light';

}, null, { timeout: 4000 });
  assert.equal(await page.locator('#cvInspectorBody [data-ins-error]').isHidden(), true,
    'valid two-key swap was rejected');

  const snapshot = await appSnapshot();
  assert.equal(snapshot.kind, 'behavior');
  assert.equal(JSON.stringify(snapshot).includes('__opt_tmp'), false,
    'temporary rename keys leaked into the graph');
  const edgeById = Object.fromEntries(snapshot.edges.map(edge => [edge.id, edge]));
  assert.equal(edgeById['e-selected-easy-light'].source_port, 'selected.strong',
    'renamed easy row did not follow to selected.strong');
  assert.equal(edgeById['e-cap-strong-and-power'].source_port, 'prob.light',
    'renamed strong row did not follow to prob.light');
  assert.equal(edgeById['e-cap-strong-and-power'].condition.value, 0.65,
    'swap changed an unrelated condition');
  assert.equal(edgeById['e-cap-below-strong-follow'].source_port, 'prob.light');
  assert.equal(edgeById['e-selected-strong-strong'].source_port, 'selected.light');
  assert.equal(edgeById['e-selected-standard-standard'].source_port, 'selected.standard');

  const options = await page.evaluate(async () => {
    const { app, store } = await import('/console/routing/app.js');
const RTGraph = await import('/console/routing/graph.js');
    return (JSON.parse(JSON.stringify(
    RTGraph.findNode(app.graph, 'capability').options)));
});
  assert.deepEqual(options.map(option => option.key), ['strong', 'standard', 'light']);
  assert.equal(options[0].label, '轻量模型', 'label did not stay with the renamed easy row');
  assert.equal(options[2].label, '增强模型', 'label did not stay with the renamed strong row');
  const ports = await page.evaluate(async () => {
    const { app, store } = await import('/console/routing/app.js');
const RTGraph = await import('/console/routing/graph.js');
    return (RTGraph.portsOf(
    RTGraph.findNode(app.graph, 'capability'), app.graph).map(port => port.id));
});
  assert.ok(ports.includes('selected.strong') && ports.includes('prob.strong'));
  assert.ok(ports.includes('selected.light') && ports.includes('prob.light'));
  assert.equal(ports.includes('selected.easy'), false);
  assert.equal(await page.locator('#cvNodes [data-node-id="capability"] [data-optkey="strong"]').count(), 1);
  assert.equal(await page.locator('#cvNodes [data-node-id="capability"] [data-optkey="light"]').count(), 1);
  assert.deepEqual((await appSnapshot()).history, { undo: true, redo: false },
    'two-key swap must be exactly one history entry');

  await clickCanvasAction('cvUndo');
  await waitFor(async () => {
    const { app, store } = await import('/console/routing/app.js');
const RTGraph = await import('/console/routing/graph.js');

    const node = RTGraph.findNode(app.graph, 'capability');
    return node && node.options[0].key === 'easy' && node.options[2].key === 'strong';

});
  const restored = await appSnapshot();
  assert.equal(restored.edges.find(edge => edge.id === 'e-selected-easy-light').source_port, 'selected.easy');
  assert.equal(restored.edges.find(edge => edge.id === 'e-selected-strong-strong').source_port, 'selected.strong');
  assert.equal(restored.edges.find(edge => edge.id === 'e-cap-strong-and-power').source_port, 'prob.strong');
  assert.deepEqual(restored.history, { undo: false, redo: true });
});

test('Task 11 · inspector save and delete bind to the rendered branch, not a silently moved kit selection', async () => {
  await openCanvas();
  await clickNode('capability');
  await waitInspectorBranch('node', 'capability');
  /* Move the kit selection without re-rendering the inspector: the rendered form
     still belongs to capability, so save/delete must use capability's id. */
  await page.evaluate(async () => {
    const { app, store } = await import('/console/routing/app.js');
    return (app.kit.select('node', 'cond-text', true));
});
  assert.deepEqual(await page.evaluate(async () => {
    const { app, store } = await import('/console/routing/app.js');
    return (app.kit.getSelection());
}), { kind: 'node', id: 'cond-text' });
  const condTextBefore = await page.evaluate(async () => {
    const { app, store } = await import('/console/routing/app.js');
const RTGraph = await import('/console/routing/graph.js');
    return (JSON.parse(JSON.stringify(
    RTGraph.findNode(app.graph, 'cond-text'))));
});
  const draft = '只写入渲染时绑定的 capability 节点。';
  await showInspectorTab('body');
  await page.locator('#cvInspectorBody [data-field="instructions"]').fill(draft);
  await page.locator('#cvInspectorBody [data-act="ins-save-node"]').click();
  await waitFor(async value => {
    const { app, store } = await import('/console/routing/app.js');
const RTGraph = await import('/console/routing/graph.js');

    const node = RTGraph.findNode(app.graph, 'capability');
    return node && node.instructions.indexOf(value) >= 0;

}, draft);
  assert.deepEqual(await page.evaluate(async () => {
    const { app, store } = await import('/console/routing/app.js');
const RTGraph = await import('/console/routing/graph.js');
    return (JSON.parse(JSON.stringify(
    RTGraph.findNode(app.graph, 'cond-text'))));
}), condTextBefore,
  'inspector save wrote to the silently moved kit selection');
  await clickCanvasAction('cvUndo');
  await waitFor(async () => {
    const { app, store } = await import('/console/routing/app.js');
const RTGraph = await import('/console/routing/graph.js');
    return (RTGraph.findNode(app.graph, 'capability')
    .instructions.indexOf('只写入') < 0);
});

  /* Option delete resolves the node id from the rendered branch as well. */
  await clickNode('capability');
  await waitInspectorBranch('node', 'capability');
  await page.evaluate(async () => {
    const { app, store } = await import('/console/routing/app.js');
    return (app.kit.select('node', 'cond-text', true));
});
  await page.locator('#cvInspectorBody [data-opt-row="strong"] [data-act="opt-delete"]').click();
  await page.waitForFunction(() => !document.getElementById('cvDeleteModal').hidden, null, { timeout: 3000 });
  const optionDialog = await page.locator('#cvDeleteBody').innerText();
  assert.match(optionDialog, /单选题/);
  assert.match(optionDialog, /selected\.strong/);
  assert.match(optionDialog, /prob\.strong/);
  await page.locator('[data-act="delete-cancel"]').click();

  /* Edge delete lists the rendered edge even when the kit selection points at another. */
  await clickEdge('e-cap-strong-and-power');
  await waitInspectorBranch('edge', 'e-cap-strong-and-power');
  await page.evaluate(async () => {
    const { app, store } = await import('/console/routing/app.js');
    return (app.kit.select('edge', 'e-selected-easy-light', true));
});
  await showInspectorTab('adv');
  await page.locator('#cvInspectorBody [data-act="ins-delete-edge"]').click();
  await page.waitForFunction(() => !document.getElementById('cvDeleteModal').hidden, null, { timeout: 3000 });
  const edgeDialog = await page.locator('#cvDeleteBody').innerText();
  assert.match(edgeDialog, /与门-2/);
  assert.match(edgeDialog, /in_1/);
  await page.locator('[data-act="delete-cancel"]').click();
  assert.equal(await page.locator('#cvDeleteModal').isHidden(), true);
  assert.equal(await page.evaluate(async () => {
    const { app, store } = await import('/console/routing/app.js');
    return (app.graph.edges
    .filter(edge => edge.id === 'e-cap-strong-and-power').length);
}), 1);
});

test('Task 11 · question and condition inspectors edit instructions, options, keywords, periods and criteria', async () => {
  await openCanvas();
  await clickNode('capability');
  await waitInspectorBranch('node', 'capability');
  const original = await page.evaluate(async () => {
    const { app, store } = await import('/console/routing/app.js');
const RTGraph = await import('/console/routing/graph.js');
    return (JSON.parse(JSON.stringify(
    RTGraph.findNode(app.graph, 'capability'))));
});
  const instructions = '这条请求需要哪个能力档位？请结合复杂度与输出长度判断。';
  await showInspectorTab('body');
  await page.locator('#cvInspectorBody [data-field="instructions"]').fill(instructions);
  await expandOptionRow('easy');
  await page.locator('#cvInspectorBody [data-opt-row="easy"] [data-opt-field="label"]').fill('轻量档');
  await page.locator('#cvInspectorBody [data-act="opt-add"]').click();
  const newRow = page.locator('#cvInspectorBody [data-opt-row]').last();
  await newRow.locator('[data-opt-field="key"]').fill('medium');
  await newRow.locator('[data-opt-field="label"]').fill('中档模型');
  await newRow.locator('[data-opt-field="capability"]').fill('中等复杂度写作与总结。');
  await page.locator('#cvInspectorBody [data-act="ins-save-node"]').click();
  await waitFor(async () => {
    const { app, store } = await import('/console/routing/app.js');
const RTGraph = await import('/console/routing/graph.js');

    const node = RTGraph.findNode(app.graph, 'capability');
    return node && node.options.length === 4 && node.instructions.indexOf('复杂度') >= 0;

});
  let snapshot = await appSnapshot();
  assert.equal(snapshot.kind, 'behavior');
  assert.equal(await page.evaluate(async () => {
    const { app, store } = await import('/console/routing/app.js');
const RTGraph = await import('/console/routing/graph.js');
    return (!!RTGraph.findNode(app.graph, 'capability')
    .options.find(option => option.key === 'easy'));
}), true);
  const saved = await page.evaluate(async () => {
    const { app, store } = await import('/console/routing/app.js');
const RTGraph = await import('/console/routing/graph.js');
    return (JSON.parse(JSON.stringify(
    RTGraph.findNode(app.graph, 'capability'))));
});
  assert.equal(saved.options.find(option => option.key === 'easy').label, '轻量档');
  assert.deepEqual(saved.options.find(option => option.key === 'medium'),
    { key: 'medium', label: '中档模型', capability: '中等复杂度写作与总结。' });
  await clickCanvasAction('cvUndo');
  await waitFor(async () => {
    const { app, store } = await import('/console/routing/app.js');
const RTGraph = await import('/console/routing/graph.js');
    return (RTGraph.findNode(app.graph, 'capability').options.length === 3);
});
  snapshot = await appSnapshot();
  const undone = await page.evaluate(async () => {
    const { app, store } = await import('/console/routing/app.js');
const RTGraph = await import('/console/routing/graph.js');
    return (JSON.parse(JSON.stringify(
    RTGraph.findNode(app.graph, 'capability'))));
});
  assert.equal(undone.instructions, original.instructions);
  assert.equal(undone.options.find(option => option.key === 'easy').label, original.options[0].label);

  await clickNode('cond-text');
  await waitInspectorBranch('node', 'cond-text');
  await page.locator('#cvInspectorBody [data-field="keywords"]').fill('抢修, 停电, 电梯, 故障');
  await page.locator('#cvInspectorBody [data-act="ins-save-node"]').click();
  await waitFor(async () => {
    const { app, store } = await import('/console/routing/app.js');
const RTGraph = await import('/console/routing/graph.js');

    const node = RTGraph.findNode(app.graph, 'cond-text');
    return node && node.contains_any.indexOf('电梯') >= 0;

});
  assert.deepEqual(await page.evaluate(async () => {
    const { app, store } = await import('/console/routing/app.js');
const RTGraph = await import('/console/routing/graph.js');
    return (RTGraph.findNode(app.graph, 'cond-text').contains_any);
}),
    ['抢修', '停电', '电梯', '故障']);
  assert.equal(await page.locator('#cvNodes [data-node-id="cond-text"] [data-kw="电梯"]').count(), 1);
  await clickCanvasAction('cvUndo');
  await waitFor(async () => {
    const { app, store } = await import('/console/routing/app.js');
const RTGraph = await import('/console/routing/graph.js');
    return (RTGraph.findNode(app.graph, 'cond-text').contains_any.indexOf('电梯') < 0);
});

  await clickNode('cond-peak');
  await waitInspectorBranch('node', 'cond-peak');
  await page.locator('#cvInspectorBody [data-field="periods"] input[value="normal"]').check();
  await page.locator('#cvInspectorBody [data-act="ins-save-node"]').click();
  await waitFor(async () => {
    const { app, store } = await import('/console/routing/app.js');
const RTGraph = await import('/console/routing/graph.js');

    const node = RTGraph.findNode(app.graph, 'cond-peak');
    return node && node.periods.indexOf('normal') >= 0;

});
  assert.deepEqual(await page.evaluate(async () => {
    const { app, store } = await import('/console/routing/app.js');
const RTGraph = await import('/console/routing/graph.js');
    return (RTGraph.findNode(app.graph, 'cond-peak').periods);
}),
    ['peak', 'normal']);
  assert.equal(await page.locator('#cvNodes [data-node-id="cond-peak"] [data-period="normal"]').count(), 1);
  await clickCanvasAction('cvUndo');
  await waitFor(async () => {
    const { app, store } = await import('/console/routing/app.js');
const RTGraph = await import('/console/routing/graph.js');
    return (RTGraph.findNode(app.graph, 'cond-peak').periods.length === 1);
});

  const beforeScore = await appSnapshot();
  await page.locator('[data-lib-kind="question-score"]').click();
  const scoreIds = await page.evaluate(async known => {
    const { app, store } = await import('/console/routing/app.js');
    return (app.graph.nodes
    .filter(node => node.type === 'question' && node.question_type === 'score' && known.indexOf(node.id) < 0)
    .map(node => node.id));
}, beforeScore.nodes.map(node => node.id));
  assert.equal(scoreIds.length, 1);
  await waitInspectorBranch('node', scoreIds[0]);
  await page.locator('#cvInspectorBody [data-field="criteria"]').fill('2, 5, 9');
  await page.locator('#cvInspectorBody [data-act="ins-save-node"]').click();
  await waitFor(async id => {
    const { app, store } = await import('/console/routing/app.js');
const RTGraph = await import('/console/routing/graph.js');

    const node = RTGraph.findNode(app.graph, id);
    return node && JSON.stringify(node.criteria) === '[2,5,9]';

}, scoreIds[0]);
});

test('Task 11 · logic and target inspectors edit operator, models and priority with reasoning UI hidden', async () => {
  await openCanvas();
  await clickNode('and-power');
  await waitInspectorBranch('node', 'and-power');
  const noopHistory = (await appSnapshot()).history;
  await page.locator('#cvInspectorBody [data-act="ins-save-node"]').click();
  await page.waitForTimeout(50);
  assert.deepEqual((await appSnapshot()).history, noopHistory, 'no-op node save pushed history');
  await showInspectorTab('body');
  await page.locator('#cvInspectorBody [data-field="operator"]').selectOption('or');
  await page.locator('#cvInspectorBody [data-act="ins-save-node"]').click();
  await waitFor(async () => {
    const { app, store } = await import('/console/routing/app.js');
const RTGraph = await import('/console/routing/graph.js');
    return (RTGraph.findNode(app.graph, 'and-power').operator === 'or');
});
  assert.equal(await page.locator('#cvNodes [data-node-id="and-power"]').getAttribute('data-operator'), 'or');
  await clickCanvasAction('cvUndo');
  await waitFor(async () => {
    const { app, store } = await import('/console/routing/app.js');
const RTGraph = await import('/console/routing/graph.js');
    return (RTGraph.findNode(app.graph, 'and-power').operator === 'and');
});

  await clickNode('strong-target');
  await waitInspectorBranch('node', 'strong-target');
  const modelIds = await page.evaluate(() => Array.from(
    document.querySelectorAll('#cvInspectorBody [data-model-field="model"] option')).map(option => option.value));
  assert.ok(modelIds.includes('deepseek-v3') && modelIds.includes('qwen3-32b') && modelIds.includes('qwen3-8b'),
    'model options do not come from /admin/models: ' + modelIds.join(','));
  assert.equal(await page.locator('#cvInspectorBody [data-model-field="reasoning"]').count(), 0,
    'the reasoning tier editor must not be rendered');
  assert.doesNotMatch(
    await page.locator('#cvNodes [data-node-id="strong-target"] .rtc-tbody').innerText(),
    /·\s*(low|medium|high)/,
    'target cards must not expose reasoning tiers');

  const historyBefore = (await appSnapshot()).history;
  await page.locator('#cvInspectorBody [data-field="priority"]').fill('1');
  await page.locator('#cvInspectorBody [data-act="ins-save-node"]').click();
  await page.waitForFunction(() => {
    const error = document.querySelector('#cvInspectorBody [data-ins-error]');
    return error && !error.hidden && error.textContent.trim().length > 0;
  });
  assert.match((await page.locator('#cvInspectorBody [data-ins-error]').textContent()).trim(), /priority/i);
  assert.deepEqual((await appSnapshot()).history, historyBefore, 'duplicate priority pushed history');
  assert.equal(await page.evaluate(async () => {
    const { app, store } = await import('/console/routing/app.js');
    const RTGraph = await import('/console/routing/graph.js');
    return RTGraph.findNode(app.graph, 'strong-target').priority;
  }), 3);

  await page.locator('#cvInspectorBody [data-field="priority"]').fill('7');
  await page.locator('#cvInspectorBody [data-model-field="model"]').first().selectOption('deepseek-v3');
  await clearToasts();
  await page.locator('#cvInspectorBody [data-act="ins-save-node"]').click();
  await waitToastIncludes('已应用');
  await waitFor(async () => {
    const { app, store } = await import('/console/routing/app.js');
    const RTGraph = await import('/console/routing/graph.js');
    const node = RTGraph.findNode(app.graph, 'strong-target');
    return node && node.priority === 7 && node.models.length === 1 &&
      node.models[0].model === 'deepseek-v3' &&
      !Object.prototype.hasOwnProperty.call(node.models[0], 'reasoning');
  });
  const target = await page.evaluate(async () => {
    const { app, store } = await import('/console/routing/app.js');
    const RTGraph = await import('/console/routing/graph.js');
    return JSON.parse(JSON.stringify(RTGraph.findNode(app.graph, 'strong-target')));
  });
  assert.equal('strategy' in target, false);
  assert.equal('capability' in target, false);
  assert.match(await page.locator('#cvNodes [data-node-id="strong-target"]').innerText(),
    /deepseek-v3/, 'the target card must reflect the applied model');
  /* 再点一次「应用」：没有改动时也要有可见反馈，不能静默。 */
  await clearToasts();
  await page.locator('#cvInspectorBody [data-act="ins-save-node"]').click();
  await waitToastIncludes('没有需要应用的修改');
  await clickCanvasAction('cvUndo');
  await waitFor(async () => {
    const { app, store } = await import('/console/routing/app.js');
    const RTGraph = await import('/console/routing/graph.js');
    const node = RTGraph.findNode(app.graph, 'strong-target');
    return node && node.priority === 3 && node.models[0].model === 'qwen3-32b' &&
      node.models[0].reasoning === 'medium';
  });

  assert.equal(await page.locator('#cvInspectorBody [data-act="model-add"]').count(), 0,
    'the target inspector no longer offers adding a second model');
  await page.locator('#cvInspectorBody [data-act="ins-save-node"]').click();
  await waitFor(async () => {
    const { app } = await import('/console/routing/app.js');
    const RTGraph = await import('/console/routing/graph.js');
    const node = RTGraph.findNode(app.graph, 'strong-target');
    return node && node.models.length === 1 &&
      node.models.every(item => !Object.prototype.hasOwnProperty.call(item, 'reasoning'));
  });
});

test('Task 11 · graph settings edit name/timezone/sticky/fallbacks, show limits and reject an invalid timezone', async () => {
  await openCanvas();
  await waitInspectorBranch('graph', 'root');
  assert.equal(await page.locator('#cvInspectorBody [data-field="name"]').inputValue(), BASELINE.name);
  await showInspectorTab('body');
  assert.equal(await page.locator('#cvInspectorBody [data-field="timezone"]').inputValue(), BASELINE.timezone);
  assert.equal(await page.locator('#cvInspectorBody [data-field="sticky"]').isChecked(), true);
  assert.equal(await page.locator('#cvInspectorBody [data-field="stickyTtl"]').inputValue(), '1800');
  assert.equal(await page.locator('#cvInspectorBody [data-field="fallback"]').inputValue(), 'light-target');
  /* 兜底目标下拉同样不能泄露档位（示例图的 5 个目标都带非空档位）。 */
  const fallbackOptions = await page.evaluate(() => Array.from(
    document.querySelectorAll('#cvInspectorBody [data-field="fallback"] option'))
    .map(option => option.textContent.trim()));
  assert.ok(fallbackOptions.length > 1, 'fallback options missing: ' + fallbackOptions.join(','));
  fallbackOptions.forEach(textValue => assert.doesNotMatch(textValue, /·\s*(low|medium|high)/,
    'fallback options must not expose reasoning tiers: ' + textValue));
  const limitRows = await page.evaluate(async () => {
    const { app, store } = await import('/console/routing/app.js');

    const read = name => {
      const row = document.querySelector('#cvInspectorBody [data-limit="' + name + '"] b');
      return row ? row.textContent.trim() : null;
};
    const graph = app.graph;
    return {
      nodes: read('nodes'), edges: read('edges'),
      questions: read('questions'), waves: read('waves'),
      counts: {
        nodes: graph.nodes.length,
        edges: graph.edges.length,
        questions: graph.nodes.filter(node => node.type === 'question').length
}
};

});
  assert.deepEqual(limitRows.counts, { nodes: EXAMPLE_NODES, edges: EXAMPLE_EDGES, questions: 3 });
  assert.equal(limitRows.nodes, EXAMPLE_NODES + ' / 200');
  assert.equal(limitRows.edges, EXAMPLE_EDGES + ' / 400');
  assert.equal(limitRows.questions, '3 / 32');
  assert.equal(limitRows.waves, '≤ 8');

  const noopHistory = (await appSnapshot()).history;
  await page.locator('#cvInspectorBody [data-act="ins-save-graph"]').click();
  await page.waitForTimeout(50);
  assert.deepEqual((await appSnapshot()).history, noopHistory, 'no-op graph save pushed history');

  const historyBefore = (await appSnapshot()).history;
  await page.locator('#cvInspectorBody [data-field="timezone"]').fill('Mars/Phobos');
  await page.locator('#cvInspectorBody [data-act="ins-save-graph"]').click();
  await page.waitForFunction(() => {
    const error = document.querySelector('#cvInspectorBody [data-ins-error]');
    return error && !error.hidden && error.textContent.trim().length > 0;
});
  assert.match((await page.locator('#cvInspectorBody [data-ins-error]').textContent()).trim(), /时区|timezone/i);
  assert.equal(await page.evaluate(async () => {
    const { app, store } = await import('/console/routing/app.js');
    return (app.tree.timezone);
}), BASELINE.timezone);
  assert.deepEqual((await appSnapshot()).history, historyBefore);

  await page.locator('#cvInspectorBody [data-field="name"]').fill('电力优先决策组 · v2');
  await page.locator('#cvInspectorBody [data-field="timezone"]').fill('UTC');
  await page.locator('#cvInspectorBody [data-field="sticky"]').uncheck();
  await page.locator('#cvInspectorBody [data-field="stickyTtl"]').fill('900');
  await page.locator('#cvInspectorBody [data-field="fallback"]').selectOption('power-target');
  await page.locator('#cvInspectorBody [data-act="ins-save-graph"]').click();
  await waitFor(async () => {
    const { app, store } = await import('/console/routing/app.js');
    return (app.tree.name === '电力优先决策组 · v2' &&
    app.tree.timezone === 'UTC' && app.tree.sticky.enabled === false &&
    app.tree.sticky.ttl_seconds === 900 && app.graph.error_fallback === 'power-target');
});
  const snapshot = await appSnapshot();
  assert.equal(snapshot.kind, 'behavior');
  assert.equal(await page.evaluate(async () => {
    const { app, store } = await import('/console/routing/app.js');
    return (app.graph.error_fallback);
}), 'power-target');
  await clickCanvasAction('cvUndo');
  await waitFor(async expected => {
    const { app, store } = await import('/console/routing/app.js');
    return (app.tree.name === expected.name &&
    app.tree.timezone === expected.timezone && app.tree.sticky.enabled === true &&
    app.tree.sticky.ttl_seconds === expected.sticky.ttl_seconds &&
    app.graph.error_fallback === 'light-target');
}, BASELINE);
  assert.deepEqual((await appSnapshot()).history, { undo: false, redo: true });
});

test('Task 9 · graph settings choose a JEV and refresh the runtime from the database catalog', async () => {
  const baseline = await ensureBaselineTree();
  await openCanvas();
  await waitInspectorBranch('graph', 'root');

  /* JEV 下拉来自数据库 JEV 目录；首项是「不使用 JEV」，当前快照的 default 选中。 */
  await showInspectorTab('adv');
  const options = await page.evaluate(() => Array.from(
    document.querySelectorAll('#cvInspectorBody [data-field="jev"] option'))
    .map(option => ({ value: option.value, text: option.textContent.trim() })));
  assert.equal(options[0].value, '', 'the JEV select has no "no JEV" option');
  assert.equal(options[0].text, await page.evaluate(async () => {
    const { t } = await import('/console/i18n.js');
    return t('cv.ins.jevNone');
}));
  const defaultOption = options.find(option => option.value === 'default');
  assert.ok(defaultOption, 'the database JEV default service is missing from the select');
  assert.match(defaultOption.text, /default · d1-2b/, 'JEV option does not show id · model');
  const secondaryOption = options.find(option => option.value === SECONDARY_JEV_ID);
  assert.ok(secondaryOption, 'the second database JEV service is missing from the select');
  assert.match(secondaryOption.text, new RegExp(SECONDARY_JEV_ID + ' · ' + 'd1-2B'),
    'JEV option label does not include the model');
  assert.equal(await page.locator('#cvInspectorBody [data-field="jev"]').inputValue(), 'default');
  assert.match(await page.locator('#cvInspectorBody [data-runtime-summary]').textContent(), /1024\/4096/,
    'the runtime summary does not show the canvas JEV window');

  /* 应用 JEV 选择 = 同一个历史项里替换 runtime.jev 与 runtime.jev_window（原子）。 */
  const historyBefore = await page.evaluate(async () => {
    const { store } = await import('/console/routing/app.js');
    return store.undoStack.length;
});
  await page.locator('#cvInspectorBody [data-field="jev"]').selectOption(SECONDARY_JEV_ID);
  await page.locator('#cvInspectorBody [data-act="ins-save-graph"]').click();
  await waitFor(async () => {
    const { app } = await import('/console/routing/app.js');
    return !!(app.tree.runtime && app.tree.runtime.jev &&
      app.tree.runtime.jev.id === 'jev-secondary');
}, null, { timeout: 8000 });
  const applied = await page.evaluate(async () => {
    const { app, store } = await import('/console/routing/app.js');
    return ({
    jev: app.tree.runtime.jev,
    window: app.tree.runtime.jev_window,
    kind: app.kind(),
    history: store.undoStack.length
});
});
  assert.deepEqual(applied.window, { input_tokens: 2048, context_tokens: 8192 },
    'the JEV selection did not replace the window from the same service');
  assert.equal(applied.kind, 'behavior');
  assert.equal(applied.history, historyBefore + 1,
    'JEV selection + graph settings were not a single history entry');
  assert.equal(applied.jev.base_url, mockBase);

  /* 撤销必须同时恢复服务与窗口（不允许混用两个服务的配置）。 */
  await clickCanvasAction('cvUndo');
  await waitFor(async () => {
    const { app } = await import('/console/routing/app.js');
    return !!(app.tree.runtime && app.tree.runtime.jev &&
      app.tree.runtime.jev.id === 'default' &&
      app.tree.runtime.jev_window.input_tokens === 1024 &&
      app.tree.runtime.jev_window.context_tokens === 4096);
}, null, { timeout: 8000 });

  /* 含问题节点时选择「不使用 JEV」是本地硬错误：不写历史、不改草稿。 */
  const beforeReject = await page.evaluate(async () => {
    const { app, store } = await import('/console/routing/app.js');
    return ({ history: store.undoStack.length, jev: app.tree.runtime.jev });
});
  await page.locator('#cvInspectorBody [data-field="jev"]').selectOption('');
  await page.locator('#cvInspectorBody [data-act="ins-save-graph"]').click();
  await page.waitForFunction(() => {
    const error = document.querySelector('#cvInspectorBody [data-ins-error]');
    return error && !error.hidden && error.textContent.trim().length > 0;
});
  assert.equal((await page.locator('#cvInspectorBody [data-ins-error]').textContent()).trim(),
    await page.evaluate(async () => {
      const { t } = await import('/console/i18n.js');
      return t('cv.ins.errJevRequired');
}), 'a question canvas accepted "no JEV"');
  const afterReject = await page.evaluate(async () => {
    const { app, store } = await import('/console/routing/app.js');
    return ({ history: store.undoStack.length, jev: app.tree.runtime.jev, kind: app.kind() });
});
  assert.deepEqual(afterReject, Object.assign({}, beforeReject, { kind: 'clean' }),
    'a rejected JEV selection mutated the draft or history');

  /* 「从数据库刷新运行配置」：基线快照与目录逐字段一致 → 无变更提示、不写历史。 */
  const beforeRefresh = await page.evaluate(async () => {
    const { store } = await import('/console/routing/app.js');
    return store.undoStack.length;
});
  await page.locator('#cvInspectorBody [data-act="ins-refresh-runtime"]').click();
  await waitFor(async () => {
    const { app } = await import('/console/routing/app.js');
    const { t } = await import('/console/i18n.js');
    return app.lastToast === t('cv.ins.runtimeUnchanged');
}, null, { timeout: 8000 });
  assert.equal(await page.evaluate(async () => {
    const { store } = await import('/console/routing/app.js');
    return store.undoStack.length;
}), beforeRefresh, 'a no-op runtime refresh pushed history');

  /* 目录漂移的画布：快照 provider/JEV 端点与数据库不同，刷新必须从目录重建快照。 */
  const drifted = JSON.parse(JSON.stringify(baseline));
  const driftedId = 'qa-runtime-refresh';
  drifted.backends.providers = drifted.backends.providers.map(provider =>
    Object.assign({}, provider, { base_url: 'http://stale-provider.test/v1' }));
  drifted.jev = Object.assign({}, drifted.jev, { base_url: 'http://stale-jev.test' });
  await api('POST', '/admin/trees', {
    id: driftedId,
    name: '目录漂移的画布',
    timezone: BASELINE.timezone,
    sticky: BASELINE.sticky,
    root: drifted.root,
    canvas: drifted.canvas,
    backends: drifted.backends,
    jev: drifted.jev,
    jev_window: drifted.jev_window,
    time_periods: drifted.time_periods
});
  await page.evaluate(async id => {
    const { app } = await import('/console/routing/app.js');
    return app.selectTree(id);
}, driftedId);
  await waitFor(async id => {
    const { app } = await import('/console/routing/app.js');
    return (app.treeId === id && app.booted && app.kind() === 'clean');
}, driftedId, { timeout: 8000 });
  await waitInspectorBranch('graph', 'root');
  const refreshHistory = await page.evaluate(async () => {
    const { store } = await import('/console/routing/app.js');
    return store.undoStack.length;
});
  await page.locator('#cvInspectorBody [data-act="ins-refresh-runtime"]').click();
  const refreshedProviderUrl = mockBase + '/v1';
  await waitFor(async expected => {
    const { app } = await import('/console/routing/app.js');
    return app.tree.runtime.backends.providers[0].base_url === expected;
}, refreshedProviderUrl, { timeout: 8000 });
  const refreshed = await page.evaluate(async () => {
    const { app, store } = await import('/console/routing/app.js');
    return ({
    provider: app.tree.runtime.backends.providers[0].base_url,
    jev: app.tree.runtime.jev.base_url,
    window: app.tree.runtime.jev_window,
    kind: app.kind(),
    history: store.undoStack.length
});
});
  assert.equal(refreshed.jev, mockBase, 'refresh did not replace the canvas JEV endpoint from the catalog');
  assert.deepEqual(refreshed.window, { input_tokens: 1024, context_tokens: 4096 });
  assert.equal(refreshed.kind, 'behavior');
  assert.equal(refreshed.history, refreshHistory + 1, 'refresh was not a single history entry');
  await clickCanvasAction('cvUndo');
  await waitFor(async () => {
    const { app } = await import('/console/routing/app.js');
    return app.tree.runtime.backends.providers[0].base_url === 'http://stale-provider.test/v1';
}, null, { timeout: 8000 });
  assert.equal(await page.evaluate(async () => {
    const { app } = await import('/console/routing/app.js');
    return app.tree.runtime.jev.base_url;
}), 'http://stale-jev.test', 'undo did not restore the pre-refresh JEV snapshot');
  await ensureBaselineTree();
  await openCanvas();
});

test('Task 11 · Backspace inside editor inputs is safe, all overlays close with Esc and labels are locatable', async () => {
  await openCanvas();
  const before = await appSnapshot();
  await clickNode('capability');
  await waitInspectorBranch('node', 'capability');
  await showInspectorTab('body');
  await page.locator('#cvInspectorBody [data-field="instructions"]').click();
  await page.keyboard.press('Backspace');
  await page.keyboard.press('Delete');
  await expectNever(() => !document.getElementById('cvDeleteModal').hidden,
    'Delete/Backspace in an inspector input opened the delete confirmation');
  assert.equal((await appSnapshot()).nodes.length, before.nodes.length);
  /* Backspace 会改动输入框 → 新守卫会在下一次切换选中前要求确认；先还原草稿。 */
  await page.locator('#cvInspectorBody [data-act="ins-revert"]').click();

  const edgeId = 'e-cap-strong-and-power';
  await openEdgeConditionPop(edgeId);
  const popAria = await page.evaluate(() => ({
    role: document.getElementById('cvCondPop').getAttribute('role'),
    label: document.getElementById('cvCondPop').getAttribute('aria-label')
}));
  assert.equal(popAria.role, 'dialog');
  assert.equal(popAria.label, await page.evaluate(async () => {
    const { setLang, t, tf } = await import('/console/i18n.js');
    return (t('cv.condTitle'));
}));
  assert.equal(await page.locator('#cvInspector').getAttribute('aria-label'),
    await page.evaluate(async () => {
    const { setLang, t, tf } = await import('/console/i18n.js');
    return (t('cv.inspector'));
}));
  await page.locator('#cvCondPop [data-cond-field="value"]').click();
  await page.keyboard.press('Backspace');
  await page.keyboard.press('Delete');
  await page.keyboard.press('Escape');
  assert.equal(await page.locator('#cvCondPop').isHidden(), true);

  const point = await blankPoint();
  await dragPort('capability', 'prob.easy', point);
  await page.waitForFunction(() => !document.getElementById('cvQuick').hidden, null, { timeout: 3000 });
  await page.keyboard.press('Escape');
  assert.equal(await page.locator('#cvQuick').isHidden(), true);

  await clickNode('and-power');
  await page.keyboard.press('Delete');
  await page.waitForFunction(() => !document.getElementById('cvDeleteModal').hidden, null, { timeout: 3000 });
  await page.keyboard.press('Escape');
  assert.equal(await page.locator('#cvDeleteModal').isHidden(), true);

  await openIssuesPanel();
  await page.keyboard.press('Escape');
  assert.equal(await page.locator('#cvIssues').isHidden(), true);
});

test('Task 11 · admin API timeout rejects a hung request with a clear localized error', async () => {
  await openCanvas();
  let held = null;
  const hung = async route => { held = route; };
  const timeoutProbe = url => url.pathname === '/admin/time-periods' && url.searchParams.has('timeout-probe');
  await page.route(timeoutProbe, hung);
  try {
    const result = await page.evaluate(async () => {
      const { api } = await import('/console/api.js');
      const { tf } = await import('/console/i18n.js');
      const path = '/admin/time-periods?timeout-probe=1';
      try {
        await api.req('GET', path, undefined, { timeoutMs: 1000 });
        return { threw: false };
} catch (error) {
        return {
          threw: true,
          timeout: error.timeout === true,
          status: error.status,
          message: error.message,
          expected: tf('api.timeout', { seconds: 1, path: path })
};
}
});
    assert.equal(result.threw, true, 'hung admin request did not reject');
    assert.equal(result.timeout, true, 'timeout error is not marked: ' + result.message);
    assert.equal(result.status, 0);
    assert.equal(result.message, result.expected, 'timeout error message is not the localized clear message');
} finally {
    if (held) { try { await held.abort(); } catch { /* already gone */ } }
    await page.unroute(timeoutProbe);
}
});

test('Task 12 · timezone/sticky are behavior while title/name are display changes', async () => {
  await ensureBaselineTree();
  await openCanvas();
  await waitInspectorBranch('graph', 'root');
  await showInspectorTab('body');
  await page.locator('#cvInspectorBody [data-field="timezone"]').fill('UTC');
  await page.locator('#cvInspectorBody [data-act="ins-save-graph"]').click();
  await waitFor(async () => {
    const { app, store } = await import('/console/routing/app.js');
    return (app.tree.timezone === 'UTC');
});
  let badge = await draftStatus();
  assert.equal(badge.kind, 'behavior', 'timezone change was not classified as behavior');
  assert.equal(badge.state, 'unpublished');
  assert.equal(badge.text, await page.evaluate(async () => {
    const { setLang, t, tf } = await import('/console/i18n.js');
    return (t('cv.status.unpublished'));
}));
  await clickCanvasAction('cvUndo');
  await waitFor(async expected => {
    const { app, store } = await import('/console/routing/app.js');
    return (app.tree.timezone === expected && app.kind() === 'clean');
}, BASELINE.timezone);

  await clickNode('capability');
  await waitInspectorBranch('node', 'capability');
  await page.locator('#cvInspectorBody [data-field="title"]').fill('能力分档（展示标题）');
  await page.locator('#cvInspectorBody [data-act="ins-save-node"]').click();
  await waitFor(async () => {
    const { app, store } = await import('/console/routing/app.js');
    return (app.graph.nodes.find(node => node.id === 'capability').title === '能力分档（展示标题）');
});
  badge = await draftStatus();
  assert.equal(badge.kind, 'display', 'question title was not classified as display');
  assert.equal(badge.state, 'unpublished');

  /* 页面不再写档位：保存一次目标会清掉 example.json 的存量档位，属于行为变更；
     之后标题修改才是纯展示变更。 */
  await clickNode('strong-target');
  await waitInspectorBranch('node', 'strong-target');
  await page.locator('#cvInspectorBody [data-act="ins-save-node"]').click();
  await waitFor(async () => {
    const { app, store } = await import('/console/routing/app.js');
    const RTGraph = await import('/console/routing/graph.js');
    const node = RTGraph.findNode(app.graph, 'strong-target');
    return node && node.models.every(item => !Object.prototype.hasOwnProperty.call(item, 'reasoning'));
  });
  badge = await draftStatus();
  assert.equal(badge.kind, 'behavior', 'clearing legacy reasoning tiers was not classified as behavior');
  assert.equal(badge.state, 'unpublished');
  await saveNow();
  const clearedRevision = (await serverTree(TREE_ID)).tree_revision;

  await clickNode('strong-target');
  await waitInspectorBranch('node', 'strong-target');
  await page.locator('#cvInspectorBody [data-field="title"]').fill('强推理（展示标题）');
  await page.locator('#cvInspectorBody [data-act="ins-save-node"]').click();
  await waitFor(async () => {
    const { app, store } = await import('/console/routing/app.js');
    return (app.graph.nodes.find(node => node.id === 'strong-target').title === '强推理（展示标题）');
});
  badge = await draftStatus();
  assert.equal(badge.kind, 'display', 'target title was not classified as display');
  assert.equal(badge.state, 'unpublished');

  await page.evaluate(async () => {
    const { app, store } = await import('/console/routing/app.js');
    return (app.kit.clearSelection());
});
  await waitInspectorBranch('graph', 'root');
  await page.locator('#cvInspectorBody [data-field="name"]').fill('展示字段决策组');
  await page.locator('#cvInspectorBody [data-act="ins-save-graph"]').click();
  await waitFor(async () => {
    const { app, store } = await import('/console/routing/app.js');
    return (app.tree.name === '展示字段决策组');
});
  badge = await draftStatus();
  assert.equal(badge.kind, 'display', 'tree name was not classified as display');
  assert.equal(badge.state, 'unpublished');
  assert.equal(badge.text, await page.evaluate(async () => {
    const { setLang, t, tf } = await import('/console/i18n.js');
    return (t('cv.status.unpublished'));
}));

  await saveNow();
  const server = await serverTree(TREE_ID);
  assert.equal(server.tree_revision, clearedRevision,
    'a display-only save changed the server tree_revision');
  assert.equal(server.name, '展示字段决策组');
  assert.equal(server.root.nodes.find(node => node.id === 'capability').title, '能力分档（展示标题）');
  assert.equal(server.root.nodes.find(node => node.id === 'strong-target').title, '强推理（展示标题）');
});

test('P0 inspector applies to draft and lifecycle explains the enable state', async () => {
  await ensureBaselineTree();
  await openCanvas();
  await clickNode('capability');
  await waitInspectorBranch('node', 'capability');
  const apply = page.locator('#cvInspectorBody [data-act="ins-save-node"]');
  assert.equal((await apply.textContent()).trim(), await page.evaluate(async () => {
    const { t } = await import('/console/i18n.js');
    return t('cv.ins.apply');
  }));
  const writes = [];
  const onRequest = request => {
    if (request.method() !== 'PUT' && request.method() !== 'POST') return;
    const path = new URL(request.url()).pathname;
    if (path === '/admin/trees/' + TREE_ID || path === '/admin/trees/' + TREE_ID + '/enable') {
      writes.push(request.method() + ' ' + path);
    }
  };
  page.on('request', onRequest);
  try {
    await showInspectorTab('body');
    await page.locator('#cvInspectorBody [data-field="instructions"]').fill('P0 只应用到草稿');
    await apply.click();
    await waitFor(async () => {
      const badge = document.getElementById('cvLifecycle');
      return badge && badge.dataset.state === 'unpublished';
    });
    /* Inspector Apply is local-only: no tree write may leave the page. */
    await page.waitForTimeout(120);
    assert.deepEqual(writes, [], 'inspector Apply wrote the draft to the server');
    assert.equal((await page.locator('#cvEnableLabel').textContent()).trim(),
      await page.evaluate(async () => {
        const { t } = await import('/console/i18n.js');
        return t('cv.published');
      }), 'a dirty enabled group must keep the primary on the Enabled state');
    assert.equal(await page.locator('#cvEnable').isDisabled(), true,
      'a dirty enabled group must not offer enable again');
    /* 独立保存按钮是唯一落盘入口，主按钮停在「已启用」状态。 */
    await clickCanvasAction('cvSave');
    await waitFor(async () => {
      const { app } = await import('/console/routing/app.js');
      return app.kind() === 'clean' &&
        document.getElementById('cvLifecycle').dataset.state === 'running';
    }, null, { timeout: 8000 });
    assert.deepEqual(writes, ['PUT /admin/trees/' + TREE_ID],
      'the toolbar save did not issue exactly one server save');
    assert.equal(await page.locator('#cvRevision').count(), 0);
    assert.equal(await page.locator('#cvClean').count(), 0);
    assert.equal(await page.locator('#cvDirty').count(), 0);
    assert.equal(await page.locator('#cvEnabled').count(), 0);
  } finally {
    page.off('request', onRequest);
  }
});

test('review-inspector-adds-input-connection', async () => {
  await ensureBaselineTree();
  await openCanvas();
  /* 画布不再提供「+ 槽位」入口；新增输入槽位（= 新增入边）在检查器完成。 */
  assert.equal(await page.locator('#cvNodes .rtc-slot-add').count(), 0,
    'canvas still renders a slot-add affordance');
  await clickNode('and-power');
  const picker = '[data-ins-branch="node"] [data-slot-wrap="in_3"]';
  await page.locator(picker + ' [data-act="ins-slot-add"]').click();
  const select = page.locator(picker + ' [data-slot-source]');
  assert.equal(await select.isVisible(), true, 'inspector slot picker did not open');
  await screenshot('inspector-slots-1440.png');
  await select.selectOption({ index: 0 });
  await page.locator(picker + ' [data-act="ins-slot-create"]').click();
  await waitFor(async () => {
    const { app, store } = await import('/console/routing/app.js');
    return (app.graph.edges.some(edge =>
    edge.target === 'and-power' && edge.target_port === 'in_3'));
});
  const edge = await page.evaluate(async () => {
    const { app, store } = await import('/console/routing/app.js');
    return (app.graph.edges.find(item =>
    item.target === 'and-power' && item.target_port === 'in_3'));
});
  assert.ok(edge, 'inspector did not create the input connection');
  assert.equal(await page.locator('#cvNodes [data-node-id="and-power"] .rtc-slot[data-slot="in_3"].is-empty').count(), 0,
    'canvas slot row did not become occupied');
  assert.match(await page.locator('#cvNodes [data-node-id="and-power"] .rtc-slot[data-slot="in_3"]').innerText(), /开始/,
    'canvas slot row does not show the new source');
  const badge = await draftStatus();
  assert.equal(badge.visible, true, 'inspector connection did not mark the draft dirty');
  assert.equal(badge.kind, 'behavior');
  assert.equal(badge.state, 'unpublished');
  assert.equal(await page.evaluate(async () => {
    const { app, store } = await import('/console/routing/app.js');
    return (store.canUndo);
}), true,
    'inspector connection did not produce one history entry');
});

test('review-target-card-shows-name-model-and-fallback-roles', async () => {
  await ensureBaselineTree();
  await openCanvas();

  const otherwiseCard = page.locator('#cvNodes [data-node-id="standard-target"]');
  const otherwiseText = await otherwiseCard.innerText();
  assert.match(await otherwiseCard.locator('.rtc-tname').textContent(), /模型目标-\d+/,
    'target card header still shows only the model name');
  assert.match(await otherwiseCard.locator('.rtc-tbody').innerText(), /deepseek-v3/,
    'target card body does not show its model');
  assert.doesNotMatch(otherwiseText, /最少在途请求|调度策略/);
  assert.doesNotMatch(otherwiseText, /兜底模型/);

  const errorCard = page.locator('#cvNodes [data-node-id="light-target"]');
  assert.match(await errorCard.innerText(), /兜底模型/);

  await waitInspectorBranch('graph', 'root');
  assert.match(
    (await page.locator('#cvInspectorBody [data-field="fallback"] option:checked').textContent()).trim(),
    /模型目标-\d+ · qwen3-8b/);

  await clickNode('standard-target');
  await waitInspectorBranch('node', 'standard-target');
  assert.equal(await page.locator('#cvInspectorBody [data-field="strategy"]').count(), 0,
    'target inspector still exposes the removed scheduling strategy');
  assert.equal(await page.locator('#cvInspectorBody [data-field="capability"]').count(), 0,
    'target inspector still exposes the removed capability description');
});

test('Task 9 · runtime refresh refuses to drop a period still referenced by a condition node', async () => {
  const baseline = await ensureBaselineTree();
  assert.ok(Array.isArray(baseline.time_periods), 'the baseline tree has no runtime periods');
  /* 模拟 /admin/time-periods 失败/漂移后的目录：少了条件节点 cond-peak 引用的
     peak（app.js loadCatalog 会吞掉失败并把 periods 置空，后果相同）。 */
  const catalogPeriods = baseline.time_periods.filter(period => period.name !== 'peak');
  assert.deepEqual(catalogPeriods.map(period => period.name), ['normal', 'offpeak'],
    'the baseline catalog periods changed; this case needs peak as a referenced period');
  const periodsRoute = url => url.pathname === '/admin/time-periods';
  await page.route(periodsRoute, route => route.fulfill({
    status: 200,
    contentType: 'application/json',
    body: JSON.stringify({ periods: catalogPeriods })
  }));
  try {
    await openCanvas();
    await waitInspectorBranch('graph', 'root');
    const snapshot = () => page.evaluate(async () => {
      const { app, store } = await import('/console/routing/app.js');
      const condition = app.graph.nodes.find(node => node.id === 'cond-peak');
      return {
        kind: app.kind(),
        history: store.undoStack.length,
        runtimePeriods: app.tree.runtime.time_periods.map(period => period.name),
        conditionPeriods: condition.periods.slice(),
        enabled: app.tree.enabled
      };
    });
    const before = await snapshot();
    assert.deepEqual(before.runtimePeriods, ['peak', 'normal', 'offpeak']);
    assert.deepEqual(before.conditionPeriods, ['peak']);
    const expected = await page.evaluate(async () => {
      const { tf } = await import('/console/i18n.js');
      return tf('cv.runtime.errPeriodsMissing', { periods: 'peak' });
    });
    await showInspectorTab('adv');
    await page.locator('#cvInspectorBody [data-act="ins-refresh-runtime"]').click();
    /* 刷新必须点名拒绝：静默把 time_periods 刷成 [] 会在服务端 enable 时报
       unknown_period（本地 validate 不查时段目录）。 */
    await page.waitForFunction(message => {
      const box = document.querySelector('#cvInspectorBody [data-ins-error]');
      return !!box && !box.hidden && box.textContent.includes(message);
    }, expected, { timeout: 6000 });
    assert.equal((await page.locator('#cvInspectorBody [data-ins-error]').textContent()).trim(),
      expected, 'the refresh error did not name the missing period');
    assert.ok(expected.includes('peak'), 'the refresh error did not name "peak": ' + expected);
    assert.deepEqual(await snapshot(), before,
      'a refused refresh mutated the draft runtime or pushed history');
  } finally {
    await page.unroute(periodsRoute);
    await ensureBaselineTree();
    await openCanvas();
  }
});


test('Task 9 · main KEY: graph settings chip, degraded manual bind and cross-graph root conflict', async () => {
  /* v6 真实浏览器场景：图设置只展示主 KEY chip +「选择主 KEY」入口；本 QA 环境
     没有配置 token-factory，因此同时锁住两条契约：
     (a) spec §8.1 的降级路径 —— 手工输入主 KEY ID → 确认清空模型 → 一次 change
         绑定，且「未配置 token-factory，模型校验跳过」banner 常驻；
     (b) 跨启用图的主 KEY 冲突仍由服务端 422 root_token_conflict 呈现为硬 Issue，
         且不写盘。
     场景末尾顺带锁住脏草稿的主 KEY 编辑在启停时保留（syncLifecycleBaseline）。 */
  const OTHER = 'root-token-conflict';
  const ROOT = 2;
  const deletedLabel = id => page.evaluate(async value => {
    const { tf } = await import('/console/i18n.js');
    return tf('cv.root.deleted', { id: value });
  }, id);
  const listedTree = async id =>
    (await api('GET', '/admin/trees')).trees.find(tree => tree.id === id);
  try {
    await ensureBaselineTree();
    if (!(await listedTree(OTHER))) {
      await api('POST', '/admin/trees/' + TREE_ID + '/copy', { id: OTHER, name: '主 KEY 冲突图' });
    }
    /* v7 复制 = 待配置草稿（空模型）：启用前写回基线画布 + 运行快照。 */
    await configureCopiedTreeAsBaseline(OTHER);
    /* 另一张启用图绑定主 KEY 2（服务端是唯一事实源，绕过 UI 直接写绑定）。 */
    const other = await serverTree(OTHER);
    await api('PUT', '/admin/trees/' + OTHER + '/root-token', {
      root_token_id: ROOT, base_document_sha256: other.document_sha256
    });
    await api('POST', '/admin/trees/' + OTHER + '/enable');

    await openCanvas();
    await waitInspectorBranch('graph', 'root');
    assert.equal(await page.locator('#cvDepartments').count(), 0,
      'v6 graph settings must not offer a departments input');
    assert.equal(await page.locator('#cvInspectorBody [data-act="ins-pick-root"]').count(), 0,
      'the main KEY picker must not be a separate button anymore');
    assert.equal(await page.locator('#cvInspectorBody [data-act="ins-pick-tokens"]').count(), 0,
      'the removed multi-token picker must not be offered anymore');
    await showInspectorTab('body');
    const rootSelect = '#cvInspectorBody select[data-field="root"]';
    assert.equal(await page.locator(rootSelect).count(), 1,
      'graph settings must render the main KEY dropdown');
    assert.equal(await page.locator('#cvInspectorBody select[data-field="fallback"]').count(), 1,
      'the fallback dropdown is missing next to the main KEY dropdown');
    /* QA 基线图在 bootstrap 里绑定了主 KEY 5：token-factory 已配置，选项显示
       「名称 (#id)」（目录缺失时才会退化成 `#id（已删除）`）。 */
    const baseline = await page.evaluate(sel => {
      const select = document.querySelector(sel);
      return {
        value: select.value,
        label: select.selectedOptions[0].textContent.trim(),
        values: Array.from(select.options).map(option => option.value)
      };
    }, rootSelect);
    assert.equal(baseline.value, '5',
      'the main KEY dropdown is not on the bound key: ' + baseline.value);
    assert.ok(baseline.label.includes('#5'),
      'the main KEY dropdown does not show the bound key: ' + baseline.label);
    assert.notEqual(baseline.label, await deletedLabel(5),
      'a bound and catalogued main KEY must not render as deleted');
    for (const hidden of [QA_SUB_TOKEN_ID, QA_ORPHAN_TOKEN_ID]) {
      assert.equal(baseline.values.includes(String(hidden)), false,
        'the main KEY dropdown listed a non-main token: ' + hidden);
    }
    assert.ok(baseline.values.includes('__manual__'),
      'the main KEY dropdown must keep the manual-entry escape hatch');

    /* token-factory 已配置且主 KEY 的模型全部可用：模型校验 banner 不该常驻。 */
    const banner = await page.evaluate(() => {
      const host = document.getElementById('cvModelNotice');
      return { hidden: host.hidden, text: host.textContent.trim() };
    });
    assert.equal(banner.hidden, true,
      'a configured model source with no drift must not show a banner: ' + banner.text);

    /* 1) 手工输入入口：下拉末项打开令牌弹层（目录里的主 KEY 也在里面可查），
       取消不产生任何变更，且下拉退回画布现值。 */
    await page.selectOption(rootSelect, '__manual__');
    await page.waitForSelector('.rpc-modal-overlay .rpc-token-picker');
    assert.ok(await page.locator('.rpc-token-item').count() > 0,
      'the main KEY picker lists no rows although the catalog is configured');
    for (const hidden of [QA_SUB_TOKEN_ID, QA_ORPHAN_TOKEN_ID]) {
      assert.equal(await page.locator(
        '.rpc-token-item[data-token-id="' + hidden + '"]').count(), 0,
        'the main KEY picker listed a non-main token: ' + hidden);
    }
    assert.equal(await page.locator('.rpc-token-manual-input').count(), 1,
      'the picker must keep the manual main KEY id input');
    await page.locator('.rpc-modal-foot [data-act="cancel"]').click();
    await page.waitForFunction(() => document.querySelector('.rpc-modal-overlay') === null);
    assert.equal(await page.locator(rootSelect).inputValue(), '5',
      'a cancelled manual entry left the dropdown on a non-bound key');
    const unchanged = await page.evaluate(async () => {
      const { app } = await import('/console/routing/app.js');
      return {
        root: app.tree.root_token_id,
        dirty: app.changeKind,
        targets: app.graph.nodes.filter(node => node.type === 'target')
          .map(node => (node.models || []).length)
      };
    });
    assert.equal(unchanged.root, 5, 'a cancelled picker changed the bound main KEY');
    assert.equal(unchanged.dirty, 'clean', 'a cancelled picker dirtied the draft');
    assert.ok(unchanged.targets.every(count => count > 0),
      'a cancelled picker cleared the target models');

    /* 2) 手工输入主 KEY 2 → 确认清空 → 一次 change 绑定（spec §8.1/§8.2）。 */
    const confirmMessages = [];
    const onDialog = dialog => { confirmMessages.push(dialog.message()); dialog.accept(); };
    page.on('dialog', onDialog);
    try {
      await page.selectOption(rootSelect, '__manual__');
      await page.waitForSelector('.rpc-modal-overlay .rpc-token-picker');
      await page.locator('.rpc-token-manual-input').fill(String(ROOT));
      await page.locator('.rpc-token-manual [data-act="manual"]').click();
      await waitFor(async root => {
        const { app } = await import('/console/routing/app.js');
        return app.tree.root_token_id === root;
      }, ROOT, { timeout: 8000 });
    } finally {
      page.off('dialog', onDialog);
    }
    assert.equal(confirmMessages.length, 1,
      'applying a manually typed main KEY must ask once before clearing the canvas models');
    assert.ok(/清空|clears/i.test(confirmMessages[0]),
      'the clear confirmation does not explain the destructive step: ' + confirmMessages[0]);
    const afterBind = await page.evaluate(async () => {
      const { app } = await import('/console/routing/app.js');
      return {
        root: app.tree.root_token_id,
        targets: app.graph.nodes.filter(node => node.type === 'target')
          .map(node => (node.models || []).length),
        runtime: (app.tree.runtime.backends.models || []).length,
        fallback: app.graph.error_fallback,
        dirty: app.changeKind,
        rootSelect: (document.querySelector('select[data-field="root"]') || {}).value
      };
    });
    assert.equal(afterBind.root, ROOT);
    assert.ok(afterBind.targets.every(count => count === 0),
      'binding a main KEY did not clear every target model: ' + JSON.stringify(afterBind.targets));
    assert.equal(afterBind.runtime, 0, 'the runtime model list was not cleared');
    assert.ok(afterBind.fallback, 'the fallback target must survive the model clear');
    assert.notEqual(afterBind.dirty, 'clean', 'binding a main KEY must dirty the draft');
    assert.equal(afterBind.rootSelect, String(ROOT),
      'the graph settings dropdown did not switch to the new main KEY: ' + afterBind.rootSelect);

    /* 3) 重新载入干净基线（草稿不入库），把另一张启用图已占用的主 KEY 写进草稿再
       保存：服务端 422 root_token_conflict 必须渲染成一条硬 Issue（含主 KEY 与冲突
       图 id），且两张图的服务端绑定都不变。 */
    await openCanvas();
    await waitInspectorBranch('graph', 'root');
    await page.evaluate(async root => {
      const { app } = await import('/console/routing/app.js');
      app.change('root-token', tree => { tree.root_token_id = root; });
    }, ROOT);
    const saveCalls = [];
    const onResponse = async response => {
      const url = new URL(response.url());
      if (response.request().method() !== 'PUT' || url.pathname !== '/admin/trees/' + TREE_ID) return;
      saveCalls.push({ status: response.status(), body: await response.text().catch(() => '') });
    };
    page.on('response', onResponse);
    /* 这次保存刻意触发 422 root_token_conflict：向 QA 基座声明这是预期响应，
       否则浏览器控制台里的 4xx 会被当成本不该出现的页面错误。 */
    expectHttpStatusError({
      url: new RegExp('/admin/trees/' + TREE_ID + '$'),
      status: /422/
    });
    try {
      await clickCanvasAction('cvSave');
      await waitFor(async () => {
        const { app } = await import('/console/routing/app.js');
        return (app.issues || []).some(issue => issue.code === 'root_token_conflict');
      }, null, { timeout: 10000 });
    } finally {
      page.off('response', onResponse);
      resetExpectedHttpStatusErrors();
    }
    assert.equal(saveCalls.length, 1, 'the conflicting save was not sent exactly once');
    assert.equal(saveCalls[0].status, 422,
      'the server accepted two enabled graphs sharing one main KEY: ' + saveCalls[0].body);
    assert.ok(saveCalls[0].body.includes('root_token_conflict'),
      'the 422 body did not report root_token_conflict: ' + saveCalls[0].body);
    assert.deepEqual(await issueCodes(), ['root_token_conflict'],
      'the conflict was not surfaced as a single hard root_token_conflict issue');
    await waitFor(() => !document.getElementById('cvIssues').hidden);
    const issueText = (await page.locator('#cvIssues').innerText()).replace(/\s+/g, ' ');
    assert.ok(issueText.includes('#' + ROOT) || issueText.includes(String(ROOT)),
      'the conflict issue does not name the main KEY id');
    assert.ok(issueText.includes(OTHER), 'the conflict issue does not name the conflicting graph id');
    assert.equal((await serverTree(TREE_ID)).root_token_id, 5,
      'a rejected save mutated the baseline graph main KEY');
    assert.equal((await serverTree(OTHER)).root_token_id, ROOT,
      'a rejected save rewrote the other graph main KEY');

    /* 4) 脏草稿的主 KEY 编辑不得被启停回包覆盖（Task 9 回归）。
       默认图在还有其它启用图时不允许直接停用：先把默认切到副本，再重开画布让
       页面拿到最新路由集（直接改服务端而不刷新会让客户端预检查用过期列表拦截）。 */
    await api('POST', '/admin/trees/' + OTHER + '/default');
    await openCanvas();
    /* boot 会打开新的默认图（副本），再切回基线图做脏编辑。 */
    await page.locator('#cvTreeSelect').selectOption(TREE_ID);
    await waitFor(async id => {
      const { app } = await import('/console/routing/app.js');
      return app.treeId === id && app.changeKind === 'clean';
    }, TREE_ID, { timeout: 10000 });
    await page.evaluate(async root => {
      const { app } = await import('/console/routing/app.js');
      app.change('root-token', tree => { tree.root_token_id = root; });
    }, 3);
    await clearToasts();
    await clickCanvasAction('cvDisable');
    await waitFor(async () => {
      const { app } = await import('/console/routing/app.js');
      return app.tree && app.tree.enabled === false;
    }, null, { timeout: 8000 });
    const preserved = await page.evaluate(async () => {
      const { app } = await import('/console/routing/app.js');
      return {
        root: app.tree.root_token_id,
        savedRoot: app.saved ? app.saved.root_token_id : null,
        kind: app.changeKind,
        enabled: !!app.tree.enabled
      };
    });
    assert.equal(preserved.enabled, false);
    assert.equal(preserved.root, 3,
      'a lifecycle call silently discarded the unsaved main KEY edit');
    assert.equal(preserved.savedRoot, 5,
      'the save baseline claimed a main KEY that was never saved');
    assert.notEqual(preserved.kind, 'clean',
      'the dirty main KEY edit was marked saved by the lifecycle call');
  } finally {
    /* 清理：副本解绑主 KEY 并停用，基线恢复启用/默认。 */
    const other = await serverTree(OTHER).catch(() => null);
    if (other && other.enabled) {
      await api('POST', '/admin/trees/' + OTHER + '/disable').catch(() => {});
    }
    const current = await serverTree(OTHER).catch(() => null);
    if (current && current.root_token_id) {
      await api('PUT', '/admin/trees/' + OTHER + '/root-token', {
        root_token_id: 0, base_document_sha256: current.document_sha256
      }).catch(() => {});
    }
    await ensureBaselineTree();
  }
});

test('Task 2 · target inspector lists the canvas snapshot models and closes', async () => {
  /* 画布契约（spec §5.2/§6.3）：检查器模型下拉只来自「绑定主 KEY 的 token 目录」
     与画布内嵌快照——渠道发现（POST /admin/fetch-models，随开源模型页恢复）与
     SQLite 执行目录都不进入画布下拉。 */
  await ensureBaselineTree();
  await openCanvas();
  await clickNode('power-target');
  await waitInspectorBranch('node', 'power-target');

  const groups = await page.evaluate(() => Array.from(
    document.querySelectorAll('#cvInspectorBody [data-model-field="model"] optgroup'))
    .map(group => ({
      label: group.getAttribute('label'),
      sources: Array.from(group.querySelectorAll('option'))
        .map(option => option.getAttribute('data-model-source'))
    })));
  assert.ok(groups.length >= 1,
    'the model dropdown lost its groups: ' + JSON.stringify(groups));
  const sources = new Set(groups.flatMap(group => group.sources));
  assert.deepEqual([...sources].filter(source => !['token', 'snapshot'].includes(source)), [],
    'the model dropdown mixes unexpected option sources: ' + JSON.stringify(groups));
  assert.ok(groups.some(group => group.label && group.sources.every(source => source === 'token')),
    'the main KEY model group is missing: ' + JSON.stringify(groups));
  const values = await page.evaluate(() => Array.from(
    document.querySelectorAll('#cvInspectorBody [data-model-field="model"] option'))
    .map(option => option.value));
  for (const model of ['qwen3-8b', 'qwen3-32b', 'deepseek-v3', 'qwen3.8-flash-sft']) {
    assert.ok(values.includes(model),
      'an embedded canvas model is missing from the Inspector dropdown: ' + values.join(','));
  }
  assert.equal(values.includes('mock-upstream'), false,
    'the removed channel discovery leaked a model into the dropdown: ' + values.join(','));

  /* 标题 pill：target 显示模型数；图设置分支隐藏。 */
  const pill = await page.evaluate(() => {
    const node = document.getElementById('cvInspectorPill');
    return { hidden: node.hidden, text: node.textContent.trim() };
  });
  assert.equal(pill.hidden, false, 'the inspector model pill is hidden for a target node');
  assert.match(pill.text, /模型|model/i, 'the inspector pill does not describe the target models');

  /* 关闭按钮收起检查器；重新展开后表单仍在（选择不被清空）。 */
  const before = await page.evaluate(() => document.getElementById('cvInspector').getBoundingClientRect().width);
  assert.ok(before > 0, 'the inspector card is not visible before closing');
  await page.locator('#cvInspClose').click();
  await waitFor(() => document.getElementById('cvInspector').classList.contains('is-collapsed'),
    null, { timeout: 4000 });
  await page.locator('#cvInspToggle').click();
  await waitFor(() => document.querySelector('#cvInspectorBody [data-ins-branch="node"]') !== null,
    null, { timeout: 4000 });
  assert.equal(await page.evaluate(() => document.getElementById('cvInspector').classList.contains('is-collapsed')),
    false, 'the expand toggle did not reopen the inspector');

  /* 图设置分支：pill 隐藏（不是节点编辑卡片）。 */
  await page.evaluate(async () => {
    const { app } = await import('/console/routing/app.js');
    app.kit.clearSelection();
  });
  await waitInspectorBranch('graph', 'root');
  assert.equal(await page.evaluate(() => document.getElementById('cvInspectorPill').hidden), true,
    'the inspector pill is still visible on the graph-settings branch');
});

/* v6 主 KEY 选择器的完整链路（QA 环境没有 token-factory：把两个只读端点用
   page.route 打桩，其余全部走真实控制台与真实服务端）：
   选主 KEY → 确认清空 → 绑定写回草稿 → 模型来源切到该主 KEY → 保存 →
   重新选模型 → 保存生效。目录里同时放入子 KEY 与孤儿子 KEY，锁住单选列表过滤。 */
test('Task 10 · the main KEY picker binds one root, clears models and switches the model source', async () => {
  const TOKENS = [
    { id: 2, name: 'routepilot-jev', department: '国网', user_id: 9,
      user_name: 'test0908001', token_type: 0,
      parent_id: 0, is_system: false, model_limits_enabled: false, expired_time: -1 },
    { id: 3, name: 'jev', department: '国网', user_id: 10,
      user_name: 'zhangzhonghao', token_type: 0,
      parent_id: 0, is_system: false, model_limits_enabled: false, expired_time: -1 },
    /* 基线图在 bootstrap 里绑定的主 KEY，必须在目录里出现（否则只能显示 #id）。 */
    { id: 5, name: 'system_default', department: '', user_id: 17,
      user_name: 'wenfang', token_type: 0,
      parent_id: 0, is_system: true, model_limits_enabled: false, expired_time: -1 },
    /* 与 #5 同名的主 KEY：下拉只能靠归属人区分两个 system_default。 */
    { id: 11, name: 'system_default', department: '国网', user_id: 18,
      user_name: 'lisi', token_type: 0,
      parent_id: 0, is_system: true, model_limits_enabled: false, expired_time: -1 },
    /* 子 KEY（有父）与孤儿子 KEY（parent_id=0 且 token_type=4）都不列出（spec §8.1）。 */
    { id: 7, name: 'child-of-2', department: '国网', user_id: 9,
      user_name: 'test0908001', token_type: 4,
      parent_id: 2, is_system: false, model_limits_enabled: false, expired_time: -1 },
    { id: 8, name: 'orphan-child', department: '', user_id: 9,
      user_name: 'test0908001', token_type: 4,
      parent_id: 0, is_system: false, model_limits_enabled: false, expired_time: -1 },
  ];
  /* v6：单 root 响应的形状 —— models 是该主 KEY 的可用模型，tokens[0] 是 auto 判定。 */
  const MODELS = {
    models: [
      { id: 'qwen3.8-27b', name: 'qwen3.8-27b', tokens: [2] },
      { id: 'deepseek-v4.1-flash', name: 'deepseek-v4.1-flash', tokens: [2] },
    ],
    tokens: [{ id: 2, ok: true, auto: true }],
    failures: [],
  };
  const tokensRoute = '**/admin/token-factory/tokens';
  const modelsRoute = '**/admin/token-factory/models*';
  await page.route(tokensRoute, route => route.fulfill({
    status: 200, contentType: 'application/json',
    body: JSON.stringify({ tokens: TOKENS, base_url: mockBase, configured: true }),
  }));
  const modelRequests = [];
  await page.route(modelsRoute, route => {
    modelRequests.push(new URL(route.request().url()).search);
    return route.fulfill({
      status: 200, contentType: 'application/json',
      body: JSON.stringify(MODELS),
    });
  });
  try {
    await ensureBaselineTree();
    await openCanvas();
    /* 目录是后台加载的：重开页面让 loadCatalog 走到打桩路由。 */
    await openCanvas();
    await waitFor(async () => {
      const { app } = await import('/console/routing/app.js');
      return app.catalog && app.catalog.tokenFactoryConfigured === true &&
        (app.catalog.tokens || []).length === 6;
    }, null, { timeout: 15000 });
    /* boot 会按基线图的主 KEY 5 拉一次模型；从这里开始只统计换绑流程的请求。 */
    modelRequests.length = 0;

    /* 清空确认走原生 confirm：accept 必须活到异步链结束（点「应用」后才会问），
       因此在整段流程结束后再摘掉监听，同时捕获文案避免静默确认。 */
    const confirmMessages = [];
    const onDialog = dialog => { confirmMessages.push(dialog.message()); dialog.accept(); };
    page.on('dialog', onDialog);
    try {
      await waitInspectorBranch('graph', 'root');
      await showInspectorTab('body');
      const rootSelect = '#cvInspectorBody select[data-field="root"]';
      const before = await page.evaluate(async () => {
        const { app } = await import('/console/routing/app.js');
        return app.tree.root_token_id;
      });
      assert.equal(before, 5, 'the baseline graph did not start bound to main KEY 5');
      /* 行内下拉只列主 KEY：本用例打桩的目录里，子 KEY 7 与孤儿子 KEY 8 都不出现
         （spec §8.1）；末项固定是手工输入入口。 */
      const options = await page.locator(rootSelect + ' option').evaluateAll(items =>
        items.map(item => ({ value: item.value, label: item.textContent.trim(), selected: item.selected })));
      assert.deepEqual(options.map(option => option.value), ['2', '3', '5', '11', '__manual__'],
        'the main KEY dropdown listed a child/orphan token: ' + JSON.stringify(options));
      /* 同名令牌（#5 / #11 都是 system_default）靠归属人区分。 */
      assert.deepEqual(options.filter(option => option.label.includes('system_default'))
        .map(option => option.label), [
        'system_default (#5) · wenfang',
        'system_default (#11) · lisi',
      ], 'the dropdown does not disambiguate same-named main KEYs: ' + JSON.stringify(options));
      assert.deepEqual(options.filter(option => option.selected).map(option => option.value), ['5'],
        'the dropdown must preselect the currently bound main KEY');
      /* 改选主 KEY 2：行内下拉直接触发换绑，不再经过弹层。 */
      await page.selectOption(rootSelect, '2');
      await waitFor(async () => {
        const { app } = await import('/console/routing/app.js');
        return app.tree.root_token_id === 2;
      }, null, { timeout: 10000 });
    } finally {
      page.off('dialog', onDialog);
    }

    assert.equal(confirmMessages.length, 1,
      'applying a main KEY must ask once before clearing the canvas models');
    assert.ok(/清空|clears/i.test(confirmMessages[0]),
      'the clear confirmation does not explain the destructive step: ' + confirmMessages[0]);

    const afterApply = await page.evaluate(async () => {
      const { app } = await import('/console/routing/app.js');
      const targets = app.graph.nodes.filter(node => node.type === 'target');
const RTDocument = await import('/console/routing/document.js');
      const select = document.querySelector('select[data-field="root"]');
      const rootOption = select ? select.selectedOptions[0].textContent.trim() : '';
      return {
        root: app.tree.root_token_id,
        targetModels: targets.map(node => (node.models || []).length),
        runtimeModels: (app.tree.runtime.backends.models || []).length,
        fallback: app.graph.error_fallback,
        modelOptionIds: app.catalog.tokenUnion.map(item => item.id),
        rootOption,
        hard: app.issues.filter(issue => issue.level !== 'hint').map(issue => issue.code),
        canonicalHasRoot: RTDocument.behaviorCanonical(app.tree).includes('"root_token_id":2'),
      };
    });
    assert.equal(afterApply.root, 2);
    assert.ok(afterApply.targetModels.every(count => count === 0),
      'applying a main KEY did not clear every target model: ' + JSON.stringify(afterApply.targetModels));
    assert.equal(afterApply.runtimeModels, 0, 'the runtime model list was not cleared');
    assert.ok(afterApply.fallback, 'the fallback target must survive the model clear');
    assert.deepEqual(afterApply.modelOptionIds, ['deepseek-v4.1-flash', 'qwen3.8-27b'],
      'the model source did not switch to the bound main KEY models');
    assert.equal(afterApply.rootOption, 'routepilot-jev (#2)',
      'the graph settings dropdown does not show the bound main KEY: ' + afterApply.rootOption);
    assert.deepEqual(afterApply.hard, [], 'clearing models must not create hard issues');
    assert.equal(afterApply.canonicalHasRoot, true,
      'the main KEY binding is missing from the behavior canonical');
    /* 单 root 模型来源：只按该主 KEY 拉一次 /v1/models，不再请求多令牌并集。 */
    assert.ok(modelRequests.length >= 1, 'the main KEY models were never requested');
    /* 单 root 模型来源：只按该主 KEY 拉一次，且 endpoint 显式是 openai（画布行为不变）。 */
    assert.ok(modelRequests.every(
      query => query === '?token_ids=2&endpoint=openai&refresh=1'),
      'the model source requested something other than the fresh single main KEY list: ' +
      JSON.stringify(modelRequests));

    /* 清空模型后保存必须被服务端拒绝：targets 没模型是硬错误，用户必须先重新
       给每个 target 选模型（这正是确认框承诺的下一步）。 */
    expectHttpStatusError({
      url: new RegExp('/admin/trees/' + TREE_ID + '$'),
      status: /422/
    });
    await clickCanvasAction('cvSave');
    await waitFor(async () => {
      const { app } = await import('/console/routing/app.js');
      const hard = (app.issues || []).filter(issue => issue.level !== 'hint');
      return hard.length > 0 && hard.every(issue => issue.code === 'target_models_required');
    }, null, { timeout: 10000 });
    assert.notEqual(await page.evaluate(async () => {
      const { app } = await import('/console/routing/app.js');
      return app.changeKind;
    }), 'clean', 'a rejected save must keep the draft dirty');
    resetExpectedHttpStatusErrors();

    /* 重新选模型（模拟用户在主 KEY 模型下拉里逐个 target 选同一个模型）后保存成功。 */
    await page.evaluate(async () => {
      const { app } = await import('/console/routing/app.js');
      app.change('behavior', tree => {
        tree.root.nodes.forEach(node => {
          if (node.type === 'target') node.models = [{ model: 'qwen3.8-27b', reasoning: null }];
        });
        tree.runtime.backends.models = [{
          id: 'qwen3.8-27b', upstream: 'qwen3.8-27b', provider: 'local', profile: {}
        }];
      });
    });
    await saveNow();
    const saved = await serverTree(TREE_ID);
    assert.equal(saved.root_token_id, 2, 'the saved document lost the main KEY binding');
    assert.ok(saved.root.nodes.filter(node => node.type === 'target')
      .every(node => node.models.length === 1 && node.models[0].model === 'qwen3.8-27b'),
      'the reselected main KEY model did not reach the saved document');
  } finally {
    await page.unroute(tokensRoute);
    await page.unroute(modelsRoute);
    await ensureBaselineTree();
  }
});

/* 已配置 token-factory 的模型来源（与上面的降级路径互补，锁住 plan 的
   「绑定主 KEY 后仅 token 模型 + 内嵌」断言）：两个只读端点用 page.route 打桩
   configured:true，其余全部走真实控制台/服务端。检查器模型下拉必须同时出现
   token 模型分组（data-model-source=token）与画布内嵌快照分组
   （data-model-source=snapshot），分组标题用本地化文案。 */
test('Task 10 · a configured token-factory shows only the main KEY models plus the current value', async () => {
  const TOKENS = [
    { id: 5, name: 'system_default', department: '', user_id: 17,
      user_name: 'wenfang', token_type: 0,
      parent_id: 0, is_system: true, model_limits_enabled: false, expired_time: -1 },
  ];
  const MODELS = {
    models: [
      { id: 'qwen3.8-27b', name: 'qwen3.8-27b', tokens: [5] },
      { id: 'deepseek-v4.1-flash', name: 'deepseek-v4.1-flash', tokens: [5] },
    ],
    tokens: [{ id: 5, ok: true, auto: true }],
    failures: [],
  };
  const tokensRoute = '**/admin/token-factory/tokens';
  const modelsRoute = '**/admin/token-factory/models*';
  const modelRequests = [];
  await page.route(tokensRoute, route => route.fulfill({
    status: 200, contentType: 'application/json',
    body: JSON.stringify({ tokens: TOKENS, base_url: mockBase, configured: true }),
  }));
  await page.route(modelsRoute, route => {
    modelRequests.push(route.request().url());
    return route.fulfill({
      status: 200, contentType: 'application/json',
      body: JSON.stringify(MODELS),
    });
  });
  try {
    await ensureBaselineTree();
    await openCanvas();
    /* 目录/模型是后台加载的：重开页面让 boot 走到打桩路由。 */
    await openCanvas();
    await waitFor(async () => {
      const { app } = await import('/console/routing/app.js');
      return app.catalog && app.catalog.tokenFactoryConfigured === true &&
        (app.catalog.tokenUnion || []).length === 2;
    }, null, { timeout: 15000 });

    await clickNode('power-target');
    await waitInspectorBranch('node', 'power-target');
    await waitFor(async () => {
      const { app } = await import('/console/routing/app.js');
      return app.catalog && app.catalog.modelRefreshPending === false;
    }, null, { timeout: 10000 });

    assert.ok(modelRequests.some(url => url.includes('refresh=1')),
      'opening a target inspector must force-refresh the main KEY models: ' +
      JSON.stringify(modelRequests));

    const dropdown = await page.evaluate(() => ({
      groups: Array.from(document.querySelectorAll(
        '#cvInspectorBody [data-model-field="model"] optgroup')).map(group => ({
        label: group.getAttribute('label'),
        options: Array.from(group.querySelectorAll('option')).map(option => ({
          value: option.value,
          source: option.getAttribute('data-model-source'),
          disabled: option.disabled,
          currentOnly: option.getAttribute('data-model-current-only') === '1',
          selected: option.selected,
        })),
      })),
    }));

    const tokenGroup = dropdown.groups.find(group => group.options.length &&
      group.options.every(option => option.source === 'token'));
    assert.ok(tokenGroup, 'the token group is missing: ' + JSON.stringify(dropdown.groups));
    assert.deepEqual(tokenGroup.options.map(option => option.value),
      ['deepseek-v4.1-flash', 'qwen3.8-27b']);
    tokenGroup.options.forEach(option => assert.equal(option.disabled, false));

    const currentGroup = dropdown.groups.find(group => group.options.length &&
      group.options.every(option => option.currentOnly));
    assert.ok(currentGroup,
      'the current value group is missing: ' + JSON.stringify(dropdown.groups));
    assert.deepEqual(currentGroup.options.map(option => option.value), ['qwen3.8-flash-sft']);
    assert.equal(currentGroup.options[0].disabled, true);
    assert.equal(currentGroup.options[0].selected, true);

    const allValues = dropdown.groups.flatMap(group => group.options.map(option => option.value));
    for (const model of ['qwen3-8b', 'qwen3-32b', 'deepseek-v3']) {
      assert.equal(allValues.includes(model), false,
        'an old snapshot model leaked into the dropdown: ' + model);
    }
  } finally {
    await page.unroute(tokensRoute);
    await page.unroute(modelsRoute);
    await ensureBaselineTree();
  }
});

test('Task 10 · target selection force-refreshes models, disables the select while loading, and keeps the last list on failure', async () => {
  const TOKENS = [{ id: 5, name: 'system_default', department: '', user_id: 17,
    user_name: 'wenfang', token_type: 0, parent_id: 0, is_system: true,
    model_limits_enabled: false, expired_time: -1 }];
  const OK = { models: [
    { id: 'qwen3.8-27b', name: 'qwen3.8-27b', tokens: [5] },
    { id: 'deepseek-v4.1-flash', name: 'deepseek-v4.1-flash', tokens: [5] },
  ], tokens: [{ id: 5, ok: true, auto: true }], failures: [] };
  let failNext = false;
  const routes = [];
  const tokensRoute = '**/admin/token-factory/tokens';
  const modelsRoute = '**/admin/token-factory/models*';
  await page.route(tokensRoute, route => route.fulfill({
    status: 200, contentType: 'application/json',
    body: JSON.stringify({ tokens: TOKENS, base_url: mockBase, configured: true }),
  }));
  await page.route(modelsRoute, async route => {
    routes.push(route.request().url());
    if (failNext) {
      failNext = false;
      return route.fulfill({
        status: 500, contentType: 'application/json', body: '{}',
      });
    }
    await new Promise(resolve => setTimeout(resolve, 250));
    return route.fulfill({
      status: 200, contentType: 'application/json', body: JSON.stringify(OK),
    });
  });
  try {
    await ensureBaselineTree();
    await openCanvas();
    await openCanvas();
    await waitFor(async () => {
      const { app } = await import('/console/routing/app.js');
      return app.catalog && (app.catalog.tokenUnion || []).length === 2;
    }, null, { timeout: 15000 });

    await clickNode('power-target');
    await waitInspectorBranch('node', 'power-target');
    /* 请求在飞：下拉必须禁用并显示刷新提示。 */
    await page.waitForFunction(() => {
      const select = document.querySelector('#cvInspectorBody [data-model-field="model"]');
      return select && select.disabled &&
        !!document.querySelector('#cvInspectorBody [data-model-refreshing]');
    }, null, { timeout: 3000 });
    await waitFor(async () => {
      const { app } = await import('/console/routing/app.js');
      return app.catalog.modelRefreshPending === false;
    }, null, { timeout: 10000 });
    assert.ok(routes.some(url => url.includes('refresh=1')),
      'target selection did not force-refresh: ' + JSON.stringify(routes));

    const beforeFailure = await page.evaluate(async () => {
      const { app } = await import('/console/routing/app.js');
      return app.catalog.tokenUnion.map(item => item.id);
    });
    expectHttpStatusError({
      url: /\/admin\/token-factory\/models/,
      status: /500/,
    });
    failNext = true;
    await clickNode('strong-target');
    await waitInspectorBranch('node', 'strong-target');
    await waitFor(async () => {
      const { app } = await import('/console/routing/app.js');
      return app.catalog.modelRefreshPending === false &&
        (app.catalog.tokenFailures || []).length > 0;
    }, null, { timeout: 10000 });
    const afterFailure = await page.evaluate(async () => {
      const { app } = await import('/console/routing/app.js');
      return {
        ids: app.catalog.tokenUnion.map(item => item.id),
        stale: app.catalog.tokenFailuresStale,
        title: document.querySelector('#cvModelNotice')?.textContent || '',
        disabled: document.querySelector('#cvInspectorBody [data-model-field="model"]')?.disabled,
      };
    });
    assert.deepEqual(afterFailure.ids, beforeFailure,
      'a failed refresh must keep the last successful model list');
    assert.equal(afterFailure.stale, true);
    assert.match(afterFailure.title, /沿用上次/);
    assert.equal(afterFailure.disabled, false,
      'the model select stayed disabled after a failed refresh');
  } finally {
    await page.unroute(tokensRoute);
    await page.unroute(modelsRoute);
    await ensureBaselineTree();
  }
});

test('canvas help bubbles: graph settings main KEY', async () => {
  await ensureBaselineTree();
  await openCanvas();
  await waitInspectorBranch('graph', 'root');
  await showInspectorTab('body');
  const help = page.locator('#cvInspectorBody [data-help="cv.ins.rootHint"]');
  assert.equal(await help.count(), 1, 'the main KEY help trigger is missing');
  const tip = page.locator('#cvHelpTip');
  assert.equal(await tip.isHidden(), true, 'the help bubble is visible before hovering');
  await help.hover();
  await waitFor(() => {
    const node = document.getElementById('cvHelpTip');
    return !!node && !node.hidden;
  });
  assert.equal((await tip.innerText()).trim(), await page.evaluate(async () => {
    const { t } = await import('/console/i18n.js');
    return t('cv.ins.rootHint');
  }), 'the main KEY bubble does not show the dictionary copy');
  assert.equal(await help.getAttribute('aria-describedby'), 'cvHelpTip');
  const contract = await tip.evaluate(element => {
    const style = getComputedStyle(element);
    return { role: element.getAttribute('role'), position: style.position, maxWidth: style.maxWidth };
  });
  assert.deepEqual(contract, { role: 'tooltip', position: 'fixed', maxWidth: '280px' });
  const inline = await page.evaluate(async () => {
    const { t } = await import('/console/i18n.js');
    return Array.from(document.querySelectorAll('#cvInspectorBody .rtc-ins-note'))
      .some(node => node.textContent.includes(t('cv.ins.rootHint')));
  });
  assert.equal(inline, false, 'the main KEY explanation is still printed inline');
  await screenshot('help-main-key.png');
  await page.mouse.move(0, 0);
  await waitFor(() => document.getElementById('cvHelpTip').hidden);
  assert.equal(await help.getAttribute('aria-describedby'), null);
  await help.focus();
  await waitFor(() => !document.getElementById('cvHelpTip').hidden);
  await page.keyboard.press('Escape');
  await waitFor(() => document.getElementById('cvHelpTip').hidden);
});

test('canvas help bubbles: node inspector notes', async () => {
  const textOf = key => page.evaluate(async k => {
    const { t } = await import('/console/i18n.js');
    return t(k);
  }, key);

  await ensureBaselineTree();
  await openCanvas();
  await clickNode('strong-target');
  await waitInspectorBranch('node', 'strong-target');

  assert.equal(await page.locator('#cvInspectorBody .rtc-model-source-hint').count(), 0,
    'the model source note is still rendered inline');
  const inlineModel = await page.evaluate(async () => {
    const { t } = await import('/console/i18n.js');
    return Array.from(document.querySelectorAll('#cvInspectorBody .rtc-ins-note'))
      .some(node => node.textContent.includes(t('cv.ins.modelSourceHint')));
  });
  assert.equal(inlineModel, false, 'the model source explanation is still printed inline');
  await showInspectorTab('body');
  const modelHelp = page.locator('#cvInspectorBody [data-help="cv.ins.modelSourceHint"]');
  assert.equal(await modelHelp.count(), 1, 'the model source help trigger is missing');
  await modelHelp.hover();
  await waitFor(() => {
    const node = document.getElementById('cvHelpTip');
    return !!node && !node.hidden;
  });
  assert.equal((await page.locator('#cvHelpTip').innerText()).trim(),
    await textOf('cv.ins.modelSourceHint'), 'the model source bubble copy is wrong');
  await screenshot('help-model-source.png');
  await page.mouse.move(0, 0);
  await waitFor(() => document.getElementById('cvHelpTip').hidden);

  /* 基线 strong-target 的端口总数 = 2（1 个已接 + 1 个预留空槽）；
     保持改造前的 ports.length > 1 条件，OR 问号此时已出现。 */
  await showInspectorTab('link');
  const slotHelp = page.locator('#cvInspectorBody [data-help="cv.slot.orNote"]');
  assert.equal(await slotHelp.count(), 1,
    'the slot OR help trigger is missing on the baseline');
  await slotHelp.hover();
  await waitFor(() => !document.getElementById('cvHelpTip').hidden);
  assert.equal((await page.locator('#cvHelpTip').innerText()).trim(),
    await textOf('cv.slot.orNote'), 'the slot OR bubble copy is wrong');
  await page.mouse.move(0, 0);
  await waitFor(() => document.getElementById('cvHelpTip').hidden);

  await dragPort('cond-text', 'out', { node: 'strong-target', port: 'in_2' });
  await waitFor(async () => {
    const { app } = await import('/console/routing/app.js');
    return app.graph.edges.some(edge =>
      edge.target === 'strong-target' && edge.target_port === 'in_2');
  });
  await page.mouse.move(0, 0);
  await clickNode('strong-target');
  await waitInspectorBranch('node', 'strong-target');
  assert.equal(await slotHelp.count(), 1,
    'the slot OR help trigger disappeared after adding a second slot');

  await clickNode('start');
  await waitInspectorBranch('node', 'start');
  const inlineStart = await page.evaluate(async () => {
    const { t } = await import('/console/i18n.js');
    return Array.from(document.querySelectorAll('#cvInspectorBody .rtc-ins-note'))
      .some(node => node.textContent.includes(t('cv.ins.startNote')));
  });
  assert.equal(inlineStart, false, 'the start note is still printed inline');
  const startHelp = page.locator('#cvInspectorBody [data-help="cv.ins.startNote"]');
  assert.equal(await startHelp.count(), 1, 'the start help trigger is missing');
  await startHelp.hover();
  await waitFor(() => !document.getElementById('cvHelpTip').hidden);
  assert.equal((await page.locator('#cvHelpTip').innerText()).trim(),
    await textOf('cv.ins.startNote'), 'the start bubble copy is wrong');

  await startHelp.focus();
  await waitFor(() => !document.getElementById('cvHelpTip').hidden);
  await page.keyboard.press('Escape');
  await waitFor(() => document.getElementById('cvHelpTip').hidden);

  await page.mouse.move(0, 0);
  await page.evaluate(async () => {
    const { setLang } = await import('/console/i18n.js');
    setLang('en');
  });
  assert.equal(await page.evaluate(() => document.documentElement.lang), 'en',
    'setLang did not switch the document language');
  /* 切语言会重绘检查器；防御性重选 start，确保仍在节点分支。 */
  await clickNode('start');
  await waitInspectorBranch('node', 'start');
  await startHelp.hover();
  await waitFor(() => !document.getElementById('cvHelpTip').hidden);
  assert.equal((await page.locator('#cvHelpTip').innerText()).trim(),
    await textOf('cv.ins.startNote'), 'the help bubble did not switch to English');
  await page.evaluate(async () => {
    const { setLang } = await import('/console/i18n.js');
    setLang('zh');
  });
});

test('canvas help bubbles: palette footer', async () => {
  await ensureBaselineTree();
  await openCanvas();
  await waitInspectorBranch('graph', 'root');
  assert.equal(await page.locator('.rtc-pal-foot').count(), 0,
    'the palette footer is still rendered');
  const help = page.locator('#cvPalette .rtc-pal-h [data-help="cv.paletteFoot"]');
  assert.equal(await help.count(), 1, 'the palette help trigger is missing');
  assert.equal(await help.getAttribute('aria-label'),
    await page.evaluate(async () => {
      const { t } = await import('/console/i18n.js');
      return t('cv.help');
    }), 'the palette help trigger has no accessible name');
  await help.hover();
  await waitFor(() => {
    const node = document.getElementById('cvHelpTip');
    return !!node && !node.hidden;
  });
  assert.equal((await page.locator('#cvHelpTip').innerText()).trim(),
    await page.evaluate(async () => {
      const { t } = await import('/console/i18n.js');
      return t('cv.paletteFoot');
    }), 'the palette bubble copy is wrong');
  await screenshot('help-palette.png');

  /* 折叠成 42px 竖条后 `?` 必须让位，否则会被 overflow:hidden 裁掉。 */
  await page.mouse.move(0, 0);
  await waitFor(() => document.getElementById('cvHelpTip').hidden);
  await page.locator('#cvPalToggle').click();
  await waitFor(() => document.getElementById('cvPalette').classList.contains('is-collapsed'));
  assert.equal(await help.isHidden(), true,
    'the palette help trigger still takes space in the collapsed rail');
  await page.locator('#cvPalToggle').click();
  await waitFor(() => !document.getElementById('cvPalette').classList.contains('is-collapsed'));
  assert.equal(await help.isVisible(), true,
    'the palette help trigger did not come back when the palette expanded');
});

await runIfMain(import.meta.url);
