"""Opt-in two-Run thinking toggle probe, persisted in the isolated usage owner.

python -m Agent.tests.evaluation.harness_thinking_live --execute
No report acceptance, raw reasoning export, migration or automatic retry.
"""
import argparse
import asyncio
import json
import time
from pathlib import Path
from uuid import uuid4

from Agent.bootstrap.composition import build_canonical_persistent_composition
from Agent.core.contracts import load_runtime_limits
from Agent.infrastructure.local_environment import load_local_dev_environment
from Agent.runtime import StartRunCommand, ToolExecutor
from Agent.runtime.model_provider import build_canonical_production_model
from Agent.runtime.tooling.tool_catalog import StaticToolCatalog
from Agent.tests.api._identity_stub import SessionIdentityProviderStub
from Agent.tests.support import e2e_support as support
from Agent.tests.evaluation.harness_context_live import ledger_snapshot
from Agent.tests.evaluation.c71_spend_quota import summarize_receipts
from Agent.threads.models import ThreadMetadata


async def probe():
    db_env = support.isolated_db_env()
    support.verify_db_identity(db_env)
    env = load_local_dev_environment()
    env = {key: value for key, value in env.items() if not key.startswith(("AGENT_DB_", "AGENT_KB_"))}
    env.update(db_env)
    env.update(LLM_MAX_TOKENS="2048", LLM_MAX_RETRIES="0", LLM_TIMEOUT_SECONDS="90",
        AGENT_STREAM_THINKING="1", AGENT_RUN_MAX_MODEL_STEPS="2", AGENT_RUN_TOKEN_BUDGET="12000",
        AGENT_RUN_WALL_CLOCK_SECONDS="120")
    suffix = f"{time.strftime('%Y%m%dT%H%M%S')}-{uuid4().hex[:6]}"
    path = Path("logs") / f"harness-thinking-live-{suffix}.json"
    evidence = dict(status="started", model=env["LLM_MODEL"], scope="two_protocol_runs_only",
        report_acceptance="not_run", cases=[])
    for enabled in (False, True):
        case = dict(thinking_enabled=enabled, expose_thinking=True)
        env["LLM_ENABLE_THINKING"] = str(int(enabled))
        env["AGENT_CHECKPOINT_DB"] = str(Path("logs") / f"thinking-live-{suffix}-{int(enabled)}.db")
        catalog = StaticToolCatalog()
        model = build_canonical_production_model(env, limits=load_runtime_limits(env), tool_catalog=catalog)
        composition = build_canonical_persistent_composition(env=env, model=model,
            executor=ToolExecutor([], 10), tool_catalog=catalog, apply_migrations=False,
            identity_provider=SessionIdentityProviderStub())
        p, harness = composition.persistence, composition.deps.harness
        run_id = None
        try:
            evidence.setdefault("ledger_start", ledger_snapshot(p.pool))
            thread, actor = str(uuid4()), "thinking-probe-" + uuid4().hex
            p.thread_store.create(ThreadMetadata(thread_id=thread, user_id=actor))
            handle = await harness.start_run(StartRunCommand(thread_id=thread, actor_user_id=actor,
                user_input="这是最小模型协议测试。只输出“就绪”两字，不要解释，不要调用工具。"))
            run_id = handle.run_id
            case.update(run_id=run_id, thread_id=thread)
            async with asyncio.timeout(140):
                while True:
                    run = p.run_store.get(run_id)
                    if run.is_terminal and run.execution_token is None:
                        break
                    if run.status.value == "waiting_for_user":
                        await harness.cancel_run(run_id, actor)
                    await asyncio.sleep(.1)
            events = p.event_store.list_events(run_id)
            thinking = [event for event in events if event.type.value == "thinking_delta"]
            usage = [event for event in events if event.type.value == "model_usage"]
            costs = summarize_receipts((run_id, event.payload) for event in usage)
            text = "".join(event.payload.get("text", "") for event in events if event.type.value == "content_delta")
            checks = dict(completed=run.status.value == "completed", public_answer="就绪" in text,
                thinking_toggle=(bool(thinking) == enabled), known_usage=costs.confirmed_tokens > 0 and costs.unknown_reserved_tokens == 0,
                no_tools=not any(event.type.value == "tool_call" for event in events),
                committed_done=sum(event.type.value == "done" for event in events) == 1)
            case.update(status="passed" if all(checks.values()) else "failed", checks=checks,
                run_status=run.status.value, thinking_event_count=len(thinking),
                thinking_characters=sum(len(event.payload.get("text", "")) for event in thinking),
                public_answer_characters=len(text), confirmed_tokens=costs.confirmed_tokens,
                unknown_reserved_tokens=costs.unknown_reserved_tokens,
                usage=[dict(event.payload) for event in usage])
        except Exception as error:
            case.update(status="failed", failure_type=type(error).__name__)
            if run_id:
                await harness.cancel_run(run_id, actor)
        finally:
            try:
                evidence["ledger_end"] = ledger_snapshot(p.pool)
            finally:
                await composition.aclose()
                evidence["cases"].append(case)
                evidence["status"] = "passed" if len(evidence["cases"]) == 2 and all(row["status"] == "passed" for row in evidence["cases"]) else "incomplete"
                path.write_text(json.dumps(evidence, ensure_ascii=False, indent=2), encoding="utf-8")
        if case["status"] != "passed":
            evidence["status"] = "failed"
            path.write_text(json.dumps(evidence, ensure_ascii=False, indent=2), encoding="utf-8")
            break
    print(json.dumps({"evidence": str(path), "status": evidence["status"]}, ensure_ascii=False))
    return 0 if evidence["status"] == "passed" else 1


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--execute", action="store_true")
    if not parser.parse_args().execute:
        parser.error("Requires --execute; default performs no model call")
    raise SystemExit(asyncio.run(probe()))
