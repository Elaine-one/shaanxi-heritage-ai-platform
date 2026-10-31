# -*- coding: utf-8 -*-
"""工具目录晋升（T2-5，借鉴 deer-flow ``deferred_tool_filter_middleware``）。

**增量，不替代** ``search_tools``（方案 §5.2）：既有延迟披露（``ToolCatalog``
的 deferred 名单 + ``discovered_tool_names``）继续决定哪些 schema 每步进
请求；本模块在其上补三件事：

1. **持久化晋升状态**：``promoted_tools = {"catalog_hash": str, "tools": [...]}``
   入 checkpoint 通道——模型已确认可用的延迟工具跨 resume 连续，不需要每步
   从历史重算；
2. **catalog_hash 失效**：目录内容变化（工具增删/schema 变更）时旧晋升整体
   作废——晋升是针对某个目录快照的确认，快照变了就不成立；
3. **未晋升调用 fail-closed**：模型直接调用未晋升的延迟工具 →
   ``VALIDATION_ERROR``（"该查询需先经检索确认可用"），不静默放行。

晋升来源 = 可信发现工具的成功结果（``tool_catalog.discovered_tools``：
``search_tools`` 的 matches、``load_skill`` 的 tools），与既有披露同源——
本模块不解析模型参数、不扫网页正文。
"""

from __future__ import annotations

import hashlib
import json
from typing import Any, Iterable, Mapping, Sequence

__all__ = [
    "PROMOTION_VERSION",
    "catalog_hash",
    "deferred_tool_names",
    "promotion_state",
    "promoted_names",
    "merge_promotions",
    "unproven_calls",
]

#: 晋升状态版本（形态变更时旧状态按空处理）。
PROMOTION_VERSION = 1


def catalog_hash(catalog: Any) -> str:
    """目录快照摘要（名字 + 完整 schema 的稳定序列化，sha256 前 16 hex）。

    目录为 ``None``（未装配）返回空串——空串不与任何晋升匹配，等价于
    "不启用晋升校验"（由调用方按需短路）。
    """
    if catalog is None:
        return ""
    entries = list(catalog.list_tools() or ())
    parts: list[dict[str, Any]] = []
    for entry in entries:
        name = entry if isinstance(entry, str) else getattr(entry, "name", "")
        descriptor = catalog.get(name) if isinstance(entry, str) else entry
        if descriptor is None:
            parts.append({"name": str(name)})
            continue
        parts.append({
            "name": str(getattr(descriptor, "name", name)),
            "description": str(getattr(descriptor, "description", "")),
            "input_schema": getattr(descriptor, "input_schema", None),
        })
    payload = json.dumps(parts, ensure_ascii=False, sort_keys=True,
                         separators=(",", ":"), default=str)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]


def deferred_tool_names(catalog: Any) -> frozenset[str]:
    """目录里声明延迟披露的工具名（``_deferred`` 是装配期常量；无则空集）。"""
    names = getattr(catalog, "_deferred", ()) if catalog is not None else ()
    return frozenset(str(name) for name in names)


def promotion_state(value: Mapping[str, Any] | None, *, current_hash: str) -> tuple[str, tuple[str, ...]]:
    """读取晋升状态并按目录 hash 归一（不匹配或形态非法 → 整体作废）。"""
    if not isinstance(value, Mapping):
        return current_hash, ()
    if int(value.get("version") or 0) != PROMOTION_VERSION:
        # 版本不符：旧状态不可信（首版为 0/缺失时也接受——兼容首写）。
        if value.get("version") not in (None, 0, PROMOTION_VERSION):
            return current_hash, ()
    if str(value.get("catalog_hash") or "") != current_hash:
        return current_hash, ()
    tools = value.get("tools")
    if not isinstance(tools, (list, tuple)):
        return current_hash, ()
    return current_hash, tuple(str(name) for name in tools if isinstance(name, str))


def merge_promotions(
    value: Mapping[str, Any] | None,
    discovered: Iterable[str],
    *,
    current_hash: str,
) -> dict[str, Any]:
    """把本步可信发现的工具并入晋升状态（目录变化时整体重置）。

    返回新的通道值；**与旧值等价时也返回新 dict**（调用方决定是否写入，
    内核按"内容是否变化"决定是否落 state，避免每步写通道）。
    """
    _hash, existing = promotion_state(value, current_hash=current_hash)
    merged = tuple(sorted(set(existing) | {str(name) for name in discovered}))
    return {"version": PROMOTION_VERSION, "catalog_hash": current_hash,
            "tools": list(merged)}


def promoted_names(value: Mapping[str, Any] | None, *, current_hash: str) -> frozenset[str]:
    """当前生效的晋升工具集合（hash 不符 → 空集）。"""
    _hash, tools = promotion_state(value, current_hash=current_hash)
    return frozenset(tools)


def unproven_calls(
    calls: Sequence[Mapping[str, Any]], *,
    promoted: frozenset[str], deferred: frozenset[str],
) -> tuple[str, ...]:
    """未晋升且属延迟披露的工具名（调用方据此 fail-closed）。"""
    offenders: list[str] = []
    for call in calls:
        name = str(call.get("name") or "")
        if name in deferred and name not in promoted and name not in offenders:
            offenders.append(name)
    return tuple(offenders)
