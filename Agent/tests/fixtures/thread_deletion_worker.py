"""Thread deletion workers: live run, revoke-only crash, site-purge crash, resume."""
import argparse
import asyncio
import json
import time
from pathlib import Path

from Agent.core.contracts import ContextOutput, RunStatus, for_testing
from Agent.runtime import (ControlledLoop, HarnessRuntimeError, ModelResponse,
                           RuntimeEventProjector, ToolExecutor)
from Agent.runtime.checkpointing.checkpoint import open_sqlite_checkpointer
from Agent.runtime.checkpointing.checkpoint_journal import SqliteToolExecutionJournal
from Agent.tests.support.e2e_support import authorized_components, isolated_db_env
from Agent.tests.fixtures.completion_recovery_worker import harness as build_harness


class ProxyJournal:
    def __init__(self, journal, ready):
        self._journal = journal
        self._ready = ready

    def __getattr__(self, name):
        return getattr(self._journal, name)

    def execution_guard(self, run_id):
        return self._journal.execution_guard(run_id)

    async def purge_thread_run(self, run_id, checkpoint_thread, **kwargs):
        result = await self._journal.purge_thread_run(run_id, checkpoint_thread, **kwargs)
        await self._ready()
        return result


def _harness(persistence, fixture, journal):
    return build_harness(
        persistence, checkpoint_db=fixture["checkpoint_db"], tool_journal=journal,
        execution_archive=persistence.execution_archive,
        retirement_ledger=persistence.retirement_store,
        report_lookup=persistence.report_store.list_for_run,
        report_open_lookup=persistence.report_store.has_open_for_run,
        summary_store=persistence.conversation_summary_store,
        planning_store=persistence.planning_store,
        research_store=persistence.research_store,
        thread_deletion_store=persistence.thread_deletion_store,
        report_store=persistence.report_store,
        thread_deletion_deadline_seconds=5.0)


async def work(root, mode):
    root = Path(root)
    fixture = json.loads((root / "fixture.json").read_text(encoding="utf-8"))
    persistence = authorized_components(isolated_db_env())
    journal = SqliteToolExecutionJournal(fixture["checkpoint_db"])
    try:
        if mode == "revoke-only":
            persistence.thread_deletion_store.revoke(fixture["thread_id"], fixture["actor"])
            (root / "ready").write_text("revoked", encoding="utf-8")
            await asyncio.Event().wait()

        if mode == "active-run":
            saver = await open_sqlite_checkpointer(fixture["checkpoint_db"])

            class Model:
                started = False

                async def step(self, request):
                    if not Model.started:
                        Model.started = True
                        (root / "model-started").write_text("1", encoding="utf-8")
                        time.sleep(float(fixture.get("sleep_seconds", 1.2)))
                    return ModelResponse(content="晚到的模型正文", done=True, token_usage=7)

            try:
                try:
                    result = await ControlledLoop(
                        model=Model(), executor=ToolExecutor([], 10),
                        projector=RuntimeEventProjector(persistence.event_store),
                        limits=for_testing(), is_cancelled=lambda: False,
                        actor_user_id=fixture["actor"], checkpointer=saver,
                        tool_journal=journal,
                        execution_context={"_run_execution_token": fixture["token"]},
                        execution_archive=persistence.execution_archive).run(
                            run_id=fixture["run_id"], thread_id=fixture["thread_id"],
                            user_input="合成长调用",
                            context=ContextOutput(thread_id=fixture["thread_id"],
                                                  sections=[], total_tokens=0))
                    status = result.status.value
                except HarnessRuntimeError:
                    # The deleted Thread refuses the terminal error event too;
                    # the deletion ledger, not a late event, owns this outcome.
                    status = "failed"
                (root / "result.json").write_text(json.dumps({
                    "status": status,
                }, ensure_ascii=False), encoding="utf-8")
            finally:
                await saver.conn.close()
            return

        if mode == "site-purge-crash":
            async def ready():
                (root / "ready").write_text("site-purged", encoding="utf-8")
                await asyncio.Event().wait()

            value = _harness(persistence, fixture, ProxyJournal(journal, ready))
            try:
                await value.delete_thread(fixture["thread_id"], fixture["actor"])
            finally:
                await value.aclose()
            return

        if mode in {"batch-crash", "upgrade-crash", "upgrade-committed"}:
            store = persistence.thread_deletion_store
            if mode == "batch-crash":
                def hook(thread_id, batch_index, counts):
                    if batch_index == 0:
                        (root / "ready").write_text("batch", encoding="utf-8")
                        time.sleep(3600)

                store.after_batch = hook
                value = _harness(persistence, fixture, journal)
                try:
                    await value.delete_thread(fixture["thread_id"], fixture["actor"])
                finally:
                    await value.aclose()
                return

            if mode == "upgrade-crash":
                def upgrade_hook():
                    (root / "ready").write_text("upgrade-crash", encoding="utf-8")
                    time.sleep(3600)

                store._after_scope_upgrade = upgrade_hook
                store.revoke(fixture["thread_id"], fixture["actor"])
                (root / "ready").write_text("upgrade-crash", encoding="utf-8")
                time.sleep(3600)
                return

            store.revoke(fixture["thread_id"], fixture["actor"])
            (root / "ready").write_text("upgrade-committed", encoding="utf-8")
            time.sleep(3600)
            return

        if mode in {"complete-crash", "owner-crash"}:
            def pause():
                (root / "ready").write_text(mode, encoding="utf-8")
                time.sleep(3600)

            if mode == "complete-crash":
                persistence.thread_deletion_store._after_runs_delete = pause
            else:
                persistence.thread_deletion_store._after_owner_delete = pause
            value = _harness(persistence, fixture, journal)
            try:
                await value.delete_thread(fixture["thread_id"], fixture["actor"])
            finally:
                await value.aclose()
            return

        if mode == "resume":
            value = _harness(persistence, fixture, journal)
            try:
                result = await value.delete_thread(fixture["thread_id"], fixture["actor"])
                (root / "result.json").write_text(json.dumps({
                    "phase": result.phase,
                    "cleanup_complete": result.cleanup_complete,
                    "blocked_reason": result.blocked_reason,
                    "steps": result.steps,
                }, ensure_ascii=False), encoding="utf-8")
            finally:
                await value.aclose()
            return
    finally:
        await journal.aclose()
        persistence.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", required=True)
    parser.add_argument("--mode", required=True,
                        choices=("active-run", "revoke-only", "site-purge-crash",
                                 "complete-crash", "owner-crash", "batch-crash",
                                 "upgrade-crash", "upgrade-committed", "resume"))
    args = parser.parse_args()
    asyncio.run(work(args.root, args.mode))
