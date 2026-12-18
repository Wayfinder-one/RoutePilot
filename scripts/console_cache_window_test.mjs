// Standalone browser gate: real UI modules, fixture APIs, no Python signal handlers.
import test from 'node:test';
import assert from 'node:assert/strict';
import http from 'node:http';
import fs from 'node:fs/promises';
import { existsSync, readdirSync } from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import { chromium } from 'playwright-core';

const root = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..');

/* playwright-core resolves one pinned Chromium build, but a host may only have
   another build (or just the headless shell) installed. CHROME wins; otherwise
   scan the local Playwright cache and pass an explicit path to launch(), so the
   standard `npm run check:console` entry does not need machine-specific env. */
function chromiumExecutable() {
  if (process.env.CHROME) return process.env.CHROME;
  const caches = [
    path.join(os.homedir(), 'Library/Caches/ms-playwright'),
    path.join(os.homedir(), '.cache/ms-playwright')
  ];
  const candidates = [];
  for (const cache of caches) {
    if (!existsSync(cache)) continue;
    for (const entry of readdirSync(cache).sort()) {
      const base = path.join(cache, entry);
      if (entry.startsWith('chromium-')) {
        candidates.push(
          path.join(base, 'chrome-mac-arm64', 'Google Chrome for Testing.app', 'Contents', 'MacOS', 'Google Chrome for Testing'),
          path.join(base, 'chrome-mac-x64', 'Google Chrome for Testing.app', 'Contents', 'MacOS', 'Google Chrome for Testing'),
          path.join(base, 'chrome-mac', 'Google Chrome for Testing.app', 'Contents', 'MacOS', 'Google Chrome for Testing'),
          path.join(base, 'chrome-linux', 'chrome'),
          path.join(base, 'chrome-linux64', 'chrome'),
          path.join(base, 'chrome-win', 'chrome.exe'),
          path.join(base, 'chrome-win64', 'chrome.exe')
        );
      } else if (entry.startsWith('chromium_headless_shell-')) {
        candidates.push(
          path.join(base, 'chrome-headless-shell-mac-arm64', 'chrome-headless-shell'),
          path.join(base, 'chrome-headless-shell-mac-x64', 'chrome-headless-shell'),
          path.join(base, 'chrome-headless-shell-linux64', 'chrome-headless-shell'),
          path.join(base, 'chrome-headless-shell-win64', 'chrome-headless-shell.exe')
        );
      }
    }
  }
  return candidates.find(file => existsSync(file));
}

test('cache page follows snapshots, language, filters and refresh pagination', async () => {
  const server = http.createServer(async (req, res) => {
    const name = path.resolve(root, 'router', '.' + new URL(req.url, 'http://localhost').pathname);
    if (!name.startsWith(path.join(root, 'router') + path.sep)) { res.writeHead(403).end(); return; }
    try {
      const content = await fs.readFile(name);
      res.setHeader('Content-Type', name.endsWith('.js') ? 'text/javascript' : name.endsWith('.css') ? 'text/css' : 'text/html');
      res.end(content);
    } catch { res.writeHead(404).end(); }
  });
  await new Promise(resolve => server.listen(0, '127.0.0.1', resolve));
  let browser;
  try {
    const executablePath = chromiumExecutable();
    browser = await chromium.launch({headless: true, ...(executablePath ? {executablePath} : {})});
    const page = await browser.newPage();
    const errors = [];
    page.on('pageerror', e => errors.push(String(e)));
    /* 缓存口径已收进工具条末尾的小问号：正文在 data-tip（悬停展开），
       不再内联在页面上。 */
    const noteTip = () => page.locator('#windowNote').getAttribute('data-tip');
    let capacity = 100;
    let records = Array.from({length: 100}, (_, i) => ({id: 'log-' + i,
      ts: new Date().toISOString(), analysis_input: '日志正文 ' + i,
      model: 'fast', tree_id: 'main',
      outcome_state: 'completed', routing_ms: 12, trace: [], answers: {}, node_labels: {}}));
    let separateStatsCalls = 0;
    await page.route('**/admin/**', route => {
      const pathname = new URL(route.request().url()).pathname;
      if (pathname === '/admin/requests/stats') separateStatsCalls++;
      const body = pathname === '/admin/overview'
        ? {window: {ring_size: records.length, ring_limit: capacity, started_at: '2026-12-02'},
           total: records.length, summary: {}, hourly: [], models: [], providers: [], trees: []}
        : pathname === '/admin/requests/recent'
        ? {requests: records, window: {ring_size: records.length, ring_limit: capacity, started_at: '2026-12-02'}}
        : {trees: [], graph_status: {enabled_tree_ids: []}};
      return route.fulfill({status: 200, contentType: 'application/json', body: JSON.stringify(body)});
    });
    await page.goto(`http://127.0.0.1:${server.address().port}/console/logs.html`);
    await page.locator('.lg-item').first().waitFor();
    assert.equal(await page.locator('.lg-item').count(), 6);
    assert.match(await noteTip(), /100\/100/);
    assert.match(await noteTip(), /VictoriaLogs/);
    await page.evaluate(async () => (await import('/console/i18n.js')).setLang('en'));
    assert.match(await noteTip(), /restored little records/);
    await page.evaluate(async () => (await import('/console/i18n.js')).setLang('zh'));
    assert.match(await noteTip(), /精简历史/);
    await page.locator('#searchInput').fill('log-99');
    await page.locator('#applyBtn').click();
    assert.equal(await page.locator('.lg-item').count(), 1);
    /* 列表正文来自 schema 5 的 analysis_input，页面不再读取 record.text。
       夹具本身也只带 analysis_input：若夹具退回 request.text，标题会是空串。 */
    assert.equal(await page.locator('.lg-row').first().getAttribute('title'), '日志正文 99');
    assert.equal(records.some(record => 'text' in record), false,
      'a recent-list fixture still ships the retired record.text field');
    await page.locator('#resetBtn').click();
    await page.locator('#pager button[data-page="2"]').first().click();
    capacity = 50;
    records = records.slice(0, 1);
    await page.locator('#refresh').click();
    await page.waitForFunction(() => document.querySelectorAll('.lg-item').length === 1);
    assert.match(await noteTip(), /1\/50/);
    assert.equal(await page.locator('.lg-item').first().getAttribute('data-id'), 'log-0');
    assert.equal(separateStatsCalls, 0);
    await page.goto(`http://127.0.0.1:${server.address().port}/console/index.html`);
    await page.waitForFunction(() => document.querySelector('#ovKpiRequestsSub')?.textContent.includes('1/50'));
    assert.match(await page.locator('#ovKpiRequestsSub').innerText(), /1\/50/);
    let replayStatus = 404;
    await page.route('**/admin/requests/missing/replay', route => route.fulfill({
      status: replayStatus, contentType: 'application/json', body: JSON.stringify({detail: 'unavailable'})}));
    await page.goto(`http://127.0.0.1:${server.address().port}/console/routing.html?request=missing`);
    await page.waitForFunction(() => document.querySelector('#cvToast')?.textContent.includes('VictoriaLogs'));
    assert.match(await page.locator('#cvToast').innerText(), /缓存/);
    replayStatus = 503;
    await page.reload();
    await page.waitForFunction(() => document.querySelector('#cvToast')?.textContent.includes('503')
      || document.querySelector('#cvToast')?.textContent.includes('unavailable'));
    assert.doesNotMatch(await page.locator('#cvToast').innerText(), /VictoriaLogs/);
    /* 回放请求正文展示 schema 5 的 analysis_input（页面不读 request.text）。 */
    const example = JSON.parse(await fs.readFile(
      path.join(root, 'router/console/routing/example.json'), 'utf8'));
    const replayTree = {id: 'cached-tree', name: example.name, timezone: example.timezone,
      sticky: example.sticky, root: example.root, canvas: example.canvas,
      backends: example.backends, jev: example.jev, jev_window: example.jev_window,
      time_periods: example.time_periods};
    /* 回放正文同样只来自 schema 5 的 request.analysis_input（窗口后的文本）。 */
    const replayText = '开头背景…（已截断 2400 字）…结尾诉求';
    await page.route('**/admin/requests/cached/replay', route => route.fulfill({
      status: 200, contentType: 'application/json',
      body: JSON.stringify({request_id: 'cached', tree: replayTree, trace: [],
        request: {analysis_input: replayText}, decision: {}})}));
    await page.goto(`http://127.0.0.1:${server.address().port}/console/routing.html?request=cached`);
    await page.waitForFunction(text => document.querySelector('#cvTryInput')?.value === text, replayText);
    assert.equal(await page.locator('#cvTryInput').inputValue(), replayText);
    assert.deepEqual(errors, []);
  } finally {
    if (browser) await browser.close();
    await new Promise(resolve => server.close(resolve));
  }
});
