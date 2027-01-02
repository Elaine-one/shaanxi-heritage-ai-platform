"""Curated Neo4j project facts for planning, reports and bounded knowledge queries."""
from __future__ import annotations

import asyncio
import json
from typing import Mapping, Sequence

from Agent.core.contracts import HarnessRuntimeError
from Agent.domain.itinerary.place_identity import parse_coordinate_pair
from Agent.domain.itinerary.travel_planning import (
    HeritageProjectLocation, HeritageProjectProfile, HeritageQuerySpec,
    LocationPrecision, LocationSource, validate_heritage_id, validate_media_path,
)
from .neo4j_reader import GraphReadError, Neo4jHeritageGraphReader

_TEXT_COLUMN_MAP = (
    ("category", "category"),
    ("level", "level"),
    ("batch", "batch"),
    ("region", "region"),
    ("description", "introduction"),
    ("value", "value"),
    ("features", "features"),
    ("history", "history"),
    ("inheritors", "inheritors"),
    ("protection_measures", "protection"),
    ("related_works", "related_works"),
    # ``status`` 在业务库承载的是「存续状况」叙述文本（非发布开关）。
    ("status", "transmission_status"),
)

#: 图集上限（超出部分不进入候选/报告；仅截断展示，不改事实源）。
MAX_IMAGE_PATHS = 6


def _text(value: object) -> str:
    """文本列转领域字符串；NULL 为空，其他标量按原值转换。"""
    if value is None:
        return ""
    if isinstance(value, bytes):
        return value.decode("utf-8", errors="replace")
    return value if isinstance(value, str) else str(value)


def _image_path(value: object) -> str:
    """单图路径：非法形态返回空串（该项无图），不炸整行。"""
    path = _text(value)
    if not path:
        return ""
    try:
        return validate_media_path(path, "项目主图路径")
    except (HarnessRuntimeError, KeyError, TypeError, ValueError):
        return ""


def _image_paths(value: object) -> tuple[str, ...]:
    """JSON 图集列 → 站内路径元组（非法项跳过；保持源序、去重）。"""
    if value is None:
        return ()
    if isinstance(value, (bytes, bytearray)):
        value = value.decode("utf-8", errors="replace")
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except (TypeError, ValueError):
            return ()
    if not isinstance(value, (list, tuple)):
        return ()
    paths: list[str] = []
    seen: set[str] = set()
    for item in value:
        path = _image_path(item)
        if path and path not in seen:
            seen.add(path)
            paths.append(path)
        if len(paths) >= MAX_IMAGE_PATHS:
            break
    return tuple(paths)


def profile_from_row(row: Mapping) -> HeritageProjectProfile | None:
    """Map curated public fields; malformed media paths are omitted."""
    values: dict[str, str] = {}
    try:
        for column, field in _TEXT_COLUMN_MAP:
            values[field] = _text(row.get(column))
        return HeritageProjectProfile(
            heritage_id=f"heritage-{row['id']}",
            name=_text(row.get("name")),
            main_image_path=_image_path(row.get("main_image_url")),
            image_paths=_image_paths(row.get("gallery_image_urls")),
            **values,
        )
    except (HarnessRuntimeError, KeyError, TypeError, ValueError):
        return None


def location_from_row(row: Mapping) -> HeritageProjectLocation | None:
    """Map a curated location without inventing missing coordinates."""
    heritage_id = f"heritage-{row['id']}"
    # 文化分布点绝不能成为导航坐标。只有显式核实的目的地可进入距离与路线工具。
    coords = None
    if (row.get("navigation") is True and row.get("precision") == "exact"
            and row.get("coordinate_system") == "GCJ-02"):
        coords = parse_coordinate_pair(row.get("longitude"), row.get("latitude"))
    try:
        return HeritageProjectLocation(
            heritage_id=heritage_id,
            name=str(row.get("name") or ""),
            region=str(row.get("region") or ""),
            category=str(row.get("category") or ""),
            source=LocationSource.KNOWLEDGE_BASE,
            longitude=str(coords[0]) if coords else None,
            latitude=str(coords[1]) if coords else None,
            precision=LocationPrecision.EXACT if coords else LocationPrecision.REGION,
        )
    except (HarnessRuntimeError, KeyError, TypeError, ValueError):
        # 单行数据不合法不炸整体：缺席处理（调用方生成待确认项）。
        return None


class GraphHeritageProjectReader:
    """Implement existing project fact ports using the curated graph only."""

    def __init__(self, graph: Neo4jHeritageGraphReader | None):
        self._graph = graph

    async def _rows(self, **filters):
        if self._graph is None:
            raise GraphReadError("项目知识未配置")
        rows = await asyncio.to_thread(self._graph.read_projects, **filters)
        if not isinstance(rows, list) or any(not isinstance(row, Mapping) or not isinstance(row.get("project"), Mapping) for row in rows):
            raise GraphReadError("项目知识返回结构无效")
        return [row["project"] for row in rows]

    async def _by_ids(self, heritage_ids):
        ids = sorted({int(validate_heritage_id(key).split("-", 1)[1]) for key in heritage_ids})
        rows = []
        for offset in range(0, len(ids), 2000):
            batch = ids[offset:offset + 2000]
            rows.extend(await self._rows(ids=batch, limit=len(batch)))
        return rows

    async def read_locations(self, heritage_ids: Sequence[str]):
        rows = await self._by_ids(heritage_ids)
        return {item.heritage_id: item for row in rows if (item := location_from_row(row)) is not None}

    async def read_profiles(self, heritage_ids: Sequence[str]):
        rows = await self._by_ids(heritage_ids)
        return {item.heritage_id: item for row in rows if (item := profile_from_row(row)) is not None}

    async def query_profiles(self, spec: HeritageQuerySpec):
        rows = await self._rows(**self._filters(spec))
        return tuple(item for row in rows if (item := profile_from_row(row)) is not None)

    async def query_locations(self, spec: HeritageQuerySpec):
        rows = await self._rows(**self._filters(spec))
        return tuple(item for row in rows if (item := location_from_row(row)) is not None)

    async def query_location_seeds(self, spec: HeritageQuerySpec):
        """Preserve missing locations so an ambiguous name cannot resolve by accident."""
        rows = await self._rows(**self._filters(spec))
        return tuple(location_from_row(row) for row in rows)

    async def query_city_locations(self, region: str):
        """An administrative or historical association does not imply proximity."""
        rows = await self._rows(ids=None, name=None, region=region, region_scope="display",
                                region_match="any", limit=200)
        return tuple(item for row in rows if (item := location_from_row(row)) is not None)

    @staticmethod
    def _filters(spec):
        return {"ids": [int(spec.heritage_id.split("-", 1)[1])] if spec.heritage_id else None,
                "name": spec.name_contains, "category": spec.category,
                "region": spec.region, "limit": spec.limit}

    async def list_published_heritage_ids(self):
        if self._graph is None:
            raise GraphReadError("项目知识未配置")
        return await asyncio.to_thread(self._graph.project_ids)
