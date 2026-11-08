/* 批量答案展示合并（真实生产模块 shared/transcript-merge.js）。
 *
 * 真机回归（2026-11-01）：批量卡每题答案在 Transcript 里是独立 user 消息，
 * 现场一条、刷新后 N 条。合并逻辑此前内联在页面闭包里、零测试覆盖。
 */
'use strict';
const test = require('node:test');
const assert = require('node:assert');
const merge = require('../../js/shared/transcript-merge.js');

function answer(interactionId, text, extra) {
  return Object.assign({
    role: 'user',
    content: text,
    provenance: { kind: 'interaction_answer', interaction_id: interactionId },
  }, extra || {});
}

test('同一次批量交互的多条答案合并成一条，文本用顿号连接', () => {
  const merged = merge.mergeInteractionAnswers([
    answer('i-1', '西安市雁塔区'),
    answer('i-1', '一个星期'),
    answer('i-1', '自驾'),
    answer('i-1', '3'),
  ]);
  assert.strictEqual(merged.length, 1);
  assert.strictEqual(merged[0].content, '西安市雁塔区、一个星期、自驾、3');
  // 保留首条的 provenance，后续渲染仍能识别这是交互答案
  assert.strictEqual(merged[0].provenance.interaction_id, 'i-1');
});

test('不同交互各自合并，不跨批混并', () => {
  const merged = merge.mergeInteractionAnswers([
    answer('i-1', '西安'),
    answer('i-2', '延安'),
    answer('i-1', '3 天'),
  ]);
  assert.deepStrictEqual(merged.map(item => item.content), ['西安、3 天', '延安']);
});

test('单题卡（一条答案）原样保留，不产生多余分隔', () => {
  const merged = merge.mergeInteractionAnswers([answer('i-9', '西安市')]);
  assert.strictEqual(merged.length, 1);
  assert.strictEqual(merged[0].content, '西安市');
});

test('普通消息与缺 provenance 的旧数据不参与合并', () => {
  const messages = [
    { role: 'user', content: '帮我安排一下' },
    { role: 'assistant', content: '好的' },
    { role: 'user', content: '旧数据', provenance: { kind: 'interaction_answer' } },
    answer('i-3', '宝鸡'),
    answer('i-3', '5 天'),
  ];
  const merged = merge.mergeInteractionAnswers(messages);
  assert.strictEqual(merged.length, 4);
  assert.strictEqual(merged[2].content, '旧数据');       // interaction_id 缺失 → 不合并
  assert.strictEqual(merged[3].content, '宝鸡、5 天');
});

test('答案自身含顿号时按题目顺序拼接（边界可复现）', () => {
  const merged = merge.mergeInteractionAnswers([
    answer('i-4', '兵马俑、大雁塔'),
    answer('i-4', '3 天'),
  ]);
  assert.strictEqual(merged[0].content, '兵马俑、大雁塔、3 天');
});

test('空内容答案被跳过而不是产生连续顿号', () => {
  const merged = merge.mergeInteractionAnswers([
    answer('i-5', '西安'),
    answer('i-5', '   '),
    answer('i-5', '自驾'),
  ]);
  assert.strictEqual(merged[0].content, '西安、自驾');
});

test('重复调用幂等：对已合并结果再合并不变', () => {
  const once = merge.mergeInteractionAnswers([
    answer('i-6', 'A'), answer('i-6', 'B'),
  ]);
  const twice = merge.mergeInteractionAnswers(once);
  assert.strictEqual(twice[0].content, 'A、B');
});

test('逐题答案映射作用于合并前消息：question_id 逐题可查', () => {
  // 回归锁（真机 2026-11-08）：合并展示只保留首条 question_id，若在
  // 合并后的消息上建映射，四题答案会全部挂到第一题。
  const raw = [
    answer('i-1', '西安市'),
    answer('i-1', '一个星期'),
    answer('i-1', '紧凑'),
  ].map((m, i) => Object.assign(m, {
    provenance: { kind: 'interaction_answer', interaction_id: 'i-1',
                  question_id: ['departure', 'days', 'style'][i] },
  }));
  const byQuestion = merge.collectAnswersByQuestion(raw);
  assert.strictEqual(byQuestion.get('i-1').get('departure'), '西安市');
  assert.strictEqual(byQuestion.get('i-1').get('days'), '一个星期');
  assert.strictEqual(byQuestion.get('i-1').get('style'), '紧凑');
  // 对照：在合并后的消息上建映射只会拿到首条 question_id。
  const merged = merge.mergeInteractionAnswers(raw);
  assert.strictEqual(merged.length, 1);
  assert.strictEqual(merged[0].provenance.question_id, 'departure');
  assert.notStrictEqual(merged[0].provenance.question_id, 'style');
  // 无 question_id 的旧记录按空键聚合，不丢答案。
  const legacy = [answer('i-2', '西安市')];
  assert.strictEqual(
    merge.collectAnswersByQuestion(legacy).get('i-2').get(''), '西安市');
});
