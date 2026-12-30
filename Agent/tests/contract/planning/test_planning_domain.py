# -*- coding: utf-8 -*-
"""交互式规划草稿领域契约测试。

覆盖：状态机启用边界（当前启用 COLLECTING/READY）、稳定 heritage identity
词表反例、手动勾选逐项验证（整体拒绝）、受控字段 spec 反例（未知字段/
非法枚举/int 类型与范围/default 来源越界/日期格式）、就绪判定最小条件
与固定缺失序、明日默认日期（可追踪 source=default）、选择卡确定性目录
（缺什么问什么）、偏好两级优先级排序（manual 提交序 > favorites
heritage_id 升序）、引导文本确定性（无模型参与、不输出草稿 JSON）、
start gate 拒绝细节、不可变值对象边界。

只测 :mod:`Agent.domain.planning` 纯领域逻辑：无网络、无数据库、无模型。
"""

from datetime import date, timedelta

import pathlib

import pytest

from Agent.core.contracts import ErrorCode
from Agent.domain.planning_draft.planning import (
    DRAFT_PANEL_NAME,
    FIELD_ANSWER_FIELDS,
    FIELD_CHOICE_OPTIONS,
    FIELD_LABELS,
    REPORTS_PANEL_NAME,
    REQUIRED_FIELD_NAMES,
    START_BUTTON_NAME,
    FavoritePreference,
    PlanningChoiceCard,
    PlanningDraft,
    PlanningDraftStatus,
    PlanningRequirements,
    PlanningReadiness,
    FieldSpecError,
    TravelPlanningCoordinator,
    UserFavoriteEntry,
    _ALLOWED_STATUS_TRANSITIONS,
    apply_field_updates,
    build_choice_cards,
    compute_readiness,
    critical_missing_labels,
    default_plan_date,
    planning_missing_labels,
    render_no_draft_guidance,
    render_planning_guidance,
    resolve_field_answer,
    validate_heritage_id,
    validate_selection_input,
    validate_status_transition,
)
from Agent.runtime import HarnessRuntimeError


def _entry(heritage_id="heritage-1", name="陕西皮影戏", *, is_public=True,
           category="传统戏剧", region="陕西"):
    return UserFavoriteEntry(
        heritage_id=heritage_id, name=name, category=category, region=region,
        image_ref=f"/media/{heritage_id}.jpg", is_public=is_public,
    )


def _draft(*, favorites=(), selected=(), actor="u1", thread="11111111-1111-1111-1111-111111111111",
           draft_id="draft-1", today=date(2026, 9, 16)):
    """经 Coordinator 真实路径构建草稿（不手搓聚合内部状态）。"""
    return TravelPlanningCoordinator.create_draft(
        draft_id=draft_id, thread_id=thread, actor_user_id=actor,
        favorites=tuple(favorites), selected_ids=list(selected), today=today,
    )


_FULL_FIELDS = (
    ("departure_location", "西安市区", "user_input"),
    ("travel_days", 3, "user_input"),
    ("travel_mode", "self_driving", "choice_card"),
    ("companion_count", 2, "user_input"),
    ("budget_range", "全程预算暂不确定", "user_input"),
)


def _apply(draft, *extra, manual_entries=None, favorite_entries=None):
    return apply_field_updates(
        draft,
        [ {"field": f, "value": v, "source": s} for f, v, s in _FULL_FIELDS ]
        + [ {"field": f, "value": v, "source": s} for f, v, s in extra ],
        manual_entries=manual_entries, favorite_entries=favorite_entries,
    )


# ── 状态机 ───────────────────────────────────────────────────────────────

class TestStatusVocabulary:
    def test_two_state_vocabulary(self):
        """二态词表：COLLECTING（未就绪）/ READY（五项齐备）。"""
        assert {s.value for s in PlanningDraftStatus} == {
            "collecting", "ready",
        }

    @pytest.mark.parametrize("status", list(PlanningDraftStatus))
    def test_all_statuses_constructible(self, status):
        """两态均可构造：构造器仅校验状态类型，不封锁词表。"""
        draft = PlanningDraft(
            draft_id="draft-x", thread_id="t", actor_user_id="u",
            status=status,
            requirements=PlanningRequirements(),
            manual_preferences=(), favorite_preferences=(),
            version=1, created_at="now", updated_at="now",
        )
        assert draft.status is status

    def test_non_enum_status_rejected(self):
        with pytest.raises(HarnessRuntimeError) as exc_info:
            PlanningDraft(
                draft_id="draft-x", thread_id="t", actor_user_id="u",
                status="ready",  # type: ignore[arg-type]
                requirements=PlanningRequirements(),
                manual_preferences=(), favorite_preferences=(),
                version=1, created_at="now", updated_at="now",
            )
        assert exc_info.value.code is ErrorCode.VALIDATION_ERROR


# ── 状态转移表（fail-closed） ────────────────────────────────────────────

class TestStatusTransitions:

    def test_allowed_transitions_accepted(self):
        validate_status_transition(
            PlanningDraftStatus.COLLECTING, PlanningDraftStatus.READY)
        validate_status_transition(
            PlanningDraftStatus.READY, PlanningDraftStatus.COLLECTING)

    @pytest.mark.parametrize(
        "current,target",
        [
            # 同态转移不经转移表（派生层同态幂等放行），校验层拒绝。
            (PlanningDraftStatus.COLLECTING, PlanningDraftStatus.COLLECTING),
            (PlanningDraftStatus.READY, PlanningDraftStatus.READY),
        ],
    )
    def test_forbidden_transitions_rejected(self, current, target):
        with pytest.raises(HarnessRuntimeError) as exc_info:
            validate_status_transition(current, target)
        assert exc_info.value.code is ErrorCode.VALIDATION_ERROR
        assert "转移不合法" in str(exc_info.value)

    def test_every_status_has_transition_row(self):
        for status in PlanningDraftStatus:
            assert status in _ALLOWED_STATUS_TRANSITIONS

    def test_clearing_preference_source_keeps_ready_when_critical_present(self):
        """偏好来源是非关键项：清空收藏/偏好不把已具备关键条件的草稿退回待补充。"""
        draft = _apply(_draft(favorites=[_entry()]))
        assert draft.status is PlanningDraftStatus.READY
        updated = apply_field_updates(
            draft,
            [{"field": "special_requests", "value": "不吃辣", "source": "user_input"}],
            manual_entries=[], favorite_entries=[],
        )
        assert updated.status is PlanningDraftStatus.READY
        readiness = compute_readiness(updated)
        assert readiness.ready is True
        assert readiness.has_preference_source is False
        assert updated.version == draft.version + 1

    def test_new_draft_starts_collecting(self):
        assert _draft(favorites=[_entry()]).status is PlanningDraftStatus.COLLECTING


# ── 稳定 heritage identity ───────────────────────────────────────────────

class TestHeritageIdentity:
    @pytest.mark.parametrize("value", [
        "heritage-1", "heritage-42", "heritage-1234567890",
    ])
    def test_valid_ids(self, value):
        assert validate_heritage_id(value) == value

    @pytest.mark.parametrize("value", [
        "heritage-0", "heritage-", "heritage", "heritage-abc", "HERITAGE-1",
        "heritage-1.5", "heritage-01", "heritage-12345678901", "", "1",
        "heritage-1 ", None, 42,
    ])
    def test_invalid_ids_rejected(self, value):
        with pytest.raises(HarnessRuntimeError) as exc_info:
            validate_heritage_id(value)
        assert exc_info.value.code is ErrorCode.VALIDATION_ERROR
        assert "非遗项目 ID 格式不合法" in str(exc_info.value)


# ── 收藏 allow-list 投影 ─────────────────────────────────────────────────

class TestUserFavoriteEntry:
    def test_name_is_stripped(self):
        assert _entry(name="  皮影  ").name == "皮影"

    def test_blank_name_rejected(self):
        with pytest.raises(HarnessRuntimeError):
            _entry(name="   ")

    def test_non_string_category_becomes_empty(self):
        assert _entry(category=None).category == ""

    def test_empty_image_ref_becomes_none(self):
        assert _entry().image_ref.startswith("/media/")
        entry = UserFavoriteEntry(
            heritage_id="heritage-2", name="泥塑", category="", region="",
            image_ref="", is_public=True,
        )
        assert entry.image_ref is None

    def test_immutable(self):
        entry = _entry()
        with pytest.raises(AttributeError):
            entry.name = "改名"

    def test_is_public_false_allowed_on_entry(self):
        assert _entry(is_public=False).is_public is False


# ── 手动勾选逐项验证 ─────────────────────────────────────────────────────

class TestSelectionValidation:
    def test_valid_selection_preserves_order(self):
        favorites = [_entry("heritage-3"), _entry("heritage-1")]
        selected = validate_selection_input(
            ["heritage-3", "heritage-1"], favorites
        )
        assert [e.heritage_id for e in selected] == ["heritage-3", "heritage-1"]

    def test_empty_selection_ok(self):
        assert validate_selection_input([], [_entry()]) == ()

    def test_bad_format_rejected(self):
        with pytest.raises(HarnessRuntimeError) as exc_info:
            validate_selection_input(["heritage-0"], [_entry()])
        assert exc_info.value.code is ErrorCode.VALIDATION_ERROR

    def test_not_in_favorites_rejected(self):
        with pytest.raises(HarnessRuntimeError) as exc_info:
            validate_selection_input(["heritage-99"], [_entry()])
        assert "所选项目不在当前用户收藏中" in str(exc_info.value)

    def test_not_public_rejected(self):
        with pytest.raises(HarnessRuntimeError) as exc_info:
            validate_selection_input(
                ["heritage-1"], [_entry(is_public=False)]
            )
        assert "所选项目当前不可用" in str(exc_info.value)

    def test_duplicate_rejected(self):
        with pytest.raises(HarnessRuntimeError):
            validate_selection_input(
                ["heritage-1", "heritage-1"], [_entry()]
            )

    def test_all_or_nothing(self):
        """任何一项失败整体拒绝（不部分接受）。"""
        favorites = [_entry("heritage-1"), _entry("heritage-2")]
        with pytest.raises(HarnessRuntimeError):
            validate_selection_input(
                ["heritage-1", "heritage-999"], favorites
            )


# ── 受控字段 spec ────────────────────────────────────────────────────────

class TestFieldSpec:
    def test_required_field_names_fixed_order(self):
        """当前就绪门槛使用行程所需的五项最低事实。"""
        assert REQUIRED_FIELD_NAMES == (
            "departure_location", "travel_days", "travel_mode",
            "companion_count", "budget_range",
        )

    def test_with_update_returns_new_instance(self):
        req = PlanningRequirements()
        updated = req.with_update("travel_mode", "charter", "choice_card")
        assert req.value_of("travel_mode") is None
        assert updated.value_of("travel_mode") == "charter"
        assert updated.source_of("travel_mode") == "choice_card"

    def test_unknown_field_rejected(self):
        with pytest.raises(Exception, match="未知字段"):
            PlanningRequirements().with_update("unknown_location", "西安", "user_input")

    def test_invalid_enum_rejected(self):
        with pytest.raises(Exception, match="受控词表"):
            PlanningRequirements().with_update(
                "travel_mode", "rocket", "choice_card"
            )

    @pytest.mark.parametrize("value", ["3", 3.0, True, None])
    def test_travel_days_requires_int(self, value):
        with pytest.raises(Exception, match="类型不合法"):
            PlanningRequirements().with_update(
                "travel_days", value, "user_input"
            )

    @pytest.mark.parametrize("value", [0, 16, -1])
    def test_travel_days_range(self, value):
        with pytest.raises(Exception, match="超出范围"):
            PlanningRequirements().with_update(
                "travel_days", value, "user_input"
            )

    def test_companion_count_range(self):
        with pytest.raises(Exception):
            PlanningRequirements().with_update(
                "companion_count", 51, "user_input"
            )

    def test_departure_location_blank_rejected(self):
        with pytest.raises(Exception, match="不能为空"):
            PlanningRequirements().with_update(
                "departure_location", "   ", "user_input"
            )

    def test_departure_location_too_long_rejected(self):
        with pytest.raises(Exception, match="超长"):
            PlanningRequirements().with_update(
                "departure_location", "西" * 51, "user_input"
            )

    def test_special_requests_too_long_rejected(self):
        with pytest.raises(Exception, match="超长"):
            PlanningRequirements().with_update(
                "special_requests", "长" * 201, "user_input"
            )

    def test_special_requests_control_chars_stripped(self):
        updated = PlanningRequirements().with_update(
            "special_requests", "  无障碍\t需求 ", "user_input"
        )
        # 非可打印字符被剥除（不替换为空格）；首尾空白 strip。
        assert updated.value_of("special_requests") == "无障碍需求"

    def test_default_source_only_for_plan_date(self):
        with pytest.raises(Exception, match="default 来源仅适用于"):
            PlanningRequirements().with_update(
                "travel_mode", "charter", "default"
            )

    def test_client_cannot_use_default_even_for_plan_date_via_service_path(self):
        """domain 允许 plan_date+default（服务端创建专用）；service 层
 schema 拒绝客户端提交（API 测试锁定）。"""
        req = PlanningRequirements().with_update(
            "plan_date", "2026-10-01", "default"
        )
        assert req.source_of("plan_date") == "default"

    @pytest.mark.parametrize("value", ["2026-13-01", "2026/09/17", "明天",
                                       "2026-02-30", 20260917])
    def test_plan_date_format_rejected(self, value):
        with pytest.raises(Exception):
            PlanningRequirements().with_update(
                "plan_date", value, "user_input"
            )

    def test_interests_string_normalized_to_tuple(self):
        updated = PlanningRequirements().with_update(
            "interests", "food", "user_input"
        )
        assert updated.value_of("interests") == ("food",)

    def test_interests_empty_rejected(self):
        with pytest.raises(Exception):
            PlanningRequirements().with_update(
                "interests", [], "user_input"
            )

    def test_interests_duplicates_rejected(self):
        with pytest.raises(Exception):
            PlanningRequirements().with_update(
                "interests", ["food", "food"], "user_input"
            )

    def test_interests_invalid_value_rejected(self):
        with pytest.raises(Exception, match="受控词表"):
            PlanningRequirements().with_update(
                "interests", ["shopping"], "user_input"
            )

    @pytest.mark.parametrize("value, expected", [
        ("安塞腰鼓", ("安塞腰鼓",)),
        (["安塞腰鼓", "陕北说书"], ("安塞腰鼓", "陕北说书")),
        ([" 安塞腰鼓 ", "陕北说书"], ("安塞腰鼓", "陕北说书")),
    ])
    def test_heritage_interests_string_and_array_written(self, value, expected):
        updated = PlanningRequirements().with_update(
            "heritage_interests", value, "user_input"
        )
        assert updated.value_of("heritage_interests") == expected

    @pytest.mark.parametrize("value", [
        [], (), "", "   ", [""], ["  "], ["安塞腰鼓", "安塞腰鼓"],
        ["安塞腰鼓", " 安塞腰鼓 "], ["x" * 41], [123],
        [f"项目{i}" for i in range(11)], 123,
    ])
    def test_heritage_interests_invalid_values_rejected(self, value):
        with pytest.raises(FieldSpecError):
            PlanningRequirements().with_update(
                "heritage_interests", value, "user_input"
            )

    def test_heritage_interests_max_ten_items_accepted(self):
        values = [f"项目{i}" for i in range(10)]
        updated = PlanningRequirements().with_update(
            "heritage_interests", values, "user_input"
        )
        assert updated.value_of("heritage_interests") == tuple(values)

    def test_heritage_interests_storage_round_trip_and_legacy_without_field(self):
        req = PlanningRequirements().with_update(
            "heritage_interests", ["安塞腰鼓", "陕北说书"], "user_input")
        restored = PlanningRequirements.from_storage(req.as_storage_dict())
        assert restored == req
        assert restored.value_of("heritage_interests") == ("安塞腰鼓", "陕北说书")
        # 旧数据没有该字段：正常加载，值为 None。
        legacy = {"travel_mode": {"value": "self_driving", "source": "user_input"}}
        old = PlanningRequirements.from_storage(legacy)
        assert old.value_of("heritage_interests") is None
        assert "heritage_interests" not in old.as_storage_dict()

    def test_storage_round_trip(self):
        req = PlanningRequirements({
            "plan_date": {"value": "2026-09-17", "source": "default"},
        }).with_update("travel_mode", "charter", "choice_card")
        restored = PlanningRequirements.from_storage(req.as_storage_dict())
        assert restored == req

    def test_storage_structure_rejected(self):
        with pytest.raises(HarnessRuntimeError):
            PlanningRequirements({"travel_mode": {"value": "charter"}})


# ── 就绪判定 ─────────────────────────────────────────────────────────────

class TestReadiness:
    def test_selection_cancel_preserves_autonomous_favorites_mode(self):
        draft = _apply(_draft(favorites=[_entry()]))
        assert compute_readiness(draft).ready
        chosen = _apply(draft, manual_entries=(_entry(),), favorite_entries=())
        assert compute_readiness(chosen).ready
        cleared = _apply(chosen, manual_entries=(), favorite_entries=(_entry(),))
        assert compute_readiness(cleared).ready
        assert compute_readiness(cleared).missing_labels == ()
        assert "收藏是偏好参考" in render_planning_guidance(
            cleared, compute_readiness(cleared))

    def test_fresh_draft_missing_five_fields_in_fixed_order(self):
        draft = _draft(favorites=[_entry()])
        readiness = compute_readiness(draft)
        assert readiness.missing_fields == REQUIRED_FIELD_NAMES
        assert list(readiness.missing_labels) == [
            FIELD_LABELS[f] for f in REQUIRED_FIELD_NAMES
        ]
        assert readiness.ready is False
        assert readiness.has_preference_source is True  # 其余收藏快照非空

    def test_default_date_annotated_in_summary(self):
        draft = _draft(today=date(2026, 9, 16))
        line = next(
            line for line in compute_readiness(draft).summary_lines
            if line.startswith("出发日期")
        )
        assert line == "出发日期：2026-09-17（暂按默认安排，可随时修改）"

    def test_default_date_is_tomorrow(self):
        today = date(2026, 9, 16)
        assert default_plan_date(today) == (today + timedelta(days=1)).isoformat()

    def test_fields_filled_but_no_preference_source_still_ready(self):
        """偏好未定不阻塞：五项条件（含关键路线条件）齐备即可进入 READY。"""
        draft = _draft()  # 无收藏、无勾选
        draft = _apply(draft)
        readiness = compute_readiness(draft)
        assert readiness.missing_fields == ()
        assert readiness.has_preference_source is False
        assert readiness.ready is True

    def test_non_critical_missing_fields_do_not_block_ready(self):
        """只具备出发地/天数/出行方式时 ready=True；同行人数/预算/偏好只是建议补充。"""
        draft = _draft()
        updated = apply_field_updates(draft, [
            {"field": "departure_location", "value": "西安市", "source": "user_input"},
            {"field": "travel_days", "value": 3, "source": "user_input"},
            {"field": "travel_mode", "value": "public_transport", "source": "user_input"},
        ])
        readiness = compute_readiness(updated)
        assert readiness.ready is True
        assert "全程总预算范围" in readiness.missing_labels
        assert "同行人数" in readiness.missing_labels
        assert critical_missing_labels(readiness) == ()
        assert "出行偏好" in planning_missing_labels(readiness)

    def test_interests_count_as_preference_source(self):
        draft = _draft()
        draft = _apply(draft, ("interests", "food", "user_input"))
        readiness = compute_readiness(draft)
        assert readiness.has_preference_source is True
        assert readiness.ready is True
        assert readiness.missing_labels == ()

    def test_ready_with_manual_preferences(self):
        draft = _draft(favorites=[_entry()], selected=["heritage-1"])
        draft = _apply(draft)
        readiness = compute_readiness(draft)
        assert readiness.ready is True
        assert any("本次希望尽量纳入" in line
                   for line in readiness.summary_lines)

    def test_interests_summary_uses_chinese_labels(self):
        """摘要行的主题偏好不得漏出 raw 词表值（"food"）。

        模型可能从 FIELD_INPUT_VALUES 取了英文键，展示层必须经 _INTEREST_LABELS
        本地化为中文标签（词表键本身保持英文稳定值）。
        """
        draft = _draft(favorites=[_entry()])
        draft = _apply(draft, ("interests", ["food", "photography"], "user_input"))
        lines = [line for line in compute_readiness(draft).summary_lines
                 if line.startswith("主题偏好")]
        assert lines and "美食" in lines[0] and "摄影" in lines[0]
        assert "food" not in lines[0] and "photography" not in lines[0]

    def test_destination_is_visible_but_not_required_or_a_preference(self):
        draft = _draft(favorites=[])
        before = compute_readiness(_apply(draft))
        changed = _apply(draft, ("destination", "渭南", "user_input"))
        after = compute_readiness(changed)
        assert "目的地：渭南" in after.summary_lines
        assert before.pending_fields == after.pending_fields
        assert before.has_preference_source == after.has_preference_source

    def test_heritage_interests_summary_shows_names_after_interests(self):
        draft = _draft(favorites=[_entry()])
        draft = _apply(draft,
                       ("interests", "performance", "user_input"),
                       ("heritage_interests", ["安塞腰鼓", "陕北说书"], "user_input"))
        lines = compute_readiness(draft).summary_lines
        names = [line for line in lines if line.startswith("具体非遗项目兴趣")]
        assert names == ["具体非遗项目兴趣：安塞腰鼓、陕北说书"]
        assert lines.index(names[0]) > next(
            i for i, line in enumerate(lines) if line.startswith("主题偏好"))
        assert compute_readiness(draft).has_preference_source is True

    def test_rest_favorites_count_as_preference_source(self):
        draft = _draft(favorites=[_entry("heritage-2"), _entry("heritage-1")])
        draft = _apply(draft, manual_entries=(), favorite_entries=(
            _entry("heritage-2"), _entry("heritage-1"),
        ))
        readiness = compute_readiness(draft)
        assert readiness.ready is True
        assert readiness.missing_fields == ()
        assert any("2 项收藏将作为偏好参考" in line
                   for line in readiness.summary_lines)

    def test_summary_line_for_user_input_date_has_no_default_note(self):
        draft = _draft(favorites=[_entry()])
        draft = _apply(draft, ("plan_date", "2026-10-01", "user_input"))
        line = next(
            line for line in compute_readiness(draft).summary_lines
            if line.startswith("出发日期")
        )
        assert line == "出发日期：2026-10-01"
        assert "暂按默认安排" not in line

    def test_user_input_travel_days_summary_has_no_system_note(self):
        """复现 Thread 回归：travel_days 来源为用户明确输入时，摘要不得标
        「系统推测」——来源展示只按 source/basis，compute_readiness 不
        自行把明确来源改判成系统推测。"""
        draft = _draft(favorites=[_entry()])
        draft = apply_field_updates(draft, [
            {"field": "travel_days", "value": 9, "source": "user_input"},
        ])
        line = next(
            line for line in compute_readiness(draft).summary_lines
            if line.startswith("行程天数")
        )
        assert line == "行程天数：9"

    def test_inferred_travel_days_summary_keeps_system_note(self):
        """对照：同一字段来源 inferred 时摘要保留「系统推测」标注。"""
        draft = _draft(favorites=[_entry()])
        draft = apply_field_updates(draft, [
            {"field": "travel_days", "value": 9, "source": "inferred",
             "basis": "model_assumption"},
        ])
        line = next(
            line for line in compute_readiness(draft).summary_lines
            if line.startswith("行程天数")
        )
        assert "系统推测" in line


# ── 受控选择卡目录 ───────────────────────────────────────────────────────

class TestChoiceCards:
    def test_fresh_draft_card_catalog_order(self):
        """每次只呈现当前缺失的第一项必填卡，并提供收藏多选卡。"""
        draft = _draft(favorites=[_entry()])
        cards = build_choice_cards(draft, [_entry()])
        assert [c.card_id for c in cards] == [
            "card_departure_location", "card_favorites",
        ]

    def test_kinds(self):
        draft = _draft(favorites=[_entry()])
        cards = {c.card_id: c for c in build_choice_cards(draft, [_entry()])}
        assert cards["card_departure_location"].kind == "custom"
        assert cards["card_favorites"].kind == "favorites"
        assert cards["card_favorites"].allow_multiple is True

    def test_filled_fields_no_longer_carded(self):
        draft = _draft(favorites=[_entry()])
        draft = apply_field_updates(draft, [
            {"field": "travel_mode", "value": "charter", "source": "choice_card"},
        ])
        ids = [c.card_id for c in build_choice_cards(draft, [_entry()])]
        assert "card_travel_mode" not in ids
        assert "card_departure_location" in ids

    def test_favorites_card_options_from_allow_list(self):
        favorites = [_entry("heritage-2", "凤翔泥塑"), _entry("heritage-1", "皮影")]
        draft = _draft(favorites=favorites)
        favorites_card = next(
            c for c in build_choice_cards(draft, favorites)
            if c.card_id == "card_favorites"
        )
        assert favorites_card.options == (
            {"value": "heritage-2", "label": "凤翔泥塑"},
            {"value": "heritage-1", "label": "皮影"},
        )

    def test_enum_options_are_controlled_vocabulary(self):
        draft = apply_field_updates(_draft(), [
            {"field": "departure_location", "value": "西安市", "source": "user_input"},
            {"field": "travel_days", "value": 3, "source": "user_input"},
        ])
        travel_mode = next(
            c for c in build_choice_cards(draft, [])
            if c.card_id == "card_travel_mode"
        )
        assert [o["value"] for o in travel_mode.options] == [
            "self_driving", "public_transport", "charter", "taxi", "undecided",
        ]

    def test_card_rejects_unknown_kind(self):
        with pytest.raises(HarnessRuntimeError):
            PlanningChoiceCard(
                card_id="card_x", kind="free_text", field=None,
                prompt="p", options=(),
            )


# ── 应用更新 / 状态派生 / 优先级 ─────────────────────────────────────────

class TestResolveFieldAnswer:
    """``ask_user`` 答案 → 受控值的确定性转换。

 转换只在**无歧义**时成立；失败返回 ``(False, None)``，调用方按「本次
 不写草稿」降级——本函数不猜测、不清洗（不阻断对话）。
 """

    def test_enum_accepts_controlled_value(self):
        assert resolve_field_answer("travel_mode", "self_driving") == (
            True, "self_driving",
        )

    @pytest.mark.parametrize(
        "field,label,value",
        [
            ("travel_mode", "自驾", "self_driving"),
            ("travel_mode", "还没想好", "undecided"),
            ("companion_group", "家庭出行", "family"),
            ("budget_tier", "品质优先", "premium"),
            ("pace", "深度紧凑", "intensive"),
        ],
    )
    def test_enum_accepts_standard_label(self, field, label, value):
        """标准中文说法逐字取自受控选项表（模型照抄的同一份）。"""
        assert resolve_field_answer(field, label) == (True, value)

    def test_enum_covers_every_option_in_table(self):
        """选项表每一项都能反查——渲染与反查同源，不得有对不上的项。"""
        for field, options in FIELD_CHOICE_OPTIONS.items():
            for value, label in options:
                assert resolve_field_answer(field, label) == (True, value)

    def test_enum_rejects_unknown_text(self):
        assert resolve_field_answer("travel_mode", "随便走走") == (False, None)

    def test_enum_rejects_cross_field_label(self):
        """别的字段的中文说法不得跨字段命中。"""
        assert resolve_field_answer("pace", "自驾") == (False, None)

    def test_int_accepts_plain_digits(self):
        assert resolve_field_answer("travel_days", "5") == (True, 5)

    @pytest.mark.parametrize(
        "field,answer,expected",
        [
            ("travel_days", "3天", 3),
            ("travel_days", "5日", 5),
            ("travel_days", "3 天", 3),
            ("companion_count", "2人", 2),
            ("companion_count", "4位", 4),
        ],
    )
    def test_int_accepts_declared_unit_suffix(self, field, answer, expected):
        """带**已声明**单位的数字照收（真实模型实测：天数问题 3/3 次给的
 都是「3天」这类选项，不收则必填项永远写不进草稿）。"""
        assert resolve_field_answer(field, answer) == (True, expected)

    @pytest.mark.parametrize(
        "field,answer",
        [
            ("travel_days", "3天左右"),   # 限定词：可能是 3 也可能是 4
            ("travel_days", "7天及以上"),  # 区间：不是单值
            ("travel_days", "约3天"),
            ("travel_days", "3周"),       # 未声明的单位
            ("travel_days", "3人"),       # 别的字段的单位，不跨字段命中
            ("companion_count", "2天"),
            ("travel_days", "天"),
        ],
    )
    def test_int_rejects_hedged_or_undeclared_unit(self, field, answer):
        """剥掉已声明单位后仍须纯数字：带限定词/区间的照旧拒绝——这是去
 单位，不是猜区间（「不清洗不猜测」原则不回退）。"""
        assert resolve_field_answer(field, answer) == (False, None)

    @pytest.mark.parametrize("answer", ["0", "16", "-1", "1.5", "abc"])
    def test_int_rejects_out_of_range_or_non_numeric(self, answer):
        assert resolve_field_answer("travel_days", answer) == (False, None)

    @pytest.mark.parametrize("answer,expected", [("1", 1), ("15", 15)])
    def test_int_accepts_range_bounds(self, answer, expected):
        assert resolve_field_answer("travel_days", answer) == (True, expected)

    def test_open_text_fields_are_not_auto_written(self):
        """开放文本字段的自由答案不推测语义：由模型按命题调用 update_draft。"""
        for field, answer in (
            ("departure_location", " 西安市 "),
            ("budget_range", "3500元左右"),
            ("special_requests", "少爬山"),
        ):
            assert resolve_field_answer(field, answer) == (False, None), field

    def test_multivalue_interests_are_converted_from_standard_labels(self):
        """interests 按标准中文标签或受控值逐项反查；任一未知/重复不写。"""
        assert resolve_field_answer("interests", "摄影") == (True, ("photography",))
        assert resolve_field_answer("interests", "演艺演出、手作工艺") == (
            True, ("performance", "crafts"))
        assert resolve_field_answer("interests", "performance") == (True, ("performance",))
        assert resolve_field_answer("interests", "摄影、随便") == (False, None)
        assert resolve_field_answer("interests", "摄影、摄影") == (False, None)

    def test_heritage_interests_only_recorded_from_options(self):
        options = ("安塞腰鼓", "陕北说书")
        assert resolve_field_answer("heritage_interests", "安塞腰鼓") == (False, None)
        assert resolve_field_answer(
            "heritage_interests", "安塞腰鼓", options=options) == (True, options[:1])
        for answer in ("安塞腰鼓、陕北说书", " 安塞腰鼓 , 陕北说书 ",
                       "安塞腰鼓/陕北说书", "安塞腰鼓  陕北说书"):
            assert resolve_field_answer(
                "heritage_interests", answer, options=options) == (True, options)

    @pytest.mark.parametrize("answer", [
        "", "   ", "安塞腰鼓、安塞腰鼓", "安塞腰鼓、" + "x" * 41,
        "、".join(f"项目{i}" for i in range(11)),
    ])
    def test_heritage_interests_answer_rejects_bad_values(self, answer):
        assert resolve_field_answer(
            "heritage_interests", answer, options=answer.split("、")) == (False, None)

    def test_declared_recordable_set_matches_actual_behaviour(self):
        """``FIELD_ANSWER_FIELDS`` 与 ``resolve_field_answer`` 的实际接受
范围一致：仅受控枚举/整数、interests 与 heritage_interests 自动落库；
开放文本字段与 plan_date 不自动写，由模型按命题调用 update_draft。"""
        probes = {
            "travel_mode": "自驾", "companion_group": "家庭出行",
            "budget_tier": "标准", "pace": "轻松悠闲",
            "travel_days": "3", "companion_count": "2",
            "departure_location": "西安市", "destination": "渭南", "special_requests": "少爬山",
            "interests": "摄影", "heritage_interests": "安塞腰鼓",
            "plan_date": "2026-10-01",
            "budget_range": "全程预算暂不确定",
            "time_windows": "1@09:00-10:00", "self_arranged": "往返",
            "experience_request": "想跟师傅学剪纸",
        }
        assert set(probes) == set(FIELD_LABELS)
        for field, answer in probes.items():
            ok, _ = resolve_field_answer(field, answer, options=(answer,))
            assert ok is (field in FIELD_ANSWER_FIELDS), field
        assert FIELD_ANSWER_FIELDS.isdisjoint({
            "departure_location", "destination", "budget_range", "special_requests", "plan_date"})

    def test_unknown_field_rejected(self):
        """自造字段名（冒烟中模型确实会写 departure_place）一律不写。"""
        assert resolve_field_answer("departure_place", "西安") == (False, None)

    @pytest.mark.parametrize("answer", ["", "   "])
    def test_blank_answer_rejected(self, answer):
        assert resolve_field_answer("travel_mode", answer) == (False, None)

    def test_resolved_value_is_writable(self):
        """转换结果必须能直接过领域校验——两端不得脱节。"""
        draft = _draft(favorites=[_entry()])
        for field, answer in [
            ("travel_mode", "自驾"),
            ("travel_days", "3"),
            ("interests", "摄影"),
        ]:
            ok, value = resolve_field_answer(field, answer)
            assert ok, (field, answer)
            draft = apply_field_updates(
                draft,
                [{"field": field, "value": value, "source": "user_input"}],
            )
        assert draft.requirements.entries["travel_mode"]["value"] == "self_driving"
        assert draft.requirements.entries["travel_days"]["value"] == 3
        assert draft.requirements.entries["interests"]["value"] == ("photography",)


class TestApplyUpdates:
    def test_version_increments_and_original_unchanged(self):
        draft = _draft(favorites=[_entry()])
        updated = apply_field_updates(draft, [
            {"field": "travel_mode", "value": "charter", "source": "choice_card"},
        ])
        assert updated.version == draft.version + 1
        assert draft.version == 1
        assert draft.requirements.value_of("travel_mode") is None

    def test_status_derives_to_ready(self):
        draft = _draft(favorites=[_entry()], selected=["heritage-1"])
        ready = _apply(draft)
        assert ready.status is PlanningDraftStatus.READY

    def test_status_ready_without_preference_when_critical_present(self):
        draft = _draft()
        ready = _apply(draft)
        assert ready.status is PlanningDraftStatus.READY

    def test_manual_snapshot_rebuilt_from_entries(self):
        draft = _draft()
        updated = apply_field_updates(
            draft, [],
            manual_entries=(_entry("heritage-5"), _entry("heritage-2")),
        )
        assert [p.heritage_id for p in updated.manual_preferences] == [
            "heritage-5", "heritage-2"
        ]
        assert [p.position for p in updated.manual_preferences] == [0, 1]
        assert all(p.priority == "manual"
                   for p in updated.manual_preferences)

    def test_favorite_snapshot_sorted_by_heritage_id(self):
        draft = _draft()
        updated = apply_field_updates(
            draft, [],
            favorite_entries=(
                _entry("heritage-9"), _entry("heritage-2"),
                _entry("heritage-5"),
            ),
        )
        assert [p.heritage_id for p in updated.favorite_preferences] == [
            "heritage-2", "heritage-5", "heritage-9"
        ]
        assert all(p.priority == "favorites"
                   for p in updated.favorite_preferences)

    def test_create_draft_priority_ordering(self):
        favorites = [
            _entry("heritage-7", "A"), _entry("heritage-2", "B"),
            _entry("heritage-4", "C"),
        ]
        draft = _draft(favorites=favorites, selected=["heritage-4", "heritage-7"])
        # manual = 提交序；favorites = 其余收藏 heritage_id 升序。
        assert [p.heritage_id for p in draft.manual_preferences] == [
            "heritage-4", "heritage-7"
        ]
        assert [p.heritage_id for p in draft.favorite_preferences] == ["heritage-2"]

    def test_create_draft_default_date_source(self):
        draft = _draft(today=date(2026, 9, 16))
        assert draft.requirements.value_of("plan_date") == "2026-09-17"
        assert draft.requirements.source_of("plan_date") == "default"

    def test_create_draft_forged_selection_rejected(self):
        with pytest.raises(HarnessRuntimeError):
            _draft(favorites=[_entry()], selected=["heritage-42"])

    def test_create_draft_empty_favorites_ok(self):
        draft = _draft()
        assert draft.manual_preferences == ()
        assert draft.favorite_preferences == ()

    def test_structurally_invalid_update_rejected(self):
        draft = _draft()
        with pytest.raises(HarnessRuntimeError):
            apply_field_updates(draft, [{"value": "x", "source": "user_input"}])
        with pytest.raises(HarnessRuntimeError):
            apply_field_updates(draft, [{"field": "travel_mode", "value": "x"}])


class TestSelectionReplacementSemantics:
    """勾选全量替换三态语义：空序列表示清空勾选，不等于未提交更新。

 提交空数组时须清空 manual_preferences，不能按序列真假值忽略；
 其余收藏按当前选择重算，避免同一项目同时落入手动与其余收藏两层。
 """

    FAVORITES = [
        _entry("heritage-3", "皮影"), _entry("heritage-1", "泥塑"),
        _entry("heritage-2", "剪纸"),
    ]

    def _rebuild(self, draft, selected_ids, favorites=None):
        """模拟服务层路径：实时收藏 → 手动/其余拆分 → apply（纯 domain 等价）。"""
        favorites = self.FAVORITES if favorites is None else favorites
        selected = validate_selection_input(selected_ids, favorites)
        selected_set = {e.heritage_id for e in selected}
        rest = tuple(
            e for e in favorites if e.heritage_id not in selected_set
        )
        return apply_field_updates(
            draft, [], manual_entries=selected, favorite_entries=rest,
        )

    def test_empty_list_clears_all_manual_selections(self):
        draft = _draft(favorites=self.FAVORITES, selected=["heritage-2", "heritage-1"])
        cleared = self._rebuild(draft, [])
        assert cleared.manual_preferences == ()
        assert cleared.version == draft.version + 1

    def test_cleared_items_move_to_favorites_layer_exclusively(self):
        draft = _draft(favorites=self.FAVORITES, selected=["heritage-2", "heritage-1"])
        cleared = self._rebuild(draft, [])
        manual_ids = {p.heritage_id for p in cleared.manual_preferences}
        favorite_ids = {p.heritage_id for p in cleared.favorite_preferences}
        assert manual_ids.isdisjoint(favorite_ids)
        # 原手动项目回到其余收藏层（heritage_id 升序）。
        assert favorite_ids == {"heritage-1", "heritage-2", "heritage-3"}
        assert [p.heritage_id for p in cleared.favorite_preferences] == [
            "heritage-1", "heritage-2", "heritage-3",
        ]

    def test_deselect_one_of_many_preserves_order(self):
        draft = _draft(favorites=self.FAVORITES, selected=["heritage-3", "heritage-1", "heritage-2"])
        updated = self._rebuild(draft, ["heritage-3", "heritage-2"])
        assert [p.heritage_id for p in updated.manual_preferences] == [
            "heritage-3", "heritage-2",
        ]
        assert [p.heritage_id for p in updated.favorite_preferences] == ["heritage-1"]

    def test_reselect_restores_manual_priority(self):
        draft = _draft(favorites=self.FAVORITES, selected=["heritage-1"])
        cleared = self._rebuild(draft, [])
        restored = self._rebuild(cleared, ["heritage-1"])
        assert [p.heritage_id for p in restored.manual_preferences] == ["heritage-1"]
        assert [p.heritage_id for p in restored.favorite_preferences] == [
            "heritage-2", "heritage-3",
        ]

    def test_empty_favorites_user_empty_list_semantics(self):
        draft = _draft(favorites=[], selected=[])
        cleared = self._rebuild(draft, [], favorites=[])
        assert cleared.manual_preferences == ()
        assert cleared.favorite_preferences == ()
        # 同值更新（空收藏提交空勾选）不推进版本；确有变化时才由
        # test_empty_list_clears_all_manual_selections 覆盖 +1。
        assert cleared.version == draft.version

    def test_no_selection_update_keeps_snapshot_untouched(self):
        draft = _draft(favorites=self.FAVORITES, selected=["heritage-1"])
        updated = apply_field_updates(draft, [
            {"field": "departure_location", "value": "西安", "source": "user_input"},
        ])
        assert [p.heritage_id for p in updated.manual_preferences] == ["heritage-1"]
        assert [p.heritage_id for p in updated.favorite_preferences] == [
            "heritage-2", "heritage-3",
        ]

    def test_field_only_update_does_not_clear_selection(self):
        """仅更新字段而未传勾选时，不得误清手动勾选。"""
        draft = _draft(favorites=self.FAVORITES, selected=["heritage-1", "heritage-2"])
        updated = _apply(draft)
        assert [p.heritage_id for p in updated.manual_preferences] == [
            "heritage-1", "heritage-2",
        ]

    def test_forged_id_still_rejected_on_replacement(self):
        with pytest.raises(HarnessRuntimeError):
            self._rebuild(_draft(favorites=self.FAVORITES), ["heritage-99"])

    def test_not_public_entry_rejected_on_replacement(self):
        favorites = [_entry("heritage-1", is_public=False)]
        with pytest.raises(HarnessRuntimeError):
            validate_selection_input(["heritage-1"], favorites)

    def test_duplicate_ids_rejected_on_replacement(self):
        with pytest.raises(HarnessRuntimeError):
            validate_selection_input(["heritage-1", "heritage-1"], self.FAVORITES)


# ── 引导文本 / start gate ────────────────────────────────────────────────

class TestGuidanceAndStartGate:
    def test_guidance_deterministic(self):
        draft = _draft(favorites=[_entry()], selected=["heritage-1"])
        readiness = compute_readiness(draft)
        assert (render_planning_guidance(draft, readiness)
                == render_planning_guidance(draft, readiness))

    def test_guidance_contains_summary_missing_and_rules(self):
        """状态文本只陈述事实；不再规定提问/检索/编辑顺序。"""
        draft = _draft(favorites=[_entry()])
        text = render_planning_guidance(draft, compute_readiness(draft))
        assert "出发日期：2026-09-17" in text
        assert "建议补充（不阻塞）：" in text
        assert "关键条件未确认" in text
        # 工作流 SOP 已移交技能；domain 只留状态事实与 UI 事实
        assert "ask_user" not in text and "不要批量查询" not in text
        assert "真实工具" not in text and "相关工具" not in text
        assert "生成攻略" in text

    def test_guidance_does_not_leak_draft_json(self):
        draft = _draft(favorites=[_entry()])
        text = render_planning_guidance(draft, compute_readiness(draft))
        # 二期：draft_id（系统生成 UUID，update_draft 工具定位用）
        # 是引导文本的唯一显式标识，不算泄漏；草稿 JSON 原文仍禁止输出。
        assert "草稿 draft-1" in text
        assert "{" not in text and "}" not in text
        assert "requirements" not in text

    def test_no_draft_guidance_directs_to_start_planning(self):
        """零草稿引导（规划自发起）：给出可行动作，并划定「仅咨询不建草稿」边界。

 零草稿场景注入起始引导，避免模型对规划链路无感知；工作流细节（何时调
 start_planning、如何记录条件）由技能承载，domain 只留状态事实与 UI 事实。
 """
        text = render_no_draft_guidance()
        assert text == render_no_draft_guidance()  # 确定性（无模型参与）
        # domain 不含工作流 SOP
        assert "start_planning" not in text
        assert "edit_working_draft" not in text
        # 技能里包含该 SOP（单一来源）
        from Agent.prompts.skill_loader import FileSystemSkillLoader
        skill = FileSystemSkillLoader().load("travel-planning")
        assert "start_planning" in skill.body
        assert "replace_itinerary_days" in skill.body

    def test_guidance_names_the_actual_ui_affordances(self):
        """模型必须知道页面上有哪些可点入口，且名字是真的。

 引导逐项列出工作台可点入口及其准确名称，避免模型说出页面上不存在的
 操作名；同时明确「由用户点击」这一层语义边界。
 """
        draft = _draft(favorites=[_entry()])
        text = render_planning_guidance(draft, compute_readiness(draft))
        for name in (START_BUTTON_NAME, REPORTS_PANEL_NAME, DRAFT_PANEL_NAME):
            assert name in text, name
        # 制作攻略不再次排程，也不是首次获得路线的前提。
        assert "不重新排程" in text
        assert "自动保存" in text
        # 状态文本不含工具步骤与工作流 SOP
        assert "ask_user" not in text
        assert "edit_working_draft" not in render_no_draft_guidance()

    def test_planning_ui_affordance_names_match_frontend(self):
        """同源守卫：引导文本里的入口名必须在前端真实存在。

 服务端 ``planning.py`` 与前端 JS/HTML 各写一份按钮文案，改一处
 不改另一处就会出现「模型让用户点一个不存在的按钮」。这条测试把
 两个仓库位置的字面量钉在一起——名字变了必须两边一起改。
 """
        root = pathlib.Path(__file__).resolve().parents[4]
        draft_js = (root / "frontend/js/pages/planning-draft.js").read_text(
            encoding="utf-8")
        reports_js = (root / "frontend/js/pages/planning-reports.js").read_text(
            encoding="utf-8")
        workbench_html = (root / "frontend/pages/agent-workbench.html").read_text(
            encoding="utf-8")
        workbench_js = (
            root / "frontend/js/pages/agent-workbench.js").read_text(
                encoding="utf-8")
        # 「生成攻略」是工作台报告卡的按钮文案。
        assert START_BUTTON_NAME in workbench_js
        # 「我的规划」是工作台侧栏与报告面板的入口名。
        assert REPORTS_PANEL_NAME in draft_js
        assert REPORTS_PANEL_NAME in workbench_html
        # 「规划快照」是右栏面板快照态的标题，由 showSnapshot 运行时写进
        # #report-panel-title（草稿入口位于右栏）。断言打在 JS 的字面量上而不是
        # HTML：HTML 里出现同名文字可能只是注释，注释不构成用户看得到的入口。
        assert DRAFT_PANEL_NAME in workbench_js
        # 报告下载能力必须在报告预览模块里真实存在。
        assert "sandbox" in reports_js

    def test_start_gate_rejects_not_ready_with_details(self):
        draft = _draft()  # 无收藏、无勾选、无字段
        with pytest.raises(HarnessRuntimeError) as exc_info:
            TravelPlanningCoordinator.start_gate(draft)
        error = exc_info.value
        assert error.code is ErrorCode.VALIDATION_ERROR
        details = error.error.details or {}
        assert details["missing_fields"] == list(REQUIRED_FIELD_NAMES) + [
            "preference_source"
        ]
        assert "出行偏好" in details["missing_labels"]

    def test_start_gate_ready_returns_readiness(self):
        draft = _draft(favorites=[_entry()], selected=["heritage-1"])
        draft = _apply(draft, ("companion_count", 2, "user_input"),
                       ("budget_range", "暂不确定", "user_input"))
        readiness = TravelPlanningCoordinator.start_gate(draft)
        assert readiness.ready is True

    def test_start_gate_does_not_mutate_draft(self):
        draft = _draft(favorites=[_entry()])
        with pytest.raises(HarnessRuntimeError):
            TravelPlanningCoordinator.start_gate(draft)
        assert draft.status is PlanningDraftStatus.COLLECTING
        assert draft.version == 1


# ── 不可变值对象边界 ─────────────────────────────────────────────────────

class TestImmutability:
    def test_draft_immutable(self):
        draft = _draft(favorites=[_entry()])
        with pytest.raises(AttributeError):
            draft.status = PlanningDraftStatus.READY

    def test_requirements_immutable(self):
        req = PlanningRequirements()
        with pytest.raises(AttributeError):
            req._entries = {}

    def test_readiness_immutable(self):
        readiness = PlanningReadiness(
            ready=False, missing_fields=(), missing_labels=(),
            has_preference_source=False, summary_lines=(),
        )
        with pytest.raises(AttributeError):
            readiness.ready = True

    def test_preference_immutable(self):
        preference = FavoritePreference(
            heritage_id="heritage-1", name="皮影", category="", region="",
            image_ref=None, priority="manual", position=0,
        )
        with pytest.raises(AttributeError):
            preference.position = 5

    def test_preference_invalid_priority_rejected(self):
        with pytest.raises(HarnessRuntimeError):
            FavoritePreference(
                heritage_id="heritage-1", name="皮影", category="", region="",
                image_ref=None, priority="whatever", position=0,
            )

    def test_preference_negative_position_rejected(self):
        with pytest.raises(HarnessRuntimeError):
            FavoritePreference(
                heritage_id="heritage-1", name="皮影", category="", region="",
                image_ref=None, priority="manual", position=-1,
            )

    def test_preference_public_dict_is_allow_list(self):
        preference = FavoritePreference(
            heritage_id="heritage-1", name="皮影", category="戏剧",
            region="陕西", image_ref="/m.jpg", priority="manual", position=0,
        )
        assert set(preference.as_public_dict()) == {
            "heritage_id", "name", "category", "region", "image_ref",
            "priority", "position",
        }


class TestCriticalConditionGuidance:
    """关键条件先确认。

 缺出发地/天数/交通时 guidance 必须先要求确认；人数/预算等软条件保持
 不阻塞；用户回答后 guidance 使用实际值而非假定方案。
 """

    def test_missing_critical_fields_are_listed_without_ordering_workflow(self):
        draft = _draft(favorites=[_entry()])  # 五字段全缺
        text = render_planning_guidance(draft, compute_readiness(draft))
        assert "关键条件未确认" in text
        assert "出发地" in text and "出行方式" in text and "行程天数" in text
        # 只列事实：不再要求"先问再查"或禁止先提交行程
        assert "ask_user" not in text
        assert "不要批量查询具体路线" not in text
        assert "不要先提交完整行程" not in text

    def test_only_soft_fields_missing_stay_non_blocking(self):
        # 只填关键字段（出发地/天数/交通），人数与预算（软条件）留空
        from Agent.domain.planning_draft.planning import apply_field_updates
        soft_draft = apply_field_updates(
            _draft(favorites=[_entry()]),
            [{"field": "departure_location", "value": "西安市区", "source": "user_input"},
             {"field": "travel_days", "value": 3, "source": "user_input"},
             {"field": "travel_mode", "value": "self_driving", "source": "choice_card"}],
            manual_entries=None, favorite_entries=None,
        )
        text = render_planning_guidance(soft_draft, compute_readiness(soft_draft))
        assert "关键条件未确认" not in text
        assert "建议补充（不阻塞）" in text
        assert "同行人数" in text and "全程总预算范围" in text

    def test_answered_values_reach_guidance_not_assumptions(self):
        draft = _apply(_draft(favorites=[_entry()]))
        text = render_planning_guidance(draft, compute_readiness(draft))
        assert "西安市区" in text  # 用户实际回答
        assert "关键条件未确认" not in text


class TestCompanionConsistency:
    def _updates(self, *pairs):
        return apply_field_updates(
            _draft(), [{"field": f, "value": v, "source": "user_input"} for f, v in pairs])

    def test_couple_without_count_derives_two(self):
        updated = self._updates(("companion_group", "couple"))
        assert updated.requirements.value_of("companion_count") == 2
        assert updated.requirements.value_of("companion_group") == "couple"

    def test_solo_without_count_derives_one(self):
        updated = self._updates(("companion_group", "solo"))
        assert updated.requirements.value_of("companion_count") == 1

    def test_couple_with_three_rejected(self):
        with pytest.raises(FieldSpecError) as exc_info:
            self._updates(("companion_group", "couple"), ("companion_count", 3))
        assert "不一致" in str(exc_info.value)

    def test_solo_with_two_rejected(self):
        with pytest.raises(FieldSpecError) as exc_info:
            self._updates(("companion_group", "solo"), ("companion_count", 2))
        assert "不一致" in str(exc_info.value)

    def test_one_companion_requires_solo_group(self):
        with pytest.raises(FieldSpecError) as exc_info:
            self._updates(("companion_group", "friends"), ("companion_count", 1))
        assert "一个人" in str(exc_info.value)

    def test_family_does_not_infer_count(self):
        updated = self._updates(("companion_group", "family"))
        assert updated.requirements.value_of("companion_count") is None

    def test_withdraw_count_with_solo_group_stays_cleared(self):
        """withdraw companion_count 不得被 solo 派生覆盖回写。"""
        two = self._updates(("companion_group", "solo"))
        assert two.requirements.value_of("companion_count") == 1
        cleared = apply_field_updates(two, [
            {"field": "companion_count", "action": "withdraw"}])
        assert cleared.requirements.value_of("companion_count") is None
        assert cleared.requirements.source_of("companion_group") == "user_input"
        assert cleared.requirements.deferred == frozenset()
        repeated = apply_field_updates(cleared, [
            {"field": "companion_count", "action": "withdraw"}])
        assert repeated.version == cleared.version
        later = apply_field_updates(repeated, [
            {"field": "budget_range", "value": "1万元", "source": "user_input"}])
        assert later.requirements.value_of("companion_count") is None
        changed_group = apply_field_updates(later, [
            {"field": "companion_group", "value": "couple", "source": "user_input"}])
        assert changed_group.requirements.value_of("companion_count") == 2

    def test_withdraw_count_in_same_update_blocks_derivation_even_if_absent(self):
        changed = apply_field_updates(_draft(), [
            {"field": "companion_group", "value": "solo", "source": "user_input"},
            {"field": "companion_count", "action": "withdraw"}])
        assert changed.requirements.value_of("companion_count") is None

    def test_defer_count_lands_in_deferred_without_entry(self):
        """defer companion_count：进入暂置集合且无条目（派生不回写）。"""
        two = self._updates(("companion_group", "solo"))
        deferred = apply_field_updates(two, [
            {"field": "companion_count", "action": "defer"}])
        assert deferred.requirements.deferred == frozenset({"companion_count"})
        assert deferred.requirements.value_of("companion_count") is None
        assert deferred.requirements.value_of("companion_group") == "solo"

    def test_deferred_count_not_rederived_by_later_unrelated_update(self):
        deferred = self._updates(("companion_group", "solo"))
        deferred = apply_field_updates(deferred, [
            {"field": "companion_count", "action": "defer"}])
        later = apply_field_updates(deferred, [
            {"field": "budget_range", "value": "1万元", "source": "user_input"}])
        assert later.requirements.deferred == frozenset({"companion_count"})
        assert later.requirements.value_of("companion_count") is None

    def test_switching_group_updates_derived_count(self):
        two = self._updates(("companion_group", "couple"))
        assert two.requirements.value_of("companion_count") == 2
        one = apply_field_updates(two, [
            {"field": "companion_group", "value": "solo", "source": "choice_card"},
        ])
        assert one.requirements.value_of("companion_count") == 1
        back = apply_field_updates(one, [
            {"field": "companion_group", "value": "couple", "source": "choice_card"},
        ])
        assert back.requirements.value_of("companion_count") == 2
        family = apply_field_updates(back, [
            {"field": "companion_group", "value": "family", "source": "choice_card"},
        ])
        # 切换到不隐含人数的人群：保留用户原有人数，不擅自推断
        assert family.requirements.value_of("companion_count") == 2

    def test_switching_from_one_to_friends_requires_count_fix(self):
        one = self._updates(("companion_group", "solo"))
        with pytest.raises(FieldSpecError) as exc_info:
            apply_field_updates(one, [
                {"field": "companion_group", "value": "friends", "source": "choice_card"},
            ])
        assert "一个人" in str(exc_info.value)

    def test_historical_conflict_does_not_block_unrelated_or_favorite_updates(self):
        """存量历史草稿已有矛盾时，只改其它字段/收藏不能被交叉校验卡死。"""
        base = _draft()
        conflicting = PlanningDraft(
            draft_id=base.draft_id, thread_id=base.thread_id,
            actor_user_id=base.actor_user_id, status=base.status,
            requirements=PlanningRequirements({
                "companion_group": {"value": "couple", "source": "user_input"},
                "companion_count": {"value": 3, "source": "user_input"},
            }),
            manual_preferences=base.manual_preferences,
            favorite_preferences=base.favorite_preferences,
            version=base.version, created_at=base.created_at,
            updated_at=base.updated_at,
        )
        unrelated = apply_field_updates(conflicting, [
            {"field": "travel_days", "value": 5, "source": "user_input"},
        ])
        assert unrelated.requirements.value_of("travel_days") == 5
        assert unrelated.requirements.value_of("companion_count") == 3
        favorites_only = apply_field_updates(
            conflicting, [], manual_entries=(), favorite_entries=(_entry(),))
        assert len(favorites_only.favorite_preferences) == 1
        with pytest.raises(FieldSpecError):
            apply_field_updates(conflicting, [
                {"field": "companion_count", "value": 4, "source": "user_input"},
            ])

    def test_count_only_conflict_requires_group_fix(self):
        two = self._updates(("companion_group", "couple"))
        with pytest.raises(FieldSpecError) as exc_info:
            apply_field_updates(two, [
                {"field": "companion_count", "value": 3, "source": "user_input"},
            ])
        assert "不一致" in str(exc_info.value)

    def test_couple_makes_companion_count_not_missing(self):
        updated = self._updates(
            ("departure_location", "西安市"), ("travel_days", 6),
            ("travel_mode", "public_transport"), ("budget_range", "暂不确定"),
            ("companion_group", "couple"),
        )
        readiness = compute_readiness(updated)
        assert "同行人数" not in readiness.missing_labels


def test_same_value_user_confirmation_upgrades_source_without_lying():
    """同值但来源由 default 升级为 user_input 是有效变化，应推进版本。"""
    draft = _draft()
    plan_date = draft.requirements.entries["plan_date"]["value"]
    same = apply_field_updates(draft, [
        {"field": "plan_date", "value": plan_date, "source": "default"},
    ])
    assert same.version == draft.version
    confirmed = apply_field_updates(draft, [
        {"field": "plan_date", "value": plan_date, "source": "user_input"},
    ])
    assert confirmed.version == draft.version + 1
    assert confirmed.requirements.entries["plan_date"]["source"] == "user_input"


# ── inferred 来源与 basis（系统推测边界） ─────────────────────────────────

class TestInferredSourceAndBasis:
    def test_inferred_allowed_for_non_date_fields(self):
        updated = PlanningRequirements().with_update(
            "travel_mode", "public_transport", "inferred", "model_assumption")
        assert updated.source_of("travel_mode") == "inferred"
        assert updated.entries["travel_mode"]["basis"] == "model_assumption"

    def test_inferred_plan_date_allowed_with_basis(self):
        updated = PlanningRequirements().with_update(
            "plan_date", "2026-12-26", "inferred", "weekend_range")
        assert updated.source_of("plan_date") == "inferred"
        assert updated.entries["plan_date"]["basis"] == "weekend_range"

    def test_basis_only_allowed_on_inferred(self):
        with pytest.raises(FieldSpecError, match="仅适用于 inferred"):
            PlanningRequirements().with_update(
                "travel_mode", "charter", "user_input", "model_assumption")
        with pytest.raises(FieldSpecError, match="仅适用于 inferred"):
            PlanningRequirements().with_update(
                "plan_date", "2026-12-26", "default", "weekend_range")

    @pytest.mark.parametrize("basis", [
        "weekend", "Weekend_Range", "weekend_range ", "", 123, "day_range!",
        "x" * 41,
    ])
    def test_basis_outside_controlled_vocabulary_rejected(self, basis):
        with pytest.raises(FieldSpecError, match="受控词表"):
            PlanningRequirements().with_update(
                "travel_days", 2, "inferred", basis)

    def test_storage_round_trip_keeps_basis(self):
        req = (PlanningRequirements()
               .with_update("plan_date", "2026-12-26", "inferred", "weekend_range")
               .with_update("travel_days", 2, "inferred", "day_range"))
        restored = PlanningRequirements.from_storage(req.as_storage_dict())
        assert restored == req
        assert restored.entries["plan_date"]["basis"] == "weekend_range"
        assert restored.entries["travel_days"]["basis"] == "day_range"

    def test_legacy_storage_without_basis_loads(self):
        """旧存储条目没有 basis：正常加载，投影不补 basis。"""
        legacy = {"travel_days": {"value": 2, "source": "inferred"}}
        old = PlanningRequirements.from_storage(legacy)
        assert old.value_of("travel_days") == 2
        assert old.source_of("travel_days") == "inferred"
        assert "basis" not in old.as_storage_dict()["travel_days"]


class TestSourcePriority:
    """低来源（default/inferred）永不覆盖用户明确来源。"""

    def test_inferred_never_overrides_user_input(self):
        req = PlanningRequirements().with_update("travel_days", 3, "user_input")
        assert req.with_update(
            "travel_days", 4, "inferred", "day_range") is req
        assert req.value_of("travel_days") == 3

    def test_default_never_overrides_choice_card(self):
        req = PlanningRequirements().with_update(
            "travel_mode", "charter", "choice_card")
        assert req.with_update("travel_mode", "self_driving", "default") is req

    def test_inferred_over_default_allowed(self):
        req = PlanningRequirements({
            "plan_date": {"value": "2026-09-17", "source": "default"}})
        updated = req.with_update(
            "plan_date", "2026-12-26", "inferred", "weekend_range")
        assert updated is not req
        assert updated.value_of("plan_date") == "2026-12-26"

    def test_user_input_overrides_inferred_and_drops_basis(self):
        req = PlanningRequirements().with_update(
            "travel_days", 2, "inferred", "weekend_range")
        updated = req.with_update("travel_days", 3, "user_input")
        assert updated.value_of("travel_days") == 3
        assert updated.source_of("travel_days") == "user_input"
        assert "basis" not in updated.entries["travel_days"]


class TestClearInferredEntries:
    def test_without_field_removes_entry(self):
        req = PlanningRequirements().with_update(
            "travel_days", 2, "inferred", "weekend_range")
        cleared = req.without_field("travel_days")
        assert cleared.value_of("travel_days") is None
        assert "travel_days" not in cleared.as_storage_dict()

    def test_without_missing_field_returns_same_object(self):
        req = PlanningRequirements()
        assert req.without_field("travel_days") is req


class TestDeferredFields:
    """deferred 暂置集合（用户明确暂不定字段的单一状态源）。

    不变量：deferred 字段无 entries 条目；inferred/default 不得写入；
    显式写入自动移出；withdraw（with_field_cleared）任意 source 可清并
    移出 deferred。
    """

    def test_with_deferred_clears_entry_and_marks(self):
        req = PlanningRequirements().with_update(
            "departure_location", "西安", "user_input")
        deferred = req.with_deferred("departure_location")
        assert deferred.deferred == frozenset({"departure_location"})
        assert deferred.value_of("departure_location") is None
        assert req.deferred == frozenset()  # 原对象不变

    def test_with_deferred_idempotent(self):
        req = PlanningRequirements().with_deferred("plan_date")
        assert req.with_deferred("plan_date") is req

    def test_with_deferred_unknown_field_rejected(self):
        with pytest.raises(FieldSpecError):
            PlanningRequirements().with_deferred("departure_place")

    def test_inferred_and_default_never_write_deferred_field(self):
        req = PlanningRequirements().with_deferred("plan_date")
        assert req.with_update(
            "plan_date", "2026-12-26", "inferred", "weekend_range") is req
        assert req.with_update("plan_date", "2026-12-26", "default") is req
        assert req.value_of("plan_date") is None
        assert req.deferred == frozenset({"plan_date"})

    def test_explicit_write_removes_from_deferred(self):
        req = PlanningRequirements().with_deferred("plan_date")
        updated = req.with_update("plan_date", "2026-12-25", "user_input")
        assert updated.deferred == frozenset()
        assert updated.value_of("plan_date") == "2026-12-25"
        assert updated.source_of("plan_date") == "user_input"

    def test_field_cleared_removes_entry_and_deferred_any_source(self):
        req = (
            PlanningRequirements()
            .with_update("plan_date", "2026-12-25", "user_input")
            .with_deferred("travel_days")
        )
        cleared = req.with_field_cleared("plan_date").with_field_cleared(
            "travel_days")
        assert cleared.value_of("plan_date") is None
        assert cleared.deferred == frozenset()
        assert cleared.as_storage_dict() == {}

    def test_field_cleared_missing_field_idempotent(self):
        req = PlanningRequirements()
        assert req.with_field_cleared("plan_date") is req

    def test_field_cleared_unknown_field_rejected(self):
        with pytest.raises(FieldSpecError):
            PlanningRequirements().with_field_cleared("departure_place")

    def test_equality_and_repr_carry_deferred(self):
        base = PlanningRequirements(
            {"travel_days": {"value": 3, "source": "user_input"}})
        same = PlanningRequirements(
            {"travel_days": {"value": 3, "source": "user_input"}})
        deferred = base.with_deferred("plan_date")
        assert base == same
        assert base != deferred
        assert hash(base) == hash(same)
        assert "deferred" in repr(deferred)

    def test_update_other_field_preserves_deferred(self):
        """更新其他字段不得丢失既有暂置集合（with_update 重建实例时保留 deferred）。"""
        req = (
            PlanningRequirements()
            .with_deferred("departure_location")
            .with_update("travel_days", 3, "user_input")
        )
        assert req.deferred == frozenset({"departure_location"})
        assert req.value_of("travel_days") == 3
        # inferred 写其他字段同样保留暂置。
        inferred = req.with_update(
            "plan_date", "2026-12-26", "inferred", "model_assumption")
        assert inferred.deferred == frozenset({"departure_location"})


class TestDeferredStorage:
    """存储双形：deferred 非空写新形，from_storage 双读（存量迁移）。"""

    def test_empty_deferred_keeps_legacy_shape(self):
        req = PlanningRequirements(
            {"plan_date": {"value": "2026-12-25", "source": "default"}})
        stored = req.as_storage_dict()
        assert set(stored) == {"plan_date"}  # 旧形 {field: entry}
        assert PlanningRequirements.from_storage(stored) == req

    def test_deferred_writes_entries_shape(self):
        req = (
            PlanningRequirements({"travel_days": {"value": 3, "source": "user_input"}})
            .with_deferred("plan_date")
            .with_deferred("departure_location")
        )
        stored = req.as_storage_dict()
        assert set(stored) == {"entries", "deferred"}
        assert stored["deferred"] == ["departure_location", "plan_date"]  # 排序稳定
        assert set(stored["entries"]) == {"travel_days"}
        assert PlanningRequirements.from_storage(stored) == req

    def test_storage_round_trip_preserves_entries_and_basis(self):
        req = (
            PlanningRequirements()
            .with_update("plan_date", "2026-12-26", "inferred", "weekend_range")
            .with_deferred("departure_location")
        )
        restored = PlanningRequirements.from_storage(req.as_storage_dict())
        assert restored == req
        assert restored.entries["plan_date"]["basis"] == "weekend_range"

    def test_new_form_without_deferred_key_loads(self):
        restored = PlanningRequirements.from_storage({
            "entries": {"travel_days": {"value": 3, "source": "user_input"}},
        })
        assert restored.value_of("travel_days") == 3
        assert restored.deferred == frozenset()

    def test_overlap_entry_and_deferred_rejected(self):
        with pytest.raises(HarnessRuntimeError):
            PlanningRequirements(
                {"plan_date": {"value": "2026-12-25", "source": "user_input"}},
                deferred=frozenset({"plan_date"}))
        with pytest.raises(HarnessRuntimeError):
            PlanningRequirements.from_storage({
                "entries": {"plan_date": {"value": "2026-12-25",
                                          "source": "user_input"}},
                "deferred": ["plan_date"],
            })

    def test_invalid_deferred_payload_rejected(self):
        with pytest.raises(HarnessRuntimeError):
            PlanningRequirements(deferred=frozenset({"departure_place"}))
        with pytest.raises(HarnessRuntimeError):
            PlanningRequirements.from_storage({
                "entries": {}, "deferred": "plan_date"})
        with pytest.raises(HarnessRuntimeError):
            PlanningRequirements.from_storage({"entries": "not-a-mapping"})

    def test_readiness_treats_deferred_as_missing(self):
        # 暂置字段无条目：按缺失自然计入就绪阻塞。
        draft = _draft(favorites=[_entry()])
        with_location = apply_field_updates(draft, [
            {"field": "departure_location", "value": "西安", "source": "user_input"},
        ])
        staged = PlanningDraft(
            draft_id=with_location.draft_id, thread_id=with_location.thread_id,
            actor_user_id=with_location.actor_user_id,
            status=PlanningDraftStatus.COLLECTING,
            requirements=with_location.requirements.with_deferred(
                "departure_location"),
            manual_preferences=with_location.manual_preferences,
            favorite_preferences=with_location.favorite_preferences,
            version=with_location.version, created_at=with_location.created_at,
            updated_at=with_location.updated_at,
        )
        assert "departure_location" in compute_readiness(staged).missing_fields
        assert compute_readiness(staged).ready is False

    def test_deferred_conditions_are_not_solicited(self):
        draft = apply_field_updates(_draft(), [
            {"field": field, "action": "defer"}
            for field in ("departure_location", "budget_range", "heritage_interests")])
        readiness = compute_readiness(draft)
        assert not readiness.ready
        assert FIELD_LABELS["departure_location"] not in critical_missing_labels(readiness)
        assert FIELD_LABELS["travel_days"] in critical_missing_labels(readiness)
        missing = planning_missing_labels(readiness)
        assert FIELD_LABELS["budget_range"] not in missing
        assert "出行偏好" not in missing
        assert not any("还没有出行偏好" in line for line in readiness.summary_lines)
        assert build_choice_cards(draft, ())[0].field == "travel_days"

    def test_clear_update_removes_field_and_bumps_version(self):
        draft = _draft(favorites=[_entry()])
        seeded = apply_field_updates(draft, [
            {"field": "travel_days", "value": 2, "source": "inferred",
             "basis": "weekend_range"},
        ])
        cleared = apply_field_updates(
            seeded, [{"field": "travel_days", "clear": True}])
        assert cleared.requirements.value_of("travel_days") is None
        assert cleared.version == seeded.version + 1

    def test_same_inferred_value_does_not_bump_version(self):
        draft = _draft(favorites=[_entry()])
        first = apply_field_updates(draft, [
            {"field": "travel_days", "value": 2, "source": "inferred",
             "basis": "weekend_range"},
        ])
        repeat = apply_field_updates(first, [
            {"field": "travel_days", "value": 2, "source": "inferred",
             "basis": "weekend_range"},
        ])
        assert repeat.version == first.version

    def test_basis_change_bumps_version(self):
        draft = _draft(favorites=[_entry()])
        first = apply_field_updates(draft, [
            {"field": "travel_days", "value": 2, "source": "inferred",
             "basis": "weekend_range"},
        ])
        changed = apply_field_updates(first, [
            {"field": "travel_days", "value": 2, "source": "inferred",
             "basis": "model_assumption"},
        ])
        assert changed.version == first.version + 1


class TestInferredReadinessNotes:
    """摘要对系统推测诚实标注：可修改、尚未确认。"""

    def test_inferred_date_and_days_annotated(self):
        draft = _draft(favorites=[_entry()])
        updated = apply_field_updates(draft, [
            {"field": "plan_date", "value": "2026-12-26", "source": "inferred",
             "basis": "weekend_range"},
            {"field": "travel_days", "value": 2, "source": "inferred",
             "basis": "weekend_range"},
        ])
        lines = compute_readiness(updated).summary_lines
        assert next(
            l for l in lines if l.startswith("出发日期")
        ) == "出发日期：2026-12-26（系统推测，尚未确认，可修改）"
        assert next(
            l for l in lines if l.startswith("行程天数")
        ) == "行程天数：2（系统推测，尚未确认，可修改）"

    def test_inferred_enum_annotated(self):
        draft = _draft(favorites=[_entry()])
        updated = apply_field_updates(draft, [
            {"field": "travel_mode", "value": "public_transport",
             "source": "inferred", "basis": "model_assumption"},
        ])
        line = next(
            l for l in compute_readiness(updated).summary_lines
            if l.startswith("出行方式"))
        assert "公共交通" in line and "系统推测" in line

    def test_default_date_note_unchanged(self):
        draft = _draft(today=date(2026, 9, 16))
        line = next(
            l for l in compute_readiness(draft).summary_lines
            if l.startswith("出发日期"))
        assert line == "出发日期：2026-09-17（暂按默认安排，可随时修改）"

    def test_inferred_critical_field_keeps_not_ready_and_asks_card(self):
        """关键路线条件只有系统推测时不能 READY，选卡仍需确认该字段。"""
        draft = apply_field_updates(_draft(favorites=[_entry()]), [
            {"field": "departure_location", "value": "西安市区", "source": "user_input"},
            {"field": "travel_mode", "value": "public_transport", "source": "user_input"},
            {"field": "travel_days", "value": 2, "source": "inferred",
             "basis": "weekend_range"},
        ])
        readiness = compute_readiness(draft)
        assert readiness.ready is False
        assert "travel_days" in readiness.missing_fields
        assert "行程天数" in readiness.missing_labels
        cards = build_choice_cards(draft, ())
        assert any(card.field == "travel_days" for card in cards)

        confirmed = apply_field_updates(draft, [
            {"field": "travel_days", "value": 2, "source": "user_input"},
        ])
        assert compute_readiness(confirmed).ready is True
        assert confirmed.status is PlanningDraftStatus.READY

    def test_clear_and_write_same_field_in_one_batch_write_wins(self):
        draft = apply_field_updates(_draft(), [
            {"field": "plan_date", "value": "2026-12-19", "source": "inferred",
             "basis": "weekend_range"},
        ])
        updated = apply_field_updates(draft, [
            {"field": "plan_date", "value": "2027-01-05", "source": "user_input"},
            {"field": "plan_date", "clear": True},
        ])
        assert updated.requirements.value_of("plan_date") == "2027-01-05"
        assert updated.requirements.source_of("plan_date") == "user_input"

    def test_ignored_inferred_update_does_not_touch_companion_fields(self):
        """低来源被 with_update 忽略时不算真实改动：不触发一致性归一误报/改写。"""
        base = _draft()
        legacy = PlanningDraft(
            draft_id=base.draft_id, thread_id=base.thread_id,
            actor_user_id=base.actor_user_id, status=base.status,
            requirements=PlanningRequirements({
                "companion_group": {"value": "solo", "source": "user_input"},
                "companion_count": {"value": 2, "source": "user_input"},
            }),
            manual_preferences=base.manual_preferences,
            favorite_preferences=base.favorite_preferences,
            version=base.version, created_at=base.created_at,
            updated_at=base.updated_at,
        )
        updated = apply_field_updates(legacy, [
            {"field": "companion_count", "value": 5, "source": "inferred",
             "basis": "model_assumption"},
            {"field": "companion_group", "value": "solo", "source": "inferred",
             "basis": "model_assumption"},
        ])
        assert updated is legacy
        assert updated.requirements.value_of("companion_count") == 2


class TestInferredCompanionGroup:
    def test_inferred_group_does_not_fight_user_count(self):
        """推测人群不对抗用户明确人数：矛盾时保留人数、不拒绝、不改写。"""
        updated = apply_field_updates(_draft(), [
            {"field": "companion_count", "value": 3, "source": "user_input"},
            {"field": "companion_group", "value": "couple", "source": "inferred",
             "basis": "model_assumption"},
        ])
        assert updated.requirements.value_of("companion_count") == 3
        assert updated.requirements.source_of("companion_group") == "inferred"

    def test_inferred_group_derives_count_as_inferred(self):
        updated = apply_field_updates(_draft(), [
            {"field": "companion_group", "value": "couple", "source": "inferred",
             "basis": "model_assumption"},
        ])
        assert updated.requirements.value_of("companion_count") == 2
        assert updated.requirements.source_of("companion_count") == "inferred"
