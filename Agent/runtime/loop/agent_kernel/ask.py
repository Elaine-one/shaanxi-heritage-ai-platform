# -*- coding: utf-8 -*-
"""ask_user 合成调用的挂起/恢复拦截（P0-2c 形态 + 六条件 3/4/6）。

- 挂起：``wrap_tool_call`` 对合成 ``ask_user`` 调用直接 ``interrupt``——
  本钩子**零副作用**（interrupt 之前不执行任何写操作；交互事件与状态
  落账在 after_model 的 ask 分支完成，该钩子节点在 resume 时不重跑，
  P0-2 实测），满足六条件 6「interrupt 前零副作用」。
- 恢复：``interrupt`` 返回用户答案 → 以 ToolMessage 回填（LC 配对）；
  答案的**权威消费**在下一个模型前钩子（读 ``ctx.resume_answer``），
  与迁移现场同一入口。
- fail-closed（六条件 4）：``ask_user`` 到达时 state 无交互现场 → 抛
  ``CHECKPOINT_FAILURE``（绝不静默完成）；本中间件是 ask_user 的唯一
  合法处理者，工具委托中间件再见到它即装配错误。
"""

from __future__ import annotations

import json

from typing import Mapping

from langchain.agents.middleware import AgentMiddleware
from langchain_core.messages import ToolMessage
from langgraph.types import interrupt

from Agent.core.contracts import ErrorCode

from Agent.runtime.errors import HarnessRuntimeError
from ..support import _answer_text
from .adapter import ASK_USER_TOOL_NAME

__all__ = ["AskInterceptMiddleware", "invalid_ask_result"]


def invalid_ask_result() -> dict:
    """模型直调 ask_user 参数不合法时的可纠正结果（单一文案源）。

    批计划直接执行工具时不经过 ``AskInterceptMiddleware``；若不在此处
    复用同一文案，模型会收到 executor 的“工具不存在”，从而误判提问能力
    不可用（真机 2026-10-31 复现）。"""
    return {
        "ok": False,
        "error": "这次提问没有建立：参数未通过校验（提问卡能力正常）",
        "next_step": (
            "请二选一：单题用 question（字符串）；"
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
            # **模型自主调用的 ask_user**（provider 未识别为合法交互，通常是
            # 参数不合法）：不得让整个 Run 失败（真机 2026-10-31：模型想一次
            # 问 4 题但参数字段不合规 → 用户看到"未能恢复执行现场"）。
            # 以工具错误返回，让模型按指引修正后重试；livelock 由既有工具
            # 失败计数 + 循环检测兜底。
            # 文案必须点明"能力可用、只是本次参数没通过"：否则模型会推断
            # "提问卡不可用"，退化成在正文里列问题（真机 2026-10-31 复现）。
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
