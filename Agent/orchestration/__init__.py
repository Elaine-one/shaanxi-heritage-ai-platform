# -*- coding: utf-8 -*-
"""产品编排层（canonical v1）。

本包承载**单一产品 Agent 的工作流编排**：候选行程生成、攻略研究、分日安排、
主线选择与候选裁决动作。它们组合领域规则（``Agent.domain``）、Harness 能力
（``Agent.runtime``）与基础设施适配器，但不实现传输层语义。

边界：
- 不 import ``Agent.api_v1``（传输层反向依赖会形成环）；
- 允许直接使用 ``Agent.infrastructure`` 的适配器实装（无环：基础设施不反向
  依赖本包）；未来如需替换实装再引入端口注入；
- 装配（谁注入谁）属 ``Agent.bootstrap`` 的职责，本包不自行构造全局依赖。
"""
