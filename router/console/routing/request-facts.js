/* RTConsole · 请求事实展示注册表（规格 Task 7）
   ------------------------------------------------------------------
   请求事实（request facts）是数据面从原始 Chat 请求里提取的不可变布尔值，
   Core 用 `{type:"condition", source:"request", fact:"<id>"}` 对它们求值。
   本模块只放**展示元数据**：画布节点、检查器下拉、试算控制与日志共用同一份
   定义，新增一种事实只需在这里追加一条，前端不需要任何 per-fact 分支。

   注意语义（全局约束）：`has_tool_history=true` 表示请求消息里存在
   `role == "tool"`，或某条消息带非空 `tool_calls` 列表；false 只表示“没有
   工具历史”，**不代表**该请求不是 Agent 请求。文案必须说清楚这两点。

   本文件不访问 DOM、不读取当前语言：文案只给 i18n key，由页面翻译。 */

export const REQUEST_FACT_DEFINITIONS = Object.freeze([
  Object.freeze({
    id: 'has_tool_history',
    titleKey: 'cv.requestFact.has_tool_history',
    descriptionKey: 'cv.requestFact.has_tool_history.desc',
    falseHintKey: 'cv.requestFact.has_tool_history.falseHint',
    icon: 'tool',
  }),
]);

export const REQUEST_FACT_IDS = Object.freeze(
  REQUEST_FACT_DEFINITIONS.map(item => item.id));

export function requestFactDefinition(id) {
  return REQUEST_FACT_DEFINITIONS.find(item => item.id === id) || null;
}

/* 控制台 UI 输入（试算复选框 / 持久化回放快照）→ 完整事实向量。
   注意：本函数只做**展示层归一化**（缺省即 false）；Core 与真实数据面 DTO
   解析读取严格 DTO，绝不调用它，也不会接受缺省/部分事实。 */
export function completeRequestFacts(values) {
  return Object.fromEntries(REQUEST_FACT_DEFINITIONS.map(definition => [
    definition.id, !!(values && values[definition.id] === true),
  ]));
}
