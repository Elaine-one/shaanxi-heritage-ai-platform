# -*- coding: utf-8 -*-
""" 契约：UserMemory 的 BaseStore 适配与端到端接线。

锁定：
1. ``BaseStoreUserMemory`` 实现 ``UserMemory`` 协议（既有 isinstance 断言不破）；
2. namespace 按 user 隔离（不同用户互不可见）；
3. fact 以 JSON 形状存取（可跨后端/跨进程），损坏条目跳过而不污染整批；
4. store 读取故障 → 空记忆（增强项降级，绝不让 Run 失败），且不伪造 fact；
5. ``build_context_request(memory_facts=…)`` 把 fact 真正送进上下文；
6. ``load_user_memory_facts`` 是唯一读取入口：未装配/无身份 → 空。
"""
from __future__ import annotations

import pytest
from langgraph.store.memory import InMemoryStore

from Agent.core.contracts import ContextSource
from Agent.personalization.memory_impl import InMemoryUserMemory
from Agent.personalization.protocols import UserMemory, UserMemoryFact
from Agent.personalization.store_memory import BaseStoreUserMemory
from Agent.runtime.session.context_binding import load_user_memory_facts

pytestmark = pytest.mark.asyncio


def _fact(user: str, fid: str, content: str) -> UserMemoryFact:
    return UserMemoryFact(
        fact_id=fid, user_id=user, content=content,
        source_message_id="m-1", source_thread_id="t-1",
    )


async def test_adapter_satisfies_protocol():
    memory = BaseStoreUserMemory(InMemoryStore())
    assert isinstance(memory, UserMemory)


async def test_namespace_isolation_between_users():
    memory = BaseStoreUserMemory(InMemoryStore())
    await memory.put_fact(_fact("u1", "f1", "喜欢皮影"))
    await memory.put_fact(_fact("u2", "f2", "喜欢秦腔"))
    assert [f.fact_id for f in await memory.get_facts("u1")] == ["f1"]
    assert [f.fact_id for f in await memory.get_facts("u2")] == ["f2"]


async def test_roundtrip_preserves_fact_fields():
    memory = BaseStoreUserMemory(InMemoryStore())
    saved = await memory.put_fact(_fact("u1", "f1", "预算 3000 左右"))
    loaded = (await memory.get_facts("u1"))[0]
    assert loaded == saved
    assert loaded.has_provenance is True


async def test_corrupt_entry_is_skipped_not_fatal():
    store = InMemoryStore()
    memory = BaseStoreUserMemory(store)
    await memory.put_fact(_fact("u1", "good", "有效"))
    await store.aput(("users", "u1", "memory"), "bad", {"fact_id": ""})  # 非法
    facts = await memory.get_facts("u1")
    assert [f.fact_id for f in facts] == ["good"]


async def test_store_failure_degrades_to_empty():
    class BrokenStore:
        async def asearch(self, *a, **k):
            raise RuntimeError("store down")

        async def aput(self, *a, **k):
            raise RuntimeError("store down")

    memory = BaseStoreUserMemory(BrokenStore())
    assert await memory.get_facts("u1") == []


async def test_load_user_memory_facts_is_the_single_entry():
    memory = BaseStoreUserMemory(InMemoryStore())
    await memory.put_fact(_fact("u1", "f1", "喜欢皮影"))
    facts = await load_user_memory_facts(user_memory=memory, actor_user_id="u1")
    assert [f.fact_id for f in facts] == ["f1"]
    # 未装配 / 无身份 → 空（不伪造）
    assert await load_user_memory_facts(user_memory=None, actor_user_id="u1") == ()
    assert await load_user_memory_facts(user_memory=memory, actor_user_id=None) == ()


async def test_memory_facts_reach_the_context():
    """端到端：fact 经 build_context_request 进入 USER_MEMORY 源。"""
    from Agent.personalization.store_memory import BaseStoreUserMemory as Adapter
    from Agent.threads import InMemoryTranscriptRepository, ThreadMetadata, InMemoryThreadRepository
    from Agent.core.contracts import for_testing, new_thread_id

    thread_repo = InMemoryThreadRepository()
    transcript = InMemoryTranscriptRepository()
    tid = new_thread_id()
    thread_repo.create(ThreadMetadata(thread_id=tid, user_id="u1"))

    memory = Adapter(InMemoryStore())
    await memory.put_fact(_fact("u1", "f1", "偏好慢节奏，每天两个景点"))
    facts = await load_user_memory_facts(user_memory=memory, actor_user_id="u1")

    from Agent.runtime.session.context_binding import build_context_request

    request = build_context_request(
        thread_id=tid, actor_user_id="u1", user_input="帮我排行程",
        transcript_repo=transcript, plan_repo=None, limits=for_testing(),
        memory_facts=facts,
    )
    assert len(request.memory_facts) == 1
    assert request.memory_facts[0].content == "偏好慢节奏，每天两个景点"

    # 装配输出里 USER_MEMORY 源确实渲染了该 fact
    from Agent.runtime.session.context_binding import assemble_run_context
    from Agent.runtime import default_context_assembler, default_transcript_resolver

    assembler = default_context_assembler(
        transcript_resolver=default_transcript_resolver(
            thread_repo=thread_repo, transcript_repo=transcript))
    output = assemble_run_context(context_assembler=assembler, request=request)
    # ContextOutput.sections: 有序 [{"source", "text", "provenance"}]
    memory_sections = [
        s for s in output.sections
        if str(s.get("source", "")).endswith("USER_MEMORY")
        or "user_memory" in str(s.get("source", ""))
    ]
    assert memory_sections, [s.get("source") for s in output.sections]
    assert "偏好慢节奏" in str(memory_sections[0].get("text", ""))


async def test_inmemory_impl_still_satisfies_protocol():
    """既有内存实现保留（测试/本地用），协议断言不破。"""
    assert isinstance(InMemoryUserMemory(), UserMemory)
