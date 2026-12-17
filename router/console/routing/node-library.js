/* RTConsole · 节点库注册表（规格 Task 7）
   ------------------------------------------------------------------
   节点库是**有序注册表**驱动：分组顺序 = 问题 → 运算符 → 请求条件 → 模型；
   每个条目带完整的展示元数据（kind / idPrefix / icon / labelKey / descKey /
   quick）与一个纯数据工厂 create(context)。画布（app.js）只负责：

     · 组装 context（唯一 id、画布坐标、当前语言下的默认值、画布内嵌模型）；
     · 把 create(context) 的返回值挂进草稿图。

   新增节点种类 = 在这里加一条 item；新增请求事实 = 在 request-facts.js 加
   一条定义（请求条件条目自动生成），画布装配不需要任何 per-fact / per-kind
   分支。quick 也改为显式元数据：只有能从布尔输出端口快速创建的种类才是 true。

   本文件不访问 DOM、不读全局语言：所有本地化默认值由 context.defaults 注入，
   工厂返回的只是草稿图里的普通 JSON 节点。 */

/* 一条节点库条目。idPrefix 默认等于 kind（与历史节点 id 完全一致），
   请求条件条目的 idPrefix 形如 condition-request-<fact>。 */
function nodeItem(kind, options) {
  return Object.freeze({
    kind,
    idPrefix: options.idPrefix || kind,
    icon: options.icon,
    labelKey: options.labelKey,
    descKey: options.descKey,
    quick: options.quick,
    create: options.create,
  });
}

export const NODE_LIBRARY_GROUPS = Object.freeze([
  Object.freeze({
    id: 'question',
    tone: 'question',
    labelKey: 'cv.group.question',
    items: Object.freeze([
      nodeItem('question-choice', {
        icon: 'question',
        labelKey: 'cv.node.question-choice',
        descKey: 'cv.desc.question-choice',
        quick: true,
        create: context => ({
          id: context.id,
          type: 'question',
          question_type: 'choice',
          instructions: context.defaults.questionChoice,
          options: [
            { key: 'a', label: context.defaults.optionA, capability: context.defaults.capabilityA },
            { key: 'b', label: context.defaults.optionB, capability: context.defaults.capabilityB },
          ],
          position: context.position,
        }),
      }),
      nodeItem('question-noul', {
        icon: 'question',
        labelKey: 'cv.node.question-noul',
        descKey: 'cv.desc.question-noul',
        quick: true,
        create: context => ({
          id: context.id,
          type: 'question',
          question_type: 'noul',
          instructions: context.defaults.questionNoul,
          position: context.position,
        }),
      }),
      /* Agent 请求判断（实验，spec §8.1）：判定指令由服务端固定，工厂只产出
         契约字段——没有 instructions / options / criteria，也没有任何模型目标。
         展示名来自 cv.name.question.agent，用户自定义标题走通用 title 字段。 */
      nodeItem('question-agent', {
        icon: 'question',
        labelKey: 'cv.node.question-agent',
        descKey: 'cv.desc.question-agent',
        quick: true,
        create: context => ({
          id: context.id,
          type: 'question',
          question_type: 'agent',
          position: context.position,
        }),
      }),
      nodeItem('question-score', {
        icon: 'question',
        labelKey: 'cv.node.question-score',
        descKey: 'cv.desc.question-score',
        quick: true,
        create: context => ({
          id: context.id,
          type: 'question',
          question_type: 'score',
          instructions: context.defaults.questionScore,
          criteria: [1, 5, 7.5, 10],
          position: context.position,
        }),
      }),
    ]),
  }),
  Object.freeze({
    id: 'logic',
    tone: 'logic',
    labelKey: 'cv.group.logic',
    items: Object.freeze([
      nodeItem('logic-and', {
        icon: 'logic',
        labelKey: 'cv.node.logic-and',
        descKey: 'cv.desc.logic-and',
        quick: true,
        create: context => ({
          id: context.id,
          type: 'logic',
          operator: 'and',
          position: context.position,
        }),
      }),
      nodeItem('logic-or', {
        icon: 'logic',
        labelKey: 'cv.node.logic-or',
        descKey: 'cv.desc.logic-or',
        quick: true,
        create: context => ({
          id: context.id,
          type: 'logic',
          operator: 'or',
          position: context.position,
        }),
      }),
    ]),
  }),
  Object.freeze({
    id: 'condition',
    tone: 'condition',
    labelKey: 'cv.group.condition',
    /* 文本 / 时段的入槽是布尔槽位；请求条件靠 source + fact 求值。 */
    items: Object.freeze([
      nodeItem('condition-text', {
        icon: 'condition',
        labelKey: 'cv.node.condition-text',
        descKey: 'cv.desc.condition-text',
        quick: false,
        create: context => ({
          id: context.id,
          type: 'condition',
          source: 'text',
          contains_any: [context.defaults.keyword],
          position: context.position,
        }),
      }),
      nodeItem('condition-periods', {
        icon: 'condition',
        labelKey: 'cv.node.condition-periods',
        descKey: 'cv.desc.condition-periods',
        quick: false,
        create: context => ({
          id: context.id,
          type: 'condition',
          source: 'periods',
          periods: [context.firstPeriod],
          position: context.position,
        }),
      }),
    ]),
  }),
  Object.freeze({
    id: 'target',
    tone: 'target',
    labelKey: 'cv.group.target',
    items: Object.freeze([
      nodeItem('target', {
        icon: 'target',
        labelKey: 'cv.node.target',
        descKey: 'cv.desc.target',
        quick: true,
        create: context => {
          const model = { model: context.defaultModel };
          /* reasoning 只在当前模型声明了可用档位时才出现；未声明时整键省略，
             与检查器「按上游默认透传」的语义一致。 */
          if (context.reasoning) model.reasoning = context.reasoning;
          return {
            id: context.id,
            type: 'target',
            models: [model],
            priority: context.priority,
            position: context.position,
          };
        },
      }),
    ]),
  }),
]);

/* 扁平条目表（分组顺序保持一致）：快速创建按 item.quick 过滤，查找走 Map。 */
export const NODE_LIBRARY_ITEMS = Object.freeze(
  NODE_LIBRARY_GROUPS.reduce((all, group) => all.concat(group.items), []));

const LIBRARY_INDEX = new Map();
NODE_LIBRARY_ITEMS.forEach(item => {
  if (!LIBRARY_INDEX.has(item.kind)) LIBRARY_INDEX.set(item.kind, item);
});

export function libraryItem(kind) {
  return LIBRARY_INDEX.get(kind) || null;
}

export function createLibraryNode(kind, context) {
  const item = libraryItem(kind);
  if (!item) throw new Error(`unknown node library kind: ${kind}`);
  return item.create(context);
}

/* 注册表自检：重复 kind、缺工厂 / 文案 / 图标 / idPrefix、条目不属于任何分组、
   quick 非布尔都视为注册表损坏。返回 true；损坏时抛错（导入期即可发现）。 */
export function validateLibraryRegistry() {
  const grouped = new Set();
  const kinds = new Set();
  NODE_LIBRARY_GROUPS.forEach(group => {
    if (!group || typeof group !== 'object') {
      throw new Error('node library group is not an object');
    }
    if (!group.id) throw new Error('node library group is missing an id');
    if (!group.labelKey) throw new Error(`node library group ${group.id} is missing labelKey`);
    if (!Array.isArray(group.items) || !group.items.length) {
      throw new Error(`node library group ${group.id} has no items`);
    }
    group.items.forEach(item => {
      if (!item || typeof item !== 'object') {
        throw new Error(`node library group ${group.id} contains a non-object item`);
      }
      if (!item.kind) throw new Error(`node library item in group ${group.id} is missing kind`);
      if (kinds.has(item.kind)) throw new Error(`duplicate node library kind: ${item.kind}`);
      kinds.add(item.kind);
      if (grouped.has(item)) {
        throw new Error(`node library item ${item.kind} belongs to more than one group`);
      }
      grouped.add(item);
      if (!item.idPrefix) throw new Error(`node library item ${item.kind} is missing idPrefix`);
      if (!item.icon) throw new Error(`node library item ${item.kind} is missing icon`);
      if (!item.labelKey) throw new Error(`node library item ${item.kind} is missing labelKey`);
      if (!item.descKey) throw new Error(`node library item ${item.kind} is missing descKey`);
      if (typeof item.quick !== 'boolean') {
        throw new Error(`node library item ${item.kind} quick must be a boolean`);
      }
      if (typeof item.create !== 'function') {
        throw new Error(`node library item ${item.kind} is missing create`);
      }
    });
  });
  NODE_LIBRARY_ITEMS.forEach(item => {
    if (!grouped.has(item)) throw new Error(`node library item ${item.kind} is missing a group`);
  });
  if (LIBRARY_INDEX.size !== NODE_LIBRARY_ITEMS.length) {
    throw new Error('node library index does not cover every registry item');
  }
  return true;
}

/* 导入期自检：注册表损坏（重复 kind / 缺字段 / 条目游离）立刻抛错，
   而不是等到画布渲染时才暴露。 */
validateLibraryRegistry();
