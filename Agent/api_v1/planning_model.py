"""每个模型步骤刷新规划引导；草稿仓储仍是唯一权威状态。"""
from dataclasses import replace
from Agent.core.contracts import ContextOutput, ErrorCode
from Agent.core.contracts.context import ContextSource
from Agent.runtime.errors import HarnessRuntimeError
from Agent.prompts.travel_assistant_v1 import travel_assistant_instruction


class PlanningStateModel:
    def __init__(self, inner, guidance_provider):
        self._inner = inner
        self._guidance_provider = guidance_provider

    async def step(self, request):
        if not request.actor_user_id or not isinstance(request.context, ContextOutput):
            return await self._inner.step(request)
        try:
            guidance = self._guidance_provider(request.thread_id, request.actor_user_id)
            guidance = travel_assistant_instruction() + "\n\n" + (guidance or "")
            sections = []
            old_size = 0
            for section in request.context.sections:
                if section.get("provenance", {}).get("planning_draft") is True:
                    old_size += len(section.get("text", ""))
                else:
                    sections.append(dict(section))
            if guidance:
                sections.insert(0, {
                    "source": ContextSource.SYSTEM_INSTRUCTION,
                    "text": guidance, "provenance": {"planning_draft": True},
                })
            context = ContextOutput(
                thread_id=request.context.thread_id, sections=sections,
                total_tokens=max(0, request.context.total_tokens - old_size + len(guidance or "")),
                trimmed_sources=list(request.context.trimmed_sources),
                dropped_sources=list(request.context.dropped_sources),
            )
        except Exception:
            raise HarnessRuntimeError.from_error(
                code=ErrorCode.VALIDATION_ERROR,
                message="规划状态读取失败，请稍后重试",
            ) from None
        return await self._inner.step(replace(request, context=context))
