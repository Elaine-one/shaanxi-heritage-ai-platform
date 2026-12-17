# -*- coding: utf-8 -*-
"""运行时模型接口（B03 最小协议；不依赖真实 LLM）。

正式规格 §4 的 ``ModelFactory`` 负责构造模型（B01 协议）；本模块定义 loop
与模型交互的**最小步骤协议** ``RuntimeModel``。B03 仅用确定性 fake 模型
驱动测试（绝不调用真实模型）；真实 provider 接入属 B03 之后、且须以
Model Contract 收窄（D-15 不引入 DeerFlow 依赖）。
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
    context: Any | None = None                 # ContextAssembler 输出（B04 收窄）
    user_input: str = ""
    # 首次输入（B07-C26 修订）：``user_input`` 会被 resume 答案改写成「最近
    # 一次输入」，原始输入需单独承载，才能在多轮里作为第一条 user 消息。
    # 默认空时 provider 回退到 ``user_input``（单轮/直接调用行为不变）。
    initial_user_input: str = ""
    pending_tool_results: list[Any] = field(default_factory=list)  # 上轮 tool result 回填
    prior_tool_calls: tuple[ToolCallRequest, ...] = ()
    # 已完成问答的完整历史（B07-C26）：``((prompt, answer), …)`` 时间序。
    # **末条即当前轮**——loop 在拿到 resume 答案之后才追加，故 provider 不
    # 再单独追加 ``user_input``（否则同一条答案出现两次）。prompt 是助手
    # 提出的问题、answer 是用户给的回答，provider 必须按 **assistant→user**
    # 对还原：角色写反会让模型以为「用户在问我」，仍然重复追问同一条件
    # （实测第 3 轮重复问天数）。默认空 = 单轮行为不变。
    interaction_history: tuple[tuple[str, str], ...] = ()
    # 有序 Run 内消息历史（B07-C52）：含 assistant 文本、完整工具轮、交互问答。
    # None 表示来自旧 checkpoint/直接调用，Provider 使用旧兼容投影；空 tuple
    # 是明确的新格式空历史，禁止再把兼容字段重复拼入。
    model_history: tuple[Mapping[str, Any], ...] | None = None
    # loop 在每次模型调用前计算的 Run 剩余墙钟秒数。None 保持直接单元测试
    # 或非 loop 调用的兼容语义；生产适配层绝不把该值扩展为新限额。
    remaining_wall_clock_seconds: float | None = None
    # 本次运行允许模型调用的工具名集合（B07-C4 capability 接线）。
    # None=未接线（不过滤，兼容既有直接构造）；接线后由 Harness 从
    # ToolCatalog 解析传入，调度前不在集合内的调用不会到达 ToolExecutor。
    allowed_tools: tuple[str, ...] | None = None
    # 当前 Run 已成功发现的工具；只控制 schema 披露，不扩大 allowed_tools 权限。
    discovered_tool_names: tuple[str, ...] = ()
    # 流式文本增量上抛（B07-C16）：loop 注入的 per-call sink（闭包绑定
    # 当前 run_id/thread_id），支持流式的模型在聚合期间逐段调用之；
    # 缺省 None=不观察（非流式模型忽略该字段）。事件 event_id 仍由
    # RuntimeEvent owner（projector）分配——sink 不构成第二事件通道。
    stream_sink: Callable[[str], None] | None = None
    # 思考通道增量上抛（B07-D22）：loop 注入的 per-call sink（与 stream_sink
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
    # T2-8①：本 Run 的用量收据（ModelUsageReceipts；只读其
    # last_settled_prompt_tokens 供压缩触发判定）。由 loop 维护并随请求
    # 传入；None=未接线（触发判定退回纯估算口径，兼容直接构造）。
    usage_receipts: Any | None = None
    # T2-3 降级（组三审核 P2-2）：本次调用预算门需额外计入的**已记账预留**
    # （主模型失败后结转给次模型）。0=无结转（既有行为）。
    carry_charged: int = 0
    #: 当前阶段任务键（如 report）。仅用于上下文装配按职责隔离（报告任务
    #: 不再注入规划 guidance）；None=普通对话/规划。
    task_key: str | None = None


@dataclass(frozen=True)
class ModelInputFootprint:
    """Provider's full serialized input estimate; independent of cumulative spend."""
    input_tokens: int
    window_tokens: int | None
    output_tokens: int


@dataclass(frozen=True)
class ModelResponse:
    """单次模型步骤的输出（B03 最小语义）。"""

    content: str = ""
    tool_calls: list[ToolCallRequest] = field(default_factory=list)
    request_interaction: bool = False
    interaction_prompt: str = ""
    interaction_options: list[str] = field(default_factory=list)
    # B07-C22 二期：``ask_user`` 呈现元数据（默认值向后兼容既有 fake）。
    interaction_multi_select: bool = False
    interaction_allow_free_text: bool = True
    # B07-C28：模型自报的规划字段名（可选，空串=未声明）。本层不校验
    # 合法性——由服务端写草稿时按 domain 词表收口。
    interaction_field: str = ""
    done: bool = False
    token_usage: int = 0  # 本轮消耗 token（供 token budget 限制测试）
    # True 表示供应方采用流式传输；是否已向用户投影取决于可见 sink。
    # 需要交付核对的路径关闭可见 sink，再由内核核对后投影聚合正文。
    streamed: bool = False
    # 供应方协议续传状态；不属于用户正文或业务工具参数。
    continuation: Mapping[str, Any] | None = field(default=None, repr=False)
    finish_reason: str | None = None
    # T2-3 错误韧性：主模型不可用、降级（次）模型接管时的封闭失败类别值
    # （如 "unavailable"/"timeout"；None=正常响应）。带默认值保证既有
    # 位置参数构造兼容；内核 model_step 检测到非 None → Run FAILED。
    degraded_error_code: str | None = None
    # T3 多问题批量：questions[]（空元组=单题旧形态）。**尾部字段**——
    # 保证既有位置参数构造（content..token_usage 及更早的新增字段）兼容。
    interaction_questions: tuple[Any, ...] = ()
    def __post_init__(self):
        if self.continuation is not None:
            object.__setattr__(self, "continuation", freeze_immutable_value(dict(self.continuation)))


@runtime_checkable
class RuntimeModel(Protocol):
    """模型步骤协议：给定输入返回一次确定性响应。"""

    async def step(self, request: ModelRequest) -> ModelResponse:
        """执行一次模型步骤。B03 仅用 fake 实现；真实模型接入需收窄协议。"""
        ...  # pragma: no cover
