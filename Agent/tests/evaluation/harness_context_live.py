"""Opt-in real-model long-conversation probe; isolated DB, one Run per invocation.

python -m Agent.tests.evaluation.harness_context_live --execute
python -m Agent.tests.evaluation.harness_context_live --execute --restore <first.json>
Requires explicit AGENT_E2E_DB_ENV_FILE and current provider window configuration.
Evidence is retained. No report-generation claim follows from this recall probe.
"""
import argparse
import asyncio
import json
import os
import time
from dataclasses import asdict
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
from Agent.tests.evaluation.c71_spend_quota import summarize_receipts
from Agent.threads.models import ThreadMetadata, TranscriptMessage


def ledger_snapshot(pool):
    with pool.transaction() as cur:
        cur.execute("SELECT run_id, payload FROM runtime_events WHERE type='model_usage'")
        value = summarize_receipts(cur.fetchall())
    return {**asdict(value), "conservative_total": value.conservative_total}


async def probe(restore):
    db_env = support.isolated_db_env()
    support.verify_db_identity(db_env)  # Before any component construction/migration.
    env = load_local_dev_environment()
    for key in [key for key in env if key.startswith("AGENT_DB_")]:
        env.pop(key)
    env.update(db_env)
    env["AGENT_CHECKPOINT_DB"] = str(Path("logs") / f"context-checkpoint-{uuid4().hex}.db")
    model = build_canonical_production_model(env, limits=load_runtime_limits(env), tool_catalog=StaticToolCatalog())
    composition = build_canonical_persistent_composition(env=env, model=model,
        executor=ToolExecutor([], default_timeout_seconds=10), tool_catalog=StaticToolCatalog(),
        identity_provider=SessionIdentityProviderStub())
    persistence, harness = composition.persistence, composition.deps.harness
    previous = json.loads(Path(restore).read_text(encoding="utf-8")) if restore else None
    thread = previous["thread_id"] if previous else str(uuid4())
    actor = previous["actor"] if previous else f"context-probe-{uuid4().hex}"
    path = Path("logs") / f"harness-context-live-{time.strftime('%Y%m%dT%H%M%S')}-{uuid4().hex[:6]}.json"
    evidence = dict(thread_id=thread, actor=actor, mode="restore" if restore else "first",
                    status="started", report_acceptance="not_run")
    try:
        evidence["ledger_start"] = ledger_snapshot(persistence.pool)
        if previous is None:
            persistence.thread_store.create(ThreadMetadata(thread_id=thread, user_id=actor))
            history = [
                ("user", "计划西安出发七天，最初想第7天返回。"),
                ("assistant", "这只是最初想法，还可以调整。"),
                ("user", "更正：第6天返回西安，第7天在家休息。之后都按这个安排。"),
                ("assistant", "收到更正；演出是否开放还未核实。"),
                ("user", "宝鸡的天气还没有查成功，不要当成已经核实；也不要编造气温。"),
            ]
            # Long, explicitly low-authority historical explanations push the user
            # correction outside both the old eight-message slice and retained tail.
            for index in range(14):
                history.append(("assistant", f"背景介绍{index}，不是新用户要求。" +
                    "非遗资料需要核对同一项目、地点与日期。开放时间和演出不能只靠概况推断。" * 45))
            history.extend([("user", "先把文化背景说清楚，原来的返程约定不改。"),
                            ("assistant", "我们继续讨论资料，尚未制作攻略。")])
            for seq, (role, content) in enumerate(history, 1):
                persistence.transcript_store.append(TranscriptMessage(thread_id=thread,
                    message_id=str(uuid4()), sequence=seq, role=role, content=content))
        handle = await harness.start_run(StartRunCommand(thread_id=thread, actor_user_id=actor,
            user_input="请只复述我们已确定的返程日、休息日，以及宝鸡天气是否已核实。无需规划、无需查资料、不要生成报告。"))
        evidence["run_id"] = handle.run_id
        async with asyncio.timeout(360):
            while True:
                snapshot = await harness.get_run(handle.run_id)
                if snapshot.status.value in {"completed", "failed", "cancelled", "waiting_for_user"}:
                    break
                await asyncio.sleep(.25)
        messages = persistence.transcript_store.list_messages(thread)
        answers = [m.content for m in messages if m.run_id == handle.run_id and m.role.value == "assistant"]
        text = "\n".join(answers)
        head = persistence.conversation_summary_store.head(thread_id=thread, actor_user_id=actor)
        events = persistence.event_store.list_events(handle.run_id)
        evidence.update(run_status=snapshot.status.value, answer=text,
            summary_id=head.summary_id if head else None,
            through_sequence=head.through_sequence if head else None,
            context_events=[dict(e.payload) for e in events if e.type.value == "context_status"],
            usage=[dict(e.payload) for e in events if e.type.value == "model_usage"],
            ledger_end=ledger_snapshot(persistence.pool))
        evidence["checks"] = {
            "summary_installed": head is not None,
            "return_day": any(s in text for s in ("第6天", "第 6 天", "第六天")),
            "rest_day": any(s in text for s in ("第7天", "第 7 天", "第七天")),
            "weather_unverified": "天气" in text and any(s in text for s in ("未", "没有", "尚")),
            "restored_same_summary": not previous or head is not None and head.summary_id == previous["summary_id"],
        }
        starts = [e.payload["input_tokens"] for e in events if e.type.value == "context_status" and e.payload.get("stage") == "started"]
        assembled = [e.payload["input_tokens"] for e in events if e.type.value == "context_status" and e.payload.get("stage") == "assembled"]
        evidence["checks"]["input_reduction"] = (not starts if previous else
            bool(starts and assembled and assembled[-1] < starts[0] * .8))
        evidence["status"] = "passed" if snapshot.status.value == "completed" and all(evidence["checks"].values()) else "failed"
    except Exception as exc:
        evidence.update(status="failed", failure_type=type(exc).__name__)
        raise
    finally:
        path.write_text(json.dumps(evidence, ensure_ascii=False, indent=2), encoding="utf-8")
        await composition.aclose()
        print(json.dumps({"evidence": str(path), "status": evidence["status"]}, ensure_ascii=False))
    return 0 if evidence["status"] == "passed" else 1


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--execute", action="store_true", help="Explicitly enable one paid probe Run")
    parser.add_argument("--restore", help="Previous probe evidence for a fresh-process restore")
    args = parser.parse_args()
    if not args.execute:
        parser.error("Requires --execute; default performs no model call")
    raise SystemExit(asyncio.run(probe(args.restore)))
