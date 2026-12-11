(function () {
    'use strict';

    /* 两个聊天入口共用的 Agent 提问视图。
       统一规则（2026-11-08）：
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
        // 收藏项目选择：按**每题自己的 field** 判定（2026-11-08 批量缺口：
        // 此前只看顶层、只支持单题，批量内的项目题丢布局与收藏互斥）。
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

        const progress = document.createElement('p');
        progress.className = 'agent-question-progress';
        progress.setAttribute('aria-live', 'polite');

        const confirm = document.createElement('button');
        confirm.type = 'button';
        confirm.className = 'agent-question-confirm';
        confirm.textContent = '确认并继续';
        confirm.disabled = true;

        const actions = document.createElement('div');
        actions.className = 'agent-question-actions';
        actions.append(confirm, progress);

        const errorNote = document.createElement('p');
        errorNote.className = 'agent-question-error';
        errorNote.setAttribute('role', 'alert');

        let busy = false;
        let answered = false;
        let disposed = false;
        const rows = [];
        const controls = [];

        function selectionAnswer(row) {
            const selection = row.selection;
            if (selection.mode === 'custom') return selection.text.trim();
            if (selection.mode === 'option' && selection.options.size) {
                // 确定性编码顺序：按题目原选项顺序拼接，与回看还原
                // （ask-review 按同一顺序枚举子集）严格可逆——不用点击
                // 顺序，否则"先选木版年画再选皮影戏"的记录回看会认不出
                // （2026-11-08 顺序不一致缺陷）。
                const ordered = (Array.isArray(row.question.options)
                    ? row.question.options : [])
                    .filter(option => selection.options.has(option));
                return ordered.join('、');
            }
            return '';
        }

        /* 选中状态属性与角色一一对应（2026-11-08 可访问状态修复）：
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

        function syncState() {
            const filled = answeredCount();
            const total = rows.length;
            progress.textContent = '已填写 ' + filled + '/' + total;
            progress.hidden = filled === total;
            confirm.disabled = busy || answered || filled < total;
            if (!busy && !answered) confirm.textContent = '确认并继续';
            rows.forEach(function (row) {
                row.item.classList.toggle('is-answered', Boolean(selectionAnswer(row)));
                // 「其他」与预设选项同一选中语义（角色决定状态属性）。
                setPickedState(row.customChip, row.selection.mode === 'custom');
                row.customItem?.classList.toggle('is-active',
                    row.selection.mode === 'custom');
            });
        }

        function clearCustom(row) {
            row.selection.text = '';
            if (row.selection.mode === 'custom') row.selection.mode = null;
            if (row.input) row.input.value = '';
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

        /* 「其他」是同组的一个选项（2026-11-08）：点击即选中并聚焦输入框；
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
                // 预设选项与「其他」同组同层级（2026-11-08）：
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
                    const customItem = document.createElement('span');
                    customItem.className = 'agent-question-custom-item';
                    const chip = document.createElement('button');
                    chip.type = 'button';
                    chip.className = 'agent-question-custom-chip';
                    chip.textContent = '其他：';
                    if (row.multi) chip.setAttribute('role', 'checkbox');
                    setPickedState(chip, false);
                    chip.addEventListener('click', function () { pickCustom(row); });
                    const input = document.createElement('input');
                    input.type = 'text';
                    input.className = 'agent-question-custom-input';
                    input.placeholder = '输入你的答案';
                    input.setAttribute('aria-label', '其他：填写你自己的答案');
                    input.addEventListener('input', function () {
                        if (busy || answered || disposed) return;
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
                    customItem.append(chip, input);
                    row.customChip = chip;
                    row.customItem = customItem;
                    row.input = input;
                    controls.push(chip, input);
                    choices.append(customItem);
                }
                item.append(choices);
            }
            rows.push(row);
            parent.append(item);
            return row;
        }

        card.append(prompt);
        const list = document.createElement('div');
        list.className = isBatch ? 'agent-question-batch' : 'agent-question-single';
        questions.forEach(function (question, index) { buildRow(question, index, list); });
        card.append(list, errorNote, actions);

        async function submit() {
            if (busy || answered || disposed) return false;
            const payloadAnswers = [];
            const missing = [];
            rows.forEach(function (row) {
                const text = selectionAnswer(row);
                if (!text) {
                    missing.push(row.question.prompt || '未命名问题');
                    return;
                }
                payloadAnswers.push({ id: row.question.id, answer: text });
            });
            if (missing.length) {
                errorNote.textContent = '还有 ' + missing.length + ' 题未回答：' + missing[0];
                return false;
            }
            setBusy(true);
            errorNote.textContent = '';
            try {
                if (isBatch) await onSubmit(null, { answers: payloadAnswers });
                else await onSubmit(payloadAnswers[0].answer);
                if (disposed) return false;
                answered = true;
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

        function setBusy(value) {
            busy = value;
            controls.forEach(function (control) { control.disabled = value; });
            confirm.disabled = value;
            if (value) confirm.textContent = '正在提交…';
            else syncState();
            if (onBusy) onBusy(value);
        }

        confirm.addEventListener('click', function () { submit(); });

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
        // 批量卡填给第一道未答题目；单题卡用最新输入覆盖当前选择后直接提交
        // （发送键本身是显式提交动作，也是提交失败后的重试入口）。
        function answer(text) {
            const value = typeof text === 'string' ? text.trim() : '';
            if (!value || busy || answered || disposed) return false;
            const target = rows.find(function (row) { return !selectionAnswer(row); })
                || (isBatch ? null : rows[0]);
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
                if (target.input) target.input.value = value;
            }
            errorNote.textContent = '';
            syncState();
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
        syncState();

        return {
            submit: submit,
            answer: answer,
            destroy: function () { disposed = true; row.remove(); },
        };
    }

    window.AgentInteraction = Object.freeze({ mount });
}());
