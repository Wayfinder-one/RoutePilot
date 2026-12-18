/* RTModelCatalog · 模型目录纯函数（规格 §6.3 / §7.1 / §8.1–§8.3）
   ------------------------------------------------------------------
   检查器模型下拉的两个来源在这里合并：
     · token 目录：绑定主 KEY 的 token-factory `/v1/models`（非密钥投影）；
     · snapshot：当前画布 runtime.backends.models 的内嵌快照。
   同 ID 时快照提供 profile/reasoning 元数据（token-factory 没有这些字段），
   快照独有且不在主 KEY 列表里的模型标记 outOfList（权限漂移，只提示、不阻断）。

   本模块不读 DOM、不读 window、不调用 API，也不接受 app/deps：输入是 runtime
   与 catalog 数据，输出新数组/新对象，绝不修改入参。页面装配（app.js）负责取
   当前 runtime/catalog 并把结果交给检查器。

   只读契约：返回对象的 ``profile`` 仍引用入参快照里的同一个嵌套对象（避免为
   每个模型深拷贝整份 profile）；调用方只能读取，不得就地修改。
   ------------------------------------------------------------------ */

function normalizedBaseUrl(value) {
  return String(value || '').replace(/\/+$/, '').replace(/\/v1$/, '');
}

/* 按 base_url（带或不带 /v1、忽略末尾 /）找到画布里指向 token-factory 的唯一
   provider；0 个 → null（调用方报 provider_missing），多个 → 抛 ambiguous。 */
export function tokenFactoryProvider(providers, baseUrl) {
  const target = normalizedBaseUrl(baseUrl);
  if (!target) return null;
  const matches = (providers || []).filter(provider =>
    provider && normalizedBaseUrl(provider.base_url) === target);
  if (matches.length > 1) {
    const error = new Error('token_factory_provider_ambiguous');
    error.code = 'token_factory_provider_ambiguous';
    throw error;
  }
  return matches[0] || null;
}

function providerFormatOf(runtime, providerName) {
  const providers = (runtime && runtime.backends && runtime.backends.providers) || [];
  const provider = providers.find(item => item && item.name === providerName);
  const format = provider && provider.reasoning_format;
  return typeof format === 'string' && format ? format : 'openai';
}

/* runtime 的 provider.reasoning_format 决定未显式声明 format 的模型协议；
   profile.reasoning.efforts 是「档位 → 协议拼写」map，检查器消费的是归一化后
   的数组形状（efforts: [{id, wire}]）。token-factory 模型的 profile 恒为空。 */
function runtimeModelOption(model, providerFormat) {
  const source = model && typeof model === 'object' ? model : {};
  const profile = source.profile && typeof source.profile === 'object' ? source.profile : {};
  const format = typeof providerFormat === 'string' && providerFormat ? providerFormat : 'openai';
  const declared = profile.reasoning;
  let reasoning;
  if (declared === false) {
    reasoning = { declared: true, supported: false, format: format, efforts: [], default: null };
  } else if (declared && typeof declared === 'object' && !Array.isArray(declared)) {
    const efforts = declared.efforts && typeof declared.efforts === 'object' &&
      !Array.isArray(declared.efforts) ? declared.efforts : {};
    reasoning = {
      declared: true,
      supported: true,
      format: typeof declared.format === 'string' && declared.format ? declared.format : format,
      efforts: Object.keys(efforts).map(level => ({ id: level, wire: efforts[level] })),
      default: typeof declared.default === 'string' ? declared.default : null
    };
  } else {
    reasoning = { declared: false, supported: null, format: format, efforts: [], default: null };
  }
  return {
    id: source.id,
    upstream: source.upstream,
    provider: source.provider,
    profile: profile,
    capability: typeof profile.capability === 'string' ? profile.capability.trim() : '',
    reasoning: reasoning
  };
}

/* 画布内嵌运行快照 → 检查器形状。没有 runtime 时返回 null（调用方按空处理）。 */
export function runtimeModels(runtime) {
  if (!runtime) return null;
  const models = (runtime.backends && Array.isArray(runtime.backends.models))
    ? runtime.backends.models : [];
  return models.map(model =>
    runtimeModelOption(model, providerFormatOf(runtime, model && model.provider)));
}

function tokenProviderName(catalog) {
  const state = catalog || {};
  try {
    const provider = tokenFactoryProvider(state.providers || [], state.tokenFactoryBaseUrl || '');
    return provider ? provider.name : '';
  } catch (error) {
    return '';
  }
}

/* token-factory 模型目录 → 检查器形状。
   一张画布只绑一个主 KEY，模型来源就是该主 KEY 的 `/v1/models`，不再做多令牌
   并集；未绑定/拉取失败时 tokenUnion 为空，检查器退回画布内嵌模型。 */
export function tokenModelOptions(catalog) {
  const state = catalog || {};
  const providerName = tokenProviderName(state);
  return (state.tokenUnion || []).map(item => {
    const model = runtimeModelOption(
      { id: item.id, upstream: item.id, provider: providerName, profile: {} },
      'openai');
    model.source = 'token';
    return model;
  });
}

/* token 模型 → 画布物化用的最小选项（id + 指向 token-factory 的渠道名）。
   检查器提交模型时 embedRuntimeModel 据此把模型/provider 非密钥投影补进运行
   快照；解析不出唯一 provider 时返回空数组（fail closed：宁可提示缺模型，
   也不物化一个 provider 为空的模型条目）。 */
export function tokenCatalogOptions(catalog) {
  const state = catalog || {};
  const providerName = tokenProviderName(state);
  if (!providerName) return [];
  return (state.tokenUnion || []).map(item => ({ id: item.id, provider: providerName }));
}

/* 逻辑模型 id → 实际上游模型名。token-factory 的 `/v1/models` 是上游名，
   图文档里的 `id` 是逻辑名（响应/账本都用它），真正发给 provider 的是
   `upstream`。权限比较必须看 upstream；缺省/空串回退到 id（旧快照/直连模型）。 */
function upstreamById(runtime) {
  const map = new Map();
  const models = (runtime && runtime.backends && Array.isArray(runtime.backends.models))
    ? runtime.backends.models : [];
  models.forEach(model => {
    if (!model || !model.id) return;
    const id = String(model.id);
    const upstream = typeof model.upstream === 'string' && model.upstream.trim()
      ? model.upstream.trim()
      : id;
    map.set(id, upstream);
  });
  return map;
}

/* 检查器模型下拉 = 绑定的主 KEY 可用模型 + 画布内嵌模型。
   主 KEY 未绑定 / 未配置 token-factory / 拉取失败时退回画布内嵌模型，
   保证画布仍可编辑；已绑定且拉取成功时只有主 KEY 的模型参与新选择，内嵌但不在
   列表里的模型仍显示（标「不在主 KEY 可用列表」，只用于查看/移除）。 */
export function inspectorModels(runtime, catalog) {
  const snapshots = runtimeModels(runtime) || [];
  const upstreams = upstreamById(runtime);
  const runtimeById = new Map();
  snapshots.forEach(model => {
    if (model && model.id) runtimeById.set(model.id, model);
  });
  /* 主 KEY 模型列表已拉取时才有比较基准：内嵌但不在列表里的模型是权限漂移。
     比较的是运行时真正会发出去的 upstream，不是画布里的逻辑 id。 */
  const tokenModels = tokenModelOptions(catalog);
  const available = tokenModels.length
    ? new Set(tokenModels.map(model => model && model.id).filter(Boolean))
    : null;
  /* token 目录只给「模型存在且可用」，没有画布运行快照里的 profile/reasoning
     元数据；同 ID 时把快照元数据合并进 token 选项，检查器的推理档位才不会
     因为「模型来自 token-factory」而退化成空。但同 ID 不代表同 upstream：
     快照里 upstream 不同的条目仍要按 upstream 标漂移，否则前后端口径不一致。 */
  const models = tokenModels.map(option => {
    const runtime = runtimeById.get(option.id);
    if (!runtime) return option;
    const upstream = upstreams.get(String(option.id)) || String(option.id);
    return {
      ...runtime,
      source: 'token',
      outOfList: Boolean(available && !available.has(upstream))
    };
  });
  if (!models.length) snapshots.forEach(model => models.push({ ...model }));
  const byId = Object.create(null);
  models.forEach(model => { if (model && model.id) byId[model.id] = model; });
  snapshots.forEach(model => {
    if (!model || !model.id || byId[model.id]) return;
    const option = { ...model, source: 'snapshot' };
    const upstream = upstreams.get(String(model.id)) || String(model.id);
    if (available) option.outOfList = !available.has(upstream);
    byId[model.id] = option;
    models.push(option);
  });
  return models;
}

/* 检查器模型下拉的可选集：只保留主 KEY 目录模型 + 该行当前值。
   当前值不在目录时合成一个 disabled 的「当前值」条目；其余画布快照不参与选择。
   不修改入参，不读 DOM。 */
export function selectableModels(runtime, catalog, selectedId) {
  const tokenModels = inspectorModels(runtime, catalog)
    .filter(model => model && model.source === 'token');
  const current = typeof selectedId === 'string' ? selectedId : '';
  if (!current) return tokenModels;
  if (tokenModels.some(model => model && model.id === current)) return tokenModels;
  const snapshot = (runtimeModels(runtime) || [])
    .find(model => model && model.id === current);
  const option = snapshot
    ? { ...snapshot, source: 'snapshot', outOfList: true, currentOnly: true }
    : {
        ...runtimeModelOption({ id: current, upstream: current, profile: {} }, 'openai'),
        source: 'snapshot', outOfList: true, currentOnly: true,
      };
  return tokenModels.concat(option);
}

/* 画布内嵌但不在主 KEY 可用列表里的模型（spec §8.3 权限漂移）：
   target.models[].model + runtime.backends.models[].id。比较的是**上游模型名**
   （`upstream`，缺省回退 id）：token-factory 只认识真正发给 provider 的名字，
   逻辑模型 id 只是画布/响应的公开词汇。JEV 模型不算 —— 它是独立服务
   （jev.model），启用校验同样排除（spec §7.2）。

   available 为空（主 KEY 未绑定 / 模型列表尚未拉取 / 拉取失败）时没有比较
   基准，返回 []（不制造假漂移）。只提示、不阻断编辑。 */
export function driftedModels(tree, available) {
  if (!tree) return [];
  const ids = new Set();
  (Array.isArray(available) ? available : []).forEach(item => {
    const id = item && typeof item === 'object' ? item.id : item;
    if (id != null && String(id) !== '') ids.add(String(id));
  });
  if (!ids.size) return [];
  const upstreams = upstreamById(tree.runtime);
  const jevModel = tree.runtime && tree.runtime.jev && tree.runtime.jev.model
    ? String(tree.runtime.jev.model) : '';
  const embedded = new Set();
  const collect = id => {
    const value = id == null ? '' : String(id);
    if (value && value !== jevModel) embedded.add(value);
  };
  ((tree.root && tree.root.nodes) || []).forEach(node => {
    if (!node || node.type !== 'target' || !Array.isArray(node.models)) return;
    node.models.forEach(item => collect(item && item.model));
  });
  ((tree.runtime && tree.runtime.backends && tree.runtime.backends.models) || [])
    .forEach(item => collect(item && item.id));
  return [...embedded].filter(id => !ids.has(upstreams.get(id) || id)).sort();
}
