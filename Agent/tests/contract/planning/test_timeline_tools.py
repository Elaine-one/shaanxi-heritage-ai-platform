import json
from uuid import uuid4

import pytest

from Agent.runtime.loop.agent_kernel.edit_ledger import reduce_round_receipts
from Agent.runtime.tooling.tool_names import EDIT_TOOL_NAMES
from Agent.runtime.tooling.tools import ToolCallRequest, ToolExecutor
from Agent.tests.contract.planning.test_working_draft import (
    ACTOR, THREAD, RUN, composition, submit, read_view, _draft_copy, transport,
)
from Agent.tools.timeline import build_preview_tool
from Agent.tools.working_draft import build_read_working_draft_tool, build_edit_working_draft_tools


@pytest.fixture
def call(composition):
    def resolver():
        return composition
    executor = ToolExecutor([build_preview_tool(resolver), build_read_working_draft_tool(resolver),
                             *build_edit_working_draft_tools(resolver)], default_timeout_seconds=3)
    receipts = {}

    async def execute(name, *, run_id=RUN, extra=None, **arguments):
        nonlocal receipts
        request = ToolCallRequest(str(uuid4()), name=name, arguments=arguments)
        result = await executor.execute_one(
            request, actor_user_id=ACTOR, thread_id=THREAD, run_id=run_id,
            is_cancelled=lambda: False,
            execution_context={"_working_receipts": receipts, **(extra or {})})
        receipts = json.loads(json.dumps(reduce_round_receipts(
            receipts, [request], [result], rejected_ids=set(), edit_tools=EDIT_TOOL_NAMES,
            planning_tools=frozenset(), read_tool="read_working_draft")))
        return result
    return execute


@pytest.mark.asyncio
async def test_uniform_buffer_includes_fixed_last_slot_and_separates_unused_time(call):
    slots = [{"at": "09:16", "minutes": 13}, {"minutes": 16}, {"minutes": 7},
             {"minutes": 19}, {"minutes": 11}, {"at": "10:35", "minutes": 15}]
    conflict = await call("preview_timeline", slots=slots, min_gap=3)
    assert conflict.content["conflict"]["shortfall_minutes"] == 2
    slots[0]["at"] = "09:11"
    slots[2]["minutes"] = 9
    result = await call("preview_timeline", slots=slots, min_gap=3)
    last = result.content["timeline"][-1]
    assert (last["gap_minutes"], last["required_gap"], last["free_minutes"]) == (4, 3, 1)
    slots[1]["gap_before"] = 5
    assert not (await call("preview_timeline", slots=slots, min_gap=3)).content["feasible"]


@pytest.mark.asyncio
async def test_independent_preview_has_no_save_handle(call):
    result = await call("preview_timeline", slots=[
        {"at": "09:45", "minutes": 15}, {"gap_before": 3, "minutes": 20, "finish_by": "10:25"}])
    assert result.ok and "proposal_id" not in result.content
    assert result.content["timeline"][1]["latest"] == "10:05"
    for row in [{"at": "24:00", "minutes": 1}, {"earliest": "09:30"},
                {"minutes": 5}, {"at": "09:00", "minutes": 5, "finish_by": "25:00"}]:
        assert not (await call("preview_timeline", slots=[row])).ok


async def seed(composition):
    saved = await submit(composition, operation="replace_days", days=[{
        "day_index": 1, "items": [
            {"kind": "rest", "title": title, "start_time": t, "duration_minutes": 10}
            for title, t in zip(["甲", "乙", "丙"], ["09:00", "09:20", "09:50"])]}])
    assert saved.ok
    return saved.content["working_revision_id"]


SLOTS = [{"minutes": 23}, {"flex": True, "gap_before": 2}, {}]


@pytest.mark.asyncio
async def test_select_one_of_two_previews_preserve_everything_else(call, composition):
    old = await seed(composition)
    assert not (await call("preview_timeline", day_index=1, slots=SLOTS)).ok
    before = (await call("read_working_draft")).content
    assert not (await call("preview_timeline", day_index=1, slots=SLOTS,
                           extra={"_allowed_tool_names": ["preview_timeline"]})).ok
    blocked = await call("preview_timeline", day_index=1, slots=[{"minutes": 23}, {}, {}])
    assert blocked.ok and blocked.content["conflict"]["shortfall_minutes"] == 3
    assert "proposal_id" not in blocked.content
    first = await call("preview_timeline", day_index=1, slots=SLOTS)
    second = await call("preview_timeline", day_index=1, slots=[{}, {"at": "09:30"}, {}])
    assert first.ok and second.ok
    key = first.content["proposal_id"]
    assert (await read_view(composition)).content["working_revision_id"] == old
    assert not (await call("apply_timeline", proposal_id=key, run_id="other")).ok
    assert not (await call("apply_timeline", proposal_id=key,
                           extra={"report_action": {"purpose": "攻略"}})).ok
    saved = await call("apply_timeline", proposal_id=key)
    assert saved.ok, saved
    assert saved.content["working_revision_id"] != old
    expected = before["days"]
    expected[0]["items"][0]["duration_minutes"] = 23
    expected[0]["items"][1]["start_time"] = "09:25"
    assert not (await call("apply_timeline", proposal_id=second.content["proposal_id"])).ok
    assert not (await call("apply_timeline", proposal_id=key)).ok
    after = (await read_view(composition)).content
    assert after["working_revision_id"] == saved.content["working_revision_id"]
    assert after["days"] == expected


@pytest.mark.asyncio
async def test_version_change_or_forgery_never_writes(call, composition):
    old = await seed(composition)
    await call("read_working_draft")
    result = await call("preview_timeline", day_index=1, slots=SLOTS)
    key = result.content["proposal_id"]
    store = composition.persistence.planning_store
    store.draft = _draft_copy(store.draft)
    assert not (await call("apply_timeline", proposal_id=key)).ok
    assert not (await call("apply_timeline", proposal_id="0" * 16)).ok
    assert not (await call("apply_timeline", proposal_id=key, slots=SLOTS)).ok
    assert (await read_view(composition)).content["working_revision_id"] == old


@pytest.mark.asyncio
async def test_route_estimate_is_never_persisted_as_duration_and_must_survive_commit(call, composition):
    store = composition.persistence.research_store
    key = store.record(thread_id=THREAD, actor_user_id=ACTOR, run_id=RUN,
        tool_name="lookup_travel_route",
        query={"origin": "西安", "destination": "华阴", "transport_mode": "self_driving"},
        result={"result": {"capability": {"state": "available"},
                           "duration_minutes": 65, "distance_km": 120}})
    saved = await submit(composition, operation="replace_days", days=[{
        "day_index": 1, "items": [
            transport(start_time="15:45", route_record_id=key, observation_ids=[key]),
            {"kind": "dining", "title": "晚餐", "start_time": "16:50", "duration_minutes": 20}]}])
    assert saved.ok
    await call("read_working_draft")
    slots = [{"at": "16:00"}, {"flex": True, "gap_before": 10}]
    result = await call("preview_timeline", day_index=1, slots=slots)
    assert result.ok, result
    assert result.content["timeline"][1]["start"] == "17:15"
    assert "估算" in result.content["timeline"][0]["basis"]
    key_id = result.content["proposal_id"]
    assert not (await call("preview_timeline", day_index=1, slots=[{"minutes": 64}, {}])).ok
    record = store.rows[key]
    record["result"]["result"]["duration_minutes"] = 64
    denied = await call("apply_timeline", proposal_id=key_id)
    assert not denied.ok and denied.details["kind"] == "timeline_route_changed"
    assert (await read_view(composition)).content["working_revision_id"] == saved.content["working_revision_id"]
    record["result"]["result"]["duration_minutes"] = 65
    assert (await call("apply_timeline", proposal_id=key_id)).ok
    items = (await read_view(composition)).content["days"][0]["items"]
    assert items[0]["route_record_id"] == key and items[0]["duration_minutes"] is None
    assert items[1]["start_time"] == "17:15"
    await call("read_working_draft")
    record["queried_at"] = "2001-01-01T00:00:00+00:00"
    assert not (await call("preview_timeline", day_index=1, slots=slots)).ok


@pytest.mark.asyncio
async def test_only_recent_distinct_proposals_survive_and_noop_has_no_handle(call, composition):
    await seed(composition)
    await call("read_working_draft")
    unchanged = await call("preview_timeline", day_index=1, slots=[{}, {}, {}])
    assert unchanged.ok and "proposal_id" not in unchanged.content
    keys = []
    for i in range(1, 10):
        result = await call("preview_timeline", day_index=1, slots=[{"at": f"09:0{i}"}, {}, {}])
        keys.append(result.content["proposal_id"])
    assert not (await call("apply_timeline", proposal_id=keys[0])).ok
    assert (await call("apply_timeline", proposal_id=keys[1])).ok
