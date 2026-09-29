# -*- coding: utf-8 -*-
"""静态工具目录（B07-C4 canonical 最小实现）。

显式注入、构造后不可变的 :class:`ToolCatalog` 实现：目录内容在装配期
由组合根给定（当前 canonical 工具选型未定，组合根默认装配**显式空
目录**——"当前无可用工具"是诚实状态，不是缺失依赖）。

非法输入 fail-closed：名字重复的目录在构造期拒绝（目录自相矛盾不该
等到 Run 期才发现）。
"""

from __future__ import annotations

from typing import Sequence

from Agent.core.contracts import ErrorCode, ToolDescriptor

from .errors import HarnessRuntimeError

__all__ = ["StaticToolCatalog"]


class StaticToolCatalog:
    """显式静态目录；``list_tools`` 返回构造顺序快照，``get`` 缺失返回 None。"""

    def __init__(self, descriptors: Sequence[ToolDescriptor] = ()) -> None:
        items = tuple(descriptors)
        names = [d.name for d in items]
        if len(set(names)) != len(names):
            raise HarnessRuntimeError.from_error(
                code=ErrorCode.VALIDATION_ERROR,
                message="工具目录存在重复名称",
            )
        self._descriptors = items
        self._by_name: dict[str, ToolDescriptor] = {d.name: d for d in items}

    def list_tools(self) -> Sequence[ToolDescriptor]:
        return self._descriptors

    def get(self, name: str) -> ToolDescriptor | None:
        return self._by_name.get(name)
