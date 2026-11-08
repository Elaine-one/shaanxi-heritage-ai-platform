/* 已答 Ask 的选中项还原（纯函数，Node 可测）。
 *
 * 2026-11-08 回看形态：在原选项上标记选择（✓ + 加粗），不再另起
 * "你的回答：…" 一行。题目↔回答按 question_id 关联（工作台已完成），
 * 但"知道答案文本"≠"知道选了哪些选项"——这里只做**可验证的精确还原**：
 *
 * - 单选：答案与某选项逐字相等 → 勾选该项；否则它是自定义答案
 *   （组件提交的就是原文），作为「其他：原文」同组展示。
 * - 多选：持久化的只是选项用「、」连接的合并文本。枚举选项子集，
 *   **恰好一个**子集的连接等于答案才算还原（编码可逆）；零匹配视为
 *   自定义答案；多个匹配（如某选项恰好等于其他选项的连接）编码歧义，
 *   一律保留原始回答文本，不伪造勾选。
 */
(function (root, factory) {
  if (typeof module === 'object' && module.exports) {
    module.exports = factory();
  } else {
    root.C71AskReview = factory();
  }
}(typeof self !== 'undefined' ? self : this, function () {
  'use strict';

  var SEPARATOR = '、';
  var MAX_ENUM_OPTIONS = 20;

  function optionList(options) {
    return (Array.isArray(options) ? options : [])
      .filter(function (value) { return typeof value === 'string' && value; });
  }

  /* returns {kind, selected, extra}
   * - kind 'none'：没有可展示的答案
   * - kind 'resolved'：selected=应打勾的原选项（可能为空），
   *   extra 非空时表示自定义答案（同组显示「其他：extra」）
   * - kind 'raw'：无法可靠还原，调用方保留原始回答文本
   */
  function resolveSelections(options, multiSelect, answerText) {
    var text = String(answerText || '').trim();
    var list = optionList(options);
    if (!text) return { kind: 'none', selected: [], extra: '' };
    if (!multiSelect) {
      if (list.indexOf(text) !== -1) {
        return { kind: 'resolved', selected: [text], extra: '' };
      }
      return { kind: 'resolved', selected: [], extra: text };
    }
    var n = list.length;
    if (n === 0 || n > MAX_ENUM_OPTIONS) {
      return { kind: 'raw', selected: [], extra: text };
    }
    var matches = [];
    for (var mask = 1; mask < (1 << n); mask++) {
      var subset = [];
      for (var i = 0; i < n; i++) {
        if (mask & (1 << i)) subset.push(list[i]);
      }
      if (subset.join(SEPARATOR) === text) matches.push(subset);
    }
    if (matches.length === 1) {
      return { kind: 'resolved', selected: matches[0], extra: '' };
    }
    if (matches.length === 0) {
      return { kind: 'resolved', selected: [], extra: text };
    }
    return { kind: 'raw', selected: [], extra: text };
  }

  return { resolveSelections: resolveSelections };
}));
