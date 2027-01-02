# -*- coding: utf-8 -*-
"""语料质量评估服务（显式运维动作，零持久化副作用）。

对 ready revision 产出确定性健康度报告，供治理编排（导入 → 发布 →
评估）在切换/重建前核验语料可用性。与状态机解耦：评估只读，不落库、
不改 revision 状态、不触发清理。

zero-write 边界：

- **存在判定（presence_checker）先行且非创建性**——生产实现基于索引
  客户端只读集合名单核对；不得复用 ``get_or_create_collection`` 语义
  的工厂做"可打开性"检查，否则评估缺失 collection 会顺手创建空
  collection（磁盘副作用 + unavailable 误判 degraded）；
- 存在判定不过 → **不得构造索引工厂**；结论 ``unavailable``；
- ``count()`` 对账 / 冒烟检索失败只影响结论词表（``degraded``），不产
  生任何写入；
- 评估不做生产 capability 门（与检索装配的生产行为无关，仅读）。

注入面：store（元数据与发布指针）、presence_checker（非创建性存在
判定）、index_factory（存在时构造索引做 count 对账）、embedding_provider
（可选样例查询冒烟经真实检索器）。全部显式注入，无全局状态。
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Callable, Sequence

from Agent.knowledge.retrieval.corpus_retrieval import CorpusKnowledgeRetriever
from Agent.knowledge.indexes.embeddings import EmbeddingProvider
from Agent.knowledge.ingestion.ingest import corpus_collection_name
from Agent.knowledge.ingestion.ingestion import (
    CorpusIngestionError,
    CorpusRevisionStore,
    RevisionStatus,
)
from Agent.knowledge.protocols import RetrievalMode, RetrievalRequest
from Agent.knowledge.indexes.vector_index import VectorKnowledgeIndex

__all__ = ["CorpusEvaluationReport", "CorpusQualityEvaluator"]


@dataclass(frozen=True)
class CorpusEvaluationReport:
    """一次评估的确定性报告（仅返回值，不落库）。"""

    revision_id: str
    corpus_id: str
    #: 结论词表：healthy / degraded / unavailable（确定性规则推导）
    conclusion: str
    #: 逐项检查发现（固定安全文案，不含内部异常细节）
    findings: tuple[str, ...]
    checked_at: str


class CorpusQualityEvaluator:
    """ready revision 健康度评估（零写入；显式注入；无全局状态）。

    结论推导规则（确定性）：

    - revision 不存在 → ``CorpusIngestionError``（拒绝，非报告）；
    - 状态非 ready，或存在判定不过 → ``unavailable``（存在判定不过时
      索引工厂不得被构造）；
    - ``count()`` 与元数据 chunk_count 不一致，或冒烟检索失败/结构不
      完整 → ``degraded``；
    - 全部通过 → ``healthy``。
    """

    def __init__(
        self,
        *,
        store: CorpusRevisionStore,
        presence_checker: Callable[[str], bool],
        index_factory: Callable[[str], VectorKnowledgeIndex],
        embedding_provider: EmbeddingProvider,
    ) -> None:
        self._store = store
        self._presence_checker = presence_checker
        self._index_factory = index_factory
        self._embedding = embedding_provider

    async def evaluate_revision(
        self, revision_id: str, *, sample_queries: Sequence[str] = ()
    ) -> CorpusEvaluationReport:
        revision = self._store.get_revision(revision_id)
        if revision is None:
            raise CorpusIngestionError("revision 不存在")
        findings: list[str] = []
        if revision.status != RevisionStatus.READY.value:
            findings.append("revision 状态非 ready，索引不可用")
            return self._report(revision, "unavailable", findings)
        if revision.collection_name != corpus_collection_name(revision_id):
            findings.append("revision collection 名与规则不符")
            return self._report(revision, "unavailable", findings)
        if not self._presence_checker(revision_id):
            findings.append("索引 collection 不存在（非创建性判定）")
            return self._report(revision, "unavailable", findings)

        if revision.chunk_count is None:
            findings.append("元数据 chunk 计数缺失")
            return self._report(revision, "unavailable", findings)

        degraded = False
        index = self._index_factory(revision_id)
        actual = await index.count()
        if actual != revision.chunk_count:
            findings.append(
                f"索引计数 {actual} 与元数据 chunk_count "
                f"{revision.chunk_count} 不一致"
            )
            degraded = True

        if sample_queries:
            retriever = CorpusKnowledgeRetriever(
                embedding_provider=self._embedding,
                index=index,
            )
            for query in sample_queries:
                try:
                    result = await retriever.retrieve(
                        RetrievalRequest(query=query, mode=RetrievalMode.VECTOR)
                    )
                except Exception:  # noqa: BLE001 — 冒烟失败收敛为 degraded
                    findings.append(f"冒烟检索失败（query 长度 {len(query)}）")
                    degraded = True
                    continue
                for evidence in result.evidence:
                    provenance = dict(evidence.provenance)
                    if "doc_id" not in provenance or "chunk_id" not in provenance:
                        findings.append("冒烟命中 provenance 缺失 doc/chunk 定位")
                        degraded = True
                        break

        if degraded:
            return self._report(revision, "degraded", findings)
        findings.append("元数据、索引计数与冒烟检索检查全部通过")
        return self._report(revision, "healthy", findings)

    @staticmethod
    def _report(revision, conclusion: str, findings: list[str]) -> CorpusEvaluationReport:
        return CorpusEvaluationReport(
            revision_id=revision.revision_id,
            corpus_id=revision.corpus_id,
            conclusion=conclusion,
            findings=tuple(findings),
            checked_at=datetime.now().astimezone().isoformat(
                timespec="microseconds"
            ),
        )
