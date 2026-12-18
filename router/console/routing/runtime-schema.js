/* RTRuntimeSchema · 画布自包含运行配置的 schema、规范化与投影（v7）
   ------------------------------------------------------------------
   ES module（浏览器 <script type="module"> / Node import 同一份源码）。

   本模块是画布纯函数层的最底层：只放运行配置常量、密钥字段拒绝、严格解析/
   规范化、Issue 形状与行为/文档投影，不读 DOM、不发请求，也不依赖
   graph.js / document.js（依赖方向单向：graph/document → runtime-schema）。

   Python 事实源：router/routing/runtime.py、router/jev/config.py、
   router/jev/window.py、router/routing/conditions.py、router/reasoning.py。

   四字段 backends / jev / jev_window / time_periods 必须成组出现：全缺失或
   部分缺失都拒绝解析/导入/保存，运行配置绝不再从数据库补齐（服务端
   router/routing/tree.py::tree_from_dict 同规则）。
   ------------------------------------------------------------------ */

/* ── 0. 共享极小原语（schema / graph / document 三处复用） ─────────── */

const clone = value => JSON.parse(JSON.stringify(value));

function isRecord(value) {
  return value !== null && typeof value === 'object' && !Array.isArray(value);
}

function isNonEmptyString(value) {
  return typeof value === 'string' && value.trim() !== '';
}

function isFiniteNumber(value) {
  return typeof value === 'number' && Number.isFinite(value);
}

/* ── 1. canonical JSON（键排序、去 undefined，供行为/可编辑比较） ───── */

/* Python json.dumps 用 float repr 序列化行为字段：整数值浮点输出 "1.0"，
   而 JS 默认输出 "1"。用哨兵包装让 stableStringify 按 Python 语义输出，
   使 document.behaviorCanonical 与 router.routing.tree.tree_revision_of 逐字节一致。 */
const PY_FLOAT = Symbol('routepilot.pyFloat');
const pyFloat = value => ({ [PY_FLOAT]: true, value });

function pythonFloat(value) {
  if (!Number.isFinite(value)) return 'null';
  if (Object.is(value, -0)) return '-0.0';
  const [mantissa, expText] = value.toExponential().split('e');
  const exponent = Number(expText);
  const sign = mantissa.startsWith('-') ? '-' : '';
  const digits = mantissa.replace('-', '').replace('.', '');
  const absolute = Math.abs(value);
  /* Python repr 的指数切换点是 1e-4 / 1e16，且指数至少两位；与 JS 的
     1e-6 / 1e21 不同，必须显式还原，否则 1e-5、1e20 等会与 Python 不一致。 */
  if (absolute !== 0 && (absolute < 1e-4 || absolute >= 1e16)) {
    const head = digits[0];
    const tail = digits.slice(1);
    const exponentSign = exponent < 0 ? '-' : '+';
    const exponentDigits = String(Math.abs(exponent)).padStart(2, '0');
    return sign + head + (tail ? '.' + tail : '') + 'e' + exponentSign + exponentDigits;
  }
  if (exponent >= 0) {
    if (digits.length <= exponent + 1) {
      return sign + digits + '0'.repeat(exponent + 1 - digits.length) + '.0';
    }
    return sign + digits.slice(0, exponent + 1) + '.' + digits.slice(exponent + 1);
  }
  return sign + '0.' + '0'.repeat(-exponent - 1) + digits;
}

function stableStringify(value) {
  if (value === undefined) return 'null';
  if (value !== null && typeof value === 'object' && value[PY_FLOAT] === true) {
    return pythonFloat(value.value);
  }
  if (value === null || typeof value !== 'object') return JSON.stringify(value);
  if (Array.isArray(value)) return '[' + value.map(stableStringify).join(',') + ']';
  const keys = Object.keys(value).filter(key => value[key] !== undefined).sort();
  return '{' + keys.map(key => JSON.stringify(key) + ':' + stableStringify(value[key])).join(',') + '}';
}

function issue(code, zh, en, extra) {
  return Object.assign({
    code: code,
    level: 'hard',
    zh: zh,
    en: en,
    node_id: '',
    edge_id: '',
    port: ''
  }, extra || {});
}

function finishIssues(issues) {
  issues.sort((a, b) =>
    String(a.level).localeCompare(String(b.level)) ||
    String(a.code).localeCompare(String(b.code)) ||
    String(a.node_id).localeCompare(String(b.node_id)) ||
    String(a.edge_id).localeCompare(String(b.edge_id)) ||
    String(a.port).localeCompare(String(b.port)) ||
    String(a.zh).localeCompare(String(b.zh)));
  return issues;
}

/* ── 运行配置（自包含画布 JSON 的四个顶层字段） ─────────────────────
   Python 事实源：router/routing/runtime.py、router/jev/config.py、
   router/jev/window.py、router/routing/conditions.py、router/reasoning.py。
   四字段必须成组出现：全缺失或部分缺失都拒绝解析/导入/保存，运行配置绝不再从
   数据库补齐（服务端 router/routing/tree.py::tree_from_dict 同规则）。 */
const RUNTIME_FIELDS = ['backends', 'jev', 'jev_window', 'time_periods'];
/* 密钥与派生的密钥状态只存在于服务端：文档任意层级出现即拒绝。
   RUNTIME_SECRET_FIELDS 是对外展示的字段名；匹配用规范化集合（与 Python
   runtime._secret_key 一致：大小写无关，去掉 -/_ 后比对固定集合）。 */
const RUNTIME_SECRET_FIELDS = ['api_key', 'key_present', 'key_source', 'authorization'];
const SECRET_KEY_NAMES = ['apikey', 'authorization', 'keypresent', 'keysource'];

function isSecretField(key) {
  const normalized = key.toLowerCase().replace(/[-_]/g, '');
  return SECRET_KEY_NAMES.indexOf(normalized) >= 0;
}

/* 递归剔除密钥字段的导出投影：即使内部状态被污染，文档导出也不携带密钥。 */
function withoutSecretFields(value) {
  if (Array.isArray(value)) return value.map(withoutSecretFields);
  if (!isRecord(value)) return value;
  const result = {};
  Object.keys(value).forEach(key => {
    if (!isSecretField(key)) result[key] = withoutSecretFields(value[key]);
  });
  return result;
}
const BACKENDS_FIELDS = ['providers', 'models'];
const PROVIDER_FIELDS = ['name', 'base_url', 'key_env', 'reasoning_format'];
const MODEL_FIELDS = ['id', 'upstream', 'provider', 'profile'];
/* 与 Python snapshot_dict() 同一份白名单：id 必填，密钥字段（api_key/key_present/key_source）
   不在白名单里，出现在 jev 内即被 runtimeKeys 拒绝。 */
const JEV_FIELDS = ['id', 'base_url', 'model', 'key_env', 'timeout_seconds', 'state_template'];
/* 旧 v7 快照里的 instructions 已废弃：允许读入以兼容存量图，规范化时丢弃。 */
const JEV_LEGACY_FIELDS = ['instructions'];
const JEV_WINDOW_FIELDS = ['input_tokens', 'context_tokens'];
const TIME_PERIOD_FIELDS = ['name', 'days', 'start', 'end'];
const REASONING_PROFILE_FIELDS = ['format', 'efforts', 'default', 'supports_reasoning_effort'];
/* router/reasoning.py 的 FORMAT_IDS（provider.reasoning_format 的合法值）。 */
const REASONING_FORMATS = [
  'openai', 'deepseek', 'qwen', 'qwen-chat-template', 'openrouter', 'zai',
  'together', 'string-thinking', 'ant-ling'
];
const RUNTIME_ID_RE = /^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$/;
const RUNTIME_ENV_RE = /^[A-Za-z_][A-Za-z0-9_]*$/;
const RUNTIME_LIMITS = {
  inputTokensMin: 256,
  contextTokensMin: 512,
  maxTokens: 131072,
  providerBaseUrlMax: 500,
  upstreamMax: 200,
  capabilityMax: 2000,
  timeoutMin: 0.1,
  timeoutMax: 120
};
/* 与 router/jev/config.py 的默认值逐字符一致：缺省键在导入时补齐。 */
const RUNTIME_DEFAULTS = {
  timeout_seconds: 10,
  key_env: '',
  reasoning_format: 'openai',
  state_template: '【待判断的用户请求】\n{request}'
};

function hasOwnField(value, key) {
  return value !== null && typeof value === 'object' &&
    Object.prototype.hasOwnProperty.call(value, key);
}

function runtimeIssue(issues, zh, en) {
  issues.push(issue('graph_parse_error', zh, en));
}

/* Python runtime._text：strip 后非空、长度上限、无控制字符。 */
function runtimeText(value, label, maxLen, issues) {
  if (typeof value !== 'string') {
    runtimeIssue(issues, label + ' 必须是字符串', label + ' must be a string');
    return null;
  }
  const text = value.trim();
  if (!text || text.length > maxLen || /[\u0000-\u001f\u007f]/.test(text)) {
    runtimeIssue(issues, label + ' 为空、过长或含控制字符',
      label + ' is empty, too long, or contains control characters');
    return null;
  }
  return text;
}

/* Python runtime._id：_text 后再匹配 ^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$。 */
function runtimeId(value, label, issues) {
  const text = runtimeText(value, label, 64, issues);
  if (text !== null && !RUNTIME_ID_RE.test(text)) {
    runtimeIssue(issues, label + ' 非法：' + text, 'Invalid ' + label + ': ' + text);
    return null;
  }
  return text;
}

/* Python reject_unknown_fields：严格键集合（api_key 等派生字段也会在这里被拒绝）。 */
function runtimeKeys(value, allowed, label, issues) {
  const unknown = Object.keys(value).filter(key => allowed.indexOf(key) < 0).sort();
  if (!unknown.length) return true;
  runtimeIssue(issues, label + ' 含未知字段：' + unknown.join(', '),
    label + ' has unknown fields: ' + unknown.join(', '));
  return false;
}

/* 文档任意层级出现密钥/派生字段即拒绝：密钥永不进入画布 JSON。
   显式栈遍历：导入内容不可信，深度嵌套不能把文档导入变成栈溢出。 */
function findSecretField(value) {
  const stack = [value];
  while (stack.length) {
    const current = stack.pop();
    if (Array.isArray(current)) {
      current.forEach(item => stack.push(item));
      continue;
    }
    if (!isRecord(current)) continue;
    const keys = Object.keys(current);
    for (let index = 0; index < keys.length; index += 1) {
      if (isSecretField(keys[index])) return keys[index];
      stack.push(current[keys[index]]);
    }
  }
  return null;
}

/* Python _json_copy：profile 只允许 JSON 值（有限数字、字符串、布尔、null、数组、对象）。 */
function isJsonValue(value) {
  if (value === null || typeof value === 'string' || typeof value === 'boolean') return true;
  if (typeof value === 'number') return Number.isFinite(value);
  if (Array.isArray(value)) return value.every(isJsonValue);
  if (isRecord(value)) return Object.keys(value).every(key => isJsonValue(value[key]));
  return false;
}

/* Python JevSettings 的 base_url：http/https、无 query/fragment。 */
function isHttpUrl(value) {
  try {
    const url = new URL(value);
    if (url.protocol !== 'http:' && url.protocol !== 'https:') return false;
    if (!url.hostname || url.search || url.hash) return false;
    return true;
  } catch (error) {
    return false;
  }
}

/* Python JevSettings 的 state_template：恰好一个 {request} 占位（{{ / }} 为转义）。 */
function templateFieldIssues(value, label, issues) {
  const fields = [];
  let index = 0;
  while (index < value.length) {
    const char = value[index];
    if (char === '{') {
      if (value[index + 1] === '{') { index += 2; continue; }
      const close = value.indexOf('}', index + 1);
      if (close < 0) {
        runtimeIssue(issues, label + ' 含未闭合的格式字段', label + ' has an unclosed format field');
        return;
      }
      fields.push(value.slice(index + 1, close).split(':')[0].split('!')[0]);
      index = close + 1;
      continue;
    }
    if (char === '}') {
      if (value[index + 1] === '}') { index += 2; continue; }
      runtimeIssue(issues, label + ' 含未配对的 }', label + ' has an unmatched }');
      return;
    }
    index += 1;
  }
  if (fields.length !== 1 || fields[0] !== 'request') {
    runtimeIssue(issues, label + ' 必须且只能包含一个 {request} 占位',
      label + ' must contain exactly one {request} placeholder');
  }
}

function normalizeRuntimeProviders(raw, issues) {
  if (!Array.isArray(raw)) {
    runtimeIssue(issues, 'backends.providers 必须是数组', 'backends.providers must be a list');
    return [];
  }
  const providers = [];
  const seen = Object.create(null);
  raw.forEach((item, index) => {
    const label = 'backends.providers[' + index + ']';
    if (!isRecord(item)) {
      runtimeIssue(issues, label + ' 必须是对象', label + ' must be an object');
      return;
    }
    runtimeKeys(item, PROVIDER_FIELDS, label, issues);
    const name = runtimeId(item.name, label + '.name', issues);
    if (name !== null) {
      if (seen[name]) runtimeIssue(issues, 'provider 名称重复：' + name, 'Duplicate provider: ' + name);
      seen[name] = true;
    }
    const keyEnv = hasOwnField(item, 'key_env') ? item.key_env : RUNTIME_DEFAULTS.key_env;
    const keyEnvOk = typeof keyEnv === 'string' && (!keyEnv || RUNTIME_ENV_RE.test(keyEnv));
    if (!keyEnvOk) {
      runtimeIssue(issues, label + '.key_env 必须是空串或合法环境变量名',
        label + '.key_env must be empty or a valid environment variable name');
    }
    const reasoningFormat = hasOwnField(item, 'reasoning_format')
      ? item.reasoning_format : RUNTIME_DEFAULTS.reasoning_format;
    const formatOk = typeof reasoningFormat === 'string' &&
      REASONING_FORMATS.indexOf(reasoningFormat) >= 0;
    if (!formatOk) {
      runtimeIssue(issues, label + '.reasoning_format 非法：' + String(reasoningFormat),
        label + '.reasoning_format is invalid: ' + String(reasoningFormat));
    }
    const baseUrl = runtimeText(item.base_url, label + '.base_url',
      RUNTIME_LIMITS.providerBaseUrlMax, issues);
    if (name === null || baseUrl === null) return;
    providers.push({
      name: name,
      base_url: baseUrl.replace(/\/+$/, ''),
      key_env: keyEnv,
      reasoning_format: reasoningFormat
    });
  });
  return providers;
}

/* Python reasoning.validate_model_profile 的「形状级」移植：只做对象/键集合/
   默认档位与 capability 归一；完整 reasoning 规则仍以服务端为准。 */
function normalizeModelProfile(raw, label, issues) {
  if (!isRecord(raw)) {
    runtimeIssue(issues, label + ' 必须是对象', label + ' must be an object');
    return null;
  }
  if (!isJsonValue(raw)) {
    runtimeIssue(issues, label + ' 只允许 JSON 值', label + ' must contain only JSON values');
    return null;
  }
  const profile = clone(raw);
  if (hasOwnField(profile, 'reasoning')) {
    const reasoning = profile.reasoning;
    if (reasoning === null) {
      delete profile.reasoning;
    } else if (reasoning === false) {
      /* 显式 false = 明确不支持思考，原样保留。 */
    } else if (!isRecord(reasoning)) {
      runtimeIssue(issues, label + '.reasoning 必须是对象或 false',
        label + '.reasoning must be an object or false');
    } else {
      runtimeKeys(reasoning, REASONING_PROFILE_FIELDS, label + '.reasoning', issues);
      const efforts = reasoning.efforts;
      const effortsOk = isRecord(efforts) && Object.keys(efforts).length > 0;
      if (!effortsOk) {
        runtimeIssue(issues, label + '.reasoning.efforts 必须是非空对象',
          label + '.reasoning.efforts must be a non-empty object');
      }
      const normalized = { efforts: effortsOk ? clone(efforts) : {} };
      if (hasOwnField(reasoning, 'format')) {
        if (typeof reasoning.format !== 'string' ||
            REASONING_FORMATS.indexOf(reasoning.format) < 0) {
          runtimeIssue(issues, label + '.reasoning.format 非法：' + String(reasoning.format),
            label + '.reasoning.format is invalid: ' + String(reasoning.format));
        } else {
          normalized.format = reasoning.format;
        }
      }
      if (hasOwnField(reasoning, 'default') && reasoning.default !== null) {
        const level = reasoning.default;
        if (typeof level !== 'string' || !effortsOk || !hasOwnField(efforts, level)) {
          runtimeIssue(issues, label + '.reasoning.default 必须是 efforts 中的档位',
            label + '.reasoning.default must be one of the efforts levels');
        } else {
          normalized.default = level;
        }
      }
      if (hasOwnField(reasoning, 'supports_reasoning_effort')) {
        if (typeof reasoning.supports_reasoning_effort !== 'boolean') {
          runtimeIssue(issues, label + '.reasoning.supports_reasoning_effort 必须是布尔值',
            label + '.reasoning.supports_reasoning_effort must be a boolean');
        } else {
          normalized.supports_reasoning_effort = reasoning.supports_reasoning_effort;
        }
      }
      profile.reasoning = normalized;
    }
  }
  /* capability：字符串或 null，trim 后空串删除、长度 ≤ 2000（Python 同规则）。 */
  if (hasOwnField(profile, 'capability')) {
    const capability = profile.capability;
    if (capability === null) {
      delete profile.capability;
    } else if (typeof capability !== 'string') {
      runtimeIssue(issues, label + '.capability 必须是字符串或 null',
        label + '.capability must be a string or null');
    } else {
      const text = capability.trim();
      if (text.length > RUNTIME_LIMITS.capabilityMax) {
        runtimeIssue(issues, label + '.capability 不能超过 ' + RUNTIME_LIMITS.capabilityMax + ' 个字符',
          label + '.capability must not exceed ' + RUNTIME_LIMITS.capabilityMax + ' characters');
      } else if (text) {
        profile.capability = text;
      } else {
        delete profile.capability;
      }
    }
  }
  return profile;
}

function normalizeRuntimeModels(raw, providers, issues) {
  if (!Array.isArray(raw)) {
    runtimeIssue(issues, 'backends.models 必须是数组', 'backends.models must be a list');
    return [];
  }
  const formats = Object.create(null);
  providers.forEach(provider => { formats[provider.name] = provider.reasoning_format; });
  const models = [];
  const seen = Object.create(null);
  raw.forEach((item, index) => {
    const label = 'backends.models[' + index + ']';
    if (!isRecord(item)) {
      runtimeIssue(issues, label + ' 必须是对象', label + ' must be an object');
      return;
    }
    runtimeKeys(item, MODEL_FIELDS, label, issues);
    const id = runtimeId(item.id, label + '.id', issues);
    if (id !== null) {
      if (seen[id]) runtimeIssue(issues, 'model id 重复：' + id, 'Duplicate model: ' + id);
      seen[id] = true;
    }
    const provider = runtimeId(item.provider, label + '.provider', issues);
    if (provider !== null && formats[provider] === undefined) {
      runtimeIssue(issues, 'model 引用了未知 provider：' + provider, 'Unknown provider: ' + provider);
    }
    const upstream = runtimeText(item.upstream, label + '.upstream', RUNTIME_LIMITS.upstreamMax, issues);
    const profile = normalizeModelProfile(item.profile, label + '.profile', issues);
    if (id === null || provider === null || upstream === null || profile === null) return;
    models.push({ id: id, upstream: upstream, provider: provider, profile: profile });
  });
  return models;
}

function normalizeRuntimeJev(raw, issues) {
  if (raw === null) return null;
  if (!isRecord(raw)) {
    runtimeIssue(issues, 'jev 必须是对象或 null', 'jev must be an object or null');
    return null;
  }
  runtimeKeys(raw, JEV_FIELDS.concat(JEV_LEGACY_FIELDS), 'jev', issues);
  /* Python runtime._jev：id 必填（服务快照的身份），key_env 缺省为空串。 */
  if (!hasOwnField(raw, 'id')) {
    runtimeIssue(issues, 'jev.id 是必填字段', 'jev.id is required');
    return null;
  }
  const id = runtimeId(raw.id, 'jev.id', issues);
  const keyEnv = hasOwnField(raw, 'key_env') ? raw.key_env : RUNTIME_DEFAULTS.key_env;
  const keyEnvOk = typeof keyEnv === 'string' && (!keyEnv || RUNTIME_ENV_RE.test(keyEnv));
  if (!keyEnvOk) {
    runtimeIssue(issues, 'jev.key_env 必须是空串或合法环境变量名',
      'jev.key_env must be empty or a valid environment variable name');
  }
  let baseUrl = null;
  if (typeof raw.base_url !== 'string') {
    runtimeIssue(issues, 'jev.base_url 必须是 http/https URL', 'jev.base_url must be an http/https URL');
  } else {
    const text = raw.base_url.trim().replace(/\/+$/, '');
    if (!isHttpUrl(text)) {
      runtimeIssue(issues, 'jev.base_url 必须是 http/https URL 且不含 query/fragment',
        'jev.base_url must be an http/https URL without query or fragment');
    } else {
      baseUrl = text;
    }
  }
  const model = raw.model;
  if (typeof model !== 'string' || !model.trim()) {
    runtimeIssue(issues, 'jev.model 不能为空', 'jev.model must be nonempty');
  }
  const timeout = hasOwnField(raw, 'timeout_seconds')
    ? raw.timeout_seconds : RUNTIME_DEFAULTS.timeout_seconds;
  if (typeof timeout !== 'number' || !Number.isFinite(timeout) ||
      timeout < RUNTIME_LIMITS.timeoutMin || timeout > RUNTIME_LIMITS.timeoutMax) {
    runtimeIssue(issues, 'jev.timeout_seconds 必须是 [' + RUNTIME_LIMITS.timeoutMin + ', ' +
      RUNTIME_LIMITS.timeoutMax + '] 内的有限数值',
    'jev.timeout_seconds must be a finite number in [' + RUNTIME_LIMITS.timeoutMin + ', ' +
      RUNTIME_LIMITS.timeoutMax + ']');
  }
  const stateTemplate = hasOwnField(raw, 'state_template')
    ? raw.state_template : RUNTIME_DEFAULTS.state_template;
  if (typeof stateTemplate !== 'string') {
    runtimeIssue(issues, 'jev.state_template 必须是字符串', 'jev.state_template must be a string');
  } else {
    templateFieldIssues(stateTemplate, 'jev.state_template', issues);
  }
  if (id === null || baseUrl === null) return null;
  /* 键顺序与 Python snapshot_dict() 一致：id 在前、key_env 在 model 之后。 */
  return {
    id: id,
    base_url: baseUrl,
    model: model,
    key_env: keyEnv,
    timeout_seconds: timeout,
    state_template: stateTemplate
  };
}

function normalizeRuntimeWindow(raw, issues) {
  if (!isRecord(raw)) {
    runtimeIssue(issues, 'jev_window 必须是对象', 'jev_window must be an object');
    return null;
  }
  runtimeKeys(raw, JEV_WINDOW_FIELDS, 'jev_window', issues);
  const input = raw.input_tokens;
  const context = raw.context_tokens;
  const inputOk = typeof input === 'number' && Number.isInteger(input);
  const contextOk = typeof context === 'number' && Number.isInteger(context);
  if (!inputOk) {
    runtimeIssue(issues, 'jev_window.input_tokens 必须是整数', 'jev_window.input_tokens must be an integer');
  } else if (input < RUNTIME_LIMITS.inputTokensMin || input > RUNTIME_LIMITS.maxTokens) {
    runtimeIssue(issues, 'jev_window.input_tokens 必须在 ' + RUNTIME_LIMITS.inputTokensMin +
      '..' + RUNTIME_LIMITS.maxTokens + ' 之间',
    'jev_window.input_tokens must be in ' + RUNTIME_LIMITS.inputTokensMin +
      '..' + RUNTIME_LIMITS.maxTokens);
  }
  if (!contextOk) {
    runtimeIssue(issues, 'jev_window.context_tokens 必须是整数', 'jev_window.context_tokens must be an integer');
  } else if (context < RUNTIME_LIMITS.contextTokensMin || context > RUNTIME_LIMITS.maxTokens) {
    runtimeIssue(issues, 'jev_window.context_tokens 必须在 ' + RUNTIME_LIMITS.contextTokensMin +
      '..' + RUNTIME_LIMITS.maxTokens + ' 之间',
    'jev_window.context_tokens must be in ' + RUNTIME_LIMITS.contextTokensMin +
      '..' + RUNTIME_LIMITS.maxTokens);
  }
  if (inputOk && contextOk && input > context) {
    runtimeIssue(issues, 'jev_window.input_tokens 不能大于 context_tokens',
      'jev_window.input_tokens cannot exceed context_tokens');
  }
  return { input_tokens: input, context_tokens: context };
}

/* Python TimePeriod.from_dict / __post_init__ 的字段与校验。 */
function normalizeRuntimePeriods(raw, issues) {
  if (!Array.isArray(raw)) {
    runtimeIssue(issues, 'time_periods 必须是数组', 'time_periods must be a list');
    return [];
  }
  const periods = [];
  const seen = Object.create(null);
  const expectedKeys = TIME_PERIOD_FIELDS.slice().sort().join(',');
  raw.forEach((item, index) => {
    const label = 'time_periods[' + index + ']';
    if (!isRecord(item)) {
      runtimeIssue(issues, label + ' 必须是对象', label + ' must be an object');
      return;
    }
    if (Object.keys(item).sort().join(',') !== expectedKeys) {
      runtimeIssue(issues, label + ' 必须且只能包含 name/days/start/end',
        label + ' needs exactly name/days/start/end');
      return;
    }
    const name = item.name;
    if (typeof name !== 'string' || !name.trim()) {
      runtimeIssue(issues, label + '.name 不能为空', label + '.name must be nonempty');
    } else if (seen[name]) {
      runtimeIssue(issues, '时段名称重复：' + name, 'Duplicate period name: ' + name);
    } else {
      seen[name] = true;
    }
    const days = item.days;
    const daySeen = Object.create(null);
    if (!Array.isArray(days) || !days.length) {
      runtimeIssue(issues, label + '.days 必须是非空数组', label + '.days must be a non-empty list');
    } else {
      days.forEach(day => {
        if (typeof day !== 'number' || !Number.isInteger(day) || day < 0 || day > 6) {
          runtimeIssue(issues, label + '.days 只能是 0..6 的整数', label + '.days must contain weekdays in [0,6]');
          return;
        }
        if (daySeen[day]) {
          runtimeIssue(issues, label + '.days 不能重复', label + '.days must be unique');
        }
        daySeen[day] = true;
      });
    }
    const times = ['start', 'end'];
    times.forEach(field => {
      const value = item[field];
      const match = typeof value === 'string' ? /^(\d{1,2}):(\d{1,2})$/.exec(value) : null;
      const hour = match ? Number(match[1]) : -1;
      const minute = match ? Number(match[2]) : -1;
      if (!match || hour > 23 || minute > 59) {
        runtimeIssue(issues, label + '.' + field + ' 必须使用 HH:MM',
          label + '.' + field + ' must use HH:MM');
      }
    });
    periods.push({ name: name, days: days, start: item.start, end: item.end });
  });
  return periods;
}

/* 严格解析四字段 → 规范化 runtime（默认值补齐）；任何 graph_parse_error 时返回 null。 */
function normalizeRuntime(raw, issues) {
  if (!isRecord(raw)) {
    runtimeIssue(issues, '运行配置必须是对象', 'Runner config must be an object');
    return null;
  }
  const before = issues.length;
  runtimeKeys(raw, RUNTIME_FIELDS, 'runtime', issues);
  const missing = RUNTIME_FIELDS.filter(field => !hasOwnField(raw, field));
  if (missing.length) {
    runtimeIssue(issues, '运行配置字段必须成组出现，缺少：' + missing.join(', '),
      'Runtime fields must appear together; missing: ' + missing.join(', '));
    return null;
  }
  let providers = [];
  let models = [];
  if (!isRecord(raw.backends)) {
    runtimeIssue(issues, 'backends 必须是对象', 'backends must be an object');
  } else {
    runtimeKeys(raw.backends, BACKENDS_FIELDS, 'backends', issues);
    providers = normalizeRuntimeProviders(raw.backends.providers, issues);
    models = normalizeRuntimeModels(raw.backends.models, providers, issues);
  }
  const jev = normalizeRuntimeJev(raw.jev, issues);
  const window = normalizeRuntimeWindow(raw.jev_window, issues);
  const periods = normalizeRuntimePeriods(raw.time_periods, issues);
  if (issues.length !== before) return null;
  return {
    backends: { providers: providers, models: models },
    jev: jev,
    jev_window: window,
    time_periods: periods
  };
}

function pickRuntimeFields(value) {
  const out = {};
  RUNTIME_FIELDS.forEach(field => { out[field] = value[field]; });
  return out;
}

/* 内部树（嵌套 runtime）或 API envelope（扁平四字段）里取 runtime；无 runtime 返回 null。
   严格契约下内部树恒带嵌套 runtime；扁平模板只出现在保存/试算 envelope 里。
   返回值是「四字段容器」，未做字段校验（validateRuntime 负责）。 */
function runtimeOf(value) {
  if (!isRecord(value)) return null;
  if (isRecord(value.runtime)) return value.runtime;
  if (RUNTIME_FIELDS.some(field => hasOwnField(value, field))) return value;
  return null;
}

function hasRuntime(value) {
  return isRecord(runtimeOf(value));
}

/* 对「四字段容器」做成组校验 + 严格解析；flat 时先剔除 envelope 的其它键。 */
function addRuntimeGroupIssues(raw, issues, flat) {
  const local = [];
  const missing = RUNTIME_FIELDS.filter(field => !hasOwnField(raw, field));
  if (missing.length) {
    runtimeIssue(local, '运行配置字段必须成组出现，缺少：' + missing.join(', '),
      'Runtime fields must appear together; missing: ' + missing.join(', '));
  } else {
    normalizeRuntime(flat ? pickRuntimeFields(raw) : raw, local);
  }
  local.forEach(item => issues.push(item));
}

/* validate / validateRuntime 共用：只接受完整运行配置（嵌套 runtime 或扁平四字段）。
   顶层 `runtime: null` 与 `runtime:null` 都是旧文档形态，一律报硬错误：
   前端不再维护「保存时再物化」的第二条路径。 */
function addRuntimeEnvelopeIssues(value, issues) {
  const hasNested = hasOwnField(value, 'runtime');
  if (hasNested) {
    if (!isRecord(value.runtime)) {
      runtimeIssue(issues, '运行配置必须是对象：不接受 runtime:null（旧文档请重新导入完整 v7 文档）',
        'Runner config must be an object: runtime:null is not accepted (re-import a complete v7 document)');
      return;
    }
    addRuntimeGroupIssues(value.runtime, issues, false);
    return;
  }
  addRuntimeGroupIssues(value, issues, true);
}

/* 公开 API：合法返回 []；支持 runtime 对象、内部树（嵌套）与 API envelope（扁平）。
   缺少运行配置或顶层 runtime 为 null 都是 graph_parse_error（保存/启用前的硬错误）。 */
function validateRuntime(value) {
  const issues = [];
  if (!isRecord(value)) {
    runtimeIssue(issues, '运行配置必须是对象', 'Runner config must be an object');
    return finishIssues(issues);
  }
  addRuntimeEnvelopeIssues(value, issues);
  return finishIssues(issues);
}

/* Python _behavior_numbers 的 JS 等价：整数值数字输出整数；非整数用 pyFloat
   包装成 Python repr（JSON.parse 无法区分 10 与 10.0，统一按整数归一）。 */
function runtimeBehaviorNumbers(value) {
  if (typeof value === 'number') return Number.isInteger(value) ? value : pyFloat(value);
  if (Array.isArray(value)) return value.map(runtimeBehaviorNumbers);
  if (isRecord(value)) {
    const out = {};
    Object.keys(value).forEach(key => { out[key] = runtimeBehaviorNumbers(value[key]); });
    return out;
  }
  return value;
}

/* runtime → 只含契约字段的深拷贝投影（剔除未知/派生字段），保持数组输入顺序。 */
function runtimeView(runtime) {
  const backends = isRecord(runtime) && isRecord(runtime.backends) ? runtime.backends : {};
  const providers = (Array.isArray(backends.providers) ? backends.providers : [])
    .filter(isRecord)
    .map(provider => ({
      name: provider.name,
      base_url: provider.base_url,
      key_env: provider.key_env,
      reasoning_format: provider.reasoning_format
    }));
  const models = (Array.isArray(backends.models) ? backends.models : [])
    .filter(isRecord)
    .map(model => ({
      id: model.id,
      upstream: model.upstream,
      provider: model.provider,
      profile: isRecord(model.profile) ? withoutSecretFields(model.profile) : {}
    }));
  const jevRaw = isRecord(runtime) && isRecord(runtime.jev) ? runtime.jev : null;
  const jev = jevRaw === null ? null : {
    id: jevRaw.id,
    base_url: jevRaw.base_url,
    model: jevRaw.model,
    key_env: hasOwnField(jevRaw, 'key_env') ? jevRaw.key_env : RUNTIME_DEFAULTS.key_env,
    timeout_seconds: hasOwnField(jevRaw, 'timeout_seconds')
      ? jevRaw.timeout_seconds : RUNTIME_DEFAULTS.timeout_seconds,
    state_template: hasOwnField(jevRaw, 'state_template')
      ? jevRaw.state_template : RUNTIME_DEFAULTS.state_template
  };
  const windowRaw = isRecord(runtime) && isRecord(runtime.jev_window) ? runtime.jev_window : {};
  const periods = (isRecord(runtime) && Array.isArray(runtime.time_periods)
    ? runtime.time_periods : [])
    .filter(isRecord)
    .map(period => ({
      name: period.name,
      days: Array.isArray(period.days) ? period.days.slice() : [],
      start: period.start,
      end: period.end
    }));
  return {
    backends: { providers: providers, models: models },
    jev: jev,
    jev_window: {
      input_tokens: windowRaw.input_tokens,
      context_tokens: windowRaw.context_tokens
    },
    time_periods: periods
  };
}

/* 契约投影：tree / runtime 对象 / 扁平 envelope 均可，无 runtime 返回 null。
   canonical 用它做字段/顺序归一，数字是原生 JS number（Python repr 由
   behaviorCanonical 里的 runtimeBehaviorNumbers 处理）。 */
function runtimeBehaviorView(value) {
  const runtime = runtimeOf(value);
  return runtime ? runtimeView(runtime) : null;
}

/* 导出用投影（文档导出 / 保存 payload）：与 runtimeBehaviorView 同一份字段集合、
   同样接受 tree / runtime 对象 / 扁平 envelope；无 runtime 返回 null。 */
function runtimeDocumentView(value) {
  const runtime = runtimeOf(value);
  return runtime ? runtimeView(runtime) : null;
}

/* ── 导出 ─────────────────────────────────────────────────────────── */

export {
  RUNTIME_FIELDS,
  RUNTIME_SECRET_FIELDS,
  isSecretField,
  withoutSecretFields,
  RUNTIME_DEFAULTS,
  RUNTIME_LIMITS,
  REASONING_FORMATS,
  clone,
  stableStringify,
  pyFloat,
  isRecord,
  isNonEmptyString,
  isFiniteNumber,
  hasOwnField,
  issue,
  finishIssues,
  normalizeRuntime,
  pickRuntimeFields,
  findSecretField,
  addRuntimeEnvelopeIssues,
  validateRuntime,
  runtimeOf,
  hasRuntime,
  runtimeView,
  runtimeBehaviorNumbers,
  runtimeBehaviorView,
  runtimeDocumentView,
};
