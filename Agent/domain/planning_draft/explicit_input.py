# -*- coding: utf-8 -*-
"""用户明确输入与模型推断的统一判定边界。

工具参数里的 ``fields`` 声称代表"用户明确说过的条件"，但模型常把常识
推断混进去。本模块以用户原话（初始消息 + 本 Run 各轮 Ask 答案）为唯一
证据源，对每个待写字段做**类型化证据判定**，输出三态：

- ``explicit``：用户原话明确支持该值 → 可记 ``user_input``；
- ``negated``：用户原话明确否定该值 → 拒绝写入（不得冒名，也不得降级
  为推断——用户说过"不要"）；
- ``unsupported``：原话无对应证据 → 安全降级为 ``inferred``（见
  ``planning.FIELD_SOURCE_BASES``），摘要标注"系统推测，可修改"，
  绝不写成 ``user_input``。

证据边界（关键）：

- Ask 的**题干只提供上下文**，不进入用户原话扫描；只有用户的答案/消息
  才是证据，且按问题作用域隔离——某题声明了 ``field`` 时，其答案只用于
  该字段；未声明 ``field`` 时仅用题干主题判断它是否在回答该字段（题干
  本身不是证据）；不同问题的数字、单位、否定不互相污染；
- 同一字段按时间顺序解析用户表达，最后一次明确表达（改口/否定）生效；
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
    _DAY_QUESTION_PROMPT,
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
    "normalize_user_evidence",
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

#: 人数单位必须是「人/位/名/个人」：不能把「3个非遗项目」误当 3 人；
#: 「3人间」是房型词而非人数，单位后紧跟「间」不算人数表达。
_COMPANION_COUNT_PATTERN = re.compile(
    r"(\d{1,2}|[一二两三四五六七八九十]+)\s*(?:个人|人(?!间)|位|名)")
#: 人数问题题干上下文（只用于解释裸数字答案，本身不是证据）。
_PAIRED_PEOPLE_QUESTION = re.compile(r"(?:几|多少)\s*个?\s*(?:人(?!间)|位|名)")
_BARE_QUANTITY = re.compile(r"^(\d{1,2}|[一二两三四五六七八九十]{1,3})$")
_QA_ANSWER_LINE = re.compile(r"^回答[:：]\s*(.*)$")
_QA_NUMBERED_PROMPT = re.compile(r"^\d+[.、]\s*(.+)$")

_TRAVEL_MODE_PATTERNS: Mapping[str, re.Pattern[str]] = {
    "self_driving": re.compile(r"(自驾|开车|驾车|自己开|租车)"),
    "public_transport": re.compile(
        r"(公共交通|公交|地铁|高铁|火车|动车|大巴|客车|班车|打车|网约车|飞机|航班|机场)"),
    "charter": re.compile(r"(包车|专车)"),
}
_TRAVEL_UNDECIDED = re.compile(r"(还没想好|没想好|未定|不确定|都可以|随便|都行)")
_TRAVEL_CONTEXT = re.compile(
    r"(出行方式|交通|怎么走|怎么去|怎么出行|坐车|开车|自驾|驾车|自己开|租车|"
    r"公共交通|公交|地铁|高铁|火车|动车|大巴|客车|班车|打车|网约车|飞机|航班|机场|包车|专车)")
_TRAVEL_MODE_OPTION_PATTERNS: Mapping[str, re.Pattern[str]] = {
    **_TRAVEL_MODE_PATTERNS, "undecided": _TRAVEL_UNDECIDED}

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


def _parse_count_number(raw: str) -> int | None:
    raw = str(raw or "").strip()
    if not raw:
        return None
    if raw.isdecimal():
        return int(raw)
    return _CN_NUMBERS.get(raw)


def _parse_qa_evidence_text(text: str) -> list[dict[str, Any]]:
    """把 Ask 渲染文本拆成结构化证据：题干只做上下文，回答行才是用户原话。"""
    source = str(text or "")
    expanded: list[str] = []
    for line in source.splitlines():
        stripped = line.strip()
        if stripped and not stripped.startswith(("回答：", "回答:")):
            split_at = None
            for marker in ("回答：", "回答:"):
                index = line.find(marker)
                if index > 0:
                    split_at = index
                    break
            if split_at is not None:
                prefix = line[:split_at].strip()
                if ("？" in prefix or "?" in prefix
                        or _QA_NUMBERED_PROMPT.match(prefix)):
                    expanded.append(prefix)
                    expanded.append(line[split_at:].strip())
                    continue
        expanded.append(line)
    raw_lines = expanded
    if not any(_QA_ANSWER_LINE.match(line.strip()) for line in raw_lines):
        stripped = source.strip()
        return [{"kind": "message", "text": stripped}] if stripped else []
    records: list[dict[str, Any]] = []
    pending_prompt: list[str] = []
    index = 0
    while index < len(raw_lines):
        line = raw_lines[index].strip()
        index += 1
        if not line:
            pending_prompt = []
            continue
        numbered = _QA_NUMBERED_PROMPT.match(line)
        if numbered:
            pending_prompt = [numbered.group(1).strip()]
            continue
        answer_match = _QA_ANSWER_LINE.match(line)
        if answer_match:
            records.append({
                "kind": "ask_answer",
                "question_id": "",
                "field": "",
                "prompt": " ".join(part for part in pending_prompt if part).strip(),
                "answer": answer_match.group(1).strip(),
            })
            pending_prompt = []
            continue
        lookahead = index
        while lookahead < len(raw_lines) and not raw_lines[lookahead].strip():
            lookahead += 1
        if lookahead < len(raw_lines) and _QA_ANSWER_LINE.match(raw_lines[lookahead].strip()):
            pending_prompt.append(line)
            continue
        pending_prompt = []
        records.append({"kind": "message", "text": line})
    return records


def normalize_user_evidence(source: Any) -> list[dict[str, Any]]:
    """证据源归一为有序记录：文本按问答渲染格式拆分，记录列表保持结构。

    记录形态：
    - ``{"kind": "message", "text": ...}``：无题干的用户消息；
    - ``{"kind": "ask_answer", "question_id": ..., "field": ...,
      "prompt": ..., "answer": ...}``：Ask 单题答案（prompt 仅上下文）。
    """
    if isinstance(source, str):
        return _parse_qa_evidence_text(source)
    if isinstance(source, Mapping):
        source = (source,)
    if not isinstance(source, (list, tuple)):
        return []
    records: list[dict[str, Any]] = []
    for item in source:
        if not isinstance(item, Mapping):
            continue
        has_answer = "answer" in item
        kind = str(item.get("kind") or ("ask_answer" if has_answer else "message"))
        if kind == "ask_answer":
            answer = str(item.get("answer") or "").strip()
            prompt = str(item.get("prompt") or "").strip()
            field = str(item.get("field") or "").strip()
            question_id = str(item.get("question_id") or "").strip()
            if answer or prompt or field:
                records.append({
                    "kind": "ask_answer",
                    "question_id": question_id,
                    "field": field,
                    "prompt": prompt,
                    "answer": answer,
                })
        else:
            text = str(item.get("text", item.get("content", "")) or "").strip()
            if text:
                records.append({"kind": "message", "text": text})
    return records


def _day_answer_fragment(answer: str) -> str:
    """天数问题的裸数字回答转成同义天数片段，仅用于证据解析，不改原话。"""
    text = str(answer or "").strip()
    if _BARE_QUANTITY.match(text):
        return f"{text}天"
    return text


_QUESTION_FIELD_HINTS: Mapping[str, tuple[str, ...]] = {
    "departure_location": ("出发地", "从哪里", "从哪儿", "从哪", "哪里出发", "哪儿出发"),
    "travel_days": ("行程天数", "天数", "几天", "多少天"),
    "travel_mode": ("出行方式", "交通方式", "怎么去", "怎么走", "怎么过去", "怎么到达", "怎么出行", "交通"),
    "budget_range": ("预算", "花多少钱"),
    "companion_group": ("同行人群", "同行", "和谁", "谁一起", "同伴", "哪些人"),
    "budget_tier": ("预算档位", "档位"),
    "companion_count": ("同行人数", "人数", "几个人", "几位", "多少人"),
    "pace": ("节奏", "行程风格"),
    "interests": ("主题偏好", "兴趣", "主题"),
    "heritage_interests": ("非遗项目", "项目兴趣", "具体项目"),
    "special_requests": ("特殊要求", "特殊限制", "其他要求", "限制"),
    "plan_date": ("出发日期", "日期", "哪天", "几号", "什么时候", "出发时间"),
}


def _question_matches_field(field: str, prompt: str) -> bool:
    """题干上下文是否在问该字段（只作问题作用域判断，不进入证据文本）。"""
    text = str(prompt or "").strip()
    if not text:
        return False
    if field == "companion_count" and _PAIRED_PEOPLE_QUESTION.search(text):
        return True
    if field == "travel_days" and _DAY_QUESTION_PROMPT.search(text):
        return True
    if field == "travel_mode" and _TRAVEL_CONTEXT.search(text):
        return True
    if field == "plan_date" and _DATE_CONTEXT.search(text):
        return True
    return any(token in text for token in _QUESTION_FIELD_HINTS.get(field, ()))


def _time_evidence_text(records: list[dict[str, Any]]) -> str:
    """时间证据域：用户消息 + 与时间字段相关的 Ask 答案；题干不进入。"""
    parts: list[str] = []
    for record in records:
        if record.get("kind") == "message":
            parts.append(str(record.get("text") or ""))
            continue
        field = str(record.get("field") or "")
        if field and field not in {"travel_days", "plan_date"}:
            continue
        answer = str(record.get("answer") or "")
        if not answer:
            continue
        prompt = str(record.get("prompt") or "")
        asks_days = bool(field == "travel_days"
                         or (not field and _DAY_QUESTION_PROMPT.search(prompt)))
        asks_date = bool(field == "plan_date"
                         or (not field and _question_matches_field("plan_date", prompt)))
        if not field and not (asks_days or asks_date):
            continue
        if asks_days:
            answer = _day_answer_fragment(answer)
        parts.append(answer)
    return "\n".join(part for part in parts if part.strip())


def _option_pattern_state(patterns: Mapping[str, re.Pattern[str]],
                          target: str, text: str) -> str:
    """按出现顺序判定目标选项：其他选项的否定不否定当前肯定选项。

    返回 ``explicit`` / ``negated`` / ``superseded``（目标未被肯定且出现
    了其他肯定选项）/ ``unsupported``。
    """
    if not patterns:
        return "unsupported"
    mentions: list[tuple[int, int, str, bool, str]] = []
    for option, pattern in patterns.items():
        for match in pattern.finditer(text):
            mentions.append((match.end(), match.start(), option,
                             _is_negated(text, match.start(), match.end()),
                             text[match.start():match.end()]))
    if not mentions:
        return "unsupported"
    mentions.sort(key=lambda item: (item[0], item[1]))
    target_positive = [item for item in mentions
                       if item[2] == target and not item[3]]
    target_negative = [item for item in mentions
                       if item[2] == target and item[3]]
    if target_positive:
        last_positive = target_positive[-1]
        # 同一选项的明确否定（同词面）晚于肯定时撤销；否定另一同义说法
        # （如“坐高铁，不坐飞机”）不撤销已给出的交通方式。
        if any(item[0] > last_positive[0]
               and item[4] == last_positive[4] for item in target_negative):
            return "negated"
        if any(item[2] != target and not item[3]
               and item[0] > last_positive[0] for item in mentions):
            return "superseded"
        return "explicit"
    if target_negative:
        return "negated"
    if any(not item[3] for item in mentions):
        return "superseded"
    return "unsupported"


def companion_group_supported(value: str, user_text: Any) -> bool:
    return field_evidence_state("companion_group", str(value or ""), user_text) == "explicit"


def _companion_count_state(value: Any, source: Any) -> str:
    """同行人数证据：按记录作用域与时间顺序解析，最后一次表达生效。

    - 明确绑定 companion_count 的 Ask 答案 / 询问人数的题干上下文：答案
      整句裸数字可作人数（不问人数的题目的裸数字/单位文本不参与）；
    - 普通用户消息：只认带人数单位的表达（「2人」「两位」）；
    - 不同问题的题干和答案不跨作用域，后续否定/改口按顺序覆盖旧值。
    """
    if isinstance(value, bool) or not isinstance(value, int):
        return "unsupported"
    target = int(value)
    records = normalize_user_evidence(source)
    current: int | None = None
    negated_values: set[int] = set()
    for record in records:
        if record.get("kind") == "message":
            text = str(record.get("text") or "")
            bound = False
            directed = False
        else:
            field = str(record.get("field") or "")
            answer = str(record.get("answer") or "")
            if field:
                if field != "companion_count":
                    continue
                text = answer
                bound = True
                directed = True
            else:
                prompt = str(record.get("prompt") or "")
                if prompt:
                    if not _question_matches_field("companion_count", prompt):
                        continue
                    text = answer
                    bound = True
                    directed = False
                else:
                    text = answer
                    bound = False
                    directed = False
        normalized = _normalize_text(text)
        mentions: list[tuple[int, bool]] = []
        if bound and _BARE_QUANTITY.match(normalized):
            number = _parse_count_number(normalized)
            if number is not None and number > 0:
                mentions.append((number, _is_negated(normalized, 0, len(normalized))))
        else:
            for match in _COMPANION_COUNT_PATTERN.finditer(normalized):
                number = _parse_count_number(match.group(1))
                if number is None or number <= 0:
                    continue
                mentions.append((number, _is_negated(normalized, match.start(), match.end())))
        if directed and not mentions:
            # 本题明确作答但答案里没有可识别人数：不再保留更早的明确人数。
            current = None
        for number, negated in mentions:
            if negated:
                if current == number:
                    current = None
                negated_values.add(number)
            else:
                current = number
                negated_values.discard(number)
    if current == target:
        return "explicit"
    if target in negated_values:
        return "negated"
    return "unsupported"


def companion_count_supported(value: int, user_text: Any) -> bool:
    """原话明确给出同行人数（「两个人」「2位」或人数问答对回答）。"""
    return _companion_count_state(value, user_text) == "explicit"


def travel_days_supported(value: int, user_text: Any, *,
                          intent: TimeIntent | None = None) -> bool:
    """原话明确给出单值天数（「两天」「3天」），范围表达不算明确单值。"""
    resolved = intent if intent is not None else parse_evidence_intent(user_text, date.today())
    return bool(resolved and resolved.pins_day_count(int(value)))


def travel_mode_supported(value: str, user_text: Any) -> bool:
    return field_evidence_state("travel_mode", str(value or ""), user_text) == "explicit"


_DATE_CONTEXT = re.compile(r"(日期|时间|出发|哪天|什么时候)")


def plan_date_supported(user_text: Any) -> bool:
    """原话是否明确到某一天（相对日/周X/明确日期/带前缀周末均算）。"""
    intent = parse_evidence_intent(user_text, date.today())
    return bool(intent and intent.start_date and not intent.needs_confirmation)


def parse_evidence_intent(user_text: Any, today: date) -> TimeIntent | None:
    """证据的时间意图（空证据返回 ``None``；题干不参与）。"""
    records = normalize_user_evidence(user_text)
    text = _time_evidence_text(records)
    if not text.strip():
        return None
    return parse_time_intent(text, today)


def parse_evidence_negations(user_text: Any, today: date) -> Mapping[str, Any] | None:
    """证据中被否定的时间目标（空证据返回 ``None``；题干不参与）。"""
    records = normalize_user_evidence(user_text)
    text = _time_evidence_text(records)
    if not text.strip():
        return None
    return negated_time_targets(text, today)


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
    """budget_tier/pace 等枚举字段：只判定提交值自身的标签/受控值/同义表达。

    同字段全部选项按出现顺序比较，最后一次提到的选项生效：用户说「节奏
    劳逸结合」时提交 raw 值 ``relaxed`` 不会被别的标签误判为 explicit；
    「不轻松，要紧凑」对 relaxed 是 negated，对 intensive 是 explicit。
    """
    patterns: dict[str, re.Pattern[str]] = {}
    for option, label in FIELD_CHOICE_OPTIONS.get(field, ()):
        aliases = _ENUM_VALUE_ALIASES.get(field, {}).get(option, ())
        tokens = [token for token in dict.fromkeys((label, option, *aliases)) if token]
        if tokens:
            patterns[option] = re.compile("|".join(
                re.escape(token) for token in sorted(tokens, key=len, reverse=True)))
    return _option_pattern_state(patterns, str(value), text)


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


def _text_field_state(field: str, value: Any, text: str) -> str:
    """单条证据文本上的非时间/非人数字段判定（内部返回含 superseded）。"""
    if field == "companion_group":
        return _option_pattern_state(
            _COMPANION_GROUP_PATTERNS, str(value or ""), text)
    if field == "travel_mode":
        if value == "undecided":
            # 已明确说出具体方式时，“时间未定/都可以”等日期语境不覆盖它。
            if any(_option_pattern_state(_TRAVEL_MODE_PATTERNS, option, text)
                   == "explicit" for option in _TRAVEL_MODE_PATTERNS):
                return "superseded"
            if _DATE_CONTEXT.search(text) and not _TRAVEL_CONTEXT.search(text):
                # “日期都可以/时间随便”不是对出行方式的明确回答。
                return "unsupported"
            return _option_pattern_state(
                _TRAVEL_MODE_OPTION_PATTERNS, "undecided", text)
        return _option_pattern_state(
            _TRAVEL_MODE_PATTERNS, str(value or ""), text)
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


def field_evidence_state(
    field: str,
    value: Any,
    user_text: Any,
    *,
    intent: TimeIntent | None = None,
    negated: Mapping[str, Any] | None = None,
) -> str:
    """单字段证据判定：``"explicit"`` / ``"unsupported"`` / ``"negated"``。

    ``user_text`` 可为原始文本/Ask 渲染文本或结构化证据记录。题干只作
    上下文；绑定到其他字段的 Ask 答案不参与本字段判定；多条证据按时间
    顺序取最后一次有效表达。``intent``/``negated`` 由调用方对同一证据
    解析一次后传入（避免重复扫描）；未传时就地解析。
    """
    records = normalize_user_evidence(user_text)
    if not records:
        return "unsupported"
    if field == "travel_days":
        if isinstance(value, bool) or not isinstance(value, int):
            return "unsupported"
        time_text = _time_evidence_text(records)
        if intent is None:
            intent = parse_time_intent(time_text, date.today())
        if negated is None:
            negated = negated_time_targets(time_text, date.today()) if time_text.strip() else {}
        if intent.pins_day_count(value):
            return "explicit"
        if value in negated.get("day_counts", frozenset()):
            return "negated"
        return "unsupported"
    if field == "companion_count":
        return _companion_count_state(value, records)
    if field == "plan_date":
        if not isinstance(value, str):
            return "unsupported"
        time_text = _time_evidence_text(records)
        if intent is None:
            intent = parse_time_intent(time_text, date.today())
        if negated is None:
            negated = negated_time_targets(time_text, date.today()) if time_text.strip() else {}
        if intent.pins_date(value):
            return "explicit"
        if value in negated.get("dates", frozenset()):
            return "negated"
        return "unsupported"
    last_state = "unsupported"
    saw_relevant = False
    for record in records:
        if record.get("kind") == "message":
            text = str(record.get("text") or "")
            directed = False
        else:
            bound = str(record.get("field") or "")
            if bound and bound != field:
                continue
            prompt = str(record.get("prompt") or "")
            if not bound:
                # 无 field 的 Ask 答案必须由题干主题限定作用域；题干不进入
                # 证据内容，仅判断该回答是否在回答本字段的问题。它可能是
                # 同主题追问（“包含/可以”等），无字段信号时不清理旧明确值。
                if not _question_matches_field(field, prompt):
                    continue
                directed = False
            else:
                directed = True
            text = str(record.get("answer") or "")
        normalized = _normalize_text(text)
        if not normalized:
            continue
        saw_relevant = True
        state = _text_field_state(field, value, normalized)
        if directed:
            # 直接针对本字段的 Ask 答案就是该字段最新决定（不识别即清除旧值）。
            last_state = "unsupported" if state == "superseded" else state
        elif state in ("explicit", "negated"):
            last_state = state
        elif state == "superseded":
            last_state = "unsupported"
    return last_state if saw_relevant else "unsupported"


def unsupported_field_reason(field: str) -> str:
    """降级原因文案（回执/错误细节用；未知字段给通用文案）。"""
    return _UNSUPPORTED_REASONS.get(
        field,
        "用户原话没有明确该条件；不要把模型推断写成用户明确条件，"
        "改为 inferred 建议或用 ask_user 确认")
