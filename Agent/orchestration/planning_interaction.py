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

from Agent.domain.planning_draft.planning import TravelPlanningCoordinator, resolve_field_answer
from Agent.domain.planning_draft.heritage_selection import selection_entries

__all__ = ["build_interaction_answer_sink"]

_LOGGER = logging.getLogger(__name__)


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

    async def _sink(harness: Any, run_id: str, answer: str, actor: str) -> None:
        if planning_repo is None:
            return
        try:
            snapshot = await harness.get_run(run_id)
        except Exception:  # noqa: BLE001 — Run 不存在/越权交由 resume 端点按既有语义报错
            return
        interaction = getattr(snapshot, "interaction", None)
        if interaction is None:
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
