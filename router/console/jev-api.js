/* 决策服务目录数据层（spec §4.2/§6）：全部经 Console 的显式 Core 代理。
   ------------------------------------------------------------------
   本模块只依赖 api.js（与 jev-form.js 的非密钥载荷构造），被决策服务页复用：
   列表页（jev.html → jev-list.js）与配置页（jev-detail.html → jev-detail.js）
   各自装配视图并 re-export 本模块。依赖单向
   （页面 → jev-api.js），数据层不 import 任何视图，因此没有循环依赖。

   目录是 Core PVC 的 `jev-services.json`（GET /admin/jev 返回 services +
   revision），Console 保持无持久状态。写请求只带非密钥字段：
   `base_url` 由 Core 生成，`key_env`/`api_key`/`Authorization` 永不发送。
   ------------------------------------------------------------------ */
import { api } from './api.js';
import { nonSecretServiceBody } from './jev-form.js';

/* 单次草稿测试可能跑满 120s 超时；管理面默认 15s 超时不能中途掐断。 */
const TEST_TIMEOUT_MS = 130000;

export async function listServices() {
  const body = await api.get('/admin/jev');
  return {
    services: Array.isArray(body.services) ? body.services : [],
    revision: String(body.revision || ''),
  };
}

export function createService(service, revision) {
  return api.post('/admin/jev', {
    service: nonSecretServiceBody(service), base_revision: revision,
  });
}

/* ``confirmation`` 是 409 影响确认返回的 ``{revision, graphs}``：
   ``graphs`` 已按后端要求投影成 ``{id: document_sha256}``。确认请求沿用**保存时**
   的 revision 与基线，绝不重新读取后静默接受新版本。 */
export function updateService(id, service, revision, confirmation = null) {
  return api.put('/admin/jev/' + encodeURIComponent(id), {
    service: nonSecretServiceBody(service),
    base_revision: revision,
    impact_confirmed: !!confirmation,
    graph_base_documents: confirmation ? confirmation.graphs : {},
  });
}

export function deleteService(id, revision) {
  return api.del('/admin/jev/' + encodeURIComponent(id), { base_revision: revision });
}

export function testService(service, text) {
  return api.post('/admin/jev/test', {
    service: nonSecretServiceBody(service),
    text: String(text == null ? '' : text),
  }, { timeoutMs: TEST_TIMEOUT_MS });
}

export function impactOf(id) {
  return api.get('/admin/jev/' + encodeURIComponent(id) + '/impact');
}
