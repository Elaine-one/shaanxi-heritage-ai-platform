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


def _service_error(message: str, details: dict | None = None) -> HarnessRuntimeError:
    return HarnessRuntimeError.from_error(
        code=ErrorCode.VALIDATION_ERROR, message=message, details=details)


def _service(compose_error: HarnessRuntimeError | None):
    calls = []

    class _Ops:
        _issues = 0

        @staticmethod
        def record_draft_issue(operation_id, *, actor, run_id, execution_token):
            _Service._issues += 1
            return _Service._issues

    class _Service:
        place_resolver = None
        _issues = 0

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
    # 生产报告 Run：UI 报告卡带 report_action；模型驱动的报告带明确用户请求。
    return {"_run_execution_token": "tok", "_bounded_review_gateway": None,
            "_user_input": "帮我生成攻略"}


def _prepare(resolver, notes, context=None):
    tool = build_report_tool(resolver)
    return tool.func(
        "op-1", notes, actor_user_id="u1", thread_id="t1", run_id="r1",
        execution_context=context or _context(), is_cancelled=lambda: False)


@pytest.mark.asyncio
async def test_draft_issue_fails_twice_then_terminates():
    # 生产契约：领域冲突的 details 带 evidence_status；guard 只认结构化字段。
    resolver, _ = _service(_service_error(
        "报告证据引用不成立（plan_fact_missing）：返程未闭环"
        "（返程日落点跨城市、归属未核实；status=ambiguous）",
        {"evidence_status": "plan_fact_missing", "activity_id": "a-1"}))
    notes = {"title": "行程", "overview": "测试"}
    context = _context()  # 生产语义：同一 Run 共享同一 execution_context 对象
    with pytest.raises(HarnessRuntimeError) as first:
        await _prepare(resolver, notes, context)
    assert first.value.error.code is ErrorCode.VALIDATION_ERROR  # 第一次原样透传
    assert first.value.error.details["stage"] == "report"
    assert "不能修改工作稿" in first.value.error.details["next_step"]
    with pytest.raises(HarnessRuntimeError) as second:
        await _prepare(resolver, notes, context)
    # 业务缺陷终止：不再伪装成预算耗尽（RUN_LIMIT_EXCEEDED）。
    assert second.value.error.code is ErrorCode.REPORT_DRAFT_INVALID
    assert second.value.error.details["kind"] == "report_draft_issue"
    assert second.value.error.details["fatal"] is True
    assert second.value.error.details["evidence_status"] == "plan_fact_missing"
    assert "本次报告已终止" in str(second.value)


@pytest.mark.asyncio
async def test_message_only_error_is_not_a_draft_issue():
    """旧文案不再触发 guard：分类以 details 为准，不靠中文子串。

    文案一改 guard 就静默失效，是审计点名的脆弱契约；只有服务端携带
    evidence_status/return_status 才计数。
    """
    resolver, calls = _service(_service_error(
        "报告证据引用不成立（plan_fact_missing）：返程未闭环"))
    for _ in range(3):
        with pytest.raises(HarnessRuntimeError) as error:
            await _prepare(resolver, {"title": "行程", "overview": "测试"})
        assert error.value.error.code is ErrorCode.VALIDATION_ERROR
    assert len(calls) == 3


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


# ── B2a：read_thread_research 的 fields 精确读取（消 9 轮分页回读）──────

def _record_row():
    return {
        "record_id": "rec-fields", "run_id": "r1", "queried_at": "2026-11-02T00:00:00Z",
        "query": {"name": "陕西皮影戏"},
        "source": "query_heritage",
        "result": {"ok": True, "items": [{"heritage_id": "heritage-7",
            "name": "陕西皮影戏",
            "introduction": "皮影以秦川黄牛皮为材，经刮皮、磨薄、雕刻等 24 道工序制成。" * 30,
            "features": "推皮走刀；碗碗腔托影；影人 33 厘米、11 处关节。",
            "region": "渭南市"}]},
    }


def test_fields_view_returns_requested_fields_without_pagination():
    from Agent.domain.research.projection import project_record
    view = project_record(_record_row(), view="fields",
                          fields="introduction,features", character_limit=8000)
    text = view["result"]["text"]
    assert "【introduction】" in text and "【features】" in text
    assert "24 道工序" in text
    assert view["projection"]["view"] == "fields"
    assert view["result"]["missing_fields"] == []


def test_fields_view_reports_missing_fields():
    from Agent.domain.research.projection import project_record
    view = project_record(_record_row(), view="fields",
                          fields="introduction,history", character_limit=8000)
    assert view["result"]["fields"] == ["introduction"]
    assert view["result"]["missing_fields"] == ["history"]


def test_fields_view_requires_single_record_via_tool():
    from types import SimpleNamespace
    from Agent.tools.research_records import build_research_reader
    tool = build_research_reader(lambda: SimpleNamespace(persistence=None))
    import asyncio
    with pytest.raises(Exception) as error:
        asyncio.run(tool.func(view="fields", fields="introduction",
                              record_ids=[], actor_user_id="u", thread_id="t"))
    assert "单个记录" in str(error.value)


@pytest.mark.asyncio
async def test_report_content_conflict_path_also_counts():
    """ReportContentConflict（ValueError 子类）也必须进 guard。

    真机 2026-11-02 第 3 次验证：4 次 plan_fact_missing(absent) 全部经
    ReportContentConflict 冒出，except HarnessRuntimeError 接不到 → guard
    是死代码 → 4 次重试烧 56 万 token。
    """
    from Agent.domain.plan_artifacts.report_document import ReportContentConflict
    resolver, calls = _service(None)

    class _Service2:
        place_resolver = None
        _issues = 0

        class _Ops:
            @staticmethod
            def record_draft_issue(operation_id, *, actor, run_id, execution_token):
                _Service2._issues += 1
                return _Service2._issues

        operations = _Ops()

        def compose(self, **kwargs):
            # 生产契约：build_report_document 在构造后 update evidence_status；
            # 这里照实携带，分类不依赖文案。
            error = ReportContentConflict(
                "报告证据引用不成立（plan_fact_missing）：返程未闭环"
                "（工作稿没有返程交通；status=absent）",
                field="core_evidence",
                next_step="补一条从最后一站返回出发地的交通活动。")
            error.details.update(evidence_status="plan_fact_missing",
                                 activity_id="a-1")
            raise error

        def publish_prepared(self, *args, **kwargs):
            return {"saved": True}

    resolver2 = lambda: SimpleNamespace(  # noqa: E731
        deps=SimpleNamespace(report_service=_Service2()))
    context = _context()
    for attempt in range(1, 4):
        with pytest.raises(HarnessRuntimeError) as error:
            await _prepare(resolver2, {"title": "行程"}, context)
        if attempt < 2:
            assert error.value.error.code is ErrorCode.VALIDATION_ERROR
        else:
            assert error.value.error.code is ErrorCode.REPORT_DRAFT_INVALID
            assert error.value.error.details["kind"] == "report_draft_issue"
    assert len(calls) == 0
