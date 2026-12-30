'use strict';
/* 工作台交互收敛回归：分页、输入草稿、Ask 唯一输入所有权、空报告卡与恢复细节。 */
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
const planning = fs.readFileSync(
  path.join(root, 'frontend/js/pages/planning-draft.js'), 'utf8');
const compact = fs.readFileSync(
  path.join(root, 'frontend/js/pages/user/compact-planning.js'), 'utf8');

test('thread history consumes next_cursor and exposes load-more', () => {
  assert.ok(html.includes('id="load-more-threads"'));
  assert.ok(js.includes("query.set('cursor', state.threadsNextCursor)"));
  assert.ok(js.includes('state.threadsNextCursor = payload.next_cursor || null'));
  assert.ok(js.includes("loadThreads({ append: true })"));
  assert.ok(js.includes('function syncThreadLoadMore()'));
});

test('composer draft is persisted per thread and restored on thread claim', () => {
  assert.ok(js.includes('heritage-workbench-input-draft:'));
  assert.ok(js.includes('function writeInputDraft('));
  assert.ok(js.includes('function readInputDraft('));
  assert.ok(js.includes('function restoreInputDraft('));
  assert.ok(js.includes('writeInputDraft(previousThreadId, elements.input.value)'));
  assert.ok(js.includes('restoreInputDraft(threadId)'));
  assert.ok(js.includes('const carryDraft = previousThreadId === null && threadId'));
  assert.ok(js.includes('heritage-workbench-input-draft:\' + storageOwnerKey()'));
  assert.ok(js.includes('writeInputDraft(state.activeThreadId, \'\')'));
  assert.ok(js.includes('restoreInputDraft(null)'));
});

test('reading position is persisted per thread and restored when not following tail', () => {
  assert.ok(js.includes('heritage-workbench-scroll:'));
  assert.ok(js.includes('function saveScrollPosition('));
  assert.ok(js.includes('function readScrollPosition('));
  assert.ok(js.includes('saveScrollPosition(previousThreadId)'));
  assert.ok(js.includes('const savedScroll = readScrollPosition(state.activeThreadId)'));
  assert.ok(js.includes('Math.min(savedScroll.top, maxTop)'));
});

test('pending Ask owns the composer input and deduplicates the transcript question', () => {
  assert.ok(js.includes("state.pendingInteractionId = payload.interaction_id || null"));
  assert.ok(js.includes("elements.root?.classList.add('has-pending-question')"));
  assert.ok(js.includes('pendingInteractionId'));
  assert.ok(js.includes("node.dataset.interactionId === pendingInteractionId"));
  assert.ok(css.includes('.agent-workbench.has-pending-question .message-composer,'));
  assert.ok(css.includes('.agent-workbench.has-pending-question .composer-annex { display: none; }'));
  assert.ok(css.includes('.message-list > .interaction-card-box { flex: 0 0 auto; }'));
});

test('compact Ask preface retires before placement of unfinished streams', () => {
  const question = compact.slice(compact.indexOf('const question = (payload)'), compact.indexOf('if (pendingInteraction) question('));
  assert.match(question, /row\.dataset\.liveOnly = '1'[\s\S]*?if \(bubble\.textContent\)/);
  const merge = compact.slice(compact.indexOf('async function renderTranscript('));
  assert.match(merge, /node\.dataset\.liveOnly === '1'[\s\S]*?streamPlacement\(/);
});

test('compact transcript ignores a late response even after returning to the same thread', async () => {
  const source = compact.slice(compact.indexOf('async function renderTranscript('), compact.indexOf('async function loadThread('));
  const harness = new Function('state', 'request', `
    let selectionEpoch = 1;
    ${source}
    const response = renderTranscript('thread-a');
    selectionEpoch += 2;
    return response;
  `);
  const result = await harness({ threadId: 'thread-a' }, async () => ({ json: async () => ({ messages: [] }) }));
  assert.equal(result, null);
});

test('empty working-revision report blocker is suppressed until actionable', () => {
  assert.ok(js.includes("item.code === 'working_revision_missing'"));
  assert.ok(js.includes('onlyMissingRevision && !options.workingRevisionId && !latest'));
});

test('recovery details: network copy, report frame retry, hidden polling', () => {
  assert.ok(!js.includes('请稍后重试，请稍后重试'));
  assert.ok(!compact.includes('请稍后重试，请稍后重试'));
  assert.ok(html.includes('id="report-panel-frame-state"'));
  assert.ok(html.includes('id="report-panel-retry"'));
  assert.ok(js.includes('function loadReportFrame('));
  assert.ok(js.includes("setReportFrameState('error', '报告加载超时，请重试。')"));
  assert.ok(js.includes("setReportFrameState('error', '报告加载失败，请重试。')"));
  assert.ok(planning.includes("document.visibilityState === 'hidden'"));
  assert.ok(planning.includes("document.addEventListener('visibilitychange'"));
  assert.ok(html.includes('class="composer-save-hint"'));
});
