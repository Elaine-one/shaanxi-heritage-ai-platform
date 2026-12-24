'use strict';
/* Ask 卡内联布局回归：卡片紧接消息流末尾并接管输入，不再悬在底部。 */
const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');

const root = path.resolve(__dirname, '../../..');
const source = fs.readFileSync(
  path.join(root, 'frontend/js/pages/agent-workbench.js'), 'utf8');
const css = fs.readFileSync(
  path.join(root, 'frontend/css/pages/agent-workbench.css'), 'utf8');
const html = fs.readFileSync(
  path.join(root, 'frontend/pages/agent-workbench.html'), 'utf8');

test('Ask card is inline at the end of the message flow, not floating in annex', () => {
  const transcriptAt = html.indexOf('id="transcript"');
  const cardAt = html.indexOf('id="interaction-card-box"');
  const reportAt = html.indexOf('id="c71-report-card"');
  const formAt = html.indexOf('id="message-form"');
  assert.ok(transcriptAt < cardAt && cardAt < formAt,
    'interaction card must sit in the message flow before the composer');
  assert.ok(reportAt < cardAt, 'Ask card comes after the report card in message flow');
  assert.ok(source.includes('elements.messageList.scrollTop = elements.messageList.scrollHeight'));
  assert.ok(!source.includes('annex.scrollTop'));
});

test('Ask card owns the input while pending and avoids nested scrolling', () => {
  assert.ok(css.includes('.agent-workbench.has-pending-question .message-composer'));
  assert.ok(css.includes('.agent-workbench.has-pending-question .composer-annex { display: none; }'));
  assert.ok(!css.includes('.composer-annex .agent-question-avatar { display: none; }'));
  assert.ok(!/max-height:\s*min\(64dvh,\s*600px\)/.test(css));
  // 入口资源版本与页面实际声明逐字锁定：改动 js/css 后必须同步 bump
  // 版本串并更新此处断言，防止浏览器缓存旧脚本（B6a）。
  // (?=["']) 结尾边界：版本号后必须紧跟引号，带更长后缀的值不误匹配。
  assert.match(html, /agent-workbench\.css\?v=20261224(?=["'])/);
  assert.match(html, /agent-workbench\.js\?v=20261224(?=["'])/);
});
