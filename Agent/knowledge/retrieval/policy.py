"""Locate explicitly requested provisions inside an identified public document."""
from __future__ import annotations

import re
from unicodedata import normalize

from Agent.knowledge.indexes.vector_index import ChunkHit

DOCUMENT_NUMBER = re.compile(r"[\u4e00-\u9fff]+〔\d{4}〕\d+号")
_ARTICLE = re.compile(r"第\s*([一二三四五六七八九十百千零〇]+|\d+)\s*条")
_HEADING = re.compile(r"^[^\S\n]*" + _ARTICLE.pattern, re.MULTILINE)
_DIGITS = "零一二三四五六七八九"


def _label(match: re.Match) -> str:
    """统一两位数以内的阿拉伯数字和中文条号，其他写法只做原文匹配。"""
    text = match[1]
    if text.isdecimal() and len(text) <= 2:
        tens, units = divmod(int(text), 10)
        text = (_DIGITS[tens] if tens > 1 else "") + ("十" if tens else "")
        text += _DIGITS[units] if units or not tens else ""
    return f"第{text}条"


def requested_articles(query: str) -> tuple[str, ...]:
    return tuple(dict.fromkeys(_label(m) for m in _ARTICLE.finditer(normalize("NFKC", query))))


def headings(text: str) -> list[str]:
    return [_label(m) for m in _HEADING.finditer(normalize("NFKC", text))]


def provision_candidates(query, analysis, hits) -> set[str]:
    """项目名可能比政策简称更早命中。用题中地区、项目及条首交叉寻找文件线索。"""
    if not analysis.region_terms or analysis.hints:
        return set()
    labels = set(requested_articles(query))
    if not labels:
        return set()
    names = [s.name.partition("（")[0] for s in analysis.subjects if s.kind == "project"]
    docs = set()
    for hit in hits:
        chunk = hit.chunk
        title = chunk.metadata.get("title") or ""
        if (chunk.doc_id.startswith("policies-") and chunk.doc_id not in docs
                and all(region in title for region in analysis.region_terms)
                and any(name and name in title for name in names)
                and labels.intersection(headings(chunk.content))):
            docs.add(chunk.doc_id)
    return docs


def locate_provisions(hits: list[ChunkHit], query: str, docs: set[str]) -> list[ChunkHit]:
    """在真实的可见候选里优先保留条首，再补可能跨窗的后文。不拼接或改写出处。"""
    labels = requested_articles(query)
    number = DOCUMENT_NUMBER.search(query)
    if not (labels or number):
        return hits
    starts, following = set(), set()
    for hit in hits:
        chunk = hit.chunk
        if chunk.doc_id not in docs:
            continue
        if number and chunk.chunk_index == 0:
            starts.add(chunk.chunk_id)
        found = headings(chunk.content) if labels else []
        if any(label in found for label in labels):
            starts.add(chunk.chunk_id)
            if found[-1] in labels:
                following.add((chunk.doc_id, chunk.chunk_index + 1))
    if not starts:
        return hits

    # 条首、可能的续段和普通候选按层排序。层内沿用融合分，供上下文按分数校验。
    span = max(hit.score for hit in hits)

    def prioritize(hit):
        chunk = hit.chunk
        if chunk.chunk_id in starts:
            return ChunkHit(chunk, hit.score + 2 * span)
        if (chunk.doc_id, chunk.chunk_index) in following:
            return ChunkHit(chunk, hit.score + span)
        return hit

    return sorted(map(prioritize, hits), key=lambda hit: -hit.score)
