""" model boundary accounting covers retries, unknown usage and actual wire bounds."""
import asyncio
import pytest

from Agent.core.contracts import ErrorCode
from Agent.runtime import ModelRequest, HarnessRuntimeError
from Agent.runtime.models.model_accounting import ModelBudget
from Agent.runtime.model_provider import (ModelCallResult, ModelTokenUsage, ModelProviderFailureError,
    ModelProviderFailureKind, ModelStreamTextDelta, ModelStreamDone, ProviderRuntimeModel,
    OpenAICompatibleProvider, OpenAICompatibleTransport, ModelCallRequest, ModelCallMessage)


class Provider:
    def __init__(self, results):
        self.results = iter(results)
        self.calls = []

    def take(self, request):
        self.calls.append(request)
        result = next(self.results)
        if isinstance(result, BaseException):
            raise result
        return result

    async def complete(self, request):
        return self.take(request)

    async def stream(self, request):
        result = self.take(request)
        yield ModelStreamTextDelta(result.content)
        yield ModelStreamDone(usage=result.usage, finish_reason="stop")


def execute(provider, *, stream=False, window=100000, remaining=100000, output=100, user_input="公开测试"):
    receipts = []
    model = ProviderRuntimeModel(provider, use_streaming=stream, max_retries=2,
        retry_backoff_seconds=0.001, context_window_tokens=window)
    request = ModelRequest(run_id="run", thread_id="thread", user_input=user_input,
        budget=ModelBudget(remaining, output, receipts.append))
    return model, request, receipts


@pytest.mark.parametrize("stream", [False, True])
def test_retry_keeps_unknown_receipt_but_success_reports_actual_usage(stream):
    provider = Provider([ModelProviderFailureError(ModelProviderFailureKind.UNAVAILABLE),
        ModelCallResult(content="完成", usage=ModelTokenUsage(20, 5, 25))])
    model, request, receipts = execute(provider, stream=stream)
    response = asyncio.run(model.step(request))
    # 失败尝试的预留仍保留在审计回执（供故障/崩溃对账），但不计入成功
    # 调用的实际用量，避免一次瞬时失败把后续步骤的预算挤爆。
    assert response.token_usage == 25
    assert [row["phase"] for row in receipts] == ["reserved", "unknown", "reserved", "settled"]
    assert receipts[0]["call_id"] != receipts[2]["call_id"]
    assert len(provider.calls) == 2 and all(call.max_output_tokens == 100 for call in provider.calls)
    assert "公开测试" not in str(receipts)


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("usage", [None, ModelTokenUsage(20, 5, 100), ModelTokenUsage(True, 1, 2), ModelTokenUsage(0, 0, 0)])
def test_missing_or_inconsistent_usage_fails_closed_and_keeps_reservation(stream, usage):
    provider = Provider([ModelCallResult(content="不能当成功", usage=usage)])
    model, request, receipts = execute(provider, stream=stream)
    with pytest.raises(HarnessRuntimeError) as caught:
        asyncio.run(model.step(request))
    assert caught.value.code is ErrorCode.MODEL_PROVIDER_REJECTED
    assert len(provider.calls) == 1
    assert [row["phase"] for row in receipts] == ["reserved", "unknown"]


@pytest.mark.parametrize("window,remaining,text", [(None, 100000, "x"), (1000, 100000, "x"), (100000, 10, "x"), (100000, 100000, "长" * 120000)],
    ids=["missing-window", "small-window", "insufficient-budget", "oversize-input"])
def test_unknown_window_oversize_input_or_insufficient_reservation_never_reaches_provider(window, remaining, text):
    provider = Provider([])
    model, request, receipts = execute(provider, window=window, remaining=remaining, user_input=text)
    with pytest.raises(HarnessRuntimeError):
        asyncio.run(model.step(request))
    assert provider.calls == [] and receipts == []


def test_unknown_retry_cannot_exceed_total_authorized_budget():
    provider = Provider([ModelProviderFailureError(ModelProviderFailureKind.UNAVAILABLE)] * 3)
    model, request, receipts = execute(provider, remaining=2000)
    with pytest.raises(ModelProviderFailureError) as caught:
        asyncio.run(model.step(request))
    # 保守预留不允许再发起第三次尝试；报错保留供应商失败语义而非伪装成预算上限。
    assert caught.value.kind is ModelProviderFailureKind.UNAVAILABLE
    assert caught.value.retries_exhausted is True
    assert caught.value.code is ErrorCode.MODEL_PROVIDER_UNAVAILABLE
    assert len(provider.calls) == 1
    assert receipts[0]["reserved_tokens"] > 1000


def test_cjk_input_estimate_uses_token_scale_not_utf8_bytes():
    """中文 3 字节/字：若按字节预留，真实 13K 输入的预留会达 50K（约 4 倍）。

 以字符口径估算后，中文 payload 的预留必须与字符数同量级，且在
 65,536 窗口下可用——这是真机 RUN_LIMIT_EXCEEDED 误判的回归防线。
 """
    provider = Provider([ModelCallResult(content="完成", usage=ModelTokenUsage(9000, 20, 9020))])
    model, request, receipts = execute(provider, window=65536, remaining=120000,
                                       output=8192, user_input="长" * 25000)
    asyncio.run(model.step(request))
    reserved = receipts[0]["reserved_tokens"]
    assert reserved < 25000 * 2  # 字节口径约 75K，这里必须远低于
    assert reserved >= 25000 + 1024 + 8192 - 1


def test_wire_token_estimator_counts_cjk_per_character():
    from Agent.runtime.model_provider import estimate_wire_tokens

    assert estimate_wire_tokens("西" * 100) == 100
    assert estimate_wire_tokens("a" * 400) == 100
    assert estimate_wire_tokens("") == 0



def test_payload_enforces_runtime_output_cap_even_with_larger_provider_setting():
    class Transport:
        build_chat_payload = OpenAICompatibleTransport.build_chat_payload

    provider = OpenAICompatibleProvider(Transport(), model_name="model", max_tokens=8192)
    request = ModelCallRequest(messages=(ModelCallMessage("user", "测试"),), tools=(), run_id="run", thread_id="thread", max_output_tokens=123)
    assert provider._payload(request)["max_tokens"] == 123


@pytest.mark.parametrize("cancel", [False, True])
def test_loop_terminal_path_keeps_main_model_costs_not_yet_checkpointed(cancel):
    from Agent.core.contracts import InMemoryRuntimeEventStore, for_testing
    from Agent.runtime import ControlledLoop, RuntimeEventProjector, ToolExecutor, ModelResponse
    flag = [False]
    class Failing:
        async def step(self, request):
            request.budget.record({"phase": "reserved", "call_id": "attempt", "reserved_tokens": 900})
            if cancel:
                request.budget.record({"phase": "settled", "call_id": "attempt", "actual_tokens": 40})
                flag[0] = True
                return ModelResponse(content="不会交付", done=True, token_usage=40)
            request.budget.record({"phase": "unknown", "call_id": "attempt", "reserved_tokens": 900})
            raise ModelProviderFailureError(ModelProviderFailureKind.UNAVAILABLE)
    loop = ControlledLoop(model=Failing(), executor=ToolExecutor([], default_timeout_seconds=10),
        projector=RuntimeEventProjector(InMemoryRuntimeEventStore()), limits=for_testing(),
        is_cancelled=lambda: flag[0])
    result = asyncio.run(loop.run(run_id="r", thread_id="t", user_input="测试"))
    assert result.status.value == ("cancelled" if cancel else "failed")
    assert result.total_tokens == (40 if cancel else 900)
    assert result.model_steps == 1


@pytest.mark.parametrize("stream", [False, True])
def test_settled_receipt_records_cached_tokens(stream):
    """E3：缓存命中必须随用量落库，否则无法区分重复注入与计费输入。"""
    provider = Provider([ModelCallResult(
        content="完成", usage=ModelTokenUsage(20, 5, 25, cached_tokens=9))])
    model, request, receipts = execute(provider, stream=stream)
    asyncio.run(model.step(request))
    settled = [row for row in receipts if row["phase"] == "settled"][-1]
    assert settled["prompt_tokens"] == 20
    assert settled["cached_tokens"] == 9
