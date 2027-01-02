/* 会话展示与运行状态查询的共享纯函数（工作台与个人中心简略对话共用）。
 *
 * 仅承载无 DOM 依赖的格式化、增量前缀裁剪、思考时长与受控 Run 状态轮询；
 * EventSource 生命周期、状态机与 DOM 编排仍归各入口页面。
 *
 * Node 可测（CommonJS 导出）；浏览器挂 window.C71ConversationFormat。
 */
(function (root, factory) {
  if (typeof module === 'object' && module.exports) {
    module.exports = factory();
  } else {
    root.C71ConversationFormat = factory();
  }
})(typeof self !== 'undefined' ? self : this, function () {
  'use strict';

  function formatTime(value) {
    if (value === null) return '时间未知';
    const date = new Date(value);
    if (Number.isNaN(date.getTime())) return '刚刚';
    return new Intl.DateTimeFormat('zh-CN', { month: 'numeric', day: 'numeric', hour: '2-digit', minute: '2-digit' }).format(date);
  }

  // Python output_end counts Unicode code points; Array.from mirrors that
  // when trimming replay deltas split across multiple SSE frames.
  function skipPersistedDeltaPrefix(text, remaining) {
    const chars = Array.from(text);
    const skipped = Math.min(chars.length, Math.max(0, remaining));
    return { text: chars.slice(skipped).join(''), remaining: remaining - skipped };
  }

  function rememberTranscriptOutputEnds(messages, offsets) {
    (messages || []).forEach((message) => {
      const runId = message?.run_id;
      const outputEnd = Number(message?.provenance?.output_end);
      if (!runId || !Number.isFinite(outputEnd) || outputEnd < 0) return;
      const key = String(runId);
      offsets.set(key, Math.max(offsets.get(key) || 0, outputEnd));
    });
  }

  // 思考时长展示：秒级取整，≥60 秒用"X 分 Y 秒"；无跨度不显示。
  function formatThinkingDuration(durationMs) {
    const ms = Number(durationMs) || 0;
    if (ms <= 0) return '';
    const total = Math.max(1, Math.round(ms / 1000));
    if (total < 60) return `${total} 秒`;
    return `${Math.floor(total / 60)} 分 ${total % 60} 秒`;
  }

  function createFetchRunStatus(request, options = {}) {
    const defaultAttempts = options.attempts == null ? 3 : options.attempts;
    const delayMs = options.delayMs == null ? 200 : options.delayMs;
    return async function fetchRunStatus(runId, attempts = defaultAttempts) {
      for (let attempt = 0; attempt < attempts; attempt += 1) {
        try {
          const response = await request(`/runs/${encodeURIComponent(runId)}`);
          const payload = await response.json();
          if (payload && typeof payload.status === 'string') return payload.status;
        } catch (_) { /* bounded retry below */ }
        if (attempt < attempts - 1) {
          await new Promise((resolve) => setTimeout(resolve, delayMs));
        }
      }
      return null;
    };
  }

  return {
    formatTime,
    skipPersistedDeltaPrefix,
    rememberTranscriptOutputEnds,
    formatThinkingDuration,
    createFetchRunStatus,
  };
});
