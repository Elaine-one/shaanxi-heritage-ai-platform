"""Archive transactions, permissions and recovery are real; models are synthetic."""
import asyncio
import json
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager

import pytest
from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver

from Agent.core.contracts import ContextOutput, RunStatus, for_testing
from Agent.runtime import ControlledLoop, ModelResponse, RuntimeEventProjector, ToolExecutor, HarnessRuntimeError
from Agent.runtime.checkpointing.checkpoint_journal import SqliteToolExecutionJournal
from Agent.core.contracts.execution_archive import ArchiveHead
from Agent.runtime.loop.loop import checkpoint_thread_id
from Agent.runtime.loop.model_history import assistant_entry
from Agent.runtime.execution.run_context import ExecutionHistoryReader
from Agent.infrastructure.persistence.execution_archive_store import MySqlExecutionArchive
from Agent.tests.integration.test_mysql_report_operations import state
from Agent.tests.integration.test_mysql_stage_recovery import killed_stage
from Agent.tests.fixtures.completion_recovery_worker import harness as build_harness
from conftest import requires_mysql

pytestmark = [pytest.mark.integration, requires_mysql]


def scope(state):
    return dict(run_id=state.run_id, thread_id=state.thread_id, actor_user_id=state.actor)


def sync(state, entries, **changes):
    return state.persistence.execution_archive.sync(**{**scope(state), "execution_token": state.token,
        "entries": entries, **changes})


def test_append_prefix_replay_and_current_authority(state):
    entries = [assistant_entry("原文", continuation={"reasoning_content": "private-marker"}), assistant_entry("第二段")]
    head = sync(state, entries)
    assert sync(state, entries[:1]) == head and sync(state, entries) == head
    reader = ExecutionHistoryReader([], **scope(state), archive=MySqlExecutionArchive(state.persistence.pool))
    page = reader.read(**scope(state), start_index=1, limit=1)
    assert page["entries"][0]["entry_index"] == 1 and "第二段" in str(page)
    assert "private-marker" not in str(reader.read(**scope(state), limit=10))
    with pytest.raises(HarnessRuntimeError) as error:
        sync(state, [assistant_entry("改写")])
    assert error.value.error.details["reason"] == "archive_conflict"
    with state.persistence.pool.transaction() as cursor:
        cursor.execute("UPDATE threads SET status='deleted' WHERE thread_id=%s", (state.thread_id,))
    with pytest.raises(HarnessRuntimeError) as error:
        reader.read(**scope(state))
    assert error.value.code.value == "THREAD_FORBIDDEN"


def test_large_native_entry_roundtrips_and_public_reader_continues_without_leak(state):
    text = "非遗原文与真实来源" * 9000
    sync(state, [assistant_entry(text, continuation={"reasoning_content": "private-marker"})])
    assert state.persistence.execution_archive.page(**scope(state), start_index=0, limit=1).entries[0]["content"] == text
    reader = ExecutionHistoryReader([], **scope(state), archive=MySqlExecutionArchive(state.persistence.pool))
    offset, parts = 0, []
    for _ in range(100):
        page = reader.read(**scope(state), start_index=0, text_offset=offset, limit=1)
        assert len(json.dumps(page, ensure_ascii=False)) < 12000 and "private-marker" not in str(page)
        parts.append(page["entries"][0]["text"])
        if page["next_start_index"] is None:
            break
        offset = page["next_text_offset"]
    else:
        pytest.fail("Bounded public pages must finish the complete entry")
    assert json.loads("".join(parts))["content"] == text


@pytest.mark.parametrize("field", ["actor_user_id", "thread_id", "execution_token"])
def test_wrong_identity_or_stale_token_never_creates_archive(state, field):
    with pytest.raises(HarnessRuntimeError):
        sync(state, [assistant_entry("不能保存")], **{field: "wrong"})
    with state.persistence.pool.transaction() as cursor:
        cursor.execute("SELECT COUNT(*) FROM execution_archive_heads WHERE run_id=%s", (state.run_id,))
        assert cursor.fetchone()[0] == 0


def test_archive_transaction_rolls_back_partial_batch(state):
    entries = [assistant_entry(str(index)) for index in range(3)]
    original = sync(state, entries[:1])
    class Cursor:
        def __init__(self, inner): self.inner = inner
        def __getattr__(self, name): return getattr(self.inner, name)
        def execute(self, sql, params=()):
            if sql.startswith("INSERT INTO execution_archive_entries") and params[1] == 2:
                raise OSError("private insert failure")
            return self.inner.execute(sql, params)
    class Pool:
        @contextmanager
        def transaction(self):
            with state.persistence.pool.transaction() as cursor:
                yield Cursor(cursor)
    with pytest.raises(HarnessRuntimeError) as error:
        MySqlExecutionArchive(Pool()).sync(**scope(state), execution_token=state.token, entries=entries)
    assert error.value.error.details["reason"] == "archive_write_failed"
    assert state.persistence.execution_archive.page(**scope(state), start_index=0, limit=10).head == original


@pytest.mark.parametrize("field", ["body", "prefix_digest", "head_digest"])
def test_body_or_chain_corruption_is_rejected(state, field):
    sync(state, [assistant_entry("原文")])
    with state.persistence.pool.transaction() as cursor:
        if field == "body":
            cursor.execute("UPDATE execution_archive_entries SET body='{}' WHERE run_id=%s", (state.run_id,))
        elif field == "prefix_digest":
            cursor.execute("UPDATE execution_archive_entries SET prefix_digest=%s WHERE run_id=%s", ("0"*64, state.run_id))
        else:
            cursor.execute("UPDATE execution_archive_heads SET head_digest=%s WHERE run_id=%s", ("0"*64, state.run_id))
    with pytest.raises(HarnessRuntimeError) as error:
        state.persistence.execution_archive.page(**scope(state), start_index=0, limit=1)
    assert error.value.error.details["reason"] == "archive_invalid"


def test_concurrent_conflicting_appends_have_one_winner(state):
    def attempt(content):
        try:
            return sync(state, [assistant_entry(content)])
        except HarnessRuntimeError as error:
            return error.error.details["reason"]
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(attempt, ["甲", "乙"]))
    assert sum(isinstance(value, ArchiveHead) for value in results) == 1
    assert results.count("archive_conflict") == 1


def test_sql_archive_survives_physical_checkpoint_file_removal(state, tmp_path):
    path = tmp_path / "execution.db"
    async def scenario():
        journal = SqliteToolExecutionJournal(path)
        class Model:
            async def step(self, request):
                return ModelResponse(content="最终原文", done=True, token_usage=7,
                    continuation={"reasoning_content": "private-marker"})
        try:
            async with AsyncSqliteSaver.from_conn_string(str(path)) as saver:
                result = await ControlledLoop(model=Model(), executor=ToolExecutor([], 10),
                    projector=RuntimeEventProjector(state.persistence.event_store), limits=for_testing(),
                    is_cancelled=lambda: False, actor_user_id=state.actor, checkpointer=saver, tool_journal=journal,
                    execution_context={"_run_execution_token": state.token}, execution_archive=state.persistence.execution_archive).run(
                        run_id=state.run_id, thread_id=state.thread_id, user_input="合成测试",
                        context=ContextOutput(thread_id=state.thread_id, sections=[], total_tokens=0))
                assert result.status is RunStatus.COMPLETED
                await saver.adelete_thread(checkpoint_thread_id(state.run_id))
        finally:
            await journal.aclose()
    asyncio.run(scenario())
    path.unlink()
    reader = ExecutionHistoryReader([], **scope(state), archive=MySqlExecutionArchive(state.persistence.pool))
    page = reader.read(**scope(state))
    assert "最终原文" in str(page) and "private-marker" not in str(page)
    (tmp_path / "archive-survival.json").write_text(json.dumps(dict(checkpoint_removed=True,
        entries=page["total_entries"], private_leak=False)), encoding="utf-8")


@pytest.mark.parametrize("mode", ["model-complete", "context-complete"])
def test_committed_stage_and_archive_restore_without_second_model(state, tmp_path, mode):
    killed_stage(state, tmp_path, mode, archive=True)
    async def scenario():
        calls = []
        class Model:
            async def prepare_context(self, request):
                pytest.fail("Committed context must not be recomputed")
            async def step(self, request):
                assert mode == "context-complete"
                assert request.context_checkpoint["fixture_summary"]["value"] == "已提交摘要"
                calls.append(True)
                request.budget.record(dict(phase="reserved", call_id="archive-recovery-next", reserved_tokens=100))
                request.budget.record(dict(phase="settled", call_id="archive-recovery-next", actual_tokens=7))
                return ModelResponse(content="摘要恢复继续", done=True, token_usage=7)
        journal = SqliteToolExecutionJournal(tmp_path / "execution.db")
        value = build_harness(state.persistence, checkpoint_db=str(tmp_path / "execution.db"),
            tool_journal=journal, execution_archive=state.persistence.execution_archive, model=Model())
        try:
            await value.recover_run(state.run_id, state.actor)
            async with asyncio.timeout(10):
                while True:
                    row = state.persistence.run_store.get(state.run_id)
                    if row.is_terminal and row.execution_token is None: break
                    await asyncio.sleep(.02)
            assert row.status is RunStatus.COMPLETED
            page = state.persistence.execution_archive.page(**scope(state), start_index=0, limit=10)
            assert page.head.count == 1 and ("阶段公开回复" if mode == "model-complete" else "摘要恢复继续") in str(page.entries)
            assert len(calls) == int(mode == "context-complete")
            (tmp_path / "archive-recovery.json").write_text(json.dumps(dict(status="completed", mode=mode,
                new_model_calls=len(calls), archived_entries=page.head.count, lease_released=True)), encoding="utf-8")
        finally:
            await value.aclose()
            await journal.aclose()
    asyncio.run(scenario())
