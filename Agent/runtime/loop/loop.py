# -*- coding: utf-8 -*-
"""受控执行循环门面（正式规格 §5 执行循环语义）。

T2A 起执行内核由 ``create_agent`` + 中间件组承载（``agent_kernel``；
P0 spike 判定 GO-with-conditions 的六条件在此收口）。本模块保留对外门面：
``ControlledLoop.run()`` 签名与 ``LoopResult`` 语义不变，Harness（内存/
持久化）消费面零改动。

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
- **跨图迁移**（P0 条件 2）：旧 ``StateGraph`` 图写的现场对新图是静默
  no-op——resume 前先经迁移器（fail-closed 校验）转入新图状态；迁移单向
  （旧 interrupt 任务不跨图存活），迁移现场的答案消费与 answers 注入走
  同一条模型前钩子路径。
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

from ..checkpoint import checkpoint_thread_id, execution_scope
from ..errors import HarnessRuntimeError
from ..events import RuntimeEventProjector, project_done_once
from .agent_state import initial_agent_state
from .checkpoint_migration import migrate_legacy_checkpoint
from .graph_loop import (
    LoopRuntimeContext,
    build_loop_graph,
    interaction_from_value,
)
from ..model import RuntimeModel
from ..auxiliary_model import AuxiliaryUsage
from ..model_accounting import ModelUsageReceipts
from ..stage_journal import STAGE_VERSION, STAGE_RECOVERY_REASONS
from ..execution_archive import ARCHIVE_REASONS
from ..tools import ToolExecutor
from ..types import InteractionRequest

__all__ = ["LoopResult", "ControlledLoop"]


def _kernel():
    """内核惰性导入（反向边：model_provider → loop.model_history → 本包
    __init__ → 本模块；若顶层急切导入 agent_kernel，其 execution 依赖
    run_context → model_provider 会在首导入时形成环——与既有
    ``complete_model_stage`` 惰性导出同一约束）。"""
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
    #: 「继续」据此恢复规划段预算（真机 2026-11-07）。
    budget_exhausted: bool = False
    #: 本 Run 已完成的问答轮数（T2-9 跨 Thread 计数的结算来源之一）。
    interaction_count: int = 0
    #: 本 Run 已提出的**问题数**（批量卡按题计；T3 起与批数不同）。
    #: T2-9 的 ``AGENT_THREAD_MAX_QUESTIONS`` 必须按题数结算——此前用
    #: interaction_count 顶替，多题批上限语义被低估（审核 2026-11-01）。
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
        planning_gap: Callable[[], str | None] | None = None,
        planning_claim_snapshot: Callable[[], Mapping[str, Any] | None] | None = None,
    ) -> None:
        # B07-D22：思考通道投影开关（装配期从 AGENT_STREAM_THINKING 解析）。
        self._expose_thinking = expose_thinking
        self._task_policy = task_policy
        self._tool_journal = tool_journal
        self._spill_store = spill_store
        self._tool_catalog = tool_catalog
        # C-a：本会话已查资料摘要的提供者 (thread_id, actor) -> str | None；
        # 运行期在前 3 个模型步注入请求级注记，消除跨 Run 重查。
        self._research_digest_provider = research_digest_provider
        self._planning_gap = planning_gap
        # 运行期 owner 快照回调（harness 闭包绑定 thread/actor）；未装配时
        # 终答声明协议保持关闭。baseline 随 run() 的有界 JSON 进入状态。
        self._planning_claim_snapshot = planning_claim_snapshot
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
        # 旧图只作为**迁移读取器**保留（读 tasks/interrupts 的图级视图）；
        # 不再承载执行。惰性构建：无旧现场时零开销。
        self._legacy_graph = None

    def _legacy(self):
        if self._legacy_graph is None:
            self._legacy_graph = build_loop_graph(checkpointer=self._checkpointer)
        return self._legacy_graph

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
            # T2-8①：本 Run 用量收据（record 闭包喂入；随请求传上下文层）。
            usage_receipts=ModelUsageReceipts(),
            tool_journal=self._tool_journal,
            execution_archive=self._execution_archive,
            execution_attempt=uuid4().hex,
            spill_store=self._spill_store,
            tool_catalog=self._tool_catalog,
            planning_gap=self._planning_gap,
            planning_claim_snapshot=self._planning_claim_snapshot,
        )

    def _kernel_context(
        self, runtime: LoopRuntimeContext, *, run_id: str, thread_id: str,
        resume_answer: str | None = None,
    ):
        KernelContext, _build = _kernel()
        return KernelContext(rt=runtime, run_id=run_id, thread_id=thread_id,
                             resume_answer=resume_answer)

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

    def _resolve_batch_answers(self, state: Mapping[str, Any],
                               answers: "tuple[Mapping[str, Any], ...]",
                               *, run_id: str) -> str:
        """校验批量答案并渲染为下一模型步文本（fail-closed）。"""
        from ..interaction_batch import (
            InteractionAnswersInvalid,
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
        try:
            pairs = answers_from_payload(
                interaction_from_value(payload), answers=answers,
                max_questions=self._limits.interaction_max_questions_per_batch)
        except InteractionAnswersInvalid as error:
            raise HarnessRuntimeError.from_error(
                code=ErrorCode.VALIDATION_ERROR,
                message=f"批量答案不合法：{error.reason}",
                run_id=run_id,
                details={"reason": error.reason},
            ) from None
        return format_answers_for_model(pairs, questions=question_specs(
            interaction_from_value(payload),
            max_questions=self._limits.interaction_max_questions_per_batch))

    def _snapshot_interrupted(self, snapshot) -> bool:
        tasks = getattr(snapshot, "tasks", None) or ()
        return any(getattr(t, "interrupts", None) for t in tasks)

    async def _require_pending(
        self, config: Mapping[str, Any], run_id: str, *, expected_scope=None,
    ) -> bool:
        """resume 前置：执行现场必须存在且处于挂起态（fail-closed）。

        返回 ``True`` 表示这是**迁移现场**（旧图 waiting 站点已转入新图，
        答案消费走普通 invoke）；``False`` 表示新现场有 live interrupt
        （``Command(resume=...)`` 恢复）。现场缺失/已终结/归属不符一律
        ``CHECKPOINT_FAILURE``——跨图静默 no-op 由迁移前置阻断。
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
            return False
        if values and isinstance(values.get("interaction"), Mapping):
            # 归属与归档校验对三条路径统一前置（第二轮审核 P1：已迁移分支
            # 不得绕过——归档缺失不得被无条件预同步隐式重建）。
            self._require_scope(values, expected_scope, run_id)
            self._require_archive(snapshot, config)
            if values.get("migration_version") is not None:
                # 已迁移现场（答案未消费）：普通 invoke，模型前钩子消费答案。
                return True
            # 旧图 waiting 站点判别（第二轮审核 P0 修正）：新图 aget_state 会
            # 把旧 checkpoint 的 messages 物化为 []——可靠判据是"无待执行
            # 节点且结构视图为空"（新图 waiting 实测 next=("tools",) 且
            # messages 非空；旧现场 next=() 且 messages==[]）。
            legacy_site = (
                not tuple(getattr(snapshot, "next", None) or ())
                and not values.get("messages")
            )
            if legacy_site:
                # 经迁移器幂等收口（含归属/协议版本 fail-closed 校验）。
                await self._migrate_if_legacy(config, run_id=run_id,
                                              expected_scope=expected_scope)
                snapshot = await self._graph.aget_state(dict(config))
                self._require_scope(dict(snapshot.values or {}), expected_scope, run_id)
                self._require_archive(snapshot, config)
                return True
            raise HarnessRuntimeError.from_error(
                code=ErrorCode.CHECKPOINT_FAILURE,
                message="挂起现场未闭合（缺少可消费的恢复入口）",
                run_id=run_id,
            )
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

    async def _migrate_if_legacy(
        self, config: Mapping[str, Any], *, run_id: str, expected_scope,
    ) -> dict[str, Any]:
        """旧图 waiting 站点 → 新图状态（幂等；fail-closed 校验在迁移器）。"""
        outcome = await migrate_legacy_checkpoint(
            legacy_graph=self._legacy(),
            new_graph=self._graph,
            run_id=run_id,
            thread_id=str((config.get("configurable") or {}).get(
                "heritage_thread_id") or ""),
            expected_scope=expected_scope,
            config=config,
        )
        return outcome.values

    def _require_archive(self, snapshot, config):
        from ..execution_archive import ARCHIVE_VERSION, archive_error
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
        planning_claim_baseline: Mapping[str, Any] | None = None,
        planning_claim_active: bool = False,
        execution_site=None,
    ) -> LoopResult:
        """Execute or resume one Run; tool-only recovery requires an owned journal site.

        ``planning_active``：组装方按仓储状态预置规划段预算（需求草稿已建、
        工作稿未落）；resume/恢复路径不经过 initial state，该参数自然无效。
        ``planning_claim_baseline``/``planning_claim_active``：owner 快照在
        首个模型/工具步前捕获的有界基线；同样只进入新的 initial state，
        恢复沿用 checkpoint 中已有的基线。
        """
        arguments = dict(run_id=run_id, thread_id=thread_id, user_input=user_input,
            recovery=recovery, context=context, allowed_tools=allowed_tools,
            resume_answer=resume_answer, resume_answers=resume_answers,
            restore_tool_round=restore_tool_round, restore_execution=restore_execution,
            planning_active=planning_active,
            planning_claim_baseline=planning_claim_baseline,
            planning_claim_active=planning_claim_active)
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

    async def _migrate_legacy_site_if_needed(
        self, config: Mapping[str, Any], snapshot: Any, *, run_id: str,
        expected_scope,
    ) -> Any:
        """旧 mid-run 位点的迁移收口（生产恢复路径的唯一入口）。

        判别：无待执行节点、结构视图为空、且带 pending_calls——旧图在
        "模型已提交调用、工具轮未完成"处中断的现场。迁移后重读快照交回
        调用方校验位点。非旧现场原样返回。"""
        values = dict(getattr(snapshot, "values", None) or {})
        legacy_mid_run = (
            not tuple(getattr(snapshot, "next", None) or ())
            and not values.get("messages")
            and isinstance(values.get("pending_calls"), list)
            and bool(values.get("pending_calls"))
        )
        if not legacy_mid_run:
            return snapshot
        await self._migrate_if_legacy(config, run_id=run_id,
                                      expected_scope=expected_scope)
        return await self._graph.aget_state(dict(config))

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
        # 旧 mid-run 现场先迁移再校验位点（生产入口接通，第二轮审核 P1）。
        snapshot = await self._migrate_legacy_site_if_needed(
            config, snapshot, run_id=run_id, expected_scope=scope)
        values = dict(getattr(snapshot, "values", None) or {})
        if require_tools:
            self._require_archive(snapshot, config)
            self._validate_tool_site(snapshot, scope, allow_stages=recover_execution and
                                     getattr(self._tool_journal, "stage_receipts", None) is not None)
        return values

    @staticmethod
    def _tool_site_recoverable(values: Mapping[str, Any], snapshot, *, allow_stages: bool = False) -> bool:
        """工具轮/阶段恢复位点判定（新图三种形态 + 迁移现场）。

        - ``next == ("tools",)``：批计划已固化、工具节点待回填；
        - ``next == ("agent_steps.after_model",)``：批规划器在途（模型已
          发出调用、规划未提交——崩溃恢复重入规划器，call 级回执保证
          恰好一次）；
        - ``batch_plan`` 在场：迁移现场（旧 pending_calls 映射；旧图
          ``next == ("tool_step",)`` 位点对新图不可见）；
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
        # 阶段恢复位点仅在协议版本确认时放宽（与旧图同语义）。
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
        planning_claim_baseline: Mapping[str, Any] | None = None,
        planning_claim_active: bool = False,
    ) -> LoopResult:
        """执行有界循环，返回 terminal 结果。

        Args:
            recovery: 保留参数（B02 ``RecoveryState`` 边界；循环不使用）。
            context: ContextAssembler 输出（由 Harness 经
                ``context_binding`` 组装传入）。
            allowed_tools: 本次运行允许模型调用的工具名集合（``None``=
                未接线不过滤）。
            resume_answer: 非 ``None`` 时从该 Run 的挂起 checkpoint 恢复；
                新现场经 ``Command(resume=answer)``，迁移现场经普通
                invoke——答案都由内核的模型前钩子统一消费。
            resume_answers: T3 批量答案（``[{id, answer}]``；与
                ``resume_answer`` **互斥**）。挂起现场被校验（数量/id 配对
                /上限）后渲染为单段文本喂下一模型步；校验失败 → 
                ``VALIDATION_ERROR`` 且**现场保持挂起**（同批可重试）。
        """
        if resume_answer is not None and resume_answers is not None:
            raise HarnessRuntimeError.from_error(
                code=ErrorCode.VALIDATION_ERROR,
                message="answer 与 answers 只能提供其一",
                run_id=run_id)
        runtime = self._runtime(context=context, allowed_tools=allowed_tools)
        config = self._config(run_id=run_id, thread_id=thread_id)
        scope = execution_scope(run_id=run_id, thread_id=thread_id,
                                actor_user_id=self._actor_user_id,
                                journal=self._tool_journal.namespace if self._tool_journal else None)
        kernel_ctx = self._kernel_context(runtime, run_id=run_id, thread_id=thread_id,
                                          resume_answer=resume_answer)
        self._adapter.kernel = kernel_ctx
        if restore_tool_round or restore_execution:
            try:
                snapshot = await self._graph.aget_state(dict(config))
            except Exception:
                raise HarnessRuntimeError.from_error(code=ErrorCode.CHECKPOINT_FAILURE,
                    message="执行现场不可读，不能恢复工具轮") from None
            if (resume_answer is not None or resume_answers is not None
                    or restore_tool_round and restore_execution):
                # P2-7（审核）：批量答案同样不得与工具轮恢复混用（否则
                # resume_answers 会被静默丢弃）。
                raise HarnessRuntimeError.from_error(code=ErrorCode.CHECKPOINT_FAILURE,
                    message="不能同时恢复交互和工具轮")
            snapshot = await self._migrate_legacy_site_if_needed(
                config, snapshot, run_id=run_id, expected_scope=scope)
            self._validate_tool_site(snapshot, scope, allow_stages=restore_execution and
                                     getattr(self._tool_journal, "stage_receipts", None) is not None)
            graph_input: Any = None
        elif resume_answer is None and resume_answers is None:
            graph_input = initial_agent_state(
                user_input=user_input,
                deadline_seconds=self._limits.wall_clock_deadline_seconds,
                max_tool_rounds=self._limits.max_tool_rounds,
                max_model_steps=self._limits.max_model_steps,
                planning_active=planning_active,
                planning_claim_baseline=planning_claim_baseline,
                planning_claim_active=planning_claim_active,
            )
            graph_input["execution_scope"] = scope
            if getattr(self._tool_journal, "stage_receipts", None) is not None:
                graph_input["stage_journal_version"] = STAGE_VERSION
            if self._execution_archive is not None:
                graph_input["execution_archive_version"] = 1
        else:
            migrated = await self._require_pending(
                config, run_id, expected_scope=scope)
            # T3：批量答案在**进入执行前**校验（数量/id 配对/上限/互斥）——
            # 失败即 VALIDATION_ERROR 且现场保持挂起（同批可重试）；通过后
            # 以渲染文本进入 Command(resume=...)，中间件与答案消费路径不变。
            resume_value: Any = resume_answer
            if resume_answers is not None:
                resume_value = self._resolve_batch_answers(
                    await self._safe_state(config), resume_answers, run_id=run_id)
                kernel_ctx.resume_answer = resume_value
            graph_input = None if migrated else Command(resume=resume_value)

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
            # CancelledError 也落 CANCELLED；用户裁定 2026-10-30 维持）。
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
