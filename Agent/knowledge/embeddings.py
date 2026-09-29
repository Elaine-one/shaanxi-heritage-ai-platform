# -*- coding: utf-8 -*-
"""嵌入协议与确定性测试替身（B07-C5）。

``EmbeddingProvider`` 是知识检索向量化的显式构造依赖（正式规格 §7.3 嵌入
边界）。``HashingEmbeddingProvider`` 是确定性 hashing 测试替身：基于字符
bigram 特征哈希 + L2 归一化，无外部依赖、可离线复现；它**不具备语义检索
能力**，仅用于支撑索引/检索管线与测试，不得标记或冒充语义检索。真实语义
嵌入提供方属后续用户决策。
"""

from __future__ import annotations

import hashlib
from typing import Protocol, Sequence, runtime_checkable

__all__ = ["EmbeddingProvider", "HashingEmbeddingProvider"]


@runtime_checkable
class EmbeddingProvider(Protocol):
    """嵌入协议：语料批量嵌入与查询嵌入。"""

    async def embed_documents(self, texts: Sequence[str]) -> list[list[float]]:
        """批量嵌入；返回与输入等长、维度一致的向量列表。"""
        ...  # pragma: no cover

    async def embed_query(self, text: str) -> list[float]:
        """嵌入单条查询文本。"""
        ...  # pragma: no cover


class HashingEmbeddingProvider:
    """确定性 hashing 嵌入（测试替身，非语义检索）。

    对规范化文本取字符 bigram，经 blake2b 哈希散列到固定维度桶并 L2 归一化。
    同一文本恒得同一向量（可离线复现）；文本间相似度仅反映字符 bigram 重叠，
    不代表语义相似。空文本返回全零向量（下游余弦得分为 0，不构成命中）。

    生产可用性声明（B07-C5.1）：显式标记为非生产——不得经生产 env 工厂或
    canonical 生产组合根进入装配（``Agent.knowledge.capability`` 校验）；
    仅限显式测试装配路径使用。
    """

    #: 显式声明：非生产级语义嵌入（测试替身自证标记，capability 校验依据）。
    production_semantic_embedding = False

    def __init__(self, dim: int = 256) -> None:
        if dim < 1:
            raise ValueError("embedding 维度必须为正整数")
        self._dim = dim

    @property
    def dim(self) -> int:
        return self._dim

    async def embed_documents(self, texts: Sequence[str]) -> list[list[float]]:
        return [self._embed_one(text) for text in texts]

    async def embed_query(self, text: str) -> list[float]:
        return self._embed_one(text)

    def _embed_one(self, text: str) -> list[float]:
        buckets = [0.0] * self._dim
        normalized = "".join(text.split()).lower()
        for first, second in zip(normalized, normalized[1:]):
            digest = hashlib.blake2b(
                (first + second).encode("utf-8"), digest_size=8
            ).digest()
            index = int.from_bytes(digest, "big") % self._dim
            buckets[index] += 1.0
        norm = sum(value * value for value in buckets) ** 0.5
        if norm == 0.0:
            return buckets
        return [value / norm for value in buckets]
