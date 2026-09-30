"""Report-stage conversation retrieval stays owner scoped and pageable."""
import asyncio
from types import SimpleNamespace
import pytest
from Agent.tools.report_context import report_context, report_context_text
from Agent.runtime import HarnessRuntimeError


def fixture_context(owner="u"):
    messages = [SimpleNamespace(sequence=i, role=SimpleNamespace(value="user"),
        content="不要爬山" if i == 1 else f"讨论{i}") for i in range(1, 45)]
    composition = SimpleNamespace(deps=SimpleNamespace(
        thread_repo=SimpleNamespace(get=lambda _: SimpleNamespace(user_id=owner)),
        transcript_repo=SimpleNamespace(list_messages=lambda _: messages)),
        persistence=SimpleNamespace())
    return report_context(lambda: composition, thread_id="t", actor_user_id="u")


def test_recent_context_and_older_constraints_are_retrievable():
    reader, tools = fixture_context()
    page = asyncio.run(reader())
    assert len(page["messages"]) == 40 and page["next_before_sequence"] == 5
    older = asyncio.run(tools[0].func(before_sequence=5))
    assert older["messages"][0]["content"] == "不要爬山"
    assert older["next_before_sequence"] is None
    assert "讨论44" in asyncio.run(report_context_text(reader))


def test_report_cannot_read_another_owners_conversation():
    reader, _ = fixture_context(owner="another")
    with pytest.raises(HarnessRuntimeError):
        asyncio.run(reader())


def test_guide_model_receives_discussion_and_retrieval_tool(monkeypatch):
    import json
    import Agent.orchestration.guide_builder as module
    from Agent.tests.contract.test_return_planning import base
    itinerary = base()
    reader, tools = fixture_context()
    seen = []
    async def complete(**kwargs):
        seen.append(kwargs)
        return json.dumps({"overview": "遵照讨论", "days": [
            {"day_index": day.day_index, "title": "每日安排", "note": "遵照工作稿"}
            for day in itinerary.days]})
    monkeypatch.setattr(module, "complete_model_stage", complete)
    result = asyncio.run(module.GuideBuilder(model=None,
        limits=SimpleNamespace(tool_timeout_seconds=10)).build(
        itinerary, requirements=None, run_id="r", thread_id="t", actor_user_id="u",
        emit=lambda *a: None, is_cancelled=lambda: False,
        conversation_context=asyncio.run(report_context_text(reader)), context_tools=tools))
    assert result.overview == "遵照讨论"
    assert "讨论44" in seen[0]["prompt"]
    assert "read_report_conversation" in [t.descriptor.name for t in seen[0]["tools"]]
