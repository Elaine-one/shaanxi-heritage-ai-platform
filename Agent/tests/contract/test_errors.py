# -*- coding: utf-8 -*-
"""Harness Error Contract 测试（正式规格 §8 / B01 验收：Error HTTP/SSE mapping unit test）。

SSE 侧映射属 B06 adapter；本文件固化错误码词表与 HTTP 纯函数映射。
"""

import pytest
from pydantic import ValidationError

from Agent.core.contracts import ErrorCode, HarnessError, http_status_for


class TestErrorCodeVocabulary:
    """错误码必须与正式规格 §8 + §8.1/§8.2/§8.3 的 code 逐字一致。

    2026-10-27 起为 25 个：新增 ``RUN_LIMIT_EXCEEDED``（Run 触及执行上限——
    模型步数/工具轮数/墙钟/token 预算/单 Run 交互轮数五类共用）。规格 §8 的
    必需码表已同步；改这里必须同时改规格，否则本守卫判红。
    """

    EXPECTED = {
        "THREAD_NOT_FOUND", "THREAD_FORBIDDEN", "THREAD_BUSY",
        "RUN_NOT_FOUND", "RUN_CANCELLED", "RUN_ALREADY_FINISHED",
        "RUN_LIMIT_EXCEEDED",
        "INTERACTION_NOT_FOUND", "INTERACTION_EXPIRED", "INVALID_RESUME",
        "PLAN_REVISION_NOT_FOUND", "PLAN_REVISION_CONFLICT",
        "TOOL_ERROR", "KNOWLEDGE_DEGRADED", "KNOWLEDGE_RATE_LIMITED", "CHECKPOINT_FAILURE",
        "VALIDATION_ERROR",
        "UNAUTHENTICATED", "CSRF_FAILURE", "AUTH_PROVIDER_UNAVAILABLE",
        "MODEL_PROVIDER_UNAVAILABLE", "MODEL_PROVIDER_REJECTED",
        "PLANNING_DRAFT_NOT_FOUND", "PLANNING_DRAFT_CONFLICT",
        "PLANNING_CAPABILITY_UNAVAILABLE", "RETIREMENT_REFUSED",
        "REPORT_DRAFT_INVALID",
    }

    def test_vocabulary_exact_match(self):
        assert {c.value for c in ErrorCode} == self.EXPECTED

    def test_vocabulary_count(self):
        # 公共问答采用独立的访问上限错误码。
        assert len(ErrorCode) == 27


class TestHarnessErrorModel:
    """错误模型字段与约束。"""

    def test_minimal_error(self):
        err = HarnessError(code=ErrorCode.THREAD_BUSY, message="当前会话正在执行中")
        assert err.retryable is False
        assert err.run_id is None
        assert err.correlation_id is None

    def test_full_correlation_fields(self):
        err = HarnessError(
            code=ErrorCode.TOOL_ERROR,
            message="工具执行失败",
            retryable=True,
            details={"tool": "maps_weather"},
            run_id="0b7f8a2e-1c3d-4e5f-6a7b-8c9d0e1f2a3b",
            correlation_id="call_abc",
        )
        assert err.retryable is True
        assert err.details == {"tool": "maps_weather"}
        assert err.correlation_id == "call_abc"

    def test_empty_message_rejected(self):
        with pytest.raises(ValidationError):
            HarnessError(code=ErrorCode.VALIDATION_ERROR, message="")

    def test_frozen_immutability(self):
        err = HarnessError(code=ErrorCode.RUN_NOT_FOUND, message="run 不存在")
        with pytest.raises(ValidationError):
            err.code = ErrorCode.THREAD_NOT_FOUND

    def test_machine_code_is_stable_string(self):
        """HTTP/SSE 与内部模块都以稳定字符串判定，不得依赖枚举序号。"""
        assert HarnessError(code=ErrorCode.THREAD_FORBIDDEN, message="x").code.value \
            == "THREAD_FORBIDDEN"


class TestHttpStatusMapping:
    """HTTP 映射为纯函数；每个必需错误码必须有映射且无遗漏。"""

    @pytest.mark.parametrize(
        "code,status",
        [
            (ErrorCode.THREAD_NOT_FOUND, 404),
            (ErrorCode.THREAD_FORBIDDEN, 403),
            (ErrorCode.THREAD_BUSY, 409),
            (ErrorCode.RUN_NOT_FOUND, 404),
            (ErrorCode.RUN_CANCELLED, 409),
            (ErrorCode.RUN_ALREADY_FINISHED, 409),
            (ErrorCode.RUN_LIMIT_EXCEEDED, 409),
            (ErrorCode.KNOWLEDGE_RATE_LIMITED, 429),
            (ErrorCode.INTERACTION_NOT_FOUND, 404),
            (ErrorCode.INTERACTION_EXPIRED, 410),
            (ErrorCode.INVALID_RESUME, 409),
            (ErrorCode.PLAN_REVISION_NOT_FOUND, 404),
            (ErrorCode.PLAN_REVISION_CONFLICT, 409),
            (ErrorCode.TOOL_ERROR, 500),
            (ErrorCode.KNOWLEDGE_DEGRADED, 503),
            (ErrorCode.CHECKPOINT_FAILURE, 500),
            (ErrorCode.VALIDATION_ERROR, 422),
            (ErrorCode.UNAUTHENTICATED, 401),
            (ErrorCode.CSRF_FAILURE, 403),
            (ErrorCode.AUTH_PROVIDER_UNAVAILABLE, 503),
            (ErrorCode.RETIREMENT_REFUSED, 409),
        ],
    )
    def test_mapping_table(self, code, status):
        assert http_status_for(code) == status

    def test_all_codes_covered(self):
        """词表全覆盖：新增错误码但未定义映射时，测试立即失败。"""
        for code in ErrorCode:
            assert isinstance(http_status_for(code), int)
