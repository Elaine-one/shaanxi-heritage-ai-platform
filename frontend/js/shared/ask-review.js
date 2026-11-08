/* 已答 Ask 的选中项还原（纯函数，Node 可测）。
 *
 * 2026-11-08 回看形态：在原选项上标记选择（✓ + 加粗），不再另起
 * "你的回答：…" 一行。题目↔回答按 question_id 关联（工作台已完成），
 * 但"知道答案文本"≠"知道选了哪些选项"——这里只做**可验证的精确还原**：
 *
 * - 单选：答案与某选项逐字相等 → 勾选该项；否则它是自定义答案
 *   （单选无顺序问题，判定可靠），作为「其他：原文」同组展示。
 * - 多选：新记录由组件按**题目原选项顺序**确定性拼接（与这里的子集
 *   枚举严格可逆）；历史记录可能是旧的点击顺序连接。因此多选只有
 *   "恰一个子集按原顺序连接等于答案"才算还原；其余（零匹配=历史
 *   点击顺序或自定义文本、多匹配=编码歧义）一律**保留原始回答文本**，
 *   不伪造勾选，也不认定为自定义输入（无法区分两者）。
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
   * - kind 'resolved'：selected=应打勾的原选项（可能为空）；
   *   extra 非空时表示自定义答案（同组显示「其他：extra」，仅单选会出现）
   * - kind 'raw'：无法可靠还原（多选零匹配/歧义、超长子选项数），
   *   调用方保留原始回答文本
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
    // 零匹配（历史点击顺序连接、自定义文本）与多匹配（歧义）同样
    // 无法唯一还原选中项：保留原文，不认定为「其他」。
    return { kind: 'raw', selected: [], extra: text };
  }

  return { resolveSelections: resolveSelections };
}));
