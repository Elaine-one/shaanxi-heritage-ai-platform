/* 公开执行过程的共同展示；没有思考字段时不伪造思考内容。 */
(function (root, factory) {
    if (typeof module === 'object' && module.exports) module.exports = factory();
    else root.AgentProcess = factory();
})(typeof window !== 'undefined' ? window : globalThis, function () {
    'use strict';
    function split(content, presentation) {
        const text = String(content || '');
        const points = Array.from(text);
        const ranges = presentation?.version === 1 ? presentation.commentary || [] : [];
        if (!Array.isArray(ranges)) return {answer: text, commentary: []};
        let previous = 0;
        for (const range of ranges) {
            if (!range || !Number.isInteger(range.start) || !Number.isInteger(range.end)
                || range.start < previous || range.end <= range.start || range.end > points.length) {
                return {answer: text, commentary: []};
            }
            previous = range.end;
        }
        let cursor = 0;
        const answers = [], commentary = [];
        for (const range of ranges) {
            answers.push(points.slice(cursor, range.start).join(''));
            commentary.push(points.slice(range.start, range.end).join(''));
            cursor = range.end;
        }
        answers.push(points.slice(cursor).join(''));
        return {answer: answers.join(''), commentary};
    }
    /* 过程行聚合（纯函数）：同一用户可见动作（label）多次调用合并为一行
       并计数；不同工具映射到同一人话标签时也合并（避免出现两行同名步骤）。
       失败次数单独标注；保持首次出现顺序。 */
    function summarizeToolLines(entries) {
        const groups = new Map();
        const order = [];
        for (const entry of entries || []) {
            const key = entry.label || entry.name || '';
            if (!groups.has(key)) {
                groups.set(key, {name: entry.name || '', label: entry.label || '', count: 0, failed: 0});
                order.push(key);
            }
            const group = groups.get(key);
            group.count += 1;
            if (entry.status === 'failed') group.failed += 1;
        }
        return order.map(key => groups.get(key));
    }
    function duration(ms) {
        const value = Number(ms || 0);
        const seconds = Number.isFinite(value) ? Math.max(0, Math.floor(value / 1000)) : 0;
        return seconds >= 60 ? `${Math.floor(seconds / 60)} 分 ${seconds % 60} 秒` : `${seconds} 秒`;
    }
    function isUserFacingCommentary(text) {
        const raw = String(text || '').trim();
        if (!raw) return false;
        // 工具之间夹杂的英文内部旁白不属于面向用户的过程表达：含中文才展示，
        // 纯英文过程说明留在审计记录中，不进入过程面板。
        return !(!/[\u3400-\u9fff]/.test(raw) && /[A-Za-z]{3,}/.test(raw));
    }
    function visibleToolStatuses(statuses) {
        // 缓存复用命中（cached）保留审计事件但不计入可见执行次数。
        return Array.from(statuses || []).filter(status => status !== 'cached');
    }
    function create({paint, labelForTool}) {
        const root = document.createElement('details');
        root.className = 'agent-process is-running';
        root.open = true;
        const summary = document.createElement('summary');
        summary.className = 'process-summary streaming-hint';
        const body = document.createElement('div');
        body.className = 'agent-process-body';
        root.append(summary, body);
        const groups = new Map();
        const toolGroups = new Map();
        const started = Date.now();
        let commentaryCount = 0;
        function commentary(text) {
            const raw = String(text || '').trim();
            if (!isUserFacingCommentary(raw)) return;
            const block = document.createElement('div');
            block.className = 'agent-process-commentary';
            paint(block, raw);
            body.append(block);
            commentaryCount++;
        }
        function paintGroup(group) {
            const statuses = visibleToolStatuses(group.ids.values());
            if (!statuses.length) {
                group.line.hidden = true;
                return;
            }
            group.line.hidden = false;
            const running = statuses.filter(status => status === 'running').length;
            const failed = statuses.filter(status => status === 'failed').length;
            const status = running ? 'running' : (failed ? 'failed' : 'completed');
            const rawLabel = group.label;
            const settledLabel = rawLabel.replace(/^正在/, '').replace(/[….]+$/, '');
            const display = status === 'running' ? rawLabel : settledLabel;
            const count = statuses.length;
            group.line.dataset.status = status;
            group.line.textContent = count > 1
                ? `${display} ×${count}${failed ? `（${failed} 项未成功）` : ''}`
                : display;
            group.line.title = status === 'failed' ? '部分操作未成功'
                : status === 'running' ? '进行中' : '已完成';
        }
        function tool(payload, finished = false) {
            const id = String(payload.id || payload.tool_call_id || '');
            const name = String(payload.name || '');
            if (!id || !name) return;
            let group = toolGroups.get(id);
            if (!group) {
                const label = labelForTool(name);
                group = groups.get(label);
                if (!group) {
                    const line = document.createElement('div');
                    line.className = 'agent-process-tool';
                    line.dataset.name = name;
                    body.append(line);
                    group = {line, label, ids: new Map()};
                    groups.set(label, group);
                }
                group.ids.set(id, 'running');
                toolGroups.set(id, group);
            }
            const status = payload.cached === true ? 'cached'
                : (payload.status
                    || (finished ? (payload.ok ? 'completed' : 'failed') : 'running'));
            group.ids.set(id, status);
            if (group.line.dataset.name && !group.line.dataset.name.includes(name)) {
                group.line.dataset.name = `${group.line.dataset.name} ${name}`;
            }
            paintGroup(group);
        }
        function finish(status = 'completed', elapsed) {
            // 收尾时把仍在运行的阶段标记完成（取消/停止不是单项工具失败）。
            for (const group of groups.values()) {
                for (const [id, state] of group.ids) {
                    if (state === 'running') group.ids.set(id, 'completed');
                }
                paintGroup(group);
            }
            root.classList.remove('is-running');
            root.classList.add('is-settled');
            root.open = false;
            summary.classList.remove('streaming-hint');
            const label = status === 'waiting_for_user' ? '等待你的回答' : status === 'completed' ? '处理完成' : '处理已停止';
            summary.textContent = `${label} · ${duration(elapsed ?? Date.now() - started)}`;
            const hasVisibleGroup = Array.from(groups.values()).some(
                group => visibleToolStatuses(group.ids.values()).length > 0);
            root.hidden = !hasVisibleGroup && !commentaryCount
                && !body.querySelector('.thinking-text:not(:empty)');
        }
        return {root, summary, body, commentary, tool, finish};
    }
    return {split, duration, create, summarizeToolLines,
            isUserFacingCommentary, visibleToolStatuses};
});
