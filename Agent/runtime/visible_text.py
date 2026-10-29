"""User-visible vocabulary and streaming redaction.

The model occasionally narrates its internal process and leaks internal terms
(技能 / 工作稿 / 工具调用 / 接口 / 模型) into the chat. The prompt forbids them,
but prompt-only enforcement has leaked in real runs. This module is the single
user-visible output boundary's vocabulary guard: replacements are deterministic
and apply to both streamed deltas and persisted text.

``VisibleTextRedactor`` keeps a small suffix buffer so a term split across two
stream chunks is still replaced once, and holds a complete shorter term while
it can still grow into a longer term (技能 → 技能说明).
"""
from __future__ import annotations

__all__ = ["VisibleTextRedactor", "redact_visible_text"]

# Longest first: a phrase is replaced before its shorter prefix.
_REPLACEMENTS = {
    "技能说明": "说明",
    "技能": "说明",
    "工作稿": "当前行程",
    "工具调用": "查询",
    "接口": "服务",
    "模型": "助手",
}
_TERMS = tuple(sorted(_REPLACEMENTS, key=len, reverse=True))
# Proper prefixes only: a complete term at the buffer tail is replaced now.
_PREFIXES = frozenset(
    term[:size] for term in _TERMS for size in range(1, len(term))
)


def redact_visible_text(text: str) -> str:
    """Replace internal vocabulary in one complete user-visible string."""
    value = str(text or "")
    for term in _TERMS:
        value = value.replace(term, _REPLACEMENTS[term])
    return value


class VisibleTextRedactor:
    """Stateful redactor for a streamed model response.

    ``feed`` returns the safe prefix that can already be shown; the tail that
    may still complete a term (or a longer term) is held until later input or
    ``flush``. ``text`` is the full safe text emitted so far.
    """

    def __init__(self) -> None:
        self._buffer = ""
        self._parts: list[str] = []

    @property
    def text(self) -> str:
        return "".join(self._parts)

    def feed(self, chunk: str) -> str:
        self._buffer += str(chunk or "")
        hold = 0
        for size in range(len(self._buffer), 0, -1):
            if self._buffer[-size:] in _PREFIXES:
                hold = size
                break
        cut = len(self._buffer) - hold
        process = self._buffer[:cut]
        self._buffer = self._buffer[cut:]
        safe = redact_visible_text(process)
        if safe:
            self._parts.append(safe)
        return safe

    def flush(self) -> str:
        safe = redact_visible_text(self._buffer)
        self._buffer = ""
        if safe:
            self._parts.append(safe)
        return safe
