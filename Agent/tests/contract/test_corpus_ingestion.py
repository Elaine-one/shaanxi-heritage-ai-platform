# -*- coding: utf-8 -*-
"""B07-C5.4：语料导入/版本管理契约测试（预检/切块/状态机/发布/装配）。

固化事实（批次验收条件）：

- 清单预检纯函数 fail-closed：空文件/非法 JSON/非对象行/未知键
  （``extra="forbid"``）/非法 UTF-8/重复 ``doc_id``/非法 scope 词法与
  白名单外 scope/非法 metadata/空白或超限正文/控制字符/字节与文档数超限
  一律拒绝，错误聚合返回，且失败**零副作用**（不建 corpus/revision）；
- 确定性切块：同输入逐位一致（固定窗口 500/重叠 50），chunk identity
  与顺序稳定，不依赖 tokenizer/网络/环境随机性；
- 状态机（draft → validated → indexing → ready；失败落 failed 终态）：
  越序推进拒绝、清单 hash 不匹配拒绝、同 hash 导入幂等、validate/index
  重入幂等、失败后重试新建 revision（失败 revision 不可复活）；
- 索引失败 fail-closed：落 failed + 固定安全摘要、**不得出现 ready/
  半发布**（无 publication 指向）、不影响同 corpus 已发布 revision；
- 发布/回滚只切换指针：不改写任何 revision 行；仅 ready 可发布；跨
  corpus 发布拒绝；
- 发布装配（``assemble_published_retrieval``）：无指针 → None（能力
  缺席）；未声明生产标记的 provider 拒绝（无开关）；指针指向非 ready
  revision 拒绝；evidence provenance 携带 corpus/document/revision/chunk
  维度；跨 corpus 检索隔离；
- ``discard_failed_index``：仅 failed、仅精确按名清理、须显式注入 remover。

全部使用内存实现与确定性 hashing 替身，不触碰旧系统 Chroma、不访问
MySQL/网络（MySQL 集成行为见 tests/integration/test_mysql_corpus_ingestion.py）。
"""

from __future__ import annotations

import json

import pytest

from Agent.knowledge import ingest as ingest_module
from Agent.knowledge.embeddings import HashingEmbeddingProvider
from Agent.knowledge.ingest import (
    CHUNK_OVERLAP_CHARS,
    CHUNK_SIZE_CHARS,
    ManifestValidationError,
    chunk_content,
    chunk_id_for,
    corpus_collection_name,
    preview_manifest,
)
from Agent.knowledge.ingestion import (
    CorpusIngestionError,
    CorpusIngestionService,
    InMemoryCorpusRevisionStore,
    RevisionRecord,
    RevisionStatus,
)
from Agent.knowledge.protocols import RetrievalMode, RetrievalRequest
from Agent.knowledge.vector_index import InMemoryVectorIndex

pytestmark = pytest.mark.asyncio


class ProdMarkerProvider(HashingEmbeddingProvider):
    """仅用于装配路径测试的 hashing 替身（显式声明生产标记；仅限本文件）。"""

    production_semantic_embedding = True


class BoomIndex:
    """add 必失败的索引替身（模拟索引中途故障）。"""

    async def add(self, chunks, vectors):
        raise RuntimeError("boom")

    async def query(self, vector, top_k):
        return []


class FailReadyOnceStore(InMemoryCorpusRevisionStore):
    """模拟索引已成功、但最终 ``indexing -> ready`` CAS 提交失败。

    后续 ``indexing -> failed`` 仍可用，用来证明服务不会遗留悬挂
    indexing revision，也不会把已写索引误报为 ready。
    """

    def transition_status(self, revision_id, expected, to, **kwargs):
        if (
            expected == RevisionStatus.INDEXING.value
            and to == RevisionStatus.READY.value
        ):
            raise RuntimeError("simulated ready commit failure")
        return super().transition_status(revision_id, expected, to, **kwargs)


class FailAllFinalizationStore(InMemoryCorpusRevisionStore):
    """模拟最终状态库不可用：不得谎称 failed 已持久化。"""

    def transition_status(self, revision_id, expected, to, **kwargs):
        if expected == RevisionStatus.INDEXING.value:
            raise RuntimeError("simulated persistence unavailable")
        return super().transition_status(revision_id, expected, to, **kwargs)


def _doc(**overrides) -> dict:
    base = {
        "doc_id": "piying-001",
        "title": "皮影戏概述",
        "content": "影人" * 300,
        "scope": "public",
        "language": "zh",
        "source": "合成样例语料（测试专用，非真实非遗内容）",
        "license": "CC0",
        "metadata": {"heritage_id": "IV-1"},
    }
    base.update(overrides)
    return base


def _manifest(*docs: dict) -> bytes:
    return ("\n".join(json.dumps(d, ensure_ascii=False) for d in docs) + "\n").encode(
        "utf-8"
    )


def _make_service(*, index_factory=None, index_remover=None):
    store = InMemoryCorpusRevisionStore()
    indexes: dict[str, InMemoryVectorIndex] = {}

    def default_factory(revision_id):
        return indexes.setdefault(revision_id, InMemoryVectorIndex())

    service = CorpusIngestionService(
        store=store,
        index_factory=index_factory or default_factory,
        index_remover=index_remover,
    )
    return service, store


async def _run_to_ready(service, corpus_id: str, raw: bytes, title: str):
    """导入 → 校验 → 索引，返回 ready revision 记录。"""
    revision = service.create_revision(
        corpus_id=corpus_id, raw_manifest=raw, corpus_title=title
    )
    service.validate_revision(revision.revision_id, raw_manifest=raw)
    return await service.index_revision(
        revision.revision_id,
        raw_manifest=raw,
        embedding_provider=HashingEmbeddingProvider(),
    )


# ── 清单预检（纯函数层反例矩阵） ─────────────────────────────────────────


class TestManifestPreview:
    def test_valid_preview_and_hash_stability(self):
        raw = _manifest(_doc(), _doc(doc_id="nianhua-001"))
        first = preview_manifest(raw, corpus_id="piying")
        second = preview_manifest(raw, corpus_id="piying")
        assert first.manifest_hash == second.manifest_hash
        assert first.document_count == 2
        assert first.chunk_count == second.chunk_count
        assert first.chunk_ids_by_doc["piying-001"] == (
            "piying-001::c0000",
            "piying-001::c0001",
        )  # 600 字符正文 → 2 块（窗口 500 + 尾块 150）

    def test_empty_file_rejected(self):
        with pytest.raises(ManifestValidationError):
            preview_manifest(b"", corpus_id="piying")
        with pytest.raises(ManifestValidationError):
            preview_manifest(b"\n\n  \n", corpus_id="piying")

    def test_invalid_json_rejected(self):
        with pytest.raises(ManifestValidationError) as exc_info:
            preview_manifest(b"{not-json\n", corpus_id="piying")
        assert any("JSON" in e for e in exc_info.value.errors)

    def test_non_object_line_rejected(self):
        raw = _manifest(_doc()) + b"[1,2,3]\n"
        with pytest.raises(ManifestValidationError) as exc_info:
            preview_manifest(raw, corpus_id="piying")
        assert any("JSON 对象" in e for e in exc_info.value.errors)

    def test_unknown_key_rejected(self):
        raw = _manifest(_doc(untrusted_note="外部注入"))
        with pytest.raises(ManifestValidationError):
            preview_manifest(raw, corpus_id="piying")

    def test_invalid_utf8_rejected(self):
        raw = _manifest(_doc())[:-4] + b"\xff\xfe\n"
        with pytest.raises(ManifestValidationError) as exc_info:
            preview_manifest(raw, corpus_id="piying")
        assert any("UTF-8" in e for e in exc_info.value.errors)

    def test_duplicate_doc_id_rejected(self):
        raw = _manifest(_doc(), _doc())
        with pytest.raises(ManifestValidationError) as exc_info:
            preview_manifest(raw, corpus_id="piying")
        assert any("重复" in e for e in exc_info.value.errors)

    def test_invalid_scope_lexeme_rejected(self):
        raw = _manifest(_doc(scope="Bad Scope!"))
        with pytest.raises(ManifestValidationError):
            preview_manifest(raw, corpus_id="piying")

    def test_scope_allowlist_and_tightening(self):
        raw = _manifest(_doc(scope="internal"))
        with pytest.raises(ManifestValidationError):
            preview_manifest(raw, corpus_id="piying")  # 默认白名单不含 internal
        preview = preview_manifest(
            raw, corpus_id="piying", allowed_scopes=frozenset({"internal"})
        )
        assert preview.document_count == 1

    def test_invalid_corpus_id_rejected(self):
        raw = _manifest(_doc())
        for bad in ("", "UPPER", "含中文", "../escape", "a"):
            with pytest.raises(ValueError):
                preview_manifest(raw, corpus_id=bad)

    def test_metadata_unknown_key_rejected(self):
        raw = _manifest(_doc(metadata={"arbitrary_key": "v"}))
        with pytest.raises(ManifestValidationError):
            preview_manifest(raw, corpus_id="piying")

    def test_metadata_heritage_id_bad_lexeme_rejected(self):
        raw = _manifest(_doc(metadata={"heritage_id": "../etc"}))
        with pytest.raises(ManifestValidationError):
            preview_manifest(raw, corpus_id="piying")

    def test_blank_content_rejected(self):
        raw = _manifest(_doc(content="   \n\t "))
        with pytest.raises(ManifestValidationError):
            preview_manifest(raw, corpus_id="piying")

    def test_oversize_content_rejected(self):
        raw = _manifest(_doc(content="x" * (ingest_module.MAX_CONTENT_CHARS + 1)))
        with pytest.raises(ManifestValidationError) as exc_info:
            preview_manifest(raw, corpus_id="piying")
        assert any("超限" in e for e in exc_info.value.errors)

    def test_control_char_rejected(self):
        raw = _manifest(_doc(content="正文\x00含控制字符"))
        with pytest.raises(ManifestValidationError) as exc_info:
            preview_manifest(raw, corpus_id="piying")
        assert any("控制字符" in e for e in exc_info.value.errors)

    def test_aggregated_errors(self):
        raw = (
            json.dumps(_doc(), ensure_ascii=False).encode("utf-8")
            + b"\n{broken\n"
            + json.dumps(_doc(), ensure_ascii=False).encode("utf-8")
            + b"\n"
        )  # 第二行非法 JSON；第三行重复 doc_id
        with pytest.raises(ManifestValidationError) as exc_info:
            preview_manifest(raw, corpus_id="piying")
        assert len(exc_info.value.errors) >= 2  # 错误聚合（一次报全，不逐个试错）

    def test_manifest_size_limit(self, monkeypatch):
        monkeypatch.setattr(ingest_module, "MAX_MANIFEST_BYTES", 16)
        with pytest.raises(ManifestValidationError) as exc_info:
            preview_manifest(_manifest(_doc()), corpus_id="piying")
        assert any("超限" in e for e in exc_info.value.errors)

    def test_document_count_limit(self, monkeypatch):
        monkeypatch.setattr(ingest_module, "MAX_DOCUMENTS", 2)
        raw = _manifest(*(_doc(doc_id=f"doc-{i}") for i in range(3)))
        with pytest.raises(ManifestValidationError) as exc_info:
            preview_manifest(raw, corpus_id="piying")
        assert any("文档数超限" in e for e in exc_info.value.errors)


# ── 确定性切块与 identity ────────────────────────────────────────────────


class TestDeterministicChunking:
    def test_short_content_single_chunk(self):
        content = "影" * CHUNK_SIZE_CHARS
        assert chunk_content(content) == [content]

    def test_long_content_fixed_windows(self):
        content = "影人" * 300  # 600 字符 → 窗口 500 + 尾块 150（重叠 50）
        pieces = chunk_content(content)
        assert len(pieces) == 2
        assert pieces[0] == content[:CHUNK_SIZE_CHARS]
        assert pieces[1] == content[-150:]
        assert pieces[1][:CHUNK_OVERLAP_CHARS] == pieces[0][-CHUNK_OVERLAP_CHARS:]

    def test_replay_is_bitwise_identical(self):
        content = "确定性切块" * 400
        assert chunk_content(content) == chunk_content(content)

    def test_chunk_ids_stable_and_wellformed(self):
        assert chunk_id_for("piying-001", 0) == "piying-001::c0000"
        assert chunk_id_for("piying-001", 17) == "piying-001::c0017"

    def test_collection_name_and_lexeme(self):
        assert corpus_collection_name("rev-abc-001") == "kb-rev-abc-001"
        for bad in ("", "UPPER", "../escape", "x" * 49):
            with pytest.raises(ValueError):
                corpus_collection_name(bad)


# ── 状态机全流程与幂等 ───────────────────────────────────────────────────


class TestRevisionLifecycle:
    async def test_full_flow_to_ready(self):
        service, store = _make_service()
        raw = _manifest(_doc(), _doc(doc_id="nianhua-001", content="x" * 500))
        revision = service.create_revision(
            corpus_id="piying", raw_manifest=raw, corpus_title="皮影语料"
        )
        assert revision.status == RevisionStatus.DRAFT.value
        assert revision.collection_name == f"kb-{revision.revision_id}"
        validated = service.validate_revision(revision.revision_id, raw_manifest=raw)
        assert validated.status == RevisionStatus.VALIDATED.value
        assert validated.document_count == 2
        assert validated.chunk_count == 3  # 600 字符 → 2 块 + 500 字符 → 1 块
        ready = await service.index_revision(
            revision.revision_id,
            raw_manifest=raw,
            embedding_provider=HashingEmbeddingProvider(),
        )
        assert ready.status == RevisionStatus.READY.value
        assert ready.chunk_count == 3
        assert store.get_corpus("piying").title == "皮影语料"

    async def test_out_of_order_transitions_rejected(self):
        service, _ = _make_service()
        raw = _manifest(_doc())
        revision = service.create_revision(
            corpus_id="piying", raw_manifest=raw, corpus_title="皮影语料"
        )
        with pytest.raises(CorpusIngestionError):
            await service.index_revision(  # draft 不可直接索引
                revision.revision_id,
                raw_manifest=raw,
                embedding_provider=HashingEmbeddingProvider(),
            )
        with pytest.raises(CorpusIngestionError):
            service.publish_revision("piying", revision.revision_id)  # draft 不可发布
        service.validate_revision(revision.revision_id, raw_manifest=raw)
        with pytest.raises(CorpusIngestionError):
            service.publish_revision("piying", revision.revision_id)  # validated 不可发布

    async def test_hash_mismatch_rejected(self):
        service, store = _make_service()
        raw = _manifest(_doc())
        other = _manifest(_doc(doc_id="other-001"))
        revision = service.create_revision(
            corpus_id="piying", raw_manifest=raw, corpus_title="皮影语料"
        )
        with pytest.raises(CorpusIngestionError):
            service.validate_revision(revision.revision_id, raw_manifest=other)
        service.validate_revision(revision.revision_id, raw_manifest=raw)
        with pytest.raises(CorpusIngestionError):
            await service.index_revision(
                revision.revision_id,
                raw_manifest=other,
                embedding_provider=HashingEmbeddingProvider(),
            )
        assert store.get_revision(revision.revision_id).status == "validated"

    async def test_create_idempotent_same_hash(self):
        service, store = _make_service()
        raw = _manifest(_doc())
        first = service.create_revision(
            corpus_id="piying", raw_manifest=raw, corpus_title="皮影语料"
        )
        second = service.create_revision(
            corpus_id="piying", raw_manifest=raw, corpus_title="皮影语料改名"
        )
        assert first.revision_id == second.revision_id
        assert len(store.list_revisions("piying")) == 1

    async def test_validate_replay_idempotent(self):
        service, _ = _make_service()
        raw = _manifest(_doc())
        revision = service.create_revision(
            corpus_id="piying", raw_manifest=raw, corpus_title="皮影语料"
        )
        first = service.validate_revision(revision.revision_id, raw_manifest=raw)
        second = service.validate_revision(revision.revision_id, raw_manifest=raw)
        assert first.status == second.status == "validated"

    async def test_index_replay_idempotent(self):
        service, _ = _make_service()
        raw = _manifest(_doc())
        revision = service.create_revision(
            corpus_id="piying", raw_manifest=raw, corpus_title="皮影语料"
        )
        service.validate_revision(revision.revision_id, raw_manifest=raw)
        first = await service.index_revision(
            revision.revision_id,
            raw_manifest=raw,
            embedding_provider=HashingEmbeddingProvider(),
        )
        second = await service.index_revision(
            revision.revision_id,
            raw_manifest=raw,
            embedding_provider=HashingEmbeddingProvider(),
        )
        assert first.revision_id == second.revision_id
        assert first.status == second.status == "ready"

    async def test_same_manifest_after_failed_creates_new_revision(self):
        service, store = _make_service()
        raw = _manifest(_doc())
        failed = service.create_revision(
            corpus_id="piying", raw_manifest=raw, corpus_title="皮影语料"
        )
        store.transition_status(
            failed.revision_id, "draft", "failed", error_summary="历史失败", now="now"
        )
        retry = service.create_revision(
            corpus_id="piying", raw_manifest=raw, corpus_title="皮影语料"
        )
        assert retry.revision_id != failed.revision_id  # 失败 revision 不可复活
        assert retry.status == "draft"


# ── 索引失败 fail-closed ────────────────────────────────────────────────


class TestIndexFailure:
    async def test_index_failure_marks_failed_without_publication(self):
        service, store = _make_service(index_factory=lambda rid: BoomIndex())
        raw = _manifest(_doc())
        revision = service.create_revision(
            corpus_id="piying", raw_manifest=raw, corpus_title="皮影语料"
        )
        service.validate_revision(revision.revision_id, raw_manifest=raw)
        with pytest.raises(CorpusIngestionError) as exc_info:
            await service.index_revision(
                revision.revision_id,
                raw_manifest=raw,
                embedding_provider=HashingEmbeddingProvider(),
            )
        assert "failed" in str(exc_info.value)
        after = store.get_revision(revision.revision_id)
        assert after.status == "failed"
        assert after.error_summary  # 固定安全摘要落账
        assert store.get_publication("piying") is None  # 不得出现半发布

    async def test_ready_commit_failure_marks_failed_after_index_write(self):
        """索引成功后最终 CAS 失败，仍必须收敛为 failed。

        这是与 ``BoomIndex`` 不同的故障窗口：专属 collection 已经写入，
        但它仍不能被发布或装配；状态必须有可审计的失败结论。
        """
        store = FailReadyOnceStore()
        index = InMemoryVectorIndex()
        service = CorpusIngestionService(
            store=store, index_factory=lambda rid: index
        )
        raw = _manifest(_doc())
        revision = service.create_revision(
            corpus_id="piying", raw_manifest=raw, corpus_title="皮影语料"
        )
        service.validate_revision(revision.revision_id, raw_manifest=raw)

        with pytest.raises(CorpusIngestionError, match="已落 failed"):
            await service.index_revision(
                revision.revision_id,
                raw_manifest=raw,
                embedding_provider=HashingEmbeddingProvider(),
            )

        after = store.get_revision(revision.revision_id)
        assert after.status == RevisionStatus.FAILED.value
        assert after.error_summary == "知识索引或最终状态提交失败，revision 已落 failed"
        assert store.get_publication("piying") is None
        assert index._entries  # 索引已写入，证明覆盖的是最终状态失败窗口
        with pytest.raises(CorpusIngestionError):
            service.publish_revision("piying", revision.revision_id)

    async def test_finalization_unavailable_reports_unknown_not_false_failed(self):
        """若 failed 状态也无法持久化，必须明示状态未知。"""
        store = FailAllFinalizationStore()
        service = CorpusIngestionService(
            store=store, index_factory=lambda rid: InMemoryVectorIndex()
        )
        raw = _manifest(_doc())
        revision = service.create_revision(
            corpus_id="piying", raw_manifest=raw, corpus_title="皮影语料"
        )
        service.validate_revision(revision.revision_id, raw_manifest=raw)

        with pytest.raises(CorpusIngestionError, match="最终状态未知"):
            await service.index_revision(
                revision.revision_id,
                raw_manifest=raw,
                embedding_provider=HashingEmbeddingProvider(),
            )

        assert store.get_revision(revision.revision_id).status == RevisionStatus.INDEXING.value
        assert store.get_publication("piying") is None

    async def test_failed_revision_cannot_publish(self):
        service, _ = _make_service(index_factory=lambda rid: BoomIndex())
        raw = _manifest(_doc())
        revision = service.create_revision(
            corpus_id="piying", raw_manifest=raw, corpus_title="皮影语料"
        )
        service.validate_revision(revision.revision_id, raw_manifest=raw)
        with pytest.raises(CorpusIngestionError):
            await service.index_revision(
                revision.revision_id,
                raw_manifest=raw,
                embedding_provider=HashingEmbeddingProvider(),
            )
        with pytest.raises(CorpusIngestionError):
            service.publish_revision("piying", revision.revision_id)

    async def test_index_failure_preserves_published_revision(self):
        """同 corpus 已发布 revision 不受新 revision 索引失败影响。"""
        store = InMemoryCorpusRevisionStore()
        good = CorpusIngestionService(
            store=store, index_factory=lambda rid: InMemoryVectorIndex()
        )
        raw_v1 = _manifest(_doc())
        first = await _run_to_ready(good, "piying", raw_v1, "皮影语料")
        good.publish_revision("piying", first.revision_id)

        boom = CorpusIngestionService(store=store, index_factory=lambda rid: BoomIndex())
        raw_v2 = _manifest(_doc(), _doc(doc_id="extra-001"))
        second = boom.create_revision(
            corpus_id="piying", raw_manifest=raw_v2, corpus_title="皮影语料"
        )
        boom.validate_revision(second.revision_id, raw_manifest=raw_v2)
        with pytest.raises(CorpusIngestionError):
            await boom.index_revision(
                second.revision_id,
                raw_manifest=raw_v2,
                embedding_provider=HashingEmbeddingProvider(),
            )
        assert store.get_revision(second.revision_id).status == "failed"
        pointer = store.get_publication("piying")
        assert pointer.active_revision_id == first.revision_id  # 指针不动
        assert store.get_revision(first.revision_id).status == "ready"


# ── 发布指针（发布/回滚只切指针） ────────────────────────────────────────


class TestPublicationPointer:
    async def test_publish_and_rollback_switch_pointer_only(self):
        service, store = _make_service()
        raw_v1 = _manifest(_doc())
        v1 = await _run_to_ready(service, "piying", raw_v1, "皮影语料")
        service.publish_revision("piying", v1.revision_id)

        raw_v2 = _manifest(_doc(), _doc(doc_id="nianhua-001"))
        v2 = await _run_to_ready(service, "piying", raw_v2, "皮影语料")
        service.publish_revision("piying", v2.revision_id)
        assert store.get_publication("piying").active_revision_id == v2.revision_id

        service.publish_revision("piying", v1.revision_id)  # 回滚 = 指针切回
        assert store.get_publication("piying").active_revision_id == v1.revision_id
        # 两个 revision 均不被改写、不降级
        assert store.get_revision(v1.revision_id).status == "ready"
        assert store.get_revision(v2.revision_id).status == "ready"

    async def test_publish_cross_corpus_rejected(self):
        service, _ = _make_service()
        raw = _manifest(_doc())
        revision = service.create_revision(
            corpus_id="piying", raw_manifest=raw, corpus_title="皮影语料"
        )
        service.validate_revision(revision.revision_id, raw_manifest=raw)
        await service.index_revision(
            revision.revision_id,
            raw_manifest=raw,
            embedding_provider=HashingEmbeddingProvider(),
        )
        with pytest.raises(CorpusIngestionError):
            service.publish_revision("nianhua", revision.revision_id)


# ── 发布装配（retrieval 一致性） ─────────────────────────────────────────


class TestPublishedRetrieval:
    async def _published(self, corpus_id="piying", docs=None):
        service, store = _make_service()
        raw = _manifest(*(docs or [_doc()]))
        revision = await _run_to_ready(service, corpus_id, raw, "合成语料")
        service.publish_revision(corpus_id, revision.revision_id)
        return service, store, revision

    async def test_assemble_requires_production_marker(self):
        service, _, _ = await self._published()
        with pytest.raises(ValueError) as exc_info:
            service.assemble_published_retrieval(
                "piying", embedding_provider=HashingEmbeddingProvider()
            )
        assert "production_semantic_embedding" in str(exc_info.value)

    def test_assemble_no_publication_returns_none(self):
        service, _ = _make_service()
        raw = _manifest(_doc())
        service.create_revision(
            corpus_id="piying", raw_manifest=raw, corpus_title="皮影语料"
        )
        assert (
            service.assemble_published_retrieval(
                "piying", embedding_provider=ProdMarkerProvider()
            )
            is None
        )

    def test_assemble_non_ready_pointer_rejected(self):
        service, store = _make_service()
        raw = _manifest(_doc())
        revision = service.create_revision(
            corpus_id="piying", raw_manifest=raw, corpus_title="皮影语料"
        )
        store.publish("piying", revision.revision_id, "now")  # 指针指向 draft（不一致）
        with pytest.raises(CorpusIngestionError):
            service.assemble_published_retrieval(
                "piying", embedding_provider=ProdMarkerProvider()
            )

    async def test_assemble_evidence_provenance_full_chain(self):
        service, _, revision = await self._published()
        retriever = service.assemble_published_retrieval(
            "piying", embedding_provider=ProdMarkerProvider()
        )
        assert retriever.corpus_id == "piying"
        assert retriever.revision_id == revision.revision_id
        result = await retriever.retrieve(
            RetrievalRequest(query="影人", mode=RetrievalMode.VECTOR, top_k=3)
        )
        assert result.evidence
        provenance = result.evidence[0].provenance
        assert provenance["corpus_id"] == "piying"
        assert provenance["revision_id"] == revision.revision_id
        assert provenance["doc_id"] == "piying-001"
        assert provenance["chunk_id"].startswith("piying-001::c")
        assert provenance["scope"] == "public"
        assert provenance["title"] == "皮影戏概述"
        assert provenance["heritage_id"] == "IV-1"

    async def test_cross_corpus_isolation(self):
        service, _, _ = await self._published(corpus_id="piying")
        raw = _manifest(_doc(doc_id="nianhua-001"))
        nianhua = service.create_revision(
            corpus_id="nianhua", raw_manifest=raw, corpus_title="年画语料"
        )
        service.validate_revision(nianhua.revision_id, raw_manifest=raw)
        await service.index_revision(
            nianhua.revision_id,
            raw_manifest=raw,
            embedding_provider=HashingEmbeddingProvider(),
        )
        # nianhua 未发布 → 装配为 None；piying 的发布不影响 nianhua
        assert (
            service.assemble_published_retrieval(
                "nianhua", embedding_provider=ProdMarkerProvider()
            )
            is None
        )
        retriever = service.assemble_published_retrieval(
            "piying", embedding_provider=ProdMarkerProvider()
        )
        result = await retriever.retrieve(
            RetrievalRequest(query="年画", mode=RetrievalMode.VECTOR, top_k=10)
        )
        assert all(
            ev.provenance["corpus_id"] == "piying" for ev in result.evidence
        )


# ── 失败索引清理（显式、精确按名） ────────────────────────────────────────


class TestDiscardFailedIndex:
    def test_requires_remover(self):
        service, store = _make_service(index_factory=lambda rid: BoomIndex())
        revision = service.create_revision(
            corpus_id="piying",
            raw_manifest=_manifest(_doc()),
            corpus_title="皮影语料",
        )
        store.transition_status(
            revision.revision_id, "draft", "failed", error_summary="s", now="now"
        )
        with pytest.raises(CorpusIngestionError):
            service.discard_failed_index(revision.revision_id)

    def test_only_failed_and_exact_name(self):
        removed: list[str] = []
        service, store = _make_service(
            index_factory=lambda rid: BoomIndex(), index_remover=removed.append
        )
        ready = service.create_revision(
            corpus_id="piying",
            raw_manifest=_manifest(_doc()),
            corpus_title="皮影语料",
        )
        service.validate_revision(ready.revision_id, raw_manifest=_manifest(_doc()))
        with pytest.raises(CorpusIngestionError):
            service.discard_failed_index(ready.revision_id)  # 非 failed 拒绝

        failed = service.create_revision(
            corpus_id="nianhua",
            raw_manifest=_manifest(_doc(doc_id="nianhua-001")),
            corpus_title="年画语料",
        )
        store.transition_status(
            failed.revision_id, "draft", "failed", error_summary="s", now="now"
        )
        service.discard_failed_index(failed.revision_id)
        assert removed == [failed.revision_id]  # 精确按名（revision_id 定位）

    def test_name_mismatch_rejected(self):
        service, store = _make_service(
            index_factory=lambda rid: BoomIndex(),
            index_remover=lambda rid: pytest.fail("collection 名不符时不应清理"),
        )
        revision = service.create_revision(
            corpus_id="piying",
            raw_manifest=_manifest(_doc()),
            corpus_title="皮影语料",
        )
        tampered = store.transition_status(
            revision.revision_id, "draft", "failed", error_summary="s", now="now"
        )
        # 模拟元数据不一致：collection 名与 kb-<revision_id> 规则不符
        tampered_with_bad_name = RevisionRecord(
            revision_id=tampered.revision_id,
            corpus_id=tampered.corpus_id,
            status=tampered.status,
            source_manifest_hash=tampered.source_manifest_hash,
            document_count=tampered.document_count,
            chunk_count=tampered.chunk_count,
            collection_name="kb-other-revision",
            error_summary=tampered.error_summary,
            created_at=tampered.created_at,
            updated_at=tampered.updated_at,
        )
        store._revisions[tampered.revision_id] = tampered_with_bad_name
        with pytest.raises(CorpusIngestionError):
            service.discard_failed_index(tampered.revision_id)
