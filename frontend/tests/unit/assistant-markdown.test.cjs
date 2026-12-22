/* 助手渲染管线（lib/assistant-markdown.js）纯逻辑单测。
 *
 * 运行：node --test frontend/tests/unit/assistant-markdown.test.cjs
 * 覆盖：中文 markdown 修复（标题粘连 / 强调闭合 / 围栏保护）、受控块
 * 提取（三类合法解析 / 解析失败回落 / 非受控围栏不受影响）、围栏悬置闭合。
 * paint（marked + sanitizer + DOM 集成）由工作台隔离浏览器用例验证。
 */
const test = require('node:test');
const assert = require('node:assert/strict');

const pipeline = require('../../lib/assistant-markdown.js');
const marked = require('../../lib/vendor/marked.min.js');

test('repair：重复标题前缀按第一个层级渲染，不外露井号', () => {
    for (let level = 1; level <= 6; level += 1) {
        const prefix = '#'.repeat(level);
        const source = `${prefix} ### ## 历史渊源\r\n\r\n正文。`;
        const html = marked.parse(pipeline.repair(source));
        assert.match(html, new RegExp(`<h${level}>历史渊源</h${level}>`));
        assert.ok(!html.includes('#'));
        assert.match(html, /<p>正文。<\/p>/);
    }
    assert.equal(pipeline.repair('### 一、历史渊源'), '### 一、历史渊源');
});

test('repair：标题修复不改写代码、转义与正文中的井号', () => {
    for (const source of [
        '```markdown\n### ### 示例\n```',
        '~~~markdown\n### ### 示例\n~~~',
        '````markdown\n```\n### ### 示例\n```\n````',
        '```markdown\n### ### 尚未闭合',
        '~~~markdown\n### ### 尚未闭合',
        '    ### ### 缩进代码',
        '`### ### 行内代码`',
        '\\### ### 转义标记',
        '普通正文中的 ### ### 字符',
        '### ###tag',
        '####### ### 非标题',
    ]) assert.equal(pipeline.repair(source), source);
    const mixed = '~~~md\n### ### 示例\n~~~\n\n### ### 正文标题';
    assert.equal(pipeline.repair(mixed), '~~~md\n### ### 示例\n~~~\n\n### 正文标题');
});

test('repair：标题粘连在句末标点后时前插空行', () => {
    const fixed = pipeline.repair('我先核对资料。知识图谱超时了，我重试一次。## 陕西皮影戏：历史与艺术特色');
    assert.match(fixed, /重试一次。\n\n## 陕西皮影戏/);
});

test('repair：闭合 ** 紧跟汉字时改写为 <strong>，且不跨对错位', () => {
    const fixed = pipeline.repair('**清乾隆年间（1736—1795）**分化为两大流派：**东路**（华县）');
    assert.match(fixed, /<strong>清乾隆年间（1736—1795）<\/strong>分化为/);
    assert.ok(!fixed.includes('**（1736—1795）**分'));
    // 第二个对以全角 （ 紧跟，同样改写；渲染结果一致
    assert.match(fixed, /<strong>东路<\/strong>（华县）/);
});

test('repair：闭合 ** 后跟空格/半角标点时保持原样（marked 原生解析）', () => {
    const source = '**定位**：国家级非遗。**东路** 以碗碗腔为主。**西路**: 弦板腔。';
    // 定位 对以全角 ： 紧跟 → 改写；其余两对后跟空格/半角冒号 → 不动
    assert.equal(pipeline.repair(source),
        '<strong>定位</strong>：国家级非遗。**东路** 以碗碗腔为主。**西路**: 弦板腔。');
});

test('repair：代码围栏内的内容不被改写', () => {
    const source = '```\n……重试一次。## 标题\n**（1736—1795）**分\n```';
    assert.equal(pipeline.repair(source), source);
});

test('closeFence：奇数围栏补齐，偶数保持', () => {
    assert.equal(pipeline.closeFence('abc'), 'abc');
    assert.equal(pipeline.closeFence('```\ncode'), '```\ncode\n```');
    assert.equal(pipeline.closeFence('```\ncode\n```'), '```\ncode\n```');
});

test('extractBlocks：timeline 合法解析并留占位', () => {
    const text = '前文\n\n```timeline\n宋代 | 已有文献记载 | 源流之一\n清乾隆 | 分东西两路 | 碗碗腔与弦板腔\n```\n\n后文';
    const out = pipeline.extractBlocks(text);
    assert.equal(out.blocks.length, 1);
    assert.equal(out.blocks[0].kind, 'timeline');
    assert.equal(out.blocks[0].items.length, 2);
    assert.equal(out.blocks[0].items[0].stage, '宋代');
    assert.match(out.markdown, /id="am-ui-0"/);
    assert.ok(!out.markdown.includes('```timeline'));
});

test('extractBlocks：timeline 行数不足时整体回落为普通文本', () => {
    const text = '```timeline\n只有一行 | 不够\n```';
    const out = pipeline.extractBlocks(text);
    assert.equal(out.blocks.length, 0);
    assert.ok(!out.markdown.includes('```'));
    assert.match(out.markdown, /只有一行 \| 不够/);
});

test('extractBlocks：compare 两组以 --- 分隔解析；单组回落', () => {
    const good = '```compare\n东路 · 华县\n声腔 | 碗碗腔\n---\n西路 · 宝鸡\n声腔 | 弦板腔\n```';
    const out = pipeline.extractBlocks(good);
    assert.equal(out.blocks.length, 1);
    assert.equal(out.blocks[0].groups.length, 2);
    assert.equal(out.blocks[0].groups[1].rows[0].value, '弦板腔');

    const bad = '```compare\n只有一组\n声腔 | 碗碗腔\n```';
    const fallback = pipeline.extractBlocks(bad);
    assert.equal(fallback.blocks.length, 0);
    assert.ok(!fallback.markdown.includes('```'));
});

test('extractBlocks：steps 解析；非受控围栏原样保留', () => {
    const out = pipeline.extractBlocks('```steps\n牛皮为材 | 24 道工序\n推皮走刀 | 刀不动、皮动\n```\n\n```python\nprint(1)\n```');
    assert.equal(out.blocks.length, 1);
    assert.equal(out.blocks[0].items[1].title, '推皮走刀');
    assert.match(out.markdown, /```python\nprint\(1\)\n```/);
});

test('extractBlocks：flow 单泳道解析为横向流程条数据（含副标题与尾注）', () => {
    const text = '```flow\n构建机: 编写 Dockerfile::多阶段构建 | 构建镜像 | 推送镜像 @Push\n```';
    const out = pipeline.extractBlocks(text);
    assert.equal(out.blocks.length, 1);
    const block = out.blocks[0];
    assert.equal(block.kind, 'flow');
    assert.equal(block.lanes.length, 1);
    assert.equal(block.lanes[0].name, '构建机');
    assert.equal(block.lanes[0].note, 'Push');
    assert.deepEqual(block.lanes[0].steps[0], { title: '编写 Dockerfile', sub: '多阶段构建' });
    assert.equal(block.lanes[0].steps.length, 3);
});

test('extractBlocks：flow 多泳道各自成列，title 元数据行被识别', () => {
    const text = '```flow\ntitle: 镜像流转\n构建机: 构建镜像 | 推送镜像 @Push\n服务器: 拉取镜像 | 运行容器 @Pull\n```';
    const block = pipeline.extractBlocks(text).blocks[0];
    assert.equal(block.kind, 'flow');
    assert.equal(block.title, '镜像流转');
    assert.equal(block.lanes.length, 2);
    assert.equal(block.lanes[1].note, 'Pull');
    assert.equal(block.lanes[1].steps[1].title, '运行容器');
});

test('extractBlocks：flow 不足两个节点时回落为普通文本', () => {
    const out = pipeline.extractBlocks('```flow\n只有一步\n```');
    assert.equal(out.blocks.length, 0);
    assert.ok(!out.markdown.includes('```'));
    assert.match(out.markdown, /只有一步/);
});

test('extractBlocks：choice 解析选项、默认项与推荐文案', () => {
    const text = '```choice\n部署方式\n*Docker Compose | 本地开发服务器 | 云托管\n'
        + 'Docker Compose => 一条命令起停三服务。\n本地开发服务器 => 改代码即生效。\n```';
    const block = pipeline.extractBlocks(text).blocks[0];
    assert.equal(block.kind, 'choice');
    assert.equal(block.title, '部署方式');
    assert.equal(block.options.length, 3);
    assert.equal(block.options[0].selected, true);
    assert.equal(block.notes['本地开发服务器'], '改代码即生效。');
});

test('extractBlocks：choice 无推荐文案或选项不足时回落', () => {
    const noNotes = '```choice\n部署方式\nA | B\n```';
    assert.equal(pipeline.extractBlocks(noNotes).blocks.length, 0);
    const oneOption = '```choice\n部署方式\nA\nA => 说明\n```';
    assert.equal(pipeline.extractBlocks(oneOption).blocks.length, 0);
});

test('repair：==重点== 渲染为 mark.hl，代码围栏内不转换', () => {
    assert.equal(pipeline.repair('确认后用==生成 HTML 攻略==导出。'),
        '确认后用<mark class="hl">生成 HTML 攻略</mark>导出。');
    const fenced = '```\n==x==\n```';
    assert.equal(pipeline.repair(fenced), fenced);
    assert.equal(pipeline.repair('==第一行\n第二行=='), '==第一行\n第二行==');
});

/* ── ==动作== 升级为可点击动作节点（decorateActionMarks）──
 * 升级发生在 sanitize 之后的 DOM 上：markdown 管线仍输出 <mark class="hl">
 * （白名单内可完整存活），宿主通过 paint/schedulePaint 的 onAction 声明
 * 处理器后才获得 data-action-text 与点击语义；无处理器保持普通高亮。 */
function fakeMark(text) {
    return {
        textContent: text,
        attrs: {},
        setAttribute(name, value) { this.attrs[name] = String(value); },
        getAttribute(name) { return this.attrs[name]; },
    };
}

function fakeContent(marks) {
    const listeners = {};
    return {
        dataset: {},
        listeners,
        addEventListener(type, fn) { (listeners[type] = listeners[type] || []).push(fn); },
        querySelectorAll: (selector) => (selector === 'mark.hl' ? marks : []),
        contains: (node) => marks.includes(node),
        dispatch(type, event) { (listeners[type] || []).forEach((fn) => fn(event)); },
    };
}

function clickTarget(mark) {
    return { closest: (selector) => selector === 'mark[data-action-text]' ? mark : null };
}

test('decorateActionMarks：有 onAction 时升级为动作节点并转发点击与回车', () => {
    const mark = fakeMark('  生成 HTML 攻略  ');
    const calls = [];
    const host = fakeContent([mark]);
    const upgraded = pipeline.decorateActionMarks(host, {
        onAction: (text, node) => calls.push([text, node]),
    });
    assert.equal(upgraded, 1);
    // data-action-text 来自已消毒的 textContent，且两端空白被修剪。
    assert.equal(mark.attrs['data-action-text'], '生成 HTML 攻略');
    assert.equal(mark.attrs.role, 'button');
    assert.equal(mark.attrs.tabindex, '0');

    host.dispatch('click', { target: clickTarget(mark) });
    assert.deepEqual(calls, [['生成 HTML 攻略', mark]]);

    // role=button 的键盘语义：Enter/Space 触发，其他键不触发。
    mark.closest = (selector) => selector === 'mark[data-action-text]' ? mark : null;
    let prevented = 0;
    host.dispatch('keydown', { key: 'Enter', target: mark,
        preventDefault: () => { prevented += 1; } });
    host.dispatch('keydown', { key: 'Escape', target: mark });
    assert.equal(calls.length, 2);
    assert.equal(prevented, 1);
});

test('decorateActionMarks：无处理器时保持普通高亮，不绑监听不加属性', () => {
    const mark = fakeMark('生成攻略');
    const host = fakeContent([mark]);
    assert.equal(pipeline.decorateActionMarks(host, {}), 0);
    assert.equal(pipeline.decorateActionMarks(host, { onAction: 'not-a-function' }), 0);
    assert.equal(mark.attrs['data-action-text'], undefined);
    assert.deepEqual(host.listeners, {});
});

test('decorateActionMarks：空白文本跳过；重复升级监听只绑一次且处理器取最新', () => {
    const empty = fakeMark('   ');
    const real = fakeMark('导出报告');
    const host = fakeContent([empty, real]);
    const seen = [];
    pipeline.decorateActionMarks(host, { onAction: (text) => seen.push('first:' + text) });
    pipeline.decorateActionMarks(host, { onAction: (text) => seen.push('second:' + text) });
    assert.equal(Object.values(host.listeners)[0].length, 1, 'click 监听不随 paint 重复绑定');
    host.dispatch('click', { target: clickTarget(real) });
    assert.equal(real.attrs['data-action-text'], '导出报告');
    assert.equal(empty.attrs['data-action-text'], undefined, '空白动作不升级');
    assert.deepEqual(seen, ['second:导出报告']);
});

/* ── 流式节流器（schedulePaint）──
 * 真机缺陷（2026-10-19）：工作台副本在定时器触发后没有清空标志，第二次
 * 及以后的增量全部被开头守卫挡掉，正文冻结到终稿才整段出现。以下三条
 * 锁住节流器的三个必要语义。 */
function fakeElement() {
    return {
        innerHTML: '',
        textContent: '',
        dataset: {},
        ownerDocument: {
            createElement: () => ({
                append() {},
                setAttribute() {},
                classList: { add() {}, toggle() {} },
                style: {},
            }),
        },
        querySelectorAll: () => [],
        querySelector: () => null,
        addEventListener: () => {},
    };
}

const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

function withMarkdownStubs(fn) {
    const previousMarked = globalThis.marked;
    const previousSanitizer = globalThis.Sanitizer;
    globalThis.marked = { parse: (text) => '<p>' + text + '</p>' };
    globalThis.Sanitizer = { sanitizeRichHTML: (html) => html };
    return Promise.resolve()
        .then(fn)
        .finally(() => {
            globalThis.marked = previousMarked;
            globalThis.Sanitizer = previousSanitizer;
        });
}

test('schedulePaint：定时器触发后标志清空，后续增量还能继续渲染', () => withMarkdownStubs(async () => {
    const el = fakeElement();
    let paints = 0;
    pipeline.schedulePaint(el, '第一段', { delay: 10, onPaint: () => { paints += 1; } });
    await sleep(30);
    assert.match(el.innerHTML, /第一段/);

    pipeline.schedulePaint(el, '第二段', { delay: 10, onPaint: () => { paints += 1; } });
    await sleep(30);
    assert.match(el.innerHTML, /第二段/);
    assert.equal(paints, 2);
}));

test('schedulePaint：排期窗口内的多次增量合并为一帧，取最新文本', () => withMarkdownStubs(async () => {
    const el = fakeElement();
    let paints = 0;
    const onPaint = () => { paints += 1; };
    pipeline.schedulePaint(el, 'A', { delay: 20, onPaint });
    pipeline.schedulePaint(el, 'AB', { delay: 20, onPaint });
    pipeline.schedulePaint(el, 'ABC', { delay: 20, onPaint });
    await sleep(50);
    assert.match(el.innerHTML, /ABC/);
    assert.equal(paints, 1);
}));

test('schedulePaint：final 立即渲染并取消待执行帧', () => withMarkdownStubs(async () => {
    const el = fakeElement();
    let paints = 0;
    const onPaint = () => { paints += 1; };
    pipeline.schedulePaint(el, '中间稿', { delay: 50, onPaint });
    pipeline.schedulePaint(el, '终稿', { final: true, onPaint });
    assert.match(el.innerHTML, /终稿/);
    assert.equal(paints, 1);
    await sleep(80);
    assert.equal(paints, 1);
}));
