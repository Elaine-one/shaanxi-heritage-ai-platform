# -*- coding: utf-8 -*-
"""spill 落盘外置契约（T2-2）。

锁定：
1. 阈值内 inline 原样；超阈值 spilled（头 2000+尾 1000 预览+locator）；
2. locator = SHA-256 完整 hex（64 位），同名幂等；
3. 落盘失败降级 30k 硬截断（不抛）；
4. 读回：形态非法（非 64 hex/路径穿越）/不存在 → None；
5. 清理：Thread 目录整体删除 + 计数证明；run 前缀删除；
6. 阈值非法 fail-closed。
"""

from __future__ import annotations

import pytest

from Agent.runtime.spill_store import (
    PREVIEW_HEAD_CHARS,
    PREVIEW_TAIL_CHARS,
    SpillStore,
)


@pytest.fixture()
def store(tmp_path):
    return SpillStore(tmp_path / "spill")


class TestSpill:
    def test_inline_below_threshold(self, store, tmp_path):
        result = store.spill(thread_id="t1", run_id="r1", content="短结果")
        assert result.kind == "inline"
        assert result.content == "短结果"
        assert result.locator is None

    def test_spilled_preview_has_head_tail_and_locator(self, store):
        body = "A" * 3000 + "B" * 9000 + "C" * 3000  # 15000 字符
        result = store.spill(thread_id="t1", run_id="r1", content=body)
        assert result.kind == "spilled"
        assert len(result.locator) == 64
        assert result.original_chars == 15000
        # 预览含头尾
        assert result.content.startswith("A" * 100)
        assert result.content.endswith("C" * 100)
        # locator 必须嵌入预览正文（模型只有从这里拿到 hex 才能读回）
        assert f'read_spill(locator="{result.locator}")' in result.content
        # 完整内容落盘
        back = store.read(thread_id="t1", run_id="r1", locator=result.locator)
        assert back == body

    def test_same_content_is_idempotent(self, store):
        body = "X" * 20000
        r1 = store.spill(thread_id="t1", run_id="r1", content=body)
        r2 = store.spill(thread_id="t1", run_id="r1", content=body)
        assert r1.locator == r2.locator
        # 只有一个文件
        files = list((store.root / "t1" / "r1").glob("*.txt"))
        assert len(files) == 1

    def test_read_rejects_path_traversal(self, store):
        assert store.read(thread_id="t1", run_id="r1",
                          locator="../../etc/passwd" + "0" * 48) is None
        assert store.read(thread_id="t1", run_id="r1", locator="short") is None
        assert store.read(thread_id="t1", run_id="r1",
                          locator="Z" * 64) is None  # 非 hex

    def test_read_missing_returns_none(self, store):
        assert store.read(thread_id="t1", run_id="r1", locator="a" * 64) is None


class TestDegradation:
    def test_write_failure_falls_back_to_truncation(self, tmp_path, monkeypatch):
        store = SpillStore(tmp_path / "spill")
        # 把 thread 目录做成一个文件路径，使 mkdir 失败
        blocker = tmp_path / "spill" / "t1"
        blocker.parent.mkdir(parents=True)
        blocker.write_text("not a dir")
        body = "Y" * 40000  # 超过 fallback（30000）才能真正截断
        result = store.spill(thread_id="t1", run_id="r1", content=body)
        assert result.kind == "truncated"
        assert len(result.content) == store._fallback
        assert result.locator is None


class TestCleanup:
    def test_delete_thread_removes_whole_directory_with_proof(self, store):
        for run in ("r1", "r2"):
            store.spill(thread_id="t-del", run_id=run, content="Z" * 20000)
        proof = store.delete_thread("t-del")
        assert proof == {"deleted": True, "files": 2}
        assert not (store.root / "t-del").exists()

    def test_delete_thread_missing_is_noop(self, store):
        assert store.delete_thread("t-absent") == {"deleted": False, "files": 0}

    def test_delete_run_removes_only_run_prefix(self, store):
        store.spill(thread_id="t-mix", run_id="r-keep", content="Z" * 20000)
        store.spill(thread_id="t-mix", run_id="r-gone", content="W" * 20000)
        proof = store.delete_run("t-mix", "r-gone")
        assert proof == {"deleted": True, "files": 1}
        assert store.read(thread_id="t-mix", run_id="r-keep",
                          locator=store.spill(thread_id="t-mix", run_id="r-keep",
                                              content="Z" * 20000).locator) is not None


class TestConfigValidation:
    def test_invalid_thresholds_fail_closed(self, tmp_path):
        with pytest.raises(ValueError):
            SpillStore(tmp_path, threshold_chars=0)
        with pytest.raises(ValueError):
            SpillStore(tmp_path, threshold_chars=20000, fallback_chars=10000)

    def test_custom_thresholds(self, tmp_path):
        store = SpillStore(tmp_path, threshold_chars=100, fallback_chars=500)
        result = store.spill(thread_id="t", run_id="r", content="x" * 150)
        assert result.kind == "spilled"
        # 预览 = 头部窗口 + 嵌入 locator 的读回指引（远短于原文量级）
        assert result.locator in result.content
        assert len(result.content) < 150 + 2 * 64 + 40


class TestFailClosedCleanup:
    """组二审核 P1-2/P2-6：真实 owner 的失败必须显式抛出、读回内容
    与 locator 自洽。"""

    def test_partial_delete_failure_raises_not_reports_success(self, store, monkeypatch):
        store.spill(thread_id="t-x", run_id="r1", content="Z" * 20000)
        import shutil as _shutil

        def broken_rmtree(path, *args, **kwargs):
            return  # 模拟句柄占用等部分失败：不删除

        monkeypatch.setattr(_shutil, "rmtree", broken_rmtree)
        with pytest.raises(OSError):
            store.delete_thread("t-x")
        # 目录仍在（未删除），协调器据此阻塞完成

    def test_read_rejects_content_not_matching_locator(self, store, tmp_path):
        store.spill(thread_id="t-h", run_id="r1", content="A" * 20000)
        target = store.root / "t-h" / "r1"
        files = list(target.glob("*.txt"))
        # 模拟半截写入残留：内容与文件名（locator）不符
        files[0].write_text("truncated", encoding="utf-8")
        assert store.read(thread_id="t-h", run_id="r1",
                          locator=files[0].stem) is None

    def test_atomic_write_leaves_no_temp_files(self, store):
        store.spill(thread_id="t-a", run_id="r1", content="B" * 20000)
        leftovers = [p.name for p in (store.root / "t-a" / "r1").iterdir()
                     if p.name.startswith(".")]
        assert leftovers == []


class TestMidWindowPreview:
    """组二审核 P2-5/P2-c：中窗（threshold < 原文 ≤ head+tail）给全文 +
    读回指引，不切尾窗（无重复、无"中间 0 字符"、预览短于原文+指引）。"""

    def test_mid_window_full_text_no_tail_duplication(self, tmp_path):
        store = SpillStore(tmp_path / "spill", threshold_chars=2000,
                           fallback_chars=30000)
        body = "M" * 2500
        result = store.spill(thread_id="t", run_id="r", content=body)
        assert result.kind == "spilled"
        assert result.content.count("M" * 100) >= 1
        assert "中间 0 字符" not in result.content
        # 全文恰出现一次（无尾部重复）
        assert result.content.count(body) == 1
        assert f'read_spill(locator="{result.locator}")' in result.content

    def test_long_window_head_tail_no_overlap(self, tmp_path):
        store = SpillStore(tmp_path / "spill", threshold_chars=2000,
                           fallback_chars=30000)
        body = "A" * 3000 + "B" * 9000 + "C" * 3000  # 15000 字符
        result = store.spill(thread_id="t", run_id="r", content=body)
        assert result.content.startswith("A" * 100)
        assert result.content.endswith("C" * 100)
        assert "中间 12000 字符已落盘" in result.content  # 15000-2000-1000
