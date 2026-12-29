# -*- coding: utf-8 -*-
"""规划需求、工作稿和攻略的 HTTP 读写入口。

这里按登录用户与会话读取草稿和报告，并将版本与可交付状态投影给工作台。
行程编辑、模型运行和报告发布由各自的应用服务执行。
"""

from __future__ import annotations

import logging
from collections.abc import Mapping

from fastapi import APIRouter, Depends, Request, status
from fastapi.responses import JSONResponse

from Agent.core.contracts import HarnessRuntimeError
from Agent.core.contracts import (
    ErrorCode,
    new_draft_id,
    validate_id,
)
from Agent.core.contracts.clock import beijing_today
from Agent.domain.planning_draft.planning import (
    FIELD_LABELS,
    FieldSpecError as PlanningFieldSpecError,
    TravelPlanningCoordinator,
)
from Agent.api_v1.favorites import load_user_favorites
from Agent.domain.planning_draft.planning import rebuild_preference_snapshot

from .deps import CanonicalDeps
from .errors import OPENAPI_ERROR_RESPONSES
from .routes import (
    _deps,
    _fallback_issue_counts,
    _plan_repo,
    _require_thread_owner,
    require_actor,
)
from .schemas import (
    PlanningBootstrapResponse,
    PlanningChoiceCardResponse,
    PlanningDraftCreateRequest,
    PlanningDraftResponse,
    PlanningDraftSummaryResponse,
    PlanningDraftUpdateRequest,
    PlanningFavoriteItemResponse,
    PlanningReadinessResponse,
)

# 产品资源 router：统一错误响应文档——与 routes.product router 同一状态码
# 集合约定，payload 形状唯一来源仍是 errors.py handlers。
_LOGGER = logging.getLogger(__name__)
planning_router = APIRouter(
    prefix="/api/v1", responses=OPENAPI_ERROR_RESPONSES,
)


@planning_router.get("/threads/{thread_id}/working-plan")
async def get_working_plan(thread_id: str, actor: str = Depends(require_actor),
                           deps: CanonicalDeps = Depends(_deps)):
    from Agent.domain.itinerary.working_plan import working_snapshot, working_view

    validate_id("thread_id", thread_id)
    _require_thread_owner(deps, thread_id, actor)
    planning = _planning_repo(deps)
    if planning.get_by_thread(thread_id, actor) is None:
        return None
    snapshot = working_snapshot(planning, _plan_repo(deps), thread_id, actor)
    from Agent.orchestration.place_scope import working_place_scope
    research_store = getattr(deps, "research_store", None)
    from Agent.orchestration.place_scope import load_place_scope_records
    from Agent.orchestration.report.report_readiness import (
        load_report_research_records, load_thread_research_records,
        predict_report_readiness,
    )
    report_service = getattr(deps, "report_service", None)
    revision = snapshot[2]
    # 就绪预测与报告保存同源：冻结工作稿引用的证据优先取回、再按窗口补充，
    # 不能只读最新 200 条（长会话中已引用的路线/坐标证据会被窗口漏掉）。
    if report_service is not None and hasattr(report_service, "research_records"):
        records = report_service.research_records(
            thread_id, actor,
            plan_payload=revision.payload if revision is not None else None)
    elif revision is not None:
        records = load_report_research_records(
            research_store, thread_id, actor, revision.payload)
    else:
        records = load_thread_research_records(research_store, thread_id, actor)
    scope_records = (load_place_scope_records(
        research_store, thread_id=thread_id, actor_user_id=actor)
        if research_store is not None else None)
    scope = working_place_scope(
        research_store,
        thread_id=thread_id, actor_user_id=actor, plan=snapshot[3],
        records=scope_records)
    prediction = (predict_report_readiness(revision.payload, records)
                  if revision is not None else None)
    return working_view(*snapshot, place_scope=scope, report_prediction=prediction)


def _report_service(deps):
    if deps.report_service is None:
        raise HarnessRuntimeError.from_error(code=ErrorCode.PLANNING_CAPABILITY_UNAVAILABLE,
                                             message="报告功能未配置", retryable=True)
    return deps.report_service


@planning_router.get("/threads/{thread_id}/report-operations/latest")
async def latest_report_operation(thread_id: str, actor: str = Depends(require_actor),
                                  deps: CanonicalDeps = Depends(_deps)):
    validate_id("thread_id", thread_id)
    _require_thread_owner(deps, thread_id, actor)
    service = _report_service(deps)
    operation = service.operations.latest_for_thread(thread_id, actor)
    if operation is None:
        return None
    result = service.result(operation)
    if operation["run_id"]:
        run = await deps.harness.get_run(operation["run_id"])
        result["run"] = {"run_id": run.run_id, "status": run.status.value}
    if operation["status"] == "saved":
        # 待确认/未测量交通/待核实数量统一取自保存时的报告元数据（与工作稿
        # 读模型同一口径：route_unmeasured 与 decision 分开，不混成一个数）；
        # 历史 artifact 无元数据时按工作稿与已核实返程归属回退计算。
        try:
            from Agent.domain.itinerary.activity_plan import ActivityPlan

            counts = result.get("issue_counts")
            if not isinstance(counts, Mapping):
                revision = deps.plan_repo.get_revision(
                    operation["source_revision_id"], actor)
                plan = ActivityPlan.from_payload(revision.payload)
                counts = _fallback_issue_counts(deps, actor, thread_id, plan)
            result["pending_count"] = counts.get("pending_count")
            result["route_unmeasured_count"] = counts.get("route_unmeasured_count")
            result["verification_count"] = counts.get("verification_count")
        except Exception:  # noqa: BLE001 — 历史/损坏 payload 不伪造数量
            result["pending_count"] = None
            result["route_unmeasured_count"] = None
            result["verification_count"] = None
    if operation["status"] != "saved":
        # 更新失败/未完成时，最新**成功**报告的入口仍可恢复——前端不猜测、
        # 不翻历史列表，服务端单点给出 last_saved 摘要。
        plan = deps.plan_repo.get_plan(operation["plan_id"], actor)
        if plan is not None and plan.latest_report_id:
            artifact = deps.artifact_service.get(plan.latest_report_id, actor)
            if artifact is not None:
                metadata = artifact.metadata or {}
                saved_counts = metadata.get("issue_counts")
                if not isinstance(saved_counts, Mapping):
                    saved_counts = {}
                result["last_saved"] = {
                    "artifact_id": artifact.artifact_id,
                    "source_revision_id": artifact.revision_id,
                    "report_version": metadata.get("report_version"),
                    "assessment": metadata.get("assessment"),
                    "assessment_label": metadata.get("assessment_label"),
                    "purpose": metadata.get("purpose"),
                    "pending_count": saved_counts.get("pending_count"),
                    "route_unmeasured_count": saved_counts.get("route_unmeasured_count"),
                    "verification_count": saved_counts.get("verification_count"),
                    "content_url": f"/api/v1/artifacts/{artifact.artifact_id}/content",
                }
    return result


@planning_router.get("/report-operations/{operation_id}")
async def get_report_operation(operation_id: str, actor: str = Depends(require_actor),
                               deps: CanonicalDeps = Depends(_deps)):
    validate_id("report_operation_id", operation_id)
    service = _report_service(deps)
    operation = service.operations.get(operation_id, actor)
    _require_thread_owner(deps, operation["thread_id"], actor)
    return service.result(operation)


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
    pending = readiness.pending_fields
    return PlanningReadinessResponse(
        ready=readiness.ready,
        stage=("requirements_collected" if readiness.ready else "collecting_requirements"),
        missing_fields=list(pending),
        missing_labels=[FIELD_LABELS[field] for field in pending],
        has_preference_source=readiness.has_preference_source,
        summary_lines=list(readiness.summary_lines),
    )


def _draft_payload(draft, cards):
    return PlanningDraftResponse(
        draft_id=draft.draft_id, thread_id=draft.thread_id,
        status=draft.status.value, version=draft.version,
        created_at=draft.created_at, updated_at=draft.updated_at,
        requirements={field: dict(entry) for field, entry in draft.requirements.entries.items()},
        deferred_fields=sorted(draft.requirements.deferred),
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
        selected_ids=body.selected_heritage_ids, today=beijing_today(),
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
    if stored.version != current.version and deps.plan_repo is not None:
        # 需求经 PATCH 更新后与对话工具/Ask 写入口共用同一影响核对：
        # 软条件自动同步既有工作稿，结构性变更保留待核对状态。
        from Agent.orchestration.requirements_reconcile import reconcile_working_plan

        try:
            reconcile_working_plan(
                plan_store=deps.plan_repo, draft=stored,
                previous_draft=current, actor_user_id=actor)
        except Exception as exc:  # noqa: BLE001 — 需求已保存，核对失败不伪装成功
            _LOGGER.warning(
                "规划需求更新后工作稿核对失败（需求已保存）：draft=%s err=%s",
                stored.draft_id, type(exc).__name__)
    card_source = favorites if favorites is not None else (
        tuple(stored.manual_preferences) + tuple(stored.favorite_preferences)
    )
    return _draft_payload(
        stored, TravelPlanningCoordinator.choice_cards(stored, card_source)
    )
