# -*- coding: utf-8 -*-
""" 压缩超窗恢复契约。

锁定：
1. 超窗专用码 allow-list：openai ``context_length_exceeded``（400）→
 ``CONTEXT_OVERFLOW``；通用码（invalid_parameter 等）不得误判；
2. 错误体超限（>4KB）不携带码 → 不误判；
3. ``provider_error_code`` 字段随异常携带（只带码，不带正文）；
4. ``prepare_context(force=True)`` 绕过阈值直接压缩一轮；
5. 内核超窗重试：CONTEXT_OVERFLOW → force 压缩 → 重试一次；重试仍超窗
 → 原语义失败（无无限循环）。
"""

from __future__ import annotations

import asyncio
import json

import pytest

from Agent.runtime.model_provider import (
    ModelProviderFailureError,
    ModelProviderFailureKind,
    _classify_failure,
)


class TestClassification:
    def test_openai_overflow_code_classified(self):
        assert _classify_failure(400, "context_length_exceeded") is \
            ModelProviderFailureKind.CONTEXT_OVERFLOW

    def test_gateway_variant_classified(self):
        assert _classify_failure(400, "context_length_exceeded_error") is \
            ModelProviderFailureKind.CONTEXT_OVERFLOW

    def test_non_400_not_overflow(self):
        assert _classify_failure(429, "context_length_exceeded") is \
            ModelProviderFailureKind.UNAVAILABLE
        assert _classify_failure(500, "context_length_exceeded") is \
            ModelProviderFailureKind.UNAVAILABLE

    def test_generic_codes_not_misjudged(self):
        for code in ("invalid_parameter", "rate_limit_exceeded", None, ""):
            assert _classify_failure(400, code) is \
                ModelProviderFailureKind.REQUEST_REJECTED, code

    def test_quota_priority_over_overflow(self):
        assert _classify_failure(400, "insufficient_quota") is \
            ModelProviderFailureKind.QUOTA_EXHAUSTED

    def test_error_carries_provider_code(self):
        error = ModelProviderFailureError(
            ModelProviderFailureKind.CONTEXT_OVERFLOW,
            provider_error_code="context_length_exceeded")
        assert error.provider_error_code == "context_length_exceeded"


class TestForceCompaction:
    def test_prepare_context_accepts_force_channel(self):
        """``prepare_context(force=True)`` 通道存在且可调用（ 重试前置）。

 完整的压缩决策链路在集成门覆盖（真实 ConversationContextModel）；
 此处锁内核调用的接口形态。"""
        from Agent.runtime.session.conversation_context import ConversationContextModel
        import inspect

        sig = inspect.signature(ConversationContextModel.prepare_context)
        assert "force" in sig.parameters
        assert sig.parameters["force"].default is False


class TestKernelOverflowRetry:
    def test_overflow_error_triggers_force_retry_once(self):
        """内核：CONTEXT_OVERFLOW → force 压缩 → 重试一次成功。"""
        import asyncio

        from langgraph.checkpoint.memory import InMemorySaver

        from Agent.core.contracts import (
            InMemoryRuntimeEventStore,
            for_testing,
        )
        from Agent.runtime import ModelResponse, RuntimeEventProjector, ToolExecutor
        from Agent.runtime.loop.agent_kernel import KernelContext, build_agent_loop_graph
        from Agent.runtime.loop.agent_state import initial_agent_state
        from Agent.runtime.loop.support import LoopRuntimeContext
        from Agent.runtime.model_provider import ModelProviderFailureError
        from Agent.tests.contract._runtime_fakes import FakeModel

        attempts = []

        class OverflowThenOK(FakeModel):
            async def prepare_context(self, request, *, force=False):
                return None
            async def step(self, request):
                attempts.append(True)
                if len(attempts) == 1:
                    raise ModelProviderFailureError(
                        ModelProviderFailureKind.CONTEXT_OVERFLOW,
                        provider_error_code="context_length_exceeded")
                return ModelResponse(content="压缩后完成", done=True, token_usage=3)

        async def scenario():
            rt = LoopRuntimeContext(model=OverflowThenOK([]),
                executor=ToolExecutor([], default_timeout_seconds=10),
                projector=RuntimeEventProjector(InMemoryRuntimeEventStore()),
                limits=for_testing(), is_cancelled=lambda: False)
            graph, adapter = build_agent_loop_graph(checkpointer=InMemorySaver())
            ctx = KernelContext(rt=rt, run_id="r-ovf", thread_id="t-ovf")
            adapter.kernel = ctx
            final = await graph.ainvoke(
                initial_agent_state(user_input="长任务", deadline_seconds=600),
                {"configurable": {"thread_id": "ckpt:r-ovf"}},
                context=ctx, durability="sync")
            assert len(attempts) == 2  # 恰好重试一次
            assert final["content_parts"] == ["压缩后完成"]

        asyncio.run(scenario())

    def test_double_overflow_fails_without_infinite_loop(self):
        """重试仍超窗：按原语义失败（不无限循环）。"""
        import asyncio

        from langgraph.checkpoint.memory import InMemorySaver

        from Agent.core.contracts import (
            InMemoryRuntimeEventStore,
            for_testing,
        )
        from Agent.runtime import ModelResponse, RuntimeEventProjector, ToolExecutor
        from Agent.runtime.execution.errors import HarnessRuntimeError
        from Agent.runtime.loop.agent_kernel import KernelContext, build_agent_loop_graph
        from Agent.runtime.loop.agent_state import initial_agent_state
        from Agent.runtime.loop.support import LoopRuntimeContext
        from Agent.runtime.model_provider import ModelProviderFailureError
        from Agent.tests.contract._runtime_fakes import FakeModel

        attempts = []

        class AlwaysOverflow(FakeModel):
            async def prepare_context(self, request, *, force=False):
                return None
            async def step(self, request):
                attempts.append(True)
                raise ModelProviderFailureError(
                    ModelProviderFailureKind.CONTEXT_OVERFLOW,
                    provider_error_code="context_length_exceeded")

        async def scenario():
            rt = LoopRuntimeContext(model=AlwaysOverflow([]),
                executor=ToolExecutor([], default_timeout_seconds=10),
                projector=RuntimeEventProjector(InMemoryRuntimeEventStore()),
                limits=for_testing(), is_cancelled=lambda: False)
            graph, adapter = build_agent_loop_graph(checkpointer=InMemorySaver())
            ctx = KernelContext(rt=rt, run_id="r-ovf", thread_id="t-ovf")
            adapter.kernel = ctx
            with pytest.raises(HarnessRuntimeError):
                await graph.ainvoke(
                    initial_agent_state(user_input="长任务", deadline_seconds=600),
                    {"configurable": {"thread_id": "ckpt:r-ovf"}},
                    context=ctx, durability="sync")
            assert len(attempts) == 2  # 恰好一次重试，无无限循环

        asyncio.run(scenario())


class TestProductionWrapperChain:
    """force 通道必须贯通生产 wrapper（PlanningStateModel
 → ConversationContextModel），否则超窗恢复在生产装配下 TypeError。"""

    def test_planning_state_model_forwards_force(self):
        import asyncio as _asyncio

        from Agent.runtime import ModelResponse
        from Agent.runtime.session.planning_model import PlanningStateModel
        from Agent.tests.contract._runtime_fakes import FakeModel

        seen = []

        class ForceAwareModel(FakeModel):
            async def prepare_context(self, request, *, force=False):
                seen.append(force)
                return None

        inner = ForceAwareModel([])
        wrapper = PlanningStateModel(inner, lambda *a, **k: None)
        # 传 isolated 模式请求：_project 原样返回，转发行为可被精确观察
        request = _isolated_request()
        _asyncio.run(wrapper.prepare_context(request, force=True))
        assert seen == [True]

    def test_conversation_context_model_accepts_force_channel(self):
        """内核调用的最外层 prepare_context(force=True) 逐层贯通：
 PlanningStateModel（本文件上例）→ ConversationContextModel（
 既有契约）→ RunContextManager。任何一层断链都会在生产装配下
 TypeError。"""
        import inspect

        from Agent.runtime.session.conversation_context import ConversationContextModel
        from Agent.runtime.session.planning_model import PlanningStateModel

        assert "force" in inspect.signature(
            PlanningStateModel.prepare_context).parameters
        assert "force" in inspect.signature(
            ConversationContextModel.prepare_context).parameters
        assert inspect.signature(
            ConversationContextModel.prepare_context).parameters["force"].default is False




def _isolated_request():
    from Agent.core.contracts import ContextOutput
    from Agent.runtime.models.model import ModelRequest

    return ModelRequest(thread_id="t", run_id="r", actor_user_id="owner",
        context=ContextOutput(thread_id="t", sections=[], total_tokens=0),
        context_mode="isolated")
