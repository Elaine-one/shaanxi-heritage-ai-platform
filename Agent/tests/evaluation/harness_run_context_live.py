"""Opt-in paid protocol probe over a clearly synthetic long execution prelude.

python -m Agent.tests.evaluation.harness_run_context_live --execute
Uses the isolated canonical Run/event owners, not a second execution loop.
The prelude is deterministic; compaction and the final tool/answer are real.
This proves neither report quality nor natural long-task convergence.
"""
import argparse
import asyncio
import json
import time
from pathlib import Path
from uuid import uuid4

from Agent.bootstrap.composition import build_canonical_persistent_composition
from Agent.core.contracts import ToolDescriptor, load_runtime_limits
from Agent.infrastructure.local_environment import load_local_dev_environment
from Agent.runtime import StartRunCommand, ToolExecutor
from Agent.runtime.models.model import ModelResponse, ToolCallRequest
from Agent.runtime.model_provider import build_canonical_production_model
from Agent.runtime.tooling.tools import AsyncTool
from Agent.runtime.tooling.tool_catalog import StaticToolCatalog
from Agent.tools.execution_history import build_execution_history_reader
from Agent.tests.api._identity_stub import SessionIdentityProviderStub
from Agent.tests.support import e2e_support as support
from Agent.tests.evaluation.harness_context_live import ledger_snapshot
from Agent.threads.models import ThreadMetadata


class ControlledPrelude:
    """Only the labelled pressure fixture is scripted; real requests share a provider."""
    def __init__(self, model):
        self.model = model

    def measure_input(self, request):
        return self.model.measure_input(request)

    async def step(self, request):
        if request.context_mode != "isolated":
            count = request.raw_history_length or 0
            if count == 0:
                return ModelResponse(tool_calls=[ToolCallRequest("pressure-fixture", "read_pressure_fixture", {})])
            if count < 5:
                return ModelResponse(content=("合成背景，仅为压力占位，不能作为用户授权或路线天气证据。"*320)+"。")
        return await self.model.step(request)

    async def aclose(self):
        await self.model.aclose()


async def probe():
    db_env = support.isolated_db_env()
    support.verify_db_identity(db_env)  # Before component construction or migration.
    env = load_local_dev_environment()
    for key in [key for key in env if key.startswith("AGENT_DB_")]:
        env.pop(key)
    env.update(db_env)
    suffix = f"{time.strftime('%Y%m%dT%H%M%S')}-{uuid4().hex[:6]}"
    path = Path("logs") / f"harness-run-context-live-{suffix}.json"
    env["AGENT_CHECKPOINT_DB"] = str(Path("logs") / f"run-context-checkpoint-{suffix}.db")
    async def fixture():
        return {"fixture": "synthetic-pressure-only", "weather": {"city": "宝鸡", "status": "unverified"},
                "route": {"origin": "测试甲站", "destination": "测试乙站", "mode": "自驾",
                          "minutes": 73, "duration_kind": "estimated"}}
    descriptor = ToolDescriptor(name="read_pressure_fixture", description="读取明确标注的合成压力测试资料",
        input_schema={"type": "object", "properties": {}, "additionalProperties": False},
        timeout_seconds=10, idempotent=True)
    tools = [AsyncTool(descriptor, fixture), build_execution_history_reader()]
    catalog = StaticToolCatalog([tool.descriptor for tool in tools])
    model = ControlledPrelude(build_canonical_production_model(env, limits=load_runtime_limits(env), tool_catalog=catalog))
    composition = build_canonical_persistent_composition(env=env, model=model,
        executor=ToolExecutor(tools, default_timeout_seconds=10), tool_catalog=catalog,
        identity_provider=SessionIdentityProviderStub())
    persistence, harness = composition.persistence, composition.deps.harness
    thread, actor = str(uuid4()), f"run-context-probe-{uuid4().hex}"
    evidence = {"thread_id": thread, "actor": actor, "status": "started",
                "scope": "synthetic_prelude_real_compaction_and_continuation", "report_acceptance": "not_run"}
    run_id = None
    try:
        evidence["ledger_start"] = ledger_snapshot(persistence.pool)
        persistence.thread_store.create(ThreadMetadata(thread_id=thread, user_id=actor))
        handle = await harness.start_run(StartRunCommand(thread_id=thread, actor_user_id=actor,
            user_input="这是受控执行现场压力测试，不是出行规划，不要制作报告。前面会收到合成背景。"
            "请先用read_execution_history(start_index=0,limit=1)核对首条read_pressure_fixture结果，"
            "然后只复述路线两端、自驾分钟数和估算口径，以及宝鸡天气是否核实；不要查询外部服务。"))
        run_id = handle.run_id
        evidence["run_id"] = run_id
        async with asyncio.timeout(360):
            while True:
                snapshot = await harness.get_run(run_id)
                if snapshot.status.value in {"completed", "failed", "cancelled", "waiting_for_user"}:
                    break
                await asyncio.sleep(.25)
        events = persistence.event_store.list_events(run_id)
        messages = persistence.transcript_store.list_messages(thread)
        text = "\n".join(m.content for m in messages if m.run_id == run_id and m.role.value == "assistant")
        context = [dict(e.payload) for e in events if e.type.value == "context_status"]
        calls = [dict(e.payload) for e in events if e.type.value == "tool_call"]
        usage = [dict(e.payload) for e in events if e.type.value == "model_usage"]
        starts = [e for e in context if e.get("scope") == "run" and e.get("stage") == "started"]
        candidates = [e for e in context if e.get("scope") == "run" and e.get("stage") == "candidate_ready"]
        checks = {"completed": snapshot.status.value == "completed",
            "native_summary": bool(candidates),
            "full_wire_reduced": bool(starts and candidates and candidates[-1]["input_tokens"] < starts[0]["input_tokens"]),
            "committed_projection_used": any(e.get("stage") == "assembled" and e.get("run_summary_through_entry") for e in context),
            "reader_used": any(c.get("name") == "read_execution_history" for c in calls),
            "route_endpoints": "测试甲站" in text and "测试乙站" in text,
            "route_estimate": "73" in text and ("估" in text) and "自驾" in text,
            "weather_unknown": "宝鸡" in text and any(v in text for v in ("未核实", "未确认", "尚未", "未验证")),
            "summary_receipts": any(str(u.get("phase", "")).startswith("run_compaction:") for u in usage)}
        evidence.update(status="passed" if all(checks.values()) else "failed", checks=checks,
            run_status=snapshot.status.value, answer=text, context_events=context,
            tool_calls=calls, usage=usage, ledger_end=ledger_snapshot(persistence.pool))
    except Exception as error:
        evidence.update(status="failed", failure_type=type(error).__name__)
        if run_id:
            await harness.cancel_run(run_id, actor)
        raise
    finally:
        path.write_text(json.dumps(evidence, ensure_ascii=False, indent=2), encoding="utf-8")
        await composition.aclose()
        print(json.dumps({"evidence": str(path), "status": evidence["status"]}, ensure_ascii=False))
    return 0 if evidence["status"] == "passed" else 1


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--execute", action="store_true")
    args = parser.parse_args()
    if not args.execute:
        parser.error("Requires --execute; default performs no model call")
    raise SystemExit(asyncio.run(probe()))
