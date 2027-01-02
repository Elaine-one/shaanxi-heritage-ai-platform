# -*- coding: utf-8 -*-
"""Harness Runtime 错误通道（垫片）。

``HarnessRuntimeError`` 已下沉至 ``Agent.core.contracts.errors``：domain 与
infrastructure 的领域校验同样要抛出带稳定 ``code`` 的错误，但不应反向依赖
runtime（依赖倒置）。本模块保留为再导出垫片，使既有两种导入形式
（``from Agent.runtime import HarnessRuntimeError`` /
``from Agent.runtime.execution.errors import HarnessRuntimeError``）继续可用。

新代码请直接从 ``Agent.core.contracts`` 导入。
"""

from __future__ import annotations

import logging

from Agent.core.contracts import ErrorCode
from Agent.core.contracts.errors import HarnessRuntimeError

__all__ = ["HarnessRuntimeError", "RUN_DEADLINE_MESSAGE", "wall_clock_deadline_error", "run_failure"]

RUN_DEADLINE_MESSAGE = "本轮执行时间已到，尚未完成"


def run_failure(exc: Exception, run_id: str) -> HarnessRuntimeError:
    """只有契约错误允许携带面向用户的消息，原始异常仅记录类型。"""
    if isinstance(exc, HarnessRuntimeError):
        return exc
    logging.getLogger(__name__).error("Run execution failed run=%s type=%s", run_id, type(exc).__name__)
    return HarnessRuntimeError.from_error(
        code=ErrorCode.TOOL_ERROR, message="本轮执行异常中止，请检查已保存的结果后重试。", run_id=run_id)


def wall_clock_deadline_error() -> HarnessRuntimeError:
    """Run / 任务墙钟截止点到期（与供应方故障、用户取消区分）。"""
    return HarnessRuntimeError.from_error(
        code=ErrorCode.RUN_LIMIT_EXCEEDED,
        message=RUN_DEADLINE_MESSAGE,
        details={"reason": "wall_clock_deadline"},
    )
