# -*- coding: utf-8 -*-
"""Heritage Agent v1.0 Knowledge 边界（B04 协议 + B07-C5 canonical 实现）。

新版独立知识检索能力（正式规格 §7.3）：语料模型、确定性嵌入、向量索引
（内存/Chroma）、语料检索器、env 配置与语料导入/版本管理（B07-C5.4）。
依赖方向：``knowledge → core.contracts`` 单向；不 import 旧业务模块；
与旧系统 Chroma（已存档于 ``Agent/data/legacy/chromadb``）物理隔离。

生产可用性边界（B07-C5.1/C5.2）：``capability`` 模块定义显式程序化生产
标记；``HashingEmbeddingProvider`` 与 ``InMemoryKnowledgeRetrieval`` 是
测试替身（标记为 False），不得进入生产装配；
``LocalBgeEmbeddingProvider``（B07-C5.2，用户选型本地 ``bge-small-zh``）
是当前唯一声明 ``production_semantic_embedding = True`` 的真实语义嵌入
实现——仅当真实本地模型加载与冒烟编码验证成功后实例才存在。

语料版本管理（B07-C5.4）：``ingest`` 是纯函数层（清单严格 schema、预检、
确定性切块，零副作用）；``ingestion`` 是状态机服务（draft → validated →
indexing → ready/failed + 发布指针切换，store/索引工厂/删除器显式注入）；
元数据持久化在 MySQL v5 ``kb_*`` 表（``Agent.infrastructure.persistence
.kb_store``，不存正文副本），chunk 正文与 embedding 唯一存于独立索引。
本包不自动扫描/导入/发布任何语料；导入发布服务须经组合根显式注入。
"""

from .bge_embedding import LocalBgeEmbeddingProvider
from .capability import (
    PRODUCTION_EMBEDDING_MARKER,
    PRODUCTION_RETRIEVAL_MARKER,
    has_production_marker,
    require_production_embedding_provider,
    require_production_knowledge_retrieval,
)
from .chroma_index import LEGACY_CHROMA_DIR, ChromaVectorIndex
from .config import (
    SUPPORTED_EMBEDDING_BACKEND,
    KnowledgeBaseConfig,
    build_knowledge_retrieval_from_env,
    build_local_bge_provider,
    load_knowledge_base_config,
)
from .corpus_retrieval import DEFAULT_ALLOWED_SCOPES, CorpusKnowledgeRetriever
from .embeddings import EmbeddingProvider, HashingEmbeddingProvider
from .ingest import (
    CHUNK_OVERLAP_CHARS,
    CHUNK_SIZE_CHARS,
    MAX_CONTENT_CHARS,
    MAX_DOCUMENTS,
    MAX_MANIFEST_BYTES,
    ManifestDocument,
    ManifestPreview,
    ManifestValidationError,
    chunk_content,
    chunk_id_for,
    corpus_collection_name,
    preview_manifest,
)
from .ingestion import (
    CorpusIngestionError,
    CorpusIngestionService,
    CorpusRecord,
    CorpusRevisionStore,
    InMemoryCorpusRevisionStore,
    PublicationRecord,
    PublishedCorpusKnowledgeRetriever,
    RevisionRecord,
    RevisionStatus,
)
from .memory_impl import InMemoryKnowledgeRetrieval
from .models import KnowledgeChunk, KnowledgeDocument
from .protocols import (
    EvidenceStatus,
    KnowledgeEvidence,
    KnowledgeRetrieval,
    RetrievalMode,
    RetrievalRequest,
    RetrievalResult,
)
from .vector_index import ChunkHit, InMemoryVectorIndex, VectorKnowledgeIndex

__all__ = [
    "RetrievalMode",
    "EvidenceStatus",
    "KnowledgeEvidence",
    "RetrievalRequest",
    "RetrievalResult",
    "KnowledgeRetrieval",
    "InMemoryKnowledgeRetrieval",
    "KnowledgeDocument",
    "KnowledgeChunk",
    "EmbeddingProvider",
    "HashingEmbeddingProvider",
    "LocalBgeEmbeddingProvider",
    "SUPPORTED_EMBEDDING_BACKEND",
    "build_local_bge_provider",
    "ChunkHit",
    "VectorKnowledgeIndex",
    "InMemoryVectorIndex",
    "LEGACY_CHROMA_DIR",
    "ChromaVectorIndex",
    "DEFAULT_ALLOWED_SCOPES",
    "CorpusKnowledgeRetriever",
    "KnowledgeBaseConfig",
    "load_knowledge_base_config",
    "build_knowledge_retrieval_from_env",
    "PRODUCTION_EMBEDDING_MARKER",
    "PRODUCTION_RETRIEVAL_MARKER",
    "has_production_marker",
    "require_production_embedding_provider",
    "require_production_knowledge_retrieval",
    "MAX_MANIFEST_BYTES",
    "MAX_DOCUMENTS",
    "MAX_CONTENT_CHARS",
    "CHUNK_SIZE_CHARS",
    "CHUNK_OVERLAP_CHARS",
    "ManifestDocument",
    "ManifestPreview",
    "ManifestValidationError",
    "chunk_content",
    "chunk_id_for",
    "corpus_collection_name",
    "preview_manifest",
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
