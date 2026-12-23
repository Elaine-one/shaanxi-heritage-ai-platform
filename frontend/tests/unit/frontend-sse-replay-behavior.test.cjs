// Run with: node --test frontend/tests/unit/frontend-sse-replay-behavior.test.cjs
// Exercises the shared conversation format helpers and both page load orders without a browser/API.
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const test = require('node:test');

const root = path.resolve(__dirname, '../../..');
const shared = require(path.join(root, 'frontend/js/shared/conversation-format.js'));

test('resumed SSE skips persisted prefix across deltas by code point', () => {
  const skip = shared.skipPersistedDeltaPrefix;
  let remaining = 3; // Python len("你🙂好") == 3; JS UTF-16 length would be 4.
  const first = skip('你🙂', remaining);
  assert.deepEqual({ text: first.text, remaining: first.remaining }, { text: '', remaining: 1 });
  const second = skip('好，继续', first.remaining);
  assert.deepEqual({ text: second.text, remaining: second.remaining }, { text: '，继续', remaining: 0 });

  // Only the persisted prefix is skipped; identical subsequent output is real.
  const repeated = skip('你🙂好', second.remaining);
  assert.deepEqual({ text: repeated.text, remaining: repeated.remaining }, { text: '你🙂好', remaining: 0 });
});

test('obtains replay offset from transcript message provenance', () => {
  const offsets = new Map();
  shared.rememberTranscriptOutputEnds([
    { run_id: 'run-a', provenance: { kind: 'visible_output', output_end: 2 } },
    { run_id: 'run-a', provenance: { kind: 'visible_output', output_end: 5 } },
    { run_id: 'run-b', provenance: { kind: 'interaction_question', output_end: 7 } },
    { run_id: 'run-c', provenance: { kind: 'visible_output' } },
  ], offsets);
  assert.equal(offsets.get('run-a'), 5);
  assert.equal(offsets.get('run-b'), 7);
  assert.equal(offsets.has('run-c'), false);
});

test('both page scripts load the shared module before their page script', () => {
  for (const [relative, pageScript] of [
    ['frontend/pages/agent-workbench.html', 'js/pages/agent-workbench.js'],
    ['frontend/pages/profile.html', 'js/pages/user/compact-planning.js'],
  ]) {
    const source = fs.readFileSync(path.join(root, relative), 'utf8');
    const sharedAt = source.indexOf('js/shared/conversation-format.js?v=');
    const pageAt = source.indexOf(`${pageScript}?v=`);
    assert.ok(sharedAt !== -1 && pageAt !== -1 && sharedAt < pageAt, relative);
  }
});
