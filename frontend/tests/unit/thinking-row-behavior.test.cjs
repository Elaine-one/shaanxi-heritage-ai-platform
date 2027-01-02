'use strict';
/* 思考行共享控制器的行为级测试：用极简 DOM 替身实际执行
 * shared/thinking-row.js 的逻辑，覆盖滚动跟随状态机的正常与异常边界
 * （默认跟随、单帧大块增量、用户上滚暂停、回底恢复、手动收起、
 * Ask 恢复整段回填、净活跃计时、终态留档行形态）。
 */

const test = require('node:test');
const assert = require('node:assert/strict');
const path = require('node:path');

const thinkingRow = require(path.join(
  __dirname, '../../js/shared/thinking-row.js'));
const conversationFormat = require(path.join(
  __dirname, '../../js/shared/conversation-format.js'));

// 思考时长格式化统一走 C71ConversationFormat（≤0 → 空串）；
// Node 下模块 root 即 module.exports，注入共享层等价于浏览器全局。
thinkingRow.C71ConversationFormat = conversationFormat;

// 极简 DOM 元素替身：只实现模块用到的表面。textContent 写入时按
// "每 40 字符折一行、行高 22px" 推导 scrollHeight，模拟真实溢出几何。
function makeElement(tagName) {
  const listeners = new Map();
  const el = {
    tagName,
    className: '',
    children: [],
    style: {},
    open: false,
    scrollTop: 0,
    clientHeight: 220,
    scrollHeight: 0,
    textContent: '',
    classList: {
      _set: new Set(),
      add(c) { this._set.add(c); },
      remove(c) { this._set.delete(c); },
      contains(c) { return this._set.has(c); },
    },
    setAttribute() {},
    append(...nodes) { el.children.push(...nodes); },
    prepend(node) { el.children.unshift(node); },
    remove() {},
    addEventListener(type, handler) {
      if (!listeners.has(type)) listeners.set(type, []);
      listeners.get(type).push(handler);
    },
    removeEventListener(type, handler) {
      const list = listeners.get(type) || [];
      const index = list.indexOf(handler);
      if (index >= 0) list.splice(index, 1);
    },
    dispatch(type) {
      for (const handler of listeners.get(type) || []) handler({});
    },
  };
  Object.defineProperty(el, 'textContent', {
    get() { return el._text || ''; },
    set(value) {
      el._text = value;
      const lines = Math.ceil((value || '').length / 40);
      el.scrollHeight = Math.max(el.clientHeight, lines * 22);
    },
  });
  return el;
}

function makeDocument() {
  return { createElement: (tag) => makeElement(tag) };
}

// 组装一行 + 控制器：模拟"行已插入文档流"的初始形态。
function makeStream(initialText = '') {
  const els = thinkingRow.buildRow(makeDocument());
  els.row.style.display = 'none';
  const state = { text: initialText, activeMs: 0, lastSeenAt: 0 };
  const stream = thinkingRow.createStream(state, els);
  return { els, state, stream };
}

test('首帧自动展开并锚定到最新：单帧大块增量不脱跟', () => {
  const { els, stream } = makeStream();
  const bigChunk = '一'.repeat(40 * 15); // 15 行 ≈ 330px，远超 24px 容差
  stream.applyDelta(bigChunk, true, 1000);
  assert.equal(els.row.style.display, '');
  assert.equal(els.row.open, true);
  assert.ok(els.body.scrollHeight > els.body.clientHeight, '前置：正文已溢出');
  assert.equal(els.body.scrollTop, els.body.scrollHeight, '溢出当帧即贴底');
});

test('持续流式默认始终跟随最新（原 24px 启发式会在大增量永久脱跟）', () => {
  const { els, stream } = makeStream();
  for (let frame = 0; frame < 5; frame += 1) {
    stream.applyDelta('字'.repeat(40 * 3) + '\n\n', true, 1000 + frame * 100);
    assert.equal(els.body.scrollTop, els.body.scrollHeight,
      `第 ${frame + 1} 帧后仍应贴底跟随`);
  }
  assert.equal(stream.isFollowing(), true);
});

test('用户向上滚动暂停跟随：正文继续累计但视图不被拉动', () => {
  const { els, stream } = makeStream();
  stream.applyDelta('一'.repeat(40 * 15), true, 1000);
  const anchoredBottom = els.body.scrollHeight;
  // 用户滚回顶部（scrollTop=0）→ scroll 事件 → 暂停跟随。
  els.body.scrollTop = 0;
  els.body.dispatch('scroll');
  assert.equal(stream.isFollowing(), false);
  stream.applyDelta('二'.repeat(40 * 5), true, 1100);
  assert.equal(els.body.scrollTop, 0, '暂停期间视图不被强制拉动');
  assert.ok(els.body.textContent.includes('二'), '正文仍在实时累计');
  assert.ok(els.body.scrollHeight > anchoredBottom);
});

test('重新滚回底部恢复跟随', () => {
  const { els, stream } = makeStream();
  stream.applyDelta('一'.repeat(40 * 15), true, 1000);
  els.body.scrollTop = 0;
  els.body.dispatch('scroll');
  stream.applyDelta('二'.repeat(40 * 5), true, 1100);
  assert.equal(stream.isFollowing(), false);
  // 用户滚回底部（贴底范围内）→ 恢复跟随。
  els.body.scrollTop = els.body.scrollHeight - els.body.clientHeight;
  els.body.dispatch('scroll');
  assert.equal(stream.isFollowing(), true);
  stream.applyDelta('三'.repeat(40 * 5), true, 1200);
  assert.equal(els.body.scrollTop, els.body.scrollHeight, '恢复后重新贴底');
});

test('手动收起后保持收起，增量继续累计；重新展开自动回底并恢复跟随', () => {
  const { els, stream } = makeStream();
  stream.applyDelta('一'.repeat(40 * 15), true, 1000);
  // 用户收起（toggle 且 open=false）。
  els.row.open = false;
  els.row.dispatch('toggle');
  stream.applyDelta('二'.repeat(40 * 5), true, 1100);
  assert.equal(els.row.open, false, '收起态不被增量强制展开');
  assert.ok(els.body.textContent.includes('二'), '收起态正文仍累计');
  // 用户重新展开 → 回到底部并恢复跟随。
  els.row.open = true;
  els.row.dispatch('toggle');
  assert.equal(stream.isFollowing(), true);
  assert.equal(els.body.scrollTop, els.body.scrollHeight);
  stream.applyDelta('三'.repeat(40 * 5), true, 1200);
  assert.equal(els.body.scrollTop, els.body.scrollHeight);
});

test('净活跃计时：挂起帧不计入，结转锚点后重新起算', () => {
  const { state, stream } = makeStream();
  stream.applyDelta('一', true, 1000);      // 锚点=1000
  stream.applyDelta('二', true, 2000);      // +1000ms
  assert.equal(state.activeMs, 1000);
  stream.applyDelta('三', false, 5000);     // 挂起帧：不累计、不推进锚点语义仍更新
  assert.equal(state.activeMs, 1000);
  assert.equal(state.lastSeenAt, 5000);
  stream.applyDelta('四', true, 6500);      // 恢复后：+1500ms
  assert.equal(state.activeMs, 2500);
});

test('初始锚点为 0 时首个思考帧不起算时长（Ask 结转后语义）', () => {
  const { state, stream } = makeStream();
  stream.applyDelta('一', true, 99999);
  assert.equal(state.activeMs, 0, 'lastSeenAt=0 时第一帧不计时长');
  assert.equal(state.lastSeenAt, 99999);
});

test('resume 整段回填：展开、跟随、锚定（Ask 恢复/重连语义）', () => {
  const { els, state, stream } = makeStream();
  const carried = '一'.repeat(40 * 15);
  state.text = carried;
  stream.resume();
  assert.equal(els.row.style.display, '');
  assert.equal(els.row.open, true);
  assert.equal(els.body.textContent, carried);
  assert.equal(els.body.scrollTop, els.body.scrollHeight);
  assert.equal(stream.isFollowing(), true);
});

test('buildSettled：默认收起留档形态，空正文不建行，0 秒不进预览', () => {
  const doc = makeDocument();
  const row = thinkingRow.buildSettled(
    { text: '  思考内容  ', durationMs: 183000 }, doc);
  assert.ok(row);
  assert.equal(row.className, 'thinking-row');
  assert.equal(row.classList.contains('is-settled'), true);
  assert.equal(row.open, false);
  const body = row.children[1];
  assert.equal(body.textContent, '思考内容');
  const summary = row.children[0];
  const preview = summary.children[3];
  assert.equal(preview.textContent, '3 分 3 秒 · 查看思考过程');
  assert.equal(
    thinkingRow.buildSettled({ text: '   ', durationMs: 1000 }, doc), null);
  const zeroRow = thinkingRow.buildSettled(
    { text: '内容', durationMs: 0 }, doc);
  assert.equal(zeroRow.children[0].children[3].textContent, '查看思考过程');
  const truncatedRow = thinkingRow.buildSettled(
    { text: '内容', durationMs: 60000, truncated: true }, doc);
  assert.equal(
    truncatedRow.children[0].children[3].textContent,
    '1 分 0 秒 · 查看思考过程 · 部分内容已省略');
});

test('firstLineOfLastParagraph 取最后一段首个非空行', () => {
  assert.equal(thinkingRow.firstLineOfLastParagraph(
    '第一段第一行\n第一段第二行\n\n第二段第一行\n第二段第二行'), '第二段第一行');
  assert.equal(thinkingRow.firstLineOfLastParagraph('\n\n  \n内容行'), '内容行');
  assert.equal(thinkingRow.firstLineOfLastParagraph(''), '');
});
