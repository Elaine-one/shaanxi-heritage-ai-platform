# -*- coding: utf-8 -*-
"""非遗名录事实可信度降级：通用规则测试（不绑定具体项目/正确编号）。"""
from __future__ import annotations

from Agent.domain.research.fact_credibility import (
    FACT_CREDIBILITY_NOTE,
    UNVERIFIED_INHERITORS_PLACEHOLDER,
    UNVERIFIED_NUMBER_PLACEHOLDER,
    UNVERIFIED_PROTECTION_PLACEHOLDER,
    credibility_metadata,
    extract_heritage_facts,
    normalize_roman_number,
    sanitize_heritage_payload,
    sanitize_heritage_text,
)


def test_normalize_roman_number_accepts_unicode_and_dash_variants():
    assert normalize_roman_number("Ⅷ—126") == "VIII-126"
    assert normalize_roman_number("VIII-21") == "VIII-21"
    assert normalize_roman_number("Ⅷ - 8") == "VIII-8"


def test_unverified_heritage_values_are_redacted_without_hardcoding_project():
    text = (
        "项目编号：VIII-21。保护单位：某市某区非物质文化遗产保护中心。"
        "代表性传承人：张三、李四。艺术特色鲜明。"
    )
    sanitized = sanitize_heritage_text(text)
    assert "VIII-21" not in sanitized
    assert "张三" not in sanitized and "李四" not in sanitized
    assert "某市某区非物质文化遗产保护中心" not in sanitized
    assert UNVERIFIED_NUMBER_PLACEHOLDER in sanitized
    assert UNVERIFIED_PROTECTION_PLACEHOLDER in sanitized
    assert UNVERIFIED_INHERITORS_PLACEHOLDER in sanitized
    assert "艺术特色鲜明" in sanitized


def test_standalone_number_and_unicode_number_are_redacted():
    assert "Ⅷ-8" not in sanitize_heritage_text("平台记录为Ⅷ-8，尚未核验")
    assert "VIII-77" not in sanitize_heritage_text("平台记录为VIII-77，尚未核验")


def test_conflicting_numbers_are_marked_conflict_and_still_redacted():
    text = "一处写编号VIII-21，另一处写编号Ⅷ-8，二者不一致"
    facts = extract_heritage_facts(text)
    assert set(facts.official_numbers) == {"VIII-21", "VIII-8"}
    meta = credibility_metadata(text)
    assert meta["status"] == "conflict"
    assert meta["number_conflict"] is True
    sanitized = sanitize_heritage_text(text)
    assert "VIII-21" not in sanitized and "Ⅷ-8" not in sanitized


def test_payload_sanitization_preserves_structure_and_adds_note():
    payload = {
        "heritage_id": "heritage-1",
        "name": "某项目",
        "inheritors": "张三、李四",
        "protection_unit": "某保护中心",
        "history": "编号VIII-21，另有说明。",
        "items": [{"heritage_id": "heritage-2", "name": "另一项目", "introduction": "编号Ⅷ-77"}],
    }
    cleaned = sanitize_heritage_payload(payload)
    assert cleaned["name"] == "某项目"
    assert cleaned["inheritors"] == UNVERIFIED_INHERITORS_PLACEHOLDER
    assert cleaned["protection_unit"] == UNVERIFIED_PROTECTION_PLACEHOLDER
    assert "VIII-21" not in cleaned["history"]
    assert "Ⅷ-77" not in cleaned["items"][0]["introduction"]
    assert cleaned["fact_credibility"]["status"] == "unverified"
    assert cleaned["fact_credibility"]["note"] == FACT_CREDIBILITY_NOTE
    # 入参不被修改
    assert payload["inheritors"] == "张三、李四"
    assert "VIII-21" in payload["history"]


def test_protection_narrative_keeps_useful_text_and_only_redacts_facts():
    """图谱画像的 protection 是保护措施叙述，不是保护单位整值字段。"""
    payload = {
        "heritage_id": "heritage-1", "name": "某项目",
        "protection": "1. 名录保护：编号VIII-21；保护单位为某市文化馆。2. 建设传习所。",
    }
    cleaned = sanitize_heritage_payload(payload)
    text = cleaned["protection"]
    assert "建设传习所" in text
    assert "VIII-21" not in text
    assert "某市文化馆" not in text
    assert UNVERIFIED_NUMBER_PLACEHOLDER in text
    assert UNVERIFIED_PROTECTION_PLACEHOLDER in text


def test_text_sanitization_is_idempotent_across_layers():
    """工具→研究记录→报告会多次降级同一文本，占位不得被二次替换损坏。"""
    text = (
        "编号VIII-21；保护单位：某市文化馆；代表性传承人：张三。"
        "艺术特色鲜明。"
    )
    once = sanitize_heritage_text(text)
    twice = sanitize_heritage_text(once)
    assert twice == once
    assert once.count(UNVERIFIED_NUMBER_PLACEHOLDER) == 1
    assert once.count(UNVERIFIED_PROTECTION_PLACEHOLDER) == 1
    assert once.count(UNVERIFIED_INHERITORS_PLACEHOLDER) == 1
    assert "艺术特色鲜明" in twice


def test_knowledge_answer_evidence_and_source_excerpt_are_sanitized():
    from Agent.knowledge.protocols import EvidenceStatus, KnowledgeEvidence
    from Agent.orchestration.knowledge_answer import _safe_evidence_text, _to_source

    item = KnowledgeEvidence(
        source_type="vector", heritage_id="heritage-1",
        content="【项目简介】编号VIII-21，保护单位：某保护中心。艺术特色鲜明。",
        provenance={"title": "某项目"}, score=1.0,
        status=EvidenceStatus.FRESH,
    )
    text = _safe_evidence_text(item)
    assert "VIII-21" not in text
    assert "某保护中心" not in text
    assert "艺术特色鲜明" in text
    source = _to_source(1, item)
    assert "VIII-21" not in source.excerpt
    assert "某保护中心" not in source.excerpt


def test_legacy_research_record_projection_sanitizes_heritage_facts():
    from Agent.domain.research.projection import project_record

    row = {
        "record_id": "rec-1", "source": "query_heritage_graph", "query": {},
        "result": {"result": {"items": [{
            "heritage_id": "heritage-1", "name": "某项目",
            "history": "编号VIII-21，保护单位：某中心。",
        }]}},
    }
    view = project_record(row, view="fields", fields="history")
    text = __import__("json").dumps(view, ensure_ascii=False)
    assert "VIII-21" not in text
    assert "某中心" not in text
    assert view.get("fact_credibility", {}).get("status") == "unverified"
    assert "official_number" in view["fact_credibility"]["redacted_fields"]
    assert "protection_unit" in view["fact_credibility"]["redacted_fields"]


def test_projection_metadata_detects_conflict_within_same_project():
    from Agent.domain.research.projection import project_record

    row = {
        "record_id": "rec-conflict", "source": "query_heritage_graph", "query": {},
        "result": {"result": {"items": [{
            "heritage_id": "heritage-1", "name": "某项目",
            "history": "一处写VIII-21，另一处写Ⅷ-8。",
        }]}},
    }
    view = project_record(row, view="summary")
    meta = view["fact_credibility"]
    assert meta["status"] == "conflict"
    assert meta["number_conflict"] is True


def test_payload_metadata_does_not_treat_different_projects_as_conflict():
    from Agent.domain.research.fact_credibility import credibility_metadata_for_payload

    meta = credibility_metadata_for_payload([
        {"heritage_id": "heritage-1", "name": "项目甲", "history": "编号VIII-8"},
        {"heritage_id": "heritage-2", "name": "项目乙", "history": "编号VIII-77"},
    ])
    assert meta["number_conflict"] is False
    assert "official_number" in meta["redacted_fields"]


def test_ambiguous_non_heritage_roman_ids_are_not_over_redacted():
    for text in ("用C-14测年判断年代", "型号X-1的相机", "参考I-2说明"):
        assert sanitize_heritage_text(text) == text
    # 带「编号」标签时仍按名录事实降级。
    assert "X-1" not in sanitize_heritage_text("项目编号X-1，待核实")


def test_generic_mention_of_inheritance_is_not_treated_as_name_list():
    text = "传承人是非物质文化遗产活态保护的重要力量。"
    assert sanitize_heritage_text(text) == text
