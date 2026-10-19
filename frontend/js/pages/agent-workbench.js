/*
 * canonical 非遗对话工作台。
 *
 * Thread 与 Transcript 是唯一对话历史来源。前端只在 URL 中保存当前 thread，
 * 从不把消息正文写入 localStorage/sessionStorage；旧 floating assistant 也不参与此链路。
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
            throw new CanonicalRequestError('新版对话服务暂不可达，请稍后重试。', 0, 'NETWORK_UNAVAILABLE');
        }

        if (!response.ok) {
            let payload = null;
            try { payload = await response.json(); } catch (_) { /* fixed safe message below */ }
            const safeMessage = typeof payload?.message === 'string' && payload.message.length <= 120
                ? payload.message : '请求未能完成，请稍后重试。';
            throw new CanonicalRequestError(safeMessage, response.status, payload?.code || 'REQUEST_FAILED');
        }
        return response;
    }

    function formatTime(value) {
        const date = new Date(value);
        if (Number.isNaN(date.getTime())) return '刚刚';
        return new Intl.DateTimeFormat('zh-CN', { month: 'numeric', day: 'numeric', hour: '2-digit', minute: '2-digit' }).format(date);
    }

    function isTerminal(status) {
        return ['completed', 'failed', 'cancelled'].includes(String(status).toLowerCase());
    }

    function setupWorkbench() {
        const elements = {
            threadList: document.getElementById('thread-list'),
            newThread: document.getElementById('new-thread-button'),
            refreshThreads: document.getElementById('refresh-threads-button'),
            messageList: document.getElementById('message-list'),
            // B07-C19 D-4：消息只渲染进 #transcript——欢迎卡与一问一答
            // 卡片槽是它的兄弟节点，不被 Transcript 重绘清掉。
            transcript: document.getElementById('transcript'),
            welcome: document.getElementById('welcome-card'),
            form: document.getElementById('message-form'),
            input: document.getElementById('message-input'),
            inputCount: document.getElementById('input-count'),
            send: document.getElementById('send-button'),
            root: document.querySelector('.agent-workbench'),
            sidebarToggle: document.getElementById('sidebar-toggle'),
            railNew: document.getElementById('rail-new'),
            railThreads: document.getElementById('rail-threads'),
            railReports: document.getElementById('rail-reports'),
            reportsEntry: document.getElementById('reports-entry'),
            /* B07-C22 §4.4：常驻规划入口 chip（输入框上方固定层）。 */
            /* B07-C22 二期 §3.3：模型 ask_user 交互卡（composer-annex 内）。 */
            interactionCardBox: document.getElementById('interaction-card-box'),
            /* 我的规划与报告查看（B07-C20）：右侧整幅面板。
               B07-C22 §5：增规划快照态（有草稿时默认）与快照态头部的
               列表入口。 */
            reportPanel: document.getElementById('workbench-report-panel'),
            reportPanelTitle: document.getElementById('report-panel-title'),
            reportPanelSnapshot: document.getElementById('report-panel-snapshot'),
            reportPanelListLink: document.getElementById('report-panel-list-link'),
            reportPanelClose: document.getElementById('report-panel-close'),
            reportPanelBack: document.getElementById('report-panel-back'),
            reportPanelList: document.getElementById('report-panel-list'),
            reportPanelViewer: document.getElementById('report-panel-viewer'),
            reportPanelFrame: document.getElementById('report-panel-frame'),
            reportPanelToggle: document.getElementById('report-panel-toggle'),
            resizer: document.getElementById('workbench-resizer'),
            title: document.getElementById('conversation-title'),
            state: document.getElementById('connection-state'),
            notice: document.getElementById('conversation-notice'),
        };
        const state = {
            activeThreadId: null, running: false, threads: [],
            transcriptThreadId: null,
            activeRunId: null, cancelling: false,
            answeredQuestions: new Set(), pendingQuestionKey: null,
            // 发送键形态：'send'（↑ 发送）/ 'waiting'（请求在途、尚无
            // run_id）/ 'stop'（Run 在跑，■ 停止）。见 setSendMode。
            sendMode: 'send',
            // 常驻规划入口（B07-C22 §4.4）：消息有无由 Transcript 渲染
            // 维护；草稿状态由规划模块 onDraftChange 推送。
            hasMessages: false,
            draftInfo: { hasDraft: false, status: null },
        };
        const persistedOutputEnds = new Map();

        function rememberTranscriptOutputEnds(messages, offsets = persistedOutputEnds) {
            (messages || []).forEach((message) => {
                const runId = message?.run_id;
                const outputEnd = Number(message?.provenance?.output_end);
                if (!runId || !Number.isFinite(outputEnd) || outputEnd < 0) return;
                const key = String(runId);
                offsets.set(key, Math.max(offsets.get(key) || 0, outputEnd));
            });
        }

        function setConnection(kind, text) {
            elements.state.dataset.state = kind;
            const icon = kind === 'checking' ? 'fa-circle-notch fa-spin' : kind === 'ready' ? 'fa-circle-check' : 'fa-circle-exclamation';
            elements.state.replaceChildren();
            const iconNode = document.createElement('i');
            iconNode.className = `fa-solid ${icon}`;
            elements.state.append(iconNode, document.createTextNode(` ${text}`));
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

        function showCanonicalError(error) {
            const requiresLogin = error instanceof CanonicalRequestError && error.status === 401;
            setNotice(
                requiresLogin ? '请先登录后再使用智能规划。' :
                    (error?.message || '对话暂时无法继续，请稍后重试。'),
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

        // 返回个人中心/收藏链接携带当前 Thread（B07-C18 D-5）：profile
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

        /* 发送键的三态（B07-C19.1 #6）：发送与「取消生成」合并成同一位置
           的一个按钮，像 GPT 那样只换图标——
             send    ：↑ 发送，可点（点击走表单提交）；
             waiting ：请求在途但还没有 run_id，禁用 + 转圈（此时点它只会
                       打到 /runs/null/cancel，没有可取消的东西）；
             stop    ：Run 已在跑，■ 停止，可点（点击走取消，不提交表单）。
           原先是一个发送钮 + 一个独立的「取消生成」文字钮，窄屏下后者会
           被挤成两行。 */
        function setSendMode(mode) {
            state.sendMode = mode;
            const stop = mode === 'stop';
            elements.send.disabled = mode === 'waiting';
            elements.send.classList.toggle('is-stop', stop);
            elements.send.title = stop ? '停止生成' : '发送';
            elements.send.setAttribute('aria-label', stop ? '停止生成' : '发送');
            const icon = document.createElement('i');
            icon.className = stop ? 'fa-solid fa-stop'
                : (mode === 'waiting' ? 'fa-solid fa-circle-notch fa-spin' : 'fa-solid fa-arrow-up');
            icon.setAttribute('aria-hidden', 'true');
            elements.send.replaceChildren(icon);
        }

        function setBusy(busy) {
            state.running = busy;
            elements.newThread.disabled = busy;
            elements.input.disabled = busy;
            setSendMode(busy ? 'waiting' : 'send');
        }

        function messageElement(message) {
            const role = String(message.role || 'assistant').toLowerCase();
            const isUser = role === 'user';
            const wrapper = document.createElement('article');
            wrapper.className = `message ${isUser ? 'is-user' : 'is-assistant'}`;
            // P4 真机修正：交互提问行给"提问面板"形态——裸文本提问与实心
            // 用户气泡对比显得飘（用户实测"显示效果不好"）。
            if (!isUser && message.provenance?.kind === 'interaction_question') {
                wrapper.classList.add('is-question');
            }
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
            if (!isUser && window.AssistantMarkdown) {
                // P4：统一渲染管线（中文修复 + 受控块组件 + marked + 白名单
                // 净化；依赖缺失时管线内部降级纯文本，不裸奔，B07-C18 D-2）。
                window.AssistantMarkdown.paint(content, rawContent, { final: true });
            } else {
                content.textContent = rawContent;
            }
            const meta = document.createElement('time');
            meta.className = 'message-meta';
            meta.textContent = isUser ? `你 · ${formatTime(message.created_at)}` : `非遗助手 · ${formatTime(message.created_at)}`;
            body.append(content, meta);
            wrapper.append(avatar, body);
            return wrapper;
        }

        // 超长回答折叠（B07-C18 D-7）已于 C19 后续撤销：本项目的对外事件
        // 契约不暴露隐藏推理（tests/contract/test_events.py 的
        // test_no_hidden_reasoning_semantics；正式规格「progress 绝不能是
        // hidden reasoning」），前端没有可折叠的「思考过程」，被折叠的只能
        // 是用户要读的答案本身。当初加它是为了控制整页长度，而消息区已改为
        // 框内滚动，该理由不再成立。将来若做过程折叠，应落在 status/progress 层。
        function renderTranscript(messages) {
            const existing = Array.from(elements.transcript.children);
            if (state.transcriptThreadId !== state.activeThreadId) {
                elements.transcript.replaceChildren();
                existing.length = 0;
                persistedOutputEnds.clear();
                state.transcriptThreadId = state.activeThreadId;
            }
            rememberTranscriptOutputEnds(messages);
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
                const node = queues.get(key)?.shift() || messageElement(message);
                node.dataset.transcriptRole = role;
                node.dataset.transcriptContent = content;
                node.dataset.interactionId = message.provenance?.kind === 'interaction_question'
                    ? String(message.provenance.interaction_id || '') : '';
                node.classList.remove('is-pending', 'is-streaming');
                node.removeAttribute('id');
                return node;
            });
            existing.filter(node => !ordered.includes(node) && node.isConnected).forEach(node => ordered.push(node));
            ordered.forEach((node, index) => {
                const current = elements.transcript.children[index] || null;
                if (current !== node) elements.transcript.insertBefore(node, current);
            });
            Array.from(elements.transcript.children).slice(ordered.length).forEach(node => node.remove());
        }

        function renderThreads() {
            elements.threadList.replaceChildren();
            if (!state.threads.length) {
                const empty = document.createElement('p');
                empty.className = 'thread-empty';
                empty.textContent = '还没有历史对话。可以从右侧开始提问。';
                elements.threadList.append(empty);
                return;
            }
            state.threads.forEach((thread) => {
                const button = document.createElement('button');
                button.type = 'button';
                button.className = `thread-item${thread.thread_id === state.activeThreadId ? ' is-active' : ''}`;
                button.dataset.threadId = thread.thread_id;
                const title = document.createElement('span');
                title.className = 'thread-item-title';
                title.textContent = '非遗对话';
                const time = document.createElement('time');
                time.className = 'thread-item-time';
                time.textContent = formatTime(thread.updated_at);
                button.append(title, time);
                button.addEventListener('click', () => selectThread(thread.thread_id));
                elements.threadList.append(button);
            });
        }

        async function loadThreads() {
            setConnection('checking', '正在加载历史');
            const response = await canonicalRequest('/threads?limit=50');
            const payload = await response.json();
            state.threads = Array.isArray(payload.threads) ? payload.threads : [];
            renderThreads();
            setConnection('ready', '新版服务已连接');
        }

        async function loadTranscript(threadId) {
            let after = 0;
            const all = [];
            do {
                const response = await canonicalRequest(`/threads/${encodeURIComponent(threadId)}/transcript?after=${after}&limit=200`);
                const payload = await response.json();
                all.push(...(Array.isArray(payload.messages) ? payload.messages : []));
                after = payload.next_after;
            } while (after !== null && after !== undefined);
            renderTranscript(all);
        }

        async function selectThread(threadId) {
            if (state.running || !threadId) return;
            state.activeThreadId = threadId;
            updateUrl(threadId);
            elements.title.textContent = '非遗对话';
            renderThreads();
            setNotice('');
            // 交互卡跟随 Thread：挂起 Run 的卡只属于它的会话，切走即清
            //（切回时 recoverActiveRun 按 runs/active 重建）。
            dismissInteractionCard();
            // 规划草稿面板跟随当前 Thread：同 thread 恢复同一草稿（B07-C10）。
            // 等它落定再继续（B07-C19）：草稿状态/问答卡与 Transcript 同批次
            // 呈现，且后续「开始规划」建草稿不会撞上在途加载。
            await window.HeritagePlanningDraft?.sync(threadId);
            try {
                await loadTranscript(threadId);
            } catch (error) {
                renderTranscript([]);
                showCanonicalError(error);
                return;
            }
            await recoverActiveRun(threadId);
        }

        async function createThread() {
            const response = await canonicalRequest('/threads', { method: 'POST', body: JSON.stringify({ display_metadata: {} }) });
            const thread = await response.json();
            state.threads.unshift(thread);
            await selectThread(thread.thread_id);
            await loadThreads();
            return thread.thread_id;
        }

        // ── C16 受控流式：EventSource 订阅 Run 事件流 ─────────────────────
        // 服务端 SSE 帧为标准 id/event/data 三段式（Agent/api_v1/sse.py），
        // EventSource 原生获得断线自动重连 + 自动携带 Last-Event-ID；前端再按
        // lastEventId 去重防 replay 重叠。终态正文一律以 Transcript 回读校准，
        // 事件流只是过程投影。

        // D-6 固定文案词表：按错误码映射，不透传内部细节。
        function errorCopy(code) {
            if (code === 'RUN_CANCELLED') return '已按您的请求取消本次生成。';
            if (code === 'PLANNING_CAPABILITY_UNAVAILABLE') return '候选行程生成能力未装配。';
            if (code === 'MODEL_PROVIDER_UNAVAILABLE') return '对话服务暂时不可用，请稍后重试。';
            if (code === 'MODEL_PROVIDER_REJECTED') {
                return '模型这一轮返回了无法执行的操作，已停止；已记录的条件不会丢，'
                    + '直接继续或换一种说法即可。';
            }
            if (code === 'RUN_LIMIT_EXCEEDED') {
                return '这一轮对话超出了单次处理的预算上限，已停止；你最后一条输入未生效。'
                    + '已记录的条件不会丢——新开一个对话继续即可。';
            }
            return '对话暂时无法继续，请稍后重试。';
        }

        /* Run 真正在跑（拿到 run_id）时才把发送键切成「停止」；此前一律
           保持 waiting——没有 run_id 的取消请求只会打到 /runs/null/cancel。 */
        function setStopAction(active) {
            if (active) {
                state.cancelling = false;
                setSendMode('stop');
            } else if (state.sendMode === 'stop') {
                setSendMode(state.running ? 'waiting' : 'send');
            }
        }

        async function cancelActiveRun() {
            if (!state.activeRunId || state.cancelling) return;
            state.cancelling = true;
            // 置为「正在取消」：禁用 + 转圈，不提前伪造已取消。固定文案
            // 落在 title/aria-label 上（键内仍只有图标，无文字节点）。
            elements.send.disabled = true;
            elements.send.title = '正在取消…';
            elements.send.setAttribute('aria-label', '正在取消…');
            const icon = document.createElement('i');
            icon.className = 'fa-solid fa-circle-notch fa-spin';
            icon.setAttribute('aria-hidden', 'true');
            elements.send.replaceChildren(icon);
            try {
                await canonicalRequest(`/runs/${encodeURIComponent(state.activeRunId)}/cancel`, {
                    method: 'POST', body: JSON.stringify({}),
                });
                // 取消收敛是异步的：终态帧（error/RUN_CANCELLED）到达后由
                // 流程统一恢复按钮与提示，这里不提前伪造已取消。
            } catch (error) {
                state.cancelling = false;
                setSendMode('stop');
                setNotice('取消未能完成，可再次尝试或等待生成结束。', true);
            }
        }

        /* 用户消息的乐观回声（B07-C19.1 #5）：服务端要等 Run 建立才落这条
           消息，而 Run 一建立就开始推助手增量——不先把它插进对话流的话，
           屏幕上会先冒出助手气泡，用户消息得等整轮跑完的收尾 loadTranscript
           才补上（实测顺序是反的）。
           这只是把用户刚敲的原文显示出来，不伪造任何服务端事实：跑完的
           loadTranscript 用 Transcript 真相整体替换它；POST 失败时同样被
           替换掉——服务端没落这条消息，界面就不会留它。 */
        function appendPendingUserMessage(text) {
            const node = messageElement({
                role: 'user',
                content: text,
                created_at: new Date().toISOString(),
            });
            node.classList.add('is-pending');
            node.dataset.transcriptRole = 'user';
            node.dataset.transcriptContent = text;
            elements.transcript.append(node);
            elements.welcome.hidden = true;
            elements.messageList.scrollTop = elements.messageList.scrollHeight;
        }

        // ── B07-D22/P3：过程折叠行（对齐 deepseek-harness）─────────────
        // 思考与参考来源共用同一行形态：26px 行高、13px 低对比文字、无边框，
        // 默认折叠；折叠时用"末段首行"作预览（流式中带渐隐+呼吸动画），
        // 整行可点展开。摘要取"最后一个非空段落的非空首行"——思考常以
        // 空行分段，末段未完成的换行不该把预览刷成空白。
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

        // 工具活动的固定文案（B07-D22/P3，对齐 deepseek-harness 的
        // “正在读取文件/正在搜索网页”活动行）：只映射成人类可读类别，
        // 不显示工具注册名等内部标识。
        function toolActivityLabel(name) {
            const value = String(name || '');
            if (value === 'ask_user') return '正在向你确认…';
            if (value.startsWith('amap_')) return '正在查询地图信息…';
            if (value.includes('graph')) return '正在查阅知识图谱…';
            if (value.includes('knowledge')) return '正在检索非遗资料…';
            if (value.includes('favorites')) return '正在读取你的收藏…';
            if (value.includes('skill')) return '正在加载技能…';
            if (value.includes('draft') || value.includes('itinerary')
                || value.includes('planning') || value.includes('travel_report')) {
                return '正在整理行程草稿…';
            }
            if (value.includes('internet') || value.includes('webpage')
                || value.includes('search')) {
                return '正在联网检索…';
            }
            return '正在调用工具…';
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
            // B07-D22/P3：思考折叠行——默认折叠（对齐 deepseek-harness），
            // 靠末段首行预览 + 呼吸动画表达进行中。首个增量到达前整行隐藏
            // （AGENT_STREAM_THINKING=0 时服务端不投影，不留空行）。
            const thinking = buildThinkingRow();
            thinking.row.classList.add('is-running');
            thinking.row.style.display = 'none';
            // 工具活动行（P3）：长工具调用（如知识图谱检索）期间顶住
            // “界面没动静”的观感；有在途调用时显示最新一条的类别文案。
            const activityRow = document.createElement('div');
            activityRow.className = 'activity-row';
            activityRow.style.display = 'none';
            const activityIcon = document.createElement('i');
            activityIcon.className = 'process-icon fa-solid fa-circle-notch fa-spin';
            activityIcon.setAttribute('aria-hidden', 'true');
            const activityLabel = document.createElement('span');
            activityLabel.className = 'process-label';
            activityRow.append(activityIcon, activityLabel);
            const content = document.createElement('div');
            content.className = 'message-content streaming-text';
            const hint = document.createElement('p');
            hint.className = 'streaming-hint';
            hint.innerHTML = '<i class="fa-solid fa-circle-notch fa-spin" aria-hidden="true"></i> 正在回复…';
            body.append(thinking.row, activityRow, content, sourcesBox, hint);
            wrapper.append(avatar, body);
            elements.transcript.append(wrapper);
            elements.welcome.hidden = true;
            elements.messageList.scrollTop = elements.messageList.scrollHeight;
            return {
                content, hint, sourcesBox, raw: '',
                thinkingRow: thinking.row, thinkingPreview: thinking.preview,
                thinkingDot: thinking.dot, thinkingBody: thinking.body,
                activityRow, activityLabel, inflightCalls: new Set(),
            };
        }

        // B07-C17 来源引用（P4 修订：折叠行改底部 chips 行）——仅项目名称/
        // 来源类型，内部编号与定位不上界面（D-22 呈现拍板 c 的 chips 形态）；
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

        function preserveStreamingBubble(bubble) {
            if (!bubble?.content) return;
            const node = bubble.content.closest('.message');
            if (!node || !node.isConnected) return;
            const content = bubble.raw ?? bubble.content.textContent;
            if (!content) { node.remove(); return; }
            node.classList.remove('is-streaming');
            node.removeAttribute('id');
            bubble.content.classList.remove('streaming-text');
            bubble.hint.remove();
            node.dataset.transcriptRole = 'assistant';
            // dataset 存源文本（P2：流式渲染后 textContent 是渲染近似，
            // 不能回写覆盖源文本语义）。
            node.dataset.transcriptContent = content;
            // P3：思考行定格——去掉进行中动画、收起展开态（终态后的留档
            // 形态；insetSettledThinking 会在校准后补齐/归一位预览）。
            const thinking = node.querySelector('.thinking-row');
            if (thinking) {
                thinking.classList.remove('is-running');
                thinking.open = false;
            }
            const activity = node.querySelector('.activity-row');
            if (activity) activity.style.display = 'none';
        }

        // 流式节流增量 Markdown 渲染（P2）：~100ms 合并一帧，重跑统一渲染
        // 管线（P4：围栏悬置闭合、中文修复、受控块组件与 sanitize 都在
        // AssistantMarkdown 内；非终稿 final:false）。节流器唯一实现在
        // lib/assistant-markdown.js：曾因页面各自维护副本，工作台漏清
        // 定时器标志，导致正文冻结到终稿才整段出现。
        function renderStreamMarkdown(contentEl, rawText, finalPass = false) {
            if (!contentEl) return;
            if (window.AssistantMarkdown) {
                window.AssistantMarkdown.schedulePaint(contentEl, rawText, { final: finalPass });
                return;
            }
            contentEl.textContent = rawText;
        }

        // A fresh EventSource starts replay at event 0. The active Run exposes
        // the already-persisted visible prefix length (Python code points).
        function skipPersistedDeltaPrefix(text, remaining) {
            const chars = Array.from(text);
            const skipped = Math.min(chars.length, Math.max(0, remaining));
            return { text: chars.slice(skipped).join(''), remaining: remaining - skipped };
        }

        function setStreamingHint(hint, text) {
            hint.replaceChildren();
            const icon = document.createElement('i');
            icon.className = 'fa-solid fa-circle-notch fa-spin';
            icon.setAttribute('aria-hidden', 'true');
            hint.append(icon, document.createTextNode(` ${text}`));
        }

        // 打开单条 Run 的事件流。返回 close 函数供取消/终态外收尾。
        // 处理器契约：onDelta/onProgress/onSources/onDone/onError/onInteraction/onOpen/onReconnecting/onLost。
        function openRunStream(runId, handlers) {
            const source = new EventSource(`${API_BASE}/runs/${encodeURIComponent(runId)}/events`);
            let lastEventId = 0;
            let errorStreak = 0;
            let closed = false;
            const close = () => {
                if (closed) return;
                closed = true;
                source.close();
            };
            // 服务器命名帧是 MessageEvent（有 data）；原生网络错误是无 data 的
            // Event——两者同名 "error"，必须以此区分，否则网络错误会被当成
            // 服务端错误帧解析。
            const accept = (event) => {
                if (typeof event.data !== 'string') return null;
                const id = Number(event.lastEventId);
                if (!Number.isFinite(id) || id <= lastEventId) return null;
                lastEventId = id;
                try { return JSON.parse(event.data); } catch (_) { return {}; }
            };
            source.addEventListener('content_delta', (event) => {
                const payload = accept(event);
                if (payload) handlers.onDelta?.(payload);
            });
            source.addEventListener('progress', (event) => {
                const payload = accept(event);
                if (payload) handlers.onProgress?.(payload);
            });
            source.addEventListener('tool_call', (event) => {
                const payload = accept(event);
                if (payload) handlers.onToolCall?.(payload);
            });
            source.addEventListener('tool_result', (event) => {
                const payload = accept(event);
                if (payload) handlers.onToolResult?.(payload);
            });
            source.addEventListener('sources', (event) => {
                const payload = accept(event);
                if (payload) handlers.onSources?.(payload);
            });
            // B07-C22 二期：模型经 ask_user 发起结构化提问，Run 挂起等答。
            source.addEventListener('interaction_request', (event) => {
                const payload = accept(event);
                if (payload) handlers.onInteraction?.(payload);
            });
            source.addEventListener('done', (event) => {
                const payload = accept(event);
                close();
                if (payload) handlers.onDone?.(payload);
            });
            source.addEventListener('error', (event) => {
                const payload = accept(event);
                close();
                if (payload) handlers.onError?.(payload);
            });
            source.onopen = () => {
                errorStreak = 0;
                if (!closed) handlers.onOpen?.();
            };
            source.onerror = (event) => {
                // 服务器 error 终态帧也走这里，交给命名监听器处理。
                if (typeof event.data === 'string' || closed) return;
                errorStreak += 1;
                if (source.readyState === EventSource.CLOSED || errorStreak >= STREAM_ERROR_LIMIT) {
                    close();
                    handlers.onLost?.();
                    return;
                }
                handlers.onReconnecting?.();
            };
            return close;
        }

        // ── B07-C22 二期：模型 ask_user 交互卡 ─────────────────────────
        // 提交答案：POST resume。成功前卡片保持待答（按钮禁用防双发），
        // 失败恢复可重试；成功后 onSubmitted 由调用方重建流式占位。
        async function submitInteractionAnswer(runId, payload, answer) {
            await canonicalRequest(
                `/runs/${encodeURIComponent(runId)}/interactions/`
                + `${encodeURIComponent(payload.interaction_id)}/resume`,
                { method: 'POST', body: JSON.stringify({ answer }) },
            );
        }

        // 清掉交互卡（已答校准/终态/新卡替换时调用；幂等）。
        function dismissInteractionCard() {
            state.pendingQuestion?.destroy();
            state.pendingQuestion = null;
            state.pendingQuestionKey = null;
            if (elements.interactionCardBox) elements.interactionCardBox.replaceChildren();
        }

        // 渲染 ask_user 交互卡：问题 + 选项（单选点选即答/多选勾选后提交）
        // + 自由输入（allow_free_text）。答案经 resume 回注，卡片转已答态。
        // callbacks：onAnswered(answer)（提交成功后，调用方重建流式占位）、
        // getBusy()（恢复路径标记运行态）。
        function renderInteractionCard(runId, payload, callbacks = {}) {
            if (!elements.interactionCardBox) return;
            const key = runId + ':' + payload.interaction_id;
            if (state.answeredQuestions.has(key) || state.pendingQuestionKey === key) return;
            dismissInteractionCard();
            state.pendingQuestionKey = key;
        state.pendingQuestion = window.AgentInteraction.mount({
            container: elements.interactionCardBox, payload,
            onSubmit: (answer) => submitInteractionAnswer(runId, payload, answer),
            onBusy: (busy) => {
                elements.input.disabled = busy || payload.allow_free_text === false;
                setSendMode(busy ? 'waiting' : 'send');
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
            onAnswered: (answer) => {
                    state.answeredQuestions.add(key);
                    state.pendingQuestionKey = null;
                    state.pendingQuestion = null;
                    elements.input.disabled = true;
                    setStopAction(true);
                    const questionText = payload.question || payload.prompt || payload.text;
                    if (questionText) {
                        const alreadyPresent = Array.from(elements.transcript.children).some(node =>
                            node.dataset.interactionId === String(payload.interaction_id));
                        if (!alreadyPresent) {
                            const question = messageElement({ role: 'assistant', content: questionText, created_at: new Date().toISOString() });
                            question.dataset.transcriptRole = 'assistant';
                            question.dataset.transcriptContent = questionText;
                            question.dataset.interactionId = String(payload.interaction_id);
                            elements.transcript.append(question);
                        }
                    }
                    appendPendingUserMessage(answer);
                    callbacks.onAnswered?.(answer);
                    window.HeritagePlanningDraft?.sync(state.activeThreadId).catch(showCanonicalError);
                },
                onError: showCanonicalError,
                onCancel: cancelActiveRun,
            });
            elements.input.disabled = payload.allow_free_text === false;
            setSendMode('send');
            elements.interactionCardBox.scrollIntoView({ block: 'nearest' });
            if (!elements.input.disabled) elements.input.focus();
        }

        // 订阅一条 Run 直到终态。error 终态也 resolve（带 payload），只有
        // 连接层停连才 reject——调用方据此区分"服务端失败"与"连接中断"。
        function streamRun(runId, persistedOutputEnd = 0) {
            return new Promise((resolve, reject) => {
                // 挂起等答时流式占位让位于交互卡（bubble=null），resume 后
                // 重建占位继续接 content_delta——同一 SSE 连接不重开。
                let bubble = appendStreamingBubble();
                let replayPrefixRemaining = Math.max(0, Number(persistedOutputEnd) || 0);
                let thinkingText = '';
                // P4：思考时长（首个到最后一个 thinking_delta 的跨度，终态
                // 归档时作为折叠行预览前缀）与来源快照（终态重插 chips）。
                let thinkingFirstAt = 0;
                let thinkingLastAt = 0;
                let lastSources = [];
                openRunStream(runId, {
                    onToolCall: (payload) => {
                        // P3：工具活动行——记录在途调用，显示最新一条类别文案。
                        if (!bubble || !payload?.name) return;
                        bubble.inflightCalls.add(String(payload.tool_call_id || payload.name));
                        bubble.activityLabel.textContent = toolActivityLabel(payload.name);
                        bubble.activityRow.style.display = '';
                        // 双提示并存合并（真机反馈 2026-10-17）：活动行在场时
                        // 收起"正在回复…"占位——同一时刻只保留一个进行中信号。
                        bubble.hint.style.display = 'none';
                        elements.messageList.scrollTop = elements.messageList.scrollHeight;
                    },
                    onToolResult: (payload) => {
                        // P3：在途计数归零即收起活动行（并行调用按 id 一一销账）。
                        if (bubble) {
                            bubble.inflightCalls.delete(String(payload?.tool_call_id || ''));
                            if (!bubble.inflightCalls.size) {
                                bubble.activityRow.style.display = 'none';
                                // 工具全部结束而正文未至：占位提示回归，界面
                                // 不失去"还在进行"的信号。
                                if (!(bubble.raw || '')) bubble.hint.style.display = '';
                            }
                        }
                        if (payload.ok && ['start_planning', 'update_draft', 'refresh_working_itinerary', 'prepare_travel_report'].includes(payload.name)) {
                            window.HeritagePlanningDraft?.sync(state.activeThreadId).catch(showCanonicalError);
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
                        elements.messageList.scrollTop = elements.messageList.scrollHeight;
                    },
                    onThinkingDelta: (payload) => {
                        // B07-D22/P3：思考流式增量（AGENT_STREAM_THINKING=true
                        // 时服务端才投影）；折叠行只更新末段首行预览，不强制
                        // 展开（对齐 deepseek-harness：默认折叠，点开才看全文）。
                        if (!bubble || typeof payload.text !== 'string' || !payload.text) return;
                        thinkingText += payload.text;
                        const now = Date.now();
                        if (!thinkingFirstAt) thinkingFirstAt = now;
                        thinkingLastAt = now;
                        if (bubble.thinkingRow && bubble.thinkingRow.style.display === 'none') {
                            bubble.thinkingRow.style.display = '';
                        }
                        setThinkingPreview(bubble, firstLineOfLastParagraph(thinkingText));
                        bubble.thinkingBody.textContent = thinkingText;
                        elements.messageList.scrollTop = elements.messageList.scrollHeight;
                    },
                    onDelta: (payload) => {
                        if (bubble && typeof payload.text === 'string' && payload.text) {
                            const delta = skipPersistedDeltaPrefix(payload.text, replayPrefixRemaining);
                            replayPrefixRemaining = delta.remaining;
                            if (!delta.text) return;
                            // 正文开始流式：占位提示退场（正文本身就是进行中信号）。
                            bubble.hint.style.display = 'none';
                            // P2：流式节流增量 Markdown 渲染（源文本缓冲，
                            // dataset 仍存源文本以保持 transcript 校准语义）。
                            bubble.raw = (bubble.raw || '') + delta.text;
                            const node = bubble.content.closest('.message');
                            if (node) node.dataset.transcriptContent = bubble.raw;
                            renderStreamMarkdown(bubble.content, bubble.raw);
                            elements.messageList.scrollTop = elements.messageList.scrollHeight;
                        }
                    },
                    onInteraction: (payload) => {
                        // 挂起前强制刷出节流渲染的最后一帧：100ms 节流窗内的
                        // 增量若停留在未绘制状态，配合中途刷新会出现"内容缺尾"
                        // 的外观（真机 2026-10-16）。
                        if (bubble) renderStreamMarkdown(bubble.content, bubble.raw, true);
                        preserveStreamingBubble(bubble);
                        bubble = null;
                        renderInteractionCard(runId, payload, {
                            onAnswered: () => {
                                bubble = appendStreamingBubble();
                                setStreamingHint(bubble.hint, '正在继续…');
                            },
                            onStale: () => {
                                // 过期卡自毁后，本 Run 订阅仍在（挂起等待中）：
                                // 重建流式占位接住恢复后的增量，不让内容落空。
                                if (state.running && !bubble) {
                                    bubble = appendStreamingBubble();
                                    setStreamingHint(bubble.hint, '正在继续…');
                                }
                            },
                        });
                    },
                    onOpen: () => { if (bubble) setStreamingHint(bubble.hint, '正在回复…'); },
                    onReconnecting: () => { if (bubble) setStreamingHint(bubble.hint, '连接中断，正在重连…'); },
                    onLost: () => {
                        dismissInteractionCard();
                        reject(new CanonicalRequestError('连接已中断，请稍后重试。', 0, 'STREAM_LOST'));
                    },
                    onDone: (payload) => {
                        dismissInteractionCard();
                        resolve({
                            status: 'completed', payload, thinkingText,
                            thinkingDurationMs: thinkingFirstAt ? thinkingLastAt - thinkingFirstAt : 0,
                            sources: lastSources,
                        });
                    },
                    onError: (payload) => {
                        dismissInteractionCard();
                        resolve({
                            status: 'error', payload: payload || {}, thinkingText,
                            thinkingDurationMs: thinkingFirstAt ? thinkingLastAt - thinkingFirstAt : 0,
                            sources: lastSources,
                        });
                    },
                });
            });
        }

        // 终态归档辅助（P4 重构）：交互挂起会把一轮拆成多段助手消息、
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

        // 思考时长展示（P4）：秒级取整，≥60 秒用"X 分 Y 秒"；无跨度不显示。
        function formatThinkingDuration(durationMs) {
            const ms = Number(durationMs) || 0;
            if (ms <= 0) return '';
            const total = Math.max(1, Math.round(ms / 1000));
            if (total < 60) return `${total} 秒`;
            return `${Math.floor(total / 60)} 分 ${total % 60} 秒`;
        }

        // B07-D22/P3/P4：Run 终态后把思考行并入最后一条助手消息体内（对齐
        // deepseek-harness：过程行与正文同一容器）。必须在 loadTranscript
        // 之后调用——校准重建的节点才是最终形态。
        function insertSettledThinking(thinkingText, durationMs) {
            const text = (thinkingText || '').trim();
            if (!text) return;
            pruneTurnElements('.thinking-row');
            const body = lastAssistantBody();
            if (!body) return;
            const duration = formatThinkingDuration(durationMs);
            const thinking = buildThinkingRow();
            thinking.row.classList.add('is-settled');
            thinking.preview.textContent = duration ? `${duration} · ${firstLine(text)}` : firstLine(text);
            thinking.dot.style.display = '';
            thinking.body.textContent = text;
            body.prepend(thinking.row);
        }

        // P4：来源 chips 随终态归档重插——流式期间收集的 sources 不在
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
        async function settleRunOutcome(threadId, outcome, retryText) {
            if (outcome.status === 'error') {
                const currentBubble = document.getElementById('streaming-message');
                const code = outcome.payload?.code;
                setNotice(errorCopy(code), code !== 'RUN_CANCELLED');
                if (code !== 'RUN_CANCELLED' && retryText) {
                    elements.input.value = retryText;
                    elements.input.dispatchEvent(new Event('input'));
                }
                // 正文真相始终以 Transcript 为准：失败轮的非空正文也会由
                // persist_visible_output 落库，重绘时 replaceChildren 会清掉
                // 流式气泡。此前先保留气泡再重绘，同一段回答渲染两遍
                // （真机 2026-10-19）。Transcript 不可读时才保留已见内容。
                try {
                    await loadTranscript(threadId);
                } catch (_) {
                    preserveStreamingBubble({
                        content: currentBubble?.querySelector('.streaming-text'),
                        hint: currentBubble?.querySelector('.streaming-hint'),
                    });
                }
                insertSettledThinking(outcome.thinkingText, outcome.thinkingDurationMs);
                insertSettledSources(outcome.sources);
                return;
            }
            removeStreamingBubble();
            await loadTranscript(threadId);
            insertSettledThinking(outcome.thinkingText, outcome.thinkingDurationMs);
            insertSettledSources(outcome.sources);
            await loadThreads();
            await window.HeritagePlanningDraft?.sync(threadId);
        }

        // 刷新/切换 Thread 恢复：发现进行中的对话 Run 则重建订阅继续呈现；
        // 生成 Run 由规划面板的恢复链接管，这里不重复订阅。
        // B07-C22 二期：挂起等答的 Run 重建待答交互卡（不订阅流——挂起
        // 期间无事件产生），提交后经 resume 恢复并转入正常流式收尾。
        async function recoverActiveRun(threadId) {
            if (!threadId || state.running) return;
            let run = null;
            try {
                const response = await canonicalRequest(`/threads/${encodeURIComponent(threadId)}/runs/active`);
                run = (await response.json())?.run || null;
            } catch (_) {
                return; // 发现失败不阻塞页面，保持现状呈现，不伪造恢复成功。
            }
            if (!run || run.run_kind === 'generation') return;
            if (run.status === 'waiting_for_user' && run.pending_interaction) {
                setBusy(true);
                state.activeRunId = run.run_id;
                setStopAction(true);
                renderInteractionCard(run.run_id, run.pending_interaction, {
                    onAnswered: () => {
                        // resume 已被卡片提交动作发出：重建订阅接恢复后的流，
                        // 终态后走统一收尾（Transcript 校准会带出问-答消息）。
                        const streamPromise = streamRun(run.run_id, persistedOutputEnds.get(String(run.run_id)) || 0);
                        streamPromise
                            .then(async (outcome) => {
                                await settleRunOutcome(threadId, outcome, null);
                                setNotice('');
                            })
                            .catch((error) => {
                                preserveStreamingBubble({
                                    content: document.querySelector('#streaming-message .streaming-text'),
                                    hint: document.querySelector('#streaming-message .streaming-hint'),
                                });
                                try { loadTranscript(threadId); } catch (_) { /* 尽力校准 */ }
                                showCanonicalError(error);
                            })
                            .finally(() => {
                                setStopAction(false);
                                dismissInteractionCard();
                state.activeRunId = null;
                                setBusy(false);
                                elements.input.focus();
                            });
                    },
                    onStale: () => {
                        // 本分支没有活跃订阅（state.running 为假），过期卡
                        // 自毁后必须释放占位并重查当前待答问题——否则输入框
                        // 永久禁用、界面死路（对抗评审 A1）。
                        setBusy(false);
                        setStopAction(false);
                        dismissInteractionCard();
                        state.activeRunId = null;
                        recoverActiveRun(threadId);
                    },
                });
                setNotice('助手有一个问题等待你的回答。');
                return;
            }
            setBusy(true);
            setNotice('正在恢复进行中的对话…');
            state.activeRunId = run.run_id;
            setStopAction(true);
            try {
                const outcome = await streamRun(run.run_id, persistedOutputEnds.get(String(run.run_id)) || 0);
                await settleRunOutcome(threadId, outcome, null);
                setNotice('');
            } catch (error) {
                preserveStreamingBubble({
                    content: document.querySelector('#streaming-message .streaming-text'),
                    hint: document.querySelector('#streaming-message .streaming-hint'),
                });
                try { await loadTranscript(threadId); } catch (_) { /* 尽力校准 */ }
                showCanonicalError(error);
            } finally {
                setStopAction(false);
                dismissInteractionCard();
                state.activeRunId = null;
                setBusy(false);
                elements.input.focus();
            }
        }

        async function sendMessage(rawValue) {
            const text = rawValue.trim();
            if (!text) return;
            if (state.pendingQuestion) {
                const answered = await state.pendingQuestion.answer(text);
                if (answered && elements.input.value.trim() === text) clearInput();
                return;
            }
            if (state.running) return;
            if (text.length > MAX_INPUT_LENGTH) {
                setNotice(`单次消息不能超过 ${MAX_INPUT_LENGTH} 个字符。`, true);
                return;
            }
            setBusy(true);
            setNotice('');
            try {
                const threadId = state.activeThreadId || await createThread();
                clearInput();
                // 先回读既有 Transcript，再把本条消息乐观插到末尾——顺序
                // 不能反，否则 loadTranscript 的 replaceChildren 会把它清掉。
                await loadTranscript(threadId);
                appendPendingUserMessage(text);
                const response = await canonicalRequest(`/threads/${encodeURIComponent(threadId)}/runs`, {
                    method: 'POST', body: JSON.stringify({ user_input: text }),
                });
                const run = await response.json();
                state.activeRunId = run.run_id;
                setStopAction(true);
                const outcome = await streamRun(run.run_id);
                await settleRunOutcome(threadId, outcome, text);
                if (outcome.status === 'error') await loadThreads();
            } catch (error) {
                removeStreamingBubble();
                // 尽力校准：Run 可能已完成或已失败，Transcript 是唯一正文真相。
                if (state.activeThreadId) {
                    try { await loadTranscript(state.activeThreadId); } catch (_) { /* 保留错误提示 */ }
                }
                showCanonicalError(error);
                // 重试回填只在服务端明确失败（SSE error 帧，settleRunOutcome
                // 内）进行；此处可能是流中断而 Run 实际完成，不回填避免误导。
            } finally {
                setStopAction(false);
                dismissInteractionCard();
                state.activeRunId = null;
                state.cancelling = false;
                setBusy(false);
                elements.input.focus();
            }
        }

        // 输入区自增高：单行起、随输入增高，到 INPUT_MAX_HEIGHT 后容器内滚动。
        function autosizeInput() {
            elements.input.style.height = 'auto';
            elements.input.style.height = `${Math.min(elements.input.scrollHeight, INPUT_MAX_HEIGHT)}px`;
        }
        // 发送/接管后清空的统一出口：计数与高度一起归位，避免留下一个撑高的空框。
        function clearInput() {
            elements.input.value = '';
            elements.inputCount.textContent = `0 / ${MAX_INPUT_LENGTH}`;
            autosizeInput();
        }
        elements.input.addEventListener('input', () => {
            elements.inputCount.textContent = `${elements.input.value.length} / ${MAX_INPUT_LENGTH}`;
            autosizeInput();
        });
        elements.input.addEventListener('keydown', (event) => {
            if (event.key === 'Enter' && !event.shiftKey && !event.isComposing) {
                event.preventDefault();
                elements.form.requestSubmit();
            }
        });
        /* 侧栏收起/展开（B07-C19.1 #3）：收起为 72px 图标条。收起态的
           三个图标分别对应展开后的「新建对话 / 历史对话 / 我的规划」，
           后两个顺手把侧栏展回去——否则点了图标也看不到内容。 */
        function setSidebarCollapsed(collapsed) {
            if (!elements.root || !elements.sidebarToggle) return;
            elements.root.classList.toggle('is-sidebar-collapsed', collapsed);
            elements.sidebarToggle.setAttribute('aria-expanded', String(!collapsed));
            elements.sidebarToggle.title = collapsed ? '展开侧边栏' : '收起侧边栏';
            elements.sidebarToggle.setAttribute('aria-label', elements.sidebarToggle.title);
            const icon = document.createElement('i');
            icon.className = collapsed ? 'fa-solid fa-angles-right' : 'fa-solid fa-angles-left';
            icon.setAttribute('aria-hidden', 'true');
            elements.sidebarToggle.replaceChildren(icon);
        }

        elements.sidebarToggle?.addEventListener('click', () => {
            setSidebarCollapsed(!elements.root.classList.contains('is-sidebar-collapsed'));
        });
        elements.railNew?.addEventListener('click', () => { elements.newThread.click(); });
        elements.railThreads?.addEventListener('click', () => { setSidebarCollapsed(false); });
        elements.railReports?.addEventListener('click', () => { openReportList(); });
        elements.reportsEntry?.addEventListener('click', () => { openReportList(); });

        /* ── 我的规划与报告查看（B07-C20；B07-C22 §5 起三态）─────────
           右侧整幅面板：规划快照（有草稿时默认）/ 我的规划列表 / 报告
           正文三态互斥切换。报告正文用同源 iframe（sandbox="allow-scripts"，
           B07-C29 起放行报告自身脚本）以整幅高度呈现——原先嵌在 292px
           侧栏里的 420px 预览既小又常因 loading="lazy" 不进入视口而
           根本不加载。快照渲染与轮询委托给规划模块（数据同源）；面板
           隐藏/切走即停。 */
        function setReportPanelOpen(open) {
            if (!elements.reportPanel) return;
            elements.reportPanel.hidden = !open;
            elements.root?.classList.toggle('is-report-open', open);
            /* 头部的右栏开关与面板同源：容器被隐藏时按钮会随之不可见，
               但读屏仍能读到状态，故显隐两处都要写 aria-expanded。 */
            elements.reportPanelToggle?.setAttribute(
                'aria-expanded', open ? 'true' : 'false');
            /* 面板此刻才有真实宽度：把把手的 ARIA 同步到实际值。 */
            if (open) syncResizerAria();
        }

        /* ── 报告面板宽度可拖动（B07-C30）──────────────────────────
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
        function clearReportDownload() {
            if (disposeReportDownload) disposeReportDownload();
            disposeReportDownload = null;
        }
        function showSnapshot() {
            clearReportDownload();
            if (!elements.reportPanelSnapshot) { showReportList(); return; }
            elements.reportPanelViewer.hidden = true;
            if (elements.reportPanelList) elements.reportPanelList.hidden = true;
            elements.reportPanelSnapshot.hidden = false;
            if (elements.reportPanelListLink) elements.reportPanelListLink.hidden = false;
            if (elements.reportPanelTitle) elements.reportPanelTitle.textContent = '规划快照';
            if (elements.reportPanelFrame) elements.reportPanelFrame.removeAttribute('src');
            window.HeritagePlanningDraft?.setSnapshotActive?.(true);
        }

        function showReportList() {
            clearReportDownload();
            if (!elements.reportPanelViewer) return;
            elements.reportPanelViewer.hidden = true;
            if (elements.reportPanelSnapshot) elements.reportPanelSnapshot.hidden = true;
            window.HeritagePlanningDraft?.setSnapshotActive?.(false);
            if (elements.reportPanelList) elements.reportPanelList.hidden = false;
            if (elements.reportPanelListLink) elements.reportPanelListLink.hidden = true;
            if (elements.reportPanelTitle) elements.reportPanelTitle.textContent = '我的规划';
            if (elements.reportPanelFrame) elements.reportPanelFrame.removeAttribute('src');
        }

        function openReportList() {
            setReportPanelOpen(true);
            // §5.2：有草稿时面板默认呈现规划快照；列表经快照态头部入口进入。
            const drafting = window.HeritagePlanningDraft;
            if (drafting && typeof drafting.hasDraft === 'function' && drafting.hasDraft()
                    && elements.reportPanelSnapshot) {
                showSnapshot();
            } else {
                showReportList();
            }
            window.PlanningReports?.refresh();
        }

        function openReport(url, title) {
            if (!elements.reportPanelFrame) return false;
            if (!/^\/api\/v1\/artifacts\/[^/?#]+\/content$/.test(url)
                && !/^\/api\/v1\/planning\/drafts\/[0-9a-f-]{36}\/candidate\/report-preview\?expected_version=\d+&revision_id=[0-9a-f-]{36}$/.test(url)) return false;
            clearReportDownload();
            if (/^\/api\/v1\/artifacts\//.test(url)) {
                disposeReportDownload = window.HeritageReportDownload?.bind(elements.reportPanelFrame, url, title);
            }
            setReportPanelOpen(true);
            if (elements.reportPanelSnapshot) elements.reportPanelSnapshot.hidden = true;
            window.HeritagePlanningDraft?.setSnapshotActive?.(false);
            if (elements.reportPanelListLink) elements.reportPanelListLink.hidden = true;
            if (elements.reportPanelTitle) {
                elements.reportPanelTitle.textContent = title || '行程报告';
            }
            if (elements.reportPanelList) elements.reportPanelList.hidden = true;
            if (elements.reportPanelViewer) elements.reportPanelViewer.hidden = false;
            elements.reportPanelFrame.src = url;
            return true;
        }

        elements.reportPanelClose?.addEventListener('click', () => {
            setReportPanelOpen(false);
            showReportList();
        });
        elements.reportPanelBack?.addEventListener('click', () => { showReportList(); });
        elements.reportPanelListLink?.addEventListener('click', () => {
            showReportList();
            window.PlanningReports?.refresh();
        });
        /* 头部右栏开关（B07-C31）：同一按钮开/关。开走 openReportList——
           有草稿时它自会落到规划快照态；关与面板自带关闭键同路，顺带
           停掉快照轮询。 */
        elements.reportPanelToggle?.addEventListener('click', () => {
            if (elements.reportPanel && !elements.reportPanel.hidden) {
                setReportPanelOpen(false);
                showReportList();
                return;
            }
            openReportList();
        });
        initResizer();

        /* 供 planning-reports.js / planning-draft.js 打开报告；页面无面板
           （理论上不会发生）时返回 false，调用方回退为新标签打开。 */
        window.WorkbenchReportPanel = {
            open: openReport, openList: openReportList,
            /* 候选行程生成完成时由规划模块直接掀开面板落在快照态：候选
               明细只在右栏，不打开就等于看不见。 */
            openSnapshot: function () {
                if (!elements.reportPanel) return false;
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
            if (state.sendMode === 'stop') return;
            sendMessage(elements.input.value);
        });
        elements.newThread.addEventListener('click', async () => {
            if (state.running) return;
            try { await createThread(); elements.input.focus(); }
            catch (error) { showCanonicalError(error); }
        });
        elements.refreshThreads.addEventListener('click', async () => {
            try { await loadThreads(); }
            catch (error) { showCanonicalError(error); }
        });
        // 同一个发送键：停止态下点击走取消，并阻止它提交表单。
        elements.send.addEventListener('click', (event) => {
            if (state.sendMode !== 'stop') return;
            event.preventDefault();
            cancelActiveRun();
        });
        // 「开始规划」（B07-C19 D-5）：走规划模块既有的幂等 create-or-get
        // 建草稿；成功即固定操作条出现、收藏问答卡入流，不新增端点。
        // B07-C22 §4.4 起欢迎卡入口与底部 chip 共用同一路径。
        document.querySelectorAll('.suggestion').forEach((button) => button.addEventListener('click', () => {
            elements.input.value = button.dataset.prompt || '';
            elements.input.dispatchEvent(new Event('input'));
            elements.input.focus();
        }));

        // 规划草稿面板：绑定到当前 Thread（由 selectThread 触发 sync 加载；
        // autoLoad:false 避免在 Thread 未定时按"最近草稿"误选）。
        window.HeritagePlanningDraft?.init(
            document.querySelectorAll('[data-ph-plan-panel="1"]'),
            { autoLoad: false, getThreadId: () => state.activeThreadId },
        );
        // 右栏规划快照（B07-C22 §5）：渲染委托给规划模块（数据同源），
        // 显隐与轮询启停由本模块的三态切换驱动。
        window.HeritagePlanningDraft?.bindSnapshot?.(elements.reportPanelSnapshot);
        window.HeritagePlanningDraft?.onReportRequest?.(async ({ threadId, text }) => {
            if (state.running || state.pendingQuestion) throw new Error('请先完成当前对话，再制作攻略。');
            if (state.activeThreadId !== threadId) throw new Error('会话已切换，请重试。');
            const pendingInput = elements.input.value;
            try { await sendMessage(text); }
            finally {
                if (pendingInput && (!elements.input.value || elements.input.value === text)) {
                    elements.input.value = pendingInput;
                    elements.input.dispatchEvent(new Event('input'));
                }
            }
        });
        // 生成 Run 终态入主链（C16 D-4）：候选就绪/失败/取消在消息流给一行
        // 引导，消除旁路静默变化。引导语点面板名而非方位（B07-C32）：候选
        // 明细只在「规划快照」里，而那块面板在窄屏（≤820px）会落到对话
        // 下方，「下方」在桌面端是错的、「右侧」在窄屏是错的。
        window.HeritagePlanningDraft?.onGenerationTerminal?.((info) => {
            if (info.kind === 'done') setNotice('候选行程已生成，请在「规划快照」中查看与确认。');
            else if (info.kind === 'cancelled') setNotice('已按您的请求取消本次生成。');
            else if (info.kind === 'blocked') setNotice('路线未通过质量校验，诊断已保留。请继续和助手讨论调整，再重新生成。', true);
            else setNotice('候选行程生成未完成，可调整规划后重新生成。', true);
        });

        async function initialize() {
            try {
                await loadThreads();
                const requested = new URL(window.location.href).searchParams.get('thread');
                const initialThread = state.threads.some((thread) => thread.thread_id === requested) ? requested : state.threads[0]?.thread_id;
                if (initialThread) await selectThread(initialThread);
                else {
                    renderTranscript([]);
                    window.HeritagePlanningDraft?.sync(null);
                }
            } catch (error) {
                renderTranscript([]);
                elements.threadList.replaceChildren();
                const message = document.createElement('p');
                message.className = 'thread-empty';
                const requiresLogin = showCanonicalError(error);
                message.textContent = requiresLogin
                    ? '请先登录后查看你的新版对话历史。'
                    : '新版对话服务尚未连接。待部署入口接通后，可在这里查看历史对话。';
                elements.threadList.append(message);
                if (!requiresLogin) setConnection('error', '服务尚未连接');
                // 面板显示自身错误态（收藏/草稿读取失败文案），避免打开后全空白。
                window.HeritagePlanningDraft?.sync(null);
            }
        }
        initialize();
    }

    document.addEventListener('DOMContentLoaded', setupWorkbench);
}());
