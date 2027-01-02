"""用户偏好经真实 Agent MySQL 读写，复用集成套件的独立实例安全门。"""
from __future__ import annotations

import asyncio
from datetime import timedelta
from types import SimpleNamespace
from uuid import uuid4

import pytest

from Agent.core.contracts import utc_now
from Agent.infrastructure.persistence import (
    SchemaMigrator, build_persistence_components, load_persistence_config,
)
from Agent.personalization import UserMemory, UserMemoryFact
from Agent.personalization.profile_memory import put_profile_fact
from Agent.runtime.lifecycle.thread_deletion import ThreadDeletionCoordinator
from Agent.runtime.session.context_binding import load_user_memory_facts
from Agent.threads import ThreadMetadata
from conftest import requires_mysql

pytestmark = [pytest.mark.integration, requires_mysql, pytest.mark.asyncio]


@pytest.fixture
def site():
    persistence = build_persistence_components(load_persistence_config())
    owner = "memory-" + uuid4().hex
    other = owner.upper()
    first, second, third = [uuid4().hex for _ in range(3)]
    try:
        for tid, user in ((first, owner), (second, owner), (third, other)):
            persistence.thread_store.create(ThreadMetadata(thread_id=tid, user_id=user))
        yield persistence, owner, other, first, second, third
    finally:
        with persistence.pool.transaction() as cur:
            cur.execute("DELETE FROM user_memory_facts WHERE owner_user_id IN (%s,%s)",
                        (owner, other))
            for table in ("thread_deletion_runs", "thread_deletions", "threads"):
                cur.execute(f"DELETE FROM {table} WHERE thread_id IN (%s,%s,%s)",
                            (first, second, third))
        persistence.close()


def _fact(user, thread, content="节奏偏好：轻松", **kwargs):
    return UserMemoryFact(
        user_id=user, source_thread_id=thread, source_interaction_id=uuid4().hex,
        fact_id="pace", content=content, **kwargs,
    )


async def test_profile_across_threads_and_reopened_pool(site):
    p, owner, other, first, second, third = site
    assert isinstance(p.user_memory, UserMemory)
    assert SchemaMigrator(p.pool).apply_pending() == []
    await put_profile_fact(p.user_memory, user_id=owner, thread_id=first,
                           field="pace", label="节奏", display="轻松",
                           source_interaction_id="answer")
    await put_profile_fact(p.user_memory, user_id=other, thread_id=third,
                           field="pace", label="节奏", display="紧凑",
                           source_interaction_id="answer")
    reopened = build_persistence_components(load_persistence_config())
    try:
        memory = reopened.user_memory
        facts = await load_user_memory_facts(user_memory=memory, actor_user_id=owner)
        assert [(x.content, x.source_thread_id, x.source_interaction_id)
                for x in facts] == [("节奏：轻松", first, "answer")]
        await put_profile_fact(memory, user_id=owner, thread_id=second, field="pace",
                               label="节奏", display="适中", source_interaction_id="new")
        assert await memory.retract_thread_facts(owner, first) == 0
        assert await memory.retract_thread_facts(other, second) == 0
        updated, = await memory.get_facts(owner)
        assert (updated.content, updated.source_thread_id, updated.version) == (
            "节奏：适中", second, 2)
        assert await memory.retract_thread_facts(owner, second) == 1
        assert await memory.retract_thread_facts(owner, second) == 0
        assert not await memory.get_facts(owner)
        assert [f.content for f in await memory.get_facts(other)] == ["节奏：紧凑"]
    finally:
        reopened.close()


async def test_concurrent_delivery_and_retraction(site):
    p, owner, _, first, second, _ = site
    memory = p.user_memory
    start = utc_now()
    facts = [_fact(owner, first if i % 2 == 0 else second, str(i),
                   created_at=start + timedelta(seconds=i)) for i in range(12)]
    await asyncio.gather(*(memory.put_fact(f) for f in reversed(facts)))
    newest, = await memory.get_facts(owner)
    assert newest.content == "11"
    assert await memory.put_fact(facts[0]) == newest
    assert await memory.put_fact(facts[-1]) == newest
    tied = _fact(owner, first, "tied", created_at=newest.created_at)
    replay = newest.model_copy(update={
        "content": "replayed", "created_at": newest.created_at + timedelta(seconds=1),
    })
    assert await memory.put_fact(tied) == newest
    assert await memory.put_fact(replay) == newest
    assert list(await memory.get_facts(owner)) == [newest]
    assert await memory.retract_thread_facts(owner, second) == 1
    await memory.put_fact(facts[0])
    await asyncio.gather(memory.retract_thread_facts(owner, first),
                         memory.put_fact(facts[-1]))
    current, = await memory.get_facts(owner)
    assert current.source_thread_id == second


async def test_tombstone_blocks_delayed_writes_and_reads_before_cleanup(site):
    p, owner, other, first, second, _ = site
    memory = p.user_memory
    with pytest.raises(ValueError):
        await memory.put_fact(_fact(other, first))
    with pytest.raises(ValueError):
        await memory.put_fact(_fact(owner, uuid4().hex))
    with pytest.raises(ValueError):
        await memory.put_fact(_fact(owner, second).model_copy(
            update={"source_interaction_id": None}))
    await memory.put_fact(_fact(owner, first))
    p.thread_deletion_store.revoke(first, owner)
    assert await memory.get_facts(owner) == []
    with pytest.raises(ValueError):
        await memory.put_fact(_fact(owner, first))
    coordinator = SimpleNamespace(_owners=SimpleNamespace(user_memory=memory))
    steps = {}
    assert not await ThreadDeletionCoordinator._retract_memory(coordinator, first, steps, owner)
    assert steps["memory_facts"] == {"retracted": 1}
    assert not await ThreadDeletionCoordinator._retract_memory(coordinator, first, steps, owner)
    assert steps["memory_facts"] == {"retracted": 0}
    await memory.put_fact(_fact(owner, second))
    assert len(await memory.get_facts(owner)) == 1


async def test_memory_reads_all_facts_in_order(site):
    p, owner, _, first, _, _ = site
    now = utc_now().replace(tzinfo=None)
    with p.pool.transaction() as cur:
        cur.executemany(
            "INSERT INTO user_memory_facts (owner_user_id, fact_id, source_thread_id,"
            "source_message_id,content,confidence,version,created_at) "
            "VALUES (%s,%s,%s,%s,%s,%s,%s,%s)",
            [(owner, str(i), first, "m", "偏好", 1.0, 1, now + timedelta(seconds=i))
             for i in range(505)],
        )
    facts = await p.user_memory.get_facts(owner)
    assert [f.fact_id for f in facts] == [str(i) for i in range(505)]
    assert await p.user_memory.retract_thread_facts(owner, first) == 505
