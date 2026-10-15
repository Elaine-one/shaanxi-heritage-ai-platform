/*
 * 助手回复渲染管线（B07-D22/P4 呈现标尺批次）。
 *
 * 供工作台（agent-workbench.js）与个人中心简略对话（compact-planning.js）
 * 共用：两处的历史渲染与流式渲染都走 AssistantMarkdown.paint，行为与安全
 * 面只在此处维护。依赖（缺失时自动降级纯文本，不裸奔）：
 *   window.marked（CDN，9.x） + window.Sanitizer（js/core/sanitizer.js）
 *
 * 四件事：
 * 1. repair   中文 markdown 修复（只作用于代码围栏之外）——
 *    ① 标题粘连：模型偶尔把 "## 标题" 粘在句末标点后才换行形态出现
 *       （如 "……重试一次。## 陕西皮影戏"），前插空行使其独立成块；
 *    ② 强调闭合：闭合 ** 紧跟汉字/全角字符时 CommonMark 不成对（前置为
 *       全角标点，如 "**（1736—1795）**分化为"），改写为 <strong>——
 *       sanitizer 白名单放行 strong，观感与语法完全一致。
 * 2. extractBlocks  受控块提取：```timeline / ```compare / ```steps 三类
 *    围栏解析为结构化数据，正文里留占位 div（id 白名单可存活 sanitize），
 *    渲染后由 buildBlockElement 替换为组件 DOM。解析失败（行数不足等）
 *    自动回落：剥掉围栏、内容按普通文本留在原位——绝不吞内容。
 * 3. buildBlockElement  组件 DOM 构建（createElement/textContent，零
 *    innerHTML；组件内文本不经过白名单是因为它压根不是 HTML 字符串）。
 * 4. paint  完整管线：闭合围栏（流式）→ repair → 提取受控块 → marked →
 *    sanitize → 写回 → 组件替换。
 */
(function (global) {
    'use strict';

    const FENCE_SPLIT = /(```[\s\S]*?```)/g;
    const CONTROL_FENCE = /```(timeline|compare|steps)[ \t]*\n([\s\S]*?)```/g;

    function closeFence(text) {
        const source = String(text ?? '');
        const fences = (source.match(/```/g) || []).length;
        return fences % 2 === 1 ? source + '\n```' : source;
    }

    // 对"围栏之外"的片段施加变换（围栏段原样保留——修复不得动代码）。
    function mapOutsideFences(text, fn) {
        return String(text ?? '').split(FENCE_SPLIT).map(function (part) {
            return part.startsWith('```') ? part : fn(part);
        }).join('');
    }

    // 强调闭合修复：CommonMark 规定闭合 ** 后只能跟空白/标点，紧跟汉字
    //（如 "**（1736—1795）**分化为"）不成对、以字面星号输出。这里按
    // "出现顺序两两配对"（与 markdown 分隔符的左右配对同向）找出仅需
    // 改写的对，逐一改写为 <strong>。注意不能用单一正则全局替换——相邻
    // 星号对会错位配对（"**东路** 以…**西路**" 曾被拼成跨对改写）。
    const CJK_AFTER = /[\u3000-\u303f\u4e00-\u9fff\uff01-\uff5e\uffe0-\uffe5]/;

    function repairLooseBold(part) {
        const tokens = [];
        const scan = /\*\*/g;
        let hit;
        while ((hit = scan.exec(part)) !== null) tokens.push(hit.index);
        if (tokens.length < 2) return part;
        let result = '';
        let cursor = 0;
        for (let i = 0; i + 1 < tokens.length; i += 2) {
            const open = tokens[i];
            const close = tokens[i + 1];
            const inner = part.slice(open + 2, close);
            const next = part[close + 2] || '';
            const eligible = inner.length > 0 && !inner.includes('*')
                && !inner.includes('\n') && CJK_AFTER.test(next);
            if (!eligible) continue;
            result += part.slice(cursor, open) + '<strong>' + inner + '</strong>';
            cursor = close + 2;
        }
        return result + part.slice(cursor);
    }

    function repair(text) {
        return mapOutsideFences(text, function (part) {
            return repairLooseBold(part.replace(/([。！？；：])(#{1,6} )/g, '$1\n\n$2'));
        });
    }

    function splitPipeRow(row) {
        return String(row).split('|').map(function (value) { return value.trim(); });
    }

    function parseControlBlock(kind, body) {
        const rows = String(body ?? '').split('\n')
            .map(function (line) { return line.trim(); })
            .filter(Boolean);
        if (kind === 'timeline') {
            const items = [];
            rows.forEach(function (row) {
                const parts = splitPipeRow(row);
                if (parts.length < 2 || !parts[0] || !parts[1]) return;
                items.push({ stage: parts[0], title: parts[1], text: parts.slice(2).join('|') });
            });
            return items.length >= 2 ? { kind: kind, items: items } : null;
        }
        if (kind === 'steps') {
            const items = [];
            rows.forEach(function (row) {
                const parts = splitPipeRow(row);
                if (!parts[0]) return;
                items.push({ title: parts[0], text: parts.slice(1).join('|') });
            });
            return items.length >= 2 ? { kind: kind, items: items } : null;
        }
        if (kind === 'compare') {
            const groups = [];
            let current = null;
            rows.forEach(function (row) {
                if (/^-{2,}$/.test(row)) { current = null; return; }
                const parts = splitPipeRow(row);
                if (parts.length === 1) {
                    current = { title: parts[0], rows: [] };
                    groups.push(current);
                    return;
                }
                if (current && parts[0]) {
                    current.rows.push({ key: parts[0], value: parts.slice(1).join('|') });
                }
            });
            const usable = groups.filter(function (group) {
                return group.title && group.rows.length;
            });
            return usable.length >= 2 ? { kind: kind, groups: groups } : null;
        }
        return null;
    }

    function extractBlocks(text) {
        const blocks = [];
        const markdown = String(text ?? '').replace(CONTROL_FENCE, function (match, kind, body) {
            const parsed = parseControlBlock(kind, body);
            if (!parsed) {
                // 解析失败回落：剥掉围栏、内容按普通文本留在原位。
                return '\n\n' + String(body).trim() + '\n\n';
            }
            const index = blocks.push(parsed) - 1;
            return '\n\n<div class="ui-block" id="am-ui-' + index + '"></div>\n\n';
        });
        return { markdown: markdown, blocks: blocks };
    }

    function el(doc, tag, className, text) {
        const node = doc.createElement(tag);
        if (className) node.className = className;
        if (text !== undefined && text !== null) node.textContent = text;
        return node;
    }

    function buildBlockElement(block, doc) {
        const documentRef = doc || global.document;
        const wrap = el(documentRef, 'div', 'ui-block is-' + block.kind);
        if (block.kind === 'timeline') {
            block.items.forEach(function (item, index) {
                const last = index === block.items.length - 1;
                const row = el(documentRef, 'div', 'tl-item' + (last ? ' is-now' : ''));
                row.append(el(documentRef, 'span', 'tl-year', item.stage),
                           el(documentRef, 'span', 'tl-dot'));
                const body = el(documentRef, 'div', 'tl-body');
                body.append(el(documentRef, 'div', 'tl-title', item.title));
                if (item.text) body.append(el(documentRef, 'div', 'tl-text', item.text));
                row.append(body);
                wrap.append(row);
            });
            return wrap;
        }
        if (block.kind === 'steps') {
            block.items.forEach(function (item, index) {
                const row = el(documentRef, 'div', 'step-card');
                row.append(el(documentRef, 'span', 'step-num', String(index + 1)));
                const body = el(documentRef, 'div', 'step-body');
                body.append(el(documentRef, 'b', null, item.title));
                if (item.text) body.append(el(documentRef, 'span', 'step-text', item.text));
                row.append(body);
                wrap.append(row);
            });
            return wrap;
        }
        if (block.kind === 'compare') {
            block.groups.filter(function (group) {
                return group.title && group.rows.length;
            }).forEach(function (group) {
                const card = el(documentRef, 'div', 'cmp-card');
                card.append(el(documentRef, 'h4', null, group.title));
                group.rows.forEach(function (pair) {
                    const row = el(documentRef, 'div', 'cmp-row');
                    row.append(el(documentRef, 'span', 'cmp-key', pair.key),
                               el(documentRef, 'span', 'cmp-value', pair.value));
                    card.append(row);
                });
                wrap.append(card);
            });
            return wrap;
        }
        return wrap;
    }

    function paint(contentEl, markdownText, options) {
        if (!contentEl) return;
        const opts = options || {};
        const marked = global.marked;
        const sanitizer = global.Sanitizer;
        if (!marked || typeof marked.parse !== 'function'
            || !sanitizer || typeof sanitizer.sanitizeRichHTML !== 'function') {
            contentEl.textContent = String(markdownText ?? '');
            return;
        }
        const closed = opts.final === false ? closeFence(markdownText) : String(markdownText ?? '');
        const extracted = extractBlocks(repair(closed));
        const html = sanitizer.sanitizeRichHTML(
            marked.parse(extracted.markdown, { breaks: true, gfm: true }));
        contentEl.innerHTML = html;
        const documentRef = contentEl.ownerDocument || global.document;
        extracted.blocks.forEach(function (block, index) {
            const host = contentEl.querySelector('#am-ui-' + index);
            if (host) host.replaceWith(buildBlockElement(block, documentRef));
        });
    }

    const api = {
        closeFence: closeFence,
        repair: repair,
        parseControlBlock: parseControlBlock,
        extractBlocks: extractBlocks,
        buildBlockElement: buildBlockElement,
        paint: paint,
    };
    global.AssistantMarkdown = api;
    if (typeof module !== 'undefined' && module.exports) {
        module.exports = api;
    }
})(typeof window !== 'undefined' ? window : globalThis);
