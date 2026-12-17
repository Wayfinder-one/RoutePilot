/* RTTryRun · 真实草稿试算 / 画布回放 / 按波次整理（规格 §6.8 / §6.9）
   ------------------------------------------------------------------
   回放唯一数据源：POST /admin/try 返回的 trace（§3.9）。trace → 回放模型由
   replay.js 的纯函数 rebuild() 负责（不读 app/deps、不碰 DOM）；本模块只保留
   请求锁、API 调用、DOM 绘制与结果面板。卡片回写走 cards.js 已有的 data-live /
   data-slot / data-edge 契约；边回写走 canvas.js 的 edgeEl() + class。试算只展示
   画布回放与结论，不再有执行轨迹抽屉；决策回放复用同一套 rebuild()/apply()，
   通过 ``readOnly`` 关闭重跑/清除/整理。

   ES module：app.js 装配时调用 configureTryRun({ store, getKit, getBooted,
   change, toast, render, collapsePanels, updateToolbar, readOnly })；运行锁写回
   Store，回放结果由 current() 暴露给装配层重绘。
   ------------------------------------------------------------------ */
import * as RTGraph from './graph.js';
import * as RTSchema from './runtime-schema.js';
import {
  rebuild,
  errorPathEdges,
  finalEdgeIds,
  edgeWaveOf,
  waveStepOf,
} from './replay.js';
import { api, apiErrText } from '../api.js';
import { t, tf } from '../i18n.js';
import { escape as esc, nodeName as nodeNameOf } from './cards.js';
import { close as closeCondition, conditionLabel, conditionText, isOpen as isCondPopOpen } from './condpop.js';
import { REQUEST_FACT_DEFINITIONS, completeRequestFacts } from './request-facts.js';

let deps = null;
export function configureTryRun(next) { deps = next || null; }
const storeNow = () => (deps && deps.store ? deps.store : null);
const graphNow = () => (storeNow() ? storeNow().graph : null);
const treeNow = () => (storeNow() ? storeNow().tree : null);
const kitNow = () => (deps && typeof deps.getKit === 'function' ? deps.getKit() : null);
const isBootedNow = () => !!(deps && typeof deps.getBooted === 'function' && deps.getBooted());
const renderNow = () => { if (deps && typeof deps.render === 'function') deps.render(); };
const toastNow = (message, tone) => { if (deps && typeof deps.toast === 'function') deps.toast(message, tone); };
const updateToolbarNow = () => { if (deps && typeof deps.updateToolbar === 'function') deps.updateToolbar(); };
/* 决策回放：只回放，不提供重跑/清除/整理等写入口。 */
const isReadOnly = () => !!(deps && deps.readOnly);
const byId = id => document.getElementById(id);
/* 画布上节点用中文显示名；抽屉里同样显示名称，原始 id 留在 tooltip。 */
const nodeName = id => {
  const graph = graphNow();
  const node = graph ? RTGraph.findNode(graph, id) : null;
  return node ? nodeNameOf(node, graph) : (id || '—');
};
const clone = value => (value == null ? value : JSON.parse(JSON.stringify(value)));

/* 五个样例 = 文本 + 固定 now。文本与 tests/fixtures/graph_scenarios.json 完全一致，
   now 取场景值，保证任意时刻运行都可复现；答案仍只来自实时 /admin/try。 */
const SAMPLES = [
  { labelKey: 'cv.trySample1', text: '10kV 线路跳闸，请安排抢修工单并做故障定位。', now: '2026-11-02T12:00:00+08:00' },
  { labelKey: 'cv.trySample2', text: '把这段话翻译成英文：设备巡检完成。', now: '2026-11-02T23:30:00+08:00' },
  { labelKey: 'cv.trySample3', text: '帮我生成一份抢修工单模板。', now: '2026-11-02T09:00:00+08:00' },
  { labelKey: 'cv.trySample4', text: '停电了，但我不确定该找谁处理。', now: '2026-11-02T12:00:00+08:00' },
  { labelKey: 'cv.trySample5', text: '帮我写一份月度运维总结。', now: '2026-11-02T23:30:00+08:00' }
];

const NODE_STATE_CLASSES = ['is-replay', 'is-dim', 'is-final', 'is-cand', 'is-fail',
  'is-fallback', 'is-unknown'];
const SLOT_STATE_CLASSES = ['is-true', 'is-false', 'is-unknown', 'is-invalid', 'is-error-path'];
const EDGE_STATE_CLASSES = ['is-true', 'is-false', 'is-unknown', 'is-invalid', 'is-error-path'];

const KIND_KEYS = {
  target: 'cv.tryKind.target', otherwise: 'cv.tryKind.fallback',
  error_fallback: 'cv.tryKind.fallback', sticky: 'cv.tryKind.sticky'
};

/* runtime_mismatch 的资源类型 → i18n 文案键（字面量键便于 i18n 死键检查）。
   JSON 目录没有模型目录（模型不比较），因此不再有 model 条目。 */
const MISMATCH_KIND_KEYS = {
  provider: 'cv.tryMismatchKind.provider',
  jev: 'cv.tryMismatchKind.jev',
  jev_window: 'cv.tryMismatchKind.jevWindow',
  period: 'cv.tryMismatchKind.period'
};

/* 目录相关提示的 code：逐字段漂移行。只是 hint，必须可见但绝不能把试算
   变成失败态。 */
const MISMATCH_CODES = new Set(['runtime_mismatch']);

let state = null;        /* 最近一次回放（与 App.replay 同一对象） */
let lastRun = null;      /* {text, now, requestFacts} 供「重跑」复用固定 now 与事实快照 */
let runSeq = 0;
let bound = false;
let waveLayout = null;   /* 最近一次按波次整理的列信息（未触发列头用） */
let waveHeader = null;

/* ── 格式 ─────────────────────────────────────────────────────── */
function num(value) {
  if (typeof value !== 'number' || !isFinite(value)) return String(value);
  return String(Math.round(value * 1000) / 1000);
}

function numOrDash(value) {
  return value === undefined || value === null ? '—' : num(value);
}

function ms(value) {
  const number = Number(value);
  return (isFinite(number) ? Math.round(number) : 0) + ' ms';
}

function rawText(raw) {
  if (raw === null || raw === undefined) return t('cv.tryUnknown');
  if (typeof raw === 'boolean') return String(raw);
  if (typeof raw === 'number') return num(raw);
  return String(raw);
}

function statusText(status) {
  if (status === 'unknown') return t('cv.tryUnknown');
  if (status === 'invalid') return t('cv.tryInvalid');
  return status;
}

function slotLine(slot) {
  const graph = graphNow();
  const edge = graph && (graph.edges || []).find(item => item && item.id === slot.edge_id);
  const label = edge
    ? conditionText(edge, graph)
    : conditionLabel(slot.condition, { start: false });
  const pieces = [rawText(slot.raw)];
  if (slot.condition !== undefined && slot.condition !== null) pieces.push(label);
  else if (typeof slot.raw === 'boolean') pieces.push(label);
  pieces.push('→', statusText(slot.status));
  /* 开始节点的默认边没有条件文案（label 为空）：不要留下空片段和双空格。 */
  return pieces.filter(piece => piece !== '').join(' ');
}

/* ── 卡片 / 边回写 ────────────────────────────────────────────── */
function findNodeEl(nodeId) {
  const layer = byId('cvNodes');
  if (!layer) return null;
  const all = layer.querySelectorAll('[data-node-id]');
  for (let index = 0; index < all.length; index += 1) {
    if (all[index].dataset.nodeId === nodeId) return all[index];
  }
  return null;
}

function findSlotEl(nodeId, portId) {
  const node = findNodeEl(nodeId);
  if (!node) return null;
  const rows = node.querySelectorAll('.rtc-slot[data-slot]');
  for (let index = 0; index < rows.length; index += 1) {
    if (rows[index].dataset.slot === portId) return rows[index];
  }
  return null;
}

function liveEl(scope, name) {
  if (!scope) return null;
  const all = scope.querySelectorAll('[data-live]');
  for (let index = 0; index < all.length; index += 1) {
    if (all[index].dataset.live === name) return all[index];
  }
  return null;
}

function setLive(scope, name, text) {
  const el = liveEl(scope, name);
  if (el) el.textContent = text;
}

function markNode(el, mode, classes) {
  el.dataset.replay = mode;
  (classes || []).forEach(name => el.classList.add(name));
}

function removeReplayClasses() {
  const layer = byId('cvNodes');
  if (layer) {
    const nodes = layer.querySelectorAll('[data-node-id]');
    for (let index = 0; index < nodes.length; index += 1) {
      const el = nodes[index];
      NODE_STATE_CLASSES.forEach(name => el.classList.remove(name));
      delete el.dataset.replay;
      delete el.dataset.replayKind;
      delete el.dataset.wave;
      const slots = el.querySelectorAll('.rtc-slot[data-slot]');
      for (let slotIndex = 0; slotIndex < slots.length; slotIndex += 1) {
        SLOT_STATE_CLASSES.forEach(name => slots[slotIndex].classList.remove(name));
        delete slots[slotIndex].dataset.status;
      }
      const gates = el.querySelectorAll('.rtc-gate');
      for (let gateIndex = 0; gateIndex < gates.length; gateIndex += 1) {
        gates[gateIndex].textContent = '';
        gates[gateIndex].classList.remove('is-ok', 'is-false', 'is-unk');
      }
      const selected = el.querySelectorAll('.rtc-opt.is-sel');
      for (let optIndex = 0; optIndex < selected.length; optIndex += 1) selected[optIndex].classList.remove('is-sel');
      /* Agent（实验）答案位同样必须复位：无图事件的回放只清样式不重绘卡片，
         上一次的是/否 不能残留成这一次的结果。 */
      const agentRows = el.querySelectorAll('.rtc-sump[data-agent]');
      for (let rowIndex = 0; rowIndex < agentRows.length; rowIndex += 1) {
        agentRows[rowIndex].classList.remove('is-sel');
      }
      const agentResult = el.querySelector('[data-live="agent"]');
      if (agentResult) agentResult.textContent = '—';
      const keywords = el.querySelectorAll('.rtc-kw');
      for (let kwIndex = 0; kwIndex < keywords.length; kwIndex += 1) {
        keywords[kwIndex].classList.remove('is-hit', 'is-miss');
      }
    }
  }
  const svg = byId('cvEdges');
  if (svg) {
    svg.classList.remove('is-replay');
    const paths = svg.querySelectorAll('path.rtc-edge');
    for (let index = 0; index < paths.length; index += 1) {
      EDGE_STATE_CLASSES.forEach(name => paths[index].classList.remove(name));
      /* final 边的绿色是独立 class：不清它会从一次 final 回放漏进无图事件快照。 */
      paths[index].classList.remove('is-final-edge');
      delete paths[index].dataset.status;
      delete paths[index].dataset.step;
    }
  }
}

/* Agent（实验，spec §8.3）答案只来自持久化 question 事件的机器字段：
   selected（yes/no）优先，其次互补布尔端口。绝不从 request_facts、事实复选框或
   请求文本推导，也不把失败/缺答案编造成「否」。 */
function agentAnswerOf(nodeState) {
  if (!nodeState) return null;
  if (nodeState.selected === 'yes' || nodeState.selected === 'no') return nodeState.selected;
  const ports = nodeState.ports;
  if (ports && typeof ports.yes === 'boolean') return ports.yes ? 'yes' : 'no';
  return null;
}

/* 卡片回写：选中的 是/否 行高亮 + 结果位显示「答案 · P(yes)」。
   隐私边界：只展示答案标签、概率、margin 与耗时，绝不出现工具名/参数/结果/路径。 */
function paintAgent(el, nodeState, done) {
  const rows = el.querySelectorAll('.rtc-sump[data-agent]');
  for (let index = 0; index < rows.length; index += 1) rows[index].classList.remove('is-sel');
  const answer = done ? agentAnswerOf(nodeState) : null;
  if (!answer) {
    /* 失败波次走上面的 is-fail 呈现；未触发/缺答案只留占位，不显示任何是/否。 */
    setLive(el, 'agent', done ? t('cv.tryUnknown') : '—');
    return;
  }
  const row = el.querySelector('.rtc-sump[data-agent="' + answer + '"]');
  if (row) row.classList.add('is-sel');
  let probability = nodeState.noul;
  if (probability == null && nodeState.ports && typeof nodeState.ports.yes === 'number') {
    probability = nodeState.ports.yes;
  }
  setLive(el, 'agent',
    t(answer === 'yes' ? 'cv.card.agentYes' : 'cv.card.agentNo') +
    ' · P(yes) ' + numOrDash(probability));
}

function paintQuestion(el, node, nodeState) {
  const done = nodeState.status === 'done';
  if (nodeState.status === 'failed') markNode(el, 'failed', ['is-fail']);
  else if (!done) markNode(el, 'not-triggered', ['is-dim']);
  else markNode(el, 'done');
  setLive(el, 'state', done
    ? tf('cv.tryReturned', { n: nodeState.wave })
    : (nodeState.status === 'failed' ? t('cv.tryFailedShort') : t('cv.tryNotTriggered')));
  if (done && nodeState.wave !== null && nodeState.wave !== undefined) el.dataset.wave = String(nodeState.wave);
  else delete el.dataset.wave;
  if (node.question_type === 'choice') {
    const options = el.querySelectorAll('.rtc-opt');
    for (let index = 0; index < options.length; index += 1) {
      const option = options[index];
      const key = option.dataset.optkey;
      const selected = done && nodeState.ports && nodeState.ports['selected.' + key] === true;
      option.classList.toggle('is-sel', !!selected);
      const probability = done && nodeState.ports ? nodeState.ports['prob.' + key] : undefined;
      setLive(option, 'prob.' + key, probability === undefined ? '—' : num(probability));
    }
  } else if (node.question_type === 'agent') {
    /* Agent（实验）：在 noul 数值分支之前分流——端口是互补布尔，没有 P(yes)/P(no)。 */
    paintAgent(el, nodeState, done);
  } else if (node.question_type === 'noul') {
    setLive(el, 'yes', done && nodeState.ports ? numOrDash(nodeState.ports.yes) : '—');
    setLive(el, 'no', done && nodeState.ports ? numOrDash(nodeState.ports.no) : '—');
  } else {
    setLive(el, 'value', done && nodeState.ports ? numOrDash(nodeState.ports.value) : '—');
  }
}

function paintLogic(el, nodeState) {
  const gate = el.querySelector('.rtc-gate');
  const done = nodeState.status === 'done';
  markNode(el, done ? 'done' : 'unknown');
  if (!gate) return;
  gate.classList.remove('is-ok', 'is-false', 'is-unk');
  if (done) {
    gate.textContent = String(nodeState.value);
    gate.classList.add(nodeState.value ? 'is-ok' : 'is-false');
  } else {
    gate.textContent = t('cv.tryUnknown');
    gate.classList.add('is-unk');
  }
}

function paintCondition(el, nodeState) {
  const value = nodeState.ports ? nodeState.ports.out : undefined;
  const mode = value === true ? 'hit' : value === false ? 'miss' : 'unknown';
  markNode(el, mode, value === true ? ['is-replay'] : value === false ? [] : ['is-unknown']);
  setLive(el, 'state', value === true ? t('cv.tryHit') : value === false ? t('cv.tryMiss') : t('cv.tryNotRun'));
  const keywords = el.querySelectorAll('.rtc-kw');
  for (let index = 0; index < keywords.length; index += 1) {
    keywords[index].classList.toggle('is-hit', value === true);
    keywords[index].classList.toggle('is-miss', value === false);
  }
}

function paintTarget(el, nodeState) {
  let mode = 'not-triggered';
  const classes = [];
  if (nodeState.final) {
    mode = nodeState.kind === 'error_fallback' ? 'fallback' : 'final';
    classes.push(nodeState.kind === 'error_fallback' ? 'is-fallback' : 'is-final');
  } else if (nodeState.candidate) {
    mode = 'candidate';
    classes.push('is-cand');
  } else {
    classes.push('is-dim');
  }
  markNode(el, mode, classes);
  if (nodeState.kind) el.dataset.replayKind = nodeState.kind;
  const foot = el.querySelector('.rtc-tfoot [data-live="state"]') || el.querySelector('.rtc-tstate');
  if (!foot) return;
  if (nodeState.final) {
    foot.textContent = nodeState.kind === 'error_fallback'
      ? tf('cv.tryFallbackPick', { priority: nodeState.priority })
      : tf('cv.tryFinalPick', { priority: nodeState.priority });
  } else if (nodeState.candidate) {
    foot.textContent = tf('cv.tryCandidate', { priority: nodeState.priority });
  } else {
    foot.textContent = t('cv.tryNotInRun');
  }
}

function paintStart(el) {
  markNode(el, 'done');
  setLive(el, 'state', 'true');
}

function paintSlots(replay, graph) {
  const errorEdges = errorPathEdges(replay);
  (graph.edges || []).forEach(edge => {
    const row = findSlotEl(edge.target, edge.target_port);
    if (!row) return;
    const edgeState = replay.edgeStates[edge.id];
    const status = edgeState ? edgeState.status : 'unknown';
    row.dataset.status = status;
    row.dataset.edge = edge.id;
    row.classList.remove.apply(row.classList, SLOT_STATE_CLASSES);
    row.classList.add('is-' + (status === 'true' ? 'true' : status === 'false' ? 'false'
      : status === 'invalid' ? 'invalid' : 'unknown'));
    /* 回退目标的入边槽位与 SVG 边一起走整链琥珀。 */
    if (errorEdges.indexOf(edge.id) >= 0) row.classList.add('is-error-path');
    const live = row.querySelector('.rtc-live');
    if (live) {
      live.textContent = edgeState
        ? rawText(edgeState.raw) + ' → ' + statusText(edgeState.status)
        : t('cv.tryUnknown');
    }
    row.title = edgeState ? slotLine(edgeState) : t('cv.tryUnknown');
  });
}

function paintEdges(replay, graph) {
  const svg = byId('cvEdges');
  if (svg) svg.classList.add('is-replay');
  const kit = kitNow();
  const errorEdges = errorPathEdges(replay);
  const finalEdges = finalEdgeIds(replay, graph);
  (graph.edges || []).forEach(edge => {
    const path = kit && kit.edgeEl ? kit.edgeEl(edge.id) : null;
    if (!path) return;
    const edgeState = replay.edgeStates[edge.id];
    const status = edgeState ? edgeState.status : 'unknown';
    EDGE_STATE_CLASSES.forEach(name => path.classList.remove(name));
    path.classList.remove('is-final-edge');
    delete path.dataset.step;
    path.classList.add('is-' + (status === 'true' ? 'true' : status === 'false' ? 'false'
      : status === 'invalid' ? 'invalid' : 'unknown'));
    path.dataset.status = status;
    if (status === 'true') path.dataset.step = String(waveStepOf(replay, edgeWaveOf(edgeState)));
    if (finalEdges[edge.id]) path.classList.add('is-final-edge');
    if (errorEdges.indexOf(edge.id) >= 0) path.classList.add('is-error-path');
  });
}

function apply(replay) {
  state = replay;
  if (!replay) {
    renderResult(null);
    return;
  }
  const graph = graphNow();
  if (graph) {
    /* 先清旧回放样式：无图事件时只保留静态图，绝不能继承上一次回放的涂色。 */
    removeReplayClasses();
    if (replay.hasGraphEvents) {
      (graph.nodes || []).forEach(node => {
        const el = findNodeEl(node.id);
        if (!el) return;
        const nodeState = replay.nodeStates[node.id] || { status: 'not-triggered', ports: null };
        el.classList.add('is-replay');
        /* 波次也写在卡片上：类型色条在回放时让位给链路色阶（目标卡保持类型色，
           最终命中由 is-final 单独着色）。 */
        if (node.type !== 'target' && nodeState.status !== 'not-triggered' &&
          nodeState.wave !== null && nodeState.wave !== undefined) {
          el.dataset.wave = String(nodeState.wave);
        } else if (node.type !== 'question') {
          delete el.dataset.wave;
        }
        if (node.type === 'start') paintStart(el);
        else if (node.type === 'question') paintQuestion(el, node, nodeState);
        else if (node.type === 'logic') paintLogic(el, nodeState);
        else if (node.type === 'condition') paintCondition(el, nodeState);
        else if (node.type === 'target') paintTarget(el, nodeState);
      });
      paintSlots(replay, graph);
      paintEdges(replay, graph);
    }
  }
  renderResult(replay);
}

/* ── 结论 / HUD / 抽屉 DOM ────────────────────────────────────── */
function totalDuration(replay) {
  return replay.waves.reduce((sum, wave) => sum + (Number(wave.duration_ms) || 0), 0);
}

function finalKindLabel(replay) {
  const kind = replay.final.sticky_hit ? 'sticky' : replay.final.kind;
  return t(KIND_KEYS[kind] || KIND_KEYS.target);
}

/* 候选比较脚注：把「谁赢、为什么」写成一句人话；优先级数字大者优先，所以用 > 不用 <。 */
function candidateNote(replay) {
  const final = replay.final;
  if (final.kind === 'error_fallback') {
    const failed = replay.waves.find(wave => wave.failed);
    return t('cv.tryErrorPath') + (failed && failed.error ? ' · ' + failed.error : '');
  }
  if (final.kind === 'otherwise') return t('cv.tryFallbackReason');
  if (final.candidates.length > 1) {
    const winner = final.candidates.find(candidate => candidate.target_id === final.target_id) || final.candidates[0];
    const rival = final.candidates.find(candidate => candidate.target_id !== final.target_id) || final.candidates[1];
    if (!rival) {
      return tf('cv.tryUniqueTarget', {
        target: nodeName(final.target_id), priority: final.priority
      });
    }
    if (winner.priority === rival.priority) {
      return tf('cv.tryPriorityTie', {
        priority: winner.priority, winner: nodeName(winner.target_id)
      });
    }
    return tf('cv.tryPriorityWin', {
      winner: winner.target_id, priority: winner.priority,
      rival: rival.target_id, rivalPriority: rival.priority
    });
  }
  return tf('cv.tryUniqueTarget', {
    target: nodeName(final.target_id), priority: final.priority
  });
}

function factHTML(labelKey, value) {
  return '<span class="rtc-try-fact"><i>' + esc(t(labelKey)) + '</i><b>' + esc(value) + '</b></span>';
}

/* 画布快照与全局 JSON 目录的差异只是 hint：展示资源/字段与两侧值，
   绝不把它升级为运行失败或重跑语义。值可能很长（instructions/state_template/
   大 profile），单行只展示截断预览；完整值不进 DOM，避免撑爆提示行。 */
const MISMATCH_VALUE_MAX = 120;

function mismatchValue(value) {
  if (value === null || value === undefined) return '—';
  if (typeof value === 'object') {
    try { return JSON.stringify(value); } catch (error) { return String(value); }
  }
  return rawText(value);
}

function mismatchPreview(value) {
  const text = mismatchValue(value);
  return text.length <= MISMATCH_VALUE_MAX
    ? text
    : text.slice(0, MISMATCH_VALUE_MAX - 1) + '…';
}

function mismatchKind(params) {
  const kindKey = MISMATCH_KIND_KEYS[params.resource];
  return kindKey ? t(kindKey) : String(params.resource || '');
}

/* 目录提示行：params 形状由后端 consistency._hint 决定
   （resource/id/field/canvas/catalog）。 */
function mismatchRow(item) {
  const params = item.params || {};
  const line = tf('cv.tryMismatchLine', {
    kind: mismatchKind(params), id: params.id || '', field: params.field || ''
  });
  const values = tf('cv.tryMismatchValues', {
    canvas: mismatchPreview(params.canvas),
    catalog: mismatchPreview(params.catalog)
  });
  return '<div class="rtc-try-cmp"><span class="rtc-try-note is-warn">' +
    esc(line) + ' · ' + esc(values) + '</span></div>';
}

function mismatchHTML(replay) {
  const warnings = Array.isArray(replay.warnings) ? replay.warnings : [];
  const hints = warnings.filter(item => item && MISMATCH_CODES.has(item.code));
  if (!hints.length) return '';
  return '<div class="rtc-try-mismatch" data-runtime-mismatch="' + hints.length + '">' +
    '<div class="rtc-try-cmp"><span class="rtc-try-cmp-l">' +
      esc(t('cv.tryMismatchTitle')) + '</span></div>' +
    hints.map(mismatchRow).join('') + '</div>';
}

function candidateChips(final) {
  if (!final.candidates.length) {
    return '<span class="rtc-try-none">' + esc(t('cv.tryNoCandidates')) + '</span>' +
      '<span class="rtc-try-op">→</span>' +
      '<span class="rtc-try-pick">' + esc(t('cv.tryFallback')) + ' ' +
        esc(nodeName(final.target_id)) + '</span>';
  }
  return final.candidates.map((candidate, index) => {
    const win = candidate.target_id === final.target_id;
    return (index ? '<span class="rtc-try-op">›</span>' : '') +
      '<span class="rtc-try-cand' + (win ? ' is-win' : '') + '"' +
      ' data-candidate="' + esc(candidate.target_id) + '" data-priority="' + esc(candidate.priority) + '"' +
      ' title="' + esc(candidate.target_id) + '">' +
      esc(nodeName(candidate.target_id)) + '<i>p' + esc(candidate.priority) + '</i>' +
      (win ? '<em>' + esc(t('cv.tryWin')) + '</em>' : '') +
      '</span>';
  }).join('');
}

function renderResult(replay) {
  const host = byId('cvTryResult');
  if (!host) return;
  if (!replay || (!replay.final && !replay.error)) {
    host.hidden = true;
    host.innerHTML = '';
    delete host.dataset.final;
    delete host.dataset.kind;
    delete host.dataset.selection;
    delete host.dataset.error;
    delete host.dataset.tree;
    return;
  }
  /* error 与 final 独立维护：后续调度/上游失败既不清除 final，也不被 final 掩盖。 */
  if (replay.error) host.dataset.error = 'routing_error';
  else delete host.dataset.error;
  if (!replay.final) {
    /* 无 final 的失败回放：只读失败结论，不显示候选/优先级/波次等成功语义。 */
    const error = replay.error;
    host.hidden = false;
    delete host.dataset.final;
    host.dataset.kind = 'routing_error';
    host.dataset.selection = 'routing_error';
    /* 失败回放也带基线图 id：避免 dataset.tree 停在上一次成功回放的旧值。 */
    host.dataset.tree = replay.treeId || '';
    host.innerHTML =
      '<div class="rtc-try-res-h">' +
        '<span class="rtc-try-kind is-fb">' + esc(t('cv.tryRoutingFailed')) + '</span>' +
        '<span class="rtc-try-lbl">' + esc(t('cv.tryFinal')) + '</span>' +
        '<b class="rtc-try-final">' + esc(error.error_class || t('cv.tryUnknown')) + '</b>' +
        (error.stage ? '<span class="rtc-try-id">' + esc(error.stage) + '</span>' : '') +
        '<span class="rtc-try-acts">' +
          (isReadOnly() ? '' :
            '<button type="button" class="btn sm" id="cvTryRerun" data-try-act="rerun">' +
              esc(t('cv.tryRerun')) + '</button>' +
            '<button type="button" class="btn sm" id="cvTryClear" data-try-act="clear">' +
              esc(t('cv.tryClear')) + '</button>') +
        '</span>' +
      '</div>' +
      '<div class="rtc-try-facts">' +
        factHTML('cv.tryFactStage', error.stage || '—') +
        factHTML('cv.tryFactError', error.error_class || '—') +
      '</div>' +
      (error.message
        ? '<div class="rtc-try-cmp"><span class="rtc-try-note is-warn">' +
            esc(error.message) + '</span></div>'
        : '') +
      mismatchHTML(replay);
    return;
  }
  const final = replay.final;
  host.hidden = false;
  host.dataset.final = final.target_id;
  host.dataset.kind = final.kind;
  host.dataset.selection = final.sticky_hit ? 'sticky' : (final.selection_reason || final.kind);
  host.dataset.tree = replay.treeId || '';
  const kindClass = final.kind === 'target' && !final.sticky_hit ? 'ok'
    : final.kind === 'otherwise' ? 'cand' : 'fb';
  const priorityText = final.priority === null || final.priority === undefined
    ? '—' : 'p' + final.priority;
  const waveText = tf('cv.tryWaves', { n: replay.waves.length }) + ' · ' +
    tf('cv.tryCalls', { n: replay.waves.length });
  /* 命中目标之后的失败是附加事实：复用失败分支的样式与文案，不重写 final。 */
  const errorBadge = replay.error
    ? '<span class="rtc-try-kind is-fb" data-routing-error>' +
      esc(t('cv.tryRoutingFailed')) + '</span>'
    : '';
  const errorFacts = replay.error
    ? factHTML('cv.tryFactStage', replay.error.stage || '—') +
      factHTML('cv.tryFactError', replay.error.error_class || '—')
    : '';
  const errorMessage = replay.error && replay.error.message
    ? '<div class="rtc-try-cmp"><span class="rtc-try-note is-warn">' +
      esc(replay.error.message) + '</span></div>'
    : '';
  /* 决策回放（只读）不提供任何写入口。 */
  const wavesAction = !isReadOnly()
    ? '<button type="button" class="btn sm" id="cvTryWavesBtn" data-try-act="waves">' +
      esc(t('cv.tryWavesLayout')) + '</button>'
    : '';
  host.innerHTML =
    '<div class="rtc-try-res-h">' +
      '<span class="rtc-try-kind is-' + kindClass + '">' + esc(finalKindLabel(replay)) + '</span>' +
      errorBadge +
      '<span class="rtc-try-lbl">' + esc(t('cv.tryFinal')) + '</span>' +
      '<b class="rtc-try-final" title="' + esc(final.target_id) + '">' +
        esc(nodeName(final.target_id)) + '</b>' +
      '<span class="rtc-try-id">' + esc(final.target_id) + '</span>' +
      (final.model ? '<span class="rtc-try-model">' + esc(final.model) + '</span>' : '') +
      '<span class="rtc-try-acts">' +
        (isReadOnly() ? '' :
          wavesAction +
          '<button type="button" class="btn sm" id="cvTryRerun" data-try-act="rerun">' +
            esc(t('cv.tryRerun')) + '</button>' +
          '<button type="button" class="btn sm" id="cvTryClear" data-try-act="clear">' +
            esc(t('cv.tryClear')) + '</button>') +
      '</span>' +
    '</div>' +
    '<div class="rtc-try-facts">' +
      factHTML('cv.tryFactTree', replay.treeId || '—') +
      factHTML('cv.tryFactPriority', priorityText) +
      factHTML('cv.tryFactWaves', waveText) +
      factHTML('cv.tryFactCost', ms(totalDuration(replay))) +
      errorFacts +
    '</div>' +
    '<div class="rtc-try-cmp">' +
      '<span class="rtc-try-cmp-l">' + esc(t('cv.tryCandidates')) + '</span>' +
      candidateChips(final) +
      '<span class="rtc-try-note' + (final.kind === 'error_fallback' ? ' is-warn' : '') + '">' +
        esc(candidateNote(replay)) + '</span>' +
    '</div>' +
    errorMessage +
    mismatchHTML(replay);
}

/* ── 请求事实控制组（registry-driven，无 per-fact 分支） ─────────────
   严格 /admin/try DTO 要求每次试算都带完整 request_facts：控制组由
   request-facts.js 的注册表生成，payload 只调用 completeRequestFacts 归一化。
   决策回放（只读）复用同一组控件，只回填事件里的持久化事实并锁定。 */
const TRY_FACT_INPUT_PREFIX = 'cvTryFact-';

function tryFactInputs() {
  const host = byId('cvTryFacts');
  if (!host) return [];
  return Array.prototype.slice.call(host.querySelectorAll('[data-try-fact]'));
}

function readTryFactControls() {
  const values = Object.create(null);
  tryFactInputs().forEach(input => {
    values[input.dataset.tryFact] = input.checked === true;
  });
  return completeRequestFacts(values);
}

function setTryFactControls(values) {
  const facts = completeRequestFacts(values);
  tryFactInputs().forEach(input => {
    input.checked = facts[input.dataset.tryFact] === true;
  });
}

function setTryFactControlsDisabled(disabled) {
  /* 只读回放里事实控件永远是锁定展示：不提供可编辑入口。 */
  const locked = !!disabled || isReadOnly();
  tryFactInputs().forEach(input => { input.disabled = locked; });
}

function renderTryFactControls() {
  const host = byId('cvTryFacts');
  if (!host) return;
  /* 语言切换/重绘会整块重建：先读回已勾选值，再按同一注册表生成。 */
  const previous = tryFactInputs().length ? readTryFactControls() : null;
  const locked = isReadOnly();
  host.innerHTML = REQUEST_FACT_DEFINITIONS.map(definition =>
    '<label class="rtc-try-fact-ctl" title="' + esc(t(definition.descriptionKey)) + '">' +
      '<input type="checkbox" id="' + esc(TRY_FACT_INPUT_PREFIX + definition.id) + '"' +
      ' data-try-fact="' + esc(definition.id) + '"' +
      (locked ? ' disabled' : '') + '>' +
      '<span>' + esc(t(definition.titleKey)) + '</span>' +
    '</label>').join('');
  if (previous) setTryFactControls(previous);
}

/* 决策回放（只读）· 请求事实：回填持久化事实、锁定控件并返回完整向量。
   事实只做展示；条件/节点状态仍只由 replay.js 从 trace 事件推导。 */
function showReplayFacts(values) {
  renderTryFactControls();
  const facts = completeRequestFacts(values);
  setTryFactControls(facts);
  setTryFactControlsDisabled(true);
  return facts;
}

/* ── run 生命周期 ─────────────────────────────────────────────── */
function setBusy(busy) {
  const runButton = byId('cvTryRun');
  if (runButton) {
    runButton.disabled = busy;
    runButton.innerHTML = busy
      ? '<span class="rtc-spin" aria-hidden="true"></span>' + esc(t('cv.tryRunning'))
      : esc(t('cv.tryRun'));
  }
  const topButton = byId('cvTryBtn');
  if (topButton) topButton.disabled = busy;
  /* 请求在途时输入框与样例 chip 一律禁用：chip 不能在飞行中改写输入。 */
  const input = byId('cvTryInput');
  if (input) input.disabled = busy;
  const chips = byId('cvTryChips');
  if (chips) {
    const buttons = chips.querySelectorAll('button');
    for (let index = 0; index < buttons.length; index += 1) buttons[index].disabled = busy;
  }
  /* 事实控制组同样锁定：飞行中的请求不能被第二次勾选改写。 */
  setTryFactControlsDisabled(busy);
  const kit = kitNow();
  if (kit && typeof kit.setLocked === 'function') kit.setLocked(busy);
  updateToolbarNow();
  document.body.classList.toggle('is-try-running', !!busy);
}

function collapsePanels() {
  if (deps && typeof deps.collapsePanels === 'function') {
    deps.collapsePanels();
    return;
  }
  const palette = byId('cvPalette');
  if (palette) palette.classList.add('is-collapsed');
  const inspector = byId('cvInspector');
  if (inspector) inspector.classList.add('is-collapsed');
}

function hideResultPanels() {
  renderResult(null);
}

/* 按波次整理后，未触发列没有节点 id 可读；补一个 world 坐标里的列头标签。 */
function clearWaveHeader() {
  if (waveHeader && waveHeader.parentNode) waveHeader.parentNode.removeChild(waveHeader);
  waveHeader = null;
  waveLayout = null;
}

function renderWaveHeader() {
  if (!waveLayout) { clearWaveHeader(); return; }
  const world = byId('cvWorld');
  if (!world) return;
  if (!waveHeader || waveHeader.parentNode !== world) {
    waveHeader = document.createElement('div');
    waveHeader.className = 'rtc-wavehead';
    world.appendChild(waveHeader);
  }
  waveHeader.textContent = t('cv.tryUntriggeredColumn');
  waveHeader.style.left = waveLayout.x + 'px';
  waveHeader.style.top = waveLayout.y + 'px';
}

/* 数据/浮层复位，不重绘卡片（供 App.change 在 renderAll 前调用）。 */
function reset() {
  runSeq += 1;
  state = null;
  const store = storeNow();
  /* 运行中 reset（清除/换组）必须同时释放锁，不能把 tryRunning 留给迟到的 finally。 */
  if (store) store.setTryRunning(false);
  clearWaveHeader();
  hideResultPanels();
  removeReplayClasses();
  setBusy(false);
}

function clear() {
  reset();
  renderNow();
  toastNow(t('cv.tryClearDone'));
  return true;
}

function payloadFor(text, now, facts) {
  const graph = graphNow();
  const tree = treeNow();
  /* 画布坐标是内部工作状态：试算 payload 顶层只带 canvas，节点对象不带 position。 */
  const boundary = RTGraph.collectCanvas({ root: clone(graph) });
  const payload = {
    root: boundary.root,
    canvas: boundary.canvas,
    timezone: tree && tree.timezone ? tree.timezone : 'Asia/Shanghai',
    sticky: clone((tree && tree.sticky) || { enabled: false, ttl_seconds: 1800 }),
    text: text,
    session_id: ''
  };
  /* 严格 DTO：request_facts 是必需成员，缺省/部分事实都会被 422 拒绝。
     这里只做 UI 归一化（completeRequestFacts），不是数据面解析的默认值。 */
  payload.request_facts = completeRequestFacts(facts);
  /* 完整草稿请求无条件携带四运行字段：试算严格使用画布快照，服务端不按任何
     图或数据库继承。画布不变量保证 runtime 完整；万一缺失则退回引用已存树
     （tree_id），由后端继承该树的已存快照，而不是发一个 root-only 半草稿。 */
  const runtime = RTSchema.runtimeDocumentView(tree);
  if (runtime) Object.assign(payload, runtime);
  else if (tree && tree.id) payload.tree_id = tree.id;
  if (now) payload.now = now;
  return payload;
}

async function run(text, options) {
  const store = storeNow();
  if (!store || !store.tree || !store.graph) return false;
  if (!isBootedNow()) {
    toastNow(t('cv.toastNotReady'), 'warn');
    return false;
  }
  if (store.tryRunning) return false;
  /* 决策回放是只读观察入口：重跑/试算一律拒绝，绝不再发 /admin/try。 */
  if (isReadOnly()) return false;
  const opts = options || {};
  const inputText = String(text == null ? '' : text);
  const now = opts.now === undefined || opts.now === null ? null : String(opts.now);
  /* 一次运行在开始时固化事实快照：显式传入（重跑）优先，否则读当前控件。 */
  const facts = opts.requestFacts
    ? completeRequestFacts(opts.requestFacts)
    : readTryFactControls();
  lastRun = { text: inputText, now: now, requestFacts: facts };
  const token = ++runSeq;
  state = null;
  store.setTryRunning(true);
  try {
    /* 收起面板/重绘/锁画布都在 try 内：任一步抛错也必须走 finally 释放运行锁。 */
    hideResultPanels();
    collapsePanels();
    /* 运行锁会拒绝所有 store.change()：条件浮层若还开着，确认只会得到
       false。先关掉它，避免用户以为「确认成功」而实际草稿未变。 */
    if (isCondPopOpen()) closeCondition();
    removeReplayClasses();
    renderNow();
    setBusy(true);
    const input = byId('cvTryInput');
    if (input && input.value !== inputText) input.value = inputText;
    const requestPayload = payloadFor(inputText, now, facts);
    const response = await api.post('/admin/try', requestPayload);
    if (token !== runSeq) return false;
    const rebuilt = rebuild(response.trace || [], graphNow());
    rebuilt.outcome = response.outcome || null;
    rebuilt.answers = response.answers || null;
    rebuilt.warnings = Array.isArray(response.warnings) ? response.warnings : [];
    rebuilt.treeId = typeof response.tree_id === 'string' ? response.tree_id : '';
    rebuilt.trace = Array.isArray(response.trace) ? response.trace : [];
    /* 服务端返回归一化后的完整事实向量：只随回放对象展示，不参与状态推导。 */
    rebuilt.requestFacts = completeRequestFacts(response.request_facts);
    rebuilt.text = inputText;
    rebuilt.now = now;
    rebuilt.id = token;
    rebuilt.request = { text: inputText, now: now };
    state = rebuilt;
    apply(rebuilt);
    return true;
  } catch (error) {
    if (token !== runSeq) return false;
    state = null;
    try {
      hideResultPanels();
      removeReplayClasses();
      renderNow();
    } catch (cleanupError) {
      /* 清理失败不能盖住原始错误；finally 仍会释放运行锁。 */
    }
    toastNow(tf('cv.tryFailed', { err: apiErrText(error) }), 'error');
    return false;
  } finally {
    if (token === runSeq) {
      store.setTryRunning(false);
      setBusy(false);
    }
  }
}

function rerun() {
  if (!lastRun) return run('');
  return run(lastRun.text, { now: lastRun.now, requestFacts: lastRun.requestFacts });
}

/* ── Step 4 · 按波次整理（只写 position，一次 App.change） ──────── */
function layoutByWaves() {
  const replay = state;
  const graph = graphNow();
  if (!graph) return false;
  if (!replay || !replay.final) {
    toastNow(t('cv.tryWavesLayoutNone'), 'warn');
    return false;
  }
  const maxWave = replay.waves.reduce((max, wave) => Math.max(max, wave.wave), 0);
  const waveOf = Object.create(null);
  graph.nodes.forEach(node => {
    const nodeState = replay.nodeStates[node.id] || {};
    if (node.type === 'start') waveOf[node.id] = 0;
    else if (node.type === 'condition') {
      /* 分支内 condition 与求值波次同列；只有回放里没有波次（旧 trace / 未触发）
         才退回 0，不能把「就在 question 之后」的条件排到 question 之前。 */
      waveOf[node.id] = Number.isInteger(nodeState.wave) ? nodeState.wave : 0;
    } else if (node.type === 'question') {
      waveOf[node.id] = (nodeState.status === 'done' || nodeState.status === 'failed') &&
        Number.isInteger(nodeState.wave) ? nodeState.wave : null;
    } else if (node.type === 'target') {
      if (nodeState.final) waveOf[node.id] = Number.isInteger(nodeState.wave) ? nodeState.wave : maxWave;
      else if (nodeState.candidate && Number.isInteger(nodeState.wave)) waveOf[node.id] = nodeState.wave;
      else waveOf[node.id] = null;
    } else {
      waveOf[node.id] = null;
    }
  });
  /* 逻辑门取所有输入的最大波次；输入未触发则门也进入未触发列。 */
  let changed = true;
  while (changed) {
    changed = false;
    graph.nodes.forEach(node => {
      if (node.type !== 'logic' || waveOf[node.id] !== null) return;
      const incoming = (graph.edges || []).filter(edge => edge.target === node.id);
      if (!incoming.length) return;
      const inputWaves = incoming.map(edge => waveOf[edge.source]);
      if (inputWaves.some(wave => !Number.isInteger(wave))) return;
      waveOf[node.id] = Math.max.apply(null, inputWaves);
      changed = true;
    });
  }
  const columns = Object.create(null);
  const untriggered = [];
  graph.nodes.forEach(node => {
    const wave = waveOf[node.id];
    if (Number.isInteger(wave)) (columns[wave] = columns[wave] || []).push(node);
    else untriggered.push(node);
  });
  const COLUMN_WIDTH = 260;
  const ROW_HEIGHT = 122;
  const PAD = 30;
  const positions = Object.create(null);
  Object.keys(columns).map(Number).sort((a, b) => a - b).forEach(wave => {
    columns[wave].slice().sort((a, b) => (a.id < b.id ? -1 : a.id > b.id ? 1 : 0))
      .forEach((node, index) => {
        positions[node.id] = { x: PAD + wave * COLUMN_WIDTH, y: PAD + index * ROW_HEIGHT };
      });
  });
  untriggered.slice().sort((a, b) => (a.id < b.id ? -1 : a.id > b.id ? 1 : 0))
    .forEach((node, index) => {
      positions[node.id] = { x: PAD + (maxWave + 1) * COLUMN_WIDTH, y: PAD + index * ROW_HEIGHT };
    });
  const changedPosition = graph.nodes.some(node => {
    const next = positions[node.id];
    const current = node.position || {};
    return !!next && (next.x !== current.x || next.y !== current.y);
  });
  /* 与自动整理一致：没移动就不入历史；App.change 拒绝（运行中/只读）时不得报成功。 */
  if (changedPosition) {
    if (!deps || typeof deps.change !== 'function') return false;
    const accepted = deps.change('layout', tree => {
      tree.root.nodes.forEach(node => {
        if (positions[node.id]) node.position = { x: positions[node.id].x, y: positions[node.id].y };
      });
    });
    if (accepted === false) return false;
  }
  if (untriggered.length) {
    waveLayout = { x: PAD + (maxWave + 1) * COLUMN_WIDTH, y: PAD - 18 };
    renderWaveHeader();
  } else {
    clearWaveHeader();
  }
  const kit = kitNow();
  if (kit && kit.fit) kit.fit({ padding: 24 });
  toastNow(t(changedPosition ? 'cv.tryWavesLayoutDone' : 'cv.tryWavesLayoutSame'));
  return true;
}

/* ── 试算台绑定 ───────────────────────────────────────────────── */
function renderChips() {
  const host = byId('cvTryChips');
  if (!host) return;
  const store = storeNow();
  const busy = !!(store && store.tryRunning);
  host.innerHTML = SAMPLES.map((sample, index) =>
    '<button type="button" class="rtc-trychip" data-try-sample="' + index + '"' +
    (busy ? ' disabled' : '') + '>' +
    esc(t(sample.labelKey)) + '</button>').join('');
  const input = byId('cvTryInput');
  if (input) input.placeholder = t('cv.tryPlaceholder');
}

function onAction(event) {
  const action = event.target.closest('[data-try-act]');
  if (!action) return;
  const name = action.dataset.tryAct;
  if (name === 'rerun') { rerun(); return; }
  if (name === 'clear') { clear(); return; }
  if (name === 'waves') { layoutByWaves(); }
}

function init() {
  if (bound) return;
  bound = true;
  renderChips();
  renderTryFactControls();
  const input = byId('cvTryInput');
  if (input) {
    input.addEventListener('keydown', event => {
      if (event.key !== 'Enter' || event.isComposing) return;
      event.preventDefault();
      run(input.value);
    });
  }
  const chips = byId('cvTryChips');
  if (chips) {
    chips.addEventListener('click', event => {
      const chip = event.target.closest('[data-try-sample]');
      if (!chip) return;
      const store = storeNow();
      if (store && store.tryRunning) return;
      const sample = SAMPLES[Number(chip.dataset.trySample)];
      if (!sample) return;
      const textInput = byId('cvTryInput');
      if (textInput) textInput.value = sample.text;
      /* 内置样例代表「无工具历史」的普通请求：控制组同步复位为完整 false 向量。 */
      setTryFactControls(completeRequestFacts(null));
      run(sample.text, { now: sample.now });
    });
  }
  const runButton = byId('cvTryRun');
  if (runButton) {
    runButton.addEventListener('click', () => {
      const textInput = byId('cvTryInput');
      run(textInput ? textInput.value : '');
    });
  }
  const topButton = byId('cvTryBtn');
  if (topButton) {
    topButton.addEventListener('click', () => {
      const textInput = byId('cvTryInput');
      if (textInput) textInput.focus();
      run(textInput ? textInput.value : '');
    });
  }
  const result = byId('cvTryResult');
  if (result) result.addEventListener('click', onAction);
}

function refresh() {
  renderChips();
  renderTryFactControls();
  renderWaveHeader();
  if (state) apply(state);
  else renderResult(null);
}

function samples() {
  return SAMPLES.map((sample, index) => ({
    index: index, label: t(sample.labelKey), text: sample.text, now: sample.now
  }));
}

function current() {
  return state;
}

export {
  run,
  rerun,
  clear,
  reset,
  apply,
  init,
  refresh,
  samples,
  layoutByWaves,
  current,
  showReplayFacts
};
