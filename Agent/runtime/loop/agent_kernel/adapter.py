# -*- coding: utf-8 -*-
"""在 LangGraph 模型节点中调用 RuntimeModel。

内核提供装配好的 ModelRequest，适配器将结果转换为可写入检查点的
AIMessage。恢复执行时，工具调用、用量及终止标记都从该消息读取。
澄清问题用合成的 ask_user 调用进入交互流程，同批普通调用随该响应丢弃。
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Mapping
from typing import Any, Sequence
from uuid import uuid4

from langchain_core.callbacks import AsyncCallbackManagerForLLMRun, CallbackManagerForLLMRun
from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessage
from langchain_core.outputs import ChatGeneration, ChatResult

from Agent.core.contracts import ErrorCode

from Agent.runtime.errors import HarnessRuntimeError

__all__ = ["ASK_USER_TOOL_NAME", "RuntimeModelChatAdapter"]


#: 合成问答工具名（占位工具在内核中以 fail-closed 拦截，绝无真实执行）。
ASK_USER_TOOL_NAME = "ask_user"

_LOG = logging.getLogger(__name__)


def _warn_dropped_questions(items: Sequence[Any]) -> list[dict[str, Any]]:
    """遇到不符合协议的批量题项时，记录丢弃数量。"""
    kept = [dict(item) for item in items if isinstance(item, Mapping)]
    _LOG.warning(
        "ask_user 批量题存在非对象项，已丢弃（保留 %d/%d 题）",
        len(kept), len(items),
    )
    return kept


class RuntimeModelChatAdapter(BaseChatModel):
    """把既有 provider ``RuntimeModel`` 包成 LC 聊天模型（每 Run 一实例）。"""

    kernel: Any = None  # KernelContext；门面每次 run() 前注入

    @property
    def _llm_type(self) -> str:
        return "runtime-model-adapter"

    def bind_tools(self, tools, **kwargs):  # pragma: no cover - tools=[] 时工厂不调用
        return self.bind(tools=tools, **kwargs)

    def _generate(
        self, messages: Sequence[Any], stop=None,
        run_manager: CallbackManagerForLLMRun | None = None, **kwargs,
    ) -> ChatResult:
        raise NotImplementedError("执行内核只走异步路径（ainvoke）")

    def _check_cancelled(self) -> None:
        rt = self.kernel.rt
        if rt.is_cancelled():
            raise HarnessRuntimeError.from_error(
                code=ErrorCode.RUN_CANCELLED,
                message="Run 已被取消",
                run_id=self.kernel.run_id,
            )

    async def _agenerate(
        self, messages: Sequence[Any], stop=None,
        run_manager: AsyncCallbackManagerForLLMRun | None = None, **kwargs,
    ) -> ChatResult:
        kernel = self.kernel
        if kernel is None or kernel.current_model_request is None:
            # fail-closed：适配器脱离 wrap_model_call 槽位被调用说明内核
            # 装配错误，绝不能拿 LC 消息拼一个降级请求静默执行。
            raise HarnessRuntimeError.from_error(
                code=ErrorCode.CHECKPOINT_FAILURE,
                message="模型适配器缺少内核请求（内核装配错误）",
                run_id=getattr(kernel, "run_id", None) if kernel else None,
            )
        request = kernel.current_model_request
        try:
            response = await kernel.rt.model.step(request)
        except asyncio.CancelledError:
            # 将取消转为 Harness 错误，跨过 LangChain 的异步结果汇总。
            raise HarnessRuntimeError.from_error(
                code=ErrorCode.RUN_CANCELLED,
                message="Run 已被取消（cooperative）",
                run_id=kernel.run_id,
            ) from None
        # 等待模型期间可能收到取消，投影响应前再次检查。
        self._check_cancelled()
        return ChatResult(generations=[ChatGeneration(
            message=response_to_ai_message(response))])


def response_to_ai_message(response: Any) -> AIMessage:
    """``ModelResponse`` → ``AIMessage``（语义标记进 response_metadata）。

    metadata 键（JSON 安全、随 checkpoint 持久化）：``heritage_done`` /
    ``heritage_streamed`` / ``heritage_continuation`` / ``heritage_token_usage``
    / ``finish_reason`` / ``heritage_degraded_error_code``；
    ask 语义以合成 ``ask_user`` tool_call 表达。
    """
    # 检查点序列化前，递归转换冻结的工具参数为 JSON 兼容结构。
    from Agent.core.contracts.immutable import unfreeze_json

    tool_calls: list[dict[str, Any]] = []
    if getattr(response, "request_interaction", False):
        # 合成交互调用仅用于图内关联，等待用户回复后继续。
        tool_calls.append({
            "name": ASK_USER_TOOL_NAME,
            "args": {
                "prompt": getattr(response, "interaction_prompt", None) or "",
                "options": list(getattr(response, "interaction_options", None) or []),
                "allow_free_text": bool(
                    getattr(response, "interaction_allow_free_text", True)),
                "multi_select": bool(
                    getattr(response, "interaction_multi_select", False)),
                "field": getattr(response, "interaction_field", None) or "",
                # 批量题目（空列表 = 单题形态，兼容旧调用方）。
                # 供应方适配器已校验题项，这里再检查以兼容自定义 RuntimeModel。
                "questions": [
                    dict(item) for item in
                    (getattr(response, "interaction_questions", ()) or ())
                    if isinstance(item, Mapping)
                ] if all(isinstance(item, Mapping) for item in
                         (getattr(response, "interaction_questions", ()) or ()))
                else _warn_dropped_questions(
                    getattr(response, "interaction_questions", ()) or ()),
            },
            "id": f"ask_user_{uuid4().hex[:12]}",
        })
    else:
        tool_calls = [
            {"name": call.name,
             "args": unfreeze_json(dict(call.arguments or {})),
             "id": call.tool_call_id}
            for call in (getattr(response, "tool_calls", None) or [])
        ]
    continuation = getattr(response, "continuation", None)
    token_usage = int(getattr(response, "token_usage", 0) or 0)
    claim = getattr(response, "turn_claim", None)
    claim_metadata = (
        {
            "mode": claim.mode,
            "revision_id": claim.revision_id,
            "reason": claim.reason,
            "summary": claim.summary,
        }
        if claim is not None else None
    )
    claim_issue = getattr(response, "turn_claim_issue", None)
    return AIMessage(
        # id 留空：add_messages 自动分配唯一 id（固定 id 会在同通道内互相
        # 覆盖，跨步历史会被折叠成一条）。
        content=str(getattr(response, "content", "") or ""),
        tool_calls=tool_calls,
        response_metadata={
            "finish_reason": str(getattr(response, "finish_reason", "") or ""),
            "heritage_done": bool(getattr(response, "done", False)),
            "heritage_streamed": bool(getattr(response, "streamed", False)),
            "heritage_token_usage": token_usage,
            # ask 语义的唯一权威标记：只有 provider 真实请求（合成调用）才
            # 置位——模型自发幻觉的 ask_user 调用不带此标记，走普通工具
            # 路径被 executor 拒绝，绝不能凭空造出交互现场。
            "heritage_ask": bool(getattr(response, "request_interaction", False)),
            # 保存降级原因，供执行内核判定终态。
            **({"heritage_degraded_error_code": str(response.degraded_error_code)}
               if getattr(response, "degraded_error_code", None) else {}),
            **({"heritage_continuation": dict(continuation)}
               if continuation is not None else {}),
            **({"heritage_turn_claim": claim_metadata}
               if claim_metadata is not None else {}),
            # 声明未被采纳的安全原因：随消息持久化，恢复后内核仍能区分
            # “缺失”与“无效”，不依赖进程内槽位。
            **({"heritage_turn_claim_issue": str(claim_issue)}
               if claim_issue else {}),
        },
    )


def response_view_from_message(message: AIMessage) -> dict[str, Any]:
    """从 checkpoint 里的 AIMessage 重建响应语义视图（after_model 消费）。

    崩溃恢复后 after_model 可能重跑而模型节点不重跑——响应语义必须完全
    来自 checkpoint 的消息本体，不得依赖进程内槽位。
    """
    meta = dict(getattr(message, "response_metadata", None) or {})
    tool_calls = [
        {"name": str(call.get("name") or ""),
         "arguments": dict(call.get("args") or {}),
         "tool_call_id": str(call.get("id") or "")}
        for call in (getattr(message, "tool_calls", None) or [])
    ]
    return {
        "content": str(getattr(message, "content", "") or ""),
        "tool_calls": tool_calls,
        # ask 语义以适配器标记为准（name 扫描会把模型幻觉的 ask_user
        # 调用误判为真问答——见 response_to_ai_message docstring）。
        "request_interaction": bool(meta.get("heritage_ask")),
        "done": bool(meta.get("heritage_done")),
        "streamed": bool(meta.get("heritage_streamed")),
        "continuation": meta.get("heritage_continuation"),
        "token_usage": int(meta.get("heritage_token_usage") or 0),
        "finish_reason": str(meta.get("finish_reason") or ""),
        "turn_claim": meta.get("heritage_turn_claim"),
        "turn_claim_issue": meta.get("heritage_turn_claim_issue"),
    }
