/* RoutePilot 控制台 QA · 决策服务管理（列表 → 配置页，与决策管理同构）
   ------------------------------------------------------------------
   本文件只注册用例，不启动服务：真实启动、mock token-factory、浏览器与管理面
   API 全部由 ../console_qa.mjs 提供（同一进程内单页顺序执行）。
   入口：`node scripts/console_qa/jev.mjs` 或 `npm run check:console`。

   页面契约（设计 §8）：
   - `jev.html` 是列表：工具栏（搜索/刷新）、表格（服务 ID / 模型 / Key / 窗口 /
     超时 / 引用图 / 操作）、右上「新增决策服务」；整行可点进入配置页；
   - `jev-detail.html?id=<服务>` 是整页表单：基础信息 / 运行参数 / 请求模板 /
     连接测试 四段，底部操作条 `连接测试 · 删除 · 保存`；
   - 有引用图时保存先弹 `#jevImpact` 影响确认，确认后同批次同步全部引用图；
   - 删除被引用服务 409，列表行按 `referenced_trees` 直接禁用；
   - 明文 Key 永不出现在页面、网络响应或目录里。
   ------------------------------------------------------------------ */

import assert from 'node:assert/strict';
import {
  QA_JEV_TOKEN_ID,
  QA_SUB_TOKEN_ID,
  QA_TOKEN_KEY,
  TREE_ID,
  api,
  expectHttpStatusError,
  mockBase,
  mockState,
  page,
  qaToken,
  resetExpectedHttpStatusErrors,
  routerBase,
  runIfMain,
  test,
  waitFor,
} from '../console_qa.mjs';

async function openList() {
  await page.goto(routerBase + '/console/jev.html');
  await page.waitForSelector('#jevRows', { timeout: 20000 });
  await page.waitForFunction(() =>
    document.querySelector('#jevRows tr') !== null
    || document.getElementById('jevEmpty').hidden === false, null, { timeout: 20000 });
}

async function openService(id) {
  await page.goto(routerBase + '/console/jev-detail.html?id=' + encodeURIComponent(id));
  await page.waitForSelector('#jevForm', { timeout: 20000 });
  await waitForDetailReady();
  await waitForLoadedService(id);
}

/* 表单 DOM 出现 ≠ 初始化完成：token 目录与目录加载都是异步的。页面在
   HTML 里先禁用操作按钮，初始化结束后才打 data-ready=1（jev-detail-view.js）。 */
async function waitForDetailReady() {
  await page.waitForFunction(() => {
    const form = document.getElementById('jevForm');
    return form !== null && form.dataset.ready === '1'
      && form.getAttribute('aria-busy') === null;
  }, null, { timeout: 20000 });
}

/* 等视图真正回填完（值 + 只读），避免读到静态 HTML 的中间态。 */
async function waitForLoadedService(id) {
  await page.waitForFunction(expected => {
    const input = document.getElementById('jevServiceId');
    return input !== null && input.value === expected && input.readOnly === true;
  }, id, { timeout: 20000 });
}

async function openNewService() {
  await page.goto(routerBase + '/console/jev-detail.html');
  await page.waitForSelector('#jevForm', { timeout: 20000 });
  await waitForDetailReady();
}

async function listIds() {
  return page.locator('#jevRows tr[data-jev-service-id]').evaluateAll(
    rows => rows.map(row => row.getAttribute('data-jev-service-id')));
}

/* 目录里的所有明文 Key / 管理员凭据都不得出现在页面与响应里。 */
async function assertNoSecrets(label) {
  const html = await page.content();
  for (const secret of ['qa-admin-token',
    QA_TOKEN_KEY(QA_JEV_TOKEN_ID), QA_TOKEN_KEY(QA_SUB_TOKEN_ID), QA_TOKEN_KEY(5)]) {
    assert.equal(html.includes(secret), false,
      label + ' leaked a plaintext key/credential: ' + secret);
  }
  /* 登录必需的界面：目录扫描也走 Bearer 会话（匿名只会拿到 401 错误体）。 */
  const catalog = await (await fetch(routerBase + '/admin/jev',
    { headers: { authorization: 'Bearer ' + qaToken } })).text();
  for (const secret of ['qa-admin-token', 'qa-jev-key-']) {
    assert.equal(catalog.includes(secret), false,
      label + ' leaked a plaintext key through the catalog API: ' + secret);
  }
}

async function deleteServiceIfPresent(id) {
  const catalog = await api('GET', '/admin/jev');
  if (!catalog.services.some(service => service.id === id)) return;
  await fetch(routerBase + '/admin/jev/' + encodeURIComponent(id), {
    method: 'DELETE',
    headers: { 'content-type': 'application/json', authorization: 'Bearer ' + qaToken },
    body: JSON.stringify({ base_revision: catalog.revision }),
  });
}

/* Node 侧轮询（`waitFor` 是把断言送进页面执行的，那里没有 api）。 */
async function poll(fn, label, { timeout = 20000, interval = 100 } = {}) {
  const deadline = Date.now() + timeout;
  while (Date.now() < deadline) {
    const value = await fn();
    if (value) return value;
    await new Promise(resolve => setTimeout(resolve, interval));
  }
  throw new Error(label + ': timed out after ' + timeout + 'ms');
}

async function waitForCatalogChange(previousRevision, label) {
  return poll(async () => {
    const catalog = await api('GET', '/admin/jev');
    return catalog.revision !== previousRevision ? catalog : null;
  }, label);
}

/* 凭据选择器：打开 → 选中令牌 → 应用。 */
async function pickToken(tokenId) {
  await page.locator('#jevTokenButton').click();
  await page.waitForSelector('.rpc-modal-overlay .rpc-token-item', { timeout: 20000 });
  await page.locator('.rpc-token-item[data-token-id="' + tokenId + '"]').click();
  await page.locator('[data-act="apply"]').click();
}

async function waitForModels() {
  await page.waitForFunction(() =>
    Array.from(document.querySelectorAll('#jevModel option'))
      .some(option => option.value), null, { timeout: 20000 });
}

/* 弹层必须是「覆盖视口的浮层」，而不是页面底部的普通块：token-picker 的样式
   一旦只存在于 routing.css，只引 shared.css 的页面就会退化成内联块
   （2026-12-02 线上事故）。 */
async function assertOverlay({ selector, label }) {
  const box = await page.evaluate(sel => {
    const overlay = document.querySelector(sel);
    if (!overlay) return null;
    const style = getComputedStyle(overlay);
    const rect = overlay.getBoundingClientRect();
    return {
      position: style.position,
      coverW: Math.abs(rect.width - window.innerWidth) <= 1,
      coverH: Math.abs(rect.height - window.innerHeight) <= 1,
      top: Math.round(rect.top),
      left: Math.round(rect.left),
    };
  }, selector);
  assert.ok(box, label + ': the modal overlay is missing');
  assert.equal(box.position, 'fixed',
    label + ': the modal overlay is not fixed-positioned (' + box.position + ')');
  assert.ok(box.coverW && box.coverH,
    label + ': the modal overlay does not cover the viewport: ' + JSON.stringify(box));
  assert.equal(box.top, 0, label + ': the overlay is in the page flow');
  assert.equal(box.left, 0, label + ': the overlay is in the page flow');
}

/* ── 1. 列表 → 新建 → 试连 → 保存 → 编辑 → 删除 ──────────────────────── */

test('JEV list creates, tests, edits and deletes an unreferenced service', async () => {
  await deleteServiceIfPresent('qa-ui');
  await openList();
  await page.locator('#jevNew').click();
  await page.waitForURL(/jev-detail\.html$/, { timeout: 20000 });
  await page.waitForSelector('#jevForm', { timeout: 20000 });
  await waitForDetailReady();

  /* 服务级 instructions 已移除；请求模板保留，并带一个可聚焦的问号说明。 */
  assert.equal(await page.locator('#jevInstructions').count(), 0,
    'the retired service-level instructions field is still rendered');
  assert.equal(await page.locator('.jev-help').count(), 1,
    'the state-template help button is missing');
  const template = await page.locator('#jevStateTemplate').inputValue();
  assert.ok(template.includes('{request}') && !template.includes('【任务】'),
    'the new-service state template is not the optimized default: ' + template);
  await page.locator('.jev-help').focus();
  const templateTip = await page.locator('.jev-help-tip').textContent();
  assert.ok(templateTip.includes('{request}') && templateTip.includes('question'),
    'the state-template help text does not explain {request}/questions: ' + templateTip);

  /* 新建草稿：地址只读、模型下拉在选 Key 前为空、删除不可用。 */
  assert.equal(await page.locator('#jevBaseUrl').getAttribute('readonly') !== null, true,
    'the service URL is editable in the form');
  assert.equal(await page.locator('#jevDelete').isDisabled(), true,
    'a draft offers delete before it exists');
  assert.equal(await page.locator('#jevSave').isDisabled(), false,
    'the save action is unavailable before initialization finished');
  assert.equal(await page.locator('#jevTest').isDisabled(), false,
    'the probe action is unavailable before initialization finished');
  assert.deepEqual(await page.evaluate(() => Array.from(
    document.querySelectorAll('#jevModel option')).map(option => option.value).filter(Boolean)),
  [], 'the model dropdown is populated before a key is chosen');

  await page.locator('#jevServiceId').fill('qa-ui');
  await pickToken(QA_SUB_TOKEN_ID);
  assert.equal(await page.locator('#jevTokenButton').getAttribute('data-token-id'),
    String(QA_SUB_TOKEN_ID), 'the picker did not bind the actual key id');
  await waitForModels();
  await page.locator('#jevModel').selectOption('d1-2B');

  /* 草稿试连：真实 SystemOne 调用使用表单里的 Key；不写目录。 */
  const before = await api('GET', '/admin/jev');
  const callsBefore = mockState.systemoneCalls.length;
  await page.locator('#jevTest').click();
  await page.waitForFunction(() =>
    document.getElementById('jevTestResult').dataset.state === 'pass',
    null, { timeout: 30000 });
  const probed = mockState.systemoneCalls.slice(callsBefore);
  assert.ok(probed.length >= 1, 'the draft test did not reach /v1/systemone');
  assert.equal(probed[probed.length - 1].authorization,
    'Bearer ' + QA_TOKEN_KEY(QA_SUB_TOKEN_ID),
    'the draft test did not use the key selected in the form');
  assert.equal(probed[probed.length - 1].model, 'd1-2B',
    'the draft test did not use the model selected in the form');
  const probeView = await page.evaluate(() => ({
    requestOpen: !document.getElementById('jevTestRequestDetails').hidden
      && document.getElementById('jevTestRequestDetails').open,
    request: document.getElementById('jevTestRequest').textContent,
    summary: document.getElementById('jevTestResult').textContent,
    raw: document.getElementById('jevTestRaw').textContent,
  }));
  assert.equal(probeView.requestOpen, true,
    'the probe request panel is missing or collapsed');
  for (const question of ['routing_team', 'is_urgent', 'severity']) {
    assert.ok(probeView.request.includes('"' + question + '"'),
      'the probe request panel is missing question ' + question);
  }
  assert.ok(probeView.summary.includes('团队') && probeView.summary.includes('严重度'),
    'the probe summary does not show the three answers: ' + probeView.summary);
  assert.ok(probeView.raw.includes('"answers"') && probeView.raw.includes('"request"'),
    'the raw panel does not contain the request and answers');
  assert.deepEqual((await api('GET', '/admin/jev')).revision, before.revision,
    'the draft test wrote the catalog');

  /* 保存 → 本页落编辑态（不整页跳转）→ 列表出现新行。 */
  const revisionBeforeCreate = (await api('GET', '/admin/jev')).revision;
  await page.locator('#jevSave').click();
  const created = await waitForCatalogChange(revisionBeforeCreate, 'the created service');
  const saved = created.services.find(service => service.id === 'qa-ui');
  assert.ok(saved, 'the created service is missing from the catalog');
  assert.equal(saved.token_id, QA_SUB_TOKEN_ID);
  assert.equal(saved.model, 'd1-2B');
  assert.equal(saved.base_url, mockBase,
    'the catalog base_url is not the Core token-factory URL');
  /* 新建后不跳转：等本页切到编辑态（URL 只做 replaceState），发布结果
     （包括 publish_error）必须在这个页面上给出，而不是被跳转吞掉。 */
  await waitForLoadedService('qa-ui');
  assert.equal(new URL(page.url()).searchParams.get('id'), 'qa-ui',
    'creating a service did not update the page URL');
  await page.waitForFunction(() => {
    const status = document.getElementById('jevStatus');
    return status && status.textContent.includes('已保存');
  }, null, { timeout: 20000 });
  assert.equal(await page.locator('#jevDelete').isDisabled(), false,
    'the created service is not editable in place');

  await openList();
  assert.ok((await listIds()).includes('qa-ui'), 'the list does not show the new service');
  const refs = await page.locator('#jevRows tr[data-jev-service-id="qa-ui"] .jev-refs')
    .textContent();
  assert.equal(refs.trim(), '未引用', 'an unreferenced service shows a reference count');

  /* 点行进入配置页 → 改窗口 → 保存。 */
  await page.locator('#jevRows tr[data-jev-service-id="qa-ui"]').click();
  await page.waitForURL(/jev-detail\.html\?id=qa-ui$/, { timeout: 20000 });
  await page.waitForSelector('#jevForm', { timeout: 20000 });
  await waitForLoadedService('qa-ui');
  assert.equal(await page.locator('#jevServiceId').getAttribute('readonly') !== null, true,
    'an existing service id is editable');
  await page.locator('#jevInputTokens').fill('2048');
  await page.locator('#jevSave').click();
  const edited = await waitForCatalogChange(created.revision, 'the edited window');
  /* 状态文本在「重载目录 → 重新拉模型」之后才写入：等它出现，别读到中间态。 */
  await page.waitForFunction(() =>
    document.getElementById('jevStatus').textContent.includes('已保存'),
  null, { timeout: 20000 });
  assert.equal(edited.services.find(service => service.id === 'qa-ui').input_tokens, 2048,
    'the edited window did not reach the catalog');
  const status = (await page.locator('#jevStatus').textContent()).trim();
  assert.ok(status.includes('已保存') && !status.includes('未发布'),
    'a successful save must read as saved: ' + status);
  assert.equal(await page.locator('#jevStatus').getAttribute('data-tone'), null,
    'a successful save must not carry the warning tone');

  /* 列表行删除：原生 confirm 接受后目录里消失。 */
  await openList();
  const dialogPromise = page.waitForEvent('dialog', { timeout: 20000 });
  const clickPromise = page.locator('#jevRows tr[data-jev-service-id="qa-ui"] [data-delete-service]')
    .click();
  const dialog = await dialogPromise;
  assert.match(dialog.message(), /qa-ui/);
  await dialog.accept();
  await clickPromise;
  await poll(async () => {
    const catalog = await api('GET', '/admin/jev');
    return catalog.services.some(service => service.id === 'qa-ui') ? null : catalog;
  }, 'the deleted service to disappear');
  await page.waitForFunction(() =>
    document.querySelector('#jevRows tr[data-jev-service-id="qa-ui"]') === null,
  null, { timeout: 20000 });
  await assertNoSecrets('the JEV list and detail pages');
});

/* ── 2. 新建草稿：先校验字段，未保存离开必须确认 ──────────────────────── */

test('JEV new draft validates fields and asks before leaving', async () => {
  await openNewService();
  const before = await api('GET', '/admin/jev');

  /* 空草稿点保存：显示字段校验（而不是静默返回或发请求）。 */
  await page.locator('#jevSave').click();
  await page.waitForFunction(() => {
    const status = document.getElementById('jevStatus');
    return status && status.textContent.includes('请修正');
  }, null, { timeout: 20000 });
  const invalid = await page.locator('#jevStatus').textContent();
  assert.match(invalid, /服务 ID|Key|模型/,
    'the empty draft did not name the missing fields: ' + invalid);
  assert.deepEqual((await api('GET', '/admin/jev')).revision, before.revision,
    'an invalid draft reached the catalog');

  /* 只填 ID（未选 Key/模型）也算脏草稿：离开必须确认，取消保留输入。 */
  await page.locator('#jevServiceId').fill('qa-unsaved-draft');
  const message = await clickWithDialog(page.locator('#jevBack'), false);
  assert.match(message, /未保存|unsaved/i,
    'leaving a partially filled new draft did not ask for confirmation: ' + message);
  await page.waitForTimeout(200);
  assert.match(page.url(), /jev-detail\.html$/,
    'cancelling the confirmation still left the new-service page');
  assert.equal(await page.locator('#jevServiceId').inputValue(), 'qa-unsaved-draft');

  await clickWithDialog(page.locator('#jevBack'), true);
  await page.waitForURL(/jev\.html$/, { timeout: 20000 });
});

/* ── 3. 凭据选择器：子 KEY 保留自身 ID，换 Key 清空模型 ───────────────── */

test('JEV credential picker keeps the child id and changing key clears model', async () => {
  await openNewService();
  await page.locator('#jevServiceId').fill('qa-picker');
  await page.locator('#jevTokenButton').click();
  await assertOverlay({ selector: '.rpc-modal-overlay', label: 'credential picker' });
  await page.locator('.rpc-token-item[data-token-id="' + QA_SUB_TOKEN_ID + '"]').click();
  await page.locator('[data-act="apply"]').click();
  assert.equal(await page.locator('#jevTokenButton').getAttribute('data-token-id'),
    String(QA_SUB_TOKEN_ID));
  await waitForModels();
  await page.locator('#jevModel').selectOption('d1-2B');
  assert.equal(await page.locator('#jevModel').inputValue(), 'd1-2B');

  /* 换回主 KEY #2：模型必须清空，等待重新选择。 */
  await pickToken(QA_JEV_TOKEN_ID);
  await waitForModels();
  const cleared = await page.evaluate(() => ({
    selected: document.getElementById('jevModel').value,
    options: Array.from(document.querySelectorAll('#jevModel option'))
      .map(option => option.value).filter(Boolean),
  }));
  assert.equal(cleared.selected, '',
    'changing the key kept the previous model selected');
  assert.ok(cleared.options.length > 0,
    'changing the key produced no SystemOne models for the new key');
});

/* ── 4. 影响确认：同步引用图；被引用服务不可删 ─────────────────────────── */

test('JEV impact confirmation updates a referencing graph and blocks delete', async () => {
  const catalog = await api('GET', '/admin/jev');
  const base = catalog.services.find(service => service.id === 'default');
  const service = {
    id: 'qa-impact', token_id: QA_SUB_TOKEN_ID, model: 'd1-2B',
    timeout_seconds: 10,
    state_template: base.state_template, input_tokens: 1024, context_tokens: 4096,
  };
  await deleteServiceIfPresent('qa-impact');
  const fresh = await api('GET', '/admin/jev');
  await api('POST', '/admin/jev', { service, base_revision: fresh.revision });

  const source = (await api('GET', '/admin/trees/' + TREE_ID)).tree;
  const tree = {
    id: 'qa-jev-ref', name: 'QA JEV ref', description: '', root_token_id: 0,
    root: source.root, canvas: {}, timezone: source.timezone, sticky: source.sticky,
    backends: source.backends, time_periods: source.time_periods,
    jev: {
      id: service.id, base_url: base.base_url, model: service.model,
      key_env: '', timeout_seconds: 10,
      state_template: service.state_template,
    },
    jev_window: { input_tokens: 1024, context_tokens: 4096 },
  };
  const created = await api('POST', '/admin/trees', tree);
  assert.equal(created.tree.id, 'qa-jev-ref');
  try {
    /* 列表直接展示引用数，并禁用删除。 */
    await openList();
    await page.waitForFunction(() => {
      const row = document.querySelector('#jevRows tr[data-jev-service-id="qa-impact"]');
      return row && row.querySelector('.jev-refs') &&
        row.querySelector('.jev-refs').textContent.trim() !== '未引用';
    }, null, { timeout: 20000 });
    const rowRefs = await page.locator('#jevRows tr[data-jev-service-id="qa-impact"] .jev-refs')
      .textContent();
    assert.match(rowRefs.trim(), /1/, 'the reference count is not shown in the list');
    assert.equal(await page.locator(
      '#jevRows tr[data-jev-service-id="qa-impact"] [data-delete-service]').isDisabled(),
    true, 'a referenced service is deletable from the list');

    await openService('qa-impact');
    await page.locator('#jevInputTokens').fill('2048');
    /* 有引用图时首次保存是设计上的 409 影响确认：声明这一条，其余 4xx 仍算错误。 */
    expectHttpStatusError({ url: /\/admin\/jev\/qa-impact$/, status: /409/ });
    await page.locator('#jevSave').click();
    await page.waitForSelector('#jevImpact[open]', { timeout: 20000 });
    const dialogBox = await page.evaluate(() => {
      const dialog = document.getElementById('jevImpact');
      const rect = dialog.getBoundingClientRect();
      const style = getComputedStyle(dialog);
      return {
        open: dialog.open,
        modal: typeof dialog.matches === 'function' ? dialog.matches(':modal') : null,
        position: style.position,
        inViewport: rect.left >= 0 && rect.top >= 0
          && rect.right <= window.innerWidth && rect.bottom <= window.innerHeight,
        backdrop: getComputedStyle(dialog, '::backdrop').position,
      };
    });
    assert.equal(dialogBox.open, true, 'the impact dialog is not open');
    assert.notEqual(dialogBox.modal, false,
      'the impact dialog is not a modal (it would render in the page flow)');
    assert.equal(dialogBox.position, 'fixed',
      'the impact dialog is not fixed-positioned: ' + dialogBox.position);
    assert.equal(dialogBox.inViewport, true,
      'the impact dialog overflows the viewport: ' + JSON.stringify(dialogBox));
    const listed = await page.evaluate(() => ({
      rows: Array.from(document.querySelectorAll('#jevImpactList li'))
        .map(row => row.textContent.trim()),
      state: Array.from(document.querySelectorAll('#jevImpactList .jev-impact-state'))
        .map(node => node.textContent.trim()),
    }));
    assert.ok(listed.rows.some(text => text.includes('qa-jev-ref')),
      'the impact list does not name the referencing graph: ' + listed.rows.join('|'));

    await page.locator('#jevImpactConfirm').click();
    await page.waitForFunction(() => !document.querySelector('#jevImpact[open]'),
      null, { timeout: 20000 });
    await page.waitForTimeout(100);
    resetExpectedHttpStatusErrors();
    const updated = await poll(async () => {
      const current = (await api('GET', '/admin/trees/qa-jev-ref')).tree;
      return current.jev_window.input_tokens === 2048 ? current : null;
    }, 'the referencing graph window to be synchronized');
    assert.equal(updated.jev_window.input_tokens, 2048,
      'the confirmed save did not synchronize the referencing graph window');
    assert.equal('token_id' in updated.jev, false,
      'the graph snapshot leaked the catalog-only token_id');

    await poll(async () => {
      const current = await api('GET', '/admin/jev');
      const row = current.services.find(item => item.id === 'qa-impact');
      return row && row.input_tokens === 2048 ? current : null;
    }, 'the catalog window to be saved');

    /* 详情页删除：409 + 展示引用图，不自动解除引用。 */
    await openService('qa-impact');
    expectHttpStatusError({ url: /\/admin\/jev\/qa-impact$/, status: /409/ });
    await page.locator('#jevDelete').click();
    await page.waitForSelector('#jevImpact[open]', { timeout: 20000 });
    const deleteRows = await page.evaluate(() => Array.from(
      document.querySelectorAll('#jevImpactList li')).map(row => row.textContent.trim()));
    assert.ok(deleteRows.some(text => text.includes('qa-jev-ref')),
      'the delete guard does not list the referencing graph: ' + deleteRows.join('|'));
    await page.locator('#jevImpactCancel').click();
    await page.waitForTimeout(100);
    resetExpectedHttpStatusErrors();
    const stillThere = await api('GET', '/admin/jev');
    assert.ok(stillThere.services.some(item => item.id === 'qa-impact'),
      'a referenced service disappeared after the guarded delete');
  } finally {
    const stored = await api('GET', '/admin/trees/qa-jev-ref');
    await api('DELETE', '/admin/trees/qa-jev-ref', {
      base_document_sha256: stored.tree.document_sha256,
    });
    await deleteServiceIfPresent('qa-impact');
  }
  await assertNoSecrets('the impact confirmation flow');
});

/* ── 5. 脏草稿：返回列表前确认，取消保留 ──────────────────────────────── */

async function clickWithDialog(locator, accept) {
  const dialogPromise = page.waitForEvent('dialog', { timeout: 15000 });
  const clickPromise = locator.click();
  const dialog = await dialogPromise;
  const message = dialog.message();
  await (accept ? dialog.accept() : dialog.dismiss());
  await clickPromise;
  return message;
}

test('JEV dirty draft asks before leaving and the cancel branch keeps it', async () => {
  await openService('default');
  const original = await page.locator('#jevStateTemplate').inputValue();
  await page.locator('#jevStateTemplate').fill(original + '\nQA 脏草稿');

  const message = await clickWithDialog(page.locator('#jevBack'), false);
  assert.match(message, /未保存|unsaved/i,
    'leaving with a dirty draft did not ask for confirmation: ' + message);
  await page.waitForTimeout(200);
  assert.match(page.url(), /jev-detail\.html\?id=default$/,
    'cancelling the confirmation still left the page');
  assert.ok((await page.locator('#jevStateTemplate').inputValue()).includes('QA 脏草稿'),
    'cancelling the confirmation discarded the draft');

  await clickWithDialog(page.locator('#jevBack'), true);
  await page.waitForURL(/jev\.html$/, { timeout: 20000 });
});

/* ── 6. 失败态：SystemOne 调用失败时显示本地化错误 ────────────────────── */

test('JEV failed probe renders the localized failure state', async () => {
  await openService('default');
  mockState.systemoneFailModels['d1-2b'] = 502;
  try {
    const callsBefore = mockState.systemoneCalls.length;
    expectHttpStatusError({ url: /\/admin\/jev\/test$/, status: /502/ });
    await page.locator('#jevTest').click();
    await page.waitForFunction(() =>
      document.getElementById('jevTestResult').dataset.state === 'fail',
      null, { timeout: 30000 });
    assert.ok(mockState.systemoneCalls.length > callsBefore,
      'the failing probe never reached /v1/systemone');
    const failed = await page.evaluate(async () => {
      const { tf } = await import('/console/i18n.js');
      const box = document.getElementById('jevTestResult');
      return {
        state: box.dataset.state,
        text: box.textContent.trim(),
        prefix: tf('jev.testFailed', { err: '' }),
        rawHidden: document.getElementById('jevTestRawDetails').hidden,
      };
    });
    assert.equal(failed.state, 'fail');
    assert.ok(failed.text.startsWith(failed.prefix),
      'the failure result is not the localized jev.testFailed copy: ' + failed.text);
    assert.equal(failed.rawHidden, true, 'a failed probe left the raw panel open');
  } finally {
    delete mockState.systemoneFailModels['d1-2b'];
    await page.waitForTimeout(100);
    resetExpectedHttpStatusErrors();
  }
});

/* ── 7. 异步边界：换 Key 作废在途的模型/试连请求 ──────────────────────── */

test('JEV changing the key discards in-flight model and probe results', async () => {
  const STALE_MODEL = 'stale-model-from-previous-key';
  const modelsRoute = '**/admin/token-factory/models*';
  /* 模型来源打桩：只让 #2 的响应慢 1.2s，并把它的模型名做成可辨认标记。 */
  await page.route(modelsRoute, async route => {
    const url = new URL(route.request().url());
    const tokenId = Number(url.searchParams.get('token_ids') || '0');
    const slow = tokenId === QA_JEV_TOKEN_ID;
    if (slow) await new Promise(resolve => setTimeout(resolve, 1200));
    const ids = slow ? [STALE_MODEL, 'd1-2B'] : ['d1-2b', 'jev-b-only'];
    return route.fulfill({
      status: 200,
      contentType: 'application/json',
      body: JSON.stringify({
        models: ids.map(id => ({ id, name: id, tokens: [tokenId] })),
        tokens: [{ id: tokenId, ok: true, auto: true }],
        failures: [],
      }),
    });
  });
  try {
    await openService('default');
    /* 选慢 Key #2 → 立刻改选快 Key #3：迟到的 #2 响应不能覆盖 #3 的模型列表。 */
    await pickToken(QA_JEV_TOKEN_ID);
    await pickToken(QA_SUB_TOKEN_ID);
    await page.waitForTimeout(1800);
    const afterSwitch = await page.evaluate(() => ({
      tokenId: document.getElementById('jevTokenButton').dataset.tokenId || '',
      options: Array.from(document.querySelectorAll('#jevModel option'))
        .map(option => option.value).filter(Boolean),
    }));
    assert.equal(afterSwitch.tokenId, String(QA_SUB_TOKEN_ID),
      'the form does not show the newly selected key');
    assert.equal(afterSwitch.options.includes(STALE_MODEL), false,
      'a late model response from the previous key leaked in: ' +
      afterSwitch.options.join(','));

    /* 试连在途时换 Key：旧结果作废，面板回到未测试。 */
    await page.locator('#jevModel').selectOption('d1-2b');
    mockState.systemoneDelayMs = 1200;
    await page.locator('#jevTest').click();
    await page.waitForFunction(() =>
      document.getElementById('jevTestResult').dataset.state === 'running',
      null, { timeout: 10000 });
    await pickToken(QA_JEV_TOKEN_ID);
    await page.waitForTimeout(200);
    assert.equal(await page.evaluate(() =>
      document.getElementById('jevTestResult').dataset.state), 'untested',
      'changing the key kept the previous probe state');
    await page.waitForTimeout(1800);
    const settled = await page.evaluate(() => ({
      state: document.getElementById('jevTestResult').dataset.state,
      text: document.getElementById('jevTestResult').textContent.trim(),
    }));
    assert.equal(settled.state, 'untested',
      'a late probe result landed after the key changed: ' + settled.text);
  } finally {
    mockState.systemoneDelayMs = 0;
    await page.unroute(modelsRoute);
  }
});

/* ── 8. 发布失败但存在旧快照：ready=true + stale=true 不能被当成成功 ──── */

test('JEV save reports an unpublished snapshot even when an old one is ready', async () => {
  await page.route('**/admin/jev/*', async route => {
    if (route.request().method() !== 'PUT') return route.continue();
    return route.fulfill({
      status: 200,
      contentType: 'application/json',
      body: JSON.stringify({
        revision: 'rev-unpublished',
        service: {
          id: 'default', token_id: 2, base_url: 'http://127.0.0.1:1', model: 'd1-2B',
          timeout_seconds: 10, state_template: '{request}',
          input_tokens: 1024, context_tokens: 4096,
        },
        affected_trees: [], updated_trees: [],
        /* 旧快照还在（ready=true），但本次发布失败（stale=true）——Core 的
           status.ready 只表示「存在已发布快照」，不代表这次成功。 */
        graph_status: { ready: true, stale: true, last_load_error: 'unknown_jev_service' },
        publish_error: { code: 'unknown_jev_service' },
      }),
    });
  });
  try {
    await openService('default');
    await page.locator('#jevSave').click();
    await page.waitForFunction(() =>
      document.getElementById('jevStatus').textContent.includes('未发布'),
      null, { timeout: 20000 });
    const text = (await page.locator('#jevStatus').textContent()).trim();
    const tone = await page.locator('#jevStatus').getAttribute('data-tone');
    assert.ok(text.includes('未发布') && text.includes('unknown_jev_service'),
      'the warning does not carry the publish failure reason: ' + text);
    assert.equal(tone, 'warn',
      'a stale-but-ready publish failure was not flagged as a warning');
  } finally {
    await page.unroute('**/admin/jev/*');
  }
});

/* ── 9. 新建保存后不跳转：publish_error 必须在当前页可见 ────────────── */

test('JEV create keeps the publish warning on the page instead of redirecting', async () => {
  const ID = 'qa-unpublished';
  await deleteServiceIfPresent(ID);
  /* 只改新建 POST 的响应：保留真实写入（后续 GET 能看到该服务），
     但把这次发布标成「旧快照还在、本次未发布」。 */
  const createRoute = '**/admin/jev';
  await page.route(createRoute, async route => {
    if (route.request().method() !== 'POST') return route.continue();
    const response = await route.fetch();
    const body = await response.json();
    body.graph_status = {
      ready: true, stale: true, last_load_error: 'unknown_jev_service',
    };
    body.publish_error = { code: 'unknown_jev_service' };
    return route.fulfill({ response, json: body });
  });
  try {
    await openNewService();
    await page.locator('#jevServiceId').fill(ID);
    await pickToken(QA_SUB_TOKEN_ID);
    await waitForModels();
    await page.locator('#jevModel').selectOption('d1-2B');
    await page.locator('#jevSave').click();

    await page.waitForFunction(() => {
      const status = document.getElementById('jevStatus');
      return status && status.textContent.includes('未发布');
    }, null, { timeout: 20000 });
    /* 与 PUT 路径不同：新建曾经 location.replace() 到详情页，发布告警被
       整个丢掉。现在必须留在本页切编辑态，URL 只做 replaceState。 */
    await waitForLoadedService(ID);
    const url = new URL(page.url());
    assert.equal(url.pathname.endsWith('/console/jev-detail.html'), true,
      'creating a service navigated away from the detail page: ' + page.url());
    assert.equal(url.searchParams.get('id'), ID);
    const text = (await page.locator('#jevStatus').textContent()).trim();
    const tone = await page.locator('#jevStatus').getAttribute('data-tone');
    assert.ok(text.includes('未发布') && text.includes('unknown_jev_service'),
      'the create warning does not carry the publish failure reason: ' + text);
    assert.equal(tone, 'warn',
      'an unpublished create was not flagged as a warning');
    assert.equal(await page.locator('#jevDelete').isDisabled(), false,
      'the created service did not switch the page into edit mode');
  } finally {
    await page.unroute(createRoute);
    await deleteServiceIfPresent(ID);
  }
});

await runIfMain(import.meta.url);
