# -*- coding: utf-8 -*-
"""交互式非遗旅行规划与候选行程路由（B07-C10 确立；B07-C14 自 routes.py
拆分——routes.py 六组职责超长，planning/candidate 组独立成模块，纯移动
零行为变化，URL 与请求/响应形状不变）。

- 交互式规划组（§7.5）：bootstrap / drafts（create-or-get、读取、受控
  更新）/ proposals / start（生成入口）；
- 候选行程组（§7.7）：candidate 读取 / accept / finalize / discard。

边界：本模块端点只承载"收集条件 → 就绪判定 → 受控 start gate"与候选
裁决生命周期。收藏经注入的 ``UserFavoritesProvider``（Django session
决定用户，allow-list 投影）；草稿经注入的 ``planning_repo``（每 Thread
至多一份，actor+thread 严格隔离）。任何真实路线生成/Run/Artifact 均不
在 bootstrap/drafts 路径创建；认证与 deps seam 复用 routes 模块单点
（``require_actor``/``_deps``），不得另立身份解析。
"""

from __future__ import annotations

from datetime import date

from fastapi import APIRouter, Depends, Query, Request, status
from fastapi.responses import JSONResponse, Response

from Agent.core.contracts import (
    ErrorCode,
    RunStatus,
    ThreadStatus,
    new_draft_id,
    validate_id,
)
from Agent.domain.candidate_audit import CandidateAuditRecord
from Agent.domain.candidate_gates import open_items
from Agent.domain.planning import (
    CANDIDATE_PHASE_STATUSES,
    FieldSpecError as PlanningFieldSpecError,
    PlanningDraftStatus,
    START_ENTRY_STATUSES,
    TravelPlanningCoordinator,
)
from Agent.domain.planning_proposal import parse_update_proposals
from Agent.domain.travel_planning import candidate_from_payload
from Agent.api_v1.planning import load_user_favorites, rebuild_preference_snapshot
from Agent.runtime import HarnessRuntimeError, StartGenerationCommand

from .deps import CanonicalDeps
from .errors import OPENAPI_ERROR_RESPONSES
from .routes import (
    _artifact_svc,
    _deps,
    _find_plan_by_thread,
    _plan_repo,
    _require_thread_owner,
    require_actor,
    _report_csp,
)
from .schemas import (
    PlanningBootstrapResponse,
    PlanningCandidateAcceptRequest,
    PlanningCandidateActionResponse,
    PlanningCandidateArtifactResponse,
    PlanningCandidateBlockResponse,
    PlanningCandidateDayResponse,
    PlanningCandidateLegResponse, PlanningCandidateReturnResponse,
    PlanningCandidateLocationResponse,
    PlanningCandidateNoteResponse,
    PlanningCandidateProfileResponse,
    PlanningCandidateResponse,
    PlanningCandidateStopResponse,
    PlanningCandidateTransitResponse,
    PlanningCandidateWeatherResponse,
    PlanningChoiceCardResponse,
    PlanningDraftCreateRequest,
    PlanningDraftResponse,
    PlanningDraftSummaryResponse,
    PlanningDraftUpdateRequest,
    PlanningFavoriteItemResponse,
    PlanningNarrationDayNoteResponse,
    PlanningNarrationResponse,
    PlanningNarrationStopNoteResponse,
    PlanningPlanListResponse,
    PlanningProposalItemResponse,
    PlanningProposalRequest,
    PlanningProposalResponse,
    PlanningReadinessResponse,
    PlanningSavedPlanArtifactResponse,
    PlanningSavedPlanResponse,
    PlanningStartResponse,
    PlanningReportSaveRequest,
)
from .travel_candidate_actions import InMemoryCandidateTransitions

# 产品资源 router：统一错误响应文档（B07-C3.2）——与 routes.product router
# 同一状态码集合约定，payload 形状唯一来源仍是 errors.py handlers。
planning_router = APIRouter(
    prefix="/api/v1", responses=OPENAPI_ERROR_RESPONSES,
)


def _planning_repo(deps: CanonicalDeps):
    """fail-closed 解除草稿仓储：未装配统一 503（不伪造空能力）。"""
    if deps.planning_repo is None:
        raise HarnessRuntimeError.from_error(
            code=ErrorCode.PLANNING_CAPABILITY_UNAVAILABLE,
            message="规划能力暂不可用，请稍后重试",
            retryable=True,
        )
    return deps.planning_repo


def _favorites_provider(deps: CanonicalDeps):
    if deps.favorites_provider is None:
        raise HarnessRuntimeError.from_error(
            code=ErrorCode.PLANNING_CAPABILITY_UNAVAILABLE,
            message="规划能力暂不可用，请稍后重试",
            retryable=True,
        )
    return deps.favorites_provider


async def _load_favorites(
    deps: CanonicalDeps, request: Request, actor: str
):
    """经 provider 读取当前用户收藏并做 actor 交叉断言（fail-closed）。"""
    snapshot = await _favorites_provider(deps).get_user_favorites(request)
    return load_user_favorites(snapshot, actor)


def _favorites_payload(favorites, *, with_priority=None):
    return [
        PlanningFavoriteItemResponse(
            heritage_id=e.heritage_id, name=e.name, category=e.category,
            region=e.region, image_ref=e.image_ref,
            priority=(e.priority if with_priority else None),
            position=(e.position if with_priority else None),
        )
        for e in favorites
    ]


def _card_payload(cards):
    return [
        PlanningChoiceCardResponse(
            card_id=c.card_id, kind=c.kind, field=c.field, prompt=c.prompt,
            options=list(c.options), allow_multiple=c.allow_multiple,
        )
        for c in cards
    ]


def _readiness_payload(readiness):
    return PlanningReadinessResponse(
        ready=readiness.ready,
        stage=("requirements_collected" if readiness.ready else "collecting_requirements"),
        missing_fields=list(readiness.missing_fields),
        missing_labels=list(readiness.missing_labels),
        has_preference_source=readiness.has_preference_source,
        summary_lines=list(readiness.summary_lines),
    )


def _draft_payload(draft, cards):
    return PlanningDraftResponse(
        draft_id=draft.draft_id, thread_id=draft.thread_id,
        status=draft.status.value, version=draft.version,
        created_at=draft.created_at, updated_at=draft.updated_at,
        requirements=draft.requirements.as_storage_dict(),
        manual_preferences=_favorites_payload(
            draft.manual_preferences, with_priority=True
        ),
        favorite_preferences=_favorites_payload(
            draft.favorite_preferences, with_priority=True
        ),
        readiness=_readiness_payload(TravelPlanningCoordinator.readiness(draft)),
        choice_cards=_card_payload(cards),
    )


def _domain_value_error(error: Exception) -> HarnessRuntimeError:
    """受控字段/勾选校验失败 → 稳定 422（文案来自域层固定词表）。"""
    return HarnessRuntimeError.from_error(
        code=ErrorCode.VALIDATION_ERROR,
        message=str(error) or "提交的规划条件不合法",
    )


@planning_router.get("/planning/bootstrap", response_model=PlanningBootstrapResponse)
async def planning_bootstrap(
    request: Request,
    actor: str = Depends(require_actor),
    deps: CanonicalDeps = Depends(_deps),
):
    """规划引导：当前用户收藏卡片 + 本人既有草稿摘要（不创建 Run/草稿）。

    空收藏为正常结果；收藏读取失败 fail-closed（503），不返回伪造数据。
    """
    favorites = await _load_favorites(deps, request, actor)
    drafts = _planning_repo(deps).list_by_actor(actor)
    return PlanningBootstrapResponse(
        favorites=_favorites_payload(favorites),
        drafts=[
            PlanningDraftSummaryResponse(
                draft_id=d.draft_id, thread_id=d.thread_id,
                status=d.status.value, version=d.version,
                updated_at=d.updated_at,
            )
            for d in drafts
        ],
    )


# ── 我的规划列表（B07-C14 §1.5；GET /plans）──────────────────────────────


def _saved_plan_row(
    deps: CanonicalDeps, actor: str, revision,
) -> PlanningSavedPlanResponse | None:
    """committed revision → 列表行投影（§1.5）。

    thread 删除过滤（§3.4"对 owner 不可用"语义——已删除 Thread 的 plan
    不入列）与 artifact/draft 引用查询在本层统一承担（plan 仓储不感知
    Thread/artifact/planning 生命周期，双实现语义单点）；行程摘要解析
    失败不阻塞列表——该行以 ``summary_available=False`` 最小呈现，不
    伪造数据；``pending_count`` 与 accept 门 ``open_items`` 同口径
    （candidate_gates 单点）。
    """
    meta = deps.thread_repo.get(revision.thread_id)
    if meta is None or meta.status is ThreadStatus.DELETED:
        return None
    draft_id = None
    if deps.planning_repo is not None:
        draft = deps.planning_repo.get_by_thread(revision.thread_id, actor)
        draft_id = draft.draft_id if draft is not None else None
    artifact = _artifact_svc(deps).find_for_revision(
        revision.revision_id, "html", actor,
    )
    artifact_ref = (
        PlanningSavedPlanArtifactResponse(
            artifact_id=artifact.artifact_id, status=artifact.status.value,
        )
        if artifact is not None else None
    )
    row_id = dict(
        plan_id=revision.plan_id, thread_id=revision.thread_id,
        draft_id=draft_id, revision_id=revision.revision_id,
        saved_at=revision.committed_at or revision.created_at,
        artifact=artifact_ref,
    )
    try:
        itinerary = candidate_from_payload(revision.payload)
        pending_count = len(open_items(revision))
    except Exception:
        # payload 畸形（历史/损坏数据）：最小摘要如实降级，不伪造、不吞行
        return PlanningSavedPlanResponse(**row_id, summary_available=False)
    names: list[str] = []
    seen: set[str] = set()
    for day in itinerary.days:
        for item in day.items:
            name = item.location or item.title
            if name and name not in seen:
                seen.add(name)
                names.append(name)
                if len(names) >= 20:
                    break
        if len(names) >= 20:
            break
    return PlanningSavedPlanResponse(
        **row_id,
        origin_name=itinerary.origin.name,
        day_count=len(itinerary.days),
        stop_count=sum(len(day.items) for day in itinerary.days),
        heritage_names=names,
        pending_count=pending_count,
    )


@planning_router.get("/plans", response_model=PlanningPlanListResponse)
async def list_saved_plans(
    actor: str = Depends(require_actor),
    limit: int = Query(20, ge=1, le=50, description="单页最大规划数"),
    cursor: str | None = Query(
        None, description="分页 cursor（上一页响应的 next_cursor）",
    ),
    deps: CanonicalDeps = Depends(_deps),
):
    """我的规划列表（B07-C14 §1.5）：owner-scoped 已保存规划（仅
    committed revision 非空的 plan；跨 Thread 聚合）。

    - 排序 ``(committed_at, plan_id)`` 倒序 + keyset 分页（仓储下推，
      ``next_cursor=None`` 表示已到末尾；非法 cursor 经统一错误映射 422）；
    - 已删除 Thread 的 plan 不入列（§3.4）；C11-E 遗留 committed 指针
      为空的 plan 不入列（列表按 committed 查询是 C14 语义，不伪造
      兼容，D-1 预告兑现）；
    - 行摘要解析失败 → 该行 ``summary_available=False`` 最小呈现，
      整体仍 200。
    """
    revisions, next_cursor = _plan_repo(deps).list_saved_plans(
        actor, limit=limit, cursor=cursor,
    )
    rows = [
        row for row in (
            _saved_plan_row(deps, actor, revision) for revision in revisions
        )
        if row is not None
    ]
    return PlanningPlanListResponse(plans=rows, next_cursor=next_cursor)


@planning_router.post("/planning/drafts", response_model=PlanningDraftResponse,
                      status_code=status.HTTP_201_CREATED,
                      responses={200: {"description": "该 Thread 已有草稿（幂等恢复）"}})
async def create_planning_draft(
    body: PlanningDraftCreateRequest,
    request: Request,
    actor: str = Depends(require_actor),
    deps: CanonicalDeps = Depends(_deps),
):
    """创建或恢复草稿（幂等 create-or-get；每 Thread 至多一份）。

    手动勾选逐项验证：属于当前用户收藏 + 公开可用 + 稳定 heritage ID；
    其余收藏以 ``favorites`` 优先级进入快照；默认日期 = 明日
    （source=``default``，可被对话覆盖）。重复请求返回既有草稿（200），
    不产生新草稿。
    """
    _require_thread_owner(deps, body.thread_id, actor)
    favorites = await _load_favorites(deps, request, actor)
    draft = TravelPlanningCoordinator.create_draft(
        draft_id=new_draft_id(), thread_id=body.thread_id,
        actor_user_id=actor, favorites=favorites,
        selected_ids=body.selected_heritage_ids, today=date.today(),
    )
    stored, created = _planning_repo(deps).create_or_get(draft, actor)
    payload = _draft_payload(
        stored, TravelPlanningCoordinator.choice_cards(stored, favorites)
    )
    if not created:
        return JSONResponse(status_code=200, content=payload.model_dump(mode="json"))
    return payload


@planning_router.get("/planning/drafts/{draft_id}", response_model=PlanningDraftResponse)
async def get_planning_draft(
    draft_id: str,
    actor: str = Depends(require_actor),
    deps: CanonicalDeps = Depends(_deps),
):
    """读取草稿（owner 校验；刷新恢复一致——读的是持久化快照）。"""
    validate_id("draft_id", draft_id)
    draft = _planning_repo(deps).get(draft_id, actor)
    snapshot = tuple(draft.manual_preferences) + tuple(draft.favorite_preferences)
    return _draft_payload(
        draft, TravelPlanningCoordinator.choice_cards(draft, snapshot)
    )


@planning_router.patch("/planning/drafts/{draft_id}", response_model=PlanningDraftResponse)
async def update_planning_draft(
    draft_id: str,
    body: PlanningDraftUpdateRequest,
    request: Request,
    actor: str = Depends(require_actor),
    deps: CanonicalDeps = Depends(_deps),
):
    """对话条件更新（确定性、可审计）。

    - 受控字段逐项 schema 校验（未知字段/非法枚举/超长/伪 ID 拒绝）；
    - 勾选为全量替换（服务端经 provider 实时重验 ⊆ 当前用户收藏）；
    - 乐观并发：``expected_version`` 提供时与当前版本核对（不一致 409）；
      存储层另有 FOR UPDATE 串行化兜底；
    - 每次返回最新 readiness/摘要/缺失项/下一轮卡片。
    """
    validate_id("draft_id", draft_id)
    if not body.set_fields and body.selected_heritage_ids is None:
        raise HarnessRuntimeError.from_error(
            code=ErrorCode.VALIDATION_ERROR,
            message="请求未包含任何更新内容",
        )
    repo = _planning_repo(deps)
    current = repo.get(draft_id, actor)  # owner 校验（404/403 先于条件校验）
    if (
        body.expected_version is not None
        and body.expected_version != current.version
    ):
        raise HarnessRuntimeError.from_error(
            code=ErrorCode.PLANNING_DRAFT_CONFLICT,
            message="规划草稿已被更新，请刷新后重试",
            details={"current_version": current.version},
        )
    favorites = None
    manual_entries = None
    favorite_entries = None
    if body.selected_heritage_ids is not None:
        # 勾选为全量替换：空列表 = 明确取消全部手动勾选（原手动项目
        # 回到其余收藏层），非空列表 = 服务端实时重验后替换；未提供
        # 则不重建快照（保留草稿现值）。三态语义见 apply_field_updates。
        favorites = await _load_favorites(deps, request, actor)
        try:
            manual_entries, favorite_entries = rebuild_preference_snapshot(
                favorites, body.selected_heritage_ids
            )
        except PlanningFieldSpecError as error:
            raise _domain_value_error(error) from None
    updates = [
        {"field": u.field, "value": u.value, "source": u.source}
        for u in body.set_fields
    ]
    try:
        updated = TravelPlanningCoordinator.apply_updates(
            current, updates, manual_entries=manual_entries,
            favorite_entries=favorite_entries,
        )
    except PlanningFieldSpecError as error:
        raise _domain_value_error(error) from None
    stored = repo.update(updated, expected_version=current.version)
    card_source = favorites if favorites is not None else (
        tuple(stored.manual_preferences) + tuple(stored.favorite_preferences)
    )
    return _draft_payload(
        stored, TravelPlanningCoordinator.choice_cards(stored, card_source)
    )


@planning_router.post(
    "/planning/drafts/{draft_id}/proposals",
    response_model=PlanningProposalResponse,
)
async def propose_planning_updates(
    draft_id: str,
    body: PlanningProposalRequest,
    actor: str = Depends(require_actor),
    deps: CanonicalDeps = Depends(_deps),
):
    """自然语言 → 受控更新建议（确定性解析；不写草稿、不产生 Run）。

    - 仅针对当前 actor 的草稿（owner 校验先行，跨用户/不存在按既有
      403/404 语义）；
    - 建议带 ``source=conversation_proposal`` 与
      ``requires_confirmation=true``：用户在界面确认后仍走既有受控
      PATCH（服务端按同一字段 spec 重新校验），拒绝/忽略则草稿不变；
    - 解析器离线可测、不调用模型；日期不解析（``source=default`` 仅
      服务端创建时写入）；模型/前端输入都不是可信事实。
    """
    validate_id("draft_id", draft_id)
    draft = _planning_repo(deps).get(draft_id, actor)  # owner 校验
    try:
        result = parse_update_proposals(body.text, draft)
    except PlanningFieldSpecError as error:
        raise _domain_value_error(error) from None
    return PlanningProposalResponse(
        draft_id=draft.draft_id,
        proposals=[
            PlanningProposalItemResponse(
                field=p.field, label=p.label,
                proposed_value=(
                    list(p.proposed_value)
                    if isinstance(p.proposed_value, tuple) else p.proposed_value
                ),
                display_value=p.display_value, reason=p.reason,
            )
            for p in result.proposals
        ],
        clarifying_question=result.clarifying_question,
    )


# 可直接发起生成的草稿状态——与生成 runner 同源（domain
# ``START_ENTRY_STATUSES`` 共享常量，B07-C13 防漂移；契约测试锁定相等）。
# READY=首次；候选期三态=修改/接受后重新生成；FAILED/CANCELLED=重试；
# CONFIRMED=确认后修订。COLLECTING 不在列（字段未定稿）；GENERATING 由
# 幂等/孤儿恢复分支处理。
_START_ALLOWED_STATUSES = START_ENTRY_STATUSES


def _generation_start(deps: CanonicalDeps):
    """fail-closed 解析生成 Run 入口：harness 未装配生成能力统一 503。"""
    start = getattr(deps.harness, "start_generation_run", None)
    if start is None:
        raise HarnessRuntimeError.from_error(
            code=ErrorCode.PLANNING_CAPABILITY_UNAVAILABLE,
            message="候选行程生成能力未装配",
        )
    return start


@planning_router.post("/planning/drafts/{draft_id}/start", response_model=PlanningStartResponse)
async def start_planning(
    draft_id: str,
    actor: str = Depends(require_actor),
    deps: CanonicalDeps = Depends(_deps),
):
    """开始生成候选行程（B07-C11-E；canonical Run 生命周期承载）。

    - 未就绪 → 422 并返回稳定缺失项；状态不在允许词表 → 409；
    - GENERATING：存在进行中生成 Run → 幂等返回该 Run（不重复生成）；
      无活动 Run（重启孤儿）→ GENERATING→READY 恢复后正常发起；
    - 生成 Run 复用 canonical Run 生命周期（Thread 守卫/租约/取消/事件）；
      THREAD_BUSY（对话 Run 占用 Thread）→ 409，本端点不推进草稿状态
      （入口推进由生成 runner 经 CAS 承担，无本地回滚窗口）；
    - B07-C13 入口快照：校验通过时刻的草稿状态随命令下发，runner 以
      快照做入口 CAS（校验后状态被并发动作改变 → Run 失败且不推进
      草稿，单胜者归用户动作）。
    """
    validate_id("draft_id", draft_id)
    planning = _planning_repo(deps)
    draft = planning.get(draft_id, actor)  # owner 校验
    if draft.status is PlanningDraftStatus.GENERATING:
        find = getattr(deps.harness, "find_generation_run", None)
        active = find(draft.thread_id) if find is not None else None
        if active is not None and active.status in (
            RunStatus.QUEUED, RunStatus.RUNNING, RunStatus.WAITING_FOR_USER,
        ):
            return PlanningStartResponse(
                draft_id=draft.draft_id, status=draft.status.value,
                run_id=active.run_id, run_status=active.status.value,
                message="候选行程正在生成中",
            )
        # 无活动生成 Run（生成能力未装配/Run 已终结而落态失败）：按既有
        # 孤儿恢复出口 GENERATING→READY 恢复，下次 start 以 READY 发起。
        recovered = planning.transition_status(
            draft.draft_id, actor,
            expected_status=PlanningDraftStatus.GENERATING,
            target_status=PlanningDraftStatus.READY,
        )
        if recovered is None:
            raise HarnessRuntimeError.from_error(
                code=ErrorCode.PLANNING_DRAFT_CONFLICT,
                message="草稿状态已变化，请刷新后重试",
            )
        draft = recovered
    else:
        TravelPlanningCoordinator.start_gate(draft)  # 就绪 422 门
        if draft.status not in _START_ALLOWED_STATUSES:
            raise HarnessRuntimeError.from_error(
                code=ErrorCode.PLANNING_DRAFT_CONFLICT,
                message="草稿当前状态不允许开始生成路线",
            )
    # 入口快照（B07-C13）：全部校验通过时刻的草稿状态——孤儿恢复后为
    # READY，其余为校验时的当前态。
    handle = await _generation_start(deps)(StartGenerationCommand(
        thread_id=draft.thread_id, actor_user_id=actor,
        expected_entry_status=draft.status.value,
    ))
    return PlanningStartResponse(
        draft_id=draft.draft_id,
        status=PlanningDraftStatus.GENERATING.value,
        run_id=handle.run_id, run_status=handle.status.value,
        message="候选行程生成已开始",
    )


# ── 候选行程（B07-C11-E 确立，B07-C13 扩展）：受控预览 / 接受 / 最终
#    确认 / 废弃 ────────────────────────────────────────────────────────
#
# 候选内容只读自 revision payload（``candidate_from_payload`` 无损往返），
# 不在 API 层构造或改写行程事实；接受/最终确认/废弃经候选事务协调器
# （revision 状态机 + 草稿 CAS 原子语义，冲突如实 409，不静默改写）。


def _candidate_not_found() -> HarnessRuntimeError:
    return HarnessRuntimeError.from_error(
        code=ErrorCode.PLANNING_DRAFT_NOT_FOUND,
        message="候选行程尚未生成",
    )


def _locate_candidate_for_read(deps: CanonicalDeps, draft, actor: str):
    """按草稿状态派生 revision 读取源（B07-C13 候选读取矩阵；缺失统一
    404，不泄露存在性）。

    - 候选期三态（CANDIDATE_READY/EDIT_REQUESTED/APPROVED）→ candidate
      指针；
    - CONFIRMED → committed 指针；为空时回读 candidate 指针（C11-E
      遗留数据只读兼容 shim，决策 D-1：零 DDL/DML，遗留线程不可
      accept/finalize，仅保证历史已保存行程可读）；
    - 其余状态 → 404。
    """
    plans = _plan_repo(deps).list_plans_by_thread(draft.thread_id, actor)
    plan = plans[0] if plans else None
    if plan is None:
        raise _candidate_not_found()
    pointer = plan.candidate_revision_id
    if draft.status is PlanningDraftStatus.CONFIRMED:
        pointer = plan.committed_revision_id or plan.candidate_revision_id
    if pointer is None:
        raise _candidate_not_found()
    revision = _plan_repo(deps).get_revision(pointer, actor)
    if revision.plan_id != plan.plan_id:  # 防御（store 归属校验已保证）
        raise _candidate_not_found()
    return plan, revision


def _location_payload(loc):
    return PlanningCandidateLocationResponse(
        raw_text=loc.raw_text, name=loc.name, longitude=loc.longitude,
        latitude=loc.latitude, admin_region=loc.admin_region,
        precision=loc.precision.value, source=loc.source.value,
    )


def _note_payloads(items):
    return [
        PlanningCandidateNoteResponse(
            kind=i.kind, reason=i.reason, heritage_id=i.heritage_id,
            requires_confirmation=i.requires_confirmation,
        )
        for i in items
    ]


def _candidate_artifact_ref(
    deps: CanonicalDeps, actor: str, revision,
) -> PlanningCandidateArtifactResponse | None:
    """按 (revision, "html") 查询报告 artifact 引用（B07-C14 §1.6）。

    finalize 成功后 artifact 必在（同事务落位）；无 artifact（候选期、
    C14 前旧 committed）如实 None——前端不渲染报告入口。
    """
    artifact = _artifact_svc(deps).find_for_revision(
        revision.revision_id, "html", actor,
    )
    if artifact is None:
        return None
    return PlanningCandidateArtifactResponse(
        artifact_id=artifact.artifact_id, format=artifact.format,
        status=artifact.status.value,
    )


def _narration_payload(narration):
    """行程叙述投影（B07-C21；缺席即 None——叙述是呈现增强）。"""
    if narration is None:
        return None
    return PlanningNarrationResponse(
        overview=narration.overview,
        days=[
            PlanningNarrationDayNoteResponse(
                day_index=d.day_index, title=d.title, note=d.note,
            )
            for d in narration.days
        ],
        stops=[
            PlanningNarrationStopNoteResponse(
                heritage_id=s.heritage_id,
                highlight=s.highlight, tip=s.tip,
            )
            for s in narration.stops
        ],
        unverified=list(narration.unverified),
    )


def _candidate_payload(draft, plan, revision, itinerary, *, artifact=None):
    from Agent.domain.itinerary_quality import transport_quality_blockers
    findings = list(transport_quality_blockers(itinerary))
    return PlanningCandidateResponse(
        findings=findings,
        draft_id=draft.draft_id, thread_id=draft.thread_id,
        plan_id=plan.plan_id, revision_id=revision.revision_id,
        draft_status=draft.status.value,
        revision_status=revision.status.value,
        origin=_location_payload(itinerary.origin),
        round_trip_required=itinerary.round_trip_required,
        return_journey=(PlanningCandidateReturnResponse(
            day_index=itinerary.return_journey.day_index,
            leg=PlanningCandidateLegResponse(
                from_name=itinerary.return_journey.leg.from_location.name,
                to_name=itinerary.return_journey.leg.to_location.name,
                transport_mode=itinerary.return_journey.leg.transport_mode,
                distance_km=itinerary.return_journey.leg.distance_km,
                duration_minutes=itinerary.return_journey.leg.duration_minutes,
                information_status=itinerary.return_journey.leg.information_status.value,
                source=itinerary.return_journey.leg.source,
            ),
            segments=[{
                "day_index": segment.day_index,
                "leg": PlanningCandidateLegResponse(
                    from_name=segment.leg.from_location.name, to_name=segment.leg.to_location.name,
                    transport_mode=segment.leg.transport_mode, distance_km=segment.leg.distance_km,
                    duration_minutes=segment.leg.duration_minutes,
                    information_status=segment.leg.information_status.value, source=segment.leg.source,
                ),
            } for segment in itinerary.return_journey.segments],
        ) if itinerary.return_journey else None),
        days=[
            PlanningCandidateDayResponse(
                day_index=d.day_index, plan_date=d.plan_date,
                theme=d.theme,
                items=[{
                    "activity_id": a.activity_id, "kind": a.kind,
                    "title": a.title, "description": a.description,
                    "location": a.location,
                    "information_status": a.information_status.value,
                    "heritage_id": a.heritage_id,
                    "research_record_ids": list(a.research_record_ids),
                    "start_time": a.start_time,
                    "end_time": a.end_time,
                    "duration_minutes": a.duration_minutes,
                    "source": a.source,
                    "preference_priority": a.preference_priority,
                    "visit_note": a.visit_note,
                    "location_ref": _location_payload(a.location_ref)
                    if a.location_ref is not None else None,
                } for a in d.items],
            )
            for d in itinerary.days
        ],
        legs=[
            PlanningCandidateLegResponse(
                from_name=leg.from_location.name,
                to_name=leg.to_location.name,
                transport_mode=leg.transport_mode,
                distance_km=leg.distance_km,
                duration_minutes=leg.duration_minutes,
                information_status=leg.information_status.value,
                source=leg.source,
            )
            for leg in itinerary.legs
        ],
        weather=[
            PlanningCandidateWeatherResponse(
                date_start=w.date_start, date_end=w.date_end,
                summary=w.summary,
                information_status=w.information_status.value,
                location_name=w.location_name,
                admin_region=w.admin_region,
            )
            for w in itinerary.weather
        ],
        transit_options=[
            PlanningCandidateTransitResponse(
                transport_mode=o.transport_mode,
                reachable=o.reachable,
                estimated_minutes=o.estimated_minutes,
                information_status=o.information_status.value,
                note=o.note,
            )
            for o in itinerary.transit_options
        ],
        profiles=[
            PlanningCandidateProfileResponse(
                heritage_id=p.heritage_id, name=p.name, category=p.category,
                level=p.level, batch=p.batch, region=p.region,
                introduction=p.introduction, value=p.value,
                features=p.features, history=p.history,
                inheritors=p.inheritors, protection=p.protection,
                related_works=p.related_works,
                transmission_status=p.transmission_status,
                main_image_path=p.main_image_path,
                image_paths=list(p.image_paths),
            )
            for p in itinerary.profiles
        ],
        # B07-C21：模型撰写层叙述（缺席即 None——候选不依赖叙述成立）。
        narration=_narration_payload(itinerary.narration),
        pending_items=_note_payloads(itinerary.pending_items),
        tradeoffs=_note_payloads(itinerary.tradeoffs),
        assumptions=list(itinerary.assumptions),
        artifact=artifact,
    )


@planning_router.get("/planning/drafts/{draft_id}/candidate",
                     response_model=PlanningCandidateResponse)
async def get_planning_candidate(
    draft_id: str,
    actor: str = Depends(require_actor),
    deps: CanonicalDeps = Depends(_deps),
):
    """读取当前候选/已保存行程（owner 校验；按候选读取矩阵派生读取源，
    见 ``_locate_candidate_for_read``）。"""
    validate_id("draft_id", draft_id)
    draft = _planning_repo(deps).get(draft_id, actor)
    if draft.status not in CANDIDATE_PHASE_STATUSES and (
        draft.status is not PlanningDraftStatus.CONFIRMED
    ):
        raise _candidate_not_found()
    plan, revision = _locate_candidate_for_read(deps, draft, actor)
    itinerary = candidate_from_payload(revision.payload)
    artifact = None
    if draft.status is PlanningDraftStatus.CONFIRMED:
        artifact = _candidate_artifact_ref(deps, actor, revision)
    return _candidate_payload(draft, plan, revision, itinerary, artifact=artifact)


def _candidate_transitions(deps: CanonicalDeps):
    """解析候选事务协调器（B07-C12.1 跨仓储原子语义）。

    优先使用组合根装配的 MySQL 单事务协调器；未装配（InMemory 测试组合）
    时以内存协调器按需构造——artifact 仓储**必须显式传入 deps 的常驻
    实例**（B07-C14 finalize 联动落库目标；新建临时实例会造成 artifact
    写入即丢失的断链），草稿仓储未装配仍统一 fail-closed 503。
    """
    if deps.candidate_transitions is not None:
        return deps.candidate_transitions
    return InMemoryCandidateTransitions(
        _plan_repo(deps), _planning_repo(deps),
        artifact_service=deps.artifact_service,
    )


def _candidate_action_response(
    deps: CanonicalDeps, draft_id: str, actor: str, revision, *,
    include_artifact: bool = False,
) -> PlanningCandidateActionResponse:
    """动作后重读草稿：响应携带真实落态与 version（乐观并发凭据）。

    ``include_artifact`` 仅 finalize 传 True（成功后 artifact 必在同
    事务落位）；accept/discard 恒 null（§1.6）。
    """
    draft = _planning_repo(deps).get(draft_id, actor)
    artifact = (
        _candidate_artifact_ref(deps, actor, revision)
        if include_artifact else None
    )
    return PlanningCandidateActionResponse(
        draft_id=draft_id, status=draft.status.value,
        revision_id=revision.revision_id, version=draft.version,
        artifact=artifact,
    )


def _record_candidate_audit(
    deps: CanonicalDeps, action: str, response: PlanningCandidateActionResponse,
    actor: str, revision,
) -> None:
    """成功动作的裁决审计（B07-C16 D-5；append-only）。

    仅成功动作产生记录（转移协调器失败即异常返回，走不到这里——失败
    动作零记录，审计不伪造未发生的事实）。审计失败不改写主响应：
    裁决的权威事实以 plan/revision 行为准，本表是历史索引。
    """
    store = deps.candidate_audit
    if store is None:
        return  # 未装配审计能力的组合保持向后兼容（跳过，不伪造）
    try:
        store.append(CandidateAuditRecord(
            action=action,
            actor_user_id=actor,
            draft_id=response.draft_id,
            revision_id=response.revision_id,
            plan_id=revision.plan_id,
            draft_version=response.version,
        ))
    except Exception:  # noqa: BLE001 — 审计失败不破坏已成功的裁决响应
        pass


@planning_router.post("/planning/drafts/{draft_id}/candidate/accept",
                      response_model=PlanningCandidateActionResponse)
async def accept_planning_candidate(
    draft_id: str,
    body: PlanningCandidateAcceptRequest | None = None,
    actor: str = Depends(require_actor),
    deps: CanonicalDeps = Depends(_deps),
):
    """接受当前候选（B07-C13：接受≠保存）。

    revision CANDIDATE→PREVIEW→APPROVED + 草稿 CANDIDATE_READY→APPROVED
    （单事务原子语义——任一步失败零半成功残留）。含
    ``requires_confirmation`` 未决项须 ``acknowledge_open_items=true``
    显式知悉，否则 422 并枚举明细；已接受候选重复接受如实 409。
    """
    validate_id("draft_id", draft_id)
    revision = _candidate_transitions(deps).accept_candidate(
        draft_id=draft_id, actor_user_id=actor,
        acknowledge_open_items=(
            body.acknowledge_open_items if body is not None else False
        ),
    )
    response = _candidate_action_response(deps, draft_id, actor, revision)
    _record_candidate_audit(deps, "accept", response, actor, revision)
    return response


@planning_router.get("/planning/drafts/{draft_id}/candidate/report-preview")
async def preview_planning_report(draft_id: str, expected_version: int = Query(ge=1),
                                  revision_id: str = Query(), actor: str = Depends(require_actor),
                                  deps: CanonicalDeps = Depends(_deps)):
    from Agent.domain.report_workflow import require_report_snapshot
    from Agent.domain.travel_planning import ItineraryRevision
    from Agent.infrastructure.rendering.html_report_renderer import HtmlReportRenderer
    validate_id("draft_id", draft_id)
    validate_id("revision_id", revision_id)
    draft = _planning_repo(deps).get(draft_id, actor)
    _, revision = _locate_candidate_for_read(deps, draft, actor)
    itinerary = require_report_snapshot(draft, revision, expected_version=expected_version,
                                        expected_revision_id=revision_id)
    renderer = deps.report_renderer or HtmlReportRenderer()
    render_preview = getattr(renderer, "render_preview", None)
    if not callable(render_preview):
        raise HarnessRuntimeError.from_error(code=ErrorCode.PLANNING_CAPABILITY_UNAVAILABLE,
            message="攻略预览能力未装配", retryable=True)
    rendered = render_preview(ItineraryRevision(revision_id=revision.revision_id,
        itinerary_id=itinerary.itinerary_id, itinerary=itinerary,
        status=revision.status, created_at=revision.created_at))
    return Response(content=rendered.content, media_type="text/html", headers={
        "X-Content-Type-Options": "nosniff", "Content-Security-Policy": _report_csp(),
        "Content-Disposition": "inline", "Cache-Control": "private, no-store"})


@planning_router.post("/planning/drafts/{draft_id}/report/save",
                      response_model=PlanningCandidateActionResponse)
async def save_planning_report(draft_id: str, body: PlanningReportSaveRequest,
                               actor: str = Depends(require_actor),
                               deps: CanonicalDeps = Depends(_deps)):
    validate_id("draft_id", draft_id)
    revision = _candidate_transitions(deps).save_report(draft_id=draft_id, actor_user_id=actor,
        expected_version=body.expected_version, expected_revision_id=body.revision_id,
        acknowledge_open_items=body.acknowledge_open_items)
    response = _candidate_action_response(deps, draft_id, actor, revision, include_artifact=True)
    # 最终保存仍是既有 finalize 审计语义，不创造第二个裁决状态 owner。
    _record_candidate_audit(deps, "finalize", response, actor, revision)
    return response


@planning_router.post("/planning/drafts/{draft_id}/candidate/finalize",
                      response_model=PlanningCandidateActionResponse)
async def finalize_planning_candidate(
    draft_id: str,
    actor: str = Depends(require_actor),
    deps: CanonicalDeps = Depends(_deps),
):
    """最终确认已接受候选（B07-C13：接受→最终确认两段式）。

    revision APPROVED→COMMITTED（乐观并发 base 三方一致）+ 草稿
    APPROVED→CONFIRMED（单事务原子语义）；仅已接受候选可最终确认，
    其余状态如实 409。
    """
    validate_id("draft_id", draft_id)
    # B07-C21 空行程守卫：blocked 候选（无行程日，多为出发地/项目信息
    # 未解析成功）禁止最终确认——确认会不可逆落库并渲染出空报告。拒绝
    # 时给可行动作指引（废弃候选 → 修改出发地 → 重新生成），不伪造空报告。
    # 无既有候选（plan/指针缺失）不改判：语义仍由协调器按既有 409 报出。
    draft = _planning_repo(deps).get(draft_id, actor)
    try:
        _, revision = _locate_candidate_for_read(deps, draft, actor)
    except HarnessRuntimeError:
        revision = None
    else:
        if not candidate_from_payload(revision.payload).days:
            raise HarnessRuntimeError.from_error(
                code=ErrorCode.PLANNING_DRAFT_CONFLICT,
                message="该候选没有可用行程，"
                        "无法最终确认；请查看具体原因，继续讨论并重新生成",
            )
    revision = _candidate_transitions(deps).finalize_candidate(
        draft_id=draft_id, actor_user_id=actor,
    )
    response = _candidate_action_response(
        deps, draft_id, actor, revision, include_artifact=True,
    )
    _record_candidate_audit(deps, "finalize", response, actor, revision)
    return response


@planning_router.post("/planning/drafts/{draft_id}/candidate/discard",
                      response_model=PlanningCandidateActionResponse)
async def discard_planning_candidate(
    draft_id: str,
    actor: str = Depends(require_actor),
    deps: CanonicalDeps = Depends(_deps),
):
    """废弃当前候选（B07-C13：候选期三态均可废弃）。

    revision → DISCARDED 清指针（历史行保留）+ 草稿按就绪派生回
    READY/COLLECTING；单事务原子语义——任一步失败零半成功残留。
    """
    validate_id("draft_id", draft_id)
    revision = _candidate_transitions(deps).discard_candidate(
        draft_id=draft_id, actor_user_id=actor,
    )
    response = _candidate_action_response(deps, draft_id, actor, revision)
    _record_candidate_audit(deps, "discard", response, actor, revision)
    return response
