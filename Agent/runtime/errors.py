# -*- coding: utf-8 -*-
"""Harness Runtime 错误通道（垫片）。

``HarnessRuntimeError`` 已下沉至 ``Agent.core.contracts.errors``：domain 与
infrastructure 的领域校验同样要抛出带稳定 ``code`` 的错误，但不应反向依赖
runtime（依赖倒置）。本模块保留为再导出垫片，使既有两种导入形式
（``from Agent.runtime import HarnessRuntimeError`` /
``from Agent.runtime.errors import HarnessRuntimeError``）继续可用。

新代码请直接从 ``Agent.core.contracts`` 导入。
"""

from __future__ import annotations

from Agent.core.contracts.errors import HarnessRuntimeError

__all__ = ["HarnessRuntimeError"]
