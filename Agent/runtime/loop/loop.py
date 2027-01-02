# -*- coding: utf-8 -*-
"""内存和持久化运行时共用的执行入口。

ControlledLoop 负责恢复执行现场并返回统一的 LoopResult。模型调用、
用户交互和工具执行由 agent_kernel 中的中间件按图节点分派。

循环形态：recover/load → 模型前钩子（结算/答案消费/上下文准备）→ 模型步
→ 零个或多个 typed tool call（委托执行）→ 下一次模型步 / terminal。

不变量（全部由测试固化）：

- 取消检查点（模型步前后、工具执行前、完成态投影前）、四类限制
  （max_model_steps/max_tool_rounds/wall_clock_deadline/model_token_budget）、
  事件投影、tool_call_id 严格关联、capability 过滤在内核中间件逐条对应；
- interaction 挂起为 LangGraph ``interrupt``（合成 ``ask_user`` tool_call
  的拦截点）：执行现场落 durable checkpoint；resume 消费答案且**不重放**
  挂起前的模型步/工具轮，计数与墙钟跨恢复连续；
- checkpoint 现场缺失/不可读时 resume **fail-closed**
  （``CHECKPOINT_FAILURE``），绝不静默回退为「重新驱动一轮」；
- resume 只接受带 live interrupt 的新图挂起现场（``Command(resume=...)``）：
  无 live interrupt 的现场（已终结/不完整）一律 fail-closed 拒绝，不静默
  回退为新一轮驱动；答案消费与 answers 注入走同一条模型前钩子路径。
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Any, Callable, Mapping
from uuid import uuid4

from langgraph.checkpoint.base import BaseCheckpointSaver
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.types import Command
try:
    from langgraph.errors import NodeCancelledError
except ImportError:  # langgraph < 1.2：无该包装类型；兜底为永不抛出的空子类，
    # 使合并 except 元组合法（空元组会 TypeError）且永不命中
    class NodeCancelledError(Exception):
        pass

from Agent.core.contracts import ErrorCode, EventType, RunStatus, utc_now

from Agent.runtime.checkpointing.checkpoint import checkpoint_thread_id, execution_scope
from Agent.runtime.execution.errors import HarnessRuntimeError
from Agent.runtime.execution.events import RuntimeEventProjector, project_done_once
from .agent_state import initial_agent_state
from .support import LoopRuntimeContext, interaction_from_value
from Agent.runtime.models.model import RuntimeModel
from Agent.runtime.models.auxiliary_model import AuxiliaryUsage
from Agent.runtime.models.model_accounting import ModelUsageReceipts
from Agent.runtime.checkpointing.stage_journal import STAGE_VERSION
from Agent.runtime.tooling.tools import ToolExecutor
from Agent.runtime.execution.types import InteractionRequest

__all__ = ["LoopResult", "ControlledLoop"]


def _kernel():
    """内核惰性导入（反向边：model_provider → loop.model_history → 本包
    __init__ → 本模块；若顶层急切导入 agent_kernel，其 execution 依赖
    run_context → model_provider 会在首导入时形成环）。"""
    from .agent_kernel import KernelContext, build_agent_loop_graph

    return KernelContext, build_agent_loop_graph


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
    #: 本 Run 以预算收尾结束（≠业务完成）；随 RecoveryState 落库，下一次
    #: 「继续」据此恢复规划段预算。
    budget_exhausted: bool = False
    #: 本 Run 已完成的问答轮数（跨 Thread 计数的结算来源之一）。
    interaction_count: int = 0
    #: 本 Run 已提出的**问题数**（批量卡按题计）。
    #: ``AGENT_THREAD_MAX_QUESTIONS`` 按题数结算，不能用 interaction_count
    #: 顶替（否则多题批会低估已用题数）。
    question_count: int = 0


class ControlledLoop:
    """受控执行循环门面（create_agent 图承载；不依赖任何真实模型/工具）。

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
        spill_store=None,
        tool_catalog=None,
        research_digest_provider=None,
    ) -> None:
        # 思考通道投影开关（装配期从 AGENT_STREAM_THINKING 解析）。
        self._expose_thinking = expose_thinking
        self._task_policy = task_policy
        self._tool_journal = tool_journal
        self._spill_store = spill_store
        self._tool_catalog = tool_catalog
        # 本会话已查资料摘要的提供者 (thread_id, actor) -> str | None；
        # 运行期在前 3 个模型步注入请求级注记，消除跨 Run 重查。
        self._research_digest_provider = research_digest_provider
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
        _KernelContext, build_agent_loop_graph = _kernel()
        self._graph, self._adapter = build_agent_loop_graph(
            checkpointer=self._checkpointer)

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
            # 每次执行（含 resume）新建账本；已并入 checkpoint 的
            # 计数不会重复收账（账本只在同一执行实例的工具轮内累计）。
            auxiliary=AuxiliaryUsage(),
            pending_model_usage=AuxiliaryUsage(),
            # 本 Run 用量收据（record 闭包喂入；随请求传上下文层）。
            usage_receipts=ModelUsageReceipts(),
            tool_journal=self._tool_journal,
            execution_archive=self._execution_archive,
            execution_attempt=uuid4().hex,
            spill_store=self._spill_store,
            tool_catalog=self._tool_catalog,
        )

    def _kernel_context(
        self, runtime: LoopRuntimeContext, *, run_id: str, thread_id: str,
        resume_answer: str | None = None,
        resume_answer_records: tuple[dict[str, Any], ...] = (),
    ):
        KernelContext, _build = _kernel()
        return KernelContext(rt=runtime, run_id=run_id, thread_id=thread_id,
                             resume_answer=resume_answer,
                             resume_answer_records=resume_answer_records)

    def _config(
        self,
        *,
        run_id: str,
        thread_id: str,
    ) -> dict[str, Any]:
        return {
            "configurable": {
                # LangGraph 保留键：checkpoint 线程（执行现场唯一键）。
                "thread_id": checkpoint_thread_id(run_id),
                "heritage_run_id": run_id,
                "heritage_thread_id": thread_id,
            }
        }

    async def _safe_state(self, config: Mapping[str, Any]) -> dict[str, Any]:
        """读取最近的已落盘状态（异常路径的现场快照；失败返回空）。"""
        try:
            snapshot = await self._graph.aget_state(dict(config))
        except Exception:  # noqa: BLE001 — 快照仅用于异常结果归因
            return {}
        values = getattr(snapshot, "values", None)
        return dict(values or {})

    async def crash_counters(self, *, run_id: str, thread_id: str) -> dict[str, int]:
        """异常终结路径的计数结算来源：读最近已落盘 state 的执行计数。

        harness 在 ``loop.run`` 抛异常（预检失败/内核崩溃/取消）时无法从
        ``LoopResult`` 取计数——本方法从 checkpoint 现场安全读取已消耗的
        模型步/工具轮/问答轮/题数，供 Thread 计数结算（不丢账）。现场
        不可读或为空返回 ``{}``：调用方显式记录"计数不可得"，不得伪装为 0。
        """
        state = await self._safe_state(self._config(run_id=run_id, thread_id=thread_id))
        if not state:
            return {}
        return {
            "model_steps": int(state.get("model_steps", 0) or 0),
            "tool_rounds": int(state.get("tool_rounds", 0) or 0),
            "interaction_count": int(state.get("interaction_count", 0) or 0),
            "question_count": int(state.get("question_count", 0) or 0),
        }

    def _resolve_batch_answers(self, state: Mapping[str, Any],
                               answers: "tuple[Mapping[str, Any], ...]",
                               *, run_id: str):
        """校验批量答案，返回（下一模型步文本，结构化证据记录）。"""
        from Agent.runtime.execution.interaction_batch import (
            InteractionAnswersInvalid,
            answer_records,
            answers_from_payload,
            format_answers_for_model,
            question_specs,
        )

        payload = state.get("interaction")
        if not isinstance(payload, Mapping):
            raise HarnessRuntimeError.from_error(
                code=ErrorCode.CHECKPOINT_FAILURE,
                message="挂起现场缺少交互载荷，无法校验批量答案",
                run_id=run_id)
        interaction = interaction_from_value(payload)
        try:
            pairs = answers_from_payload(
                interaction, answers=answers,
                max_questions=self._limits.interaction_max_questions_per_batch)
        except InteractionAnswersInvalid as error:
            raise HarnessRuntimeError.from_error(
                code=ErrorCode.VALIDATION_ERROR,
                message=f"批量答案不合法：{error.reason}",
                run_id=run_id,
                details={"reason": error.reason},
            ) from None
        questions = question_specs(
            interaction,
            max_questions=self._limits.interaction_max_questions_per_batch)
        return (format_answers_for_model(pairs, questions=questions),
                answer_records(pairs, questions=questions))

    def _single_answer_records(self, state: Mapping[str, Any],
                               answer: str) -> tuple[dict[str, Any], ...]:
        """旧单题恢复的结构化证据记录（从挂起现场题目取 field/prompt）。"""
        from Agent.runtime.execution.interaction_batch import (
            answer_records, question_specs,
        )

        payload = state.get("interaction")
        if not isinstance(payload, Mapping):
            return ({"kind": "message", "text": str(answer)},)
        try:
            interaction = interaction_from_value(payload)
            specs = question_specs(
                interaction,
                max_questions=self._limits.interaction_max_questions_per_batch)
        except Exception:  # noqa: BLE001 — 现场题目异常时保留最小原话证据
            return ({"kind": "message", "text": str(answer)},)
        if len(specs) == 1:
            return answer_records(((specs[0].id, str(answer)),), questions=specs)
        return ({"kind": "message", "text": str(answer)},)

    def _snapshot_interrupted(self, snapshot) -> bool:
        tasks = getattr(snapshot, "tasks", None) or ()
        return any(getattr(t, "interrupts", None) for t in tasks)

    async def _require_pending(
        self, config: Mapping[str, Any], run_id: str, *, expected_scope=None,
    ) -> None:
        """resume 前置：执行现场必须存在且处于挂起态（fail-closed）。

        合法挂起现场必带 live interrupt（``Command(resume=...)`` 恢复）；
        现场缺失/已终结/归属不符一律 ``CHECKPOINT_FAILURE``，不静默放行。
        """
        try:
            snapshot = await self._graph.aget_state(dict(config))
        except Exception as exc:  # noqa: BLE001
            raise HarnessRuntimeError.from_error(
                code=ErrorCode.CHECKPOINT_FAILURE,
                message="执行现场不可读（checkpoint 存储失败）",
                run_id=run_id,
            ) from exc
        values = dict(getattr(snapshot, "values", None) or {})
        if values and self._snapshot_interrupted(snapshot):
            self._require_scope(values, expected_scope, run_id)
            self._require_archive(snapshot, config)
            return
        raise HarnessRuntimeError.from_error(
            code=ErrorCode.CHECKPOINT_FAILURE,
            message="执行现场缺失或已终结，无法从挂起点恢复",
            run_id=run_id,
        )

    def _require_scope(
        self, values: Mapping[str, Any], expected_scope, run_id: str,
    ) -> None:
        saved_scope = values.get("execution_scope")
        if (saved_scope is not None and expected_scope is not None
                and dict(saved_scope) != dict(expected_scope)):
            raise HarnessRuntimeError.from_error(
                code=ErrorCode.CHECKPOINT_FAILURE,
                message="执行现场归属不匹配，无法恢复",
                run_id=run_id,
            )

    def _require_archive(self, snapshot, config):
        from Agent.core.contracts.execution_archive import ARCHIVE_VERSION, archive_error
        values = dict(getattr(snapshot, "values", None) or {})
        marker = values.get("execution_archive_version")
        if marker is None:
            return  # Old checkpoints are not implicitly imported.
        if type(marker) is not int or marker != ARCHIVE_VERSION:
            raise archive_error("archive_invalid")
        if self._execution_archive is None:
            raise archive_error("archive_unavailable")
        conf = config["configurable"]
        page = self._execution_archive.page(run_id=conf["heritage_run_id"], thread_id=conf["heritage_thread_id"],
            actor_user_id=self._actor_user_id, start_index=0, limit=1)
        if page.head.count < len(values.get("model_history", []) or []):
            raise archive_error("archive_missing")

    async def run(
        self, *, run_id: str, thread_id: str, user_input: str,
        recovery: object | None = None, context: object | None = None,
        allowed_tools: tuple[str, ...] | None = None, resume_answer: str | None = None,
        resume_answers: "tuple[Mapping[str, Any], ...] | None" = None,
        restore_tool_round: bool = False,
        restore_execution: bool = False,
        planning_active: bool = False,
        planning_has_revision: bool = False,
        execution_site=None,
    ) -> LoopResult:
        """Execute or resume one Run; tool-only recovery requires an owned journal site.

        ``planning_active`` / ``planning_has_revision``：组装方按 owner 仓储
        状态预置（已有草稿/工作版本，或恢复未完成的规划段）；只决定预算档
        与状态展示，不表示意图分类或交付义务。resume/恢复路径不经过
        initial state，这两个参数自然无效。
        """
        arguments = dict(run_id=run_id, thread_id=thread_id, user_input=user_input,
            recovery=recovery, context=context, allowed_tools=allowed_tools,
            resume_answer=resume_answer, resume_answers=resume_answers,
            restore_tool_round=restore_tool_round, restore_execution=restore_execution,
            planning_active=planning_active,
            planning_has_revision=planning_has_revision)
        try:
            if execution_site is not None:
                if self._tool_journal is None:
                    raise HarnessRuntimeError.from_error(
                        code=ErrorCode.CHECKPOINT_FAILURE, message="缺少执行回执站点")
                self._tool_journal.require_site(execution_site, run_id)
                return await self._invoke(**arguments)
            if self._tool_journal is not None:
                async with self._tool_journal.execution_guard(run_id):
                    return await self._invoke(**arguments)
            if restore_tool_round or restore_execution:
                raise HarnessRuntimeError.from_error(code=ErrorCode.CHECKPOINT_FAILURE,
                    message="工具轮恢复要求显式执行回执站点")
            return await self._invoke(**arguments)
        except HarnessRuntimeError as exc:
            # 独立运行时负责准入和预检失败。托管运行由 Harness 提交终态后投影。
            if not self._defer_terminal:
                self._projector.emit_error(run_id, thread_id, exc)
            raise

    async def inspect_recovery_site(self, *, run_id, thread_id, execution_site, require_tools=True, recover_execution=False):
        """Read only, under a held site lease; no lifecycle mutation or model call."""
        self._tool_journal.require_site(execution_site, run_id)
        config = self._config(run_id=run_id, thread_id=thread_id)
        try:
            snapshot = await self._graph.aget_state(dict(config))
        except Exception:
            raise HarnessRuntimeError.from_error(code=ErrorCode.CHECKPOINT_FAILURE,
                message="执行现场不可读，不能恢复工具轮") from None
        scope = execution_scope(run_id=run_id, thread_id=thread_id,
                                actor_user_id=self._actor_user_id,
                                journal=self._tool_journal.namespace)
        values = dict(getattr(snapshot, "values", None) or {})
        if not values or values.get("execution_scope") != scope:
            raise HarnessRuntimeError.from_error(code=ErrorCode.CHECKPOINT_FAILURE,
                message="执行现场归属不匹配，不能接管")
        if require_tools:
            self._require_archive(snapshot, config)
            self._validate_tool_site(snapshot, scope, allow_stages=recover_execution and
                                     getattr(self._tool_journal, "stage_receipts", None) is not None)
        return values

    @staticmethod
    def _tool_site_recoverable(values: Mapping[str, Any], snapshot, *, allow_stages: bool = False) -> bool:
        """工具轮/阶段恢复位点判定。

        - ``next == ("tools",)``：批计划已固化、工具节点待回填；
        - ``next == ("agent_steps.after_model",)``：批规划器在途（模型已
          发出调用、规划未提交——崩溃恢复重入规划器，call 级回执保证
          恰好一次）；
        - ``batch_plan`` 在场：批计划已写入状态、工具节点结果待回填；
        - ``allow_stages``（restore_execution）：另允许模型前钩子位点
          （模型步回执事务在途的恢复）。
        """
        next_nodes = tuple(getattr(snapshot, "next", None) or ())
        if len(next_nodes) == 1:
            if next_nodes[0] in ("tools", "agent_steps.after_model"):
                return True
            if allow_stages and next_nodes[0] in ("agent_steps.before_model", "model"):
                # 模型步回执事务在途（before_model 待执行 / model 节点
                # 中断）——restore_execution 的阶段恢复位点。
                return True
        return bool(values.get("batch_plan"))

    def _validate_tool_site(self, snapshot, scope, *, allow_stages=False):
        values = dict(getattr(snapshot, "values", None) or {})
        version = values.get("stage_journal_version")
        if version is not None and (type(version) is not int or version != STAGE_VERSION):
            raise HarnessRuntimeError.from_error(code=ErrorCode.CHECKPOINT_FAILURE,
                message="执行阶段协议版本不受支持，未重新调用", details={"reason": "unsupported_recovery_stage"})
        # 阶段恢复位点仅在协议版本确认时放宽。
        allowed_next = self._tool_site_recoverable(
            values, snapshot,
            allow_stages=(allow_stages and version == STAGE_VERSION))
        if (not snapshot or not allowed_next
                or values.get("execution_scope") != scope
                or any(getattr(t, "interrupts", None) for t in (snapshot.tasks or ()))):
            raise HarnessRuntimeError.from_error(code=ErrorCode.CHECKPOINT_FAILURE,
                message="执行站点不是可恢复的同归属工具轮", details={"reason": "unsupported_recovery_stage"})
        try:
            expired = datetime.fromisoformat(values["deadline"]) <= utc_now()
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
        resume_answers: "tuple[Mapping[str, Any], ...] | None" = None,
        restore_tool_round: bool = False,
        restore_execution: bool = False,
        planning_active: bool = False,
        planning_has_revision: bool = False,
    ) -> LoopResult:
        """执行有界循环，返回 terminal 结果。

        Args:
            recovery: 保留参数（``RecoveryState`` 边界；循环不使用）。
            context: ContextAssembler 输出（由 Harness 经
                ``context_binding`` 组装传入）。
            allowed_tools: 本次运行允许模型调用的工具名集合（``None``=
                未接线不过滤）。
            resume_answer: 非 ``None`` 时从该 Run 的挂起 checkpoint 恢复，
                经 ``Command(resume=answer)`` 交由内核的模型前钩子统一消费。
            resume_answers: 批量答案（``[{id, answer}]``；与
                ``resume_answer`` **互斥**）。挂起现场被校验（数量/id 配对
                /上限）后渲染为单段文本喂下一模型步；校验失败 → 
                ``VALIDATION_ERROR`` 且**现场保持挂起**（同批可重试）。
        """
        runtime = self._runtime(context=context, allowed_tools=allowed_tools)
        config = self._config(run_id=run_id, thread_id=thread_id)
        scope = execution_scope(run_id=run_id, thread_id=thread_id,
                                actor_user_id=self._actor_user_id,
                                journal=self._tool_journal.namespace if self._tool_journal else None)
        kernel_ctx = self._kernel_context(runtime, run_id=run_id, thread_id=thread_id,
                                          resume_answer=resume_answer)
        self._adapter.kernel = kernel_ctx
        if resume_answer is not None and resume_answers is not None:
            raise HarnessRuntimeError.from_error(
                code=ErrorCode.VALIDATION_ERROR,
                message="answer 与 answers 只能提供其一",
                run_id=run_id)
        if restore_tool_round or restore_execution:
            try:
                snapshot = await self._graph.aget_state(dict(config))
            except Exception:
                raise HarnessRuntimeError.from_error(code=ErrorCode.CHECKPOINT_FAILURE,
                    message="执行现场不可读，不能恢复工具轮") from None
            if (resume_answer is not None or resume_answers is not None
                    or restore_tool_round and restore_execution):
                # 批量答案同样不得与工具轮恢复混用（否则
                # resume_answers 会被静默丢弃）。
                raise HarnessRuntimeError.from_error(code=ErrorCode.CHECKPOINT_FAILURE,
                    message="不能同时恢复交互和工具轮")
            self._validate_tool_site(snapshot, scope, allow_stages=restore_execution and
                                     getattr(self._tool_journal, "stage_receipts", None) is not None)
            graph_input: Any = None
        elif resume_answer is None and resume_answers is None:
            graph_input = initial_agent_state(
                evidence_at=(self._execution_context or {}).get("_evidence_at"),
                user_input=user_input,
                deadline_seconds=self._limits.wall_clock_deadline_seconds,
                max_tool_rounds=self._limits.max_tool_rounds,
                max_model_steps=self._limits.max_model_steps,
                planning_active=planning_active,
                planning_has_revision=planning_has_revision,
            )
            anchor = (self._execution_context or {}).get("_time_anchor")
            if anchor:
                graph_input["user_evidence"][0]["anchor"] = dict(anchor)
            graph_input["execution_scope"] = scope
            if getattr(self._tool_journal, "stage_receipts", None) is not None:
                graph_input["stage_journal_version"] = STAGE_VERSION
            if self._execution_archive is not None:
                graph_input["execution_archive_version"] = 1
        else:
            await self._require_pending(config, run_id, expected_scope=scope)
            # 批量答案在**进入执行前**校验（数量/id 配对/上限/互斥）——
            # 失败即 VALIDATION_ERROR 且现场保持挂起（同批可重试）；通过后
            # 以渲染文本进入 Command(resume=...)，中间件与答案消费路径不变。
            resume_value: Any = resume_answer
            if resume_answers is not None:
                resume_value, resume_records = self._resolve_batch_answers(
                    await self._safe_state(config), resume_answers, run_id=run_id)
                kernel_ctx.resume_answer = resume_value
                kernel_ctx.resume_answer_records = resume_records
            elif resume_answer is not None:
                kernel_ctx.resume_answer_records = self._single_answer_records(
                    await self._safe_state(config), resume_answer)
            graph_input = Command(resume=resume_value)

        try:
            # Context preparation is its own transaction: its summary and cost
            # must reach durable storage before the next main model can start.
            final = await self._graph.ainvoke(
                graph_input, dict(config), context=kernel_ctx, durability="sync")
        except NodeCancelledError:
            # langgraph 1.2 起：节点内 asyncio.CancelledError 被包装为
            # NodeCancelledError（Exception 子类，1.0 时代裸 CancelledError
            # 直穿到 harness 的 cooperative-cancel 分支）。语义保持 1.0 等价：
            # 一律 CANCELLED 终态——该语义由既有契约测试
            # test_no_unretrieved_task_exception 固化（无取消请求的模型内
            # CancelledError 也落 CANCELLED）。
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
                interaction_count=int(state.get("interaction_count", 0)),
                question_count=int(state.get("question_count", 0)),
            )
        except HarnessRuntimeError as exc:
            # 取消可由其他实例先提交，执行者仍须在停止工作时通知订阅方。
            if not self._defer_terminal or exc.code is ErrorCode.RUN_CANCELLED:
                self._projector.emit_error(run_id, thread_id, exc)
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
                interaction_count=int(state.get("interaction_count", 0)),
                question_count=int(state.get("question_count", 0)),
            )

        content = "".join(final.get("content_parts") or [])
        counters = {
            "model_steps": int(final.get("model_steps", 0)),
            "tool_rounds": int(final.get("tool_rounds", 0)),
            "total_tokens": int(final.get("total_tokens", 0)),
            "interaction_count": int(final.get("interaction_count", 0)),
            "question_count": int(final.get("question_count", 0)),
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
        return LoopResult(status=RunStatus.COMPLETED, content=content, terminal_payload=terminal,
                          budget_exhausted=bool(final.get("budget_exhausted")), **counters)
