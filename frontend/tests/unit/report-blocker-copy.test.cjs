/* 报告卡 blocker 只呈现用户向 message；next_step 是模型内部指令，不得进 DOM。 */
'use strict';
const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const root = path.resolve(__dirname, '../../..');
const source = fs.readFileSync(
  path.join(root, 'frontend/js/pages/agent-workbench.js'), 'utf8');

function scanQuote(char, state) {
  if (state.quote) {
    if (state.escaped) state.escaped = false;
    else if (char === '\\') state.escaped = true;
    else if (char === state.quote) state.quote = null;
    return true;
  }
  if (char === '"' || char === "'" || char === '`') { state.quote = char; return true; }
  return false;
}

function extractFunction(source, name) {
  const marker = `function ${name}(`;
  const start = source.indexOf(marker);
  assert.notEqual(start, -1, `${name} must exist`);
  const state = { quote: null, escaped: false };
  const parenStart = source.indexOf('(', start);
  let parenDepth = 0;
  let parenEnd = -1;
  for (let i = parenStart; i < source.length; i += 1) {
    if (scanQuote(source[i], state)) continue;
    if (source[i] === '(') parenDepth += 1;
    if (source[i] === ')' && --parenDepth === 0) { parenEnd = i; break; }
  }
  assert.notEqual(parenEnd, -1, `${name} parameters must close`);
  const open = source.indexOf('{', parenEnd);
  let depth = 0;
  for (let i = open; i < source.length; i += 1) {
    if (scanQuote(source[i], state)) continue;
    if (source[i] === '{') depth += 1;
    if (source[i] === '}' && --depth === 0) return source.slice(start, i + 1);
  }
  throw new Error(`Unclosed function: ${name}`);
}

function box() {
  const children = [];
  return {
    hidden: false, dataset: {}, children,
    replaceChildren() { children.length = 0; },
    append(...nodes) { children.push(...nodes); },
    text() { return children.map(node => node.textContent || '').join(' '); },
  };
}

function documentStub() {
  return {
    createElement(tag) {
      return {
        tag, className: '', textContent: '', type: '', disabled: false,
        setAttribute() {}, addEventListener() {}, append() {},
      };
    },
  };
}

function render(latest, model, blockers) {
  const card = box();
  const context = {
    document: documentStub(),
    elements: { reportCard: card },
    state: { running: false },
    window: {
      C71Session: {
        reportCardModel: () => model,
        draftReportCard: () => ({ headline: '', buttonText: '生成攻略', note: '' }),
      },
    },
    sendMessage() {},
    syncReportEntryAvailability() {},
  };
  const fn = vm.runInNewContext(`(${extractFunction(source, 'renderReportCard')})`, context);
  fn(latest, { delivery: { blockers }, reportAction: undefined });
  return card.text();
}

test('no-report blocker: internal next_step never reaches the DOM', () => {
  const text = render(null, null, [{
    message: '条件已更新，当前行程还没按最新条件重新核对。',
    next_step: '先按最新条件重新核对行程，再生成攻略。',
  }]);
  assert.match(text, /条件已更新/);
  assert.doesNotMatch(text, /先按最新条件重新核对行程/);
});

test('saved-report blocker: internal next_step never reaches the DOM', () => {
  const text = render({ status: 'completed' }, { saved: false, headline: '攻略' }, [{
    message: '还没有当前行程，不能生成攻略。',
    next_step: '先在对话中排好行程（至少一天的安排），再生成攻略。',
  }]);
  assert.match(text, /还没有当前行程/);
  assert.doesNotMatch(text, /先在对话中排好行程/);
});

test('blocker without message still falls back to next_step', () => {
  const text = render(null, null, [{ next_step: '仅内部兜底文案' }]);
  assert.match(text, /仅内部兜底文案/);
});
