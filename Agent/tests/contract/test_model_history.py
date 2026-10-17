# -*- coding: utf-8 -*-
"""model_history 条目与解码契约（含 2026-10-17 静默收尾护栏的 system_note）。"""
import pytest

from Agent.runtime.loop.model_history import (
    assistant_entry,
    decode_history_messages,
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
