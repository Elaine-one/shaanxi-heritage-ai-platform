# -*- coding: utf-8 -*-
"""``planning_interaction``（B07-C28）：交互答案的服务端落库。

核心约定是**降级**——resume 是主操作、草稿写入是增强。因此「写不进去」
的每一类成因（未声明 field / 答案不可解析 / 无草稿 / 存储未就绪 / 依赖
抛错）都必须断言为「不写，但也不抛」，任何一条变成异常传播都会把
「草稿没写成」升级成「对话恢复不了」。
"""

from __future__ import annotations

import asyncio
from datetime import date
from types import SimpleNamespace

from Agent.orchestration.planning_interaction import build_interaction_answer_sink
from Agent.domain.planning_draft.planning import TravelPlanningCoordinator, UserFavoriteEntry
from Agent.runtime.types import InteractionRequest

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

    def test_free_text_field_keeps_user_input_source(self):
        """答案不在选项里（自由输入）→ 来源标注 user_input。"""
        store = _Store(_draft())
        _apply(store, "departure_location", "西安市")
        assert store.writes[0][0].requirements.entries["departure_location"] == {
            "value": "西安市",
            "source": "user_input",
        }

    def test_integer_field_is_converted(self):
        store = _Store(_draft())
        _apply(store, "travel_days", "5")
        assert store.writes[0][0].requirements.entries["travel_days"]["value"] == 5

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
