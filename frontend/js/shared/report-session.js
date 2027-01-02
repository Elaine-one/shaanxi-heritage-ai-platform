/* 共享会话状态控制器：两入口共用的状态推导，不是第二数据源。
 *
 * 服务端资源（Run/ReportOperation/Artifact/Transcript）是唯一真相；本模块
 * 只把它们归并成 canEdit/canSend/canStop 与报告卡片模型，并承载按 Thread
 * 隔离的未发送草稿。页面只做布局适配，不各自复制 busy/恢复规则。
 *
 * Node 可测（CommonJS 导出）；浏览器挂 window.C71Session。
 */
(function (root, factory) {
  if (typeof module === 'object' && module.exports) {
    module.exports = factory();
  } else {
    root.C71Session = factory();
  }
})(typeof self !== 'undefined' ? self : this, function () {
  'use strict';

  var ASSESSMENT_TEXT = {
    complete: '攻略已生成并保存，可查看或下载。',
    // partial/needs_decision 都可能以 saved 落库，措辞与"攻略已保存"一致；
    // partial 不承诺"报告里逐条标注"（部分类别只有状态条）。
    partial: '攻略已保存；其中部分安排还需要核实或确认。',
    needs_decision: '攻略已保存（待确认版）：还需要你确认几项核心安排，再生成最终版。',
  };

  /* 已保存 ≠ 没有待确认/待核实：三类数量分开表达，避免把未测量交通
     混进“待确认事项”，也避免与工作稿面板口径不一致。
     - pendingCount：需要用户确认/动作的事项；
     - routeUnmeasuredCount：尚未测量路线的交通段；
     - verificationCount：其他待核实信息。 */
  function issueSummaryParts(pendingCount, routeUnmeasuredCount, verificationCount) {
    var parts = [];
    if (Number.isInteger(pendingCount) && pendingCount > 0) {
      parts.push(pendingCount + ' 项安排待确认');
    }
    if (Number.isInteger(routeUnmeasuredCount) && routeUnmeasuredCount > 0) {
      parts.push(routeUnmeasuredCount + ' 段交通路线未测量');
    }
    if (Number.isInteger(verificationCount) && verificationCount > 0) {
      parts.push(verificationCount + ' 项其他信息待核实');
    }
    return parts;
  }

  function assessmentTextFor(assessment, pendingCount, routeUnmeasuredCount,
                              verificationCount) {
    var parts = issueSummaryParts(
      pendingCount, routeUnmeasuredCount, verificationCount);
    if (parts.length && assessment === 'needs_decision') {
      return '攻略已保存（待确认版）：' + parts.join('、')
        + '，确认后再生成最终版。';
    }
    if (parts.length && assessment === 'partial') {
      return '攻略已保存；其中 ' + parts.join('、') + '。';
    }
    return ASSESSMENT_TEXT[assessment] || '';
  }

  function createSessionState() {
    return { threads: {} };
  }

  function stateFor(state, threadId) {
    if (!threadId) return null;
    if (!state.threads[threadId]) {
      state.threads[threadId] = {
        draft: '',            // 未发送草稿（按 Thread 隔离）
        running: false,       // 当前 Run 在途（服务端权威，不由订阅结束推断）
        activeRunId: null,    // 当前服务端 Run；断流后仍保留
        executionState: null, // running | waiting_for_user | unverified | null
        waiting: null,        // 待答交互（waiting_for_user）
        cancelling: false,
        report: null,         // 最新报告操作投影
      };
    }
    return state.threads[threadId];
  }

  function dropThread(state, threadId) {
    delete state.threads[threadId];
  }

  function draftOf(state, threadId) {
    var entry = stateFor(state, threadId);
    return entry ? entry.draft : '';
  }

  function setDraft(state, threadId, text) {
    stateFor(state, threadId).draft = String(text == null ? '' : text);
  }

  /* canEdit：回复期间输入框保持可编辑（用户可以写下一条）。
     canSend：当前 Run 终止且未被占用才允许提交下一条普通消息；
     waiting 的回答经交互卡恢复同一 Run，不走 canSend。
     canStop：独立于发送——Run 在途且尚未在取消中即可停止。 */
  function canEdit(entry) {
    return true;
  }

  function canSend(entry) {
    return !entry || (!entry.running && !entry.submitting);
  }

  function canStop(entry) {
    return !!(entry && entry.running && entry.activeRunId && !entry.cancelling);
  }

  /* A local subscription ending is not a server Run ending. The page keeps
     the Run guard until the authoritative status is terminal. Switching
     conversations leaves that per-thread execution guard intact. */
  function beginRun(entry, runId) {
    if (!entry || !runId) return;
    entry.running = true;
    entry.activeRunId = runId;
    entry.executionState = 'running';
    entry.cancelling = false;
  }

  /* 挂起/未核实仍属于同一个服务端 Run：必须留住 run_id，否则停止入口会
     打到 /runs/null/cancel，刷新恢复后也认不出自己属于哪个 Run。 */
  function markRunWaiting(entry, runId) {
    if (!entry) return;
    entry.running = true;
    entry.cancelling = false;
    entry.executionState = 'waiting_for_user';
    if (runId) entry.activeRunId = runId;
  }

  function markRunUnverified(entry, runId) {
    if (!entry) return;
    entry.running = true;
    entry.cancelling = false;
    entry.executionState = 'unverified';
    if (runId) entry.activeRunId = runId;
  }

  /* 断流后的再次核对只是「我还在看这条 Run」：保留守卫与 run_id，但不把
     未核实改写成运行中——订阅尚未建立，服务端状态仍未核实。否则这条守卫
     会在核对期间错误地拒绝切换会话等合法操作。 */
  function reclaimRun(entry, runId) {
    if (!entry || !runId) return;
    entry.running = true;
    entry.activeRunId = runId;
    if (entry.executionState !== 'waiting_for_user') entry.executionState = 'unverified';
    entry.cancelling = false;
  }

  /* 订阅真正打开＝已恢复与服务端的连通，此刻才把未核实转回运行中。 */
  function markRunRunning(entry, runId) {
    if (!entry) return;
    entry.running = true;
    entry.executionState = 'running';
    entry.cancelling = false;
    if (runId) entry.activeRunId = runId;
  }

  function markRunCancelling(entry, runId) {
    if (!entry) return;
    entry.running = true;
    entry.cancelling = true;
    if (runId) entry.activeRunId = runId;
  }

  function endRun(entry) {
    if (!entry) return;
    entry.running = false;
    entry.activeRunId = null;
    entry.executionState = null;
    entry.cancelling = false;
  }

  function canSwitch(entry) {
    // 运行中允许切走（服务端 Run 继续处理）。
    // 只有提交中（POST 尚未返回）不能切——那意味着请求还在飞。
    // 切走后 SSE 订阅可能断开，切回时 recoverActiveRun 按服务端状态恢复。
    // submitting 覆盖发送到整轮收尾；已有 Run 时允许切换，服务端继续运行。
    // 仅尚未拿到 run_id 的创建请求保持原位，避免返回后把消息落到别的会话。
    return !entry || !entry.submitting || !!entry.activeRunId;
  }

  /* 侧栏状态标记：运行中 / 待回答 / 已保存。 */
  function entryStatusLabel(entry) {
    if (!entry) return null;
    if (entry.cancelling) return '正在停止';
    if (entry.executionState === 'waiting_for_user') return '待回答';
    if (entry.running) return '处理中';
    return null;
  }

  function threadTitle(thread, customTitle) {
    return String(customTitle || '').trim() || String(thread?.title || '').trim()
      || String(thread?.display_metadata?.title || '').trim() || '非遗对话';
  }

  function entryStatusView(entry) {
    const label = entryStatusLabel(entry);
    return label ? { label, kind: entry.cancelling ? 'stopping'
      : (entry.executionState === 'waiting_for_user' ? 'waiting' : 'running') } : null;
  }

  /* 点击发送 / Enter / 输入法统一走这一个守卫：提交中或运行中一律拒绝，
     不产生第二个 Run；输入法组合态由页面在 keydown 里用 isComposing 拦截。 */
  function tryBeginSend(entry) {
    if (!entry || entry.running || entry.submitting) return false;
    entry.submitting = true;
    return true;
  }

  function endSend(entry) {
    if (entry) entry.submitting = false;
  }

  /* 用户语义进度：按业务阶段聚合，不出现工具注册名、技能加载或内部记账词汇。
     同阶段多次工具调用由过程组件合并计数，未知过程使用简洁通用状态。 */
  function progressLabel(toolName) {
    var value = String(toolName || '');
    if (!value) return '正在准备回复…';
    if (value === 'ask_user') return '正在等待你的确认…';
    if (value === 'start_planning' || value === 'update_draft') return '正在确认出行需求…';
    if (value === 'prepare_travel_report' || value === 'begin_report_task') return '正在整理攻略…';
    if (value === 'save_travel_report') return '正在保存攻略…';
    if (['replace_itinerary_days', 'add_activities', 'update_activity',
         'remove_activities', 'reorder_activities', 'move_activity', 'apply_timeline'].includes(value)) {
      return '正在完善行程安排…';
    }
    if (value === 'read_working_draft') return '正在核对当前行程…';
    if (value === 'preview_timeline') return '正在核算时间安排…';
    if (['read_thread_research', 'get_favorites', 'load_skill', 'search_tools',
         'read_execution_history'].includes(value)) return '正在整理偏好与资料…';
    if (value.indexOf('route') >= 0 || value.indexOf('direction') >= 0
        || value.indexOf('distance') >= 0 || value.indexOf('transit') >= 0) {
      return '正在核查交通衔接…';
    }
    if (value.indexOf('graph') >= 0 || value.indexOf('knowledge') >= 0
        || value.indexOf('heritage') >= 0) return '正在筛选非遗体验…';
    if (value.indexOf('weather') >= 0) return '正在核实天气信息…';
    if (value.indexOf('webpage') >= 0 || value.indexOf('internet') >= 0
        || value.indexOf('search') >= 0 || value.indexOf('maps_') >= 0) {
      return '正在核实地点与开放信息…';
    }
    return '正在准备回复…';
  }

  var COVERAGE_TEXT = {
    baseline_unavailable: '更新基线不可用',
    user_request_missing: '缺少用户原文',
    days: '部分行程日未进入审阅',
    day_items: '部分活动未进入审阅',
    observations: '部分证据未进入审阅',
    requirements_snapshot: '需求快照被截断',
    report_expression: '报告表达被截断',
    checklist: '出发清单被截断',
    excerpt: '证据摘录被截断',
    quote: '引用原文被截断',
  };

  /* 已保存 ≠ 质量通过：把审阅状态与缺口摘出来，和成功文案同时显示。 */
  function reviewTextFor(review) {
    if (!review || !review.status) return '';
    var gaps = review.gaps || [];
    var details = review.coverage === 'truncated' ? (review.coverage_details || []) : [];
    if (review.status === 'ok' && !gaps.length && !details.length) return '';
    var parts = [];
    if (review.status === 'unavailable') parts.push('未完成独立审阅，本次质量未核实');
    else if (review.status === 'conflict') parts.push('审阅发现冲突，当前版本不应视为可交付');
    else if (review.status === 'insufficient') parts.push('审阅仍有待核实项');
    else parts.push('审阅覆盖不完整');
    var detail = (gaps[0] && gaps[0].detail) || COVERAGE_TEXT[details[0]] || '';
    // 审阅诊断可能带内部字段名；用户可见文案只保留可理解的结论。
    if (detail && /claim_audit|cited_observations|activity_fact|baseline|binding|quote|工作稿|技能/i.test(String(detail))) {
      detail = '部分核心安排缺少可核实的原文依据';
    }
    if (detail) parts.push(String(detail).slice(0, 120));
    return parts.join('：');
  }

  /* 报告风格公开枚举（与后端 ReportGoal.style 对齐）。风格是可选约定：
     服务端未提供或值不在枚举内时一律投影 null，前端不猜默认值、不把
     未知值透传给后端。 */
  var REPORT_STYLES = ['professional-handbook', 'travel-magazine'];

  function styleOrNull(value) {
    return REPORT_STYLES.indexOf(value) >= 0 ? value : null;
  }

  /* 报告卡片模型：saved 与 assessment 分开；report_outdated 表示工作稿
     又有修改；查看/下载入口永远指向已保存 Artifact，不依赖会失效的地址。 */
  function reportCardModel(latest, workingRevisionId) {
    if (!latest || !latest.operation_id) return null;
    var saved = latest.status === 'saved';
    var lastSaved = latest.last_saved || null;
    var artifactSource = saved ? latest.source_revision_id : lastSaved?.source_revision_id;
    var review = latest.review || (lastSaved && lastSaved.review) || null;
    var countSource = saved ? latest : (lastSaved || {});
    var countValue = function (key) {
      return Number.isInteger(countSource[key]) ? countSource[key] : null;
    };
    var pendingCount = countValue('pending_count');
    var routeUnmeasuredCount = countValue('route_unmeasured_count');
    var verificationCount = countValue('verification_count');
    var model = {
      operationId: latest.operation_id,
      saved: saved,
      assessment: saved ? (latest.assessment || null) : (lastSaved ? lastSaved.assessment : null),
      pendingCount: pendingCount,
      routeUnmeasuredCount: routeUnmeasuredCount,
      verificationCount: verificationCount,
      assessmentText: saved ? assessmentTextFor(
        latest.assessment, pendingCount, routeUnmeasuredCount, verificationCount) : '',
      review: review,
      reviewText: reviewTextFor(review),
      reportVersion: saved ? (latest.report_version || null) : (lastSaved ? lastSaved.report_version : null),
      // 报告风格跟随入口所指的那份报告：未保存时与 contentUrl 一样取
      // 上一份成功报告；缺失或未知值为 null。
      style: saved ? styleOrNull(latest.style)
                   : (lastSaved ? styleOrNull(lastSaved.style) : null),
      // 未保存（更新失败/未完成）时入口指向最新成功报告——成果不可丢失。
      contentUrl: saved ? (latest.content_url || null) : (lastSaved ? lastSaved.content_url : null),
      runStatus: latest.run ? latest.run.status : null,
      outdated: !!(artifactSource && workingRevisionId && artifactSource !== workingRevisionId),
      hasRecoverableReport: saved || !!lastSaved,
      headline: '',
    };
    model.downloadUrl = model.contentUrl ? model.contentUrl + '?download=1' : null;
    if (saved) {
      model.headline = '攻略已保存' + (model.reportVersion ? ' · 第 ' + model.reportVersion + ' 版' : '');
    } else if (latest.status === 'open') {
      model.headline = model.runStatus === 'running' ? '正在生成攻略…' : '攻略任务进行中…';
    } else if (lastSaved) {
      model.headline = '本次攻略未完成保存，上一份报告（第 ' + (lastSaved.report_version || '?') + ' 版）仍可查看。';
    } else {
      model.headline = '本次攻略未完成保存。';
    }
    return model;
  }

  function reportActionFor(view) {
    if (!view?.delivery?.can_generate_report || !view.working_revision_id
        || !Number.isInteger(view.requirements_version) || view.requirements_version < 1) return null;
    return {
      purpose: 'draft',
      expected_revision_id: view.working_revision_id,
      expected_draft_version: view.requirements_version,
      // 当前报告/工作稿风格（后端可选约定）：delivery 未提供或未知时为
      // null，由服务端按默认风格处理；前端不硬编码内部默认值。
      style: styleOrNull(view.delivery.style),
    };
  }

  /* 工作稿尚未生成报告时的卡片文案：服务端 report_readiness 是唯一判定，
   * 旧接口缺字段时才回退到缺失日期判断。返回结构供 DOM 层直接渲染。 */
  function draftReportCard(options) {
    var opts = options || {};
    var delivery = opts.delivery || null;
    var missingDays = Array.isArray(opts.missingDays) ? opts.missingDays : [];
    var plannedDays = Array.isArray(opts.plannedDays) ? opts.plannedDays : [];
    var findings = Array.isArray(opts.findings) ? opts.findings : [];
    var requestedDays = Array.isArray(opts.requestedDays) ? opts.requestedDays : null;
    var readiness;
    if (delivery && delivery.report_readiness) readiness = delivery.report_readiness;
    else if (delivery && delivery.can_generate_report === false) readiness = 'blocked';
    else if (delivery && delivery.itinerary_state === 'needs_review') readiness = 'needs_decision';
    else if ((delivery && delivery.itinerary_state === 'partial') || missingDays.length) readiness = 'partial';
    else if (requestedDays && !requestedDays.length) readiness = 'partial';
    else readiness = 'complete';
    var formatDayList = function (values) {
      var sorted = Array.from(new Set(values)).sort(function (a, b) { return a - b; });
      var groups = [];
      sorted.forEach(function (value) {
        var last = groups[groups.length - 1];
        if (last && value === last[1] + 1) last[1] = value;
        else groups.push([value, value]);
      });
      return groups.map(function (group) {
        return group[0] === group[1] ? String(group[0]) : group[0] + '–' + group[1];
      }).join('、');
    };
    var preview = readiness === 'partial';
    var result = {
      readiness: readiness,
      headline: '全部日期已安排，制作一份旅行攻略',
      buttonText: '生成攻略',
      note: '',
      prompt: '帮我生成攻略',
      secondary: false,
    };
    if (readiness === 'blocked') {
      result.headline = '当前行程还不能生成攻略';
      result.buttonText = '';
      result.prompt = '';
      return result;
    }
    if (preview) {
      var plannedText = plannedDays.length
        ? '已安排第 ' + formatDayList(plannedDays) + ' 天'
        : '还没有安排日期';
      result.buttonText = '生成预览稿';
      result.prompt = '帮我生成攻略预览';
      result.secondary = true;
      if (requestedDays && !requestedDays.length && !missingDays.length) {
        result.headline = '行程天数尚未确定，可先生成预览稿';
        result.note = '可先在对话中确认行程天数并继续完善；也可按当前范围生成预览稿，报告会标注未确定项。';
      } else if (missingDays.length) {
        result.headline = '行程尚未排完：' + plannedText + '，还缺第 '
          + formatDayList(missingDays) + ' 天';
        result.note = '可先在对话中继续完善行程；也可按当前范围生成预览稿，报告会标注缺失日期与待核实项。';
      } else {
        result.headline = '行程日期已覆盖，但仍有缺口待核实';
        result.note = '可按当前范围生成预览稿，报告会如实标注未测量路线与待核实项；也可先在对话中继续完善。';
      }
    } else if (readiness === 'needs_decision') {
      var conflicts = findings
        .filter(function (item) { return item.category === 'decision'; })
        .map(function (item) { return item.message; })
        .filter(Boolean);
      result.headline = conflicts.length
        ? '行程有需要确认的安排：' + conflicts[0]
        : '行程有需要确认的安排，可先生成待确认版攻略';
      result.buttonText = '生成待确认版攻略';
      result.note = '报告会按待确认版保存；可先在对话中处理这些冲突，再生成完整攻略。';
      result.secondary = true;
    }
    return result;
  }

  /* 规划快照的报告状态投影：与左侧报告卡共用 reportCardModel /
   * draftReportCard，不复写第二套业务判断。两侧唯一状态来源是服务端
   * 最新报告操作 + 当前工作稿 revision。 */
  function reportSnapshotModel(options) {
    var opts = options || {};
    var latest = opts.latest || null;
    var workingRevisionId = opts.workingRevisionId || null;
    var delivery = opts.delivery || null;
    var reportAction = opts.reportAction || null;
    var canGenerate = !!reportAction;
    var model = reportCardModel(latest, workingRevisionId);
    var blockers = Array.isArray(delivery && delivery.blockers) ? delivery.blockers : [];
    if (latest && latest.status === 'open') {
      var previousUrl = model && model.contentUrl ? model.contentUrl : null;
      return {
        kind: 'generating', headline: '正在生成攻略…', assessmentText: '',
        outdated: false, style: model && model.style ? model.style : null,
        primary: null,
        secondary: previousUrl
          ? {action: 'view', label: '查看上一份攻略', url: previousUrl}
          : null,
        blockers: [], reportVersion: null,
        contentUrl: previousUrl,
      };
    }
    if (model && model.saved) {
      if (model.outdated) {
        if (canGenerate) {
          return {
            kind: 'saved_outdated', headline: model.headline,
            assessmentText: model.assessmentText, outdated: true,
            style: model.style, reportVersion: model.reportVersion,
            contentUrl: model.contentUrl,
            primary: {action: 'generate', label: '更新攻略',
                      prompt: '根据最新行程更新攻略'},
            secondary: model.contentUrl
              ? {action: 'view', label: '查看当前攻略', url: model.contentUrl}
              : null,
            blockers: [],
          };
        }
        return {
          kind: 'saved_outdated_blocked', headline: model.headline,
          assessmentText: model.assessmentText, outdated: true,
          style: model.style, reportVersion: model.reportVersion,
          contentUrl: model.contentUrl,
          primary: model.contentUrl
            ? {action: 'view', label: '查看攻略', url: model.contentUrl} : null,
          secondary: null, blockers: blockers,
        };
      }
      return {
        kind: 'saved_current', headline: model.headline,
        assessmentText: model.assessmentText, outdated: false,
        style: model.style, reportVersion: model.reportVersion,
        contentUrl: model.contentUrl,
        primary: model.contentUrl
          ? {action: 'view', label: '查看攻略', url: model.contentUrl} : null,
        secondary: canGenerate && model.contentUrl
          ? {action: 'generate', label: '生成新版本',
             prompt: '根据最新行程更新攻略'} : null,
        blockers: canGenerate ? [] : blockers,
      };
    }
    if (model && model.hasRecoverableReport) {
      return {
        kind: canGenerate ? 'failed_with_saved' : 'failed_with_saved_blocked',
        headline: model.headline, assessmentText: '', outdated: !!model.outdated,
        style: model.style, reportVersion: model.reportVersion,
        contentUrl: model.contentUrl,
        primary: canGenerate
          ? {action: 'generate', label: '重新生成攻略', prompt: '帮我生成攻略'}
          : (model.contentUrl
            ? {action: 'view', label: '查看已有攻略', url: model.contentUrl} : null),
        secondary: canGenerate && model.contentUrl
          ? {action: 'view', label: '查看已有攻略', url: model.contentUrl} : null,
        blockers: canGenerate ? [] : blockers,
      };
    }
    if (!canGenerate) {
      return {
        kind: 'blocked', headline: '', assessmentText: '', outdated: false,
        style: null, primary: null, secondary: null, blockers: blockers,
      };
    }
    if (model) {
      var failDraft = draftReportCard(opts);
      return {
        kind: 'failed', headline: model.headline || failDraft.headline,
        note: failDraft.note, assessmentText: '', outdated: !!model.outdated,
        style: model.style, reportVersion: null, contentUrl: null,
        primary: failDraft.buttonText
          ? {action: 'generate', label: failDraft.buttonText,
             prompt: failDraft.prompt, secondary: !!failDraft.secondary} : null,
        secondary: null, blockers: [],
      };
    }
    var draft = draftReportCard(opts);
    return {
      kind: 'none', headline: draft.headline, note: draft.note, assessmentText: '',
      outdated: false, style: null, reportVersion: null, contentUrl: null,
      primary: draft.buttonText
        ? {action: 'generate', label: draft.buttonText,
           prompt: draft.prompt, secondary: !!draft.secondary} : null,
      secondary: null, blockers: [],
    };
  }

  /* SSE 事件去重：按 run 维护已见 event_id；迟到重复帧直接丢弃。 */
  function createEventTracker() {
    var seen = {};
    return {
      accept: function (runId, eventId) {
        var key = String(runId);
        seen[key] = seen[key] || {};
        if (eventId == null) return true;
        if (seen[key][eventId]) return false;
        seen[key][eventId] = true;
        return true;
      },
      forget: function (runId) {
        delete seen[String(runId)];
      },
    };
  }

  function planningToolEffect(payload) {
    if (!payload || payload.ok !== true) return null;
    if (['start_planning', 'update_draft'].includes(payload.name)) return 'requirements';
    if (['replace_itinerary_days', 'add_activities', 'update_activity',
         'remove_activities', 'reorder_activities', 'move_activity', 'apply_timeline']
        .includes(payload.name)) return 'working';
    return null;
  }

  return {
    planningToolEffect: planningToolEffect,
    ASSESSMENT_TEXT: ASSESSMENT_TEXT,
    createSessionState: createSessionState,
    stateFor: stateFor,
    dropThread: dropThread,
    draftOf: draftOf,
    setDraft: setDraft,
    canEdit: canEdit,
    canSend: canSend,
    canStop: canStop,
    canSwitch: canSwitch,
    entryStatusLabel: entryStatusLabel,
    entryStatusView: entryStatusView,
    threadTitle: threadTitle,
    beginRun: beginRun,
    markRunWaiting: markRunWaiting,
    markRunUnverified: markRunUnverified,
    reclaimRun: reclaimRun,
    markRunRunning: markRunRunning,
    markRunCancelling: markRunCancelling,
    endRun: endRun,
    tryBeginSend: tryBeginSend,
    endSend: endSend,
    progressLabel: progressLabel,
    reportCardModel: reportCardModel,
    reportSnapshotModel: reportSnapshotModel,
    reportActionFor: reportActionFor,
    draftReportCard: draftReportCard,
    createEventTracker: createEventTracker,
  };
});
