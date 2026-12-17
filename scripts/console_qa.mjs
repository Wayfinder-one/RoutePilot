/* RoutePilot 控制台 QA 基座（登录必需 / 双服务版）
   ------------------------------------------------------------------
   本文件只保留：服务启动（Node mock + `python -m router core/peripheral` 子进程）、
   浏览器、管理面 API、用例注册器/执行器、共享断言助手与 teardown。页面用例分别位于
   scripts/console_qa/{canvas,inspector,tryrun,logs,jev,models,testchat,overview,
   decisions,embed}.mjs，各模块只调用本文件的 test(name, fn) 注册用例，不复制启动
   逻辑、不持有页面状态。

   鉴权契约（9a 控制台界面）：只有 /admin/login 公开，其余 /admin/* 一律要求
   Bearer 会话。基座在 bootstrap 前经 POST /admin/login 登录一次（qaToken，api()
   的每个 /admin/* 调用都携带），并把同一 token 种进浏览器 localStorage
   （sr_admin_token）；首条鉴权基座用例验证匿名 bounce / 失效 token fail-closed，
   并完成一次真实 UI 登录。外围 SQLite（用户/会话 + 开源执行目录）隔离在临时目录
   （ROUTER_DB），仓库自带 router.db 必须保持原样。

   双服务契约：图 / 托管 JEV 目录 / 决策事件属于内核（core.json + jev-services.json）；
   外围投影只读端点，并保留开源 SQLite 执行目录（providers / models / time_periods，
   公开 /v1 与固定模型测试对话的执行目录）。

   console_qa.mjs 顶部保留的基座自检：健康检查 / 原生 ESM / 单模块入口 /
   登录必需 bounce + 真实 UI 登录 / 账号页面可达 / mock wire shape / mock 故障注入 /
   mock 上游 OpenAI 格式 / bootstrap 目录与初始图 / 真实 /admin/try，不属于任何页面模块。

   Usage: node scripts/console_qa.mjs            # 全量（= npm run check:console）
          QA_ONLY=<regex> node scripts/console_qa.mjs
          node scripts/console_qa/canvas.mjs      # 只跑单个页面模块
   Exports: 具名导出以文件下方 export 声明为准（test / runChecks / runIfMain / api /
            page / mockBase / routerBase / screenshot / BASELINE / FIXTURE 等）。
   ------------------------------------------------------------------ */
import fs from 'node:fs';
import fsp from 'node:fs/promises';
import os from 'node:os';
import path from 'node:path';
import net from 'node:net';
import http from 'node:http';
import assert from 'node:assert/strict';
import { spawn } from 'node:child_process';
import { fileURLToPath } from 'node:url';
import { chromium } from 'playwright-core';

/* 控制台源码是原生 ES module：Node 侧可直接导入纯模块常量，
   页面内则用动态 import() 读取同一份模块实例（不暴露 window 全局）。 */
import { HISTORY_LIMIT } from '../router/console/routing/draft.js';
import { MIN_K } from '../router/console/routing/canvas.js';

export { HISTORY_LIMIT, MIN_K };

export const ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..');
const EXAMPLE_PATH = path.join(ROOT, 'router/console/routing/example.json');
const SCENARIO_PATH = path.join(ROOT, 'tests/fixtures/graph_scenarios.json');
const SHOT_DIR = path.join(ROOT, 'docs/od-design/routing-canvas-2026-11-02/implementation-qa');
export const TREE_ID = 'power-priority';
export const JEV_MODEL = 'd1-2B';
export const S1_TEXT = '10kV 线路跳闸，请安排抢修工单并做故障定位。';
export const S1_NOW = '2026-11-02T12:00:00+08:00';
const API_TIMEOUT_MS = 15000;
/* Screenshot writes are opt-in: a plain `npm run check:console` must not dirty
   the committed evidence PNGs. Regenerate with QA_SCREENSHOTS=1. */
export const WRITE_SHOTS = process.env.QA_SCREENSHOTS === '1';

/* 共享示例图是节点/边数、start 坐标、兜底目标的唯一来源，
   避免 QA 里散落 20 / 20,150 / standard-target 这类字面量。 */
export const EXAMPLE = JSON.parse(fs.readFileSync(EXAMPLE_PATH, 'utf8'));
export const EXAMPLE_ROOT = EXAMPLE.root;
export const EXAMPLE_NODES = EXAMPLE_ROOT.nodes.length;
export const EXAMPLE_EDGES = EXAMPLE_ROOT.edges.length;
export const EXAMPLE_START = EXAMPLE.canvas.start;
export const EXAMPLE_TARGETS = { fallback: EXAMPLE_ROOT.error_fallback };
/* 示例图只有 root；envelope 元数据是 QA 基座约定，集中一处供 bootstrap / 基线 / 断言复用。 */
export const BASELINE = {
  name: '电力优先决策组',
  timezone: 'Asia/Shanghai',
  sticky: { enabled: true, ttl_seconds: 1800 }
};

/* ── 用例注册器 ─────────────────────────────────────────────────────── */

const checks = [];

export function test(name, fn) {
  checks.push({ name, fn });
}

export async function runChecks() {
  const failures = [];
  /* QA_ONLY 只用于本地定位单条用例；标准命令不设置它，仍跑完整矩阵。 */
  const filter = process.env.QA_ONLY ? new RegExp(process.env.QA_ONLY) : null;
  let ran = 0;
  console.log(WRITE_SHOTS
    ? 'screenshots: enabled (QA_SCREENSHOTS=1)'
    : 'screenshots: skipped (set QA_SCREENSHOTS=1)');
  for (const check of checks) {
    if (filter && !filter.test(check.name)) continue;
    ran += 1;
    try {
      await check.fn();
      console.log(`PASS ${check.name}`);
} catch (error) {
      failures.push(`${check.name}: ${error.stack || error}`);
}
}
  /* 跑 0 条绝不能算通过：QA_ONLY 拼错或注册器为空时，过去会打印
     ALL PASS (0) 并以 0 退出，看起来像绿灯。这里显式计为失败。 */
  if (ran === 0) {
    failures.push(filter
      ? `QA_ONLY=${JSON.stringify(process.env.QA_ONLY)} matched 0 of ${checks.length} registered cases`
      : `0 cases ran (registry holds ${checks.length})`);
  }
  try {
    assertRepoDbUnchanged();
  } catch (error) {
    failures.push(String(error && error.message ? error.message : error));
  }
  if (pageErrors.length) {
    failures.push('browser pageerror/console error:\n' + pageErrors.join('\n'));
}
  if (externalRequests.length) {
    failures.push('external requests:\n' + externalRequests.join('\n'));
}
  if (failures.length) throw new Error(failures.join('\n\n'));
  console.log(`ALL PASS (${ran})`);
}

/* ── 运行期状态（导出给用例使用） ───────────────────────────────────── */

export let page = null;
export let mockBase = '';
export let routerBase = '';

/* ── QA 会话（登录必需的界面）─────────────────────────────────────────
   外围在回环绑定上种子内置的首次部署管理员（router/config.py 的
   DEFAULT_ADMIN_EMAIL / DEFAULT_ADMIN_PASSWORD）。基座在 bootstrap 前登录一次：
   api() 的每个 /admin/* 调用都带 Bearer token；浏览器会话由 seedBrowserSession()
   种入同一个 token（login.js / api.js 使用 sr_admin_token 这个键）。 */
export const QA_ADMIN_EMAIL = 'admin@test.com';
export const QA_ADMIN_PASSWORD = '1qaz@WSX';
export let qaToken = '';

export async function qaLogin(email = QA_ADMIN_EMAIL, password = QA_ADMIN_PASSWORD) {
  const response = await fetch(routerBase + '/admin/login', {
    method: 'POST',
    headers: { 'content-type': 'application/json' },
    body: JSON.stringify({ email, password }),
  });
  const text = await response.text();
  if (!response.ok) {
    throw new Error(`POST /admin/login → HTTP ${response.status}: ${text}`);
  }
  const body = text ? JSON.parse(text) : {};
  if (!body.token) throw new Error('POST /admin/login did not return a session token');
  return body.token;
}

let browser = null;
let routerChild = null;
let kernelChild = null;
let mockServer = null;
let routerPort = 0;
let internalPort = 0;
let kernelPort = 0;
export let tempDir = '';
let routerLog = '';
let kernelLog = '';
let repoDbFingerprint = null;

const pageErrors = [];
const externalRequests = [];
/* 故意制造的 4xx 会让 Chromium 打印 "Failed to load resource" console error。
   用例必须同时声明精确的请求 URL 与状态码；监听器只吞掉完全匹配的那一条，
   其他 4xx（哪怕同一次点击里的）仍然记为 console error。 */
export const expectedHttpStatusErrors = [];
export function expectHttpStatusError(matcher) {
  expectedHttpStatusErrors.push(matcher);
}
export function resetExpectedHttpStatusErrors() {
  expectedHttpStatusErrors.length = 0;
}
export const mockState = {
  systemoneCalls: [],
  chatCalls: [],
  scenarioCalls: {},
  /* token-factory 管理面：取 Key 的调用（只记 token_id，绝不记 Key 明文）。 */
  tokenKeyCalls: [],
  /* 指定模型名 → HTTP 状态：用于「SystemOne 调用失败」的失败态用例。 */
  systemoneFailModels: {},
  /* 非空时 ``/v1/models`` 返回该状态码：用于「模型来源不可用」的降级用例。 */
  modelsFailStatus: null,
  /* ``/v1/systemone`` 的人工延迟（毫秒）：用于「试连在途时切换服务」的竞态用例。 */
  systemoneDelayMs: 0,
  /* 按节点 id 指定 P(yes)：实验 Agent 节点（question_type=agent）在 wire 上仍是
     noul 问题，而 fixture 只覆盖示例图的节点 id（缺省 0.5 → 平票取否）。用例用
     这张表跑通「是 / 否」两条直出路径；未列出的节点答案完全不变。 */
  noulOverrides: {},
};

export async function screenshot(name) {
  if (!WRITE_SHOTS) return;
  await fsp.mkdir(SHOT_DIR, { recursive: true });
  await page.screenshot({ path: path.join(SHOT_DIR, name) });
}

/* 仓库里的 router.db 必须与运行前完全一致：QA 只能写临时库（ROUTER_DB 指向
   tempDir）。指纹在 runRegisteredCases 启动任何服务之前捕获。 */
function repoDbSignature() {
  const repoDb = path.join(ROOT, 'router.db');
  if (!fs.existsSync(repoDb)) return null;
  const stat = fs.statSync(repoDb);
  return stat.size + ':' + stat.mtimeMs;
}

export function assertRepoDbUnchanged() {
  assert.equal(repoDbSignature(), repoDbFingerprint,
    'the QA run modified the repository router.db (expected the temp database only)');
}

/* ── 通用工具 ───────────────────────────────────────────────────────── */

function freePort() {
  return new Promise((resolve, reject) => {
    const server = net.createServer();
    server.unref();
    server.on('error', reject);
    server.listen(0, '127.0.0.1', () => {
      const port = server.address().port;
      server.close(() => resolve(port));
});
});
}

function readJsonBody(request) {
  return new Promise((resolve, reject) => {
    const chunks = [];
    let size = 0;
    request.on('data', chunk => {
      size += chunk.length;
      if (size > 5 * 1024 * 1024) {
        reject(new Error('mock request body too large'));
        request.destroy();
        return;
}
      chunks.push(chunk);
});
    request.on('end', () => {
      try {
        const text = Buffer.concat(chunks).toString('utf8');
        resolve(text ? JSON.parse(text) : {});
} catch (error) {
        reject(error);
}
});
    request.on('error', reject);
});
}

function sleep(ms) {
  return new Promise(resolve => setTimeout(resolve, ms));
}

function sendJson(response, status, body) {
  response.statusCode = status;
  response.setHeader('content-type', 'application/json; charset=utf-8');
  response.end(JSON.stringify(body));
}

/* ── mock：/v1/systemone + /v1/chat/completions ─────────────────────── */

function loadScenarioFixture() {
  const fixture = JSON.parse(fs.readFileSync(SCENARIO_PATH, 'utf8'));
  const optionKeys = {};
  (EXAMPLE_ROOT.nodes || []).forEach(node => {
    if (node.type === 'question' && node.question_type === 'choice') {
      optionKeys[node.id] = (node.options || []).map(option => option.key);
}
});
  return { periods: fixture.periods || [], scenarios: fixture.scenarios || [], optionKeys };
}

export const FIXTURE = loadScenarioFixture();

function pickScenario(state) {
  const matched = FIXTURE.scenarios.find(scenario => state.indexOf(scenario.text) >= 0);
  return matched || { id: 'manual', text: '', answers: {}, fail: null };
}

function normalizeProbabilities(values) {
  const total = values.reduce((sum, value) => sum + value, 0);
  if (!(total > 0)) return values.map(() => 1 / values.length);
  return values.map(value => value / total);
}

function choiceAnswer(nodeId, question, fixture) {
  const labels = Object.keys(question.criteria || {});
  const keys = FIXTURE.optionKeys[nodeId];
  const probsByKey = (fixture && fixture.probs) || {};
  let values = labels.map((label, index) => {
    const key = Array.isArray(keys) && keys.length === labels.length ? keys[index] : null;
    const value = key && typeof probsByKey[key] === 'number' ? probsByKey[key] : null;
    return value;
});
  if (values.every(value => value === null)) values = labels.map(() => 1 / Math.max(1, labels.length));
  values = normalizeProbabilities(values.map(value => (value === null ? 0 : Math.max(0, value))));
  let best = 0;
  values.forEach((value, index) => { if (value > values[best]) best = index; });
  const probabilities = {};
  labels.forEach((label, index) => { probabilities[label] = values[index]; });
  return {
    type: 'choice',
    choice: labels[best],
    probabilities,
    confidence: values[best]
};
}

function noulAnswer(fixture, nodeId) {
  const override = mockState.noulOverrides[nodeId];
  const yes = typeof override === 'number'
    ? override
    : (fixture && typeof fixture.yes === 'number' ? fixture.yes : 0.5);
  return { type: 'noul', noul: yes };
}

function scoreAnswer(question, fixture) {
  const criteria = Array.isArray(question.criteria) ? question.criteria : [];
  const legend = {};
  const probabilities = {};
  let selected = 0;
  if (criteria.length) {
    criteria.forEach((level, index) => { legend[String(index)] = level; });
    if (fixture && typeof fixture.value === 'number') {
      let bestDistance = Infinity;
      criteria.forEach((level, index) => {
        const distance = Math.abs(level - fixture.value);
        if (distance < bestDistance) {
          bestDistance = distance;
          selected = index;
}
});
} else if (criteria.length > 1) {
      selected = 1;
}
    criteria.forEach((level, index) => {
      probabilities[String(index)] = index === selected ? 0.82 : 0.18 / Math.max(1, criteria.length - 1);
});
}
  return {
    type: 'score',
    score: selected,
    legend,
    probabilities,
    confidence: 0.82
};
}

function answerFor(nodeId, question, scenario) {
  const type = question && question.type;
  const fixture = (scenario.answers || {})[nodeId] || null;
  if (type === 'choice') return choiceAnswer(nodeId, question, fixture);
  if (type === 'noul') return noulAnswer(fixture, nodeId);
  if (type === 'score') return scoreAnswer(question, fixture);
  throw new Error(`mock does not support question type ${type} (${nodeId})`);
}

/* ── Task 7 · 测试对话（/v1/chat/completions）的确定性 mock 触发词 ──────
   默认路径仍然是「固定回复」，只有最后一条 user 文本命中触发词时才切换：
   * 返回多模态 → 先一个文本 delta，再一个带内容 part（视频/文件/未知）+
     消息级 delta.images / delta.audio 的 delta，最后 stop + [DONE]（修订版
     Task 8：图片/音频移到 content 之外）；
   * 延迟流 → 立刻发「第一段」，1500ms 后发「第二段」+ stop + [DONE]；浏览器
     中止时上游连接会被 router 掐断，所有补写都带 writableEnded/destroyed 守卫
     并吞掉 EPIPE，绝不因为 QA 的 Stop/New Chat 而崩溃。
   * 截断流 → 只发一段文本就 EOF（没有 finish_reason、没有 [DONE]）。
   * 流错误 → SSE 错误负载 {"error":{"message":…}}：parser 抛错走 catch，
     页面必须内联展示且绝不落成完成态（修订计划 Task 7）。
   浏览器 QA 不加载外网媒体：Chromium 会真的为 <video src="https://…"> 发起请求
   （实测），而 QA 的外部请求守卫是硬失败；视频用 data: URL，与 renderer 用例
   「只挂 data: 媒体源」的约定一致（http(s) 白名单由 renderer 用例覆盖）。 */
const QA_PIXEL = 'iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII=';
/* 修订版（计划 Task 8）：返回多模态 的图片/音频改为消息级 delta.images /
   delta.audio 投递（content 之外），content 只留视频/文件/未知 part ——
   浏览器用例据此断言「消息级媒体照常渲染，但绝不进下一轮历史」。 */
const QA_CONTENT_PARTS = [
  { type: 'video_url', video_url: { url: 'data:video/mp4;base64,AAAA' } },
  { type: 'file', file: { filename: 'result.bin', file_data: 'data:application/octet-stream;base64,AA==' } },
  { type: 'custom', value: { source: 'qa' } },
];
const QA_DELTA_IMAGES = [
  { type: 'image_url', image_url: { url: `data:image/png;base64,${QA_PIXEL}` } },
];
const QA_DELTA_AUDIO = { data: 'AA==', format: 'wav' };
const QA_DELAYED_STREAM_MS = 1500;

/* 与 router 的 _last_user_text 保持一致：字符串 content 或 part 数组里的 text。 */
function lastUserText(messages) {
  if (!Array.isArray(messages)) return '';
  for (let index = messages.length - 1; index >= 0; index -= 1) {
    const message = messages[index];
    if (!message || message.role !== 'user') continue;
    const content = message.content;
    if (typeof content === 'string') return content;
    if (Array.isArray(content)) {
      return content.map(part => (part && typeof part.text === 'string' ? part.text : '')).join(' ');
    }
  }
  return '';
}

function startMock() {
  return new Promise((resolve, reject) => {
    const server = http.createServer(async (request, response) => {
      try {
        const url = new URL(request.url || '/', 'http://127.0.0.1');
        if (request.method === 'GET' && url.pathname === '/api/v1/api-gateway/token/') {
          /* token-factory 令牌目录：root #2（子 KEY #3）+ root #5。
             total 只数顶层：GET /admin/token-factory/tokens 的翻页契约与真实
             上游一致（子 KEY 只是顶层行的内嵌数据）。 */
          const rows = qaTokenRows();
          sendJson(response, 200, { success: true, data: {
            page: 1, page_size: 100, total: rows.length, items: rows,
          } });
          return;
        }
        if (request.method === 'POST' &&
            /^\/api\/v1\/api-gateway\/token\/\d+\/key$/.test(url.pathname)) {
          const tokenId = Number(url.pathname.split('/')[5]);
          if (!Number.isInteger(tokenId) || tokenId <= 0) {
            sendJson(response, 404, { message: 'not found' });
            return;
          }
          mockState.tokenKeyCalls.push({ token_id: tokenId });
          sendJson(response, 200, { success: true, data: { key: QA_TOKEN_KEY(tokenId) } });
          return;
        }
        if (request.method === 'GET' && url.pathname === '/v1/models') {
          if (mockState.modelsFailStatus) {
            sendJson(response, mockState.modelsFailStatus, { message: 'mock models failure' });
            return;
          }
          /* 按 Bearer 区分令牌：QA Key 形如 qa-jev-key-<id>。root 令牌同时
             声明 auto 与目标模型（openai），JEV 服务只声明 SystemOne 模型。 */
          const auth = String(request.headers.authorization || '');
          const match = /qa-jev-key-(\d+)$/.exec(auth);
          const tokenId = match ? Number(match[1]) : 0;
          sendJson(response, 200, {
            object: 'list', data: qaModelsForToken(tokenId) });
          return;
        }
        if (request.method === 'POST' && url.pathname === '/v1/systemone') {
          if (mockState.systemoneDelayMs) await sleep(mockState.systemoneDelayMs);
          const body = await readJsonBody(request);
          const state = typeof body.state === 'string' ? body.state : '';
          const scenario = pickScenario(state);
          const questionKeys = Object.keys(body.questions || {});
          /* 一次真实 JEV 调用：Authorization（只验证用的是哪个 Key）、模型、
             state 与问题键。Key 明文由 mock 自己生成，页面/目录永不出现。 */
          mockState.systemoneCalls.push({
            authorization: request.headers.authorization || '',
            model: body.model || '',
            state,
            keys: questionKeys,
            scenario: scenario.id,
          });
          const failure = mockState.systemoneFailModels[body.model];
          if (failure) {
            sendJson(response, failure, { detail: 'mock systemone failure' });
            return;
          }
          mockState.scenarioCalls[scenario.id] = (mockState.scenarioCalls[scenario.id] || 0) + 1;

          /* s5「决策服务超时」：第 1 波整波失败（504）；后续波（例如只问 clarify）
             不在场景 answers 里，仍可正常应答，便于验证「整波作废」后的兜底路径。 */
          const firstWave = scenario.fail && questionKeys.length > 0 &&
            questionKeys.every(key => Object.prototype.hasOwnProperty.call(scenario.answers || {}, key));
          if (firstWave) {
            sendJson(response, 504, {
              detail: 'mock decision timeout',
              scenario: scenario.id,
              message: scenario.fail.message || ''
});
            return;
}
          const answers = {};
          questionKeys.forEach(nodeId => {
            answers[nodeId] = answerFor(nodeId, body.questions[nodeId], scenario);
});
          sendJson(response, 200, {
            model: body.model || JEV_MODEL,
            answers,
            usage: { input_tokens: 172, output_tokens: 0 }
});
          return;
}
        if (request.method === 'POST' && url.pathname === '/v1/chat/completions') {
          const body = await readJsonBody(request);
          mockState.chatCalls.push(body);
          const model = body.model || 'mock-upstream';
          const created = Math.floor(Date.now() / 1000);
          if (body.stream) {
            response.writeHead(200, {
              'content-type': 'text/event-stream; charset=utf-8',
              'cache-control': 'no-cache',
              connection: 'keep-alive'
});
            /* 客户端中止后 socket 写失败不能冒泡成未捕获异常。 */
            response.on('error', () => {});
            const chunk = (delta, finishReason = null) => 'data: ' + JSON.stringify({
              id: 'chatcmpl-qa', object: 'chat.completion.chunk', created, model,
              choices: [{ index: 0, delta, finish_reason: finishReason }],
}) + '\n\n';
            const trigger = lastUserText(body.messages);
            if (trigger.includes('返回多模态')) {
              /* 文本 delta → 内容 part（视频/文件/未知）+ 消息级 images/audio
                 → stop + [DONE]；图片与音频在 content 之外。 */
              response.write(chunk({ role: 'assistant', content: '多模态回复：' }));
              response.write(chunk({
                content: QA_CONTENT_PARTS,
                images: QA_DELTA_IMAGES,
                audio: QA_DELTA_AUDIO,
              }));
              response.write(chunk({}, 'stop'));
              response.write('data: [DONE]\n\n');
              response.end();
              return;
}
            if (trigger.includes('延迟流')) {
              response.write(chunk({ role: 'assistant', content: '第一段' }));
              const timer = setTimeout(() => {
                if (response.writableEnded || response.destroyed) return;
                try {
                  response.write(chunk({ content: '第二段' }));
                  response.write(chunk({}, 'stop'));
                  response.write('data: [DONE]\n\n');
                  response.end();
} catch (error) {
                  /* EPIPE / 已中止：浏览器已经停止读取，补写失败无需处理。 */
}
}, QA_DELAYED_STREAM_MS);
              response.on('close', () => clearTimeout(timer));
              return;
}
            if (trigger.includes('截断流')) {
              /* 只写一段文本就 EOF：没有 finish_reason、没有 [DONE]，模拟上游提前断流。 */
              response.write(chunk({ role: 'assistant', content: '截断回复' }));
              response.end();
              return;
}
            if (trigger.includes('流错误')) {
              /* SSE 错误负载：前端 parser 对带 error 的 payload 抛错并把
                 .payload 挂上；页面必须内联展示且绝不落成完成态。 */
              response.write('data: ' + JSON.stringify({ error: { message: 'mock stream failure' } }) + '\n\n');
              response.end();
              return;
}
            /* 默认行为保持原样：固定回复。 */
            response.write('data: ' + JSON.stringify({
              id: 'chatcmpl-qa', object: 'chat.completion.chunk', created, model,
              choices: [{ index: 0, delta: { role: 'assistant', content: '固定回复' }, finish_reason: null }]
}) + '\n\n');
            response.write('data: ' + JSON.stringify({
              id: 'chatcmpl-qa', object: 'chat.completion.chunk', created, model,
              choices: [{ index: 0, delta: {}, finish_reason: 'stop' }]
}) + '\n\n');
            response.write('data: [DONE]\n\n');
            response.end();
            return;
}
          sendJson(response, 200, {
            id: 'chatcmpl-qa',
            object: 'chat.completion',
            created,
            model,
            choices: [{
              index: 0,
              message: { role: 'assistant', content: '这是 console QA 的固定模型回复。' },
              finish_reason: 'stop'
}],
            usage: { prompt_tokens: 12, completion_tokens: 8, total_tokens: 20 }
});
          return;
}
        /* /v1/models 的模拟在上面的 token 分支：按 Bearer 令牌返回模型列表。
           开源模型页的渠道发现（POST /admin/fetch-models → provider /v1/models，
           QA 里 provider local 无 Key → 空列表）与 token-factory 目录都会打到它。
           其余未模拟路径仍然 404。 */
        if (request.method === 'GET' && (url.pathname === '/healthz' || url.pathname === '/')) {
          sendJson(response, 200, { ok: true, mock: true });
          return;
}
        sendJson(response, 404, { error: 'not found' });
} catch (error) {
        sendJson(response, 500, { error: String(error && error.message ? error.message : error) });
}
});
    server.on('error', reject);
    server.listen(0, '127.0.0.1', () => {
      mockBase = `http://127.0.0.1:${server.address().port}`;
      resolve(server);
});
});
}

/* ── router 子进程 ──────────────────────────────────────────────────── */

function pythonExecutable() {
  const venv = path.join(ROOT, '.venv/bin/python');
  return fs.existsSync(venv) ? venv : 'python3';
}

function capture(child) {
  const append = chunk => { routerLog = (routerLog + chunk.toString()).slice(-20000); };
  if (child.stdout) child.stdout.on('data', append);
  if (child.stderr) child.stderr.on('data', append);
}

function captureKernel(child) {
  const append = chunk => { kernelLog = (kernelLog + chunk.toString()).slice(-20000); };
  if (child.stdout) child.stdout.on('data', append);
  if (child.stderr) child.stderr.on('data', append);
}

/* 决策内核子进程：图 JSON 的唯一写者。图管理请求由外围代理转发到内核的
   /internal/v1/trees*，决策事件由内核 best-effort POST 到外围独立内部监听上的
   /internal/v1/decision-logs（完整双服务调用链），因此 QA 必须同时起内核、
   并为外围分配一个与公开端口不同的内部端口。 */
function kernelConfigPath() {
  return path.join(tempDir, 'core.json');
}

function managedCatalogPath() {
  return path.join(tempDir, 'routing-graph', 'jev-services.json');
}

function writeKernelConfig(port) {
  /* provider/时段进内核 core.json；JEV 目录单独写在图目录根（与图同 PVC），
     内核启动时只读取它。core.json 里不再允许出现 jev 段。 */
  fs.writeFileSync(kernelConfigPath(), JSON.stringify({
    server: { host: '127.0.0.1', port },
    graphs: { directory: path.join(tempDir, 'routing-graph') },
    providers: qaProviders(),
    time_periods: FIXTURE.periods,
    /* 决策事件 → 外围内存日志（最近 20 条回放来自这里）。内部接收口与
       公开控制台监听分离：事件只投递到 internalPort，公开端口上 404。 */
    logging: {
      type: 'routepilot',
      url: `http://127.0.0.1:${internalPort}/internal/v1/decision-logs`,
      timeout_ms: 1000
    }
  }));
  /* 目录必须在**启动 Core 之前**准备好：图引用的服务要能解析到 Key。 */
  fs.mkdirSync(path.dirname(managedCatalogPath()), { recursive: true });
  fs.writeFileSync(managedCatalogPath(), JSON.stringify({
    kind: 'routepilot-jev-services',
    version: 1,
    services: qaManagedServices(),
  }, null, 2) + '\n');
}

/* token-factory 令牌目录（mock）。主 KEY 是画布/决策服务可绑定的令牌；子 KEY
   与孤儿子 KEY 只证明「主 KEY 选择器不会列出它们」。QA 画布会绑定 7/8/9/10/101+
   等测试主 KEY，因此它们必须都是主 KEY（启用守卫会做真实资格校验）。 */
export const QA_ROOT_TOKEN_ID = 5;
export const QA_JEV_TOKEN_ID = 2;
export const QA_SUB_TOKEN_ID = 4;
export const QA_ORPHAN_TOKEN_ID = 6;
export const QA_MAIN_TOKEN_IDS = [2, 3, 5, 7, 8, 9, 10, 11, 12, 13, 14, 15];

function qaTokenRow(id, { name, parent_id = 0, token_type = 0, sub_tokens } = {}) {
  const row = {
    id, user_id: 1, key: `qa-masked-${id}-xxxxxxxx`, token_type,
    status: 1, name: name || `token-${id}`, expired_time: -1,
    unlimited_quota: true, model_limits_enabled: false, model_limits: '',
    department: '', parent_id, is_system: false,
  };
  if (sub_tokens) row.sub_tokens = sub_tokens;
  return row;
}

function qaTokenRows() {
  const rows = QA_MAIN_TOKEN_IDS.map(id => qaTokenRow(id, {
    name: id === QA_JEV_TOKEN_ID ? 'routepilot-jev'
      : id === QA_ROOT_TOKEN_ID ? 'routepilot-root' : `qa-main-${id}`,
  }));
  /* 备用主 KEY 池（101..112）：换绑端点做真实资格校验，这些行必须存在。 */
  for (let id = 101; id <= 112; id += 1) rows.push(qaTokenRow(id, { name: `qa-spare-${id}` }));
  /* 子 KEY 与孤儿子 KEY 挂在第一条主 KEY 下：目录会展开它们，但都不是主 KEY。 */
  rows[0].sub_tokens = [
    qaTokenRow(QA_SUB_TOKEN_ID, {
      name: 'jev-child', parent_id: QA_JEV_TOKEN_ID, token_type: 4,
    }),
    qaTokenRow(QA_ORPHAN_TOKEN_ID, {
      name: 'orphan-child', parent_id: 0, token_type: 4,
    }),
  ];
  return rows;
}

/* 主 KEY 选择器应当列出的 id（顺序与目录一致）：QA 用例用它做精确断言。 */
export function qaRootTokenIds() {
  return [...QA_MAIN_TOKEN_IDS,
    ...Array.from({ length: 12 }, (_, index) => 101 + index)];
}

/* QA token-factory 的 Key：形如 ``qa-jev-key-<id>``，只由 mock 生成。
   页面/目录/图/事件都不应出现它（QA 用例逐处扫描）。 */
export function QA_TOKEN_KEY(tokenId) {
  return `qa-jev-key-${tokenId}`;
}

/* 每个令牌的 ``/v1/models``：画布目标模型（openai）+ SystemOne 模型 + auto。 */
function qaModelsForToken(tokenId) {
  /* mock 对任何正整数令牌都「存在且有权限」：画布用例会绑定任意测试主 KEY
     （5、7、8、9、101…），启用守卫只要求该 KEY 具备 auto 与画布模型。 */
  if (Number.isInteger(tokenId) && tokenId > 0) {
    const data = [
      { id: 'auto', object: 'model', supported_endpoint_types: ['openai'] },
      { id: JEV_MODEL, object: 'model', supported_endpoint_types: ['systemone'] },
      { id: 'd1-2b', object: 'model', supported_endpoint_types: ['systemone'] },
    ];
    /* 画布用例会自建 target 模型（fast / gpt-fast / qa-target-* …）：mock 把它们
       都视为该主 KEY 可用，避免资格守卫把用例自己的模型判成 model_not_allowed。 */
    const ids = new Set([
      ...EXAMPLE.backends.models.map(model => model.id),
      'fast', 'standard', 'strong', 'weak', 'gpt-fast', 'plain-model',
      'qwen3.8-27b', 'deepseek-v3-r1',
      ...Array.from({ length: 6 }, (_, index) =>
        `qa-target-${String.fromCharCode(97 + index)}`),
    ]);
    for (const id of ids) {
      data.push({ id, object: 'model', supported_endpoint_types: ['openai'] });
    }
    return data;
  }
  return [];
}

/* QA 托管 JEV 目录：与基线画布快照逐字段同源（base_url/model/timeout/
   instructions/state_template + 窗口），因此 /admin/try 的 runtime_mismatch 为 0。 */
function qaManagedServices() {
  return [
    {
      id: 'default',
      token_id: QA_JEV_TOKEN_ID,
      base_url: mockBase,
      model: EXAMPLE.jev.model,
      timeout_seconds: EXAMPLE.jev.timeout_seconds,
      state_template: EXAMPLE.jev.state_template,
      input_tokens: EXAMPLE.jev_window.input_tokens,
      context_tokens: EXAMPLE.jev_window.context_tokens,
    },
    {
      id: SECONDARY_JEV_ID,
      token_id: QA_SUB_TOKEN_ID,
      base_url: mockBase,
      model: JEV_MODEL,
      timeout_seconds: 5,
      state_template: EXAMPLE.jev.state_template,
      input_tokens: 2048,
      context_tokens: 8192,
    },
    /* 探针失败态样本：服务地址始终来自 Core 的 token-factory 配置，因此失败
       由 mock 的「指定模型返回 502」注入（见 mockState.systemoneFailModels），
       只服务页面试连用例，不参与任何基线画布运行时快照。 */
    {
      id: UNREACHABLE_JEV_ID,
      token_id: QA_ROOT_TOKEN_ID,
      base_url: mockBase,
      model: 'd1-2b',
      timeout_seconds: 1,
      state_template: EXAMPLE.jev.state_template,
      input_tokens: 1024,
      context_tokens: 4096,
    },
  ];
}

function qaProviders() {
  return [{ name: 'local', base_url: mockBase + '/v1', key_env: '', reasoning_format: 'openai' }];
}

async function startKernel(port) {
  writeKernelConfig(port);
  /* 真实入口：python -m router core（Task 8 拆分的两个服务入口之一）。 */
  const child = spawn(pythonExecutable(), ['-m', 'router', 'core'], {
    cwd: ROOT,
    env: {
      ...process.env,
      ROUTER_CONFIG: kernelConfigPath(),
      /* Core 与 Console 必须用**同一份** token-factory 管理配置：Core 在快照
         构建时按目录 token_id 取 JEV Key，Console 做目录/模型校验。 */
      ROUTER_TOKEN_FACTORY_BASE_URL: mockBase,
      ROUTER_TOKEN_FACTORY_ADMIN_TOKEN: 'qa-admin-token',
      ROUTER_TOKEN_FACTORY_ADMIN_USER_ID: '18',
      PYTHONUNBUFFERED: '1'
    },
    stdio: ['ignore', 'pipe', 'pipe']
  });
  kernelChild = child;
  captureKernel(child);
  child.on('exit', code => {
    if (kernelChild === child) {
      kernelChild = null;
      kernelLog += `\n[kernel exited with code ${code}]`;
    }
  });

  const deadline = Date.now() + 45000;
  while (Date.now() < deadline) {
    if (child.exitCode !== null) {
      throw new Error('kernel exited during startup (code ' + child.exitCode + ')\n' + kernelLog);
    }
    try {
      const response = await fetch(`http://127.0.0.1:${port}/readyz`, { signal: AbortSignal.timeout(1500) });
      if (response.status === 200) return child;
    } catch {
      /* 还没起来，继续轮询 */
    }
    await new Promise(resolve => setTimeout(resolve, 200));
  }
  throw new Error('kernel did not become ready in 45s\n' + kernelLog);
}

async function stopKernel() {
  const child = kernelChild;
  if (!child) return;
  kernelChild = null;
  if (child.exitCode !== null) return;
  await new Promise(resolve => {
    const timer = setTimeout(() => {
      try { child.kill('SIGKILL'); } catch { /* ignore */ }
    }, 5000);
    child.once('exit', () => {
      clearTimeout(timer);
      resolve();
    });
    try { child.kill('SIGTERM'); } catch { clearTimeout(timer); resolve(); }
  });
}

async function startRouter(port) {
  const env = {
    ...process.env,
    /* 双服务外围：图/托管 JEV 目录来自与内核同一份 core.json + jev-services.json；
       开源 SQLite 执行目录（用户/会话 + providers/models/time_periods）隔离在临时目录，
       仓库自带 router.db 绝不触碰。 */
    ROUTER_CONFIG: kernelConfigPath(),
    ROUTER_DB: path.join(tempDir, 'router.db'),
    ROUTER_HOST: '127.0.0.1',
    ROUTER_PORT: String(port),
    /* 内核事件接收专用内部监听：不发布、不暴露给 QA 的公开 base。 */
    ROUTER_INTERNAL_HOST: '127.0.0.1',
    ROUTER_INTERNAL_PORT: String(internalPort),
    /* 目录写经内核：指向同一次 QA 启动的内核子进程（Task 7 跨服务同步）。 */
    ROUTER_CORE_URL: `http://127.0.0.1:${kernelPort}`,
    /* 目录写经内核；token-factory 管理面指向 QA mock（与内核同一份配置）。 */
    ROUTER_TOKEN_FACTORY_BASE_URL: mockBase,
    ROUTER_TOKEN_FACTORY_ADMIN_TOKEN: 'qa-admin-token',
    ROUTER_TOKEN_FACTORY_ADMIN_USER_ID: '18',
    PYTHONUNBUFFERED: '1'
};
  const child = spawn(pythonExecutable(), ['-m', 'router'], {
    cwd: ROOT,
    env,
    stdio: ['ignore', 'pipe', 'pipe']
});
  routerChild = child;
  capture(child);
  child.on('exit', code => {
    if (routerChild === child) {
      routerChild = null;
      routerLog += `\n[router exited with code ${code}]`;
}
});

  const deadline = Date.now() + 45000;
  while (Date.now() < deadline) {
    if (child.exitCode !== null) {
      throw new Error('router exited during startup (code ' + child.exitCode + ')\n' + routerLog);
}
    try {
      const response = await fetch(`http://127.0.0.1:${port}/healthz`, { signal: AbortSignal.timeout(1500) });
      if (response.ok) {
        const body = await response.json();
        if (body && body.ok) return child;
}
} catch {
      /* 还没起来，继续轮询 */
}
    await new Promise(resolve => setTimeout(resolve, 200));
}
  throw new Error('router did not become ready in 45s\n' + routerLog);
}

async function stopRouter() {
  const child = routerChild;
  if (!child) return;
  routerChild = null;
  if (child.exitCode !== null) return;
  await new Promise(resolve => {
    const timer = setTimeout(() => {
      try { child.kill('SIGKILL'); } catch { /* ignore */ }
}, 5000);
    child.once('exit', () => {
      clearTimeout(timer);
      resolve();
});
    try { child.kill('SIGTERM'); } catch { clearTimeout(timer); resolve(); }
});
}

/* 真实进程重启：沿用同一临时目录、端口、mock 与浏览器会话。用例据此验证
   重启后目录仍从 core.json 重新投影、内存态决策日志清空，而不是页面 reload
   或内存命中。 */
export async function restartRouter() {
  if (!routerPort || !routerBase) throw new Error('router is not ready');
  await stopRouter();
  await startRouter(routerPort);
  return routerBase;
}

/* ── 管理面 API + bootstrap ─────────────────────────────────────────── */

export async function api(method, apiPath, body) {
  if (!routerBase) throw new Error('router is not ready');
  const init = { method, headers: {} };
  /* 登录必需的界面：除 /admin/login 外每个 /admin/* 都要求 Bearer 会话。 */
  if (qaToken) init.headers['authorization'] = 'Bearer ' + qaToken;
  if (body !== undefined) {
    init.headers['content-type'] = 'application/json';
    init.body = JSON.stringify(body);
}
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), API_TIMEOUT_MS);
  init.signal = controller.signal;
  try {
    const response = await fetch(routerBase + apiPath, init);
    const text = await response.text();
    let data = text;
    try { data = text ? JSON.parse(text) : null; } catch { /* 保留文本 */ }
    if (!response.ok) {
      const detail = typeof data === 'string' ? data : JSON.stringify(data);
      throw new Error(`${method} ${apiPath} → HTTP ${response.status}: ${detail}`);
}
    return data;
} catch (error) {
    if (controller.signal.aborted) {
      throw new Error(`${method} ${apiPath} → request timed out after ${API_TIMEOUT_MS}ms`);
}
    throw error;
} finally {
    clearTimeout(timer);
}
}

/* 内核决策事件是 best-effort 异步投递（真实双服务时序）：读取"最近日志"的
   用例必须先等本次决策真的进入外围内存日志，而不是在 POST 完成、事件尚未
   POST 到 /internal/v1/decision-logs 时渲染空列表。 */
export async function waitForDecisionLogs(predicate = requests => requests.length > 0, timeout = 15000) {
  const deadline = Date.now() + timeout;
  let last = [];
  while (Date.now() < deadline) {
    const payload = await api('GET', '/admin/requests/recent');
    last = payload.requests || [];
    if (predicate(last)) return last;
    await new Promise(resolve => setTimeout(resolve, 100));
  }
  throw new Error('decision logs did not reach the peripheral in time; last=' + JSON.stringify(last.map(item => item.id)));
}

/* Python tree_to_dict 的四运行字段：保存/导入现在会自带 runtime，
   QA 基座必须把它们当一等状态显式恢复（不能让上一个用例残留的 runtime 继承下来）。 */
const RUNTIME_FIELDS = ['backends', 'jev', 'jev_window', 'time_periods'];

export function treeRuntimeFields(tree) {
  if (!tree) return null;
  if (!RUNTIME_FIELDS.every(field => Object.prototype.hasOwnProperty.call(tree, field))) return null;
  const runtime = {};
  /* 保存一份脱离响应对象的副本：用例可能就地改响应再发回。 */
  RUNTIME_FIELDS.forEach(field => { runtime[field] = JSON.parse(JSON.stringify(tree[field])); });
  return runtime;
}

/* ── 基线画布运行快照（严格自包含画布） ────────────────────────────────
   `POST/PUT /admin/trees` 现在必须显式带齐四个运行字段；服务端不再按数据库
   目录物化 runtime。基线快照以共享示例文档 router/console/routing/example.json
   为唯一来源：读盘后只去掉 API 不接受的文档字段（kind/version/name/timezone/
   sticky/id 由请求体承担），四个运行字段原样保留，仅把 provider / JEV 的连接
   端点换成 QA mock —— 这与旧基座「数据库目录指向 mock」的语义一致，指令、
   模板、窗口、时段全部保持示例文档原值。 */
export let BASELINE_RUNTIME = null;

/* 第二个目录服务：不写进基线画布快照，用来证明目录 GET 只读 core.json、不是
   活动画布投影。 */
export const SECONDARY_JEV_ID = 'jev-secondary';

/* 第三个目录服务：连接测试失败态（不可达地址），只服务试连用例。 */
export const UNREACHABLE_JEV_ID = 'jev-unreachable';

function qaRuntimeFromExample() {
  const runtime = JSON.parse(JSON.stringify({
    backends: EXAMPLE.backends,
    jev: EXAMPLE.jev,
    jev_window: EXAMPLE.jev_window,
    time_periods: EXAMPLE.time_periods
}));
  runtime.backends.providers = runtime.backends.providers.map(provider =>
    provider.name === 'local'
      ? { ...provider, base_url: mockBase + '/v1' }
      : provider);
  /* v7 形状保留 key_env，但目录同步固定写空串：它不再是凭据来源。 */
  runtime.jev = { ...runtime.jev, base_url: mockBase, key_env: '' };
  /* 旧示例文档里的 instructions 已废弃；服务端保存时会丢弃，基线也照此对齐。 */
  delete runtime.jev.instructions;
  return runtime;
}

async function bootstrap() {
  /* 运行快照必须在浏览器/页面用例之前确定：后续 ensureBaselineTree 用它恢复。
     内核目录三段（providers / JEV 服务 / 时段）已在 writeKernelConfig 写进
     core.json + jev-services.json。 */
  BASELINE_RUNTIME = qaRuntimeFromExample();

  /* 开源 SQLite 执行目录（公开 /v1 与固定模型测试对话的解析来源）：在建树之前
     指向 QA mock —— 此时内核里还没有图，provider/模型写入没有影响候选，
     不需要影响确认。模型 profile 直接取 example.json 快照，与基线画布同源。 */
  await api('PUT', '/admin/providers/local', {
    base_url: mockBase + '/v1',
    key_env: '',
    reasoning_format: 'openai',
  });
  const existingModels = new Set(
    (await api('GET', '/admin/models')).models.map(model => model.id));
  for (const model of BASELINE_RUNTIME.backends.models) {
    const body = { upstream: model.upstream, provider: model.provider, profile: model.profile };
    if (existingModels.has(model.id)) {
      await api('PUT', '/admin/models/' + encodeURIComponent(model.id), body);
    } else {
      await api('POST', '/admin/models', { id: model.id, ...body });
    }
  }
  /* 未声明推理档位的模型：目标检查器空态提示的回归覆盖；画布快照不引用它。 */
  if (!existingModels.has('tierless-model')) {
    await api('POST', '/admin/models', {
      id: 'tierless-model',
      upstream: 'tierless-model',
      provider: 'local',
      profile: { domains: [], tier: 'small' },
    });
  }
  /* peak / normal / offpeak 三个固定时段（与 graph_scenarios.json 一致）。 */
  await api('PUT', '/admin/time-periods', { periods: FIXTURE.periods });

  /* 建图并启用：显式携带四个运行字段；服务端只保存、不再物化/补齐。 */
  const created = await api('POST', '/admin/trees', {
    id: TREE_ID,
    name: BASELINE.name,
    /* v7：启用图必须绑定一个主 KEY；QA 的 mock token-factory 里主 KEY #5 声明
       了 auto 与画布全部目标模型，启用守卫因此可以通过。 */
    root_token_id: QA_ROOT_TOKEN_ID,
    timezone: BASELINE.timezone,
    sticky: BASELINE.sticky,
    root: EXAMPLE_ROOT,
    canvas: EXAMPLE.canvas,
    ...BASELINE_RUNTIME
});
  /* 自检用例断言存储的画布与这里发出的快照逐字段相等；这里只做一次结构核对，
     避免把「服务端悄悄改写 / 物化」留到页面用例里才暴露。 */
  if (!treeRuntimeFields(created.tree)) {
    throw new Error('bootstrap POST /admin/trees did not return the four runtime fields');
}
  await api('POST', '/admin/trees/' + TREE_ID + '/enable');
}

/* ── 浏览器 ─────────────────────────────────────────────────────────── */

function chromiumExecutable() {
  if (process.env.CHROME) return process.env.CHROME;
  const caches = [
    path.join(os.homedir(), 'Library/Caches/ms-playwright'),
    path.join(os.homedir(), '.cache/ms-playwright')
  ];
  const candidates = [];
  for (const cache of caches) {
    if (!fs.existsSync(cache)) continue;
    for (const entry of fs.readdirSync(cache).sort()) {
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
  return candidates.find(file => fs.existsSync(file));
}

function isLocalRequest(url) {
  if (!/^https?:/i.test(url)) return true;
  try {
    const origin = new URL(url).origin;
    return origin === new URL(routerBase).origin || origin === new URL(mockBase).origin ||
      localOrigins.has(origin);
} catch {
    return false;
}
}

/* 页面用例可能自建本地代理（例如 embed 用例把 /routepilot 前缀转发到真实 router）：
   用例在发起请求前显式登记代理 origin，外部请求守卫只放行这些本地代理。 */
const localOrigins = new Set();
export function allowLocalOrigin(origin) {
  localOrigins.add(new URL(origin).origin);
}

async function startBrowser() {
  const executablePath = chromiumExecutable();
  browser = await chromium.launch(executablePath ? { headless: true, executablePath } : { headless: true });
  page = await browser.newPage({ viewport: { width: 1440, height: 960 } });
  page.on('pageerror', error => {
    pageErrors.push('pageerror: ' + String(error && error.stack ? error.stack : error));
});
  page.on('console', message => {
    if (message.type() !== 'error') return;
    const text = 'console: ' + message.text();
    const location = message.location();
    const url = (location && location.url) || '';
    const index = expectedHttpStatusErrors.findIndex(entry =>
      entry.url.test(url) && entry.status.test(message.text()));
    if (index >= 0) {
      expectedHttpStatusErrors.splice(index, 1);
      return;
    }
    pageErrors.push(text);
  });
  page.on('request', request => {
    const url = request.url();
    if (!isLocalRequest(url)) externalRequests.push(url);
  });
}

/* 浏览器会话种子：login.html 是唯一永不 bounce 的控制台页面，兼作同源 storage
   上下文，把基座 qaToken 种进 api.js/login.js 使用的 sr_admin_token 键。
   它的 boot 会在 token 种下之前探测 /admin/me（401 是预期行为）：先登记这条
   console error 并等它被吞掉，再种 token —— 全局守卫不会看到这条 401，也不会
   留下残留登记去掩盖后续用例的真实 401。 */
async function seedBrowserSession() {
  expectHttpStatusError({ url: /\/admin\/me$/, status: /401/ });
  await page.goto(routerBase + '/console/login.html');
  await page.waitForSelector('#loginForm:not([hidden])', { timeout: 15000 });
  const deadline = Date.now() + 5000;
  while (expectedHttpStatusErrors.length > 0 && Date.now() < deadline) {
    await new Promise(resolve => setTimeout(resolve, 25));
  }
  await page.evaluate(value => localStorage.setItem('sr_admin_token', value), qaToken);
}

/* ── 基座自检用例（不属于任何页面模块；页面用例见 console_qa/*.mjs） ── */

test('router service is ready on an isolated database', async () => {
  const response = await fetch(routerBase + '/healthz');
  assert.equal(response.status, 200);
  assert.deepEqual(await response.json(), { ok: true });
  /* 外围保留开源 SQLite（用户/会话 + 执行目录），但只写在 tempDir 的隔离库里；
     图存储与目录配置仍只在内核（core.json + jev-services.json）。 */
  assert.equal(fs.existsSync(path.join(tempDir, 'router.db')), true,
    'the peripheral did not create its isolated router.db');
  assert.equal(fs.existsSync(kernelConfigPath()), true);
  const ready = await fetch(routerBase + '/readyz');
  assert.equal(ready.status, 200);
  assert.deepEqual(await ready.json(), { ready: true, database: 'ok' });
});

test('graph.js is served as a native ES module with a single module entry', async () => {
  const response = await fetch(routerBase + '/console/routing/graph.js');
  assert.equal(response.status, 200);
  const text = await response.text();
  assert.match(text, /export \{/, 'graph.js is not an ES module');
  assert.doesNotMatch(text, /module\.exports/, 'graph.js still carries the CommonJS export');
  assert.doesNotMatch(text, /root\.RTGraph/, 'graph.js still writes a window/global bridge');
  const pageResponse = await fetch(routerBase + '/console/routing.html');
  assert.equal(pageResponse.status, 200);
  const html = await pageResponse.text();
  const tags = html.match(/<script\b[^>]*>/g) || [];
  assert.equal(tags.length, 1, 'routing.html must load exactly one module entry');
  assert.match(tags[0], /type="module"/);
  assert.match(tags[0], /routing\/app\.js/);
  assert.equal((await fetch(routerBase + '/console/routing/example.json')).status, 200);
});

test('console pages each load through one native module entry', async () => {
  const pages = ['index.html', 'decisions.html', 'jev.html', 'jev-detail.html',
    'logs.html', 'routing.html', 'test.html', 'models.html', 'users.html'];
  const markers = {
    /* 概览页模块 boot 后填充 KPI 卡；画布页以节点出现为就绪；测试对话页以
       Auto 状态行非空为就绪；模型/用户页以表格行为就绪。 */
    'index.html': '#ovKpis .ov-kpi',
    'decisions.html': '#decisionsBody tr, #decisionsEmpty:not([hidden])',
    'jev.html': '#jevRows tr, #jevEmpty:not([hidden])',
    'jev-detail.html': '#jevForm',
    'logs.html': '.lg-item, .lg-list-empty',
    'routing.html': '#cvStage [data-node-id]',
    'test.html': '#testStatus:not(:empty)',
    'models.html': '#modelTable tr[data-mrow]',
    'users.html': '#usersTable tr, #denyCard:not([hidden])',
  };
  for (const name of pages) {
    const html = await (await fetch(routerBase + '/console/' + name)).text();
    const tags = html.match(/<script\b[^>]*>/g) || [];
    assert.equal(tags.length, 1, name + ' must load exactly one script tag');
    assert.match(tags[0], /type="module"/, name + ' entry is not a native module');
    const before = pageErrors.length;
    await page.goto(routerBase + '/console/' + name);
    await page.waitForSelector(markers[name], { timeout: 15000 });
    assert.equal(pageErrors.length, before, name + ' raised a page error: ' +
      pageErrors.slice(before).join(' | '));
  }
  /* login.html 是登录入口：已登录的 QA 访客被 login.js 直接送回目标页，
     模块必须真的跑起来（不停留在表单上）。 */
  await page.goto(routerBase + '/console/login.html');
  await waitFor(() => location.pathname.endsWith('/index.html'));
  /* 语言开关不再依赖 inline onclick：模块绑定的按钮必须真的切换文案。
     新壳的导航在左侧栏（.side a），不再是顶栏 .top nav a。 */
  await page.goto(routerBase + '/console/index.html');
  await page.waitForSelector('#ovKpis .ov-kpi');
  await page.locator('.langtog button[data-lang="en"]').click();
  await waitFor(() => document.documentElement.lang === 'en');
  const english = await page.evaluate(async () => {
    const { t } = await import('/console/i18n.js');
    /* 侧栏项 = 图标 + 主标签(.si-label)；只比较主标签文案。 */
    const label = document.querySelector('.side a .si-label')
      || document.querySelector('.side a');
    return {
      nav: (label.textContent || '').trim(),
      expected: t('nav.overview'),
    };
  });
  assert.equal(english.nav, english.expected,
    'language toggle did not repaint the sidebar nav');
  await page.locator('.langtog button[data-lang="zh"]').click();
  await waitFor(() => document.documentElement.lang === 'zh-CN');
});

test('console requires login: anonymous access bounces and the QA session signs in for real', async () => {
  /* 9a 界面：只有 /admin/login 公开，其余 /admin/* 一律要求 Bearer 会话。
     匿名 API 访问被 401 拒绝；匿名打开业务页弹回 login.html?next=…；残留的
     失效 token 不是会话：401 → api.js 清 token → 带 expired=1 弹回（fail closed，
     绝不在假身份下渲染页面数据）。最后完成一次真实 UI 登录：后续矩阵全部运行
     在这个已认证会话里（用户芯片证明 /admin/me 身份探针真的应答了）。 */
  const anonymous = await fetch(routerBase + '/admin/trees');
  assert.equal(anonymous.status, 401,
    'anonymous /admin/* must be rejected once the console requires login');
  assert.equal(anonymous.headers.get('www-authenticate'), 'Bearer');
  const anonymousBody = await anonymous.json();
  assert.match(String(anonymousBody.detail), /unauthorized/);

  /* 匿名阶段的 401 是故意制造的：每个发出的 /admin/ 请求都登记一条预期的
     console error（监听器只吞掉完全匹配的一条），否则全局守卫会把它当成页面
     缺陷。finally 里清空残留登记（登录成功后的请求不会留下 console error）。 */
  const anonymousRequests = [];
  const onRequest = request => {
    const url = new URL(request.url());
    if (!url.pathname.startsWith('/admin/')) return;
    anonymousRequests.push(url.pathname);
    expectHttpStatusError({
      url: new RegExp(url.pathname.replace(/[.*+?^${}()|[\]\\]/g, '\\$&') + '(\\?|$)'),
      status: /401/,
    });
  };
  page.on('request', onRequest);
  try {
    /* 清掉基座种下的会话：浏览器必须表现得像全新访客。 */
    await page.evaluate(() => localStorage.removeItem('sr_admin_token'));
    await page.goto(routerBase + '/console/index.html');
    await page.waitForURL(url => new URL(url).pathname.endsWith('/console/login.html'),
      { timeout: 15000 });
    const bounced = new URL(page.url());
    assert.equal(bounced.searchParams.get('next'), '/console/index.html',
      'the login bounce must carry the original page as next');
    await page.waitForSelector('#loginForm:not([hidden])', { timeout: 15000 });

    /* 旧版 token 必须 fail closed：身份探针 401 → 清 token → expired=1 弹回。 */
    await page.evaluate(() => localStorage.setItem('sr_admin_token', 'qa-legacy-token'));
    await page.goto(routerBase + '/console/index.html');
    await page.waitForURL(url => new URL(url).searchParams.get('expired') === '1',
      { timeout: 15000 });
    assert.equal(await page.evaluate(() => localStorage.getItem('sr_admin_token')), null,
      'the invalid legacy token must be cleared by the 401 handler');

    /* 真实 UI 登录：表单提交 → 回到默认页；用户芯片在 /admin/me 应答后出现。 */
    await page.waitForSelector('#loginForm:not([hidden])', { timeout: 15000 });
    await page.locator('#loginEmail').fill(QA_ADMIN_EMAIL);
    await page.locator('#loginPassword').fill(QA_ADMIN_PASSWORD);
    await page.locator('#loginSubmit').click();
    await page.waitForURL(url => new URL(url).pathname.endsWith('/console/index.html'),
      { timeout: 15000 });
    await page.waitForSelector('#ovKpis .ov-kpi', { timeout: 15000 });
    await page.waitForSelector('#userBox:not([hidden])', { timeout: 15000 });
    assert.equal(await page.locator('#userEmail').innerText(), QA_ADMIN_EMAIL,
      'the user chip must show the signed-in admin email');
    const stored = await page.evaluate(() => localStorage.getItem('sr_admin_token'));
    assert.ok(stored && stored.length > 0, 'the UI login must store the session token');
    /* 匿名阶段确实发出过受保护的管理请求（身份探针/概览），而不是「什么都没发生」。 */
    assert.ok(anonymousRequests.includes('/admin/me'),
      'the anonymous overview must probe the identity endpoint: ' +
      JSON.stringify(anonymousRequests));
  } finally {
    page.off('request', onRequest);
    resetExpectedHttpStatusErrors();
  }
});

test('login language toggle is module-bound and really switches', async () => {
  const html = await (await fetch(routerBase + '/console/login.html')).text();
  /* setLang 是模块导出，不是页面全局：login.html 不能再出现 inline 调用。 */
  assert.doesNotMatch(html, /onclick\s*=\s*["'][^"']*\bsetLang\b/i,
    'login.html still calls setLang from an inline handler');

  /* 已登录访客会被 login.js 直接送回目标页；清掉令牌才能停在登录页验证
     语言按钮绑定（9a 界面不再需要把 /admin/me 伪造成 401：无令牌即表单）。 */
  await page.evaluate(() => localStorage.removeItem('sr_admin_token'));
  /* 登录页 boot 的 /admin/me 探针在无令牌时 401：登记这条预期 console error。 */
  expectHttpStatusError({ url: /\/admin\/me$/, status: /401/ });
  const before = pageErrors.length;
  try {
    await page.goto(routerBase + '/console/login.html');
    await page.waitForSelector('#loginForm:not([hidden])', { timeout: 15000 });
    await page.locator('.langtog button[data-lang="en"]').click();
    await page.waitForFunction(() => document.documentElement.lang === 'en');
    const english = await page.evaluate(async () => {
      const { t } = await import('/console/i18n.js');
      return {
        title: document.title,
        expectedTitle: t('login.title') + ' · RoutePilot',
        submit: document.getElementById('loginSubmit').textContent,
        expectedSubmit: t('login.submit'),
        active: document.querySelector('.langtog button.on').dataset.lang
      };
    });
    assert.equal(english.title, english.expectedTitle, 'the login title did not repaint in English');
    assert.equal(english.submit, english.expectedSubmit, 'the login form did not repaint in English');
    assert.equal(english.active, 'en', 'the login language toggle did not mark the active language');

    await page.locator('.langtog button[data-lang="zh"]').click();
    await page.waitForFunction(() => document.documentElement.lang === 'zh-CN');
  } finally {
    resetExpectedHttpStatusErrors();
    /* 给后续矩阵恢复 QA 会话（与 seedBrowserSession 同一个 token）。 */
    await page.evaluate(value => localStorage.setItem('sr_admin_token', value), qaToken);
  }
  assert.equal(pageErrors.length, before, 'login language toggle raised a page error: ' +
    pageErrors.slice(before).join(' | '));
});

test('open-source account pages exist and are reachable after login', async () => {
  /* 9a 重新加回开源界面：登录/用户/模型页与固定模型测试对话（test.html）都
     已恢复服务——catch-all 不得把它们 404 掉；登录后的访客可以到达每一页。 */
  for (const name of ['login.html', 'users.html', 'login.js', 'users.js',
                      'test.html', 'test.js', 'models.html', 'models.js']) {
    const response = await fetch(routerBase + '/console/' + name);
    assert.equal(response.status, 200,
      '/console/' + name + ' must be served again in the open-source console');
  }
  await page.goto(routerBase + '/console/users.html');
  await page.waitForSelector('#usersTable tr, #denyCard:not([hidden])', { timeout: 15000 });
  assert.ok(await page.locator('#usersTable tr').count() > 0,
    'the admin QA session must see at least the seeded admin user');
  await page.goto(routerBase + '/console/models.html');
  await page.waitForSelector('#modelTable tr[data-mrow]', { timeout: 15000 });
  await page.goto(routerBase + '/console/test.html');
  await page.waitForFunction(() =>
    (document.getElementById('testStatus') || {}).textContent
      && document.getElementById('testStatus').textContent.includes('智能路由'),
    null, { timeout: 15000 });
  /* 已登录访客不再看到登录表单：login.js 直接送回目标页。 */
  await page.goto(routerBase + '/console/login.html');
  await page.waitForURL(url => new URL(url).pathname.endsWith('/console/index.html'),
    { timeout: 15000 });
});

test('mock /v1/systemone answers use the frozen M0 wire shapes', async () => {
  const state = '【待判断的用户请求】\n' + S1_TEXT + '\n\n【任务】请选择最合适处理这条请求的模型。';
  const response = await fetch(mockBase + '/v1/systemone', {
    method: 'POST',
    headers: { 'content-type': 'application/json' },
    body: JSON.stringify({
      model: JEV_MODEL,
      state,
      questions: {
        capability: {
          type: 'choice',
          instructions: '这条请求需要哪个能力档位？',
          criteria: { 轻量模型: '简单问答', 标准模型: '标准写作', 增强模型: '复杂分析' }
},
        domain: { type: 'noul', instructions: '是否需要电力行业知识？' },
        complexity: { type: 'score', instructions: '复杂度评分。', criteria: [1, 5, 7.5, 10] }
}
})
});
  assert.equal(response.status, 200);
  const body = await response.json();
  assert.deepEqual(Object.keys(body.answers).sort(), ['capability', 'complexity', 'domain']);

  const choice = body.answers.capability;
  assert.equal(choice.type, 'choice');
  assert.equal(typeof choice.choice, 'string');
  assert.deepEqual(Object.keys(choice.probabilities).sort(), ['增强模型', '标准模型', '轻量模型'].sort());
  const total = Object.values(choice.probabilities).reduce((sum, value) => sum + value, 0);
  assert.ok(Math.abs(total - 1) < 1e-9);
  assert.ok(Math.abs(choice.probabilities['增强模型'] - 0.84) < 1e-9);

  const noul = body.answers.domain;
  assert.equal(noul.type, 'noul');
  assert.equal(typeof noul.noul, 'number');
  assert.ok(noul.noul >= 0 && noul.noul <= 1);
  assert.ok(Math.abs(noul.noul - 0.92) < 1e-9);
  assert.equal('yes' in noul, false);

  const score = body.answers.complexity;
  assert.equal(score.type, 'score');
  assert.equal(Number.isInteger(score.score), true);
  assert.equal(typeof score.legend[String(score.score)], 'number');
  assert.equal(score.legend[String(score.score)], 5);
  assert.ok(typeof score.probabilities[String(score.score)] === 'number');
});

test('mock fails the s5 first wave with 504 and answers later waves', async () => {
  const s5 = FIXTURE.scenarios.find(scenario => scenario.id === 's5');
  assert.ok(s5, 's5 scenario fixture missing');
  const state = '【待判断的用户请求】\n' + s5.text + '\n\n【任务】请选择最合适处理这条请求的模型。';
  const first = await fetch(mockBase + '/v1/systemone', {
    method: 'POST',
    headers: { 'content-type': 'application/json' },
    body: JSON.stringify({
      model: JEV_MODEL,
      state,
      questions: {
        capability: {
          type: 'choice',
          instructions: '这条请求需要哪个能力档位？',
          criteria: { 轻量模型: '简单问答', 标准模型: '标准写作', 增强模型: '复杂分析' }
},
        domain: { type: 'noul', instructions: '是否需要电力行业知识？' }
}
})
});
  assert.equal(first.status, 504);
  const firstBody = await first.json();
  assert.equal(firstBody.scenario, 's5');

  const later = await fetch(mockBase + '/v1/systemone', {
    method: 'POST',
    headers: { 'content-type': 'application/json' },
    body: JSON.stringify({
      model: JEV_MODEL,
      state,
      questions: { clarify: { type: 'noul', instructions: '是否需要进一步处理？' } }
})
});
  assert.equal(later.status, 200);
  const laterBody = await later.json();
  assert.equal(typeof laterBody.answers.clarify.noul, 'number');
});

test('mock upstream returns an OpenAI-format completion', async () => {
  const response = await fetch(mockBase + '/v1/chat/completions', {
    method: 'POST',
    headers: { 'content-type': 'application/json' },
    body: JSON.stringify({ model: 'qwen3.8-flash-sft', messages: [{ role: 'user', content: 'hi' }] })
});
  assert.equal(response.status, 200);
  const body = await response.json();
  assert.equal(body.object, 'chat.completion');
  assert.equal(body.model, 'qwen3.8-flash-sft');
  assert.equal(body.choices[0].message.role, 'assistant');
  assert.equal(typeof body.choices[0].message.content, 'string');
  assert.equal(body.usage.total_tokens > 0, true);
});

/* bootstrap 自检紧跟 bootstrap()：目录/时段/决策服务/初始图一旦被后面的用例
   改动，这条用例就该在基座阶段立刻失败，而不是在 100 多条页面用例之后才报。 */
test('bootstrap serves the kernel catalog, the seeded SQLite execution catalog and the power graph', async () => {
  /* 开源执行目录（SQLite）随 9a 界面回归：/v1 与固定模型测试对话从这里解析
     provider/模型；bootstrap 已把它指向 QA mock，示例图模型 + tierless-model 在列。 */
  const models = await api('GET', '/admin/models');
  const modelIds = models.models.map(model => model.id);
  for (const model of BASELINE_RUNTIME.backends.models) {
    const row = models.models.find(item => item.id === model.id);
    assert.ok(row, 'the SQLite execution catalog lost the baseline model ' + model.id);
    assert.equal(row.provider, 'local',
      'the baseline model ' + model.id + ' must resolve through the local provider');
  }
  assert.ok(modelIds.includes('tierless-model'),
    'the tierless regression model is missing from the execution catalog');
  /* 渠道实时模型发现随开源模型页回归：POST /admin/fetch-models 代理 provider
     的 /v1/models（QA 里是 mock，返回模型 id 列表）。 */
  const discovered = await api('POST', '/admin/fetch-models', { provider: 'local' });
  assert.ok(Array.isArray(discovered.models),
    'POST /admin/fetch-models did not return a model list');

  /* 执行目录 provider 指向 QA mock；无存储 Key、无 env Key → key_present false。 */
  const providers = await api('GET', '/admin/providers');
  assert.deepEqual(providers.providers,
    [{ name: 'local', base_url: mockBase + '/v1', key_env: '', reasoning_format: 'openai',
       key_present: false, key_source: 'none' }],
    'GET /admin/providers must project the seeded SQLite execution catalog');

  const periods = await api('GET', '/admin/time-periods');
  assert.deepEqual(periods.periods.map(period => period.name), ['peak', 'normal', 'offpeak']);
  assert.deepEqual(periods.periods.map(period => [period.start, period.end]), [
    ['08:00', '11:00'], ['11:00', '18:00'], ['18:00', '08:00']
  ]);

  /* 托管 JEV 目录：Core 的 jev-services.json，经 /admin/jev 显式代理。 */
  const jevCatalog = await api('GET', '/admin/jev');
  assert.equal(jevCatalog.config, undefined, 'legacy single-config GET /admin/jev shape returned');
  assert.match(jevCatalog.revision, /^[0-9a-f]{64}$/,
    'GET /admin/jev does not return the catalog revision');
  const services = jevCatalog.services || [];
  assert.deepEqual(services.map(service => service.id).sort(),
    ['default', SECONDARY_JEV_ID, UNREACHABLE_JEV_ID]);
  const defaultService = services.find(service => service.id === 'default');
  assert.ok(defaultService, 'seeded default JEV service missing');
  /* 目录服务与基线画布快照同源（v7 快照的五个非窗口字段 + 窗口），
     /admin/try 的 runtime_mismatch 才能为 0。 */
  for (const field of ['base_url', 'model', 'timeout_seconds',
    'state_template']) {
    assert.deepEqual(defaultService[field], BASELINE_RUNTIME.jev[field],
      'catalog service ' + field + ' drifted from the canvas snapshot');
  }
  assert.deepEqual(
    { input_tokens: defaultService.input_tokens, context_tokens: defaultService.context_tokens },
    BASELINE_RUNTIME.jev_window);
  /* 目录专有字段：token_id 存在，密钥材料永不存在。 */
  assert.equal(defaultService.token_id, QA_JEV_TOKEN_ID,
    'the catalog lost the selected token-factory key id');
  for (const removed of ['key_env', 'api_key', 'key_source', 'key_present']) {
    assert.equal(removed in defaultService, false,
      'GET /admin/jev still exposes removed field ' + removed);
  }
  for (const secret of ['qa-admin-token', QA_TOKEN_KEY(QA_JEV_TOKEN_ID),
    QA_TOKEN_KEY(QA_SUB_TOKEN_ID)]) {
    assert.equal(JSON.stringify(jevCatalog).includes(secret), false,
      'GET /admin/jev leaked a secret: ' + secret);
  }
  /* 目录来自托管文件而不是画布投影：未被任何启用图引用的服务同样出现。 */
  const referenced = new Set([BASELINE_RUNTIME.jev.id]);
  assert.ok(services.some(service => !referenced.has(service.id)),
    'catalog GET looks like a projection of an enabled graph canvas');
  /* core.json 里不再有 jev 段；JEV 目录只存在于 jev-services.json。 */
  const coreConfig = JSON.parse(fs.readFileSync(kernelConfigPath(), 'utf8'));
  assert.equal('jev' in coreConfig, false, 'core.json still carries a jev section');
  const managed = JSON.parse(fs.readFileSync(managedCatalogPath(), 'utf8'));
  assert.equal(managed.kind, 'routepilot-jev-services');
  assert.deepEqual(managed.services.map(service => service.id).sort(),
    ['default', SECONDARY_JEV_ID, UNREACHABLE_JEV_ID]);
  assert.ok(managed.services.every(service => Number.isInteger(service.token_id)),
    'the managed catalog lost a token_id');

  const trees = await api('GET', '/admin/trees');
  const tree = trees.trees.find(item => item.id === TREE_ID);
  assert.ok(tree, 'power graph tree missing');
  assert.equal(tree.enabled, true);
  assert.equal(tree.default, true, 'the bootstrap baseline graph must be the default graph');
  assert.equal(trees.graph_status.default_tree_id, TREE_ID);
  assert.deepEqual(trees.graph_status.enabled_tree_ids, [TREE_ID]);
  assert.equal(tree.root.nodes.length, EXAMPLE_NODES);
  assert.equal(tree.root.edges.length, EXAMPLE_EDGES);
  assert.equal(tree.root.otherwise_target, undefined);
  assert.equal(tree.root.error_fallback, 'light-target');
  assert.match(tree.tree_revision, /^[0-9a-f]{64}$/);

  /* 自包含 runtime：存储的画布原样保留 POST 进来的四字段快照，不做目录物化。 */
  assert.ok(BASELINE_RUNTIME, 'bootstrap did not capture the baseline runtime');
  assert.deepEqual(Object.keys(BASELINE_RUNTIME).sort(), RUNTIME_FIELDS.slice().sort());
  assert.deepEqual(treeRuntimeFields(tree), BASELINE_RUNTIME,
    'the stored canvas runtime differs from the snapshot that was posted');
  assert.deepEqual(BASELINE_RUNTIME.backends.providers.map(provider => [provider.name, provider.base_url]),
    [['local', mockBase + '/v1']]);
  const runtimeModelIds = BASELINE_RUNTIME.backends.models.map(model => model.id);
  assert.deepEqual(runtimeModelIds,
    ['qwen3-8b', 'qwen3-32b', 'deepseek-v3', 'qwen3.8-flash-sft'],
    'the canvas runtime is a materialized DB projection instead of the posted snapshot');
  assert.equal(runtimeModelIds.includes('tierless-model'), false);
  assert.deepEqual(BASELINE_RUNTIME.time_periods.map(period => period.name), ['peak', 'normal', 'offpeak']);
  assert.equal(BASELINE_RUNTIME.jev.id, 'default');
  assert.equal(BASELINE_RUNTIME.jev.base_url, mockBase);

  /* 落盘文档也必须是严格 v7 自包含形态（kind/version + 主 KEY 绑定/生命周期 + 四字段）。 */
  const documentPath = path.join(tempDir, 'routing-graph', 'graphs', TREE_ID + '.json');
  const document = JSON.parse(fs.readFileSync(documentPath, 'utf8'));
  assert.equal(document.kind, 'sr-routing-graph');
  assert.equal(document.version, 7);
  assert.equal(document.root_token_id, 5);
  /* 基线组在 bootstrap 里已启用：文件生命周期必须与 v7 文档字段一致（没有 current 指针）。 */
  assert.equal(document.enabled, true);
  assert.equal(document.default, true);
  for (const field of RUNTIME_FIELDS) {
    assert.deepEqual(document[field], BASELINE_RUNTIME[field],
      'stored canvas document lost the ' + field + ' snapshot');
}
});


test('admin try routes the sample graph through the live decision mock', async () => {
  /* 严格 try DTO：request_facts 是必需成员（缺省 → 422 request_facts_required），
     成功响应回显归一化后的完整事实向量。 */
  const requestFacts = { has_tool_history: false };
  const result = await api('POST', '/admin/try', {
    tree_id: TREE_ID, text: S1_TEXT, now: S1_NOW, request_facts: requestFacts,
  });
  assert.deepEqual(result.request_facts, requestFacts,
    'the live try response did not echo the complete request facts');
  assert.equal(result.outcome.type, 'hit');
  assert.equal(result.outcome.target_id, 'power-target');
  assert.equal(result.outcome.model, 'qwen3.8-flash-sft');
  assert.equal(result.outcome.waves.length, 1);
  assert.deepEqual(result.outcome.waves[0].questions.sort(), ['capability', 'domain']);
  assert.deepEqual(result.outcome.candidates.map(candidate => candidate.target_id).sort(), ['power-target', 'strong-target']);
  assert.ok(Math.abs(result.answers.capability.probabilities.strong - 0.84) < 1e-9);
  assert.ok(Math.abs(result.answers.domain.yes - 0.92) < 1e-9);
  assert.deepEqual(result.warnings, []);

  const calls = mockState.systemoneCalls.filter(call => call.scenario === 's1');
  assert.equal(calls.length >= 1, true);
  assert.deepEqual(calls[calls.length - 1].keys.sort(), ['capability', 'domain']);
});

/* ── Task 10 · 画布骨架 / 视口 / 连线 / 快速创建 / 历史栈 ───────────── */

export const MOD = process.platform === 'darwin' ? 'Meta' : 'Control';

export async function openCanvas() {
  await page.goto(routerBase + '/console/routing.html');
  await page.waitForSelector('#cvStage [data-node-id]', { timeout: 20000 });
  await waitFor(async () => {
    const { app, store } = await import('/console/routing/app.js');
    return (app && app.booted && app.kit);
});
  await page.waitForTimeout(180);
}

export async function appSnapshot() {
  return page.evaluate(async () => {
    const { app, store } = await import('/console/routing/app.js');
    return (({
    viewport: app.kit.getViewport(),
    kind: app.kind(),
    nodes: app.graph.nodes.map(node => ({
      id: node.id, type: node.type, question_type: node.question_type || null,
      operator: node.operator || null, source: node.source || null,
      position: { x: node.position.x, y: node.position.y }
})),
    edges: app.graph.edges.map(edge => ({
      id: edge.id, source: edge.source, source_port: edge.source_port,
      target: edge.target, target_port: edge.target_port,
      condition: edge.condition ? { op: edge.condition.op, value: edge.condition.value } : edge.condition
})),
    selection: app.kit.getSelection(),
    history: { undo: store.canUndo, redo: store.canRedo }
}));
});
}

export async function blankPoint() {
  return page.evaluate(() => {
    const stage = document.getElementById('cvStage');
    const rect = stage.getBoundingClientRect();
    for (let y = rect.top + 14; y < rect.bottom - 130; y += 22) {
      for (let x = rect.left + 14; x < rect.right - 14; x += 22) {
        const el = document.elementFromPoint(x, y);
        if (!el) continue;
        if (el.closest('[data-node-id]') || el.closest('.rtc-overlay') || el.closest('.rtc-edge-hit')) continue;
        if (el !== stage && !stage.contains(el)) continue;
        return { x: x, y: y };
}
}
    return null;
});
}

export async function clearToasts() {
  await page.evaluate(() => { document.getElementById('cvToast').innerHTML = ''; });
}

export async function toastText() {
  return page.evaluate(() => document.getElementById('cvToast').textContent.replace(/\s+/g, ' ').trim());
}

export async function portPoint(nodeId, portId, dir) {
  const locator = page.locator(`[data-node-id="${nodeId}"] [data-port-id="${portId}"][data-port-dir="${dir}"]`).first();
  const box = await locator.boundingBox();
  assert.ok(box, `port not visible: ${nodeId}.${portId} (${dir})`);
  return { x: box.x + box.width / 2, y: box.y + box.height / 2 };
}

export async function dragPort(sourceNode, sourcePort, target, options) {
  const from = await portPoint(sourceNode, sourcePort, 'out');
  const opts = options || {};
  await page.mouse.move(from.x, from.y);
  await page.mouse.down();
  /* 空槽位只在拖线期间显示：目标坐标必须在 mousedown 之后再取。 */
  await page.mouse.move(from.x + 26, from.y + 18, { steps: 4 });
  const point = target && typeof target.node === 'string' && typeof target.port === 'string'
    ? await portPoint(target.node, target.port, 'in')
    : target;
  await page.mouse.move(point.x, point.y, { steps: 10 });
  if (opts.beforeUp) await opts.beforeUp();
  await page.mouse.up();
}

export async function clickNode(nodeId) {
  const box = await page.locator(`[data-node-id="${nodeId}"]`).first().boundingBox();
  assert.ok(box, `node not visible: ${nodeId}`);
  await page.mouse.move(box.x + 24, box.y + 12);
  await page.mouse.down();
  await page.mouse.up();
}

export async function clickEdge(edgeId) {
  const point = await page.evaluate(id => {
    const hit = Array.from(document.querySelectorAll('.rtc-edge-hit'))
      .find(path => path.dataset.edgeId === id);
    if (!hit) return null;
    const length = hit.getTotalLength();
    const matrix = hit.getScreenCTM();
    for (const ratio of [0.5, 0.4, 0.6, 0.3, 0.7, 0.2, 0.8, 0.1, 0.9]) {
      const local = hit.getPointAtLength(length * ratio);
      const screen = new DOMPoint(local.x, local.y).matrixTransform(matrix);
      if (document.elementFromPoint(screen.x, screen.y) === hit) return { x: screen.x, y: screen.y };
}
    return null;
}, edgeId);
  if (point) await page.mouse.click(point.x, point.y);
  else await page.evaluate(async id => {
    const { app, store } = await import('/console/routing/app.js');
    return (app.kit.select('edge', id));
}, edgeId);
}

/* 负向断言：给异步副作用一个有限的窗口；窗口内出现坏状态即失败。 */
export async function expectNever(predicate, message, timeout) {
  let seen = false;
  try {
    await waitFor(predicate, null, { timeout: timeout || 400 });
    seen = true;
} catch (error) {
    if (error.name !== 'TimeoutError') throw error;
}
  assert.equal(seen, false, message);
}

/* page.waitForFunction 的 predicate 不支持 async（Promise 会被当成真值），
   而读取 ESM 状态必须 await import()；因此轮询放在 Node 侧，每次用
   page.evaluate 执行同一个 async predicate。超时错误保持 name='TimeoutError'，
   expectNever() 的负向断言语义不变。 */
export async function waitFor(predicate, arg, options) {
  const timeout = (options && options.timeout) || 30000;
  const interval = (options && typeof options.polling === 'number') ? options.polling : 100;
  const deadline = Date.now() + timeout;
  let lastError = null;
  while (Date.now() < deadline) {
    try {
      const value = await page.evaluate(predicate, arg);
      if (value) return value;
} catch (error) {
      lastError = error;
}
    await new Promise(resolve => setTimeout(resolve, interval));
}
  const error = new Error('waitFor timed out after ' + timeout + 'ms' +
    (lastError ? ': ' + lastError.message : ''));
  error.name = 'TimeoutError';
  throw error;
}

export async function dragLibraryItem(kind, target) {
  const item = page.locator(`[data-lib-kind="${kind}"]`);
  const box = await item.boundingBox();
  assert.ok(box, `node library item not visible: ${kind}`);
  await page.mouse.move(box.x + box.width / 2, box.y + box.height / 2);
  await page.mouse.down();
  await page.mouse.move(target.x, target.y, { steps: 12 });
  await page.mouse.up();
}


/* ── Task 11 · 检查器 / 连线条件编辑 / 级联删除 ───────────────────── */

export async function waitCondPop(edgeId) {
  await page.waitForFunction(id => {
    const pop = document.getElementById('cvCondPop');
    return pop && !pop.hidden && pop.dataset.edgeId === id;
}, edgeId, { timeout: 4000 });
}

/* 条件浮层组件回归专用：先进入真实连线选中上下文，再直接调用组件 open。
   这不是用户入口；用户入口由连线检查器、新建数值连线和问题定位用例覆盖。 */
export async function openEdgeConditionPop(edgeId) {
  await clickEdge(edgeId);
  await waitInspectorBranch('edge', edgeId);
  const opened = await page.evaluate(async id => {
    const RTCondPop = await import('/console/routing/condpop.js');
    return RTCondPop.open(id);
  }, edgeId);
  if (!opened) throw new Error('openEdgeConditionPop(' + edgeId + ') returned false');
  await waitCondPop(edgeId);
}

export async function waitInspectorBranch(branch, id) {
  /* 检查器有未提交输入时，切换选中会先弹「放弃修改？」确认；旧用例编辑后直接
     换节点，这里在等待分支切换期间确认放弃（只在该守卫真的挡住切换时动作）。 */
  const deadline = Date.now() + 4000;
  while (Date.now() < deadline) {
    const matched = await page.evaluate(([kind, value]) => {
      const root = document.querySelector('#cvInspectorBody [data-ins-branch]');
      return !!(root && root.dataset.insBranch === kind && (!value || root.dataset.insId === value));
    }, [branch, id]);
    if (matched) return;
    const discard = page.locator('#cvConfirmModal:not([hidden]) [data-act="confirm-discard"]');
    if (await discard.count() && await discard.isVisible()) await discard.click();
    await new Promise(resolve => setTimeout(resolve, 50));
  }
  throw new Error('waitInspectorBranch(' + branch + ', ' + id + ') timed out');
}

/* 检查器页签：默认停在「连接」；旧用例需要编辑内容/运行时时先切页签。 */
export async function showInspectorTab(key) {
  const tab = page.locator(`#cvInspectorBody [data-ins-tab="${key}"]`);
  if (!(await tab.count())) return;
  if (await tab.first().getAttribute('aria-selected') === 'true') return;
  await tab.first().click();
}

/* 选项编辑区默认折叠：只有展开后才能编辑 key/label/capability；已展开时不要点回去。 */
export async function expandOptionRow(key) {
  const row = page.locator(`#cvInspectorBody [data-opt-row="${key}"]`);
  const body = row.locator('.rtc-opt-body');
  if (await body.getAttribute('hidden') !== null) {
    await row.locator('[data-opt-toggle]').click();
  }
}

export async function waitEdgeCondition(edgeId, check) {
  await waitFor(async ([id, expected]) => {
    const { app, store } = await import('/console/routing/app.js');

    const edge = app.graph.edges.find(item => item.id === id);
    if (!edge) return false;
    if (expected === null) return edge.condition === null;
    return edge.condition && Object.keys(expected).every(key => edge.condition[key] === expected[key]);

}, [edgeId, check], { timeout: 4000 });
}

export async function edgeOf(edgeId) {
  return page.evaluate(async id => {
    const { app, store } = await import('/console/routing/app.js');

    const edge = app.graph.edges.find(item => item.id === id);
    return edge ? JSON.parse(JSON.stringify(edge)) : null;

}, edgeId);
}

export async function danglingEdgeIds() {
  return page.evaluate(async () => {
    const { app, store } = await import('/console/routing/app.js');
const RTGraph = await import('/console/routing/graph.js');

    const graph = app.graph;
    return graph.edges.filter(edge => {
      const source = RTGraph.findNode(graph, edge.source);
      const target = RTGraph.findNode(graph, edge.target);
      return !source || !target ||
        !RTGraph.portOf(source, edge.source_port, graph) ||
        !RTGraph.portOf(target, edge.target_port, graph);
}).map(edge => edge.id);

});
}

export async function issueCodes() {
  return page.evaluate(async () => {
    const { app, store } = await import('/console/routing/app.js');
    return (app.issues.filter(issue => issue.level !== 'hint').map(issue => issue.code));
});
}

export async function openIssuesPanel() {
  await page.locator('#cvIssuesBtn').click();
  await page.waitForFunction(() => !document.getElementById('cvIssues').hidden);
}


/* ── Task 12 · 保存 / 启用 / dirty / 导入导出 / 校验定位 ────────────── */

/* 每个 Task 12 用例都从同一份服务端基线开始：power-priority 恢复为示例图并启用。
   管理面没有 DELETE /admin/trees/{id}，用例新建的组留在临时库里但保持未启用。 */
export async function putTree(id, payload) {
  const current = await serverTree(id);
  return api('PUT', '/admin/trees/' + encodeURIComponent(id), {
    ...payload,
    base_document_sha256: current.document_sha256,
});
}

export async function ensureBaselineTree() {
  const payload = {
    id: TREE_ID,
    name: BASELINE.name,
    /* v6：基线图固定绑定主 KEY 5（其他用例用 1..4/6..，互不冲突）。 */
    root_token_id: 5,
    timezone: BASELINE.timezone,
    sticky: BASELINE.sticky,
    root: EXAMPLE_ROOT,
    canvas: EXAMPLE.canvas
};
  /* 显式带上 bootstrap 捕获的自包含运行快照：PUT 缺省会继承该组当前 runtime，
     而「载入示例 → 保存」的用例会把用例图的 runtime 留在基线组里，
     不恢复就会让后续 tryrun/auto 打到错误端点而不是 QA mock。 */
  const runtime = BASELINE_RUNTIME || treeRuntimeFields(await serverTree(TREE_ID));
  if (runtime) Object.assign(payload, treeRuntimeFields(runtime));
  /* 先给其它启用图换掉与基线相同的主 KEY：否则下面 PUT 基线绑定会 422
     root_token_conflict（副本常继承同一主 KEY，且可能被前序用例留在启用态）。 */
  const listed = (await api('GET', '/admin/trees')).trees;
  let spare = 101;
  for (const tree of listed) {
    if (tree.id === TREE_ID || !tree.enabled) continue;
    if (tree.root_token_id === 5) {
      await bindTreeRoot(tree.id, spare);
      spare += 1;
    }
  }
  await putTree(TREE_ID, payload);
  /* 多图生命周期（Task 8）：基线组必须回到「唯一启用图 + 默认图」。
     两个端点都是幂等 no-op，顺序也合法：先 enable（第一张启用图自动默认，
     否则只追加启用图），再 set_default（把默认从其它图切回来，旧默认保持启用），
     最后停用其它启用图（此时它们都已非默认，允许直接停用）。 */
  await api('POST', '/admin/trees/' + TREE_ID + '/enable');
  await api('POST', '/admin/trees/' + TREE_ID + '/default');
  const enabledElsewhere = (await api('GET', '/admin/trees')).trees
    .filter(tree => tree.id !== TREE_ID && tree.enabled);
  for (const tree of enabledElsewhere) {
    await api('POST', '/admin/trees/' + encodeURIComponent(tree.id) + '/disable');
  }
  return (await api('GET', '/admin/trees/' + TREE_ID)).tree;
}

/* v6：副本会继承源图的主 KEY 绑定，两张图同时启用前必须换成不同主 KEY。
   这里直接走服务端 /root-token（与 UI 选择器同一端点），QA 只关心最终绑定事实。 */
export async function bindTreeRoot(id, rootTokenId) {
  const current = await serverTree(id);
  await api('PUT', '/admin/trees/' + encodeURIComponent(id) + '/root-token', {
    root_token_id: rootTokenId,
    base_document_sha256: current.document_sha256
});
}

export async function serverTree(id) {
  return (await api('GET', '/admin/trees/' + encodeURIComponent(id))).tree;
}

/* v7 复制契约（router/control/graphs.py _copy_as_draft）：POST /admin/trees/{id}/copy
   产出「待配置草稿」——停用、root_token_id=0、target 与 backends 模型全部为空。
   启用走启用级校验（target_models_required 是硬 422），所以用例要在启用副本之前
   把基线画布 + 运行快照写回草稿。主 KEY 绑定仍由调用方（bindTreeRoot / PUT
   /root-token）决定；本助手幂等：已配置的图会被同一份快照再覆盖一次。 */
export async function configureCopiedTreeAsBaseline(id) {
  const current = await serverTree(id);
  await putTree(id, {
    name: current.name,
    root_token_id: current.root_token_id,
    timezone: current.timezone,
    sticky: current.sticky,
    root: EXAMPLE_ROOT,
    canvas: EXAMPLE.canvas,
    ...treeRuntimeFields(BASELINE_RUNTIME),
  });
}

export async function draftStatus() {
  return page.evaluate(async () => {
    const { app } = await import('/console/routing/app.js');
    const badge = document.getElementById('cvLifecycle');
    return {
      kind: app.kind(),
      state: badge.dataset.state,
      text: badge.textContent.trim(),
      revision: badge.title,
      visible: !!(badge.offsetWidth || badge.offsetHeight || badge.getClientRects().length)
};
});
}

export async function dragNodeBy(nodeId, dx, dy) {
  const before = await page.evaluate(async id => {
    const { app, store } = await import('/console/routing/app.js');

    const node = app.graph.nodes.find(item => item.id === id);
    return { x: node.position.x, y: node.position.y };

}, nodeId);
  const box = await page.locator(`[data-node-id="${nodeId}"]`).first().boundingBox();
  assert.ok(box, `node not visible: ${nodeId}`);
  const start = { x: box.x + box.width / 2, y: box.y + 11 };
  await page.mouse.move(start.x, start.y);
  await page.mouse.down();
  await page.mouse.move(start.x + dx, start.y + dy, { steps: 8 });
  await page.mouse.up();
  await waitFor(async ([id, previous]) => {
    const { app, store } = await import('/console/routing/app.js');

    const node = app.graph.nodes.find(item => item.id === id);
    return node && (node.position.x !== previous.x || node.position.y !== previous.y);

}, [nodeId, before], { timeout: 4000 });
  return page.evaluate(async id => {
    const { app, store } = await import('/console/routing/app.js');

    const node = app.graph.nodes.find(item => item.id === id);
    return { x: node.position.x, y: node.position.y };

}, nodeId);
}

/* 顶栏编辑动作已全部平铺（2026-11-23 去掉了「更多」菜单）：调用方按 id 直接点，
   助手只负责把「当前生命周期本来就不提供这个动作」变成一条明确断言。 */
export async function clickCanvasAction(id) {
  const button = page.locator('#' + id);
  assert.ok(await button.isVisible(), '#' + id + ' is not offered in the current lifecycle state');
  await button.click({ timeout: 4000 });
}

export async function saveNow() {
  await clickCanvasAction('cvSave');
  await waitFor(async () => {
    const { app, store } = await import('/console/routing/app.js');
    return (app.changeKind === 'clean' && !!app.saved);
},
    null, { timeout: 8000 });
}

export async function beforeUnloadBlocked() {
  return page.evaluate(() => {
    const event = new Event('beforeunload', { cancelable: true });
    window.dispatchEvent(event);
    return event.defaultPrevented;
});
}

export async function exportViaUi() {
  const downloadPromise = page.waitForEvent('download', { timeout: 10000 });
  await clickCanvasAction('cvExport');
  const download = await downloadPromise;
  const file = await download.path();
  assert.ok(file, 'browser download has no local path');
  return { name: download.suggestedFilename(), text: fs.readFileSync(file, 'utf8') };
}

export async function setImportPayload(payload, name) {
  await page.locator('#cvImportFile').setInputFiles({
    name: name || 'graph.sr-routing-graph-v7.json',
    mimeType: 'application/json',
    buffer: Buffer.from(typeof payload === 'string' ? payload : JSON.stringify(payload))
});
}

export async function waitConfirmDialog() {
  await page.waitForSelector('#cvConfirmModal:not([hidden])', { timeout: 4000 });
  return page.locator('#cvConfirmBody').innerText();
}

export async function waitToastIncludes(fragment, timeout) {
  await page.waitForFunction(value => {
    const host = document.getElementById('cvToast');
    return !!host && host.textContent.indexOf(value) >= 0;
}, fragment, { timeout: timeout || 6000 });
}


/* ── Task 13 · 真实试算 / trace-only 回放 / 轨迹抽屉 / 波次布局 ─────── */

/* 样例输入是「文本 + 固定 now」的请求预设：断言用 fixture 的文本/时间，
   但答案永远从实时 /admin/try 读，QA 不把 fixture answers 传给页面。 */
export const TRY_SAMPLES = FIXTURE.scenarios.map(scenario => ({
  id: scenario.id,
  name: scenario.name,
  text: scenario.text,
  now: scenario.now
}));

export async function prepareTryCanvas() {
  await ensureBaselineTree();
  await openCanvas();
  const treeId = await page.evaluate(async () => {
    const { app, store } = await import('/console/routing/app.js');
    return (app.treeId);
});
  if (treeId !== TREE_ID) {
    await page.evaluate(async id => {
    const { app, store } = await import('/console/routing/app.js');
    return (app.selectTree(id));
}, TREE_ID);
    await waitFor(async id => {
    const { app, store } = await import('/console/routing/app.js');
    return (app.treeId === id && app.booted);
},
      TREE_ID, { timeout: 10000 });
}
  await waitFor(async () => {
    const { app, store } = await import('/console/routing/app.js');
    return (app && !app.tryRunning);
});
}

export async function waitTryResult(expected) {
  await waitFor(async want => {
    const { app, store } = await import('/console/routing/app.js');

    const replay = app.replay;
    if (!replay || app.tryRunning) return false;
    if (!want) return true;
    if (want.text != null && replay.text !== want.text) return false;
    if (want.now !== undefined && (replay.now || null) !== want.now) return false;
    return true;

}, expected || null, { timeout: 15000 });
}

export async function runTrySample(index) {
  const sample = TRY_SAMPLES[index];
  assert.ok(sample, `missing scenario fixture at index ${index}`);
  await page.locator(`[data-try-sample="${index}"]`).click();
  await waitTryResult({ text: sample.text, now: sample.now });
  return sample;
}

export async function runTryManual(text) {
  await page.locator('#cvTryInput').fill(text);
  await page.locator('#cvTryRun').click();
  await waitTryResult({ text: text });
}

/* 一次性读取回放数据 + 卡片/边/结论/抽屉的 DOM 状态；所有断言都基于
   页面公开状态（App.replay / data-* / class），不猜内部实现。 */
export async function trySnapshot() {
  return page.evaluate(async () => {
    const { app, store } = await import('/console/routing/app.js');

    const replay = app.replay;
    if (!replay) return null;
    const nodeEl = id => document.querySelector(`#cvNodes [data-node-id="${id}"]`);
    const textOf = (el, sel) => {
      if (!el) return '';
      const target = el.querySelector(sel);
      return target ? target.textContent.replace(/\s+/g, ' ').trim() : '';
};
    const nodeInfo = id => {
      const el = nodeEl(id);
      if (!el) return null;
      const live = {};
      Array.prototype.forEach.call(el.querySelectorAll('[data-live]'), item => {
        live[item.dataset.live] = item.textContent.trim();
});
      return {
        replay: el.dataset.replay || '',
        replayKind: el.dataset.replayKind || '',
        classes: el.className,
        state: textOf(el, '.rtc-card-h [data-live="state"]'),
        foot: textOf(el, '.rtc-tfoot [data-live="state"]'),
        gate: textOf(el, '.rtc-gate'),
        selectedOptions: Array.prototype.map.call(el.querySelectorAll('.rtc-opt.is-sel'),
          row => row.dataset.optkey),
        keywordClasses: Array.prototype.map.call(el.querySelectorAll('.rtc-kw'),
          chip => chip.className),
        live: live
};
};
    const slotInfo = (nodeId, port) => {
      const row = document.querySelector(
        `#cvNodes [data-node-id="${nodeId}"] .rtc-slot[data-slot="${port}"]`);
      if (!row) return null;
      const live = row.querySelector('.rtc-live');
      return {
        classes: row.className,
        status: row.dataset.status || '',
        edge: row.dataset.edge || '',
        live: live ? live.textContent.trim() : ''
};
};
    const edges = {};
    Array.prototype.forEach.call(document.querySelectorAll('#cvEdges path.rtc-edge'), path => {
      edges[path.dataset.edgeId] = path.className.baseVal;
});
    return {
      id: replay.id,
      text: replay.text,
      now: replay.now,
      final: replay.final ? {
        target_id: replay.final.target_id,
        kind: replay.final.kind,
        selection_reason: replay.final.selection_reason,
        model: replay.final.model,
        priority: replay.final.priority,
        candidates: replay.final.candidates
} : null,
      waves: replay.waves.map(wave => ({
        wave: wave.wave,
        questions: wave.questions,
        duration_ms: wave.duration_ms,
        failed: wave.failed,
        error: wave.error
})),
      nodeStates: replay.nodeStates,
      edgeStates: replay.edgeStates,
      candidates: replay.candidates,
      nodes: {
        start: nodeInfo('start'),
        capability: nodeInfo('capability'),
        domain: nodeInfo('domain'),
        clarify: nodeInfo('clarify'),
        'and-power': nodeInfo('and-power'),
        'or-ctx': nodeInfo('or-ctx'),
        'and-follow': nodeInfo('and-follow'),
        'cond-text': nodeInfo('cond-text'),
        'cond-peak': nodeInfo('cond-peak'),
        'power-target': nodeInfo('power-target'),
        'strong-target': nodeInfo('strong-target'),
        'deep-target': nodeInfo('deep-target'),
        'standard-target': nodeInfo('standard-target'),
        'light-target': nodeInfo('light-target')
},
      slots: {
        andPowerIn1: slotInfo('and-power', 'in_1'),
        andPowerIn2: slotInfo('and-power', 'in_2'),
        deepIn1: slotInfo('deep-target', 'in_1'),
        clarifyIn1: slotInfo('clarify', 'in_1'),
        powerIn1: slotInfo('power-target', 'in_1'),
        lightIn1: slotInfo('light-target', 'in_1')
},
      edges: edges,
      svgReplay: document.getElementById('cvEdges').classList.contains('is-replay'),
      resultHidden: document.getElementById('cvTryResult').hidden,
      resultText: document.getElementById('cvTryResult').textContent.replace(/\s+/g, ' ').trim(),
      resultFinal: document.getElementById('cvTryResult').dataset.final || '',
      resultKind: document.getElementById('cvTryResult').dataset.kind || '',
      running: app.tryRunning,
      runDisabled: document.getElementById('cvTryRun').disabled,
      topRunDisabled: document.getElementById('cvTryBtn').disabled,
      palCollapsed: document.getElementById('cvPalette').classList.contains('is-collapsed'),
      inspCollapsed: document.getElementById('cvInspector').classList.contains('is-collapsed')
};

});
}

export function assertIncludes(haystack, needle, message) {
  assert.ok(String(haystack).indexOf(needle) >= 0,
    `${message || 'missing text'} (wanted ${JSON.stringify(needle)} in ${JSON.stringify(String(haystack).slice(0, 400))})`);
}


/* ── 启动 / 清理 ────────────────────────────────────────────────────── */

let teardownPromise = null;

async function teardown() {
  if (!teardownPromise) {
    teardownPromise = (async () => {
      if (browser) {
        try { await browser.close(); } catch { /* ignore */ }
        browser = null;
}
      await stopRouter();
      await stopKernel();
      if (mockServer) {
        await new Promise(resolve => mockServer.close(resolve));
        mockServer = null;
}
      if (tempDir) {
        await fsp.rm(tempDir, { recursive: true, force: true });
        tempDir = '';
}
})();
}
  return teardownPromise;
}

function installSignalHandlers() {
  let shuttingDown = false;
  const handle = signal => {
    if (shuttingDown) return;
    shuttingDown = true;
    console.error(`\n[console-qa] ${signal} received, tearing down ...`);
    teardown()
      .catch(error => console.error(error && error.stack ? error.stack : error))
      .finally(() => process.exit(1));
};
  process.once('SIGINT', () => handle('SIGINT'));
  process.once('SIGTERM', () => handle('SIGTERM'));
}

let started = false;

/* 页面模块可单独执行：node scripts/console_qa/<page>.mjs 会走到这里；
   全量入口 main() 也复用同一函数，保证只有一套启动/清理路径。 */
export async function runRegisteredCases() {
  if (started) return;
  started = true;
  installSignalHandlers();
  try {
    /* 仓库 router.db 指纹必须在任何服务启动之前捕获（外围只允许写 tempDir）。 */
    repoDbFingerprint = repoDbSignature();
    /* JEV 凭据不再来自进程环境变量：它们由 Core 按目录 token_id 向 QA mock
       的 token-factory 取回（见 startMock 的 /api/v1/api-gateway/token*）。 */
    mockServer = await startMock();
    tempDir = await fsp.mkdtemp(path.join(os.tmpdir(), 'rt-console-qa-'));
    kernelPort = await freePort();
    /* 内核配置里的日志接收 URL 需要外围内部端口，因此先分配端口再启动内核。 */
    routerPort = await freePort();
    internalPort = await freePort();
    while (internalPort === routerPort || internalPort === kernelPort) {
      internalPort = await freePort();
    }
    routerBase = `http://127.0.0.1:${routerPort}`;
    await startKernel(kernelPort);
    await startRouter(routerPort);
    /* 登录必需的界面：bootstrap 之前先登录一次，qaToken 供全部 api() 调用使用。 */
    qaToken = await qaLogin();
    await bootstrap();
    await startBrowser();
    await seedBrowserSession();
    await runChecks();
  } finally {
    await teardown();
  }
}

export async function runIfMain(metaUrl) {
  const invoked = process.argv[1] && path.resolve(process.argv[1]) === fileURLToPath(metaUrl);
  if (!invoked) return;
  console.log(`[console-qa] registered cases: ${checks.length}`);
  /* 独立执行时注册器为空 = 这个模块什么都没跑；此时启动服务再打印
     ALL PASS (0) 只会伪装成通过，直接报错并以非 0 退出。 */
  if (!checks.length) {
    console.error(`[console-qa] no cases registered for ${path.basename(fileURLToPath(metaUrl))};` +
      ' refusing to report ALL PASS (0) for an empty run');
    process.exitCode = 1;
    return;
  }
  try {
    await runRegisteredCases();
} catch (error) {
    console.error(error && error.stack ? error.stack : error);
    process.exitCode = 1;
}
}

async function main() {
  /* 静态 import 会先于本文件执行（页面模块又反向 import 本文件的注册器），
     因此页面模块在 main 里动态加载，确保基座初始化完成后再注册用例。 */
  await import('./console_qa/canvas.mjs');
  await import('./console_qa/inspector.mjs');
  await import('./console_qa/tryrun.mjs');
  await import('./console_qa/logs.mjs');
  await import('./console_qa/jev.mjs');
  await import('./console_qa/models.mjs');
  await import('./console_qa/testchat.mjs');
  await import('./console_qa/overview.mjs');
  await import('./console_qa/decisions.mjs');
  await import('./console_qa/embed.mjs');
  console.log(`[console-qa] registered cases: ${checks.length}`);
  await runRegisteredCases();
}

const invokedDirectly = process.argv[1] && path.resolve(process.argv[1]) === fileURLToPath(import.meta.url);
if (invokedDirectly) {
  main().catch(error => {
    console.error(error && error.stack ? error.stack : error);
    process.exitCode = 1;
});
}
