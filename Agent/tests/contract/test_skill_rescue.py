# -*- coding: utf-8 -*-
"""T2-8 摘要触发对齐 + skill 救援契约。

① 触发判定对齐（不引入 SummarizationMiddleware 本体）：
- provider usage 精确口径：只读收据 **settled 相**的 ``prompt_tokens``
  （``ModelUsageReceipts.last_settled_prompt_tokens``）；reserved/unknown
  预扣值不参与判定（避免过早触发），exceeded 不携带 prompt 不更新；
- 估算漏报兜底：估算口径（history_tokens / footprint 压力线）不触发时，
  provider 实际输入超同一压力线（window*0.75）仍触发压缩；
- 四相取值覆盖：reserved / unknown / settled / exceeded。

② skill 救援（不重复实现）：压缩后技能可用性由既有 ``_skills`` 恢复注入
承担（全归档扫描，与保留段选择共享同一技能清单与 skill_tokens 预算），
同一技能正文只保留一份（资产区一份，投影历史零份）；
``RunContextPolicy.skill_tokens`` 初始维持 8000（预算先量化再定）。
"""

from __future__ import annotations

import asyncio
import json
from dataclasses import replace
from types import SimpleNamespace

from Agent.core.contracts import ContextOutput
from Agent.runtime.auxiliary_model import AuxiliaryUsage
from Agent.runtime.loop.model_history import (
    assistant_entry,
    interaction_entry,
    tool_exchange_entry,
)
from Agent.runtime.model import ModelRequest, ModelResponse, ToolCallRequest
from Agent.runtime.model_accounting import ModelBudget, ModelUsageReceipts
from Agent.runtime.run_context import RunContextManager, RunContextPolicy
from Agent.runtime.tools import ToolResult

ARCHIVE_READER = "read_execution_history"


class Model:
    """压缩网关替身：measure 输入=正文长度、window 10 万（估算压力恒不触发）。"""

    def __init__(self):
        self.calls = []

    def measure_input(self, request):
        text = request.context.ordered_text + json.dumps(
            request.model_history, ensure_ascii=False)
        return SimpleNamespace(input_tokens=len(text), window_tokens=100000,
                               output_tokens=1024)

    async def step(self, request):
        self.calls.append(request)
        return ModelResponse(content=json.dumps({"items": [
            {"kind": "fact", "text": "已压缩线索", "source_entries": [0]}]}),
            token_usage=123)


def _entries(*extra):
    entries = [interaction_entry(content="", prompt="返程安排？", answer="第6天返程")]
    entries.extend(extra)
    return entries


def _request(entries, **kwargs):
    return ModelRequest(thread_id="thread", run_id="run", actor_user_id="owner",
        user_input="继续", context=ContextOutput(thread_id="thread", sections=[],
            total_tokens=0),
        model_history=tuple(entries), raw_history_length=len(entries),
        context_checkpoint={}, allowed_tools=(ARCHIVE_READER,),
        remaining_model_steps=20, auxiliary_usage=AuxiliaryUsage(),
        budget=ModelBudget(200000, 1024, lambda r: None), **kwargs)


def _manager(model):
    return RunContextManager(model, policy=RunContextPolicy(
        history_tokens=1200, retain_tokens=600))


def _receipts(*records):
    receipts = ModelUsageReceipts()
    for value in records:
        receipts.record(value)
    return receipts


class TestReceiptPhases:
    """四相取值：只有 settled 相更新 provider 精确口径。"""

    def test_reserved_and_unknown_do_not_set_prompt(self):
        assert _receipts({"phase": "reserved", "call_id": "a",
                          "reserved_tokens": 999999}).last_settled_prompt_tokens is None
        assert _receipts({"phase": "unknown", "call_id": "a",
                          "reserved_tokens": 999999}).last_settled_prompt_tokens is None

    def test_settled_records_and_replaces_prompt(self):
        receipts = _receipts({"phase": "settled", "call_id": "a",
                              "actual_tokens": 130, "prompt_tokens": 100,
                              "completion_tokens": 30})
        assert receipts.last_settled_prompt_tokens == 100
        receipts.record({"phase": "settled", "call_id": "b",
                         "actual_tokens": 260, "prompt_tokens": 200,
                         "completion_tokens": 60})
        assert receipts.last_settled_prompt_tokens == 200

    def test_exceeded_does_not_touch_prompt(self):
        receipts = _receipts({"phase": "settled", "call_id": "a",
                              "actual_tokens": 130, "prompt_tokens": 100,
                              "completion_tokens": 30},
                             {"phase": "exceeded", "call_id": "b",
                              "actual_tokens": 500, "reserved_tokens": 400})
        assert receipts.last_settled_prompt_tokens == 100

    def test_auxiliary_prefixed_phase_is_ignored(self):
        receipts = _receipts({"phase": "run_compaction:settled", "call_id": "a",
                              "actual_tokens": 90000, "prompt_tokens": 89000,
                              "completion_tokens": 1000})
        assert receipts.last_settled_prompt_tokens is None


class TestUsageTriggerAlignment:
    """估算口径不触发时，provider settled 实际输入超压力线仍触发。"""

    def test_settled_actual_input_over_line_triggers(self):
        entries = _entries(assistant_entry("旧公开内容" * 80),
                           assistant_entry("旧公开内容" * 80))
        request = _request(entries, usage_receipts=_receipts(
            {"phase": "settled", "call_id": "a", "actual_tokens": 90000,
             "prompt_tokens": 89000, "completion_tokens": 1000}))
        model = Model()
        view = asyncio.run(_manager(model).prepare(request))
        assert len(model.calls) == 1  # 估算口径不触发、实际口径触发
        assert request.context_checkpoint["run_summary"]["through_entry"] > 0
        assert view is not None

    def test_reserved_or_unknown_or_small_settled_never_trigger(self):
        entries = _entries(assistant_entry("旧公开内容" * 80),
                           assistant_entry("旧公开内容" * 80))
        for receipts in (_receipts({"phase": "reserved", "call_id": "a",
                                    "reserved_tokens": 999999}),
                         _receipts({"phase": "unknown", "call_id": "a",
                                    "reserved_tokens": 999999}),
                         _receipts({"phase": "settled", "call_id": "a",
                                    "actual_tokens": 5000, "prompt_tokens": 4000,
                                    "completion_tokens": 1000}),
                         None):
            request = _request(entries, usage_receipts=receipts)
            model = Model()
            asyncio.run(_manager(model).prepare(request))
            assert not model.calls, type(receipts).__name__
            assert "run_summary" not in request.context_checkpoint


class TestSkillRescue:
    """压缩后技能由既有 _skills 恢复注入承担：一份正文、全归档扫描。"""

    @staticmethod
    def _skill_entry(index, name, body):
        return tool_exchange_entry(
            content="", calls=[ToolCallRequest(str(index), "load_skill",
                                               {"name": name})],
            results=[ToolResult(str(index), "load_skill", True,
                                {"body": body, "tools": ["weather"]})])

    def test_compacted_prefix_skill_is_rescued_as_single_copy(self):
        body = "行程规划技能正文" * 30
        entries = _entries(self._skill_entry(1, "planning", body),
                           *[assistant_entry(f"背景{i}：" + "旧公开内容" * 80)
                             for i in range(5)])
        request = _request(entries)
        model = Model()
        view = asyncio.run(_manager(model).prepare(request))
        summary = request.context_checkpoint.get("run_summary") or {}
        assert summary.get("through_entry", 0) >= 2  # 技能轮在被压缩前缀内
        # 救援：资产区一份
        assert body in view.context.ordered_text
        # 单一副本：投影历史零份（尾段不含技能轮）
        assert body not in str(view.model_history)
        assert "weather" in view.discovered_tool_names

    def test_same_skill_loaded_twice_keeps_latest_body_only(self):
        old_body, new_body = "旧技能正文" * 40, "新技能正文" * 40
        entries = _entries(self._skill_entry(1, "planning", old_body),
                           self._skill_entry(2, "planning", new_body),
                           assistant_entry("背景：" + "旧公开内容" * 80))
        projection = _manager(Model()).project(_request(entries))
        assert new_body in projection.context.ordered_text
        assert old_body not in projection.context.ordered_text

    def test_skill_budget_default_stays_8000(self):
        assert RunContextPolicy().skill_tokens == 8000


class TestAbandonedReservationAccounting:
    """组二审核 P2-9：超窗重试场景下，被放弃尝试的预留随模型节点 Command
    计入 total_tokens（不双计成功账目自身的预留）。"""

    def test_overflow_retry_counts_abandoned_reservation(self):
        import asyncio
        from types import SimpleNamespace

        from langgraph.checkpoint.memory import InMemorySaver

        from Agent.core.contracts import InMemoryRuntimeEventStore, for_testing
        from Agent.runtime import ModelResponse, RuntimeEventProjector, ToolExecutor
        from Agent.runtime.loop.agent_kernel import KernelContext, build_agent_loop_graph
        from Agent.runtime.loop.agent_state import initial_agent_state
        from Agent.runtime.loop.graph_loop import LoopRuntimeContext
        from Agent.runtime.model_accounting import AttemptAccounting
        from Agent.runtime.model_provider import (
            ModelProviderFailureError,
            ModelProviderFailureKind,
        )
        from _runtime_fakes import FakeModel, make_tool, tool_call

        calls = {"n": 0}

        class ReservingModel(FakeModel):
            """模拟 provider 记账行为：每步 reserve；首次步超窗失败（预留
            被放弃），重试步 settle 成功。"""

            def measure_input(self, request):
                return SimpleNamespace(input_tokens=100, window_tokens=8000,
                                       output_tokens=16)

            async def prepare_context(self, request, *, force=False):
                return None  # force 压缩替身：无消耗

            async def step(self, request):
                calls["n"] += 1
                accounting = AttemptAccounting(request.budget, 100)
                accounting.reserve()
                if calls["n"] == 1:
                    raise ModelProviderFailureError(
                        ModelProviderFailureKind.CONTEXT_OVERFLOW,
                        provider_error_code="context_length_exceeded")
                accounting.settle(SimpleNamespace(prompt_tokens=100,
                    completion_tokens=3, total_tokens=103))
                return ModelResponse(content="完成", done=True, token_usage=3)

        async def probe(**kwargs):
            return {"answer": "x"}

        model = ReservingModel([
            ModelResponse(content="", tool_calls=[
                tool_call("c1", "probe")], token_usage=3),
            ModelResponse(content="完成", done=True, token_usage=3),
        ])
        projector = RuntimeEventProjector(InMemoryRuntimeEventStore())
        rt = LoopRuntimeContext(
            model=model, executor=ToolExecutor(
                [make_tool("probe", probe)], default_timeout_seconds=10),
            projector=projector, limits=for_testing(),
            is_cancelled=lambda: False)
        ctx = KernelContext(rt=rt, run_id="r-acc", thread_id="t-acc")
        graph, adapter = build_agent_loop_graph(checkpointer=InMemorySaver())
        adapter.kernel = ctx
        final = asyncio.run(graph.ainvoke(
            initial_agent_state(user_input="查", deadline_seconds=600),
            {"configurable": {"thread_id": "ckpt:r-acc"}},
            context=ctx, durability="sync"))
        # 首步 reserve(input 100 + max_output 8192)=8292 被放弃（无终态
        # 回执）→ 随 Command 计入；重试步 reserve + settle 103（终态回执 →
        # 移出放弃格，不双计），响应 token_usage=3 经 heritage_token_usage
        # 入总量。total = 3 + 8292 ——被放弃预留恰好补差一次、不双计。
        assert final["total_tokens"] == 3 + 100 + 8192


class TestReceiptRehydrationShape:
    """组二审核 P2-14：事件载荷形态可直接喂回收据（resume 后首个模型步
    的再水化路径）。"""

    def test_model_usage_event_payload_round_trips(self):
        payload = {"phase": "settled", "call_id": "abc",
                   "actual_tokens": 90000, "prompt_tokens": 89000,
                   "completion_tokens": 1000, "model_step": 3}
        receipts = ModelUsageReceipts()
        receipts.record(payload)
        assert receipts.last_settled_prompt_tokens == 89000
        # 辅助回执（purpose 前缀相位）不入主口径
        receipts.record({"phase": "run_compaction:settled", "call_id": "aux",
                         "actual_tokens": 50000, "prompt_tokens": 49000,
                         "completion_tokens": 1000})
        assert receipts.last_settled_prompt_tokens == 89000
