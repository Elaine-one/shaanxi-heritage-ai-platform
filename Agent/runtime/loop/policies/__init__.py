# -*- coding: utf-8 -*-
"""内核策略层：预算、批级工具调度与每步注记。

本包集中存放内核的纯策略函数：
- ``budget``——段预算、墙钟 floor、续跑预留、``budget_tight``、
  ``finalizing`` 判定；
- ``tool_schedule``——阶段/保存窗口工具面、规划激活技能声明、
  mutation_scope 互斥与 finalization 门谓词；
- ``notes``——只消费结构化事实（回执/预算/deadline/缺口/任务声明文案）
  的注记文本组装。

策略模块是内核中允许出现领域声明（工具名/技能名/任务键常量）的位置；
``agent_kernel`` 本体不内联这些字面量（由架构守卫测试锁定）。
"""
