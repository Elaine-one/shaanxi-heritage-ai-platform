# -*- coding: utf-8 -*-
"""model_history 条目与解码契约（含 2026-10-17 静默收尾护栏的 system_note）。"""
import pytest

from Agent.runtime.loop.model_history import (
    assistant_entry,
    compact_history_entries,
    decode_history_messages,
    history_chars,
    system_note_entry,
)


def test_system_note_decodes_to_labeled_user_message():
    """system_note 投影为带【系统提示】标签的 user 消息（模型当指令读）。"""
    messages = decode_history_messages([
        assistant_entry("先问一件事："),
        system_note_entry("请继续完成它。"),
    ])
    assert messages == [
        {"role": "assistant", "content": "先问一件事："},
        {"role": "user", "content": "【系统提示】请继续完成它。"},
    ]


def test_system_note_requires_content():
    with pytest.raises(ValueError):
        decode_history_messages([system_note_entry("  ")])


def _exchange(content, call_id):
    """构造可解码的工具轮信封（content 为模型伴随文本，可为空）。"""
    return {
        "kind": "tool_exchange", "content": content,
        "calls": [{"tool_call_id": call_id, "name": "ta", "arguments": {}}],
        "results": [{"tool_call_id": call_id, "name": "ta", "ok": True,
                     "content": "ok", "error_message": None,
                     "error_code": None, "retryable": False,
                     "duration_seconds": 0.1}],
    }


def test_compact_keeps_recent_exchanges_and_preserves_narrative():
    """B3：老工具轮压缩——空叙述省略、有叙述转 assistant、最近轮完整。"""
    entries = [
        {"kind": "interaction", "content": "", "prompt": "问1", "answer": "答1"},
        _exchange("", "old-empty"),
        _exchange("看着不错，值得顺路", "old-note"),
        _exchange("", "recent-1"),
        _exchange("", "recent-2"),
    ]
    compacted = compact_history_entries(entries, keep_recent_tool_exchanges=2)
    kinds = [e["kind"] for e in compacted]
    assert kinds == ["interaction", "assistant", "tool_exchange", "tool_exchange"]
    assert compacted[1] == {"kind": "assistant", "content": "看着不错，值得顺路"}
    # 压缩结果仍可整体解码（信封完整性保持）
    assert decode_history_messages(compacted)


def test_compact_empty_history_is_noop_and_chars_counts():
    assert compact_history_entries([]) == []
    assert history_chars([_exchange("", "a")]) > 0
