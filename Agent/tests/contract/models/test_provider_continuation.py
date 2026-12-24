"""Provider continuation is protocol state, independent of UI thinking output."""
import asyncio

from Agent.core.contracts import ContextOutput, InMemoryRuntimeEventStore, RunStatus, for_testing
from Agent.runtime import ControlledLoop, RuntimeEventProjector, ToolExecutor
from Agent.runtime.model_provider import (ModelCallResult, ModelStreamThinkingDelta, ModelStreamDone,
    ModelStreamToolCall, ModelTokenUsage, ModelToolCall, ProviderRuntimeModel,
    OpenAICompatibleProvider, accumulate_stream_events, serialize_chat_payload)
from Agent.runtime.session.planning_model import PlanningStateModel
from Agent.runtime.tooling.tool_catalog import StaticToolCatalog
from Agent.tests.contract._runtime_fakes import make_tool


MARKER = "opaque-provider-continuation-test-marker"


def test_stream_retains_continuation_even_without_a_thinking_observer():
    async def events():
        yield ModelStreamThinkingDelta(MARKER[:15])
        yield ModelStreamThinkingDelta(MARKER[15:])
        yield ModelStreamToolCall("read-1", "read_state", {})
        yield ModelStreamDone(usage=ModelTokenUsage(10, 10, 20), finish_reason="tool_calls")
    result = asyncio.run(accumulate_stream_events(events()))
    assert result.reasoning_content == MARKER and result.content == ""
    assert MARKER not in repr(result)


def test_nonstream_parser_preserves_continuation_without_promoting_it_to_content():
    provider = OpenAICompatibleProvider(object(), model_name="test")
    result = provider._parse_completion({"choices": [{"message": {"content": "用户回答",
        "reasoning_content": MARKER}, "finish_reason": "stop"}],
        "usage": {"prompt_tokens": 5, "completion_tokens": 5, "total_tokens": 10}})
    assert result.reasoning_content == MARKER and result.content == "用户回答"


def test_two_actual_loop_steps_replay_private_continuation_with_no_fake_user_turn_or_public_leak():
    requests = []
    class Provider:
        async def complete(self, request):
            requests.append(serialize_chat_payload(request))
            if len(requests) == 1:
                return ModelCallResult(tool_calls=(ModelToolCall("read-1", "read_state", {}),),
                    reasoning_content=MARKER, usage=ModelTokenUsage(20, 20, 40), finish_reason="tool_calls")
            return ModelCallResult(content="完成", usage=ModelTokenUsage(20, 20, 40), finish_reason="stop")
    async def read():
        return {"version": 1}
    tool = make_tool("read_state", read)
    model = PlanningStateModel(ProviderRuntimeModel(Provider(), tool_catalog=StaticToolCatalog([tool.descriptor]),
        context_window_tokens=1048576), lambda *args: "真实工作状态")
    events = InMemoryRuntimeEventStore()
    loop = ControlledLoop(model=model, actor_user_id="owner", executor=ToolExecutor([tool], default_timeout_seconds=10),
        projector=RuntimeEventProjector(events), limits=for_testing().model_copy(update={"model_token_budget": 100000}),
        is_cancelled=lambda: False, expose_thinking=False)
    result = asyncio.run(loop.run(run_id="run", thread_id="thread", user_input="完成任务",
        context=ContextOutput(thread_id="thread", sections=[], total_tokens=0)))
    assert result.status is RunStatus.COMPLETED and len(requests) == 2
    assistant = next(message for message in requests[1]["messages"] if message.get("tool_calls"))
    assert assistant["reasoning_content"] == MARKER and assistant["content"] == ""
    assert [message["content"] for message in requests[1]["messages"] if message["role"] == "user"] == ["完成任务"]
    assert MARKER not in result.content and MARKER not in str([event.payload for event in events.list_events("run")])
