# -*- coding: utf-8 -*-
"""规划引导感知的上下文组装器（自 api_v1/planning.py 拆出）。

本模块是 ``ContextAssembler`` 的**装饰器实现**：委托内层组装器完成既有
组装/预算/裁剪语义，仅在命中引导文本时于 sections 头部插入一个
``system_instruction`` 来源 section。装配（谁注入谁）属组合根职责。
"""

from __future__ import annotations

from Agent.core.contracts.context import (
    ContextAssembler,
    ContextOutput,
    ContextRequest,
    ContextSource,
)
from Agent.runtime.models.token_estimation import estimate_text_tokens

__all__ = ["PlanningAwareContextAssembler"]


class PlanningAwareContextAssembler:
    """把规划草稿引导文本注入模型输入的包装组装器（组合根显式装配）。

    - 委托内部 assembler 完成既有组装/预算/裁剪语义；
    - ``guidance_provider(thread_id, actor_user_id) -> str | None``：返回
      非空文本时在 sections 头部插入 ``system_instruction`` 来源 section
      （provenance 标注 ``planning_draft``）；返回 ``None``（无草稿/未
      启用）时原样透传，不添加空 section；owner 校验由 provider 内部
      完成（跨用户草稿读取一律 fail-closed）；
    - provider 内部异常按组装失败统一 fail-closed（与既有语义一致），
      不静默丢弃引导也不伪造内容。
    """

    def __init__(
        self,
        inner: ContextAssembler,
        guidance_provider,
    ) -> None:
        self._inner = inner
        self._guidance_provider = guidance_provider

    def assemble(self, request: ContextRequest) -> ContextOutput:
        output = self._inner.assemble(request)
        guidance = self._guidance_provider(
            request.thread_id, request.actor_user_id
        )
        if not guidance:
            return output
        section = {
            "source": ContextSource.SYSTEM_INSTRUCTION,
            "text": guidance,
            "provenance": {"planning_draft": True},
        }
        sections = [section] + list(output.sections)
        return output.model_copy(
            update={
                "sections": sections,
                "total_tokens": output.total_tokens + estimate_text_tokens(guidance),
            }
        )
