# -*- coding: utf-8 -*-
"""错误韧性件（T2-3，借鉴 deer-flow ``llm_error_handling_middleware``）。

熔断器本体：closed --连续失败达阈值--> open --恢复窗口到--> half-open
--单探针--> closed / open。与 Neo4j 图谱断路器（T4-2）**共用同一状态机
形态**（T4 复用本类，仅阈值/开窗秒数不同）。

设计边界（方案 §5.2 T2-3）：

- **无依赖环**：失败类别以字符串值传入（``ModelProviderFailureKind.value``），
  本模块不 import ``model_provider``（后者 import 本类）；
- **进程内、单事件循环**：非线程安全——provider 调用在同一 loop 串行；
  不做跨进程共享（多实例部署各持独立熔断，语义可接受）；
- **半开单探针**：``allow_probe`` 在半开态只放行一次（下一次调用返回
  False），由 ``record_success``/``record_failure`` 终结半开 episode；
- **降级响应语义**：次模型接管成功时响应携带 ``degraded_error_code``
  （主模型失败类别），内核 model_step 检测 → Run FAILED + 失败通知 +
  已产出正文保留——降级答案不冒充正常结果（方案 v4 裁定）。
"""

from __future__ import annotations

import time
from typing import Callable

__all__ = ["ProviderCircuitBreaker", "BREAKER_STATE_CLOSED",
           "BREAKER_STATE_OPEN", "BREAKER_STATE_HALF_OPEN"]

BREAKER_STATE_CLOSED = "closed"
BREAKER_STATE_OPEN = "open"
BREAKER_STATE_HALF_OPEN = "half_open"


class ProviderCircuitBreaker:
    """provider 熔断器（连续失败计数 + 恢复窗口 + 半开单探针）。"""

    def __init__(self, *, threshold: int = 5, recovery_seconds: float = 60.0,
                 clock: Callable[[], float] = time.monotonic) -> None:
        if threshold < 1 or recovery_seconds <= 0:
            raise ValueError("熔断阈值/恢复窗口非法（threshold≥1，recovery>0）")
        self._threshold = threshold
        self._recovery_seconds = recovery_seconds
        self._clock = clock
        self._consecutive = 0
        self._state = BREAKER_STATE_CLOSED
        self._open_until = 0.0
        self._probe_taken = False
        #: 最近一次失败类别（fast-fail 路径的 degraded_error_code 来源）。
        self.last_failure_kind: str | None = None

    @property
    def state(self) -> str:
        """当前态（open 恢复窗口已过时惰性转为 half_open）。"""
        if (self._state == BREAKER_STATE_OPEN
                and self._clock() >= self._open_until):
            self._state = BREAKER_STATE_HALF_OPEN
            self._probe_taken = False
        return self._state

    @property
    def consecutive_failures(self) -> int:
        return self._consecutive

    def allow_probe(self) -> bool:
        """本次主模型调用是否放行（closed → True；半开 → 仅首个探针）。"""
        if self.state == BREAKER_STATE_CLOSED:
            return True
        if self._state == BREAKER_STATE_HALF_OPEN and not self._probe_taken:
            self._probe_taken = True
            return True
        return False  # open 且窗口未过，或半开探针已被占用

    def record_success(self) -> None:
        self._consecutive = 0
        self._state = BREAKER_STATE_CLOSED
        self._probe_taken = False
        self.last_failure_kind = None

    def abandon_probe(self) -> None:
        """放弃本次半开探针（组三审核 P1-1）。

        探针被占用后若调用以**非 provider 失败**退出（预算预扣不足、请求
        非法等），``record_success``/``record_failure`` 都不会执行——探针
        标记会永久为 True、状态永久 half_open，此后全部流量 fast-fail 走
        降级通道，进程级不可自愈。本方法只释放探针标记、保持 half_open
        （下一次调用可再探一次）；非 provider 异常不代表 provider 故障，
        不得据此熔断。
        """
        self._probe_taken = False

    def record_failure(self, kind: str) -> None:
        """记一次可降级类别的失败（连续计数；半开探针失败/达阈值 → open）。"""
        self.last_failure_kind = str(kind)
        self._consecutive += 1
        if (self._state == BREAKER_STATE_HALF_OPEN or self._probe_taken
                or self._consecutive >= self._threshold):
            self._open_until = self._clock() + self._recovery_seconds
            self._state = BREAKER_STATE_OPEN
            self._probe_taken = False
