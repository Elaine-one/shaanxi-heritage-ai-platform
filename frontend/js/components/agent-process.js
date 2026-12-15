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
    function create({paint, labelForTool}) {
        const root = document.createElement('details');
        root.className = 'agent-process is-running';
        root.open = true;
        const summary = document.createElement('summary');
        summary.className = 'process-summary streaming-hint';
        const body = document.createElement('div');
        body.className = 'agent-process-body';
        root.append(summary, body);
        const tools = new Map();
        const started = Date.now();
        let commentaryCount = 0;
        function commentary(text) {
            if (!String(text || '').trim()) return;
            const block = document.createElement('div');
            block.className = 'agent-process-commentary';
            paint(block, text);
            body.append(block);
            commentaryCount++;
        }
        function tool(payload, finished = false) {
            const id = String(payload.id || payload.tool_call_id || '');
            if (!id) return;
            let line = tools.get(id);
            if (!line) {
                line = document.createElement('div');
                line.className = 'agent-process-tool';
                body.append(line);
                tools.set(id, line);
            }
            line.dataset.status = payload.status || (finished ? (payload.ok ? 'completed' : 'failed') : 'running');
            const label = labelForTool(payload.name || line.dataset.name);
            line.textContent = line.dataset.status === 'running' ? label
                : label.replace(/^正在/, '').replace(/[….]+$/, '');
            line.dataset.name = payload.name || line.dataset.name || '';
            line.title = line.dataset.status === 'failed' ? '本次操作未成功' : line.dataset.status === 'running' ? '进行中' : '已完成';
        }
        function finish(status = 'completed', elapsed) {
            /* 收尾时把同名工具的重复行合并计数，避免长列表刷屏。 */
            const lines = [...body.querySelectorAll('.agent-process-tool')];
            if (lines.length > 1) {
                const summaries = summarizeToolLines(lines.map(line => ({
                    name: line.dataset.name || '', label: line.textContent,
                    status: line.dataset.status,
                })));
                const byKey = new Map(summaries.map(s => [s.label || s.name, s]));
                const seen = new Set();
                for (const line of lines) {
                    const key = line.textContent;
                    const summary = byKey.get(key);
                    if (!summary || summary.count < 2) continue;
                    if (seen.has(key)) { line.remove(); continue; }
                    seen.add(key);
                    line.textContent = summary.failed
                        ? `${summary.label} ×${summary.count}（${summary.failed} 次未成功）`
                        : `${summary.label} ×${summary.count}`;
                    if (summary.failed) {
                        line.dataset.status = 'failed';
                        line.title = '部分操作未成功';
                    }
                }
            }
            root.classList.remove('is-running');
            root.classList.add('is-settled');
            root.open = false;
            summary.classList.remove('streaming-hint');
            const label = status === 'waiting_for_user' ? '等待你的回答' : status === 'completed' ? '处理完成' : '处理已停止';
            summary.textContent = `${label} · ${duration(elapsed ?? Date.now() - started)}`;
            root.hidden = !tools.size && !commentaryCount && !body.querySelector('.thinking-text:not(:empty)');
        }
        return {root, summary, body, commentary, tool, finish};
    }
    return {split, duration, create, summarizeToolLines};
});
