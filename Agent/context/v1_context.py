# -*- coding: utf-8 -*-
"""v1.0 Context Assembly 实现（正式规格 §7.1 / 决策 D-08）。

**契约唯一归属**：``ContextRequest / ContextOutput / AssemblyBudget /
ContextSource / ContextAssembler`` 定义在 ``Agent.core.contracts.context``
（唯一协议，核心依赖注入边界引用之）；本模块只保留实现
``PriorityContextAssembler``，从 core 导入类型，不重复定义契约。

Owner 边界与禁止字段见 ``Agent.core.contracts.context`` 模块文档。
"""

from __future__ import annotations

from typing import Any

from Agent.core.contracts.context import (
    AssemblyBudget,
    ContextAssembler,
    ContextOutput,
    ContextRequest,
    ContextSource,
    ResolvedTranscriptMessage,
    TranscriptContextResolver,
    TranscriptResolutionError,
)

__all__ = [
    "ContextSource",
    "ContextRequest",
    "ContextOutput",
    "AssemblyBudget",
    "ContextAssembler",
    "PriorityContextAssembler",
]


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


def _estimate_tokens(text: str) -> int:
    """轻量 token 估算（中文字符 1 token，其他字符约 1/4 token）。"""
    if not text:
        return 0
    chinese = sum(1 for ch in text if "一" <= ch <= "鿿")
    return chinese + max(1, (len(text) - chinese) // 4)


def _transcript_window(messages, token_limit):
    """按完整消息预算，不以旧回答的前缀覆盖最近用户纠正（D-24）。"""
    lines = [f"{m.role} (seq={m.sequence}, id={m.message_id}): {m.content}" for m in messages]
    text = "\n".join(lines)
    if _estimate_tokens(text) <= token_limit:
        return text, {"message_refs": [m.message_id for m in messages]}
    marker = "〔部分历史消息已省略，不代表用户取消这些要求〕"
    if _estimate_tokens(marker) > token_limit:
        marker = "已省略"
    while _estimate_tokens(marker) > token_limit:
        marker = marker[:-1]
    latest_user = next((i for i in range(len(messages) - 1, -1, -1)
                        if messages[i].role == "user"), None)
    priority = ([latest_user] if latest_user is not None else [])
    priority.extend(i for i in range(len(messages) - 1, -1, -1) if i != latest_user)
    chosen = set()
    for index in priority:
        candidate = chosen | {index}
        rendered = "\n".join([marker, *(lines[i] for i in sorted(candidate))])
        if _estimate_tokens(rendered) <= token_limit:
            chosen.add(index)
    text = "\n".join([marker, *(lines[i] for i in sorted(chosen))])
    return text, {
        "message_refs": [m.message_id for i, m in enumerate(messages) if i in chosen],
        "requested_message_refs": [m.message_id for m in messages],
        "omitted_message_refs": [m.message_id for i, m in enumerate(messages) if i not in chosen],
    }


class PriorityContextAssembler:
    """按确定性优先级与预算组装上下文的实现（内存、可测试）。

    规则：
    - 优先级固定：system > user_input > skill > recovery > user_memory >
      knowledge > transcript_window；
    - 每来源先按 ``per_source_tokens`` 截断（记录 trimmed），再累计 total；
      若累计超过 ``total_tokens``，则丢弃后续低优先级来源（记录 dropped）；
    - transcript_window 经显式注入的 :class:`TranscriptContextResolver`
      只读解析同 Thread 已授权消息正文（B07-C4 修正批次）：resolver 为
      构造期必填依赖，缺失即构造失败（无静默降级）；解析/一致性失败
      统一抛 :class:`TranscriptResolutionError`，由运行层统一收口为
      Run 安全终止；
    - 不承载 HTTP/auth/service client/raw SSE/完整缓存等敏感对象。
    """

    def __init__(
        self,
        system_instruction: str = "",
        knowledge_provider: Any | None = None,
        *,
        transcript_resolver: TranscriptContextResolver,
    ) -> None:
        self._system_instruction = system_instruction
        self._knowledge_provider = knowledge_provider
        self._transcript_resolver = transcript_resolver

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
            # （§7.2：未选中技能的指令不得进入 model prompt）。未装配技能时为空。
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
            return {"source": source.value, "text": "\n".join(texts) if texts else "",
                    "provenance": {"facts": [getattr(f, "fact_id", "") for f in request.memory_facts]}}
        if source is ContextSource.KNOWLEDGE:
            texts = [f"{e.content}" for e in request.knowledge_evidence]
            return {"source": source.value, "text": "\n".join(texts) if texts else "",
                    "provenance": {"evidence": [getattr(e, "heritage_id", "") for e in request.knowledge_evidence]}}
        if source is ContextSource.TRANSCRIPT_WINDOW:
            refs = list(request.recent_window_refs)
            message_refs = [r.message_id for r in refs]
            if not refs:
                return {"source": source.value, "text": "",
                        "provenance": {"message_refs": []}}
            if not request.actor_user_id:
                raise TranscriptResolutionError(
                    "transcript 窗口解析缺少 actor 身份，已拒绝"
                )
            resolved = self._transcript_resolver.resolve(
                thread_id=request.thread_id,
                actor_user_id=request.actor_user_id,
                references=refs,
            )
            # 一致性 fail-closed：产出必须与引用逐条对应（同长、同序、同 ID、
            # 合法 ResolvedTranscriptMessage），任何错配都不进入模型输入。
            if (
                not isinstance(resolved, list)
                or len(resolved) != len(refs)
            ):
                raise TranscriptResolutionError(
                    "transcript 窗口解析结果与引用不一致，已拒绝"
                )
            for item, ref in zip(resolved, refs):
                if (
                    not isinstance(item, ResolvedTranscriptMessage)
                    or item.message_id != ref.message_id
                ):
                    raise TranscriptResolutionError(
                        "transcript 窗口解析结果与引用不一致，已拒绝"
                    )
            cap = request.budget.per_source_tokens.get(source, request.budget.default_per_source)
            text, provenance = _transcript_window(resolved, cap)
            return {"source": source.value,
                    "text": text, "provenance": provenance}
        return {"source": source.value, "text": "", "provenance": {}}

    def assemble(self, request: ContextRequest) -> ContextOutput:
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
            tokens = _estimate_tokens(text)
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
