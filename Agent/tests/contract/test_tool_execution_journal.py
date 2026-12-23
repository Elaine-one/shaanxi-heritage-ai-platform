"""Receipts survive actual process death without replaying committed effects."""
import asyncio
import json
import subprocess
import sys
import time

import pytest
from pydantic import ValidationError

from Agent.core.contracts import ErrorCode, ToolDescriptor
from Agent.runtime.execution.errors import HarnessRuntimeError
from Agent.runtime.checkpointing.checkpoint_journal import SqliteToolExecutionJournal
from Agent.runtime.checkpointing.tool_journal import InMemoryToolExecutionJournal


def kernel(journal, *, actor="owner"):
    from langgraph.checkpoint.memory import InMemorySaver
    from Agent.core.contracts import InMemoryRuntimeEventStore, for_testing
    from Agent.runtime import ControlledLoop, RuntimeEventProjector, ToolExecutor
    from Agent.runtime.models.model import ModelResponse
    class Model:
        calls = []
        async def step(self, request):
            self.calls.append(request)
            return ModelResponse(content="完成", done=True, token_usage=7)
    model, events = Model(), InMemoryRuntimeEventStore()
    loop = ControlledLoop(model=model, executor=ToolExecutor([], default_timeout_seconds=10),
        projector=RuntimeEventProjector(events), limits=for_testing(), is_cancelled=lambda: False,
        actor_user_id=actor, checkpointer=InMemorySaver(), tool_journal=journal)
    return loop, model, events


async def seed_round(loop, journal, *, scope_change=None, expired=False, route="tools", pending_calls=()):
    """播种一个工具轮恢复位点（A 新图形态）。

 新协议位点 = 最后一条 AI 消息带 tool_calls + batch_plan 在 state；
 ``aupdate_state(as_node="agent_steps.after_model")`` 让 next 经 after_model
 钩子的路由落在 ``("tools",)``（执行待发生）。``route != "tools"`` 播种
 非工具位点（等价旧 route="again" 的 wrong-phase 反例）。
 """
    from datetime import timedelta
    from Agent.core.contracts import utc_now
    from Agent.runtime.checkpointing.checkpoint import checkpoint_thread_id
    from Agent.runtime.loop.agent_state import initial_agent_state
    from langchain_core.messages import AIMessage

    state = initial_agent_state(user_input="原始指令", deadline_seconds=300)
    scope = dict(run_id="run", thread_id="thread", actor_user_id="owner", journal=journal.namespace)
    if scope_change:
        scope[scope_change] = "forged"
    state.update(execution_scope=scope, model_steps=1, total_tokens=3)
    if expired:
        state["deadline"] = (utc_now()-timedelta(seconds=1)).isoformat()
    calls = [dict(c) for c in pending_calls]
    if route == "tools":
        if not calls:
            calls = [{"tool_call_id": "seed-1", "name": "noop", "arguments": {}}]
        state["messages"] = [AIMessage(content="", tool_calls=[
            {"name": str(c["name"]), "args": dict(c.get("arguments") or {}),
             "id": str(c["tool_call_id"])} for c in calls])]
        state["batch_plan"] = {
            str(c["tool_call_id"]): {"kind": "scheduled",
                "call": {"tool_call_id": str(c["tool_call_id"]), "name": str(c["name"]),
                         "arguments": dict(c.get("arguments") or {})}}
            for c in calls}
    config = {"configurable": {"thread_id": checkpoint_thread_id("run")}}
    await loop._graph.aupdate_state(config, state, as_node="agent_steps.after_model")


@pytest.mark.parametrize("change", ["run_id", "thread_id", "actor_user_id", "journal", "expired", "phase"])
def test_recovery_refuses_other_scope_site_expired_time_and_wrong_phase(change):
    async def scenario():
        journal = InMemoryToolExecutionJournal()
        loop, model, _ = kernel(journal)
        await seed_round(loop, journal, scope_change=change if change not in {"expired", "phase"} else None,
                         expired=change == "expired", route="again" if change == "phase" else "tools")
        with pytest.raises(HarnessRuntimeError) as error:
            await loop.run(run_id="run", thread_id="thread", user_input="不能覆盖原始指令", restore_tool_round=True)
        assert error.value.code is (ErrorCode.RUN_LIMIT_EXCEEDED if change == "expired" else ErrorCode.CHECKPOINT_FAILURE)
        assert not model.calls
    asyncio.run(scenario())


def test_interaction_resume_cannot_bypass_tool_round_recovery_admission():
    async def scenario():
        journal = InMemoryToolExecutionJournal()
        loop, model, _ = kernel(journal)
        await seed_round(loop, journal)
        with pytest.raises(HarnessRuntimeError) as error:
            await loop.run(run_id="run", thread_id="thread", user_input="", resume_answer="假交互恢复")
        assert error.value.code is ErrorCode.CHECKPOINT_FAILURE
        assert not model.calls
        await journal.aclose()
    asyncio.run(scenario())


@pytest.mark.parametrize("backend", ["memory", "sqlite"])
def test_recovery_site_requires_live_exact_capability(tmp_path, backend):
    from Agent.runtime.checkpointing.tool_journal import ExecutionSiteLease
    async def scenario():
        journal = InMemoryToolExecutionJournal() if backend == "memory" else SqliteToolExecutionJournal(tmp_path / "site.db")
        loop, model, _ = kernel(journal)
        try:
            await seed_round(loop, journal)
            async with journal.execution_guard("run") as site:
                point = await loop.inspect_recovery_site(run_id="run", thread_id="thread", execution_site=site)
                assert point["model_steps"] == 1
                for candidate, run_id in [(ExecutionSiteLease(journal.namespace, "run"), "run"),
                                          (site, "another-run")]:
                    with pytest.raises(HarnessRuntimeError):
                        await loop.run(run_id=run_id, thread_id="thread", user_input="", execution_site=candidate,
                                       restore_tool_round=True)
            with pytest.raises(HarnessRuntimeError):
                await loop.run(run_id="run", thread_id="thread", user_input="", execution_site=site,
                               restore_tool_round=True)
            assert not model.calls
        finally:
            await journal.aclose()
    asyncio.run(scenario())


@pytest.mark.parametrize("settled,expected", [(False, 103), (True, 73)])
def test_unknown_tool_retains_auxiliary_reservation_or_actual_usage_before_refusing(settled, expected):
    from Agent.core.contracts import EventType
    from Agent.runtime.models.model import ToolCallRequest
    from Agent.runtime.tooling.tools import AsyncTool, ToolExecutor
    from Agent.runtime.checkpointing.tool_journal import call_fingerprint
    async def scenario():
        journal = InMemoryToolExecutionJournal()
        loop, model, _ = kernel(journal)
        called = []
        async def write():
            called.append(True)
        descriptor = ToolDescriptor(name="write", description="非幂等写入", input_schema={"type": "object"},
            timeout_seconds=10, mutation_scope="plan")
        loop._executor = ToolExecutor([AsyncTool(descriptor, write)], default_timeout_seconds=10)
        call = ToolCallRequest("write-id", "write", {})
        await seed_round(loop, journal, pending_calls=[{"tool_call_id": call.tool_call_id, "name": call.name, "arguments": {}}])
        fingerprint = call_fingerprint(run_id="run", thread_id="thread", actor_user_id="owner", round_index=0,
                                       call=call, descriptor=descriptor)
        await journal.begin(("run", 0, "write-id"), fingerprint=fingerprint, attempt_id="dead", recovery_safe=False)
        receipt = dict(call_id="aux-call", phase="review:reserved", reserved_tokens=100, tool_round=0,
                       tool_call_id="write-id", auxiliary_invocation_id="one-review")
        loop._projector.emit(run_id="run", thread_id="thread", type=EventType.MODEL_USAGE, payload=receipt)
        if settled:
            loop._projector.emit(run_id="run", thread_id="thread", type=EventType.MODEL_USAGE,
                payload={**receipt, "phase": "review:settled", "actual_tokens": 70})
        result = await loop.run(run_id="run", thread_id="thread", user_input="", restore_tool_round=True)
        assert result.error.error.details["reason"] == "tool_execution_outcome_unknown"
        assert result.total_tokens == expected and result.model_steps == 2
        assert not called and not model.calls
    asyncio.run(scenario())


@pytest.mark.parametrize("backend", ["memory", "sqlite"])
def test_receipt_replay_conflict_unknown_and_stale_completion(tmp_path, backend):
    async def scenario():
        journal = InMemoryToolExecutionJournal() if backend == "memory" else SqliteToolExecutionJournal(tmp_path / "site.db")
        key = ("run", 0, "call")
        outcome = {"result": {"name": "read"}, "auxiliary_tokens": 11, "auxiliary_steps": 1}
        try:
            assert await journal.begin(key, fingerprint="hash", attempt_id="first", recovery_safe=False) is None
            with pytest.raises(HarnessRuntimeError) as error:
                await journal.begin(key, fingerprint="hash", attempt_id="second", recovery_safe=False)
            assert error.value.error.details["reason"] == "tool_execution_outcome_unknown"
            assert await journal.begin(key, fingerprint="hash", attempt_id="second", recovery_safe=True) is None
            with pytest.raises(HarnessRuntimeError):
                await journal.finish(key, fingerprint="hash", attempt_id="first", outcome=outcome)
            await journal.finish(key, fingerprint="hash", attempt_id="second", outcome=outcome)
            assert await journal.completed_usage("run", 0) == {"call": (11, 1)}
            assert await journal.begin(key, fingerprint="hash", attempt_id="third", recovery_safe=False) == outcome
            with pytest.raises(HarnessRuntimeError) as error:
                await journal.begin(key, fingerprint="wrong-scope", attempt_id="third", recovery_safe=True)
            assert error.value.error.details["reason"] == "tool_receipt_identity_mismatch"
            # Returned values cannot mutate the authoritative cached receipt.
            changed = await journal.begin(key, fingerprint="hash", attempt_id="third", recovery_safe=False)
            changed["auxiliary_tokens"] = 0
            assert (await journal.begin(key, fingerprint="hash", attempt_id="fourth", recovery_safe=False))["auxiliary_tokens"] == 11
        finally:
            await journal.aclose()
        with pytest.raises(HarnessRuntimeError):
            async with journal.execution_guard("run"):
                pytest.fail("已关闭站点不得进入模型调用")
    asyncio.run(scenario())


@pytest.mark.parametrize("overrides", [{"idempotent": False}, {"idempotent": True, "mutation_scope": "plan"}])
def test_unknown_retry_requires_explicit_read_safety(overrides):
    with pytest.raises(ValidationError):
        ToolDescriptor(name="write", description="test", input_schema={"type": "object"},
            timeout_seconds=10, recovery_safe=True, **overrides)


def test_two_site_instances_cannot_execute_same_run_concurrently(tmp_path):
    async def scenario():
        first = SqliteToolExecutionJournal(tmp_path / "site.db")
        second = SqliteToolExecutionJournal(tmp_path / "site.db")
        async with first.execution_guard("run"):
            with pytest.raises(HarnessRuntimeError) as error:
                async with second.execution_guard("run"):
                    pytest.fail("不能接管仍在执行的站点")
            assert error.value.error.details["reason"] == "execution_site_busy"
            async with second.execution_guard("other-run"):
                pass
        async with second.execution_guard("run"):
            pass
        await first.aclose()
        await second.aclose()
    asyncio.run(scenario())


def test_expanded_lock_path_can_exceed_windows_legacy_limit_without_changing_identity(tmp_path):
    root = tmp_path / ("site-" + "x" * max(1, 214-len(str(tmp_path))))
    root.mkdir(parents=True)
    path = root / "site.db"
    assert len(str(path.with_name(path.name+".run-locks") / ("f"*64+".lock"))) > 260
    async def scenario():
        first, second = SqliteToolExecutionJournal(path), SqliteToolExecutionJournal(path)
        assert first.namespace == second.namespace
        try:
            async with first.execution_guard("run"):
                with pytest.raises(HarnessRuntimeError) as error:
                    async with second.execution_guard("run"):
                        pytest.fail("Long paths must not split a single OS lock")
                assert error.value.error.details["reason"] == "execution_site_busy"
            async with second.execution_guard("run"):
                pass
        finally:
            await first.aclose()
            await second.aclose()
    asyncio.run(scenario())


def test_fingerprint_covers_scope_call_parameters_and_tool_contract():
    from dataclasses import replace
    from Agent.runtime.models.model import ToolCallRequest
    from Agent.runtime.checkpointing.tool_journal import call_fingerprint
    descriptor = ToolDescriptor(name="read", description="test", input_schema={"type": "object"}, timeout_seconds=10)
    call = ToolCallRequest("id", "read", {"query": "甲"})
    original = dict(run_id="run", thread_id="thread", actor_user_id="owner", round_index=0, call=call, descriptor=descriptor)
    base = call_fingerprint(**original)
    changes = [dict(run_id="other"), dict(thread_id="other"), dict(actor_user_id="other"), dict(round_index=1),
        dict(call=replace(call, tool_call_id="other")), dict(call=replace(call, arguments={"query": "乙"})),
        dict(descriptor=descriptor.model_copy(update={"timeout_seconds": 11}))]
    assert all(call_fingerprint(**{**original, **change}) != base for change in changes)
    # persists_research 是分类元数据，不参与调用身份：升级新增该字段不得
    # 改变既有工具指纹（否则在途 Run 的持久回执会 identity_mismatch）。
    assert call_fingerprint(
        **{**original, "descriptor": descriptor.model_copy(
            update={"persists_research": True})}) == base


def test_unknown_tool_is_a_tool_result_instead_of_dispatcher_attribute_error():
    from Agent.runtime.models.model import ModelResponse, ToolCallRequest
    async def scenario():
        journal = InMemoryToolExecutionJournal()
        loop, model, _ = kernel(journal)
        async def step(request):
            if request.pending_tool_results:
                assert not request.pending_tool_results[0].ok
                assert "不存在" in request.pending_tool_results[0].error_message
                return ModelResponse(content="已识别工具不可用", done=True, token_usage=1)
            return ModelResponse(tool_calls=[ToolCallRequest("missing", "missing_tool", {})], token_usage=1)
        model.step = step
        result = await loop.run(run_id="run", thread_id="thread", user_input="原始指令")
        assert result.status.value == "completed"
        await journal.aclose()
    asyncio.run(scenario())


def test_parallel_failure_waits_for_siblings_and_blocks_uncertain_replay():
    from Agent.runtime.models.model import ModelResponse, ToolCallRequest
    from Agent.runtime.tooling.tools import AsyncTool, ToolExecutor
    from Agent.runtime.checkpointing.tool_journal import journal_error
    async def scenario():
        entered, cleaned = asyncio.Event(), []
        class BrokenFinish(InMemoryToolExecutionJournal):
            async def finish(self, key, **kwargs):
                if key[2] == "write":
                    await entered.wait()
                    raise journal_error("tool_receipt_attempt_stale")
                return await super().finish(key, **kwargs)
        journal = BrokenFinish()
        loop, model, _ = kernel(journal)
        writes = []
        async def write():
            writes.append(1)
            return {"written": True}
        async def read():
            entered.set()
            try:
                await asyncio.Event().wait()
            finally:
                await asyncio.sleep(.01)
                cleaned.append(True)
        write_desc = ToolDescriptor(name="write", description="write", input_schema={"type": "object"},
            timeout_seconds=30, mutation_scope="plan")
        read_desc = ToolDescriptor(name="read", description="read", input_schema={"type": "object"},
            timeout_seconds=30, idempotent=True, recovery_safe=True)
        loop._executor = ToolExecutor([AsyncTool(write_desc, write), AsyncTool(read_desc, read)], default_timeout_seconds=30)
        async def step(request):
            return ModelResponse(tool_calls=[ToolCallRequest("write", "write", {}), ToolCallRequest("read", "read", {})])
        model.step = step
        result = await loop.run(run_id="run", thread_id="thread", user_input="原始指令")
        assert result.status.value == "failed" and cleaned == [True] and writes == [1]
        entered.clear()
        restored = await loop.run(run_id="run", thread_id="thread", user_input="", restore_tool_round=True)
        assert restored.error.error.details["reason"] == "tool_execution_outcome_unknown"
        assert not entered.is_set() and writes == [1]
        await journal.aclose()
    asyncio.run(scenario())


def worker(root, *arguments):
    return [sys.executable, "-m", "Agent.tests.fixtures.tool_recovery_worker", "--root", str(root), *arguments]


@pytest.mark.slow
@pytest.mark.parametrize("unknown_write,deny_write", [(False, False), (True, False), (False, True)])
def test_kill_process_then_recover_without_duplicate_write_or_review(tmp_path, unknown_write, deny_write):
    flags = ["--unknown-write"] if unknown_write else []
    stdout = (tmp_path / "worker-stdout.log").open("wb")
    stderr = (tmp_path / "worker-stderr.log").open("wb")
    process = subprocess.Popen(worker(tmp_path, *flags), stdout=stdout, stderr=stderr,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    try:
        deadline = time.monotonic()+25
        while not (tmp_path / "ready").exists():
            if process.poll() is not None:
                pytest.fail((tmp_path / "worker-stderr.log").read_text(encoding="utf-8", errors="replace"))
            if time.monotonic() >= deadline:
                boot = tmp_path / "worker-boot"
                pytest.fail(f"受控进程未就绪；stage={boot.read_text() if boot.exists() else 'python_startup'}；"+
                    (tmp_path / "worker-stderr.log").read_text(encoding="utf-8", errors="replace")[-2000:])
            time.sleep(.05)
        assert json.loads((tmp_path / "counter.json").read_text(encoding="utf-8")) == 1
        # A second actual process must fail before touching the still-live graph.
        peer = subprocess.run(worker(tmp_path, "--restore", "--output", "peer.json", *flags),
            capture_output=True, timeout=20, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        assert peer.returncode == 0, peer.stderr.decode("utf-8", errors="replace")
        assert json.loads((tmp_path / "peer.json").read_text(encoding="utf-8"))["reason"] == "execution_site_busy"
        process.kill()
        process.communicate(timeout=10)
        restore_flags = [*flags, *(["--deny-write"] if deny_write else [])]
        completed = subprocess.run(worker(tmp_path, "--restore", *restore_flags), capture_output=True, timeout=25,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        assert completed.returncode == 0, completed.stderr.decode("utf-8", errors="replace")
        evidence = json.loads((tmp_path / "result.json").read_text(encoding="utf-8"))
        assert evidence["counter"] == 1
        if unknown_write:
            assert evidence["status"] == "failed"
            assert evidence["error_reason"] == "tool_execution_outcome_unknown"
            assert evidence["calls"] == []
        else:
            assert evidence["status"] == "completed"
            assert evidence["model_steps"] == 2 and evidence["tool_rounds"] == 1
            assert evidence["total_tokens"] == 10  # main3 + final main7（审阅已移除）
            assert evidence["calls"] == ["conversation"]
    finally:
        if process.poll() is None:
            process.kill()
            process.communicate(timeout=10)
        stdout.close()
        stderr.close()
