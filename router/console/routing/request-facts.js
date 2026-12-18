/* RTConsole · 试算 DTO 的严格请求事实向量（v7 收口）
   ------------------------------------------------------------------
   请求事实条件已下线（v7）：condition source 只有 text/periods，节点字段
   不再包含 fact，画布/检查器/节点库都没有任何事实编辑或展示入口。

   但 request_facts 并没有消失：严格 /admin/try DTO 仍要求它是完整成员
   （缺失 → 422 request_facts_required；非法 → 422 invalid_request_facts），
   决策事件（schema 5/6）也把它作为请求溯源原样携带。控制台不再采集事实，
   因此每次试算固定发送这里生成的中性（全 false）完整向量。

   注册表镜像后端 router/routing/request_facts.REQUEST_FACT_KEYS（唯一事实
   来源）；本模块不访问 DOM、不读全局语言。 */

export const REQUEST_FACT_IDS = Object.freeze(['has_tool_history']);

/* 中性完整事实向量：所有注册事实均为 false。每次调用返回新对象，
   调用方可以安全持有/修改返回值。 */
export function neutralRequestFacts() {
  return Object.fromEntries(REQUEST_FACT_IDS.map(id => [id, false]));
}
