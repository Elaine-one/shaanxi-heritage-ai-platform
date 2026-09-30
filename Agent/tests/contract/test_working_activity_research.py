from __future__ import annotations

from dataclasses import dataclass
from types import SimpleNamespace
from uuid import uuid4

import pytest
import json

from Agent.tools.research_records import (
    build_research_reader, capture_research_tool,
)
from Agent.tools.working_itinerary import build_edit_activity_tool
from Agent.api_v1.planning_routes import _candidate_payload
from Agent.core.contracts import ErrorCode, RevisionStatus, ToolDescriptor
from Agent.domain.plan_artifacts.plan import InMemoryPlanRepository, PlanRevision
from Agent.domain.itinerary.travel_planning import (
    CandidateItinerary, InformationStatus, ItineraryDay, ItineraryStop,
    ItineraryNarration, LocationPrecision, LocationRef, LocationSource, candidate_from_payload,
    candidate_to_payload, items_from_stops_and_blocks,
)
from Agent.domain.itinerary.travel_planning import ItineraryActivity, ItineraryRevision
from Agent.infrastructure.rendering.html_report_renderer import HtmlReportRenderer
from Agent.runtime.tools import AsyncTool, ToolCallRequest, ToolExecutor
from Agent.runtime.errors import HarnessRuntimeError
from Agent.infrastructure.persistence.research_store import MySqlThreadResearchStore


ACTOR = str(uuid4())
THREAD = str(uuid4())
RUN1 = str(uuid4())
RUN2 = str(uuid4())


class FakeResearchStore:
    def __init__(self):
        self.rows = []

    def record(self, **row):
        from datetime import datetime, timezone
        row["record_id"] = str(uuid4())
        row["queried_at"] = datetime.now(timezone.utc).isoformat()
        self.rows.append(row)
        return row["record_id"]

    def list_for_thread(self, *, thread_id, actor_user_id, limit=5, tool_name=None):
        if actor_user_id != ACTOR or thread_id != THREAD:
            from Agent.runtime.errors import HarnessRuntimeError
            from Agent.core.contracts import ErrorCode
            raise HarnessRuntimeError.from_error(code=ErrorCode.THREAD_FORBIDDEN,
                                                  message="无权读取该会话研究结果")
        rows = [r for r in self.rows if r["thread_id"] == thread_id]
        if tool_name:
            rows = [r for r in rows if r["tool_name"] == tool_name]
        return [{"record_id": r["record_id"], "run_id": r["run_id"],
                 "source": r["tool_name"], "queried_at": r["queried_at"],
                 "query": r["query"],
                 "result": r["result"]} for r in rows[-limit:]][::-1]

    def validate_ids(self, *, thread_id, actor_user_id, record_ids):
        rows = self.list_for_thread(thread_id=thread_id, actor_user_id=actor_user_id, limit=20)
        if not set(record_ids) <= {row["record_id"] for row in rows}:
            raise ValueError("unknown research record")


class FakePlanningStore:
    def get_by_thread(self, thread_id, actor_user_id):
        return SimpleNamespace(status=SimpleNamespace(value="candidate_ready"))


def _itinerary():
    origin = LocationRef(raw_text="西安", name="西安", longitude="108.9", latitude="34.2",
                         precision=LocationPrecision.EXACT, source=LocationSource.PROVIDER)
    stop = ItineraryStop(heritage_id="heritage-1", preference_priority="manual", location=LocationRef(
        raw_text="项目", name="项目", precision=LocationPrecision.TEXT_ONLY))
    return CandidateItinerary(itinerary_id=str(uuid4()), draft_id=str(uuid4()), origin=origin,
                              days=(ItineraryDay(1, items=items_from_stops_and_blocks(
                                  (stop,), (), id_seed="research-day-1")),
                                    ItineraryDay(2)))


@dataclass
class HarnessComposition:
    persistence: object


def _composition(*, prepared=False):
    plans = InMemoryPlanRepository()
    plan = plans.create_plan(str(uuid4()), THREAD, ACTOR)
    itinerary = _itinerary()
    if prepared:
        from dataclasses import replace
        itinerary = replace(itinerary, narration=ItineraryNarration(overview="旧版攻略叙述"))
    revision = PlanRevision(revision_id=str(uuid4()), plan_id=plan.plan_id,
                            thread_id=THREAD, payload=candidate_to_payload(itinerary),
                            created_by_user_id=ACTOR)
    plans.add_revision(revision, ACTOR)
    research = FakeResearchStore()
    persistence = SimpleNamespace(plan_store=plans, planning_store=FakePlanningStore(),
                                  research_store=research)
    return HarnessComposition(persistence), revision


@pytest.mark.asyncio
async def test_read_tool_result_persists_and_is_available_in_later_run_by_owner():
    composition, _ = _composition()
    resolver = lambda: composition

    async def query(place):
        return {"queried_at": "provider-time", "result": {"place": place, "hours": "verified"}}

    query_tool = AsyncTool(ToolDescriptor(name="lookup_travel_weather", description="read",
                                           input_schema={"type": "object", "properties": {"place": {"type": "string"}},
                                                         "required": ["place"]},
                                           timeout_seconds=3, idempotent=True), query)
    executor = ToolExecutor([capture_research_tool(query_tool, resolver),
                             build_research_reader(resolver)], default_timeout_seconds=3)
    result = await executor.execute_one(ToolCallRequest(tool_call_id="call-1",
                                                        name="lookup_travel_weather",
                                                        arguments={"place": "西安"}),
                                        actor_user_id=ACTOR, thread_id=THREAD, run_id=RUN1)
    assert result.ok and result.content["result"]["hours"] == "verified"
    assert result.content["research_record_status"]["status"] == "persisted"
    assert result.content["research_record_status"]["record_id"]
    later = await executor.execute_one(ToolCallRequest(tool_call_id="call-2",
                                                       name="read_thread_research",
                                                       arguments={"limit": 5}),
                                       actor_user_id=ACTOR, thread_id=THREAD, run_id=RUN2)
    record = later.content["records"][0]
    assert record["run_id"] == RUN1
    assert record["source"] == "lookup_travel_weather"
    assert record["queried_at"]
    assert record["query"] == {"place": "西安"}
    assert record["result"]["result"]["hours"] == "verified"
    with pytest.raises(HarnessRuntimeError) as err:
        await build_research_reader(resolver).func(
            limit=5, actor_user_id=str(uuid4()), thread_id=THREAD,
        )
    assert err.value.code is ErrorCode.THREAD_FORBIDDEN


@pytest.mark.asyncio
async def test_local_day_activity_edit_cas_preserves_other_day_and_heritage_stop():
    composition, original = _composition(prepared=True)
    tool = build_edit_activity_tool(lambda: composition)
    research_id = composition.persistence.research_store.record(
        thread_id=THREAD, actor_user_id=ACTOR, run_id=RUN1,
        tool_name="query_nearby", query={"place": "钟楼"},
        result={"items": [{"name": "本地餐馆"}]},
    )
    result = await tool.func(expected_revision_id=original.revision_id, day_index=1,
                             operation="add", kind="dining", title="本地餐馆",
                             location="钟楼附近", research_record_ids=[research_id],
                             actor_user_id=ACTOR,
                             thread_id=THREAD, is_cancelled=lambda: False)
    plan = composition.persistence.plan_store.list_plans_by_thread(THREAD, ACTOR)[0]
    updated_rev = composition.persistence.plan_store.get_revision(plan.candidate_revision_id, ACTOR)
    updated = candidate_from_payload(updated_rev.payload)
    assert result["revision_id"] == updated_rev.revision_id
    assert updated.days[0].items[-1].heritage_id is None
    assert updated.days[0].items[-1].kind == "dining"
    assert updated.days[0].items[-1].research_record_ids == (research_id,)
    assert updated.days[0].stops == _itinerary().days[0].stops
    assert updated.days[1] == candidate_from_payload(original.payload).days[1]
    assert updated.narration is None
    with pytest.raises(HarnessRuntimeError):
        from Agent.domain.plan_artifacts.report_workflow import require_prepared_report
        require_prepared_report(updated)
    assert composition.persistence.plan_store.get_revision(original.revision_id, ACTOR).status is RevisionStatus.DISCARDED
    with pytest.raises(HarnessRuntimeError) as err:
        await tool.func(expected_revision_id=original.revision_id, day_index=1,
                        operation="add", kind="rest", title="过期修改",
                        actor_user_id=ACTOR, thread_id=THREAD, is_cancelled=lambda: False)
    assert err.value.code is ErrorCode.PLAN_REVISION_CONFLICT


def test_snapshot_projection_exposes_general_activities():
    composition, revision = _composition()
    itinerary = _itinerary()
    from dataclasses import replace
    tea = ItineraryActivity(activity_id="tea-1", kind="dining", title="茶馆",
                            description="用户可选", location="街区")
    itinerary = replace(itinerary, days=(itinerary.days[0],
                                         replace(itinerary.days[1], items=(tea,))))
    payload = candidate_to_payload(itinerary)
    from Agent.domain.plan_artifacts.plan import PlanRevision
    candidate = candidate_from_payload(payload)
    candidate_plan = composition.persistence.plan_store.create_plan(str(uuid4()), THREAD, ACTOR)
    revision = PlanRevision(revision_id=str(uuid4()), plan_id=candidate_plan.plan_id,
                            thread_id=THREAD, payload=payload,
                            created_by_user_id=ACTOR)
    composition.persistence.plan_store.add_revision(revision, ACTOR)
    candidate_plan = composition.persistence.plan_store.get_plan(candidate_plan.plan_id, ACTOR)
    draft = SimpleNamespace(draft_id=str(uuid4()), thread_id=THREAD,
                            status=SimpleNamespace(value="candidate_ready"))
    projected = _candidate_payload(draft, candidate_plan, revision, candidate)
    assert projected.days[1].items[0].title == "茶馆"
    assert projected.days[1].items[0].heritage_id is None


def test_payload_v9_roundtrip_keeps_general_activity_and_rejects_old_dev_shape():
    itinerary = _itinerary()
    from dataclasses import replace
    rest = ItineraryActivity(activity_id="activity-1", kind="rest", title="休息",
                             description="可选", location="附近")
    itinerary = replace(itinerary, days=(itinerary.days[0],
                                         replace(itinerary.days[1], items=(rest,))))
    payload = candidate_to_payload(itinerary)
    restored = candidate_from_payload(payload)
    assert restored.days[1].items[0].title == "休息"
    old = dict(payload, version=8)
    with pytest.raises(HarnessRuntimeError, match="版本不合法"):
        candidate_from_payload(old)


def test_final_html_report_includes_general_activities_and_escapes_text():
    itinerary = _itinerary()
    day = itinerary.days[0]
    from dataclasses import replace
    itinerary = replace(itinerary, days=(replace(day, items=day.items + (ItineraryActivity(
        activity_id="restaurant-1", kind="dining", title="<餐馆>",
        description="待核实", location="街口",
    ),)), itinerary.days[1]))
    revision = ItineraryRevision(revision_id="revision-1", itinerary_id=itinerary.itinerary_id,
                                  itinerary=itinerary, status=RevisionStatus.COMMITTED)
    html = HtmlReportRenderer().render(revision).content
    assert "&lt;餐馆&gt;" in html
    assert "待核实" in html and "街口" in html


@pytest.mark.asyncio
async def test_capture_store_failure_keeps_live_result_and_reports_not_persisted():
    composition, _ = _composition()

    class FailingResearchStore:
        def record(self, **kwargs): raise RuntimeError("private db error")

    composition.persistence.research_store = FailingResearchStore()

    async def query(place): return {"value": place}
    tool = AsyncTool(ToolDescriptor(name="query_nearby", description="read",
                                    input_schema={"type": "object", "properties": {"place": {"type": "string"}}},
                                    timeout_seconds=3, idempotent=True), query)
    executor = ToolExecutor([capture_research_tool(tool, lambda: composition)], default_timeout_seconds=3)
    result = await executor.execute_one(ToolCallRequest(tool_call_id="read-1", name="query_nearby",
                                                        arguments={"place": "大雁塔"}),
                                        actor_user_id=ACTOR, thread_id=THREAD, run_id=RUN1)
    assert result.ok
    assert result.content["value"] == "大雁塔"
    assert result.content["research_record_status"] == {
        "status": "not_persisted", "reason": "research_store_unavailable",
    }
    assert "private db error" not in repr(result.content)


class ResearchFakePool:
    def __init__(self):
        self.rows = []

    def transaction(self):
        return ResearchFakeCursor(self)

    def connection(self):
        return ResearchFakeConnection(self)


class ResearchFakeConnection:
    def __init__(self, pool): self.pool, self.cursor_obj = pool, ResearchFakeCursor(pool)
    def __enter__(self): return self
    def __exit__(self, *args): return False
    def cursor(self): return self.cursor_obj


class ResearchFakeCursor:
    def __init__(self, pool): self.pool, self.result = pool, None
    def __enter__(self): return self
    def __exit__(self, *args): return False
    def __enter__(self): return self
    def __exit__(self, *args): return False
    def execute(self, sql, params=()):
        normalized = " ".join(sql.split()).lower()
        if normalized.startswith("select user_id from threads"):
            self.result = (ACTOR,)
        elif normalized.startswith("insert into thread_research_records"):
            self.pool.rows.append(tuple(params))
        elif normalized.startswith("select count(*) from thread_research_records"):
            wanted = set(params[2:])
            count = sum(1 for row in self.pool.rows if row[0] in wanted
                        and row[1] == params[0] and row[2] == params[1])
            self.result = (count,)
        elif normalized.startswith("select record_id, run_id, tool_name"):
            rows = [row for row in self.pool.rows
                    if row[1] == params[0] and row[2] == params[1]
                    and (len(params) == 4 and row[4] == params[2] or len(params) == 3)]
            rows.sort(key=lambda row: (row[5], row[0]), reverse=True)
            self.result = [(row[0], row[3], row[4], row[5], row[6], row[7]) for row in rows[:params[-1]]]
        else:
            raise AssertionError(sql)
    def fetchone(self): return self.result
    def fetchall(self): return self.result


def test_mysql_research_store_owner_scope_time_source_and_selected_record_validation():
    store = MySqlThreadResearchStore(ResearchFakePool())
    record_id = store.record(thread_id=THREAD, actor_user_id=ACTOR, run_id=RUN1,
                             tool_name="query_nearby", query={"place": "回民街"},
                             result={"items": [{"name": "小吃"}]})
    rows = store.list_for_thread(thread_id=THREAD, actor_user_id=ACTOR, limit=5)
    assert rows[0]["record_id"] == record_id
    assert rows[0]["source"] == "query_nearby"
    assert rows[0]["queried_at"]
    assert rows[0]["query"] == {"place": "回民街"}
    assert rows[0]["result"]["items"][0]["name"] == "小吃"
    store.validate_ids(thread_id=THREAD, actor_user_id=ACTOR, record_ids=(record_id,))
    with pytest.raises(HarnessRuntimeError) as err:
        store.list_for_thread(thread_id=THREAD, actor_user_id=str(uuid4()), limit=5)
    assert err.value.code is ErrorCode.THREAD_FORBIDDEN
