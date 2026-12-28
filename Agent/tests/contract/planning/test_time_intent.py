# -*- coding: utf-8 -*-
"""自然语言时间意图解析契约（冻结基准日；无网络、无模型）。

冻结 ``today=2026-12-19（周六）`` 覆盖任务验收用例，并以 ``2026-12-20
（周日）`` 与 ``2026-12-16（周三）`` 两组对照锁定周参照约定：

- **当前自然周**参照：``这/本``=本周六；``下``=本周六+7（紧接的下一个
  工作周/周末，周末当天不再额外顺延一周）；无前缀=即将到来的周末
  （本周六未过=当前周末，已过=下一组）与最近的未来周X；
- 泛化表达（无前缀「周末」「找个周末」「玩3到5天」）``needs_confirmation
  =True``，只作为建议（``inferred``），不锚定日期（``pins_date=False``）；
- 天数明确性与日期模糊性解耦：「找个周末玩两天」的「两天」仍是明确的
  单值天数证据（``pins_day_count=True``）；
- 不猜测：未知节日/模糊时段返回 ``unspecified``；
- 否定目标经 :func:`negated_time_targets` 收集，供推断清除；全部命中被
  否定才记否定（「不要这周末，下周末可以」仍为肯定意图）。
"""

from datetime import date

import pytest

from Agent.domain.planning_draft.time_intent import (
    TimeIntent,
    TimeIntentKind,
    match_state,
    negated_time_targets,
    parse_time_intent,
)

SAT = date(2026, 12, 19)  # 周六
SUN = date(2026, 12, 20)  # 周日
WED = date(2026, 12, 16)  # 周三


def _parse(text, today=SAT):
    return parse_time_intent(text, today)


def _shape(intent):
    return (intent.kind, intent.start_date, intent.end_date, intent.day_count,
            intent.needs_confirmation, intent.basis)


class TestFrozenSaturday:
    """冻结 today=2026-12-19（周六）：任务验收用例。"""

    def test_find_a_weekend_is_current_weekend_not_sun_mon(self):
        """「找个周末」→ 即将到来的完整周末（周六起），不是周日-周一序列。"""
        intent = _parse("我想找个周末去陕西看非遗，帮我安排一下。")
        assert intent.kind is TimeIntentKind.WEEKEND
        assert (intent.start_date, intent.end_date) == ("2026-12-19", "2026-12-20")
        assert intent.day_count == 2
        assert intent.needs_confirmation is True
        assert intent.basis == "weekend_range"
        assert intent.precision == "span"
        # 建议不是用户确认：不锚定任何日期。
        assert intent.pins_date("2026-12-19") is False
        assert intent.pins_day_count(2) is False

    def test_explicit_weekend_with_prefix_pins_dates(self):
        intent = _parse("就这周末出发")
        assert (intent.start_date, intent.end_date) == ("2026-12-19", "2026-12-20")
        assert intent.needs_confirmation is False
        assert intent.pins_date("2026-12-19") is True

    def test_next_weekend_is_the_following_one(self):
        """周六说「下周末」落在紧接的下一个周末（12-26/27），不再顺延一周。"""
        assert _shape(_parse("下周末去延安")) == (
            TimeIntentKind.WEEKEND, "2026-12-26", "2026-12-27", 2, False,
            "weekend_range")

    def test_next_monday_is_next_work_week(self):
        """周六说「下周一」= 12-21（下一个工作周），不是 12-28。"""
        assert _shape(_parse("下周一出发")) == (
            TimeIntentKind.WEEKDAY, "2026-12-21", None, None, False, "weekday")

    def test_bare_weekday_is_nearest_future(self):
        assert _parse("周一出发").start_date == "2026-12-21"
        assert _parse("这周六出发").start_date == "2026-12-19"
        assert _parse("下周六出发").start_date == "2026-12-26"
        assert _parse("周五出发").start_date == "2026-12-25"

    def test_tomorrow_is_relative_day(self):
        intent = _parse("明天出发")
        assert intent.kind is TimeIntentKind.RELATIVE_DAY
        assert intent.start_date == "2026-12-20"
        assert intent.needs_confirmation is False
        assert intent.basis == "relative_day"
        assert intent.pins_date("2026-12-20") is True

    def test_day_range_stays_range(self):
        """「玩3到5天」保持范围（不压成单值 user_input 证据）。"""
        intent = _parse("玩3到5天")
        assert intent.kind is TimeIntentKind.RANGE
        assert (intent.day_min, intent.day_max) == (3, 5)
        assert intent.day_count is None
        assert intent.needs_confirmation is True
        assert intent.basis == "day_range"
        assert intent.covers_day_count(4) is True
        assert intent.covers_day_count(6) is False
        assert intent.pins_day_count(3) is False
        assert intent.pins_day_count(5) is False

    def test_explicit_two_days_pins_day_count(self):
        """「去铜川玩两天」→ 明确单值天数 2（可作 travel_days user_input）。"""
        intent = _parse("去铜川玩两天")
        assert intent.kind is TimeIntentKind.UNSPECIFIED  # 无日期信号
        assert intent.day_count == 2
        assert intent.day_count_explicit is True
        assert intent.precision == "count"
        assert intent.needs_confirmation is False
        assert intent.pins_day_count(2) is True
        assert intent.pins_day_count(3) is False

    def test_fuzzy_weekend_with_explicit_days_decouples(self):
        """「找个周末玩两天」日期待确认，但天数仍是用户明确单值。"""
        intent = _parse("找个周末玩两天")
        assert intent.kind is TimeIntentKind.WEEKEND
        assert intent.needs_confirmation is True
        assert intent.pins_date("2026-12-19") is False
        assert intent.pins_day_count(2) is True

    def test_weekend_default_count_overridden_by_explicit_days(self):
        intent = _parse("找个周末玩三天")
        assert intent.day_count == 3
        assert intent.day_count_explicit is True
        assert (intent.start_date, intent.end_date) == ("2026-12-19", "2026-12-21")

    def test_absolute_date_range(self):
        intent = _parse("12月26日到27日出发")
        assert intent.kind is TimeIntentKind.ABSOLUTE
        assert (intent.start_date, intent.end_date) == ("2026-12-26", "2026-12-27")
        assert intent.pins_date("2026-12-26") is True

    def test_absolute_iso_date(self):
        intent = _parse("2026-12-26出发")
        assert intent.kind is TimeIntentKind.ABSOLUTE
        assert intent.start_date == "2026-12-26"
        assert intent.pins_date("2026-12-26") is True

    def test_bare_day_and_slash_day(self):
        assert _parse("25号出发").start_date == "2026-12-25"
        assert _parse("12/20出发").start_date == "2026-12-20"

    def test_expired_bare_day_rolls_to_next_month(self):
        """「5号」在本月已过期：顺延到下个月（不是明年同月）。"""
        assert _parse("5号出发").start_date == "2027-01-05"

    def test_invalid_full_date_shadows_weaker_substring_candidates(self):
        """完整日期表达无效时，区间内的弱子串候选不得顶替。

        「2026年12月10日」已过（带过去年份）被判定无效后，若放任
        「10日」「12-10」等子串候选，会被静默解析成下个月同日（漂移
        一个月）；正确语义是无候选、降级为未指定。
        """
        assert _parse("2026年12月10日出发").kind is TimeIntentKind.UNSPECIFIED
        assert _parse("2026-12-10出发").start_date is None
        # 被否定的完整日期同样不得让子串候选捡漏。
        assert _parse("不要2026年12月25日的").kind is TimeIntentKind.UNSPECIFIED
        # 弱表达自身未被否定时不受影响。
        assert _parse("25号出发").start_date == "2026-12-25"

    def test_unresolvable_time_expressions_are_not_guessed(self):
        for text in ("想去陕西看非遗，帮我安排一下。", "下个月去玩",
                     "国庆去玩", "过阵子出发"):
            intent = _parse(text)
            assert intent.kind is TimeIntentKind.UNSPECIFIED, text
            assert intent.needs_confirmation is False
            assert intent.pins_date("2026-12-20") is False

    def test_amount_ranges_are_not_dates(self):
        """数字区间不是日期（预算/天数语境不得误判 plan_date 证据）。"""
        assert _parse("预算1000-2000元").start_date is None
        assert _parse("玩2-3天").start_date is None

    def test_bare_day_does_not_match_transit_or_terminal_units(self):
        assert _parse("坐1号线去").start_date is None
        assert _parse("到2号航站楼").start_date is None
        assert _parse("第2日去延安").start_date is None
        assert _parse("想安排2日游").start_date is None
        assert _parse("25号出发").start_date == "2026-12-25"

    def test_return_context_does_not_treat_huimin_street_as_return(self):
        assert _parse("12月26日去回民街，玩到28日").start_date == "2026-12-26"
        assert _parse("12月25日到西安，1月3日回来").end_date is None
        assert _parse("明天不去").start_date is None
        assert _parse("26日不想去").start_date is None

    def test_range_end_bare_day_rolls_over_from_start_month(self):
        intent = _parse("12月30日到2日", date(2027, 1, 15))
        assert (intent.start_date, intent.end_date) == (
            "2027-12-30", "2028-01-02")

    def test_range_end_bare_day_resolves_in_start_month(self):
        """终点裸日按**起始月**解释：裸日自身按 today.month 解析，跨月
        视角下（today=12 月、起点在 1/3 月）会先错放到本月再被顺延规则
        推到下下个月；正确语义是起始月的日号。"""
        intent = _parse("2027年1月5日到27日")
        assert (intent.start_date, intent.end_date) == (
            "2027-01-05", "2027-01-27")
        intent = _parse("2027年3月5日到20日")
        assert (intent.start_date, intent.end_date) == (
            "2027-03-05", "2027-03-20")

    def test_range_end_slash_keeps_explicit_month(self):
        """slash 终点带显式月份：沿起点年取该月日，不得丢弃月份按裸日
        解释（「1月5日到2-10日」= 2月10日，不是 1月10日）。"""
        intent = _parse("2027年1月5日到2-10日")
        assert (intent.start_date, intent.end_date) == (
            "2027-01-05", "2027-02-10")
        # 显式月份晚于起点月（跨年行程）：沿起点年取 12 月。双基准日
        # 断言——前置裸日解析在 12 月视角会把 12-25 顺延成次年 1 月
        # （不再早于起点），slash 分支必须仍按显式月份重解析。
        for today in (SAT, date(2026, 12, 28)):
            intent = _parse("2027年1月5日到12-25日", today)
            assert (intent.start_date, intent.end_date) == (
                "2027-01-05", "2027-12-25"), today

    def test_chinese_numeral_counts_and_qualifiers(self):
        assert _parse("玩二十天").day_count == 20
        assert _parse("玩二十天").day_min is None
        assert _parse("玩十一天").day_count == 11
        for text in ("最多3天", "3天左右", "大约2天"):
            intent = _parse(text)
            assert intent.pins_day_count(3 if "3" in text else 2) is False, text


class TestFrozenSundayAndMidweek:
    """周参照约定对照：周日 12-20 与周三 12-16。"""

    def test_sunday_prefixes(self):
        # 周日说「这周末」：周六已过，出发日不能落到过去；只剩当天。
        intent = _parse("这周末", SUN)
        assert _shape(intent) == (
            TimeIntentKind.WEEKEND, "2026-12-20", "2026-12-20", 1, False,
            "weekend_range")
        assert intent.pins_date("2026-12-20") is True
        assert intent.pins_date("2026-12-19") is False
        assert _shape(_parse("下周末", SUN)) == (
            TimeIntentKind.WEEKEND, "2026-12-26", "2026-12-27", 2, False,
            "weekend_range")
        # 周日说「下周一」= 明天（12-21），不多推一周。
        assert _parse("下周一出发", SUN).start_date == "2026-12-21"
        assert _parse("周一出发", SUN).start_date == "2026-12-21"

    def test_sunday_bare_weekend_is_the_next_one(self):
        """本周六已过：无前缀「周末」= 下一组（12-26/27）。"""
        intent = _parse("周末去玩", SUN)
        assert (intent.start_date, intent.end_date) == ("2026-12-26", "2026-12-27")
        assert intent.needs_confirmation is True

    def test_midweek_reference(self):
        assert _shape(_parse("这周末", WED)) == (
            TimeIntentKind.WEEKEND, "2026-12-19", "2026-12-20", 2, False,
            "weekend_range")
        assert _shape(_parse("周末", WED)) == (
            TimeIntentKind.WEEKEND, "2026-12-19", "2026-12-20", 2, True,
            "weekend_range")
        assert _shape(_parse("下周末", WED)) == (
            TimeIntentKind.WEEKEND, "2026-12-26", "2026-12-27", 2, False,
            "weekend_range")
        assert _parse("下周一出发", WED).start_date == "2026-12-21"
        assert _parse("这周一出发", WED).start_date == "2026-12-14"


class TestNegatedTargets:
    def test_weekend_negated(self):
        assert negated_time_targets("不要这周末，改工作日", SAT)["weekend"] is True
        assert negated_time_targets("周末先不安排，下周吧", SAT)["weekend"] is True
        assert negated_time_targets("周末不行，下周吧", SAT)["weekend"] is True
        assert negated_time_targets("不安排周末", SAT)["weekend"] is True

    def test_partial_negation_is_positive_intent(self):
        """部分否定以肯定意图为准（「下周末可以」未被否定）。"""
        targets = negated_time_targets("不要这周末，下周末可以", SAT)
        assert targets["weekend"] is False

    def test_negated_dates_and_day_counts(self):
        targets = negated_time_targets("别定26号，也不要三天", SAT)
        assert "2026-12-26" in targets["dates"]
        assert 3 in targets["day_counts"]

    def test_negated_full_date_not_overridden_by_day_substring(self):
        """带年份完整日期被否定时，区间内「5日」弱子串不得以肯定顶替。

        「5日」距否定词超过否定词窗口，按裸日解析又恰好得到同一日期；
        若不遮蔽完整日期区间，弱子串的肯定事件会覆盖完整日期的否定
        事件，否定目标丢失（推断不撤销、跨段否定覆盖失效）。
        """
        targets = negated_time_targets("不要2027年1月5日", SAT)
        assert "2027-01-05" in targets["dates"]

    def test_negated_full_date_overrides_earlier_positive_across_segments(self):
        """跨段否定：前段肯定「1月5日」、后段否定带年份同日期，最终无意图。"""
        intent = _parse("1月5日出发\n不要2027年1月5日")
        assert intent.kind is TimeIntentKind.UNSPECIFIED
        assert intent.start_date is None

    def test_positive_full_date_keeps_positive_intent(self):
        """未否定的带年份完整日期不丢失肯定意图（遮蔽不得过度）。"""
        intent = _parse("2027年1月5日出发")
        assert intent.kind is TimeIntentKind.ABSOLUTE
        assert intent.start_date == "2027-01-05"

    def test_reaffirmed_full_date_overrides_negation(self):
        """先否定后肯定同一完整日期：最后一次极性生效（肯定覆盖否定）。"""
        targets = negated_time_targets("不要2027-01-05，还是2027-01-05吧", SAT)
        assert targets["dates"] == frozenset()
        targets = negated_time_targets("不要2027年3月2日\n2027年3月2日出发", SAT)
        assert targets["dates"] == frozenset()
        assert _parse("不要2027年3月2日\n2027年3月2日出发").start_date == "2027-03-02"

    def test_positive_full_date_shields_internal_day_substring(self):
        """肯定完整日期内部的弱子串不得误清其他日期的否定。

        「2027年3月2日」内部的「2日」按裸日解析成 2027-01-02，若不
        遮蔽，会以肯定极性覆盖「不要1月2日」的否定目标。
        """
        targets = negated_time_targets("不要1月2日，2027年3月2日出发", SAT)
        assert targets["dates"] == frozenset({"2027-01-02"})

    def test_filtered_full_date_does_not_leak_internal_substring(self):
        """完整日期被返程语境过滤后，内部弱子串不得以不同取值逃逸。

        「回来2027年3月2日」的完整日期是返程日期；修复前其内部「2日」
        按裸日解析成 2027-01-02 并逃过返程过滤，出发日被静默解析成
        完全不同的日期。修复后弱子串被遮蔽；仅剩返程完整日期时按
        _scan_dates 既有兜底语义返回该日期本身（不再漂移）。
        """
        assert _parse("回来2027年3月2日").start_date == "2027-03-02"
        assert _parse("回来2028-03-02出发").start_date == "2028-03-02"
        # 返程语境的既有语义不回归：非返程候选优先，正常出发保留。
        assert _parse("12月26日回来，明天出发").start_date == "2026-12-20"

    def test_negated_day_range_collects_bounds(self):
        targets = negated_time_targets("不要3到5天", SAT)
        assert {3, 5} <= set(targets["day_counts"])

    def test_positive_text_has_no_negated_targets(self):
        targets = negated_time_targets("找个周末去延安玩两天", SAT)
        assert targets == {"weekend": False, "dates": frozenset(),
                           "day_counts": frozenset()}

    def test_relative_day_negation_collected(self):
        assert "2026-12-20" in negated_time_targets("不要明天", SAT)["dates"]
        text = "明天出发\n不要明天"
        assert "2026-12-20" in negated_time_targets(text, SAT)["dates"]


class TestMatchState:
    def test_states(self):
        from Agent.domain.planning_draft.time_intent import _WEEKEND
        assert match_state(_WEEKEND, "找个周末") == "positive"
        assert match_state(_WEEKEND, "不要周末") == "negated"
        assert match_state(_WEEKEND, "就想工作日走") == "none"

    def test_all_hits_negated_means_negated(self):
        from Agent.domain.planning_draft.time_intent import _WEEKDAY
        assert match_state(_WEEKDAY, "不要周一也不要周二") == "negated"
        assert match_state(_WEEKDAY, "不要周一，周二可以") == "positive"


class TestMultiTurnCorrections:
    """多轮改口/冲突：标记后的最新值生效，同时保留日期范围与未改维度。"""

    def test_correction_marker_overrides_earlier_date(self):
        intent = _parse("2026年12月25日出发，改到27日")
        assert intent.start_date == "2026-12-27"
        assert intent.pins_date("2026-12-27") is True
        assert intent.pins_date("2026-12-25") is False

    def test_correction_marker_overrides_earlier_day_count(self):
        assert _parse("原定三天，改两天").pins_day_count(2) is True
        assert _parse("原定两天，改成三天").pins_day_count(3) is True
        assert _parse("玩3到5天，改两天").pins_day_count(2) is True

    def test_date_range_still_wins_without_correction(self):
        intent = _parse("12月25日到27日")
        assert (intent.start_date, intent.end_date) == ("2026-12-25", "2026-12-27")

    def test_correction_after_range_uses_new_date(self):
        intent = _parse("12月25日到27日，改到28日")
        assert intent.start_date == "2026-12-28"
        assert intent.end_date is None

    def test_departure_and_return_dates_without_marker_keep_departure(self):
        """「25号出发，27号返回」不是改口：出发日仍是第一个日期。"""
        assert _parse("25号出发，27号返回").start_date == "2026-12-25"
        assert _parse("明天出发，12月26日回来").start_date == "2026-12-20"
        assert _parse("下周末去，12月31日回").start_date == "2026-12-26"
        assert _parse("12月26日回来，明天出发").start_date == "2026-12-20"

    def test_multiline_answer_overrides_original_but_keeps_other_dimension(self):
        intent = _parse("下周末出发玩三天\n改到27日")
        assert intent.start_date == "2026-12-27"
        assert intent.day_count == 3 and intent.day_count_explicit is True

    def test_correction_keeps_unmodified_date_when_only_count_changes(self):
        intent = _parse("2026年12月25日出发，改玩三天")
        assert intent.start_date == "2026-12-25"
        assert intent.day_count == 3 and intent.day_count_explicit is True

    def test_multiline_negation_clears_original_weekend(self):
        text = "找个周末去陕西看非遗\n不要周末了"
        assert _parse(text).kind is TimeIntentKind.UNSPECIFIED
        assert negated_time_targets(text, SAT)["weekend"] is True

    def test_multiline_latest_positive_weekend_overrides_earlier_negation(self):
        text = "不要周末\n还是周末吧"
        assert negated_time_targets(text, SAT)["weekend"] is False


class TestBatchAskPairedDayAnswer:
    """批量 Ask 问答对：「这次想玩几天？」+「回答：9」表达天数 9。

    复现 Thread 的根因之一：批量答案渲染为问答对后，裸数字「9」没有
    「天」单位，天数证据判不出 → 被降级 inferred。裸数字只有**紧邻**
    天数问题时才是天数（渲染契约见 ``runtime.interaction_batch``），
    其它数量问题（预算/人数）的裸数字回答不做全局天数解读。
    """

    def test_bare_answer_after_day_question_pins_day_count(self):
        intent = _parse("想去西安看非遗\n1. 这次想玩几天？\n回答：9")
        assert intent.pins_day_count(9) is True
        assert intent.day_count == 9 and intent.day_count_explicit is True

    def test_annotated_answer_with_unit_still_pins(self):
        """渲染补单位后的形态（「回答：9天」）走常规天数扫描。"""
        intent = _parse("1. 这次想玩几天？\n回答：9天")
        assert intent.pins_day_count(9) is True

    def test_chinese_numeral_bare_answer_pins(self):
        assert _parse("1. 这次想玩几天？\n回答：九").pins_day_count(9) is True

    def test_budget_question_bare_answer_is_not_days(self):
        intent = _parse("1. 预算大概多少？\n回答：9")
        assert intent.pins_day_count(9) is False
        assert intent.day_count is None

    def test_people_question_bare_answer_is_not_days(self):
        assert _parse("1. 同行几个人？\n回答：3").pins_day_count(3) is False

    def test_paired_answer_overrides_earlier_range(self):
        """用户对提问的直接回答是最新决定：覆盖前文「3到5天」范围。"""
        intent = _parse("玩3到5天吧\n1. 这次想玩几天？\n回答：9")
        assert intent.pins_day_count(9) is True
        assert intent.pins_day_count(3) is False
        assert intent.needs_confirmation is False

    def test_paired_answer_keeps_date_dimension_of_original_request(self):
        intent = _parse("12月25日出发\n1. 这次想玩几天？\n回答：9")
        assert intent.start_date == "2026-12-25"
        assert intent.pins_day_count(9) is True

    def test_later_negated_day_still_clears_paired_answer(self):
        text = "1. 这次想玩几天？\n回答：9\n不要9天了"
        assert _parse(text).pins_day_count(9) is False


class TestTimeIntentValueObject:
    def test_immutable(self):
        intent = _parse("明天出发")
        with pytest.raises(AttributeError):
            intent.start_date = "2026-01-01"

    def test_invalid_kind_rejected(self):
        with pytest.raises(ValueError):
            TimeIntent(kind="weekend")
        with pytest.raises(ValueError):
            TimeIntent(kind=TimeIntentKind.WEEKEND, precision="bogus")

    def test_equality_and_hash(self):
        a = _parse("明天出发")
        b = _parse("明天出发")
        assert a == b and hash(a) == hash(b)
