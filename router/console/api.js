/* Same-origin admin API client. Throws on non-2xx with the parsed detail.
   Each response body is read exactly once as text: `api.req()` parses success
   JSON and falls back to `{}` on empty/invalid JSON, while `api.text()` returns
   the raw `{ text, headers }` for non-JSON downloads (e.g. NDJSON exports).

   Auth (open-source console accounts): the console signs in with email +
   password (POST /admin/login) and keeps the opaque session token in this
   browser's localStorage ("sr_admin_token"); every admin request carries it as
   a Bearer token. On a 401 the session is gone: clear the token and bounce to
   login.html?next=<this page>; the login page itself never bounces (login.js
   shows the error instead). When the backend runs with user_auth disabled the
   middleware is absent, /admin/me answers the service identity and no bounce
   ever happens. In embed mode (?embed=1, same-origin iframe) a 401 only
   notifies the parent frame once — the parent owns the redirect. */
import { tf } from './i18n.js';

/* 控制台可以被同源反向代理挂到任意前缀（如 /routepilot/console/）。
   服务内地址（/admin/*、/console/*）先解析成页面实际挂载前缀下的绝对 URL：
   console 页面在 <prefix>/console/，管理面在 <prefix>/admin/。 */
function consoleBase() {
  return new URL('.', window.location.href);
}

function adminUrl(path) {
  const raw = String(path || '');
  if (!raw.startsWith('/admin/')) return raw;
  return new URL('../' + raw.slice(1), consoleBase()).toString();
}

function consoleUrl(path) {
  const raw = String(path || '');
  if (!raw.startsWith('/console/')) return raw;
  const base = consoleBase();
  /* 独立部署时控制台就挂在服务根的 /console/ 下：保持服务内相对地址，
     页面内链接与既有 QA 断言不变；只有挂到前缀下才解析成同源绝对地址。 */
  if (base.pathname === '/console/') return raw;
  return new URL(raw.slice('/console/'.length), base).toString();
}

/* 页面内同源导航：embed 模式下保持 ?embed=1，否则点进新页面会丢掉嵌入模式、
   重新长出 RoutePilot 原顶栏；独立部署原样返回。 */
function consoleHref(path) {
  const raw = String(path || '');
  const params = new URLSearchParams(window.location.search);
  if (params.get('embed') !== '1') return raw;
  const url = new URL(raw, window.location.href);
  url.searchParams.set('embed', '1');
  return url.toString();
}

function isEmbedded() {
  return new URLSearchParams(window.location.search).get('embed') === '1';
}

/* localStorage 在 node 直测（无 --localstorage-file）与隐私模式下可能不可用：
   令牌读写全部走这里，能力缺失时按「未登录」处理，绝不让页面崩溃。 */
function tokenStorage() {
  try {
    if (typeof localStorage === 'undefined' || localStorage === null) return null;
    return localStorage;
  } catch (error) {
    return null;
  }
}

/* 主站同源 iframe 嵌入时（?embed=1），401 说明主站会话已过期：只向父页面
   发一次固定消息，由父页面统一跳登录；本模块不改变原异常，也不处理其他状态码。
   独立部署（没有父页面）或非 embed 页面保持原样，不发消息。 */
function notifySessionExpired(status) {
  if (status !== 401) return;
  if (!isEmbedded() || window.parent === window) return;
  window.parent.postMessage(
    { type: 'routepilot:session-expired' },
    window.location.origin
  );
}

const api = {
  TIMEOUT_MS: 15000,
  TOKEN_KEY: 'sr_admin_token',
  _bouncing: false,
  token() {
    const store = tokenStorage();
    if (!store) return '';
    try { return store.getItem(this.TOKEN_KEY) || ''; } catch (error) { return ''; }
  },
  setToken(value) {
    const store = tokenStorage();
    if (!store) return;
    try {
      if (value && String(value).trim()) store.setItem(this.TOKEN_KEY, String(value).trim());
      else store.removeItem(this.TOKEN_KEY);
    } catch (error) { /* 存储不可用：本次会话内令牌只在内存请求头里生效 */ }
  },
  /* 登录页上的 401 是「密码错」，不是会话过期：不跳转，交给 login.js 展示。 */
  onLoginPage() {
    return /(?:^|\/)login\.html$/.test(window.location.pathname);
  },
  /* 站内绝对路径（含查询/锚点），登录成功后回到这一页。 */
  currentPath() {
    return window.location.pathname + window.location.search + window.location.hash;
  },
  /* 401  bounce：embed 模式由父页面统一跳登录（这里只发过 postMessage）；
     登录页自身与已发起的 bounce 不重复跳转。 */
  toLogin() {
    if (this._bouncing || this.onLoginPage() || isEmbedded()) return;
    this._bouncing = true;
    const next = encodeURIComponent(this.currentPath());
    window.location.href = 'login.html?next=' + next + '&expired=1';
  },
  async req(method, path, body, opts) {
    const { text } = await request(method, path, body, opts);
    try {
      return text ? JSON.parse(text) : {};
    } catch {
      return {};
    }
  },
  async text(method, path, body, opts) {
    const { response, text } = await request(method, path, body, opts);
    return { text, headers: response.headers };
  },
  get(p, o) { return this.req('GET', p, undefined, o); },
  put(p, b, o) { return this.req('PUT', p, b, o); },
  post(p, b, o) { return this.req('POST', p, b, o); },
  /* DELETE 也可以带 JSON body（图/目录删除用 base_revision/base_document_sha256）。 */
  del(p, b, o) { return this.req('DELETE', p, b, o); },
  /* 原始流式 POST：返回未读的 Response 交给页面自己读 SSE（测试对话）。
     与 req() 同鉴权、同 base-path 解析、同 401 处理，但不设超时、不解析
     JSON（流可能持续数分钟）。 */
  async stream(path, body, options) {
    const opts = options || {};
    const headers = { 'Content-Type': 'application/json', ...(opts.headers || {}) };
    const tok = this.token();
    if (tok) headers.Authorization = 'Bearer ' + tok;
    const response = await fetch(adminUrl(path), {
      method: 'POST',
      credentials: 'same-origin',
      headers,
      body: JSON.stringify(body),
      signal: opts.signal,
    });
    if (response.status === 401) {
      this.setToken('');
      notifySessionExpired(401);
      this.toLogin();
    }
    if (!response.ok) {
      const data = await response.json().catch(() => ({}));
      const error = new Error(response.status);
      error.status = response.status;
      /* 数据面错误是 {error:{message}}，管理面是 {detail}；统一抽出人读文本。 */
      error.detail = data.detail || (data.error && data.error.message) || data.error;
      throw error;
    }
    return response;
  },
  /* 邮箱 + 密码换会话 token（成功后落到 localStorage，调用方只管跳页）。 */
  async login(email, password) {
    const data = await this.req('POST', '/admin/login', { email, password });
    if (data && data.token) this.setToken(data.token);
    return data;
  },
  /* 退出：无论服务端是否成功都清掉本地 token；登出接口的 401 不该再弹回登录页。 */
  async logout() {
    try {
      await this.req('POST', '/admin/logout', undefined, { noBounce: true });
    } finally {
      this.setToken('');
    }
  },
  /* 当前身份；user_auth 关闭的旧开放模式返回
     {id:null, email:null, role:"admin", service:true}。 */
  me() { return this.req('GET', '/admin/me'); },
};

async function request(method, path, body, opts) {
  const headers = {};
  if (body !== undefined && body !== null) headers['Content-Type'] = 'application/json';
  const tok = api.token();
  if (tok) headers['Authorization'] = 'Bearer ' + tok;
  /* 管理面请求必须有上限：挂起的慢端点不能冻结画布启动。 */
  const timeoutMs = opts && Number(opts.timeoutMs) > 0
    ? Number(opts.timeoutMs)
    : api.TIMEOUT_MS;
  const controller = typeof AbortController === 'function' ? new AbortController() : null;
  const timer = controller ? setTimeout(() => controller.abort(), timeoutMs) : null;
  try {
    const response = await fetch(adminUrl(path), {
      method,
      credentials: 'same-origin',
      headers: Object.keys(headers).length ? headers : undefined,
      body: body === undefined || body === null ? undefined : JSON.stringify(body),
      signal: controller ? controller.signal : undefined,
    });
    const text = await response.text();
    if (!response.ok) {
      let data = {};
      try {
        data = text ? JSON.parse(text) : {};
      } catch {
        data = { detail: text };
      }
      const error = new Error(response.status);
      error.status = response.status;
      error.detail = data && typeof data === 'object' && 'detail' in data
        ? data.detail
        : text;
      if (response.status === 401) {
        api.setToken('');
        /* noBounce：登出等「清理型」请求的 401 不再弹回登录页。 */
        if (!(opts && opts.noBounce)) api.toLogin();
      }
      notifySessionExpired(response.status);
      throw error;
    }
    return { response, text };
  } catch (cause) {
    if (controller && controller.signal.aborted) {
      const seconds = Math.round(timeoutMs / 1000);
      const error = new Error(typeof tf === 'function'
        ? tf('api.timeout', { seconds: seconds, path: path })
        : 'Request timed out after ' + seconds + 's: ' + path);
      error.status = 0;
      error.timeout = true;
      error.cause = cause;
      throw error;
    }
    throw cause;
  } finally {
    if (timer) clearTimeout(timer);
  }
}

/* FastAPI error detail: a string, or a 422 validation array ([{loc,msg,...}]).
   Always String() before showing it in the DOM. */
function apiErrText(e) {
  const pick = x => {
    if (x == null) return '';
    if (typeof x === 'string') return x;
    if (Array.isArray(x)) return x.map(pick).filter(Boolean).join('; ');
    if (typeof x === 'object') {
      const msg = x.msg || x.detail || x.zh || x.en || '';
      return msg ? String(msg) : JSON.stringify(x);
    }
    return String(x);
  };
  const out = pick(e && e.detail);
  if (out) return out;
  const m = e && e.message != null ? String(e.message) : '';
  return m === '[object Object]' ? JSON.stringify(e) : m;
}

/* Shared helpers used by every page. */
function esc(s) {
  return String(s == null ? '' : s)
    .replace(/[&<>"]/g, c => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;' }[c]));
}
function fmt(x) { return x == null || x === '' ? '—' : Number(x).toFixed(2); }
function fmtTime(ts) {
  if (!ts) return '—';
  const d = new Date(ts);
  if (Number.isNaN(d.getTime())) return String(ts).slice(11, 19) || String(ts);
  return d.toLocaleTimeString([], { hour12: false }) +
    (d.toDateString() === new Date().toDateString() ? '' : ' ' + d.toLocaleDateString());
}
function toast(msg, ms) {
  const d = document.createElement('div');
  d.className = 'toast'; d.textContent = msg;
  document.body.appendChild(d); setTimeout(() => d.remove(), ms || 2200);
}

export { adminUrl, api, apiErrText, consoleHref, consoleUrl, esc, fmt, fmtTime, toast };
