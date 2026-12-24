# -*- coding: utf-8 -*-
"""多问题批量交互契约。

锁定：
1. ``questions[]`` 字段冻结（``id/prompt/options/multi_select/allow_free_text
 /field``）；未知字段/缺 id/空正文/重复 id/超每批上限 → 整批拒绝；
2. 单题兼容：``questions`` 为空时合成 ``q1``（旧单题现场），**不是**默认作答；
3. ``answer`` 与 ``answers`` 只能取一（互斥）；数量不符/未知 id/重复 id/
 空答案 → 整批拒绝、同批可重试（不部分接受）；
4. 答案顺序按**题目定义**重排（与提交顺序无关）；
5. ``answer_hash`` 规范化（键排序/UTF-8/无空白）+ 幂等键可复现；
6. 两道护栏：每批题数（默认 4）与每 Run 题数（默认 16）。
"""

from __future__ import annotations

import pytest

from Agent.runtime.execution.interaction_batch import (
    DEFAULT_MAX_QUESTIONS_PER_BATCH,
    DEFAULT_MAX_QUESTIONS_PER_RUN,
    InteractionAnswersInvalid,
    QuestionSpec,
    answer_hash,
    answers_from_payload,
    canonical_answers,
    format_answers_for_model,
    normalize_questions,
    question_specs,
)
from Agent.runtime.execution.types import InteractionRequest, ResumeInteractionCommand


def _interaction(*questions, field=""):
    return InteractionRequest.create(
        run_id="r", thread_id="t", type="ask_user",
        prompt=questions[0]["prompt"] if questions else "单题",
        questions=questions, field=field)


class TestQuestionSpec:
    def test_frozen_fields_roundtrip(self):
        spec = QuestionSpec(id="q1", prompt="从哪出发？", options=("西安", "宝鸡"),
                            multi_select=False, allow_free_text=True,
                            field="departure_location")
        payload = spec.to_payload()
        assert set(payload) == {"id", "prompt", "options", "multi_select",
                                "allow_free_text", "field"}
        assert payload["options"] == ["西安", "宝鸡"]

    @pytest.mark.parametrize("kwargs", [
        {"id": "", "prompt": "x"}, {"id": "q1", "prompt": "  "},
        {"id": "x" * 65, "prompt": "x"},
    ])
    def test_invalid_spec_rejected(self, kwargs):
        with pytest.raises(ValueError):
            QuestionSpec(**kwargs)


class TestNormalizeQuestions:
    def test_valid_batch(self):
        specs = normalize_questions([
            {"id": "q1", "prompt": "出发地？", "options": ["西安"]},
            {"id": "q2", "prompt": "天数？", "allow_free_text": True},
        ])
        assert [s.id for s in specs] == ["q1", "q2"]
        assert specs[0].options == ("西安",)

    def test_unknown_field_rejected(self):
        with pytest.raises(InteractionAnswersInvalid) as exc:
            normalize_questions([{"id": "q1", "prompt": "x", "camelCase": 1}])
        assert exc.value.reason == "question_unknown_field"

    def test_duplicate_id_rejected(self):
        with pytest.raises(InteractionAnswersInvalid) as exc:
            normalize_questions([{"id": "q1", "prompt": "a"},
                                 {"id": "q1", "prompt": "b"}])
        assert exc.value.reason == "question_id_duplicated"

    def test_empty_rejected(self):
        with pytest.raises(InteractionAnswersInvalid):
            normalize_questions([])

    def test_batch_limit(self):
        many = [{"id": f"q{i}", "prompt": "x"} for i in range(5)]
        with pytest.raises(InteractionAnswersInvalid) as exc:
            normalize_questions(many, max_questions=4)
        assert exc.value.reason == "questions_over_batch_limit"

    def test_batch_limit_boundary(self):
        four = [{"id": f"q{i}", "prompt": "x"} for i in range(4)]
        assert len(normalize_questions(four, max_questions=4)) == 4


class TestSingleQuestionCompat:
    def test_legacy_interaction_synthesizes_single_question(self):
        legacy = InteractionRequest.create(
            run_id="r", thread_id="t", type="clarification",
            prompt="从哪出发？", options=["西安"], field="departure_location")
        specs = question_specs(legacy)
        assert len(specs) == 1
        assert specs[0].id == "q1"
        assert specs[0].prompt == "从哪出发？"
        assert specs[0].field == "departure_location"

    def test_legacy_single_answer_still_works(self):
        legacy = InteractionRequest.create(
            run_id="r", thread_id="t", type="clarification", prompt="从哪出发？")
        assert answers_from_payload(legacy, answer="西安") == (("q1", "西安"),)


class TestAnswersPayload:
    @pytest.mark.parametrize("batch", [False, True])
    def test_single_choice_cannot_submit_multiple_known_options(self, batch):
        interaction = _interaction({"id": "city", "prompt": "出发地？",
                                    "options": ["西安", "咸阳", "宝鸡"], "multi_select": False})
        kwargs = ({"answers": [{"id": "city", "answer": "西安、宝鸡"}]} if batch
                  else {"answer": "西安、宝鸡"})
        with pytest.raises(InteractionAnswersInvalid, match="single_answer_multiple_options"):
            answers_from_payload(interaction, **kwargs)

    def test_multi_choice_and_option_containing_separator_remain_valid(self):
        interaction = _interaction({"id": "theme", "prompt": "兴趣？", "multi_select": True,
                                    "options": ["演出、体验", "博物馆"], "allow_free_text": False})
        assert answers_from_payload(interaction, answer="演出、体验、博物馆") == (
            ("theme", "演出、体验、博物馆"),)
        single = _interaction({"id": "theme", "prompt": "兴趣？", "options": ["演出、体验", "博物馆"]})
        assert answers_from_payload(single, answer="演出、体验") == (("theme", "演出、体验"),)

    def test_free_text_is_preserved_but_option_only_question_rejects_unknown(self):
        interaction = _interaction({"id": "city", "prompt": "出发地？", "options": ["西安"]})
        assert answers_from_payload(interaction, answer="从汉中出发") == (("city", "从汉中出发"),)
        strict = _interaction({"id": "city", "prompt": "出发地？", "options": ["西安"],
                               "allow_free_text": False})
        with pytest.raises(InteractionAnswersInvalid, match="answer_not_in_options"):
            answers_from_payload(strict, answer="汉中")

    def test_answer_and_answers_mutually_exclusive(self):
        interaction = _interaction({"id": "q1", "prompt": "a"})
        with pytest.raises(InteractionAnswersInvalid) as exc:
            answers_from_payload(interaction, answer="x",
                                 answers=[{"id": "q1", "answer": "x"}])
        assert exc.value.reason == "answer_and_answers_both_provided"

    def test_neither_provided_rejected(self):
        interaction = _interaction({"id": "q1", "prompt": "a"})
        with pytest.raises(InteractionAnswersInvalid) as exc:
            answers_from_payload(interaction)
        assert exc.value.reason == "answer_missing"

    def test_single_answer_for_multi_question_rejected(self):
        interaction = _interaction({"id": "q1", "prompt": "a"},
                                   {"id": "q2", "prompt": "b"})
        with pytest.raises(InteractionAnswersInvalid) as exc:
            answers_from_payload(interaction, answer="x")
        assert exc.value.reason == "single_answer_for_multi_question"

    def test_batch_answers_reordered_by_question_definition(self):
        interaction = _interaction({"id": "q1", "prompt": "a"},
                                   {"id": "q2", "prompt": "b"})
        pairs = answers_from_payload(interaction, answers=[
            {"id": "q2", "answer": "B"}, {"id": "q1", "answer": "A"}])
        assert pairs == (("q1", "A"), ("q2", "B"))

    def test_count_mismatch_rejected(self):
        interaction = _interaction({"id": "q1", "prompt": "a"},
                                   {"id": "q2", "prompt": "b"})
        with pytest.raises(InteractionAnswersInvalid) as exc:
            answers_from_payload(interaction,
                                 answers=[{"id": "q1", "answer": "A"}])
        assert exc.value.reason == "answers_count_mismatch"

    def test_unknown_id_rejected(self):
        interaction = _interaction({"id": "q1", "prompt": "a"})
        with pytest.raises(InteractionAnswersInvalid) as exc:
            answers_from_payload(interaction,
                                 answers=[{"id": "zzz", "answer": "A"}])
        assert exc.value.reason == "answer_unknown_question"

    def test_empty_answer_rejected(self):
        interaction = _interaction({"id": "q1", "prompt": "a"})
        with pytest.raises(InteractionAnswersInvalid) as exc:
            answers_from_payload(interaction,
                                 answers=[{"id": "q1", "answer": "   "}])
        assert exc.value.reason == "answer_empty"

    def test_extra_entry_fields_rejected(self):
        interaction = _interaction({"id": "q1", "prompt": "a"})
        with pytest.raises(InteractionAnswersInvalid) as exc:
            answers_from_payload(interaction, answers=[
                {"id": "q1", "answer": "A", "extra": 1}])
        assert exc.value.reason == "answer_entry_fields_invalid"


class TestAnswerHash:
    def test_canonical_and_stable(self):
        pairs = [("q1", "A"), ("q2", "B")]
        assert answer_hash(pairs) == answer_hash(list(pairs))
        assert canonical_answers(pairs) == [
            {"id": "q1", "answer": "A"}, {"id": "q2", "answer": "B"}]

    def test_order_sensitive_after_normalization(self):
        # 门面先按题目定义重排，故不同提交顺序归一后 hash 相同
        interaction = _interaction({"id": "q1", "prompt": "a"},
                                   {"id": "q2", "prompt": "b"})
        p1 = answers_from_payload(interaction, answers=[
            {"id": "q1", "answer": "A"}, {"id": "q2", "answer": "B"}])
        p2 = answers_from_payload(interaction, answers=[
            {"id": "q2", "answer": "B"}, {"id": "q1", "answer": "A"}])
        assert answer_hash(p1) == answer_hash(p2)

    def test_different_answers_differ(self):
        assert answer_hash([("q1", "A")]) != answer_hash([("q1", "B")])


class TestRenderForModel:
    def test_question_labels_survive_when_later_questions_have_no_planning_field(self):
        specs = normalize_questions([{"id": "route", "prompt": "路线选哪条？"},
                                     {"id": "budget", "prompt": "总预算多少？"}])
        text = format_answers_for_model([("route", "西线"), ("budget", "不限")], questions=specs)
        assert text == "1. 路线选哪条？\n回答：西线\n\n2. 总预算多少？\n回答：不限"

    def test_quantity_question_bare_number_answers_carry_prompt_unit(self):
        """题干语义保留：数量题的裸数字回答渲染补单位（复现 Thread 的
        「这次想玩几天？」+「回答：9」必须能读出天数 9）。"""
        specs = normalize_questions([
            {"id": "days", "prompt": "这次想玩几天？", "field": "travel_days"},
            {"id": "from", "prompt": "从哪里出发？", "field": "departure_location"},
            {"id": "people", "prompt": "同行几个人？", "field": "companion_count"},
        ])
        text = format_answers_for_model(
            [("days", "9"), ("from", "武汉"), ("people", "3")], questions=specs)
        assert text == ("1. 这次想玩几天？\n回答：9天\n\n"
                        "2. 从哪里出发？\n回答：武汉\n\n"
                        "3. 同行几个人？\n回答：3人")

    def test_answers_with_units_and_non_numeric_answers_unchanged(self):
        """带单位的回答/非数字回答原样保留（不改写用户原话）。"""
        specs = normalize_questions([
            {"id": "days", "prompt": "这次想玩几天？"},
            {"id": "people", "prompt": "同行几个人？"},
        ])
        text = format_answers_for_model(
            [("days", "3到5天"), ("people", "两位闺蜜")], questions=specs)
        assert text == "1. 这次想玩几天？\n回答：3到5天\n\n2. 同行几个人？\n回答：两位闺蜜"

    def test_non_quantity_prompt_bare_answer_unchanged(self):
        """非数量题干（预算/地点）的裸数字回答不补单位（不猜语义）。"""
        specs = normalize_questions([{"id": "budget", "prompt": "总预算多少？"}])
        assert format_answers_for_model([("budget", "9")], questions=specs) == "9"

    def test_ambiguous_quantity_prompt_bare_answer_unchanged(self):
        """题干同时问天数与人数：裸数字语义不唯一，不补单位。"""
        specs = normalize_questions([
            {"id": "both", "prompt": "玩几天、几个人去？"}])
        assert format_answers_for_model([("both", "9")], questions=specs) == "9"

    def test_single_answer_with_question_spec_keeps_prompt_semantics(self):
        """单题批量形态（questions 提供 spec）同样按题干补单位。"""
        specs = normalize_questions([{"id": "q1", "prompt": "这次想玩几天？"}])
        assert format_answers_for_model([("q1", "9")], questions=specs) == "9天"

    def test_single_answer_plain(self):
        assert format_answers_for_model([("q1", "西安")]) == "西安"

    def test_multi_numbered(self):
        assert format_answers_for_model([("q1", "A"), ("q2", "B")]) == "1. A\n2. B"


class TestCommandContract:
    def test_answers_payload_frozen(self):
        command = ResumeInteractionCommand(
            interaction_id="i", answers=[{"id": "q1", "answer": "A"}])
        assert command.answers == ({"id": "q1", "answer": "A"},)
        assert command.answer is None

    def test_single_answer_still_supported(self):
        command = ResumeInteractionCommand(interaction_id="i", answer="A",
                                           actor_user_id="u")
        assert command.answer == "A" and command.answers is None


class TestGuards:
    def test_defaults_match_plan(self):
        assert DEFAULT_MAX_QUESTIONS_PER_BATCH == 4
        assert DEFAULT_MAX_QUESTIONS_PER_RUN == 16

    def test_limits_expose_both(self):
        from Agent.core.contracts import for_testing

        limits = for_testing()
        assert limits.interaction_max_questions_per_batch == 4
        assert limits.interaction_max_questions_per_run == 16


class TestReviewP1P2Fixes:
    """交互批次契约锁定：刷新恢复载荷字段 / strip 查重 / 假值 options 拒绝。"""

    def test_whitespace_variant_ids_are_duplicates(self):
        """查重用 strip 后 id——"a" 与 "a " 必须判重复。

 未修时二者都通过、归一化后撞成同一 id，答案配对恒失败形成
 "永久不可答"交互。
 """
        with pytest.raises(InteractionAnswersInvalid) as exc:
            normalize_questions([{"id": "a", "prompt": "问1"},
                                 {"id": "a ", "prompt": "问2"}])
        assert exc.value.reason == "question_id_duplicated"

    def test_falsy_options_are_rejected_not_zeroed(self):
        """options 为假值（""/0/False）不得静默当归零。"""
        for bad in ("", 0, False):
            with pytest.raises(InteractionAnswersInvalid) as exc:
                normalize_questions([{"id": "q1", "prompt": "x",
                                      "options": bad}])
            assert exc.value.reason == "question_options_invalid"

    def test_pending_interaction_brief_carries_questions_and_field(self):
        """刷新恢复载荷必须携带 questions/field（否则退化为单题卡、
 用户按单题作答被整批拒绝 → 永久不可答）。"""
        from Agent.api_v1.schemas import PendingInteractionBrief

        import uuid

        opaque = str(uuid.uuid4())
        brief = PendingInteractionBrief(
            interaction_id=opaque, run_id=str(uuid.uuid4()), prompt="从哪出发？",
            questions=[{"id": "q1", "prompt": "从哪出发？"},
                       {"id": "q2", "prompt": "几天？"}],
            field="departure_location")
        assert len(brief.questions) == 2
        assert brief.questions[1]["prompt"] == "几天？"
        assert brief.field == "departure_location"
