"""单个模型阶段复用受控循环；不建立 Run、Thread 或保存状态。"""
import asyncio

from Agent.core.contracts import ContextOutput, RunStatus
from Agent.runtime.loop import ControlledLoop
from Agent.runtime.model_provider import ProviderRuntimeModel
from Agent.runtime.tool_catalog import StaticToolCatalog
from Agent.runtime.tools import ToolExecutor


class _SilentProjection:
    def emit(self, **kwargs):
        pass  # 内部结构化 JSON 不作为聊天输出或思维链展示。


async def complete_model_stage(*, model, limits, system, prompt, stage,
                               run_id, thread_id, actor_user_id, is_cancelled,
                               tools=(), projector=None):
    if stage in {"day_planning", "guide_build"}:
        planning_rounds = limits.max_planning_tool_rounds
        limits = limits.model_copy(update={
            "max_tool_rounds": max(limits.max_tool_rounds, planning_rounds),
            "max_model_steps": max(limits.max_model_steps, planning_rounds + 2),
        })
    catalog = StaticToolCatalog([tool.descriptor for tool in tools])
    executor = ToolExecutor(tools, limits.tool_timeout_seconds)
    # 配置入口也允许完整 RuntimeModel（如受控 E2E 替身）；不强迫它伪装
    # 成 OpenAI provider。真实 provider/流式模型仍使用同一目录适配器。
    runtime_model = (model if callable(getattr(model, "step", None))
                     and not callable(getattr(model, "stream", None)) else
                     ProviderRuntimeModel(model, tool_catalog=catalog, use_streaming=True))
    context = ContextOutput(thread_id=thread_id, sections=[{
        "source": "system_instruction", "text": system,
        "provenance": {"stage": stage}}], total_tokens=0)
    loop = ControlledLoop(
        model=runtime_model, executor=executor, projector=projector or _SilentProjection(),
        limits=limits, is_cancelled=is_cancelled, actor_user_id=actor_user_id,
    )
    result = await loop.run(run_id=run_id, thread_id=thread_id,
                            user_input=prompt, context=context,
                            allowed_tools=tuple(executor.names()))
    if result.status == RunStatus.CANCELLED:
        raise asyncio.CancelledError()
    if result.error is not None:
        raise result.error
    if result.status != RunStatus.COMPLETED:
        raise RuntimeError("模型阶段未完成")
    return result.content
