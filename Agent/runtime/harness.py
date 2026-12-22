# -*- coding: utf-8 -*-
"""Harness 的内存运行时实现。

``InMemoryHeritageHarness`` 提供可测试的内存 runtime；生产持久化生命周期由
``PersistentHeritageHarness`` 承担。执行循环骨架由 LangGraph 图承载，
interaction 挂起现场落注入的 checkpointer。

关键不变量：
- 依赖全部通过显式构造注入（``HarnessDependencies`` + repository/recovery
  store + checkpointer）；不使用 ContextVar 或 process-global mutable owner；
- 同一 Thread 同一时间仅一个 nonterminal Run（``ThreadRunGuard`` →
  ``THREAD_BUSY``）；
- cancel 幂等；terminal Run 不重新执行；
- resume 仅针对同一 pending interaction 与同一 Run 的挂起 checkpoint，不
  新建普通 Run；同一 Run 的首次执行与 resume 共享同一 checkpointer 实例；
- 状态推进全部经 ``RunStateMachine``，非法转换抛统一 Harness Error。
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from functools import partial
from typing import Any, AsyncIterator, Mapping, Protocol, runtime_checkable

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
    new_run_id,
    utc_now,
)
from Agent.threads import (
    InMemoryThreadRepository,
    InMemoryTranscriptRepository,
    MemoryRecoveryStore,
    MessageRole,
    RecoveryState,
    RecoveryStoreOwnershipError,
    ThreadMetadata,
    TranscriptMessage,
)

from .context_binding import (
    assemble_run_context,
    build_context_request,
    load_user_memory_facts,
    resolve_allowed_tools,
    retrieve_run_knowledge,
)
from .errors import HarnessRuntimeError
from .events import RuntimeEventProjector, project_done_once
from .interaction_batch import render_answer_for_model
from .model_capabilities import context_reserved_output_tokens
from .transcript_output import persist_failure_notice, persist_visible_output
from .guard import ThreadRunGuard
from .loop import ControlledLoop
from .model import RuntimeModel
from .source_projection import emit_sources_event
from .states import RunStateMachine
from .tools import PermissionProvider, ToolExecutor
from .types import (
    RecoverySnapshot,
    ResumeInteractionCommand,
    RunHandle,
    RunSnapshot,
    StartRunCommand,
    interaction_expired,
)

__all__ = ["HeritageHarness", "InMemoryHeritageHarness", "RunRecord"]


@runtime_checkable
class HeritageHarness(Protocol):
    """Harness 的最小行为协议。"""

    async def start_run(self, command: StartRunCommand) -> RunHandle: ...
    async def stream_run(self, run_id: str, after_event_id: int = 0) -> list: ...
    async def get_run(self, run_id: str) -> RunSnapshot: ...
    async def resume_interaction(self, command: ResumeInteractionCommand) -> RunHandle: ...
    async def cancel_run(self, run_id: str, actor_user_id: str) -> RunSnapshot: ...
    async def recover_run(self, run_id: str, actor_user_id: str, execution_context=None) -> RunHandle: ...
    async def recover_thread(self, thread_id: str, actor_user_id: str) -> RecoverySnapshot: ...
    async def retire_run(self, run_id: str, actor_user_id: str): ...
    async def delete_thread(self, thread_id: str, actor_user_id: str): ...
    def is_thread_active(self, thread_id: str) -> bool: ...


@dataclass
class RunRecord:
    """进程内 Run 记录（内存运行时；不满足生产 durability）。

    后台执行以 ``task`` 显式持有（每个 Run 至多一个活动 task）；task 的
    终结全部收敛到 :meth:`InMemoryHeritageHarness._finalize_run`，cancel 与
    loop 之间不存在第二条推进状态/释放 guard 的路径。
    """

    run_id: str
    thread_id: str
    user_id: str
    machine: RunStateMachine
    created_at: str = field(default_factory=lambda: utc_now().isoformat())
    updated_at: str = field(default_factory=lambda: utc_now().isoformat())
    content: str = ""
    interaction: object | None = None  # InteractionRequest
    cancelled: bool = False
    cancel_event: asyncio.Event = field(default_factory=asyncio.Event)
    error: HarnessRuntimeError | None = None
    task: asyncio.Task | None = field(default=None, init=False, repr=False)
    # Run 种类（内存版仅活动 Run 发现/快照透传用，生成 Run 的生命周期在
    # API 测试中经替身承载）
    run_kind: str | None = None
    # 已消费交互的幂等凭据（进程内等价物：持久化 harness 以 Transcript
    # 答案行为凭据，内存版无该落库，消费时原子记录）。
    consumed_interaction: dict | None = None

    @property
    def is_waiting_for_user(self) -> bool:
        return self.machine.current is RunStatus.WAITING_FOR_USER


class InMemoryHeritageHarness:
    """Heritage Harness 的内存最小实现（测试/本地验证用）。

    依赖注入：
    - ``deps``：``HarnessDependencies``（limits、event_store、tool_catalog、
      context_assembler、model_factory、checkpoint_provider）；
      ``context_assembler``/``tool_catalog`` 构造期 fail-closed 必填（Run 调用
      模型前必经标准上下文组装与能力筛选，缺失依赖在构造期失败）；
    - ``thread_repo``/``transcript_repo``/``recovery_store``：Thread/恢复
      持久化端口；
    - ``plan_repo``：Plan 仓储（structural 协议，需 ``list_plans_by_thread``；
      不 import domain 层以避免 runtime↔domain 环）；None=该装配无 Plan 引用；
    - ``model``/``executor``：runtime 组件（fake model / fake tool）；
    - ``permission_provider``：目录工具的 capability 判定（与 executor 同一
      授权语义；None 时有 permission_required 的工具不暴露）。
    """

    def __init__(
        self,
        *,
        deps: HarnessDependencies,
        thread_repo: InMemoryThreadRepository,
        transcript_repo: InMemoryTranscriptRepository,
        recovery_store: MemoryRecoveryStore,
        model: RuntimeModel,
        executor: ToolExecutor,
        plan_repo: Any | None = None,
        permission_provider: PermissionProvider | None = None,
        checkpointer: BaseCheckpointSaver | None = None,
    ) -> None:
        # fail-closed：模型输入组装与能力筛选是 Run 必经契约，缺失即构造失败。
        deps.require("context_assembler")
        deps.require("tool_catalog")
        self._deps = deps
        self._thread_repo = thread_repo
        self._transcript_repo = transcript_repo
        self._recovery_store = recovery_store
        self._model = model
        self._executor = executor
        self._plan_repo = plan_repo
        self._permission_provider = permission_provider
        # 执行现场 checkpointer：同一 Run 的首次执行与 resume 必须共享同一
        # 实例（否则挂起现场不可恢复）。未注入时退化为实例级 InMemorySaver
        # （内存 harness 的既有语义：跨进程不 durable，见模块 docstring）。
        self._checkpointer: BaseCheckpointSaver = (
            checkpointer if checkpointer is not None else InMemorySaver()
        )
        self._projector = RuntimeEventProjector(deps.require("event_store"))
        self._guard = ThreadRunGuard()
        self._runs: dict[str, RunRecord] = {}
        self._thread_activity: dict[str, str] = {}  # thread_id -> last run_id
        self._lock = asyncio.Lock()

    def _get_thread(self, thread_id: str, actor_user_id: str) -> ThreadMetadata:
        thread = self._thread_repo.get(thread_id)
        if thread is None:
            raise HarnessRuntimeError.from_error(
                code=ErrorCode.THREAD_NOT_FOUND,
                # message 固定文案：不回显请求标识原文
                message="Thread 不存在",
                details={"thread_id": thread_id},
            )
        if thread.user_id != actor_user_id:
            raise HarnessRuntimeError.from_error(
                code=ErrorCode.THREAD_FORBIDDEN,
                message="无权访问该 Thread",
                details={"thread_id": thread_id},
            )
        if thread.status is ThreadStatus.DELETED:
            raise HarnessRuntimeError.from_error(
                code=ErrorCode.THREAD_NOT_FOUND,
                message="Thread 已删除",
                details={"thread_id": thread_id},
            )
        return thread

    def _get_run(self, run_id: str) -> RunRecord:
        run = self._runs.get(run_id)
        if run is None:
            raise HarnessRuntimeError.from_error(
                code=ErrorCode.RUN_NOT_FOUND,
                # message 固定文案：不回显请求标识原文
                message="Run 不存在",
                details={"run_id": run_id},
            )
        return run

    async def recover_run(self, run_id: str, actor_user_id: str, execution_context=None) -> RunHandle:
        run = self._get_run(run_id)
        if run.user_id != actor_user_id:
            raise HarnessRuntimeError.from_error(code=ErrorCode.THREAD_FORBIDDEN, message="无权操作该Run")
        raise HarnessRuntimeError.from_error(code=ErrorCode.INVALID_RESUME, message="当前运行时没有持久恢复站点")

    async def start_run(self, command: StartRunCommand) -> RunHandle:
        """创建 canonical Run；校验 ownership、追加 user message、占线程、启动循环。"""
        thread = self._get_thread(command.thread_id, command.actor_user_id)

        run_id = new_run_id()
        async with self._lock:
            # 单 Thread 并发守卫：同 Thread 已有 nonterminal Run -> THREAD_BUSY
            try:
                self._guard.acquire(command.thread_id, run_id)
            except HarnessRuntimeError:
                raise

        run = RunRecord(
            run_id=run_id,
            thread_id=command.thread_id,
            user_id=command.actor_user_id,
            machine=RunStateMachine(),
        )
        run.machine.transition(RunStatus.RUNNING)

        # model work 前追加当前 user message 到 Transcript。
        self._transcript_repo.append(
            TranscriptMessage(
                message_id=f"msg-{run_id}-u",
                thread_id=command.thread_id,
                sequence=self._transcript_repo.list_messages(command.thread_id).__len__() + 1,
                role=MessageRole.USER,
                content=command.user_input,
                run_id=run_id,
            )
        )
        # 用户消息已入 Transcript：刷新 Thread 活动时间（新 Run + 用户消息）。
        self._touch_thread(command.thread_id)

        self._runs[run_id] = run
        self._thread_activity[command.thread_id] = run_id

        # 后台执行循环：显式持有 Task 并注册 done 回调收集异常（内存运行时）。
        task = asyncio.create_task(self._execute_loop(run_id, command.user_input, command.execution_context))
        run.task = task
        task.add_done_callback(partial(self._task_done_handler, run_id=run_id))

        return RunHandle(run_id=run_id, thread_id=command.thread_id, status=run.machine.current)

    def _task_done_handler(self, task: asyncio.Task, *, run_id: str) -> None:
        """收集后台 Task 的未处理异常，避免 'Task exception was never retrieved'。

        ``_execute_loop``/``_resume_loop`` 已捕获并归一化所有异常为终态；
        此处为兜底，把任何逃逸异常记录到对应 Run 的 ``error``（不吞掉）。
        """
        if task.cancelled():
            return
        try:
            task.exception()
        except asyncio.CancelledError:
            return
        except Exception as exc:  # noqa: BLE001
            run = self._runs.get(run_id)
            if run is not None and run.error is None:
                run.error = HarnessRuntimeError.from_error(
                    code=ErrorCode.TOOL_ERROR,
                    message=f"Run 后台任务异常: {type(exc).__name__}: {exc}",
                    run_id=run.run_id,
                )

    def _touch_thread(self, thread_id: str) -> None:
        """best-effort 刷新 Thread ``updated_at``（历史列表排序提示）。

        ``updated_at`` 仅服务 GET /threads 的"最近活动"排序，是派生展示
        数据而非真相源（Run 状态与 Transcript 才是）；失败不得改写已成功
        推进的 Run 生命周期语义，故异常在此收敛（与 PersistentHeritageHarness
        同一语义）。
        """
        try:
            self._thread_repo.touch(thread_id)
        except Exception:  # noqa: BLE001 — 排序提示失败不阻断 Run 终结
            pass

    def _finalize_run(
        self,
        run_id: str,
        status: RunStatus,
        *,
        content: str = "",
        error: HarnessRuntimeError | None = None,
        interaction: object | None = None,
        terminal_payload: dict | None = None,
    ) -> None:
        """唯一的状态终结/guard release 路径。

        - 通过 ``RunStateMachine.transition`` 推进状态（已 terminal 则幂等跳过，
          消除 cancel 与 loop 并发推进产生的非法转换）；
        - 仅 terminal（COMPLETED/FAILED/CANCELLED）释放 ThreadRunGuard；
          ``WAITING_FOR_USER`` 继续占用线程；
        - 在终态保存 Recovery State（不含完整 Transcript）。
        """
        run = self._runs[run_id]
        if run.machine.is_terminal:
            return  # 已终结，忽略重复终结（cancel 与 loop 竞态收敛于此）

        output_failed = False
        if status is RunStatus.COMPLETED:
            try:
                persist_visible_output(transcript=self._transcript_repo, events=self._deps.require("event_store"),
                    run=run, status=status, content=content)
            except Exception:
                output_failed = True
                status = RunStatus.FAILED
                error = HarnessRuntimeError.from_error(code=ErrorCode.TOOL_ERROR, message="回复保存失败，原始执行记录已保留")
                self._projector.emit(run_id=run_id, thread_id=run.thread_id, type=EventType.ERROR,
                    payload={"code": error.code.value, "message": error.error.message, "reason": "output_persistence_failed"})

        run.machine.transition(status)
        run.content = content
        run.interaction = interaction
        run.error = error
        run.updated_at = utc_now().isoformat()
        # 状态推进成功即刷新 Thread 活动时间（WAITING/terminal 全覆盖）。
        self._touch_thread(run.thread_id)

        if status is RunStatus.WAITING_FOR_USER:
            # pending interaction 已随状态推进落定：此刻才投影
            # interaction_request，与持久化 harness 同一事件顺序契约
            # （持久化 → 事件）。投影失败不回滚已推进的状态
            # （WAITING→FAILED 非法转换），客户端经 active-run 读取重建。
            if interaction is not None:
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
                            # T3：多题卡渲染载荷（空=单题，前端走旧卡）。
                            "questions": [
                                dict(item) for item in
                                (getattr(interaction, "questions", ()) or ())
                            ],
                        },
                    )
                except Exception:  # noqa: BLE001 — 交互已落定，投影失败不反向影响 Run
                    pass
            return  # pending interaction 继续占用线程
        if status is RunStatus.COMPLETED:
            project_done_once(self._projector, run_id=run_id, thread_id=run.thread_id, payload=terminal_payload)
        elif not output_failed:
            persist_visible_output(transcript=self._transcript_repo, events=self._deps.require("event_store"),
                run=run, status=status, content=content)
        if status is RunStatus.FAILED:
            try:
                persist_failure_notice(
                    transcript=self._transcript_repo, run=run, status=status,
                    error_code=run.error.code.value if run.error is not None else None,
                    events=self._deps.require("event_store"))
            except Exception:  # noqa: BLE001 — 终态已提交，通知存储失败不能反向影响 Run
                pass

        # terminal：释放守卫（幂等）。
        self._guard.release(run.thread_id, run_id)

        # 保存 Recovery State（仅 continuation 字段，不含完整 Transcript）。
        recovery_state = RecoveryState(
            thread_id=run.thread_id,
            checkpoint_version=f"mem-{run_id}",
            recent_message_window=[
                m.message_id for m in self._transcript_repo.list_messages(run.thread_id)
            ][-8:],
            pending_interaction_id=(
                interaction.interaction_id if interaction is not None else None
            ),
            run_coordination={"run_id": run_id, "status": status.value},
        )
        self._recovery_store.save(run.thread_id, recovery_state)

    async def _prepare_binding(
        self, *, thread_id: str, actor_user_id: str, user_input: str
    ) -> tuple[Any, tuple[str, ...], tuple]:
        """模型调用前必经的上下文组装与能力筛选。

        先执行 Run 期知识检索，再组装 Context 与筛选工具。组装/检索/筛选
        的任何失败（依赖缺失/异常/非法结果）抛 ``HarnessRuntimeError``，由
        调用方既有 except 路径统一落为 Run FAILED，不产生部分写入。

        返回 ``(context, allowed_tools, knowledge_evidence)``；第三元为本次
        组装命中的知识检索 evidence（可为空），供调用方在组装全部成功后
        投影 ``sources`` 事件。
        """
        knowledge_evidence = await retrieve_run_knowledge(
            knowledge_retrieval=self._deps.knowledge_retrieval,
            profile_policy=self._deps.profile_policy,
            user_input=user_input,
            thread_id=thread_id,
            actor_user_id=actor_user_id,
        )
        memory_facts = await load_user_memory_facts(
            user_memory=self._deps.user_memory, actor_user_id=actor_user_id,
        )
        request = build_context_request(
            thread_id=thread_id,
            actor_user_id=actor_user_id,
            user_input=user_input,
            transcript_repo=self._transcript_repo,
            plan_repo=self._plan_repo,
            limits=self._deps.require("limits"),
            knowledge_evidence=knowledge_evidence,
            skill_loader=self._deps.skill_loader,
            memory_facts=memory_facts,
            reserved_output_tokens=context_reserved_output_tokens(self._model),
        )
        context = assemble_run_context(
            context_assembler=self._deps.require("context_assembler"),
            request=request,
        )
        allowed_tools = resolve_allowed_tools(
            tool_catalog=self._deps.require("tool_catalog"),
            permission_provider=self._permission_provider,
            actor_user_id=actor_user_id,
            profile_policy=self._deps.profile_policy,
        )
        return context, allowed_tools, knowledge_evidence

    async def _execute_loop(self, run_id: str, user_input: str, execution_context: Any | None = None) -> None:
        run = self._runs[run_id]
        loop = ControlledLoop(
            model=self._model,
            executor=self._executor,
            projector=self._projector,
            limits=self._deps.require("limits"),
            is_cancelled=lambda: run.cancelled,
            actor_user_id=run.user_id,
            checkpointer=self._checkpointer,
            execution_context=execution_context,
            defer_terminal=True,
        )
        try:
            recovery = self._recovery_store.load(run.thread_id)
            context, allowed_tools, knowledge_evidence = await self._prepare_binding(
                thread_id=run.thread_id,
                actor_user_id=run.user_id,
                user_input=user_input,
            )
            # 组装全部成功后、模型步之前投影来源引用——事件流中 sources 帧
            # 必须先于 done（loop.run 内部发出，SSE 见 done 即止）；emit
            # 失败沿 except 落 FAILED。
            emit_sources_event(
                self._projector,
                run_id=run_id,
                thread_id=run.thread_id,
                evidence=knowledge_evidence,
            )
            result = await loop.run(
                run_id=run_id,
                thread_id=run.thread_id,
                user_input=user_input,
                recovery=recovery,
                context=context,
                allowed_tools=allowed_tools,
            )
            self._finalize_run(
                run_id,
                result.status,
                content=result.content,
                error=result.error,
                interaction=result.interaction,
                terminal_payload=result.terminal_payload,
            )
        except (asyncio.CancelledError, NodeCancelledError):
            # cooperative cancellation：取消已由 cancel_run 置位；收敛到终态。
            # （NodeCancelledError：langgraph 1.2 对节点内 CancelledError 的包装。）
            self._finalize_run(
                run_id, RunStatus.CANCELLED,
                error=HarnessRuntimeError.from_error(
                    code=ErrorCode.RUN_CANCELLED,
                    message="Run 已被取消（cooperative）",
                    run_id=run_id,
                ),
            )
        except HarnessRuntimeError as exc:
            self._finalize_run(run_id, RunStatus.FAILED, error=exc)
        except Exception as exc:  # noqa: BLE001 — 兜底归一化，不得产生未处理 Task 异常
            self._finalize_run(
                run_id, RunStatus.FAILED,
                error=HarnessRuntimeError.from_error(
                    code=ErrorCode.TOOL_ERROR,
                    message=f"Run 执行异常: {type(exc).__name__}: {exc}",
                    run_id=run_id,
                ),
            )

    async def get_run(self, run_id: str) -> RunSnapshot:
        run = self._get_run(run_id)
        return RunSnapshot(
            run_id=run.run_id,
            thread_id=run.thread_id,
            status=run.machine.current,
            created_at=run.created_at,
            updated_at=run.updated_at,
            interaction=run.interaction,
            error_code=run.error.code if run.error else None,
            error_message=run.error.error.message if run.error else None,
            run_kind=run.run_kind,
        )

    async def stream_run(self, run_id: str, after_event_id: int = 0) -> list:
        """返回 Run 的有序事件快照（cursor 续传）。"""
        run = self._get_run(run_id)
        return self._projector.list_after(run_id, after_event_id)

    def _thread_active(self, thread_id: str) -> bool:
        thread = self._thread_repo.get(thread_id)
        return thread is not None and thread.status is not ThreadStatus.DELETED

    def is_thread_active(self, thread_id: str) -> bool:
        return self._thread_active(thread_id)

    async def stream_events(
        self,
        run_id: str,
        after_event_id: int = 0,
        poll_interval: float = 0.05,
    ) -> AsyncIterator[RuntimeEvent]:
        """SSE 所需的 AsyncIterator seam（保留窗口 replay + live tail）。

        - 先回放 ``after_event_id`` 之后的已有事件（Run 内单调 event_id）；
        - 随后 live 轮询 RuntimeEventStore 新事件，直到 Run 到达 terminal
          （completed/failed/cancelled）或连接被客户端取消；
        - 若 Run 已 terminal，只回放存量后结束（无 live tail）；
        - 本实现只覆盖内存事件的保留窗口；持久化 Harness 提供跨进程 replay。

        Args:
            run_id: 目标 Run。
            after_event_id: 游标（Last-Event-ID），仅返回其之后事件。
            poll_interval: live tail 轮询间隔。

        Yields:
            按 event_id 严格升序的 RuntimeEvent（不重复、无内容匹配）。
        """
        run = self._get_run(run_id)
        if not self._thread_active(run.thread_id):
            return
        cursor = after_event_id
        # 先回放存量；撤销后逐条停止，已读入批次也不越过撤销。
        for event in self._projector.list_after(run_id, cursor):
            if not self._thread_active(run.thread_id):
                return
            yield event
            cursor = event.event_id
        # 若已 terminal，回放完即结束；否则 live tail
        if run.machine.is_terminal:
            return
        while True:
            try:
                run = self._get_run(run_id)
            except HarnessRuntimeError:
                return  # Run 被删除/不可达：终止流
            if not self._thread_active(run.thread_id):
                return
            for event in self._projector.list_after(run_id, cursor):
                if not self._thread_active(run.thread_id):
                    return
                yield event
                cursor = event.event_id
            if run.machine.is_terminal:
                return
            await asyncio.sleep(poll_interval)

    async def cancel_run(self, run_id: str, actor_user_id: str) -> RunSnapshot:
        """幂等取消；terminal Run 不重新执行。

        取消策略（消除竞态）：
        - 置 cooperative 取消标志 + 唤醒 cancel_event；
        - 等待后台 task 自然停止（loop 在检查点看到取消标志后经
          ``_finalize_run`` 终结）；不在此直接改状态/释放 guard；
        - 因此 guard 只在旧 Task 已停之后才释放，同 Thread 新 Run 不会与
          旧 Task 并发；若 task 已结束（如 waiting_for_user 挂起），由本方法
          经统一终结路径推进到 CANCELLED。
        """
        run = self._get_run(run_id)
        if run.user_id != actor_user_id:
            raise HarnessRuntimeError.from_error(
                code=ErrorCode.THREAD_FORBIDDEN,
                message="无权操作该 Run",
                details={"run_id": run_id},
            )
        if run.machine.is_terminal:
            return await self.get_run(run_id)  # 幂等：terminal 已结束，返回现状

        run.cancelled = True
        run.cancel_event.set()

        task = run.task
        if task is not None and not task.done():
            # cooperative：等待 task 响应取消标志并自然停止。
            # 注意：内存实现不强制中断挂起的 model/tool（真实模型长调用依赖
            # provider 侧超时兜底）；测试用可控 fake 保证可停。
            try:
                await task
            except asyncio.CancelledError:
                pass  # _execute_loop 已捕获并归一化到终态
            except Exception:  # noqa: BLE001
                pass  # _finalize_run 已收集；此处只确保 task 已停

        # task 已停：若仍未 terminal（如 waiting_for_user 挂起，task 早已结束），
        # 由本方法经统一终结路径推进到 CANCELLED 并释放 guard（幂等：已 terminal 则跳过）。
        if not run.machine.is_terminal:
            # 终止帧：停放 waiting Run 取消补投影终止事件，与持久化实现
            # 同语义（SSE 消费者不再静默断流）。
            self._projector.emit(
                run_id=run_id, thread_id=run.thread_id,
                type=EventType.ERROR,
                payload={"code": ErrorCode.RUN_CANCELLED.value,
                         "message": "Run 已被取消"},
            )
            self._finalize_run(
                run_id, RunStatus.CANCELLED,
                error=HarnessRuntimeError.from_error(
                    code=ErrorCode.RUN_CANCELLED,
                    message="Run 已被取消",
                    run_id=run_id,
                ),
            )
        return await self.get_run(run_id)

    async def find_active_run(self, thread_id: str) -> RunSnapshot | None:
        """返回该 Thread 最近一个非终态 Run（活动 Run 发现）。

        owner 校验由 HTTP 层执行；无活动 Run 返回 None。
        """
        active = None
        for candidate in self._runs.values():
            if candidate.thread_id != thread_id:
                continue
            if candidate.machine.is_terminal:
                continue
            if (
                active is None
                or candidate.created_at >= active.created_at
            ):
                active = candidate
        if active is None:
            return None
        return RunSnapshot(
            run_id=active.run_id,
            thread_id=active.thread_id,
            status=active.machine.current,
            created_at=active.created_at,
            updated_at=active.updated_at,
            interaction=active.interaction,
            error_code=active.error.code if active.error else None,
            error_message=active.error.error.message if active.error else None,
            run_kind=active.run_kind,
        )

    async def resume_interaction(self, command: ResumeInteractionCommand) -> RunHandle:
        """恢复同一 pending interaction；不新建普通 Run。

        授权顺序（先于任何状态改写/task 创建）：
        1. 按 interaction_id 找到实际所属 Run；
        2. **先校验 owner**：无权立即抛 THREAD_FORBIDDEN，details/message
           不含 run_id/interaction_run_id/command_run_id/thread_id/checkpoint/
           状态等任何可枚举资源的字段，不确认 interaction 是否存在于其他用户，
           不改动 interaction/Run 状态/guard/task/Recovery；
        3. 已获授权后才校验 command.run_id 与实际 Run 一致（不一致 →
           INVALID_RESUME，details 仅含调用方可见的最小安全信息，不返回实际
           Run ID，不恢复任何 Run）；
        4. 仅 owner 与路径 Run 均一致后，才校验 WAITING 状态并创建恢复 task。
        """
        # 1. 找到绑定该 interaction 的 Run。
        run: RunRecord | None = None
        for candidate in self._runs.values():
            interaction = candidate.interaction
            if interaction is not None and getattr(interaction, "interaction_id", None) == command.interaction_id:
                run = candidate
                break
        if run is None:
            if command.run_id is None:
                raise HarnessRuntimeError.from_error(
                    code=ErrorCode.INTERACTION_NOT_FOUND,
                    message="待处理交互不存在",
                    details={"interaction_id": command.interaction_id},
                )
            # pending 已被消费（resume 原子消费即清）：唯一现实场景是同一
            # 交互的重复 resume（网络重试/双击）。以进程内消费记录为幂等
            # 凭据（与持久化 harness 的 Transcript 答案行兜底同一语义）：
            # owner 不一致 → THREAD_FORBIDDEN；同一交互同一批答案 → 幂等
            # 返回当前 Run 状态，不重复消费；否则维持 INTERACTION_NOT_FOUND。
            return self._resume_after_consumed(command)
        # 2. 先授权：owner 不符 → THREAD_FORBIDDEN（无任何资源身份/状态泄露）。
        if run.user_id != command.actor_user_id:
            raise HarnessRuntimeError.from_error(
                code=ErrorCode.THREAD_FORBIDDEN,
                message="无权恢复该交互",
            )
        # 3. 已授权后校验路径/命令 run_id 与 interaction 实际所属 Run 一致。
        #    调用方已是 owner，details 只回显其自身输入（interaction_id、
        #    command_run_id），不返回实际 Run ID。
        if command.run_id is not None and command.run_id != run.run_id:
            raise HarnessRuntimeError.from_error(
                code=ErrorCode.INVALID_RESUME,
                message="这个问题与当前任务不匹配，请刷新后重试。",
                details={"interaction_id": command.interaction_id,
                         "command_run_id": command.run_id},
            )
        # 3.5 过期判定。与持久版同序：授权与路径校验之后、任何状态改写
        #     之前。``expiry_at`` 为空 = 不自动过期（当前装配点均为空），
        #     字段一旦被设置即真的生效。
        if run.interaction is not None and interaction_expired(run.interaction):
            raise HarnessRuntimeError.from_error(
                code=ErrorCode.INTERACTION_EXPIRED,
                message="这个问题已经过期或已在别处回答，请刷新后重试。",
                details={"interaction_id": command.interaction_id},
            )
        # 4. 仅 owner 与路径 Run 均一致后，校验 WAITING 状态并创建恢复 task。
        if run.machine.current is not RunStatus.WAITING_FOR_USER:
            raise HarnessRuntimeError.from_error(
                code=ErrorCode.INVALID_RESUME,
                message="该交互不在等待恢复状态",
                details={"interaction_id": command.interaction_id},
            )

        # 答案先校验（互斥/数量/id 配对/上限）——非法答案不得改写状态。
        pending_interaction = run.interaction
        answer_pairs = self._validate_resume_answers(run, command)
        # 恢复同一 checkpointed Run：重建循环（同 Run、同 thread/checkpoint），
        # 将交互标记为已消费。后台 task 纳入同一生命周期管理。
        run.interaction = None
        # 幂等凭据：消费即记录（原子推进与记录同点），重复提交据此判定。
        run.consumed_interaction = {
            "interaction_id": command.interaction_id,
            "answers": {question_id: str(text or "").strip()
                        for question_id, text in answer_pairs},
        }
        run.machine.transition(RunStatus.RUNNING)
        run.updated_at = utc_now().isoformat()
        task = asyncio.create_task(self._resume_loop(
            run.run_id, render_answer_for_model(answer_pairs),
            command.execution_context,
            answers=(tuple({"id": question_id, "answer": text}
                           for question_id, text in answer_pairs)
                      if getattr(pending_interaction, "questions", ())
                     else None)))
        run.task = task
        task.add_done_callback(partial(self._task_done_handler, run_id=run.run_id))
        return RunHandle(run_id=run.run_id, thread_id=run.thread_id, status=run.machine.current)

    def _resume_after_consumed(self, command: ResumeInteractionCommand) -> RunHandle:
        """pending interaction 已被消费后的重复 resume 幂等兜底（内存版）。

        与持久化 harness 同一语义（凭据为消费时原子记录而非 Transcript
        答案行）：owner 不一致 → THREAD_FORBIDDEN；同一交互的同一批答案
        （逐题 question_id 与 strip 后文本完全一致、顺序无关）→ 幂等返回
        当前 Run 状态，不重复消费；其余 → INTERACTION_NOT_FOUND。caller
        自报 run_id，越权探测不因幂等兜底放宽。
        """
        run = self._runs.get(command.run_id)
        if run is None:
            raise HarnessRuntimeError.from_error(
                code=ErrorCode.INTERACTION_NOT_FOUND,
                message="待处理交互不存在",
                details={"interaction_id": command.interaction_id},
            )
        if run.user_id != command.actor_user_id:
            raise HarnessRuntimeError.from_error(
                code=ErrorCode.THREAD_FORBIDDEN,
                message="无权恢复该交互",
            )
        consumed = run.consumed_interaction or {}
        recorded = consumed.get("answers") or {}
        if consumed.get("interaction_id") != command.interaction_id or not recorded:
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
                if (not isinstance(item, Mapping)
                        or set(item) != {"id", "answer"}):
                    submitted = None
                    break
                question_id = str(item.get("id") or "").strip()
                text = item.get("answer")
                if not question_id or not isinstance(text, str):
                    submitted = None
                    break
                submitted[question_id] = text.strip()
        elif has_single and not has_batch and len(recorded) == 1:
            # 旧单题形态：question_id 取唯一记录的题目标识。
            submitted = {next(iter(recorded)): str(command.answer or "").strip()}
        if submitted != recorded:
            raise HarnessRuntimeError.from_error(
                code=ErrorCode.INTERACTION_NOT_FOUND,
                message="待处理交互不存在",
                details={"interaction_id": command.interaction_id},
            )
        return RunHandle(run_id=run.run_id, thread_id=run.thread_id,
                         status=run.machine.current)

    def _validate_resume_answers(self, run, command) -> tuple:
        """校验 resume 答案（互斥/数量/id 配对/上限），失败 VALIDATION_ERROR。

        失败时 Run 仍保持 WAITING（本方法在状态改写之前调用）。
        """
        from .interaction_batch import (
            InteractionAnswersInvalid,
            answers_from_payload,
        )

        limits = self._deps.require("limits")
        try:
            return answers_from_payload(
                getattr(run, "interaction", None),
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

    async def _resume_loop(self, run_id: str, answer: str, execution_context: Any | None = None,
                           *, answers: Any = None) -> None:
        # 从挂起 checkpoint 恢复同一轮执行（Command(resume=answer)）——
        # 挂起前已完成的模型步/工具轮不重放，计数与墙钟跨恢复连续；现场
        # 缺失由 loop 层 fail-closed（CHECKPOINT_FAILURE）。
        run = self._runs[run_id]
        loop = ControlledLoop(
            model=self._model,
            executor=self._executor,
            projector=self._projector,
            limits=self._deps.require("limits"),
            is_cancelled=lambda: run.cancelled,
            actor_user_id=run.user_id,
            checkpointer=self._checkpointer,
            execution_context=execution_context,
            defer_terminal=True,
        )
        try:
            context, allowed_tools, knowledge_evidence = await self._prepare_binding(
                thread_id=run.thread_id,
                actor_user_id=run.user_id,
                user_input=answer,
            )
            # 组装全部成功后、模型步之前投影来源引用（同 _execute_loop）。
            emit_sources_event(
                self._projector,
                run_id=run_id,
                thread_id=run.thread_id,
                evidence=knowledge_evidence,
            )
            result = await loop.run(
                run_id=run_id,
                thread_id=run.thread_id,
                user_input=answer,
                resume_answers=(tuple(answers) if answers is not None else None),
                recovery=None,
                context=context,
                allowed_tools=allowed_tools,
                # 批量形态：answer 是渲染文本摘要，真实校验/渲染在门面内完成。
                resume_answer=None if answers is not None else answer,
            )
            self._finalize_run(
                run_id,
                result.status,
                content=result.content,
                error=result.error,
                interaction=result.interaction,
                terminal_payload=result.terminal_payload,
            )
        except (asyncio.CancelledError, NodeCancelledError):
            self._finalize_run(
                run_id, RunStatus.CANCELLED,
                error=HarnessRuntimeError.from_error(
                    code=ErrorCode.RUN_CANCELLED,
                    message="Run 已被取消（resume 后 cooperative）",
                    run_id=run_id,
                ),
            )
        except HarnessRuntimeError as exc:
            self._finalize_run(run_id, RunStatus.FAILED, error=exc)
        except Exception as exc:  # noqa: BLE001
            self._finalize_run(
                run_id, RunStatus.FAILED,
                error=HarnessRuntimeError.from_error(
                    code=ErrorCode.TOOL_ERROR,
                    message=f"Run resume 异常: {type(exc).__name__}: {exc}",
                    run_id=run_id,
                ),
            )

    async def recover_thread(self, thread_id: str, actor_user_id: str) -> RecoverySnapshot:
        thread = self._get_thread(thread_id, actor_user_id)
        try:
            recovery = self._recovery_store.load(thread_id)
        except RecoveryStoreOwnershipError as exc:
            # 数据损坏不得静默转为 None：统一错误码 CHECKPOINT_FAILURE，
            # details 只含可审计的损坏类别，不泄露内部状态正文；不清空、不重写。
            raise HarnessRuntimeError.from_error(
                code=ErrorCode.CHECKPOINT_FAILURE,
                message="Recovery 数据损坏：状态所有者与读取键不一致",
                details={
                    "thread_id": thread_id,
                    "damage": "thread_ownership_mismatch",
                },
            ) from exc
        return RecoverySnapshot(
            thread_id=thread_id,
            status=thread.status,
            recovery_state=recovery,
            latest_run_id=self._thread_activity.get(thread_id),
        )

    async def retire_run(self, run_id: str, actor_user_id: str):
        """内存站点没有可证明的持久执行现场（fail-closed）。"""
        from .retirement import retirement_error
        run = self._get_run(run_id)
        if run.user_id != actor_user_id:
            raise HarnessRuntimeError.from_error(
                code=ErrorCode.THREAD_FORBIDDEN, message="无权操作该Run")
        raise retirement_error(
            "site_missing", message="当前装配没有持久执行站点，不能退休执行现场")

    async def delete_thread(self, thread_id: str, actor_user_id: str):
        """内存装配的会话删除（测试/本地；不冒充持久 owner 清理）。"""
        from .thread_deletion import ThreadDeletionResult, deletion_id
        thread = self._thread_repo.get(thread_id)
        if thread is None:
            raise HarnessRuntimeError.from_error(
                code=ErrorCode.THREAD_NOT_FOUND, message="Thread 不存在")
        if thread.user_id != actor_user_id:
            raise HarnessRuntimeError.from_error(
                code=ErrorCode.THREAD_FORBIDDEN, message="无权删除该 Thread")
        if thread.status is not ThreadStatus.DELETED:
            thread.mark_deleted()
            thread.display_metadata = {}
            thread.current_run_summary = None
            self._thread_repo.update(thread)
        self._transcript_repo.clear_thread(thread_id)
        self._recovery_store.clear(thread_id)
        return ThreadDeletionResult(
            thread_id=thread_id, deletion_id=deletion_id(thread_id),
            phase="completed", steps={"transcript": {"cleared": True},
                                      "recovery": {"cleared": True}},
            access_revoked=True, cleanup_complete=True)
