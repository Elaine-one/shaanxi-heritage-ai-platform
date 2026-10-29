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
from datetime import datetime
from typing import Any, Callable, Mapping
from uuid import uuid4

from langgraph.checkpoint.base import BaseCheckpointSaver
from langgraph.checkpoint.memory import InMemorySaver
try:
    from langgraph.errors import NodeCancelledError
except ImportError:  # langgraph < 1.2：无该包装类型；兜底为永不抛出的空子类，
    # 使合并 except 元组合法（空元组会 TypeError）且永不命中
    class NodeCancelledError(Exception):
        pass

from Agent.core.contracts import ErrorCode, EventType, RunStatus, utc_now

from ..checkpoint import checkpoint_thread_id, execution_scope
from ..errors import HarnessRuntimeError
from ..events import RuntimeEventProjector, project_done_once
from .graph_loop import (
    LoopRuntimeContext,
    build_loop_graph,
    initial_state,
    interaction_from_value,
    resume_command,
)
from ..model import RuntimeModel
from ..auxiliary_model import AuxiliaryUsage
from ..stage_journal import STAGE_VERSION, RECORDED_STAGES, STAGE_RECOVERY_REASONS
from ..execution_archive import ARCHIVE_REASONS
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
    terminal_payload: dict | None = None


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
        task_policy=None,
        tool_journal=None,
        defer_terminal: bool = False,
        execution_archive=None,
    ) -> None:
        # B07-D22：思考通道投影开关（装配期从 AGENT_STREAM_THINKING 解析）。
        self._expose_thinking = expose_thinking
        self._task_policy = task_policy
        self._tool_journal = tool_journal
        if execution_archive is not None and getattr(tool_journal, "stage_receipts", None) is None:
            raise ValueError("An execution archive requires explicit stage receipts")
        self._execution_archive = execution_archive
        self._execution_context = execution_context
        self._defer_terminal = defer_terminal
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
            task_policy=self._task_policy,
            # C71 §7：每次执行（含 resume）新建账本；已并入 checkpoint 的
            # 计数不会重复收账（账本只在同一执行实例的工具轮内累计）。
            auxiliary=AuxiliaryUsage(),
            pending_model_usage=AuxiliaryUsage(),
            tool_journal=self._tool_journal,
            execution_archive=self._execution_archive,
            execution_attempt=uuid4().hex,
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
        self, config: Mapping[str, Any], run_id: str, *, expected_scope=None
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
        saved_scope = (getattr(snapshot, "values", None) or {}).get("execution_scope")
        if (snapshot is None or not has_interrupt or
                (saved_scope is not None and saved_scope != expected_scope)):
            raise HarnessRuntimeError.from_error(
                code=ErrorCode.CHECKPOINT_FAILURE,
                message="执行现场缺失或已终结，无法从挂起点恢复",
                run_id=run_id,
            )
        self._require_archive(snapshot, config)

    def _require_archive(self, snapshot, config):
        from ..execution_archive import ARCHIVE_VERSION, archive_error
        marker = (snapshot.values or {}).get("execution_archive_version")
        if marker is None:
            return  # Old checkpoints are not implicitly imported.
        if type(marker) is not int or marker != ARCHIVE_VERSION:
            raise archive_error("archive_invalid")
        if self._execution_archive is None:
            raise archive_error("archive_unavailable")
        conf = config["configurable"]
        page = self._execution_archive.page(run_id=conf["heritage_run_id"], thread_id=conf["heritage_thread_id"],
            actor_user_id=self._actor_user_id, start_index=0, limit=1)
        if page.head.count < len(snapshot.values.get("model_history", [])):
            raise archive_error("archive_missing")

    async def run(
        self, *, run_id: str, thread_id: str, user_input: str,
        recovery: object | None = None, context: object | None = None,
        allowed_tools: tuple[str, ...] | None = None, resume_answer: str | None = None,
        restore_tool_round: bool = False,
        restore_execution: bool = False,
        execution_site=None,
    ) -> LoopResult:
        """Execute or resume one Run; tool-only recovery requires an owned journal site."""
        arguments = dict(run_id=run_id, thread_id=thread_id, user_input=user_input,
            recovery=recovery, context=context, allowed_tools=allowed_tools,
            resume_answer=resume_answer, restore_tool_round=restore_tool_round, restore_execution=restore_execution)
        if execution_site is not None:
            if self._tool_journal is None:
                raise HarnessRuntimeError.from_error(code=ErrorCode.CHECKPOINT_FAILURE, message="缺少执行回执站点")
            self._tool_journal.require_site(execution_site, run_id)
            return await self._invoke(**arguments)
        if self._tool_journal is not None:
            async with self._tool_journal.execution_guard(run_id):
                return await self._invoke(**arguments)
        if restore_tool_round or restore_execution:
            raise HarnessRuntimeError.from_error(code=ErrorCode.CHECKPOINT_FAILURE,
                message="工具轮恢复要求显式执行回执站点")
        return await self._invoke(**arguments)

    async def inspect_recovery_site(self, *, run_id, thread_id, execution_site, require_tools=True, recover_execution=False):
        """Read only, under a held site lease; no lifecycle mutation or model call."""
        self._tool_journal.require_site(execution_site, run_id)
        config = self._config(run_id=run_id, thread_id=thread_id,
                              runtime=self._runtime(context=None, allowed_tools=()))
        try:
            snapshot = await self._graph.aget_state(config)
        except Exception:
            raise HarnessRuntimeError.from_error(code=ErrorCode.CHECKPOINT_FAILURE,
                message="执行现场不可读，不能恢复工具轮") from None
        scope = execution_scope(run_id=run_id, thread_id=thread_id,
                                actor_user_id=self._actor_user_id,
                                journal=self._tool_journal.namespace)
        if not snapshot or snapshot.values.get("execution_scope") != scope:
            raise HarnessRuntimeError.from_error(code=ErrorCode.CHECKPOINT_FAILURE,
                message="执行现场归属不匹配，不能接管")
        if require_tools:
            self._require_archive(snapshot, config)
            self._validate_tool_site(snapshot, scope, allow_stages=recover_execution and
                                     getattr(self._tool_journal, "stage_receipts", None) is not None)
        return dict(snapshot.values)

    @staticmethod
    def _validate_tool_site(snapshot, scope, *, allow_stages=False):
        allowed = {"tool_step"}
        version = snapshot.values.get("stage_journal_version") if snapshot else None
        if version is not None and (type(version) is not int or version != STAGE_VERSION):
            raise HarnessRuntimeError.from_error(code=ErrorCode.CHECKPOINT_FAILURE,
                message="执行阶段协议版本不受支持，未重新调用", details={"reason": "unsupported_recovery_stage"})
        if allow_stages and version == STAGE_VERSION:
            allowed |= RECORDED_STAGES
        if (not snapshot or len(snapshot.next) != 1 or snapshot.next[0] not in allowed
                or snapshot.values.get("execution_scope") != scope
                or any(getattr(t, "interrupts", None) for t in snapshot.tasks)):
            raise HarnessRuntimeError.from_error(code=ErrorCode.CHECKPOINT_FAILURE,
                message="执行站点不是可恢复的同归属工具轮", details={"reason": "unsupported_recovery_stage"})
        try:
            expired = datetime.fromisoformat(snapshot.values["deadline"]) <= utc_now()
        except (KeyError, TypeError, ValueError):
            raise HarnessRuntimeError.from_error(code=ErrorCode.CHECKPOINT_FAILURE,
                message="原执行时限不合法，不能恢复工具轮") from None
        if expired:
            raise HarnessRuntimeError.from_error(code=ErrorCode.RUN_LIMIT_EXCEEDED,
                message="原执行时限已到，不能通过恢复重置时间预算")

    async def _invoke(
        self,
        *,
        run_id: str,
        thread_id: str,
        user_input: str,
        recovery: object | None = None,
        context: object | None = None,
        allowed_tools: tuple[str, ...] | None = None,
        resume_answer: str | None = None,
        restore_tool_round: bool = False,
        restore_execution: bool = False,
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
        scope = execution_scope(run_id=run_id, thread_id=thread_id,
                                actor_user_id=self._actor_user_id,
                                journal=self._tool_journal.namespace if self._tool_journal else None)
        if restore_tool_round or restore_execution:
            try:
                snapshot = await self._graph.aget_state(config)
            except Exception:
                raise HarnessRuntimeError.from_error(code=ErrorCode.CHECKPOINT_FAILURE,
                    message="执行现场不可读，不能恢复工具轮") from None
            if resume_answer is not None or restore_tool_round and restore_execution:
                raise HarnessRuntimeError.from_error(code=ErrorCode.CHECKPOINT_FAILURE,
                    message="不能同时恢复交互和工具轮")
            self._validate_tool_site(snapshot, scope, allow_stages=restore_execution and
                                     getattr(self._tool_journal, "stage_receipts", None) is not None)
            graph_input = None
        elif resume_answer is None:
            graph_input: Any = initial_state(
                user_input=user_input,
                deadline_seconds=self._limits.wall_clock_deadline_seconds,
                max_tool_rounds=self._limits.max_tool_rounds,
                max_model_steps=self._limits.max_model_steps,
            )
            graph_input["execution_scope"] = scope
            if getattr(self._tool_journal, "stage_receipts", None) is not None:
                graph_input["stage_journal_version"] = STAGE_VERSION
            if self._execution_archive is not None:
                graph_input["execution_archive_version"] = 1
        else:
            await self._require_pending(config, run_id, expected_scope=scope)
            graph_input = resume_command(resume_answer)

        try:
            # Context preparation is its own transaction: its summary and cost
            # must reach durable storage before the next main model can start.
            final = await self._graph.ainvoke(graph_input, config, durability="sync")
        except NodeCancelledError:
            # langgraph 1.2 起：节点内 asyncio.CancelledError 被包装为
            # NodeCancelledError（Exception 子类，1.0 时代裸 CancelledError
            # 直穿到 harness 的 cooperative-cancel 分支）。语义保持 1.0 等价：
            # 一律 CANCELLED 终态——该语义由既有契约测试
            # test_no_unretrieved_task_exception 固化（无取消请求的模型内
            # CancelledError 也落 CANCELLED）。如需区分"未请求取消"改判
            # FAILED，属产品语义变更，另行拍板（P0-0 实施记录 §裁定）。
            self._projector.emit(
                run_id=run_id, thread_id=thread_id, type=EventType.ERROR,
                payload={"code": ErrorCode.RUN_CANCELLED.value, "message": "Run 已被取消"},
            )
            state = await self._safe_state(config)
            aux_tokens, aux_steps = runtime.auxiliary.drain() if runtime.auxiliary else (0, 0)
            main_tokens, main_steps = runtime.pending_model_usage.drain() if runtime.pending_model_usage else (0, 0)
            return LoopResult(
                status=RunStatus.CANCELLED,
                content="".join(state.get("content_parts") or []),
                error=HarnessRuntimeError.from_error(
                    code=ErrorCode.RUN_CANCELLED,
                    message="Run 已被取消（cooperative）",
                    run_id=run_id,
                ),
                model_steps=int(state.get("model_steps", 0)) + aux_steps + main_steps,
                tool_rounds=int(state.get("tool_rounds", 0)),
                total_tokens=int(state.get("total_tokens", 0)) + aux_tokens + main_tokens,
            )
        except HarnessRuntimeError as exc:
            # 取消/限制耗尽：归一化 terminal error，并发出 error 事件。
            from ..tool_journal import RECOVERY_REASONS
            reason = (exc.error.details or {}).get("reason")
            self._projector.emit(
                run_id=run_id, thread_id=thread_id, type=EventType.ERROR,
                payload={"code": exc.code.value, "message": exc.error.message,
                         **({"reason": reason} if isinstance(reason, str) and reason in RECOVERY_REASONS | STAGE_RECOVERY_REASONS | ARCHIVE_REASONS else {}),
                         **{key: exc.error.details[key] for key in ("execution_stage_id", "execution_stage", "execution_attempt_id")
                            if exc.error.details and key in exc.error.details}},
            )
            state = await self._safe_state(config)
            aux_tokens, aux_steps = runtime.auxiliary.drain() if runtime.auxiliary else (0, 0)
            main_tokens, main_steps = runtime.pending_model_usage.drain() if runtime.pending_model_usage else (0, 0)
            status = (
                RunStatus.CANCELLED
                if exc.code is ErrorCode.RUN_CANCELLED
                else RunStatus.FAILED
            )
            return LoopResult(
                status=status,
                content="".join(state.get("content_parts") or []),
                error=exc,
                model_steps=int(state.get("model_steps", 0)) + aux_steps + main_steps,
                tool_rounds=int(state.get("tool_rounds", 0)),
                total_tokens=int(state.get("total_tokens", 0)) + aux_tokens + main_tokens,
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
        terminal = dict(final.get("terminal_payload") or {})
        if not self._defer_terminal:
            project_done_once(self._projector, run_id=run_id, thread_id=thread_id, payload=terminal)
        return LoopResult(status=RunStatus.COMPLETED, content=content, terminal_payload=terminal, **counters)
