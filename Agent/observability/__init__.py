# -*- coding: utf-8 -*-
"""Heritage Agent v1.0 Observability 边界（B04；B07-C3.2 补结构化日志接缝）。

指标、审计和追踪（正式规格 §8）；为 Langfuse/OpenTelemetry 预留非侵入
注入边界。依赖方向：``observability → core.contracts`` 单向；不 import
旧业务模块；不引入 Langfuse 依赖、不写入遥测。结构化日志接缝
（``StructuredLogSink``/``NoopStructuredLogSink``）只提供 provider 可替换
边界，生产埋点与真实 provider 属独立后续批次。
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
