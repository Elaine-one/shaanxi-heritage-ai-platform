# -*- coding: utf-8 -*-
"""对话更新建议解析器契约测试（B07-C10.1）。

覆盖：确定性中文最小解析规则、复用唯一字段词表（PATCH 同一校验）、
冲突/越界/未识别输出澄清而非猜测、建议不写草稿、文本长度边界。
全部离线、零模型调用。
"""

from datetime import date

import pytest

from Agent.domain.planning_draft.planning import FieldSpecError, TravelPlanningCoordinator
from Agent.domain.planning_draft.planning_proposal import (
    MAX_PROPOSAL_TEXT_LENGTH,
    PlanningUpdateProposal,
    parse_update_proposals,
)

_THREAD = "11111111-1111-1111-1111-111111111111"


def _draft(*, selected=()):
    return TravelPlanningCoordinator.create_draft(
        draft_id="draft-1", thread_id=_THREAD, actor_user_id="u1",
        favorites=(), selected_ids=list(selected), today=date(2026, 9, 16),
    )


def _fields(result):
    return [p.field for p in result.proposals]


def _values(result):
    return {p.field: p.proposed_value for p in result.proposals}


class TestDeterministicExtraction:
    def test_instruction_example_sentence_yields_five_proposals(self):
        result = parse_update_proposals(
            "我从西安出发，玩三天，自驾，两个人，预算中等", _draft(),
        )
        # 建议按就绪缺失序排列：五必需字段在前，非必需在后。
        assert _fields(result) == [
            "departure_location", "travel_days", "travel_mode",
            "budget_tier", "companion_count",
        ]
        assert _values(result) == {
            "departure_location": "西安",
            "travel_days": 3,
            "travel_mode": "self_driving",
            "companion_count": 2,
            "budget_tier": "standard",
        }

    def test_departure_variants(self):
        assert _values(parse_update_proposals("从西安市区出发", _draft()))[
            "departure_location"
        ] == "西安市区"
        assert _values(parse_update_proposals("渭南出发", _draft()))[
            "departure_location"
        ] == "渭南"

    def test_interrogative_departure_phrases_not_parsed(self):
        result = parse_update_proposals("什么时候出发？几点出发？", _draft())
        assert "departure_location" not in _values(result)

    def test_days_chinese_and_digits(self):
        assert _values(parse_update_proposals("玩三天", _draft()))["travel_days"] == 3
        assert _values(parse_update_proposals("大概5天", _draft()))["travel_days"] == 5
        assert _values(parse_update_proposals("两天", _draft()))["travel_days"] == 2

    def test_itinerary_day_expression_not_parsed_as_duration(self):
        assert "travel_days" not in _values(
            parse_update_proposals("第2天想去兵马俑", _draft())
        )

    def test_travel_mode_keywords_with_merge_note(self):
        result = parse_update_proposals("坐高铁去", _draft())
        assert result.proposals[0].proposed_value == "public_transport"
        assert "公共交通" in result.proposals[0].reason

    def test_people_count_variants(self):
        assert _values(parse_update_proposals("两个人", _draft()))["companion_count"] == 2
        assert _values(parse_update_proposals("一个人", _draft()))["companion_count"] == 1
        assert _values(parse_update_proposals("5人", _draft()))["companion_count"] == 5

    def test_companion_group_keywords(self):
        assert _values(parse_update_proposals("带着孩子出行", _draft()))[
            "companion_group"
        ] == "family"
        assert _values(parse_update_proposals("和情侣一起", _draft()))[
            "companion_group"
        ] == "couple"
        assert _values(parse_update_proposals("独自前往", _draft()))[
            "companion_group"
        ] == "solo"

    def test_budget_variants(self):
        assert _values(parse_update_proposals("预算中等", _draft()))["budget_tier"] == "standard"
        assert _values(parse_update_proposals("预算充足", _draft()))["budget_tier"] == "premium"
        assert _values(parse_update_proposals("穷游出发", _draft()))["budget_tier"] == "economy"

    def test_pace_and_interests(self):
        result = parse_update_proposals("喜欢美食和摄影，节奏轻松", _draft())
        assert _values(result)["pace"] == "relaxed"
        assert list(_values(result)["interests"]) == ["food", "photography"]

    def test_display_value_uses_card_chinese_label(self):
        result = parse_update_proposals("自驾", _draft())
        assert result.proposals[0].display_value == "自驾"


class TestSafetySemantics:
    def test_proposal_source_and_confirmation_fixed(self):
        result = parse_update_proposals("我从西安出发", _draft())
        assert result.proposals
        for proposal in result.proposals:
            assert isinstance(proposal, PlanningUpdateProposal)
            assert proposal.source == "conversation_proposal"
            assert proposal.requires_confirmation is True

    def test_proposals_do_not_mutate_draft(self):
        draft = _draft(selected=())
        before_version = draft.version
        before_requirements = draft.requirements.as_storage_dict()
        parse_update_proposals("我从西安出发，玩三天", draft)
        assert draft.version == before_version
        assert draft.requirements.as_storage_dict() == before_requirements

    def test_conflicting_values_become_clarification_not_guess(self):
        result = parse_update_proposals("自驾还是包车呢", _draft())
        assert "travel_mode" not in _values(result)
        assert result.clarifying_question
        assert "出行方式" in result.clarifying_question

    def test_out_of_range_candidate_becomes_clarification(self):
        result = parse_update_proposals("准备玩20天", _draft())
        assert "travel_days" not in _values(result)
        assert result.clarifying_question
        assert "行程天数" in result.clarifying_question

    def test_unrecognized_text_gets_default_guidance(self):
        result = parse_update_proposals("你好呀", _draft())
        assert result.proposals == ()
        assert result.clarifying_question
        assert "选项卡片" in result.clarifying_question

    def test_dates_are_never_parsed(self):
        """默认日期仅服务端创建草稿时写入；解析器不产出日期建议。"""
        result = parse_update_proposals("下个月出发", _draft())
        assert "plan_date" not in _values(result)
        assert all(p.field != "plan_date" for p in result.proposals)

    def test_no_account_or_contact_extraction(self):
        result = parse_update_proposals(
            "我手机 13800000000，邮箱 a@example.com，从西安出发", _draft(),
        )
        assert _fields(result) == ["departure_location"]
        assert _values(result)["departure_location"] == "西安"

    def test_overwrite_reason_states_current_value(self):
        draft = TravelPlanningCoordinator.create_draft(
            draft_id="draft-1", thread_id=_THREAD, actor_user_id="u1",
            favorites=(), selected_ids=[], today=date(2026, 9, 16),
        )
        from Agent.domain.planning_draft.planning import apply_field_updates
        filled = apply_field_updates(draft, [
            {"field": "departure_location", "value": "宝鸡", "source": "user_input"},
        ])
        result = parse_update_proposals("从渭南出发", filled)
        assert result.proposals[0].proposed_value == "渭南"
        assert "将覆盖当前值：宝鸡" in result.proposals[0].reason


class TestInputBoundaries:
    @pytest.mark.parametrize("bad", ["", "   ", "\n"])
    def test_blank_text_rejected(self, bad):
        with pytest.raises(FieldSpecError):
            parse_update_proposals(bad, _draft())

    def test_overlong_text_rejected_not_truncated(self):
        with pytest.raises(FieldSpecError):
            parse_update_proposals("好" * (MAX_PROPOSAL_TEXT_LENGTH + 1), _draft())

    def test_max_length_text_accepted(self):
        result = parse_update_proposals("好" * MAX_PROPOSAL_TEXT_LENGTH, _draft())
        assert result.proposals == ()
