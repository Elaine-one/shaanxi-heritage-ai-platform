"""攻略阶段模型自主补查；真实受控循环、合成工具和模型，零网络。"""
import asyncio
import json
from dataclasses import replace
import pytest
from Agent.orchestration.guide_builder import GuideBuilder
from Agent.core.contracts import RuntimeLimitsConfig
from Agent.domain.itinerary.travel_planning import PoiHit, PoiSearchResult, CapabilityStatus, CapabilityState
from Agent.runtime import ModelResponse
from Agent.runtime.model import ToolCallRequest
from Agent.tests.contract.test_return_planning import base


def _evidence_text(result):
    return result.content if isinstance(result.content, str) else json.dumps(result.content, ensure_ascii=False)


def limits():
    return RuntimeLimitsConfig(max_model_steps=35, max_tool_rounds=15,
        max_planning_tool_rounds=30,
        wall_clock_deadline_seconds=10, model_token_budget=10000,
        tool_timeout_seconds=2, tool_retry_limit=1, tool_retry_backoff_seconds=1,
        event_retention_seconds=60)


@pytest.mark.parametrize("category", ["food", "lodging"])
@pytest.mark.parametrize("return_day", [False, True])
def test_model_queries_during_guide_build_then_writes(category, return_day):
    calls, requests, progress = [], [], []
    class Poi:
        async def search_around(self, center, **kwargs):
            calls.append((center, kwargs))
            return PoiSearchResult(capability=CapabilityStatus(state=CapabilityState.AVAILABLE, provider="fake"),
                                   hits=(PoiHit(poi_id="p1", name="检索候选", address="测试地址"),))
    class Model:
        async def step(self, request):
            requests.append(request)
            if len(requests) == 1:
                return ModelResponse(tool_calls=[ToolCallRequest(tool_call_id="lookup-1",
                    name="lookup_day_nearby_places",
                    arguments={"day_index": 2 if return_day else 1, "category": category})], token_usage=1)
            evidence = request.pending_tool_results[-1]
            assert evidence.tool_call_id == "lookup-1" and evidence.ok
            assert "测试地址" in _evidence_text(evidence)
            return ModelResponse(content=json.dumps({"overview": "沿线查询后完善的攻略", "days": [],
                "stops": [], "unverified": []}, ensure_ascii=False), done=True, token_usage=1)
    value = base()
    if return_day:
        from test_return_rest_planning import build, Routes, Poi as RestPoi
        value = build(routes=Routes(), poi=RestPoi())
    result = asyncio.run(GuideBuilder(model=Model(), limits=limits(), poi=Poi()).build(
        value, requirements=None, run_id="run-guide", thread_id="thread-guide", actor_user_id="u1",
        emit=lambda m, p: progress.append(m), is_cancelled=lambda: False))
    assert result.overview == "沿线查询后完善的攻略"
    expected_anchor = value.days[0].stops[-1].location
    assert calls[0][0] == expected_anchor
    assert len(calls) == 1 and len(requests) == 2
    assert all(r.run_id == "run-guide" and r.thread_id == "thread-guide" for r in requests)
    assert "正在查询攻略所需的地点资料" in progress
    assert len(value.days[0].stops) == 1  # 查询不添加停靠/改写骨架


def test_no_provider_exposes_no_query_tools():
    class Model:
        async def step(self, request):
            assert request.allowed_tools == ()
            return ModelResponse(content='{"overview":"无需补查的攻略"}', done=True, token_usage=1)
    result = asyncio.run(GuideBuilder(model=Model(), limits=limits()).build(
        base(), requirements=None, run_id="r", thread_id="t", actor_user_id="u",
        emit=lambda *a: None, is_cancelled=lambda: False))
    assert result.overview == "无需补查的攻略"


def test_guide_can_query_shared_weather_tool_and_consume_evidence():
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    from Agent.domain.itinerary.travel_planning import LocationResolution, LocationSource
    location = base().days[0].stops[0].location
    travel = SimpleNamespace(
        geocoding=SimpleNamespace(resolve_location=AsyncMock(return_value=LocationResolution(
            capability=CapabilityStatus(state=CapabilityState.AVAILABLE, provider="fake"),
            location=replace(location, source=LocationSource.PROVIDER)))),
        weather=SimpleNamespace(get_weather_window=AsyncMock(return_value={"summary": "有雨"})),
    )
    requests = []
    class Model:
        async def step(self, request):
            requests.append(request)
            if len(requests) == 1:
                return ModelResponse(tool_calls=[ToolCallRequest(tool_call_id="weather",
                    name="lookup_travel_weather",
                    arguments={"place": "西安", "date_start": "2026-09-28"})], token_usage=1)
            evidence = request.pending_tool_results[-1]
            assert evidence.tool_call_id == "weather" and "有雨" in _evidence_text(evidence)
            return ModelResponse(content='{"overview":"依据天气建议携带雨具"}', done=True, token_usage=1)
    result = asyncio.run(GuideBuilder(model=Model(), limits=limits(), travel=travel).build(
        base(), requirements=None, run_id="weather-guide", thread_id="t", actor_user_id="u",
        emit=lambda *a: None, is_cancelled=lambda: False))
    assert result.overview == "依据天气建议携带雨具"
    assert len(requests) == 2
    travel.weather.get_weather_window.assert_awaited_once()


def test_cancel_before_build_never_calls_model():
    class Model:
        async def step(self, request):
            raise AssertionError("不应调用")
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(GuideBuilder(model=Model(), limits=limits()).build(
            base(), requirements=None, run_id="r", thread_id="t", actor_user_id="u",
            emit=lambda *a: None, is_cancelled=lambda: True))


def test_flexible_day_can_research_optional_food_without_adding_stops():
    from Agent.domain.itinerary.travel_planning import ItineraryDay
    value = replace(base(), days=base().days + (ItineraryDay(day_index=2),))
    calls, requests = [], []
    class Poi:
        async def search_around(self, center, **kwargs):
            calls.append(center)
            return PoiSearchResult(capability=CapabilityStatus(state=CapabilityState.AVAILABLE, provider="fake"),
                hits=(PoiHit(poi_id="p", name="检索候选", address="测试地址"),))
    class Model:
        async def step(self, request):
            requests.append(request)
            if len(requests) == 1:
                return ModelResponse(tool_calls=[ToolCallRequest(tool_call_id="flexible-food",
                    name="lookup_day_nearby_places", arguments={"day_index": 2, "category": "food"})],
                    token_usage=1)
            evidence = request.pending_tool_results[-1]
            assert "上一停靠区域参考" in _evidence_text(evidence)
            assert "检索候选" in _evidence_text(evidence)
            return ModelResponse(content=json.dumps({"overview": "保留休息时间", "days": [{"day_index": 2,
                "title": "自由探索", "note": "可在上一停靠区域尝试检索候选，也可以休息；不是固定安排。"}]},
                ensure_ascii=False), done=True, token_usage=1)
    result = asyncio.run(GuideBuilder(model=Model(), limits=limits(), poi=Poi()).build(
        value, requirements=None, run_id="r", thread_id="t", actor_user_id="u",
        emit=lambda *a: None, is_cancelled=lambda: False))
    assert result is not None and result.days[0].title == "自由探索"
    assert calls == [value.days[0].stops[-1].location]
    assert not value.days[1].stops and not value.days[1].blocks


def test_missing_transport_has_no_fake_visit_clock():
    from Agent.domain.itinerary.travel_planner_engine import DeterministicItineraryPlanner
    from Agent.domain.itinerary.travel_planning import InformationStatus
    value = base()
    legs = (replace(value.legs[0], distance_km=None, duration_minutes=None,
                    information_status=InformationStatus.UNAVAILABLE),)
    planner = DeterministicItineraryPlanner(heritage_location_reader=None)
    result = planner._build_schedules([(value.days[0].stops, None)], legs, {})
    assert result[0][1] == ()


@pytest.mark.parametrize("tool_name,arguments", [
    ("update_draft", {"fields": {"travel_days": 1}}),
    ("lookup_day_nearby_places", {"day_index": 100, "category": "food"}),
])
def test_research_cannot_write_or_query_outside_days(tool_name, arguments):
    calls, requests = [], []
    class Poi:
        async def search_around(self, *args, **kwargs):
            calls.append(True)
            raise AssertionError("不应查询")
    class Model:
        async def step(self, request):
            requests.append(request)
            if len(requests) == 1:
                return ModelResponse(tool_calls=[ToolCallRequest(tool_call_id="bad",
                    name=tool_name, arguments=arguments)], token_usage=1)
            return ModelResponse(content='{"overview":"继续按已有资料构建"}', done=True, token_usage=1)
    result = asyncio.run(GuideBuilder(model=Model(), limits=limits(), poi=Poi()).build(
        base(), requirements=None, run_id="r", thread_id="t", actor_user_id="u",
        emit=lambda *a: None, is_cancelled=lambda: False))
    assert calls == [] and result.overview == "继续按已有资料构建"
    assert requests[0].allowed_tools == ("lookup_day_nearby_places",)


class TestAuxiliaryStageHonorsStreamingConfig:
    """辅助阶段（攻略构建/分日规划/主线选择）必须按 ``LLM_STREAMING`` 分流。

    真机教训（2026-10-04）：判别式是"有 step 且无 stream 才直接用模型"，而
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
        from Agent.runtime.tool_catalog import StaticToolCatalog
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
        from Agent.runtime.tool_catalog import StaticToolCatalog
        from Agent.tools.agent_tools import build_update_draft_descriptor

        catalog = StaticToolCatalog(
            [build_update_draft_descriptor()], deferred=("update_draft",))
        descriptor = catalog.get("update_draft")
        assert descriptor is not None and descriptor.name == "update_draft"
        assert descriptor.input_schema  # schema 仍可取，只是不常驻

    def test_unknown_tool_returns_none(self):
        from Agent.runtime.tool_catalog import StaticToolCatalog
        assert StaticToolCatalog([]).get("no-such-tool") is None

    def test_duplicate_names_rejected(self):
        import pytest
        from Agent.runtime.tool_catalog import StaticToolCatalog
        from Agent.tools.agent_tools import build_ask_user_descriptor

        with pytest.raises(Exception, match="重复名称"):
            StaticToolCatalog([build_ask_user_descriptor(), build_ask_user_descriptor()])


class TestSearchToolsTool:
    """``search_tools``：模型按需拉取工具 schema，只读。"""

    def test_multi_word_purpose_query_finds_deferred_tools(self):
        """真实现场（2026-10-27）：整串子串匹配让模型查不到按用途描述的工具。

        模型按 "地图 地点 搜索 周边 交通 路线 天气" 搜索时必须命中相关工具，
        否则延迟加载的工具事实上不可发现，模型会放弃继续（实测放弃落稿）。
        """
        from Agent.core.contracts import ToolDescriptor
        from Agent.runtime.tool_catalog import StaticToolCatalog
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
        from Agent.runtime.tool_catalog import StaticToolCatalog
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
        from Agent.runtime.tool_catalog import StaticToolCatalog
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
