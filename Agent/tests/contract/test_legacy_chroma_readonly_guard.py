# -*- coding: utf-8 -*-
"""旧系统 Chroma 持久库只读结构防护（B07-C5.3）。

固化事实（只读防护，绝不写旧库）：

- ``Agent/data/legacy/chromadb`` 是**旧系统**向量持久库（2026-09-30 由
  ``Agent/data/chromadb`` 原样归档，字节数不变）——canonical 新版测试
  与生产代码均不得读取、写入、创建或删除其中任何文件（正式规格 §7.3
  物理隔离边界；``ChromaVectorIndex`` 构造期已拒绝该路径）；
  **目录缺失即 fail（不 skip）**：存档资产本身是防线的一部分，
  skip 会让"有人删除了存档"这一事实静默通过。
- **已知写入事实（B07-C5.3 只读排查结论）**：运行
  ``Agent/tests/evaluation/test_memory_evaluation.py::TestL3Stability``
  的两个用例会经 ``MemoryCoordinator()`` → ``get_vector_store()`` 以
  ``chromadb.PersistentClient`` 打开旧库——每次打开向 ``acquire_write``
  表追加一行（打开行为的追加写入，非向量数据修改）。因此本防护
  **不固化**内容 SHA-256 与 mtime（会被 evaluation 运行改写，固化会把
  历史污染误算到当次 canonical 门），只固化：
  1. 文件名集合（删除/新增旧库文件即 fail）；
  2. 无 SQLite 残留连接文件（-wal/-shm/-journal）；
  3. 主库与全库总字节数（打开行为不改变 size；size 变化即提示有人
    写入了数据页，防护生效）。
- 隔离规则：canonical 默认回归门为显式目录命令（``pytest Agent/tests/unit
  Agent/tests/component Agent/tests/api Agent/tests/contract``，不含
  evaluation）；``pytest Agent/tests``（全门）**会**触发上述 evaluation
  写入——全门运行不属于零触碰口径，运行前后指纹对比见批次文档记录。
"""

from __future__ import annotations

from pathlib import Path

import pytest

_LEGACY_CHROMA_DIR = (
    Path(__file__).resolve().parents[2] / "data" / "legacy" / "chromadb"
)

#: 已知 22 文件相对路径（2026-09-06 只读取证；新增/删除即 fail）。
_KNOWN_FILES = frozenset(
    {
        "chroma.sqlite3",
        "83e74d97-3198-4d12-ba57-5d946ab8f705/data_level0.bin",
        "83e74d97-3198-4d12-ba57-5d946ab8f705/header.bin",
        "83e74d97-3198-4d12-ba57-5d946ab8f705/length.bin",
        "83e74d97-3198-4d12-ba57-5d946ab8f705/link_lists.bin",
        "8b377411-7de6-4fca-9e72-f34d7795fad1/data_level0.bin",
        "8b377411-7de6-4fca-9e72-f34d7795fad1/header.bin",
        "8b377411-7de6-4fca-9e72-f34d7795fad1/length.bin",
        "8b377411-7de6-4fca-9e72-f34d7795fad1/link_lists.bin",
        "97356c40-cdda-426e-a4f8-1cd0c04edbef/data_level0.bin",
        "97356c40-cdda-426e-a4f8-1cd0c04edbef/header.bin",
        "97356c40-cdda-426e-a4f8-1cd0c04edbef/length.bin",
        "97356c40-cdda-426e-a4f8-1cd0c04edbef/link_lists.bin",
        "c448142a-ba6e-4531-8a5b-a60a8949f55e/data_level0.bin",
        "c448142a-ba6e-4531-8a5b-a60a8949f55e/header.bin",
        "c448142a-ba6e-4531-8a5b-a60a8949f55e/index_metadata.pickle",
        "c448142a-ba6e-4531-8a5b-a60a8949f55e/length.bin",
        "c448142a-ba6e-4531-8a5b-a60a8949f55e/link_lists.bin",
        "e2f075cd-5471-4541-9007-08b1540d32e9/data_level0.bin",
        "e2f075cd-5471-4541-9007-08b1540d32e9/header.bin",
        "e2f075cd-5471-4541-9007-08b1540d32e9/length.bin",
        "e2f075cd-5471-4541-9007-08b1540d32e9/link_lists.bin",
    }
)

#: 主库与全库字节数（2026-09-06 只读取证；打开行为不改变 size）。
_MAIN_DB_SIZE = 12_697_600
_TOTAL_SIZE = 15_632_462


def _existing_files() -> set[str]:
    return {
        p.relative_to(_LEGACY_CHROMA_DIR).as_posix()
        for p in _LEGACY_CHROMA_DIR.rglob("*")
        if p.is_file()
    }


@pytest.fixture(autouse=True)
def _require_archived_legacy_chroma():
    """存档目录缺失即 fail（不 skip）——存档本身是隔离防线的组成部分。"""
    if not _LEGACY_CHROMA_DIR.is_dir():
        pytest.fail(f"存档的旧系统 Chroma 目录缺失: {_LEGACY_CHROMA_DIR}")


class TestLegacyChromaReadonlyGuard:
    def test_legacy_chroma_file_structure_unchanged(self):
        """旧库文件集合未变：无删除、无新增、无 SQLite 连接残留文件。"""
        files = _existing_files()
        added = files - _KNOWN_FILES
        removed = _KNOWN_FILES - files
        assert not added, f"旧 Chroma 出现未知新文件: {sorted(added)}"
        assert not removed, f"旧 Chroma 文件被删除: {sorted(removed)}"
        leftovers = [
            f for f in files
            if f.endswith(("-wal", "-shm", "-journal"))
        ]
        assert not leftovers, f"SQLite 连接残留文件存在: {leftovers}"

    def test_legacy_chroma_sizes_unchanged(self):
        """旧库主库与总字节数未变（size 变化即意味着有数据页被写入）。"""
        main_db = _LEGACY_CHROMA_DIR / "chroma.sqlite3"
        actual_main = main_db.stat().st_size
        assert actual_main == _MAIN_DB_SIZE, (
            f"旧 Chroma 主库大小变化: {_MAIN_DB_SIZE} -> {actual_main}"
            "（有人写入了数据页——按零触碰边界排查）"
        )
        actual_total = sum(
            p.stat().st_size
            for p in _LEGACY_CHROMA_DIR.rglob("*")
            if p.is_file()
        )
        assert actual_total == _TOTAL_SIZE, (
            f"旧 Chroma 总大小变化: {_TOTAL_SIZE} -> {actual_total}"
        )
