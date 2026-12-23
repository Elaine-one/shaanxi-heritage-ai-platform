# -*- coding: utf-8 -*-
"""KnowledgeRetrieval 的内存测试实现（仅测试/本地开发；不连接真实外部服务）。

支持注入确定性 evidence 与可配置的 backend 故障，用于验证降级语义与
evidence 结构；真实 Chroma/Neo4j backend 由基础设施层提供。
"""

from __future__ import annotations

import asyncio

from Agent.knowledge.protocols import (
    EvidenceStatus,
    KnowledgeEvidence,
    KnowledgeRetrieval,
    RetrievalMode,
    RetrievalRequest,
    RetrievalResult,
)

__all__ = ["InMemoryKnowledgeRetrieval"]


class InMemoryKnowledgeRetrieval(KnowledgeRetrieval):
    """内存检索替身：从注入 evidence 中按 query 子串过滤，可选模拟故障。

    Args:
        corpus: 可用 evidence 列表。
        fail_backends: 应模拟失败的 backend（如 {"vector"}），retrieve 时
            返回 degraded 状态且剔除对应 evidence。

    生产可用性声明：子串匹配属测试/本地验证行为，显式标记为非生产——不得
    经 canonical 生产组合根进入装配（``Agent.knowledge.capability`` 校验）；
    仅限显式测试装配路径使用。
    """

    #: 显式声明：非生产级知识检索（测试替身自证标记，capability 校验依据）。
    production_knowledge_retrieval = False

    def __init__(
        self,
        corpus: list[KnowledgeEvidence] | None = None,
        fail_backends: set[str] | None = None,
    ) -> None:
        self._corpus = list(corpus or [])
        self._fail_backends = set(fail_backends or [])
        self._calls: list[RetrievalRequest] = []

    @property
    def call_count(self) -> int:
        return len(self._calls)

    async def retrieve(self, request: RetrievalRequest) -> RetrievalResult:
        self._calls.append(request)
        await asyncio.sleep(0)  # 保持异步签名

        # 过滤掉故障 backend 对应的 evidence
        available = [
            e for e in self._corpus
            if e.source_type not in self._fail_backends
        ]
        failed = [
            b for b in ("vector", "graph")
            if b in self._fail_backends and any(
                e.source_type == b for e in self._corpus
            )
        ]

        if request.mode is RetrievalMode.VECTOR:
            available = [e for e in available if e.source_type == "vector"]
        elif request.mode is RetrievalMode.GRAPH:
            available = [e for e in available if e.source_type == "graph"]

        # 简单确定性过滤：query 子串或空 query 全量
        query = request.query.strip().lower()
        if query:
            matched = [
                e for e in available
                if query in e.content.lower() or query in (e.heritage_id or "").lower()
            ]
        else:
            matched = list(available)
        matched.sort(key=lambda e: e.score, reverse=True)
        matched = matched[: request.top_k]

        status = EvidenceStatus.DEGRADED if failed else EvidenceStatus.FRESH
        return RetrievalResult(
            evidence=matched,
            status=status,
            degraded_backends=failed,
            requested_mode=request.mode,
            no_match=bool(query and not matched),
        )
