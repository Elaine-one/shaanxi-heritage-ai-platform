// Run with: node --test Agent/tests/contract/frontend_sse_replay_behavior.test.js
// Exercises the production helper from both page scripts without a browser/API.
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const test = require('node:test');

const root = path.resolve(__dirname, '../../..');
const sources = [
  'frontend/js/pages/agent-workbench.js',
  'frontend/js/pages/user/compact-planning.js',
];

function extractFunction(source, name) {
  const marker = `function ${name}(`;
  const start = source.indexOf(marker);
  assert.notEqual(start, -1, `${name} must exist`);
  const open = source.indexOf('{', start);
  let depth = 0;
  let quote = null;
  let escaped = false;
  for (let i = open; i < source.length; i += 1) {
    const char = source[i];
    if (quote) {
      if (escaped) escaped = false;
      else if (char === '\\') escaped = true;
      else if (char === quote) quote = null;
      continue;
    }
    if (char === '"' || char === "'" || char === '`') { quote = char; continue; }
    if (char === '{') depth += 1;
    if (char === '}' && --depth === 0) return source.slice(start, i + 1);
  }
  throw new Error(`Unclosed function: ${name}`);
}

for (const relative of sources) {
  test(`${relative}: resumed SSE skips persisted prefix across deltas by code point`, () => {
    const source = fs.readFileSync(path.join(root, relative), 'utf8');
    const code = extractFunction(source, 'skipPersistedDeltaPrefix');
    const skip = vm.runInNewContext(`(${code})`);
    let remaining = 3; // Python len("你🙂好") == 3; JS UTF-16 length would be 4.
    const first = skip('你🙂', remaining);
    assert.deepEqual({ text: first.text, remaining: first.remaining }, { text: '', remaining: 1 });
    const second = skip('好，继续', first.remaining);
    assert.deepEqual({ text: second.text, remaining: second.remaining }, { text: '，继续', remaining: 0 });

    // Only the persisted prefix is skipped; identical subsequent output is real.
    const repeated = skip('你🙂好', second.remaining);
    assert.deepEqual({ text: repeated.text, remaining: repeated.remaining }, { text: '你🙂好', remaining: 0 });
  });

  test(`${relative}: obtains replay offset from transcript message provenance`, () => {
    const source = fs.readFileSync(path.join(root, relative), 'utf8');
    const code = extractFunction(source, 'rememberTranscriptOutputEnds');
    const remember = vm.runInNewContext(`(${code})`);
    const offsets = new Map();
    remember([
      { run_id: 'run-a', provenance: { kind: 'visible_output', output_end: 2 } },
      { run_id: 'run-a', provenance: { kind: 'visible_output', output_end: 5 } },
      { run_id: 'run-b', provenance: { kind: 'interaction_question', output_end: 7 } },
      { run_id: 'run-c', provenance: { kind: 'visible_output' } },
    ], offsets);
    assert.equal(offsets.get('run-a'), 5);
    assert.equal(offsets.get('run-b'), 7);
    assert.equal(offsets.has('run-c'), false);
  });
}
