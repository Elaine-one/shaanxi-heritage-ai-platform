# -*- coding: utf-8 -*-
"""模型侧非遗资料只读查询工具契约（B07-C33）。

固化 ``api_v1/heritage_tools.py`` 的分支行为：

- **三种"没有"分开**：能力未装配 → ``KNOWLEDGE_DEGRADED`` 结构化错误；
  无匹配 → 成功结果 ``count=0`` + 如实说明；有结果但缺坐标 / 候选池有界
  → 结果内显式标注（``distance_available`` / ``candidates_considered``）。
- **关系切面**：起点项目的编号与名称条件必须清掉，只按起点自身的类别/
  地区查（残留在条件里会让结果恒为空——已实证的缺陷）；起点自身从结果
  剔除；``relation`` 与 ``category``/``region`` 同时给出即拒绝。
- **距离口径唯一**：邻近结果一律标 ``distance_kind=straight_line_km``，
  缺坐标不参与排序并计数；起点无坐标时不给距离、只列同地区项目。
- **参数防线**：limit 上下界、relation 取值、max_distance_km 正数。
- **目录与执行器同源**：``build_heritage_read_tools`` 的名字集合一致。
"""

from __future__ import annotations

import asyncio

import pytest

from Agent.tools.heritage_tools import (
    NEARBY_POOL_LIMIT,
    QUERY_HERITAGE_TOOL_NAME,
    QUERY_NEARBY_TOOL_NAME,
    TOOL_ITEM_LIMIT,
    TOOL_TEXT_CHAR_LIMIT,
    build_heritage_read_tools,
    build_query_heritage_tool,
    build_query_nearby_tool,
)
from Agent.core.contracts import ErrorCode
from Agent.domain.itinerary.travel_planning import (
    HeritageProjectLocation,
    HeritageProjectProfile,
    HeritageQuerySpec,
    LocationPrecision,
)
from Agent.runtime.errors import HarnessRuntimeError

_EXACT = LocationPrecision.EXACT


def _profile(index, name, category, region, introduction="简介正文"):
    return HeritageProjectProfile(
        heritage_id=f"heritage-{index}", name=name, category=category,
        region=region, introduction=introduction,
    )


def _location(index, name, category, region, longitude=None, latitude=None):
    return HeritageProjectLocation(
        heritage_id=f"heritage-{index}", name=name, category=category,
        region=region, longitude=longitude, latitude=latitude,
        precision=_EXACT if longitude is not None else LocationPrecision.REGION,
    )


class _FakeReader:
    """内存替身：按 spec 过滤，并记录每次收到的 spec（供条件断言）。"""

    def __init__(self, profiles=(), locations=()):
        self._profiles = list(profiles)
        self._locations = list(locations)
        self.calls: list[tuple[str, HeritageQuerySpec]] = []

    async def query_profiles(self, spec):
        self.calls.append(("profiles", spec))
        out = self._profiles
        if spec.heritage_id:
            out = [p for p in out if p.heritage_id == spec.heritage_id]
        if spec.name_contains:
            out = [p for p in out if spec.name_contains in p.name]
        if spec.category:
            out = [p for p in out if spec.category in p.category]
        if spec.region:
            out = [p for p in out if spec.region in p.region]
        return tuple(out[: spec.limit])

    async def query_locations(self, spec):
        self.calls.append(("locations", spec))
        out = self._locations
        if spec.heritage_id:
            out = [l for l in out if l.heritage_id == spec.heritage_id]
        if spec.name_contains:
            out = [l for l in out if spec.name_contains in l.name]
        if spec.region:
            out = [l for l in out if spec.region in l.region]
        return tuple(out[: spec.limit])


def _reader_with_data():
    """延安 3 项（其中 1 项无坐标）+ 西安 1 项 + 渭南 1 项。

    刻意让"同类别的另一个项目"在另一个地区（秦腔/华阴老腔），以及
    "同地区的另一个项目"跨距离档（延安剪纸 ~5km、陕北民歌 ~123km），
    这样两类切面和距离排序都不是靠同名项自证。
    """
    return _FakeReader(
        profiles=[
            _profile(1, "安塞腰鼓", "传统舞蹈", "陕西省延安市", "长" * 400),
            _profile(2, "延安剪纸", "传统美术", "陕西省延安市"),
            _profile(3, "秦腔", "传统戏剧", "陕西省西安市"),
            _profile(4, "陕北民歌", "传统音乐", "陕西省延安市"),
            _profile(5, "华阴老腔", "传统戏剧", "陕西省渭南市"),
        ],
        locations=[
            _location(1, "安塞腰鼓", "传统舞蹈", "陕西省延安市",
                      "109.32", "36.86"),
            _location(2, "延安剪纸", "传统美术", "陕西省延安市",
                      "109.40", "36.90"),
            _location(3, "秦腔", "传统戏剧", "陕西省西安市",
                      "108.94", "34.34"),
            _location(4, "陕北民歌", "传统音乐", "陕西省延安市",
                      "110.50", "37.50"),
            _location(9, "无坐标项目", "传统音乐", "陕西省延安市"),
        ],
    )


class TestQueryHeritage:
    def test_name_query_returns_items_with_clipped_text(self):
        reader = _reader_with_data()
        tool = build_query_heritage_tool(lambda: reader)

        result = asyncio.run(tool.func(name="腰鼓"))

        assert result["ok"] is True
        assert result["count"] == 1
        item = result["items"][0]
        assert item["heritage_id"] == "heritage-1"
        assert item["level"] == ""  # 源字段为空即空串，不渲染占位
        assert len(item["introduction"]) <= TOOL_TEXT_CHAR_LIMIT + 8
        assert item["truncated_fields"] == ["introduction"]

    def test_empty_result_is_success_not_error(self):
        tool = build_query_heritage_tool(lambda: _reader_with_data())

        result = asyncio.run(tool.func(name="查无此项目"))

        assert result["ok"] is True
        assert result["count"] == 0
        assert "没有查到" in result["note"]

    def test_relation_same_region_clears_seed_identity_filters(self):
        """回归：残留起点名称条件会让"同地区"变成"名称也相同"，结果恒空。"""
        reader = _reader_with_data()
        tool = build_query_heritage_tool(lambda: reader)

        result = asyncio.run(tool.func(name="安塞腰鼓", relation="same_region"))

        _, spec = reader.calls[-1]
        assert spec.heritage_id is None
        assert spec.name_contains is None
        assert spec.region == "陕西省延安市"
        assert [item["name"] for item in result["items"]] == [
            "延安剪纸", "陕北民歌",
        ]
        assert result["seed"] == {
            "heritage_id": "heritage-1", "name": "安塞腰鼓",
            "relation": "same_region",
        }

    def test_relation_same_category_uses_seed_category(self):
        reader = _reader_with_data()
        tool = build_query_heritage_tool(lambda: reader)

        result = asyncio.run(
            tool.func(heritage_id="heritage-3", relation="same_category"),
        )

        _, spec = reader.calls[-1]
        assert spec.category == "传统戏剧"
        # 同类别但不同地区——证明切面真的是按类别查，不是又按地区收窄。
        assert [item["name"] for item in result["items"]] == ["华阴老腔"]
        # 起点自身必须被剔除（同类别查询天然会把起点查回来）。
        assert all(item["heritage_id"] != "heritage-3"
                   for item in result["items"])

    def test_relation_without_seed_returns_honest_empty(self):
        tool = build_query_heritage_tool(lambda: _reader_with_data())

        result = asyncio.run(tool.func(name="查无此项目", relation="same_region"))

        assert result["count"] == 0
        assert "起点" in result["note"]

    def test_relation_with_seed_missing_facet_returns_honest_empty(self):
        reader = _FakeReader(
            profiles=[_profile(5, "无类别项目", "", "陕西省延安市")],
        )
        tool = build_query_heritage_tool(lambda: reader)

        result = asyncio.run(
            tool.func(heritage_id="heritage-5", relation="same_category"),
        )

        assert result["count"] == 0
        assert "没有记录类别" in result["note"]

    @pytest.mark.parametrize("extra", [{"category": "传统舞蹈"},
                                       {"region": "西安"}])
    def test_relation_with_facet_conditions_rejected(self, extra):
        tool = build_query_heritage_tool(lambda: _reader_with_data())

        with pytest.raises(HarnessRuntimeError) as excinfo:
            asyncio.run(tool.func(heritage_id="heritage-1",
                                  relation="same_region", **extra))

        assert excinfo.value.error.code is ErrorCode.VALIDATION_ERROR

    def test_capability_absent_is_structured_error(self):
        tool = build_query_heritage_tool(lambda: None)

        with pytest.raises(HarnessRuntimeError) as excinfo:
            asyncio.run(tool.func(name="腰鼓"))

        assert excinfo.value.error.code is ErrorCode.KNOWLEDGE_DEGRADED
        assert "未装配" in excinfo.value.error.message

    @pytest.mark.parametrize("limit", [0, -1, TOOL_ITEM_LIMIT + 1, "3", True])
    def test_invalid_limit_rejected(self, limit):
        tool = build_query_heritage_tool(lambda: _reader_with_data())

        with pytest.raises(HarnessRuntimeError) as excinfo:
            asyncio.run(tool.func(name="腰鼓", limit=limit))

        assert excinfo.value.error.code is ErrorCode.VALIDATION_ERROR

    def test_invalid_relation_rejected(self):
        tool = build_query_heritage_tool(lambda: _reader_with_data())

        with pytest.raises(HarnessRuntimeError):
            asyncio.run(tool.func(heritage_id="heritage-1", relation="same_x"))

    def test_descriptor_shape(self):
        descriptor = build_query_heritage_tool(lambda: None).descriptor

        assert descriptor.name == QUERY_HERITAGE_TOOL_NAME
        assert descriptor.idempotent is True
        assert descriptor.retryable is True
        assert descriptor.input_schema["properties"]["limit"]["maximum"] == (
            TOOL_ITEM_LIMIT
        )
        assert "required" not in descriptor.input_schema


class TestQueryNearby:
    def test_ranked_by_straight_line_distance(self):
        tool = build_query_nearby_tool(lambda: _reader_with_data())

        result = asyncio.run(tool.func(heritage_id="heritage-1"))

        assert result["distance_available"] is True
        assert result["distance_kind"] == "straight_line_km"
        # 跨地区的秦腔（更近但不在候选池）不在结果里——有界近似须由
        # candidates_considered 如实暴露，见 test_pool_scope_is_reported。
        assert [item["name"] for item in result["items"]] == [
            "延安剪纸", "陕北民歌",
        ]
        distances = [item["distance_km"] for item in result["items"]]
        assert distances == sorted(distances)
        assert distances[0] < 10 and distances[1] > 100
        # 缺坐标的候选不参与排序，且要如实计数。
        assert result["unrankable_count"] == 1

    def test_pool_scope_is_reported(self):
        tool = build_query_nearby_tool(lambda: _reader_with_data())

        result = asyncio.run(tool.func(name="安塞腰鼓"))

        # 候选池 = 同地区项目（延安 3 项，含起点自身与无坐标项），
        # 跨地区的秦腔不在池内——这一点必须让模型看得见。
        assert result["candidates_considered"] == 4
        assert str(NEARBY_POOL_LIMIT) in result["candidates_scope"]
        assert "陕西省延安市" in result["candidates_scope"]

    def test_max_distance_filters(self):
        tool = build_query_nearby_tool(lambda: _reader_with_data())

        result = asyncio.run(
            tool.func(heritage_id="heritage-1", max_distance_km=50),
        )

        # 陕北民歌 ~123km 被上限挡掉；被挡掉不等于"没有"。
        assert [item["name"] for item in result["items"]] == ["延安剪纸"]
        assert result["max_distance_km"] == 50.0

    def test_seed_without_coords_refuses_distance(self):
        tool = build_query_nearby_tool(lambda: _reader_with_data())

        result = asyncio.run(tool.func(heritage_id="heritage-9"))

        assert result["distance_available"] is False
        assert all(item["distance_km"] is None for item in result["items"])
        assert "不要为它们编造距离" in result["note"]
        assert "heritage-9" not in [i["heritage_id"] for i in result["items"]]
        assert result["count"] == 3  # 同地区其余项照常列出，只是不给距离

    def test_seed_not_found_is_honest_empty(self):
        tool = build_query_nearby_tool(lambda: _reader_with_data())

        result = asyncio.run(tool.func(name="查无此项目"))

        assert result["count"] == 0
        assert "没有找到该项目" in result["note"]

    def test_missing_seed_argument_rejected(self):
        tool = build_query_nearby_tool(lambda: _reader_with_data())

        with pytest.raises(HarnessRuntimeError) as excinfo:
            asyncio.run(tool.func())

        assert excinfo.value.error.code is ErrorCode.VALIDATION_ERROR

    @pytest.mark.parametrize("value", [0, -3, "5", True])
    def test_invalid_max_distance_rejected(self, value):
        tool = build_query_nearby_tool(lambda: _reader_with_data())

        with pytest.raises(HarnessRuntimeError):
            asyncio.run(tool.func(heritage_id="heritage-1",
                                  max_distance_km=value))

    def test_capability_absent_is_structured_error(self):
        tool = build_query_nearby_tool(lambda: None)

        with pytest.raises(HarnessRuntimeError) as excinfo:
            asyncio.run(tool.func(heritage_id="heritage-1"))

        assert excinfo.value.error.code is ErrorCode.KNOWLEDGE_DEGRADED


class TestHeritageReadToolsBundle:
    def test_descriptors_and_tools_share_the_same_names(self):
        bundle = build_heritage_read_tools(lambda: _reader_with_data())

        assert [d.name for d in bundle.descriptors] == [
            QUERY_HERITAGE_TOOL_NAME, QUERY_NEARBY_TOOL_NAME,
        ]
        assert [t.descriptor.name for t in bundle.tools] == [
            QUERY_HERITAGE_TOOL_NAME, QUERY_NEARBY_TOOL_NAME,
        ]

    def test_empty_bundle_has_no_half_assembly(self):
        from Agent.tools.heritage_tools import HeritageReadTools

        bundle = HeritageReadTools()

        assert bundle.descriptors == ()
        assert bundle.tools == ()
