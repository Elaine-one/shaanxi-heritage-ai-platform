""" one per-step context projection; no destructive checkpoint compaction."""
import json
import asyncio
import pytest
from Agent.core.contracts.immutable import unfreeze_json

from Agent.context.step_context import assemble_step, project_history
from Agent.core.contracts import ContextOutput
from Agent.runtime import ModelRequest, ModelResponse
from Agent.runtime.loop.model_history import tool_exchange_entry
from Agent.runtime.loop.model_history import decode_history_messages
from Agent.runtime.models.model import ToolCallRequest
from Agent.runtime.tooling.tools import ToolResult
from Agent.runtime.session.planning_model import PlanningStateModel
from Agent.domain.research.projection import encoded


def exchange(index, text, *, record_id=None, name="search", arguments=None):
    """生产形态的工具轮：真实工具结果经 capture_research_tool 落 record 状态。"""
    content = {
        "items": text,
        "research_record_status": {
            "status": "persisted",
            "record_id": record_id or f"record-{index}",
        },
    }
    return tool_exchange_entry(content="", calls=[ToolCallRequest(
        str(index), name, arguments or {"q": "公开查询"})],
        results=[ToolResult(str(index), name, True, content)])


def _notes(projected):
    return [entry["content"] for entry in projected if entry["kind"] == "system_note"]


def test_old_exchange_projection_keeps_references_without_fabricating_observations():
    history = [exchange(i, "公开资料" * 3000) for i in range(5)]
    original = unfreeze_json(history)
    result = project_history(history, character_limit=200, working_set_character_limit=0)
    assert unfreeze_json(history) == original
    assert [entry["calls"] for entry in result[-2:]] == [entry["calls"] for entry in original[-2:]]
    assert all(len(encoded(entry["results"][0]["content"])) <= 2000 for entry in result[-2:])
    assert all(entry["kind"] == "system_note" for entry in result[:3])
    notes = _notes(result)
    assert "record-0" in notes[0] and "已从本次输入省略" in notes[0]
    assert "read_thread_research" in notes[0]
    # 省略的是原始正文，不是"已经查过"这个事实；模型不得因省略重查。
    assert "公开资料公开资料" not in notes[0]
    assert result[-1]["calls"][0]["tool_call_id"] == result[-1]["results"][0]["tool_call_id"] == "4"


def test_elided_round_keeps_query_signature_so_research_is_not_repeated():
    """真实失败轨迹：模型丢失已查事实后
 以相同参数重复 query_heritage 25 次。省略注必须保留"查过什么"，否则模型
 无法判断资料已到手。"""
    history = [
        exchange(1, "宝鸡社火脸谱", name="query_heritage",
                 arguments={"region": "宝鸡", "limit": 10}),
        exchange(2, "凤翔木版年画", name="query_heritage",
                 arguments={"region": "凤翔", "limit": 10}),
        exchange(3, "路线估算", name="lookup_travel_location",
                 arguments={"query": "西安到宝鸡"}),
        exchange(4, "最新一条"),
    ]
    notes = _notes(project_history(history, character_limit=200, keep_recent_exchanges=1))
    assert "query_heritage" in notes[0] and "宝鸡" in notes[0]
    assert "lookup_travel_location" in notes[2]
    assert all("record-" in note for note in notes)


def test_elided_round_reports_failed_calls_without_claiming_they_succeeded():
    failed = tool_exchange_entry(content="", calls=[ToolCallRequest("1", "lookup_travel_location", {"query": "西安"})],
        results=[ToolResult("1", "lookup_travel_location", False, error_message="provider unavailable",
                            error_code=None, retryable=True)])
    history = [failed, exchange(2, "最新"), exchange(3, "最新2")]
    note = _notes(project_history(history, character_limit=200, keep_recent_exchanges=1))[0]
    assert "失败" in note and "record-" not in note


def test_projection_stays_bounded_with_many_research_rounds():
    history = [exchange(i, "公开资料" * 2000) for i in range(30)]
    result = project_history(history)
    size = len(json.dumps(result, ensure_ascii=False, separators=(",", ":")))
    assert size <= 24000 * 1.25
    # 有界不等于丢事实：省略注仍给出可回读的记录与工具。
    notes = _notes(result)
    assert notes and all("read_thread_research" in note for note in notes)


def test_guidance_refresh_and_history_projection_share_immutable_step_boundary():
    """每步投影不改写初装配段、刷新 guidance、投影历史（不可变步边界）。

    装配器不预注入引导段，步骤投影保留初装配段原样（production 初装配
    没有引导段，这里
    用普通段替身锁定"不丢段"契约）。
    """
    seen = []

    class Model:
        async def step(self, request):
            seen.append(request)
            return ModelResponse(done=True)

    context = ContextOutput(thread_id="thread", sections=[{"source": "system_instruction", "text": "旧事实",
        "provenance": {"kind": "core"}}], total_tokens=3)
    request = ModelRequest(thread_id="thread", run_id="run", actor_user_id="actor", context=context,
        model_history=tuple(exchange(i, "公开资料" * 3000) for i in range(5)))
    wrapper = PlanningStateModel(Model(), lambda *args: "最新需求版本 8")
    asyncio.run(wrapper.step(request))
    assert "最新需求版本 8" in seen[0].context.ordered_text
    assert "旧事实" in seen[0].context.ordered_text  # 初装配段不被步骤投影丢弃
    assert "旧事实" in request.context.ordered_text
    assert request.model_history[0]["kind"] == "tool_exchange"
    assert len(json.dumps(unfreeze_json(seen[0].model_history[0]), ensure_ascii=False)) < 2500
    assert seen[0].context.total_tokens < len(seen[0].context.ordered_text)


def test_small_native_history_and_interaction_order_remain_exact():
    history = [{"kind": "interaction", "content": "", "prompt": "出发地？", "answer": "西安"}, exchange(1, "简短证据")]
    assert project_history(history) == history


# ── 省略注的引用必须完整可执行（不能被 [:600] 切半） ──────────

import re
import uuid as _uuid

_UUID = re.compile(r'"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"')
_UUID_START = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-")


def _uuid_exchange(index, *, record=True, arguments=None, name="query_heritage"):
    record_id = str(_uuid.uuid4()) if record else None
    content = {"items": "公开资料" * 2000}
    if record_id:
        content["research_record_status"] = {"status": "persisted", "record_id": record_id}
    result = ToolResult(str(index), name, True, content)
    return tool_exchange_entry(content="", calls=[ToolCallRequest(
        str(index), name, arguments or {"region": "宝鸡"})], results=[result]), record_id


def test_reader_citation_is_never_truncated_by_long_query_arguments():
    entry, record_id = _uuid_exchange(1, arguments={"query": "长" * 3000})
    note = _notes(project_history([entry], character_limit=1, keep_recent_exchanges=0))[0]
    assert len(note) <= 600
    assert _UUID.findall(note) == ['"%s"' % record_id]
    assert f'read_thread_research(record_ids=["{record_id}"], limit=1)' in note
    # 长参数只保留有标记的摘要，不把原始长字符串灌进上下文。
    assert "长" * 100 not in note and "..." in note


def _batch_exchange(count, *, prefix="城"):
    calls, results, ids = [], [], []
    for index in range(count):
        record_id = str(_uuid.uuid4())
        ids.append(record_id)
        calls.append(ToolCallRequest(str(index), "query_heritage", {"region": f"{prefix}{index}"}))
        results.append(ToolResult(str(index), "query_heritage", True, {
            "items": "公开资料" * 500,
            "research_record_status": {"status": "persisted", "record_id": record_id}}))
    return tool_exchange_entry(content="", calls=calls, results=results), ids


def test_large_batch_cites_complete_ids_with_matching_limit_and_omitted_count():
    entry, ids = _batch_exchange(20)
    note = _notes(project_history([entry], character_limit=1, keep_recent_exchanges=0))[0]
    # 单轮 20 条记录：引用条数与 limit 一致，剩余数量与读法必须写明。
    cited = _UUID.findall(note)
    assert 1 <= len(cited) <= 6
    assert f"limit={len(cited)}" in note
    assert f"另有 {20 - len(cited)} 条记录未列出" in note
    assert "未列出；确有需要时再按需检索" in note
    assert "未列出；其余记录未列出" not in note
    assert "limit=20" not in note
    # 去掉完整 ID 后不得残留任何半个 UUID。
    remainder = _UUID.sub("", note)
    assert not _UUID_START.search(remainder)


def test_multi_record_batch_cites_each_complete_id():
    entry, ids = _batch_exchange(6)
    note = _notes(project_history([entry], character_limit=1, keep_recent_exchanges=0))[0]
    cited = _UUID.findall(note)
    assert cited == ['"%s"' % record_id for record_id in ids]
    assert f"limit={len(ids)}" in note and "未列出" not in note


def test_merged_note_keeps_complete_citation_and_omitted_count():
    entries, ids = [], []
    for index in range(30):
        entry, record_id = _uuid_exchange(index)
        entries.append(entry)
        ids.append(record_id)
    merged = [entry for entry in project_history(entries, character_limit=1, keep_recent_exchanges=0)
              if entry.get("kind") == "system_note"]
    assert len(merged) == 1
    note = merged[0]["content"]
    assert len(note) <= 1200
    cited = _UUID.findall(note)
    assert len(cited) == 12
    assert f"limit={len(cited)}" in note
    assert "另有 18 条记录未列出" in note
    assert not _UUID_START.search(_UUID.sub("", note))


def test_merged_note_without_records_never_invents_ids_or_counts():
    entries = []
    for index in range(12):
        entry, _record_id = _uuid_exchange(index, record=False)
        entries.append(entry)
    merged = [entry for entry in project_history(entries, character_limit=1, keep_recent_exchanges=0)
              if entry.get("kind") == "system_note"]
    note = merged[0]["content"]
    assert "record_ids=" not in note and _UUID.findall(note) == []
    assert "按关键词读取" in note and "条记录未列出" not in note


def _skill_exchange(call_id, name, body, *, ok=True):
    return tool_exchange_entry(content="", calls=[ToolCallRequest(
        call_id, "load_skill", {"name": name})], results=[ToolResult(
            call_id, "load_skill", ok, {"name": name, "body": body, "version": "1"},
            error_message=None if ok else "读取失败")])


def test_active_skill_survives_research_elision_without_pinning_its_batch():
    skill = _skill_exchange("skill", "export-preview", "完整流程：编辑、校验、发布")
    research = unfreeze_json(exchange("mixed", "大段研究正文" * 5000))
    mixed = unfreeze_json(skill)
    mixed["calls"].extend(research["calls"])
    mixed["results"].extend(research["results"])
    history = [mixed] + [exchange(i, "后续资料" * 2000) for i in range(15)]
    original = unfreeze_json(history)
    projected = project_history(history, character_limit=100, keep_recent_exchanges=0)
    messages = decode_history_messages(projected)
    skills = [message for message in messages if message.get("tool_name") == "load_skill"]
    assert len(skills) == 1 and "完整流程：编辑、校验、发布" in skills[0]["content"]
    assert "大段研究正文" not in json.dumps(projected, ensure_ascii=False)
    assert "record-mixed" in json.dumps(projected, ensure_ascii=False)
    assert unfreeze_json(history) == original


def test_only_latest_successful_load_per_skill_is_active():
    history = [_skill_exchange("old", "export-preview", "旧版本流程"),
               _skill_exchange("other", "plan-revision", "修改流程"),
               _skill_exchange("new", "export-preview", "当前完整流程"),
               _skill_exchange("failed", "export-preview", "失败的内容", ok=False)]
    history += [exchange(i, "资料" * 2000) for i in range(4)]
    projected = project_history(history, character_limit=100, keep_recent_exchanges=0)
    messages = decode_history_messages(projected)
    skills = [message for message in messages if message.get("tool_name") == "load_skill"]
    assert {message["tool_call_id"] for message in skills} == {"other", "new"}
    assert "旧版本流程" not in json.dumps(projected, ensure_ascii=False)
    assert "当前完整流程" in json.dumps(projected, ensure_ascii=False)


def test_research_facts_survive_beyond_two_rounds_without_repeating_the_reader():
    record_id = str(_uuid.uuid4())
    first = tool_exchange_entry(content="", calls=[ToolCallRequest("query", "query_heritage", {"region": "宝鸡"})],
        results=[ToolResult("query", "query_heritage", True, {
            "result": {"items": [{"heritage_id": "heritage-19", "name": "凤翔泥塑", "region": "宝鸡", "introduction": "事实" * 6000}]},
            "research_record_status": {"record_id": record_id, "status": "persisted"}})])
    history = [first] + [exchange(i, "后续资料" * 2000) for i in range(4)]
    result = project_history(history)
    native = decode_history_messages(result)
    fact = next(message for message in native if message.get("tool_call_id") == "query"
                and message["role"] == "tool")
    content = json.loads(fact["content"])
    assert content["record_id"] == record_id
    assert content["result"]["items"][0]["name"] == "凤翔泥塑"
    assert content["result"]["items"][0]["heritage_id"] == "heritage-19"
    assert len(fact["content"]) < 2100


def test_cross_run_reader_facts_are_deduplicated_and_stay_available():
    record_id = str(_uuid.uuid4())
    def read(call_id):
        return tool_exchange_entry(content="", calls=[ToolCallRequest(call_id, "read_thread_research", {"record_ids": [record_id]})],
            results=[ToolResult(call_id, "read_thread_research", True, {"records": [
                {"record_id": record_id, "source": "lookup_travel_weather", "result": {"weather": "雨"}}]})])
    history = [read("old"), read("new")] + [exchange(i, "资料" * 2000) for i in range(7)]
    result = project_history(history, character_limit=12000)
    messages = decode_history_messages(result)
    retained = [message for message in messages if message.get("tool_name") == "read_thread_research"]
    assert len(retained) == 1 and retained[0]["tool_call_id"] == "new"
    assert json.loads(retained[0]["content"])["records"][0]["result"]["weather"] == "雨"


def test_index_directory_is_not_pinned_into_working_set():
    index_entry = tool_exchange_entry(content="", calls=[ToolCallRequest(
        "idx", "read_thread_research", {"view": "index", "limit": 20})],
        results=[ToolResult("idx", "read_thread_research", True, {
            "records": [{"record_id": "record-index-1", "source": "query_heritage",
                         "result_summary": {"excerpt": "目录摘要" * 600}}],
            "projection": {"view": "index"}})])
    history = [index_entry] + [exchange(i, "后续资料" * 2000) for i in range(4)]
    result = project_history(history, character_limit=6000,
                             working_set_character_limit=6000)
    messages = decode_history_messages(result)
    assert all(message.get("tool_call_id") != "idx" for message in messages)
    assert "目录摘要" * 100 not in json.dumps(result, ensure_ascii=False)


@pytest.mark.parametrize("view", ["index", "text"])
def test_elided_reader_cites_returned_records_not_requested_ids(view):
    returned, missing = str(_uuid.uuid4()), str(_uuid.uuid4())
    entry = tool_exchange_entry(content="", calls=[
        ToolCallRequest("read", "read_thread_research", {"view": view, "record_ids": [missing]}),
        ToolCallRequest("found", "read_thread_research", {"view": view, "record_ids": [returned]}),
    ], results=[
        ToolResult("read", "read_thread_research", True, {"records": []}),
        ToolResult("found", "read_thread_research", True, {"records": [{"record_id": returned}]}),
    ])
    original = unfreeze_json(entry)
    note, = _notes(project_history([entry], character_limit=1, keep_recent_exchanges=0))
    assert f'read_thread_research(record_ids=["{returned}"], limit=1)' in note
    assert missing not in note and "没有可回读" not in note
    assert len(note) <= 600 and unfreeze_json(entry) == original


def test_merged_reader_citations_deduplicate_and_ignore_unsafe_sources():
    ids = [str(_uuid.uuid4()) for _ in range(14)]
    other = str(_uuid.uuid4())
    entries = []
    for i, rid in enumerate(ids + [ids[0], other, other]):
        name = "read_thread_research" if i != 15 else "search_tools"
        entries.append(tool_exchange_entry(content="", calls=[
            ToolCallRequest(str(i), name, {})], results=[
            ToolResult(str(i), name, i != 16, {"records": [
                {"record_id": rid}, {"record_id": "not-a-uuid"}, None]})]))
    note, = _notes(project_history(entries, character_limit=1, keep_recent_exchanges=0))
    assert _UUID.findall(note) == [f'"{x}"' for x in ids[:12]]
    assert "另有 2 条记录未列出" in note and "not-a-uuid" not in note
    assert len(note) <= 1200


def test_first_large_live_query_is_bounded_before_it_can_flood_the_next_step():
    record_id = str(_uuid.uuid4())
    payload = {"result": {"items": [{"heritage_id": f"heritage-{index}", "name": f"项目{index}",
        "region": "宝鸡", "introduction": "长篇资料" * 3000} for index in range(3)]},
        "research_record_status": {"status": "persisted", "record_id": record_id}}
    entry = tool_exchange_entry(content="", calls=[ToolCallRequest("live", "query_heritage", {"region": "宝鸡"})],
        results=[ToolResult("live", "query_heritage", True, payload)])
    original = unfreeze_json(entry)
    projected = project_history([entry])
    assert projected[0]["calls"] == original["calls"]
    result = projected[0]["results"][0]["content"]
    assert len(encoded(result)) <= 2000
    assert [item["name"] for item in result["result"]["items"]] == [f"项目{index}" for index in range(3)]
    assert result["record_id"] == record_id and unfreeze_json(entry) == original


def test_loaded_skill_resource_survives_with_its_parent_skill():
    resource = tool_exchange_entry(content="", calls=[ToolCallRequest("reference", "load_skill",
        {"name": "export-preview", "resource": "references/report-writing-spec.md"})],
        results=[ToolResult("reference", "load_skill", True, {"name": "export-preview",
            "resource": "references/report-writing-spec.md", "content": "撰写规格完整正文"})])
    history = [_skill_exchange("parent", "export-preview", "工作流程"), resource,
               exchange("large", "后续资料" * 2000)]
    messages = decode_history_messages(project_history(history, character_limit=500, keep_recent_exchanges=0))
    assert {message["tool_call_id"] for message in messages if message.get("tool_name") == "load_skill"} == {"parent", "reference"}


def _draft_exchange(call_id, revision_id, title):
    return tool_exchange_entry(content="", calls=[ToolCallRequest(
        call_id, "read_working_draft", {})],
        results=[ToolResult(call_id, "read_working_draft", True, {
            "working_revision_id": revision_id, "requirements_version": 1,
            "days": [{"day_index": 1, "items": [{"title": title}]}]})])


def test_stale_working_draft_read_is_not_pinned_after_successful_mutation():
    """成功编辑/需求变更后，旧完整工作稿读取不能继续当作当前状态钉住。"""
    old = _draft_exchange("draft-old", "rev-1", "旧版工作稿")
    edit = tool_exchange_entry(content="", calls=[ToolCallRequest(
        "edit-1", "update_activity", {"activity_id": "a1", "title": "新版工作稿"})],
        results=[ToolResult("edit-1", "update_activity", True, {
            "saved": True, "working_revision_id": "rev-2",
            "change_summary": {"changed_activities": [{"activity_id": "a1", "change": "updated"}]}})])
    history = [old, edit] + [exchange(i, "后续资料" * 2000) for i in range(4)]
    projected = project_history(history, character_limit=6000, keep_recent_exchanges=2)
    messages = decode_history_messages(projected)
    assert not [m for m in messages if m.get("tool_name") == "read_working_draft"]
    assert "旧版工作稿" not in json.dumps(projected, ensure_ascii=False)

    # 编辑后的新完整读取仍应被钉住一次，且旧读取不残留。
    fresh = _draft_exchange("draft-new", "rev-2", "新版工作稿")
    history = [old, edit, fresh] + [exchange(i, "后续资料" * 2000) for i in range(4)]
    projected = project_history(history, character_limit=6000, keep_recent_exchanges=2)
    messages = decode_history_messages(projected)
    reads = [m for m in messages if m.get("tool_name") == "read_working_draft"]
    assert len(reads) == 1
    content = json.loads(reads[0]["content"])
    assert content["working_revision_id"] == "rev-2"
    assert "旧版工作稿" not in json.dumps(projected, ensure_ascii=False)


def test_failed_mutation_keeps_latest_working_draft_pin():
    old = _draft_exchange("draft-old", "rev-1", "当前工作稿")
    failed = tool_exchange_entry(content="", calls=[ToolCallRequest(
        "edit-fail", "update_activity", {"activity_id": "a1"})],
        results=[ToolResult("edit-fail", "update_activity", False, {
            "kind": "position_chain_conflict"})])
    history = [old, failed] + [exchange(i, "后续资料" * 2000) for i in range(4)]
    projected = project_history(history, character_limit=6000, keep_recent_exchanges=2)
    messages = decode_history_messages(projected)
    reads = [m for m in messages if m.get("tool_name") == "read_working_draft"]
    assert len(reads) == 1
    assert json.loads(reads[0]["content"])["working_revision_id"] == "rev-1"


def test_latest_working_draft_read_is_pinned_once_after_age_out():
    old = _draft_exchange("draft-old", "rev-1", "旧版工作稿")
    new = _draft_exchange("draft-new", "rev-2", "最新工作稿")
    history = [old, new] + [exchange(i, "后续资料" * 2000) for i in range(4)]
    projected = project_history(history, character_limit=6000, keep_recent_exchanges=2)
    messages = decode_history_messages(projected)
    draft_messages = [message for message in messages
                      if message.get("tool_name") == "read_working_draft"]
    assert len(draft_messages) == 1
    assert draft_messages[0]["tool_call_id"] == "draft-new"
    content = json.loads(draft_messages[0]["content"])
    assert content["working_revision_id"] == "rev-2"
    assert content["days"][0]["items"][0]["title"] == "最新工作稿"
    assert "旧版工作稿" not in json.dumps(projected, ensure_ascii=False)


def test_pinned_working_draft_compacts_null_fields_within_existing_budget():
    """四日稿完整 JSON 超 24k，但去掉 null 后完整内容可钉在既有预算内。"""
    days = []
    for day in range(1, 5):
        items = [{
            "activity_id": f"a-{day}-{i}", "kind": "poi",
            "title": f"第{day}天活动{i}", "description": "安排说明" * 130,
            "start_time": f"{8 + i:02d}:00", "duration_minutes": 60,
            "place": None, "origin": None, "destination": None, "mode": None,
            "heritage_id": None, "route_record_id": None, "lodging_arrangement": None,
            "nights": None, "schedule": None, "time_note": None, "observation_ids": [],
        } for i in range(8)]
        days.append({"day_index": day, "items": items})
    draft = {"working_revision_id": "rev-4d", "requirements_version": 2,
             "days": days, "delivery": {"can_generate_report": True}, "findings": []}
    full_size = len(encoded(draft))
    compact = json.loads(json.dumps(draft))
    def strip_nulls(value):
        if isinstance(value, dict):
            return {key: strip_nulls(item) for key, item in value.items() if item is not None}
        if isinstance(value, list):
            return [strip_nulls(item) for item in value]
        return value
    assert full_size > 24000
    compact_size = len(encoded(strip_nulls(compact)))
    assert compact_size <= 24000
    entry = tool_exchange_entry(content="", calls=[ToolCallRequest(
        "draft-4d", "read_working_draft", {})],
        results=[ToolResult("draft-4d", "read_working_draft", True, draft)])
    history = [entry] + [exchange(i, "后续资料" * 1200) for i in range(4)]
    projected = project_history(history, character_limit=24000, keep_recent_exchanges=2)
    messages = decode_history_messages(projected)
    reads = [message for message in messages if message.get("tool_name") == "read_working_draft"]
    assert len(reads) == 1
    pinned = json.loads(reads[0]["content"])
    assert pinned["working_revision_id"] == "rev-4d" and len(pinned["days"]) == 4
    assert "null" not in json.dumps(pinned)
    assert len(encoded(pinned)) == compact_size


@pytest.mark.parametrize("description_repeats", [120, 350, 500])
def test_working_draft_pin_stays_within_projection_budget(description_repeats):
    """钉住上限跟随投影预算：常见三日稿（<=24k）保留，超预算长稿不突破上限。"""
    draft = {
        "working_revision_id": f"rev-{description_repeats}", "requirements_version": 2,
        "days": [
            {"day_index": day, "items": [
                {"activity_id": f"a-{day}-{i}", "kind": "poi",
                 "title": f"第{day}天活动{i}", "description": "安排说明" * description_repeats,
                 "start_time": f"{8 + i:02d}:00", "duration_minutes": 60}
                for i in range(4)
            ]} for day in range(1, 4)
        ],
    }
    budget = 24000
    size = len(encoded(draft))
    expected_pinned = size <= budget
    entry = tool_exchange_entry(content="", calls=[ToolCallRequest(
        "draft", "read_working_draft", {})],
        results=[ToolResult("draft", "read_working_draft", True, draft)])
    history = [entry] + [exchange(i, "后续资料" * 1200) for i in range(4)]
    projected = project_history(history, character_limit=budget, keep_recent_exchanges=2)
    messages = decode_history_messages(projected)
    reads = [message for message in messages if message.get("tool_name") == "read_working_draft"]
    if expected_pinned:
        assert len(reads) == 1 and reads[0]["tool_call_id"] == "draft"
        assert json.loads(reads[0]["content"])["working_revision_id"] == draft["working_revision_id"]
    else:
        assert not reads
        assert any("read_working_draft" in note for note in _notes(projected))


def test_non_mapping_history_entry_never_crashes_projection():
    """恢复后的 str 条目在任何投影分支都不崩溃。"""
    history = ["thinking str entry", exchange(1, "公开资料" * 3000)]
    result = project_history(history, character_limit=1000,
                             working_set_character_limit=0)
    assert isinstance(result, list) and result
    assert "thinking str entry" in result
