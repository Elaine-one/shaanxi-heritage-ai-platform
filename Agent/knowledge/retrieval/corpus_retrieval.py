# -*- coding: utf-8 -*-
"""Published-corpus retrieval: scoped lexical/vector recall, fusion and evidence.

VECTOR is the only implemented retrieval mode in the public protocol; the
GRAPH/HYBRID enum values are unimplemented placeholders and are rejected by
``retrieve``. Graph facts are served by the standalone ``query_heritage_graph``
tool, not fused into this retrieval. Errors propagate to the Harness boundary.
"""

from __future__ import annotations

import asyncio
import math
import re
from collections import Counter
from dataclasses import replace

from Agent.knowledge.capability import (
    PRODUCTION_EMBEDDING_MARKER,
    has_production_marker,
)
from Agent.knowledge.indexes.embeddings import EmbeddingProvider
from Agent.knowledge.retrieval.entity_catalog import EntityCatalog, SubjectAnalysis, SubjectMatch
from Agent.knowledge.retrieval.lexical import (
    needs_context, primary_subject_fragments, starts_new_topic, subject_fragments, subject_terms, terms,
)
from Agent.knowledge.retrieval.policy import (
    headings, locate_provisions, provision_candidates, requested_articles,
)
from Agent.knowledge.protocols import (
    EvidenceStatus,
    KnowledgeEvidence,
    RetrievalMode,
    RetrievalRequest,
    RetrievalResult,
)
from Agent.knowledge.indexes.vector_index import ChunkHit, VectorKnowledgeIndex


__all__ = ["DEFAULT_ALLOWED_SCOPES", "CorpusKnowledgeRetriever"]

#: 默认可见 scope；语料未标注 scope 时同样不可见（fail-closed）。
DEFAULT_ALLOWED_SCOPES: frozenset[str] = frozenset({"public"})

# 字段名本身不证明实体存在；例如两段资料都含“申报地”不能证明它们属于同个项目。
_FIELD_TERMS = terms("申报地区 申报单位 保护单位 名录编号 个人编号 认定批次 代表性传承人")


class CorpusKnowledgeRetriever:
    """Fuse public text evidence using deterministic ranks and bounded diversity.

    Relevance thresholds are calibrated for the local BGE corpus; callers can
    supply different thresholds when evaluating another embedding model.
    """

    production_knowledge_retrieval = True

    def __init__(
        self,
        *,
        embedding_provider: EmbeddingProvider,
        index: VectorKnowledgeIndex,
        allowed_scopes: frozenset[str] | None = None,
        min_semantic_score: float = 0.78,
        min_lexical_score: float = 0.25,
        catalog: EntityCatalog | None = None,
        entity_catalog: EntityCatalog | None = None,
    ) -> None:
        self._embedding = embedding_provider
        self._index = index
        injected = entity_catalog if entity_catalog is not None else catalog
        self._catalog = injected if injected is not None else EntityCatalog()
        self._allowed_scopes = (
            allowed_scopes if allowed_scopes is not None else DEFAULT_ALLOWED_SCOPES
        )
        if not self._allowed_scopes:
            raise ValueError("allowed_scopes 不得为空集")
        if not 0 <= min_semantic_score <= 1 or not 0 <= min_lexical_score <= 1:
            raise ValueError("相关性阈值必须在 0 到 1 之间")
        self._min_semantic_score = min_semantic_score
        self._min_lexical_score = min_lexical_score

    @property
    def production_semantic_embedding(self) -> bool:
        """透传注入 provider 的生产语义嵌入声明（capability 校验依据）。"""
        return has_production_marker(self._embedding, PRODUCTION_EMBEDDING_MARKER)

    @property
    def _catalog_is_governed(self) -> bool:
        return bool(self._catalog.entries)

    def _subject_analysis(self, query: str) -> SubjectAnalysis:
        context, current = self._catalog.split_context(query)
        analysis = self._catalog.analyze(current)
        # 明确新主体通常切换话题；指代词和新主体并列时保留比较双方。
        comparison = any(
            pronoun + join in current or join + pronoun in current
            for pronoun in ("它", "他", "她", "前者", "后者")
            for join in ("和", "跟", "与")
        )
        if not context or starts_new_topic(current) or ((analysis.subjects or analysis.hints) and not comparison):
            return analysis
        selector = current
        for previous in reversed(context.splitlines()):
            prior = self._catalog.analyze(previous, origin="context")
            if not prior.subjects:
                if prior.hints or not needs_context(previous):
                    break
                if "前者" not in selector and "后者" not in selector:
                    selector = previous
                continue
            subjects = prior.subjects
            if len(subjects) == 2 and subjects[0].kind == subjects[1].kind and "它们" not in current:
                if "前者" in selector and "后者" not in selector:
                    subjects = subjects[:1]
                elif "后者" in selector and "前者" not in selector:
                    subjects = subjects[1:]
            keys = {(s.kind, s.name) for s in analysis.subjects}
            subjects = tuple(s for s in subjects if (s.kind, s.name) not in keys)
            return replace(analysis, subjects=subjects + analysis.subjects, generic=False)
        return analysis

    def _project_group(self, project_ids: set[str], doc_ids: set[str],
                       *, related: bool = True) -> set[str]:
        """取快照明确关联的报道。报道不计作项目本身。"""
        docs = set(doc_ids)
        if related:
            for key in project_ids:
                docs.update(self._catalog.entry(key).related_docs)
        return docs

    async def _candidates(self, query, top_k, project_ids, doc_ids):
        candidate_count = min(128, max(24, top_k * 12))
        vector = await self._embedding.embed_query(query)
        dense, lexical = await asyncio.gather(
            self._index.query(vector, top_k=candidate_count, allowed_scopes=self._allowed_scopes),
            self._index.lexical_query(query, top_k=candidate_count, allowed_scopes=self._allowed_scopes),
        )

        def visible(chunk):
            metadata = chunk.metadata
            return (metadata.get("scope") in self._allowed_scopes
                    and (metadata.get("heritage_id") is None or isinstance(metadata["heritage_id"], str))
                    and (metadata.get("title") is None or isinstance(metadata["title"], str)))

        dense = [hit for hit in dense if visible(hit.chunk)]
        lexical = [hit for hit in lexical if visible(hit.chunk)]
        # 目录等值查找独立于两路全库排名；只接受当前作用域内实际存在的分块。
        lookup = getattr(self._index, "bound_chunks", None)
        extra = []
        if lookup and (project_ids or doc_ids):
            chunks = await lookup(project_ids, doc_ids, allowed_scopes=self._allowed_scopes)
            extra = [chunk for chunk in chunks if visible(chunk)]
        return dense, lexical, extra

    @staticmethod
    def _descriptive_match(text: str, focus: frozenset[str], primary: tuple[str, ...]) -> bool:
        """没有目录归属时要求正文交叉印证，孤立地域、类别及连续的局部近名不够。"""
        # 同一列举在口语里常省略顿号。只合并列举分隔符，不跨句构造新词。
        text = text.replace("、", "")
        overlap = focus & terms(text)
        if len(overlap) < 2:
            return False
        for phrase in primary:
            if phrase in text:
                return True
            if overlap <= terms(phrase):
                # 所有重合仅来自一个疑似名字的连续子串，保留完整词面门槛。
                offsets = [i for i in range(len(phrase) - 1) if phrase[i:i + 2] in overlap]
                if offsets and offsets[-1] - offsets[0] + 1 == len(offsets):
                    return False
        return True

    @staticmethod
    def _detail(query, analysis):
        for item in analysis.subjects:
            query = query.replace(item.name, " ").replace(item.surface, " ")
        return query

    def _rank(self, query, analysis, candidates, project_ids, doc_ids, reference_docs):
        dense, lexical, extra = candidates
        chunks = {c.chunk_id: c for c in extra}
        ranks = Counter()
        for hits in (dense, lexical):
            for rank, hit in enumerate(hits, 1):
                key = hit.chunk.chunk_id
                chunks[key] = hit.chunk
                ranks[key] += 1 / (60 + rank)
        semantic = {h.chunk.chunk_id: h.score for h in dense}
        lexical_scores = {h.chunk.chunk_id: h.score for h in lexical}
        # 属性词和正文匹配单独计分，避免标题中反复出现的项目名淹没问题本身。
        detail = self._detail(query, analysis)
        wanted = terms(detail)
        primary = primary_subject_fragments(query)
        focus = subject_terms(query) - terms(" ".join(analysis.region_terms)) - _FIELD_TERMS
        primary = tuple(p for p in primary if terms(p) & focus)
        # 弱词面不参与名称改写或目录补召回。只允许原始向量首位独立支持的
        # 项目作为相关线索；带认定字段的精确反查仍须先确认完整主体。
        hint_ids = {s.entity_id for s in analysis.hints if s.kind == "project"}
        suggested = dense[0].chunk.metadata.get("heritage_id") if dense else None
        allow_hint = suggested in hint_ids and not (terms(query) & _FIELD_TERMS)
        qualified, supporting = [], []
        for key, chunk in chunks.items():
            project = chunk.metadata.get("heritage_id")
            doc = chunk.doc_id
            dense_ok = semantic.get(key, 0) >= self._min_semantic_score
            lexical_ok = lexical_scores.get(key, 0) >= self._min_lexical_score
            if project_ids or doc_ids:
                if project not in project_ids and doc not in doc_ids:
                    # 新闻中的人物、机构提及可用于补充事实，不可据此认定其项目关系。
                    if not (doc.startswith("news-") and dense_ok and lexical_ok
                            and any(s.name in chunk.content for s in analysis.subjects)
                            and self._descriptive_match(chunk.content, subject_terms(detail), ())):
                        continue
                bound = project in project_ids or doc in reference_docs
                if not (dense_ok or lexical_ok or (bound and chunk.metadata.get("catalog_digest"))):
                    continue
            elif primary and self._catalog_is_governed:
                text = chunk.content + " " + str(chunk.metadata.get("title", ""))
                literal = any(s in text for s in primary)
                hint = allow_hint and dense_ok and project == suggested
                if not (literal or hint or self._descriptive_match(text, focus, primary)):
                    continue
                if not (dense_ok or lexical_ok):
                    if project and self._descriptive_match(text, focus, primary):
                        supporting.append(chunk)
                    continue
            elif not (dense_ok or lexical_ok) or (primary and key not in lexical_scores):
                continue
            qualified.append(chunk)
        # 描述性提问可能只有一个正文词组相同。两篇不同文档的向量首位
        # 都指向同一项目时，允许最相关段落作线索，不据此绑定目录身份。
        if (not qualified and not project_ids and not doc_ids and not analysis.hints and not lexical
                and self._catalog_is_governed and len(dense) >= 2 and suggested
                and dense[0].score >= self._min_semantic_score
                and dense[1].chunk.metadata.get("heritage_id") == suggested
                and dense[0].chunk.doc_id != dense[1].chunk.doc_id
                and focus & terms(dense[0].chunk.content)):
            qualified.append(dense[0].chunk)
        # 只有独立通过准入的项目才能补入同一项目、正文另有交叉印证的候选。
        admitted = {c.metadata.get("heritage_id") for c in qualified}
        qualified.extend(c for c in supporting if c.metadata.get("heritage_id") in admitted)
        return self._rerank(qualified, ranks, semantic, wanted, detail, reference_docs)

    def _rerank(self, qualified, ranks, semantic, wanted, detail, reference_docs):
        matches = {c.chunk_id: wanted & terms(c.content.replace("、", "")) for c in qualified}
        freq = Counter(word for words in matches.values() for word in words)
        weights = {word: math.log1p(len(matches) / count) for word, count in freq.items()}
        # 问题里只有极少属性词能在候选中找到时，不把偶然重合归一化成满分。
        total = sum(weights.values()) + len(wanted - weights.keys()) or 1
        ranked = []
        for chunk in qualified:
            key = chunk.chunk_id
            coverage = sum(weights[t] for t in sorted(matches[key])) / total
            score = ranks[key] + coverage / 20
            score += max(0, semantic.get(key, 0) - self._min_semantic_score) / 5
            if chunk.doc_id in reference_docs:
                score += 0.06
            score += self._document_weight(chunk, detail)
            ranked.append(ChunkHit(chunk, score))
        return sorted(ranked, key=lambda hit: (-hit.score, hit.chunk.chunk_id))

    @staticmethod
    def _document_weight(chunk, detail: str) -> float:
        project = chunk.metadata.get("heritage_id")
        if not project or not chunk.metadata.get("catalog_digest"):
            return 0
        part = chunk.doc_id.removeprefix(project)
        if part == "-lists" and any(w in detail for w in (
            "编号", "批次", "名录", "哪一批", "申报", "认定", "入选", "国家级", "省级", "保护单位",
        )):
            return 0.04
        if part == "-orgs" and any(w in detail for w in ("机构", "保护单位", "保护中心")):
            return 0.04
        if part.startswith("-p") and any(w in detail for w in ("传承人", "艺人", "师承", "个人")):
            return 0.01
        if not part:
            return 0.018
        return 0.01 if part.startswith("-s") else 0

    @staticmethod
    def _region_matches(term: str, region: str) -> bool:
        term = re.sub(r"(?:省|市|区|县)$", "", str(term or "").strip())
        region = str(region or "").strip()
        if not term:
            return True
        if not region:
            return False
        if "、" in region:
            return any(CorpusKnowledgeRetriever._region_matches(term, item)
                       for item in region.split("、"))
        if term == "陕西":
            return True
        if term == "陕北":
            return region in {"延安市", "榆林市"}
        if term == "陕南":
            return region in {"汉中市", "安康市", "商洛市"}
        if term == "关中":
            return region in {"西安市", "咸阳市", "渭南市", "宝鸡市", "铜川市"}
        return region.startswith(term)

    def _structured_entity_ids(self, analysis: SubjectAnalysis | None, query: str) -> tuple[str, ...] | None:
        """按区域、类别和可选的认定级别筛选目录项目。

        None 表示未启用筛选，空元组表示目录中没有符合条件的项目。
        """
        if not self._catalog_is_governed or analysis is None or not analysis.region_terms:
            return None
        category_synonyms = {
            "传统音乐": "传统音乐", "民间音乐": "传统音乐",
            "传统戏剧": "传统戏剧", "传统戏曲": "传统戏剧", "地方戏曲": "传统戏剧",
            "传统美术": "传统美术", "民间美术": "传统美术",
            "传统技艺": "传统技艺", "手工技艺": "传统技艺",
            "传统舞蹈": "传统舞蹈", "民间舞蹈": "传统舞蹈",
            "曲艺": "曲艺", "民间文学": "民间文学", "民俗": "民俗",
            "传统医药": "传统医药", "传统体育、游艺与杂技": "传统体育、游艺与杂技",
        }
        category = next(
            (canonical for word, canonical in category_synonyms.items() if word in query),
            None,
        )
        if category is None:
            return None
        levels = [word for word in ("国家级", "省级", "市级", "县级") if word in query]
        ids: list[str] = []
        for entry in self._catalog.entries:
            if entry.kind != "project" or not entry.entity_id:
                continue
            if entry.category != category:
                continue
            if levels and not set(levels).intersection(entry.levels or (entry.level,)):
                continue
            if any(self._region_matches(term, entry.region or "") for term in analysis.region_terms):
                ids.append(entry.entity_id)
        return tuple(dict.fromkeys(ids))

    @staticmethod
    def _evidence_for_hits(hits: list[ChunkHit]) -> list[KnowledgeEvidence]:
        evidence: list[KnowledgeEvidence] = []
        for hit in hits:
            scope = hit.chunk.metadata.get("scope")
            heritage_id = hit.chunk.metadata.get("heritage_id") or None
            title = hit.chunk.metadata.get("title")
            provenance: dict[str, object] = {
                "doc_id": hit.chunk.doc_id,
                "chunk_id": hit.chunk.chunk_id,
                "chunk_index": hit.chunk.chunk_index,
                "scope": scope,
            }
            for key in ("source", "catalog_digest"):
                if hit.chunk.metadata.get(key):
                    provenance[key] = hit.chunk.metadata[key]
            if title:
                provenance["title"] = title
            if heritage_id is not None:
                provenance["heritage_id"] = heritage_id
            evidence.append(
                KnowledgeEvidence(
                    source_type="vector",
                    heritage_id=heritage_id,
                    content=hit.chunk.content,
                    provenance=provenance,
                    score=hit.score,
                    status=EvidenceStatus.FRESH,
                    explanation=(
                        f"lexical/vector reciprocal-rank + catalog relevance + document position score={hit.score:.6f}; "
                        f"chunk={hit.chunk.chunk_id}"
                    ),
                )
            )
        return evidence

    @staticmethod
    def _supplements(ranked, selected, detail):
        """已有主体占位后，优先补充尚未覆盖的描述。单字只参与排序，不能准入。"""
        words = subject_terms(detail)
        wanted = words | set("".join(words))
        if not wanted:
            return ranked

        def overlap(hit):
            if not hit.chunk.metadata.get("heritage_id"):
                return set()
            text = hit.chunk.content
            return wanted.intersection(terms(text) | set(text))

        covered = set().union(*(overlap(h) for h in selected))
        matches = {h.chunk.chunk_id: overlap(h) - covered for h in ranked}
        freq = Counter(t for match in matches.values() for t in match)
        weights = {t: math.log(len(ranked) / n) for t, n in sorted(freq.items())}
        total = sum(weights.values())
        if not total:
            return ranked

        def priority(hit):
            gain = sum(weights[t] for t in sorted(matches[hit.chunk.chunk_id])) / total
            return hit.score + gain / 20

        return sorted(ranked, key=priority, reverse=True)

    @staticmethod
    def _select(ranked: list[ChunkHit], top_k: int, project_ids: set[str],
                references: list[SubjectMatch], *, distinct_projects=False, detail="") -> list[ChunkHit]:
        """先覆盖明确的项目和关系文档，余量按排序补齐。相同内容不跨业务身份去重。"""
        selected = []
        seen = set()

        def add(hit):
            chunk = hit.chunk
            key = (chunk.metadata.get("heritage_id"), chunk.content)
            if len(selected) < top_k and key not in seen:
                selected.append(hit)
                seen.add(key)

        covered = set()
        for hit in ranked:
            pid = hit.chunk.metadata.get("heritage_id")
            if pid in project_ids and pid not in covered:
                add(hit)
                covered.add(pid)
        if not distinct_projects:
            for subject in references:
                docs = {r.doc_id for r in subject.references}
                if not any(h.chunk.doc_id in docs for h in selected):
                    best = next((h for h in ranked if h.chunk.doc_id in docs), None)
                    if best:
                        add(best)
            remaining = ranked
            if detail and len(selected) < top_k:
                if not selected:
                    add(ranked[0])
                remaining = CorpusKnowledgeRetriever._supplements(ranked, selected, detail)
            for hit in remaining:
                add(hit)
        return sorted(selected, key=lambda hit: (-hit.score, hit.chunk.chunk_id))

    @staticmethod
    def _unresolved(query, projects, known):
        # 只有和已确认实体直接并列的未识别项才给出疑问提示。普通问句片段不报缺失。
        if not projects:
            return []
        unresolved = []
        for fragment, _ in subject_fragments(query):
            if len(fragment) < 3 or any(s.name in fragment or fragment in s.name for s in known):
                continue
            if any(p.name + join + fragment in query or fragment + join + p.name in query
                   for p in projects for join in ("和", "与", "、", "跟")):
                unresolved.append(fragment)
        return unresolved

    def _result(self, analysis, ranked, selected, structured_ids):
        projects = [s for s in analysis.subjects if s.kind == "project"]
        concepts = [s for s in analysis.subjects if s.kind == "concept"]
        returned = {h.chunk.metadata.get("heritage_id") for h in selected}
        docs = {h.chunk.doc_id for h in selected}
        candidates = {h.chunk.metadata.get("heritage_id") for h in ranked}
        candidate_docs = {h.chunk.doc_id for h in ranked}
        matched, missing, omitted, ambiguous = [], [], [], []
        notes = []
        context = [s for s in projects if s.origin == "context"]
        if len(context) > 1 and re.search(r"它(?!们)", analysis.rewritten_query):
            ambiguous.append("它")
            notes.append("上文提到多个项目，请指明所问项目。")
        for concept in concepts:
            ambiguous.append(concept.surface)
            notes.append(f"{concept.surface}可能对应多个项目：{'、'.join(concept.candidates)}。")
        explicit = {s.entity_id for s in projects}
        for subject in analysis.subjects:
            if subject.kind == "concept":
                matched.extend(self._catalog.entry(i).name for i in subject.members if i in returned)
                continue
            if subject.kind == "project":
                present = subject.entity_id in returned
                available = subject.entity_id in candidates
            else:
                refs = [r for r in subject.references
                        if not r.project_id or not explicit or r.project_id in explicit]
                available = any(r.doc_id in candidate_docs for r in refs)
                present = any(r.doc_id in docs for r in refs)
                identities = {r.entity_id or r.doc_id for r in refs
                              if r.entity_id or r.kind == "article"}
                if len(identities) > 1:
                    ambiguous.append(subject.name)
                    notes.append(f"{subject.name}存在同名记录，请按项目或出处区分。")
                if subject.kind == "person" and "个人编号" in analysis.rewritten_query:
                    for ref in refs:
                        excerpts = [h.chunk.content for h in selected if h.chunk.doc_id == ref.doc_id]
                        if excerpts and not any("个人编号" in text for text in excerpts):
                            notes.append(f"本次所选的{subject.name}人物资料中未见个人编号。")
            if present:
                matched.append(subject.name)
            elif available:
                omitted.append(subject.name)
            else:
                missing.append(subject.name)
        if structured_ids:
            matched.extend(self._catalog.entry(i).name for i in structured_ids if i in returned)
            for key in structured_ids:
                if key not in returned:
                    (omitted if key in candidates else missing).append(self._catalog.entry(key).name)
        policy_docs = {r.doc_id: r.name for s in analysis.subjects for r in s.references
                       if r.doc_id.startswith("policies-")}
        unconfirmed_policy = bool(projects) and any(
            doc.startswith("policies-") and doc not in policy_docs for doc in docs
        )
        if unconfirmed_policy:
            notes.append("文件仅为相关线索，请列明全称并核对文种和地域，不能认定为所问原文。")
        labels = requested_articles(analysis.rewritten_query) if policy_docs else ()
        for doc, title in policy_docs.items():
            if not labels:
                break
            located = {label for h in selected if h.chunk.doc_id == doc
                       for label in headings(h.chunk.content)}
            if len(policy_docs) > 1:
                found = "、".join(label for label in labels if label in located)
                notes.append(f"《{title}》返回的指定条首：{found or '未定位'}。")
                if len(labels) > 1:
                    continue  # 并列文件和多个条号的归属由问句决定，不能做笛卡尔积。
            for label in labels:
                if label not in located:
                    missing.append(f"《{title}》{label}" if len(policy_docs) > 1 else label)
                    if len(policy_docs) == 1:
                        notes.append(f"本次片段中未定位到{label}条首，请核对文件和条号。")
        uncertain = self._unresolved(analysis.rewritten_query, projects, analysis.subjects)
        # 共享别名可以按项目逐一说明。同名人物、文件和未指明的代词不能靠项目数量消歧。
        alternatives = ()
        if concepts and len(ambiguous) == len(concepts):
            alternatives = tuple(dict.fromkeys(key for concept in concepts for key in concept.members))
        if not selected:
            status = "no_match"
            feedback = "未检索到可靠的非遗资料。"
        elif ambiguous:
            status = "ambiguous"
            feedback = ("可分项目说明，不能擅自选定其中一项。"
                        if alternatives and returned.issuperset(alternatives) else "请先确认查询对象。")
        elif missing or omitted or uncertain or unconfirmed_policy or (len(policy_docs) > 1 and len(labels) > 1):
            status = "partial"
            feedback = f"已检索到：{'、'.join(matched)}。" if matched else ""
        else:
            status = "matched" if matched or not self._catalog_is_governed else "generic"
            feedback = ""
        if omitted:
            notes.append(f"本次返回容量有限，未展示：{'、'.join(omitted)}。")
        if missing:
            notes.append(f"暂无对应证据：{'、'.join(missing)}。")
        if uncertain:
            notes.append(f"并列项尚未确认：{'、'.join(uncertain)}。")
        if any(h.kind == "article" for h in analysis.hints):
            notes.append("未确认该地区与文件简称的对应关系，请提供正式标题或文号。")
        elif selected and analysis.hints and not analysis.subjects:
            notes.append("仅命中名称的一部分，需核实限定语，不能据此认定为同一主体。")
        if status == "generic":
            notes.append("候选仅供参考，尚未确认查询对象与资料所述对象相同。")
        if selected and self._catalog_is_governed:
            notes.append("仅表示资料匹配，具体问题须按原文逐项核实。")
        return RetrievalResult(
            evidence=tuple(self._evidence_for_hits(selected)), status=EvidenceStatus.FRESH,
            requested_mode=RetrievalMode.VECTOR, no_match=not selected,
            match_status=status, matched_subjects=tuple(dict.fromkeys(matched)),
            missing_subjects=tuple(dict.fromkeys(missing + omitted + uncertain)),
            ambiguous_subjects=tuple(ambiguous), feedback=feedback + "".join(notes),
            alternative_project_ids=alternatives,
        )

    async def retrieve(self, request: RetrievalRequest) -> RetrievalResult:
        if request.mode != RetrievalMode.VECTOR:
            raise ValueError("CorpusKnowledgeRetriever 仅支持 vector 检索模式")
        query = request.query.strip()
        if not query:
            return RetrievalResult(evidence=(), status=EvidenceStatus.FRESH,
                                   requested_mode=request.mode)
        if request.top_k < 1:
            raise ValueError(f"top_k 必须为正整数: {request.top_k}")
        analysis = self._subject_analysis(query)
        query = analysis.rewritten_query
        contextual = [s.name for s in analysis.subjects if s.origin == "context"]
        if contextual:
            query = " ".join([*contextual, query])

        if not analysis.subjects and any(h.kind == "article" for h in analysis.hints):
            return self._result(analysis, [], [], None)
        structured = None if analysis.subjects else self._structured_entity_ids(analysis, query)
        if structured == ():
            return self._result(analysis, [], [], structured)
        project_ids = set(structured or ())
        references = []
        for subject in analysis.subjects:
            if subject.kind == "project":
                project_ids.add(subject.entity_id)
            elif subject.kind == "concept":
                project_ids.update(subject.members)
            else:
                references.append(subject)
        # 明确指定项目时，不从同名人物在别的项目下的记录借用身份。
        refs = [r for s in references for r in s.references
                if not project_ids or not r.project_id or r.project_id in project_ids]
        reference_docs = {r.doc_id for r in refs}
        if not project_ids:
            project_ids.update(r.project_id for r in refs if r.project_id)
        distinct = bool(structured) or any(s.kind == "concept" for s in analysis.subjects)
        docs = self._project_group(project_ids, reference_docs, related=not distinct)
        candidates = await self._candidates(query, request.top_k, project_ids, docs)
        if project_ids and not references and not distinct:
            reference_docs.update(provision_candidates(query, analysis, (*candidates[0], *candidates[1])))
            docs.update(reference_docs)
        ranked = self._rank(query, analysis, candidates, project_ids, docs, reference_docs)
        policy_docs = {doc for doc in reference_docs if doc.startswith("policies-")}
        if policy_docs:
            ranked = locate_provisions(ranked, query, policy_docs)
        detail = ""
        if not references and not distinct:
            owners = {h.chunk.metadata.get("heritage_id") for h in ranked}
            if len(owners - {None}) > 1:
                detail = self._detail(query, analysis)
        selected = self._select(ranked, request.top_k, project_ids, references,
                                distinct_projects=distinct, detail=detail)
        return self._result(analysis, ranked, selected, structured)
