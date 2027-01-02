'use strict';
const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');

const root = path.resolve(__dirname, '../../..');
const fmt = require('../../js/shared/conversation-format.js');

test('formatTime keeps invalid values readable and formats valid timestamps', () => {
  assert.equal(fmt.formatTime(null), '时间未知');
  assert.equal(fmt.formatTime('not-a-date'), '刚刚');
  assert.equal(fmt.formatTime(undefined), '刚刚');
  assert.notEqual(fmt.formatTime('2026-12-23T08:00:00Z'), '刚刚');
});

test('skipPersistedDeltaPrefix trims by Unicode code point', () => {
  const first = fmt.skipPersistedDeltaPrefix('你🙂', 3);
  assert.deepEqual({ ...first }, { text: '', remaining: 1 });
  const second = fmt.skipPersistedDeltaPrefix('好，继续', first.remaining);
  assert.deepEqual({ ...second }, { text: '，继续', remaining: 0 });
  assert.equal(fmt.skipPersistedDeltaPrefix('abc', -2).text, 'abc');
});

test('rememberTranscriptOutputEnds keeps max output_end per run', () => {
  const offsets = new Map();
  fmt.rememberTranscriptOutputEnds([
    { run_id: 'run-a', provenance: { kind: 'visible_output', output_end: 2 } },
    { run_id: 'run-a', provenance: { kind: 'visible_output', output_end: 5 } },
    { run_id: 'run-b', provenance: { kind: 'interaction_question', output_end: 7 } },
    { run_id: 'run-c', provenance: { kind: 'visible_output', output_end: -1 } },
  ], offsets);
  assert.equal(offsets.get('run-a'), 5);
  assert.equal(offsets.get('run-b'), 7);
  assert.equal(offsets.has('run-c'), false);
});

test('formatThinkingDuration renders second/minute boundaries', () => {
  assert.equal(fmt.formatThinkingDuration(0), '');
  assert.equal(fmt.formatThinkingDuration(-5), '');
  assert.equal(fmt.formatThinkingDuration(999), '1 秒');
  assert.equal(fmt.formatThinkingDuration(59400), '59 秒');
  assert.equal(fmt.formatThinkingDuration(60000), '1 分 0 秒');
  assert.equal(fmt.formatThinkingDuration('bad'), '');
});

test('createFetchRunStatus retries boundedly through injected request', async () => {
  let calls = 0;
  const fetchStatus = fmt.createFetchRunStatus(async (url) => {
    calls += 1;
    assert.equal(url, '/runs/run%2F1');
    if (calls === 1) throw new Error('temporary');
    return { json: async () => ({ status: 'waiting_for_user' }) };
  }, { attempts: 2, delayMs: 0 });
  assert.equal(await fetchStatus('run/1'), 'waiting_for_user');
  assert.equal(calls, 2);

  let failCalls = 0;
  const failing = fmt.createFetchRunStatus(async () => {
    failCalls += 1;
    return { json: async () => ({ status: 42 }) };
  }, { attempts: 2, delayMs: 0 });
  assert.equal(await failing('run-x'), null);
  assert.equal(failCalls, 2);
});

test('both conversation pages load the shared format module before their page script', () => {
  for (const [htmlPath, scriptName] of [
    ['frontend/pages/agent-workbench.html', 'js/pages/agent-workbench.js'],
    ['frontend/pages/profile.html', 'js/pages/user/compact-planning.js'],
  ]) {
    const html = fs.readFileSync(path.join(root, htmlPath), 'utf8');
    const sharedAt = html.indexOf('js/shared/conversation-format.js?v=');
    const pageAt = html.indexOf(`${scriptName}?v=`);
    assert.ok(sharedAt !== -1, `${htmlPath} must load conversation-format.js`);
    assert.ok(pageAt !== -1, `${htmlPath} must load ${scriptName}`);
    assert.ok(sharedAt < pageAt, `${htmlPath} must load shared format before page script`);
  }
});
