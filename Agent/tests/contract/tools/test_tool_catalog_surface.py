# -*- coding: utf-8 -*-
"""工具目录的装配表面契约：延迟工具目录与 ``search_tools``。

只锁定当前生产使用的工具目录能力：延迟工具注册/检索、目录元数据与
``search_tools`` 的暴露范围及描述一致性。
"""
import asyncio
import json

import pytest

class TestDeferredToolCatalog:
    """工具延迟加载：低频工具只暴露名字，核心工具常驻。

 21 个工具的完整 input_schema 每步重发约 5.3k est tokens，而其中多数工具在
 一次 Run 里不会被调用。延迟加载把这部分成本从"每步固定"变成"按需一次"。
 """

    def test_core_tools_always_expose_full_schema(self):
        from Agent.runtime.tooling.tool_catalog import StaticToolCatalog
        from Agent.tools.agent_tools import (
            build_ask_user_descriptor, build_update_draft_descriptor,
        )

        catalog = StaticToolCatalog(
            [build_ask_user_descriptor(), build_update_draft_descriptor()],
            deferred=("update_draft",),
        )
        entries = list(catalog.list_tools())
        # 未列入 deferred 的必须给完整描述符（模型据此知道怎么调）
        assert any(getattr(e, "name", None) == "ask_user" for e in entries)
        # 列入 deferred 的只给名字
        assert "update_draft" in entries
        assert all(getattr(e, "name", None) != "update_draft" for e in entries)

    def test_deferred_tool_schema_is_still_fetchable(self):
        from Agent.runtime.tooling.tool_catalog import StaticToolCatalog
        from Agent.tools.agent_tools import build_update_draft_descriptor

        catalog = StaticToolCatalog(
            [build_update_draft_descriptor()], deferred=("update_draft",))
        descriptor = catalog.get("update_draft")
        assert descriptor is not None and descriptor.name == "update_draft"
        assert descriptor.input_schema  # schema 仍可取，只是不常驻

    def test_unknown_tool_returns_none(self):
        from Agent.runtime.tooling.tool_catalog import StaticToolCatalog
        assert StaticToolCatalog([]).get("no-such-tool") is None

    def test_duplicate_names_rejected(self):
        import pytest
        from Agent.runtime.tooling.tool_catalog import StaticToolCatalog
        from Agent.tools.agent_tools import build_ask_user_descriptor

        with pytest.raises(Exception, match="重复名称"):
            StaticToolCatalog([build_ask_user_descriptor(), build_ask_user_descriptor()])


class TestSearchToolsTool:
    """``search_tools``：模型按需拉取工具 schema，只读。"""

    def test_multi_word_purpose_query_finds_deferred_tools(self):
        """真实现场：整串子串匹配让模型查不到按用途描述的工具。

 模型按 "地图 地点 搜索 周边 交通 路线 天气" 搜索时必须命中相关工具，
 否则延迟加载的工具事实上不可发现，模型会放弃继续。
 """
        from Agent.core.contracts import ToolDescriptor
        from Agent.runtime.tooling.tool_catalog import StaticToolCatalog
        from Agent.tools.skill_tools import build_search_tools_tool

        def descriptor(name, description):
            return ToolDescriptor(
                name=name, description=description,
                input_schema={"type": "object", "properties": {}},
                timeout_seconds=5, idempotent=True)

        catalog = StaticToolCatalog([
            descriptor("lookup_travel_places", "按关键词检索地图上的具体地点"),
            descriptor("lookup_travel_route", "查询两点之间的驾车路线与耗时"),
            descriptor("query_heritage", "按类别/地区查询非遗项目"),
        ])
        result = asyncio.run(build_search_tools_tool(catalog).func(
            query="地图 地点 搜索 周边 交通 路线 天气"))
        names = [match["name"] for match in result["matches"]]
        assert "lookup_travel_places" in names, names
        assert "lookup_travel_route" in names, names
        assert "query_heritage" not in names, names

    def test_returns_matching_schema(self):
        from Agent.runtime.tooling.tool_catalog import StaticToolCatalog
        from Agent.tools.agent_tools import build_update_draft_descriptor
        from Agent.tools.skill_tools import build_search_tools_tool

        catalog = StaticToolCatalog([build_update_draft_descriptor()])
        result = asyncio.run(
            build_search_tools_tool(catalog).func(query="update_draft"))
        # 目录本身不是工具：search_tools 接收的是 catalog，不是 descriptor
        assert result["matches"], "按工具名应命中"
        assert result["matches"][0]["name"] == "update_draft"
        assert result["matches"][0]["input_schema"]

    def test_no_match_returns_empty_list(self):
        from Agent.runtime.tooling.tool_catalog import StaticToolCatalog
        from Agent.tools.skill_tools import build_search_tools_tool

        result = asyncio.run(
            build_search_tools_tool(StaticToolCatalog([])).func(query="不存在的东西"))
        assert result["matches"] == []

    def test_absent_catalog_fails_closed(self):
        from Agent.core.contracts import ErrorCode
        from Agent.runtime import HarnessRuntimeError
        from Agent.tools.skill_tools import build_search_tools_tool

        with pytest.raises(HarnessRuntimeError) as exc:
            asyncio.run(build_search_tools_tool(None).func(query="x"))
        assert exc.value.code is ErrorCode.VALIDATION_ERROR


def test_search_tools_in_mixed_catalog_only_searches_deferred_tools():
    """带延迟目录时，常驻工具已在工具列表里，search_tools 不再重复返回其 schema。"""
    from Agent.core.contracts import ToolDescriptor
    from Agent.runtime.tooling.tool_catalog import StaticToolCatalog
    from Agent.tools.skill_tools import build_search_tools_tool

    def descriptor(name, description):
        return ToolDescriptor(
            name=name, description=description,
            input_schema={"type": "object", "properties": {}},
            timeout_seconds=5, idempotent=True)

    catalog = StaticToolCatalog([
        descriptor("ask_user", "向用户提问并确认需求"),
        descriptor("query_heritage", "按名称查询非遗项目"),
    ], deferred=("query_heritage",))
    result = asyncio.run(build_search_tools_tool(catalog).func(query="提问 项目"))
    names = [row["name"] for row in result["matches"]]
    assert "query_heritage" in names
    assert "ask_user" not in names


def test_search_tools_description_declares_deferred_scope():
    """描述与实现一致：混合目录下只搜延迟工具，常驻工具无需搜索。

    描述若宣称"搜索可用工具"会诱导模型搜索常驻工具名而零命中、多耗一轮。
    """
    from Agent.tools.skill_tools import build_search_tools_descriptor

    description = build_search_tools_descriptor().description
    assert "延迟" in description
    assert "常驻" in description
    assert "按关键词搜索可用工具" not in description
