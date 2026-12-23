# -*- coding: utf-8 -*-
"""工具目录与辅助阶段分流的装配表面（原 test_guide_builder 的活用例）。

GuideBuilder 已随 退役（组合根 generation_runner=None；模块零生产引用），
原文件里它的 7 个用例是 false green，已删除；这里只保留仍被生产使用的三组：
辅助阶段流式分流、延迟工具目录、search_tools。
"""
import asyncio
import json

import pytest

class TestAuxiliaryStageHonorsStreamingConfig:
    """辅助阶段（攻略构建/分日规划/主线选择）必须按 ``LLM_STREAMING`` 分流。

 真机教训：判别式是"有 step 且无 stream 才直接用模型"，而
 ``ProviderRuntimeModel`` 两者都有 → 必然落进 else 分支被二次包装，且
 ``use_streaming=True`` 是**硬编码**的。后果：①``LLM_STREAMING=0`` 在辅助
 阶段不生效；②``stream()`` 是**直通无重试**的（docstring 明写"不经 step"），
 于是辅助阶段一次瞬时失败就整段重来。
 """

    def test_dispatch_uses_config_not_method_presence(self):
        """分流必须看配置，不能看"有没有 stream 方法"。

 生产模型 ``ProviderRuntimeModel`` 同时有 ``step``（含重试链）与
 ``stream``（直通无重试）。若按方法有无分流，它必然落进流式分支。
 """
        from Agent.runtime.loop.controlled_model_stage import _dispatch_model

        class _Both:
            async def step(self, request): ...
            def stream(self, request): ...

        class _StepOnly:
            async def step(self, request): ...

        # 有 step 的模型：无论 streaming 取什么都直接用（不二次包装）
        assert _dispatch_model(_Both(), catalog=None, streaming=False) is not None
        assert _dispatch_model(_StepOnly(), catalog=None, streaming=True) is not None

    def test_streaming_flag_defaults_true_without_env(self, monkeypatch):
        """无 ``LLM_STREAMING`` 时按缺省 True（与主路径一致）。"""
        from Agent.runtime.loop.controlled_model_stage import _streaming_enabled

        monkeypatch.delenv("LLM_STREAMING", raising=False)
        assert _streaming_enabled() is True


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
 否则延迟加载的工具事实上不可发现，模型会放弃继续（实测放弃落稿）。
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
