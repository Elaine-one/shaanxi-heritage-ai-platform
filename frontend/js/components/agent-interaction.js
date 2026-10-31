(function () {
    'use strict';

    // 两个聊天入口共用的 Agent 提问视图。自由文本由主输入框提交；
    // 此处只呈现模型提供的选项，答案始终恢复同一个 pending Run。
    function mount(options) {
        // T3 多问题批量卡：questions[] 非空即批量形态（单题仍走经典卡，
        // 旧行为零变化）。批量卡逐题校验、统一提交、整批重试。
        const questions = Array.isArray(options.payload?.questions)
            ? options.payload.questions : [];
        if (questions.length) return mountBatch(options, questions);
        return mountSingle(options);
    }

    // ── 批量卡（T3） ───────────────────────────────────────────────────
    function mountBatch({ container, payload, onSubmit, onAnswered, onError, onBusy, onCancel, onStale }, questions) {
        const card = document.createElement('section');
        card.className = 'agent-question is-batch';
        card.setAttribute('aria-label', '助手的提问');
        const prompt = document.createElement('p');
        prompt.className = 'agent-question-prompt';
        prompt.textContent = '还有 ' + questions.length + ' 件事想和你确认';
        const list = document.createElement('div');
        list.className = 'agent-question-batch';
        const hint = document.createElement('p');
        hint.className = 'agent-question-hint';
        hint.textContent = '每题都需要回答；也可以直接在下方输入框逐条回复。';
        const errorNote = document.createElement('p');
        errorNote.className = 'agent-question-error';
        errorNote.setAttribute('role', 'alert');
        const confirm = document.createElement('button');
        confirm.type = 'button';
        confirm.className = 'agent-question-confirm';
        confirm.hidden = true;
        let busy = false;
        let answered = false;
        let disposed = false;
        const answers = new Map();
        const controls = [];
        let row = null;

        function syncConfirm() {
            let filled = 0;
            questions.forEach(function (q) {
                const text = (answers.get(q.id) || '').trim();
                if (text) filled += 1;
            });
            confirm.hidden = filled === 0;
            confirm.textContent = filled === questions.length
                ? '提交全部' : '提交全部（' + filled + '/' + questions.length + '）';
        }

        function setBusy(value) {
            busy = value;
            controls.forEach(function (control) { control.disabled = value; });
            confirm.disabled = value;
            if (value) confirm.textContent = '正在提交…';
            else syncConfirm();
            if (onBusy) onBusy(value);
        }

        async function submit() {
            if (busy || answered || disposed) return false;
            const payloadAnswers = [];
            const missing = [];
            questions.forEach(function (question) {
                const text = (answers.get(question.id) || '').trim();
                if (!text) { missing.push(question.prompt); return; }
                payloadAnswers.push({ id: question.id, answer: text });
            });
            if (missing.length) {
                // 逐题校验：缺答不提交（禁止默认作答），提示具体缺哪题。
                errorNote.textContent = '还有 ' + missing.length + ' 题未回答：' + missing[0];
                return false;
            }
            setBusy(true);
            errorNote.textContent = '';
            try {
                // 批量形态：onSubmit 第二参数携带配对答案；调用方按
                // answers[] 发送（失败整批可重试，不清空已填内容）。
                await onSubmit(null, { answers: payloadAnswers });
                if (disposed) return false;
                answered = true;
                if (row) row.remove();
                try {
                    if (onAnswered) {
                        onAnswered(payloadAnswers.map(function (item) {
                            return item.answer;
                        }).join('、'));
                    }
                } catch (error) { if (onError) onError(error); }
                return true;
            } catch (error) {
                if (error && error.code === 'INTERACTION_NOT_FOUND' && !disposed) {
                    disposed = true;
                    if (row) row.remove();
                    if (onStale) onStale();
                    return false;
                }
                if (!disposed) {
                    errorNote.textContent = (error && error.message)
                        || '提交未成功，请整批重试';
                    setBusy(false);
                    if (onError) onError(error);
                }
                return false;
            }
        }

        questions.forEach(function (question, index) {
            const item = document.createElement('fieldset');
            item.className = 'agent-batch-item';
            item.dataset.questionId = String(question.id || ('q' + (index + 1)));
            const legend = document.createElement('legend');
            legend.textContent = (index + 1) + '. ' + (question.prompt || '');
            item.append(legend);
            const optionList = Array.isArray(question.options)
                ? question.options.filter(function (value) {
                    return typeof value === 'string' && value;
                }) : [];
            const multi = question.multi_select === true;
            const picked = new Set();
            if (optionList.length) {
                const choices = document.createElement('div');
                choices.className = 'agent-question-choices';
                const buttons = [];
                optionList.forEach(function (option) {
                    const button = document.createElement('button');
                    button.type = 'button';
                    button.className = 'agent-question-option';
                    button.textContent = option;
                    if (multi) button.setAttribute('aria-pressed', 'false');
                    button.addEventListener('click', function () {
                        if (busy || answered || disposed) return;
                        if (!multi) {
                            picked.clear();
                            picked.add(option);
                            answers.set(question.id, option);
                            buttons.forEach(function (item2) {
                                item2.setAttribute('aria-pressed',
                                    String(item2 === button));
                            });
                        } else {
                            if (picked.has(option)) picked.delete(option);
                            else picked.add(option);
                            answers.set(question.id, Array.from(picked).join('、'));
                            buttons.forEach(function (item2, at) {
                                item2.setAttribute('aria-pressed',
                                    String(picked.has(optionList[at])));
                            });
                        }
                        syncConfirm();
                    });
                    buttons.push(button);
                    controls.push(button);
                    choices.append(button);
                });
                item.append(choices);
            }
            if (question.allow_free_text !== false) {
                const input = document.createElement('input');
                input.type = 'text';
                input.className = 'agent-batch-input';
                input.placeholder = '也可以直接输入这一题的答案';
                input.addEventListener('input', function () {
                    // 自由文本优先于选项（用户明确输入即以其为准）。
                    answers.set(question.id, input.value);
                    syncConfirm();
                });
                controls.push(input);
                item.append(input);
            }
            list.append(item);
        });

        confirm.addEventListener('click', function () { submit(); });
        card.append(prompt, list, confirm, hint, errorNote);
        if (onCancel) {
            const cancel = document.createElement('button');
            cancel.type = 'button';
            cancel.className = 'agent-question-cancel';
            cancel.textContent = '结束这次对话';
            cancel.addEventListener('click', function () { if (!busy) onCancel(); });
            card.append(cancel);
            controls.push(cancel);
        }
        row = document.createElement('div');
        row.className = 'agent-question-row';
        const avatar = document.createElement('span');
        avatar.className = 'agent-question-avatar';
        avatar.setAttribute('aria-hidden', 'true');
        avatar.innerHTML = '<i class="fa-solid fa-landmark"></i>';
        row.append(avatar, card);
        container.replaceChildren(row);
        // P1-2（审核）：两页的 sendMessage 会调 pendingQuestion.answer(text)
        // ——批量卡必须实现同名方法：把主输入框文本填给**第一个未答题目**
        // （逐条回复语义），全部已答则提示后忽略。
        function answer(text) {
            const value = typeof text === 'string' ? text.trim() : '';
            if (!value || busy || answered || disposed) return false;
            const target = questions.find(function (question) {
                return !(answers.get(question.id) || '').trim();
            });
            if (!target) {
                errorNote.textContent = '所有题目都已填写，请点击「提交全部」';
                return false;
            }
            // P2-N1（审核）：仅限选项的题不接受自由文本（与单题卡
            // "请使用上面的选项回答" 对称）。
            if (target.allow_free_text === false) {
                const allowed = Array.isArray(target.options)
                    ? target.options : [];
                if (!allowed.includes(value)) {
                    errorNote.textContent = '该题请使用上面的选项回答';
                    return false;
                }
            }
            answers.set(target.id, value);
            // P2-N2（审核）：id 由模型自报，可能含引号等字符——用
            // CSS.escape 转义，避免选择器语法错误整卡失效。
            const escaped = (window.CSS && window.CSS.escape)
                ? window.CSS.escape(String(target.id))
                : String(target.id).replace(/["\\]/g, '\\$&');
            const item = list.querySelector(
                '[data-question-id="' + escaped + '"]');
            const input = item && item.querySelector('.agent-batch-input');
            if (input) input.value = value;
            syncConfirm();
            errorNote.textContent = '';
            return true;
        }

        return {
            submit: submit,
            answer: answer,
            destroy: function () { disposed = true; if (row) row.remove(); }
        };
    }

    function mountSingle({ container, payload, onSubmit, onAnswered, onError, onBusy, onCancel, onStale }) {
        const card = document.createElement('section');
        card.className = 'agent-question';
        card.setAttribute('aria-label', '助手的提问');
        const prompt = document.createElement('p');
        prompt.className = 'agent-question-prompt';
        prompt.textContent = payload.prompt || '还有一件事想和你确认';
        const choices = document.createElement('div');
        choices.className = 'agent-question-choices';
        const options = Array.isArray(payload.options)
            ? payload.options.filter(value => typeof value === 'string' && value) : [];
        const selected = new Set();
        const multi = payload.multi_select === true;
        const projectSelection = payload.field === 'selected_heritage_ids';
        const favoriteDefault = '按我的收藏推荐';
        if (projectSelection) card.classList.add('is-project-selection');
        let busy = false;
        let answered = false;
        let disposed = false;
        const buttons = [];
        const confirm = document.createElement('button');
        confirm.type = 'button';
        confirm.className = 'agent-question-confirm';
        confirm.textContent = '确认选择';
        confirm.hidden = true;
        const hint = document.createElement('p');
        hint.className = 'agent-question-hint';
        hint.textContent = payload.allow_free_text === false && options.length
            ? '请选择一个选项' : '也可以直接在下方回复';
        if (projectSelection) {
            hint.textContent = '可选择想去的项目，再次点击取消；也可交给助手按收藏推荐，不要求逐项选择。';
        }
        const errorNote = document.createElement('p');
        errorNote.className = 'agent-question-error';
        errorNote.setAttribute('role', 'alert');

        function setBusy(value) {
            busy = value;
            buttons.forEach(button => { button.disabled = value; });
            confirm.disabled = value;
            if (value) confirm.textContent = '正在提交选择…';
            else if (selected.size) confirm.textContent = `确认选择（${selected.size}）`;
            onBusy?.(value);
        }

        async function answer(raw) {
            const text = typeof raw === 'string' ? raw.trim() : '';
            if (!text || busy || answered || disposed) return false;
            if (payload.allow_free_text === false
                    && !options.includes(text)
                    && !(multi && selected.size && text === Array.from(selected).join('、'))) {
                errorNote.textContent = '请使用上面的选项回答';
                return false;
            }
            setBusy(true);
            errorNote.textContent = '';
            try {
                await onSubmit(text);
                if (disposed) return false;
                answered = true;
                row.remove();
                // 服务端已接受答案；本地显示回调错误不能伪装成可重发。
                try { onAnswered?.(text); } catch (error) { onError?.(error); }
                return true;
            } catch (error) {
                // 过期交互（重复点击 / 刷新竞态 / 已在别处作答）：这张卡对应
                // 的 pending interaction 已被消费——不当错误吓用户，静默自毁
                // 并交给 onStale 重新同步当前待答问题（P4 真机教训）。
                if (error && error.code === 'INTERACTION_NOT_FOUND' && !disposed) {
                    disposed = true;
                    row.remove();
                    onStale?.();
                    return false;
                }
                if (!disposed) {
                    errorNote.textContent = error.message || '回答未发送成功，请重试';
                    setBusy(false);
                    onError?.(error);
                }
                return false;
            }
        }

        options.forEach(option => {
            const button = document.createElement('button');
            button.type = 'button';
            button.className = 'agent-question-option';
            if (projectSelection && option.includes(' · ')) {
                const parts = option.split(' · ');
                const title = document.createElement('strong');
                title.textContent = parts[0];
                const detail = document.createElement('span');
                detail.textContent = parts.slice(1).join(' · ');
                button.append(title, detail);
            } else button.textContent = option;
            if (multi) button.setAttribute('aria-pressed', 'false');
            button.addEventListener('click', () => {
                if (busy || answered || disposed) return;
                if (!multi) { answer(option); return; }
                if (projectSelection) {
                    if (option === favoriteDefault) selected.clear();
                    else selected.delete(favoriteDefault);
                }
                if (selected.has(option)) selected.delete(option);
                else selected.add(option);
                buttons.forEach((item, index) => {
                    item.setAttribute('aria-pressed', String(selected.has(options[index])));
                });
                confirm.hidden = selected.size === 0;
                confirm.textContent = projectSelection && selected.has(favoriteDefault)
                    ? '请助手推荐具体项目' : `确认选择（${selected.size}）`;
            });
            buttons.push(button);
            choices.append(button);
        });
        confirm.addEventListener('click', () => { answer(Array.from(selected).join('、')); });
        card.append(prompt, choices, confirm, hint, errorNote);
        if (onCancel) {
            const cancel = document.createElement('button');
            cancel.type = 'button';
            cancel.className = 'agent-question-cancel';
            cancel.textContent = '结束这次对话';
            cancel.addEventListener('click', () => { if (!busy) onCancel(); });
            card.append(cancel);
            buttons.push(cancel);
        }
        // P4 真机修正（完整页先做）：提问卡与消息流同一"头像 + 内容"语言——
        // 没有头像列时，卡片读起来像一条插进来的无头消息（用户实测）。
        const row = document.createElement('div');
        row.className = 'agent-question-row';
        const avatar = document.createElement('span');
        avatar.className = 'agent-question-avatar';
        avatar.setAttribute('aria-hidden', 'true');
        avatar.innerHTML = '<i class="fa-solid fa-landmark"></i>';
        row.append(avatar, card);
        container.replaceChildren(row);
        return {
            answer,
            destroy() { disposed = true; row.remove(); },
        };
    }

    window.AgentInteraction = Object.freeze({ mount });
}());
