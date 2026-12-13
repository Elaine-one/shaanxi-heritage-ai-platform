# -*- coding: utf-8 -*-
"""Canonical API request/response schema。

- 全部 request/response 使用 Pydantic，``extra="forbid"``；
- canonical ID 字段经 ``validate_id`` 校验，不接受旧 session_id 或任意文本；
- 不暴露完整内部 Recovery、auth、service client 或敏感数据。
"""

from __future__ import annotations

import re
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from Agent.core.contracts import (
    ArtifactStatus,
    ErrorCode,
    RevisionStatus,
    RunStatus,
    ThreadStatus,
    validate_id,
)
from Agent.threads import MessageRole

__all__ = [
    "ThreadCreateRequest",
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
    "CreateRevisionRequest",
    "PlanResponse",
    "RevisionResponse",
    "ResolveRevisionRequest",
    "ArtifactRequest",
    "ArtifactResponse",
    "ErrorResponse",
    "PlanningFieldUpdate",
    "PlanningDraftCreateRequest",
    "PlanningDraftUpdateRequest",
    "PlanningFavoriteItemResponse",
    "PlanningReadinessResponse",
    "PlanningChoiceCardResponse",
    "PlanningDraftSummaryResponse",
    "PlanningDraftResponse",
    "PlanningBootstrapResponse",
    "PlanningCandidateNoteResponse",
    "PlanningCandidateLocationResponse",
    "PlanningCandidateStopResponse",
    "PlanningCandidateDayResponse",
    "PlanningCandidateLegResponse",
    "PlanningCandidateWeatherResponse",
    "PlanningCandidateArtifactResponse",
    "PlanningCandidateResponse",
    "PlanningCandidateActionResponse",
    "PlanningSavedPlanArtifactResponse",
    "PlanningSavedPlanResponse",
    "PlanningPlanListResponse",
]


class ThreadCreateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    # owner 来自认证后的 actor，不在 body 指定（禁止伪造他人创建）。
    display_metadata: dict[str, Any] = Field(default_factory=dict)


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
    created_at: str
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


class RunCreateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    user_input: str = Field(min_length=1)
    report_action: ReportActionRequest | None = None
    #: 显式继续规划的界面动作。自由文本保留原样，由 Harness 结合当前请求和
    #: 最近一轮的未完成规划结果判定是否接续。
    planning_continue: bool = False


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


class CreateRevisionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    payload: dict[str, Any] = Field(default_factory=dict)
    expected_base_revision_id: str | None = Field(
        default=None,
        description="期望的当前 committed base（第一条可 None；后续须提交当前 committed）",
    )

    @field_validator("expected_base_revision_id")
    @classmethod
    def _base_canonical(cls, v: str | None) -> str | None:
        return validate_id("revision_id", v) if v is not None else None


class PlanResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    plan_id: str
    thread_id: str
    owner_user_id: str
    committed_revision_id: str | None = None
    candidate_revision_id: str | None = None

    @field_validator("plan_id")
    @classmethod
    def _pid(cls, v: str) -> str:
        return validate_id("plan_id", v)

    @field_validator("thread_id")
    @classmethod
    def _tid(cls, v: str) -> str:
        return validate_id("thread_id", v)


class RevisionResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    revision_id: str
    plan_id: str
    thread_id: str
    status: RevisionStatus
    based_on_revision_id: str | None = None
    created_by_user_id: str

    @field_validator("revision_id")
    @classmethod
    def _rid(cls, v: str) -> str:
        return validate_id("revision_id", v)

    @field_validator("plan_id")
    @classmethod
    def _pid(cls, v: str) -> str:
        return validate_id("plan_id", v)

    @field_validator("thread_id")
    @classmethod
    def _tid(cls, v: str) -> str:
        return validate_id("thread_id", v)


class ResolveRevisionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    action: str = Field(pattern="^(preview|approve|reject|commit)$")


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


class ErrorResponse(BaseModel):
    """统一错误 payload（``HarnessError`` 的 HTTP 表示）。"""

    model_config = ConfigDict(extra="forbid")

    code: ErrorCode
    message: str
    retryable: bool = False
    details: dict[str, Any] | None = None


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
    requirements: dict[str, Any]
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


class PlanningCandidateNoteResponse(BaseModel):
    """候选行程待确认项 / 取舍说明（同构：kind+reason+归属项目）。"""

    model_config = ConfigDict(extra="forbid")

    kind: str
    reason: str
    heritage_id: str | None = None
    requires_confirmation: bool = True


class PlanningCandidateLocationResponse(BaseModel):
    """地点引用投影（精度与来源如实；未解析坐标不伪造）。"""

    model_config = ConfigDict(extra="forbid")

    raw_text: str
    name: str
    longitude: str | None = None
    latitude: str | None = None
    admin_region: str = ""
    precision: str
    source: str


class PlanningCandidateStopResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    heritage_id: str
    location: PlanningCandidateLocationResponse
    preference_priority: str
    visit_note: str = ""
    information_status: str


class PlanningCandidateActivityResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    activity_id: str
    kind: str
    title: str
    description: str = ""
    location: str = ""
    information_status: str
    heritage_id: str | None = None
    research_record_ids: list[str] = Field(default_factory=list)
    start_time: str | None = None
    end_time: str | None = None
    duration_minutes: int | None = None
    source: str = "model"
    preference_priority: str | None = None
    visit_note: str = ""
    location_ref: PlanningCandidateLocationResponse | None = None


class PlanningCandidateProfileResponse(BaseModel):
    """项目内容事实投影（只读事实源公开字段，缺失即空）。"""

    model_config = ConfigDict(extra="forbid")

    heritage_id: str
    name: str
    category: str = ""
    level: str = ""
    batch: str = ""
    region: str = ""
    introduction: str = ""
    value: str = ""
    features: str = ""
    history: str = ""
    inheritors: str = ""
    protection: str = ""
    related_works: str = ""
    transmission_status: str = ""
    main_image_path: str = ""
    image_paths: list[str] = Field(default_factory=list)


class PlanningCandidateDayResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    day_index: int
    plan_date: str | None = None
    theme: str = ""
    items: list[PlanningCandidateActivityResponse] = Field(default_factory=list)


class PlanningCandidateLegResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    from_name: str
    to_name: str
    transport_mode: str
    distance_km: float | None = None
    duration_minutes: int | None = None
    information_status: str
    source: str = ""


class PlanningCandidateReturnSegmentResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")
    day_index: int
    leg: PlanningCandidateLegResponse


class PlanningCandidateReturnResponse(PlanningCandidateReturnSegmentResponse):
    segments: list[PlanningCandidateReturnSegmentResponse] = Field(default_factory=list)


class PlanningCandidateWeatherResponse(BaseModel):
    """天气窗口投影：归属地点随窗口透出，可追溯到行程日。"""

    model_config = ConfigDict(extra="forbid")

    date_start: str
    date_end: str
    summary: str
    information_status: str
    location_name: str = ""
    admin_region: str = ""


class PlanningCandidateTransitResponse(BaseModel):
    """出发段交通可达性投影：含显式不可达选项，如实透出。"""

    model_config = ConfigDict(extra="forbid")

    transport_mode: str
    reachable: bool
    estimated_minutes: int | None = None
    information_status: str
    note: str = ""


class PlanningCandidateArtifactResponse(BaseModel):
    """候选/动作响应携带的报告 artifact 引用。

    confirmed 态读 committed 时按 ``(revision_id, "html")`` 查询；候选期
    三态与 accept/discard 动作恒 null。format 显式携带（v1.0 恒 html）。
    """

    model_config = ConfigDict(extra="forbid")

    artifact_id: str = Field(pattern="^[0-9a-f-]{36}$")
    format: str = Field(pattern="^(html|pdf)$")
    status: str


class PlanningNarrationStopNoteResponse(BaseModel):
    """单站叙述投影（模型撰写层输出，非事实来源）。"""

    model_config = ConfigDict(extra="forbid")

    heritage_id: str
    highlight: str = ""
    tip: str = ""


class PlanningNarrationDayNoteResponse(BaseModel):
    """单日叙述投影（当日标题与导读）。"""

    model_config = ConfigDict(extra="forbid")

    day_index: int
    title: str = ""
    note: str = ""


class PlanningNarrationResponse(BaseModel):
    """行程叙述投影。

    ``unverified`` 条目是平台**无事实来源**的 AI 建议（餐厅/住宿/费用/
    电话等），呈现层必须与事实区物理隔开并显式标注「未核实」。
    """

    model_config = ConfigDict(extra="forbid")

    overview: str = ""
    days: list[PlanningNarrationDayNoteResponse] = Field(
        default_factory=list
    )
    stops: list[PlanningNarrationStopNoteResponse] = Field(
        default_factory=list
    )
    unverified: list[str] = Field(default_factory=list)


class PlanningCandidateResponse(BaseModel):
    """候选行程响应（GET candidate；读最新 candidate revision payload）。"""

    model_config = ConfigDict(extra="forbid")

    draft_id: str = Field(pattern="^[0-9a-f-]{36}$")
    thread_id: str
    plan_id: str
    revision_id: str
    draft_status: str
    revision_status: str
    origin: PlanningCandidateLocationResponse
    days: list[PlanningCandidateDayResponse] = Field(default_factory=list)
    legs: list[PlanningCandidateLegResponse] = Field(default_factory=list)
    weather: list[PlanningCandidateWeatherResponse] = Field(
        default_factory=list
    )
    transit_options: list[PlanningCandidateTransitResponse] = Field(
        default_factory=list
    )
    profiles: list[PlanningCandidateProfileResponse] = Field(
        default_factory=list
    )
    narration: PlanningNarrationResponse | None = None
    pending_items: list[PlanningCandidateNoteResponse] = Field(
        default_factory=list
    )
    tradeoffs: list[PlanningCandidateNoteResponse] = Field(
        default_factory=list
    )
    assumptions: list[str] = Field(default_factory=list)
    artifact: PlanningCandidateArtifactResponse | None = None
    round_trip_required: bool = False
    findings: list[str] = Field(default_factory=list)
    return_journey: PlanningCandidateReturnResponse | None = None


class PlanningReportSaveRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    expected_version: int = Field(strict=True, ge=1)
    revision_id: str = Field(pattern="^[0-9a-f-]{36}$")
    acknowledge_open_items: bool = False


class PlanningCandidateActionResponse(BaseModel):
    """候选接受/最终确认/废弃响应（confirm 拆分）。

    ``status`` 为动作后的真实草稿状态（discard 按就绪派生
    READY/COLLECTING）；``version`` 为动作后草稿 version（乐观并发
    凭据，后续 PATCH 以此为基）；``artifact`` 仅 finalize 成功后为
    ready 报告引用，accept/discard 恒 null。
    """

    model_config = ConfigDict(extra="forbid")

    draft_id: str = Field(pattern="^[0-9a-f-]{36}$")
    status: str
    revision_id: str
    version: int
    artifact: PlanningCandidateArtifactResponse | None = None


class PlanningSavedPlanArtifactResponse(BaseModel):
    """我的规划列表行的报告 artifact 引用。

    列表行不携带 format（finalize 联动 artifact 恒 html）；无 artifact
    的行（早期已提交数据）为 null，前端如实不渲染报告入口。
    """

    model_config = ConfigDict(extra="forbid")

    artifact_id: str = Field(pattern="^[0-9a-f-]{36}$")
    status: str


class PlanningSavedPlanResponse(BaseModel):
    """我的规划列表行（GET /plans）。

    ``summary_available=False`` 表示该行 payload 解析失败（韧性降级）：
    仅标识字段如实呈现，行程摘要字段（origin_name/day_count/stop_count/
    heritage_names/pending_count）为 None/空，不伪造数据。
    ``pending_count`` 与 /plans 报告行同一口径：``ActivityPlan``
    ``actionable_findings()`` 的数量（只需用户动作的时段冲突/缺地点/缺返程）。
    """

    model_config = ConfigDict(extra="forbid")

    plan_id: str
    thread_id: str
    draft_id: str | None = None
    revision_id: str
    saved_at: str
    summary_available: bool = True
    origin_name: str | None = None
    day_count: int | None = None
    stop_count: int | None = None
    heritage_names: list[str] = Field(default_factory=list)
    pending_count: int | None = None
    artifact: PlanningSavedPlanArtifactResponse | None = None


class PlanningPlanListResponse(BaseModel):
    """我的规划列表响应（GET /plans；keyset 分页语义同 threads）。"""

    model_config = ConfigDict(extra="forbid")

    plans: list[PlanningSavedPlanResponse] = Field(default_factory=list)
    next_cursor: str | None = None


class PlanningReportRowResponse(BaseModel):
    """GET /plans 的报告行：每 Plan 一条最新保存报告。"""

    model_config = ConfigDict(extra="forbid")

    plan_id: str
    thread_id: str
    artifact_id: str
    source_revision_id: str
    report_version: int | None = None
    assessment: str | None = None
    report_outdated: bool = False
    created_at: str
    title: str | None = None
    summary_available: bool = True
    origin_name: str | None = None
    day_count: int | None = None
    stop_count: int | None = None
    heritage_names: list[str] = Field(default_factory=list)
    pending_count: int | None = None
    content_url: str


class PlanningReportListResponse(BaseModel):
    """GET /plans 响应（以 latest_report_id 为唯一列表入口）。"""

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




