# -*- coding: utf-8 -*-
"""v1.0 Harness Error Contract（正式规格 §8 / 目标架构"运行时事件"）。

约束：
- Error 必须具有稳定 machine ``code``、安全 ``message``、``retryable``、
  可选 safe ``details``、``run_id`` 与 correlation ID；
- HTTP 与 SSE 必须映射同一错误的不同表示，不得重新包装任意 exception string；
- 本模块提供纯函数 HTTP 状态映射；SSE 映射属 B06 的 Runtime Event adapter，
  本模块不得 import FastAPI/SSE。

迁移点（B01 不改动旧代码，仅登记）：旧 `Agent/api/error_models.py` 的
``error_response``/``ErrorDetail`` 与本契约重叠，属 P-API-04 的迁移对象，
应在 B06 canonical API 落地时由统一错误映射替代。
"""

from __future__ import annotations

from typing import Any, Final

from pydantic import BaseModel, ConfigDict, Field

from .enums import ErrorCode

__all__ = ["HarnessError", "HarnessRuntimeError", "http_status_for"]


class HarnessError(BaseModel):
    """Harness 统一错误模型（正式规格 §8）。

    ``message`` 必须是面向用户的安全文本；内部异常细节只能放入
    ``details`` 且必须先经脱敏（禁止密码/Token/Cookie/连接串）。
    """

    model_config = ConfigDict(frozen=True)

    code: ErrorCode = Field(description="稳定 machine code（§8 + §8.1 必需码之一）")
    message: str = Field(min_length=1, description="面向用户的安全 human message")
    retryable: bool = Field(
        default=False,
        description="客户端/运行时是否可安全重试",
    )
    details: dict[str, Any] | None = Field(
        default=None,
        description="可选 safe structured detail（禁止敏感信息）",
    )
    run_id: str | None = Field(
        default=None,
        description="关联 run（无 run 上下文的校验类错误可为空）",
    )
    correlation_id: str | None = Field(
        default=None,
        description="跨层关联标识（如 tool_call_id、request id）",
    )


# HTTP 状态映射表：机器码 → HTTP status（纯数据，供传输层 adapter 消费）。
_HTTP_STATUS_MAP: Final[dict[ErrorCode, int]] = {
    ErrorCode.THREAD_NOT_FOUND: 404,
    ErrorCode.THREAD_FORBIDDEN: 403,
    ErrorCode.THREAD_BUSY: 409,
    ErrorCode.RUN_NOT_FOUND: 404,
    ErrorCode.RUN_CANCELLED: 409,
    ErrorCode.RUN_ALREADY_FINISHED: 409,
    # 409 与 RUN_CANCELLED/RUN_ALREADY_FINISHED 同族：Run 未产出可用结果，
    # 调用方不应原样重试（需先调大预算或缩短输入）。
    ErrorCode.RUN_LIMIT_EXCEEDED: 409,
    # 业务缺陷终止（报告工作稿缺口）：不重试，用户改稿后重新生成。
    ErrorCode.REPORT_DRAFT_INVALID: 409,
    ErrorCode.INTERACTION_NOT_FOUND: 404,
    ErrorCode.INTERACTION_EXPIRED: 410,
    ErrorCode.INVALID_RESUME: 409,
    ErrorCode.PLAN_REVISION_NOT_FOUND: 404,
    ErrorCode.PLAN_REVISION_CONFLICT: 409,
    ErrorCode.TOOL_ERROR: 500,
    ErrorCode.KNOWLEDGE_DEGRADED: 503,
    ErrorCode.KNOWLEDGE_RATE_LIMITED: 429,
    ErrorCode.CHECKPOINT_FAILURE: 500,
    ErrorCode.VALIDATION_ERROR: 422,
    ErrorCode.UNAUTHENTICATED: 401,
    ErrorCode.CSRF_FAILURE: 403,
    ErrorCode.AUTH_PROVIDER_UNAVAILABLE: 503,
    ErrorCode.MODEL_PROVIDER_UNAVAILABLE: 503,
    ErrorCode.MODEL_PROVIDER_REJECTED: 502,
    ErrorCode.PLANNING_DRAFT_NOT_FOUND: 404,
    ErrorCode.PLANNING_DRAFT_CONFLICT: 409,
    ErrorCode.PLANNING_CAPABILITY_UNAVAILABLE: 503,
    # 退休拒绝是当前状态/证明不满足，不应原样重试（site_busy 单独标
    # retryable）；拒绝不删除任何记录。
    ErrorCode.RETIREMENT_REFUSED: 409,
}


class HarnessRuntimeError(RuntimeError):
    """运行时异常：携带统一的 ``HarnessError`` 数据契约（B01 契约的抛错通道）。

    位于 core 契约层而非 runtime：domain / infrastructure 的领域校验同样需要
    抛出带稳定 ``code`` 的错误，但不应反向依赖 runtime（依赖倒置）。运行时
    语义不变——``code`` 仍来自统一 ``ErrorCode``，不引入第二套错误契约。
    """

    def __init__(self, error: HarnessError) -> None:
        self.error = error
        super().__init__(error.message)

    @classmethod
    def from_error(
        cls,
        *,
        code: ErrorCode,
        message: str,
        retryable: bool = False,
        details: dict[str, Any] | None = None,
        run_id: str | None = None,
        correlation_id: str | None = None,
    ) -> "HarnessRuntimeError":
        return cls(
            HarnessError(
                code=code,
                message=message,
                retryable=retryable,
                details=details,
                run_id=run_id,
                correlation_id=correlation_id,
            )
        )

    @property
    def code(self) -> ErrorCode:
        return self.error.code

    @property
    def retryable(self) -> bool:
        return self.error.retryable

    @property
    def correlation_id(self) -> str | None:
        return self.error.correlation_id


def http_status_for(code: ErrorCode) -> int:
    """返回错误码对应的 HTTP 状态（纯函数；SSE 映射属 B06）。

    映射设计说明：
    - 404：资源不存在类；403：授权拒绝；409：状态冲突类
      （busy / cancelled / already finished / invalid resume / revision conflict）；
    - 410：interaction 已过期（gone 语义）；
    - 422：请求校验失败；
    - 500：Harness/工具/检查点内部失败；
    - 503：知识后端降级（可重试的依赖不可用语义）；
    - 401/403/503（§8.1 认证扩展）：统一认证失败 / CSRF 校验失败 /
      身份验证上游不可用（retryable）；
    - 503/502（§8.2 模型 provider 扩展）：模型服务不可用（retryable）/
      模型服务拒绝或返回不可解析结果（bad gateway 语义，不可重试）。
    """
    return _HTTP_STATUS_MAP[code]
