# -*- coding: utf-8 -*-
"""结构化命题验证流水契约测试（propositions；逐 reason_code 红→绿）。

覆盖：quote 存在性（NFKC+空白折叠、词边界、quote_not_found）、紧邻否定
守卫（闭合多字标记与 ≤2 字符左邻，negated_claim）、时间字段日历重算
（invalid_expression / ambiguous_quote / value_mismatch+server_value /
needs_confirmation 候选）、裸数字证据的字段绑定边界（quote_needs_context）、
非时间字段只验 quote 存在/受控值域/专名证据（语义映射由模型负责）、
conflicting_claim 多通道冲突、withdraw/defer 生命周期（quote 硬校验、
不套否定守卫）、assumptions→inferred（同批占用/既有明确值/暂置状态
不变量）、update_sources 受控来源、provenance、以及写库不变量
（inferred 不覆盖 user_input/deferred、withdraw 需 quote、显式写入清
deferred）。

只测纯领域流水：无网络、无数据库、无模型、无 date.today()。
"""

from datetime import date

import pytest

from Agent.domain.planning_draft.planning import PlanningRequirements
from Agent.domain.planning_draft.propositions import (
    ProposalResult,
    validate_field_updates,
)

_TODAY = date(2026, 12, 19)  # 周六（评估集主锚点）
_TODAY_PASSED = date(2026, 12, 26)  # 12-25 已过的锚点


def _validate(fields=None, *, evidence=("12月25日出发，玩3天",), today=_TODAY,
              current=None, withdraw=None, defer=None, assumptions=None,
              anchor=None, evidence_fields=None, update_sources=None):
    return validate_field_updates(
        evidence_texts=list(evidence),
        evidence_fields=evidence_fields,
        fields=dict(fields or {}),
        withdraw=withdraw, defer=defer, assumptions=assumptions,
        current=current if current is not None else PlanningRequirements(),
        today=today, anchor=anchor, update_sources=update_sources,
    )


def _rejected_reasons(result):
    return {item["field"]: item["reason"] for item in result.rejected}


@pytest.mark.parametrize("source", ["choice_card", "user_input"])
def test_full_interest_list_can_be_confirmed_with_all_names(source):
    old = ["安塞腰鼓", "陕北说书"]
    current = PlanningRequirements().with_update("heritage_interests", old, source)
    quote = "保留安塞腰鼓和陕北说书，再加华州皮影和凤翔泥塑"
    values = old + ["华州皮影", "凤翔泥塑"]
    result = _validate({"heritage_interests": {"value": values, "quote": quote}},
                       evidence=[quote], current=current)
    assert not result.rejected
    assert tuple(result.updates[0]["value"]) == tuple(values)
    assert result.provenance["heritage_interests"] == 0
    assert tuple(current.value_of("heritage_interests")) == tuple(old)


@pytest.mark.parametrize("names, quote, source", [
    (["秦腔", "皮影", "剪纸"], "再加剪纸", "inferred"),
    (["秦腔", "剪纸"], "再加剪纸", "user_input"),
    (["皮影", "秦腔", "剪纸"], "再加剪纸", "user_input"),
    (["秦腔", "皮影", "剪纸", "泥塑"], "再加剪纸", "user_input"),
    (["秦腔", "皮影", "剪纸"], "不要加剪纸", "user_input"),
    (["秦腔", "皮影", "剪纸"], "先加腰鼓，不要剪纸", "user_input"),
    (["秦腔", "皮影"], "再加剪纸", "user_input"),
    (["秦腔", "皮影", "剪纸"], "只留剪纸", "user_input"),
    (["秦腔", "皮影", "剪纸"], "朋友说可以加剪纸，我没同意", "user_input"),
    (["秦腔", "皮影", "剪纸"], "朋友说再加剪纸，我没同意，别改", "user_input"),
    (["秦腔", "皮影", "剪纸"], "朋友说再加剪纸，我没同意，别改。原有项目都保留。", "user_input"),
    (["秦腔", "皮影", "剪纸"], "不要再加剪纸", "user_input"),
    (["秦腔", "皮影", "剪纸", "泥塑"], "再加剪纸，泥塑不考虑", "user_input"),
])
def test_interest_append_must_not_launder_unproven_names(names, quote, source):
    current = PlanningRequirements().with_update("heritage_interests", ["秦腔", "皮影"], source)
    result = _validate({"heritage_interests": {"value": names, "quote": quote}},
                       evidence=[quote], current=current)
    assert result.rejected and not result.updates


def test_explicit_whole_list_replacement_stays_possible():
    current = PlanningRequirements().with_update("heritage_interests", ["秦腔", "皮影"], "user_input")
    result = _validate({"heritage_interests": {"value": ["剪纸"], "quote": "只留剪纸"}},
                       evidence=["只留剪纸"], current=current)
    assert tuple(result.updates[0]["value"]) == ("剪纸",)


def test_interest_append_cannot_borrow_an_earlier_instruction():
    current = PlanningRequirements().with_update("heritage_interests", ["秦腔"], "user_input")
    result = _validate({"heritage_interests": {"value": ["秦腔", "剪纸"], "quote": "再加剪纸"}},
                       evidence=["再加剪纸", "只留皮影"], current=current)
    assert result.rejected and not result.updates


def test_preservation_clause_does_not_replace_evidence_for_the_list():
    current = PlanningRequirements().with_update("heritage_interests", ["秦腔"], "user_input")
    result = _validate({"heritage_interests": {"value": ["秦腔", "剪纸"], "quote": "兴趣新增剪纸"}},
                       evidence=["兴趣新增剪纸。原来的项目都保留。"], current=current)
    assert result.rejected and not result.updates
    assert tuple(current.value_of("heritage_interests")) == ("秦腔",)


# ── quote 存在性 ─────────────────────────────────────────────────────────

def test_scoped_request_is_grounded_and_not_a_permanent_preference():
    text = "2028年3月6日，早上9点到11点，我要试做纸花，来回自己管"
    fields = {"experience_request": {"value": "试做纸花", "quote": "我要试做纸花"},
              "time_windows": {"value": ["1@09:00-11:00"], "quote": "早上9点到11点"},
              "self_arranged": {"value": ["往返"], "quote": "来回自己管"}}
    result = _validate(fields, evidence=(text,))
    assert not result.rejected
    assert {item["field"] for item in result.updates} == set(fields)
    fields["experience_request"]["value"] = "试做剪纸"
    fields["time_windows"]["value"] = ["1@09:30-08:30"]
    fields["self_arranged"]["value"] = ["其他"]
    assert set(_rejected_reasons(_validate(fields, evidence=(text,)))) == set(fields)
    assert not _validate(assumptions={"self_arranged": {"value": ["往返"]}}).updates


def test_parenthesized_year_uses_calendar_validation():
    for year, success in ((2028, True), (2025, False)):
        quote = f"2月29日（{year}年）"
        result = _validate({"plan_date": {"value": f"{year}-02-29", "kind": "ymd",
                                          "quote": quote}}, evidence=(quote,))
        assert bool(result.updates) is success


class TestQuoteExistence:
    def test_quote_must_be_evidence_substring(self):
        result = _validate({
            "plan_date": {"value": "2026-12-25", "quote": "圣诞节出发",
                          "kind": "month_day"},
        })
        assert _rejected_reasons(result)["plan_date"] == "quote_not_found"
        assert result.updates == ()

    def test_quote_substring_hit_accepts_with_provenance(self):
        result = _validate({
            "plan_date": {"value": "2026-12-25", "quote": "12月25日",
                          "kind": "month_day"},
        }, evidence=("先记一下：12月25日出发，玩3天",))
        assert result.updates == (
            {"field": "plan_date", "value": "2026-12-25", "source": "user_input"},)
        assert dict(result.provenance) == {"plan_date": 0}

    def test_quote_found_in_later_evidence_record(self):
        result = _validate({
            "plan_date": {"value": "2026-12-25", "quote": "12月25日",
                          "kind": "month_day"},
        }, evidence=("先看看行程", "那就12月25日出发"))
        assert dict(result.provenance) == {"plan_date": 1}

    def test_quote_fullwidth_and_whitespace_folded(self):
        result = _validate({
            "plan_date": {"value": "2026-12-25", "quote": "１２月２５日",
                          "kind": "month_day"},
        }, evidence=("12 月 25 日出发",))
        assert result.updates and result.rejected == ()

    def test_quote_empty_or_overlong_rejected(self):
        for quote in ("", "   ", "x" * 201):
            result = _validate({
                "plan_date": {"value": "2026-12-25", "quote": quote,
                              "kind": "month_day"},
            })
            assert _rejected_reasons(result)["plan_date"] == "invalid_expression"


# ── 否定紧邻守卫 ─────────────────────────────────────────────────────────

class TestNegationGuard:
    def test_adjacent_negation_rejected(self):
        result = _validate({
            "plan_date": {"value": "2026-12-25", "quote": "12月25日",
                          "kind": "month_day"},
        }, evidence=("不要12月25日出发，换个时间吧",))
        assert _rejected_reasons(result)["plan_date"] == "negated_claim"
        assert result.updates == ()

    @pytest.mark.parametrize("evidence", [
        "不要27号出发", "不用27号出发", "无需27号出发",
    ])
    def test_closed_marker_variants_rejected(self, evidence):
        result = _validate({
            "plan_date": {"value": "2026-12-27", "quote": "27号",
                          "kind": "bare_day"},
        }, evidence=(evidence,))
        assert _rejected_reasons(result)["plan_date"] == "negated_claim"

    @pytest.mark.parametrize("evidence,quote", [
        ("别26号，太赶了", "26号"),
        ("非遗体验为主，26号出发最好", "非遗体验"),
        ("特别想去西安，26号走", "26号"),
        ("非常想去，那就12月25日出发", "非常想去，12月25日"),
    ])
    def test_single_char_words_not_guard_duty(self, evidence, quote):
        value = "2026-12-26" if "26号" in quote else "2026-12-25"
        kind = "bare_day" if "26号" in quote else "month_day"
        if quote == "非遗体验":
            result = _validate({
                "heritage_interests": {"value": ["安塞腰鼓"], "quote": quote},
            }, evidence=(evidence,))
        else:
            result = _validate({
                "plan_date": {"value": value, "quote": quote, "kind": kind},
            }, evidence=(evidence,))
        assert all(item["reason"] != "negated_claim" for item in result.rejected), (
            evidence, quote, result.rejected)

    def test_suffix_negation_is_model_duty_not_guard(self):
        result = _validate({
            "plan_date": {"value": "2026-12-25", "quote": "12月25日",
                          "kind": "month_day"},
        }, evidence=("12月25日？勿提这一天",))
        assert result.rejected == ()

    def test_quote_starting_with_negation_rejected(self):
        result = _validate({
            "plan_date": {"value": "2026-12-25", "quote": "不要12月25日",
                          "kind": "month_day"},
        }, evidence=("不要12月25日，改天吧",))
        assert _rejected_reasons(result)["plan_date"] == "negated_claim"

    def test_negative_in_latest_record_rejects(self):
        result = _validate({
            "plan_date": {"value": "2026-12-25", "quote": "12月25日",
                          "kind": "month_day"},
        }, evidence=("12月25日不错", "后来又说不要12月25日"))
        assert _rejected_reasons(result)["plan_date"] == "negated_claim"

    def test_latest_positive_after_earlier_negation_accepts(self):
        result = _validate({
            "plan_date": {"value": "2026-12-25", "quote": "12月25日",
                          "kind": "month_day"},
        }, evidence=("不要12月25日", "那就12月25日吧"))
        assert result.updates == (
            {"field": "plan_date", "value": "2026-12-25",
             "source": "user_input"},)
        assert dict(result.provenance) == {"plan_date": 1}

    @pytest.mark.parametrize("field,value,quote", [
        ("special_requests", "不要辣", "不要辣"),
        ("special_requests", "不吃辣", "不要辣"),
        ("pace", "relaxed", "不要太赶"),
    ])
    def test_text_preference_leading_negation_allowed(self, field, value, quote):
        result = _validate({field: {"value": value, "quote": quote}},
                           evidence=(quote,))
        assert result.updates == (
            {"field": field, "value": value, "source": "user_input"},)
        assert result.rejected == ()

    def test_non_preference_leading_negation_still_rejected(self):
        result = _validate({
            "travel_mode": {"value": "self_driving", "quote": "不要自驾"},
        }, evidence=("不要自驾",))
        assert _rejected_reasons(result)["travel_mode"] == "negated_claim"

    def test_positive_claim_passes(self):
        result = _validate({
            "plan_date": {"value": "2026-12-25", "quote": "12月25日",
                          "kind": "month_day"},
        }, evidence=("12月25日出发",))
        assert result.updates and result.rejected == ()

    def test_punctuation_break_is_not_guard_duty(self):
        result = _validate({
            "plan_date": {"value": "2026-12-25", "quote": "12月25日",
                          "kind": "month_day"},
        }, evidence=("不要，12月25日出发",))
        assert result.updates and result.rejected == ()

    @pytest.mark.parametrize("evidence,field,prop", [
        ("我们玩13天", "travel_days",
         {"value": 3, "quote": "3天", "kind": "day_count"}),
        ("我们13人", "companion_count", {"value": 3, "quote": "3人"}),
        ("预算13000", "budget_range", {"value": "3000", "quote": "3000"}),
        ("15日", "plan_date", {"value": "2027-01-05", "quote": "5日",
                              "kind": "bare_day"}),
        ("预算2500", "plan_date", {"value": "2027-01-25", "quote": "25",
                                 "kind": "bare_day"}),
        ("11月5日", "plan_date", {"value": "2027-01-05", "quote": "1月5日",
                                 "kind": "month_day"}),
        ("十三天", "travel_days",
         {"value": 3, "quote": "三天", "kind": "day_count"}),
    ])
    def test_quote_cannot_slice_longer_number_or_date(
            self, evidence, field, prop):
        result = _validate({field: prop}, evidence=(evidence,))
        assert _rejected_reasons(result)[field] == "quote_not_found"
        assert result.updates == ()

    def test_open_negation_inside_sentence_is_not_guard_duty(self):
        from Agent.domain.planning_draft.propositions import _negation_hit

        assert not _negation_hit("预算不是5000元", "预算不是5000元", 0)
        assert not _negation_hit("5000元", "预算不是5000元", 4)
        assert not _negation_hit("喜欢皮影戏", "我不喜欢皮影戏", 2)

    def test_ask_bound_negated_answer_cannot_support_positive_claim(self):
        result = _validate(
            {"budget_range": {"value": "3000", "quote": "3000"}},
            evidence=("不要3000",), evidence_fields=("budget_range",))
        assert _rejected_reasons(result)["budget_range"] == "negated_claim"

    @pytest.mark.parametrize("quote", ["不超过5天", "不到5天", "不足5天"])
    def test_qualified_day_count_needs_confirmation_not_negation(self, quote):
        result = _validate({
            "travel_days": {"value": 5, "quote": quote, "kind": "day_count"},
        }, evidence=(f"玩{quote}",))
        assert result.updates == () and result.rejected == ()
        assert result.needs_confirmation == (
            {"field": "travel_days", "candidates": [5]},)


# ── 字段作用域（Ask 答案字段绑定元数据） ─────────────────────────────

class TestFieldScope:
    """quote 命中带字段绑定的 Ask 答案时仅支持同字段命题；自由消息不限。"""

    def test_other_field_answer_is_quote_field_mismatch(self):
        result = _validate({
            "companion_count": {"value": 3, "quote": "3人间"},
        }, evidence=("3人间", "两个人出行"),
            evidence_fields=("special_requests", ""))
        assert _rejected_reasons(result)["companion_count"] == "quote_field_mismatch"
        assert result.updates == ()

    def test_same_field_answer_supports_claim(self):
        result = _validate({
            "companion_count": {"value": 3, "quote": "3人"},
        }, evidence=("3人",), evidence_fields=("companion_count",))
        assert result.updates == (
            {"field": "companion_count", "value": 3, "source": "user_input"},)
        assert dict(result.provenance) == {"companion_count": 0}

    def test_free_message_quote_unrestricted(self):
        result = _validate({
            "departure_location": {"value": "武汉", "quote": "武汉"},
        }, evidence=("武汉",), evidence_fields=("",))
        assert result.updates and result.rejected == ()

    def test_unbound_and_misaligned_bindings_treated_as_free(self):
        # evidence_fields 缺省/长度不足 → 未绑定（不收紧既有调用方）。
        result = _validate({
            "departure_location": {"value": "武汉", "quote": "武汉"},
        }, evidence=("武汉",), evidence_fields=())
        assert result.updates
        result = _validate({
            "departure_location": {"value": "武汉", "quote": "武汉"},
        }, evidence=("武汉", "备用"), evidence_fields=())
        assert result.updates

    def test_action_quote_same_field_scoping(self):
        # withdraw 同样受字段作用域约束。
        result = _validate(withdraw={"companion_count": {"quote": "不要3人了", "expected_value": None}},
                           evidence=("不要3人了",),
                           evidence_fields=("special_requests",))
        assert _rejected_reasons(result)["companion_count"] == "quote_field_mismatch"
        result = _validate(withdraw={"companion_count": {"quote": "不要3人了", "expected_value": None}},
                           evidence=("3人间", "不要3人了，改两个人"),
                           evidence_fields=("", "companion_count"))
        assert result.withdrawals == ({"field": "companion_count",
                                       "evidence_index": 1},)

    def test_later_ask_answer_supersedes_older_quote(self):
        evidence = ("从西安出发", "西安市")
        fields = ("", "departure_location")
        stale = _validate({
            "departure_location": {"value": "西安", "quote": "从西安出发"},
        }, evidence=evidence, evidence_fields=fields)
        assert _rejected_reasons(stale)["departure_location"] == "quote_superseded"
        assert stale.updates == ()
        latest = _validate({
            "departure_location": {"value": "西安市", "quote": "西安市"},
        }, evidence=evidence, evidence_fields=fields)
        assert latest.updates == (
            {"field": "departure_location", "value": "西安市",
             "source": "user_input"},)
        stale_withdraw = _validate(
            withdraw={"departure_location": {"quote": "从西安出发", "expected_value": None}},
            evidence=evidence, evidence_fields=fields)
        assert _rejected_reasons(stale_withdraw)[
            "departure_location"] == "quote_superseded"
        assert stale_withdraw.withdrawals == ()

    def test_compatible_hit_wins_over_foreign_hit(self):
        # 同 quote 同时命中自由消息与他题答案：以自由消息命中为准（放行）。
        result = _validate({
            "companion_count": {"value": 3, "quote": "3"},
        }, evidence=("3", "3人间"), evidence_fields=("", "special_requests"))
        assert result.updates == (
            {"field": "companion_count", "value": 3, "source": "user_input"},)
        assert dict(result.provenance) == {"companion_count": 0}


# ── Ask 裸数字原话（字段绑定 + 上下文边界） ─────────────────────────────

class TestBareCountQuote:
    """裸数字/裸中文数词只有绑定到本字段的 Ask 答案才可作时间命题证据；
    自由消息中的裸数字指代不明（人数/预算/日期都可能），一律拒绝。"""

    def test_bare_digit_quote_with_bound_ask_answer(self):
        result = _validate({
            "travel_days": {"value": 9, "quote": "9", "kind": "day_count"},
        }, evidence=("9",), evidence_fields=("travel_days",))
        assert result.updates == (
            {"field": "travel_days", "value": 9, "source": "user_input"},)

    def test_bare_chinese_numeral_quote_with_bound_ask_answer(self):
        result = _validate({
            "travel_days": {"value": 3, "quote": "三", "kind": "day_count"},
        }, evidence=("三",), evidence_fields=("travel_days",))
        assert result.updates == (
            {"field": "travel_days", "value": 3, "source": "user_input"},)

    def test_bare_digit_from_free_message_rejected(self):
        result = _validate({
            "travel_days": {"value": 3, "quote": "3", "kind": "day_count"},
        }, evidence=("我们3个人，预算2500",))
        assert _rejected_reasons(result)["travel_days"] == "quote_needs_context"
        assert result.updates == ()

    def test_bare_chinese_numeral_from_free_message_rejected(self):
        result = _validate({
            "travel_days": {"value": 3, "quote": "三", "kind": "day_count"},
        }, evidence=("三人同行",))
        assert _rejected_reasons(result)["travel_days"] == "quote_needs_context"

    def test_bare_number_from_unbound_answer_rejected(self):
        # 兼容降级路径（渲染文本解析，field 未绑定）与自由消息同口径：
        # 无字段绑定的裸数字不作为时间命题证据。
        result = _validate({
            "travel_days": {"value": 9, "quote": "9", "kind": "day_count"},
        }, evidence=("这次想玩几天？回答：9",))
        assert _rejected_reasons(result)["travel_days"] == "quote_needs_context"

    def test_bare_day_number_from_free_message_rejected(self):
        result = _validate({
            "plan_date": {"value": "2027-01-25", "quote": "25",
                          "kind": "bare_day"},
        }, evidence=("25号出发就行",), today=date(2027, 1, 5))
        assert _rejected_reasons(result)["plan_date"] == "quote_needs_context"

    def test_contextual_quote_from_free_message_still_accepted(self):
        # 带单位/上下文的引用不受裸数字守卫影响。
        result = _validate({
            "travel_days": {"value": 3, "quote": "玩3天", "kind": "day_count"},
        }, evidence=("我们3个人，玩3天",))
        assert result.updates and result.rejected == ()


# ── 时间字段日历重算 ─────────────────────────────────────────────────────

class TestTimeRecompute:
    def test_value_mismatch_returns_server_value(self):
        # 用户说「明天出发」→ 服务端重算 12-20；模型报 12-25 → 拒绝。
        result = _validate({
            "plan_date": {"value": "2026-12-25", "quote": "明天",
                          "kind": "relative_day"},
        }, evidence=("明天出发",))
        entry = result.rejected[0]
        assert entry["reason"] == "value_mismatch"
        assert entry["server_value"] == "2026-12-20"
        assert result.updates == ()

    def test_corrected_value_resubmit_accepted(self):
        result = _validate({
            "plan_date": {"value": "2026-12-20", "quote": "明天",
                          "kind": "relative_day"},
        }, evidence=("明天出发",))
        assert result.updates == (
            {"field": "plan_date", "value": "2026-12-20", "source": "user_input"},)

    def test_needs_confirmation_not_written_with_candidates(self):
        # 「12月25日」今年已过 → 需确认（不静默跳年），候选给下一年。
        result = _validate({
            "plan_date": {"value": "2027-12-25", "quote": "12月25日",
                          "kind": "month_day"},
        }, evidence=("12月25日出发",), today=_TODAY_PASSED)
        assert result.updates == ()
        assert result.needs_confirmation == (
            {"field": "plan_date", "candidates": ["2027-12-25"]},)

    def test_generic_weekend_needs_confirmation_candidates(self):
        result = _validate({
            "plan_date": {"value": "2026-12-19", "quote": "找个周末出发",
                          "kind": "weekend"},
        }, evidence=("找个周末出发",))
        assert result.updates == ()
        (item,) = result.needs_confirmation
        assert item["field"] == "plan_date"
        assert item["candidates"] == ["2026-12-19", "2026-12-20"]

    def test_invalid_expression_on_unparseable_quote(self):
        result = _validate({
            "plan_date": {"value": "2026-12-25", "quote": "随便哪天都行",
                          "kind": "month_day"},
        }, evidence=("随便哪天都行",))
        assert _rejected_reasons(result)["plan_date"] == "invalid_expression"

    def test_time_field_requires_kind(self):
        result = _validate({
            "plan_date": {"value": "2026-12-25", "quote": "12月25日"},
        })
        assert _rejected_reasons(result)["plan_date"] == "invalid_expression"

    def test_unknown_kind_rejected(self):
        result = _validate({
            "plan_date": {"value": "2026-12-25", "quote": "12月25日",
                          "kind": "exact_date"},
        })
        assert _rejected_reasons(result)["plan_date"] == "invalid_expression"

    def test_travel_days_count_verified(self):
        result = _validate({
            "travel_days": {"value": 3, "quote": "玩3天", "kind": "day_count"},
        })
        assert result.updates == (
            {"field": "travel_days", "value": 3, "source": "user_input"},)

    def test_travel_days_mismatch_rejected(self):
        result = _validate({
            "travel_days": {"value": 5, "quote": "玩3天", "kind": "day_count"},
        })
        entry = result.rejected[0]
        assert entry["reason"] == "value_mismatch" and entry["server_value"] == 3

    def test_day_range_never_written(self):
        # 「3到5天」是范围形态：needs_confirmation，不得写死单值。
        result = _validate({
            "travel_days": {"value": 3, "quote": "3到5天", "kind": "day_range"},
        }, evidence=("玩3到5天",))
        assert result.updates == ()
        (item,) = result.needs_confirmation
        assert item["candidates"] == [{"min": 3, "max": 5}]

    def test_bare_day_uses_draft_plan_date_month_anchor(self):
        current = PlanningRequirements(
            {"plan_date": {"value": "2026-12-25", "source": "user_input"}})
        result = _validate({
            "plan_date": {"value": "2026-12-27", "quote": "27号出发",
                          "kind": "bare_day"},
        }, evidence=("27号出发",), current=current)
        assert result.updates and result.rejected == ()

    def test_bare_day_mismatch_against_draft_month(self):
        current = PlanningRequirements(
            {"plan_date": {"value": "2026-12-25", "source": "user_input"}})
        result = _validate({
            "plan_date": {"value": "2027-01-27", "quote": "27号出发",
                          "kind": "bare_day"},
        }, evidence=("27号出发",), current=current)
        entry = result.rejected[0]
        assert entry["reason"] == "value_mismatch"
        assert entry["server_value"] == "2026-12-27"

    def test_offset_phrase_against_draft_plan_date(self):
        # 评估集 S-091：「往后推两天」——草稿 12-25 +2 = 12-27（口语方向词
        # 后接动词形态按基准日期偏移）。
        current = PlanningRequirements(
            {"plan_date": {"value": "2026-12-25", "source": "user_input"}})
        result = _validate({
            "plan_date": {"value": "2026-12-27", "quote": "往后推两天",
                          "kind": "relative_offset"},
        }, evidence=("往后推两天",), current=current)
        assert result.updates == (
            {"field": "plan_date", "value": "2026-12-27",
             "source": "user_input"},)
        assert result.rejected == () and result.needs_confirmation == ()

    def test_offset_without_draft_anchor_needs_confirmation(self):
        # anchor 缺失：偏移基准待定 → 不硬拒（无效拒绝循环），交模型 ask。
        result = _validate({
            "plan_date": {"value": "2026-12-20", "quote": "提前一天",
                          "kind": "relative_offset"},
        }, evidence=("提前一天吧",))
        assert result.updates == () and result.rejected == ()
        (item,) = result.needs_confirmation
        assert item["field"] == "plan_date"

    def test_offset_travel_days_uses_days_anchor_not_plan_date(self):
        # 生产草稿同时有 plan_date 与 travel_days：3 天说「多玩一天」应为 4 天。
        current = PlanningRequirements(
            {"plan_date": {"value": "2026-12-25", "source": "user_input"},
             "travel_days": {"value": 3, "source": "user_input"}})
        result = _validate({
            "travel_days": {"value": 4, "quote": "多玩一天吧",
                            "kind": "relative_offset"},
        }, evidence=("多玩一天吧",), current=current)
        assert result.updates == (
            {"field": "travel_days", "value": 4, "source": "user_input"},)
        assert result.rejected == () and result.needs_confirmation == ()

    def test_day_count_relative_expression_rejected_with_guidance(self):
        current = PlanningRequirements(
            {"plan_date": {"value": "2026-12-25", "source": "user_input"},
             "travel_days": {"value": 3, "source": "user_input"}})
        result = _validate({
            "travel_days": {"value": 4, "quote": "多玩一天吧", "kind": "day_count"},
        }, evidence=("多玩一天吧",), current=current)
        assert result.updates == ()
        entry = result.rejected[0]
        assert entry["reason"] == "invalid_expression"
        assert "relative_offset" in entry["message"]

    def test_bare_digit_tone_particle_quote(self):
        # 评估集 S-092：候选确认语境「25吧」→ 12-25（裸数字 + 语气助词）。
        result = _validate({
            "plan_date": {"value": "2026-12-25", "quote": "25吧",
                          "kind": "bare_day"},
        }, evidence=("25吧",))
        assert result.updates == (
            {"field": "plan_date", "value": "2026-12-25",
             "source": "user_input"},)

    def test_month_relative_needs_confirmation_candidates(self):
        # 评估集 S-079：「改成下个月吧」→ 该月首日候选，需确认不写死。
        result = _validate({
            "plan_date": {"value": "2027-01-01", "quote": "下个月",
                          "kind": "month_relative"},
        }, evidence=("改成下个月吧",))
        assert result.updates == ()
        (item,) = result.needs_confirmation
        assert item["field"] == "plan_date"
        assert item["candidates"] == ["2027-01-01"]

    def test_month_relative_past_month_rejected(self):
        # 「上个月」已过去：fail-closed，不产生任何候选/写入。
        result = _validate({
            "plan_date": {"value": "2026-11-01", "quote": "上个月",
                          "kind": "month_relative"},
        }, evidence=("上个月吧",))
        assert _rejected_reasons(result)["plan_date"] == "invalid_expression"
        assert result.updates == () and result.needs_confirmation == ()

    def test_month_end_needs_confirmation_single_candidate(self):
        result = _validate({
            "plan_date": {"value": "2027-02-28", "quote": "2月底",
                          "kind": "month_end"},
        }, evidence=("2月底出发",))
        assert result.updates == () and result.rejected == ()
        assert result.needs_confirmation == (
            {"field": "plan_date", "candidates": ["2027-02-28"]},)

    def test_two_month_ends_rejected_as_ambiguous(self):
        result = _validate({
            "plan_date": {"value": "2027-02-28", "quote": "2月底或3月底",
                          "kind": "month_end"},
        }, evidence=("2月底或3月底",))
        assert _rejected_reasons(result)["plan_date"] == "ambiguous_quote"
        assert result.updates == () and result.needs_confirmation == ()

    def test_approx_day_count_needs_confirmation(self):
        # 评估集 S-047：「待十来天」约数 → 候选确认，不写死精确值。
        result = _validate({
            "travel_days": {"value": 10, "quote": "十来天",
                            "kind": "day_count"},
        }, evidence=("待十来天",))
        assert result.updates == () and result.rejected == ()
        (item,) = result.needs_confirmation
        assert item["field"] == "travel_days"
        assert item["candidates"] == [10]


# ── 非时间字段（无字面校验） ─────────────────────────────────────────────

class TestNonTimeFields:
    def test_semantic_mapping_without_literal_value(self):
        # 值「relaxed」不出现在原话中：非时间字段不要求 quote 包含 value 字面量。
        result = _validate({
            "pace": {"value": "relaxed", "quote": "节奏随意点，别太赶"},
        }, evidence=("节奏随意点，别太赶",))
        assert result.updates == (
            {"field": "pace", "value": "relaxed", "source": "user_input"},)
        assert dict(result.provenance) == {"pace": 0}

    def test_enum_value_within_controlled_vocabulary(self):
        result = _validate({
            "travel_mode": {"value": "self_driving", "quote": "自驾去吧"},
        }, evidence=("自驾去吧",))
        assert result.updates and result.rejected == ()

    def test_out_of_vocabulary_value_rejected(self):
        result = _validate({
            "travel_mode": {"value": "camel", "quote": "骑骆驼去"},
        }, evidence=("骑骆驼去",))
        assert _rejected_reasons(result)["travel_mode"] == "invalid_value"

    def test_integer_string_coerced_for_numeric_field(self):
        # 机械类型归一：精确数字串 → int（不剥单位、不猜区间）。
        result = _validate({
            "travel_days": {"value": "3", "quote": "玩3天", "kind": "day_count"},
        })
        assert result.updates == (
            {"field": "travel_days", "value": 3, "source": "user_input"},)

    def test_numeric_field_out_of_range_rejected(self):
        result = _validate({
            "travel_days": {"value": 30, "quote": "玩30天", "kind": "day_count"},
        })
        assert _rejected_reasons(result)["travel_days"] == "invalid_value"

    def test_unknown_field_rejected(self):
        result = _validate({
            "departure_place": {"value": "西安", "quote": "从西安出发"},
        })
        assert _rejected_reasons(result)["departure_place"] == "invalid_field"


# ── 非时间字段的语义边界 ─────────────────────────────────────────────────

class TestNonTimeEvidenceResponsibility:
    """非时间字段只验 quote 存在性、受控值域、字段作用域与专名证据；
    同义表达/字段语义映射不做服务端字面校验（由模型负责）。"""

    def test_colloquial_mapping_is_not_rejected_by_wordlist(self):
        cases = [
            ("pace", "relaxed", "节奏慢一点"),
            ("interests", ["photography"], "想多拍点照片"),
            ("special_requests", "有老人同行，少走路", "带老人，腿脚不方便"),
            ("departure_location", "西安", "从西安出发"),
        ]
        for field, value, quote in cases:
            result = _validate({field: {"value": value, "quote": quote}},
                               evidence=(quote,))
            assert result.updates and result.rejected == (), (
                field, value, quote, result.rejected)

    def test_heritage_interests_items_must_appear_in_quote(self):
        ok = _validate({
            "heritage_interests": {"value": ["皮影戏", "秦腔"],
                                   "quote": "主要想看皮影戏和秦腔"},
        }, evidence=("主要想看皮影戏和秦腔",))
        assert ok.updates and ok.rejected == ()
        partial = _validate({
            "heritage_interests": {"value": ["皮影戏", "秦腔"],
                                   "quote": "皮影戏"},
        }, evidence=("主要想看皮影戏",))
        assert _rejected_reasons(partial)["heritage_interests"] == "quote_not_relevant"


# ── 时间证据边界：多表达/区间/裸数字 ─────────────────────────────────────

class TestAmbiguousTimeQuote:
    """单值时间 kind 的 quote 含多个不同候选表达时不取首匹配：
    拒绝并提示只引用表达目标值的片段。"""

    def test_two_dates_rejected_with_stable_reason(self):
        result = _validate({
            "plan_date": {"value": "2027-01-02", "quote": "12月30日，改成1月2日",
                          "kind": "month_day"},
        }, evidence=("12月30日，改成1月2日出发",), today=date(2026, 12, 19))
        entry = result.rejected[0]
        assert entry["reason"] == "ambiguous_quote"
        assert result.updates == () and result.needs_confirmation == ()

    def test_two_bare_days_rejected(self):
        result = _validate({
            "plan_date": {"value": "2026-12-25", "quote": "26号不行，25号吧",
                          "kind": "bare_day"},
        }, evidence=("26号不行，25号吧",), today=date(2026, 12, 19))
        assert _rejected_reasons(result)["plan_date"] == "ambiguous_quote"

    def test_two_day_counts_rejected(self):
        result = _validate({
            "travel_days": {"value": 5, "quote": "3天或5天", "kind": "day_count"},
        }, evidence=("玩3天或5天都行",))
        assert _rejected_reasons(result)["travel_days"] == "ambiguous_quote"

    def test_same_value_twice_is_not_ambiguous(self):
        result = _validate({
            "travel_days": {"value": 3, "quote": "三天两晚", "kind": "day_count"},
        }, evidence=("三天两晚吧",))
        assert result.updates == (
            {"field": "travel_days", "value": 3, "source": "user_input"},)

    def test_day_range_expression_rejected_for_day_count(self):
        # 「3到5天」是范围形态：day_count 不得吞成区间尾值。
        result = _validate({
            "travel_days": {"value": 5, "quote": "3到5天", "kind": "day_count"},
        }, evidence=("玩3到5天",))
        entry = result.rejected[0]
        assert entry["reason"] == "invalid_expression"
        assert "day_range" in entry["message"]

    def test_adjacent_cn_range_rejected_for_day_count(self):
        result = _validate({
            "travel_days": {"value": 3, "quote": "两三天", "kind": "day_count"},
        }, evidence=("玩两三天",))
        assert "day_range" in result.rejected[0]["message"]

    def test_day_range_kind_still_offers_candidates(self):
        result = _validate({
            "travel_days": {"value": 3, "quote": "3到5天",
                            "kind": "day_range"},
        }, evidence=("玩3到5天",))
        assert result.updates == () and result.rejected == ()
        (item,) = result.needs_confirmation
        assert item["candidates"] == [{"min": 3, "max": 5}]


# ── 多通道冲突 ───────────────────────────────────────────────────────────

class TestChannelConflicts:
    def test_fields_and_withdraw_same_field(self):
        result = _validate(
            {"plan_date": {"value": "2026-12-25", "quote": "12月25日",
                           "kind": "month_day"}},
            withdraw={"plan_date": {"quote": "12月25日", "expected_value": None}},
        )
        assert _rejected_reasons(result)["plan_date"] == "conflicting_claim"
        assert len(result.rejected) == 1
        assert result.updates == () and result.withdrawals == ()

    def test_fields_and_defer_same_field(self):
        result = _validate(
            {"departure_location": {"value": "西安", "quote": "从西安出发"}},
            defer={"departure_location": {"quote": "从西安出发", "expected_value": None}},
        )
        assert _rejected_reasons(result)["departure_location"] == "conflicting_claim"

    def test_withdraw_and_defer_same_field(self):
        result = _validate(
            withdraw={"departure_location": {"quote": "出发地先不要了", "expected_value": None}},
            defer={"departure_location": {"quote": "出发地先不定", "expected_value": "西安"}},
        )
        assert _rejected_reasons(result)["departure_location"] == "conflicting_claim"
        assert result.withdrawals == () and result.deferrals == ()


# ── withdraw / defer 生命周期 ────────────────────────────────────────────

class TestWithdrawAndDefer:
    def test_withdraw_requires_quote_hit(self):
        result = _validate(withdraw={"plan_date": {"quote": "日期作废", "expected_value": None}},
                           evidence=("12月25日出发",))
        assert _rejected_reasons(result)["plan_date"] == "quote_not_found"
        assert result.withdrawals == ()

    def test_withdraw_with_quote_hit(self):
        current = PlanningRequirements(
            {"plan_date": {"value": "2026-12-25", "source": "user_input"}})
        result = _validate(withdraw={"plan_date": {"quote": "日期先不要了", "expected_value": "2026-12-25"}},
                           evidence=("12月25日出发", "日期先不要了，再想想"),
                           current=current)
        assert result.withdrawals == ({"field": "plan_date", "evidence_index": 1},)
        assert result.updates == ()

    def test_withdraw_quote_containing_negation_passes(self):
        # 撤销本身即否定语义：不套否定守卫（「不要12月25日了」是合法撤回）。
        current = PlanningRequirements(
            {"plan_date": {"value": "2026-12-25", "source": "user_input"}})
        result = _validate(withdraw={"plan_date": {"quote": "不要12月25日了", "expected_value": "2026-12-25"}},
                           evidence=("不要12月25日了，再看看",), current=current)
        assert result.withdrawals and result.rejected == ()

    def test_withdraw_applied_clears_any_source(self):
        current = PlanningRequirements({
            "plan_date": {"value": "2026-12-25", "source": "default"}})
        result = _validate(withdraw={"plan_date": {"quote": "日期先不要了", "expected_value": "2026-12-25"}},
                           evidence=("日期先不要了",), current=current)
        (action,) = result.withdrawals
        cleared = current.with_field_cleared(action["field"])
        assert cleared.value_of("plan_date") is None
        assert "plan_date" not in cleared.as_storage_dict()

    def test_defer_requires_quote_hit(self):
        result = _validate(defer={"departure_location": {"quote": "先不定出发地", "expected_value": None}},
                           evidence=("12月25日出发",))
        assert _rejected_reasons(result)["departure_location"] == "quote_not_found"

    def test_defer_with_quote_hit_and_application(self):
        current = PlanningRequirements(
            {"departure_location": {"value": "西安", "source": "user_input"}})
        result = _validate(defer={"departure_location": {"quote": "出发地先不定", "expected_value": "西安"}},
                           evidence=("出发地先不定，先规划每天玩什么",),
                           current=current)
        assert result.deferrals == ({"field": "departure_location",
                                     "evidence_index": 0},)
        deferred = current.with_deferred(result.deferrals[0]["field"])
        assert deferred.deferred == frozenset({"departure_location"})
        assert deferred.value_of("departure_location") is None

    @pytest.mark.parametrize("action", ["withdraw", "defer"])
    def test_action_requires_bound_evidence_and_current_target(self, action):
        current = PlanningRequirements({
            "departure_location": {"value": "西安", "source": "user_input"},
            "plan_date": {"value": "2026-12-25", "source": "user_input"}})

        def submit(text, claim, binding=""):
            return _validate(evidence=(text,), evidence_fields=(binding,), current=current,
                             **{action: {"departure_location": claim}})

        text = "先不定从哪里走" if action == "defer" else "之前说从哪儿走的那条作废"
        claim = {"quote": text, "expected_value": "西安"}
        valid = submit(text, claim)
        applied = valid.withdrawals if action == "withdraw" else valid.deferrals
        assert applied == ({"field": "departure_location", "evidence_index": 0},)
        assert not valid.rejected

        for result, reason in (
            (submit("出发日期先不定", "出发日期先不定"), "invalid_action"),
            (submit(text, {"quote": text}), "invalid_action"),
            (submit(text, claim, "plan_date"), "quote_field_mismatch"),
            (submit("出发日期先不定", dict(claim, quote="出发日期先不定",
                                       expected_value="2026-12-25")), "action_target_changed"),
            (submit(text, dict(claim, expected_value=None)), "action_target_changed"),
            (submit(text, dict(claim, quote="西安")), "quote_not_found"),
        ):
            assert _rejected_reasons(result)["departure_location"] == reason
            assert not result.withdrawals and not result.deferrals

    def test_batch_actions_compare_each_target_independently(self):
        current = PlanningRequirements({
            "travel_days": {"value": 4, "source": "choice_card"},
            "interests": {"value": ("photography",), "source": "choice_card"}})
        result = _validate(
            withdraw={"travel_days": {"quote": "原来的时长作废", "expected_value": 3},
                      "interests": {"quote": "拍照取消", "expected_value": ["photography"]}},
            evidence=("原来的时长作废，拍照取消",), current=current)
        assert _rejected_reasons(result) == {"travel_days": "action_target_changed"}
        assert result.withdrawals == ({"field": "interests", "evidence_index": 0},)

    def test_deferred_field_blocks_inferred_writes(self):
        current = PlanningRequirements(
            {"departure_location": {"value": "西安", "source": "user_input"}}
        ).with_deferred("departure_location")
        result = _validate(assumptions={
            "departure_location": {"value": "咸阳", "basis": "model_assumption"},
        }, current=current)
        assert _rejected_reasons(result)["departure_location"] == "deferred_locked"
        assert result.updates == ()


class TestUpdateSources:
    """``update_sources``：Ask 自动写入区分点选/自由输入；仅允许受控
    用户来源，缺省保持 ``user_input``（工具审计入口不传）。"""

    def test_choice_card_source_is_kept(self):
        result = _validate({
            "travel_mode": {"value": "self_driving", "quote": "自驾"},
        }, evidence=("自驾",), evidence_fields=("travel_mode",),
            update_sources={"travel_mode": "choice_card"})
        assert result.updates == (
            {"field": "travel_mode", "value": "self_driving",
             "source": "choice_card"},)

    def test_invalid_source_rejected(self):
        with pytest.raises(ValueError):
            _validate({
                "travel_mode": {"value": "self_driving", "quote": "自驾"},
            }, evidence=("自驾",), evidence_fields=("travel_mode",),
                update_sources={"travel_mode": "inferred"})

    def test_default_source_is_user_input(self):
        result = _validate({
            "travel_mode": {"value": "self_driving", "quote": "自驾"},
        }, evidence=("自驾",), evidence_fields=("travel_mode",))
        assert result.updates[0]["source"] == "user_input"


# ── assumptions（显式推断） ──────────────────────────────────────────────

class TestAssumptions:
    def test_assumption_becomes_inferred_with_basis(self):
        result = _validate(
            assumptions={"travel_days": {"value": 4, "basis": "model_assumption"}},
            evidence=("帮我安排陕西行程",),
        )
        assert result.updates == (
            {"field": "travel_days", "value": 4, "source": "inferred",
             "basis": "model_assumption"},)

    def test_unknown_basis_falls_back_to_model_assumption(self):
        result = _validate(
            assumptions={"travel_days": {"value": 4, "basis": "guess"}},
            evidence=("帮我安排陕西行程",),
        )
        assert result.updates[0]["basis"] == "model_assumption"

    def test_assumption_conflicting_with_same_batch_fields_rejected(self):
        result = _validate(
            {"plan_date": {"value": "2026-12-25", "quote": "12月25日",
                           "kind": "month_day"}},
            assumptions={"plan_date": {"value": "2026-12-26"}},
        )
        assert result.updates == (
            {"field": "plan_date", "value": "2026-12-25", "source": "user_input"},)
        assert _rejected_reasons(result)["plan_date"] == "conflicting_claim"

    def test_assumption_conflicting_with_user_value_rejected(self):
        current = PlanningRequirements(
            {"budget_range": {"value": "3000元", "source": "user_input"}})
        result = _validate(assumptions={
            "budget_range": {"value": "5000元"},
        }, current=current)
        assert _rejected_reasons(result)["budget_range"] == "assumption_conflict"
        assert result.updates == ()

    def test_assumption_matching_user_value_is_idempotent(self):
        current = PlanningRequirements(
            {"budget_range": {"value": "3000元", "source": "user_input"}})
        result = _validate(assumptions={
            "budget_range": {"value": "3000元"},
        }, current=current)
        assert result.updates == () and result.rejected == ()

    def test_assumption_invalid_value_rejected(self):
        result = _validate(assumptions={"travel_days": {"value": "很多"}})
        assert _rejected_reasons(result)["travel_days"] == "invalid_value"

    def test_assumption_past_date_rejected(self):
        result = _validate(
            assumptions={"plan_date": {"value": "2020-01-01"}},
            evidence=("随便安排",), today=date(2026, 12, 29),
        )
        assert _rejected_reasons(result)["plan_date"] == "invalid_value"
        assert result.updates == ()

    def test_assumption_conflicting_with_same_batch_withdraw_rejected(self):
        result = _validate(
            {}, withdraw={"departure_location": {"quote": "出发地先不定", "expected_value": None}},
            assumptions={"departure_location": {"value": "西安"}},
            evidence=("出发地先不定",),
        )
        assert _rejected_reasons(result)["departure_location"] == "conflicting_claim"
        assert result.withdrawals == ({"field": "departure_location", "evidence_index": 0},)

    def test_assumption_records_low_source_with_audit_basis(self):
        result = _validate(
            assumptions={"departure_location": {"value": "西安"}},
            evidence=("帮我安排一下",),
        )
        assert result.updates == (
            {"field": "departure_location", "value": "西安",
             "source": "inferred", "basis": "model_assumption"},)
        assert result.rejected == ()

    def test_missing_offset_anchor_has_actionable_candidate(self):
        result = _validate({
            "travel_days": {"value": 4, "quote": "多玩一天",
                            "kind": "relative_offset"},
        }, evidence=("多玩一天",))
        assert result.updates == ()
        item = result.needs_confirmation[0]
        assert item["candidates"] == []
        assert "缺少偏移基准" in item["reason"]


# ── 多字段流水与写库不变量 ───────────────────────────────────────────────

class TestPipelineAndInvariants:
    def test_multi_field_accept(self):
        result = _validate(
            {
                "plan_date": {"value": "2026-12-25", "quote": "12月25日",
                              "kind": "month_day"},
                "travel_days": {"value": 3, "quote": "玩3天", "kind": "day_count"},
                "departure_location": {"value": "咸阳", "quote": "咸阳"},
            },
            evidence=("12月25日出发，玩3天，从咸阳出发",),
        )
        assert result.rejected == () and result.needs_confirmation == ()
        assert {u["field"] for u in result.updates} == {
            "plan_date", "travel_days", "departure_location"}
        assert all(u["source"] == "user_input" for u in result.updates)
        assert dict(result.provenance) == {
            "plan_date": 0, "travel_days": 0, "departure_location": 0}

    def test_inferred_never_overrides_user_input_on_apply(self):
        current = PlanningRequirements(
            {"travel_days": {"value": 3, "source": "user_input"}})
        result = _validate(assumptions={
            "travel_days": {"value": 4, "basis": "model_assumption"},
        }, current=current)
        applied = current
        for update in result.updates:
            applied = applied.with_update(
                update["field"], update["value"], update["source"],
                update.get("basis"))
        assert applied.value_of("travel_days") == 3
        assert applied.source_of("travel_days") == "user_input"

    def test_explicit_write_removes_deferred(self):
        current = PlanningRequirements().with_deferred("plan_date")
        result = _validate({
            "plan_date": {"value": "2026-12-25", "quote": "12月25日",
                          "kind": "month_day"},
        }, current=current)
        assert result.updates
        applied = current
        for update in result.updates:
            applied = applied.with_update(
                update["field"], update["value"], update["source"])
        assert applied.deferred == frozenset()
        assert applied.value_of("plan_date") == "2026-12-25"

    def test_rejected_field_writes_nothing(self):
        current = PlanningRequirements()
        result = _validate({
            "plan_date": {"value": "2026-12-25", "quote": "不存在的引用",
                          "kind": "month_day"},
        }, current=current)
        assert result.updates == ()
        assert result.needs_confirmation == ()
        assert result.rejected

    def test_result_is_frozen_value_object(self):
        result = _validate()
        assert isinstance(result, ProposalResult)
        with pytest.raises(Exception):
            result.updates = ()


def test_destination_must_be_grounded_and_survives_unrelated_changes():
    text = "从汉中去安康看龙舟"
    result = _validate({"destination": {"value": "安康", "quote": "去安康"}},
                       evidence=(text,))
    assert not result.rejected and result.updates[0]["value"] == "安康"
    bad = _validate({"destination": {"value": "西安", "quote": "看龙舟"}},
                    evidence=(text,))
    assert _rejected_reasons(bad)["destination"] == "quote_not_relevant"
    req = PlanningRequirements().with_update("destination", "安康", "user_input")
    changed = req.with_update("companion_count", 2, "user_input")
    assert changed.value_of("destination") == "安康"
    assert changed.with_deferred("destination").value_of("destination") is None
