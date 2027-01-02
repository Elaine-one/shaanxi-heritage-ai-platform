"""Responses 的完成信号必须先于工具授权，且不得吞掉用量。"""
import json

import httpx
import pytest

from Agent.core.contracts import ContextOutput, EventType, InMemoryRuntimeEventStore, for_testing
from Agent.runtime import ControlledLoop, ModelRequest, RuntimeEventProjector, ToolExecutor
from Agent.runtime.model_provider import build_canonical_production_model
from Agent.runtime.models.model_accounting import ModelBudget
from Agent.runtime.tooling.tool_catalog import StaticToolCatalog
from Agent.tests.contract._runtime_fakes import make_tool
from Agent.tests.contract.runtime.test_thinking_controls import environment

pytestmark = pytest.mark.asyncio


def _reply(status="completed", item="completed", reason=None, *, mixed=False, args="{}"):
    call = dict(type="function_call", call_id="a", name="mark", arguments=args)
    if item is not None:
        call["status"] = item
    body = dict(output=[call], usage=dict(input_tokens=15, output_tokens=5, total_tokens=20))
    if status is not None:
        body["status"] = status
    if reason:
        body["incomplete_details"] = {"reason": reason}
    if mixed:
        body["output"].insert(0, dict(call, call_id="b", status="completed"))
    return body


async def _exercise(stream, body, event=None, *, report=False):
    sent, entered, receipts = [], [], []

    async def mark(**kwargs):
        entered.append(True)
        return {"ok": True}

    def handle(request):
        data = body if not sent else dict(status="completed", usage=_reply()["usage"], output=[
            dict(type="message", content=[dict(type="output_text", text="end")])])
        kind = (event if not sent else None) or "response." + data.get("status", "completed")
        sent.append(data)
        if stream:
            frame = json.dumps(dict(type=kind, response=data))
            return httpx.Response(200, text=f"data: {frame}\n\n",
                                  headers={"content-type": "text/event-stream"})
        return httpx.Response(200, json=data)

    tool = make_tool("mark", mark, input_schema={"type": "object", "properties": {}})
    env = environment("", stream)
    env.update(LLM_BASE_URL="https://fixture.invalid/v1/responses", LLM_MAX_RETRIES="1",
               AGENT_OBSERVE_MODEL_INPUT="1")
    limits = for_testing().model_copy(update={"model_token_budget": 120000, "max_model_steps": 3})
    store = InMemoryRuntimeEventStore()
    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
        model = build_canonical_production_model(
            env, limits=limits, client=client, tool_catalog=StaticToolCatalog([tool.descriptor]))
        try:
            if report:
                response = await model.step(ModelRequest(
                    run_id="r", thread_id="t", user_input="report", task_key="report",
                    budget=ModelBudget(100000, 100, receipts.append)))
                return response, receipts
            result = await ControlledLoop(
                model=model, executor=ToolExecutor([tool], 10), projector=RuntimeEventProjector(store),
                limits=limits, is_cancelled=lambda: False).run(
                    run_id="r", thread_id="t", user_input="mark",
                    context=ContextOutput(thread_id="t", sections=[], total_tokens=0))
        finally:
            await model.aclose()
    events = list(store.list_events("r", 0))
    receipts = [e.payload for e in events if e.type == EventType.MODEL_USAGE]
    ids = [i for e in events if e.type == EventType.CONTEXT_STATUS
           and e.payload.get("scope") == "model_input" for i in e.payload["call_ids"]]
    return dict(sent=sent, entered=len(entered), terminal=result.status.value,
                failed=result.error is not None, tokens=result.total_tokens,
                phases=[r["phase"] for r in receipts],
                linked=ids == [r["call_id"] for r in receipts if r["phase"] == "reserved"],
                events=[e.type.value for e in events])


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("status,item", [("completed", "completed"), ("completed", None),
                                         (None, None), (None, "completed")])
async def test_completed_or_omitted(stream, status, item):
    r = await _exercise(stream, _reply(status, item))
    assert r["entered"] == 1 and not r["failed"]
    assert r["tokens"] == 40 and r["linked"]


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("body", [
    _reply("incomplete", "completed", "max_output_tokens"),
    _reply("incomplete", "incomplete", "max_output_tokens", args="{"),
    _reply("incomplete", None, "content_filter"),
    _reply("incomplete", "completed", "safety"),
    _reply("incomplete", None, "unknown"),
    _reply("incomplete", None),
    _reply(item="in_progress"),
    _reply(item="incomplete", mixed=True),
    _reply(item="unknown"),
    _reply(reason="max_output_tokens"),
    dict(_reply(), error={"code": "conflict"}),
])
async def test_no_partial_dispatch_or_retry(stream, body):
    r = await _exercise(stream, body)
    assert r["entered"] == 0 and r["failed"] and len(r["sent"]) == 1
    assert r["phases"] == ["reserved", "settled"] and r["linked"] and r["tokens"] == 20


@pytest.mark.parametrize("event,status", [
    ("response.incomplete", None), ("response.incomplete", "completed"),
    ("response.completed", "incomplete"), ("response.completed", "cancelled")])
async def test_terminal_frame_must_agree(event, status):
    r = await _exercise(True, _reply(status), event)
    assert r["entered"] == 0 and r["failed"] and r["tokens"] == 20


@pytest.mark.parametrize("event,status", [
    ("response.completed", "failed"), ("response.failed", "completed")])
async def test_conflicting_failure_must_not_launch_transient_retry(event, status):
    body = dict(_reply(status), error={"code": "server_error"})
    r = await _exercise(True, body, event)
    assert r["entered"] == 0 and r["failed"] and len(r["sent"]) == 1
    assert r["phases"] == ["reserved", "settled"]


@pytest.mark.parametrize("stream", [False, True])
async def test_report_truncation_reaches_existing_recovery_without_callable_args(stream):
    body = _reply("incomplete", "incomplete", "max_output_tokens", args="{")
    response, receipts = await _exercise(stream, body, report=True)
    assert response.finish_reason == "length" and not response.tool_calls
    assert [r["phase"] for r in receipts] == ["reserved", "settled"]
