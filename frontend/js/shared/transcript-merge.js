/* 批量提问答案的展示合并（纯函数，Node 可测）。
 *
 * 背景：批量卡的每个答案在权威 Transcript 里是**一条独立
 * user 消息**（provenance kind=interaction_answer + 同一 interaction_id）。
 * 现场提交时前端用一条合并文本画气泡，刷新/重连后若按逐条重建，就会从
 * 一条变成 N 条——用户看到的是"抖动几下答案就散开了"。
 *
 * 这里把同一 interaction_id 的答案按 transcript 顺序合并成一条，文本用「、」
 * 连接，与现场拼接方式一致，从而让节点按 role+content 复用而不是重建。
 *
 * Node 可测（CommonJS 导出）；浏览器挂 window.C71TranscriptMerge。
 */
(function (root, factory) {
  if (typeof module === 'object' && module.exports) {
    module.exports = factory();
  } else {
    root.C71TranscriptMerge = factory();
  }
}(typeof self !== 'undefined' ? self : this, function () {
  'use strict';

  function answerKey(message) {
    const provenance = message && message.provenance;
    if (!provenance || provenance.kind !== 'interaction_answer') return null;
    const interactionId = provenance.interaction_id;
    if (interactionId === undefined || interactionId === null || interactionId === '') {
      return null;
    }
    return String(interactionId);
  }

  function mergeInteractionAnswers(messages) {
    if (!Array.isArray(messages) || !messages.length) return messages;
    const groups = new Map();
    messages.forEach(function (message) {
      const key = answerKey(message);
      if (!key) return;
      if (!groups.has(key)) groups.set(key, []);
      groups.get(key).push(message);
    });
    if (!groups.size) return messages;
    const emitted = new Set();
    const merged = [];
    messages.forEach(function (message) {
      const key = answerKey(message);
      if (!key) { merged.push(message); return; }
      if (emitted.has(key)) return;   // 同一次交互的后续答案并入首条
      emitted.add(key);
      const text = groups.get(key)
        .map(function (item) { return String(item.content || '').trim(); })
        .filter(Boolean)
        .join('、');
      merged.push(Object.assign({}, message, { content: text }));
    });
    return merged;
  }

  /* 逐题答案映射：interaction_id → Map(question_id
   * → 答案文本）。**必须作用于合并前的原始消息**——展示合并把同一次
   * 交互的逐题答案折成一条、只保留首条 question_id，合并后建映射会把
   * 整段合并文本挂到第一题上（回放时会丢失题目对应关系）。工作台回看勾选用它按
   * question_id 对回 interaction_question.questions[].id。 */
  function collectAnswersByQuestion(messages) {
    var map = new Map();
    if (!Array.isArray(messages)) return map;
    messages.forEach(function (message) {
      var provenance = message && message.provenance;
      if (!provenance || provenance.kind !== 'interaction_answer') return;
      var interactionId = provenance.interaction_id;
      if (interactionId === undefined || interactionId === null || interactionId === '') return;
      var text = String(message.content || '').trim();
      if (!text) return;
      var key = String(interactionId);
      if (!map.has(key)) map.set(key, new Map());
      var byQuestion = map.get(key);
      var questionKey = String(provenance.question_id ?? '');
      if (!byQuestion.has(questionKey)) byQuestion.set(questionKey, text);
    });
    return map;
  }

  // 流中可能含临时回执，不能按文本判断它是否已归档。只有所属轮次
  // 的终态正文能替代副本。读回较早时，保留在原轮末尾，不越过下一问。
  function streamPlacement(messages, runId) {
    let after = messages.length;
    for (let i = 0; i < messages.length; i++) {
      const message = messages[i];
      if (!runId || message.run_id !== runId) continue;
      const provenance = message.provenance;
      if (message.role === 'assistant' && provenance?.kind === 'visible_output'
          && ['completed', 'failed', 'cancelled'].includes(provenance.run_status)) {
        return -1;
      }
      after = i + 1;
    }
    return after;
  }

  return {
    streamPlacement,
    mergeInteractionAnswers: mergeInteractionAnswers,
    collectAnswersByQuestion: collectAnswersByQuestion,
  };
}));
