# -*- coding: utf-8 -*-
"""Harness Runtime 命令、句柄与快照类型。

- ``StartRunCommand`` / ``ResumeInteractionCommand``：harness 入口参数；
- ``RunHandle`` / ``RunSnapshot`` / ``RecoverySnapshot``：返回给调用方的最小视图；
- ``InteractionRequest``：pending interaction 的可序列化请求（不包含 raw
  chain-of-thought 或内部 prompt）。
"""

from __future__ import annotations

import hashlib
import json
import uuid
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
    new_run_id,
    utc_now,
)
from Agent.threads import RecoveryState

__all__ = [
    "StartRunCommand",
    "ResumeInteractionCommand",
    "InteractionRequest",
    "RunHandle",
    "RunSnapshot",
    "RecoverySnapshot",
    "interaction_expired",
]


@dataclass(frozen=True)
class StartRunCommand:
    """启动一次 Run 的命令（校验 ownership 后创建 canonical Run）。"""

    thread_id: str
    user_input: str
    actor_user_id: str
    metadata: dict[str, Any] = field(default_factory=dict)
    execution_context: Mapping[str, Any] = field(default_factory=dict)
    request_id: str | None = None

    def resolve_run_id(self) -> str:
        """仅同一主体在同一会话重送同一请求时才寻址原 Run。"""
        if self.request_id is None:
            return new_run_id()
        identity = json.dumps([self.actor_user_id, self.thread_id, self.request_id])
        return str(uuid.uuid5(uuid.UUID("21e4fd5a-73dc-4cc8-b4f5-04628311a6fc"), identity))

    def submission_provenance(self) -> dict | None:
        # 材料和工具选择也用于恢复原权限范围。普通请求保留既有摘要格式。
        scope = self.execution_context.get("scope")
        binding = {"scope": scope} if scope is not None else {}
        if self.request_id is None:
            return binding or None
        # 只绑定原始委托。重送时服务端的收藏、业务快照和执行租约都可能变化。
        body = json.dumps([self.user_input, self.metadata.get("submission")], sort_keys=True)
        return {**binding, "submission_digest": hashlib.sha256(body.encode()).hexdigest()}

    def existing_handle(self, run, status: RunStatus, transcript) -> RunHandle:
        from Agent.runtime.execution.errors import HarnessRuntimeError

        if (run.thread_id == self.thread_id and run.user_id == self.actor_user_id
                and self.request_id is not None and run.run_id == self.resolve_run_id()):
            for message in transcript.list_messages(self.thread_id):
                if (message.message_id == f"msg-{run.run_id}-u" and message.run_id == run.run_id
                        and message.content == self.user_input
                        and message.provenance == self.submission_provenance()):
                    return RunHandle(run_id=run.run_id, thread_id=self.thread_id, status=status)
        # 占用行提交而用户消息尚未写入的窗口也不能再执行，或把原结果交给不同委托。
        raise HarnessRuntimeError.from_error(
            code=ErrorCode.VALIDATION_ERROR,
            message="该请求标识已被使用，暂时无法核对为同一委托。请先查看本次对话进度。")

    def __post_init__(self) -> None:
        if not isinstance(self.execution_context, Mapping):
            raise TypeError('execution_context 必须为映射')
        object.__setattr__(self, 'execution_context', freeze_immutable_value(self.execution_context))


@dataclass(frozen=True)
class ResumeInteractionCommand:
    """恢复同一 pending interaction 的命令（button value 或 free text）。

    批量形态：``answer``（单题旧形态）与 ``answers``（``[{id, answer}]``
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
    #: 仅在 ``acquire_resume`` 原子准入成功之后、执行循环启动之前调用的
    #: 可选异步回调（用于把已准入的答案落规划草稿）。返回值可带
    #: ``status`` 以合并到恢复执行上下文。失败由 harness 降级记录，不阻断恢复。
    after_admission: Any = None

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
    """一次 pending interaction 的可序列化请求。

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
    # 模型经 ``ask_user`` 工具提问时的呈现元数据。带默认值——``run_store``
    # 的 JSON 列 ``asdict``/``**payload`` 双向兼容存量行（无字段的旧行按
    # False/True 读出）。
    multi_select: bool = False
    allow_free_text: bool = True
    # 本问题对应的规划字段名（模型自报，可选）。带默认值——``run_store``
    # 的 JSON 列 ``asdict``/``**payload`` 双向兼容存量行（旧行读出空串，
    # 语义=未声明，服务端据此不写草稿）。
    field: str = ""
    # 批量题目（原始映射元组，形如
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
    """该交互是否已过期。

    ``expiry_at`` 为空（或缺字段）表示**不自动过期**——当前所有装配点都
    不设置过期时间，因此该判定眼下恒为 False；保留它是为了让
    ``INTERACTION_EXPIRED`` 在将来配置过期策略时真实可达。两个 harness 的
    resume 路径共用本判定，避免一处实现、一处漏判。

    取属性用 ``getattr``：内存 harness 的 Run 记录允许存放鸭子类型对象。
    存储值可能是无时区的朴素时间（JSON 往返后时区信息取决于写入方），
    故按 UTC 归一化后再比较，避免 aware 与 naive 相减抛 TypeError。
    """
    expiry = getattr(interaction, "expiry_at", None)
    if expiry is None:
        return False
    if expiry.tzinfo is None:
        expiry = expiry.replace(tzinfo=timezone.utc)
    return (now or utc_now()) >= expiry


@dataclass(frozen=True)
class RunHandle:
    """start_run/resume_interaction 的返回句柄。"""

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
    # Run 种类（随活动 Run 发现端点透出，供前端区分对话/生成恢复路径；
    # None=普通对话 Run）
    run_kind: str | None = None


@dataclass(frozen=True)
class RecoverySnapshot:
    """recover_thread 的返回快照（只含 continuation 引用）。"""

    thread_id: str
    status: ThreadStatus
    recovery_state: RecoveryState | None
    latest_run_id: str | None
    updated_at: datetime = field(default_factory=utc_now)
