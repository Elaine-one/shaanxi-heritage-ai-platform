(() => {
    'use strict';

    if (document.querySelector('knowledge-assistant')) return;
    const host = document.createElement('knowledge-assistant');
    const shadow = host.attachShadow({ mode: 'open' });
    shadow.innerHTML = `
        <link rel="stylesheet" href="/css/components/knowledge-assistant.css?v=20261230-2">
        <button class="launcher" type="button" aria-label="非遗问答" title="非遗问答"
                aria-expanded="false" aria-controls="assistant-panel">
            <span class="character" aria-hidden="true">
                <img class="character-art" src="/css/components/knowledge-assistant/tiger.webp" alt="">
            </span>
            <span class="peek" aria-hidden="true"></span>
            <span class="wake" aria-hidden="true">
                <svg viewBox="0 0 32 32" width="22" height="22" fill="currentColor">
                    <ellipse cx="5" cy="13" rx="3" ry="4" transform="rotate(-25 5 13)"/>
                    <ellipse cx="12" cy="7" rx="3.3" ry="4.5"/>
                    <ellipse cx="21" cy="7" rx="3.3" ry="4.5"/>
                    <ellipse cx="27" cy="13" rx="3" ry="4" transform="rotate(25 27 13)"/>
                    <path d="M16 13C11 13 6 20 6 24S10 29 13 28Q16 27 19 28C23 29 26 28 26 24S21 13 16 13Z"/>
                </svg>
            </span>
            <span class="launcher-hint" aria-hidden="true" hidden></span>
        </button>
        <button type="button" class="tuck" title="隐藏小老虎，点击爪印唤醒" aria-label="隐藏小老虎">
            <svg viewBox="0 0 20 20" width="18" height="18" fill="none" stroke="currentColor"
                 stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
                <path d="m5 5 5 5-5 5m6-10 5 5-5 5"/>
            </svg>
        </button>
        <section class="panel" id="assistant-panel" aria-labelledby="assistant-title" tabindex="-1" hidden>
            <div class="heading">
                <h2 id="assistant-title">非遗小助手</h2>
                <button class="latest" type="button" hidden>跳到最新</button>
                <button class="reset" type="button" aria-label="新建对话" title="新建对话" hidden></button>
                <button class="hide-assistant" type="button" title="隐藏小老虎，点击爪印唤醒">隐藏</button>
                <button class="close" type="button" aria-label="收起非遗问答" title="收起非遗问答"></button>
            </div>
            <div class="reading-area">
                <div class="body">
                    <div class="welcome">
                        <div class="greeting">
                            <div>
                                <h3>想了解哪项非遗？</h3>
                                <p>聊聊陕西的技艺、戏曲和民俗。</p>
                            </div>
                            <span class="character" aria-hidden="true">
                                <img class="character-art" src="/css/components/knowledge-assistant/tiger-welcome.webp" loading="lazy" alt="">
                            </span>
                        </div>
                        <div class="examples" aria-label="示例问题">
                            <button type="button">陕西皮影戏有什么特色？</button>
                            <button type="button">华阴老腔如何表演？</button>
                            <button type="button">安塞腰鼓有哪些表演特点？</button>
                        </div>
                    </div>
                    <div class="transcript" hidden></div>
                </div>
            </div>
            <form>
                <label for="assistant-question">你的问题</label>
                <div class="composer">
                    <textarea id="assistant-question" rows="1" maxlength="500" required
                              placeholder="问一个非遗问题…"></textarea>
                    <button class="send" type="submit" aria-label="提问" disabled></button>
                </div>
            </form>
        </section>
        <template id="assistant-turn">
            <article class="result" tabindex="-1">
                <p class="question"></p>
                <div class="answer"></div>
                <p class="answer-status" role="status"></p>
                <span class="turn-end" aria-hidden="true"></span>
                <div class="resources"></div>
                <details class="sources" hidden><summary>查看出处</summary><ol></ol></details>
            </article>
        </template>
    `;
    const $ = selector => shadow.querySelector(selector);
    const launcher = $('.launcher');
    const tuck = $('.tuck');
    const hint = $('.launcher-hint');
    const panel = $('.panel');
    const form = $('form');
    const input = $('textarea');
    const submit = $('.send');
    const reset = $('.reset');
    const latest = $('.latest');
    const welcome = $('.welcome');
    const transcript = $('.transcript');
    const turnTemplate = $('template');
    const body = $('.body');
    const characterStage = $('.greeting .character');
    const reducedMotion = matchMedia('(prefers-reduced-motion: reduce)');
    const greetings = [
        '想看看陕西皮影怎么演吗？',
        '想聊聊华阴老腔吗？',
        '安塞腰鼓的鼓点有什么讲究？',
    ];
    let pending = false;
    let greetingTimer;
    let dismissTimer;
    let markdownReady;
    const previousTurns = [];
    const shownProjects = new Set();

    function hideGreeting() {
        clearTimeout(greetingTimer);
        clearTimeout(dismissTimer);
        hint.hidden = true;
        host.removeAttribute('data-greeting');
    }

    function scheduleGreeting() {
        if (document.hidden || reducedMotion.matches || !greetings.length) return;
        greetingTimer = setTimeout(() => {
            if (host.dataset.dock || !panel.hidden || !launcher.matches(':hover')) return;
            const index = Math.floor(Math.random() * greetings.length);
            hint.textContent = greetings.splice(index, 1)[0];
            hint.hidden = false;
            host.setAttribute('data-greeting', '');
            dismissTimer = setTimeout(hideGreeting, 4200);
        }, 1100);
    }

    // 主动隐藏是持久偏好。自动收起只在本标签页记住，避免每次跳转都重新出场。
    const hiddenKey = 'knowledge-assistant.hidden';
    const seenKey = 'knowledge-assistant.seen';
    let restTimer, hoverTimer;
    let muted = false, seen = false;
    try { muted = localStorage.getItem(hiddenKey) === '1'; } catch { /* 禁用存储时仍可操作 */ }
    try {
        seen = sessionStorage.getItem(seenKey) === '1';
        sessionStorage.setItem(seenKey, '1');
    } catch { /* 只影响刷新后的初始姿态 */ }

    function stopTimers() {
        clearTimeout(restTimer);
        clearTimeout(hoverTimer);
        hideGreeting();
    }

    function dock(pose) {
        stopTimers();
        if (pose) host.dataset.dock = pose;
        else delete host.dataset.dock;
        const label = pose === 'hidden' ? '唤醒小老虎' : '非遗问答';
        launcher.setAttribute('aria-label', label);
        launcher.title = label;
    }

    function restAfter(delay) {
        clearTimeout(restTimer);
        restTimer = setTimeout(() => {
            if (panel.hidden && !host.dataset.dock && !tuck.matches(':focus-visible, :hover')) dock('peek');
        }, delay);
    }

    function preferHidden(value) {
        muted = value;
        try {
            if (value) localStorage.setItem(hiddenKey, '1');
            else localStorage.removeItem(hiddenKey);
        } catch { /* 无存储权限时偏好仍在当前页面有效 */ }
        if (!panel.hidden) {
            setOpen(false);
            return;
        }
        dock(value ? 'hidden' : '');
        launcher.focus({ preventScroll: true });
        if (!value) restAfter(8000);
    }

    function updateComposer() {
        submit.disabled = pending || !input.value.trim();
    }

    function setOpen(open) {
        if (open) greetings.length = 0;
        dock(open ? '' : muted ? 'hidden' : 'peek');
        panel.hidden = !open;
        launcher.setAttribute('aria-expanded', String(open));
        host.toggleAttribute('data-open', open);
        (open ? panel : launcher).focus();
        if (open) updateLatest();
    }

    function updateLatest() {
        const end = transcript.lastElementChild?.querySelector('.turn-end');
        latest.hidden = !end || end.getBoundingClientRect().bottom <= body.getBoundingClientRect().bottom + 20;
    }

    function scrollWithin(node, edge = 'top') {
        const target = node.getBoundingClientRect();
        const viewport = body.getBoundingClientRect();
        body.scrollTop += target[edge] - viewport[edge] + (edge === 'top' ? -10 : 12);
        updateLatest();
    }

    body.addEventListener('scroll', updateLatest, { passive: true });
    new ResizeObserver(updateLatest).observe(body);
    latest.addEventListener('click', () => {
        const turn = transcript.lastElementChild;
        scrollWithin(turn.querySelector('.turn-end'), 'bottom');
        turn.focus({ preventScroll: true });
    });
    launcher.addEventListener('click', () => muted ? preferHidden(false) : setOpen(true));
    tuck.addEventListener('click', () => preferHidden(true));
    $('.hide-assistant').addEventListener('click', () => preferHidden(true));
    // 停留才展开，快速掠过右侧滚动条或触摸滑动不触发。轻点始终直达问答。
    launcher.addEventListener('pointerenter', event => {
        if (event.pointerType !== 'mouse' || muted || !panel.hidden) return;
        if (host.dataset.dock === 'peek') {
            hoverTimer = setTimeout(() => {
                dock('');
                scheduleGreeting();
                restAfter(15000);
            }, 240);
        } else {
            restAfter(15000);
            scheduleGreeting();
        }
    });
    function leaveActor() {
        clearTimeout(hoverTimer);
        hideGreeting();
        if (panel.hidden && !host.dataset.dock) restAfter(2800);
    }
    launcher.addEventListener('pointerleave', leaveActor);
    tuck.addEventListener('blur', leaveActor);
    tuck.addEventListener('pointerleave', leaveActor);
    window.addEventListener('scroll', () => {
        if (!panel.hidden || host.dataset.dock || window.scrollY < 64 || tuck.matches(':focus-visible')) return;
        dock('peek');
    }, { passive: true });
    window.addEventListener('storage', event => {
        if (event.key !== hiddenKey && event.key !== null) return;
        muted = event.newValue === '1';
        if (panel.hidden) dock(muted ? 'hidden' : 'peek');
    });
    $('.close').addEventListener('click', () => setOpen(false));
    shadow.addEventListener('keydown', event => {
        if (event.key === 'Escape' && !panel.hidden) {
            event.stopPropagation();
            setOpen(false);
        }
    });
    panel.addEventListener('click', event => {
        const suggestion = event.target.closest('.examples button');
        if (!suggestion || pending) return;
        input.value = suggestion.textContent;
        updateComposer();
        form.requestSubmit();
    });
    reset.addEventListener('click', () => {
        if (pending) return;
        welcome.hidden = false;
        transcript.replaceChildren();
        transcript.hidden = true;
        previousTurns.length = 0;
        shownProjects.clear();
        reset.hidden = true;
        input.value = '';
        updateComposer();
        updateLatest();
        input.focus();
    });
    input.addEventListener('input', updateComposer);
    input.addEventListener('keydown', event => {
        if (event.key === 'Enter' && !event.shiftKey && !event.isComposing) {
            event.preventDefault();
            form.requestSubmit();
        }
    });

    characterStage.addEventListener('pointermove', event => {
        if (event.pointerType !== 'mouse' || reducedMotion.matches) return;
        const bounds = characterStage.getBoundingClientRect();
        const across = (event.clientX - bounds.left) / bounds.width - 0.5;
        const down = (event.clientY - bounds.top) / bounds.height - 0.5;
        characterStage.style.setProperty('--turn', `${across * 24}deg`);
        characterStage.style.setProperty('--tilt', `${down * -20}deg`);
    });
    characterStage.addEventListener('pointerleave', () => {
        characterStage.style.removeProperty('--turn');
        characterStage.style.removeProperty('--tilt');
    });

    function dependencyReady(name) {
        if (name === 'marked') return typeof window.marked?.parse === 'function';
        if (name === 'Sanitizer') return typeof window.Sanitizer?.sanitizeRichHTML === 'function';
        if (name === 'AssistantMarkdown') return typeof window.AssistantMarkdown?.paint === 'function';
        return Boolean(window[name]);
    }

    async function loadMarkdown() {
        const dependencies = [
            ['marked', '/lib/vendor/marked.min.js'],
            ['Sanitizer', '/js/core/sanitizer.js'],
            ['AssistantMarkdown', '/lib/assistant-markdown.js?v=20261212'],
        ];
        for (const [name, url] of dependencies) {
            // 新版浏览器自带原生 window.Sanitizer（无 sanitizeRichHTML），不能只按
            // 全局名判断已加载，否则项目 sanitizer 被跳过、问答退化为纯文本。
            if (dependencyReady(name)) continue;
            await new Promise((resolve, reject) => {
                const script = document.createElement('script');
                script.src = url;
                script.onload = resolve;
                script.onerror = reject;
                document.head.append(script);
            });
        }
    }

    // 问答文案单一来源：HTML 未显式加载该共享模块，组件首次提问前按需注入；
    // 与 loadMarkdown 同风格，Promise 缓存避免重复插入脚本。
    let answerCopyReady;
    function ensureAnswerCopy() {
        if (window.C71KnowledgeAnswerCopy) return Promise.resolve(window.C71KnowledgeAnswerCopy);
        if (answerCopyReady) return answerCopyReady;
        // 失败不能永久缓存 rejected Promise：一次网络抖动后本页仍可重试。
        answerCopyReady = new Promise((resolve, reject) => {
            const script = document.createElement('script');
            script.src = '/js/shared/knowledge-answer-copy.js';
            script.onload = () => resolve(window.C71KnowledgeAnswerCopy);
            script.onerror = reject;
            document.head.append(script);
        }).catch((error) => {
            answerCopyReady = undefined;
            throw error;
        });
        return answerCopyReady;
    }

    function paintAnswer(answer, markdown, final) {
        if (window.AssistantMarkdown) {
            window.AssistantMarkdown.schedulePaint(answer, markdown, {
                final, allowRichContent: false, onPaint: updateLatest,
            });
        } else {
            answer.textContent = markdown;
            updateLatest();
        }
    }

    function projectLink(id) {
        return '/pages/heritage-detail.html?id=' + id;
    }

    function sourceLink(item) {
        if (/^[1-9]\d*$/.test(item.project_id || '')) return projectLink(item.project_id);
        if (!/^[1-9]\d*$/.test(item.article_id || '')) return '';
        if (item.article_type === 'policy') return '/pages/policy.html?id=' + item.article_id;
        if (item.article_type === 'news') return '/pages/news.html?id=' + item.article_id;
        return '';
    }

    function citationError() {
        return new Error(answerError('MODEL_PROVIDER_REJECTED', 0, 'invalid_citation'));
    }

    function linkCitations(turn, sources, rows) {
        const walker = document.createTreeWalker(turn.querySelector('.answer'), NodeFilter.SHOW_TEXT);
        const nodes = [];
        const linked = new Set();
        while (walker.nextNode()) nodes.push(walker.currentNode);
        for (const node of nodes) {
            if (node.parentElement.closest('pre, code, a, button')) continue;
            const matches = [...node.data.matchAll(/\[(\d+)\]/g)];
            if (!matches.length) continue;
            const fragment = document.createDocumentFragment();
            let offset = 0;
            for (const match of matches) {
                if (!rows.has(match[1])) throw citationError();
                linked.add(match[1]);
                fragment.append(node.data.slice(offset, match.index));
                const citation = document.createElement('button');
                citation.type = 'button';
                citation.className = 'citation';
                citation.textContent = match[1];
                citation.setAttribute('aria-label', '查看出处 ' + match[1]);
                citation.addEventListener('click', () => {
                    const row = rows.get(match[1]);
                    sources.open = true;
                    row.focus({ preventScroll: true });
                    scrollWithin(row);
                });
                fragment.append(citation);
                offset = match.index + match[0].length;
            }
            fragment.append(node.data.slice(offset));
            node.replaceWith(fragment);
        }
        if (linked.size !== rows.size) throw citationError();
    }

    function showSources(turn, items) {
        const sources = turn.querySelector('.sources');
        const list = sources.querySelector('ol');
        const rows = new Map();
        for (const item of items) {
            if (!Number.isSafeInteger(item.number) || item.number < 1 || rows.has(String(item.number))) {
                throw citationError();
            }
            const row = document.createElement('li');
            const href = sourceLink(item);
            const title = document.createElement(href ? 'a' : 'span');
            title.textContent = item.title;
            if (title instanceof HTMLAnchorElement) {
                title.href = href;
                title.target = '_blank';
                title.rel = 'noopener';
            }
            const snippet = document.createElement('p');
            const preview = item.excerpt.length > 64 ? item.excerpt.slice(0, 64).trimEnd() + '…' : item.excerpt;
            snippet.textContent = preview;
            row.value = item.number;
            row.tabIndex = -1;
            row.append(title, snippet);
            if (preview !== item.excerpt) {
                const toggle = document.createElement('button');
                toggle.className = 'excerpt-toggle';
                toggle.type = 'button';
                toggle.textContent = '展开摘录';
                toggle.setAttribute('aria-expanded', 'false');
                toggle.addEventListener('click', () => {
                    const expand = toggle.getAttribute('aria-expanded') === 'false';
                    toggle.setAttribute('aria-expanded', String(expand));
                    toggle.textContent = expand ? '收起摘录' : '展开摘录';
                    snippet.textContent = expand ? item.excerpt : preview;
                });
                row.append(toggle);
            }
            rows.set(String(item.number), row);
        }
        linkCitations(turn, sources, rows);
        list.append(...rows.values());
        sources.hidden = !items.length;
        sources.querySelector('summary').textContent = '查看出处（' + items.length + '）';
        sources.addEventListener('toggle', () => {
            if (sources.open && !list.contains(shadow.activeElement) && list.firstElementChild
                && list.firstElementChild.getBoundingClientRect().bottom > body.getBoundingClientRect().bottom) {
                scrollWithin(list.firstElementChild, 'bottom');
            }
            updateLatest();
        });
        updateLatest();
    }

    async function showProjectImage(turn, items) {
        const source = items.find(item => /^[1-9]\d*$/.test(item.project_id || ''));
        if (!source || shownProjects.has(source.project_id)) return;
        try {
            const response = await fetch('/api/items/' + source.project_id + '/', { credentials: 'omit' });
            if (!response.ok || !turn.isConnected) return;
            const project = await response.json();
            const address = project.main_image_url || project.gallery_image_urls?.[0];
            if (!address || !turn.isConnected) return;
            const url = new URL(address, location.origin);
            if (url.origin !== location.origin || !/^\/(?:media|static)\//.test(url.pathname)) return;
            if (shownProjects.has(source.project_id)) return;
            shownProjects.add(source.project_id);
            const card = document.createElement('a');
            card.className = 'project-image';
            card.href = projectLink(source.project_id);
            card.target = '_blank';
            card.rel = 'noopener';
            const image = document.createElement('img');
            image.src = url.href;
            image.alt = '';
            image.loading = 'lazy';
            image.decoding = 'async';
            image.addEventListener('error', () => card.remove(), { once: true });
            const label = document.createElement('span');
            label.textContent = project.name || source.title;
            card.append(image, label);
            turn.querySelector('.resources').append(card);
            updateLatest();
        } catch {
            // The answer and citations remain available if the optional image fails.
        }
    }

    function answerError(code, status, reason) {
        // 文案单一来源：shared/knowledge-answer-copy.js（Node 单测直接覆盖）。
        // ask() 发起前已 await ensureAnswerCopy()；此处兜底仅在模块注入失败时。
        const copy = window.C71KnowledgeAnswerCopy;
        return copy ? copy.answerError(code, status, reason)
            : '问答暂时不可用，请稍后再试。';
    }

    async function ask(question, onDelta) {
        const copy = await ensureAnswerCopy();
        const controller = new AbortController();
        const timer = setTimeout(() => controller.abort(), copy.REQUEST_TIMEOUT_MS);
        try {
            const response = await fetch('/api/v1/knowledge/answer', {
                method: 'POST',
                credentials: 'omit',
                signal: controller.signal,
                headers: { 'Content-Type': 'application/json', Accept: 'text/event-stream' },
                body: JSON.stringify({ question, previous_turns: previousTurns.slice(-3) }),
            });
            if (!response.ok) {
                const failure = await response.json().catch(() => null);
                throw new Error(answerError(
                    failure?.code, response.status, failure?.details?.reason));
            }
            if (!response.headers.get('content-type')?.startsWith('text/event-stream')) {
                return response.json();
            }

            const reader = response.body.pipeThrough(new TextDecoderStream()).getReader();
            let buffer = '';
            try {
                while (true) {
                    const { value, done } = await reader.read();
                    if (done) break;
                    buffer += value;
                    let separator;
                    while ((separator = buffer.indexOf('\n\n')) >= 0) {
                        const frame = buffer.slice(0, separator);
                        buffer = buffer.slice(separator + 2);
                        const lines = frame.split('\n');
                        const event = lines.find(line => line.startsWith('event: '))?.slice(7);
                        const data = lines.find(line => line.startsWith('data: '))?.slice(6);
                        if (!data) continue;
                        const payload = JSON.parse(data);
                        if (event === 'content_delta') onDelta(payload.delta);
                        if (event === 'error') throw new Error(
                            answerError(payload.code, 0, payload.details?.reason));
                        if (event === 'done') return payload;
                    }
                }
                throw new Error('回答中断了，请再试一次。');
            } finally {
                await reader.cancel().catch(() => {});
            }
        } catch (error) {
            // 客户端 abort 与服务端 task_deadline 同一文案，不让浏览器先断开
            // 覆盖服务端更准确的失败说明；其余错误按原语义上抛。
            if (copy.isAbortError(error)) throw new Error(copy.deadlineMessage());
            throw error;
        } finally {
            clearTimeout(timer);
        }
    }

    form.addEventListener('submit', async event => {
        event.preventDefault();
        const question = input.value.trim();
        if (pending || !question) return;
        // 发送后按钮会禁用、示例会隐藏，保持焦点在面板内以便 Esc 收起。
        if (shadow.activeElement !== input) panel.focus({ preventScroll: true });
        pending = true;
        input.value = '';
        updateComposer();
        reset.disabled = true;
        reset.hidden = false;
        welcome.hidden = true;
        transcript.hidden = false;
        markdownReady ??= loadMarkdown().catch(() => { markdownReady = undefined; });
        const turn = turnTemplate.content.firstElementChild.cloneNode(true);
        const answer = turn.querySelector('.answer');
        const status = turn.querySelector('.answer-status');
        const questionNode = turn.querySelector('.question');
        questionNode.textContent = question;
        status.textContent = '正在准备回答…';
        transcript.append(turn);
        scrollWithin(turn);
        let text = '';
        try {
            const result = await ask(question, delta => {
                if (!text) status.textContent = '正在生成，出处待核对…';
                text += delta;
                paintAnswer(answer, text, false);
            });
            await markdownReady;
            if ((result.status === 'answered' && !result.sources.length)
                || (['conversation', 'general'].includes(result.status) && result.sources.length)) throw citationError();
            paintAnswer(answer, result.answer, true);
            showSources(turn, result.sources);
            status.classList.add('complete');
            status.textContent = result.status === 'general' ? '一般文化说明，未引用平台资料' : '回答已完成';
            if (result.status === 'answered' || result.status === 'general') {
                previousTurns.push({ question, answer: result.answer.slice(0, 1000) });
                if (previousTurns.length > 3) previousTurns.shift();
                if (result.status === 'answered') void showProjectImage(turn, result.sources);
            } else if (result.status === 'conversation') {
                turn.querySelector('.resources').append($('.examples').cloneNode(true));
                updateLatest();
            }
        } catch (error) {
            if (!input.value) input.value = question;
            const message = error instanceof TypeError || error instanceof SyntaxError
                ? '暂时无法连接，请稍后再试。' : error.message;
            paintAnswer(answer, '', true);
            status.textContent = message;
            status.classList.add('failed');
            updateLatest();
        } finally {
            pending = false;
            updateComposer();
            reset.disabled = false;
        }
    });

    host.hidden = true;
    $('link').addEventListener('load', () => {
        host.hidden = false;
        if (muted || seen || document.querySelector('.map-main') || reducedMotion.matches) {
            dock(muted ? 'hidden' : 'peek');
        } else restAfter(matchMedia('(pointer: coarse)').matches ? 6000 : 9000);
    }, { once: true });
    function restIfIdle() {
        if (panel.hidden && !muted) dock('peek');
    }
    document.addEventListener('visibilitychange', () => { if (document.hidden) restIfIdle(); });
    reducedMotion.addEventListener('change', restIfIdle);
    document.body.append(host);
    // 角色渲染独立于问答链路，加载失败时保留静态入口和所有原有操作。
    import('./assistant-tiger.js')
        .then(({ mountTiger }) => mountTiger(host, launcher, reducedMotion))
        .catch(() => { /* 可选动画不可用时，保留原画。 */ });
    // 个人中心「智能规划」页签本身就是一个对话入口，右下角悬浮助手会盖住
    // 输入区右下角并与页内助手重复；该页签激活时暂时隐藏，切回其它页签恢复。
    function syncProfilePlanningVisibility() {
        const section = document.getElementById('planning-section');
        const hide = !!(section && section.classList.contains('active'));
        host.style.display = hide ? 'none' : '';
        if (hide && !panel.hidden) setOpen(false);
    }
    document.addEventListener('profile:sectionchange', syncProfilePlanningVisibility);
    window.addEventListener('hashchange', syncProfilePlanningVisibility);
    document.addEventListener('DOMContentLoaded', syncProfilePlanningVisibility);
    syncProfilePlanningVisibility();
})();
