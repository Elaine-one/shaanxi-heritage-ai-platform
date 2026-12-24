# -*- coding: utf-8 -*-
"""字段级核验注册表与展示策略（合成数据，不绑定真实项目）。"""
from __future__ import annotations

import json

from shared.fact_policy import (
    UNVERIFIED_HEALTH_PLACEHOLDER,
    UNVERIFIED_INHERITORS_PLACEHOLDER,
    UNVERIFIED_NUMBER_PLACEHOLDER,
    UNVERIFIED_ORIGIN_PLACEHOLDER,
    credibility_metadata_for_payload,
    load_registry,
    sanitize_heritage_payload,
    sanitize_heritage_record,
    sanitize_heritage_text,
)


def _registry(tmp_path, projects):
    path = tmp_path / "registry.json"
    path.write_text(json.dumps({
        "schema_version": "heritage-verification-v1",
        "projects": projects,
    }, ensure_ascii=False), encoding="utf-8")
    return load_registry(path, strict=True)


def test_unverified_text_still_redacts_bracket_structure_and_health_origin():
    text = (
        "张和平（省级代表性传承人：张三；张江（省级代表性传承人：李四））。"
        "据传该技艺起源于唐代。"
        "该产品润肠通便有效率81.3%，痰液稀释有效率超过75%。"
    )
    cleaned = sanitize_heritage_text(text)
    assert "张三" not in cleaned and "李四" not in cleaned
    assert cleaned.count(UNVERIFIED_INHERITORS_PLACEHOLDER) == 2
    # 括号与分隔符结构保留，不吞掉后续传承人
    assert "张和平（省级代表性传承人：" in cleaned
    assert "；张江（省级代表性传承人：" in cleaned
    assert "））" in cleaned
    # 有“据传”归因的传说表述不被当作确定事实删除
    assert "据传该技艺起源于唐代" in cleaned
    assert "81.3%" not in cleaned and "超过75%" not in cleaned
    assert UNVERIFIED_HEALTH_PLACEHOLDER in cleaned


def test_unverified_common_origin_health_and_inheritor_phrases_are_redacted():
    text = (
        "凤翔木版年画始于唐宋，盛于明清，距今已有两千余年。"
        "市级传承人梁志民(程勤祥弟子)继续推动。"
        "长期食用可健脾养胃、补血明目。"
        "据传该技艺起源于唐代。"
    )
    cleaned = sanitize_heritage_text(text, heritage_id="heritage-999")
    assert "始于唐宋" not in cleaned and "盛于明清" not in cleaned
    assert "两千余年" not in cleaned
    assert "梁志民" not in cleaned
    assert "健脾养胃" not in cleaned and "补血明目" not in cleaned
    assert UNVERIFIED_ORIGIN_PLACEHOLDER in cleaned
    assert UNVERIFIED_HEALTH_PLACEHOLDER in cleaned
    assert UNVERIFIED_INHERITORS_PLACEHOLDER in cleaned
    # 有明确传闻归因的句子保留，不被当成确定事实删除。
    assert "据传该技艺起源于唐代" in cleaned


def test_verified_fields_display_normally_and_unknown_number_is_not_leaked(tmp_path):
    reg = _registry(tmp_path, {
        "heritage-7": {
            "fields": {
                "official_number": {
                    "status": "verified", "value": "Ⅷ-8",
                    "accepted": ["Ⅷ-8", "VIII-8"],
                    "source": {"url": "https://example.test/official", "verified_at": "2026-12-20"},
                },
                "protection_unit": {
                    "status": "verified", "value": "某市文化馆",
                    "accepted": ["某市文化馆"],
                },
                "inheritors": {
                    "status": "verified", "value": "王五、赵六",
                    "accepted": ["王五、赵六"],
                },
            },
            "identity": {
                "official_name": {"status": "verified", "value": "某官方项目名"},
                "level": {"status": "verified", "value": "国家级"},
            },
        },
    })
    text = (
        "项目编号：Ⅷ-8。保护单位：某市文化馆。代表性传承人：王五、赵六。"
        "另一处误写编号Ⅷ-21。"
    )
    cleaned = sanitize_heritage_text(text, heritage_id="heritage-7", registry=reg)
    assert "Ⅷ-8" in cleaned and "某市文化馆" in cleaned and "王五、赵六" in cleaned
    # 已核验字段不接受的其他编号仍会被替换，不能借 verified 状态泄漏
    assert "Ⅷ-21" not in cleaned
    assert cleaned.count("Ⅷ-8") >= 2
    record = sanitize_heritage_record(
        {"name": "某项目"}, heritage_id="heritage-7", registry=reg)
    assert record["official_name"] == "某官方项目名"


def test_conflict_uses_canonical_official_value_and_marks_metadata(tmp_path):
    reg = _registry(tmp_path, {
        "heritage-9": {
            "fields": {
                "official_number": {
                    "status": "conflict", "value": "Ⅷ-8",
                    "observed": ["VIII-21"],
                    "source": {"url": "https://example.test/official"},
                },
                "health_claims": {"status": "unverified"},
            },
            "identity": {
                "batch": {
                    "status": "conflict", "value": "国家级第一批（2006年）",
                    "observed": ["国家级第二批（2008年）"],
                },
            },
        },
    })
    record = {
        "id": 9, "name": "某项目", "history": "项目编号VIII-21。",
        "batch": "国家级第二批（2008年）",
        "value": "润肠通便有效率81.3%。",
        "inheritors": "张三、李四",
    }
    cleaned = sanitize_heritage_record(record, heritage_id="heritage-9", registry=reg)
    assert "Ⅷ-8" in cleaned["history"] and "VIII-21" not in cleaned["history"]
    assert cleaned["batch"] == "国家级第一批（2006年）"
    assert "81.3%" not in cleaned["value"]
    assert cleaned["inheritors"] == UNVERIFIED_INHERITORS_PLACEHOLDER
    meta = cleaned["fact_credibility"]
    assert meta["status"] == "conflict"
    assert "official_number" in meta["conflict_fields"]
    assert "official_number" in meta["redacted_fields"]
    assert "batch" in meta["identity_conflict_fields"]
    assert meta["verified_values"]["official_number"] == "Ⅷ-8"


def test_record_without_id_uses_explicit_heritage_id_for_metadata(tmp_path):
    reg = _registry(tmp_path, {
        "heritage-9": {"fields": {"official_number": {
            "status": "conflict", "value": "Ⅷ-8", "observed": ["VIII-21"],
        }}},
    })
    cleaned = sanitize_heritage_record(
        {"name": "某项目", "history": "项目编号VIII-21。"},
        heritage_id="heritage-9", registry=reg,
    )
    assert "Ⅷ-8" in cleaned["history"]
    assert cleaned["fact_credibility"]["status"] == "conflict"
    assert "official_number" in cleaned["fact_credibility"]["conflict_fields"]


def test_whole_value_fields_are_reported_in_redacted_metadata():
    meta = credibility_metadata_for_payload({
        "heritage_id": "heritage-1", "name": "某项目",
        "protection_unit": "某保护中心", "inheritors": "张三、李四",
    })
    assert "protection_unit" in meta["redacted_fields"]
    assert "inheritors" in meta["redacted_fields"]
    assert meta["status"] == "unverified"


def test_origin_claim_unverified_is_redacted_but_verified_passes(tmp_path):
    reg = _registry(tmp_path, {
        "heritage-3": {"fields": {"origin_era": {"status": "verified", "value": "唐代"}}},
    })
    text = "该技艺创烧于唐代，宋代达到鼎盛。"
    assert UNVERIFIED_ORIGIN_PLACEHOLDER in sanitize_heritage_text(
        text, heritage_id="heritage-3", registry=_registry(tmp_path, {}))
    assert sanitize_heritage_text(text, heritage_id="heritage-3", registry=reg) == text


def test_payload_sanitization_is_idempotent_with_registry(tmp_path):
    reg = _registry(tmp_path, {
        "heritage-9": {"fields": {"official_number": {"status": "conflict", "value": "Ⅷ-8"}}},
    })
    payload = {"heritage_id": "heritage-9", "name": "某项目", "history": "项目编号VIII-21。"}
    once = sanitize_heritage_payload(payload, registry=reg)
    twice = sanitize_heritage_payload(once, registry=reg)
    assert "Ⅷ-8" in once["history"]
    assert twice["history"] == once["history"]
    assert twice["fact_credibility"]["status"] == "conflict"


def test_record_sanitization_is_fully_idempotent_with_placeholder_metadata(tmp_path):
    reg = _registry(tmp_path, {
        "heritage-9": {
            "fields": {
                "official_number": {"status": "verified", "value": "Ⅷ-8"},
                "health_claims": {"status": "unverified"},
            },
        },
    })
    record = {
        "id": 9, "name": "某项目", "official_number": "Ⅷ-8",
        "value": "长期食用可健脾养胃。",
        "inheritors": "张三(省级传承人,1960年生)；李四(市级传承人)",
        "description": "传承人张三长期从事制作。",
    }
    once = sanitize_heritage_record(record, heritage_id="heritage-9", registry=reg)
    twice = sanitize_heritage_record(once, heritage_id="heritage-9", registry=reg)
    assert twice == once


def test_known_inheritor_names_are_redacted_from_narrative_only():
    record = {
        "id": 1, "name": "某项目",
        "inheritors": "张三(省级传承人,1960年生)",
        "description": "传承人张三制作作品。支持传承人收徒传艺。",
    }
    cleaned = sanitize_heritage_record(record, heritage_id="heritage-1", registry={})
    assert "张三" not in cleaned["description"]
    assert "〔人名未核验〕" in cleaned["description"]
    # 非人名的普通“传承人”表述保留，避免整句误删。
    assert "支持传承人收徒传艺" in cleaned["description"]
    assert cleaned["inheritors"] == UNVERIFIED_INHERITORS_PLACEHOLDER


def test_registry_inheritor_names_are_redacted_in_rag_chunk(tmp_path):
    reg = _registry(tmp_path, {
        "heritage-13": {"inheritor_names": ["杨同喜", "王振华"]},
    })
    text = (
        "制作可使用竹、玉、牛皮、麻绳等材料。"
        "传承人杨同喜制作九连环。2005年春节,杨同喜在西安庙会表演。"
        "2024年杨同喜正式收徒王振华。"
    )
    cleaned = sanitize_heritage_text(text, heritage_id="heritage-13", registry=reg)
    assert "杨同喜" not in cleaned and "王振华" not in cleaned
    assert "牛皮、麻绳" in cleaned
    assert "〔人名未核验〕" in cleaned


def test_unverified_inheritor_section_is_fail_closed_even_for_unparsed_names():
    text = "【传承人】第一代(1921-1947年生):马有弟、马孝娃、马存弟、马虎哲等14人。"
    cleaned = sanitize_heritage_text(text, heritage_id="heritage-4")
    assert "马有弟" not in cleaned and "马孝娃" not in cleaned
    assert cleaned.startswith("【传承人】" + UNVERIFIED_INHERITORS_PLACEHOLDER)
