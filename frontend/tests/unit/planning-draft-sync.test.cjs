const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const path = require('node:path');

const source = fs.readFileSync(path.join(__dirname, '../../js/pages/planning-draft.js'), 'utf8');
const response = data => ({ status: 200, json: async () => data });
const deferred = () => {
  let resolve;
  const promise = new Promise(r => { resolve = r; });
  return { promise, resolve };
};
const tick = () => new Promise(resolve => setImmediate(resolve));
const flush = async () => { for (let i = 0; i < 10; i += 1) await tick(); };
const draft = (thread, version = 1) => ({ draft_id: 'draft-' + thread, thread_id: thread, status: 'ready',
  version, readiness: { ready: true, summary_lines: [], missing_labels: [] } });
const working = (thread, revision, canGenerate = true, version = 1) => ({
  draft_id: 'draft-' + thread, working_revision_id: revision, requirements_version: version,
  days: [{ day_index: 1, items: [{ kind: 'rest', title: '休息' }] }],
  delivery: { can_generate_report: canGenerate },
});

/* 状态节点桩：setStatus/setStatusError/clearErrorStatus 的落点。
 * error 标志 + 子节点列表可检视错误文案与内联「重试」按钮。 */
function statusNode() {
  const node = { children: [], textContent: '', error: false };
  node.classList = {
    contains(name) { return name === 'is-error' && node.error; },
    add(name) { if (name === 'is-error') node.error = true; },
    remove(name) { if (name === 'is-error') node.error = false; },
    toggle(name, force) {
      node.error = force === undefined ? !node.error : !!force;
    },
  };
  node.replaceChildren = (...kids) => { node.children = kids; node.textContent = ''; };
  node.appendChild = child => node.children.push(child);
  return node;
}

const statusText = node => node.children.map(c => c.textContent || '').join('');

function surface(fetch) {
  let interval;
  const window = { getCsrfToken: () => 'test-csrf',
    setInterval(callback) { interval = callback; return 1; }, clearInterval() {} };
  const document = {
    addEventListener() {}, cookie: '',
    createTextNode(text) { return { text: String(text), textContent: String(text) }; },
    createElement(tag) {
      return { tag, type: '', className: '', textContent: '', handlers: {},
        addEventListener(name, fn) { this.handlers[name] = fn; } };
    },
  };
  const context = vm.createContext({ window, Headers, fetch, document });
  vm.runInContext(source, context);
  const status = statusNode();
  const root = { dataset: {},
    querySelector: selector => selector === '[data-ph-plan="status"]' ? status : null,
    classList: { toggle() {} } };
  const panel = window.HeritagePlanningDraft.init([root], { autoLoad: false })[0];
  return { panel, publicView: window.HeritagePlanningDraft, window, status,
    poll: () => interval() };
}

test('switching threads while bootstrap is pending cannot apply the previous thread', async () => {
  const old = deferred();
  let calls = 0;
  const { panel, publicView } = surface(async url => {
    if (url.endsWith('/planning/bootstrap')) return ++calls === 1 ? old.promise : response({ drafts: [draft('B')] });
    if (url.includes('/planning/drafts/')) return response(draft('B'));
    if (url.endsWith('/working-plan')) return response(working('B', 'revision-B'));
    return response(null);
  });
  const first = panel.sync('A');
  await tick();
  await panel.sync('B');
  assert.equal(publicView.workingView('B').working_revision_id, 'revision-B');
  old.resolve(response({ drafts: [draft('A')] }));
  await first;
  assert.equal(publicView.workingView('A'), null);
  assert.equal(publicView.workingView('B').working_revision_id, 'revision-B');
});

test('a late working revision cannot replace the newer same-thread state', async () => {
  const old = deferred();
  let calls = 0;
  const changes = [];
  const { panel, publicView } = surface(async url => {
    if (url.endsWith('/planning/bootstrap')) return response({ drafts: [draft('A')] });
    if (url.includes('/planning/drafts/')) return response(draft('A'));
    if (url.endsWith('/working-plan')) return ++calls === 1 ? old.promise : response(working('A', 'revision-2'));
    return response(null);
  });
  publicView.onDraftChange(info => changes.push(publicView.workingView(info.threadId)?.working_revision_id));
  const first = panel.sync('A');
  await tick();
  await panel.sync('A');
  old.resolve(response(working('A', 'revision-1', false)));
  await first;
  assert.equal(publicView.workingView('A').working_revision_id, 'revision-2');
  assert.equal(publicView.workingView('A').delivery.can_generate_report, true);
  assert.ok(changes.includes('revision-2'));
  assert.ok(!changes.includes('revision-1'));
});

test('switching while the old working request is pending keeps the new empty thread empty', async () => {
  const old = deferred();
  let bootstraps = 0;
  const { panel, publicView } = surface(async url => {
    if (url.endsWith('/planning/bootstrap')) return response({ drafts: ++bootstraps === 1 ? [draft('A')] : [] });
    if (url.includes('/planning/drafts/')) return response(draft('A'));
    if (url.endsWith('/working-plan')) return old.promise;
    return response(null);
  });
  const first = panel.sync('A');
  await tick();
  await panel.sync('B');
  old.resolve(response(working('A', 'revision-A')));
  await first;
  assert.equal(publicView.workingView('A'), null);
  assert.equal(publicView.workingView('B'), null);
  assert.equal(publicView.hasDraft(), false);
});

test('failed or mismatched reads keep the last coherent view until the next refresh', async () => {
  let version = 1;
  let view = working('A', 'revision-1');
  const { panel, publicView, poll } = surface(async url => {
    if (url.endsWith('/planning/bootstrap')) return response({ drafts: [draft('A')] });
    if (url.includes('/planning/drafts/')) return response(draft('A', version));
    if (url.endsWith('/working-plan')) {
      if (!view) throw new Error('network unavailable');
      return response(view);
    }
  });
  await panel.sync('A');
  panel.setSnapshotActive(true);
  version = 2;
  view = working('A', 'revision-3', false, 3);
  poll();
  await tick();
  assert.equal(publicView.workingView('A').working_revision_id, 'revision-1');
  view = null;
  poll();
  await tick();
  assert.equal(publicView.workingView('A').working_revision_id, 'revision-1');
  version = 3;
  view = working('A', 'revision-3', false, 3);
  poll();
  await tick();
  assert.equal(publicView.workingView('A').requirements_version, 3);
  assert.equal(publicView.workingView('A').delivery.can_generate_report, false);
});

test('load failure shows a retryable error; retry succeeds and clears the error', async () => {
  let bootstraps = 0;
  const { panel, status } = surface(async url => {
    if (url.endsWith('/planning/bootstrap')) {
      return ++bootstraps === 1
        ? Promise.reject(Object.assign(new Error('boom'), { status: 500 }))
        : response({ drafts: [draft('A')] });
    }
    if (url.includes('/planning/drafts/')) return response(draft('A'));
    if (url.endsWith('/working-plan')) return response(working('A', 'revision-1'));
    return response(null);
  });
  await panel.sync('A');
  assert.equal(status.error, true);
  assert.match(statusText(status), /加载失败/);
  const retry = status.children.find(child => child.tag === 'button');
  assert.ok(retry, 'failure status must expose an inline retry button');
  assert.equal(retry.textContent, '重试');
  retry.handlers.click();
  await flush();
  assert.equal(status.error, false);
  assert.equal(status.textContent, '');
  assert.equal(status.children.length, 0);
});

test('unauthorized load failure points to login and stays retryable', async () => {
  const { panel, status } = surface(async url => {
    if (url.endsWith('/planning/bootstrap')) {
      return Promise.reject(Object.assign(new Error('boom'), { status: 401 }));
    }
    return response(null);
  });
  await panel.sync('A');
  assert.equal(status.error, true);
  assert.match(statusText(status), /请先登录/);
  assert.ok(status.children.some(child => child.tag === 'button'));
});

test('polling failures surface one retryable notice and recover on the next success', async () => {
  let failDraft = false;
  const { panel, publicView, poll, status } = surface(async url => {
    if (url.endsWith('/planning/bootstrap')) return response({ drafts: [draft('A')] });
    if (url.includes('/planning/drafts/')) {
      if (failDraft) throw new Error('network unavailable');
      return response(draft('A'));
    }
    if (url.endsWith('/working-plan')) return response(working('A', 'revision-1'));
    return response(null);
  });
  await panel.sync('A');
  assert.equal(status.error, false);
  panel.setSnapshotActive(true);
  failDraft = true;
  poll();
  await flush();
  assert.equal(status.error, true, 'first polling failure surfaces a retryable notice');
  const retryButtons = () => status.children.filter(child => child.tag === 'button').length;
  const firstCount = retryButtons();
  poll();
  await flush();
  assert.equal(status.error, true);
  assert.equal(retryButtons(), firstCount, 'repeated failures do not stack more notices');
  assert.equal(publicView.workingView('A').working_revision_id, 'revision-1',
    'last coherent view is kept while polling fails');
  failDraft = false;
  poll();
  await flush();
  assert.equal(status.error, false, 'next successful poll clears the notice');
  assert.equal(status.textContent, '');
});

test('dead start/cancel/action-bar wiring is gone while the report bridge stays', () => {
  ['data-ph-plan="start"', 'data-ph-plan="cancel-run"', 'data-ph-plan="start-note"',
    'data-ph-plan="action-bar"', 'setStartButton', 'function onStart', 'state.starting',
    'autoOpenedSnapshotFor',
  ].forEach(dead => assert.ok(!source.includes(dead), `dead symbol must be removed: ${dead}`));
  ['onReportRequest', 'requestReport', 'setStatusError', 'autoOpenedThreads',
  ].forEach(alive => assert.ok(source.includes(alive), `kept symbol must exist: ${alive}`));
});

test('working-plan auto-opens the snapshot once per thread and survives thread switches', async () => {
  let opens = 0;
  let revision = 1;
  let thread = 'A';
  const { panel, window } = surface(async url => {
    if (url.endsWith('/planning/bootstrap')) return response({ drafts: [draft(thread, revision)] });
    if (url.includes('/planning/drafts/')) return response(draft(thread, revision));
    if (url.endsWith('/working-plan')) return response(working(thread, 'revision-' + revision, true, revision));
    return response(null);
  });
  window.WorkbenchReportPanel = { openSnapshot: () => { opens += 1; return true; } };
  await panel.sync('A');
  assert.equal(opens, 1, 'first working revision opens the snapshot once');
  revision = 2;
  await panel.sync('A');
  assert.equal(opens, 1, 'a new working revision in the same thread does not reopen');
  thread = 'B';
  await panel.sync('B');
  assert.equal(opens, 2, 'another thread gets exactly one auto-open of its own');
  thread = 'A';
  await panel.sync('A');
  assert.equal(opens, 2, 'switching back to an opened thread does not reopen');
});

test('auto-open budget is not consumed when the host cannot open the snapshot', async () => {
  let opens = 0;
  let revision = 1;
  const { panel, window } = surface(async url => {
    if (url.endsWith('/planning/bootstrap')) return response({ drafts: [draft('A', revision)] });
    if (url.includes('/planning/drafts/')) return response(draft('A', revision));
    if (url.endsWith('/working-plan')) return response(working('A', 'revision-' + revision, true, revision));
    return response(null);
  });
  // 无右栏宿主（或窄视口不允许自动掀开）：openSnapshot 缺位/返回 false。
  await panel.sync('A');
  assert.equal(opens, 0);
  window.WorkbenchReportPanel = { openSnapshot: () => { opens += 1; return true; } };
  revision = 2;
  await panel.sync('A');
  assert.equal(opens, 1, 'a later sync still opens the snapshot once conditions allow it');
});
