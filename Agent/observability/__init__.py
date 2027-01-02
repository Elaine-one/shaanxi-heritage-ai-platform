# -*- coding: utf-8 -*-
"""Observability 边界。

指标、审计和追踪；为 Langfuse/OpenTelemetry 预留非侵入注入边界。依赖方向：
``observability → core.contracts`` 单向；不引入 Langfuse 依赖、不写入遥测。
结构化日志接缝（``StructuredLogSink``/``NoopStructuredLogSink``）只提供
provider 可替换边界，生产埋点与真实 provider 由后续实现提供。
"""

from .protocols import (
    LOG_LEVELS,
    NoopObservability,
    NoopStructuredLogSink,
    Observability,
    StructuredLogSink,
)

__all__ = [
    "Observability",
    "NoopObservability",
    "StructuredLogSink",
    "NoopStructuredLogSink",
    "LOG_LEVELS",
]
