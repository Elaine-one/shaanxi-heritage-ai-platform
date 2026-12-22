/*
 * 交互式非遗旅行规划问答卡（canonical /api/v1）。
 *
 * 唯一宿主是完整工作台（agent-workbench.html）：agent-workbench.js 以
 * autoLoad:false 显式 init，并在 Thread 切换处调用 sync。个人中心简略
 * 入口为纯对话，不绑定本模块。
 *
 * 草稿真相在服务端：收藏经 Django session 认证的 allow-list bridge 读取；
 * 用户作答提交受控值，服务端返回的 readiness/摘要/卡片整体重绘。
 * 对话工具维护真实行程工作稿；生成攻略交给当前聊天：生成成功后自动保存
 * 并推进版本（旧的二段式保存链已退役，也没有前端「生成」按钮——报告
 * 请求经 onReportRequest 注册的宿主入口分发，见 requestReport）。
 *
 * 本模块只投影服务端规划状态并承接受控生成/确认操作。
 * 意图识别、建草稿和条件补全由 Agent 工具完成；交互问题由共享组件承接。
 * 不提供前端 proposals、手动建草稿或固定问题队列。
 *
 * 安全边界：服务端字段一律 createElement/textContent 渲染，不使用
 * innerHTML；API 基址固定同源 /api/v1；不把 Cookie 发往第三方；不把
 * thread/草稿正文写入 localStorage；缩略图仅接受 http(s)/同源相对/data
 * 图片 URL。
 */
(function () {
    'use strict';

    var API_BASE = '/api/v1';
    var KIND_LABELS = {
        heritage: '非遗参观', dining: '餐饮', poi: '游览点',
        transport: '交通衔接', lodging: '住宿', rest: '休息',
        optional: '可选安排',
    };
    var SNAPSHOT_POLL_INTERVAL_MS = 2000;

    function userErrorText(error, fallback) {
        if (window.C71NoticeCopy && window.C71NoticeCopy.errorText) {
            return window.C71NoticeCopy.errorText(error, fallback || '请求未能完成，请稍后重试。');
        }
        return fallback || '请求未能完成，请稍后重试。';
    }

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

    function initPanel(root, options) {
        if (!root || root.dataset.phPlanBound === '1') return null;
        root.dataset.phPlanBound = '1';

        var getExternalThreadId = options && typeof options.getThreadId === 'function'
            ? options.getThreadId : null;

        var state = {
            threadId: null, draft: null,
            readiness: null, delivery: null,
            workingPlan: null,
            conditionsExpanded: null, expandedDays: null,
            /* 本页会话内已因工作稿自动掀开过快照的 Thread（每个只掀开
             * 一次；用户手动关掉面板后同 Thread 的后续推进不再弹出）。
             * Thread 失去工作稿时移除标记：同会话后续新建工作稿仍掀开。 */
            autoOpenedThreads: new Set(),
            /* 轮询失败提示只给一次，成功后自动清除并复位。 */
            refreshErrorShown: false,
        };
        var loadEpoch = 0;
        /* 草稿状态变化监听：工作台据此切换常驻入口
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
        };

        function setStatus(text, isError) {
            if (!nodes.status) return;
            nodes.status.replaceChildren();
            nodes.status.textContent = text || '';
            nodes.status.classList.toggle('is-error', !!isError);
        }

        /* 失败态：错误文案 + 内联「重试」。重试即重走 load()；任何一次
         * 成功读取都会经 clearErrorStatus/setStatus('') 清掉失败 UI，
         * 单条坏数据或瞬时失败不会永久卡住页面。 */
        function setStatusError(text) {
            if (!nodes.status) return;
            nodes.status.classList.add('is-error');
            nodes.status.replaceChildren(document.createTextNode(text));
            var retry = document.createElement('button');
            retry.type = 'button';
            retry.className = 'ph-plan-status-retry';
            retry.textContent = '重试';
            retry.addEventListener('click', function () {
                setStatus('正在读取收藏与规划草稿…');
                load();
            });
            nodes.status.appendChild(retry);
        }

        function clearErrorStatus() {
            if (nodes.status && nodes.status.classList.contains('is-error')) {
                setStatus('');
            }
        }

        /* ── 草稿显隐汇聚点 ─────────────────────────────────
         * 草稿的呈现已全部落在右栏快照，本函数不画任何草稿界面，只做两
         * 件事：把「有没有草稿」同步给欢迎卡（CSS 承接显隐）；在工作稿
         * 出现时掀开右栏——行程明细只在那边，不打开就等于「存下了却
         * 看不见」。自动掀开按 Thread 只触发一次：用户手动关掉面板后，
         * 同 Thread 的后续工作稿推进不再反复弹出。preserveAutoOpen 由
         * Thread 切换的清场重绘使用——此时新 Thread 的草稿尚未加载，
         * 无草稿只是过渡态，不得据此移除「已掀开」标记。 */
        function renderDraftState(preserveAutoOpen) {
            var hasDraft = !!state.draft;
            var workingRevision = state.workingPlan
                ? state.workingPlan.working_revision_id : null;
            if (hasDraft && workingRevision && state.threadId
                    && !state.autoOpenedThreads.has(state.threadId)) {
                /* 掀开失败（宿主无右栏/窄视口不允许自动掀开）不计入：
                 * 等条件满足时仍补掀一次。 */
                if (openSnapshotPanel()) {
                    state.autoOpenedThreads.add(state.threadId);
                }
            }
            if ((!hasDraft || !workingRevision) && !preserveAutoOpen) {
                state.autoOpenedThreads.delete(state.threadId);
            }
            /* 有草稿时收起欢迎卡（其内「开始规划」入口随之隐藏），
             * 由 CSS 承接，避免与 agent-workbench.js 的显隐逻辑打架。 */
            root.classList.toggle('has-draft', hasDraft);
            notifyDraftChange();
        }

        function hasDraft() { return !!state.draft; }

        /* 摘要构建：草稿条与右栏快照共用同一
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

        /* ── 右栏「规划快照」────────────────────────────────
         * 面板默认态（有草稿时）：草稿摘要/就绪缺口/候选概要/待确认项，
         * 数据全部来自本面板已加载的草稿状态——同源数据，双处呈现一致。
         * 可见期间 2s 轮询草稿版本：版本未变不动任何 UI（用户可能正填
         * 问答卡输入框）；变了走 refreshDraft 全量校准。 */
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
                var findings = !!(state.workingPlan && state.workingPlan.findings
                    && state.workingPlan.findings.length);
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
                /* 工作稿就是候选：右侧逐日展示，对话继续用 edit_working_draft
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
                    dayHead.appendChild(el('span', 'ph-plan-working-day-theme', day.display_title || day.theme || day.plan_date || '当天安排'));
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
                /* 服务端工作稿 findings（时段冲突/缺地点/路线未测量等）：
                   与逐日时间轴同卡呈现，文案自带天与活动定位。 */
                if (working.findings && working.findings.length) {
                    var findingsBox = el('div', 'ph-plan-working-findings');
                    var counts = (working.delivery && working.delivery.issue_counts) || {};
                    var countParts = [];
                    if (counts.pending_count) {
                        countParts.push('待确认 ' + counts.pending_count + ' 项');
                    }
                    if (counts.route_unmeasured_count) {
                        countParts.push('未测量交通 ' + counts.route_unmeasured_count + ' 段');
                    }
                    if (counts.verification_count) {
                        countParts.push('待核实 ' + counts.verification_count + ' 项');
                    }
                    findingsBox.appendChild(el('p', 'ph-plan-working-findings-title',
                        countParts.length
                            ? '待核实 / 待确认（' + countParts.join(' · ') + '）'
                            : '待核实 / 待确认'));
                    var findingList = el('ul', 'ph-plan-working-findings-list');
                    working.findings.forEach(function (finding) {
                        var prefix = finding.category === 'decision' ? '待确认：'
                            : (finding.code === 'route_unmeasured' ? '未测量交通：'
                                : (finding.category === 'info' ? '' : '待核实：'));
                        findingList.appendChild(el('li', null,
                            prefix + (finding.message || '')));
                    });
                    findingsBox.appendChild(findingList);
                    workingCard.appendChild(findingsBox);
                }
                node.appendChild(workingCard);
            }
            /* 手动刷新入口：原先是草稿条里那颗「刷新」，随草稿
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
            refreshDraft(true)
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

        /* 掀开右栏并落在快照态。面板显隐归工作台（
         * agent-workbench.js）所有，规划模块只发请求；宿主没有右栏、
         * 或当前视口不允许自动掀开时返回 false，调用方据此决定是否
         * 记「已掀开」，不报错也不降级出第二套 UI。 */
        function openSnapshotPanel() {
            var panel = window.WorkbenchReportPanel;
            return !!(panel && typeof panel.openSnapshot === 'function'
                && panel.openSnapshot());
        }

        /* ── 候选行程（-E）：只渲染服务端事实，缺数据如实标注 ── */

        function applyDraftResponse(draft, epoch, polling) {
            if (!draft || draft.thread_id !== state.threadId) return Promise.resolve(null);
            var threadId = draft.thread_id;
            return request('/threads/' + encodeURIComponent(threadId) + '/working-plan')
                .then(function (view) {
                    if (epoch !== loadEpoch || threadId !== state.threadId) return null;
                    // 条件和行程使用同一草稿及需求版本。
                    if (view?.draft_id !== draft.draft_id || view.requirements_version !== draft.version) return null;
                    if (polling && draft.version === state.draft?.version && draft.status === state.draft?.status
                        && JSON.stringify(view) === JSON.stringify(state.workingPlan)) return state.delivery;
                    state.draft = draft;
                    state.readiness = draft.readiness;
                    state.workingPlan = view || null;
                    state.delivery = view?.delivery || null;
                    renderDraftState();
                    renderSnapshot();
                    return state.delivery;
                });
        }

        function refreshDraft(polling) {
            if (!state.draft) return Promise.resolve();
            var epoch = ++loadEpoch;
            return request('/planning/drafts/' + encodeURIComponent(state.draft.draft_id))
                .then(function (draft) {
                    if (epoch !== loadEpoch) return;
                    /* 成功读取即清错误态并复位提示标记（无论本次是否有
                     * 变更需要应用）。 */
                    state.refreshErrorShown = false;
                    clearErrorStatus();
                    return applyDraftResponse(draft, epoch, polling);
                }).catch(function (error) {
                    /* 轮询失败保留最后一致视图（单条坏数据不会永久覆盖
                     * 页面，下一轮 2s 轮询会继续重试）：状态区只给一次可
                     * 重试提示，不逐帧刷屏；后续成功自动清除。 */
                    if (epoch !== loadEpoch || state.refreshErrorShown) return;
                    state.refreshErrorShown = true;
                    setStatusError(userErrorText(error, '行程状态读取失败，请稍后重试。'));
                });
        }


        function load() {
            var epoch = ++loadEpoch;
            state.refreshErrorShown = false;
            setStatus('正在读取收藏与规划草稿…');
            /* 旧确认卡随重新加载失效（草稿可能已被更换）。 */
            renderSnapshot();
            /* 外部 Thread 口径优先——URL ?thread=（工作台回跳）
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
                    // 入口语义：无指定会话 → 新会话空态。
                    : null;
                if (summary) {
                    state.threadId = summary.thread_id;
                    return request('/planning/drafts/' + encodeURIComponent(summary.draft_id))
                        .then(function (draft) {
                            if (epoch === loadEpoch) return applyDraftResponse(draft, epoch);
                        });
                }
                state.draft = null;
                state.readiness = null;
                state.delivery = null;
                state.workingPlan = null;
                renderDraftState();
                renderSnapshot();
                return null;
            }).then(function () {
                if (epoch !== loadEpoch) return;
                /* 无草稿态不加提示文案：入口是欢迎卡上的「开始规划」
                 * 按钮与主对话输入框，不再有「建立规划草稿」按钮。 */
                setStatus('');
            }).catch(function (error) {
                if (epoch !== loadEpoch) return;
                /* 失败态可重试：401 给登录指引，其余给通用失败文案；重试
                 * 重走同一条 load 链，成功后由 setStatus('') 清空状态区。 */
                setStatusError(error.status === 401
                    ? '请先登录后再使用智能规划。'
                    : userErrorText(error, '加载失败，请稍后重试。'));
            });
        }

        /* 「刷新」不再是静态节点：它原先长在草稿条里，草稿条撤掉
           后由 renderSnapshot 每次重绘时现建现绑，故此处无绑定。 */
        if (!options || options.autoLoad !== false) load();

        return {
            sync: function (threadId) {
                /* 工作台 Thread 切换：同 thread 恢复同一草稿（无草稿则显示空态）。
                 * autoOpenedThreads 跨切换保留：每个 Thread 本页会话内只自动掀开一次。 */
                if (state.threadId === (threadId || null)) return load();
                state.threadId = threadId || null;
                state.conditionsExpanded = null;
                state.expandedDays = null;
                state.draft = null;
                state.readiness = null;
                state.delivery = null;
                state.workingPlan = null;
                renderDraftState(true);
                renderSnapshot();
                return load();
            },
            hasDraft: hasDraft,
            workingView: function (threadId) {
                return state.threadId === threadId ? state.workingPlan : null;
            },
            /* 草稿状态变化订阅；注册即回调一次当前状态，
             * 注册方无需等下一次变化才知道初始值。 */
            onDraftChange: function (fn) {
                if (typeof fn !== 'function' || draftListeners.indexOf(fn) !== -1) return;
                draftListeners.push(fn);
                try { fn({ threadId: state.threadId, hasDraft: !!state.draft,
                           status: state.draft ? state.draft.status : null }); } catch (_) {}
            },
            /* 右栏规划快照的渲染与轮询（数据同源于本面板）。 */
            bindSnapshot: bindSnapshot,
            setSnapshotActive: setSnapshotActive,
        };
    }

    var _panels = [];
    var _globalReportRequests = [];
    var _globalDraftListeners = [];

    function initAll(roots, options) {
        Array.prototype.slice.call(roots || []).forEach(function (root) {
            var panel = initPanel(root, options); /* 已绑定的面板返回 null */
            if (panel && _panels.indexOf(panel) === -1) {
                _panels.push(panel);
            }
        });
        return _panels.slice();
    }

    document.addEventListener('DOMContentLoaded', function () {
        /* 个人中心简略版自动绑定；工作台面板由 agent-workbench.js 先以
         * autoLoad:false 显式 init（绑定守卫使此处自动绑定对它无操作）。
         * URL 带 ?thread=（工作台回跳）时草稿面板与同页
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
     * HeritagePlanningDraft.init(panels, { autoLoad: false, getThreadId: fn })
     * 随后在 Thread 变化处调用 HeritagePlanningDraft.sync(threadId)。
     */
    window.HeritagePlanningDraft = {
        onReportRequest: function (fn) {
            if (typeof fn === 'function' && _globalReportRequests.indexOf(fn) === -1) _globalReportRequests.push(fn);
        },
        /* 报告请求入口（规划卡/快捷动作共用）：经宿主注册的处理器分发
         * （onReportRequest 注册，含运行中/会话切换守卫）。宿主缺位或
         * 未注册时如实拒绝，不伪造成功。 */
        requestReport: function (payload) {
            var handler = _globalReportRequests[0];
            if (!handler) {
                return Promise.reject(new Error('对话入口未加载，请刷新页面后重试。'));
            }
            return Promise.resolve().then(function () { return handler(payload); });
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
        /* 草稿状态变化广播：注册即由各面板回调一次当前
         * 状态（单面板宿主下等价于一次回调）。 */
        onDraftChange: function (fn) {
            if (typeof fn !== 'function' || _globalDraftListeners.indexOf(fn) !== -1) return;
            _globalDraftListeners.push(fn);
            _panels.forEach(function (panel) { panel.onDraftChange(fn); });
        },
        /* 右栏规划快照：渲染与 2s 轮询委托给各面板
         * （现役宿主单面板；数据同源，多面板重复渲染无害）。 */
        bindSnapshot: function (node) {
            _panels.forEach(function (panel) { panel.bindSnapshot(node); });
        },
        setSnapshotActive: function (active) {
            _panels.forEach(function (panel) { panel.setSnapshotActive(active); });
        },
    };
}());
