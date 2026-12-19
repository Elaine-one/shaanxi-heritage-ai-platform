/* 用户可见通知文案的唯一来源（两页共用；Node 可测）。
 *
 * 2026-11-08 阅读统一：失败/限制说明只讲游客能理解的话——停了、
 * 什么还在、下一步。执行轮次、模型错误码、内部对象名（Run/Revision/
 * Transcript/interaction…）留在诊断记录，不进对话呈现。
 * 工作台与简略入口此前各维护一份近似文案，这里收敛为一份。
 */
(function (root, factory) {
  if (typeof module === 'object' && module.exports) {
    module.exports = factory();
  } else {
    root.C71NoticeCopy = factory();
  }
}(typeof self !== 'undefined' ? self : this, function () {
  'use strict';

  /* SSE/终态错误码 → 状态行文案。与持久化系统通知（transcript_output）
     同口径：同一失败不在多处解释成不同的话。 */
  var STATUS_COPY = {
    RUN_CANCELLED: '已按你的请求取消本次处理。',
    PLANNING_CAPABILITY_UNAVAILABLE: '行程生成能力还没就绪，请稍后再试。',
    MODEL_PROVIDER_UNAVAILABLE: '对话服务暂时不可用，请稍后重试。',
    // T4-2：图谱断路期（open）工具直接返回该码——仅该查询跳过，对话可继续。
    KNOWLEDGE_DEGRADED: '非遗知识图谱暂时查不了，这次查询已跳过；可以继续对话，稍后再问或换一种问法。',
    MODEL_PROVIDER_REJECTED: '助手这一轮的操作没能执行，已停止；已记录的内容不会丢，直接继续或换一种说法即可。',
    REPORT_DRAFT_INVALID: '这份攻略没有生成：行程里还缺必要的信息（日期、时间、交通或返程等）。请先补充行程再重新生成；已记录的内容不会丢失。',
    RUN_LIMIT_EXCEEDED: '这次处理到本轮的执行上限就停了，还没有完成；已保存的内容都会保留，可以发「继续」接着处理。',
    RUN_FAILED: '这次处理没有完成；已保存的内容会保留，可以重试。',
  };

  function statusCopy(code) {
    var key = String(code || '');
    return STATUS_COPY[key] || '对话暂时无法继续，请稍后重试。';
  }

  /* 后端 message 是否是写给游客的话。内部异常正文（含 Run/Revision/
     Transcript/工具注册名/堆栈特征等）一律换成语义兜底，绝不回显。 */
  var TECHNICAL_DETAIL = new RegExp([
    '\\bRun\\b', 'Revision', 'Transcript', 'interaction', 'pending_',
    'resume', 'checkpointer', 'Recovery', 'Traceback', 'Exception', 'assert',
    'run_id', 'thread_id', 'operation_id', 'SQL', 'Database', 'Stack',
    '\\b[a-z]+_[a-z_]{3,}\\b',
    '工具', '异常', '堆栈', '错误码', '工作稿', '技能', '接口', '模型服务',
  ].join('|'), 'i');

  var GENERIC = '请求未能完成，请稍后重试。';

  function displayMessage(message) {
    var value = typeof message === 'string' ? message : '';
    if (!value || value.length > 120) return GENERIC;
    if (TECHNICAL_DETAIL.test(value)) return GENERIC;
    return value;
  }

  /* HTTP 错误体 → 用户可见 message：message 缺失、超长或带内部名词时
     用兜底，已知产品文案原样透传。 */
  function fromPayload(payload) {
    return displayMessage(payload && typeof payload.message === 'string'
      ? payload.message : '');
  }

  var RAW_JS_ERROR = /^(TypeError|ReferenceError|SyntaxError|RangeError|URIError|EvalError)\b|Cannot read|is not a function|is not defined|Unexpected token|Failed to fetch|NetworkError/i;

  /* 任意 catch 到的错误 → 游客可读文案：原始 JS 异常、未包装的英文
     错误或内部术语不回显；页面统一走这里，不让 error.message 裸奔。 */
  function errorText(error, fallback) {
    var safeFallback = fallback || GENERIC;
    var value = typeof error === 'string'
      ? error
      : (error && typeof error.message === 'string' ? error.message : '');
    if (!value) return safeFallback;
    if (error && error.name && error.name !== 'Error'
        && !/RequestError$/.test(String(error.name))) return safeFallback;
    if (RAW_JS_ERROR.test(value)) return safeFallback;
    var safe = displayMessage(value);
    return safe === GENERIC ? safeFallback : safe;
  }

  return {
    statusCopy: statusCopy,
    displayMessage: displayMessage,
    fromPayload: fromPayload,
    errorText: errorText,
    _technicalDetail: TECHNICAL_DETAIL,
  };
}));
