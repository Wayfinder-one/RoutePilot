import test from 'node:test';
import assert from 'node:assert/strict';
import {
  NODE_LIBRARY_GROUPS,
  NODE_LIBRARY_ITEMS,
  createLibraryNode,
  libraryItem,
  validateLibraryRegistry,
} from '../router/console/routing/node-library.js';
import * as RTGraph from '../router/console/routing/graph.js';
import { t, setLang } from '../router/console/i18n.js';

/* 节点库文案是验收文本（spec §1 / §8.1 的强制中文值）：显式钉住语言，
   避免其它用例的 setLang 影响本文件的逐字断言。 */
setLang('zh');

const context = {
  id: 'node-1', position: { x: 10, y: 20 }, firstPeriod: 'peak',
  defaultModel: 'fast', reasoning: null, priority: 7,
  defaults: {
    questionChoice: 'choose', optionA: 'A', optionB: 'B',
    capabilityA: 'a', capabilityB: 'b', questionNoul: 'yes/no',
    questionScore: 'score', keyword: 'keyword',
  },
};

test('registry is unique and covers every existing node kind', () => {
  assert.equal(validateLibraryRegistry(), true);
  assert.equal(new Set(NODE_LIBRARY_ITEMS.map(item => item.kind)).size,
    NODE_LIBRARY_ITEMS.length);
  for (const kind of ['question-choice', 'question-noul', 'question-score',
      'logic-and', 'logic-or', 'condition-text', 'condition-periods', 'target']) {
    assert.ok(createLibraryNode(kind, context), kind);
  }
});

/* ── v7 收口：请求事实条件已下线 ─────────────────────────────────────
   节点库不得再产出 source=request / fact 节点；条件 source 是封闭枚举
   （text / periods），与 Python router/routing/graph/model.py 一致。 */
test('the node library has no request-fact condition items', () => {
  for (const item of NODE_LIBRARY_ITEMS) {
    assert.ok(!/^condition\.request/.test(item.kind),
      'the library still registers a request-fact item: ' + item.kind);
    const node = createLibraryNode(item.kind, context);
    if (node.type === 'condition') {
      assert.ok(['text', 'periods'].indexOf(node.source) >= 0,
        'the library grew a condition outside the v7 source enum: ' + node.source);
      assert.equal(Object.prototype.hasOwnProperty.call(node, 'fact'), false,
        'the library grew a fact field on a condition node');
    }
  }
});

 test('unknown kind fails explicitly', () => {
   assert.throws(() => createLibraryNode('question-nonexistent', context),
     /unknown node library kind/);
 });

/* ── Task 4 · Agent 请求判断（实验）：注册表条目与工厂输出 ──────────────
   条目只产出契约字段（id / type / question_type / position）：没有模型目标、
   没有 instructions，也没有 options / criteria（spec §4.1 / §8.1）。 */

test('Agent library item has exact copy and creates no target configuration', () => {
  const item = libraryItem('question-agent');
  assert.equal(item.quick, true);
  assert.equal(t(item.labelKey), 'Agent 请求判断（实验）');
  assert.equal(t(item.descKey), '判断是否是 agent 请求（实验）');
  assert.deepEqual(createLibraryNode('question-agent', {
    id: 'q-agent', position: { x: 20, y: 30 }, defaults: {},
  }), {
    id: 'q-agent', type: 'question', question_type: 'agent',
    position: { x: 20, y: 30 },
  });
});
