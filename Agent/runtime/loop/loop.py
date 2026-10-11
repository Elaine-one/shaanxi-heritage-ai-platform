# -*- coding: utf-8 -*-
"""受控执行循环门面（正式规格 §5 执行循环语义）。

循环骨架自 B07-C23 起由 LangGraph ``StateGraph`` 承载（见 ``graph_loop``）；
本模块保留对外门面：``ControlledLoop.run()`` 签名与 ``LoopResult`` 语义
不变，Harness（内存/持久化）消费面零改动。

循环形态：recover/load → assemble context → model step → 零个或多个
typed tool call → tool_call_id 关联结果 → 下一次 model step / terminal。

不变量（全部由测试固化）：

- 取消检查点（模型步前后、工具调度前后、完成态投影前）、四类限制
  （max_model_steps/max_tool_rounds/wall_clock_deadline/model_token_budget）、
  事件投影、tool_call_id 严格关联、capability 过滤在 ``graph_loop`` 节点内
  逐条对应（B03 受控循环体搬家，语义不变）；
- interaction 挂起为 LangGraph ``interrupt``：执行现场落 durable
  checkpoint；resume 经 ``Command(resume=answer)`` 从挂起点恢复同一轮执行
  ——挂起前已完成的模型步/工具轮不重放，计数与墙钟**跨恢复连续**；
- checkpoint 现场缺失/不可读时 resume **fail-closed**
  （``CHECKPOINT_FAILURE``），绝不静默回退为「重新驱动一轮」。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable, Mapping

from langgraph.checkpoint.base import BaseCheckpointSaver
from langgraph.checkpoint.memory import InMemorySaver

from Agent.core.contracts import ErrorCode, EventType, RunStatus, utc_now

from ..checkpoint import checkpoint_thread_id
from ..errors import HarnessRuntimeError
from ..events import RuntimeEventProjector
from .graph_loop import (
    LoopRuntimeContext,
    build_loop_graph,
    initial_state,
    interaction_from_value,
    resume_command,
)
from ..model import RuntimeModel
from ..tools import ToolExecutor
from ..types import InteractionRequest

__all__ = ["LoopResult", "ControlledLoop"]


@dataclass(frozen=True)
class LoopResult:
    """一次循环的最终结果（由 harness 据此更新 RunRecord/释放 guard）。"""

    status: RunStatus  # COMPLETED / WAITING_FOR_USER / FAILED / CANCELLED
    content: str = ""
    interaction: InteractionRequest | None = None
    error: HarnessRuntimeError | None = None
    model_steps: int = 0
    tool_rounds: int = 0
    total_tokens: int = 0


class ControlledLoop:
    """受控执行循环门面（LangGraph 图承载；不依赖任何真实模型/工具）。

    ``checkpointer``：执行现场持久化后端。**必须由调用方显式注入并在同一
    Run 的多次 ``run()``（首次 + 各次 resume）间共享**——否则挂起现场不可
    恢复。未注入时退化为进程内 ``InMemorySaver``（单 Run 单次执行的直接
    调用兼容路径；跨 resume 场景不得依赖它）。
    """

    def __init__(
        self,
        *,
        model: RuntimeModel,
        executor: ToolExecutor,
        projector: RuntimeEventProjector,
        limits: Any,
        is_cancelled: Callable[[], bool],
        actor_user_id: str | None = None,
        checkpointer: BaseCheckpointSaver | None = None,
        execution_context: Any | None = None,
        expose_thinking: bool = False,
    ) -> None:
        # B07-D22：思考通道投影开关（装配期从 AGENT_STREAM_THINKING 解析）。
        self._expose_thinking = expose_thinking
        self._execution_context = execution_context
        self._model = model
        self._executor = executor
        self._projector = projector
        self._limits = limits
        self._is_cancelled = is_cancelled
        self._actor_user_id = actor_user_id
        self._checkpointer: BaseCheckpointSaver = (
            checkpointer if checkpointer is not None else InMemorySaver()
        )
        self._graph = build_loop_graph(checkpointer=self._checkpointer)

    def _runtime(
        self,
        *,
        context: Any | None,
        allowed_tools: tuple[str, ...] | None,
    ) -> LoopRuntimeContext:
        return LoopRuntimeContext(
            model=self._model,
            executor=self._executor,
            projector=self._projector,
            limits=self._limits,
            is_cancelled=self._is_cancelled,
            actor_user_id=self._actor_user_id,
            context=context,
            execution_context=self._execution_context,
            allowed_tools=allowed_tools,
            expose_thinking=self._expose_thinking,
        )

    def _config(
        self,
        *,
        run_id: str,
        thread_id: str,
        runtime: LoopRuntimeContext,
    ) -> dict[str, Any]:
        return {
            "configurable": {
                # LangGraph 保留键：checkpoint 线程（执行现场唯一键）。
                "thread_id": checkpoint_thread_id(run_id),
                # 运行时依赖：不落 checkpoint（不可序列化对象进状态会炸）。
                "heritage_runtime": runtime,
                "heritage_run_id": run_id,
                "heritage_thread_id": thread_id,
            }
        }

    async def _safe_state(self, config: Mapping[str, Any]) -> dict[str, Any]:
        """读取最近的已落盘状态（异常路径的现场快照；失败返回空）。"""
        try:
            snapshot = await self._graph.aget_state(config)
        except Exception:  # noqa: BLE001 — 快照仅用于异常结果归因
            return {}
        values = getattr(snapshot, "values", None)
        return dict(values or {})

    async def _require_pending(
        self, config: Mapping[str, Any], run_id: str
    ) -> None:
        """resume 前置：执行现场必须存在且处于挂起态（fail-closed）。"""
        try:
            snapshot = await self._graph.aget_state(config)
        except Exception as exc:  # noqa: BLE001
            raise HarnessRuntimeError.from_error(
                code=ErrorCode.CHECKPOINT_FAILURE,
                message="执行现场不可读（checkpoint 存储失败）",
                run_id=run_id,
            ) from exc
        tasks = getattr(snapshot, "tasks", None) or ()
        has_interrupt = any(getattr(t, "interrupts", None) for t in tasks)
        if snapshot is None or not (getattr(snapshot, "next", None) or has_interrupt):
            raise HarnessRuntimeError.from_error(
                code=ErrorCode.CHECKPOINT_FAILURE,
                message="执行现场缺失或已终结，无法从挂起点恢复",
                run_id=run_id,
            )

    async def run(
        self,
        *,
        run_id: str,
        thread_id: str,
        user_input: str,
        recovery: object | None = None,
        context: object | None = None,
        allowed_tools: tuple[str, ...] | None = None,
        resume_answer: str | None = None,
    ) -> LoopResult:
        """执行有界循环，返回 terminal 结果。

        Args:
            recovery: 保留参数（B02 ``RecoveryState`` 边界；循环不使用）。
            context: ContextAssembler 输出（B07-C4 起由 Harness 经
                ``context_binding`` 组装传入）。
            allowed_tools: 本次运行允许模型调用的工具名集合（``None``=
                未接线不过滤）。
            resume_answer: 非 ``None`` 时从该 Run 的挂起 checkpoint 恢复
                （``Command(resume=answer)``），answer 作为下一模型步的
                user_input；``None``=全新执行。
        """
        runtime = self._runtime(context=context, allowed_tools=allowed_tools)
        config = self._config(run_id=run_id, thread_id=thread_id, runtime=runtime)
        if resume_answer is None:
            graph_input: Any = initial_state(
                user_input=user_input,
                deadline_seconds=self._limits.wall_clock_deadline_seconds,
                max_tool_rounds=self._limits.max_tool_rounds,
                max_model_steps=self._limits.max_model_steps,
            )
        else:
            await self._require_pending(config, run_id)
            graph_input = resume_command(resume_answer)

        try:
            final = await self._graph.ainvoke(graph_input, config)
        except HarnessRuntimeError as exc:
            # 取消/限制耗尽：归一化 terminal error，并发出 error 事件。
            self._projector.emit(
                run_id=run_id, thread_id=thread_id, type=EventType.ERROR,
                payload={"code": exc.code.value, "message": exc.error.message},
            )
            state = await self._safe_state(config)
            status = (
                RunStatus.CANCELLED
                if exc.code is ErrorCode.RUN_CANCELLED
                else RunStatus.FAILED
            )
            return LoopResult(
                status=status,
                content="".join(state.get("content_parts") or []),
                error=exc,
                model_steps=int(state.get("model_steps", 0)),
                tool_rounds=int(state.get("tool_rounds", 0)),
                total_tokens=int(state.get("total_tokens", 0)),
            )

        content = "".join(final.get("content_parts") or [])
        counters = {
            "model_steps": int(final.get("model_steps", 0)),
            "tool_rounds": int(final.get("tool_rounds", 0)),
            "total_tokens": int(final.get("total_tokens", 0)),
        }
        interrupts = final.get("__interrupt__")
        if interrupts:
            # 交互挂起：现场已随 checkpoint 固化；门面还原 InteractionRequest。
            interaction = interaction_from_value(interrupts[0].value)
            return LoopResult(
                status=RunStatus.WAITING_FOR_USER,
                content=content,
                interaction=interaction,
                **counters,
            )
        return LoopResult(status=RunStatus.COMPLETED, content=content, **counters)
