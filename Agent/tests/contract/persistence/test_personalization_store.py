# -*- coding: utf-8 -*-
"""偏好存储契约、错误边界与上下文接线。"""
from __future__ import annotations

import pytest
from contextlib import contextmanager
from datetime import datetime

from Agent.core.contracts import ContextSource
from Agent.personalization.memory_impl import InMemoryUserMemory
from Agent.personalization.protocols import UserMemory, UserMemoryFact
from Agent.infrastructure.persistence.user_memory import MySqlUserMemory
from Agent.runtime.session.context_binding import load_user_memory_facts

pytestmark = pytest.mark.asyncio


def _fact(user: str, fid: str, content: str) -> UserMemoryFact:
    return UserMemoryFact(
        fact_id=fid, user_id=user, content=content,
        source_message_id="m-1", source_thread_id="t-1",
    )


class _FakePool:
    def __init__(self, rows=()):
        self.rows = rows

    @contextmanager
    def transaction(self):
        yield self

    def execute(self, *args):
        if self.rows is None:
            raise RuntimeError("private database error")

    def fetchall(self):
        return self.rows


async def test_adapter_satisfies_protocol():
    assert isinstance(MySqlUserMemory(_FakePool()), UserMemory)


async def test_corrupt_entry_is_skipped_not_fatal(caplog):
    common = ("u1", "f1", "t-1", "m1", None, "用户偏好")
    facts = await MySqlUserMemory(_FakePool([
        (*common, 1, 1, datetime(2026, 2, 1)),
        (*common, 2, 2, datetime(2026, 2, 2)),
    ])).get_facts("u1")
    assert [f.fact_id for f in facts] == ["f1"]
    assert facts[0].has_provenance is True
    assert "损坏" in caplog.text
    assert "用户偏好：" not in caplog.text


async def test_store_failure_degrades_reads_but_surfaces_writes_and_retractions(caplog):
    memory = MySqlUserMemory(_FakePool(None))
    assert await memory.get_facts("u1") == []
    assert "读取长期记忆失败" in caplog.text
    assert "private database error" not in caplog.text
    with pytest.raises(RuntimeError):
        await memory.put_fact(_fact("u1", "f1", "偏好"))
    with pytest.raises(RuntimeError):
        await memory.retract_thread_facts("u1", "t-1")


async def test_load_user_memory_facts_is_the_single_entry():
    memory = InMemoryUserMemory()
    await memory.put_fact(_fact("u1", "f1", "喜欢皮影"))
    facts = await load_user_memory_facts(user_memory=memory, actor_user_id="u1")
    assert [f.fact_id for f in facts] == ["f1"]
    # 未装配 / 无身份 → 空（不伪造）
    assert await load_user_memory_facts(user_memory=None, actor_user_id="u1") == ()
    assert await load_user_memory_facts(user_memory=memory, actor_user_id=None) == ()


async def test_recall_preserves_only_attributable_facts_of_the_actor():
    first = _fact("u1", "a", "摄影")
    last = _fact("u1", "b", "慢节奏").model_copy(update={
        "source_message_id": None, "source_interaction_id": "ix",
    })

    class MixedMemory:
        async def get_facts(self, user_id):
            return [first, _fact("u2", "c", "其他用户"), object(),
                    UserMemoryFact(user_id="u1", fact_id="d", content="无出处"), last]

    assert await load_user_memory_facts(
        user_memory=MixedMemory(), actor_user_id="u1") == (first, last)


async def test_memory_facts_reach_the_context():
    """端到端：fact 经 build_context_request 进入 USER_MEMORY 源。"""
    from Agent.threads import InMemoryTranscriptRepository, ThreadMetadata, InMemoryThreadRepository
    from Agent.core.contracts import for_testing, new_thread_id

    thread_repo = InMemoryThreadRepository()
    transcript = InMemoryTranscriptRepository()
    tid = new_thread_id()
    thread_repo.create(ThreadMetadata(thread_id=tid, user_id="u1"))

    memory = InMemoryUserMemory()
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
