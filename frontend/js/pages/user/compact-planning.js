(function () {
    'use strict';
    // 个人中心简略对话（canonical /api/v1）：与工作台同为 EventSource
    // 受控流式（增量上屏 + lastEventId 去重 + 终态 Transcript 校准），
    // 支持取消与刷新恢复；Markdown 渲染与 agent-workbench.js 同一守卫。
    //
    // 本入口是纯对话——不绑定规划草稿面板，也没有「规划接管」分支。
    // 规划写入能力整体收敛到完整工作台（右上角 ↗ 进入，链接携带当前
    // Thread）。
    //
    // 与工作台的差异只在左侧历史栏的默认展开态：本入口默认收起（46px
    // 图标条），工作台默认展开。消息行、头像、输入区两侧同款。
    const api = '/api/v1';
    const STREAM_ERROR_LIMIT = 8;
    // 与 compact-planning.css 中 .planning-compact-composer textarea 的
    // max-height 保持一致：到顶后不再增高，改为容器内滚动。
    const INPUT_MAX_HEIGHT = 168;
    const conversationFormat = window.C71ConversationFormat;
    const formatTime = conversationFormat.formatTime;
    const rememberTranscriptOutputEnds = conversationFormat.rememberTranscriptOutputEnds;
    const skipPersistedDeltaPrefix = conversationFormat.skipPersistedDeltaPrefix;
    const formatThinkingDuration = conversationFormat.formatThinkingDuration;
    const fetchRunStatus = conversationFormat.createFetchRunStatus(request);
    const state = { threadId: null, running: false, activeRunId: null, executionState: null, answeredQuestions: new Set(), pendingQuestionKey: null, sendMode: 'send' };
    const sessionState = window.C71Session?.createSessionState
        ? window.C71Session.createSessionState() : null;
    let activeStreamBinding = null;
    let selectionEpoch = 0;
    function detachActiveStream() {
        if (!activeStreamBinding) return;
        const binding = activeStreamBinding;
        activeStreamBinding = null;
        binding.detach();
    }
    function isNarrowHistory() {
        return !!(window.matchMedia && window.matchMedia('(max-width: 820px)').matches);
    }
    function nearBottom(box, threshold = 96) {
        return !!box && box.scrollHeight - box.scrollTop - box.clientHeight < threshold;
    }
    function setHistoryExpanded(expanded) {
        const panel = $('planning-compact-history');
        if (!panel) return;
        panel.dataset.expanded = expanded ? '1' : '0';
        const toggle = $('planning-compact-history-toggle');
        if (toggle) {
            toggle.setAttribute('aria-expanded', String(expanded));
            toggle.title = expanded ? '收起历史对话' : '展开历史对话';
            toggle.setAttribute('aria-label', toggle.title);
        }
    }
    function entryFor(threadId) {
        return threadId && sessionState
            ? window.C71Session.stateFor(sessionState, threadId) : null;
    }
    function beginRunFor(threadId, runId, { reclaim = false } = {}) {
        if (reclaim) window.C71Session.reclaimRun(entryFor(threadId), runId);
        else window.C71Session.beginRun(entryFor(threadId), runId);
        if (state.threadId === threadId) {
            state.running = true;
            state.activeRunId = runId;
            // 断流后的再次核对不把「未核实」改写成「运行中」；连通后由流的
            // onOpen 转回（与完整工作台同一份状态语义）。
            if (!reclaim) state.executionState = 'running';
            state.setSendMode?.('stop');
        }
    }
    function markRunFor(threadId, runId, kind) {
        const entry = entryFor(threadId);
        if (kind === 'waiting_for_user') window.C71Session.markRunWaiting(entry, runId);
        else window.C71Session.markRunUnverified(entry, runId);
        if (state.threadId === threadId
                && (!runId || entry?.activeRunId === runId)) {
            state.running = true;
            state.activeRunId = runId || entry?.activeRunId || null;
            state.executionState = kind;
        }
    }
    function endRunFor(threadId, runId = null) {
        const entry = entryFor(threadId);
        if (entry && (!runId || entry.activeRunId === runId)) {
            window.C71Session.endRun(entry);
        }
        if (state.threadId === threadId
                && (!runId || state.activeRunId === runId)) {
            state.running = false;
            state.activeRunId = null;
            state.executionState = null;
        }
    }
    let transcriptThreadId = null;
    const persistedOutputEnds = new Map();
    const threads = { items: [], activeId: null };
    const $ = (id) => document.getElementById(id);
    const token = () => document.cookie.split(';').map(v => v.trim()).find(v => v.startsWith('csrftoken='))?.slice(10) || '';
    async function csrf() { if (token()) return token(); await fetch('/api/auth/csrf/', { credentials: 'include' }); return token(); }
    async function request(path, options = {}) {
        const headers = new Headers(options.headers || {});
        const method = (options.method || 'GET').toUpperCase();
        if (options.body) headers.set('Content-Type', 'application/json');
        if (!['GET', 'HEAD', 'OPTIONS'].includes(method)) {
            headers.set('X-CSRFToken', await csrf());
        }
        let r;
        try {
            r = await fetch(api + path, { ...options, headers, credentials: 'include' });
        } catch (_) {
            // 与工作台同口径：网络中断给中文兜底。
            throw new Error('暂时无法连接，请稍后重试。');
        }
        if (!r.ok) {
            let p = {}; try { p = await r.json(); } catch (_) {}
            // 未知/内部异常正文不回显（shared/notice-copy.js 统一把关）。
            const e = new Error(window.C71NoticeCopy
                ? window.C71NoticeCopy.fromPayload(p) : '请求未完成');
            e.code = p.code;
            throw e;
        }
        return r;
    }

    function userErrorText(error, fallback) {
        if (window.C71NoticeCopy && window.C71NoticeCopy.errorText) {
            return window.C71NoticeCopy.errorText(error, fallback || '请求未能完成，请稍后重试。');
        }
        return fallback || '请求未能完成，请稍后重试。';
    }

    // ── 输入区自增高：单行起，随输入增高，到上限后容器内滚动 ──────
    function autosizeInput() {
        const input = $('planning-compact-input');
        // 隐藏态（切到其它 tab）测得的 scrollHeight 为 0，会把高度压成 0；
        // 跳过，等 profile:sectionchange 派发后再测。
        if (!input || input.offsetParent === null) return;
        input.style.height = 'auto';
        input.style.height = `${Math.min(input.scrollHeight, INPUT_MAX_HEIGHT)}px`;
    }

    // ── 消息行：头像 + 正文（与工作台同一套结构）──────────────────
    function buildRow(role) {
        const row = document.createElement('div');
        row.className = `planning-compact-row is-${role}`;
        const avatar = document.createElement('span');
        avatar.className = `planning-compact-avatar is-${role}`;
        avatar.setAttribute('aria-hidden', 'true');
        if (role === 'assistant') {
            const icon = document.createElement('i');
            icon.className = 'fa-solid fa-landmark';
            avatar.append(icon);
        }
        // 用户头像不用图标：CSS 取 auth.js 发布的 --ph-user-avatar，
        // 无图时以 --ph-user-initial 回退首字母。
        const body = document.createElement('div');
        body.className = 'planning-compact-body';
        const bubble = document.createElement('div');
        bubble.className = `planning-compact-message ${role}`;
        body.append(bubble);
        row.append(avatar, body);
        return { row, bubble };
    }

    // assistant 正文与 agent-workbench.js 同一信任级别（canonical Transcript）
    // 与同一渲染守卫：marked 结果必经 Sanitizer 白名单净化（Sanitizer 缺失
    // 时降级纯文本），不做无守卫的 innerHTML。
    function add(role, text, isPending, liveOnly = false) {
        const box = $('planning-compact-messages');
        box.querySelector('.planning-compact-empty')?.remove();
        const { row, bubble } = buildRow(role);
        // 乐观回声标记：本地先显示、尚未经 Transcript 校准
        // 的用户消息，与工作台 .is-pending 同语义（样式降透明度）。
        if (isPending) row.classList.add('is-pending');
        // 交互卡作答的现场气泡（批量卡是合并文本，权威 Transcript 逐题一行）：
        // 权威渲染时丢弃，不能追加到末尾制造错序（与工作台 live-only 同型）。
        if (liveOnly) row.dataset.liveOnly = '1';
        row.dataset.transcriptRole = role;
        row.dataset.transcriptContent = text || '';
        // assistant 正文与 agent-workbench.js 同一渲染管线（        // AssistantMarkdown——中文修复、受控块组件、marked 结果必经
        // Sanitizer 白名单净化；依赖缺失时管线内部降级纯文本， ）。
        if (role === 'assistant' && window.AssistantMarkdown) {
            window.AssistantMarkdown.paint(bubble, text, { final: true });
        } else {
            bubble.textContent = text;
        }
        box.appendChild(row);
        box.scrollTop = box.scrollHeight;
    }

    function emptyStateNode() {
        const node = document.createElement('div');
        node.className = 'planning-compact-empty';
        const title = document.createElement('h4');
        title.textContent = '非遗智能规划';
        const intro = document.createElement('p');
        intro.textContent = '这里适合快速提问：非遗项目的来历与特色、地域文化，'
            + '以及值得一看的展演与去处。对话会自动保存，之后可从左侧历史里找回。';
        const tip = document.createElement('p');
        tip.className = 'planning-compact-empty-tip';
        tip.textContent = '要安排完整行程、把路线与预算整理成一份能带出门的 旅行攻略，'
            + '点右上角 ↗ 进入完整工作台。';
        node.append(title, intro, tip);
        return node;
    }

    // ── 对话历史（与完整工作台同源，只读同一份 /threads）──────────

    function renderThreads() {
        const list = $('planning-compact-thread-list');
        if (!list) return;
        list.replaceChildren();
        if (!threads.items.length) {
            const empty = document.createElement('p');
            empty.className = 'planning-compact-thread-empty';
            empty.textContent = '还没有历史对话。发一条消息就会建立新的对话。';
            list.append(empty);
            return;
        }
        threads.items.forEach((thread) => {
            const id = thread.thread_id || thread.id;
            const button = document.createElement('button');
            button.type = 'button';
            button.className = `planning-compact-thread${id === threads.activeId ? ' is-active' : ''}`;
            const title = document.createElement('span');
            title.className = 'planning-compact-thread-title';
            let customTitle = null;
            try { customTitle = window.localStorage.getItem('thread-title-' + id); } catch (_) { /* 存储不可用时用服务端标题 */ }
            const titleText = window.C71Session?.threadTitle
                ? window.C71Session.threadTitle(thread, customTitle)
                : (customTitle || thread.title || thread.display_metadata?.title || '非遗对话');
            title.textContent = titleText;
            button.title = titleText;
            const time = document.createElement('time');
            time.className = 'planning-compact-thread-time';
            time.textContent = formatTime(thread.updated_at);
            button.append(title);
            const statusView = window.C71Session?.entryStatusView?.(entryFor(id));
            if (statusView) {
                const status = document.createElement('span');
                status.className = `planning-compact-thread-status is-${statusView.kind}`;
                status.textContent = statusView.label;
                button.append(status);
            }
            button.append(time);
            button.addEventListener('click', () => { selectThread(id); });
            list.append(button);
        });
    }

    async function loadThreads() {
        const payload = await (await request('/threads?limit=50')).json();
        threads.items = Array.isArray(payload.threads) ? payload.threads
            : (Array.isArray(payload.items) ? payload.items : []);
        renderThreads();
    }

    function syncOpenFull() {
        const link = $('planning-open-full');
        if (!link) return;
        if (state.threadId) {
            // 入口语义：已有对话进入完整工作台=接续此对话。
            link.href = `agent-workbench.html?thread=${encodeURIComponent(state.threadId)}`;
            link.title = '在完整工作台继续此对话';
            link.setAttribute('aria-label', '在完整工作台继续此对话');
        } else {
            link.href = 'agent-workbench.html';
            link.title = '打开完整工作台（开始新会话）';
            link.setAttribute('aria-label', '打开完整工作台（开始新会话）');
        }
    }

    // 切换会话：释放当前页面的旧订阅与交互现场，但不结束服务端仍在跑的 Run；
    // 上一个 Thread 的共享 Run 条目保留，切回时按服务端 active-run 恢复。
    async function selectThread(threadId) {
        if (!threadId || threadId === state.threadId) return;
        if (sessionState && !window.C71Session.canSwitch(entryFor(state.threadId))) return;
        const epoch = ++selectionEpoch;
        detachActiveStream();
        state.pendingQuestion?.destroy(); state.pendingQuestion = null; state.pendingQuestionKey = null;
        $('planning-compact-annex')?.replaceChildren();
        $('planning-compact-input').disabled = false;
        if (isNarrowHistory()) setHistoryExpanded(false);
        state.running = false; state.activeRunId = null; state.executionState = null;
        showCancel(false); state.setSendBusy?.(false);
        state.threadId = threadId;
        threads.activeId = threadId;
        renderThreads();
        const activeButton = $('planning-compact-thread-list')
            ?.querySelector('.planning-compact-thread.is-active');
        if (isNarrowHistory()) {
            setHistoryExpanded(false);
            $('planning-compact-history-toggle')?.focus({ preventScroll: true });
        } else if (activeButton) {
            activeButton.focus({ preventScroll: true });
        }
        syncOpenFull();
        $('planning-compact-status').textContent = '正在加载对话…';
        const box = $('planning-compact-messages');
        if (box) {
            const loading = document.createElement('div');
            loading.className = 'planning-compact-empty';
            loading.textContent = '正在加载对话…';
            box.replaceChildren(loading);
        }
        try {
            await renderTranscript(threadId);
            if (epoch !== selectionEpoch || state.threadId !== threadId) return;
            await state.recoverActive?.();
            if (epoch !== selectionEpoch || state.threadId !== threadId) return;
            $('planning-compact-status').textContent = '对话自动保存';
        } catch (_) {
            if (epoch !== selectionEpoch || state.threadId !== threadId) return;
            if (box) {
                const failed = document.createElement('div');
                failed.className = 'planning-compact-empty';
                failed.textContent = '这段对话暂时打不开';
                box.replaceChildren(failed);
            }
            $('planning-compact-status').textContent = '这段对话暂时打不开';
        }
    }

    function startNewThread(focus = true) {
        if (sessionState && !window.C71Session.canSwitch(entryFor(state.threadId))) {
            // 拒绝时说明原因，不静默吞掉点击。
            $('planning-compact-status').textContent = '当前会话仍有一条正在执行的回复；可等待完成或先停止，再新建会话。';
            return;
        }
        selectionEpoch += 1;
        detachActiveStream();
        state.pendingQuestion?.destroy(); state.pendingQuestion = null; state.pendingQuestionKey = null;
        $('planning-compact-annex')?.replaceChildren();
        if (isNarrowHistory()) setHistoryExpanded(false);
        $('planning-compact-input').disabled = false;
        state.running = false; state.activeRunId = null; state.executionState = null;
        showCancel(false); state.setSendBusy?.(false);
        // 不在服务端建空 Thread：首条消息发出时由 send() 统一创建，
        // 避免留下没有内容的会话。
        state.threadId = null;
        transcriptThreadId = null;
        threads.activeId = null;
        renderThreads();
        syncOpenFull();
        $('planning-compact-messages').replaceChildren(emptyStateNode());
        $('planning-compact-status').textContent = '对话自动保存';
        autosizeInput();
        if (focus) $('planning-compact-input')?.focus();
    }

    function statusCopy(code) {
        // 两页共用的唯一文案源（shared/notice-copy.js）：失败说明讲
        // "停了/什么还在/下一步"，不出现执行轮次、预算、内部对象名。
        return window.C71NoticeCopy
            ? window.C71NoticeCopy.statusCopy(code)
            : '对话暂时无法继续，请稍后重试';
    }
    // 流式渲染走统一管线（围栏悬置闭合、中文修复、受控块组件都在
    // AssistantMarkdown 内；非终稿 final:false）。节流器在共享库里，两页
    // 同一实现——本地不再维护副本。
    function scheduleStreamMarkdown(bubble, raw, onPaint) {
        if (window.AssistantMarkdown) {
            window.AssistantMarkdown.schedulePaint(bubble, raw, {
                final: false,
                onPaint: onPaint,
            });
        } else {
            bubble.textContent = raw;
            if (typeof onPaint === 'function') onPaint();
        }
    }

    // 过程折叠行与完整工作台共用视觉规则。
    // 26px 行高、13px 低对比文字、无边框、默认折叠；折叠时以"末段首行"
    // 作预览（流式中带渐隐+呼吸动画），整行可点展开。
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


    // 工具活动固定文案（与工作台同源）：只映射人类可读类别，不显示
    // 工具注册名等内部标识。
    function toolActivityLabel(name) {
        /* 与完整工作台共用同一用户语义进度词表（共享控制器）。 */
        return window.C71Session.progressLabel(name);
    }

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

    function showCancel(visible) {
        // 与完整工作台同一做法：发送与「停止生成」合并到同一个圆形按钮，
        // 运行中换成实心方块；不再放独立文字钮（窄屏会被挤成多行）。
        if (!state.setSendMode) return;
        if (visible) state.setSendMode('stop');
        else if (!state.running) state.setSendMode('send');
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
            endRunFor(threadId, runId);
            if (state.threadId !== threadId) return kind;
            showCancel(false);
            state.setSendBusy?.(false);
            try { await renderTranscript(threadId); } catch (_) { /* 保留位置 */ }
            $('planning-compact-status').textContent = kind === 'completed'
                ? '对话自动保存'
                : statusCopy(kind === 'cancelled' ? 'RUN_CANCELLED' : 'RUN_FAILED');
            return kind;
        }
        if (kind === 'waiting') {
            markRunFor(threadId, runId, 'waiting_for_user');
            if (state.threadId === threadId) {
                showCancel(true);
                state.setSendBusy?.(true);
                state.recoverActive?.();
            }
            return kind;
        }
        markRunFor(threadId, runId, 'unverified');
        if (state.threadId === threadId) {
            showCancel(true);
            state.setSendBusy?.(true);
        }
        return kind;
    }
    async function cancelRun() {
        const threadId = state.threadId;
        const runId = state.activeRunId;
        if (!runId) return;
        if (state.threadId === threadId) {
            $('planning-compact-status').textContent = '正在取消…';
        }
        try {
            await request(`/runs/${encodeURIComponent(runId)}/cancel`, { method: 'POST', body: JSON.stringify({}) });
            // 取消收敛异步：终态帧到达后统一恢复按钮与提示。订阅已断时
            // 终态帧不会到，必须有界核对。
            if (state.executionState === 'unverified') {
                const kind = await applyAuthoritativeStatus(
                    threadId, runId, await fetchRunStatus(runId));
                if ((kind === 'running' || kind === 'waiting' || kind === 'unknown')
                        && state.threadId === threadId) {
                    showCancel(true);
                    $('planning-compact-status').textContent = kind === 'unknown'
                        ? '取消请求已发送，状态未核实；可刷新核对'
                        : '取消请求已发送，后台仍在处理；可刷新核对';
                }
            }
        } catch (_) {
            const kind = await applyAuthoritativeStatus(
                threadId, runId, await fetchRunStatus(runId));
            if ((kind === 'running' || kind === 'waiting' || kind === 'unknown')
                    && state.threadId === threadId) {
                showCancel(true);
                $('planning-compact-status').textContent = kind === 'unknown'
                    ? '取消请求未确认，状态未核实；可刷新核对'
                    : '取消请求未能确认，后台仍在运行；可再次尝试或刷新';
            }
        }
    }
    // EventSource 订阅至终态：error 终态 resolve({code})，停连 reject。
    // 过程增量以 textContent 追加；终态后由调用方回读 Transcript 校准。
    function streamRun(runId, pendingInteraction = null, persistedOutputEnd = 0,
                       ownerThreadId = state.threadId) {
        return new Promise((resolve, reject) => {
            const box = $('planning-compact-messages');
            let { row, bubble } = buildRow('assistant');
            bubble.classList.add('is-streaming');
            row.id = 'planning-compact-streaming';
            row.dataset.transcriptRole = 'assistant'; row.dataset.transcriptContent = '';
            // /思考折叠行——首个增量到达前整行隐藏（开关关闭时不投影
            // 思考，不留空行）；首个增量到达即展开并实时更新正文，与
            // 完整工作台同型。
            let thinkingText = '';
            // 思考时长 = 思考帧净活跃累计：Ask 挂起等答的间隔不计入
            // （question() 时结转 thinkingLastSeenAt），与已用时同口径，
            // 避免"思考耗时大于处理耗时"的口径矛盾。
            let thinkingActiveMs = 0;
            let thinkingLastSeenAt = 0;
            let thinking = buildThinkingRow();
            thinking.row.classList.add('is-running');
            thinking.row.style.display = 'none';
            // 工具活动行：长工具调用期间顶住“界面没动静”的观感。
            // Ask 挂起恢复会重建对话行，这里以构建函数统一形态，恢复时
            // 连同活动/等待行一起重建，闭包引用始终指向在册节点。
            const buildActivityRow = () => {
                const rowEl = document.createElement('div');
                rowEl.className = 'activity-row';
                rowEl.style.display = 'none';
                const iconEl = document.createElement('i');
                iconEl.className = 'process-icon fa-solid fa-circle-notch fa-spin';
                iconEl.setAttribute('aria-hidden', 'true');
                const labelEl = document.createElement('span');
                labelEl.className = 'process-label';
                rowEl.append(iconEl, labelEl);
                return { row: rowEl, label: labelEl };
            };
            let { row: activityRow, label: activityLabel } = buildActivityRow();
            const inflightCalls = new Set();
            // 首个思考/工具/正文信号到达前的即时等待反馈：避免长请求期间
            // 只剩头像和空白区域，让用户知道请求已开始。
            const buildWaitingRow = () => {
                const rowEl = document.createElement('div');
                rowEl.className = 'planning-compact-waiting';
                const spinnerEl = document.createElement('span');
                spinnerEl.className = 'planning-compact-spinner';
                spinnerEl.setAttribute('aria-hidden', 'true');
                const labelEl = document.createElement('span');
                labelEl.textContent = waitingBase;
                rowEl.append(spinnerEl, labelEl);
                return { row: rowEl, label: labelEl };
            };
            const waitingBase = '正在回复…';
            let { row: waitingRow, label: waitingLabel } = buildWaitingRow();
            const clearWaiting = () => { waitingRow.remove(); };
            bubble.before(thinking.row);
            bubble.before(activityRow);
            bubble.before(waitingRow);
            let raw = '';
            let replayPrefixRemaining = Math.max(0, Number(persistedOutputEnd) || 0);
            box.appendChild(row); box.scrollTop = box.scrollHeight;
            const startedAt = Date.now();
            let activityBase = '';
            let elapsedTimer = null;
            const elapsedSuffix = () => {
                const elapsed = window.AgentProcess?.duration
                    ? window.AgentProcess.duration(Date.now() - startedAt)
                    : `${Math.max(0, Math.floor((Date.now() - startedAt) / 1000))} 秒`;
                return ` · 已用时 ${elapsed}`;
            };
            const refreshElapsed = () => {
                if (waitingRow.isConnected) waitingLabel.textContent = waitingBase + elapsedSuffix();
                if (activityRow.style.display !== 'none' && activityBase) {
                    activityLabel.textContent = activityBase + elapsedSuffix();
                }
            };
            refreshElapsed();
            elapsedTimer = setInterval(refreshElapsed, 1000);
            let lastEventId = 0; let errorStreak = 0; let closed = false; let settledRun = false;
            let es = null; let binding = null;
            const streamErrorLimit = Math.max(
                1, Number(window.__C71_STREAM_ERROR_LIMIT) || STREAM_ERROR_LIMIT);
            const close = () => {
                if (closed) return;
                closed = true;
                if (elapsedTimer) { clearInterval(elapsedTimer); elapsedTimer = null; }
                es?.close();
                if (activeStreamBinding === binding) activeStreamBinding = null;
            };
            const resolveOnce = (value) => {
                if (settledRun) return;
                settledRun = true; close(); resolve(value);
            };
            const rejectOnce = (error) => {
                if (settledRun) return;
                settledRun = true; close(); reject(error);
            };
            const isCurrent = () => !closed && activeStreamBinding === binding
                && state.threadId === ownerThreadId;
            es = new EventSource(`${api}/runs/${encodeURIComponent(runId)}/events`);
            binding = { threadId: ownerThreadId, runId, detach: () => {
                if (closed || settledRun) return;
                const entry = entryFor(ownerThreadId);
                if (entry && entry.activeRunId === runId
                        && entry.executionState !== 'waiting_for_user') {
                    window.C71Session.markRunUnverified(entry, runId);
                }
                const error = new Error('会话已切换');
                error.code = 'STREAM_DETACHED';
                rejectOnce(error);
            } };
            activeStreamBinding = binding;
            // 订阅真正打开＝恢复连通，此刻才把「未核实」转回运行中。
            es.onopen = () => {
                if (!isCurrent()) return;
                errorStreak = 0;
                const threadId = state.threadId;
                if (!threadId || state.activeRunId !== runId) return;
                const entry = entryFor(threadId);
                if (entry && entry.activeRunId === runId) {
                    window.C71Session.markRunRunning(entry, runId);
                }
                if (state.executionState === 'unverified') state.executionState = 'running';
            };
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
            const accept = (event) => {
                if (closed || typeof event.data !== 'string') return null;
                const id = Number(event.lastEventId);
                if (!Number.isFinite(id) || id <= lastEventId) return null;
                lastEventId = id;
                try {
                    const value = JSON.parse(event.data);
                    return value && typeof value === 'object' ? value : null;
                } catch (_) { return null; }
            };
            const question = (payload) => {
                if (!isCurrent()) return;
                const key = runId + ':' + payload.interaction_id;
                if (state.answeredQuestions.has(key) || state.pendingQuestionKey === key) return;
                state.pendingQuestionKey = key;
                const follow = nearBottom(box);
                // 挂起前强制刷出节流渲染的最后一帧（防"内容缺尾"外观）。
                if (window.AssistantMarkdown) {
                    window.AssistantMarkdown.schedulePaint(bubble, raw, { final: true });
                } else {
                    bubble.textContent = raw;
                }
                clearWaiting();
                // 挂起间隔不计入思考时长：结转后恢复期首个思考帧重新起算。
                thinkingLastSeenAt = 0;
                // ask_user 前的可见正文本身就是助手消息，转为普通消息保留；
                // 无正文但有思考留档时同样保留（挂起前的思考仍可展开查看）。
                if (bubble.textContent) {
                    row.classList.remove('is-streaming'); row.removeAttribute('id');
                    bubble.classList.remove('is-streaming');
                    row.dataset.transcriptRole = 'assistant';
                    row.dataset.transcriptContent = bubble.textContent;
                } else if (thinking.body.textContent) {
                    row.classList.remove('is-streaming'); row.removeAttribute('id');
                    bubble.classList.remove('is-streaming');
                    thinking.row.classList.remove('is-running');
                    thinking.row.open = false;
                } else row.remove();
                state.pendingQuestion?.destroy();
                const cardBox = document.createElement('div');
                cardBox.className = 'interaction-card-box';
                const annex = $('planning-compact-annex');
                if (annex) annex.replaceChildren(cardBox);
                else box.append(cardBox);
                state.pendingQuestion = window.AgentInteraction.mount({
                    container: cardBox, payload,
                    onSubmit: async (answer, meta) => {
                        // 批量形态发 answers[]，单题仍发 answer（互斥）。
                        const body = meta && Array.isArray(meta.answers)
                            ? { answers: meta.answers } : { answer };
                        await request('/runs/' + encodeURIComponent(runId)
                            + '/interactions/' + encodeURIComponent(payload.interaction_id)
                            + '/resume', { method: 'POST', body: JSON.stringify(body) });
                    },
                    onStale: () => {
                        // 过期交互（重复点击/刷新竞态）：移除旧卡并提示同步。
                        $('planning-compact-status').textContent = '问题已更新，请刷新页面继续';
                    },
                    onBusy: (busy) => {
                        state.setSendBusy?.(busy);
                        $('planning-compact-input').disabled = busy || payload.allow_free_text === false;
                    },
                    onAnswered: (answer) => {
                        if (!isCurrent()) return;
                        state.answeredQuestions.add(key); state.pendingQuestionKey = null;
                        state.pendingQuestion = null; cardBox.remove();
                        // 答案已接受：恢复输入框（提交期 onBusy(true) 会锁住）。
                        $('planning-compact-input').disabled = false;
                        const questionText = payload.question || payload.prompt || payload.text;
                        const alreadyPresent = Array.from(box.children).some(node =>
                            node.dataset.interactionId === String(payload.interaction_id));
                        if (questionText && !alreadyPresent) {
                            add('assistant', questionText);
                            box.lastElementChild.classList.add('is-question');
                            box.lastElementChild.dataset.interactionId = String(payload.interaction_id);
                        }
                        add('user', answer, true, true);
                        ({ row, bubble } = buildRow('assistant'));
                        row.id = 'planning-compact-streaming';
                        row.dataset.transcriptRole = 'assistant'; row.dataset.transcriptContent = '';
                        bubble.classList.add('is-streaming'); box.append(row);
                        // 恢复后的思考/活动/等待行随之重建：已累计思考保持
                        // 全量视图，新增量继续实时追加（与完整工作台同型）。
                        thinking = buildThinkingRow();
                        thinking.row.classList.add('is-running');
                        if (thinkingText) {
                            thinking.row.style.display = '';
                            const line = firstLineOfLastParagraph(thinkingText);
                            thinking.preview.textContent = line;
                            thinking.dot.style.display = line ? '' : 'none';
                            thinking.body.textContent = thinkingText;
                        } else thinking.row.style.display = 'none';
                        ({ row: activityRow, label: activityLabel } = buildActivityRow());
                        ({ row: waitingRow, label: waitingLabel } = buildWaitingRow());
                        bubble.before(thinking.row);
                        bubble.before(activityRow);
                        bubble.before(waitingRow);
                        thinkingLastSeenAt = 0;
                        state.setSendBusy?.(true);
                        $('planning-compact-input').disabled = false;
                        $('planning-compact-status').textContent = '正在回复…';
                        $('planning-compact-input').focus({ preventScroll: true });
                    },
                    onError: (error) => { $('planning-compact-status').textContent = userErrorText(error, '未能完成该操作。'); },
                    onCancel: cancelRun,
                });
                state.setSendBusy?.(false);
                $('planning-compact-input').disabled = payload.allow_free_text === false;
                $('planning-compact-status').textContent = '助手正在等你的回答';
                if (follow) box.scrollTop = box.scrollHeight;
            };
            if (pendingInteraction) question(pendingInteraction);
            es.addEventListener('interaction_request', (event) => {
                if (!isCurrent()) return;
                const payload = accept(event);
                if (payload) question(payload);
            });
            es.addEventListener('thinking_delta', (event) => {
                if (!isCurrent()) return;
                const p = accept(event);
                if (p && typeof p.text === 'string' && p.text) {
                    // 与完整工作台一致：运行期实时更新思考行（首帧自动展开，
                    // 可随时收起）；挂起等答的间隔不计入思考时长。正文限高
                    // 内滚，贴近底部时跟随最新，用户向上阅读时不打断。
                    clearWaiting();
                    thinkingText += p.text;
                    const now = Date.now();
                    if (thinkingLastSeenAt) thinkingActiveMs += now - thinkingLastSeenAt;
                    thinkingLastSeenAt = now;
                    if (thinking.row.style.display === 'none') {
                        thinking.row.style.display = '';
                        thinking.row.open = true;
                    }
                    const line = firstLineOfLastParagraph(thinkingText);
                    thinking.preview.textContent = line;
                    thinking.dot.style.display = line ? '' : 'none';
                    thinking.body.textContent = thinkingText;
                    if (thinking.row.open) {
                        const stick = thinking.body.scrollTop + thinking.body.clientHeight
                            >= thinking.body.scrollHeight - 24;
                        if (stick) thinking.body.scrollTop = thinking.body.scrollHeight;
                    }
                }
            });
            es.addEventListener('content_delta', (event) => {
                if (!isCurrent()) return;
                const p = accept(event);
                if (p && typeof p.text === 'string' && p.text) {
                    const delta = skipPersistedDeltaPrefix(p.text, replayPrefixRemaining);
                    replayPrefixRemaining = delta.remaining;
                    if (!delta.text) return;
                    const follow = nearBottom(box);
                    clearWaiting();
                    // 流式节流增量 Markdown（源文本缓冲，dataset 存源文本）。
                    raw += delta.text;
                    row.dataset.transcriptContent = raw;
                    scheduleStreamMarkdown(bubble, raw, () => {
                        if (follow) box.scrollTop = box.scrollHeight;
                    });
                }
            });
            es.addEventListener('tool_call', (event) => {
                if (!isCurrent()) return;
                const p = accept(event);
                if (p?.name) {
                    const follow = nearBottom(box);
                    clearWaiting();
                    inflightCalls.add(String(p.tool_call_id || p.name));
                    activityBase = toolActivityLabel(p.name);
                    refreshElapsed();
                    activityRow.style.display = '';
                    if (follow) box.scrollTop = box.scrollHeight;
                }
            });
            es.addEventListener('tool_result', (event) => {
                if (!isCurrent()) return;
                const p = accept(event);
                // 在途计数归零即收起活动行（并行调用按 id 一一销账）。
                inflightCalls.delete(String(p?.tool_call_id || ''));
                if (!inflightCalls.size) activityRow.style.display = 'none';
                if (window.C71Session.planningToolEffect(p)) {
                    window.HeritagePlanningDraft?.sync(state.threadId).catch(() => {});
                }
            });
            const settled = () => ({
                thinkingText,
                thinkingDurationMs: thinkingActiveMs,
            });
            // Transport loss is not a Run result: read the authoritative Run
            // status before settling the waiting Promise.
            const reconcileLoss = async () => {
                let snapshot = null;
                try {
                    snapshot = await (await request(
                        `/runs/${encodeURIComponent(runId)}`)).json();
                } catch (_) { snapshot = null; }
                const status = snapshot?.status;
                const kind = window.C71SseStream?.terminalOutcome(status)
                    ?? (status === 'completed' ? 'completed'
                        : status === 'failed' ? 'failed'
                        : status === 'cancelled' ? 'cancelled'
                        : status === 'waiting_for_user' ? 'waiting'
                        : status === 'running' || status === 'queued' ? 'running'
                        : 'unknown');
                if (settledRun) return;
                if (kind === 'completed') {
                    resolveOnce({ code: null, reconciled: true, ...settled() });
                    return;
                }
                if (kind === 'failed' || kind === 'cancelled') {
                    resolveOnce({ code: kind === 'cancelled' ? 'RUN_CANCELLED' : 'RUN_FAILED',
                        reconciled: true, ...settled() });
                    return;
                }
                const error = new Error(kind === 'running'
                    ? '连接中断，任务仍在后台运行；刷新页面可恢复。'
                    : kind === 'waiting'
                        ? '连接中断，助手仍在等待你的回答；刷新页面可恢复。'
                        : '连接中断，未能核实任务状态；请刷新页面查看。');
                error.code = kind === 'running' ? 'STREAM_LOST_RUNNING'
                    : kind === 'waiting' ? 'STREAM_LOST_WAITING' : 'STREAM_LOST';
                rejectOnce(error);
            };
            es.addEventListener('done', (event) => {
                if (!isCurrent()) return;
                const p = accept(event);
                close();
                if (p) resolveOnce({ code: p?.code ?? null, ...settled() });
                else reconcileLoss();  // malformed/duplicate terminal: never claim success
            });
            es.addEventListener('error', (event) => {
                if (!isCurrent() || !isNamedErrorFrame(event)) return;
                const p = accept(event);
                close();
                if (p) resolveOnce({ code: p?.code ?? 'REQUEST_FAILED', ...settled() });
                else reconcileLoss();
            });
            es.onerror = (event) => {
                if (closed || !isCurrent() || isNamedErrorFrame(event)) return;
                errorStreak += 1;
                const action = nativeErrorAction({
                    closed, readyState: es.readyState,
                    errorStreak, limit: streamErrorLimit,
                });
                if (action === 'ignore') return;
                if (action === 'lost') {
                    close();
                    row.classList.remove('is-streaming');
                    row.removeAttribute('id');
                    bubble.classList.remove('is-streaming');
                    reconcileLoss();
                    return;
                }
                $('planning-compact-status').textContent = '连接中断，正在重连…';
            };
        });
    }
    async function settleRun(run, threadId, pendingText) {
        state.pendingQuestion?.destroy(); state.pendingQuestion = null; state.pendingQuestionKey = null;
        state.activeRunId = null; showCancel(false);
        const seen = await renderTranscript(threadId);
        // 乐观回声防护：服务端在 POST /runs 内同步落库用户
        // 消息后才返回（时序已核实），重读结果应必然含它；极端时序下若缺
        // 失，保留 pending 回声等下一轮校准，不让刚发的话从屏幕上消失。
        if (pendingText && !(seen || []).some(m => m.role === 'user' && (m.content || '') === pendingText)) {
            add('user', pendingText, true);
        }
        // /思考行并入最后一条助手消息体内（与工作台同型）；
        // Transcript 重建不含思考，这里以流式期间累积的文本补回留档。
        // 同轮（最后一条用户消息之后）各段若已冻结局部思考行，先清副本
        // 再插一条完整行，避免交互挂起拆段造成重复。
        const think = (run?.thinkingText || '').trim();
        if (think) {
            const box = $('planning-compact-messages');
            const children = Array.from(box.children);
            const lastUserIndex = children.map(node => node.classList.contains('is-user')).lastIndexOf(true);
            const scope = lastUserIndex >= 0 ? children.slice(lastUserIndex + 1) : children.slice(-1);
            scope.forEach((node) => {
                if (node.classList.contains('is-assistant')) {
                    node.querySelector('.thinking-row')?.remove();
                }
            });
            const rows = box.querySelectorAll('.planning-compact-row.is-assistant');
            const body = rows[rows.length - 1]?.querySelector('.planning-compact-body');
            if (body) {
                const settled = buildThinkingRow();
                settled.row.classList.add('is-settled');
                settled.row.open = false;
                const duration = formatThinkingDuration(run?.thinkingDurationMs);
                settled.preview.textContent = duration
                    ? `${duration} · 查看思考过程` : '查看思考过程';
                settled.dot.style.display = '';
                settled.body.textContent = think;
                body.prepend(settled.row);
            }
        }
        return run?.code || null;
    }
    // 刷新恢复的思考行预览与完整工作台同口径：净活跃时长 + 截断提示。
    function thinkingRowPreviewText(presentation) {
        const duration = window.AgentProcess
            ? window.AgentProcess.duration(presentation?.thinking_duration_ms) : '';
        const parts = [];
        if (duration && duration !== '0 秒') parts.push(duration);
        parts.push('查看思考过程');
        if (presentation?.thinking_truncated) parts.push('部分内容已省略');
        return parts.join(' · ');
    }
    // 持久化过程摘要（与完整工作台同源）：把 provenance.presentation 还原
    // 为可展开的过程行（工具活动/思考/耗时）；失败通知上的摘要排在通知下方。
    function paintCompactPresentation(node, bubble, content, presentation) {
        if (!window.AgentProcess || !presentation) return content;
        const parts = window.AgentProcess.split(content, presentation);
        const process = window.AgentProcess.create({
            paint: (target, text) => window.AssistantMarkdown
                ? window.AssistantMarkdown.paint(target, text, { final: true })
                : (target.textContent = text),
            labelForTool: (name) => toolActivityLabel(name),
        });
        parts.commentary.forEach(process.commentary);
        (Array.isArray(presentation.tools) ? presentation.tools : [])
            .forEach(item => process.tool(item, true));
        if (typeof presentation.thinking === 'string' && presentation.thinking) {
            const thinking = buildThinkingRow();
            thinking.row.open = false;
            thinking.body.textContent = presentation.thinking;
            thinking.preview.textContent = thinkingRowPreviewText(presentation);
            process.body.prepend(thinking.row);
        }
        process.finish(presentation.status || 'completed', presentation.elapsed_ms);
        const body = bubble.parentElement;
        if (body) body.prepend(process.root);
        return parts.answer;
    }

    // Transcript 回读渲染（请求成功才清空旧内容，失败保留原状）。
    // 返回渲染的消息数组，供调用方做乐观回声的缺失校验。
    async function renderTranscript(threadId) {
        const tr = await request(`/threads/${threadId}/transcript?after=0&limit=200`);
        const data = await tr.json();
        const box = $('planning-compact-messages');
        // 与工作台同源：展示合并防止批量答案刷新后散开。
        const rawMessages = data.items || data.messages || [];
        const messages = window.C71TranscriptMerge
            ? window.C71TranscriptMerge.mergeInteractionAnswers(rawMessages)
            : rawMessages;
        let existing = Array.from(box.children);
        const resetTranscript = transcriptThreadId !== threadId;
        if (resetTranscript) {
            box.replaceChildren(); existing = []; transcriptThreadId = threadId;
            persistedOutputEnds.clear();
        }
        rememberTranscriptOutputEnds(messages, persistedOutputEnds);
        const queues = new Map();
        existing.forEach(node => {
            const key = `${node.dataset.transcriptRole || ''}\u0000${node.dataset.transcriptContent || ''}`;
            if (!queues.has(key)) queues.set(key, []);
            queues.get(key).push(node);
        });
        const ordered = messages.map(m => {
            const role = m.role === 'user' ? 'user' : 'assistant';
            const content = m.content || '';
            const key = `${role}\u0000${content}`;
            let node = queues.get(key)?.shift();
            if (node) {
                node.classList.remove('is-pending', 'is-streaming'); node.removeAttribute('id');
            } else {
                const built = buildRow(role);
                node = built.row;
                const bubble = built.bubble;
                node.dataset.transcriptRole = role; node.dataset.transcriptContent = content;
                if (m.role === 'system') {
                    // 失败/限制通知：灰卡通知，不参与助手正文排版；失败阶段的
                    // 公开过程摘要（做过哪些查询/耗时）附在通知下方。
                    node.classList.add('is-notice');
                    bubble.textContent = content;
                    if (m.provenance?.presentation && window.AgentProcess) {
                        const presentation = m.provenance.presentation;
                        const process = window.AgentProcess.create({
                            paint: (target, text) => window.AssistantMarkdown
                                ? window.AssistantMarkdown.paint(target, text, { final: true })
                                : (target.textContent = text),
                            labelForTool: (name) => toolActivityLabel(name),
                        });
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
                        process.root.open = false;
                        bubble.parentElement?.append(process.root);
                    }
                } else if (role === 'assistant' && m.provenance?.presentation) {
                    const answer = paintCompactPresentation(node, bubble, content, m.provenance.presentation);
                    if (window.AssistantMarkdown) {
                        window.AssistantMarkdown.paint(bubble, answer, { final: true });
                    } else bubble.textContent = answer;
                } else if (role === 'assistant' && window.AssistantMarkdown) {
                    window.AssistantMarkdown.paint(bubble, content, { final: true });
                } else bubble.textContent = content;
            }
            const isQuestion = m.provenance?.kind === 'interaction_question';
            node.dataset.interactionId = isQuestion
                ? String(m.provenance.interaction_id || '') : '';
            node.classList.toggle('is-question', isQuestion);
            // 复用流式节点时补画持久化过程摘要（流中节点未带过程行）。
            if (m.role === 'assistant' && m.provenance?.presentation
                    && !node.querySelector('.agent-process')) {
                const bubble = node.querySelector('.planning-compact-message');
                if (bubble) {
                    const answer = paintCompactPresentation(
                        node, bubble, content, m.provenance.presentation);
                    if (window.AssistantMarkdown) {
                        window.AssistantMarkdown.paint(bubble, answer, { final: true });
                    } else bubble.textContent = answer;
                }
            }
            return node;
        });
        existing.filter(node => !ordered.includes(node) && node.isConnected)
            .forEach(node => {
                if (node.dataset.liveOnly === '1') { node.remove(); return; }
                ordered.push(node);
            });
        ordered.forEach((node, index) => {
            const current = box.children[index] || null;
            if (current !== node) box.insertBefore(node, current);
        });
        Array.from(box.children).slice(ordered.length).forEach(node => node.remove());
        if (resetTranscript) box.scrollTop = box.scrollHeight;
        return messages;
    }
    async function loadThread() {
        // 工作台回跳带 ?thread= 时优先该会话；无效/非本人（transcript 请求
        // 失败）回退新会话，不空白、不伪造。
        await loadThreads();
        let requested = null;
        try { requested = new URLSearchParams(window.location.search).get('thread'); } catch (_) { requested = null; }
        if (requested) {
            try {
                state.threadId = requested;
                await renderTranscript(requested);
                state.threadId = requested; threads.activeId = requested;
                renderThreads(); syncOpenFull();
                return;
            } catch (_) { requested = null; }
        }
        // 无指定会话：按产品约定默认开新会话（用户拍板）。
        // 旧对话不再自动恢复，需要时从左侧历史栏打开；历史列表已在
        // loadThreads() 中渲染，startNewThread 不会清空它。
        startNewThread(false);
    }
    async function send(text, options = {}) {
        if (!state.threadId) {
            const r = await request('/threads', { method: 'POST', body: JSON.stringify({ display_metadata: {} }) });
            const t = await r.json();
            state.threadId = t.thread_id || t.id;
            threads.activeId = state.threadId;
            syncOpenFull();
        }
        const runThreadId = state.threadId;
        state.lastRunThreadId = runThreadId;
        const body = { user_input: text };
        /* 报告卡「更新攻略」走 typed action，不由前端注入保存文字。 */
        if (options.reportAction) body.report_action = options.reportAction;
        const run = await request(`/threads/${runThreadId}/runs`, { method: 'POST', body: JSON.stringify(body) });
        const info = await run.json();
        beginRunFor(runThreadId, info.run_id);
        showCancel(true);
        const outcome = await streamRun(info.run_id, null, 0, runThreadId);
        // 终态已确认：执行守卫与取消入口先释放，呈现收尾不再占用它们。
        endRunFor(runThreadId, info.run_id);
        showCancel(false);
        state.setSendBusy?.(false);
        let code = null;
        if (state.threadId === runThreadId) {
            code = await settleRun(outcome, runThreadId, text);
            // 首条消息后本会话才在服务端存在，落地后刷新列表。
            try { await loadThreads(); } catch (_) {}
        }
        return { code, threadId: runThreadId };
    }
    document.addEventListener('DOMContentLoaded', () => {
        const form = $('planning-compact-form'); if (!form) return;
        /* 与完整工作台共用同一会话状态控制器。 */
        const c71 = { state: sessionState || window.C71Session.createSessionState() };
        const input = $('planning-compact-input');
        const button = $('planning-compact-send');
        // 发送键三态（与完整工作台 setSendMode 同口径）：
        // send ↑ / waiting 请求在途尚无 run_id 转圈禁用 / stop ■ 停止生成。
        function setSendMode(mode) {
            state.sendMode = mode;
            const stop = mode === 'stop';
            button.disabled = mode === 'waiting';
            button.classList.toggle('is-stop', stop);
            button.title = stop ? '停止生成' : '发送';
            button.setAttribute('aria-label', stop ? '停止生成' : '发送');
            const icon = document.createElement('i');
            icon.setAttribute('aria-hidden', 'true');
            icon.className = stop ? 'fa-solid fa-stop'
                : (mode === 'waiting' ? 'fa-solid fa-circle-notch fa-spin' : 'fa-solid fa-arrow-up');
            button.replaceChildren(icon);
        }
        function setSendBusy(busy) {
            // 运行中由 showCancel(true) 切到 stop；Ask 等待回答时发送键恢复
            // 为「提交回答」（停止入口在问答卡上的「停止本次处理」），避免
            // 合并后的停止键把主输入框提交回答也挡掉。
            if (busy) setSendMode(state.running && state.activeRunId ? 'stop' : 'waiting');
            else if (state.pendingQuestion) setSendMode('send');
            else if (!state.running && state.sendMode !== 'stop') setSendMode('send');
        }
        state.setSendMode = setSendMode;
        state.setSendBusy = setSendBusy;
        setSendMode('send');
        window.HeritagePlanningDraft?.onReportRequest?.(async ({ threadId, text, reportAction }) => {
            if (state.running || state.pendingQuestion) throw new Error('请先完成当前对话，再制作攻略。');
            if (state.threadId !== threadId) throw new Error('会话已切换，请重试。');
            state.running = true; setSendBusy(true); add('user', text);
            let keepRun = false;
            try {
                await send(text, { reportAction });
            } catch (err) {
                if (err?.code === 'STREAM_DETACHED') { keepRun = true; return; }
                if (err?.code === 'STREAM_LOST_RUNNING' || err?.code === 'STREAM_LOST_WAITING'
                        || err?.code === 'STREAM_LOST') {
                    keepRun = true;
                    markRunFor(state.lastRunThreadId || state.threadId, state.activeRunId,
                        err.code === 'STREAM_LOST_WAITING' ? 'waiting_for_user' : 'unverified');
                    showCancel(true);
                } else {
                    try { await renderTranscript(threadId); } catch (_) { /* 保留现状 */ }
                    if (err?.code === 'PLAN_REVISION_CONFLICT' && state.threadId === threadId) {
                        await window.HeritagePlanningDraft?.sync(threadId);
                    }
                    throw err;
                }
            } finally {
                if (keepRun) return;
                endRunFor(state.lastRunThreadId || state.threadId, state.activeRunId);
                showCancel(false); setSendBusy(false);
            }
        });
        state.recoverActive = recoverActive;
        document.documentElement.dataset.compactReady = '1';
        window.__compactThreadId = () => state.threadId;
        window.__compactDebug = {
            threadId: () => state.threadId,
            running: () => state.running,
            activeRunId: () => state.activeRunId,
            executionState: () => state.executionState,
            pendingQuestion: () => Boolean(state.pendingQuestion),
            sendDisabled: () => Boolean(button.disabled),
            sendMode: () => state.sendMode,
        };
        input.addEventListener('input', () => {
            $('planning-compact-count').textContent = `${input.value.length} / 4000`;
            autosizeInput();
        });
        input.addEventListener('keydown', e => { if (e.key === 'Enter' && !e.shiftKey && !e.isComposing) { e.preventDefault(); form.requestSubmit(); } });
        // 同一个发送键：停止态下点击走取消，并阻止表单提交。
        button.addEventListener('click', (event) => {
            if (state.sendMode !== 'stop') return;
            event.preventDefault();
            cancelRun();
        });
        // 历史栏显隐：收起/展开是两个独立按钮（窄条上的展开钮、标题行里的
        // 收起钮），由同一个出口改写状态，避免两处各写一份 dataset 逻辑。
        $('planning-compact-history-toggle')?.addEventListener('click', () => setHistoryExpanded(true));
        $('planning-compact-history-collapse')?.addEventListener('click', () => setHistoryExpanded(false));
        document.addEventListener('keydown', (event) => {
            if (event.key !== 'Escape' || !isNarrowHistory()) return;
            if ($('planning-compact-history')?.dataset.expanded !== '1') return;
            setHistoryExpanded(false);
            $('planning-compact-history-toggle')?.focus({ preventScroll: true });
        });
        document.addEventListener('pointerdown', (event) => {
            if (!isNarrowHistory()) return;
            const panel = $('planning-compact-history');
            if (!panel || panel.dataset.expanded !== '1' || panel.contains(event.target)) return;
            setHistoryExpanded(false);
        });
        // 窄条上的「新建对话」：直接开新对话，不顺手展开历史栏
        // （与完整工作台收起态一致）。
        $('planning-compact-rail-new')?.addEventListener('click', () => { startNewThread(); });
        $('planning-compact-new')?.addEventListener('click', () => { startNewThread(); });
        $('planning-compact-refresh')?.addEventListener('click', () => {
            loadThreads().catch(() => {
                $('planning-compact-status').textContent = '历史对话暂时读不到';
            });
        });
        // 刷新恢复：最近 Thread 若有进行中的对话 Run，重建订阅继续呈现
        // （生成 Run 归完整工作台的规划模块接管，本入口不参与）。
        async function recoverActive() {
            if (!state.threadId) return;
            const threadId = state.threadId;
            let active = null;
            try { active = (await (await request(`/threads/${threadId}/runs/active`)).json())?.run || null; } catch (_) { return; }
            if (!active || active.run_kind === 'generation') {
                // 服务端没有活跃对话 Run：释放本地守卫，并按 Transcript 真相
                // 刷新（Run 可能刚终结），不宣称成功/失败。
                const hadGuard = !!(state.running || state.activeRunId || state.executionState);
                endRunFor(threadId, state.activeRunId);
                showCancel(false);
                setSendBusy(false);
                if (hadGuard) {
                    try { await renderTranscript(threadId); } catch (_) { /* 保留现状 */ }
                }
                return;
            }
            beginRunFor(threadId, active.run_id,
                        { reclaim: state.executionState === 'unverified' });
            setSendBusy(true);
            showCancel(true);
            $('planning-compact-status').textContent = '正在恢复进行中的对话…';
            let keepRun = false;
            try {
                const outcome = await streamRun(active.run_id, active.pending_interaction,
                    persistedOutputEnds.get(String(active.run_id)) || 0, threadId);
                // 终态已确认：先释放守卫与取消入口，再做呈现收尾。
                endRunFor(threadId, active.run_id);
                showCancel(false);
                setSendBusy(false);
                if (state.threadId === threadId) {
                    const code = await settleRun(outcome, threadId);
                    $('planning-compact-status').textContent = code ? statusCopy(code) : '对话自动保存';
                }
            } catch (err) {
                if (err?.code === 'STREAM_DETACHED') { keepRun = true; return; }
                const still = err?.code === 'STREAM_LOST_RUNNING'
                    || err?.code === 'STREAM_LOST_WAITING'
                    || err?.code === 'STREAM_LOST';
                if (still) {
                    keepRun = true;
                    markRunFor(threadId, active.run_id,
                        err?.code === 'STREAM_LOST_WAITING'
                            ? 'waiting_for_user' : 'unverified');
                    if (state.threadId === threadId) {
                        document.getElementById('planning-compact-streaming')?.remove();
                        $('planning-compact-status').textContent = userErrorText(err, '连接状态暂未核实，请稍后刷新。');
                        showCancel(true);
                        setSendBusy(true);
                    }
                } else {
                    document.getElementById('planning-compact-streaming')?.remove();
                    if (state.threadId === threadId) {
                        $('planning-compact-status').textContent = '连接已中断，请稍后重试';
                    }
                }
            } finally {
                if (keepRun) {
                    if (state.threadId === threadId) input.focus?.();
                    return;
                }
                endRunFor(threadId, active.run_id);
                if (state.threadId === threadId) {
                    showCancel(false);
                    state.pendingQuestion?.destroy(); state.pendingQuestion = null;
                    state.pendingQuestionKey = null;
                    input.disabled = false;
                    setSendBusy(false);
                }
            }
        }
        form.addEventListener('submit', async e => {
            e.preventDefault();
            if (state.sendMode === 'stop') return;
            const text = input.value.trim();
            if (!text) return;
            if (state.pendingQuestion) {
                const answered = await state.pendingQuestion.answer(text);
                if (answered && input.value.trim() === text) {
                    input.value = ''; input.dispatchEvent(new Event('input'));
                }
                return;
            }
            /* 点击与 Enter 共用同一守卫；提交中/运行中一律拒绝。 */
            const sessionEntry = window.C71Session.stateFor(c71.state, state.threadId || 'pending');
            if (!window.C71Session.tryBeginSend(sessionEntry)) return;
            state.running = true; setSendBusy(true);
            add('user', text); input.value = ''; $('planning-compact-count').textContent = '0 / 4000'; $('planning-compact-status').textContent = '正在回复…';
            autosizeInput();
            let keepRun = false;
            try {
                const result = await send(text);
                const code = result?.code;
                if (state.threadId === (result?.threadId || state.threadId)) {
                    $('planning-compact-status').textContent = code ? statusCopy(code) : '对话自动保存';
                }
            } catch (err) {
                if (err?.code === 'STREAM_DETACHED') { keepRun = true; return; }
                document.getElementById('planning-compact-streaming')?.remove();
                const runThreadId = state.lastRunThreadId || state.threadId;
                const still = err?.code === 'STREAM_LOST_RUNNING'
                    || err?.code === 'STREAM_LOST_WAITING'
                    || err?.code === 'STREAM_LOST';
                if (still) {
                    keepRun = true;
                    markRunFor(runThreadId, state.activeRunId,
                        err?.code === 'STREAM_LOST_WAITING'
                            ? 'waiting_for_user' : 'unverified');
                    if (state.threadId === runThreadId) {
                        $('planning-compact-status').textContent = userErrorText(err, '连接状态暂未核实，请稍后刷新。');
                        showCancel(true);
                        setSendBusy(true);
                        if (err?.code === 'STREAM_LOST_WAITING') {
                            state.recoverActive?.();
                        }
                    }
                } else if (state.threadId === runThreadId) {
                    // 失败是产品通知，不冒充助手正文：
                    // 简短说明进状态行，不再往对话流里插一条"助手"气泡。
                    $('planning-compact-status').textContent = userErrorText(err, '发送失败，请重试');
                }
            } finally {
                window.C71Session.endSend(sessionEntry);
                if (keepRun) {
                    if (state.threadId === (state.lastRunThreadId || state.threadId)) {
                        showCancel(true);
                        setSendBusy(true);
                        if (state.executionState !== 'waiting_for_user') input.disabled = false;
                    }
                    return;
                }
                const runThreadId = state.lastRunThreadId || state.threadId;
                endRunFor(runThreadId, state.activeRunId);
                if (state.threadId === runThreadId) {
                    showCancel(false);
                    setSendBusy(false);
                }
            }
        });
        loadThread().then(recoverActive).catch(() => {});
        // profile.js 在 tab 完成可见切换后派发事件；下一帧再读尺寸，确保
        // display:none 期间无法测量的输入框能在可见后归位。
        document.addEventListener('profile:sectionchange', event => {
            if (event.detail?.sectionId !== 'planning') return;
            requestAnimationFrame(autosizeInput);
            // 用户点击左侧菜单进入：按产品约定开一个新会话（在途生成由
            // startNewThread 自带的 guard 挡下）；页面初始化与 hash 变更
            // 不重置——初始会话由 loadThread 决定（可能是 ?thread= 回跳）。
            if (event.detail?.source === 'menu') startNewThread();
        });
    });
}());
