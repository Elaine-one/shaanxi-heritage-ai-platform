# -*- coding: utf-8 -*-
"""Canonical API 边界：产品资源路由、传输适配与探测入口。

产品 API 与传输适配器：Thread / Run / Plan / Revision / Artifact 资源、
统一错误映射、Runtime Event → SSE（Last-Event-ID 续传）。

- 依赖方向：``api_v1 → core.contracts + threads + runtime + domain +
  orchestration`` 单向；持久化装配由 ``Agent.bootstrap.composition`` 负责，
  api_v1 不直接依赖 infrastructure；
- 身份：``/api/v1`` 前缀；经注入 ``IdentityProvider``（Django Session +
  unsafe 方法 Django 真实 CSRF）；``X-Actor-User-Id`` 不是身份来源；
- 本包只定义 app factory 与路由，不启动服务、不绑定端口；测试用
  FastAPI TestClient/ASGI。
"""

from .app import create_app
from .auth import (
    ActorIdentity,
    DjangoSessionIdentityProvider,
    IdentityProvider,
    SAFE_METHODS,
)
from .deps import CanonicalDeps
from .health import (
    build_diagnostics,
    collect_readiness_checks,
    DiagnosticsResponse,
    ReadinessProbe,
    ReadinessResponse,
)

__all__ = [
    "create_app",
    "CanonicalDeps",
    "ActorIdentity",
    "DjangoSessionIdentityProvider",
    "IdentityProvider",
    "SAFE_METHODS",
    # health 探针
    "ReadinessProbe",
    "ReadinessResponse",
    "DiagnosticsResponse",
    "collect_readiness_checks",
    "build_diagnostics",
]
