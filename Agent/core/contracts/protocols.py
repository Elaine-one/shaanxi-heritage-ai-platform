# -*- coding: utf-8 -*-
"""v1.0 Harness 最小基础协议与依赖注入边界（B01 范围）。

定位（不得越界）：
- 仅定义 B01 所需的**最小契约**与结构化依赖容器；完整运行时属 B03，
  Context/Compaction 语义属 B04，Plan 领域属 B05。
- 协议全部为 ``typing.Protocol``（structural typing），实现方可替换、可测试；
- 不接入任何具体业务流程，不 import 旧 Agent 模块；
- 依赖注入形态遵循正式规格 §4：capability dependency 通过显式 constructor
  input/contract 注入，禁止 ContextVar 或 process-global mutable conversation owner。

每个协议只声明当前批次能诚实实现/测试的最小方法面；后续批次扩展方法时
必须同步更新协议文档与对应 contract 测试，不得悄然加宽接口。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Mapping, Protocol, Sequence, runtime_checkable

from pydantic import BaseModel, ConfigDict, Field, model_validator

from .context import ContextAssembler  # 唯一 Context 协议（B04）
from .enums import EventType
from .events import RuntimeEvent
from .immutable import freeze_immutable_value, unfreeze_json
from .limits import RuntimeLimitsConfig

__all__ = [
    "CheckpointRecord",
    "CheckpointProvider",
    "ProbeOutcome",
    "RuntimeEventStore",
    "ToolDescriptor",
    "ToolCatalog",
    "ContextAssembler",
    "ModelFactory",
    "HarnessDependencies",
    "freeze_immutable_value",
    "unfreeze_json",
]


# ── Checkpoint ──────────────────────────────────────────────────────────


class CheckpointRecord(BaseModel):
    """一次 checkpoint 的最小记录（§3.2 Recovery State 的容器占位）。

    B01 不定义 Recovery State 的业务字段（属 B02）；本记录只承载
    "存了什么、何时存的、版本是什么"，供 B02 扩展 continuation 字段。
    """

    model_config = ConfigDict(frozen=True)

    thread_id: str = Field(min_length=1)
    version: str = Field(min_length=1, description="checkpoint 引用/版本（不透明）")
    state: dict[str, Any] = Field(description="可序列化的 graph continuation 状态")
    created_at: str = Field(min_length=1, description="ISO-8601 UTC 时间戳")


# ── Health probe（B07-C3）──────────────────────────────────────────────


@dataclass(frozen=True)
class ProbeOutcome:
    """一次 readiness probe 的结果值（跨层最小契约）。

    - ``name``：probe 唯一名（一个装配内唯一）；
    - ``healthy``：该依赖是否就绪；
    - ``detail``：**safe 摘要文本**（实现方自担内容边界：只允许固定描述性
      文本，不得包含凭据/连接串/host/端口/内部路径/异常堆栈）。

    探针实现必须自捕获异常并返回 ``healthy=False`` 的 outcome（探针自身
    不得向调用方抛异常）；api 层对越界返回值仍做防御性归一化。
    """

    name: str
    healthy: bool
    detail: str = ""


@runtime_checkable
class CheckpointProvider(Protocol):
    """持久化 checkpoint 的最小协议（正式规格 §3.2/§4）。

    生产实现必须由 durable checkpointer 承担（backend 选型以部署环境与
    durability 测试为依据，B03 绑定 LangGraph checkpointer）；in-memory
    实现仅允许用于测试（§3.2）。
    """

    def save(self, thread_id: str, state: Mapping[str, Any]) -> CheckpointRecord:
        """保存状态并返回 checkpoint 记录（version 不透明且递增）。"""
        ...  # pragma: no cover

    def load_latest(self, thread_id: str) -> CheckpointRecord | None:
        """加载 thread 的最新 checkpoint；无记录返回 ``None``。"""
        ...  # pragma: no cover


# ── Runtime Event Store ─────────────────────────────────────────────────


@runtime_checkable
class RuntimeEventStore(Protocol):
    """Runtime Event 的 append-only 存储协议（正式规格 §8）。

    - append 时分配 ``event_id``，并在同一 Run 内单调递增；
    - ``list_events(run_id, after_event_id)`` 支撑 retention window 内的
      有限事件 cursor 续传（D-09 Clarification）；
    - 事件在保留窗口内不可变；窗口外清理策略由部署配置决定（B06）。
    """

    def append(self, event: RuntimeEvent) -> RuntimeEvent:
        """落账并分配event_id；DONE按Run原子去重，返回原事件，不改写payload。"""
        ...  # pragma: no cover

    def list_events(
        self,
        run_id: str,
        after_event_id: int = 0,
    ) -> Sequence[RuntimeEvent]:
        """按 ``event_id`` 升序返回保留窗口内、``event_id`` 大于游标的事件。"""
        ...  # pragma: no cover


# ── Tool Catalog ────────────────────────────────────────────────────────


class ToolDescriptor(BaseModel):
    """有类型工具的公开契约（正式规格 §7.2）。

    B01 固定基础 schema，B04 向后兼容扩展：新增 ``permission_required``/
    ``risk_level`` 两个**可选**字段（默认值，不破坏既有构造），用于
    capability discovery 前的权限/风险元数据；执行前授权边界见 B04
    ``context/v1_context.py`` 与 B03 ``runtime/tools.py``。``input_schema``/
    ``output_schema`` 使用 JSON Schema dict 表达。
    """

    model_config = ConfigDict(frozen=True)

    name: str = Field(min_length=1)
    description: str = Field(min_length=1)
    input_schema: dict[str, Any] = Field(description="JSON Schema（输入）")
    output_schema: dict[str, Any] | None = Field(
        default=None, description="JSON Schema（输出；未声明时为 None）"
    )
    timeout_seconds: int = Field(gt=0)
    retryable: bool = Field(default=False)
    idempotent: bool = Field(
        default=False,
        description="幂等分类：interrupt/resume 前的副作用必须幂等或推迟（§6）",
    )
    available: bool = Field(default=True, description="可用性（B03 调度前检查）")
    permission_required: str | None = Field(
        default=None,
        description="执行所需权限标识（B04 扩展；None=公开能力，无额外授权要求）",
    )
    risk_level: str = Field(
        default="low",
        description="风险分级（B04 扩展）：low/medium/high；高风险工具执行前需显式确认",
    )
    task_activation: bool = Field(default=False, description="同批调用中先执行的可信任务声明")
    mutation_scope: str | None = Field(default=None, description="同批不得并行写入的资源范围")
    finalization: bool = Field(default=False, description="任务收尾预留阶段仍可调用的能力")
    recovery_safe: bool = Field(default=False,
        description="显式允许在结果未知后重新执行的无副作用读取；仍须幂等且不含mutation_scope")

    @model_validator(mode="after")
    def validate_recovery_safety(self):
        if self.recovery_safe and (not self.idempotent or self.mutation_scope is not None):
            raise ValueError("recovery_safe只允许显式幂等且无写入范围的读取")
        return self


@runtime_checkable
class ToolCatalog(Protocol):
    """能力/工具目录的最小协议（正式规格 §4/§7.2）。"""

    def list_tools(self) -> Sequence[ToolDescriptor]:
        """返回当前目录内全部工具描述符。"""
        ...  # pragma: no cover

    def get(self, name: str) -> ToolDescriptor | None:
        """按名称取工具描述符；不存在返回 ``None``。"""
        ...  # pragma: no cover


# ── Context Assembly / Model ────────────────────────────────────────────

@runtime_checkable
class ModelFactory(Protocol):
    """模型构造协议占位（正式规格 §4 依赖之一；Provider 细节位于其后）。

    B01 不绑定任何具体 LLM 类型；返回值保持 ``Any``，B03 引入 Model Contract
    时再收窄类型。
    """

    def create(self, config: Mapping[str, Any]) -> Any:
        """按配置构造一个模型实例。"""
        ...  # pragma: no cover


# ── 依赖注入容器 ────────────────────────────────────────────────────────


@dataclass(frozen=True)
class HarnessDependencies:
    """Harness capability 依赖的显式注入容器（正式规格 §4）。

    这是 B01 的"运行时依赖注入"形态：一个**递归不可变**的数据容器，把全部
    capability 协议按契约显式聚合，供 B03 的 Harness 实现以 constructor
    input 方式接收。字段均可选（B01 阶段允许部分就绪），但 :meth:`require`
    提供按需的缺失断言；禁止在本容器之外使用 ContextVar 或 process-global
    mutable state 传递依赖。

    不可变边界由两层构成：

    1. ``frozen=True`` 阻止任何字段重新赋值；
    2. ``extras`` 在构造时经 :func:`freeze_immutable_value` **递归冻结**：
       dict 转只读映射、list/tuple 转 tuple、set/frozenset 转 frozenset，
       嵌套层级逐层转换。因此调用方既不能重新赋值字段，也不能通过
       ``deps.extras`` 的**任意嵌套层级**原地修改，构造前传入对象的嵌套
       结构在构造后的变化亦不影响容器内部值。

    ``extras`` 仅接受 JSON 兼容值（dict/list/tuple/set/frozenset 与标量）；
    其他对象在构造时抛 ``TypeError``，不支持循环引用（构造期
    ``RecursionError``）——两者都是显式失败，不静默保留可变引用。

    未列入正式规格 §4 的能力（PlanDomain、ArtifactService、
    Transcript/Thread repository）属 B02/B05 的契约，待其批次定义协议后
    在此扩展字段。
    """

    limits: RuntimeLimitsConfig
    checkpoint_provider: CheckpointProvider | None = None
    event_store: RuntimeEventStore | None = None
    tool_catalog: ToolCatalog | None = None
    context_assembler: ContextAssembler | None = None
    model_factory: ModelFactory | None = None
    skill_loader: Any | None = None
    knowledge_retrieval: Any | None = None
    profile_policy: Any | None = None
    user_memory: Any | None = None
    observability: Any | None = None
    task_policy: Any | None = None
    extras: Mapping[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        """构造时对 ``extras`` 做递归冻结（任意嵌套层级均不可由调用方修改）。"""
        object.__setattr__(
            self,
            "extras",
            freeze_immutable_value(self.extras if self.extras is not None else {}),
        )

    def require(self, name: str) -> Any:
        """按字段名取依赖；未就绪时抛 ``AttributeError``。

        B03 构造 Harness 时应对全部必需能力调用 ``require``，把"缺失依赖"
        从运行中期错误提前到构造期失败。
        """
        value = getattr(self, name, None)
        if value is None:
            raise AttributeError(f"Harness 依赖未就绪: {name}")
        return value

    def describe(self) -> dict[str, bool]:
        """返回各依赖的就绪状态（供启动诊断/测试断言）。"""
        return {
            "checkpoint_provider": self.checkpoint_provider is not None,
            "event_store": self.event_store is not None,
            "tool_catalog": self.tool_catalog is not None,
            "context_assembler": self.context_assembler is not None,
            "model_factory": self.model_factory is not None,
            "skill_loader": self.skill_loader is not None,
            "knowledge_retrieval": self.knowledge_retrieval is not None,
            "profile_policy": self.profile_policy is not None,
            "user_memory": self.user_memory is not None,
            "observability": self.observability is not None,
        }
