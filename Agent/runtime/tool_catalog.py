# -*- coding: utf-8 -*-
"""工具目录。

显式注入的 ``ToolCatalog`` 实现：目录内容在装配期由组合根给定，并允许
通过 :meth:`StaticToolCatalog.register` 追加延迟恢复的远端工具；未注入
任何工具时为空目录——"当前无可用工具"是诚实状态，不是缺失依赖。

非法输入 fail-closed：名字重复的目录在构造期与追加时拒绝（目录自相矛盾
不该等到 Run 期才发现）。
"""

from __future__ import annotations

from typing import Sequence

from Agent.core.contracts import ErrorCode, ToolDescriptor

from .errors import HarnessRuntimeError
from collections.abc import Mapping

__all__ = ["StaticToolCatalog", "ToolCatalog"]


def discovered_tools(history) -> tuple[str, ...]:
    """从可信发现工具的成功结果派生；不解析网页、技能正文或模型参数。

    历史条目形状异常（真机 2026-12-18：Beam 模型的 thinking 通道内容经
    恢复后以 str 形态出现在 model_history）直接跳过——上下文装配崩溃
    会把整个 Run 变成"规划状态读取失败"。
    """
    names = set()
    for entry in history or ():
        if not isinstance(entry, Mapping) or entry.get("kind") != "tool_exchange":
            continue
        for result in entry.get("results", ()):
            content = result.get("content")
            if not result.get("ok") or not isinstance(content, Mapping):
                continue
            if result.get("name") == "load_skill":
                names.update(name for name in content.get("tools", ()) if isinstance(name, str))
            elif result.get("name") == "search_tools":
                names.update(row["name"] for row in content.get("matches", ())
                             if isinstance(row, Mapping) and isinstance(row.get("name"), str))
    return tuple(sorted(names))


class ToolCatalog:
    """工具目录协议：``list_tools`` 只暴露**名字**，schema 经 ``get`` 按需取。

    延迟加载用于降低每步注入的 schema 体积：完整 input_schema 每步重发的
    成本高，而多数工具在一次 Run 里不会被调用。
    """

    def list_tools(self) -> Sequence[str]:
        """本次运行允许暴露的工具名（稳定排序）。"""
        ...  # pragma: no cover

    def get(self, name: str) -> ToolDescriptor | None:
        """按名取完整描述符；不存在返回 None（不抛错、不伪造）。"""
        ...  # pragma: no cover


class StaticToolCatalog:
    """显式静态目录；``list_tools`` 返回构造顺序快照，``get`` 缺失返回 None。

    ``deferred`` 为 True 时 :meth:`list_tools` 只返回名字（不返回描述符），
    由调用方经 :meth:`get` 按需取 schema——用于工具数量较多时的延迟加载。
    """

    def __init__(self, descriptors: Sequence[ToolDescriptor] = (), *,
                 deferred: Sequence[str] = ()) -> None:
        items = tuple(descriptors)
        names = [d.name for d in items]
        if len(set(names)) != len(names):
            raise HarnessRuntimeError.from_error(
                code=ErrorCode.VALIDATION_ERROR,
                message="工具目录存在重复名称",
            )
        self._descriptors = items
        self._by_name: dict[str, ToolDescriptor] = {d.name: d for d in items}
        #: 延迟加载的工具名：``list_tools`` 对它们只返回名字，schema 须经
        #: :meth:`get` 按需取。**未列入的工具始终返回完整描述符**——核心工具
        #: （提问、读草稿、写草稿、取技能）必须常驻，否则模型连"该调什么"都
        #: 要额外花一轮去查。
        #: 用 tuple 而非 set/frozenset：``ToolDescriptor`` 是含 dict 字段的
        #: frozen dataclass，不可哈希。
        self._deferred = tuple(deferred)
        #: 目录内容版本：``register`` 追加工具后递增，供缓存键识别目录变化。
        self._revision = 0

    @property
    def revision(self) -> int:
        return self._revision

    def list_tools(self) -> Sequence[str] | Sequence[ToolDescriptor]:
        if not self._deferred:
            return self._descriptors
        return tuple(
            descriptor.name if descriptor.name in self._deferred else descriptor
            for descriptor in self._descriptors
        )

    def get(self, name: str) -> ToolDescriptor | None:
        return self._by_name.get(name)

    def register(self, descriptors: Sequence[ToolDescriptor]) -> None:
        """装配后追加描述符（例如延迟恢复的远端工具）；重名 fail-closed。

        延迟名单 ``_deferred`` 仍由构造期给出；追加工具若已在延迟名单中
        则按延迟形态暴露（只给名字），否则给完整描述符。
        """
        items = tuple(descriptors)
        if not items:
            return
        names = [d.name for d in items]
        if len(set(names)) != len(names) or any(name in self._by_name for name in names):
            raise HarnessRuntimeError.from_error(
                code=ErrorCode.VALIDATION_ERROR,
                message="工具目录存在重复名称",
            )
        self._by_name = {**self._by_name, **{d.name: d for d in items}}
        self._descriptors = self._descriptors + items
        self._revision += 1
