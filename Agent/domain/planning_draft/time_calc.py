# -*- coding: utf-8 -*-
"""时间命题确定性日历求值（纯函数、无 I/O）。

职责：

- 对 ``(kind, quote, today, anchor)`` 做封闭表达式解析与日历算术，返回
  冻结的 :class:`ComputeResult`；同类「按 kind 分支」全部集中在
  :func:`compute`，不散落到其他模块；
- ``today`` 一律由调用方传入（生产用 ``core.contracts.clock.beijing_today``），
  本模块**禁用** ``date.today()``、不做任何 I/O 与模型调用；
- **不做**否定判定、极性分类、角色/句法推断、改口/返程语义——这些语义
  判断归模型；quote 之外的语言学判断一律不允许。

求值规则：

1. ``month_day`` 未指定年份且今年已过时，尝试次年并要求确认。
   今年不合法的日期（如平年的 2 月 29 日）同样只尝试次年；
2. ``bare_day`` 按区间起点、草稿出发日期、今天的顺序确定参照年月。
   草稿年月已过时取同月的下一次出现。跨参照月顺延须确认，区间
   终点随起点解释。裸数字及尾随语气助词（「25吧」）须匹配整段引用；
3. 显式过去年份 → 失败（不是本次出行日期）；``date_range`` 终点统一以
   起点为参照（同月更小日 = 倒序拒绝；异月早于起点顺延一年；裸日终点
   早于起点顺延一个月），``end < start`` 拒绝；quote 出现并列多个区间
   表达时返回 ``ambiguous_quote``；区间落字段口径：
   ``plan_date=start``，``travel_days`` 不在服务端隐式推导（模型用独立
   命题或 assumptions 表达）；
4. ``weekday``/``weekend`` 周参照：以**当前自然周的周一**为参照；
   无前缀 = 即将到来那一个（含今天）；「下」= 下一自然周；「下下」
   = 当前自然周周一 +14 天；无前缀周末 ``needs_confirmation=True``
   （泛化建议不得冒名明确值）；周日说「这周末」只剩当天；
5. ``month_name``/``month_relative``/``month_end``/``month_span``/
   ``day_range``/``relative_week`` 属模糊/区间形态，恒
   ``needs_confirmation=True``，只作候选确认、不得直接写死；
   ``month_relative`` 给该月首日候选，拒绝已过去的月份。
   ``relative_offset`` 的基准缺失时交由模型请求确认；
6. ``holiday``（别名 ``holiday_name``）只查静态表，指定年份时严格按该年
   查找，未指定年份时取最近的未来节日。「跨年」需要确认；
7. ``day_count``：中文数字/阿拉伯数字/「一周」=7 天/「N晚」=N+1 天；
   Ask 天数题的**裸数字/裸中文数词**回答（「9」「九」）按单值天数接受
   （quote 须逐字引用用户原话）；「一天半」类半日粒度与限定表达
   （最多/至少/左右/以上…）一律 ``needs_confirmation=True``，不得写死
   单值天数（限定前缀/后缀闭合词表见
   ``_COUNT_QUALIFIER_PREFIX``/``_COUNT_QUALIFIER_SUFFIX``，含「不超过」等）。

**有意的词表裁剪**：过去相对日（昨天/前天/大前天）不进
:data:`RELATIVE_DAYS`——按 ``relative_day`` 提交会解析失败并被验证流水
按 ``invalid_expression`` 拒绝（fail-closed），避免把过去日写入
``plan_date``。

依赖方向：本模块只依赖标准库；由 ``propositions``（验证流水）单向引用，
承担写入面的时间表达式校验。
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date, timedelta
from typing import Any, Mapping

__all__ = [
    "TIME_KINDS",
    "KIND_ALIASES",
    "CN_DIGITS",
    "RELATIVE_DAYS",
    "WEEKDAY_CHARS",
    "HOLIDAY_DATES",
    "ComputeResult",
    "compute",
    "computed_value",
    "value_agrees",
]


# ── 受控词表 ─────────────────────────────────────────────────────────────

#: 走日历算术的 kind 封闭词表（时间字段 plan_date/travel_days 命题必填且
#: 必须取值于此）；``holiday_name`` 为 ``holiday`` 的别名拼写。
TIME_KINDS: tuple[str, ...] = (
    "iso_date", "ymd", "month_day", "bare_day", "date_range",
    "relative_day", "relative_offset", "relative_week", "weekday",
    "weekend", "month_name", "month_relative", "month_end", "day_count",
    "day_range", "month_span", "holiday", "holiday_name",
)

#: 文档拼写别名 → 求值规范名（仅别名归一，不做开放映射）。
KIND_ALIASES: Mapping[str, str] = {"holiday_name": "holiday"}

#: 中文数词 → int（一..九；「两」并入；「十/十一/二十一」由
#: :func:`_cn_to_int` 组合解析）。
CN_DIGITS: Mapping[str, int] = {
    "一": 1, "两": 2, "二": 2, "三": 3, "四": 4, "五": 5,
    "六": 6, "七": 7, "八": 8, "九": 9,
}

#: 相对日命名偏移（以服务端 today 为基准）。
#: 有意不含过去形式（昨天/前天/大前天）：见模块 docstring 词表裁剪说明。
RELATIVE_DAYS: Mapping[str, int] = {
    "今天": 0, "今日": 0, "今儿": 0,
    "明天": 1, "明儿": 1, "明日": 1,
    "后天": 2, "大后天": 3, "大大后天": 4,
}

#: 「周X/星期X/礼拜X」→ 星期序（周一=0）。
WEEKDAY_CHARS: Mapping[str, int] = {
    "一": 0, "二": 1, "三": 2, "四": 3, "五": 4, "六": 5,
    "日": 6, "天": 6,
}

#: 月份中文名 → 月序。
_MONTH_NAMES: Mapping[str, int] = {
    "一": 1, "二": 2, "三": 3, "四": 4, "五": 5, "六": 6, "七": 7,
    "八": 8, "九": 9, "十": 10, "十一": 11, "十二": 12,
}

#: 静态节日表（仅覆盖冻结锚点年 2026–2028，不做农历推算；
#: 「跨年」= 当年 12-31）。新增节日 = 加表项，不加分支。
HOLIDAY_DATES: Mapping[tuple[int, str], str] = {
    (2026, "元旦"): "2026-01-01", (2027, "元旦"): "2027-01-01",
    (2028, "元旦"): "2028-01-01",
    (2026, "跨年"): "2026-12-31", (2027, "跨年"): "2027-12-31",
    (2026, "国庆"): "2026-10-01", (2027, "国庆"): "2027-10-01",
    (2027, "五一"): "2027-05-01", (2028, "五一"): "2028-05-01",
    (2027, "清明"): "2027-04-05", (2028, "清明"): "2028-04-05",
    (2027, "春节"): "2027-02-06", (2028, "春节"): "2028-01-22",
    (2027, "除夕"): "2027-02-05", (2028, "除夕"): "2028-01-21",
    (2027, "大年三十"): "2027-02-05",
    (2027, "大年初一"): "2027-02-06", (2027, "大年初二"): "2027-02-07",
    (2027, "初一"): "2027-02-06", (2027, "初二"): "2027-02-07",
    (2028, "初一"): "2028-01-22",
    (2027, "正月十五"): "2027-02-20", (2028, "正月十五"): "2028-02-11",
}
_HOLIDAY_NAMES = sorted({name for _, name in HOLIDAY_DATES},
                        key=len, reverse=True)
_RE_HOLIDAY = re.compile(
    r"(?:(?<!\d)(\d{4})年)?(" + "|".join(re.escape(n) for n in _HOLIDAY_NAMES) + ")"
)


# ── 求值结果 ─────────────────────────────────────────────────────────────

@dataclass(frozen=True)
class ComputeResult:
    """单条时间命题求值结果（冻结结构）。

    - ``ok=True``：``value`` 为规范值（日期类 = ISO 字符串；天数 = int；
      天数范围 = ``{"min","max"}``）；区间表达另带 ``end``（ISO）；
      ``needs_confirmation=True`` 表示模糊/区间/顺延形态，调用方不得写死，
      只作候选确认；
    - ``ok=False``：表达式非法/不可解析，``reason`` 为人读原因；
      ``code`` 为机器可读原因码（``ambiguous_quote`` = quote 含多个不同
      候选表达），调用方可据此给出更精确的拒绝 reason。
    """

    ok: bool
    value: Any = None
    end: str | None = None
    needs_confirmation: bool = False
    reason: str | None = None
    code: str | None = None

    @classmethod
    def failed(cls, reason: str) -> "ComputeResult":
        return cls(ok=False, reason=str(reason))

    @classmethod
    def ambiguous(cls) -> "ComputeResult":
        """quote 内含多个不同候选表达：不取首匹配，交模型只引目标片段。"""
        return cls(
            ok=False,
            reason="quote 中包含多个不同的候选表达，无法唯一确定目标值；"
                   "请只引用表达目标值的原话片段",
            code="ambiguous_quote",
        )


# ── 词法模式（封闭表达式；仅作用于 quote 内部，禁止上下文扫描） ──────────

_RE_ISO = re.compile(r"(?<!\d)(\d{4})[-/.](\d{1,2})[-/.](\d{1,2})(?!\d)")
_RE_YMD = re.compile(r"(\d{4})\s*年\s*(\d{1,2})\s*月\s*(\d{1,2})\s*[日号]")
# 排除完整数字日期的月日后缀，避免忽略其中的显式年份。
_RE_MONTH_DAY = re.compile(
    r"(?<!\d)(?<!\d{4}[-/.])(?:(\d{4})年)?(\d{1,2})"
    r"(?:/|[月\-－](?=\d{1,2}[日号]))(\d{1,2})(?!\d)[日号]?"
)
_RE_BARE_DAY = re.compile(r"(?<!\d)(\d{1,2})\s*[日号](?!\d)")
#: 裸数字日 + 尾随语气助词（「25吧」「25号吧」）：闭合小集
#: 助词，仅整段 quote 就是该形态时成立（fullmatch），不引入其它句子成分。
_BARE_DAY_PARTICLES = "吧|呗|啦|呀|啊|嘛|呢|咯|哈|哦"
_RE_BARE_DAY_PHRASE = re.compile(
    rf"(\d{{1,2}}|[一二两三四五六七八九十]{{1,3}})\s*[日号]?\s*"
    rf"(?:{_BARE_DAY_PARTICLES})*$")
_CN_MONTH = "一二三四五六七八九十"
_MONTH_ALT = rf"(?:十[一二]|[{_CN_MONTH}]|1[0-2]|[1-9])"
_RE_MONTH_NAME = re.compile(
    rf"({_MONTH_ALT})\s*月(?!份?\s*\d{{1,2}}\s*[日号]|底|末)")
_RE_MONTH_END = re.compile(
    r"(?:(?:(\d{4})\s*年\s*)?(\d{1,2}|[一二三四五六七八九十]{1,2})\s*月"
    r"|(这|本|上|下下|下)(?:个)?月|(月))(?:月(?:份)?|份)?\s*(?:底|末)")
#: 月份相对词（「下个月/这个月/上个月」）：排除月底/末形态
#: （属 month_end kind），不越界接管。
_RE_MONTH_RELATIVE = re.compile(r"(这|本|上|下)个?月(?!底|末)")
_RE_RELATIVE = re.compile(
    r"(今天|今日|今儿|明天|明儿|明日|后天|大后天|大大后天)")
_RE_WEEKDAY = re.compile(r"(这|本|下下|下)?(?:周|星期|礼拜)([一二三四五六日天])")
_RE_WEEKEND = re.compile(r"(这|本|下下|下)?(?:周|星期|礼拜)末")
_RE_DAY_COUNT = re.compile(
    r"(?<!第)(\d{1,2}|[一二两三四五六七八九十]{1,3})\s*(天|晚|周)(?!之?内)")
_RE_ADJ_RANGE = re.compile(
    r"(?<!第)([一二两三四五六七八九])([一二两三四五六七八九])\s*天(?!之?内)")
_RE_DAY_RANGE = re.compile(
    r"(?<!第)(\d{1,2}|[一二两三四五六七八九十]{1,3})\s*(?:到|至|~|～|—|–|-)"
    r"\s*(\d{1,2}|[一二两三四五六七八九十]{1,3})\s*天(?!之?内)")
_RE_MONTH_SPAN = re.compile(rf"({_MONTH_ALT})\s*月\s*(上|中|下)\s*旬")
_RE_OFFSET = re.compile(
    r"(?<!至)(提前|推后|推迟|延后|往后|往前|减|加|多|少)\s*"
    r"(?:推|延|挪|移|玩|待|住|留)?\s*"
    r"(\d{1,2}|[一二两三四五六七八九十]{1,3})\s*天")
#: 中文约数天数「N来天」（「十来天」）：模糊量，命中即
#: needs_confirmation，不写死精确值（与左右/大约等限定词同语义）。
_RE_COUNT_APPROX = re.compile(
    r"(?<!第)(\d{1,2}|[一二两三四五六七八九十]{1,3})\s*来\s*天(?!之?内)")
#: Ask 裸数字/裸中文数词天数（仅整段就是数值时成立）。
_RE_BARE_COUNT = re.compile(r"(\d{1,2}|[一二两三四五六七八九十]{1,3})")
_DATE_CONNECTOR = re.compile(r"[到至~～—–\-]")
_ISO_SHAPE = re.compile(r"^\d{4}-\d{2}-\d{2}$")

_DATE_PATTERNS: Mapping[str, re.Pattern[str]] = {
    "month_day": _RE_MONTH_DAY,
    "bare_day": _RE_BARE_DAY,
    "iso_date": _RE_ISO,
}


def _date_expressions(normalized: str) -> list[tuple[int, int, str]]:
    """按出现顺序保留完整日期表达，嵌套的裸日不单独计为端点。"""
    spans = sorted(
        (
            (match.start(), match.end(), kind)
            for kind, pattern in _DATE_PATTERNS.items()
            for match in pattern.finditer(normalized)
        ),
        key=lambda span: (span[0], -span[1]),
    )
    kept: list[tuple[int, int, str]] = []
    for span in spans:
        if not kept or span[1] > kept[-1][1]:
            kept.append(span)
    return kept


#: 天数限定词（前缀/后缀闭合小集；命中即 needs_confirmation，
#: 不得写死单值天数）。
_COUNT_QUALIFIER_PREFIX = re.compile(
    r"(?:最多|至少|最少|至多|大约|大概|差不多|不超过|不少于|不到|不足|不满|未满|大于|小于|将近|约|近)\s*$")
_COUNT_QUALIFIER_SUFFIX = re.compile(
    r"^(?:左右|上下|差不多|大概|大约|约|多|余|以内|之内|以上|以下|开外)")


def _cn_to_int(raw: str) -> int | None:
    """中文数词 → int（一..九十九；支持「两」「十」「十一」「二十一」）。"""
    raw = str(raw or "").strip()
    if not raw:
        return None
    if raw.isdecimal():
        return int(raw)
    if any(ch not in CN_DIGITS and ch != "十" for ch in raw):
        return None
    if raw == "十":
        return 10
    if raw.count("十") > 1:
        return None
    if "十" in raw:
        tens_part, ones_part = raw.split("十", 1)
        if tens_part and (len(tens_part) != 1 or tens_part not in CN_DIGITS):
            return None
        if ones_part and (len(ones_part) != 1 or ones_part not in CN_DIGITS):
            return None
        tens = CN_DIGITS.get(tens_part, 1) if tens_part else 1
        ones = CN_DIGITS.get(ones_part, 0) if ones_part else 0
        return tens * 10 + ones
    if len(raw) == 1:
        return CN_DIGITS.get(raw)
    return None


def _is_ascending_adjacent_range(normalized: str) -> bool:
    """「两三天」「三五天」类相邻数词升序范围（低≤高才视为范围表达）。

    「十二天」「二十一天」的相邻数词是数词组合（十+二、二+十一），拼接
    值降序（10>2、10<1 不成立），不按范围解释。
    """
    match = _RE_ADJ_RANGE.search(normalized)
    if match is None:
        return False
    low, high = _to_int(match.group(1)), _to_int(match.group(2))
    return (low is not None and high is not None
            and 1 <= low <= high)


def _to_int(raw: str) -> int | None:
    raw = str(raw or "").strip()
    if raw.isdecimal():
        return int(raw)
    return _cn_to_int(raw)


# ── 日历算术 ─────────────────────────────────────────────────────────────

def _reference_monday(today: date) -> date:
    """「这周」参照 = 当前自然周的周一（周末进行中不额外顺延）。"""
    return today - timedelta(days=today.weekday())


def _resolve_weekday(today: date, prefix: str | None, target: int) -> date:
    if prefix in ("这", "本"):
        return _reference_monday(today) + timedelta(days=target)
    if prefix == "下":
        return _reference_monday(today) + timedelta(days=7 + target)
    if prefix == "下下":
        return _reference_monday(today) + timedelta(days=14 + target)
    days_ahead = (target - today.weekday()) % 7
    return today + timedelta(days=days_ahead)


def _resolve_weekend(today: date, prefix: str | None) -> tuple[date, date]:
    """周六/周日对：周日说「这周末」只剩当天；无前缀 = 即将到来的周末。"""
    saturday = _reference_monday(today) + timedelta(days=5)
    if prefix == "下":
        saturday = saturday + timedelta(days=7)
    elif prefix == "下下":
        saturday = saturday + timedelta(days=14)
    elif prefix is None and saturday < today:
        saturday = saturday + timedelta(days=7)
    elif prefix in ("这", "本") and saturday < today:
        return today, today
    return saturday, saturday + timedelta(days=1)


def _month_days(year: int, month: int) -> int:
    if month == 12:
        nxt = date(year + 1, 1, 1)
    else:
        nxt = date(year, month + 1, 1)
    return (nxt - date(year, month, 1)).days


def _add_month(a_date: date, months: int = 1) -> date:
    month = a_date.month + months
    year = a_date.year
    while month > 12:
        month, year = month - 12, year + 1
    return date(year, month, min(a_date.day, _month_days(year, month)))


def _next_month_anchor(month: int, today: date) -> date:
    """月份名/月份区间参照：下一次出现的该月 1 日。"""
    candidate = date(today.year, month, 1)
    if candidate < today:
        candidate = date(today.year + 1, month, 1)
    return candidate


def _resolve_month_day(month: int, day: int, today: date,
                       year_hint: int | None) -> tuple[date, bool]:
    """缺少年份的月日按当前年解释，过期或当年不合法时尝试次年并要求确认。"""
    year = year_hint or today.year
    try:
        candidate = date(year, month, day)
    except ValueError:
        try:
            candidate = date(year + 1, month, day)
        except ValueError:
            raise ValueError(f"非法日期 {month}月{day}日") from None
        return candidate, True
    if candidate < today:
        candidate = date(candidate.year + 1, candidate.month, candidate.day)
        return candidate, True
    return candidate, False


def _next_month_day(day: int, today: date,
                    ctx: Mapping[str, Any]) -> tuple[date, bool] | None:
    """裸日：参照月解释 → 过期顺延一个月（跨参照月需确认）→ 仍过期需确认。

    参照年月优先级：区间起点（``after``）> 草稿 plan_date > today。
    返回 ``(date, needs_confirmation)`` 或 ``None``（日号在参照
    及顺延月都放不下）。
    """
    month = ctx.get("month") or today.month
    floor = today
    year: int | None = None
    after = ctx.get("after")
    if after:
        try:
            floor = max(today, date.fromisoformat(str(after)))
        except ValueError:
            after = None
        else:
            month = floor.month
            year = floor.year
    if year is None:
        year = ctx.get("year", ctx.get("bare_year"))
        if year is None:
            year = today.year + 1 if month < today.month else today.year
        year = int(year)
    if not 1 <= month <= 12 or day < 1:
        return None
    if day > _month_days(year, month):
        nxt = _add_month(date(year, month, 1), 1)
        if day > _month_days(nxt.year, nxt.month):
            return None
        candidate = date(nxt.year, nxt.month, day)
        if candidate < floor:
            candidate = _add_month(candidate, 1)
        return candidate, candidate < today
    candidate = date(year, month, day)
    if candidate < floor:
        # 本月已过顺延到下月：跨参照月需确认；
        # 区间起点/端点（after 存在）跟随区间语义，不单独标确认。
        candidate = _add_month(candidate, 1)
        return candidate, after is None
    return candidate, candidate < today


def _range_end(normalized: str, from_pos: int, start_value: date) -> date | None:
    """区间终点：起点后接「到/至/-」+ 第二日期表达。

    端点统一以**起点**为参照：带月日终点按起点年
    解释；月与起点相同且日更小 → 倒序（None，不静默跳年）；月不同且早于
    起点 → 顺延一年（合法跨年）。裸日终点按起点月解释，早于起点顺延一个
    月（不跳年，仍早于起点由上层报倒序）。显式年份终点早于起点 → None
    （用户明说了年份，不静默改）。
    """
    tail = normalized[from_pos:from_pos + 12]
    if not tail or not _DATE_CONNECTOR.match(tail[0]):
        return None
    rest = normalized[from_pos + 1:]
    match = _RE_YMD.match(rest)
    if match:
        try:
            value = date(int(match.group(1)), int(match.group(2)),
                         int(match.group(3)))
        except ValueError:
            return None
        return value if value >= start_value else None
    match = _RE_ISO.match(rest)
    if match:
        try:
            value = date(int(match.group(1)), int(match.group(2)),
                         int(match.group(3)))
        except ValueError:
            return None
        return value if value >= start_value else None
    match = _RE_MONTH_DAY.match(rest)
    if match:
        if match.group(1) is not None:
            try:
                value = date(int(match.group(1)), int(match.group(2)),
                             int(match.group(3)))
            except ValueError:
                return None
            return value if value >= start_value else None
        month, day = int(match.group(2)), int(match.group(3))
        try:
            value = date(start_value.year, month, day)
        except ValueError:
            try:
                value = date(start_value.year + 1, month, day)
            except ValueError:
                return None
        if value == start_value:
            return value
        if month == start_value.month and value < start_value:
            return None  # 同月且日更小：倒序区间，不静默跳年
        if value < start_value:
            try:
                value = date(value.year + 1, value.month, value.day)
            except ValueError:
                return None
        return value
    match = _RE_BARE_DAY.match(rest)
    if match:
        day = int(match.group(1))
        try:
            value = date(start_value.year, start_value.month, day)
        except ValueError:
            return None
        if value < start_value:
            value = _add_month(value, 1)
        return value
    return None


def _count_qualified(text: str, start: int, end: int) -> bool:
    """「最多3天」「3天左右」「不超过5天」等限定表达不得写死单值天数。"""
    prefix = text[max(0, start - 6):start]
    if _COUNT_QUALIFIER_PREFIX.search(prefix):
        return True
    return bool(_COUNT_QUALIFIER_SUFFIX.match(text[end:end + 4]))


def _anchor_context(anchor: Mapping[str, Any] | None,
                    today: date) -> dict[str, Any]:
    """anchor 映射 → 内部参照上下文。

    主接口键（验证流水传草稿当前值）：
    - ``plan_date``（ISO str）：派生 bare_day 参照年月（过期年月只保留月份）
      与 relative_offset 的 ``base_date``；
    - ``travel_days``（int）：派生 relative_offset 的 ``base_days``。

    直通键（高级/内部用，显式传入时覆盖派生值）：``month``/``year``/
    ``after``/``base_date``/``base_days``——供显式指定参照上下文的调用方使用。
    """
    source = dict(anchor) if isinstance(anchor, Mapping) else {}
    ctx: dict[str, Any] = {}
    plan_date = source.get("plan_date")
    if isinstance(plan_date, str) and _ISO_SHAPE.match(plan_date.strip()):
        try:
            parsed = date.fromisoformat(plan_date.strip())
        except ValueError:
            parsed = None
        if parsed is not None:
            ctx["month"] = parsed.month
            if (parsed.year, parsed.month) >= (today.year, today.month):
                ctx["bare_year"] = parsed.year
            ctx["base_date"] = plan_date.strip()
    travel_days = source.get("travel_days")
    if isinstance(travel_days, int) and not isinstance(travel_days, bool):
        ctx["base_days"] = travel_days
    for key in ("month", "year", "after", "base_date", "base_days"):
        if source.get(key) is not None:
            ctx[key] = source[key]
    return ctx


# ── 多候选表达检测（单值 kind 不取首匹配） ────────────────────────────────

def _kind_candidates(normalized: str, kind: str) -> set[Any]:
    """quote 中该 kind 可解析出的全部候选值（用于「多个不同表达」检测）。

    只统计**值不同**的候选：同一表达重复出现（「12月25日…12月25日」）
    不算矛盾；解析不出的片段不参与（由主解析分支按词表报错）。
    区间形态（「起点到终点」）是一个表达：候选只统计起点——与
    ``date_range`` 的解析语义一致，不把区间终点当矛盾候选。
    """
    start_pattern = {
        "iso_date": _RE_ISO, "ymd": _RE_YMD,
        "month_day": _RE_MONTH_DAY, "bare_day": _RE_BARE_DAY,
    }.get(kind)
    if start_pattern is not None:
        first = start_pattern.search(normalized)
        if first is None and kind == "ymd":
            first = _RE_ISO.search(normalized)
        if first is not None:
            tail = normalized[first.end():first.end() + 1]
            if tail and _DATE_CONNECTOR.match(tail):
                normalized = normalized[:first.end()]
    candidates: set[Any] = set()
    if kind in ("iso_date", "ymd"):
        patterns = [_RE_YMD, _RE_ISO] if kind == "ymd" else [_RE_ISO]
        for pattern in patterns:
            for match in pattern.finditer(normalized):
                candidates.add(tuple(int(g) for g in match.groups()))
    elif kind == "month_day":
        for match in _RE_MONTH_DAY.finditer(normalized):
            year = int(match.group(1)) if match.group(1) else None
            candidates.add((year, int(match.group(2)), int(match.group(3))))
    elif kind == "bare_day":
        for match in _RE_BARE_DAY.finditer(normalized):
            candidates.add(int(match.group(1)))
    elif kind == "relative_day":
        for match in _RE_RELATIVE.finditer(normalized):
            candidates.add(RELATIVE_DAYS.get(match.group(1)))
    elif kind == "relative_offset":
        for match in _RE_OFFSET.finditer(normalized):
            sign = -1 if match.group(1) in ("提前", "往前", "减", "少") else 1
            amount = _to_int(match.group(2))
            if amount is not None:
                candidates.add((sign, amount))
    elif kind == "weekday":
        for match in _RE_WEEKDAY.finditer(normalized):
            candidates.add((match.group(1), match.group(2)))
    elif kind == "weekend":
        for match in _RE_WEEKEND.finditer(normalized):
            candidates.add(match.group(1))
    elif kind == "month_name":
        for match in _RE_MONTH_NAME.finditer(normalized):
            month = _MONTH_NAMES.get(match.group(1)) or _to_int(match.group(1))
            if month:
                candidates.add(int(month))
    elif kind == "month_relative":
        for match in _RE_MONTH_RELATIVE.finditer(normalized):
            # 「这/本」同指当前月：归一为同一候选，不误报矛盾。
            candidates.add("this" if match.group(1) in ("这", "本")
                           else match.group(1))
    elif kind == "month_end":
        for match in _RE_MONTH_END.finditer(normalized):
            year_text, month_text, relative, bare_month = match.groups()
            month = ((_MONTH_NAMES.get(month_text) or _to_int(month_text))
                     if month_text else None)
            candidates.add((
                int(year_text) if year_text else None,
                month,
                relative or "",
                bool(bare_month),
            ))
    elif kind == "holiday":
        for match in _RE_HOLIDAY.finditer(normalized):
            candidates.add(match.group(0))
    elif kind == "day_count":
        for match in _RE_DAY_COUNT.finditer(normalized):
            value = _to_int(match.group(1))
            if value is None or value < 1:
                continue
            if match.group(2) == "周":
                value = value * 7
            elif match.group(2) == "晚":
                value = value + 1
            candidates.add(value)
        for match in _RE_COUNT_APPROX.finditer(normalized):
            value = _to_int(match.group(1))
            if value is not None and value >= 1:
                candidates.add(value)
    return candidates


# ── 唯一求值器：按 kind 分支集中于此 ─────────────────────────────────────

def compute(prop: Mapping[str, Any], today: date, *,
            anchor: Mapping[str, Any] | None = None,
            field: str | None = None) -> ComputeResult:
    """``(kind, quote, today, anchor, field)`` → :class:`ComputeResult`。

    ``prop`` 至少含 ``kind``（TIME_KINDS 词表，``holiday_name`` 别名归一）
    与 ``quote``（已通过存在性校验的原文子串）；quote 内部先做空白折叠再
    解析封闭表达式。``field`` 是目标字段（``plan_date``/``travel_days``），
    用于相对偏移选择正确的基准，避免两个字段的基准串用。任何失败都以
    ``ok=False, reason=...`` 返回，不抛异常（调用方按拒绝 reason 回执）。

    单值 kind 的 quote 含多个**不同**候选表达时（如「26号不行，25号吧」）
    不取首匹配：返回 ``ambiguous_quote``，提示只引用表达目标值的片段。
    """
    payload = prop if isinstance(prop, Mapping) else {}
    kind = str(payload.get("kind") or "").strip()
    kind = KIND_ALIASES.get(kind, kind)
    if kind not in TIME_KINDS:
        return ComputeResult.failed(f"未知时间类型 kind: {kind or '(缺失)'}")
    text = str(payload.get("quote") or payload.get("text") or "")
    # 规范值总是 ISO，调用方可能据此标注原话。只有整段引文就是一个
    # 完整年月日时才统一到已有求值分支，不能在复合陈述中猜测目标日期。
    if kind == "iso_date" and _RE_YMD.fullmatch(text.strip()):
        kind = "ymd"
    normalized = re.sub(r"\s+", "", text)
    if not normalized:
        return ComputeResult.failed("quote 为空，无法解析时间表达")
    # 括号补注的年份属于紧邻的月日，先还原成同一日期，再走原有歧义与过期检查。
    normalized = re.sub(r"(?<![\d年])(\d{1,2}月\d{1,2}[日号])[（(](\d{4}年)[）)]",
                        r"\2\1", normalized)
    if len(_kind_candidates(normalized, kind)) > 1:
        return ComputeResult.ambiguous()
    ctx = _anchor_context(anchor, today)

    def with_end(value: Any, nc: bool, end: date | None) -> ComputeResult:
        return ComputeResult(
            ok=True, value=value, needs_confirmation=nc,
            end=end.isoformat() if end is not None else None,
        )

    if kind in ("iso_date", "ymd"):
        match = (_RE_ISO.search(normalized) if kind == "iso_date"
                 else _RE_YMD.search(normalized))
        if match is None and kind == "ymd":
            match = _RE_ISO.search(normalized)
        if match is None:
            return ComputeResult.failed("quote 中未找到完整日期")
        year, month, day = (int(match.group(1)), int(match.group(2)),
                            int(match.group(3)))
        if year < today.year:
            return ComputeResult.failed(f"过去年份 {year}")
        try:
            value = date(year, month, day)
        except ValueError:
            return ComputeResult.failed("非法日期")
        if value < today:
            return ComputeResult.failed(f"过去日期 {value.isoformat()}")
        return with_end(value.isoformat(), False,
                        _range_end(normalized, match.end(), value))

    if kind == "month_day":
        match = _RE_MONTH_DAY.search(normalized)
        if match is None:
            return ComputeResult.failed("quote 中未找到「M月D日」或「M/D」")
        if match.group(1) is not None:
            # quote 含显式年份：过去年份/过去日期一律拒绝（不静默改年）。
            year, month, day = (int(match.group(1)), int(match.group(2)),
                                int(match.group(3)))
            if year < today.year:
                return ComputeResult.failed(f"过去年份 {year}")
            try:
                value = date(year, month, day)
            except ValueError:
                return ComputeResult.failed("非法日期")
            if value < today:
                return ComputeResult.failed(f"过去日期 {value.isoformat()}")
            nc = False
        else:
            month, day = int(match.group(2)), int(match.group(3))
            try:
                value, nc = _resolve_month_day(month, day, today,
                                               ctx.get("year"))
            except ValueError as exc:
                return ComputeResult.failed(str(exc))
        return with_end(value.isoformat(), nc,
                        _range_end(normalized, match.end(), value))

    if kind == "bare_day":
        match = _RE_BARE_DAY.search(normalized)
        if match is None:
            # 裸数字 + 尾随语气助词（「25吧」）：仅整段 quote 即
            # 「N(号/日)?(语气词)*」形态时成立，不引入其它句子成分。
            phrase = _RE_BARE_DAY_PHRASE.fullmatch(normalized)
            if phrase is None:
                return ComputeResult.failed("quote 中未找到「N号/N日/N（吧）」")
            day = _to_int(phrase.group(1))
            if day is None:
                return ComputeResult.failed(f"非法日号 {phrase.group(1)}")
            resolved = _next_month_day(day, today, ctx)
            if resolved is None:
                return ComputeResult.failed(f"裸日 {day} 号无法落到有效月份")
            value, nc = resolved
            return ComputeResult(ok=True, value=value.isoformat(),
                                 needs_confirmation=nc)
        resolved = _next_month_day(int(match.group(1)), today, ctx)
        if resolved is None:
            return ComputeResult.failed(
                f"裸日 {match.group(1)} 号无法落到有效月份")
        value, nc = resolved
        return with_end(value.isoformat(), nc,
                        _range_end(normalized, match.end(), value))

    if kind == "date_range":
        expressions = _date_expressions(normalized)
        if len(expressions) > 2:
            return ComputeResult.ambiguous()
        if len(expressions) < 2:
            return ComputeResult.failed("区间需要起点和终点")
        # 按位置取起点，避免混合格式下先把终点当作起点或跳过非法起点。
        first, pos, start_kind = expressions[0]
        base = compute({"kind": start_kind, "quote": normalized[first:pos]},
                       today, anchor=anchor)
        if not base.ok:
            return base
        start = date.fromisoformat(str(base.value))
        end = _range_end(normalized, pos, start)
        if end is None:
            connector = _DATE_CONNECTOR.search(normalized, pos)
            if connector:
                end = _range_end(normalized, connector.start(), start)
        if end is None:
            return ComputeResult.failed("区间终点无法解析")
        if end < start:
            return ComputeResult.failed("倒序区间")
        return ComputeResult(ok=True, value=base.value,
                             end=end.isoformat(),
                             needs_confirmation=base.needs_confirmation)

    if kind == "relative_day":
        match = _RE_RELATIVE.search(normalized)
        if match is None:
            return ComputeResult.failed("quote 中未找到相对日词")
        value = today + timedelta(days=RELATIVE_DAYS[match.group(1)])
        return ComputeResult(ok=True, value=value.isoformat(),
                             needs_confirmation=False)

    if kind == "relative_offset":
        # 「提前一天/推后两天/减两天」：基准 = 草稿当前 plan_date/travel_days。
        match = _RE_OFFSET.search(normalized)
        if match is None:
            return ComputeResult.failed("quote 中未找到偏移表达")
        amount = _to_int(match.group(2))
        if amount is None or amount < 1:
            return ComputeResult.failed(f"非法偏移量 {match.group(2)}")
        sign = -1 if match.group(1) in ("提前", "往前", "减", "少") else 1
        base_date = ctx.get("base_date")
        base_days = ctx.get("base_days")
        if field == "travel_days":
            base_date = None  # 天数增减只以当前天数为基准，不能拿 plan_date 当基准
        elif field == "plan_date":
            base_days = None  # 日期偏移只以当前日期为基准，不能把天数当日期
        if base_date:
            try:
                value = date.fromisoformat(str(base_date)) + timedelta(
                    days=sign * amount)
            except ValueError:
                return ComputeResult.failed("偏移基准日期非法")
            if value < today:
                return ComputeResult.failed("偏移后的日期早于今天，不能作为出行日期")
            return ComputeResult(ok=True, value=value.isoformat(),
                                 needs_confirmation=False)
        if base_days is not None:
            adjusted = int(base_days) + sign * amount
            if adjusted < 1:
                return ComputeResult.failed("偏移后的行程天数小于 1 天")
            return ComputeResult(
                ok=True, value=adjusted, needs_confirmation=False)
        # anchor 缺失（草稿无当前日期/天数）：偏移基准本身待定，不硬拒
        # （避免无效拒绝循环），走候选确认交模型 ask。
        return ComputeResult(
            ok=True, value=None, needs_confirmation=True,
            reason="缺少偏移基准（草稿无当前日期/天数），需先确认基准")

    if kind == "relative_week":
        match = re.search(r"(这|本|下下|下)?周", normalized)
        if match is None:
            return ComputeResult.failed("quote 中未找到周参照")
        prefix = match.group(1)
        monday = _reference_monday(today)
        if prefix == "下":
            monday = monday + timedelta(days=7)
        elif prefix == "下下":
            monday = monday + timedelta(days=14)
        elif monday < today:
            monday = monday + timedelta(days=7)
        return ComputeResult(
            ok=True, value=monday.isoformat(),
            end=(monday + timedelta(days=6)).isoformat(),
            needs_confirmation=True)

    if kind == "weekday":
        match = _RE_WEEKDAY.search(normalized)
        if match is None:
            return ComputeResult.failed("quote 中未找到周X")
        target = WEEKDAY_CHARS.get(match.group(2))
        if target is None:
            return ComputeResult.failed("未知周X")
        value = _resolve_weekday(today, match.group(1), target)
        # 「这/本周X」已过（如周六说这周三）→ 需确认。
        nc = match.group(1) in ("这", "本") and value < today
        return ComputeResult(ok=True, value=value.isoformat(),
                             needs_confirmation=nc)

    if kind == "weekend":
        match = _RE_WEEKEND.search(normalized)
        if match is None:
            return ComputeResult.failed("quote 中未找到周末")
        start, end = _resolve_weekend(today, match.group(1))
        return ComputeResult(ok=True, value=start.isoformat(),
                             end=end.isoformat(),
                             needs_confirmation=match.group(1) is None)

    if kind == "month_name":
        match = _RE_MONTH_NAME.search(normalized)
        if match is None:
            return ComputeResult.failed("quote 中未找到月份名")
        month = _MONTH_NAMES.get(match.group(1)) or _to_int(match.group(1))
        if not month or not 1 <= month <= 12:
            return ComputeResult.failed(f"非法月份 {match.group(1)}")
        value = _next_month_anchor(month, today)
        return ComputeResult(ok=True, value=value.isoformat(),
                             needs_confirmation=True)

    if kind == "month_relative":
        # 「下个月/这个月/上个月」：月份锚点模糊形态，只给该月
        # 首日候选并 needs_confirmation（具体日未定，不得写死）。
        match = _RE_MONTH_RELATIVE.search(normalized)
        if match is None:
            return ComputeResult.failed(
                "quote 中未找到月份相对词（这个月/下个月/上个月）")
        if match.group(1) == "上":
            # 「上个月」已过去：fail-closed（同过去相对日词表裁剪原则），
            # 不得作为出行日期候选。
            return ComputeResult.failed("「上个月」已过去，不是本次出行日期")
        base = date(today.year, today.month, 1)
        if match.group(1) == "下":
            base = _add_month(base, 1)
        return ComputeResult(ok=True, value=base.isoformat(),
                             needs_confirmation=True)

    if kind == "month_end":
        match = _RE_MONTH_END.search(normalized)
        if match is None:
            return ComputeResult.failed("quote 中未找到月底/月末")
        year_text, month_text, relative, _bare_month = match.groups()
        if relative == "上":
            return ComputeResult.failed(
                "「上个月底」已过去，不是本次出行日期")
        month_start = date(today.year, today.month, 1)
        if month_text:
            month = _MONTH_NAMES.get(month_text) or _to_int(month_text)
            if month is None or not 1 <= month <= 12:
                return ComputeResult.failed("quote 中的月份不合法")
            if year_text:
                year = int(year_text)
                if year < today.year:
                    return ComputeResult.failed(f"过去年份 {year}")
                last_day = date(year, month, _month_days(year, month))
                if last_day < today:
                    return ComputeResult.failed(
                        f"过去日期 {last_day.isoformat()}")
            else:
                year = today.year
                last_day = date(year, month, _month_days(year, month))
                if last_day < today:
                    year += 1
                    last_day = date(year, month, _month_days(year, month))
        elif relative == "下下":
            last_day = _add_month(month_start, 3) - timedelta(days=1)
        elif relative == "下":
            last_day = _add_month(month_start, 2) - timedelta(days=1)
        elif relative in ("这", "本"):
            last_day = _add_month(month_start, 1) - timedelta(days=1)
        else:
            last_day = _add_month(month_start, 1) - timedelta(days=1)
            if last_day < today:
                last_day = _add_month(month_start, 2) - timedelta(days=1)
        return ComputeResult(ok=True, value=last_day.isoformat(),
                             end=last_day.isoformat(), needs_confirmation=True)

    if kind == "holiday":
        match = _RE_HOLIDAY.search(normalized)
        if match is None:
            return ComputeResult.failed("quote 中未找到节日名")
        explicit_year, name = match.groups()
        years = ((int(explicit_year),) if explicit_year
                 else range(today.year, today.year + 3))
        for year in years:
            value = HOLIDAY_DATES.get((year, name))
            if value is not None:
                if date.fromisoformat(value) < today:
                    if explicit_year:
                        return ComputeResult.failed(f"过去日期 {value}")
                    continue
                # 「跨年」存在 12-31/01-01 两种解释，需确认。
                return ComputeResult(ok=True, value=value,
                                     needs_confirmation=name == "跨年")
        return ComputeResult.failed(f"节日 {match.group(0)} 不在静态表覆盖范围内")

    if kind == "day_count":
        if _RE_OFFSET.search(normalized):
            return ComputeResult.failed(
                "该表达是相对当前天数/日期的增减，请使用 relative_offset")
        if (_RE_DAY_RANGE.search(normalized)
                or _is_ascending_adjacent_range(normalized)):
            # 「3到5天」「两三天」是范围形态：按 day_range 给范围候选确认，
            # 不把区间尾值当确定单值写入。相邻数词仅在升序（低≤高）时
            # 视为范围——「十二天」是数词组合而非「十到二天」。
            return ComputeResult.failed(
                "该表达是天数范围，请使用 day_range（服务端按范围候选"
                "确认），不要用 day_count 写死单值天数")
        match = _RE_DAY_COUNT.search(normalized)
        approx = False
        if match is None:
            # 中文约数「N来天」（「十来天」）：模糊量 → 候选确认，
            # 不写死精确值（与左右/大约等限定词同语义）。
            match = _RE_COUNT_APPROX.search(normalized)
            approx = match is not None
        if match is None:
            # Ask 裸数字回答（「9」「九」）：quote 纪律要求逐字原话，
            # 天数题答案常为裸值——仅接受 ≤2 位数字或
            # ≤3 字中文数词的纯裸值（无单位、无修饰），不放宽其他形态。
            bare = _RE_BARE_COUNT.fullmatch(normalized)
            if bare is None:
                return ComputeResult.failed("quote 中未找到天数表达")
            value = _to_int(bare.group(1))
            if value is None or value < 1:
                return ComputeResult.failed(f"非法天数 {bare.group(1)}")
            return ComputeResult(ok=True, value=value, needs_confirmation=False)
        value = _to_int(match.group(1))
        if value is None or value < 1:
            return ComputeResult.failed(f"非法天数 {match.group(1)}")
        nc = approx
        if not approx:
            if match.group(2) == "周":
                value = value * 7
            elif match.group(2) == "晚":
                value = value + 1  # 「两晚」=3 天（口语「三天两晚」首段 3 天生效）
            nc = _count_qualified(normalized, match.start(), match.end())
        if normalized[match.end():match.end() + 1] == "半":
            # 「一天半」类半日粒度：不得写死单值。
            nc = True
        return ComputeResult(ok=True, value=value, needs_confirmation=nc)

    if kind == "day_range":
        candidates = {
            (_to_int(match.group(1)), _to_int(match.group(2)))
            for pattern in (_RE_DAY_RANGE, _RE_ADJ_RANGE)
            for match in pattern.finditer(normalized)
        }
        if not candidates:
            return ComputeResult.failed("quote 中未找到天数范围")
        if len(candidates) > 1:
            return ComputeResult.ambiguous()
        low, high = next(iter(candidates))
        if low is None or high is None or low < 1 or low > high:
            return ComputeResult.failed(f"非法天数范围 {low}..{high}")
        return ComputeResult(ok=True, value={"min": low, "max": high},
                             needs_confirmation=True)

    if kind == "month_span":
        matches = list(_RE_MONTH_SPAN.finditer(normalized))
        if not matches:
            return ComputeResult.failed("quote 中未找到月份区间")
        candidates = {
            (_MONTH_NAMES.get(match.group(1)) or _to_int(match.group(1)),
             match.group(2))
            for match in matches
        }
        if len(candidates) > 1:
            return ComputeResult.ambiguous()
        month, part = next(iter(candidates))
        if not month or not 1 <= month <= 12:
            return ComputeResult.failed(f"非法月份 {month}")
        first = _next_month_anchor(month, today)
        anchor_day = {"上": 1, "中": 11, "下": 21}[part]
        end_day = {"上": 10, "中": 20}.get(part) or _month_days(first.year, month)
        start = date(first.year, month, anchor_day)
        end = date(first.year, month, end_day)
        return ComputeResult(ok=True, value=start.isoformat(),
                             end=end.isoformat(), needs_confirmation=True)

    return ComputeResult.failed(f"未知时间类型 kind: {kind}")


# ── 值形态与一致性比较 ───────────────────────────────────────────────────

def computed_value(computed: ComputeResult) -> Any:
    """求值结果 → 命题值形态（带 ``end`` 的日期区间转 ``{start,end}``）。"""
    if computed.end and isinstance(computed.value, str):
        return {"start": computed.value, "end": computed.end}
    return computed.value


def value_agrees(model_value: Any, computed: ComputeResult, *,
                 field: str = "") -> bool:
    """模型自报 value 与服务端计算是否一致（类型归一比较）。

    - 模型未报值（None）= 一致（只采信服务端计算）；
    - 归一规则：区间支持 ``[start,end]`` 列表 /
      ``{start,end}`` 字典 / 标量起点；天数范围要求 ``{min,max}`` 完全一致；
      标量按字符串统一比较（``travel_days`` int 与 "3" 等价，
      ``plan_date`` ISO 字符串直比）；
    - ``field`` 仅作语义标注（当前归一规则与字段无关，保留入参以固定契约）。
    """
    if model_value is None:
        return True
    server = computed_value(computed)
    if server is None:
        return False
    model = model_value
    if isinstance(model, (list, tuple)) and len(model) == 2:
        model = {"start": model[0], "end": model[1]}
    if isinstance(server, dict) and "min" in server:
        return (isinstance(model, dict)
                and str(model.get("min")) == str(server.get("min"))
                and str(model.get("max")) == str(server.get("max")))
    if isinstance(server, dict) and "start" in server:
        model_start = model.get("start") if isinstance(model, dict) else model
        model_end = model.get("end") if isinstance(model, dict) else None
        if str(model_start) != str(server["start"]):
            return False
        if server.get("end") and model_end:
            return str(model_end) == str(server["end"])
        return True
    if isinstance(model, dict):
        model = model.get("value") or model.get("start") or model.get("min")
    return model is not None and str(model) == str(server)
