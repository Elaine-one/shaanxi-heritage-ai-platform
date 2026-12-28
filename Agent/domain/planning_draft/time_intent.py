# -*- coding: utf-8 -*-
"""自然语言时间意图解析（确定性；无网络、无模型调用）。

规划对话里用户的时间表达高度口语化：「找个周末」「明天出发」「玩3到5天」。
本模块是**唯一**的时间意图解析入口：小规模类型化语法 + 日历算术，输出
冻结的 :class:`TimeIntent`，供服务端判定字段来源（user_input / inferred）
与生成周末建议，替代"模型推断值冒名 user_input"的旧路径。

设计边界：

- **不猜测**：未知节日、模糊时段（下个月、国庆）一律返回 ``unspecified``；
  泛化表达（「找个周末」「3到5天」）标 ``needs_confirmation=True``，只
  推导可计算的建议（下一个完整周末），不替用户拍板；
- **否定感知**：被否定的表达（「不要周末」）不进入肯定意图，但经
  :func:`negated_time_targets` 暴露给调用方，用于清除既有推断；
- **周参照约定**：「这周X / 下周X / 周末」一律以**当前自然周的周一**为
  参照（``today - weekday``）——周六/周日说「下周一」「下周末」落在紧接
  的下一个工作周/周末，不再因"周末进行中"额外顺延一周；无前缀的
  「周末 / 周X」指**即将到来**的那一个（本周六未过 = 当前周末，已过 =
  下一组），避免周六说「周末」跳到下周末；
- 解析结果是**建议与证据**，不是用户确认：``needs_confirmation=True``
  的意图写入草稿时必须带 ``inferred`` 来源（见 ``planning`` 模块的
  ``FIELD_SOURCE_BASES``），不得写成 ``user_input``。

依赖方向：本模块不 import 仓库其他模块（仅标准库），供
``explicit_input`` / ``agent_tools`` 单向引用。
"""

from __future__ import annotations

import re
from datetime import date, timedelta
from enum import Enum
from typing import Any, Mapping

__all__ = [
    "TimeIntentKind",
    "TimeIntent",
    "parse_time_intent",
    "negated_time_targets",
    "match_state",
]


class TimeIntentKind(str, Enum):
    """时间意图类型（``unspecified`` 表示未解析到可用时间信号）。"""

    ABSOLUTE = "absolute"          # 明确日历日期（含日期范围）
    RELATIVE_DAY = "relative_day"  # 今天/明天/后天/大后天
    WEEKDAY = "weekday"            # 周X/星期X/礼拜X（含 这/本/下 前缀）
    WEEKEND = "weekend"            # 周末（含 这/本/下 前缀与泛化“找个周末”）
    RANGE = "range"                # 天数范围（“3到5天”），无具体日期
    UNSPECIFIED = "unspecified"


#: 摘要/调试用精度词表：date=锁定单日；span=日期区间；count=仅明确天数；
#: range=天数范围；none=无信号。
_PRECISIONS = frozenset({"date", "span", "count", "range", "none"})


class TimeIntent:
    """时间意图解析结果（冻结值对象）。

    - ``start_date``/``end_date``：ISO 日期（仅当解析到日期/区间）；
    - ``day_count``：单值天数（明确「N天」或周末默认 2 天）；
      ``day_count_explicit`` 表示天数来自用户原话的明确单值表达
      （「两天」「3天」），而不是 weekend/区间派生；
    - ``day_min``/``day_max``：天数范围（「3到5天」）；
    - ``precision``：见 :data:`_PRECISIONS`；
    - ``needs_confirmation``：模糊表达（泛化周末/天数范围）需向用户确认；
    - ``basis``：意图依据（``weekend_range``/``relative_day``/``weekday``/
      ``explicit_date``/``day_range``/``day_count``/``none``）；写入草稿
      ``inferred`` 条目时按 ``planning.FIELD_SOURCE_BASES`` 映射。
    """

    __slots__ = ("kind", "start_date", "end_date", "day_count",
                 "day_count_explicit", "day_min", "day_max", "precision",
                 "needs_confirmation", "basis")

    def __init__(self, *, kind: TimeIntentKind, start_date: str | None = None,
                 end_date: str | None = None, day_count: int | None = None,
                 day_count_explicit: bool = False, day_min: int | None = None,
                 day_max: int | None = None, precision: str = "none",
                 needs_confirmation: bool = False, basis: str = "none") -> None:
        if not isinstance(kind, TimeIntentKind):
            raise ValueError("TimeIntent.kind 必须是 TimeIntentKind")
        if precision not in _PRECISIONS:
            raise ValueError(f"TimeIntent.precision 不合法: {precision}")
        object.__setattr__(self, "kind", kind)
        object.__setattr__(self, "start_date", start_date)
        object.__setattr__(self, "end_date", end_date)
        object.__setattr__(self, "day_count", day_count)
        object.__setattr__(self, "day_count_explicit", bool(day_count_explicit))
        object.__setattr__(self, "day_min", day_min)
        object.__setattr__(self, "day_max", day_max)
        object.__setattr__(self, "precision", precision)
        object.__setattr__(self, "needs_confirmation", bool(needs_confirmation))
        object.__setattr__(self, "basis", basis)

    def __setattr__(self, name: str, value: Any) -> None:  # noqa: D105
        raise AttributeError("TimeIntent 是不可变值对象")

    def __delattr__(self, name: str) -> None:  # noqa: D105
        raise AttributeError("TimeIntent 是不可变值对象")

    def pins_date(self, value: str) -> bool:
        """``value`` 是否被**明确**锚定为出行日期（可作 user_input 证据）。

        泛化周末（``needs_confirmation=True``）只是建议，不锚定任何日期。
        """
        return bool(
            self.start_date
            and self.start_date == value
            and not self.needs_confirmation
            and self.kind in {
                TimeIntentKind.ABSOLUTE, TimeIntentKind.RELATIVE_DAY,
                TimeIntentKind.WEEKDAY, TimeIntentKind.WEEKEND,
            }
        )

    def pins_day_count(self, value: int) -> bool:
        """``value`` 是否为用户原话明确给出的单值天数（可作 user_input 证据）。

        天数的明确性与日期无关：「找个周末玩两天」日期待确认，但「两天」
        是用户明确天数，可作 ``travel_days`` 的 user_input 证据。
        """
        return bool(self.day_count == value and self.day_count_explicit)

    def covers_day_count(self, value: int) -> bool:
        """``value`` 是否落在解析出的天数范围内（「3到5天」中的 4）。"""
        return bool(
            self.day_min is not None and self.day_max is not None
            and self.day_min <= value <= self.day_max
        )

    def __eq__(self, other: Any) -> bool:
        return isinstance(other, TimeIntent) and all(
            getattr(self, slot) == getattr(other, slot)
            for slot in self.__slots__
        )

    def __hash__(self) -> int:
        return hash(tuple(getattr(self, slot) for slot in self.__slots__))

    def __repr__(self) -> str:
        return (f"TimeIntent(kind={self.kind.value!r}, "
                f"start={self.start_date!r}, end={self.end_date!r}, "
                f"day_count={self.day_count!r}, "
                f"confirm={self.needs_confirmation!r}, basis={self.basis!r})")


# ── 文本归一与否定判定 ───────────────────────────────────────────────────

def _normalize_text(text: str) -> str:
    return re.sub(r"\s+", "", str(text or ""))


#: 表达前/后紧跟否定词视为否定语境：前缀（「不要周末」「别定26号」）
#: 与后缀（「周末不行」「周末先不安排」）都覆盖，避免只识别前置否定。
_NEGATION_TAIL = re.compile(r"(?:不要|不想|不用|别|非|不是|没有|不)[^。；，,]{0,2}$")
_NEGATION_SUFFIX = re.compile(
    r"^\s*(?:不行|不可以|不太行|不方便|不合适|没空|去不了|不去了|算了|取消|"
    r"不要(?:了|$|[，,。；;！!？?])|不用(?:了|$|[，,。；;！!？?])|"
    r"不想去|不去(?:了|$|[，,。；;！!？?])|"
    r"不安排|先不安排|不选|别安排|安排不了)"
)


def _is_negated(text: str, start: int, end: int | None = None) -> bool:
    prefix = text[max(0, start - 5):start]
    if _NEGATION_TAIL.search(prefix):
        return True
    if end is not None:
        suffix = text[end:end + 8]
        if _NEGATION_SUFFIX.search(suffix):
            return True
    return False


def _spans_overlap(match: re.Match[str],
                   spans: list[tuple[int, int]]) -> bool:
    """候选匹配区间是否与任一遮蔽区间重叠。

    用交集而非包含：弱模式（如「12-10出发」）的匹配末端带触发词，日期
    部分落在无效完整日期区间内即视为同一表达的子串。
    """
    return any(match.start() < end and start < match.end()
               for start, end in spans)


def match_state(pattern: re.Pattern[str], text: str) -> str:
    """模式在文本中的肯定/否定状态：``positive`` / ``negated`` / ``none``。

    所有命中都被否定前缀/后缀覆盖 → ``negated``；存在任一未否定命中 →
    ``positive``（「不要周末，就下周末吧」对周末模式是 positive）。
    """
    matched_negated = False
    for match in pattern.finditer(text):
        if _is_negated(text, match.start(), match.end()):
            matched_negated = True
            continue
        return "positive"
    return "negated" if matched_negated else "none"


# ── 词法 ─────────────────────────────────────────────────────────────────

_CN_DIGITS: Mapping[str, int] = {
    "一": 1, "两": 2, "二": 2, "三": 3, "四": 4, "五": 5,
    "六": 6, "七": 7, "八": 8, "九": 9, "十": 10,
}
_NUM = r"(?:\d{1,2}|[一二两三四五六七八九十]{1,3})"

_RELATIVE_DAYS: Mapping[str, int] = {
    "今天": 0, "今日": 0, "明天": 1, "明日": 1, "后天": 2, "大后天": 3,
}
#: 长词优先，避免「大后天」同时命中「后天」。
_RELATIVE_PATTERN = re.compile("|".join(
    sorted(_RELATIVE_DAYS, key=len, reverse=True)))
_WEEKDAY_CHARS: Mapping[str, int] = {
    "一": 0, "二": 1, "三": 2, "四": 3, "五": 4, "六": 5, "日": 6, "天": 6,
}

_ISO_DATE = re.compile(r"(?<!\d)(\d{4})[-/.](\d{1,2})[-/.](\d{1,2})(?!\d)")
_CN_DATE = re.compile(r"(?:(\d{4})\s*年)?\s*(\d{1,2})\s*月\s*(\d{1,2})\s*[日号]")
#: 斜线/横线日期必须带「日号/出发/去/到」语境（预算「1000-2000」、
#: 天数「2-3天」都不是日期）。
_SLASH_DATE = re.compile(r"(?<!\d)(\d{1,2})[/－-](\d{1,2})(?!\d)\s*(?:[日号]|出发|去|到)")
_BARE_DAY = re.compile(
    r"(?<!第)(?<!\d)(\d{1,2})\s*[日号](?!\d)(?!\s*之?内)"
    r"(?!\s*(?:线|航站楼|门|楼|厅|馆|口|车厢|窗口|站台|检票口|登机口|桌|房间|车|路|"
    r"游|行程|团|票|线路))")
_WEEKDAY = re.compile(r"(这|本|下)?(?:周|星期|礼拜)([一二三四五六日天])")
_WEEKEND = re.compile(r"(这|本|下)?(?:周|星期|礼拜)末")
_DATE_CONNECTOR = re.compile(r"(?:到|至|~|～|—|–)")
#: 改口/更正标记：只用于在多个时间表达中优先取标记后的最新值。
#: 「改到/改成/改为/换成/换到/调整到/调整为/推迟到/提前到」或单字「改」；
#: 只有标记后确实解析到日期/天数才生效，否则回退全文（不丢原信息）。
_CORRECTION_MARKER = re.compile(
    r"(?:改到|改成|改为|换成|换到|调整到|调整为|推迟到|提前到|改)")

_DAY_RANGE = re.compile(
    rf"(?<!第)({_NUM})\s*(?:到|至|~|～|—|–|－|-)\s*({_NUM})\s*天(?!之?内)")
#: 「两三天」「三五天」：相邻数位 + 天（模糊小范围，仍需确认）。
_ADJACENT_NUM_RANGE = re.compile(r"(?<!第)([一二两三四五六七八九])([一二两三四五六七八九])\s*天(?!之?内)")
_DAY_COUNT = re.compile(rf"(?<!第)({_NUM})\s*天(?!之?内)")

# ── 批量 Ask 问答对（渲染契约见 runtime.interaction_batch） ──────────────
# 多题答案渲染为「1. 这次想玩几天？\n回答：9」的问答对。答行的裸数字
# 只有**紧邻**天数问题时才表达天数（用户对「玩几天」的直接回答）；
# 不做全局裸数字解读——「预算多少？回答：9」「几个人？回答：3」都
# 不是天数。渲染侧保留「题干 + 回答：数字」问答对，此处按相邻题干
# 识别天数问题的回答（同一格式，不改写用户答案）。
_ANSWER_LINE = re.compile(r"^回答[:：]\s*(\d{1,2}|[一二两三四五六七八九十]{1,3})$")
_DAY_QUESTION_PROMPT = re.compile(r"(?<!第)(?:几|多少)\s*天")


def _paired_day_answer(line: str, previous: str) -> int | None:
    """紧邻天数题干上下文的一条「回答：N」裸数字答案（N >= 1）。"""
    match = _ANSWER_LINE.match(str(line or "").strip())
    if match is None or not _DAY_QUESTION_PROMPT.search(str(previous or "")):
        return None
    value = _to_int(match.group(1))
    return value if value is not None and value >= 1 else None


def _cn_to_int(raw: str) -> int | None:
    """解析单个中文数词（一..九十九；支持「两」「十一」「二十」「二十三」）。"""
    raw = raw.strip()
    if not raw or any(ch not in _CN_DIGITS for ch in raw):
        return None
    if len(raw) == 1:
        return _CN_DIGITS[raw]
    if "十" not in raw:
        return None
    if raw.count("十") > 1:
        return None
    tens_part, ones_part = raw.split("十", 1)
    if tens_part and (len(tens_part) != 1 or tens_part == "十"):
        return None
    if ones_part and len(ones_part) != 1:
        return None
    tens = _CN_DIGITS.get(tens_part, 1) if tens_part else 1
    ones = _CN_DIGITS.get(ones_part, 0) if ones_part else 0
    return tens * 10 + ones


def _to_int(raw: str) -> int | None:
    raw = raw.strip()
    if raw.isdecimal():
        return int(raw)
    return _cn_to_int(raw)


def _count_qualified(text: str, start: int, end: int) -> bool:
    """「最多3天」「3天左右」等限定/模糊表达不能当明确单值天数。"""
    prefix = text[max(0, start - 6):start]
    if re.search(r"(?:最多|至少|最少|至多|大约|大概|差不多|不超过|不少于|"
                 r"大于|小于|将近|约|近)\s*$", prefix):
        return True
    suffix = text[end:end + 4]
    return bool(re.match(r"(?:左右|上下|多|余|以内|之内|以上|以下|开外)", suffix))


# ── 日历算术 ─────────────────────────────────────────────────────────────

def _reference_monday(today: date) -> date:
    """「这周」参照周的周一：**当前自然周**的周一（周末不额外顺延）。"""
    return today - timedelta(days=today.weekday())


def _resolve_weekday(today: date, prefix: str | None, target: int) -> date:
    if prefix in ("这", "本"):
        return _reference_monday(today) + timedelta(days=target)
    if prefix == "下":
        return _reference_monday(today) + timedelta(days=7 + target)
    days_ahead = (target - today.weekday()) % 7
    return today + timedelta(days=days_ahead)


def _resolve_weekend(today: date, prefix: str | None) -> tuple[date, date]:
    """周六/周日对：这/本=本周六（周日当天只剩当天）；下=下周六；无前缀=
    即将到来的周末（本周六未过即当前周末，已过则下一组）。"""
    saturday = _reference_monday(today) + timedelta(days=5)
    if prefix == "下":
        saturday = saturday + timedelta(days=7)
    elif prefix is None and saturday < today:
        saturday = saturday + timedelta(days=7)
    elif prefix in ("这", "本") and saturday < today:
        # 周日说「这周末」：周六已经过去，不能把出发日落到过去；只剩当天。
        return today, today
    return saturday, saturday + timedelta(days=1)


def _resolve_date_parts(year: int | None, month: int, day: int,
                        today: date) -> date | None:
    try:
        resolved = date(year or today.year, month, day)
    except ValueError:
        return None
    if resolved < today:
        if year is not None:
            return None  # 用户明确给出了过去的年份：不是本次出行日期
        try:
            resolved = date(today.year + 1, month, day)
        except ValueError:
            return None
    return resolved


def _resolve_day_of_month(today: date, month: int, day: int) -> date | None:
    """无年份的「N号/N日」：本月过期则顺延到下个月（不是明年同月）。"""
    try:
        resolved = date(today.year, month, day)
    except ValueError:
        return None
    if resolved >= today:
        return resolved
    month = month + 1
    year = today.year
    if month > 12:
        month, year = 1, year + 1
    try:
        return date(year, month, day)
    except ValueError:
        return None


# ── 日期信号扫描 ─────────────────────────────────────────────────────────

def _resolve_match(kind: str, match: re.Match[str],
                   today: date) -> tuple[date, date | None] | None:
    if kind == "iso":
        resolved = _resolve_date_parts(
            int(match.group(1)), int(match.group(2)), int(match.group(3)), today)
        return (resolved, None) if resolved else None
    if kind == "cn":
        year = int(match.group(1)) if match.group(1) else None
        resolved = _resolve_date_parts(
            year, int(match.group(2)), int(match.group(3)), today)
        return (resolved, None) if resolved else None
    if kind == "slash":
        resolved = _resolve_day_of_month(today, int(match.group(1)),
                                         int(match.group(2)))
        return (resolved, None) if resolved else None
    if kind == "bare_day":
        resolved = _resolve_day_of_month(today, today.month, int(match.group(1)))
        return (resolved, None) if resolved else None
    if kind == "weekday":
        target = _WEEKDAY_CHARS.get(match.group(2))
        if target is None:
            return None
        return _resolve_weekday(today, match.group(1), target), None
    if kind == "weekend":
        return _resolve_weekend(today, match.group(1))
    return None


def _pattern_date_signal(kind: str, pattern: re.Pattern[str], text: str,
                        match: re.Match[str], today: date) -> dict[str, Any] | None:
    if _is_negated(text, match.start(), match.end()):
        return None
    resolved = _resolve_match(kind, match, today)
    if resolved is None:
        return None
    start, end = resolved
    same_day = end is not None and start == end
    # 日期区间（「12月25日到27日」）：连接符后**紧接**第二个日期表达；
    # 不能扫描整个后文，否则「12月25日到西安，1月3日回来」会把返程日
    # 误当区间终点。
    tail = text[match.end():match.end() + 8]
    if end is None and tail[:1] and _DATE_CONNECTOR.match(tail[:1]):
        connector = _DATE_CONNECTOR.match(tail[:1])
        rest = text[match.end() + connector.end():].lstrip()
        second = _scan_date_at_start(rest, today)
        if second is not None and second.get("start_date"):
            end = second["start_date"]
            if isinstance(start, date):
                try:
                    end_date = date.fromisoformat(str(end))
                except ValueError:
                    end_date = None
                if second.get("kind") == "slash":
                    # slash 终点带显式月份：无论前置裸日解析把终点放到
                    # 哪个月（早于或晚于起点），都沿起点年按显式月份重
                    # 新解析，早于起点则用下一年——不丢弃显式月份（「1
                    # 月5日到2-10日」= 2月10日，「1月5日到12-25日」=
                    # 12月25日）。
                    match2 = _SLASH_DATE.match(rest)
                    if match2 is not None:
                        try:
                            shifted = date(start.year, int(match2.group(1)),
                                           int(match2.group(2)))
                        except ValueError:
                            shifted = None
                        if shifted is not None and shifted < start:
                            try:
                                shifted = date(start.year + 1,
                                               int(match2.group(1)),
                                               int(match2.group(2)))
                            except ValueError:
                                shifted = None
                        if shifted is not None:
                            end = shifted.isoformat()
                elif (end_date is not None and end_date < start
                        and second.get("kind") == "bare_day"):
                    # 裸日终点无月份：先按**起始月**解释日号（「1月
                    # 5日到27日」= 1月27日；裸日按 today.month 解析，
                    # 跨月视角会把终点错放到别的月份），解释后仍早于
                    # 起点才顺延到起始月的下一个月（「12月30日到2日」
                    # = 1月2日）。
                    try:
                        shifted = date(start.year, start.month,
                                       end_date.day)
                    except ValueError:
                        shifted = None
                    if shifted is not None and shifted < start:
                        month = start.month + 1
                        year = start.year
                        if month > 12:
                            month, year = 1, year + 1
                        try:
                            shifted = date(year, month, end_date.day)
                        except ValueError:
                            shifted = None
                    if shifted is not None:
                        end = shifted.isoformat()
    if end is not None and hasattr(end, "isoformat"):
        end = end.isoformat()
    signal: dict[str, Any] = {
        "kind": kind, "start_date": start.isoformat(),
        "end_date": end,
    }
    if kind == "weekend":
        signal["fuzzy"] = not bool(match.group(1))
        # 周日说「这周末」只剩当天（见 _resolve_weekend），默认天数随区间收窄。
        signal["default_day_count"] = 1 if same_day else 2
    return signal


_RETURN_CONTEXT = re.compile(
    r"(?:回来|返回|回去|回程|返程|回(?![到来去]|民街|坊))")


_CLAUSE_BREAK = re.compile(r"[，,。；;！!？?\n]")


def _is_return_context(text: str, start: int, end: int) -> bool:
    """候选日期所在小句是否明确是返程/回来语境（「27日返回」「回来12月26日」）。

    只在同一小句内判断，避免「12月26日回来，明天出发」里前一句的
    「回来」把后一句的出发日也标成返程。
    """
    prefix = text[max(0, start - 6):start]
    prefix = _CLAUSE_BREAK.split(prefix)[-1]
    suffix = _CLAUSE_BREAK.split(text[end:end + 6])[0]
    return bool(_RETURN_CONTEXT.search(prefix) or _RETURN_CONTEXT.search(suffix))


def _scan_date_at_start(text: str, today: date) -> dict[str, Any] | None:
    """只解析**紧贴文本开头**的日期表达（用于日期区间终点）。"""
    if not text:
        return None
    for kind, pattern in (
        ("iso", _ISO_DATE), ("cn", _CN_DATE), ("slash", _SLASH_DATE),
        ("bare_day", _BARE_DAY), ("weekday", _WEEKDAY), ("weekend", _WEEKEND),
    ):
        match = pattern.match(text)
        if match is not None:
            signal = _pattern_date_signal(kind, pattern, text, match, today)
            if signal is not None:
                return signal
    match = _RELATIVE_PATTERN.match(text)
    if match is not None and not _is_negated(text, match.start(), match.end()):
        offset = _RELATIVE_DAYS.get(match.group(0))
        if offset is not None:
            resolved = today + timedelta(days=offset)
            return {"kind": "relative", "start_date": resolved.isoformat(),
                    "end_date": None, "fuzzy": False}
    return None


def _collect_date_candidates(
        text: str, today: date,
        excluded_dates: frozenset[str] = frozenset(),
        excluded_weekend: bool = False,
) -> list[tuple[int, int, int, dict[str, Any]]]:
    """收集全部未否定日期候选：``(start, priority, end, signal)``。

    完整日期表达（ISO、「N年N月N日」）一律遮蔽匹配区间：与其重叠的弱
    子串候选（「25日」「12-25」）不得单独成候选——无效完整日期（过去
    年份、非法、被否定、被改口排除）若无遮蔽，弱子串会以不同取值顶替
    （「2026年12月25日出发」被解析成下个月的 25 日）；有效完整日期被
    返程语境等过滤后，弱子串同样会逃逸胜出（「回来2027年3月2日」）。
    有效完整日期自身候选保留。弱模式排在 ISO/CN 之后扫描，此时遮蔽
    区间已收集完整。
    """
    candidates: list[tuple[int, int, int, dict[str, Any]]] = []
    shadowed_spans: list[tuple[int, int]] = []
    scanners: tuple[tuple[int, str, re.Pattern[str] | None], ...] = (
        (0, "iso", _ISO_DATE), (1, "cn", _CN_DATE),
        (2, "slash", _SLASH_DATE), (3, "bare_day", _BARE_DAY),
        (4, "relative", None), (5, "weekday", _WEEKDAY),
        (6, "weekend", _WEEKEND),
    )
    for priority, kind, pattern in scanners:
        if kind == "relative":
            for match in _RELATIVE_PATTERN.finditer(text):
                if _is_negated(text, match.start(), match.end()):
                    continue
                if _spans_overlap(match, shadowed_spans):
                    continue
                offset = _RELATIVE_DAYS.get(match.group(0))
                if offset is None:
                    continue
                resolved = today + timedelta(days=offset)
                if resolved.isoformat() in excluded_dates:
                    continue
                candidates.append((match.start(), priority, match.end(), {
                    "kind": "relative", "start_date": resolved.isoformat(),
                    "end_date": None, "fuzzy": False,
                }))
            continue
        for match in pattern.finditer(text):
            signal = _pattern_date_signal(kind, pattern, text, match, today)
            dropped = (signal is None
                       or signal.get("start_date") in excluded_dates)
            if kind in {"iso", "cn"}:
                # 完整日期表达一律遮蔽区间（与 _target_states_single 同一
                # 语义）：有效候选自身照常入列，内部弱子串（「2日」「03-02
                # 出发」）不得单独成候选——尤其完整日期被返程语境过滤后，
                # 内部弱候选会以不同取值逃逸胜出（「回来2027年3月2日」）。
                shadowed_spans.append((match.start(), match.end()))
                if dropped:
                    continue
            elif dropped:
                continue
            if excluded_weekend and signal.get("kind") == "weekend":
                continue
            if priority >= 2 and _spans_overlap(match, shadowed_spans):
                continue
            candidates.append((match.start(), priority, match.end(), signal))
    return candidates


def _scan_dates(text: str, today: date, *,
                prefer_departure: bool = True,
                excluded_dates: frozenset[str] = frozenset(),
                excluded_weekend: bool = False) -> dict[str, Any] | None:
    """扫描日期信号：取**文本中最早**的未否定日期（出发语境优先）。

    旧实现按模式类型优先级扫描，会让「明天出发，12月26日回来」误把返程
    日期当成出发日。现在先收集全部候选，排除明确的返程语境后按出现位置
    取最早；同一位置按类型优先级稳定排序。改口标记后的最新值仍由
    :func:`_parse_parts` 覆盖。
    """
    candidates = _collect_date_candidates(
        text, today, excluded_dates, excluded_weekend=excluded_weekend)
    if not candidates:
        return None
    if prefer_departure:
        non_return = [item for item in candidates
                      if not _is_return_context(text, item[0], item[2])]
        if non_return:
            candidates = non_return
    candidates.sort(key=lambda item: (item[0], item[1]))
    return candidates[0][3]


# ── 天数信号扫描 ─────────────────────────────────────────────────────────

def _scan_counts(
        text: str, *,
        excluded_day_counts: frozenset[int] = frozenset()) -> dict[str, Any] | None:
    """天数信号：范围优先于单值（避免「3到5天」里的「5天」误判单值）。"""
    for match in _DAY_RANGE.finditer(text):
        if _is_negated(text, match.start(), match.end()):
            continue
        low, high = _to_int(match.group(1)), _to_int(match.group(2))
        if low is None or high is None or low > high:
            continue
        if low in excluded_day_counts or high in excluded_day_counts:
            continue
        return {"day_min": low, "day_max": high, "day_count": None,
                "day_count_explicit": False}
    for match in _ADJACENT_NUM_RANGE.finditer(text):
        if _is_negated(text, match.start(), match.end()):
            continue
        low = _CN_DIGITS.get(match.group(1))
        high = _CN_DIGITS.get(match.group(2))
        if low is None or high is None or low > high:
            continue
        if low in excluded_day_counts or high in excluded_day_counts:
            continue
        return {"day_min": low, "day_max": high, "day_count": None,
                "day_count_explicit": False}
    latest = None
    for match in _DAY_COUNT.finditer(text):
        if _is_negated(text, match.start(), match.end()):
            continue
        if _count_qualified(text, match.start(), match.end()):
            continue
        value = _to_int(match.group(1))
        if value is None or value < 1 or value in excluded_day_counts:
            continue
        latest = {"day_min": None, "day_max": None, "day_count": value,
                  "day_count_explicit": True}
    return latest


# ── 组装 ─────────────────────────────────────────────────────────────────

_BASIS_BY_KIND: Mapping[str, str] = {
    "iso": "explicit_date", "cn": "explicit_date", "slash": "explicit_date",
    "bare_day": "explicit_date", "relative": "relative_day",
    "weekday": "weekday", "weekend": "weekend_range",
}


def _parse_parts(
        text: str, today: date, *,
        excluded_dates: frozenset[str] = frozenset(),
        excluded_day_counts: frozenset[int] = frozenset(),
        excluded_weekend: bool = False,
) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    """单段文本的日期/天数信号；有改口标记时优先取标记后的最新值。"""
    normalized = _normalize_text(text)
    date_signal = _scan_dates(
        normalized, today, excluded_dates=excluded_dates,
        excluded_weekend=excluded_weekend)
    count_signal = _scan_counts(normalized, excluded_day_counts=excluded_day_counts)
    markers = list(_CORRECTION_MARKER.finditer(normalized))
    if markers:
        tail = normalized[markers[-1].end():]
        if tail:
            tail_date = _scan_dates(
                tail, today, excluded_dates=excluded_dates,
                excluded_weekend=excluded_weekend)
            tail_count = _scan_counts(tail, excluded_day_counts=excluded_day_counts)
            if tail_date is not None:
                date_signal = tail_date
            if tail_count is not None:
                count_signal = tail_count
    return date_signal, count_signal


def parse_time_intent(text: str, today: date) -> TimeIntent:
    """解析用户原话的时间意图（确定性；无网络、无模型调用）。

    ``today`` 为基准日（服务端传当前日期；测试可冻结）。文本为空或无
    可识别信号时返回 ``unspecified``（``needs_confirmation=False``，
    调用方按无信号处理）。多行文本（如原始请求 + Ask 回答）按行独立解析，
    以最后一次出现的时间信号为准：前一行数字不会与后一行否定/改口粘连，
    不同问题/回答之间互不污染；单段内改口（改到/改成/改…）优先标记后的值。
    """
    raw_text = str(text or "")
    segments = [segment.strip() for segment in raw_text.splitlines() if segment.strip()]
    if not segments:
        segments = [raw_text] if raw_text.strip() else []
    date_signal: dict[str, Any] | None = None
    count_signal: dict[str, Any] | None = None
    negated = negated_time_targets(raw_text, today)
    previous = ""
    for segment in segments:
        segment_date, segment_count = _parse_parts(
            segment, today,
            excluded_dates=negated["dates"],
            excluded_day_counts=negated["day_counts"],
            excluded_weekend=negated["weekend"])
        if segment_count is None:
            # 批量 Ask 问答对：天数问题旁的裸数字回答是本轮明确天数。
            paired = _paired_day_answer(segment, previous)
            if paired is not None and paired not in negated["day_counts"]:
                segment_count = {"day_min": None, "day_max": None,
                                 "day_count": paired, "day_count_explicit": True}
        if segment_date is not None:
            date_signal = segment_date
        if segment_count is not None:
            count_signal = segment_count
        previous = segment
    # 同一目标的最后一次肯定/否定生效；否定覆盖可能来自其它段或同段后文。
    if date_signal is not None:
        if (negated["weekend"] and date_signal.get("kind") == "weekend"):
            date_signal = None
        elif date_signal.get("start_date") in negated["dates"]:
            date_signal = None
    if count_signal is not None:
        day_count_value = count_signal.get("day_count")
        if day_count_value is not None and day_count_value in negated["day_counts"]:
            count_signal = None

    if date_signal is None and count_signal is None:
        return TimeIntent(kind=TimeIntentKind.UNSPECIFIED)

    fuzzy = False
    kind = TimeIntentKind.UNSPECIFIED
    basis = "none"
    start: str | None = None
    end: str | None = None
    if date_signal is not None:
        fuzzy = bool(date_signal.get("fuzzy"))
        raw_kind = str(date_signal["kind"])
        kind = TimeIntentKind.WEEKEND if raw_kind == "weekend" else (
            TimeIntentKind.RELATIVE_DAY if raw_kind == "relative" else (
                TimeIntentKind.WEEKDAY if raw_kind == "weekday"
                else TimeIntentKind.ABSOLUTE))
        basis = _BASIS_BY_KIND[raw_kind]
        start = date_signal["start_date"]
        end = date_signal["end_date"]
        if kind is TimeIntentKind.WEEKEND:
            fuzzy = fuzzy  # 泛化周末（无 这/本/下 前缀）→ 待确认

    day_count: int | None = None
    day_count_explicit = False
    day_min = day_max = None
    range_fuzzy = False
    if count_signal is not None:
        day_min = count_signal["day_min"]
        day_max = count_signal["day_max"]
        day_count = count_signal["day_count"]
        day_count_explicit = bool(count_signal["day_count_explicit"])
        range_fuzzy = day_min is not None

    if date_signal is None:
        # 仅天数信号：明确单值 → count；范围 → range（需确认）。
        if range_fuzzy:
            return TimeIntent(
                kind=TimeIntentKind.RANGE, day_min=day_min, day_max=day_max,
                precision="range", needs_confirmation=True, basis="day_range")
        return TimeIntent(
            kind=TimeIntentKind.UNSPECIFIED, day_count=day_count,
            day_count_explicit=True, precision="count", basis="day_count")

    if kind is TimeIntentKind.WEEKEND and day_count is None:
        day_count = int((date_signal or {}).get("default_day_count", 2))
    if (day_count is not None and day_count > 1 and day_count_explicit
            and start is not None):
        # 用户明确单值天数以原话为准：「找个周末玩三天」= 周六起 3 天，
        # 区间终点按天数扩展（不截断在周日）。
        try:
            end = (date.fromisoformat(start) + timedelta(days=day_count - 1)
                   ).isoformat()
        except ValueError:
            end = None
    precision = "span" if end else "date"
    if kind is TimeIntentKind.WEEKEND:
        precision = "span"
    return TimeIntent(
        kind=kind, start_date=start, end_date=end, day_count=day_count,
        day_count_explicit=day_count_explicit, day_min=day_min, day_max=day_max,
        precision=precision, needs_confirmation=bool(fuzzy or range_fuzzy),
        basis=basis,
    )


# ── 否定目标 ─────────────────────────────────────────────────────────────

_WEEKEND_TOPIC = re.compile(r"(?:周|星期|礼拜)(?:末|[六日天])")


def _target_states_single(normalized: str, today: date) -> dict[str, Any]:
    """单段内每个时间目标的最后极性（True=否定，False=肯定）。

    完整日期表达（ISO/「N年N月N日」）一律遮蔽区间（与
    :func:`_collect_date_candidates` 同一区间语义）：内部弱子串（「5日」）
    按裸日解析可能得到任意日期，若不遮蔽，其极性事件会顶替完整日期
    自身或误清其他日期的否定；完整日期的有效事件（肯定或否定）保留，
    「后续肯定覆盖先前否定」不受影响。
    """
    events: list[tuple[int, int, str, Any, bool]] = []
    shadowed_spans: list[tuple[int, int]] = []
    for kind, pattern in (
        ("iso", _ISO_DATE), ("cn", _CN_DATE), ("slash", _SLASH_DATE),
        ("bare_day", _BARE_DAY), ("weekday", _WEEKDAY),
    ):
        for match in pattern.finditer(normalized):
            negated = _is_negated(normalized, match.start(), match.end())
            resolved = _resolve_match(kind, match, today)
            valid = bool(resolved and resolved[0])
            if kind in {"iso", "cn"}:
                # 完整日期表达一律遮蔽区间（与 _collect_date_candidates
                # 同一区间语义）：内部弱子串不得以任何极性单独成事件——
                # 既防否定完整日期被弱子串的肯定顶替（「不要2027年1月
                # 5日」的「5日」），也防肯定完整日期的内部子串误清其他
                # 日期的否定（「2027年3月2日」的「2日」撞「不要1月2日」）。
                # 有效的完整日期自身事件保留：后续肯定覆盖先前否定。
                shadowed_spans.append((match.start(), match.end()))
                if valid:
                    events.append((match.end(), match.start(), "date",
                                   resolved[0].isoformat(), negated))
                continue
            if valid and not _spans_overlap(match, shadowed_spans):
                events.append((match.end(), match.start(), "date",
                               resolved[0].isoformat(), negated))
    for match in _RELATIVE_PATTERN.finditer(normalized):
        offset = _RELATIVE_DAYS.get(match.group(0))
        if offset is not None and not _spans_overlap(match, shadowed_spans):
            events.append((match.end(), match.start(), "date",
                           (today + timedelta(days=offset)).isoformat(),
                           _is_negated(normalized, match.start(), match.end())))
    for pattern in (_DAY_RANGE, _ADJACENT_NUM_RANGE, _DAY_COUNT):
        for match in pattern.finditer(normalized):
            negated = _is_negated(normalized, match.start(), match.end())
            values = ([_to_int(match.group(1))] if pattern is _DAY_COUNT
                      else [_to_int(match.group(1)), _to_int(match.group(2))])
            for value in values:
                if value is not None:
                    events.append((match.end(), match.start(), "day", value, negated))
    for match in _WEEKEND_TOPIC.finditer(normalized):
        events.append((match.end(), match.start(), "weekend", None,
                       _is_negated(normalized, match.start(), match.end())))
    events.sort(key=lambda item: (item[0], item[1]))
    dates: dict[str, bool] = {}
    day_counts: dict[int, bool] = {}
    weekend: bool | None = None
    for _end, _start, kind, value, negated in events:
        if kind == "date":
            dates[value] = negated
        elif kind == "day":
            day_counts[value] = negated
        else:
            weekend = negated
    return {"dates": dates, "day_counts": day_counts, "weekend": weekend}


def negated_time_targets(text: str, today: date) -> dict[str, Any]:
    """收集当前仍被否定的时间表达（最后一次明确极性生效）。

    返回 ``{"weekend": bool, "dates": frozenset[str], "day_counts":
    frozenset[int]}``，供调用方清除对应 ``inferred`` 草稿条目。多行文本按
    行累计各目标最后极性；否定其它目标不会清除当前目标的肯定，后续肯定
    也能覆盖先前否定；一行否定词不会污染另一行数字。
    """
    raw_text = str(text or "")
    segments = [segment.strip() for segment in raw_text.splitlines() if segment.strip()]
    if not segments:
        segments = [raw_text] if raw_text.strip() else []
    dates: dict[str, bool] = {}
    day_counts: dict[int, bool] = {}
    weekend: bool | None = None
    for segment in segments:
        states = _target_states_single(_normalize_text(segment), today)
        dates.update(states["dates"])
        day_counts.update(states["day_counts"])
        if states["weekend"] is not None:
            weekend = states["weekend"]
    return {
        "weekend": bool(weekend),
        "dates": frozenset(value for value, negated in dates.items() if negated),
        "day_counts": frozenset(value for value, negated in day_counts.items() if negated),
    }
