# -*- coding: utf-8 -*-
"""OpenAPI 错误响应文档与实现一致性契约测试（B07-C3.2）。

锁定：``OPENAPI_ERROR_RESPONSES`` 状态码集合与
``core.contracts.http_status_for`` 映射值集合完全一致（文档不漏报、
不虚报）；产品资源端点挂统一错误文档；探针 live/ready 匿名不挂产品
错误文档；diagnostics 认证失败 401 文档与统一错误映射一致。
"""

import pytest

from Agent.api_v1.errors import OPENAPI_ERROR_RESPONSES
from Agent.core.contracts import http_status_for
from Agent.core.contracts.errors import ErrorCode

from test_canonical_api import _build_app  # 复用既有 api 测试装配


class TestOpenApiErrorDocs:
    def test_status_codes_match_http_status_map(self):
        """文档状态码集合 == http_status_for 映射值集合（无遗漏、无虚报）。"""
        expected = {http_status_for(code) for code in ErrorCode}
        assert set(OPENAPI_ERROR_RESPONSES) == expected

    def test_documented_error_body_shape_matches_contract(self):
        """每个文档条目的 example 形状与 HarnessError payload 一致。"""
        for status_code, declaration in OPENAPI_ERROR_RESPONSES.items():
            example = (
                declaration["content"]["application/json"]
                ["examples"]["canonical_error"]["value"]
            )
            assert set(example) == {
                "code", "message", "retryable", "details",
                "run_id", "correlation_id",
            }, status_code
            assert isinstance(example["retryable"], bool)

    def test_resource_endpoint_openapi_contains_error_responses(self):
        app = _build_app()
        schema = app.openapi()
        create_thread = schema["paths"]["/api/v1/threads"]["post"]
        declared = set(create_thread.get("responses", {}))
        assert {"401", "403", "404", "409", "410", "422", "500", "503"} <= (
            declared)

    def test_probes_do_not_inherit_product_error_docs(self):
        """live/ready 匿名探针：OpenAPI 无 401/403 等产品错误条目。"""
        app = _build_app()
        schema = app.openapi()
        for path in ("/api/v1/health/live", "/api/v1/health/ready"):
            declared = set(schema["paths"][path]["get"].get("responses", {}))
            assert declared <= {"200", "503"}, (path, declared)

    def test_diagnostics_documents_auth_401(self):
        app = _build_app()
        schema = app.openapi()
        declared = set(
            schema["paths"]["/api/v1/health/diagnostics"]["get"]
            .get("responses", {}))
        assert "401" in declared
