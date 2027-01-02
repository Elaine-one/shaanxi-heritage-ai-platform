# -*- coding: utf-8 -*-
"""工具生命周期测试（正式规格 §7.2）。

覆盖：availability、timeout、retryable、input schema 最小校验、tool_call_id
关联、乱序结果、并行工具、错误归一化；不使用真实工具。
"""

import asyncio

import pytest

from Agent.core.contracts import ErrorCode
from Agent.runtime import AsyncTool, HarnessRuntimeError, ToolExecutor, ToolResult

from Agent.tests.contract._runtime_fakes import make_descriptor, make_tool, tool_call


async def _noop(**kwargs):
    return {"ok": True}


class TestToolExecutorBasics:
    def _executor(self, tools, default_timeout=10):
        return ToolExecutor(tools, default_timeout_seconds=default_timeout)

    def test_unknown_tool_returns_error(self):
        ex = self._executor([])
        result = asyncio.run(ex.execute_one(tool_call("id1", "missing")))
        assert result.ok is False
        assert "不存在" in result.error_message
        assert result.tool_call_id == "id1"

    def test_unavailable_tool_returns_retryable_error(self):
        ex = self._executor([make_tool("busy", _noop, available=False)])
        result = asyncio.run(ex.execute_one(tool_call("id1", "busy")))
        assert result.ok is False
        assert result.retryable is True

    def test_success_returns_associated_result(self):
        async def echo(**kwargs):
            return {"echo": kwargs.get("value")}

        ex = self._executor([make_tool("echo", echo)])
        result = asyncio.run(ex.execute_one(tool_call("id1", "echo", value=42)))
        assert result.ok is True
        assert result.content == {"echo": 42}
        assert result.tool_call_id == "id1"

    def test_input_required_field_validation(self):
        ex = self._executor([
            make_tool(
                "needs_key", _noop,
                input_schema={"type": "object", "required": ["city"]},
            ),
        ])
        result = asyncio.run(ex.execute_one(tool_call("id1", "needs_key", country="CN")))
        assert result.ok is False
        assert "city" in result.error_message
        assert result.details["executed"] is False and result.details["next_step"]

    def test_bulk_errors_surface_distinct_constraints_without_claiming_total(self):
        schema = {"type": "object", "additionalProperties": False, "properties": {
            "items": {"type": "array", "items": {"type": "integer"}},
            "unit": {"enum": ["minutes", "hours"]}}}
        ex = self._executor([make_tool("batch", _noop, input_schema=schema)])
        denied = ex.preflight(tool_call("a", "batch", items=["private-value"] * 9,
                                        unit="private-unit", unexpected="private-extra"))
        assert denied.attempt_count == 0 and not denied.ok
        assert denied.details["more_violations"] and len(denied.details["violations"]) == 5
        assert {tuple(item["path"]) for item in denied.details["violations"][:3]} == {
            ("items", 0), ("unit",), ()}
        assert "共 5 项" not in denied.error_message
        assert "unexpected" in denied.error_message and "unit" in denied.error_message
        assert "private-" not in str(denied.details) + denied.error_message
        valid = tool_call("b", "batch", items=[1, 2], unit="hours")
        assert ex.preflight(valid) is None

    def test_unknown_write_outcome_requires_verification_without_exposing_exception(self):
        async def uncertain():
            raise ValueError("private-tool-detail")

        descriptor = make_descriptor("edit").model_copy(update={"mutation_scope": "working_plan"})
        result = asyncio.run(self._executor([AsyncTool(descriptor, uncertain)]).execute_one(
            tool_call("write", "edit")))
        assert not result.ok and not result.retryable
        assert result.details["mutation_scope"] == "working_plan"
        assert "未知" in result.details["impact"] and "核实" in result.details["next_step"]
        assert "private-tool-detail" not in str(result) and "ValueError" not in str(result)


class TestToolTimeoutAndRetry:
    def test_timeout_produces_error(self):
        async def slow(**kwargs):
            await asyncio.sleep(5)
            return {}

        ex = ToolExecutor([make_tool("slow", slow, timeout_seconds=1)], default_timeout_seconds=1)
        result = asyncio.run(ex.execute_one(tool_call("id1", "slow")))
        assert result.ok is False
        assert "超时" in result.error_message

    def test_deadline_caps_total_retry_chain(self):
        """Run 剩余墙钟是工具调用（含重试/退避）的总预算，不能越过后硬失败。"""
        import time

        async def slow(**kwargs):
            await asyncio.sleep(5)
            return {}

        ex = ToolExecutor([make_tool("slow", slow, timeout_seconds=30,
                                     retryable=True)], default_timeout_seconds=30)
        started = time.perf_counter()
        result = asyncio.run(ex.execute_one(
            tool_call("id1", "slow"), retry_limit=5,
            retry_backoff_seconds=0.05, deadline_seconds=0.2))
        elapsed = time.perf_counter() - started
        assert result.ok is False
        assert "超时" in result.error_message
        assert elapsed < 1.5  # 远小于 5s×6 次尝试
        assert result.attempt_count == 1  # 总预算耗尽后不再发起重试

    def test_retryable_tool_retries_then_succeeds(self):
        attempts = {"n": 0}

        async def flaky(**kwargs):
            attempts["n"] += 1
            if attempts["n"] < 2:
                raise ValueError("临时失败")
            return {"attempt": attempts["n"]}

        ex = ToolExecutor([make_tool("flaky", flaky, retryable=True)], default_timeout_seconds=10)
        result = asyncio.run(ex.execute_one(tool_call("id1", "flaky"), retry_limit=2, retry_backoff_seconds=0))
        assert result.ok is True
        assert result.content == {"attempt": 2}

    @pytest.mark.parametrize("when,expected", [("before", 0), ("backoff", 1)])
    def test_cooperative_cancellation_prevents_new_tool_attempts(self, monkeypatch, when, expected):
        entered = []
        cancelled = when == "before"

        async def read():
            entered.append(True)
            if len(entered) == 1:
                raise asyncio.TimeoutError
            return "unexpected retry"

        async def cancel_during_backoff(delay):
            nonlocal cancelled
            cancelled = True

        monkeypatch.setattr(asyncio, "sleep", cancel_during_backoff)
        executor = ToolExecutor([make_tool("read", read, retryable=True)], default_timeout_seconds=3)
        with pytest.raises(HarnessRuntimeError) as exc:
            asyncio.run(executor.execute_one(tool_call("id1", "read"), retry_limit=1,
                                            is_cancelled=lambda: cancelled))
        assert exc.value.error.code == ErrorCode.RUN_CANCELLED
        assert len(entered) == expected

    def test_retryable_tool_exhausts_returns_failure(self):
        attempts = {"n": 0}

        async def always_fail(**kwargs):
            attempts["n"] += 1
            raise ValueError("总是失败")

        ex = ToolExecutor([make_tool("fail", always_fail, retryable=True)], default_timeout_seconds=10)
        result = asyncio.run(ex.execute_one(tool_call("id1", "fail"), retry_limit=2, retry_backoff_seconds=0))
        assert result.ok is False
        assert attempts["n"] == 3  # 初始 + 2 次重试

    def test_non_retryable_tool_single_attempt(self):
        attempts = {"n": 0}

        async def fail_once(**kwargs):
            attempts["n"] += 1
            raise ValueError("失败")

        ex = ToolExecutor([make_tool("fail", fail_once, retryable=False)], default_timeout_seconds=10)
        result = asyncio.run(ex.execute_one(tool_call("id1", "fail"), retry_limit=5))
        assert result.ok is False
        assert attempts["n"] == 1  # 非 retryable 不重试


class TestParallelCorrelation:
    """并行工具：结果严格按 tool_call_id 关联，乱序合法。"""

    def test_parallel_results_associated_by_call_id(self):
        async def echo(**kwargs):
            # 模拟乱序：不同工具耗时不同，但结果归属由 call_id 决定。
            delay = {"a": 0.05, "b": 0.01, "c": 0.03}.get(kwargs.get("key"), 0)
            await asyncio.sleep(delay)
            return {"key": kwargs.get("key")}

        tools = [
            make_tool("echo_a", lambda **kw: echo(key="a")),
            make_tool("echo_b", lambda **kw: echo(key="b")),
            make_tool("echo_c", lambda **kw: echo(key="c")),
        ]
        ex = ToolExecutor(tools, default_timeout_seconds=10)
        calls = [
            tool_call("id_a", "echo_a"),
            tool_call("id_b", "echo_b"),
            tool_call("id_c", "echo_c"),
        ]
        results = asyncio.run(ex.execute_parallel(calls))
        # 每个结果必须与其请求的 call_id 匹配（不乱序误配）
        mapping = {r.tool_call_id: r for r in results}
        assert mapping["id_a"].content == {"key": "a"}
        assert mapping["id_b"].content == {"key": "b"}
        assert mapping["id_c"].content == {"key": "c"}

    def test_parallel_mixed_failure_keeps_identity(self):
        async def ok_tool(**kwargs):
            return {"r": 1}

        async def bad_tool(**kwargs):
            raise RuntimeError("boom")

        ex = ToolExecutor(
            [make_tool("ok", ok_tool), make_tool("bad", bad_tool)],
            default_timeout_seconds=10,
        )
        results = asyncio.run(ex.execute_parallel([
            tool_call("ok1", "ok"),
            tool_call("bad1", "bad"),
            tool_call("ok2", "ok"),
        ]))
        mapping = {r.tool_call_id: r for r in results}
        assert mapping["ok1"].ok is True
        assert mapping["bad1"].ok is False
        assert mapping["ok2"].ok is True

    def test_no_pending_list_association(self):
        """显式断言：结果关联键是 tool_call_id，不存在按列表顺序猜测。"""
        ex = ToolExecutor([make_tool("t", _noop)], default_timeout_seconds=10)
        # 乱序传入两个调用，结果仍按各自 id 归属
        calls = [tool_call("later", "t"), tool_call("earlier", "t")]
        results = asyncio.run(ex.execute_parallel(calls))
        assert [r.tool_call_id for r in results] == ["later", "earlier"]


class TestExecutionContextInjection:
    """执行上下文注入契约（ 二期 actor / 规划自发起 thread）。

 注入按**工具实现的形参声明**发生：显式声明才注入，未声明的一律不多给
 kwargs。模型 tool_call 只带业务参数，因此身份与线程归属伪造不了。
 """

    def test_declared_params_are_injected(self):
        async def probe(*, actor_user_id=None, thread_id=None):
            return {"actor_user_id": actor_user_id, "thread_id": thread_id}

        ex = ToolExecutor([make_tool("probe", probe)], default_timeout_seconds=10)
        result = asyncio.run(ex.execute_one(
            tool_call("id1", "probe"), actor_user_id="u1", thread_id="t1",
        ))
        assert result.ok is True, result.error_message
        assert result.content == {"actor_user_id": "u1", "thread_id": "t1"}

    def test_undeclared_params_not_injected(self):
        """未声明的实现不会收到注入 kwargs——多给会 TypeError 而非静默。"""
        async def strict(value):
            return {"value": value}

        ex = ToolExecutor([make_tool("strict", strict)], default_timeout_seconds=10)
        result = asyncio.run(ex.execute_one(
            tool_call("id1", "strict", value=7),
            actor_user_id="u1", thread_id="t1",
        ))
        assert result.ok is True, result.error_message
        assert result.content == {"value": 7}

    def test_model_arguments_cannot_override_injected_identity(self):
        """ rejects forged execution identity before reaching the function."""
        calls = []
        async def probe(*, actor_user_id=None, thread_id=None):
            calls.append(1)
            return {"actor_user_id": actor_user_id, "thread_id": thread_id}

        ex = ToolExecutor([make_tool("probe", probe)], default_timeout_seconds=10)
        result = asyncio.run(ex.execute_one(
            tool_call("id1", "probe", actor_user_id="intruder", thread_id="t9"),
            actor_user_id="u1", thread_id="t1",
        ))
        assert result.ok is False and result.error_code is ErrorCode.VALIDATION_ERROR
        assert calls == [] and result.attempt_count == 0
