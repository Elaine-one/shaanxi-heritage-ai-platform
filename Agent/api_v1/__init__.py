# -*- coding: utf-8 -*-
"""Heritage Agent v1.0 Canonical API 边界（B06；B07-C1 认证接线）。

产品 API 与传输适配器：Thread / Run / Plan / Revision / Artifact 资源、
统一错误映射、Runtime Event → SSE（Last-Event-ID 续传）。

- 依赖方向：``api_v1 → core.contracts + threads + runtime + domain`` 单向；
  ``composition.py`` 另单向依赖 ``infrastructure.persistence``（B07-C2 续跑
  接线，persistence 不依赖 api_v1，无循环）；不 import 旧业务模块
  （Agent.agent / Agent.api / Agent.memory / 旧 tools / 旧 services /
  旧 router），也不复用旧 ``api.session_dependencies``；
- 身份验证（B07-C1）：``/api/v1`` 前缀；身份经注入 ``IdentityProvider``
  （Django Session + unsafe 方法 Django 真实 CSRF）；``X-Actor-User-Id``
  已退出生产契约；
- 不启动真实服务、不绑定端口、不修改 nginx；测试用 FastAPI TestClient/ASGI；
  canonical 组合根（``composition.py``）只是可显式调用的装配能力，不自动
  挂载、不接生产流量；
- legacy adapter 仅登记迁移边界，不切流、不删除旧路由。
"""

from .app import create_app
from .auth import (
    ActorIdentity,
    DjangoSessionIdentityProvider,
    IdentityProvider,
    SAFE_METHODS,
)
from Agent.bootstrap.composition import (
    CanonicalComposition,
    build_canonical_deps_from_env,
    build_canonical_persistent_composition,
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
    "CanonicalComposition",
    "build_canonical_deps_from_env",
    "build_canonical_persistent_composition",
    "ActorIdentity",
    "DjangoSessionIdentityProvider",
    "IdentityProvider",
    "SAFE_METHODS",
    # health 探针（B07-C3）
    "ReadinessProbe",
    "ReadinessResponse",
    "DiagnosticsResponse",
    "collect_readiness_checks",
    "build_diagnostics",
]
