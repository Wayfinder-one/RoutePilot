/* RTRuntime 纯函数契约测试（Task 9 / 规格「画布快照」「画布编辑」；Task 11 刷新语义改 JSON）
 *
 * 运行：node --test scripts/console_runtime_test.mjs
 * 被测模块是浏览器与 Node 共用的原生 ES module：
 *   router/console/routing/runtime.js
 *
 * 覆盖：画布快照的四字段形状；JEV 选择原子替换服务与窗口（深拷贝、不改入参、
 * JSON 里没有密钥）；模型补入同 ID 不覆盖已有快照；目录非法/为空时给出明确错误；
 * 「从全局 JSON 刷新运行配置」只重建 provider/JEV/时段条目、模型条目原样保留；
 * 刷新时条件节点引用的时段必须仍在目录里（否则点名拒绝）；错误文案随界面语言。
 */
import test from 'node:test';
import assert from 'node:assert/strict';

import {
  DEFAULT_WINDOW,
  addRuntimeModel,
  embedRuntimeModel,
  materializeTokenModel,
  publicModel,
  publicProvider,
  refreshRuntime,
  selectJev
} from '../router/console/routing/runtime.js';
import { validateRuntime } from '../router/console/routing/runtime-schema.js';

const SERVICE_A = {
  id: 'jev-a',
  base_url: 'http://a.test',
  model: 'd1-a',
  key_env: '',
  timeout_seconds: 10,
  instructions: '选择',
  state_template: '{request}',
  input_tokens: 1024,
  context_tokens: 4096,
  key_present: true,
  key_source: 'stored'
};
const SERVICE_B = Object.assign({}, SERVICE_A, {
  id: 'jev-b',
  base_url: 'http://b.test',
  model: 'd1-b',
  input_tokens: 2048,
  context_tokens: 8192,
  api_key: 'sk-must-not-leak',
  /* 目录专有字段：v7 图快照的 selectJev 白名单必须把它们丢掉。 */
  token_id: 12
});
const LOCAL = {
  name: 'local', base_url: 'http://json.test/v1', key_env: '',
  reasoning_format: 'openai', key_present: true, key_source: 'env'
};
const BACKUP_PROVIDER = Object.assign({}, LOCAL, {
  name: 'backup-provider',
  base_url: 'http://backup.test/v1'
});
const FAST = { id: 'fast', upstream: 'json-upstream', provider: 'local', profile: { tier: 'small' } };
const BACKUP = {
  id: 'backup', upstream: 'backup-upstream', provider: 'backup-provider', profile: {}
};
const PERIODS = [
  { name: 'peak', days: [0, 1, 2, 3, 4], start: '09:00', end: '18:00' },
  { name: 'night', days: [5, 6], start: '22:00', end: '06:00' }
];
/* JSON 目录：Task 11 起不再有 models 段（模型来源是 token-factory 与画布内嵌）。 */
const CATALOG = {
  providers: [LOCAL, BACKUP_PROVIDER],
  services: [SERVICE_A, SERVICE_B],
  periods: PERIODS
};

/* 画布快照的既有形状（内部树 runtime）：模型/渠道都是非密钥投影。 */
function snapshotRuntime() {
  return selectJev({
    backends: { providers: [publicProvider(LOCAL)], models: [publicModel(FAST)] },
    jev: null,
    jev_window: { input_tokens: 1024, context_tokens: 4096 },
    time_periods: PERIODS.map(period => Object.assign({}, period))
  }, SERVICE_A);
}

/* 空草稿（spec §6.2）：start→target-1 无模型、空 backends、jev 为 null。 */
function blankRuntime() {
  return {
    backends: { providers: [], models: [] },
    jev: null,
    jev_window: { input_tokens: 1024, context_tokens: 4096 },
    time_periods: []
  };
}

/* 条件节点 source=periods 引用的时段必须仍在数据库目录里（服务端 enable 会报
   unknown_period，因此刷新不能静默丢弃）。 */
function periodGraph(names) {
  return {
    nodes: names.map((list, index) => ({
      id: 'cond-' + index, type: 'condition', source: 'periods', periods: list
    })),
    edges: []
  };
}

const PERIOD_GRAPH = periodGraph([['peak']]);

test('JEV selection replaces service and window atomically without mutating the input', () => {
  const runtime = snapshotRuntime();
  const before = JSON.stringify(runtime);
  const next = selectJev(runtime, SERVICE_B);
  assert.equal(next.jev.id, 'jev-b');
  assert.deepEqual(next.jev_window, { input_tokens: 2048, context_tokens: 8192 });
  assert.equal(next.jev.timeout_seconds, SERVICE_B.timeout_seconds);
  assert.equal(JSON.stringify(runtime), before, 'selectJev mutated its input runtime');
  assert.equal(JSON.stringify(next).includes('api_key'), false);
  assert.equal(JSON.stringify(next).includes('sk-must-not-leak'), false);
  assert.equal(next.backends.models[0].id, 'fast');
  /* v7 白名单：目录专有的 ``token_id`` 不进入画布快照，``key_env`` 恒为空串
     （它不再是凭据来源）。 */
  assert.equal('token_id' in next.jev, false,
    'the canvas snapshot picked up the catalog-only token_id');
  assert.equal(next.jev.key_env, '');
  /* 返回值是深拷贝：改返回值不影响入参。 */
  next.backends.models[0].upstream = 'mutated';
  next.jev.base_url = 'http://mutated.test';
  assert.equal(runtime.backends.models[0].upstream, 'json-upstream');
  assert.equal(runtime.jev.base_url, 'http://a.test');
  assert.deepEqual(validateRuntime(next), []);
});

test('deselecting JEV keeps a valid window and never mutates the input', () => {
  const runtime = snapshotRuntime();
  const before = JSON.stringify(runtime);
  const next = selectJev(runtime, null);
  assert.equal(next.jev, null);
  /* 窗口策略（见 runtime.js 文件头）：取消选择只清 jev，保留窗口对象。 */
  assert.deepEqual(next.jev_window, { input_tokens: 1024, context_tokens: 4096 });
  assert.equal(JSON.stringify(runtime), before, 'selectJev(null) mutated its input runtime');
  assert.deepEqual(validateRuntime(next), []);
});

test('model selection embeds new entries without overwriting an existing snapshot', () => {
  const runtime = snapshotRuntime();
  const before = JSON.stringify(runtime);
  let next = addRuntimeModel(runtime,
    Object.assign({}, FAST, { upstream: 'changed', profile: { tier: 'large' } }),
    Object.assign({}, LOCAL, { base_url: 'http://changed.test/v1' }));
  /* 同 ID 的模型/provider 已在快照里：普通 target 编辑绝不静默覆盖（JSON 漂移只做检查提示）。 */
  assert.equal(next.backends.models.length, 1);
  assert.equal(next.backends.models[0].upstream, 'json-upstream');
  assert.deepEqual(next.backends.models[0].profile, { tier: 'small' });
  assert.equal(next.backends.providers[0].base_url, 'http://json.test/v1');
  assert.equal(JSON.stringify(runtime), before, 'addRuntimeModel mutated its input runtime');

  next = addRuntimeModel(next, BACKUP, BACKUP_PROVIDER);
  assert.deepEqual(next.backends.models.map(model => model.id), ['fast', 'backup']);
  assert.equal(next.backends.models[1].upstream, 'backup-upstream');
  assert.deepEqual(next.backends.providers.map(provider => provider.name),
    ['local', 'backup-provider']);
  assert.deepEqual(validateRuntime(next), []);
  /* 返回值是深拷贝：改返回值不影响入参。 */
  next.backends.models[1].upstream = 'mutated';
  assert.equal(runtime.backends.models.length, 1);
});

test('projections copy only the non-secret projection fields', () => {
  assert.deepEqual(publicModel(Object.assign({}, FAST, {
    key_present: true, key_source: 'stored', api_key: 'sk-must-not-leak', created_at: 'x'
  })), { id: 'fast', upstream: 'json-upstream', provider: 'local', profile: { tier: 'small' } });
  assert.deepEqual(publicProvider(Object.assign({}, LOCAL, {
    api_key: 'sk-must-not-leak', created_at: 'x'
  })), { name: 'local', base_url: 'http://json.test/v1', key_env: '', reasoning_format: 'openai' });
  /* profile 是自由 JSON 元数据：投影仍是深拷贝。 */
  const model = publicModel(FAST);
  model.profile.tier = 'mutated';
  assert.equal(FAST.profile.tier, 'small');
});

/* Task 11：全局 JSON 没有模型目录——刷新只重建 provider/JEV/时段条目，
   模型条目原样保留（来源是 token-factory 与画布内嵌，无可比对源）。 */
test('refreshRuntime rebuilds provider/JEV/period entries and preserves models verbatim', () => {
  const runtime = snapshotRuntime();
  const before = JSON.stringify(runtime);
  const updated = {
    providers: [Object.assign({}, LOCAL, { base_url: 'http://fresh.test/v1' }), BACKUP_PROVIDER],
    services: [SERVICE_A, Object.assign({}, SERVICE_B, { input_tokens: 3072, context_tokens: 8192 })],
    periods: PERIODS
  };

  const refreshed = refreshRuntime(runtime, updated, PERIOD_GRAPH);
  assert.equal(refreshed.backends.providers[0].base_url, 'http://fresh.test/v1');
  assert.deepEqual(refreshed.backends.models, runtime.backends.models,
    'refresh must keep the model entries untouched (JSON catalog has no models)');
  assert.equal(refreshed.backends.models[0].upstream, 'json-upstream');
  assert.deepEqual(refreshed.jev, runtime.jev);
  assert.deepEqual(refreshed.time_periods, PERIODS);
  assert.equal(JSON.stringify(runtime), before, 'a refresh mutated its input runtime');
  assert.deepEqual(validateRuntime(refreshed), []);

  /* 目录里没有任何 models 段：模型仍原样保留，不报「缺少画布声明的模型」。 */
  assert.doesNotThrow(() => refreshRuntime(runtime, CATALOG, PERIOD_GRAPH));

  /* 切换后的 JEV 同样从目录刷新，服务与窗口保持同源。 */
  const switched = selectJev(runtime, SERVICE_B);
  const refreshedJev = refreshRuntime(switched, updated, PERIOD_GRAPH);
  assert.equal(refreshedJev.jev.id, 'jev-b');
  assert.deepEqual(refreshedJev.jev_window, { input_tokens: 3072, context_tokens: 8192 });
  assert.deepEqual(refreshedJev.backends.models, runtime.backends.models);
});

test('refreshRuntime keeps a blank draft blank and adopts the JSON period catalog', () => {
  const blank = blankRuntime();
  const next = refreshRuntime(blank, CATALOG, { nodes: [] });
  assert.deepEqual(next.backends, { providers: [], models: [] },
    'a blank draft declares no provider/model entries to rebuild');
  assert.equal(next.jev, null);
  assert.deepEqual(next.time_periods, PERIODS);
  assert.deepEqual(validateRuntime(next), []);
  assert.deepEqual(blank.time_periods, [], 'a refresh mutated the blank draft');
});

test('refreshRuntime still names missing providers, JEV services and periods', () => {
  const runtime = snapshotRuntime();

  /* 画布声明的模型引用 provider：目录缺该 provider → 点名拒绝（语义不变）。 */
  const noProvider = { providers: [], services: [SERVICE_A], periods: PERIODS };
  assert.throws(() => refreshRuntime(runtime, noProvider, PERIOD_GRAPH),
    /provider local/);

  /* 画布声明的 JEV 服务不在目录里 → 点名拒绝。 */
  const missingJev = { providers: [LOCAL], services: [SERVICE_B], periods: PERIODS };
  assert.throws(() => refreshRuntime(runtime, missingJev, PERIOD_GRAPH),
    /缺少画布声明的服务.*jev-a/);
});

test('refreshRuntime refuses to drop a period still referenced by a condition node', () => {
  const runtime = snapshotRuntime();
  const before = JSON.stringify(runtime);
  /* 目录不再有 peak：点名拒绝（只刷成 [] 会在服务端 enable 时变成 unknown_period）。 */
  const withoutPeak = { providers: [LOCAL], services: [SERVICE_A], periods: [PERIODS[1]] };
  assert.throws(() => refreshRuntime(runtime, withoutPeak, PERIOD_GRAPH),
    /时段目录缺少画布条件引用的时段：peak/);
  assert.equal(JSON.stringify(runtime), before, 'a refused refresh mutated its input runtime');

  /* 目录缺少未被条件引用的时段不算错误：time_periods 仍按目录全量重建。 */
  const withoutNight = { providers: [LOCAL], services: [SERVICE_A], periods: [PERIODS[0]] };
  const refreshed = refreshRuntime(runtime, withoutNight, PERIOD_GRAPH);
  assert.deepEqual(refreshed.time_periods.map(period => period.name), ['peak']);
  assert.deepEqual(validateRuntime(refreshed), []);

  /* 多个缺失时段全部点名：去重并保持条件节点出现顺序。 */
  const graphBoth = periodGraph([['peak', 'night', 'peak']]);
  const emptyPeriods = { providers: [LOCAL], services: [SERVICE_A], periods: [] };
  assert.throws(() => refreshRuntime(runtime, emptyPeriods, graphBoth),
    /时段目录缺少画布条件引用的时段：peak, night/);

  /* 没有条件节点（或没有 graph）时刷新不引入时段错误：契约要求显式 graph 才能
     证明引用，调用方（检查器刷新按钮）总是传入当前画布 root。 */
  assert.doesNotThrow(() => refreshRuntime(runtime, emptyPeriods, { nodes: [] }));
});


/* token-factory 模型 → 画布快照：materializeTokenModel 的最小内联物化契约。
   模型 id 即 upstream，profile 恒为空（不再有模型元数据）；provider 只取目录里
   指向 token-factory 的非密钥字段，缺目录时退化为空串/openai 默认，不抛异常。 */
test('materializeTokenModel projects a token option into a non-secret model/provider pair', () => {
  const option = { id: 'qwen3.8-27b', provider: 'local' };
  const materialized = materializeTokenModel(option, [LOCAL, BACKUP_PROVIDER]);
  assert.deepEqual(materialized.model, {
    id: 'qwen3.8-27b', upstream: 'qwen3.8-27b', provider: 'local', profile: {}
  }, 'token model projection must use the upstream id and an empty profile');
  assert.deepEqual(materialized.provider, {
    name: 'local', base_url: 'http://json.test/v1', key_env: '', reasoning_format: 'openai'
  }, 'token provider projection must only carry the non-secret catalog fields');

  /* 目录里找不到渠道：provider 字段退化为空串/默认协议，由调用方决定是否阻断。 */
  const bare = materializeTokenModel(option, []);
  assert.equal(bare.provider.name, 'local');
  assert.equal(bare.provider.base_url, '');
  assert.equal(bare.provider.key_env, '');
  assert.equal(bare.provider.reasoning_format, 'openai');
  assert.deepEqual(bare.model.profile, {});

  /* 选项没有 provider 名：模型仍以 id 为 upstream，provider 为空串。 */
  const noProvider = materializeTokenModel({ id: 'm1' }, [LOCAL]);
  assert.equal(noProvider.model.upstream, 'm1');
  assert.equal(noProvider.model.provider, '');

  /* 缺 providers 参数不抛异常；返回值永不含密钥/权重字段。 */
  assert.doesNotThrow(() => materializeTokenModel({ id: 'm2', provider: 'x' }, undefined));
  assert.equal(
    /"api_key"|"key_present"|"key_source"|"weight"/.test(JSON.stringify(materialized)), false,
    'the token materialization leaked a secret or weight field');
});

/* 画布动态模型：token-factory 模型选项 → 画布快照的物化入口。
   只补非密钥字段；同 ID 快照不被目录覆盖；未知模型返回深拷贝不变。 */
test('embedRuntimeModel materializes token model options without touching the snapshot', () => {
  const runtime = snapshotRuntime();
  const before = JSON.stringify(runtime);
  const catalog = {
    providers: [LOCAL, BACKUP_PROVIDER],
    modelOptions: [
      { id: 'live-new', provider: 'local' },
      { id: 'fast', provider: 'local' }
    ]
  };

  const next = embedRuntimeModel(runtime, 'live-new', catalog);
  assert.equal(JSON.stringify(runtime), before, 'embedRuntimeModel mutated its input runtime');
  const added = next.backends.models.find(model => model.id === 'live-new');
  assert.deepEqual(added, {
    id: 'live-new', upstream: 'live-new', provider: 'local', profile: {}
  }, 'the token option was not materialized into the non-secret model projection');
  assert.equal('weight' in added, false, 'the embedded token model carries a weight field');
  assert.equal('api_key' in next.backends.providers[0], false,
    'the embedded provider projection leaked an api_key field');
  assert.equal(next.backends.providers.filter(provider => provider.name === 'local').length, 1,
    'embedding a model duplicated an existing provider');

  /* 同 ID 快照不被目录覆盖（JSON/上游漂移只作为检查提示）。 */
  const sameId = embedRuntimeModel(runtime, 'fast', catalog);
  assert.deepEqual(sameId.backends.models.find(model => model.id === 'fast'), publicModel(FAST),
    'a token option overwrote an existing same-id snapshot entry');
  assert.deepEqual(sameId.time_periods, runtime.time_periods);

  /* 未知模型：深拷贝原快照，不抛异常也不写一半。 */
  const unknown = embedRuntimeModel(runtime, 'missing-model', catalog);
  assert.notEqual(unknown, runtime, 'embedRuntimeModel returned the same object reference');
  assert.deepEqual(unknown, runtime, 'an unknown model changed the runtime snapshot');
  assert.equal(/"weight"\s*:/.test(JSON.stringify(unknown)), false,
    'the canvas runtime snapshot contains a weight field');
});

test('runtime catalog errors are localized through the shared dictionary', async () => {
  const { setLang } = await import('../router/console/i18n.js');
  setLang('en');
  try {
    const runtime = snapshotRuntime();
    assert.throws(() => refreshRuntime(runtime,
      { providers: [LOCAL], services: [SERVICE_A], periods: [] },
      PERIOD_GRAPH),
      /time-period catalog is missing periods referenced by canvas conditions: peak/i);
    assert.throws(() => refreshRuntime(runtime,
      { providers: [], services: [SERVICE_A], periods: PERIODS },
      PERIOD_GRAPH),
      /references provider local, which is not in the catalog/i);
    assert.throws(() => refreshRuntime(runtime,
      { providers: [LOCAL], services: [SERVICE_B], periods: PERIODS },
      PERIOD_GRAPH),
      /global JSON catalog is missing the canvas-declared service: jev-a/i);
  } finally {
    setLang('zh');
  }
  /* 默认中文界面保留既有文案（调用方/提示依赖）。 */
  assert.throws(() => refreshRuntime(snapshotRuntime(),
    { providers: [], services: [SERVICE_A], periods: PERIODS },
    PERIOD_GRAPH),
    /provider local 不在目录中/);
});

test('DEFAULT_WINDOW stays the blank-draft window and validates', () => {
  assert.deepEqual(DEFAULT_WINDOW, { input_tokens: 1024, context_tokens: 4096 });
  const blank = blankRuntime();
  blank.jev_window = DEFAULT_WINDOW;
  assert.deepEqual(validateRuntime(blank), []);
});
