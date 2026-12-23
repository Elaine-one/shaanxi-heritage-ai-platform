"""单个模型阶段复用受控循环；不建立 Run、Thread 或保存状态。"""
import asyncio

from Agent.core.contracts import ContextOutput, RunStatus
from .loop import ControlledLoop
from ..model_provider import ProviderRuntimeModel, load_canonical_llm_config
from Agent.runtime.tooling.tool_catalog import StaticToolCatalog
from Agent.runtime.tooling.tools import ToolExecutor


def _dispatch_model(model, catalog, streaming: bool):
    """为辅助阶段选择运行模型（按配置分流，不按方法有无）。

    若模型已是完整 ``RuntimeModel``（有可调用的 ``step``）就直接使用；
    否则按 ``LLM_STREAMING`` 构造 ``ProviderRuntimeModel`` 包装。不能按
    "有 ``stream`` 方法"判断：``ProviderRuntimeModel`` 两者都有，会被重复
    包装，导致 ``LLM_STREAMING=0`` 失效，且走无重试的 ``stream()`` 路径。
    """
    if callable(getattr(model, "step", None)):
        return model
    return ProviderRuntimeModel(model, tool_catalog=catalog, use_streaming=streaming)


def _streaming_enabled() -> bool:
    """辅助阶段是否走流式（``LLM_STREAMING``，缺省 True）。

    与主 Run 路径共用同一份 ``LLM_*`` 配置，不另立开关。配置缺失或非法时
    按缺省 True 处理——辅助阶段不应因配置问题而中断。
    """
    try:
        config = load_canonical_llm_config()
    except Exception:
        return True
    return True if config is None else config.streaming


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
    runtime_model = _dispatch_model(model, catalog, _streaming_enabled())
    context = ContextOutput(thread_id=thread_id, sections=[{
        "source": "system_instruction", "text": system,
        "provenance": {"stage": stage}}], total_tokens=0)
    loop = ControlledLoop(
        model=runtime_model, executor=executor, projector=projector or _SilentProjection(),
        limits=limits, is_cancelled=is_cancelled, actor_user_id=actor_user_id,
        # Auxiliary stages cannot declare their parent Run complete.
        defer_terminal=True,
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
