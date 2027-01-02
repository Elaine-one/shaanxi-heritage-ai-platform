# -*- coding: utf-8 -*-
"""持久化会话 Run 的创建、执行、交互、取消和恢复。

RunLifecycleStore 管理持久状态与执行租约，同一会话只允许一个在途 Run。
进程持有本地执行任务，各实例通过已持久化的状态读取进度、重放事件和传播取消。
释放租约时校验持有者的令牌，避免影响后来接管的执行。

等待用户的 Run 从已保存的交互检查点继续。执行进程退出后，可由授权入口
核对并恢复受支持的阶段；回执和检查点是接管依据。孤儿清理由部署方显式执行。
"""

from __future__ import annotations

import asyncio
import inspect
import logging
import uuid
from datetime import datetime
from functools import partial
from collections.abc import Mapping
from typing import Any, AsyncIterator

try:
    from langgraph.errors import NodeCancelledError
except ImportError:  # langgraph < 1.2：无该包装类型；兜底为永不抛出的空子类，
    # 使合并 except 元组合法（空元组会 TypeError）且永不命中
    class NodeCancelledError(Exception):
        pass
from langgraph.checkpoint.base import BaseCheckpointSaver
from langgraph.checkpoint.memory import InMemorySaver

from Agent.core.contracts import (
    ErrorCode,
    EventType,
    HarnessDependencies,
    RunStatus,
    RuntimeEvent,
    ThreadStatus,
    utc_now,
)
from Agent.threads import (
    MemoryRecoveryStore,
    MessageRole,
    RecoveryState,
    RecoveryStoreOwnershipError,
)
from Agent.threads.models import ThreadMetadata, TranscriptMessage
from Agent.core.contracts.immutable import freeze_immutable_value
from Agent.runtime.session.research_digest import build_research_digest

from Agent.runtime.session.context_binding import prepare_run_binding
from Agent.runtime.checkpointing.checkpoint import open_sqlite_checkpointer
from Agent.runtime.execution.interaction_batch import answer_hash, format_answers_for_model, question_specs
from Agent.runtime.presentation.transcript_output import persist_failure_notice, persist_visible_output
from Agent.runtime.execution.errors import HarnessRuntimeError, run_failure
from Agent.runtime.execution.events import RuntimeEventProjector
from Agent.core.contracts.completion import encode_completion, reconcile_completion
from ..loop import ControlledLoop
from Agent.runtime.models.model import RuntimeModel
from Agent.runtime.presentation.source_projection import emit_sources_event
from Agent.runtime.execution.run_lifecycle import (
    PersistedRun,
    RunLifecycleStore,
    ThreadCounters,
)
from Agent.runtime.execution.states import RunStateMachine
from Agent.runtime.tooling.tools import PermissionProvider, ToolExecutor
from Agent.runtime.execution.types import (
    RecoverySnapshot,
    ResumeInteractionCommand,
    RunHandle,
    RunSnapshot,
    StartRunCommand,
    interaction_expired,
)

__all__ = ["PersistentHeritageHarness"]

# 终态集合（RunStatus 枚举无 is_terminal 属性；终态判定用集合归属）。
_TERMINAL_STATUSES = frozenset({
    RunStatus.COMPLETED, RunStatus.FAILED, RunStatus.CANCELLED,
})

# 孤儿终态策略的统一审计摘要（不携带堆栈/内部正文）。
_ORPHAN_ERROR_MESSAGE = (
    "Run 因进程重启中断，已按安全策略落终态（未静默完成，不自动续跑）"
)
_HARNESS_TASK_CLOSE_TIMEOUT_SECONDS = 5.0
_HARNESS_CHECKPOINT_CLOSE_TIMEOUT_SECONDS = 5.0
_LOG = logging.getLogger(__name__)


class PersistentHeritageHarness:
    """Run 生命周期持久化的 Heritage Harness（生产装配入口见组合根）。"""

    def __init__(
        self,
        *,
        deps: HarnessDependencies,
        run_store: RunLifecycleStore,
        thread_repo,
        transcript_repo,
        recovery_store: MemoryRecoveryStore,
        model: RuntimeModel,
        executor: ToolExecutor,
        plan_repo: Any | None = None,
        permission_provider: PermissionProvider | None = None,
        checkpointer: BaseCheckpointSaver | None = None,
        checkpoint_db: str | None = None,
        expose_thinking: bool = False,
        tool_journal=None,
        execution_archive=None,
        retirement_ledger=None,
        report_lookup=None,
        report_open_lookup=None,
        summary_store=None,
        planning_store=None,
        planning_snapshot_provider=None,
        research_store=None,
        thread_deletion_store=None,
        report_store=None,
        spill_store=None,
        recordings_root=None,
        thread_deletion_deadline_seconds: float = 5.0,
    ) -> None:
        # fail-closed：模型输入组装与能力筛选是 Run 必经契约，
        # context_assembler/tool_catalog 缺失在构造期失败（不静默降级）。
        deps.require("context_assembler")
        deps.require("tool_catalog")
        self._deps = deps
        # 已查资料摘要提供者：store 由组合根通过构造函数显式传入。
        self._research_store = research_store
        self._research_digest_provider = (
            (lambda thread_id, actor_user_id: build_research_digest(
                self._research_store, thread_id, actor_user_id))
            if research_store is not None else None)
        self._run_store = run_store
        self._thread_repo = thread_repo
        self._transcript_repo = transcript_repo
        self._recovery_store = recovery_store
        self._model = model
        self._tool_journal = tool_journal
        self._execution_archive = execution_archive
        self._retirement_ledger = retirement_ledger
        self._report_lookup = report_lookup
        self._report_open_lookup = report_open_lookup
        self._summary_store = summary_store
        self._planning_store = planning_store
        # 规划工作空间的只读 owner 快照（thread_id, actor_user_id）→ 有界
        # mapping/None；只用于启动时预置 planning_has_revision（预算/状态
        # 展示），不含意图判断。
        self._planning_snapshot_provider = planning_snapshot_provider
        self._research_store = research_store
        self._thread_deletion_store = thread_deletion_store
        self._report_store = report_store
        # spill owner（内核结算 + read_spill + 删除/退休清理共用）。
        self._spill_store = spill_store
        # 运行期录制目录（按 Thread 清理；None=未接线）
        self._recordings_root = recordings_root
        # 计数能力探测——run_store 是持久化协议（生产/内存替身共用
        # 接口），能力按签名/方法存在性判定，缺失时跳过（不破坏替身）。
        self._store_supports_counters = (
            "counters" in inspect.signature(self._run_store.transition).parameters
            and callable(getattr(self._run_store, "thread_counters", None)))
        self._thread_deletion_deadline_seconds = thread_deletion_deadline_seconds
        # 思考通道投影开关（装配期从 AGENT_STREAM_THINKING 解析，
        # 默认 False=思考增量不产生任何事件）。
        self._expose_thinking = expose_thinking
        self._executor = executor
        self._plan_repo = plan_repo
        self._permission_provider = permission_provider
        # 执行现场 checkpointer：显式注入优先；否则按
        # checkpoint_db（SQLite 文件路径）在事件循环内惰性打开并缓存——
        # 同一 Run 的首次执行与 resume 共享同一实例。两者都未提供时退化
        # 为实例级 InMemorySaver（重启后现场丢失；仅测试/本地语义，不满足
        # 生产 durability，模块 docstring 的如实声明据此更新）。
        self._checkpointer: BaseCheckpointSaver | None = checkpointer
        self._owns_checkpointer = checkpointer is None
        self._closing = False
        self._close_task: asyncio.Task | None = None
        self._checkpoint_db: str | None = (
            checkpoint_db if checkpointer is None else None
        )
        self._checkpointer_lock = asyncio.Lock()
        self._projector = RuntimeEventProjector(deps.require("event_store"))
        # 进程内仅保留：活动 Task 句柄、cooperative 取消标志、终结标记。
        self._tasks: dict[str, asyncio.Task] = {}
        self._cancel_flags: dict[str, bool] = {}
        # 生成 Run 的入口快照：start 校验通过时刻的草稿状态，
        # runner 以快照做入口 CAS（进程内传递；重启孤儿 Run 落 FAILED
        # 不重执行，无需持久化）。
        self._generation_entry_snapshots: dict[str, str] = {}
        self._finalized: set[str] = set()

    async def aclose(self) -> None:
        """Stop local executions, then release only this harness's saver.

        A parked WAITING Run has no local task and remains resumable. Injected
        savers belong to the caller and are never closed here.
        """
        if self._close_task is not None:
            await asyncio.shield(self._close_task)
            return
        self._closing = True
        self._close_task = asyncio.create_task(self._aclose_impl())
        await asyncio.shield(self._close_task)

    def _ensure_open(self) -> None:
        if self._closing:
            raise RuntimeError("PersistentHeritageHarness is closing")

    async def _aclose_impl(self) -> None:
        first_error: BaseException | None = None
        active = tuple(task for task in self._tasks.values() if not task.done())
        for task in active:
            task.cancel()
        if active:
            _LOG.info("harness shutdown: waiting for %d active run task(s)", len(active))
            _, pending = await asyncio.wait(
                active, timeout=_HARNESS_TASK_CLOSE_TIMEOUT_SECONDS
            )
            if pending:
                _LOG.error("harness shutdown: %d run task(s) exceeded close deadline", len(pending))
                first_error = TimeoutError("active run tasks did not stop before shutdown deadline")
        saver = self._checkpointer
        if self._owns_checkpointer and saver is not None:
            conn = getattr(saver, "conn", None)
            close = getattr(conn, "close", None)
            if callable(close):
                _LOG.info("harness shutdown: closing owned checkpoint connection")
                close_task = asyncio.create_task(close())
                done, _ = await asyncio.wait(
                    {close_task}, timeout=_HARNESS_CHECKPOINT_CLOSE_TIMEOUT_SECONDS
                )
                if not done:
                    close_task.cancel()
                    _LOG.error("harness shutdown: checkpoint close exceeded deadline")
                    if first_error is None:
                        first_error = TimeoutError("checkpoint connection close timed out")
                else:
                    try:
                        close_task.result()
                    except BaseException as exc:  # keep later owners closable
                        _LOG.error("harness shutdown: checkpoint close failed (%s)", type(exc).__name__)
                        if first_error is None:
                            first_error = exc
        if first_error is not None:
            raise first_error

    # ── 内部：Thread / Run 读取与所有权 ─────────────────────────────────

    def _get_thread(self, thread_id: str, actor_user_id: str) -> ThreadMetadata:
        thread = self._thread_repo.get(thread_id)
        if thread is None:
            raise HarnessRuntimeError.from_error(
                code=ErrorCode.THREAD_NOT_FOUND,
                # message 固定文案：不回显请求标识原文
                message="会话不存在",
                details={"thread_id": thread_id},
            )
        if thread.user_id != actor_user_id:
            raise HarnessRuntimeError.from_error(
                code=ErrorCode.THREAD_FORBIDDEN,
                message="无权访问该会话",
                details={"thread_id": thread_id},
            )
        if thread.status is ThreadStatus.DELETED:
            raise HarnessRuntimeError.from_error(
                code=ErrorCode.THREAD_NOT_FOUND,
                message="会话已删除",
                details={"thread_id": thread_id},
            )
        return thread

    def _load_run(self, run_id: str) -> PersistedRun:
        run = self._run_store.get(run_id)
        if run is None:
            raise HarnessRuntimeError.from_error(
                code=ErrorCode.RUN_NOT_FOUND,
                # message 固定文案：不回显请求标识原文
                message="Run 不存在",
                details={"run_id": run_id},
            )
        return run

    def _snapshot(self, run: PersistedRun) -> RunSnapshot:
        return RunSnapshot(
            run_id=run.run_id,
            thread_id=run.thread_id,
            status=run.status,
            created_at=datetime.fromisoformat(run.created_at),
            updated_at=datetime.fromisoformat(run.updated_at),
            interaction=run.interaction,
            error_code=(
                ErrorCode(run.error_code) if run.error_code else None
            ),
            error_message=run.error_message,
            run_kind=run.run_kind,
        )

    # ── 内部：持久化状态推进（乐观并发） ────────────────────────────────

    def _transition(
        self,
        run_id: str,
        *,
        expected: RunStatus,
        target: RunStatus,
        **extra,
    ) -> PersistedRun:
        """经 Run 状态机验证后持久化推进（乐观并发）。

        expected 不匹配时读回现状：已 terminal → 幂等接受（跨实例 cancel 与
        本地 finalize 的竞态收敛于此）；否则属未预期并发，显式失败不静默。
        """
        RunStateMachine(expected).transition(target)  # 非法转换抛 InvalidTransitionError
        if self._run_store.transition(
            run_id, expected_status=expected, target_status=target, **extra
        ):
            return self._load_run(run_id)
        current = self._load_run(run_id)
        if current.is_terminal:
            return current  # 并发终结收敛：terminal 不可改写
        raise HarnessRuntimeError.from_error(
            code=ErrorCode.RUN_ALREADY_FINISHED,
            message=(
                f"Run 状态已并发变化（expected {expected.value}，"
                f"当前 {current.status.value}）"
            ),
            run_id=run_id,
        )

    def _cleanup_local(self, run_id: str) -> None:
        task = self._tasks.get(run_id)
        if task is not None and not task.done():
            return  # Finalization is not task completion: settle/release still belong to shutdown.
        self._tasks.pop(run_id, None)
        self._cancel_flags.pop(run_id, None)

    def _release_execution_lease(
        self, run_id: str, execution_token: str | None
    ) -> None:
        """释放本生命周期持有的执行租约（持有者唯一释放点；CAS 条件在
        store 层）。``execution_token`` 为 ``None`` 表示本路径未持有租约
        （如测试直接注入执行循环），无需释放。释放失败向上传播（不静默
        吞没），残留占用由显式孤儿回收策略清理。"""
        if execution_token is None:
            return
        self._run_store.release_execution_lease(run_id, execution_token)

    def _settle_task(self, run_id, execution_token):
        if self._deps.task_policy is None:
            return
        run = self._load_run(run_id)
        if run.execution_token != execution_token:
            return  # A stale worker cannot settle another execution attempt.
        if execution_token is None and run.status is not RunStatus.CANCELLED:
            return
        self._deps.task_policy.settle(run_id=run_id, actor_user_id=run.user_id,
            execution_token=execution_token, status=run.status.value, error_code=run.error_code)

    def _task_done_handler(self, task: asyncio.Task, *, run_id: str) -> None:
        """收集后台 Task 的未处理异常（兜底；不吞掉逃逸异常）。"""
        if self._tasks.get(run_id) is task:
            self._cleanup_local(run_id)
        if task.cancelled():
            return
        try:
            error = task.exception()
            if error is not None:
                _LOG.error("Run task escaped exception (%s)", type(error).__name__)
        except asyncio.CancelledError:
            return
        except Exception:  # noqa: BLE001
            # 逃逸异常已在 _execute_loop/_resume_loop 兜底归一化为终态；
            # 此处仅确保异常被取回，避免 'Task exception was never retrieved'。
            return

    # ── 内部：终结（唯一状态终结路径） ──────────────────────────────────

    def _touch_thread(self, thread_id: str) -> None:
        """best-effort 刷新 Thread ``updated_at``（历史列表排序提示）。

        ``updated_at`` 仅服务 GET /threads 的"最近活动"排序，是派生展示
        数据而非真相源（Run 状态与 Transcript 才是）；失败不得改写已成功
        推进的 Run 生命周期语义，故异常在此收敛（不向上传播）。
        """
        try:
            self._thread_repo.touch(thread_id)
        except Exception:  # noqa: BLE001 — 排序提示失败不阻断 Run 终结
            pass

    def _persist_failure_notice(self, run, error_code) -> None:
        """失败痕迹是用户可见事实；写通知失败不得改写已提交的终态。"""
        try:
            persist_failure_notice(
                transcript=self._transcript_repo, run=run,
                status=RunStatus.FAILED, error_code=error_code,
                events=self._deps.require("event_store"))
        except Exception as exc:  # noqa: BLE001 — 终态已提交，通知存储失败不能反向影响 Run
            _LOG.warning("失败通知写入失败(用户将看不到本次失败): run=%s code=%s err=%s",
                         getattr(run, "run_id", run), error_code, type(exc).__name__)

    def _finalize_run(
        self,
        run_id: str,
        status: RunStatus,
        *,
        content: str = "",
        error: HarnessRuntimeError | None = None,
        interaction=None,
        expected_execution_token: str | None = None,
        terminal_payload: dict | None = None,
        failure_notice: bool = True,
        pre_loop: bool = False,
        counters: "ThreadCounters | None" = None,
        budget_exhausted: bool = False,
    ) -> None:
        """唯一的状态终结路径（镜像 InMemory 语义）。

        - Thread 占用有两个维度：业务状态（nonterminal Run 占用）与执行
          租约（活动 task 占用）。本方法只推进业务状态：terminal 即不再
          以状态占用；``WAITING_FOR_USER`` 继续以状态占用。执行租约由
          执行 task 自身在 ``finally`` 释放（持有者唯一释放路径），不经
          本方法改写；
        - WAITING 的 pending interaction 随状态转换原子持久化；
        - terminal 时保存 Recovery State（仅 continuation 字段）并追加
          assistant Transcript（无损审计真相）。
        """
        if run_id in self._finalized:
            return  # 本地幂等（cancel 与 loop 并发推进收敛于此）
        run = self._load_run(run_id)
        if expected_execution_token is not None and run.execution_token != expected_execution_token:
            self._cleanup_local(run_id)
            return
        if run.status in _TERMINAL_STATUSES:
            if counters is not None:
                # 并发终结先行（如跨实例取消已把 Run 推到终态）：本路径携带
                # 的计数无法再经 transition 落库（store 协议计数与转换同事务、
                # terminal 不可改写）。显式记录未能归账的差额，不静默丢弃——
                # 取消方已按取消检查点前的部分计数结算，此处为收敛期间的残余。
                _LOG.warning(
                    "并发终结后计数无法结算（终态早退，差额未归账）: run=%s "
                    "model_steps=%s tool_rounds=%s interaction_rounds=%s question_count=%s",
                    run_id, counters.model_steps, counters.tool_rounds,
                    counters.interaction_rounds, counters.question_count)
            persist_visible_output(transcript=self._transcript_repo, events=self._deps.require("event_store"),
                run=run, status=run.status, content=content)
            if run.status is RunStatus.FAILED and failure_notice:
                self._persist_failure_notice(run, run.error_code)
            self._finalized.add(run_id)
            self._cleanup_local(run_id)
            return  # 已被并发取消/终结：terminal 不可改写

        output_saved = False
        output_failed = False
        if status is RunStatus.COMPLETED:
            try:
                persist_visible_output(
                    transcript=self._transcript_repo, events=self._deps.require("event_store"),
                    run=run, status=status, content=content,
                )
                output_saved = True
            except Exception:  # noqa: BLE001 — storage failure cannot become success
                output_failed = True
                status = RunStatus.FAILED
                error = HarnessRuntimeError.from_error(
                    code=ErrorCode.TOOL_ERROR,
                    message="回复保存失败，原始执行记录已保留",
                    details={"reason": "output_persistence_failed"}, run_id=run_id,
                )

        extra: dict = {}
        if expected_execution_token is not None:
            extra["execution_token"] = expected_execution_token
        if error is not None:
            extra["error_code"] = error.code.value
            extra["error_message"] = error.error.message
        if status is RunStatus.WAITING_FOR_USER and interaction is not None:
            extra["pending_interaction"] = interaction
        elif status in _TERMINAL_STATUSES:
            # 终态不得继续持有可恢复的 pending interaction；否则已取消/
            # 已结束的交互仍会被 find_by_interaction 命中并卡住旧卡。
            extra["pending_interaction"] = None
        if status is RunStatus.COMPLETED:
            extra["completion_event"] = encode_completion(terminal_payload)

        # 终态在同一 MySQL 事务内结算 Thread 计数（waiting 不结算——
        # 挂起→恢复不得重复累加；调用方对 WAITING 一律传 None 再由此处兜底）。
        if status is RunStatus.WAITING_FOR_USER or not self._store_supports_counters:
            counters = None
        if counters is not None:
            extra["counters"] = counters
        current = self._transition(
            run_id, expected=run.status, target=status, **extra
        )
        if current.status is not status:
            # 并发收敛（如跨实例 cancel 先行）：不写 Recovery/Transcript。
            self._finalized.add(run_id)
            self._cleanup_local(run_id)
            return

        if status is RunStatus.WAITING_FOR_USER and interaction is not None:
            # pending interaction 已随状态转换原子持久化：此刻才投影
            # interaction_request（事件顺序契约 = 持久化 → 事件）。持久化
            # 失败/并发收敛路径不会产生该事件，前端等待态不会早于可恢复
            # 的交互现场。投影失败不回滚已提交的 WAITING 状态（WAITING→
            # FAILED 非法转换）：客户端经 active-run 读取重建等待态，
            # 与 _persist_failure_notice 同一"已提交事实不受投影失败影响"
            # 语义。
            try:
                self._projector.emit(
                    run_id=run_id, thread_id=run.thread_id,
                    type=EventType.INTERACTION_REQUEST,
                    payload={
                        "interaction_id": interaction.interaction_id,
                        "prompt": interaction.prompt,
                        "options": list(interaction.options),
                        "multi_select": interaction.multi_select,
                        "allow_free_text": interaction.allow_free_text,
                        "field": getattr(interaction, "field", "") or "",
                        # 多题卡渲染载荷（空=单题，前端走旧卡）。
                        "questions": [
                            dict(item) for item in
                            (getattr(interaction, "questions", ()) or ())
                        ],
                    },
                )
            except Exception as exc:  # noqa: BLE001 — 交互已持久化，投影失败不反向影响 Run
                _LOG.warning("interaction_request 投影失败(交互已持久化): "
                             "run=%s err=%s", run_id, type(exc).__name__)

        self._finalized.add(run_id)
        self._cleanup_local(run_id)
        # 状态推进成功即刷新 Thread 活动时间（WAITING/terminal 全覆盖）。
        self._touch_thread(run.thread_id)

        if status is RunStatus.FAILED and error is not None:
            # 终态已提交，只有成功推进状态的执行者能发布失败；事件存储按 Run 去重。
            try:
                self._projector.emit_error(run_id, run.thread_id, error, pre_loop=pre_loop)
            except Exception as exc:
                _LOG.warning("Failure projection deferred run=%s type=%s", run_id, type(exc).__name__)
        if not output_saved and not output_failed:
            persist_visible_output(
                transcript=self._transcript_repo, events=self._deps.require("event_store"),
                run=run, status=status, content=content,
            )
        if status is RunStatus.FAILED and failure_notice:
            self._persist_failure_notice(
                run, error.code.value if error is not None else None)
        if status is RunStatus.COMPLETED:
            try:
                reconcile_completion(self._projector, current)
            except HarnessRuntimeError as projection_error:
                if projection_error.error.details.get("reason") != "completion_projection_failed":
                    raise
                # State and repair intent are already committed. Reconnect repairs.

        if status is RunStatus.WAITING_FOR_USER:
            # 挂起时把模型的提问落 Transcript（assistant）。
            # 问-答对进入对话流（前端刷新后由 Transcript 承载已答历史），
            # 并使 resume 后的下一模型步经上下文窗口看到「自己问了什么」。
            # 同 Run 多次挂起各自成行（message_id 带 uuid 后缀防撞）。
            if interaction is not None:
                self._transcript_repo.append(
                    TranscriptMessage(
                        message_id=(
                            f"msg-{run_id}-p-{uuid.uuid4().hex[:8]}"
                        ),
                        thread_id=run.thread_id,
                        sequence=len(self._transcript_repo.list_messages(
                            run.thread_id
                        )) + 1,
                        role=MessageRole.ASSISTANT,
                        content=interaction.prompt,
                        run_id=run_id,
                        provenance={"kind": "interaction_question",
                                    "interaction_id": interaction.interaction_id,
                                    "prompt": interaction.prompt,
                                    "options": list(interaction.options),
                                    "questions": [
                                        dict(item) for item in
                                        (getattr(interaction, "questions", ()) or ())
                                    ],
                                    "multi_select": interaction.multi_select,
                                    "allow_free_text": interaction.allow_free_text},
                    )
                )
            return  # pending interaction 继续占用线程

        # terminal：保存 Recovery State（仅 continuation 字段，不含完整 Transcript）。
        # 普通对话预算耗尽不等于规划未完成；仅保存已经判定的规划交付结果。
        completion = terminal_payload or {}
        planning_incomplete = (status is RunStatus.COMPLETED
                               and completion.get("business_outcome") == "incomplete"
                               and not completion.get("operation_id"))
        recovery_state = RecoveryState(
            thread_id=run.thread_id,
            checkpoint_version=f"mysql-{run_id}",
            recent_message_window=[
                m.message_id
                for m in self._transcript_repo.list_messages(run.thread_id)
            ][-8:],
            pending_interaction_id=None,
            run_coordination={"run_id": run_id, "status": status.value,
                              "budget_exhausted": bool(budget_exhausted),
                              "planning_incomplete": planning_incomplete,
                              # 内核显式恢复契约（无契约的旧终端不带此键）
                              **({"resume_kind": completion["resume_kind"]}
                                 if completion.get("resume_kind") else {})},
        )
        self._recovery_store.save(run.thread_id, recovery_state)

    # ── 内部：执行循环 ──────────────────────────────────────────────────

    def _persistent_cancelled(self, run_id: str, execution_token=None) -> bool:
        """从持久化 owner 回读 Run 是否已被（可能来自另一实例的）取消。"""
        try:
            run = self._run_store.get(run_id)
        except Exception as exc:  # noqa: BLE001 — 不静默吞没：见下
            # 取消状态不可验证时不得当作"未取消"继续执行（否则跨实例取消
            # 可能被错过并继续投影成功语义）；归一化为 FAILED 终态并留
            # 审计事件，调用方可重试。
            raise HarnessRuntimeError.from_error(
                code=ErrorCode.TOOL_ERROR,
                message="取消状态检查失败：持久化 Run owner 暂不可达",
                run_id=run_id,
            ) from exc
        if execution_token is not None:
            return run is None or run.execution_token != execution_token or run.status is not RunStatus.RUNNING
        return run is not None and run.status is RunStatus.CANCELLED

    async def _runtime_checkpointer(self) -> BaseCheckpointSaver:
        """解析执行现场 checkpointer（惰性单例；必须在事件循环内调用）。

        - 组合根显式注入（生产：SQLite durable saver）时直接复用；
        - 注入 ``checkpoint_db`` 时首次调用打开 SQLite 文件并缓存——打开
          失败向上抛（Run 落 FAILED，不静默退化内存）；
        - 两者皆无时退化为实例级 InMemorySaver（既有内存语义）。
        """
        self._ensure_open()
        if self._checkpointer is not None:
            return self._checkpointer
        async with self._checkpointer_lock:
            self._ensure_open()
            if self._checkpointer is None:
                if self._checkpoint_db is None:
                    self._checkpointer = InMemorySaver()
                else:
                    self._checkpointer = await open_sqlite_checkpointer(
                        self._checkpoint_db
                    )
        return self._checkpointer

    def _planning_context_seeded(self, run, execution_context, recovery) -> bool:
        """Whether the Run starts in the planning budget tier.

        Only explicit/resumable signals seed the tier: an explicit UI
        ``planning_continue`` request context or resuming an interrupted
        planning run. Fresh natural-language requests need no intent
        classification at all: the model enters planning by calling the
        planning skill/tools, which switches the budget tier in the
        tool-round settlement.
        """
        context = dict(execution_context or {})
        if context.get("planning_continue"):
            return True
        if recovery is not None:
            previous = recovery.run_coordination or {}
            if (previous.get("planning_incomplete")
                    or previous.get("resume_kind") in {"planning_budget", "planning_continue"}):
                return True
        return False

    def _planning_snapshot(self, run) -> Mapping[str, Any]:
        """只读取一次工作稿状态和本轮用户输入的规划参照。"""
        if self._planning_snapshot_provider is None:
            return {}
        try:
            snapshot = self._planning_snapshot_provider(run.thread_id, run.user_id)
        except Exception as exc:
            _LOG.warning("planning snapshot unavailable thread=%s type=%s",
                         run.thread_id, type(exc).__name__)
            return {}
        return snapshot if isinstance(snapshot, Mapping) else {}

    def _make_loop(
        self, run: PersistedRun, *, checkpointer: BaseCheckpointSaver,
        execution_context: Any | None = None
    ) -> ControlledLoop:
        run_id = run.run_id

        def _is_cancelled() -> bool:
            # 1) 本地 cooperative 标志（同实例 cancel_run 置位，零开销）；
            if self._cancel_flags.get(run_id, False):
                return True
            # 2) 跨实例取消传播：回读持久化 owner——另一实例已把 Run 行落
            #    为 CANCELLED 时，执行实例必须在最近检查点停止。
            #    模型/工具等待期的 0.2s 级轮询由 model_provider 侧节流，
            #    循环检查点仍即时回读，保证取消及时收敛。
            return self._persistent_cancelled(run_id, (execution_context or {}).get("_run_execution_token"))

        return ControlledLoop(
            model=self._model,
            executor=self._executor,
            projector=self._projector,
            limits=self._deps.require("limits"),
            is_cancelled=_is_cancelled,
            actor_user_id=run.user_id,
            checkpointer=checkpointer,
            execution_context=execution_context,
            expose_thinking=self._expose_thinking,
            task_policy=self._deps.task_policy,
            tool_journal=self._tool_journal,
            execution_archive=self._execution_archive,
            spill_store=self._spill_store,
            tool_catalog=self._deps.require("tool_catalog"),
            research_digest_provider=self._research_digest_provider,
            defer_terminal=True,
        )

    async def _prepare_binding(
        self, *, thread_id: str, actor_user_id: str, user_input: str,
        scope=None,
    ) -> tuple[Any, tuple[str, ...], tuple]:
        """模型调用前组织上下文、知识证据与允许工具集。"""
        return await prepare_run_binding(
            deps=self._deps, transcript_repo=self._transcript_repo,
            plan_repo=self._plan_repo, permission_provider=self._permission_provider,
            model=self._model, thread_id=thread_id,
            actor_user_id=actor_user_id, user_input=user_input,
            scope=scope,
        )

    async def _crash_thread_counters(
        self, run_id: str, thread_id: str, loop: "ControlledLoop | None",
    ) -> "ThreadCounters | None":
        """异常/取消终结路径的 Thread 计数结算来源（读不到显式记录，不伪装 0）。

        正常路径的计数来自 ``LoopResult``；异常/取消/预检失败路径没有
        result——本方法从 loop 的 checkpoint 现场安全读取已消耗计数。执行
        循环未启动（预装配失败）或现场不可读时返回 ``None`` 并记审计日志：
        该 Run 的消耗无法归账（跨 Thread 上限据此按不可得处理，不伪造 0
        掩盖漏结算）。WAITING 终结不经此处（挂起→恢复不得重复累加，
        ``_finalize_run`` 对 WAITING 一律强制 ``counters=None``）。
        """
        if loop is None:
            _LOG.warning(
                "异常终结无法结算 Thread 计数（执行循环未启动，本 Run 消耗不可归账）: run=%s",
                run_id)
            return None
        try:
            raw = await loop.crash_counters(run_id=run_id, thread_id=thread_id)
        except BaseException as exc:  # noqa: BLE001 — 取消/关闭期间读现场不得阻断终结
            _LOG.warning(
                "异常终结无法结算 Thread 计数（执行现场读取失败 %s）: run=%s",
                type(exc).__name__, run_id)
            return None
        if not raw:
            _LOG.warning(
                "异常终结无法结算 Thread 计数（执行现场不可读，本 Run 消耗不可归账）: run=%s",
                run_id)
            return None
        try:
            return ThreadCounters(
                model_steps=int(raw.get("model_steps", 0)),
                tool_rounds=int(raw.get("tool_rounds", 0)),
                interaction_rounds=int(raw.get("interaction_count", 0)),
                question_count=int(raw.get("question_count", 0)))
        except (TypeError, ValueError) as exc:
            # 损坏现场携带负值/非法值：显式拒绝整批结算（不伪装 0、不钳制
            # 掩盖），warning 留痕；计数非法绝不阻断终结。
            _LOG.warning(
                "异常终结计数结算被拒绝（现场计数非法，不伪装 0）: run=%s err=%s",
                run_id, exc)
            return None

    async def _cancel_counters(self, run: PersistedRun) -> "ThreadCounters | None":
        """取消路径的计数结算来源：从 checkpoint 现场读已消耗计数。

        WAITING 停放按契约不结算（挂起→恢复不得重复累加），而取消是终态、
        该 Run 不会再恢复——此刻不结算即永久丢失停放前已消耗的步数。
        跨实例执行中取消读到的是取消检查点前的部分计数；原执行循环收敛后
        经 ``_finalize_run`` 终态早退显式记录未能归账的差额（不会双结算）。
        checkpoint/loop 不可用时返回 None（显式记录），不阻断取消。
        """
        try:
            loop = self._make_loop(run, checkpointer=await self._runtime_checkpointer())
        except Exception as exc:  # noqa: BLE001 — 取消不得因计数读取失败而阻断
            _LOG.warning(
                "取消路径无法结算 Thread 计数（计数读取器构建失败 %s）: run=%s",
                type(exc).__name__, run.run_id)
            return None
        return await self._crash_thread_counters(run.run_id, run.thread_id, loop)

    async def _execute_loop(
        self, run_id: str, user_input: str, *, execution_token: str | None,
        execution_context: Any | None = None,
        resume_answer: str | None = None,
        resume_answers: "tuple[Mapping[str, Any], ...] | None" = None,
        restore_tool_round=False, execution_site=None,
        restore_execution=False,
        external_lease=False,
    ) -> None:
        run = self._load_run(run_id)
        execution_context = {**dict(execution_context or {}), "_run_execution_token": execution_token}
        # 异常路径的计数结算来源（None=循环未启动，消耗不可归账）。
        loop: ControlledLoop | None = None
        try:
            # UI 报告动作由服务端在首个模型步之前直接建操作——
            # 不靠前端注入"保存"文字，也不靠模型迟到激活。运行时只调用
            # 注入的 TaskPolicy 协议，不识别领域工具或服务名。
            scope = execution_context.get("scope")
            if (restore_tool_round or restore_execution or resume_answer is not None
                    or resume_answers is not None):
                # 只从原始委托恢复选择。续答和恢复请求都不能放宽工具权限。
                original, = self._transcript_repo.get_messages_by_ids(
                    run.thread_id, [f"msg-{run_id}-u"])
                if original.run_id != run_id or original.role != MessageRole.USER:
                    raise HarnessRuntimeError.from_error(
                        code=ErrorCode.INVALID_RESUME, message="运行委托不匹配")
                scope = (original.provenance or {}).get("scope")
            action = execution_context.get("report_action")
            if scope is not None and (action or execution_context.get("planning_continue")):
                raise HarnessRuntimeError.from_error(
                    code=ErrorCode.VALIDATION_ERROR, message="委托范围与工作流动作冲突")
            if action and resume_answer is None and not (restore_tool_round or restore_execution):
                if self._deps.task_policy is None:
                    raise HarnessRuntimeError.from_error(
                        code=ErrorCode.PLANNING_CAPABILITY_UNAVAILABLE,
                        message="报告功能未配置", retryable=True)
                self._deps.task_policy.activate_run(run_id=run_id, thread_id=run.thread_id,
                    actor_user_id=run.user_id, execution_token=execution_token,
                    execution_context=execution_context)
            # resume/恢复准入已换发新执行令牌:同 Run 的 open 报告操作须重绑,
            # 否则保存被令牌围栏拒绝。fresh start 刚激活的操作已是当前令牌,
            # 无需额外事务,故只在恢复路径重绑。
            if (self._deps.task_policy is not None and execution_token
                    and (resume_answer is not None or resume_answers is not None
                         or restore_tool_round or restore_execution)):
                rebind = getattr(self._deps.task_policy, "rebind_open_operations", None)
                if callable(rebind):
                    rebind(run_id=run_id, thread_id=run.thread_id,
                           actor_user_id=run.user_id, execution_token=execution_token)
            recovery = (self._recovery_store.load(run.thread_id)
                        if scope is None and resume_answer is None
                        and not (restore_tool_round or restore_execution) else None)
            context, allowed_tools, knowledge_evidence = await self._prepare_binding(
                scope=scope,
                thread_id=run.thread_id, actor_user_id=run.user_id, user_input=user_input)
            # 组装全部成功后投影来源引用（evidence 为空不投影；
            # emit 失败沿既有异常路径 FAILED，不吞）。
            emit_sources_event(
                self._projector,
                run_id=run_id,
                thread_id=run.thread_id,
                evidence=knowledge_evidence,
            )
            snapshot = self._planning_snapshot(run) if scope is None else {}
            planning_has_revision = bool(snapshot.get("revision_id"))
            execution_context["_time_anchor"] = snapshot.get("time_anchor")
            loop = self._make_loop(
                run, checkpointer=await self._runtime_checkpointer(),
                execution_context=execution_context,
            )
            result = await loop.run(
                run_id=run_id,
                thread_id=run.thread_id,
                user_input=user_input,
                recovery=recovery,
                context=context,
                allowed_tools=allowed_tools,
                planning_active=(scope is None and resume_answer is None and not (restore_tool_round or restore_execution)
                                 and self._planning_context_seeded(run, execution_context,
                                                                   recovery)),
                planning_has_revision=planning_has_revision,
                resume_answer=resume_answer, resume_answers=resume_answers,
                restore_tool_round=restore_tool_round,
                restore_execution=restore_execution,
                execution_site=execution_site,
            )
            self._finalize_run(
                run_id,
                result.status,
                content=result.content,
                error=result.error,
                interaction=result.interaction,
                expected_execution_token=execution_token,
                terminal_payload=result.terminal_payload,
                budget_exhausted=bool(getattr(result, "budget_exhausted", False)),
                # 单次交互可以包含多道题，分别结算轮数和题数。
                counters=ThreadCounters(
                    model_steps=int(result.model_steps or 0),
                    tool_rounds=int(result.tool_rounds or 0),
                    interaction_rounds=int(result.interaction_count or 0),
                    question_count=int(getattr(result, "question_count", 0) or 0)),
            )
        except (asyncio.CancelledError, NodeCancelledError):
            # NodeCancelledError：langgraph 1.2 对节点内 CancelledError 的包装。
            # 异常终结同样结算 Thread 计数（从 checkpoint 现场读，读不到显式
            # 记录）——否则反复异常终结的 Run 可绕过跨 Thread 累计上限。
            self._finalize_run(
                run_id, RunStatus.CANCELLED, expected_execution_token=execution_token,
                error=HarnessRuntimeError.from_error(
                    code=ErrorCode.RUN_CANCELLED,
                    message="Run 已被取消（cooperative）",
                    run_id=run_id,
                ),
                counters=await self._crash_thread_counters(run_id, run.thread_id, loop),
            )
        except Exception as exc:
            self._finalize_run(
                run_id, RunStatus.FAILED, expected_execution_token=execution_token,
                error=run_failure(exc, run_id), pre_loop=loop is None,
                counters=await self._crash_thread_counters(run_id, run.thread_id, loop),
            )
        finally:
            # 执行租约释放（持有者唯一释放点）：task 生命周期的全部出口
            # （完成/失败/取消/跨实例取消收敛/异常）都必须释放自己持有的
            # 占用——同 Thread 新 Run 只能在本 task 真正收敛后启动。
            if not external_lease:
                try:
                    self._settle_task(run_id, execution_token)
                finally:
                    self._release_execution_lease(run_id, execution_token)

    async def _resume_loop(
        self, run_id: str, answer: str, *, execution_token: str | None,
        execution_context: Any | None = None,
        answers: "tuple[Mapping[str, Any], ...] | None" = None,
    ) -> None:
        await self._execute_loop(run_id, answer, execution_token=execution_token,
            execution_context=execution_context,
            # 批量形态：answer 为渲染文本（Transcript 摘要），answers 为
            # 配对载荷（门面据此校验并渲染下一模型步输入）。
            resume_answer=None if answers is not None else answer,
            resume_answers=answers)

    def _spawn(self, run_id: str, coro) -> None:
        self._ensure_open()
        task = asyncio.create_task(coro)
        self._tasks[run_id] = task
        self._cancel_flags[run_id] = False
        task.add_done_callback(partial(self._task_done_handler, run_id=run_id))

    # ── 公开协议（HeritageHarness） ─────────────────────────────────────

    async def recover_run(self, run_id: str, actor_user_id: str, execution_context=None) -> RunHandle:
        """Owner-triggered takeover of a durable tool boundary, never a new Run."""
        self._ensure_open()
        run = self._load_run(run_id)
        if run.user_id != actor_user_id:
            raise HarnessRuntimeError.from_error(code=ErrorCode.THREAD_FORBIDDEN, message="无权操作该Run")
        self._get_thread(run.thread_id, actor_user_id)
        if (run.status is not RunStatus.RUNNING or run.run_kind is not None
                or not getattr(self._tool_journal, "durable", False)):
            raise HarnessRuntimeError.from_error(code=ErrorCode.INVALID_RESUME, message="当前处理不能从持久工具轮恢复")
        task = self._tasks.get(run_id)
        if task is not None and not task.done():
            raise HarnessRuntimeError.from_error(code=ErrorCode.THREAD_BUSY, message="该处理仍由本实例执行")
        admission = asyncio.get_running_loop().create_future()
        # Admission remains owned by the harness if the HTTP caller disconnects.
        admission.add_done_callback(lambda value: None if value.cancelled() else value.exception())
        context = freeze_immutable_value(execution_context or {})
        self._spawn(run_id, self._recover_execution(run_id, actor_user_id, admission, context))
        task = self._tasks[run_id]
        def completed(value):
            if not admission.done():
                admission.set_exception(HarnessRuntimeError.from_error(
                    code=ErrorCode.RUN_CANCELLED, message="恢复接管已停止"))
        task.add_done_callback(completed)
        return await asyncio.shield(admission)

    async def _recover_execution(self, run_id, actor, admission, execution_context=None):
        token = None
        try:
            async with self._tool_journal.execution_guard(run_id) as site:
                try:
                    run = self._load_run(run_id)
                    self._get_thread(run.thread_id, actor)
                    if run.user_id != actor or run.status is not RunStatus.RUNNING or run.run_kind is not None:
                        raise HarnessRuntimeError.from_error(code=ErrorCode.INVALID_RESUME, message="Run状态已变化，未接管")
                    checkpointer = await self._runtime_checkpointer()
                    inspector = self._make_loop(run, checkpointer=checkpointer)
                    point = await inspector.inspect_recovery_site(run_id=run_id, thread_id=run.thread_id,
                                                                 execution_site=site, recover_execution=True)
                    self._ensure_open()
                    if self._cancel_flags.get(run_id):
                        raise HarnessRuntimeError.from_error(code=ErrorCode.RUN_CANCELLED, message="恢复接管已取消")
                    proposed = uuid.uuid4().hex
                    if not self._run_store.acquire_recovery(run_id, actor_user_id=actor,
                            expected_token=run.execution_token, execution_token=proposed):
                        raise HarnessRuntimeError.from_error(code=ErrorCode.INVALID_RESUME, message="Run状态已并发变化，未接管")
                    token = proposed
                    admission.set_result(RunHandle(run_id=run_id, thread_id=run.thread_id, status=RunStatus.RUNNING))
                    self._projector.emit(run_id=run_id, thread_id=run.thread_id, type=EventType.PROGRESS,
                        payload={"message": "正在恢复处理", "stage": "execution_recovered"})
                    await self._execute_loop(run_id, point.get("initial_user_input", point["user_input"]),
                        execution_token=token, execution_context=execution_context,
                        restore_execution=True, execution_site=site, external_lease=True)
                except (asyncio.CancelledError, NodeCancelledError):
                    if token is not None:
                        self._finalize_run(run_id, RunStatus.CANCELLED, expected_execution_token=token,
                            error=HarnessRuntimeError.from_error(code=ErrorCode.RUN_CANCELLED, message="恢复处理已取消"))
                    raise
                except Exception as error:
                    if token is not None:
                        normalized = error if isinstance(error, HarnessRuntimeError) else HarnessRuntimeError.from_error(
                            code=ErrorCode.CHECKPOINT_FAILURE, message="恢复处理失败，执行记录已保留")
                        self._finalize_run(run_id, RunStatus.FAILED, error=normalized, expected_execution_token=token)
                    raise
                finally:
                    if token is not None:
                        try:
                            self._settle_task(run_id, token)
                        finally:
                            self._release_execution_lease(run_id, token)
        except (asyncio.CancelledError, NodeCancelledError):
            if not admission.done():
                admission.set_exception(HarnessRuntimeError.from_error(code=ErrorCode.RUN_CANCELLED, message="恢复接管已取消"))
        except HarnessRuntimeError as error:
            reason = (error.error.details or {}).get("reason")
            if reason == "execution_site_busy":
                error = HarnessRuntimeError.from_error(code=ErrorCode.THREAD_BUSY, message="原执行者仍在处理，未接管")
            elif reason == "unsupported_recovery_stage":
                error = HarnessRuntimeError.from_error(code=ErrorCode.INVALID_RESUME, message="当前阶段不能安全恢复，未重新执行")
            if not admission.done():
                admission.set_exception(error)
            else:
                _LOG.error("Run recovery failed after admission (%s)", error.code.value)
        except Exception as error:
            if not admission.done():
                admission.set_exception(HarnessRuntimeError.from_error(code=ErrorCode.CHECKPOINT_FAILURE,
                    message="恢复接管失败，原执行记录已保留"))
            _LOG.error("Run recovery failed (%s)", type(error).__name__)
        finally:
            if token is None:
                # Cancellation may win while preflight holds the site. Its caller
                # cannot release a live lock; after leaving it, prove abandonment again.
                await self._release_cancelled_site(self._load_run(run_id))
            self._cleanup_local(run_id)

    def _enforce_thread_counters(self, thread_id: str) -> None:
        """跨 Thread 上限拦截：任一超限拒绝新 Run，给可执行文案。

        ``AGENT_THREAD_MAX_*`` 全 0 = 不启用（零查询开销：先看配置）。
        错误文案各自指明对应上限键与开新会话指引。
        """
        limits = self._deps.require("limits")
        ceilings = (
            ("model_steps", getattr(limits, "thread_max_model_steps", 0),
             "模型步数", "AGENT_THREAD_MAX_MODEL_STEPS"),
            ("tool_rounds", getattr(limits, "thread_max_tool_rounds", 0),
             "工具轮数", "AGENT_THREAD_MAX_TOOL_ROUNDS"),
            ("interaction_rounds", getattr(limits, "thread_max_interaction_rounds", 0),
             "问答轮数", "AGENT_THREAD_MAX_INTERACTION_ROUNDS"),
            ("question_count", getattr(limits, "thread_max_questions", 0),
             "提问数", "AGENT_THREAD_MAX_QUESTIONS"),
        )
        if not any(ceiling > 0 for _field, ceiling, _label, _key in ceilings):
            return  # 全 0：不启用（不查库）
        reader = getattr(self._run_store, "thread_counters", None)
        if not callable(reader):
            return  # 内存/替身 store 无持久计数（不启用跨 Thread 上限）
        counters = reader(thread_id)
        if counters is None:
            return
        for field, ceiling, label, key in ceilings:
            if ceiling > 0 and int(getattr(counters, field)) >= ceiling:
                raise HarnessRuntimeError.from_error(
                    code=ErrorCode.RUN_LIMIT_EXCEEDED,
                    # 内部计数名（模型步数/问答轮数）
                    # 不进用户文案，label 移入 details 供诊断。
                    message=("这个账号在本会话的累计处理量已达上限。"
                             "请新开一个会话继续；新会话的计数从零开始。"),
                    details={"limit_key": key, "label": label, "limit": ceiling,
                             "current": int(getattr(counters, field)),
                             "thread_id": thread_id},
                )

    async def start_run(self, command: StartRunCommand) -> RunHandle:
        """创建 canonical Run；校验 ownership、持久化 Run 行、占线程、启动循环。

        同 Thread 单 nonterminal Run 守卫由 ``create_if_thread_free`` 在一个
        数据库事务内承担（跨进程/跨实例并发同样被串行化；谓词含执行租约
        ——原执行 task 未收敛的已取消 Run 同样不放行）。执行租约与 Run 行
        原子写入；无 task 启动的失败路径显式释放自己的租约。
        """
        self._get_thread(command.thread_id, command.actor_user_id)
        run_id = command.resolve_run_id()
        if command.request_id is not None:
            existing = self._run_store.get(run_id)
            if existing is not None:
                return command.existing_handle(existing, existing.status, self._transcript_repo)
        # 跨 Thread 持久计数上限（新 Run 创建时拦截；四键全 0=不启用）。
        # 判定顺序：单 Run 上限先判（由 loop 内既有步数/轮数检查承担），
        # 跨 Thread 在此判——同时超限时先命中的是本处（Run 尚未创建）。
        self._enforce_thread_counters(command.thread_id)

        execution_token = uuid.uuid4().hex
        now = utc_now().isoformat()
        record = PersistedRun(
            run_id=run_id,
            thread_id=command.thread_id,
            user_id=command.actor_user_id,
            status=RunStatus.QUEUED,
            created_at=now,
            updated_at=now,
            execution_token=execution_token,
        )
        busy = self._run_store.create_if_thread_free(record)
        if busy is not None:
            if command.request_id is not None and busy.run_id == run_id:
                return command.existing_handle(busy, busy.status, self._transcript_repo)
            raise HarnessRuntimeError.from_error(
                code=ErrorCode.THREAD_BUSY,
                # message 固定文案：不回显请求标识原文；占用 Run 经
                # details.active_run_id（服务端生成标识）传递
                message="对话正被另一个运行占用",
                details={
                    "thread_id": command.thread_id,
                    "active_run_id": busy.run_id,
                },
            )
        try:
            run = self._transition(
                record.run_id, expected=RunStatus.QUEUED,
                target=RunStatus.RUNNING,
            )
        except Exception:
            # 执行循环未启动：显式释放本 Run 持有的租约，不遗留占用。
            self._release_execution_lease(run_id, execution_token)
            raise
        if run.status is not RunStatus.RUNNING:
            # 创建窗口内被并发取消（terminal）：不启动执行循环；执行租约
            # 由本路径显式释放（无 task finally 承担释放）。
            self._release_execution_lease(run_id, execution_token)
            return RunHandle(
                run_id=run_id, thread_id=command.thread_id,
                status=run.status,
            )

        # 模型调用前追加当前 user message 到 Transcript。
        try:
            self._transcript_repo.append(
                TranscriptMessage(
                    message_id=f"msg-{run_id}-u",
                    thread_id=command.thread_id,
                    sequence=len(self._transcript_repo.list_messages(
                        command.thread_id
                    )) + 1,
                    role=MessageRole.USER,
                    content=command.user_input,
                    run_id=run_id,
                    provenance=command.submission_provenance(),
                )
            )
        except Exception:
            # Transcript 失败：Run 不得滞留 running 无执行者——安全终态后抛出。
            self._finalize_run(
                run_id, RunStatus.FAILED,
                error=HarnessRuntimeError.from_error(
                    code=ErrorCode.TOOL_ERROR,
                    message="Transcript 写入失败，Run 未启动执行",
                    run_id=run_id,
                ),
            )
            # 执行循环未启动：显式释放租约（finalize 只推进业务状态）。
            self._release_execution_lease(run_id, execution_token)
            raise

        # 用户消息已入 Transcript：刷新 Thread 活动时间（新 Run + 用户消息）。
        self._touch_thread(command.thread_id)

        self._spawn(
            run_id,
            self._execute_loop(
                run_id, command.user_input,
                execution_token=execution_token,
                execution_context={**dict(command.execution_context or {}), "_evidence_at": now},
            ),
        )
        return RunHandle(
            run_id=run_id, thread_id=command.thread_id,
            status=RunStatus.RUNNING,
        )

    async def find_active_run(self, thread_id: str) -> PersistedRun | None:
        """返回该 Thread 最近一个非终态 Run。

        供活动 Run 发现端点支撑前端刷新恢复（重建事件订阅）；owner
        校验由 HTTP 层按既有 Thread 边界执行，本方法不做归属判定。
        """
        return self._run_store.latest_active_by_thread(thread_id)

    async def get_run(self, run_id: str) -> RunSnapshot:
        """读取 Run 快照（经持久化 owner；进程重建后仍可读）。"""
        return self._snapshot(self._load_run(run_id))

    async def stream_run(self, run_id: str, after_event_id: int = 0) -> list:
        """返回 Run 的有序事件快照（cursor 续传；事件持久化于 EventStore）。"""
        self._load_run(run_id)
        return self._projector.list_after(run_id, after_event_id)

    def _thread_active(self, thread_id: str) -> bool:
        """Access revocation is a per-yield boundary, not a one-time gate."""
        thread = self._thread_repo.get(thread_id)
        return thread is not None and thread.status is not ThreadStatus.DELETED

    def is_thread_active(self, thread_id: str) -> bool:
        return self._thread_active(thread_id)

    def _repair_completion_if_active(self, run, *, known_active=None) -> bool:
        """Return False when revocation won; never repair a deleted Thread.

        ``known_active``：调用方刚经线程池核实过的 Thread active 事实——
        传入即复用，不再在事件循环上同步查库（轮询路径每 50ms 到达此处；
        缺省 None 保持原行为，供非流式调用方使用）。except 路径的二次
        核对保留：它只在补发投影失败（罕见）时运行，且语义正是"失败后
        重新核对撤销是否获胜"，不得复用旧值。
        """
        if known_active is None:
            known_active = self._thread_active(run.thread_id)
        if not known_active:
            return False
        try:
            if run.status is RunStatus.FAILED:
                # 跨进程订阅可能恰好落在终态提交和投影之间。已有帧原样复用，
                # 缺失时只从状态取错误码，避免历史异常文本再次进入事件流。
                try:
                    code = ErrorCode(run.error_code)
                except ValueError:
                    code = ErrorCode.TOOL_ERROR
                self._projector.emit_error(run.run_id, run.thread_id, HarnessRuntimeError.from_error(
                    code=code, message="本轮执行失败，请检查已保存的结果后重试。"))
            elif run.status is RunStatus.CANCELLED and run.execution_token is None:
                # 跨实例取消后，原执行者可能在下一次取消检查前异常退出。
                self._projector.emit_error(run.run_id, run.thread_id, HarnessRuntimeError.from_error(
                    code=ErrorCode.RUN_CANCELLED, message="Run 已被取消"))
            else:
                reconcile_completion(self._projector, run)
        except HarnessRuntimeError:
            if not self._thread_active(run.thread_id):
                return False
            raise
        return True

    async def stream_events(
        self,
        run_id: str,
        after_event_id: int = 0,
        poll_interval: float = 0.05,
    ) -> AsyncIterator[RuntimeEvent]:
        """SSE AsyncIterator seam（持久化事件 replay + live tail）。

        - 先回放 ``after_event_id`` 之后的已有事件（Run 内单调 event_id，
          持久化于 RuntimeEventStore，进程重建后仍可 replay）；
        - 随后轮询持久化事件直到 Run 到达 terminal（终态判定读 Run owner，
          跨实例可见）或连接被取消；
        - **访问撤销是逐条边界**：每一条事件投影前、每次完成回执补发前、
          每轮 live tail 前都重新核对 Thread 仍 active；已读入内存的批次
          也不会越过撤销继续发送。已发送字节不撤回。
        - 执行中 Run 的跨进程继续执行未实现（进程重启后的运行中 Run 需
          显式 recover，不自动续跑）；live tail 轮询频率由 ``stream_events``
          的 ``poll_interval`` 参数决定（默认 0.05s）。
        """
        # 轮询路径的 Run/Thread 读取都是同步 MySQL 调用：一律经
        # ``asyncio.to_thread`` 下放线程池，避免每 50ms 轮询把事件循环
        # 阻塞在 DB 上（连接池线程安全；游标/撤销边界语义不变）。
        # Thread active 核对（含补发回执的入口核对）共用同一次下放结果，
        # 不再在事件循环上二次同步查库。
        run = await asyncio.to_thread(self._load_run, run_id)
        thread_active = await asyncio.to_thread(self._thread_active, run.thread_id)
        if not self._repair_completion_if_active(run, known_active=thread_active):
            return
        cursor = after_event_id
        for event in self._projector.list_after(run_id, cursor):
            if not await asyncio.to_thread(self._thread_active, run.thread_id):
                return
            yield event
            cursor = event.event_id
        while True:
            try:
                run = await asyncio.to_thread(self._load_run, run_id)
            except HarnessRuntimeError:
                return  # Run 不可达：终止流
            thread_active = await asyncio.to_thread(self._thread_active, run.thread_id)
            if not thread_active:
                return
            if not self._repair_completion_if_active(run, known_active=thread_active):
                return
            for event in self._projector.list_after(run_id, cursor):
                if not await asyncio.to_thread(self._thread_active, run.thread_id):
                    return
                yield event
                cursor = event.event_id
            # 外部取消先提交业务状态。持租约的执行者可能还有工具结果需要投影。
            if run.status in _TERMINAL_STATUSES and not (
                    run.status is RunStatus.CANCELLED and run.execution_token is not None):
                return
            await asyncio.sleep(poll_interval)

    async def resume_interaction(
        self, command: ResumeInteractionCommand
    ) -> RunHandle:
        """恢复同一 pending interaction；不新建普通 Run。

        授权顺序（镜像 InMemory，先于任何状态改写/task 创建）：
        1. 按 interaction_id 经持久化 owner 找到实际所属 Run；
        2. **先校验 owner**：无权立即抛 THREAD_FORBIDDEN（details/message
           不含 run_id/thread_id/状态等任何可枚举资源字段）；
        3. 已授权后校验 command.run_id 与实际 Run 一致（不一致 →
           INVALID_RESUME，details 只回显调用方自身输入）；
        4. 校验 WAITING 状态并经 ``acquire_resume`` 单事务原子准入
           （waiting→running + 清除 pending interaction + 取得新生命周期
           执行租约）——准入失败即并发 resume/cancel 先行，统一拒绝；
           仅成功后在本进程创建恢复 task（最小 resume 不依赖原进程状态，
           跨实例可执行）。
        """
        run = self._run_store.find_by_interaction(command.interaction_id)
        if run is None:
            if command.run_id is None:
                raise HarnessRuntimeError.from_error(
                    code=ErrorCode.INTERACTION_NOT_FOUND,
                    message="待处理交互不存在",
                    details={"interaction_id": command.interaction_id},
                )
            # pending 已被消费（acquire_resume 原子准入成功即清）。唯一现实
            # 场景是同一交互的重复 resume（网络重试/双击）：以 Transcript
            # 答案行为幂等凭据——同一 Run、同一交互且答案完全一致 → 已应用，
            # 返回当前 Run 状态，不重复消费答案、不重复落库；否则维持
            # INTERACTION_NOT_FOUND（不同答案的重复提交不得命中，也不得
            # 覆盖任何新现场）。
            return self._resume_after_consumed(command)
        if run.user_id != command.actor_user_id:
            raise HarnessRuntimeError.from_error(
                code=ErrorCode.THREAD_FORBIDDEN,
                message="无权恢复该交互",
            )
        if command.run_id is not None and command.run_id != run.run_id:
            raise HarnessRuntimeError.from_error(
                code=ErrorCode.INVALID_RESUME,
                message="这个问题与当前任务不匹配，请刷新后重试。",
                details={"interaction_id": command.interaction_id,
                         "command_run_id": command.run_id},
            )
        # 4.5 过期判定（interaction 携带 expiry policy）。置于 owner 与
        #     run_id 之后——未授权者不得据此得知任何交互信息；也置于
        #     acquire_resume 之前——过期拒绝不得产生任何状态改写。
        #     ``expiry_at`` 为空 = 不自动过期，当前装配点均为空，故本判定
        #     眼下恒不触发；它保证字段一旦被策略设置就真的生效。
        if run.interaction is not None and interaction_expired(run.interaction):
            raise HarnessRuntimeError.from_error(
                code=ErrorCode.INTERACTION_EXPIRED,
                message="这个问题已经过期或已在别处回答，请刷新后重试。",
                details={"interaction_id": command.interaction_id},
            )
        if run.status is not RunStatus.WAITING_FOR_USER:
            raise HarnessRuntimeError.from_error(
                code=ErrorCode.INVALID_RESUME,
                message="该交互不在等待恢复状态",
                details={"interaction_id": command.interaction_id},
            )
        # 答案先校验（数量/id 配对/互斥/上限）再准入——非法答案不得把
        # Run 从 WAITING 推进（同批可重试）。
        answer_pairs = self._validate_resume_answers(run, command)
        # 重复提交防护：**不重复落 Transcript
        # 由 `acquire_resume` 的原子准入保证**（成功准入即清 pending
        # interaction，重复提交得到 INTERACTION_NOT_FOUND / INVALID_RESUME）。
        # 下面的答案行检查只覆盖一种现实中可达的窄场景——同一 interaction
        # 在"准入成功但 Transcript 写入前"崩溃后重试（此时 pending 已清，
        # 上方的 WAITING 检查会先拒绝，故实际是防御性代码，不承诺幂等 200）。
        if self._resume_already_applied(run, answer_pairs):
            return RunHandle(run_id=run.run_id, thread_id=run.thread_id,
                             status=run.status)
        execution_token = uuid.uuid4().hex
        advanced = self._run_store.acquire_resume(
            run.run_id, execution_token=execution_token
        )
        if not advanced:
            # 并发 resume/cancel 先行改写了状态：统一拒绝（不暴露细节）。
            raise HarnessRuntimeError.from_error(
                code=ErrorCode.INVALID_RESUME,
                message="该交互不在等待恢复状态",
                details={"interaction_id": command.interaction_id},
            )
        # 同实例 resume：waiting 停放时上一生命周期已终结（_finalized），
        # 恢复开启新的本地生命周期（清理旧 task 句柄与终结标记）。
        self._cleanup_local(run.run_id)
        self._finalized.discard(run.run_id)
        # 用户答案落 Transcript（user）——与挂起时的提问
        # 成对；append 失败则 Run 不得以
        # 无答案现场恢复，异常向上传播（resume 端点 5xx，状态仍 running
        # 由 acquire_resume 的事务回滚语义保证？——本 append 在准入事务
        # 之外，失败时回滚无法自动完成；与 start 路径「transcript 失败
        # 安全终态」对齐，失败即终止恢复并以 FAILED 收敛）。
        try:
            # 每题独立写入，原题标识留在来源信息中。消息主键限长 64 字符，
            # 用短交互标识与题序构造可重试的稳定键，避免依赖模型生成的标识长度。
            base_sequence = len(self._transcript_repo.list_messages(run.thread_id))
            digest = answer_hash(answer_pairs)
            resume_tag = str(command.interaction_id)[:8]
            for offset, (question_id, text) in enumerate(answer_pairs, 1):
                self._transcript_repo.append(
                    TranscriptMessage(
                        message_id=(f"msg-{run.run_id}-r-{resume_tag}-{offset}"),
                        thread_id=run.thread_id,
                        sequence=base_sequence + offset,
                        role=MessageRole.USER,
                        content=text,
                        run_id=run.run_id,
                        provenance={"kind": "interaction_answer",
                                    "question_id": question_id,
                                    "interaction_id": command.interaction_id,
                                    "answer_hash": digest},
                    )
                )
        except Exception:
            # 与 start 路径同语义：Transcript 失败，Run 不得以无答案现场
            # 滞留——安全终态后原样抛出（resume 端点 5xx）。
            self._finalize_run(
                run.run_id,
                RunStatus.FAILED,
                error=HarnessRuntimeError.from_error(
                    code=ErrorCode.TOOL_ERROR,
                    message="恢复答案写入失败，Run 未恢复执行",
                    run_id=run.run_id,
                ),
            )
            # 执行循环未启动：显式释放租约（finalize 只推进业务状态）。
            self._release_execution_lease(run.run_id, execution_token)
            raise
        # 准入已成功（Run 已转 RUNNING 且持有新执行租约）：此时才允许把答案
        # 落规划草稿；恢复循环尚未启动，保证答案/转录/草稿先于模型消费一致。
        execution_context = dict(command.execution_context)
        execution_context["_evidence_at"] = utc_now().isoformat()
        callback = getattr(command, "after_admission", None)
        if callable(callback):
            try:
                outcome = callback()
                if inspect.isawaitable(outcome):
                    outcome = await outcome
            except Exception as exc:  # noqa: BLE001 — 准入后写失败不得阻断/永久占用
                _LOG.warning(
                    "准入后草稿写入失败（已降级，不阻断恢复）：run=%s err=%s",
                    run.run_id, type(exc).__name__,
                )
                outcome = None
            if isinstance(outcome, Mapping) and outcome.get("status"):
                execution_context["interaction_working_plan_sync"] = dict(outcome)
        try:
            questions = question_specs(run.interaction)
        except Exception:  # noqa: BLE001 — 无题干旧现场按原答案渲染
            questions = ()
        self._spawn(
            run.run_id,
            self._resume_loop(
                run.run_id, format_answers_for_model(answer_pairs, questions=questions),
                execution_token=execution_token,
                execution_context=execution_context,
                # 单题/批量统一传原始答案对，供 loop 生成结构化证据；
                # 渲染文本只作下一模型步输入，绝不写入证据记录。
                answers=tuple({"id": question_id, "answer": text}
                              for question_id, text in answer_pairs),
            ),
        )
        return RunHandle(
            run_id=run.run_id, thread_id=run.thread_id,
            status=RunStatus.RUNNING,
        )

    def _validate_resume_answers(self, run, command) -> tuple:
        """校验 resume 答案（互斥/数量/id 配对/上限），失败 VALIDATION_ERROR。

        失败时 Run 仍保持 WAITING（本方法在 ``acquire_resume`` 之前调用）——
        用户可修答案后重试同一批。
        """
        from Agent.runtime.execution.interaction_batch import (
            InteractionAnswersInvalid,
            answers_from_payload,
        )

        limits = self._deps.require("limits")
        try:
            return answers_from_payload(
                run.interaction,
                answer=command.answer, answers=command.answers,
                max_questions=int(getattr(
                    limits, "interaction_max_questions_per_batch", 4)))
        except InteractionAnswersInvalid as error:
            raise HarnessRuntimeError.from_error(
                code=ErrorCode.VALIDATION_ERROR,
                message=f"答案不合法：{error.reason}",
                details={"reason": error.reason,
                         "interaction_id": command.interaction_id},
            ) from None

    def _resume_already_applied(self, run, answer_pairs: tuple) -> bool:
        """幂等：同 (interaction_id, answer_hash) 已落 Transcript → 已应用。

        以 Transcript 的答案行作为幂等凭据（不新增表）：上一次成功 resume 已
        把答案落库，重复提交同一批直接返回当前 Run 状态，不重复写入。
        """
        from Agent.runtime.execution.interaction_batch import answer_hash

        interaction = getattr(run, "interaction", None)
        interaction_id = getattr(interaction, "interaction_id", None)
        if interaction_id is None:
            return False
        digest = answer_hash(answer_pairs)
        try:
            messages = self._transcript_repo.list_messages(run.thread_id)
        except Exception:  # noqa: BLE001 — 读取失败按未应用处理（保守重试）
            return False
        for message in messages:
            provenance = getattr(message, "provenance", None) or {}
            if (isinstance(provenance, Mapping)
                    and provenance.get("kind") == "interaction_answer"
                    and provenance.get("interaction_id") == interaction_id
                    and provenance.get("answer_hash") == digest):
                return True
        return False

    def _interaction_answer_rows(self, thread_id: str, interaction_id: str):
        """按交互 id 过滤 Transcript 答案行（provenance 精确匹配）。"""
        try:
            messages = self._transcript_repo.list_messages(thread_id)
        except Exception:  # noqa: BLE001 — 读取失败按无记录处理（保守拒绝）
            return []
        rows = []
        for message in messages:
            provenance = getattr(message, "provenance", None) or {}
            if (isinstance(provenance, Mapping)
                    and provenance.get("kind") == "interaction_answer"
                    and provenance.get("interaction_id") == interaction_id
                    and provenance.get("question_id")):
                rows.append(message)
        return rows

    def _resume_after_consumed(
        self, command: ResumeInteractionCommand
    ) -> RunHandle:
        """pending interaction 已被消费后的重复 resume 幂等兜底。

        准入（``acquire_resume``）成功即清 pending，``find_by_interaction``
        随之落空——此时只能以 Transcript 答案行（含 interaction_id 的
        provenance）判定是否为同一批答案的重复提交：

        - owner 不一致 → THREAD_FORBIDDEN（与 cancel_run 对他人 Run 的
          授权口径一致；caller 自报 run_id，越权探测不因幂等兜底放宽）；
        - Transcript 已记录同一交互的同一批答案（逐题 question_id 与
          strip 后文本完全一致）→ 幂等返回当前 Run 状态（不重复消费、
          不重复写库）；
        - 其余（无答案行/答案不一致/形态不合法）→ INTERACTION_NOT_FOUND。
        """
        run = self._load_run(command.run_id)
        if run.user_id != command.actor_user_id:
            raise HarnessRuntimeError.from_error(
                code=ErrorCode.THREAD_FORBIDDEN,
                message="无权恢复该交互",
            )
        rows = self._interaction_answer_rows(
            run.thread_id, command.interaction_id)
        recorded = {row.provenance["question_id"]:
                    str(row.content or "").strip() for row in rows}
        if not recorded:
            raise HarnessRuntimeError.from_error(
                code=ErrorCode.INTERACTION_NOT_FOUND,
                message="待处理交互不存在",
                details={"interaction_id": command.interaction_id},
            )
        submitted: dict[str, str] | None = None
        has_single = command.answer is not None
        has_batch = command.answers is not None
        if has_batch and not has_single:
            submitted = {}
            for item in command.answers:
                if not isinstance(item, Mapping) or set(item) != {"id", "answer"}:
                    submitted = None
                    break
                question_id = str(item.get("id") or "").strip()
                text = item.get("answer")
                if not question_id or not isinstance(text, str):
                    submitted = None
                    break
                submitted[question_id] = text.strip()
        elif has_single and not has_batch and len(rows) == 1:
            # 旧单题形态：question_id 取唯一答案行的题目标识（单题兼容
            # 投影下答案行与题一一对应）。
            submitted = {rows[0].provenance["question_id"]:
                         str(command.answer or "").strip()}
        if submitted != recorded:
            raise HarnessRuntimeError.from_error(
                code=ErrorCode.INTERACTION_NOT_FOUND,
                message="待处理交互不存在",
                details={"interaction_id": command.interaction_id},
            )
        return RunHandle(run_id=run.run_id, thread_id=run.thread_id,
                         status=run.status)

    async def cancel_run(self, run_id: str, actor_user_id: str) -> RunSnapshot:
        """幂等取消；terminal Run 不重新执行。

        - 活跃站点取消只推进业务状态，原执行 task 收敛后CAS释放租约。
          已取消且能持锁证明废弃的站点可回收旧令牌；缺失scope不强清；
        - 本进程活动 Task：cooperative 取消（标志 + 等待自然停止 + 统一
          终结路径）；
        - 非本地执行（跨实例执行中/停放 waiting/重启后孤儿）：直接经
          乐观并发转换 current→CANCELLED（合法状态转换）；expected 与现状
          并发漂移时按现状重读后有界重试，terminal 幂等收敛。原执行实例
          的循环在最近取消检查点回读 owner 感知取消（``_make_loop``），
          不再继续投影成功语义。
        """
        run = self._load_run(run_id)
        if run.user_id != actor_user_id:
            raise HarnessRuntimeError.from_error(
                code=ErrorCode.THREAD_FORBIDDEN,
                message="无权操作该 Run",
                details={"run_id": run_id},
            )
        if run.status in _TERMINAL_STATUSES:
            await self._release_cancelled_site(run)
            return await self.get_run(run_id)  # 幂等：terminal 已结束

        task = self._tasks.get(run_id)
        if task is not None and not task.done():
            self._cancel_flags[run_id] = True
            try:
                await task
            except asyncio.CancelledError:
                pass  # _execute_loop 已捕获并归一化到终态
            except Exception:  # noqa: BLE001
                pass  # _finalize_run 已收集；此处只确保 task 已停
            current = self._load_run(run_id)
            if current.status not in _TERMINAL_STATUSES:
                cancel_error = HarnessRuntimeError.from_error(
                    code=ErrorCode.RUN_CANCELLED,
                    message="Run 已被取消",
                    run_id=run_id,
                )
                # 直接推进终态的取消不经过 _execute_loop 结算：计数从
                # checkpoint 现场读（读不到显式记录，不阻断取消）。
                # 无计数能力的 store 不启用跨 Thread 上限（同 _finalize_run）。
                cancel_counters = (
                    await self._cancel_counters(run)
                    if self._store_supports_counters else None)
                if current.status is RunStatus.WAITING_FOR_USER:
                    # task 在 await 期间恰好完成“停放 WAITING”的 _finalize_run：
                    # 它已进 _finalized 且把 pending_interaction 落库，不能再
                    # 走 _finalize_run（会早退导致“发了终止帧但状态仍 waiting”）。
                    # 对停放态做显式 WAITING→CANCELLED 原子推进并清 pending。
                    transitioned = False
                    for _ in range(3):
                        current = self._load_run(run_id)
                        if current.status in _TERMINAL_STATUSES:
                            break
                        try:
                            self._transition(
                                run_id, expected=current.status,
                                target=RunStatus.CANCELLED,
                                pending_interaction=None,
                                error_code=ErrorCode.RUN_CANCELLED.value,
                                error_message="Run 已被取消",
                                counters=cancel_counters,
                            )
                            transitioned = True
                            break
                        except HarnessRuntimeError:
                            continue
                    if transitioned:
                        self._projector.emit_error(run_id, current.thread_id, cancel_error)
                else:
                    self._projector.emit_error(run_id, current.thread_id, cancel_error)
                    self._finalize_run(
                        run_id, RunStatus.CANCELLED, error=cancel_error,
                        counters=cancel_counters,
                    )
        else:
            # 非本地执行（跨实例执行中/停放 waiting/重启后孤儿）：直接经
            # 乐观并发转换 current→CANCELLED（合法状态转换）；原执行进程的
            # loop 在最近取消检查点感知（见 _persistent_cancelled）。
            # expected 可能与本分支装载后的现状漂移（如原实例并发把 Run
            # 停放为 waiting），按现状重读后有界重试；terminal 幂等收敛。
            last_error: HarnessRuntimeError | None = None
            # 直接推进终态的取消不经过 _execute_loop 结算：计数从 checkpoint
            # 现场读（停放 waiting 的已消耗步数不结算即永久丢失；读不到
            # 显式记录，不阻断取消）。无计数能力的 store 不启用跨 Thread
            # 上限（同 _finalize_run）。
            cancel_counters = (
                await self._cancel_counters(run)
                if self._store_supports_counters else None)
            for _ in range(3):
                current = self._load_run(run_id)
                if current.status in _TERMINAL_STATUSES:
                    return self._snapshot(current)  # 幂等：terminal 已结束
                try:
                    self._transition(
                        run_id, expected=current.status,
                        target=RunStatus.CANCELLED,
                        pending_interaction=None,
                        error_code=ErrorCode.RUN_CANCELLED.value,
                        error_message="Run 已被取消",
                        counters=cancel_counters,
                    )
                    # 终止帧：停放 waiting 的取消也必须投影终止事件，否则
                    # SSE 消费者收不到终止帧；停放无执行中的循环，此处投影
                    # 是唯一终止帧来源。跨实例执行中（running）取消不在此
                    # 投影：执行循环在取消检查点感知后投影。若执行者先异常退出，
                    # 释放租约后由订阅入口补齐，避免终止帧早于工具结果。
                    if current.status is RunStatus.WAITING_FOR_USER:
                        self._projector.emit_error(
                            run_id, current.thread_id,
                            HarnessRuntimeError.from_error(
                                code=ErrorCode.RUN_CANCELLED,
                                message="Run 已被取消",
                                run_id=run_id,
                            ),
                        )
                    break
                except HarnessRuntimeError as exc:
                    last_error = exc  # 并发推进者先行：重读后重试
            else:
                if last_error is not None:
                    raise last_error
        await self._release_cancelled_site(self._load_run(run_id))
        return await self.get_run(run_id)

    async def _release_cancelled_site(self, run):
        """Release only a cancelled, scope-proven abandoned execution; never steal a live site."""
        if run.status is not RunStatus.CANCELLED:
            return
        if run.execution_token is None:
            self._settle_task(run.run_id, None)
            return
        if not getattr(self._tool_journal, "durable", False):
            return
        try:
            async with self._tool_journal.execution_guard(run.run_id) as site:
                inspector = self._make_loop(run, checkpointer=await self._runtime_checkpointer())
                await inspector.inspect_recovery_site(run_id=run.run_id, thread_id=run.thread_id,
                    execution_site=site, require_tools=False)
                current = self._load_run(run.run_id)
                if current.status is RunStatus.CANCELLED and current.execution_token == run.execution_token:
                    self._release_execution_lease(run.run_id, run.execution_token)
                    self._settle_task(run.run_id, None)
        except HarnessRuntimeError:
            # A live/legacy/missing site is not proof of abandonment.
            return

    # ── 执行现场退休 ────────────────────────────────────────────────────
    def _retirement_coordinator(self, checkpointer):
        from Agent.runtime.lifecycle.retirement import RunRetirementCoordinator
        if (self._retirement_ledger is None or self._execution_archive is None
                or not getattr(self._tool_journal, "durable", False)):
            return None

        async def state(thread_id):
            tuple_ = await checkpointer.aget_tuple(
                {"configurable": {"thread_id": thread_id}})
            if tuple_ is None:
                return None
            return dict((tuple_.checkpoint or {}).get("channel_values") or {})

        async def absent(thread_id):
            return await checkpointer.aget_tuple(
                {"configurable": {"thread_id": thread_id}}) is None

        from Agent.runtime.checkpointing.checkpoint_journal import SqliteRetirementSite
        return RunRetirementCoordinator(
            run_store=self._run_store, thread_repo=self._thread_repo,
            transcript_repo=self._transcript_repo,
            event_store=self._deps.require("event_store"),
            archive=self._execution_archive, site=SqliteRetirementSite(self._tool_journal),
            ledger=self._retirement_ledger, checkpoint_state=state,
            checkpoint_absent=absent, report_lookup=self._report_lookup,
            report_open_lookup=self._report_open_lookup,
            spill_store=self._spill_store)

    async def retire_run(self, run_id: str, actor_user_id: str):
        """Owner-scoped, idempotent retirement of one terminal Run's site.

        Never changes Run state, leases, completion receipts, events, fees,
        transcripts, archives or report results.
        """
        from Agent.runtime.lifecycle.retirement import retirement_error
        self._ensure_open()
        run = self._load_run(run_id)
        if run.user_id != actor_user_id:
            raise HarnessRuntimeError.from_error(
                code=ErrorCode.THREAD_FORBIDDEN, message="无权操作该Run")
        self._get_thread(run.thread_id, actor_user_id)
        checkpointer = await self._runtime_checkpointer()
        if not callable(getattr(checkpointer, "adelete_thread", None)):
            raise retirement_error(
                "site_missing", message="当前执行站点不支持按 Run 退休")
        from Agent.runtime.checkpointing.checkpoint_journal import checkpoint_site_matches
        site_path = getattr(self._tool_journal, "path", None)
        if site_path is not None and not await checkpoint_site_matches(checkpointer, site_path):
            raise retirement_error(
                "site_missing", message="检查点与执行回执站点不一致，未退休")
        coordinator = self._retirement_coordinator(checkpointer)
        if coordinator is None:
            raise retirement_error(
                "site_missing", message="当前装配缺少退休台账或原始归档")
        return await coordinator.retire(run_id=run_id, actor_user_id=actor_user_id)

    # ── Thread 删除 ─────────────────────────────────────────────────────
    def _thread_deletion_coordinator(self, checkpointer):
        from Agent.runtime.lifecycle.thread_deletion import ThreadDeletionCoordinator, ThreadDeletionOwners
        from Agent.runtime.checkpointing.checkpoint_journal import checkpoint_site_matches
        if self._thread_deletion_store is None:
            return None

        async def matches():
            path = getattr(self._tool_journal, "path", None)
            if path is None:
                return True
            return await checkpoint_site_matches(checkpointer, path)

        owners = ThreadDeletionOwners(
            deletion_store=self._thread_deletion_store,
            run_store=self._run_store, transcript_repo=self._transcript_repo,
            summary_store=self._summary_store, planning_store=self._planning_store,
            research_store=self._research_store, recovery_store=self._recovery_store,
            event_store=self._deps.require("event_store"),
            archive=self._execution_archive, retirement_store=self._retirement_ledger,
            report_store=self._report_store, journal=self._tool_journal,
            checkpoint_matches=matches, spill_store=self._spill_store,
            # 运行期录制按 Thread 清理（冻结 fixture 不含在内）。
            recordings_root=getattr(self, "_recordings_root", None),
            # 长期记忆：删除 Thread 时按 provenance 回收偏好事实。
            user_memory=getattr(self._deps, "user_memory", None))
        return ThreadDeletionCoordinator(
            owners, deadline_seconds=self._thread_deletion_deadline_seconds)

    async def delete_thread(self, thread_id: str, actor_user_id: str):
        """Owner-scoped, idempotent Thread deletion.

        Access is revoked by the Thread row before physical cleanup; the
        returned phase says whether every owner finished or a run/owner is
        still pending. Reports and fee receipts are retained.
        """
        self._ensure_open()
        checkpointer = await self._runtime_checkpointer()
        coordinator = self._thread_deletion_coordinator(checkpointer)
        if coordinator is None:
            raise HarnessRuntimeError.from_error(
                code=ErrorCode.CHECKPOINT_FAILURE,
                message="会话删除协调未装配")
        return await coordinator.delete(
            thread_id=thread_id, actor_user_id=actor_user_id)

    async def recover_thread(
        self, thread_id: str, actor_user_id: str
    ) -> RecoverySnapshot:
        thread = self._get_thread(thread_id, actor_user_id)
        try:
            recovery = self._recovery_store.load(thread_id)
        except RecoveryStoreOwnershipError as exc:
            # 数据损坏不得静默转为 None：统一错误码 CHECKPOINT_FAILURE。
            raise HarnessRuntimeError.from_error(
                code=ErrorCode.CHECKPOINT_FAILURE,
                message="Recovery 数据损坏：状态所有者与读取键不一致",
                details={
                    "thread_id": thread_id,
                    "damage": "thread_ownership_mismatch",
                },
            ) from exc
        latest = self._run_store.latest_by_thread(thread_id)
        return RecoverySnapshot(
            thread_id=thread_id,
            status=thread.status,
            recovery_state=recovery,
            latest_run_id=latest.run_id if latest else None,
        )

    # ── 孤儿终态策略（显式调用） ────────────────────────────────────────

    def list_retireable_runs(self, *, cutoff, limit: int):
        """**只读**列候选自动退休 Run（资格由既有退休路径再判）。"""
        return self._run_store.list_retireable_runs(cutoff=cutoff, limit=limit)

    def list_inflight_runs(self) -> list[str]:
        """**只读**列在途 Run（启动扫描只读模式；不改任何状态）。"""
        return self._run_store.list_inflight_runs()

    def fail_orphaned_executing_runs(self) -> list[str]:
        """孤儿终态与执行租约回收（重启恢复策略，显式调用）。

        把 queued/running 的孤儿 Run 落安全终态（queued→cancelled、
        running→failed，附审计错误摘要）并**清空其执行租约**；同时清扫
        terminal 但仍残留租约的行（执行者崩溃于 terminal 转换与租约释放
        之间的窗口，不改变业务状态、不计入返回值）。

        **调用时机由部署方显式决定**：仅在任何执行者启动之前调用（如进程
        重启后、装配新执行者前——该窗口内任何租约均为孤儿）。进程崩溃后
        残留的租约不会自动消失：不回收前同 Thread 新 Run 稳定
        ``THREAD_BUSY``。waiting_for_user（合法停放，可经 resume 恢复）
        与 terminal 状态不触碰；不静默标为完成、不自动续跑。
        返回落终态的 run_id 列表（可审计）。
        """
        affected = self._run_store.fail_orphaned_executing(
            error_code=ErrorCode.TOOL_ERROR.value,
            error_message=_ORPHAN_ERROR_MESSAGE,
        )
        if self._deps.task_policy is not None:
            self._deps.task_policy.recover()
        return affected
