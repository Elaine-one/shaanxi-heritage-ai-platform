"""Per-attempt conservative reservation; no credentials, prompt or hidden text in receipts."""
from dataclasses import dataclass
from uuid import uuid4

from Agent.core.contracts import ErrorCode
from Agent.runtime.errors import HarnessRuntimeError

#: 预扣不足以覆盖本次请求时的固定说明。执行循环据此把"这一步发不出去"
#: 体面收束为可继续的说明，而不是把整个 Run 标成失败（正式规格 §5：
#: 预算不足则 incomplete，保留工作和旧报告）。消息文本是唯一的判别依据，
#: 因此与 ``raise`` 处同源，不允许各写一份。
RESERVATION_SHORTFALL_MESSAGE = "剩余额度不足以覆盖本次模型输入与输出预留"


@dataclass(frozen=True)
class ModelBudget:
    remaining_tokens: int
    max_output_tokens: int
    record: object


class ModelUsageReceipts:
    """In-flight costs by attempt identity; terminal receipts replace reservations."""

    def __init__(self):
        self._calls = {}
        # T2-8①：最近一次主模型 settled 回执的 prompt_tokens（provider 实际
        # 口径）。exceeded 回执不携带 prompt_tokens，不更新本值；辅助调用
        # 的回执 phase 带 purpose 前缀（``purpose:phase``），不进入本类——
        # 与 prior_round_usage 先剥离前缀的约定一致，主/辅天然区分。
        self._last_settled_prompt: int | None = None

    def record(self, value):
        key = value.get("call_id")
        if not isinstance(key, str) or not key:
            raise ValueError("模型用量回执缺少 call_id")
        phase = value.get("phase")
        if phase in {"reserved", "unknown"}:
            self._calls.setdefault(key, int(value.get("reserved_tokens") or 0))
        elif phase in {"settled", "exceeded"}:
            self._calls[key] = int(value.get("actual_tokens") or 0)
            if phase == "settled":
                prompt = value.get("prompt_tokens")
                if type(prompt) is int and prompt > 0:
                    self._last_settled_prompt = prompt

    @property
    def total_tokens(self):
        return sum(self._calls.values())

    @property
    def last_settled_prompt_tokens(self) -> int | None:
        """provider 实际口径的最近一次主模型输入规模（None=尚无 settled）。"""
        return self._last_settled_prompt

    @property
    def attempted(self):
        return bool(self._calls)


class AttemptAccounting:
    def __init__(self, budget, input_estimate):
        self.budget, self.input_estimate = budget, input_estimate
        self.charged = 0
        self.attempt = 0

    def reserve(self):
        self.attempt += 1
        self.call_id = uuid4().hex
        self.output_limit = self.budget.max_output_tokens
        self.reservation = self.input_estimate + self.output_limit
        if self.reservation > self.budget.remaining_tokens - self.charged:
            raise HarnessRuntimeError.from_error(code=ErrorCode.RUN_LIMIT_EXCEEDED,
                message=RESERVATION_SHORTFALL_MESSAGE)
        self.budget.record(dict(phase="reserved", call_id=self.call_id, attempt=self.attempt,
            input_estimate=self.input_estimate, output_limit=self.output_limit, reserved_tokens=self.reservation))
        # A lost process or unknown provider usage retains this reservation.
        self.charged += self.reservation

    def settle(self, usage):
        if (usage is None or any(isinstance(value, bool) or not isinstance(value, int) or value < 0
                for value in (usage.prompt_tokens, usage.completion_tokens, usage.total_tokens))
                or usage.total_tokens <= 0 or usage.total_tokens != usage.prompt_tokens + usage.completion_tokens):
            raise HarnessRuntimeError.from_error(code=ErrorCode.MODEL_PROVIDER_REJECTED,
                message="模型未返回可核对用量，预留额度已记账")
        if usage.total_tokens > self.reservation or usage.completion_tokens > self.output_limit:
            self.budget.record(dict(phase="exceeded", call_id=self.call_id, attempt=self.attempt,
                actual_tokens=usage.total_tokens, reserved_tokens=self.reservation))
            raise HarnessRuntimeError.from_error(code=ErrorCode.RUN_LIMIT_EXCEEDED,
                message="模型实际用量超过受控预留，任务已停止")
        self.budget.record(dict(phase="settled", call_id=self.call_id, attempt=self.attempt,
            actual_tokens=usage.total_tokens, prompt_tokens=usage.prompt_tokens,
            completion_tokens=usage.completion_tokens,
            # T5 8.2.g 计费口径：provider 前缀缓存命中必须随用量落库，
            # 否则只能看到 prompt 总数，无法区分"重复注入"与"实际计费输入"。
            cached_tokens=getattr(usage, "cached_tokens", None),
            reserved_tokens=self.reservation))
        self.charged += usage.total_tokens - self.reservation

    def unknown(self):
        self.budget.record(dict(phase="unknown", call_id=self.call_id, attempt=self.attempt,
            reserved_tokens=self.reservation))
