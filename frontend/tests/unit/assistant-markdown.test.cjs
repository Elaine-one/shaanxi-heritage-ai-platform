/* 助手渲染管线（lib/assistant-markdown.js）纯逻辑单测。
 *
 * 运行：node --test frontend/tests/unit/assistant-markdown.test.cjs
 * 覆盖：中文 markdown 修复（标题粘连 / 强调闭合 / 围栏保护）、受控块
 * 提取（三类合法解析 / 解析失败回落 / 非受控围栏不受影响）、围栏悬置闭合。
 * paint（marked + sanitizer + DOM 集成）由浏览器渲染页目验，不在本文件。
 */
const test = require('node:test');
const assert = require('node:assert/strict');

const pipeline = require('../../lib/assistant-markdown.js');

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
