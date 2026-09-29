# -*- coding: utf-8 -*-
"""Observability 最小协议（正式规格 §4/§8 / 07-未来计划 Langfuse）。

- 为后续 Langfuse/OpenTelemetry 预留显式、非侵入的依赖注入边界；
- 不得提前引入 Langfuse 依赖或写入遥测；B04 仅提供 Noop 实现；
- Observability 保存 run lifecycle、event projection、tool timing、降级、
  取消与审计关联；**不得成为第二个 Recovery 或 Transcript store**（§8）；
- B07-C3.2 补结构化日志接缝（``StructuredLogSink``）：只定义 provider 可
  替换的注入边界与安全关联字段（correlation/run/thread ID + safe attrs），
  生产埋点与真实 provider 属独立后续批次（07-未来计划），不在本层接线。
"""

from __future__ import annotations

from typing import Any, Mapping, Protocol, runtime_checkable

from Agent.core.contracts import EventType, RuntimeEvent

__all__ = [
    "Observability",
    "NoopObservability",
    "StructuredLogSink",
    "NoopStructuredLogSink",
    "LOG_LEVELS",
]


LOG_LEVELS = ("debug", "info", "warning", "error")
"""结构化日志级别词表（provider 实现方校验；协议层不作运行时强校验）。"""


@runtime_checkable
class Observability(Protocol):
    """可替换的 observability 协议（适配器注入点）。"""

    def record_event(self, event: RuntimeEvent) -> None:
        """记录一个 runtime 事件（§8：event 保留，不替代 Recovery/Transcript）。"""
        ...  # pragma: no cover

    def record_run(self, run_id: str, thread_id: str, status: str) -> None:
        """记录 run 生命周期状态。"""
        ...  # pragma: no cover


class NoopObservability(Observability):
    """无操作实现：B04 默认注入，不产生任何遥测副作用。"""

    def record_event(self, event: RuntimeEvent) -> None:
        return None

    def record_run(self, run_id: str, thread_id: str, status: str) -> None:
        return None


@runtime_checkable
class StructuredLogSink(Protocol):
    """结构化日志接缝（B07-C3.2）：可替换 provider 的最小注入边界。

    实现契约：
    - 只接收调用方显式给出的安全关联标识（``correlation_id``/``run_id``/
      ``thread_id``）与 ``attrs`` 键值对；sink 自身不得去抓请求上下文、
      环境变量或任何全局状态；
    - ``attrs`` 值由调用方保证不含凭据/Cookie/用户正文/会话正文（与 §8
      事件 payload 同一脱敏纪律）；sink 不再二次解释或截改；
    - 实现必须自兜底异常（日志失败不得影响业务路径）；不得写入
      Recovery/Transcript 语义的数据（不造第二真相源）；
    - ``level`` 取 :data:`LOG_LEVELS` 词表；未知级别由实现方拒绝或降级，
      协议层不强制。
    """

    def log(
        self,
        level: str,
        event: str,
        *,
        correlation_id: str | None = None,
        run_id: str | None = None,
        thread_id: str | None = None,
        attrs: Mapping[str, Any] | None = None,
    ) -> None:
        """写一条结构化日志（``event`` 为稳定短标识，非自由文本）。"""
        ...  # pragma: no cover


class NoopStructuredLogSink(StructuredLogSink):
    """无操作实现：接缝默认注入，不产生任何日志副作用。"""

    def log(
        self,
        level: str,
        event: str,
        *,
        correlation_id: str | None = None,
        run_id: str | None = None,
        thread_id: str | None = None,
        attrs: Mapping[str, Any] | None = None,
    ) -> None:
        return None
