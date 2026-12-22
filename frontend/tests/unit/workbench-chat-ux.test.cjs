'use strict';
/* 对话工作台通用交互回归：消息复制与回到底部按钮（学习 deepseek-harness ChatView）。 */
const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');

const root = path.resolve(__dirname, '../../..');
const js = fs.readFileSync(
  path.join(root, 'frontend/js/pages/agent-workbench.js'), 'utf8');
const css = fs.readFileSync(
  path.join(root, 'frontend/css/pages/agent-workbench.css'), 'utf8');
const html = fs.readFileSync(
  path.join(root, 'frontend/pages/agent-workbench.html'), 'utf8');

test('message copy action uses clipboard with fallback and visible feedback', () => {
  assert.ok(js.includes('function copyTextToClipboard('));
  assert.ok(js.includes('navigator.clipboard.writeText'));
  assert.ok(js.includes('document.execCommand(\'copy\')'));
  assert.ok(js.includes('className = \'message-copy\''));
  assert.ok(js.includes('fa-solid fa-check'));
  assert.ok(css.includes('.message-copy.is-copied'));
});

test('scroll-to-bottom button appears only when reader is away from the tail', () => {
  assert.ok(html.includes('id="scroll-to-bottom-button"'));
  assert.ok(js.includes('function updateScrollToBottomButton()'));
  assert.ok(js.includes('function jumpMessagesToBottom()'));
  assert.ok(js.includes("elements.messageList?.addEventListener('scroll', () => {"));
  assert.ok(js.includes("elements.scrollToBottom?.addEventListener('click', jumpMessagesToBottom)"));
  assert.ok(css.includes('.message-scroll-area { position: relative;'));
  assert.ok(css.includes('.scroll-to-bottom[hidden] { display: none; }'));
});
