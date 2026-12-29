# -*- coding: utf-8 -*-
"""交互答案的规划落库。

``ask_user`` 用 ``field`` 声明本问题对应的规划字段时，受控枚举/整数、
``interests`` 与 ``heritage_interests`` 的回答由**服务端**无歧义写入草稿
并按既有 profile 策略沉淀长期记忆；开放文本字段与 ``plan_date`` 不由
服务端猜测，答案留在上下文由模型按命题调用 ``update_draft`` / ``defer``
写入（``special_requests`` 在验证为明确用户需求后同样沉淀长期记忆）。

边界与原则：

- **只做无歧义转换**：仅受控枚举/整数、``interests`` 与
  ``heritage_interests`` 在答案可无歧义映射时自动写入（``resolve_field_answer``
  返回 False 时一律不写）。开放文本字段（出发地/预算/特殊限制）与
  ``plan_date`` 不由服务端猜测自由文本语义：答案留在上下文与证据域，
  由模型结合对话用 ``update_draft`` 按命题写入，或按用户意图用 ``defer``
  暂置。答复照常回给模型，不阻断 resume。
- **同一验证流水**：自动写入复用 ``propositions.validate_field_updates``
  的命题验证面（quote 证据域、受控值域、时间重算）后再经
  ``TravelPlanningCoordinator.apply_updates`` 落库，与 ``update_draft``
  工具同一套契约，不自建第二套写入口径。答案以字段绑定证据参与验证，
  区分点选与自由输入来源。
- **失败降级**：解析失败 / 验证拒绝 / 写入抛错（值非法 / 版本冲突 /
  存储未就绪）只记录，**不阻断 resume**。resume 是主操作、草稿写入是
  增强；未写入时模型仍走既有 ``update_draft`` 路径。
- **owner 边界**：经 ``get_by_thread(thread_id, actor)`` 强制，与 PATCH
  端点同一存储语义（跨用户不可见）。
- **写入路径同源**：复用 ``TravelPlanningCoordinator.apply_updates`` 与
  ``repo.update(expected_version=...)``，与 PATCH 端点、``update_draft``
  工具同一段领域校验与乐观并发，不复制第二套规则。

本模块位于应用服务层（唯一同时够得着草稿存储、actor 与 Run 快照的一层；
runtime 包对草稿存储零引用）。通用 resume 端点只调用注入的处理器，不认识
规划域。
"""

from __future__ import annotations

import logging
from collections.abc import Mapping
from datetime import date
from typing import Any, Awaitable, Callable

from Agent.core.contracts import ErrorCode, HarnessRuntimeError
from Agent.core.contracts.clock import beijing_today
from Agent.core.contracts.events import utc_now
from Agent.domain.planning_draft import propositions
from Agent.domain.planning_draft.planning import (
    FIELD_LABELS, TravelPlanningCoordinator, resolve_field_answer,
)
from Agent.domain.planning_draft.heritage_selection import selection_entries
from Agent.personalization.profile_memory import (
    PROFILE_MEMORY_FIELDS, put_profile_fact,
)

__all__ = ["build_interaction_answer_sink", "build_interaction_answer_validator"]

_LOGGER = logging.getLogger(__name__)

def _answer_source(options: Any, answer: str) -> str:
    """答案来源标注：点选卡片 vs 自由输入（受控值域见命题更新来源）。

    仅用于审计语义，不参与值校验——值本身仍由领域校验把关。``options``
    必须是**本题**的选项：批量题的选项在 ``spec.options``（顶层 options
    为空，用顶层会把点选答案误标成自由输入）；旧单题现场的题目选项即
    顶层 ``interaction.options``。
    """
    return "choice_card" if answer in tuple(options or ()) else "user_input"


def _plan_answer(field: str, answer: str,
                 options: Any) -> tuple[str, Any, str, str] | None:
    """单条答案 → 写入计划（单题/批量共用）。

    返回 ``(field, value, source, answer_text)``；``None`` 表示不自动写
    （开放文本字段、plan_date、未知字段或答案无法无歧义映射），答案进入
    上下文由模型用 ``update_draft`` / ``defer`` 处理。
    """
    text = answer.strip()
    source = _answer_source(options, text)
    applied, value = resolve_field_answer(field, answer, options=options)
    if not applied:
        return None
    return (field, value, source, text)


def _persist_answer_plans(planning_repo: Any, draft: Any,
                          plans: list[tuple[str, Any, str, str]], *,
                          actor: str, run_id: str,
                          working_plan_reconciler: Any = None,
                          manual_entries: Any = None,
                          favorite_entries: Any = None,
                          ) -> tuple[list[tuple[str, Any, str]], dict[str, Any] | None]:
    """写入计划 → 命题验证流水 → 一次原子落库（单题/批量共用）。

    答案以字段绑定证据参与 ``validate_field_updates``：quote 即答案原文，
    绑定到本题字段；来源按点选/自由输入标注（受控来源词表校验）。
    未通过命题验证的项不写入，答案仍在上下文中由模型处理。
    """
    evidence_texts: list[str] = []
    evidence_fields: list[str] = []
    fields_props: dict[str, dict[str, Any]] = {}
    update_sources: dict[str, str] = {}
    for field, value, source, answer_text in plans:
        evidence_texts.append(answer_text)
        evidence_fields.append(field)
        prop: dict[str, Any] = {"value": value, "quote": answer_text}
        if field == "travel_days":
            # 天数答案是经 resolve_field_answer 无歧义解析的整数值：
            # 命题按单值天数（day_count）形态过同一验证流水（裸数字
            # 答案由字段绑定证据放行）。
            prop["kind"] = "day_count"
        fields_props[field] = prop
        update_sources[field] = source
    proposal = propositions.validate_field_updates(
        evidence_texts=evidence_texts, evidence_fields=evidence_fields,
        fields=fields_props,
        current=draft.requirements, today=_interaction_today(),
        update_sources=update_sources or None,
    )
    updates = list(proposal.updates)
    if not updates and manual_entries is None and favorite_entries is None:
        return [], None
    updated = TravelPlanningCoordinator.apply_updates(
        draft, updates,
        # ``None`` = 本次未涉及偏好选择，必须保持既有快照；空集合才是
        # “明确清空”（与批量项目选择的语义一致）。
        manual_entries=manual_entries, favorite_entries=favorite_entries,
    )
    stored = planning_repo.update(updated, expected_version=draft.version)
    outcome = _reconcile_after_answer(
        working_plan_reconciler, previous=draft, updated=stored,
        actor=actor, run_id=run_id)
    # 同批可能有多个题目绑定同字段。只有验证实际选中的答案可以写偏好。
    written = [
        (field, value, answer_text)
        for index, (field, value, _source, answer_text) in enumerate(plans)
        if proposal.provenance.get(field) == index
    ]
    return written, outcome


def _interaction_today() -> date:
    """命题流水基准日（服务端时钟单一来源；无 I/O）。"""
    return beijing_today()


def build_interaction_answer_validator(
    planning_repo: Any,
) -> Callable[..., Awaitable[None]]:
    """resume **之前**的项目卡答案语义校验。

    与 sink 的降级契约分工明确：sink 的"写不进去"不阻断 resume（主操作
    优先）；而"答案本身非法/互斥冲突"必须在消费答案之前显式拒绝，否则
    会静默当成成功（项目没落库、对话却继续）。本校验器只对
    ``field=selected_heritage_ids`` 的答案做判定，抛
    ``HarnessRuntimeError(VALIDATION_ERROR)`` → 端点 422，Run 保持挂起
    可重试；校验器自身故障（存储不可用等）不阻断 resume。
    """

    async def _validate(harness: Any, run_id: str, answer: str | None, actor: str,
                        *, answers: Any = None) -> None:
        if planning_repo is None:
            return
        try:
            snapshot = await harness.get_run(run_id)
            interaction = getattr(snapshot, "interaction", None)
            if interaction is None:
                return
            draft = planning_repo.get_by_thread(interaction.thread_id, actor)
            if draft is None:
                return
            pairs: list[tuple[tuple[str, ...], str]] = []
            if answers is not None:
                from Agent.runtime.execution.interaction_batch import question_specs

                specs = {spec.id: spec for spec in question_specs(interaction)}
                for item in answers:
                    question_id = str(item.get("id") or "")
                    text = str(item.get("answer") or "")
                    spec = specs.get(question_id)
                    if spec is not None and spec.field == "selected_heritage_ids" and text:
                        pairs.append((tuple(spec.options), text))
            else:
                field = str(getattr(interaction, "field", "") or "")
                if field == "selected_heritage_ids" and answer:
                    pairs.append((tuple(getattr(interaction, "options", ()) or ()),
                                  str(answer)))
            for options, text in pairs:
                if selection_entries(draft, interaction, text,
                                     options=options) is None:
                    raise HarnessRuntimeError.from_error(
                        code=ErrorCode.VALIDATION_ERROR,
                        message=("收藏项目选择无法识别：可能包含未知项目、重复项，"
                                 "或同时选择了具体项目和「按我的收藏推荐」。"
                                 "请重新选择后再提交。"),
                        details={"kind": "heritage_selection_invalid"},
                    )
        except HarnessRuntimeError:
            raise
        except Exception:  # noqa: BLE001 — 校验器自身故障不阻断 resume
            _LOGGER.warning(
                "交互答案校验跳过（校验器故障，不阻断 resume）：run=%s", run_id)

    return _validate


def build_interaction_answer_sink(
    planning_repo: Any,
    user_memory: Any = None,
    *,
    working_plan_reconciler: Callable[..., Any] | None = None,
) -> Callable[..., Awaitable[dict[str, Any] | None]]:
    """构造 resume 前的答案落库处理器（由组合根装配进 ``CanonicalDeps``）。

    返回的可调用签名：``async (harness, run_id, answer, actor, *,
    answers=None) -> dict | None``；``answer`` 为单题答案，``answers`` 为
    批量答案列表。返回工作稿核对结论（未涉及或降级时为 ``None``）。
    需要 harness 是因为「本 Run 当前挂起的 interaction（含 ``field`` 与
    ``thread_id``）」只能从 Run 快照反查；处理器自行取用，通用端点在调用
    点不知情。
    """

    async def _sink(harness: Any, run_id: str, answer: str | None, actor: str,
                    *, answers: Any = None) -> dict[str, Any] | None:
        answered_at = utc_now().isoformat()
        if planning_repo is None:
            return None
        try:
            snapshot = await harness.get_run(run_id)
        except Exception:  # noqa: BLE001 — Run 不存在/越权交由 resume 端点按既有语义报错
            return None
        interaction = getattr(snapshot, "interaction", None)
        if interaction is None:
            return None
        if answers is not None:
            # 批量：逐题按 field 回写，**一次 update_draft 原子多字段提交**
            # （任一项解析/写入失败 → 整批不落，与 resume 的整批拒绝一致）。
            applied, outcome = _apply_batch_answers(
                planning_repo, interaction, answers, actor, run_id=run_id,
                working_plan_reconciler=working_plan_reconciler)
            await _emit_memory_facts(user_memory, actor, interaction, applied, answered_at)
            return outcome
        if answer is None:
            return None
        field = str(getattr(interaction, "field", "") or "")
        if not field:
            return None
        plan = _plan_answer(field, str(answer),
                            getattr(interaction, "options", ()))
        if plan is None and field != "selected_heritage_ids":
            return None
        outcome = None
        try:
            draft = planning_repo.get_by_thread(interaction.thread_id, actor)
            if draft is None:
                return None
            if field == "selected_heritage_ids":
                entries = selection_entries(draft, interaction, str(answer))
                if entries is None:
                    return None
                updated = TravelPlanningCoordinator.apply_updates(
                    draft, [], manual_entries=entries[0], favorite_entries=entries[1],
                )
                stored = planning_repo.update(updated, expected_version=draft.version)
                return _reconcile_after_answer(
                    working_plan_reconciler, previous=draft, updated=stored,
                    actor=actor, run_id=run_id)
            written, outcome = _persist_answer_plans(
                planning_repo, draft, [plan], actor=actor,
                run_id=run_id, working_plan_reconciler=working_plan_reconciler)
        except Exception as exc:  # noqa: BLE001 — 降级：草稿未写入不阻断 resume
            _LOGGER.warning(
                "交互答案落库失败（已降级，不阻断 resume）：run=%s field=%s err=%s",
                run_id, field, type(exc).__name__,
            )
            return None
        await _emit_memory_facts(user_memory, actor, interaction, written, answered_at)
        return outcome

    return _sink


async def _emit_memory_facts(
    user_memory: Any,
    actor: str,
    interaction: Any,
    applied: list[tuple[str, Any, str]],
    answered_at: str,
) -> None:
    """草稿回写成功后，把结构化偏好答案沉淀为长期记忆（失败降级不阻断）。

    只写已通过 ``resolve_field_answer`` 且属 ``PROFILE_MEMORY_FIELDS`` 的
    答案（与草稿落库同源）；任务参数字段不进入长期记忆。事实构造、
    同字段覆盖更新与降级日志复用 ``personalization.profile_memory``。
    """
    if user_memory is None or not applied or not actor:
        return
    thread_id = str(getattr(interaction, "thread_id", "") or "")
    interaction_id = str(getattr(interaction, "interaction_id", "") or "")
    for field, _value, display in applied:
        if field not in PROFILE_MEMORY_FIELDS:
            continue
        await put_profile_fact(
            user_memory,
            user_id=actor,
            field=field,
            label=FIELD_LABELS.get(field, field),
            display=str(display),
            thread_id=thread_id,
            source_interaction_id=interaction_id or None,
            answered_at=answered_at,
        )


def _reconcile_after_answer(working_plan_reconciler: Any, *, previous: Any,
                            updated: Any, actor: str, run_id: str) -> dict[str, Any] | None:
    """交互答案更新需求后的工作稿影响核对（失败降级：答案已落库不阻断）。

    软条件/来源变化由 reconciler 自动同步现有工作稿的最新需求版本；
    结构性变化保持待核对。返回结论由端点带入 resume 执行上下文，供内核
    写入 working_receipts / 收尾前核对，不依赖模型是否自行记得重读。
    """
    if working_plan_reconciler is None or updated is None:
        return None
    try:
        outcome = working_plan_reconciler(
            thread_id=updated.thread_id, actor_user_id=actor,
            draft=updated, previous_draft=previous)
        outcome = dict(outcome) if isinstance(outcome, Mapping) else None
        if (isinstance(outcome, dict)
                and outcome.get("status") not in {None, "no_change", "not_applicable", "reconciled"}):
            _LOGGER.warning(
                "交互答案更新后工作稿需核对：run=%s status=%s fields=%s",
                run_id, outcome.get("status"),
                ",".join(outcome.get("review_fields") or ()),
            )
        return outcome
    except Exception as exc:  # noqa: BLE001 — 核对失败不阻断 resume
        _LOGGER.warning(
            "交互答案更新后工作稿核对失败（已降级）：run=%s err=%s",
            run_id, type(exc).__name__,
        )
        return {
            "status": "needs_itinerary_review",
            "review_fields": [], "changed_fields": [],
            "reason": type(exc).__name__,
            "message": "答案已保存，但当前行程尚未完成最新条件核对。",
            "next_step": "先读取当前工作稿核对/保存行程，再生成攻略。",
        }


def _apply_batch_answers(planning_repo: Any, interaction: Any, answers: Any,
                         actor: str, *, run_id: str,
                         working_plan_reconciler: Any = None,
                         ) -> tuple[list[tuple[str, Any, str]], dict[str, Any] | None]:
    """批量答案 → 一次原子多字段草稿提交。

    只有带 ``field`` 且属于受控自动写入范围的题目参与回写，逐题走与
    单题路径共用的写入计划（``_plan_answer``：受控解析）。**解析粒度**：
    单题答案解析失败（开放文本/无法映射为受控值）→ 跳过该题、其余照常
    （与单题路径"未识别则不写"一致）；**写入粒度**：一次命题流水验证 +
    ``apply_updates`` + 一次 ``update(expected_version)``——写入失败整批
    不落（原子）。降级语义与单题路径同（不阻断 resume）。
    返回 ``(已写答案, 工作稿核对结论)``。
    """
    from Agent.runtime.execution.interaction_batch import question_specs

    try:
        specs = question_specs(interaction)
    except Exception:  # noqa: BLE001 — 题目形态非法交回 harness 校验报错
        return [], None
    plans: list[tuple[str, Any, str, str]] = []
    manual: Any = None
    favorite: Any = None
    # 以题目顺序为准，与 Harness 生成证据的顺序一致。最新回答即使需要
    # 模型消歧，也不能回退到较早的受控答案并将它写入长期记忆。
    by_id = {item["id"]: str(item.get("answer") or "").strip() for item in answers}
    latest = {spec.field: spec.id for spec in specs if spec.id in by_id}
    for spec in specs:
        if not spec.field or latest.get(spec.field) != spec.id:
            continue
        question_id = spec.id
        text = by_id[question_id]
        if spec.field == "selected_heritage_ids":
            draft = planning_repo.get_by_thread(interaction.thread_id, actor)
            if draft is None:
                # 草稿缺失不是"本题无选择"：静默 continue 会把用户答案
                # 无声丢掉，必须留下可诊断的记录（降级语义不变）。
                _LOGGER.warning(
                    "批量项目答案落库跳过：草稿不存在 thread=%s run=%s "
                    "question=%s field=%s",
                    getattr(interaction, "thread_id", "") or "",
                    run_id, question_id, spec.field)
                continue
            # 按**本题**的 options 校验（批量题各自携带 options；顶层
            # options 为空，用顶层会把合法选择全判非法）。
            pairs = selection_entries(draft, interaction, text,
                                      options=tuple(spec.options))
            if pairs is None:
                continue
            manual, favorite = pairs
            continue
        plan = _plan_answer(spec.field, text, tuple(spec.options))
        if plan is None:
            # 开放文本字段或答案无法映射为受控值：跳过该题（其余题目
            # 照常回写），答案留在上下文由模型处理。
            continue
        plans.append(plan)
    if not plans and manual is None:
        return [], None
    try:
        draft = planning_repo.get_by_thread(interaction.thread_id, actor)
        if draft is None:
            # 草稿缺失时答案无法落库：记录明确告警（含待写字段），不留
            # "响应成功但草稿没变"的无痕丢失。降级语义不变，不阻断 resume。
            _LOGGER.warning(
                "批量答案未落库：草稿不存在（thread=%s run=%s 待写字段=%s）",
                getattr(interaction, "thread_id", "") or "", run_id,
                [plan[0] for plan in plans])
            return [], None
        written, outcome = _persist_answer_plans(
            planning_repo, draft, plans, actor=actor,
            run_id=run_id, working_plan_reconciler=working_plan_reconciler,
            manual_entries=manual, favorite_entries=favorite)
    except Exception as exc:  # noqa: BLE001 — 降级：草稿未写入不阻断 resume
        _LOGGER.warning(
            "批量答案落库失败（已降级，不阻断 resume）：run=%s fields=%d err=%s",
            run_id, len(plans), type(exc).__name__,
        )
        return [], None
    return written, outcome
