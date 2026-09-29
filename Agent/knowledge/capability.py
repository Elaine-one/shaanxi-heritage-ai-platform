# -*- coding: utf-8 -*-
"""知识检索生产可用性能力标记（B07-C5.1）。

问题背景（C5 初版缺陷）：``HashingEmbeddingProvider`` 与
``InMemoryKnowledgeRetrieval``（子串匹配）都是测试替身，但生产 env 工厂
与组合根未做程序化区分，测试替身可进入 canonical 生产装配。

最终规则（本模块唯一权威定义）：

- **生产能力必须以类属性显式声明**，装配层读取属性判定，不做类名字符串
  猜测、不依赖环境名称或文档注释：
  - 语义嵌入提供方声明 ``production_semantic_embedding = True``（类级或
    实例级 property 均可，值必须恰为 ``True``）；
  - 知识检索实现声明 ``production_knowledge_retrieval = True``。
- **fail-closed 默认**：属性缺失、为 ``False`` 或非 ``True`` 值一律视为
  未声明生产能力——未知/未标记实现一律拒绝进入生产装配。
- 测试替身必须显式声明对应标记为 ``False``（自证测试专用）；测试组合根
  （直接构造 ``HarnessDependencies`` / 直接构造检索器）是明显独立的测试
  装配路径，不受本标记约束，但替身不得经生产 env 工厂或 canonical 生产
  组合根进入装配。
- 真实语义嵌入提供方（B07-C5.2 更新）：用户已选型本地 ``bge-small-zh``，
  ``Agent.knowledge.bge_embedding.LocalBgeEmbeddingProvider`` 是当前唯一
  声明 ``production_semantic_embedding = True`` 的实现（仅当真实本地模型
  加载与冒烟编码验证成功后实例才存在）；测试替身（hashing 嵌入）仍声明
  ``False``，其他未标记实现一律被装配层拒绝。
"""

from __future__ import annotations

from typing import Any

__all__ = [
    "PRODUCTION_EMBEDDING_MARKER",
    "PRODUCTION_RETRIEVAL_MARKER",
    "has_production_marker",
    "require_production_embedding_provider",
    "require_production_knowledge_retrieval",
]

#: 生产级语义嵌入提供方的显式声明标记名（值必须恰为 ``True``）。
PRODUCTION_EMBEDDING_MARKER = "production_semantic_embedding"

#: 生产级知识检索实现的显式声明标记名（值必须恰为 ``True``）。
PRODUCTION_RETRIEVAL_MARKER = "production_knowledge_retrieval"


def has_production_marker(obj: Any, marker: str) -> bool:
    """读取对象的显式生产能力声明；缺失/False/非 True 一律视为未声明。"""
    return getattr(obj, marker, False) is True


def require_production_embedding_provider(provider: Any) -> None:
    """校验 embedding provider 已显式声明生产级语义嵌入能力（fail-closed）。"""
    if not has_production_marker(provider, PRODUCTION_EMBEDDING_MARKER):
        raise ValueError(
            f"embedding provider 未声明生产级语义嵌入能力"
            f"（{PRODUCTION_EMBEDDING_MARKER} = True），拒绝进入生产装配；"
            "测试替身（如 hashing 嵌入）不得用于 canonical 生产装配"
        )


def require_production_knowledge_retrieval(retrieval: Any) -> None:
    """校验知识检索实现可进入 canonical 生产装配（fail-closed，双重声明）。

    - 检索实现自身必须声明 ``production_knowledge_retrieval = True``
      （排除子串匹配等测试/本地验证替身与未标记实现）；
    - 检索实现还必须声明 ``production_semantic_embedding = True``
      （生产检索器的语义性来自其注入的 embedding provider——替身 provider
      构造的检索器同样不得进入生产装配）。
    """
    require_production_embedding_provider(retrieval)
    if not has_production_marker(retrieval, PRODUCTION_RETRIEVAL_MARKER):
        raise ValueError(
            f"知识检索实现未声明生产能力（{PRODUCTION_RETRIEVAL_MARKER} = "
            "True），拒绝进入 canonical 生产组合根；测试/本地验证替身"
            "（如子串匹配检索）与未标记实现均不得进入"
        )
