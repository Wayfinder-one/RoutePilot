/* RoutePilot console · 主 KEY 单选弹层契约测试（Node 侧，无 jsdom）
   ------------------------------------------------------------------
   仓库 devDependencies 只有 playwright-core，没有 jsdom；Node 直测惯例是纯函数
   直测。本文件分两层覆盖 token-picker.js：

   · 纯函数：`isSelectableRoot` / `buildRootPickerRows` / `manualInputRoot`
     ——主 KEY 过滤、单选高亮、手工输入的子 KEY → root 映射与降级。
   · DOM 流：文件内自带**最小 DOM 桩**（只实现弹层实际用到的
     createElement / querySelector(All) / addEventListener / click /
     className / textContent / appendChild / remove / setAttribute），
     走完「打开 → 单选 → 应用 / 取消 / Esc / 遮罩 / 手工输入」的 Promise 流程。

   真实浏览器表现（样式、焦点、视觉）仍由 playwright QA 覆盖，不在这里重复。
   ------------------------------------------------------------------ */
import test from 'node:test';
import assert from 'node:assert/strict';

import {
  buildCredentialPickerRows,
  buildRootPickerRows,
  isSelectableRoot,
  manualInputCredential,
  manualInputRoot,
  openCredentialTokenPicker,
  openRootTokenPicker,
} from '../router/console/token-picker.js';

const tokens = [
  { id: 2, name: 'routepilot-jev', department: '国网', user_id: 9,
    user_name: 'test0908001', token_type: 0, parent_id: 0, is_system: false },
  { id: 3, name: 'jev', department: '国网', user_id: 10,
    user_name: 'zhangzhonghao', token_type: 3, parent_id: 0, is_system: false },
  { id: 7, name: 'child', user_id: 9, user_name: 'test0908001',
    token_type: 4, parent_id: 2, is_system: false },
  { id: 8, name: 'orphan', user_id: 9, user_name: 'test0908001',
    token_type: 4, parent_id: 0, is_system: false },
  { id: 5, name: 'system_default', user_id: 17, user_name: 'wenfang',
    token_type: 0, parent_id: 0, is_system: true },
];

/* ── 纯函数 ─────────────────────────────────────────────────────── */

test('isSelectableRoot keeps top-level non-sub tokens only', () => {
  assert.equal(isSelectableRoot(tokens[0]), true);   // 顶级通用 KEY
  assert.equal(isSelectableRoot(tokens[1]), true);   // 用户主 KEY
  assert.equal(isSelectableRoot(tokens[4]), true);   // 系统令牌（顶级）
  assert.equal(isSelectableRoot(tokens[2]), false);  // 子 KEY
  assert.equal(isSelectableRoot(tokens[3]), false);  // 孤儿子 KEY（parent_id=0 但 type=4）
  assert.equal(isSelectableRoot(null), false);
  assert.equal(isSelectableRoot({ name: 'no-id', parent_id: 0, token_type: 0 }), false);
});

test('buildRootPickerRows lists only selectable roots and marks the selected one', () => {
  const rows = buildRootPickerRows(tokens, 3);
  assert.deepEqual(rows.map(row => row.id), [2, 3, 5]);
  assert.deepEqual(rows.map(row => row.selected), [false, true, false]);
  assert.equal(rows[0].label, 'routepilot-jev (#2)');
  assert.equal(rows[0].meta, '通用 KEY');
  assert.equal(rows[1].meta, '用户主 KEY');
  assert.equal(rows[2].meta, '系统令牌');
  /* 同名令牌（多个 system_default）靠归属行区分：所属用户 + 所属部门。 */
  assert.equal(rows[0].owner, '所属用户 test0908001 · 所属部门 国网');
  assert.equal(rows[1].owner, '所属用户 zhangzhonghao · 所属部门 国网');
  assert.equal(rows[2].owner, '所属用户 wenfang · 所属部门 未设置');
  const missing = buildRootPickerRows([
    { id: 9, name: 'system_default', user_id: 21, token_type: 0, parent_id: 0 },
  ], 0);
  assert.equal(missing[0].owner, '所属用户 #21 · 所属部门 未设置',
    'user_name 缺失时退回 user_id，不能把归属行丢掉');

  const none = buildRootPickerRows(tokens, 0);
  assert.deepEqual(none.map(row => row.selected), [false, false, false]);
  assert.deepEqual(buildRootPickerRows(null, 3), []);
});

test('manualInputRoot maps a child key to its root, rejects bad ids and passes unknown ids', () => {
  assert.deepEqual(manualInputRoot('7', tokens), { root: 2, mapped: true });
  assert.deepEqual(manualInputRoot(' 2 ', tokens), { root: 2 });
  assert.deepEqual(manualInputRoot('5', tokens), { root: 5 });
  assert.deepEqual(manualInputRoot('8', tokens), { error: 'orphan' });
  assert.deepEqual(manualInputRoot('999', tokens), { root: 999, unmapped: true },
    '未配置/缓存窗口下查不到目录时按 ID 直收（降级路径）');
  ['', '  ', 'routepilot', '0', '-3', '2.5', null, undefined].forEach(value => {
    assert.deepEqual(manualInputRoot(value, tokens), { error: 'invalid' }, JSON.stringify(value));
  });
});

/* ── 最小 DOM 桩 ─────────────────────────────────────────────────── */

function parseCompound(part) {
  const compound = { tag: null, classes: [], attrs: [] };
  let rest = part;
  const tag = /^[a-zA-Z][\w-]*/.exec(rest);
  if (tag) {
    compound.tag = tag[0].toUpperCase();
    rest = rest.slice(tag[0].length);
  }
  while (rest) {
    if (rest[0] === '.') {
      const match = /^\.([\w-]+)/.exec(rest);
      if (!match) throw new Error('bad selector: ' + part);
      compound.classes.push(match[1]);
      rest = rest.slice(match[0].length);
    } else if (rest[0] === '[') {
      const end = rest.indexOf(']');
      if (end < 0) throw new Error('bad selector: ' + part);
      const body = rest.slice(1, end);
      const eq = body.indexOf('=');
      if (eq < 0) compound.attrs.push([body.trim(), undefined]);
      else compound.attrs.push([
        body.slice(0, eq).trim(),
        body.slice(eq + 1).trim().replace(/^["']|["']$/g, ''),
      ]);
      rest = rest.slice(end + 1);
    } else {
      throw new Error('bad selector: ' + part);
    }
  }
  return compound;
}

function matchesCompound(node, compound) {
  if (compound.tag && node.tagName !== compound.tag) return false;
  const classes = String(node.className || '').split(/\s+/).filter(Boolean);
  if (!compound.classes.every(name => classes.includes(name))) return false;
  return compound.attrs.every(([name, value]) => {
    const actual = node.getAttribute(name);
    if (actual === null) return false;
    return value === undefined || actual === value;
  });
}

function matchesSelector(node, compounds) {
  if (!matchesCompound(node, compounds[compounds.length - 1])) return false;
  let index = compounds.length - 2;
  let parent = node.parentNode;
  while (index >= 0) {
    while (parent && !matchesCompound(parent, compounds[index])) parent = parent.parentNode;
    if (!parent) return false;
    index -= 1;
    parent = parent.parentNode;
  }
  return true;
}

class FakeElement {
  constructor(tagName, ownerDocument) {
    this.tagName = String(tagName || '').toUpperCase();
    this.ownerDocument = ownerDocument;
    this.parentNode = null;
    this.children = [];
    this.attributes = new Map();
    this.className = '';
    this.textContent = '';
    this.hidden = false;
    this.disabled = false;
    this.checked = false;
    this.type = '';
    this.value = '';
    this.placeholder = '';
    this.listeners = new Map();
  }
  setAttribute(name, value) {
    this.attributes.set(String(name), String(value));
    if (name === 'class') this.className = String(value);
  }
  getAttribute(name) { return this.attributes.has(name) ? this.attributes.get(name) : null; }
  removeAttribute(name) { this.attributes.delete(name); }
  addEventListener(type, listener) {
    if (!this.listeners.has(type)) this.listeners.set(type, []);
    this.listeners.get(type).push(listener);
  }
  removeEventListener(type, listener) {
    const list = this.listeners.get(type) || [];
    this.listeners.set(type, list.filter(item => item !== listener));
  }
  appendChild(child) { child.parentNode = this; this.children.push(child); return child; }
  append(...nodes) { nodes.forEach(node => this.appendChild(node)); }
  remove() {
    if (this.parentNode) {
      const index = this.parentNode.children.indexOf(this);
      if (index >= 0) this.parentNode.children.splice(index, 1);
    }
    this.parentNode = null;
  }
  focus() { this.ownerDocument.activeElement = this; }
  click() { dispatch(this, 'click'); }
  querySelector(selector) { return queryAll(this, selector)[0] || null; }
  querySelectorAll(selector) { return queryAll(this, selector); }
}

class FakeDocument {
  constructor() {
    this.body = new FakeElement('body', this);
    this.documentElement = new FakeElement('html', this);
    this.activeElement = null;
    this.listeners = new Map();
  }
  createElement(tagName) { return new FakeElement(tagName, this); }
  addEventListener(type, listener) {
    if (!this.listeners.has(type)) this.listeners.set(type, []);
    this.listeners.get(type).push(listener);
  }
  removeEventListener(type, listener) {
    const list = this.listeners.get(type) || [];
    this.listeners.set(type, list.filter(item => item !== listener));
  }
  querySelector(selector) { return queryAll(this.body, selector)[0] || null; }
  querySelectorAll(selector) { return queryAll(this.body, selector); }
}

function descendants(root) {
  const out = [];
  const walk = node => node.children.forEach(child => {
    out.push(child);
    walk(child);
  });
  walk(root);
  return out;
}

function queryAll(root, selector) {
  const compounds = String(selector).trim().split(/\s+/).map(parseCompound);
  return descendants(root).filter(node => matchesSelector(node, compounds));
}

/* 极简事件流：目标 + 祖先（含 document）按注册顺序收到事件。 */
function dispatch(target, type, props) {
  const document = target.ownerDocument || target;
  const event = Object.assign({ type, target, defaultPrevented: false }, props || {});
  event.preventDefault = () => { event.defaultPrevented = true; };
  event.stopPropagation = () => { event.propagationStopped = true; };
  const path = [];
  for (let node = target; node; node = node.parentNode) path.push(node);
  if (path.indexOf(document) < 0) path.push(document);
  for (const node of path) {
    const listeners = node.listeners && node.listeners.get(type);
    if (listeners) [...listeners].forEach(listener => listener.call(node, event));
    if (event.propagationStopped) break;
  }
  return event;
}

async function withDom(run) {
  const document = new FakeDocument();
  const previous = globalThis.document;
  globalThis.document = document;
  try {
    return await run(document);
  } finally {
    if (previous === undefined) delete globalThis.document;
    else globalThis.document = previous;
  }
}

async function flush() {
  await new Promise(resolve => setImmediate(resolve));
}

/* ── 弹层流程 ───────────────────────────────────────────────────── */

test('picker renders only selectable roots and applies the selected id', async () => {
  await withDom(async document => {
    const pending = openRootTokenPicker({ tokens, selected: 3 });
    const rows = document.querySelectorAll('.rpc-token-item');
    assert.equal(rows.length, 3);
    assert.deepEqual(rows.map(row => row.getAttribute('data-token-id')), ['2', '3', '5']);
    const selected = document.querySelectorAll('.rpc-token-item.is-selected');
    assert.equal(selected.length, 1, '单选：唯一高亮');
    assert.equal(selected[0].getAttribute('data-token-id'), '3');
    const boxes = document.querySelectorAll('.rpc-token-item input');
    assert.deepEqual(boxes.map(box => box.type), ['radio', 'radio', 'radio']);
    assert.deepEqual(boxes.map(box => box.checked),
      [false, true, false], '原生 radio 同步选中态');
    assert.equal(document.querySelector('[data-act="apply"]').disabled, false);
    /* 每行都有归属行：名称 + 类型 + 所属用户/部门三行，归属人可区分同名 KEY。 */
    assert.deepEqual(document.querySelectorAll('.rpc-token-owner').map(node => node.textContent), [
      '所属用户 test0908001 · 所属部门 国网',
      '所属用户 zhangzhonghao · 所属部门 国网',
      '所属用户 wenfang · 所属部门 未设置',
    ]);
    document.querySelector('[data-act="apply"]').click();
    assert.equal(await pending, 3);
    assert.equal(document.querySelector('.rpc-modal-overlay'), null, '应用后弹层关闭');
  });
});

test('row click keeps one highlight and Esc resolves null', async () => {
  await withDom(async document => {
    const pending = openRootTokenPicker({ tokens, selected: 0 });
    const apply = document.querySelector('[data-act="apply"]');
    assert.equal(apply.disabled, true, '未选中时不能应用');
    const rows = document.querySelectorAll('.rpc-token-item');
    rows[0].click();
    rows[2].click();
    assert.deepEqual(
      document.querySelectorAll('.rpc-token-item.is-selected')
        .map(row => row.getAttribute('data-token-id')),
      ['5']);
    assert.deepEqual(
      document.querySelectorAll('.rpc-token-item input').map(box => box.checked),
      [false, false, true], '点击行后 radio 互斥');
    assert.equal(apply.disabled, false);
    dispatch(document, 'keydown', { key: 'Escape' });
    assert.equal(await pending, null);
    assert.equal(document.querySelector('.rpc-modal-overlay'), null);
  });
});

test('row click then Apply resolves the clicked id', async () => {
  await withDom(async document => {
    const pending = openRootTokenPicker({ tokens, selected: 0 });
    document.querySelectorAll('.rpc-token-item')[1].click();
    assert.equal(
      document.querySelector('.rpc-token-item.is-selected').getAttribute('data-token-id'),
      '3');
    document.querySelector('[data-act="apply"]').click();
    assert.equal(await pending, 3);
  });
});

test('radio change from keyboard keeps current and the Apply target in sync', async () => {
  await withDom(async document => {
    const pending = openRootTokenPicker({ tokens, selected: 0 });
    const boxes = document.querySelectorAll('.rpc-token-item input');
    /* 原生 radio 组用方向键切换时只改 checked 并派发 change（没有 click）；
       桩不模拟方向键，直接改 checked + dispatch('change') 就是正确的仿真。 */
    boxes[1].checked = true;
    dispatch(boxes[1], 'change');
    assert.equal(
      document.querySelector('.rpc-token-item.is-selected').getAttribute('data-token-id'),
      '3', '可见选中与 .is-selected 同步');
    assert.deepEqual(boxes.map(box => box.checked), [false, true, false]);
    document.querySelector('[data-act="apply"]').click();
    assert.equal(await pending, 3, '应用绑定的是键盘选中的主 KEY，而不是旧值');
  });
});

test('cancel button, close button and overlay click all resolve null', async () => {
  const cases = [
    document => document.querySelector('[data-act="cancel"]').click(),
    document => document.querySelector('[data-act="close"]').click(),
    document => document.querySelector('.rpc-modal-overlay').click(),
  ];
  for (const cancel of cases) {
    await withDom(async document => {
      const pending = openRootTokenPicker({ tokens, selected: 2 });
      cancel(document);
      assert.equal(await pending, null);
      assert.equal(document.querySelector('.rpc-modal-overlay'), null);
    });
  }
});

test('search filters rows by name/id/department and reports no match', async () => {
  await withDom(async document => {
    const pending = openRootTokenPicker({ tokens, selected: 0 });
    const search = document.querySelector('.rpc-token-search');
    const visibleIds = () => document.querySelectorAll('.rpc-token-item')
      .filter(row => !row.hidden)
      .map(row => row.getAttribute('data-token-id'));
    search.value = 'routepilot';
    dispatch(search, 'input');
    assert.deepEqual(visibleIds(), ['2']);
    search.value = '5';
    dispatch(search, 'input');
    assert.deepEqual(visibleIds(), ['5'], '按 ID 搜索');
    search.value = '国网';
    dispatch(search, 'input');
    assert.deepEqual(visibleIds(), ['2', '3']);
    search.value = 'zhangzhonghao';
    dispatch(search, 'input');
    assert.deepEqual(visibleIds(), ['3'], '按所属用户搜索');
    search.value = 'zzz';
    dispatch(search, 'input');
    assert.deepEqual(visibleIds(), []);
    assert.equal(document.querySelector('.rpc-token-no-match').hidden, false);
    document.querySelector('[data-act="cancel"]').click();
    assert.equal(await pending, null);
  });
});

test('manual sub KEY input maps to its root and toasts the mapping', async () => {
  await withDom(async document => {
    const notices = [];
    const pending = openRootTokenPicker({
      tokens, selected: 0, toast: message => notices.push(message),
    });
    const input = document.querySelector('.rpc-token-manual input');
    input.value = '7';
    document.querySelector('.rpc-token-manual button').click();
    assert.equal(await pending, 2, '输入子 KEY 直接应用其主 KEY');
    assert.equal(notices.length, 1);
    assert.match(notices[0], /#2/);
    assert.equal(document.querySelector('.rpc-modal-overlay'), null);
  });
});

test('invalid and orphan manual input are rejected without resolving', async () => {
  await withDom(async document => {
    const notices = [];
    const pending = openRootTokenPicker({
      tokens, selected: 0, toast: message => notices.push(message),
    });
    let resolved = false;
    pending.then(() => { resolved = true; });
    const input = document.querySelector('.rpc-token-manual input');
    const submit = document.querySelector('.rpc-token-manual button');

    input.value = 'routepilot';
    submit.click();
    await flush();
    assert.equal(resolved, false, '非数字 ID 不得应用');
    assert.match(notices[0], /正整数/);
    assert.equal(document.querySelectorAll('.rpc-token-item.is-selected').length, 0);

    input.value = '8';
    submit.click();
    await flush();
    assert.equal(resolved, false, '孤儿子 KEY 不得应用');
    assert.match(notices[1], /孤儿子 KEY/);
    assert.equal(document.querySelectorAll('.rpc-token-item.is-selected').length, 0);
    assert.ok(document.querySelector('.rpc-modal-overlay'), '弹层保持打开');

    document.querySelector('[data-act="cancel"]').click();
    assert.equal(await pending, null);
  });
});

test('empty catalog still accepts a manual root id (TF-unconfigured path)', async () => {
  await withDom(async document => {
    const pending = openRootTokenPicker({ tokens: [], selected: 0 });
    assert.equal(document.querySelectorAll('.rpc-token-item').length, 0);
    assert.equal(document.querySelector('.rpc-token-empty').hidden, false);
    assert.equal(document.querySelector('[data-act="apply"]').disabled, true);
    const input = document.querySelector('.rpc-token-manual input');
    input.value = '42';
    document.querySelector('.rpc-token-manual button').click();
    assert.equal(await pending, 42);
  });
});

test('manual notice uses the shared toast when no override is passed', async () => {
  await withDom(async document => {
    const pending = openRootTokenPicker({ tokens, selected: 0 });
    const input = document.querySelector('.rpc-token-manual input');
    input.value = '7';
    /* api.js 的 toast 用 setTimeout 自动移除；捕获这个计时器（不真正排程），
       既能断言默认 toast 真的被创建与自动移除，又不让生产延时拖住测试进程 2.2s。 */
    const removalTimers = [];
    const realSetTimeout = globalThis.setTimeout;
    globalThis.setTimeout = (callback, ms) => { removalTimers.push(callback); return 0; };
    try {
      document.querySelector('.rpc-token-manual button').click();
    } finally {
      globalThis.setTimeout = realSetTimeout;
    }
    assert.equal(await pending, 2);
    const notice = document.querySelector('.toast');
    assert.ok(notice, '默认走 api.js 的 toast');
    assert.match(notice.textContent, /#2/);
    assert.equal(removalTimers.length, 1, 'toast 自动移除已排期');
    removalTimers.forEach(callback => callback());
    assert.equal(document.querySelector('.toast'), null, '计时器回调移除 toast');
  });
});

/* ── 凭据语义（决策服务目录）：不映射子 KEY、目录内必须存在 ───────── */

test('buildCredentialPickerRows lists every key including sub keys', () => {
  const rows = buildCredentialPickerRows(tokens, 7);
  assert.deepEqual(rows.map(row => row.id), [2, 3, 7, 8, 5]);
  assert.deepEqual(rows.map(row => row.selected), [false, false, true, false, false]);
  assert.equal(rows[2].meta, '子 KEY（父 KEY #2）');
  /* 选择结果就是自身 ID：绝不映射成主 KEY。 */
  assert.equal(rows[2].id, 7);
  assert.deepEqual(buildCredentialPickerRows(null, 1), []);
});

test('manualInputCredential requires an existing positive id', () => {
  assert.deepEqual(manualInputCredential('7', tokens).credential, 7);
  assert.deepEqual(manualInputCredential('0', tokens), { error: 'invalid' });
  assert.deepEqual(manualInputCredential('x', tokens), { error: 'invalid' });
  assert.deepEqual(manualInputCredential('99', tokens), { error: 'unavailable' });
});

test('openCredentialTokenPicker resolves to the actual key id and never maps', async () => {
  await withDom(async document => {
    const pending = openCredentialTokenPicker({ tokens, selected: 0 });
    const rows = document.querySelectorAll('.rpc-token-item');
    assert.deepEqual(rows.map(row => row.getAttribute('data-token-id')),
      ['2', '3', '7', '8', '5'], '子 KEY 也列出');
    rows.find(row => row.getAttribute('data-token-id') === '7').click();
    document.querySelector('[data-act="apply"]').click();
    assert.equal(await pending, 7, '选择子 KEY 返回自身 ID，不映射主 KEY');
  });
});

test('openCredentialTokenPicker rejects ids missing from the catalog', async () => {
  await withDom(async document => {
    const notices = [];
    const pending = openCredentialTokenPicker({
      tokens, selected: 0, toast: message => notices.push(message),
    });
    const input = document.querySelector('.rpc-token-manual-input');
    input.value = '99';
    document.querySelector('[data-act="manual"]').click();
    assert.equal(notices.length, 1);
    assert.match(notices[0], /目录里没有这个 Key/);
    document.querySelector('[data-act="cancel"]').click();
    assert.equal(await pending, null);
  });
});

test('openCredentialTokenPicker manual path accepts a listed id', async () => {
  await withDom(async document => {
    const pending = openCredentialTokenPicker({ tokens, selected: 0 });
    const input = document.querySelector('.rpc-token-manual-input');
    input.value = '8';
    document.querySelector('[data-act="manual"]').click();
    assert.equal(await pending, 8);
  });
});
