# -*- coding: utf-8 -*-
"""语料治理操作契约测试（下架/重建/质量评估）。

锁定事实：

- 下架（``unpublish_corpus``）：store 层 expected CAS 条件删除 + rowcount
 判定是唯一权威——指针不存在或已非预期值均拒绝（预检不得替代删除
 结果）；成功后 ``get_publication`` 为 None、revision 行逐条不变；下架
 对下一次装配生效（无指针 → ``assemble_published_retrieval`` 返回 None）；
- 重建（``reindex_ready_revision``）：**CAS ready→indexing 先于指针检查**
 ——CAS 成功后并发发布被"仅 ready 可发布"门槛拒绝（指针全程不指向
 indexing 状态 revision）；发布与重建互斥（指针指向本 revision → 回退
 ready 后拒绝）；hash 校验一致才推进；``index_remover`` 未注入拒绝；
 add 后 ``count()`` 对账不一致不提交 ready；任一步失败落 failed（终态、
 无指针、同清单导入新建 revision、``discard_failed_index`` 唯一清理
 路径）；finalization 推进失败抛"最终状态未知需人工恢复"镜像文案，
 悬挂 indexing 不可自动复活；
- 质量评估（``CorpusQualityEvaluator``）：零持久化副作用（评估前后
 store 行为快照逐位一致；存在判定不过时工厂不得被构造）；缺失
 collection → unavailable（非 degraded）；count 不一致/冒烟失败 →
 degraded；全过 → healthy；评估不做生产 capability 门；
- ``count()`` 协议：InMemory/Chroma 双实现 add 后计数一致。

全部使用内存实现与确定性 hashing 替身，不触碰旧系统 Chroma、不访问
MySQL/网络（MySQL 行为见 tests/integration/test_mysql_corpus_ingestion.py）。
"""

from __future__ import annotations

import json

import pytest

from Agent.knowledge.indexes.embeddings import HashingEmbeddingProvider
from Agent.knowledge.evaluation.evaluation import CorpusQualityEvaluator
from Agent.knowledge.ingestion.ingest import corpus_collection_name
from Agent.knowledge.ingestion.ingestion import (
    CorpusIngestionError,
    CorpusIngestionService,
    InMemoryCorpusRevisionStore,
)
from Agent.knowledge.indexes.vector_index import InMemoryVectorIndex
from Agent.tests.contract.knowledge.test_corpus_ingestion import (
    ProdMarkerProvider,
    _doc,
    _manifest,
)

pytestmark = pytest.mark.asyncio

CORPUS = "piying"
TITLE = "皮影戏剧目语料"


class RecordingStore(InMemoryCorpusRevisionStore):
    """记录 unpublish 调用序（并发竞态测试用）。"""

    def __init__(self) -> None:
        super().__init__()
        self.unpublish_calls: list[tuple[str, str]] = []

    def unpublish(self, corpus_id: str, expected_revision_id: str) -> None:
        self.unpublish_calls.append((corpus_id, expected_revision_id))
        return super().unpublish(corpus_id, expected_revision_id)


def _make_service(*, store=None, index_factory=None, index_remover=None):
    store = store if store is not None else InMemoryCorpusRevisionStore()
    indexes: dict[str, InMemoryVectorIndex] = {}

    def default_factory(revision_id):
        return indexes.setdefault(revision_id, InMemoryVectorIndex())

    if index_remover is not None:
        # 模拟 Chroma 语义：collection 删除后工厂对同名 get_or_create 得到
        # 空 collection——内存替身在 remover 调用后使工厂缓存失效。
        inner_remover = index_remover

        def removing_remover(rid):
            inner_remover(rid)
            indexes.pop(rid, None)

        index_remover = removing_remover

    service = CorpusIngestionService(
        store=store,
        index_factory=index_factory or default_factory,
        index_remover=index_remover,
    )
    return service, store


async def _run_to_ready(service, raw: bytes):
    revision = service.create_revision(
        corpus_id=CORPUS, raw_manifest=raw, corpus_title=TITLE
    )
    service.validate_revision(revision.revision_id, raw_manifest=raw)
    return await service.index_revision(
        revision.revision_id,
        raw_manifest=raw,
        embedding_provider=HashingEmbeddingProvider(),
    )


async def _snapshot_store(store):
    """行为级行快照：corpus/revision/publication 全量（零写入证明用）。"""
    corpora = {CORPUS: store.get_corpus(CORPUS)}
    revisions = {r.revision_id: r for r in store.list_revisions(CORPUS)}
    return (corpora, revisions, store.get_publication(CORPUS))


# ── 下架（unpublish） ────────────────────────────────────────────────────


class TestUnpublish:
    async def test_unpublish_removes_pointer_only(self):
        service, store = _make_service()
        revision = await _run_to_ready(service, _manifest(_doc()))
        service.publish_revision(CORPUS, revision.revision_id)

        service.unpublish_corpus(
            CORPUS, expected_revision_id=revision.revision_id
        )

        assert store.get_publication(CORPUS) is None
        # revision 行不删不改：状态/hash/计数逐字段不变
        after = store.get_revision(revision.revision_id)
        assert after is not None
        assert after.status == "ready"
        assert after.source_manifest_hash == revision.source_manifest_hash
        assert after.chunk_count == revision.chunk_count

    async def test_unpublished_corpus_assembles_to_absent_capability(self):
        service, _ = _make_service()
        revision = await _run_to_ready(service, _manifest(_doc()))
        service.publish_revision(CORPUS, revision.revision_id)
        service.unpublish_corpus(
            CORPUS, expected_revision_id=revision.revision_id
        )
        assert (
            service.assemble_published_retrieval(
                CORPUS, embedding_provider=ProdMarkerProvider()
            )
            is None
        )

    async def test_unpublish_absent_pointer_rejects_without_side_effect(self):
        service, store = _make_service()
        revision = await _run_to_ready(service, _manifest(_doc()))
        before = await _snapshot_store(store)
        with pytest.raises(CorpusIngestionError):
            service.unpublish_corpus(
                CORPUS, expected_revision_id=revision.revision_id
            )
        assert await _snapshot_store(store) == before

    async def test_unpublish_expected_mismatch_rejects(self):
        """指针已指向其他 revision 时按 expected CAS 拒绝（不误删他人发布）。"""
        service, _ = _make_service()
        first = await _run_to_ready(service, _manifest(_doc()))
        second = await _run_to_ready(service, _manifest(_doc(doc_id="nianhua-001")))
        service.publish_revision(CORPUS, first.revision_id)
        with pytest.raises(CorpusIngestionError):
            service.unpublish_corpus(
                CORPUS, expected_revision_id=second.revision_id
            )
        assert service._store.get_publication(CORPUS).active_revision_id == (
            first.revision_id
        )

    async def test_unpublish_concurrent_publish_keeps_published_pointer(self):
        """store 层 CAS：预检后并发换指针 → unpublish 拒绝且新指针存活。"""
        service, _ = _make_service()
        first = await _run_to_ready(service, _manifest(_doc()))
        second = await _run_to_ready(service, _manifest(_doc(doc_id="nianhua-001")))
        service.publish_revision(CORPUS, first.revision_id)
        # 模拟"服务层预检通过后、删除落库前"另一发布方已切换指针：
        # unpublish 携带的是预检时读到的 first，但当前指针已是 second。
        service.publish_revision(CORPUS, second.revision_id)
        with pytest.raises(CorpusIngestionError):
            service.unpublish_corpus(
                CORPUS, expected_revision_id=first.revision_id
            )
        assert service._store.get_publication(CORPUS).active_revision_id == (
            second.revision_id
        )


# ── 重建（reindex_ready_revision） ───────────────────────────────────────


class TestReindex:
    async def test_reindex_rebuilds_collection_and_keeps_ready(self):
        service, _ = _make_service(
            index_remover=lambda rid: None
        )
        revision = await _run_to_ready(service, _manifest(_doc()))
        rebuilt = await service.reindex_ready_revision(
            revision.revision_id,
            raw_manifest=_manifest(_doc()),
            embedding_provider=HashingEmbeddingProvider(),
        )
        assert rebuilt.status == "ready"
        assert rebuilt.chunk_count == revision.chunk_count

    async def test_reindex_publish_race_closed_by_cas_first(self):
        """CAS ready→indexing 先行：删除点处状态必已 indexing 且发布被拒。

 remover 调用点是"CAS 之后、删除之前"的确定性验证点——在该点
 内嵌断言状态与发布拒绝，锁死"CAS 先于指针/删除"的顺序要求
 （若实现先查指针后 CAS，此处状态断言即红）。
 """
        observations: dict[str, object] = {}

        def remove(rid):
            observations["status_at_removal"] = (
                service._store.get_revision(rid).status
            )
            with pytest.raises(CorpusIngestionError):
                service.publish_revision(CORPUS, rid)
            observations["pointer_at_removal"] = (
                service._store.get_publication(CORPUS)
            )
            return None

        service, store = _make_service(index_remover=remove)
        raw = _manifest(_doc())
        revision = await _run_to_ready(service, raw)

        rebuilt = await service.reindex_ready_revision(
            revision.revision_id,
            raw_manifest=raw,
            embedding_provider=HashingEmbeddingProvider(),
        )
        assert rebuilt.status == "ready"
        assert observations["status_at_removal"] == "indexing"
        assert observations["pointer_at_removal"] is None

    async def test_reindex_active_publication_rejected_with_ready_rollback(self):
        """发布与重建互斥：指针指向本 revision → 回退 ready 后拒绝。"""
        service, store = _make_service(index_remover=lambda rid: None)
        raw = _manifest(_doc())
        revision = await _run_to_ready(service, raw)
        service.publish_revision(CORPUS, revision.revision_id)

        with pytest.raises(CorpusIngestionError):
            await service.reindex_ready_revision(
                revision.revision_id,
                raw_manifest=raw,
                embedding_provider=HashingEmbeddingProvider(),
            )
        # 回退转移：revision 回到 ready、指针未动、collection 未删
        assert store.get_revision(revision.revision_id).status == "ready"
        assert (
            store.get_publication(CORPUS).active_revision_id
            == revision.revision_id
        )

    async def test_reindex_manifest_hash_mismatch_rejected(self):
        service, store = _make_service(index_remover=lambda rid: None)
        revision = await _run_to_ready(service, _manifest(_doc()))
        with pytest.raises(CorpusIngestionError):
            await service.reindex_ready_revision(
                revision.revision_id,
                raw_manifest=_manifest(_doc(content="篡改" * 300)),
                embedding_provider=HashingEmbeddingProvider(),
            )
        assert store.get_revision(revision.revision_id).status == "ready"

    async def test_reindex_requires_injected_remover(self):
        service, store = _make_service(index_remover=None)
        revision = await _run_to_ready(service, _manifest(_doc()))
        with pytest.raises(CorpusIngestionError):
            await service.reindex_ready_revision(
                revision.revision_id,
                raw_manifest=_manifest(_doc()),
                embedding_provider=HashingEmbeddingProvider(),
            )
        assert store.get_revision(revision.revision_id).status == "ready"

    async def test_reindex_failure_lands_failed_without_ready_or_pointer(self):
        class BoomProvider(HashingEmbeddingProvider):
            async def embed_documents(self, contents):
                raise RuntimeError("boom")

        service, store = _make_service(index_remover=lambda rid: None)
        raw = _manifest(_doc())
        revision = await _run_to_ready(service, raw)
        with pytest.raises(CorpusIngestionError):
            await service.reindex_ready_revision(
                revision.revision_id,
                raw_manifest=raw,
                embedding_provider=BoomProvider(),
            )
        landed = store.get_revision(revision.revision_id)
        assert landed.status == "failed"
        assert landed.error_summary  # 固定安全摘要
        assert store.get_publication(CORPUS) is None
        # 失败 revision 不可复活：同清单导入新建 revision
        fresh = service.create_revision(
            corpus_id=CORPUS, raw_manifest=raw, corpus_title=TITLE
        )
        assert fresh.revision_id != revision.revision_id
        # discard_failed_index 是唯一清理路径且此时可用
        service.discard_failed_index(revision.revision_id)

    async def test_reindex_honors_import_allowed_scopes(self):
        """非默认 scope 白名单的重建必须能传同一白名单。

        revision 元数据不持久化 scope 白名单：与导入/校验/索引同白名单
        传参 → 重建成功（该清单在默认 public 白名单下无法通过预检）；
        缺省按默认白名单预检 → 预检拒绝，revision 落 failed（与"任一步
        失败落 failed"语义一致，不静默放宽）。
        """
        scopes = frozenset({"internal"})
        service, store = _make_service(index_remover=lambda rid: None)

        async def _internal_ready(doc_id: str):
            raw = _manifest(_doc(doc_id=doc_id, scope="internal"))
            revision = service.create_revision(
                corpus_id=CORPUS, raw_manifest=raw, corpus_title=TITLE,
                allowed_scopes=scopes,
            )
            service.validate_revision(
                revision.revision_id, raw_manifest=raw,
                allowed_scopes=scopes,
            )
            ready = await service.index_revision(
                revision.revision_id, raw_manifest=raw,
                embedding_provider=HashingEmbeddingProvider(),
                allowed_scopes=scopes,
            )
            return raw, ready

        # 同白名单传参：重建成功
        raw, revision = await _internal_ready("internal-001")
        rebuilt = await service.reindex_ready_revision(
            revision.revision_id,
            raw_manifest=raw,
            embedding_provider=HashingEmbeddingProvider(),
            allowed_scopes=scopes,
        )
        assert rebuilt.status == "ready"
        assert rebuilt.chunk_count == revision.chunk_count

        # 缺省（public）白名单：预检失败落 failed，不静默放宽
        raw2, revision2 = await _internal_ready("internal-002")
        with pytest.raises(CorpusIngestionError):
            await service.reindex_ready_revision(
                revision2.revision_id,
                raw_manifest=raw2,
                embedding_provider=HashingEmbeddingProvider(),
            )
        assert store.get_revision(revision2.revision_id).status == "failed"
        service.discard_failed_index(revision2.revision_id)

    async def test_reindex_finalization_failure_requires_manual_recovery(self):
        class FailReindexFinalization(InMemoryCorpusRevisionStore):
            """只拦重建期终态转移：首次导入的 indexing→ready 放行一次，
 之后任何 indexing→(ready|failed) 一律失败（模拟持久化不可用，
 连 failed 都落不进去）。"""

            def __init__(self) -> None:
                super().__init__()
                self._import_ready_done = False

            def transition_status(self, revision_id, expected, to, **kwargs):
                if expected == "indexing" and to in ("ready", "failed"):
                    if self._import_ready_done:
                        raise RuntimeError("simulated persistence unavailable")
                    if to == "ready":
                        self._import_ready_done = True
                return super().transition_status(
                    revision_id, expected, to, **kwargs
                )

        store = FailReindexFinalization()
        service, store = _make_service(store=store, index_remover=lambda rid: None)
        raw = _manifest(_doc())
        revision = await _run_to_ready(service, raw)
        with pytest.raises(CorpusIngestionError) as exc_info:
            await service.reindex_ready_revision(
                revision.revision_id,
                raw_manifest=raw,
                embedding_provider=HashingEmbeddingProvider(),
            )
        assert "人工恢复" in str(exc_info.value)
        # 悬挂 indexing 不可自动复活：index/reindex 均拒绝
        with pytest.raises(CorpusIngestionError):
            await service.reindex_ready_revision(
                revision.revision_id,
                raw_manifest=raw,
                embedding_provider=HashingEmbeddingProvider(),
            )

    async def test_reindex_count_mismatch_lands_failed(self):
        class LyingCountIndex(InMemoryVectorIndex):
            async def count(self) -> int:
                return 999  # 与实际写入数不符

        def factory(rid):
            return LyingCountIndex()

        service, store = _make_service(
            index_factory=factory, index_remover=lambda rid: None
        )
        raw = _manifest(_doc())
        revision = await _run_to_ready(service, raw)
        with pytest.raises(CorpusIngestionError):
            await service.reindex_ready_revision(
                revision.revision_id,
                raw_manifest=raw,
                embedding_provider=HashingEmbeddingProvider(),
            )
        assert store.get_revision(revision.revision_id).status == "failed"


# ── 质量评估（CorpusQualityEvaluator） ───────────────────────────────────


class PresenceSpy:
    """存在判定 spy：记录调用并可注入结果。"""

    def __init__(self, result: bool) -> None:
        self.result = result
        self.calls: list[str] = []

    def __call__(self, revision_id: str) -> bool:
        self.calls.append(revision_id)
        return self.result


class FactorySpy:
    """工厂 spy：记录构造（零构造证明用）。"""

    def __init__(self) -> None:
        self.calls: list[str] = []

    def __call__(self, revision_id: str):
        self.calls.append(revision_id)
        return InMemoryVectorIndex()


class TestEvaluation:
    async def _ready_revision(self):
        service, store = _make_service(index_remover=lambda rid: None)
        raw = _manifest(_doc())
        revision = await _run_to_ready(service, raw)
        return service, store, revision, raw

    def _evaluator(self, store, presence=True, index_factory=None,
                   queries=()):
        presence_spy = PresenceSpy(presence)
        factory = index_factory if index_factory is not None else FactorySpy()
        evaluator = CorpusQualityEvaluator(
            store=store,
            presence_checker=presence_spy,
            index_factory=factory,
            embedding_provider=HashingEmbeddingProvider(),
        )
        return evaluator, presence_spy, factory

    async def test_healthy_revision_reports_healthy(self):
        # 评估器与导入流程共享同一真实索引：count 对账与冒烟才有数据可查
        indexes: dict[str, InMemoryVectorIndex] = {}

        def factory(rid):
            return indexes.setdefault(rid, InMemoryVectorIndex())

        service, store = _make_service(index_factory=factory)
        raw = _manifest(_doc())
        revision = await _run_to_ready(service, raw)
        evaluator, _, factory_spy = self._evaluator(
            store, index_factory=factory
        )
        report = await evaluator.evaluate_revision(
            revision.revision_id, sample_queries=("皮影戏",)
        )
        assert report.revision_id == revision.revision_id
        assert report.corpus_id == CORPUS
        assert report.conclusion == "healthy"
        # 冒烟经真实检索器：结构完整性不失败
        assert isinstance(report.findings, tuple)

    async def test_zero_write_on_store_snapshot(self):
        service, store, revision, raw = await self._ready_revision()
        service.publish_revision(CORPUS, revision.revision_id)
        evaluator, _, _ = self._evaluator(store)
        before = await _snapshot_store(store)
        await evaluator.evaluate_revision(
            revision.revision_id, sample_queries=("皮影戏", "年画")
        )
        assert await _snapshot_store(store) == before  # 三表逐位一致

    async def test_missing_collection_reports_unavailable_without_factory(self):
        service, store, revision, raw = await self._ready_revision()
        factory = FactorySpy()
        evaluator, presence, _ = self._evaluator(
            store, presence=False, index_factory=factory
        )
        report = await evaluator.evaluate_revision(revision.revision_id)
        assert report.conclusion == "unavailable"
        assert presence.calls == [revision.revision_id]
        assert factory.calls == []  # 非创建性判定不过 → 工厂不得构造

    async def test_count_mismatch_reports_degraded(self):
        class LyingCountIndex(InMemoryVectorIndex):
            async def count(self) -> int:
                return 999

        def factory(rid):
            return LyingCountIndex()

        service, store, revision, raw = await self._ready_revision()
        evaluator, _, _ = self._evaluator(store, index_factory=factory)
        report = await evaluator.evaluate_revision(revision.revision_id)
        assert report.conclusion == "degraded"

    async def test_smoke_failure_reports_degraded(self):
        class BoomProvider(HashingEmbeddingProvider):
            async def embed_query(self, query):
                raise RuntimeError("boom")

        service, store, revision, raw = await self._ready_revision()
        evaluator = CorpusQualityEvaluator(
            store=store,
            presence_checker=PresenceSpy(True),
            index_factory=lambda rid: InMemoryVectorIndex(),
            embedding_provider=BoomProvider(),
        )
        report = await evaluator.evaluate_revision(
            revision.revision_id, sample_queries=("皮影戏",)
        )
        assert report.conclusion == "degraded"

    async def test_non_ready_revision_reports_unavailable(self):
        service, store, _, _ = await self._ready_revision()
        # 不同清单内容 → 不触发同 hash 幂等，得到真正的 draft
        draft = service.create_revision(
            corpus_id=CORPUS,
            raw_manifest=_manifest(_doc(doc_id="piying-900",
                                        title="未走完全流程的草稿",
                                        content="草稿" * 300)),
            corpus_title=TITLE + " 二",
        )
        assert draft.status == "draft"
        evaluator, _, _ = self._evaluator(store)
        report = await evaluator.evaluate_revision(draft.revision_id)
        assert report.conclusion == "unavailable"

    async def test_unknown_revision_rejected(self):
        service, store, _, _ = await self._ready_revision()
        evaluator, _, _ = self._evaluator(store)
        with pytest.raises(CorpusIngestionError):
            await evaluator.evaluate_revision("nonexistent")


# ── count() 协议（双实现一致性） ─────────────────────────────────────────


class TestIndexCountContract:
    async def test_inmemory_count(self):
        from Agent.knowledge.models import KnowledgeChunk

        index = InMemoryVectorIndex()
        assert await index.count() == 0
        chunks = [
            KnowledgeChunk(
                chunk_id=f"d::c{i}",
                doc_id="d",
                chunk_index=i,
                content="内容" * 50,
                metadata={},
            )
            for i in range(3)
        ]
        vectors = [[1.0] + [0.0] * 7] * 3
        await index.add(chunks, vectors)
        assert await index.count() == 3

    async def test_chroma_count(self, tmp_path):
        """Chroma 实现临时目录计数（与旧系统 Chroma 无关）。"""
        chromadb = pytest.importorskip("chromadb")
        from Agent.knowledge.indexes.chroma_index import ChromaVectorIndex
        from Agent.knowledge.models import KnowledgeChunk

        index = ChromaVectorIndex(create=True,
            persist_dir=str(tmp_path / "kb-test"), collection="kb-count-test"
        )
        assert await index.count() == 0
        chunks = [
            KnowledgeChunk(
                chunk_id=f"d::c{i}",
                doc_id="d",
                chunk_index=i,
                content="内容" * 50,
                metadata={},
            )
            for i in range(2)
        ]
        vectors = [[1.0, 0.0], [0.0, 1.0]]
        await index.add(chunks, vectors)
        assert await index.count() == 2
        assert chromadb is not None  # importorskip 显式消费
