# -*- coding: utf-8 -*-
"""工具输出落盘外置（T2-2，借鉴 deer-flow ``tool_output_budget_middleware`` +
dsh ``packages/spill``，按方案 §5.2 T2-2 重写）。

单条工具结果超过阈值（``AGENT_TOOL_SPILL_THRESHOLD_CHARS``，默认 12000
字符）时：完整内容落盘（locator = SHA-256 完整 hex，杜绝碰撞），模型只见
"头 2000 + 尾 1000 预览 + locator + 读回指引"；落盘失败降级为硬截断
（``AGENT_TOOL_SPILL_FALLBACK_CHARS``，默认 30000）。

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
            target = self._run_dir(thread_id, run_id) / f"{locator}.txt"
            if not target.exists():  # 同名即同内容（hash 定位）——幂等跳过
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text(content, encoding="utf-8")
        except OSError:
            # 落盘失败降级硬截断（不抛——工具结果主链路不能因 spill 死）
            truncated = content[: self._fallback]
            return SpillResult(kind="truncated", content=truncated,
                               original_chars=original)
        # 预览窗口钳制：内容介于 threshold 与 head+tail 之间时，head 已覆盖
        # 全文，不得重复拼接尾部（会得到双份内容）。locator 必须嵌入预览
        # 正文——模型只有从这里拿到 hex 才能调 read_spill 读回。
        head = content[:PREVIEW_HEAD_CHARS]
        pointer = f'read_spill(locator="{locator}")'
        if original > PREVIEW_HEAD_CHARS:
            omitted = original - PREVIEW_HEAD_CHARS - PREVIEW_TAIL_CHARS
            middle = (f"\n\n[... 中间 {omitted} 字符已落盘，"
                      f"用 {pointer} 读取完整内容 ...]\n\n")
            tail = content[-PREVIEW_TAIL_CHARS:]
            preview = f"{head}{middle}{tail}"
        else:
            preview = f"{head}\n\n[... 完整内容已落盘，用 {pointer} 读取 ...]\n"
        return SpillResult(kind="spilled", content=preview, locator=locator,
                           original_chars=original)

    # ── 读回 ─────────────────────────────────────────────────────────────

    def read(self, *, thread_id: str, run_id: str, locator: str) -> str | None:
        """按 locator 读回完整内容；形态非法/不存在返回 None（fail-closed）。"""
        if not _is_valid_locator(locator):
            return None
        target = self._run_dir(thread_id, run_id) / f"{locator}.txt"
        try:
            return target.read_text(encoding="utf-8")
        except OSError:
            return None

    # ── 清理（owner 清单扩展点） ─────────────────────────────────────────

    def delete_thread(self, thread_id: str) -> dict[str, Any]:
        """Thread 删除：按目录整体删除 + 计数证明（删除前后文件数一致）。"""
        target = self._thread_dir(thread_id)
        if not target.exists():
            return {"deleted": False, "files": 0}
        files = sum(1 for _ in target.rglob("*.txt"))
        shutil.rmtree(target, ignore_errors=True)
        return {"deleted": True, "files": files}

    def delete_run(self, thread_id: str, run_id: str) -> dict[str, Any]:
        """退休：按 run_id 前缀删除（thread 目录内的 run 子目录）。"""
        target = self._run_dir(thread_id, run_id)
        if not target.exists():
            return {"deleted": False, "files": 0}
        files = sum(1 for _ in target.rglob("*.txt"))
        shutil.rmtree(target, ignore_errors=True)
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
