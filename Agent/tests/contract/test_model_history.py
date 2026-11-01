# -*- coding: utf-8 -*-
"""model_history 条目与解码契约（含 2026-10-17 静默收尾护栏的 system_note）。"""
import pytest

from Agent.runtime.loop.model_history import (
    assistant_entry,
    decode_history_messages,
    system_note_entry,
)


def test_system_note_keeps_system_authority_without_starting_a_new_user_turn():
    """真实用户边界不能被每步控制注伪造（DeepSeek 续传会被切断）。"""
    messages = decode_history_messages([
        assistant_entry("先问一件事："),
        system_note_entry("请继续完成它。"),
    ])
    assert messages == [
        {"role": "assistant", "content": "先问一件事："},
        {"role": "system", "content": "【系统提示】请继续完成它。"},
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


def test_failed_tool_error_details_are_rendered_for_the_model():
    """D1：错误的结构化修复路径必须进入模型可见的工具结果，而不只留在日志。"""
    entry = {
        "kind": "tool_exchange", "content": "",
        "calls": [{"tool_call_id": "c1", "name": "edit_working_draft", "arguments": {}}],
        "results": [{
            "tool_call_id": "c1", "name": "edit_working_draft", "ok": False,
            "content": None, "error_message": "非遗活动来源不合法",
            "error_code": "VALIDATION_ERROR", "retryable": False,
            "duration_seconds": 0.1,
            "details": {"missing_field": "observation_ids",
                        "available_query_record_ids": ["record-1"],
                        "next_step": "把 record-1 填入 observation_ids"},
        }],
    }
    messages = decode_history_messages([entry])
    content = messages[1]["content"]
    assert content.startswith("非遗活动来源不合法")
    assert "observation_ids" in content and "record-1" in content
    assert "把 record-1 填入" in content
