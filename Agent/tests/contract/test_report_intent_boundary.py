# -*- coding: utf-8 -*-
"""报告工具边界：模型自主决定 + 真实回执前置条件（无正则意图门）。

旧实现用关键词正则判定用户“是否明确要求报告”并硬拦工具；现已取消。
报告工具是否可用由阶段工具面/权限与真实业务前置条件决定（源版本匹配、
工作稿可报告、无未解决失败修改等）。复合请求的正确性不靠“任意一次成功
编辑”，而靠目标级失败回执：无关编辑成功不能抹掉仍未完成的修改。
"""
from types import SimpleNamespace

import pytest

from Agent.core.contracts import ErrorCode
from Agent.runtime import HarnessRuntimeError
from Agent.tools.report_preparation import (
    build_report_task_tool, build_simplified_report_tool,
)


def _service():
    class _Service:
        def __init__(self):
            self.activated = []
            self.saved = []

        def activate(self, **kwargs):
            self.activated.append(kwargs)
            return {"operation_id": "op-1"}

        def save_simplified(self, **kwargs):
            self.saved.append(kwargs)
            return {"saved": True, "operation_id": kwargs.get("operation_id")}

    service = _Service()
    resolver = lambda: SimpleNamespace(  # noqa: E731 — 测试替身
        deps=SimpleNamespace(report_service=service))
    return service, resolver


def _context(*, receipts=None, report_action=None):
    context = {"_run_execution_token": "tok"}
    if receipts is not None:
        context["_working_receipts"] = receipts
    if report_action is not None:
        context["report_action"] = report_action
    return context


async def _begin(resolver, context):
    tool = build_report_task_tool(resolver)
    return await tool.func(
        "rev-1", 1, "draft", [], actor_user_id="u1", thread_id="t1",
        run_id="r1", execution_context=context, is_cancelled=lambda: False)


async def _save(resolver, context):
    tool = build_simplified_report_tool(resolver)
    return await tool.func(
        "op-1", "行程", "## 总览\n测试", actor_user_id="u1", thread_id="t1",
        run_id="r1", execution_context=context, is_cancelled=lambda: False)


@pytest.mark.asyncio
@pytest.mark.parametrize("phrase", [
    "帮我安排一下",
    "继续",
    "把这趟做成一份攻略带走吧",
    "路线定下来后出个行程单",
    "帮我生成攻略",
])
async def test_model_choice_not_blocked_by_user_phrasing(phrase):
    """工具调用不再被正则按键词拦截：模型判断 + 服务端业务前置条件。"""
    service, resolver = _service()
    context = _context(report_action=None)
    await _begin(resolver, context)
    await _save(resolver, context)
    assert len(service.activated) == 1
    assert len(service.saved) == 1
    # 不再向服务层传递 user_input / edit_outcome 这类语义声明
    assert "user_input" not in service.activated[0]
    assert "edit_outcome" not in service.activated[0]


@pytest.mark.asyncio
async def test_report_card_action_still_works():
    service, resolver = _service()
    result = await _begin(resolver, _context(report_action={"purpose": "draft"}))
    assert result["operation_id"] == "op-1"
    # begin 回执附带 run_facts（复合请求自查事实，纯回执派生）
    assert set(result["run_facts"]) >= {"user_request", "saved_this_run",
                                        "source_revision_id", "requirements_version"}
    assert len(service.activated) == 1


@pytest.mark.asyncio
async def test_tools_forward_working_receipts_to_service():
    service, resolver = _service()
    receipts = {"edit_attempts": 1, "edit_successes": 1, "write_status": "ok"}
    await _begin(resolver, _context(receipts=receipts))
    await _save(resolver, _context(receipts=receipts))
    assert service.activated[0]["working_receipts"] == receipts
    assert service.saved[0]["working_receipts"] == receipts


@pytest.mark.asyncio
async def test_unresolved_edit_failure_blocks_begin_and_save():
    """服务层守卫：未解决失败回执拒绝生成/保存（工具透传 receipts）。"""
    from Agent.orchestration.report.report_delivery import ensure_no_unresolved_edits
    service, resolver = _service()
    receipts = {
        "edit_attempts": 2, "edit_successes": 1, "edit_failures": 1,
        "write_status": "ok",
        "unresolved_edit_failures": [
            {"tool": "update_activity", "targets": ["activity:a2"],
             "error": "活动引用不存在"},
        ],
    }
    with pytest.raises(HarnessRuntimeError) as error:
        ensure_no_unresolved_edits(receipts)
    assert error.value.error.code is ErrorCode.VALIDATION_ERROR
    assert error.value.error.details["kind"] == "report_unresolved_edits"
    # 已被成功编辑覆盖（无未解决失败）时不拦
    ensure_no_unresolved_edits({"write_status": "ok", "unresolved_edit_failures": []})


@pytest.mark.asyncio
async def test_begin_derives_source_versions_from_run_receipts_when_omitted():
    service, resolver = _service()
    context = _context(receipts={"read": {"revision_id": "rev-1",
                                          "requirements_version": 3}})
    tool = build_report_task_tool(resolver)
    result = await tool.func(
        purpose="draft", actor_user_id="u1", thread_id="t1", run_id="r1",
        execution_context=context, is_cancelled=lambda: False)
    assert result["operation_id"] == "op-1"
    # begin 回执附带 run_facts（复合请求自查事实，纯回执派生）
    assert set(result["run_facts"]) >= {"user_request", "saved_this_run",
                                        "source_revision_id", "requirements_version"}
    assert service.activated[0]["expected_revision_id"] == "rev-1"
    assert service.activated[0]["expected_requirements_version"] == 3


@pytest.mark.asyncio
async def test_begin_without_receipts_or_explicit_versions_fails_with_clear_hint():
    service, resolver = _service()
    tool = build_report_task_tool(resolver)
    with pytest.raises(HarnessRuntimeError) as error:
        await tool.func(
            purpose="draft", actor_user_id="u1", thread_id="t1", run_id="r1",
            execution_context=_context(), is_cancelled=lambda: False)
    assert error.value.error.code is ErrorCode.VALIDATION_ERROR
    assert error.value.error.details["kind"] == "report_source_version_required"
    assert service.activated == []


@pytest.mark.asyncio
async def test_begin_prefers_latest_basis_over_older_write_and_read():
    """读后写/写后读的最新快照优先，不倒退到旧回执。"""
    service, resolver = _service()
    context = _context(receipts={
        "basis": {"revision_id": "rev-3", "requirements_version": 2},
        "write": {"revision_id": "rev-2", "requirements_version": 1},
        "read": {"revision_id": "rev-1", "requirements_version": 1},
    })
    tool = build_report_task_tool(resolver)
    await tool.func(purpose="draft", actor_user_id="u1", thread_id="t1", run_id="r1",
                    execution_context=context, is_cancelled=lambda: False)
    assert service.activated[0]["expected_revision_id"] == "rev-3"
    assert service.activated[0]["expected_requirements_version"] == 2
