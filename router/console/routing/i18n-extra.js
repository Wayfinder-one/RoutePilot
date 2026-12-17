/* RTCanvas i18n extras · 画布页新增文案（2026-11-27 控制台重构）
   ------------------------------------------------------------------
   在 i18n.js 的共享字典上追加本页自己的键，绝不改共享字典、也不复制已有
   cv.* 文案。registerI18n 会立即按当前语言重绘带 data-i18n* 的 DOM 并通知
   语言监听者，因此本模块可以在 app.js / inspector.js 顶部静态 import 一次
   （ES module 缓存保证只注册一次）。

   命名沿用画布既有 cv.* 前缀；新增键集中在本文件，便于后续清理。 */

import { registerI18n } from '../i18n.js';

export const CANVAS_I18N = {
  zh: {
    /* 页头 */
    'cv.crumbRoot': '智能路由 / 决策组管理',
    'cv.backToList': '返回列表',
    'cv.backToListTitle': '返回决策组管理列表',
    'cv.descriptionPlaceholder': '添加描述，帮助团队理解这组路由规则…',
    'cv.descriptionAria': '决策组描述',
    'cv.savedAt': '已保存 {time}',
    'cv.notSaved': '未保存',
    /* 模型来源与主 KEY 状态（token 目录 / 画布快照） */
    'cv.modelNotice.tokenTitle': '主 KEY 模型暂不可用（只显示当前值，仍可编辑）',
    'cv.modelNotice.refreshFailed': '模型刷新失败，沿用上次列表',
    'cv.modelSource.snapshot': '画布配置',
    'cv.modelSource.current': '当前值',
    'cv.ins.modelCurrentOnly': '当前值（不在主 KEY 目录）',
    'cv.ins.modelRefreshing': '正在刷新模型…',
    'cv.ins.modelSourceHint': '模型选项来自当前主 KEY 的可用模型；画布内嵌但不在列表中的模型只用于查看/移除。',
    'cv.ins.modelUnavailable': '模型 {id} 无法补进运行配置：它不在 token-factory 主 KEY 的可用模型里，或画布里缺少指向 token-factory 的渠道。',
    /* 检查器卡片 */
    'cv.inspectorPill': '{n} 个模型',
    'cv.inspectorClose': '关闭节点编辑',
    /* 路由参数 */
    'cv.treeMissing': '未找到决策组 {id}，已打开默认决策组',
    /* 检查器页签分栏（方案 B · 2026-12-04） */
    'cv.ins.tabLink': '连接',
    'cv.ins.tabBody': '内容',
    'cv.ins.tabAdv': '高级',
    'cv.ins.upstream': '上游连接',
    'cv.ins.downstream': '下游输出',
    'cv.ins.noDownstream': '该节点没有出边',
    'cv.ins.slotUnconnected': '未连接',
    'cv.ins.readonly': '只读信息',
    'cv.ins.nodeType': '节点类型',
    'cv.ins.outPorts': '输出端口',
    'cv.ins.dangerZone': '危险操作',
    'cv.ins.deleteNodeHint': '删除会同时移除 {in} 条入边与 {out} 条出边，下游节点将失去上游来源。',
    'cv.ins.dirty': '{n} 处未保存',
    'cv.ins.clean': '已是最新',
    'cv.ins.applied': '已应用',
    'cv.ins.noChanges': '没有需要应用的修改',
    'cv.ins.revert': '还原',
    'cv.ins.revertTitle': '放弃未提交的修改并重绘',
    'cv.ins.tabDirtyAria': '该页有未保存的修改',
    /* 切换选中时的未保存确认 */
    'cv.confirmInspectorTitle': '放弃未保存的修改？',
    'cv.confirmInspectorBody': '当前节点有未提交的修改，切换选中会丢弃这些修改。',
    'cv.confirmInspectorDiscard': '放弃修改',
    /* 槽位卡片 / 选项折叠 / 复制 / 边与图设置页签 / 陈旧提示 */
    'cv.ins.slotLink': '连接上游',
    'cv.ins.slotUnlink': '断开连线',
    'cv.ins.slotUnlinkAria': '断开 {slot} 的连线',
    'cv.ins.slotNoCondition': '无条件',
    'cv.ins.copyId': '复制',
    'cv.ins.copied': '已复制 {id}',
    'cv.ins.copyFailed': '复制失败，请手动选中复制',
    'cv.ins.locateEdge': '点击定位到这条连线',
    'cv.ins.tabEdgeLink': '两端',
    'cv.ins.tabEdgeBody': '条件',
    'cv.ins.tabGraphLink': '概览',
    'cv.ins.tabGraphBody': '设置',
    'cv.ins.tabGraphAdv': '运行',
    'cv.ins.deleteEdgeHint': '删除这条连线后，上游端口不再连到下游节点。',
    'cv.ins.submittedTabs': '已提交：{tabs}',
    'cv.ins.staleBody': '画布已变更，但你有未提交的修改，面板未刷新。',
    'cv.ins.staleRefresh': '放弃修改并刷新',
    /* 请求事实（request facts）编辑提示：false 的语义必须说清楚 */
    'cv.requestFact.has_tool_history.falseHint': 'false 只表示没有工具历史（没有 role=tool，也没有非空 tool_calls），不代表该请求不是 Agent。',
    /* Agent 请求判断（实验）检查器：只读判定说明 + 实验提示，没有任何配置入口。 */
    'cv.ins.agentExplain': '这是概率语义判断：模型给出「是」的概率，取 argmax 作为答案，0.5 平票确定性取否；它不是插件身份认证。',
    'cv.ins.agentFixed': '判定指令由服务端固定，所有实例共用同一实验版本；这里不提供提示词、选项、判定标准、请求事实、模型或优先级配置。',
  },
  en: {
    'cv.crumbRoot': 'Smart Router / Decisions',
    'cv.backToList': 'Back to list',
    'cv.backToListTitle': 'Back to the decision group list',
    'cv.descriptionPlaceholder': 'Add a description so the team understands these routing rules…',
    'cv.descriptionAria': 'Decision group description',
    'cv.savedAt': 'Saved {time}',
    'cv.notSaved': 'Not saved',
    'cv.modelNotice.tokenTitle': 'Main KEY models are unavailable (showing current values only; still editable)',
    'cv.modelNotice.refreshFailed': 'Model refresh failed; using the last list',
    'cv.modelSource.snapshot': 'Canvas config',
    'cv.modelSource.current': 'Current value',
    'cv.ins.modelCurrentOnly': 'Current value (not in main KEY catalog)',
    'cv.ins.modelRefreshing': 'Refreshing models…',
    'cv.ins.modelSourceHint': "Model options come from the main KEY's available models; embedded models outside that list are view-only and can be removed.",
    'cv.ins.modelUnavailable': 'Model {id} cannot be embedded into the runtime config: it is not in the token-factory main KEY model list, or the canvas has no provider pointing at token-factory.',
    'cv.inspectorPill': '{n} models',
    'cv.inspectorClose': 'Close the node editor',
    'cv.treeMissing': 'Decision group {id} was not found; opened the default group instead',
    /* Inspector tabs (plan B · 2026-12-04) */
    'cv.ins.tabLink': 'Connections',
    'cv.ins.tabBody': 'Content',
    'cv.ins.tabAdv': 'Advanced',
    'cv.ins.upstream': 'Upstream',
    'cv.ins.downstream': 'Downstream',
    'cv.ins.noDownstream': 'No outgoing edges',
    'cv.ins.slotUnconnected': 'Not connected',
    'cv.ins.readonly': 'Read-only',
    'cv.ins.nodeType': 'Node type',
    'cv.ins.outPorts': 'Output ports',
    'cv.ins.dangerZone': 'Danger zone',
    'cv.ins.deleteNodeHint': 'Deleting also removes {in} incoming and {out} outgoing edges; downstream nodes lose their upstream.',
    'cv.ins.dirty': '{n} unsaved changes',
    'cv.ins.clean': 'Up to date',
    'cv.ins.applied': 'Applied',
    'cv.ins.noChanges': 'Nothing to apply',
    'cv.ins.revert': 'Revert',
    'cv.ins.revertTitle': 'Discard unsubmitted edits and repaint',
    'cv.ins.tabDirtyAria': 'This tab has unsaved changes',
    /* Unsaved-changes confirm when switching selection */
    'cv.confirmInspectorTitle': 'Discard unsaved changes?',
    'cv.confirmInspectorBody': 'This node has unsubmitted edits; switching selection discards them.',
    'cv.confirmInspectorDiscard': 'Discard changes',
    /* Slot cards / option collapse / copy / edge & graph tabs / stale banner */
    'cv.ins.slotLink': 'Connect upstream',
    'cv.ins.slotUnlink': 'Disconnect',
    'cv.ins.slotUnlinkAria': 'Disconnect {slot}',
    'cv.ins.slotNoCondition': 'No condition',
    'cv.ins.copyId': 'Copy',
    'cv.ins.copied': 'Copied {id}',
    'cv.ins.copyFailed': 'Copy failed; select and copy manually',
    'cv.ins.locateEdge': 'Click to locate this edge',
    'cv.ins.tabEdgeLink': 'Endpoints',
    'cv.ins.tabEdgeBody': 'Condition',
    'cv.ins.tabGraphLink': 'Overview',
    'cv.ins.tabGraphBody': 'Settings',
    'cv.ins.tabGraphAdv': 'Runtime',
    'cv.ins.deleteEdgeHint': 'Deleting this edge disconnects the upstream port from the downstream node.',
    'cv.ins.submittedTabs': 'Submitted: {tabs}',
    'cv.ins.staleBody': 'The canvas changed while you have unsubmitted edits; the panel was not refreshed.',
    'cv.ins.staleRefresh': 'Discard and refresh',
    /* Request fact editor hint: the meaning of false must stay explicit */
    'cv.requestFact.has_tool_history.falseHint': 'false only means there is no tool history (no role=tool and no non-empty tool_calls); it does not mean the request is not an Agent request.',
    /* Agent check (experimental) inspector: read-only explanation, no configuration */
    'cv.ins.agentExplain': 'Probability semantics: the model returns the probability of "yes", argmax picks the answer, and a 0.5 tie deterministically picks no. This is not plugin identity authentication.',
    'cv.ins.agentFixed': 'The judgment instruction is server-owned and every instance shares the same experimental version; no prompt, options, criteria, request facts, model or priority editing is offered here.',
  }
};

registerI18n(CANVAS_I18N);
