# -*- coding: utf-8 -*-
"""provider ``RuntimeModel`` 的 LangChain ``BaseChatModel`` 适配器（T2A）。

P0-1 已验证的形态：``create_agent`` 的模型节点持有本适配器；语义请求不经
LC 消息——``wrap_model_call`` 把装配好的 :class:`ModelRequest` 放进内核
上下文槽，适配器原样交给 ``rt.model.step``。这样 provider 的全部既有语义
（思考三态、usage 严格校验、输入预留门、流式 fail-closed、ask 拦截、
allowed_tools schema 过滤、系统装配）**原封不动**，且 system 仍由 provider
装配（create_agent 以 ``system_prompt=None`` 运行，P0-8 单一来源）。

响应方向：``ModelResponse`` → ``AIMessage``——LC 消息只承载结构配对
（tool_call_id 关联）与可 checkpoint 的**语义标记**（done/streamed/
continuation/token_usage/终态载荷），``after_model`` 从 checkpoint 里的
AIMessage 重建响应视图（不依赖进程内槽位，崩溃恢复后仍可结算）。

ask 语义：``request_interaction`` → **合成 ``ask_user`` tool_call**（P0-2c
形态）；此时真实 tool_calls 被丢弃——旧图 model_step 的 ask 分支本就优先
于工具分支、同响应的工具调用不执行（语义 1:1，见旧图 966-1010 行）。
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
    """批量题里有非 Mapping 项：丢弃并留 warning（不静默少题）。

    正常不可达（provider 侧 ``normalize_questions`` 已归一化）；留这条是为了
    将来上游变更时能立刻定位，而不是"题数悄悄变少"。
    """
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
            # langchain agenerate 以 gather(return_exceptions=True) 收集结果，
            # 裸 CancelledError 会变成"值"并在其回调路径上炸出
            # AttributeError——取消必须转成类型化错误穿出（门面按
            # RUN_CANCELLED 归一为 CANCELLED 终态，语义与 1.0 等价）。
            raise HarnessRuntimeError.from_error(
                code=ErrorCode.RUN_CANCELLED,
                message="Run 已被取消（cooperative）",
                run_id=kernel.run_id,
            ) from None
        # await 边界 a（旧图语义）：model.step 返回后立即重新检查取消——
        # 一旦取消标记已置位，任何完成态/交互投影都不得继续。
        self._check_cancelled()
        return ChatResult(generations=[ChatGeneration(
            message=response_to_ai_message(response))])


def response_to_ai_message(response: Any) -> AIMessage:
    """``ModelResponse`` → ``AIMessage``（语义标记进 response_metadata）。

    metadata 键（JSON 安全、随 checkpoint 持久化）：``heritage_done`` /
    ``heritage_streamed`` / ``heritage_continuation`` / ``heritage_token_usage``
    / ``finish_reason`` / ``heritage_degraded_error_code``（T2-3 降级标记）；
    ask 语义以合成 ``ask_user`` tool_call 表达。
    """
    # provider 侧参数经 freeze_immutable_value 固化（嵌套 MappingProxyType/
    # tuple）——AIMessage 进 checkpoint 序列化边界前必须深解冻为 JSON 兼容
    # 形态，否则 serde 拒收（真机形态：嵌套 dict 参数的 mappingproxy）。
    from Agent.core.contracts.immutable import unfreeze_json

    tool_calls: list[dict[str, Any]] = []
    if getattr(response, "request_interaction", False):
        # 合成 ask_user 调用；真实 tool_calls 丢弃（旧图 ask 分支优先，
        # 同响应工具调用从不执行）。call id 确定性生成，仅用于 LC 配对。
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
                # T3：批量题目（空列表=单题旧形态）。
                # 非 Mapping 项静默丢弃会让"题数悄悄变少"（对抗审核 P2-2）：
                # provider 侧已归一化、正常不可达，仍留 warning 便于定位。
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
            # T2-3：降级标记随 checkpoint 持久（wrap_model_call 检测→FAILED）。
            **({"heritage_degraded_error_code": str(response.degraded_error_code)}
               if getattr(response, "degraded_error_code", None) else {}),
            **({"heritage_continuation": dict(continuation)}
               if continuation is not None else {}),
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
    }
