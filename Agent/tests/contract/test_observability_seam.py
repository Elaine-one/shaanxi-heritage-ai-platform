# -*- coding: utf-8 -*-
"""结构化日志接缝契约测试（B07-C3.2）。

固化 ``StructuredLogSink`` 协议形状与 ``NoopStructuredLogSink`` 空实现
语义：默认注入零副作用、关联标识只经显式参数传入、词表级别可用。
生产埋点与真实 provider 属独立后续批次（07-未来计划），本文件只锁接缝。
"""

import pytest

from Agent.observability import (
    LOG_LEVELS,
    NoopObservability,
    NoopStructuredLogSink,
    Observability,
    StructuredLogSink,
)


class TestStructuredLogSeam:
    def test_noop_satisfies_protocol(self):
        assert isinstance(NoopStructuredLogSink(), StructuredLogSink)

    def test_noop_call_is_total_no_side_effect(self):
        """全部参数形态调用均无返回值、无异常、无副作用。"""
        sink = NoopStructuredLogSink()
        assert sink.log("info", "run.started") is None
        assert sink.log(
            "warning", "tool.degraded",
            correlation_id="c-1", run_id="r-1", thread_id="t-1",
            attrs={"tool": "amap", "attempt": 2},
        ) is None
        assert sink.log("error", "x", attrs=None) is None

    def test_log_levels_vocabulary(self):
        assert LOG_LEVELS == ("debug", "info", "warning", "error")

    def test_runtime_checkable_accepts_any_object_with_log(self):
        """runtime_checkable 只验方法存在（结构类型语义）。"""

        class _Recording:
            def __init__(self):
                self.calls = []

            def log(self, level, event, *, correlation_id=None, run_id=None,
                    thread_id=None, attrs=None):
                self.calls.append((level, event, correlation_id, run_id,
                                   thread_id, attrs))

        sink = _Recording()
        assert isinstance(sink, StructuredLogSink)
        sink.log("info", "e", run_id="r", attrs={"k": "v"})
        assert sink.calls == [("info", "e", None, "r", None, {"k": "v"})]

    def test_noop_observability_still_satisfies_protocol(self):
        """既有 event/run 接缝不因新增日志接缝被破坏。"""
        assert isinstance(NoopObservability(), Observability)

    def test_protocol_has_no_provider_imports(self):
        """接缝模块不引入 Langfuse/外部 provider 依赖（AST 检查 import 语句）。"""
        import ast
        import inspect

        import Agent.observability.protocols as protocols

        tree = ast.parse(inspect.getsource(protocols))
        imported = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                imported.update(alias.name for alias in node.names)
            elif isinstance(node, ast.ImportFrom):
                imported.add(node.module or "")
        for forbidden in ("langfuse", "opentelemetry"):
            assert not any(
                name == forbidden or name.startswith(f"{forbidden}.")
                for name in imported
            ), imported

    @pytest.mark.parametrize("level", LOG_LEVELS)
    def test_every_documented_level_is_accepted(self, level):
        assert NoopStructuredLogSink().log(level, "evt") is None
