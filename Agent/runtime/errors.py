# -*- coding: utf-8 -*-
"""Harness Runtime 错误通道。

B01 ``HarnessError`` 是 frozen Pydantic 模型（数据契约），不是可抛异常；
本模块提供 ``HarnessRuntimeError`` 作为 runtime 的抛错通道，**携带**
一个 B01 ``HarnessError``（``code`` 仍来自统一 ``ErrorCode``），
不引入第二套错误契约。HTTP/SSE 映射仍由 B06 使用 B01 ``http_status_for``。
"""

from __future__ import annotations

from typing import Any

from Agent.core.contracts import ErrorCode, HarnessError

__all__ = ["HarnessRuntimeError"]


class HarnessRuntimeError(RuntimeError):
    """运行时异常：携带统一的 ``HarnessError`` 数据契约。"""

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
