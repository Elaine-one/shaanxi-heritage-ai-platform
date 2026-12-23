/* 思考折叠行共享控制器（完整工作台与简略规划入口共用）。
 *
 * 承载：行 DOM 构建（流式/终态留档两种形态）、流式增量渲染、净活跃
 * 计时累计，以及"默认自动跟随最新内容、用户向上滚动暂停、重新滚回
 * 底部恢复"的滚动跟随状态机。思考正文限高内滚由 CSS（max-height:
 * 220px + overflow-y:auto）负责，与外层对话区滚动相互独立。
 *
 * EventSource 生命周期与行在对话流中的编排仍归各入口页面；跨行重建
 * （Ask 挂起恢复、断线重连）的累计状态 {text, activeMs, lastSeenAt}
 * 由页面持有并在重建时传入新控制器，思考文本与时长不因重建丢失。
 *
 * Node 可测（CommonJS 导出）；浏览器挂 window.C71ThinkingRow。
 * DOM 依赖仅限 createElement/classList/style/textContent/append/
 * addEventListener 与 scrollTop/scrollHeight/clientHeight，单测可用
 * 极简替身实际执行本模块逻辑。
 */
(function (root, factory) {
  if (typeof module === 'object' && module.exports) {
    // API 合并回 root（即 module.exports）：共享层注入点与导出同对象，
    // Node 测试可直接在导出上替换协作模块。
    module.exports = Object.assign(root, factory(root));
  } else {
    root.C71ThinkingRow = factory(root);
  }
})(typeof self !== 'undefined' ? self : this, function (root) {
  'use strict';

  // 距底部在该范围内视为"在底部"。仅用于判定用户滚动位置是否回到
  // 底部（恢复跟随）；跟随中的定位始终无条件贴底，不受增量大小影响。
  const FOLLOW_THRESHOLD_PX = 24;

  function firstLine(text) {
    const lines = String(text || '').split('\n');
    for (const line of lines) {
      const trimmed = line.trim();
      if (trimmed) return trimmed;
    }
    return '';
  }

  function firstLineOfLastParagraph(text) {
    const paragraphs = String(text || '').split(/\n\s*\n/);
    for (let i = paragraphs.length - 1; i >= 0; i -= 1) {
      const line = firstLine(paragraphs[i]);
      if (line) return line;
    }
    return '';
  }

  // 流式进行中的折叠行。首个增量到达前整行隐藏（关闭思考展示时服务端
  // 不投影事件，该行不出现，不留空行）。
  function buildRow(doc) {
    const documentRef = doc || (typeof document !== 'undefined' ? document : null);
    const row = documentRef.createElement('details');
    row.className = 'thinking-row';
    const summary = documentRef.createElement('summary');
    const icon = documentRef.createElement('i');
    icon.className = 'process-icon fa-solid fa-brain';
    icon.setAttribute('aria-hidden', 'true');
    const label = documentRef.createElement('span');
    label.className = 'process-label';
    label.textContent = '思考';
    const dot = documentRef.createElement('span');
    dot.className = 'process-dot';
    dot.setAttribute('aria-hidden', 'true');
    dot.style.display = 'none';
    const preview = documentRef.createElement('span');
    preview.className = 'process-preview';
    const chevron = documentRef.createElement('i');
    chevron.className = 'process-chevron fa-solid fa-chevron-down';
    chevron.setAttribute('aria-hidden', 'true');
    summary.append(icon, label, dot, preview, chevron);
    const body = documentRef.createElement('div');
    body.className = 'thinking-text';
    row.append(summary, body);
    return { row, dot, preview, body };
  }

  // 时长格式化：统一走 C71ConversationFormat.formatThinkingDuration
  // （≤0 返回空串，天然过滤"0 秒"）；共享层未加载时退回 AgentProcess。
  function formatDurationMs(ms) {
    if (root.C71ConversationFormat?.formatThinkingDuration) {
      return root.C71ConversationFormat.formatThinkingDuration(ms);
    }
    return root.AgentProcess ? root.AgentProcess.duration(ms) : '';
  }

  // 思考行预览：净活跃时长 + 固定文案 [+ 截断提示]。与流式归档、
  // 刷新恢复两处历史行同一口径。
  function previewText(durationMs, truncated) {
    const duration = formatDurationMs(durationMs);
    const parts = [];
    if (duration && duration !== '0 秒') parts.push(duration);
    parts.push('查看思考过程');
    if (truncated) parts.push('部分内容已省略');
    return parts.join(' · ');
  }

  // 终态/历史留档行：默认收起、无进行中动画；正文为空不建行。
  function buildSettled(options, doc) {
    const text = String(options?.text || '').trim();
    if (!text) return null;
    const els = buildRow(doc);
    els.row.classList.add('is-settled');
    els.row.open = false;
    els.preview.textContent = previewText(options?.durationMs, options?.truncated);
    els.dot.style.display = '';
    els.body.textContent = text;
    return els.row;
  }

  // 流式思考行控制器。跟随状态机：默认跟随最新；用户在正文内滚动时
  // 按位置重判（离开底部即暂停、回到底部即恢复）；跟随中的定位无条件
  // 贴底，因此单帧大块增量不会脱跟。用户手动收起后保持收起（增量继续
  // 累计正文），再次展开时自动回到底部并恢复跟随。
  function createStream(state, els) {
    let following = true;

    function nearBottom() {
      return els.body.scrollTop + els.body.clientHeight
        >= els.body.scrollHeight - FOLLOW_THRESHOLD_PX;
    }
    function anchor() { els.body.scrollTop = els.body.scrollHeight; }
    function onBodyScroll() { following = nearBottom(); }
    function onToggle() {
      if (els.row.open) {
        following = true;
        anchor();
      }
    }
    els.body.addEventListener('scroll', onBodyScroll);
    els.row.addEventListener('toggle', onToggle);

    function render() {
      const line = firstLineOfLastParagraph(state.text);
      els.preview.textContent = line;
      els.dot.style.display = line ? '' : 'none';
      els.body.textContent = state.text;
    }

    return {
      state,
      els,
      // countElapsed=false 的帧（Ask 挂起等答的间隔）不累计净活跃时长；
      // 挂起结转后页面把 state.lastSeenAt 归零，恢复期首个思考帧重新起算。
      applyDelta(deltaText, countElapsed, now) {
        const text = String(deltaText || '');
        if (!text) return;
        state.text += text;
        const at = typeof now === 'number' ? now : Date.now();
        if (state.lastSeenAt && countElapsed) {
          state.activeMs += Math.max(0, at - state.lastSeenAt);
        }
        state.lastSeenAt = at;
        if (els.row.style.display === 'none') {
          els.row.style.display = '';
          els.row.open = true;
        }
        render();
        if (els.row.open && following) anchor();
      },
      // 行重建（Ask 恢复、断线重连）后整段回填：展开、跟随并锚定最新。
      // 仅在 state.text 非空时调用；空状态交给首个增量自然展开。
      resume() {
        els.row.style.display = '';
        if (!els.row.open) els.row.open = true;
        following = true;
        render();
        anchor();
      },
      anchor,
      isFollowing() { return following; },
      detach() {
        els.body.removeEventListener('scroll', onBodyScroll);
        els.row.removeEventListener('toggle', onToggle);
      },
    };
  }

  return {
    FOLLOW_THRESHOLD_PX,
    firstLineOfLastParagraph,
    buildRow,
    buildSettled,
    previewText,
    createStream,
  };
});
