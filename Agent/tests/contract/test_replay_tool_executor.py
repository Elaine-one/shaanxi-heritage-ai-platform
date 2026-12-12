# -*- coding: utf-8 -*-
"""回放工具执行契约（T5-1，方案 §8.1）。

锁定：
1. **只读工具走 fixture 回放**：命中返回录制结果、**不触发真实读工具**；
   未命中 → ``VALIDATION_ERROR``（夹具缺失，非 KNOWLEDGE_DEGRADED）；
2. **写工具三重排除**（``mutation_scope`` 非空 ∨ ``idempotent=False`` ∨
   显式写工具清单）优先于白名单——写工具**真实执行**，回放不替代业务写入；
3. 匹配键 = tool_call_id + 名称 + 脱敏参数（同 call_id 不同参数不误命中；
   同一录制不被重复消费）；
4. 白名单不得用 ``mutation_scope is None`` 推断（无 mutation_scope 的写工具
   仍在写清单里被排除）；
5. 场景标注与白名单交叉校验：不一致即失败即停。
"""

from __future__ import annotations

import asyncio

import pytest

from Agent.core.contracts import ErrorCode, ToolDescriptor
from Agent.runtime.errors import HarnessRuntimeError
from Agent.runtime.model import ToolCallRequest
from Agent.runtime.replay import (
    EXPLICIT_WRITE_TOOLS,
    READ_ONLY_TOOL_ALLOWLIST,
    ReplayToolExecutor,
    assert_scenario_labels_match,
    is_read_only_tool,
)
from Agent.runtime.tools import ToolExecutor, ToolResult


def _descriptor(name, *, mutation_scope=None, idempotent=True):
    return ToolDescriptor(
        name=name, description=f"工具 {name}",
        input_schema={"type": "object", "properties": {}},
        timeout_seconds=5, idempotent=idempotent,
        mutation_scope=mutation_scope)


class _InnerExecutor(ToolExecutor):
    """真实执行器替身：记录真实调用次数。"""

    def __init__(self, descriptors):
        super().__init__([], default_timeout_seconds=5)
        self._descriptor_map = {item.name: item for item in descriptors}
        self.real_calls = []

    def get_descriptor(self, name):
        return self._descriptor_map.get(name)

    def preflight(self, call, *, actor_user_id=None):
        return None

    async def execute_one(self, call, **kwargs):
        self.real_calls.append(call.name)
        return ToolResult(tool_call_id=call.tool_call_id, name=call.name,
                          ok=True, content={"real": True})


def _record(call_id, name, arguments, content=None, ok=True):
    return {"kind": "tool", "tool_call_id": call_id, "name": name,
            "arguments": arguments,
            "result": {"tool_call_id": call_id, "name": name, "ok": ok,
                       "content": content if content is not None else {"replayed": True},
                       "error_message": None, "error_code": None,
                       "retryable": False, "details": None}}


class TestReadOnlyReplay:
    def test_read_tool_returns_recorded_result_without_real_call(self):
        inner = _InnerExecutor([_descriptor("query_heritage_graph")])
        replay = ReplayToolExecutor(inner, [
            _record("c1", "query_heritage_graph", {"name": "皮影"})])
        result = asyncio.run(replay.execute_one(
            ToolCallRequest("c1", "query_heritage_graph", {"name": "皮影"}),
            run_id="r"))
        assert result.ok is True and result.content == {"replayed": True}
        assert inner.real_calls == []  # 回放不触发真实读工具

    def test_missing_record_fails_closed(self):
        inner = _InnerExecutor([_descriptor("query_heritage_graph")])
        replay = ReplayToolExecutor(inner, [])
        with pytest.raises(HarnessRuntimeError) as exc:
            asyncio.run(replay.execute_one(
                ToolCallRequest("c1", "query_heritage_graph", {"name": "皮影"}),
                run_id="r"))
        assert exc.value.code is ErrorCode.VALIDATION_ERROR
        assert "夹具缺少" in exc.value.error.message
        assert inner.real_calls == []

    def test_different_arguments_not_matched(self):
        inner = _InnerExecutor([_descriptor("query_heritage_graph")])
        replay = ReplayToolExecutor(inner, [
            _record("c1", "query_heritage_graph", {"name": "皮影"})])
        with pytest.raises(HarnessRuntimeError):
            asyncio.run(replay.execute_one(
                ToolCallRequest("c1", "query_heritage_graph", {"name": "秦腔"}),
                run_id="r"))

    def test_record_not_reused(self):
        inner = _InnerExecutor([_descriptor("query_heritage_graph")])
        replay = ReplayToolExecutor(inner, [
            _record("c1", "query_heritage_graph", {"name": "皮影"})])
        asyncio.run(replay.execute_one(
            ToolCallRequest("c1", "query_heritage_graph", {"name": "皮影"}), run_id="r"))
        with pytest.raises(HarnessRuntimeError):
            asyncio.run(replay.execute_one(
                ToolCallRequest("c1", "query_heritage_graph", {"name": "皮影"}),
                run_id="r"))


class TestWriteTripleExclusion:
    def test_explicit_write_tool_runs_for_real(self):
        inner = _InnerExecutor([_descriptor("update_draft")])
        replay = ReplayToolExecutor(inner, [
            _record("c1", "update_draft", {"x": 1})])
        result = asyncio.run(replay.execute_one(
            ToolCallRequest("c1", "update_draft", {"x": 1}), run_id="r"))
        assert result.content == {"real": True}
        assert inner.real_calls == ["update_draft"]

    def test_mutation_scope_write_runs_for_real(self):
        inner = _InnerExecutor([
            _descriptor("some_writer", mutation_scope="draft")])
        replay = ReplayToolExecutor(inner, [
            _record("c1", "some_writer", {})])
        asyncio.run(replay.execute_one(
            ToolCallRequest("c1", "some_writer", {}), run_id="r"))
        assert inner.real_calls == ["some_writer"]

    def test_non_idempotent_runs_for_real(self):
        inner = _InnerExecutor([
            _descriptor("non_idempotent_writer", idempotent=False)])
        replay = ReplayToolExecutor(inner, [_record("c1", "non_idempotent_writer", {})])
        asyncio.run(replay.execute_one(
            ToolCallRequest("c1", "non_idempotent_writer", {}), run_id="r"))
        assert inner.real_calls == ["non_idempotent_writer"]

    def test_explicit_write_wins_over_allowlist(self):
        """白名单里的名字若同时属于写清单，仍按写工具真实执行。"""
        overlap = "edit_working_draft"
        assert overlap in EXPLICIT_WRITE_TOOLS
        inner = _InnerExecutor([_descriptor(overlap)])
        replay = ReplayToolExecutor(inner, [_record("c1", overlap, {})])
        asyncio.run(replay.execute_one(
            ToolCallRequest("c1", overlap, {}), run_id="r"))
        assert inner.real_calls == [overlap]


class TestAllowlistSemantics:
    def test_allowlist_does_not_use_mutation_scope_inference(self):
        """无 mutation_scope 的写工具也必须判为写（方案审核修正点）。"""
        assert "update_draft" in EXPLICIT_WRITE_TOOLS
        assert is_read_only_tool("update_draft",
                                 _descriptor("update_draft")) is False
        assert is_read_only_tool("start_planning",
                                 _descriptor("start_planning")) is False
        assert (is_read_only_tool("refresh_working_itinerary",
                                  _descriptor("refresh_working_itinerary"))
                is False)

    def test_read_only_names(self):
        for name in ("query_heritage_graph", "lookup_travel_route",
                     "read_thread_research", "search_tools", "load_skill"):
            assert is_read_only_tool(name, _descriptor(name)) is True, name

    def test_unknown_tool_is_not_read_only(self):
        assert is_read_only_tool("mystery_tool", _descriptor("mystery_tool")) is False


class TestScenarioLabelCrossCheck:
    def test_consistent_labels_pass(self):
        assert_scenario_labels_match([
            {"id": "s1", "tools": [{"name": "query_heritage_graph", "class": "read"},
                                   {"name": "update_draft", "class": "write"}]},
        ])

    def test_read_label_outside_allowlist_fails_fast(self):
        with pytest.raises(ValueError) as exc:
            assert_scenario_labels_match([
                {"id": "s2", "tools": [{"name": "update_draft", "class": "read"}]},
            ])
        assert "不一致" in str(exc.value)

    def test_write_label_on_allowlisted_tool_fails_fast(self):
        with pytest.raises(ValueError):
            assert_scenario_labels_match([
                {"id": "s3", "tools": [{"name": "query_heritage_graph", "class": "write"}]},
            ])

    def test_missing_label_fails_fast(self):
        with pytest.raises(ValueError):
            assert_scenario_labels_match([
                {"id": "s4", "tools": [{"name": "query_heritage_graph"}]},
            ])
