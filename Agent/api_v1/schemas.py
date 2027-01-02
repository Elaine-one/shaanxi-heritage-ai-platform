# -*- coding: utf-8 -*-
"""Canonical API request/response schema。

- 全部 request/response 使用 Pydantic，``extra="forbid"``；
- 规范 ID 字段经 ``validate_id`` 校验，不接受旧 session_id 或任意文本；
- 不暴露完整内部 Recovery、auth、service client 或敏感数据。
"""

from __future__ import annotations

import re
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from Agent.core.contracts import (
    ID_PATTERN,
    ArtifactStatus,
    RunStatus,
    ThreadStatus,
    validate_id,
)
from Agent.threads import MessageRole

__all__ = [
    "ThreadCreateRequest",
    "ThreadTitleUpdateRequest",
    "ThreadResponse",
    "ThreadListResponse",
    "TranscriptMessageResponse",
    "TranscriptResponse",
    "RunCreateRequest",
    "RunResponse",
    "ActiveRunBrief",
    "PendingInteractionBrief",
    "ThreadActiveRunResponse",
    "CancelRunRequest",
    "ResumeRequest",
    "ArtifactRequest",
    "ArtifactResponse",
    "PlanningFieldUpdate",
    "PlanningDraftCreateRequest",
    "PlanningDraftUpdateRequest",
    "PlanningFavoriteItemResponse",
    "PlanningReadinessResponse",
    "PlanningChoiceCardResponse",
    "PlanningDraftSummaryResponse",
    "PlanningDraftResponse",
    "PlanningBootstrapResponse",
]


class ThreadCreateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    # owner 来自认证后的 actor，不在 body 指定（禁止伪造他人创建）。
    display_metadata: dict[str, Any] = Field(default_factory=dict)


class ThreadTitleUpdateRequest(BaseModel):
    """用户手动重命名对话（服务端持久，优先于自动标题）。"""

    model_config = ConfigDict(extra="forbid")

    title: str = Field(min_length=1, max_length=120)

    @field_validator("title")
    @classmethod
    def _clean_title(cls, value: str) -> str:
        cleaned = " ".join(str(value or "").split()).strip()
        if (not cleaned or len(cleaned) > 120
                or any(not char.isprintable() for char in cleaned)):
            raise ValueError("对话标题需为 1–120 个可见字符")
        return cleaned


class ThreadResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    thread_id: str
    user_id: str
    status: ThreadStatus
    created_at: str
    updated_at: str
    #: 会话列表的辨识摘要：首条用户消息截断（来自既有 Transcript，不额外
    #: 请求模型命名；无消息时为 None，前端回退到通用名称）。
    title: str | None = None

    @field_validator("thread_id")
    @classmethod
    def _tid(cls, v: str) -> str:
        return validate_id("thread_id", v)


class ThreadListResponse(BaseModel):
    """GET /threads 响应：仅本人未删除 Thread，keyset 分页。

    稳定排序 ``(updated_at, thread_id)`` 倒序；``next_cursor`` 为下一页
    起点（``None`` = 已到末尾）。"""

    model_config = ConfigDict(extra="forbid")

    threads: list[ThreadResponse] = Field(default_factory=list)
    next_cursor: str | None = None


class TranscriptMessageResponse(BaseModel):
    """Transcript 单条消息的传输表示（完整无损语义，含 provenance）。"""

    model_config = ConfigDict(extra="forbid")

    message_id: str
    thread_id: str
    sequence: int
    role: MessageRole
    content: str | None = None
    structured_content: dict[str, Any] | None = None
    created_at: str | None
    run_id: str | None = None
    provenance: dict[str, Any] | None = None


class TranscriptResponse(BaseModel):
    """GET /threads/{thread_id}/transcript 响应。

    cursor pagination 仅在传输层：``after`` 为已读到的最大 sequence
    （返回 sequence > after 的消息）；``next_after`` 为下一页起点，
    ``None`` 表示已到末尾。领域 ``TranscriptRepository`` 协议不变。
    """

    model_config = ConfigDict(extra="forbid")

    thread_id: str
    messages: list[TranscriptMessageResponse] = Field(default_factory=list)
    next_after: int | None = None

    @field_validator("thread_id")
    @classmethod
    def _tid(cls, v: str) -> str:
        return validate_id("thread_id", v)


class ReportActionRequirement(BaseModel):
    """UI 报告动作声明的核心要求（来源固定为用户消息）。"""

    model_config = ConfigDict(extra="forbid")

    statement: str = Field(min_length=1, max_length=500)
    kind: str = Field(pattern="^(performance|visit|return|include_heritage|date|other)$")


class ReportActionRequest(BaseModel):
    """Request a report using the plan and requirements displayed to the user."""

    model_config = ConfigDict(extra="forbid")

    purpose: str = Field(pattern="^(draft|executable)$")
    core_requirements: list[ReportActionRequirement] = Field(default_factory=list)
    expected_revision_id: str | None = Field(default=None, min_length=1, max_length=64)
    expected_draft_version: int | None = Field(default=None, strict=True, ge=1)
    # 报告风格受控词表：UI 显式选择时随动作透传；None=未声明（目标侧
    # 默认 professional-handbook，模型声明仅在 UI 未选择时生效）。
    style: str | None = Field(
        default=None, pattern="^(professional-handbook|travel-magazine)$")

    @model_validator(mode="after")
    def require_source_pair(self):
        if (self.expected_revision_id is None) != (self.expected_draft_version is None):
            raise ValueError("工作稿版本与需求版本必须同时提供")
        return self


class KnowledgeTurn(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    question: str = Field(min_length=1, max_length=500)
    answer: str = Field(min_length=1, max_length=1000)


class KnowledgeQuestion(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    question: str = Field(min_length=1, max_length=500)
    previous_turns: list[KnowledgeTurn] = Field(default_factory=list, max_length=3)


class RunScopeRequest(BaseModel):
    """显式材料取代默认历史。工具只可收窄，不能靠提交名称获得权限。"""

    model_config = ConfigDict(extra="forbid")
    message_ids: list[str] = Field(default_factory=list, max_length=32)
    revision_id: str | None = Field(default=None, pattern=ID_PATTERN.pattern)
    allowed_tools: list[str] = Field(default_factory=list, max_length=128)

    @field_validator("allowed_tools", "message_ids")
    @classmethod
    def unique_references(cls, values: list[str]) -> list[str]:
        if len(set(values)) != len(values) or any(not v.strip() or len(v) > 128 for v in values):
            raise ValueError("选择项为空、过长或重复")
        return values


class RunCreateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    user_input: str = Field(min_length=1)
    # 一次明确发送一个键。网络重送沿用原键，主动再次执行用新键。
    request_id: str | None = Field(default=None, pattern=ID_PATTERN.pattern)
    report_action: ReportActionRequest | None = None
    #: 显式继续规划的界面动作。自由文本保留原样，由 Harness 结合当前请求和
    #: 最近一轮的未完成规划结果判定是否接续。
    planning_continue: bool = False
    scope: RunScopeRequest | None = None

    @model_validator(mode="after")
    def single_scope(self) -> "RunCreateRequest":
        if self.scope is not None and (self.planning_continue or self.report_action):
            raise ValueError("指定上下文范围不能同时继续规划或生成报告")
        return self


class RunResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    run_id: str
    thread_id: str
    status: RunStatus
    interaction_id: str | None = None

    @field_validator("run_id")
    @classmethod
    def _rid(cls, v: str) -> str:
        return validate_id("run_id", v)

    @field_validator("thread_id")
    @classmethod
    def _tid(cls, v: str) -> str:
        return validate_id("thread_id", v)


class PendingInteractionBrief(BaseModel):
    """活动 Run 挂起的待答交互（刷新恢复重建用）。

    仅投影前端渲染必需字段；``run_id`` 复用所属 Run（resume 端点路径
    参数）。
    """

    model_config = ConfigDict(extra="forbid")

    interaction_id: str
    run_id: str
    prompt: str
    options: list[str] = []
    multi_select: bool = False
    allow_free_text: bool = True
    # 批量题目（空=单题旧形态）。刷新恢复必须携带——否则前端重建时退化
    # 为单题卡，用户按单题作答会被 answers_count_mismatch 整批拒绝，形成
    # 永久不可答。
    questions: list[dict[str, Any]] = []
    # 规划字段名（单题卡按 field 回写草稿时需要）。
    field: str = ""

    @field_validator("interaction_id")
    @classmethod
    def _iid(cls, v: str) -> str:
        return validate_id("interaction_id", v)


class ActiveRunBrief(BaseModel):
    """活动 Run 的最小视图（刷新恢复）。"""

    model_config = ConfigDict(extra="forbid")

    run_id: str
    status: RunStatus
    # Run 种类（generation=旅行候选生成；None/缺省=普通对话 Run），
    # 前端据此选择恢复路径（生成面板 vs 对话流订阅）。
    run_kind: str | None = None
    # 该 Run 已持久化的最后一个事件 id（Run 内单调）：断线续传时前端以
    # after_event_id/Last-Event-ID 从它之后订阅增量事件；无事件为 0。
    last_event_id: int = 0
    # 挂起中的待答交互（waiting_for_user 时非空）。
    pending_interaction: PendingInteractionBrief | None = None

    @field_validator("run_id")
    @classmethod
    def _rid(cls, v: str) -> str:
        return validate_id("run_id", v)


class ThreadActiveRunResponse(BaseModel):
    """GET /threads/{thread_id}/runs/active 响应。

    ``run`` 为 ``None`` 表示当前无活动 Run（全部终态或从未创建）。
    """

    model_config = ConfigDict(extra="forbid")

    run: ActiveRunBrief | None = None


class ThreadDeleteRequest(BaseModel):
    """删除入口不接受 actor、token、路径或清理范围；多余字段 422。"""

    model_config = ConfigDict(extra="forbid")


class ThreadDeleteResponse(BaseModel):
    """删除请求的访问/清理阶段；访问撤销先于物理清理。"""

    model_config = ConfigDict(extra="forbid")

    thread_id: str
    status: ThreadStatus
    deletion_id: str
    phase: str
    access_revoked: bool = True
    cleanup_complete: bool = False
    blocked_reason: str | None = None
    steps: dict[str, dict] = Field(default_factory=dict)
    counts: dict[str, int] = Field(default_factory=dict)
    failures: list[dict] = Field(default_factory=list)
    attempts: int = 0
    legacy: bool = False
    unknown_counts: list[str] = Field(default_factory=list)
    scope_kind: str | None = None
    history_unproven: bool = False

    @field_validator("thread_id")
    @classmethod
    def _tid(cls, v: str) -> str:
        return validate_id("thread_id", v)


class RetirementResponse(BaseModel):
    """POST /runs/{run_id}/retire：显式退休证明与已删除的站点行数。

    不返回正文、证明原文或私有续传；只暴露计数与稳定标识。
    """

    model_config = ConfigDict(extra="forbid")

    run_id: str
    retirement_id: str
    checkpoint_rows: int = 0
    write_rows: int = 0
    tool_receipts: int = 0
    stage_receipts: int = 0
    already_retired: bool = False

    @field_validator("run_id")
    @classmethod
    def _rid(cls, v: str) -> str:
        return validate_id("run_id", v)


class RecoverRunRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")


class RetireRunRequest(BaseModel):
    """退休入口不接受任何权威/范围参数；多余字段直接 422。"""

    model_config = ConfigDict(extra="forbid")


class CancelRunRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")


class ResumeAnswerItem(BaseModel):
    """批量答案的一项（字段冻结：id + answer）。"""

    model_config = ConfigDict(extra="forbid")

    id: str = Field(min_length=1, max_length=64)
    answer: str = Field(min_length=1)


class ResumeRequest(BaseModel):
    """恢复交互：单题旧形态（``answer``）或批量新形态（``answers``）。

    二者**只能取一**（同时提供或都不提供 → 422；语义级互斥的错误码由
    harness 层出 VALIDATION_ERROR）。批量形态的元素数量/id 必须与挂起现场
    的题目精确配对，任一不符整批拒绝、同批可重试。
    """

    model_config = ConfigDict(extra="forbid")

    answer: str | None = Field(default=None, min_length=1)
    answers: list[ResumeAnswerItem] | None = Field(default=None, min_length=1,
                                                   max_length=16)

    @model_validator(mode="after")
    def _exclusive(self):
        if (self.answer is None) == (self.answers is None):
            raise ValueError("answer 与 answers 只能提供其一")
        return self


class ArtifactRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    format: str = Field(pattern="^(pdf|html)$")


class ArtifactResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    artifact_id: str
    revision_id: str
    plan_id: str
    thread_id: str
    owner_user_id: str
    format: str
    status: ArtifactStatus

    @field_validator("artifact_id")
    @classmethod
    def _aid(cls, v: str) -> str:
        return validate_id("artifact_id", v)


# ── 交互式非遗旅行规划 ─────────────────────────────────────────────────

_HERITAGE_ID_PATTERN = "^heritage-[1-9][0-9]{0,9}$"


class PlanningFieldUpdate(BaseModel):
    """单条受控字段更新（值由 :mod:`Agent.domain.planning_draft.planning` 校验）。"""

    model_config = ConfigDict(extra="forbid")

    field: str = Field(min_length=1, max_length=40)
    value: Any = None
    source: str = Field(pattern="^(user_input|choice_card)$")
    # ``default`` 来源仅由服务端在创建草稿时写入（plan_date），不接受客户端提交。


class PlanningDraftCreateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    thread_id: str
    selected_heritage_ids: list[str] = Field(default_factory=list)

    @field_validator("thread_id")
    @classmethod
    def _tid(cls, v: str) -> str:
        return validate_id("thread_id", v)

    @field_validator("selected_heritage_ids")
    @classmethod
    def _heritage_ids(cls, v: list[str]) -> list[str]:
        for item in v:
            if not re.match(_HERITAGE_ID_PATTERN, item):
                raise ValueError("非遗项目 ID 格式不合法")
        return v


class PlanningDraftUpdateRequest(BaseModel):
    """条件更新：受控字段集 +（可选）手动勾选全量替换。

    - ``set_fields`` 与 ``selected_heritage_ids`` 至少其一（空请求拒绝）；
    - ``selected_heritage_ids=None`` 表示不修改勾选；列表值表示全量替换；
    - ``expected_version`` 提供时须与当前草稿版本一致（否则 409）。
    """

    model_config = ConfigDict(extra="forbid")

    expected_version: int | None = Field(default=None, ge=1)
    set_fields: list[PlanningFieldUpdate] = Field(default_factory=list)
    selected_heritage_ids: list[str] | None = None

    @field_validator("selected_heritage_ids")
    @classmethod
    def _heritage_ids(cls, v: list[str] | None) -> list[str] | None:
        if v is None:
            return v
        for item in v:
            if not re.match(_HERITAGE_ID_PATTERN, item):
                raise ValueError("非遗项目 ID 格式不合法")
        return v


class PlanningFavoriteItemResponse(BaseModel):
    """收藏卡片/偏好条目（allow-list 投影；不含任何账户字段）。"""

    model_config = ConfigDict(extra="forbid")

    heritage_id: str = Field(pattern=_HERITAGE_ID_PATTERN)
    name: str
    category: str = ""
    region: str = ""
    image_ref: str | None = None
    priority: str | None = Field(
        default=None, description="manual | favorites；草稿快照内才有"
    )
    position: int | None = None


class PlanningReadinessResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    ready: bool
    stage: str = Field(default="collecting_requirements", pattern="^(collecting_requirements|requirements_collected)$")
    missing_fields: list[str] = Field(default_factory=list)
    missing_labels: list[str] = Field(default_factory=list)
    has_preference_source: bool
    summary_lines: list[str] = Field(default_factory=list)


class PlanningChoiceCardResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    card_id: str
    kind: str
    field: str | None = None
    prompt: str
    options: list[dict[str, str]] = Field(default_factory=list)
    allow_multiple: bool = False


class PlanningDraftSummaryResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    draft_id: str = Field(pattern="^[0-9a-f-]{36}$")
    thread_id: str
    status: str
    version: int
    updated_at: str


class PlanningDraftResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    draft_id: str = Field(pattern="^[0-9a-f-]{36}$")
    thread_id: str
    status: str
    version: int
    created_at: str
    updated_at: str
    requirements: dict[str, dict[str, Any]]
    deferred_fields: list[str] = Field(default_factory=list, description="已暂置的条件字段名")
    manual_preferences: list[PlanningFavoriteItemResponse] = Field(
        default_factory=list
    )
    favorite_preferences: list[PlanningFavoriteItemResponse] = Field(
        default_factory=list
    )
    readiness: PlanningReadinessResponse
    choice_cards: list[PlanningChoiceCardResponse] = Field(default_factory=list)


class PlanningBootstrapResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    favorites: list[PlanningFavoriteItemResponse]
    drafts: list[PlanningDraftSummaryResponse] = Field(default_factory=list)


class PlanningReportRowResponse(BaseModel):
    """GET /plans 的规划行：每个有工作稿的 Plan 一条（无报告 Plan 也入列）。

    ``artifact_id``/``source_revision_id``/``created_at``/``content_url``
    为报告相关字段：无报告行为 ``None``（``content_url`` 为 null，前端
    安全降级为纯规划展示），有报告行语义不变。
    """

    model_config = ConfigDict(extra="forbid")

    plan_id: str
    thread_id: str
    artifact_id: str | None = None
    source_revision_id: str | None = None
    report_version: int | None = None
    assessment: str | None = None
    assessment_label: str | None = None
    purpose: str | None = None
    # 报告风格（artifact metadata.style；无报告/历史无声明为 None）。
    style: str | None = None
    report_outdated: bool = False
    created_at: str | None = None
    title: str | None = None
    summary_available: bool = True
    origin_name: str | None = None
    day_count: int | None = None
    stop_count: int | None = None
    heritage_names: list[str] = Field(default_factory=list)
    pending_count: int | None = None
    route_unmeasured_count: int | None = None
    verification_count: int | None = None
    content_url: str | None = None


class PlanningReportListResponse(BaseModel):
    """GET /plans 响应：每个有工作稿的 Plan 一行（无报告 Plan 也入列，
    报告相关字段为 null；有报告行以 latest_report_id 为报告入口）。"""

    model_config = ConfigDict(extra="forbid")

    reports: list[PlanningReportRowResponse] = Field(default_factory=list)
    next_cursor: str | None = None


class PlanningReportVersionResponse(BaseModel):
    """单个报告版本（历史不评估的旧正文如实标 legacy_unassessed）。"""

    model_config = ConfigDict(extra="forbid")

    artifact_id: str
    source_revision_id: str
    report_version: int | None = None
    assessment: str | None = None
    assessment_label: str | None = None
    purpose: str | None = None
    # 报告风格（artifact metadata.style；历史无声明为 None）。
    style: str | None = None
    # 来源会话（plan↔thread 关联 + threads.display_metadata.title）。
    thread_id: str | None = None
    thread_title: str | None = None
    legacy_unassessed: bool = False
    report_outdated: bool = False
    created_at: str
    title: str | None = None
    is_latest: bool = False
    content_url: str


class PlanningReportVersionListResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    plan_id: str
    reports: list[PlanningReportVersionResponse] = Field(default_factory=list)
    next_cursor: str | None = None
