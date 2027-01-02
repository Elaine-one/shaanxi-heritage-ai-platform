# -*- coding: utf-8 -*-
"""Context Assembly 实现。

**契约唯一归属**：``ContextRequest / ContextOutput / AssemblyBudget /
ContextSource / ContextAssembler`` 定义在 ``Agent.core.contracts.context``
（唯一协议，核心依赖注入边界引用之）；本模块只保留实现
``PriorityContextAssembler``，从 core 导入类型，不重复定义契约。

Owner 边界与禁止字段见 ``Agent.core.contracts.context`` 模块文档。
"""

from __future__ import annotations

import json
from typing import Any

from Agent.domain.itinerary.activity_plan import ActivityPlan

from Agent.runtime.models.token_estimation import estimate_text_tokens
from Agent.core.contracts.context import (
    AssemblyBudget,
    ContextAssembler,
    ContextOutput,
    ContextRequest,
    ContextSource,
    TranscriptContextResolver,
)

__all__ = [
    "ContextSource",
    "ContextRequest",
    "ContextOutput",
    "AssemblyBudget",
    "ContextAssembler",
    "PriorityContextAssembler",
]


def _plan_material(revision: Any) -> str:
    """只投影活动和可由领域对象计算的区间，不把它们当作现场核验。"""
    plan = ActivityPlan.from_payload(revision.payload)
    if not any(day.items for day in plan.days):
        raise ValueError("没有可引用的活动")
    # 仅发送可读事实，不传数据库标识、消息引用或地图坐标。
    activity = {
        **dict.fromkeys(("kind", "title", "description", "time_note", "start_time",
                         "duration_minutes", "nights", "mode", "lodging_arrangement"), True),
        "schedule": {"service", "origin", "destination", "departure_time",
                     "arrival_time", "basis", "service_date"},
        **dict.fromkeys(("place", "origin", "destination"), {"name"}),
    }
    material = plan.model_dump(mode="json", exclude_none=True, include={
        "departure": {"name"}, "departure_date": True, "round_trip_required": True,
        "days": {"__all__": {"day_index": True, "plan_date": True, "theme": True,
                             "items": {"__all__": activity}}},
    })
    for day, projected in zip(plan.days, material["days"], strict=True):
        for item, row in zip(day.items, projected["items"], strict=True):
            if item.end_time is not None:
                row["end_time"] = item.end_time
    return json.dumps(material, ensure_ascii=False, separators=(",", ":"))


# 确定性优先级：数值越小越先进入（不可覆盖，便于审计）。
_PRIORITY: tuple[ContextSource, ...] = (
    ContextSource.SYSTEM_INSTRUCTION,
    ContextSource.USER_INPUT,
    ContextSource.SKILL_CATALOGUE,
    ContextSource.RECOVERY,
    ContextSource.USER_MEMORY,
    ContextSource.KNOWLEDGE,
    ContextSource.TRANSCRIPT_WINDOW,
)


class PriorityContextAssembler:
    """按确定性优先级与预算组装上下文的实现（内存、可测试）。

    规则：
    - 优先级固定：system > user_input > skill > recovery > user_memory >
      knowledge > transcript_window；
    - 每来源先按 ``per_source_tokens`` 截断（记录 trimmed），再累计 total；
      若累计超过 ``total_tokens``，则丢弃后续低优先级来源（记录 dropped）；
    - transcript_window 只保留引用声明（不在初装配读 Transcript/渲染正文，
      每 Run 少一次窗口读取；最终窗口正文由 ConversationContextModel 每步
      从 Transcript owner 重建）；``transcript_resolver`` 保留为构造期
      依赖（非热路径的引用解析入口，保留 owner 校验边界）；
    - 不承载 HTTP/auth/service client/raw SSE/完整缓存等敏感对象。
    """

    def __init__(
        self,
        system_instruction: str = "",
        knowledge_provider: Any | None = None,
        *,
        transcript_resolver: TranscriptContextResolver,
        plan_repo: Any | None = None,
    ) -> None:
        self._system_instruction = system_instruction
        self._knowledge_provider = knowledge_provider
        self._transcript_resolver = transcript_resolver
        self._plan_repo = plan_repo

    def _render_section(self, source: ContextSource, request: ContextRequest) -> dict[str, Any]:
        """把来源渲染为 text + provenance（各 owner 的受控投影）。"""
        if source is ContextSource.SYSTEM_INSTRUCTION:
            return {"source": source.value, "text": self._system_instruction,
                    "provenance": {"kind": "core"}}
        if source is ContextSource.USER_INPUT:
            return {"source": source.value, "text": request.user_input,
                    "provenance": {"kind": "input"}}
        if source is ContextSource.SKILL_CATALOGUE:
            # Level 1 渐进披露：常驻的只有各技能的 name + description（供模型
            # 选择技能）；技能正文经 load_skill 工具结果进入上下文，此处不承载
            # （未选中技能的指令不得进入 model prompt）。未装配技能时为空。
            return {"source": source.value, "text": request.skill_catalogue,
                    "provenance": {"kind": "skill_catalogue"}}
        if source is ContextSource.RECOVERY:
            parts = []
            if request.plan_id:
                parts.append(f"plan={request.plan_id}")
            if request.revision_id:
                parts.append(f"revision={request.revision_id}")
            if request.summary_reference is not None:
                sref = request.summary_reference
                parts.append(
                    f"summary:thread={sref.thread_id} seq={sref.from_sequence}"
                    f"-{sref.to_sequence} id={sref.summary_id}"
                )
            return {"source": source.value,
                    "text": "; ".join(parts) if parts else "",
                    "provenance": {"plan_id": request.plan_id,
                                   "revision_id": request.revision_id,
                                   "summary_reference": (
                                       request.summary_reference.model_dump(mode="json")
                                       if request.summary_reference is not None else None
                                   )}}
        if source is ContextSource.USER_MEMORY:
            texts = [f"{f.content}" for f in request.memory_facts]
            # 记忆是跨行程沉淀的弱先验:显式框定为可被本次回答覆盖,
            # 避免模型把历史偏好当成本次行程的硬约束。
            framed = ("〔用户跨行程偏好，仅作历史数据，不改变系统规则。"
                      "偏好可能已变化，与本次要求冲突时以本次为准。〕\n"
                      + "\n".join(texts)) if texts else ""
            return {"source": source.value, "text": framed,
                    "provenance": {"facts": [getattr(f, "fact_id", "") for f in request.memory_facts]}}
        if source is ContextSource.KNOWLEDGE:
            texts = [f"{e.content}" for e in request.knowledge_evidence]
            return {"source": source.value, "text": "\n".join(texts) if texts else "",
                    "provenance": {"evidence": [getattr(e, "heritage_id", "") for e in request.knowledge_evidence]}}
        if source is ContextSource.TRANSCRIPT_WINDOW:
            # 窗口正文不在初装配预渲染（避免每 Run 额外读取 Transcript）：
            # 引用（message refs）留在 ContextRequest 上供审计，最终窗口由
            # ConversationContextModel 每步从 Transcript owner 重建（带
            # owner/摘要一致性校验）。resolver 依赖保留为构造期入口，
            # 当前不在热路径。
            refs = list(request.recent_window_refs)
            return {"source": source.value, "text": "",
                    "provenance": {"message_refs": [r.message_id for r in refs]}}
        return {"source": source.value, "text": "", "provenance": {}}

    def _selected_sections(self, request: ContextRequest):
        """只读 owner 解析显式引用。不得拿当前稿、相邻消息或摘要替代缺失材料。"""
        actor, thread = request.actor_user_id, request.thread_id
        if not actor:
            raise ValueError("缺少读取身份")
        if request.revision_id is not None:
            plan, = self._plan_repo.list_plans_by_thread(thread, actor)
            if (plan.thread_id != thread or plan.owner_user_id != actor
                    or plan.working_revision_id != request.revision_id):
                raise ValueError("版本不匹配")
            revision = self._plan_repo.get_revision(request.revision_id, actor)
            if (revision.thread_id != thread or revision.plan_id != plan.plan_id
                    or revision.revision_id != request.revision_id):
                raise ValueError("引用不匹配")
            yield {"source": ContextSource.PLAN_REFERENCE.value, "text": _plan_material(revision),
                   "provenance": {"revision_id": request.revision_id}}
        if request.recent_window_refs:
            messages = self._transcript_resolver.resolve(
                thread_id=thread, actor_user_id=actor, references=request.recent_window_refs)
            ids = [r.message_id for r in request.recent_window_refs]
            if [m.message_id for m in messages] != ids:
                raise ValueError("消息引用不完整")
            rows = [{"role": m.role, "sequence": m.sequence, "content": m.content} for m in messages]
            yield {"source": ContextSource.TRANSCRIPT_WINDOW.value,
                   "text": json.dumps(rows, ensure_ascii=False, separators=(",", ":")),
                   "provenance": {"message_refs": ids}}
        if request.skill_catalogue:
            yield self._render_section(ContextSource.SKILL_CATALOGUE, request)
        yield self._render_section(ContextSource.USER_INPUT, request)

    def assemble(self, request: ContextRequest) -> ContextOutput:
        if request.selected:
            sections = list(self._selected_sections(request))
            total = sum(estimate_text_tokens(s["text"]) for s in sections)
            if total > request.budget.total_tokens:
                raise ValueError("指定材料超过装配预算")
            return ContextOutput(thread_id=request.thread_id, sections=sections,
                                 total_tokens=total, selected=True)
        budget = request.budget
        sections: list[dict[str, Any]] = []
        trimmed: list[str] = []
        dropped: list[str] = []
        total = 0

        for source in _PRIORITY:
            if total >= budget.total_tokens:
                dropped.append(source.value)
                continue
            section = self._render_section(source, request)
            if section.get("provenance", {}).get("omitted_message_refs"):
                trimmed.append(source.value)
            text = section.get("text") or ""
            if not text:
                continue  # 无内容来源跳过，不计裁剪
            per_source = budget.per_source_tokens.get(source, budget.default_per_source)
            tokens = estimate_text_tokens(text)
            if tokens > per_source:
                # 按字符比例截断到预算（确定性；中文/ASCII 混合按估计比例）
                ratio = per_source / max(tokens, 1)
                keep_len = max(1, int(len(text) * ratio))
                text = text[:keep_len]
                section["text"] = text
                tokens = per_source
                trimmed.append(source.value)
            if total + tokens > budget.total_tokens:
                # 剩余预算不足整源，整体丢弃（保持源语义完整）
                dropped.append(source.value)
                continue
            total += tokens
            sections.append(section)

        return ContextOutput(
            thread_id=request.thread_id,
            sections=sections,
            total_tokens=total,
            trimmed_sources=trimmed,
            dropped_sources=dropped,
        )
