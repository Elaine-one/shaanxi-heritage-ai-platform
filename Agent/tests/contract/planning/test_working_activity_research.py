from __future__ import annotations

from dataclasses import dataclass
from types import SimpleNamespace
from uuid import uuid4

import pytest
import json

from Agent.tools.research_records import (
    build_research_reader, capture_research_tool,
)
from Agent.core.contracts import ErrorCode, RevisionStatus, ToolDescriptor
from Agent.domain.plan_artifacts.plan import InMemoryPlanRepository, PlanRevision
from Agent.domain.itinerary.travel_planning import InformationStatus, LocationPrecision, LocationRef, LocationSource
from Agent.runtime.tooling.tools import AsyncTool, ToolCallRequest, ToolExecutor
from Agent.runtime.execution.errors import HarnessRuntimeError
from Agent.infrastructure.persistence.research_store import MySqlThreadResearchStore
from Agent.context.step_context import project_history
from Agent.runtime.loop.model_history import tool_exchange_entry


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

    def list_for_thread(self, *, thread_id, actor_user_id, limit=5, tool_name=None,
                        record_ids=None, query_text=None, target_date=None,
                        targets=(), offset=0):
        if actor_user_id != ACTOR or thread_id != THREAD:
            from Agent.runtime.execution.errors import HarnessRuntimeError
            from Agent.core.contracts import ErrorCode
            raise HarnessRuntimeError.from_error(code=ErrorCode.THREAD_FORBIDDEN,
                                                  message="无权读取该会话研究结果")
        rows = [r for r in self.rows if r["thread_id"] == thread_id]
        if tool_name:
            rows = [r for r in rows if r["tool_name"] == tool_name]
        if record_ids:
            rows = [r for r in rows if r["record_id"] in set(record_ids)]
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
        return SimpleNamespace(status=SimpleNamespace(value="ready"))




@dataclass
class HarnessComposition:
    persistence: object


def _composition():
    """最小组合：研究记录捕获/回读只依赖 research_store。"""
    persistence = SimpleNamespace(
        research_store=FakeResearchStore(),
        planning_store=FakePlanningStore(),
        plan_store=InMemoryPlanRepository(),
    )
    return HarnessComposition(persistence=persistence), None


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["json", "text", "short"])
async def test_capture_only_needs_readback_for_json_pages_and_can_survive_a_failed_read(kind):
    composition, _ = _composition()
    store = composition.persistence.research_store
    reads = []

    def unavailable(**kwargs):
        reads.append(kwargs)
        raise RuntimeError("private storage error")

    store.list_for_thread = unavailable
    payload = {"json": {"items": ["甲乙" * 1800]}, "text": {"text": "甲乙" * 1800},
               "short": {"count": 1}}[kind]

    async def query():
        return payload

    descriptor = ToolDescriptor(name="internet_search", description="read",
        input_schema={"type": "object", "properties": {}}, timeout_seconds=3)
    executor = ToolExecutor([capture_research_tool(AsyncTool(descriptor, query),
                             lambda: composition)], default_timeout_seconds=3)
    call = ToolCallRequest("call", descriptor.name, {})
    result = await executor.execute_one(call, actor_user_id=ACTOR, thread_id=THREAD, run_id=RUN1)
    assert result.ok and store.rows[0]["result"] == payload
    rid = store.rows[0]["record_id"]
    assert result.content["research_record_status"] == {"status": "persisted", "record_id": rid}
    entry = tool_exchange_entry(content="", calls=[call], results=[result])
    view = project_history([entry])[0]["results"][0]["content"]
    if kind == "json":
        assert reads == [dict(actor_user_id=ACTOR, thread_id=THREAD, record_ids=[rid], limit=1)]
        assert view["record_id"] == rid and view["result"]["excerpt"]
        assert "next_text_offset" not in view["projection"]
        assert view["projection"]["detail_text_offset"] == 0
    else:
        assert not reads
        if kind == "text":
            assert view["projection"]["next_text_offset"] == len(view["result"]["text"])
        else:
            assert view["count"] == 1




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
        if normalized.startswith("select user_id,status from threads"):
            self.result = (ACTOR, "active")
        elif normalized.startswith("select user_id from threads"):
            self.result = (ACTOR,)
        elif normalized.startswith("insert into thread_research_records"):
            self.pool.rows.append(tuple(params))
        elif normalized.startswith("select count(*) from thread_research_records"):
            wanted = set(params[2:])
            count = sum(1 for row in self.pool.rows if row[0] in wanted
                        and row[1] == params[0] and row[2] == params[1])
            self.result = (count,)
        elif normalized.startswith("select record_id from thread_research_records"):
            wanted = set(params[2:])
            self.result = [(row[0],) for row in self.pool.rows if row[0] in wanted
                           and row[1] == params[0] and row[2] == params[1]]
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
    missing = str(uuid4())
    with pytest.raises(HarnessRuntimeError) as bad:
        store.validate_ids(thread_id=THREAD, actor_user_id=ACTOR,
                           record_ids=(record_id, missing))
    assert bad.value.code is ErrorCode.VALIDATION_ERROR
    details = bad.value.error.details or {}
    assert details["invalid_record_ids"] == [missing]
    assert details["valid_record_ids"] == [record_id]
    with pytest.raises(HarnessRuntimeError) as dup:
        store.validate_ids(thread_id=THREAD, actor_user_id=ACTOR,
                           record_ids=(record_id, record_id))
    assert (dup.value.error.details or {})["duplicate_record_ids"] == [record_id]
    with pytest.raises(HarnessRuntimeError) as err:
        store.list_for_thread(thread_id=THREAD, actor_user_id=str(uuid4()), limit=5)
    assert err.value.code is ErrorCode.THREAD_FORBIDDEN


@pytest.mark.asyncio
async def test_truncated_provider_payload_is_persisted_but_not_shown_to_the_model():
    """模型只拿有界投影；完整上游结果仍进研究 owner 的审计记录。"""
    composition, _ = _composition()
    resolver = lambda: composition

    async def query():
        return {"truncated": True, "note": "结果超过单次呈现上限，已整体截断",
                "queried_at": "provider-time", "_full_result": {"pois": ["完整地点"] * 200}}

    tool = AsyncTool(ToolDescriptor(name="amap_maps_around_search", description="read",
                                    input_schema={"type": "object"}, timeout_seconds=3,
                                    idempotent=True), query)
    executor = ToolExecutor([capture_research_tool(tool, resolver),
                             build_research_reader(resolver)], default_timeout_seconds=3)
    result = await executor.execute_one(ToolCallRequest(tool_call_id="call-1",
                                                        name="amap_maps_around_search",
                                                        arguments={}),
                                        actor_user_id=ACTOR, thread_id=THREAD, run_id=RUN1)
    assert result.ok
    assert "_full_result" not in result.content  # 投影不外泄完整原文
    assert result.content["truncated"] is True
    stored = composition.persistence.research_store.rows[0]["result"]
    assert stored["full_result"]["pois"][0] == "完整地点"
    later = await executor.execute_one(ToolCallRequest(tool_call_id="call-2",
                                                       name="read_thread_research",
                                                       arguments={"limit": 5}),
                                       actor_user_id=ACTOR, thread_id=THREAD, run_id=RUN2)
    record = later.content["records"][0]
    assert "full_result" not in json.dumps(record["result"], ensure_ascii=False)
    assert "full_result" in record["projection"]["omitted_fields"]


def test_elided_history_note_exposes_complete_record_ids_the_reader_can_open():
    """端到端证据（无模型）：工具结果 → 研究记录 → 省略注 → 读取器回放。

 省略提示中的 ``record_id`` 必须完整可用，读取上限与条数一致，并按所有者隔离。
 """
    import asyncio
    import re

    from Agent.context.step_context import project_history
    from Agent.runtime.loop.model_history import tool_exchange_entry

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
    calls, results, record_ids = [], [], []
    for index, place in enumerate(["西安", "宝鸡", "咸阳", "渭南", "汉中", "延安"], start=1):
        call = ToolCallRequest(tool_call_id=f"call-{index}", name="lookup_travel_weather",
                               arguments={"place": place})
        result = asyncio.run(executor.execute_one(
            call, actor_user_id=ACTOR, thread_id=THREAD, run_id=RUN1))
        calls.append(call)
        results.append(result)
        record_ids.append(result.content["research_record_status"]["record_id"])
    entry = tool_exchange_entry(content="", calls=calls, results=results)

    projected = project_history([entry], character_limit=1, keep_recent_exchanges=0)
    note = projected[0]["content"]
    cited = re.findall(r'"([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})"', note)
    assert cited == record_ids
    assert f"read_thread_research(record_ids={__import__('json').dumps(cited)}, limit={len(cited)})" in note
    assert "lookup_travel_weather" in note

    opened = asyncio.run(executor.execute_one(
        ToolCallRequest(tool_call_id="call-read", name="read_thread_research",
                        arguments={"record_ids": cited, "limit": len(cited)}),
        actor_user_id=ACTOR, thread_id=THREAD, run_id=RUN2))
    assert opened.ok
    assert {record["record_id"] for record in opened.content["records"]} == set(cited)
    assert opened.content["records"][0]["result"]["result"]["hours"] == "verified"

    forbidden = asyncio.run(executor.execute_one(
        ToolCallRequest(tool_call_id="call-other", name="read_thread_research",
                        arguments={"record_ids": cited, "limit": len(cited)}),
        actor_user_id=str(uuid4()), thread_id=THREAD, run_id=RUN2))
    assert not forbidden.ok and forbidden.error_code is ErrorCode.THREAD_FORBIDDEN


@pytest.mark.asyncio
async def test_graph_projects_capture_names_the_observation_field_and_record_id():
    """查询工具返回即告诉模型“引用哪个字段、用哪条记录”。"""
    composition, _ = _composition()

    async def query(heritage_id):
        return {"ok": True, "count": 1, "items": [
            {"heritage_id": heritage_id, "name": "凤翔木版年画传习场所"}]}

    tool = AsyncTool(ToolDescriptor(name="query_heritage_graph", description="read",
        input_schema={"type": "object", "properties": {"heritage_id": {"type": "string"}},
                      "required": ["heritage_id"]},
        timeout_seconds=3, idempotent=True), query)
    executor = ToolExecutor([capture_research_tool(tool, lambda: composition)],
                            default_timeout_seconds=3)
    result = await executor.execute_one(
        ToolCallRequest(tool_call_id="heritage-19", name="query_heritage_graph",
                        arguments={"heritage_id": "heritage-19"}),
        actor_user_id=ACTOR, thread_id=THREAD, run_id=RUN1)
    assert result.ok
    record_id = result.content["research_record_status"]["record_id"]
    binding = result.content["observation_binding"]
    assert binding["field"] == "observation_ids"
    assert binding["record_id"] == record_id
    assert binding["heritage_ids"] == ["heritage-19"]
    assert binding["items"][0]["heritage_id"] == "heritage-19"
    assert "introduction" in binding["quote_fields"]
    # 全文读取统一为单条 view="fields" 一次取，不再教 view="text" 分页。
    assert "view=\"fields\"" in binding["quote_hint"]
    assert "单条" in binding["quote_hint"]
    assert binding["note"] == "把该记录写入引用这些项目的 heritage 活动的 observation_ids"


@pytest.mark.asyncio
async def test_research_text_reentry_reports_previous_read_offset():
    """回到 text_offset=0 时提示已读位置；正常分页不提示。

 归档证据：模型在同一条 19.7k 字符记录上读到 9,286/18,060 后回到 0
 重读。回退检测只读当前 Run 的执行归档（既有 capability），不阻断读取，
 正常递增分页不受影响。
 """
    composition, _ = _composition()
    resolver = lambda: composition

    async def query(place):
        return {"queried_at": "provider-time", "result": {"text": "长正文" * 600}}

    query_tool = AsyncTool(ToolDescriptor(name="lookup_travel_weather", description="read",
                                           input_schema={"type": "object", "properties": {"place": {"type": "string"}},
                                                         "required": ["place"]},
                                           timeout_seconds=3, idempotent=True), query)
    executor = ToolExecutor([capture_research_tool(query_tool, resolver),
                             build_research_reader(resolver)], default_timeout_seconds=3)
    first = await executor.execute_one(ToolCallRequest(tool_call_id="call-1",
                                                       name="lookup_travel_weather",
                                                       arguments={"place": "西安"}),
                                       actor_user_id=ACTOR, thread_id=THREAD, run_id=RUN1)
    record_id = first.content["research_record_status"]["record_id"]

    class _Reader:
        def read(self, **kwargs):
            return {"entries": [{"text": json.dumps({"calls": [{
                "name": "read_thread_research",
                "arguments": {"record_ids": [record_id], "text_offset": 9286}}]})}],
                "total_entries": 1, "next_start_index": None}

    # 回退到 0：给出已读提示
    reentry = await executor.execute_one(
        ToolCallRequest(tool_call_id="call-2", name="read_thread_research",
                        arguments={"record_ids": [record_id], "view": "text",
                                   "text_offset": 0}),
        actor_user_id=ACTOR, thread_id=THREAD, run_id=RUN2,
        execution_context={"_execution_history_reader": _Reader()})
    assert reentry.ok, reentry.error_message
    assert "9286" in reentry.content["resume_hint"]

    # 正常分页（offset>0）：不触发回退检测
    forward = await executor.execute_one(
        ToolCallRequest(tool_call_id="call-3", name="read_thread_research",
                        arguments={"record_ids": [record_id], "view": "text",
                                   "text_offset": 1290}),
        actor_user_id=ACTOR, thread_id=THREAD, run_id=RUN2,
        execution_context={"_execution_history_reader": _Reader()})
    assert forward.ok and "resume_hint" not in forward.content


@pytest.mark.asyncio
async def test_rag_observation_binding_uses_actual_content_schema():
    composition, _ = _composition()
    async def retrieve(query):
        return {"count": 2, "evidence": [
            {"heritage_id": "heritage-22", "content": "第一条皮影原文", "provenance": {"chunk_id": "one"}},
            {"heritage_id": "heritage-26", "content": "第二条皮影原文", "provenance": {"chunk_id": "two"}},
        ]}
    tool = AsyncTool(ToolDescriptor(name="search_heritage_knowledge", description="read",
        input_schema={"type": "object", "properties": {"query": {"type": "string"}}}, timeout_seconds=3, idempotent=True), retrieve)
    executor = ToolExecutor([capture_research_tool(tool, lambda: composition),
                            build_research_reader(lambda: composition)], default_timeout_seconds=3)
    result = await executor.execute_one(ToolCallRequest("rag", "search_heritage_knowledge", {"query": "皮影"}),
        actor_user_id=ACTOR, thread_id=THREAD, run_id=RUN1)
    assert result.ok
    binding = result.content["observation_binding"]
    assert binding["quote_fields"] == ["content"] and "view=text" in binding["quote_hint"]
    assert binding["heritage_ids"] == ["heritage-22", "heritage-26"]
    assert len(binding["items"]) == 2
    reread = await executor.execute_one(ToolCallRequest("reread", "read_thread_research", {
        "record_ids": [binding["record_id"]], "view": "text"}), actor_user_id=ACTOR, thread_id=THREAD, run_id=RUN2)
    assert reread.ok
    text = json.dumps(reread.content, ensure_ascii=False)
    assert "第一条皮影原文" in text and "第二条皮影原文" in text


@pytest.mark.asyncio
async def test_rag_tool_no_match_reports_semantics_and_no_observation_binding():
    from Agent.knowledge.protocols import EvidenceStatus, RetrievalResult
    from Agent.tools.knowledge_tools import build_rag_tool

    persistence = SimpleNamespace(research_store=FakeResearchStore(),
                                  planning_store=FakePlanningStore(),
                                  plan_store=InMemoryPlanRepository())

    class _Retrieval:
        async def retrieve(self, request):
            return RetrievalResult(evidence=(), status=EvidenceStatus.FRESH,
                                   requested_mode=request.mode, no_match=True)

    composition = SimpleNamespace(persistence=persistence,
                                  deps=SimpleNamespace(knowledge_retrieval=_Retrieval()))
    tool = capture_research_tool(build_rag_tool(lambda: composition), lambda: composition)
    executor = ToolExecutor([tool], default_timeout_seconds=3)
    result = await executor.execute_one(
        ToolCallRequest("rag-none", "search_heritage_knowledge",
                        {"query": "凤翔泥塑 历史 技艺 特色", "top_k": 4}),
        actor_user_id=ACTOR, thread_id=THREAD, run_id=RUN1)
    assert result.ok
    assert result.content["match_status"] == "no_match"
    assert result.content["count"] == 0 and result.content["evidence"] == []
    assert "未检索到可靠匹配" in result.content["note"]
    assert "observation_binding" not in result.content


@pytest.mark.asyncio
async def test_fields_view_accepts_multiple_records_with_bounded_output():
    """fields 视图支持批量 record_ids（模型自然意图）：每条约 4000 字、
    总量仍受既有 11600 编码上限约束；text 视图保持单条分页。"""
    composition, _ = _composition()
    resolver = lambda: composition
    store = composition.persistence.research_store
    ids = [store.record(thread_id=THREAD, actor_user_id=ACTOR, run_id=RUN1,
                        tool_name="lookup_travel_weather",
                        query={"place": f"景点{i}"},
                        result={"result": {"place": f"景点{i}", "hours": "09:00-17:00",
                                           "text": "详情" * 2000}})
           for i in range(2)]
    executor = ToolExecutor([build_research_reader(resolver)], default_timeout_seconds=3)
    multi = await executor.execute_one(ToolCallRequest(
        tool_call_id="call-multi", name="read_thread_research",
        arguments={"record_ids": ids, "view": "fields", "fields": "place,hours"}),
        actor_user_id=ACTOR, thread_id=THREAD, run_id=RUN2, is_cancelled=lambda: False)
    assert multi.ok, multi.error_message
    returned = multi.content["records"]
    assert sorted(row["record_id"] for row in returned) == sorted(ids)
    assert all(len(json.dumps(row, ensure_ascii=False)) < 4600 for row in returned)

    text_multi = await executor.execute_one(ToolCallRequest(
        tool_call_id="call-text", name="read_thread_research",
        arguments={"record_ids": ids, "view": "text"}),
        actor_user_id=ACTOR, thread_id=THREAD, run_id=RUN2, is_cancelled=lambda: False)
    assert not text_multi.ok
    assert "只能一个" in text_multi.error_message

@pytest.mark.asyncio
async def test_read_budget_claims_match_encoded_cap():
    """描述与 projection 声称的总量必须与实现一致。

    实现按编码结果（records + applied_filters）在 11600 字符处截停；
    描述与 ``projection.max_total_characters`` 不得声称更大的可用总量，
    否则模型会按更大预算规划读取。同时锁定真实读取不超过该上限。
    """
    composition, _ = _composition()
    resolver = lambda: composition
    store = composition.persistence.research_store
    for i in range(10):
        store.record(thread_id=THREAD, actor_user_id=ACTOR, run_id=RUN1,
                     tool_name="lookup_travel_weather",
                     query={"place": f"景点{i}"},
                     result={"result": {"place": f"景点{i}", "text": "详情" * 2000}})
    executor = ToolExecutor([build_research_reader(resolver)], default_timeout_seconds=3)
    result = await executor.execute_one(ToolCallRequest(
        tool_call_id="call-budget", name="read_thread_research",
        arguments={"view": "summary"}),
        actor_user_id=ACTOR, thread_id=THREAD, run_id=RUN2, is_cancelled=lambda: False)
    assert result.ok, result.error_message
    content = result.content
    assert content["projection"]["max_total_characters"] == 11600
    encoded = json.dumps({"records": content["records"],
                          "applied_filters": content["applied_filters"]},
                         ensure_ascii=False)
    assert len(encoded) <= 11600
    descriptor = build_research_reader(resolver).descriptor
    assert "11600" in descriptor.description
    assert "12000" not in descriptor.description
