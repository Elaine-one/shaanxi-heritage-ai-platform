# -*- coding: utf-8 -*-
"""执行内核的单次执行上下文。

``KernelContext`` 是 ``LoopRuntimeContext``（既有运行时依赖，不落
checkpoint）的单 Run 包装：新增 resume 答案与少数跨钩子槽位。经
``create_agent`` 的官方 context 通道注入（``ainvoke(..., context=ctx)``），
所有中间件经 ``runtime.context`` / ``request.runtime.context`` 读取。

生命周期：**每次 ``ControlledLoop.run()``（含 resume）新建一个**，
auxiliary 账本与 execution attempt 都随之换新。槽位
（``current_model_request``）只在同
一次 invoke 内有效，**不得**作为跨节点崩溃恢复的依据；所有需要跨节点存活
的语义一律走 state 通道（checkpoint 持久化）。
"""

from __future__ import annotations

from typing import Any

from Agent.runtime.loop.support import LoopRuntimeContext

__all__ = ["KernelContext"]


class KernelContext:
    """单次执行的内核上下文（经 langgraph Runtime.context 注入）。"""

    def __init__(
        self,
        *,
        rt: LoopRuntimeContext,
        run_id: str,
        thread_id: str,
        resume_answer: str | None = None,
        resume_answer_records: tuple[dict[str, Any], ...] = (),
    ) -> None:
        self.rt = rt
        self.run_id = run_id
        self.thread_id = thread_id
        # resume 答案的**唯一**消费入口：挂起恢复（新现场经 Command(resume)
        # 或迁移现场经普通 invoke）时由门面填入；模型前钩子据此把答案回填
        # user_input。为 None 而现场有未消费交互 → fail-closed。
        self.resume_answer = resume_answer
        # 结构化 Ask 答案记录（question_id/field/prompt/answer）：题干只作
        # 上下文，证据判定只消费答案并按题作用域隔离。
        self.resume_answer_records = tuple(resume_answer_records)
        # before_model 捕获的 context 阶段步号（作用域与回执键同源）。
        self.context_stage_step: int = 0
        # context_step 捕获的 prepare 定稿投影句柄（PreparedContext，
        # 供 prepare 与 step 复用）。同进程 before_model → wrap_model_call 传递，
        # 不落 checkpoint；wrap 消费一次后清空，恢复/阶段回执重放自然
        # miss（回退完整投影路径）。会话层按 fingerprint 复核后消费。
        self.prepared_context: Any = None
        # wrap_model_call → 适配器 的当步请求槽（同节点内传递，不跨节点）。
        self.current_model_request: Any = None
