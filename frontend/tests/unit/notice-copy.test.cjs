/* 用户可见通知文案（真实生产模块 shared/notice-copy.js）。
 *
 * 2026-11-08 阅读统一：失败/限制说明只讲"停了/什么还在/下一步"；
 * 未知错误与内部异常正文不回显。两页共用这一份文案源。
 */
'use strict';
const test = require('node:test');
const assert = require('node:assert');
const copy = require('../../js/shared/notice-copy.js');

test('对话失败不能据此断定业务操作失败或要求直接重做', () => {
    for (const code of ['MODEL_PROVIDER_REJECTED', 'MODEL_PROVIDER_UNAVAILABLE']) {
        assert.doesNotMatch(copy.statusCopy(code), /操作没能执行|直接继续|重试/);
    }
});

test('已知终态码返回固定产品文案，不含预算/轮次/内部对象名', () => {
    for (const code of ['RUN_LIMIT_EXCEEDED', 'RUN_FAILED', 'REPORT_DRAFT_INVALID',
        'MODEL_PROVIDER_UNAVAILABLE', 'MODEL_PROVIDER_REJECTED', 'KNOWLEDGE_DEGRADED',
        'PLANNING_CAPABILITY_UNAVAILABLE', 'RUN_CANCELLED']) {
        const text = copy.statusCopy(code);
        assert.ok(text && text.length > 4, code);
        assert.doesNotMatch(text, /Run|Revision|Transcript|interaction|预算|工作稿/);
    }
    // 执行上限如实说明，但不再叫"预算耗尽"。
    assert.match(copy.statusCopy('RUN_LIMIT_EXCEEDED'), /执行上限/);
    assert.ok(!copy.statusCopy('RUN_LIMIT_EXCEEDED').includes('预算'));
    // 能力未就绪文案不再提已删除的候选行程概念。
    assert.doesNotMatch(copy.statusCopy('PLANNING_CAPABILITY_UNAVAILABLE'), /候选/);
});

test('未知错误码回退到通用兜底，不编造原因', () => {
    assert.strictEqual(copy.statusCopy('SOMETHING_ELSE'), '对话暂时无法继续，请稍后重试。');
    assert.strictEqual(copy.statusCopy(''), '对话暂时无法继续，请稍后重试。');
});

test('产品文案原样透传，内部异常正文一律换兜底', () => {
    assert.strictEqual(copy.displayMessage('规划草稿已被更新，请刷新后重试'),
        '规划草稿已被更新，请刷新后重试');
    assert.strictEqual(copy.displayMessage('还没有当前行程，不能生成攻略。'),
        '还没有当前行程，不能生成攻略。');
    for (const message of [
        'Recovery 数据损坏，无法恢复',
        'interaction 不属于命令指定的 Run',
        'Transcript 写入失败，Run 未启动执行',
        'Revision 不存在于该 Plan',
        'Run 执行异常: AssertionError: boom',
        '先通过 edit_working_draft 添加行程',
        'resume 目标不存在',
        'Traceback (most recent call last): ...',
    ]) {
        assert.strictEqual(copy.displayMessage(message),
            '请求未能完成，请稍后重试。', message);
    }
});

test('空与超长 message 使用兜底，不透传原文', () => {
    assert.strictEqual(copy.displayMessage(''), '请求未能完成，请稍后重试。');
    assert.strictEqual(copy.displayMessage(null), '请求未能完成，请稍后重试。');
    assert.strictEqual(copy.displayMessage('x'.repeat(121)),
        '请求未能完成，请稍后重试。');
    assert.strictEqual(copy.displayMessage('x'.repeat(120)), 'x'.repeat(120));
});

test('fromPayload 从错误体提取 message 并把关', () => {
    assert.strictEqual(copy.fromPayload({ message: '请求校验失败', code: 'VALIDATION_ERROR' }),
        '请求校验失败');
    assert.strictEqual(copy.fromPayload({ message: 'Run 执行异常: boom' }),
        '请求未能完成，请稍后重试。');
    assert.strictEqual(copy.fromPayload(null), '请求未能完成，请稍后重试。');
});

test('errorText 隐藏原始 JS 异常与内部术语，保留产品文案', () => {
    const fallback = '对话暂时无法继续，请稍后重试。';
    const typeError = new TypeError("Cannot read properties of undefined (reading 'x')");
    assert.strictEqual(copy.errorText(typeError, fallback), fallback);
    assert.strictEqual(copy.errorText(new Error('Unexpected token < in JSON'), fallback), fallback);
    assert.strictEqual(copy.errorText(new ReferenceError('foo is not defined'), fallback), fallback);
    assert.strictEqual(copy.errorText(new Error('Run 执行异常: boom'), fallback), fallback);
    assert.strictEqual(copy.errorText({}, fallback), fallback);
    assert.strictEqual(copy.errorText(new Error('连接中断，任务仍在后台运行；刷新会话可恢复。'), fallback),
        '连接中断，任务仍在后台运行；刷新会话可恢复。');
    assert.strictEqual(copy.errorText(new Error('请先完成当前对话，再制作攻略。'), fallback),
        '请先完成当前对话，再制作攻略。');
});
