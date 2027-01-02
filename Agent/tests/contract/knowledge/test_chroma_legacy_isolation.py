# -*- coding: utf-8 -*-
"""旧系统 Chroma 隔离基准的独立行为测试。

设计约束（与生产常量互不引用，防"共同引用错误常量而假通过"）：

- 期望锚由本测试**独立计算**（与 ``test_legacy_chroma_readonly_guard``
  同型：``parents[3]`` 锚定 ``Agent/``），与生产 ``LEGACY_CHROMA_DIR``
  逐字比对——生产锚点深度漂移（如目录迁移后未同步 parents 层级）即红；
- 隔离决策行为用**临时目录树**验证（monkeypatch 生产常量），绝不打开、
  读取或写入真实历史知识库（``Agent/data/legacy/chromadb`` 及其子目录
  在本测试中零触碰）；
- 不 import ``chromadb``（构造期拦截已有 test_knowledge_corpus 覆盖，
  且该库在本测试不需要）。
"""

from __future__ import annotations

from pathlib import Path

import pytest

from Agent.knowledge.indexes import chroma_index

#: 期望锚：独立计算（tests/contract/ → parents[3] = Agent/）。
_EXPECTED_LEGACY_DIR = (
    Path(__file__).resolve().parents[3] / "data" / "legacy" / "chromadb"
)


def test_legacy_chroma_dir_matches_independent_anchor():
    """生产隔离基准必须等于独立计算的 Agent/data/legacy/chromadb。"""
    assert chroma_index.LEGACY_CHROMA_DIR == _EXPECTED_LEGACY_DIR, (
        "LEGACY_CHROMA_DIR 锚点漂移：生产常量指向 "
        f"{chroma_index.LEGACY_CHROMA_DIR}，独立锚为 {_EXPECTED_LEGACY_DIR}"
        "——旧系统 Chroma 隔离基准失效，assert_chroma_isolated 将放行真实旧库路径"
    )


def test_chroma_isolated_rejects_legacy_tree(tmp_path, monkeypatch):
    """隔离决策：等于基准、位于基准内 → 拒绝；无关路径 → 放行。"""
    fake_legacy = tmp_path / "legacy" / "chromadb"
    (fake_legacy / "collection").mkdir(parents=True)
    # 生产常量恒为 resolve 形态（构造自已 resolve 的锚），替身须同形态，
    # 否则 Windows 短名/大小写差异会让"等于基准"比较失效。
    monkeypatch.setattr(chroma_index, "LEGACY_CHROMA_DIR", fake_legacy.resolve())

    with pytest.raises(ValueError):
        chroma_index.assert_chroma_isolated(fake_legacy.resolve())
    with pytest.raises(ValueError):
        chroma_index.assert_chroma_isolated((fake_legacy / "collection").resolve())
    with pytest.raises(ValueError):
        chroma_index.assert_chroma_isolated((fake_legacy / "collection" / "x").resolve())

    outside = tmp_path / "kb-v2" / "published"
    outside.mkdir(parents=True)
    chroma_index.assert_chroma_isolated(outside.resolve())


def test_chroma_isolated_rejects_lookalike_sibling(tmp_path, monkeypatch):
    """同型陷阱回归：错误基准（如 Agent/knowledge/data/...）放不出真实旧库。

    生产回归形态：迁移后 parents 少一层时基准变为 Agent/knowledge/data/
    legacy/chromadb，真实旧库 Agent/data/legacy/chromadb 及其子路径不再
    被拦截。此处以临时树复现该形态，锁死"基准必须含目标路径"这一行为。
    """
    wrong_base = tmp_path / "knowledge" / "data" / "legacy" / "chromadb"
    wrong_base.mkdir(parents=True)
    real_shape = tmp_path / "data" / "legacy" / "chromadb" / "coll"
    real_shape.mkdir(parents=True)
    monkeypatch.setattr(chroma_index, "LEGACY_CHROMA_DIR", wrong_base)
    # 错误基准下，"真实旧库形态"的路径不被拦截（复现回归）
    chroma_index.assert_chroma_isolated(real_shape.resolve())
    # 正确基准下，同一路径被拦截
    monkeypatch.setattr(
        chroma_index, "LEGACY_CHROMA_DIR",
        tmp_path / "data" / "legacy" / "chromadb",
    )
    with pytest.raises(ValueError):
        chroma_index.assert_chroma_isolated(real_shape.resolve())
