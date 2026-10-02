# -*- coding: utf-8 -*-
"""候选接受/最终确认/废弃的单一裁决门（B07-C13；B07-C14 扩展渲染联动）。

accept/finalize/discard 的裁决逻辑（草稿状态门、未决项 acknowledge 门、
废弃目标态派生）与 finalize 渲染联动的共享步骤（渲染输入构造、异常
归一）在此单点维护；两个候选协调器
（:class:`~Agent.api_v1.travel_candidate_actions.InMemoryCandidateTransitions`
与 :class:`~Agent.infrastructure.persistence.candidate_transitions.MySqlCandidateTransitions`）
在各自锁/事务域内调用本模块——只做事务管道，不复制裁决语义（防双写
漂移，正式规格 §7.7）。

边界：纯函数 + 值校验；不持锁、不开事务、不感知 HTTP/存储实现。
"""

from __future__ import annotations

from Agent.core.contracts import ErrorCode, RevisionStatus
from Agent.domain.planning_draft.planning import (
    CANDIDATE_PHASE_STATUSES,
    PlanningDraftStatus,
    ready_or_collecting,
)
from Agent.domain.itinerary.travel_planning import (
    ItineraryRevision,
    candidate_from_payload,
    provider_unavailable_error,
)
from Agent.core.contracts import HarnessRuntimeError
from Agent.domain.itinerary.itinerary_quality import require_transport_complete

__all__ = [
    "adjudicate_accept",
    "adjudicate_finalize",
    "adjudicate_discard_target",
    "open_items",
    "build_render_input",
    "render_finalized_report",
    "FINALIZE_REPORT_METADATA",
]

#: finalize 联动产出的 html artifact 元数据（renderer/template 版本，
#: 记入 artifact 行 metadata——版本追溯凭据，JSON 可序列化）。
FINALIZE_REPORT_METADATA = {
    "renderer": "html_report_renderer",
    "template_version": "c14-base",
}


def _err(code: ErrorCode, message: str, **details) -> HarnessRuntimeError:
    return HarnessRuntimeError.from_error(
        code=code, message=message, details=details or None,
    )


def open_items(revision) -> tuple:
    """统计候选 revision payload 中 requires_confirmation 的未决项。

    accept 门与"我的规划"列表 ``pending_count``（B07-C14）同口径单点。
    """
    itinerary = candidate_from_payload(revision.payload)
    return tuple(
        item for item in (*itinerary.pending_items, *itinerary.tradeoffs)
        if item.requires_confirmation
    )


def _require_non_empty_itinerary(itinerary, *, action: str) -> None:
    """空行程硬拦（B07-C21 / C69"无有效行程"）：接受与最终确认共用。

    该规则曾分别写在两个裁决门里；同一判据分头表达容易漂移，故同源为
    一处——只有面向用户的动作措辞不同。``empty_itinerary`` 标记同时供
    前端区分"结构为空"与其它校验失败。
    """
    if not itinerary.days:
        raise _err(
            ErrorCode.VALIDATION_ERROR,
            f"该候选行程没有任何行程日，无法{action}；"
            "请查看待确认原因，继续讨论或重新生成",
            empty_itinerary=True,
        )


def adjudicate_accept(*, draft_status: PlanningDraftStatus, revision,
                      acknowledge_open_items: bool) -> tuple:
    """接受候选裁决门。

    - 草稿必须处于 ``CANDIDATE_READY``（``EDIT_REQUESTED``/``APPROVED``
      不接受——修改确认后须重新生成 / 已接受，409）；
    - **空行程候选禁止接受**（B07-C21）：days 为空的 blocked 候选没有
      可接受的内容，``acknowledge_open_items`` 也不能绕过——唯一出路是
      废弃候选、修正出发地后重新生成（防"一路确认成空报告"）；
    - 候选含 requires_confirmation 未决项时必须显式
      ``acknowledge_open_items=True``（"知悉并接受"），否则 422 并在
      details 枚举未决项（kind/heritage_id/数量）；无未决项时 flag 任意
      （幂等容忍）。

    返回未决项 tuple（供审计/响应明细；可能为空）。
    """
    if draft_status is not PlanningDraftStatus.CANDIDATE_READY:
        raise _err(
            ErrorCode.PLANNING_DRAFT_CONFLICT,
            "当前没有可接受的候选行程", status=draft_status.value,
        )
    itinerary = candidate_from_payload(revision.payload)
    _require_non_empty_itinerary(itinerary, action="接受")
    require_transport_complete(itinerary)
    open_items_tuple = tuple(
        item for item in (*itinerary.pending_items, *itinerary.tradeoffs)
        if item.requires_confirmation
    )
    if open_items_tuple and not acknowledge_open_items:
        raise _err(
            ErrorCode.VALIDATION_ERROR,
            "候选行程存在待确认项，请知悉后显式确认接受",
            open_item_count=len(open_items_tuple),
            open_items=[
                {"kind": item.kind, "heritage_id": item.heritage_id,
                 "reason": item.reason}
                for item in open_items_tuple
            ],
        )
    return open_items_tuple


def adjudicate_finalize(*, draft_status: PlanningDraftStatus,
                        revision) -> None:
    """最终确认裁决门：草稿 ``APPROVED`` 且 revision ``APPROVED``。

    revision 是否为当前 candidate 与 based_on 乐观并发由调用方
    （候选定位 + commit）承担；本门只裁决状态前提。**空行程候选禁止
    最终确认**（B07-C21，防历史 approved 空候选落成正式报告）。
    """
    if draft_status is not PlanningDraftStatus.APPROVED:
        raise _err(
            ErrorCode.PLANNING_DRAFT_CONFLICT,
            "当前没有可最终确认的候选行程", status=draft_status.value,
        )
    if revision.status is not RevisionStatus.APPROVED:
        raise _err(
            ErrorCode.PLAN_REVISION_CONFLICT,
            "候选行程尚未处于已接受状态", status=revision.status.value,
        )
    itinerary = candidate_from_payload(revision.payload)
    _require_non_empty_itinerary(itinerary, action="保存为正式行程")
    require_transport_complete(itinerary)


def adjudicate_discard_target(draft) -> PlanningDraftStatus:
    """废弃裁决门 + 目标态派生。

    候选期三态均可废弃（409 否则）；目标态按当前草稿完整内容
    （requirements + 偏好快照）就绪派生——落库 ``READY`` 必满足就绪
    （READY 不变量），否则回 ``COLLECTING``。
    """
    if draft.status not in CANDIDATE_PHASE_STATUSES:
        raise _err(
            ErrorCode.PLANNING_DRAFT_CONFLICT,
            "当前没有可废弃的候选行程", status=draft.status.value,
        )
    return ready_or_collecting(draft)


# ── finalize 渲染联动（B07-C14；两协调器共享的渲染步骤） ─────────────────

def build_render_input(committed):
    """committed revision → 渲染输入（P1-1：必须以 commit 返回的
    COMMITTED 拷贝为源，禁止用提交前对象构造）。"""
    itinerary = candidate_from_payload(committed.payload)
    return ItineraryRevision(
        revision_id=committed.revision_id,
        itinerary_id=itinerary.itinerary_id,
        itinerary=itinerary,
        status=RevisionStatus.COMMITTED,
        created_at=committed.committed_at or committed.created_at,
    )


def render_finalized_report(renderer, committed):
    """finalize 渲染步骤（P1-5：步骤内全部异常统一归一，不区分根因）。

    渲染是纯函数，失败面 = payload 边界/编程错误——确定性可复现，
    ``retryable=False``（重试不恢复；逃逸口 = 废弃候选重新生成）。
    包装为 503 ``PLANNING_CAPABILITY_UNAVAILABLE``（capability=report，
    固定文案）——payload 畸形的 VALIDATION_ERROR 与渲染器内部
    COMMITTED 门均属内部失败语义，不直接对 HTTP 可见。
    """
    try:
        return renderer.render(build_render_input(committed))
    except Exception as exc:
        raise provider_unavailable_error(
            retryable=False, details={"capability": "report"},
        ) from exc
