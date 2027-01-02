# -*- coding: utf-8 -*-
"""生产内核同批合并（``execute_scheduled_batch``）契约。

``CachingToolExecutor.execute_parallel`` 的同批合并只在测试里被调用，
生产内核 ``execute_scheduled_batch`` 是对每个调用并行 journal 化执行。本
文件锁定合并接入生产路径后的语义：

- 整批均为描述符声明的无副作用纯读取（recovery_safe 幂等、无
  mutation_scope、非任务激活、``persists_research=False``、非版本化读取）
  时，name+规范化参数完全相同的调用只真实执行一次，其余复用首查副本；
- 每个调用（含复用者）都有各自的 preflight、journal 回执、TOOL_RESULT
  事件与 ``reused`` 标记；复用结果 ``tool_call_id`` 归本调用；
- 首查失败不合并：重复调用照常真实执行；
- 混入写/任务激活/研究落库工具（含 recovery_safe=True 但
  persists_research=True 的 capture 包装读取，如高德 walking）时整批不
  合并——跳过执行会丢失研究记录/record_id；
- 恢复重跑：既有回执优先于同批预计算结果；复用结果也写入自己的回执；
- capture 幂等——同 tool_call_id 重试只落一条研究记录。

全部使用确定性 fake 工具/存储，绝不调用真实模型或外部服务。
"""

from __future__ import annotations

import asyncio
import uuid
from datetime import timedelta

import pytest

from Agent.core.contracts import (
    ErrorCode,
    EventType,
    InMemoryRuntimeEventStore,
    ToolDescriptor,
    for_testing,
    utc_now,
)
from Agent.runtime import RuntimeEventProjector, ToolExecutor
from Agent.runtime.execution.errors import HarnessRuntimeError
from Agent.runtime.loop.agent_kernel import KernelContext
from Agent.runtime.loop.agent_kernel.execution import execute_scheduled_batch
from Agent.runtime.loop.support import LoopRuntimeContext
from Agent.runtime.models.model import ToolCallRequest
from Agent.runtime.checkpointing.tool_journal import InMemoryToolExecutionJournal
from Agent.runtime.tooling.tools import AsyncTool
from Agent.tools.research_records import capture_research_tool

RUN_ID, THREAD_ID, ACTOR, ATTEMPT = "r1", "t1", "u1", "attempt-1"


# ── 测试替身 ─────────────────────────────────────────────────────────────


class _RecordingExecutor(ToolExecutor):
    """记录真实执行调用 id 的执行器（preflight/描述符/校验沿用真实实现）。"""

    def __init__(self, tools):
        super().__init__(list(tools), default_timeout_seconds=10)
        self.executed_ids: list[str] = []

    async def execute_one(self, call, **kwargs):
        self.executed_ids.append(call.tool_call_id)
        return await super().execute_one(call, **kwargs)


class _FakeResearchStore:
    """研究记录替身：模拟 ``record(record_id=...)`` 的 ON DUPLICATE KEY 幂等
    语义——同 record_id 再落库不新增行、返回原 ID。"""

    def __init__(self) -> None:
        self.records: list[dict] = []

    def record(self, *, thread_id, actor_user_id, run_id, tool_name, query,
               result, record_id=None):
        if record_id is not None:
            for row in self.records:
                if row["record_id"] == record_id:
                    row["retried"] = True   # 幂等命中：不新增，返回原 ID
                    return record_id
        record_id = record_id or f"record-{len(self.records) + 1}"
        self.records.append({"record_id": record_id, "tool_name": tool_name,
                             "query": dict(query), "result": result})
        return record_id


class _LegacyResearchStore:
    """旧契约替身：``record`` 不接受 record_id（capture 需回退原调用形态）。"""

    def __init__(self) -> None:
        self.calls: list[dict] = []

    def record(self, *, thread_id, actor_user_id, run_id, tool_name, query, result):
        self.calls.append({"tool_name": tool_name, "query": dict(query)})
        return "legacy-record-1"


class _FakePersistence:
    def __init__(self, store) -> None:
        self.research_store = store


class _FakeComposition:
    def __init__(self, store) -> None:
        self.persistence = _FakePersistence(store)


async def _echo_read(**kwargs):
    return {"items": [{"query": kwargs.get("query", "")}]}


def _safe_read_tool(name="read_conversation_history", *, delay: float = 0.0,
                    fail_query=None, seq_counter=None) -> AsyncTool:
    """无副作用纯读取（描述符判据全绿：idempotent + recovery_safe）。"""
    async def read(**kwargs):
        if delay:
            await asyncio.sleep(delay)
        if fail_query is not None and kwargs.get("query") == fail_query:
            raise HarnessRuntimeError.from_error(
                code=ErrorCode.TOOL_ERROR, message="provider 不可用", retryable=True)
        seq = None
        if seq_counter is not None:
            seq_counter["value"] += 1
            seq = seq_counter["value"]
        content = {"items": [{"query": kwargs.get("query", "")}]}
        if seq is not None:
            content["seq"] = seq
        return content
    descriptor = ToolDescriptor(
        name=name, description=f"{name} 无副作用只读",
        input_schema={"type": "object", "properties": {"query": {"type": "string"}}},
        timeout_seconds=10, idempotent=True, recovery_safe=True)
    return AsyncTool(descriptor, read)


def _walking_tool(store) -> AsyncTool:
    """高德 walking 替身：recovery_safe=True，但经真实 capture 包装会落研究
    记录（描述符显式 persists_research=True）。"""
    descriptor = ToolDescriptor(
        name="amap_maps_walking", description="高德步行路线（recovery_safe 只读）",
        input_schema={"type": "object", "properties": {"query": {"type": "string"}}},
        timeout_seconds=10, idempotent=True, recovery_safe=True)
    return capture_research_tool(AsyncTool(descriptor, _echo_read),
                                 lambda: _FakeComposition(store))


def _write_tool(name="update_activity") -> AsyncTool:
    async def update(**kwargs):
        return {"saved": True}
    descriptor = ToolDescriptor(
        name=name, description="写工作稿",
        input_schema={"type": "object"}, timeout_seconds=10,
        idempotent=True, mutation_scope="working_draft")
    return AsyncTool(descriptor, update)


def _activation_tool(name="declare_task") -> AsyncTool:
    async def activate(**kwargs):
        return {"activated": True}
    descriptor = ToolDescriptor(
        name=name, description="任务激活声明",
        input_schema={"type": "object"}, timeout_seconds=10,
        idempotent=True, task_activation=True)
    return AsyncTool(descriptor, activate)


def _versioned_tool(name="read_working_draft") -> AsyncTool:
    async def read(**kwargs):
        return {"working_revision_id": "rev-1", "days": [{"day_index": 1}]}
    descriptor = ToolDescriptor(
        name=name, description="工作稿读取（版本化复用契约）",
        input_schema={"type": "object"}, timeout_seconds=10,
        idempotent=True, finalization=True, recovery_safe=True)
    return AsyncTool(descriptor, read)


# ── 内核装配助手 ─────────────────────────────────────────────────────────


def _kernel(tools, *, journal=None):
    store = InMemoryRuntimeEventStore()
    rt = LoopRuntimeContext(
        model=None, executor=_RecordingExecutor(tools),
        projector=RuntimeEventProjector(store), limits=for_testing(),
        is_cancelled=lambda: False, actor_user_id=ACTOR,
        tool_journal=journal, execution_attempt=ATTEMPT)
    return KernelContext(rt=rt, run_id=RUN_ID, thread_id=THREAD_ID), store


def _state():
    return {"deadline": (utc_now() + timedelta(seconds=600)).isoformat()}


def _call(call_id, name, **arguments) -> ToolCallRequest:
    return ToolCallRequest(tool_call_id=call_id, name=name,
                           arguments=dict(arguments))


def _result_events(store, *, round_index=1):
    return [event for event in store.list_events(RUN_ID)
            if event.type is EventType.TOOL_RESULT
            and event.payload.get("tool_round") == round_index]


async def _run_batch(ctx, calls, *, reuse_by_call=None, emitted=None):
    return await execute_scheduled_batch(
        ctx, _state(), calls, round_index=1,
        emitted=set() if emitted is None else emitted,
        tool_execution_context={}, prior_usage={},
        reuse_by_call=reuse_by_call)


# ── (a) 生产路径：同批重复安全只读只执行一次 ─────────────────────────────


@pytest.mark.asyncio
async def test_scheduled_batch_executes_duplicate_safe_read_once():
    ctx, store = _kernel([_safe_read_tool(delay=0.02)])
    calls = [
        _call("h1", "read_conversation_history", query="start:1"),
        _call("h2", "read_conversation_history", query="start:1"),
        _call("h3", "read_conversation_history", query="start:40"),
    ]
    reuse_by_call: dict = {}
    results = await _run_batch(ctx, calls, reuse_by_call=reuse_by_call)
    assert sorted(ctx.rt.executor.executed_ids) == ["h1", "h3"]  # h2 复用
    assert results["h1"][1] is False and results["h3"][1] is False
    assert results["h2"][1] is True                              # reused 标记
    reused = results["h2"][0]
    assert reused.tool_call_id == "h2"                           # 关联键归本调用
    assert reused.content["items"] == results["h1"][0].content["items"]
    assert reused.content["cache_hit"] is True
    assert results["h1"][0].content.get("cache_hit") is None
    # 每个调用都有自己的 TOOL_RESULT 事件（tool_call_id 各自正确）
    events = _result_events(store)
    assert sorted(event.payload["tool_call_id"] for event in events) == [
        "h1", "h2", "h3"]


@pytest.mark.asyncio
async def test_different_tools_with_same_arguments_are_not_merged():
    """合并身份必须包含工具名：不同工具同参数不得把 A 的结果冒充给 B。"""
    ctx, _store = _kernel([
        _safe_read_tool("read_conversation_history"),
        _safe_read_tool("read_execution_history"),
    ])
    calls = [
        _call("a1", "read_conversation_history", query="same"),
        _call("b1", "read_execution_history", query="same"),
    ]
    results = await _run_batch(ctx, calls, reuse_by_call={})
    assert sorted(ctx.rt.executor.executed_ids) == ["a1", "b1"]
    assert results["a1"][1] is False and results["b1"][1] is False
    assert results["b1"][0].content.get("cache_hit") is None


@pytest.mark.asyncio
async def test_merge_writes_receipt_per_call():
    """复用结果也写入自己的 journal 回执（恢复重跑时按调用标识区分）。"""
    journal = InMemoryToolExecutionJournal()
    ctx, _store = _kernel([_safe_read_tool(delay=0.02)], journal=journal)
    calls = [
        _call("h1", "read_conversation_history", query="same"),
        _call("h2", "read_conversation_history", query="same"),
    ]
    results = await _run_batch(ctx, calls, reuse_by_call={})
    assert ctx.rt.executor.executed_ids == ["h1"]
    usage = await journal.completed_usage(RUN_ID, 1)
    assert set(usage) == {"h1", "h2"}
    assert results["h2"][1] is True


@pytest.mark.asyncio
async def test_recovery_replay_prefers_journal_receipt_over_precomputed():
    """恢复重跑：既有回执优先于同批预计算结果。

    现场 1：h1 已完成（回执在场）、h2 未知（崩溃窗口）→ 重跑整批时 h1 命中
    回执、h2 复用 h1 的回执结果并写入自己的回执；全程不重新执行。
    """
    journal = InMemoryToolExecutionJournal()
    seq = {"value": 0}
    ctx, store = _kernel([_safe_read_tool(seq_counter=seq)], journal=journal)
    h1 = _call("h1", "read_conversation_history", query="same")
    await _run_batch(ctx, [h1], reuse_by_call={})
    assert ctx.rt.executor.executed_ids == ["h1"]
    calls = [h1, _call("h2", "read_conversation_history", query="same")]
    prior_emitted = {(event.type, event.payload.get("tool_call_id"))
                     for event in _result_events(store)}
    ctx.rt.executor.executed_ids.clear()
    results = await _run_batch(ctx, calls, reuse_by_call={},
                               emitted=prior_emitted)
    assert ctx.rt.executor.executed_ids == []        # 不重新执行（含 h2）
    assert results["h1"][1] is True                  # journal 命中优先
    assert results["h2"][1] is True                  # 同批合并复用
    assert results["h2"][0].tool_call_id == "h2"
    assert results["h2"][0].content["seq"] == 1      # 首查内容（非重跑新执行）
    assert results["h2"][0].content["cache_hit"] is True
    usage = await journal.completed_usage(RUN_ID, 1)
    assert set(usage) == {"h1", "h2"}
    assert len(_result_events(store)) == 2           # 事件不重复投影


# ── (b) 混入写/研究落库工具：不错误合并、不丢研究记录 ─────────────────────


@pytest.mark.asyncio
async def test_capture_marked_walking_duplicates_still_persist_research():
    """AMap walking（recovery_safe=True 但 persists_research=True）：同批
    重复调用不合并，各自执行并各自落研究记录（核心回归）。"""
    store = _FakeResearchStore()
    ctx, _store = _kernel([_walking_tool(store)])
    calls = [
        _call("w1", "amap_maps_walking", query="华山西峰"),
        _call("w2", "amap_maps_walking", query="华山西峰"),
    ]
    results = await _run_batch(ctx, calls)
    assert ctx.rt.executor.executed_ids == ["w1", "w2"]
    assert results["w1"][1] is False and results["w2"][1] is False
    assert len(store.records) == 2                          # 各自落研究记录
    assert store.records[0]["record_id"] != store.records[1]["record_id"]
    assert results["w1"][0].content["research_record_status"] == {
        "status": "persisted", "record_id": store.records[0]["record_id"]}
    assert results["w2"][0].content["research_record_status"] == {
        "status": "persisted", "record_id": store.records[1]["record_id"]}
    assert results["w2"][0].content.get("cache_hit") is None


@pytest.mark.asyncio
async def test_mixed_batch_with_write_tool_keeps_reads_unmerged():
    ctx, _store = _kernel([_safe_read_tool(), _write_tool()])
    calls = [
        _call("h1", "read_conversation_history", query="same"),
        _call("h2", "read_conversation_history", query="same"),
        _call("w1", "update_activity", activity_id="a1"),
    ]
    results = await _run_batch(ctx, calls)
    assert sorted(ctx.rt.executor.executed_ids) == ["h1", "h2", "w1"]
    assert results["h2"][1] is False
    assert results["h2"][0].content.get("cache_hit") is None


@pytest.mark.asyncio
async def test_mixed_batch_with_research_tool_keeps_all_calls_executed():
    store = _FakeResearchStore()
    ctx, _store = _kernel([_walking_tool(store), _safe_read_tool()])
    calls = [
        _call("h1", "read_conversation_history", query="same"),
        _call("h2", "read_conversation_history", query="same"),
        _call("w1", "amap_maps_walking", query="q"),
        _call("w2", "amap_maps_walking", query="q"),
    ]
    results = await _run_batch(ctx, calls)
    assert sorted(ctx.rt.executor.executed_ids) == ["h1", "h2", "w1", "w2"]
    assert len(store.records) == 2
    assert all(results[cid][1] is False for cid in ("h1", "h2", "w1", "w2"))


@pytest.mark.asyncio
async def test_task_activation_tool_blocks_batch_merge():
    ctx, _store = _kernel([_safe_read_tool(), _activation_tool()])
    calls = [
        _call("h1", "read_conversation_history", query="same"),
        _call("h2", "read_conversation_history", query="same"),
        _call("a1", "declare_task", task="plan"),
    ]
    results = await _run_batch(ctx, calls)
    assert sorted(ctx.rt.executor.executed_ids) == ["a1", "h1", "h2"]
    assert results["h2"][1] is False


@pytest.mark.asyncio
async def test_versioned_reads_stay_unmerged_in_scheduled_batch():
    """read_working_draft 等版本化读取不参与同批合并（独立复用契约不动）：
    每个调用仍真实执行，由执行器侧版本化缓存负责重复读取语义。"""
    ctx, _store = _kernel([_versioned_tool()])
    calls = [_call("d1", "read_working_draft"),
             _call("d2", "read_working_draft")]
    results = await _run_batch(ctx, calls)
    assert ctx.rt.executor.executed_ids == ["d1", "d2"]
    assert results["d2"][1] is False


# ── (c) 首查失败不合并 ───────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_failed_first_read_does_not_merge_duplicates():
    ctx, _store = _kernel([_safe_read_tool(fail_query="华阴老腔")])
    calls = [
        _call("f1", "read_conversation_history", query="华阴老腔"),
        _call("f2", "read_conversation_history", query="华阴老腔"),
    ]
    results = await _run_batch(ctx, calls)
    assert ctx.rt.executor.executed_ids == ["f1", "f2"]  # 失败不合并，照常执行
    assert results["f1"][0].ok is False and results["f2"][0].ok is False
    assert results["f2"][1] is False


# ── (d) 描述符显式标记 + capture 幂等 ──────────────────────────────


@pytest.mark.asyncio
async def test_capture_wrapper_marks_descriptor_explicitly():
    store = _FakeResearchStore()
    raw = AsyncTool(ToolDescriptor(
        name="amap_maps_walking", description="高德步行路线",
        input_schema={"type": "object"}, timeout_seconds=10,
        idempotent=True, recovery_safe=True), _echo_read)
    wrapped = capture_research_tool(raw, lambda: _FakeComposition(store))
    assert raw.descriptor.persists_research is False        # 原描述符不被修改
    assert wrapped.descriptor.persists_research is True     # 显式研究生产声明
    assert wrapped.descriptor.recovery_safe is True         # 崩溃恢复语义不变
    assert wrapped.descriptor.idempotent is True
    assert wrapped.descriptor.name == raw.descriptor.name
    assert _safe_read_tool().descriptor.persists_research is False  # 默认 False


@pytest.mark.asyncio
async def test_same_tool_call_retry_persists_single_research_record():
    """未知回执重试（同一 tool_call_id 再次执行）只落一条研究记录。

    未知回执重跑即同一调用原样再次 journal 化执行（recovery_safe 声明）：
    capture 依 ``_tool_call_id`` 生成确定性 record_id，store 幂等去重。
    """
    store = _FakeResearchStore()
    ctx, _store = _kernel([_walking_tool(store)])   # journal=None：无既有回执
    call = _call("w1", "amap_maps_walking", query="华山西峰")
    await _run_batch(ctx, [call])
    expected_id = str(uuid.uuid5(
        uuid.NAMESPACE_URL,
        f"{THREAD_ID}|{ACTOR}|{RUN_ID}|w1|amap_maps_walking|"
        '{"query": "华山西峰"}'))
    assert store.records[0]["record_id"] == expected_id     # 确定性 record_id
    # 崩溃后未知回执重试：同一 call 再次执行（回执现场未知）
    await _run_batch(ctx, [call])
    assert len(store.records) == 1                          # 不重复插入
    assert store.records[0]["retried"] is True


@pytest.mark.asyncio
async def test_capture_falls_back_for_store_without_record_id_support():
    """旧契约/测试替身（record 无 record_id 参数）：回退原调用形态不报错。"""
    legacy = _LegacyResearchStore()
    ctx, _store = _kernel([_walking_tool(legacy)])
    results = await _run_batch(ctx, [_call("w1", "amap_maps_walking", query="q")])
    assert len(legacy.calls) == 1
    assert results["w1"][0].content["research_record_status"] == {
        "status": "persisted", "record_id": "legacy-record-1"}
