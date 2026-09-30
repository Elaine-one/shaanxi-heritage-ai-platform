# -*- coding: utf-8 -*-
"""候选裁决领域。

- ``candidate_gates``：accept / finalize / discard 的单一裁决门（草稿状态门、
  知悉门、废弃目标态与渲染联动共享步骤）；
- ``candidate_audit``：三动作的 append-only 审计记录与内存实现。
"""
