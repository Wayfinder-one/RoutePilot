/* RoutePilot console · token-factory 主 KEY 目录（前端数据层 + 纯函数）
   ------------------------------------------------------------------
   两个只读端点的封装与模型来源编排（一张画布只绑一个主 KEY）：

   - fetchTokens() / fetchTokenModels(ids)：GET /admin/token-factory/*；
     凭据与明文 key 都留在后端，浏览器只见非密钥投影。
   - unionTokenModels(payload)：按模型 id 解析 `models[]`，保留来源令牌数组。
     保留函数名（单 root 响应的 `models[].tokens` 仍是数组形状），不再用于
     跨令牌合并。
   - rootModelSource(payload)：单 root 响应的模型来源判定：可用模型 / 无 auto
     权限 / 拉取失败；失败时整体回退，绝不把部分并集当来源。
   - rootPickerMode(catalog)：主 KEY 选择器的降级判定：未配置 token-factory 时
     允许手工输入 ID，但跳过模型/auto 校验（spec §8.1 降级边界）。
   - applyRootToken(tree, rootTokenId)：换绑主 KEY 的原子变更（一个撤销项）：
     绑定新 root、清空全部 target 模型与运行时模型，保留 error_fallback。

   本模块不读 DOM、不碰 localStorage：页面装配层负责交互与提示。
   ------------------------------------------------------------------ */
import { api } from './api.js';

export async function fetchTokens() {
  const data = await api.get('/admin/token-factory/tokens');
  return {
    tokens: data.tokens || [],
    baseUrl: data.base_url || '',
    /* false = 部署没有配置 token-factory：可选能力缺失，不是错误。 */
    configured: data.configured !== false,
  };
}

/* ``endpoint`` 缺省 ``openai``（决策图主 KEY 的既有行为）；决策服务页显式传
   ``systemone`` —— 后端缓存与模型过滤都按 ``(token_id, endpoint)`` 区分，
   两个用途的模型列表不会互相污染。 */
export async function fetchTokenModels(tokenIds, endpoint = 'openai', options = {}) {
  const joined = [...new Set(tokenIds)].sort((a, b) => a - b).join(',');
  const params = new URLSearchParams({
    token_ids: joined,
    endpoint: String(endpoint || 'openai'),
  });
  if (options && options.refresh) params.set('refresh', '1');
  return api.get('/admin/token-factory/models?' + params.toString());
}

export function unionTokenModels(payload) {
  const union = new Map();
  ((payload && payload.models) || []).forEach(item => {
    if (!item || !item.id) return;
    const existing = union.get(item.id) ||
      { id: item.id, name: item.name || item.id, tokens: [] };
    (item.tokens || []).forEach(id => {
      if (existing.tokens.indexOf(id) < 0) existing.tokens.push(id);
    });
    union.set(item.id, existing);
  });
  return [...union.values()].sort((a, b) => (a.id < b.id ? -1 : a.id > b.id ? 1 : 0));
}

/* 单 root 响应的模型来源判定（spec §7.1/§8.2）。一个画布只绑一个主 KEY，
   模型列表就是该主 KEY 的 `/v1/models`；返回：

     · `{ ok: true, models }` —— 可用模型（unionTokenModels 解析）；
     · `{ ok: false, reason: 'failures', failures, models: [] }`
       —— 任一次令牌拉取失败：整体回退，不把部分并集当来源；
     · `{ ok: false, reason: 'unavailable', models: [] }`
       —— 响应缺少该 root 的行 / 该行 ok=false（token 不存在、已删除…）；
     · `{ ok: false, reason: 'no_auto', tokenId, models: [] }`
       —— 该主 KEY 没有 auto 渠道权限，应用时阻断（spec §8.2 步骤 3）。

   装配层在失败时回退到画布内嵌模型并显示 banner。 */
export function rootModelSource(payload) {
  const failures = (payload && Array.isArray(payload.failures)) ? payload.failures : [];
  if (failures.length) {
    return { ok: false, reason: 'failures', failures: failures, models: [] };
  }
  const token = ((payload && payload.tokens) || [])[0];
  if (!token || token.ok === false) {
    return { ok: false, reason: 'unavailable', models: [] };
  }
  if (token.auto === false) {
    const tokenId = token.id == null ? 0 : Number(token.id) || 0;
    return { ok: false, reason: 'no_auto', tokenId: tokenId, models: [] };
  }
  return { ok: true, reason: '', models: unionTokenModels(payload) };
}

/* 主 KEY 选择器的可用性判定（spec §8.1 降级边界）：
   · 未配置 token-factory → `{ degraded: true }`：允许手工输入主 KEY ID，但没有
     目录就无法识别子 KEY/孤儿子 KEY，也无法拉模型做 auto/模型校验；模型下拉
     回退到内嵌模型，顶部显示「模型校验跳过」banner；
   · 已配置但目录请求失败 → `{ error }`：不能静默绑定未校验的 root（fail closed），
     装配层给出「token-factory 暂不可用」提示；
   · 其余 → 正常流程。 */
export function rootPickerMode(catalog) {
  const state = catalog || {};
  if (state.tokenFactoryConfigured === false) return { degraded: true, error: '' };
  if (state.tokenFactoryError) return { degraded: false, error: String(state.tokenFactoryError) };
  return { degraded: false, error: '' };
}

/* 主 KEY 变更的原子清空：绑定新 root + 清掉全部 target 模型与运行时模型。
   兜底目标（error_fallback）不清：它是「哪个 target 兜底」而不是模型引用，
   清成 null 会让草稿立刻变成 fallback_missing 硬错误、保存被拒；
   target 本身仍然存在，用户只需重新为各 target 选模型。 */
export function applyRootToken(tree, rootTokenId) {
  if (!tree) return;
  tree.root_token_id = Number(rootTokenId) || 0;
  ((tree.root && tree.root.nodes) || []).forEach(node => {
    if (node && node.type === 'target') node.models = [];
  });
  if (tree.runtime && tree.runtime.backends) tree.runtime.backends.models = [];
}

/* 清空确认框需要展示的受影响模型数：target 模型引用 + 运行时模型条目。 */
export function countClearedModels(tree) {
  if (!tree) return { targets: 0, runtime: 0 };
  let targets = 0;
  (((tree.root && tree.root.nodes) || [])).forEach(node => {
    if (node && node.type === 'target' && Array.isArray(node.models)) {
      targets += node.models.filter(item => item && item.model).length;
    }
  });
  const runtime = (tree.runtime && tree.runtime.backends &&
    Array.isArray(tree.runtime.backends.models))
    ? tree.runtime.backends.models.length : 0;
  return { targets: targets, runtime: runtime };
}
