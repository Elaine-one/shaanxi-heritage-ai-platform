# -*- coding: utf-8 -*-
"""运行时模型接口：loop 与模型之间的最小步骤协议。

``ModelFactory`` 负责构造模型；本模块只定义 ``RuntimeModel`` 及其请求/响应
值对象。测试用确定性 fake 模型驱动，不调用真实模型；生产实现由
``model_provider`` 提供。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Callable, Literal, Mapping, Protocol, runtime_checkable

from Agent.core.contracts.immutable import freeze_immutable_value

__all__ = [
    "ToolCallRequest",
    "ModelRequest",
    "ModelResponse",
    "RuntimeModel",
]

@dataclass(frozen=True)
class ToolCallRequest:
    """模型发出的一次类型化工具调用请求。"""

    tool_call_id: str
    name: str
    arguments: Mapping[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not isinstance(self.arguments, Mapping):
            raise ValueError("ToolCallRequest.arguments 必须为映射")
        object.__setattr__(
            self, "arguments", freeze_immutable_value(dict(self.arguments))
        )


@dataclass(frozen=True)
class ModelRequest:
    """单次模型步骤的输入。

    ``model_history`` 是新格式的有序 Run 内 assistant/tool/interaction 消息现场；
    ``prior_tool_calls`` 与 ``pending_tool_results`` 是旧 checkpoint/直接调用的
    最近轮兼容投影，不是全局 ``pending_tool_calls`` 配对表。Provider 在新
    ``model_history`` 非 None 时不得再拼接这些旧字段；缺失/错配的历史 fail-closed。
    """

    thread_id: str
    run_id: str
    context: Any | None = None                 # ContextAssembler 输出（ContextOutput）
    user_input: str = ""
    # 首次输入：``user_input`` 会被 resume 答案改写成「最近
    # 一次输入」，原始输入需单独承载，才能在多轮里作为第一条 user 消息。
    # 默认空时 provider 回退到 ``user_input``（单轮/直接调用行为不变）。
    initial_user_input: str = ""
    pending_tool_results: list[Any] = field(default_factory=list)  # 上轮 tool result 回填
    prior_tool_calls: tuple[ToolCallRequest, ...] = ()
    # 按时间保存助手提问和用户回答。恢复时最后一对已包含本轮答案，
    # 模型适配器不能再次追加 user_input，否则同一答案会出现两次。
    interaction_history: tuple[tuple[str, str], ...] = ()
    # 有序 Run 内消息历史：含 assistant 文本、完整工具轮、交互问答。
    # None 表示来自旧 checkpoint/直接调用，Provider 使用旧兼容投影；空 tuple
    # 是明确的新格式空历史，禁止再把兼容字段重复拼入。
    model_history: tuple[Mapping[str, Any], ...] | None = None
    # loop 在每次模型调用前计算的 Run 剩余墙钟秒数。None 保持直接单元测试
    # 或非 loop 调用的兼容语义；生产适配层绝不把该值扩展为新限额。
    remaining_wall_clock_seconds: float | None = None
    # 本次运行允许模型调用的工具名集合。
    # None=未接线（不过滤，兼容既有直接构造）；接线后由 Harness 从
    # ToolCatalog 解析传入，调度前不在集合内的调用不会到达 ToolExecutor。
    allowed_tools: tuple[str, ...] | None = None
    # 当前 Run 已成功发现的工具；只控制 schema 披露，不扩大 allowed_tools 权限。
    discovered_tool_names: tuple[str, ...] = ()
    # 流式文本增量上抛：loop 注入的 per-call sink（闭包绑定
    # 当前 run_id/thread_id），支持流式的模型在聚合期间逐段调用之；
    # 缺省 None=不观察（非流式模型忽略该字段）。事件 event_id 仍由
    # RuntimeEvent owner（projector）分配——sink 不构成第二事件通道。
    stream_sink: Callable[[str], None] | None = None
    # 思考通道增量上抛：loop 注入的 per-call sink（与 stream_sink
    # 同型同生命周期），provider 思考字段（reasoning_content 等）的增量逐段
    # 调用之；缺省 None=不观察（无思考字段/投影关闭的模型零调用）。事件
    # event_id 仍由 RuntimeEvent owner 分配——sink 不构成第二事件通道。
    thinking_sink: Callable[[str], None] | None = None
    actor_user_id: str | None = None  # 服务端执行身份；不构成模型可写参数
    budget: Any | None = None  # ModelBudget; trusted per-call reservation and receipt sink
    # 独立有界调用仅使用调用方已固定的输入，不再次装配主对话规划状态。
    # 由运行时设置；同一模型、身份、预算与取消边界保持不变。
    context_mode: Literal["conversation", "isolated"] = "conversation"
    # Auxiliary context calls share the parent ledger, cancellation and deadline.
    # These trusted execution objects never enter the provider payload/checkpoint.
    auxiliary_usage: Any | None = None
    remaining_model_steps: int | None = None
    is_cancelled: Callable[[], bool] | None = None
    context_event_sink: Callable[[dict[str, Any]], None] | None = None
    # Per-step copy, persisted by the loop only after the node completes.
    # Prevents repeatedly paying for the same failed summary range across resume.
    context_checkpoint: dict[str, Any] | None = None
    raw_history_length: int | None = None  # excludes ephemeral per-step control notes
    context_prepared: bool = False  # context_step committed before this main call
    # 本 Run 的用量收据（ModelUsageReceipts；只读其
    # last_settled_prompt_tokens 供压缩触发判定）。由 loop 维护并随请求
    # 传入；None=未接线（触发判定退回纯估算口径，兼容直接构造）。
    usage_receipts: Any | None = None
    # 降级：本次调用预算门需额外计入的**已记账预留**
    # （主模型失败后结转给次模型）。0=无结转（既有行为）。
    carry_charged: int = 0
    #: 当前阶段任务键（如 report）。审计/装配身份标识；None=普通对话/规划。
    task_key: str | None = None
    #: 当前任务的引导模式声明（TaskContract.guidance_mode）：
    #: "planning"（默认）注入规划 guidance，非 planning（报告任务声明
    #: "none"）抑制。上下文装配按声明隔离职责，不再按任务键特判。
    guidance_mode: str = "planning"
    #: ``prepare_context`` 产出的定稿投影句柄
    #: (:class:`Agent.context.prepared.PreparedContext`)。仅内核 wrap 装配
    #: 时在进程内传递（``KernelContext.prepared_context`` → 本字段），
    #: **绝不落 checkpoint/序列化**；None=回退完整投影路径（恢复、首次、
    #: 句柄失效）。会话层按 fingerprint 复核后才消费。
    prepared_projection: Any | None = None


@dataclass(frozen=True)
class ModelInputFootprint:
    """Provider's full serialized input estimate; independent of cumulative spend."""
    input_tokens: int
    window_tokens: int | None
    output_tokens: int


@dataclass(frozen=True)
class ModelResponse:
    """单次模型步骤的输出。"""

    content: str = ""
    tool_calls: list[ToolCallRequest] = field(default_factory=list)
    request_interaction: bool = False
    interaction_prompt: str = ""
    interaction_options: list[str] = field(default_factory=list)
    # ``ask_user`` 呈现元数据（默认值向后兼容既有 fake）。
    interaction_multi_select: bool = False
    interaction_allow_free_text: bool = True
    # 空字符串表示未声明字段。服务端在写入草稿时按领域词表校验字段名。
    interaction_field: str = ""
    done: bool = False
    token_usage: int = 0  # 本轮消耗 token（供 token budget 限制测试）
    # True 表示供应方采用流式传输；是否已向用户投影取决于可见 sink。
    # 需要交付核对的路径关闭可见 sink，再由内核核对后投影聚合正文。
    streamed: bool = False
    # 供应方协议续传状态；不属于用户正文或业务工具参数。
    continuation: Mapping[str, Any] | None = field(default=None, repr=False)
    finish_reason: str | None = None
    # 错误韧性：主模型不可用、降级（次）模型接管时的封闭失败类别值
    # （如 "unavailable"/"timeout"；None=正常响应）。带默认值保证既有
    # 位置参数构造兼容；内核 model_step 检测到非 None → Run FAILED。
    degraded_error_code: str | None = None
    # 多问题批量：questions[]（空元组=单题旧形态）。**尾部字段**——
    # 保证既有位置参数构造（content..token_usage 及更早的新增字段）兼容。
    interaction_questions: tuple[Any, ...] = ()
    def __post_init__(self):
        if self.continuation is not None:
            object.__setattr__(self, "continuation", freeze_immutable_value(dict(self.continuation)))


@runtime_checkable
class RuntimeModel(Protocol):
    """模型步骤协议：给定输入返回一次确定性响应。"""

    async def step(self, request: ModelRequest) -> ModelResponse:
        """执行一次模型步骤（测试用 fake 或生产适配实现）。"""
        ...  # pragma: no cover
