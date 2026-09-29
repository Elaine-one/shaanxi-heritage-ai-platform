# -*- coding: utf-8 -*-
"""Canonical API app factory（B06）。

独立 canonical API 边界，与旧 ``Agent.api.app`` 完全隔离：
- 只依赖 core/contracts、threads、runtime、domain 稳定公共接口；
- 不 import 旧业务模块（Agent.agent / Agent.api / Agent.memory / 旧 tools /
  旧 services / 旧 router）；
- 通过显式 ``CanonicalDeps`` 注入领域服务，不使用 ContextVar 或全局可变
  conversation owner；
- 统一错误处理（B01 HarnessError / http_status_for 为唯一来源）。
"""

from __future__ import annotations

from fastapi import FastAPI

from .deps import CanonicalDeps
from .errors import register_error_handlers
from .planning_routes import planning_router
from .routes import health_router, router

__all__ = ["create_app"]


def create_app(deps: CanonicalDeps) -> FastAPI:
    """构造 canonical FastAPI 应用（测试用 TestClient/ASGI，不绑定端口）。"""
    app = FastAPI(
        title="Heritage Agent v1 Canonical API",
        version="1.0.0",
        docs_url="/api/v1/docs",
        openapi_url="/api/v1/openapi.json",
        redoc_url=None,
    )
    app.state.deps = deps
    register_error_handlers(app)
    app.include_router(router)
    # 规划/候选路由（B07-C14 自 routes 拆分；URL 不变，共享认证与 deps seam）
    app.include_router(planning_router)
    # 探针独立 router：live/ready 匿名、不挂产品统一错误响应文档（B07-C3.2）
    app.include_router(health_router)
    return app
