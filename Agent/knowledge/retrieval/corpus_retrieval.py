# -*- coding: utf-8 -*-
"""Published-corpus retrieval: scoped lexical/vector recall, fusion and evidence.

VECTOR is the only implemented retrieval mode in the public protocol; the
GRAPH/HYBRID enum values are unimplemented placeholders and are rejected by
``retrieve``. Graph facts are served by the standalone ``query_heritage_graph``
tool, not fused into this retrieval. Errors propagate to the Harness boundary.
"""

from __future__ import annotations

import asyncio
import re

from Agent.knowledge.capability import (
    PRODUCTION_EMBEDDING_MARKER,
    has_production_marker,
)
from Agent.knowledge.indexes.embeddings import EmbeddingProvider
from Agent.knowledge.retrieval.entity_catalog import EntityCatalog, SubjectAnalysis, SubjectMatch
from Agent.knowledge.protocols import (
    EvidenceStatus,
    KnowledgeEvidence,
    RetrievalMode,
    RetrievalRequest,
    RetrievalResult,
)
from Agent.knowledge.indexes.vector_index import ChunkHit, VectorKnowledgeIndex
from typing import Sequence

__all__ = ["DEFAULT_ALLOWED_SCOPES", "CorpusKnowledgeRetriever"]

#: 默认可见 scope；语料未标注 scope 时同样不可见（fail-closed）。
DEFAULT_ALLOWED_SCOPES: frozenset[str] = frozenset({"public"})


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
        """是否注入了实体目录条目；空目录使用通用检索语义。"""
        return bool(getattr(self._catalog, "_entries", None))

    # ── 实体目录与主体分析 ──────────────────────────────────────────────

    @staticmethod
    def _raw_subject_relevant(surface: str, *, query: str, has_projects: bool) -> bool:
        """判断原始主体是否值得做覆盖判定/缺失反馈。

        - 3–10 字、非问句谓词片段：正常主体；
        - 2 字片段只在多主体并列查询（“茯茶和泡馍”）中提升，避免把
          区域/类别泛化碎片误报为缺失项目。
        """
        text = str(surface or "").strip()
        if not 2 <= len(text) <= 10:
            return False
        if re.search(
            r"(?:有哪些|怎么样|为什么|多少|几种|一人|能|会|去哪|哪里|怎么|表演者|传承人|代表)",
            text,
        ):
            return False
        if text.endswith((
            "关系", "区别", "特点", "渊源", "作用", "意义", "影响",
            "工艺", "材料", "环节", "流程", "步骤", "方法", "地位",
            "价值", "特色", "图案", "故事", "表演", "历史",
        )):
            return False
        if re.search(
            r"(?:操纵|裁剪|雕刻|绘制|表演|演奏|讲述|形成|出现|看到|采用|使用)",
            text,
        ):
            return False
        if len(text) >= 3:
            return True
        if not has_projects:
            return False
        return any(
            f"{text}{coordinator}" in query or f"{coordinator}{text}" in query
            for coordinator in "和与及跟同、"
        )

    def _subject_analysis(self, query: str) -> SubjectAnalysis | None:
        if self._catalog is None:
            return None
        context, current = self._catalog.split_context(query)
        analysis = self._catalog.analyze(current)
        if not analysis.subjects and context:
            # knowledge_answer 会把上一轮问题拼在前面；当前句只有指代时，
            # 用上一轮的主体做检索，但不把上一轮正文当证据。
            prior = self._catalog.analyze(context)
            if prior.subjects:
                analysis = SubjectAnalysis(
                    subjects=tuple(
                        SubjectMatch(
                            surface=item.surface, name=item.name, kind=item.kind,
                            origin="context", entity_id=item.entity_id,
                            members=item.members, candidates=item.candidates,
                            from_alias=item.from_alias, alias_surface=item.alias_surface,
                        ) for item in prior.subjects
                    ),
                    rewritten_query=analysis.rewritten_query,
                    mention_intent=analysis.mention_intent,
                    generic=False,
                    region_terms=analysis.region_terms,
                )
        return analysis

    # ── 主体覆盖率与证据选择 ────────────────────────────────────────────

    @staticmethod
    def _entry_ids_for_concept(catalog: EntityCatalog | None,
                               subject: SubjectMatch) -> tuple[str, ...]:
        ids: list[str] = list(subject.members or ())
        if catalog is not None:
            by_name = {
                entry.name: entry.entity_id
                for entry in getattr(catalog, "_entries", {}).values()
                if entry.kind == "project"
            }
            for name in subject.candidates:
                entity_id = by_name.get(name)
                if entity_id and entity_id not in ids:
                    ids.append(entity_id)
        return tuple(ids)

    @staticmethod
    def _subject_tokens(subject: SubjectMatch) -> tuple[str, ...]:
        tokens: list[str] = []
        suffixes = ("技法", "技艺", "工艺", "技术", "制作", "烧制")
        for value in (subject.name, subject.surface):
            value = str(value or "").strip()
            if not value:
                continue
            if value not in tokens:
                tokens.append(value)
            for suffix in suffixes:
                if value.endswith(suffix) and len(value) > len(suffix) + 1:
                    trimmed = value[:-len(suffix)]
                    if trimmed not in tokens:
                        tokens.append(trimmed)
                    break
        return tuple(tokens)

    @staticmethod
    def _title_and_text(hit: ChunkHit) -> tuple[str, str]:
        metadata = hit.chunk.metadata
        return str(metadata.get("title") or ""), str(hit.chunk.content or "")

    @staticmethod
    def _documents_covering(
        hits: list[ChunkHit],
        tokens: tuple[str, ...],
        *,
        title_only: bool = False,
    ) -> set[str]:
        """返回标题（或正文）覆盖任一主体词面的文档 id 集合。"""
        from Agent.knowledge.retrieval.lexical import _fragment_covered

        docs: set[str] = set()
        for hit in hits:
            title, content = CorpusKnowledgeRetriever._title_and_text(hit)
            haystack = title if title_only else f"{title} {content}"
            if any(_fragment_covered(token, haystack) for token in tokens):
                docs.add(hit.chunk.doc_id)
        return docs

    @staticmethod
    def _documents_binding(hits: list[ChunkHit], entity_ids: tuple[str, ...]) -> set[str]:
        ids = set(entity_ids)
        return {
            hit.chunk.doc_id
            for hit in hits
            if str(hit.chunk.metadata.get("heritage_id") or "") in ids
        }

    @staticmethod
    def _strong_raw_mention(query: str, surface: str) -> bool:
        """原始主体正文提及是否可作为证据。

        “九连环制作技艺”被泛化词切分成“九连环”时，语料里的“九连环”
        只是别的项目正文中的一个词，不能当作该项目主体证据；而完整查询
        “安塞腰鼓 历史”在正文中出现“安塞腰鼓”则可以。
        """
        text = str(query or "")
        needle = str(surface or "").strip()
        if not needle:
            return False
        position = text.find(needle)
        if position < 0:
            return True
        following = text[position + len(needle):]
        if not following:
            return True
        # 查询中主体后立即接中文（没有空格/标点）时，只有后面不是泛化
        # 词面才视为完整主体；否则可能是被停用词截断的长名称碎片。
        if following[0].isspace() or following[0] in "，。！？、,.!?：:；;（）()[]【】":
            return True
        from Agent.knowledge.retrieval.lexical import _QUERY_STOPWORDS
        return not any(following.startswith(word) for word in _QUERY_STOPWORDS)

    def _subject_coverage(
        self,
        subject: SubjectMatch,
        hits: list[ChunkHit],
        query: str,
        *,
        has_projects: bool,
    ) -> dict[str, set[str] | bool]:
        """计算单个主体的 binding/title/mention 覆盖与是否可作证据。"""
        tokens = self._subject_tokens(subject)
        entity_ids = (
            self._entry_ids_for_concept(self._catalog, subject)
            if subject.kind == "concept"
            else ((subject.entity_id,) if subject.entity_id else ())
        )
        binding = self._documents_binding(hits, entity_ids)
        title = self._documents_covering(hits, tokens, title_only=True)
        mention = self._documents_covering(hits, tokens)
        if subject.kind == "project":
            evidence_docs = binding | title
            missing = not evidence_docs and not mention
        elif subject.kind == "concept":
            evidence_docs = binding | title
            missing = False
        else:
            relevant = self._raw_subject_relevant(
                subject.surface, query=query, has_projects=has_projects,
            )
            if has_projects:
                # 已有明确项目主体时，其他原始片段是项目属性/子话题
                # （如“推皮走刀技法”“曲式结构”）；正文提及只抑制缺失，
                # 不把它们当成新的证据项目，避免跨项目误召回。
                evidence_docs = title
                missing = relevant and not (binding | title | mention)
            else:
                mention_is_evidence = (
                    relevant and self._strong_raw_mention(query, subject.surface)
                )
                evidence_docs = title | (mention if mention_is_evidence else set())
                missing = relevant and not (binding | title | mention)
        return {
            "binding": binding,
            "title": title,
            "mention": mention,
            "evidence_docs": evidence_docs,
            "missing": missing,
        }

    async def _collect_candidates(self, query: str, top_k: int,
                                  *, vector: Sequence[float] | None = None) -> tuple[list[ChunkHit], list[ChunkHit]]:
        candidate_count = min(128, max(24, top_k * 12))
        if vector is None:
            vector = await self._embedding.embed_query(query)
        dense, lexical = await asyncio.gather(
            self._index.query(vector, top_k=candidate_count, allowed_scopes=self._allowed_scopes),
            self._index.lexical_query(query, top_k=candidate_count, allowed_scopes=self._allowed_scopes),
        )
        def visible(hit):
            metadata = hit.chunk.metadata
            return (metadata.get("scope") in self._allowed_scopes
                    and (metadata.get("heritage_id") is None or isinstance(metadata["heritage_id"], str))
                    and (metadata.get("title") is None or isinstance(metadata["title"], str)))
        return [hit for hit in dense if visible(hit)], [hit for hit in lexical if visible(hit)]

    def _fuse_candidates(
        self,
        dense: list[ChunkHit],
        lexical: list[ChunkHit],
        top_k: int,
        *,
        allowed_doc_ids: set[str] | None = None,
        relax_threshold: bool = False,
        query: str = "",
    ) -> list[ChunkHit]:
        if allowed_doc_ids is not None:
            dense = [hit for hit in dense if hit.chunk.doc_id in allowed_doc_ids]
            lexical = [hit for hit in lexical if hit.chunk.doc_id in allowed_doc_ids]
        semantic_scores = {hit.chunk.chunk_id: hit.score for hit in dense}
        lexical_scores = {hit.chunk.chunk_id: hit.score for hit in lexical}
        ranks, chunks = {}, {}
        for weight, hits in ((1, dense), (2, lexical)):
            for rank, hit in enumerate(hits, 1):
                key = hit.chunk.chunk_id
                chunks[key] = hit.chunk
                ranks[key] = ranks.get(key, 0) + weight / (60 + rank)
        eligible = [ChunkHit(chunks[key], score) for key, score in ranks.items()
                    if relax_threshold
                    or semantic_scores.get(key, 0) >= self._min_semantic_score
                    or lexical_scores.get(key, 0) >= self._min_lexical_score]
        # 一个项目含正文、人物、名录和机构等多个文档。先沿用证据门槛，
        # 再按提问对象排序，避免相同项目名前缀使人物简历挤掉内容章节。
        if query:
            eligible = [ChunkHit(hit.chunk, self._catalog_score(hit, query)) for hit in eligible]
        eligible.sort(key=lambda hit: (-hit.score, hit.chunk.chunk_id))
        selected, deferred, counts, seen = [], [], {}, set()
        for hit in eligible:
            if hit.chunk.content in seen:
                continue
            seen.add(hit.chunk.content)
            doc = hit.chunk.doc_id
            counts[doc] = counts.get(doc, 0) + 1
            (selected if counts[doc] <= 2 else deferred).append(hit)
        return sorted((selected[:top_k] + deferred[:max(0, top_k - len(selected))]),
                      key=lambda hit: (-hit.score, hit.chunk.chunk_id))

    @staticmethod
    def _catalog_score(hit: ChunkHit, query: str) -> float:
        metadata = hit.chunk.metadata
        if not metadata.get("catalog_digest"):
            return hit.score
        title = str(metadata.get("title") or "")
        if title and query.strip("《》？? ") == title:
            return hit.score + 0.06
        project = metadata.get("heritage_id")
        if not project:
            return hit.score
        part = hit.chunk.doc_id.removeprefix(project)
        person = title.partition(" · ")[2]
        if part.startswith("-p") and person and person in query:
            return hit.score + 0.05
        if any(word in query for word in ("编号", "批次", "名录", "哪一批", "申报", "认定")):
            return hit.score + (0.03 if part == "-lists" else 0)
        if any(word in query for word in ("机构", "保护单位", "保护中心")):
            return hit.score + (0.03 if part == "-orgs" else 0)
        if any(word in query for word in ("传承人", "艺人", "师承")):
            return hit.score
        if part and not part.startswith("-s"):
            return hit.score * 0.6
        return hit.score

    async def _rank_subject(self, subject: SubjectMatch, top_k: int) -> list[ChunkHit]:
        """按目录主体名取候选，只保留绑定到该主体或标题覆盖该主体的文档。"""
        name = str(subject.name or subject.surface or "").strip()
        if not name:
            return []
        dense, lexical = await self._collect_candidates(name, max(4, top_k * 2))
        all_hits = self._merge_dense_lexical(dense, lexical)
        entity_ids = {subject.entity_id} if subject.entity_id else set()
        selected: list[ChunkHit] = []
        for hit in all_hits:
            metadata = hit.chunk.metadata
            title = str(metadata.get("title") or "")
            if metadata.get("heritage_id") in entity_ids:
                selected.append(hit)
                continue
            from Agent.knowledge.retrieval.lexical import _fragment_covered
            if any(_fragment_covered(token, title) for token in self._subject_tokens(subject)):
                selected.append(hit)
        selected.sort(key=lambda hit: (-hit.score, hit.chunk.chunk_id))
        return selected[:max(2, top_k)]

    async def _rank(self, query, vector, top_k):
        """通用检索：保留主体门，供无明确主体查询使用。"""
        dense, lexical = await self._collect_candidates(query, top_k, vector=vector)
        # 查询含 3 字以上中文主体名时，只接受覆盖完整主体名的文档：
        # 语料没有任何文档覆盖主体名 → 语义近邻只是同类别/同地区的别的项目
        # （例如查“陕北说书”却返回“洛南静板书/秦腔”），按 no_match 处理；
        # 有覆盖主体名的文档时，也不把 dense-only 的其他项目混进证据。
        from Agent.knowledge.retrieval.lexical import primary_subject_fragments
        if primary_subject_fragments(query):
            if not lexical:
                return []
            allowed_docs = {hit.chunk.doc_id for hit in lexical}
            dense = [hit for hit in dense if hit.chunk.doc_id in allowed_docs]
        return self._fuse_candidates(dense, lexical, top_k, query=query)

    async def _retrieve_subjects(self, query: str, analysis: SubjectAnalysis,
                                 top_k: int) -> RetrievalResult:
        # 上下文追问的当前句可能只有“它/这个”，目录主体来自上一轮；
        # 检索词需要补回上下文主体名，否则当前句没有可检索的项目词面。
        context_names = [
            item.name for item in analysis.subjects
            if item.origin == "context" and item.name
        ]
        search_query = query
        if context_names:
            search_query = query + "\n" + " ".join(dict.fromkeys(context_names))
        all_projects = [
            item for item in analysis.subjects
            if item.kind == "project" and item.entity_id
        ]
        concepts = [
            item for item in analysis.subjects
            if item.kind == "concept" and (item.candidates or item.members)
        ]
        has_projects = bool(all_projects)
        raw_subjects = [
            item for item in analysis.subjects
            if item.kind == "raw"
            and self._raw_subject_relevant(item.surface, query=query, has_projects=has_projects)
        ]

        # 概念/歧义组只有在没有其他更具体绑定主体，或具体主体都是其成员时
        # 才激活；否则它只是上下文提及，不抢具体项目的证据。
        active_concepts: list[SubjectMatch] = []
        for concept in concepts:
            member_ids = set(self._entry_ids_for_concept(self._catalog, concept))
            unrelated = [
                item for item in all_projects
                if item.entity_id and item.entity_id not in member_ids
            ]
            if not unrelated:
                active_concepts.append(concept)

        # 有活跃歧义概念时，优先返回候选项目证据并给出确认反馈。
        if active_concepts:
            candidate_names: list[str] = []
            candidate_ids: list[str] = []
            for concept in active_concepts:
                for name in concept.candidates:
                    if name not in candidate_names:
                        candidate_names.append(name)
                for entity_id in self._entry_ids_for_concept(self._catalog, concept):
                    if entity_id not in candidate_ids:
                        candidate_ids.append(entity_id)
            dense, lexical = await self._collect_candidates(search_query, top_k)
            candidates = self._merge_dense_lexical(dense, lexical)
            # 歧义组的每个候选都单独找一次，避免原查询只命中其中一个候选时
            # 另一个候选完全无法进入证据集。
            candidate_hit_ids = {hit.chunk.chunk_id for hit in candidates}
            for name in candidate_names:
                extra = await self._rank_subject(
                    SubjectMatch(surface=name, name=name, kind="project"),
                    max(2, top_k // 2),
                )
                for hit in extra:
                    if hit.chunk.chunk_id not in candidate_hit_ids:
                        candidates.append(hit)
                        candidate_hit_ids.add(hit.chunk.chunk_id)
            evidence_docs = self._documents_binding(candidates, tuple(candidate_ids))
            for name in candidate_names:
                lookup = SubjectMatch(surface=name, name=name, kind="project")
                evidence_docs |= self._documents_covering(
                    candidates, self._subject_tokens(lookup), title_only=True,
                )
            eligible = [
                hit for hit in candidates
                if hit.chunk.doc_id in evidence_docs
            ]
            eligible.sort(key=lambda hit: (-hit.score, hit.chunk.chunk_id))
            hits = self._one_chunk_per_project(eligible, top_k)
            if not hits:
                return RetrievalResult(
                    evidence=(), status=EvidenceStatus.FRESH,
                    requested_mode=RetrievalMode.VECTOR, no_match=True,
                    match_status="no_match",
                    missing_subjects=tuple(candidate_names),
                    feedback=f"本地知识库未覆盖候选项目：{'、'.join(candidate_names)}。",
                )
            return RetrievalResult(
                evidence=tuple(self._evidence_for_hits(hits)),
                status=EvidenceStatus.FRESH,
                requested_mode=RetrievalMode.VECTOR,
                no_match=False,
                match_status="ambiguous",
                ambiguous_subjects=tuple(item.surface for item in active_concepts),
                matched_subjects=tuple(candidate_names),
                feedback=(
                    "、".join(item.surface for item in active_concepts)
                    + f" 可能对应多个项目：{'、'.join(candidate_names)}；请确认具体项目后再检索。"
                ),
            )

        if not all_projects and not raw_subjects:
            return await self._generic_or_old(query, top_k, analysis)

        dense, lexical = await self._collect_candidates(search_query, top_k)
        all_hits = self._merge_dense_lexical(dense, lexical)

        subject_rows: list[tuple[SubjectMatch, dict[str, set[str] | bool]]] = []
        for subject in [*all_projects, *raw_subjects]:
            coverage = self._subject_coverage(
                subject, all_hits, search_query, has_projects=has_projects,
            )
            subject_rows.append((subject, coverage))

        evidence_docs: set[str] = set()
        matched_names: list[str] = []
        missing: list[str] = []
        for subject, coverage in subject_rows:
            docs = coverage["evidence_docs"]
            if docs:
                evidence_docs |= docs
                matched_names.append(subject.name)
            elif coverage["missing"]:
                missing.append(subject.surface)

        if not evidence_docs:
            # 纯原始主体的查询可能是描述性/隐喻式问题（例如“破损瓷器
            # 如何用金属钉修补”），不是未知项目名；先回退到通用语义检索。
            # 只有通用检索也无证据时才按缺失主体反馈，避免把有效语义证据
            # 整条丢弃，也避免把“matched”与空证据同时返回。
            if not all_projects:
                generic = await self._generic_or_old(search_query, top_k, analysis)
                if generic.evidence and not generic.no_match:
                    return generic
            if missing:
                feedback = f"本地知识库未覆盖：{'、'.join(missing)}。"
            else:
                feedback = "本地知识库仅在正文中提及这些词，未形成可引用的项目资料。"
            return RetrievalResult(
                evidence=(), status=EvidenceStatus.FRESH,
                requested_mode=RetrievalMode.VECTOR, no_match=True,
                match_status="no_match",
                missing_subjects=tuple(missing),
                feedback=feedback,
            )

        hits = self._fuse_candidates(
            dense, lexical, max(top_k, len(subject_rows) + 2),
            allowed_doc_ids=evidence_docs, query=search_query,
        )
        selected: list[ChunkHit] = []
        seen_contents: set[str] = set()
        # 每个主体先保证一条证据，再按融合分数补齐，避免多实体被单项目挤占。
        for _, coverage in subject_rows:
            subject_hits = [hit for hit in hits if hit.chunk.doc_id in coverage["evidence_docs"]]
            for hit in subject_hits:
                if hit.chunk.content in seen_contents:
                    continue
                selected.append(hit)
                seen_contents.add(hit.chunk.content)
                break
        for hit in hits:
            if len(selected) >= top_k:
                break
            if hit.chunk.content in seen_contents:
                continue
            selected.append(hit)
            seen_contents.add(hit.chunk.content)
        selected.sort(key=lambda hit: (-hit.score, hit.chunk.chunk_id))
        evidence = self._evidence_for_hits(selected[:top_k])
        # top_k 可能小于提问中的项目数，仅按最终返回的证据报告覆盖范围。
        returned_docs = {item.provenance["doc_id"] for item in evidence}
        evidenced_keys = {
            subject.entity_id or subject.name for subject, coverage in subject_rows
            if returned_docs.intersection(coverage["evidence_docs"])
        }
        project_keys = {subject.entity_id or subject.name for subject in all_projects}
        if not evidence:
            # 覆盖判定可能来自低于融合阈值的命中；最终状态必须由实际证据反推，
            # 不能把“候选文档存在”误报成 matched。
            status = "no_match"
            matched_names = []
            missing = list(dict.fromkeys(
                [*missing, *(subject.surface for subject, _ in subject_rows)]
            ))
            feedback = "检索到相关线索，但未达到可引用的证据阈值。"
        elif missing or not evidenced_keys.issuperset(project_keys):
            status = "partial"
            missing = list(dict.fromkeys(
                [*missing, *(subject.surface for subject in all_projects
                             if (subject.entity_id or subject.name) not in evidenced_keys)]
            ))
            matched_names = list(dict.fromkeys(
                subject.name for subject, _ in subject_rows
                if (subject.entity_id or subject.name) in evidenced_keys
            ))
            feedback = (
                f"已检索到：{'、'.join(matched_names) or '无'}；"
                f"本地知识库未覆盖：{'、'.join(missing)}。"
            )
        else:
            status = "matched"
            matched_names = list(dict.fromkeys(
                subject.name for subject, _ in subject_rows
                if (subject.entity_id or subject.name) in evidenced_keys
            ))
            feedback = ""
        return RetrievalResult(
            evidence=tuple(evidence), status=EvidenceStatus.FRESH,
            requested_mode=RetrievalMode.VECTOR,
            no_match=not evidence,
            match_status=status,
            matched_subjects=tuple(matched_names),
            missing_subjects=tuple(missing),
            feedback=feedback,
        )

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
        for entry in getattr(self._catalog, "_entries", {}).values():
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
    def _merge_dense_lexical(dense: list[ChunkHit], lexical: list[ChunkHit]) -> list[ChunkHit]:
        dense_ids = {hit.chunk.chunk_id for hit in dense}
        return dense + [hit for hit in lexical if hit.chunk.chunk_id not in dense_ids]

    @staticmethod
    def _one_chunk_per_project(hits: list[ChunkHit], top_k: int) -> list[ChunkHit]:
        selected: list[ChunkHit] = []
        seen: set[str] = set()
        for hit in hits:
            key = hit.chunk.metadata.get("heritage_id") or hit.chunk.doc_id
            if key in seen:
                continue
            selected.append(hit)
            seen.add(key)
            if len(selected) >= top_k:
                break
        return selected

    async def _generic_or_old(self, query: str, top_k: int,
                              analysis: SubjectAnalysis | None = None) -> RetrievalResult:
        structured_ids = self._structured_entity_ids(analysis, query)
        if structured_ids == ():
            hits = []
        elif structured_ids:
            dense, lexical = await self._collect_candidates(query, max(top_k, 16))
            # 一个项目可以有多篇文档（名录、章节、人物等），按绑定筛选后再按项目截取。
            docs = self._documents_binding(dense + lexical, structured_ids)
            hits = self._fuse_candidates(
                dense, lexical, len(dense) + len(lexical),
                allowed_doc_ids=docs, relax_threshold=True,
            )
            hits = self._one_chunk_per_project(hits, top_k)
        else:
            vector = await self._embedding.embed_query(query)
            hits = await self._rank(query, vector, top_k)
        if not hits:
            return RetrievalResult(
                evidence=(), status=EvidenceStatus.FRESH,
                requested_mode=RetrievalMode.VECTOR, no_match=True,
                # 无证据时 match_status 必须与 no_match 一致；未注入实体目录的
                # generic 路径也不能返回 matched（否则调用方/评测误判为命中）。
                match_status="no_match",
                feedback="未检索到可靠的非遗资料。",
            )
        return RetrievalResult(
            evidence=tuple(self._evidence_for_hits(hits)),
            status=EvidenceStatus.FRESH,
            requested_mode=RetrievalMode.VECTOR,
            no_match=False,
            match_status="generic" if self._catalog_is_governed else "matched",
        )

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
                        f"lexical/vector reciprocal-rank score={hit.score:.6f}; "
                        f"chunk={hit.chunk.chunk_id}"
                    ),
                )
            )
        return evidence

    async def retrieve(self, request: RetrievalRequest) -> RetrievalResult:
        if request.mode != RetrievalMode.VECTOR:
            raise ValueError("CorpusKnowledgeRetriever 仅支持 vector 检索模式")
        query = request.query.strip()
        if not query:
            return RetrievalResult(
                evidence=(),
                status=EvidenceStatus.FRESH,
                requested_mode=request.mode,
            )
        if request.top_k < 1:
            raise ValueError(f"top_k 必须为正整数: {request.top_k}")
        analysis = self._subject_analysis(query)
        if (self._catalog_is_governed and analysis is not None
                and analysis.subjects):
            return await self._retrieve_subjects(
                analysis.rewritten_query or query, analysis, request.top_k,
            )
        return await self._generic_or_old(
            analysis.rewritten_query if analysis is not None else query,
            request.top_k,
            analysis,
        )
