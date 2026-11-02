# -*- coding: utf-8 -*-
"""工作稿缺陷类报告失败的终止守卫（`_guard_draft_issue`）。

真机 2026-11-02（S02，5 天行程）：报告 Run 内 `prepare_travel_report` 重试
17 次（错误为"返程未闭环/plan_fact_missing"等工作稿缺陷），报告阶段禁改稿
使重试必然失败——305 万 token、0 保存。

契约：
- 工作稿缺陷类错误（返程未闭环/plan_fact_missing/status=ambiguous/归属未核实）
  同一 Run 内出现 **2 次**即升级为 RUN_LIMIT_EXCEEDED 终止，details.kind=
  report_draft_issue，把缺口交还用户；
- 非缺陷类错误（如 notes 结构/schema）**不计数**、原样透传（模型可自修）；
- 成功路径不受影响。
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

from Agent.core.contracts import ErrorCode
from Agent.runtime import HarnessRuntimeError
from Agent.tools.report_preparation import build_report_tool


def _service_error(message: str) -> HarnessRuntimeError:
    return HarnessRuntimeError.from_error(
        code=ErrorCode.VALIDATION_ERROR, message=message)


def _service(compose_error: HarnessRuntimeError | None):
    calls = []

    class _Ops:
        pass

    class _Service:
        place_resolver = None

        def compose(self, **kwargs):
            calls.append(kwargs.get("notes"))
            if compose_error is not None:
                raise compose_error
            return {"saved": True, "review_input": {}}

        def publish_prepared(self, *args, **kwargs):
            return {"saved": True}

        operations = _Ops()

    service = _Service()
    resolver = lambda: SimpleNamespace(  # noqa: E731 — 测试替身
        deps=SimpleNamespace(report_service=service))
    return resolver, calls


def _context():
    return {"_run_execution_token": "tok", "_bounded_review_gateway": None}


def _prepare(resolver, notes, context=None):
    tool = build_report_tool(resolver)
    return tool.func(
        "op-1", notes, actor_user_id="u1", thread_id="t1", run_id="r1",
        execution_context=context or _context(), is_cancelled=lambda: False)


@pytest.mark.asyncio
async def test_draft_issue_fails_twice_then_terminates():
    resolver, _ = _service(_service_error(
        "报告证据引用不成立（plan_fact_missing）：返程未闭环"
        "（返程日落点跨城市、归属未核实；status=ambiguous）"))
    notes = {"title": "行程", "overview": "测试"}
    context = _context()  # 生产语义：同一 Run 共享同一 execution_context 对象
    with pytest.raises(HarnessRuntimeError) as first:
        await _prepare(resolver, notes, context)
    assert first.value.error.code is ErrorCode.VALIDATION_ERROR  # 第一次原样透传
    with pytest.raises(HarnessRuntimeError) as second:
        await _prepare(resolver, notes, context)
    assert second.value.error.code is ErrorCode.RUN_LIMIT_EXCEEDED
    assert second.value.error.details["kind"] == "report_draft_issue"
    assert "修正工作稿" in str(second.value)


@pytest.mark.asyncio
async def test_non_draft_errors_are_not_counted():
    resolver, calls = _service(_service_error(
        "报告解释结构或引用不合法：notes 缺少 title 字段"))
    notes = {"overview": "测试"}
    for _ in range(3):
        with pytest.raises(HarnessRuntimeError) as error:
            await _prepare(resolver, notes)
        assert error.value.error.code is ErrorCode.VALIDATION_ERROR  # 始终可重试
    assert len(calls) == 3


@pytest.mark.asyncio
async def test_success_path_is_unaffected():
    resolver, calls = _service(None)
    result = await _prepare(resolver, {"title": "行程", "overview": "测试"})
    assert result["saved"] is True
    assert len(calls) == 1
