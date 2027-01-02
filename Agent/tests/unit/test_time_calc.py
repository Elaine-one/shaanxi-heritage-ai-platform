# -*- coding: utf-8 -*-
"""时间命题求值器单元测试（time_calc；纯函数，冻结 today 锚点）。

覆盖每个 kind 的正例与边界：跨年 month_day 需确认、bare_day 参照月
（区间起点 > anchor 草稿月 > today 月）与裸数字语气词形态（「25吧」）、
month_relative 月份相对（下个月首日候选）、weekday/weekend 前缀周参照、
date_range 端点统一以起点为参照且 end<start 拒绝、中文数字、相对日、
显式过去年份拒绝、闰年（平年 2-29 需确认、闰年合法）、半日/限定/约数
天数不写死（「十来天」）、静态节日、偏移短语与基准缺失候选确认。
"""

from datetime import date, timedelta

import pytest

from Agent.domain.planning_draft.time_calc import (
    TIME_KINDS,
    compute,
    computed_value,
    value_agrees,
)

_T_1219 = date(2026, 12, 19)  # 周六
_T_1228 = date(2026, 12, 28)  # 周一（固定测试锚点）
_T_0630 = date(2026, 6, 30)   # 周二


def _compute(kind, quote, today, anchor=None, field=None):
    return compute({"kind": kind, "quote": quote}, today, anchor=anchor, field=field)


# ── 显式日期（iso_date / ymd） ───────────────────────────────────────────

class TestExplicitDates:
    @pytest.mark.parametrize("quote", ["2028 年 2 月 29 日", "2027年1月5号"])
    def test_full_date_literal_has_one_calendar_meaning(self, quote):
        actual = _compute("iso_date", quote, _T_1219)
        assert actual.ok and actual == _compute("ymd", quote, _T_1219)

    @pytest.mark.parametrize("quote", [
        "2027年2月29日", "2026年12月18日", "1月5日", "2027年1月5日或6日",
        "不要2027年1月5日", "2027年1月5日到2027年1月9日", "202 7年1月5日",
    ])
    def test_iso_alias_does_not_guess_from_other_text(self, quote):
        assert not _compute("iso_date", quote, _T_1219).ok

    def test_iso_date_future(self):
        got = _compute("iso_date", "2027-01-05出发", _T_1219)
        assert (got.ok, got.value, got.needs_confirmation) == (True, "2027-01-05", False)

    def test_iso_date_range_tail_unified_endpoint(self):
        got = _compute("iso_date", "2026-12-30到2027-01-02", _T_1219)
        assert (got.value, got.end) == ("2026-12-30", "2027-01-02")

    def test_iso_date_past_same_year_rejected(self):
        got = _compute("iso_date", "2026-12-01", _T_1219)
        assert not got.ok and "过去" in got.reason

    def test_ymd_future(self):
        got = _compute("ymd", "2027年1月5日出发", _T_1219)
        assert (got.ok, got.value) == (True, "2027-01-05")

    def test_ymd_iso_fallback(self):
        got = _compute("ymd", "2027-01-05", _T_1219)
        assert (got.ok, got.value) == (True, "2027-01-05")

    def test_explicit_past_year_rejected(self):
        got = _compute("ymd", "2025年3月1日", _T_1219)
        assert not got.ok and "过去年份" in got.reason

    def test_explicit_past_date_same_year_rejected(self):
        # 显式年份指向已过的日期：不是本次出行日期，拒绝而非静默推年。
        got = _compute("ymd", "2026年12月25日", date(2026, 12, 26))
        assert not got.ok and "过去日期" in got.reason

    def test_invalid_date_rejected(self):
        assert not _compute("ymd", "2026年2月30日", _T_1219).ok
        assert not _compute("ymd", "2026年13月2日", _T_1219).ok

    def test_leap_year_2028_valid(self):
        got = _compute("ymd", "2028年2月29日", _T_1219)
        assert (got.ok, got.value) == (True, "2028-02-29")

    def test_leap_year_2027_invalid(self):
        assert not _compute("ymd", "2027年2月29日", _T_1219).ok


# ── 无年份月日（month_day） ──────────────────────────────────────────────

class TestMonthDay:
    def test_numeric_month_day_formats_respect_year_boundaries(self):
        for text in ("12/20出发", "12/20日", "12-20日"):
            got = _compute("month_day", text, _T_1219)
            assert (got.value, got.needs_confirmation) == ("2026-12-20", False)
        got = _compute("month_day", "1/2", _T_1219)
        assert (got.value, got.needs_confirmation) == ("2027-01-02", True)
        for text in ("2025/12/20", "2-3天", "13/15"):
            assert not _compute("month_day", text, _T_1219).ok

    def test_future_this_year(self):
        got = _compute("month_day", "12月25日出发", _T_1219)
        assert (got.ok, got.value, got.needs_confirmation) == (True, "2026-12-25", False)

    def test_passed_this_year_rolls_with_confirmation(self):
        # 今年已过 → 顺延到下一次出现但需确认，不静默跳年。
        got = _compute("month_day", "12月25日出发", date(2026, 12, 26))
        assert (got.value, got.needs_confirmation) == ("2027-12-25", True)

    def test_cross_year_next_month_with_confirmation(self):
        got = _compute("month_day", "1月2日出发", _T_1228)
        assert (got.value, got.needs_confirmation) == ("2027-01-02", True)

    def test_feb29_non_leap_confirms_next_leap(self):
        got = _compute("month_day", "2月29号", date(2027, 1, 10))
        assert (got.value, got.needs_confirmation) == ("2028-02-29", True)

    def test_feb29_leap_year_direct(self):
        got = _compute("month_day", "2月29日", date(2028, 1, 10))
        assert (got.value, got.needs_confirmation) == ("2028-02-29", False)

    def test_explicit_year_uses_explicit_semantics(self):
        got = _compute("month_day", "2026年12月25日出发", _T_1219)
        assert (got.ok, got.value) == (True, "2026-12-25")

    def test_explicit_past_year_rejected(self):
        got = _compute("month_day", "2025年12月25日出发", _T_1219)
        assert not got.ok and "过去年份" in got.reason

    def test_missing_expression_rejected(self):
        assert not _compute("month_day", "随便哪天", _T_1219).ok


# ── 裸日（bare_day） ─────────────────────────────────────────────────────

class TestBareDay:
    def test_future_this_month(self):
        got = _compute("bare_day", "25号出发", _T_1219)
        assert (got.value, got.needs_confirmation) == ("2026-12-25", False)

    def test_passed_this_month_next_month_with_confirmation(self):
        # 本月已过顺延下一个月：跨参照月需确认。
        got = _compute("bare_day", "27号", _T_1228)
        assert (got.value, got.needs_confirmation) == ("2027-01-27", True)

    def test_anchor_plan_date_month_reference(self):
        # 参照月 = anchor 草稿 plan_date 月（12月）：27号 = 12-27。
        got = _compute("bare_day", "27号", _T_1219,
                       {"plan_date": "2026-12-25"})
        assert (got.value, got.needs_confirmation) == ("2026-12-27", False)

    def test_anchor_future_month_reference(self):
        # 草稿指向 2027-01：裸日按草稿月解释（下一次出现）。
        got = _compute("bare_day", "15号", _T_1219,
                       {"plan_date": "2027-01-10"})
        assert (got.value, got.needs_confirmation) == ("2027-01-15", False)

    def test_anchor_past_month_next_occurrence(self):
        # anchor 月早于当前月：按「下一次出现=次年」解释。
        got = _compute("bare_day", "10号", _T_1228, {"plan_date": "2026-03-15"})
        assert (got.value, got.needs_confirmation) == ("2027-03-10", False)

    def test_anchor_preserves_future_year_for_bare_day_only(self):
        anchor = {"plan_date": "2027-12-25"}
        got = _compute("bare_day", "26号", _T_1219, anchor)
        assert (got.value, got.needs_confirmation) == ("2027-12-26", False)
        assert _compute("month_day", "12月26日", _T_1219, anchor).value == "2026-12-26"

    def test_range_endpoint_follows_start(self):
        # 区间端点场景（after 参照）跟随区间语义，不单独确认。
        got = _compute("bare_day", "2日", _T_1228, {"after": "2026-12-30"})
        assert (got.value, got.needs_confirmation) == ("2027-01-02", False)

    def test_day_overflow_rolls_to_next_valid_month(self):
        got = _compute("bare_day", "31号", date(2027, 1, 10),
                       {"plan_date": "2027-02-10"})
        assert (got.value, got.needs_confirmation) == ("2027-03-31", False)

    def test_impossible_day_rejected(self):
        assert not _compute("bare_day", "35号", _T_1219).ok

    def test_bare_digit_with_tone_particle(self):
        # 「25吧」裸数字 + 尾随语气助词（候选确认语境选日）。
        got = _compute("bare_day", "25吧", _T_1219)
        assert (got.value, got.needs_confirmation) == ("2026-12-25", False)

    def test_bare_digit_pure_quote(self):
        # 裸数字必须独占整段引用。
        got = _compute("bare_day", "25", _T_1219)
        assert got.value == "2026-12-25"

    def test_bare_digit_hao_with_particle(self):
        got = _compute("bare_day", "26号吧", _T_1219)
        assert got.value == "2026-12-26"

    def test_bare_digit_particle_with_anchor_month(self):
        # 参照月 = anchor 草稿 plan_date 月：语气词形态同走参照月语义。
        got = _compute("bare_day", "25吧", _T_1219,
                       {"plan_date": "2027-01-10"})
        assert (got.value, got.needs_confirmation) == ("2027-01-25", False)

    def test_bare_digit_phrase_whole_quote_only(self):
        # 语气助词形态仅整段成立：含其他句子成分不得借道解析。
        assert not _compute("bare_day", "两个人", _T_1219).ok
        assert not _compute("bare_day", "玩3天", _T_1219).ok
        assert not _compute("bare_day", "第九天", _T_1219).ok

    def test_missing_expression_rejected(self):
        assert not _compute("bare_day", "月底前", _T_1219).ok


# ── 相对日 / 周参照 ──────────────────────────────────────────────────────

class TestRelativeAndWeek:
    @pytest.mark.parametrize("quote,offset", [
        ("今天", 0), ("今日", 0), ("明天", 1), ("后天", 2), ("大后天", 3),
    ])
    def test_relative_day_offsets(self, quote, offset):
        got = _compute("relative_day", f"{quote}出发", _T_1219)
        expected = (date(2026, 12, 19) + timedelta(days=offset)).isoformat()
        assert (got.ok, got.value, got.needs_confirmation) == (True, expected, False)

    def test_colloquial_relative(self):
        got = _compute("relative_day", "明儿一早就走", _T_0630)
        assert got.value == "2026-07-01"

    def test_past_relative_word_rejected(self):
        # 过去相对日不进词表（fail-closed），不得把过去日写入 plan_date。
        got = _compute("relative_day", "前天就该出发", _T_1219)
        assert not got.ok

    def test_weekday_no_prefix_upcoming_including_today(self):
        got = _compute("weekday", "周三出发", _T_1219)
        assert (got.value, got.needs_confirmation) == ("2026-12-23", False)

    def test_weekday_this_prefix_in_natural_week(self):
        got = _compute("weekday", "这周三", _T_1219)
        assert (got.value, got.needs_confirmation) == ("2026-12-16", True)

    def test_weekday_next_prefix_next_natural_week(self):
        got = _compute("weekday", "下周三出发", _T_1228)
        assert (got.value, got.needs_confirmation) == ("2027-01-06", False)

    def test_weekday_nextnext_prefix(self):
        got = _compute("weekday", "下下周三", _T_1228)
        assert (got.value, got.needs_confirmation) == ("2027-01-13", False)

    def test_weekend_no_prefix_needs_confirmation(self):
        got = _compute("weekend", "找个周末出发", _T_1228)
        assert (got.value, got.end, got.needs_confirmation) == (
            "2027-01-02", "2027-01-03", True)

    def test_weekend_next_prefix_explicit(self):
        got = _compute("weekend", "下周末出发", _T_1228)
        assert (got.value, got.end, got.needs_confirmation) == (
            "2027-01-09", "2027-01-10", False)

    def test_weekend_this_prefix_on_sunday_only_today(self):
        # 周日说「这周末」：周六已过，出发日只剩当天。
        got = _compute("weekend", "这周末", date(2026, 12, 20))
        assert (got.value, got.end, got.needs_confirmation) == (
            "2026-12-20", "2026-12-20", False)

    def test_relative_week_is_confirmation_only(self):
        got = _compute("relative_week", "下周", _T_1228)
        assert (got.value, got.end, got.needs_confirmation) == (
            "2027-01-04", "2027-01-10", True)


# ── 月名 / 月底 / 月份区间 ───────────────────────────────────────────────

class TestMonthForms:
    def test_month_name_next_occurrence_confirms(self):
        got = _compute("month_name", "四月出发", _T_1219)
        assert (got.value, got.needs_confirmation) == ("2027-04-01", True)

    def test_month_name_not_triggered_by_month_day(self):
        assert not _compute("month_name", "12月25日出发", _T_1219).ok

    def test_month_end_upcoming(self):
        got = _compute("month_end", "月底出发", _T_1228)
        assert (got.value, got.end, got.needs_confirmation) == (
            "2026-12-31", "2026-12-31", True)

    @pytest.mark.parametrize("quote,expected", [
        ("这月底", "2026-12-31"), ("本月底", "2026-12-31"),
        ("这个月底", "2026-12-31"), ("下个月底", "2027-01-31"),
        ("下个月末", "2027-01-31"), ("下下个月底", "2027-02-28"),
        ("2月底", "2027-02-28"), ("2月月底", "2027-02-28"),
        ("2月份底", "2027-02-28"),
        ("三月底", "2027-03-31"), ("12月底", "2026-12-31"),
    ])
    def test_month_end_named_and_relative_months(self, quote, expected):
        got = _compute("month_end", quote, _T_1219)
        assert (got.ok, got.value, got.end, got.needs_confirmation) == (
            True, expected, expected, True), quote

    def test_month_end_on_first_day_returns_current_month_end(self):
        got = _compute("month_end", "月底", date(2027, 1, 1))
        assert got.value == "2027-01-31"

    def test_month_end_rejects_past_relative_month(self):
        got = _compute("month_end", "上个月底", _T_1219)
        assert not got.ok and "过去" in got.reason

    def test_month_end_respects_explicit_year(self):
        got = _compute("month_end", "2027年2月底出发", _T_1219)
        assert (got.ok, got.value, got.needs_confirmation) == (
            True, "2027-02-28", True)
        got2 = _compute("month_end", "2027年2月月底出发", _T_1219)
        assert (got2.ok, got2.value) == (True, "2027-02-28")
        past = _compute("month_end", "2026年2月底出发", _T_1219)
        assert not past.ok and "过去" in past.reason

    def test_month_end_leap_year(self):
        got = _compute("month_end", "2028年2月底出发", _T_1219)
        assert (got.ok, got.value) == (True, "2028-02-29")

    def test_month_name_does_not_take_over_month_end(self):
        assert not _compute("month_name", "2月底出发", _T_1219).ok
        assert not _compute("month_name", "2027年2月底出发", _T_1219).ok


# ── 月份相对（month_relative） ──────────────────────────────────────────

class TestMonthRelative:
    def test_next_month_first_day_needs_confirmation(self):
        # 「改成下个月吧」→ 该月首日候选，需确认不写死具体日。
        got = _compute("month_relative", "下个月", _T_1219)
        assert (got.value, got.needs_confirmation) == ("2027-01-01", True)

    def test_next_month_abbrev_and_particles(self):
        got = _compute("month_relative", "下月出发吧", _T_1219)
        assert got.value == "2027-01-01"
        got = _compute("month_relative", "改成下个月吧", _T_1219)
        assert got.value == "2027-01-01"

    def test_this_month_candidate(self):
        got = _compute("month_relative", "这个月", _T_1219)
        assert (got.value, got.needs_confirmation) == ("2026-12-01", True)
        got = _compute("month_relative", "本月就行", _T_1219)
        assert got.value == "2026-12-01"

    def test_last_month_past_rejected(self):
        # 「上个月」已过去：fail-closed（同过去相对日词表裁剪原则）。
        got = _compute("month_relative", "上个月", _T_1219)
        assert not got.ok and "过去" in got.reason

    def test_month_end_form_not_taken_over(self):
        # 「这个月底」属 month_end 形态，month_relative 不接（避免重叠）。
        assert not _compute("month_relative", "这个月底", _T_1219).ok

    def test_no_relative_word_rejected(self):
        assert not _compute("month_relative", "12月25日出发", _T_1219).ok

    def test_month_span_decades(self):
        got = _compute("month_span", "四月上旬", _T_1219)
        assert (got.value, got.end, got.needs_confirmation) == (
            "2027-04-01", "2027-04-10", True)
        mid = _compute("month_span", "四月中旬", _T_1219)
        assert (mid.value, mid.end) == ("2027-04-11", "2027-04-20")


# ── 天数（day_count / day_range） ────────────────────────────────────────

class TestDayCount:
    @pytest.mark.parametrize("quote,expected", [
        ("玩3天", 3), ("三天", 3), ("十二天", 12), ("二十一天", 21),
        ("两天", 2), ("两周", 14), ("两晚", 3),
    ])
    def test_explicit_counts(self, quote, expected):
        got = _compute("day_count", quote, _T_1219)
        assert (got.ok, got.value, got.needs_confirmation) == (True, expected, False)

    def test_three_days_two_nights_counts_three(self):
        # 「三天两晚」天数记 3（两晚属住宿语义）。
        got = _compute("day_count", "三天两晚", _T_1219)
        assert (got.value, got.needs_confirmation) == (3, False)

    def test_half_day_never_pinned(self):
        # 「一天半」粒度冲突：需确认，不得写死。
        got = _compute("day_count", "一天半", _T_1219)
        assert (got.value, got.needs_confirmation) == (1, True)

    def test_qualifiers_never_pinned(self):
        # 「一周左右」「至少3天」「不超过5天」只给参考，不得写死。
        assert _compute("day_count", "一周左右", _T_1219).needs_confirmation
        got = _compute("day_count", "至少3天", _T_1219)
        assert (got.value, got.needs_confirmation) == (3, True)
        got = _compute("day_count", "不超过5天", _T_1219)
        assert (got.value, got.needs_confirmation) == (5, True)

    def test_approx_cn_lai_count_never_pinned(self):
        # 「待十来天」中文约数 → 候选确认，不写死精确值。
        got = _compute("day_count", "十来天", _T_1219)
        assert (got.ok, got.value, got.needs_confirmation) == (True, 10, True)
        got = _compute("day_count", "二十来天", _T_1219)
        assert (got.value, got.needs_confirmation) == (20, True)

    def test_approx_qualifier_forms_confirmed(self):
        got = _compute("day_count", "十天左右", _T_1219)
        assert (got.value, got.needs_confirmation) == (10, True)
        got = _compute("day_count", "十天上下", _T_1219)
        assert (got.value, got.needs_confirmation) == (10, True)
        got = _compute("day_count", "大约5天", _T_1219)
        assert (got.value, got.needs_confirmation) == (5, True)

    def test_zero_or_invalid_rejected(self):
        assert not _compute("day_count", "0天", _T_1219).ok

    @pytest.mark.parametrize("quote,expected", [
        ("9", 9), ("12", 12), ("九", 9), ("三", 3), ("十一", 11),
    ])
    def test_bare_count_quote_ask_answer(self, quote, expected):
        # Ask 天数题裸数字/裸中文数词原话（无单位无修饰）。
        got = _compute("day_count", quote, _T_1219)
        assert (got.ok, got.value, got.needs_confirmation) == (
            True, expected, False)

    @pytest.mark.parametrize("quote", ["", "x", "0", "100", "第九天", "9人"])
    def test_bare_count_non_pure_values_rejected(self, quote):
        # 非纯裸值（带修饰/单位/超位/序数）不按裸数字天数解释。
        got = _compute("day_count", quote, _T_1219)
        assert not got.ok or got.needs_confirmation, (quote, got)

    def test_day_range_structured_and_confirmed(self):
        got = _compute("day_range", "玩3到5天", _T_1219)
        assert (got.value, got.needs_confirmation) == ({"min": 3, "max": 5}, True)

    def test_adjacent_cn_range(self):
        got = _compute("day_range", "两三天", _T_1219)
        assert got.value == {"min": 2, "max": 3}
        # 「三五天」表示相邻数词范围。
        got = _compute("day_range", "三五天", _T_1219)
        assert got.value == {"min": 3, "max": 5}

    def test_reversed_day_range_rejected(self):
        assert not _compute("day_range", "5到3天", _T_1219).ok


# ── 日期区间（date_range） ───────────────────────────────────────────────

class TestDateRange:
    def test_mixed_format_endpoints_preserve_start_order(self):
        for quote in ("2027-01-05到8号", "2027-01-05到1月8日", "2027-01-05到1/8"):
            got = _compute("date_range", quote, _T_1219)
            assert (got.value, got.end) == ("2027-01-05", "2027-01-08")
        assert not _compute("date_range", "2025-01-05到8号", _T_1219).ok
        assert not _compute("date_range", "2027-02-30到8号", _T_1219).ok

    def test_cross_year_range(self):
        got = _compute("date_range", "12月30号到1月2号出发", _T_1219)
        assert (got.value, got.end, got.needs_confirmation) == (
            "2026-12-30", "2027-01-02", False)

    def test_bare_end_resolved_from_start_month(self):
        # 裸日终点以起点月为参照：12-30 到 2日 = 次年 01-02（早于起点日顺延一个月）。
        got = _compute("date_range", "12月30日到2日", _T_1219)
        assert (got.value, got.end) == ("2026-12-30", "2027-01-02")

    def test_cross_year_start_confirms(self):
        got = _compute("date_range", "1月5日到27日", _T_1219)
        assert (got.value, got.end, got.needs_confirmation) == (
            "2027-01-05", "2027-01-27", True)

    def test_explicit_year_endpoints(self):
        got = _compute("date_range", "2026年12月30日到2027年1月2日", _T_1219)
        assert (got.value, got.end) == ("2026-12-30", "2027-01-02")

    def test_reversed_same_month_rejected(self):
        got = _compute("date_range", "12月25日到12月20日", _T_1219)
        assert not got.ok

    def test_reversed_explicit_year_rejected(self):
        got = _compute("date_range", "2026年12月25日到2025年1月1日", _T_1219)
        assert not got.ok

    def test_missing_end_rejected(self):
        assert not _compute("date_range", "12月25日出发", _T_1219).ok

    def test_iso_start_range(self):
        # ISO 起点区间（起点内部「-」不误当区间连接符）。
        got = _compute("date_range", "2026-12-25到2026-12-28出发", _T_1219)
        assert (got.ok, got.value, got.end, got.needs_confirmation) == (
            True, "2026-12-25", "2026-12-28", False)

    def test_iso_start_with_dash_connector(self):
        got = _compute("date_range", "2026-12-25-2026-12-28", _T_1219)
        assert (got.value, got.end) == ("2026-12-25", "2026-12-28")

    def test_iso_start_reversed_rejected(self):
        got = _compute("date_range", "2026-12-28到2026-12-25", _T_1219)
        assert not got.ok

    def test_ymd_start_with_bare_end_still_works(self):
        # connector 从起点 match 之后定位的回归：既有 ymd 起点形态不回退。
        got = _compute("date_range", "2026年12月25日到28日", _T_1219)
        assert (got.value, got.end) == ("2026-12-25", "2026-12-28")

    def test_multiple_date_ranges_rejected_as_ambiguous(self):
        got = _compute(
            "date_range", "12月25日到28日或1月5日到8日", _T_1219)
        assert not got.ok and got.code == "ambiguous_quote"


class TestOtherRangeAmbiguity:
    def test_multiple_day_ranges_rejected_as_ambiguous(self):
        got = _compute("day_range", "3到5天或7到8天", _T_1219)
        assert not got.ok and got.code == "ambiguous_quote"

    def test_multiple_month_spans_rejected_as_ambiguous(self):
        got = _compute("month_span", "3月上旬或4月中旬", _T_1219)
        assert not got.ok and got.code == "ambiguous_quote"


# ── 节日 / 偏移 ──────────────────────────────────────────────────────────

class TestHolidayAndOffset:
    def test_explicit_year_never_falls_back_to_nearest_holiday(self):
        assert _compute("holiday", "2028年元旦", _T_1219).value == "2028-01-01"
        assert _compute("holiday_name", "2028年春节", _T_1219).value == "2028-01-22"
        for quote in ("2026年元旦", "2029年春节", "2028年国庆"):
            assert not _compute("holiday", quote, _T_1219).ok
        got = _compute("holiday", "2027年元旦或2028年元旦", _T_1219)
        assert got.code == "ambiguous_quote"

    def test_holiday_within_table(self):
        got = _compute("holiday", "大年三十出发", _T_1219)
        assert (got.ok, got.value, got.needs_confirmation) == (True, "2027-02-05", False)
        got = _compute("holiday", "五一", _T_0630)
        assert got.value == "2027-05-01"

    def test_holiday_cross_year_needs_confirmation(self):
        # 「跨年」存在 12-31/01-01 两种解释 → 需确认。
        got = _compute("holiday", "跨年那天出发", _T_1219)
        assert (got.value, got.needs_confirmation) == ("2026-12-31", True)

    def test_holiday_name_alias(self):
        got = _compute("holiday_name", "五一", _T_1219)
        assert (got.ok, got.value) == (True, "2027-05-01")

    def test_holiday_outside_table_rejected(self):
        # 静态表不做农历推算：未知节日 fail-closed，交模型 ask。
        assert not _compute("holiday", "端午节出发", _T_1219).ok

    def test_offset_from_plan_date(self):
        got = _compute("relative_offset", "提前一天吧", _T_1219,
                       {"plan_date": "2026-12-30"})
        assert (got.value, got.needs_confirmation) == ("2026-12-29", False)

    def test_offset_from_travel_days(self):
        got = _compute("relative_offset", "推后两天", _T_1219,
                       {"travel_days": 4})
        assert got.value == 6
        got = _compute("relative_offset", "减两天", _T_1219, {"travel_days": 4})
        assert got.value == 2

    def test_offset_uses_field_matching_anchor_when_both_present(self):
        # 生产草稿同时有默认 plan_date 与 travel_days：天数增量不能被日期基准带偏。
        anchor = {"plan_date": "2026-12-30", "travel_days": 3}
        got = _compute("relative_offset", "多玩一天吧", _T_1219, anchor,
                       field="travel_days")
        assert (got.value, got.needs_confirmation) == (4, False)
        got = _compute("relative_offset", "少一天吧", _T_1219, anchor,
                       field="travel_days")
        assert (got.value, got.needs_confirmation) == (2, False)
        got = _compute("relative_offset", "提前一天", _T_1219, anchor,
                       field="plan_date")
        assert (got.value, got.needs_confirmation) == ("2026-12-29", False)
        # 对应基准缺失时不串用另一字段的基准，交候选确认。
        got = _compute("relative_offset", "提前一天", _T_1219,
                       {"travel_days": 3}, field="plan_date")
        assert (got.ok, got.value, got.needs_confirmation) == (True, None, True)
        got = _compute("relative_offset", "多玩一天", _T_1219,
                       {"plan_date": "2026-12-30"}, field="travel_days")
        assert (got.ok, got.value, got.needs_confirmation) == (True, None, True)

    def test_offset_rejects_past_date_and_below_one_day(self):
        got = _compute("relative_offset", "提前两天", _T_1219,
                       {"plan_date": "2026-12-20"}, field="plan_date")
        assert not got.ok and "过去" in got.reason or "早于今天" in got.reason
        got = _compute("relative_offset", "少两天", _T_1219,
                       {"travel_days": 2}, field="travel_days")
        assert not got.ok and "小于 1" in got.reason

    def test_day_count_rejects_relative_offset_expression(self):
        got = _compute("day_count", "多玩一天吧", _T_1219,
                       {"plan_date": "2026-12-30", "travel_days": 3}, field="travel_days")
        assert not got.ok and "relative_offset" in got.reason

    def test_offset_phrase_with_intervening_verb(self):
        # 「往后推两天」「再往后推一天」——方向词后接动词
        # （推/延/挪/移）再接数量的口语形态。
        got = _compute("relative_offset", "往后推两天", _T_1219,
                       {"plan_date": "2026-12-25"})
        assert (got.value, got.needs_confirmation) == ("2026-12-27", False)
        got = _compute("relative_offset", "再往后推一天", _T_1219,
                       {"plan_date": "2026-12-26"})
        assert got.value == "2026-12-27"
        got = _compute("relative_offset", "提前两天吧", _T_1219,
                       {"plan_date": "2026-12-28"})
        assert got.value == "2026-12-26"
        got = _compute("relative_offset", "往后延三天", _T_1219,
                       {"plan_date": "2026-12-25"})
        assert got.value == "2026-12-28"

    def test_offset_without_base_needs_confirmation(self):
        # anchor 缺失：不硬拒（避免无效拒绝循环），走候选确认。
        got = _compute("relative_offset", "提前一天", _T_1219)
        assert (got.ok, got.value, got.needs_confirmation) == (True, None, True)
        got = _compute("relative_offset", "往后推两天", _T_1219)
        assert (got.ok, got.value, got.needs_confirmation) == (True, None, True)

    def test_offset_without_expression_rejected(self):
        got = _compute("relative_offset", "换个日子", _T_1219,
                       {"plan_date": "2026-12-25"})
        assert not got.ok


# ── 词表与结构 ───────────────────────────────────────────────────────────

class TestVocabularyAndStructure:
    def test_time_kinds_closed_vocabulary(self):
        assert set(TIME_KINDS) >= {
            "iso_date", "ymd", "month_day", "bare_day", "relative_day",
            "weekday", "weekend", "month_name", "month_relative", "day_count",
            "day_range", "date_range", "month_span", "holiday", "holiday_name",
        }

    def test_unknown_kind_rejected(self):
        assert not _compute("exact_date", "2027-01-05", _T_1219).ok
        assert not _compute("", "2027-01-05", _T_1219).ok

    def test_empty_quote_rejected(self):
        assert not _compute("month_day", "  ", _T_1219).ok


# ── 多候选表达检测（单值 kind 不取首匹配） ────────────────────────────────

class TestAmbiguousQuote:
    """quote 含多个不同候选表达时返回 ambiguous_quote（稳定 code），不取
    首匹配；同值重复（「三天两晚」）与区间形态（起点+终点）不误报。"""

    def test_two_month_days_rejected_with_code(self):
        got = _compute("month_day", "12月5日不行，12月8日吧", date(2026, 12, 1))
        assert not got.ok and got.code == "ambiguous_quote"

    def test_two_bare_days_rejected(self):
        got = _compute("bare_day", "26号不行，25号吧", _T_1219)
        assert not got.ok and got.code == "ambiguous_quote"

    def test_two_weekdays_rejected(self):
        got = _compute("weekday", "周三还是周四", _T_1219)
        assert not got.ok and got.code == "ambiguous_quote"

    def test_two_holidays_rejected(self):
        got = _compute("holiday", "国庆或五一", _T_1219)
        assert not got.ok and got.code == "ambiguous_quote"

    def test_two_month_relatives_rejected(self):
        got = _compute("month_relative", "这个月还是下个月", _T_1219)
        assert not got.ok and got.code == "ambiguous_quote"

    def test_two_month_ends_rejected(self):
        got = _compute("month_end", "2月底或3月底", _T_1219)
        assert not got.ok and got.code == "ambiguous_quote"

    def test_same_value_repeated_not_ambiguous(self):
        got = _compute("month_day", "12月25日出发，就12月25日", _T_1219)
        assert got.ok and got.value == "2026-12-25"

    def test_three_days_two_nights_single_candidate(self):
        # 「三天两晚」：三天=3、两晚=3，同值不算矛盾。
        got = _compute("day_count", "三天两晚", _T_1219)
        assert (got.ok, got.value, got.needs_confirmation) == (True, 3, False)

    def test_two_day_counts_rejected(self):
        got = _compute("day_count", "3天或5天", _T_1219)
        assert not got.ok and got.code == "ambiguous_quote"

    def test_day_range_expression_rejected_for_day_count(self):
        # 「3到5天」「两三天」是范围：day_count 拒绝并引导 day_range。
        for quote in ("3到5天", "3-5天", "两三天", "三五天"):
            got = _compute("day_count", quote, _T_1219)
            assert not got.ok and "day_range" in got.reason, quote

    def test_cn_numeral_days_still_accepted(self):
        # 「十二天」「二十一天」是数词组合而非相邻数词范围，不误拒。
        got = _compute("day_count", "十二天", _T_1219)
        assert (got.ok, got.value) == (True, 12)
        got = _compute("day_count", "二十一天", _T_1219)
        assert (got.ok, got.value) == (True, 21)

    def test_date_range_quote_allows_second_date(self):
        # 区间形态（起点+连接符+终点）是一个表达：单值 kind 的候选统计
        # 只取起点，date_range 照常解析。
        got = _compute("iso_date", "2026-12-30到2027-01-02", _T_1219)
        assert (got.ok, got.value, got.end) == (
            True, "2026-12-30", "2027-01-02")
        got = _compute("date_range", "12月30号到1月2号出发", _T_1219)
        assert (got.ok, got.value, got.end) == (
            True, "2026-12-30", "2027-01-02")

    def test_day_range_kind_unaffected(self):
        got = _compute("day_range", "3到5天", _T_1219)
        assert (got.ok, got.value, got.needs_confirmation) == (
            True, {"min": 3, "max": 5}, True)


# ── 值一致性比较 ─────────────────────────────────────────────────────────

class TestValueAgrees:
    def test_scalar_date(self):
        computed = _compute("month_day", "12月25日", _T_1219)
        assert value_agrees("2026-12-25", computed, field="plan_date")
        assert not value_agrees("2026-12-26", computed, field="plan_date")

    def test_travel_days_int_and_str(self):
        computed = _compute("day_count", "玩3天", _T_1219)
        assert value_agrees(3, computed, field="travel_days")
        assert value_agrees("3", computed, field="travel_days")
        assert not value_agrees(4, computed, field="travel_days")

    def test_range_shapes(self):
        computed = _compute("date_range", "12月30日到1月2日", _T_1219)
        assert value_agrees("2026-12-30", computed, field="plan_date")
        assert value_agrees(["2026-12-30", "2027-01-02"], computed)
        assert value_agrees({"start": "2026-12-30", "end": "2027-01-02"}, computed)
        assert not value_agrees(["2026-12-30", "2027-01-03"], computed)

    def test_day_range_requires_min_max(self):
        computed = _compute("day_range", "3到5天", _T_1219)
        assert value_agrees({"min": 3, "max": 5}, computed)
        assert not value_agrees(3, computed)

    def test_none_model_value_takes_server(self):
        computed = _compute("day_count", "玩3天", _T_1219)
        assert value_agrees(None, computed)

    def test_computed_value_range_shape(self):
        computed = _compute("date_range", "12月30日到1月2日", _T_1219)
        assert computed_value(computed) == {
            "start": "2026-12-30", "end": "2027-01-02"}
