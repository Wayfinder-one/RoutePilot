/* DraftStore 纯状态契约测试（Task 8，规格 Step 1/Step 3）。
 *
 * 运行：node --test scripts/console_draft_test.mjs
 * 约束：不加载 DOM、不访问 localStorage / fetch；store 只做内存状态。
 */
import test from 'node:test';
import assert from 'node:assert/strict';

import { DraftStore, HISTORY_LIMIT } from '../router/console/routing/draft.js';
import { clone } from '../router/console/routing/runtime-schema.js';
import * as RTGraph from '../router/console/routing/graph.js';
import { createMinimalTree } from '../router/console/routing/document.js';
import * as RTDocument from '../router/console/routing/document.js';
import * as RTSchema from '../router/console/routing/runtime-schema.js';
import { RoutingController } from '../router/console/routing/controller.js';
import { api } from '../router/console/api.js';

/* 严格自包含：新草稿必须携带完整四字段运行快照（createMinimalTree 不再物化）。
   model 必须出现在 runtime.backends.models 里，否则 target 会引用快照外的模型。 */
function minimalRuntime(model, periods) {
  const modelId = model || 'qwen3-8b';
  return {
    backends: {
      providers: [{ name: 'local', base_url: 'http://upstream.test/v1', key_env: '', reasoning_format: 'openai' }],
      models: [{ id: modelId, upstream: modelId, provider: 'local', profile: {} }]
    },
    jev: null,
    jev_window: { input_tokens: 1024, context_tokens: 4096 },
    time_periods: periods || []
  };
}

function minimalTree(model, periods) {
  const modelId = model || 'qwen3-8b';
  return createMinimalTree(modelId, minimalRuntime(modelId, periods));
}

function storeWith(model) {
  const store = new DraftStore();
  store.load(minimalTree(model), { saved: true });
  return store;
}

test('change records one undo entry and redo is cleared', () => {
  const store = new DraftStore();
  store.load(minimalTree('qwen3-8b'));
  /* 不再手工塞一条假历史：若 change() 不记历史，下面的 undoStack 断言会直接失败。 */
  assert.equal(store.change('behavior', tree => { tree.name = 'one'; }), true);
  assert.equal(store.undoStack.length, 1);
  assert.equal(store.undo(), true);
  assert.equal(store.redoStack.length, 1);
  assert.equal(store.change('behavior', tree => { tree.name = 'two'; }), true);
  assert.equal(store.redoStack.length, 0, 'a new change did not clear the redo stack');
  assert.equal(store.undoStack.length, 1);
  assert.equal(store.tree.name, 'two');
});

test('change is a no-op without a loaded tree or while locked', () => {
  const empty = new DraftStore();
  assert.equal(empty.change('behavior', () => { throw new Error('must not mutate'); }), false);

  const running = storeWith();
  running.setTryRunning(true);
  assert.equal(running.change('behavior', tree => { tree.name = 'x'; }), false);
  assert.equal(running.undo(), false);
  assert.equal(running.redo(), false);
  assert.equal(running.tree.name, '新决策组');

  running.setTryRunning(false);
  const saving = storeWith();
  saving.setSaving(true);
  assert.equal(saving.change('behavior', tree => { tree.name = 'y'; }), false);
  assert.equal(saving.tree.name, '新决策组');
  assert.equal(saving.undoStack.length, 0);

  /* 保存锁同样拒绝 undo/redo（draft.js 的两处 return false），且不得消耗栈。 */
  const locked = storeWith();
  assert.equal(locked.change('behavior', tree => { tree.name = 'one'; }), true);
  assert.equal(locked.change('behavior', tree => { tree.name = 'two'; }), true);
  assert.equal(locked.undo(), true);
  assert.equal(locked.undoStack.length, 1);
  assert.equal(locked.redoStack.length, 1);
  const current = locked.tree;
  const name = locked.tree.name;

  locked.setSaving(true);
  assert.equal(locked.undo(), false, 'undo ran while a save was in flight');
  assert.equal(locked.redo(), false, 'redo ran while a save was in flight');
  assert.equal(locked.undoStack.length, 1, 'a blocked undo consumed the undo stack');
  assert.equal(locked.redoStack.length, 1, 'a blocked redo consumed the redo stack');
  assert.equal(locked.tree, current, 'a blocked undo/redo replaced the draft');
  assert.equal(locked.tree.name, name);

  locked.setSaving(false);
  assert.equal(locked.redo(), true);
  assert.equal(locked.tree.name, 'two');
});

test('change snapshots before/after so later mutations do not leak into history', () => {
  const store = storeWith();
  assert.equal(store.change('behavior', tree => {
    tree.root.nodes[1].models = [{ model: 'qwen3-32b' }];
  }), true);
  const entry = store.undoStack[store.undoStack.length - 1];
  assert.equal(entry.kind, 'behavior');
  assert.equal(entry.before.root.nodes[1].models[0].model, 'qwen3-8b');
  assert.equal(entry.after.root.nodes[1].models[0].model, 'qwen3-32b');
  store.tree.root.nodes[1].models[0].model = 'mutated-after-the-fact';
  assert.equal(entry.after.root.nodes[1].models[0].model, 'qwen3-32b');
});

test('dirty classification covers behavior, display, layout and clean', () => {
  const store = storeWith();
  assert.equal(store.dirtyKind, 'clean');

  store.change('behavior', tree => {
    tree.root.nodes[1].models = [{ model: 'qwen3-32b' }];
  });
  assert.equal(store.dirtyKind, 'behavior');

  store.undo();
  assert.equal(store.dirtyKind, 'clean');

  store.change('display', tree => { tree.name = '仅显示名变化'; });
  assert.equal(store.dirtyKind, 'display');

  store.undo();
  store.change('layout', tree => {
    tree.root.nodes[0].position = { x: 123, y: 456 };
  });
  assert.equal(store.dirtyKind, 'layout');

  store.undo();
  assert.equal(store.dirtyKind, 'clean');
});

test('history caps at 100 entries and drops the oldest', () => {
  const store = storeWith();
  for (let index = 0; index < HISTORY_LIMIT + 1; index += 1) {
    assert.equal(store.change('behavior', tree => { tree.name = 'draft-' + index; }), true);
  }
  assert.equal(store.undoStack.length, HISTORY_LIMIT);
  assert.equal(store.undoStack[0].after.name, 'draft-1');
  assert.equal(store.undoStack[store.undoStack.length - 1].after.name, 'draft-100');

  let undone = 0;
  while (store.undo()) undone += 1;
  assert.equal(undone, HISTORY_LIMIT);
  /* 第 1 条历史被上限丢弃：撤到底只能回到 draft-0（被丢弃那条的 after）。 */
  assert.equal(store.tree.name, 'draft-0');
  assert.equal(store.redoStack.length, HISTORY_LIMIT);
});

test('undo and redo walk the stack without clearing the other direction', () => {
  const store = storeWith();
  store.change('behavior', tree => { tree.name = 'one'; });
  store.change('behavior', tree => { tree.name = 'two'; });

  assert.equal(store.undo(), true);
  assert.equal(store.tree.name, 'one');
  assert.equal(store.canRedo, true);
  assert.equal(store.redo(), true);
  assert.equal(store.tree.name, 'two');
  assert.equal(store.canRedo, false);
  assert.equal(store.canUndo, true);
  assert.equal(store.undo(), true);
  assert.equal(store.undo(), true);
  assert.equal(store.tree.name, '新决策组');
  assert.equal(store.undo(), false);
  assert.equal(store.redo(), true);
  assert.equal(store.tree.name, 'one');
});

test('markSaved replaces the baseline and resets the dirty kind', () => {
  const store = storeWith();
  store.change('behavior', tree => { tree.name = '本地草稿'; });
  assert.equal(store.dirtyKind, 'display');

  const server = clone(store.tree);
  server.name = '服务端名称';
  server.tree_revision = 'abc123';
  assert.equal(store.markSaved(server), true);
  assert.equal(store.saved.name, '服务端名称');
  assert.equal(store.saved.tree_revision, 'abc123');
  /* 基线按值保存：即使调用方传的就是当前草稿本身，之后改 tree 也不能回写 saved。
     如果 markSaved 只存引用，下面的 saved.name 会跟着变成“基线之后的修改”。 */
  store.tree.name = '再次本地修改';
  assert.equal(store.saved.name, '服务端名称');
  assert.equal(store.dirtyKind, 'display');

  assert.equal(store.markSaved(store.tree), true);
  assert.equal(store.saved.name, '再次本地修改');
  store.tree.name = '基线之后的修改';
  assert.equal(store.saved.name, '再次本地修改', 'markSaved kept a live reference to the draft');

  /* 替换而不是合并：新基线缺少 tree_revision 时，上一版基线的字段不能残留。 */
  const withRevision = clone(store.tree);
  withRevision.tree_revision = 'abc123';
  assert.equal(store.markSaved(withRevision), true);
  assert.equal(store.saved.tree_revision, 'abc123');
  const withoutRevision = clone(store.tree);
  delete withoutRevision.tree_revision;
  assert.equal(store.markSaved(withoutRevision), true);
  assert.equal('tree_revision' in store.saved, false,
    'markSaved merged into the previous baseline instead of replacing it');

  store.markSaved(clone(store.tree));
  assert.equal(store.dirtyKind, 'clean');
});

test('load resets both history stacks and the saved baseline', () => {
  const store = storeWith();
  store.change('behavior', tree => { tree.name = 'dirty'; });
  store.load(minimalTree('qwen3-32b'), { saved: true });
  assert.equal(store.undoStack.length, 0);
  assert.equal(store.redoStack.length, 0);
  assert.equal(store.dirtyKind, 'clean');
  assert.equal(store.saved.root.nodes[1].models[0].model, 'qwen3-32b');

  store.load(minimalTree('qwen3-32b'));
  assert.equal(store.saved, null);
  assert.equal(store.dirtyKind, 'behavior');
});

test('runtime travels with the draft and undo/redo keep deep copies', () => {
  const store = new DraftStore();
  const periods = [{ name: 'peak', days: [0, 1, 2, 3, 4, 5, 6], start: '08:00', end: '11:00' }];
  const tree = minimalTree('qwen3-8b', periods);
  /* 严格契约：新草稿直接携带完整四字段运行快照（没有「待保存再物化」的中间态）。 */
  assert.deepEqual(Object.keys(tree.runtime).sort(),
    ['backends', 'jev', 'jev_window', 'time_periods']);
  assert.deepEqual(tree.runtime.time_periods.map(period => period.name), ['peak']);
  assert.equal(tree.runtime.backends.models[0].id, 'qwen3-8b');
  store.load(tree, { saved: true });
  assert.equal(store.dirtyKind, 'clean');

  assert.equal(store.change('behavior', draft => {
    draft.runtime.time_periods = [{ name: 'normal', days: [0], start: '11:00', end: '18:00' }];
  }), true);
  assert.equal(store.dirtyKind, 'behavior');

  /* 历史快照是深拷贝：撤销后改当前树不能回写到 before 快照。 */
  const before = store.undoStack[0].before;
  assert.equal(store.undo(), true);
  assert.equal(store.tree.runtime.time_periods[0].name, 'peak');
  store.tree.runtime.time_periods[0].name = 'mutated-after-undo';
  assert.equal(before.runtime.time_periods[0].name, 'peak', 'undo history kept a live runtime reference');

  assert.equal(store.redo(), true);
  assert.equal(store.tree.runtime.time_periods[0].name, 'normal');
  assert.equal(store.dirtyKind, 'behavior');

  /* 窗口数值随 runtime 一起参与 dirty 判定。 */
  assert.equal(store.change('behavior', draft => { draft.runtime.jev_window.input_tokens = 256; }), true);
  assert.equal(store.undo(), true);
  assert.equal(store.tree.runtime.jev_window.input_tokens, 1024);

  /* 整组替换运行快照（例如应用 JEV 选择/导入）是可撤销的 behavior 变更。 */
  const replacement = clone(store.tree.runtime);
  replacement.jev = {
    id: 'jev-b', base_url: 'http://jev-b.test', model: 'd1-b', key_env: '',
    timeout_seconds: 12, instructions: '选择', state_template: '{request}'
  };
  replacement.jev_window = { input_tokens: 2048, context_tokens: 8192 };
  assert.equal(store.change('behavior', draft => { draft.runtime = clone(replacement); }), true);
  assert.equal(store.tree.runtime.jev.id, 'jev-b');
  assert.deepEqual(store.tree.runtime.jev_window, { input_tokens: 2048, context_tokens: 8192 });
  assert.equal(store.undo(), true);
  assert.equal(store.tree.runtime.jev, null);
  assert.equal(store.tree.runtime.jev_window.input_tokens, 1024);
  assert.equal(store.tree.runtime.time_periods[0].name, 'normal');
});

test('subscribers observe load/change/undo/redo/saved events', () => {
  const store = new DraftStore();
  const seen = [];
  const off = store.subscribe(event => seen.push(event.type));
  store.load(minimalTree('qwen3-8b'), { saved: true });
  store.change('behavior', tree => { tree.name = 'x'; });
  store.undo();
  store.redo();
  store.markSaved(clone(store.tree));
  off();
  store.change('behavior', tree => { tree.name = 'y'; });
  assert.deepEqual(seen, ['load', 'change', 'undo', 'redo', 'saved']);
});

/* ── 生命周期与草稿语义的边界（Task 8 canonical 行为测试）────────────
   `root_token_id` 是行为（参与 tree_revision/behaviorCanonical）；`enabled` /
   `default` 是服务端生命周期（只经 enable/disable/default 端点写入，普通保存
   不得携带）。这条契约一旦反过来，换绑主 KEY 会被当生命周期丢弃、或启停被当
   行为改动导致每次脏检查都误报。 */
test('the main KEY binding is behavior while enabled and default are lifecycle only', () => {
  const store = storeWith();
  assert.equal(store.change('behavior', tree => { tree.root_token_id = 2; }), true);
  assert.equal(store.dirtyKind, 'behavior');
  store.undo();
  const before = store.tree;
  store.tree.enabled = true;
  store.tree.default = true;
  assert.equal(RTDocument.behaviorCanonical(before), RTDocument.behaviorCanonical(store.tree));
});

/* 生命周期回包把 enabled/default 写进基线时不能把草稿判脏；主 KEY 换绑必须判脏。
   两者都走 markSaved：changeKind 只比较 behavior/editable canonical。 */
test('a lifecycle-only baseline keeps the draft clean while the main KEY dirties it', () => {
  const store = storeWith();
  const lifecycle = clone(store.tree);
  lifecycle.enabled = true;
  lifecycle.default = true;
  lifecycle.tree_revision = 'rev-2';
  lifecycle.document_sha256 = 'hash-2';
  assert.equal(store.markSaved(lifecycle), true);
  assert.equal(store.dirtyKind, 'clean', 'enabled/default leaked into the behavior canonical');

  const next = clone(store.tree);
  next.default = false;
  assert.equal(store.markSaved(next), true);
  assert.equal(store.dirtyKind, 'clean', 'clearing default must not dirty the draft');

  assert.equal(store.change('behavior', tree => { tree.root_token_id = 2; }), true);
  assert.equal(store.dirtyKind, 'behavior', 'the main KEY binding must be a behavior edit');
});

/* ── RoutingController 生命周期编排（Task 8 §Step 3）───────────────────
   controller.js 在 Node 里可装载：api.js / i18n.js 的 DOM 路径都有守卫，
   管理面请求通过替换 api.post / api.put 的返回值注入回包。 */
function lifecycleHooks(store) {
  const events = [];
  return {
    events,
    toast: (message, tone) => events.push({ type: 'toast', message, tone }),
    askDiscard: async () => true,
    render: () => events.push({ type: 'render' }),
    renderIssues: () => {},
    revealIssues: () => {},
    refreshDirty: () => events.push({ type: 'refreshDirty' }),
    syncSaving: () => events.push({ type: 'syncSaving' }),
    setIssues: () => {},
    isInspectorEditing: () => false,
    fitAfterReplace: () => {},
    renderTreeSelect: () => events.push({ type: 'renderTreeSelect' }),
    getCatalog: () => null,
    change: (kind, mutate) => store.change(kind, mutate),
  };
}

/* 服务端 GET /admin/trees/{id} / lifecycle 回包里的完整 v7 envelope：
   serialize 产出的就是 API/文件同一形状（顶层 canvas + 扁平四运行字段）。 */
function serverDocument(id, overrides) {
  const document = JSON.parse(RTDocument.serialize(minimalTree()));
  document.id = id;
  document.name = 'QA ' + id;
  document.root_token_id = 0;
  return Object.assign(document, {
    tree_revision: 'a'.repeat(64),
    updated_at: '2026-11-24T00:00:00+00:00',
    document_sha256: 'b'.repeat(64),
  }, overrides || {});
}

function lifecycleFixture(id, documentOverrides) {
  const treeId = id || 'tree-nav';
  const store = new DraftStore();
  const hooks = lifecycleHooks(store);
  const controller = new RoutingController({ store, hooks });
  controller.loadTree(serverDocument(treeId, documentOverrides), true);
  return { store, controller, hooks, treeId };
}

test('setEnabled adopts the server enabled/default flags instead of default = enabled', async () => {
  const { store, controller, hooks, treeId } = lifecycleFixture('tree-b', {
    enabled: true,
    default: true,
  });
  /* 控制台里当前图是被启用的默认图；现在用户去启用第二张图（tree-a 已是默认）。 */
  const originalPost = api.post;
  const calls = [];
  api.post = async (path) => {
    calls.push(path);
    return {
      trees: [
        serverDocument('tree-a', {
          enabled: true, default: true,
          tree_revision: 'c'.repeat(64), document_sha256: 'd'.repeat(64),
          updated_at: '2026-11-24T00:00:01+00:00',
        }),
        serverDocument(treeId, {
          enabled: true, default: false, root_token_id: 2,
          tree_revision: 'e'.repeat(64), document_sha256: 'f'.repeat(64),
          updated_at: '2026-11-24T00:00:02+00:00',
        }),
      ],
      snapshot_revision: 'rev-2',
      graph_status: { ready: true },
    };
  };
  try {
    store.tree.enabled = false;
    store.tree.default = false;
    store.saved.enabled = false;
    store.saved.default = false;
    assert.equal(await controller.setEnabled(true), true);
    assert.deepEqual(calls, ['/admin/trees/' + treeId + '/enable']);
    assert.equal(store.tree.enabled, true);
    assert.equal(store.tree.default, false,
      'enabling a second graph must not force default = enabled');
    assert.equal(store.saved.enabled, true);
    assert.equal(store.saved.default, false,
      'the save baseline must keep the server-returned default flag');
    /* 生命周期写改写文件字节：保存基线必须同步 revision/hash/主 KEY 绑定，
       否则下一次普通保存必然 409 graph_conflict。 */
    assert.equal(store.tree.tree_revision, 'e'.repeat(64));
    assert.equal(store.saved.tree_revision, 'e'.repeat(64));
    assert.equal(store.tree.document_sha256, 'f'.repeat(64));
    assert.equal(store.saved.document_sha256, 'f'.repeat(64));
    assert.equal(store.tree.root_token_id, 2);
    assert.equal(store.saved.root_token_id, 2);
    assert.equal(store.dirtyKind, 'clean', 'a lifecycle response must not dirty the draft');
    assert.equal(controller.snapshotRevision, 'rev-2');
    assert.equal(controller.trees.length, 2);
    assert.deepEqual(controller.trees.map(tree => tree.default), [true, false]);
    assert.ok(hooks.events.some(event => event.type === 'toast' && /已启用/.test(event.message)));
  } finally {
    api.post = originalPost;
  }
});

test('setDefault exists and merges the returned envelope into the save baseline', async () => {
  const { store, controller, hooks, treeId } = lifecycleFixture('tree-b', {
    enabled: true,
    default: false,
  });
  const originalPut = api.put;
  const originalPost = api.post;
  const calls = [];
  let persisted = null;
  api.put = async (path, payload) => {
    calls.push(['PUT', path, payload.base_document_sha256]);
    /* 真实服务端回包 = 提交的 envelope + 服务端生命周期/revision 字段。 */
    const echoed = clone(payload);
    delete echoed.base_document_sha256;
    persisted = Object.assign(echoed, {
      enabled: true, default: false,
      tree_revision: '1'.repeat(64), document_sha256: '2'.repeat(64),
      updated_at: '2026-11-24T00:00:03+00:00',
    });
    return { tree: persisted, snapshot_revision: 'rev-save' };
  };
  api.post = async (path) => {
    calls.push(['POST', path]);
    assert.equal(path, '/admin/trees/' + treeId + '/default');
    /* /default 回包里的当前图 = 刚才保存落盘的那份 + 新的生命周期/revision。 */
    const current = Object.assign(clone(persisted), {
      enabled: true, default: true,
      tree_revision: '5'.repeat(64), document_sha256: '6'.repeat(64),
      updated_at: '2026-11-24T00:00:04+00:00',
    });
    return {
      trees: [
        serverDocument('tree-a', {
          enabled: true, default: false,
          tree_revision: '3'.repeat(64), document_sha256: '4'.repeat(64),
        }),
        current,
      ],
      snapshot_revision: 'rev-default',
      graph_status: { ready: true },
    };
  };
  try {
    /* 草稿脏（布局改动）：setDefault 必须先保存草稿，再发 default。 */
    assert.equal(store.change('layout', tree => {
      tree.root.nodes[0].position = { x: 99, y: 99 };
    }), true);
    assert.equal(store.dirtyKind, 'layout');
    assert.equal(await controller.setDefault(), true);
    assert.deepEqual(calls.map(call => call[0] + ' ' + call[1]), [
      'PUT /admin/trees/' + treeId,
      'POST /admin/trees/' + treeId + '/default',
    ], 'setDefault must save the dirty draft before switching the default graph');
    assert.equal(calls[0][2], 'b'.repeat(64), 'the save must carry the previous baseline hash');
    assert.equal(store.tree.default, true);
    assert.equal(store.tree.enabled, true);
    assert.equal(store.saved.default, true);
    assert.equal(store.saved.document_sha256, '6'.repeat(64));
    assert.equal(store.tree.document_sha256, '6'.repeat(64));
    assert.equal(store.dirtyKind, 'clean');
    assert.equal(controller.snapshotRevision, 'rev-default');
    assert.equal(controller.trees.find(tree => tree.id === treeId).default, true);
    assert.equal(controller.trees.find(tree => tree.id === 'tree-a').default, false);
    assert.ok(hooks.events.some(event =>
      event.type === 'toast' && /默认/.test(event.message)),
    'setDefault must toast the localized success message');
    assert.ok(hooks.events.some(event => event.type === 'renderTreeSelect'),
      'setDefault must re-render the tree selector');
  } finally {
    api.put = originalPut;
    api.post = originalPost;
  }
});

/* ── 导入 / 导出（Task 10）：文件名与版本门都必须是 v7 ──────────────────
   exportTree 的下载文件名是 -v7.json；applyImport 走 graph.parseImport 的
   固定拒绝文案，v5/v6 文档（version 5 / 6、token_ids）不会被静默转换。 */
test('exportTree downloads a v7 document and import rejects v5 and v6', () => {
  const originalDocument = globalThis.document;
  const downloads = [];
  globalThis.document = {
    createElement: () => ({
      setAttribute() {}, remove() {},
      click() { downloads.push(this.download); },
      set href(value) {}, get href() { return ''; },
      download: '', rel: '',
    }),
    body: { appendChild() {} },
  };
  try {
    const { store, controller, hooks } = lifecycleFixture('tree-export');
    assert.equal(controller.exportTree(), true);
    assert.deepEqual(downloads, ['tree-export.sr-routing-graph-v7.json'],
      'the exported file name must advertise the v7 envelope');

    /* v7 导入：root_token_id 随整图替换，且是一次可撤销的 behavior 变更。
       导入文件是纯 v7 文档（服务端的 id/revision/hash 不是文件字段）。 */
    const doc = JSON.parse(RTDocument.serialize(minimalTree()));
    doc.name = '导入的组';
    doc.root_token_id = 3;
    assert.equal(controller.applyImport(JSON.stringify(doc)), true);
    assert.equal(store.tree.name, '导入的组');
    assert.equal(store.tree.root_token_id, 3);
    assert.equal(store.dirtyKind, 'behavior');
    assert.equal(store.undo(), true);
    assert.equal(store.tree.root_token_id, 0, 'undo restores the previous binding');

    /* v5 文档（version 5 + token_ids）必须被拒，草稿保持原状。 */
    const v5 = JSON.parse(JSON.stringify(doc));
    v5.version = 5;
    v5.token_ids = [5];
    delete v5.root_token_id;
    const before = JSON.stringify(store.tree);
    assert.equal(controller.applyImport(JSON.stringify(v5)), false);
    assert.equal(JSON.stringify(store.tree), before, 'a rejected import must not touch the draft');
    assert.ok(hooks.events.some(event =>
      event.type === 'toast' && /v7/.test(event.message)),
    'the rejection toast must state that only v7 is accepted');

    /* v6 文档（仅版本号不同）同样必须被拒：控制台不留 v6 路径。 */
    const v6 = JSON.parse(JSON.stringify(doc));
    v6.version = 6;
    const beforeV6 = JSON.stringify(store.tree);
    assert.equal(controller.applyImport(JSON.stringify(v6)), false);
    assert.equal(JSON.stringify(store.tree), beforeV6, 'a rejected v6 import must not touch the draft');
  } finally {
    if (originalDocument === undefined) delete globalThis.document;
    else globalThis.document = originalDocument;
  }
});

/* ── Task 11：空草稿（spec §6.2）──────────────────────────────────────
   新建决策组不再依赖模型目录：start→target-1（无模型）、空 backends、
   jev 为 null、时段取全局 JSON 目录；启用时服务端仍强制 target 有模型。 */
const BLANK_PERIODS = [
  { name: 'peak', days: [0, 1, 2, 3, 4], start: '09:00', end: '18:00' },
];

test('createBlankTree builds the complete v7 blank draft shape', () => {
  const tree = RTDocument.createBlankTree(BLANK_PERIODS);
  assert.equal(tree.name, '新决策组');
  assert.equal(tree.root_token_id, 0);
  assert.equal(tree.enabled, false);
  assert.equal(tree.default, false);
  assert.equal(tree.timezone, 'Asia/Shanghai');
  assert.deepEqual(tree.sticky, { enabled: false, ttl_seconds: 1800 });
  assert.deepEqual(tree.runtime, {
    backends: { providers: [], models: [] },
    jev: null,
    jev_window: { input_tokens: 1024, context_tokens: 4096 },
    time_periods: BLANK_PERIODS,
  }, 'the blank draft runtime must be exactly the server-pinned empty shape');
  assert.deepEqual(RTSchema.validateRuntime(tree.runtime), [],
    'the blank draft runtime must pass the client contract');

  const target = tree.root.nodes.find(node => node.type === 'target');
  assert.deepEqual(target.models, [], 'a blank draft target starts with no models');
  assert.equal(target.priority, 1);
  assert.equal(target.id, 'target-1');
  assert.equal(tree.root.error_fallback, 'target-1');
  assert.deepEqual(tree.root.nodes.map(node => node.id), ['start', 'target-1']);
  assert.deepEqual(tree.root.edges, [{
    id: 'e-start-out-target-1-in_1', source: 'start', source_port: 'out',
    target: 'target-1', target_port: 'in_1', condition: null,
  }]);
  /* 空 target.models 是「停用草稿」的合法结构（启用级 target_models_required
     只由服务端 enable 校验发出，不在客户端结构校验里）。 */
  const hard = RTGraph.validate(tree.root).filter(issue => issue.level !== 'hint');
  assert.deepEqual(hard, [], 'the blank draft root must pass structure validation');

  /* 时段目录缺失/非法时降级为空数组，不抛异常。 */
  assert.deepEqual(RTDocument.createBlankTree().runtime.time_periods, []);
  assert.deepEqual(
    RTDocument.createBlankTree([BLANK_PERIODS[0], null, 'bogus']).runtime.time_periods,
    [BLANK_PERIODS[0]]);
});

function blankController(catalog) {
  const store = new DraftStore();
  const hooks = lifecycleHooks(store);
  hooks.getCatalog = () => catalog;
  const controller = new RoutingController({ store, hooks });
  return { store, controller, hooks };
}

test('newDraftTree builds a blank draft without any model catalog', () => {
  const { controller } = blankController({
    providers: [], services: [], periods: BLANK_PERIODS,
  });
  const tree = controller.newDraftTree();
  assert.ok(tree.id, 'a new draft must carry a client id for the save envelope');
  assert.equal(tree.name, '新决策组');
  assert.deepEqual(tree.runtime.backends, { providers: [], models: [] },
    'newDraftTree must not synthesize a model/provider without a catalog');
  assert.equal(tree.runtime.jev, null);
  assert.deepEqual(tree.runtime.time_periods, BLANK_PERIODS,
    'the blank draft takes its periods from the global JSON catalog');
  assert.deepEqual(tree.root.nodes.find(node => node.type === 'target').models, []);

  /* 目录未就绪（null）时同样是空草稿：新建不再被「没有模型」阻断。 */
  const bare = blankController(null);
  const bareTree = bare.controller.newDraftTree();
  assert.deepEqual(bareTree.runtime.backends, { providers: [], models: [] });
  assert.deepEqual(bareTree.runtime.time_periods, []);
  assert.deepEqual(bareTree.root.nodes.find(node => node.type === 'target').models, []);
});

test('enabling a blank draft surfaces the server target_models_required gate', async () => {
  const { controller, hooks } = blankController({
    providers: [], services: [], periods: BLANK_PERIODS,
  });
  const tree = controller.newDraftTree();
  controller.loadTree(tree, true);
  const issueBatches = [];
  hooks.setIssues = issues => issueBatches.push(issues);
  const originalPost = api.post;
  api.post = async path => {
    assert.match(path, /\/enable$/);
    /* 服务端 enable 校验的 422：空 target.models 被 target_models_required 拦住。 */
    const error = new Error(422);
    error.status = 422;
    error.detail = [{
      code: 'target_models_required',
      zh: 'target 未配置任何模型：target-1',
      en: 'Target has no models configured: target-1',
      node_id: 'target-1',
      level: 'hard',
      params: {},
    }];
    throw error;
  };
  try {
    assert.equal(await controller.setEnabled(true), false,
      'enabling a blank draft must be refused by the server gate');
    assert.ok(issueBatches.length, 'the 422 issue array must reach the validation bar');
    assert.ok(issueBatches[0].some(issue => issue.code === 'target_models_required'));
    assert.ok(hooks.events.some(event =>
      event.type === 'toast' && /启用失败/.test(event.message)),
    'the user must see the localized enable-failed message');
  } finally {
    api.post = originalPost;
  }
});
