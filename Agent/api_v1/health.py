# -*- coding: utf-8 -*-
"""canonical health 探针与依赖诊断（B07-C3；正式规格 §9 / P-API-05）。

三探针分离（liveness / readiness / diagnostics）与暴露策略**集中在本模块**
定义（B06 风险区要求：diagnostics endpoint 的授权与依赖细节暴露策略不得在
router 内临时决定）。

Exposure policy（B07-C3 批次决策记录，完整落账于 B07-C3 批次文件）：

1. ``GET /api/v1/health/live``：**匿名**。liveness 只回答"进程可提供服务"，
   不做任何依赖检查、不泄露任何内部信息；
2. ``GET /api/v1/health/ready``：**匿名**。readiness 是编排/LB 探测语义；
   响应只含每个 probe 的 name 与 healthy/detail（safe 摘要），不含凭据/
   连接串/host/端口/内部路径/异常堆栈；无声明依赖（``readiness_probes``
   为空）时即 ready，``checks`` 如实为空列表；
3. ``GET /api/v1/health/diagnostics``：**最小保护 = 已认证**
   （``require_actor``；canonical v1 无角色机制，未来引入角色时收紧）。
   在 readiness 摘要之上补充依赖装配状态（各依赖位的具体类型名——架构
   装配信息，非敏感数据）。

响应语义：探针为运维专用 JSON（``status``/``checks``），不使用 HarnessError
payload（§8 错误契约面向产品资源；探针消费方是 LB/编排/运维）；readiness
未就绪返回 503。diagnostics 的**认证失败仍走统一 401 错误映射**（产品认证
边界，B07-C1 契约），仅成功后的 payload 是探针语义。
"""

from __future__ import annotations

from typing import Any, Protocol, runtime_checkable

from pydantic import BaseModel, ConfigDict

from Agent.core.contracts import ProbeOutcome

__all__ = [
    "HealthCheckItem",
    "ReadinessResponse",
    "DiagnosticsResponse",
    "ReadinessProbe",
    "collect_readiness_checks",
    "build_diagnostics",
]


# ── 响应模型（运维专用 payload，不进产品 resource schema）────────────────


class HealthCheckItem(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str
    healthy: bool
    detail: str = ""


class ReadinessResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    status: str  # "ready" | "not_ready"
    checks: list[HealthCheckItem]


class DiagnosticsResponse(ReadinessResponse):
    model_config = ConfigDict(extra="forbid")

    dependencies: dict[str, str]
    """依赖位名 → 具体类型名（架构装配信息；不含实例/连接/凭据）。"""


# ── readiness probe 协议（structural typing；persistence 实现不 import api_v1）


@runtime_checkable
class ReadinessProbe(Protocol):
    """readiness 依赖探针协议（B07-C3）。

    实现契约（与 :class:`Agent.core.contracts.ProbeOutcome` 一致）：
    - ``check()`` 自捕获全部异常并返回 ``healthy=False`` 的 outcome
      （探针自身不得向调用方抛异常）；api 层对越界返回值仍做防御性归一化；
    - 一个装配内 ``name`` 唯一；detail 只允许固定描述性 safe 文本。
    """

    def check(self) -> ProbeOutcome: ...


def _probe_label(probe: Any) -> str:
    """探针标识兜底序：``probe.name``（协议要求）→ 类型名（绝不抛出）。"""
    name = getattr(probe, "name", None)
    return name if isinstance(name, str) and name else type(probe).__name__


def _normalize_outcome(probe: Any, outcome: Any) -> HealthCheckItem:
    """防御性归一化：probe 返回值不是合法 ProbeOutcome 时视为失败探针。"""
    name = getattr(outcome, "name", None)
    healthy = getattr(outcome, "healthy", None)
    detail = getattr(outcome, "detail", None)
    if not isinstance(name, str) or not name or not isinstance(healthy, bool):
        # name 不可得时退化为 probe 类型名（不抛 500，探针语义必须稳定）。
        return HealthCheckItem(
            name=_probe_label(probe), healthy=False,
            detail="probe 返回值不符合 ProbeOutcome 契约",
        )
    return HealthCheckItem(
        name=name, healthy=healthy,
        detail=detail if isinstance(detail, str) else "",
    )


def collect_readiness_checks(probes: tuple) -> list[HealthCheckItem]:
    """聚合全部 readiness probes；单个 probe 抛异常按失败探针处理（不 500）。"""
    items: list[HealthCheckItem] = []
    for probe in probes:
        try:
            items.append(_normalize_outcome(probe, probe.check()))
        except Exception:  # noqa: BLE001 — 探针必须自兜底，聚合层再兜一层
            items.append(HealthCheckItem(
                name=_probe_label(probe), healthy=False,
                detail="probe 执行异常",
            ))
    return items


def build_diagnostics(deps: Any) -> DiagnosticsResponse:
    """构造受保护 diagnostics 负载（依赖状态 + 非敏感装配信息）。"""
    probes: tuple = getattr(deps, "readiness_probes", ())
    checks = collect_readiness_checks(probes)
    dependencies = {
        "harness": type(deps.harness).__name__,
        "thread_repo": type(deps.thread_repo).__name__,
        "transcript_repo": type(deps.transcript_repo).__name__,
        "plan_repo": type(deps.plan_repo).__name__,
        "artifact_service": type(deps.artifact_service).__name__,
        "identity_provider": type(deps.identity_provider).__name__,
        "readiness_probes": str(len(probes)),
    }
    return DiagnosticsResponse(
        status=("ready" if all(c.healthy for c in checks) else "not_ready"),
        checks=checks,
        dependencies=dependencies,
    )
