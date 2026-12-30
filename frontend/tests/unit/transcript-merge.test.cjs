/* 批量答案展示合并（真实生产模块 shared/transcript-merge.js）。
 *
 * 每题答案在转录中单独保存，刷新后应合并为与现场一致的用户消息。
 */
'use strict';
const test = require('node:test');
const assert = require('node:assert');
const merge = require('../../js/shared/transcript-merge.js');

test('同轮终态正文替代流式副本，即使归档正文与增量拼接内容不同', () => {
  for (const run_status of ['completed', 'failed', 'cancelled']) {
    const messages = [{ role: 'assistant', content: '正式答复', run_id: 'r',
      provenance: { kind: 'visible_output', run_status } }];
    assert.equal(merge.streamPlacement(messages, 'r'), -1);
    assert.equal(merge.streamPlacement(messages, 'other'), 1);
  }
});

test('未落库的部分正文保留在原轮，挂起前言、问题和失败通知不替代正文', () => {
  const messages = [
    { role: 'assistant', run_id: 'r', provenance: { kind: 'visible_output', run_status: 'waiting_for_user' } },
    { role: 'assistant', run_id: 'r', provenance: { kind: 'interaction_question' } },
    { role: 'user', run_id: 'r', provenance: { kind: 'interaction_answer' } },
    { role: 'system', run_id: 'r', provenance: { kind: 'run_failure', run_status: 'failed' } },
    { role: 'user', run_id: 'next' },
  ];
  assert.equal(merge.streamPlacement(messages, 'r'), 4);
  assert.equal(merge.streamPlacement([], 'r'), 0);
});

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
  // 合并消息只保留首个 question_id，须在合并前逐题建立答案映射。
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
