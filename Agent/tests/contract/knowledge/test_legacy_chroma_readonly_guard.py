# -*- coding: utf-8 -*-
"""旧版 Chroma 仍在原路径时，只检查文件清单与大小。

不创建数据库客户端，避免打开旧库时触发写入。源码仓库不分发旧数据，
本机已迁出旧库时跳过实物检查。路径隔离测试独立于旧库是否存在。
"""

from __future__ import annotations

from pathlib import Path

import pytest

_LEGACY_CHROMA_DIR = (
    Path(__file__).resolve().parents[3] / "data" / "legacy" / "chromadb"
)

#: 已知 22 文件相对路径（只读取证；新增/删除即 fail）。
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

#: 主库与全库字节数（只读取证；打开行为不改变 size）。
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
    """本地存档存在时执行只读校验；公开仓库不含该数据资产，缺失时跳过。"""
    if not _LEGACY_CHROMA_DIR.is_dir():
        pytest.skip(f"本地旧系统 Chroma 存档不存在（本地数据资产不入公共仓库）: {_LEGACY_CHROMA_DIR}")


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
