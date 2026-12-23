# -*- coding: utf-8 -*-
"""交互答案的规划落库。

``ask_user`` 用 ``field`` 声明本问题对应的规划字段时，用户的回答由
**服务端**写入草稿——草稿写入不依赖模型自行调用 ``update_draft``，避免
模型时写时不写导致的重问闭环。

边界与原则：

- **只做无歧义转换**：``field`` 缺省、字段未知、答案映射不到受控值时
  一律不写（``resolve_field_answer`` 返回 False）。答复照常回给模型，
  不阻断 resume——本模块不猜测、不伪造。
- **失败降级**：写入抛错（值非法 / 版本冲突 / 存储未就绪）只记录，
  **不阻断 resume**。resume 是主操作、草稿写入是增强；未写入时模型
  仍走既有 ``update_draft`` 路径。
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

import hashlib
import logging
from collections.abc import Mapping
from typing import Any, Awaitable, Callable

from Agent.core.contracts import ErrorCode, HarnessRuntimeError
from Agent.domain.planning_draft.planning import (
    FIELD_LABELS, TravelPlanningCoordinator, resolve_field_answer,
)
from Agent.domain.planning_draft.heritage_selection import selection_entries
from Agent.personalization import UserMemoryFact

__all__ = ["build_interaction_answer_sink", "build_interaction_answer_validator"]

_LOGGER = logging.getLogger(__name__)

#: 有资格沉淀为长期记忆的字段：仅语义上跨行程稳定的用户特质
#: （节奏偏好、主题偏好、特殊限制如饮食/行动约束，其答案本质是
#: "这个人是怎样的"，而非"这次怎么走"）。出行方式、预算档位、
#: 同行人群、出发地等看似偏好、实则逐行程可变的字段刻意排除：
#: 误沉淀的代价是污染每个后续行程的上下文，漏沉淀的代价只是下次
#: 在 Ask 里重新确认一次——不对称，取保守一侧。任务参数类字段
#: （行程天数/出发日期/本次人数/本次总预算）同理只入草稿。
_PROFILE_FIELDS = frozenset({
    "pace", "interests", "special_requests",
})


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


def _answer_source(options: Any, answer: str) -> str:
    """答案来源标注：点选卡片 vs 自由输入（受控值域见 ``_FIELD_SOURCES``）。

    仅用于审计语义，不参与值校验——值本身仍由领域校验把关。``options``
    必须是**本题**的选项：批量题的选项在 ``spec.options``（顶层 options
    为空，用顶层会把点选答案误标成自由输入）；旧单题现场的题目选项即
    顶层 ``interaction.options``。
    """
    return "choice_card" if answer in tuple(options or ()) else "user_input"


def build_interaction_answer_sink(
    planning_repo: Any,
    user_memory: Any = None,
    *,
    working_plan_reconciler: Callable[..., Any] | None = None,
) -> Callable[[Any, str, str, str], Awaitable[None]]:
    """构造 resume 前的答案落库处理器（由组合根装配进 ``CanonicalDeps``）。

    返回的可调用签名：``async (harness, run_id, answer, actor) -> None``。
    需要 harness 是因为「本 Run 当前挂起的 interaction（含 ``field`` 与
    ``thread_id``）」只能从 Run 快照反查；处理器自行取用，通用端点在调用
    点不知情。
    """

    async def _sink(harness: Any, run_id: str, answer: str | None, actor: str,
                    *, answers: Any = None) -> dict[str, Any] | None:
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
            await _emit_memory_facts(user_memory, actor, interaction, applied)
            return outcome
        if answer is None:
            return None
        field = str(getattr(interaction, "field", "") or "")
        if not field:
            return None
        applied, value = resolve_field_answer(field, answer)
        if not applied and field != "selected_heritage_ids":
            return None
        outcome = None
        try:
            draft = planning_repo.get_by_thread(interaction.thread_id, actor)
            if draft is None:
                return None
            if field == "selected_heritage_ids":
                entries = selection_entries(draft, interaction, answer)
                if entries is None:
                    return None
                updated = TravelPlanningCoordinator.apply_updates(
                    draft, [], manual_entries=entries[0], favorite_entries=entries[1],
                )
                stored = planning_repo.update(updated, expected_version=draft.version)
                return _reconcile_after_answer(
                    working_plan_reconciler, previous=draft, updated=stored,
                    actor=actor, run_id=run_id)
            updated = TravelPlanningCoordinator.apply_updates(
                draft,
                [{
                    "field": field,
                    "value": value,
                    "source": _answer_source(
                        getattr(interaction, "options", ()), answer),
                }],
            )
            stored = planning_repo.update(updated, expected_version=draft.version)
            outcome = _reconcile_after_answer(
                working_plan_reconciler, previous=draft, updated=stored,
                actor=actor, run_id=run_id)
        except Exception as exc:  # noqa: BLE001 — 降级：草稿未写入不阻断 resume
            _LOGGER.warning(
                "交互答案落库失败（已降级，不阻断 resume）：run=%s field=%s err=%s",
                run_id, field, type(exc).__name__,
            )
            return None
        await _emit_memory_facts(user_memory, actor, interaction,
                                 [(field, value, str(answer).strip())])
        return outcome

    return _sink


async def _emit_memory_facts(
    user_memory: Any,
    actor: str,
    interaction: Any,
    applied: list[tuple[str, Any, str]],
) -> None:
    """草稿回写成功后，把结构化偏好答案沉淀为长期记忆（失败降级不阻断）。

    只写已通过 ``resolve_field_answer`` 且属 ``_PROFILE_FIELDS`` 的答案
    （与草稿落库同源）；任务参数字段不进入长期记忆。
    ``fact_id`` 由用户+字段确定性派生（不含值）：同字段复答为覆盖更新，
    保证每字段至多一条现行事实，不累积自相矛盾的旧值；
    正文存用户原话（受控值可能是英文枚举，模型上下文里应读中文原话）；
    provenance 指向产生该答案的 interaction 与 thread。
    """
    if user_memory is None or not applied or not actor:
        return
    thread_id = str(getattr(interaction, "thread_id", "") or "")
    interaction_id = str(getattr(interaction, "interaction_id", "") or "")
    for field, value, display in applied:
        if field not in _PROFILE_FIELDS:
            continue
        label = FIELD_LABELS.get(field, field)
        fact_id = "field-" + hashlib.sha256(
            f"{actor}|{field}".encode("utf-8")
        ).hexdigest()[:32]
        try:
            fact = UserMemoryFact(
                fact_id=fact_id,
                user_id=actor,
                content=f"{label}：{display}",
                confidence=1.0,
                # 证据是产生答案的 interaction(本层无 transcript 消息 id),
                # 显式记入 source_interaction_id,不冒充消息引用;
                # 删除回收按 source_thread_id 判定。
                source_interaction_id=interaction_id or None,
                source_thread_id=thread_id or None,
            )
            await user_memory.put_fact(fact)
        except Exception as exc:  # noqa: BLE001 — 记忆是增强项，不阻断 resume
            _LOGGER.warning(
                "长期记忆写入失败（已降级）：user=%s field=%s fact=%s thread=%s err=%s",
                actor, field, fact_id, thread_id, type(exc).__name__,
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

    只有带 ``field`` 的题目参与回写。**解析粒度**：单题答案解析失败（无法
    映射为受控值）→ 跳过该题、其余照常（与单题路径"未识别则不写"一致）；
    **写入粒度**：一次 ``apply_updates`` + 一次 ``update(expected_version)``
    ——写入失败整批不落（原子）。降级语义与单题路径同（不阻断 resume）。
    返回 ``(已写答案, 工作稿核对结论)``。
    """
    from Agent.runtime.execution.interaction_batch import question_specs

    try:
        specs = {spec.id: spec for spec in question_specs(interaction)}
    except Exception:  # noqa: BLE001 — 题目形态非法交回 harness 校验报错
        return [], None
    entries: list[dict[str, Any]] = []
    manual: Any = None
    favorite: Any = None
    for item in answers:
        question_id = str(item.get("id") or "")
        text = str(item.get("answer") or "").strip()
        spec = specs.get(question_id)
        if spec is None or not spec.field:
            continue
        applied, value = resolve_field_answer(spec.field, text)
        if not applied and spec.field != "selected_heritage_ids":
            # 无法映射为受控值的自由文本：跳过该题（其余题目照常回写），
            # 与单题路径"未识别则不写"一致。
            continue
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
        entries.append({"field": spec.field, "value": value, "display": text,
                        "source": _answer_source(tuple(spec.options), text)})
    if not entries and manual is None:
        return [], None
    try:
        draft = planning_repo.get_by_thread(interaction.thread_id, actor)
        if draft is None:
            # 草稿缺失时答案无法落库：记录明确告警（含待写字段），不留
            # "响应成功但草稿没变"的无痕丢失。降级语义不变，不阻断 resume。
            _LOGGER.warning(
                "批量答案未落库：草稿不存在（thread=%s run=%s 待写字段=%s）",
                getattr(interaction, "thread_id", "") or "", run_id,
                [entry["field"] for entry in entries])
            return [], None
        # display 只供记忆发射读用户原话,不进领域层契约({field,value,source})。
        apply_entries = [
            {"field": e["field"], "value": e["value"], "source": e["source"]}
            for e in entries
        ]
        updated = TravelPlanningCoordinator.apply_updates(
            draft, apply_entries,
            # ``None`` = 本次未涉及偏好选择，必须保持既有快照；空集合才是
            # “明确清空”。此前 ``manual or {}`` 会把未传选择误判成全量清空，
            # 批量回答普通条件后收藏快照即丢失。
            manual_entries=manual, favorite_entries=favorite,
        )
        stored = planning_repo.update(updated, expected_version=draft.version)
        outcome = _reconcile_after_answer(
            working_plan_reconciler, previous=draft, updated=stored,
            actor=actor, run_id=run_id)
    except Exception as exc:  # noqa: BLE001 — 降级：草稿未写入不阻断 resume
        _LOGGER.warning(
            "批量答案落库失败（已降级，不阻断 resume）：run=%s fields=%d err=%s",
            run_id, len(entries), type(exc).__name__,
        )
        return [], None
    return ([(entry["field"], entry["value"], entry["display"]) for entry in entries],
            outcome)
