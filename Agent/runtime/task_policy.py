"""Domain-neutral task limits and authoritative completion, injected by composition."""
from dataclasses import dataclass
from collections.abc import Mapping
from typing import Any
from typing import Protocol
from Agent.core.contracts.immutable import freeze_immutable_value


@dataclass(frozen=True)
class TaskContract:
    key: str
    token_budget: int
    model_steps: int
    tool_rounds: int
    wall_seconds: int
    reserve_tokens: int
    reserve_steps: int
    reserve_seconds: int
    output_tokens: int
    pending_instruction: str
    status: str = "pending"  # pending / blocked / complete / partial / needs_decision / failed
    summary: str = ""
    operation_id: str | None = None
    input_state: Mapping[str, Any] | None = None
    #: 本任务阶段允许暴露给模型的工具名（空 = 不额外收窄）。
    #: 真机 2026-11-02：报告任务与规划轮拿到同一套工具，模型在报告里改稿/查地图，
    #: 触发 superseded 循环与 40 万 token 空转。阶段工具面必须由任务声明。
    allowed_tools: tuple[str, ...] = ()

    def __post_init__(self):
        if self.input_state is not None:
            object.__setattr__(self, "input_state", freeze_immutable_value(dict(self.input_state)))


class TaskPolicy(Protocol):
    def current(self, *, run_id: str, thread_id: str, actor_user_id: str, execution_context) -> TaskContract | None: ...
    def activate_run(self, *, run_id: str, thread_id: str, actor_user_id: str,
                     execution_token: str, execution_context) -> None: ...
    def settle(self, *, run_id: str, actor_user_id: str, execution_token: str, status: str, error_code: str | None) -> None: ...
    def recover(self) -> list[str]: ...
