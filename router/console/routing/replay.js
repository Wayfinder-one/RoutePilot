/* RTReplay · trace → 回放模型（纯函数，规格 §6.8 / §6.9）
   ------------------------------------------------------------------
   回放唯一数据源：POST /admin/try 返回的 trace（§3.9）。rebuild() 只消费事件，
   绝不调用 RTGraph.evaluateCondition、也不读取 graph_scenarios 的 answers；
   graph 必须由调用方显式传入（tryrun.js 的调用点已有 store.graph）。

   本模块不导入 api.js、不访问 DOM、不读 window，也不通过 deps 间接读取页面
   状态。输出仍是同一份回放数据形状：nodes/edges/waves/meta/candidates/final/
   fallback/error 字段一个不少，DOM 绘制由 tryrun.js 消费。
   ------------------------------------------------------------------ */
import { clone as cloneJSON } from './runtime-schema.js';

/* trace 里可选字段（usage/inputs）可能是 undefined：runtime-schema 的 clone
   走 JSON 往返，遇到 undefined 会抛错，这里保持回放原本的 null 透传语义。 */
const clone = value => (value == null ? value : cloneJSON(value));

/* 只有这些事件把 trace 变成「图上的执行状态」。time/window/request_outcome 与
   未知事件只描述广延元数据；sticky_hit/scheduled 只在 final 已存在时补字段，
   都不能单独把静态图涂成回放。 */
const GRAPH_EVENTS = new Set([
  'condition', 'slot', 'gate', 'activate', 'wave', 'question',
  'fallback', 'final', 'routing_error'
]);

/* ── trace-only rebuild ──────────────────────────────────────── */
/* ``request`` 只承载持久化事件里的请求元数据（只读回放展示用，例如
   request.request_facts）：它原样放进回放对象，绝不参与 nodeStates/edgeStates
   的推导——条件状态只能来自 trace 事件。 */
export function rebuild(trace, graph, request) {
  const events = Array.isArray(trace) ? trace : [];
  const source = graph || { nodes: [], edges: [] };
  const nodeStates = Object.create(null);
  const edgeStates = Object.create(null);
  const waves = [];
  const meta = { timezone: '', active_periods: [], tokens_before: null, tokens_after: null, truncated: false };
  let candidates = [];
  let final = null;
  let fallback = null;
  let error = null;

  function ensureNode(id, type) {
    if (!nodeStates[id]) {
      nodeStates[id] = {
        id: id, type: type || '', status: type === 'logic' ? 'unknown' : 'not-triggered',
        wave: null, ports: null, slots: Object.create(null), slotHistory: Object.create(null),
        activated: false, candidate: false, final: false, error: null
      };
    }
    return nodeStates[id];
  }

  (source.nodes || []).forEach(node => {
    if (!node || !node.id) return;
    if (node.type === 'question') {
      nodeStates[node.id] = {
        id: node.id, type: 'question', status: 'not-triggered', wave: null, ports: null,
        slots: Object.create(null), slotHistory: Object.create(null), activated: false,
        selected: null, p_top: null, margin: null, question_type: null, noul: null,
        duration_ms: null, usage: null, error: null
      };
    } else if (node.type === 'logic') {
      nodeStates[node.id] = {
        id: node.id, type: 'logic', status: 'unknown', wave: null, value: null, ports: null,
        slots: Object.create(null), slotHistory: Object.create(null), inputs: [], operator: node.operator, error: null
      };
    } else if (node.type === 'target') {
      nodeStates[node.id] = {
        id: node.id, type: 'target', status: 'not-triggered', wave: null,
        slots: Object.create(null), slotHistory: Object.create(null), candidate: false,
        final: false, priority: null, kind: null, via_port: null, via_node: null, error: null
      };
    } else {
      nodeStates[node.id] = {
        id: node.id, type: node.type, status: 'done', wave: 0, ports: { out: true },
        slots: Object.create(null), slotHistory: Object.create(null), error: null
      };
    }
  });
  (source.edges || []).forEach(edge => {
    if (!edge || !edge.id) return;
    edgeStates[edge.id] = {
      edge_id: edge.id, node_id: edge.target, port: edge.target_port,
      source: edge.source, source_port: edge.source_port,
      status: 'unknown', raw: null, condition: null, wave: null, history: []
    };
  });
  Object.keys(nodeStates).forEach(id => {
    const nodeState = nodeStates[id];
    if (nodeState.type !== 'start') return;
    nodeState.status = 'done';
    nodeState.wave = 0;
    nodeState.ports = { out: true };
  });

  function lastWave() {
    return waves.length ? waves[waves.length - 1].wave : 0;
  }

  function applySlot(event) {
    const nodeState = ensureNode(event.node_id, '');
    const record = {
      slot: event.port, edge_id: event.edge_id, source: event.source, source_port: event.source_port,
      raw: event.raw, condition: event.condition, status: event.status, wave: event.wave
    };
    nodeState.slots[event.port] = record;
    if (!nodeState.slotHistory[event.port]) nodeState.slotHistory[event.port] = [];
    nodeState.slotHistory[event.port].push(record);
    const edgeState = edgeStates[event.edge_id] ||
      (edgeStates[event.edge_id] = { edge_id: event.edge_id, history: [] });
    Object.assign(edgeState, record, { node_id: event.node_id, port: event.port });
    edgeState.history = (edgeState.history || []).concat(record);
  }

  events.forEach(event => {
    if (!event || typeof event !== 'object') return;
    switch (event.event) {
      case 'time':
        meta.timezone = event.timezone || '';
        meta.active_periods = (event.active_periods || []).slice();
        break;
      case 'window':
        meta.tokens_before = event.tokens_before;
        meta.tokens_after = event.tokens_after;
        meta.truncated = event.truncated === true;
        break;
      case 'condition': {
        const nodeState = ensureNode(event.node_id, 'condition');
        nodeState.status = 'done';
        /* v7 单根流程：condition 由真入边到达，可能在 question 所在波次（>0）求值。
           事件带 wave 就照抄，旧 trace 没有字段时才退回 phase 0。 */
        nodeState.wave = Number.isInteger(event.wave) ? event.wave : 0;
        nodeState.ports = Object.assign({}, nodeState.ports || {}, { out: event.value });
        nodeState.value = event.value;
        nodeState.matched = (event.matched || []).slice();
        nodeState.source = event.source;
        break;
      }
      case 'slot':
        applySlot(event);
        break;
      case 'gate': {
        const nodeState = ensureNode(event.node_id, 'logic');
        nodeState.status = 'done';
        nodeState.wave = event.wave;
        nodeState.value = event.value;
        nodeState.ports = Object.assign({}, nodeState.ports || {}, { out: event.value });
        nodeState.inputs = clone(event.inputs || []);
        nodeState.operator = event.operator;
        break;
      }
      case 'activate': {
        const nodeState = ensureNode(event.node_id, '');
        nodeState.activated = true;
        nodeState.wave = event.wave;
        nodeState.via_port = event.via_port;
        if (nodeState.type === 'target') nodeState.status = 'activated';
        break;
      }
      case 'wave': {
        const wave = {
          wave: event.wave,
          questions: (event.questions || []).slice(),
          duration_ms: event.duration_ms,
          failed: event.failed === true,
          error: event.error == null ? null : String(event.error)
        };
        waves.push(wave);
        if (wave.failed) {
          wave.questions.forEach(id => {
            const nodeState = ensureNode(id, 'question');
            nodeState.status = 'failed';
            nodeState.wave = wave.wave;
            nodeState.error = wave.error;
          });
          candidates = [];
          Object.keys(nodeStates).forEach(id => { nodeStates[id].candidate = false; });
        }
        break;
      }
      case 'question': {
        const nodeState = ensureNode(event.node_id, 'question');
        nodeState.status = 'done';
        nodeState.wave = event.wave;
        nodeState.ports = Object.assign({}, event.ports || {});
        nodeState.duration_ms = event.duration_ms;
        nodeState.usage = clone(event.usage);
        if (event.selected !== undefined) nodeState.selected = event.selected;
        if (event.p_top !== undefined) nodeState.p_top = event.p_top;
        if (event.margin !== undefined) nodeState.margin = event.margin;
        /* Agent 实验节点专属元数据（spec §9.1）：question_type/noul 只随持久化
           事件搬运；回放绝不从 request_facts 推导 Agent 状态（§8.3）。 */
        if (event.question_type !== undefined) nodeState.question_type = event.question_type;
        if (event.noul !== undefined) nodeState.noul = event.noul;
        break;
      }
      case 'fallback': {
        fallback = {
          target_id: event.target_id,
          reason: event.reason == null ? null : String(event.reason),
          edge_ids: []
        };
        candidates = [];
        Object.keys(nodeStates).forEach(id => { nodeStates[id].candidate = false; });
        break;
      }
      case 'final': {
        final = {
          target_id: event.target_id,
          kind: event.kind || 'target',
          priority: event.priority == null ? null : event.priority,
          candidates: (event.candidates || []).map(candidate => ({
            target_id: candidate.target_id,
            priority: candidate.priority,
            via_node: candidate.via_node,
            via_port: candidate.via_port,
            wave: candidate.wave
          })),
          model: null,
          selection_reason: event.kind || 'target',
          sticky_hit: false,
          reason: null,
          wave: lastWave()
        };
        candidates = final.candidates;
        Object.keys(nodeStates).forEach(id => {
          if (nodeStates[id].type === 'target') nodeStates[id].candidate = false;
        });
        final.candidates.forEach(candidate => {
          const nodeState = ensureNode(candidate.target_id, 'target');
          nodeState.candidate = true;
          nodeState.priority = candidate.priority;
          nodeState.via_node = candidate.via_node;
          nodeState.via_port = candidate.via_port;
          nodeState.wave = candidate.wave;
        });
        const targetState = ensureNode(event.target_id, 'target');
        targetState.final = true;
        targetState.kind = final.kind;
        targetState.priority = final.priority;
        if (targetState.status === 'not-triggered') targetState.status = 'activated';
        if (targetState.wave === null || targetState.wave === undefined) targetState.wave = final.wave;
        final.wave = targetState.wave;
        if (final.kind === 'error_fallback') {
          if (!fallback) fallback = { target_id: event.target_id, reason: null, edge_ids: [] };
          fallback.target_id = event.target_id;
        }
        break;
      }
      case 'routing_error':
        /* error 与 final 独立：命中目标后的调度/上游失败不得清除 final，
           也绝不把失败合成一个「最终目标」。 */
        error = {
          stage: event.stage || '',
          error_class: event.error_class || '',
          message: event.message || ''
        };
        break;
      case 'sticky_hit': {
        if (final) {
          final.sticky_hit = true;
          final.model = event.model;
        }
        break;
      }
      case 'scheduled': {
        if (final) {
          final.model = event.model;
          if (event.reason) final.selection_reason = event.reason;
        }
        break;
      }
      default:
        break;
    }
  });

  if (final && final.kind === 'error_fallback') {
    /* §6.8「error_fallback 路径整链琥珀」：只点亮回退目标的入边（+ 目标节点），
       不能把此前所有 true 槽位边都算成异常路径。 */
    const edgeIds = Object.create(null);
    Object.keys(edgeStates).forEach(id => {
      if (edgeStates[id].node_id === final.target_id) edgeIds[id] = true;
    });
    if (!fallback) fallback = { target_id: final.target_id, reason: null, edge_ids: [] };
    fallback.edge_ids = Object.keys(edgeIds).sort();
  }
  if (final) final.waves = waves;

  return {
    nodeStates: nodeStates,
    edgeStates: edgeStates,
    waves: waves,
    candidates: candidates,
    final: final,
    fallback: fallback,
    error: error,
    meta: meta,
    /* 请求元数据副本：页面只读展示，调用方之后改原始 request 不影响回放。 */
    request: request == null ? null : clone(request),
    hasGraphEvents: events.some(event =>
      !!event && typeof event === 'object' && GRAPH_EVENTS.has(event.event))
  };
}

export function errorPathEdges(replay) {
  return replay && replay.fallback && replay.final && replay.final.kind === 'error_fallback'
    ? (replay.fallback.edge_ids || [])
    : [];
}

/* 最终命中链路：只有胜出候选到最终目标的那条入边涂绿色；
   兜底/异常路径不涂绿，仍由 errorPathEdges 的琥珀整链表达。 */
export function finalEdgeIds(replay, graph) {
  const ids = Object.create(null);
  if (!replay || !replay.final || replay.final.kind === 'error_fallback') return ids;
  const final = replay.final;
  (final.candidates || []).forEach(candidate => {
    if (!candidate || candidate.target_id !== final.target_id) return;
    const edge = (graph.edges || []).find(item => item && item.source === candidate.via_node &&
      item.target === candidate.target_id && item.target_port === candidate.via_port);
    if (edge) ids[edge.id] = true;
  });
  return ids;
}

/* 边第一次通过的波次：后端每轮都会重评所有槽位，只看最后一次会把整条链路
   压到最深的一波；history 里第一条 status=true 才是它真正被选中的时刻。 */
export function edgeWaveOf(edgeState) {
  if (!edgeState) return null;
  const history = edgeState.history || [];
  for (let index = 0; index < history.length; index += 1) {
    const record = history[index];
    if (record && record.status === 'true') return record.wave;
  }
  return edgeState.wave;
}

/* 波次 → 色阶：开始/条件（第 0 轮）最浅，之后每波加深一档，最多三档。
   整条被走通的链路都要着色，否则前缀是灰的、只红末端，一眼看不出完整路径。 */
export function waveStepOf(replay, wave) {
  if (wave === 0 || wave === null || wave === undefined) return 1;
  const waves = (replay.waves || []).map(item => item.wave);
  const index = waves.indexOf(wave);
  if (index < 0) return 1;
  return Math.min(index + 2, 3);
}
