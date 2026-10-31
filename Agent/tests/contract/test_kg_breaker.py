# -*- coding: utf-8 -*-
"""T4-2 知识图谱熔断契约（复用 T2-3 ProviderCircuitBreaker）。

锁定：
1. 连续失败达阈值 → open；open 期查询**零 reader 调用**、直接
   ``KNOWLEDGE_DEGRADED``；
2. 恢复窗口过后半开单探针：成功 → closed 恢复服务；失败 → 再 open；
3. 参数错误（ValueError）**不熔断**（图谱可达），且重置连续计数；
4. 成功查询重置计数；
5. 阈值/开窗配置来自 ``AGENT_KG_BREAKER_*``（默认 3/60s）。
"""

from __future__ import annotations

import asyncio

import pytest

from Agent.core.contracts import ErrorCode
from Agent.runtime.errors import HarnessRuntimeError
from Agent.runtime.middlewares.error_resilience import (
    BREAKER_STATE_CLOSED,
    BREAKER_STATE_HALF_OPEN,
    BREAKER_STATE_OPEN,
    ProviderCircuitBreaker,
)
from Agent.tools.knowledge_tools import build_graph_tool


class _Reader:
    """图谱读取替身：脚本化 结果/异常，记录真实调用次数。"""

    def __init__(self, script=None):
        self.script = list(script or [])
        self.calls = 0

    def query(self, **kwargs):
        self.calls += 1
        if self.script:
            item = self.script.pop(0)
            if isinstance(item, Exception):
                raise item
            return item
        return [{"heritage_id": "heritage-1", "name": "皮影"}]


def _tool(reader, *, threshold=3, recovery=60.0, clock=None):
    breaker = ProviderCircuitBreaker(
        threshold=threshold, recovery_seconds=recovery,
        **({"clock": clock} if clock else {}))
    return build_graph_tool(reader, breaker=breaker), breaker


def _call(tool, **kwargs):
    return asyncio.run(tool.func(**({"mode": "region", **kwargs})))


class TestCircuitOpen:
    def test_opens_after_threshold_and_fast_fails_without_reader_call(self):
        reader = _Reader([RuntimeError("neo4j down")] * 3)
        tool, breaker = _tool(reader, threshold=3)
        for _ in range(3):
            with pytest.raises(HarnessRuntimeError) as exc:
                _call(tool)
            assert exc.value.code is ErrorCode.KNOWLEDGE_DEGRADED
        assert breaker.state == BREAKER_STATE_OPEN
        calls_before = reader.calls
        # open 期：零网络调用
        with pytest.raises(HarnessRuntimeError) as exc:
            _call(tool)
        assert exc.value.code is ErrorCode.KNOWLEDGE_DEGRADED
        assert reader.calls == calls_before

    def test_success_resets_consecutive_count(self):
        reader = _Reader([RuntimeError("down"), [{"id": "ok"}],
                          RuntimeError("down"), RuntimeError("down")])
        tool, breaker = _tool(reader, threshold=3)
        with pytest.raises(HarnessRuntimeError):
            _call(tool)
        _call(tool)  # 成功重置
        assert breaker.consecutive_failures == 0
        with pytest.raises(HarnessRuntimeError):
            _call(tool)
        with pytest.raises(HarnessRuntimeError):
            _call(tool)
        assert breaker.state == BREAKER_STATE_CLOSED  # 未连续达阈值

    def test_value_error_does_not_trip_breaker(self):
        reader = _Reader([ValueError("bad mode")] * 5)
        tool, breaker = _tool(reader, threshold=2)
        for _ in range(2):
            with pytest.raises(HarnessRuntimeError) as exc:
                _call(tool)
            assert exc.value.code is ErrorCode.VALIDATION_ERROR
        # 参数错误不熔断
        assert breaker.state == BREAKER_STATE_CLOSED
        assert breaker.consecutive_failures == 0


class TestHalfOpen:
    def test_recovery_window_probe_success_closes(self):
        now = [1000.0]
        reader = _Reader([RuntimeError("down"), RuntimeError("down"), [{"id": "ok"}]])
        tool, breaker = _tool(reader, threshold=2, recovery=30, clock=lambda: now[0])
        for _ in range(2):
            with pytest.raises(HarnessRuntimeError):
                _call(tool)
        assert breaker.state == BREAKER_STATE_OPEN
        now[0] += 31
        assert breaker.state == BREAKER_STATE_HALF_OPEN
        assert _call(tool)["ok"] is True  # 探针成功
        assert breaker.state == BREAKER_STATE_CLOSED

    def test_half_open_probe_failure_reopens(self):
        now = [1000.0]
        reader = _Reader([RuntimeError("down")] * 3)
        tool, breaker = _tool(reader, threshold=2, recovery=30, clock=lambda: now[0])
        for _ in range(2):
            with pytest.raises(HarnessRuntimeError):
                _call(tool)
        now[0] += 31
        with pytest.raises(HarnessRuntimeError):
            _call(tool)  # 探针失败
        assert breaker.state == BREAKER_STATE_OPEN
        # 新窗口内仍 fast-fail
        calls = reader.calls
        with pytest.raises(HarnessRuntimeError):
            _call(tool)
        assert reader.calls == calls


class TestNormalPath:
    def test_without_breaker_query_unchanged(self):
        reader = _Reader()
        tool = build_graph_tool(reader)
        result = _call(tool)
        assert result["ok"] is True and result["source"] == (
            "heritage_knowledge_graph")

    def test_success_shape_preserved(self):
        tool, _ = _tool(_Reader())
        result = _call(tool)
        assert result["count"] == 1 and result["items"][0]["name"] == "皮影"


class TestConfig:
    def test_defaults(self):
        from Agent.core.contracts import for_testing

        limits = for_testing()
        assert limits.kg_breaker_threshold == 3
        assert limits.kg_breaker_open_seconds == 60

    def test_env_override(self):
        from Agent.core.contracts import load_runtime_limits

        env = {
            "AGENT_RUN_MAX_MODEL_STEPS": "35",
            "AGENT_RUN_MAX_TOOL_ROUNDS": "15",
            "AGENT_RUN_MAX_PLANNING_TOOL_ROUNDS": "30",
            "AGENT_RUN_WALL_CLOCK_SECONDS": "300",
            "AGENT_RUN_TOKEN_BUDGET": "128000",
            "AGENT_RUN_TOOL_TIMEOUT_SECONDS": "30",
            "AGENT_RUN_TOOL_RETRY_LIMIT": "2",
            "AGENT_RUN_TOOL_RETRY_BACKOFF_SECONDS": "1",
            "AGENT_RUN_EVENT_RETENTION_SECONDS": "3600",
            "AGENT_KG_BREAKER_THRESHOLD": "5",
            "AGENT_KG_BREAKER_OPEN_SECONDS": "120",
        }
        limits = load_runtime_limits(env)
        assert limits.kg_breaker_threshold == 5
        assert limits.kg_breaker_open_seconds == 120


class TestProbeCancellationRelease:
    """P1-N1（T4 审核）：超时/取消必须释放半开探针。

    ToolExecutor 以 asyncio.timeout 包工具调用（图谱 descriptor 15s）；
    挂起型不可达被取消时抛 CancelledError（BaseException），若不释放探针，
    断路器永久 half_open、全部查询 fast-fail 且进程级不可自愈。
    """

    def test_cancelled_probe_releases_and_allows_next_probe(self):
        now = [1000.0]
        breaker = ProviderCircuitBreaker(threshold=1, recovery_seconds=30,
                                         clock=lambda: now[0])
        breaker.record_failure("graph_unavailable")   # → open
        now[0] += 31                                  # → half_open

        class HangingReader:
            def query(self, **kwargs):
                raise KeyboardInterrupt  # 模拟被取消（BaseException）

        tool = build_graph_tool(HangingReader(), breaker=breaker)
        with pytest.raises(KeyboardInterrupt):
            # 工具内的 allow_probe() 占用半开探针，随后被取消退出
            asyncio.run(tool.func(mode="region"))
        # 探针已释放：可以再探，不会永久 fast-fail
        assert breaker.state == BREAKER_STATE_HALF_OPEN
        assert breaker.allow_probe() is True


class TestAutoRetirementWiring:
    """P0-N0（T4 审核）：自动退休必须在异步装配入口真正启动。"""

    def test_dev_server_async_entry_starts_scheduler(self):
        import inspect

        from Agent.bootstrap import dev_server as ds

        source = inspect.getsource(ds.build_dev_composition_async)
        assert "AutoRetirementScheduler(" in source, "异步入口未构造调度器"
        assert "await scheduler.start()" in source, "异步入口未启动调度"
        assert "_ACTIVE_AUTO_RETIREMENT.append(scheduler)" in source, (
            "异步入口未登记（close 无法停止）")

    def test_close_stops_active_schedulers(self):
        import inspect

        from Agent.bootstrap import dev_server as ds

        source = inspect.getsource(ds.close_dev_composition_async)
        assert "_ACTIVE_AUTO_RETIREMENT" in source
        assert "scheduler.stop()" in source or "await scheduler.stop()" in source
