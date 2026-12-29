# -*- coding: utf-8 -*-
"""知识语料版本管理服务：不可变 revision 状态机 + 发布指针。

模型：

- **revision 是不可变语料快照**：一个 revision 对应一份清单（以原始字节
  SHA-256 为身份）与其确定性切块在同一 corpus 下的版本；revision 一旦
  离开 ``draft`` 即不可修改内容，失败/重做一律新建 revision。
- **状态机**（最小词表）：``draft → validated → indexing → ready``，任何
  前向推进失败落 ``failed``（终态，不可再发布、不可复活）。
- **发布指针独立于状态机**：``kb_publications`` 按 corpus 保存 active
  revision 指针；发布/回滚**只切换指针**，不删除、不改写任何 revision
  行——"superseded"即"曾为 active、现被新指针取代"的可推导事实，回滚 =
  把指针切回仍处于 ``ready`` 的旧 revision。
- **真相源分工**：corpus/revision 元数据（ID、状态、清单 hash、计数、
  collection 名、失败摘要）在 MySQL；chunk 正文与 embedding 唯一存于独立
  知识索引（per-revision collection，``kb-<revision_id>``）；本模块不复制
  任何正文到 MySQL。

fail-closed 边界：

- 预检失败/索引失败不产生 ready revision、不留半发布内容（失败 revision
  的专属 collection 无指针指向，永不进入检索装配）；
- 仅 ``ready`` revision 可被发布；指针指向非 ready revision 属元数据不
  一致，装配时拒绝（不静默降级）；
- 相同清单（同 corpus 同 hash）重复导入幂等返回既有非 failed revision；
- 索引失败后的残留 collection 仅经显式 ``discard_failed_index``（注入
  ``index_remover``）精确按名清理，本模块永不宽泛 delete/drop。

本模块无全局状态；store、嵌入 provider、索引工厂、删除器全部显式注入，
生产 Chroma 工厂在组合根侧提供（本模块不直接依赖 chromadb）。
"""

from __future__ import annotations

import asyncio
import hashlib
import uuid
from dataclasses import dataclass
from datetime import datetime
from enum import Enum
from typing import Callable, Protocol

from Agent.core.contracts.protocols import unfreeze_json
from Agent.core.contracts import utc_now
from Agent.knowledge.capability import require_production_embedding_provider
from Agent.knowledge.retrieval.corpus_retrieval import CorpusKnowledgeRetriever
from Agent.knowledge.indexes.embeddings import EmbeddingProvider
from Agent.knowledge.ingestion.ingest import (
    ManifestPreview,
    chunk_content,
    chunk_id_for,
    corpus_collection_name,
    preview_manifest,
)
from Agent.knowledge.models import KnowledgeChunk
from Agent.knowledge.protocols import (
    KnowledgeEvidence,
    RetrievalRequest,
    RetrievalResult,
)
from Agent.knowledge.indexes.vector_index import VectorKnowledgeIndex

__all__ = [
    "CorpusIngestionError",
    "RevisionStatus",
    "CorpusRecord",
    "RevisionRecord",
    "PublicationRecord",
    "CorpusRevisionStore",
    "InMemoryCorpusRevisionStore",
    "CorpusIngestionService",
    "PublishedCorpusKnowledgeRetriever",
]


class CorpusIngestionError(ValueError):
    """语料管理操作被拒绝或失败（固定安全文案，不泄露内部细节）。"""


class RevisionStatus(str, Enum):
    """revision 生命周期状态（最小词表；superseded 是指针维度的推导事实）。"""

    DRAFT = "draft"
    VALIDATED = "validated"
    INDEXING = "indexing"
    READY = "ready"
    FAILED = "failed"


@dataclass(frozen=True)
class CorpusRecord:
    corpus_id: str
    title: str
    description: str | None
    created_at: str
    updated_at: str


@dataclass(frozen=True)
class RevisionRecord:
    revision_id: str
    corpus_id: str
    status: str
    source_manifest_hash: str
    document_count: int | None
    chunk_count: int | None
    collection_name: str
    error_summary: str | None
    created_at: str
    updated_at: str


@dataclass(frozen=True)
class PublicationRecord:
    corpus_id: str
    active_revision_id: str
    published_at: str


class CorpusRevisionStore(Protocol):
    """corpus/revision 元数据与发布指针的持久化边界（可注入）。

    实现负责：MySQL ``kb_*`` 表或测试内存。全部方法为元数据操作，不触及
    chunk 正文/embedding。
    """

    def upsert_corpus(
        self, corpus_id: str, title: str, description: str | None, now: str
    ) -> None: ...

    def get_corpus(self, corpus_id: str) -> CorpusRecord | None: ...

    def create_revision(self, revision: RevisionRecord) -> None:
        """插入 revision 行；revision_id 已存在即失败（不覆盖）。"""
        ...

    def get_revision(self, revision_id: str) -> RevisionRecord | None: ...

    def find_revision_by_hash(
        self, corpus_id: str, manifest_hash: str, *, exclude_failed: bool
    ) -> RevisionRecord | None: ...

    def list_revisions(self, corpus_id: str) -> tuple[RevisionRecord, ...]: ...

    def transition_status(
        self,
        revision_id: str,
        expected: str,
        to: str,
        *,
        document_count: int | None = None,
        chunk_count: int | None = None,
        error_summary: str | None = None,
        now: str = "",
    ) -> RevisionRecord:
        """CAS 状态推进（expected 不匹配即失败；不满足则抛错）。"""
        ...

    def get_publication(self, corpus_id: str) -> PublicationRecord | None: ...

    def publish(self, corpus_id: str, revision_id: str, now: str) -> PublicationRecord:
        """切换发布指针（upsert 单行；不改写 revision 行）。"""
        ...

    def unpublish(self, corpus_id: str, expected_revision_id: str) -> None:
        """下架：按 expected CAS 条件删除发布指针单行。

        ``corpus_id`` 无指针或指针已非 ``expected_revision_id`` 时失败
        （rowcount/条件判定为唯一权威，预检不得替代删除结果）；不删
        revision 行、不删索引 collection。
        """
        ...


def _utc_now_iso() -> str:
    """revision 元数据时间戳：**UTC**（与项目唯一时钟 ``utc_now()`` 同源）。

    必须与 ``utc_now()`` 同源：``datetime.now().astimezone()`` 返回本地时区
    偏移，与 ``heritage_source`` 的同名函数口径不一致，会让同一批时间戳列
    混入不同基准。保留微秒精度。
    """
    return utc_now().isoformat(timespec="microseconds")


class InMemoryCorpusRevisionStore:
    """内存 store（仅测试/本地装配；非持久化实现，不声明生产能力）。"""

    def __init__(self) -> None:
        self._corpora: dict[str, CorpusRecord] = {}
        self._revisions: dict[str, RevisionRecord] = {}
        self._publications: dict[str, PublicationRecord] = {}

    def upsert_corpus(
        self, corpus_id: str, title: str, description: str | None, now: str
    ) -> None:
        existing = self._corpora.get(corpus_id)
        if existing is None:
            self._corpora[corpus_id] = CorpusRecord(
                corpus_id=corpus_id,
                title=title,
                description=description,
                created_at=now,
                updated_at=now,
            )
            return
        self._corpora[corpus_id] = CorpusRecord(
            corpus_id=corpus_id,
            title=title,
            description=description,
            created_at=existing.created_at,
            updated_at=now,
        )

    def get_corpus(self, corpus_id: str) -> CorpusRecord | None:
        return self._corpora.get(corpus_id)

    def create_revision(self, revision: RevisionRecord) -> None:
        if revision.revision_id in self._revisions:
            raise CorpusIngestionError("revision 已存在，拒绝覆盖写入")
        self._revisions[revision.revision_id] = revision

    def get_revision(self, revision_id: str) -> RevisionRecord | None:
        return self._revisions.get(revision_id)

    def find_revision_by_hash(
        self, corpus_id: str, manifest_hash: str, *, exclude_failed: bool
    ) -> RevisionRecord | None:
        for revision in self._revisions.values():
            if revision.corpus_id != corpus_id:
                continue
            if revision.source_manifest_hash != manifest_hash:
                continue
            if exclude_failed and revision.status == RevisionStatus.FAILED.value:
                continue
            return revision
        return None

    def list_revisions(self, corpus_id: str) -> tuple[RevisionRecord, ...]:
        return tuple(
            r for r in self._revisions.values() if r.corpus_id == corpus_id
        )

    def transition_status(
        self,
        revision_id: str,
        expected: str,
        to: str,
        *,
        document_count: int | None = None,
        chunk_count: int | None = None,
        error_summary: str | None = None,
        now: str = "",
    ) -> RevisionRecord:
        revision = self._revisions.get(revision_id)
        if revision is None or revision.status != expected:
            raise CorpusIngestionError(
                "revision 状态推进前置条件不满足，拒绝改写"
            )
        updated = RevisionRecord(
            revision_id=revision.revision_id,
            corpus_id=revision.corpus_id,
            status=to,
            source_manifest_hash=revision.source_manifest_hash,
            document_count=(
                document_count if document_count is not None
                else revision.document_count
            ),
            chunk_count=(
                chunk_count if chunk_count is not None else revision.chunk_count
            ),
            collection_name=revision.collection_name,
            error_summary=(
                error_summary if error_summary is not None
                else revision.error_summary
            ),
            created_at=revision.created_at,
            updated_at=now or _utc_now_iso(),
        )
        self._revisions[revision_id] = updated
        return updated

    def get_publication(self, corpus_id: str) -> PublicationRecord | None:
        return self._publications.get(corpus_id)

    def publish(
        self, corpus_id: str, revision_id: str, now: str
    ) -> PublicationRecord:
        record = PublicationRecord(
            corpus_id=corpus_id,
            active_revision_id=revision_id,
            published_at=now,
        )
        self._publications[corpus_id] = record
        return record

    def unpublish(self, corpus_id: str, expected_revision_id: str) -> None:
        """CAS 条件 pop：指针缺失或已非预期值即失败（不误删他人发布）。"""
        record = self._publications.get(corpus_id)
        if record is None or record.active_revision_id != expected_revision_id:
            raise CorpusIngestionError(
                "发布指针不存在或已切换，下架拒绝（expected 不匹配）"
            )
        del self._publications[corpus_id]


class CorpusIngestionService:
    """导入/校验/索引/发布服务（显式注入；无全局状态；不自动触发）。

    Args:
        store: 元数据与发布指针 store（MySQL 或测试内存实现）。
        index_factory: ``(revision_id) -> VectorKnowledgeIndex``；生产实现
            按 ``persist_dir`` 构造 ``ChromaVectorIndex``（per-revision
            collection ``kb-<revision_id>``），测试可注入内存实现。
        index_remover: 可选 ``(revision_id) -> None``；仅
            ``discard_failed_index`` 使用，且仅当 revision 处于 failed 时
            调用——精确按名清理失败 revision 专属 collection。
    """

    def __init__(
        self,
        *,
        store: CorpusRevisionStore,
        index_factory: Callable[[str], VectorKnowledgeIndex],
        index_remover: Callable[[str], None] | None = None,
    ) -> None:
        self._store = store
        self._index_factory = index_factory
        self._index_remover = index_remover

    # ---- 导入（draft） ----------------------------------------------------

    def create_revision(
        self,
        *,
        corpus_id: str,
        raw_manifest: bytes,
        corpus_title: str,
        corpus_description: str | None = None,
        allowed_scopes: frozenset[str] | None = None,
    ) -> RevisionRecord:
        """预检并创建 draft revision（预检失败零副作用；同 hash 幂等）。

        相同 corpus + 相同清单字节的重复导入返回既有非 failed revision
        （不新建版本）；失败清单重试将创建新 revision（失败 revision
        不可复活）。清单 scope 白名单默认与检索默认一致（public），可显式
        收紧；预检失败抛 ``ManifestValidationError``，不触碰 store。
        """
        preview = preview_manifest(
            raw_manifest, corpus_id=corpus_id, allowed_scopes=allowed_scopes
        )
        existing = self._store.find_revision_by_hash(
            corpus_id, preview.manifest_hash, exclude_failed=True
        )
        if existing is not None:
            return existing
        now = _utc_now_iso()
        self._store.upsert_corpus(corpus_id, corpus_title, corpus_description, now)
        revision_id = uuid.uuid4().hex  # 32 位小写十六进制，满足词法
        record = RevisionRecord(
            revision_id=revision_id,
            corpus_id=corpus_id,
            status=RevisionStatus.DRAFT.value,
            source_manifest_hash=preview.manifest_hash,
            document_count=None,
            chunk_count=None,
            collection_name=corpus_collection_name(revision_id),
            error_summary=None,
            created_at=now,
            updated_at=now,
        )
        self._store.create_revision(record)
        return record

    # ---- 校验（validated） ------------------------------------------------

    def validate_revision(
        self,
        revision_id: str,
        *,
        raw_manifest: bytes,
        allowed_scopes: frozenset[str] | None = None,
    ) -> RevisionRecord:
        """draft → validated：以同一清单字节重放预检并记录计数。

        清单 hash 与 revision 记录不一致即拒绝（防止校验的清单与导入的
        清单不同源）；已 validated 的重放为幂等返回。
        """
        revision = self._require_revision(revision_id)
        self._assert_same_manifest(revision, raw_manifest)
        if revision.status == RevisionStatus.VALIDATED.value:
            return revision
        if revision.status != RevisionStatus.DRAFT.value:
            raise CorpusIngestionError("仅 draft revision 可推进到 validated")
        preview = preview_manifest(
            raw_manifest, corpus_id=revision.corpus_id, allowed_scopes=allowed_scopes
        )
        return self._store.transition_status(
            revision_id,
            RevisionStatus.DRAFT.value,
            RevisionStatus.VALIDATED.value,
            document_count=preview.document_count,
            chunk_count=preview.chunk_count,
            now=_utc_now_iso(),
        )

    # ---- 索引（indexing → ready/failed） -----------------------------------

    async def index_revision(
        self,
        revision_id: str,
        *,
        raw_manifest: bytes,
        embedding_provider: EmbeddingProvider,
        allowed_scopes: frozenset[str] | None = None,
    ) -> RevisionRecord:
        """validated → indexing → ready（失败落 failed，永不误标 ready）。

        chunk 正文与 embedding 只写入本 revision 专属 collection；索引
        中途失败时 revision 落 failed（残留 collection 无指针指向，不构成
        半发布内容），原始异常经 ``CorpusIngestionError`` 链式上抛；已
        ready 且同清单的重入为幂等返回。
        """
        revision = self._require_revision(revision_id)
        self._assert_same_manifest(revision, raw_manifest)
        if revision.status == RevisionStatus.READY.value:
            return revision  # 幂等重入：已 ready 且同清单
        if revision.status != RevisionStatus.VALIDATED.value:
            raise CorpusIngestionError("仅 validated revision 可发起索引")
        preview = preview_manifest(
            raw_manifest, corpus_id=revision.corpus_id, allowed_scopes=allowed_scopes
        )
        self._store.transition_status(
            revision_id,
            RevisionStatus.VALIDATED.value,
            RevisionStatus.INDEXING.value,
            now=_utc_now_iso(),
        )
        try:
            chunks, vectors = await self._build_chunks_and_vectors(
                preview, embedding_provider
            )
            index = self._index_factory(revision_id)
            await index.add(chunks, vectors)
            return self._store.transition_status(
                revision_id,
                RevisionStatus.INDEXING.value,
                RevisionStatus.READY.value,
                chunk_count=len(chunks),
                now=_utc_now_iso(),
            )
        except Exception as exc:
            # ``index.add`` 成功并不等于本次 revision 已可用：最终的
            # ``indexing -> ready`` 状态提交同样是发布前置条件。若它失败，
            # 必须优先将仍处于 indexing 的 revision 明确收敛为 failed，避免
            # 留下一条看似可继续、实际已有索引残留却无法发布的悬挂记录。
            try:
                self._store.transition_status(
                    revision_id,
                    RevisionStatus.INDEXING.value,
                    RevisionStatus.FAILED.value,
                    error_summary="知识索引或最终状态提交失败，revision 已落 failed",
                    now=_utc_now_iso(),
                )
            except Exception as finalization_exc:
                # 数据库完全不可用或并发方已改写状态时，不能谎称 failed 已
                # 记录；collection 仍无 publication 指针，但需显式人工恢复。
                raise CorpusIngestionError(
                    "知识索引最终状态未知，未确认落 failed；需人工恢复"
                ) from finalization_exc
            raise CorpusIngestionError(
                "知识索引或最终状态提交失败，revision 已落 failed"
            ) from exc

    async def _build_chunks_and_vectors(
        self,
        preview: ManifestPreview,
        embedding_provider: EmbeddingProvider,
    ) -> tuple[list[KnowledgeChunk], list[list[float]]]:
        """确定性切块 + 逐文档向量化（chunk 顺序 = 文档顺序 × 窗口顺序）。

        chunk metadata 承载导入期 provenance（scope/title/language/source/
        license 与可选 heritage_id）；corpus/revision 维度由发布装配层
        （``PublishedCorpusKnowledgeRetriever``）注入 evidence，不写入索引。
        """
        chunks: list[KnowledgeChunk] = []
        contents: list[str] = []
        for doc in preview.documents:
            pieces = chunk_content(doc.content)
            metadata = dict(doc.metadata)
            metadata["scope"] = doc.scope
            metadata["title"] = doc.title
            metadata.setdefault("language", doc.language)
            metadata.setdefault("source", doc.source)
            metadata.setdefault("license", doc.license)
            for i, piece in enumerate(pieces):
                chunks.append(
                    KnowledgeChunk(
                        chunk_id=chunk_id_for(doc.doc_id, i),
                        doc_id=doc.doc_id,
                        chunk_index=i,
                        content=piece,
                        metadata=metadata,
                    )
                )
                contents.append(piece)
        vectors = await embedding_provider.embed_documents(contents)
        if len(vectors) != len(chunks):
            raise CorpusIngestionError("嵌入结果数量与 chunk 数量不一致")
        return chunks, [list(v) for v in vectors]

    # ---- 发布 / 回滚（指针切换） --------------------------------------------

    def publish_revision(self, corpus_id: str, revision_id: str) -> PublicationRecord:
        """切换发布指针（仅 ready revision 可发布；不改写任何 revision 行）。

        回滚 = 对仍处于 ready 的旧 revision 再次调用本方法（指针切回），
        旧 revision 不删除、不降级。
        """
        revision = self._require_revision(revision_id)
        if revision.corpus_id != corpus_id:
            raise CorpusIngestionError("revision 不属于指定 corpus，拒绝发布")
        if revision.status != RevisionStatus.READY.value:
            raise CorpusIngestionError(
                "仅 ready revision 可被发布（失败/未完成 revision 一律拒绝）"
            )
        return self._store.publish(corpus_id, revision_id, _utc_now_iso())

    # ---- 下架 / 重建（治理操作） -------------------------------------------

    def unpublish_corpus(self, corpus_id: str, *, expected_revision_id: str) -> None:
        """下架：删除发布指针（expected CAS；revision 行与索引不动）。

        下架后再次装配返回 ``None``。已绑定目录的在线检索器在查询前后
        核对发布指针，撤销或重新发布后需重新装配。指针不存在或已切换
        即拒绝，store 层条件删除是唯一权威，预检不得替代删除结果。
        """
        self._store.unpublish(corpus_id, expected_revision_id)

    async def reindex_ready_revision(
        self,
        revision_id: str,
        *,
        raw_manifest: bytes,
        embedding_provider: EmbeddingProvider,
        allowed_scopes: frozenset[str] | None = None,
    ) -> RevisionRecord:
        """重建：对 ready revision 以同清单字节重放索引。

        步骤顺序（并发安全）：预检（hash/collection 名/remover 注入）
        → **先 CAS ready→indexing**（"仅 ready 可发布"门槛随即拒绝并发
        发布，消除先查指针后 CAS 的 TOCTOU 窗口）→ 发布互斥复核（指针
        指向本 revision 则回退 ready 后拒绝）→ 显式按名删旧 collection
        → 复用既有切块/嵌入路径重建 → ``count()`` 对账 → CAS 提交 ready。

        ``allowed_scopes`` 必须与该 revision 导入/校验/索引时使用的白名单
        一致（revision 元数据不持久化 scope 白名单；非默认白名单的重建由
        调用方显式传参，缺省按默认 ``{"public"}`` 预检——与导入路径同一
        语义，不静默放宽）。

        任一步失败落 ``failed``（终态，如实反映该 revision 索引已不可用；
        恢复路径 = 同清单重新导入新 revision）；finalization 推进本身
        失败抛"最终状态未知"镜像文案——悬挂 indexing 不可自动复活，
        需人工恢复。
        """
        revision = self._require_revision(revision_id)
        self._assert_same_manifest(revision, raw_manifest)
        if revision.status != RevisionStatus.READY.value:
            raise CorpusIngestionError("仅 ready revision 可发起重建")
        if revision.collection_name != corpus_collection_name(revision_id):
            raise CorpusIngestionError("revision collection 名与规则不符，拒绝重建")
        if self._index_remover is None:
            raise CorpusIngestionError("未注入 index_remover，无法执行重建")

        self._store.transition_status(
            revision_id,
            RevisionStatus.READY.value,
            RevisionStatus.INDEXING.value,
            now=_utc_now_iso(),
        )
        # CAS 成功后复核发布互斥：回退转移（indexing→ready）仅此路径使用。
        publication = self._store.get_publication(revision.corpus_id)
        if publication is not None and publication.active_revision_id == revision_id:
            self._store.transition_status(
                revision_id,
                RevisionStatus.INDEXING.value,
                RevisionStatus.READY.value,
                now=_utc_now_iso(),
            )
            raise CorpusIngestionError(
                "重建对象为当前发布 revision，拒绝重建（须先下架或切换发布指针）"
            )
        try:
            self._index_remover(revision_id)
            preview = preview_manifest(
                raw_manifest, corpus_id=revision.corpus_id,
                allowed_scopes=allowed_scopes,
            )
            chunks, vectors = await self._build_chunks_and_vectors(
                preview, embedding_provider
            )
            index = self._index_factory(revision_id)
            await index.add(chunks, vectors)
            actual = await index.count()
            if actual != len(chunks):
                raise CorpusIngestionError("重建索引计数与 chunk 数量不一致")
            return self._store.transition_status(
                revision_id,
                RevisionStatus.INDEXING.value,
                RevisionStatus.READY.value,
                chunk_count=len(chunks),
                now=_utc_now_iso(),
            )
        except Exception as exc:
            try:
                self._store.transition_status(
                    revision_id,
                    RevisionStatus.INDEXING.value,
                    RevisionStatus.FAILED.value,
                    error_summary="知识索引重建失败，revision 已落 failed",
                    now=_utc_now_iso(),
                )
            except Exception as finalization_exc:
                raise CorpusIngestionError(
                    "知识索引重建最终状态未知，未确认落 failed；需人工恢复"
                ) from finalization_exc
            raise CorpusIngestionError(
                "知识索引重建失败，revision 已落 failed"
            ) from exc

    # ---- 装配（retrieval 一致性） --------------------------------------------

    def assemble_published_retrieval(
        self,
        corpus_id: str,
        *,
        embedding_provider: EmbeddingProvider,
        allowed_scopes: frozenset[str] | None = None,
        catalog_path: str | None = None,
    ) -> PublishedCorpusKnowledgeRetriever | None:
        """装配指向 active ready revision 的检索器（生产：经 capability 校验）。

        - corpus 无发布指针 → 返回 ``None``（知识能力缺席，安全语义）；
        - 指针指向的 revision 非 ready（元数据不一致）→ fail-closed 拒绝；
        - 生产装配要求 provider 显式声明 ``production_semantic_embedding``
          （无开关；测试路径直接构造检索器，不经本方法）。
        """
        require_production_embedding_provider(embedding_provider)
        publication = self._store.get_publication(corpus_id)
        if publication is None:
            return None  # 能力缺席
        revision = self._store.get_revision(publication.active_revision_id)
        if (
            revision is None
            or revision.corpus_id != corpus_id
            or revision.status != RevisionStatus.READY.value
        ):
            raise CorpusIngestionError("发布指针指向的 revision 非 ready，拒绝装配")
        catalog = None
        check_catalog = None
        if catalog_path:
            from .catalog_snapshot import corpus_preview, entities, read_catalog

            source = read_catalog(catalog_path)
            digest = source["digest"]
            if corpus_preview(source, corpus_id).manifest_hash != revision.source_manifest_hash:
                raise CorpusIngestionError("目录与已发布知识库版本不符，须重新同步")
            catalog = entities(source)

            def check_catalog():
                if read_catalog(catalog_path)["digest"] != digest:
                    raise CorpusIngestionError("目录已更新，旧版检索暂停")
                current = self._store.get_publication(corpus_id)
                if current != publication:
                    raise CorpusIngestionError("语料已撤回或切换，须重新装配")
                return digest

        index = self._index_factory(revision.revision_id)
        return PublishedCorpusKnowledgeRetriever(
            catalog=catalog,
            check_catalog=check_catalog,
            embedding_provider=embedding_provider,
            index=index,
            allowed_scopes=allowed_scopes,
            corpus_id=corpus_id,
            revision_id=revision.revision_id,
        )

    # ---- 失败清理（显式、精确按名） --------------------------------------------

    def discard_failed_index(self, revision_id: str) -> None:
        """显式清理 failed revision 的专属索引 collection（须注入 remover）。

        前置双校验：revision 状态必须为 failed；collection 名必须等于
        ``kb-<revision_id>``——杜绝按错名清理他者资源。
        """
        if self._index_remover is None:
            raise CorpusIngestionError("未注入 index_remover，无法清理失败索引")
        revision = self._require_revision(revision_id)
        if revision.status != RevisionStatus.FAILED.value:
            raise CorpusIngestionError("仅 failed revision 的索引可被清理")
        if revision.collection_name != corpus_collection_name(revision_id):
            raise CorpusIngestionError("revision collection 名与规则不符，拒绝清理")
        self._index_remover(revision_id)

    # ---- 内部 ---------------------------------------------------------------

    def _require_revision(self, revision_id: str) -> RevisionRecord:
        revision = self._store.get_revision(revision_id)
        if revision is None:
            raise CorpusIngestionError("revision 不存在")
        return revision

    def _assert_same_manifest(
        self, revision: RevisionRecord, raw: bytes
    ) -> None:
        digest = hashlib.sha256(raw).hexdigest()
        if digest != revision.source_manifest_hash:
            raise CorpusIngestionError(
                "清单与 revision 记录不一致（hash 不匹配），拒绝推进"
            )


class PublishedCorpusKnowledgeRetriever:
    """发布指针绑定的语料检索器（复用 ``CorpusKnowledgeRetriever`` 全部语义）。

    在既有检索器之上补充 revision 绑定：每条 evidence provenance 注入
    ``corpus_id``/``revision_id``（导入期 metadata 只承载 scope/title 等
    来源事实，corpus/revision 维度是装配期事实）；生产可用性声明透传
    既有检索器与注入 provider（capability 双重声明校验依据）。
    """

    #: 生产级知识检索结构声明（capability 校验依据；语义性另见
    #: ``production_semantic_embedding``）。
    production_knowledge_retrieval = True

    def __init__(
        self,
        *,
        embedding_provider: EmbeddingProvider,
        index: VectorKnowledgeIndex,
        allowed_scopes: frozenset[str] | None,
        corpus_id: str,
        revision_id: str,
        catalog=None,
        check_catalog: Callable[[], str] | None = None,
    ) -> None:
        self._check_catalog = check_catalog
        self._delegate = CorpusKnowledgeRetriever(
            catalog=catalog,
            embedding_provider=embedding_provider,
            index=index,
            allowed_scopes=allowed_scopes,
        )
        self._embedding = embedding_provider
        self.corpus_id = corpus_id
        self.revision_id = revision_id

    @property
    def production_semantic_embedding(self) -> bool:
        """透传注入 provider 的生产语义嵌入声明（capability 校验依据）。"""
        from Agent.knowledge.capability import (
            PRODUCTION_EMBEDDING_MARKER,
            has_production_marker,
        )

        return has_production_marker(self._embedding, PRODUCTION_EMBEDDING_MARKER)

    async def retrieve(self, request: RetrievalRequest) -> RetrievalResult:
        if self._check_catalog:
            await asyncio.to_thread(self._check_catalog)
        result = await self._delegate.retrieve(request)
        if self._check_catalog:
            # 发布指针与清单一致，仍需防止备份恢复时挂载了另一版索引。
            digest = await asyncio.to_thread(self._check_catalog)
            if any(ev.provenance.get("catalog_digest") != digest for ev in result.evidence):
                raise CorpusIngestionError("索引证据与发布目录不符，拒绝返回")
        evidence = []
        for ev in result.evidence:
            provenance = dict(unfreeze_json(ev.provenance))
            provenance["corpus_id"] = self.corpus_id
            provenance["revision_id"] = self.revision_id
            evidence.append(
                KnowledgeEvidence(
                    source_type=ev.source_type,
                    heritage_id=ev.heritage_id,
                    content=ev.content,
                    provenance=provenance,
                    score=ev.score,
                    status=ev.status,
                    explanation=ev.explanation,
                )
            )
        return RetrievalResult(
            evidence=evidence,
            status=result.status,
            degraded_backends=result.degraded_backends,
            requested_mode=result.requested_mode,
            no_match=result.no_match,
            match_status=result.match_status,
            matched_subjects=result.matched_subjects,
            missing_subjects=result.missing_subjects,
            ambiguous_subjects=result.ambiguous_subjects,
            feedback=result.feedback,
        )
