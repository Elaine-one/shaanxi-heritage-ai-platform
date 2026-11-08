# -*- coding: utf-8 -*-
"""交互答案的规划落库（B07-C28）。

``ask_user`` 用 ``field`` 声明本问题对应的规划字段时，用户的回答由
**服务端**写入草稿——草稿写入不再依赖模型自行调用 ``update_draft``，
B07-C26 §9 登记的「草稿写入遵从度不稳定」由此消除（实测同一提示词下
模型时写时不写，重问闭环即源于此）。

边界与原则：

- **只做无歧义转换**：``field`` 缺省、字段未知、答案映射不到受控值时
  一律不写（``resolve_field_answer`` 返回 False）。答复照常回给模型，
  不阻断 resume——本模块不猜测、不伪造。
- **失败降级**：写入抛错（值非法 / 版本冲突 / 存储未就绪）只记录，
  **不阻断 resume**。resume 是主操作、草稿写入是增强；未写入时模型
  仍走既有 ``update_draft`` 路径，行为不比此前更差。
- **owner 边界**：经 ``get_by_thread(thread_id, actor)`` 强制，与 PATCH
  端点同一存储语义（跨用户不可见）。
- **写入路径同源**：复用 ``TravelPlanningCoordinator.apply_updates`` 与
  ``repo.update(expected_version=...)``，与 PATCH 端点、``update_draft``
  工具同一段领域校验与乐观并发，不复制第二套规则。

本模块位于 api_v1 层（唯一同时够得着草稿存储、actor 与 Run 快照的一层；
runtime 包对草稿存储零引用，见 B07-C28 方案）。通用 resume 端点只调用
注入的处理器，不认识规划域。
"""

from __future__ import annotations

import logging
from typing import Any, Awaitable, Callable

from Agent.core.contracts import ErrorCode, HarnessRuntimeError
from Agent.domain.planning_draft.planning import TravelPlanningCoordinator, resolve_field_answer
from Agent.domain.planning_draft.heritage_selection import selection_entries

__all__ = ["build_interaction_answer_sink", "build_interaction_answer_validator"]

_LOGGER = logging.getLogger(__name__)


def build_interaction_answer_validator(
    planning_repo: Any,
) -> Callable[..., Awaitable[None]]:
    """resume **之前**的项目卡答案语义校验（2026-11-08）。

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
                from Agent.runtime.interaction_batch import question_specs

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


def _answer_source(interaction: Any, answer: str) -> str:
    """答案来源标注：点选卡片 vs 自由输入（受控值域见 ``_FIELD_SOURCES``）。

    仅用于审计语义，不参与值校验——值本身仍由领域校验把关。
    """
    options = getattr(interaction, "options", None) or ()
    return "choice_card" if answer in options else "user_input"


def build_interaction_answer_sink(
    planning_repo: Any,
) -> Callable[[Any, str, str, str], Awaitable[None]]:
    """构造 resume 前的答案落库处理器（由组合根装配进 ``CanonicalDeps``）。

    返回的可调用签名：``async (harness, run_id, answer, actor) -> None``。
    需要 harness 是因为「本 Run 当前挂起的 interaction（含 ``field`` 与
    ``thread_id``）」只能从 Run 快照反查；处理器自行取用，通用端点在调用
    点不知情。
    """

    async def _sink(harness: Any, run_id: str, answer: str | None, actor: str,
                    *, answers: Any = None) -> None:
        if planning_repo is None:
            return
        try:
            snapshot = await harness.get_run(run_id)
        except Exception:  # noqa: BLE001 — Run 不存在/越权交由 resume 端点按既有语义报错
            return
        interaction = getattr(snapshot, "interaction", None)
        if interaction is None:
            return
        if answers is not None:
            # T3 批量：逐题按 field 回写，**一次 update_draft 原子多字段提交**
            # （任一项解析/写入失败 → 整批不落，与 resume 的整批拒绝一致）。
            _apply_batch_answers(planning_repo, interaction, answers, actor,
                                 run_id=run_id)
            return
        if answer is None:
            return
        field = str(getattr(interaction, "field", "") or "")
        if not field:
            return
        applied, value = resolve_field_answer(field, answer)
        if not applied and field != "selected_heritage_ids":
            return
        try:
            draft = planning_repo.get_by_thread(interaction.thread_id, actor)
            if draft is None:
                return
            if field == "selected_heritage_ids":
                entries = selection_entries(draft, interaction, answer)
                if entries is None:
                    return
                updated = TravelPlanningCoordinator.apply_updates(
                    draft, [], manual_entries=entries[0], favorite_entries=entries[1],
                )
                planning_repo.update(updated, expected_version=draft.version)
                return
            updated = TravelPlanningCoordinator.apply_updates(
                draft,
                [{
                    "field": field,
                    "value": value,
                    "source": _answer_source(interaction, answer),
                }],
            )
            planning_repo.update(updated, expected_version=draft.version)
        except Exception as exc:  # noqa: BLE001 — 降级：草稿未写入不阻断 resume
            _LOGGER.warning(
                "交互答案落库失败（已降级，不阻断 resume）：run=%s field=%s err=%s",
                run_id, field, type(exc).__name__,
            )

    return _sink


def _apply_batch_answers(planning_repo: Any, interaction: Any, answers: Any,
                         actor: str, *, run_id: str) -> None:
    """批量答案 → 一次原子多字段草稿提交（T3）。

    只有带 ``field`` 的题目参与回写。**解析粒度**：单题答案解析失败（无法
    映射为受控值）→ 跳过该题、其余照常（与单题路径"未识别则不写"一致）；
    **写入粒度**：一次 ``apply_updates`` + 一次 ``update(expected_version)``
    ——写入失败整批不落（原子）。降级语义与单题路径同（不阻断 resume）。
    """
    from Agent.runtime.interaction_batch import question_specs

    try:
        specs = {spec.id: spec for spec in question_specs(interaction)}
    except Exception:  # noqa: BLE001 — 题目形态非法交回 harness 校验报错
        return
    entries: list[dict[str, Any]] = []
    manual: Any = None
    favorite: Any = None
    for item in answers:
        question_id = str(item.get("id") or "")
        text = str(item.get("answer") or "")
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
                continue
            # 按**本题**的 options 校验（批量题各自携带 options；顶层
            # options 为空，用顶层会把合法选择全判非法——2026-11-08 缺口）。
            pairs = selection_entries(draft, interaction, text,
                                      options=tuple(spec.options))
            if pairs is None:
                continue
            manual, favorite = pairs
            continue
        entries.append({"field": spec.field, "value": value,
                        "source": _answer_source(interaction, text)})
    if not entries and manual is None:
        return
    try:
        draft = planning_repo.get_by_thread(interaction.thread_id, actor)
        if draft is None:
            return
        updated = TravelPlanningCoordinator.apply_updates(
            draft, entries,
            manual_entries=manual or {}, favorite_entries=favorite or {},
        )
        planning_repo.update(updated, expected_version=draft.version)
    except Exception as exc:  # noqa: BLE001 — 降级：草稿未写入不阻断 resume
        _LOGGER.warning(
            "批量答案落库失败（已降级，不阻断 resume）：run=%s fields=%d err=%s",
            run_id, len(entries), type(exc).__name__,
        )
