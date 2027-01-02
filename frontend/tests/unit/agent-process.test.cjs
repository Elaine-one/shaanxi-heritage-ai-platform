const test = require('node:test');
const assert = require('node:assert/strict');
const {split, duration, summarizeToolLines,
       isUserFacingCommentary, visibleToolStatuses} =
  require('../../js/components/agent-process.js');

test('only marked tool commentary is folded; final text and Unicode survive', () => {
  const text = '查询🙂完成。最终回答：皮影与历史。';
  const result = split(text, {version: 1, commentary: [{start: 0, end: 6}]});
  assert.equal(result.commentary[0], '查询🙂完成。');
  assert.equal(result.answer, '最终回答：皮影与历史。');
  assert.equal(result.commentary.join('') + result.answer, text);
});
test('invalid, overlapping or unknown ranges keep the entire answer visible', () => {
  for (const commentary of [null, 'bad', [null], [{start: 1, end: 99}], [{start: 3, end: 4}, {start: 0, end: 1}]]) {
    const result = split('正常回答内容', {version: 1, commentary});
    assert.equal(result.answer, '正常回答内容');
    assert.deepEqual(result.commentary, []);
  }
  assert.equal(split('让我介绍皮影的特点', null).answer, '让我介绍皮影的特点');
});
test('repeated tool lines aggregate by name with failure counts, order preserved', () => {
  const entries = [
    {name: 'read_thread_research', label: '查阅资料', status: 'completed'},
    {name: 'read_thread_research', label: '查阅资料', status: 'failed'},
    {name: 'lookup_travel_route', label: '核对交通', status: 'completed'},
    {name: 'read_thread_research', label: '查阅资料', status: 'completed'},
    {name: 'read_working_draft', label: '核对行程安排', status: 'completed'},
  ];
  assert.deepEqual(summarizeToolLines(entries), [
    {name: 'read_thread_research', label: '查阅资料', count: 3, failed: 1},
    {name: 'lookup_travel_route', label: '核对交通', count: 1, failed: 0},
    {name: 'read_working_draft', label: '核对行程安排', count: 1, failed: 0},
  ]);
  assert.deepEqual(summarizeToolLines([]), []);
});
test('different tool names mapping to the same visible label aggregate together', () => {
  const entries = [
    {name: 'replace_itinerary_days', label: '核对行程安排', status: 'completed'},
    {name: 'read_working_draft', label: '核对行程安排', status: 'completed'},
    {name: 'update_activity', label: '核对行程安排', status: 'failed'},
  ];
  assert.deepEqual(summarizeToolLines(entries), [
    {name: 'replace_itinerary_days', label: '核对行程安排', count: 3, failed: 1},
  ]);
});
test('elapsed labels are bounded and do not fabricate a thinking duration', () => {
  assert.equal(duration(543000), '9 分 3 秒');
  assert.equal(duration(-1), '0 秒');
  assert.equal(duration('invalid'), '0 秒');
});
test('english-only process narration is filtered while user-facing commentary survives', () => {
  assert.equal(isUserFacingCommentary('I see the issue — the budget condition was updated.'), false);
  assert.equal(isUserFacingCommentary('Itinerary re-confirmed and saved.'), false);
  assert.equal(isUserFacingCommentary(''), false);
  assert.equal(isUserFacingCommentary('正在核对行程安排'), true);
  assert.equal(isUserFacingCommentary('预算已记入计划，可以生成攻略。'), true);
  assert.equal(isUserFacingCommentary('第1天 西安 → 华阴'), true);
});
test('cached read results are excluded from visible execution counts', () => {
  assert.deepEqual(
    visibleToolStatuses(['completed', 'cached', 'running', 'cached', 'failed']),
    ['completed', 'running', 'failed'],
  );
  assert.deepEqual(visibleToolStatuses(['cached']), []);
  assert.deepEqual(visibleToolStatuses([]), []);
});
