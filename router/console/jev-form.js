/* RoutePilot console · 决策服务表单的纯函数
   ------------------------------------------------------------------
   本模块不读 DOM、不发请求：草稿构造、校验、换 Key、SystemOne 模型来源与
   「哪些字段变了」都只做数据变换，页面层（jev.js）负责渲染与交互。因此它可
   直接被 `node --test scripts/console_jev_form_test.mjs` 覆盖。

   事实源在 Core：目录是 PVC 里的 `jev-services.json`，表单只提交非密钥字段。
   `token_id` 是目录专有字段（不进入图），`base_url` 由 Core 按 token-factory
   配置生成（表单只读展示）。真实 Key 只在 Core 内存里，永不进入本模块。
   ------------------------------------------------------------------ */
import { unionTokenModels } from './token-factory.js';

/*: 与后端 `JevWindow` 完全一致的最小/最大边界（前端只做即时提示，最终由服务端定）。 */
const MIN_INPUT_TOKENS = 256;
const MIN_CONTEXT_TOKENS = 512;
const MAX_TOKENS = 131072;
const MIN_TIMEOUT = 0.1;
const MAX_TIMEOUT = 120;
const ID_PATTERN = /^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$/;
const STATE_TEMPLATE = '【待判断的用户请求】\n{request}';

/*: 目录可同步字段（``token_id`` 之外）：用于「哪些字段变了」的展示与图同步判定。 */
export const GRAPH_SYNC_FIELDS = [
  'model', 'timeout_seconds', 'state_template',
  'input_tokens', 'context_tokens',
];

/*: 全部目录字段（含 ``token_id``）：只用于差异展示。 */
export const CATALOG_FIELDS = ['token_id', ...GRAPH_SYNC_FIELDS];

/** 新建服务的初始草稿：没有 Key、没有模型，提示词用服务端默认值。 */
export function emptyJevService() {
  return {
    id: '',
    token_id: 0,
    model: '',
    timeout_seconds: 10,
    state_template: STATE_TEMPLATE,
    input_tokens: 1024,
    context_tokens: 4096,
  };
}

/** 只有非密钥字段；`base_url` 由 Core 生成，`key_env`/`api_key` 永不发送。 */
export function nonSecretServiceBody(service) {
  const value = service || {};
  return {
    id: value.id,
    token_id: Number(value.token_id) || 0,
    model: value.model == null ? '' : String(value.model),
    timeout_seconds: Number(value.timeout_seconds),
    state_template: value.state_template == null ? '' : String(value.state_template),
    input_tokens: Number(value.input_tokens),
    context_tokens: Number(value.context_tokens),
  };
}

/** 换 Key：绑定新 token_id 并清空模型（必须重新选择该 Key 的 SystemOne 模型）。 */
export function changeJevToken(value, tokenId) {
  return {
    ...(value || emptyJevService()),
    token_id: Number(tokenId) || 0,
    model: '',
  };
}

/** 有变化的字段（按固定顺序）：`token_id` 在前，只改它时图字节不变。 */
export function changedJevFields(before, after) {
  if (!before || !after) return [];
  return CATALOG_FIELDS.filter(field => before[field] !== after[field]);
}

/** 是否只有 Key 变化：此时不写任何图，但必须重建受影响快照。 */
export function isKeyOnlyChange(before, after) {
  const fields = changedJevFields(before, after);
  return fields.length > 0 && fields.every(field => field === 'token_id');
}

/** 表单校验：返回字段名数组（顺序固定，便于测试与渲染）；空数组 = 通过。 */
export function validateJevService(value) {
  const draft = value || {};
  const errors = [];
  if (!ID_PATTERN.test(String(draft.id || ''))) errors.push('id');
  if (!Number.isInteger(draft.token_id) || draft.token_id <= 0) errors.push('token_id');
  if (!String(draft.model || '').trim()) errors.push('model');
  const timeout = draft.timeout_seconds;
  if (typeof timeout !== 'number' || !Number.isFinite(timeout) ||
      timeout < MIN_TIMEOUT || timeout > MAX_TIMEOUT) {
    errors.push('timeout');
  }
  const input = draft.input_tokens;
  const context = draft.context_tokens;
  if (!Number.isInteger(input) || !Number.isInteger(context) ||
      input < MIN_INPUT_TOKENS || context < MIN_CONTEXT_TOKENS ||
      input > MAX_TOKENS || context > MAX_TOKENS || input > context) {
    errors.push('window');
  }
  const fields = [...String(draft.state_template || '').matchAll(/\{([^{}]*)\}/g)]
    .map(match => match[1]);
  if (fields.length !== 1 || fields[0] !== 'request') errors.push('state_template');
  return errors;
}

/** SystemOne 模型来源：单 Key 响应，失败时整体不可用（不拿部分并集当来源）。 */
export function credentialModelSource(payload) {
  const failures = (payload && Array.isArray(payload.failures)) ? payload.failures : [];
  if (failures.length) {
    return { ok: false, reason: 'failures', failures, models: [] };
  }
  const token = (payload && Array.isArray(payload.tokens)) ? payload.tokens[0] : null;
  if (!token || token.ok === false) {
    return { ok: false, reason: 'unavailable', models: [] };
  }
  return { ok: true, reason: '', models: unionTokenModels(payload) };
}

/** 目录行 → 表单草稿（只取非密钥字段；`base_url` 单独展示）。 */
export function serviceDraft(service) {
  if (!service) return null;
  return {
    id: service.id,
    token_id: Number(service.token_id) || 0,
    model: service.model == null ? '' : String(service.model),
    timeout_seconds: Number(service.timeout_seconds),
    state_template: service.state_template == null ? '' : String(service.state_template),
    input_tokens: Number(service.input_tokens),
    context_tokens: Number(service.context_tokens),
  };
}

/** 草稿是否与已存服务一致（决定切换服务前是否需要「放弃未保存修改」确认）。 */
export function isDirty(draft, saved) {
  if (!draft || !saved) return false;
  const left = JSON.stringify(nonSecretServiceBody(draft));
  const right = JSON.stringify(nonSecretServiceBody(saved));
  return left !== right;
}
