# -*- coding: utf-8 -*-
"""递归不可变：唯一冻结/解冻语义（B04 归一）。

- ``freeze_immutable_value``：把 JSON 兼容值递归复制为不可变表示（唯一
  冻结规则，B01 引入）；
- ``unfreeze_json``：逆转换（MappingProxyType→dict、tuple→list、
  frozenset→list），供 Pydantic ``field_serializer(when_used="json")`` 输出
  标准 JSON 类型。

本模块只依赖 Python 标准库；``protocols.py``/``context.py``/``threads`` 均
从这里复用，避免复制或另造第二套冻结/解冻语义。
"""

from __future__ import annotations

from types import MappingProxyType
import json
from typing import Any, Final

__all__ = ["freeze_immutable_value", "unfreeze_json", "compact_json"]

# 递归冻结时原样保留的不可变标量集合（bool 是 int 子类，一并覆盖）。
_IMMUTABLE_SCALARS: Final[tuple[type, ...]] = (
    str, int, float, bool, bytes, complex, type(None),
)


def freeze_immutable_value(value: Any) -> Any:
    """把 JSON 兼容值**递归复制**为不可变表示（不是对原始嵌套对象的包装）。

    转换规则：

    - ``dict``（含子类）→ :class:`types.MappingProxyType` 包裹的冻结映射，值递归冻结；
    - ``list``/``tuple`` → ``tuple``，元素递归冻结；
    - ``set``/``frozenset`` → ``frozenset``，元素递归冻结；
    - 不可变标量（``str``/``int``/``float``/``bool``/``bytes``/``complex``/``None``）
      原样返回（返回原引用是安全的：这些类型本身不可变）。

    拒绝策略：不在上述集合内的对象（含任意自定义可变对象）在**构造时**抛出
    ``TypeError``——宁可显式失败，也不静默保留原始可变引用。

    已知限制：不支持循环引用（会以 ``RecursionError`` 在构造期失败，同样不
    属于静默错误）；``datetime`` 等自定义不可变类型不在允许集合内，请先转
    为字符串/数值。

    安全隔离（B04 修正）：对 MappingProxyType 输入，**复制其当前内容到新的
    独立结构**后再递归冻结，不原样保留原 proxy 及其底层可变对象——否则外部
    持有的底层 dict 仍可被修改并泄漏进冻结结果。放弃对象身份幂等，保持值
    语义幂等与安全隔离（对已冻结产物再次调用会得到内容相同的**新**结构）。
    """
    if isinstance(value, MappingProxyType):
        # 复制当前内容到新 dict 再递归冻结，脱离外部可变底层对象所有权。
        return freeze_immutable_value(dict(value))
    if isinstance(value, dict):
        return MappingProxyType(
            {key: freeze_immutable_value(item) for key, item in value.items()}
        )
    if isinstance(value, (list, tuple)):
        return tuple(freeze_immutable_value(item) for item in value)
    if isinstance(value, (set, frozenset)):
        return frozenset(freeze_immutable_value(item) for item in value)
    if isinstance(value, _IMMUTABLE_SCALARS):
        return value
    raise TypeError(
        "值仅接受 dict/list/tuple/set/frozenset 或标量"
        "（str/int/float/bool/bytes/complex/None）的 JSON 兼容值，"
        f"收到不可安全冻结的类型: {type(value).__name__}"
    )


def unfreeze_json(value: Any) -> Any:
    """把 freeze_immutable_value 的产物转回 JSON 兼容表示（序列化/展示用）。

    逆映射：MappingProxyType → dict、tuple → list、frozenset → list；
    标量与其他类型原样返回。本函数是 freeze 的唯一配套逆操作。
    """
    if isinstance(value, (MappingProxyType, dict)):
        return {key: unfreeze_json(item) for key, item in value.items()}
    if isinstance(value, (tuple, list)):
        return [unfreeze_json(item) for item in value]
    if isinstance(value, frozenset):
        return [unfreeze_json(item) for item in value]
    return value


def compact_json(value: Any) -> str:
    """预算检查与实际发送共享的无冗余 JSON 表示；不丢字段或改变值。"""
    return json.dumps(unfreeze_json(value), ensure_ascii=False, separators=(",", ":"))
