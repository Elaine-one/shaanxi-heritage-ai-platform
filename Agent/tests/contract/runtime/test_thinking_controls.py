"""Wire thinking control and public projection are independent; zero network."""
import asyncio
import json

import httpx
import pytest

from Agent.core.contracts import ContextOutput, EventType, InMemoryRuntimeEventStore, for_testing
from Agent.runtime import ControlledLoop, RuntimeEventProjector, ToolExecutor
from Agent.runtime.model_provider import CanonicalLlmConfigError, build_canonical_production_model, load_canonical_llm_config


def environment(thinking, streaming):
    return dict(LLM_PROVIDER="custom", LLM_BASE_URL="https://model.example.test/v1",
        LLM_API_KEY="synthetic-key", LLM_MODEL="deepseek-v4-1-flash-economy-261017",
        LLM_CONTEXT_WINDOW_TOKENS="65536", LLM_MAX_TOKENS="16384", LLM_TIMEOUT_SECONDS="20",
        LLM_ENABLE_THINKING=thinking, LLM_STREAMING=str(int(streaming)))


@pytest.mark.parametrize("thinking", ["", "0", "1"])
@pytest.mark.parametrize("streaming", [False, True])
def test_thinking_configuration_reaches_both_transports(thinking, streaming):
    async def scenario():
        captured = []
        def respond(request):
            payload = json.loads(request.content)
            captured.append(payload)
            if not streaming:
                return httpx.Response(200, json={"choices": [{"message": {"content": "就绪"}, "finish_reason": "stop"}],
                    "usage": {"prompt_tokens": 3, "completion_tokens": 2, "total_tokens": 5}})
            frames = [{"choices": [{"delta": {"content": "就绪"}, "finish_reason": "stop"}]},
                      {"choices": [], "usage": {"prompt_tokens": 3, "completion_tokens": 2, "total_tokens": 5}}]
            return httpx.Response(200, text="".join("data: " + json.dumps(x) + "\n\n" for x in frames) + "data: [DONE]\n\n",
                headers={"content-type": "text/event-stream"})
        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
            limits = for_testing().model_copy(update={"model_token_budget": 100000})
            model = build_canonical_production_model(environment(thinking, streaming), limits=limits, client=client)
            try:
                result = await ControlledLoop(model=model, executor=ToolExecutor([], 10),
                    projector=RuntimeEventProjector(InMemoryRuntimeEventStore()), limits=limits,
                    is_cancelled=lambda: False).run(run_id="run", thread_id="thread", user_input="就绪",
                    context=ContextOutput(thread_id="thread", sections=[], total_tokens=0))
                assert result.error is None and result.content == "就绪"
                assert len(captured) == 1
                if thinking:
                    assert captured[0]["thinking"] == {"type": "enabled" if thinking == "1" else "disabled"}
                else:
                    assert "thinking" not in captured[0]
            finally:
                await model.aclose()
    asyncio.run(scenario())


@pytest.mark.parametrize("value", ["false", "yes", "2"])
def test_invalid_thinking_configuration_is_rejected(value):
    with pytest.raises(CanonicalLlmConfigError, match="LLM_ENABLE_THINKING"):
        load_canonical_llm_config(environment(value, True))


@pytest.mark.parametrize("expose", [False, True])
def test_public_thinking_projection_does_not_change_answer_or_continuation(expose):
    from Agent.runtime import ModelResponse
    marker = "synthetic-private-protocol"

    class Model:
        async def step(self, request):
            if request.thinking_sink is not None:
                request.thinking_sink(marker)
            return ModelResponse(content="公开回答", done=True, token_usage=5,
                continuation={"reasoning_content": marker})

    store = InMemoryRuntimeEventStore()
    result = asyncio.run(ControlledLoop(model=Model(), executor=ToolExecutor([], 10),
        projector=RuntimeEventProjector(store), limits=for_testing(), is_cancelled=lambda: False,
        expose_thinking=expose).run(run_id="run", thread_id="thread", user_input="问题",
        context=ContextOutput(thread_id="thread", sections=[], total_tokens=0)))
    events = store.list_events("run")
    assert result.content == "公开回答" and result.error is None
    public_thinking = [event for event in events if event.type is EventType.THINKING_DELTA]
    assert len(public_thinking) == int(expose)
    assert marker not in str([event.payload for event in events if event.type is not EventType.THINKING_DELTA])
