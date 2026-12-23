"""Real isolated persistence: summary/head transaction, CAS, reconstruction, raw read."""
import asyncio
import json
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from types import SimpleNamespace
from uuid import uuid4

import pytest

from Agent.core.contracts import ContextOutput
from Agent.core.contracts.errors import HarnessRuntimeError
from Agent.infrastructure.persistence.conversation_summary_store import MySqlConversationSummaryStore
from Agent.runtime.session.conversation_context import ConversationContextModel, ConversationContextPolicy
from Agent.runtime.models.model import ModelRequest, ModelResponse
from Agent.runtime.models.model_accounting import ModelBudget
from Agent.runtime.models.auxiliary_model import AuxiliaryUsage
from Agent.threads.models import TranscriptMessage
from Agent.threads.context_checkpoint import transcript_digest
from Agent.tools.conversation_history import build_conversation_history_reader
from test_mysql_report_operations import state
from conftest import requires_mysql

pytestmark = [pytest.mark.integration, requires_mysql]


class SummaryModel:
    def __init__(self):
        self.calls = []

    async def step(self, request):
        self.calls.append(request)
        if request.context_mode == "isolated":
            return ModelResponse(content=json.dumps({"items": [{"kind": "goal",
                "text": "生成并保存意向攻略，演出仍待核实", "source_sequences": [1]}]}), token_usage=10)
        return ModelResponse(content="继续规划", done=True, token_usage=20)


def seeded(state):
    for seq in range(2, 19):
        state.persistence.transcript_store.append(TranscriptMessage(thread_id=state.thread_id,
            sequence=seq, message_id=str(uuid4()), role="user" if seq % 2 else "assistant",
            content=f"第{seq}条讨论" + "甲"*200))
    return ModelRequest(thread_id=state.thread_id, run_id=str(uuid4()), actor_user_id=state.actor,
        user_input="保留最新纠正", model_history=(), allowed_tools=(), remaining_model_steps=10,
        auxiliary_usage=AuxiliaryUsage(), budget=ModelBudget(100000, 1000, lambda r: None),
        context=ContextOutput(thread_id=state.thread_id, sections=[], total_tokens=0))


def test_long_multibyte_visible_output_roundtrips_without_text_truncation(state):
    text = "长执行公开输出，必须无损保存。"*7000
    assert len(text.encode("utf-8")) > 65535
    message = TranscriptMessage(thread_id=state.thread_id, sequence=2, message_id=str(uuid4()),
        role="assistant", content=text, run_id=state.run_id)
    state.persistence.transcript_store.append(message)
    restored = state.persistence.transcript_store.list_messages(state.thread_id)
    assert restored[-1].content == text
    with state.persistence.pool.transaction() as cursor:
        cursor.execute("SELECT DATA_TYPE FROM information_schema.columns WHERE table_schema=DATABASE() "
                       "AND table_name='transcript_messages' AND column_name='content'")
        assert cursor.fetchone() == ("mediumtext",)


def model(state, inner, store=None):
    return ConversationContextModel(inner, thread_repo=state.persistence.thread_store,
        transcript_repo=state.persistence.transcript_store,
        summary_store=store or state.persistence.conversation_summary_store,
        policy=ConversationContextPolicy(history_tokens=1800, recent_tokens=600, chunk_tokens=8000))


def test_install_reconstruct_and_authorized_original_read(state):
    request = seeded(state)
    first = SummaryModel()
    asyncio.run(model(state, first).step(request))
    store = MySqlConversationSummaryStore(state.persistence.pool)
    head = store.head(thread_id=state.thread_id, actor_user_id=state.actor)
    assert head and head.through_sequence > 1
    # Reconstructed owner and model have no process-local summary memory.
    second = SummaryModel()
    asyncio.run(model(state, second, store).step(replace(request, run_id=str(uuid4()))))
    assert len(second.calls) == 1 and head.summary_id in second.calls[0].context.ordered_text
    reader = build_conversation_history_reader(lambda: SimpleNamespace(persistence=state.persistence)).func
    page = asyncio.run(reader(start_sequence=1, limit=3, thread_id=state.thread_id, actor_user_id=state.actor))
    assert [r["sequence"] for r in page["messages"]] == [1, 2, 3]
    assert page["next_start_sequence"] == 4
    with pytest.raises(HarnessRuntimeError):
        store.head(thread_id=state.thread_id, actor_user_id="other")
    with pytest.raises(HarnessRuntimeError):
        asyncio.run(reader(thread_id=state.thread_id, actor_user_id="other"))


def test_concurrent_install_one_wins_and_duplicate_id_rolls_back(state):
    request = seeded(state)
    asyncio.run(model(state, SummaryModel()).step(request))
    store = state.persistence.conversation_summary_store
    first = store.head(thread_id=state.thread_id, actor_user_id=state.actor)
    raw = state.persistence.transcript_store.list_messages(state.thread_id)
    candidates = [first.model_copy(update={"summary_id": str(uuid4()),
        "previous_summary_id": first.summary_id, "through_sequence": first.through_sequence+1,
        "source_digest": transcript_digest(raw[:first.through_sequence+1], version=first.digest_version)}) for _ in range(2)]
    with ThreadPoolExecutor(max_workers=2) as pool:
        outcomes = list(pool.map(lambda c: store.install(c, expected_summary_id=first.summary_id), candidates))
    assert sorted(outcomes) == [False, True]
    current = store.head(thread_id=state.thread_id, actor_user_id=state.actor)
    bad = current.model_copy(update={"previous_summary_id": current.summary_id,
        "through_sequence": current.through_sequence+1,
        "source_digest": transcript_digest(raw[:current.through_sequence+1], version=current.digest_version)})
    with pytest.raises(Exception):
        store.install(bad, expected_summary_id=current.summary_id)
    assert store.head(thread_id=state.thread_id, actor_user_id=state.actor) == current
    with state.persistence.pool.transaction() as cur:
        cur.execute("SELECT COUNT(*) FROM conversation_summaries WHERE thread_id=%s", (state.thread_id,))
        assert cur.fetchone()[0] == 2
