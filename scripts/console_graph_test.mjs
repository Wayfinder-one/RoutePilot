/* RTGraph 纯函数层契约测试（Task 9，规格 §2.2–§2.8 / §5）。
 *
 * 运行：node --test scripts/console_graph_test.mjs
 * 加载：graph.js / document.js / runtime-schema.js / trace.js 都是原生 ES module，
 * 浏览器与 Node 共用同一份源码。
 */
import test from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';

import * as RTGraph from '../router/console/routing/graph.js';
import * as RTDocument from '../router/console/routing/document.js';
import * as RTSchema from '../router/console/routing/runtime-schema.js';
import * as RTCards from '../router/console/routing/cards.js';
import * as RTTryRun from '../router/console/routing/tryrun.js';
import * as RTReplay from '../router/console/routing/replay.js';
import * as RTRequestFacts from '../router/console/routing/request-facts.js';
import * as SRTrace from '../router/console/trace.js';
import { setLang } from '../router/console/i18n.js';

const EXAMPLE_URL = new URL('../router/console/routing/example.json', import.meta.url);

function readExample() {
  /* 示例文件是完整 v7 文档：parseImport 校验并把顶层 canvas 分发回内部 node.position，
     返回带坐标的 root（沿用旧 helper「返回 root」的契约）。 */
  const parsed = RTDocument.parseImport(fs.readFileSync(EXAMPLE_URL, 'utf8'));
  assert.equal(parsed.ok, true,
    'example.json must import cleanly: ' + JSON.stringify(parsed.issues));
  return parsed.tree.root;
}

function exampleGraph() {
  return RTSchema.clone(readExample());
}

/* 严格自包含：新草稿的 runtime 必须是完整四字段快照，且 target 模型在快照内。 */
function minimalRuntime(modelId) {
  const model = modelId || 'qwen3-8b';
  return {
    backends: {
      providers: [{ name: 'local', base_url: 'http://upstream.test/v1', key_env: '', reasoning_format: 'openai' }],
      models: [{ id: model, upstream: model, provider: 'local', profile: {} }]
    },
    jev: null,
    jev_window: { input_tokens: 1024, context_tokens: 4096 },
    time_periods: []
  };
}

function minimalTree(modelId) {
  const model = modelId || 'qwen3-8b';
  return RTDocument.createMinimalTree(model, minimalRuntime(model));
}

/* 手工文档的完整 runtime：target 引用的模型必须在快照里（严格契约会拒绝）。 */
function documentRuntime(modelIds, periods) {
  const ids = Array.isArray(modelIds) && modelIds.length ? modelIds : ['qwen3-8b'];
  const runtime = minimalRuntime(ids[0], periods);
  runtime.backends.models = ids.map(id => ({
    id: id, upstream: id, provider: 'local', profile: {}
  }));
  return runtime;
}

function exampleRuntime() {
  const parsed = RTDocument.parseImport(fs.readFileSync(EXAMPLE_URL, 'utf8'));
  assert.equal(parsed.ok, true, JSON.stringify(parsed.issues));
  return parsed.tree.runtime;
}

function targetOf(graph) {
  return graph.nodes.find(node => node.type === 'target');
}

function legacyNotTree() {
  const tree = minimalTree();
  const graph = tree.root;
  graph.nodes.push(
    { id: 'q', type: 'question', question_type: 'choice', instructions: '能力？', options: [
      { key: 'easy', label: '轻量', capability: '简单。' },
      { key: 'strong', label: '增强', capability: '复杂。' },
    ], position: { x: 200, y: 200 } },
    { id: 'legacy-not', type: 'logic', operator: 'not', position: { x: 400, y: 200 } },
  );
  graph.edges.push(
    { id: 'e-start-q', source: 'start', source_port: 'out', target: 'q', target_port: 'in_1', condition: null },
    { id: 'e-q-not', source: 'q', source_port: 'prob.strong', target: 'legacy-not', target_port: 'in_1',
      condition: { op: 'gt', value: 0.65 } },
    { id: 'e-not-target', source: 'legacy-not', source_port: 'out', target: targetOf(graph).id,
      target_port: 'in_2', condition: null },
  );
  return tree;
}

function codesOf(issues) {
  return issues.filter(issue => issue.level !== 'hint').map(issue => issue.code);
}

function hardIssues(issues) {
  return issues.filter(issue => issue.level !== 'hint');
}

function importText(tree) {
  /* 新格式：节点对象不带 position，坐标只出现在顶层 canvas。
     helper 把内部 node.position 收集进 canvas，既有用例仍能表达「带坐标的完整 envelope」。 */
  const root = RTSchema.clone(tree.root);
  const canvas = {};
  (Array.isArray(root.nodes) ? root.nodes : []).forEach(node => {
    if (!node || typeof node !== 'object' || Array.isArray(node)) return;
    const position = node.position;
    if (position && typeof position === 'object' && !Array.isArray(position) &&
        Number.isFinite(position.x) && Number.isFinite(position.y)) {
      canvas[node.id] = { x: position.x, y: position.y };
    }
    delete node.position;
  });
  const document = {
    kind: 'sr-routing-graph',
    version: 7,
    name: tree.name == null ? '' : tree.name,
    root_token_id: RTGraph.normalizeRootTokenId(tree.root_token_id),
    enabled: tree.enabled === true,
    default: tree.default === true,
    timezone: tree.timezone == null ? 'Asia/Shanghai' : tree.timezone,
    sticky: tree.sticky == null ? { enabled: false, ttl_seconds: 1800 } : tree.sticky,
    root: root,
  };
  /* 严格自包含：导入文档必须带完整四字段快照（helpers 构造的树同样如此）。 */
  const runtime = tree.runtime;
  if (!runtime) throw new Error('importText helper needs a tree with a complete runtime');
  RTSchema.RUNTIME_FIELDS.forEach(field => { document[field] = RTSchema.clone(runtime[field]); });
  if (Object.keys(canvas).length) document.canvas = canvas;
  return JSON.stringify(document);
}

/* ── v7 收口契约（Task 9）：target 最多一个模型；request-fact condition 已下线 ── */

test('v7 target accepts at most one model', () => {
  const tree = minimalTree();
  targetOf(tree.root).models.push({ model: 'qwen3-32b', reasoning: null });
  const parsed = RTDocument.parseImport(importText(tree));
  assert.equal(parsed.ok, false);
  assert.ok(parsed.issues.some(issue => issue.code === 'graph_parse_error'));
});

test('request facts cannot be condition nodes', () => {
  const tree = minimalTree();
  tree.root.nodes.push({
    id: 'legacy-request', type: 'condition', source: 'request',
    fact: 'has_tool_history'
  });
  const parsed = RTDocument.parseImport(importText(tree));
  assert.equal(parsed.ok, false);
  assert.ok(parsed.issues.some(issue => issue.code === 'graph_parse_error'));
});

function scoreEdge(condition) {
  return {
    id: 'e-score-value-target-in_2',
    source: 'score',
    source_port: 'value',
    target: 'target-1',
    target_port: 'in_2',
    condition,
  };
}

function choiceGraph() {
  const graph = minimalTree().root;
  const target = targetOf(graph);
  const node = {
    id: 'capability',
    type: 'question',
    question_type: 'choice',
    instructions: '这条请求需要哪个能力档位？',
    options: [
      { key: 'easy', label: '轻量模型', capability: '简单问答。' },
      { key: 'standard', label: '标准模型', capability: '中等写作。' },
      { key: 'strong', label: '增强模型', capability: '复杂分析。' },
    ],
    position: { x: 200, y: 200 },
  };
  graph.nodes.push(node);
  assert.equal(RTGraph.addEdge(graph, {
    source: 'capability', source_port: 'selected.easy', target: target.id, target_port: 'in_2',
  }).ok, true);
  assert.equal(RTGraph.addEdge(graph, {
    source: 'capability', source_port: 'prob.easy', target: target.id, target_port: 'in_3',
    condition: { op: 'gt', value: 0.5 },
  }).ok, true);
  assert.equal(RTGraph.addEdge(graph, {
    source: 'capability', source_port: 'selected.standard', target: target.id, target_port: 'in_4',
  }).ok, true);
  return { graph, node, target };
}

/* ── 1. 直方示例（brief 原文，不得改动断言） ───────────────────────── */

test('layout-only changes keep behavior canonical and titles are display changes', () => {
  const before = minimalTree('qwen3-8b');
  const moved = RTSchema.clone(before);
  moved.root.nodes[0].position = { x: 900, y: 700 };
  assert.equal(RTDocument.behaviorCanonical(before), RTDocument.behaviorCanonical(moved));
  assert.equal(RTDocument.changeKind(before, moved), 'layout');
  moved.root.nodes[0].title = '入口';
  assert.equal(RTDocument.changeKind(before, moved), 'display');
  moved.timezone = 'UTC';
  assert.equal(RTDocument.changeKind(before, moved), 'behavior');
});

test('slot numbers remain stable and the smallest hole is reused', () => {
  const graph = minimalTree('qwen3-8b');
  const target = graph.root.nodes.find(node => node.type === 'target');
  graph.root.edges[0].target_port = 'in_3';
  assert.equal(RTGraph.nextSlot(graph.root, target.id), 'in_1');
});

/* ── 2. 条件求值（六算子 / boolean false / unknown / invalid） ──────── */

test('numeric slot conditions support all six operators', () => {
  const graph = minimalTree().root;
  const target = targetOf(graph);
  graph.nodes.push({
    id: 'score', type: 'question', question_type: 'score', instructions: '评分。',
    criteria: [1, 10], position: { x: 0, y: 0 },
  });
  const cases = [
    ['gt', 5, 7, true],
    ['gte', 7, 7, true],
    ['lt', 5, 3, true],
    ['lte', 3, 3, true],
    ['eq', 0.84, 0.84, true],
    ['neq', 0.5, 0.84, true],
    ['gt', 5, 5, false],
    ['gte', 7, 6.9, false],
    ['lt', 5, 9, false],
    ['lte', 3, 3.1, false],
    ['eq', 0.5, 0.84, false],
    ['neq', 0.84, 0.84, false],
  ];
  assert.equal(target.id, 'target-1');
  for (const [op, threshold, value, expected] of cases) {
    const result = RTGraph.evaluateCondition(scoreEdge({ op, value: threshold }), graph, value);
    assert.equal(result.status, expected ? 'true' : 'false', `${op} ${threshold} vs ${value}`);
    assert.equal(result.result, expected);
  }
});

test('boolean conditions default to true and support is false', () => {
  const graph = minimalTree().root;
  const target = targetOf(graph);
  const edge = condition => ({
    id: 'e-start-target', source: 'start', source_port: 'out',
    target: target.id, target_port: 'in_1', condition,
  });
  const status = (condition, value) => RTGraph.evaluateCondition(edge(condition), graph, value).status;

  assert.equal(status(null, true), 'true');
  assert.equal(status(null, false), 'false');
  assert.equal(status({ op: 'is', value: false }, false), 'true');
  assert.equal(status({ op: 'is', value: false }, true), 'false');
  assert.equal(status({ op: 'is', value: true }, true), 'true');
  assert.equal(status({ op: 'is', value: true }, false), 'false');
  assert.equal(status(null, 'unknown'), 'unknown');
  assert.equal(status(null, undefined), 'unknown');
});

test('boolean condition guidance uses pass-through and negation terminology', () => {
  const graph = exampleGraph();
  const hints = RTGraph.validate(graph).filter(issue => issue.level === 'hint');
  const capability = RTGraph.findNode(graph, 'capability');
  const input = RTGraph.portOf(capability, 'in_1', graph);
  const text = hints.map(issue => issue.zh + '\n' + issue.en).join('\n') + '\n' + input.desc;

  assert.doesNotMatch(text, /= (?:true|false)/);
  assert.match(text, /直接通过/);
  assert.match(text, /取反/);
  assert.match(text, /pass(?:es)? through/i);
  assert.match(text, /negat/i);
});

test('unknown upstream values propagate as unknown, never as false', () => {
  const graph = minimalTree().root;
  graph.nodes.push({
    id: 'score', type: 'question', question_type: 'score', instructions: '评分。',
    criteria: [1, 10], position: { x: 0, y: 0 },
  });
  const numeric = RTGraph.evaluateCondition(scoreEdge({ op: 'gt', value: 0.5 }), graph, 'unknown');
  assert.equal(numeric.status, 'unknown');
  assert.equal(numeric.result, 'unknown');
  assert.equal(numeric.result === false, false);
});

test('invalid conditions are reported with a specific reason', () => {
  const graph = minimalTree().root;
  const target = targetOf(graph);
  graph.nodes.push({
    id: 'score', type: 'question', question_type: 'score', instructions: '评分。',
    criteria: [1, 10], position: { x: 0, y: 0 },
  });
  assert.equal(RTGraph.conditionInvalidReason(scoreEdge(null), graph), '数值输入必须配置比较条件');
  assert.match(RTGraph.conditionInvalidReason(scoreEdge({ op: 'is', value: true }), graph), /算子/);
  assert.match(RTGraph.conditionInvalidReason(scoreEdge({ op: 'gt', value: NaN }), graph), /有限数值/);
  assert.match(RTGraph.conditionInvalidReason(scoreEdge({ op: 'gt', value: 1e10 }), graph), /1e9/);

  const booleanEdge = {
    id: 'e-start-target', source: 'start', source_port: 'out',
    target: target.id, target_port: 'in_1', condition: { op: 'gt', value: 0.5 },
  };
  assert.match(RTGraph.conditionInvalidReason(booleanEdge, graph), /布尔/);

  const result = RTGraph.evaluateCondition(scoreEdge(null), graph, 0.9);
  assert.equal(result.status, 'invalid');
  assert.equal(result.result, 'unknown');
  assert.ok(result.reason);
});

/* ── 3. 端口 / 类型 ─────────────────────────────────────────────────── */

test('port registry matches the graph v7 contract', () => {
  const graph = exampleGraph();
  const capability = graph.nodes.find(node => node.id === 'capability');
  const selected = RTGraph.portOf(capability, 'selected.easy', graph);
  const prob = RTGraph.portOf(capability, 'prob.easy', graph);
  assert.equal(selected.type, 'boolean');
  assert.equal(selected.dir, 'out');
  assert.equal(prob.type, 'number');
  assert.equal(RTGraph.portOf(capability, 'prob.easy', graph).group, 'option:easy');
  assert.equal(RTGraph.portOf(capability, 'nope', graph), null);

  const domain = graph.nodes.find(node => node.id === 'domain');
  assert.deepEqual(
    RTGraph.portsOf(domain, graph).filter(port => port.dir === 'out').map(port => port.id).sort(),
    ['no', 'yes'],
  );
  assert.ok(RTGraph.portsOf(domain, graph).filter(port => port.dir === 'out').every(port => port.type === 'number'));

  const condition = graph.nodes.find(node => node.id === 'cond-text');
  assert.equal(RTGraph.portOf(condition, 'out', graph).type, 'boolean');

  const logic = graph.nodes.find(node => node.id === 'and-power');
  const slots = RTGraph.portsOf(logic, graph).filter(port => port.slot);
  assert.equal(slots.length >= 2, true);
  assert.ok(slots.filter(port => port.occupied).every(port => port.type === 'boolean'));
  assert.equal(RTGraph.portOf(logic, 'out', graph).type, 'boolean');

  const target = graph.nodes.find(node => node.id === 'power-target');
  assert.ok(RTGraph.portsOf(target, graph).every(port => port.slot && port.type === 'boolean'));

  graph.nodes.push({
    id: 'score', type: 'question', question_type: 'score', instructions: '评分。',
    criteria: [1, 10], position: { x: 0, y: 0 },
  });
  assert.equal(RTGraph.portOf(graph.nodes.find(node => node.id === 'score'), 'value', graph).type, 'number');

  assert.equal(RTGraph.edgeType(graph.edges.find(edge => edge.source_port === 'prob.strong'), graph), 'number');
  assert.equal(RTGraph.edgeType(graph.edges.find(edge => edge.source_port === 'selected.strong'), graph), 'boolean');
});

test('slot numbers are stable after removals and reuse the smallest hole', () => {
  const graph = minimalTree().root;
  const target = targetOf(graph);
  const extra = {
    id: 'cond', type: 'condition', source: 'periods', periods: ['peak'],
    position: { x: 0, y: 0 },
  };
  graph.nodes.push(extra);
  assert.equal(RTGraph.addEdge(graph, {
    source: 'cond', source_port: 'out', target: target.id, target_port: 'in_2',
  }).ok, true);
  assert.equal(RTGraph.addEdge(graph, {
    source: 'cond', source_port: 'out', target: target.id, target_port: 'in_3',
  }).ok, true);
  assert.equal(RTGraph.nextSlot(graph, target.id), 'in_4');

  const third = graph.edges.find(edge => edge.target === target.id && edge.target_port === 'in_3');
  assert.equal(RTGraph.removeEdge(graph, third.id).ok, true);
  assert.equal(RTGraph.nextSlot(graph, target.id), 'in_3');
  assert.deepEqual(
    graph.edges.filter(edge => edge.target === target.id).map(edge => edge.target_port).sort(),
    ['in_1', 'in_2'],
  );
});

/* ── 4. 连线合法性 ─────────────────────────────────────────────────── */

test('one output port can fan out to several slots', () => {
  const graph = minimalTree().root;
  graph.nodes.push({
    id: 'q1', type: 'question', question_type: 'noul', instructions: '是否需要？',
    position: { x: 0, y: 0 },
  });
  assert.equal(RTGraph.canConnect(graph, {
    source: 'start', source_port: 'out', target: 'q1', target_port: 'in_1',
  }).ok, true);
  const added = RTGraph.addEdge(graph, {
    source: 'start', source_port: 'out', target: 'q1', target_port: 'in_1',
  });
  assert.equal(added.ok, true);
  assert.equal(RTGraph.edgeType(added.edge, graph), 'boolean');
  assert.equal(added.edge.condition, null);
  assert.equal(RTGraph.canConnect(graph, {
    source: 'start', source_port: 'out', target: 'q1', target_port: 'in_2',
  }).ok, true);
});

test('connect rejects self, duplicate, occupied slots and cycles', () => {
  const graph = minimalTree().root;
  const target = targetOf(graph);

  const self = RTGraph.canConnect(graph, { source: 'start', source_port: 'out', target: 'start', target_port: 'in_1' });
  assert.equal(self.ok, false);
  assert.match(self.reason, /自身/);

  const duplicate = RTGraph.canConnect(graph, {
    source: 'start', source_port: 'out', target: target.id, target_port: 'in_1',
  });
  assert.equal(duplicate.ok, false);
  assert.match(duplicate.reason, /已存在/);

  graph.nodes.push({
    id: 'cond', type: 'condition', source: 'periods', periods: ['peak'],
    position: { x: 0, y: 0 },
  });
  const occupied = RTGraph.canConnect(graph, {
    source: 'cond', source_port: 'out', target: target.id, target_port: 'in_1',
  });
  assert.equal(occupied.ok, false);
  assert.match(occupied.reason, /槽位|占用/);

  graph.nodes.push(
    { id: 'and-1', type: 'logic', operator: 'and', position: { x: 0, y: 0 } },
    { id: 'and-2', type: 'logic', operator: 'and', position: { x: 0, y: 0 } },
  );
  assert.equal(RTGraph.addEdge(graph, {
    source: 'start', source_port: 'out', target: 'and-1', target_port: 'in_1',
  }).ok, true);
  assert.equal(RTGraph.addEdge(graph, {
    source: 'and-1', source_port: 'out', target: 'and-2', target_port: 'in_1',
  }).ok, true);
  const cycle = RTGraph.canConnect(graph, {
    source: 'and-2', source_port: 'out', target: 'and-1', target_port: 'in_2',
  });
  assert.equal(cycle.ok, false);
  assert.match(cycle.reason, /环/);
  assert.equal(RTGraph.canConnect(graph, {
    source: 'cond', source_port: 'out', target: 'no-such-node', target_port: 'in_1',
  }).ok, false);
});

test('canConnect tolerates malformed edge entries kept by import instead of throwing', () => {
  const tree = minimalTree();
  const graph = tree.root;
  const target = targetOf(graph);
  /* parseImport 故意保留非对象 entry 以便 validate 报 graph_parse_error；
     端口探测/快速创建不能因此抛异常。 */
  graph.edges.push(null, 42, 'not-an-edge', [1, 2]);
  const check = RTGraph.canConnect(graph, {
    source: 'start', source_port: 'out', target: target.id, target_port: 'in_2',
  });
  assert.equal(check.ok, true, 'a trailing malformed edge blocked a valid probe');
  const duplicate = RTGraph.canConnect(graph, {
    source: 'start', source_port: 'out', target: target.id, target_port: 'in_1',
  });
  assert.equal(duplicate.ok, false);
  assert.match(duplicate.reason, /已存在/);
  assert.equal(RTGraph.canConnect(graph, {
    source: 'start', source_port: 'out', target: target.id, target_port: 'in_1',
  }).ok, false);
  const imported = RTDocument.parseImport(JSON.stringify(Object.assign({
    kind: 'sr-routing-graph', version: 7, name: 'x', root_token_id: 0, enabled: false, default: false, timezone: 'Asia/Shanghai',
    sticky: { enabled: false, ttl_seconds: 1800 }, root: graph,
  }, documentRuntime(['qwen3-8b']))));
  assert.equal(imported.ok, false, 'non-object edges made parseImport return ok');
  assert.equal(hardIssues(imported.issues).some(issue => issue.code === 'graph_parse_error'), true,
    'malformed edge entries must still surface as a validation issue');
});

test('addEdge writes default conditions and stable unique ids', () => {
  const graph = minimalTree().root;
  const target = targetOf(graph);
  graph.nodes.push(
    { id: 'score', type: 'question', question_type: 'score', instructions: '评分。', criteria: [1, 10], position: { x: 0, y: 0 } },
    { id: 'q1', type: 'question', question_type: 'noul', instructions: '是否需要？', position: { x: 0, y: 0 } },
  );
  const numeric = RTGraph.addEdge(graph, {
    source: 'score', source_port: 'value', target: 'q1', target_port: 'in_1',
  });
  assert.equal(numeric.ok, true);
  assert.deepEqual(numeric.edge.condition, { op: 'gt', value: 0.5 });
  assert.equal(numeric.edge.source_port, 'value');
  assert.ok(numeric.edge.id);

  const boolean = RTGraph.addEdge(graph, {
    source: 'start', source_port: 'out', target: 'q1', target_port: 'in_2',
  });
  assert.equal(boolean.ok, true);
  assert.equal(boolean.edge.condition, null);

  const ids = graph.edges.map(edge => edge.id);
  assert.equal(new Set(ids).size, ids.length);
  assert.equal(RTGraph.addEdge(graph, {
    source: 'start', source_port: 'out', target: target.id, target_port: 'in_1',
  }).ok, false);
});

/* ── 5. 校验（可达性 / 结构） ───────────────────────────────────────── */

test('conditions are reached through edges, not a phase-0 seed', () => {
  const graph = {
    id: 'root',
    type: 'graph',
    nodes: [
      { id: 'start', type: 'start', position: { x: 0, y: 0 } },
      { id: 'cond', type: 'condition', source: 'text', contains_any: ['抢修'], position: { x: 0, y: 0 } },
      { id: 'q', type: 'question', question_type: 'noul', instructions: '是否需要？', position: { x: 0, y: 0 } },
      { id: 'target', type: 'target', models: [{ model: 'qwen3-8b' }], priority: 1, position: { x: 0, y: 0 } },
    ],
    /* v7 单根：condition 必须从 start 连入，问题才能沿着它被到达。 */
    edges: [
      { id: 'e1', source: 'start', source_port: 'out', target: 'target', target_port: 'in_1', condition: null },
      { id: 'e-start-cond', source: 'start', source_port: 'out', target: 'cond', target_port: 'in_1', condition: null },
      { id: 'e2', source: 'cond', source_port: 'out', target: 'q', target_port: 'in_1', condition: null },
    ],
    error_fallback: 'target',
  };
  assert.deepEqual(hardIssues(RTGraph.validate(graph)), []);

  /* 摘掉 start→cond：condition 与它下游的问题都不可达（condition 不再是 BFS 种子）。 */
  graph.edges = graph.edges.filter(edge => edge.id !== 'e-start-cond');
  const issues = RTGraph.validate(graph);
  assert.ok(issues.some(issue =>
    issue.code === 'node_unreachable' && issue.node_id === 'cond' && issue.params.kind === 'condition'));
  assert.ok(issues.some(issue =>
    issue.code === 'node_unreachable' && issue.node_id === 'q' && issue.params.kind === 'question'));
  assert.equal(issues.some(issue => issue.code === 'question_unreachable'), false);
});

test('validate reports structural problems with locatable codes', () => {
  const graph = minimalTree().root;
  const target = targetOf(graph);
  graph.nodes.push({ id: 'mystery', type: 'mystery', position: { x: 0, y: 0 } });
  graph.nodes.push({ id: 'start', type: 'start', position: { x: 0, y: 0 } });
  graph.edges.push({
    id: 'e-dup-slot', source: 'start', source_port: 'out',
    target: target.id, target_port: 'in_1', condition: null,
  });
  graph.error_fallback = null;

  const issues = RTGraph.validate(graph);
  const codes = codesOf(issues);
  assert.ok(codes.includes('graph_parse_error'));
  assert.ok(codes.includes('duplicate_node_id'));
  assert.ok(codes.includes('start_count'));
  assert.ok(issues.some(issue => issue.code === 'slot_conflict' && issue.node_id === target.id && issue.port === 'in_1' && issue.edge_id));
  assert.ok(issues.some(issue => issue.code === 'fallback_missing' && issue.port === 'error_fallback'));
  graph.error_fallback = 'missing-target';
  assert.ok(RTGraph.validate(graph).some(issue => issue.code === 'fallback_missing' && issue.node_id === 'missing-target'));
  assert.ok(issues.every(issue => typeof issue.zh === 'string' && issue.zh.length > 0));
  assert.ok(issues.every(issue => typeof issue.en === 'string' && issue.en.length > 0));
});

test('validate rejects NOT and enforces AND/OR at least two slots', () => {
  const graph = minimalTree().root;
  graph.nodes.push(
    { id: 'and', type: 'logic', operator: 'and', position: { x: 0, y: 0 } },
    { id: 'not', type: 'logic', operator: 'not', position: { x: 0, y: 0 } },
  );
  assert.equal(RTGraph.addEdge(graph, {
    source: 'start', source_port: 'out', target: 'and', target_port: 'in_1',
  }).ok, true);
  const issues = RTGraph.validate(graph);
  assert.ok(issues.some(issue => issue.code === 'logic_operator_invalid' && issue.node_id === 'not'));
  assert.ok(issues.some(issue => issue.code === 'logic_slot_count' && issue.node_id === 'and'));
});

test('legacy NOT import is rejected without migration or draft mutation', () => {
  const original = legacyNotTree();
  const before = JSON.stringify(original);
  const parsed = RTDocument.parseImport(importText(original));
  assert.equal(parsed.ok, false);
  assert.equal(parsed.tree, undefined);
  assert.ok(parsed.issues.some(issue =>
    issue.code === 'logic_operator_invalid' && issue.node_id === 'legacy-not'));
  assert.equal(JSON.stringify(original), before);
});


test('unknown fields on a rejected NOT node cannot disappear during import', () => {
  const original = legacyNotTree();
  original.root.nodes.find(node => node.id === 'legacy-not').unexpected = true;
  const parsed = RTDocument.parseImport(importText(original));
  assert.equal(parsed.ok, false);
  assert.equal(parsed.tree, undefined);
  assert.ok(parsed.issues.some(issue => issue.code === 'graph_parse_error'));
});

test('validate reports dangling ports, invalid conditions and question config', () => {
  const graph = minimalTree().root;
  const target = targetOf(graph);
  graph.nodes.push({
    id: 'choice', type: 'question', question_type: 'choice', instructions: '',
    options: [
      { key: 'a', label: '', capability: '' },
      { key: 'a', label: '重复', capability: '说明' },
    ],
    position: { x: 0, y: 0 },
  });
  graph.nodes.push({
    id: 'score', type: 'question', question_type: 'score', instructions: '评分。',
    criteria: [1], position: { x: 0, y: 0 },
  });
  graph.nodes.push({
    id: 'cond', type: 'condition', source: 'text', contains_any: [], position: { x: 0, y: 0 },
  });
  graph.edges.push({
    id: 'e-dangling-port', source: 'choice', source_port: 'selected.gone',
    target: target.id, target_port: 'in_2', condition: null,
  });
  graph.edges.push({
    id: 'e-bad-numeric', source: 'score', source_port: 'value',
    target: target.id, target_port: 'in_3', condition: null,
  });

  const codes = codesOf(RTGraph.validate(graph));
  assert.ok(codes.includes('edge_port_missing'));
  assert.ok(codes.includes('numeric_edge_condition_missing'));
  assert.ok(codes.includes('question_incomplete'));
  assert.ok(codes.includes('score_criteria_invalid'));
  assert.ok(codes.includes('condition_config_invalid'));
});

/* ── 6. 自动布局 / 导入导出 ─────────────────────────────────────────── */

test('layoutPositions lays the graph out by DAG depth', () => {
  const graph = exampleGraph();
  const positions = RTGraph.layoutPositions('dag', graph);
  assert.deepEqual(Object.keys(positions).sort(), graph.nodes.map(node => node.id).sort());
  for (const position of Object.values(positions)) {
    assert.equal(Number.isFinite(position.x), true);
    assert.equal(Number.isFinite(position.y), true);
  }
  assert.equal(positions.start.x < positions['power-target'].x, true);
  assert.equal(positions['capability'].x < positions['and-power'].x, true);
  assert.deepEqual(RTGraph.layoutPositions('dag', graph), positions);
});

test('import fills missing positions with the DAG layout', () => {
  const root = readExample();
  root.nodes.forEach(node => { delete node.position; });
  const text = JSON.stringify(Object.assign({
    kind: 'sr-routing-graph', version: 7, name: '电力示例', root_token_id: 0, enabled: false, default: false, timezone: 'Asia/Shanghai',
    sticky: { enabled: false, ttl_seconds: 1800 }, root,
  }, exampleRuntime()));
  const result = RTDocument.parseImport(text);
  assert.equal(result.ok, true);
  for (const node of result.tree.root.nodes) {
    assert.equal(Number.isFinite(node.position.x), true, node.id + '.x');
    assert.equal(Number.isFinite(node.position.y), true, node.id + '.y');
  }
  assert.ok(new Set(result.tree.root.nodes.map(node => node.position.x)).size > 1);
  assert.ok(new Set(result.tree.root.nodes.map(node => node.position.y)).size > 2);

  const again = RTDocument.parseImport(text);
  assert.deepEqual(
    again.tree.root.nodes.map(node => [node.id, node.position]),
    result.tree.root.nodes.map(node => [node.id, node.position]),
  );
});

test('serialize and parseImport round-trip the complete envelope', () => {
  const tree = {
    name: '电力优先决策组',
    timezone: 'Asia/Shanghai',
    sticky: { enabled: true, ttl_seconds: 1800 },
    root: readExample(),
    runtime: exampleRuntime(),
  };
  const text = RTDocument.serialize(tree);
  const exported = JSON.parse(text);
  assert.equal(exported.kind, 'sr-routing-graph');
  assert.equal(exported.version, 7);
  assert.equal(exported.name, tree.name);
  assert.equal(exported.root_token_id, 0);
  assert.equal(exported.enabled, false);
  assert.equal(exported.default, false);
  assert.equal(exported.timezone, tree.timezone);
  assert.deepEqual(exported.sticky, tree.sticky);
  assert.equal(exported.root.nodes.length, 14);
  assert.equal(exported.root.edges.length, 16);

  const result = RTDocument.parseImport(text);
  assert.equal(result.ok, true);
  assert.equal(RTDocument.behaviorCanonical(result.tree), RTDocument.behaviorCanonical(tree));
  assert.equal(result.tree.name, tree.name);
  assert.equal(result.tree.timezone, tree.timezone);
  assert.deepEqual(result.tree.sticky, tree.sticky);
  assert.deepEqual(result.tree.root.error_fallback, 'light-target');
  assert.equal(hardIssues(result.issues).length, 0);
  assert.equal(result.issues.filter(issue => issue.level === 'hint').length, 4);

  const rewritten = RTDocument.parseImport(RTDocument.serialize(result.tree));
  assert.equal(RTDocument.behaviorCanonical(rewritten.tree), RTDocument.behaviorCanonical(tree));
});

test('legacy, v5, v6 and version-2 imports are rejected with the fixed message', () => {
  const expected = '只接受 sr-routing-graph v7（本期不做旧格式兼容与转换）';
  const payloads = [
    JSON.stringify({ kind: 'sr-routing-graph', version: 5, name: 'v5 旧版本', root_token_id: 0,
      root: { type: 'graph', nodes: [], edges: [] } }),
    JSON.stringify({ kind: 'sr-routing-graph', version: 6, name: 'v6 旧版本', root_token_id: 0,
      root: { type: 'graph', nodes: [], edges: [] } }),
    JSON.stringify({ kind: 'sr-routing-graph', version: 2, name: '旧版本', root: { type: 'graph', nodes: [], edges: [] } }),
    JSON.stringify({ kind: 'sr-routing-graph', version: '2', root: { type: 'graph', nodes: [], edges: [] } }),
    JSON.stringify({ version: 3, name: '没有 kind', root: { type: 'graph', nodes: [], edges: [] } }),
    JSON.stringify({ kind: 'jev', version: 3, root: { type: 'jev', branches: [] } }),
  ];
  for (const text of payloads) {
    const result = RTDocument.parseImport(text);
    assert.equal(result.ok, false, text);
    assert.equal(result.error, expected, text);
    /* 版本门既给固定文案也留一条 graph_parse_error：调用方（toast/QA）按码分流。 */
    assert.deepEqual(result.issues.map(issue => issue.code), ['graph_parse_error'], text);
    assert.equal(result.issues[0].zh, expected, text);
  }

  const malformed = RTDocument.parseImport('{not json');
  assert.equal(malformed.ok, false);
  assert.match(malformed.error, /JSON/);
  assert.equal(RTDocument.parseImport('[]').ok, false);
});

test('kind/version-correct v7 documents with a malformed root report graph_parse_error', () => {
  const payloads = [
    JSON.stringify({ kind: 'sr-routing-graph', version: 7, root: { type: 'jev', branches: [] } }),
    JSON.stringify({ kind: 'sr-routing-graph', version: 7, root: { type: 'graph', nodes: {} } }),
    JSON.stringify({ kind: 'sr-routing-graph', version: 7, name: '没有 root' }),
  ];
  for (const text of payloads) {
    const result = RTDocument.parseImport(text);
    assert.equal(result.ok, false, text);
    assert.notEqual(result.error, RTDocument.REJECT_MESSAGE, text);
    assert.equal(result.issues.length, 1, text);
    const issue = result.issues[0];
    assert.equal(issue.code, 'graph_parse_error', text);
    assert.equal(issue.level, 'hard', text);
    assert.match(issue.zh, /图解析失败/);
    assert.match(issue.en, /Graph parse failed/);
    assert.equal(issue.node_id, '');
    assert.equal(issue.edge_id, '');
    assert.equal(issue.port, '');
  }
});

/* ── 7. 新建 / 删除 / 选项级联 ──────────────────────────────────────── */

test('otherwise_target import is rejected as an unknown field', () => {
  const raw = JSON.parse(RTDocument.serialize(minimalTree()));
  raw.root.otherwise_target = raw.root.error_fallback;
  const result = RTDocument.parseImport(JSON.stringify(raw));
  assert.equal(result.ok, false);
  assert.match(result.error, /未知字段/);
  const issue = result.issues.find(item => item.code === 'graph_parse_error');
  assert.ok(issue);
  assert.match(issue.zh, /graph 含未知字段：otherwise_target/);
  assert.match(issue.en, /graph has unknown fields: otherwise_target/);
});

test('createMinimalTree builds a saveable start-to-target graph', () => {
  const tree = minimalTree();
  const graph = tree.root;
  assert.equal(tree.timezone, 'Asia/Shanghai');
  assert.deepEqual(tree.sticky, { enabled: false, ttl_seconds: 1800 });
  assert.equal(graph.type, 'graph');
  assert.equal(graph.id, 'root');
  assert.equal(graph.nodes.filter(node => node.type === 'start').length, 1);
  const targets = graph.nodes.filter(node => node.type === 'target');
  assert.equal(targets.length, 1);
  assert.equal(targets[0].priority, 1);
  assert.deepEqual(targets[0].models, [{ model: 'qwen3-8b' }]);
  assert.equal('strategy' in targets[0], false);
  assert.equal('capability' in targets[0], false);
  assert.equal(graph.error_fallback, targets[0].id);
  assert.equal(graph.edges.length, 1);
  assert.equal(graph.edges[0].source, 'start');
  assert.equal(graph.edges[0].source_port, 'out');
  assert.equal(graph.edges[0].condition, null);
  assert.deepEqual(hardIssues(RTGraph.validate(graph)), []);
  assert.equal(RTDocument.changeKind(tree, RTSchema.clone(tree)), 'clean');
});

test('removeNode atomically removes the node, its edges and fallback references', () => {
  const graph = minimalTree().root;
  const target = targetOf(graph);
  graph.nodes.push({
    id: 'q1', type: 'question', question_type: 'noul', instructions: '是否需要？',
    position: { x: 0, y: 0 },
  });
  assert.equal(RTGraph.addEdge(graph, {
    source: 'start', source_port: 'out', target: 'q1', target_port: 'in_1',
  }).ok, true);
  const removed = RTGraph.removeNode(graph, 'q1');
  assert.equal(removed.ok, true);
  assert.equal(removed.node.id, 'q1');
  assert.equal(removed.edges.length, 1);
  assert.equal(graph.nodes.some(node => node.id === 'q1'), false);
  assert.equal(graph.edges.some(edge => edge.source === 'q1' || edge.target === 'q1'), false);

  const removedTarget = RTGraph.removeNode(graph, target.id);
  assert.equal(removedTarget.ok, true);
  assert.equal(graph.nodes.some(node => node.id === target.id), false);
  assert.equal(graph.edges.length, 0);
  assert.equal(graph.error_fallback, null);
  assert.ok(removedTarget.fallbackCleared.includes('error_fallback'));

  const missing = RTGraph.removeNode(graph, 'no-such-node');
  assert.equal(missing.ok, false);
  assert.ok(missing.reason);
});

test('removeEdge removes only the targeted edge', () => {
  const graph = minimalTree().root;
  const target = targetOf(graph);
  graph.nodes.push({
    id: 'cond', type: 'condition', source: 'periods', periods: ['peak'],
    position: { x: 0, y: 0 },
  });
  const added = RTGraph.addEdge(graph, {
    source: 'cond', source_port: 'out', target: target.id, target_port: 'in_2',
  });
  assert.equal(RTGraph.removeEdge(graph, added.edge.id).ok, true);
  assert.equal(graph.edges.some(edge => edge.id === added.edge.id), false);
  assert.equal(graph.edges.length, 1);
  assert.equal(RTGraph.removeEdge(graph, added.edge.id).ok, false);
});

test('removeOption cascades selected/prob edges and leaves other ports intact', () => {
  const { graph } = choiceGraph();
  const removed = RTGraph.removeOption(graph, 'capability', 'easy');
  assert.equal(removed.ok, true);
  assert.equal(removed.option.key, 'easy');
  assert.equal(removed.edges.length, 2);
  assert.deepEqual(removed.edges.map(edge => edge.source_port).sort(), ['prob.easy', 'selected.easy']);
  const node = graph.nodes.find(item => item.id === 'capability');
  assert.deepEqual(node.options.map(option => option.key), ['standard', 'strong']);
  assert.ok(graph.edges.every(edge => !/\.easy$/.test(edge.source_port)));
  assert.ok(graph.edges.some(edge => edge.source_port === 'selected.standard'));

  assert.equal(RTGraph.removeOption(graph, 'capability', 'easy').ok, false);
  assert.equal(RTGraph.removeOption(graph, 'no-such-node', 'standard').ok, false);
});

test('renameOptionKey rewrites source ports and keeps edge identity and conditions', () => {
  const { graph } = choiceGraph();
  const beforeIds = graph.edges.map(edge => edge.id);
  const result = RTGraph.renameOptionKey(graph, 'capability', 'easy', 'light');
  assert.equal(result.ok, true);
  assert.equal(result.key, 'light');
  assert.equal(result.edges.length, 2);
  assert.equal(graph.nodes.find(node => node.id === 'capability').options[0].key, 'light');
  assert.ok(graph.edges.some(edge => edge.source_port === 'selected.light'));
  assert.ok(graph.edges.some(edge => edge.source_port === 'prob.light'));
  assert.ok(graph.edges.every(edge => !/\.easy$/.test(edge.source_port)));
  assert.deepEqual(graph.edges.map(edge => edge.id), beforeIds);
  assert.deepEqual(
    graph.edges.find(edge => edge.source_port === 'prob.light').condition,
    { op: 'gt', value: 0.5 },
  );
  assert.equal(RTGraph.portOf(graph.nodes.find(node => node.id === 'capability'), 'selected.light', graph).type, 'boolean');
});

test('renameOptionKey refuses conflicts and invalid keys without mutating the graph', () => {
  const { graph } = choiceGraph();
  const snapshot = RTSchema.clone(graph);

  const conflict = RTGraph.renameOptionKey(graph, 'capability', 'easy', 'standard');
  assert.equal(conflict.ok, false);
  assert.match(conflict.reason, /已存在/);
  assert.deepEqual(graph, snapshot);

  assert.equal(RTGraph.renameOptionKey(graph, 'capability', 'easy', '').ok, false);
  assert.equal(RTGraph.renameOptionKey(graph, 'capability', 'easy', '   ').ok, false);
  assert.equal(RTGraph.renameOptionKey(graph, 'capability', 'easy', 'has space').ok, false);
  assert.equal(RTGraph.renameOptionKey(graph, 'capability', 'nope', 'other').ok, false);
  assert.equal(RTGraph.renameOptionKey(graph, 'no-such-node', 'a', 'b').ok, false);
});

test('renameOptionKey handles port names that collide with Object.prototype properties', () => {
  const { graph, target } = choiceGraph();
  /* 含原型属性名的非法端口边：旧实现用 {} 查表会把 mapping['toString'] 命中
     Object.prototype.toString（truthy），把这条无关边的端口改写成函数。 */
  graph.edges.push({
    id: 'e-prototype-junk',
    source: 'capability',
    source_port: 'toString',
    target: target.id,
    target_port: 'in_5',
    condition: null,
  });
  /* constructor / toString 是 Object.prototype 上的名字：端口映射必须用无原型对象。 */
  const toConstructor = RTGraph.renameOptionKey(graph, 'capability', 'easy', 'constructor');
  assert.equal(toConstructor.ok, true);
  assert.equal(toConstructor.key, 'constructor');
  assert.equal(toConstructor.edges.length, 2, 'the foreign toString edge must not join the rename');
  assert.ok(graph.edges.some(edge => edge.source_port === 'selected.constructor'));
  assert.ok(graph.edges.some(edge => edge.source_port === 'prob.constructor'));
  assert.equal(graph.edges.find(edge => edge.id === 'e-prototype-junk').source_port, 'toString',
    'prototype-named foreign port was rewritten through Object.prototype');
  assert.equal(RTGraph.portOf(graph.nodes.find(node => node.id === 'capability'),
    'selected.constructor', graph).type, 'boolean');

  const toToString = RTGraph.renameOptionKey(graph, 'capability', 'constructor', 'toString');
  assert.equal(toToString.ok, true);
  assert.equal(toToString.key, 'toString');
  assert.equal(toToString.edges.length, 2);
  assert.ok(graph.edges.some(edge => edge.source_port === 'selected.toString'));
  assert.ok(graph.edges.some(edge => edge.source_port === 'prob.toString'));
  assert.ok(graph.edges.every(edge => !/\.constructor$/.test(edge.source_port)));
  assert.equal(graph.edges.find(edge => edge.id === 'e-prototype-junk').source_port, 'toString');

  const back = RTGraph.renameOptionKey(graph, 'capability', 'toString', 'valueOf');
  assert.equal(back.ok, true);
  assert.ok(graph.edges.some(edge => edge.source_port === 'selected.valueOf'));
  assert.ok(graph.edges.some(edge => edge.source_port === 'prob.valueOf'));
  assert.equal(graph.edges.find(edge => edge.id === 'e-prototype-junk').source_port, 'toString');
});

/* ── 8. 行为 canonical / changeKind ─────────────────────────────────── */

test('changeKind separates display fields from behavior fields', () => {
  const before = minimalTree();
  const cases = [];

  const title = RTSchema.clone(before);
  title.root.nodes[1].title = '兜底目标';
  cases.push([title, 'display']);

  /* 已下线的 target 字段不再参与任何 canonical：改它等同于没有改动。 */
  const legacy = RTSchema.clone(before);
  legacy.root.nodes[1].capability = '兜底说明';
  legacy.root.nodes[1].strategy = 'least_inflight';
  cases.push([legacy, 'clean']);

  const renamed = RTSchema.clone(before);
  renamed.name = '另一个名字';
  cases.push([renamed, 'display']);

  const layout = RTSchema.clone(before);
  layout.root.nodes[1].position = { x: 640, y: 480 };
  cases.push([layout, 'layout']);

  // 节点/边数组重排 + 边 id 变化不是行为变化。
  const reordered = RTSchema.clone(before);
  reordered.root.nodes.reverse();
  reordered.root.edges[0].id = 'renamed-edge-id';
  cases.push([reordered, 'clean']);

  const threshold = RTSchema.clone(before);
  threshold.root.edges[0].condition = { op: 'is', value: true };
  cases.push([threshold, 'behavior']);

  const sticky = RTSchema.clone(before);
  sticky.sticky.enabled = true;
  cases.push([sticky, 'behavior']);

  for (const [after, expected] of cases) {
    assert.equal(RTDocument.changeKind(before, after), expected);
  }
  assert.equal(RTDocument.changeKind(before, RTSchema.clone(before)), 'clean');
  assert.equal(RTDocument.behaviorCanonical(before), RTDocument.behaviorCanonical(reordered));
  assert.notEqual(RTDocument.behaviorCanonical(before), RTDocument.behaviorCanonical(threshold));
});

test('behaviorCanonical orders nodes by id and edges by slot number', () => {
  const tree = minimalTree();
  const graph = tree.root;
  graph.nodes.push(
    { id: 'target-0', type: 'target', models: [{ model: 'qwen3-8b' }], priority: 2, position: { x: 0, y: 0 } },
    { id: 'target-2', type: 'target', models: [{ model: 'qwen3-8b' }], priority: 3, position: { x: 0, y: 0 } },
  );
  const slot = (target, port, id) => ({
    id, source: 'start', source_port: 'out', target, target_port: port, condition: null,
  });
  /* 数组顺序故意打乱：target 升序 → 槽位号数值升序（in_10 排在 in_2 之后）。 */
  graph.edges.unshift(
    slot('target-2', 'in_10', 'e-target-2'),
    slot('target-1', 'in_2', 'e-target-1-in-2'),
    slot('target-0', 'in_1', 'e-target-0'),
  );
  const canonical = RTDocument.behaviorCanonical(tree);
  assert.equal(typeof canonical, 'string');
  const payload = JSON.parse(canonical);
  assert.equal(payload.timezone, tree.timezone);
  assert.deepEqual(payload.sticky, { enabled: false, ttl_seconds: 1800 });
  assert.equal(payload.root.type, 'graph');
  assert.deepEqual(payload.root.nodes.map(node => node.id),
    ['start', 'target-0', 'target-1', 'target-2']);
  assert.deepEqual(payload.root.edges.map(edge => edge.target + ':' + edge.target_port),
    ['target-0:in_1', 'target-1:in_1', 'target-1:in_2', 'target-2:in_10'],
    'canonical edges are not sorted by target then numeric slot');
  assert.equal('position' in payload.root.nodes[0], false);
  assert.equal('title' in payload.root.nodes[0], false);
  assert.equal('capability' in payload.root.nodes[2], false);
  assert.equal('id' in payload.root.edges[0], false);

  for (const node of payload.root.nodes) {
    if (node.type === 'target') {
      assert.equal('strategy' in node, false);
      assert.equal('capability' in node, false);
    }
  }
});

test('parseImport output is behavior-stable across coordinate-only round trips', () => {
  const tree = {
    name: '坐标测试', timezone: 'Asia/Shanghai',
    sticky: { enabled: true, ttl_seconds: 600 }, root: readExample(),
    runtime: exampleRuntime(),
  };
  const imported = RTDocument.parseImport(RTDocument.serialize(tree));
  assert.equal(imported.ok, true);
  const moved = RTSchema.clone(imported.tree);
  moved.root.nodes.forEach((node, index) => { node.position = { x: index * 13, y: index * 7 }; });
  assert.equal(RTDocument.changeKind(imported.tree, moved), 'layout');
  assert.equal(RTDocument.behaviorCanonical(imported.tree), RTDocument.behaviorCanonical(moved));
});

/* ── 9. 健壮性回归（Task 9 fix round） ──────────────────────────────── */

test('parseImport validates canvas coordinates instead of coercing null', () => {
  /* 旧格式把坐标写在 node.position；新格式只在顶层 canvas，非法坐标必须拒绝而不是补 0。 */
  const document = JSON.parse(importText(minimalTree()));
  document.root.nodes.forEach(node => { delete node.position; });

  document.canvas = { start: { x: null, y: null } };
  const rejected = RTDocument.parseImport(JSON.stringify(document));
  assert.equal(rejected.ok, false, 'null canvas coordinates were accepted');
  assert.ok(rejected.issues.some(issue => issue.code === 'graph_parse_error'));

  /* 0 是合法坐标：不能被当成缺失而改写成自动布局。 */
  document.canvas = { start: { x: 0, y: 0 } };
  const result = RTDocument.parseImport(JSON.stringify(document));
  assert.equal(result.ok, true, JSON.stringify(result.issues));
  const start = result.tree.root.nodes.find(node => node.id === 'start');
  assert.deepEqual(start.position, { x: 0, y: 0 });
  for (const node of result.tree.root.nodes) {
    assert.equal(Number.isFinite(node.position.x), true, node.id + '.x');
    assert.equal(Number.isFinite(node.position.y), true, node.id + '.y');
  }
  const laidOut = RTGraph.layoutPositions('dag', result.tree.root);
  assert.deepEqual(Object.keys(laidOut).sort(), result.tree.root.nodes.map(node => node.id).sort());
});

test('parseImport rejects non-object node and edge entries before applying', () => {
  const tree = minimalTree();
  tree.root.nodes = [1];
  tree.root.edges = [1];
  const result = RTDocument.parseImport(importText(tree));
  assert.equal(result.ok, false, 'parseImport accepted non-object node/edge entries');
  assert.match(result.error, /图解析失败/, 'the rejection must use graph_parse_error copy');
  assert.ok(result.issues.some(issue => issue.code === 'graph_parse_error' &&
    issue.level === 'hard'));
  assert.equal('tree' in result, false, 'a rejected import still returned a tree to apply');
});

test('parseImport rejects non-array node fields (models/options/contains_any/periods) before applying', () => {
  const cases = [
    tree => { targetOf(tree.root).models = 5; },
    tree => { tree.root.nodes.push({ id: 'q', type: 'question', question_type: 'choice', instructions: '选。', options: 5 }); },
    tree => { tree.root.nodes.push({ id: 'c', type: 'condition', source: 'text', contains_any: 5 }); },
    tree => { tree.root.nodes.push({ id: 'p', type: 'condition', source: 'periods', periods: 5 }); },
  ];
  for (const mutate of cases) {
    const tree = minimalTree();
    mutate(tree);
    const result = RTDocument.parseImport(importText(tree));
    assert.equal(result.ok, false, 'parseImport accepted a non-array node field');
    assert.match(result.error, /图解析失败/, 'the rejection must use graph_parse_error copy');
    assert.ok(result.issues.some(issue => issue.code === 'graph_parse_error' &&
      issue.level === 'hard'), 'missing hard graph_parse_error issue');
    assert.equal('tree' in result, false, 'a rejected import still returned a tree to apply');
  }

  /* validate 本身也必须报结构错误（服务端 422 数组与本地校验共用同一码）。 */
  const malformed = minimalTree();
  targetOf(malformed.root).models = 5;
  assert.ok(RTGraph.validate(malformed.root).some(issue =>
    issue.code === 'graph_parse_error' && /models/.test(issue.zh)));
});

test('canonical comparison tolerates malformed draft fields', () => {
  const tree = minimalTree();
  tree.root.nodes.push({
    id: 'score', type: 'question', question_type: 'score', instructions: '评分。',
    criteria: 5, position: { x: 0, y: 0 },
  });
  tree.root.nodes.push({
    id: 'choice', type: 'question', question_type: 'choice', instructions: '选择。',
    options: 5, position: { x: 0, y: 0 },
  });
  tree.root.nodes.push({
    id: 'cond', type: 'condition', source: 'text', contains_any: 5, periods: 5,
    position: { x: 0, y: 0 },
  });
  targetOf(tree.root).models = 5;

  assert.doesNotThrow(() => RTDocument.behaviorCanonical(tree));
  assert.equal(RTDocument.changeKind(tree, RTSchema.clone(tree)), 'clean');
  assert.ok(RTGraph.validate(tree).some(issue => issue.code === 'score_criteria_invalid'));
});

test('prototype-named ids and option keys are not treated as duplicates', () => {
  const graph = minimalTree().root;
  graph.nodes.push(
    { id: 'constructor', type: 'condition', source: 'text', contains_any: ['抢修'], position: { x: 0, y: 0 } },
    { id: 'other', type: 'condition', source: 'text', contains_any: ['故障'], position: { x: 0, y: 0 } },
  );
  assert.equal(
    RTGraph.validate(graph).some(issue => issue.code === 'duplicate_node_id'),
    false,
    'constructor / other must not collide',
  );

  const optionGraph = minimalTree().root;
  optionGraph.nodes.push({
    id: 'choice', type: 'question', question_type: 'choice', instructions: '选择。',
    options: [
      { key: 'constructor', label: '构造', capability: '说明' },
      { key: 'other', label: '其他', capability: '说明' },
    ],
    position: { x: 0, y: 0 },
  });
  const optionIssues = RTGraph.validate(optionGraph);
  assert.equal(
    optionIssues.some(issue => issue.code === 'question_incomplete' && /选项 key 重复/.test(issue.zh)),
    false,
    'constructor option key must not collide',
  );
});

test('edge_cycle issues carry the offending edge id and slot', () => {
  const graph = minimalTree().root;
  graph.nodes.push({ id: 'gate', type: 'logic', operator: 'and', position: { x: 0, y: 0 } });
  graph.edges.push(
    { id: 'e-start-gate-in_1', source: 'start', source_port: 'out', target: 'gate', target_port: 'in_1', condition: null },
    { id: 'e-gate-gate-in_2', source: 'gate', source_port: 'out', target: 'gate', target_port: 'in_2', condition: null },
  );
  const cycle = RTGraph.validate(graph).filter(issue => issue.code === 'edge_cycle');
  assert.equal(cycle.length, 1);
  assert.equal(cycle[0].node_id, 'gate');
  assert.equal(cycle[0].edge_id, 'e-gate-gate-in_2');
  assert.equal(cycle[0].port, 'in_2');
});

test('serialize round-trip preserves positions and titles, dropping removed target fields', () => {
  const tree = minimalTree();
  const [start, target] = tree.root.nodes;
  start.title = '入口';
  start.position = { x: 41, y: 52 };
  target.title = '兜底目标';
  target.capability = '兜底说明';
  target.position = { x: 611, y: 72 };

  const result = RTDocument.parseImport(RTDocument.serialize(tree));
  assert.equal(result.ok, true);
  const importedStart = result.tree.root.nodes.find(node => node.id === 'start');
  const importedTarget = result.tree.root.nodes.find(node => node.id === 'target-1');
  assert.deepEqual(importedStart.position, { x: 41, y: 52 });
  assert.equal(importedStart.title, '入口');
  assert.deepEqual(importedTarget.position, { x: 611, y: 72 });
  assert.equal(importedTarget.title, '兜底目标');
  assert.equal('capability' in importedTarget, false);
  assert.equal('strategy' in importedTarget, false);
  assert.equal(RTDocument.changeKind(tree, result.tree), 'clean');
});

test('invalid but present positions are not accepted as coordinates', () => {
  const tree = minimalTree();
  const [start, target] = tree.root.nodes;
  start.position = { x: NaN, y: 5 };
  target.position = { x: '', y: '' };

  const text = RTDocument.serialize(tree);
  assert.equal(text.includes('NaN'), false);
  const exported = JSON.parse(text);
  assert.equal('position' in exported.root.nodes[0], false);
  assert.equal('position' in exported.root.nodes[1], false);

  const result = RTDocument.parseImport(text);
  assert.equal(result.ok, true);
  for (const node of result.tree.root.nodes) {
    assert.equal(Number.isFinite(node.position.x), true, node.id + '.x');
    assert.equal(Number.isFinite(node.position.y), true, node.id + '.y');
    assert.notEqual(node.position.x, 0, node.id + '.x must not be coerced');
    assert.notEqual(node.position.y, 0, node.id + '.y must not be coerced');
  }
});

test('validate reports duplicate target priorities', () => {
  const graph = minimalTree().root;
  graph.nodes.push({
    id: 'target-2', type: 'target', models: [{ model: 'qwen3-32b' }], priority: 1,
    position: { x: 0, y: 0 },
  });
  const issues = RTGraph.validate(graph).filter(issue => issue.code === 'target_priority_invalid');
  assert.ok(issues.some(issue => issue.node_id === 'target-2' && /唯一/.test(issue.zh)));
});

test('validate enforces limit boundaries exactly (200/201 nodes, 400/401 edges, 32/33 questions)', () => {
  const limitIssues = (graph, pattern) =>
    RTGraph.validate(graph).filter(issue => issue.code === 'limit_exceeded' && pattern.test(issue.zh));

  const withNodes = count => {
    const graph = minimalTree().root;
    for (let index = graph.nodes.length; index < count; index += 1) {
      graph.nodes.push({
        id: 'filler-node-' + index, type: 'condition', source: 'text',
        contains_any: ['故障'], position: { x: 0, y: 0 },
      });
    }
    assert.equal(graph.nodes.length, count);
    return graph;
  };
  assert.equal(withNodes(RTGraph.LIMITS.nodes).nodes.length, 200);
  assert.equal(limitIssues(withNodes(RTGraph.LIMITS.nodes), /节点数超过上限/).length, 0,
    'exactly 200 nodes must be allowed');
  assert.equal(limitIssues(withNodes(RTGraph.LIMITS.nodes + 1), /节点数超过上限/).length, 1,
    '201 nodes must be flagged');

  const withEdges = count => {
    const graph = minimalTree().root;
    while (graph.edges.length < count) {
      graph.edges.push({
        id: 'filler-edge-' + graph.edges.length, source: 'start', source_port: 'out',
        target: 'target-1', target_port: 'in_' + (graph.edges.length + 1), condition: null,
      });
    }
    assert.equal(graph.edges.length, count);
    return graph;
  };
  assert.equal(withEdges(RTGraph.LIMITS.edges).edges.length, 400);
  assert.equal(limitIssues(withEdges(RTGraph.LIMITS.edges), /边数超过上限/).length, 0,
    'exactly 400 edges must be allowed');
  assert.equal(limitIssues(withEdges(RTGraph.LIMITS.edges + 1), /边数超过上限/).length, 1,
    '401 edges must be flagged');

  const withQuestions = count => {
    const graph = minimalTree().root;
    for (let index = 0; index < count; index += 1) {
      graph.nodes.push({
        id: 'question-' + index, type: 'question', question_type: 'noul',
        instructions: '是否需要？', position: { x: 0, y: 0 },
      });
    }
    return graph;
  };
  assert.equal(withQuestions(RTGraph.LIMITS.questions).nodes.filter(node => node.type === 'question').length, 32);
  assert.equal(limitIssues(withQuestions(RTGraph.LIMITS.questions), /问题节点超过上限/).length, 0,
    'exactly 32 questions must be allowed');
  assert.equal(limitIssues(withQuestions(RTGraph.LIMITS.questions + 1), /问题节点超过上限/).length, 1,
    '33 questions must be flagged');
});

test('validate allows an 8-wave question chain and flags a 9th wave', () => {
  const chainGraph = count => {
    const graph = minimalTree().root;
    graph.nodes = [graph.nodes.find(node => node.type === 'start')];
    graph.edges = [];
    let source = { node: 'start', port: 'out' };
    for (let index = 1; index <= count; index += 1) {
      const id = 'q' + index;
      graph.nodes.push({
        id, type: 'question', question_type: 'choice',
        instructions: '第 ' + index + ' 波问题。',
        options: [
          { key: 'easy', label: '轻量', capability: '简单问答' },
          { key: 'strong', label: '增强', capability: '复杂分析' },
        ],
        position: { x: 0, y: 0 },
      });
      graph.edges.push({
        id: 'e-in-' + index, source: source.node, source_port: source.port,
        target: id, target_port: 'in_1', condition: null,
      });
      source = { node: id, port: 'selected.easy' };
    }
    return graph;
  };
  const chainIssues = graph =>
    RTGraph.validate(graph).filter(issue => issue.code === 'limit_exceeded' && /问题链/.test(issue.zh));
  assert.deepEqual(chainIssues(chainGraph(RTGraph.LIMITS.waves)), [],
    'exactly 8 question waves must be allowed');
  const tooDeep = chainIssues(chainGraph(RTGraph.LIMITS.waves + 1));
  assert.equal(tooDeep.length, 1, 'a 9-wave chain must be flagged');
  assert.match(tooDeep[0].zh, /9 波/);
});

/* ── 10. 计算日志 / 时间路径静态契约（Task 14） ─────────────────────── */

test('logs render presenter fields and keep no legacy adapters', () => {
  const read = name => fs.readFileSync(new URL('../router/console/' + name, import.meta.url), 'utf8');
  const logs = read('logs.js');
  assert.match(logs, /\['error_fallback', 'fallback', 'otherwise'\]/,
    'logs fallback filter does not know the graph fallback enum');
  assert.doesNotMatch(logs, /selection_reason === 'fallback'/,
    'logs still uses the pre-graph fallback enum');
  /* Task 7：展示字段全部由 API presenter 生成，控制台不再适配旧事件。 */
  assert.match(logs, /record\.route_label/, 'logs does not render the presenter route label');
  assert.match(logs, /event\.phase/, 'logs does not consume presenter phases');
  assert.doesNotMatch(logs, /const LEGACY/, 'logs still carries the legacy event table');
  assert.doesNotMatch(logs, /function legacy\(/, 'logs still carries the legacy adapter');
  assert.doesNotMatch(logs, /legacyFields|legacyRoute/, 'logs still carries legacy field adapters');
  const i18n = read('i18n.js');
  for (const prefix of ['logs.legacy.', 'logs.ev.', 'logs.reason.']) {
    assert.equal(i18n.split("'" + prefix).length - 1, 0,
      'removed i18n namespace still present: ' + prefix);
  }
  assert.equal(i18n.split("'logs.sticky.unavailable'").length - 1, 2,
    'scheduler sticky unavailable status has no bilingual copy');
});

test('calculation log detail shows the process inline and keeps technical facts folded', () => {
  const read = name => fs.readFileSync(new URL('../router/console/' + name, import.meta.url), 'utf8');
  const logs = read('logs.js');

  /* 计算日志：详情按 trace 事件分阶段内联渲染，不再交给 SRTrace 的旧分节渲染器。 */
  assert.match(logs, /function stages\(record\)/);
  assert.match(logs, /path\.length \? path\.map\(stageHtml\)\.join/);
  assert.match(logs, /class="lg-stage /);
  assert.doesNotMatch(logs, /lg-more--trace/);
  assert.doesNotMatch(logs, /logs\.sec\.probs/);
  assert.match(logs, /routing_error/);
  /* 技术事实折叠在 <details> 里，不展开时不占位。 */
  assert.match(logs, /<details class="lg-raw">/);
  assert.doesNotMatch(logs, /SRTrace\./);
});

test('decision log replay reads the event, not a graph snapshot', () => {
  const read = name => fs.readFileSync(new URL('../router/console/' + name, import.meta.url), 'utf8');
  const logs = read('logs.js');
  /* v7：服务端 summary 不再下发 replay_url；列表行只认 can_replay，回放地址由
     record.id 在客户端拼成 routing.html?request=<id>。旧 replay_url/snapshot_url
     语义都必须消失。 */
  assert.match(logs, /record\.can_replay/, 'logs does not gate the decision replay on can_replay');
  assert.match(logs, /routing\.html\?request=/, 'logs does not build the client-side replay url');
  assert.doesNotMatch(logs, /record\.replay_url/, 'logs still reads the removed replay_url');
  assert.doesNotMatch(logs, /snapshot_url/, 'logs still links the removed graph snapshot');

  const app = read('routing/app.js');
  /* ?request=<id> 仍复用同一画布，但内部语义统一为“决策回放”。 */
  assert.match(app, /REPLAY_REQUEST/, 'app.js lost the replay request id');
  assert.match(app, /isLogReplay/, 'app.js lost the read-only replay mode');
  assert.match(app, /bootLogReplay/, 'app.js lost the replay boot path');
  assert.doesNotMatch(app, /SNAPSHOT_REQUEST|isLogSnapshot|bootLogSnapshot/,
    'app.js still uses log-snapshot names for decision replay');
  /* 回放接口与数据来源：同一事件的 tree/trace 交给既有画布与试算回放。 */
  assert.match(app, /'\/admin\/requests\/' \+ encodeURIComponent\(REPLAY_REQUEST\) \+ '\/replay'/,
    'app.js does not load the decision replay endpoint');
  assert.doesNotMatch(app, /\/snapshot'/, 'app.js still calls the removed snapshot endpoint');
  assert.match(app, /controller\.loadTree\(tree, true\)/,
    'replay no longer reuses controller.loadTree()');
  assert.match(app, /import\s*\{[^}]*\brebuild\b[^}]*\}\s*from\s*['"]\.\/replay\.js['"]/,
    'app.js does not import the pure replay rebuild');
  assert.match(app, /rebuild\(result\.trace \|\| \[\], store\.graph, result\.request\)/,
    'replay no longer reuses the same rebuild() with the event request metadata');
  assert.match(app, /document\.body\.classList\.add\('is-log-replay'\)/,
    'read-only replay body mode was not renamed');

  const i18n = read('i18n.js');
  /* 用户可见文案改为“决策回放”；图编辑器的“运行配置快照”不受影响。
     日志页的回放入口按钮文案已迁到 logs.js 的本地字典（logs.pathBtn「决策路径」），
     主词典不再有 logs.snapshot 这条死键。 */
  for (const copy of ["'cv.snapshotBadge': '决策回放 · 只读'",
    "'cv.snapshotBadge': 'Decision replay · read-only'",
    "'cv.snapshotLoadFail': '无法加载决策回放：{err}'",
    "'cv.snapshotLoadFail': 'Cannot load the decision replay: {err}'"]) {
    assert.equal(i18n.split(copy).length - 1, 1, 'missing replay copy: ' + copy);
  }
  for (const stale of ['查看图快照', '日志快照 · 只读', 'Log snapshot · read-only']) {
    assert.equal(i18n.split(stale).length - 1, 0,
      'stale log-snapshot copy still present: ' + stale);
  }
});

function attachQuestion(tree, questionType) {
  tree.root.nodes.push({
    id: 'q-review', type: 'question', question_type: questionType,
    instructions: '审查导入契约',
  });
  tree.root.edges.push({
    id: 'e-start-q-review', source: 'start', source_port: 'out',
    target: 'q-review', target_port: 'in_1', condition: null,
  });
}

test('review-import-rejects-unsupported-question-type', () => {
  const tree = minimalTree();
  attachQuestion(tree, 'unsupported');
  const result = RTDocument.parseImport(importText(tree));
  assert.equal(result.ok, false);
  assert.ok(result.issues.some(issue => issue.code === 'graph_parse_error'));
});

test('review-import-rejects-unknown-fields-at-every-contract-layer', () => {
  const cases = [
    tree => { tree.root.unexpected = true; },
    tree => { tree.root.nodes[0].legacy = true; },
    tree => { tree.root.edges[0].legacy = true; },
    tree => { targetOf(tree.root).models[0].upstream = 'legacy-upstream'; },
    tree => { tree.sticky.legacy = true; },
  ];
  for (const mutate of cases) {
    const tree = minimalTree();
    mutate(tree);
    const result = RTDocument.parseImport(importText(tree));
    assert.equal(result.ok, false);
    assert.ok(result.issues.some(issue => issue.code === 'graph_parse_error'));
  }
  /* 顶层 canvas 同样是契约层：未知坐标键必须拒绝。 */
  const withCanvas = JSON.parse(importText(minimalTree()));
  withCanvas.canvas.start.z = 3;
  const canvasResult = RTDocument.parseImport(JSON.stringify(withCanvas));
  assert.equal(canvasResult.ok, false);
  assert.ok(canvasResult.issues.some(issue => issue.code === 'graph_parse_error'));
  const text = importText(minimalTree());
  const envelope = JSON.parse(text);
  envelope.legacy = true;
  const result = RTDocument.parseImport(JSON.stringify(envelope));
  assert.equal(result.ok, false);
  assert.ok(result.issues.some(issue => issue.code === 'graph_parse_error'));
});

test('review-import-rejects-missing-required-envelope-fields', () => {
  for (const field of ['name', 'timezone', 'sticky', 'root']) {
    const envelope = JSON.parse(importText(minimalTree()));
    delete envelope[field];
    const result = RTDocument.parseImport(JSON.stringify(envelope));
    assert.equal(result.ok, false, field);
    assert.equal(result.issues.length, 1, field);
    assert.equal(result.issues[0].code, 'graph_parse_error', field);
    assert.match(result.issues[0].zh, /图解析失败/, field);
    assert.match(result.issues[0].en, /Graph parse failed/, field);
  }
});

test('review-import-rejects-invalid-envelope-timezone', () => {
  const tree = minimalTree();
  tree.timezone = 'Mars/Olympus';
  const result = RTDocument.parseImport(importText(tree));
  assert.equal(result.ok, false);
  assert.ok(result.issues.some(issue => issue.code === 'invalid_timezone'));
});

test('review-import-keeps-valid-v7-example-accepted', () => {
  /* 示例文件本身就是完整 v7 文档（画布坐标在顶层 canvas），直接导入验证契约。 */
  const result = RTDocument.parseImport(fs.readFileSync(EXAMPLE_URL, 'utf8'));
  assert.equal(result.ok, true, JSON.stringify(result.issues));
  assert.equal(hardIssues(result.issues).length, 0);
});

test('review-slot-cap-rejects-in-9999-without-materializing-rows', () => {
  const tree = minimalTree();
  const target = targetOf(tree.root);
  tree.root.edges[0].target_port = 'in_9999';

  const issues = hardIssues(RTGraph.validate(tree.root));
  assert.ok(issues.some(issue => issue.code === 'edge_port_missing' && issue.port === 'in_9999'));
  assert.equal(RTGraph.portsOf(target, tree.root).length, 1);
  assert.equal(RTGraph.portOf(target, 'in_9999', tree.root), null);

  tree.root.edges[0].target_port = 'in_400';
  const validIssues = hardIssues(RTGraph.validate(tree.root));
  assert.equal(validIssues.some(issue => issue.code === 'edge_port_missing'), false);
  assert.equal(RTGraph.portsOf(target, tree.root).length, 400);
  assert.ok(RTGraph.portOf(target, 'in_400', tree.root));
  assert.equal(RTGraph.portOf(target, 'in_401', tree.root), null);
});

test('review-next-slot-uses-in-400-then-reports-exhaustion', () => {
  const tree = minimalTree();
  const target = targetOf(tree.root);
  tree.root.edges = Array.from({ length: 399 }, (_, index) => ({
    id: 'e-' + (index + 1), source: 'start', source_port: 'out',
    target: target.id, target_port: 'in_' + (index + 1), condition: null,
  }));
  assert.equal(RTGraph.nextSlot(tree.root, target.id), 'in_400');
  tree.root.edges.push({
    id: 'e-400', source: 'start', source_port: 'out',
    target: target.id, target_port: 'in_400', condition: null,
  });
  assert.equal(RTGraph.nextSlot(tree.root, target.id), null);
});

test('review-import-rejects-invalid-envelope-values-before-normalization', () => {
  const cases = [
    ['sticky-enabled-string', tree => { tree.sticky.enabled = 'yes'; }],
    ['sticky-ttl-string', tree => { tree.sticky.ttl_seconds = 'bad'; }],
    ['sticky-ttl-zero', tree => { tree.sticky.ttl_seconds = 0; }],
    ['sticky-array', tree => { tree.sticky = []; }],
    ['timezone-number', tree => { tree.timezone = 123; }],
    ['name-number', tree => { tree.name = 123; }],
  ];
  for (const [name, mutate] of cases) {
    const tree = minimalTree();
    mutate(tree);
    const result = RTDocument.parseImport(importText(tree));
    assert.equal(result.ok, false, name + ' was accepted');
    assert.ok(result.issues.some(issue => issue.code === 'graph_parse_error'),
      name + ' did not return graph_parse_error: ' + JSON.stringify(result.issues));
    assert.equal(result.tree, undefined, name + ' returned a normalized tree after rejection');
  }

  const valid = minimalTree();
  valid.name = '合法 envelope';
  valid.timezone = 'UTC';
  valid.sticky = { enabled: true, ttl_seconds: 60 };
  const accepted = RTDocument.parseImport(importText(valid));
  assert.equal(accepted.ok, true, JSON.stringify(accepted.issues));
  assert.equal(accepted.tree.name, '合法 envelope');
  assert.equal(accepted.tree.timezone, 'UTC');
  assert.deepEqual(accepted.tree.sticky, { enabled: true, ttl_seconds: 60 });
});

test('module boundary: graph.js never owns runtime schema or file document', () => {
  const read = name => fs.readFileSync(new URL('../router/console/' + name, import.meta.url), 'utf8');
  const graph = read('routing/graph.js');
  /* 反向依赖守卫：graph 只能被 document 消费，绝不能回指 document。 */
  assert.doesNotMatch(graph, /from\s*['"]\.\/document\.js['"]/,
    'routing/graph.js must not import document.js (document consumes graph, not vice versa)');
  /* 导出面守卫：runtime schema 与整份文件编解码的符号不得回到 graph.js。 */
  const exportBlock = graph.match(/export\s*\{([^}]*)\}/);
  assert.ok(exportBlock, 'routing/graph.js has no export block');
  const moved = [
    'RUNTIME_FIELDS', 'RUNTIME_DEFAULTS', 'RUNTIME_LIMITS', 'RUNTIME_SECRET_FIELDS',
    'validateRuntime', 'runtimeOf', 'hasRuntime', 'runtimeBehaviorView',
    'runtimeDocumentView', 'serialize', 'parseImport', 'createMinimalTree',
    'createBlankTree', 'behaviorCanonical', 'changeKind', 'clone', 'stableStringify'
  ];
  moved.forEach(symbol => {
    const exported = new RegExp('(?:^|[\\s,{])' + symbol + '(?:[\\s,}]|$)');
    assert.doesNotMatch(exportBlock[1], exported,
      'routing/graph.js re-exports ' + symbol + '; import it from its owning module');
  });
});

test('review-chinese-node-names-contract', () => {
  const read = name => fs.readFileSync(new URL('../router/console/' + name, import.meta.url), 'utf8');
  const cards = read('routing/cards.js');
  assert.match(cards, /function nodeName\(node, graph\)/, 'cards.js lost the Chinese node names');
  assert.match(cards, /^\s*nodeName,$/m, 'cards.js does not export nodeName');
  assert.match(cards, /cv\.name\.question\./, 'question cards do not use the Chinese name labels');
  /* ESM：inspector / tryrun 直接从 cards.js 导入 nodeName；condpop 由
     configureCondPop({ nodeName }) 注入，避免与 cards.js 形成循环依赖。 */
  /* 断言 import 语句而不是裸名字：纯格式化（换行/引号/空格）不应让用例误红。 */
  assert.match(read('routing/inspector.js'),
    /import\s*\{[^}]*\bnodeName\b[^}]*\}\s*from\s*['"]\.\/cards\.js['"]/,
    'routing/inspector.js does not import nodeName from cards.js');
  /* tryrun 的本地别名可以任意命名：断言「从 cards.js 导入了 nodeName」+「真的调用了
     这个本地名」，不钉死 alias 名字或单行格式（纯重命名/换行不应让用例误红）。 */
  const tryrun = read('routing/tryrun.js');
  const tryrunCards = tryrun.match(/import\s*\{([^}]*)\}\s*from\s*['"]\.\/cards\.js['"]/);
  assert.ok(tryrunCards, 'routing/tryrun.js does not import from cards.js');
  const tryrunAlias = tryrunCards[1].match(/\bnodeName\s+as\s+([A-Za-z_$][\w$]*)/);
  const tryrunNodeName = tryrunAlias
    ? tryrunAlias[1]
    : (/\bnodeName\b/.test(tryrunCards[1]) ? 'nodeName' : null);
  assert.ok(tryrunNodeName, 'routing/tryrun.js does not import nodeName from cards.js');
  assert.match(tryrun, new RegExp('(?:^|[^\\w$])' +
    tryrunNodeName.replace(/[.*+?^${}()|[\]\\]/g, '\\$&') + '\\s*\\('),
  'routing/tryrun.js does not call the node-name helper it imported');
  /* 必须是调用点，不能靠 import/定义本身蒙混过关（定义是 `const nodeNameOf = (`）。 */
  assert.match(read('routing/condpop.js'), /\bnodeNameOf\s*\(/,
    'routing/condpop.js does not call the injected node-name helper');
  assert.match(read('routing/app.js'),
    /configureCondPop\(\{[^}]*\bnodeName:\s*nodeName\b[^}]*\}\)/,
    'app.js does not inject nodeName into configureCondPop');
  /* 卡片不再渲染 OR 说明（说明仅保留在检查器里）。 */
  assert.doesNotMatch(cards, /cv\.slot\.orNote/, 'card still renders the OR note');
  const i18n = read('i18n.js');
  for (const key of ['cv.name.start', 'cv.name.question.choice', 'cv.name.question.noul',
    'cv.name.question.score', 'cv.name.logic.and', 'cv.name.logic.or',
    'cv.name.condition.text', 'cv.name.condition.periods', 'cv.name.target']) {
    assert.equal(i18n.split("'" + key + "'").length - 1, 2,
      'i18n key ' + key + ' is not defined in both zh and en');
  }
});

/* ── 11. 计算日志纯视图模型（Task 4：SRTrace.build / label / hasJev） ─ */

test('calculation log model groups real execution order without dropping slots', () => {
  const trace = [
    { event: 'time', active_periods: ['白天'], timezone: 'Asia/Shanghai' },
    { event: 'window', tokens_before: 20, tokens_after: 20, truncated: false },
    { event: 'condition', node_id: 'c', source: 'text', matched: ['抢修'], value: true },
    { event: 'slot', wave: 0, node_id: 'q', port: 'in_1', source: 'start', source_port: 'out', raw: true, condition: null, status: 'true' },
    { event: 'activate', wave: 0, node_id: 'q', via_port: 'in_1' },
    { event: 'wave', wave: 1, questions: ['q'], duration_ms: 12, failed: false, error: null },
    { event: 'question', wave: 1, node_id: 'q', ports: { value: 7.5 }, duration_ms: 12, usage: { input_tokens: 20 } },
    { event: 'slot', wave: 1, node_id: 't', port: 'in_1', source: 'q', source_port: 'value', raw: 7.5, condition: { op: 'gt', value: 5 }, status: 'true' },
    { event: 'activate', wave: 1, node_id: 't', via_port: 'in_1' },
    { event: 'final', target_id: 't', kind: 'target', priority: 1, candidates: [{ target_id: 't', priority: 1, via_node: 'q', via_port: 'in_1', wave: 1 }] },
    { event: 'schedule', target_id: 't', configured_models: ['fast'], registered_models: ['fast'], available_models: ['fast'], unavailable: {}, inflight: { fast: 0 }, sticky: { status: 'disabled', preferred_model: null } },
    { event: 'scheduled', model: 'fast', reason: 'target', dry_run: false },
  ];
  const model = SRTrace.build(trace, { q: { title: '严重度', type: 'question' } });

  assert.equal(model.input.time.timezone, 'Asia/Shanghai');
  assert.equal(model.phases.length, 2);
  assert.equal(model.phases[0].wave, 0);
  assert.equal(model.phases[1].wave, 1);
  assert.equal(model.phases[0].slots.length, 1);
  assert.equal(model.phases[1].slots[0].raw, 7.5);
  assert.equal(model.phases[1].questions[0].ports.value, 7.5);
  assert.equal(model.final.candidates.length, 1);
  assert.equal(model.schedule.sticky.status, 'disabled');
  assert.equal(model.scheduled.model, 'fast');
  assert.equal(SRTrace.label({ q: { title: '严重度' } }, 'q'), '严重度');
  assert.equal(SRTrace.label({}, 'q'), 'q');
});

test('calculation log JEV filter includes noul score and failed waves', () => {
  assert.equal(SRTrace.hasJev({ trace: [{ event: 'question', ports: { yes: 0.8, no: 0.2 } }] }), true);
  assert.equal(SRTrace.hasJev({ trace: [{ event: 'question', ports: { value: 4 } }] }), true);
  assert.equal(SRTrace.hasJev({ trace: [{ event: 'wave', failed: true }] }), true);
  assert.equal(SRTrace.hasJev({ waves: 1 }), true);
  assert.equal(SRTrace.hasJev({ trace: [{ event: 'condition', value: true }] }), false);
});

test('calculation log model keeps failures separate from final selection', () => {
  const model = SRTrace.build([
    { event: 'final', target_id: 'safe', kind: 'error_fallback', candidates: [], priority: 1 },
    { event: 'routing_error', stage: 'schedule', error_class: 'no_available_backend', message: 'none' },
  ], {});
  assert.equal(model.final.kind, 'error_fallback');
  assert.equal(model.error.error_class, 'no_available_backend');
});

test('calculation log model distinguishes failed waves from normal no-candidate fallback', () => {
  const failed = SRTrace.build([
    { event: 'wave', wave: 1, questions: ['q'], duration_ms: 5, failed: true, error: 'timeout' },
    { event: 'fallback', target_id: 'safe', reason: 'timeout' },
    { event: 'final', target_id: 'safe', kind: 'error_fallback', candidates: [], priority: 1 },
  ], {});
  const otherwise = SRTrace.build([
    { event: 'final', target_id: 'safe', kind: 'otherwise', candidates: [], priority: 1 },
  ], {});

  assert.equal(failed.phases[0].waveEvent.failed, true);
  assert.equal(failed.fallback.reason, 'timeout');
  assert.equal(failed.final.kind, 'error_fallback');
  assert.equal(otherwise.fallback, null);
  assert.equal(otherwise.final.kind, 'otherwise');
});

/* ── 11b. 分支内 condition 的波次 ────────────────────────────────
   v7 起 condition 是普通输入节点（in_1）：question → condition 在 question
   所在波次求值，trace 事件自带 wave。回放 / 计算日志都必须按事件波次归组，
   不能把 condition 固定成 phase 0（否则分支内条件会被排到它的上游之前）。 */

test('calculation log keeps branch-local conditions in their own wave', () => {
  const record = {
    trace: [
      { event: 'wave', wave: 1, questions: ['q'], duration_ms: 5, failed: false, error: null },
      { event: 'question', wave: 1, node_id: 'q', ports: { yes: 0.9, no: 0.1 } },
      { event: 'condition', wave: 1, node_id: 'cond-branch', source: 'text',
        matched: ['抢修'], value: true },
    ],
    node_labels: {},
  };
  const model = SRTrace.build(record.trace, {});
  assert.deepEqual(model.phases.map(phase => phase.wave), [1],
    'branch-local condition must not create a phase-0 bucket');
  assert.equal(model.phases[0].conditions.length, 1);
  const host = { innerHTML: '' };
  SRTrace.render(host, record);
  assert.match(host.innerHTML, /data-wave="1"[\s\S]*cond-branch/,
    'branch-local condition must render inside its own wave');
});

test('calculation log keeps legacy conditions without a wave field in phase 0', () => {
  const model = SRTrace.build([
    { event: 'condition', node_id: 'cond-legacy', source: 'text', matched: [], value: false },
  ], {});
  assert.deepEqual(model.phases.map(phase => phase.wave), [0]);
  assert.equal(model.phases[0].conditions.length, 1);
});

/* ── 回放纯函数（replay.js）：trace → 回放模型，不依赖 DOM/API/全局状态 ── */

test('trace replay keeps a partial trace without inventing final/fallback/error', () => {
  const graph = {
    nodes: [
      { id: 'start', type: 'start' },
      { id: 'q1', type: 'question' },
      { id: 't1', type: 'target' },
    ],
    edges: [{ id: 'e1', source: 'q1', source_port: 'out', target: 't1', target_port: 'in_1' }],
  };
  const replay = RTReplay.rebuild([
    { event: 'time', timezone: 'Asia/Shanghai', active_periods: ['work'] },
    { event: 'window', tokens_before: 10, tokens_after: 9, truncated: false },
    { event: 'wave', wave: 1, questions: ['q1'], duration_ms: 12, failed: false, error: null },
    { event: 'question', wave: 1, node_id: 'q1', ports: { a: 1 }, duration_ms: 12 },
  ], graph);
  assert.equal(replay.final, null, 'a partial trace must not invent a final target');
  assert.equal(replay.fallback, null);
  assert.equal(replay.error, null);
  assert.deepEqual(replay.candidates, []);
  assert.equal(replay.nodeStates.q1.status, 'done');
  assert.equal(replay.nodeStates.q1.wave, 1);
  assert.equal(replay.nodeStates.t1.status, 'not-triggered');
  assert.equal(replay.edgeStates.e1.status, 'unknown');
  assert.equal(replay.meta.timezone, 'Asia/Shanghai');
  assert.deepEqual(replay.meta.active_periods, ['work']);
  assert.equal(replay.meta.tokens_before, 10);
  assert.equal(replay.hasGraphEvents, true);
});

test('trace replay without graph events does not paint the canvas', () => {
  const replay = RTReplay.rebuild([
    { event: 'time', timezone: 'UTC', active_periods: [] },
    { event: 'request_outcome', status: 200 },
  ], { nodes: [{ id: 'q1', type: 'question' }], edges: [] });
  assert.equal(replay.hasGraphEvents, false,
    'metadata-only events must not turn the static graph into a replay');
  assert.equal(replay.nodeStates.q1.status, 'not-triggered');
});

test('trace replay marks a failed wave and clears candidates', () => {
  const graph = {
    nodes: [
      { id: 'q1', type: 'question' },
      { id: 'q2', type: 'question' },
      { id: 't1', type: 'target' },
    ],
    edges: [{ id: 'e1', source: 'q1', source_port: 'out', target: 't1', target_port: 'in_1' }],
  };
  const replay = RTReplay.rebuild([
    { event: 'wave', wave: 1, questions: ['q1'], duration_ms: 10, failed: false, error: null },
    { event: 'question', wave: 1, node_id: 'q1', ports: {}, duration_ms: 10 },
    { event: 'activate', wave: 1, node_id: 't1', via_port: 'in_1' },
    { event: 'wave', wave: 2, questions: ['q2'], duration_ms: 20, failed: true,
      error: 'model down' },
  ], graph);
  assert.equal(replay.waves.length, 2);
  assert.equal(replay.waves[1].failed, true);
  assert.equal(replay.waves[1].error, 'model down');
  assert.equal(replay.nodeStates.q2.status, 'failed');
  assert.equal(replay.nodeStates.q2.wave, 2);
  assert.equal(replay.nodeStates.q2.error, 'model down');
  assert.equal(replay.nodeStates.t1.candidate, false,
    'a failed wave must clear candidates collected earlier');
  assert.deepEqual(replay.candidates, []);
  assert.equal(replay.final, null);
});

test('trace replay derives final edges and wave colour steps across multiple waves', () => {
  const graph = {
    nodes: [
      { id: 'q1', type: 'question' },
      { id: 'q2', type: 'question' },
      { id: 't1', type: 'target' },
      { id: 't2', type: 'target' },
    ],
    edges: [
      { id: 'e1', source: 'q1', source_port: 'out', target: 't1', target_port: 'in_1' },
      { id: 'e2', source: 'q2', source_port: 'out', target: 't2', target_port: 'in_1' },
    ],
  };
  const replay = RTReplay.rebuild([
    { event: 'wave', wave: 1, questions: ['q1'], duration_ms: 10, failed: false, error: null },
    { event: 'question', wave: 1, node_id: 'q1', ports: { a: 1 }, duration_ms: 10 },
    { event: 'slot', wave: 1, node_id: 't2', port: 'in_1', edge_id: 'e2', source: 'q2',
      source_port: 'out', raw: true, condition: null, status: 'false' },
    { event: 'wave', wave: 2, questions: ['q2'], duration_ms: 20, failed: false, error: null },
    { event: 'question', wave: 2, node_id: 'q2', ports: { a: 1 }, duration_ms: 20 },
    { event: 'slot', wave: 2, node_id: 't2', port: 'in_1', edge_id: 'e2', source: 'q2',
      source_port: 'out', raw: true, condition: null, status: 'true' },
    { event: 'final', target_id: 't2', kind: 'target', priority: 1, candidates: [
      { target_id: 't2', priority: 1, via_node: 'q2', via_port: 'in_1', wave: 2 },
    ] },
  ], graph);
  assert.equal(replay.final.target_id, 't2');
  assert.equal(replay.final.wave, 2);
  assert.deepEqual(replay.final.waves.map(wave => wave.wave), [1, 2]);
  assert.deepEqual(Object.keys(RTReplay.finalEdgeIds(replay, graph)), ['e2'],
    'only the winning candidate edge is the final edge');
  assert.deepEqual(RTReplay.errorPathEdges(replay), []);
  assert.equal(RTReplay.edgeWaveOf(replay.edgeStates.e2), 2,
    'the first true slot in history is the edge wave');
  assert.equal(RTReplay.waveStepOf(replay, 0), 1);
  assert.equal(RTReplay.waveStepOf(replay, 1), 2);
  assert.equal(RTReplay.waveStepOf(replay, 2), 3);
  assert.equal(RTReplay.waveStepOf(replay, 99), 1);
});

test('trace replay marks the whole error_fallback entry edge set', () => {
  const graph = {
    nodes: [
      { id: 'q1', type: 'question' },
      { id: 't1', type: 'target' },
      { id: 'fb', type: 'target' },
    ],
    edges: [
      { id: 'e-ok', source: 'q1', source_port: 'out', target: 't1', target_port: 'in_1' },
      { id: 'e-fb', source: 'q1', source_port: 'out', target: 'fb', target_port: 'in_1' },
      { id: 'e-other', source: 't1', source_port: 'out', target: 'fb', target_port: 'in_2' },
    ],
  };
  const replay = RTReplay.rebuild([
    { event: 'final', target_id: 'fb', kind: 'error_fallback', priority: 9, candidates: [] },
  ], graph);
  assert.equal(replay.final.kind, 'error_fallback');
  assert.equal(replay.fallback.target_id, 'fb');
  assert.deepEqual(replay.fallback.edge_ids, ['e-fb', 'e-other'],
    'every entry edge of the fallback target is an error path, not only the last true slot');
  assert.deepEqual(RTReplay.errorPathEdges(replay), ['e-fb', 'e-other']);
  assert.deepEqual(Object.keys(RTReplay.finalEdgeIds(replay, graph)), [],
    'an error fallback never paints a green final edge');
});

/* ── Task 3 · Agent 二值问题回放：只消费持久化事件，绝不从 request_facts 推断 ── */

test('agent replay keeps persisted selected=no despite has_tool_history facts', () => {
  const graph = {
    nodes: [
      { id: 'start', type: 'start' },
      { id: 'q-agent', type: 'question', question_type: 'agent' },
      { id: 't-agent', type: 'target' },
      { id: 't-plain', type: 'target' },
    ],
    edges: [
      { id: 'e-yes', source: 'q-agent', source_port: 'yes',
        target: 't-agent', target_port: 'in_1' },
      { id: 'e-no', source: 'q-agent', source_port: 'no',
        target: 't-plain', target_port: 'in_1' },
    ],
  };
  const trace = [
    { event: 'wave', wave: 1, questions: ['q-agent'], duration_ms: 12,
      failed: false, error: null },
    { event: 'question', wave: 1, node_id: 'q-agent', question_type: 'agent',
      ports: { yes: false, no: true }, selected: 'no', noul: 0.1, margin: -0.8,
      duration_ms: 12, usage: {} },
    { event: 'slot', wave: 1, node_id: 't-plain', port: 'in_1', edge_id: 'e-no',
      source: 'q-agent', source_port: 'no', raw: true, condition: null,
      status: 'true' },
  ];
  const request = {
    analysis_input: '带工具历史的请求',
    requested_model: 'auto',
    session_hash: 'abc',
    request_facts: { has_tool_history: true },
  };
  const replay = RTReplay.rebuild(trace, graph, request);
  const state = replay.nodeStates['q-agent'];
  assert.equal(state.selected, 'no', 'a persisted no must stay no');
  assert.equal(state.question_type, 'agent',
    'the agent question_type must ride along as replay metadata');
  assert.equal(state.noul, 0.1);
  assert.equal(state.margin, -0.8);
  assert.deepEqual(state.ports, { yes: false, no: true });
  /* 事实只是展示元数据：同一 trace 带/不带请求元数据得到完全相同的图状态，
     has_tool_history=true 绝不能把持久化的 no 翻成 yes。 */
  const withoutRequest = RTReplay.rebuild(trace, graph);
  assert.deepEqual(withoutRequest.nodeStates['q-agent'], state,
    'request facts changed agent node state derivation');
  /* 没有 question 事件时 selected 保持 null：回放绝不从事实推断 Agent 答案。 */
  const unanswered = RTReplay.rebuild([
    { event: 'wave', wave: 1, questions: ['q-agent'], duration_ms: 12,
      failed: false, error: null },
  ], graph, request);
  assert.equal(unanswered.nodeStates['q-agent'].selected, null);
  assert.equal(unanswered.nodeStates['q-agent'].status, 'not-triggered');
});

test('failed agent wave replay carries no fabricated yes/no answer', () => {
  const graph = {
    nodes: [
      { id: 'start', type: 'start' },
      { id: 'q-agent', type: 'question', question_type: 'agent' },
      { id: 'safe', type: 'target' },
    ],
    edges: [{ id: 'e-fb', source: 'q-agent', source_port: 'no',
      target: 'safe', target_port: 'in_1' }],
  };
  const replay = RTReplay.rebuild([
    { event: 'wave', wave: 1, questions: ['q-agent'], duration_ms: 12,
      failed: true, error: 'JEV timeout' },
    { event: 'fallback', target_id: 'safe', reason: 'JEV timeout' },
    { event: 'final', target_id: 'safe', kind: 'error_fallback', priority: 0,
      candidates: [] },
  ], graph, { request_facts: { has_tool_history: true } });
  const state = replay.nodeStates['q-agent'];
  assert.equal(state.status, 'failed');
  assert.equal(state.error, 'JEV timeout');
  assert.equal(state.selected, null,
    'a failed wave must never fabricate a yes/no agent answer');
  assert.equal(state.ports, null);
  assert.equal(replay.final.kind, 'error_fallback');
  assert.equal(replay.fallback.target_id, 'safe');
});

test('replay.js stays pure and tryrun.js consumes it', () => {
  const read = name => fs.readFileSync(new URL('../router/console/' + name, import.meta.url), 'utf8');
  const replay = read('routing/replay.js');
  assert.doesNotMatch(replay, /from\s+['"]\.\.\/api\.js['"]/,
    'replay.js must not import the admin API client');
  assert.doesNotMatch(replay, /\bwindow\s*(?:\.|\[)/, 'replay.js must not read window');
  assert.doesNotMatch(replay, /\bdocument\s*[.(]/, 'replay.js must not touch the DOM');
  assert.doesNotMatch(replay, /graphNow\s*\(|configureTryRun\s*\(|\bdeps\s*[.&|)]/,
    'replay.js must not reach app/tryrun state through deps');
  const tryrun = read('routing/tryrun.js');
  assert.match(tryrun, /import\s*\{[^}]*\brebuild\b[^}]*\}\s*from\s*['"]\.\/replay\.js['"]/,
    'tryrun.js does not import rebuild from the pure replay module');
  for (const name of ['rebuild', 'errorPathEdges', 'finalEdgeIds', 'edgeWaveOf', 'waveStepOf']) {
    assert.doesNotMatch(tryrun, new RegExp('function\\s+' + name + '\\s*\\('),
      'tryrun.js still owns the moved replay function ' + name);
  }
});

/* tryrun.js 的 DOM 回写需要 document；本组只验证纯状态/布局，给一个空壳即可。 */
function installDocumentStub() {
  const hadDocument = Object.prototype.hasOwnProperty.call(globalThis, 'document');
  const previous = globalThis.document;
  const element = () => ({
    classList: { add() {}, remove() {}, toggle() {} },
    dataset: {}, style: {}, hidden: false, innerHTML: '', textContent: '', title: '',
    parentNode: null, nextSibling: null,
    querySelectorAll: () => [], appendChild() {}, insertBefore() {},
    removeChild() {}, remove() {}, setAttribute() {}, addEventListener() {}, focus() {},
  });
  globalThis.document = {
    getElementById: () => null,
    createElement: () => element(),
    querySelectorAll: () => [],
    documentElement: {},
    body: element(),
    addEventListener() {},
  };
  return () => {
    if (hadDocument) globalThis.document = previous;
    else delete globalThis.document;
  };
}

test('try-run replay keeps branch-local condition wave and lays it after the question', () => {
  const graph = {
    nodes: [
      { id: 'start', type: 'start', position: { x: 30, y: 30 } },
      { id: 'question-a', type: 'question', position: { x: 30, y: 30 } },
      { id: 'condition-b', type: 'condition', position: { x: 30, y: 30 } },
      { id: 'target-c', type: 'target', position: { x: 30, y: 30 } },
    ],
    edges: [],
  };
  const replay = RTReplay.rebuild([
    { event: 'wave', wave: 1, questions: ['question-a'], duration_ms: 5, failed: false, error: null },
    { event: 'question', wave: 1, node_id: 'question-a', ports: { yes: 1, no: 0 } },
    { event: 'condition', wave: 1, node_id: 'condition-b', source: 'text',
      matched: ['命中'], value: true },
    { event: 'activate', wave: 1, node_id: 'target-c', via_port: 'in_1' },
    { event: 'final', target_id: 'target-c', kind: 'target', priority: 1,
      candidates: [{ target_id: 'target-c', priority: 1, via_node: 'condition-b',
        via_port: 'out', wave: 1 }] },
  ], graph);
  assert.equal(replay.nodeStates['condition-b'].wave, 1,
    'replay must take the condition wave from the trace event');

  const restoreDocument = installDocumentStub();
  const changes = [];
  try {
    RTTryRun.configureTryRun({
      store: { graph, tree: { root: { nodes: graph.nodes } } },
      change: (kind, mutate) => {
        changes.push(kind);
        mutate({ root: { nodes: graph.nodes } });
        return true;
      },
      toast: () => {},
      getKit: () => ({ fit: () => {} }),
    });
    RTTryRun.apply(replay);
    assert.equal(RTTryRun.layoutByWaves(), true);
  } finally {
    RTTryRun.configureTryRun(null);
    RTTryRun.apply(null);
    restoreDocument();
  }
  const positions = Object.fromEntries(graph.nodes.map(node => [node.id, node.position]));
  assert.deepEqual(changes, ['layout']);
  assert.equal(positions.start.x, 30);
  assert.ok(positions['condition-b'].x >= positions['question-a'].x,
    'condition must not be laid out before its feeding question (condition x=' +
    positions['condition-b'].x + ', question x=' + positions['question-a'].x + ')');
  assert.ok(positions['condition-b'].x > positions.start.x,
    'branch-local condition must leave the phase-0 column');
});

test('try-run replay keeps legacy condition events without a wave field at wave 0', () => {
  const replay = RTReplay.rebuild([
    { event: 'condition', node_id: 'condition-legacy', source: 'text', matched: [], value: false },
  ], { nodes: [{ id: 'condition-legacy', type: 'condition' }], edges: [] });
  assert.equal(replay.nodeStates['condition-legacy'].wave, 0);
});

/* ── 12. 画布坐标边界：顶层 canvas ⇄ 内部 node.position（Task 3） ──── */

test('import dispatches top-level canvas into node positions', () => {
  const document = Object.assign({
    kind: 'sr-routing-graph', version: 7, name: '导入', root_token_id: 0, enabled: false, default: false, timezone: 'Asia/Shanghai',
    sticky: { enabled: false, ttl_seconds: 1800 },
    root: {
      id: 'root', type: 'graph', error_fallback: 't1',
      nodes: [
        { id: 'start', type: 'start' },
        { id: 't1', type: 'target', models: [{ model: 'fast' }], priority: 1 }
      ],
      edges: []
    },
    canvas: { start: { x: 11, y: 22 } }
  }, documentRuntime(['fast']));
  const result = RTDocument.parseImport(JSON.stringify(document));
  assert.equal(result.ok, true, JSON.stringify(result.issues));
  const start = result.tree.root.nodes.find(node => node.id === 'start');
  assert.deepEqual(start.position, { x: 11, y: 22 });
});

test('export collects node positions into a top-level canvas', () => {
  const tree = Object.assign({
    name: '导出', timezone: 'Asia/Shanghai',
    sticky: { enabled: false, ttl_seconds: 1800 },
    root: {
      id: 'root', type: 'graph', error_fallback: null,
      nodes: [
        { id: 'start', type: 'start', position: { x: 3, y: 4 } },
        { id: 't1', type: 'target', models: [{ model: 'fast' }], priority: 1 }
      ],
      edges: []
    }
  }, { runtime: documentRuntime(['fast']) });
  const document = JSON.parse(RTDocument.serialize(tree));
  assert.deepEqual(document.canvas, { start: { x: 3, y: 4 } });
  for (const node of document.root.nodes) assert.equal('position' in node, false);
});

test('import rejects a node-level position field', () => {
  const document = Object.assign({
    kind: 'sr-routing-graph', version: 7, name: '', root_token_id: 0, enabled: false, default: false, timezone: 'Asia/Shanghai',
    sticky: { enabled: false, ttl_seconds: 1800 },
    root: {
      id: 'root', type: 'graph', error_fallback: null,
      nodes: [{ id: 'start', type: 'start', position: { x: 1, y: 2 } }],
      edges: []
    }
  }, documentRuntime(['qwen3-8b']));
  const result = RTDocument.parseImport(JSON.stringify(document));
  assert.equal(result.ok, false);
  assert.ok(result.issues.some(item => item.code === 'graph_parse_error'));
});

test('invalid canvas shapes are rejected on import', () => {
  const base = Object.assign({
    kind: 'sr-routing-graph', version: 7, name: '', root_token_id: 0, enabled: false, default: false, timezone: 'Asia/Shanghai',
    sticky: { enabled: false, ttl_seconds: 1800 },
    root: { id: 'root', type: 'graph', error_fallback: null,
      nodes: [{ id: 'start', type: 'start' }], edges: [] }
  }, documentRuntime(['qwen3-8b']));
  for (const canvas of [[], { ghost: { x: 1, y: 2 } }, { start: { x: 1 } }]) {
    const result = RTDocument.parseImport(JSON.stringify(Object.assign({}, base, { canvas })));
    assert.equal(result.ok, false, JSON.stringify(canvas));
  }
});

/* ── 10. 自包含运行配置（backends / jev / jev_window / time_periods） ───
   四字段是画布 JSON 的运行配置事实源：Python 端 runtime.py 已完成，
   这里钉住控制台数据层的导入/导出/严格校验/行为 canonical 语义。 */

function selfContainedGraph() {
  return {
    id: 'root', type: 'graph', error_fallback: 'fast-target',
    nodes: [
      { id: 'start', type: 'start' },
      { id: 'fast-target', type: 'target', models: [{ model: 'fast', reasoning: 'high' }], priority: 1 },
      { id: 'strong-target', type: 'target', models: [{ model: 'strong', reasoning: null }], priority: 2 }
    ],
    edges: [
      { id: 'e-start-fast', source: 'start', source_port: 'out', target: 'fast-target', target_port: 'in_1', condition: null },
      { id: 'e-start-strong', source: 'start', source_port: 'out', target: 'strong-target', target_port: 'in_1', condition: null }
    ]
  };
}

/* 故意混入需要归一化的写法：provider 名/base_url 带空白与尾部斜杠、
   缺 key_env / reasoning_format、jev 缺 timeout/instructions/state_template、
   capability 带空白、profile 里放整数值数字（131072）与指数浮点（1e-5）。 */
function selfContainedDocument() {
  return {
    kind: 'sr-routing-graph', version: 7, name: '自包含决策组', root_token_id: 0, enabled: false, default: false, timezone: 'Asia/Shanghai',
    sticky: { enabled: true, ttl_seconds: 600 },
    backends: {
      providers: [
        { name: ' local ', base_url: ' http://runtime.test/v1/ ', key_env: 'RUNTIME_API_KEY', reasoning_format: 'openai' },
        { name: 'backup', base_url: 'https://backup.test/v1' }
      ],
      models: [
        {
          id: 'fast', upstream: 'fast-upstream', provider: 'local',
          profile: { capability: '  轻量  ', context_window: 131072, rate: 1e-5 }
        },
        {
          id: 'strong', upstream: 'strong-upstream', provider: 'backup',
          profile: { reasoning: { efforts: { off: null, high: 'high' }, default: 'off' } }
        }
      ]
    },
    jev: { id: 'jev-test', base_url: 'http://jev.test/v1', model: 'jev-model' },
    jev_window: { input_tokens: 1024, context_tokens: 4096 },
    time_periods: [
      { name: 'peak', days: [0, 1, 2, 3, 4], start: '09:00', end: '18:00' },
      { name: 'night', days: [5, 6], start: '22:00', end: '06:00' }
    ],
    root: selfContainedGraph(),
    canvas: {
      start: { x: 40, y: 180 },
      'fast-target': { x: 320, y: 120 },
      'strong-target': { x: 320, y: 260 }
    }
  };
}

function expectedRuntime() {
  const defaults = RTSchema.RUNTIME_DEFAULTS;
  return {
    backends: {
      providers: [
        { name: 'local', base_url: 'http://runtime.test/v1', key_env: 'RUNTIME_API_KEY', reasoning_format: 'openai' },
        { name: 'backup', base_url: 'https://backup.test/v1', key_env: '', reasoning_format: 'openai' }
      ],
      models: [
        {
          id: 'fast', upstream: 'fast-upstream', provider: 'local',
          profile: { capability: '轻量', context_window: 131072, rate: 1e-5 }
        },
        {
          id: 'strong', upstream: 'strong-upstream', provider: 'backup',
          profile: { reasoning: { efforts: { off: null, high: 'high' }, default: 'off' } }
        }
      ]
    },
    jev: {
      id: 'jev-test', base_url: 'http://jev.test/v1', model: 'jev-model', key_env: '',
      timeout_seconds: 10,
      state_template: defaults.state_template
    },
    jev_window: { input_tokens: 1024, context_tokens: 4096 },
    time_periods: [
      { name: 'peak', days: [0, 1, 2, 3, 4], start: '09:00', end: '18:00' },
      { name: 'night', days: [5, 6], start: '22:00', end: '06:00' }
    ]
  };
}

function importSelfContained() {
  const result = RTDocument.parseImport(JSON.stringify(selfContainedDocument()));
  assert.equal(result.ok, true, JSON.stringify(result.issues));
  return result;
}

function assertRuntimeRejected(mutate, label) {
  const document = selfContainedDocument();
  mutate(document);
  const result = RTDocument.parseImport(JSON.stringify(document));
  assert.equal(result.ok, false, label + ' was accepted');
  assert.equal(result.tree, undefined, label + ' returned a partial tree');
  assert.ok(result.issues.some(item => item.code === 'graph_parse_error'),
    label + ' did not report graph_parse_error: ' + JSON.stringify(result.issues));
}

test('self-contained documents import, normalize defaults and round-trip the runtime', () => {
  const result = importSelfContained();
  assert.deepEqual(result.tree.runtime, expectedRuntime());
  assert.equal(result.tree.name, '自包含决策组');
  assert.equal(hardIssues(result.issues).length, 0);
  assert.equal(RTSchema.hasRuntime(result.tree), true);
  /* 严格契约：新草稿同样携带完整运行快照，没有「无 runtime」的第二条路径。 */
  assert.equal(RTSchema.hasRuntime(minimalTree()), true);
  assert.deepEqual(Object.keys(minimalTree().runtime).sort(),
    ['backends', 'jev', 'jev_window', 'time_periods']);

  const text = RTDocument.serialize(result.tree);
  const document = JSON.parse(text);
  assert.equal(document.kind, 'sr-routing-graph');
  assert.deepEqual(document.backends, expectedRuntime().backends);
  assert.deepEqual(document.jev, expectedRuntime().jev);
  assert.deepEqual(document.jev_window, expectedRuntime().jev_window);
  assert.deepEqual(document.time_periods, expectedRuntime().time_periods);
  /* 导出文档不含任何密钥/派生字段的键名。 */
  for (const secret of ['api_key', 'key_present', 'key_source']) {
    assert.equal(text.includes(secret), false, 'serialize leaked ' + secret);
  }

  const rewritten = RTDocument.parseImport(text);
  assert.equal(rewritten.ok, true, JSON.stringify(rewritten.issues));
  assert.deepEqual(rewritten.tree.runtime, expectedRuntime());
  assert.equal(RTDocument.behaviorCanonical(rewritten.tree), RTDocument.behaviorCanonical(result.tree));

  /* 导出/保存 payload 用的投影：tree 与 runtime 对象两种入参等价。 */
  assert.deepEqual(RTSchema.runtimeDocumentView(result.tree), expectedRuntime());
  assert.deepEqual(RTSchema.runtimeDocumentView(result.tree.runtime), expectedRuntime());
  assert.deepEqual(RTSchema.runtimeDocumentView(minimalTree()), minimalTree().runtime);
});

test('serialize refuses tampered runtime secrets and never exports key material', () => {
  const imported = importSelfContained();
  /* 严格导出：运行配置里的密钥/派生密钥字段是解析非法态，serialize 直接拒绝，
     而不是把内部被污染的草稿「洗一遍」后继续导出（写路径同样会先被拒绝）。 */
  const tampered = RTSchema.clone(imported.tree);
  tampered.runtime.backends.providers[0].api_key = 'sk-should-not-be-exported';
  tampered.runtime.backends.providers[0].key_source = 'stored';
  tampered.runtime.jev.api_key = 'sk-should-not-be-exported';
  tampered.runtime.jev.key_present = true;
  assert.throws(() => RTDocument.serialize(tampered),
    /api_key|key_source|未知字段/, 'serialize exported a runtime carrying secret fields');

  /* 合法文档的导出文本只含四字段快照，不含任何密钥/派生字段键名。 */
  const text = RTDocument.serialize(imported.tree);
  const runtime = JSON.parse(text);
  for (const secret of ['api_key', 'key_present', 'key_source', 'authorization']) {
    assert.equal(text.includes(secret), false, 'serialize leaked ' + secret);
  }
  assert.deepEqual(runtime.backends.providers, expectedRuntime().backends.providers);
  assert.deepEqual(runtime.backends.models[0].id, expectedRuntime().backends.models[0].id);
  assert.deepEqual(runtime.jev, expectedRuntime().jev);

  /* 保存/试算 payload 的投影边界仍然脱敏：profile 里嵌套的密钥元数据被剔除。 */
  const metadata = RTSchema.clone(imported.tree);
  metadata.runtime.backends.models[0].profile.metadata = {
    labels: [{ 'API-KEY': 'sk-should-not-be-exported', tier: 'keep-me' }],
    authorization: 'sk-should-not-be-exported'
  };
  const view = RTSchema.runtimeDocumentView(metadata);
  assert.deepEqual(view.backends.models[0].profile.metadata, { labels: [{ tier: 'keep-me' }] });
  assert.equal(JSON.stringify(view).includes('sk-should-not-be-exported'), false);
});

test('self-contained documents accept a null jev block', () => {
  const document = selfContainedDocument();
  document.jev = null;
  const result = RTDocument.parseImport(JSON.stringify(document));
  assert.equal(result.ok, true, JSON.stringify(result.issues));
  assert.equal(result.tree.runtime.jev, null);
  const exported = JSON.parse(RTDocument.serialize(result.tree));
  assert.equal(Object.prototype.hasOwnProperty.call(exported, 'jev'), true);
  assert.equal(exported.jev, null);
  const rewritten = RTDocument.parseImport(RTDocument.serialize(result.tree));
  assert.deepEqual(rewritten.tree.runtime, result.tree.runtime);
});

test('legacy documents without the four runtime fields are rejected', () => {
  /* 旧文档（去掉四字段的同一份图）现在必须在 parseImport 阶段整体拒绝，
     不再有「无 runtime 文档 + 运行时从数据库补齐」的兼容分支。 */
  const legacyDocument = JSON.parse(fs.readFileSync(EXAMPLE_URL, 'utf8'));
  for (const field of RTSchema.RUNTIME_FIELDS) delete legacyDocument[field];
  const parsed = RTDocument.parseImport(JSON.stringify(legacyDocument));
  assert.equal(parsed.ok, false, 'a legacy document without runtime was accepted');
  assert.equal(parsed.tree, undefined);
  const issue = parsed.issues.find(item => item.code === 'graph_parse_error');
  assert.ok(issue, 'legacy rejection must be graph_parse_error');
  assert.match(issue.zh, /运行配置字段必须成组出现/);
  assert.match(issue.en, /Runtime fields must appear together/);

  /* 显式 runtime:null 同属被删除的控制契约：顶层 runtime 是未知 envelope 字段。 */
  const explicitNull = JSON.parse(fs.readFileSync(EXAMPLE_URL, 'utf8'));
  explicitNull.runtime = null;
  assert.equal(RTDocument.parseImport(JSON.stringify(explicitNull)).ok, false);

  /* serialize 也不再输出旧文档形态：缺 runtime 的树导出必须失败。 */
  const broken = minimalTree();
  delete broken.runtime;
  assert.throws(() => RTDocument.serialize(broken), /backends/);
});

test('runtime fields must appear together and accept no sibling runtime key', () => {
  for (const field of RTSchema.RUNTIME_FIELDS) {
    const document = selfContainedDocument();
    for (const other of RTSchema.RUNTIME_FIELDS) {
      if (other !== field) delete document[other];
    }
    const result = RTDocument.parseImport(JSON.stringify(document));
    assert.equal(result.ok, false, 'only ' + field + ' was accepted');
    const hard = hardIssues(result.issues);
    assert.equal(hard.length > 0, true, field);
    for (const item of hard) {
      assert.equal(item.code, 'graph_parse_error', field);
      assert.equal(item.level, 'hard', field);
      assert.equal(typeof item.zh, 'string', field);
      assert.equal(typeof item.en, 'string', field);
    }
  }

  const missingOne = selfContainedDocument();
  delete missingOne.time_periods;
  assert.equal(RTDocument.parseImport(JSON.stringify(missingOne)).ok, false);

  /* envelope 顶层只认这四个字段名：嵌套 runtime 或拼错的兄弟字段一律拒绝。 */
  const nested = selfContainedDocument();
  nested.runtime = {};
  assert.equal(RTDocument.parseImport(JSON.stringify(nested)).ok, false);
  const extraSibling = selfContainedDocument();
  extraSibling.jev_window_extra = { input_tokens: 1, context_tokens: 2 };
  assert.equal(RTDocument.parseImport(JSON.stringify(extraSibling)).ok, false);
});

test('documents containing any secret or derived key field are rejected', () => {
  const cases = [
    ['provider api_key', document => { document.backends.providers[0].api_key = 'sk-must-not-persist'; }],
    ['provider key_present', document => { document.backends.providers[0].key_present = true; }],
    ['provider key_source', document => { document.backends.providers[0].key_source = 'stored'; }],
    ['jev api_key', document => { document.jev.api_key = 'sk-must-not-persist'; }],
    ['jev key_present', document => { document.jev.key_present = false; }],
    ['jev key_source', document => { document.jev.key_source = 'environment'; }],
    ['profile api_key', document => { document.backends.models[0].profile.api_key = 'sk-must-not-persist'; }],
    ['profile API-KEY', document => { document.backends.models[0].profile['API-KEY'] = 'sk-must-not-persist'; }],
    ['profile Authorization', document => { document.backends.models[0].profile.Authorization = 'Bearer sk-must-not-persist'; }],
    ['profile nested object', document => {
      document.backends.models[0].profile.metadata = { auth: { authorization: 'sk-must-not-persist' } };
    }],
    ['profile nested array', document => {
      document.backends.models[0].profile.metadata = [{ key_source: 'stored' }];
    }],
    ['model key_source', document => { document.backends.models[1].key_source = 'environment'; }],
    ['period api_key', document => { document.time_periods[0].api_key = 'sk-must-not-persist'; }]
  ];
  for (const [label, mutate] of cases) assertRuntimeRejected(mutate, label);
});

test('secret detection normalizes case and separators without over-matching', () => {
  /* 与 Python runtime._secret_key 同一规则：大小写/连字符/下划线无关。 */
  for (const key of ['api_key', 'API-KEY', 'ApiKey', 'authorization', 'AUTHORIZATION',
    'key_present', 'Key-Source']) {
    assert.equal(RTSchema.isSecretField(key), true, key + ' must be treated as secret');
  }
  /* 只包含 "key" 的正常元数据必须保留，不能被模糊匹配误伤。 */
  for (const key of ['monkey', 'key', 'keys', 'keychain', 'hot_key', 'keyed']) {
    assert.equal(RTSchema.isSecretField(key), false, key + ' must stay a normal field');
  }
  assert.deepEqual(RTSchema.withoutSecretFields({
    api_key: 'x', nested: [{ authorization: 'y', tier: 'keep' }], monkey: 1
  }), { nested: [{ tier: 'keep' }], monkey: 1 });
});

test('invalid backend catalogs are rejected', () => {
  const cases = [
    ['duplicate provider', document => { document.backends.providers.push(RTSchema.clone(document.backends.providers[1])); }],
    ['duplicate model', document => { document.backends.models.push(RTSchema.clone(document.backends.models[1])); }],
    ['dangling provider', document => { document.backends.models[1].provider = 'missing'; }],
    ['invalid reasoning_format', document => { document.backends.providers[0].reasoning_format = 'chatml'; }],
    ['non-string reasoning_format', document => { document.backends.providers[0].reasoning_format = 7; }],
    ['invalid key_env', document => { document.backends.providers[0].key_env = '9BAD-ENV'; }],
    ['invalid provider name', document => { document.backends.providers[1].name = 'bad name'; }],
    ['invalid model id', document => { document.backends.models[1].id = '.hidden'; }],
    ['profile not an object', document => { document.backends.models[1].profile = []; }],
    ['capability not a string', document => { document.backends.models[1].profile = { capability: 7 }; }],
    ['upstream empty', document => { document.backends.models[1].upstream = '   '; }],
    ['provider base_url empty', document => { document.backends.providers[1].base_url = ' '; }],
    ['providers not a list', document => { document.backends.providers = {}; }],
    ['backends unknown field', document => { document.backends.extra = true; }],
    ['provider unknown field', document => { document.backends.providers[1].note = 'x'; }],
    ['model unknown field', document => { document.backends.models[1].upstream_key = 'x'; }],
    ['reasoning not an object', document => { document.backends.models[1].profile = { reasoning: 'high' }; }],
    ['reasoning efforts not an object', document => { document.backends.models[1].profile = { reasoning: { efforts: [] } }; }],
    ['reasoning unknown key', document => { document.backends.models[1].profile = { reasoning: { efforts: { off: null, high: 'high' }, temperature: 1 } }; }]
  ];
  for (const [label, mutate] of cases) assertRuntimeRejected(mutate, label);
});

test('invalid jev, window and time period values are rejected', () => {
  const cases = [
    ['jev not an object', document => { document.jev = 'http://jev.test'; }],
    ['jev unknown field', document => { document.jev.extra = true; }],
    ['jev base_url not http', document => { document.jev.base_url = 'ftp://jev.test/v1'; }],
    ['jev base_url with query', document => { document.jev.base_url = 'http://jev.test/v1?x=1'; }],
    ['jev model empty', document => { document.jev.model = '  '; }],
    ['jev timeout zero', document => { document.jev.timeout_seconds = 0; }],
    ['jev timeout too large', document => { document.jev.timeout_seconds = 121; }],
    ['jev timeout string', document => { document.jev.timeout_seconds = '10'; }],
    ['jev state_template without request', document => { document.jev.state_template = 'no placeholder'; }],
    ['jev state_template with extra field', document => { document.jev.state_template = '{request}{other}'; }],
    ['window input below minimum', document => { document.jev_window.input_tokens = 255; }],
    ['window context below minimum', document => { document.jev_window.context_tokens = 511; }],
    ['window input above maximum', document => { document.jev_window.input_tokens = 131073; }],
    ['window input above context', document => { document.jev_window.input_tokens = 8192; }],
    ['window tokens not integers', document => { document.jev_window.input_tokens = 1024.5; }],
    ['window unknown field', document => { document.jev_window.budget = 1; }],
    ['time_periods not a list', document => { document.time_periods = {}; }],
    ['period unknown field', document => { document.time_periods[0].extra = true; }],
    ['period missing end', document => { delete document.time_periods[0].end; }],
    ['duplicate period name', document => { document.time_periods[1].name = 'peak'; }],
    ['period empty days', document => { document.time_periods[0].days = []; }],
    ['period day out of range', document => { document.time_periods[0].days = [0, 7]; }],
    ['period duplicate day', document => { document.time_periods[0].days = [1, 1]; }],
    ['period day not an integer', document => { document.time_periods[0].days = [0, 1.5]; }],
    ['period start out of range', document => { document.time_periods[0].start = '24:00'; }],
    ['period end out of range', document => { document.time_periods[0].end = '09:60'; }],
    ['period start format', document => { document.time_periods[0].start = '9am'; }],
    ['period name empty', document => { document.time_periods[0].name = ' '; }]
  ];
  for (const [label, mutate] of cases) assertRuntimeRejected(mutate, label);
});

test('strict runtime contract rejects missing fields, jev.id and runtime:null', () => {
  const imported = importSelfContained();
  /* 缺任一运行字段：整体拒绝并点名缺失字段。 */
  for (const field of RTSchema.RUNTIME_FIELDS) {
    const document = JSON.parse(RTDocument.serialize(imported.tree));
    delete document[field];
    const result = RTDocument.parseImport(JSON.stringify(document));
    assert.equal(result.ok, false, 'import accepted a document without ' + field);
    const issue = result.issues.find(item => item.code === 'graph_parse_error');
    assert.ok(issue && issue.zh.includes(field),
      'missing ' + field + ' did not produce a field-specific graph_parse_error');
  }
  /* JEV 快照必须带服务 id（Python runtime._jev 同规则）。 */
  const withoutId = JSON.parse(RTDocument.serialize(imported.tree));
  delete withoutId.jev.id;
  const rejected = RTDocument.parseImport(JSON.stringify(withoutId));
  assert.equal(rejected.ok, false);
  assert.ok(rejected.issues.some(item => item.code === 'graph_parse_error' && /jev\.id/.test(item.zh)));
  /* runtime 控制字段（嵌套对象 / null）不是文档契约。 */
  for (const control of [null, { backends: withoutId.backends }]) {
    const document = JSON.parse(RTDocument.serialize(imported.tree));
    document.runtime = control;
    assert.equal(RTDocument.parseImport(JSON.stringify(document)).ok, false,
      'a runtime control field was accepted: ' + JSON.stringify(control));
  }
});

test('complete round-trip preserves the four runtime fields and canvas coordinates', () => {
  const imported = importSelfContained();
  /* 给每个节点不同的坐标：导出必须把内部 position 收集到顶层 canvas 并原样保留。 */
  imported.tree.root.nodes.forEach((node, index) => {
    node.position = { x: 13 * index + 1, y: 7 * index + 2 };
  });
  const document = JSON.parse(RTDocument.serialize(imported.tree));
  assert.deepEqual(Object.keys(document).sort(), [
    'backends', 'canvas', 'default', 'root_token_id', 'enabled', 'jev', 'jev_window',
    'kind', 'name', 'root', 'sticky', 'time_periods', 'timezone', 'version'
  ].sort());
  assert.equal(document.runtime, undefined);
  const parsedBack = RTDocument.parseImport(JSON.stringify(document));
  assert.equal(parsedBack.ok, true, JSON.stringify(parsedBack.issues));
  assert.deepEqual(parsedBack.tree.runtime, imported.tree.runtime);
  assert.deepEqual(parsedBack.tree.root.nodes.map(node => node.position),
    imported.tree.root.nodes.map(node => node.position),
    'the top-level canvas coordinates did not survive the round-trip');
  assert.equal(RTDocument.behaviorCanonical(parsedBack.tree),
    RTDocument.behaviorCanonical(imported.tree));
});

test('runtime canonical keeps declared order and normalizes integral numbers', () => {
  const imported = importSelfContained();
  const canonical = RTDocument.behaviorCanonical(imported.tree);
  assert.ok(canonical.includes('"timeout_seconds":10'), canonical);
  assert.ok(canonical.includes('"context_window":131072'), canonical);
  /* 非整数浮点必须走 Python repr（1e-05），否则与 tree_revision_of 不一致。 */
  assert.ok(canonical.includes('"rate":1e-05'), canonical);
  assert.equal(canonical.includes('10.0'), false);

  const integerDocument = selfContainedDocument();
  integerDocument.jev.timeout_seconds = 10;
  integerDocument.backends.models[0].profile.context_window = 131072;
  const integerText = JSON.stringify(integerDocument);
  const floatText = integerText
    .replace('"timeout_seconds":10', '"timeout_seconds":10.0')
    .replace('"context_window":131072', '"context_window":131072.0');
  assert.notEqual(integerText, floatText);
  const integerImport = RTDocument.parseImport(integerText);
  const floatImport = RTDocument.parseImport(floatText);
  assert.equal(integerImport.ok, true, JSON.stringify(integerImport.issues));
  assert.equal(floatImport.ok, true, JSON.stringify(floatImport.issues));
  assert.equal(RTDocument.behaviorCanonical(integerImport.tree), RTDocument.behaviorCanonical(floatImport.tree));

  /* providers / models / time_periods 保持输入顺序，不排序。 */
  const reversedProviders = selfContainedDocument();
  reversedProviders.backends.providers.reverse();
  const reversedImport = RTDocument.parseImport(JSON.stringify(reversedProviders));
  assert.equal(reversedImport.ok, true, JSON.stringify(reversedImport.issues));
  assert.notEqual(RTDocument.behaviorCanonical(reversedImport.tree), canonical);

  const reversedPeriods = selfContainedDocument();
  reversedPeriods.time_periods.reverse();
  const reversedPeriodsImport = RTDocument.parseImport(JSON.stringify(reversedPeriods));
  assert.equal(reversedPeriodsImport.ok, true);
  assert.notEqual(RTDocument.behaviorCanonical(reversedPeriodsImport.tree), canonical);

  const reversedModels = selfContainedDocument();
  reversedModels.backends.models.reverse();
  const reversedModelsImport = RTDocument.parseImport(JSON.stringify(reversedModels));
  assert.equal(reversedModelsImport.ok, true);
  assert.notEqual(RTDocument.behaviorCanonical(reversedModelsImport.tree), canonical);
});

test('runtimeBehaviorView projects only the Python behavior shape', () => {
  const imported = importSelfContained();
  const view = RTSchema.runtimeBehaviorView(imported.tree);
  assert.deepEqual(Object.keys(view).sort(), ['backends', 'jev', 'jev_window', 'time_periods']);
  assert.deepEqual(Object.keys(view.backends).sort(), ['models', 'providers']);
  assert.deepEqual(view.backends.providers[1],
    { name: 'backup', base_url: 'https://backup.test/v1', key_env: '', reasoning_format: 'openai' });
  assert.deepEqual(view.backends.models[0].profile, { capability: '轻量', context_window: 131072, rate: 1e-5 });
  assert.deepEqual(view.jev_window, { input_tokens: 1024, context_tokens: 4096 });
  assert.deepEqual(view.time_periods[0], { name: 'peak', days: [0, 1, 2, 3, 4], start: '09:00', end: '18:00' });

  /* tree / runtime 对象 / flat envelope 三种入参都要能读取。 */
  assert.deepEqual(RTSchema.runtimeBehaviorView(imported.tree.runtime), view);
  const flat = Object.assign({}, imported.tree.runtime, { name: 'envelope' });
  assert.deepEqual(RTSchema.runtimeBehaviorView(flat), view);
  const minimalView = RTSchema.runtimeBehaviorView(minimalTree());
  assert.deepEqual(Object.keys(minimalView).sort(), ['backends', 'jev', 'jev_window', 'time_periods']);
  assert.equal(minimalView.jev, null);
  /* 投影函数对「完全没有 runtime」保持返回 null（内部草稿兜底）；解析入口已严格拒绝。 */
  assert.equal(RTSchema.runtimeBehaviorView({ runtime: null }), null);

  /* 派生/未知字段不进 canonical：即使调用方污染了 runtime。 */
  const tampered = RTSchema.clone(imported.tree);
  tampered.runtime.backends.providers[0].api_key = 'sk-should-not-be-hashed';
  tampered.runtime.backends.providers[0].key_source = 'stored';
  tampered.runtime.jev.key_present = true;
  const tamperedView = RTSchema.runtimeBehaviorView(tampered);
  const serialized = JSON.stringify(tamperedView);
  assert.equal(serialized.includes('sk-should-not-be-hashed'), false);
  assert.equal(serialized.includes('key_source'), false);
  assert.equal(serialized.includes('key_present'), false);
});

test('runtime edits classify as behavior changes, not display or layout', () => {
  const imported = importSelfContained();
  const tree = imported.tree;
  assert.equal(RTDocument.changeKind(tree, RTSchema.clone(tree)), 'clean');

  const jevChanged = RTSchema.clone(tree);
  jevChanged.runtime.jev.model = 'jev-model-2';
  assert.equal(RTDocument.changeKind(tree, jevChanged), 'behavior');

  const timeoutChanged = RTSchema.clone(tree);
  timeoutChanged.runtime.jev.timeout_seconds = 12.5;
  assert.equal(RTDocument.changeKind(tree, timeoutChanged), 'behavior');

  const providerChanged = RTSchema.clone(tree);
  providerChanged.runtime.backends.providers[1].base_url = 'https://backup.test/v2';
  assert.equal(RTDocument.changeKind(tree, providerChanged), 'behavior');

  const modelChanged = RTSchema.clone(tree);
  modelChanged.runtime.backends.models[1].profile = {};
  assert.equal(RTDocument.changeKind(tree, modelChanged), 'behavior');

  const periodsChanged = RTSchema.clone(tree);
  periodsChanged.runtime.time_periods[0].start = '08:00';
  assert.equal(RTDocument.changeKind(tree, periodsChanged), 'behavior');

  const runtimeRemoved = RTSchema.clone(tree);
  runtimeRemoved.runtime = null;
  assert.equal(RTDocument.changeKind(tree, runtimeRemoved), 'behavior');

  const renamed = RTSchema.clone(tree);
  renamed.name = '改名';
  assert.equal(RTDocument.changeKind(tree, renamed), 'display');

  const moved = RTSchema.clone(tree);
  moved.root.nodes[0].position = { x: 1, y: 2 };
  assert.equal(RTDocument.changeKind(tree, moved), 'layout');

  /* 严格契约下草稿必须自带完整 runtime（没有「保存时再从数据库物化」的路径）；
     整组换成另一份 runtime 快照仍是行为变更。 */
  const otherRuntime = RTSchema.clone(minimalTree());
  otherRuntime.runtime = RTSchema.clone(tree.runtime);
  assert.equal(RTDocument.changeKind(minimalTree(), otherRuntime), 'behavior');
});

test('validateRuntime requires a complete runtime and reports graph_parse_error otherwise', () => {
  const imported = importSelfContained();
  assert.deepEqual(RTSchema.validateRuntime(imported.tree), []);
  assert.deepEqual(RTSchema.validateRuntime(imported.tree.runtime), []);
  /* 严格契约：没有 runtime / runtime:null 都是硬错误（保存前本地也会拦住）。 */
  for (const empty of [null, undefined, { runtime: null }, {}]) {
    const emptyIssues = RTSchema.validateRuntime(empty);
    assert.ok(emptyIssues.length > 0, 'missing runtime was accepted: ' + JSON.stringify(empty));
    assert.ok(emptyIssues.every(item => item.code === 'graph_parse_error' && item.level !== 'hint'));
  }
  assert.deepEqual(RTSchema.validateRuntime(minimalTree()), []);

  const broken = RTSchema.clone(imported.tree.runtime);
  broken.jev_window.input_tokens = 4096;
  broken.jev_window.context_tokens = 1024;
  broken.time_periods[0].days = [9];
  const issues = RTSchema.validateRuntime(broken);
  assert.ok(issues.length >= 2, JSON.stringify(issues));
  for (const item of issues) {
    assert.equal(item.code, 'graph_parse_error');
    assert.equal(item.level, 'hard');
    assert.equal(typeof item.zh, 'string');
    assert.equal(typeof item.en, 'string');
    assert.equal(item.node_id, '');
    assert.equal(item.edge_id, '');
    assert.equal(item.port, '');
  }

  /* 嵌套 runtime 缺字段属于「成组出现」错误。 */
  const partial = RTSchema.clone(imported.tree);
  delete partial.runtime.jev_window;
  const partialIssues = RTSchema.validateRuntime(partial);
  assert.ok(partialIssues.some(item => item.code === 'graph_parse_error'));

  const flatPartial = RTSchema.clone(imported.tree.runtime);
  delete flatPartial.time_periods;
  assert.ok(RTSchema.validateRuntime(flatPartial).some(item => item.code === 'graph_parse_error'));
});

test('parseImport keeps runtime on the tree and validate covers envelope runtime fields', () => {
  const imported = importSelfContained();
  assert.deepEqual(hardIssues(RTGraph.validate(imported.tree)), []);

  /* API envelope 形态（flat 四字段）也必须被 validate 识别。 */
  const envelope = {
    id: 'tree-1',
    enabled: true,
    name: imported.tree.name,
    timezone: imported.tree.timezone,
    sticky: imported.tree.sticky,
    root: RTSchema.clone(imported.tree.root)
  };
  Object.assign(envelope, RTSchema.clone(imported.tree.runtime));
  assert.deepEqual(hardIssues(RTGraph.validate(envelope)), []);

  const badEnvelope = RTSchema.clone(envelope);
  badEnvelope.backends.providers[0].api_key = 'sk-must-not-persist';
  const badEnvelopeIssues = hardIssues(RTGraph.validate(badEnvelope));
  assert.ok(badEnvelopeIssues.some(item => item.code === 'graph_parse_error'),
    JSON.stringify(badEnvelopeIssues));
});

/* ── 14. v7 文档契约：root_token_id / enabled / default ─────────────── */

function minimalTreeDocument(overrides) {
  /* 导入文档的坐标只能来自顶层 canvas：把内部 position 收集到 canvas。 */
  const root = RTSchema.clone(minimalTree().root);
  const canvas = {};
  root.nodes.forEach(node => {
    if (!node || !node.position) return;
    canvas[node.id] = node.position;
    delete node.position;
  });
  const document = Object.assign({
    kind: 'sr-routing-graph', version: 7, name: 'v7', root_token_id: 0,
    enabled: false, default: false, timezone: 'Asia/Shanghai',
    sticky: { enabled: false, ttl_seconds: 1800 },
    root: root,
  }, documentRuntime(['qwen3-8b']), overrides || {});
  if (Object.keys(canvas).length) document.canvas = canvas;
  return document;
}

test('normalizeRootTokenId validates the v7 binding', () => {
  assert.equal(RTGraph.normalizeRootTokenId(undefined), 0);
  assert.equal(RTGraph.normalizeRootTokenId(null), 0);
  assert.equal(RTGraph.normalizeRootTokenId(0), 0);
  assert.equal(RTGraph.normalizeRootTokenId(2), 2);
  assert.equal(RTGraph.normalizeRootTokenId(2147483647), 2147483647);
  for (const value of [-1, 1.5, '2', true, false, 2147483648, [2], {}]) {
    assert.throws(() => RTGraph.normalizeRootTokenId(value), /root_token_id/,
      'accepted illegal root_token_id ' + JSON.stringify(value));
  }
});

test('v7 envelope carries root_token_id and rejects token_ids', () => {
  const raw = minimalTreeDocument();
  raw.root_token_id = 2;
  const parsed = RTDocument.parseImport(JSON.stringify(raw));
  assert.equal(parsed.ok, true, JSON.stringify(parsed.issues));
  assert.equal(parsed.tree.root_token_id, 2);

  /* v7 文档里出现 v5 的 token_ids：未知字段，整体拒绝（不迁移、不降级）。 */
  const legacy = minimalTreeDocument();
  delete legacy.root_token_id;
  legacy.token_ids = [2];
  const rejected = RTDocument.parseImport(JSON.stringify(legacy));
  assert.equal(rejected.ok, false, 'a v7 document with token_ids was accepted');
  assert.equal(rejected.tree, undefined);
  const issue = (rejected.issues || []).find(item => item.code === 'graph_parse_error');
  assert.ok(issue, 'token_ids did not produce graph_parse_error');
  assert.match(issue.zh, /token_ids/);
  assert.match(issue.en, /token_ids/);

  /* API envelope（内部树形态）同样只认 root_token_id：token_ids 是未知字段。 */
  assert.deepEqual(hardIssues(RTGraph.validate(parsed.tree)), []);
  const legacyEnvelope = RTSchema.clone(parsed.tree);
  delete legacyEnvelope.root_token_id;
  legacyEnvelope.token_ids = [2];
  const envelopeIssues = hardIssues(RTGraph.validate(legacyEnvelope));
  assert.ok(envelopeIssues.some(item => item.code === 'graph_parse_error'),
    JSON.stringify(envelopeIssues));
});

test('v7 documents require root_token_id, enabled and default', () => {
  for (const field of ['root_token_id', 'enabled', 'default']) {
    const document = minimalTreeDocument();
    delete document[field];
    const result = RTDocument.parseImport(JSON.stringify(document));
    assert.equal(result.ok, false, 'import accepted a v7 document without ' + field);
    assert.equal(result.tree, undefined);
    const issue = (result.issues || []).find(item => item.code === 'graph_parse_error');
    assert.ok(issue, 'missing ' + field + ' did not report graph_parse_error');
    assert.ok(issue.zh.includes(field), 'issue does not name ' + field + ': ' + issue.zh);
  }
});

test('v7 import carries the single root token id', () => {
  const result = RTDocument.parseImport(JSON.stringify(
    minimalTreeDocument({ root_token_id: 7 })));
  assert.equal(result.ok, true, JSON.stringify(result.issues));
  assert.equal(result.tree.root_token_id, 7);
  /* 内部树固定 lifecycle off：导入永远不产生启用/默认图。 */
  assert.equal(result.tree.enabled, false);
  assert.equal(result.tree.default, false);
});

test('v7 rejects non-integer, negative and out-of-range root token ids', () => {
  for (const rootTokenId of [-1, 1.5, '2', true, false, 2 ** 31, [2], {}]) {
    const result = RTDocument.parseImport(JSON.stringify(
      minimalTreeDocument({ root_token_id: rootTokenId })));
    assert.equal(result.ok, false, 'import accepted root_token_id ' + JSON.stringify(rootTokenId));
    assert.ok((result.issues || []).some(item => item.code === 'graph_parse_error'),
      'invalid root_token_id did not report graph_parse_error');
  }
  /* null/缺省按 0：与服务端 _root_token_id_from_dict 对齐（0 = 草稿未绑定）。 */
  const nullable = RTDocument.parseImport(JSON.stringify(
    minimalTreeDocument({ root_token_id: null })));
  assert.equal(nullable.ok, true, JSON.stringify(nullable.issues));
  assert.equal(nullable.tree.root_token_id, 0);
});

test('v7 rejects a default graph that is not enabled', () => {
  const result = RTDocument.parseImport(JSON.stringify(
    minimalTreeDocument({ enabled: false, default: true })));
  assert.equal(result.ok, false);
  assert.ok(result.issues.some(item =>
    item.code === 'graph_parse_error' && /default graph must be enabled/.test(item.en)));
  for (const enabled of ['yes', 1, null]) {
    const rejected = RTDocument.parseImport(JSON.stringify(minimalTreeDocument({ enabled })));
    assert.equal(rejected.ok, false, 'non-boolean enabled was accepted: ' + String(enabled));
  }
});

test('v7 serialize writes lifecycle/root_token_id and behavior canonical excludes lifecycle', () => {
  const imported = RTDocument.parseImport(JSON.stringify(
    minimalTreeDocument({ root_token_id: 2 })));
  assert.equal(imported.ok, true, JSON.stringify(imported.issues));
  assert.equal(RTGraph.VERSION, 7);
  const exported = JSON.parse(RTDocument.serialize(imported.tree));
  assert.equal(exported.version, 7);
  assert.equal(exported.root_token_id, 2);
  assert.equal(exported.enabled, false);
  assert.equal(exported.default, false);

  const canonical = RTDocument.behaviorCanonical(imported.tree);
  assert.ok(canonical.includes('"root_token_id":2'), canonical);
  /* 生命周期不参与行为 canonical；主 KEY 绑定参与。 */
  const enabled = Object.assign(RTSchema.clone(imported.tree), { enabled: true, default: true });
  assert.equal(RTDocument.behaviorCanonical(enabled), canonical);
  const rebound = Object.assign(RTSchema.clone(imported.tree), { root_token_id: 3 });
  assert.notEqual(RTDocument.behaviorCanonical(rebound), canonical);
});

test('lifecycle flags are outside behavior canonical and changeKind; root binding is inside', () => {
  const imported = RTDocument.parseImport(JSON.stringify(
    minimalTreeDocument({ root_token_id: 2 })));
  assert.equal(imported.ok, true, JSON.stringify(imported.issues));
  const tree = imported.tree;
  /* 启停/默认切换是服务端生命周期写：不得进入 behavior 或 editable canonical，
     否则一次 lifecycle 回包就会把干净草稿判脏、或把主 KEY 编辑当成生命周期丢弃。 */
  const enabled = Object.assign(RTSchema.clone(tree), { enabled: true, default: true });
  const disabled = Object.assign(RTSchema.clone(tree), { enabled: false, default: false });
  assert.equal(RTDocument.changeKind(tree, enabled), 'clean',
    'enabled/default leaked into the editable canonical');
  assert.equal(RTDocument.changeKind(enabled, disabled), 'clean');
  assert.equal(RTDocument.behaviorCanonical(enabled), RTDocument.behaviorCanonical(disabled));
  /* root_token_id 是行为（参与 tree_revision）：必须判 behavior，不能只判 display。 */
  const rebound = Object.assign(RTSchema.clone(tree), { root_token_id: 3 });
  assert.equal(RTDocument.changeKind(tree, rebound), 'behavior',
    'a root token binding edit must be a behavior change');
  const renamed = Object.assign(RTSchema.clone(tree), { name: '改名' });
  assert.equal(RTDocument.changeKind(tree, renamed), 'display',
    'a name edit must stay a display change');
});

test('createMinimalTree returns v7 lifecycle defaults', () => {
  const tree = RTDocument.createMinimalTree('qwen3-8b', minimalRuntime('qwen3-8b'));
  assert.equal(tree.root_token_id, 0);
  assert.equal(tree.enabled, false);
  assert.equal(tree.default, false);
  /* chips 投影容错：缺失/非法一律按 0，绝不抛错。 */
  assert.equal(RTGraph.rootTokenIdOf(tree), 0);
  assert.equal(RTGraph.rootTokenIdOf({ root_token_id: 7 }), 7);
  assert.equal(RTGraph.rootTokenIdOf({ root_token_id: '7' }), 0);
  assert.equal(RTGraph.rootTokenIdOf({ root_token_id: -1 }), 0);
  assert.equal(RTGraph.rootTokenIdOf({}), 0);
  assert.equal(RTGraph.rootTokenIdOf(null), 0);
});

/* ── 15. v7 单根流程：版本门 / condition 输入槽 / node_unreachable ───── */

function minimalGraph() {
  return minimalTree().root;
}

function floatingConditionGraph() {
  /* 浮空 condition：零入边 → v7 报 node_unreachable（kind=condition）。 */
  const graph = minimalGraph();
  graph.nodes.push({ id: 'cond-x', type: 'condition', source: 'text', contains_any: ['命中'] });
  return graph;
}

function fallbackOnlyTargetGraph() {
  /* 只靠 error_fallback 激活的 target：零入边但豁免可达性检查。 */
  const graph = minimalGraph();
  graph.nodes.push({
    id: 'fallback-only', type: 'target', models: [{ model: 'qwen3-8b' }], priority: 2,
  });
  graph.error_fallback = 'fallback-only';
  return graph;
}

test('v7 envelope gate accepts version 7 and rejects v6', () => {
  const raw = minimalTreeDocument();
  raw.version = 7;
  const parsed = RTDocument.parseImport(JSON.stringify(raw));
  assert.equal(parsed.ok, true, JSON.stringify(parsed.issues));
  assert.equal(hardIssues(parsed.issues).length, 0);
  raw.version = 6;
  const rejected = RTDocument.parseImport(JSON.stringify(raw));
  assert.equal(rejected.ok, false);
  assert.ok(rejected.issues.some(i => i.code === 'graph_parse_error'));
});

test('condition nodes expose input slots and accept connections', () => {
  const graph = minimalGraph();
  graph.nodes.push({ id: 'cond-x', type: 'condition', source: 'text', contains_any: ['命中'] });
  const ports = RTGraph.portsOf(graph.nodes.find(n => n.id === 'cond-x'), graph);
  assert.ok(ports.some(p => p.id === 'out' && p.dir === 'out'));
  assert.ok(RTGraph.nextSlot(graph, 'cond-x') === 'in_1');
  const check = RTGraph.canConnect(graph, { source: 'start', source_port: 'out',
                                             target: 'cond-x', target_port: 'in_1' });
  assert.equal(check.ok, true);
});

test('unreachable nodes report node_unreachable with kind', () => {
  const issues = RTGraph.validate(floatingConditionGraph());
  const hit = issues.find(i => i.code === 'node_unreachable');
  assert.ok(hit && hit.params.kind === 'condition');
  assert.ok(String(hit.zh).includes('不可达'));
});

test('error_fallback target is exempt from reachability', () => {
  const issues = RTGraph.validate(fallbackOnlyTargetGraph());
  assert.ok(!issues.some(i => i.code === 'node_unreachable'));
});

test('condition cards render input slots and the out port', () => {
  /* v7：condition 的输入槽必须有 DOM 锚点（canvas 的 portAnchor / findInputPort /
     highlightCompatible 都按 [data-port][data-port-dir="in"] 查），否则
     start→condition 边在画布上被静默丢掉。 */
  const graph = minimalGraph();
  graph.nodes.push({ id: 'cond-x', type: 'condition', source: 'text', contains_any: ['抢修'] });
  graph.edges.push({
    id: 'e-start-cond-x', source: 'start', source_port: 'out',
    target: 'cond-x', target_port: 'in_1', condition: null,
  });
  const html = RTCards.nodeCard(graph, graph.nodes.find(node => node.id === 'cond-x'));
  assert.match(html, /data-port-id="in_1" data-port-dir="in"/,
    'the condition card lost its input-slot port anchor');
  assert.match(html, /data-slot="in_1" data-edge="e-start-cond-x"/,
    'the condition card does not render the occupied slot row');
  assert.match(html, /data-port-id="out" data-port-dir="out"/,
    'the condition card lost its out port');
});

/* ── 12. 请求事实条件（Task 8：source=request + fact） ───────────────
   Core/服务端契约：{type:"condition", source:"request", fact} 走事实注册表；
   校验与 Python router/routing/graph/validate.py 的四类 condition_config_invalid
   逐一对应（params.kind / params.fact）。 */

function requestConditionTree(extra) {
  const tree = minimalTree();
  tree.root.nodes.push(Object.assign({
    id: 'c-agent', type: 'condition', source: 'request',
    fact: 'has_tool_history', position: { x: 100, y: 100 },
  }, extra || {}));
  tree.root.edges.push({
    id: 'e-agent', source: 'start', source_port: 'out',
    target: 'c-agent', target_port: 'in_1', condition: null,
  });
  return tree;
}

function textConditionTree(extra) {
  const tree = minimalTree();
  tree.root.nodes.push(Object.assign({
    id: 'c-text', type: 'condition', source: 'text',
    contains_any: ['抢修'], position: { x: 100, y: 100 },
  }, extra || {}));
  tree.root.edges.push({
    id: 'e-text', source: 'start', source_port: 'out',
    target: 'c-text', target_port: 'in_1', condition: null,
  });
  return tree;
}

function periodsConditionTree(extra) {
  const tree = minimalTree();
  tree.root.nodes.push(Object.assign({
    id: 'c-periods', type: 'condition', source: 'periods',
    periods: ['peak'], position: { x: 100, y: 100 },
  }, extra || {}));
  tree.root.edges.push({
    id: 'e-periods', source: 'start', source_port: 'out',
    target: 'c-periods', target_port: 'in_1', condition: null,
  });
  return tree;
}

test('text and period conditions never grow a default fact key', () => {
  for (const build of [textConditionTree, periodsConditionTree]) {
    const parsed = RTDocument.parseImport(importText(build()));
    assert.equal(parsed.ok, true, JSON.stringify(parsed.issues));
    const node = parsed.tree.root.nodes.find(item => item.type === 'condition');
    assert.equal(Object.prototype.hasOwnProperty.call(node, 'fact'), false,
      node.source + ' condition grew a fact key on import');
    const exported = JSON.parse(RTDocument.serialize(parsed.tree));
    const exportedNode = exported.root.nodes.find(item => item.type === 'condition');
    assert.equal(Object.prototype.hasOwnProperty.call(exportedNode, 'fact'), false,
      node.source + ' condition grew a fact key on export');
    assert.doesNotMatch(RTDocument.behaviorCanonical(parsed.tree), /"fact"/,
      node.source + ' condition leaked a fact into the behavior canonical');
  }
});

test('request condition cards render the fact label, description and out port', () => {
  const graph = minimalGraph();
  graph.nodes.push({ id: 'c-agent', type: 'condition', source: 'request',
    fact: 'has_tool_history' });
  graph.edges.push({
    id: 'e-start-c-agent', source: 'start', source_port: 'out',
    target: 'c-agent', target_port: 'in_1', condition: null,
  });
  const html = RTCards.nodeCard(graph, graph.nodes.find(node => node.id === 'c-agent'));
  assert.match(html, /data-fact="has_tool_history"/,
    'the request condition card does not expose its fact');
  assert.match(html, /工具历史/, 'the request condition card lost the translated fact title');
  assert.match(html, /role=tool/,
    'the request condition card lost the translated fact description');
  assert.match(html, /data-port-id="out" data-port-dir="out"/,
    'the request condition card lost its out port');
  assert.doesNotMatch(html, /rtc-kw is-empty/,
    'the request condition card rendered the empty-condition chip');
  assert.doesNotMatch(html, /data-period=/,
    'the request condition card fell through the periods branch');
});

/* ── Task 9 · 试算/回放的请求事实快照（仅控制台展示层） ───────────────
   控制台只做「复选框 → 完整事实向量」的 UI 归一化；严格 DTO（Core 与真实
   数据面）从不使用这个 helper，也不会接受缺省/部分事实。 */
test('completeRequestFacts normalizes UI facts into the complete strict vector', () => {
  const facts = RTRequestFacts.completeRequestFacts({ has_tool_history: true });
  assert.deepEqual(facts, { has_tool_history: true });
  assert.deepEqual(RTRequestFacts.completeRequestFacts(null),
    { has_tool_history: false });
  assert.deepEqual(RTRequestFacts.completeRequestFacts(undefined),
    { has_tool_history: false });
  /* 部分对象 / 非布尔值都按「未勾选」归一化，注册表外的事实绝不被带上。 */
  assert.deepEqual(RTRequestFacts.completeRequestFacts({}),
    { has_tool_history: false });
  assert.deepEqual(RTRequestFacts.completeRequestFacts({ has_tool_history: 'true' }),
    { has_tool_history: false });
  assert.deepEqual(
    RTRequestFacts.completeRequestFacts({ has_tool_history: 1, extra: true }),
    { has_tool_history: false });
  assert.deepEqual(Object.keys(facts).sort(),
    RTRequestFacts.REQUEST_FACT_DEFINITIONS.map(definition => definition.id).sort(),
    'the UI helper must be driven by the fact registry, not a hand-written list');
  /* 纯函数：不改输入对象。 */
  const input = { has_tool_history: true };
  RTRequestFacts.completeRequestFacts(input);
  assert.deepEqual(input, { has_tool_history: true });
});

test('replay rebuild carries request metadata without deriving graph state', () => {
  const graph = {
    nodes: [
      { id: 'start', type: 'start', position: { x: 0, y: 0 } },
      { id: 'cond-agent', type: 'condition', source: 'request', fact: 'has_tool_history' },
      { id: 'target-a', type: 'target', position: { x: 0, y: 0 } },
    ],
    edges: [],
  };
  const request = {
    analysis_input: '带工具历史的请求',
    requested_model: 'auto',
    session_hash: 'abc',
    request_facts: { has_tool_history: true },
  };
  /* 同一份 trace 下，带/不带请求元数据必须得到完全相同的图状态：
     事实只是随请求搬运的展示元数据，绝不参与节点/边推导。 */
  const trace = [
    { event: 'condition', node_id: 'cond-agent', value: false, matched: [], source: 'text' },
  ];
  const withoutRequest = RTReplay.rebuild(trace, graph);
  const withRequest = RTReplay.rebuild(trace, graph, request);
  assert.deepEqual(withRequest.nodeStates, withoutRequest.nodeStates,
    'request facts changed node state derivation');
  assert.deepEqual(withRequest.edgeStates, withoutRequest.edgeStates);
  assert.deepEqual(withRequest.waves, withoutRequest.waves);
  assert.equal(withRequest.nodeStates['cond-agent'].ports.out, false,
    'the request fact overrode the trace condition value');
  assert.equal(withRequest.hasGraphEvents, true);
  assert.deepEqual(withRequest.request, request,
    'rebuild must carry the persisted request metadata for read-only display');
  assert.equal(withRequest.request.request_facts.has_tool_history, true);
  /* 无请求时字段保持 null（旧 trace / 空回放不伪造事实）。 */
  assert.equal(withoutRequest.request, null);
  /* 搬运必须是副本：页面侧改请求对象不能改到调用方持有的原始对象。 */
  withRequest.request.request_facts.has_tool_history = false;
  assert.equal(request.request_facts.has_tool_history, true,
    'rebuild leaked the caller request object into the replay');
});

/* ── Task 4 · Agent 请求判断（实验）：图契约与文档投影 ───────────────────
   spec §4.1（文档形状）/ §6.1（布尔端口）/ §8.1（节点库）。现有 noul 数值
   端口与 choice / score 分支必须逐字不变。 */

/* start → q-agent →（yes → target-1.in_1，no → target-1.in_2）：Agent 的
   两条出边都用布尔默认条件（condition=null），不需要用户写 is true。 */
function agentQuestionTree(extra) {
  const tree = minimalTree();
  tree.root.nodes.push(Object.assign({
    id: 'q-agent', type: 'question', question_type: 'agent',
    position: { x: 100, y: 100 },
  }, extra || {}));
  tree.root.edges = tree.root.edges.filter(edge => edge.target !== 'target-1');
  tree.root.edges.push(
    { id: 'e-start-q-agent', source: 'start', source_port: 'out',
      target: 'q-agent', target_port: 'in_1', condition: null },
    { id: 'e-agent-yes', source: 'q-agent', source_port: 'yes',
      target: 'target-1', target_port: 'in_1', condition: null },
    { id: 'e-agent-no', source: 'q-agent', source_port: 'no',
      target: 'target-1', target_port: 'in_2', condition: null }
  );
  return tree;
}

function agentIssueOf(issues, kind) {
  return issues.find(issue => issue.code === 'question_incomplete' &&
    issue.params && issue.params.kind === kind) || null;
}

test('Agent ports are boolean while existing noul ports remain numeric', () => {
  const outs = node => RTGraph.portsOf(node)
    .filter(port => port.dir === 'out')
    .map(port => [port.id, port.type]);
  assert.deepEqual(outs({ id: 'a', type: 'question', question_type: 'agent' }), [
    ['yes', 'boolean'], ['no', 'boolean'],
  ]);
  assert.deepEqual(outs({ id: 'n', type: 'question', question_type: 'noul' }), [
    ['yes', 'number'], ['no', 'number'],
  ]);
  /* 输入槽位与输出端口分开计数：Agent 恰好两个布尔输出端口。 */
  const agent = RTGraph.portsOf({ id: 'a', type: 'question', question_type: 'agent' });
  assert.deepEqual(agent.filter(port => port.dir === 'in').map(port => [port.id, port.type]),
    [['in_1', 'boolean']]);
});

test('agent question nodes satisfy the graph contract with boolean default edges', () => {
  const parsed = RTDocument.parseImport(importText(agentQuestionTree()));
  assert.equal(parsed.ok, true, JSON.stringify(parsed.issues));
  assert.deepEqual(hardIssues(RTGraph.validate(parsed.tree)), []);
  /* 布尔端口上的 condition=null 是合法的默认直通；数值比较条件才是非法。 */
  const numeric = agentQuestionTree();
  numeric.root.edges.find(edge => edge.id === 'e-agent-yes').condition = { op: 'gt', value: 0.6 };
  const rejected = RTDocument.parseImport(importText(numeric));
  assert.equal(rejected.ok, false);
  assert.ok(rejected.issues.some(issue => issue.code === 'boolean_edge_condition_invalid'),
    'an agent port must keep boolean default semantics: ' + JSON.stringify(rejected.issues));
});

test('agent yes/no edges cannot be negated (server-guard parity)', () => {
  const graph = minimalTree().root;
  graph.nodes.push({
    id: 'q-agent', type: 'question', question_type: 'agent', position: { x: 0, y: 0 },
  });
  graph.edges.push(
    { id: 'e-start-agent', source: 'start', source_port: 'out',
      target: 'q-agent', target_port: 'in_1', condition: null },
  );
  const negated = { op: 'is', value: false };
  const agentEdge = (port, condition) => ({
    id: 'e-x', source: 'q-agent', source_port: port,
    target: 'target-1', target_port: 'in_3', condition,
  });
  for (const port of ['yes', 'no']) {
    const reason = RTGraph.conditionInvalidReason(agentEdge(port, negated), graph);
    assert.ok(reason && /Agent/.test(reason), port + ': ' + reason);
    assert.equal(RTGraph.evaluateCondition(agentEdge(port, negated), graph, true).status, 'invalid');
  }
  /* is true / 无条件在 Agent 端口上仍然合法；非 Agent 布尔源的取反不受影响。 */
  assert.equal(RTGraph.conditionInvalidReason(agentEdge('yes', { op: 'is', value: true }), graph), null);
  assert.equal(RTGraph.conditionInvalidReason(agentEdge('no', null), graph), null);
  assert.equal(RTGraph.conditionInvalidReason(
    { id: 'e-x', source: 'start', source_port: 'out',
      target: 'target-1', target_port: 'in_3', condition: negated }, graph), null);
});

test('validate flags negated agent edges with the dedicated issue code', () => {
  const yesTree = agentQuestionTree();
  yesTree.root.edges.find(edge => edge.id === 'e-agent-yes').condition = { op: 'is', value: false };
  const flagged = hardIssues(RTGraph.validate(yesTree.root))
    .filter(issue => issue.code === 'agent_edge_condition_negated');
  assert.equal(flagged.length, 1);
  assert.equal(flagged[0].edge_id, 'e-agent-yes');
  assert.ok(flagged[0].zh && flagged[0].en, 'Issue must stay bilingual');

  const noTree = agentQuestionTree();
  noTree.root.edges.find(edge => edge.id === 'e-agent-no').condition = { op: 'is', value: false };
  assert.ok(hardIssues(RTGraph.validate(noTree.root))
    .some(issue => issue.code === 'agent_edge_condition_negated' && issue.edge_id === 'e-agent-no'),
    'no-port negation must be rejected too');

  /* 对照：start.out（非 Agent 源）的 is false 取反仍然合法。 */
  const startTree = agentQuestionTree();
  startTree.root.edges.find(edge => edge.id === 'e-start-q-agent').condition = { op: 'is', value: false };
  assert.ok(!hardIssues(RTGraph.validate(startTree.root))
    .some(issue => issue.code === 'agent_edge_condition_negated'));

  /* 导入路径同拒：parseImport 的 Issue 数组携带专属码。 */
  const rejected = RTDocument.parseImport(importText(yesTree));
  assert.equal(rejected.ok, false);
  assert.ok(rejected.issues.some(issue => issue.code === 'agent_edge_condition_negated'),
    JSON.stringify(rejected.issues));
});

test('agent questions reject custom instructions, options and criteria', () => {
  const cases = [
    { label: 'instructions', tree: agentQuestionTree({ instructions: '只判断工具调用。' }),
      kind: 'agent_instructions_forbidden' },
    { label: 'blank-instructions', tree: agentQuestionTree({ instructions: '   ' }),
      kind: null },
    { label: 'options', tree: agentQuestionTree({
      options: [{ key: 'a', label: 'A', capability: '简单。' }] }),
      kind: 'agent_fields_forbidden' },
    { label: 'criteria', tree: agentQuestionTree({ criteria: [1, 10] }),
      kind: 'agent_fields_forbidden' },
  ];
  for (const item of cases) {
    const direct = RTGraph.validate(item.tree.root);
    if (item.kind) {
      const found = agentIssueOf(direct, item.kind);
      assert.ok(found, item.label + ' validate missed the Issue: ' + JSON.stringify(codesOf(direct)));
      assert.equal(found.params.kind, item.kind);
      assert.ok(found.zh && found.en, item.label + ' Issue must stay bilingual');
    } else {
      /* 服务端固定指令：空白 instructions 不算自定义，不得报错。 */
      assert.deepEqual(hardIssues(direct), [],
        item.label + ' must be accepted: ' + JSON.stringify(codesOf(direct)));
    }
  }
  /* 干净 Agent 节点没有 question_incomplete：与 Python 的四类语义码一一对齐。 */
  assert.deepEqual(hardIssues(RTGraph.validate(agentQuestionTree().root)), []);
});

test('agent question survives import, export and behavior canonical without instructions', () => {
  const tree = agentQuestionTree();
  const parsed = RTDocument.parseImport(importText(tree));
  assert.equal(parsed.ok, true, JSON.stringify(parsed.issues));
  const node = parsed.tree.root.nodes.find(item => item.id === 'q-agent');
  assert.equal(node.question_type, 'agent');
  /* 导入不补 instructions：文档形状只有 id / type / question_type（+ 通用 title）。 */
  for (const field of ['instructions', 'options', 'criteria']) {
    assert.equal(Object.prototype.hasOwnProperty.call(node, field), false,
      'agent node grew an ' + field + ' key on import');
  }
  /* 导出与行为 canonical 同样不投影这三个字段（服务端固定指令不参与行为哈希）。 */
  const exported = JSON.parse(RTDocument.serialize(parsed.tree));
  const exportedNode = exported.root.nodes.find(item => item.id === 'q-agent');
  for (const field of ['instructions', 'options', 'criteria']) {
    assert.equal(Object.prototype.hasOwnProperty.call(exportedNode, field), false,
      'agent node leaked ' + field + ' into the exported document');
  }
  const canonical = RTDocument.behaviorCanonical(parsed.tree);
  assert.match(canonical, /"question_type":"agent"/);
  assert.doesNotMatch(canonical, /"instructions"/,
    'the agent instruction leaked into the behavior canonical');
  assert.doesNotMatch(canonical, /"options"|"criteria"/,
    'agent options/criteria leaked into the behavior canonical');
  /* 只有坐标变化：行为不变，属于 layout。 */
  const moved = RTSchema.clone(parsed.tree);
  moved.root.nodes.find(item => item.id === 'q-agent').position = { x: 5, y: 6 };
  assert.equal(RTDocument.behaviorCanonical(moved), canonical);
  assert.equal(RTDocument.changeKind(parsed.tree, moved), 'layout');
  /* 往返：重新导入仍是合法的 agent 节点。 */
  const rewritten = RTDocument.parseImport(RTDocument.serialize(parsed.tree));
  assert.equal(rewritten.ok, true, JSON.stringify(rewritten.issues));
  assert.equal(rewritten.tree.root.nodes.find(item => item.id === 'q-agent').question_type,
    'agent');
});

test('agent node name resolves the localized display name', () => {
  const graph = { nodes: [agentQuestionTree().root.nodes.find(item => item.id === 'q-agent')] };
  const node = graph.nodes[0];
  setLang('zh');
  assert.equal(RTCards.nodeName(node, graph), 'Agent 请求判断');
  setLang('en');
  assert.equal(RTCards.nodeName(node, graph), 'Agent request check');
  setLang('zh');
});
