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
    _is_negated,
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
    "budget_values_equivalent",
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
#: Ask 渲染的「题干 + 回答：N」问答对（`interaction_batch` 统一格式）：
#: 人数问题的裸数字回答只在相邻题干明确问人数时成立，不做全局解读。
_PAIRED_ANSWER_LINE = re.compile(r"^回答[:：]\s*(\d{1,2}|[一二两三四五六七八九十]{1,3})$")
_PAIRED_PEOPLE_QUESTION = re.compile(r"(?:几|多少)\s*个?\s*(?:人|位|名)")
_COUNT_NEGATED_PREFIX = re.compile(r"(?:不要|不想|不用|别|非|不是|没有|不)[^。；，,]{0,2}$")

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


def _paired_people_answer(user_text: str) -> tuple[int, int, list[str]] | None:
    """问答对中人数问题的裸数字回答：返回 (人数, 回答行下标, 所有行)。"""
    lines = [line.strip() for line in str(user_text or "").splitlines() if line.strip()]
    for index in range(len(lines) - 1, 0, -1):
        match = _PAIRED_ANSWER_LINE.match(lines[index])
        if match is None or not _PAIRED_PEOPLE_QUESTION.search(lines[index - 1]):
            continue
        raw = match.group(1)
        number = int(raw) if raw.isdecimal() else _CN_NUMBERS.get(raw)
        if number is not None and number > 0:
            return number, index, lines
    return None


def _later_people_mentions(lines: list[str], start_index: int) -> list[tuple[int, bool]]:
    """回答行之后的明确人数表达 (人数, 是否被否定)，按出现顺序。"""
    mentions: list[tuple[int, bool]] = []
    for line in lines[start_index + 1:]:
        text = _normalize_text(line)
        for match in _COMPANION_COUNT_PATTERN.finditer(text):
            raw = match.group(1)
            number = int(raw) if raw.isdecimal() else _CN_NUMBERS.get(raw)
            if number is None:
                continue
            prefix = text[max(0, match.start() - 5):match.start()]
            mentions.append((number, bool(_COUNT_NEGATED_PREFIX.search(prefix))))
    return mentions


def companion_count_supported(value: int, user_text: str) -> bool:
    """原话明确给出同行人数（「两个人」「2位」或问答对回答）且未被后续否定。"""
    target = int(value)
    paired = _paired_people_answer(user_text)
    if paired is not None:
        number, answer_index, lines = paired
        later = _later_people_mentions(lines, answer_index)
        if later:
            later_number, negated = later[-1]
            if negated:
                # 后文否定的是原回答人数才撤销；否定其他数字不影响原回答。
                return False if later_number == number else number == target
            return later_number > 0 and later_number == target
        return number == target
    text = _normalize_text(user_text)
    for match in _COMPANION_COUNT_PATTERN.finditer(text):
        prefix = text[max(0, match.start() - 5):match.start()]
        if _COUNT_NEGATED_PREFIX.search(prefix):
            continue
        raw = match.group(1)
        number = int(raw) if raw.isdecimal() else _CN_NUMBERS.get(raw)
        if number == target:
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


#: 受控枚举值在用户口语中的同义表达（只归一到**同一值**，不串用其他选项标签）。
_ENUM_VALUE_ALIASES: Mapping[str, Mapping[str, tuple[str, ...]]] = {
    "pace": {
        "relaxed": ("轻松", "悠闲", "慢节奏"),
        "balanced": ("劳逸结合", "适中", "均衡"),
        "intensive": ("紧凑", "高强度"),
    },
    "budget_tier": {
        "economy": ("经济", "实惠", "省钱"),
        "standard": ("标准", "适中"),
        "comfort": ("舒适",),
        "premium": ("品质", "高端", "豪华"),
    },
}


def _enum_label_state(field: str, value: str, text: str) -> str:
    """budget_tier/pace 等枚举字段：只判定**提交值自身**的标签/受控值/同义表达。

    不能拿同一字段的其他选项标签来证明当前值明确（否则用户说「节奏
    劳逸结合」时提交 raw 值 ``relaxed`` 会被别的标签误判为 explicit）。
    口语同义表达（如「节奏轻松」→ relaxed）只属该值本身，可证明当前值。
    """
    label = dict(FIELD_CHOICE_OPTIONS.get(field, ())).get(value)
    aliases = _ENUM_VALUE_ALIASES.get(field, {}).get(value, ())
    tokens = [token for token in (label, value, *aliases) if token]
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


#: 预算金额口语写法归一：1W/1w/1万 = 10000，3k/3千 = 3000。
_BUDGET_UNITS: Mapping[str, int] = {
    "万": 10000, "w": 10000, "W": 10000, "千": 1000, "k": 1000, "K": 1000,
}
_BUDGET_AMOUNT_RE = re.compile(
    r"(?<![\dA-Za-z])(\d+(?:\.\d+)?)\s*(万|[wW]|千|[kK])?\s*(?:块钱|块|元|rmb|RMB|￥|¥)?"
)
#: 「1万5」「1W5」口语：万后单个数字表示千位（15000）。
_BUDGET_TEN_THOUSAND_TAIL_RE = re.compile(
    r"(?<![\dA-Za-z])(\d+(?:\.\d+)?)\s*(万|[wW])\s*(\d)(?!\d)\s*"
    r"(?:块钱|块|元|rmb|RMB|￥|¥)?"
)
_CN_BUDGET_RE = re.compile(r"[零一二两三四五六七八九十百千万]+")
_CN_DIGITS: Mapping[str, int] = {
    "零": 0, "一": 1, "二": 2, "两": 2, "三": 3, "四": 4,
    "五": 5, "六": 6, "七": 7, "八": 8, "九": 9,
}


def _cn_budget_value(raw: str) -> float | None:
    """中文金额：一万/两万五/三千五/一百五 等口语；无单位纯中文数字不猜测。"""
    if not raw or not any(ch in raw for ch in "十百千万"):
        return None
    total: int = 0
    section: int = 0
    number: int = 0
    last_unit: int | None = None
    tail_allowed = False
    for ch in raw:
        if ch in _CN_DIGITS:
            number = _CN_DIGITS[ch]
        elif ch == "零":
            number = 0
            tail_allowed = False
        elif ch == "十":
            section += (number or 1) * 10
            number = 0
            last_unit = 10
            tail_allowed = True
        elif ch in ("百", "千"):
            if number == 0:
                return None
            unit = 100 if ch == "百" else 1000
            section += number * unit
            number = 0
            last_unit = unit
            tail_allowed = True
        elif ch == "万":
            amount = section + number
            if amount == 0:
                return None
            total += amount * 10000
            section = 0
            number = 0
            last_unit = 10000
            tail_allowed = True
        else:
            return None
    # 「一百五 / 三千五 / 一万五」口语尾数：末位数字表示下一级单位。
    if number and tail_allowed and last_unit in (100, 1000, 10000):
        total += number * (last_unit // 10)
        number = 0
    value = total + section + number
    return float(value) if value > 0 else None


_BUDGET_CAP_PREFIX = re.compile(
    r"(?:不超过|不要超过|别超过|最多|至多|上限(?:是|为)?|封顶|不高于|别高于|控制在)$"
)


def _budget_negated(text: str, start: int, end: int) -> bool:
    """预算否定复用时间意图的公共前后缀语义；上限/封顶表达不算否定。"""
    prefix = text[max(0, start - 8):start]
    if _BUDGET_CAP_PREFIX.search(prefix):
        return False
    return _is_negated(text, start, end)


def _budget_amounts(text: str) -> tuple[set[float], set[float]]:
    """用户原话中的预算金额（肯定 / 否定），统一为元。"""
    text = _normalize_text(text)
    positive: set[float] = set()
    negative: set[float] = set()

    def record(start: int, end: int, value: float) -> None:
        if value <= 0:
            return
        bucket = negative if _budget_negated(text, start, end) else positive
        bucket.add(round(value, 2))

    tail_spans: list[tuple[int, int]] = []
    for match in _BUDGET_TEN_THOUSAND_TAIL_RE.finditer(text):
        try:
            base = float(match.group(1))
            tail = int(match.group(3))
        except ValueError:
            continue
        record(match.start(), match.end(), base * 10000 + tail * 1000)
        tail_spans.append((match.start(), match.end()))
    for match in _BUDGET_AMOUNT_RE.finditer(text):
        if any(start <= match.start() < end for start, end in tail_spans):
            continue
        raw = match.group(1)
        unit = match.group(2)
        try:
            value = float(raw)
        except ValueError:
            continue
        if unit:
            value *= _BUDGET_UNITS.get(unit, 1)
        record(match.start(), match.end(), value)
    for match in _CN_BUDGET_RE.finditer(text):
        value = _cn_budget_value(match.group(0))
        if value is not None:
            record(match.start(), match.end(), value)
    return positive, negative


_BUDGET_SCOPE_PERSON_RE = re.compile(
    r"(?:人均|每人|每个人|按人|人头|/人)")
_BUDGET_SCOPE_DAY_RE = re.compile(r"(?:每天|每日|日均|每晚|/天)")
_BUDGET_CAP_RE = re.compile(
    r"(?:以内|以下|不超过|不要超过|别超过|最多|至多|上限(?:是|为)?|封顶|"
    r"不高于|别高于|控制在)")
_BUDGET_APPROX_RE = re.compile(r"(?:左右|上下|大约|大概|约莫|差不多)")
_BUDGET_MIN_RE = re.compile(r"(?:(?<!一)起步|(?<!一)起(?!码))")
_BUDGET_INCLUSION_RE = re.compile(
    r"(不含|不包括|不包含|除去|去掉|除了|含|包含|包括)"
    r"([^，,。；;、（）()【】\[\]\s|]+)")
_BUDGET_INCLUSION_NOUNS: Mapping[str, tuple[str, ...]] = {
    "traffic": ("交通", "车费", "油费", "路费", "往返"),
    "lodging": ("住宿", "酒店", "住"),
    "meals": ("餐饮", "吃饭", "用餐", "吃"),
    "tickets": ("门票", "票价", "票"),
    "experiences": ("体验", "活动"),
    "shopping": ("购物", "买东西"),
}
_BUDGET_FILLER_RE = re.compile(
    r"(?:预算|预计|花费|费用|开销|总计|总额|总|合计|人民币|rmb|RMB|整|吧|呢|啊|呀|的|了|"
    r"人均|每人|每个人|按人|人头|每天|每日|日均|每晚|全程|全部|总共|"
    r"以内|以下|不超过|不要超过|别超过|最多|至多|上限(?:是|为)?|封顶|不高于|别高于|控制在|"
    r"大约|大概|约莫|差不多|左右|上下|约|起(?:步)?|预算内|总预算内)")
_BUDGET_PUNCT_RE = re.compile(r"[\s|，,。；;、（）()【】\[\]{}<>《》\-—_~～/\\:：+]+")


def _budget_amount_spans(text: str) -> list[tuple[int, int]]:
    """金额表达在规范化文本中的区间（与 ``_budget_amounts`` 同一解析口径）。"""
    spans: list[tuple[int, int]] = []
    tail_spans: list[tuple[int, int]] = []
    for match in _BUDGET_TEN_THOUSAND_TAIL_RE.finditer(text):
        spans.append((match.start(), match.end()))
        tail_spans.append((match.start(), match.end()))
    for match in _BUDGET_AMOUNT_RE.finditer(text):
        if any(start <= match.start() < end for start, end in tail_spans):
            continue
        spans.append((match.start(), match.end()))
    for match in _CN_BUDGET_RE.finditer(text):
        if _cn_budget_value(match.group(0)) is not None:
            spans.append((match.start(), match.end()))
    spans.sort()
    merged: list[tuple[int, int]] = []
    for start, end in spans:
        if merged and start <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], end))
        else:
            merged.append((start, end))
    return merged


def _budget_qualifier_signature(text: str) -> tuple[str, ...] | None:
    """预算限定词语义签名；无法归类或残留未知词时 fail-closed 返回 None。"""
    normalized = _normalize_text(text)
    spans = _budget_amount_spans(normalized)
    if not spans:
        return None
    pieces: list[str] = []
    cursor = 0
    for start, end in spans:
        pieces.append(normalized[cursor:start])
        pieces.append("|")
        cursor = end
    pieces.append(normalized[cursor:])
    residual = "".join(pieces)

    tags: set[str] = set()
    per_person = bool(_BUDGET_SCOPE_PERSON_RE.search(residual))
    per_day = bool(_BUDGET_SCOPE_DAY_RE.search(residual))
    if per_person:
        tags.add("scope:person")
    if per_day:
        tags.add("scope:day")
    if not per_person and not per_day:
        tags.add("scope:total")
    cap = bool(_BUDGET_CAP_RE.search(residual))
    approx = bool(_BUDGET_APPROX_RE.search(residual))
    minimum = bool(_BUDGET_MIN_RE.search(residual))
    if cap:
        tags.add("bound:cap")
    if approx:
        tags.add("bound:approx")
    if minimum:
        tags.add("bound:min")
    if not (cap or approx or minimum):
        tags.add("bound:exact")

    matches = list(_BUDGET_INCLUSION_RE.finditer(residual))
    for match in matches:
        prefix, phrase = match.group(1), match.group(2)
        polarity = ("exclude"
                    if prefix in {"不含", "不包括", "不包含", "除去", "去掉", "除了"}
                    else "include")
        nouns = [
            canonical for canonical, aliases in _BUDGET_INCLUSION_NOUNS.items()
            if any(alias in phrase for alias in aliases)
        ]
        if nouns:
            for noun in nouns:
                tags.add(f"{polarity}:{noun}")
        else:
            cleaned = _BUDGET_PUNCT_RE.sub("", _BUDGET_FILLER_RE.sub("", phrase))
            if not cleaned:
                return None
            tags.add(f"{polarity}:{cleaned}")
    kept: list[str] = []
    cursor = 0
    for match in matches:
        kept.append(residual[cursor:match.start()])
        cursor = match.end()
    kept.append(residual[cursor:])
    leftover = _BUDGET_PUNCT_RE.sub("", _BUDGET_FILLER_RE.sub("", "".join(kept)))
    if leftover:
        return None
    return tuple(sorted(tags))


def budget_values_equivalent(left: Any, right: Any) -> bool:
    """预算表达等价：金额相同且语义限定词一致；限定词未知时 fail-closed。"""
    if not isinstance(left, str) or not isinstance(right, str):
        return False
    left_values, _ = _budget_amounts(left)
    right_values, _ = _budget_amounts(right)
    if not left_values or not right_values or left_values != right_values:
        return False
    left_signature = _budget_qualifier_signature(left)
    right_signature = _budget_qualifier_signature(right)
    return (left_signature is not None and left_signature == right_signature)


def _budget_value_state(value: str, text: str) -> str:
    """预算金额类型化判定：1W/1万/1万5/一万 与 1万元/1.5万元 同额归一。"""
    submitted, _ = _budget_amounts(_normalize_text(value))
    positive, negative = _budget_amounts(text)
    if submitted:
        if submitted & positive:
            return "positive"
        if submitted & negative:
            return "negated"
    # 非金额预算描述（如「不设上限/经济型」）仍走原样包含判定。
    return _text_value_state(value, text)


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
        if companion_count_supported(value, user_text):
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
        elif field == "budget_range":
            state = _budget_value_state(value, text)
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
