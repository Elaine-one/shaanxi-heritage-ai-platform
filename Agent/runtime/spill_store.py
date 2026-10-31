# -*- coding: utf-8 -*-
"""工具输出落盘外置（T2-2，借鉴 deer-flow ``tool_output_budget_middleware`` +
dsh ``packages/spill``，按方案 §5.2 T2-2 重写）。

单条工具结果超过阈值（``AGENT_TOOL_SPILL_THRESHOLD_CHARS``，默认 12000
字符）时：完整内容落盘（locator = SHA-256 完整 hex，杜绝碰撞），模型只见
预览 + locator + 读回指引——原文 > 头(2000)+尾(1000) 窗口时切头尾窗（中段
落盘），中窗（threshold < 原文 ≤ 3000）给全文 + 指引；落盘失败降级为硬截
断（``AGENT_TOOL_SPILL_FALLBACK_CHARS``，默认 30000）。

**与 research_records 的顺序规则**（方案裁定）：已注册 capture 的只读工具，
其大结果**不重复落盘**——spill 预览引用 capture 侧已有的 ``record_id``
（research_records 的读取凭据是 record_id，无 locator 字段）；未注册
capture 的工具才走 spill 落盘。

**安全**：locator 服务端生成（内容 hash）；落盘路径由 owner 目录 + locator
拼接，locator 形态校验（64 位 hex）杜绝路径穿越；目录布局
``<root>/<thread_id>/<run_id>/<locator>.txt``，同名即同内容幂等跳过。

**清理**：Thread 删除按 ``<thread_id>`` 目录整体删除 + 计数证明；退休按
``<run_id>`` 前缀删除（``thread_deletion``/``retirement`` owner 清单扩展）。
"""

from __future__ import annotations

import hashlib
import shutil
from dataclasses import dataclass
from pathlib import Path
from typing import Any

__all__ = [
    "SpillStore",
    "SpillResult",
    "PREVIEW_HEAD_CHARS",
    "PREVIEW_TAIL_CHARS",
    "DEFAULT_SPILL_ROOT",
    "build_spill_store",
    "is_valid_locator",
]

#: 预览窗口（deer-flow 同型：头 + 尾，保结构两端）
PREVIEW_HEAD_CHARS = 2000
PREVIEW_TAIL_CHARS = 1000

#: 默认落盘根（方案 §5.2 T2-2 的目录布局；相对服务启动目录 Agent/）。
DEFAULT_SPILL_ROOT = "data/runtime/spill"

_LOCATOR_LENGTH = 64  # SHA-256 hex


def _locator_for(content: str) -> str:
    return hashlib.sha256(content.encode("utf-8")).hexdigest()


def _is_valid_locator(locator: str) -> bool:
    return (len(locator) == _LOCATOR_LENGTH
            and all(ch in "0123456789abcdef" for ch in locator))


def is_valid_locator(locator: str) -> bool:
    """locator 形态校验（``read_spill`` 读回侧的 fail-closed 前置）。"""
    return isinstance(locator, str) and _is_valid_locator(locator)


@dataclass(frozen=True)
class SpillResult:
    """spill 处置结果（供工具结果包装层替换模型可见正文）。"""

    #: 处置类型：inline（未溢出）/ spilled（已落盘）/ truncated（降级截断）
    kind: str
    #: 模型可见正文（inline 原文 / spilled 预览+locator / truncated 截断文）
    content: str
    #: 落盘 locator（spilled 时非空）
    locator: str | None = None
    #: 原始字符数
    original_chars: int = 0


class SpillStore:
    """工具输出落盘 owner（目录布局见模块 docstring）。"""

    def __init__(self, root: Path | str, *, threshold_chars: int = 12000,
                 fallback_chars: int = 30000) -> None:
        if threshold_chars < 1 or fallback_chars < threshold_chars:
            raise ValueError("spill 阈值非法（须 1 ≤ threshold ≤ fallback）")
        self._root = Path(root)
        self._threshold = threshold_chars
        self._fallback = fallback_chars

    @property
    def root(self) -> Path:
        return self._root

    # ── 落盘 ─────────────────────────────────────────────────────────────

    def spill(self, *, thread_id: str, run_id: str, content: str) -> SpillResult:
        """按阈值处置一条工具结果正文（纯文本；结构化结果先经投影序列化）。"""
        original = len(content)
        if original <= self._threshold:
            return SpillResult(kind="inline", content=content, original_chars=original)
        locator = _locator_for(content)
        try:
            self._write_atomic(thread_id, run_id, locator, content)
        except OSError:
            # 落盘失败降级硬截断（不抛——工具结果主链路不能因 spill 死）
            truncated = content[: self._fallback]
            return SpillResult(kind="truncated", content=truncated,
                               original_chars=original)
        # locator 必须嵌入预览正文——模型只有从这里拿到 hex 才能调
        # read_spill 读回。窗口语义（组二审核 P2-5/P2-c）：原文 > head+tail
        # 才切头尾窗（中段落盘、头尾不重叠）；中窗（threshold < 原文 ≤
        # head+tail）给全文 + 读回指引——切尾窗会尾部重复、"中间 0 字符"
        # 误导、预览反而长于原文。
        pointer = f'read_spill(locator="{locator}")'
        if original > PREVIEW_HEAD_CHARS + PREVIEW_TAIL_CHARS:
            head = content[:PREVIEW_HEAD_CHARS]
            omitted = original - PREVIEW_HEAD_CHARS - PREVIEW_TAIL_CHARS
            middle = (f"\n\n[... 中间 {omitted} 字符已落盘，"
                      f"用 {pointer} 读取完整内容 ...]\n\n")
            tail = content[-PREVIEW_TAIL_CHARS:]
            preview = f"{head}{middle}{tail}"
        else:
            preview = f"{content}\n\n[... 完整内容已落盘，用 {pointer} 读取 ...]\n"
        return SpillResult(kind="spilled", content=preview, locator=locator,
                           original_chars=original)

    def _write_atomic(self, thread_id: str, run_id: str, locator: str,
                      content: str) -> None:
        """原子落盘（组二审核 P2-6：临时文件 + os.replace——进程中途被杀
        不会留下半截文件被 exists 幂等跳过当作完整内容）。"""
        import os

        target = self._run_dir(thread_id, run_id) / f"{locator}.txt"
        if target.exists():  # 同名即同内容（hash 定位）——幂等跳过
            return
        target.parent.mkdir(parents=True, exist_ok=True)
        tmp = target.with_name(f".{locator}.tmp")
        try:
            tmp.write_text(content, encoding="utf-8")
            os.replace(tmp, target)
        except OSError:
            tmp.unlink(missing_ok=True)
            raise

    # ── 读回 ─────────────────────────────────────────────────────────────

    def read(self, *, thread_id: str, run_id: str, locator: str) -> str | None:
        """按 locator 读回完整内容；形态非法/不存在/内容与 locator 不符
        （截断残留防御）返回 None（fail-closed）。"""
        if not _is_valid_locator(locator):
            return None
        target = self._run_dir(thread_id, run_id) / f"{locator}.txt"
        try:
            content = target.read_text(encoding="utf-8")
        except OSError:
            return None
        # hash 自洽校验（组二审核 P2-6）：不完整/被篡改的内容不返回。
        if _locator_for(content) != locator:
            return None
        return content

    # ── 清理（owner 清单扩展点） ─────────────────────────────────────────

    def delete_thread(self, thread_id: str) -> dict[str, Any]:
        """Thread 删除：按目录整体删除 + 计数证明。

        fail-closed（组二审核 P1-2）：删除后复核目录不存在——部分失败
        （句柄占用等）必须抛错让删除协调器阻塞完成，不得"报成功文件仍在"。
        """
        return self._delete_dir(self._thread_dir(thread_id))

    def delete_run(self, thread_id: str, run_id: str) -> dict[str, Any]:
        """退休：按 run_id 前缀删除（thread 目录内的 run 子目录）。"""
        return self._delete_dir(self._run_dir(thread_id, run_id))

    def _delete_dir(self, target: Path) -> dict[str, Any]:
        if not target.exists():
            return {"deleted": False, "files": 0}
        files = sum(1 for _ in target.rglob("*.txt"))
        shutil.rmtree(target)
        if target.exists():
            raise OSError(f"spill 目录删除未完成: {target}")
        return {"deleted": True, "files": files}

    # ── 目录 ─────────────────────────────────────────────────────────────

    def _thread_dir(self, thread_id: str) -> Path:
        return self._root / _safe_segment(thread_id)

    def _run_dir(self, thread_id: str, run_id: str) -> Path:
        return self._thread_dir(thread_id) / _safe_segment(run_id)


def _safe_segment(segment: str) -> str:
    """目录段安全化：只允许字母数字与连字符/下划线（防路径穿越）。"""
    cleaned = "".join(ch for ch in segment if ch.isalnum() or ch in "-_")
    return cleaned or "_"


def build_spill_store(root: str | Path, limits: Any) -> "SpillStore | None":
    """组合根装配口（组二审核 P1-7）：threshold=0 = 关闭 → 返回 None。

    :class:`SpillStore` 构造校验拒绝 0 阈值（fail-closed 语义保留给直接
    构造者）；"0=关闭回内联"的开关在本工厂收口，内核侧 ``apply_tool_spill``
    对 None/0 双重短路。
    """
    threshold = int(getattr(limits, "tool_spill_threshold_chars", 0) or 0)
    if threshold <= 0:
        return None
    return SpillStore(root, threshold_chars=threshold,
                      fallback_chars=int(
                          getattr(limits, "tool_spill_fallback_chars", 30000)))
