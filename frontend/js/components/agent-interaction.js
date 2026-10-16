(function () {
    'use strict';

    // 两个聊天入口共用的 Agent 提问视图。自由文本由主输入框提交；
    // 此处只呈现模型提供的选项，答案始终恢复同一个 pending Run。
    function mount({ container, payload, onSubmit, onAnswered, onError, onBusy, onCancel, onStale }) {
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
