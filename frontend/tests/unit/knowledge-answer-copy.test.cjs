/* 轻量问答文案映射单测（真实生产模块 shared/knowledge-answer-copy.js）。
 * reason 优先于 code；六个错误码；429 无码；未知兜底；内部异常文本不回显；
 * 客户端 abort 与服务端 task_deadline 文案一致。
 */
'use strict';
const test = require('node:test');
const assert = require('node:assert');
const copy = require('../../js/shared/knowledge-answer-copy.js');

test('reason 优先于 code（截断/任务超时/限流）', () => {
    for (const reason of ['output_truncated', 'task_deadline', 'rate_limited']) {
        const viaReason = copy.answerError('RUN_FAILED', 0, reason);
        const direct = copy.answerError(null, 0, reason);
        assert.strictEqual(viaReason, direct, reason);
        assert.ok(viaReason && viaReason.length > 4, reason);
    }
    assert.match(copy.answerError('RUN_LIMIT_EXCEEDED', 0, 'output_truncated'), /长度上限/);
    assert.match(copy.answerError('RUN_FAILED', 0, 'task_deadline'), /等得太久/);
    assert.match(copy.answerError('MODEL_PROVIDER_UNAVAILABLE', 0, 'rate_limited'), /正忙/);
});

test('六个已知 code 各自返回独立产品文案', () => {
    const codes = [
        'KNOWLEDGE_RATE_LIMITED', 'KNOWLEDGE_DEGRADED',
        'MODEL_PROVIDER_UNAVAILABLE', 'MODEL_PROVIDER_REJECTED',
        'RUN_LIMIT_EXCEEDED', 'RUN_FAILED',
    ];
    const seen = new Set();
    for (const code of codes) {
        const text = copy.answerError(code, 0);
        assert.ok(text && text.length > 4, code);
        assert.notStrictEqual(text, copy.answerError('UNKNOWN_CODE', 0), code);
        seen.add(text);
    }
    assert.strictEqual(seen.size, codes.length, '六个 code 不应共用同一兜底文案');
});

test('区分出处无效与流式内容不一致', () => {
    const code = 'MODEL_PROVIDER_REJECTED';
    assert.match(copy.answerError(code, 502, 'invalid_citation'), /引用与出处不一致/);
    assert.match(copy.answerError(code, 0, 'citation_value_mismatch'), /编号或日期/);
    assert.match(copy.answerError(code, 0, 'inconsistent_stream'), /回答内容前后不一致/);
});

test('429 无 code 使用限流文案', () => {
    assert.match(copy.answerError(null, 429), /提问的人较多/);
    assert.strictEqual(copy.answerError(null, 429),
        copy.answerError('KNOWLEDGE_RATE_LIMITED', 0));
    // 有 code 时以 code 为准（不无条件套 429）。
    assert.match(copy.answerError('RUN_FAILED', 429), /没能完成/);
});

test('未知 code / reason 与空输入回到通用兜底', () => {
    const generic = copy.answerError('SOMETHING_ELSE', 500, 'weird_reason');
    assert.strictEqual(generic, '问答暂时不可用，请稍后再试。');
    assert.strictEqual(copy.answerError(null, 0), generic);
    assert.strictEqual(copy.answerError(undefined, undefined, undefined), generic);
    assert.strictEqual(copy.answerError('', 400, ''), generic);
    // 原型键不能被普通对象查表命中（constructor/toString/__proto__）。
    for (const key of ['constructor', 'toString', '__proto__']) {
        assert.strictEqual(copy.answerError(key, 0), generic, key);
        assert.strictEqual(copy.answerError(null, 0, key), generic, key);
    }
});

test('内部异常/推理文本绝不回显', () => {
    const generic = '问答暂时不可用，请稍后再试。';
    for (const value of [
        'Traceback (most recent call last): boom',
        'Run 执行异常: AssertionError at step',
        'reasoning: 内部推理内容泄露',
        'Cannot read properties of undefined',
        'x'.repeat(500),
    ]) {
        assert.strictEqual(copy.answerError(value, 0, value), generic, value);
        const withKnownCode = copy.answerError('RUN_FAILED', 500, value);
        assert.ok(!withKnownCode.includes(value), value);
        assert.ok(Object.values(copy._codeCopy).includes(withKnownCode), value);
    }
});

test('客户端 abort 超时与服务端 task_deadline 文案一致', () => {
    const abort = { name: 'AbortError' };
    assert.strictEqual(copy.isAbortError(abort), true);
    assert.strictEqual(copy.isAbortError({ code: 20 }), true);
    assert.strictEqual(copy.isAbortError(new Error('boom')), false);
    assert.strictEqual(copy.isAbortError(null), false);
    // 前端 abort 文案与服务端 reason=task_deadline 完全一致。
    assert.strictEqual(copy.deadlineMessage(), copy.answerError(null, 0, 'task_deadline'));
    // 客户端超时略高于服务端 QA 上限（90s），低于 gunicorn（120s）。
    assert.ok(copy.REQUEST_TIMEOUT_MS > 90000 && copy.REQUEST_TIMEOUT_MS < 120000);
});
