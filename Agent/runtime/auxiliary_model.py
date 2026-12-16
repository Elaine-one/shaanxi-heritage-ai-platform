"""Bounded isolated model calls: one accounting/cancellation/output boundary.

Completion caps include provider reasoning. Callers validate their own visible
schema; neither a summary nor a review opens another Run or tool loop.
"""
import asyncio
from dataclasses import dataclass
from uuid import uuid4

from Agent.core.contracts import ContextOutput, ContextSource, ErrorCode
from Agent.core.contracts.errors import HarnessRuntimeError
from .model import ModelRequest
from .model_accounting import ModelBudget, ModelUsageReceipts

AUXILIARY_MAX_SECONDS = 90
AUXILIARY_PUBLISH_GRACE_SECONDS = 5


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
        seconds = min(AUXILIARY_MAX_SECONDS, self.remaining_seconds) if self.remaining_seconds is not None else AUXILIARY_MAX_SECONDS
        if seconds <= 0:
            raise HarnessRuntimeError.from_error(code=ErrorCode.RUN_LIMIT_EXCEEDED,
                                                 message="辅助调用没有剩余执行时间")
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
                async with asyncio.timeout(max(0, seconds)):
                    response = await self.model.step(ModelRequest(
                        thread_id=self.thread_id, run_id=self.run_id, actor_user_id=self.actor,
                        context_mode="isolated", allowed_tools=(), model_history=(),
                        stream_sink=stream_sink,
                        user_input=payload, remaining_wall_clock_seconds=seconds,
                        budget=ModelBudget(self.remaining_tokens, completion_tokens, record),
                        context=ContextOutput(thread_id=self.thread_id, sections=[{
                            "source": ContextSource.SYSTEM_INSTRUCTION, "text": instruction,
                            "provenance": {"owner": purpose}}], total_tokens=0)))
            except TimeoutError:
                raise HarnessRuntimeError.from_error(code=ErrorCode.MODEL_PROVIDER_UNAVAILABLE,
                    message="辅助模型调用超时", details={"reason": "auxiliary_deadline"}) from None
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
