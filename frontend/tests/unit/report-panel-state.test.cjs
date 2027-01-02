/* 报告面板三态/Thread 隔离与快捷动作的纯函数级验证。
 *
 * agent-workbench.js 的面板切换主体是 DOM 编排（浏览器 E2E 覆盖，
 * 见 Agent/tests/e2e/test_browser_planning_e2e.py），这里抽取其中的
 * 纯决策函数与动作分发逻辑做单元验证，并对实现做静态断言——
 * 保证关键不变式（「我的规划」始终开列表、Thread 切换清理旧报告、
 * 返回按来源走、onAction 三处接线）在重构时不被无声破坏。
 */
'use strict';
const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const root = path.resolve(__dirname, '../../..');
const source = fs.readFileSync(
  path.join(root, 'frontend/js/pages/agent-workbench.js'), 'utf8');
const html = fs.readFileSync(
  path.join(root, 'frontend/pages/agent-workbench.html'), 'utf8');

/* 从 IIFE 内提取单个函数定义（与 report-blocker-copy.test.cjs 同法）。 */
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

function extractFunction(src, name) {
  const marker = `function ${name}(`;
  const start = src.indexOf(marker);
  assert.notEqual(start, -1, `${name} must exist`);
  const state = { quote: null, escaped: false };
  const parenStart = src.indexOf('(', start);
  let parenDepth = 0;
  let parenEnd = -1;
  for (let i = parenStart; i < src.length; i += 1) {
    if (scanQuote(src[i], state)) continue;
    if (src[i] === '(') parenDepth += 1;
    if (src[i] === ')' && --parenDepth === 0) { parenEnd = i; break; }
  }
  assert.notEqual(parenEnd, -1, `${name} parameters must close`);
  const open = src.indexOf('{', parenEnd);
  let depth = 0;
  for (let i = open; i < src.length; i += 1) {
    if (scanQuote(src[i], state)) continue;
    if (src[i] === '{') depth += 1;
    if (src[i] === '}' && --depth === 0) return src.slice(start, i + 1);
  }
  throw new Error(`Unclosed function: ${name}`);
}

const runPure = (name, extra = {}) => vm.runInNewContext(
  `(${extractFunction(source, name)})`,
  vm.createContext(extra));

test('highlightReportPrompt maps only report-generation actions to controlled prompts', () => {
  const fn = runPure('highlightReportPrompt');
  assert.equal(fn('帮我生成攻略'), '帮我生成攻略');
  assert.equal(fn('生成 HTML 攻略'), '帮我生成攻略');
  assert.equal(fn('制作一份行程报告'), '帮我生成攻略');
  assert.equal(fn('根据最新行程更新攻略'), '根据最新行程更新攻略');
  assert.equal(fn('重新生成新版本攻略'), '根据最新行程更新攻略');
  assert.equal(fn('看一下我的行程'), null, 'non-report text stays plain');
  assert.equal(fn(''), null);
  assert.equal(fn('攻略'), null, 'mention without an action verb stays plain');
  assert.equal(fn('生成'.padEnd(61, '攻') + '略'), null, 'overlong text is ignored');
});

test('highlightReportStyle maps magazine/handbook wording onto report styles', () => {
  const fn = runPure('highlightReportStyle');
  assert.equal(fn('生成杂志风格的攻略'), 'travel-magazine');
  assert.equal(fn('生成专业手册版报告'), 'professional-handbook');
  assert.equal(fn('按手册样式更新攻略'), 'professional-handbook');
  assert.equal(fn('帮我生成攻略'), null, 'no style wording keeps the server default');
});

test('reopenReportPanelTarget keeps views within their thread and falls back to the list', () => {
  const fn = runPure('reopenReportPanelTarget');
  assert.equal(fn('report', { threadId: 'A' }, 'A', true), 'report');
  assert.equal(fn('report', { threadId: 'A' }, 'B', true), 'list',
    'a report from another thread never reopens');
  assert.equal(fn('report', null, 'A', true), 'list');
  assert.equal(fn('snapshot', null, 'A', true), 'snapshot');
  assert.equal(fn('snapshot', null, 'A', false), 'list',
    'snapshot reopen requires the current thread to still have a draft');
  assert.equal(fn('list', null, 'B', false), 'list');
  assert.equal(fn(null, null, 'A', true), 'list');
});

test('handleActionMark routes report actions through the registered request bridge', async () => {
  const requests = [];
  const notices = [];
  let capable = true;
  const workingView = { days: [], working_revision_id: 'rev-1', requirements_version: 1,
    delivery: { can_generate_report: true } };
  const context = {
    highlightReportPrompt: runPure('highlightReportPrompt'),
    highlightReportStyle: runPure('highlightReportStyle'),
    state: { activeThreadId: 'A' },
    window: {
      C71Session: { reportActionFor: view => (view && capable) ? { purpose: 'draft' } : null },
      HeritagePlanningDraft: {
        workingView: threadId => threadId === 'A' ? workingView : null,
        requestReport: payload => {
          requests.push(payload);
          return payload.text.includes('更新') ? Promise.reject(new Error('busy')) : Promise.resolve();
        },
      },
    },
    setNotice: (text) => notices.push(text),
    userErrorText: (error, fallback) => fallback,
  };
  const fn = runPure('handleActionMark', context);

  fn('帮我生成杂志风格的攻略');
  assert.equal(requests.length, 1);
  assert.equal(requests[0].text, '帮我生成攻略');
  assert.equal(requests[0].reportAction.style, 'travel-magazine');

  fn('根据最新行程更新专业手册版报告');
  assert.equal(requests.length, 2);
  assert.equal(requests[1].text, '根据最新行程更新攻略');
  assert.equal(requests[1].reportAction.style, 'professional-handbook');

  fn('看看行程安排');
  assert.equal(requests.length, 2, 'plain text never dispatches');

  capable = false;
  fn('帮我生成攻略');
  assert.equal(requests.length, 2,
    'without report capability the mark stays plain text, no message is sent');

  await new Promise(resolve => setImmediate(resolve));
  assert.ok(notices.length >= 1, 'bridge rejection surfaces a notice instead of being swallowed');
});

test('handleActionMark stays silent when there is no session or no capability', () => {
  const requests = [];
  const base = {
    highlightReportPrompt: runPure('highlightReportPrompt'),
    highlightReportStyle: runPure('highlightReportStyle'),
    window: {
      C71Session: { reportActionFor: view => view ? { purpose: 'draft' } : null },
      HeritagePlanningDraft: {
        workingView: () => null,
        requestReport: payload => { requests.push(payload); return Promise.resolve(); },
      },
    },
    setNotice: () => {},
    userErrorText: (error, fallback) => fallback,
  };
  const fn = runPure('handleActionMark', { ...base, state: { activeThreadId: null } });
  fn('帮我生成攻略');
  assert.equal(requests.length, 0, 'no active thread, no dispatch');
});

test('static invariants: list entry, thread cleanup, source-aware back, onAction wiring', () => {
  const openReportList = extractFunction(source, 'openReportList');
  assert.ok(!openReportList.includes('hasDraft'),
    '「我的规划」must always open the list, never fall back to the snapshot');
  assert.ok(openReportList.includes('showReportList()'));

  const nav = extractFunction(source, 'syncReportPanelNav');
  assert.ok(nav.includes("view === 'list' && hasDraft"),
    '列表态有当前草稿时必须显示进入规划快照的入口');
  assert.ok(html.includes('id="report-panel-snapshot-link"'),
    'workbench header must expose a user-facing snapshot entry');
  assert.ok(source.includes("elements.reportPanelSnapshotLink?.addEventListener('click'"),
    'snapshot header button must open the current-thread snapshot');

  const claimThread = extractFunction(source, 'claimThread');
  assert.ok(claimThread.includes('resetReportPanelForThreadSwitch()'),
    'thread switch must run the report-panel cleanup');

  const reset = extractFunction(source, 'resetReportPanelForThreadSwitch');
  assert.ok(reset.includes('state.reportPanelReport = null;'));
  assert.ok(reset.includes('state.reportOperation = null;'),
    'stale report-card data is cleared on thread switch');
  assert.ok(reset.includes("state.reportPanelView === 'report'"));

  const reopen = extractFunction(source, 'reopenLastReportPanel');
  assert.ok(reopen.includes('reopenReportPanelTarget'));

  assert.ok(source.includes(
    "elements.reportPanelBack?.addEventListener('click', () => { closeReportViewer(); });"),
    'back button returns to the source view, not always the list');
  const wired = (source.match(/onAction: handleActionMark/g) || []).length;
  assert.ok(wired >= 3,
    `onAction must be wired into transcript paint paths (found ${wired})`);
  assert.ok(source.includes('window.HeritagePlanningDraft?.requestReport?.('),
    'action clicks go through the registered report-request bridge');
});

test('static invariants: proposals placeholder removed from page and scripts', () => {
  assert.ok(!html.includes('data-ph-plan="proposals"'),
    'unreferenced proposals node must be deleted from the workbench page');
  assert.ok(!source.includes('proposals'),
    'agent-workbench.js must not reference the proposals node');
});
