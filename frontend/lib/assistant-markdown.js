/*
 * 助手回复渲染管线。
 *
 * 供工作台（agent-workbench.js）与个人中心简略对话（compact-planning.js）
 * 共用：两处的历史渲染与流式渲染都走 AssistantMarkdown.paint，行为与安全
 * 面只在此处维护。依赖（缺失时自动降级纯文本，不裸奔）：
 * window.marked（CDN，9.x） + window.Sanitizer（js/core/sanitizer.js）
 *
 * 五件事：
 * 1. repair 中文 markdown 修复（只作用于代码围栏之外）——
 * ① 标题粘连：模型偶尔把 "## 标题" 粘在句末标点后才换行形态出现
 * （如 "……重试一次。## 陕西皮影戏"），前插空行使其独立成块；
 * ② 强调闭合：闭合 ** 紧跟汉字/全角字符时 CommonMark 不成对（前置为
 * 全角标点，如 "**（1736—1795）**分化为"），改写为 <strong>——
 * sanitizer 白名单放行 strong，观感与语法完全一致。
 * ③ 标题前缀重复："### ### 标题" 合并为一组标记，保留首个层级；
 * 代码围栏（含波浪线、较长围栏及未闭合围栏）中的文字不改写。
 * 2. extractBlocks 受控块提取：围栏种类与解析/构建实现集中在下面的
 * BLOCK_DEFINITIONS 注册表——新增一种块只加一个条目，正则、提取、
 * 构建三处自动跟随，不需要再改散落的 if 链。正文里留占位 div
 * （id 白名单可存活 sanitize），渲染后由 buildBlockElement 替换。
 * 解析失败（行数不足等）自动回落：剥掉围栏、内容按普通文本留在原位
 * ——绝不吞内容。
 * 3. buildBlockElement 组件 DOM 构建（createElement/textContent，零
 * innerHTML；组件内文本不经过白名单是因为它压根不是 HTML 字符串）。
 * 4. decorateCodeBlocks 代码块 chrome：sanitize 之后遍历 pre > code，
 * 加语言标签与复制按钮，并对 shell/json/yaml 做轻量高亮。高亮同样
 * 零 innerHTML（逐 token 建 span + textContent），不引第三方库。
 * 5. decorateActionMarks 动作节点：==动作== 在 repair 阶段仍写成
 * <mark class="hl">（sanitizer 白名单内，可完整存活）；paint 尾部在此
 * 统一升级——仅当宿主传入 onAction 处理器时给 mark 补 data-action-text
 * 与 button 语义，点击/回车经 contentEl 上的委托监听转发给处理器；
 * 没有处理器的宿主不升级，保持普通高亮、仍然可读。
 * 6. paint 完整管线：闭合围栏（流式）→ repair → 提取受控块 → marked →
 * sanitize → 写回 → 组件替换 → 代码块装饰 → 动作节点升级。
 */
(function (global) {
    'use strict';

    function closeFence(text) {
        const source = String(text ?? '');
        const fences = (source.match(/```/g) || []).length;
        return fences % 2 === 1 ? source + '\n```' : source;
    }

    // 对"围栏之外"的片段施加变换（围栏段原样保留——修复不得动代码）。
    function mapOutsideFences(text, fn) {
        let output = '';
        let outside = '';
        let fence = '';
        let fenceSize = 0;
        // 保留原始换行；兼容波浪线、较长围栏与尚未闭合的流式代码块。
        for (const line of String(text ?? '').split(/(?<=\n)/)) {
            const hit = line.match(/^ {0,3}(`{3,}|~{3,})([^\r\n]*)/);
            if (fence) {
                output += line;
                if (hit && hit[1][0] === fence && hit[1].length >= fenceSize
                    && !hit[2].trim()) fence = '';
            } else if (hit && (hit[1][0] === '~' || !hit[2].includes('`'))) {
                output += fn(outside) + line;
                outside = '';
                fence = hit[1][0];
                fenceSize = hit[1].length;
            } else {
                outside += line;
            }
        }
        return output + fn(outside);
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
        // 重点标记：==关键动作== → <mark class="hl">。用于标出需要用户
        // 确认或点击的动作（如「生成 HTML 攻略」），一段最多一处。
        return mapOutsideFences(text, function (part) {
            const withBreaks = part.replace(/([。！？；：])(#{1,6} )/g, '$1\n\n$2');
            // 模型可能重复输出 ATX 前缀（"### ### 标题"）。只合并行首
            // 完整的标记组，保留第一个标题层级；代码与转义标记原样保留。
            const headings = withBreaks.replace(
                /^( {0,3}#{1,6})[\t ]+(?:#{1,6}[\t ]+)+(?=\S)/gm, '$1 ');
            return repairLooseBold(headings)
                .replace(/==([^=\n]{1,60})==/g, '<mark class="hl">$1</mark>');
        });
    }

    function splitPipeRow(row) {
        return String(row).split('|').map(function (value) { return value.trim(); });
    }

    function splitLane(row) {
        // 泳道行 "构建机: 步骤 | 步骤"：只认单个冒号，且冒号前是短标签。
        // "准备文件::Dockerfile" 这类是节点标题 + 副标题，不是泳道分隔；
        // 步骤标题里常见的 "运行：docker run" 也不会被误判为泳道名。
        const match = String(row).match(/^([^|:：]{1,24})[:：](?![:：])\s*(.+)$/);
        if (!match) return { name: '', body: row };
        return { name: match[1].trim(), body: match[2].trim() };
    }

    function parseNode(raw) {
        const text = String(raw).trim();
        if (!text) return null;
        const split = text.indexOf('::');
        if (split < 0) return { title: text, sub: '' };
        return { title: text.slice(0, split).trim(), sub: text.slice(split + 2).trim() };
    }

    function parseTimeline(rows) {
        const items = [];
        rows.forEach(function (row) {
            const parts = splitPipeRow(row);
            if (parts.length < 2 || !parts[0] || !parts[1]) return;
            items.push({ stage: parts[0], title: parts[1], text: parts.slice(2).join('|') });
        });
        return items.length >= 2 ? { kind: 'timeline', items: items } : null;
    }

    function parseSteps(rows) {
        const items = [];
        rows.forEach(function (row) {
            const parts = splitPipeRow(row);
            if (!parts[0]) return;
            items.push({ title: parts[0], text: parts.slice(1).join('|') });
        });
        return items.length >= 2 ? { kind: 'steps', items: items } : null;
    }

    function parseCompare(rows) {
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
        return usable.length >= 2 ? { kind: 'compare', groups: groups } : null;
    }

    // flow 块：
    // ```flow
    // title: 镜像从构建到运行 ← 可选
    // 构建机: 编写 Dockerfile::多阶段 | 构建镜像 | 推送镜像 @Push
    // 服务器: 拉取镜像 | 运行容器 @Pull
    // ```
    // 单泳道渲染为横向流程条；多泳道渲染为并排竖列（列底尾注）。节点
    // 用 "标题::副标题" 提供第二行小字。
    function parseFlow(rows) {
        const lanes = [];
        let title = '';
        let size = '';
        rows.forEach(function (row) {
            const meta = row.match(/^(title|标题|size|尺寸)\s*[:：]\s*(.+)$/i);
            if (meta) {
                if (/^(title|标题)$/i.test(meta[1])) title = meta[2].trim();
                else size = meta[2].trim().toLowerCase();
                return;
            }
            let lane = splitLane(row);
            let note = '';
            const noteHit = lane.body.match(/\s@(\S+)\s*$/);
            if (noteHit) {
                note = noteHit[1];
                lane = { name: lane.name, body: lane.body.slice(0, noteHit.index).trim() };
            }
            const steps = splitPipeRow(lane.body).map(parseNode).filter(Boolean);
            if (!steps.length) return;
            lanes.push({ name: lane.name, note: note, steps: steps });
        });
        const total = lanes.reduce(function (sum, lane) { return sum + lane.steps.length; }, 0);
        if (total < 2) return null;
        return { kind: 'flow', title: title, size: size, lanes: lanes };
    }

    // choice 块（展示型交互，不提交后端——提问仍走 ask_user）：
    // ```choice
    // 部署方式
    // *Docker Compose | 本地开发服务器 | 云托管
    // Docker Compose => 推荐：一条命令起停三服务……
    // 本地开发服务器 => 改代码即生效，但依赖需手动维护。
    // ```
    function parseChoice(rows) {
        if (rows.length < 2) return null;
        let title = '请选择';
        let optionRow = rows[0];
        if (!optionRow.includes('|') && !optionRow.includes('=>')) {
            title = optionRow.replace(/^[#\s]+/, '').trim() || title;
            optionRow = rows[1];
            rows = rows.slice(1);
        }
        const options = splitPipeRow(optionRow).map(function (raw) {
            const text = raw.replace(/^\*/, '').trim();
            return { label: text, selected: raw.trim().startsWith('*') };
        }).filter(function (option) { return option.label; });
        if (options.length < 2) return null;
        const notes = {};
        rows.slice(1).forEach(function (row) {
            const hit = row.match(/^(.+?)\s*=>\s*(.*)$/);
            if (!hit) return;
            notes[hit[1].trim()] = hit[2].trim();
        });
        if (!Object.keys(notes).length) return null;
        const hasDefault = options.some(function (option) { return option.selected; });
        if (!hasDefault) options[0].selected = true;
        return { kind: 'choice', title: title, options: options, notes: notes };
    }

    // ── 块注册表：新增块只加一个条目，fence 正则/提取/构建自动跟随 ──
    const BLOCK_DEFINITIONS = {
        timeline: { parse: parseTimeline, build: buildTimeline },
        compare: { parse: parseCompare, build: buildCompare },
        steps: { parse: parseSteps, build: buildSteps },
        flow: { parse: parseFlow, build: buildFlow },
        choice: { parse: parseChoice, build: buildChoice },
    };
    const CONTROL_FENCE = new RegExp(
        '```(' + Object.keys(BLOCK_DEFINITIONS).join('|') + ')[ \\t]*\\n([\\s\\S]*?)```', 'g');

    function parseControlBlock(kind, body) {
        const definition = BLOCK_DEFINITIONS[kind];
        if (!definition) return null;
        const rows = String(body ?? '').split('\n')
            .map(function (line) { return line.trim(); })
            .filter(Boolean);
        return definition.parse(rows);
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

    function buildTimeline(block, doc, wrap) {
        block.items.forEach(function (item, index) {
            const last = index === block.items.length - 1;
            const row = el(doc, 'div', 'tl-item' + (last ? ' is-now' : ''));
            row.append(el(doc, 'span', 'tl-year', item.stage),
                       el(doc, 'span', 'tl-dot'));
            const body = el(doc, 'div', 'tl-body');
            body.append(el(doc, 'div', 'tl-title', item.title));
            if (item.text) body.append(el(doc, 'div', 'tl-text', item.text));
            row.append(body);
            wrap.append(row);
        });
    }

    function buildSteps(block, doc, wrap) {
        block.items.forEach(function (item, index) {
            const row = el(doc, 'div', 'step-card');
            row.append(el(doc, 'span', 'step-num', String(index + 1)));
            const body = el(doc, 'div', 'step-body');
            body.append(el(doc, 'b', null, item.title));
            if (item.text) body.append(el(doc, 'span', 'step-text', item.text));
            row.append(body);
            wrap.append(row);
        });
    }

    function buildCompare(block, doc, wrap) {
        block.groups.filter(function (group) {
            return group.title && group.rows.length;
        }).forEach(function (group) {
            const card = el(doc, 'div', 'cmp-card');
            card.append(el(doc, 'h4', null, group.title));
            group.rows.forEach(function (pair) {
                const row = el(doc, 'div', 'cmp-row');
                row.append(el(doc, 'span', 'cmp-key', pair.key),
                           el(doc, 'span', 'cmp-value', pair.value));
                card.append(row);
            });
            wrap.append(card);
        });
    }

    function buildFlow(block, doc, wrap) {
        if (block.title) wrap.append(el(doc, 'div', 'flow-title', block.title));
        const horizontal = block.lanes.length === 1;
        const layout = el(doc, 'div', horizontal ? 'flow-line' : 'flow-grid');
        // 单泳道三个节点以内自动放大字号：这正是"大字号节点框图"的形态，
        // 不必让模型额外记一个 size 指令；显式 size: large 也可强制。
        const large = block.size === 'large' || block.size === '大'
            || (horizontal && block.lanes[0].steps.length <= 3);
        if (large) layout.classList.add('is-large');

        block.lanes.forEach(function (lane) {
            const laneNode = el(doc, 'div', horizontal ? 'flow-lane is-line' : 'flow-lane');
            if (lane.name) laneNode.append(el(doc, 'span', 'flow-lane-name', lane.name));
            const steps = el(doc, 'div', horizontal ? 'flow-steps is-line' : 'flow-steps');
            lane.steps.forEach(function (step, index) {
                if (index > 0) {
                    const arrow = el(doc, 'span', 'flow-arrow',
                                     horizontal ? '→' : '↓');
                    arrow.setAttribute('aria-hidden', 'true');
                    steps.append(arrow);
                }
                const node = el(doc, 'div', 'flow-node');
                node.append(el(doc, 'b', 'flow-node-title', step.title));
                if (step.sub) node.append(el(doc, 'span', 'flow-node-sub', step.sub));
                steps.append(node);
            });
            laneNode.append(steps);
            if (lane.note) laneNode.append(el(doc, 'span', 'flow-lane-note', lane.note));
            layout.append(laneNode);
        });
        wrap.append(layout);
    }

    function buildChoice(block, doc, wrap) {
        wrap.append(el(doc, 'div', 'choice-title', block.title));
        const group = el(doc, 'div', 'choice-options');
        group.setAttribute('role', 'radiogroup');
        group.setAttribute('aria-label', block.title);
        const result = el(doc, 'div', 'choice-result');
        const resultLabel = el(doc, 'span', 'choice-result-label', '推荐');
        const resultText = el(doc, 'p', 'choice-result-text');
        result.append(resultLabel, resultText);

        const buttons = block.options.map(function (option) {
            const button = el(doc, 'button', 'choice-option', option.label);
            button.type = 'button';
            button.setAttribute('role', 'radio');
            button.setAttribute('aria-checked', 'false');
            return button;
        });

        function select(index) {
            buttons.forEach(function (button, position) {
                const active = position === index;
                button.classList.toggle('is-selected', active);
                button.setAttribute('aria-checked', String(active));
                button.tabIndex = active ? 0 : -1;
            });
            const option = block.options[index];
            const note = block.notes[option.label];
            result.hidden = !note;
            // 结果卡自带「推荐」标签，文案里再写一次「推荐：」会重复。
            resultText.textContent = note ? note.replace(/^推荐\s*[:：]\s*/, '') : '';
        }

        buttons.forEach(function (button, index) {
            button.addEventListener('click', function () { select(index); });
            button.addEventListener('keydown', function (event) {
                const step = event.key === 'ArrowRight' || event.key === 'ArrowDown' ? 1
                    : event.key === 'ArrowLeft' || event.key === 'ArrowUp' ? -1 : 0;
                if (!step) return;
                event.preventDefault();
                const next = (index + step + buttons.length) % buttons.length;
                select(next);
                buttons[next].focus();
            });
            group.append(button);
        });
        const initial = block.options.findIndex(function (option) { return option.selected; });
        select(initial < 0 ? 0 : initial);
        wrap.append(group, result);
    }

    const BUILDERS = Object.keys(BLOCK_DEFINITIONS).reduce(function (map, kind) {
        map[kind] = BLOCK_DEFINITIONS[kind].build;
        return map;
    }, {});

    function buildBlockElement(block, doc) {
        const documentRef = doc || global.document;
        const wrap = el(documentRef, 'div', 'ui-block is-' + block.kind);
        const build = BUILDERS[block.kind];
        if (build) build(block, documentRef, wrap);
        return wrap;
    }

    // ── 代码块 chrome 与轻量高亮（零外部依赖、零 innerHTML）──────────
    const LANG_LABELS = {
        bash: 'Bash', sh: 'Shell', shell: 'Shell', zsh: 'Shell',
        json: 'JSON', yaml: 'YAML', yml: 'YAML', dockerfile: 'Dockerfile',
        nginx: 'Nginx', python: 'Python', py: 'Python',
        javascript: 'JavaScript', js: 'JavaScript', html: 'HTML', css: 'CSS',
        sql: 'SQL', text: '文本', plaintext: '文本',
    };

    function detectLang(code) {
        const match = (code.className || '').match(/(?:language|lang)-([\w-]+)/i);
        return match ? match[1].toLowerCase() : '';
    }

    function appendPlain(doc, parent, text) {
        if (text) parent.append(doc.createTextNode(text));
    }

    function renderShell(doc, text, frag) {
        const KEYWORD = /^(?:docker|docker-compose|git|npm|npx|pip|pip3|python|python3|node|nginx|curl|wget|cd|ls|cp|mv|rm|mkdir|export|source|systemctl|sudo|apt|apt-get|yarn|pnpm|uvicorn|gunicorn|make|echo|cat|touch|chmod|tar|ssh|scp)$/;
        text.split('\n').forEach(function (line, lineIndex) {
            if (lineIndex > 0) frag.append(doc.createTextNode('\n'));
            let buffer = '';
            let atCommandStart = true;
            let i = 0;
            const flush = function () { appendPlain(doc, frag, buffer); buffer = ''; };
            while (i < line.length) {
                const ch = line[i];
                if (ch === '#' && (i === 0 || /\s/.test(line[i - 1]))) {
                    flush();
                    frag.append(el(doc, 'span', 'tok-comment', line.slice(i)));
                    return;
                }
                if (ch === '"' || ch === "'") {
                    flush();
                    let end = i + 1;
                    while (end < line.length && line[end] !== ch) {
                        end += line[end] === '\\' ? 2 : 1;
                    }
                    end = Math.min(end + 1, line.length);
                    frag.append(el(doc, 'span', 'tok-string', line.slice(i, end)));
                    i = end;
                    atCommandStart = false;
                    continue;
                }
                if (ch === '$') {
                    const variable = line.slice(i).match(/^\$\{?[A-Za-z_][A-Za-z0-9_]*\}?/);
                    if (variable) {
                        flush();
                        frag.append(el(doc, 'span', 'tok-var', variable[0]));
                        i += variable[0].length;
                        continue;
                    }
                }
                if (ch === '-' && /[-\w]/.test(line[i + 1] || '')) {
                    const flag = line.slice(i).match(/^--?[A-Za-z][\w-]*/);
                    if (flag) {
                        flush();
                        frag.append(el(doc, 'span', 'tok-flag', flag[0]));
                        i += flag[0].length;
                        continue;
                    }
                }
                if (atCommandStart && /[A-Za-z._/]/.test(ch)) {
                    const word = line.slice(i).match(/^[A-Za-z0-9_./-]+/);
                    if (word) {
                        flush();
                        const command = word[0].split('/').pop();
                        frag.append(el(doc, 'span',
                            KEYWORD.test(command) ? 'tok-cmd' : 'tok-path', word[0]));
                        i += word[0].length;
                        atCommandStart = false;
                        continue;
                    }
                }
                if (ch === '|' || ch === ';' || ch === '&' || ch === '(') atCommandStart = true;
                else if (!/\s/.test(ch)) atCommandStart = false;
                buffer += ch;
                i += 1;
            }
            flush();
        });
    }

    function renderJson(doc, text, frag) {
        const TOKEN = /("(?:\\.|[^"\\])*")(\s*:)?|\b(true|false|null)\b|(-?\d+(?:\.\d+)?(?:[eE][+-]?\d+)?)/g;
        let cursor = 0;
        let hit;
        while ((hit = TOKEN.exec(text)) !== null) {
            appendPlain(doc, frag, text.slice(cursor, hit.index));
            if (hit[1] !== undefined) {
                frag.append(el(doc, 'span', hit[2] ? 'tok-key' : 'tok-string', hit[1]));
                if (hit[2]) appendPlain(doc, frag, hit[2]);
            } else if (hit[3] !== undefined) {
                frag.append(el(doc, 'span', 'tok-literal', hit[3]));
            } else {
                frag.append(el(doc, 'span', 'tok-number', hit[4]));
            }
            cursor = hit.index + hit[0].length;
        }
        appendPlain(doc, frag, text.slice(cursor));
    }

    function renderYaml(doc, text, frag) {
        text.split('\n').forEach(function (line, lineIndex) {
            if (lineIndex > 0) frag.append(doc.createTextNode('\n'));
            const key = line.match(/^(\s*(?:-\s+)?)([\w.-]+)(\s*:)(.*)$/);
            if (!key) {
                const comment = line.match(/^(\s*)(#.*)$/);
                if (comment) {
                    appendPlain(doc, frag, comment[1]);
                    frag.append(el(doc, 'span', 'tok-comment', comment[2]));
                } else appendPlain(doc, frag, line);
                return;
            }
            appendPlain(doc, frag, key[1]);
            frag.append(el(doc, 'span', 'tok-key', key[2]));
            appendPlain(doc, frag, key[3] + ' ');
            const rest = key[4].trim();
            if (/^#/.test(rest)) frag.append(el(doc, 'span', 'tok-comment', rest));
            else if (/^["'].*["']$/.test(rest)) frag.append(el(doc, 'span', 'tok-string', rest));
            else if (/^(true|false|null|~|\d+(?:\.\d+)?)$/i.test(rest)) {
                frag.append(el(doc, 'span', 'tok-literal', rest));
            } else appendPlain(doc, frag, rest);
        });
    }

    function highlightCode(code, lang) {
        const doc = code.ownerDocument;
        const text = code.textContent;
        const frag = doc.createDocumentFragment();
        if (lang === 'bash' || lang === 'sh' || lang === 'shell' || lang === 'zsh') {
            renderShell(doc, text, frag);
        } else if (lang === 'json') {
            renderJson(doc, text, frag);
        } else if (lang === 'yaml' || lang === 'yml') {
            renderYaml(doc, text, frag);
        } else return;
        code.replaceChildren(frag);
    }

    function decorateCodeBlocks(contentEl) {
        const doc = contentEl.ownerDocument || global.document;
        const blocks = Array.prototype.slice.call(contentEl.querySelectorAll('pre > code'));
        blocks.forEach(function (code) {
            const pre = code.parentElement;
            if (!pre || pre.parentElement && pre.parentElement.classList.contains('code-block')) return;
            const lang = detectLang(code);
            const host = el(doc, 'div', 'code-block');
            const head = el(doc, 'div', 'code-head');
            head.append(el(doc, 'span', 'code-lang', LANG_LABELS[lang] || (lang ? lang.toUpperCase() : '代码')));
            const copy = el(doc, 'button', 'code-copy', '复制');
            copy.type = 'button';
            copy.setAttribute('aria-label', '复制代码');
            head.append(copy);
            pre.replaceWith(host);
            host.append(head, pre);
            if (lang) highlightCode(code, lang);
        });
    }

    function bindCopy(contentEl) {
        if (contentEl.dataset.amCopyBound === '1') return;
        contentEl.dataset.amCopyBound = '1';
        contentEl.addEventListener('click', async function (event) {
            const button = event.target.closest && event.target.closest('.code-copy');
            if (!button || !contentEl.contains(button)) return;
            const code = button.closest('.code-block')?.querySelector('code');
            if (!code) return;
            const text = code.textContent;
            let copied = false;
            try {
                await navigator.clipboard.writeText(text);
                copied = true;
            } catch (error) {
                try {
                    const area = document.createElement('textarea');
                    area.value = text;
                    area.setAttribute('readonly', '');
                    area.style.position = 'fixed';
                    area.style.opacity = '0';
                    document.body.append(area);
                    area.select();
                    copied = document.execCommand('copy');
                    area.remove();
                } catch (fallbackError) { copied = false; }
            }
            button.textContent = copied ? '已复制' : '复制失败';
            button.classList.toggle('is-done', copied);
            setTimeout(function () {
                button.textContent = '复制';
                button.classList.remove('is-done');
            }, 1600);
        });
    }

    /* ── ==动作== 的点击语义 ──
     * repair 阶段把 ==动作== 写成 <mark class="hl">：它本就在 sanitizer
     * 白名单内，能带着 class 完整存活，因此升级放在 sanitize 之后的 DOM
     * 上做，而不是往 markdown 里塞 button——那会被白名单拆掉。宿主通过
     * paint/schedulePaint 的 opts.onAction(actionText, node) 声明处理器；
     * 未声明的宿主（如简略对话）不升级，mark.hl 保持普通高亮、仍然可读。
     * 升级只 setAttribute（data-action-text 来自已消毒的 textContent），
     * 全程零 innerHTML；委托监听只绑一次，处理器取最新值以跟随宿主更新。 */
    function decorateActionMarks(contentEl, options) {
        const handler = options && typeof options.onAction === 'function'
            ? options.onAction : null;
        if (!handler || !contentEl || typeof contentEl.querySelectorAll !== 'function') return 0;
        const marks = Array.prototype.slice.call(contentEl.querySelectorAll('mark.hl'));
        let upgraded = 0;
        marks.forEach(function (mark) {
            const text = String(mark.textContent || '').trim();
            if (!text) return;
            mark.setAttribute('data-action-text', text);
            mark.setAttribute('role', 'button');
            mark.setAttribute('tabindex', '0');
            upgraded += 1;
        });
        if (!upgraded) return 0;
        if (contentEl.dataset.amActionBound !== '1') {
            contentEl.dataset.amActionBound = '1';
            const dispatch = function (node) {
                const current = contentEl.__amActionHandler;
                if (typeof current === 'function') {
                    current(node.getAttribute('data-action-text'), node);
                }
            };
            contentEl.addEventListener('click', function (event) {
                const node = event.target.closest
                    && event.target.closest('mark[data-action-text]');
                if (!node || !contentEl.contains(node)) return;
                dispatch(node);
            });
            contentEl.addEventListener('keydown', function (event) {
                if (event.key !== 'Enter' && event.key !== ' ') return;
                const node = event.target.closest
                    && event.target.closest('mark[data-action-text]');
                // 键盘激活只响应动作节点自身（焦点在其上），不劫持容器内
                // 其他可聚焦元素（如复制按钮）的回车。
                if (!node || node !== event.target) return;
                event.preventDefault();
                dispatch(node);
            });
        }
        contentEl.__amActionHandler = handler;
        return upgraded;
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
        const allowRichContent = opts.allowRichContent !== false;
        const extracted = allowRichContent ? extractBlocks(repair(closed))
            : { markdown: repair(closed), blocks: [] };
        const renderer = allowRichContent ? undefined : new marked.Renderer();
        if (renderer) {
            renderer.html = html => /^(?:<\/?strong>|<mark class="hl">|<\/mark>)$/.test(html)
                ? html : sanitizer.escapeHTML(html);
            renderer.image = (_href, _title, description) => sanitizer.escapeHTML(description);
            renderer.link = (_href, _title, label) => label;
        }
        const html = sanitizer.sanitizeRichHTML(
            marked.parse(extracted.markdown, { breaks: true, gfm: true, renderer }));
        contentEl.innerHTML = html;
        const documentRef = contentEl.ownerDocument || global.document;
        extracted.blocks.forEach(function (block, index) {
            const host = contentEl.querySelector('#am-ui-' + index);
            if (host) host.replaceWith(buildBlockElement(block, documentRef));
        });
        decorateCodeBlocks(contentEl);
        bindCopy(contentEl);
        decorateActionMarks(contentEl, opts);
    }

    // 流式节流渲染器（两页共用，唯一实现）。
    //
    // 每个增量都重跑整条 Markdown 管线代价太高，按 ~100ms 合并一帧。三个
    // 必须同时成立的语义（任一条漏掉都会让流式退化成"冻结后整段出现"）：
    // ① 定时器触发后必须清掉标志，下一次增量才能重新排期；
    // ② 排期窗口内到达的新增量只更新待渲染文本，定时器触发时取最新值；
    // ③ final 到来时取消待执行定时器并立刻渲染终稿。
    function schedulePaint(contentEl, markdownText, options) {
        if (!contentEl) return;
        const opts = options || {};
        const finalPass = opts.final === true;
        const delay = Number.isFinite(opts.delay) ? opts.delay : 100;
        contentEl.__amPendingMarkdown = markdownText;
        if (contentEl.__amPaintTimer) {
            if (!finalPass) return;
            clearTimeout(contentEl.__amPaintTimer);
            contentEl.__amPaintTimer = null;
        }
        const run = function () {
            contentEl.__amPaintTimer = null;
            const text = contentEl.__amPendingMarkdown;
            contentEl.__amPendingMarkdown = null;
            paint(contentEl, text, { ...opts, final: finalPass });
            if (typeof opts.onPaint === 'function') opts.onPaint();
        };
        if (finalPass) run();
        else contentEl.__amPaintTimer = setTimeout(run, delay);
    }

    const api = {
        closeFence: closeFence,
        repair: repair,
        parseControlBlock: parseControlBlock,
        extractBlocks: extractBlocks,
        buildBlockElement: buildBlockElement,
        decorateCodeBlocks: decorateCodeBlocks,
        decorateActionMarks: decorateActionMarks,
        paint: paint,
        schedulePaint: schedulePaint,
    };
    global.AssistantMarkdown = api;
    if (typeof module !== 'undefined' && module.exports) {
        module.exports = api;
    }
})(typeof window !== 'undefined' ? window : globalThis);
