# -*- coding: utf-8 -*-
"""知识检索与语料管理边界。

包含语料模型、确定性嵌入、向量索引（内存/Chroma）、语料检索器、env 配置
与语料导入/版本管理。依赖方向：``knowledge → core.contracts`` 单向；与旧
系统 Chroma 的原路径 ``Agent/data/legacy/chromadb`` 保持隔离。

生产可用性：``capability`` 定义显式生产标记；``HashingEmbeddingProvider``
与 ``InMemoryKnowledgeRetrieval`` 是测试替身，不得进入生产装配；
``LocalBgeEmbeddingProvider`` 是当前唯一声明语义嵌入生产能力的实现，仅在
本地模型加载与冒烟编码成功后存在。

语料版本管理：``ingest`` 是纯函数层（清单 schema、预检、确定性切块，零
副作用）；``ingestion`` 是状态机服务（draft → validated → indexing →
ready/failed + 发布指针切换，store/索引工厂/删除器显式注入）；元数据持久化
在 MySQL ``kb_*`` 表，不存正文副本；chunk 正文与 embedding 只存于独立
索引。本包不自动扫描/导入/发布任何语料。
"""

from .capability import (
    PRODUCTION_EMBEDDING_MARKER,
    PRODUCTION_RETRIEVAL_MARKER,
    has_production_marker,
    require_production_embedding_provider,
    require_production_knowledge_retrieval,
)
from .config import (
    SUPPORTED_EMBEDDING_BACKEND,
    KnowledgeBaseConfig,
    build_knowledge_retrieval_from_env,
    build_local_bge_provider,
    load_knowledge_base_config,
)
from .indexes.bge_embedding import LocalBgeEmbeddingProvider
from .indexes.chroma_index import (
    LEGACY_CHROMA_DIR,
    ChromaVectorIndex,
    assert_chroma_isolated,
)
from .indexes.embeddings import EmbeddingProvider, HashingEmbeddingProvider
from .indexes.vector_index import ChunkHit, InMemoryVectorIndex, VectorKnowledgeIndex
from .ingestion.ingest import (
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
from .ingestion.ingestion import (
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
from .models import KnowledgeChunk, KnowledgeDocument
from .protocols import (
    EvidenceStatus,
    KnowledgeEvidence,
    KnowledgeRetrieval,
    RetrievalMode,
    RetrievalRequest,
    RetrievalResult,
)
from .retrieval.corpus_retrieval import DEFAULT_ALLOWED_SCOPES, CorpusKnowledgeRetriever
from .retrieval.memory_impl import InMemoryKnowledgeRetrieval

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
    "assert_chroma_isolated",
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
