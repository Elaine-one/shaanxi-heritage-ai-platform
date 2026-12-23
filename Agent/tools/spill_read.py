# -*- coding: utf-8 -*-
"""``read_spill`` 读回工具：按 locator 读取本 Run 落盘的工具结果。

owner 封闭：``thread_id``/``run_id``/``actor_user_id`` 由执行上下文注入
（``_INJECTABLE_PARAMS``），模型只能读回**当前 Run** 自己触发的落盘内容；
locator 形态（64 位 hex）服务端校验，路径穿越不可能（目录布局
``<root>/<thread_id>/<run_id>/<locator>.txt``，locator 只进文件名段）。

fail-closed 分级：形态非法 → ``VALIDATION_ERROR``（模型参数错误契约）；
形态合法但内容不存在/已清理 → 结构化 not-found 结果（退休/删除后合法状态，
模型应停止引用而不是重试）。
"""

from __future__ import annotations

from typing import Callable

from Agent.core.contracts import ErrorCode, ToolDescriptor
from Agent.core.contracts import HarnessRuntimeError
from Agent.runtime.tooling.tools import AsyncTool

__all__ = ["build_read_spill_descriptor", "build_read_spill_tool"]

SPILL_READ_TOOL = "read_spill"


def build_read_spill_descriptor() -> ToolDescriptor:
    return ToolDescriptor(
        name=SPILL_READ_TOOL,
        description=(
            "读取本 Run 已落盘的工具结果全文（工具结果超长时模型只见预览与 "
            "locator；用结果预览里的 locator 原样传入读取完整内容）。"
            "locator 是 64 位十六进制字符串。"
        ),
        input_schema={"type": "object", "properties": {
            "locator": {"type": "string", "minLength": 64, "maxLength": 64,
                        "pattern": "^[0-9a-f]{64}$"},
        }, "required": ["locator"], "additionalProperties": False},
        timeout_seconds=10, idempotent=True, finalization=True,
        recovery_safe=True,
    )


def build_read_spill_tool(store_resolver: Callable) -> AsyncTool:
    """``store_resolver()`` 返回组合根装配的 :class:`SpillStore`（惰性）。"""

    async def read_spill(locator: str, *, actor_user_id=None, thread_id=None,
                         run_id=None):
        from Agent.runtime.checkpointing.spill_store import is_valid_locator

        if not actor_user_id or not thread_id or not run_id:
            raise HarnessRuntimeError.from_error(
                code=ErrorCode.VALIDATION_ERROR,
                message="缺少可信的会话执行上下文")
        if not is_valid_locator(locator):
            raise HarnessRuntimeError.from_error(
                code=ErrorCode.VALIDATION_ERROR,
                message="locator 形态非法（须为 64 位十六进制）")
        store = store_resolver()
        if store is None:
            raise HarnessRuntimeError.from_error(
                code=ErrorCode.VALIDATION_ERROR,
                message="落盘外置未装配，无内容可读")
        content = store.read(thread_id=thread_id, run_id=run_id, locator=locator)
        if content is None:
            # 合法 locator 但内容不存在：退休/删除后的合法状态，不作为错误。
            return {"found": False, "locator": locator,
                    "note": "内容不存在或已随 Run 清理；请基于已有结果继续。"}
        return {"found": True, "locator": locator, "content": content}

    return AsyncTool(build_read_spill_descriptor(), read_spill)
