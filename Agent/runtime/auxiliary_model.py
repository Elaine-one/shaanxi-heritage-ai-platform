"""Bounded isolated model calls: one accounting/cancellation/output boundary.

Completion caps include provider reasoning. Callers validate their own visible
schema; neither a summary nor a review opens another Run or tool loop.
"""
import asyncio
from dataclasses import dataclass
from uuid import uuid4

from Agent.core.contracts import ContextOutput, ContextSource, ErrorCode
from Agent.core.contracts.errors import HarnessRuntimeError
from .errors import wall_clock_deadline_error
from .model import ModelRequest
from .model_accounting import ModelBudget, ModelUsageReceipts
from .model_capabilities import model_capabilities, resolve_provider_output_tokens

AUXILIARY_MAX_SECONDS = 90
AUXILIARY_PUBLISH_GRACE_SECONDS = 5
#: 辅助调用相对模型单次请求超时的宽限（覆盖一次完整请求 + 少量收尾）。
AUXILIARY_TIMEOUT_GRACE_SECONDS = 30


@dataclass
class AuxiliaryUsage:
    tokens: int = 0
    model_steps: int = 0

    def charge(self, tokens: int, steps: int = 1) -> None:
        self.tokens += int(tokens)
        self.model_steps += int(steps)

    def drain(self) -> tuple[int, int]:
        usage = self.tokens, self.model_steps
        self.tokens, self.model_steps = 0, 0
        return usage


class AuxiliaryOutputUnavailable(ValueError):
    """Closed reason; contains no model output."""

    def __init__(self, reason: str) -> None:
        self.reason = str(reason)
        super().__init__(self.reason)


def _auxiliary_cap_seconds(model) -> float:
    """辅助调用自身的时间上限：至少容纳一次完整模型请求。

    旧实现固定 90s，短于默认 ``LLM_TIMEOUT_SECONDS=120``，会先于 provider
    的请求超时触发并把原因误归为模型服务不可用。现在按模型配置的请求
    超时推导（+ 宽限），调用方传入的更小任务预算仍然优先。
    """
    caps = model_capabilities(model)
    request_timeout = (
        float(caps.request_timeout_seconds) if caps is not None else 120.0
    )
    return max(float(AUXILIARY_MAX_SECONDS),
               request_timeout + float(AUXILIARY_TIMEOUT_GRACE_SECONDS))


class BoundedAuxiliaryGateway:
    def __init__(self, *, model, ledger, run_id, thread_id, actor_user_id,
                 remaining_tokens, remaining_wall_clock_seconds, record,
                 is_cancelled=None):
        self.model, self.ledger = model, ledger
        self.run_id, self.thread_id, self.actor = run_id, thread_id, actor_user_id
        self.remaining_tokens, self.remaining_seconds = remaining_tokens, remaining_wall_clock_seconds
        self.record, self.is_cancelled = record, is_cancelled

    def _cancel(self):
        if self.is_cancelled and self.is_cancelled():
            raise HarnessRuntimeError.from_error(code=ErrorCode.RUN_CANCELLED,
                                                 message="辅助模型调用已取消")

    async def call(self, *, purpose, instruction, payload, completion_tokens,
                   max_response_characters=16000, stream_sink=None):
        self._cancel()
        # completion_tokens 是业务可见内容预算；provider 输出上限由模型
        # 能力层叠加隐藏推理预留（普通模型缺省为 0，行为不变）。
        provider_output_tokens = resolve_provider_output_tokens(
            self.model, completion_tokens)
        cap_seconds = _auxiliary_cap_seconds(self.model)
        parent_remaining = self.remaining_seconds
        if parent_remaining is not None and parent_remaining <= 0:
            # 父任务已无剩余时间：交由调用方按“输出不可用/任务时限”降级，
            # 不伪装成模型服务故障。
            raise AuxiliaryOutputUnavailable("deadline")
        if parent_remaining is not None and parent_remaining <= cap_seconds:
            seconds = float(parent_remaining)
            task_deadline_governs = True
        else:
            seconds = cap_seconds
            task_deadline_governs = False
        # One value per call_id: reserved/unknown is conservative, settled/exceeded
        # replaces it. Retries have distinct call IDs; a successful response
        # reports its settled actual usage, while failure paths fall back to
        # conservative receipt totals.
        receipts = ModelUsageReceipts()
        logical_call_id = uuid4().hex
        charged = None
        def record(value):
            phase = value.get("phase")
            receipts.record(value)
            self.record({**value, "phase": f"{purpose}:{phase}", "logical_call_id": logical_call_id})
        try:
            try:
                async with asyncio.timeout(max(0.0, seconds)):
                    response = await self.model.step(ModelRequest(
                        thread_id=self.thread_id, run_id=self.run_id, actor_user_id=self.actor,
                        context_mode="isolated", allowed_tools=(), model_history=(),
                        stream_sink=stream_sink,
                        user_input=payload, remaining_wall_clock_seconds=seconds,
                        budget=ModelBudget(self.remaining_tokens, provider_output_tokens, record),
                        context=ContextOutput(thread_id=self.thread_id, sections=[{
                            "source": ContextSource.SYSTEM_INSTRUCTION, "text": instruction,
                            "provenance": {"owner": purpose}}], total_tokens=0)))
            except TimeoutError:
                if task_deadline_governs:
                    # 父任务墙钟到期：与主 Run 同一“执行时限”语义，不触发
                    # 降级/重试，也不是模型服务不可用。
                    raise wall_clock_deadline_error() from None
                # 辅助调用自身的时间上限：交由调用方降级（摘要/标题等）。
                raise AuxiliaryOutputUnavailable("timeout") from None
            except HarnessRuntimeError as exc:
                details = exc.error.details
                if (not task_deadline_governs
                        and exc.code is ErrorCode.RUN_LIMIT_EXCEEDED
                        and isinstance(details, dict)
                        and details.get("reason") == "wall_clock_deadline"):
                    raise AuxiliaryOutputUnavailable("timeout") from None
                raise
            charged = response.token_usage
            self._cancel()
            if response.finish_reason == "length":
                raise AuxiliaryOutputUnavailable("output_truncated")
            if response.tool_calls or response.request_interaction:
                raise AuxiliaryOutputUnavailable("unexpected_action")
            if not response.content.strip():
                raise AuxiliaryOutputUnavailable("empty_output")
            if len(response.content) > max_response_characters:
                raise AuxiliaryOutputUnavailable("response_too_large")
            return response
        finally:
            # ProviderRuntimeModel reports settled actual usage on success;
            # failures have only conservative receipt costs (reserved/unknown).
            self.ledger.charge(charged if charged is not None else receipts.total_tokens)
