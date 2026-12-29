"""Synthetic completion paused across the real Run/event commit gap."""
import argparse
import json
import threading
from pathlib import Path

from langgraph.checkpoint.memory import InMemorySaver
from Agent.core.contracts import EventType, HarnessDependencies, RunStatus, for_testing
from Agent.runtime import PersistentHeritageHarness, ToolExecutor
from Agent.runtime.session.context_binding import default_context_assembler, default_transcript_resolver
from Agent.runtime.tooling.tool_catalog import StaticToolCatalog
from Agent.tests.support.e2e_support import authorized_components, isolated_db_env


PAYLOAD = {"operation_id": "synthetic-original-operation", "business_outcome": "saved", "assessment": "partial"}


def harness(persistence, *, checkpoint_db=None, tool_journal=None, execution_archive=None, model=None,
            retirement_ledger=None, report_lookup=None, report_open_lookup=None,
            summary_store=None, planning_store=None, research_store=None,
            thread_deletion_store=None, report_store=None,
            thread_deletion_deadline_seconds=5.0):
    class NeverCall:
        async def step(self, request):
            raise AssertionError("Completion repair cannot invoke a model")
    deps = HarnessDependencies(limits=for_testing(), event_store=persistence.event_store,
        user_memory=persistence.user_memory,
        checkpoint_provider=persistence.checkpoint_provider, tool_catalog=StaticToolCatalog(),
        context_assembler=default_context_assembler(transcript_resolver=default_transcript_resolver(
            thread_repo=persistence.thread_store, transcript_repo=persistence.transcript_store)))
    return PersistentHeritageHarness(deps=deps, run_store=persistence.run_store,
        thread_repo=persistence.thread_store, transcript_repo=persistence.transcript_store,
        recovery_store=persistence.recovery_store, model=model or NeverCall(), executor=ToolExecutor([], 10),
        checkpointer=InMemorySaver() if checkpoint_db is None else None, checkpoint_db=checkpoint_db,
        tool_journal=tool_journal, execution_archive=execution_archive,
        retirement_ledger=retirement_ledger, report_lookup=report_lookup,
        report_open_lookup=report_open_lookup, summary_store=summary_store,
        planning_store=planning_store, research_store=research_store,
        thread_deletion_store=thread_deletion_store, report_store=report_store,
        thread_deletion_deadline_seconds=thread_deletion_deadline_seconds)


def work(root):
    root = Path(root)
    fixture = json.loads((root / "fixture.json").read_text(encoding="utf-8"))
    persistence = authorized_components(isolated_db_env())
    value = harness(persistence)
    original = value._projector.emit
    def pause(**kwargs):
        if kwargs["type"] is EventType.DONE:
            if fixture["after_event"]:
                original(**kwargs)
            (root / "ready").write_text("completed", encoding="utf-8")
            threading.Event().wait()
        return original(**kwargs)
    value._projector.emit = pause
    value._finalize_run(fixture["run_id"], RunStatus.COMPLETED, content="合成测试的已保存回答",
        expected_execution_token=fixture["token"], terminal_payload=PAYLOAD)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", required=True)
    work(parser.parse_args().root)
