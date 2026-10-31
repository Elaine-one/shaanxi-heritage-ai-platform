# -*- coding: utf-8 -*-
"""Run 生命周期持久化端口（B07-C2 持久化 Harness）。

职责边界：
- ``PersistedRun``：Run 生命周期在持久化 owner 中的**唯一行内表示**——只含
  正式定义的 Run 元数据（canonical ID、§5 状态词表、时间、关联
  Thread/User、§6 pending interaction、终态错误摘要）与执行租约令牌；
  不承载完整 Transcript（归 Transcript owner）、HTTP request、auth object、
  service client、raw SSE、模型/工具对象，不产生第二真相源；
- ``RunLifecycleStore``：Run 生命周期的持久化读写协议（structural typing）。
  状态推进必须经 ``transition``（乐观并发：expected→target 不匹配即失败，
  terminal 状态不可被改写）；实现方负责原子性，调用方负责只用 §5 合法
  转换（经 ``RunStateMachine`` 校验）。

执行租约（Thread 执行占用，与 Run 业务状态不同维度）：业务状态由
``status`` 持有；活动执行 task 的执行占用由 ``execution_token`` 持有
（可空；每生命周期重新生成、不可猜测）。同 Thread 守卫谓词为
"存在 nonterminal Run **或** 持有租约的 Run"——Run 行落 terminal（含被
另一实例取消）时业务状态不再占用，但只要原执行 task 未收敛、租约仍在，
Thread 就不放行；只有持有租约的 task 自身（经 CAS）或显式孤儿回收才能
释放。

依赖方向：``runtime`` 定义端口；infrastructure/persistence 实现端口
（MySQL ``MySqlRunStore``）；Harness 只依赖端口，不依赖具体实现。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol, runtime_checkable

from Agent.core.contracts import RunStatus
from Agent.runtime.types import InteractionRequest

__all__ = ["PersistedRun", "RunLifecycleStore", "RUN_KIND_GENERATION",
           "ThreadCounters"]

# Run 种类词表（v7 ``runs.run_kind``）：``None`` = 存量行/普通对话 Run；
# ``generation`` = 旅行候选行程生成 Run（复用同一 Run 生命周期与状态机，
# 不另造脱离 Run 的后台任务系统）。新增种类走显式词表扩展。
RUN_KIND_GENERATION = "generation"


@dataclass(frozen=True)
class ThreadCounters:
    """Run 终态时结算到 Thread 的四个执行计数（T2-9）。

    ``model_steps``/``tool_rounds`` 取 LoopResult 既有字段；
    ``interaction_rounds`` = 本 Run 已完成的问答轮数；
    ``question_count`` = 本 Run 提出的问题数（T2 阶段恒等于
    ``interaction_rounds``——批量问题 T3 才引入「一轮多问」）。
    全部为非负整数；负值/非整数在构造期拒绝（fail-closed）。
    """

    model_steps: int = 0
    tool_rounds: int = 0
    interaction_rounds: int = 0
    question_count: int = 0

    def __post_init__(self) -> None:
        for name in ("model_steps", "tool_rounds", "interaction_rounds",
                     "question_count"):
            value = getattr(self, name)
            if isinstance(value, bool) or not isinstance(value, int) or value < 0:
                raise ValueError(f"ThreadCounters.{name} 必须是非负整数")


@dataclass(frozen=True)
class PersistedRun:
    """持久化 Run 行的最小不可变视图（进程间唯一可交换的 Run 状态）。"""

    run_id: str
    thread_id: str
    user_id: str
    status: RunStatus
    created_at: str
    updated_at: str
    # pending interaction 的 §6 正式序列化表示（waiting_for_user 时非空）。
    interaction: InteractionRequest | None = None
    # 终态错误摘要（error_code 为 §8 词表值字符串；不携带堆栈/内部正文）。
    error_code: str | None = None
    error_message: str | None = None
    # 执行租约令牌（执行占用维度；与 status 业务状态不同维度）。活动执行
    # task 的每生命周期随机令牌（不可猜测）；停放 waiting/终态且 task 收敛
    # 后为 NULL。释放只能经持有者 CAS（run_id + token 条件）或显式孤儿回收。
    execution_token: str | None = None
    # Run 种类（v7 ``runs.run_kind``；None = 存量行/普通对话 Run）。
    run_kind: str | None = None
    # Versioned safe completion intent; NULL means legacy/unproven, never inferred.
    completion_event: str | None = None

    @property
    def is_terminal(self) -> bool:
        return self.status in {
            RunStatus.COMPLETED, RunStatus.FAILED, RunStatus.CANCELLED,
        }


@runtime_checkable
class RunLifecycleStore(Protocol):
    """Run 生命周期持久化协议（状态推进经乐观并发转换）。

    语义约束（实现方必须遵守，测试固化）：
    - ``create``：run_id 重复必须失败（同一 Run 不允许第二行）；
    - ``transition``：仅当当前状态等于 ``expected_status`` 时推进到
      ``target_status`` 并返回 True；不匹配返回 False（terminal 不可改写，
      并发终结收敛于此）；``pending_interaction``/``error_*`` 随转换原子写入
      （未提供时不修改）；
    - 查询按 run_id / thread / interaction 精确参数化；跨 owner 数据不做
      静默改写。
    """

    def create(self, run: PersistedRun) -> None:
        """登记一条新 Run；run_id 重复必须失败。"""
        ...  # pragma: no cover

    def create_if_thread_free(
        self, run: PersistedRun
    ) -> PersistedRun | None:
        """同 Thread 单 nonterminal Run 守卫的持久化写入路径。

        在一个原子事务内：若该 Thread 已有占用 Run（nonterminal 状态，**或**
        仍持有执行租约 ``execution_token``——如原执行 task 尚未收敛的已取消
        Run）则**不创建**并返回该占用 Run（调用方翻译为 ``THREAD_BUSY``）；
        否则创建（连同 ``run.execution_token`` 执行租约原子写入）并返回
        ``None``。并发窗口经行锁/间隙锁串行化。

        多占用行并存时的报告选择（如崩溃残留使 ``running+租约`` 与
        ``terminal+残留租约`` 共存）：**优先 nonterminal 行**（真正阻塞
        Thread 的 Run）；选择仍需打破平局时按 ``(created_at, run_id)``
        确定性取最前——同一持久状态多次守卫查询报告同一行。
        """
        ...  # pragma: no cover

    def get(self, run_id: str) -> PersistedRun | None:
        """按 run_id 读取；不存在返回 ``None``。"""
        ...  # pragma: no cover

    def find_nonterminal_by_thread(self, thread_id: str) -> PersistedRun | None:
        """返回该 Thread 的非终端 Run（queued/running/waiting_for_user）；
        至多一个（同 Thread 单 nonterminal Run 守卫由写入侧保证）。"""
        ...  # pragma: no cover

    def find_by_interaction(self, interaction_id: str) -> PersistedRun | None:
        """按 pending interaction_id 精确查找 Run；不存在返回 ``None``。"""
        ...  # pragma: no cover

    def latest_by_thread(self, thread_id: str) -> PersistedRun | None:
        """返回该 Thread 最近创建的 Run（recover_thread 的 latest_run_id）。"""
        ...  # pragma: no cover

    def transition(
        self,
        run_id: str,
        *,
        expected_status: RunStatus,
        target_status: RunStatus,
        pending_interaction: InteractionRequest | None = ...,
        error_code: str | None = ...,
        error_message: str | None = ...,
        execution_token: str | None = None,
        completion_event: str | None = ...,
    ) -> bool:
        """乐观并发状态推进：expected 匹配才写入 target。

        非空execution_token同时作为尝试围栏；旧尝试不能推进新尝试的状态。
        Returns:
            True=推进成功；False=状态或非空令牌不匹配。
        """
        ...  # pragma: no cover

    def acquire_recovery(self, run_id: str, *, actor_user_id: str,
                         expected_token: str | None, execution_token: str) -> bool:
        """CAS running ordinary Run after the caller proves exclusive site ownership."""
        ...  # pragma: no cover

    def acquire_resume(
        self, run_id: str, *, execution_token: str
    ) -> bool:
        """resume 准入（单事务原子）：waiting_for_user→running + 清除
        pending interaction + 取得新生命周期的执行租约。

        仅当Run处于waiting_for_user且旧execution_token已释放时成功（并发
        resume/cancel 先行即失败返回 False）；新令牌随状态推进原子写入。
        Returns:
            True=resume 准入成功（调用方据此创建恢复执行 task）；
            False=状态已被并发改写（统一拒绝，不暴露细节）。
        """
        ...  # pragma: no cover

    def release_execution_lease(
        self, run_id: str, execution_token: str
    ) -> bool:
        """释放执行租约（**持有者唯一释放路径**；CAS 防误释放）。

        仅当行内令牌与持有者令牌一致时清空（run_id + token 条件更新）：
        持有者只能释放自己持有的租约，不可能误释放同 Run 新生命周期或
        其他 Run 的占用。重复释放幂等（令牌已不匹配返回 False）。
        Returns:
            True=本次调用释放了租约；False=令牌不匹配（已释放/非持有者）。
        """
        ...  # pragma: no cover

    def fail_orphaned_executing(
        self, *, error_code: str, error_message: str
    ) -> list[str]:
        """孤儿终态与执行租约回收策略（显式调用）：把 executing 中
        （queued/running）状态且不属于任何活动执行者的 Run 落终态
        （queued→cancelled、running→failed），**同一事务内清空其执行
        租约**；并清扫 terminal 但仍残留租约的行（执行者崩溃于 terminal
        转换与租约释放之间的窗口）。waiting_for_user（合法停放）不触碰。
        返回落终态的 run_id（可审计；租约清扫不改变状态、不计入）。
        调用时机由部署方显式决定（如进程重启后、任何执行者开始工作之前
        ——该窗口内任何租约均为孤儿），不由本方法自动判定归属。
        """
        ...  # pragma: no cover

    def clear_thread(self, thread_id: str) -> int:
        """按 Thread 定向删除 Run 行（Thread deletion 协调语义的内部组成）；
        **不提供全表清空方法**。返回删除行数。"""
        ...  # pragma: no cover
