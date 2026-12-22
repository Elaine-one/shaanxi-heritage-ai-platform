(function () {
    'use strict';

    /* 两个聊天入口共用的 Agent 提问视图。
       统一规则：
       - 单选：点击选中、再点取消、点他项替换；不自动提交。
       - 多选：再次点击取消，题目标注"可多选"。
       - 自定义填写："其他：[输入框]"与预设选项同组同层级、输入框直接
         可见；输入即选中"其他"，选预设取消"其他"，清空文字不算已填写。
       - 每题状态只有一个来源（selection），界面、完成计数和提交值都由它
         生成，切换/清空时同步清理，杜绝"界面显示 A，实际提交 B"。
       - 批量提交：进度和按钮同组，答齐后只显示操作，必答未齐时禁用确认。 */

    function mount(options) {
        const payload = options.payload || {};
        const batch = Array.isArray(payload.questions) ? payload.questions : [];
        const questions = batch.length
            ? batch
            : [{
                id: String(payload.field || 'answer') || 'answer',
                prompt: payload.prompt || '还有一件事想和你确认',
                options: payload.options,
                multi_select: payload.multi_select,
                allow_free_text: payload.allow_free_text,
                // 单题兼容：顶层 field 归一化到题上，逐题判定才能生效。
                field: payload.field,
            }];
        return mountCard(options, questions, batch.length > 0);
    }

    function mountCard({ container, payload, onSubmit, onAnswered, onError, onBusy, onCancel, onStale }, questions, isBatch) {
        // 同一批问题可以对应不同字段，收藏互斥规则只适用于项目选择题。
        const isProjectQuestion = question => question
            && question.field === 'selected_heritage_ids';
        const favoriteDefault = '按我的收藏推荐';
        const card = document.createElement('section');
        card.className = 'agent-question' + (isBatch ? ' is-batch' : '');
        card.setAttribute('aria-label', '助手的提问');

        const prompt = document.createElement('p');
        prompt.className = 'agent-question-prompt';
        prompt.textContent = isBatch
            ? '还有 ' + questions.length + ' 件事想和你确认'
            : (questions[0].prompt || '还有一件事想和你确认');

        const idBase = 'aq-' + String(payload.interaction_id || Math.random().toString(36).slice(2));
        const collapse = document.createElement('button');
        collapse.type = 'button';
        collapse.className = 'agent-question-collapse';
        collapse.setAttribute('aria-expanded', 'true');
        collapse.setAttribute('aria-label', '收起问题');
        collapse.title = '收起问题';
        collapse.textContent = '收起';

        const step = document.createElement('p');
        step.className = 'agent-question-step';
        step.hidden = true;

        const tabs = document.createElement('div');
        tabs.className = 'agent-question-tabs';
        tabs.hidden = true;
        tabs.setAttribute('role', 'tablist');
        tabs.setAttribute('aria-label', '题目切换');

        const progress = document.createElement('p');
        progress.className = 'agent-question-progress';
        progress.setAttribute('aria-live', 'polite');

        const prev = document.createElement('button');
        prev.type = 'button';
        prev.className = 'agent-question-prev';
        prev.textContent = '上一题';
        prev.hidden = true;

        const confirm = document.createElement('button');
        confirm.type = 'button';
        confirm.className = 'agent-question-confirm';
        confirm.textContent = '确认并继续';
        confirm.disabled = true;

        const actions = document.createElement('div');
        actions.className = 'agent-question-actions';
        // 上一题与下一题同处底部操作区，题号/进度并列；各题型与题号切换
        // 使用同一位置，不再把上一题藏在标签行里随布局漂移。
        actions.append(prev, progress, confirm);

        const errorNote = document.createElement('p');
        errorNote.className = 'agent-question-error';
        errorNote.setAttribute('role', 'alert');

        let busy = false;
        let answered = false;
        let disposed = false;
        let minimized = false;
        let currentIndex = 0;
        const rows = [];
        const controls = [];
        const tabButtons = [];

        function selectionAnswer(row) {
            const selection = row.selection;
            if (selection.mode === 'custom') return selection.text.trim();
            if (selection.mode === 'option' && selection.options.size) {
                // 按原选项顺序编码，使回看时能还原多选结果，不依赖点击顺序。
                const ordered = (Array.isArray(row.question.options)
                    ? row.question.options : [])
                    .filter(option => selection.options.has(option));
                return ordered.join('、');
            }
            return '';
        }

        /* 选中状态属性与角色一一对应：
           role=checkbox → aria-checked；toggle button → aria-pressed。
           不再用 checkbox 角色混挂 aria-pressed。 */
        function setPickedState(element, picked) {
            if (!element) return;
            if (element.getAttribute('role') === 'checkbox') {
                element.removeAttribute('aria-pressed');
                element.setAttribute('aria-checked', String(Boolean(picked)));
            } else {
                element.removeAttribute('aria-checked');
                element.setAttribute('aria-pressed', String(Boolean(picked)));
            }
        }

        function answeredCount() {
            return rows.filter(function (row) { return selectionAnswer(row); }).length;
        }

        function resizeInput(input) {
            if (!input || !input.style) return;
            input.style.height = 'auto';
            const height = Number(input.scrollHeight) || 0;
            if (height) input.style.height = Math.min(height, 140) + 'px';
        }

        // 未提交草稿持久化：刷新、切会话再回来时恢复当前题号/选项/自由文本。
        // 与 deepseek-harness 的 question draft store 同思路；按 interaction_id
        // 隔离，成功提交或过期后清除。
        function draftStorageKey() {
            const id = payload && payload.interaction_id;
            if (!id || typeof window === 'undefined') return null;
            return 'heritage-agent-question-draft:' + String(id);
        }

        function draftStorage() {
            try {
                return typeof window !== 'undefined' && window.sessionStorage
                    ? window.sessionStorage : null;
            } catch (_) {
                return null;
            }
        }

        function clearDraft() {
            const key = draftStorageKey();
            const storage = draftStorage();
            if (!key || !storage) return;
            try { storage.removeItem(key); } catch (_) { /* 存储不可用不阻断 */ }
        }

        function saveDraft() {
            const key = draftStorageKey();
            const storage = draftStorage();
            if (!key || !storage || !rows.length) return;
            try {
                storage.setItem(key, JSON.stringify({
                    index: currentIndex,
                    answers: rows.map(function (row) {
                        return {
                            id: row.question.id,
                            mode: row.selection.mode,
                            options: Array.from(row.selection.options),
                            text: row.selection.text,
                        };
                    }),
                }));
            } catch (_) { /* 存储不可用/超额不阻断作答 */ }
        }

        function restoreDraft() {
            const key = draftStorageKey();
            const storage = draftStorage();
            if (!key || !storage) return;
            let saved;
            try {
                const raw = storage.getItem(key);
                if (!raw) return;
                saved = JSON.parse(raw);
            } catch (_) {
                return;
            }
            if (!saved || !Array.isArray(saved.answers)
                    || saved.answers.length !== rows.length) return;
            if (!saved.answers.every(function (item, index) {
                return item && rows[index] && item.id === rows[index].question.id;
            })) return;
            rows.forEach(function (row, index) {
                const item = saved.answers[index];
                const allowed = new Set(Array.isArray(row.question.options)
                    ? row.question.options : []);
                if (item.mode === 'custom' && typeof item.text === 'string' && item.text) {
                    row.selection.mode = 'custom';
                    row.selection.options.clear();
                    row.selection.text = item.text;
                    row.optionButtons.forEach(function (button) {
                        setPickedState(button, false);
                    });
                    if (row.input) {
                        row.input.value = item.text;
                        resizeInput(row.input);
                    }
                } else if (item.mode === 'option' && Array.isArray(item.options)) {
                    let chosen = item.options.filter(function (option) {
                        return typeof option === 'string' && allowed.has(option);
                    });
                    if (!row.multi && chosen.length > 1) chosen = [chosen[0]];
                    if (chosen.length) {
                        row.selection.mode = 'option';
                        row.selection.options = new Set(chosen);
                        row.selection.text = '';
                        row.optionButtons.forEach(function (button) {
                            setPickedState(button, row.selection.options.has(button.dataset.option));
                        });
                        if (row.input) row.input.value = '';
                    }
                }
            });
            if (Number.isInteger(saved.index)
                    && saved.index >= 0 && saved.index < rows.length) {
                currentIndex = saved.index;
            }
        }

        function syncState() {
            const total = rows.length;
            const filled = answeredCount();
            const multiStep = isBatch && total > 1;
            rows.forEach(function (row, index) {
                // 批量提问一次只展示当前题，保留全部节点与已选状态。
                row.item.hidden = isBatch && index !== currentIndex;
            });
            step.hidden = !multiStep;
            if (multiStep) {
                step.textContent = '第 ' + (currentIndex + 1) + ' / ' + total + ' 题';
            }
            tabs.hidden = !multiStep;
            if (multiStep) {
                // 批量题始终显示已答进度与缺口，避免「提交按钮为什么禁用」无反馈。
                progress.hidden = false;
                progress.textContent = filled === total
                    ? '已填写 ' + filled + '/' + total
                    : '已填写 ' + filled + '/' + total
                        + ' · 还有 ' + (total - filled) + ' 题未答';
            } else {
                progress.textContent = '已填写 ' + filled + '/' + total;
                progress.hidden = filled === total;
            }
            const lastStep = !isBatch || currentIndex >= total - 1;
            const allAnswered = filled === total;
            prev.hidden = !multiStep;
            prev.disabled = busy || answered || currentIndex === 0;
            // 非最后一题永远可以向后切换（不要求先填写）；最后一题才检查是否
            // 全部作答完毕。可点击的题目 tab 也支持任意跳转。
            confirm.disabled = busy || answered || (lastStep && !allAnswered);
            if (!busy && !answered) {
                confirm.textContent = lastStep ? '确认并继续' : '下一题';
            }
            confirm.title = (!busy && !answered && lastStep && !allAnswered)
                ? '还有 ' + (total - filled) + ' 题未回答，请先完成所有题目'
                : '';
            tabButtons.forEach(function (tab, index) {
                const isAnswered = Boolean(rows[index] && selectionAnswer(rows[index]));
                tab.textContent = (isAnswered ? '✓ ' : '') + (index + 1);
                tab.classList.toggle('is-answered', isAnswered);
                tab.classList.toggle('is-current', index === currentIndex);
                tab.setAttribute('aria-current', index === currentIndex ? 'step' : 'false');
                tab.setAttribute('aria-selected', String(index === currentIndex));
                tab.tabIndex = index === currentIndex ? 0 : -1;
                tab.setAttribute('aria-label',
                    '第 ' + (index + 1) + ' 题：'
                    + ((rows[index] && rows[index].question.prompt) || '')
                    + (isAnswered ? '（已答）' : '（未答）'));
                tab.disabled = busy || answered;
            });
            rows.forEach(function (row) {
                row.item.classList.toggle('is-answered', Boolean(selectionAnswer(row)));
                // 「其他」与预设选项同一选中语义（角色决定状态属性）。
                setPickedState(row.customChip, row.selection.mode === 'custom');
                row.customItem?.classList.toggle('is-active',
                    row.selection.mode === 'custom');
            });
            saveDraft();
        }

        function visibleVerticalBounds(element) {
            let top = 0;
            let bottom = Number(window.innerHeight || 0);
            try {
                if (typeof window.getComputedStyle !== 'function') {
                    return { top: top, bottom: bottom };
                }
                let node = element && (element.parentElement || element.parent);
                while (node) {
                    const style = window.getComputedStyle(node);
                    const overflowY = String((style && (style.overflowY || style.overflow)) || '');
                    if (/(auto|scroll|hidden|clip)/.test(overflowY)
                            && typeof node.getBoundingClientRect === 'function') {
                        const box = node.getBoundingClientRect();
                        if (typeof box.top === 'number' && typeof box.bottom === 'number') {
                            top = Math.max(top, box.top);
                            bottom = Math.min(bottom, box.bottom);
                        }
                    }
                    node = node.parentElement || node.parent || null;
                }
            } catch (_) { /* fall back to window viewport */ }
            return { top: top, bottom: bottom };
        }

        function revealCurrentQuestion() {
            if (!card || disposed || card.offsetParent === null) return;
            try {
                const bounds = visibleVerticalBounds(card);
                const available = bounds.bottom - bounds.top;
                if (!available || typeof card.getBoundingClientRect !== 'function') return;
                const rect = card.getBoundingClientRect();
                if (rect.height <= available) {
                    if (rect.top < bounds.top || rect.bottom > bounds.bottom) {
                        card.scrollIntoView({ block: 'nearest', inline: 'nearest' });
                    }
                    return;
                }
                // 卡片高于可见滚动区时优先保证底部操作区可见（题目区域在上方可滚动查看）。
                if (typeof actions.scrollIntoView === 'function') {
                    const footer = actions.getBoundingClientRect();
                    if (footer.bottom > bounds.bottom || footer.top < bounds.top) {
                        actions.scrollIntoView({ block: 'nearest', inline: 'nearest' });
                    }
                }
            } catch (_) { /* 布局辅助失败不阻断交互 */ }
        }

        function goTo(index) {
            if (busy || answered || disposed || !isBatch) return;
            if (index < 0 || index >= rows.length || index === currentIndex) return;
            currentIndex = index;
            errorNote.textContent = '';
            syncState();
            revealCurrentQuestion();
        }

        function clearCustom(row) {
            row.selection.text = '';
            if (row.selection.mode === 'custom') row.selection.mode = null;
            if (row.input) {
                row.input.value = '';
                resizeInput(row.input);
            }
        }

        function pickOption(row, option) {
            if (busy || answered || disposed) return;
            // 预设选项：取消自定义选择并清空输入（界面与提交值同时回到选项）。
            clearCustom(row);
            if (row.multi) {
                // 收藏项目多选：「按我的收藏推荐」与具体项目互斥；
                // 多选统一规则下再次点击可取消（含收藏推荐项）。
                if (row.projectSelection) {
                    if (option === favoriteDefault) {
                        if (row.selection.options.has(option)) {
                            row.selection.options.clear();  // 再次点击取消
                        } else {
                            // 收藏推荐与具体项目互斥：选中它先清空逐项选择。
                            row.selection.options.clear();
                            row.selection.options.add(option);
                        }
                    } else {
                        row.selection.options.delete(favoriteDefault);
                        if (row.selection.options.has(option)) row.selection.options.delete(option);
                        else row.selection.options.add(option);
                    }
                } else if (row.selection.options.has(option)) {
                    row.selection.options.delete(option);
                } else row.selection.options.add(option);
            } else {
                const wasSelected = row.selection.options.has(option);
                row.selection.options.clear();
                if (!wasSelected) row.selection.options.add(option);
            }
            row.selection.mode = row.selection.options.size ? 'option' : null;
            row.optionButtons.forEach(function (item) {
                setPickedState(item, row.selection.options.has(item.dataset.option));
            });
            errorNote.textContent = '';
            syncState();
        }

        /* 「其他」是同组的一个选项：点击即选中并聚焦输入框；
           单选重复点击保持选中（与预设选项同一规则），多选再次点击取消。 */
        function pickCustom(row) {
            if (busy || answered || disposed) return;
            if (row.multi && row.selection.mode === 'custom') {
                clearCustom(row);
                syncState();
                return;
            }
            row.selection.options.clear();
            row.optionButtons.forEach(function (item) {
                setPickedState(item, false);
            });
            row.selection.mode = 'custom';
            errorNote.textContent = '';
            syncState();
            row.input.focus();
        }

        function buildRow(question, index, parent) {
            const item = document.createElement(isBatch ? 'fieldset' : 'div');
            item.className = isBatch ? 'agent-batch-item' : 'agent-question-single-item';
            item.dataset.questionId = String(question.id || ('q' + (index + 1)));
            if (isBatch && questions.length > 1) {
                item.id = idBase + '-panel-' + index;
                item.setAttribute('role', 'tabpanel');
                item.setAttribute('aria-labelledby', idBase + '-tab-' + index);
            }
            let heading = null;
            if (isBatch) {
                const legend = document.createElement('legend');
                legend.textContent = (index + 1) + '. ' + (question.prompt || '');
                item.append(legend);
                heading = legend;
            }
            const optionList = Array.isArray(question.options)
                ? question.options.filter(function (value) {
                    return typeof value === 'string' && value;
                }) : [];
            const row = {
                item: item,
                question: question,
                multi: question.multi_select === true,
                // 收藏项目题按题启用项目展示与收藏互斥（批量内同样生效）。
                projectSelection: isProjectQuestion(question),
                selection: { mode: null, options: new Set(), text: '' },
                optionButtons: [],
                customChip: null,
                customItem: null,
                input: null,
            };
            if (row.projectSelection) item.classList.add('is-project-selection');
            const freeTextAllowed = question.allow_free_text !== false;
            if (optionList.length || freeTextAllowed) {
                // 预设选项与「其他」同组同层级：
                // 其他：[输入框] 直接可见，不再是单独展开的链接。
                const choices = document.createElement('div');
                choices.className = 'agent-question-choices';
                if (row.multi) {
                    const tag = document.createElement('span');
                    tag.className = 'agent-question-multi-tag';
                    tag.textContent = '可多选';
                    (heading || item).append(tag);
                } else if (optionList.length) {
                    const tag = document.createElement('span');
                    tag.className = 'agent-question-single-tag';
                    tag.textContent = '单选';
                    (heading || item).append(tag);
                }
                optionList.forEach(function (option) {
                    const button = document.createElement('button');
                    button.type = 'button';
                    button.className = 'agent-question-option';
                    if (row.projectSelection && option.includes(' · ')) {
                        const parts = option.split(' · ');
                        const title = document.createElement('strong');
                        title.textContent = parts[0];
                        const detail = document.createElement('span');
                        detail.textContent = parts.slice(1).join(' · ');
                        button.append(title, detail);
                    } else button.textContent = option;
                    button.dataset.option = option;
                    if (row.multi) button.setAttribute('role', 'checkbox');
                    setPickedState(button, false);
                    button.addEventListener('click', function () { pickOption(row, option); });
                    row.optionButtons.push(button);
                    controls.push(button);
                    choices.append(button);
                });
                if (freeTextAllowed) {
                    const hasOptions = optionList.length > 0;
                    const customItem = document.createElement('span');
                    customItem.className = 'agent-question-custom-item';
                    let chip = null;
                    if (hasOptions) {
                        chip = document.createElement('button');
                        chip.type = 'button';
                        chip.className = 'agent-question-custom-chip';
                        chip.textContent = '其他：';
                        if (row.multi) chip.setAttribute('role', 'checkbox');
                        setPickedState(chip, false);
                        chip.addEventListener('click', function () { pickCustom(row); });
                    } else {
                        // 开放题没有预设选项：不显示无意义的「其他：」前缀，直接给输入框。
                        customItem.classList.add('is-open-question');
                    }
                    const input = document.createElement('textarea');
                    input.rows = 1;
                    input.className = 'agent-question-custom-input';
                    input.placeholder = '输入你的答案';
                    input.setAttribute('aria-label',
                        hasOptions ? '其他：填写你自己的答案' : '填写你的答案');
                    input.addEventListener('input', function () {
                        if (busy || answered || disposed) return;
                        resizeInput(input);
                        if (input.value.trim()) {
                            // 输入即选中「其他」：预设选择同时取消（互斥）。
                            if (row.selection.options.size) {
                                row.selection.options.clear();
                                row.optionButtons.forEach(function (button) {
                                    setPickedState(button, false);
                                });
                            }
                            row.selection.mode = 'custom';
                        } else if (row.selection.mode === 'custom') {
                            // 清空文字即视为未答，计数和按钮同步回落。
                            row.selection.mode = null;
                        }
                        row.selection.text = input.value;
                        errorNote.textContent = '';
                        syncState();
                    });
                    input.addEventListener('keydown', function (event) {
                        const composing = event && (event.isComposing || event.keyCode === 229);
                        if (event && event.key === 'Enter' && !event.shiftKey && !composing) {
                            if (event.preventDefault) event.preventDefault();
                            nextOrSubmit();
                        }
                    });
                    customItem.append(chip || input);
                    if (chip) customItem.append(input);
                    row.customChip = chip;
                    row.customItem = customItem;
                    row.input = input;
                    if (chip) controls.push(chip);
                    controls.push(input);
                    choices.append(customItem);
                }
                item.append(choices);
            }
            rows.push(row);
            parent.append(item);
            return row;
        }

        collapse.addEventListener('click', function () {
            if (busy || answered || disposed) return;
            minimized = !minimized;
            card.classList.toggle('is-minimized', minimized);
            collapse.setAttribute('aria-expanded', String(!minimized));
            collapse.setAttribute('aria-label', minimized ? '展开问题' : '收起问题');
            collapse.title = minimized ? '展开问题' : '收起问题';
            collapse.textContent = minimized ? '展开' : '收起';
            if (!minimized) syncState();
        });
        card.append(prompt, collapse, step, tabs);
        const list = document.createElement('div');
        list.className = isBatch ? 'agent-question-batch' : 'agent-question-single';
        questions.forEach(function (question, index) { buildRow(question, index, list); });
        if (isBatch && questions.length > 1) {
            questions.forEach(function (_question, index) {
                const tab = document.createElement('button');
                tab.type = 'button';
                tab.className = 'agent-question-tab';
                tab.id = idBase + '-tab-' + index;
                tab.setAttribute('role', 'tab');
                tab.setAttribute('aria-controls', idBase + '-panel-' + index);
                tab.addEventListener('click', function () { goTo(index); });
                tabs.append(tab);
                tabButtons.push(tab);
            });
            tabs.addEventListener('keydown', function (event) {
                if (event.key !== 'ArrowLeft' && event.key !== 'ArrowRight') return;
                event.preventDefault();
                const delta = event.key === 'ArrowRight' ? 1 : -1;
                const next = (currentIndex + delta + rows.length) % rows.length;
                goTo(next);
                const button = tabButtons[next];
                if (button && typeof button.focus === 'function') {
                    button.focus({ preventScroll: true });
                }
            });
        }
        card.append(list, errorNote, actions);

        async function submit() {
            if (busy || answered || disposed) return false;
            const payloadAnswers = [];
            const missing = [];
            rows.forEach(function (row) {
                const text = selectionAnswer(row);
                if (!text) {
                    missing.push(row);
                    return;
                }
                payloadAnswers.push({ id: row.question.id, answer: text });
            });
            if (missing.length) {
                errorNote.textContent = '还有 ' + missing.length + ' 题未回答：'
                    + (missing[0].question.prompt || '未命名问题');
                if (isBatch) {
                    currentIndex = rows.indexOf(missing[0]);
                    syncState();
                    revealCurrentQuestion();
                }
                return false;
            }
            setBusy(true);
            errorNote.textContent = '';
            try {
                if (isBatch) await onSubmit(null, { answers: payloadAnswers });
                else await onSubmit(payloadAnswers[0].answer);
                if (disposed) return false;
                answered = true;
                clearDraft();
                row.remove();
                try {
                    if (onAnswered) {
                        // 第二参数携带逐题配对（{id, answer}），页面现场渲染
                        // “查看当时的问题”与刷新后的 question_id 关联同形。
                        onAnswered(isBatch
                            ? payloadAnswers.map(function (item) { return item.answer; }).join('、')
                            : payloadAnswers[0].answer,
                            { answers: payloadAnswers });
                    }
                } catch (error) { if (onError) onError(error); }
                return true;
            } catch (error) {
                if (error && error.code === 'INTERACTION_NOT_FOUND' && !disposed) {
                    disposed = true;
                    clearDraft();
                    row.remove();
                    if (onStale) onStale();
                    return false;
                }
                if (!disposed) {
                    errorNote.textContent = (error && error.message)
                        || '提交未成功，请重试';
                    setBusy(false);
                    if (onError) onError(error);
                }
                return false;
            }
        }

        async function nextOrSubmit() {
            if (busy || answered || disposed) return false;
            if (isBatch && currentIndex < rows.length - 1) {
                // 允许跳过未答题继续向后切换；最后一题统一校验全部答案。
                goTo(currentIndex + 1);
                return true;
            }
            const missing = rows.filter(function (row) {
                return !selectionAnswer(row);
            });
            if (missing.length) {
                if (isBatch) {
                    currentIndex = rows.indexOf(missing[0]);
                    syncState();
                }
                errorNote.textContent = '还有 ' + missing.length + ' 题未回答：'
                    + ((missing[0] && missing[0].question.prompt) || '未命名问题');
                if (isBatch) revealCurrentQuestion();
                return false;
            }
            return submit();
        }

        function setBusy(value) {
            busy = value;
            controls.forEach(function (control) { control.disabled = value; });
            tabButtons.forEach(function (tab) { tab.disabled = value; });
            prev.disabled = value;
            confirm.disabled = value;
            if (value) confirm.textContent = '正在提交…';
            else syncState();
            if (onBusy) onBusy(value);
        }

        prev.addEventListener('click', function () { goTo(currentIndex - 1); });
        confirm.addEventListener('click', function () { nextOrSubmit(); });

        if (onCancel) {
            const cancel = document.createElement('button');
            cancel.type = 'button';
            cancel.className = 'agent-question-cancel';
            cancel.textContent = '停止本次处理';
            cancel.addEventListener('click', function () { if (!busy) onCancel(); });
            actions.append(cancel);
            controls.push(cancel);
        }

        // 主输入框逐条回复（两页 sendMessage 走 pendingQuestion.answer）：
        // 批量卡填入当前题（已答则第一道未答题）并前进到下一题；单题卡
        // 用最新输入覆盖当前选择后直接提交（发送键本身是显式提交动作，
        // 也是提交失败后的重试入口）。
        function answer(text) {
            const value = typeof text === 'string' ? text.trim() : '';
            if (!value || busy || answered || disposed) return false;
            let target;
            if (isBatch) {
                target = rows[currentIndex];
                if (!target || selectionAnswer(target)) {
                    target = rows.find(function (row) { return !selectionAnswer(row); }) || null;
                }
            } else {
                target = rows[0];
            }
            if (!target) {
                errorNote.textContent = '所有题目都已填写，请点「确认并继续」';
                return false;
            }
            if (target.question.allow_free_text === false) {
                const allowed = Array.isArray(target.question.options)
                    ? target.question.options : [];
                if (!allowed.includes(value)) {
                    errorNote.textContent = '该题请使用上面的选项回答';
                    return false;
                }
                // 仅选项题：文本命中选项时按选项选中（仍是同一状态来源）。
                target.selection.mode = 'option';
                target.selection.options = new Set([value]);
                target.selection.text = '';
                target.optionButtons.forEach(function (item) {
                    setPickedState(item, item.dataset.option === value);
                });
            } else {
                target.selection.mode = 'custom';
                target.selection.options.clear();
                target.selection.text = value;
                target.optionButtons.forEach(function (item) {
                    setPickedState(item, false);
                });
                if (target.input) {
                    target.input.value = value;
                    resizeInput(target.input);
                }
            }
            errorNote.textContent = '';
            if (isBatch) {
                const targetIndex = rows.indexOf(target);
                if (targetIndex >= 0) {
                    currentIndex = Math.min(targetIndex + 1, rows.length - 1);
                }
            }
            syncState();
            if (isBatch) revealCurrentQuestion();
            // 单题卡沿用既有语义直接提交（两页 sendMessage 据此判断是否清空
            // 输入框）；批量卡仍逐题填写，由「确认并继续」统一提交。
            if (!isBatch) return submit();
            return true;
        }

        const row = document.createElement('div');
        row.className = 'agent-question-row';
        const avatar = document.createElement('span');
        avatar.className = 'agent-question-avatar';
        avatar.setAttribute('aria-hidden', 'true');
        avatar.innerHTML = '<i class="fa-solid fa-landmark"></i>';
        row.append(avatar, card);
        container.replaceChildren(row);
        restoreDraft();
        syncState();

        return {
            submit: submit,
            answer: answer,
            destroy: function () { disposed = true; row.remove(); },
        };
    }

    window.AgentInteraction = Object.freeze({ mount });
}());
