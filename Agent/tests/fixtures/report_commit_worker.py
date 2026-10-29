"""Synthetic report publisher, paused after MySQL commit but before its tool receipt."""
import argparse
import asyncio
import json
from pathlib import Path
from types import SimpleNamespace

from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver
from Agent.core.contracts import ContextOutput, for_testing
from Agent.orchestration.report_delivery import ReportDeliveryService
from Agent.orchestration.report_task_policy import ReportTaskPolicy
from Agent.runtime import ControlledLoop, ModelResponse, RuntimeEventProjector, ToolExecutor
from Agent.runtime.model import ToolCallRequest
from Agent.runtime.checkpoint_journal import SqliteToolExecutionJournal
from Agent.tests.e2e.browser_e2e_support import authorized_components, isolated_db_env
from Agent.tools.report_preparation import build_report_tool


async def work(root):
    root = Path(root)
    value = json.loads((root / "fixture.json").read_text(encoding="utf-8"))
    # UUID/marker is checked before building any component, even in this worker.
    persistence = authorized_components(isolated_db_env())
    service = ReportDeliveryService(persistence)
    if value.get("drop_saved_event"):
        def unavailable(*args, **kwargs):
            raise RuntimeError("synthetic saved-event failure")
        service._project_saved = unavailable
    resolver = SimpleNamespace(deps=SimpleNamespace(report_service=service))
    tool = build_report_tool(lambda: resolver)

    class Model:
        async def step(self, request):
            isolated = request.context_mode == "isolated"
            tokens = 13 if isolated else 3
            identity = "review-before-crash" if isolated else "proposal-before-crash"
            request.budget.record(dict(phase="reserved", call_id=identity, reserved_tokens=100))
            request.budget.record(dict(phase="settled", call_id=identity, actual_tokens=tokens))
            if isolated:
                return ModelResponse(content=json.dumps(dict(verdict="consistent", conflicts=[], core_support=[])), token_usage=tokens)
            return ModelResponse(tool_calls=[ToolCallRequest("publish", tool.descriptor.name,
                dict(operation_id=value["operation_id"], notes=value["notes"]))], token_usage=tokens)

    class PausedJournal(SqliteToolExecutionJournal):
        async def finish(self, key, *, fingerprint, attempt_id, outcome):
            assert outcome["result"]["ok"] and outcome["result"]["content"]["saved"]
            (root / "committed").write_text("before_tool_receipt", encoding="utf-8")
            await asyncio.Event().wait()

    journal = PausedJournal(root / "execution.db")
    try:
        async with AsyncSqliteSaver.from_conn_string(str(root / "execution.db")) as saver:
            loop = ControlledLoop(model=Model(), executor=ToolExecutor([tool], default_timeout_seconds=100),
                projector=RuntimeEventProjector(persistence.event_store), limits=for_testing(),
                is_cancelled=lambda: False, actor_user_id=value["actor"], checkpointer=saver,
                execution_context={"_run_execution_token": value["token"]},
                task_policy=ReportTaskPolicy(service), tool_journal=journal)
            await loop.run(run_id=value["run_id"], thread_id=value["thread_id"], user_input="原报告请求",
                allowed_tools=(tool.descriptor.name,), context=ContextOutput(thread_id=value["thread_id"], sections=[], total_tokens=0))
    finally:
        await journal.aclose()
        persistence.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", required=True)
    asyncio.run(work(parser.parse_args().root))
