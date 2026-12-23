'use strict';
/* 思考展示配置语义回归：开启 AGENT_STREAM_THINKING 时，运行期即可展开
   查看并实时更新思考（两个对话入口同型），完成后与刷新恢复同口径；
   Ask 挂起间隔不计入思考时长；断线重连不丢已累计思考。 */

const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');

const root = path.resolve(__dirname, '../../..');
const workbench = fs.readFileSync(
  path.join(root, 'frontend/js/pages/agent-workbench.js'), 'utf8');
const compact = fs.readFileSync(
  path.join(root, 'frontend/js/pages/user/compact-planning.js'), 'utf8');
const css = fs.readFileSync(
  path.join(root, 'frontend/css/pages/agent-workbench.css'), 'utf8');
const processJs = fs.readFileSync(
  path.join(root, 'frontend/js/components/agent-process.js'), 'utf8');

test('streaming thinking updates the row live and auto-expands on first delta', () => {
  // 完整工作台：首个增量到达即显示并展开，正文实时更新。
  assert.ok(workbench.includes("bubble.thinkingRow.style.display === 'none'"));
  assert.ok(workbench.includes('bubble.thinkingRow.open = true'));
  assert.ok(workbench.includes('thinkingBody.textContent = thinkingText'));
  assert.ok(workbench.includes('setThinkingPreview(bubble, firstLineOfLastParagraph(thinkingText))'));
  // 思考正文限高内滚：贴近底部才跟随最新，用户向上阅读时不强制滚动。
  assert.ok(css.includes('max-height: 220px; overflow-y: auto'));
  assert.ok(workbench.includes('thinkingBody.scrollHeight - 24'));
  // 思考行挂在过程块首行，与工具活动行相互独立。
  assert.ok(workbench.includes('process.body.prepend(thinking.row);'));
  // 行上预览/圆点辅助函数存在（预览为空时收起圆点）。
  assert.ok(workbench.includes('function setThinkingPreview(bubble, line)'));
  assert.ok(workbench.includes('function firstLineOfLastParagraph(text)'));
});

test('compact planning entry keeps the same live thinking behavior', () => {
  assert.ok(compact.includes('thinking.row.style.display === \'none\''));
  assert.ok(compact.includes('thinking.row.open = true'));
  assert.ok(compact.includes('thinking.body.textContent = thinkingText'));
  assert.ok(compact.includes('firstLineOfLastParagraph(thinkingText)'));
});

test('thinking duration excludes the Ask waiting gap in both entries', () => {
  // 净活跃累计（不再用首末跨度），挂起结转后恢复期重新起算。
  assert.ok(workbench.includes('let thinkingActiveMs'));
  assert.ok(workbench.includes('let thinkingLastSeenAt'));
  assert.ok(workbench.includes('thinkingActiveMs += now - thinkingLastSeenAt'));
  assert.ok(workbench.includes('thinkingLastSeenAt = 0;'));
  assert.ok(workbench.includes('thinkingDurationMs: thinkingActiveMs'));
  assert.ok(compact.includes('let thinkingActiveMs'));
  assert.ok(compact.includes('thinkingActiveMs += now - thinkingLastSeenAt'));
  assert.ok(compact.includes('thinkingLastSeenAt = 0;'));
  assert.ok(compact.includes('thinkingDurationMs: thinkingActiveMs'));
  // 旧的"首末跨度"口径不再出现。
  assert.ok(!workbench.includes('thinkingFirstAt'));
  assert.ok(!compact.includes('thinkingFirstAt'));
});

test('reconnect resumes accumulated thinking instead of dropping it', () => {
  // 重入 streamRun 时携带已累计文本与净时长，终态归档不丢重连前段落。
  assert.ok(workbench.includes('options.thinkingState'));
  assert.ok(workbench.includes('resumedThinking?.text'));
  assert.ok(workbench.includes('resumedThinking?.activeMs'));
  assert.ok(workbench.includes('resumedThinking?.lastSeenAt'));
  assert.ok(workbench.includes('thinkingState: {'));
});

test('Ask suspension keeps pre-question thinking viewable in both entries', () => {
  // 挂起占位清理不再丢弃已有思考留档。
  assert.ok(workbench.includes("&& !node.querySelector('.thinking-text')?.textContent"));
  assert.ok(workbench.includes("if (node.querySelector('.thinking-text')?.textContent) return;"));
  // 简略入口：无正文但有思考时保留对话行（行定格），答案提交后重建行。
  assert.ok(compact.includes('} else if (thinking.body.textContent) {'));
  assert.ok(compact.includes('thinking = buildThinkingRow();'));
});

test('reload recovery renders thinking with the same net-active duration', () => {
  // 后端 presentation 携带 thinking_duration_ms，刷新恢复行显示该时长。
  assert.ok(workbench.includes('function thinkingRowPreviewText(presentation)'));
  assert.ok(workbench.includes('thinking_duration_ms'));
  assert.ok(workbench.includes('thinking.preview.textContent = thinkingRowPreviewText(presentation)'));
  assert.ok(compact.includes('thinking_duration_ms'));
});

test('settled thinking row stays collapsed and running row uses shimmer style', () => {
  assert.ok(workbench.includes("thinking.row.classList.add('is-running')"));
  assert.ok(workbench.includes("thinking.row.classList.add('is-settled')"));
  assert.ok(css.includes('.thinking-row.is-running > summary'));
});

test('agent-process keeps thinking row hidden when no thinking content exists', () => {
  // 关闭思考展示（无思考内容）时过程行不因空思考行而改变隐藏判定。
  assert.ok(processJs.includes("!body.querySelector('.thinking-text:not(:empty)')"));
});
