# -*- coding: utf-8 -*-
"""v1.0 Harness Error Contract。

约束：
- Error 必须具有稳定 machine ``code``、安全 ``message``、``retryable``、
  可选 safe ``details``、``run_id`` 与 correlation ID；
- HTTP 与 SSE 必须映射同一错误的不同表示，不得重新包装任意 exception string；
- 本模块提供纯函数 HTTP 状态映射；SSE adapter 位于 ``api_v1``，本模块
  不得 import FastAPI/SSE。
"""

from __future__ import annotations

from typing import Any, Final

from pydantic import BaseModel, ConfigDict, Field

from .enums import ErrorCode

__all__ = ["HarnessError", "HarnessRuntimeError", "StorageDataError", "http_status_for"]


class HarnessError(BaseModel):
    """Harness 统一错误模型。

    ``message`` 必须是面向用户的安全文本；内部异常细节只能放入
    ``details`` 且必须先经脱敏（禁止密码/Token/Cookie/连接串）。
    """

    model_config = ConfigDict(frozen=True)

    code: ErrorCode = Field(description="稳定 machine code（ErrorCode 枚举值之一）")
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
    """运行时异常：携带统一的 ``HarnessError`` 数据契约（统一抛错通道）。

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


class StorageDataError(HarnessRuntimeError):
    """仓储存量行数据反序列化失败（存储数据损坏/旧词表残留）。

    这是**存储数据错误**通道，不是请求校验：payload 恒为 500 ``TOOL_ERROR``
    固定安全文案（见 ``api_v1.errors`` 专属 handler），不得伪装成 422
    ``VALIDATION_ERROR``。列表读取逐行隔离跳过坏行；单行读取按本错误
    整读失败。
    """


def http_status_for(code: ErrorCode) -> int:
    """返回错误码对应的 HTTP 状态（纯函数）。

    映射口径：
    - 404：资源不存在类；403：授权/CSRF 拒绝；409：状态冲突类
      （busy / cancelled / already finished / limit exceeded / invalid resume /
      revision conflict / retirement refused）；
    - 401：统一认证失败；410：interaction 已过期（gone 语义）；
    - 422：请求校验失败；429：知识问答限流；
    - 500：Harness/工具/检查点内部失败；
    - 502：模型 provider 拒绝或返回不可解析结果（不可重试）；
    - 503：依赖不可用（知识降级、身份验证上游、模型服务、规划能力）。
    """
    return _HTTP_STATUS_MAP[code]
