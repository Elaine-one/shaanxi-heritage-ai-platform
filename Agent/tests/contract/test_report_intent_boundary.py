# -*- coding: utf-8 -*-
"""E1：报告任务授权边界（规划轮不得自行开始报告）。

报告只允许由报告卡（``execution_context.report_action``）或用户明确生成请求
（当前 Run 的 ``_user_input``）触发。这是工具授权，不是提示词纪律；"帮我安排
一下/继续"必须被拒绝，且拒绝不得产生报告操作。
"""
from types import SimpleNamespace

import pytest

from Agent.core.contracts import ErrorCode
from Agent.runtime import HarnessRuntimeError
from Agent.tools.report_preparation import (
    build_report_task_tool, build_simplified_report_tool, explicit_report_request,
)


@pytest.mark.parametrize("text,expected", [
    ("帮我安排一下", False),
    ("帮我规划五天行程", False),
    ("继续", False),
    ("怎么生成攻略", False),
    ("不要生成攻略", False),
    ("需要攻略吗", False),
    ("帮我生成攻略", True),
    ("帮我生成一份 5 天非遗自驾攻略，能直接照着走。", True),
    ("给我出一份行程单", True),
    ("更新一下攻略", True),
    ("能帮我生成攻略吗", True),
    ("我想要一份可以直接照着走的攻略", True),
])
def test_explicit_report_request_is_conservative(text, expected):
    assert explicit_report_request(text) is expected


def _service():
    class _Service:
        def __init__(self):
            self.activated = []
            self.saved = 0

        def activate(self, **kwargs):
            self.activated.append(kwargs)
            return {"operation_id": "op-1"}

        def save_simplified(self, **kwargs):
            self.saved += 1
            return {"saved": True, "operation_id": kwargs.get("operation_id")}

    service = _Service()
    resolver = lambda: SimpleNamespace(  # noqa: E731 — 测试替身
        deps=SimpleNamespace(report_service=service))
    return service, resolver


def _context(user_input=None, *, report_action=None):
    context = {"_run_execution_token": "tok"}
    if user_input is not None:
        context["_user_input"] = user_input
    if report_action is not None:
        context["report_action"] = report_action
    return context


async def _begin(resolver, context):
    tool = build_report_task_tool(resolver)
    return await tool.func(
        "rev-1", 1, "draft", [], actor_user_id="u1", thread_id="t1",
        run_id="r1", execution_context=context, is_cancelled=lambda: False)


@pytest.mark.asyncio
async def test_planning_request_cannot_start_report():
    service, resolver = _service()
    with pytest.raises(HarnessRuntimeError) as error:
        await _begin(resolver, _context("帮我安排一下"))
    assert error.value.error.code is ErrorCode.VALIDATION_ERROR
    assert error.value.error.details["kind"] == "report_intent_required"
    assert service.activated == []


@pytest.mark.asyncio
async def test_continue_after_failed_report_cannot_start_report():
    service, resolver = _service()
    with pytest.raises(HarnessRuntimeError) as error:
        await _begin(resolver, _context("继续"))
    assert error.value.error.details["kind"] == "report_intent_required"
    assert service.activated == []


@pytest.mark.asyncio
async def test_explicit_generation_request_can_start_report():
    service, resolver = _service()
    result = await _begin(resolver, _context("帮我生成攻略"))
    assert result == {"operation_id": "op-1"}
    assert len(service.activated) == 1


@pytest.mark.asyncio
async def test_report_card_action_can_start_report():
    service, resolver = _service()
    result = await _begin(resolver, _context(None, report_action={"purpose": "draft"}))
    assert result == {"operation_id": "op-1"}
    assert len(service.activated) == 1


@pytest.mark.asyncio
async def test_save_is_also_blocked_without_report_intent():
    service, resolver = _service()
    tool = build_simplified_report_tool(resolver)
    with pytest.raises(HarnessRuntimeError) as error:
        await tool.func(
            "op-1", "行程", "## 总览\n测试", actor_user_id="u1", thread_id="t1",
            run_id="r1", execution_context=_context("帮我安排一下"),
            is_cancelled=lambda: False)
    assert error.value.error.details["kind"] == "report_intent_required"
    assert service.saved == 0


@pytest.mark.asyncio
async def test_save_passes_guard_with_explicit_request():
    service, resolver = _service()
    tool = build_simplified_report_tool(resolver)
    result = await tool.func(
        "op-1", "行程", "## 总览\n测试", actor_user_id="u1", thread_id="t1",
        run_id="r1", execution_context=_context("帮我生成攻略"),
        is_cancelled=lambda: False)
    assert result["saved"] is True
    assert service.saved == 1
