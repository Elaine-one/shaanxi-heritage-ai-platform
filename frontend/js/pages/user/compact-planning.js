(function () {
    'use strict';
    // 个人中心简略对话（canonical /api/v1）：C16 起与工作台同为 EventSource
    // 受控流式（增量上屏 + lastEventId 去重 + 终态 Transcript 校准），
    // 支持取消与刷新恢复；Markdown 渲染与 agent-workbench.js 同一守卫。
    //
    // B07-C19 D-1：本入口是**纯对话**——不再绑定规划草稿面板，也不再有
    // 「规划接管」分支（草稿识别/建草稿+识别）。规划写入能力整体收敛到
    // 完整工作台（右上角 ↗ 进入，链接携带当前 Thread）。
    //
    // 与工作台的差异只在左侧历史栏的默认展开态：本入口默认收起（46px
    // 图标条），工作台默认展开。消息行、头像、输入区两侧同款。
    const api = '/api/v1';
    const STREAM_ERROR_LIMIT = 8;
    // 与 compact-planning.css 中 .planning-compact-composer textarea 的
    // max-height 保持一致：到顶后不再增高，改为容器内滚动。
    const INPUT_MAX_HEIGHT = 168;
    const state = { threadId: null, running: false, activeRunId: null, answeredQuestions: new Set(), pendingQuestionKey: null };
    let transcriptThreadId = null;
    const persistedOutputEnds = new Map();
    function rememberTranscriptOutputEnds(messages, offsets = persistedOutputEnds) {
        (messages || []).forEach(message => {
            const runId = message?.run_id;
            const outputEnd = Number(message?.provenance?.output_end);
            if (!runId || !Number.isFinite(outputEnd) || outputEnd < 0) return;
            const key = String(runId);
            offsets.set(key, Math.max(offsets.get(key) || 0, outputEnd));
        });
    }
    const threads = { items: [], activeId: null };
    const $ = (id) => document.getElementById(id);
    const token = () => document.cookie.split(';').map(v => v.trim()).find(v => v.startsWith('csrftoken='))?.slice(10) || '';
    async function csrf() { if (token()) return token(); await fetch('/api/auth/csrf/', { credentials: 'include' }); return token(); }
    async function request(path, options = {}) {
        const headers = new Headers(options.headers || {});
        if (options.body) { headers.set('Content-Type', 'application/json'); headers.set('X-CSRFToken', await csrf()); }
        const r = await fetch(api + path, { ...options, headers, credentials: 'include' });
        if (!r.ok) { let p = {}; try { p = await r.json(); } catch (_) {} const e = new Error(p.message || '请求未完成'); e.code = p.code; throw e; }
        return r;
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
    // 时降级纯文本），不做无守卫的 innerHTML（B07-C18 D-2）。
    function add(role, text, isPending) {
        const box = $('planning-compact-messages');
        box.querySelector('.planning-compact-empty')?.remove();
        const { row, bubble } = buildRow(role);
        // 乐观回声标记（B07-C22 §4.5）：本地先显示、尚未经 Transcript 校准
        // 的用户消息，与工作台 .is-pending 同语义（样式降透明度）。
        if (isPending) row.classList.add('is-pending');
        row.dataset.transcriptRole = role;
        row.dataset.transcriptContent = text || '';
        // assistant 正文与 agent-workbench.js 同一渲染管线（P4：
        // AssistantMarkdown——中文修复、受控块组件、marked 结果必经
        // Sanitizer 白名单净化；依赖缺失时管线内部降级纯文本，B07-C18 D-2）。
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
        tip.textContent = '要安排完整行程、把路线与预算整理成一份能带出门的 HTML 攻略，'
            + '点右上角 ↗ 进入完整工作台。';
        node.append(title, intro, tip);
        return node;
    }

    // ── 对话历史（与完整工作台同源，只读同一份 /threads）──────────
    function formatTime(value) {
        const date = new Date(value);
        if (Number.isNaN(date.getTime())) return '刚刚';
        return new Intl.DateTimeFormat('zh-CN', { month: 'numeric', day: 'numeric', hour: '2-digit', minute: '2-digit' }).format(date);
    }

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
            // 标题与工作台同口径：Thread 暂无用户可命名标题，统一展示「非遗对话」。
            title.textContent = '非遗对话';
            const time = document.createElement('time');
            time.className = 'planning-compact-thread-time';
            time.textContent = formatTime(thread.updated_at);
            button.append(title, time);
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
        link.href = state.threadId
            ? `agent-workbench.html?thread=${encodeURIComponent(state.threadId)}`
            : 'agent-workbench.html';
    }

    // 切换会话：生成中不允许切走（在途 Run 的终态会落到错误的会话上）。
    async function selectThread(threadId) {
        if (!threadId || state.running || threadId === state.threadId) return;
        state.threadId = threadId;
        threads.activeId = threadId;
        renderThreads();
        syncOpenFull();
        $('planning-compact-status').textContent = '正在加载对话…';
        try {
            await renderTranscript(threadId);
            await state.recoverActive?.();
            $('planning-compact-status').textContent = '对话会保存到新版对话历史';
        } catch (_) {
            $('planning-compact-status').textContent = '这段对话暂时打不开';
        }
    }

    function startNewThread(focus = true) {
        if (state.running) return;
        // 不在服务端建空 Thread：首条消息发出时由 send() 统一创建，
        // 避免留下没有内容的会话。
        state.threadId = null;
        transcriptThreadId = null;
        threads.activeId = null;
        renderThreads();
        syncOpenFull();
        $('planning-compact-messages').replaceChildren(emptyStateNode());
        $('planning-compact-status').textContent = '对话会保存到新版对话历史';
        autosizeInput();
        if (focus) $('planning-compact-input')?.focus();
    }

    function statusCopy(code) {
        if (code === 'RUN_CANCELLED') return '已按您的请求取消本次生成';
        if (code === 'PLANNING_CAPABILITY_UNAVAILABLE') return '候选行程生成能力未装配';
        if (code === 'MODEL_PROVIDER_UNAVAILABLE') return '对话服务暂时不可用，请稍后重试';
        if (code === 'MODEL_PROVIDER_REJECTED') {
            return '模型这一轮返回了无法执行的操作，已停止；已记录的条件不会丢，'
                + '直接继续或换一种说法即可';
        }
        if (code === 'RUN_LIMIT_EXCEEDED') {
            return '这一轮超出了单次处理上限，已停止；最后一条输入未生效。'
                + '已记录的条件不会丢，新开对话继续即可';
        }
        return '对话暂时无法继续，请稍后重试';
    }
    // Python output_end counts Unicode code points; Array.from mirrors that
    // when trimming replay deltas split across multiple SSE frames.
    function skipPersistedDeltaPrefix(text, remaining) {
        const chars = Array.from(text);
        const skipped = Math.min(chars.length, Math.max(0, remaining));
        return { text: chars.slice(skipped).join(''), remaining: remaining - skipped };
    }
    // P4：流式渲染走统一管线（围栏悬置闭合、中文修复、受控块组件都在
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

    // ── B07-D22/P3：过程折叠行（与工作台同源，对齐 deepseek-harness）────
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

    // 思考时长展示（P4，与工作台同源）：秒级取整，≥60 秒用"X 分 Y 秒"。
    function formatThinkingDuration(durationMs) {
        const ms = Number(durationMs) || 0;
        if (ms <= 0) return '';
        const total = Math.max(1, Math.round(ms / 1000));
        if (total < 60) return `${total} 秒`;
        return `${Math.floor(total / 60)} 分 ${total % 60} 秒`;
    }

    // 工具活动固定文案（与工作台同源）：只映射人类可读类别，不显示
    // 工具注册名等内部标识。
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
        const button = $('planning-compact-cancel'); if (!button) return;
        button.hidden = !visible;
        if (visible) { button.disabled = false; button.textContent = '取消生成'; }
    }
    async function cancelRun() {
        if (!state.activeRunId) return;
        const button = $('planning-compact-cancel');
        if (button) { button.disabled = true; button.textContent = '正在取消…'; }
        try {
            await request(`/runs/${encodeURIComponent(state.activeRunId)}/cancel`, { method: 'POST', body: JSON.stringify({}) });
            // 取消收敛异步：终态帧到达后统一恢复按钮与提示。
        } catch (_) {
            showCancel(true);
            $('planning-compact-status').textContent = '取消未能完成，可再次尝试';
        }
    }
    // EventSource 订阅至终态：error 终态 resolve({code})，停连 reject。
    // 过程增量以 textContent 追加；终态后由调用方回读 Transcript 校准。
    function streamRun(runId, pendingInteraction = null, persistedOutputEnd = 0) {
        return new Promise((resolve, reject) => {
            const box = $('planning-compact-messages');
            let { row, bubble } = buildRow('assistant');
            bubble.classList.add('is-streaming');
            row.id = 'planning-compact-streaming';
            row.dataset.transcriptRole = 'assistant'; row.dataset.transcriptContent = '';
            // B07-D22/P3：思考折叠行——默认折叠，靠末段首行预览 +
            // 呼吸动画表达进行中（对齐 deepseek-harness）。首个增量到达前
            // 整行隐藏（开关关闭时不投影思考，不留空行）。
            let thinkingText = '';
            // P4：思考时长（首末 thinking_delta 跨度），终态归档作预览前缀。
            let thinkingFirstAt = 0;
            let thinkingLastAt = 0;
            const thinking = buildThinkingRow();
            thinking.row.classList.add('is-running');
            thinking.row.style.display = 'none';
            // 工具活动行（P3）：长工具调用期间顶住“界面没动静”的观感。
            const activityRow = document.createElement('div');
            activityRow.className = 'activity-row';
            activityRow.style.display = 'none';
            const activityIcon = document.createElement('i');
            activityIcon.className = 'process-icon fa-solid fa-circle-notch fa-spin';
            activityIcon.setAttribute('aria-hidden', 'true');
            const activityLabel = document.createElement('span');
            activityLabel.className = 'process-label';
            activityRow.append(activityIcon, activityLabel);
            const inflightCalls = new Set();
            bubble.before(thinking.row);
            bubble.before(activityRow);
            let raw = '';
            let replayPrefixRemaining = Math.max(0, Number(persistedOutputEnd) || 0);
            box.appendChild(row); box.scrollTop = box.scrollHeight;
            let lastEventId = 0; let errorStreak = 0; let closed = false;
            const es = new EventSource(`${api}/runs/${encodeURIComponent(runId)}/events`);
            const close = () => { if (!closed) { closed = true; es.close(); } };
            const accept = (event) => {
                if (typeof event.data !== 'string') return null;
                const id = Number(event.lastEventId);
                if (!Number.isFinite(id) || id <= lastEventId) return null;
                lastEventId = id;
                try { return JSON.parse(event.data); } catch (_) { return {}; }
            };
            const question = (payload) => {
                const key = runId + ':' + payload.interaction_id;
                if (state.answeredQuestions.has(key) || state.pendingQuestionKey === key) return;
                state.pendingQuestionKey = key;
                // 挂起前强制刷出节流渲染的最后一帧（防"内容缺尾"外观）。
                if (window.AssistantMarkdown) {
                    window.AssistantMarkdown.schedulePaint(bubble, raw, { final: true });
                } else {
                    bubble.textContent = raw;
                }
                // ask_user 前的可见正文本身就是助手消息，转为普通消息保留。
                if (bubble.textContent) {
                    row.classList.remove('is-streaming'); row.removeAttribute('id');
                    bubble.classList.remove('is-streaming');
                    row.dataset.transcriptRole = 'assistant';
                    row.dataset.transcriptContent = bubble.textContent;
                } else row.remove();
                state.pendingQuestion?.destroy();
                const cardBox = document.createElement('div');
                cardBox.className = 'interaction-card-box';
                box.append(cardBox);
                state.pendingQuestion = window.AgentInteraction.mount({
                    container: cardBox, payload,
                    onSubmit: async (answer) => {
                        await request('/runs/' + encodeURIComponent(runId)
                            + '/interactions/' + encodeURIComponent(payload.interaction_id)
                            + '/resume', { method: 'POST', body: JSON.stringify({ answer }) });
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
                        state.answeredQuestions.add(key); state.pendingQuestionKey = null;
                        state.pendingQuestion = null; cardBox.remove();
                        const questionText = payload.question || payload.prompt || payload.text;
                        const alreadyPresent = Array.from(box.children).some(node =>
                            node.dataset.interactionId === String(payload.interaction_id));
                        if (questionText && !alreadyPresent) {
                            add('assistant', questionText);
                            box.lastElementChild.classList.add('is-question');
                            box.lastElementChild.dataset.interactionId = String(payload.interaction_id);
                        }
                        add('user', answer, true);
                        ({ row, bubble } = buildRow('assistant'));
                        row.id = 'planning-compact-streaming';
                        row.dataset.transcriptRole = 'assistant'; row.dataset.transcriptContent = '';
                        bubble.classList.add('is-streaming'); box.append(row);
                        state.setSendBusy?.(true);
                        $('planning-compact-input').disabled = false;
                        $('planning-compact-status').textContent = '正在回复…';
                    },
                    onError: (error) => { $('planning-compact-status').textContent = error.message; },
                    onCancel: cancelRun,
                });
                state.setSendBusy?.(false);
                $('planning-compact-input').disabled = payload.allow_free_text === false;
                $('planning-compact-status').textContent = '助手正在等你的回答';
                box.scrollTop = box.scrollHeight;
            };
            if (pendingInteraction) question(pendingInteraction);
            es.addEventListener('interaction_request', (event) => {
                const payload = accept(event);
                if (payload) question(payload);
            });
            es.addEventListener('thinking_delta', (event) => {
                const p = accept(event);
                if (p && typeof p.text === 'string' && p.text) {
                    thinkingText += p.text;
                    const now = Date.now();
                    if (!thinkingFirstAt) thinkingFirstAt = now;
                    thinkingLastAt = now;
                    if (thinking.row.style.display === 'none') thinking.row.style.display = '';
                    thinking.preview.textContent = firstLineOfLastParagraph(thinkingText);
                    thinking.dot.style.display = thinking.preview.textContent ? '' : 'none';
                    thinking.body.textContent = thinkingText;
                    // 不强制展开：默认折叠，用户点开才看全文。
                    box.scrollTop = box.scrollHeight;
                }
            });
            es.addEventListener('content_delta', (event) => {
                const p = accept(event);
                if (p && typeof p.text === 'string' && p.text) {
                    const delta = skipPersistedDeltaPrefix(p.text, replayPrefixRemaining);
                    replayPrefixRemaining = delta.remaining;
                    if (!delta.text) return;
                    // P2：流式节流增量 Markdown（源文本缓冲，dataset 存源文本）。
                    raw += delta.text;
                    row.dataset.transcriptContent = raw;
                    scheduleStreamMarkdown(bubble, raw, () => {
                        box.scrollTop = box.scrollHeight;
                    });
                }
            });
            es.addEventListener('tool_call', (event) => {
                const p = accept(event);
                if (p?.name) {
                    inflightCalls.add(String(p.tool_call_id || p.name));
                    activityLabel.textContent = toolActivityLabel(p.name);
                    activityRow.style.display = '';
                    box.scrollTop = box.scrollHeight;
                }
            });
            es.addEventListener('tool_result', (event) => {
                const p = accept(event);
                // P3：在途计数归零即收起活动行（并行调用按 id 一一销账）。
                inflightCalls.delete(String(p?.tool_call_id || ''));
                if (!inflightCalls.size) activityRow.style.display = 'none';
                if (p?.ok && ['start_planning', 'update_draft', 'refresh_working_itinerary', 'prepare_travel_report'].includes(p.name)) {
                    window.HeritagePlanningDraft?.sync(state.threadId).catch(() => {});
                }
            });
            es.addEventListener('done', (event) => { const p = accept(event); close(); resolve({ code: p?.code ?? null, thinkingText, thinkingDurationMs: thinkingFirstAt ? thinkingLastAt - thinkingFirstAt : 0 }); });
            es.addEventListener('error', (event) => { const p = accept(event); close(); resolve({ code: p?.code ?? 'REQUEST_FAILED', thinkingText, thinkingDurationMs: thinkingFirstAt ? thinkingLastAt - thinkingFirstAt : 0 }); });
            es.onerror = (event) => {
                if (typeof event.data === 'string' || closed) return;
                errorStreak += 1;
                if (es.readyState === EventSource.CLOSED || errorStreak >= STREAM_ERROR_LIMIT) { close(); row.classList.remove('is-streaming'); row.removeAttribute('id'); bubble.classList.remove('is-streaming'); reject(new Error('连接已中断，请稍后重试')); }
            };
        });
    }
    async function settleRun(run, threadId, pendingText) {
        state.pendingQuestion?.destroy(); state.pendingQuestion = null; state.pendingQuestionKey = null;
        state.activeRunId = null; showCancel(false);
        const seen = await renderTranscript(threadId);
        // 乐观回声防护（B07-C22 §4.5）：服务端在 POST /runs 内同步落库用户
        // 消息后才返回（时序已核实），重读结果应必然含它；极端时序下若缺
        // 失，保留 pending 回声等下一轮校准，不让刚发的话从屏幕上消失。
        if (pendingText && !(seen || []).some(m => m.role === 'user' && (m.content || '') === pendingText)) {
            add('user', pendingText, true);
        }
        // B07-D22/P3：思考行并入最后一条助手消息体内（与工作台同型）；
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
                const duration = formatThinkingDuration(run?.thinkingDurationMs);
                settled.preview.textContent = duration ? `${duration} · ${firstLine(think)}` : firstLine(think);
                settled.dot.style.display = '';
                settled.body.textContent = think;
                body.prepend(settled.row);
            }
        }
        return run?.code || null;
    }
    // Transcript 回读渲染（请求成功才清空旧内容，失败保留原状）。
    // 返回渲染的消息数组，供调用方做乐观回声的缺失校验。
    async function renderTranscript(threadId) {
        const tr = await request(`/threads/${threadId}/transcript?after=0&limit=200`);
        const data = await tr.json();
        const box = $('planning-compact-messages');
        const messages = data.items || data.messages || [];
        let existing = Array.from(box.children);
        if (transcriptThreadId !== threadId) {
            box.replaceChildren(); existing = []; transcriptThreadId = threadId;
            persistedOutputEnds.clear();
        }
        rememberTranscriptOutputEnds(messages);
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
                if (role === 'assistant' && window.AssistantMarkdown) {
                    window.AssistantMarkdown.paint(bubble, content, { final: true });
                } else bubble.textContent = content;
            }
            node.dataset.interactionId = m.provenance?.kind === 'interaction_question'
                ? String(m.provenance.interaction_id || '') : '';
            return node;
        });
        existing.filter(node => !ordered.includes(node) && node.isConnected).forEach(node => ordered.push(node));
        ordered.forEach((node, index) => {
            const current = box.children[index] || null;
            if (current !== node) box.insertBefore(node, current);
        });
        Array.from(box.children).slice(ordered.length).forEach(node => node.remove());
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
        // 无指定会话：按产品约定默认开新会话（2026-10-19 用户拍板）。
        // 旧对话不再自动恢复，需要时从左侧历史栏打开；历史列表已在
        // loadThreads() 中渲染，startNewThread 不会清空它。
        startNewThread(false);
    }
    async function send(text) {
        if (!state.threadId) {
            const r = await request('/threads', { method: 'POST', body: JSON.stringify({ display_metadata: {} }) });
            const t = await r.json();
            state.threadId = t.thread_id || t.id;
            threads.activeId = state.threadId;
            syncOpenFull();
        }
        const run = await request(`/threads/${state.threadId}/runs`, { method: 'POST', body: JSON.stringify({ user_input: text }) });
        const info = await run.json();
        state.activeRunId = info.run_id; showCancel(true);
        const outcome = await streamRun(info.run_id);
        const code = await settleRun(outcome, state.threadId, text);
        // 首条消息后本会话才在服务端存在，落地后刷新列表。
        try { await loadThreads(); } catch (_) {}
        return code;
    }
    document.addEventListener('DOMContentLoaded', () => {
        const form = $('planning-compact-form'); if (!form) return;
        const input = $('planning-compact-input');
        const button = $('planning-compact-send');
        // 圆形图标钮：空闲态是向上箭头，生成中换成转圈并禁用——32px 的圆钮
        // 放不下「生成中…」这类文案，状态改由图标表达（可及名走 aria-label）。
        function setSendBusy(busy) {
            button.disabled = busy;
            button.replaceChildren();
            const icon = document.createElement('i');
            icon.setAttribute('aria-hidden', 'true');
            icon.className = busy ? 'fa-solid fa-circle-notch fa-spin' : 'fa-solid fa-arrow-up';
            button.append(icon);
        }
        state.setSendBusy = setSendBusy;
        window.HeritagePlanningDraft?.onReportRequest?.(async ({ threadId, text }) => {
            if (state.running || state.pendingQuestion) throw new Error('请先完成当前对话，再制作攻略。');
            if (state.threadId !== threadId) throw new Error('会话已切换，请重试。');
            state.running = true; setSendBusy(true); add('user', text);
            try { await send(text); }
            finally {
                state.running = false; state.activeRunId = null;
                showCancel(false); setSendBusy(false);
            }
        });
        state.recoverActive = recoverActive;
        input.addEventListener('input', () => {
            $('planning-compact-count').textContent = `${input.value.length} / 4000`;
            autosizeInput();
        });
        input.addEventListener('keydown', e => { if (e.key === 'Enter' && !e.shiftKey && !e.isComposing) { e.preventDefault(); form.requestSubmit(); } });
        $('planning-compact-cancel')?.addEventListener('click', () => { cancelRun(); });
        // 历史栏显隐：收起/展开是两个独立按钮（窄条上的展开钮、标题行里的
        // 收起钮），由同一个出口改写状态，避免两处各写一份 dataset 逻辑。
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
        $('planning-compact-history-toggle')?.addEventListener('click', () => setHistoryExpanded(true));
        $('planning-compact-history-collapse')?.addEventListener('click', () => setHistoryExpanded(false));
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
            let active = null;
            try { active = (await (await request(`/threads/${state.threadId}/runs/active`)).json())?.run || null; } catch (_) { return; }
            if (!active || active.run_kind === 'generation') return;
            state.running = true; setSendBusy(true);
            showCancel(true); state.activeRunId = active.run_id;
            $('planning-compact-status').textContent = '正在恢复进行中的对话…';
            try {
                const outcome = await streamRun(active.run_id, active.pending_interaction,
                    persistedOutputEnds.get(String(active.run_id)) || 0);
                const code = await settleRun(outcome, state.threadId);
                $('planning-compact-status').textContent = code ? statusCopy(code) : '对话会保存到新版对话历史';
            } catch (_) {
                document.getElementById('planning-compact-streaming')?.remove();
                $('planning-compact-status').textContent = '连接已中断，请稍后重试';
            } finally {
                state.running = false; state.activeRunId = null; showCancel(false);
                state.pendingQuestion?.destroy(); state.pendingQuestion = null; state.pendingQuestionKey = null;
                input.disabled = false;
                setSendBusy(false);
            }
        }
        form.addEventListener('submit', async e => {
            e.preventDefault();
            const text = input.value.trim();
            if (!text) return;
            if (state.pendingQuestion) {
                const answered = await state.pendingQuestion.answer(text);
                if (answered && input.value.trim() === text) {
                    input.value = ''; input.dispatchEvent(new Event('input'));
                }
                return;
            }
            if (state.running) return;
            state.running = true; setSendBusy(true);
            add('user', text); input.value = ''; $('planning-compact-count').textContent = '0 / 4000'; $('planning-compact-status').textContent = '正在回复…';
            autosizeInput();
            try {
                const code = await send(text);
                $('planning-compact-status').textContent = code ? statusCopy(code) : '对话会保存到新版对话历史';
            } catch (err) {
                document.getElementById('planning-compact-streaming')?.remove();
                add('assistant', err.message);
                $('planning-compact-status').textContent = '发送失败，请重试';
            } finally {
                state.running = false; state.activeRunId = null; showCancel(false);
                setSendBusy(false);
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
