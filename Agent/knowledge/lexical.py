"""Deterministic lexical recall for short Chinese and Latin knowledge queries."""
from collections import Counter
import math
import re


#: 检索短语中的泛化描述词：整词去掉后只保留查询主体，避免“历史/技艺/特色”
#: 等词面撞到任意文档就冒充有证据。仅用于召回相关性门槛，不改语料正文。
#: 单字虚词只在短语首尾剥离，不删正文名称内部的字（如“太和山”保持完整）。
_QUERY_STOPWORDS = re.compile(
    r"(?:历史|技艺|特色|工艺|特点|文化|传统|非遗|介绍|区别|什么|怎么|如何|"
    r"有哪些|哪些|内容|资料|信息|情况|详情|分布|传承|包括|以及|主要|可以|"
    r"是否|有没有|一下|说说|讲讲|请问|详细|具体|相关|方面|知识|了解|知道|"
    r"看看|给我|帮我)")
_EDGE_PARTICLES = re.compile(
    r"^(?:的|了|与|和|有|是|在|吗|呢|吧|请|问|哪|些|什|么)+|"
    r"(?:的|了|与|和|有|是|在|吗|呢|吧)+$")
_SPLIT = re.compile(r"[\s，。！？、,.!?：:；;（）()\[\]【】]+")


def terms(text):
    tokens = []
    for word in re.findall(r"[a-z0-9]+|[\u3400-\u9fff\U00020000-\U0003134f]+", text.lower()):
        if word.isascii() or len(word) == 1:
            tokens.append(word)
        else:
            tokens.extend(word[i:i + 2] for i in range(len(word) - 1))
    return frozenset(tokens)


def subject_terms(text):
    """查询主体词：按空白/标点分词后去掉泛化描述词，再取中文 bigram。"""
    parts = []
    for part in _SPLIT.split(str(text or "").lower()):
        cleaned = _QUERY_STOPWORDS.sub("", part)
        cleaned = _EDGE_PARTICLES.sub("", cleaned)
        if cleaned:
            parts.append(cleaned)
    return terms(" ".join(parts))


def lexical_hits(chunks, query, top_k, allowed_scopes):
    from .vector_index import ChunkHit

    candidates = [(chunk, terms(chunk.content + " " + str(chunk.metadata.get("title", ""))))
                  for chunk in chunks if chunk.metadata.get("scope") in allowed_scopes]
    wanted = subject_terms(query)
    if not wanted or not candidates:
        return []
    frequency = Counter(term for _, words in candidates for term in words & wanted)
    present = {term for term in wanted if frequency[term] > 0}
    if not present:
        return []
    weights = {term: math.log(1 + (len(candidates) + 0.5) / (frequency[term] + 0.5))
               for term in present}
    total = sum(weights.values())
    # 查询主体里最关键的（IDF 最高）1-2 个词必须在同一文档的检索范围中出现；
    # 防止文档只撞到“凤翔”“历史”等单个词面或泛化词就被当作命中。
    ranked = sorted(present, key=lambda term: (-weights[term], term))
    required = set(ranked[:2])
    doc_words = {}
    for chunk, words in candidates:
        doc_id = getattr(chunk, "doc_id", None) or chunk.chunk_id
        doc_words.setdefault(doc_id, set()).update(words & present)
    eligible_docs = {doc_id for doc_id, words in doc_words.items() if required <= words}
    if not eligible_docs:
        return []
    hits = []
    for chunk, words in candidates:
        doc_id = getattr(chunk, "doc_id", None) or chunk.chunk_id
        if doc_id not in eligible_docs:
            continue
        matched = words & present
        if not matched:
            continue
        hits.append(ChunkHit(chunk, sum(weights[term] for term in matched) / total))
    return sorted(hits, key=lambda hit: (-hit.score, hit.chunk.chunk_id))[:top_k]
