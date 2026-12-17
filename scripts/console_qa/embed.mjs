/* RoutePilot 控制台 QA · 同源前缀嵌入（embed=1）
   ------------------------------------------------------------------
   本文件只注册用例，不启动服务：真实启动（core + peripheral）、mock、浏览器、
   管理面 API 与 teardown 全部由 ../console_qa.mjs 提供。用一个把 /routepilot
   前缀剥掉再转发到真实 router 的本地代理，验证主站同源 iframe 场景下的前缀解析、
   无顶栏与四项侧栏；随后回到独立部署形态，确认原顶栏不回归。

   入口：`node scripts/console_qa/embed.mjs`（单独执行）
         或由 scripts/console_qa.mjs 的 main() 动态 import（全量）。
   ------------------------------------------------------------------ */
import assert from 'node:assert/strict';
import http from 'node:http';
import { allowLocalOrigin, page, routerBase, runIfMain, test } from '../console_qa.mjs';

async function startPrefixProxy() {
  const server = http.createServer((req, res) => {
    const suffix = req.url.replace(/^\/routepilot/, '');
    const target = new URL(suffix, routerBase);
    const upstream = http.request(target, {
      method: req.method,
      headers: { ...req.headers, host: target.host },
    }, response => {
      res.writeHead(response.statusCode, response.headers);
      response.pipe(res);
    });
    upstream.on('error', error => {
      res.statusCode = 502;
      res.end(String(error));
    });
    req.pipe(upstream);
  });
  await new Promise(resolve => server.listen(0, '127.0.0.1', resolve));
  const address = server.address();
  return { server, base: `http://127.0.0.1:${address.port}` };
}

test('embedded console keeps four nav items and uses prefixed admin APIs', async () => {
  const requests = [];
  const onRequest = request => requests.push(request.url());
  page.on('request', onRequest);
  const proxy = await startPrefixProxy();
  allowLocalOrigin(proxy.base);
  try {
    const adminRequest = page.waitForRequest(request =>
      new URL(request.url()).pathname.startsWith('/routepilot/admin/')
    );
    await page.goto(proxy.base + '/routepilot/console/index.html?embed=1');
    await adminRequest;
    await page.waitForSelector('.side-nav');
    assert.equal(await page.locator('header.top').count(), 0);
    assert.equal(await page.locator('.side-item').count(), 4);
    const hrefs = await page.locator('.side-item').evaluateAll(items =>
      items.map(item => item.getAttribute('href'))
    );
    assert.deepEqual(hrefs, ['index.html', 'decisions.html', 'logs.html', 'jev.html']);
    await page.goto(proxy.base + '/routepilot/console/decisions.html?embed=1');
    await page.waitForSelector('.side-nav');
    assert.equal(await page.locator('.side-item.on').getAttribute('href'), 'decisions.html');
    assert.ok(requests.some(url => new URL(url).pathname.startsWith('/routepilot/admin/')));
    assert.equal(requests.filter(url => new URL(url).pathname.startsWith('/admin/')).length, 0);
  } finally {
    page.off('request', onRequest);
    proxy.server.closeAllConnections?.();
    await new Promise(resolve => proxy.server.close(resolve));
  }
});

test('embedded navigation keeps embed mode and never repaints the top bar', async () => {
  const proxy = await startPrefixProxy();
  allowLocalOrigin(proxy.base);
  try {
    await page.goto(proxy.base + '/routepilot/console/index.html?embed=1');
    await page.waitForSelector('.side-nav');
    assert.equal(await page.locator('header.top').count(), 0);

    /* 侧栏 href 仍是页面内相对名；点击时必须补上 embed=1，否则 iframe 里会
       丢掉嵌入模式并重新长出 RoutePilot 原顶栏。 */
    const decisions = page.locator('.side-item[href="decisions.html"]');
    assert.equal(await decisions.count(), 1);
    await Promise.all([
      page.waitForURL(url => url.pathname.endsWith('/routepilot/console/decisions.html')
        && url.searchParams.get('embed') === '1', { timeout: 15000 }),
      decisions.click(),
    ]);
    await page.waitForSelector('.side-nav');
    assert.equal(await page.locator('header.top').count(), 0,
      'navigating inside the embedded console repainted the standalone top bar');
    assert.equal(await page.evaluate(() => document.body.classList.contains('is-embedded')), true);

    /* 决策管理页再往画布跳（routing.html?tree=…）也必须保持 embed。 */
    await page.goto(proxy.base + '/routepilot/console/routing.html?embed=1');
    await page.waitForSelector('#cvStage [data-node-id]', { timeout: 20000 });
    assert.equal(await page.locator('header.top').count(), 0);
    assert.equal(await page.evaluate(() => document.body.classList.contains('is-embedded')), true);
  } finally {
    proxy.server.closeAllConnections?.();
    await new Promise(resolve => proxy.server.close(resolve));
  }
});

test('embedded new-group flow keeps embed mode into the canvas', async () => {
  /* decisions.js 用 window.location.href 跳画布（不是 <a> 点击）：embed 模式
     必须经 consoleHref 保持 ?embed=1，否则进画布后原顶栏重新出现。 */
  const proxy = await startPrefixProxy();
  allowLocalOrigin(proxy.base);
  try {
    await page.goto(proxy.base + '/routepilot/console/decisions.html?embed=1');
    await page.waitForSelector('#decisionsNew');
    await page.locator('#decisionsNew').click();
    await page.waitForSelector('#decisionsNewModal:not([hidden])');
    const name = 'QA embed 决策组 ' + Date.now().toString(36);
    await page.locator('#dnName').fill(name);
    await Promise.all([
      page.waitForURL(url => url.pathname.endsWith('/routepilot/console/routing.html')
        && url.searchParams.get('embed') === '1' && !!url.searchParams.get('tree'),
        { timeout: 20000 }),
      page.locator('#dnSave').click(),
    ]);
    await page.waitForSelector('#cvStage [data-node-id]', { timeout: 20000 });
    assert.equal(await page.locator('header.top').count(), 0,
      'the new-group navigation dropped embed mode and repainted the top bar');
    assert.equal(await page.evaluate(() => document.body.classList.contains('is-embedded')), true);
    /* 清理：停用并删除这个临时组（真实 API）。 */
    const treeId = new URL(page.url()).searchParams.get('tree');
    assert.ok(treeId, 'the embedded canvas URL has no tree id');
    const tree = await (await fetch(routerBase + '/admin/trees/' + encodeURIComponent(treeId))).json();
    if (tree && tree.tree) {
      const sha = tree.tree.document_sha256;
      await fetch(routerBase + '/admin/trees/' + encodeURIComponent(treeId), {
        method: 'DELETE', headers: { 'content-type': 'application/json' },
        body: JSON.stringify({ base_document_sha256: sha }),
      });
    }
  } finally {
    proxy.server.closeAllConnections?.();
    await new Promise(resolve => proxy.server.close(resolve));
  }
});

test('embedded JEV list keeps embed mode into detail, back and new', async () => {
  /* JEV 列表/详情/返回/新建都必须经 consoleHref 带上 ?embed=1：任何一处用
     原始相对地址，iframe 里都会退回独立部署并重新长出原顶栏。 */
  const proxy = await startPrefixProxy();
  allowLocalOrigin(proxy.base);
  const detailReady = () => page.waitForFunction(() => {
    const form = document.getElementById('jevForm');
    return form !== null && form.dataset.ready === '1';
  }, null, { timeout: 20000 });
  try {
    await page.goto(proxy.base + '/routepilot/console/jev.html?embed=1');
    await page.waitForSelector('#jevRows tr[data-jev-service-id="default"]',
      { timeout: 20000 });
    assert.equal(await page.locator('header.top').count(), 0);

    /* 列表 → 详情。 */
    await Promise.all([
      page.waitForURL(url => url.pathname.endsWith('/routepilot/console/jev-detail.html')
        && url.searchParams.get('id') === 'default'
        && url.searchParams.get('embed') === '1', { timeout: 20000 }),
      page.locator('#jevRows tr[data-jev-service-id="default"]').click(),
    ]);
    await detailReady();
    assert.equal(await page.locator('header.top').count(), 0,
      'entering the JEV detail page dropped embed mode');
    assert.equal(await page.evaluate(() => document.body.classList.contains('is-embedded')), true);

    /* 详情 → 返回列表。 */
    await Promise.all([
      page.waitForURL(url => url.pathname.endsWith('/routepilot/console/jev.html')
        && url.searchParams.get('embed') === '1', { timeout: 20000 }),
      page.locator('#jevBack').click(),
    ]);
    await page.waitForSelector('#jevRows');
    assert.equal(await page.locator('header.top').count(), 0,
      'returning from JEV detail dropped embed mode');
    assert.equal(await page.evaluate(() => document.body.classList.contains('is-embedded')), true);

    /* 列表 → 新建。 */
    await Promise.all([
      page.waitForURL(url => url.pathname.endsWith('/routepilot/console/jev-detail.html')
        && url.searchParams.get('id') === null
        && url.searchParams.get('embed') === '1', { timeout: 20000 }),
      page.locator('#jevNew').click(),
    ]);
    await detailReady();
    assert.equal(await page.locator('header.top').count(), 0,
      'creating a JEV service dropped embed mode');
    assert.equal(await page.evaluate(() => document.body.classList.contains('is-embedded')), true);
  } finally {
    proxy.server.closeAllConnections?.();
    await new Promise(resolve => proxy.server.close(resolve));
  }
});

test('standalone console keeps its original top bar', async () => {
  await page.goto(routerBase + '/console/index.html');
  await page.waitForSelector('header.top');
  assert.equal(await page.locator('.side-item').count(), 4);
});

runIfMain(import.meta.url);
