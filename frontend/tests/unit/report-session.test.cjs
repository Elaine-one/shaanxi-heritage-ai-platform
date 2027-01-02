/* 共享会话控制器行为测试：真实生产模块，不伪造 DOM。 */
'use strict';
const test = require('node:test');
const assert = require('node:assert');
const session = require('../../js/shared/report-session.js');

test('header and sidebar resolve the same title including local renames', () => {
  const thread = {title: '服务端标题', display_metadata: {title: '旧标题'}};
  assert.equal(session.threadTitle(thread, '  自定义标题  '), '自定义标题');
  assert.equal(session.threadTitle(thread, ' '), '服务端标题');
  assert.equal(session.threadTitle({display_metadata: {title: '初始标题'}}), '初始标题');
  assert.equal(session.threadTitle(null), '非遗对话');
});

test('history distinguishes waiting for an answer from background execution', () => {
  const entry = session.stateFor(session.createSessionState(), 't-status');
  assert.equal(session.entryStatusView(entry), null);
  session.beginRun(entry, 'run-status');
  assert.deepEqual(session.entryStatusView(entry), {kind: 'running', label: '处理中'});
  session.markRunWaiting(entry, 'run-status');
  assert.deepEqual(session.entryStatusView(entry), {kind: 'waiting', label: '待回答'});
  session.reclaimRun(entry, 'run-status');
  assert.equal(session.entryStatusView(entry).kind, 'waiting');
  session.endRun(entry);
  assert.equal(session.entryStatusView(entry), null);
});

test('switching waits only for run creation, not the whole reply or answer', () => {
  const entry = session.stateFor(session.createSessionState(), 't-switch');
  session.tryBeginSend(entry);
  assert.equal(session.canSwitch(entry), false, '尚未拿到 run_id 时保持原会话');
  session.beginRun(entry, 'run-switch');
  assert.equal(session.canSwitch(entry), true);
  session.markRunWaiting(entry, 'run-switch');
  assert.equal(session.canSwitch(entry), true);
  assert.equal(session.canSend(entry), false, '可切换不代表可重复发起 Run');
});

test('planning surface follows successful writes and ignores reads/failures', () => {
  for (const name of ['start_planning', 'update_draft']) {
    assert.equal(session.planningToolEffect({ name, ok: true }), 'requirements');
  }
  for (const name of ['replace_itinerary_days', 'add_activities',
    'update_activity', 'remove_activities', 'reorder_activities', 'move_activity', 'apply_timeline']) {
    assert.equal(session.planningToolEffect({ name, ok: true }), 'working');
  }
  // 退役工具名不再映射(旧名残留会静默失效,故反向断言)
  assert.equal(session.planningToolEffect({ name: 'edit_working_draft', ok: true }), null);
  assert.equal(session.planningToolEffect({ name: 'save_travel_report', ok: true }), null);
  for (const payload of [null, { name: 'read_working_draft', ok: true },
    { name: 'preview_timeline', ok: true }, { name: 'apply_timeline', ok: false },
    { name: 'replace_itinerary_days', ok: false }, { name: 'update_draft', ok: 'false' }]) {
    assert.equal(session.planningToolEffect(payload), null);
  }
});

test('per-thread draft is isolated and never overwritten by callbacks', () => {
  const state = session.createSessionState();
  session.setDraft(state, 't1', '第一条草稿');
  session.setDraft(state, 't2', '另一个会话');
  assert.strictEqual(session.draftOf(state, 't1'), '第一条草稿');
  // 报告回调 / 运行结束不覆盖草稿
  session.stateFor(state, 't1').running = true;
  session.stateFor(state, 't1').report = { operation_id: 'op' };
  assert.strictEqual(session.draftOf(state, 't1'), '第一条草稿');
  session.dropThread(state, 't1');
  assert.strictEqual(session.draftOf(state, 't1'), '');
  assert.strictEqual(session.draftOf(state, 't2'), '另一个会话');
});

test('input stays editable during runs; send and stop are independent', () => {
  const state = session.createSessionState();
  const entry = session.stateFor(state, 't1');
  assert.strictEqual(session.canEdit(entry), true);
  entry.running = true;
  entry.activeRunId = 'run-1';
  assert.strictEqual(session.canSend(entry), false);
  assert.strictEqual(session.canStop(entry), true);
  entry.cancelling = true;
  assert.strictEqual(session.canStop(entry), false);
  entry.running = false;
  entry.activeRunId = null;
  assert.strictEqual(session.canSend(entry), true);
  assert.strictEqual(session.canStop(entry), false);
});

test('run lifecycle keeps the guard while a subscription is unverified', () => {
  const state = session.createSessionState();
  const entry = session.stateFor(state, 't1');
  session.beginRun(entry, 'run-1');
  assert.strictEqual(entry.running, true);
  assert.strictEqual(entry.activeRunId, 'run-1');
  assert.strictEqual(entry.executionState, 'running');
  assert.strictEqual(session.canSend(entry), false);
  assert.strictEqual(session.canStop(entry), true);
  // 2026-11-08：运行中允许切走（服务端 Run 继续处理），不再锁住切换。
  assert.strictEqual(session.canSwitch(entry), true);

  session.markRunUnverified(entry);
  assert.strictEqual(entry.running, true);
  assert.strictEqual(entry.activeRunId, 'run-1');
  assert.strictEqual(entry.executionState, 'unverified');
  assert.strictEqual(session.canSend(entry), false);
  assert.strictEqual(session.canStop(entry), true);
  assert.strictEqual(session.canSwitch(entry), true);

  session.markRunWaiting(entry);
  assert.strictEqual(entry.executionState, 'waiting_for_user');
  assert.strictEqual(entry.activeRunId, 'run-1');
  assert.strictEqual(session.canSend(entry), false);
  assert.strictEqual(session.canStop(entry), true);
  assert.strictEqual(session.canSwitch(entry), true);

  session.endRun(entry);
  assert.strictEqual(entry.running, false);
  assert.strictEqual(entry.activeRunId, null);
  assert.strictEqual(entry.executionState, null);
  assert.strictEqual(session.canSend(entry), true);
  assert.strictEqual(session.canStop(entry), false);
});

test('re-checking an unverified run does not claim it is running again', () => {
  const state = session.createSessionState();
  const entry = session.stateFor(state, 't-reclaim');
  session.beginRun(entry, 'run-7');
  session.markRunUnverified(entry, 'run-7');
  assert.strictEqual(session.canSwitch(entry), true);

  // 断流后的有界核对：保留守卫与 run_id，但仍未核实，不重新锁住切换。
  session.reclaimRun(entry, 'run-7');
  assert.strictEqual(entry.running, true);
  assert.strictEqual(entry.activeRunId, 'run-7');
  assert.strictEqual(entry.executionState, 'unverified');
  assert.strictEqual(session.canStop(entry), true);
  assert.strictEqual(session.canSwitch(entry), true);

  // 订阅真正打开才算恢复连通。
  session.markRunRunning(entry, 'run-7');
  assert.strictEqual(entry.executionState, 'running');
  assert.strictEqual(session.canSwitch(entry), true);
});

test('reclaiming a waiting run keeps the answerable state', () => {
  const state = session.createSessionState();
  const entry = session.stateFor(state, 't-wait');
  session.markRunWaiting(entry, 'run-8');
  session.reclaimRun(entry, 'run-8');
  assert.strictEqual(entry.executionState, 'waiting_for_user');
  assert.strictEqual(entry.activeRunId, 'run-8');
  assert.strictEqual(session.canSwitch(entry), true);
});

test('recovered waiting/unverified runs keep their run id from the authority', () => {  const state = session.createSessionState();
  const entry = session.stateFor(state, 't-rec');
  // 刷新恢复：本页没有 beginRun 过，服务端说它正在等答。
  session.markRunWaiting(entry, 'run-9');
  assert.strictEqual(entry.activeRunId, 'run-9');
  assert.strictEqual(session.canStop(entry), true, '停止必须打到原 Run');

  const other = session.stateFor(state, 't-rec2');
  session.markRunUnverified(other, 'run-10');
  assert.strictEqual(other.activeRunId, 'run-10');
  assert.strictEqual(session.canStop(other), true);

  // 不传 run_id 的旧调用不得清掉已知的归属。
  session.markRunUnverified(entry);
  assert.strictEqual(entry.activeRunId, 'run-9');
});

test('run lifecycle is per Thread; A unverified never unlocks B or resets A', () => {
  const state = session.createSessionState();
  const a = session.stateFor(state, 't-a');
  const b = session.stateFor(state, 't-b');
  session.beginRun(a, 'run-a');
  session.markRunUnverified(a);
  assert.strictEqual(a.running, true);
  assert.strictEqual(b.running, false);
  assert.strictEqual(session.canSend(b), true);
  assert.strictEqual(session.canSwitch(a), true);
  session.endRun(a);
  assert.strictEqual(a.running, false);
  assert.strictEqual(b.running, false);
});

test('unified submit guard prevents double submit and second run', () => {
  const state = session.createSessionState();
  const entry = session.stateFor(state, 't1');
  assert.strictEqual(session.tryBeginSend(entry), true);
  assert.strictEqual(session.tryBeginSend(entry), false, '同一点击的重复提交被拒绝');
  session.endSend(entry);
  assert.strictEqual(session.tryBeginSend(entry), true);
  entry.running = true;
  session.endSend(entry);
  assert.strictEqual(session.tryBeginSend(entry), false, '运行中不接受下一条普通消息');
  session.endSend(entry);
});

test('progress phrases use business stages without internal names', () => {
  const cases = {
    prepare_travel_report: '正在整理攻略…',
    begin_report_task: '正在整理攻略…',
    replace_itinerary_days: '正在完善行程安排…',
    update_activity: '正在完善行程安排…',
    preview_timeline: '正在核算时间安排…',
    apply_timeline: '正在完善行程安排…',
    start_planning: '正在确认出行需求…',
    update_draft: '正在确认出行需求…',
    lookup_travel_route: '正在核查交通衔接…',
    amap_maps_direction_walking: '正在核查交通衔接…',
    lookup_travel_weather: '正在核实天气信息…',
    fetch_webpage: '正在核实地点与开放信息…',
    amap_maps_search_detail: '正在核实地点与开放信息…',
    internet_search: '正在核实地点与开放信息…',
    query_heritage_graph: '正在筛选非遗体验…',
    get_favorites: '正在整理偏好与资料…',
    load_skill: '正在整理偏好与资料…',
    unknown_internal_name: '正在准备回复…',
    '': '正在准备回复…',
  };
  for (const [tool, expected] of Object.entries(cases)) {
    assert.strictEqual(session.progressLabel(tool), expected, tool);
  }
  for (const banned of ['正在调用工具', '加载技能', '工具 ']) {
    for (const label of Object.values(cases)) {
      assert.ok(!label.includes(banned), `${label} 不应包含内部文案 ${banned}`);
    }
  }
});

test('report card separates saved state from assessment and builds stable urls', () => {
  const saved = session.reportCardModel({
    operation_id: 'op-1', status: 'saved', assessment: 'partial',
    report_version: 3, content_url: '/api/v1/artifacts/a-1/content',
    source_revision_id: 'revision-1', run: { run_id: 'r1', status: 'completed' },
  }, 'revision-2');
  assert.strictEqual(saved.saved, true);
  assert.strictEqual(saved.assessment, 'partial');
  assert.ok(saved.headline.includes('第 3 版'));
  assert.strictEqual(saved.contentUrl, '/api/v1/artifacts/a-1/content');
  assert.strictEqual(saved.downloadUrl, '/api/v1/artifacts/a-1/content?download=1');
  // 2026-11-08 阅读统一：不再用"已保存预览/待落实"组合词；
  // 有 pending_count 就说具体数量，没有就如实指向报告内标注。
  assert.match(saved.assessmentText, /还需要核实或确认/);
  assert.ok(!saved.assessmentText.includes('预览'));
  const counted = session.reportCardModel({
    operation_id: 'op-1c', status: 'saved', assessment: 'partial',
    report_version: 3, content_url: '/api/v1/artifacts/a-1/content',
    pending_count: 5,
  });
  assert.strictEqual(counted.pendingCount, 5);
  assert.match(counted.assessmentText, /5 项安排待确认/);
  const mixed = session.reportCardModel({
    operation_id: 'op-1m', status: 'saved', assessment: 'needs_decision',
    report_version: 4, content_url: '/api/v1/artifacts/a-1m/content',
    pending_count: 1, route_unmeasured_count: 2, verification_count: 1,
  });
  assert.strictEqual(mixed.routeUnmeasuredCount, 2);
  assert.strictEqual(mixed.verificationCount, 1);
  assert.match(mixed.assessmentText, /1 项安排待确认/);
  assert.match(mixed.assessmentText, /2 段交通路线未测量/);
  assert.match(mixed.assessmentText, /1 项其他信息待核实/);
  assert.ok(!/2 项安排/.test(mixed.assessmentText), '未测量交通不混入待确认数量');

  const running = session.reportCardModel({ operation_id: 'op-2', status: 'open',
    run: { run_id: 'r2', status: 'running' } });
  assert.strictEqual(running.saved, false);
  assert.strictEqual(running.headline, '正在生成攻略…');

  const failed = session.reportCardModel({ operation_id: 'op-3', status: 'failed' });
  assert.strictEqual(failed.saved, false);
  // 服务端 latest 端点为非 saved 状态携带 last_saved——
  // 前端入口指向最新成功报告（更新失败不丢成果）。
  assert.match(failed.headline, /未完成保存/);
  const failedWithLast = session.reportCardModel({ operation_id: 'op-4', status: 'failed',
    last_saved: { artifact_id: 'a-9', report_version: 2, assessment: 'partial',
                  source_revision_id: 'revision-2', content_url: '/api/v1/artifacts/a-9/content' } },
    'revision-2');
  assert.strictEqual(failedWithLast.saved, false);
  assert.match(failedWithLast.headline, /第 2 版/);
  assert.strictEqual(failedWithLast.contentUrl, '/api/v1/artifacts/a-9/content');
  assert.strictEqual(failedWithLast.downloadUrl, '/api/v1/artifacts/a-9/content?download=1');
  assert.strictEqual(failedWithLast.hasRecoverableReport, true);

  assert.strictEqual(session.reportCardModel(null), null);
  assert.strictEqual(saved.outdated, true);
  assert.strictEqual(failedWithLast.outdated, false);
});

test('report action submits only a report-eligible displayed source', () => {
  const view = { working_revision_id: 'revision-2', requirements_version: 5,
    delivery: { can_generate_report: true } };
  assert.deepEqual(session.reportActionFor(view), {
    purpose: 'draft', expected_revision_id: 'revision-2', expected_draft_version: 5,
    style: null,
  });
  assert.equal(session.reportActionFor({ ...view, requirements_version: null }), null);
  assert.equal(session.reportActionFor({ ...view, delivery: { can_generate_report: false } }), null);
});

test('report action and card carry the report style with safe degradation', () => {
  const base = { working_revision_id: 'revision-3', requirements_version: 2,
    delivery: { can_generate_report: true, style: 'travel-magazine' } };
  assert.equal(session.reportActionFor(base).style, 'travel-magazine');
  // 未知值不透传：归一为 null，由服务端按默认风格处理，前端不猜默认值。
  assert.equal(session.reportActionFor(
    { ...base, delivery: { can_generate_report: true, style: 'diy-scrapbook' } }).style, null);
  // delivery 缺 style 字段（旧接口）时安全降级为 null。
  assert.equal(session.reportActionFor(
    { ...base, delivery: { can_generate_report: true } }).style, null);

  const saved = session.reportCardModel({
    operation_id: 'op-st1', status: 'saved', report_version: 7,
    content_url: '/api/v1/artifacts/a-st1/content', style: 'professional-handbook',
  });
  assert.equal(saved.style, 'professional-handbook');
  assert.equal(session.reportCardModel({
    operation_id: 'op-st2', status: 'saved', report_version: 8, style: 'mystery-style',
  }).style, null, '未知风格不透传');
  // 未保存（更新失败）时风格跟随上一份成功报告，与查看入口同源。
  const failed = session.reportCardModel({ operation_id: 'op-st3', status: 'failed',
    last_saved: { report_version: 6, style: 'travel-magazine',
                  content_url: '/api/v1/artifacts/a-st3/content' } });
  assert.equal(failed.style, 'travel-magazine');
  // 尚无任何成功报告（生成中）时没有风格可投影。
  assert.equal(session.reportCardModel({
    operation_id: 'op-st4', status: 'open', run: { status: 'running' },
  }).style, null);
});

test('event tracker deduplicates replayed frames per run', () => {
  const tracker = session.createEventTracker();
  assert.strictEqual(tracker.accept('r1', 1), true);
  assert.strictEqual(tracker.accept('r1', 1), false, '重连重复帧被丢弃');
  assert.strictEqual(tracker.accept('r1', 2), true);
  assert.strictEqual(tracker.accept('r2', 1), true, '不同 Run 互不影响');
  tracker.forget('r1');
  assert.strictEqual(tracker.accept('r1', 1), true, '遗忘后允许重建订阅');
});

test('saved card cannot hide review gaps or unavailable review behind success', () => {
  const gapped = session.reportCardModel({
    operation_id: 'op-g', status: 'saved', assessment: 'partial', report_version: 4,
    content_url: '/api/v1/artifacts/a-g/content',
    review: { review_id: 'rv-g', status: 'insufficient', coverage: 'truncated',
              gaps: [{ kind: 'gap', aspect: 'evidence', detail: '引用原文未命中任何项目字段' }],
              unsupported_core: [0] },
  });
  assert.strictEqual(gapped.saved, true);
  assert.match(gapped.headline, /第 4 版/);
  assert.match(gapped.assessmentText, /还需要核实或确认/);
  assert.match(gapped.reviewText, /审阅/);
  assert.match(gapped.reviewText, /引用原文未命中/);

  const unavailable = session.reportCardModel({
    operation_id: 'op-u', status: 'saved', assessment: 'partial', report_version: 5,
    content_url: '/api/v1/artifacts/a-u/content',
    review: { status: 'unavailable', coverage: 'complete', reason: 'review_output_invalid' },
  });
  assert.match(unavailable.reviewText, /审阅不可用|未完成独立审阅/);

  const accepted = session.reportCardModel({
    operation_id: 'op-c', status: 'saved', assessment: 'complete', report_version: 6,
    content_url: '/api/v1/artifacts/a-c/content',
    review: { review_id: 'rv-c', status: 'ok', coverage: 'complete', gaps: [], unsupported_core: [] },
  });
  assert.strictEqual(accepted.reviewText, '');
});


test('draft report card distinguishes preview, decision and complete states', () => {
  const partial = session.draftReportCard({
    delivery: { report_readiness: 'partial', advisories: [] },
    missingDays: [2, 3], plannedDays: [1], findings: [],
  });
  assert.equal(partial.readiness, 'partial');
  assert.match(partial.headline, /行程尚未排完/);
  assert.match(partial.headline, /已安排第 1 天/);
  assert.match(partial.headline, /还缺第 2–3 天/);
  assert.equal(partial.buttonText, '生成预览稿');
  assert.equal(partial.prompt, '帮我生成攻略预览');
  assert.equal(partial.secondary, true);
  assert.match(partial.note, /继续完善行程/);

  // 日期已覆盖但仍有路线/核实缺口：不能误写成“尚未排完”
  const gap = session.draftReportCard({
    delivery: { report_readiness: 'partial' },
    plannedDays: [1, 2, 3, 4, 5, 6], missingDays: [], requestedDays: [1, 2, 3, 4, 5, 6],
  });
  assert.equal(gap.readiness, 'partial');
  assert.match(gap.headline, /日期已覆盖/);
  assert.match(gap.headline, /缺口待核实/);
  assert.doesNotMatch(gap.headline, /尚未排完/);
  assert.equal(gap.buttonText, '生成预览稿');

  const decision = session.draftReportCard({
    delivery: { report_readiness: 'needs_decision' },
    findings: [{ code: 'opening_hours_conflict', category: 'decision',
      message: '第 1 天「博物馆」13:30 不开放' }],
  });
  assert.equal(decision.readiness, 'needs_decision');
  assert.match(decision.headline, /需要确认的安排：第 1 天/);
  assert.equal(decision.buttonText, '生成待确认版攻略');
  assert.equal(decision.prompt, '帮我生成攻略');

  const complete = session.draftReportCard({
    delivery: { report_readiness: 'complete' },
  });
  assert.equal(complete.readiness, 'complete');
  assert.match(complete.headline, /全部日期已安排/);
  assert.equal(complete.buttonText, '生成攻略');
  assert.equal(complete.secondary, false);

  // 非连续日期按连续段展示，不能把缺口藏在看似连续的范围里
  const nonContiguous = session.draftReportCard({
    delivery: { report_readiness: 'partial' },
    plannedDays: [1, 2, 4], missingDays: [3], requestedDays: [1, 2, 3, 4],
  });
  assert.match(nonContiguous.headline, /已安排第 1–2、4 天/);
  assert.match(nonContiguous.headline, /还缺第 3 天/);

  const daysUnknown = session.draftReportCard({
    delivery: { report_readiness: 'partial' },
    plannedDays: [1], missingDays: [], requestedDays: [],
  });
  assert.match(daysUnknown.headline, /行程天数尚未确定/);

  // 旧接口缺 report_readiness 时按缺失日期回退为预览
  const fallback = session.draftReportCard({
    delivery: { itinerary_state: 'partial' }, missingDays: [2],
  });
  assert.equal(fallback.readiness, 'partial');
});

test('waiting/unverified confirmation clears a stale cancelling flag', () => {
  const entry = session.stateFor(session.createSessionState(), 't-cancel');
  session.beginRun(entry, 'run-c');
  session.markRunCancelling(entry, 'run-c');
  assert.deepEqual(session.entryStatusView(entry), {kind: 'stopping', label: '正在停止'});
  assert.equal(session.canStop(entry), false);
  session.markRunUnverified(entry, 'run-c');
  assert.equal(entry.cancelling, false);
  assert.equal(session.canStop(entry), true);
  assert.equal(session.entryStatusLabel(entry), '处理中');
  session.markRunCancelling(entry, 'run-c');
  session.markRunWaiting(entry, 'run-c');
  assert.equal(entry.cancelling, false);
  assert.equal(session.entryStatusLabel(entry), '待回答');
});

test('report snapshot model unifies generation, view, update and version actions', () => {
  const action = {working_revision_id: 'rev-2', requirements_version: 3,
    delivery: {can_generate_report: true}};
  const saved = {
    operation_id: 'op-saved', status: 'saved', assessment: 'partial',
    report_version: 2, content_url: '/api/v1/artifacts/a2/content',
    source_revision_id: 'rev-2',
  };
  const base = {
    workingRevisionId: 'rev-2', reportAction: action,
    delivery: {can_generate_report: true, report_readiness: 'complete'},
  };

  const current = session.reportSnapshotModel({...base, latest: saved});
  assert.equal(current.kind, 'saved_current');
  assert.equal(current.primary.action, 'view');
  assert.equal(current.primary.label, '查看攻略');
  assert.equal(current.secondary.action, 'generate');
  assert.equal(current.secondary.label, '生成新版本');

  const outdated = session.reportSnapshotModel({
    ...base, latest: {...saved, source_revision_id: 'rev-1'},
  });
  assert.equal(outdated.kind, 'saved_outdated');
  assert.equal(outdated.outdated, true);
  assert.equal(outdated.primary.action, 'generate');
  assert.equal(outdated.primary.label, '更新攻略');
  assert.equal(outdated.secondary.action, 'view');
  assert.equal(outdated.secondary.label, '查看当前攻略');

  const blocked = session.reportSnapshotModel({
    ...base, latest: {...saved, source_revision_id: 'rev-1'},
    reportAction: null,
    delivery: {can_generate_report: false, blockers: [{code: 'requirements_changed'}]},
  });
  assert.equal(blocked.kind, 'saved_outdated_blocked');
  assert.equal(blocked.primary.label, '查看攻略');
  assert.equal(blocked.primary.action, 'view');
  assert.equal(blocked.secondary, null);

  const generating = session.reportSnapshotModel({
    ...base, latest: {operation_id: 'op-open', status: 'open', run: {status: 'running'}},
  });
  assert.equal(generating.kind, 'generating');
  assert.equal(generating.primary, null);
  assert.match(generating.headline, /正在生成攻略/);

  const regenerating = session.reportSnapshotModel({
    ...base, latest: {
      operation_id: 'op-open-prev', status: 'open', run: {status: 'running'},
      last_saved: {
        artifact_id: 'a2', report_version: 2, assessment: 'partial',
        source_revision_id: 'rev-2', content_url: '/api/v1/artifacts/a2/content',
      },
    },
  });
  assert.equal(regenerating.kind, 'generating');
  assert.equal(regenerating.primary, null);
  assert.equal(regenerating.contentUrl, '/api/v1/artifacts/a2/content');
  assert.equal(regenerating.secondary.action, 'view');
  assert.equal(regenerating.secondary.label, '查看上一份攻略');

  const failedWithSaved = session.reportSnapshotModel({
    ...base,
    latest: {operation_id: 'op-failed-saved', status: 'failed', last_saved: {
      artifact_id: 'a2', report_version: 2, assessment: 'partial',
      source_revision_id: 'rev-2', content_url: '/api/v1/artifacts/a2/content'}},
  });
  assert.equal(failedWithSaved.kind, 'failed_with_saved');
  assert.equal(failedWithSaved.primary.label, '重新生成攻略');
  assert.equal(failedWithSaved.secondary.label, '查看已有攻略');

  const failedNoSaved = session.reportSnapshotModel({
    ...base, latest: {operation_id: 'op-failed', status: 'failed'},
  });
  assert.equal(failedNoSaved.kind, 'failed');
  assert.equal(failedNoSaved.primary.action, 'generate');

  const none = session.reportSnapshotModel({...base, latest: null});
  assert.equal(none.kind, 'none');
  assert.equal(none.primary.label, '生成攻略');

  const noAction = session.reportSnapshotModel({
    ...base, latest: null, reportAction: null,
    delivery: {can_generate_report: false, blockers: [{code: 'requirements_changed'}]},
  });
  assert.equal(noAction.kind, 'blocked');
  assert.equal(noAction.primary, null);
  assert.equal(noAction.blockers.length, 1);
});
