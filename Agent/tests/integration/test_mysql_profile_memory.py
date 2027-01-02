"""真实持久化组合根上的 Ask 证据、偏好写入、重启召回和来源会话删除。"""
from __future__ import annotations

import asyncio
import json
import os
from contextlib import asynccontextmanager
from uuid import uuid4

import httpx
import pytest

from Agent.api_v1 import create_app
from Agent.api_v1.favorites import UserFavoritesSnapshot
from Agent.bootstrap.composition import build_canonical_persistent_composition
from Agent.bootstrap.dev_server import _dev_tool_executor
from Agent.infrastructure.persistence import load_persistence_config
from Agent.infrastructure.persistence.connection import PersistenceConnectionPool
from Agent.runtime import StaticToolCatalog
from Agent.runtime.model_provider import (
    ModelCallResult, ModelTokenUsage, ModelToolCall, ProviderRuntimeModel,
)
from Agent.tests.api._identity_stub import SessionIdentityProviderStub
from Agent.tests.fixtures.archive_cleanup import clear_fixture_archives
from Agent.tools import ReadToolBundle
from Agent.tools.agent_tools import build_ask_user_descriptor, build_update_draft_descriptor
from test_canonical_persistent_e2e import _E2ESession, requires_mysql
from test_mysql_provider_model_e2e import FakeProvider

pytestmark = [pytest.mark.integration, requires_mysql, pytest.mark.asyncio]


@pytest.fixture
def threads():
    """跨组合根保留本用例创建的会话，最后仅回收这些随机 ID 的测试行。"""
    ids = []
    yield ids
    pool = PersistenceConnectionPool(load_persistence_config())
    try:
        with pool.transaction() as cursor:
            for tid in ids:
                cursor.execute("DELETE FROM user_memory_facts WHERE source_thread_id=%s", (tid,))
                clear_fixture_archives(cursor, thread_id=tid)
                for table in ("thread_deletion_runs", "thread_deletions",
                              "conversation_summary_heads", "conversation_summaries",
                              "runtime_events", "transcript_messages", "recovery_checkpoints",
                              "planning_drafts", "runs", "threads"):
                    cursor.execute(f"DELETE FROM {table} WHERE thread_id=%s", (tid,))
    finally:
        pool.close()


@asynccontextmanager
async def _service(tmp_path, users):
    env = {key: value for key, value in os.environ.items() if key.startswith("AGENT_DB_")}
    env.update(_E2ESession._RT_LIMITS,
               AGENT_CHECKPOINT_DB=str(tmp_path / "checkpoint.db"),
               AGENT_DEV_REPORT_OBJECT_STORE="inmemory")
    identity = SessionIdentityProviderStub()
    for user in users:
        identity.add_user(user)

    class EmptyFavorites:
        async def get_user_favorites(self, request):
            actor = await identity.resolve(request)
            return UserFavoritesSnapshot(user_id=actor.user_id, entries=())

    catalog = StaticToolCatalog([build_ask_user_descriptor(), build_update_draft_descriptor()])
    holder, stores = [], []
    empty = ReadToolBundle()
    executor = _dev_tool_executor(
        holder, stores, empty, empty, empty, empty, empty,
        travel_generation=None, skill_loader=None, tool_catalog=catalog)
    provider = FakeProvider([])
    composition = build_canonical_persistent_composition(
        env=env, model=ProviderRuntimeModel(provider, tool_catalog=catalog,
                                             context_window_tokens=131072),
        executor=executor, tool_catalog=catalog, identity_provider=identity,
        favorites_provider=EmptyFavorites())
    holder.append(composition)
    stores.append(composition.persistence.planning_store)
    try:
        transport = httpx.ASGITransport(app=create_app(composition.deps))
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver/api/v1/") as client:
            yield client, provider
    finally:
        await composition.aclose()


async def _wait(client, run_id, expected, headers):
    async with asyncio.timeout(15):
        while True:
            result = await client.get(f"runs/{run_id}", headers=headers)
            assert result.status_code == 200, result.text
            snapshot = result.json()
            if snapshot["status"] == expected:
                return snapshot
            assert snapshot["status"] in {"queued", "running"}, snapshot
            await asyncio.sleep(0.02)


async def test_profile_memory_survives_reopen_and_tracks_latest_source(tmp_path, threads):
    owner, other = str(uuid4()), str(uuid4())
    usage = ModelTokenUsage(10, 5, 15)
    done = ModelCallResult(content="好的。", finish_reason="stop", usage=usage)

    async def new_run(actor, preference=None):
        headers = SessionIdentityProviderStub.headers(actor)
        response = await client.post("threads", headers=headers)
        assert response.status_code == 201, response.text
        tid = response.json()["thread_id"]
        threads.append(tid)
        if preference:
            draft = await client.post("planning/drafts", json={"thread_id": tid}, headers=headers)
            assert draft.status_code == 201, draft.text
            draft_id = draft.json()["draft_id"]
            questions = [{"id": "limit", "field": "special_requests", "prompt": "长期饮食偏好？"},
                         {"id": "pace", "field": "pace", "prompt": "行程节奏？",
                          "options": ["轻松悠闲", "劳逸结合"]}]
            update = {"draft_id": draft_id, "fields": {"special_requests": {
                "value": preference, "quote": preference, "remember": True}}}
            provider._script.extend([
                ModelCallResult(tool_calls=(ModelToolCall("ask", "ask_user", {"questions": questions}),),
                                finish_reason="tool_calls", usage=usage),
                ModelCallResult(tool_calls=(ModelToolCall("save", "update_draft", update),),
                                finish_reason="tool_calls", usage=usage),
            ])
        provider._script.append(done)
        started = await client.post(f"threads/{tid}/runs", json={"user_input": "帮我规划"},
                                    headers=headers)
        assert started.status_code == 201, started.text
        rid = started.json()["run_id"]
        if preference:
            pending = await _wait(client, rid, "waiting_for_user", headers)
            iid = pending["interaction_id"]
            resumed = await client.post(f"runs/{rid}/interactions/{iid}/resume", headers=headers,
                json={"answers": [{"id": "limit", "answer": preference},
                                  {"id": "pace", "answer": "轻松悠闲"}]})
            assert resumed.status_code == 200, resumed.text
        await _wait(client, rid, "completed", headers)
        if preference:
            saved = await client.get(f"planning/drafts/{draft_id}", headers=headers)
            assert saved.json()["requirements"]["special_requests"]["value"] == preference
        return tid

    async def recalled(actor):
        tid = await new_run(actor)
        call = next(request for request in provider.requests if request.thread_id == tid)
        rows = [m for m in call.messages if "用户跨行程偏好" in m.content]
        assert all(m.role == "user" for m in rows)
        return [m.content for m in rows]

    async def delete(tid):
        result = await client.delete(f"threads/{tid}", headers=SessionIdentityProviderStub.headers(owner))
        assert result.status_code == 200, result.text
        assert result.json()["cleanup_complete"], result.text
        return result.json()["steps"]["memory_facts"]["retracted"]

    async with _service(tmp_path, [owner, other]) as (client, provider):
        old = await new_run(owner, "我一直不吃辣")
    assert not (tmp_path / "memory.db").exists()
    async with _service(tmp_path, [owner, other]) as (client, provider):
        text, = await recalled(owner)
        assert "我一直不吃辣" in text and "轻松悠闲" in text
        assert await recalled(other) == []
        latest = await new_run(owner, "我一直吃素")
        assert await delete(old) == 0
        text, = await recalled(owner)
        assert "我一直吃素" in text and "我一直不吃辣" not in text
        assert await delete(latest) == 2
        assert await recalled(owner) == []


@pytest.mark.parametrize("bound", [False, True])
async def test_batch_resume_preserves_answer_and_only_normalizes_bound_days(tmp_path, threads, bound):
    owner = str(uuid4())
    headers = SessionIdentityProviderStub.headers(owner)
    usage = ModelTokenUsage(8, 5, 13)

    def tool(name, arguments):
        return ModelCallResult(tool_calls=(ModelToolCall(name, name, arguments),),
                               finish_reason="tool_calls", usage=usage)

    async with _service(tmp_path, [owner]) as (client, provider):
        async def post(url, **body):
            response = await client.post(url, headers=headers, json=body)
            assert response.status_code in (200, 201, 202), response.text
            return response.json()

        async def draft():
            result = await client.get(f"planning/drafts/{draft_id}", headers=headers)
            assert result.status_code == 200
            return result.json()

        tid = (await post("threads"))["thread_id"]
        threads.append(tid)
        draft_id = (await post("planning/drafts", thread_id=tid))["draft_id"]
        length = {"id": "length", "prompt": "这趟玩几天？", "options": ["3", "7"]}
        if bound:
            length["field"] = "travel_days"
        mode = {"id": "mode", "field": "travel_mode", "prompt": "怎么出行？",
                "options": ["自驾", "公共交通"]}
        done = ModelCallResult(content="已处理", finish_reason="stop", usage=usage)
        provider._script.extend([
            tool("ask_user", {"questions": [mode, length]}),
            tool("update_draft", {"draft_id": draft_id, "fields": {
                "travel_days": {"value": 3, "quote": "3天", "kind": "day_count"}}}),
            done,
        ])
        rid = (await post(f"threads/{tid}/runs", user_input="规划旅行"))["run_id"]
        iid = (await _wait(client, rid, "waiting_for_user", headers))["interaction_id"]
        await post(f"runs/{rid}/interactions/{iid}/resume",
                   answers=[{"id": "length", "answer": "3"}, {"id": "mode", "answer": "自驾"}])
        await _wait(client, rid, "completed", headers)

        transcript = await client.get(f"threads/{tid}/transcript", headers=headers)
        answers = [(m["provenance"]["question_id"], m["content"])
                   for m in transcript.json()["messages"]
                   if (m.get("provenance") or {}).get("kind") == "interaction_answer"]
        assert answers == [("mode", "自驾"), ("length", "3")]
        resumed = "\n".join(m.content for m in provider.requests[1].messages if m.role == "user")
        assert resumed.count("回答：3") == resumed.count("回答：自驾") == 1
        assert length["prompt"] in resumed and "3天" not in resumed
        receipt, = [json.loads(m.content) for m in provider.requests[2].messages if m.role == "tool"]
        assert receipt["rejected"][0]["reason"] == "quote_not_found"
        assert not receipt["changed"]
        saved = await draft()
        requirements = saved["requirements"]
        assert requirements["travel_mode"] == {"value": "self_driving", "source": "choice_card"}
        if bound:
            assert requirements["travel_days"] == {"value": 3, "source": "choice_card"}
        else:
            assert "travel_days" not in requirements

        text = "先不定怎么走"
        provider._script.extend([
            tool("update_draft", {"draft_id": draft_id, "fields": {}, "defer": {
                "travel_mode": {"quote": text, "expected_value": "self_driving"}}}),
            done,
        ])
        followup = (await post(f"threads/{tid}/runs", user_input=text))["run_id"]
        await _wait(client, followup, "completed", headers)
        updated = await draft()
        assert updated["version"] == saved["version"] + 1
        assert updated["deferred_fields"] == ["travel_mode"]
        assert "travel_mode" not in updated["requirements"]
        assert updated["requirements"].get("travel_days") == requirements.get("travel_days")
