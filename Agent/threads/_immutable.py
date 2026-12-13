# -*- coding: utf-8 -*-
"""threads 内部：不可变表示的 JSON 逆转换（re-export）。

不变性规则统一复用 ``Agent.core.contracts.protocols.freeze_immutable_value``；
JSON 逆转换唯一实现在 ``unfreeze_json``。本模块仅 re-export，保持
``from ._immutable import unfreeze_json`` 的导入兼容，不复制语义。
"""

from __future__ import annotations

from Agent.core.contracts.protocols import unfreeze_json

__all__ = ["unfreeze_json"]
