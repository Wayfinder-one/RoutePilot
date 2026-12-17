/* RoutePilot console · 主 KEY 模型来源契约（Node 侧纯函数测试）
   ------------------------------------------------------------------
   覆盖两组模块：
     · `router/console/token-factory.js` 的 v6 数据编排：
       - 单 root 模型来源（一个画布只绑一个主 KEY，不再做多令牌并集）；
       - `tokens[].auto === false` 阻断应用；
       - 拉取失败时整体回退（不把部分并集当来源）；
       - 主 KEY 变更的原子清空（一个撤销项）。
     · `router/console/routing/model-catalog.js` 的纯函数目录：
       - token-factory 目录 → 检查器模型选项；
       - 同 ID 时把画布快照的 profile/reasoning 合并进 token 选项；
       - 画布内嵌但不在主 KEY 可用列表里的模型（权限漂移）；
       - 无 provider 时物化选项失败关闭。
   页面装配（弹层/DOM）由 Playwright QA 覆盖，不在这里重复。
   ------------------------------------------------------------------ */
import test from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';

import {
  driftedModels,
  inspectorModels,
  selectableModels,
  tokenCatalogOptions,
  tokenFactoryProvider,
  tokenModelOptions,
} from '../router/console/routing/model-catalog.js';
import {
  applyRootToken,
  countClearedModels,
  rootModelSource,
  rootPickerMode,
  unionTokenModels,
} from '../router/console/token-factory.js';
import { t } from '../router/console/i18n.js';

test('tokenFactoryProvider matches the provider by base url with or without /v1', () => {
  const providers = [
    { name: 'local', base_url: 'http://127.0.0.1:8000/v1' },
    { name: 'gateway', base_url: 'http://sandlake-token-factory.sandlake.svc.cluster.local:8881/v1' },
  ];
  const match = tokenFactoryProvider(
    providers,
    'http://sandlake-token-factory.sandlake.svc.cluster.local:8881');
  assert.equal(match && match.name, 'gateway');
  assert.equal(tokenFactoryProvider(providers, 'http://sandlake-token-factory.sandlake.svc.cluster.local:8881/'),
    match, 'trailing slash must not change the match');
  assert.equal(
    tokenFactoryProvider([{ name: 'x', base_url: 'http://other/v1' }], 'http://tf:8881'),
    null);
  assert.equal(tokenFactoryProvider(providers, ''), null);
});

test('tokenFactoryProvider rejects an ambiguous match instead of picking one', () => {
  const providers = [
    { name: 'a', base_url: 'http://tf:8881/v1' },
    { name: 'b', base_url: 'http://tf:8881' },
  ];
  assert.throws(() => tokenFactoryProvider(providers, 'http://tf:8881'),
    /token_factory_provider_ambiguous/);
});

/* v6：模型下拉只有一个来源 —— 画布绑定的那个主 KEY 的 /v1/models。
   响应里的 `models[].tokens` 退化成来源标记（恒为 [root]），解析复用
   unionTokenModels；跨主 KEY 并集不再存在。 */
test('a single-root payload is the only model source (no union across keys)', () => {
  const payload = {
    models: [
      { id: 'qwen3.8-27b', name: 'qwen3.8-27b', tokens: [2] },
      { id: 'deepseek-v4.1-flash', name: 'deepseek-v4.1-flash', tokens: [2] },
    ],
    tokens: [{ id: 2, ok: true, auto: true }],
    failures: [],
  };
  const source = rootModelSource(payload);
  assert.equal(source.ok, true);
  assert.deepEqual(source.models.map(item => item.id),
    ['deepseek-v4.1-flash', 'qwen3.8-27b'], 'model ids are sorted for a stable dropdown');
  source.models.forEach(item => assert.deepEqual(item.tokens, [2],
    'every model is attributed to the single bound main KEY'));
  assert.deepEqual(unionTokenModels(payload), source.models,
    'the single-root response still parses through unionTokenModels');
  assert.deepEqual(unionTokenModels({ models: [{ id: 'qwen', tokens: [2] }, { id: 'qwen', tokens: [2] }] })[0].tokens,
    [2], 'duplicate rows are merged instead of duplicated');
  assert.deepEqual(unionTokenModels(null), []);
  assert.deepEqual(unionTokenModels({ models: [{ tokens: [2] }] }), [],
    'entries without an id are ignored');
});

test('rootModelSource blocks a main KEY without auto permission', () => {
  const source = rootModelSource({
    models: [{ id: 'qwen3.8-27b', tokens: [2] }],
    tokens: [{ id: 2, ok: true, auto: false }],
    failures: [],
  });
  assert.equal(source.ok, false);
  assert.equal(source.reason, 'no_auto');
  assert.equal(source.tokenId, 2);
  assert.deepEqual(source.models, [], 'a blocked main KEY never contributes model options');
});

/* spec §8.1 降级边界：未配置 token-factory 时仍然允许手工输入主 KEY ID，
   但没有目录就无法识别子 KEY / 孤儿子 KEY，也无法做 auto 与模型校验，所以
   装配层必须走「仅绑定 + 显示跳过校验 banner」的路径。 */
test('rootPickerMode degrades to manual input when token-factory is unconfigured', () => {
  const degraded = rootPickerMode({ tokenFactoryConfigured: false });
  assert.equal(degraded.degraded, true);
  assert.equal(degraded.error, '');
  /* 跳过校验的提示文案存在且不是未翻译的 key。 */
  assert.equal(t('cv.root.skipBanner') !== 'cv.root.skipBanner', true);

  const normal = rootPickerMode({ tokenFactoryConfigured: true });
  assert.deepEqual(normal, { degraded: false, error: '' });
  assert.equal(rootPickerMode(null).degraded, false);

  /* 已配置但目录不可用：不能静默绑定未校验的 root（fail closed）。 */
  const blocked = rootPickerMode({
    tokenFactoryConfigured: true, tokenFactoryError: 'token-factory 502',
  });
  assert.equal(blocked.degraded, false);
  assert.equal(blocked.error, 'token-factory 502');
});

/* 拉取失败必须整体回退到画布内嵌模型（§8.3）：部分成功的并集会让用户
   在「模型下拉里有的模型其实不可用」的歧义里编辑，所以不采用。 */
test('rootModelSource reports failures and unavailable roots without a partial union', () => {
  const failed = rootModelSource({
    models: [{ id: 'qwen3.8-27b', tokens: [2] }],
    tokens: [{ id: 2, ok: false, auto: false }],
    failures: [{ token_id: 2, code: 'token_models_failed', message: 'models HTTP 502' }],
  });
  assert.equal(failed.ok, false);
  assert.equal(failed.reason, 'failures');
  assert.deepEqual(failed.models, []);
  assert.equal(failed.failures[0].code, 'token_models_failed');

  assert.equal(rootModelSource({ models: [], tokens: [], failures: [] }).reason, 'unavailable');
  assert.equal(rootModelSource(null).ok, false);
  assert.deepEqual(rootModelSource(null).models, []);
});

test('driftedModels lists embedded models outside the main KEY list', () => {
  const tree = {
    root: {
      nodes: [
        { id: 't1', type: 'target', models: [{ model: 'legacy-model' }, { model: 'qwen3.8-27b' }] },
        /* 逻辑名 gm-14b-chat 的上游是 qwen3.8-27b：权限看上游，不算漂移。 */
        { id: 't2', type: 'target', models: [{ model: 'gm-14b-chat' }] },
        { id: 'q', type: 'question' },
      ],
    },
    runtime: {
      /* JEV 是独立服务，jev.model 不参与主 KEY 的模型校验（spec §7.2）。 */
      jev: { model: 'd1-2b' },
      backends: { models: [
        { id: 'legacy-model', upstream: 'legacy-model' },
        { id: 'qwen3.8-27b', upstream: 'qwen3.8-27b' },
        { id: 'gm-14b-chat', upstream: 'qwen3.8-27b' },
        { id: 'd1-2b' },
      ] },
    },
  };
  const available = [{ id: 'qwen3.8-27b' }, { id: 'deepseek-v4.1-flash' }];
  assert.deepEqual(driftedModels(tree, available), ['legacy-model'],
    'only ids whose upstream is missing from the main KEY list are drift');
  assert.deepEqual(driftedModels(tree, available.map(item => item.id)), ['legacy-model'],
    'a plain id list is accepted as the available set');
  assert.deepEqual(driftedModels(tree, []), [],
    'without a fetched model list there is no comparison baseline (no drift banner)');
  assert.deepEqual(driftedModels(null, available), []);
});

/* ── model-catalog：token 目录 × 画布快照 ─────────────────────────
   检查器模型下拉有两个来源：绑定主 KEY 的 token-factory 目录（token）与画布
   内嵌运行快照（snapshot）。同 ID 时快照提供 profile/reasoning 元数据，token
   目录只负责「模型存在」；快照独有且不在主 KEY 列表里的模型标记权限漂移。 */

function catalogFixture() {
  return {
    providers: [
      { name: 'gateway', base_url: 'http://tf.svc:8881/v1', reasoning_format: 'openai' },
      { name: 'local', base_url: 'http://upstream.test/v1', reasoning_format: 'openai' },
    ],
    tokenFactoryBaseUrl: 'http://tf.svc:8881',
    tokenUnion: [
      { id: 'qwen3.8-27b', name: 'qwen3.8-27b', tokens: [2] },
      { id: 'deepseek-v4.1-flash', name: 'deepseek-v4.1-flash', tokens: [2] },
    ],
  };
}

function runtimeFixture() {
  return {
    backends: {
      providers: [
        { name: 'local', base_url: 'http://upstream.test/v1', reasoning_format: 'openai' },
      ],
      models: [
        {
          id: 'qwen3.8-27b', upstream: 'qwen3.8-27b', provider: 'local',
          profile: {
            capability: 'chat',
            reasoning: { efforts: { low: 'low', high: 'high' }, default: 'high' },
          },
        },
        { id: 'legacy-model', upstream: 'legacy-model', provider: 'local', profile: {} },
        /* 逻辑名 → 允许的上游：权限看 upstream，不是画布里的逻辑 id。 */
        { id: 'gm-14b-chat', upstream: 'qwen3.8-27b', provider: 'local', profile: {} },
      ],
    },
    time_periods: [],
    jev: null,
    jev_window: {},
  };
}

test('tokenModelOptions projects token models into inspector options without mutating the catalog', () => {
  const catalog = catalogFixture();
  const before = JSON.stringify(catalog);
  const options = tokenModelOptions(catalog);
  assert.deepEqual(options.map(option => option.id),
    ['qwen3.8-27b', 'deepseek-v4.1-flash'],
    'the token catalog order is the dropdown order');
  options.forEach(option => {
    assert.equal(option.source, 'token');
    assert.equal(option.provider, 'gateway',
      'token models point at the provider whose base_url is token-factory');
    assert.deepEqual(option.profile, {});
    assert.equal(option.reasoning.declared, false,
      'token-factory carries no reasoning metadata');
  });
  assert.equal(JSON.stringify(catalog), before,
    'the pure catalog builder mutated its input');
});

test('inspectorModels merges snapshot profile/reasoning into the same-ID token option', () => {
  const runtime = runtimeFixture();
  const catalog = catalogFixture();
  const runtimeBefore = JSON.stringify(runtime);
  const catalogBefore = JSON.stringify(catalog);
  const models = inspectorModels(runtime, catalog);

  const merged = models.find(model => model.id === 'qwen3.8-27b');
  assert.equal(merged.source, 'token');
  assert.equal(merged.outOfList, false);
  assert.equal(merged.provider, 'local',
    'the canvas snapshot provider must win over the token-factory projection');
  assert.equal(merged.profile.capability, 'chat',
    'the snapshot profile was dropped by the same-ID merge');
  assert.equal(merged.reasoning.declared, true);
  assert.deepEqual(merged.reasoning.efforts,
    [{ id: 'low', wire: 'low' }, { id: 'high', wire: 'high' }]);
  assert.equal(merged.reasoning.default, 'high');

  const tokenOnly = models.find(model => model.id === 'deepseek-v4.1-flash');
  assert.equal(tokenOnly.source, 'token');
  assert.equal(tokenOnly.provider, 'gateway');
  assert.equal(tokenOnly.reasoning.declared, false);

  const snapshotOnly = models.find(model => model.id === 'legacy-model');
  assert.equal(snapshotOnly.source, 'snapshot');
  assert.equal(snapshotOnly.outOfList, true,
    'a snapshot-only model outside the main KEY list is permission drift');

  const logical = models.find(model => model.id === 'gm-14b-chat');
  assert.equal(logical.source, 'snapshot');
  assert.equal(logical.outOfList, false,
    'a logical canvas id whose upstream is allowed is not drift');

  assert.equal(JSON.stringify(runtime), runtimeBefore,
    'inspectorModels mutated the runtime snapshot');
  assert.equal(JSON.stringify(catalog), catalogBefore,
    'inspectorModels mutated the token catalog');
});

test('selectableModels keeps token models plus only the current snapshot value', () => {
  const runtime = runtimeFixture();
  const catalog = catalogFixture();
  const withCurrent = selectableModels(runtime, catalog, 'legacy-model');
  assert.deepEqual(withCurrent.map(model => model.id),
    ['qwen3.8-27b', 'deepseek-v4.1-flash', 'legacy-model']);
  assert.equal(withCurrent.find(model => model.id === 'legacy-model').currentOnly, true);
  assert.equal(withCurrent.find(model => model.id === 'legacy-model').outOfList, true);
  assert.equal(withCurrent.some(model => model.id === 'gm-14b-chat'), false,
    'an unselected snapshot model must not leak into the dropdown');

  assert.deepEqual(selectableModels(runtime, catalog, 'qwen3.8-27b').map(model => model.id),
    ['qwen3.8-27b', 'deepseek-v4.1-flash']);
  assert.deepEqual(selectableModels(runtime, catalog, '').map(model => model.id),
    ['qwen3.8-27b', 'deepseek-v4.1-flash']);

  const noCatalog = selectableModels(runtime, {
    providers: [], tokenFactoryBaseUrl: '', tokenUnion: [],
  }, 'legacy-model');
  assert.deepEqual(noCatalog.map(model => model.id), ['legacy-model']);
  assert.equal(noCatalog[0].currentOnly, true);

  const before = JSON.stringify({ runtime, catalog });
  selectableModels(runtime, catalog, 'legacy-model');
  assert.equal(JSON.stringify({ runtime, catalog }), before,
    'selectableModels mutated its inputs');
});

test('inspectorModels checks the snapshot upstream even when the logical id is in the KEY list', () => {
  const runtime = {
    backends: {
      providers: [{ name: 'local', base_url: 'http://upstream.test/v1', reasoning_format: 'openai' }],
      models: [{ id: 'logical', upstream: 'physical', provider: 'local', profile: {} }],
    },
    time_periods: [],
    jev: null,
    jev_window: {},
  };
  const catalog = catalogFixture();
  /* 同 ID 合并分支：KEY 允许 logical，但画布真正发出的是 physical。 */
  catalog.tokenUnion = [{ id: 'logical', name: 'logical', tokens: [2] }];
  const merged = inspectorModels(runtime, catalog).find(model => model.id === 'logical');
  assert.equal(merged.source, 'token');
  assert.equal(merged.outOfList, true,
    'the snapshot upstream, not the logical id, decides permission drift');

  /* KEY 允许 physical：逻辑 id 只以画布快照出现，但上游可执行，不算漂移。 */
  catalog.tokenUnion = [{ id: 'physical', name: 'physical', tokens: [2] }];
  const snapshot = inspectorModels(runtime, catalog).find(model => model.id === 'logical');
  assert.equal(snapshot.source, 'snapshot');
  assert.equal(snapshot.outOfList, false);
});

test('inspectorModels falls back to the plain canvas snapshot when the main KEY list is empty', () => {
  const models = inspectorModels(runtimeFixture(), {
    providers: [], tokenFactoryBaseUrl: '', tokenUnion: [],
  });
  assert.deepEqual(models.map(model => model.id),
    ['qwen3.8-27b', 'legacy-model', 'gm-14b-chat']);
  models.forEach(model => assert.equal(model.source, undefined,
    'without a token source every option stays in the flat snapshot group'));
});

test('tokenCatalogOptions materializes {id, provider} and fails closed without a provider', () => {
  const catalog = catalogFixture();
  assert.deepEqual(tokenCatalogOptions(catalog), [
    { id: 'qwen3.8-27b', provider: 'gateway' },
    { id: 'deepseek-v4.1-flash', provider: 'gateway' },
  ]);
  assert.deepEqual(tokenCatalogOptions({ ...catalog, providers: [] }), [],
    'no provider must return an empty list, never a model with an empty provider');
  assert.deepEqual(tokenCatalogOptions({
    ...catalog,
    providers: [
      { name: 'a', base_url: 'http://tf.svc:8881' },
      { name: 'b', base_url: 'http://tf.svc:8881/v1' },
    ],
  }), [], 'an ambiguous provider resolution fails closed');
});

test('model-catalog owns the moved pure functions without API/DOM access', () => {
  const read = name => fs.readFileSync(
    new URL('../router/console/' + name, import.meta.url), 'utf8');
  const catalog = read('routing/model-catalog.js');
  assert.doesNotMatch(catalog, /from\s+['"]\.\.\/api\.js['"]/,
    'model-catalog.js must not import the admin API client');
  assert.doesNotMatch(catalog, /\bwindow\s*(?:\.|\[)/,
    'model-catalog.js must not read window');
  assert.doesNotMatch(catalog, /\bdocument\s*\./, 'model-catalog.js must not touch the DOM');
  assert.doesNotMatch(catalog, /\bdeps\s*[.&|)]/, 'model-catalog.js must not take an app/deps bag');

  const tokenFactory = read('token-factory.js');
  assert.doesNotMatch(tokenFactory, /export function driftedModels/,
    'driftedModels still has a second implementation in token-factory.js');
  assert.doesNotMatch(tokenFactory, /export function tokenFactoryProvider/,
    'tokenFactoryProvider still has a second implementation in token-factory.js');

  const app = read('routing/app.js');
  assert.match(app, /from\s+['"]\.\/model-catalog\.js['"]/,
    'app.js does not consume the pure model catalog');
  for (const name of ['tokenModelOptions', 'inspectorModels', 'tokenCatalogOptions',
    'runtimeModelOption', 'driftedModels']) {
    assert.doesNotMatch(app, new RegExp('function\\s+' + name + '\\s*\\('),
      'app.js still owns the moved model-catalog function ' + name);
  }
});

test('applyRootToken sets the binding and clears all model slots atomically', () => {
  const tree = {
    root_token_id: 0,
    root: {
      nodes: [
        { id: 't1', type: 'target', models: [{ model: 'deepseek-v4.1-flash' }] },
        { id: 't2', type: 'target', models: [{ model: 'qwen3.8-27b' }] },
        { id: 'q', type: 'question' },
      ],
      error_fallback: 't1',
    },
    runtime: { backends: { models: [{ id: 'deepseek-v4.1-flash' }, { id: 'qwen3.8-27b' }] } },
  };
  applyRootToken(tree, 2);
  assert.equal(tree.root_token_id, 2);
  tree.root.nodes.filter(node => node.type === 'target')
    .forEach(node => assert.deepEqual(node.models, []));
  assert.deepEqual(tree.runtime.backends.models, []);
  /* 兜底是「哪个 target 兜底」：清成 null 会立刻制造 fallback_missing 硬错误。 */
  assert.equal(tree.root.error_fallback, 't1');
  /* 模板节点不受影响。 */
  assert.equal(tree.root.nodes[2].id, 'q');
  /* 未绑定 / 空树是合法输入（取消绑定走同一个入口）。 */
  applyRootToken(tree, 0);
  assert.equal(tree.root_token_id, 0);
  applyRootToken(null, 2);
});

test('countClearedModels reports the exact confirmation numbers', () => {
  const tree = {
    root: { nodes: [
      { id: 't1', type: 'target', models: [{ model: 'a' }, { model: 'b' }] },
      { id: 't2', type: 'target', models: [{ model: 'c' }, {}] },
      { id: 'q', type: 'question' },
    ] },
    runtime: { backends: { models: [{ id: 'a' }, { id: 'b' }, { id: 'c' }] } },
  };
  assert.deepEqual(countClearedModels(tree), { targets: 3, runtime: 3 });
  assert.deepEqual(countClearedModels(null), { targets: 0, runtime: 0 });
});

/* ── endpoint 参数：SystemOne 与 OpenAI 的模型集合互不污染 ───────────── */

test('fetchTokenModels always sends the endpoint and defaults to openai', async () => {
  const { fetchTokenModels } = await import('../router/console/token-factory.js');
  const calls = [];
  /* api.js 的 adminUrl 需要 window.location；这里给最小桩，浏览器路径由 QA 覆盖。 */
  const previousWindow = globalThis.window;
  const previousFetch = globalThis.fetch;
  globalThis.window = { location: { href: 'http://127.0.0.1:8000/console/jev.html' } };
  globalThis.fetch = async url => {
    calls.push(String(url));
    return {
      ok: true,
      text: async () => JSON.stringify({ models: [], tokens: [], failures: [] }),
    };
  };
  try {
    await fetchTokenModels([5, 2, 5]);
    await fetchTokenModels([3], 'systemone');
    await fetchTokenModels([3], 'openai', { refresh: true });
  } finally {
    globalThis.fetch = previousFetch;
    if (previousWindow === undefined) delete globalThis.window;
    else globalThis.window = previousWindow;
  }
  assert.equal(calls.length, 3);
  assert.match(calls[0], /token_ids=2%2C5/, 'token ids are not deduped/sorted: ' + calls[0]);
  assert.match(calls[0], /endpoint=openai/, 'the openai endpoint is not explicit: ' + calls[0]);
  assert.match(calls[1], /token_ids=3/, calls[1]);
  assert.match(calls[1], /endpoint=systemone/, 'the systemone endpoint was not sent: ' + calls[1]);
  assert.match(calls[2], /refresh=1/, 'a forced read did not send refresh=1: ' + calls[2]);
});

/* ── 源码守卫：退役的渠道模型失败占位与特性探测不得回流 ───────────── */

function consoleSource(name) {
  return fs.readFileSync(new URL('../router/console/' + name, import.meta.url), 'utf8');
}

test('the console keeps only model sources with a producer and no dead failure banner', () => {
  const app = consoleSource('routing/app.js');
  const inspector = consoleSource('routing/inspector.js');
  const extra = consoleSource('routing/i18n-extra.js');

  /* 渠道模型失败提示没有任何生产者：字段、读点与依赖注入都必须消失。 */
  for (const [name, source] of [['routing/app.js', app], ['routing/inspector.js', inspector]]) {
    assert.doesNotMatch(source, /modelFailures|getModelFailures|modelFailureHTML/,
      name + ' still reads or exposes the retired channel model-failure placeholder');
  }
  /* 只被上述死分支引用的文案不得留在页面字典里。 */
  for (const key of ['cv.modelNotice.fail', 'cv.modelNotice.title',
    'cv.modelSource.upstream', 'cv.modelSource.registered']) {
    assert.equal(extra.split("'" + key + "'").length - 1, 0,
      'retired channel model-failure copy is still registered: ' + key);
  }

  /* 保留有生产者的两组来源与兜底：token / snapshot 分组 + 无来源模型的平铺选项。 */
  assert.match(inspector, /const order = \['token', 'snapshot'\]/,
    'the inspector dropped a model source group that still has a producer');
  assert.match(inspector, /const rest = models\.filter\(/,
    'the flat fallback for models without a source group was removed');
  assert.doesNotMatch(inspector, /'upstream'|'registered'/,
    'the inspector still groups models by a source without a producer');

  /* 有生产者的 token 失败 / 未配置 / 漂移提示必须保留。 */
  assert.match(app, /catalog\.tokenFailures/,
    'app.js lost the token-failure banner');
  assert.match(app, /tokenFactoryConfigured === false/,
    'app.js lost the unconfigured-token-factory banner');
  assert.match(app, /cv\.root\.driftBanner/,
    'app.js lost the permission-drift banner');
});

test('console pages import registerI18n directly instead of probing the namespace', () => {
  const pages = [
    { name: 'decisions.js', file: 'decisions.js', specifier: './i18n.js' },
    { name: 'logs.js', file: 'logs.js', specifier: './i18n.js' },
    { name: 'routing/i18n-extra.js', file: 'routing/i18n-extra.js', specifier: '../i18n.js' },
  ];
  for (const page of pages) {
    const source = consoleSource(page.file);
    const namedImport = new RegExp(
      "import\\s*\\{[^}]*\\bregisterI18n\\b[^}]*\\}\\s*from\\s*'" +
      page.specifier.replace(/\./g, '\\.') + "'");
    assert.match(source, namedImport,
      page.name + ' does not import registerI18n as a named export');
    assert.doesNotMatch(source, /registerI18n\s*=\s*typeof/,
      page.name + ' still probes registerI18n at runtime');
    assert.doesNotMatch(source, /import \* as \w+ from '[^']*i18n\.js'/,
      page.name + ' keeps a namespace import only needed by the removed probe');
  }
});
