# -*- coding: utf-8 -*-
"""模型侧非遗资料**只读**查询工具（B07-C33）：``query_heritage`` /
``query_nearby``。

定位：canonical 此前只有三个**改状态**的工具（``ask_user`` /
``update_draft`` / ``start_planning``），模型手上没有任何读工具——非遗资料
只在 Run 开始时经 ``knowledge_retrieval`` 注入一次，"再查一眼"做不到。
本模块补上这一面，并把读写边界钉死：

- **只读、幂等、可重试**：两个工具都不写任何存储、不产生业务副作用，
  行数经 ``HeritageQuerySpec`` 硬约束；重复调用结果一致。
- **数据来源唯一**：只走 :class:`HeritageQueryReader`（heritage_db 只读
  allow-list adapter）。不读旧栈、不读旧 Chroma、不新增连接或全局单例。
- **三种"没有"必须分开说**（否则模型会把未知说成已知）：
  1. **能力未装配**（组合根没接 reader）→ 结构化错误，明确告诉模型
     "查不了"，它应当据此不回答而不编造；
  2. **没有匹配结果** → 正常成功结果 + ``count=0``，如实说"没找到"；
  3. **有结果但缺坐标 / 候选池有界** → 结果里显式标注
     （``distance_available=false`` / ``candidates_considered`` /
      ``note``），距离一律标 ``distance_kind=straight_line_km``——
     球面直线距离**不是**车程，不得被当作行驶距离呈现。
- **长文截断发生在这一层**：领域对象承载原样正文（"摘取长度由呈现层
  决定"），面向模型的呈现层就是本模块：单字段截到
  :data:`TOOL_TEXT_CHAR_LIMIT` 字并标注 ``truncated_fields``。
- **不做的**：不暴露写路径（改草稿仍走 ``update_draft`` 单一入口）、
  不做推荐排序（推荐须由确定规则给出，不让模型即兴）、不返回站内图片
  路径（对话里渲染不了，报告侧另有通路）。

无全局状态：reader 经 ``reader_resolver`` 惰性解析（与 ``update_draft``
的存储依赖同一约定），组合根完成装配后填充。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable

from Agent.core.contracts import ErrorCode, ToolDescriptor
from Agent.domain.itinerary.travel_planning import (
    DEFAULT_QUERY_LIMIT,
    HeritageProjectLocation,
    HeritageProjectProfile,
    HeritageQueryReader,
    HeritageQuerySpec,
)
from Agent.domain.itinerary.travel_planner_engine import rank_by_distance
from Agent.runtime import HarnessRuntimeError
from Agent.runtime.tools import AsyncTool

__all__ = [
    "QUERY_HERITAGE_TOOL_NAME",
    "QUERY_NEARBY_TOOL_NAME",
    "HeritageReadTools",
    "build_heritage_read_tools",
    "build_query_heritage_descriptor",
    "build_query_heritage_tool",
    "build_query_nearby_descriptor",
    "build_query_nearby_tool",
]

QUERY_HERITAGE_TOOL_NAME = "query_heritage"
QUERY_NEARBY_TOOL_NAME = "query_nearby"

#: 单字段送给模型的字符上限（超出截断并标注）。
TOOL_TEXT_CHAR_LIMIT = 160

#: 面向模型的单次返回条数上限。与 ``MAX_QUERY_LIMIT``（数据暴露边界，
#: 服务邻近代的候选池）是两件事：这里管的是**上下文占用**。
TOOL_ITEM_LIMIT = 10

#: 邻近查询的候选池规模（同地区项目按 id 升序取前 N 个参与距离排序）。
#: 这是有界近似：跨地区的更近项目不在池内，故结果里如实标注范围。
NEARBY_POOL_LIMIT = 200

_RELATIONS = ("same_category", "same_region")

_PROFILE_TEXT_FIELDS = (
    "introduction", "value", "features", "history", "inheritors",
    "protection", "related_works", "transmission_status",
)

_QUERY_HERITAGE_DESCRIPTION = (
    "查询陕西非遗项目的公开资料（只读，不会改动规划草稿）。"
    "问项目详情、按名称/类别/地区找项目、或问「还有哪些同类/同地区的项目」"
    "时用它。\n"
    "参数：heritage_id（精确编号，形如 heritage-12）、name（名称片段）、"
    "category（类别片段，如「传统舞蹈」）、region（地区片段，如「西安」）、"
    "relation（same_category 同类别 / same_region 同地区，"
    "须与 heritage_id 或 name 一起给出作为起点项目，且不要再给 "
    "category/region）、limit（条数，最多 "
    + str(TOOL_ITEM_LIMIT) + " 条）。\n"
    "返回项目资料：级别、批次、类别、地区、简介、价值、特色、历史、"
    "代表性传承人、保护措施、相关作品、存续状况（长文会截断标注）。\n"
    "**查不到就说查不到**：返回 count=0 表示库中没有匹配项，"
    "不要据此臆造项目。"
)

_QUERY_NEARBY_DESCRIPTION = (
    "查询某个非遗项目的邻近项目（只读）。问「附近还有什么」「顺路能去哪」"
    "时用它。\n"
    "参数：heritage_id 或 name（起点项目，二选一必填）、limit（条数，最多 "
    + str(TOOL_ITEM_LIMIT) + " 条）、max_distance_km（距离上限，可选）。\n"
    "返回按距离升序排列的邻近项目及各自距离，**距离是两坐标之间的球面"
    "直线距离（straight_line_km），不是行车距离或耗时**——不要把它说成"
    "车程。若起点项目在库中只有地区信息没有坐标，结果会明确标注"
    "distance_available=false 并只列同地区项目；若结果标注了"
    "candidates_considered，说明只在同地区的前若干项目里做了排序，"
    "跨地区更近的项目可能不在结果中。缺失的信息照实说明，不要补一个"
    "看起来合理的距离。"
)


def _capability_error() -> HarnessRuntimeError:
    """能力未装配（不是"查不到"）：模型须据此停止断言而非编造。"""
    return HarnessRuntimeError.from_error(
        code=ErrorCode.KNOWLEDGE_DEGRADED,
        message="非遗资料查询能力未装配，本次无法查询资料库",
    )


def _resolve_reader(resolver: Callable[[], Any]) -> HeritageQueryReader:
    reader = resolver()
    if reader is None:
        raise _capability_error()
    return reader


def _clip(value: Any) -> tuple[str, bool]:
    """长文截断（返回正文与是否截断过）。"""
    text = value if isinstance(value, str) else ("" if value is None else str(value))
    if len(text) <= TOOL_TEXT_CHAR_LIMIT:
        return text, False
    return text[:TOOL_TEXT_CHAR_LIMIT] + "…（已截断）", True


def _profile_item(profile: HeritageProjectProfile) -> dict[str, Any]:
    item: dict[str, Any] = {
        "heritage_id": profile.heritage_id,
        "name": profile.name,
        "category": profile.category,
        "level": profile.level,
        "batch": profile.batch,
        "region": profile.region,
    }
    truncated: list[str] = []
    for field in _PROFILE_TEXT_FIELDS:
        text, was_clipped = _clip(getattr(profile, field))
        item[field] = text
        if was_clipped:
            truncated.append(field)
    if truncated:
        item["truncated_fields"] = truncated
    return item


def _profile_item_full(profile: HeritageProjectProfile) -> dict[str, Any]:
    """研究 owner 的原样全文；只进入持久化记录，不进模型即时结果。"""
    item: dict[str, Any] = {
        "heritage_id": profile.heritage_id,
        "name": profile.name,
        "category": profile.category,
        "level": profile.level,
        "batch": profile.batch,
        "region": profile.region,
    }
    for field in _PROFILE_TEXT_FIELDS:
        item[field] = getattr(profile, field)
    return item


def _location_item(location: HeritageProjectLocation) -> dict[str, Any]:
    return {
        "heritage_id": location.heritage_id,
        "name": location.name,
        "category": location.category,
        "region": location.region,
    }


def _validate_common(**values: Any) -> dict[str, Any]:
    """公共参数收敛：limit 与 relation 的合法性在进入领域前判定。"""
    raw_limit = values.get("limit")
    if raw_limit is None:
        limit = DEFAULT_QUERY_LIMIT
    elif isinstance(raw_limit, bool) or not isinstance(raw_limit, int):
        raise HarnessRuntimeError.from_error(
            code=ErrorCode.VALIDATION_ERROR, message="limit 必须为整数",
        )
    else:
        limit = raw_limit
    if not 1 <= limit <= TOOL_ITEM_LIMIT:
        raise HarnessRuntimeError.from_error(
            code=ErrorCode.VALIDATION_ERROR,
            message=f"limit 必须在 1~{TOOL_ITEM_LIMIT} 之间",
        )
    relation = values.get("relation")
    if relation is not None and relation not in _RELATIONS:
        raise HarnessRuntimeError.from_error(
            code=ErrorCode.VALIDATION_ERROR,
            message="relation 只支持 same_category 或 same_region",
        )
    return {"limit": limit, "relation": relation}


def _seed_spec(heritage_id: Any, name: Any) -> HeritageQuerySpec:
    """起点项目条件（编号优先于名称）。缺参数即拒绝，不猜。"""
    if heritage_id:
        return HeritageQuerySpec(heritage_id=heritage_id, limit=1)
    if name:
        return HeritageQuerySpec(name_contains=name, limit=1)
    raise HarnessRuntimeError.from_error(
        code=ErrorCode.VALIDATION_ERROR,
        message="需要给出 heritage_id 或 name",
    )


# ── query_heritage ────────────────────────────────────────────────────────

def build_query_heritage_descriptor() -> ToolDescriptor:
    return ToolDescriptor(
        name=QUERY_HERITAGE_TOOL_NAME,
        description=_QUERY_HERITAGE_DESCRIPTION,
        input_schema={
            "type": "object",
            "properties": {
                "heritage_id": {
                    "type": "string",
                    "description": "项目编号，形如 heritage-12（精确匹配）",
                },
                "name": {
                    "type": "string",
                    "description": "项目名称片段（包含匹配，如「腰鼓」）",
                },
                "category": {
                    "type": "string",
                    "description": "类别片段（包含匹配，如「传统舞蹈」）",
                },
                "region": {
                    "type": "string",
                    "description": "地区片段（包含匹配，如「西安」）",
                },
                "relation": {
                    "type": "string",
                    "enum": list(_RELATIONS),
                    "description": (
                        "关系切面：same_category 取同类别项目，"
                        "same_region 取同地区项目；须与 heritage_id 或 "
                        "name 一起给出作为起点"
                    ),
                },
                "limit": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": TOOL_ITEM_LIMIT,
                    "description": f"返回条数（默认 {DEFAULT_QUERY_LIMIT}）",
                },
            },
        },
        timeout_seconds=10,
        idempotent=True,
        retryable=True,
    )


def build_query_heritage_tool(
    reader_resolver: Callable[[], Any],
) -> AsyncTool:
    """构造 ``query_heritage`` 可执行工具（只读）。"""
    descriptor = build_query_heritage_descriptor()

    async def _query_heritage(
        heritage_id: str | None = None,
        name: str | None = None,
        category: str | None = None,
        region: str | None = None,
        relation: str | None = None,
        limit: int | None = None,
    ) -> dict[str, Any]:
        common = _validate_common(limit=limit, relation=relation)
        reader = _resolve_reader(reader_resolver)
        resolved_limit = common["limit"]

        spec_kwargs: dict[str, Any] = {
            "heritage_id": heritage_id,
            "name_contains": name,
            "category": category,
            "region": region,
            "limit": resolved_limit,
        }
        seed: HeritageProjectProfile | None = None
        if common["relation"] is not None:
            if category or region:
                # 关系切面自己定义了要按哪个字段查；再叠加 category/region
                # 会变成"同类别且类别是另一个值"这类自相矛盾的条件。
                raise HarnessRuntimeError.from_error(
                    code=ErrorCode.VALIDATION_ERROR,
                    message="relation 与 category/region 不能同时给出",
                )
            # 先取起点项目，再把它自己的类别/地区当作条件——不让模型自报
            # seed 的类别，避免"同名不同类"被静默用错。
            seeds = await reader.query_profiles(
                _seed_spec(heritage_id, name),
            )
            seed = seeds[0] if seeds else None
            if seed is None:
                return {
                    "ok": True, "count": 0, "items": [],
                    "note": "没有找到作为起点的项目，无法按关系查询",
                }
            # 起点的编号与名称条件必须清掉：留着就变成"名称也相同"，
            # 结果恒为空（只剩起点自己，而起点还要剔除）。
            spec_kwargs["heritage_id"] = None
            spec_kwargs["name_contains"] = None
            if common["relation"] == "same_category":
                if not seed.category:
                    return {
                        "ok": True, "count": 0, "items": [],
                        "seed": {"heritage_id": seed.heritage_id,
                                 "name": seed.name},
                        "note": "起点项目没有记录类别，无法查询同类项目",
                    }
                spec_kwargs["category"] = seed.category
            else:
                if not seed.region:
                    return {
                        "ok": True, "count": 0, "items": [],
                        "seed": {"heritage_id": seed.heritage_id,
                                 "name": seed.name},
                        "note": "起点项目没有记录地区，无法查询同地区项目",
                    }
                spec_kwargs["region"] = seed.region
            # 起点自身要排除，但条件是"类别/地区相等"，多取一条再剔除。
            spec_kwargs["limit"] = min(resolved_limit + 1, TOOL_ITEM_LIMIT + 1)

        profiles = await reader.query_profiles(HeritageQuerySpec(**spec_kwargs))
        if seed is not None:
            profiles = [p for p in profiles if p.heritage_id != seed.heritage_id]
        profiles = profiles[:resolved_limit]
        items = [_profile_item(p) for p in profiles]
        full_items = [_profile_item_full(p) for p in profiles]

        result: dict[str, Any] = {
            "ok": True,
            "count": len(items),
            "items": items,
            "text_limit_per_field": TOOL_TEXT_CHAR_LIMIT,
            # 完整原文交给 capture wrapper 持久化；模型即时结果只看到
            # 有界字段，引用时仍可用 read_thread_research(view="text") 回读。
            "_full_result": {"ok": True, "count": len(full_items), "items": full_items},
        }
        if seed is not None:
            result["seed"] = {
                "heritage_id": seed.heritage_id, "name": seed.name,
                "relation": common["relation"],
            }
        if not items:
            result["note"] = (
                "资料库中没有匹配的项目——如实告诉用户没有查到，"
                "不要凭印象补充项目名称或细节。"
            )
        return result

    return AsyncTool(descriptor=descriptor, func=_query_heritage)


# ── query_nearby ──────────────────────────────────────────────────────────

def build_query_nearby_descriptor() -> ToolDescriptor:
    return ToolDescriptor(
        name=QUERY_NEARBY_TOOL_NAME,
        description=_QUERY_NEARBY_DESCRIPTION,
        input_schema={
            "type": "object",
            "properties": {
                "heritage_id": {
                    "type": "string",
                    "description": "起点项目编号，形如 heritage-12",
                },
                "name": {
                    "type": "string",
                    "description": "起点项目名称片段（包含匹配）",
                },
                "limit": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": TOOL_ITEM_LIMIT,
                    "description": f"返回条数（默认 {DEFAULT_QUERY_LIMIT}）",
                },
                "max_distance_km": {
                    "type": "number",
                    "description": "距离上限（公里，可选；超出不返回）",
                },
            },
        },
        timeout_seconds=10,
        idempotent=True,
        retryable=True,
    )


def build_query_nearby_tool(
    reader_resolver: Callable[[], Any],
) -> AsyncTool:
    """构造 ``query_nearby`` 可执行工具（只读；距离口径唯一）。"""
    descriptor = build_query_nearby_descriptor()

    async def _query_nearby(
        heritage_id: str | None = None,
        name: str | None = None,
        limit: int | None = None,
        max_distance_km: float | None = None,
    ) -> dict[str, Any]:
        common = _validate_common(limit=limit)
        resolved_limit = common["limit"]
        if max_distance_km is not None:
            if isinstance(max_distance_km, bool) or not isinstance(
                max_distance_km, (int, float),
            ):
                raise HarnessRuntimeError.from_error(
                    code=ErrorCode.VALIDATION_ERROR,
                    message="max_distance_km 必须为数字",
                )
            if max_distance_km <= 0:
                raise HarnessRuntimeError.from_error(
                    code=ErrorCode.VALIDATION_ERROR,
                    message="max_distance_km 必须大于 0",
                )
        reader = _resolve_reader(reader_resolver)

        seeds = await reader.query_locations(_seed_spec(heritage_id, name))
        if not seeds:
            return {
                "ok": True, "count": 0, "items": [],
                "note": "没有找到该项目，无法查询邻近项目（如库中确实没有，"
                        "如实说明即可）",
            }
        seed = seeds[0]
        seed_brief = {
            "heritage_id": seed.heritage_id, "name": seed.name,
            "region": seed.region,
        }
        pool = await reader.query_locations(
            HeritageQuerySpec(region=seed.region, limit=NEARBY_POOL_LIMIT),
        ) if seed.region else ()

        base: dict[str, Any] = {
            "ok": True,
            "found": True,
            "seed": seed_brief,
            "candidates_considered": len(pool),
            "candidates_scope": (
                f"同地区（{seed.region}）前 {NEARBY_POOL_LIMIT} 个项目"
                if seed.region else "同地区（起点项目无地区信息）"
            ),
        }
        if seed.longitude is None or seed.latitude is None:
            # 起点只有地区粒度：给不出距离就不给，只列同地区项目。
            items = [
                {**_location_item(other), "distance_km": None}
                for other in pool if other.heritage_id != seed.heritage_id
            ][:resolved_limit]
            base.update({
                "count": len(items),
                "items": items,
                "distance_available": False,
                "note": "起点项目在资料库中只有地区信息、没有坐标，"
                        "无法计算距离：下面只列出同地区项目，"
                        "**不要为它们编造距离或车程**。",
            })
            return base

        ranking = rank_by_distance(
            seed, pool, limit=resolved_limit, max_distance_km=max_distance_km,
        )
        items = [
            {**_location_item(location), "distance_km": round(distance, 1)}
            for location, distance in ranking.ranked
        ]
        base.update({
            "count": len(items),
            "items": items,
            "distance_available": True,
            "distance_kind": "straight_line_km",
            "unrankable_count": len(ranking.unrankable),
            "note": "distance_km 是两点之间的球面直线距离，"
                    "**不是行车距离/耗时**；提及出行时间须说明需另行规划。",
        })
        if max_distance_km is not None:
            base["max_distance_km"] = float(max_distance_km)
        return base

    return AsyncTool(descriptor=descriptor, func=_query_nearby)


# ── 装配入口 ──────────────────────────────────────────────────────────────

@dataclass(frozen=True)
class HeritageReadTools:
    """只读查询工具包：描述符（模型 schema + allowed_tools）与可执行工具。

    两者必须同源装配——目录里有而执行器没有，模型会调到一个必然报
    "工具不存在"的名字。
    """

    descriptors: tuple[ToolDescriptor, ...] = ()
    tools: tuple[AsyncTool, ...] = ()


def build_heritage_read_tools(
    reader_resolver: Callable[[], Any],
) -> HeritageReadTools:
    """构造两个只读工具（描述符与实现同源）。"""
    query_heritage = build_query_heritage_tool(reader_resolver)
    query_nearby = build_query_nearby_tool(reader_resolver)
    return HeritageReadTools(
        descriptors=(query_heritage.descriptor, query_nearby.descriptor),
        tools=(query_heritage, query_nearby),
    )
