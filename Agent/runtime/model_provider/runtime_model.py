# -*- coding: utf-8 -*-
"""RuntimeModel 生产适配（请求组装、重试/降级、结果收窄）。"""

from __future__ import annotations

import asyncio
import json
import logging
import math
import time
from collections.abc import AsyncIterator, Mapping
from dataclasses import replace
from typing import Any, Callable

from Agent.core.contracts import (
    ContextOutput,
    ContextSource,
    ErrorCode,
    HarnessRuntimeError,
    ToolCatalog,
    ToolDescriptor,
)
from Agent.runtime.execution.errors import wall_clock_deadline_error
# 保持顶层导入原样：本模块需要 loop 包的叶子模块 model_history；loop 的
# 对 model_provider 侧依赖保持惰性（见 loop/loop.py），首导入不成环。
from Agent.runtime.loop.model_history import decode_history_messages
from Agent.runtime.models.model import (
    ModelRequest,
    ModelResponse,
    ToolCallRequest,
)
from Agent.runtime.models.model_accounting import AttemptAccounting
from Agent.runtime.models.model_capabilities import ModelCapabilities
from Agent.runtime.models.token_estimation import estimate_wire_tokens  # 单一实现，本模块再导出
from Agent.runtime.tooling.tools import ToolResult

from Agent.runtime.model_provider.cancellation import (
    _raise_if_cancelled,
    _throttled_cancel_check,
    await_cancellable,
    iter_cancellable,
    sleep_cancellable,
)
from Agent.runtime.model_provider.contracts import (
    ModelCallMessage,
    ModelCallRequest,
    ModelCallResult,
    ModelInteractionRequest,
    ModelToolCall,
    ModelToolSpec,
    accumulate_stream_events,
)
from Agent.runtime.model_provider.failures import (
    _FALLBACK_ELIGIBLE_KINDS,
    ModelProviderFailureError,
    ModelProviderFailureKind,
)
from Agent.runtime.model_provider.protocols import ModelProvider
from Agent.runtime.model_provider.input_observation import ObservedAttempts, emit_input_observation
from Agent.runtime.model_provider.transport_openai import serialize_chat_payload

__all__ = [
    "ASK_USER_TOOL_NAME",
    "ProviderRuntimeModel",
]

_LOG = logging.getLogger(__name__)
# 供应商有时将内部调用信封作为 stop 正文送出。只识别首个非空位置，
# 不从不可信文本恢复调用，也不拦截正文中的协议示例。
_RAW_CALL_PREFIX = "<｜｜DSML｜｜ calls>"

# ── RuntimeModel 生产适配 ───────────────────────────────────────────────

_CONTEXT_INVALID_MESSAGE = "模型输入上下文非法，运行已安全终止"
# 模型侧澄清提问工具（transport 层拦截，永不进入 tool_step）。
# 公开常量：工具描述符（tools/agent_tools.py）与拦截逻辑共用同一名字真相源。
ASK_USER_TOOL_NAME = "ask_user"

# 用户历史数据的来源决定消息角色。即使旧投影带有提示词标记，也不能将
# 用户原话提升为系统指令。
_USER_DATA_SOURCES = frozenset({
    ContextSource.TRANSCRIPT_WINDOW.value, ContextSource.USER_MEMORY.value,
    ContextSource.PLAN_REFERENCE.value,
})
_ASK_USER_TOOL_NAME = ASK_USER_TOOL_NAME
_ASK_USER_MAX_OPTIONS = 6
_TOOL_RESULT_INVALID_MESSAGE = "模型工具回填结果非法，运行已安全终止"
_TOOL_HISTORY_INVALID_MESSAGE = "模型工具调用历史非法，运行已安全终止"
_TOOL_SPEC_INVALID_MESSAGE = "模型工具契约非法，运行已安全终止"


class ProviderRuntimeModel:
    """:class:`Agent.runtime.models.model.RuntimeModel` 的生产适配实现。

    职责与不变量：

    - 仅接受 :class:`ContextOutput` 作为 ``ModelRequest.context``（其他
      对象一律 fail-closed）——授权 context 边界在进入 provider 前保持；
    - ``pending_tool_results`` 仅接受 :class:`ToolResult`，按 ``tool_call_id``
      回填为 tool 消息（不引入 ``pending_tool_calls``/内容匹配）；
    - 暴露给模型的工具 schema 仅来自注入的 :class:`ToolCatalog`，并按
      ``ModelRequest.allowed_tools`` 名称过滤（权限由上游决定；
      本类只做"已过滤集合 → schema 列表"的投影）；
    - 重试/backoff 在 :meth:`step` 统一控制（仅 retryable 类别；
      ``CancelledError`` 原样穿透，不重试取消）；单次调用超时由 transport
      client 承担；Run 级限制仍由 ``ControlledLoop`` 执行；
    - ``use_streaming=True`` 时经 ``provider.stream`` + 流聚合产出等价
      ``ModelResponse``（流式协议的可测试适配；默认关闭）；
    - provider 成功结果不写任何成功语义之外的状态——失败一律抛
      :class:`ModelProviderFailureError`，由 loop 既有唯一终结路径收敛，
      不产生虚假 assistant 正常完成 Transcript。
    """

    def __init__(
        self,
        provider: ModelProvider,
        *,
        tool_catalog: ToolCatalog | None = None,
        max_retries: int = 0,
        retry_backoff_seconds: float = 1.0,
        retry_max_delay_seconds: float = 8.0,
        retry_jitter: bool = True,
        rate_limiter=None,
        use_streaming: bool = False,
        context_window_tokens: int | None = None,
        fallback_model: "ProviderRuntimeModel | None" = None,
        breaker=None,
        static_prompt_reminder: bool = True,
        max_questions_per_batch: int = 4,
        capabilities: ModelCapabilities | None = None,
        observe_model_input: bool = False,
        fallback_route: bool = False,
    ) -> None:
        if max_retries < 0:
            raise ValueError("max_retries 不得为负数")
        if retry_backoff_seconds <= 0:
            raise ValueError("retry_backoff_seconds 必须为正数")
        self._provider = provider
        self._observe_model_input = observe_model_input
        self._fallback_route = fallback_route
        self._tool_catalog = tool_catalog
        self._max_retries = max_retries
        self._retry_backoff_seconds = retry_backoff_seconds
        self._retry_max_delay_seconds = retry_max_delay_seconds
        self._retry_jitter = retry_jitter
        # 可选模型级限流（None=不限流）。装配层决定是否注入；
        # 单进程令牌桶，语义对齐 langchain InMemoryRateLimiter。
        self._rate_limiter = rate_limiter
        self._use_streaming = use_streaming
        self._context_window_tokens = context_window_tokens
        # 模型能力（输出预算换算/推理预留）；直接构造的测试替身缺省
        # reserve=0，保持“传入值即 provider 输出上限”的既有语义。
        self._capabilities = capabilities or ModelCapabilities(
            context_window_tokens=context_window_tokens)
        # 次模型与熔断器（None=不启用）。次模型自身不带 fallback/
        # breaker（不级联）；熔断器只统计可降级类别。
        self._fallback_model = fallback_model
        self._breaker = breaker
        # 静态提示 + reminder 分轨（AGENT_STATIC_PROMPT_REMINDER，
        # 默认开；关=退回单 system 消息的既有形态）。
        self._static_prompt_reminder = static_prompt_reminder
        # 每批提问上限由装配层注入，与内核使用同一 limits 值。
        self._max_questions_per_batch = max_questions_per_batch

    @property
    def capabilities(self) -> ModelCapabilities:
        """模型能力（输出预算/推理预留/窗口/请求超时）。"""
        return self._capabilities

    def provider_output_tokens(self, content_tokens: int) -> int:
        """业务可见内容预算 → provider 输出上限（含推理预留）。"""
        return self._capabilities.provider_output_tokens(content_tokens)

    # ── 请求组装 ────────────────────────────────────────────────────────

    @staticmethod
    def _section_source(section) -> str:
        """段来源的归一化值（兼容枚举成员与反序列化后的纯字符串）。

        ``ContextSource`` 是 ``str`` 枚举：内存中的段携带枚举成员，而
        checkpoint/JSON 往返后是纯字符串；直接 ``str(member)`` 会得到
        ``ContextSource.X`` 而非值，导致按值比较永远不命中。
        """
        source = section.get("source")
        if isinstance(source, ContextSource):
            return source.value
        return str(source or "")

    @staticmethod
    def _system_section_texts(
        context: ContextOutput, *, exclude_prompt_kinds: set[str] | None = None,
    ) -> list[str]:
        """系统消息可用的段落文本（不含 USER_INPUT 与历史会话数据段）。

        ``USER_INPUT`` 段是装配期的可审计投影，真正发送时已由下方第一条
        user 消息承载；再并入 system 会在每次模型调用里重复一份当前输入
        （上限 2000 token，30 步 Run 最坏约 6 万 token 纯浪费）。
        历史原文、摘要和长期偏好由 :meth:`_user_data_messages` 作为数据发送。
        """
        excluded = exclude_prompt_kinds or set()
        texts: list[str] = []
        for section in context.sections:
            provenance = section.get("provenance", {})
            if provenance.get("prompt_kind") in excluded:
                continue
            if provenance.get("kind") == "input":
                continue
            source = ProviderRuntimeModel._section_source(section)
            if source == ContextSource.USER_INPUT.value or source in _USER_DATA_SOURCES:
                continue
            text = str(section.get("text") or "")
            if text.strip():
                texts.append(text)
        return texts

    @staticmethod
    def _user_data_messages(context: ContextOutput) -> list[ModelCallMessage]:
        """历史和跨行程偏好使用 user 角色，顺序在本次用户输入之前。"""
        return [
            ModelCallMessage(role="user", content=str(section.get("text") or ""))
            for section in context.sections
            if ProviderRuntimeModel._section_source(section) in _USER_DATA_SOURCES
            and str(section.get("text") or "").strip()
        ]

    @staticmethod
    def _split_system_messages(context: ContextOutput) -> list[ModelCallMessage]:
        """静态提示分轨：system_core 段为第一条 system 消息（逐字节
        稳定——provider 前缀缓存的计费基础），dynamic_reminder 段
        各成一条、稳定次序紧随其后；其余段并入末条 system 消息（与既有
        ordered_text 语义一致的动态尾部；历史会话数据段除外——见
        :meth:`_user_data_messages`）。任一形态缺失时回退单消息。"""
        instructions = [s for s in context.sections
                        if ProviderRuntimeModel._section_source(s)
                        == ContextSource.SYSTEM_INSTRUCTION.value]
        core_texts = [str(section.get("text") or "") for section in instructions
                      if section.get("provenance", {}).get("prompt_kind") == "system_core"]
        reminder_texts = [str(section.get("text") or "") for section in instructions
                          if section.get("provenance", {}).get("prompt_kind") == "dynamic_reminder"]
        if not core_texts:
            # 无静态核标记（旧装配/非规划入口）：退回单消息形态。
            text = "\n".join(ProviderRuntimeModel._system_section_texts(context))
            return [ModelCallMessage(role="system", content=text)] if text.strip() else []
        messages = [ModelCallMessage(role="system", content="\n".join(core_texts))]
        messages.extend(ModelCallMessage(role="system", content=text)
                        for text in reminder_texts if text.strip())
        rest_texts = ProviderRuntimeModel._system_section_texts(
            context, exclude_prompt_kinds={"system_core", "dynamic_reminder"})
        rest = "\n".join(rest_texts)
        if rest.strip():
            messages.append(ModelCallMessage(role="system", content=rest))
        return messages

    def _build_call_request(self, request: ModelRequest) -> ModelCallRequest:
        messages: list[ModelCallMessage] = []
        context = request.context
        if context is not None:
            if not isinstance(context, ContextOutput):
                raise HarnessRuntimeError.from_error(
                    code=ErrorCode.VALIDATION_ERROR,
                    message=_CONTEXT_INVALID_MESSAGE,
                )
            if self._static_prompt_reminder:
                messages.extend(self._split_system_messages(context))
            else:
                # 旧单 system 形态同样不得重复 USER_INPUT（由 user 消息承载），
                # 也不得并入历史会话数据段（见 _user_data_messages）。
                system_text = "\n".join(self._system_section_texts(context))
                if system_text.strip():
                    messages.append(
                        ModelCallMessage(role="system", content=system_text)
                    )
            # 历史会话数据在 system 指令之后、当前用户输入之前以 user 角色
            # 进入；system 消息里不再出现任何历史正文。
            messages.extend(self._user_data_messages(context))
        # 第一条用户消息：多轮时取**原始输入**（``user_input`` 已被 resume
        # 答案改写，不能再用它当首条）；单轮或直接调用时回退到 ``user_input``。
        first_user = request.initial_user_input or request.user_input
        if str(first_user).strip():
            messages.append(
                ModelCallMessage(role="user", content=str(first_user))
            )
        if request.model_history is not None:
            # 新格式是完整、有序的 Run 内模型历史；旧的 recent-only 字段仅
            # 在 model_history=None 时使用，避免同一结果被兼容字段重复追加。
            specs = self._resolve_tool_specs(request.allowed_tools, request.discovered_tool_names)
            try:
                history_messages = decode_history_messages(
                    request.model_history, supplied_tools=frozenset(spec.name for spec in specs))
            except (TypeError, ValueError):
                # 对外只返回统一错误，内部保留异常位置与类型，避免泄露对话正文。
                import logging as _logging
                bad = next(({"index": i, "type": type(item).__name__,
                             "len": len(item) if isinstance(item, (str, list, dict)) else None}
                            for i, item in enumerate(request.model_history or ())
                            if not isinstance(item, Mapping)), None)
                _logging.getLogger("Agent.runtime.provider").exception(
                    "model tool history invalid run_id=%s bad_entry=%s",
                    request.run_id, json.dumps(bad, ensure_ascii=False))
                raise HarnessRuntimeError.from_error(
                    code=ErrorCode.VALIDATION_ERROR,
                    message=_TOOL_HISTORY_INVALID_MESSAGE,
                ) from None
            for item in history_messages:
                calls = tuple(
                    ModelToolCall(
                        tool_call_id=call["tool_call_id"],
                        name=call["name"],
                        arguments=call["arguments"],
                    )
                    for call in item.get("tool_calls", [])
                )
                messages.append(ModelCallMessage(
                    role=item["role"],
                    content=item["content"],
                    tool_calls=calls,
                    tool_call_id=item.get("tool_call_id"),
                    tool_name=item.get("tool_name"),
                    reasoning_content=item.get("reasoning_content"),
                ))
            return ModelCallRequest(
                messages=tuple(messages),
                tools=specs,
                run_id=request.run_id,
                thread_id=request.thread_id,
            )
        # 已完成的问答按时间序还原为 **assistant 提问 → user 回答**
        # 的消息对，接在原始输入之后，与真实对话顺序一致。
        # 按助手提问、用户作答的顺序还原角色，避免模型重复询问已有答案的条件。
        # 末条 answer 即当前 ``user_input``（loop 在拿到答案后才追加），
        # 故此处不再单独追加 ``user_input``，避免同一答案出现两次。
        # 没有历史问答时只发送本轮输入。
        for question, answer in request.interaction_history:
            if not str(question).strip():
                continue
            messages.append(
                ModelCallMessage(role="assistant", content=str(question))
            )
            if str(answer).strip():
                messages.append(
                    ModelCallMessage(role="user", content=str(answer))
                )
        tool_messages: list[ModelCallMessage] = []
        prior_calls_by_id: dict[str, ToolCallRequest] = {}
        for call in request.prior_tool_calls:
            if (
                not isinstance(call, ToolCallRequest)
                or not isinstance(call.tool_call_id, str)
                or not call.tool_call_id
                or not isinstance(call.name, str)
                or not call.name
            ):
                raise HarnessRuntimeError.from_error(
                    code=ErrorCode.VALIDATION_ERROR,
                    message=_TOOL_HISTORY_INVALID_MESSAGE,
                )
            if call.tool_call_id in prior_calls_by_id:
                raise HarnessRuntimeError.from_error(
                    code=ErrorCode.VALIDATION_ERROR,
                    message=_TOOL_HISTORY_INVALID_MESSAGE,
                )
            prior_calls_by_id[call.tool_call_id] = call

        result_ids: set[str] = set()
        for result in request.pending_tool_results:
            if not isinstance(result, ToolResult):
                raise HarnessRuntimeError.from_error(
                    code=ErrorCode.VALIDATION_ERROR,
                    message=_TOOL_RESULT_INVALID_MESSAGE,
                )
            if result.tool_call_id in result_ids:
                raise HarnessRuntimeError.from_error(
                    code=ErrorCode.VALIDATION_ERROR,
                    message=_TOOL_HISTORY_INVALID_MESSAGE,
                )
            result_ids.add(result.tool_call_id)
            prior_call = prior_calls_by_id.get(result.tool_call_id)
            if prior_call is None or prior_call.name != result.name:
                raise HarnessRuntimeError.from_error(
                    code=ErrorCode.VALIDATION_ERROR,
                    message=_TOOL_HISTORY_INVALID_MESSAGE,
                )
            if result.ok:
                rendered = json.dumps(
                    result.content, ensure_ascii=False, default=str
                )
            else:
                rendered = result.error_message or "工具执行失败"
            tool_messages.append(ModelCallMessage(
                role="tool",
                content=rendered,
                tool_call_id=result.tool_call_id,
                tool_name=result.name,
            ))
        if set(prior_calls_by_id) != result_ids:
            raise HarnessRuntimeError.from_error(
                code=ErrorCode.VALIDATION_ERROR,
                message=_TOOL_HISTORY_INVALID_MESSAGE,
            )
        if tool_messages:
            # OpenAI-compatible 消息顺序约束：tool 消息前必须有带完整
            # tool_calls 的 assistant 轮。该轮仅由同一 loop 工具轮留下的
            # 精确 envelope 构造，按 tool_call_id 关联，不使用全局 pending
            # 表或内容匹配。
            messages.append(ModelCallMessage(
                role="assistant",
                content="",
                tool_calls=tuple(
                    ModelToolCall(
                        tool_call_id=prior_calls_by_id[result.tool_call_id].tool_call_id,
                        name=prior_calls_by_id[result.tool_call_id].name,
                        arguments=dict(
                            prior_calls_by_id[result.tool_call_id].arguments
                        ),
                    )
                    for result in request.pending_tool_results
                ),
            ))
            messages.extend(tool_messages)
        return ModelCallRequest(
            messages=tuple(messages),
            tools=self._resolve_tool_specs(
                request.allowed_tools, request.discovered_tool_names),
            run_id=request.run_id,
            thread_id=request.thread_id,
        )

    def _resolve_tool_specs(
        self, allowed_tools: tuple[str, ...] | None,
        discovered_tool_names: tuple[str, ...] = (),
    ) -> tuple[ModelToolSpec, ...]:
        specs: list[ModelToolSpec] = []
        entries = (
            self._tool_catalog.list_tools()
            if self._tool_catalog is not None else ()
        )
        # 空目录快速路径：不做任何迭代/类型检查，避免给后台 loop 增加
        # 启动时序抖动（时序敏感测试曾被微秒级变化击穿）。
        if entries:
            allowed_names = (
                set(allowed_tools) if allowed_tools is not None else None
            )
            discovered = set(discovered_tool_names)
            for entry in entries:
                # 延迟加载形态：目录只暴露名字，schema 经 get() 按需取（省 token）。
                # 非延迟形态直接给描述符——两种都接受，由目录的 deferred 标志决定。
                if isinstance(entry, ToolDescriptor):
                    descriptor = entry
                else:
                    descriptor = self._tool_catalog.get(entry)
                if descriptor is None:
                    raise HarnessRuntimeError.from_error(
                        code=ErrorCode.VALIDATION_ERROR,
                        message=_TOOL_SPEC_INVALID_MESSAGE,
                    )
                if not isinstance(descriptor, ToolDescriptor):
                    raise HarnessRuntimeError.from_error(
                        code=ErrorCode.VALIDATION_ERROR,
                        message=_TOOL_SPEC_INVALID_MESSAGE,
                    )
                if allowed_names is not None and descriptor.name not in allowed_names:
                    continue
                if isinstance(entry, str) and descriptor.name not in discovered:
                    continue
                specs.append(ModelToolSpec(
                    name=descriptor.name,
                    description=descriptor.description,
                    input_schema=dict(descriptor.input_schema),
                ))
        return tuple(specs)

    # ── 调用与重试 ──────────────────────────────────────────────────────

    def _measure_call_request(
        self, request: ModelCallRequest, *, output_tokens: int = 0,
    ):
        """精确序列化后的输入计量（所有预检/观测/实际调用的唯一来源）。

        ``measure_input`` 与 ``_step_primary`` 必须先得到同一个
        ``ModelCallRequest``，再由本函数序列化计量；否则上下文事件与真正
        发出的请求可能因消息/工具组装差异而口径漂移。
        """
        from Agent.runtime.models.model import ModelInputFootprint
        payload = serialize_chat_payload(request)
        return ModelInputFootprint(
            input_tokens=estimate_wire_tokens(json.dumps(payload, ensure_ascii=False)) + 1024,
            window_tokens=self._context_window_tokens,
            output_tokens=output_tokens)

    def measure_input(self, request: ModelRequest):
        """One wire serializer owns preflight and transport, including schemas/reasoning."""
        return self._measure_call_request(
            self._build_call_request(request),
            output_tokens=request.budget.max_output_tokens if request.budget else 0)

    async def step(self, request: ModelRequest) -> ModelResponse:
        """模型步入口（熔断 + 降级包裹）。

        - closed：主模型照常；成功 → record_success；可降级类别失败 →
          record_failure 并转次模型（响应带 ``degraded_error_code``，
          **不抛异常**——降级答案由内核判定终态）；
        - open 且窗口未过：主模型 fast-fail（零网络调用），直接次模型，
          ``degraded_error_code`` 取最近失败类别；
        - 次模型失败按原语义抛出（降级通道自身的失败不二次包装）；
        - 非可降级类别（4xx 语义 = 服务可达）：重置熔断计数后原样抛出。
        - **探针释放**：半开探针被占用后，任何非 provider
          失败（预算预扣不足、请求非法）都不会走到 record_* ——必须显式
          放弃探针，否则 `_probe_taken` 永久为 True、状态永久 half_open，
          此后全部流量 fast-fail 前进降级，进程级不可自愈。
        """
        started = time.monotonic()
        if (self._breaker is not None and self._fallback_model is not None
                and not self._breaker.allow_probe()):
            degraded_kind = self._breaker.last_failure_kind or "unavailable"
            result = await self._degraded_call(request)
            return replace(result, degraded_error_code=str(degraded_kind))
        try:
            result = await self._step_primary(request)
        except ModelProviderFailureError as error:
            if error.kind not in _FALLBACK_ELIGIBLE_KINDS:
                if self._breaker is not None:
                    # 4xx 语义：provider 可达（探针有效）——重置计数。
                    self._breaker.record_success()
                raise
            if self._breaker is not None:
                self._breaker.record_failure(error.kind.value)
            if self._fallback_model is None:
                raise
            fallback = await self._degraded_call(
                request,
                # 把主模型及其重试耗时从剩余执行时间扣除。
                elapsed=time.monotonic() - started,
                # 给备用模型的预算检查保留主模型调用预留。
                carry_charged=self._reservation_estimate(request))
            return replace(fallback, degraded_error_code=error.kind.value)
        except BaseException:
            # 请求在预算或参数检查阶段退出时，释放已占用的半开探针。
            if self._breaker is not None:
                self._breaker.abandon_probe()
            raise
        if self._breaker is not None:
            self._breaker.record_success()
        return result

    def _reservation_estimate(self, request: ModelRequest) -> int:
        """主调用一次预留的保守估算（降级时结转给次模型预算门）。"""
        if request.budget is None:
            return 0
        try:
            return int(self.measure_input(request).input_tokens
                       + request.budget.max_output_tokens)
        except Exception:  # noqa: BLE001 — 估算失败不阻断降级
            return 0

    async def _degraded_call(
        self, request: ModelRequest, *, elapsed: float = 0.0,
        carry_charged: int = 0,
    ) -> ModelResponse:
        """降级/熔断 fast-fail 共用：按扣减后的窗口调用次模型。

        次模型是独立的 :class:`ProviderRuntimeModel`，拥有自己的窗口与输出
        能力（可与主模型异构）。发起调用前用 fallback 自身窗口 + provider
        输出硬上限预检：输入 + 输出超 fallback 窗口时直接判 CONTEXT_OVERFLOW
        （与 ``_step_primary`` 同语义），不发起网络调用、不静默截断。
        次模型失败按原语义抛出（降级通道自身的失败不二次包装）。
        """
        shaped = request
        remaining = request.remaining_wall_clock_seconds
        if remaining is not None:
            shaped = replace(shaped, remaining_wall_clock_seconds=max(
                0.0, float(remaining) - max(0.0, float(elapsed))))
        if carry_charged:
            shaped = replace(shaped, carry_charged=int(carry_charged))
        fallback = self._fallback_model
        if fallback is not None and request.budget is not None:
            caps = fallback.capabilities
            window = getattr(fallback, "_context_window_tokens", None)
            if window is None:
                window = caps.context_window_tokens
            # 输出预算不得超过 fallback 自身 provider 硬上限；据此收窄预算，
            # 使预检与 payload 都用 fallback 能力口径（主模型预算可能更大）。
            output_limit = request.budget.max_output_tokens
            if caps.max_output_tokens > 0:
                output_limit = min(output_limit, caps.max_output_tokens)
            if output_limit < request.budget.max_output_tokens:
                shaped = replace(shaped, budget=replace(
                    request.budget, max_output_tokens=output_limit))
            if window is not None:
                try:
                    input_estimate = fallback.measure_input(shaped).input_tokens
                except Exception:  # noqa: BLE001 — 估算失败交给次模型自身门控
                    input_estimate = 0
                if input_estimate + output_limit > window:
                    raise ModelProviderFailureError(
                        ModelProviderFailureKind.CONTEXT_OVERFLOW)
        return await fallback.step(shaped)

    async def _step_primary(self, request: ModelRequest) -> ModelResponse:
        call_request = self._build_call_request(request)
        accounting = None
        if request.budget is not None:
            if self._context_window_tokens is None:
                raise HarnessRuntimeError.from_error(code=ErrorCode.MODEL_PROVIDER_REJECTED,
                    message="缺少模型输入窗口配置 LLM_CONTEXT_WINDOW_TOKENS")
            # Estimate the exact canonical wire shape, including nested argument
            # escaping and tool schemas. One serializer owns both HTTP and preflight.
            # 口径是 token 而非字节（中文 3 字节/字会高估约 4 倍，见
            # ``estimate_wire_tokens``）；1024 为结构/分词差异的固定余量。
            # 先把输出上限写入同一 call_request，再对同一对象计量：预检、
            # CONTEXT_STATUS 观测与实际 HTTP payload 不得各自重建请求。
            call_request = replace(
                call_request, max_output_tokens=request.budget.max_output_tokens)
            input_estimate = self._measure_call_request(call_request).input_tokens
            if input_estimate + request.budget.max_output_tokens > self._context_window_tokens:
                # 预检超窗归类 CONTEXT_OVERFLOW：内核据此强制压缩后重试
                # 一次，而不是直接判失败（输出上限派生后此路径更常触达）。
                raise ModelProviderFailureError(
                    ModelProviderFailureKind.CONTEXT_OVERFLOW)
            observe = self._observe_model_input and request.context_event_sink is not None
            accounting_type = ObservedAttempts if observe else AttemptAccounting
            accounting = accounting_type(request.budget, input_estimate)
            # 结转预留参与可用额度检查，各次消费仍由调用回执确认。
            carry = int(getattr(request, "carry_charged", 0) or 0)
            if carry > 0:
                accounting.charged += carry
            if observe:
                try:
                    return await self._run_prepared(request, call_request, accounting)
                finally:
                    emit_input_observation(request, call_request, accounting,
                                           streaming=self._use_streaming, fallback=self._fallback_route)
        return await self._run_prepared(request, call_request, accounting)

    async def _run_prepared(self, request, call_request, accounting):
        remaining = request.remaining_wall_clock_seconds
        stream_sink = request.stream_sink
        thinking_sink = request.thinking_sink
        cancel_check = _throttled_cancel_check(request.is_cancelled)
        if remaining is not None:
            if (
                not isinstance(remaining, (int, float))
                or isinstance(remaining, bool)
                or not math.isfinite(remaining)
                or remaining <= 0
            ):
                # 这是 Run 的 wall-clock 截止点，不是 provider 故障：必须如实
                # 归类为执行上限，不能误导用户以为模型服务不可用。
                raise wall_clock_deadline_error()
            try:
                # 这是 Run 唯一 wall-clock deadline 的剩余预算，不是 provider
                # 自己的新限制。它包住完整重试链（请求 + backoff + 流聚合），
                # 因此任何累计耗时都不得越过 loop 传入的截止点。
                async with asyncio.timeout(float(remaining)):
                    result = await self._invoke(
                        call_request, stream_sink, thinking_sink, accounting,
                        retry_key=request.run_id or "provider",
                        is_cancelled=cancel_check)
            except TimeoutError:
                raise wall_clock_deadline_error() from None
        else:
            result = await self._invoke(call_request, stream_sink, thinking_sink,
                                        accounting, retry_key=request.run_id or "provider",
                                        is_cancelled=cancel_check)
        # 结算后、交互和工具提取前拒绝不可执行的批次。只有显式长度
        # 截断的任务可进入既有任务恢复，不能将工具截断当成纯文本续写。
        if result.finish_reason == "tool_length" and request.task_key is not None:
            result = replace(result, finish_reason="length")
        elif result.finish_reason in (
            "tool_filtered", "tool_length", "response_inconsistent", "response_incomplete"
        ):
            kind = (ModelProviderFailureKind.REQUEST_REJECTED
                    if result.finish_reason == "tool_filtered"
                    else ModelProviderFailureKind.MALFORMED_RESPONSE)
            raise ModelProviderFailureError(kind, reason=result.finish_reason)
        if (result.content or "").lstrip().startswith(_RAW_CALL_PREFIX):
            raise ModelProviderFailureError(
                ModelProviderFailureKind.MALFORMED_RESPONSE, reason="unparsed_tool_envelope",
            )
        response = self._to_model_response(
            self._extract_ask_user(result),
            streamed=self._use_streaming,
        )
        return replace(response,
                       token_usage=(accounting.reported_tokens if accounting
                                    else response.token_usage),
                       finish_reason=result.finish_reason)

    def _extract_ask_user(self, result: ModelCallResult) -> ModelCallResult:
        """把模型的 ``ask_user`` 工具调用转成结构化 interaction。

        每轮只处理首个 ask_user，它可以包含多道题，且必须是本响应唯一的
        工具调用。有效提问走挂起与恢复，不进入外部工具执行路径。参数不
        合法或同响应还调用了其它工具时保留原调用整批进入工具轮：其它工具
        照常执行，ask_user 由批计划回传“必须单独调用”的可纠正错误——
        不得只提取提问而静默丢弃同批工具调用（模型会误以为它们已执行，
        且拿不到任何回执）。
        """
        call = next(
            (c for c in result.tool_calls if c.name == _ASK_USER_TOOL_NAME),
            None,
        )
        if call is None:
            return result
        if len(result.tool_calls) > 1:
            return result
        batch = self._extract_ask_user_questions(
            call.arguments, max_questions=self._max_questions_per_batch)
        if batch is not None:
            # 批量形态（一次中断 N 题）；顶层 prompt 由第一题派生，
            # 旧消费者（SSE/Transcript 摘要）仍可读。
            return ModelCallResult(
                content=result.content,
                reasoning_content=result.reasoning_content,
                usage=result.usage,
                finish_reason=result.finish_reason,
                interaction=ModelInteractionRequest(
                    prompt=str(batch[0]["prompt"]),
                    options=tuple(batch[0].get("options") or ()),
                    multi_select=bool(batch[0].get("multi_select")),
                    allow_free_text=bool(batch[0].get("allow_free_text", True)),
                    field=str(batch[0].get("field") or ""),
                    questions=batch,
                ),
            )
        question = call.arguments.get("question")
        if not isinstance(question, str) or not question.strip():
            return result
        options = call.arguments.get("options")
        if options is None:
            options = ()
        if (
            not isinstance(options, (list, tuple))  # list 经冻结语义可能已转 tuple
            or len(options) > _ASK_USER_MAX_OPTIONS
            or any(not isinstance(o, str) or not o.strip() for o in options)
        ):
            return result
        multi_select = call.arguments.get("multi_select")
        allow_free_text = call.arguments.get("allow_free_text")
        field = call.arguments.get("field")
        return ModelCallResult(
            content=result.content,
            reasoning_content=result.reasoning_content,
            usage=result.usage,
            finish_reason=result.finish_reason,
            interaction=ModelInteractionRequest(
                prompt=question.strip(),
                options=tuple(options),
                multi_select=multi_select if isinstance(multi_select, bool) else False,
                allow_free_text=(
                    allow_free_text if isinstance(allow_free_text, bool) else True
                ),
                # 非法 field（非字符串）按「未声明」处理——可选参数不因为
                # 模型给错类型就 fail 掉整个交互（与 options 的宽松校验一致）。
                field=field.strip() if isinstance(field, str) else "",
            ),
        )

    @staticmethod
    def _extract_ask_user_questions(
        arguments: Any, *, max_questions: int = 4,
    ) -> tuple[dict[str, Any], ...] | None:
        """``ask_user`` 的 ``questions[]`` 归一化；无数组返回 None。

        任何非法（未知字段/缺 id/空正文/重复 id/超每批上限/选项非法）→
        返回 None（降级为单题路径；单题也非法则整条调用保留为普通工具
        调用，由内核 fail-closed）。

        ``arguments`` 的类型判定必须是 ``Mapping`` 而非 ``dict``：
        :class:`ModelToolCall` 在 ``__post_init__`` 里把参数
        ``freeze_immutable_value`` 成 ``mappingproxy``（生产恒为此形态），
        用 ``isinstance(..., dict)`` 会让批量形态**永远**解析失败、退化为
        普通工具调用，无法进入等待用户回答的分支。
        """
        from Agent.runtime.execution.interaction_batch import (
            InteractionAnswersInvalid,
            normalize_questions,
        )

        if not isinstance(arguments, Mapping):
            return None
        raw = arguments.get("questions")
        if raw is None:
            return None
        try:
            # 使用装配时传入的批量上限，内核在写入挂起状态前独立复核。
            specs = normalize_questions(raw, max_questions=max_questions)
        except InteractionAnswersInvalid as error:
            # 记录结构和原因，便于区分字段错误和批量上限，避免记录问题正文。
            _LOG.warning(
                "ask_user questions 归一化失败（reason=%s，题数=%s，"
                "首题键=%s）——已降级为普通调用",
                error.reason,
                len(raw) if isinstance(raw, (list, tuple)) else "非数组",
                sorted(raw[0]) if isinstance(raw, (list, tuple)) and raw
                and isinstance(raw[0], Mapping) else "非对象")
            return None
        return tuple(spec.to_payload() for spec in specs)

    async def _invoke(
        self, call_request: ModelCallRequest,
        stream_sink: Callable[[str], None] | None = None,
        thinking_sink: Callable[[str], None] | None = None,
        accounting=None,
        retry_key: str = "provider",
        is_cancelled: Callable[[], bool] | None = None,
    ) -> ModelCallResult:
        if self._use_streaming:
            return await self._stream_call(call_request, stream_sink,
                                           thinking_sink, accounting, retry_key,
                                           is_cancelled=is_cancelled)
        return await self._complete_with_retries(
            call_request, accounting, retry_key, is_cancelled=is_cancelled)

    async def _acquire_rate_slot(
        self, is_cancelled: Callable[[], bool] | None = None
    ) -> None:
        """模型级限流：每次真实 provider 调用前取一个令牌。

        未注入限流器时零开销；注入时由 ``InMemoryRateLimiter`` 的令牌桶
        阻塞等待（单进程语义，跨进程限流不在本期范围）。取消穿透：等待
        期间若 Run 被取消，``asyncio.CancelledError`` 原样向上传播。
        """
        if self._rate_limiter is None:
            return
        await await_cancellable(
            self._rate_limiter.aacquire(blocking=True), is_cancelled)

    def _retry_delay(self, exc: ModelProviderFailureError, attempt: int,
                     key: str) -> float:
        """重试前等待：供应方 ``Retry-After`` 优先，否则共享退避曲线。

        ``Retry-After`` 只在数值合法（1..3600 秒）时采信；其余情况按指数
        退避（初始 ``LLM_RETRY_BACKOFF_SECONDS``、倍率 2、上限
        ``LLM_RETRY_MAX_DELAY_SECONDS`` 默认 8 秒）+ 可选抖动。
        """
        from Agent.runtime.execution.retry import retry_delay_seconds

        hinted = getattr(exc, "retry_after_seconds", None)
        if isinstance(hinted, int) and hinted > 0:
            return float(min(hinted, self._retry_max_delay_seconds))
        return retry_delay_seconds(
            attempt, initial=self._retry_backoff_seconds, factor=2.0,
            max_delay=self._retry_max_delay_seconds, key=key,
            jitter=self._retry_jitter,
        )

    @staticmethod
    def _reserve_retry(accounting, last_failure: ModelProviderFailureError | None) -> None:
        """重试前预留：若因上次失败已占用的保守预留而额度不足，应保留真实的
        供应商失败语义（retries_exhausted），不能把预算短路伪装成执行上限。"""
        if not accounting:
            return
        try:
            accounting.reserve()
        except HarnessRuntimeError:
            if last_failure is not None:
                raise ModelProviderFailureError(
                    last_failure.kind, retries_exhausted=True,
                    reason=last_failure.explicit_reason,
                ) from last_failure
            raise

    async def _complete_with_retries(
        self, call_request: ModelCallRequest, accounting=None,
        retry_key: str = "provider",
        is_cancelled: Callable[[], bool] | None = None,
    ) -> ModelCallResult:
        attempt = 0
        last_failure: ModelProviderFailureError | None = None
        while True:
            _raise_if_cancelled(is_cancelled)
            self._reserve_retry(accounting, last_failure)
            try:
                await self._acquire_rate_slot(is_cancelled)
                result = await await_cancellable(
                    self._provider.complete(call_request), is_cancelled)
                if accounting:
                    accounting.settle(result.usage)
            except ModelProviderFailureError as exc:
                last_failure = exc
                if accounting:
                    accounting.unknown()
                # 可重试类别且有剩余次数 → 退避后重试：供应方 Retry-After
                # 优先，否则指数（initial×2^(n-1)）+ ±25% 确定性抖动 + 硬封顶
                # （本类 ``_retry_delay``）。
                # CancelledError（取消）不在本 except 内，原样穿透。
                if not exc.retryable or attempt >= self._max_retries:
                    if exc.retryable:
                        raise ModelProviderFailureError(
                            exc.kind, retries_exhausted=True,
                            reason=exc.explicit_reason,
                        ) from exc
                    raise
                delay = self._retry_delay(exc, attempt + 1, retry_key)
                attempt += 1
                await sleep_cancellable(delay, is_cancelled)
                continue
            except BaseException:
                if accounting:
                    accounting.unknown()
                raise
            return result

    async def _stream_call(
        self, call_request: ModelCallRequest,
        stream_sink: Callable[[str], None] | None = None,
        thinking_sink: Callable[[str], None] | None = None,
        accounting=None,
        retry_key: str = "provider",
        is_cancelled: Callable[[], bool] | None = None,
    ) -> ModelCallResult:
        async def _events() -> AsyncIterator[Any]:
            await self._acquire_rate_slot(is_cancelled)
            async for event in self._provider.stream(call_request):
                yield event

        # 流聚合内的失败同样适用重试语义（生成器在聚合前完整消费）；
        # 但已对外发出 delta 的尝试不得重试——delta 投影是外部可见
        # 副作用，重试会产生重复投影。
        return await self._complete_with_retries_stream(
            _events, stream_sink, thinking_sink, accounting, retry_key,
            is_cancelled=is_cancelled)

    async def _complete_with_retries_stream(
        self, events_factory,
        on_text_delta: Callable[[str], None] | None = None,
        on_thinking_delta: Callable[[str], None] | None = None,
        accounting=None,
        retry_key: str = "provider",
        is_cancelled: Callable[[], bool] | None = None,
    ) -> ModelCallResult:
        attempt = 0
        last_failure: ModelProviderFailureError | None = None
        while True:
            _raise_if_cancelled(is_cancelled)
            self._reserve_retry(accounting, last_failure)
            emitted = 0
            # SSE 可在任意字符处分片。仅暂存尚无法判定的开头，
            # 继续消费完整流以保留用量结算和终止原因。
            pending: str | None = ""
            blocked = False

            def _sink(text: str, *, _thinking: bool = False) -> None:
                # 只有**真正对外发出**的 delta 才算外部可见副作用：报告任务
                # 等场景 stream_sink=None，解析到的增量从未投影给用户——把它们
                # 误记成"已输出"会让一次瞬时失败直接失去重试。
                nonlocal emitted, pending, blocked
                if _thinking:
                    if on_thinking_delta is not None:
                        emitted += 1
                        on_thinking_delta(text)
                elif on_text_delta is not None and not blocked:
                    if pending is not None:
                        text = pending + text
                        head = text.lstrip()
                        if head.startswith(_RAW_CALL_PREFIX):
                            blocked = True
                            pending = None
                            return
                        if _RAW_CALL_PREFIX.startswith(head):
                            pending = text
                            return
                        pending = None
                    emitted += 1
                    on_text_delta(text)

            def _thinking_sink(text: str) -> None:
                _sink(text, _thinking=True)

            try:
                result = await accumulate_stream_events(
                    iter_cancellable(events_factory(), is_cancelled),
                    on_text_delta=_sink,
                    on_thinking_delta=_thinking_sink,
                )
                if pending and on_text_delta is not None:
                    emitted += 1
                    on_text_delta(pending)
                if accounting:
                    accounting.settle(result.usage)
                return result
            except ModelProviderFailureError as exc:
                last_failure = exc
                if accounting:
                    accounting.unknown()
                if (
                    emitted > 0
                    or not exc.retryable
                    or attempt >= self._max_retries
                ):
                    if exc.retryable:
                        raise ModelProviderFailureError(
                            exc.kind, retries_exhausted=True,
                            reason=exc.explicit_reason,
                        ) from exc
                    raise
                delay = self._retry_delay(exc, attempt + 1, retry_key)
                attempt += 1
                await sleep_cancellable(delay, is_cancelled)
            except BaseException:
                if accounting:
                    accounting.unknown()
                raise

    # ── 结果收窄 ────────────────────────────────────────────────────────

    def _to_model_response(
        self, result: ModelCallResult, *, streamed: bool = False,
    ) -> ModelResponse:
        token_usage = result.usage.total_tokens if result.usage else 0
        if result.interaction is not None:
            return ModelResponse(
                content=result.content,
                request_interaction=True,
                interaction_prompt=result.interaction.prompt,
                interaction_options=list(result.interaction.options),
                interaction_multi_select=result.interaction.multi_select,
                interaction_allow_free_text=result.interaction.allow_free_text,
                interaction_field=result.interaction.field,
            # 批量题目透传（空元组=单题旧形态）。
            interaction_questions=tuple(
                dict(item) for item in result.interaction.questions),
                done=False,
                token_usage=token_usage,
                streamed=streamed,
                continuation={"reasoning_content": result.reasoning_content} if result.reasoning_content is not None else None,
            )
        if result.tool_calls:
            # 文本与工具调用并存时维持 loop 既有语义（工具轮次优先，
            # 中间文本不投影）；done=False 由 loop 继续调度。
            return ModelResponse(
                content=result.content,
                tool_calls=[
                    ToolCallRequest(
                        tool_call_id=call.tool_call_id,
                        name=call.name,
                        arguments=dict(call.arguments),
                    )
                    for call in result.tool_calls
                ],
                done=False,
                token_usage=token_usage,
                streamed=streamed,
                continuation={"reasoning_content": result.reasoning_content} if result.reasoning_content is not None else None,
            )
        return ModelResponse(
            content=result.content, done=True, token_usage=token_usage,
            streamed=streamed,
            continuation={"reasoning_content": result.reasoning_content} if result.reasoning_content is not None else None,
        )

    async def aclose(self) -> None:
        """释放 provider 底层资源（幂等；所有权归构造方/工厂的调用方）。"""
        await self._provider.aclose()
