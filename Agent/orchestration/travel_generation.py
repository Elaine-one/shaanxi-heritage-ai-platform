# -*- coding: utf-8 -*-
"""旅行候选行程生成 runner（B07-C11-E；``api_v1`` 应用服务层）。

把"开始生成路线"接到 canonical Run 生命周期：:class:`TravelGenerationRunner`
实现 :mod:`Agent.runtime.persistent_harness` 注入的 ``generation_runner``
协议位（``async __call__(*, run_id, thread_id, actor_user_id, emit,
is_cancelled) -> str``）——Run 的创建、Thread 守卫、状态机、执行租约、
取消与终结全部由 :class:`PersistentHeritageHarness` 承担（不另造脱离
Run 的后台任务系统）；本类只编排生成本身：

1. 读取草稿并校验生成入口词表（READY/CANDIDATE_READY/FAILED/CANCELLED/
   CONFIRMED，与 start 端点白名单一致；COLLECTING/GENERATING 拒绝——
   未就绪/进行中不生成；入口推进一律 CAS ``expected=当前态``）；
2. CAS 推进草稿 READY→GENERATING（并发先行者按冲突拒绝）；
3. 出发地经 :class:`GeocodingProvider` 解析（歧义/不可解析/能力不可用
   → 保留原始地点并附待确认提示，不任选、不编造坐标）；
4. 确定性规划引擎生成 :class:`CandidateItinerary`（取消检查点贯穿）；
5. 结果持久化为当前 Plan/Revision 契约的 revision；可修复的路线事实缺口
   随工作稿返回，不把它们转换成 FAILED（``candidate_to_payload`` envelope；
   被替换的 active candidate 明确标记 discarded）；
6. CAS 推进草稿 GENERATING→CANDIDATE_READY；技术失败/取消按
   GENERATING→FAILED/CANCELLED 如实落态（不伪造成功）。

边界：不读 env；不感知 HTTP/FastAPI；``emit`` 只投递 allow-list 摘要
（服务端生成 ID 与计数），不携带 provider 异常正文或用户敏感字段。
"""

from __future__ import annotations

import asyncio
import logging
import uuid
from dataclasses import replace
from typing import Any, Callable

from Agent.core.contracts import ErrorCode, new_plan_id
from Agent.domain.plan_artifacts.plan import PlanRevision, RevisionStatus
from Agent.domain.planning_draft.planning import (
    START_ENTRY_STATUSES,
    PlanningDraftStatus,
    compute_readiness,
)
from Agent.domain.itinerary.location_disambiguation import (
    disambiguate_candidates,
)
from Agent.domain.itinerary.travel_planning import (
    CapabilityState,
    CandidateItinerary,
    ItineraryPendingItem,
    LocationRef,
    LocationPrecision,
    TradeOffNote,
    candidate_to_payload,
)
from Agent.runtime import HarnessRuntimeError
from Agent.domain.itinerary.itinerary_quality import (
    transport_gate_clear,
    transport_quality_blockers,
)
from Agent.domain.itinerary.route_focus import validate_focus_ids

__all__ = ["TravelGenerationRunner"]

_LOG = logging.getLogger(__name__)

# 出发地解析缺口的固定文案（不含 provider 名/URL/异常正文）。
_ORIGIN_UNAVAILABLE = "地点解析能力暂不可用，出发地暂未能解析为确切位置"
# B07-C21：原文案要求「请在对话中进一步说明后重新生成」——但界面里并没有
# 补填出发地的入口（问答卡已答过、不再出现），那句话是死路。改为如实说明
# 歧义并指向唯一可行动作（改出发地后重新生成）。
_ORIGIN_AMBIGUOUS = (
    "出发地「{name}」存在 {count} 个同名候选位置，"
    "无法确定具体是哪一个：请把出发地改得更具体（如「西安市」「碑林区」）"
    "后重新生成"
)
_ORIGIN_UNRESOLVABLE = "出发地「{name}」暂未能解析为确切位置，请检查后重新生成"

class _OriginChoice:
    """一次出发地判定（选定地点 + 可复核的中文依据）。"""

    __slots__ = ("location", "reason")

    def __init__(self, location: LocationRef, reason: str) -> None:
        self.location = location
        self.reason = reason


def _origin_note(raw: str, decision) -> str:
    """确定性消歧的判定说明（写入候选假设，用户可复核可推翻）。"""
    return (
        f"出发地「{raw}」存在多个同名候选，"
        f"已按{decision.reason}判定为「{decision.location.name}」，"
        "如非本意请修改出发地后重新生成"
    )


# Run COMPLETED 时的完成摘要由服务端质量门派生，不能把“字段齐全”写成
# “路线可用”。

# 生成入口词表：与 start 端点白名单同源（domain ``START_ENTRY_STATUSES``
# 共享常量，B07-C13 防漂移；契约测试锁定相等）。READY=首次；候选期三态=
# 修改/接受后重新生成；FAILED/CANCELLED=失败/取消后重试；CONFIRMED=确认
# 后修订（旧候选在本次生成中显式 discarded，revision 行保留历史）。
# COLLECTING/GENERATING 不在列（未就绪/进行中，不重复生成）。
_START_ENTRY_STATUSES = START_ENTRY_STATUSES


def _err(code: ErrorCode, message: str, **details) -> HarnessRuntimeError:
    return HarnessRuntimeError.from_error(
        code=code, message=message, details=details or None,
    )


def _text_only_origin(raw_text: str) -> LocationRef:
    """无坐标出发地（仅原文；blocked 候选语义由引擎承载）。"""
    return LocationRef(raw_text=raw_text, name=raw_text)


class TravelGenerationRunner:
    """候选行程生成 runner（组合根显式装配；依赖全部显式注入）。"""

    def __init__(
        self, *,
        planning_store,
        plan_store,
        planner,
        geocoding=None,
        origin_arbiter=None,
        narrator=None,
        guide_builder=None,
        focus_selector=None,
        day_planner=None,
    ) -> None:
        # planning_store/plan_store：持久化 owner（structural 协议位）；
        # planner：DeterministicItineraryPlanner；geocoding：出发地解析
        # provider（None = 地点解析能力未装配 → blocked 候选 + 待确认）；
        # origin_arbiter：出发地歧义仲裁（B07-C21，None = 不仲裁，确定性
        # 打分定不了就如实呈现歧义）；narrator：行程叙述撰写（B07-C21，
        # None = 不撰写，候选仍完整可用——叙述是呈现增强，不是事实来源）。
        self._planning_store = planning_store
        self._plan_store = plan_store
        self._planner = planner
        self._geocoding = geocoding
        self._origin_arbiter = origin_arbiter
        self._narrator = narrator
        self._guide_builder = guide_builder
        self._focus_selector = focus_selector
        self._day_planner = day_planner

    @property
    def guide_builder(self):
        return self._guide_builder

    async def __call__(
        self, *,
        run_id: str,
        thread_id: str,
        actor_user_id: str,
        emit: Callable[..., None],
        is_cancelled: Callable[[], bool],
        expected_entry_status: str | None = None,
        enrich_guide: bool = True,
        focus_ids: tuple[str, ...] | None = None,
        expected_draft_version: int | None = None,
    ) -> str:
        draft = self._planning_store.get_by_thread(thread_id, actor_user_id)
        if draft is None:
            raise _err(ErrorCode.PLANNING_DRAFT_NOT_FOUND, "规划草稿不存在")
        if expected_draft_version is not None and draft.version != expected_draft_version:
            raise _err(ErrorCode.PLANNING_DRAFT_CONFLICT, "规划条件已变化，请读取最新草稿再试")
        if not enrich_guide:
            if not compute_readiness(draft).ready:
                raise _err(ErrorCode.VALIDATION_ERROR, "请先在对话中补齐关键规划条件")
            if draft.status in (PlanningDraftStatus.APPROVED, PlanningDraftStatus.CONFIRMED):
                raise _err(ErrorCode.PLANNING_DRAFT_CONFLICT, "请先明确修改条件，不能自动替换已接受或保存的行程")
        if focus_ids is not None:
            try:
                focus_ids = validate_focus_ids(draft, focus_ids)
            except ValueError as error:
                raise _err(ErrorCode.VALIDATION_ERROR, str(error)) from None
        if (
            expected_entry_status is not None
            and draft.status.value != expected_entry_status
        ):
            # B07-C13 入口快照 CAS：start 校验通过后草稿状态已被并发动作
            # （接受/最终确认/编辑/废弃）改变——本 Run 失败且不推进草稿，
            # 单胜者归用户动作（防已接受候选被后台生成静默摧毁）。
            raise _err(
                ErrorCode.PLANNING_DRAFT_CONFLICT,
                "草稿状态已变化，请刷新后重试",
                draft_id=draft.draft_id,
            )
        if draft.status not in _START_ENTRY_STATUSES:
            # 入口词表与 start 端点白名单一致（重试/接受后修订均为显式
            # 入口）；COLLECTING/GENERATING 拒绝（未就绪/进行中）。
            raise _err(
                ErrorCode.VALIDATION_ERROR,
                "规划草稿未就绪，不能开始生成路线",
            )
        emit("开始生成候选行程", {"draft_id": draft.draft_id})
        advanced = self._planning_store.transition_status(
            draft.draft_id, actor_user_id,
            expected_status=draft.status,
            target_status=PlanningDraftStatus.GENERATING,
            **({"expected_version": expected_draft_version} if expected_draft_version is not None else {}),
        )
        if advanced is None:
            raise _err(
                ErrorCode.PLANNING_DRAFT_CONFLICT,
                "草稿状态已变化，请刷新后重试",
            )
        draft = advanced
        try:
            return await self._generate(
                draft, run_id=run_id,
                actor_user_id=actor_user_id,
                emit=emit,
                is_cancelled=is_cancelled,
                expected_entry_status=expected_entry_status,
                enrich_guide=enrich_guide,
                focus_ids=focus_ids,
            )
        except asyncio.CancelledError:
            self._settle(
                draft.draft_id, actor_user_id,
                target=PlanningDraftStatus.CANCELLED,
            )
            raise
        except HarnessRuntimeError:
            self._settle(
                draft.draft_id, actor_user_id,
                target=PlanningDraftStatus.FAILED,
            )
            raise
        except Exception as exc:  # noqa: BLE001 — 兜底归一化（不泄内部正文）
            self._settle(
                draft.draft_id, actor_user_id,
                target=PlanningDraftStatus.FAILED,
            )
            raise HarnessRuntimeError.from_error(
                code=ErrorCode.TOOL_ERROR,
                message="候选行程生成失败（已安全终止）",
                details={"run_id": run_id},
            ) from exc

    # ── 生成主体（GENERATING 态内执行；取消检查点贯穿） ──────────────────

    async def _generate(
        self, draft, *,
        actor_user_id: str,
        emit: Callable[..., None],
        is_cancelled: Callable[[], bool],
        expected_entry_status: str | None = None,
        run_id: str = "planning-aux",
        enrich_guide: bool = True,
        focus_ids: tuple[str, ...] | None = None,
    ) -> str:
        def cancel_check() -> None:
            if is_cancelled():
                raise asyncio.CancelledError()

        origin, origin_pending, origin_note = await self._resolve_origin(
            draft, cancel_check,
        )
        cancel_check()
        # 阶段进度（B07-C16 D-2）：每条 PROGRESS 对应 runner 真实步骤，
        # allow-list 摘要，无百分比/无引擎内部粒度虚构。
        emit("正在规划每日行程并核对开放、天气与交通信息", {
            "draft_id": draft.draft_id,
        })
        transport_mode = (
            draft.requirements.value_of("travel_mode") or "undecided"
        )
        focus = None
        focus_failed = False
        if (focus_ids is None and self._focus_selector is not None and not draft.manual_preferences
                and draft.favorite_preferences and origin.longitude is not None):
            emit("正在结合偏好选择非遗主线", {"draft_id": draft.draft_id})
            try:
                focus = await self._focus_selector.select(
                    draft, origin=origin, run_id=run_id, thread_id=draft.thread_id,
                    actor_user_id=actor_user_id, is_cancelled=is_cancelled,
                )
                focus_failed = focus is None
            except Exception:
                # 不泄漏模型/厂商正文；取消是 BaseException，照常传播。
                focus_failed = True
            cancel_check()
        if focus_failed:
            emit("主线选择尚未完成，需继续讨论或重新生成", {"draft_id": draft.draft_id})
            itinerary = CandidateItinerary(
                itinerary_id=uuid.uuid4().hex, draft_id=draft.draft_id, origin=origin,
                pending_items=tuple(origin_pending) + (ItineraryPendingItem(
                    kind="other", reason="主线选择尚未形成可靠结果，请继续讨论偏好或重试生成；未自动纳入全部收藏",
                ),),
            )
        else:
            async def arrange_days(context):
                return await self._day_planner.arrange(
                    context, run_id=run_id, thread_id=draft.thread_id,
                    actor_user_id=actor_user_id, is_cancelled=is_cancelled,
                )

            itinerary: CandidateItinerary = await self._planner.plan_itinerary(
                draft, origin=origin, transport_mode=transport_mode,
                itinerary_id=uuid.uuid4().hex,
                cancel_check=cancel_check,
                origin_pending=origin_pending,
                origin_note=origin_note,
                **({"day_planner": arrange_days} if self._day_planner is not None else {}),
                **({"focus_ids": focus_ids} if focus_ids is not None else
                   {"focus_ids": focus.selected_ids} if focus is not None else {}),
            )
            if focus is not None:
                itinerary = replace(
                    itinerary, tradeoffs=itinerary.tradeoffs + focus.omissions,
                    assumptions=itinerary.assumptions + ("主线偏好建议（不代表交通或预算已核实）：" + focus.summary,),
                )
            elif focus_ids is not None and not draft.manual_preferences:
                omitted = tuple(TradeOffNote(
                    kind="other", heritage_id=item.heritage_id, requires_confirmation=False,
                    reason="本轮主线建议未纳入收藏「" + item.name + "」，仍保留为偏好参考，可继续讨论调整",
                ) for item in draft.favorite_preferences if item.heritage_id not in focus_ids)
                itinerary = replace(itinerary, tradeoffs=itinerary.tradeoffs + omitted)
        cancel_check()
        # B07-C21 叙述层：骨架（项目/时刻/路线/天气）已定，由模型撰写
        # 总述、每日导读与单站看点——只增添可读性，不改事实。失败/超时
        # 返回 None 即回退确定性呈现（候选不依赖叙述而成立）。
        if enrich_guide and (self._guide_builder is not None or self._narrator is not None) and itinerary.days:
            emit("正在构建攻略，可按需补查资料" if self._guide_builder is not None
                 else "正在撰写行程说明", {"draft_id": draft.draft_id})
            try:
                if self._guide_builder is not None:
                    narration = await self._guide_builder.build(
                        itinerary, requirements=draft.requirements, run_id=run_id,
                        thread_id=draft.thread_id, actor_user_id=actor_user_id,
                        emit=emit, is_cancelled=is_cancelled,
                    )
                else:
                    narration = await self._narrator.narrate(
                        itinerary, requirements=draft.requirements,
                    )
            except Exception:
                # 叙述是增强步骤：实现方异常一律降级为"无叙述"（协议
                # 要求实现方自行吞异常返回 None，这里再兜一层防御），
                # 绝不让可读性文本拖垮候选生成。CancelledError 不入此支
                # （BaseException，取消照常传播）。
                narration = None
            if narration is not None:
                itinerary = replace(itinerary, narration=narration)
            elif self._guide_builder is not None:
                emit("攻略补查或说明尚未完成，已保留行程骨架供继续讨论", {"draft_id": draft.draft_id})
            cancel_check()
        emit("正在组装候选行程", {"draft_id": draft.draft_id})
        plan = self._ensure_plan(
            thread_id=draft.thread_id, actor_user_id=actor_user_id,
        )
        self._discard_stale_candidate(
            plan, actor_user_id, entry_snapshot=expected_entry_status,
        )
        revision = PlanRevision(
            revision_id=str(uuid.uuid4()),
            plan_id=plan.plan_id,
            thread_id=draft.thread_id,
            # B07-C13：candidate 基于当前 committed（无 committed 为空），
            # 支撑最终确认的乐观并发 base 校验（三方一致）。
            based_on_revision_id=plan.committed_revision_id,
            payload=candidate_to_payload(itinerary),
            status=RevisionStatus.CANDIDATE,
            created_by_user_id=actor_user_id,
        )
        self._plan_store.add_revision(revision, actor_user_id)
        findings = transport_quality_blockers(itinerary)
        if not itinerary.days:
            progress_message = "行程尚无可用日程，保留工作稿供继续讨论"
        elif findings:
            progress_message = "行程工作稿已生成，部分路线信息待继续核对"
        else:
            progress_message = "行程工作稿已生成，可以继续讨论或制作攻略"
        emit(
            progress_message,
            {"revision_id": revision.revision_id,
             "pending_count": len(itinerary.pending_items)},
        )
        # 正式规格 §90：**路线质量门通过才允许草稿进入 candidate_ready**。
        # 未过门时（无可用日程，或已有路线事实自相矛盾/数值非法）仍保留
        # 结构化诊断行程供查看，但草稿必须停在**可恢复的非接受状态**
        # （READY：条件仍齐、可再次生成或继续编辑），accept/finalize 因此
        # 继续拒绝——不得伪装成待接受候选。门判据与接受门同源
        # （``transport_gate_clear``），避免"可生成"与"可接受"两套口径漂移。
        target_status = (
            PlanningDraftStatus.CANDIDATE_READY
            if transport_gate_clear(itinerary)
            else PlanningDraftStatus.READY
        )
        advanced = self._planning_store.transition_status(
            draft.draft_id, actor_user_id,
            expected_status=PlanningDraftStatus.GENERATING,
            target_status=target_status,
        )
        if advanced is None:
            raise _err(
                ErrorCode.PLANNING_DRAFT_CONFLICT,
                "草稿状态已变化，请刷新后重试",
            )
        if not itinerary.days:
            return "尚未生成可用行程；请查看规划快照中的具体原因，继续讨论或调整后重试。"
        if findings:
            return "行程工作稿已形成；以下路线信息仍可继续核对或修订：" + "；".join(findings) + "。这不表示行程已实地核验。"
        open_items = tuple(
            item for item in (*itinerary.pending_items, *itinerary.tradeoffs)
            if item.requires_confirmation
        )
        if open_items:
            return "候选已生成，服务端路线质量检查通过；仍有需知悉的事项，请查看规划快照后再接受候选。"
        return "行程工作稿已生成，目前没有发现路线结构问题；仍可继续讨论或制作攻略，请勿把估算视作现场保证。"

    # ── 出发地解析（歧义/不可解析/不可用 → blocked 候选 + 待确认） ────────

    async def _resolve_origin(
        self, draft, cancel_check,
    ) -> tuple[LocationRef, tuple[ItineraryPendingItem, ...], str]:
        raw = draft.requirements.value_of("departure_location")
        if not isinstance(raw, str) or not raw.strip():
            raise _err(
                ErrorCode.VALIDATION_ERROR,
                "出发地缺失，请先补全后生成路线",
            )
        if self._geocoding is None:
            # 地点解析能力未装配：无坐标出发地 → blocked 候选 + 待确认项
            # （不伪造路线，不静默丢弃）。
            return _text_only_origin(raw), (
                ItineraryPendingItem(
                    kind="provider_unavailable", reason=_ORIGIN_UNAVAILABLE,
                ),
            ), ""
        cancel_check()
        # 出发地可能在任意省份；目的地收藏不能限制起点的地理查询。
        admin_hint = None
        try:
            resolution = await self._geocoding.resolve_location(
                raw, admin_hint=admin_hint,
            )
        except HarnessRuntimeError as exc:
            # Provider 适配层的统一能力失败：blocked 候选如实降级（不
            # 让整次生成伪装成成功，也不暴露上游异常正文）。服务端日志
            # 记录输入、错误码与能力名（不含 key/URL/响应正文），便于排障。
            _LOG.warning(
                "出发地解析能力失败：raw=%r admin_hint=%r code=%s details=%s",
                raw, admin_hint,
                getattr(getattr(exc, "error", None), "code", "?"),
                getattr(getattr(exc, "error", None), "details", None),
            )
            return _text_only_origin(raw), (
                ItineraryPendingItem(
                    kind="provider_unavailable", reason=_ORIGIN_UNAVAILABLE,
                ),
            ), ""
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            raise _err(
                ErrorCode.PLANNING_CAPABILITY_UNAVAILABLE,
                "地点解析能力暂不可用",
            ) from exc
        state = resolution.capability.state
        if resolution.location is not None and state in (
            CapabilityState.AVAILABLE, CapabilityState.DEGRADED,
        ):
            location = resolution.location
            note = (
                f"出发地「{raw}」按地图服务返回的「{location.name}」行政区代表点估算，"
                "不是精确出发地址；可补充地址后重新生成"
                if location.precision is LocationPrecision.REGION else ""
            )
            return location, (), note
        if state is CapabilityState.PENDING_CONFIRMATION and (
            resolution.candidates
        ):
            note = await self._disambiguate_origin(draft, raw, resolution, cancel_check)
            if note is not None:
                return note.location, (), note.reason
            # 三层都没定下来：如实呈现歧义（不再提示「去对话里说明」——
            # 界面里没有补填出发地的入口，那句话是死路）。
            return _text_only_origin(raw), (
                ItineraryPendingItem(
                    kind="ambiguous_location",
                    reason=_ORIGIN_AMBIGUOUS.format(
                        name=raw, count=len(resolution.candidates),
                    ),
                ),
            ), ""
        if state is CapabilityState.FAILED:
            return _text_only_origin(raw), (
                ItineraryPendingItem(
                    kind="unresolvable_location",
                    reason=_ORIGIN_UNRESOLVABLE.format(name=raw),
                ),
            ), ""
        return _text_only_origin(raw), (
            ItineraryPendingItem(
                kind="provider_unavailable", reason=_ORIGIN_UNAVAILABLE,
            ),
        ), ""

    # ── 出发地歧义消解（B07-C21：确定性打分 → 模型仲裁 → 如实呈现） ──────

    async def _disambiguate_origin(
        self, draft, raw: str, resolution, cancel_check,
    ):
        """出发地歧义消解：确定性打分优先，模型仲裁兜底。

        返回 ``AmbiguityDecision``（已解析）或 ``None``（仍不定——
        调用方如实呈现歧义，绝不任选）。
        """
        candidates = tuple(resolution.candidates or ())
        decision = disambiguate_candidates(
            candidates, province_hint="出发地省份未指定",
        )
        if decision.resolved:
            return _OriginChoice(decision.location, _origin_note(raw, decision))
        if self._origin_arbiter is None:
            return None
        cancel_check()
        try:
            index = await self._origin_arbiter.choose_candidate(
                candidates,
                context={
                    "raw_text": raw,
                    "province_hint": "",
                },
            )
        except asyncio.CancelledError:
            raise
        except Exception:
            index = None
        if not isinstance(index, int) or isinstance(index, bool) \
                or not 0 <= index < len(candidates):
            return None
        chosen = candidates[index]
        return _OriginChoice(
            chosen,
            f"出发地「{raw}」存在 {len(candidates)} 个同名候选，"
            f"已由模型按行程上下文判定为「{chosen.name}」，"
            "如非本意请修改出发地后重新生成",
        )

    # ── Plan/Revision 持久化（复用既有契约） ─────────────────────────────

    def _ensure_plan(self, *, thread_id: str, actor_user_id: str):
        """每 Thread 复用既有 Plan；尚无则显式创建（canonical ID）。"""
        plans = self._plan_store.list_plans_by_thread(thread_id, actor_user_id)
        if plans:
            return plans[0]
        return self._plan_store.create_plan(
            new_plan_id(), thread_id, actor_user_id,
        )

    def _discard_stale_candidate(
        self, plan, actor_user_id: str, *,
        entry_snapshot: str | None,
    ) -> None:
        """显式废弃旧 active candidate（revision 行保留，历史可追溯）。

        B07-C13 废弃守卫（防御纵深）：仅当"Run 入口快照为
        ``CANDIDATE_READY`` 而活跃候选 revision 已 ``APPROVED``"时
        fail-closed 拒绝——accept 只能从 ``CANDIDATE_READY`` 发起，快照
        为该态说明 start 校验时接受尚未发生，执行中候选却已 APPROVED
        在 C13 不变量下不可能（生成期草稿被 GENERATING 锁死，accept
        无法插入），出现即不变量破坏（宁可本次生成失败，也不静默摧毁
        已接受候选）。入口快照为其他态（APPROVED/FAILED/…）时接受必然
        先于本次 Run，用户从该态显式重新生成/重试而替换已接受候选是其
        动作的直接后果（APPROVED→DISCARDED 合法转移），放行——否则
        已接受候选将令一切后续生成永久失败（草稿 wedge 于 FAILED，
        废弃不可达，死锁）。
        """
        if plan.candidate_revision_id is None:
            return
        revision = self._plan_store.get_revision(
            plan.candidate_revision_id, actor_user_id,
        )
        if revision.status is RevisionStatus.APPROVED and (
            entry_snapshot == PlanningDraftStatus.CANDIDATE_READY.value
        ):
            raise _err(
                ErrorCode.PLANNING_DRAFT_CONFLICT,
                "草稿状态已变化，请刷新后重试",
                plan_id=plan.plan_id,
            )
        self._plan_store.transition_status(
            plan.plan_id, plan.candidate_revision_id,
            RevisionStatus.DISCARDED, actor_user_id,
        )

    def _settle(
        self, draft_id: str, actor_user_id: str, *, target,
    ) -> None:
        """GENERATING → FAILED/CANCELLED 如实落态（CAS 并发改写时接受现状）。

        落态自身失败不覆盖原始异常（原始失败优先传播；草稿停留在
        GENERATING 属"未完成"的诚实呈现，不伪造成功）。
        """
        try:
            self._planning_store.transition_status(
                draft_id, actor_user_id,
                expected_status=PlanningDraftStatus.GENERATING,
                target_status=target,
            )
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 — 保留原始异常（见 docstring）
            pass
