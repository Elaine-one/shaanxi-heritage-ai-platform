# -*- coding: utf-8 -*-
"""长期记忆持久层与 sink 发射语义契约。

偏好 MySQL 持久化往返、并发及撤销见 integration/test_mysql_user_memory.py。
"""
from __future__ import annotations

import asyncio
from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace

from Agent.domain.planning_draft.planning import TravelPlanningCoordinator
from Agent.orchestration.planning_interaction import build_interaction_answer_sink
from Agent.personalization import InMemoryUserMemory


class _FakeRepo:
    def __init__(self, draft):
        self._draft = draft

    def get_by_thread(self, tid, actor):
        return self._draft

    def update(self, updated, expected_version):
        assert expected_version == self._draft.version
        self._draft = updated


class _FakeHarness:
    def __init__(self, interaction):
        self._interaction = interaction

    async def get_run(self, run_id):
        return SimpleNamespace(interaction=self._interaction)


def _interaction(field, iid, prompt="?", options=()):
    return SimpleNamespace(field=field, thread_id="th-1", interaction_id=iid,
                           prompt=prompt, options=list(options))


class TestDeletionCoordinatorWiring:
    """_retract_memory 属主接线（只调该步，不装配完整协调器）。"""

    def _run(self, owner, user_id="u1"):
        from Agent.runtime.lifecycle.thread_deletion import ThreadDeletionCoordinator

        steps = {}
        coordinator = SimpleNamespace(_owners=SimpleNamespace(user_memory=owner))
        failed = asyncio.run(ThreadDeletionCoordinator._retract_memory(
            coordinator, "th-1", steps, user_id))
        return failed, steps.get("memory_facts")

    def test_absent_memory_is_optional(self):
        assert self._run(None) == (False, None)

    def test_only_authorized_owner_even_when_runs_already_deleted(self):
        calls = []

        async def retract(uid, tid):
            calls.append((uid, tid))
            return 2

        owner = SimpleNamespace(retract_thread_facts=retract)
        assert self._run(owner, None)[0]
        assert self._run(owner) == (False, {"retracted": 2})
        assert calls == [("u1", "th-1")]

    def test_store_error_or_invalid_count_must_block_cleanup(self):
        async def broken(*args):
            raise RuntimeError("db down")

        async def invalid(*args):
            return True

        for retract in (broken, invalid, None):
            failed, step = self._run(SimpleNamespace(retract_thread_facts=retract))
            assert failed and step["failed"] is True


class TestSinkMemoryEmission:
    def test_repeated_field_in_batch_uses_only_the_accepted_answer(self):
        async def run():
            memory = InMemoryUserMemory()
            repo = _FakeRepo(TravelPlanningCoordinator.create_draft(
                draft_id="d1", thread_id="th-1", actor_user_id="u1",
                favorites=[], selected_ids=[], today=date(2026, 12, 14)))
            batch = SimpleNamespace(
                thread_id="th-1", interaction_id="ix-1", questions=[
                    {"id": "first", "field": "pace", "prompt": "出行节奏？"},
                    {"id": "second", "field": "pace", "prompt": "偏好的参观节奏？"},
                ])
            sink = build_interaction_answer_sink(repo, user_memory=memory)
            await sink(_FakeHarness(batch), "run-1", None, "u1",
                       answers=[{"id": "second", "answer": "劳逸结合"},
                                {"id": "first", "answer": "轻松悠闲"}])
            assert repo._draft.requirements.value_of("pace") == "balanced"
            fact, = await memory.get_facts("u1")
            assert fact.content == "节奏偏好：劳逸结合"
            version = repo._draft.version
            batch.interaction_id = "ix-2"
            await sink(_FakeHarness(batch), "run-2", None, "u1",
                       answers=[{"id": "first", "answer": "轻松悠闲"},
                                {"id": "second", "answer": "还没确定"}])
            assert repo._draft.version == version
            assert list(await memory.get_facts("u1")) == [fact]

        asyncio.run(run())

    def test_profile_fields_only_and_same_field_overwrite(self, monkeypatch):
        # 将两次回答置于不同时间，避免依赖操作系统时钟的分辨率。
        start = datetime(2026, 12, 14, tzinfo=timezone.utc)
        ticks = (start + timedelta(seconds=n) for n in range(4))
        monkeypatch.setattr("Agent.orchestration.planning_interaction.utc_now", ticks.__next__)

        async def run():
            memory = InMemoryUserMemory()
            draft = TravelPlanningCoordinator.create_draft(
                draft_id="d1", thread_id="th-1", actor_user_id="user-9",
                favorites=[], selected_ids=[], today=date(2026, 12, 14))
            sink = build_interaction_answer_sink(
                _FakeRepo(draft), user_memory=memory)
            # 稳定偏好字段入记忆(中文原话)
            await sink(_FakeHarness(_interaction(
                "pace", "ix-1", "节奏？", ["轻松悠闲", "劳逸结合"])),
                "run-1", "轻松悠闲", "user-9")
            # 任务字段(本次总预算)与逐行程可变字段(出行方式)不入记忆
            await sink(_FakeHarness(_interaction("budget_range", "ix-2", "预算？")),
                       "run-1", "2000-4000 元", "user-9")
            await sink(_FakeHarness(_interaction(
                "travel_mode", "ix-3", "怎么走？", ["自驾", "公共交通"])),
                "run-1", "自驾", "user-9")
            # 同字段改口:覆盖为现行事实,不与旧值并存
            await sink(_FakeHarness(_interaction(
                "pace", "ix-4", "节奏？", ["轻松悠闲", "劳逸结合"])),
                "run-1", "劳逸结合", "user-9")
            facts = await memory.get_facts("user-9")
            assert [f.content for f in facts] == ["节奏偏好：劳逸结合"]
            assert facts[0].source_interaction_id == "ix-4"
            assert facts[0].source_message_id is None
            assert facts[0].has_provenance

        asyncio.run(run())

    def test_batch_emits_only_profile_fields(self):
        async def run():
            memory = InMemoryUserMemory()
            draft = TravelPlanningCoordinator.create_draft(
                draft_id="d1", thread_id="th-1", actor_user_id="user-9",
                favorites=[], selected_ids=[], today=date(2026, 12, 14))
            sink = build_interaction_answer_sink(
                _FakeRepo(draft), user_memory=memory)
            batch = SimpleNamespace(
                thread_id="th-1", interaction_id="ix-4", prompt="", options=[],
                questions=[
                    {"id": "pace", "field": "pace", "prompt": "节奏？",
                     "options": ["轻松悠闲", "劳逸结合"]},
                    {"id": "companions", "field": "companion_count",
                     "prompt": "几人？", "options": ["3"]},
                ])
            await sink(_FakeHarness(batch), "run-1", None, "user-9",
                       answers=[{"id": "pace", "answer": "轻松悠闲"},
                                {"id": "companions", "answer": "3"}])
            facts = await memory.get_facts("user-9")
            assert [f.content for f in facts] == ["节奏偏好：轻松悠闲"]

        asyncio.run(run())
