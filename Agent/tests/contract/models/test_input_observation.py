"""调用摘要必须与真实预留一一关联，不能影响计费、取消或传输。"""
import asyncio
from dataclasses import replace
import json

import httpx
import pytest

from Agent.core.contracts import ContextOutput, ContextSource, EventType, InMemoryRuntimeEventStore, for_testing
from Agent.runtime import ControlledLoop, ModelRequest, RuntimeEventProjector, ToolExecutor
from Agent.runtime.models.model_accounting import ModelBudget
from Agent.runtime.model_provider import (
    CanonicalLlmConfigError, ModelCallResult, ModelProviderFailureError, ModelProviderFailureKind,
    ModelTokenUsage, ProviderRuntimeModel, build_canonical_production_model, load_canonical_llm_config,
)
from Agent.tests.contract.models.test_model_accounting import Provider
from Agent.tests.contract.runtime.test_thinking_controls import environment


def _ok():
    return ModelCallResult(content="完成", usage=ModelTokenUsage(20, 5, 25))


def _request(events, receipts):
    return ModelRequest(run_id="r", thread_id="t", user_input="PRIVATE",
                        context_event_sink=events.append, budget=ModelBudget(100000, 100, receipts.append))


def _model(provider, **kwargs):
    return ProviderRuntimeModel(provider, observe_model_input=True,
                                context_window_tokens=100000, **kwargs)


@pytest.mark.parametrize("stream", [False, True])
def test_kernel_wire_and_receipts(stream):
    async def run(enabled):
        sent = []

        def handle(request):
            sent.append(request.content)
            choice = {"finish_reason": "stop", ("delta" if stream else "message"): {"content": "完成"}}
            usage = {"prompt_tokens": 5, "completion_tokens": 2, "total_tokens": 7}
            if stream:
                frames = [{"choices": [choice]}, {"choices": [], "usage": usage}]
                return httpx.Response(200, text="".join("data: " + json.dumps(x) + "\n\n"
                    for x in frames) + "data: [DONE]\n\n", headers={"content-type": "text/event-stream"})
            return httpx.Response(200, json={"choices": [choice], "usage": usage})

        env = environment("", stream)
        if enabled:
            env["AGENT_OBSERVE_MODEL_INPUT"] = "1"
        limits = for_testing().model_copy(update={"model_token_budget": 100000})
        store = InMemoryRuntimeEventStore()
        async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
            model = build_canonical_production_model(env, limits=limits, client=client)
            try:
                result = await ControlledLoop(model=model, executor=ToolExecutor([], 10),
                    projector=RuntimeEventProjector(store), limits=limits, is_cancelled=lambda: False).run(
                        run_id="r", thread_id="t", user_input="PRIVATE",
                        context=ContextOutput(thread_id="t", sections=[], total_tokens=0))
            finally:
                await model.aclose()
        assert result.error is None and result.content == "完成"
        events = list(store.list_events("r", 0))
        usage = [e.payload for e in events if e.type == EventType.MODEL_USAGE]
        snapshots = [e.payload for e in events if e.type == EventType.CONTEXT_STATUS
                     and e.payload.get("scope") == "model_input"]
        assert len(snapshots) == int(enabled)
        assert [r["phase"] for r in usage] == ["reserved", "settled"]
        if enabled:
            row, = snapshots
            assert list(row["call_ids"]) == [usage[0]["call_id"]] == [usage[1]["call_id"]]
            for key in ("logical_call_id", "model_step"):
                assert row[key] == usage[0][key]
            assert row["streaming"] == stream and "PRIVATE" not in str(row)
        return sent, [r.get("reserved_tokens") for r in usage], usage[-1]["actual_tokens"]

    assert asyncio.run(run(False)) == asyncio.run(run(True))


def test_config_cannot_enable_content_capture():
    with pytest.raises(CanonicalLlmConfigError):
        load_canonical_llm_config(dict(environment("", True), AGENT_OBSERVE_MODEL_INPUT="deep"))


@pytest.mark.parametrize("stream", [True, False])
def test_retries_have_distinct_keys_and_one_summary(stream):
    events, receipts = [], []
    provider = Provider([ModelProviderFailureError(ModelProviderFailureKind.UNAVAILABLE), _ok()])
    model = _model(provider, use_streaming=stream, max_retries=1, retry_backoff_seconds=.001)
    result = asyncio.run(model.step(_request(events, receipts)))
    row, = events
    assert result.token_usage == 25 and len(provider.calls) == 2
    assert [r["phase"] for r in receipts] == ["reserved", "unknown", "reserved", "settled"]
    assert row["call_ids"] == [r["call_id"] for r in receipts[::2]]
    assert len(set(row["call_ids"])) == 2


def test_fallback_has_its_own_observation():
    events, receipts = [], []
    model = _model(Provider([ModelProviderFailureError(ModelProviderFailureKind.UNAVAILABLE)]),
                   fallback_model=_model(Provider([_ok()]), fallback_route=True))
    asyncio.run(model.step(_request(events, receipts)))
    assert [e["route"] for e in events] == ["primary", "fallback"]
    assert [e["call_ids"][0] for e in events] == [r["call_id"] for r in receipts[::2]]


def test_cancellation_propagates_without_losing_unknown():
    async def run():
        started = asyncio.Event()

        class Pending:
            async def complete(self, call):
                started.set()
                await asyncio.Future()

        events, receipts = [], []
        pending = asyncio.create_task(_model(Pending()).step(_request(events, receipts)))
        await asyncio.wait_for(started.wait(), 2)
        pending.cancel()
        with pytest.raises(asyncio.CancelledError):
            await pending
        assert [r["phase"] for r in receipts] == ["reserved", "unknown"]
        assert events[0]["call_ids"] == [receipts[0]["call_id"]]
    asyncio.run(run())


def test_concurrent_steps_do_not_share_state():
    class Shared:
        async def complete(self, call):
            await asyncio.sleep(0)
            return _ok()

    async def run():
        model = _model(Shared())
        async def one(n):
            events, receipts = [], []
            req = replace(_request(events, receipts), run_id=str(n), user_input="x" * n)
            await model.step(req)
            row, = events
            assert row["call_ids"] == [receipts[0]["call_id"]]
            assert row["messages"][-1][1] == n
            return row["call_ids"][0]
        assert len(set(await asyncio.gather(*(one(i) for i in range(1, 33))))) == 32
    asyncio.run(run())


def test_observer_failure_never_hides_accounting_failure():
    def broken(_):
        raise OSError("PRIVATE")

    receipts = []
    req = replace(_request([], receipts), context_event_sink=broken)
    assert asyncio.run(_model(Provider([_ok()])).step(req)).token_usage == 25
    assert receipts[-1]["phase"] == "settled"
    bad = replace(req, budget=replace(req.budget, record=broken))
    provider = Provider([])
    with pytest.raises(OSError):
        asyncio.run(_model(provider).step(bad))
    assert not provider.calls


def test_preflight_is_not_a_call():
    from Agent.runtime import HarnessRuntimeError
    events, receipts = [], []
    model = _model(Provider([]))
    req = _request(events, receipts)
    model.measure_input(req)
    with pytest.raises(HarnessRuntimeError):
        asyncio.run(model.step(replace(req, budget=replace(req.budget, remaining_tokens=1))))
    assert not events and not receipts


def test_section_privacy_and_bounds():
    events, receipts = [], []
    context = ContextOutput(thread_id="t", sections=[
        dict(source=ContextSource.SYSTEM_INSTRUCTION, text="PRIVATE", provenance={"kind": kind})
        for kind in ["loaded_skills"] + ["PRIVATE"] * 100], total_tokens=707)
    req = replace(_request(events, receipts), context=context)
    asyncio.run(_model(Provider([_ok()])).step(req))
    row, = events
    assert "PRIVATE" not in json.dumps(row)
    assert row["sections"][0] == ["system_instruction", "loaded_skills", 7]
    assert len(row["sections"]) == 48 and row["truncated"] and row["counts"][0] == 101


@pytest.mark.parametrize("cancel", [True, False])
def test_rejection_before_reservation_does_not_emit(cancel):
    from Agent.runtime import HarnessRuntimeError
    events, receipts = [], []
    provider = Provider([])
    req = replace(_request(events, receipts), is_cancelled=lambda: cancel,
                  user_input="x" if cancel else "长" * 110000)
    with pytest.raises(HarnessRuntimeError):
        asyncio.run(_model(provider).step(req))
    assert not events and not receipts and not provider.calls


def test_stream_cannot_retry_after_public_delta():
    from Agent.runtime.model_provider import ModelStreamTextDelta

    class Broken:
        async def stream(self, call):
            yield ModelStreamTextDelta("已输出")
            raise ModelProviderFailureError(ModelProviderFailureKind.UNAVAILABLE)

    events, receipts, deltas = [], [], []
    req = replace(_request(events, receipts), stream_sink=deltas.append)
    with pytest.raises(ModelProviderFailureError):
        asyncio.run(_model(Broken(), use_streaming=True, max_retries=2).step(req))
    assert deltas == ["已输出"]
    assert [x["phase"] for x in receipts] == ["reserved", "unknown"]
    assert events[0]["call_ids"] == [receipts[0]["call_id"]]


def test_untrusted_fields_never_become_observation_values():
    from Agent.runtime.model_provider import ModelCallMessage, ModelCallRequest, ModelToolSpec
    from Agent.runtime.model_provider.input_observation import ObservedAttempts, emit_input_observation
    events, receipts = [], []
    secret = "PRIVATE"
    req = replace(_request(events, receipts), model_history=(
        {"kind": secret, "continuation": secret, "results": [{"content": {"body": secret}}]},))
    call = ModelCallRequest(messages=(ModelCallMessage(role="assistant", content=secret,
        reasoning_content=secret),), tools=(ModelToolSpec(name=secret, description=secret,
        input_schema={"properties": {secret: {"default": secret}}}),), run_id=secret, thread_id=secret)
    accounting = ObservedAttempts(req.budget, 12)
    for _ in range(33):
        accounting.reserve()
    emit_input_observation(req, call, accounting, streaming=False, fallback=False)
    assert len(events[0]["call_ids"]) == 32 and events[0]["truncated"]
    assert secret not in json.dumps(events)
