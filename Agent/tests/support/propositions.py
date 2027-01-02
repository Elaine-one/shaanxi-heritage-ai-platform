# -*- coding: utf-8 -*-
"""命题契约测试 helper：标量 fields → 命题对象 + 匹配的用户原话证据。

``update_draft`` / ``start_planning`` 的 ``fields`` 为命题对象
（``{value, quote, kind?}``），quote 必须逐字命中用户原话。测试可用
本 helper 一次性生成**互相吻合**的命题与 ``_user_input`` 证据文本，
避免逐用例手写 quote。非受控场景（自纠、拒绝路径）请直接用
:func:`proposition` 手工构造。
"""

from __future__ import annotations

from typing import Any, Mapping

__all__ = ["proposition", "quote_fields"]


_ENUM_LABELS: Mapping[str, Mapping[str, str]] = {
    "travel_mode": {
        "self_driving": "自驾", "public_transport": "公共交通",
        "charter": "包车", "undecided": "还没想好",
    },
    "companion_group": {
        "solo": "一个人", "couple": "情侣", "family": "家庭出行",
        "friends": "朋友结伴", "group": "团体",
    },
    "budget_tier": {
        "economy": "经济实惠", "standard": "标准", "comfort": "舒适",
        "premium": "品质优先",
    },
    "pace": {
        "relaxed": "轻松悠闲", "balanced": "劳逸结合", "intensive": "深度紧凑",
    },
}


def proposition(value: Any, quote: str | None = None,
                kind: str | None = None) -> dict[str, Any]:
    """单个命题对象；quote 缺省取值的字符串形态（调用方保证证据命中）。"""
    prop: dict[str, Any] = {"value": value, "quote": str(quote if quote is not None else value)}
    if kind is not None:
        prop["kind"] = kind
    return prop


def quote_fields(fields: Mapping[str, Any]) -> tuple[dict[str, dict[str, Any]], str]:
    """标量 fields → (命题对象 fields, 用户原话证据文本)。

    - ``travel_days``：quote ``N天`` + ``kind=day_count``；
    - ``plan_date``：quote 取 ISO 值本身 + ``kind=iso_date``；
    - 枚举字段：quote 取标准中文说法；其余字段 quote 取值本身；
    - 证据文本 = 各字段 quote 用「，」连接（quote 是其子串）。
    """
    props: dict[str, dict[str, Any]] = {}
    segments: list[str] = []
    for field, value in fields.items():
        if isinstance(value, Mapping) and "quote" in value:
            props[field] = dict(value)
            segments.append(str(value["quote"]))
            continue
        if field == "travel_days":
            props[field] = proposition(value, f"{value}天", kind="day_count")
            segments.append(f"玩{value}天")
        elif field == "plan_date":
            props[field] = proposition(value, str(value), kind="iso_date")
            segments.append(str(value))
        elif field == "companion_count":
            props[field] = proposition(value, f"{value}人")
            segments.append(f"{value}人")
        else:
            label = _ENUM_LABELS.get(field, {}).get(str(value))
            quote = label if label is not None else (
                "、".join(str(item) for item in value)
                if isinstance(value, (list, tuple)) else str(value))
            props[field] = proposition(value, quote)
            segments.append(quote)
    return props, "，".join(segments)
