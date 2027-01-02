# -*- coding: utf-8 -*-
"""会话、Run、事件流及报告产物的 HTTP 入口。

身份来自会话校验，修改类请求同时校验 CSRF。各入口核对资源归属，
然后把命令交给负责该状态的服务。SSE 游标和请求模型在 API 边界校验。
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Mapping
from dataclasses import replace
from urllib.parse import quote
from uuid import uuid4

from fastapi import APIRouter, Depends, Query, Request, Response, status
from fastapi.responses import JSONResponse, StreamingResponse

from Agent.core.contracts import (
    ErrorCode,
    RunStatus,
    ThreadStatus,
    new_thread_id,
    validate_id,
)
from Agent.domain import InMemoryArtifactService, InMemoryPlanRepository
from Agent.domain.itinerary.activity_plan import ActivityPlan
from Agent.domain.plan_artifacts.report_operation import assessment_label
from Agent.orchestration.knowledge_answer import KnowledgeAnswer
from Agent.orchestration.report.professional_report import (
    professional_report_script_csp_source,
)
from Agent.runtime import (
    HarnessRuntimeError,
    ResumeInteractionCommand,
    StartRunCommand,
)
from Agent.threads import ThreadMetadata

from .planning_execution import planning_execution_context
from .deps import CanonicalDeps
from .errors import OPENAPI_ERROR_RESPONSES
from .health import (
    ReadinessResponse,
    build_diagnostics,
    collect_readiness_checks,
)
from .schemas import (
    ActiveRunBrief,
    ArtifactRequest,
    PlanningReportListResponse,
    PlanningReportRowResponse,
    PlanningReportVersionListResponse,
    PlanningReportVersionResponse,
    ArtifactResponse,
    CancelRunRequest,
    RecoverRunRequest,
    KnowledgeQuestion,
    PendingInteractionBrief,
    ReportActionRequest,
    ResumeRequest,
    RunCreateRequest,
    RetireRunRequest,
    RunResponse,
    RetirementResponse,
    ThreadDeleteRequest,
    ThreadDeleteResponse,
    ThreadActiveRunResponse,
    ThreadCreateRequest,
    ThreadListResponse,
    ThreadResponse,
    ThreadTitleUpdateRequest,
    TranscriptMessageResponse,
    TranscriptResponse,
)
from .sse import LastEventId, knowledge_answer_events, sse_events

# 产品资源 router：统一错误响应文档——状态码集合与
# ``http_status_for`` 映射一致，payload 形状唯一来源仍是 errors.py handlers。
router = APIRouter(prefix="/api/v1", responses=OPENAPI_ERROR_RESPONSES)

# 探针 router：live/ready 匿名、响应是运维专用 payload（非 HarnessError
# 契约），不挂产品错误文档；diagnostics 认证失败走统一 401，端点级声明。
health_router = APIRouter(prefix="/api/v1")

_REMOVED_ACTOR_HEADER = "x-actor-user-id"

_LOGGER = logging.getLogger(__name__)


class _AdmittedSinkHarness:
    """向 sink 暴露“已准入后的当前 Run + 挂起交互快照”的只读视图。

    准入成功后 Run 的 pending_interaction 已被清除；sink 仍需读取刚被
    消费的题目定义（field/thread_id）才能解析答案。状态等其余字段仍委托
    真实 harness，保证 sink 看到 RUNNING 与真实租约状态。
    """

    def __init__(self, harness, interaction):
        self._harness = harness
        self._interaction = interaction

    async def get_run(self, run_id):
        current = await self._harness.get_run(run_id)
        if getattr(current, 'interaction', None) is None and self._interaction is not None:
            try:
                return replace(current, interaction=self._interaction)
            except TypeError:
                return current
        return current


def _deps(request: Request) -> CanonicalDeps:
    return request.app.state.deps


async def require_actor(
    request: Request,
    deps: CanonicalDeps = Depends(_deps),
) -> str:
    """唯一 actor 解析（Django Session + unsafe CSRF，显式 DI）。

    - 请求携带 ``X-Actor-User-Id`` → 422 VALIDATION_ERROR（该 header 已退出
      生产契约，任何来源都不得作为身份）；
    - 身份由注入 provider 判定（session 判定一律先于 CSRF）：session
      缺失/无效 → 401（缺失与无效不分，不泄露资源存在性，且不再进行任何
      CSRF/来源校验）；session 有效且方法 unsafe → 再经 Django 真实 CSRF
      校验（含 Origin/Referer 来源校验）→ 失败 403；身份验证上游不可用 →
      503（retryable）；
    - 认证先于任何 resource 访问与 body/path 校验结果使用。FastAPI 的
      solve_dependencies 先解析全部子依赖再读取/校验 body，因此带 body 的
      路由签名虽按 Python 语法把 ``body`` 声明在 ``actor`` 之前（body 无默认
      值），认证仍先于 body 校验完成（测试 test_auth_precedes_body_validation）。
    """
    if _REMOVED_ACTOR_HEADER in request.headers:
        raise HarnessRuntimeError.from_error(
            code=ErrorCode.VALIDATION_ERROR,
            message="请求头 X-Actor-User-Id 已不再被接受；身份由上游会话认证提供",
        )
    identity = await deps.identity_provider.resolve(request)
    # 请求级显示名快照（仅供审计归档键等可读场景）：planning_execution_context
    # 读取并注入执行上下文；不参与鉴权，缺省为空串。
    request.state.actor_display_name = identity.display_name
    return identity.user_id


def _require_thread_owner_including_deleted(
    deps: CanonicalDeps, thread_id: str, actor: str,
) -> ThreadMetadata:
    meta = deps.thread_repo.get(thread_id)
    if meta is None:
        raise HarnessRuntimeError.from_error(
            # message 固定文案：不回显请求 path 原文
            code=ErrorCode.THREAD_NOT_FOUND, message="会话不存在",
        )
    if meta.user_id != actor:
        raise HarnessRuntimeError.from_error(
            code=ErrorCode.THREAD_FORBIDDEN, message="无权访问该会话",
        )
    return meta


def _require_thread_owner(deps: CanonicalDeps, thread_id: str, actor: str) -> ThreadMetadata:
    """Active Thread only: deletion revokes every content/execution read."""
    meta = _require_thread_owner_including_deleted(deps, thread_id, actor)
    if meta.status is ThreadStatus.DELETED:
        raise HarnessRuntimeError.from_error(
            code=ErrorCode.THREAD_NOT_FOUND, message="会话已删除",
        )
    return meta


# ── Thread ──────────────────────────────────────────────────────────────


@router.post("/threads", response_model=ThreadResponse, status_code=status.HTTP_201_CREATED)
async def create_thread(
    actor: str = Depends(require_actor),
    body: ThreadCreateRequest | None = None,
    deps: CanonicalDeps = Depends(_deps),
):
    # owner 来自认证 actor，不在 body 指定（禁止伪造他人创建）；body 可选。
    display_metadata = (body.display_metadata if body is not None else {})
    thread_id = new_thread_id()
    metadata = ThreadMetadata(
        thread_id=thread_id,
        user_id=actor,
        display_metadata=display_metadata,
    )
    deps.thread_repo.create(metadata)
    return ThreadResponse(
        thread_id=thread_id, user_id=actor,
        status=metadata.status, created_at=metadata.created_at.isoformat(),
        updated_at=metadata.updated_at.isoformat(),
    )


@router.delete("/threads/{thread_id}", response_model=ThreadDeleteResponse)
async def delete_thread_endpoint(
    thread_id: str,
    body: ThreadDeleteRequest | None = None,
    actor: str = Depends(require_actor),
    deps: CanonicalDeps = Depends(_deps),
):
    """Owner-scoped Thread deletion; idempotent and phase-aware.

    Access is revoked before physical cleanup. Reports and fee receipts are
    retained; a blocked run/owner leaves access revoked with a retryable phase.
    """
    validate_id("thread_id", thread_id)
    _require_thread_owner_including_deleted(deps, thread_id, actor)
    result = await deps.harness.delete_thread(thread_id, actor)
    return ThreadDeleteResponse(
        thread_id=result.thread_id, status=ThreadStatus.DELETED,
        deletion_id=result.deletion_id, phase=result.phase,
        access_revoked=result.access_revoked,
        cleanup_complete=result.cleanup_complete,
        blocked_reason=result.blocked_reason, steps=result.steps,
        counts=result.counts, failures=result.failures,
        attempts=result.attempts, legacy=result.legacy,
        unknown_counts=list(getattr(result, "unknown_counts", ()) or ()),
        scope_kind=getattr(result, "scope_kind", None),
        history_unproven=getattr(result, "history_unproven", False),
    )


@router.get("/threads/{thread_id}", response_model=ThreadResponse)
async def get_thread(
    thread_id: str,
    actor: str = Depends(require_actor),
    deps: CanonicalDeps = Depends(_deps),
):
    validate_id("thread_id", thread_id)
    meta = _require_thread_owner(deps, thread_id, actor)
    return ThreadResponse(
        thread_id=meta.thread_id, user_id=meta.user_id,
        status=meta.status, created_at=meta.created_at.isoformat(),
        updated_at=meta.updated_at.isoformat(),
        title=(meta.display_metadata or {}).get("title"),
    )


@router.patch("/threads/{thread_id}", response_model=ThreadResponse)
async def update_thread_title(
    thread_id: str,
    body: ThreadTitleUpdateRequest,
    actor: str = Depends(require_actor),
    deps: CanonicalDeps = Depends(_deps),
):
    """用户手动重命名对话：持久化到 owner Thread，自动标题不得覆盖。

    仅修改展示标题（``display_metadata.title`` + ``title_source=user``）；
    不改变 transcript、规划草稿、报告或执行状态。
    """
    validate_id("thread_id", thread_id)
    meta = _require_thread_owner(deps, thread_id, actor)
    meta.display_metadata = {
        **(meta.display_metadata or {}),
        "title": body.title,
        "title_source": "user",
    }
    meta.touch()
    updated = deps.thread_repo.update(meta)
    return ThreadResponse(
        thread_id=updated.thread_id, user_id=updated.user_id,
        status=updated.status, created_at=updated.created_at.isoformat(),
        updated_at=updated.updated_at.isoformat(), title=body.title,
    )


@router.get("/threads", response_model=ThreadListResponse)
async def list_threads(
    actor: str = Depends(require_actor),
    limit: int = Query(20, ge=1, le=100, description="单页最大 Thread 数"),
    cursor: str | None = Query(
        None, description="分页 cursor（上一页响应的 next_cursor）",
    ),
    deps: CanonicalDeps = Depends(_deps),
):
    """历史会话列表：仅本人未删除 Thread，稳定排序
    ``(updated_at, thread_id)`` 倒序 + keyset 分页（过滤/排序/cursor
    条件下推仓储层，不在 API 层全量切片）；``next_cursor=None`` 表示
    已到末尾。非法 cursor 由仓储层抛 ValueError，经统一错误映射为
    422 VALIDATION_ERROR（与规范 ID 校验同一模式）。"""
    metas, next_cursor = deps.thread_repo.list_page(
        actor, limit=limit, cursor=cursor
    )

    def _session_title(thread_id: str) -> str | None:
        """首条用户消息的简短摘要（只读开头一页，不请求模型命名）。"""
        try:
            messages = deps.transcript_repo.read_page(
                thread_id, start_sequence=1, limit=2
            )
        except Exception:  # noqa: BLE001 — 标题失败不影响列表
            return None
        for message in messages:
            if getattr(message.role, "value", None) != "user":
                continue
            text = " ".join(str(message.content or "").split())
            return text[:24] or None
        return None

    return ThreadListResponse(
        threads=[
            ThreadResponse(
                thread_id=m.thread_id, user_id=m.user_id,
                status=m.status, created_at=m.created_at.isoformat(),
                updated_at=m.updated_at.isoformat(),
                title=m.display_metadata.get("title") or _session_title(m.thread_id),
            )
            for m in metas
        ],
        next_cursor=next_cursor,
    )


class _SequenceEvents:
    """把已取回的事件序列适配为 transcript_output 需要的 list_events 端口。"""

    def __init__(self, rows):
        self._rows = list(rows)

    def list_events(self, _run_id=None):
        return list(self._rows)


@router.get(
    "/threads/{thread_id}/transcript", response_model=TranscriptResponse,
)
async def get_transcript(
    thread_id: str,
    actor: str = Depends(require_actor),
    after: int = Query(0, ge=0, description="已读到的最大 message sequence（cursor）"),
    limit: int = Query(50, ge=1, le=200, description="单页最大消息数"),
    deps: CanonicalDeps = Depends(_deps),
):
    """有序完整 Transcript；cursor pagination 仅在传输层
    （``after``/``limit`` query 参数切片，领域 ``TranscriptRepository``
    协议不变），``next_after=None`` 表示已到末尾。"""
    validate_id("thread_id", thread_id)
    _require_thread_owner(deps, thread_id, actor)
    messages = deps.transcript_repo.list_messages(thread_id)
    remaining = [m for m in messages if m.sequence > after]
    page = remaining[:limit]
    has_more = len(remaining) > limit

    # 老消息不改写；在仍有公开事件可用时，按同一投影恢复过程展示。
    from Agent.runtime.presentation.public_process import output_presentation
    from Agent.runtime.presentation.transcript_output import failure_phase_presentation
    presentations = {}
    run_events = {}

    async def _events_for(run_id: str):
        if run_id not in run_events:
            try:
                snapshot = await deps.harness.get_run(run_id)
                if snapshot.thread_id != thread_id:
                    run_events[run_id] = []
                else:
                    run_events[run_id] = await deps.harness.stream_run(run_id)
            except Exception:  # 展示投影失败不能阻断原始历史。
                run_events[run_id] = []
        return run_events[run_id]

    for message in page:
        provenance = message.provenance or {}
        if not message.run_id or provenance.get("presentation"):
            continue
        kind = provenance.get("kind")
        if kind == "run_failure":
            rows = await _events_for(message.run_id)
            if not rows:
                continue
            value = failure_phase_presentation(
                _SequenceEvents(rows), message.run_id)
            if value:
                presentations[message.message_id] = value
            continue
        if kind != "visible_output":
            continue
        run_id = message.run_id
        rows = await _events_for(run_id)
        if not rows:
            continue
        visible = [m for m in messages if m.run_id == run_id
                   and (m.provenance or {}).get("kind") == "visible_output"]
        complete = "".join(str(m.content or "") for m in visible)
        try:
            offset = max(0, int(provenance.get("output_end", len(complete))) - len(message.content or ""))
        except (ValueError, TypeError):
            continue
        # 消息阶段边界由 output_presentation 按 INTERACTION_REQUEST 截断：
        # Ask 恢复后的工具/耗时不会串到挂起前的消息上。
        value = output_presentation(rows, complete, offset=offset, length=len(message.content or ""),
                                    status=provenance.get("run_status", "completed"))
        if value:
            presentations[message.message_id] = value

    def _visible(message):
        data = message.model_dump(mode="json")
        if data.get("provenance"):
            data["provenance"].pop("submission_digest", None)
        if message.message_id in presentations:
            data["provenance"] = {**(data.get("provenance") or {}),
                                  "presentation": presentations[message.message_id]}
        presentation = (data.get("provenance") or {}).get("presentation")
        if isinstance(presentation, dict) and not deps.show_thinking:
            presentation.pop("thinking", None)
            presentation.pop("thinking_truncated", None)
            presentation.pop("thinking_duration_ms", None)
        return TranscriptMessageResponse(**data)

    return TranscriptResponse(
        thread_id=thread_id,
        messages=[_visible(message) for message in page],
        next_after=(page[-1].sequence if page and has_more else None),
    )


@router.post("/knowledge/answer", response_model=KnowledgeAnswer,
             responses={200: {"content": {"text/event-stream": {"schema": {"type": "string"}}}},
                        429: {"description": "站点问答达到访问频率或并发上限"}})
async def answer_knowledge_question(
    body: KnowledgeQuestion,
    request: Request,
    response: Response,
    deps: CanonicalDeps = Depends(_deps),
):
    if deps.knowledge_answer is None:
        raise HarnessRuntimeError.from_error(
            code=ErrorCode.KNOWLEDGE_DEGRADED, message="知识问答暂不可用。",
            retryable=True,
        )
    previous_turns = tuple((turn.question, turn.answer) for turn in body.previous_turns)
    if "text/event-stream" in request.headers.get("accept", ""):
        return StreamingResponse(
            knowledge_answer_events(deps.knowledge_answer, body.question, previous_turns),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"},
        )
    response.headers["Cache-Control"] = "no-store"
    return await deps.knowledge_answer.answer(question=body.question, previous_turns=previous_turns)


# ── Run ─────────────────────────────────────────────────────────────────


@router.post(
    "/threads/{thread_id}/runs", response_model=RunResponse,
    status_code=status.HTTP_201_CREATED,
)
async def create_run(
    thread_id: str,
    body: RunCreateRequest,
    request: Request,
    actor: str = Depends(require_actor),
    deps: CanonicalDeps = Depends(_deps),
):
    validate_id("thread_id", thread_id)
    _require_thread_owner(deps, thread_id, actor)
    execution_context = (
        {"scope": body.scope.model_dump(mode="json")}
        if body.scope is not None
        else await planning_execution_context(deps, request, actor)
    )
    if body.report_action is not None:
        execution_context.update(_report_action_context(deps, thread_id, actor, body.report_action))
    if body.planning_continue:
        # 结构化按钮动作；自然语言的接续由 Harness 结合仓储结果判定。
        execution_context["planning_continue"] = True
    handle = await deps.harness.start_run(StartRunCommand(
        thread_id=thread_id,
        user_input=body.user_input,
        actor_user_id=actor,
        request_id=body.request_id,
        metadata={"submission": body.model_dump(mode="json", exclude={"request_id", "scope"})}
        if body.request_id else {},
        execution_context=execution_context,
    ))
    return RunResponse(
        run_id=handle.run_id, thread_id=handle.thread_id, status=handle.status,
    )


def _report_action_context(deps: CanonicalDeps, thread_id: str, actor: str,
                           action: ReportActionRequest) -> dict:
    """核对界面所见版本，再绑定服务端读取的攻略来源。"""
    if deps.report_service is None or deps.planning_repo is None:
        raise HarnessRuntimeError.from_error(
            code=ErrorCode.PLANNING_CAPABILITY_UNAVAILABLE,
            message="报告功能未配置", retryable=True,
        )
    from Agent.domain.itinerary.working_plan import delivery_status, working_snapshot

    try:
        draft, _plan, revision, itinerary = working_snapshot(
            deps.planning_repo, deps.plan_repo, thread_id, actor)
    except HarnessRuntimeError as error:
        if error.code is not ErrorCode.PLANNING_DRAFT_NOT_FOUND:
            raise
        raise HarnessRuntimeError.from_error(
            code=ErrorCode.VALIDATION_ERROR,
            message="尚无行程草稿，请先在对话中说明需求",
        ) from None
    current_revision_id = revision.revision_id if revision else None
    if action.expected_revision_id is not None and (
        action.expected_revision_id != current_revision_id
        or action.expected_draft_version != draft.version
    ):
        raise HarnessRuntimeError.from_error(
            code=ErrorCode.PLAN_REVISION_CONFLICT,
            message="行程或出行条件已更新，请刷新规划后再生成攻略。",
            details={"current_revision_id": current_revision_id, "current_draft_version": draft.version},
        )
    delivery = delivery_status(draft, revision, itinerary)
    if not delivery["can_generate_report"]:
        blocker = delivery["blockers"][0]
        raise HarnessRuntimeError.from_error(
            code=ErrorCode.VALIDATION_ERROR,
            message=blocker["message"],
            details={
                "reason": "report_source_empty",
                "blockers": delivery["blockers"],
                "current_revision_id": current_revision_id,
                "current_draft_version": draft.version,
                "next_step": blocker["next_step"],
            },
        )
    return {"report_action": {
                "purpose": action.purpose,
                "core_requirements": [requirement.model_dump() for requirement in action.core_requirements],
                "expected_revision_id": current_revision_id,
                "expected_draft_version": draft.version,
                # 报告风格（schema 受控词表已校验；None=未声明，由目标侧
                # 默认 professional-handbook）。
                "style": action.style,
            },
            "report_request_key": f"ui:{uuid4().hex}:report"}


@router.get("/runs/{run_id}", response_model=RunResponse)
async def get_run(
    run_id: str,
    actor: str = Depends(require_actor),
    deps: CanonicalDeps = Depends(_deps),
):
    validate_id("run_id", run_id)
    snapshot = await deps.harness.get_run(run_id)
    _require_thread_owner(deps, snapshot.thread_id, actor)  # Run owner 校验
    return RunResponse(
        run_id=snapshot.run_id, thread_id=snapshot.thread_id, status=snapshot.status,
        interaction_id=(
            snapshot.interaction.interaction_id if snapshot.interaction else None
        ),
    )


@router.post("/runs/{run_id}/recover", response_model=RunResponse, status_code=status.HTTP_202_ACCEPTED)
async def recover_run_endpoint(
    run_id: str, body: RecoverRunRequest, request: Request,
    actor: str = Depends(require_actor), deps: CanonicalDeps = Depends(_deps),
):
    validate_id("run_id", run_id)
    snapshot = await deps.harness.get_run(run_id)
    _require_thread_owner(deps, snapshot.thread_id, actor)
    handle = await deps.harness.recover_run(run_id, actor,
        execution_context=await planning_execution_context(deps, request, actor))
    return RunResponse(run_id=handle.run_id, thread_id=handle.thread_id, status=handle.status)


@router.post("/runs/{run_id}/retire", response_model=RetirementResponse)
async def retire_run_endpoint(
    run_id: str, body: RetireRunRequest,
    actor: str = Depends(require_actor),
    deps: CanonicalDeps = Depends(_deps),
):
    """显式退休一个终态 Run 的恢复现场。

    只删除该 Run 的检查点与派生回执；原始归档、公开对话、费用、终态事件
    与报告成果全部保留。拒绝时不删除任何记录。
    """
    validate_id("run_id", run_id)
    snapshot = await deps.harness.get_run(run_id)
    _require_thread_owner(deps, snapshot.thread_id, actor)
    result = await deps.harness.retire_run(run_id, actor)
    return RetirementResponse(
        run_id=result.run_id, retirement_id=result.retirement_id,
        checkpoint_rows=result.counts.checkpoints, write_rows=result.counts.writes,
        tool_receipts=result.counts.tool_receipts,
        stage_receipts=result.counts.stage_receipts,
        already_retired=result.already_retired,
    )


@router.post("/runs/{run_id}/cancel", response_model=RunResponse)
async def cancel_run(
    run_id: str,
    body: CancelRunRequest,
    actor: str = Depends(require_actor),
    deps: CanonicalDeps = Depends(_deps),
):
    validate_id("run_id", run_id)
    snapshot = await deps.harness.get_run(run_id)
    _require_thread_owner(deps, snapshot.thread_id, actor)
    snapshot = await deps.harness.cancel_run(run_id, actor)  # harness 内部校验 owner
    return RunResponse(
        run_id=snapshot.run_id, thread_id=snapshot.thread_id, status=snapshot.status,
    )


@router.get(
    "/threads/{thread_id}/runs/active",
    response_model=ThreadActiveRunResponse,
)
async def get_active_run(
    thread_id: str,
    actor: str = Depends(require_actor),
    deps: CanonicalDeps = Depends(_deps),
):
    """活动 Run 发现：前端刷新后据此重建事件订阅。

    无活动 Run 返回 ``{"run": null}``（200，不是 404——"没有进行中的
    Run"是正常的恢复结论）；Thread 未知/非本人仍按契约 404/403。
    """
    validate_id("thread_id", thread_id)
    _require_thread_owner(deps, thread_id, actor)
    snapshot = await deps.harness.find_active_run(thread_id)
    pending = None
    last_event_id = 0
    if snapshot is not None:
        # 断线续传游标：前端以 after_event_id/Last-Event-ID 从该 id 之后
        # 订阅增量事件（事件持久化、Run 内单调，见 GET /runs/{id}/events）。
        events = await deps.harness.stream_run(snapshot.run_id)
        last_event_id = events[-1].event_id if events else 0
        if snapshot.interaction is not None:
            pending = PendingInteractionBrief(
                interaction_id=snapshot.interaction.interaction_id,
                run_id=snapshot.interaction.run_id,
                prompt=snapshot.interaction.prompt,
                options=list(snapshot.interaction.options),
                multi_select=snapshot.interaction.multi_select,
                allow_free_text=snapshot.interaction.allow_free_text,
                # 批量题目与 field 随挂起现场返回（刷新恢复重建多题卡）。
                questions=[dict(item) for item in
                           (getattr(snapshot.interaction, "questions", ()) or ())],
                field=str(getattr(snapshot.interaction, "field", "") or ""),
            )
    return ThreadActiveRunResponse(
        run=None if snapshot is None else ActiveRunBrief(
            run_id=snapshot.run_id,
            status=snapshot.status,
            run_kind=snapshot.run_kind,
            last_event_id=last_event_id,
            pending_interaction=pending,
        ),
    )


@router.post(
    "/runs/{run_id}/interactions/{interaction_id}/resume",
    response_model=RunResponse,
)
async def resume_interaction(
    run_id: str,
    interaction_id: str,
    body: ResumeRequest,
    request: Request,
    actor: str = Depends(require_actor),
    deps: CanonicalDeps = Depends(_deps),
):
    validate_id("run_id", run_id)
    validate_id("interaction_id", interaction_id)
    snapshot = await deps.harness.get_run(run_id)
    _require_thread_owner(deps, snapshot.thread_id, actor)
    # 先把受控字段的回答落到规划草稿，再恢复对话——挂起期间草稿是权威
    # 状态，下一个模型步读到的引导文本必须已包含本轮答案。
    # 处理器未装配（未启用规划能力）时跳过。
    # 端点自持护栏（不只是依赖处理器内部降级）：resume 是主操作、草稿写入
    # 是增强，「写不进去」在任何实现下都不得升级为「对话恢复不了」——否则
    # 该保证就只是某一个 sink 实现的性质，而非本端点声明的契约。
    # 批量形态的逐题答案（顺序无关，harness 按题目定义重排）。
    answers_payload = (
        tuple({"id": item.id, "answer": item.answer} for item in body.answers)
        if body.answers is not None else None
    )
    # 拒绝过期卡片、错配/缺题和单选多值后才允许答案写入需求。
    # Harness 仍负责原子恢复准入；此处只防非法请求先改变草稿。
    from Agent.runtime.execution.interaction_batch import answers_from_payload, InteractionAnswersInvalid
    current_interaction = (snapshot.interaction is not None
                           and snapshot.interaction.interaction_id == interaction_id
                           and snapshot.status is RunStatus.WAITING_FOR_USER)
    if current_interaction:
        try:
            answers_from_payload(snapshot.interaction, answer=body.answer, answers=answers_payload,
                                 max_questions=max(4, len(snapshot.interaction.questions or ())))
        except InteractionAnswersInvalid as error:
            raise HarnessRuntimeError.from_error(
                code=ErrorCode.VALIDATION_ERROR,
                message=("这道题只能选择一项，请重新选择。" if error.reason == "single_answer_multiple_options"
                         else "回答与当前问题不匹配，请检查后重试。"),
                details={"reason": error.reason}) from None
    # 项目卡答案的语义校验：非法/互斥冲突必须在消费答案前拒绝（422，Run
    # 保持挂起可重试）——不能静默当成功；校验器自身故障仍按降级契约不
    # 阻断 resume。
    if current_interaction and deps.interaction_answer_validator is not None:
        try:
            await deps.interaction_answer_validator(
                deps.harness, run_id, body.answer, actor,
                answers=answers_payload,
            )
        except HarnessRuntimeError:
            raise
        except Exception as exc:  # noqa: BLE001 — 校验器故障不阻断 resume
            _LOGGER.warning(
                "交互答案校验跳过（校验器故障，不阻断 resume）：run=%s err=%s",
                run_id, type(exc).__name__,
            )
    execution_context = await planning_execution_context(deps, request, actor)
    after_admission = None
    if current_interaction and deps.interaction_answer_sink is not None:
        sink_harness = _AdmittedSinkHarness(deps.harness, snapshot.interaction)

        async def after_admission():
            # 单题形态保持三参旧契约（既有 sink 实现/替身不受影响）；
            # 批量形态才传 answers 关键字（组合根装配的 sink 支持）。
            if answers_payload is None:
                return await deps.interaction_answer_sink(
                    sink_harness, run_id, body.answer, actor,
                )
            return await deps.interaction_answer_sink(
                sink_harness, run_id, None, actor,
                answers=answers_payload,
            )
    handle = await deps.harness.resume_interaction(ResumeInteractionCommand(
        interaction_id=interaction_id,
        answer=body.answer,
        answers=answers_payload,
        actor_user_id=actor,
        execution_context=execution_context,
        run_id=run_id,  # harness 校验 interaction 所属 Run 与路径一致
        after_admission=after_admission,
    ))
    return RunResponse(
        run_id=handle.run_id, thread_id=handle.thread_id, status=handle.status,
    )


@router.get("/runs/{run_id}/events")
async def stream_events_endpoint(
    run_id: str,
    actor: str = Depends(require_actor),
    after_event_id: int = Depends(LastEventId),
    deps: CanonicalDeps = Depends(_deps),
):
    """Runtime Event → SSE（Last-Event-ID 严格校验；terminal 后关闭）。"""
    validate_id("run_id", run_id)
    snapshot = await deps.harness.get_run(run_id)
    _require_thread_owner(deps, snapshot.thread_id, actor)  # SSE owner 校验（无权 403）
    return StreamingResponse(
        sse_events(deps.harness, run_id, after_event_id),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


# ── Plan / Revision / Artifact ──────────────────────────────────────────


def _plan_repo(deps: CanonicalDeps) -> InMemoryPlanRepository:
    return deps.plan_repo


# ── 我的规划列表（GET /plans；按域资源归位主路由）──────────────────────


@router.get("/plans", response_model=PlanningReportListResponse)
async def list_saved_plans(
    actor: str = Depends(require_actor),
    limit: int = Query(20, ge=1, le=50, description="单页最大报告数"),
    cursor: str | None = Query(
        None, description="分页 cursor（上一页响应的 next_cursor）",
    ),
    deps: CanonicalDeps = Depends(_deps),
):
    """我的规划列表：每个有工作稿的 Plan 一行（无报告 Plan 也入列）。

    读取以 ``plans.working_revision_id`` 为入口——已持久化规划即入列；
    有报告行仍以 ``plans.latest_report_id`` 为唯一报告入口，报告相关
    字段语义不变（``report_outdated`` 表示工作稿在报告之后又有修改，旧
    报告仍可查看）；无报告行 artifact 相关字段为 null（前端安全降级）；
    已删除 Thread 不入列；历史旧 Artifact 无 assessment 时如实为 null
    （历史未评估，不追认）。
    """
    service = deps.report_service
    if service is None:
        raise HarnessRuntimeError.from_error(
            code=ErrorCode.PLANNING_CAPABILITY_UNAVAILABLE,
            message="报告功能未配置", retryable=True,
        )
    rows, next_cursor = service.operations.list_latest_reports(
        actor, limit=limit, cursor=cursor,
    )
    reports = [_report_row(deps, actor, row) for row in rows]
    return PlanningReportListResponse(reports=reports, next_cursor=next_cursor)


def _report_assessment_label(assessment, metadata) -> str | None:
    if not assessment:
        return None
    metadata = metadata or {}
    if metadata.get("assessment_label"):
        return metadata["assessment_label"]
    return assessment_label(str(assessment), metadata.get("purpose"))


def _fallback_issue_counts(deps: CanonicalDeps, actor: str, thread_id: str, plan):
    """无 artifact 元数据时，按工作稿+已核实返程归属汇总统一数量。"""
    from Agent.domain.itinerary.return_facts import derive_return_fact
    from Agent.domain.itinerary.working_plan import plan_issue_counts
    scope = None
    try:
        store = getattr(deps, "research_store", None)
        if store is not None and thread_id:
            from Agent.orchestration.place_scope import working_place_scope
            scope = working_place_scope(
                store, thread_id=thread_id, actor_user_id=actor, plan=plan)
    except Exception:  # noqa: BLE001 — 地点归属读取失败回退结构性身份
        scope = None
    return plan_issue_counts(plan, return_fact=derive_return_fact(plan, scope))


def _report_row(deps: CanonicalDeps, actor: str, row: dict) -> PlanningReportRowResponse:
    metadata = row["metadata"] or {}
    artifact_id = row["artifact_id"]
    # 无报告 Plan 行：摘要按当前工作稿读取（规划本身仍可展示）；报告行
    # 保持原来源（报告冻结时点的 revision），不改变既有摘要语义。
    revision_ref = row["source_revision_id"] or row["working_revision_id"]
    summary = dict(summary_available=True, origin_name=None, day_count=None,
                   stop_count=None, heritage_names=[], pending_count=None,
                   route_unmeasured_count=None, verification_count=None)
    try:
        revision = deps.plan_repo.get_revision(revision_ref, actor)
        plan = ActivityPlan.from_payload(revision.payload)
        names, seen = [], set()
        for day in plan.days:
            for item in day.items:
                name = item.place.name if item.place else item.title
                if name and name not in seen:
                    seen.add(name)
                    names.append(name)
        counts = metadata.get("issue_counts")
        if not isinstance(counts, Mapping):
            counts = _fallback_issue_counts(deps, actor, row.get("thread_id"), plan)
        summary.update(origin_name=plan.departure.name if plan.departure else None,
                       day_count=len(plan.days),
                       stop_count=sum(len(day.items) for day in plan.days),
                       heritage_names=names[:20],
                       pending_count=counts.get("pending_count"),
                       route_unmeasured_count=counts.get("route_unmeasured_count"),
                       verification_count=counts.get("verification_count"))
    except Exception:
        # 历史/损坏 payload：最小呈现，不伪造行程摘要。
        summary["summary_available"] = False
    return PlanningReportRowResponse(
        plan_id=row["plan_id"], thread_id=row["thread_id"],
        artifact_id=artifact_id, source_revision_id=row["source_revision_id"],
        report_version=row["report_version"], assessment=row["assessment"],
        assessment_label=_report_assessment_label(row["assessment"], metadata),
        purpose=metadata.get("purpose"),
        style=metadata.get("style"),
        report_outdated=row["report_outdated"], created_at=row["created_at"],
        title=metadata.get("title"),
        content_url=(f"/api/v1/artifacts/{artifact_id}/content"
                     if artifact_id else None),
        **summary)


@router.get("/plans/{plan_id}/reports", response_model=PlanningReportVersionListResponse)
async def list_plan_reports(
    plan_id: str,
    actor: str = Depends(require_actor),
    limit: int = Query(20, ge=1, le=50),
    cursor: str | None = Query(None),
    deps: CanonicalDeps = Depends(_deps),
):
    """报告版本历史：report_version 倒序，旧正文标 legacy_unassessed。"""
    validate_id("plan_id", plan_id)
    service = deps.report_service
    if service is None:
        raise HarnessRuntimeError.from_error(
            code=ErrorCode.PLANNING_CAPABILITY_UNAVAILABLE,
            message="报告功能未配置", retryable=True,
        )
    rows, next_cursor = service.operations.list_report_versions(
        plan_id, actor, limit=limit, cursor=cursor,
    )
    plan = deps.plan_repo.get_plan(plan_id, actor)
    reports = [PlanningReportVersionResponse(
        artifact_id=row["artifact_id"], source_revision_id=row["source_revision_id"],
        report_version=row["report_version"], assessment=row["assessment"],
        assessment_label=_report_assessment_label(row["assessment"], row["metadata"]),
        purpose=(row["metadata"] or {}).get("purpose"),
        style=(row["metadata"] or {}).get("style"),
        thread_id=row.get("thread_id"),
        thread_title=row.get("thread_title"),
        legacy_unassessed=row["legacy_unassessed"],
        report_outdated=row["source_revision_id"] != plan.working_revision_id,
        created_at=row["created_at"],
        title=(row["metadata"] or {}).get("title"),
        is_latest=row["artifact_id"] == plan.latest_report_id,
        content_url=f"/api/v1/artifacts/{row['artifact_id']}/content",
    ) for row in rows]
    return PlanningReportVersionListResponse(plan_id=plan_id, reports=reports,
                                             next_cursor=next_cursor)


def _artifact_svc(deps: CanonicalDeps) -> InMemoryArtifactService:
    return deps.artifact_service


@router.post("/revisions/{revision_id}/artifacts", response_model=ArtifactResponse,
             status_code=status.HTTP_201_CREATED)
async def request_artifact(
    revision_id: str,
    body: ArtifactRequest,
    actor: str = Depends(require_actor),
    deps: CanonicalDeps = Depends(_deps),
):
    validate_id("revision_id", revision_id)
    revision = _plan_repo(deps).get_revision(revision_id, actor)
    _require_thread_owner(deps, revision.thread_id, actor)
    artifact = _artifact_svc(deps).request(revision, body.format, actor)
    return ArtifactResponse(
        artifact_id=artifact.artifact_id, revision_id=artifact.revision_id,
        plan_id=artifact.plan_id, thread_id=artifact.thread_id,
        owner_user_id=artifact.owner_user_id, format=artifact.format,
        status=artifact.status,
    )


@router.get("/artifacts/{artifact_id}", response_model=ArtifactResponse)
async def get_artifact(
    artifact_id: str,
    actor: str = Depends(require_actor),
    deps: CanonicalDeps = Depends(_deps),
):
    validate_id("artifact_id", artifact_id)
    artifact = _artifact_svc(deps).get(artifact_id, actor)
    _require_thread_owner(deps, artifact.thread_id, actor)
    return ArtifactResponse(
        artifact_id=artifact.artifact_id, revision_id=artifact.revision_id,
        plan_id=artifact.plan_id, thread_id=artifact.thread_id,
        owner_user_id=artifact.owner_user_id, format=artifact.format,
        status=artifact.status,
    )


def _artifact_media_type(content_format: str) -> str:
    """artifact format → HTTP media type。

    当前只有 html 报告有正文；pdf 占位无正文，在 ``get_content`` 即 404，
    映射保留以维持格式枚举完整。
    """
    if content_format == "html":
        return "text/html; charset=utf-8"
    if content_format == "pdf":
        return "application/pdf"
    return "application/octet-stream"


def _report_csp() -> str:
    """报告正文的 CSP：外部资源全禁，脚本只放行渲染器自身的哈希。

    ``script-src`` 的哈希由渲染器脚本常量推导（单一真相），脚本改动时
    哈希自动跟随；注入脚本因字节不同而被拒。报告不含图片，因此不放开
    ``img-src``；``default-src 'none'`` 已覆盖其余资源类型。
    """
    return (
        "default-src 'none'; style-src 'unsafe-inline'; "
        "script-src " + professional_report_script_csp_source()
    )


@router.get("/artifacts/{artifact_id}/content")
async def get_artifact_content(
    artifact_id: str,
    download: bool = Query(False, description="true=按附件下载"),
    actor: str = Depends(require_actor),
    deps: CanonicalDeps = Depends(_deps),
):
    """报告正文直出：``text/html`` 不包 JSON 信封。

    安全头四件套：``X-Content-Type-Options: nosniff``（防 MIME 嗅探）、
    ``Content-Security-Policy``（禁外部资源）、``Content-Disposition:
    inline``、``Cache-Control: private, no-store``（私有报告缓存卫生）。
    不存在/跨 owner/无正文占位语义与元数据端点同源
    （``artifact_service.get_content``）。iframe 预览依赖网关允许同源
    嵌入。

    CSP 约束：外部资源全禁；``script-src`` 只放行渲染器脚本的内容哈希，
    报告所需交互（目录、清单、折叠、打印、下载）由这段固定脚本承担，
    注入脚本哈希不匹配仍被拒；不使用 ``'unsafe-inline'`` 以免同时放行
    注入代码。iframe 使用 ``sandbox="allow-scripts"``，不带
    ``allow-same-origin``，保持文档源不透明。
    """
    validate_id("artifact_id", artifact_id)
    service = _artifact_svc(deps)

    def _load_content():
        # 同步 MySQL + MinIO 读取移出事件循环，避免慢依赖阻塞其它用户
        # 的 SSE 心跳/请求；连接池按线程借用独立连接。
        artifact = service.get(artifact_id, actor)
        _require_thread_owner(deps, artifact.thread_id, actor)
        content_format, content = service.get_content(artifact_id, actor)
        return artifact, content_format, content

    artifact, content_format, content = await asyncio.to_thread(_load_content)
    disposition = "inline"
    if download:
        # ?download=1 为下载。中文标题按 RFC 5987 编码，ASCII 兜底文件名
        # 固定；标题中的控制字符/引号一律剔除（头注入防护）。
        from .artifact_download import artifact_download_filename
        filename = artifact_download_filename(artifact)
        disposition = (f"attachment; filename=\"travel-report.html\"; "
                       f"filename*=UTF-8''{quote(filename, safe='')}")
    return Response(
        content=content,
        media_type=_artifact_media_type(content_format),
        headers={
            "X-Content-Type-Options": "nosniff",
            "Content-Security-Policy": _report_csp(),
            "Content-Disposition": disposition,
            "Cache-Control": "private, no-store",
        },
    )


# ── Health（exposure policy 见 api_v1/health.py 模块 docstring）──────────


@health_router.get("/health/live")
async def health_live():
    """liveness：进程可提供服务即 200。匿名、零依赖检查、不泄露内部信息。"""
    return {"status": "live"}


@health_router.get("/health/ready")
async def health_ready(deps: CanonicalDeps = Depends(_deps)):
    """readiness：聚合注入的 readiness probes（匿名）。

    全部通过 → 200 ``ready``；任一失败 → 503 ``not_ready``；无声明依赖
    （probes 空）即 ready，``checks`` 如实为空。
    """
    checks = collect_readiness_checks(deps.readiness_probes)
    body = ReadinessResponse(
        status="ready" if all(c.healthy for c in checks) else "not_ready",
        checks=checks,
    )
    return JSONResponse(
        status_code=200 if body.status == "ready" else 503,
        content=body.model_dump(mode="json"),
    )


@health_router.get("/health/diagnostics", responses={
    401: OPENAPI_ERROR_RESPONSES[401],
})
async def health_diagnostics(
    actor: str = Depends(require_actor),
    deps: CanonicalDeps = Depends(_deps),
):
    """受保护 diagnostics：最小保护 = 已认证（``require_actor``）。

    依赖状态 + 非敏感装配摘要；认证失败走统一 401 错误映射。``actor``
    仅用于认证门控，不写入响应（诊断内容与请求者无关）。
    """
    return build_diagnostics(deps).model_dump(mode="json")
