# -*- coding: utf-8 -*-
"""长期记忆持久层与 sink 发射语义契约。

覆盖：SQLite 持久往返与跨实例保留、同字段覆盖（不累积矛盾事实）、
仅持久偏好字段入记忆（任务参数不入）、Thread 删除按 provenance 回收。
"""
from __future__ import annotations

import asyncio
from datetime import date
from types import SimpleNamespace

import pytest

from Agent.domain.planning_draft.planning import TravelPlanningCoordinator
from Agent.orchestration.planning_interaction import build_interaction_answer_sink
from Agent.personalization import UserMemoryFact
from Agent.personalization.profile_memory import put_profile_fact
from Agent.personalization.sqlite_store import (
    ManagedAsyncSqliteStore, default_user_memory_db,
)
from Agent.personalization.store_memory import BaseStoreUserMemory


def _fact(fact_id, user_id, content, thread_id):
    return UserMemoryFact(
        fact_id=fact_id, user_id=user_id, content=content, confidence=1.0,
        source_message_id=f"ix-{thread_id}", source_thread_id=thread_id)


class TestManagedSqliteStore:
    def test_late_answer_and_replay_cannot_replace_a_newer_profile(self, tmp_path):
        async def run():
            db = str(tmp_path / "memory.db")
            store = ManagedAsyncSqliteStore(db)
            memory = BaseStoreUserMemory(store)

            async def save(thread, text, answered_at):
                await put_profile_fact(
                    memory, user_id="u1", field="special_requests", label="特殊限制",
                    display=text, thread_id=thread, source_interaction_id=f"ix-{thread}",
                    answered_at=answered_at)

            try:
                await save("newer", "一直吃素", "2026-01-01T10:01:00+00:00")
            finally:
                await store.aclose()
            store = ManagedAsyncSqliteStore(db)
            memory = BaseStoreUserMemory(store)
            try:
                await save("older", "一直不吃辣", "2026-01-01T10:00:00+00:00")
                await save("same-time", "同刻的另一答复", "2026-01-01T10:01:00+00:00")
                await save("newer", "重复提取", "2026-01-01T10:02:00+00:00")
                assert await memory.retract_thread_facts("u1", "older") == 0
                fact, = await memory.get_facts("u1")
                assert fact.content == "特殊限制：一直吃素"
                assert fact.source_interaction_id == "ix-newer"
                assert fact.created_at.isoformat() == "2026-01-01T10:01:00+00:00"
                assert await memory.retract_thread_facts("u1", "newer") == 1
                assert await memory.get_facts("u1") == []
            finally:
                await store.aclose()

        asyncio.run(run())

    def test_overwrite_during_thread_retraction_preserves_new_source(self, tmp_path):
        async def run():
            deleting = asyncio.Event()
            resume = asyncio.Event()

            class PausedDeleteStore(ManagedAsyncSqliteStore):
                async def adelete(self, namespace, key):
                    deleting.set()
                    await resume.wait()
                    return await super().adelete(namespace, key)

            store = PausedDeleteStore(str(tmp_path / "memory.db"))
            memory = BaseStoreUserMemory(store)
            try:
                await memory.put_fact(_fact("f1", "u1", "节奏偏好：轻松悠闲", "old"))
                retract = asyncio.create_task(memory.retract_thread_facts("u1", "old"))
                await asyncio.wait_for(deleting.wait(), 5)
                started = asyncio.Event()

                async def replace():
                    started.set()
                    return await memory.put_fact(
                        _fact("f1", "u1", "节奏偏好：劳逸结合", "new"))

                overwrite = asyncio.create_task(replace())
                await started.wait()
                resume.set()
                removed, saved = await asyncio.gather(retract, overwrite)
                assert removed == 1 and saved.source_thread_id == "new"
                assert await memory.get_facts("u1") == [saved]
            finally:
                resume.set()
                await store.aclose()

        asyncio.run(run())

    def test_roundtrip_overwrite_and_reopen(self, tmp_path):
        db = str(tmp_path / "memory.db")

        async def run():
            store = ManagedAsyncSqliteStore(db)
            mem = BaseStoreUserMemory(store)
            await mem.put_fact(_fact("f1", "u1", "出行方式：自驾", "th-1"))
            await mem.put_fact(_fact("f1", "u1", "出行方式：公共交通", "th-2"))
            facts = await mem.get_facts("u1")
            assert [f.content for f in facts] == ["出行方式：公共交通"]
            await store.aclose()
            # 新实例重开同一文件:跨重启保留
            store2 = ManagedAsyncSqliteStore(db)
            mem2 = BaseStoreUserMemory(store2)
            facts2 = await mem2.get_facts("u1")
            assert [f.content for f in facts2] == ["出行方式：公共交通"]
            await store2.aclose()

        asyncio.run(run())

    def test_retract_by_thread_only_removes_that_thread(self, tmp_path):
        async def run():
            store = ManagedAsyncSqliteStore(str(tmp_path / "m.db"))
            mem = BaseStoreUserMemory(store)
            await mem.put_fact(_fact("a", "u1", "节奏偏好：轻松悠闲", "th-1"))
            await mem.put_fact(_fact("b", "u1", "节奏偏好：劳逸结合", "th-2"))
            await mem.put_fact(_fact("c", "u2", "主题偏好：摄影", "th-1"))
            # 按用户作用域回收:u1 的 th-1 事实删除,u2 的同 thread 事实不受影响
            removed = await mem.retract_thread_facts("u1", "th-1")
            assert removed == 1
            assert [f.fact_id for f in await mem.get_facts("u1")] == ["b"]
            assert [f.fact_id for f in await mem.get_facts("u2")] == ["c"]
            await store.aclose()

        asyncio.run(run())

    def test_default_path_is_stable_fixed_name(self):
        got = default_user_memory_db(
            {"AGENT_CHECKPOINT_DB": "logs/run-a1b2.checkpoint.db"})
        normalized = got.replace("\\", "/")
        assert normalized.endswith("/user-memory.db")
        assert "run-a1b2" not in normalized

    def test_concurrent_first_use_initializes_once(self, tmp_path):
        async def run():
            store = ManagedAsyncSqliteStore(str(tmp_path / "m.db"))
            mem = BaseStoreUserMemory(store)
            await asyncio.gather(*(
                mem.put_fact(_fact(f"f{i}", "u1", f"节奏偏好：v{i}", "th-1"))
                for i in range(5)))
            assert len(await mem.get_facts("u1")) == 5
            await store.aclose()

        asyncio.run(run())

    def test_more_than_500_facts_are_not_truncated_before_sorting(self, tmp_path):
        async def run():
            store = ManagedAsyncSqliteStore(str(tmp_path / "m.db"))
            mem = BaseStoreUserMemory(store)
            for i in range(505):
                await mem.put_fact(_fact(
                    f"f{i:04d}", "u1", f"偏好：v{i}", "th-1"))
            facts = await mem.get_facts("u1")
            assert len(facts) == 505
            ids = [fact.fact_id for fact in facts]
            assert "f0504" in ids and "f0000" in ids
            # 新写入的偏好不能被 store 侧 500 条截断遗漏
            assert facts[-1].content == "偏好：v504"
            await store.aclose()

        asyncio.run(run())

    def test_cross_loop_reuse_fails_explicitly(self, tmp_path):
        store = ManagedAsyncSqliteStore(str(tmp_path / "m.db"))
        mem = BaseStoreUserMemory(store)

        async def first():
            await mem.put_fact(_fact("f1", "u1", "节奏偏好：轻松悠闲", "th-1"))

        asyncio.run(first())

        async def second():
            with pytest.raises(RuntimeError, match="跨事件循环"):
                await mem.put_fact(_fact("f2", "u1", "节奏偏好：劳逸结合", "th-1"))

        asyncio.run(second())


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

    def _run(self, owners, thread_id="th-1"):
        from types import SimpleNamespace
        from Agent.runtime.lifecycle.thread_deletion import ThreadDeletionCoordinator

        steps: dict = {}
        coordinator = SimpleNamespace(_owners=owners)
        failed = asyncio.run(ThreadDeletionCoordinator._retract_memory(
            coordinator, thread_id, steps))
        return failed, steps.get("memory_facts")

    def test_no_runs_means_zero_and_no_failure(self):
        owners = SimpleNamespace(
            run_store=SimpleNamespace(list_by_thread=lambda tid: []),
            user_memory=SimpleNamespace(retract_thread_facts=None))
        # owner 方法不可调用 → skipped
        failed, step = self._run(owners)
        assert failed is False and step.get("skipped") is True

        called = []

        async def retract(uid, tid):
            called.append((uid, tid))
            return 0

        owners.user_memory = SimpleNamespace(retract_thread_facts=retract)
        failed, step = self._run(owners)
        assert failed is False and step == {"retracted": 0}
        assert called == []

    def test_runs_without_user_fail_closed(self):
        owners = SimpleNamespace(
            run_store=SimpleNamespace(list_by_thread=lambda tid: [SimpleNamespace(user_id=None, actor_user_id=None)]),
            user_memory=SimpleNamespace(retract_thread_facts=lambda u, t: None))
        failed, step = self._run(owners)
        assert failed is True and step.get("failed") is True

    def test_multi_user_runs_dedupe_and_sum(self):
        calls = []

        async def retract(uid, tid):
            calls.append((uid, tid))
            return 2 if uid == "u1" else 1

        runs = [SimpleNamespace(user_id="u1", actor_user_id=None),
                SimpleNamespace(user_id="u1", actor_user_id=None),
                SimpleNamespace(user_id="u2", actor_user_id=None)]
        owners = SimpleNamespace(
            run_store=SimpleNamespace(list_by_thread=lambda tid: runs),
            user_memory=SimpleNamespace(retract_thread_facts=retract))
        failed, step = self._run(owners)
        assert failed is False and step == {"retracted": 3}
        assert calls == [("u1", "th-1"), ("u2", "th-1")]

    def test_store_error_is_failure_not_exception(self):
        def broken_list(tid):
            raise RuntimeError("db down")

        owners = SimpleNamespace(
            run_store=SimpleNamespace(list_by_thread=broken_list),
            user_memory=SimpleNamespace(retract_thread_facts=lambda u, t: None))
        failed, step = self._run(owners)
        assert failed is True and step.get("failed") is True


class TestSinkMemoryEmission:
    def test_repeated_field_in_batch_uses_only_the_accepted_answer(self):
        from Agent.personalization import InMemoryUserMemory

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

    def test_profile_fields_only_and_same_field_overwrite(self, tmp_path):
        async def run():
            store = ManagedAsyncSqliteStore(str(tmp_path / "m.db"))
            memory = BaseStoreUserMemory(store)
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
            await store.aclose()

        asyncio.run(run())

    def test_batch_emits_only_profile_fields(self, tmp_path):
        async def run():
            store = ManagedAsyncSqliteStore(str(tmp_path / "m.db"))
            memory = BaseStoreUserMemory(store)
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
            await store.aclose()

        asyncio.run(run())
