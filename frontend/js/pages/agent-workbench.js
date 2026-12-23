/*
 * canonical 非遗对话工作台。
 *
 * Thread 与 Transcript 是唯一对话历史来源。前端只在 URL 中保存当前 thread；
 * 对话正文不写入浏览器存储，仅按用户与 Thread 保存未发送的输入草稿与
 * 阅读位置（登出时清理），避免共享设备跨账号泄漏。
 */
(function () {
    'use strict';

    // 只走同源 canonical 路由：不接受运行时远端 URL，避免把 Django Session/CSRF
    // Cookie 发送到任意第三方。实际反向代理接通前，页面会明确显示未连接状态。
    const API_BASE = '/api/v1';
    const MAX_INPUT_LENGTH = 4000;
    // 与 agent-workbench.css 的 .composer-box textarea 的 max-height 一致：
    // 到顶后不再增高，改为容器内滚动。
    const INPUT_MAX_HEIGHT = 168;
    // EventSource 断线自动重连期间的连续错误上限：超过后主动停连并提示，
    // 不无限重试（登录失效等场景 readyState 会直接变为 CLOSED，同样停连）。
    const STREAM_ERROR_LIMIT = 8;

    class CanonicalRequestError extends Error {
        constructor(message, status, code) {
            super(message);
            this.name = 'CanonicalRequestError';
            this.status = status;
            this.code = code;
        }
    }

    function csrfToken() {
        if (typeof window.getCsrfToken === 'function') return window.getCsrfToken();
        const prefix = 'csrftoken=';
        return document.cookie.split(';').map((part) => part.trim())
            .find((part) => part.startsWith(prefix))?.slice(prefix.length) || null;
    }

    async function ensureCsrfToken() {
        if (csrfToken()) return csrfToken();
        const response = await fetch('/api/auth/csrf/', { credentials: 'include' });
        if (!response.ok || !csrfToken()) {
            throw new CanonicalRequestError('无法建立安全请求，请刷新后重试。', response.status, 'CSRF_FAILURE');
        }
        return csrfToken();
    }

    async function canonicalRequest(path, options = {}) {
        const method = (options.method || 'GET').toUpperCase();
        const headers = new Headers(options.headers || {});
        if (!['GET', 'HEAD', 'OPTIONS'].includes(method)) {
            headers.set('X-CSRFToken', await ensureCsrfToken());
        }
        if (options.body !== undefined) headers.set('Content-Type', 'application/json');

        let response;
        try {
            response = await fetch(`${API_BASE}${path}`, {
                ...options,
                method,
                headers,
                credentials: 'include',
            });
        } catch (_) {
            throw new CanonicalRequestError('暂时无法连接，请稍后重试。', 0, 'NETWORK_UNAVAILABLE');
        }

        if (!response.ok) {
            let payload = null;
            try { payload = await response.json(); } catch (_) { /* fixed safe message below */ }
            // 未知/内部异常正文不回显（shared/notice-copy.js 统一把关）。
            const safeMessage = window.C71NoticeCopy
                ? window.C71NoticeCopy.fromPayload(payload)
                : '请求未能完成，请稍后重试。';
            throw new CanonicalRequestError(safeMessage, response.status, payload?.code || 'REQUEST_FAILED');
        }
        return response;
    }

    const conversationFormat = window.C71ConversationFormat;
    const formatTime = conversationFormat.formatTime;
    const rememberTranscriptOutputEnds = conversationFormat.rememberTranscriptOutputEnds;
    const skipPersistedDeltaPrefix = conversationFormat.skipPersistedDeltaPrefix;
    const formatThinkingDuration = conversationFormat.formatThinkingDuration;
    const fetchRunStatus = conversationFormat.createFetchRunStatus(canonicalRequest);

    function isTerminal(status) {
        return ['completed', 'failed', 'cancelled'].includes(String(status).toLowerCase());
    }

    function setupWorkbench() {
        /* 共享会话状态控制器（草稿/发送守卫/报告卡模型）——
           两入口共用，页面只做布局适配。 */
        const c71 = { state: window.C71Session.createSessionState() };
        const elements = {
            threadList: document.getElementById('thread-list'),
            loadMoreThreads: document.getElementById('load-more-threads'),
            threadActions: document.getElementById('thread-actions'),
            renameAction: document.getElementById('thread-action-rename'),
            pinAction: document.getElementById('thread-action-pin'),
            renameDialog: document.getElementById('thread-rename-dialog'),
            renameForm: document.getElementById('thread-rename-form'),
            renameInput: document.getElementById('thread-rename-input'),
            renameError: document.getElementById('thread-rename-error'),
            renameCancel: document.getElementById('thread-rename-cancel'),
            newThread: document.getElementById('new-thread-button'),
            refreshThreads: document.getElementById('refresh-threads-button'),
            messageList: document.getElementById('message-list'),
            // 消息只渲染进 #transcript——欢迎卡与一问一答
            // 卡片槽是它的兄弟节点，不被 Transcript 重绘清掉。
            transcript: document.getElementById('transcript'),
            welcome: document.getElementById('welcome-card'),
            form: document.getElementById('message-form'),
            input: document.getElementById('message-input'),
            inputCount: document.getElementById('input-count'),
            send: document.getElementById('send-button'),
            scrollToBottom: document.getElementById('scroll-to-bottom-button'),
            root: document.querySelector('.agent-workbench'),
            sidebarToggle: document.getElementById('sidebar-toggle'),
            railNew: document.getElementById('rail-new'),
            railThreads: document.getElementById('rail-threads'),
            railReports: document.getElementById('rail-reports'),
            reportsEntry: document.getElementById('reports-entry'),
            /* 常驻规划入口 chip（输入框上方固定层）。 */
            /* 模型 ask_user 交互卡（composer-annex 内）。 */
            interactionCardBox: document.getElementById('interaction-card-box'),
            composerAnnex: document.getElementById('composer-annex'),
            /* 我的规划与报告查看：右侧整幅面板。
               规划快照态（有草稿时默认）与快照态头部的列表入口。 */
            reportPanel: document.getElementById('workbench-report-panel'),
            reportPanelTitle: document.getElementById('report-panel-title'),
            reportPanelSnapshot: document.getElementById('report-panel-snapshot'),
            reportPanelSnapshotLink: document.getElementById('report-panel-snapshot-link'),
            reportPanelListLink: document.getElementById('report-panel-list-link'),
            reportPanelClose: document.getElementById('report-panel-close'),
            reportPanelBack: document.getElementById('report-panel-back'),
            reportPanelList: document.getElementById('report-panel-list'),
            reportPanelViewer: document.getElementById('report-panel-viewer'),
            reportPanelFrame: document.getElementById('report-panel-frame'),
            reportFrameState: document.getElementById('report-panel-frame-state'),
            reportFrameMessage: document.getElementById('report-panel-frame-message'),
            reportRetry: document.getElementById('report-panel-retry'),
            reportPanelToggle: document.getElementById('report-panel-toggle'),
            /* 输入区上方的报告卡（查看/更新/下载；报告操作不在
               输入框区域堆按钮，卡片只承载成果入口）。 */
            reportCard: document.getElementById('c71-report-card'),
            resizer: document.getElementById('workbench-resizer'),
            title: document.getElementById('conversation-title'),
            state: document.getElementById('connection-state'),
            notice: document.getElementById('conversation-notice'),
        };
        const state = {
            activeThreadId: null, running: false, threads: [],
            threadsNextCursor: null, threadsLoading: false,
            transcriptThreadId: null,
            activeRunId: null, cancelling: false,
            // 正在做「权威核对」的恢复订阅：同一条断流链只允许一次，
            // 避免恢复失败后自己再触发恢复而无限重试。
            reconciling: false,
            answeredQuestions: new Set(), pendingQuestionKey: null,
            pendingInteractionId: null,
            snapshotAutoOpenedFor: new Set(),
            planningPanelSignals: new Set(),
            reportRefreshEpoch: 0,
            reportFrameEpoch: 0,
            reportFrameController: null,
            reportFrameCleanup: null,
            reportOperation: null,
            reportOperationThreadId: null,
            // 发送键形态：'send'（↑ 发送）/ 'waiting'（请求在途、尚无
            // run_id）/ 'stop'（Run 在跑，■ 停止）。见 setSendMode。
            sendMode: 'send',
            // 常驻规划入口：消息有无由 Transcript 渲染
            // 维护；草稿状态由规划模块 onDraftChange 推送。
            hasMessages: false,
            draftInfo: { hasDraft: false, status: null },
            reportPanelView: null,      // 'snapshot' | 'list' | 'report'
            // 报告阅读态：来源视图（from: 'snapshot'|'list'）与来源 Thread
            // 一起记录——返回按来源走，跨 Thread 的旧报告由 Thread 切换
            // 清理失效，重开不再读出别的会话内容。
            reportPanelReport: null,    // {url, title, threadId, from}
            reportPanelReturnFocus: null,
        };
        /* 线程选择代际：初始化/建线程/切线程并发时，只有最新一次选择
           可以继续写 DOM/URL；旧代际的 await 完成后必须静默退场。 */
        let selectionEpoch = 0;
        const persistedOutputEnds = new Map();

        function setConnection(kind, text) {
            elements.state.dataset.state = kind;
            const icon = kind === 'checking' ? 'fa-circle-notch fa-spin' : kind === 'ready' ? 'fa-circle-check' : 'fa-circle-exclamation';
            elements.state.replaceChildren();
            const iconNode = document.createElement('i');
            iconNode.className = `fa-solid ${icon}`;
            elements.state.append(iconNode, document.createTextNode(` ${text}`));
        }

        /* 权威终态已确认且 Transcript 回读成功后，连接横幅复位「已连接」：
           断流期间的「状态未核实」警告只属于未核实窗口，不得在终态后残留
           与失败提示叠加。非当前 Thread 不写横幅（防后台会话覆盖前台）。 */
        function markConnectedFor(threadId) {
            if (state.activeThreadId === threadId) setConnection('ready', '已连接');
        }

        function setNotice(message, isError = false) {
            if (!message) {
                elements.notice.hidden = true;
                elements.notice.textContent = '';
                elements.notice.classList.remove('is-error');
                return;
            }
            elements.notice.hidden = false;
            elements.notice.textContent = message;
            elements.notice.classList.toggle('is-error', isError);
        }

        function userErrorText(error, fallback) {
            if (window.C71NoticeCopy?.errorText) {
                return window.C71NoticeCopy.errorText(error, fallback || '请求未能完成，请稍后重试。');
            }
            return fallback || '请求未能完成，请稍后重试。';
        }

        function showCanonicalError(error) {
            const requiresLogin = error instanceof CanonicalRequestError && error.status === 401;
            setNotice(
                requiresLogin ? '请先登录后再使用智能规划。'
                    : userErrorText(error, '对话暂时无法继续，请稍后重试。'),
                true,
            );
            setConnection('error', requiresLogin ? '需要登录' : '服务连接异常');
            return requiresLogin;
        }

        function updateUrl(threadId) {
            const url = new URL(window.location.href);
            if (threadId) url.searchParams.set('thread', threadId);
            else url.searchParams.delete('thread');
            window.history.replaceState({}, '', url);
            syncBackLinks(threadId);
        }

        /* 唯一的选择权声明点：activeThreadId、URL 与代际同时推进。 */
        function claimThread(threadId) {
            const previousThreadId = state.activeThreadId;
            // 空会话（无 thread）里已输入的草稿属于“下一条要发的消息”：
            // 新建/选中首个 Thread 时迁移过去，而不是被空草稿覆盖。
            const carryDraft = previousThreadId === null && threadId
                ? elements.input.value : '';
            if (previousThreadId !== threadId) {
                writeInputDraft(previousThreadId, elements.input.value);
                saveScrollPosition(previousThreadId);
                state.streamBinding?.detach();
                resetReportPanelForThreadSwitch();
            }
            selectionEpoch += 1;
            state.reportRefreshEpoch += 1;
            state.reconciling = false;
            state.cancelling = false;
            state.activeThreadId = threadId;
            if (previousThreadId !== threadId) {
                if (carryDraft && !readInputDraft(threadId)) {
                    writeInputDraft(threadId, carryDraft);
                }
                restoreInputDraft(threadId);
                // 空态草稿已迁移到首个 Thread：清掉 __new__ 槽，避免下次
                // 以空态进入工作台时把已发送的旧文本重新填回输入框。
                if (previousThreadId === null && threadId) writeInputDraft(null, '');
            }
            updateUrl(threadId);
            syncConversationTitle();
            return selectionEpoch;
        }

        // 返回个人中心/收藏链接携带当前 Thread：profile
        // 简略入口与草稿面板读参后延续同一会话；无 Thread 时保持静态
        // href 兜底。updateUrl 是 thread 变化唯一汇聚点（selectThread 必经）。
        function syncBackLinks(threadId) {
            document.querySelectorAll('a.conversation-back, a.back-to-profile')
                .forEach((link) => {
                    const url = new URL(link.getAttribute('href'), window.location.href);
                    if (threadId) url.searchParams.set('thread', threadId);
                    else url.searchParams.delete('thread');
                    link.setAttribute('href', url.pathname + url.search + url.hash);
                });
        }

        /* 发送键的三态：发送与「取消生成」合并成同一位置
           的一个按钮，像 GPT 那样只换图标——
             send ：↑ 发送，可点（点击走表单提交）；
             waiting ：请求在途但还没有 run_id，禁用 + 转圈（此时点它只会
                       打到 /runs/null/cancel，没有可取消的东西）；
             stop ：Run 已在跑，■ 停止，可点（点击走取消，不提交表单）。
           原先是一个发送钮 + 一个独立的「取消生成」文字钮，窄屏下后者会
           被挤成两行。 */
        function setSendMode(mode) {
            // 取消中是不可被等待/停止覆盖的独立状态；只有权威终态或显式
            // 复位 state.cancelling 后才能退出。
            if (state.cancelling && mode !== 'cancelling') return;
            state.sendMode = mode;
            const stop = mode === 'stop';
            const cancelling = mode === 'cancelling';
            elements.send.disabled = mode === 'waiting' || cancelling;
            elements.send.classList.toggle('is-stop', stop);
            elements.send.classList.toggle('is-cancelling', cancelling);
            elements.send.title = cancelling ? '正在取消…' : (stop ? '停止生成' : '发送');
            elements.send.setAttribute('aria-label', elements.send.title);
            const icon = document.createElement('i');
            icon.className = (cancelling || mode === 'waiting')
                ? 'fa-solid fa-circle-notch fa-spin'
                : (stop ? 'fa-solid fa-stop' : 'fa-solid fa-arrow-up');
            icon.setAttribute('aria-hidden', 'true');
            elements.send.replaceChildren(icon);
        }

        function reportActionsBusy() {
            return !!(state.running || state.cancelling || state.pendingQuestion);
        }

        /* 生成类入口（报告卡/规划面板）在运行期间统一禁用：快照轮询或
           报告刷新可能在运行中重绘按钮，不能让它变成可重复触发状态。 */
        function syncReportEntryAvailability() {
            const busy = reportActionsBusy();
            document.querySelectorAll('[data-report-generate="1"]').forEach((button) => {
                button.disabled = busy;
                button.classList.toggle('is-busy-blocked', busy);
                button.title = busy ? '当前对话正在处理中，请稍候' : (button.dataset.idleTitle || '');
            });
        }

        function setBusy(busy) {
            /* canEdit 恒真——回复期间用户可以编辑下一条消息。
               页面 busy 只表示"当前正在提交/订阅"；服务端 Run 的在途状态
               由共享会话条目的 beginRun/markRunUnverified/endRun 管理。 */
            state.running = busy;
            setSendMode(busy ? 'waiting' : 'send');
            syncReportEntryAvailability();
        }

        function runEntry(threadId = state.activeThreadId) {
            return threadId
                ? window.C71Session.stateFor(c71.state, threadId) : null;
        }

        function beginRunFor(threadId, runId, { reclaim = false } = {}) {
            const entry = runEntry(threadId);
            if (reclaim) window.C71Session.reclaimRun(entry, runId);
            else window.C71Session.beginRun(entry, runId);
            if (state.activeThreadId === threadId) {
                state.running = true;
                state.cancelling = false;
                state.activeRunId = runId;
                // 断流后的再次核对不把「未核实」改写成「运行中」：订阅还没
                // 建立，这不是新的权威状态。连通后由流的 onOpen 转回。
                if (!reclaim) state.executionState = 'running';
                setSendMode('stop');
            }
            syncReportEntryAvailability();
            renderThreads();
        }

        function markRunUnverifiedFor(threadId, runId, stateName = 'unverified') {
            const entry = runEntry(threadId);
            if (stateName === 'waiting_for_user') {
                window.C71Session.markRunWaiting(entry, runId);
            } else {
                window.C71Session.markRunUnverified(entry, runId);
            }
            if (state.activeThreadId === threadId
                    && (!runId || entry?.activeRunId === runId)) {
                state.running = true;
                state.activeRunId = runId || entry?.activeRunId || null;
                state.executionState = stateName;
                setSendMode('stop');
            }
            syncReportEntryAvailability();
            renderThreads();
        }

        function endRunFor(threadId, runId = null) {
            const entry = runEntry(threadId);
            if (entry && (!runId || entry.activeRunId === runId)) {
                window.C71Session.endRun(entry);
            }
            // 交互作答后本地已清 activeRunId，随后 resume 的终态帧带的是同一个
            // runId：严格匹配会漏掉收尾，发送键永久停在「停止」状态。
            // 本地已无在途 Run（activeRunId 为空）时同样视为本线程收尾。
            if (state.activeThreadId === threadId
                    && (!runId || state.activeRunId === runId
                        || state.activeRunId == null)) {
                state.running = false;
                state.cancelling = false;
                state.activeRunId = null;
                state.executionState = null;
                setSendMode('send');
                elements.input.disabled = false;
            }
            syncReportEntryAvailability();
            renderThreads();
        }

        /* 订阅结束不等于 Run 结束：所有断流路径共用这一个收口。
           保留所属 Run 的守卫与停止入口，如实提示，并做一次有界权威核对
           （服务端可能已终结、已挂起等答，或确实仍在运行）。核对失败就停在
           「未核实」，不伪造终态，也不在同一链上反复重试。 */
        function acceptStreamLoss(threadId, runId, error) {
            const waiting = error?.code === 'STREAM_LOST_WAITING';
            // 断流不是取消结果：清掉“正在取消”的转圈，回到可重试的停止入口。
            if (state.activeThreadId === threadId) state.cancelling = false;
            markRunUnverifiedFor(threadId, runId,
                waiting ? 'waiting_for_user' : 'unverified');
            if (state.activeThreadId !== threadId) return;
            preserveStreamingBubble({
                content: document.querySelector('#streaming-message .streaming-text'),
                hint: document.querySelector('#streaming-message .streaming-hint'),
            });
            if (error?.code === 'STREAM_LOST') {
                setNotice('连接中断，任务状态未核实；已保留原 Run，可刷新核对。', false);
                setConnection('warn', '状态未核实');
            } else {
                setNotice(userErrorText(error, '连接中断，后台仍在运行。'), false);
                setConnection('warn', waiting ? '连接中断，等待回答' : '连接中断，后台仍在运行');
            }
            if (!state.reconciling) {
                recoverActiveRun(threadId, { force: true }).catch(() => {});
            }
        }

        function isNarrowLayout() {
            return typeof window.matchMedia === 'function'
                && window.matchMedia('(max-width: 820px)').matches;
        }

        /* 窄屏滚动容器是页面本身（body/documentElement），桌面才是
           .message-list 内部滚动。跟随、回到底部与阅读位置统一走这里，
           避免窄屏把 scrollTop 写给不滚动的元素导致三项能力同时失效。 */
        function scrollDriver() {
            if (isNarrowLayout()) {
                const root = document.scrollingElement || document.documentElement;
                return {
                    top: () => Number(window.scrollY ?? root.scrollTop ?? 0),
                    height: () => root.scrollHeight,
                    client: () => window.innerHeight || root.clientHeight || 0,
                    setTop: (top, smooth) => {
                        if (typeof window.scrollTo === 'function') {
                            window.scrollTo({ top, behavior: smooth ? 'smooth' : 'auto' });
                        } else {
                            root.scrollTop = top;
                        }
                    },
                };
            }
            const list = elements.messageList;
            return {
                top: () => (list ? list.scrollTop : 0),
                height: () => (list ? list.scrollHeight : 0),
                client: () => (list ? list.clientHeight : 0),
                setTop: (top, smooth) => {
                    if (!list) return;
                    if (typeof list.scrollTo === 'function') {
                        list.scrollTo({ top, behavior: smooth ? 'smooth' : 'auto' });
                    } else {
                        list.scrollTop = top;
                    }
                },
            };
        }

        function messageListNearBottom() {
            const driver = scrollDriver();
            return driver.height() - driver.top() - driver.client() < 96;
        }

        /* 上翻阅读时显示返回底部按钮，接近底部时自动跟随新内容。 */
        function updateScrollToBottomButton() {
            if (!elements.scrollToBottom || !elements.messageList) return;
            const driver = scrollDriver();
            const scrollable = driver.height() - driver.client() > 96;
            elements.scrollToBottom.hidden = !scrollable || messageListNearBottom();
        }

        /* 只在用户本来就贴近底部时跟随新内容；用户上翻阅读时不抢滚动。 */
        function scrollMessagesToBottom() {
            if (!messageListNearBottom()) {
                updateScrollToBottomButton();
                return;
            }
            const driver = scrollDriver();
            driver.setTop(driver.height(), false);
            updateScrollToBottomButton();
        }

        function jumpMessagesToBottom() {
            if (!elements.messageList) return;
            const driver = scrollDriver();
            driver.setTop(driver.height(), true);
            updateScrollToBottomButton();
        }

        /* 问答原貌（按需查看）：用持久化 provenance 逐题对应——
           interaction_question.questions[].id ↔ interaction_answer.question_id，
           不按答案文本猜字段。选中项直接标在原选项上（✓ + 加粗），
           自定义答案是同组的「其他：原文」；只有**无法可靠还原**的记录
           （如多选连接文本存在编码歧义）才保留"你的回答：…"原文行，
           不伪造勾选。历史只读，展开内容没有任何可点击改变答案的入口。 */
        function buildAskLookup(message, answers, fallbackAnswer) {
            const provenance = message.provenance || {};
            const questions = Array.isArray(provenance.questions)
                ? provenance.questions.filter(item => item && typeof item === 'object')
                : [];
            const options = Array.isArray(provenance.options)
                ? provenance.options.filter(value => typeof value === 'string' && value)
                : [];
            const resolve = window.C71AskReview?.resolveSelections;
            const pick = questionId => (answers instanceof Map
                ? (answers.get(String(questionId ?? '')) || '') : '');
            const items = questions.length
                ? questions.map((question, index) => ({
                    prompt: question.prompt || `第 ${index + 1} 题`,
                    options: Array.isArray(question.options)
                        ? question.options.filter(value => typeof value === 'string' && value)
                        : [],
                    multiSelect: question.multi_select === true,
                    answer: pick(question.id),
                }))
                : [{ prompt: '', options, multiSelect: provenance.multi_select === true,
                     answer: fallbackAnswer || '' }];
            if (!items.some(item => item.options.length || item.answer)) return null;
            const details = document.createElement('details');
            details.className = 'ask-lookup';
            const summary = document.createElement('summary');
            // 历史里的 Ask 以“已确认的 N 项条件”收拢展示：主气泡保留第一条
            // 提问与合并答案，逐题选项/原文按需展开，不把多题逐条铺开。
            summary.textContent = questions.length > 1
                ? `查看已确认的 ${questions.length} 项条件` : '查看当时的问题与选项';
            details.append(summary);
            items.forEach((item, index) => {
                const block = document.createElement('div');
                block.className = 'ask-lookup-item';
                if (item.prompt) {
                    const question = document.createElement('p');
                    question.className = 'ask-lookup-question';
                    question.textContent = questions.length
                        ? `${index + 1}. ${item.prompt}` : item.prompt;
                    block.append(question);
                }
                const resolved = resolve
                    ? resolve(item.options, item.multiSelect, item.answer)
                    : { kind: 'raw', selected: [], extra: item.answer || '' };
                if (item.options.length) {
                    const list = document.createElement('ul');
                    list.className = 'ask-lookup-options';
                    const picked = new Set(resolved.selected || []);
                    item.options.forEach(option => {
                        const li = document.createElement('li');
                        const isPicked = picked.has(option);
                        li.textContent = isPicked ? `✓ ${option}` : option;
                        if (isPicked) li.className = 'is-picked';
                        list.append(li);
                    });
                    if (resolved.kind === 'resolved' && resolved.extra) {
                        // 自定义答案（仅单选判定可靠）在同组位置显示原文。
                        const li = document.createElement('li');
                        li.className = 'is-picked';
                        li.textContent = `✓ 其他：${resolved.extra}`;
                        list.append(li);
                    }
                    block.append(list);
                    // 编码歧义等无法可靠还原的记录：如实保留原始回答。
                    if (resolved.kind === 'raw') {
                        const raw = document.createElement('p');
                        raw.className = 'ask-lookup-answer';
                        raw.textContent = `你的回答：${resolved.extra || item.answer}`;
                        block.append(raw);
                    }
                } else if (item.answer) {
                    // 旧记录没有存选项：保留原始回答文本。
                    const answer = document.createElement('p');
                    answer.className = 'ask-lookup-answer';
                    answer.textContent = `你的回答：${item.answer}`;
                    block.append(answer);
                }
                details.append(block);
            });
            return details;
        }

        async function copyTextToClipboard(text) {
            try {
                if (navigator.clipboard && navigator.clipboard.writeText) {
                    await navigator.clipboard.writeText(text);
                    return true;
                }
            } catch (_) { /* 回退到 execCommand */ }
            try {
                const area = document.createElement('textarea');
                area.value = text;
                area.setAttribute('readonly', '');
                area.style.position = 'fixed';
                area.style.opacity = '0';
                document.body.append(area);
                area.select();
                const ok = document.execCommand('copy');
                area.remove();
                return ok;
            } catch (_) {
                return false;
            }
        }

        function messageElement(message, { answered = false, answers = null, fallbackAnswer = '' } = {}) {
            const role = String(message.role || 'assistant').toLowerCase();
            const isUser = role === 'user';
            // 终态失败/限制通知是 system 消息：以“系统通知”形态呈现，
            // 不冒充助手正文。
            const isNotice = role === 'system';
            const wrapper = document.createElement('article');
            wrapper.className = `message ${isUser ? 'is-user' : isNotice ? 'is-notice' : 'is-assistant'}`;
            const isInteractionQuestion = !isUser && !isNotice
                && message.provenance?.kind === 'interaction_question';
            const avatar = document.createElement('span');
            avatar.className = `message-avatar is-${isUser ? 'user' : 'assistant'}`;
            avatar.setAttribute('aria-hidden', 'true');
            // 用户侧取 auth.js 发布的 --ph-user-avatar（无图时由 CSS 回退首字母），
            // 助手侧仍是占位图标——与个人中心简略对话同一套变量，头像一起换。
            if (!isUser) avatar.innerHTML = '<i class="fa-solid fa-landmark"></i>';
            const body = document.createElement('div');
            body.className = 'message-body';
            const content = document.createElement('div');
            content.className = 'message-content';
            const rawContent = message.content || '（无文本内容）';
            if (isNotice) {
                // 通知只传达结论，不参与正文排版。
                content.textContent = rawContent;
            } else if (isInteractionQuestion) {
                /* 自然问答：提问就是一条普通助手消息。回答后不重复答案，
                   原问题与选项收进“查看当时的问题与选项”按需展开。 */
                content.textContent = rawContent;
                if (answered) {
                    const lookup = buildAskLookup(message, answers, fallbackAnswer);
                    if (lookup) content.append(lookup);
                }
            } else if (!isUser && window.AssistantMarkdown) {
                // 统一渲染管线（中文修复 + 受控块组件 + marked + 白名单
                // 净化；依赖缺失时管线内部降级纯文本，不裸奔）。
                // onAction：==动作== 渲染出的高亮标记可点，转报告请求。
                window.AssistantMarkdown.paint(content, rawContent,
                    { final: true, onAction: handleActionMark });
            } else {
                content.textContent = rawContent;
            }
            const meta = document.createElement('time');
            meta.className = 'message-meta';
            meta.textContent = isUser
                ? `你 · ${formatTime(message.created_at)}`
                : isNotice ? `系统通知 · ${formatTime(message.created_at)}`
                    : `非遗助手 · ${formatTime(message.created_at)}`;
            const metaRow = document.createElement('div');
            metaRow.className = 'message-meta-row';
            metaRow.append(meta);
            if (!isNotice && rawContent) {
                const copy = document.createElement('button');
                copy.type = 'button';
                copy.className = 'message-copy';
                copy.title = '复制消息';
                copy.setAttribute('aria-label', '复制消息');
                copy.innerHTML = '<i class="fa-solid fa-copy" aria-hidden="true"></i>';
                let copying = false;
                let timer = null;
                copy.addEventListener('click', async () => {
                    if (copying) return;
                    copying = true;
                    const ok = await copyTextToClipboard(rawContent);
                    copying = false;
                    copy.classList.toggle('is-copied', ok);
                    copy.title = ok ? '已复制' : '复制失败';
                    copy.setAttribute('aria-label', copy.title);
                    copy.innerHTML = ok
                        ? '<i class="fa-solid fa-check" aria-hidden="true"></i>'
                        : '<i class="fa-solid fa-copy" aria-hidden="true"></i>';
                    if (timer) clearTimeout(timer);
                    timer = setTimeout(() => {
                        copy.classList.remove('is-copied');
                        copy.title = '复制消息';
                        copy.setAttribute('aria-label', '复制消息');
                        copy.innerHTML = '<i class="fa-solid fa-copy" aria-hidden="true"></i>';
                    }, 1500);
                });
                metaRow.append(copy);
            }
            body.append(content, metaRow);
            if (!isUser && !isNotice && message.provenance?.presentation) {
                applyPresentation(body, content, rawContent, message.provenance.presentation);
            }
            if (!isUser && isNotice && message.provenance?.presentation) {
                // 失败通知承载本轮公开过程摘要（停止原因之外，仍可回看
                // 做过的查询与耗时；内容不冒充助手正文）。
                const presentation = message.provenance.presentation;
                const process = processView();
                (Array.isArray(presentation.tools) ? presentation.tools : [])
                    .forEach(item => process.tool(item, true));
                if (typeof presentation.thinking === 'string' && presentation.thinking) {
                    const thinking = buildThinkingRow();
                    thinking.row.open = false;
                    thinking.body.textContent = presentation.thinking;
                    thinking.preview.textContent = thinkingRowPreviewText(presentation);
                    process.body.prepend(thinking.row);
                }
                process.finish(presentation.status || 'failed', presentation.elapsed_ms);
                body.append(process.root);
            }
            wrapper.append(avatar, body);
            return wrapper;
        }

        // 刷新恢复的思考行预览：净活跃时长（后端 presentation 与流式归档
        // 同口径）+ 截断提示，与终态归档行形态一致。
        function thinkingRowPreviewText(presentation) {
            const duration = window.AgentProcess
                ? window.AgentProcess.duration(presentation?.thinking_duration_ms) : '';
            const parts = [];
            if (duration && duration !== '0 秒') parts.push(duration);
            parts.push('查看思考过程');
            if (presentation?.thinking_truncated) parts.push('部分内容已省略');
            return parts.join(' · ');
        }

        // 只折叠已被真实工具边界标记的公开过程，最终回答始终留在外层。
        function processView() {
            return window.AgentProcess.create({
                paint: (node, text) => window.AssistantMarkdown
                    ? window.AssistantMarkdown.paint(node, text, {final: true}) : node.textContent = text,
                labelForTool: toolActivityLabel,
            });
        }
        function applyPresentation(body, content, text, presentation) {
            if (!window.AgentProcess) return;
            body.querySelector('.agent-process')?.remove();
            const parts = window.AgentProcess.split(text, presentation);
            const process = processView();
            parts.commentary.forEach(process.commentary);
            (Array.isArray(presentation.tools) ? presentation.tools : []).forEach(item => process.tool(item, true));
            if (typeof presentation.thinking === 'string' && presentation.thinking) {
                const thinking = buildThinkingRow();
                thinking.row.open = false;
                thinking.body.textContent = presentation.thinking;
                thinking.preview.textContent = thinkingRowPreviewText(presentation);
                process.body.prepend(thinking.row);
            }
            if (window.AssistantMarkdown) {
                window.AssistantMarkdown.paint(content, parts.answer,
                    { final: true, onAction: handleActionMark });
            } else content.textContent = parts.answer;
            process.finish(presentation.status, presentation.elapsed_ms);
            body.prepend(process.root);
        }
        // 批量卡答案在权威 Transcript 里是"每题一条 user 消息"（provenance
        // kind=interaction_answer + 同一 interaction_id）。现场提交时用合并文本
        // 画一条气泡，刷新后若按逐条重建就会分裂成多条（用户看到的"抖动后变成
        // 几个分开的"）。合并逻辑放在 shared/transcript-merge.js（Node 可测），
        // 这里只做浏览器侧的可用性兜底。
        function mergeInteractionAnswers(messages) {
            return window.C71TranscriptMerge
                ? window.C71TranscriptMerge.mergeInteractionAnswers(messages)
                : messages;
        }

        function renderTranscript(rawMessages) {
            const pendingInteractionId = state.pendingInteractionId
                ? String(state.pendingInteractionId) : null;
            const visibleMessages = pendingInteractionId
                ? (rawMessages || []).filter((message) => !(
                    message?.provenance?.kind === 'interaction_question'
                    && String(message.provenance.interaction_id || '') === pendingInteractionId))
                : (rawMessages || []);
            // 逐题答案映射取自**合并前**的原始消息（共享模块，Node 可测）：
            // 展示合并只保留首条 question_id，合并后建映射会把合并文本
            // 全挂到第一题。
            const answersByInteraction = window.C71TranscriptMerge
                ? window.C71TranscriptMerge.collectAnswersByQuestion(rawMessages)
                : new Map();
            // 已答事实以权威 Transcript 为准：刷新/重连后把已落库的
            // interaction_answer 回填内存集合，重放旧 interaction_request
            // 时不会再弹出已回答的等待卡。
            (rawMessages || []).forEach((message) => {
                const provenance = message?.provenance;
                if (provenance?.kind === 'interaction_answer'
                        && provenance.interaction_id && message.run_id) {
                    state.answeredQuestions.add(
                        `${message.run_id}:${provenance.interaction_id}`);
                }
            });
            const messages = mergeInteractionAnswers(visibleMessages);
            const existing = Array.from(elements.transcript.children).filter((node) => {
                // 等待气泡只是挂起态占位；权威 Transcript 到达后由正式问答
                // 消息替代，不能作为历史残留。
                if (node.dataset.waitingBubble === '1') {
                    node.remove();
                    return false;
                }
                // 待回答的问题由输入区 Ask 卡唯一呈现；消息流不再重复显示。
                if (pendingInteractionId
                        && node.dataset.interactionId === pendingInteractionId) {
                    node.remove();
                    return false;
                }
                return true;
            });
            const transcriptReset = state.transcriptThreadId !== state.activeThreadId;
            if (transcriptReset) {
                elements.transcript.replaceChildren();
                existing.length = 0;
                persistedOutputEnds.clear();
                state.transcriptThreadId = state.activeThreadId;
            }
            rememberTranscriptOutputEnds(messages, persistedOutputEnds);
            // 刷新后提问按自然问答呈现：提问一条普通助手消息 + 用户答案
            // 气泡，原选项按需查看。
            const queues = new Map();
            existing.forEach((node) => {
                const key = `${node.dataset.transcriptRole || ''}\u0000${node.dataset.transcriptContent || ''}`;
                if (!queues.has(key)) queues.set(key, []);
                queues.get(key).push(node);
            });
            state.hasMessages = messages.length > 0;
            if (!messages.length) {
                if (!existing.length) elements.transcript.replaceChildren();
                elements.welcome.hidden = false;
                return;
            }
            elements.welcome.hidden = true;
            const ordered = messages.map((message) => {
                const role = String(message.role || 'assistant').toLowerCase();
                const content = message.content || '（无文本内容）';
                const key = `${role}\u0000${content}`;
                const node = queues.get(key)?.shift() || (() => {
                    const byInteraction = message.role === 'assistant'
                        ? answersByInteraction.get(
                            String(message.provenance?.interaction_id || '')) : null;
                    const answered = message.role === 'assistant'
                        && message.provenance?.kind === 'interaction_question'
                        && Boolean(byInteraction && byInteraction.size);
                    const fallbackAnswer = byInteraction
                        ? ([...byInteraction.values()][0] || '') : '';
                    return messageElement(message, {
                        answered,
                        answers: byInteraction,
                        fallbackAnswer,
                    });
                })();
                node.dataset.transcriptRole = role;
                node.dataset.transcriptContent = content;
                const isQuestion = message.provenance?.kind === 'interaction_question';
                node.dataset.interactionId = isQuestion
                    ? String(message.provenance.interaction_id || '') : '';
                node.classList.toggle('is-question', isQuestion);
                node.classList.remove('is-pending', 'is-streaming');
                node.removeAttribute('id');
                // Transcript 回读复用流式节点时，必须清掉所有进行中 UI；
                // 否则 Run 已结束后仍残留“正在回复…”/工具活动行。
                const process = node.querySelector('.agent-process');
                if (process?.querySelector('.process-summary.streaming-hint')) {
                    process.open = false;
                    process.classList.remove('is-running');
                    process.classList.add('is-settled');
                    const summary = process.querySelector('.process-summary');
                    summary.classList.remove('streaming-hint');
                    summary.textContent = '处理过程';
                }
                node.querySelectorAll('.streaming-hint, .activity-row').forEach(
                    element => element.remove());
                if (message.provenance?.presentation && String(message.role || '').toLowerCase() !== 'system') {
                    const body = node.querySelector('.message-body');
                    applyPresentation(body, body.querySelector('.message-content'), content, message.provenance.presentation);
                }
                return node;
            });
            existing.filter(node => !ordered.includes(node) && node.isConnected)
                .forEach(node => {
                    // 现场交互答案气泡在权威 Transcript 里没有对应行（批量卡是
                    // 逐题多行）——直接丢弃，不能追加到末尾制造错序。
                    if (node.dataset.liveOnly === '1') {
                        node.remove();
                        return;
                    }
                    ordered.push(node);
                });
            ordered.forEach((node, index) => {
                const current = elements.transcript.children[index] || null;
                if (current !== node) elements.transcript.insertBefore(node, current);
            });
            Array.from(elements.transcript.children).slice(ordered.length).forEach(node => node.remove());
            if (transcriptReset) {
                const savedScroll = readScrollPosition(state.activeThreadId);
                const driver = scrollDriver();
                if (savedScroll && !savedScroll.atBottom) {
                    const maxTop = Math.max(0, driver.height() - driver.client());
                    driver.setTop(Math.min(savedScroll.top, maxTop), false);
                } else {
                    driver.setTop(driver.height(), false);
                }
            }
            updateScrollToBottomButton();
        }

        let threadAction = null;
        let renamingThreadId = null;

        function threadPreference(key) {
            try { return window.localStorage.getItem(key); }
            catch (_) { return null; }
        }

        function closeThreadActions() {
            if (elements.threadActions.matches(':popover-open')) elements.threadActions.hidePopover();
            threadAction?.trigger.setAttribute('aria-expanded', 'false');
            threadAction = null;
        }

        function showThreadActions(thread, trigger) {
            const wasOpen = threadAction?.trigger === trigger && elements.threadActions.matches(':popover-open');
            closeThreadActions();
            if (wasOpen) return;
            threadAction = { ...thread, trigger };
            elements.pinAction.textContent = thread.pinned ? '取消置顶' : '置顶';
            elements.threadActions.showPopover({ source: trigger });
            trigger.setAttribute('aria-expanded', 'true');
            const anchor = trigger.getBoundingClientRect();
            const { offsetWidth: width, offsetHeight: height } = elements.threadActions;
            elements.threadActions.style.left = Math.max(8, Math.min(anchor.right - width, window.innerWidth - width - 8)) + 'px';
            elements.threadActions.style.top = Math.max(8, anchor.bottom + height + 12 <= window.innerHeight
                ? anchor.bottom + 4 : anchor.top - height - 4) + 'px';
            elements.renameAction.focus({ preventScroll: true });
        }

        function focusThreadControl(threadId, control = 'thread-actions-trigger') {
            const row = Array.from(elements.threadList.querySelectorAll('.thread-row'))
                .find((item) => item.dataset.threadId === threadId);
            row?.querySelector('.' + control)?.focus({ preventScroll: true });
        }

        elements.threadActions.addEventListener('toggle', () => {
            if (!elements.threadActions.matches(':popover-open')) closeThreadActions();
        });
        elements.threadList.addEventListener('scroll', closeThreadActions, { passive: true });
        window.addEventListener('resize', closeThreadActions);
        elements.renameAction.addEventListener('click', () => {
            if (!threadAction) return;
            const { id, title } = threadAction;
            closeThreadActions();
            renamingThreadId = id;
            elements.renameForm.reset();
            elements.renameError.hidden = true;
            elements.renameInput.value = title;
            elements.renameDialog.showModal();
            elements.renameInput.select();
        });
        elements.renameCancel.addEventListener('click', () => elements.renameDialog.close());
        elements.renameDialog.addEventListener('close', () => {
            focusThreadControl(renamingThreadId);
            renamingThreadId = null;
        });
        elements.renameForm.addEventListener('submit', (event) => {
            event.preventDefault();
            const title = elements.renameInput.value.trim();
            const targetId = renamingThreadId;
            let error = '';
            if (!title || title.length > elements.renameInput.maxLength) {
                error = '请输入 1–' + elements.renameInput.maxLength + ' 个字符的标题。';
            } else {
                try { window.localStorage.setItem('thread-title-' + targetId, title); }
                catch (_) { error = '当前浏览器无法保存标题，请检查存储设置后再试。'; }
            }
            if (error) {
                elements.renameError.textContent = error;
                elements.renameError.hidden = false;
                elements.renameInput.focus();
                return;
            }
            elements.renameDialog.close();
            renderThreads();
            if (targetId === state.activeThreadId) syncConversationTitle();
            // 手动命名持久化到服务端（title_source=user）：自动标题不再覆盖，跨入口/设备一致。
            // 请求失败时保留本地标题作为降级，不打断当前操作。
            canonicalRequest(`/threads/${encodeURIComponent(targetId)}`, {
                method: 'PATCH',
                body: JSON.stringify({ title }),
            }).then(async (response) => {
                let savedTitle = title;
                try {
                    const payload = await response.json();
                    if (payload && typeof payload.title === 'string' && payload.title.trim()) {
                        savedTitle = payload.title;
                    }
                } catch (_) { /* 响应体不可读时沿用已校验标题 */ }
                try { window.localStorage.removeItem('thread-title-' + targetId); } catch (_) {}
                const thread = state.threads.find(item => item.thread_id === targetId);
                if (thread) thread.title = savedTitle;
                renderThreads();
                if (targetId === state.activeThreadId) syncConversationTitle();
            }).catch(() => {
                // 本地标题已生效；服务端不可达时保留本地命名，但明确告知尚未同步。
                setNotice('标题已在本机更新，但暂未同步到服务器；当前浏览器会保留本地显示。', false);
            });
        });
        elements.pinAction.addEventListener('click', () => {
            if (!threadAction) return;
            const { id, pinned } = threadAction;
            closeThreadActions();
            try {
                const key = 'thread-pinned-' + id;
                if (pinned) window.localStorage.removeItem(key);
                else window.localStorage.setItem(key, '1');
            } catch (_) {
                setNotice('当前浏览器无法保存置顶设置。', true);
                focusThreadControl(id);
                return;
            }
            renderThreads();
            focusThreadControl(id);
        });

        function renderThreads() {
            syncConversationTitle();
            const activeControl = document.activeElement;
            const focusedRow = elements.threadList.contains(activeControl)
                ? activeControl.closest('.thread-row') : null;
            const menuThreadId = threadAction?.id;
            const { scrollTop, scrollLeft } = elements.threadList;
            closeThreadActions();
            const list = document.createDocumentFragment();
            if (!state.threads.length) {
                const empty = document.createElement('p');
                empty.className = 'thread-empty';
                empty.textContent = '还没有历史对话。可以从右侧开始提问。';
                elements.threadList.replaceChildren(empty);
                syncThreadLoadMore();
                return;
            }
            const pinnedRows = [];
            const recentRows = [];
            state.threads.forEach((thread) => {
                const id = thread.thread_id;
                const pinned = threadPreference('thread-pinned-' + id) === '1';
                const label = window.C71Session.threadTitle(thread, threadPreference('thread-title-' + id));
                const row = document.createElement('div');
                row.className = 'thread-row';
                row.dataset.threadId = id;
                const button = document.createElement('button');
                button.type = 'button';
                button.className = 'thread-item';
                button.dataset.threadId = id;
                if (id === state.activeThreadId) button.setAttribute('aria-current', 'true');
                const title = document.createElement('span');
                title.className = 'thread-item-title';
                title.textContent = label;
                title.title = label;
                button.append(title);
                const statusView = window.C71Session.entryStatusView(runEntry(id));
                if (statusView) {
                    const badge = document.createElement('span');
                    badge.className = 'thread-item-status is-' + statusView.kind;
                    badge.title = statusView.label;
                    badge.setAttribute('aria-label', statusView.label);
                    const text = document.createElement('span');
                    text.className = statusView.kind === 'running' ? 'sr-only' : '';
                    text.textContent = statusView.label;
                    badge.append(text);
                    button.append(badge);
                } else if (thread.updated_at) {
                    const time = document.createElement('time');
                    time.className = 'thread-item-time';
                    time.dateTime = thread.updated_at;
                    time.textContent = formatTime(thread.updated_at);
                    button.append(time);
                }
                button.addEventListener('click', () => selectThread(id));
                const trigger = document.createElement('button');
                trigger.type = 'button';
                trigger.className = 'thread-actions-trigger';
                trigger.setAttribute('aria-label', label + '的更多操作');
                trigger.setAttribute('aria-controls', elements.threadActions.id);
                trigger.setAttribute('aria-expanded', 'false');
                trigger.addEventListener('click', () => showThreadActions({ id, title: label, pinned }, trigger));
                row.append(button, trigger);
                (pinned ? pinnedRows : recentRows).push(row);
            });
            if (pinnedRows.length) {
                [['置顶', pinnedRows], ['最近', recentRows]].forEach(([name, rows]) => {
                    if (!rows.length) return;
                    const heading = document.createElement('p');
                    heading.className = 'thread-section-label';
                    heading.textContent = name;
                    list.append(heading, ...rows);
                });
            } else {
                list.append(...recentRows);
            }
            elements.threadList.replaceChildren(list);
            elements.threadList.scrollTop = scrollTop;
            elements.threadList.scrollLeft = scrollLeft;
            if (menuThreadId) focusThreadControl(menuThreadId);
            else if (focusedRow) focusThreadControl(focusedRow.dataset.threadId,
                activeControl.classList.contains('thread-item') ? 'thread-item' : 'thread-actions-trigger');
            syncThreadLoadMore();
        }

        function syncThreadLoadMore() {
            const button = elements.loadMoreThreads;
            if (!button) return;
            button.hidden = !state.threadsNextCursor;
            button.disabled = state.threadsLoading;
            button.textContent = state.threadsLoading ? '正在加载…' : '加载更多历史对话';
        }

        async function loadThreads({ append = false } = {}) {
            if (append && (!state.threadsNextCursor || state.threadsLoading)) return;
            if (append) {
                state.threadsLoading = true;
                syncThreadLoadMore();
            } else {
                setConnection('checking', '正在加载历史');
            }
            try {
                const query = new URLSearchParams({ limit: '50' });
                if (append) query.set('cursor', state.threadsNextCursor);
                const response = await canonicalRequest('/threads?' + query.toString());
                const payload = await response.json();
                const incoming = Array.isArray(payload.threads) ? payload.threads : [];
                if (append) {
                    const seen = new Set(state.threads.map(item => item.thread_id));
                    state.threads = state.threads.concat(
                        incoming.filter(item => !seen.has(item.thread_id)));
                } else {
                    state.threads = incoming;
                }
                state.threadsNextCursor = payload.next_cursor || null;
                renderThreads();
                if (!append) setConnection('ready', '已连接');
            } catch (error) {
                if (append) {
                    setNotice(userErrorText(error, '加载更多历史对话失败，请稍后重试。'), true);
                } else {
                    throw error;
                }
            } finally {
                if (append) {
                    state.threadsLoading = false;
                    syncThreadLoadMore();
                }
            }
        }

        function syncConversationTitle() {
            const thread = state.threads.find(item => item.thread_id === state.activeThreadId);
            const title = state.activeThreadId
                ? window.C71Session.threadTitle(thread, threadPreference('thread-title-' + state.activeThreadId))
                : '新对话';
            elements.title.textContent = title;
            elements.title.title = title;
            document.title = title + ' · 非遗工作台';
            if (state.reportPanelView === 'snapshot' && elements.reportPanel && !elements.reportPanel.hidden) {
                window.HeritagePlanningDraft?.bindSnapshot?.(elements.reportPanelSnapshot);
            }
        }

        async function refreshBackgroundRuns() {
            if (document.visibilityState === 'hidden') return;
            await Promise.all(Object.entries(c71.state.threads).map(async ([threadId, entry]) => {
                if (threadId === state.activeThreadId || !entry.running || !entry.activeRunId || entry.statusCheckPending) return;
                const runId = entry.activeRunId;
                entry.statusCheckPending = true;
                try {
                    const snapshot = await (await canonicalRequest(`/runs/${encodeURIComponent(runId)}`)).json();
                    if (threadId === state.activeThreadId || entry.activeRunId !== runId) return;
                    if (isTerminal(snapshot.status)) window.C71Session.endRun(entry);
                    else if (snapshot.status === 'waiting_for_user') window.C71Session.markRunWaiting(entry, runId);
                    renderThreads();
                } catch (_) { /* 未取得权威状态时保留原标记。 */ }
                finally { entry.statusCheckPending = false; }
            }));
        }
        const backgroundRunTimer = window.setInterval(refreshBackgroundRuns, 5000);
        window.addEventListener('pagehide', () => window.clearInterval(backgroundRunTimer));

        async function loadTranscript(threadId) {
            let after = 0;
            const all = [];
            do {
                const response = await canonicalRequest(`/threads/${encodeURIComponent(threadId)}/transcript?after=${after}&limit=200`);
                const payload = await response.json();
                all.push(...(Array.isArray(payload.messages) ? payload.messages : []));
                after = payload.next_after;
            } while (after !== null && after !== undefined);
            // 旧 Thread 的 transcript 可能在切换后才返回；不得把旧正文
            // 渲染到新 Thread 的 DOM（Thread/URL 错位的直接来源）。
            if (state.activeThreadId !== threadId) return;
            renderTranscript(all);
        }

        async function selectThread(threadId, { force = false } = {}) {
            // 切换只释放本页订阅；服务端 Run 与原会话的执行条目继续存在。
            if (!threadId) return;
            const previousEntry = runEntry();
            if (!force && !window.C71Session.canSwitch(previousEntry)) return;
            const epoch = claimThread(threadId);
            if (elements.reportCard) elements.reportCard.hidden = true;
            // 只重置页面状态；不结束上一个 Thread 的共享 Run 条目。
            state.running = false;
            state.activeRunId = null;
            state.executionState = null;
            setSendMode('send');
            renderThreads();
            setNotice('');
            // 交互卡跟随 Thread：挂起 Run 的卡只属于它的会话，切走即清
            //（切回时 recoverActiveRun 按 runs/active 重建）。
            dismissInteractionCard();
            // 交互卡提交会把输入框置 disabled；切 Thread 必须释放，否则
            // 旧卡会把新会话的输入框一直锁住。
            elements.input.disabled = false;
            // 规划草稿面板跟随当前 Thread：同 thread 恢复同一草稿。
            // 等它落定再继续：草稿状态/问答卡与 Transcript 同批次
            // 呈现，且后续「开始规划」建草稿不会撞上在途加载。
            await window.HeritagePlanningDraft?.sync(threadId);
            if (epoch !== selectionEpoch || state.activeThreadId !== threadId) return;
            if (state.reportPanelView === 'snapshot'
                    && elements.reportPanel && !elements.reportPanel.hidden
                    && window.HeritagePlanningDraft?.hasDraft
                    && !window.HeritagePlanningDraft.hasDraft()) {
                closeReportPanel({ restoreFocus: false });
            }
            try {
                await loadTranscript(threadId);
            } catch (error) {
                if (epoch !== selectionEpoch || state.activeThreadId !== threadId) return;
                renderTranscript([]);
                showCanonicalError(error);
                return;
            }
            if (epoch !== selectionEpoch || state.activeThreadId !== threadId) return;
            refreshReportCard(threadId);
            if (epoch !== selectionEpoch || state.activeThreadId !== threadId) return;
            await recoverActiveRun(threadId);
        }

        /* 报告卡——读取最新保存操作，查看/更新/下载各有稳定入口；
           查看不触发生成，更新走 typed action，刷新/重进按服务端恢复。
           并发刷新只有「最新发起且 Thread 未变」的一次允许写回：epoch
           在发起时推进（claimThread 切换会话时也会推进），写回前双重复
           核；失败的刷新只丢弃自己，不回退到更旧的在途结果。上一
           Thread 的 reportOperation 在 claimThread 清理，切回会话不会
           先渲染出别的会话的旧卡。 */
        async function refreshReportCard(threadId = state.activeThreadId) {
            if (!threadId || state.activeThreadId !== threadId || !elements.reportCard) return;
            const refreshEpoch = ++state.reportRefreshEpoch;
            let latest;
            try {
                const response = await canonicalRequest(
                    `/threads/${encodeURIComponent(threadId)}/report-operations/latest`);
                latest = await response.json();
            } catch (_) { return; } // Only a successful read can replace the last report state.
            if (refreshEpoch !== state.reportRefreshEpoch
                    || state.activeThreadId !== threadId) return;
            state.reportOperation = latest;
            state.reportOperationThreadId = threadId;
            renderCurrentReportCard(threadId);
        }

        function renderCurrentReportCard(threadId = state.activeThreadId) {
            if (!threadId || threadId !== state.activeThreadId) return;
            // 工作稿只由规划模块加载、投影；报告卡不再维护第二份快照。
            const view = window.HeritagePlanningDraft?.workingView(threadId);
            const hasItems = (view?.days || []).some(day => (day.items || []).length);
            if (hasItems && reportPanelAutoOpenAllowed()
                    && !state.snapshotAutoOpenedFor.has(threadId)) {
                state.snapshotAutoOpenedFor.add(threadId);
                setReportPanelOpen(true);
                showSnapshot();
            }
            renderReportCard(state.reportOperationThreadId === threadId ? state.reportOperation : null, {
                delivery: view?.delivery,
                workingRevisionId: view?.working_revision_id,
                reportAction: window.C71Session.reportActionFor(view),
                missingDays: view?.missing_day_indices || [],
                requestedDays: view?.requested_days || [],
                plannedDays: view?.planned_day_indices || [],
                findings: view?.findings || [],
            });
        }

        function renderReportCard(latest, options = {}) {
            const box = elements.reportCard;
            if (!box) return;
            const model = window.C71Session.reportCardModel(latest, options.workingRevisionId);
            const delivery = options.delivery || null;
            const reportAction = options.reportAction;
            const canGenerate = !!reportAction;
            // 更新/重出攻略继承当前已保存报告的呈现风格；动作未显式
            // 指定风格时不把已选的杂志风退回默认专业手册。
            const requestReport = (text, button) => {
                if (reportActionsBusy()) return;
                // 同步锁住按钮：requestReport 的微任务尚未进入运行态时，
                // 连续点击不得排队触发第二次报告生成/更新。
                if (button) {
                    button.disabled = true;
                    button.classList.add('is-busy-blocked');
                }
                Promise.resolve(sendMessage(text, {
                    reportAction: reportAction && model?.style && !reportAction.style
                        ? { ...reportAction, style: model.style }
                        : reportAction,
                })).catch(error => {
                    setNotice(userErrorText(error, '请求未能完成，请稍后重试。'), true);
                }).finally(() => syncReportEntryAvailability());
            };
            box.replaceChildren();
            // 后端是唯一判定：没有「可生成」资格时不出现生成入口；但若有
            // 明确的阻塞原因（如需求已更新、工作稿需重校验），要显示原因，
            // 否则用户看不到卡片、也不知道为什么不能生成。
            if (!model && !canGenerate) {
                const blockers = delivery?.blockers || [];
                // 尚无工作稿/报告时，不把“还没有当前行程”的占位阻塞
                // 当作错误卡提前占在消息流里；其它可操作阻塞仍如实显示。
                const onlyMissingRevision = blockers.length
                    && blockers.every(item => item && item.code === 'working_revision_missing');
                if (!blockers.length
                        || (onlyMissingRevision && !options.workingRevisionId && !latest)) {
                    box.hidden = true;
                    return;
                }
                box.hidden = false;
                box.replaceChildren();
                const blocked = document.createElement('p');
                blocked.className = 'c71-report-blocker';
                // next_step 是给模型的内部执行指引，不渲染给用户；只有 blocker
                // 没有 message 时才用它兜底，避免把内部指令泄露到页面。
                blocked.textContent = blockers[0].message || blockers[0].next_step || '';
                box.append(blocked);
                return;
            }
            box.hidden = false;
            box.dataset.state = model?.saved ? 'saved' : latest?.status === 'open' ? 'generating' : 'ready';
            const headline = document.createElement('p');
            headline.className = 'c71-report-headline';
            const heading = document.createElement('div');
            heading.className = 'c71-report-heading';
            const mark = document.createElement('span');
            mark.className = 'c71-report-mark';
            mark.setAttribute('aria-hidden', 'true');
            mark.textContent = '文';
            heading.append(mark, headline);
            box.append(heading);
            const actions = document.createElement('div');
            actions.className = 'c71-report-actions';
            if (!model) {
                // 有工作稿、尚无报告：按服务端 report_readiness 区分完整/预览/待确认。
                // 文案与按钮语义在 C71Session.draftReportCard 中统一并单测。
                const card = window.C71Session.draftReportCard(options);
                headline.textContent = card.headline;
                const notes = [];
                (delivery?.advisories || []).forEach(item => {
                    const text = item.label || item.message || item.code || '';
                    if (text && !notes.includes(text)) notes.push(text);
                });
                if (notes.length) {
                    const advisory = document.createElement('p');
                    advisory.className = 'c71-report-advisory';
                    advisory.textContent = '报告会如实标注：' + notes.slice(0, 3).join('、') + '。';
                    box.append(advisory);
                }
                if (card.note) {
                    const note = document.createElement('p');
                    note.className = 'c71-report-action-note';
                    note.textContent = card.note;
                    box.append(note);
                }
                const generate = document.createElement('button');
                generate.type = 'button';
                generate.className = 'ph-plan-button' + (card.secondary ? ' is-secondary' : '');
                generate.textContent = card.buttonText;
                generate.dataset.reportGenerate = '1';
                generate.dataset.idleTitle = generate.title || '';
                generate.disabled = reportActionsBusy();
                generate.addEventListener('click', () => {
                    // 对话里呈现的是用户自己的动作；机器任务说明走结构化
                    // report_action，不再代发一段内部流程描述。
                    requestReport(card.prompt, generate);
                });
                actions.append(generate);
                box.append(actions);
                return;
            }
            headline.textContent = model.saved
                ? '非遗旅行攻略' + (model.reportVersion ? ` · 第 ${model.reportVersion} 版` : '')
                : model.headline;
            if (model.outdated) {
                const outdated = document.createElement('p');
                outdated.className = 'c71-report-advisory';
                outdated.textContent = '行程或出行条件在报告后有更新；这份攻略保留的是之前的安排。';
                box.append(outdated);
            }
            if (!canGenerate && delivery?.blockers?.length) {
                const blocker = delivery.blockers[0];
                const note = document.createElement('p');
                note.className = 'c71-report-blocker';
                // 同上：只显示用户向 message，next_step 仅供模型执行。
                note.textContent = blocker.message || blocker.next_step || '';
                box.append(note);
            }
            if (model.assessmentText) {
                const sub = document.createElement('p');
                sub.className = 'c71-report-assessment';
                sub.textContent = model.assessmentText;
                box.append(sub);
            }
            // 已保存只证明持久化；审阅缺口/未核实必须与成功文案同时可见。
            if (model.reviewText) {
                const review = document.createElement('p');
                review.className = 'c71-report-review';
                review.textContent = model.reviewText;
                box.append(review);
            }
            if (model.contentUrl) {
                // 查看入口对"最新成功报告"开放（saved 或更新失败后的旧版）。
                const view = document.createElement('button');
                view.type = 'button';
                view.className = 'ph-plan-button c71-report-view';
                view.textContent = model.saved ? '查看攻略' : '查看上一份攻略';
                view.addEventListener('click', () => {
                    if (!window.WorkbenchReportPanel?.open(model.contentUrl, '攻略')) {
                        window.open(model.contentUrl, '_blank', 'noopener');
                    }
                });
                const download = document.createElement('a');
                download.className = 'ph-plan-button is-secondary c71-report-download';
                download.href = model.downloadUrl;
                download.textContent = '下载 HTML';
                download.title = '下载已保存的 HTML 攻略，可离线打开。';
                download.setAttribute('download', '');
                window.HeritageReportDownload?.bindLink(download);
                actions.append(view, download);
            }
            if (canGenerate && latest.status !== 'open') {
                const update = document.createElement('button');
                update.type = 'button';
                update.className = 'ph-plan-button is-ghost c71-report-regenerate';
                update.textContent = model.saved
                    ? (model.outdated ? '更新攻略' : '生成新版本') : '重新生成攻略';
                update.title = model.outdated
                    ? '行程或出行条件有更新，按当前行程生成并保存新一版攻略，原版本保留。'
                    : '根据当前行程重新生成并保存一版攻略，已保存的版本会保留。';
                update.dataset.reportGenerate = '1';
                update.dataset.idleTitle = update.title;
                update.disabled = reportActionsBusy();
                update.addEventListener('click', () => {
                    requestReport(model.saved ? '根据最新行程更新攻略' : '帮我生成攻略', update);
                });
                actions.append(update);
            }
            box.append(actions);
            syncReportEntryAvailability();
            if (canGenerate && model.saved) {
                const hint = document.createElement('p');
                hint.className = 'c71-report-action-note';
                hint.textContent = '生成新版本会按当前行程重新制作，原版本保留。';
                box.append(hint);
            }
        }

        // ── 快捷动作（==动作== → <mark class="hl">）──────────────
        // 渲染管线（assistant-markdown.js）把高亮标记的点击回调交给
        // paint/schedulePaint 的 opts.onAction，宿主只负责按动作文本分发。
        // 两个纯函数供单测直接抽取：只有明确指向攻略/报告生成的文本才转
        // 报告请求，其余动作保持纯文本，不代发消息。
        function highlightReportPrompt(text) {
            const value = String(text ?? '').trim();
            if (!value || value.length > 60) return null;
            if (!/(攻略|报告)/.test(value)) return null;
            if (/更新|重新生成|新版本/.test(value)) return '根据最新行程更新攻略';
            if (/生成|制作|做/.test(value)) return '帮我生成攻略';
            return null;
        }

        /* 动作风格：动作文本点名「杂志」/「专业手册」时在 typed
           report_action 上带 style 字段，服务端按模板渲染报告；未知/
           缺失由服务端兜底（默认专业手册）。 */
        function highlightReportStyle(text) {
            const value = String(text ?? '');
            if (value.includes('杂志')) return 'travel-magazine';
            if (value.includes('专业') || value.includes('手册')) return 'professional-handbook';
            return null;
        }

        function handleActionMark(actionText) {
            const prompt = highlightReportPrompt(actionText);
            if (!prompt) return;                 // 非报告动作：保持纯文本
            const threadId = state.activeThreadId;
            if (!threadId) return;
            // typed report_action 由服务端校验（期望版本/工作稿一致），
            // 没有可生成资格时不代发，标记保持纯文本。
            const reportAction = window.C71Session?.reportActionFor(
                window.HeritagePlanningDraft?.workingView(threadId));
            if (!reportAction) return;
            const style = highlightReportStyle(actionText);
            if (style) reportAction.style = style;
            // 走 onReportRequest 注册的既有报告请求入口（含运行中/会话
            // 切换守卫）；守卫拒绝时如实提示，不静默吞掉点击。
            window.HeritagePlanningDraft?.requestReport?.({ threadId, text: prompt, reportAction })
                ?.catch((error) => setNotice(userErrorText(error, '请求未能完成，请稍后重试。'), true));
        }

        async function createThread() {
            // 在途去重：按钮点击与"立即发送"并发时只建一个 Thread——
            // 否则一次误操作产生两个空会话。
            // 连续点击新建：已在无消息的新会话里时不重复创建。
            if (state.activeThreadId && !document.querySelector('#transcript .message')
                && !window.C71Session.stateFor(c71.state, state.activeThreadId).running)
                return state.activeThreadId;
            if (state.creatingThreadPromise) return state.creatingThreadPromise;
            state.creatingThreadPromise = (async () => {
                try {
                    const response = await canonicalRequest('/threads', { method: 'POST', body: JSON.stringify({ display_metadata: {} }) });
                    const thread = await response.json();
                    state.threads.unshift(thread);
                    // 选择归属统一交给 selectThread/claimThread，同时释放旧订阅。
                    // 建线程属于当前动作，force 跳过普通切换守卫。
                    await selectThread(thread.thread_id, { force: true });
                    await loadThreads();
                    return thread.thread_id;
                } finally {
                    state.creatingThreadPromise = null;
                }
            })();
            return state.creatingThreadPromise;
        }

        // ── 受控流式：EventSource 订阅 Run 事件流 ─────────────────────
        // 服务端 SSE 帧为标准 id/event/data 三段式（Agent/api_v1/sse.py），
        // EventSource 原生获得断线自动重连 + 自动携带 Last-Event-ID；前端再按
        // lastEventId 去重防 replay 重叠。终态正文一律以 Transcript 回读校准，
        // 事件流只是过程投影。

        // 固定文案词表：按错误码映射，不透传内部细节。
        function errorCopy(code) {
            // 两页共用的唯一文案源（shared/notice-copy.js）：失败说明讲
            // "停了/什么还在/下一步"，不出现执行轮次、预算、内部对象名。
            return window.C71NoticeCopy
                ? window.C71NoticeCopy.statusCopy(code)
                : '对话暂时无法继续，请稍后重试。';
        }

        /* Run 真正在跑（拿到 run_id）时才把发送键切成「停止」；此前一律
           保持 waiting——没有 run_id 的取消请求只会打到 /runs/null/cancel。 */
        function setStopAction(active) {
            if (active) {
                setSendMode('stop');
            } else if (state.sendMode === 'stop') {
                setSendMode(state.running ? 'waiting' : 'send');
            }
        }

        async function applyAuthoritativeStatus(threadId, runId, status) {
            const kind = window.C71SseStream?.terminalOutcome(status)
                ?? (status === 'completed' ? 'completed'
                    : status === 'failed' ? 'failed'
                    : status === 'cancelled' ? 'cancelled'
                    : status === 'waiting_for_user' ? 'waiting'
                    : status === 'running' || status === 'queued' ? 'running'
                    : 'unknown');
            if (kind === 'completed' || kind === 'failed' || kind === 'cancelled') {
                if (state.activeThreadId === threadId) state.cancelling = false;
                endRunFor(threadId, runId);
                if (state.activeThreadId !== threadId) return kind;
                setStopAction(false);
                dismissInteractionCard();
                setBusy(false);
                elements.input.disabled = false;
                try { await loadTranscript(threadId); markConnectedFor(threadId); } catch (_) { /* 保留位置 */ }
                if (kind === 'completed') {
                    setNotice('');
                } else if (kind === 'cancelled') {
                    setNotice(errorCopy('RUN_CANCELLED'), false);
                } else {
                    setNotice(errorCopy('RUN_FAILED'), true);
                }
                refreshReportCard();
                elements.input.focus();
                return kind;
            }
            if (kind === 'waiting') {
                markRunUnverifiedFor(threadId, runId, 'waiting_for_user');
                if (state.activeThreadId === threadId) {
                    setStopAction(true);
                    recoverActiveRun(threadId, { force: true }).catch(() => {});
                }
                return kind;
            }
            // running/queued/unknown: keep the original Run guard and stop
            // entry; never present the transport result as a terminal state.
            markRunUnverifiedFor(threadId, runId, 'unverified');
            if (state.activeThreadId === threadId) {
                setStopAction(true);
                elements.input.focus();
            }
            return kind;
        }

        async function cancelActiveRun() {
            const threadId = state.activeThreadId;
            const runId = state.activeRunId;
            if (!runId || state.cancelling) return;
            state.cancelling = true;
            window.C71Session.markRunCancelling?.(runEntry(threadId), runId);
            if (state.activeThreadId === threadId) {
                setNotice('正在停止当前处理…', false);
                setSendMode('cancelling');
                renderThreads();
            }
            try {
                const response = await canonicalRequest(`/runs/${encodeURIComponent(runId)}/cancel`, {
                    method: 'POST', body: JSON.stringify({}),
                });
                const snapshot = await response.json();
                // 取消响应与终态事件来自同一 Run owner。等待作答时订阅可能
                // 已结束，响应中的终态同样应释放提问卡与发送守卫。
                if (['completed', 'failed', 'cancelled'].includes(snapshot.status)) {
                    if (state.activeThreadId === threadId) state.cancelling = false;
                    await applyAuthoritativeStatus(threadId, runId, snapshot.status);
                    return;
                }
                // 取消收敛是异步的：终态帧到达后由流程统一恢复。若当前
                // 没有可送达终态帧的订阅（断流未核实 / 等待态恢复路径），
                // 必须有界核对，不能停在「正在取消」。
                const needsReconcile = state.executionState === 'unverified'
                    || state.executionState === 'waiting_for_user';
                if (needsReconcile) {
                    if (state.activeThreadId === threadId) state.cancelling = false;
                    const status = await fetchRunStatus(runId);
                    const kind = await applyAuthoritativeStatus(threadId, runId, status);
                    if (kind === 'running' || kind === 'waiting' || kind === 'unknown') {
                        if (state.activeThreadId === threadId) {
                            setSendMode('stop');
                            setNotice(kind === 'unknown'
                                ? '取消请求已发送，任务状态未核实；可刷新查看。'
                                : '取消请求已发送，后台仍在处理；可刷新核对。', false);
                        }
                    }
                }
            } catch (error) {
                // 响应丢失不等于取消失败：先读服务端权威状态，再决定
                // 恢复停止入口还是释放。
                if (state.activeThreadId === threadId) state.cancelling = false;
                const status = await fetchRunStatus(runId);
                const kind = await applyAuthoritativeStatus(threadId, runId, status);
                if (kind === 'running' || kind === 'waiting' || kind === 'unknown') {
                    if (state.activeThreadId === threadId) {
                        setSendMode('stop');
                        setNotice(kind === 'unknown'
                            ? '取消请求未确认，状态未核实；可刷新查看。'
                            : '取消请求未确认，后台仍在运行；可再次尝试或刷新核对。', false);
                    }
                }
            }
        }

        /* 用户消息的乐观回声：服务端要等 Run 建立才落这条
           消息，而 Run 一建立就开始推助手增量——不先把它插进对话流的话，
           屏幕上会先冒出助手气泡，用户消息得等整轮跑完的收尾 loadTranscript
           才补上（实测顺序是反的）。
           这只是把用户刚敲的原文显示出来，不伪造任何服务端事实：跑完的
           loadTranscript 用 Transcript 真相整体替换它；POST 失败时同样被
           替换掉——服务端没落这条消息，界面就不会留它。 */
        // liveOnly=true：交互卡作答的**现场**气泡。批量卡的现场气泡是一行
        // 合并文本（「西安市、3、自驾、一个人」），而权威 Transcript 是逐题
        // 一行——两者 key 不匹配，renderTranscript 会把现场节点当"多余节点"
        // 追加到末尾，对话顺序错乱。权威 Transcript 渲染
        // 时这类节点必须丢弃，由逐题行在原位重建。
        function appendPendingUserMessage(text, { liveOnly = false } = {}) {
            const node = messageElement({
                role: 'user',
                content: text,
                created_at: new Date().toISOString(),
            });
            node.classList.add('is-pending');
            node.dataset.transcriptRole = 'user';
            node.dataset.transcriptContent = text;
            if (liveOnly) node.dataset.liveOnly = '1';
            elements.transcript.append(node);
            elements.welcome.hidden = true;
            // 用户主动发出的消息必须进入视野，不因上翻阅读被留在视口外。
            elements.messageList.scrollTop = elements.messageList.scrollHeight;
            updateScrollToBottomButton();
        }

        function firstLine(text) {
            const lines = String(text || '').split('\n');
            for (const line of lines) {
                const trimmed = line.trim();
                if (trimmed) return trimmed;
            }
            return '';
        }

        function firstLineOfLastParagraph(text) {
            const paragraphs = String(text || '').split(/\n\s*\n/);
            for (let i = paragraphs.length - 1; i >= 0; i -= 1) {
                const line = firstLine(paragraphs[i]);
                if (line) return line;
            }
            return '';
        }

        // 过程折叠行。
        // 思考与参考来源共用同一行形态：26px 行高、13px 低对比文字、无边框。
        // 开启思考展示时流式期间实时更新思考正文（首帧自动展开，可随时
        // 收起）；关闭时服务端不投影思考事件，该行不出现。

        function buildThinkingRow() {
            const row = document.createElement('details');
            row.className = 'thinking-row';
            const summary = document.createElement('summary');
            const icon = document.createElement('i');
            icon.className = 'process-icon fa-solid fa-brain';
            icon.setAttribute('aria-hidden', 'true');
            const label = document.createElement('span');
            label.className = 'process-label';
            label.textContent = '思考';
            const dot = document.createElement('span');
            dot.className = 'process-dot';
            dot.setAttribute('aria-hidden', 'true');
            dot.style.display = 'none';
            const preview = document.createElement('span');
            preview.className = 'process-preview';
            const chevron = document.createElement('i');
            chevron.className = 'process-chevron fa-solid fa-chevron-down';
            chevron.setAttribute('aria-hidden', 'true');
            summary.append(icon, label, dot, preview, chevron);
            const body = document.createElement('div');
            body.className = 'thinking-text';
            row.append(summary, body);
            return { row, preview, dot, body };
        }

        // 预览为空（思考尚无完整行）时收起圆点，不让行上留一个孤零的“·”。
        function setThinkingPreview(bubble, line) {
            if (!bubble?.thinkingPreview) return;
            bubble.thinkingPreview.textContent = line;
            if (bubble.thinkingDot) bubble.thinkingDot.style.display = line ? '' : 'none';
        }

        // 工具活动只显示可读的业务类别，
        // 不显示工具注册名等内部标识。
        function toolActivityLabel(name) {
            /* 进度只使用用户能理解的动作摘要；共享控制器统一映射，
               两入口不各自复制词表。 */
            return window.C71Session.progressLabel(name);
        }

        function appendStreamingBubble() {
            const wrapper = document.createElement('article');
            wrapper.className = 'message is-assistant is-streaming';
            wrapper.id = 'streaming-message';
            wrapper.dataset.transcriptRole = 'assistant';
            wrapper.dataset.transcriptContent = '';
            const avatar = document.createElement('span');
            avatar.className = 'message-avatar is-assistant';
            avatar.setAttribute('aria-hidden', 'true');
            avatar.innerHTML = '<i class="fa-solid fa-landmark"></i>';
            const body = document.createElement('div');
            body.className = 'message-body';
            const sourcesBox = document.createElement('div');
            sourcesBox.className = 'sources-box';
            // 思考折叠行——首个增量到达前整行隐藏（AGENT_STREAM_THINKING=0
            // 时服务端不投影，不留空行）；首个增量到达即展开并实时更新正文，
            // 与工具活动行相互独立（思考行固定在过程块首行，工具行在其下）。
            const thinking = buildThinkingRow();
            thinking.row.classList.add('is-running');
            thinking.row.style.display = 'none';
            const content = document.createElement('div');
            content.className = 'message-content streaming-text';
            const process = processView();
            const hint = process.summary;
            setStreamingHint(hint, '正在回复…');
            process.body.prepend(thinking.row);
            body.append(process.root, content, sourcesBox);
            wrapper.append(avatar, body);
            elements.transcript.append(wrapper);
            elements.welcome.hidden = true;
            scrollMessagesToBottom();
            return {
                content, hint, sourcesBox, raw: '',
                thinkingRow: thinking.row, thinkingPreview: thinking.preview,
                thinkingDot: thinking.dot, thinkingBody: thinking.body,
                inflightCalls: new Map(), process, pendingText: '',
            };
        }

        // 来源引用（ 修订：折叠行改底部 chips 行）——仅项目名称/
        // 来源类型，内部编号与定位不上界面（ 呈现拍板 c 的 chips 形态）；
        // createElement/createTextNode 构建，零 innerHTML。
        function renderSourceChips(sources) {
            const chips = [];
            const seen = new Set();
            sources.forEach((item) => {
                if (!item || typeof item !== 'object') return;
                const title = typeof item.title === 'string' && item.title ? item.title : '';
                const kind = item.source_type === 'vector' ? '资料检索' : String(item.source_type ?? '');
                if (!title && !kind) return;
                // 同名来源去重（检索常返回同一项目的多条语料，chips 重复无意义）
                const label = title || kind;
                if (title && seen.has(label)) return;
                if (title) seen.add(label);
                const chip = document.createElement('span');
                chip.className = 'source-chip';
                const icon = document.createElement('i');
                icon.className = 'fa-solid fa-book';
                icon.setAttribute('aria-hidden', 'true');
                chip.append(icon, document.createTextNode(label));
                chips.push(chip);
            });
            return chips;
        }

        function removeStreamingBubble() {
            document.getElementById('streaming-message')?.remove();
        }

        /* 终态后的加载残留清理：Transcript 可能不含流式气泡（失败轮无
           assistant 正文，或现有节点 key 不匹配），只依赖回读复用会留下
           “正在回复…”。终态时统一清掉所有进行中 UI。 */
        function clearStreamingIndicators() {
            elements.transcript.querySelectorAll('.agent-process.is-running').forEach(node => {
                node.open = false;
                node.classList.remove('is-running');
                node.classList.add('is-settled');
                const summary = node.querySelector('.process-summary');
                summary.classList.remove('streaming-hint');
                summary.textContent = '处理完成';
            });
            elements.transcript.querySelectorAll('.streaming-hint, .activity-row')
                .forEach(element => element.remove());
            elements.transcript.querySelectorAll('.message.is-streaming')
                .forEach(node => {
                    node.classList.remove('is-streaming');
                    node.removeAttribute('id');
                });
        }

        function preserveStreamingBubble(bubble, {status = 'stopped'} = {}) {
            if (!bubble?.content) return;
            const node = bubble.content.closest('.message');
            if (!node || !node.isConnected) return;
            const content = bubble.raw ?? bubble.content.textContent;
            // 挂起等答时 Ask 卡是唯一呈现：没有真实助手正文、也没有思考
            // 留档的占位气泡直接移除，避免与 Ask 卡形成双头像/双提示；
            // 已有思考正文的气泡保留（挂起前的思考在运行期仍可展开查看）。
            if (status === 'waiting_for_user' && !String(content || '').trim()
                && !node.querySelector('.thinking-text')?.textContent) {
                node.remove();
                return;
            }
            const hasProcess = !!node.querySelector('.agent-process-tool, .agent-process-commentary')
                || !!node.querySelector('.thinking-text')?.textContent;
            if (!content && !hasProcess) { node.remove(); return; }
            node.classList.remove('is-streaming');
            node.removeAttribute('id');
            bubble.content.classList.remove('streaming-text');
            if (bubble.process) bubble.process.finish(status);
            else {
                const process = node.querySelector('.agent-process');
                if (process) {
                    process.open = false;
                    process.classList.remove('is-running');
                    process.classList.add('is-settled');
                    const summary = process.querySelector('.process-summary');
                    summary.classList.remove('streaming-hint');
                    summary.textContent = '处理已停止';
                } else bubble.hint?.remove();
            }
            node.dataset.transcriptRole = 'assistant';
            if (status === 'waiting_for_user') node.dataset.waitingBubble = '1';
            else delete node.dataset.waitingBubble;
            // dataset 存源文本（流式渲染后 textContent 是渲染近似，
            // 不能回写覆盖源文本语义）。
            node.dataset.transcriptContent = content;
            // 思考行定格——去掉进行中动画、收起展开态（终态后的留档
            // 形态；insetSettledThinking 会在校准后补齐/归一位预览）。
            const thinking = node.querySelector('.thinking-row');
            if (thinking) {
                thinking.classList.remove('is-running');
                thinking.open = false;
            }
            const activity = node.querySelector('.activity-row');
            if (activity) activity.style.display = 'none';
        }

        function removeWaitingBubbles() {
            document.querySelectorAll('#transcript .message[data-waiting-bubble="1"]')
                .forEach((node) => {
                    // 挂起前的思考留档不随占位清理丢失（运行期仍可展开；
                    // 终态归档会按同轮去重收敛为一条完整思考行）。
                    if (node.querySelector('.thinking-text')?.textContent) return;
                    node.remove();
                });
        }

        // 流式节流增量 Markdown 渲染：~100ms 合并一帧，重跑统一渲染
        // 管线（围栏悬置闭合、中文修复、受控块组件与 sanitize 都在
        // AssistantMarkdown 内；非终稿 final:false）。节流器唯一实现在
        // lib/assistant-markdown.js：曾因页面各自维护副本，工作台漏清
        // 定时器标志，导致正文冻结到终稿才整段出现。
        function renderStreamMarkdown(contentEl, rawText, finalPass = false) {
            if (!contentEl) return;
            if (window.AssistantMarkdown) {
                // onAction：流式期间的 ==动作== 标记同样可点（点击时机由
                // 渲染管线决定；宿主只提供动作分发）。
                window.AssistantMarkdown.schedulePaint(contentEl, rawText,
                    { final: finalPass, onAction: handleActionMark });
                return;
            }
            contentEl.textContent = rawText;
        }

        function setStreamingHint(hint, text) {
            hint.replaceChildren();
            const icon = document.createElement('i');
            icon.className = 'streaming-status-spinner';
            icon.setAttribute('aria-hidden', 'true');
            hint.append(icon, document.createTextNode(` ${text}`));
        }

        // 打开单条 Run 的事件流。返回 close 函数供取消/终态外收尾。
        // 处理器契约：onDelta/onProgress/onSources/onDone/onError/onInteraction/onOpen/onReconnecting/onLost。
        function openRunStream(runId, handlers, options = {}) {
            let lastEventId = Math.max(0, Number(options.afterEventId) || 0);
            let errorStreak = 0;
            let closed = false;
            let source = null;
            let reconnectTimer = null;
            let stableTimer = null;
            const streamErrorLimit = Math.max(
                1, Number(window.__C71_STREAM_ERROR_LIMIT) || STREAM_ERROR_LIMIT);
            const setTimer = (fn, ms) => (
                typeof setTimeout === 'function' ? setTimeout(fn, ms) : null);
            const clearTimer = (timer) => {
                if (timer && typeof clearTimeout === 'function') clearTimeout(timer);
            };
            const close = () => {
                if (closed) return;
                closed = true;
                clearTimer(reconnectTimer);
                clearTimer(stableTimer);
                reconnectTimer = null;
                stableTimer = null;
                try { source?.close(); } catch (_) { /* ignore */ }
                source = null;
            };
            // 服务器命名帧是 MessageEvent（有 data）；原生网络错误是无 data 的
            // Event——两者同名 "error"。分类与关闭决策统一走共享 helpers。
            const isNamedErrorFrame = (event) => (
                window.C71SseStream?.isNamedErrorFrame(event)
                ?? (typeof event?.data === 'string')
            );
            const nativeErrorAction = (state) => (
                window.C71SseStream?.nativeErrorAction(state)
                ?? (state.closed ? 'ignore'
                    : (state.readyState === EventSource.CLOSED
                        || state.errorStreak >= state.limit ? 'lost' : 'reconnecting'))
            );
            const terminalOutcome = (status) => (
                window.C71SseStream?.terminalOutcome(status)
                ?? (status === 'completed' ? 'completed'
                    : status === 'failed' ? 'failed'
                    : status === 'cancelled' ? 'cancelled'
                    : status === 'waiting_for_user' ? 'waiting'
                    : status === 'running' || status === 'queued' ? 'running'
                    : 'unknown')
            );
            const accept = (event) => {
                if (closed || typeof event.data !== 'string') return null;
                const id = Number(event.lastEventId);
                if (!Number.isFinite(id) || id <= lastEventId) return null;
                lastEventId = id;
                errorStreak = 0;
                handlers.onEventId?.(id);
                try {
                    const value = JSON.parse(event.data);
                    return value && typeof value === 'object' ? value : null;
                } catch (_) { return null; }
            };
            const scheduleReconnect = () => {
                if (closed || reconnectTimer) return;
                const delay = Math.min(1200, 120 * errorStreak);
                const timer = setTimer(() => {
                    if (reconnectTimer === timer) reconnectTimer = null;
                    if (!closed) connect();
                }, delay);
                reconnectTimer = timer;
            };
            const connect = () => {
                if (closed) return;
                clearTimer(stableTimer);
                stableTimer = null;
                // 每次重连都新建 EventSource 并携带最新游标：浏览器原生自动重连
                // 会同时发送 Last-Event-ID 与 URL 里旧的 after_event_id，两者不
                // 一致时服务端按契约 422 拒绝，导致续传路径实际失效。
                const cursorQuery = lastEventId > 0 ? `?after_event_id=${lastEventId}` : '';
                const activeSource = new EventSource(
                    `${API_BASE}/runs/${encodeURIComponent(runId)}/events${cursorQuery}`);
                source = activeSource;
                const current = () => !closed && source === activeSource;
                const bind = (type, handler) => {
                    activeSource.addEventListener(type, (event) => {
                        if (!current()) return;
                        handler(event);
                    });
                };
                bind('content_delta', (event) => {
                    const payload = accept(event);
                    if (payload) handlers.onDelta?.(payload);
                });
                bind('thinking_delta', (event) => {
                    const payload = accept(event);
                    if (payload) handlers.onThinkingDelta?.(payload);
                });
                bind('progress', (event) => {
                    const payload = accept(event);
                    if (payload) handlers.onProgress?.(payload);
                });
                bind('tool_call', (event) => {
                    const payload = accept(event);
                    if (payload) handlers.onToolCall?.(payload);
                });
                bind('tool_result', (event) => {
                    const payload = accept(event);
                    if (payload) handlers.onToolResult?.(payload);
                });
                bind('sources', (event) => {
                    const payload = accept(event);
                    if (payload) handlers.onSources?.(payload);
                });
                // 模型经 ask_user 发起结构化提问，Run 挂起等答。
                bind('interaction_request', (event) => {
                    const payload = accept(event);
                    if (payload) handlers.onInteraction?.(payload);
                });
                // 保存完成后刷新报告卡；迟到重复帧已被 lastEventId 去重。
                bind('report_saved', (event) => {
                    const payload = accept(event);
                    if (payload) handlers.onReportSaved?.(payload);
                });
                bind('done', (event) => {
                    const payload = accept(event);
                    close();
                    if (payload) handlers.onDone?.(payload);
                    else handlers.onLost?.();  // malformed/duplicate terminal: reconcile, never hang
                });
                bind('error', (event) => {
                    // Native transport errors have no data; onerror below owns them.
                    if (!isNamedErrorFrame(event)) return;
                    const payload = accept(event);
                    close();
                    if (payload) handlers.onError?.(payload);
                    else handlers.onLost?.();
                });
                activeSource.onopen = () => {
                    if (!current()) return;
                    handlers.onOpen?.();
                    // 连接稳定存活 1s 才清零连续错误计数：服务端“建立即关闭”
                    // 的坏流不会因 onopen 重置计数而无限重连。
                    clearTimer(stableTimer);
                    stableTimer = setTimer(() => {
                        if (current()) errorStreak = 0;
                    }, 1000);
                };
                activeSource.onerror = (event) => {
                    if (!current()) return;
                    // Server error frames are MessageEvents with data; the named
                    // listener handles them once. This branch is transport-only.
                    if (isNamedErrorFrame(event)) return;
                    errorStreak += 1;
                    const action = nativeErrorAction({
                        closed, readyState: activeSource.readyState,
                        errorStreak, limit: streamErrorLimit,
                    });
                    if (action === 'ignore') return;
                    if (action === 'lost') {
                        close();
                        handlers.onLost?.();
                        return;
                    }
                    handlers.onReconnecting?.();
                    try { activeSource.close(); } catch (_) { /* ignore */ }
                    source = null;
                    scheduleReconnect();
                };
            };
            connect();
            return close;
        }

        // ── 模型 ask_user 交互卡 ───────────────────────────────
        // 提交答案：POST resume。成功前卡片保持待答（按钮禁用防双发），
        // 失败恢复可重试；成功后 onSubmitted 由调用方重建流式占位。
        async function submitInteractionAnswer(runId, payload, answer, meta) {
            // 批量形态（meta.answers）发 answers[]，单题仍发 answer——
            // 两种载荷在服务端互斥校验，不混用。
            const body = meta && Array.isArray(meta.answers)
                ? { answers: meta.answers } : { answer };
            await canonicalRequest(
                `/runs/${encodeURIComponent(runId)}/interactions/`
                + `${encodeURIComponent(payload.interaction_id)}/resume`,
                { method: 'POST', body: JSON.stringify(body) },
            );
        }

        // 清掉交互卡（已答校准/终态/新卡替换时调用；幂等）。
        function dismissInteractionCard() {
            state.pendingQuestion?.destroy();
            state.pendingQuestion = null;
            state.pendingQuestionKey = null;
            state.pendingInteractionId = null;
            elements.root?.classList.remove('has-pending-question');
            if (elements.interactionCardBox) elements.interactionCardBox.replaceChildren();
            // 输入框在待答期间被隐藏；恢复显示后按真实宽度重算高度，
            // 避免隐藏态 scrollHeight=0 把多行草稿压成单行。
            autosizeInput();
        }

        // 渲染 ask_user 交互卡：问题 + 选项（单选点选即答/多选勾选后提交）
        // + 自由输入（allow_free_text）。答案经 resume 回注，卡片转已答态。
        // callbacks：onAnswered(answer)（提交成功后，调用方重建流式占位）、
        // getBusy()（恢复路径标记运行态）。
        function renderInteractionCard(runId, payload, callbacks = {}) {
            if (!elements.interactionCardBox) return;
            const key = runId + ':' + payload.interaction_id;
            if (state.answeredQuestions.has(key) || state.pendingQuestionKey === key) return;
            markRunUnverifiedFor(state.activeThreadId, runId, 'waiting_for_user');
            dismissInteractionCard();
            state.pendingQuestionKey = key;
            state.pendingInteractionId = payload.interaction_id || null;
            elements.root?.classList.add('has-pending-question');
            if (state.pendingInteractionId) {
                // 消息流中同一条待回答提问交给输入区 Ask 卡唯一呈现。
                Array.from(elements.transcript.children).forEach((node) => {
                    if (node.dataset.interactionId === String(state.pendingInteractionId)) {
                        node.remove();
                    }
                });
            }
        state.pendingQuestion = window.AgentInteraction.mount({
            container: elements.interactionCardBox, payload,
            onSubmit: (answer, meta) => submitInteractionAnswer(
                runId, payload, answer, meta),
            onBusy: (busy) => {
                elements.input.disabled = busy || payload.allow_free_text === false;
                // 挂起等答仍属于同一个在途 Run：提交答案时才转「等待」，
                // 其余时候保持可停止，不让 onBusy(false) 把停止入口吞掉。
                if (busy) setSendMode('waiting');
                else if (state.executionState) setSendMode('stop');
                else setSendMode('send');
            },
                    onStale: (payload) => {
                        // 过期卡（重复点击/刷新竞态）：先给调用方一次重建
                        // 现场（流式场景需重挂占位接住恢复后的增量），再
                        // 重新拉当前待答问题；若本 Run 订阅仍在，恢复守卫
                        // 会安静退场，由仍在的流式订阅继续接内容。
                        callbacks.onStale?.();
                        dismissInteractionCard();
                        recoverActiveRun(state.activeThreadId);
                    },
            onAnswered: (answer, meta) => {
                    beginRunFor(state.activeThreadId, runId);
                    state.answeredQuestions.add(key);
                    state.pendingQuestionKey = null;
                    state.pendingQuestion = null;
                    state.pendingInteractionId = null;
                    elements.root?.classList.remove('has-pending-question');
                    // 答案已被服务端接受：旧的等待占位立即失效，恢复运行后
                    // 显示真实的流式状态（只清等待相关提示，不误伤其他错误）。
                    removeWaitingBubbles();
                    if ((elements.notice?.textContent || '').includes('等待你的回答')) {
                        setNotice('');
                    }
                    // 答案已被服务端接受；输入框立即恢复可编辑（ canEdit
                    // 恒真）。此前这里置 true 后无人复位，Run 结束后输入框
                    // 会一直锁死，直到刷新页面。
                    elements.input.disabled = false;
                    setStopAction(true);
                    const questionText = payload.question || payload.prompt || payload.text;
                    // 批量卡携带逐题配对（{id, answer}），现场“查看当时的问题”
                    // 与刷新后的 question_id 关联同形；单题答案只有一条。
                    const liveAnswers = meta && Array.isArray(meta.answers) && payload.questions?.length
                        ? new Map(meta.answers.map(item => [String(item.id), String(item.answer || '')]))
                        : null;
                    if (questionText) {
                        const existingQuestion = Array.from(elements.transcript.children).find(node =>
                            node.dataset.interactionId === String(payload.interaction_id));
                        const provenance = {
                            kind: 'interaction_question',
                            interaction_id: payload.interaction_id,
                            prompt: payload.prompt || payload.question || payload.text,
                            options: payload.options || [],
                            questions: payload.questions || [],
                            multi_select: payload.multi_select,
                            allow_free_text: payload.allow_free_text,
                        };
                        if (existingQuestion) {
                            // 挂起中刷新/重进会话：提问节点已由 Transcript 渲染
                            // （当时未答、纯文本）。现场作答后必须**就地补挂**
                            // 逐题回看，否则"查看当时的问题"要等下次硬刷新才
                            // 出现——现场与刷新不同源（集成审查 ）。
                            const lookup = buildAskLookup(
                                { provenance }, liveAnswers,
                                liveAnswers ? '' : (typeof answer === 'string' ? answer : ''));
                            if (lookup) {
                                existingQuestion.querySelector('.message-content')?.append(lookup);
                            }
                        } else {
                            const question = messageElement({
                                role: 'assistant', content: questionText,
                                created_at: new Date().toISOString(),
                                // 现场渲染必须与刷新后的 Transcript 同形：持久化
                                // 的提问带 interaction_question；回答后提问是普通
                                // 助手消息 + 按需展开的原题查看。
                                provenance,
                            }, { answered: true,
                                 answers: liveAnswers,
                                 fallbackAnswer: liveAnswers ? '' : (typeof answer === 'string' ? answer : '') });
                            question.dataset.transcriptRole = 'assistant';
                            question.dataset.transcriptContent = questionText;
                            question.dataset.interactionId = String(payload.interaction_id);
                            elements.transcript.append(question);
                        }
                    }
                    appendPendingUserMessage(answer, { liveOnly: true });
                    callbacks.onAnswered?.(answer);
                    if (!elements.input.disabled) elements.input.focus({ preventScroll: true });
                    window.HeritagePlanningDraft?.sync(state.activeThreadId).catch(showCanonicalError);
                },
                onError: showCanonicalError,
                onCancel: cancelActiveRun,
            });
            elements.input.disabled = payload.allow_free_text === false;
            // 可自由文本作答时，底部按钮必须是「发送」：答案走 sendMessage →
            // pendingQuestion.answer，而不是让用户只能按 Enter。停止/结束在
            // 交互卡的「结束这次对话」里，不占用发送键。
            if (payload.allow_free_text === false) {
                setSendMode(state.executionState ? 'stop' : 'send');
            } else {
                setSendMode('send');
            }
            // 待回答时 Ask 卡内联在消息流末尾并接管输入区（主输入框隐藏）；
            // 新卡出现后滚到可见位置，焦点进入卡片内当前题的可交互控件。
            // 窄屏页面整体滚动（message-list 不内部滚动），必须按卡片位置
            // 滚动视口，否则长对话里新卡可能在视口外且输入区已隐藏。
            const cardBox = elements.interactionCardBox;
            const narrow = typeof window.matchMedia === 'function'
                && window.matchMedia('(max-width: 820px)').matches;
            if (narrow && cardBox && typeof cardBox.scrollIntoView === 'function') {
                const rect = cardBox.getBoundingClientRect();
                const viewportHeight = window.innerHeight || document.documentElement.clientHeight || 0;
                if (!viewportHeight || rect.top < 0 || rect.bottom > viewportHeight) {
                    cardBox.scrollIntoView({ block: 'end', behavior: 'auto' });
                }
            } else if (elements.messageList) {
                elements.messageList.scrollTop = elements.messageList.scrollHeight;
                updateScrollToBottomButton();
            }
            // 焦点进入卡片内当前题的可交互控件。
            const focusTarget = elements.interactionCardBox.querySelector(
                '.agent-batch-item:not([hidden]) .agent-question-custom-input:not([disabled]), '
                + '.agent-question-single-item .agent-question-custom-input:not([disabled]), '
                + '.agent-batch-item:not([hidden]) .agent-question-option:not([disabled]), '
                + '.agent-question-single-item .agent-question-option:not([disabled])');
            if (focusTarget && typeof focusTarget.focus === 'function') {
                focusTarget.focus({ preventScroll: true });
            } else if (!elements.input.disabled) {
                elements.input.focus({ preventScroll: true });
            }
        }

        // 订阅一条 Run 直到终态。error 终态也 resolve（带 payload），只有
        // 连接层停连才 reject——调用方据此区分"服务端失败"与"连接中断"。
        function streamRun(runId, persistedOutputEnd = 0, lostRetries = 0,
                           threadId = null, initialBubble = null, options = {}) {
            threadId = threadId || state.activeThreadId;
            let replayCursor = Math.max(0, Number(options.afterEventId) || 0);
            let binding;
            function revealPlanningSurface(phase) {
                if (state.activeThreadId !== threadId) return;
                // 窄/中屏右栏是阅读层或抽屉：工具事件/保存信号只刷新卡片与
                // 快照数据，不自动盖住正在进行的对话。
                if (!reportPanelAutoOpenAllowed()) return;
                const key = `${runId}:${phase}`;
                if (state.planningPanelSignals.has(key)) return;
                state.planningPanelSignals.add(key);
                state.snapshotAutoOpenedFor.add(threadId);
                setReportPanelOpen(true);
                showSnapshot();
            }
            let hintTimer = null;
            const streamOutcome = new Promise((resolve, reject) => {
                // 挂起等答时流式占位让位于交互卡（bubble=null），resume 后
                // 重建占位继续接 content_delta——同一 SSE 连接不重开。
                let bubble = initialBubble || appendStreamingBubble();
                let replayPrefixRemaining = Math.max(0, Number(persistedOutputEnd) || 0);
                // 断线重连重入时续接已累计的思考（文本与净活跃时长），
                // 不因重建订阅把重连前的思考丢出终态归档。
                const resumedThinking = options.thinkingState || null;
                let thinkingText = resumedThinking?.text || '';
                // 思考时长 = 思考帧之间的净活跃累计：Ask 挂起等答的间隔
                // 不计入（onAnswered 时结转 thinkingLastSeenAt），与已用时
                // 同口径，避免“思考耗时大于处理耗时”的口径矛盾。
                let thinkingActiveMs = resumedThinking?.activeMs || 0;
                let thinkingLastSeenAt = resumedThinking?.lastSeenAt || 0;
                let lastSources = [];
                const startedAt = Date.now();
                // 等用户回答 Ask 的时间不计入“已用时”：挂起期间暂停计时，
                // 提交答案恢复后继续累计，与后端 presentation.elapsed_ms 同口径。
                let waitingStartedAt = 0;
                let waitingPausedMs = 0;
                const elapsedMs = () => {
                    const now = Date.now();
                    const waitingNow = waitingStartedAt ? now - waitingStartedAt : 0;
                    return Math.max(0, now - startedAt - waitingPausedMs - waitingNow);
                };
                let currentHint = '正在回复…';
                const hintWithElapsed = (text) => {
                    const elapsed = window.AgentProcess?.duration
                        ? window.AgentProcess.duration(elapsedMs())
                        : `${Math.max(0, Math.floor(elapsedMs() / 1000))} 秒`;
                    return `${text} · 已用时 ${elapsed}`;
                };
                const setActiveHint = (text) => {
                    currentHint = text;
                    if (!bubble?.hint) return;
                    setStreamingHint(bubble.hint, hintWithElapsed(currentHint));
                    // 复用原节点与间距，只替换文案。
                    bubble.hint.style.display = '';
                };
                setActiveHint(currentHint);
                hintTimer = setInterval(() => setActiveHint(currentHint), 1000);
                const closeStream = openRunStream(runId, {
                    onToolCall: (payload) => {
                        // 并行工具按 ID 记录，显示最后一项仍在进行的工作。
                        if (!bubble || !payload?.name) return;
                        if (bubble.pendingText) {
                            bubble.process.commentary(bubble.pendingText);
                            bubble.pendingText = '';
                            renderStreamMarkdown(bubble.content, '', true);
                        }
                        bubble.process.tool(payload);
                        const label = toolActivityLabel(payload.name);
                        bubble.inflightCalls.set(String(payload.tool_call_id || payload.name), label);
                        setActiveHint(label);
                        scrollMessagesToBottom();
                    },
                    onReportSaved: () => {
                        revealPlanningSurface('report');
                        refreshReportCard(threadId);
                        window.HeritagePlanningDraft?.sync(threadId).catch(showCanonicalError);
                        window.PlanningReports?.refresh();
                    },
                    onToolResult: (payload) => {
                        // 完成一项后显示其余工作；全部完成仍沿用同一状态节点。
                        if (bubble) {
                            bubble.process.tool(payload, true);
                            bubble.inflightCalls.delete(String(payload?.tool_call_id || ''));
                            const remaining = [...bubble.inflightCalls.values()];
                            setActiveHint(remaining.at(-1) || '正在整理回复…');
                        }
                        const effect = window.C71Session.planningToolEffect(payload);
                        if (effect && state.activeThreadId === threadId) {
                            revealPlanningSurface(effect);
                            window.HeritagePlanningDraft?.sync(threadId).catch(showCanonicalError);
                        }
                    },
                    onSources: (payload) => {
                        // 仅进行中 Run 订阅时渲染；历史对话视图不回放。
                        const sources = Array.isArray(payload?.sources)
                            ? payload.sources : [];
                        if (!sources.length) return;
                        lastSources = sources;
                        if (!bubble) return;
                        bubble.sourcesBox.replaceChildren(...renderSourceChips(sources));
                        scrollMessagesToBottom();
                    },
                    onThinkingDelta: (payload) => {
                        // 思考流式增量（AGENT_STREAM_THINKING=1 时服务端才
                        // 投影）：运行期实时更新思考行，首帧自动展开，用户
                        // 可随时收起；与工具投影相互独立。770f0b6 曾把运行期
                        // 收敛为只累计（执行期间无法查看思考），此处按配置
                        // 语义恢复 beff266 的实时展示形态。
                        if (!bubble || typeof payload.text !== 'string' || !payload.text) return;
                        thinkingText += payload.text;
                        const now = Date.now();
                        if (thinkingLastSeenAt && !waitingStartedAt) {
                            thinkingActiveMs += now - thinkingLastSeenAt;
                        }
                        thinkingLastSeenAt = now;
                        if (bubble.thinkingRow && bubble.thinkingRow.style.display === 'none') {
                            bubble.thinkingRow.style.display = '';
                            bubble.thinkingRow.open = true;
                        }
                        setThinkingPreview(bubble, firstLineOfLastParagraph(thinkingText));
                        const thinkingBody = bubble.thinkingBody;
                        thinkingBody.textContent = thinkingText;
                        // 只在贴近底部时跟随最新思考；用户向上阅读时不打断
                        // （思考正文限高内滚，不挤占工具投影与正文阅读）。
                        if (bubble.thinkingRow?.open) {
                            const stick = thinkingBody.scrollTop + thinkingBody.clientHeight
                                >= thinkingBody.scrollHeight - 24;
                            if (stick) thinkingBody.scrollTop = thinkingBody.scrollHeight;
                        }
                        if (!bubble.raw && !bubble.inflightCalls.size) setActiveHint('正在思考…');
                    },
                    onDelta: (payload) => {
                        if (bubble && typeof payload.text === 'string' && payload.text) {
                            const delta = skipPersistedDeltaPrefix(payload.text, replayPrefixRemaining);
                            replayPrefixRemaining = delta.remaining;
                            if (!delta.text) return;
                            // 同一状态行随正文向下推进，不因工具阶段交替插删节点。
                            if (!bubble.raw && !bubble.inflightCalls.size) setActiveHint('正在回复…');
                            // 流式节流增量 Markdown 渲染（源文本缓冲，
                            // dataset 仍存源文本以保持 transcript 校准语义）。
                            bubble.raw = (bubble.raw || '') + delta.text;
                            bubble.pendingText += delta.text;
                            const node = bubble.content.closest('.message');
                            if (node) node.dataset.transcriptContent = bubble.raw;
                            renderStreamMarkdown(bubble.content, bubble.pendingText);
                            scrollMessagesToBottom();
                        }
                    },
                    onInteraction: (payload) => {
                        // 历史事件回放不得把已作答的交互重新投影成等待态。
                        const interactionKey = runId + ':' + (payload?.interaction_id || '');
                        if (state.answeredQuestions.has(interactionKey)) return;
                        window.C71Session.markRunWaiting(runEntry(threadId), runId);
                        renderThreads();
                        if (state.activeThreadId !== threadId) return;
                        // 挂起前强制刷出节流渲染的最后一帧：100ms 节流窗内的
                        // 增量若停留在未绘制状态，配合中途刷新会出现"内容缺尾"
                        // 的外观。
                        if (bubble) renderStreamMarkdown(bubble.content, bubble.pendingText, true);
                        // 模型常把提问直接写在正文里再调用 ask_user：现场这条
                        // 流式气泡就是刷新后 Transcript 里的 interaction_question。
                        // 只在正文确实包含提问时补提问面板样式，避免把普通前言
                        // 误标成问题；刷新前后才能同形。
                        const prompt = String(payload?.prompt || payload?.question || '').trim();
                        if (bubble && prompt) {
                            const raw = String(bubble.raw || '').trim();
                            const node = bubble.content.closest('.message');
                            if (node && raw && (raw === prompt || raw.endsWith(prompt))) {
                                node.classList.add('is-question');
                                node.dataset.interactionId = String(payload.interaction_id || '');
                            }
                        }
                        preserveStreamingBubble(bubble, {status: 'waiting_for_user'});
                        bubble = null;
                        if (!waitingStartedAt) waitingStartedAt = Date.now();
                        renderInteractionCard(runId, payload, {
                            onAnswered: () => {
                                if (waitingStartedAt) {
                                    waitingPausedMs += Date.now() - waitingStartedAt;
                                    waitingStartedAt = 0;
                                }
                                // 挂起间隔不计入思考时长：结转后恢复期的首个
                                // 思考帧重新起算净活跃累计。
                                thinkingLastSeenAt = 0;
                                bubble = appendStreamingBubble();
                                setActiveHint('正在继续…');
                            },
                            onStale: () => {
                                // 过期卡自毁后，本 Run 订阅仍在（挂起等待中）：
                                // 重建流式占位接住恢复后的增量，不让内容落空。
                                if (state.running && !bubble) {
                                    bubble = appendStreamingBubble();
                                    setActiveHint('正在继续…');
                                }
                            },
                        });
                    },
                    onOpen: () => {
                        if (bubble) setActiveHint('正在回复…');
                        // 订阅真正打开才是「已恢复连通」的证据；此前对未核实
                        // 的再次核对只是核对，不算回到运行中。
                        if (threadId && state.activeThreadId === threadId
                                && state.activeRunId === runId) {
                            markConnectedFor(threadId);
                            const entry = runEntry(threadId);
                            if (entry && entry.activeRunId === runId) {
                                window.C71Session.markRunRunning(entry, runId);
                            }
                            if (state.executionState === 'unverified') {
                                state.executionState = 'running';
                            }
                        }
                    },
                    onReconnecting: () => { if (bubble) setActiveHint('连接中断，正在重连…'); },
                    onLost: async () => {
                        dismissInteractionCard();
                        // Transport loss is not a Run result. Read the
                        // authoritative Run status before deciding; never
                        // POST a new Run and never claim failure while the
                        // server still reports running/waiting.
                        let snapshot = null;
                        try {
                            snapshot = await (await canonicalRequest(
                                `/runs/${encodeURIComponent(runId)}`)).json();
                        } catch (_) { snapshot = null; }
                        // 核对期间也可能切换会话。被释放的订阅不得再开旧流或写 DOM。
                        if (state.streamBinding !== binding || state.activeThreadId !== threadId) return;
                        const status = snapshot?.status;
                        const kind = window.C71SseStream?.terminalOutcome(status)
                            ?? (status === 'completed' ? 'completed'
                                : status === 'failed' ? 'failed'
                                : status === 'cancelled' ? 'cancelled'
                                : status === 'waiting_for_user' ? 'waiting'
                                : status === 'running' || status === 'queued' ? 'running'
                                : 'unknown');
                        const settled = {
                            thinkingText,
                            thinkingDurationMs: thinkingActiveMs,
                            sources: lastSources,
                        };
                        if (kind === 'completed') {
                            resolve({ status: 'completed', payload: { reconciled: true }, ...settled });
                            return;
                        }
                        if (kind === 'failed' || kind === 'cancelled') {
                            resolve({
                                status: 'error',
                                payload: {
                                    code: kind === 'cancelled' ? 'RUN_CANCELLED' : 'RUN_FAILED',
                                    reconciled: true,
                                },
                                ...settled,
                            });
                            return;
                        }
                        if (kind === 'running' && lostRetries < 1) {
                            // The server Run is still authoritative; reopen the
                            // same Run once. A second loss falls through to a
                            // bounded, truthful notice below.
                            removeStreamingBubble();
                            try {
                                resolve(await streamRun(
                                    runId, persistedOutputEnd, lostRetries + 1, threadId,
                                    null, {
                                        afterEventId: replayCursor,
                                        // 续接重连前已累计的思考，终态归档不丢段。
                                        thinkingState: {
                                            text: thinkingText,
                                            activeMs: thinkingActiveMs,
                                            lastSeenAt: thinkingLastSeenAt,
                                        },
                                    }));
                            } catch (error) {
                                reject(error);
                            }
                            return;
                        }
                        const code = kind === 'running' ? 'STREAM_LOST_RUNNING'
                            : kind === 'waiting' ? 'STREAM_LOST_WAITING' : 'STREAM_LOST';
                        const message = kind === 'running'
                            ? '连接中断，任务仍在后台运行；刷新会话可恢复结果。'
                            : kind === 'waiting'
                                ? '连接中断，助手仍在等待你的回答；刷新会话可恢复。'
                                : '连接中断，未能核实任务状态；请刷新会话查看。';
                        reject(new CanonicalRequestError(message, 0, code));
                    },
                    onDone: (payload) => {
                        bubble?.process.finish('completed');
                        dismissInteractionCard();
                        resolve({
                            status: 'completed', payload, thinkingText,
                            thinkingDurationMs: thinkingActiveMs,
                            sources: lastSources,
                        });
                    },
                    onError: (payload) => {
                        bubble?.process.finish('failed');
                        dismissInteractionCard();
                        resolve({
                            status: 'error', payload: payload || {}, thinkingText,
                            thinkingDurationMs: thinkingActiveMs,
                            sources: lastSources,
                        });
                    },
                }, {
                    afterEventId: replayCursor,
                    onEventId: (id) => { replayCursor = id; },
                });
                binding = { threadId, runId, detach: () => {
                    closeStream();
                    if (state.streamBinding === binding) state.streamBinding = null;
                    const entry = runEntry(threadId);
                    if (entry?.executionState !== 'waiting_for_user') window.C71Session.markRunUnverified(entry, runId);
                    reject(new CanonicalRequestError('会话已切换', 0, 'STREAM_DETACHED'));
                } };
                state.streamBinding = binding;
            });
            return streamOutcome.finally(() => {
                if (state.streamBinding === binding) state.streamBinding = null;
                if (hintTimer) clearInterval(hintTimer);
            });
        }

        // 终态归档辅助：交互挂起会把一轮拆成多段助手消息、
        // 各段留有局部流式元素；归档前先按"最后一条用户消息之后"清理同轮
        // 旧副本，再统一并入最后一条助手消息体内。
        function pruneTurnElements(selector) {
            const children = Array.from(elements.transcript.children);
            const lastUserIndex = children.map(node => node.classList.contains('is-user')).lastIndexOf(true);
            const scope = lastUserIndex >= 0
                ? children.slice(lastUserIndex + 1)
                : children.slice(-1);
            scope.forEach((node) => {
                if (node.classList.contains('is-assistant')) {
                    node.querySelector(selector)?.remove();
                }
            });
        }

        function lastAssistantBody() {
            const assistantNodes = elements.transcript.querySelectorAll('.message.is-assistant');
            const last = assistantNodes[assistantNodes.length - 1];
            return last ? last.querySelector('.message-body') : null;
        }

        // Run 结束后将过程行并入最后一条助手消息。必须在 loadTranscript
        // 重建消息节点后调用。
        function insertSettledThinking(thinkingText, durationMs) {
            const text = (thinkingText || '').trim();
            if (!text) return;
            pruneTurnElements('.thinking-row');
            const body = lastAssistantBody();
            if (!body) return;
            const duration = formatThinkingDuration(durationMs);
            const thinking = buildThinkingRow();
            thinking.row.classList.add('is-settled');
            thinking.row.open = false;
            thinking.preview.textContent = duration ? `${duration} · 查看思考过程` : '查看思考过程';
            thinking.dot.style.display = '';
            thinking.body.textContent = text;
            const processBody = body.querySelector('.agent-process-body');
            if (processBody) processBody.prepend(thinking.row);
            else {
                const process = processView();
                process.body.append(thinking.row);
                process.finish('completed', durationMs);
                body.prepend(process.root);
            }
        }

        // 来源 chips 随终态归档重插——流式期间收集的 sources 不在
        // Transcript 里，消息重建后这里补回（语义与思考行一致：会话内
        // 留存、刷新后消失）。
        function insertSettledSources(sources) {
            const list = Array.isArray(sources) ? sources : [];
            if (!list.length) return;
            pruneTurnElements('.sources-box');
            const body = lastAssistantBody();
            if (!body) return;
            const box = document.createElement('div');
            box.className = 'sources-box';
            box.append(...renderSourceChips(list));
            if (!box.childElementCount) return;
            body.append(box);
        }

        // 终态后的统一收尾：Transcript 回读校准 + 提示/重试回填。
        function transcriptHasSettledAssistant() {
            const children = Array.from(elements.transcript.children);
            const lastUser = children.map(node => node.classList.contains('is-user')).lastIndexOf(true);
            return children.slice(lastUser + 1).some(node =>
                node.classList.contains('is-assistant')
                && String(node.dataset.transcriptContent || '').trim());
        }

        // done 帧可能先于 assistant Transcript 落库；无流式正文可复用时，
        // 以有界的规范读回等待这次提交完成（不是延长用户等待，也不放宽
        // 任何断言——超过上限仍如实呈现回读结果）。
        async function loadTranscriptAfterTerminal(threadId, { hadStreamed = false } = {}) {
            await loadTranscript(threadId);
            if (hadStreamed) return;
            for (let attempt = 0; attempt < 20 && !transcriptHasSettledAssistant(); attempt += 1) {
                await new Promise((resolve) => setTimeout(resolve, 100));
                await loadTranscript(threadId);
            }
        }

        async function settleRunOutcome(threadId, outcome, retryText) {
            renderCurrentReportCard(threadId);
            refreshReportCard(threadId);
            window.HeritagePlanningDraft?.sync(threadId);
            if (outcome.status === 'error') {
                const currentBubble = document.getElementById('streaming-message');
                const code = outcome.payload?.code;
                setNotice(errorCopy(code), code !== 'RUN_CANCELLED');
                // Never overwrite a draft the user typed while the Run was
                // in flight; only restore retry text into an empty input.
                if (code !== 'RUN_CANCELLED' && retryText && !elements.input.value.trim()) {
                    elements.input.value = retryText;
                    elements.input.dispatchEvent(new Event('input'));
                }
                // 正文真相始终以 Transcript 为准：失败轮的非空正文也会由
                // persist_visible_output 落库，重绘时 replaceChildren 会清掉
                // 流式气泡。此前先保留气泡再重绘，同一段回答渲染两遍
                // 。Transcript 不可读时才保留已见内容。
                try {
                    await loadTranscript(threadId);
                    markConnectedFor(threadId);
                } catch (_) {
                    preserveStreamingBubble({
                        content: currentBubble?.querySelector('.streaming-text'),
                        hint: currentBubble?.querySelector('.streaming-hint'),
                    });
                }
                clearStreamingIndicators();
                insertSettledThinking(outcome.thinkingText, outcome.thinkingDurationMs);
                insertSettledSources(outcome.sources);
                return;
            }
            // 终态完成事件可能先于 Transcript 落库；有流式正文时不要先删气泡，
            // 交给 renderTranscript 按 role+content 复用；若回读暂未包含本轮
            // assistant，它会把该节点保留为已完成的助手消息，避免用户已经
            // 看到的回答被一次过期回读清空。没有正文的占位按原逻辑移除，
            // 并由有界规范读回等待本次提交。
            const streaming = document.getElementById('streaming-message');
            const hadStreamed = !!String(streaming?.dataset.transcriptContent || '').trim();
            if (!hadStreamed) {
                removeStreamingBubble();
            }
            await loadTranscriptAfterTerminal(threadId, { hadStreamed });
            markConnectedFor(threadId);
            clearStreamingIndicators();
            insertSettledThinking(outcome.thinkingText, outcome.thinkingDurationMs);
            insertSettledSources(outcome.sources);
            await loadThreads();
        }

        // 刷新/切换 Thread 恢复：发现进行中的对话 Run 则重建订阅继续呈现；
        // 生成 Run 由规划面板的恢复链接管，这里不重复订阅。
        // 挂起等答的 Run 重建待答交互卡（不订阅流——挂起
        // 期间无事件产生），提交后经 resume 恢复并转入正常流式收尾。
        async function recoverActiveRun(threadId, { force = false } = {}) {
            if (!threadId || state.activeThreadId !== threadId) return;
            if (state.running && state.executionState !== 'unverified' && !force) return;
            let run = null;
            try {
                const response = await canonicalRequest(`/threads/${encodeURIComponent(threadId)}/runs/active`);
                run = (await response.json())?.run || null;
            } catch (_) {
                return; // 发现失败不阻塞页面，保持现状呈现，不伪造恢复成功。
            }
            if (state.activeThreadId !== threadId) return;
            if (!run || run.run_kind === 'generation') {
                // 服务端没有该 Thread 的活跃对话 Run：释放本地执行状态，
                // 并按 Transcript 真相刷新（Run 可能刚终结），不宣称成功/失败。
                const hadGuard = !!(state.running || state.activeRunId
                    || state.executionState);
                endRunFor(threadId, state.activeRunId);
                setBusy(false);
                setStopAction(false);
                if (hadGuard || force) {
                    try { await loadTranscript(threadId); markConnectedFor(threadId); } catch (_) { /* 保留现状 */ }
                    clearStreamingIndicators();
                    refreshReportCard();
                }
                if (!state.pendingQuestionKey) setNotice('');
                return;
            }
            // 核对期间用户可能已切到别的 Thread：不要再为旧 Thread 订阅或
            // 渲染气泡，切回时 selectThread 会重新核对。
            if (state.activeThreadId !== threadId) return;
            if (run.status === 'waiting_for_user' && run.pending_interaction) {
                markRunUnverifiedFor(threadId, run.run_id, 'waiting_for_user');
                // 已由服务端权威状态确认等待现场：清掉断流/核对期间的
                // 顶部残留提示，避免「连接中断」与可作答的 Ask 卡同时出现。
                if (state.activeThreadId === threadId) {
                    setNotice('');
                    markConnectedFor(threadId);
                }
                setBusy(true);
                setStopAction(true);
                const resumeCursor = Math.max(0, Number(run.last_event_id) || 0);
                renderInteractionCard(run.run_id, run.pending_interaction, {
                    onAnswered: () => {
                        let keep = false;
                        let settled = false;
                        streamRun(run.run_id,
                                  persistedOutputEnds.get(String(run.run_id)) || 0,
                                  0, threadId, null, { afterEventId: resumeCursor })
                            .then(async (outcome) => {
                                settled = true;
                                if (state.activeThreadId === threadId) {
                                    endRunFor(threadId, run.run_id);
                                    setStopAction(false);
                                    await settleRunOutcome(threadId, outcome, null);
                                    // settleRunOutcome 失败分支已设错误提示；
                                    // 只在成功时清除挂起期间的等待提示。
                                    if (outcome.status !== 'error') setNotice('');
                                }
                            })
                            .catch(async (error) => {
                                if (error?.code === 'STREAM_DETACHED') { keep = true; return; }
                                const still = error?.code === 'STREAM_LOST_RUNNING'
                                    || error?.code === 'STREAM_LOST_WAITING'
                                    || error?.code === 'STREAM_LOST';
                                if (still) {
                                    keep = true;
                                    acceptStreamLoss(threadId, run.run_id, error);
                                } else if (state.activeThreadId === threadId) {
                                    preserveStreamingBubble({
                                        content: document.querySelector('#streaming-message .streaming-text'),
                                        hint: document.querySelector('#streaming-message .streaming-hint'),
                                    });
                                    try { await loadTranscript(threadId); } catch (_) { /* 尽力校准 */ }
                                    showCanonicalError(error);
                                }
                            })
                            .finally(() => {
                                if (keep) return;
                                if (!settled) endRunFor(threadId, run.run_id);
                                if (state.activeThreadId === threadId) {
                                    setStopAction(false);
                                    dismissInteractionCard();
                                    setBusy(false);
                                    elements.input.focus();
                                }
                            });
                    },
                    onStale: () => {
                        // 过期卡不保留本地执行占位；按服务端 active-run 重查，
                        // 仍在等待则重建原卡，已终态则释放。
                        setNotice('');
                        setBusy(false);
                        setStopAction(false);
                        dismissInteractionCard();
                        endRunFor(threadId, run.run_id);
                        recoverActiveRun(threadId, { force: true });
                    },
                });
                return;
            }
            // 从「未核实」再次核对时沿用原状态，不假装已重新连通。
            beginRunFor(threadId, run.run_id,
                        { reclaim: state.executionState === 'unverified' });
            setBusy(true);
            setNotice('');
            setStopAction(true);
            let keepRun = false;
            let settled = false;
            // 恢复订阅本身就是那条「有界权威核对」：它再断流时不再触发
            // 新一轮恢复，避免同一条链无限重试。
            state.reconciling = true;
            try {
                const outcome = await streamRun(
                    run.run_id, persistedOutputEnds.get(String(run.run_id)) || 0, 0, threadId);
                // 终态确认即释放守卫，呈现收尾不再占用「停止」入口。
                settled = true;
                if (state.activeThreadId === threadId) {
                    endRunFor(threadId, run.run_id);
                    setStopAction(false);
                    await settleRunOutcome(threadId, outcome, null);
                }
            } catch (error) {
                if (error?.code === 'STREAM_DETACHED') { keepRun = true; return; }
                const stillRunning = error?.code === 'STREAM_LOST_RUNNING'
                    || error?.code === 'STREAM_LOST_WAITING'
                    || error?.code === 'STREAM_LOST';
                if (stillRunning) {
                    keepRun = true;
                    acceptStreamLoss(threadId, run.run_id, error);
                } else if (state.activeThreadId === threadId) {
                    preserveStreamingBubble({
                        content: document.querySelector('#streaming-message .streaming-text'),
                        hint: document.querySelector('#streaming-message .streaming-hint'),
                    });
                    try { await loadTranscript(threadId); } catch (_) { /* 尽力校准 */ }
                    if (error?.code === 'STREAM_LOST') {
                        setNotice(userErrorText(error, '请求未能完成，请稍后重试。'), true);
                        setConnection('error', '状态未核实');
                    } else {
                        showCanonicalError(error);
                    }
                }
            } finally {
                if (state.activeThreadId === threadId) state.reconciling = false;
                if (keepRun) {
                    if (state.activeThreadId === threadId) elements.input.focus();
                    return;
                }
                if (!settled) endRunFor(threadId, run.run_id);
                if (state.activeThreadId === threadId) {
                    setStopAction(false);
                    dismissInteractionCard();
                    setBusy(false);
                    elements.input.focus();
                }
            }
        }

        async function sendMessage(rawValue, options = {}) {
            const text = rawValue.trim();
            if (!text) { window.__c71SendBlock = 'empty'; return; }
            if (state.pendingQuestion) {
                if (options.reportAction) return;
                window.__c71SendBlock = 'pending-question';
                const answered = await state.pendingQuestion.answer(text);
                if (answered && elements.input.value.trim() === text) clearInput();
                return;
            }
            /* 点击发送、Enter、双击共用同一守卫——提交中或运行中
               一律拒绝，不产生第二个 Run；IME 组合态在 keydown 里拦截。 */
            const guardKey = state.activeThreadId || 'pending';
            // 收尾串行化：假/真模型回复完成后，上一条 send 仍在做 transcript
            // 回读等收尾（submitting=true 窗口可达数百毫秒）。此时用户的
            // 显式动作（报告卡生成/更新）直接被守卫拒绝＝静默吞掉——正是
            // "必须不停点继续"的产品缺陷。排队等上一条完全结束后再发；
            // 运行中（state.running）仍然立即拒绝，不产生并发 Run。
            const prior = (window.C71Session.stateFor(c71.state, guardKey).sendChain) || null;
            const invocation = (async () => {
                if (prior) { try { await prior; } catch (_) { /* 前一条失败不阻断 */ } }
                if (options.reportAction && (state.activeThreadId !== guardKey || state.pendingQuestion)) return;
                const sessionState = window.C71Session.stateFor(c71.state, state.activeThreadId || guardKey);
                if (!window.C71Session.tryBeginSend(sessionState)) {
                    window.__c71SendBlock = 'guard:' + JSON.stringify({
                        running: sessionState.running, submitting: sessionState.submitting});
                    return;
                }
                window.__c71SendBlock = null;
                if (text.length > MAX_INPUT_LENGTH) {
                    window.C71Session.endSend(sessionState);
                    setNotice(`单次消息不能超过 ${MAX_INPUT_LENGTH} 个字符。`, true);
                    return;
                }
                try {
                    await dispatchMessage(text, options);
                } finally {
                    window.C71Session.endSend(sessionState);
                }
            })();
            const chain = invocation.then(() => {}, () => {});
            window.C71Session.stateFor(c71.state, guardKey).sendChain = chain;
            chain.then(() => {
                const entry = window.C71Session.stateFor(c71.state, guardKey);
                if (entry.sendChain === chain) entry.sendChain = null;
            });
            return invocation;
        }

        async function dispatchMessage(text, options) {
            setBusy(true);
            setNotice('');
            let threadId = state.activeThreadId;
            let runId = null;
            let keepRun = false;
            let settled = false;
            let preRunBubble = null;
            try {
                threadId = state.activeThreadId || await createThread();
                // 本次发送的 Thread 是选择权的最终声明：初始化/建线程的
                // 旧异步选择不得在稍后把 activeThreadId/URL 覆盖回旧会话。
                claimThread(threadId);
                elements.input.disabled = false;
                if (!options.reportAction) clearInput();
                // 先回读既有 Transcript，再把本条消息乐观插到末尾——顺序
                // 不能反，否则 loadTranscript 的 replaceChildren 会把它清掉。
                await loadTranscript(threadId);
                appendPendingUserMessage(text);
                // POST /runs 尚未返回期间也给出「正在回复」等待反馈；
                // 拿到 run_id 后同一气泡交给 streamRun 继续接增量，不重建。
                preRunBubble = appendStreamingBubble();
                const body = { user_input: text };
                /* 报告卡「更新攻略」走 typed action——服务端建操作，
                   前端不注入"保存/不要保存"之类的流程文字。 */
                if (options.reportAction) body.report_action = options.reportAction;
                const response = await canonicalRequest(`/threads/${encodeURIComponent(threadId)}/runs`, {
                    method: 'POST', body: JSON.stringify(body),
                });
                const run = await response.json();
                runId = run.run_id;
                beginRunFor(threadId, runId);
                setStopAction(true);
                if (options.reportAction) refreshReportCard(threadId);
                const outcome = await streamRun(runId, 0, 0, threadId, preRunBubble);
                preRunBubble = null;
                // Run 已终结（终态帧或权威核对）：执行守卫先于呈现收尾释放，
                // 避免「正文已出、按钮仍可停止」的中间态。
                settled = true;
                if (state.activeThreadId === threadId) {
                    endRunFor(threadId, runId);
                    setStopAction(false);
                    await settleRunOutcome(threadId, outcome, options.reportAction ? null : text);
                    if (outcome.status === 'error') await loadThreads();
                }
            } catch (error) {
                if (error?.code === 'STREAM_DETACHED') { keepRun = true; return; }
                const stillRunning = error?.code === 'STREAM_LOST_RUNNING'
                    || error?.code === 'STREAM_LOST_WAITING'
                    || error?.code === 'STREAM_LOST';
                if (stillRunning) {
                    // 订阅结束不等于 Run 结束：保留所属 Run、发送守卫和
                    // 停止入口；运行中/未核实只提示刷新核对，不宣告失败。
                    keepRun = true;
                    if (runId) acceptStreamLoss(threadId, runId, error);
                } else if (state.activeThreadId === threadId) {
                    removeStreamingBubble();
                    // 尽力校准：Run 可能已完成或已失败，Transcript 是唯一正文真相。
                    try { await loadTranscript(threadId); } catch (_) { /* 保留错误提示 */ }
                    if (error?.code === 'STREAM_LOST') {
                        setNotice(userErrorText(error, '请求未能完成，请稍后重试。'), true);
                        setConnection('error', '状态未核实');
                    } else if (options.reportAction && error?.code === 'PLAN_REVISION_CONFLICT') {
                        await window.HeritagePlanningDraft?.sync(threadId);
                        if (state.activeThreadId === threadId) setNotice(userErrorText(error, '请求未能完成，请稍后重试。'), true);
                    } else {
                        showCanonicalError(error);
                    }
                }
                // 重试回填只在服务端明确失败（SSE error 帧，settleRunOutcome
                // 内）进行；此处可能是流中断而 Run 实际完成，不回填避免误导。
            } finally {
                if (keepRun) {
                    if (state.activeThreadId === threadId) elements.input.focus();
                    return;
                }
                if (runId && !settled) endRunFor(threadId, runId);
                else if (!runId && state.activeThreadId === threadId) setBusy(false);
                if (state.activeThreadId === threadId) {
                    setStopAction(false);
                    dismissInteractionCard();
                    state.cancelling = false;
                    elements.input.disabled = false;
                    if (!settled) renderCurrentReportCard(threadId);
                    elements.input.focus();
                }
            }
        }

        // 输入草稿按 Thread 持久化：切会话/刷新不丢字；发送成功或清空时清除。
        function storageOwnerKey() {
            try {
                const raw = window.localStorage.getItem('user');
                if (!raw) return 'anon';
                const user = JSON.parse(raw) || {};
                const id = user.id ?? user.username;
                return id == null || id === '' ? 'anon' : String(id);
            } catch (_) { return 'anon'; }
        }
        function inputDraftKey(threadId) {
            return 'heritage-workbench-input-draft:' + storageOwnerKey()
                + ':' + (threadId || '__new__');
        }
        function writeInputDraft(threadId, text) {
            try {
                const key = inputDraftKey(threadId);
                if (text) localStorage.setItem(key, String(text));
                else localStorage.removeItem(key);
            } catch (_) { /* 存储不可用时仅保留内存态 */ }
        }
        function readInputDraft(threadId) {
            try { return localStorage.getItem(inputDraftKey(threadId)) || ''; }
            catch (_) { return ''; }
        }
        function restoreInputDraft(threadId) {
            const text = readInputDraft(threadId);
            elements.input.value = text;
            elements.inputCount.textContent = `${text.length} / ${MAX_INPUT_LENGTH}`;
            autosizeInput();
        }
        // 阅读位置按 Thread 保存：上翻阅读后切回/刷新仍停在原处；贴底则
        // 恢复时继续跟随最新消息。
        function scrollPositionKey(threadId) {
            return 'heritage-workbench-scroll:' + (threadId || '__new__');
        }
        function saveScrollPosition(threadId) {
            if (!threadId || !elements.messageList) return;
            try {
                const driver = scrollDriver();
                localStorage.setItem(scrollPositionKey(threadId), JSON.stringify({
                    top: Math.max(0, Math.round(driver.top())),
                    atBottom: messageListNearBottom(),
                }));
            } catch (_) { /* 存储不可用不阻断阅读 */ }
        }
        let scrollSaveTimer = null;
        function scheduleSaveScrollPosition(threadId) {
            if (!threadId) return;
            if (scrollSaveTimer) clearTimeout(scrollSaveTimer);
            scrollSaveTimer = setTimeout(() => {
                scrollSaveTimer = null;
                saveScrollPosition(threadId);
            }, 160);
        }
        function readScrollPosition(threadId) {
            if (!threadId) return null;
            try {
                const saved = JSON.parse(localStorage.getItem(scrollPositionKey(threadId)) || 'null');
                if (!saved || typeof saved !== 'object') return null;
                const top = Number(saved.top);
                if (!Number.isFinite(top) || top < 0) return null;
                return { top, atBottom: saved.atBottom === true };
            } catch (_) {
                return null;
            }
        }
        // 输入区自增高：单行起、随输入增高，到 INPUT_MAX_HEIGHT 后容器内滚动。
        function autosizeInput() {
            if (!elements.input) return;
            // 待答期间主输入框 display:none：隐藏态量不到真实宽度，写高度
            // 会把多行草稿压成 0；等 dismissInteractionCard 重新显示后再算。
            if (elements.input.offsetParent === null) {
                elements.input.style.height = '';
                return;
            }
            elements.input.style.height = 'auto';
            elements.input.style.height = `${Math.min(elements.input.scrollHeight, INPUT_MAX_HEIGHT)}px`;
        }
        // 发送/接管后清空的统一出口：计数与高度一起归位，避免留下一个撑高的空框。
        function clearInput() {
            elements.input.value = '';
            writeInputDraft(state.activeThreadId, '');
            elements.inputCount.textContent = `0 / ${MAX_INPUT_LENGTH}`;
            autosizeInput();
        }
        elements.messageList?.addEventListener('scroll', () => {
            updateScrollToBottomButton();
            if (state.transcriptThreadId === state.activeThreadId) {
                scheduleSaveScrollPosition(state.activeThreadId);
            }
        }, { passive: true });
        window.addEventListener('scroll', () => {
            if (!isNarrowLayout()) return;
            updateScrollToBottomButton();
            if (state.transcriptThreadId === state.activeThreadId) {
                scheduleSaveScrollPosition(state.activeThreadId);
            }
        }, { passive: true });
        elements.scrollToBottom?.addEventListener('click', jumpMessagesToBottom);
        window.addEventListener('resize', updateScrollToBottomButton);
        elements.input.addEventListener('input', () => {
            writeInputDraft(state.activeThreadId, elements.input.value);
            elements.inputCount.textContent = `${elements.input.value.length} / ${MAX_INPUT_LENGTH}`;
            autosizeInput();
        });
        elements.input.addEventListener('keydown', (event) => {
            if (event.key === 'Enter' && !event.shiftKey && !event.isComposing) {
                event.preventDefault();
                elements.form.requestSubmit();
            }
        });
        /* 侧栏收起/展开：收起为 72px 图标条。收起态的
           三个图标分别对应展开后的「新建对话 / 历史对话 / 我的规划」，
           后两个顺手把侧栏展回去——否则点了图标也看不到内容。 */
        function setSidebarCollapsed(collapsed) {
            if (!elements.root || !elements.sidebarToggle) return;
            elements.root.classList.toggle('is-sidebar-collapsed', collapsed);
            elements.sidebarToggle.setAttribute('aria-expanded', String(!collapsed));
            elements.sidebarToggle.title = collapsed ? '展开侧边栏' : '收起侧边栏';
            elements.sidebarToggle.setAttribute('aria-label', elements.sidebarToggle.title);
            elements.railThreads?.setAttribute('aria-expanded', String(!collapsed));
            const icon = document.createElement('i');
            icon.className = collapsed ? 'fa-solid fa-angles-right' : 'fa-solid fa-angles-left';
            icon.setAttribute('aria-hidden', 'true');
            elements.sidebarToggle.replaceChildren(icon);
            // 轨道变化会改变对话列可用宽度：重新钳制报告宽度与把手 ARIA，
            // 防止展开侧栏后把对话列挤到只剩一条缝。
            if (preferredWidth !== null) applyReportWidth(preferredWidth, false);
            else syncResizerAria();
        }

        elements.sidebarToggle?.addEventListener('click', () => {
            setSidebarCollapsed(!elements.root.classList.contains('is-sidebar-collapsed'));
        });
        elements.railNew?.addEventListener('click', () => { elements.newThread.click(); });
        elements.railThreads?.addEventListener('click', () => { setSidebarCollapsed(false); });
        elements.railReports?.addEventListener('click', () => { openReportList(); });
        elements.reportsEntry?.addEventListener('click', () => { openReportList(); });

        /* ── 我的规划与报告查看（三态）─────────
           右侧整幅面板：规划快照（工作稿出现时自动掀开）/ 我的规划列表 /
           报告正文三态互斥切换。「我的规划」入口（侧栏、rail、快照头部
           链接）始终打开列表——列表是跨 Thread 的已保存规划全集，不随
           当前会话有无草稿而落到快照。报告正文用同源 iframe
           （sandbox="allow-scripts"，只放行报告自身脚本）以整幅高度呈现
           ——原先嵌在 292px 侧栏里的 420px 预览既小又常因
           loading="lazy" 不进入视口而根本不加载。快照渲染与轮询委托给
           规划模块（数据同源）；面板隐藏/切走即停。视图与报告的来源
           Thread 一起记录：返回按来源走，跨 Thread 旧报告随 Thread
           切换失效（见 resetReportPanelForThreadSwitch）。 */
        function isNarrowReportViewport() {
            return !!(window.matchMedia && window.matchMedia('(max-width: 820px)').matches);
        }

        function isReportOverlayViewport() {
            return !!(window.matchMedia && window.matchMedia('(max-width: 1180px)').matches);
        }

        /* 只有宽桌面才自动掀开右栏；中等宽度右栏是抽屉浮层，窄屏是整屏
           阅读层，自动打开会遮挡正在进行的对话。用户可随时手动打开。 */
        function reportPanelAutoOpenAllowed() {
            return !window.matchMedia || window.matchMedia('(min-width: 1181px)').matches;
        }

        function setReportPanelOpen(open, { restoreFocus = true } = {}) {
            if (!elements.reportPanel) return;
            const narrow = isNarrowReportViewport();
            const wasOpen = !elements.reportPanel.hidden;
            elements.reportPanel.hidden = !open;
            elements.root?.classList.toggle('is-report-open', open);
            document.body.classList.toggle('report-panel-open', !!open && narrow);
            /* 头部的右栏开关与面板同源：容器被隐藏时按钮会随之不可见，
               但读屏仍能读到状态，故显隐两处都要写 aria-expanded。 */
            elements.reportPanelToggle?.setAttribute(
                'aria-expanded', open ? 'true' : 'false');
            if (open) {
                if (!wasOpen) {
                    const active = document.activeElement;
                    state.reportPanelReturnFocus = active
                        && active !== document.body && active !== document.documentElement
                        ? active : null;
                }
                if (isReportOverlayViewport() && !wasOpen) {
                    window.requestAnimationFrame(() => {
                        if (!elements.reportPanel.hidden) {
                            elements.reportPanelClose?.focus({ preventScroll: true });
                        }
                    });
                }
                syncResizerAria();
            } else {
                const restore = restoreFocus ? state.reportPanelReturnFocus : null;
                state.reportPanelReturnFocus = null;
                if (restore?.isConnected) restore.focus({ preventScroll: true });
                else if (restoreFocus && elements.reportPanelToggle?.isConnected) {
                    elements.reportPanelToggle.focus({ preventScroll: true });
                }
            }
        }

        function closeReportPanel({ restoreFocus = true } = {}) {
            if (!elements.reportPanel || elements.reportPanel.hidden) return;
            clearReportDownload();
            clearReportFrameLoad();
            setReportPanelOpen(false, { restoreFocus });
            window.HeritagePlanningDraft?.setSnapshotActive?.(false);
        }

        /* ── 报告面板宽度可拖动──────────────────────────
           报告在 42vw 的窄栏里读正文费劲、拖宽了又挤对话。这里把宽度
           写进根节点的 --report-panel-width，CSS 侧 grid 直接消费。
           上界按「给对话列至少留 420px」反推——拉到那里就停手，不至于
           把对话列压没。宽度存 localStorage：只是界面偏好，不含行程
           内容（报告正文一律不落盘，见 planning-reports.js 头注）。 */
        const RESIZER_MIN = 340;
        const RESIZER_CHAT_MIN = 420;
        const RESIZER_MAX = 1200;
        const RESIZER_STEP = 32;
        const RESIZER_STORE_KEY = 'heritage.reportPanelWidth';

        function readStoredWidth() {
            try {
                const value = Number.parseInt(
                    window.localStorage.getItem(RESIZER_STORE_KEY), 10);
                return Number.isFinite(value) ? value : null;
            } catch (error) {
                return null;   /* 隐私模式/存储不可用：用默认值即可 */
            }
        }

        function maxReportWidth() {
            const sidebar = elements.root?.classList.contains(
                'is-sidebar-collapsed') ? 72 : 292;
            return Math.max(RESIZER_MIN, Math.min(
                RESIZER_MAX,
                window.innerWidth - sidebar - RESIZER_CHAT_MIN,
            ));
        }

        /* 用户**偏好**的宽度；null = 未设置，跟随 CSS 默认（42vw）。
         * 与「当前实际宽度」必须分开记：窄视口下实际宽度会被上界钳小，
         * 若把钳制结果当成新偏好写回，窗口拉大后面板就永久卡在最窄处。 */
        let preferredWidth = null;

        function applyReportWidth(px, persist) {
            const capped = Math.round(
                Math.min(Math.max(px, RESIZER_MIN), maxReportWidth()));
            elements.root?.style.setProperty(
                '--report-panel-width', capped + 'px');
            if (persist) {
                preferredWidth = capped;
                try {
                    window.localStorage.setItem(
                        RESIZER_STORE_KEY, String(capped));
                } catch (error) { /* 存不下就只在本页生效，不报错 */ }
            }
            syncResizerAria(capped);
        }

        function currentReportWidth() {
            if (!elements.reportPanel || elements.reportPanel.hidden) {
                return null;   /* 面板不可见时量不到真实宽度，别拿 0 当宽度 */
            }
            return elements.reportPanel.getBoundingClientRect().width;
        }

        function clearReportWidth() {
            preferredWidth = null;
            elements.root?.style.removeProperty('--report-panel-width');
            try { window.localStorage.removeItem(RESIZER_STORE_KEY); }
            catch (error) { /* 同上 */ }
            syncResizerAria();
        }

        function syncResizerAria(known) {
            if (!elements.resizer) return;
            const width = known ?? currentReportWidth();
            if (width === null) return;
            elements.resizer.setAttribute(
                'aria-valuenow', String(Math.round(width)));
            elements.resizer.setAttribute(
                'aria-valuemax', String(maxReportWidth()));
        }

        function initResizer() {
            if (!elements.resizer || !elements.root) return;
            /* 只在**存过**偏好时写死宽度。没存过就一个字都不写——让 CSS
               的 42vw 继续生效。此处若去量「当前宽度」求默认值，页面初始化
               那一刻面板还是 hidden，量到 0 会被钳到 340px 下限，于是从没
               拖过的用户第一次打开看到的是最窄的面板。 */
            const stored = readStoredWidth();
            if (stored) applyReportWidth(stored, false);
            preferredWidth = stored;
            syncResizerAria();

            let dragging = false;
            elements.resizer.addEventListener('pointerdown', (event) => {
                if (event.button !== 0) return;
                dragging = true;
                elements.resizer.classList.add('is-dragging');
                document.body.classList.add('is-resizing');
                elements.resizer.setPointerCapture?.(event.pointerId);
                event.preventDefault();
            });
            elements.resizer.addEventListener('pointermove', (event) => {
                if (!dragging) return;
                /* 面板右缘贴视口右边，故宽度 = 视口宽 − 指针 x。 */
                applyReportWidth(window.innerWidth - event.clientX, false);
            });
            const stop = (event) => {
                if (!dragging) return;
                dragging = false;
                elements.resizer.classList.remove('is-dragging');
                document.body.classList.remove('is-resizing');
                elements.resizer.releasePointerCapture?.(event.pointerId);
                applyReportWidth(currentReportWidth() ?? 0, true);
            };
            elements.resizer.addEventListener('pointerup', stop);
            elements.resizer.addEventListener('pointercancel', stop);
            elements.resizer.addEventListener('dblclick', clearReportWidth);
            /* 键盘可达：纯拖动的把手对键盘用户等于不存在。 */
            elements.resizer.addEventListener('keydown', (event) => {
                if (event.key === 'Home') {
                    event.preventDefault();
                    clearReportWidth();
                    return;
                }
                if (event.key !== 'ArrowLeft' && event.key !== 'ArrowRight') {
                    return;
                }
                const width = currentReportWidth();
                if (width === null) return;   /* 面板没开，按键无意义 */
                event.preventDefault();
                /* 把手在面板**左**缘：← 把把手左移＝面板变宽，→ 反之。 */
                const delta = event.key === 'ArrowLeft'
                    ? RESIZER_STEP : -RESIZER_STEP;
                applyReportWidth(width + delta, true);
            });
            /* 视口变化：**按偏好**重新钳制，而不是拿当前（可能已被钳小）
               的宽度当新基准。否则窗口缩小一次就把最小值固化成偏好，
               拉大后面板再也回不去——这条是实测踩出来的。 */
            window.addEventListener('resize', () => {
                if (preferredWidth !== null) {
                    applyReportWidth(preferredWidth, false);
                } else {
                    syncResizerAria();
                }
            });
        }

        var disposeReportDownload = null;
        var reportFrameTimer = null;
        function clearReportDownload() {
            if (disposeReportDownload) disposeReportDownload();
            disposeReportDownload = null;
        }
        function setReportFrameState(kind, message) {
            const box = elements.reportFrameState;
            if (!box) return;
            if (!kind) {
                box.hidden = true;
                box.removeAttribute('data-state');
                if (elements.reportFrameMessage) elements.reportFrameMessage.textContent = '';
                return;
            }
            box.hidden = false;
            box.dataset.state = kind;
            if (elements.reportFrameMessage) elements.reportFrameMessage.textContent = message || '';
            if (elements.reportRetry) elements.reportRetry.hidden = kind !== 'error';
        }
        function clearReportFrameLoad() {
            state.reportFrameEpoch += 1;
            if (state.reportFrameController) {
                try { state.reportFrameController.abort(); } catch (_) { /* ignore */ }
                state.reportFrameController = null;
            }
            if (typeof state.reportFrameCleanup === 'function') {
                state.reportFrameCleanup();
                state.reportFrameCleanup = null;
            }
            if (reportFrameTimer) {
                clearTimeout(reportFrameTimer);
                reportFrameTimer = null;
            }
            setReportFrameState(null);
        }
        async function loadReportFrame(url) {
            clearReportFrameLoad();
            const epoch = state.reportFrameEpoch;
            setReportFrameState('loading', '正在加载报告…');
            if (!elements.reportPanelFrame) return;
            // 先清空旧报告画面，避免加载失败时错误提示下面仍显示上一份报告。
            elements.reportPanelFrame.src = 'about:blank';
            const controller = typeof AbortController !== 'undefined' ? new AbortController() : null;
            state.reportFrameController = controller;
            let timedOut = false;
            const abortTimer = controller ? setTimeout(() => {
                timedOut = true;
                controller.abort();
            }, 15000) : null;
            try {
                const response = await fetch(url, {
                    credentials: 'include', cache: 'no-store',
                    signal: controller ? controller.signal : undefined,
                });
                if (epoch !== state.reportFrameEpoch) return;
                if (!response.ok) {
                    try { await response.body?.cancel?.(); } catch (_) { /* ignore */ }
                    setReportFrameState('error', `报告加载失败（${response.status}），请重试。`);
                    return;
                }
                try { await response.body?.cancel?.(); } catch (_) { /* ignore */ }
            } catch (_) {
                if (epoch !== state.reportFrameEpoch) return;
                setReportFrameState('error',
                    timedOut ? '报告加载超时，请重试。' : '报告加载失败，请重试。');
                return;
            } finally {
                if (abortTimer) clearTimeout(abortTimer);
                if (state.reportFrameController === controller) state.reportFrameController = null;
            }
            if (epoch !== state.reportFrameEpoch) return;
            const frame = elements.reportPanelFrame;
            const cleanup = () => {
                frame.removeEventListener('load', onLoad);
                frame.removeEventListener('error', onError);
                if (state.reportFrameCleanup === cleanup) state.reportFrameCleanup = null;
            };
            const onLoad = () => {
                cleanup();
                if (epoch !== state.reportFrameEpoch) return;
                if (reportFrameTimer) {
                    clearTimeout(reportFrameTimer);
                    reportFrameTimer = null;
                }
                setReportFrameState(null);
            };
            const onError = () => {
                cleanup();
                if (epoch !== state.reportFrameEpoch) return;
                if (reportFrameTimer) {
                    clearTimeout(reportFrameTimer);
                    reportFrameTimer = null;
                }
                setReportFrameState('error', '报告加载失败，请重试。');
            };
            // 每次导航单独绑定一次性 load/error：旧导航（about:blank 或上一份
            // 报告）迟到的 load 事件不会提前清掉本次加载的等待/错误态。
            state.reportFrameCleanup = cleanup;
            frame.addEventListener('load', onLoad);
            frame.addEventListener('error', onError);
            frame.src = url;
            reportFrameTimer = setTimeout(() => {
                reportFrameTimer = null;
                if (epoch !== state.reportFrameEpoch) return;
                setReportFrameState('error', '报告加载超时，请重试。');
            }, 15000);
        }
        /* 头部互跳按钮：快照态显示「我的规划列表」；列表态且当前会话有
           草稿时显示「当前会话规划」，让用户主动进入规划快照，而不是只能
           等 Agent 生成工作稿时自动掀开。 */
        function syncReportPanelNav() {
            const hasDraft = !!window.HeritagePlanningDraft?.hasDraft?.();
            const view = state.reportPanelView;
            if (elements.reportPanelListLink) {
                elements.reportPanelListLink.hidden = view !== 'snapshot';
            }
            if (elements.reportPanelSnapshotLink) {
                elements.reportPanelSnapshotLink.hidden = !(view === 'list' && hasDraft);
            }
        }

        function showSnapshot() {
            clearReportDownload();
            clearReportFrameLoad();
            if (!elements.reportPanelSnapshot) { showReportList(); return; }
            elements.reportPanelViewer.hidden = true;
            if (elements.reportPanelList) elements.reportPanelList.hidden = true;
            elements.reportPanelSnapshot.hidden = false;
            if (elements.reportPanelTitle) elements.reportPanelTitle.textContent = '我的旅行规划';
            if (elements.reportPanelFrame) elements.reportPanelFrame.removeAttribute('src');
            state.reportPanelView = 'snapshot';
            syncReportPanelNav();
            window.HeritagePlanningDraft?.setSnapshotActive?.(true);
        }

        function showReportList() {
            clearReportDownload();
            clearReportFrameLoad();
            if (!elements.reportPanelViewer) return;
            elements.reportPanelViewer.hidden = true;
            if (elements.reportPanelSnapshot) elements.reportPanelSnapshot.hidden = true;
            window.HeritagePlanningDraft?.setSnapshotActive?.(false);
            if (elements.reportPanelList) elements.reportPanelList.hidden = false;
            if (elements.reportPanelTitle) elements.reportPanelTitle.textContent = '我的规划';
            if (elements.reportPanelFrame) elements.reportPanelFrame.removeAttribute('src');
            state.reportPanelView = 'list';
            syncReportPanelNav();
        }

        /* 「我的规划」入口：始终打开列表（跨 Thread 全集），随后刷新数据。 */
        function openReportList() {
            setReportPanelOpen(true);
            showReportList();
            window.PlanningReports?.refresh();
        }

        function openReport(url, title) {
            if (!elements.reportPanelFrame) return false;
            if (!/^\/api\/v1\/artifacts\/[^/?#]+\/content$/.test(url)) return false;
            clearReportDownload();
            if (/^\/api\/v1\/artifacts\//.test(url)) {
                disposeReportDownload = window.HeritageReportDownload?.bind(elements.reportPanelFrame, url, title);
            }
            // 记录来源视图与 Thread：面板当时落在快照态则返回快照，其余
            // （列表态/面板未开）返回列表；返回与重开都不得跨 Thread。
            const from = state.reportPanelView === 'report' && state.reportPanelReport
                ? state.reportPanelReport.from
                : state.reportPanelView === 'snapshot' ? 'snapshot' : 'list';
            setReportPanelOpen(true);
            if (elements.reportPanelSnapshot) elements.reportPanelSnapshot.hidden = true;
            window.HeritagePlanningDraft?.setSnapshotActive?.(false);
            if (elements.reportPanelTitle) {
                elements.reportPanelTitle.textContent = title || '行程报告';
            }
            if (elements.reportPanelList) elements.reportPanelList.hidden = true;
            if (elements.reportPanelViewer) elements.reportPanelViewer.hidden = false;
            state.reportPanelView = 'report';
            state.reportPanelReport = {
                url, title: title || '',
                threadId: state.activeThreadId, from,
            };
            loadReportFrame(url);
            syncReportPanelNav();
            return true;
        }

        /* Thread 切换清理：上一 Thread 的报告阅读态与报告卡数据一律失效
           ——返回/重开不得读出别的会话的报告。面板开着且正显示旧报告时
           落回跨 Thread 的「我的规划」列表；snapshot/list 视图保持原样
           （快照由 selectThread 的草稿同步与条件关闭处理，列表本就跨
           Thread）。由 claimThread 在 Thread 真正变化时调用。 */
        function resetReportPanelForThreadSwitch() {
            state.reportPanelReport = null;
            state.reportOperation = null;
            state.reportOperationThreadId = null;
            if (state.reportPanelView === 'report') {
                clearReportDownload();
                clearReportFrameLoad();
                if (elements.reportPanel && !elements.reportPanel.hidden) {
                    showReportList();
                } else {
                    state.reportPanelView = null;
                }
            }
            syncReportPanelNav();
        }

        /* 报告查看器的返回：按打开时的来源视图走——从快照进入且报告仍
           属当前会话（草稿还在）→ 回快照；否则回「我的规划」列表。 */
        function closeReportViewer() {
            const report = state.reportPanelReport;
            if (report && report.from === 'snapshot'
                    && report.threadId === state.activeThreadId
                    && window.HeritagePlanningDraft?.hasDraft?.()
                    && elements.reportPanelSnapshot) {
                showSnapshot();
                return;
            }
            showReportList();
        }

        /* 纯决策：头部开关重开面板时的目标视图。报告只在来源 Thread 仍
           为当前会话时恢复；快照需要当前 Thread 仍有草稿；其余落到列表。
           单测直接抽取本函数。 */
        function reopenReportPanelTarget(view, report, currentThreadId, hasDraft) {
            if (view === 'report') {
                return report && report.threadId === currentThreadId
                    ? 'report' : 'list';
            }
            if (view === 'snapshot') return hasDraft ? 'snapshot' : 'list';
            return 'list';
        }

        function reopenLastReportPanel() {
            const target = reopenReportPanelTarget(
                state.reportPanelView, state.reportPanelReport,
                state.activeThreadId,
                !!window.HeritagePlanningDraft?.hasDraft?.());
            if (target === 'report' && state.reportPanelReport) {
                if (openReport(state.reportPanelReport.url, state.reportPanelReport.title)) return;
            }
            if (target === 'snapshot') {
                setReportPanelOpen(true);
                showSnapshot();
                return;
            }
            openReportList();
        }

        elements.reportPanelClose?.addEventListener('click', () => { closeReportPanel(); });
        elements.reportPanelBack?.addEventListener('click', () => { closeReportViewer(); });
        elements.reportRetry?.addEventListener('click', () => {
            const report = state.reportPanelReport;
            if (report?.url) openReport(report.url, report.title);
        });
        document.addEventListener('keydown', (event) => {
            if (event.key !== 'Escape') return;
            if (!elements.reportPanel || elements.reportPanel.hidden) return;
            event.preventDefault();
            closeReportPanel();
        });
        elements.reportPanel?.addEventListener('keydown', (event) => {
            if (event.key !== 'Tab') return;
            const focusable = Array.from(elements.reportPanel.querySelectorAll(
                'button:not([disabled]), [href], input:not([disabled]), '
                + 'select:not([disabled]), textarea:not([disabled]), iframe, '
                + '[tabindex]:not([tabindex="-1"])'))
                .filter((node) => !node.hidden && node.getClientRects().length);
            if (!focusable.length) return;
            const first = focusable[0];
            const last = focusable[focusable.length - 1];
            if (event.shiftKey && document.activeElement === first) {
                event.preventDefault();
                last.focus();
            } else if (!event.shiftKey && document.activeElement === last) {
                event.preventDefault();
                first.focus();
            }
        });
        elements.reportPanelListLink?.addEventListener('click', () => {
            showReportList();
            window.PlanningReports?.refresh();
        });
        elements.reportPanelSnapshotLink?.addEventListener('click', () => {
            setReportPanelOpen(true);
            showSnapshot();
        });
        /* 头部右栏开关：同一按钮开/关。开走 reopenLastReportPanel——
           按 Thread 恢复关闭前的视图（报告/快照），无有效来源时落到
           「我的规划」列表；关与面板自带关闭键同路，顺带停掉快照轮询。 */
        elements.reportPanelToggle?.addEventListener('click', () => {
            if (elements.reportPanel && !elements.reportPanel.hidden) {
                closeReportPanel();
                return;
            }
            reopenLastReportPanel();
        });
        initResizer();

        /* 供 planning-reports.js / planning-draft.js 打开报告；页面无面板
           （理论上不会发生）时返回 false，调用方回退为新标签打开。 */
        window.WorkbenchReportPanel = {
            open: openReport, openList: openReportList,
            /* 候选行程生成完成时由规划模块直接掀开面板落在快照态：候选
               明细只在右栏，不打开就等于看不见。 */
            openSnapshot: function () {
                if (!elements.reportPanel || !reportPanelAutoOpenAllowed()) return false;
                setReportPanelOpen(true);
                showSnapshot();
                return true;
            },
            isOpen: () => !!(elements.reportPanel && !elements.reportPanel.hidden),
        };

        elements.form.addEventListener('submit', (event) => {
            event.preventDefault();
            // 停止态下这个按钮是「取消当前生成」，不提交（点击已由下面的
            // click 拦截 preventDefault，这里是二重兜底：回车提交也不误发）。
            if (state.sendMode !== 'send') return;
            const text = elements.input.value;
            // 入口即读即清：双击/回车连击不会把同一段文本读两次；
            // 失败回填由 settleRunOutcome 的 retry 路径负责。
            clearInput();
            sendMessage(text);
        });
        elements.newThread.addEventListener('click', async () => {
            // 与切换会话同一守卫；新建不会取消原会话的后台执行。
            if (!window.C71Session.canSwitch(runEntry())) {
                setNotice('当前会话仍有一条正在执行的回复；可等待完成或先停止，再新建会话。', true);
                return;
            }
            try { await createThread(); elements.input.focus(); }
            catch (error) { showCanonicalError(error); }
        });
        elements.refreshThreads.addEventListener('click', async () => {
            try { await loadThreads(); }
            catch (error) { showCanonicalError(error); }
        });
        elements.loadMoreThreads?.addEventListener('click', () => {
            loadThreads({ append: true }).catch(showCanonicalError);
        });
        // 同一个发送键：停止态下点击走取消，并阻止它提交表单。
        elements.send.addEventListener('click', (event) => {
            if (state.sendMode !== 'stop') return;
            event.preventDefault();
            cancelActiveRun();
        });
        // 「开始规划」：走规划模块既有的幂等 create-or-get
        // 建草稿；成功即固定操作条出现、收藏问答卡入流，不新增端点。
        // 欢迎卡入口与底部 chip 共用同一路径。
        document.querySelectorAll('.suggestion').forEach((button) => button.addEventListener('click', () => {
            elements.input.value = button.dataset.prompt || '';
            elements.input.dispatchEvent(new Event('input'));
            elements.input.focus();
        }));

        // 规划草稿面板：绑定到当前 Thread（由 selectThread 触发 sync 加载；
        // autoLoad:false 避免在 Thread 未定时按"最近草稿"误选）。
        window.HeritagePlanningDraft?.init(
            document.querySelectorAll('[data-ph-plan-panel="1"]'),
            {
                autoLoad: false,
                getThreadId: () => state.activeThreadId,
                isBusy: () => reportActionsBusy(),
            },
        );
        // 右栏规划快照：渲染委托给规划模块（数据同源），
        // 显隐与轮询启停由本模块的三态切换驱动。
        window.HeritagePlanningDraft?.bindSnapshot?.(elements.reportPanelSnapshot);
        window.HeritagePlanningDraft?.onDraftChange?.(info => {
            if (info.threadId === state.activeThreadId) {
                renderCurrentReportCard(info.threadId);
                syncReportPanelNav();
            }
        });
        window.HeritagePlanningDraft?.onReportRequest?.(async ({ threadId, text, reportAction }) => {
            if (state.running || state.pendingQuestion) throw new Error('请先完成当前对话，再制作攻略。');
            if (state.activeThreadId !== threadId) throw new Error('会话已切换，请重试。');
            await sendMessage(text, { reportAction });
        });
        async function initialize() {
            try {
                await loadThreads();
                // 用户在初始化探测期间已经建线程/选了会话：初始选择必须
                // 让位，否则它会在稍后把 URL/activeThreadId 覆盖回旧线程。
                if (state.activeThreadId) return;
                const requested = new URL(window.location.href).searchParams.get('thread');
                // 入口语义：
                // - 显式 ?thread=（且确实存在）→ 打开该会话（刷新恢复同路径）；
                // - 未指定 → **新会话空态**，不自动选中最近或待回答的旧会话；
                // 旧任务（含挂起交互）保留在历史列表里，点选历史即恢复。
                // 空态不立即创建数据库会话——首次发送时由 sendMessage 的
                // createThread 兜底；初始化异步返回不会覆盖刚选定的会话
                //（下方两处 activeThreadId 守卫）。
                let initialThread = state.threads.some((thread) => thread.thread_id === requested) ? requested : null;
                if (state.activeThreadId) return;
                if (initialThread) await selectThread(initialThread);
                else {
                    if (requested) updateUrl(null); // URL 带了已失效的 thread：清掉，避免"URL 有会话、页面是空态"
                    renderTranscript([]);
                    restoreInputDraft(null);
                    window.HeritagePlanningDraft?.sync(null);
                }
            } catch (error) {
                renderTranscript([]);
                elements.threadList.replaceChildren();
                const message = document.createElement('p');
                message.className = 'thread-empty';
                const requiresLogin = showCanonicalError(error);
                message.textContent = requiresLogin
                    ? '登录后可查看历史对话。'
                    : '暂时无法连接，请稍后重试。';
                elements.threadList.append(message);
                if (!requiresLogin) setConnection('error', '服务尚未连接');
                // 面板显示自身错误态（收藏/草稿读取失败文案），避免打开后全空白。
                window.HeritagePlanningDraft?.sync(null);
            }
        }
        // 窄屏默认收起侧栏为顶部紧凑工具条：单栏堆叠时完整侧栏会占掉首屏，
        // 输入区落在折叠线以下；用户仍可手动展开查看历史。
        if (window.matchMedia && window.matchMedia('(max-width: 820px)').matches) {
            setSidebarCollapsed(true);
        }
        initialize().finally(() => {
            // E2E/探针就绪标记：初始化流程（含线程载入/错误分支）走完才置位。
            document.documentElement.dataset.workbenchReady = '1';
        });

        // 测试诊断钩子（只读 + 手动触发一次卡片刷新；不承载业务状态）。
        window.__c71Debug = {
            activeThreadId: () => state.activeThreadId,
            running: () => state.running,
            activeRunId: () => state.activeRunId,
            executionState: () => state.executionState,
            sendMode: () => state.sendMode,
            // 断流核对是否仍在进行：只有核对落定后的状态才是可判定的现场。
            reconciling: () => !!state.reconciling,
            creatingThread: () => !!state.creatingThreadPromise,
            refreshReportCard,
            sendBlock: () => window.__c71SendBlock || null,
        };
    }

    document.addEventListener('DOMContentLoaded', setupWorkbench);
}());
