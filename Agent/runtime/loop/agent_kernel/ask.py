# -*- coding: utf-8 -*-
"""在工具分发前挂起结构化提问。

挂起节点可能重放，因此交互事件和状态由上游模型步骤写入。这里仅用
interrupt 取得答案并补齐工具消息，下一次模型调用前再消费答案。
合成调用缺少交互状态说明检查点不完整，不能当成一次成功回答。
"""

from __future__ import annotations

import json

from typing import Mapping

from langchain.agents.middleware import AgentMiddleware
from langchain_core.messages import ToolMessage
from langgraph.types import interrupt

from Agent.core.contracts import ErrorCode

from Agent.core.contracts import HarnessRuntimeError
from ..support import _answer_text
from .adapter import ASK_USER_TOOL_NAME

__all__ = ["AskInterceptMiddleware", "invalid_ask_result"]


def invalid_ask_result() -> dict:
    """ask_user 未建立交互时的可纠正结果（单一文案源）。

    覆盖两种可自纠原因：参数未通过校验，或同一响应与其他工具混合调用。
    批计划直接执行工具时不经过 ``AskInterceptMiddleware``；若不在此处
    复用同一文案，模型会收到 executor 的“工具不存在”，从而误判提问能力
    不可用。"""
    return {
        "ok": False,
        "error": ("这次提问没有建立：ask_user 必须单独调用"
                  "（同一响应不要同时调用其它工具），且参数需通过校验"
                  "（提问卡能力正常）"),
        "next_step": (
            "请在下一轮只调用 ask_user 一个工具："
            "单题用 question（字符串）；"
            "一次问多个条件用 questions 数组，每项至少含 "
            "id（本批唯一）与 prompt；options 为字符串数组"
            "（最多 6 个），field 可选；**一批最多 4 题**，"
            "条件更多就分两次问。不要同时给 question "
            "和 questions。修正后立刻重试，不要在正文里列问题。"),
    }


class AskInterceptMiddleware(AgentMiddleware):
    """ask_user 挂起/恢复（必须排在工具委托中间件之前）。"""

    name = "ask_intercept"

    async def awrap_tool_call(self, request, handler):
        call = request.tool_call
        if str(call.get("name") or "") != ASK_USER_TOOL_NAME:
            return await handler(request)  # 非问答调用 → 链上下一中间件
        state = request.state
        ctx = request.runtime.context
        payload = state.get("interaction")
        if not isinstance(payload, Mapping):
            call_id = str(call.get("id") or "")
            # 合成调用（adapter 生成 id 前缀 ``ask_user_``）却没有现场 =
            # 真·内核装配错误 → fail-closed。
            if call_id.startswith("ask_user_"):
                raise HarnessRuntimeError.from_error(
                    code=ErrorCode.CHECKPOINT_FAILURE,
                    message="ask_user 调用缺少交互现场（内核装配错误）",
                    run_id=ctx.run_id,
                )
            # 将参数错误交还模型修正，避免被误判为能力缺失。重复失败由循环检测限制。
            return ToolMessage(
                content=json.dumps(invalid_ask_result(), ensure_ascii=False),
                tool_call_id=call_id,
                name=ASK_USER_TOOL_NAME,
            )
        # 唯一副作用是 interrupt 本身；resume 时本钩子重跑，interrupt 直接
        # 返回答案（答案经由门面注入的 ctx.resume_answer 被模型前钩子消费）。
        answer = interrupt(dict(payload))
        return ToolMessage(
            content=_answer_text(answer),
            tool_call_id=str(call.get("id") or ""),
            name=ASK_USER_TOOL_NAME,
        )
