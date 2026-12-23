// RG-08..RG-10: native vs named SSE errors and bounded terminal decisions.
// Run with: node --test frontend/tests/unit/*.test.cjs
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const test = require('node:test');

const root = path.resolve(__dirname, '../../..');

function loadHelpers() {
  const source = fs.readFileSync(
    path.join(root, 'frontend/js/shared/sse-stream.js'), 'utf8');
  const windowObject = {};
  vm.runInNewContext(source, { window: windowObject, globalThis: windowObject });
  assert.ok(windowObject.C71SseStream, 'shared SSE helpers must load');
  return windowObject.C71SseStream;
}

function extractFunction(source, name) {
  const marker = `function ${name}(`;
  const start = source.indexOf(marker);
  assert.notEqual(start, -1, `${name} must exist`);
  // 函数签名可能带默认对象参数（options = {}）：先配对参数括号，再找函数体。
  let parenDepth = 0;
  let open = -1;
  for (let i = source.indexOf('(', start); i < source.length; i += 1) {
    if (source[i] === '(') parenDepth += 1;
    if (source[i] === ')') {
      parenDepth -= 1;
      if (parenDepth === 0) { open = source.indexOf('{', i); break; }
    }
  }
  assert.notEqual(open, -1, `${name} must have a body`);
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

class FakeEventSource {
  static CONNECTING = 0;
  static OPEN = 1;
  static CLOSED = 2;
  static last = null;

  constructor(url) {
    this.url = url;
    this.readyState = FakeEventSource.CONNECTING;
    this.listeners = {};
    this.closed = false;
    FakeEventSource.last = this;
  }

  addEventListener(type, handler) {
    (this.listeners[type] ||= []).push(handler);
  }

  close() {
    this.closed = true;
    this.readyState = FakeEventSource.CLOSED;
  }

  emit(type, event) {
    for (const handler of this.listeners[type] || []) handler(event);
  }
}

function workbenchOpen(helpers) {
  const source = fs.readFileSync(
    path.join(root, 'frontend/js/pages/agent-workbench.js'), 'utf8');
  const code = extractFunction(source, 'openRunStream');
  const timers = [];
  const open = vm.runInNewContext(`(${code})`, {
    window: { C71SseStream: helpers },
    EventSource: FakeEventSource,
    STREAM_ERROR_LIMIT: 8,
    API_BASE: '/api/v1',
    setTimeout: (fn) => {
      timers.push(fn);
      return timers.length;
    },
    clearTimeout: () => {},
  });
  open.flushTimers = () => {
    while (timers.length) {
      const fn = timers.shift();
      fn();
    }
  };
  return open;
}

function counters() {
  const value = { error: 0, lost: 0, reconnect: 0, done: 0 };
  return {
    value,
    handlers: {
      onError: () => { value.error += 1; },
      onLost: () => { value.lost += 1; },
      onReconnecting: () => { value.reconnect += 1; },
      onDone: () => { value.done += 1; },
    },
  };
}

test('shared helpers classify native vs named errors and terminal status', () => {
  const helpers = loadHelpers();
  assert.equal(helpers.isNamedErrorFrame({ data: '{"code":"X"}' }), true);
  assert.equal(helpers.isNamedErrorFrame({ type: 'error' }), false);
  assert.equal(helpers.nativeErrorAction({
    closed: false, readyState: 0, errorStreak: 1, limit: 8 }), 'reconnecting');
  assert.equal(helpers.nativeErrorAction({
    closed: false, readyState: 2, errorStreak: 1, limit: 8 }), 'lost');
  assert.equal(helpers.nativeErrorAction({
    closed: true, readyState: 2, errorStreak: 8, limit: 8 }), 'ignore');
  assert.equal(helpers.terminalOutcome('completed'), 'completed');
  assert.equal(helpers.terminalOutcome('waiting_for_user'), 'waiting');
  assert.equal(helpers.terminalOutcome('running'), 'running');
  assert.equal(helpers.terminalOutcome('weird'), 'unknown');
});

test('workbench: native error reaches onLost instead of closing silently', () => {
  const open = workbenchOpen(loadHelpers());
  const { value, handlers } = counters();
  open('run-1', handlers);
  const es = FakeEventSource.last;
  es.readyState = FakeEventSource.CLOSED;
  es.emit('error', { type: 'error' });
  es.onerror({ type: 'error' });
  assert.deepEqual(value, { error: 0, lost: 1, reconnect: 0, done: 0 });
  assert.equal(es.closed, true);
});

test('workbench: transient native error reconnects with updated cursor', () => {
  const open = workbenchOpen(loadHelpers());
  const { value, handlers } = counters();
  open('run-2', handlers);
  const es = FakeEventSource.last;
  es.readyState = FakeEventSource.OPEN;
  es.emit('content_delta', { data: '{"text":"a"}', lastEventId: '5' });
  es.readyState = FakeEventSource.CONNECTING;
  es.emit('error', { type: 'error' });
  es.onerror({ type: 'error' });
  assert.deepEqual(value, { error: 0, lost: 0, reconnect: 1, done: 0 });
  assert.equal(es.closed, true);
  open.flushTimers();
  const reconnected = FakeEventSource.last;
  assert.notEqual(reconnected, es);
  assert.ok(reconnected.url.includes('after_event_id=5'), reconnected.url);
  assert.equal(reconnected.closed, false);
});

test('workbench: named error frame is handled once and not by onerror', () => {
  const open = workbenchOpen(loadHelpers());
  const { value, handlers } = counters();
  open('run-3', handlers);
  const es = FakeEventSource.last;
  const event = { data: '{"code":"RUN_LIMIT_EXCEEDED"}', lastEventId: '1' };
  es.readyState = FakeEventSource.OPEN;
  es.emit('error', event);
  es.onerror(event);
  assert.deepEqual(value, { error: 1, lost: 0, reconnect: 0, done: 0 });
  assert.equal(es.closed, true);
});

test('workbench: malformed terminal frame reconciles instead of hanging', () => {
  const open = workbenchOpen(loadHelpers());
  const first = counters();
  open('run-4', first.handlers);
  let es = FakeEventSource.last;
  es.readyState = FakeEventSource.OPEN;
  es.emit('done', { data: 'not-json', lastEventId: '1' });
  assert.equal(first.value.done, 0);
  assert.equal(first.value.lost, 1);

  const second = counters();
  open('run-5', second.handlers);
  es = FakeEventSource.last;
  es.readyState = FakeEventSource.OPEN;
  es.emit('error', { data: 'not-json', lastEventId: '1' });
  assert.equal(second.value.error, 0);
  assert.equal(second.value.lost, 1);
});

test('compact entry uses the shared classifier and reconciles transport loss', () => {
  const source = fs.readFileSync(
    path.join(root, 'frontend/js/pages/user/compact-planning.js'), 'utf8');
  assert.match(source, /isNamedErrorFrame\(event\)/);
  assert.match(source, /nativeErrorAction\(\{/);
  assert.match(source, /terminalOutcome\(status\)/);
  assert.match(source, /reconcileLoss/);
  assert.doesNotMatch(source,
    /es\.addEventListener\('error', \(event\) => \{ const p = accept\(event\); close\(\);/);
});

test('budget copy never claims the saved user input did not take effect', () => {
  // 2026-11-08 阅读统一：两页文案收敛到 shared/notice-copy.js 唯一来源。
  // 行为锁：把共享模块注入页面作用域后，调用**页面自己的** errorCopy/
  // statusCopy，返回值必须与共享模块一致——页面私藏旧话术会被抓出。
  const copy = require('../../js/shared/notice-copy.js');
  const cases = [
    ['frontend/js/pages/agent-workbench.js', 'errorCopy'],
    ['frontend/js/pages/user/compact-planning.js', 'statusCopy'],
  ];
  for (const [relative, name] of cases) {
    const source = fs.readFileSync(path.join(root, relative), 'utf8');
    assert.match(source, /C71NoticeCopy/, relative);
    const code = extractFunction(source, name);
    const actual = vm.runInNewContext(`(${code})`, { window: { C71NoticeCopy: copy } })(
      'RUN_LIMIT_EXCEEDED');
    assert.strictEqual(actual, copy.statusCopy('RUN_LIMIT_EXCEEDED'), relative);
  }
  const budget = copy.statusCopy('RUN_LIMIT_EXCEEDED');
  assert.doesNotMatch(budget, /未生效/);
  assert.match(budget, /保留/);
  assert.doesNotMatch(budget, /成功/);
  assert.doesNotMatch(budget, /预算/);
});

test('retry text never overwrites a draft typed while the Run was active', () => {
  const source = fs.readFileSync(
    path.join(root, 'frontend/js/pages/agent-workbench.js'), 'utf8');
  assert.match(source, /retryText && !elements\.input\.value\.trim\(\)/);
});

