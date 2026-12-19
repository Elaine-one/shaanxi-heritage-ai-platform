"""用户明确输入与模型推断的确定性边界。

工具参数里的 ``fields`` 只代表“用户明确说过的条件”，不是模型根据常识
补全的画像。对容易被模型顺手推断的字段（同行关系、出发日期、出行方式），
这里按用户原话做最低限度的明确性检查；用户原话没有给出的值不得写成
``source=user_input``，需要时应省略并由默认值/Ask 处理。
"""
from __future__ import annotations

import re
from typing import Mapping

_COMPANION_GROUP_PATTERNS: Mapping[str, re.Pattern[str]] = {
    "solo": re.compile(r"(一个人|独自|单人|自己一个|只有我|就我|单独出行)"),
    "couple": re.compile(
        r"(情侣|夫妻|伴侣|对象|老公|老婆|男朋友|女朋友|男友|女友|两口子|爱人)"),
    "family": re.compile(r"(家庭|家人|父母|爸妈|带孩子|带娃|亲子|老人|长辈|一家)"),
    "friends": re.compile(r"(朋友|同学|闺蜜|兄弟|结伴|好友|同事)"),
    "group": re.compile(r"(团体|团队|跟团|集体|团建|公司|多人团)"),
}

_TRAVEL_MODE_PATTERNS: Mapping[str, re.Pattern[str]] = {
    "self_driving": re.compile(r"(自驾|开车|驾车|自己开|租车)"),
    "public_transport": re.compile(
        r"(公共交通|公交|地铁|高铁|火车|动车|大巴|客车|班车|打车|网约车|飞机|航班|机场)"),
    "charter": re.compile(r"(包车|专车)"),
}
_TRAVEL_UNDECIDED = re.compile(r"(还没想好|没想好|未定|不确定|都可以|随便|都行)")
_TRAVEL_CONTEXT = re.compile(r"(出行方式|交通|怎么走|怎么去|怎么出行|坐车|开车|高铁|公交|自驾)")
_DATE_CONTEXT = re.compile(r"(日期|时间|出发|哪天|什么时候)")
_NEGATION_TAIL = re.compile(r"(?:不要|不想|不用|别|非|不是|没有|不)[^。；，,]{0,2}$")

#: 明确到具体一天的日期表达；只有月份/模糊时段（下个月、国庆、周末等）
#: 仍需模型追问或保留默认日期（界面会标明建议性质）。
_EXPLICIT_DATE_PATTERN = re.compile(
    r"(?:(?<!\d)\d{4}\s*[-/.年]\s*\d{1,2}\s*[-/.月]\s*\d{1,2}\s*[日号]?"
    r"|(?<!\d)\d{1,2}\s*月\s*\d{1,2}\s*[日号]"
    r"|(?<!\d)\d{1,2}\s*[/-]\s*\d{1,2}(?!\d)\s*(?:[日号]|出发|去|到)"
    r"|(?<!\d)\d{1,2}\s*[日号](?!\d)\s*(?:出发|去|到|开始)?"
    r"|今天|明天|后天|大后天"
    r"|(?:这|本|下)?(?:周|星期|礼拜)[一二三四五六日天])"
)

_FIELD_LABELS = {
    "companion_group": "同行关系",
    "plan_date": "出发日期",
    "travel_mode": "出行方式",
}


def _normalize_text(text: str) -> str:
    return re.sub(r"\s+", "", str(text or ""))


def _match_state(pattern: re.Pattern[str], text: str) -> str:
    matched_negated = False
    for match in pattern.finditer(text):
        prefix = text[max(0, match.start() - 5):match.start()]
        if _NEGATION_TAIL.search(prefix):
            matched_negated = True
            continue
        return "positive"
    return "negated" if matched_negated else "none"


def companion_group_supported(value: str, user_text: str) -> bool:
    pattern = _COMPANION_GROUP_PATTERNS.get(str(value or ""))
    return bool(pattern and _match_state(pattern, _normalize_text(user_text)) == "positive")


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


def plan_date_supported(user_text: str) -> bool:
    return bool(_EXPLICIT_DATE_PATTERN.search(_normalize_text(user_text)))


def unsupported_explicit_updates(fields: Mapping[str, object],
                                 user_text: str) -> list[dict]:
    """返回用户原话未明确支持、却准备写成 user_input 的字段。"""
    issues: list[dict] = []
    for field, value in (fields or {}).items():
        negated = False
        if field == "companion_group":
            state = _match_state(
                _COMPANION_GROUP_PATTERNS.get(str(value), re.compile(r"(?!x)x")),
                _normalize_text(user_text))
            supported = state == "positive"
            negated = state == "negated"
            reason = (
                "用户原话没有明确同行关系（如情侣/夫妻、朋友、家人、独自等）；"
                "只知道人数时只写 companion_count，不要把人数或模型推断写成"
                "同行关系")
        elif field == "plan_date":
            supported = plan_date_supported(user_text)
            reason = (
                "用户原话没有给出具体到某一天的日期；不要把推断日期写成"
                "user_input，保留默认日期（来源 default，界面会标明建议性质）"
                "或先用 ask_user 确认")
        elif field == "travel_mode":
            state = _match_state(
                _TRAVEL_MODE_PATTERNS.get(str(value), re.compile(r"(?!x)x")),
                _normalize_text(user_text)) if value != "undecided" else "none"
            supported = travel_mode_supported(str(value), user_text)
            negated = state == "negated"
            reason = (
                "用户原话没有明确出行方式；不要用模型假设写入 user_input，"
                "保留待确认或用 ask_user 询问")
        else:
            continue
        if not supported:
            issues.append({
                "field": field,
                "label": _FIELD_LABELS.get(field, field),
                "value": value,
                "reason": reason,
                "negated": negated,
            })
    return issues
