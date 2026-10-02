# -*- coding: utf-8 -*-
"""v1.0 Context Assembly 唯一契约（正式规格 §7.1 / 决策 D-08）。

这是 ``ContextRequest / ContextOutput / AssemblyBudget / ContextAssembler``
的**唯一公共归属**：核心依赖注入边界（``HarnessDependencies.context_assembler``）
必须引用本模块协议（``ContextRequest -> ContextOutput``），不再使用
``Mapping[str, Any] -> Any`` 占位。`Agent/context/v1_context.py` 只保留
实现（``PriorityContextAssembler``）并从本模块导入类型。

Owner 边界：
- Full Transcript 由 B02 Transcript owner 持有；Context 只携带
  ``recent_window_refs``（message_id 引用）与 ``summary_reference``；
- plan/revision 仅以稳定 ID 引用进入；用户偏好来自 personalization；
  知识证据来自 knowledge；
- 禁止字段（HTTP request、auth object、service client、raw SSE、可变全局
  对象、完整检索缓存、完整 Transcript 正文）由 ``extra="forbid"`` +
  ``model_validator`` 防绕过共同保证。

依赖方向：本模块只依赖 ``pydantic`` 与 ``core.contracts.protocols``
（``freeze_immutable_value``/``unfreeze_json``），不 import
``Agent/context``、旧业务模块或 HTTP/API 层。``memory_facts`` /
``knowledge_evidence`` 的类型校验在 validator 内延迟 import，避免与
personalization/knowledge 的循环依赖。
"""

from __future__ import annotations

import re
from enum import Enum
from typing import Any, Protocol, Sequence, runtime_checkable

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    field_serializer,
    field_validator,
    model_validator,
)

from .identities import validate_id
from .immutable import freeze_immutable_value, unfreeze_json

__all__ = [
    "ContextSource",
    "MessageReference",
    "SummaryReference",
    "ContextRequest",
    "ContextOutput",
    "AssemblyBudget",
    "ContextAssembler",
    "ResolvedTranscriptMessage",
    "TranscriptContextResolver",
    "TranscriptResolutionError",
]

# canonical message_id 形态（与 B01/B02 体系一致）：
# - 纯小写 UUID（B01 new_message_id）
# - B02/B03 产物：msg-<uuid>-<suffix>（suffix 为字母数字/连字符）
_MESSAGE_ID_PATTERN: re.Pattern[str] = re.compile(
    r"^(?:[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"
    r"|msg-[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}-[a-z0-9]+)$"
)

# resolver 产物 role 词表（与 Transcript MessageRole 值域对齐；严格成员校验，
# 不做大小写归一化，非法 role 一律 fail-closed）。
_RESOLVED_ROLE_VALUES: frozenset[str] = frozenset(
    {"user", "assistant", "system", "tool"}
)


class ContextSource(str, Enum):
    """进入模型上下文各来源的唯一 owner 标识。"""

    SYSTEM_INSTRUCTION = "system_instruction"
    USER_INPUT = "user_input"
    ACTIVE_SKILL = "active_skill"
    RECOVERY = "recovery"
    USER_MEMORY = "user_memory"
    KNOWLEDGE = "knowledge"
    TRANSCRIPT_WINDOW = "transcript_window"


class MessageReference(BaseModel):
    """稳定、可验证的 Transcript message 引用（带 Thread owner，禁止承载正文）。

    必须携带所属 ``thread_id``（owner 绑定），并接受 canonical message_id
    形态（B01 纯小写 UUID，或 B02/B03 的 ``msg-<uuid>-<suffix>``）；
    自然语言段落/任意文本/跨 Thread 引用（由 ContextRequest owner 校验）被拒绝。
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    thread_id: str = Field(min_length=1, description="所属 Thread（canonical thread_id）")
    message_id: str = Field(min_length=1)

    @field_validator("thread_id")
    @classmethod
    def _thread_must_be_canonical(cls, value: str) -> str:
        return validate_id("thread_id", value)

    @field_validator("message_id")
    @classmethod
    def _must_be_canonical_message_id(cls, value: str) -> str:
        if not _MESSAGE_ID_PATTERN.match(value):
            raise ValueError(
                "message reference 必须是 canonical message_id"
                "（UUID 或 msg-<uuid>-<suffix>），收到任意文本/正文"
            )
        return value


class SummaryReference(BaseModel):
    """可追溯、非正文的 summary reference（禁止承载摘要或 Transcript 正文）。

    至少表达：Thread（owner）+ Transcript sequence 范围 + summary identity。
    实际摘要正文的加载依赖后续 owner/repository 协议（未完成，见实施记录）。
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    thread_id: str = Field(min_length=1, description="canonical thread_id")
    from_sequence: int = Field(ge=1, description="覆盖 Transcript sequence 起点")
    to_sequence: int = Field(ge=1, description="覆盖 Transcript sequence 终点")
    summary_id: str = Field(min_length=1, description="稳定 summary 标识")

    @field_validator("thread_id")
    @classmethod
    def _thread_must_be_canonical(cls, value: str) -> str:
        return validate_id("thread_id", value)

    @field_validator("summary_id")
    @classmethod
    def _summary_must_be_canonical(cls, value: str) -> str:
        return validate_id("artifact_id", value)

    @model_validator(mode="after")
    def _range_valid(self) -> "SummaryReference":
        if self.from_sequence > self.to_sequence:
            raise ValueError("from_sequence 不得大于 to_sequence")
        return self


class ResolvedTranscriptMessage(BaseModel):
    """TranscriptContextResolver 的单条解析产物（窗口正文投影 + provenance）。

    仅表达一条已获授权进入本次模型上下文的消息：canonical message_id、
    role（与 Transcript MessageRole 词表一致）、sequence 与正文 content。
    它是 ContextAssembler 渲染 TRANSCRIPT_WINDOW 段的直接输入，只存在于
    assembler 投影内——**禁止**写入 ContextRequest / Recovery State /
    Plan / Revision / RuntimeEvent / 数据库新字段；Full Transcript 唯一
    真相源仍是 TranscriptRepository。
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    message_id: str = Field(min_length=1)
    role: str = Field(
        description="user/assistant/system/tool（与 MessageRole 词表一致）"
    )
    sequence: int = Field(ge=1, description="Transcript 内单调递增 sequence")
    content: str = Field(description="消息正文（仅投影进模型输入，禁止落库）")

    @field_validator("message_id")
    @classmethod
    def _must_be_canonical_message_id(cls, value: str) -> str:
        if not _MESSAGE_ID_PATTERN.match(value):
            raise ValueError(
                "resolved transcript message 必须是 canonical message_id"
                "（UUID 或 msg-<uuid>-<suffix>）"
            )
        return value

    @field_validator("role")
    @classmethod
    def _role_must_be_known(cls, value: str) -> str:
        if value not in _RESOLVED_ROLE_VALUES:
            raise ValueError(
                "resolved transcript message role 必须属于 "
                "user/assistant/system/tool"
            )
        return value


class AssemblyBudget(BaseModel):
    """唯一 assembly budget（D-08：单一 owner，禁止多点裁剪）。"""

    model_config = ConfigDict(frozen=True)

    total_tokens: int = Field(gt=0)
    per_source_tokens: dict[ContextSource, int] = Field(
        description="每来源最大 token（缺失来源按共享默认）"
    )
    default_per_source: int = Field(default=2000, gt=0)

    @model_validator(mode="after")
    def _freeze_per_source(self) -> "AssemblyBudget":
        object.__setattr__(
            self, "per_source_tokens",
            freeze_immutable_value(self.per_source_tokens),
        )
        return self

    @field_serializer("per_source_tokens", when_used="json")
    def _ser_per_source(self, value: Any) -> Any:
        return unfreeze_json(value)


class ContextRequest(BaseModel):
    """一次上下文组装的输入（明确来源 owner；禁止敏感对象与 Any 绕过）。

    引用字段已收窄：``recent_window_refs`` 只接受 :class:`MessageReference`
    （canonical message_id），``summary_reference`` 只接受
    :class:`SummaryReference`（非正文），``plan_id``/``revision_id`` 只接受
    canonical UUID 形态（经 :func:`validate_id`）——完整 Transcript 正文、
    自然语言段落伪装引用均在构造期被拒绝。
    """

    model_config = ConfigDict(extra="forbid")

    thread_id: str = Field(min_length=1, description="canonical thread_id（owner）")
    # Transcript 内容解析（TranscriptContextResolver）的 owner 校验输入；
    # 不承载正文（禁止字段边界不变），None 时窗口内容解析必然 fail-closed。
    actor_user_id: str | None = Field(default=None)
    user_input: str = Field(default="")
    recent_window_refs: list[MessageReference] = Field(
        default_factory=list, description="近期 message 引用（非全文）"
    )
    summary_reference: SummaryReference | None = Field(default=None)
    plan_id: str | None = Field(default=None)
    revision_id: str | None = Field(default=None)
    active_skill_refs: list[str] = Field(default_factory=list)
    # 渐进披露的正文：**仅**本次选中的 active skill 的 instruction + output_rule
    # 才会进这里；未激活技能的指令不得进入模型输入（§7.2）。与 refs 分开承载，
    # 便于 refs 单独用于 provenance/审计而不夹带长文本。
    active_skill_instructions: list[str] = Field(default_factory=list)
    # 元素在 validator 内延迟校验为 UserMemoryFact / KnowledgeEvidence；
    # 声明为 list[Any] 仅为避免 import 循环，运行时严格 isinstance 收窄。
    memory_facts: list[Any] = Field(default_factory=list)
    knowledge_evidence: list[Any] = Field(default_factory=list)
    budget: AssemblyBudget

    @field_validator("thread_id")
    @classmethod
    def _thread_must_be_canonical(cls, value: str) -> str:
        return validate_id("thread_id", value)

    @model_validator(mode="after")
    def _freeze_and_guard(self) -> "ContextRequest":
        object.__setattr__(self, "recent_window_refs",
                           tuple(self.recent_window_refs))
        object.__setattr__(self, "active_skill_refs",
                           freeze_immutable_value(self.active_skill_refs))
        object.__setattr__(self, "active_skill_instructions",
                           freeze_immutable_value(self.active_skill_instructions))
        object.__setattr__(self, "memory_facts", tuple(self.memory_facts))
        object.__setattr__(self, "knowledge_evidence", tuple(self.knowledge_evidence))
        return self

    @model_validator(mode="after")
    def _validate_reference_owner(self) -> "ContextRequest":
        """所有带 Thread owner 的引用必须与当前 ContextRequest.thread_id 一致。

        跨 Thread 引用（MessageReference.thread_id / SummaryReference.thread_id
        不等于 ContextRequest.thread_id）必须在构造期抛 ValidationError；
        不得静默覆盖、自动改写、过滤或降级为 None。
        """
        for ref in self.recent_window_refs:
            if ref.thread_id != self.thread_id:
                raise ValueError(
                    f"recent_window_refs 中 MessageReference 属于 "
                    f"{ref.thread_id!r}，与 ContextRequest.thread_id "
                    f"{self.thread_id!r} 不一致（跨 Thread 引用被拒绝）"
                )
        if self.summary_reference is not None:
            if self.summary_reference.thread_id != self.thread_id:
                raise ValueError(
                    f"summary_reference 属于 {self.summary_reference.thread_id!r}，"
                    f"与 ContextRequest.thread_id {self.thread_id!r} 不一致"
                    f"（跨 Thread 引用被拒绝）"
                )
        return self

    @field_validator("plan_id")
    @classmethod
    def _plan_must_be_canonical(cls, value: str | None) -> str | None:
        return validate_id("plan_id", value) if value is not None else None

    @field_validator("revision_id")
    @classmethod
    def _revision_must_be_canonical(cls, value: str | None) -> str | None:
        return validate_id("revision_id", value) if value is not None else None

    @model_validator(mode="after")
    def _guard_memory_facts(self) -> "ContextRequest":
        from Agent.personalization import UserMemoryFact
        for fact in self.memory_facts:
            if not isinstance(fact, UserMemoryFact):
                raise ValueError(
                    f"memory_facts 只接受 UserMemoryFact，收到 {type(fact).__name__}"
                )
        return self

    @model_validator(mode="after")
    def _guard_knowledge_evidence(self) -> "ContextRequest":
        from Agent.knowledge import KnowledgeEvidence
        for evidence in self.knowledge_evidence:
            if not isinstance(evidence, KnowledgeEvidence):
                raise ValueError(
                    f"knowledge_evidence 只接受 KnowledgeEvidence，"
                    f"收到 {type(evidence).__name__}"
                )
        return self

    @field_serializer("recent_window_refs", "active_skill_refs",
                      "active_skill_instructions",
                      "memory_facts", "knowledge_evidence", when_used="json")
    def _ser_lists(self, value: Any) -> Any:
        return unfreeze_json(value)


class ContextOutput(BaseModel):
    """组装结果：有序 sections、token 统计与裁剪/降级记录（递归不可变）。"""

    model_config = ConfigDict(frozen=True)

    thread_id: str = Field(min_length=1)
    sections: list[dict[str, Any]] = Field(
        description="有序 [{\"source\": ContextSource, \"text\": str, \"provenance\": {...}}]"
    )
    total_tokens: int = Field(ge=0)
    trimmed_sources: list[str] = Field(default_factory=list)
    dropped_sources: list[str] = Field(default_factory=list)

    @model_validator(mode="after")
    def _freeze_nested(self) -> "ContextOutput":
        object.__setattr__(self, "sections",
                           freeze_immutable_value(self.sections))
        object.__setattr__(self, "trimmed_sources",
                           freeze_immutable_value(self.trimmed_sources))
        object.__setattr__(self, "dropped_sources",
                           freeze_immutable_value(self.dropped_sources))
        return self

    @field_serializer("sections", "trimmed_sources", "dropped_sources",
                      when_used="json")
    def _ser_nested(self, value: Any) -> Any:
        return unfreeze_json(value)

    @property
    def ordered_text(self) -> str:
        """按优先级拼接为 model input 文本（供后续模型步骤）。"""
        return "\n".join(s["text"] for s in self.sections if s["text"])


@runtime_checkable
class ContextAssembler(Protocol):
    """唯一 model-input 组装职责（收窄 B01 占位；§7.1）。"""

    def assemble(self, request: ContextRequest) -> ContextOutput:
        """组装有预算、带 provenance 的 model input；不写第二份 conversation truth。"""
        ...  # pragma: no cover


class TranscriptResolutionError(ValueError):
    """Transcript 内容解析失败的统一安全错误（fail-closed；B07-C4 修正批次）。

    触发场景：引用与 Thread 不一致、跨 owner/跨 Thread、伪造或不存在
    message_id、重复/缺失/顺序错配、actor 缺失或无权读取、Thread 不存在
    或已删除、resolver 返回非法结构。错误文案固定，不泄露受保护 ID 或
    消息正文；运行层复用 ``assemble_run_context`` 既有统一收口将其映射
    为 Run 安全终止。
    """


@runtime_checkable
class TranscriptContextResolver(Protocol):
    """显式、只读、可注入的 Transcript 内容解析边界（§7.1）。

    唯一职责：根据已验证的 ``thread_id``、``actor_user_id`` 与显式
    :class:`MessageReference` 列表，从 Transcript owner
    （TranscriptRepository）只读取得允许进入本次模型上下文的消息正文
    投影。resolver 必须显式构造注入，禁止全局单例、ContextVar 或隐式
    import 旧 Agent / 旧 memory / 旧 conversation service。
    """

    def resolve(
        self,
        *,
        thread_id: str,
        actor_user_id: str,
        references: Sequence[MessageReference],
    ) -> list[ResolvedTranscriptMessage]:
        """只读解析显式引用的消息正文（顺序与 references 一一对应）。

        - 只解析显式传入的 references，禁止按 Thread 全量读取 Transcript；
        - 读取前校验全部引用同 Thread、无重复，且 actor 经既有 owner 边界
          有权读取该 Thread；跨 Thread/跨 owner/伪造/不存在引用、Thread
          已删除一律抛 :class:`TranscriptResolutionError`（fail-closed）；
        - 返回顺序与 references 一致；重复/缺失/顺序错配/非法结构均
          fail-closed，不得静默降级。
        """
        ...  # pragma: no cover
