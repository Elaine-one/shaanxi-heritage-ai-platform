// Node-only DOM substitute: asserts real host controller behavior, no user/network data.
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const listeners = new Map();
class Element {
  constructor() { this.children = []; this.events = {}; this.textContent = ''; }
  appendChild(child) { this.children.push(child); child.parentNode = this; }
  insertBefore(child) { this.appendChild(child); }
  setAttribute() {}
  addEventListener(name, fn) { this.events[name] = fn; }
  removeEventListener(name) { delete this.events[name]; }
  remove() { this.removed = true; }
  click() { this.clicked = true; if (this.events.click) return this.events.click(); }
}
let calls = 0, body = '<!DOCTYPE html><html>persisted</html>', responseOk = true, created;
const root = new Element();
const frame = new Element(); root.appendChild(frame);
let handshake;
frame.contentWindow = { postMessage(value) { handshake = value; } };
const window = {
  crypto: require('node:crypto').webcrypto,
  setTimeout, clearTimeout,
  addEventListener(name, fn) { listeners.set(name, fn); },
  removeEventListener(name) { listeners.delete(name); }
};
const document = { body: new Element(), createElement() { return new Element(); } };
vm.runInNewContext(fs.readFileSync(process.argv[2], 'utf8'), {
  window, document, Uint32Array, Array, AbortController, Blob,
  URL: { createObjectURL(blob) { created = blob; return 'blob:test'; }, revokeObjectURL() {} },
  async fetch(url, options) {
    calls++; assert.equal(url, '/api/v1/artifacts/test/content?download=1');
    assert.equal(options.credentials, 'include');
    return { ok: responseOk, headers: { get(name) {
      return name === 'Content-Type' ? 'text/html; charset=utf-8'
        : "attachment; filename*=UTF-8''2026-12-05_12-00-00_topic.html";
    } }, text: async () => body };
  }
});
async function run() {
  const dispose = window.HeritageReportDownload.bind(frame, '/api/v1/artifacts/test/content', 'test/title');
  const bar = root.children[1], button = bar.children[0], status = bar.children[1];
  frame.events.load();
  const message = listeners.get('message');
  message({ source: {}, data: { type: 'heritage-report-download', token: handshake.token } });
  message({ source: frame.contentWindow, data: { type: 'heritage-report-download', token: 'wrong' } });
  assert.equal(calls, 0);
  const pending = button.click();
  assert.equal(button.disabled, true);
  button.click(); assert.equal(calls, 1);
  await pending;
  assert.equal(await created.text(), body);
  assert.equal(document.body.children[0].download, '2026-12-05_12-00-00_topic.html');
  assert.match(status.textContent, /已触发/);
  responseOk = false; await button.click(); assert.match(status.textContent, /下载未完成/);
  responseOk = true; body = ''; await button.click(); assert.match(status.textContent, /下载未完成/);
  dispose(); assert.equal(bar.removed, true); assert.equal(listeners.size, 0);
  assert.equal(frame.events.load, undefined);
  const count = root.children.length;
  window.HeritageReportDownload.bind(frame, 'https://example.com/secret', 'bad');
  assert.equal(root.children.length, count);
  console.log('report download behavior passed');
}
run().catch(error => { console.error(error); process.exitCode = 1; });
