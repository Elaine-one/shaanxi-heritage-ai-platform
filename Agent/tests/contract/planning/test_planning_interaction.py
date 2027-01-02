# -*- coding: utf-8 -*-
"""``planning_interaction``：交互答案的服务端落库。

核心约定是**降级**——resume 是主操作、草稿写入是增强。因此「写不进去」
的每一类成因（未声明 field / 答案不可解析 / 无草稿 / 存储未就绪 / 依赖
抛错）都必须断言为「不写，但也不抛」，任何一条变成异常传播都会把
「草稿没写成」升级成「对话恢复不了」。
"""

from __future__ import annotations

import asyncio
import logging
from datetime import date
from types import SimpleNamespace

import pytest

from Agent.orchestration.planning_interaction import build_interaction_answer_sink
from Agent.domain.planning_draft.planning import TravelPlanningCoordinator, UserFavoriteEntry
from Agent.runtime.execution.types import InteractionRequest

_THREAD = "11111111-1111-1111-1111-111111111111"
_ACTOR = "u1"


def _draft():
    return TravelPlanningCoordinator.create_draft(
        draft_id="draft-1",
        thread_id=_THREAD,
        actor_user_id=_ACTOR,
        favorites=(UserFavoriteEntry(
            heritage_id="heritage-1", name="陕西皮影戏", category="传统戏剧",
            region="陕西", image_ref="/media/heritage-1.jpg", is_public=True,
        ),),
        selected_ids=[],
        today=date(2026, 9, 16),
    )


class _Store:
    """最小草稿仓储替身：只实现 sink 用到的两个方法。"""

    def __init__(self, draft=None, *, fail=False):
        self._draft = draft
        self._fail = fail
        self.writes: list = []

    def get_by_thread(self, thread_id, actor):
        return self._draft

    def update(self, draft, *, expected_version):
        if self._fail:
            raise RuntimeError("store failure")
        self.writes.append((draft, expected_version))
        return draft


class _Harness:
    def __init__(self, interaction=None, *, fail=False):
        self._interaction = interaction
        self._fail = fail

    async def get_run(self, run_id):
        if self._fail:
            raise RuntimeError("run lookup failure")
        return SimpleNamespace(interaction=self._interaction)


def _interaction(field="", options=()):
    return InteractionRequest.create(
        run_id="r1",
        thread_id=_THREAD,
        type="clarification",
        prompt="问",
        options=list(options),
        field=field,
    )


def _apply(store, field, answer, options=()):
    sink = build_interaction_answer_sink(store)
    asyncio.run(sink(_Harness(_interaction(field, options)), "r1", answer, _ACTOR))


class TestPlanningAnswerSink:
    def test_project_card_updates_manual_preference(self):
        store = _Store(_draft())
        label = "陕西皮影戏 · 传统戏剧 · 陕西"
        _apply(store, "selected_heritage_ids", label, [label, "按我的收藏推荐"])
        updated = store.writes[0][0]
        assert [entry.heritage_id for entry in updated.manual_preferences] == ["heritage-1"]
        assert updated.favorite_preferences == ()

    def test_favorites_default_keeps_reference_not_manual(self):
        store = _Store(_draft())
        _apply(store, "selected_heritage_ids", "按我的收藏推荐", ["按我的收藏推荐"])
        updated = store.writes[0][0]
        assert updated.manual_preferences == ()
        assert len(updated.favorite_preferences) == 1

    def test_project_card_cannot_bind_unknown_project(self):
        store = _Store(_draft())
        _apply(store, "selected_heritage_ids", "编造项目", ["编造项目"])
        assert not store.writes

    def test_project_card_rejects_mixed_default_and_selection(self):
        store = _Store(_draft())
        label = "陕西皮影戏 · 传统戏剧 · 陕西"
        _apply(store, "selected_heritage_ids", label + "、按我的收藏推荐", [label, "按我的收藏推荐"])
        assert not store.writes

    def test_project_card_requires_declared_option(self):
        store = _Store(_draft())
        _apply(store, "selected_heritage_ids", "陕西皮影戏 · 传统戏剧 · 陕西", [])
        assert not store.writes

    def test_project_card_rejects_duplicate_selection(self):
        store = _Store(_draft())
        label = "陕西皮影戏 · 传统戏剧 · 陕西"
        _apply(store, "selected_heritage_ids", label + "、" + label, [label])
        assert not store.writes

    def test_declared_enum_field_is_written_as_controlled_value(self):
        """模型照标准说法给选项：用户点「自驾」→ 草稿存 self_driving。"""
        store = _Store(_draft())
        _apply(store, "travel_mode", "自驾", options=["自驾", "公共交通"])
        assert len(store.writes) == 1
        entry = store.writes[0][0].requirements.entries["travel_mode"]
        assert entry["value"] == "self_driving"
        assert entry["source"] == "choice_card"

    def test_answer_outside_options_keeps_user_input_source(self):
        """受控字段答案不在选项里（自由输入）→ 来源标注 user_input。"""
        store = _Store(_draft())
        _apply(store, "travel_mode", "自驾", options=["公共交通"])
        assert store.writes[0][0].requirements.entries["travel_mode"] == {
            "value": "self_driving",
            "source": "user_input",
        }

    def test_integer_field_is_converted(self):
        store = _Store(_draft())
        _apply(store, "travel_days", "5")
        assert store.writes[0][0].requirements.entries["travel_days"]["value"] == 5

    def test_bound_day_count_accepts_day_unit(self):
        store = _Store(_draft())
        _apply(store, "travel_days", "3日")
        assert store.writes[0][0].requirements.value_of("travel_days") == 3

    def test_project_name_answer_requires_declared_options(self):
        store = _Store(_draft())
        options = ["安塞腰鼓", "陕北说书"]
        _apply(store, "heritage_interests", "还没想好")
        _apply(store, "heritage_interests", "安塞腰鼓、剪纸", options=options)
        assert store.writes == []
        _apply(store, "heritage_interests", "安塞腰鼓、陕北说书", options=options)
        assert store.writes[0][0].requirements.value_of("heritage_interests") == tuple(options)

    def test_write_uses_current_draft_version(self):
        """乐观并发凭据取自刚读到的草稿版本（与 PATCH 端点同源）。"""
        draft = _draft()
        store = _Store(draft)
        _apply(store, "travel_mode", "自驾")
        assert store.writes[0][1] == draft.version

    def test_no_field_declared_writes_nothing(self):
        """未声明 field（开放问题）不进草稿——不猜测答案含义。"""
        store = _Store(_draft())
        _apply(store, "", "自驾")
        assert store.writes == []

    def test_unresolvable_answer_writes_nothing(self):
        # 「3天左右」剥单位后仍非纯数字（是 3 还是 4？）——宁可不写。
        store = _Store(_draft())
        _apply(store, "travel_days", "3天左右")
        assert store.writes == []

    def test_unknown_field_writes_nothing(self):
        store = _Store(_draft())
        _apply(store, "departure_place", "西安")
        assert store.writes == []

    def test_missing_draft_writes_nothing(self):
        store = _Store(None)
        _apply(store, "travel_mode", "自驾")
        assert store.writes == []

    def test_store_not_ready_is_noop(self):
        """未装配规划能力：不写、不抛。"""
        sink = build_interaction_answer_sink(None)
        asyncio.run(
            sink(_Harness(_interaction("travel_mode")), "r1", "自驾", _ACTOR)
        )

    def test_write_failure_does_not_propagate(self):
        """降级：写入抛错不得升级为 resume 失败。"""
        store = _Store(_draft(), fail=True)
        _apply(store, "travel_mode", "自驾")
        assert store.writes == []

    def test_harness_lookup_failure_does_not_propagate(self):
        """Run 快照读不到时交由 resume 端点按既有语义报错，本模块不抢先抛。"""
        store = _Store(_draft())
        sink = build_interaction_answer_sink(store)
        asyncio.run(sink(_Harness(fail=True), "r1", "自驾", _ACTOR))
        assert store.writes == []

    def test_no_pending_interaction_writes_nothing(self):
        store = _Store(_draft())
        sink = build_interaction_answer_sink(store)
        asyncio.run(sink(_Harness(None), "r1", "自驾", _ACTOR))
        assert store.writes == []


class TestWorkingPlanReconcileAfterAnswer:
    """Ask 答案回写需求后同样做起工作稿影响核对（与 update_draft 同源）。"""

    def test_single_answer_invokes_reconciler_with_previous_and_updated(self):
        base = _draft()
        store = _Store(base)
        calls = []

        def reconcile(**kwargs):
            calls.append(kwargs)
            return {"status": "reconciled"}

        sink = build_interaction_answer_sink(
            store, working_plan_reconciler=reconcile)
        outcome = asyncio.run(sink(
            _Harness(_interaction("travel_mode", ["自驾", "公共交通"])),
            "r1", "自驾", _ACTOR,
        ))
        assert outcome == {"status": "reconciled"}
        assert len(calls) == 1
        assert calls[0]["previous_draft"] is base
        assert calls[0]["draft"].version == base.version + 1
        assert calls[0]["actor_user_id"] == _ACTOR
        assert calls[0]["thread_id"] == _THREAD

    def test_batch_answers_invoke_reconciler_once_after_atomic_update(self):
        base = _draft()
        store = _Store(base)
        calls = []

        def reconcile(**kwargs):
            calls.append(kwargs)
            return {"status": "reconciled"}

        sink = build_interaction_answer_sink(
            store, working_plan_reconciler=reconcile)
        interaction = _batch_interaction([
            {"id": "mode", "prompt": "怎么走？", "field": "travel_mode",
             "options": ["自驾", "公共交通"]},
            {"id": "days", "prompt": "玩几天？", "field": "travel_days"},
        ])
        outcome = asyncio.run(sink(_Harness(interaction), "r1", None, _ACTOR, answers=(
            {"id": "mode", "answer": "自驾"},
            {"id": "days", "answer": "5"},
        )))
        assert outcome == {"status": "reconciled"}
        assert len(store.writes) == 1
        assert len(calls) == 1
        assert calls[0]["draft"].requirements.value_of("travel_days") == 5

    def test_reconciler_failure_does_not_undo_answer_write(self):
        store = _Store(_draft())

        def reconcile(**kwargs):
            raise RuntimeError("plan store down")

        sink = build_interaction_answer_sink(
            store, working_plan_reconciler=reconcile)
        outcome = asyncio.run(sink(
            _Harness(_interaction("travel_mode", ["自驾", "公共交通"])),
            "r1", "自驾", _ACTOR,
        ))
        assert outcome["status"] == "needs_itinerary_review"
        assert outcome["reason"] == "RuntimeError"
        assert len(store.writes) == 1
        assert store.writes[0][0].requirements.value_of("travel_mode") == "self_driving"

    def test_structural_answer_returns_review_outcome_for_resume_context(self):
        store = _Store(_draft())

        def reconcile(**kwargs):
            return {
                "status": "needs_itinerary_review",
                "review_fields": ["travel_days"], "changed_fields": ["travel_days"],
                "requirements_version": kwargs["draft"].version,
                "next_step": "读取当前工作稿并局部调整保存。",
            }

        sink = build_interaction_answer_sink(
            store, working_plan_reconciler=reconcile)
        outcome = asyncio.run(sink(
            _Harness(_interaction("travel_days")), "r1", "5", _ACTOR,
        ))
        assert outcome["status"] == "needs_itinerary_review"
        assert outcome["review_fields"] == ["travel_days"]

def _batch_interaction(questions):
    """批量现场：顶层 options 为空（与真实批量载荷一致，题目各自带 options）。"""
    return InteractionRequest.create(
        run_id="r1", thread_id=_THREAD, type="clarification",
        prompt=questions[0]["prompt"], questions=tuple(questions),
    )


class TestBatchSelectionByQuestionOptions:
    """批量项目题必须按**本题 options** 校验并落草稿。

 批量题的正确选项在逐题 ``options`` 而非顶层 ``interaction.options``
 （批量形态下顶层为空）；校验与写入都取本题选项，避免合法选择被误判
 为非法后静默跳过。
 """

    label = "陕西皮影戏 · 传统戏剧 · 陕西"

    def _questions(self):
        return [
            {"id": "items", "prompt": "想看哪些项目？",
             "field": "selected_heritage_ids", "multi_select": True,
             "allow_free_text": False,
             "options": [self.label, "按我的收藏推荐"]},
            {"id": "mode", "prompt": "怎么走？",
             "field": "travel_mode", "options": ["自驾", "公共交通"]},
            {"id": "days", "prompt": "玩几天？", "field": "travel_days"},
        ]

    def _run(self, store, answers):
        sink = build_interaction_answer_sink(store)
        interaction = _batch_interaction(self._questions())
        asyncio.run(sink(_Harness(interaction), "r1", None, _ACTOR,
                         answers=tuple(answers)))

    def test_batch_project_answer_writes_manual_preference(self):
        store = _Store(_draft())
        self._run(store, [
            {"id": "items", "answer": self.label},
            {"id": "mode", "answer": "自驾"},
            {"id": "days", "answer": "5"},
        ])
        assert len(store.writes) == 1
        updated = store.writes[0][0]
        assert [entry.heritage_id for entry in updated.manual_preferences] == ["heritage-1"]
        assert updated.favorite_preferences == ()
        entries = updated.requirements.entries
        assert entries["travel_mode"]["value"] == "self_driving"
        assert entries["travel_days"]["value"] == 5

    def test_batch_favorites_default_writes_reference_only(self):
        store = _Store(_draft())
        self._run(store, [
            {"id": "items", "answer": "按我的收藏推荐"},
            {"id": "mode", "answer": "公共交通"},
        ])
        updated = store.writes[0][0]
        assert updated.manual_preferences == ()
        assert [entry.heritage_id for entry in updated.favorite_preferences] == [
            "heritage-1"]

    def test_batch_mixed_default_and_selection_rejected_without_write(self):
        store = _Store(_draft())
        self._run(store, [
            {"id": "items", "answer": self.label + "、按我的收藏推荐"},
        ])
        assert store.writes == []

    def test_batch_unknown_project_rejected_without_write(self):
        store = _Store(_draft())
        self._run(store, [{"id": "items", "answer": "编造项目"}])
        assert store.writes == []

    def test_batch_project_options_do_not_leak_across_questions(self):
        """另一题的选项不能当作项目题的有效选择（按题校验，不混用）。"""
        store = _Store(_draft())
        self._run(store, [{"id": "items", "answer": "自驾"}])
        assert store.writes == []


class TestValidatorRejectsInvalidSelectionBeforeResume:
    """校验器：非法/互斥冲突在消费答案前抛 VALIDATION_ERROR（422 反馈）。"""

    label = "陕西皮影戏 · 传统戏剧 · 陕西"

    def _validator(self, store):
        from Agent.orchestration.planning_interaction import (
            build_interaction_answer_validator,
        )

        return build_interaction_answer_validator(store)

    def _validate(self, store, answers):
        from Agent.core.contracts import HarnessRuntimeError

        validator = self._validator(store)
        try:
            asyncio.run(validator(_Harness(_batch_interaction([
                {"id": "items", "prompt": "想看哪些项目？",
                 "field": "selected_heritage_ids", "multi_select": True,
                 "allow_free_text": False,
                 "options": [self.label, "按我的收藏推荐"]},
                {"id": "mode", "prompt": "怎么走？", "field": "travel_mode",
                 "options": ["自驾", "公共交通"]},
            ])), "r1", None, _ACTOR, answers=tuple(answers)))
        except HarnessRuntimeError as error:
            return error
        return None

    def test_valid_project_answer_passes(self):
        assert self._validate(_Store(_draft()), [
            {"id": "items", "answer": self.label},
            {"id": "mode", "answer": "自驾"},
        ]) is None

    def test_favorites_default_passes(self):
        assert self._validate(_Store(_draft()), [
            {"id": "items", "answer": "按我的收藏推荐"},
        ]) is None

    def test_unknown_project_rejected(self):
        error = self._validate(_Store(_draft()), [{"id": "items", "answer": "编造项目"}])
        assert error is not None
        assert error.error.code.value == "VALIDATION_ERROR"
        assert "收藏项目选择无法识别" in error.error.message

    def test_mixed_default_and_selection_rejected(self):
        error = self._validate(_Store(_draft()), [
            {"id": "items", "answer": self.label + "、按我的收藏推荐"},
        ])
        assert error is not None
        assert error.error.code.value == "VALIDATION_ERROR"

    def test_validator_store_failure_does_not_block_resume(self):
        class _BrokenReadStore:
            def get_by_thread(self, thread_id, actor):
                raise RuntimeError("read failure")

        error = self._validate(_BrokenReadStore(), [
            {"id": "items", "answer": "编造项目"},
        ])
        assert error is None  # 校验器自身故障不阻断 resume（降级契约）


class TestBatchFieldAnswersPreservePreferences:
    def test_batch_answers_without_selection_keep_favorite_snapshot(self):
        """先建草稿、后用批量 Ask 回答普通条件：收藏快照必须保留。"""
        store = _Store(_draft())
        sink = build_interaction_answer_sink(store)
        interaction = _batch_interaction([
            {"id": "mode", "prompt": "怎么走？", "field": "travel_mode",
             "options": ["自驾", "公共交通"]},
            {"id": "days", "prompt": "玩几天？", "field": "travel_days"},
        ])
        asyncio.run(sink(_Harness(interaction), "r1", None, _ACTOR, answers=(
            {"id": "mode", "answer": "公共交通"},
            {"id": "days", "answer": "6"},
        )))
        updated = store.writes[0][0]
        assert [entry.heritage_id for entry in updated.favorite_preferences] == [
            "heritage-1"]
        assert updated.manual_preferences == ()
        assert updated.requirements.value_of("travel_days") == 6

    def test_companion_group_answer_fills_derived_count(self):
        store = _Store(_draft())
        _apply(store, "companion_group", "情侣/夫妻", options=["一个人", "情侣/夫妻"])
        updated = store.writes[0][0]
        assert updated.requirements.value_of("companion_group") == "couple"
        assert updated.requirements.value_of("companion_count") == 2

    def test_companion_group_does_not_infer_couple_from_two_people_wording(self):
        store = _Store(_draft())
        _apply(store, "companion_group", "两人同行", options=["一个人", "情侣/夫妻"])
        assert store.writes == []

    def test_batch_companion_group_answer_fills_derived_count(self):
        store = _Store(_draft())
        sink = build_interaction_answer_sink(store)
        interaction = _batch_interaction([
            {"id": "companion", "prompt": "和谁一起去？", "field": "companion_group",
             "options": ["一个人", "情侣/夫妻", "家庭出行"]},
        ])
        asyncio.run(sink(_Harness(interaction), "r1", None, _ACTOR, answers=(
            {"id": "companion", "answer": "情侣/夫妻"},
        )))
        updated = store.writes[0][0]
        assert updated.requirements.value_of("companion_count") == 2

    def test_interests_answer_maps_standard_labels(self):
        store = _Store(_draft())
        _apply(store, "interests", "演艺演出、手作工艺")
        assert store.writes[0][0].requirements.value_of("interests") == (
            "performance", "crafts")


class TestBatchChoiceAnswerSourceByQuestionOptions:
    """批量题的点选答案来源按**本题 spec.options** 判定。

    顶层 options 在批量现场为空：用顶层判定会把点选答案误标成自由输入
    （user_input），来源审计失真。
    """

    def test_choice_answer_is_choice_card_not_user_input(self):
        store = _Store(_draft())
        sink = build_interaction_answer_sink(store)
        interaction = _batch_interaction([
            {"id": "mode", "prompt": "怎么走？", "field": "travel_mode",
             "options": ["自驾", "公共交通"]},
            {"id": "days", "prompt": "玩几天？", "field": "travel_days"},
        ])
        asyncio.run(sink(_Harness(interaction), "r1", None, _ACTOR, answers=(
            {"id": "mode", "answer": "自驾"},
            {"id": "days", "answer": "5"},
        )))
        entries = store.writes[0][0].requirements.entries
        assert entries["travel_mode"]["source"] == "choice_card"
        # 无选项题的答案不是点选：仍标自由输入。
        assert entries["travel_days"]["source"] == "user_input"

    def test_answer_outside_options_stays_user_input(self):
        store = _Store(_draft())
        sink = build_interaction_answer_sink(store)
        interaction = _batch_interaction([
            {"id": "mode", "prompt": "怎么走？", "field": "travel_mode",
             "options": ["公共交通"]},
        ])
        asyncio.run(sink(_Harness(interaction), "r1", None, _ACTOR, answers=(
            {"id": "mode", "answer": "自驾"},
        )))
        entry = store.writes[0][0].requirements.entries["travel_mode"]
        assert entry == {"value": "self_driving", "source": "user_input"}


class TestAskTextAnswerAutoWriteScope:
    """Ask 自动写入仅限受控字段；开放文本答案留在上下文，由模型按命题
    写入或按用户意图 defer。"""

    @pytest.mark.parametrize("field,answer", [
        ("departure_location", "西安市"),
        ("departure_location", "先不定"),
        ("departure_location", "从西安出发再玩3天"),
        ("budget_range", "3500元左右"),
        ("budget_range", "暂不确定"),
        ("budget_range", "不是3000"),
        ("special_requests", "不吃辣"),
    ])
    def test_open_text_answers_are_not_auto_written(self, field, answer):
        store = _Store(_draft())
        _apply(store, field, answer)
        assert store.writes == []

    def test_controlled_field_defer_wording_is_left_to_model(self):
        # 「先不定」不是受控枚举值：服务端不猜语义，交由模型用 defer 命题处理。
        store = _Store(_draft())
        _apply(store, "travel_mode", "先不定")
        assert store.writes == []

    def test_deferred_field_released_by_explicit_controlled_answer(self):
        # 字段已暂置时用户给出明确受控值：写入并自动移出暂置（既有不变量）。
        from Agent.domain.planning_draft.planning import (
            PlanningDraft, PlanningDraftStatus, PlanningRequirements,
        )

        base = _draft()
        deferred_draft = PlanningDraft(
            draft_id=base.draft_id, thread_id=base.thread_id,
            actor_user_id=base.actor_user_id,
            status=PlanningDraftStatus.COLLECTING,
            requirements=PlanningRequirements(deferred={"travel_mode"}),
            manual_preferences=(), favorite_preferences=(),
            version=base.version, created_at=base.created_at,
            updated_at=base.updated_at,
        )
        store = _Store(deferred_draft)
        _apply(store, "travel_mode", "自驾")
        updated = store.writes[0][0]
        assert updated.requirements.value_of("travel_mode") == "self_driving"
        assert updated.requirements.deferred == frozenset()

    def test_batch_writes_controlled_answers_and_skips_open_text(self):
        store = _Store(_draft())
        sink = build_interaction_answer_sink(store)
        interaction = _batch_interaction([
            {"id": "from", "prompt": "从哪里出发？", "field": "departure_location",
             "options": ["西安市", "宝鸡市"]},
            {"id": "mode", "prompt": "怎么走？", "field": "travel_mode",
             "options": ["自驾", "公共交通"]},
            {"id": "days", "prompt": "玩几天？", "field": "travel_days"},
            {"id": "budget", "prompt": "预算多少？", "field": "budget_range"},
        ])
        asyncio.run(sink(_Harness(interaction), "r1", None, _ACTOR, answers=(
            {"id": "from", "answer": "西安市"},
            {"id": "mode", "answer": "自驾"},
            {"id": "days", "answer": "5"},
            {"id": "budget", "answer": "先不定"},
        )))
        updated = store.writes[0][0]
        assert updated.requirements.value_of("travel_mode") == "self_driving"
        assert updated.requirements.value_of("travel_days") == 5
        assert updated.requirements.value_of("departure_location") is None
        assert updated.requirements.value_of("budget_range") is None
        assert updated.requirements.deferred == frozenset()


class TestBatchMissingDraftIsNotSilent:
    """批量答案遇「草稿不存在」不得静默丢弃：降级语义不变（不阻断
    resume、不抛），但必须留下指明 thread/run 与待写字段的告警记录。"""

    _QUESTIONS = [
        {"id": "days", "prompt": "玩几天？", "field": "travel_days"},
        {"id": "mode", "prompt": "怎么走？", "field": "travel_mode",
         "options": ["自驾", "公共交通"]},
        {"id": "items", "prompt": "想看哪些项目？",
         "field": "selected_heritage_ids", "multi_select": True,
         "allow_free_text": False,
         "options": ["陕西皮影戏 · 传统戏剧 · 陕西", "按我的收藏推荐"]},
    ]

    def _run(self, store, answers):
        sink = build_interaction_answer_sink(store)
        interaction = _batch_interaction(self._QUESTIONS)
        asyncio.run(sink(_Harness(interaction), "r1", None, _ACTOR,
                         answers=tuple(answers)))

    def test_missing_draft_logs_warning_and_writes_nothing(self, caplog):
        store = _Store(None)
        with caplog.at_level(logging.WARNING,
                             logger="Agent.orchestration.planning_interaction"):
            self._run(store, [{"id": "days", "answer": "5"},
                              {"id": "mode", "answer": "自驾"}])
        assert store.writes == []
        warnings = [record.getMessage() for record in caplog.records]
        assert any("草稿不存在" in message and "travel_days" in message
                   for message in warnings)

    def test_missing_draft_with_selection_answer_logs_warning(self, caplog):
        """项目题在草稿缺失时同样不得静默跳过。"""
        store = _Store(None)
        with caplog.at_level(logging.WARNING,
                             logger="Agent.orchestration.planning_interaction"):
            self._run(store, [{"id": "items",
                               "answer": "陕西皮影戏 · 传统戏剧 · 陕西"}])
        assert store.writes == []
        warnings = [record.getMessage() for record in caplog.records]
        assert any("草稿不存在" in message and "selected_heritage_ids" in message
                   for message in warnings)
