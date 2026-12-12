# -*- coding: utf-8 -*-
"""v1.0 核心状态枚举 — 与《正式规格》逐字对齐。

来源约束（不得偏离，不得扩充语义外状态）：
- Run 状态机：《正式规格》§5；
- Revision 生命周期：§3.3；
- Artifact 状态：§3.3；
- Runtime Event 词表：§8 与《目标架构》"运行时事件"；
- Harness Error Code：§8。

注意：
- ``Plan`` 本身没有独立状态枚举——正式规格 §3.3 中 Plan 的状态由其
  committed/candidate Revision 引用表达；B01 不发明 Plan 状态枚举，
  以避免产生第二真相源。
- Thread 只保留规格明确的最小状态（§3.1 "删除状态"）：``ACTIVE``/``DELETED``。
"""

from __future__ import annotations

from enum import Enum

__all__ = [
    "EventType",
    "ErrorCode",
    "RunStatus",
    "ThreadStatus",
    "InteractionStatus",
    "RevisionStatus",
    "ArtifactStatus",
]


class EventType(str, Enum):
    """Runtime Event 词表（正式规格 §8 / 目标架构"运行时事件"）。

    这些是 Harness 发出的语义事件，不直接绑定 FastAPI/SSE（SSE adapter 属 B06）。
    ``progress`` 是安全的 action summary，绝不能携带隐藏思维链。
    ``thinking_delta``（B07-D22）是 provider 思考通道的**显式**流式增量——
    独立类型、投影受 ``AGENT_STREAM_THINKING`` 控制，不属于隐藏思维链。
    """

    CONTENT_DELTA = "content_delta"
    THINKING_DELTA = "thinking_delta"  # B07-D22：provider 思考通道流式增量（§8；AGENT_STREAM_THINKING 控制投影）
    STATUS = "status"
    PROGRESS = "progress"
    TOOL_CALL = "tool_call"
    TOOL_RESULT = "tool_result"
    INTERACTION_REQUEST = "interaction_request"
    PLAN_PREVIEW = "plan_preview"
    PLAN_COMMITTED = "plan_committed"
    REPORT_SAVED = "report_saved"
    MODEL_USAGE = "model_usage"
    CONTEXT_STATUS = "context_status"
    SOURCES = "sources"  # B07-C17：来源引用投影（字段白名单子集，见 §8）
    ERROR = "error"
    DONE = "done"


class ErrorCode(str, Enum):
    """Harness Error Contract 的必需错误码（正式规格 §8 及后续扩展）。

    §8.1（B07-C1）新增认证边界三码：``UNAUTHENTICATED``（session 缺失/无效统一
    认证失败）、``CSRF_FAILURE``（unsafe 方法 Django CSRF 校验失败）、
    ``AUTH_PROVIDER_UNAVAILABLE``（身份验证上游不可用，可重试）。
    §8.2（B07-C7）新增模型 provider 边界两码：``MODEL_PROVIDER_UNAVAILABLE``
    （模型服务不可用/超时/过载，可重试）、``MODEL_PROVIDER_REJECTED``
    （认证失败/拒绝/畸形响应/非法 usage/非法工具调用，不可重试）。
    §8.3（B07-C10）新增规划草稿边界三码：``PLANNING_DRAFT_NOT_FOUND``
    （草稿不存在）、``PLANNING_DRAFT_CONFLICT``（草稿乐观并发版本冲突，
    由调用方重读后重试）、``PLANNING_CAPABILITY_UNAVAILABLE``（规划能力
    未装配/收藏读取失败，fail-closed，可重试）。
    HTTP 映射见 ``errors.http_status_for``；HTTP 与 SSE 必须映射同一错误，
    不得重新包装任意 exception string。
    """

    THREAD_NOT_FOUND = "THREAD_NOT_FOUND"
    THREAD_FORBIDDEN = "THREAD_FORBIDDEN"
    THREAD_BUSY = "THREAD_BUSY"
    RUN_NOT_FOUND = "RUN_NOT_FOUND"
    RUN_CANCELLED = "RUN_CANCELLED"
    RUN_ALREADY_FINISHED = "RUN_ALREADY_FINISHED"
    #: Run 触及**执行上限**（模型步数 / 工具轮数 / 墙钟 / token 预算 / 单 Run
    #: 交互轮数）。与 ``RUN_ALREADY_FINISHED`` 的分工：后者表示"Run 已处于终态、
    #: 不能再接受动作"（幂等/重复请求语义），本码表示"Run 因预算耗尽而失败"。
    #: 真机教训：五处上限曾全部复用 ``RUN_ALREADY_FINISHED``，诊断时被误导成
    #: "运行已结束"，而实际是预算耗尽——两者对调用方的含义完全不同
    #: （前者无需重试，后者应调大预算或缩短输入）。
    RUN_LIMIT_EXCEEDED = "RUN_LIMIT_EXCEEDED"
    #: 报告工作稿存在本阶段无法修复的事实缺口（日期/时刻/交通/返程/路线测量）。
    #: 与 ``RUN_LIMIT_EXCEEDED`` 分开：前者是预算耗尽，本码是业务缺陷终止
    #: （结算为 incomplete/invalid_report，提示用户改稿后重新生成）。
    REPORT_DRAFT_INVALID = "REPORT_DRAFT_INVALID"
    INTERACTION_NOT_FOUND = "INTERACTION_NOT_FOUND"
    INTERACTION_EXPIRED = "INTERACTION_EXPIRED"
    INVALID_RESUME = "INVALID_RESUME"
    PLAN_REVISION_NOT_FOUND = "PLAN_REVISION_NOT_FOUND"
    PLAN_REVISION_CONFLICT = "PLAN_REVISION_CONFLICT"
    TOOL_ERROR = "TOOL_ERROR"
    KNOWLEDGE_DEGRADED = "KNOWLEDGE_DEGRADED"
    KNOWLEDGE_RATE_LIMITED = "KNOWLEDGE_RATE_LIMITED"
    CHECKPOINT_FAILURE = "CHECKPOINT_FAILURE"
    VALIDATION_ERROR = "VALIDATION_ERROR"
    UNAUTHENTICATED = "UNAUTHENTICATED"
    CSRF_FAILURE = "CSRF_FAILURE"
    AUTH_PROVIDER_UNAVAILABLE = "AUTH_PROVIDER_UNAVAILABLE"
    MODEL_PROVIDER_UNAVAILABLE = "MODEL_PROVIDER_UNAVAILABLE"
    MODEL_PROVIDER_REJECTED = "MODEL_PROVIDER_REJECTED"
    PLANNING_DRAFT_NOT_FOUND = "PLANNING_DRAFT_NOT_FOUND"
    PLANNING_DRAFT_CONFLICT = "PLANNING_DRAFT_CONFLICT"
    PLANNING_CAPABILITY_UNAVAILABLE = "PLANNING_CAPABILITY_UNAVAILABLE"
    #: 执行现场退休被拒绝（D-35）。资格/证明/并发/冲突类拒绝共用，安全
    #: details 只含封闭 reason；拒绝不删除记录、不改写 Run 或业务结论。
    RETIREMENT_REFUSED = "RETIREMENT_REFUSED"


class RunStatus(str, Enum):
    """Run 状态机（正式规格 §5 stateDiagram）。

    合法转移：queued→running / queued→cancelled / running→running(loop) /
    running→waiting_for_user / waiting_for_user→running(valid resume) /
    running→completed / running→failed / running→cancelled /
    waiting_for_user→cancelled。转移校验逻辑属 B03 运行时，B01 仅固定词表。
    """

    QUEUED = "queued"
    RUNNING = "running"
    WAITING_FOR_USER = "waiting_for_user"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELLED = "cancelled"


class ThreadStatus(str, Enum):
    """Thread 生命周期最小词表（正式规格 §3.1 删除状态 + §3.4）。

    v1.0 仅区分活跃与已删除；"归档"是旧 ConversationService 概念，
    不在此引入以免与 Full Transcript/Recovery State 的既有语义冲突。
    """

    ACTIVE = "active"
    DELETED = "deleted"


class InteractionStatus(str, Enum):
    """Pending interaction 的最小状态（正式规格 §2/§6）。

    ``OPEN``：等待用户输入，可被 resume 一次；``RESOLVED``：已被合法 resume；
    ``EXPIRED``：超过 expiry policy；``CANCELLED``：随 Run 取消而关闭。
    duplicate/expired resume 的拒绝语义由 B03 运行时执行（§6 错误码）。
    """

    OPEN = "open"
    RESOLVED = "resolved"
    EXPIRED = "expired"
    CANCELLED = "cancelled"


class RevisionStatus(str, Enum):
    WORKING = "working"  # C71 immutable working snapshot; no approval transitions
    """Plan Revision 生命周期（正式规格 §3.3）。

    合法流转：candidate → preview → approved / edit_requested / rejected；
    approved → committed；cancelled / rejected → discarded。
    """

    CANDIDATE = "candidate"
    PREVIEW = "preview"
    APPROVED = "approved"
    EDIT_REQUESTED = "edit_requested"
    REJECTED = "rejected"
    COMMITTED = "committed"
    DISCARDED = "discarded"


class ArtifactStatus(str, Enum):
    """Artifact 生成生命周期（正式规格 §3.3）。

    v1.0 仅支持 PDF 与 HTML plan artifact；状态由 ArtifactService（B05）驱动。
    """

    REQUESTED = "requested"
    GENERATING = "generating"
    READY = "ready"
    FAILED = "failed"
    EXPIRED = "expired"
