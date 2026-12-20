# -*- coding: utf-8 -*-
"""非遗名录事实可信度保护（兼容导入层）。

实现位于仓库根 ``shared/fact_policy.py``，由 Agent 与 Django 后端共用：
默认未核验字段降级占位，私有核验注册表（仓库外）中的已核验字段正常展示，
冲突字段以官方值纠正或降级。原始语料、数据库与历史记录不被修改。
"""

from __future__ import annotations

from shared.fact_policy import (
    FACT_CREDIBILITY_NOTE,
    FACT_CREDIBILITY_SHORT_NOTE,
    FACT_CREDIBILITY_VERIFIED_NOTE,
    UNVERIFIED_HEALTH_PLACEHOLDER,
    UNVERIFIED_IDENTITY_PLACEHOLDER,
    UNVERIFIED_INHERITORS_PLACEHOLDER,
    UNVERIFIED_NUMBER_PLACEHOLDER,
    UNVERIFIED_ORIGIN_PLACEHOLDER,
    UNVERIFIED_PROTECTION_PLACEHOLDER,
    HeritageFactExtraction,
    credibility_metadata,
    credibility_metadata_for_payload,
    extract_heritage_facts,
    normalize_roman_number,
    project_graph_people,
    sanitize_heritage_evidence_text,
    sanitize_heritage_payload,
    sanitize_heritage_record,
    sanitize_heritage_text,
)

__all__ = [
    "FACT_CREDIBILITY_NOTE",
    "FACT_CREDIBILITY_SHORT_NOTE",
    "FACT_CREDIBILITY_VERIFIED_NOTE",
    "UNVERIFIED_NUMBER_PLACEHOLDER",
    "UNVERIFIED_PROTECTION_PLACEHOLDER",
    "UNVERIFIED_INHERITORS_PLACEHOLDER",
    "UNVERIFIED_HEALTH_PLACEHOLDER",
    "UNVERIFIED_ORIGIN_PLACEHOLDER",
    "UNVERIFIED_IDENTITY_PLACEHOLDER",
    "HeritageFactExtraction",
    "normalize_roman_number",
    "project_graph_people",
    "extract_heritage_facts",
    "sanitize_heritage_text",
    "sanitize_heritage_evidence_text",
    "sanitize_heritage_payload",
    "sanitize_heritage_record",
    "credibility_metadata",
    "credibility_metadata_for_payload",
]
