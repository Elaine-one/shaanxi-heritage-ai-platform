/*
 * 交互式非遗旅行规划问答卡（canonical /api/v1；B07-C10，B07-C19 重构）。
 *
 * 唯一宿主是完整工作台（agent-workbench.html）：agent-workbench.js 以
 * autoLoad:false 显式 init，并在 Thread 切换处调用 sync。个人中心简略
 * 入口自 B07-C19 起为纯对话，不再绑定本模块。
 *
 * 草稿真相在服务端：收藏经 Django session 认证的 allow-list bridge 读取；
 * 用户作答提交受控值，服务端返回的 readiness/摘要/卡片整体重绘。
 * C50：对话工具维护真实行程工作稿；「生成 旅行攻略」交给当前聊天
 * C71：生成成功后自动保存并推进版本；旧的二段式保存链已退役。
 * 恢复/取消观察器仍保留，供刷新时恢复迁移前的在途任务，不是新按钮入口。
 *
 * C39：本模块只投影服务端规划状态并承接受控生成/确认操作。
 * 意图识别、建草稿和条件补全由 Agent 工具完成；交互问题由共享组件承接。
 * 不再提供前端 proposals、手动建草稿或固定问题队列。
 *
 * 安全边界：服务端字段一律 createElement/textContent 渲染，不使用
 * innerHTML；API 基址固定同源 /api/v1；不把 Cookie 发往第三方；不把
 * thread/草稿正文写入 localStorage；缩略图仅接受 http(s)/同源相对/data
 * 图片 URL。
 */
(function () {
    'use strict';

    var API_BASE = '/api/v1';
    function hasReportContent(candidate) {
        var narration = candidate && candidate.narration;
        return !!(narration && (narration.overview || (narration.days || []).length
            || (narration.stops || []).length || (narration.unverified || []).length));
    }
    /* 候选行程展示词表（与域枚举对齐；未知值原样显示，不编造标签）。 */
    var PRIORITY_LABELS = {
        manual: '手动勾选', favorites: '收藏偏好', knowledge_fill: '知识库补足',
    };
    /* 交通方式词表与服务端 KNOWN_TRANSPORT_MODES 五值对齐（B07-C18 D-3；
     * 未知值原样显示，不编造标签）。 */
    var MODE_LABELS = {
        self_driving: '自驾', public_transport: '公共交通', charter: '包车',
        walking_transfer: '步行+接驳', high_speed_rail: '高铁',
        undecided: '待定（按自驾估算）',
    };
    var INFO_LABELS = {
        confirmed: '已确认', estimated: '估算',
        unavailable: '暂无数据', needs_confirmation: '待确认',
    };
    /* 日程条类型词表与服务端日程项 kind 对齐（真机 2026-10-16：快照
     * 时间轴漏出 raw 值 "transport"/"heritage"；未知值原样显示）。 */
    var KIND_LABELS = {
        heritage: '非遗参观', dining: '餐饮', poi: '游览点',
        transport: '交通衔接', lodging: '住宿', rest: '休息',
        optional: '可选安排',
    };
    /* 候选期三态标题与横幅（B07-C13；接受与最终确认拆为两段动作）。 */
    var CANDIDATE_TITLES = {
        candidate_ready: '行程工作稿',
        failed: '本次路线未通过可接受性校验（诊断已保留）',
        edit_requested: '候选行程（修改前版本）',
        approved: '候选行程（已接受）',
        confirmed: '候选行程（已确认）',
    };
    var CANDIDATE_BANNERS = {
        candidate_ready: {
            text: '行程工作稿会随讨论更新。可以继续调整，完善后制作 旅行攻略。',
            className: '',
        },
        failed: {
            text: '当前行程仍需完善，请继续和助手讨论路线问题并更新工作稿。',
            className: 'is-blocked',
        },
        edit_requested: {
            text: '修改已记录，请继续讨论并让助手更新行程工作稿。',
            className: 'is-edit',
        },
        approved: {
            text: '候选已接受；攻略在生成成功后自动保存为新版本。',
            className: 'is-approved',
        },
    };
    var GENERATION_POLL_INTERVAL_MS = 1500;
    var GENERATION_POLL_TIMEOUT_MS = 120000;
    var SNAPSHOT_POLL_INTERVAL_MS = 2000;

    function request(path, options) {
        options = options || {};
        var headers = new Headers(options.headers || {});
        var method = (options.method || 'GET').toUpperCase();
        return ensureCsrfToken().then(function (token) {
            if (method !== 'GET' && method !== 'HEAD' && method !== 'OPTIONS') {
                headers.set('X-CSRFToken', token);
            }
            if (options.body !== undefined) headers.set('Content-Type', 'application/json');
            return fetch(API_BASE + path, {
                method: method, headers: headers,
                credentials: 'include', body: options.body,
            });
        }).then(function (response) {
            if (response.status === 200 || response.status === 201) return response.json();
            var safeMessage = '请求未能完成，请稍后重试。';
            return response.json().catch(function () { return null; }).then(function (payload) {
                /* 未知/内部异常正文不回显：共享模块把关，内部名词换兜底。 */
                if (window.C71NoticeCopy) {
                    safeMessage = window.C71NoticeCopy.fromPayload(payload);
                } else if (payload && typeof payload.message === 'string' && payload.message.length <= 120) {
                    safeMessage = payload.message;
                }
                var error = new Error(safeMessage);
                error.status = response.status;
                error.code = payload && payload.code;
                /* details 供结构化判定（如接受候选的 422 未决项枚举），
                 * 不直接展示原文。 */
                error.details = payload && payload.details;
                throw error;
            });
        });
    }

    function csrfToken() {
        if (typeof window.getCsrfToken === 'function') return window.getCsrfToken();
        var prefix = 'csrftoken=';
        var found = document.cookie.split(';').map(function (p) { return p.trim(); })
            .find(function (p) { return p.indexOf(prefix) === 0; });
        return found ? found.slice(prefix.length) : null;
    }

    function ensureCsrfToken() {
        var token = csrfToken();
        if (token) return Promise.resolve(token);
        return fetch('/api/auth/csrf/', { credentials: 'include' }).then(function () {
            token = csrfToken();
            if (!token) throw new Error('无法建立安全请求，请刷新后重试。');
            return token;
        });
    }

    function el(tag, className, text) {
        var node = document.createElement(tag);
        if (className) node.className = className;
        if (text !== undefined && text !== null) node.textContent = text;
        return node;
    }

    function clearNode(node) { while (node && node.firstChild) node.removeChild(node.firstChild); }

    /* information_status 的固定文案（候选路线段与交通可达性共用）。
     * 必须定义在 IIFE 顶层：formatTransitOption 也在顶层，此前定义在
     * initPanel 内导致真实 transit 数据首次渲染即 ReferenceError（候选
     * 渲染中断、面板只剩状态条报错；fake 数据 transit 为空故 E2E 未触发）。 */
    function candidateInfoLabel(value) {
        return INFO_LABELS[value] || value || '';
    }

    function formatTransitOption(option) {
        var facts = [];
        var mode = MODE_LABELS[option.transport_mode] || option.transport_mode;
        if (mode) facts.push(mode);
        if (option.estimated_minutes !== null && option.estimated_minutes !== undefined) {
            facts.push('约 ' + option.estimated_minutes + ' 分钟');
        }
        if (option.reachable === false) facts.push('不可达');
        else if (option.reachable === true) facts.push('可达');
        var statusLabel = candidateInfoLabel(option.information_status);
        if (statusLabel) facts.push(statusLabel);
        var text = facts.join('，');
        if (option.note) text = text ? text + '：' + option.note : option.note;
        return text || '交通信息待确认';
    }

    function initPanel(root, options) {
        if (!root || root.dataset.phPlanBound === '1') return null;
        root.dataset.phPlanBound = '1';

        var getExternalThreadId = options && typeof options.getThreadId === 'function'
            ? options.getThreadId : null;

        var state = {
            threadId: null, draft: null,
            readiness: null, starting: false, delivery: null,
            workingPlan: null,
            conditionsExpanded: null, expandedDays: null,
            candidate: null, candidateLoading: false,
            /* 右栏快照最近一次因候选状态跃迁被自动掀开时所对应的状态
             * （避免用户手动关掉面板后被重绘又弹出来）。 */
            autoOpenedSnapshotFor: null,
            /* 重新生成会话内对比（B07-C13 §1.6）：上一候选仅存内存，
             * 跨刷新/跨草稿不持久化（revision 无候选间 lineage）。 */
            prevCandidate: null, candidateDiff: null,
        };
        var loadEpoch = 0;
        /* 生成观测句柄（同一面板同时至多一条链：EventSource 订阅优先，
         * 回退轮询；load/sync 时整体取消）。runId 为当前生成 Run。 */
        var generationWatch = {
            timer: null, active: false, startedAt: 0,
            runId: null, closeStream: null, cancelling: false,
        };
        /* 终态广播监听器（消息流一行引导用；C16 D-4）。 */
        var terminalListeners = [];
        /* 草稿状态变化监听（B07-C22 §4.4）：工作台据此切换常驻入口
         * chip 的文案与行为（renderDraftState 是草稿显隐的唯一汇聚点）。 */
        var draftListeners = [];

        function notifyDraftChange() {
            var info = {
                threadId: state.threadId,
                hasDraft: !!state.draft,
                status: state.draft ? state.draft.status : null,
            };
            draftListeners.forEach(function (fn) {
                try { fn(info); } catch (_) { /* 监听器异常不破坏面板 */ }
            });
        }

        var nodes = {
            status: root.querySelector('[data-ph-plan="status"]'),
            start: root.querySelector('[data-ph-plan="start"]'),
            cancelRun: root.querySelector('[data-ph-plan="cancel-run"]'),
            startNote: root.querySelector('[data-ph-plan="start-note"]'),
            /* B07-C22 §4.3：动作按钮条与候选动作容器（输入框上方固定层）。 */
            actionBar: root.querySelector('[data-ph-plan="action-bar"]'),
            candidateActions: root.querySelector('[data-ph-plan="candidate-actions"]'),
            candidateFindings: root.querySelector('[data-ph-plan="candidate-findings"]'),
            discard: root.querySelector('[data-ph-plan="discard"]'),
        };
        /* 单卡槽所在的一问一答容器（B07-C19 D-4）：空槽时整块收起，
         * 不在对话流末尾留空白条。 */

        function setStatus(text, isError) {
            if (!nodes.status) return;
            nodes.status.textContent = text || '';
            nodes.status.classList.toggle('is-error', !!isError);
        }

        function setStartButton() {
            if (!nodes.start) return;
            var status = state.draft ? state.draft.status : null;
            var usable = status === 'candidate_ready' && state.candidate
                && state.candidate.days.length;
            nodes.start.hidden = !usable && !state.starting;
            nodes.start.disabled = !usable || state.starting;
            nodes.start.textContent = state.starting ? '正在整理攻略…'
                : (hasReportContent(state.candidate) ? '更新攻略' : '生成攻略');
            if (nodes.startNote) {
                nodes.startNote.hidden = nodes.start.hidden;
                nodes.startNote.textContent = state.starting
                    ? '助手正在基于当前工作稿补查和整理，完成后自动保存为新版本。'
                    : '生成成功后自动保存，可随时继续与助手讨论修改。';
            }
            setCancelButton();
        }

        /* ── 草稿显隐汇聚点（B07-C19 D-3，B07-C32 收窄职责）─────────
         * 草稿的呈现已全部落在右栏快照，本函数不再画任何草稿界面，只剩
         * 两件事：把「有没有草稿」同步给固定操作条与欢迎卡；在候选跃迁
         * 进 candidate_ready 时掀开右栏——完整候选明细只在那边，不打开
         * 就等于「生成了却看不见」。 */
        function renderDraftState() {
            var hasDraft = !!state.draft;
            /* 只在跃迁进 candidate_ready 时开，其余状态推进不惊动用户
             * 已经手动关掉的面板（故按状态而非「有候选」判定）。 */
            var candidateStatus = state.candidate ? state.candidate.draft_status : null;
            if (hasDraft && candidateStatus
                    && candidateStatus !== state.autoOpenedSnapshotFor) {
                state.autoOpenedSnapshotFor = candidateStatus;
                if (candidateStatus === 'candidate_ready') openSnapshotPanel();
            }
            if (!candidateStatus) state.autoOpenedSnapshotFor = null;
            /* B07-C22 §4.3：固定操作条（开始/取消/候选动作）随草稿显隐。 */
            if (nodes.actionBar) nodes.actionBar.hidden = !hasDraft;
            /* 有草稿时收起欢迎卡（其内「开始规划」入口随之隐藏），
             * 由 CSS 承接，避免与 agent-workbench.js 的显隐逻辑打架。 */
            root.classList.toggle('has-draft', hasDraft);
            notifyDraftChange();
        }

        function hasDraft() { return !!state.draft; }

        function applyWorkingView(view) {
            state.workingPlan = view || null;
            state.delivery = view && view.delivery ? view.delivery : null;
            renderSnapshot();
            notifyDraftChange();
            return state.delivery;
        }

        /* 摘要构建（B07-C19.1 #2；B07-C22 §5 起草稿条与右栏快照共用同一
         * 投影逻辑）。
         * 数据来自服务端 readiness.summary_lines 的受控投影——不新增
         * 字段、不编造，只在渲染层按全角冒号切分；不含量词的行（如
         * 「另有 N 项收藏将作为偏好参考」）单独落到注释行。
         *
         * 右栏按键值清单完整展示长值，折叠由出行条件 details 负责；
         * 这里只转换已有 summary_lines，不截断或重新推断条件。 */
        function buildSummaryGrid(readiness) {
            var notes = [];
            var pairs = [];
            ((readiness && readiness.summary_lines) || []).forEach(function (line) {
                var text = String(line);
                var at = text.indexOf('：');
                if (at <= 0) { notes.push(text); return; }
                pairs.push([text.slice(0, at), text.slice(at + 1)]);
            });
            var cards = el('ul', 'ph-plan-summary-cards');
            pairs.forEach(function (pair) {
                var card = el('li', 'ph-plan-summary-card');
                card.appendChild(el('span', 'ph-plan-summary-key', pair[0]));
                var value = el('span', 'ph-plan-summary-value', pair[1]);
                value.title = pair[1];
                card.appendChild(value);
                cards.appendChild(card);
            });
            return { grid: cards, notes: notes };
        }

        /* ── 右栏「规划快照」（B07-C22 §5）──────────────────────────
         * 面板默认态（有草稿时）：草稿摘要/就绪缺口/候选概要/待确认项，
         * 数据全部来自本面板已加载的草稿状态——同源数据，双处呈现一致。
         * 可见期间 2s 轮询草稿版本：版本未变不动任何 UI（用户可能正填
         * 问答卡输入框）；变了走 refreshDraft 全量校准。二期 update_draft
         * 通电后改为事件驱动为主、轮询兜底不变。 */
        var snapshotPanel = { node: null, active: false, busy: false, timer: null };

        /* 只读快照：条件可折叠，逐日行程分开浏览；保留用户展开状态，
         * 让后台刷新不会打断阅读。数据来自 readiness/working/candidate。 */
        function renderSnapshot() {
            var node = snapshotPanel.node;
            if (!node || !snapshotPanel.active) return;
            clearNode(node);
            if (!state.draft) {
                var blank = el('div', 'ph-plan-snapshot-blank');
                blank.appendChild(el('i', 'fa-solid fa-route'));
                node.appendChild(blank);
                node.appendChild(el('p', 'ph-plan-snapshot-blank-title',
                    '还没有行程报告'));
                node.appendChild(el('p', 'ph-plan-snapshot-blank-text',
                    '在对话中说出你的出行想法，补齐条件后即可生成行程；'
                    + '已确认的报告会显示在这里，也可在「我的规划列表」里回看。'));
                return;
            }
            var head = el('div', 'ph-plan-snapshot-head');
            head.appendChild(el('span', 'ph-plan-snapshot-status',
                state.readiness ? (state.readiness.ready ? '出行条件已记录' : '出行条件待补充')
                    : '正在读取出行条件'));
            if (state.readiness) {
                var findings = !!(state.candidate && state.candidate.findings
                    && state.candidate.findings.length);
                var canReport = !!(state.delivery && state.delivery.can_generate_report);
                head.appendChild(el('span',
                    'ph-plan-snapshot-readiness' + (canReport
                        ? ' is-ready' : ' is-waiting'),
                    (state.delivery && state.delivery.state_label)
                        || (findings ? '路线提示待处理（不阻断）' : (canReport ? '行程已保存' : '待形成行程'))));
            }
            node.appendChild(head);
            if (state.readiness) {
                var conditions = el('details', 'ph-plan-conditions');
                conditions.open = state.conditionsExpanded === null
                    ? !(state.workingPlan && state.workingPlan.working_revision_id) : state.conditionsExpanded;
                conditions.appendChild(el('summary', 'ph-plan-section-title', '出行条件'));
                conditions.addEventListener('toggle', function () {
                    if (conditions.isConnected) state.conditionsExpanded = conditions.open;
                });
                var built = buildSummaryGrid(state.readiness);
                conditions.appendChild(built.grid);
                if (built.notes.length) {
                    var noteList = el('ul', 'ph-plan-summary-notes');
                    built.notes.forEach(function (line) {
                        noteList.appendChild(el('li', null, line));
                    });
                    conditions.appendChild(noteList);
                }
                node.appendChild(conditions);
                var delivery = state.delivery;
                if (delivery && !delivery.can_generate_report) {
                    var blockers = (delivery.blockers || []).map(function (item) {
                        return item.message || item.code;
                    });
                    var gap = el('div', 'ph-plan-snapshot-gap');
                    gap.appendChild(el('p', 'ph-plan-snapshot-gap-title',
                        '还不能生成报告'));
                    var row = el('div', 'ph-plan-missing-row');
                    (blockers.length ? blockers : ['还没有当前行程']).forEach(function (label) {
                        row.appendChild(el('span', 'ph-plan-missing-item', label));
                    });
                    gap.appendChild(row);
                    node.appendChild(gap);
                } else if (delivery && delivery.advisories && delivery.advisories.length) {
                    /* 缺预算/偏好是 advisory：允许生成，报告如实标注。 */
                    var advisory = el('div', 'ph-plan-snapshot-gap');
                    advisory.appendChild(el('p', 'ph-plan-snapshot-gap-title',
                        '报告会如实标注'));
                    var advRow = el('div', 'ph-plan-missing-row');
                    delivery.advisories.forEach(function (item) {
                        advRow.appendChild(el('span', 'ph-plan-missing-item',
                            item.label || item.message || item.code));
                    });
                    advisory.appendChild(advRow);
                    node.appendChild(advisory);
                } else if (!delivery && !state.readiness.ready) {
                    /* 交付资格未加载时的兜底：只建议，不宣称“不能生成”。 */
                    var missing = state.readiness.missing_labels.length
                        ? state.readiness.missing_labels
                        : ['出行偏好'];
                    var soft = el('div', 'ph-plan-snapshot-gap');
                    soft.appendChild(el('p', 'ph-plan-snapshot-gap-title',
                        '建议补充（不阻塞报告）'));
                    var missingRow = el('div', 'ph-plan-missing-row');
                    missing.forEach(function (label) {
                        missingRow.appendChild(el('span', 'ph-plan-missing-item', label));
                    });
                    soft.appendChild(missingRow);
                    node.appendChild(soft);
                }
            }
            var working = state.workingPlan;
            if (working && working.days && working.days.length) {
                /* C71 工作稿就是候选：右侧逐日展示，对话继续用 edit_working_draft
                   调整；完整报告仍由报告卡/我的规划生成。 */
                var workingCard = el('div', 'ph-plan-snapshot-candidate-card');
                workingCard.appendChild(el('p', 'ph-plan-snapshot-candidate-title',
                    state.delivery && state.delivery.can_generate_report ? '当前行程' : '已保存的行程（待核对）'));
                var workingDays = el('div', 'ph-plan-working-days');
                if (state.expandedDays === null) state.expandedDays = new Set([working.days[0].day_index]);
                working.days.forEach(function (day) {
                    var block = el('details', 'ph-plan-working-day');
                    block.open = state.expandedDays.has(day.day_index);
                    block.addEventListener('toggle', function () {
                        if (!block.isConnected || state.expandedDays === null) return;
                        if (block.open) state.expandedDays.add(day.day_index);
                        else state.expandedDays.delete(day.day_index);
                    });
                    var dayHead = el('summary', 'ph-plan-working-day-title');
                    dayHead.appendChild(el('strong', null, '第 ' + day.day_index + ' 天'));
                    dayHead.appendChild(el('span', 'ph-plan-working-day-theme', day.theme || day.plan_date || '当天安排'));
                    block.appendChild(dayHead);
                    var timeline = el('ol', 'ph-plan-working-timeline');
                    (day.items || []).forEach(function (item) {
                        var line = el('li', 'ph-plan-working-line');
                        var time = el('time', 'ph-plan-working-time', item.start_time || '待定');
                        if (item.start_time) time.setAttribute('datetime', item.start_time);
                        var content = el('div', 'ph-plan-working-activity');
                        var title = item.title || KIND_LABELS[item.kind] || '安排';
                        content.appendChild(el('p', 'ph-plan-working-activity-title', title));
                        if (item.place && item.place.name && !title.includes(item.place.name)) {
                            content.appendChild(el('p', 'ph-plan-working-place', item.place.name));
                        }
                        line.appendChild(time);
                        line.appendChild(content);
                        timeline.appendChild(line);
                    });
                    block.appendChild(timeline);
                    workingDays.appendChild(block);
                });
                workingCard.appendChild(workingDays);
                node.appendChild(workingCard);
            }
            if (state.candidate) {
                var stopCount = 0;
                (state.candidate.days || []).forEach(function (day) {
                    stopCount += (day.items || []).length;
                });
                var card = el('div', 'ph-plan-snapshot-candidate-card');
                card.appendChild(el('p', 'ph-plan-snapshot-candidate-title',
                    '当前候选行程'));
                var stats = el('ul', 'ph-plan-summary-cards');
                [
                    ['天数', (state.candidate.days || []).length],
                    ['行程活动', stopCount],
                    ['待确认', (state.candidate.pending_items || []).length],
                ].forEach(function (pair) {
                    var stat = el('li', 'ph-plan-summary-card');
                    stat.appendChild(el('span', 'ph-plan-summary-key', pair[0]));
                    stat.appendChild(el('span', 'ph-plan-summary-value',
                        String(pair[1])));
                    stats.appendChild(stat);
                });
                card.appendChild(stats);
                /* 完整候选明细（B07-C31）：逐日停靠、路段、交通可达性、
                   待确认项、取舍与假设。原先右栏只有「3 天 · 7 个项目」
                   这行数字，读不到行程本身，确认动作等于盲签——明细只
                   只存在于右栏快照（B07-C32 撤掉草稿条后更无第二处）。
                   摘要卡里那份「前 3 条待确认」预览随之删掉：下方明细
                   已列全，同屏重复两遍反而看不清。
                   明细必须挂在**摘要卡内部**：它是同一张卡的下半截，
                   挂到 node 上会变成两个各自描边、各自带标题的框叠在
                   一起（CSS 的去框规则按后代选择器写，也一并失效）。 */
                var detail = buildCandidateBox();
                if (detail) card.appendChild(detail);
                node.appendChild(card);
            }
            /* 手动刷新入口（B07-C32）：原先是草稿条里那颗「刷新」，随草稿
               条一并删除就没了手动兜底——可见期内虽有 2s 轮询，但轮询只在
               版本真的变了才重绘，读取一时失败（如 Run 刚结束时的短暂 404）
               会一直停在旧画面上，没有重试的地方。放快照底部。 */
            var foot = el('div', 'ph-plan-snapshot-foot');
            var refresh = el('button', 'ph-plan-button is-secondary', '刷新');
            refresh.type = 'button';
            refresh.addEventListener('click', function () { load(); });
            foot.appendChild(refresh);
            node.appendChild(foot);
        }

        function pollSnapshotTick() {
            if (!snapshotPanel.active || !state.draft || snapshotPanel.busy) return;
            snapshotPanel.busy = true;
            var threadId = state.threadId || state.draft.thread_id;
            var epoch = loadEpoch;
            request('/planning/drafts/' + encodeURIComponent(state.draft.draft_id))
                .then(function (fresh) {
                    if (epoch !== loadEpoch || threadId !== state.threadId) return null;
                    if (fresh && state.draft && fresh.version !== state.draft.version) {
                        return refreshDraft();
                    }
                    // 草稿版本不变时工作稿仍可能被模型修改；交付资格必须随
                    // 工作稿刷新，否则面板会停留在旧的“不能生成”。
                    if (!threadId) return null;
                    return request('/threads/' + encodeURIComponent(threadId) + '/working-plan')
                        .then(function (view) {
                            if (epoch !== loadEpoch || threadId !== state.threadId) return;
                            var next = view && view.delivery ? view.delivery : null;
                            var nextPlan = view || null;
                            if (JSON.stringify(next) !== JSON.stringify(state.delivery)
                                    || JSON.stringify(nextPlan) !== JSON.stringify(state.workingPlan)) {
                                applyWorkingView(nextPlan);
                            }
                        });
                })
                .catch(function () { /* 轮询失败静默：不打扰用户 */ })
                .finally(function () { snapshotPanel.busy = false; });
        }

        function bindSnapshot(node) {
            snapshotPanel.node = node || null;
            renderSnapshot();
        }

        function setSnapshotActive(active) {
            snapshotPanel.active = !!active;
            if (snapshotPanel.timer) {
                window.clearInterval(snapshotPanel.timer);
                snapshotPanel.timer = null;
            }
            if (snapshotPanel.active) {
                renderSnapshot();
                snapshotPanel.timer = window.setInterval(
                    pollSnapshotTick, SNAPSHOT_POLL_INTERVAL_MS);
            }
        }

        /* 掀开右栏并落在快照态（B07-C31）。面板显隐归工作台（
         * agent-workbench.js）所有，规划模块只发请求；宿主没有右栏时
         * 静默跳过，不报错也不降级出第二套 UI。 */
        function openSnapshotPanel() {
            var panel = window.WorkbenchReportPanel;
            if (panel && typeof panel.openSnapshot === 'function') {
                panel.openSnapshot();
            }
        }

        /* ── 候选行程（B07-C11-E）：只渲染服务端事实，缺数据如实标注 ── */

        function renderCandidateNoteItem(container, cssName, prefix, note) {
            var item = el('li', cssName, prefix + note.reason);
            container.appendChild(item);
        }

        /* ── 候选内容呈现（B07-C20）：单日时间轴 + 项目详解卡 ─────────────
         * 全部文本经 textContent；图片 src 由服务端在领域层收紧为
         * /media/ 站内路径（validate_media_path），前端仍用 createElement
         * 赋值而非 innerHTML，不引入 HTML 注入面。 */

        function profileIndex(candidate) {
            var index = {};
            (candidate.profiles || []).forEach(function (profile) {
                if (profile && profile.heritage_id) {
                    index[profile.heritage_id] = profile;
                }
            });
            return index;
        }

        function round1(value) {
            return Math.round(value * 10) / 10;
        }

        function renderTimeline(day) {
            var activities = day.items || [];
            if (!activities.length) return null;
            var list = el('ol', 'ph-plan-timeline');
            activities.forEach(function (activity) {
                var item = el('li', 'ph-plan-timeline-item is-' + activity.kind);
                item.appendChild(el('span', 'ph-plan-timeline-time',
                    activity.start_time ? activity.start_time + (activity.end_time ? '–' + activity.end_time : ' 起') : '时间待商定'));
                item.appendChild(el('span', 'ph-plan-timeline-label', activity.title));
                var meta = [KIND_LABELS[activity.kind] || activity.kind, activity.location || '地点待商定'];
                if (activity.duration_minutes !== null && activity.duration_minutes !== undefined) {
                    meta.push('建议停留 ' + activity.duration_minutes + ' 分钟');
                }
                meta.push(activity.information_status === 'confirmed' ? '已核实' : '待核实');
                item.appendChild(el('span', 'ph-plan-timeline-meta', meta.join(' · ')));
                list.appendChild(item);
            });
            return list;
        }

        function dayTotals(day) {
            return (day.items || []).length + ' 项活动';
        }

        function profileRow(label, text) {
            if (!text) return null;
            var row = el('div', 'ph-plan-profile-row');
            row.appendChild(el('span', 'ph-plan-profile-key', label));
            row.appendChild(el('span', 'ph-plan-profile-value', text));
            return row;
        }

        function renderProfileCard(profile, stop, stopNote) {
            var location = stop.location || {};
            var details = el('details', 'ph-plan-profile');
            var summary = el('summary', 'ph-plan-profile-summary');
            summary.appendChild(el('span', 'ph-plan-profile-name',
                (profile && profile.name) || location.name || stop.heritage_id));
            var tags = [];
            if (profile && profile.level) tags.push(profile.level);
            if (profile && profile.category) tags.push(profile.category);
            if (profile && profile.region) tags.push(profile.region);
            var priority = PRIORITY_LABELS[stop.preference_priority];
            if (priority) tags.push(priority);
            if (tags.length) {
                summary.appendChild(el('span', 'ph-plan-profile-tags', tags.join(' · ')));
            }
            details.appendChild(summary);
            if (!profile) return details;

            var body = el('div', 'ph-plan-profile-body');
            /* B07-C21 叙述层：AI 撰写的看点与出行提示（只呈现，不改事实；
             * 服务端已保证叙述引用的 heritage_id 全部真实存在）。 */
            if (stopNote) {
                if (stopNote.highlight) {
                    body.appendChild(el('p', 'ph-plan-stop-highlight',
                        '看点：' + stopNote.highlight));
                }
                if (stopNote.tip) {
                    body.appendChild(el('p', 'ph-plan-stop-tip',
                        '提示：' + stopNote.tip));
                }
            }
            var images = (profile.image_paths || []).slice(0, 3);
            if (images.length) {
                var gallery = el('div', 'ph-plan-profile-gallery');
                images.forEach(function (path) {
                    var image = document.createElement('img');
                    image.className = 'ph-plan-profile-image';
                    image.src = path;
                    image.alt = (profile.name || '') + ' 图片';
                    gallery.appendChild(image);
                });
                body.appendChild(gallery);
            }
            if (profile.introduction) {
                body.appendChild(el('p', 'ph-plan-profile-lead', profile.introduction));
            }
            [
                ['特色', profile.features],
                ['代表性传承人', profile.inheritors],
                ['历史脉络', profile.history],
                ['项目价值', profile.value],
                ['相关作品', profile.related_works],
                ['保护与传承', profile.protection],
                ['存续状况', profile.transmission_status]
            ].forEach(function (pair) {
                var row = profileRow(pair[0], pair[1]);
                if (row) body.appendChild(row);
            });
            body.appendChild(el('p', 'ph-plan-profile-notice',
                '开放时间、门票与展演场次请以官方渠道公示为准。'));
            details.appendChild(body);
            return details;
        }

        /* B07-C21 叙述索引：按 day_index / heritage_id 取 AI 撰写的导读与
         * 看点；narration 字段缺席（payload v4 及更早）时各项为空对象。 */
        function narrationIndex(candidate) {
            var narration = candidate.narration || {};
            var days = {};
            var stops = {};
            (narration.days || []).forEach(function (note) {
                if (note && typeof note.day_index === 'number') days[note.day_index] = note;
            });
            (narration.stops || []).forEach(function (note) {
                if (note && note.heritage_id) stops[note.heritage_id] = note;
            });
            return { overview: narration.overview || '', days: days, stops: stops,
                     unverified: narration.unverified || [] };
        }

        function renderCandidateDays(box, candidate, narration) {
            var profiles = profileIndex(candidate);
            candidate.days.forEach(function (day) {
                var dayBox = el('div', 'ph-plan-candidate-day');
                var dayLabel = '第' + day.day_index + '天';
                if (day.plan_date) dayLabel += '（' + day.plan_date + '）';
                var dayNote = narration.days[day.day_index] || null;
                var head = el('div', 'ph-plan-day-head');
                head.appendChild(el('p', 'ph-plan-candidate-day-title', dayLabel));
                if (dayNote && dayNote.title) {
                    head.appendChild(el('p', 'ph-plan-day-note-title', dayNote.title));
                }
                head.appendChild(el('p', 'ph-plan-day-totals', dayTotals(day)));
                dayBox.appendChild(head);
                if (day.theme) {
                    dayBox.appendChild(el('p', 'ph-plan-day-theme', day.theme));
                }
                if (dayNote && dayNote.note) {
                    dayBox.appendChild(el('p', 'ph-plan-day-note', dayNote.note));
                }
                var timeline = renderTimeline(day);
                if (timeline) dayBox.appendChild(timeline);
                day.items.forEach(function (activity) {
                    if (activity.description) dayBox.appendChild(el('p', 'ph-plan-activity-description', activity.description));
                    if (activity.heritage_id) {
                        dayBox.appendChild(renderProfileCard(
                            profiles[activity.heritage_id], {
                                heritage_id: activity.heritage_id,
                                location: {name: activity.location || activity.title},
                                preference_priority: activity.preference_priority,
                                visit_note: activity.visit_note || '',
                            }, narration.stops[activity.heritage_id] || null));
                    }
                });
                box.appendChild(dayBox);
            });
        }

        /* 候选块构造（B07-C31）：与挂载点分离——构造过程不读任何 DOM 容器，
         * 调用方拿到节点自行挂载。B07-C32 撤掉草稿条后挂载点只剩右栏快照
         * 一处，仍然保留这层分离：构造只依赖 state，测试与复用都按节点取。
         * 无候选/无草稿时返回 null。 */
        function buildCandidateBox() {
            var candidate = state.candidate;
            if (!candidate || !state.draft) return null;

            var draftStatus = candidate.draft_status;
            var generating = state.draft.status === 'generating';
            var box = el('div', 'ph-plan-candidate-box');
            /* B07-C13 候选期三态外观：edit_requested 灰显（修改前版本）、
             * approved 强调（已接受待保存）。
             * B07-C22 §4.2：重新生成进行中——旧候选一并灰显，让「正在
             * 重新生成」与旧候选同屏时读得出替换关系。 */
            if (draftStatus === 'edit_requested' || generating) {
                box.classList.add('is-stale');
            } else if (draftStatus === 'approved') {
                box.classList.add('is-approved');
            } else if (candidate.findings && candidate.findings.length) {
                box.classList.add('has-findings');
            }
            box.appendChild(el('p', 'ph-plan-candidate-title',
                CANDIDATE_TITLES[draftStatus] || CANDIDATE_TITLES.candidate_ready));
            if (generating) {
                /* B07-C22 §4.2：重生成中间态横幅；生成完成/失败后随整块
                 * 重渲消失（loadCandidate/recoverCandidateView 重拉）。 */
                box.appendChild(el('p', 'ph-plan-candidate-banner is-regenerating',
                    '正在重新生成，完成后上方候选将被替换。'));
            } else if (!candidate.days.length) {
                box.appendChild(el('p', 'ph-plan-candidate-banner',
                    '尚无可用行程，请核对待确认条件后重新生成，当前不能接受或保存。'));
            } else if (CANDIDATE_BANNERS[draftStatus]) {
                var banner = CANDIDATE_BANNERS[draftStatus];
                box.appendChild(el('p',
                    'ph-plan-candidate-banner' + (banner.className ? ' ' + banner.className : ''),
                    banner.text));
            }
            /* 重新生成完成后的会话内变更摘要（B07-C13 §1.6：跨刷新不持久化）。
             * 渲染不消费 state.candidateDiff——候选期每次 refreshDraft 都会经
             * recoverCandidateView 重拉候选并整块重建，若在渲染处清零，摘要会
             * 在随后任意一次重渲中被抹掉（连一帧都留不住）。清零点固定在候选
             * 生命周期边界：load()、Thread 切换、以及下一次 onStart。 */
            if (draftStatus === 'candidate_ready' && state.candidateDiff) {
                box.appendChild(el('p', 'ph-plan-candidate-diff', state.candidateDiff));
            }

            var origin = candidate.origin || {};
            var originText = '出发地：' + (origin.name || origin.raw_text || '未解析');
            if (origin.precision && origin.precision !== 'exact') {
                originText += '（位置精度待确认）';
            }
            box.appendChild(el('p', 'ph-plan-candidate-origin', originText));

            var narration = narrationIndex(candidate);
            /* B07-C21 叙述层：AI 撰写的行程总述（服务端只允许模型对已排定
             * 骨架做叙述；无叙述字段或撰写失败时整段省略，不降级编文案）。 */
            if (narration.overview) {
                box.appendChild(el('p', 'ph-plan-narration-overview', narration.overview));
            }

            if (!candidate.days.length) {
                box.appendChild(el('p', 'ph-plan-candidate-blocked',
                    '本次尚未形成可执行行程，暂不能接受或保存。'
                    + '请查看具体原因，继续讨论或重试生成。'));
            }
            renderCandidateDays(box, candidate, narration);

            var candidateLegs = (candidate.legs || []).slice();
            if (candidateLegs.length) {
                box.appendChild(el('p', 'ph-plan-candidate-section-title', '去程与每日交通'));
            }
            var returnSegments = candidate.return_journey
                ? (candidate.return_journey.segments && candidate.return_journey.segments.length
                    ? candidate.return_journey.segments : [candidate.return_journey]) : [];
            returnSegments.forEach(function (segment) { candidateLegs.push(segment.leg); });
            if (candidateLegs.length) {
                var legList = el('ul', 'ph-plan-candidate-legs');
                candidateLegs.forEach(function (leg) {
                    var mode = MODE_LABELS[leg.transport_mode] || leg.transport_mode;
                    var text = leg.from_name + ' → ' + leg.to_name + '：' + mode;
                    returnSegments.forEach(function (segment) {
                        if (leg === segment.leg) text = '第 ' + segment.day_index + ' 天返程：' + text;
                    });
                    if (leg.distance_km !== null && leg.distance_km !== undefined
                        && leg.duration_minutes !== null && leg.duration_minutes !== undefined) {
                        text += '，约 ' + leg.distance_km + ' 公里 / ' + leg.duration_minutes + ' 分钟';
                    } else {
                        text += '，距离与时长暂无数据';
                    }
                    var statusLabel = candidateInfoLabel(leg.information_status);
                    if (statusLabel) text += '（' + statusLabel + '）';
                    legList.appendChild(el('li', null, text));
                });
                box.appendChild(legList);
            }

            /* 交通可达性（B07-C18 D-3）：payload v3 transit_options 服务端
             * 事实呈现。字段缺席省略该片段；整体缺席/空数组占位呈现，不
             * 编造。weather 数据本批不渲染（C15 登记范围仅交通可达性）。 */
            box.appendChild(el('p', 'ph-plan-candidate-section-title', '交通可达性'));
            var transitList = el('ul', 'ph-plan-candidate-legs');
            (candidate.transit_options || []).forEach(function (option) {
                transitList.appendChild(el('li', null, formatTransitOption(option)));
            });
            if (transitList.childNodes.length) box.appendChild(transitList);
            else box.appendChild(el('p', null, '交通可达性信息待生成'));

            if (candidate.pending_items.length) {
                box.appendChild(el('p', 'ph-plan-candidate-section-title', '待确认项'));
                var pendingList = el('ul', 'ph-plan-candidate-notes');
                candidate.pending_items.forEach(function (note) {
                    renderCandidateNoteItem(pendingList, 'ph-plan-candidate-pending', '待确认：', note);
                });
                box.appendChild(pendingList);
            }
            if (candidate.tradeoffs.length) {
                box.appendChild(el('p', 'ph-plan-candidate-section-title', '取舍说明'));
                var tradeoffList = el('ul', 'ph-plan-candidate-notes');
                candidate.tradeoffs.forEach(function (note) {
                    renderCandidateNoteItem(tradeoffList, 'ph-plan-candidate-tradeoff', '', note);
                });
                box.appendChild(tradeoffList);
            }
            if (candidate.assumptions.length) {
                box.appendChild(el('p', 'ph-plan-candidate-section-title', '假设说明'));
                var assumptionList = el('ul', 'ph-plan-candidate-notes');
                candidate.assumptions.forEach(function (text) {
                    assumptionList.appendChild(el('li', null, text));
                });
                box.appendChild(assumptionList);
            }

            /* B07-C21 建议独立区（P5-c 口径对齐：「补充建议」，免责统一
             * 收在报告文末一行，快照面板不再重复 AI 免责段）。 */
            if (narration.unverified.length) {
                var unverified = el('div', 'ph-plan-unverified');
                unverified.appendChild(el('p', 'ph-plan-unverified-title',
                    '补充建议'));
                var unverifiedList = el('ul', 'ph-plan-unverified-list');
                narration.unverified.forEach(function (text) {
                    unverifiedList.appendChild(el('li', null, text));
                });
                unverified.appendChild(unverifiedList);
                box.appendChild(unverified);
            }

            if (draftStatus === 'confirmed') {
                box.appendChild(el('p', 'ph-plan-candidate-confirmed', '已确认该候选行程。'));
            }

            return box;
        }

        /* 候选变化的渲染入口（B07-C22 §4.3：候选期动作不嵌在候选块内部，
         * 迁到输入框上方固定操作条 renderCandidateActions，候选块只承载
         * 展示）。B07-C32 起候选明细只在右栏快照里画，本函数不再挂载任何
         * 候选块，只负责把动作条与快照一起刷新——调用点有五处，逐个补
         * 容易漏，漏一处就是动作条与明细对不上。面板未激活时
         * renderSnapshot 首行即返回，无额外开销。 */
        function renderCandidate() {
            renderCandidateActions();
            renderSnapshot();
        }

        /* B07-C22 §4.3：候选期三态动作渲染到固定操作条的 candidate-actions
         * 容器。三态与按钮映射基本沿用 B07-C13；「重新生成」不再在此重复
         * 放置——唯一入口是操作条的 start 按钮（setStartButton 已按草稿
         * 状态改名），避免同一动作出现两个按钮。 */
        function renderCandidateActions() {
            if (!nodes.candidateActions || !nodes.candidateFindings
                    || !nodes.discard) return;
            var candidate = state.candidate;
            var draftStatus = candidate ? candidate.draft_status : null;
            /* 生成进行中不渲染候选动作：旧候选正待被替换，接受/放弃
             * 都没有意义（服务端同样会拒绝）。 */
            var generating = !!(state.draft && state.draft.status === 'generating');
            var visible = !!(candidate && state.draft && !generating);
            /* P4 真机修正：提示与动作分离——findings 独立整行小字（有才
             * 显示），弃稿按钮并入按钮行且排在主按钮之后。 */
            var hasFindings = !!(candidate && candidate.findings
                && candidate.findings.length);
            nodes.candidateFindings.hidden = !visible || !hasFindings;
            if (visible && hasFindings) {
                nodes.candidateFindings.textContent = '路线提示：'
                    + candidate.findings.join('；')
                    + '。不影响继续编辑与保存。';
            }
            clearNode(nodes.candidateActions);
            var discardable = visible
                && (draftStatus === 'candidate_ready' || draftStatus === 'approved');
            nodes.discard.hidden = !discardable;
            nodes.discard.disabled = state.candidateLoading;
            if (!visible) return;
            if (draftStatus === 'candidate_ready' || draftStatus === 'approved') {
                /* C71 §7：工作稿是讨论稿，不是待保存预览；报告在生成成功后
                   自动保存，已保存成果经报告卡/右侧面板查看，不在此重复入口。 */
            } else if (draftStatus === 'edit_requested') {
                nodes.candidateActions.appendChild(el('p', 'ph-plan-status',
                    '修改已记录，请继续与助手讨论并更新行程工作稿。'));

            } else if (draftStatus === 'confirmed') {
                /* B07-C14：已确认行程的报告入口——candidate 响应携带
                 * artifact 才渲染（C14 前旧 confirmed 行如实不渲染）；
                 * 新标签打开同一直出 URL，与个人中心"我的规划"共用同一
                 * 报告读取语义，不引入第二套预览 UI。 */
                if (candidate.artifact && candidate.artifact.artifact_id) {
                    var reportUrl = API_BASE + '/artifacts/'
                        + encodeURIComponent(candidate.artifact.artifact_id)
                        + '/content';
                    /* B07-C20：优先在工作台右侧整幅面板打开；无面板的
                       宿主回退为新标签直出。 */
                    var reportButton = el('button',
                        'ph-plan-button is-secondary', '查看报告');
                    reportButton.type = 'button';
                    reportButton.addEventListener('click', function () {
                        var panel = window.WorkbenchReportPanel;
                        if (panel && panel.open(reportUrl, '行程报告')) return;
                        window.open(reportUrl, '_blank', 'noopener');
                    });
                    nodes.candidateActions.appendChild(reportButton);
                }
            }
        }

        /* 会话内停靠集合对比（B07-C13 §1.6）：按 heritage_id 对比新旧
         * 候选停靠，展示变更摘要行；仅对比，不做任何事实推断。 */
        function candidateStopEntries(itinerary) {
            var entries = [];
            (itinerary.days || []).forEach(function (day) {
                (day.items || []).filter(function (item) { return item.heritage_id; }).forEach(function (item) {
                    entries.push({id: item.heritage_id, name: item.location || item.title});
                });
            });
            return entries;
        }

        function candidateDiffSummary(prev, next) {
            var prevIds = {};
            var nextIds = {};
            candidateStopEntries(prev).forEach(function (s) { prevIds[s.id] = s.name; });
            candidateStopEntries(next).forEach(function (s) { nextIds[s.id] = s.name; });
            var added = [];
            var removed = [];
            Object.keys(nextIds).forEach(function (id) {
                if (!prevIds[id]) added.push(nextIds[id]);
            });
            Object.keys(prevIds).forEach(function (id) {
                if (!nextIds[id]) removed.push(prevIds[id]);
            });
            var parts = [];
            if (added.length) parts.push('新增停靠 ' + added.join('、'));
            if (removed.length) parts.push('移除停靠 ' + removed.join('、'));
            return parts.length
                ? '与上一版候选相比：' + parts.join('；') + '。'
                : '与上一版候选相比：停靠项目未变化。';
        }

        function loadCandidate() {
            /* 守卫只看草稿，不看任何 DOM 容器：早先曾拿草稿条里的候选容器
               兼作守卫，草稿条一撤那个容器恒为 null，候选数据会根本不去
               拉——右栏快照于是永远停在「没有候选」。 */
            if (!state.draft) return Promise.resolve();
            return request('/planning/drafts/' + encodeURIComponent(state.draft.draft_id) + '/candidate')
                .then(function (candidate) {
                    state.candidate = candidate;
                    if (state.prevCandidate && candidate.draft_status === 'candidate_ready') {
                        state.candidateDiff = candidateDiffSummary(state.prevCandidate, candidate);
                        state.prevCandidate = null;
                    }
                    renderCandidate();
                    renderSnapshot();
                    setStartButton();
                }).catch(function (error) {
                    if (error.status !== 404) {
                        setStatus(error.message || '候选行程读取失败，请稍后重试', true);
                    }
                });
        }

        function cancelGenerationWatch() {
            if (generationWatch.timer) window.clearTimeout(generationWatch.timer);
            generationWatch.timer = null;
            if (generationWatch.closeStream) generationWatch.closeStream();
            generationWatch.closeStream = null;
            generationWatch.active = false;
            generationWatch.runId = null;
            generationWatch.cancelling = false;
            setCancelButton();
        }

        function setCancelButton() {
            if (!nodes.cancelRun || generationWatch.cancelling) return;
            var generating = !!(state.draft && state.draft.status === 'generating');
            var show = generating && !!generationWatch.runId;
            nodes.cancelRun.hidden = !show;
            if (show) {
                nodes.cancelRun.disabled = false;
                nodes.cancelRun.textContent = '取消生成';
            }
        }

        function notifyGenerationTerminal(kind, code) {
            terminalListeners.forEach(function (fn) {
                try { fn({ kind: kind, code: code || null }); } catch (_) { /* 监听器异常不破坏面板 */ }
            });
        }

        /* 生成 Run 终态收尾：回读草稿（驱动候选渲染/失败态），如实提示。
         * kind: 'done' | 'cancelled' | 'failed'。 */
        function finishGenerationWatch(kind, code) {
            cancelGenerationWatch();
            var messages = {
                /* 点面板名而不说方位（B07-C32）：候选明细在右栏快照，窄屏
                   （≤820px）时那块面板落在对话**下方**——「下方」在桌面端
                   就是错的，「右侧」在窄屏是错的，只有面板名两边都成立。 */
                done: '候选行程已生成，请在「规划快照」中核对。',
                cancelled: '已按你的请求取消本次处理。',
                failed: '候选行程生成未完成，可调整规划后重新生成。',
            };
            setStatus(messages[kind] || messages.failed, kind === 'failed');
            refreshDraft().then(function () {
                var actualKind = kind === 'done' && state.candidate
                    && !state.candidate.days.length
                    ? 'blocked' : kind;
                if (actualKind === 'blocked') setStatus('当前行程还没有活动；可直接继续编辑。', false);
                notifyGenerationTerminal(actualKind, code);
            });
        }

        /* EventSource 订阅生成 Run：progress 阶段文案驱动状态条（无百分比），
         * done/error 终止帧收尾；连接丢失回退轮询（真实降级）。 */
        function subscribeGenerationRun(runId) {
            if (typeof window.EventSource !== 'function') return false;
            var es = new EventSource(API_BASE + '/runs/' + encodeURIComponent(runId) + '/events');
            var lastEventId = 0;
            var closed = false;
            var close = function () {
                if (closed) return;
                closed = true;
                es.close();
            };
            var accept = function (event) {
                if (typeof event.data !== 'string') return null;
                var id = Number(event.lastEventId);
                if (!Number.isFinite(id) || id <= lastEventId) return null;
                lastEventId = id;
                try { return JSON.parse(event.data); } catch (_) { return {}; }
            };
            es.addEventListener('progress', function (event) {
                var payload = accept(event);
                if (payload && typeof payload.message === 'string') setStatus(payload.message);
            });
            es.addEventListener('done', function (event) {
                var payload = accept(event);
                close();
                if (generationWatch.runId === runId) finishGenerationWatch('done');
            });
            es.addEventListener('error', function (event) {
                var payload = accept(event);
                close();
                if (generationWatch.runId !== runId) return;
                var code = payload && payload.code;
                if (code === 'RUN_CANCELLED') finishGenerationWatch('cancelled', code);
                else finishGenerationWatch('failed', code);
            });
            es.onerror = function (event) {
                if (typeof event.data === 'string' || closed) return;
                // 订阅丢失：回退轮询草稿状态（既有真实降级路径）。
                close();
                if (generationWatch.runId !== runId) return;
                generationWatch.closeStream = null;
                watchGeneration();
            };
            generationWatch.active = true;
            generationWatch.runId = runId;
            generationWatch.closeStream = close;
            setCancelButton();
            return true;
        }

        function onCancelGeneration() {
            if (!generationWatch.runId || generationWatch.cancelling) return;
            generationWatch.cancelling = true;
            if (nodes.cancelRun) {
                nodes.cancelRun.disabled = true;
                nodes.cancelRun.textContent = '正在取消…';
            }
            setStatus('正在取消…');
            request('/runs/' + encodeURIComponent(generationWatch.runId) + '/cancel', {
                method: 'POST', body: JSON.stringify({}),
            }).catch(function () {
                /* 取消请求失败：恢复按钮可重点，等终态或用户重试。 */
                generationWatch.cancelling = false;
                setCancelButton();
                setStatus('取消未能完成，可再次尝试或等待生成结束。', true);
            });
        }

        function watchGeneration() {
            cancelGenerationWatch();
            generationWatch.active = true;
            generationWatch.startedAt = Date.now();
            var tick = function () {
                if (!state.draft) { cancelGenerationWatch(); return; }
                request('/planning/drafts/' + encodeURIComponent(state.draft.draft_id))
                    .then(function (draft) {
                        applyDraftResponse(draft);
                        if (draft.status === 'generating') {
                            if (Date.now() - generationWatch.startedAt > GENERATION_POLL_TIMEOUT_MS) {
                                cancelGenerationWatch();
                                setStatus('生成耗时较长，请稍后点击「刷新」查看结果。', true);
                            } else {
                                generationWatch.timer = window.setTimeout(tick, GENERATION_POLL_INTERVAL_MS);
                            }
                        } else {
                            cancelGenerationWatch();
                        }
                    }).catch(function () {
                        cancelGenerationWatch();
                        setStatus('生成状态读取失败，请稍后点击「刷新」重试。', true);
                    });
            };
            generationWatch.timer = window.setTimeout(tick, GENERATION_POLL_INTERVAL_MS);
        }

        /* 刷新/切换入口后的状态恢复：候选期三态与 confirmed 均拉候选
         * （B07-C13：edit_requested/approved 各自渲染横幅与灰显），
         * generating 优先经 runs/active 重建订阅（C16；发现失败或
         * EventSource 不可用回退轮询），failed 如实提示（不伪造成功）。 */
        var CANDIDATE_VIEW_STATUSES = [
            'candidate_ready', 'edit_requested', 'approved', 'confirmed'];

        function recoverGenerationSubscription() {
            if (generationWatch.runId) {
                if (!generationWatch.active) watchGeneration();
                return;
            }
            if (!state.threadId) { if (!generationWatch.active) watchGeneration(); return; }
            request('/threads/' + encodeURIComponent(state.threadId) + '/runs/active')
                .then(function (payload) {
                    var run = payload && payload.run;
                    if (state.draft && state.draft.status === 'generating'
                            && run && run.run_kind === 'generation'
                            && subscribeGenerationRun(run.run_id)) {
                        return;
                    }
                    if (!generationWatch.active) watchGeneration();
                })
                .catch(function () {
                    if (!generationWatch.active) watchGeneration();
                });
        }

        function recoverCandidateView() {
            var status = state.draft ? state.draft.status : null;
            if (CANDIDATE_VIEW_STATUSES.indexOf(status) !== -1) {
                loadCandidate();
            } else if (status === 'generating') {
                /* B07-C22 §4.2：generating 期间旧候选若还挂在面板上，
                 * 重渲以应用灰显与「正在重新生成」横幅（onStart 后立即
                 * 生效，不等生成完成）。 */
                if (state.candidate) renderCandidate();
                recoverGenerationSubscription();
            } else {
                cancelGenerationWatch();
                state.candidate = null;
                renderCandidate();
                if (status === 'failed') {
                    setStatus('候选行程生成未完成，可调整规划后重新生成。', true);
                }
            }
        }



        function onDiscardCandidate() {
            if (!state.draft || state.candidateLoading) return;
            state.candidateLoading = true;
            setStatus('正在放弃候选行程…');
            request('/planning/drafts/' + encodeURIComponent(state.draft.draft_id) + '/candidate/discard', {
                method: 'POST',
            }).then(function () {
                return refreshDraft();
            }).then(function () {
                setStatus('已放弃候选行程，可继续调整规划。');
            }).catch(function (error) {
                setStatus(error.message || '操作失败，请稍后重试', true);
                refreshDraft();
            }).finally(function () {
                state.candidateLoading = false;
            });
        }

        function applyDraftResponse(draft) {
            if (!draft || draft.thread_id !== state.threadId) return Promise.resolve(null);
            var epoch = loadEpoch;
            state.draft = draft;
            state.readiness = draft.readiness;
            renderDraftState();
            setStartButton();
            recoverCandidateView();
            renderSnapshot();
            var threadId = state.threadId || draft.thread_id;
            if (!threadId) {
                state.delivery = null; state.workingPlan = null;
                return Promise.resolve(null);
            }
            return request('/threads/' + encodeURIComponent(threadId) + '/working-plan')
                .then(function (view) {
                    if (epoch !== loadEpoch || threadId !== state.threadId) return null;
                    return applyWorkingView(view);
                })
                .catch(function () {
                    if (epoch !== loadEpoch || threadId !== state.threadId) return null;
                    return applyWorkingView(null);
                });
        }

        function refreshDraft() {
            if (!state.draft) return Promise.resolve();
            var epoch = loadEpoch;
            return request('/planning/drafts/' + encodeURIComponent(state.draft.draft_id))
                .then(function (draft) {
                    if (epoch === loadEpoch) return applyDraftResponse(draft);
                }).catch(function () {});
        }

        function onStart() {
            if (!state.draft || !state.candidate || state.starting) return;
            if (!(state.candidate.days || []).length) {
                setStatus('先在行程里加上至少一天的安排，再生成攻略。', true); return;
            }
            if (!_globalReportRequests.length) {
                setStatus('对话入口未加载，请刷新页面后重试。', true); return;
            }
            state.starting = true;
            var previousRevision = state.candidate.revision_id;
            var reportThread = state.draft.thread_id;
            setStartButton();
            setStatus('正在整理攻略，完成后自动保存…');
            Promise.resolve().then(function () {
                return _globalReportRequests[0]({
                    threadId: state.draft.thread_id,
                    text: '帮我生成攻略',
                });
            }).then(function () {
                if (state.draft?.thread_id !== reportThread) return;
                return refreshDraft().then(loadCandidate);
            })
                .then(function () {
                    if (state.draft?.thread_id !== reportThread) return;
                    /* C71：保存结果由服务端 report_saved 事件驱动报告卡刷新；
                       这里不再打开"未保存预览"。 */
                    setStatus('攻略处理完成；保存结果以报告卡与右侧面板为准。');
                }).catch(function (error) {
                    setStatus(error.message || '攻略制作未完成，原行程仍保留。', true);
                }).finally(function () { state.starting = false; setStartButton(); });
        }


        function load() {
            var epoch = ++loadEpoch;
            setStatus('正在读取收藏与规划草稿…');
            /* 旧确认卡随重新加载失效（草稿可能已被更换）；旧候选与生成
             * 轮询一并失效，随草稿重新恢复（不跨草稿延续）；候选对比
             * 属同一生命周期（跨刷新不持久化，B07-C13 §1.6）。 */
            cancelGenerationWatch();
            state.candidate = null;
            state.prevCandidate = null;
            state.candidateDiff = null;
            /* 跳过标记同属「本次会话问答」状态，随草稿重建复位（B07-C20）。 */
            renderCandidate();
            /* B07-C18 D-5：外部 Thread 口径优先——URL ?thread=（工作台回跳）
             * 指定会话时草稿按该 Thread 过滤，而非默认绑 drafts[0]；指定
             * 会话无草稿则保持无草稿态（ensureThreadId 复用同一口径）。 */
            if (!state.threadId && getExternalThreadId) {
                state.threadId = getExternalThreadId() || null;
            }
            var threadId = state.threadId;
            return request('/planning/bootstrap').then(function (payload) {
                if (epoch !== loadEpoch || threadId !== state.threadId) return null;
                var drafts = payload.drafts || [];
                var summary = state.threadId
                    ? drafts.find(function (d) { return d.thread_id === state.threadId; })
                    // 2026-11-08 入口语义：无指定会话 → 新会话空态。
                    : null;
                if (summary) {
                    state.threadId = summary.thread_id;
                    return request('/planning/drafts/' + encodeURIComponent(summary.draft_id))
                        .then(function (draft) {
                            if (epoch === loadEpoch) return applyDraftResponse(draft);
                        });
                }
                state.draft = null;
                state.readiness = null;
                state.delivery = null;
                state.workingPlan = null;
                state.candidate = null;
                state.autoOpenedSnapshotFor = null;
                cancelGenerationWatch();
                renderCandidate();
                renderDraftState();
                renderSnapshot();
                setStartButton();
                return null;
            }).then(function () {
                if (epoch !== loadEpoch) return;
                /* 无草稿态不加提示文案：入口是欢迎卡上的「开始规划」
                 * 按钮与主对话输入框，不再有「建立规划草稿」按钮。 */
                setStatus('');
            }).catch(function (error) {
                if (epoch !== loadEpoch) return;
                setStatus(error.status === 401 ? '请先登录后再使用智能规划。'
                    : (error.message || '加载失败'), true);
            });
        }

        if (nodes.start) nodes.start.addEventListener('click', onStart);
        if (nodes.cancelRun) nodes.cancelRun.addEventListener('click', onCancelGeneration);
        /* 「刷新」不再是静态节点（B07-C32）：它原先长在草稿条里，草稿条撤掉
           后由 renderSnapshot 每次重绘时现建现绑，故此处无绑定。 */
        setStartButton();
        if (!options || options.autoLoad !== false) load();

        return {
            sync: function (threadId) {
                /* 工作台 Thread 切换：同 thread 恢复同一草稿（无草稿则显示空态）。 */
                if (state.threadId === (threadId || null)) return load();
                state.threadId = threadId || null;
                state.conditionsExpanded = null;
                state.expandedDays = null;
                state.draft = null;
                state.readiness = null;
                state.delivery = null;
                state.workingPlan = null;
                state.prevCandidate = null;
                state.candidateDiff = null;
                /* 收藏问答标记随 Thread 走（服务端不记录「问过没有」）。 */
                state.autoOpenedSnapshotFor = null;
                renderDraftState();
                renderSnapshot();
                return load();
            },
            hasDraft: hasDraft,
            workingView: function (threadId) {
                return state.threadId === threadId ? state.workingPlan : null;
            },
            onGenerationTerminal: function (fn) {
                if (typeof fn === 'function' && terminalListeners.indexOf(fn) === -1) {
                    terminalListeners.push(fn);
                }
            },
            /* B07-C22 §4.4：草稿状态变化订阅；注册即回调一次当前状态，
             * 注册方无需等下一次变化才知道初始值。 */
            onDraftChange: function (fn) {
                if (typeof fn !== 'function' || draftListeners.indexOf(fn) !== -1) return;
                draftListeners.push(fn);
                try { fn({ threadId: state.threadId, hasDraft: !!state.draft,
                           status: state.draft ? state.draft.status : null }); } catch (_) {}
            },
            /* B07-C22 §5：右栏规划快照的渲染与轮询（数据同源于本面板）。 */
            bindSnapshot: bindSnapshot,
            setSnapshotActive: setSnapshotActive,
        };
    }

    var _panels = [];
    var _globalReportRequests = [];
    var _globalTerminalListeners = [];
    var _globalDraftListeners = [];

    function initAll(roots, options) {
        Array.prototype.slice.call(roots || []).forEach(function (root) {
            var panel = initPanel(root, options); /* 已绑定的面板返回 null */
            if (panel && _panels.indexOf(panel) === -1) {
                _panels.push(panel);
                /* 后绑定面板补挂既有全局终态监听（注册时机无关）。 */
                _globalTerminalListeners.forEach(function (fn) { panel.onGenerationTerminal(fn); });
            }
        });
        return _panels.slice();
    }

    document.addEventListener('DOMContentLoaded', function () {
        /* 个人中心简略版自动绑定；工作台面板由 agent-workbench.js 先以
         * autoLoad:false 显式 init（绑定守卫使此处自动绑定对它无操作）。
         * B07-C18 D-5：URL 带 ?thread=（工作台回跳）时草稿面板与同页
         * 简略对话绑定同一 Thread，避免对话与草稿指向不同会话。 */
        var urlThread = null;
        try {
            urlThread = new URLSearchParams(window.location.search).get('thread');
        } catch (_) { urlThread = null; }
        initAll(document.querySelectorAll('[data-ph-plan-panel="1"]'),
            urlThread ? { getThreadId: function () { return urlThread; } } : null);
    });

    /*
     * 工作台用法（agent-workbench.js 需先于本模块执行其 DOMContentLoaded）：
     *   HeritagePlanningDraft.init(panels, { autoLoad: false, getThreadId: fn })
     * 随后在 Thread 变化处调用 HeritagePlanningDraft.sync(threadId)。
     */
    window.HeritagePlanningDraft = {
        onReportRequest: function (fn) {
            if (typeof fn === 'function' && _globalReportRequests.indexOf(fn) === -1) _globalReportRequests.push(fn);
        },
        init: initAll,
        sync: function (threadId) {
            /* 返回 Promise：调用方（工作台 selectThread）在切 Thread 后需要
             * 等草稿加载落定，才能安全地紧接着建草稿（避免撞上 load 在途
             * 被早期返回挡掉）。 */
            return Promise.all(_panels.map(function (panel) {
                return panel.sync(threadId);
            }));
        },
        hasDraft: function () {
            return _panels.some(function (panel) { return panel.hasDraft(); });
        },
        workingView: function (threadId) {
            for (var i = 0; i < _panels.length; i++) {
                var view = _panels[i].workingView(threadId);
                if (view) return view;
            }
            return null;
        },
        /* 生成 Run 终态广播（C16 D-4）：候选就绪/失败/取消时主链给一行
         * 引导（agent-workbench.js / compact-planning.js 注册）。 */
        onGenerationTerminal: function (fn) {
            if (typeof fn !== 'function' || _globalTerminalListeners.indexOf(fn) !== -1) return;
            _globalTerminalListeners.push(fn);
            _panels.forEach(function (panel) { panel.onGenerationTerminal(fn); });
        },
        /* 草稿状态变化广播（B07-C22 §4.4）：注册即由各面板回调一次当前
         * 状态（单面板宿主下等价于一次回调）。 */
        onDraftChange: function (fn) {
            if (typeof fn !== 'function' || _globalDraftListeners.indexOf(fn) !== -1) return;
            _globalDraftListeners.push(fn);
            _panels.forEach(function (panel) { panel.onDraftChange(fn); });
        },
        /* 右栏规划快照（B07-C22 §5）：渲染与 2s 轮询委托给各面板
         * （现役宿主单面板；数据同源，多面板重复渲染无害）。 */
        bindSnapshot: function (node) {
            _panels.forEach(function (panel) { panel.bindSnapshot(node); });
        },
        setSnapshotActive: function (active) {
            _panels.forEach(function (panel) { panel.setSnapshotActive(active); });
        },
    };
}());
