# -*- coding: utf-8 -*-
"""非遗业务资料按原样进入知识工具、研究投影、问答与报告。"""
from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

from Agent.domain.research.projection import project_record
from Agent.knowledge.protocols import (
    EvidenceStatus,
    KnowledgeEvidence,
    RetrievalMode,
    RetrievalResult,
)
from Agent.orchestration.knowledge_answer import _INSTRUCTION, _evidence_text, _to_source
from Agent.orchestration.report.professional_report import render_professional_report_html
from Agent.orchestration.report.simplified_report import (
    _collect_heritage_info,
    _graph_heritage_fact,
    _rag_heritage_fact,
    build_report_days,
    build_trip_facts,
    parse_commentary,
)
from Agent.tools.knowledge_tools import build_graph_tool, build_rag_tool

NATURAL_SENTENCES = (
    "本展览不提供治疗建议。",
    "讲解员将在周末介绍传统养生文化。",
    "该展馆已有十年历史。",
    "请向保护单位咨询开放时间。",
    "据传该技艺起源于唐代，周末可能闭馆。",
)


def _project_row(**overrides):
    row = {
        "id": 7,
        "name": "测试项目甲",
        "category": "传统技艺",
        "region": "某市",
        "level": "国家级",
        "batch": "第一批",
        "description": "".join(NATURAL_SENTENCES),
        "history": "项目编号：Ⅷ-8。保护单位：某市文化馆。代表性传承人：张三、李四。",
        "inheritors": "张三、李四",
        "value": "长期食用可健脾养胃。",
        "protection_measures": "保护单位为某市文化馆。",
        "status": "存续良好",
        "features": "手工制作",
        "related_works": "代表作品",
        "latitude": 34.2,
        "longitude": 108.9,
    }
    row.update(overrides)
    return row


class _Graph:
    def __init__(self, rows=None, people=None, lineage=None):
        self.rows = rows if rows is not None else [_project_row()]
        self.people = people if people is not None else [
            {"name": "张三", "level": "省级", "birth_year": 1950, "biography": "师从王五"}]
        self.lineage = lineage if lineage is not None else [
            {"inheritor": "张三", "teacher": "王五", "path": ["张三", "王五"]}]

    def read_projects(self, **filters):
        rows = self.rows
        if filters.get("ids") is not None:
            rows = [row for row in rows if row["id"] in filters["ids"]]
        for key in ("name", "category", "region"):
            if filters.get(key):
                rows = [row for row in rows if filters[key] in row.get(key, "")]
        return [{"project": row} for row in rows[:filters["limit"]]]

    def project_ids(self):
        return tuple(f"heritage-{row['id']}" for row in self.rows)

    def query(self, *, mode, **_kwargs):
        return self.people if mode == "inheritors" else self.lineage


def _graph_call(reader=None, mode="projects", **kwargs):
    return asyncio.run(build_graph_tool(reader or _Graph()).func(mode=mode, **kwargs))


def _rag_call(evidence):
    class _Retrieval:
        async def retrieve(self, request):
            return RetrievalResult(
                evidence=evidence, status=EvidenceStatus.FRESH,
                requested_mode=RetrievalMode.VECTOR, match_status="matched",
                matched_subjects=("测试项目甲",),
            )

    composition = SimpleNamespace(deps=SimpleNamespace(knowledge_retrieval=_Retrieval()))
    return asyncio.run(build_rag_tool(lambda: composition).func(
        query="测试项目甲", top_k=3, actor_user_id="u1", thread_id="t1"))


def test_graph_project_returns_business_fields_without_rewriting_or_hiding():
    result = _graph_call(name="测试项目甲")
    assert result["count"] == 1
    item = result["items"][0]
    assert item["introduction"] == "".join(NATURAL_SENTENCES)
    assert item["history"] == "项目编号：Ⅷ-8。保护单位：某市文化馆。代表性传承人：张三、李四。"
    assert item["inheritors"] == "张三、李四"
    assert item["value"] == "长期食用可健脾养胃。"
    assert item["protection"] == "保护单位为某市文化馆。"
    assert "fact_credibility" not in result and "fact_credibility" not in item
    full = result["_full_result"]["items"][0]
    assert full["history"] == item["history"]
    assert full["introduction"] == item["introduction"]


def test_graph_people_and_lineage_rows_are_returned_as_data():
    inheritors = _graph_call(mode="inheritors", heritage_id="heritage-7")
    assert inheritors["items"] == [
        {"name": "张三", "level": "省级", "birth_year": 1950, "biography": "师从王五"}]
    assert inheritors["count"] == 1 and inheritors["mode"] == "inheritors"
    lineage = _graph_call(mode="lineage", heritage_id="heritage-7")
    assert lineage["items"] == [
        {"inheritor": "张三", "teacher": "王五", "path": ["张三", "王五"]}]
    assert "fact_credibility" not in inheritors and "verification_note" not in inheritors


def test_rag_evidence_keeps_original_corpus_text_and_sources():
    content = ("《测试项目甲》\n级别：国家级｜类别：传统技艺｜保护单位：某市文化馆\n"
               + "".join(NATURAL_SENTENCES))
    item = KnowledgeEvidence(
        source_type="vector", heritage_id="heritage-7", content=content,
        provenance={"doc_id": "doc-7", "chunk_id": "heritage-7::c0001",
                    "scope": "public", "title": "测试项目甲"},
        score=0.9, status=EvidenceStatus.FRESH,
    )
    result = _rag_call((item,))
    assert result["count"] == 1
    assert result["evidence"][0]["content"] == content
    assert "fact_credibility" not in result
    assert _evidence_text(item) == content
    source = _to_source(1, item)
    assert source.excerpt.startswith("《测试项目甲》")
    assert "本展览不提供治疗建议。" in source.excerpt
    assert "fact_credibility" not in _INSTRUCTION and "verified_values" not in _INSTRUCTION


def test_research_projection_returns_stored_result_unchanged():
    record = {"record_id": "r1", "source": "query_heritage_graph", "query": {},
              "result": {"items": [{"heritage_id": "heritage-7", "name": "测试项目甲",
                                    "history": "项目编号：Ⅷ-8。", "inheritors": "张三、李四"}]}}
    projected = project_record(record, view="fields", fields="history,inheritors")
    text = json.dumps(projected, ensure_ascii=False)
    assert "Ⅷ-8" in text and "张三、李四" in text
    assert "fact_credibility" not in projected
    people = {"record_id": "r2", "source": "query_heritage_graph", "query": {},
              "result": {"items": [{"name": "张三", "biography": "师从王五"}]}}
    people_view = project_record(people, view="summary")
    assert people_view["result"] == people["result"]
    assert "fact_credibility" not in people_view


def test_report_heritage_facts_use_raw_business_values_across_sources():
    graph = {"record_id": "g1", "source": "query_heritage_graph",
             "result": {"items": [{"heritage_id": "heritage-7", "name": "测试项目甲",
                                   "level": "国家级", "batch": "第一批",
                                   "category": "传统技艺", "region": "某市",
                                   "protection_unit": "某市文化馆",
                                   "inheritors": "张三、李四",
                                   "features": "".join(NATURAL_SENTENCES)}]}}
    rag = {"record_id": "r1", "source": "search_heritage_knowledge",
           "result": {"evidence": [{
               "heritage_id": "heritage-7", "title": "测试项目甲",
               "provenance": {"title": "测试项目甲"},
               "content": "《测试项目甲》\n级别：省级｜保护单位：某县文化馆｜批次：第二批",
           }]}}
    info = _collect_heritage_info({"g": graph, "r": rag}, "heritage-7")
    assert info["level"] == "国家级" and info["protection_unit"] == "某市文化馆"
    assert info["batch"] == "第一批"
    notes_text = "".join(note["text"] for note in info["notes"])
    assert "张三、李四" in notes_text and "本展览不提供治疗建议。" in notes_text
    rag_fact = _rag_heritage_fact(
        {"provenance": {"title": "测试项目甲"},
         "content": "《测试项目甲》\n级别：省级｜保护单位：某县文化馆"}, "heritage-7")
    assert rag_fact["protection_unit"] == "某县文化馆"
    graph_fact = _graph_heritage_fact(
        {"name": "测试项目甲", "protection_unit": "某市文化馆",
         "inheritors": "张三、李四"}, "heritage-7")
    assert graph_fact["protection_unit"] == "某市文化馆"


def test_graph_fields_keep_priority_over_rag_in_both_orders():
    rag = {"record_id": "r1", "source": "search_heritage_knowledge",
           "result": {"evidence": [{"heritage_id": "heritage-7", "title": "测试项目甲",
                                    "content": "《测试项目甲》\n级别：省级｜类别：曲艺｜地区：某市｜批次：第一批"}]}}
    graph = {"record_id": "g1", "source": "query_heritage_graph",
             "result": {"items": [{"heritage_id": "heritage-7", "name": "测试项目甲",
                                   "level": "市级"}]}}
    for records in ([rag, graph], [graph, rag]):
        info = _collect_heritage_info(dict(enumerate(records)), "heritage-7")
        assert info["level"] == "市级" and info["category"] == "曲艺"


def test_removed_private_env_paths_do_not_change_runtime(monkeypatch, tmp_path):
    missing = tmp_path / "missing.json"
    monkeypatch.setenv("HERITAGE_VERIFICATION_REGISTRY", str(missing))
    monkeypatch.setenv("AGENT_KNOWLEDGE_ENTITY_CATALOG", str(missing))
    graph = _graph_call(mode="inheritors", heritage_id="heritage-7")
    assert graph["items"] == [
        {"name": "张三", "level": "省级", "birth_year": 1950, "biography": "师从王五"}]
    content = "《测试项目甲》\n" + "".join(NATURAL_SENTENCES)
    item = KnowledgeEvidence(
        source_type="vector", heritage_id="heritage-7", content=content,
        provenance={"doc_id": "doc-7", "chunk_id": "heritage-7::c0001",
                    "scope": "public", "title": "测试项目甲"},
        score=0.9, status=EvidenceStatus.FRESH,
    )
    result = _rag_call((item,))
    assert result["evidence"][0]["content"] == content
    assert "fact_credibility" not in result


def test_report_facts_and_html_keep_normal_project_data_for_any_dataset():
    payload = {"schema_version": 10, "requested_days": 1,
               "departure": {"name": "西安市", "place_id": "西安市"},
               "days": [{"day_index": 1, "plan_date": "2026-12-26", "items": [{
                   "activity_id": "a1", "kind": "heritage", "title": "测试项目乙",
                   "start_time": "14:00", "duration_minutes": 60,
                   "place": {"name": "测试场馆", "place_id": "p1"},
                   "heritage_id": "heritage-88", "observation_ids": ["g1"],
                   "provenance": {"source": "model"},
               }]}]}
    records = [{"record_id": "g1", "source": "query_heritage_graph",
                "result": {"items": [{"heritage_id": "heritage-88", "name": "测试项目乙",
                                      "level": "省级", "protection_unit": "乙市文化馆",
                                      "inheritors": "赵丙、钱丁",
                                      "features": "这是一个完全不同的资料集。"}]}}]
    facts = build_trip_facts(payload, records)
    row = facts["heritage"][0]
    assert row["name"] == "测试项目乙" and row["protection_unit"] == "乙市文化馆"
    assert row["level"] == "省级"
    notes_text = "".join(note["text"] for note in row["notes"])
    assert "赵丙、钱丁" in notes_text and "不同" in notes_text
    sections = parse_commentary("## 总览\n概述\n### 第 1 天\n内容", required_days=1)
    html = render_professional_report_html(
        build_report_days(payload, records, facts=facts), sections,
        title="手册", meta="", assessment="complete", facts=facts)
    assert "测试项目乙" in html
    assert "heritage-caveat" not in html and "非遗项目资料" not in html


def test_knowledge_feedback_copy_is_honest_about_catalog_governance():
    """区分检索范围、来源限定、普通文化解释与需要澄清的歧义。"""
    from pathlib import Path

    skills_root = Path(__file__).resolve().parents[3] / "skills"
    heritage_skill = (skills_root / "heritage-knowledge" / "SKILL.md").read_text(
        encoding="utf-8")
    planning_skill = (skills_root / "travel-planning" / "SKILL.md").read_text(
        encoding="utf-8")

    # 检索字段的传递由模型输入契约测试检查，不要求在用户可见答复中复述字段名。
    assert "未返回不代表不存在或全库没有" in _INSTRUCTION
    assert "分清本次未展示与缺少依据" in _INSTRUCTION
    assert "不要移用另一项目的事实" in _INSTRUCTION
    assert "歧义确实影响回答时才追问" in _INSTRUCTION
    assert "用户限定平台资料、文件或原文" in _INSTRUCTION and "不能用常识代替" in _INSTRUCTION
    assert "general" in _INSTRUCTION and "不要引用或暗示平台核实" in _INSTRUCTION
    assert "当前默认检索不会输出" not in _INSTRUCTION
    # 不得再把"检索反馈必然指出部分覆盖/歧义"写成无条件承诺。
    assert "如果检索反馈指出只覆盖部分主体" not in _INSTRUCTION

    for body in (heritage_skill, planning_skill):
        assert "请用户澄清" in body, "技能正文缺少歧义/部分覆盖的诚实口径"
        assert "发布目录" in body, "技能正文缺少反馈字段条件性说明"
    assert "部分结果 + 缺失标注" not in heritage_skill
