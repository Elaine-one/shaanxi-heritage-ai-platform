# -*- coding: utf-8 -*-
"""知识库 env 配置与组合根工厂（B07-C5/C5.1/C5.2，fail-closed）。

知识库配置键（唯一供源为 env，组合根不引入第二配置面）：

- 知识库三键：``AGENT_KB_BACKEND`` / ``AGENT_KB_PERSIST_DIR`` /
  ``AGENT_KB_COLLECTION``；
- 嵌入配置两键（B07-C5.2）：``AGENT_KB_EMBEDDING_BACKEND``（必须恰为
  ``"local_bge"``）/ ``AGENT_KB_EMBEDDING_MODEL_PATH``（本地模型目录，
  显式配置，不猜测默认路径）。

解析规则（fail-closed）：

- 五键全缺 → ``load_knowledge_base_config`` 返回 None（知识检索能力缺席，
  Run 以"未装配"语义留空继续）；
- 任一键出现 → 三键必须齐备且合法；嵌入两键要么全缺（此时必须显式注入
  provider），要么齐备且合法——任何半配置 ``ValueError``；
- ``backend`` 仅支持 ``"chroma"``；``embedding_backend`` 仅支持
  ``"local_bge"``；路径隔离校验由 ``ChromaVectorIndex`` 构造期执行（不得
  等于或位于旧系统 Chroma 目录内）。

``build_knowledge_retrieval_from_env``：env 无配置 → None。provider 来源
二选一（双源歧义拒绝）：显式注入 ``embedding_provider`` 参数（此时嵌入
两键必须全缺），或嵌入两键齐备时由工厂构造 ``LocalBgeEmbeddingProvider``
（本地模型加载失败 → Chroma 构造前 fail-closed，零持久化副作用）。绝不
以 env 缺失回退旧检索、不回退任何测试替身。

生产装配边界（B07-C5.1）：本工厂只接受显式声明生产级语义嵌入能力
（``Agent.knowledge.capability`` 标记）的 provider——测试替身（hashing
嵌入）或未标记实现一律拒绝；校验先于任何持久化副作用（不创建 Chroma
client/collection/目录）。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Mapping

from Agent.knowledge.bge_embedding import LocalBgeEmbeddingProvider
from Agent.knowledge.capability import require_production_embedding_provider
from Agent.knowledge.chroma_index import ChromaVectorIndex
from Agent.knowledge.corpus_retrieval import CorpusKnowledgeRetriever
from Agent.knowledge.embeddings import EmbeddingProvider

__all__ = [
    "KnowledgeBaseConfig",
    "load_knowledge_base_config",
    "build_local_bge_provider",
    "build_knowledge_retrieval_from_env",
]

_KB_ENV_KEYS = (
    "AGENT_KB_BACKEND",
    "AGENT_KB_PERSIST_DIR",
    "AGENT_KB_COLLECTION",
)

_KB_EMBEDDING_ENV_KEYS = (
    "AGENT_KB_EMBEDDING_BACKEND",
    "AGENT_KB_EMBEDDING_MODEL_PATH",
)

#: 嵌入后端唯一支持值（本地 BGE；禁止云端 API 或其他后端）。
SUPPORTED_EMBEDDING_BACKEND = "local_bge"


@dataclass(frozen=True)
class KnowledgeBaseConfig:
    """新版独立知识库显式配置（唯一供源为 env，组合根不引入第二配置面）。

    ``embedding_backend``/``embedding_model_path`` 为 None 表示"嵌入来源
    须由调用方显式注入 provider"；非 None 表示"由工厂按配置构造本地
    BGE provider"。二者要么同时为 None 要么同时非 None（半配置拒绝）。
    """

    backend: str
    persist_dir: str
    collection: str
    embedding_backend: str | None = None
    embedding_model_path: str | None = None


def _is_blank(value: str | None) -> bool:
    return value is None or not value.strip()


def load_knowledge_base_config(env: Mapping[str, str]) -> KnowledgeBaseConfig | None:
    """fail-closed 解析 AGENT_KB_* 配置；五键全缺返回 None。

    三键齐备 + 嵌入两键全缺 → 合法配置（``embedding_backend`` 为 None，
    表示嵌入 provider 须由调用方显式注入）；三键齐备 + 嵌入两键齐备 →
    合法配置（工厂构造本地 BGE）；其余任何组合（三键半缺、嵌入半配置、
    孤立嵌入配置）一律 ``ValueError``。
    """
    kb_present = [key for key in _KB_ENV_KEYS if not _is_blank(env.get(key))]
    emb_present = [key for key in _KB_EMBEDDING_ENV_KEYS if not _is_blank(env.get(key))]
    if not kb_present and not emb_present:
        return None
    kb_missing = [key for key in _KB_ENV_KEYS if _is_blank(env.get(key))]
    if kb_missing:
        raise ValueError(f"知识库配置不完整，缺少: {','.join(kb_missing)}")
    emb_missing = [key for key in _KB_EMBEDDING_ENV_KEYS if _is_blank(env.get(key))]
    if emb_missing and emb_present:
        raise ValueError(
            f"知识库嵌入配置不完整，缺少: {','.join(emb_missing)}"
        )
    backend = env["AGENT_KB_BACKEND"].strip()
    persist_dir = env["AGENT_KB_PERSIST_DIR"].strip()
    collection = env["AGENT_KB_COLLECTION"].strip()
    if backend != "chroma":
        raise ValueError("AGENT_KB_BACKEND 仅支持 chroma")
    embedding_backend: str | None = None
    embedding_model_path: str | None = None
    if emb_present and not emb_missing:
        embedding_backend = env["AGENT_KB_EMBEDDING_BACKEND"].strip()
        if embedding_backend != SUPPORTED_EMBEDDING_BACKEND:
            raise ValueError(
                "AGENT_KB_EMBEDDING_BACKEND 仅支持 local_bge"
                "（本地模型，禁止云端 API 或其他后端）"
            )
        embedding_model_path = env["AGENT_KB_EMBEDDING_MODEL_PATH"].strip()
    return KnowledgeBaseConfig(
        backend=backend,
        persist_dir=persist_dir,
        collection=collection,
        embedding_backend=embedding_backend,
        embedding_model_path=embedding_model_path,
    )


def build_local_bge_provider(config: KnowledgeBaseConfig) -> LocalBgeEmbeddingProvider:
    """按配置构造本地 BGE provider（fail-closed；加载失败不产生索引副作用）。"""
    if config.embedding_backend != SUPPORTED_EMBEDDING_BACKEND:
        raise ValueError(
            "AGENT_KB_EMBEDDING_BACKEND 仅支持 local_bge，拒绝构造嵌入 provider"
        )
    return LocalBgeEmbeddingProvider(config.embedding_model_path)


def build_knowledge_retrieval_from_env(
    env: Mapping[str, str], *, embedding_provider: EmbeddingProvider | None = None
) -> CorpusKnowledgeRetriever | None:
    """组合根工厂：未配置 → None；配置但 provider 缺失/非生产 → fail-closed。

    provider 来源二选一：显式注入（C5 既有路径；生产标记校验照常），或
    嵌入两键齐备时由本工厂构造本地 BGE（B07-C5.2）。校验/构造全部先于
    Chroma 构造——拒绝时不产生任何持久化副作用。
    """
    config = load_knowledge_base_config(env)
    if config is None:
        return None
    owns_provider = embedding_provider is None
    if embedding_provider is not None:
        if config.embedding_backend is not None:
            raise ValueError(
                "嵌入 provider 注入与 AGENT_KB_EMBEDDING_* env 配置二选一，"
                "拒绝双源歧义装配"
            )
        require_production_embedding_provider(embedding_provider)
    else:
        if config.embedding_backend is None:
            raise ValueError("已配置知识库但未提供 embedding provider，拒绝装配")
        embedding_provider = build_local_bge_provider(config)
    try:
        index = ChromaVectorIndex(persist_dir=config.persist_dir, collection=config.collection)
    except Exception:
        if owns_provider:
            embedding_provider.close()
        raise
    return CorpusKnowledgeRetriever(
        embedding_provider=embedding_provider, index=index
    )
