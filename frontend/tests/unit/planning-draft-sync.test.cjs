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
const draft = (thread, version = 1) => ({ draft_id: 'draft-' + thread, thread_id: thread, status: 'ready',
  version, readiness: { ready: true, summary_lines: [], missing_labels: [] } });
const working = (thread, revision, canGenerate = true, version = 1) => ({
  draft_id: 'draft-' + thread, working_revision_id: revision, requirements_version: version,
  days: [{ day_index: 1, items: [{ kind: 'rest', title: '休息' }] }],
  delivery: { can_generate_report: canGenerate },
});

function surface(fetch) {
  let interval;
  const window = { getCsrfToken: () => 'test-csrf',
    setInterval(callback) { interval = callback; return 1; }, clearInterval() {} };
  const context = vm.createContext({ window, Headers, fetch,
    document: { addEventListener() {}, cookie: '' } });
  vm.runInContext(source, context);
  const root = { dataset: {}, querySelector: () => null, classList: { toggle() {} } };
  const panel = window.HeritagePlanningDraft.init([root], { autoLoad: false })[0];
  return { panel, publicView: window.HeritagePlanningDraft, poll: () => interval() };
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
