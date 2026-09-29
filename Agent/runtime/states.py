# -*- coding: utf-8 -*-
"""Run 状态机 — 合法转换表（正式规格 §5）。

合法转换（§5 stateDiagram）：

- queued → running
- queued → cancelled
- running → running            （内部 model/tool loop，不视为外部转换）
- running → waiting_for_user
- waiting_for_user → running   （仅合法 resume 同一 pending interaction）
- running → completed
- running → failed
- running → cancelled
- waiting_for_user → cancelled
- completed / failed / cancelled 为 terminal，无后续转换。

任何非法转换必须抛统一 Harness Error（通过 ``HarnessRuntimeError`` 携带
B01 ``ErrorCode``），不得静默忽略。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import ClassVar

from Agent.core.contracts import ErrorCode, RunStatus

from .errors import HarnessRuntimeError

__all__ = ["RunStateMachine", "InvalidTransitionError"]


class InvalidTransitionError(HarnessRuntimeError):
    """非法 Run 状态转换。"""


@dataclass(frozen=True)
class RunStateMachine:
    """有状态的状态转换机（每个 Run 一份）。

    ``running -> running`` 是循环内部自转，不通过本机显式转换（loop 期间
    状态保持 running，由 loop 在检查点推进到 terminal）。
    """

    _current: RunStatus = RunStatus.QUEUED

    _ALLOWED: ClassVar[dict[RunStatus, frozenset[RunStatus]]] = {
        RunStatus.QUEUED: frozenset({RunStatus.RUNNING, RunStatus.CANCELLED}),
        RunStatus.RUNNING: frozenset({
            RunStatus.WAITING_FOR_USER, RunStatus.COMPLETED,
            RunStatus.FAILED, RunStatus.CANCELLED,
        }),
        RunStatus.WAITING_FOR_USER: frozenset({RunStatus.RUNNING, RunStatus.CANCELLED}),
        RunStatus.COMPLETED: frozenset(),
        RunStatus.FAILED: frozenset(),
        RunStatus.CANCELLED: frozenset(),
    }

    @property
    def current(self) -> RunStatus:
        return self._current

    @property
    def is_terminal(self) -> bool:
        return self._current in {
            RunStatus.COMPLETED, RunStatus.FAILED, RunStatus.CANCELLED,
        }

    def transition(self, target: RunStatus) -> RunStatus:
        """尝试转换到 ``target``；非法转换抛 ``InvalidTransitionError``。"""
        if self._current == target:
            # 幂等：同一状态不视为转换（如 cancel 已取消再 cancel）。
            return self._current
        allowed = self._ALLOWED[self._current]
        if target not in allowed:
            raise InvalidTransitionError.from_error(
                code=ErrorCode.RUN_ALREADY_FINISHED,
                message=(
                    f"非法 Run 状态转换: {self._current.value} -> {target.value} "
                    f"（允许: {sorted(s.value for s in allowed)}）"
                ),
            )
        object.__setattr__(self, "_current", target)
        return self._current
