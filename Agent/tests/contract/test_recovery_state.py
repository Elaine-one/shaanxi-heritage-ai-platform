# -*- coding: utf-8 -*-
"""Recovery State / Checkpoint 契约测试（正式规格 §3.2 / 决策 ）。

验证：RecoveryState 只含 continuation 字段（extra=forbid 拒绝非法字段）；
JSON 可序列化；checkpoint 保存/读取/版本递增/Thread 隔离；
Recovery State 与 Transcript 是不同 owner（不保存完整 Transcript）。
"""

import json

import pytest
from pydantic import ValidationError

from Agent.core.contracts import InMemoryCheckpointProvider, new_message_id, new_thread_id, utc_now
from Agent.threads import (
    MemoryRecoveryStore,
    RecoveryState,
    RecoveryStoreOwnershipError,
)


class TestRecoveryStateSchema:
    """§3.2 Recovery State 字段：允许 continuation 字段，拒绝一切其他字段。"""

    def _state(self, **overrides):
        base = dict(thread_id=new_thread_id())
        base.update(overrides)
        return RecoveryState(**base)

    def test_legacy_checkpoint_json_with_old_candidate_key_loads(self):
        """旧 checkpoint JSON（含已更名的 candidate 键，含 null）可加载：
        非空旧值映射到 working_revision_id，null 旧值仅丢弃不报错。"""
        tid = new_thread_id()
        raw = {
            "thread_id": tid,
            "candidate_revision_id": "rev-legacy",
            "pending_interaction_id": "int-z",
        }
        loaded = RecoveryState.model_validate(raw)
        assert loaded.working_revision_id == "rev-legacy"
        assert loaded.pending_interaction_id == "int-z"
        raw_null = {"thread_id": tid, "candidate_revision_id": None}
        loaded_null = RecoveryState.model_validate(raw_null)
        assert loaded_null.working_revision_id is None

    def test_continuation_fields(self):
        s = self._state(
            checkpoint_version="mem-1",
            recent_message_window=[new_message_id(), new_message_id()],
            summary_reference="thread:.../seq:1-20",
            current_plan_id="plan-x",
            working_revision_id="rev-y",
            pending_interaction_id="int-z",
            active_skill_refs=["travel-planning"],
            run_coordination={"run_id": "run-1", "status": "waiting_for_user"},
        )
        assert s.checkpoint_version == "mem-1"
        assert len(s.recent_message_window) == 2
        assert s.run_coordination["status"] == "waiting_for_user"

    @pytest.mark.parametrize(
        "field",
        [
            # 完整 Transcript 副本（禁止，）
            "full_transcript",
            "transcript",
            # 请求/客户端/运行期对象（禁止，§3.2）
            "auth_object",
            "http_request",
            "service_client",
            "raw_sse_object",
            "retrieval_cache",
            "mutable_global_state",
        ],
    )
    def test_forbidden_fields_rejected(self, field):
        with pytest.raises(ValidationError):
            self._state(**{field: "anything"})

    def test_json_serializable(self):
        s = self._state(
            recent_message_window=[new_message_id()],
            run_coordination={"run_id": "run-1"},
        )
        dumped = s.model_dump(mode="json")
        roundtrip = json.loads(json.dumps(dumped))
        assert roundtrip["thread_id"] == s.thread_id
        assert RecoveryState.model_validate(roundtrip) == s

    def test_frozen(self):
        s = self._state()
        with pytest.raises(ValidationError):
            s.thread_id = new_thread_id()

    def test_is_empty(self):
        assert self._state().is_empty is True
        assert self._state(current_plan_id="plan-x").is_empty is False


class TestMemoryRecoveryStore:
    """版本递增、Thread 隔离、保存/读取/删除。"""

    def _store(self):
        return MemoryRecoveryStore()

    def test_save_and_load_roundtrip(self):
        store = self._store()
        tid = new_thread_id()
        state = RecoveryState(
            thread_id=tid,
            recent_message_window=[new_message_id()],
            current_plan_id="plan-x",
        )
        store.save(tid, state)
        loaded = store.load(tid)
        assert loaded is not None
        assert loaded.recent_message_window == state.recent_message_window
        assert loaded.current_plan_id == "plan-x"

    def test_version_increases(self):
        store = self._store()
        tid = new_thread_id()
        v1 = store.save(tid, RecoveryState(thread_id=tid))
        v2 = store.save(tid, RecoveryState(thread_id=tid, pending_interaction_id="int-1"))
        assert v1 != v2, "checkpoint version 必须随写入递增"

    def test_thread_isolation(self):
        store = self._store()
        t1, t2 = new_thread_id(), new_thread_id()
        store.save(t1, RecoveryState(thread_id=t1, current_plan_id="p1"))
        store.save(t2, RecoveryState(thread_id=t2, current_plan_id="p2"))
        assert store.load(t1).current_plan_id == "p1"
        assert store.load(t2).current_plan_id == "p2"

    def test_load_unknown_thread_returns_none(self):
        store = self._store()
        assert store.load(new_thread_id()) is None

    def test_clear_deletes_thread_state_only(self):
        store = self._store()
        t1, t2 = new_thread_id(), new_thread_id()
        store.save(t1, RecoveryState(thread_id=t1))
        store.save(t2, RecoveryState(thread_id=t2))
        store.clear(t1)
        assert store.load(t1) is None
        assert store.load(t2) is not None, "clear 只应删除指定 Thread"

    def test_stored_data_is_json_not_object_reference(self):
        """RecoveryStore 不得直接持有 Pydantic 对象引用（必须 JSON 可跨进程）。"""
        store = self._store()
        tid = new_thread_id()
        original = RecoveryState(thread_id=tid, current_plan_id="plan-x")
        store.save(tid, original)
        # 修改原对象不影响已存状态（frozen 本就不允许，此处验证 load 结果独立）
        loaded = store.load(tid)
        assert loaded is not original
        assert loaded.current_plan_id == "plan-x"


class TestRecoveryStateNestedImmutability:
    """RecoveryState 嵌套字段（recent_message_window/active_skill_refs/
 run_coordination）的递归不可变（B02 核验修正）。"""

    def test_external_mutation_does_not_leak(self):
        window = [new_message_id()]
        skills = ["travel-planning"]
        coord = {"run_id": "run-1", "meta": {"step": 1}}
        state = RecoveryState(
            thread_id=new_thread_id(),
            recent_message_window=window,
            active_skill_refs=skills,
            run_coordination=coord,
        )
        window.append(new_message_id())
        skills.append("plan-revision")
        coord["meta"]["step"] = 99
        assert len(state.recent_message_window) == 1
        assert state.active_skill_refs == ("travel-planning",)
        assert state.run_coordination["meta"]["step"] == 1

    def test_internal_mutation_rejected(self):
        state = RecoveryState(
            thread_id=new_thread_id(),
            recent_message_window=[new_message_id()],
            active_skill_refs=["travel-planning"],
            run_coordination={"nested": {"x": 1}},
        )
        with pytest.raises(TypeError):
            state.recent_message_window[0] = "other"      # tuple 元素赋值
        with pytest.raises((AttributeError, TypeError)):
            state.active_skill_refs.append("plan-revision")
        with pytest.raises(TypeError):
            state.run_coordination["nested"]["x"] = 2     # mappingproxy
        with pytest.raises(TypeError):
            state.run_coordination["new_key"] = 1

    def test_json_roundtrip_keeps_immutable(self):
        state = RecoveryState(
            thread_id=new_thread_id(),
            recent_message_window=[new_message_id()],
            active_skill_refs=["travel-planning"],
            run_coordination={"nested": {"x": 1}},
        )
        dumped = state.model_dump(mode="json")
        # JSON 输出是标准 list/dict（内部是 tuple/mappingproxy）
        assert dumped["recent_message_window"] == list(state.recent_message_window)
        assert dumped["active_skill_refs"] == ["travel-planning"]
        assert dumped["run_coordination"] == {"nested": {"x": 1}}
        rebuilt = RecoveryState.model_validate(dumped)
        with pytest.raises(TypeError):
            rebuilt.run_coordination["nested"]["x"] = 5
        with pytest.raises(TypeError):
            rebuilt.recent_message_window[0] = "other"

    def test_rejects_custom_mutable_objects(self):
        class Custom:
            pass

        with pytest.raises(TypeError, match="不可安全冻结"):
            RecoveryState(
                thread_id=new_thread_id(),
                run_coordination={"obj": Custom()},
            )


class TestRecoveryStoreOwnership:
    """RecoveryStore 的 Thread 键与状态所有者一致性（B02 核验修正）。"""

    def test_save_rejects_mismatched_thread(self):
        store = MemoryRecoveryStore()
        key_a, owner_b = new_thread_id(), new_thread_id()
        with pytest.raises(RecoveryStoreOwnershipError, match="不能用键"):
            store.save(key_a, RecoveryState(thread_id=owner_b))
        # 不应静默写入错误归属
        assert store.load(key_a) is None

    def test_load_rejects_corrupt_underlying_state(self):
        """底层损坏数据：键 A 下存了 owner B 的状态，读取必须失败。"""
        provider = InMemoryCheckpointProvider()
        key_a, owner_b = new_thread_id(), new_thread_id()
        # 直接往底层 provider 写入不一致数据（绕过 store 校验，模拟损坏）
        provider.save(
            key_a,
            {"recovery": RecoveryState(thread_id=owner_b).model_dump(mode="json")},
        )
        store = MemoryRecoveryStore(provider=provider)
        with pytest.raises(RecoveryStoreOwnershipError, match="不一致"):
            store.load(key_a)

    def test_same_thread_save_load_ok(self):
        store = MemoryRecoveryStore()
        tid = new_thread_id()
        store.save(tid, RecoveryState(thread_id=tid, current_plan_id="p"))
        assert store.load(tid).current_plan_id == "p"

    def test_thread_isolation_still_holds(self):
        store = MemoryRecoveryStore()
        t1, t2 = new_thread_id(), new_thread_id()
        store.save(t1, RecoveryState(thread_id=t1))
        store.save(t2, RecoveryState(thread_id=t2, current_plan_id="p2"))
        assert store.load(t1).current_plan_id is None
        assert store.load(t2).current_plan_id == "p2"

    def test_version_still_increments(self):
        store = MemoryRecoveryStore()
        tid = new_thread_id()
        v1 = store.save(tid, RecoveryState(thread_id=tid))
        v2 = store.save(tid, RecoveryState(thread_id=tid, current_plan_id="p"))
        assert v1 != v2
