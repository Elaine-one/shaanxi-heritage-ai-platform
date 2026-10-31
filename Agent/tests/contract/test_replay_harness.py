# -*- coding: utf-8 -*-
"""回放模型层契约（T5-1，方案 §8.1）。

锁定：
1. ``ReplayModel`` **包装最内层**：``measure_input`` 委托内层（估算口径
   不变），其余属性透传——外层 ``PlanningStateModel``/``ConversationContextModel``
   的投影不被绕过（组合位置由组合根决定，本测试锁定委托语义）；
2. 按序返回录制响应；录制耗尽 → ``VALIDATION_ERROR``（夹具缺失，非降级）；
3. 录制往返保真：``RecordingModel`` 写出的 JSONL 可被 ``ReplayModel``
   逐字段还原（含 tool_calls/ask 元数据/questions/continuation/degraded）；
4. ``record_path=None`` 时录制层纯委托（零开销、零文件）。
"""

from __future__ import annotations

import asyncio
import json

import pytest

from Agent.core.contracts import ErrorCode
from Agent.runtime.errors import HarnessRuntimeError
from Agent.runtime.model import ModelResponse, ToolCallRequest
from Agent.runtime.replay import (
    JsonlRecording,
    RecordingModel,
    ReplayModel,
    sanitize_value,
)


class _InnerModel:
    """内层 provider 替身：按脚本返回响应并记录 measure 调用次数。"""

    def __init__(self, script):
        self.script = list(script)
        self.measured = 0
        self.stepped = 0

    async def step(self, request):
        self.stepped += 1
        return self.script.pop(0)

    def measure_input(self, request):
        self.measured += 1
        return {"input_tokens": 42, "window_tokens": 1000, "output_tokens": 10}


class _Request:
    def __init__(self, run_id="r1", thread_id="t1", user_input="规划"):
        self.run_id = run_id
        self.thread_id = thread_id
        self.user_input = user_input


class TestRecordingRoundTrip:
    def test_recorded_responses_replay_faithfully(self, tmp_path):
        path = tmp_path / "model.jsonl"
        original = ModelResponse(
            content="先问一下", request_interaction=True,
            interaction_prompt="从哪出发？",
            interaction_options=["西安", "宝鸡"],
            interaction_questions=({"id": "q1", "prompt": "从哪出发？"},
                                   {"id": "q2", "prompt": "几天？"}),
            token_usage=5)
        with_tools = ModelResponse(
            content="", tool_calls=[ToolCallRequest("c1", "query_heritage",
                                                    {"name": "皮影"})],
            continuation={"reasoning_content": "推理"},
            token_usage=7)
        degraded = ModelResponse(content="xx", degraded_error_code="unavailable")
        inner = _InnerModel([original, with_tools, degraded])
        recorder = RecordingModel(inner, path)
        for _ in range(3):
            asyncio.run(recorder.step(_Request()))

        records = JsonlRecording(path).read_all()
        assert len(records) == 3
        assert records[0]["kind"] == "model"

        replay = ReplayModel(_InnerModel([]), records)
        first = asyncio.run(replay.step(_Request()))
        assert first.request_interaction is True
        assert first.interaction_prompt == "从哪出发？"
        assert len(first.interaction_questions) == 2
        assert first.interaction_questions[1]["prompt"] == "几天？"
        assert first.token_usage == 5

        second = asyncio.run(replay.step(_Request()))
        assert second.tool_calls[0].name == "query_heritage"
        assert second.tool_calls[0].arguments == {"name": "皮影"}
        assert second.continuation["reasoning_content"] == "推理"

        third = asyncio.run(replay.step(_Request()))
        assert third.degraded_error_code == "unavailable"

    def test_sanitized_at_record_time(self, tmp_path):
        path = tmp_path / "model.jsonl"
        inner = _InnerModel([ModelResponse(content="联系 a@b.com 或 13800138000",
                                           token_usage=1)])
        asyncio.run(RecordingModel(inner, path).step(
            _Request(user_input="我的邮箱 a@b.com")))
        raw = path.read_text(encoding="utf-8")
        assert "a@b.com" not in raw and "13800138000" not in raw
        assert "<email>" in raw and "<phone>" in raw
        records = JsonlRecording(path).read_all()
        assert records[0]["user_input"] == "我的邮箱 <email>"


class TestReplayDelegation:
    def test_measure_input_delegates_to_inner(self, tmp_path):
        inner = _InnerModel([ModelResponse(content="ok", token_usage=1)])
        path = tmp_path / "m.jsonl"
        asyncio.run(RecordingModel(inner, path).step(_Request()))
        records = JsonlRecording(path).read_all()
        replay = ReplayModel(inner, records)
        footprint = replay.measure_input(_Request())
        assert footprint == {"input_tokens": 42, "window_tokens": 1000,
                             "output_tokens": 10}
        assert inner.measured == 1  # 委托真实内层，不是自造估算

    def test_exhausted_records_fail_closed(self):
        replay = ReplayModel(_InnerModel([]), [])
        with pytest.raises(HarnessRuntimeError) as exc:
            asyncio.run(replay.step(_Request()))
        assert exc.value.code is ErrorCode.VALIDATION_ERROR
        assert "夹具缺少" in exc.value.error.message

    def test_unknown_attribute_proxies_to_inner(self):
        inner = _InnerModel([])
        inner.some_capability = "x"
        replay = ReplayModel(inner, [])
        assert replay.some_capability == "x"


class TestRecordingDisabled:
    def test_none_path_is_pure_delegation(self):
        inner = _InnerModel([ModelResponse(content="ok", token_usage=1)])
        recorder = RecordingModel(inner, None)
        response = asyncio.run(recorder.step(_Request()))
        assert response.content == "ok"
        assert recorder._recording is None


class TestSanitize:
    def test_nested_structures_preserved(self):
        value = {"a": ["x@y.com", {"p": "13900139000"}], "n": 3, "b": True}
        cleaned = sanitize_value(value)
        assert cleaned == {"a": ["<email>", {"p": "<phone>"}], "n": 3, "b": True}
