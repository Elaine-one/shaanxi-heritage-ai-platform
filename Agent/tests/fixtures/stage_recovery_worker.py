"""Isolated synthetic model/context stage, paused at a real durable boundary."""
import argparse
import asyncio
import json
from pathlib import Path

from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver
from Agent.core.contracts import ContextOutput, for_testing
from Agent.runtime import ControlledLoop, ModelResponse, RuntimeEventProjector, ToolExecutor
from Agent.runtime.models.auxiliary_model import BoundedAuxiliaryGateway
from Agent.runtime.checkpointing.checkpoint_journal import SqliteToolExecutionJournal
from Agent.tests.support.e2e_support import authorized_components, isolated_db_env


async def work(root):
    root = Path(root)
    value = json.loads((root / "fixture.json").read_text(encoding="utf-8"))
    mode = value["mode"]
    persistence = authorized_components(isolated_db_env())
    journal = SqliteToolExecutionJournal(root / "execution.db")

    async def pause():
        (root / "ready").write_text(mode, encoding="utf-8")
        await asyncio.Event().wait()

    class Model:
        async def prepare_context(self, request):
            if not mode.startswith("context"):
                return
            gateway = BoundedAuxiliaryGateway(model=self, ledger=request.auxiliary_usage,
                run_id=request.run_id, thread_id=request.thread_id, actor_user_id=request.actor_user_id,
                remaining_tokens=request.budget.remaining_tokens,
                remaining_wall_clock_seconds=request.remaining_wall_clock_seconds,
                record=request.budget.record, is_cancelled=request.is_cancelled)
            await gateway.call(purpose="compaction", instruction="合成摘要阶段", payload="合成材料", completion_tokens=100)
            request.context_checkpoint["fixture_summary"] = {"source": "synthetic", "value": "已提交摘要"}
            if mode == "context-pending":
                await pause()

        async def step(self, request):
            auxiliary = request.context_mode == "isolated"
            amount = 13 if auxiliary else 11
            request.budget.record(dict(phase="reserved", call_id="synthetic-aux" if auxiliary else "synthetic-main", reserved_tokens=100))
            if mode != "model-unknown" or auxiliary:
                request.budget.record(dict(phase="settled", call_id="synthetic-aux" if auxiliary else "synthetic-main", actual_tokens=amount))
            if auxiliary:
                return ModelResponse(content='{"summary":"synthetic"}', token_usage=13)
            assert not mode.startswith("context"), "context pause must precede main call"
            request.stream_sink("阶段公开回复")
            if mode in {"model-pending", "model-unknown"}:
                await pause()
            return ModelResponse(content="阶段公开回复", done=True, streamed=True, token_usage=11,
                                 continuation={"reasoning_content": "fixture-private-state"})

    finish = journal.stage_receipts.finish
    async def stop_after_commit(key, **kwargs):
        await finish(key, **kwargs)
        if mode.endswith("complete") and key[1] == ("context_step" if mode.startswith("context") else "model_step"):
            await pause()
    journal.stage_receipts.finish = stop_after_commit
    try:
        async with AsyncSqliteSaver.from_conn_string(str(root / "execution.db")) as saver:
            loop = ControlledLoop(model=Model(), executor=ToolExecutor([], default_timeout_seconds=10),
                projector=RuntimeEventProjector(persistence.event_store), limits=for_testing(),
                is_cancelled=lambda: False, actor_user_id=value["actor"], checkpointer=saver,
                execution_context={"_run_execution_token": value["token"]}, tool_journal=journal,
                execution_archive=persistence.execution_archive if value.get("archive") else None)
            await loop.run(run_id=value["run_id"], thread_id=value["thread_id"], user_input="原阶段请求",
                context=ContextOutput(thread_id=value["thread_id"], sections=[], total_tokens=0))
    finally:
        await journal.aclose()
        persistence.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", required=True)
    asyncio.run(work(parser.parse_args().root))
