# -*- coding: utf-8 -*-
"""模型工具实装（canonical v1）。

本包只放**模型可调用的工具实现**：把领域/基础设施能力包装为
``Agent.runtime.tooling.tools.AsyncTool``（描述符 + 异步实现），由组合根显式装配进
工具目录（``ToolCatalog``）与执行器（``ToolExecutor``）。

边界：
- 不 import ``Agent.api_v1`` 传输层与 ``Agent.orchestration``；
- 工具的授权、身份、线程与取消由执行器在调用期注入，工具不得自行解析；
- 「目录里有、执行器里没有」= 发给模型的假承诺，两者必须同源（组合根单点装配）。
"""

from dataclasses import dataclass

from Agent.core.contracts import ToolDescriptor
from Agent.runtime.tooling.tools import AsyncTool


@dataclass(frozen=True)
class ReadToolBundle:
    """Descriptors and implementations assembled from the same read capabilities."""

    descriptors: tuple[ToolDescriptor, ...] = ()
    tools: tuple[AsyncTool, ...] = ()
