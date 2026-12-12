# -*- coding: utf-8 -*-
"""Assemble travel providers and curated project readers without business DB access.

The owning composition closes provider clients through LocalTravelProviderBundle.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Mapping

from Agent.infrastructure.local_environment import load_local_dev_environment

from Agent.domain.itinerary.travel_planner_engine import DeterministicItineraryPlanner
from Agent.infrastructure.travel.amap_adapter import (
    AmapGeocodingAdapter,
    AmapRouteAdapter,
)
from Agent.infrastructure.travel.amap_mcp_adapter import (
    AmapMcpDistanceAdapter,
    AmapMcpPoiAdapter,
)
from Agent.infrastructure.travel.amap_mcp_client import AmapMcpClient
from Agent.infrastructure.travel.amap_transit_adapter import AmapTransitAdapter
from Agent.infrastructure.travel.config import load_travel_provider_config
from Agent.infrastructure.travel.weather_adapter import OpenMeteoWeatherAdapter
from Agent.infrastructure.knowledge_graph import load_graph_reader
from Agent.infrastructure.knowledge_graph.project_reader import GraphHeritageProjectReader

__all__ = ["TravelAssemblyError", "LocalTravelProviderBundle", "build_local_travel_providers"]

#: 分日餐饮事实供给的检索参数（E1/D-22：**装配层服务参数**，不是领域
#: 规则——domain 引擎只消费注入的 ``poi_lookup``，查询词/半径/条数的
#: 选择在装配层）。
#:
#: 选 ``地方菜`` 是 C37 真机实测逐词比对后的结论（咸阳市区同一坐标、
#: 同半径同条数）：``餐厅``/``中餐`` 等宽泛词在市中心商圈会大量命中
#: 酒店宴会厅与自助餐厅；``非遗美食`` 贴题但可能触发上游静默降级为
#: 同城泛景点（C34 契约实测）。残余风险：酒店为主的商圈仍可能混入
#: 酒店餐饮，供给侧不做二次过滤，消费侧一律标"未核实"。
_MEAL_SEARCH_KEYWORD = "地方菜"
_MEAL_SEARCH_RADIUS_METERS = 3000
_MEAL_SEARCH_LIMIT = 3


class TravelAssemblyError(Exception):
    """本机旅行能力装配失败（只含缺失键名；不含任何键值）。"""


def make_meal_poi_lookup(poi):
    """构造分日餐饮候选检索闭包（E1 事实前供给；``poi`` 为 None 返回 None）。

    查询词/半径/条数是**装配层服务参数**（模块常量）；domain 引擎只消费
    注入的 callable（构造期注入，与 route/weather provider 同模式），不做
    检索决策。照单全收：不排序、不声称最近、不写距离（检索结果不含距离，
    C34 契约）。
    """
    if poi is None:
        return None

    async def meal_poi_lookup(location):
        result = await poi.search_around(
            location,
            keywords=_MEAL_SEARCH_KEYWORD,
            radius_meters=_MEAL_SEARCH_RADIUS_METERS,
            limit=_MEAL_SEARCH_LIMIT,
        )
        return [
            hit.name.strip() + ("（" + hit.address.strip() + "）" if hit.address.strip() else "")
            for hit in result.hits[:_MEAL_SEARCH_LIMIT]
            if hit.name and hit.name.strip()
        ]

    return meal_poi_lookup


class LocalTravelProviderBundle:
    """``AGENT_DEV_TRAVEL_PROVIDER_FACTORY`` 返回的能力包。

    ``planner`` 为组合根消费的必备项；``geocoding`` 供出发地解析；
    ``distance``/``poi`` 为 B07-C36 的 MCP 增量能力（未配置时为 ``None``）；
    ``mcp_client`` 供 D-22 薄注册的工具发现（未配置时为 ``None``）。

    各 provider 属性都可能为 ``None``——消费方必须自己判空，不能假定
    装配成功（"未装配"是正常状态，不是异常）。
    """

    def __init__(self, planner, geocoding, closables, *,
                 distance=None, poi=None, route=None, weather=None, transit=None,
                 mcp_client=None) -> None:
        self.planner = planner
        self.geocoding = geocoding
        self.distance = distance
        self.poi = poi
        self.route = route
        self.weather = weather
        self.transit = transit
        self.mcp_client = mcp_client
        # E1 事实前供给：餐饮候选检索服务（分日 context 的 nearby_food）。
        # 构造期自建（POI 未装配时为 None）；检索参数见模块常量——它们是
        # 装配层服务参数，用不用候选由模型决定。
        self.meal_poi_lookup = self.build_meal_poi_lookup()
        self._closables = tuple(closables)
        self._close_task: asyncio.Task | None = None
        # 公开属性（与 planner/poi 等同风格）：None=未发现；()=已发现但
        # 缺席/失败降级；非空=可注册的远端工具清单（薄包装层读取它）。
        self.mcp_read_specs: tuple | None = None

    async def discover_mcp_read_tools(self) -> tuple:
        """装配期发现薄注册工具面（D-22；幂等，失败降级为空元组）。

        推翻 C36"装配期不握手"的就是这一步：薄注册工具必须在目录构建
        前拿到 ``list_tools`` 清单，否则模型永远看不到它们。失败语义按
        D-22 替代条款——**降级为能力缺席**（固定 warning，进程照常），
        不阻断启动、不静默换实现。结果幂等缓存：重复调用零开销。
        """
        if self.mcp_read_specs is not None:
            return self.mcp_read_specs
        client = self.mcp_client
        if client is None:
            self.mcp_read_specs = ()
            return ()
        try:
            specs = await client.list_tools()
        except asyncio.CancelledError:
            # 仅装配期成立：本方法无外部取消源，CancelledError 归因于握手
            # 内部的 AnyIO task group 收尾（实测端点不可达即此形态——
            # ExceptionGroup 内含 CancelledError，穿透 client 的
            # ``except Exception``）。按 D-22 降级缺席；运行期
            # ``call_tool`` 的取消穿透纪律不受影响。
            logging.getLogger(__name__).warning(
                "高德 MCP 握手在收尾中被取消（端点不可达的常见形态），"
                "按失败降级：薄注册工具缺席",
            )
            self.mcp_read_specs = ()
            return ()
        except Exception as exc:  # noqa: BLE001 - 降级是本方法的语义
            logging.getLogger(__name__).warning(
                "高德 MCP 工具发现失败，薄注册工具缺席：%s", type(exc).__name__,
            )
            self.mcp_read_specs = ()
            return ()
        self.mcp_read_specs = tuple(specs)
        return self.mcp_read_specs

    def build_meal_poi_lookup(self):
        """构造分日餐饮候选检索闭包（E1 事实前供给；None = POI 未装配）。"""
        return make_meal_poi_lookup(self.poi)

    async def aclose(self) -> None:
        """关闭本包自有的 provider client 与 MCP 会话（幂等；显式触发）。

        登记的是**资源 owner**而不是 adapter：MCP 那条会话归
        :class:`AmapMcpClient` 所有，两个 adapter 只是使用者，登记 adapter
        会关到空处。
        """
        if self._close_task is not None:
            await asyncio.shield(self._close_task)
            return
        self._close_task = asyncio.create_task(self._aclose_impl())
        await asyncio.shield(self._close_task)

    async def _aclose_impl(self) -> None:
        first_error: BaseException | None = None
        deadline = asyncio.get_running_loop().time() + 10.0
        for closable in self._closables:
            aclose = getattr(closable, "aclose", None)
            if not callable(aclose):
                continue
            task = asyncio.create_task(aclose())
            remaining = max(0.0, deadline - asyncio.get_running_loop().time())
            done, _ = await asyncio.wait({task}, timeout=min(2.5, remaining))
            if not done:
                task.cancel()
                logging.getLogger(__name__).error(
                    "travel provider shutdown: %s close timed out", type(closable).__name__
                )
                if first_error is None:
                    first_error = TimeoutError("travel provider close timed out")
                continue
            try:
                task.result()
            except BaseException as exc:  # noqa: BLE001 - close remaining owners
                logging.getLogger(__name__).error(
                    "travel provider shutdown: %s close failed (%s)",
                    type(closable).__name__, type(exc).__name__,
                )
                if first_error is None:
                    first_error = exc
        if first_error is not None:
            raise first_error


def build_local_travel_providers(env: Mapping[str, str] | None = None):
    """``AGENT_DEV_TRAVEL_PROVIDER_FACTORY`` 指向的装配入口（无参调用）。

    ``env=None``（dev_server 的无参工厂调用形态）时读「进程环境 +
    Agent dotenv」快照；可用 ``env`` 显式注入（便于测试，完全不读
    文件）。装配旅行 provider 与人工维护的项目知识，返回
    :class:`LocalTravelProviderBundle`。
    """
    source = load_local_dev_environment(dict(env) if env is not None else None)

    config = load_travel_provider_config(environ=dict(source))
    if config.amap is None:
        raise TravelAssemblyError(
            "高德地图服务未配置（AMAP_API_KEY 缺失）：无法装配地点解析与路线"
        )

    projects = GraphHeritageProjectReader(load_graph_reader(source))

    amap = config.amap
    geocoding = AmapGeocodingAdapter(api_key=amap.api_key, base_url=amap.base_url)
    route = AmapRouteAdapter(api_key=amap.api_key, base_url=amap.base_url)
    transit = AmapTransitAdapter(api_key=amap.api_key, base_url=amap.base_url)
    closables: list = [geocoding, route, transit]

    weather = None
    if config.weather is not None:
        weather = OpenMeteoWeatherAdapter(base_url=config.weather.base_url)
        closables.append(weather)

    # MCP 增量能力：一条会话供两个 adapter 共用，故只构造一个客户端、只登记
    # 一次。此处**不握手**（同步函数里的异步操作），失败留到首次调用时按
    # 能力失败呈现。
    distance = None
    poi = None
    if config.mcp is not None:
        mcp_client = AmapMcpClient(
            api_key=amap.api_key,
            endpoint=config.mcp.endpoint,
            transport=config.mcp.transport,
        )
        distance = AmapMcpDistanceAdapter(mcp_client)
        poi = AmapMcpPoiAdapter(mcp_client)
        closables.append(mcp_client)

    planner = DeterministicItineraryPlanner(
        heritage_location_reader=projects,
        route_provider=route,
        weather_provider=weather,
        transit_provider=transit,
        geocoding_provider=geocoding,
        heritage_profile_reader=projects,
        knowledge_fill_source=projects,
        # B07-C37 的 POI 能力接进规划器的职责在 E1 重定位：引擎不再检索
        # 注入午餐（poi_provider 保留给需要它的消费者）；餐饮事实改走
        # 事实前供给（poi_lookup 闭包，构造期注入，进分日 context）。
        poi_provider=poi,
        poi_lookup=make_meal_poi_lookup(poi),
    )
    return LocalTravelProviderBundle(
        planner, geocoding, closables, distance=distance, poi=poi,
        route=route, weather=weather, transit=transit,
        # D-22 薄注册：客户端实例交给 bundle，供装配期 list_tools 发现
        # 与薄工具调用共用（与 distance/poi 厚 adapter 同一会话 owner）。
        mcp_client=mcp_client if config.mcp is not None else None,
    )
