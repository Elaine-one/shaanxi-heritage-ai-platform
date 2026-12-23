"""Crash/resume worker for execution-site retirement.

Modes:
- ``crash-before-site``: durable ledger intent exists, site not deleted, then hang.
- ``crash-after-site``: site deleted with marker, ledger still ``retiring``, then hang.
- ``resume``: run the product ``retire_run`` path and write the result.
"""
import argparse
import asyncio
import json
from pathlib import Path

from Agent.runtime import HarnessRuntimeError
from Agent.runtime.checkpointing.checkpoint_journal import SqliteToolExecutionJournal
from Agent.tests.support.e2e_support import authorized_components, isolated_db_env
from Agent.tests.fixtures.completion_recovery_worker import harness as build_harness


class CrashSite:
    def __init__(self, journal, mode, ready):
        self._journal = journal
        self._mode = mode
        self._ready = ready
        self.namespace = journal.namespace

    def guard(self, run_id):
        return self._journal.execution_guard(run_id)

    async def state(self, run_id, checkpoint_thread):
        return await self._journal.site_state(run_id, checkpoint_thread)

    async def retire(self, run_id, checkpoint_thread, *, retirement_id, proof_digest):
        if self._mode == "crash-before-site":
            await self._ready()
        counts = await self._journal.retire_site(
            run_id, checkpoint_thread, retirement_id=retirement_id,
            proof_digest=proof_digest)
        if self._mode == "crash-after-site":
            await self._ready()
        return counts


async def work(root, mode):
    root = Path(root)
    fixture = json.loads((root / "fixture.json").read_text(encoding="utf-8"))
    persistence = authorized_components(isolated_db_env())
    journal = SqliteToolExecutionJournal(fixture["checkpoint_db"])
    value = build_harness(
        persistence, checkpoint_db=fixture["checkpoint_db"], tool_journal=journal,
        execution_archive=persistence.execution_archive,
        retirement_ledger=persistence.retirement_store,
        report_lookup=persistence.report_store.list_for_run,
        report_open_lookup=persistence.report_store.has_open_for_run)
    try:
        if mode == "resume":
            try:
                result = await value.retire_run(fixture["run_id"], fixture["actor"])
            except HarnessRuntimeError as error:
                (root / "failure.json").write_text(json.dumps({
                    "code": error.code.value,
                    "reason": (error.error.details or {}).get("reason"),
                    "stage": (error.error.details or {}).get("stage"),
                    "message": error.error.message,
                }, ensure_ascii=False), encoding="utf-8")
                raise
            (root / "result.json").write_text(json.dumps({
                "checkpoint_rows": result.counts.checkpoints,
                "write_rows": result.counts.writes,
                "tool_receipts": result.counts.tool_receipts,
                "stage_receipts": result.counts.stage_receipts,
                "already_retired": result.already_retired,
                "retirement_id": result.retirement_id,
            }), encoding="utf-8")
            return

        async def ready():
            (root / "ready").write_text(mode, encoding="utf-8")
            await asyncio.Event().wait()

        saver = await value._runtime_checkpointer()
        coordinator = value._retirement_coordinator(saver)
        coordinator._site = CrashSite(journal, mode, ready)
        await coordinator.retire(run_id=fixture["run_id"], actor_user_id=fixture["actor"])
    finally:
        await value.aclose()
        await journal.aclose()
        persistence.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", required=True)
    parser.add_argument("--mode", required=True, choices=("crash-before-site", "crash-after-site", "resume"))
    args = parser.parse_args()
    asyncio.run(work(args.root, args.mode))
