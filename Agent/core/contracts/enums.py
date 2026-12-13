# -*- coding: utf-8 -*-
"""Heritage Agent v1.0 核心状态、事件与错误词表。

这些枚举是跨层共享的稳定词表：

- Run 状态机、Revision 生命周期、Artifact 状态表达资源生命周期；
- Runtime Event 词表同时是 SSE ``event:`` 字段的取值来源——持久化事件
  会被逐条投影，新增成员即改变公开线格式；
- Harness Error Code 供 HTTP 与 SSE 共用，新增码必须同时提供 HTTP 映射。

词表只定义取值与最小语义，转移校验由运行时或领域 owner 执行。
``Plan`` 本身没有独立状态枚举：其状态由 committed/candidate Revision 引用
表达，避免产生第二真相源。Thread 只保留 ``ACTIVE``/``DELETED``。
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
    """Runtime Event 词表（Harness 与 SSE 共用）。

    这些是 Harness 发出的语义事件，不直接绑定 FastAPI/SSE 实现。
    ``progress`` 是安全的 action summary，绝不能携带隐藏思维链。
    ``thinking_delta`` 是 provider 思考通道的**显式**流式增量——独立类型、
    投影受 ``AGENT_STREAM_THINKING`` 控制，不属于隐藏思维链。
    ``report_saved``/``model_usage``/``context_status`` 是持久化投影事件，
    SSE adapter 同样会写出；新增成员前须按公开事件审查。
    """

    CONTENT_DELTA = "content_delta"
    THINKING_DELTA = "thinking_delta"  # provider 思考通道流式增量（AGENT_STREAM_THINKING 控制投影）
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
    SOURCES = "sources"  # 来源引用投影（字段白名单子集）
    ERROR = "error"
    DONE = "done"


class ErrorCode(str, Enum):
    """Harness Error Contract 的必需错误码。

    覆盖资源寻址、授权、Run 生命周期、执行上限、交互恢复、规划草稿、
    认证/CSRF、模型 provider、知识降级、校验与退休拒绝。HTTP 映射见
    ``errors.http_status_for``；HTTP 与 SSE 必须映射同一错误，不得重新
    包装任意 exception string。

    关键分工：
    - ``RUN_LIMIT_EXCEEDED`` 表示 Run 因执行上限失败，``RUN_ALREADY_FINISHED``
      表示 Run 已处终态、不再接受动作；
    - ``REPORT_DRAFT_INVALID`` 表示报告工作稿存在本阶段无法修复的事实缺口，
      与预算耗尽分开；
    - ``RETIREMENT_REFUSED`` 表示执行现场退休被资格/证明/状态拒绝。
    """

    THREAD_NOT_FOUND = "THREAD_NOT_FOUND"
    THREAD_FORBIDDEN = "THREAD_FORBIDDEN"
    THREAD_BUSY = "THREAD_BUSY"
    RUN_NOT_FOUND = "RUN_NOT_FOUND"
    RUN_CANCELLED = "RUN_CANCELLED"
    RUN_ALREADY_FINISHED = "RUN_ALREADY_FINISHED"
    #: Run 触及**执行上限**（模型步数 / 工具轮数 / 墙钟 / token 预算 / 单 Run
    #: 交互轮数）。与 ``RUN_ALREADY_FINISHED`` 的分工：后者表示"Run 已处于终态、
    #: 不能再接受动作"（幂等/重复请求语义），本码表示"Run 因预算耗尽而失败"
    #: （调用方应调大预算或缩短输入，而不是原样重试）。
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
    #: 执行现场退休被拒绝。资格/证明/并发/冲突类拒绝共用，安全
    #: details 只含封闭 reason；拒绝不删除记录、不改写 Run 或业务结论。
    RETIREMENT_REFUSED = "RETIREMENT_REFUSED"


class RunStatus(str, Enum):
    """Run 状态机词表。

    合法转移：queued→running / queued→cancelled / running→running(loop) /
    running→waiting_for_user / waiting_for_user→running(valid resume) /
    running→completed / running→failed / running→cancelled /
    waiting_for_user→cancelled。转移校验由运行时执行，本枚举只固定词表。
    """

    QUEUED = "queued"
    RUNNING = "running"
    WAITING_FOR_USER = "waiting_for_user"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELLED = "cancelled"


class ThreadStatus(str, Enum):
    """Thread 生命周期最小词表。

    当前只区分活跃与已删除；归档不是当前状态，删除语义由 Thread/Transcript
    owner 承载。
    """

    ACTIVE = "active"
    DELETED = "deleted"


class InteractionStatus(str, Enum):
    """Pending interaction 的最小状态。

    ``OPEN``：等待用户输入，可被 resume 一次；``RESOLVED``：已被合法 resume；
    ``EXPIRED``：超过 expiry policy；``CANCELLED``：随 Run 取消而关闭。
    duplicate/expired resume 的拒绝语义由运行时执行。
    """

    OPEN = "open"
    RESOLVED = "resolved"
    EXPIRED = "expired"
    CANCELLED = "cancelled"


class RevisionStatus(str, Enum):
    """Revision 生命周期词表（合法转移由 ``RevisionStateMachine`` 执行）。

    合法流转：candidate → preview / discarded；preview → approved /
    edit_requested / rejected / discarded；edit_requested → preview /
    discarded；approved → committed / discarded；rejected → discarded。
    ``COMMITTED``/``DISCARDED`` 为终态。``WORKING`` 是不可变工作快照状态，
    不定义审批或提交转移。
    """

    WORKING = "working"  # 不可变工作快照；不参与审批/提交转移

    CANDIDATE = "candidate"
    PREVIEW = "preview"
    APPROVED = "approved"
    EDIT_REQUESTED = "edit_requested"
    REJECTED = "rejected"
    COMMITTED = "committed"
    DISCARDED = "discarded"


class ArtifactStatus(str, Enum):
    """Artifact 生成生命周期。

    支持 PDF 与 HTML plan artifact；当前生产渲染只实现 HTML。状态由
    ArtifactService 驱动。
    """

    REQUESTED = "requested"
    GENERATING = "generating"
    READY = "ready"
    FAILED = "failed"
    EXPIRED = "expired"
