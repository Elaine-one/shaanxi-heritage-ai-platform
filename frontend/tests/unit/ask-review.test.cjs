/* 已答 Ask 选中项还原（真实生产模块 shared/ask-review.js）。
 *
 * 2026-11-08 回看形态：只做可验证的精确还原——单选逐字相等、多选子集
 * 连接唯一；还原不了的保留原始回答，不伪造勾选。
 */
'use strict';
const test = require('node:test');
const assert = require('node:assert');
const review = require('../../js/shared/ask-review.js');

test('单选：与选项逐字相等才勾选，否则按自定义原文展示', () => {
    const options = ['西安市', '宝鸡市', '咸阳市'];
    assert.deepStrictEqual(review.resolveSelections(options, false, '宝鸡市'),
        { kind: 'resolved', selected: ['宝鸡市'], extra: '' });
    // 自定义答案原文保留（组件提交的就是原文），不猜近似选项。
    assert.deepStrictEqual(review.resolveSelections(options, false, '汉中市'),
        { kind: 'resolved', selected: [], extra: '汉中市' });
    assert.notDeepStrictEqual(review.resolveSelections(options, false, '西安'),
        { kind: 'resolved', selected: ['西安市'], extra: '' });
});

test('多选：子集连接唯一命中才勾选', () => {
    const options = ['皮影戏', '木版年画', '耀州窑'];
    assert.deepStrictEqual(review.resolveSelections(options, true, '木版年画'),
        { kind: 'resolved', selected: ['木版年画'], extra: '' });
    assert.deepStrictEqual(
        review.resolveSelections(options, true, '皮影戏、耀州窑'),
        { kind: 'resolved', selected: ['皮影戏', '耀州窑'], extra: '' });
    // 全部选项也是一个合法子集。
    assert.deepStrictEqual(
        review.resolveSelections(options, true, '皮影戏、木版年画、耀州窑'),
        { kind: 'resolved', selected: options, extra: '' });
});

test('多选：编码歧义时保留原始回答，不伪造勾选', () => {
    // "A、B" 既是 {A,B} 也是 {A、B} 的连接——无法判断用户选了哪个。
    const ambiguous = ['A', 'B', 'A、B'];
    assert.deepStrictEqual(review.resolveSelections(ambiguous, true, 'A、B'),
        { kind: 'raw', selected: [], extra: 'A、B' });
});

test('多选：零匹配保留原文（历史点击顺序/自定义文本无法区分，不认定其他）', () => {
    // 旧组件按点击顺序保存：连接文本与原选项顺序枚举不一致 → 无法唯一还原。
    assert.deepStrictEqual(
        review.resolveSelections(['皮影戏', '木版年画'], true, '木版年画、皮影戏'),
        { kind: 'raw', selected: [], extra: '木版年画、皮影戏' });
    // 自定义文本同样保留原文，不伪造勾选。
    assert.deepStrictEqual(
        review.resolveSelections(['紧凑', '轻松'], true, '上午紧凑下午轻松'),
        { kind: 'raw', selected: [], extra: '上午紧凑下午轻松' });
});

test('空答案不产生勾选，超长子选项数退回原文', () => {
    assert.strictEqual(review.resolveSelections(['a'], false, '').kind, 'none');
    const many = Array.from({ length: 21 }, (_, i) => `选项${i}`);
    assert.strictEqual(review.resolveSelections(many, true, '选项0、选项1').kind, 'raw');
});

test('选项列表中的非字符串项被忽略', () => {
    assert.deepStrictEqual(
        review.resolveSelections(['西安市', null, 3, '宝鸡市'], false, '宝鸡市'),
        { kind: 'resolved', selected: ['宝鸡市'], extra: '' });
});
