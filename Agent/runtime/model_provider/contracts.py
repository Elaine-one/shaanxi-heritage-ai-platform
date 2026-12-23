# -*- coding: utf-8 -*-
"""模型调用数据模型（递归不可变、JSON 安全）与 canonical 流式协议。

自 ``Agent/runtime/model_provider.py`` 数据模型/流式协议段原样迁移。
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any, AsyncIterator, Callable

from Agent.core.contracts.immutable import freeze_immutable_value, unfreeze_json

from Agent.runtime.model_provider.failures import (
    ModelProviderFailureError,
    ModelProviderFailureKind,
)

__all__ = [
    "ModelCallMessage",
    "ModelToolSpec",
    "ModelCallRequest",
    "ModelToolCall",
    "ModelTokenUsage",
    "ModelInteractionRequest",
    "ModelCallResult",
    "ModelStreamTextDelta",
    "ModelStreamThinkingDelta",
    "ModelStreamToolCall",
    "ModelStreamDone",
    "validate_model_call_result",
    "accumulate_stream_events",
]


# ── 数据模型（递归不可变、JSON 安全） ───────────────────────────────────


@dataclass(frozen=True)
class ModelCallMessage:
    """进入 provider 的一条消息（role 词表：system/user/assistant/tool）。

    ``role="tool"`` 时 ``tool_call_id`` 必填（工具结果按
    ``tool_call_id`` 关联回填）；``content`` 是已渲染的安全文本；
    ``role="assistant"`` 时 ``tool_calls`` 携带完整、不可变的
    :class:`ModelToolCall` 序列。适配层只接受与 tool result 同轮、按
    ``tool_call_id`` 精确匹配的调用信封；不得以占位 arguments 伪造历史。
    """

    role: str
    content: str
    tool_call_id: str | None = None
    tool_name: str | None = None
    tool_calls: tuple[ModelToolCall, ...] = ()
    reasoning_content: str | None = field(default=None, repr=False)


@dataclass(frozen=True)
class ModelToolSpec:
    """暴露给模型的工具契约（来自 :class:`ToolDescriptor`，无新增字段）。"""

    name: str
    description: str
    input_schema: Mapping[str, Any]

    def __post_init__(self) -> None:
        object.__setattr__(
            self, "input_schema", freeze_immutable_value(self.input_schema)
        )


@dataclass(frozen=True)
class ModelCallRequest:
    """一次模型调用的 canonical 请求（provider 前已完成全部授权校验）。

    ``run_id``/``thread_id`` 是最小 correlation 标识（canonical ID 形态，
    由 Harness 生成）；除此之外不携带任何 actor/HTTP/会话信息。
    """

    messages: tuple[ModelCallMessage, ...]
    tools: tuple[ModelToolSpec, ...]
    run_id: str
    thread_id: str
    max_output_tokens: int | None = None


@dataclass(frozen=True)
class ModelToolCall:
    """provider 返回的一次类型化工具调用（进入既有 ToolExecutor）。"""

    tool_call_id: str
    name: str
    arguments: Mapping[str, Any]

    def __post_init__(self) -> None:
        object.__setattr__(
            self, "arguments", freeze_immutable_value(self.arguments)
        )


@dataclass(frozen=True)
class ModelTokenUsage:
    """provider 用量聚合（非负整数；缺失时整个对象为 ``None``）。

    缓存用量只读取供应方明确报告的值。None 表示未报告，与零命中区分。"""

    prompt_tokens: int
    completion_tokens: int
    total_tokens: int
    cached_tokens: int | None = None
    #: 输出中的推理 token（provider 上报时记录；completion_tokens 的子集）。
    reasoning_tokens: int | None = None


@dataclass(frozen=True)
class ModelInteractionRequest:
    """provider 层的结构化 interaction 请求。

    由 transport 层拦截模型的 ``ask_user`` 工具调用产出
    （模型请求交互的唯一入口）；``multi_select``/``allow_free_text``
    为前端呈现元数据（多选编码约定：答案以「、」拼接，见提示词护栏）。"""

    prompt: str
    options: tuple[str, ...] = ()
    multi_select: bool = False
    allow_free_text: bool = True
    # 本问题对应的规划字段名（模型自报，可选）。本层只做字符串
    # 透传、不做词表校验——字段合法性、答案到受控值的映射由 api_v1/domain
    # 在写入草稿时收口（runtime 不依赖 domain）。
    field: str = ""
    # 多问题批量：questions[]（空 = 单题旧形态）。每项为
    # {id, prompt, options, multi_select, allow_free_text, field}。
    questions: tuple[dict[str, Any], ...] = ()


@dataclass(frozen=True)
class ModelCallResult:
    """一次模型调用的结构化结果（校验后进入 RuntimeModel 适配层）。"""

    content: str = ""
    tool_calls: tuple[ModelToolCall, ...] = ()
    usage: ModelTokenUsage | None = None
    finish_reason: str | None = None
    interaction: ModelInteractionRequest | None = None
    reasoning_content: str | None = field(default=None, repr=False)


# ── 流式协议（canonical 侧规范化事件） ──────────────────────────────────


@dataclass(frozen=True)
class ModelStreamTextDelta:
    """一段增量文本（provider 产出；canonical event_id 与其无关）。"""

    text: str


@dataclass(frozen=True)
class ModelStreamThinkingDelta:
    """一段思考通道增量（provider 思考字段的原生流式输出）。

    来源是 provider 思考通道（如千问/方舟 ``reasoning_content``、DeepSeek
    官方 ``thinking`` 输出）——过程/回答的分离由 provider 原生承载，服务端
    不做归属推断。聚合语义与 TextDelta 同型（拼接 == 聚合 == 持久化思考
    正文），**不计入** :class:`ModelCallResult` 的 ``content``（回答正文只含
    content 通道）。
    """

    text: str


@dataclass(frozen=True)
class ModelStreamToolCall:
    """一次完整工具调用（在流结束、参数聚合完成后发出）。"""

    tool_call_id: str
    name: str
    arguments: Mapping[str, Any]

    def __post_init__(self) -> None:
        object.__setattr__(
            self, "arguments", freeze_immutable_value(self.arguments)
        )


@dataclass(frozen=True)
class ModelStreamDone:
    """流终止事件：usage/finish_reason 随最后一个事件给出。"""

    usage: ModelTokenUsage | None = None
    finish_reason: str | None = None


def validate_model_call_result(result: ModelCallResult) -> None:
    """校验 provider 结果结构（非法即抛对应类别的失败，不做静默修复）。

    - ``content`` 必须是 ``str``；
    - 每个工具调用必须带非空 ``tool_call_id``/``name``、dict 型且 JSON 可
      序列化的 ``arguments``、Run 内唯一 id（重复 id 无法关联）；
    - usage（若给出）必须全部是非负 int；
    - 未知额外字段在规范化层已被丢弃（数据类无 extra 字段），此处防御
      字段类型本身。
    """
    if not isinstance(result, ModelCallResult):
        raise ModelProviderFailureError(
            ModelProviderFailureKind.MALFORMED_RESPONSE
        )
    if not isinstance(result.content, str):
        raise ModelProviderFailureError(
            ModelProviderFailureKind.MALFORMED_RESPONSE
        )
    seen_ids: set[str] = set()
    for call in result.tool_calls:
        if not isinstance(call, ModelToolCall):
            raise ModelProviderFailureError(
                ModelProviderFailureKind.TOOL_CALL_INVALID
            )
        if not call.tool_call_id or not isinstance(call.tool_call_id, str):
            raise ModelProviderFailureError(
                ModelProviderFailureKind.TOOL_CALL_INVALID
            )
        if not call.name or not isinstance(call.name, str):
            raise ModelProviderFailureError(
                ModelProviderFailureKind.TOOL_CALL_INVALID
            )
        if not isinstance(call.arguments, Mapping):
            raise ModelProviderFailureError(
                ModelProviderFailureKind.TOOL_CALL_INVALID
            )
        try:
            # ``ModelToolCall`` 构造期已把 arguments 冻结（顶层
            # mappingproxy），可序列化校验须与请求侧 ``build_chat_payload``
            # 同一处理：直接 ``unfreeze_json`` 把冻结值递归转回 JSON 兼容
            # 表示。不可先 ``dict()`` 浅转换——顶层变普通 dict 后
            # ``unfreeze_json`` 不再递归，嵌套冻结值会把合法参数误判为
            # 非法工具调用。
            json.dumps(
                unfreeze_json(call.arguments), ensure_ascii=False
            )
        except (TypeError, ValueError) as exc:
            raise ModelProviderFailureError(
                ModelProviderFailureKind.TOOL_CALL_INVALID
            ) from exc
        if call.tool_call_id in seen_ids:
            raise ModelProviderFailureError(
                ModelProviderFailureKind.TOOL_CALL_INVALID
            )
        seen_ids.add(call.tool_call_id)
    if result.usage is not None:
        usage = result.usage
        for value in (
            usage.prompt_tokens, usage.completion_tokens, usage.total_tokens
        ):
            if not isinstance(value, int) or isinstance(value, bool) or value < 0:
                raise ModelProviderFailureError(
                    ModelProviderFailureKind.USAGE_INVALID
                )


async def accumulate_stream_events(
    events: AsyncIterator[Any],
    *,
    on_text_delta: Callable[[str], None] | None = None,
    on_thinking_delta: Callable[[str], None] | None = None,
) -> ModelCallResult:
    """把规范化流事件聚合为一个 :class:`ModelCallResult`。

    - 文本增量按到达顺序拼接；
    - ``on_text_delta``在每段文本增量到达时被同步调用（无
      观察者时为零开销路径）；聚合语义与回调存在与否无关；
    - 工具调用必须在 ``done`` 之前完整给出（经 ``validate_model_call_result``
      同一校验）；
    - 流必须以**恰好一个** ``ModelStreamDone`` 结束——提前终止、零事件、
      ``done`` 之后再有任何事件均判为 ``MALFORMED_RESPONSE``；
    - ``usage``/``finish_reason`` 以 ``done`` 事件携带值为准。
    """
    content_parts: list[str] = []
    reasoning_parts: list[str] = []
    tool_calls: list[ModelToolCall] = []
    usage: ModelTokenUsage | None = None
    finish_reason: str | None = None
    finished = False
    count = 0
    async for event in events:
        count += 1
        if finished:
            raise ModelProviderFailureError(
                ModelProviderFailureKind.MALFORMED_RESPONSE
            )
        if isinstance(event, ModelStreamThinkingDelta):
            # 思考增量只走观察回调，不进 content 聚合（回答正文不含思考）。
            if on_thinking_delta is not None:
                on_thinking_delta(event.text)
            reasoning_parts.append(event.text)
        elif isinstance(event, ModelStreamTextDelta):
            content_parts.append(event.text)
            if on_text_delta is not None:
                on_text_delta(event.text)
        elif isinstance(event, ModelStreamToolCall):
            tool_calls.append(ModelToolCall(
                tool_call_id=event.tool_call_id,
                name=event.name,
                arguments=dict(event.arguments),
            ))
        elif isinstance(event, ModelStreamDone):
            finished = True
            usage = event.usage
            finish_reason = event.finish_reason
        else:
            raise ModelProviderFailureError(
                ModelProviderFailureKind.MALFORMED_RESPONSE
            )
    if not finished or count == 0:
        raise ModelProviderFailureError(
            ModelProviderFailureKind.MALFORMED_RESPONSE
        )
    result = ModelCallResult(
        content="".join(content_parts),
        tool_calls=tuple(tool_calls),
        usage=usage,
        finish_reason=finish_reason,
        reasoning_content="".join(reasoning_parts) if reasoning_parts else None,
    )
    validate_model_call_result(result)
    return result
