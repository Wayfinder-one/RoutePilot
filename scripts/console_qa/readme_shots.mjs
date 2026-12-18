/* RoutePilot README 截图重拍脚本
   ------------------------------------------------------------------
   用 QA 基座的完整 demo 环境（mock 上游 + token-factory mock + 真实内核/外围 +
   浏览器 + 示例图/目录）重拍 README 图片：

     assets/routepilot/{en,zh}/{overview,test,routing-canvas,try-run,logs,models,jev}.png

   入口：QA_ONLY=README node scripts/console_qa/readme_shots.mjs
   （QA_ONLY 只跑本用例，不跑基座自检；基座自检会发出额外的真实决策，所以 README
   资产用这条确定入口重拍：概览/日志截图固定为脚本自己发出的 6 条公开 /v1 决策。）
   注意：本文件不在 `npm run check:console` 的模块列表里，属于手动重拍 README 资产
   的工具；页面状态全部是真实渲染（不合成 payload），日志/概览的数据来自本脚本
   经公开 /v1 发出的真实决策请求。
   ------------------------------------------------------------------ */
import path from 'node:path';
import {
  ROOT,
  page,
  routerBase,
  api,
  waitForDecisionLogs,
  test,
  runIfMain,
  prepareTryCanvas,
  runTrySample,
  TRY_SAMPLES,
} from '../console_qa.mjs';

const OUT = path.join(ROOT, 'assets', 'routepilot');
const VIEWPORT = { width: 1440, height: 1000 };
const LANGS = ['zh', 'en'];
/* s1 电网抢修 / s2 翻译 / s3 工单模板 / s4 低置信度追问：全部成功路径，覆盖不同
   路由路径与目标模型，让日志页与概览页有真实可读的分布（s5 会触发 JEV 超时回退，
   不放进 README 截图）。 */
const PROMPT_INDEXES = [0, 1, 2, 3, 0, 2];

async function save(lang, name) {
  const target = path.join(OUT, lang, name);
  await page.screenshot({ path: target });
  console.log('[readme-shots] →', path.join('assets/routepilot', lang, name));
}

async function setLanguage(lang) {
  /* 同源 storage 只有在真实页面上下文里才可写（about:blank 不行）。 */
  if (!page.url().startsWith(routerBase)) {
    await page.goto(routerBase + '/console/index.html');
  }
  await page.evaluate(value => localStorage.setItem('router_lang', value), lang);
}

test('README screenshot retake (assets/routepilot/{zh,en})', async () => {
  await page.setViewportSize(VIEWPORT);

  /* 真实决策事件：日志页与概览页的数据来源（公开 /v1 走完整决策链 + JEV mock）。 */
  const prompts = PROMPT_INDEXES.map(index => TRY_SAMPLES[index].text);
  for (const text of prompts) {
    await api('POST', '/v1/chat/completions', {
      model: 'ignored',
      messages: [{ role: 'user', content: text }],
      stream: false,
    });
  }
  await waitForDecisionLogs(requests => requests.length >= prompts.length, 20000);

  for (const lang of LANGS) {
    await setLanguage(lang);
    await page.setViewportSize(VIEWPORT);

    /* 1) 路由概览（首页仪表盘）。 */
    await page.goto(routerBase + '/console/index.html');
    await page.waitForSelector('body[data-ov-ready="1"]', { timeout: 15000 });
    await page.waitForSelector('#ovGroups .ov-group-row', { timeout: 15000 });
    await page.waitForTimeout(350);
    await save(lang, 'overview.png');

    /* 2) 决策画布（示例图 power-priority，真实内核目录）：收起节点库后 fit，
       让整张示例图成为主视觉（默认展开的节点库会把画布挤到 42%）。 */
    await prepareTryCanvas();
    if (!(await page.locator('#cvPalette').evaluate(el => el.classList.contains('is-collapsed')))) {
      await page.locator('#cvPalToggle').click();
    }
    await page.locator('#cvZoom [data-act="zoom-fit"]').click();
    await page.waitForTimeout(500);
    await save(lang, 'routing-canvas.png');

    /* 3) 检查路由回放：点样例芯片跑一次真实 /admin/try，等回放高亮/结论渲染完；
       回放时节点库与检查器自动收起，画布 fit 到 55% —— 再放大一档到约 66%，
       让高亮路径与结论条更清晰，同时不裁掉整张图。 */
    await runTrySample(0);
    await page.locator('#cvZoom [data-act="zoom-in"]').click();
    await page.waitForTimeout(650);
    await save(lang, 'try-run.png');

    /* 4) 计算日志：6 条真实决策的折叠列表。 */
    await page.goto(routerBase + '/console/logs.html');
    await page.waitForSelector('.lg-row', { timeout: 15000 });
    await page.waitForTimeout(450);
    await save(lang, 'logs.png');

    /* 5) 模型页：SQLite 模型目录 + Provider 卡片。 */
    await page.goto(routerBase + '/console/models.html');
    await page.waitForSelector('#modelTable tr[data-mrow]', { timeout: 15000 });
    await page.waitForTimeout(450);
    await save(lang, 'models.png');

    /* 6) 决策服务页：内核托管 JEV 目录（只读投影）。 */
    await page.goto(routerBase + '/console/jev.html');
    await page.waitForSelector('#jevRows tr[data-jev-service-id]', { timeout: 15000 });
    await page.waitForTimeout(450);
    await save(lang, 'jev.png');
  }

  /* 7) 模型测试对话（test.html）：放在所有页面截图之后 —— test 对话本身也会产生
     真实决策事件，先拍完概览/日志（确定的 6 条）再拍它，保证两种语言的概览/日志
     截图看到的是同一份 6 条窗口。Auto 智能路由 + 两轮真实 SSE 流式回复（mock 上游
     默认「固定回复」；提示词避开流错误/延迟等 QA 触发词）。 */
  for (const lang of LANGS) {
    await setLanguage(lang);
    await page.setViewportSize(VIEWPORT);
    await page.goto(routerBase + '/console/test.html');
    await page.waitForFunction(() => {
      const el = document.getElementById('testStatus');
      return !!el && /Smart routing|智能路由/.test(el.textContent || '');
    }, null, { timeout: 15000 });
    const send = async text => {
      await page.locator('#testInput').fill(text);
      await page.waitForFunction(
        () => !document.getElementById('testSend').disabled, null, { timeout: 5000 });
      await page.locator('#testSend').click();
    };
    await send('你好，请走智能路由');
    await page.waitForFunction(() => Array.from(
      document.querySelectorAll('.tc-message.assistant .tc-bubble'))
      .some(b => b.textContent.includes('固定回复')), null, { timeout: 20000 });
    await send('把这段话翻译成英文：设备巡检完成。');
    await page.waitForFunction(() => {
      const bubbles = Array.from(
        document.querySelectorAll('.tc-message.assistant .tc-bubble'))
        .filter(b => b.textContent.includes('固定回复'));
      return bubbles.length >= 2;
    }, null, { timeout: 20000 });
    await page.waitForTimeout(450);
    await save(lang, 'test.png');
  }
});

await runIfMain(import.meta.url);
