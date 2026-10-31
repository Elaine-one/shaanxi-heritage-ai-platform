# -*- coding: utf-8 -*-
"""Harness Runtime 命令、句柄与快照类型（正式规格 §4/§6）。

- ``StartRunCommand`` / ``ResumeInteractionCommand``：harness 入口参数；
- ``RunHandle`` / ``RunSnapshot`` / ``RecoverySnapshot``：返回给调用方的最小视图；
- ``InteractionRequest``：pending interaction 的可序列化请求（§6：不包含
  raw chain-of-thought 或内部 prompt）。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
from collections.abc import Sequence
from typing import Any, Mapping

from Agent.core.contracts.immutable import freeze_immutable_value

from Agent.core.contracts import (
    ErrorCode,
    RunStatus,
    ThreadStatus,
    new_interaction_id,
    utc_now,
)
from Agent.threads import RecoveryState

__all__ = [
    "StartRunCommand",
    "StartGenerationCommand",
    "ResumeInteractionCommand",
    "InteractionRequest",
    "RunHandle",
    "RunSnapshot",
    "RecoverySnapshot",
    "interaction_expired",
]


@dataclass(frozen=True)
class StartRunCommand:
    """启动一次 Run 的命令（§4：校验 ownership 后创建 canonical Run）。"""

    thread_id: str
    user_input: str
    actor_user_id: str
    metadata: dict[str, Any] = field(default_factory=dict)
    execution_context: Mapping[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not isinstance(self.execution_context, Mapping):
            raise TypeError('execution_context 必须为映射')
        object.__setattr__(self, 'execution_context', freeze_immutable_value(self.execution_context))


@dataclass(frozen=True)
class StartGenerationCommand:
    """启动一次旅行候选生成 Run 的命令（B07-C11-E；复用 canonical Run）。

    生成 Run（``run_kind="generation"``）走同一 Run 生命周期、状态机、
    Thread 守卫与取消语义（不另造后台任务系统）；无 ``user_input``
    （用户动作是"开始生成路线"，不追加对话消息）。

    ``expected_entry_status``（B07-C13）：start 校验通过时刻的草稿状态
    快照——runner 以快照做入口 CAS，执行时草稿状态已变（并发接受/最终
    确认/编辑抢先）则 Run 失败且不推进草稿（单胜者归用户动作）。
    ``None`` 仅允许测试替身兼容（生产路径必须携带快照）。
    """

    thread_id: str
    actor_user_id: str
    expected_entry_status: str | None = None
    metadata: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class ResumeInteractionCommand:
    """恢复同一 pending interaction 的命令（§6：button value 或 free text）。

    T3 批量形态：``answer``（单题旧形态）与 ``answers``（``[{id, answer}]``
    批量新形态）**只能取一**——同时提供/都缺 → ``VALIDATION_ERROR``（由
    调用方经 ``interaction_batch.answers_from_payload`` 判定，本类只承载）。
    """

    interaction_id: str
    answer: str | None = None
    actor_user_id: str = ""
    run_id: str | None = None  # 冗余标识；恢复时以 interaction 绑定 run 为准
    metadata: dict[str, Any] = field(default_factory=dict)
    execution_context: Mapping[str, Any] = field(default_factory=dict)
    #: 批量答案（与 ``answer`` 互斥）；元素形如 ``{"id": ..., "answer": ...}``。
    answers: tuple[Mapping[str, Any], ...] | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.execution_context, Mapping):
            raise TypeError('execution_context 必须为映射')
        object.__setattr__(self, 'execution_context', freeze_immutable_value(self.execution_context))
        if self.answers is not None:
            if not isinstance(self.answers, (list, tuple)):
                raise TypeError('answers 必须是序列')
            object.__setattr__(self, 'answers', tuple(
                freeze_immutable_value(dict(item)) for item in self.answers))


@dataclass(frozen=True)
class InteractionRequest:
    """一次 pending interaction 的可序列化请求（§6）。

    明确禁止包含 raw chain-of-thought 或内部 prompt text。
    """

    interaction_id: str
    run_id: str
    thread_id: str
    type: str
    prompt: str
    options: list[str] = field(default_factory=list)
    created_at: datetime = field(default_factory=utc_now)
    expiry_at: datetime | None = None
    # B07-C22 二期：模型经 ``ask_user`` 工具提问时的呈现元数据。
    # 带默认值——``run_store`` 的 JSON 列 ``asdict``/``**payload`` 双向
    # 兼容存量行（无字段的旧行按 False/True 读出）。
    multi_select: bool = False
    allow_free_text: bool = True
    # B07-C28：本问题对应的规划字段名（模型自报，可选）。带默认值——
    # ``run_store`` 的 JSON 列 ``asdict``/``**payload`` 双向兼容存量行
    # （旧行读出空串，语义=未声明，服务端据此不写草稿）。
    field: str = ""
    # T3 批量题目（原始映射元组，形如
    # {"id","prompt","options","multi_select","allow_free_text","field"}）。
    # 空 = 旧单题现场（顶层字段即该题）；非空时顶层 prompt 由第一题派生，
    # 旧消费者（SSE/Transcript 摘要）仍可读。序列化经 asdict/JSON 往返无损。
    questions: tuple[Mapping[str, Any], ...] = ()

    @classmethod
    def create(
        cls,
        *,
        run_id: str,
        thread_id: str,
        type: str,
        prompt: str,
        options: list[str] | None = None,
        expiry_at: datetime | None = None,
        multi_select: bool = False,
        allow_free_text: bool = True,
        field: str = "",
        questions: Sequence[Mapping[str, Any]] = (),
    ) -> "InteractionRequest":
        return cls(
            interaction_id=new_interaction_id(),
            run_id=run_id,
            thread_id=thread_id,
            type=type,
            prompt=prompt,
            options=options or [],
            expiry_at=expiry_at,
            multi_select=multi_select,
            allow_free_text=allow_free_text,
            field=field,
            questions=tuple(dict(item) for item in questions),
        )


def interaction_expired(
    interaction: InteractionRequest, *, now: datetime | None = None
) -> bool:
    """该交互是否已过期（§6：interaction 必须携带 expiry policy）。

    ``expiry_at`` 为空（或缺字段）表示**不自动过期**——这是当前所有装配点
    的取值，故此判定眼下恒为 False；它把契约已声明的字段落到实处，使
    ``INTERACTION_EXPIRED`` 在将来任何策略开始设置该字段时真的可产生，
    而不是一个永远不可达的必需错误码。两个 harness 的 resume 路径共用本
    判定，避免"一处实现、一处漏判"。

    取属性用 ``getattr``：内存 harness 的 Run 记录允许存放鸭子类型对象
    （同处既有代码即以 ``getattr(interaction, "interaction_id", None)`` 取键）。
    存储值可能是无时区的朴素时间（JSON 往返后时区信息取决于写入方），
    故按 UTC 归一化后再比较——否则 aware 与 naive 相减会直接抛 TypeError。
    """
    expiry = getattr(interaction, "expiry_at", None)
    if expiry is None:
        return False
    if expiry.tzinfo is None:
        expiry = expiry.replace(tzinfo=timezone.utc)
    return (now or utc_now()) >= expiry


@dataclass(frozen=True)
class RunHandle:
    """start_run/resume_interaction 的返回句柄（§4）。"""

    run_id: str
    thread_id: str
    status: RunStatus
    interaction: InteractionRequest | None = None


@dataclass(frozen=True)
class RunSnapshot:
    """get_run/cancel_run 的返回快照（对调用方的只读视图）。"""

    run_id: str
    thread_id: str
    status: RunStatus
    created_at: datetime
    updated_at: datetime
    interaction: InteractionRequest | None = None
    error_code: ErrorCode | None = None
    error_message: str | None = None
    # Run 种类（v7；B07-C16 随活动 Run 发现端点透出，供前端区分
    # 对话/生成恢复路径；None=普通对话 Run）
    run_kind: str | None = None


@dataclass(frozen=True)
class RecoverySnapshot:
    """recover_thread 的返回快照（§3.2：只含 continuation 引用）。"""

    thread_id: str
    status: ThreadStatus
    recovery_state: RecoveryState | None
    latest_run_id: str | None
    updated_at: datetime = field(default_factory=utc_now)
