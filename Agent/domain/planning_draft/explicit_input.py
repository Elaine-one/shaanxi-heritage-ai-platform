# -*- coding: utf-8 -*-
"""用户明确输入与模型推断的统一判定边界。

工具参数里的 ``fields`` 声称代表"用户明确说过的条件"，但模型常把常识
推断混进去。本模块以用户原话（原始输入 + 本 Run Ask 答案）为唯一证据源，
对每个待写字段做**类型化证据判定**，输出三态：

- ``explicit``：用户原话明确支持该值 → 可记 ``user_input``；
- ``negated``：用户原话明确否定该值 → 拒绝写入（不得冒名，也不得降级
  为推断——用户说过"不要"）；
- ``unsupported``：原话无对应证据 → 安全降级为 ``inferred``（见
  ``planning.FIELD_SOURCE_BASES``），摘要标注"系统推测，可修改"，
  绝不写成 ``user_input``。

判定原则：

- **小规模类型化语法**：天数（数字/中文数字+天/日，含「3到5天」范围）、
  日期（经 :mod:`Agent.domain.planning_draft.time_intent` 解析）、出行
  方式、同行关系/人数用专属模式；其余字段用"值原样出现在原话中"的
  包含判定（含枚举标准中文标签），不做语义猜测；
- **不猜测**：无法唯一确定时一律 ``unsupported``，由降级/Ask 处理；
- 时间意图解析只依赖 ``time_intent``（无网络、无模型调用）。
"""
from __future__ import annotations

import re
from datetime import date
from typing import Any, Mapping

from Agent.domain.planning_draft.planning import (
    FIELD_CHOICE_OPTIONS,
    INTEREST_LABELS,
)
from Agent.domain.planning_draft.time_intent import (
    TimeIntent,
    match_state,
    negated_time_targets,
    parse_time_intent,
)

__all__ = [
    "companion_group_supported",
    "companion_count_supported",
    "travel_days_supported",
    "travel_mode_supported",
    "plan_date_supported",
    "field_evidence_state",
    "parse_evidence_intent",
    "parse_evidence_negations",
]

_COMPANION_GROUP_PATTERNS: Mapping[str, re.Pattern[str]] = {
    "solo": re.compile(r"(一个人|独自|单人|自己一个|只有我|就我|单独出行)"),
    "couple": re.compile(
        r"(情侣|夫妻|伴侣|对象|老公|老婆|男朋友|女朋友|男友|女友|两口子|爱人)"),
    "family": re.compile(r"(家庭|家人|父母|爸妈|带孩子|带娃|亲子|老人|长辈|一家)"),
    "friends": re.compile(r"(朋友|同学|闺蜜|兄弟|结伴|好友|同事)"),
    "group": re.compile(r"(团体|团队|跟团|集体|团建|公司|多人团)"),
}

#: 人数单位必须是「人/位/名/个人」：不能把「3个非遗项目」误当 3 人。
_COMPANION_COUNT_PATTERN = re.compile(
    r"(\d{1,2}|[一二两三四五六七八九十]+)\s*(?:个人|人|位|名)")

_TRAVEL_MODE_PATTERNS: Mapping[str, re.Pattern[str]] = {
    "self_driving": re.compile(r"(自驾|开车|驾车|自己开|租车)"),
    "public_transport": re.compile(
        r"(公共交通|公交|地铁|高铁|火车|动车|大巴|客车|班车|打车|网约车|飞机|航班|机场)"),
    "charter": re.compile(r"(包车|专车)"),
}
_TRAVEL_UNDECIDED = re.compile(r"(还没想好|没想好|未定|不确定|都可以|随便|都行)")
_TRAVEL_CONTEXT = re.compile(r"(出行方式|交通|怎么走|怎么去|怎么出行|坐车|开车|高铁|公交|自驾)")

#: 中文数字/单位（与 ``planning`` 词表同源语义：去单位不是猜区间）。
_CN_NUMBERS: Mapping[str, int] = {
    "一": 1, "两": 2, "二": 2, "三": 3, "四": 4, "五": 5,
    "六": 6, "七": 7, "八": 8, "九": 9, "十": 10,
}

_UNSUPPORTED_REASONS: Mapping[str, str] = {
    "travel_days": (
        "用户原话没有明确单值天数（如「两天」「3天」）；「玩几天」「3到5天」"
        "这类表达只能作为建议（inferred）或先用 ask_user 确认，不要写成"
        "用户明确条件"),
    "companion_count": (
        "用户原话没有明确同行人数；只知道关系时只写 companion_group，"
        "不要把模型推断写成用户明确人数"),
    "plan_date": (
        "用户原话没有明确到某一天的日期；模糊表达（找个周末/周内/下个月）"
        "只能作为建议（inferred）或先用 ask_user 确认"),
    "companion_group": (
        "用户原话没有明确同行关系（如情侣/夫妻、朋友、家人、独自等）；"
        "只知道人数时只写 companion_count，不要把人数或模型推断写成"
        "同行关系"),
    "travel_mode": (
        "用户原话没有明确出行方式；不要用模型假设写入 user_input，"
        "保留待确认或用 ask_user 询问"),
}


def _normalize_text(text: str) -> str:
    return re.sub(r"\s+", "", str(text or ""))


def _match_state(pattern: re.Pattern[str], text: str) -> str:
    return match_state(pattern, text)


def companion_group_supported(value: str, user_text: str) -> bool:
    pattern = _COMPANION_GROUP_PATTERNS.get(str(value or ""))
    return bool(pattern and _match_state(pattern, _normalize_text(user_text)) == "positive")


def companion_count_supported(value: int, user_text: str) -> bool:
    """原话明确给出同行人数（「两个人」「2位」）且未被否定。"""
    text = _normalize_text(user_text)
    for match in _COMPANION_COUNT_PATTERN.finditer(text):
        prefix = text[max(0, match.start() - 5):match.start()]
        if re.search(r"(?:不要|不想|不用|别|非|不是|没有|不)[^。；，,]{0,2}$", prefix):
            continue
        raw = match.group(1)
        number = int(raw) if raw.isdecimal() else _CN_NUMBERS.get(raw)
        if number == int(value):
            return True
    return False


def travel_days_supported(value: int, user_text: str, *,
                          intent: TimeIntent | None = None) -> bool:
    """原话明确给出单值天数（「两天」「3天」），范围表达不算明确单值。"""
    resolved = intent if intent is not None else parse_time_intent(user_text, date.today())
    return resolved.pins_day_count(int(value))


def travel_mode_supported(value: str, user_text: str) -> bool:
    text = _normalize_text(user_text)
    value = str(value or "")
    if value == "undecided":
        if not _TRAVEL_UNDECIDED.search(text):
            return False
        # “日期都可以/时间随便”不是对出行方式的明确回答。
        if _DATE_CONTEXT.search(text) and not _TRAVEL_CONTEXT.search(text):
            return False
        return True
    pattern = _TRAVEL_MODE_PATTERNS.get(value)
    return bool(pattern and _match_state(pattern, text) == "positive")


_DATE_CONTEXT = re.compile(r"(日期|时间|出发|哪天|什么时候)")


def plan_date_supported(user_text: str) -> bool:
    """原话是否明确到某一天（相对日/周X/明确日期/带前缀周末均算）。"""
    intent = parse_time_intent(user_text, date.today())
    return bool(intent.start_date and not intent.needs_confirmation)


def parse_evidence_intent(user_text: str, today: date) -> TimeIntent | None:
    """证据文本的时间意图（空文本返回 ``None``）。"""
    if not _normalize_text(user_text):
        return None
    return parse_time_intent(user_text, today)


def parse_evidence_negations(user_text: str, today: date) -> Mapping[str, Any] | None:
    """证据文本中被否定的时间目标（空文本返回 ``None``）。"""
    if not _normalize_text(user_text):
        return None
    return negated_time_targets(user_text, today)


def _enum_label_state(field: str, value: str, text: str) -> str:
    """budget_tier/pace 等枚举字段：只判定**提交值自身**的标签/受控值。

    不能拿同一字段的其他选项标签来证明当前值明确（否则用户说「节奏
    劳逸结合」时提交 raw 值 ``relaxed`` 会被别的标签误判为 explicit）。
    """
    label = dict(FIELD_CHOICE_OPTIONS.get(field, ())).get(value)
    tokens = [token for token in (label, value) if token]
    states = [_match_state(re.compile(re.escape(token)), text)
              for token in tokens]
    if "positive" in states:
        return "explicit"
    if "negated" in states:
        return "negated"
    return "unsupported"


def _interest_item_state(item: str, text: str) -> str:
    """单个兴趣项的否定感知包含判定：``explicit`` / ``negated`` / ``none``。"""
    label = INTEREST_LABELS.get(item, item)
    states = [
        _match_state(re.compile(re.escape(token)), text)
        for token in (label, item) if token
    ]
    if "positive" in states:
        return "explicit"
    if "negated" in states:
        return "negated"
    return "none"


def _text_value_state(value: str, text: str) -> str:
    """通用文本值的否定感知包含判定（与枚举同尺：值原样出现才算明确）。"""
    normalized = _normalize_text(value)
    if not normalized:
        return "none"
    return _match_state(re.compile(re.escape(normalized)), text)


_LOCATION_SUFFIXES = ("自治区", "自治州", "地区", "省", "市", "县", "区", "镇")


def _location_variants(value: str) -> tuple[str, ...]:
    """出发地行政后缀归一（西安市→西安→…），仅用于同义行政层级证据。"""
    normalized = _normalize_text(value)
    variants = [normalized] if normalized else []
    current = normalized
    for _ in range(3):
        for suffix in _LOCATION_SUFFIXES:
            if current.endswith(suffix) and len(current) - len(suffix) >= 2:
                current = current[: -len(suffix)]
                if current not in variants:
                    variants.append(current)
                break
        else:
            break
    return tuple(variants)


def _location_value_state(value: str, text: str) -> str:
    states = [_match_state(re.compile(re.escape(variant)), text)
              for variant in _location_variants(value)]
    if "positive" in states:
        return "positive"
    if "negated" in states:
        return "negated"
    return "none"


def field_evidence_state(
    field: str,
    value: Any,
    user_text: str,
    *,
    intent: TimeIntent | None = None,
    negated: Mapping[str, Any] | None = None,
) -> str:
    """单字段证据判定：``"explicit"`` / ``"unsupported"`` / ``"negated"``。

    ``intent``/``negated`` 由调用方对同一证据文本解析一次后传入（避免
    重复扫描）；未传时按需就地解析（以 ``date.today()`` 为基准）。
    """
    text = _normalize_text(user_text)
    if not text:
        return "unsupported"
    # 就地解析传**原始文本**而非去空白副本：时间意图/否定目标的多行
    # 逻辑（原始请求 + Ask 问答对）依赖行结构，去空白会把问答对压成
    # 一段并使裸数字与题号粘连。
    if intent is None:
        intent = parse_time_intent(user_text, date.today())
    if negated is None:
        negated = negated_time_targets(user_text, date.today())

    if field == "travel_days":
        if isinstance(value, bool) or not isinstance(value, int):
            return "unsupported"
        if intent.pins_day_count(value):
            return "explicit"
        if value in negated.get("day_counts", frozenset()):
            return "negated"
        return "unsupported"

    if field == "companion_count":
        if isinstance(value, bool) or not isinstance(value, int):
            return "unsupported"
        if companion_count_supported(value, text):
            return "explicit"
        return "unsupported"

    if field == "plan_date":
        if not isinstance(value, str):
            return "unsupported"
        if intent.pins_date(value):
            return "explicit"
        # 否定优先于包含兜底：用户说「不要 2026-12-26」时该日期已进否定
        # 集合，不能因原样出现而判 explicit。
        if value in negated.get("dates", frozenset()):
            return "negated"
        # 用户原话里原样出现该 ISO 日期（区间/年份变体之外的直写）。
        if value in text:
            return "explicit"
        return "unsupported"

    if field == "companion_group":
        state = _match_state(
            _COMPANION_GROUP_PATTERNS.get(str(value), re.compile(r"(?!x)x")), text)
        if state == "positive":
            return "explicit"
        if state == "negated":
            return "negated"
        return "unsupported"

    if field == "travel_mode":
        if value == "undecided":
            return "explicit" if travel_mode_supported("undecided", text) else "unsupported"
        state = _match_state(
            _TRAVEL_MODE_PATTERNS.get(str(value), re.compile(r"(?!x)x")), text)
        if state == "positive":
            return "explicit"
        if state == "negated":
            return "negated"
        return "unsupported"

    if field in ("budget_tier", "pace"):
        return _enum_label_state(field, str(value), text)

    if field == "interests":
        values = (value,) if isinstance(value, str) else tuple(value or ())
        if not values or not all(isinstance(item, str) and item for item in values):
            return "unsupported"
        states = [_interest_item_state(item, text) for item in values]
        if "negated" in states:
            return "negated"
        if all(state == "explicit" for state in states):
            return "explicit"
        return "unsupported"

    if field == "heritage_interests":
        values = (value,) if isinstance(value, str) else tuple(value or ())
        if not values or not all(isinstance(item, str) for item in values):
            return "unsupported"
        # 逐项否定感知包含判定（match_state 词表：positive/negated/none）。
        states = [
            _match_state(re.compile(re.escape(item.strip())), text)
            if item.strip() else "none"
            for item in values
        ]
        if "negated" in states:
            return "negated"
        if all(state == "positive" for state in states):
            return "explicit"
        return "unsupported"

    # 文本字段（出发地/预算/特殊要求等）：值原样出现在用户原话中才算明确；
    # 被否定（「预算不是3000」）的值判 negated，不得写成 user_input。
    if isinstance(value, str):
        if field == "departure_location":
            state = _location_value_state(value, text)
        else:
            state = _text_value_state(value, text)
        if state == "positive":
            return "explicit"
        if state == "negated":
            return "negated"
    return "unsupported"


def unsupported_field_reason(field: str) -> str:
    """降级原因文案（回执/错误细节用；未知字段给通用文案）。"""
    return _UNSUPPORTED_REASONS.get(
        field,
        "用户原话没有明确该条件；不要把模型推断写成用户明确条件，"
        "改为 inferred 建议或用 ask_user 确认")
