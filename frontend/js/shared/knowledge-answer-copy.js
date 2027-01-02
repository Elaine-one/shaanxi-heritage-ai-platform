/* 轻量知识问答的用户可见文案唯一来源（组件 + Node 单测共用）。
 *
 * UMD：浏览器挂 window.C71KnowledgeAnswerCopy，Node 走 module.exports，
 * 与 shared/notice-copy.js 同风格。reason 优先于 code：服务端 details.reason
 * 区分同类错误码（截断/任务超时/限流），只映射封闭类别，绝不回显内部异常
 * 文本、模型推理内容或原始英文错误。
 */
(function (root, factory) {
  if (typeof module === 'object' && module.exports) {
    module.exports = factory();
  } else {
    root.C71KnowledgeAnswerCopy = factory();
  }
}(typeof self !== 'undefined' ? self : this, function () {
  'use strict';

  /* 客户端问答请求超时：略高于服务端 QA 任务上限（90s），低于反代/worker，
     使服务端先产出 task_deadline 文案，而不是浏览器先断开连接。 */
  var REQUEST_TIMEOUT_MS = 110000;

  var REASON_COPY = {
    output_truncated: '回答达到长度上限，请缩短问题或分步提问。',
    task_deadline: '这次回答等得太久，先停下来了，请稍后重试。',
    rate_limited: '回答服务正忙，请稍后再试。',
    invalid_citation: '这次回答的引用与出处不一致，请重新提问。',
    citation_value_mismatch: '回答中的编号或日期未能在所引资料中核对，请重新提问。',
    inconsistent_stream: '回答内容前后不一致，请重新提问。',
  };

  var CODE_COPY = {
    KNOWLEDGE_RATE_LIMITED: '现在提问的人较多，请稍后再试。',
    KNOWLEDGE_DEGRADED: '知识库暂时无法访问，请稍后再试。',
    MODEL_PROVIDER_UNAVAILABLE: '回答服务暂时不可用，请稍后再试。',
    MODEL_PROVIDER_REJECTED: '这次没能回答上来，换个问法再试试。',
    RUN_LIMIT_EXCEEDED: '回答超过本次处理上限，请缩短问题或稍后再试。',
    RUN_FAILED: '回答没能完成，请稍后再试。',
  };

  var GENERIC = '问答暂时不可用，请稍后再试。';
  var RATE_LIMIT_429 = '现在提问的人较多，请稍后再试。';

  function ownCopy(map, key) {
    return Object.prototype.hasOwnProperty.call(map, key) ? map[key] : null;
  }

  function answerError(code, status, reason) {
    // reason 优先于 code（details.reason 是同类错误码的更精确区分）。
    if (reason && ownCopy(REASON_COPY, reason)) return ownCopy(REASON_COPY, reason);
    if (status === 429 && !code) return RATE_LIMIT_429;
    var key = String(code || '');
    return ownCopy(CODE_COPY, key) || GENERIC;
  }

  function deadlineMessage() {
    return REASON_COPY.task_deadline;
  }

  function isAbortError(error) {
    return !!error && (error.name === 'AbortError' || error.code === 20);
  }

  return {
    answerError: answerError,
    deadlineMessage: deadlineMessage,
    isAbortError: isAbortError,
    REQUEST_TIMEOUT_MS: REQUEST_TIMEOUT_MS,
    _reasonCopy: REASON_COPY,
    _codeCopy: CODE_COPY,
  };
}));
