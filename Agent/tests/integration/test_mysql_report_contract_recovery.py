"""C71 D1/D2 vertical: typed action -> real tools/domain/MySQL -> report review/save.

The model and the provider payloads are controlled (offline, no real tokens):
- ``query_heritage`` is the real tool implementation with a read-only test reader;
- ``lookup_travel_weather`` is a labelled test provider wrapped by the real
  research-capture path (the same persistence/owner/projection chain);
- edit/report/review/domain validation/persistence are production code.
"""
from __future__ import annotations

import asyncio
from contextlib import contextmanager
import json
import os
import time
from uuid import uuid4

from fastapi.testclient import TestClient
import pytest

from Agent.api_v1 import create_app
from Agent.bootstrap.composition import build_canonical_persistent_composition
from Agent.core.contracts import RevisionStatus, ToolDescriptor, new_plan_id, new_revision_id
from Agent.domain.itinerary.activity_plan import ActivityPlan
from Agent.domain.plan_artifacts.plan import PlanRevision
from Agent.domain.itinerary.travel_planning import (
    HeritageProjectLocation, HeritageProjectProfile,
)
from Agent.domain.planning_draft.planning import (
    FavoritePreference, PlanningDraft, PlanningDraftStatus, PlanningRequirements,
)
from Agent.runtime import ModelResponse, StaticToolCatalog, ToolExecutor
from Agent.runtime.model import ToolCallRequest
from Agent.runtime.tools import AsyncTool
from Agent.tools.heritage_tools import build_query_heritage_tool
from Agent.tools.report_preparation import build_report_task_tool, build_report_tool
from Agent.tools.research_records import (
    build_research_reader, capture_research_tool,
)
from Agent.tools.working_draft import (
    build_edit_working_draft_tool, build_read_working_draft_tool,
)
from Agent.tests.api._identity_stub import SessionIdentityProviderStub
from conftest import requires_mysql

pytestmark = [pytest.mark.integration, requires_mysql]

NOW = "2026-10-24T00:00:00+00:00"

LIMITS = {
    "AGENT_RUN_MAX_MODEL_STEPS": "20",
    "AGENT_RUN_MAX_TOOL_ROUNDS": "20",
    "AGENT_RUN_MAX_PLANNING_TOOL_ROUNDS": "30",
    "AGENT_RUN_WALL_CLOCK_SECONDS": "300",
    "AGENT_RUN_TOKEN_BUDGET": "128000",
    "AGENT_RUN_TOOL_TIMEOUT_SECONDS": "30",
    "AGENT_RUN_TOOL_RETRY_LIMIT": "2",
    "AGENT_RUN_TOOL_RETRY_BACKOFF_SECONDS": "1",
    "AGENT_RUN_EVENT_RETENTION_SECONDS": "3600",
}

HERITAGE = {
    "heritage-2": HeritageProjectProfile(
        heritage_id="heritage-2", name="宝鸡民间社火博物馆",
        category="传统戏剧", region="陕西省宝鸡市",
        introduction="社火脸谱与社火表演的展示场所。",
        features="脸谱谱式与色彩。"),
    "heritage-19": HeritageProjectProfile(
        heritage_id="heritage-19", name="凤翔木版年画传习场所",
        category="传统美术", region="陕西省宝鸡市凤翔区",
        introduction="凤翔木版年画的传习与展示场所。",
        features="木版套色与手工雕版。"),
}

CORE_REQUIREMENTS = [
    {"statement": "从西安市出发，往返共 7 天", "kind": "other"},
    {"statement": "第 1 天到宝鸡", "kind": "visit"},
    {"statement": "第 6 天从宝鸡返回西安", "kind": "return"},
    {"statement": "第 7 天在家休息，不安排外出", "kind": "other"},
]


class HeritageReader:
    async def query_profiles(self, spec):
        rows = list(HERITAGE.values())
        if spec.heritage_id:
            rows = [row for row in rows if row.heritage_id == spec.heritage_id]
        if spec.name_contains:
            rows = [row for row in rows if spec.name_contains in row.name]
        if spec.category:
            rows = [row for row in rows if spec.category in row.category]
        if spec.region:
            rows = [row for row in rows if spec.region in row.region]
        return tuple(rows[:spec.limit])

    async def query_locations(self, spec):
        return tuple(
            HeritageProjectLocation(heritage_id=row.heritage_id, name=row.name,
                                    category=row.category, region=row.region)
            for row in await self.query_profiles(spec))


def _weather_tool():
    async def weather(place, date_start=None, date_end=None):
        return {"place": place, "date_start": date_start, "date_end": date_end,
                "summary": "晴", "temperature_c": 18,
                "provider": "controlled-test-provider"}

    return AsyncTool(ToolDescriptor(
        name="lookup_travel_weather", description="查询指定地点天气（测试供应方）",
        input_schema={"type": "object", "properties": {
            "place": {"type": "string"},
            "date_start": {"type": "string", "format": "date"},
            "date_end": {"type": "string", "format": "date"},
        }, "required": ["place"]},
        timeout_seconds=3, idempotent=True), weather)


def build(model, actor):
    holder = []
    resolver = lambda: holder[0]
    reader = HeritageReader()
    tools = [
        build_read_working_draft_tool(resolver),
        build_edit_working_draft_tool(resolver),
        build_report_task_tool(resolver),
        build_report_tool(resolver),
        capture_research_tool(build_query_heritage_tool(lambda: reader), resolver),
        capture_research_tool(_weather_tool(), resolver),
        build_research_reader(resolver),
    ]
    identity = SessionIdentityProviderStub()
    identity.add_user(actor)
    composition = build_canonical_persistent_composition(
        env={**os.environ, **LIMITS}, model=model,
        executor=ToolExecutor(tools, default_timeout_seconds=10),
        tool_catalog=StaticToolCatalog([tool.descriptor for tool in tools]),
        identity_provider=identity)
    holder.append(composition)
    return composition


def _cleanup(composition, thread_ids):
    with composition.persistence.pool.transaction() as cursor:
        for thread_id in thread_ids:
            from Agent.tests.fixtures.archive_cleanup import clear_fixture_archives
            clear_fixture_archives(cursor, thread_id=thread_id)
            for table in ("report_operations", "artifacts", "plan_revisions", "plans",
                          "planning_drafts", "thread_research_records", "runtime_events",
                          "transcript_messages", "recovery_checkpoints", "runs", "threads"):
                cursor.execute(f"DELETE FROM {table} WHERE thread_id=%s", (thread_id,))


@contextmanager
def workspace(model):
    actor = "c71-contract-" + uuid4().hex
    composition = build(model, actor)
    thread_ids = []
    try:
        with TestClient(create_app(composition.deps)) as client:
            yield client, composition, thread_ids, SessionIdentityProviderStub.headers(actor), actor
    finally:
        _cleanup(composition, thread_ids)
        asyncio.run(composition.aclose())


def create_thread_and_draft(client, composition, headers, actor, *, favorites=True):
    response = client.post("/api/v1/threads", headers=headers)
    assert response.status_code == 201, response.text
    thread_id = response.json()["thread_id"]
    requirements = (PlanningRequirements()
        .with_update("departure_location", "西安市", "user_input")
        .with_update("travel_days", 7, "user_input")
        .with_update("plan_date", "2026-10-25", "user_input")
        .with_update("special_requests",
                     "第1天到宝鸡，第6天返回西安，第7天在家休息；先做意向攻略", "user_input"))
    favorite = (FavoritePreference(
        heritage_id="heritage-2", name="宝鸡民间社火博物馆", category="传统戏剧",
        region="陕西", image_ref=None, priority="favorites", position=0),) if favorites else ()
    draft = PlanningDraft(
        draft_id=str(uuid4()), thread_id=thread_id, actor_user_id=actor,
        status=PlanningDraftStatus.COLLECTING, requirements=requirements,
        manual_preferences=(), favorite_preferences=favorite, version=1,
        created_at=NOW, updated_at=NOW)
    composition.persistence.planning_store.create_or_get(draft, actor)
    return thread_id


def run_and_wait(client, headers, thread_id, user_input, *, report_action=None,
                 composition=None):
    body = {"user_input": user_input}
    if report_action is not None:
        body["report_action"] = report_action
    response = client.post(f"/api/v1/threads/{thread_id}/runs", headers=headers, json=body)
    assert response.status_code == 201, response.text
    run_id = response.json()["run_id"]
    deadline = time.monotonic() + 20
    while True:
        snapshot = client.get(f"/api/v1/runs/{run_id}", headers=headers).json()
        if snapshot["status"] in {"completed", "failed", "cancelled"}:
            break
        assert time.monotonic() < deadline, snapshot
        time.sleep(0.02)
    if snapshot["status"] != "completed" and composition is not None:
        with composition.persistence.pool.transaction() as cursor:
            cursor.execute("SELECT status,error_code,error_message FROM runs WHERE run_id=%s",
                           (run_id,))
            row = cursor.fetchone()
            cursor.execute("SELECT type,payload FROM runtime_events WHERE run_id=%s "
                           "ORDER BY event_id DESC LIMIT 8", (run_id,))
            events = cursor.fetchall()
            cursor.execute("SELECT plan_id,working_revision_id,latest_report_id "
                           "FROM plans WHERE thread_id=%s", (thread_id,))
            plans = cursor.fetchall()
            cursor.execute("SELECT version,status FROM planning_drafts "
                           "WHERE thread_id=%s", (thread_id,))
            drafts = cursor.fetchall()
            cursor.execute("SELECT operation_id,source_revision_id,requirements_version,"
                           "status,goal_state FROM report_operations WHERE thread_id=%s "
                           "ORDER BY created_at DESC LIMIT 3", (thread_id,))
            operations = cursor.fetchall()
        raise AssertionError((snapshot, row, events, plans, drafts, operations))
    assert snapshot["status"] == "completed", snapshot
    return run_id


def _seed_working_plan(composition, actor, thread_id, *, version=1):
    """报告激活要求非空工作稿；测试必须先形成候选，再走 typed action。"""
    plan = composition.persistence.plan_store.create_plan(
        new_plan_id(), thread_id, actor)
    days = _days()
    for day in days:
        for item in day["items"]:
            item.setdefault("activity_id", f"seed-{uuid4()}")
            item.setdefault("provenance", {"source": "model"})
    itinerary = ActivityPlan.from_payload({
        "schema_version": 10, "requirements_version": version,
        "requested_days": max(day["day_index"] for day in days),
        "departure": _place("西安市"),
        "days": days,
    })
    revision = PlanRevision(
        revision_id=new_revision_id(), plan_id=plan.plan_id,
        thread_id=thread_id, based_on_revision_id=None,
        status=RevisionStatus.WORKING, payload=itinerary.to_payload(),
        created_by_user_id=actor,
    )
    composition.persistence.plan_store.append_working_revision(
        revision, actor, expected_revision_id=None,
        expected_requirements_version=version,
    )
    return revision


def _record_places(composition, actor, thread_id, run_id):
    """受控地点归属夹具：provider 事实按 thread/owner 写入研究 owner。"""
    for name, region in (("西安市", "陕西省西安市"), ("宝鸡市", "陕西省宝鸡市")):
        composition.persistence.research_store.record(
            thread_id=thread_id, actor_user_id=actor, run_id=run_id,
            tool_name="lookup_travel_location",
            query={"place": name, "source": "controlled_test_fixture"},
            result={"queried_at": NOW, "result": {
                "location": {"raw_text": name, "name": name,
                             "admin_region": region, "source": "provider",
                             "precision": "exact"},
                "candidates": [],
                "capability": {"state": "available", "provider": "controlled-test"}}})


def _place(name):
    return {"place_id": name, "name": name}


def _transport(origin, destination):
    return {"kind": "transport", "title": f"{origin}至{destination}",
            "origin": _place(origin), "destination": _place(destination), "mode": "rail"}


def _heritage(heritage_id, title, place, observation_ids=None):
    item = {"kind": "heritage", "title": title, "heritage_id": heritage_id,
            "place": _place(place)}
    if observation_ids:
        item["observation_ids"] = list(observation_ids)
    return item


def _days(heritage_19_records=None, weather_record=None, day2_title="宝鸡机动休息"):
    days = [
        {"day_index": 1, "items": [
            _transport("西安市", "宝鸡市"),
            _heritage("heritage-2", "宝鸡民间社火博物馆", "宝鸡市"),
            _heritage("heritage-19", "凤翔木版年画传习场所", "宝鸡市",
                      heritage_19_records),
        ]},
        {"day_index": 2, "items": [
            {"kind": "rest", "title": day2_title},
            {"kind": "optional", "title": "天气机动安排", "place": _place("宝鸡市"),
             "description": "按实际天气调整户外安排。",
             **({"observation_ids": list(weather_record)} if weather_record else {})},
        ]},
        {"day_index": 3, "items": [{"kind": "rest", "title": "机动休息"}]},
        {"day_index": 4, "items": [{"kind": "rest", "title": "机动休息"}]},
        {"day_index": 5, "items": [{"kind": "rest", "title": "机动休息"}]},
        {"day_index": 6, "items": [_transport("宝鸡市", "西安市")]},
        {"day_index": 7, "items": [{"kind": "rest", "title": "在家休息"}]},
    ]
    return days


def _activity(days, day_index, title_prefix):
    for day in days:
        if day["day_index"] != day_index:
            continue
        for item in day["items"]:
            if item["title"].startswith(title_prefix):
                return item["activity_id"]
    raise AssertionError((day_index, title_prefix, days))


def _bindings(days):
    return [
        {"core_index": 0, "activity_ids": [
            _activity(days, 1, "西安市至宝鸡市"), _activity(days, 6, "宝鸡市至西安市")]},
        {"core_index": 1, "activity_ids": [
            _activity(days, 1, "宝鸡民间社火博物馆"),
            _activity(days, 1, "凤翔木版年画传习场所")]},
        {"core_index": 2, "activity_ids": [_activity(days, 6, "宝鸡市至西安市")]},
        {"core_index": 3, "activity_ids": [_activity(days, 7, "在家休息")]},
    ]


def _notes(title, days, heritage_record=None):
    heritage_19 = _activity(days, 1, "凤翔木版年画传习场所")
    heritage_2 = _activity(days, 1, "宝鸡民间社火博物馆")
    weather = _activity(days, 2, "天气机动安排")
    evidence = []
    if heritage_record:
        evidence.append({"core_index": 1, "activity_id": heritage_19,
                         "record_id": heritage_record,
                         "quote": "凤翔木版年画传习场所"})
    return {
        "title": title,
        "overview": "第 1 天前往宝鸡，探访社火脸谱与木版年画，第 6 天返回西安，第 7 天在家休息。",
        "activity_notes": [
            {"activity_id": heritage_2, "insight": "",
             "tips": "开放时间待核实。"},
            {"activity_id": heritage_19, "insight": "木版年画适合了解雕版与套色流程。",
             "tips": "具体传习活动待核实。"},
            {"activity_id": weather, "insight": "天气晴时可按计划安排户外活动。",
             "tips": "出发前复核预报。"},
        ],
        "requirement_bindings": _bindings(days),
        "core_evidence": evidence,
        "checklist": [{"action": "核对开放时间", "channel": "官方渠道", "days_before": 1}],
    }


def _ok(result):
    assert result.ok, (result.error_code, result.error_message, result.details)
    return result.content


class SeedModel:
    """Run 0: real query_heritage + weather tools, persisted for later Runs."""

    def __init__(self, *, weather_date="2026-10-25"):
        self.calls = 0
        self.weather_date = weather_date
        self.heritage_record = None
        self.weather_record = None

    async def step(self, request):
        if request.allowed_tools == ():
            return ModelResponse(content="不适用", done=True)
        self.calls += 1
        if self.calls == 1:
            return ModelResponse(tool_calls=[ToolCallRequest(
                tool_call_id="seed-heritage", name="query_heritage",
                arguments={"heritage_id": "heritage-19"})], token_usage=10)
        if self.calls == 2:
            content = _ok(request.pending_tool_results[-1])
            self.heritage_record = content["observation_binding"]["record_id"]
            assert content["observation_binding"]["heritage_ids"] == ["heritage-19"]
            return ModelResponse(tool_calls=[ToolCallRequest(
                tool_call_id="seed-weather", name="lookup_travel_weather",
                arguments={"place": "宝鸡市", "date_start": self.weather_date,
                           "date_end": self.weather_date})], token_usage=10)
        if self.calls == 3:
            content = _ok(request.pending_tool_results[-1])
            self.weather_record = content["research_record_status"]["record_id"]
            return ModelResponse(content="资料已查询并保留。", done=True, token_usage=10)
        raise AssertionError(f"unexpected seed step {self.calls}")


class V1Model:
    """Reproduce D1/D2 failure, fix from the actual tool output, save v1."""

    def __init__(self):
        self.calls = 0
        self.heritage_record = None
        self.weather_record = None
        self.operation_id = None
        self.saved = None
        self.d1_error = None
        self.d2_formed = None
        self.review_inputs = []
        self.days = None

    async def step(self, request):
        if request.allowed_tools == ():
            self.review_inputs.append(json.loads(request.user_input))
            return ModelResponse(content=json.dumps({
                "verdict": "consistent", "conflicts": [],
                "core_support": [{"core_index": index, "supported": True,
                                  "reason": "活动事实与来源已绑定"}
                                 for index in range(len(CORE_REQUIREMENTS))]}),
                token_usage=5)
        self.calls += 1
        if self.calls == 1:
            return ModelResponse(tool_calls=[ToolCallRequest(
                tool_call_id="read", name="read_working_draft", arguments={})],
                token_usage=10)
        if self.calls == 2:
            read = _ok(request.pending_tool_results[-1])
            self.revision, self.version = read["working_revision_id"], read["requirements_version"]
            # D1 真实形态：先编辑；heritage-19 没有 observation_ids。
            return ModelResponse(tool_calls=[ToolCallRequest(
                tool_call_id="edit-missing-source", name="edit_working_draft",
                arguments={"operation": "replace_days",
                           "expected_draft_version": self.version,
                           "expected_revision_id": self.revision,
                           "days": _days()})], token_usage=20)
        if self.calls == 3:
            failed = request.pending_tool_results[-1]
            assert not failed.ok
            self.d1_error = failed
            assert "observation_ids" in failed.error_message
            available = (failed.details or {}).get("available_query_record_ids") or []
            assert available, failed.details
            self.heritage_record = available[0]
            # D2 真实形态：编辑失败后，模型仍按真实目标声明报告任务。
            return ModelResponse(tool_calls=[ToolCallRequest(
                tool_call_id="begin-full-goal", name="begin_report_task",
                arguments={"expected_revision_id": self.revision,
                           "expected_draft_version": self.version,
                           "purpose": "draft",
                           "core_requirements": CORE_REQUIREMENTS})], token_usage=20)
        if self.calls == 4:
            self.d2_formed = _ok(request.pending_tool_results[-1])
            self.operation_id = self.d2_formed["operation_id"]
            return ModelResponse(tool_calls=[ToolCallRequest(
                tool_call_id="edit-corrected", name="edit_working_draft",
                arguments={"operation": "replace_days",
                           "expected_draft_version": self.version,
                           "expected_revision_id": self.revision,
                           "days": _days([self.heritage_record])})], token_usage=20)
        if self.calls == 5:
            edited = _ok(request.pending_tool_results[-1])
            self.revision = edited["working_revision_id"]
            self.days = edited["days"]
            return ModelResponse(tool_calls=[ToolCallRequest(
                tool_call_id="rebase", name="begin_report_task",
                arguments={"expected_revision_id": self.revision,
                           "expected_draft_version": edited["requirements_version"],
                           "purpose": "draft",
                           "core_requirements": CORE_REQUIREMENTS,
                           "supersedes_operation_id": self.operation_id})],
                token_usage=20)
        if self.calls == 6:
            rebased = _ok(request.pending_tool_results[-1])
            self.operation_id = rebased["operation_id"]
            return ModelResponse(tool_calls=[ToolCallRequest(
                tool_call_id="prepare", name="prepare_travel_report",
                arguments={"operation_id": self.operation_id,
                           "notes": _notes("西安—宝鸡七日非遗意向攻略",
                                           self.days, self.heritage_record)})],
                token_usage=30)
        if self.calls == 7:
            self.saved = _ok(request.pending_tool_results[-1])
            return ModelResponse(content="攻略已生成并保存，可查看或下载。",
                                 done=True, token_usage=10)
        # 收尾护栏可能再调用一次；不重复提交工具。
        return ModelResponse(content="攻略已生成并保存，可查看或下载。",
                             done=True, token_usage=5)


class V2Model:
    def __init__(self, heritage_record=None):
        self.heritage_record = heritage_record
        self.calls = 0
        self.days = None
        self.operation_id = None
        self.saved = None

    async def step(self, request):
        if request.allowed_tools == ():
            return ModelResponse(content=json.dumps({
                "verdict": "consistent", "conflicts": [],
                "core_support": [{"core_index": index, "supported": True,
                                  "reason": "修订后事实仍一致"}
                                 for index in range(len(CORE_REQUIREMENTS))]}),
                token_usage=5)
        self.calls += 1
        if self.calls == 1:
            return ModelResponse(tool_calls=[ToolCallRequest(
                tool_call_id="read2", name="read_working_draft", arguments={})],
                token_usage=10)
        if self.calls == 2:
            read = _ok(request.pending_tool_results[-1])
            self.revision, self.version, self.days = (
                read["working_revision_id"], read["requirements_version"], read["days"])
            return ModelResponse(tool_calls=[ToolCallRequest(
                tool_call_id="begin2", name="begin_report_task",
                arguments={"expected_revision_id": self.revision,
                           "expected_draft_version": self.version,
                           "purpose": "draft",
                           "core_requirements": CORE_REQUIREMENTS})], token_usage=20)
        if self.calls == 3:
            self.operation_id = _ok(request.pending_tool_results[-1])["operation_id"]
            day2_activity = _activity(self.days, 2, "宝鸡机动休息")
            return ModelResponse(tool_calls=[ToolCallRequest(
                tool_call_id="edit-v2", name="edit_working_draft",
                arguments={"operation": "update", "day_index": 2,
                           "activity_id": day2_activity,
                           "expected_draft_version": self.version,
                           "expected_revision_id": self.revision,
                           "title": "宝鸡自由休息（修订）"})], token_usage=20)
        if self.calls == 4:
            edited = _ok(request.pending_tool_results[-1])
            self.revision, self.days = edited["working_revision_id"], edited["days"]
            return ModelResponse(tool_calls=[ToolCallRequest(
                tool_call_id="rebase2", name="begin_report_task",
                arguments={"expected_revision_id": self.revision,
                           "expected_draft_version": edited["requirements_version"],
                           "purpose": "draft",
                           "core_requirements": CORE_REQUIREMENTS,
                           "supersedes_operation_id": self.operation_id})],
                token_usage=20)
        if self.calls == 5:
            self.operation_id = _ok(request.pending_tool_results[-1])["operation_id"]
            return ModelResponse(tool_calls=[ToolCallRequest(
                tool_call_id="prepare2", name="prepare_travel_report",
                arguments={"operation_id": self.operation_id,
                           "notes": _notes("西安—宝鸡七日非遗意向攻略（修订版）",
                                           self.days, self.heritage_record)})], token_usage=30)
        if self.calls == 6:
            self.saved = _ok(request.pending_tool_results[-1])
            return ModelResponse(content="攻略已更新并保存为新版本。", done=True,
                                 token_usage=10)
        return ModelResponse(content="攻略已更新并保存为新版本。", done=True, token_usage=5)


class FailureModel:
    """故障注入：目标已形成，但提交引用不存在活动的报告表达（零 provider 调用）。"""

    def __init__(self, read_days):
        self.calls = 0
        self.days = read_days
        self.error = None

    async def step(self, request):
        if request.allowed_tools == ():
            return ModelResponse(content="不适用", done=True)
        self.calls += 1
        if self.calls == 1:
            return ModelResponse(tool_calls=[ToolCallRequest(
                tool_call_id="begin-fail", name="begin_report_task",
                arguments={"expected_revision_id": _read(self)[0],
                           "expected_draft_version": _read(self)[1],
                           "purpose": "draft",
                           "core_requirements": CORE_REQUIREMENTS})], token_usage=10)
        if self.calls == 2:
            operation_id = _ok(request.pending_tool_results[-1])["operation_id"]
            notes = _notes("不应保存的修订", self.days, None)
            notes["activity_notes"] = [{"activity_id": "missing-activity",
                                        "insight": "无效引用", "tips": ""}]
            return ModelResponse(tool_calls=[ToolCallRequest(
                tool_call_id="prepare-fail", name="prepare_travel_report",
                arguments={"operation_id": operation_id, "notes": notes})],
                token_usage=10)
        if self.calls == 3:
            self.error = request.pending_tool_results[-1]
            assert not self.error.ok
            return ModelResponse(content="本次更新未完成保存，上一份报告仍可查看。",
                                 done=True, token_usage=10)
        return ModelResponse(content="本次更新未完成保存，上一份报告仍可查看。",
                             done=True, token_usage=5)


def _read(model):
    return model.read_revision, model.read_version


def _latest(client, headers, thread_id):
    return client.get(f"/api/v1/threads/{thread_id}/report-operations/latest",
                      headers=headers).json()


def _versions(client, headers, thread_id):
    plan = client.get(f"/api/v1/threads/{thread_id}/plan", headers=headers).json()
    return client.get(f"/api/v1/plans/{plan['plan_id']}/reports",
                      headers=headers).json()["reports"]


def test_typed_action_d1_d2_recovery_saves_v1_then_v2_and_retains_v2_on_failure():
    seed = SeedModel()
    with workspace(seed) as (client, composition, thread_ids, headers, actor):
        thread_id = create_thread_and_draft(client, composition, headers, actor)
        thread_ids.append(thread_id)
        seed_run = run_and_wait(client, headers, thread_id, "先查一下凤翔木版年画的项目资料。", composition=composition)
        _record_places(composition, actor, thread_id, seed_run)
        assert seed.heritage_record
        # 跨 Run 记录已经落库，不是内存/测试注入。
        stored = composition.persistence.research_store.get_owned_record(
            thread_id=thread_id, actor_user_id=actor, record_id=seed.heritage_record)
        assert stored["tool_name"] == "query_heritage"
        assert stored["result"]["items"][0]["heritage_id"] == "heritage-19"
        _seed_working_plan(composition, actor, thread_id)

        model = V1Model()
        # 注意：新 Run 需要重新构建组合以注入新模型；同一库/线程保留。
        first = build(model, actor)
        thread_ids_backup = list(thread_ids)
        try:
            with TestClient(create_app(first.deps)) as first_client:
                run_id = run_and_wait(first_client, headers, thread_id,
                                      "请按已收集的条件生成并保存意向攻略。",
                                      report_action={"purpose": "draft"},
                                      composition=first)
                assert model.d1_error is not None
                assert model.d2_formed is not None
                assert model.heritage_record == seed.heritage_record
                assert model.saved["saved"] is True
                assert model.saved["report_version"] == 1
                latest = _latest(first_client, headers, thread_id)
                assert latest["status"] == "saved" and latest["report_version"] == 1
                assert latest["assessment"] == "complete"
                first_op = first.persistence.report_store.get(
                    model.d2_formed["operation_id"], actor)
                assert first_op["status"] == "superseded"
                assert first_op["goal_state"] == "formed"
                rebased_op = first.persistence.report_store.get(
                    model.operation_id, actor)
                assert rebased_op["status"] == "saved"
                assert rebased_op["goal_state"] == "formed"
                assert [row["statement"] for row in
                        rebased_op["goal"]["core_requirements"]] == [
                    row["statement"] for row in CORE_REQUIREMENTS]
                versions = _versions(first_client, headers, thread_id)
                assert [row["report_version"] for row in versions] == [1]
                artifact_id = latest["artifact_id"]
                artifact = first.persistence.artifact_store.get(artifact_id, actor)
                assert artifact.metadata["review"]["status"] == "ok"
                assert seed.heritage_record in {
                    row["record_id"] for row in artifact.metadata["evidence_binding"]}
                body1 = first_client.get(f"/api/v1/artifacts/{artifact_id}/content",
                                         headers=headers).text
                assert "宝鸡民间社火博物馆" in body1
                assert "凤翔木版年画传习场所" in body1
                # 审阅确实看到真实用户请求与需求快照，而不是按钮空话。
                assert model.review_inputs
                assert model.review_inputs[0]["user_request"]["text"].startswith("请按已收集的条件")
                assert "第1天到宝鸡" in json.dumps(
                    model.review_inputs[0]["requirements_snapshot"], ensure_ascii=False)
                run1_artifact = artifact_id
        finally:
            thread_ids[:] = thread_ids_backup
            asyncio.run(first.aclose())

        model2 = V2Model(seed.heritage_record)
        second = build(model2, actor)
        try:
            with TestClient(create_app(second.deps)) as second_client:
                run_and_wait(second_client, headers, thread_id,
                             "请更新这份攻略：保持行程不变，第二天改为自由休息，并保存新版本。",
                             report_action={"purpose": "draft"})
                assert model2.saved["saved"] is True
                assert model2.saved["report_version"] == 2
                latest = _latest(second_client, headers, thread_id)
                assert latest["status"] == "saved" and latest["report_version"] == 2
                versions = _versions(second_client, headers, thread_id)
                assert [row["report_version"] for row in versions] == [2, 1]
                old = second_client.get(f"/api/v1/artifacts/{run1_artifact}/content",
                                        headers=headers)
                assert old.status_code == 200 and old.text == body1
                new_body = second_client.get(latest["content_url"], headers=headers).text
                assert "修订版" in new_body
                assert "宝鸡自由休息（修订）" in new_body
                latest_v2 = latest["artifact_id"]

                # FailureModel 需要当前工作稿的真实 revision/version/活动；
                # 故障注入只替换报告表达，不改工作稿。
                working = second_client.get(
                    f"/api/v1/threads/{thread_id}/working-plan", headers=headers).json()
                failure = FailureModel(working["days"])
                failure.read_revision = working["working_revision_id"]
                failure.read_version = working["requirements_version"]
                third = build(failure, actor)
                try:
                    with TestClient(create_app(third.deps)) as third_client:
                        run_and_wait(third_client, headers, thread_id,
                                     "请在不改变行程的情况下再更新一版。",
                                     report_action={"purpose": "draft"})
                        assert failure.error is not None
                        latest = _latest(third_client, headers, thread_id)
                        assert latest["status"] == "incomplete"
                        assert latest.get("artifact_id") is None and latest["saved"] is False
                        assert latest["last_saved"]["artifact_id"] == latest_v2
                        assert latest["last_saved"]["report_version"] == 2
                        versions = _versions(third_client, headers, thread_id)
                        assert [row["report_version"] for row in versions] == [2, 1]
                        still = third_client.get(
                            f"/api/v1/artifacts/{latest_v2}/content", headers=headers)
                        assert still.status_code == 200 and still.text == new_body
                finally:
                    asyncio.run(third.aclose())
        finally:
            asyncio.run(second.aclose())


def test_cross_run_research_is_reused_but_stale_weather_is_refreshed():
    seed = SeedModel(weather_date="2026-10-25")
    with workspace(seed) as (client, composition, thread_ids, headers, actor):
        thread_id = create_thread_and_draft(client, composition, headers, actor)
        thread_ids.append(thread_id)
        seed_run = run_and_wait(client, headers, thread_id, "先查年画资料和 10 月 25 日宝鸡天气。", composition=composition)
        _record_places(composition, actor, thread_id, seed_run)
        assert seed.heritage_record and seed.weather_record
        _seed_working_plan(composition, actor, thread_id)

        model = ReuseModel(seed.heritage_record, seed.weather_record)
        second = build(model, actor)
        try:
            with TestClient(create_app(second.deps)) as second_client:
                run_and_wait(second_client, headers, thread_id, "更新攻略",
                             report_action={"purpose": "draft"},
                             composition=second)
                assert model.old_weather_visible is False
                assert model.heritage_record_visible is True
                assert model.saved["saved"] is True
                latest = _latest(second_client, headers, thread_id)
                assert latest["status"] == "saved" and latest["report_version"] == 1
                artifact = second.persistence.artifact_store.get(
                    latest["artifact_id"], actor)
                bound = {row["record_id"] for row in artifact.metadata["evidence_binding"]}
                assert seed.heritage_record in bound
                assert model.fresh_weather_record in bound
                assert seed.weather_record not in bound
                # 旧天气记录仍在库中，只是被目标日期过滤；新记录确实查询了 10-26。
                stale = second.persistence.research_store.get_owned_record(
                    thread_id=thread_id, actor_user_id=actor,
                    record_id=seed.weather_record)
                fresh = second.persistence.research_store.get_owned_record(
                    thread_id=thread_id, actor_user_id=actor,
                    record_id=model.fresh_weather_record)
                assert stale["query"]["date_start"] == "2026-10-25"
                assert fresh["query"]["date_start"] == "2026-10-26"
                body = second_client.get(latest["content_url"], headers=headers).text
                assert "凤翔木版年画传习场所" in body
                assert "天气晴时可按计划安排户外活动" in body
                # 按钮消息很短，但审阅输入仍带完整需求快照。
                assert model.review_inputs
                assert model.review_inputs[0]["user_request"]["text"] == "更新攻略"
                snapshot = json.dumps(model.review_inputs[0]["requirements_snapshot"],
                                      ensure_ascii=False)
                assert "第7天在家休息" in snapshot
        finally:
            asyncio.run(second.aclose())


class ReuseModel:
    """Run 1: read existing research, refuse stale weather, edit/report/save."""

    def __init__(self, heritage_record, stale_weather_record):
        self.heritage_record = heritage_record
        self.stale_weather_record = stale_weather_record
        self.calls = 0
        self.days = None
        self.saved = None
        self.fresh_weather_record = None
        self.heritage_record_visible = False
        self.old_weather_visible = None
        self.review_inputs = []

    async def step(self, request):
        if request.allowed_tools == ():
            self.review_inputs.append(json.loads(request.user_input))
            return ModelResponse(content=json.dumps({
                "verdict": "consistent", "conflicts": [],
                "core_support": [{"core_index": index, "supported": True,
                                  "reason": "跨 Run 资料与当天天气已绑定"}
                                 for index in range(len(CORE_REQUIREMENTS))]}),
                token_usage=5)
        self.calls += 1
        if self.calls == 1:
            return ModelResponse(tool_calls=[ToolCallRequest(
                tool_call_id="research-heritage", name="read_thread_research",
                arguments={"tool_name": "query_heritage", "query_text": "heritage-19"})],
                token_usage=10)
        if self.calls == 2:
            content = _ok(request.pending_tool_results[-1])
            record = next(row for row in content["records"]
                          if row["record_id"] == self.heritage_record)
            self.heritage_record_visible = "heritage-19" in record.get("heritage_ids", [])
            return ModelResponse(tool_calls=[ToolCallRequest(
                tool_call_id="research-weather", name="read_thread_research",
                arguments={"query_text": "宝鸡市", "target_date": "2026-10-26",
                           "limit": 20})], token_usage=10)
        if self.calls == 3:
            content = _ok(request.pending_tool_results[-1])
            ids = {row["record_id"] for row in content["records"]}
            self.old_weather_visible = self.stale_weather_record in ids
            # 目标日期变了：旧天气不可复用，重新查 10 月 26 日。
            return ModelResponse(tool_calls=[ToolCallRequest(
                tool_call_id="fresh-weather", name="lookup_travel_weather",
                arguments={"place": "宝鸡市", "date_start": "2026-10-26",
                           "date_end": "2026-10-26"})], token_usage=10)
        if self.calls == 4:
            self.fresh_weather_record = _ok(
                request.pending_tool_results[-1])["research_record_status"]["record_id"]
            return ModelResponse(tool_calls=[ToolCallRequest(
                tool_call_id="read", name="read_working_draft", arguments={})],
                token_usage=10)
        if self.calls == 5:
            read = _ok(request.pending_tool_results[-1])
            self.revision, self.version = read["working_revision_id"], read["requirements_version"]
            return ModelResponse(tool_calls=[ToolCallRequest(
                tool_call_id="begin", name="begin_report_task",
                arguments={"expected_revision_id": self.revision,
                           "expected_draft_version": self.version,
                           "purpose": "draft",
                           "core_requirements": CORE_REQUIREMENTS})], token_usage=20)
        if self.calls == 6:
            self.operation_id = _ok(request.pending_tool_results[-1])["operation_id"]
            return ModelResponse(tool_calls=[ToolCallRequest(
                tool_call_id="edit", name="edit_working_draft",
                arguments={"operation": "replace_days",
                           "expected_draft_version": self.version,
                           "expected_revision_id": self.revision,
                           "days": _days([self.heritage_record],
                                         [self.fresh_weather_record])})], token_usage=20)
        if self.calls == 7:
            edited = _ok(request.pending_tool_results[-1])
            self.revision, self.days = edited["working_revision_id"], edited["days"]
            return ModelResponse(tool_calls=[ToolCallRequest(
                tool_call_id="rebase", name="begin_report_task",
                arguments={"expected_revision_id": self.revision,
                           "expected_draft_version": edited["requirements_version"],
                           "purpose": "draft",
                           "core_requirements": CORE_REQUIREMENTS,
                           "supersedes_operation_id": self.operation_id})],
                token_usage=20)
        if self.calls == 8:
            self.operation_id = _ok(request.pending_tool_results[-1])["operation_id"]
            return ModelResponse(tool_calls=[ToolCallRequest(
                tool_call_id="prepare", name="prepare_travel_report",
                arguments={"operation_id": self.operation_id,
                           "notes": _notes("跨 Run 资料复用攻略", self.days,
                                           self.heritage_record)})], token_usage=30)
        if self.calls == 9:
            self.saved = _ok(request.pending_tool_results[-1])
            return ModelResponse(content="攻略已生成并保存。", done=True, token_usage=10)
        return ModelResponse(content="攻略已生成并保存。", done=True, token_usage=5)
