"""单个模型阶段复用受控循环；不建立 Run、Thread 或保存状态。"""
import asyncio

from Agent.core.contracts import ContextOutput, RunStatus
from .loop import ControlledLoop
from ..model_provider import ProviderRuntimeModel, load_canonical_llm_config
from ..tool_catalog import StaticToolCatalog
from ..tools import ToolExecutor


def _dispatch_model(model, catalog, streaming: bool):
    """为辅助阶段选择运行模型（**按配置分流，不按方法有无**）。

    真机教训（2026-10-04）：原判别式是"有 ``step`` 且无 ``stream`` 才直接用
    模型"，而 ``ProviderRuntimeModel`` **两者都有** → 必然落进 else 分支被
    ``ProviderRuntimeModel(..., use_streaming=True)`` 二次包装。后果：

    - ``LLM_STREAMING=0`` 在辅助阶段不生效（该值被硬编码盖掉）；
    - ``stream()`` 是**直通无重试**的（其 docstring 明写"不经 step、不做工具
      历史构造"），于是辅助阶段（攻略构建/分日规划/主线选择）**完全失去重试**
      ——一次瞬时失败就整段重来。

    现在：只要模型自身就是完整 ``RuntimeModel``（有可调用的 ``step``）就直接
    用；否则按 ``LLM_STREAMING`` 构造 provider 包装，让 ``step``（含
    ``_complete_with_retries`` 重试链）成为 ``LLM_STREAMING=0`` 时的路径。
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
