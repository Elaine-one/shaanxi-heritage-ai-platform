# -*- coding: utf-8 -*-
"""本机开发用的旅行生成能力装配（B07-C19.1）——**真实 provider，非测试替身**。

用途：把 ``AGENT_DEV_TRAVEL_PROVIDER_FACTORY`` 指向本模块的
:func:`build_local_travel_providers`，dev_server 即装配真实的高德地点解析 /
路线 / 交通可达性、Open-Meteo 天气，以及 heritage_db 只读地点事实源、
项目内容事实源与知识库补足来源（B07-C20）。

**默认不生效**：只有显式把该 env 指向本模块才启用——``dev_server`` 的
opt-in 语义不变；不设置时生成能力仍为未装配，``start`` 端点 fail-closed 503。

为什么需要这个模块：B07-C11-E 的真实 smoke 用的是一次性临时脚本（跑完即删），
仓库里此前只有测试替身工厂（``Agent/tests/e2e/browser_e2e_support.py``）。
本模块把那次装配固化成可重复启用的常驻入口。

配置来源（全部经 :func:`load_travel_provider_config` 收口）：

- ``AMAP_API_KEY`` / ``AMAP_API_URL``——高德 REST；
- ``WEATHER_API_URL``（``WEATHER_API_KEY`` 参与半配置校验；Open-Meteo 无鉴权）；
- ``AGENT_CORPUS_DB_{HOST,PORT,NAME,USER,PASSWORD}``——heritage_db
  只读账号，交给 :class:`MySqlHeritageLocationReader`。

B07-C36 起另有一组**可选的纯增量**键 ``AMAP_MCP_ENDPOINT`` /
``AMAP_MCP_TRANSPORT``——高德 MCP，补 REST 给不出的星形路网测距
与 POI 检索。**没有"二选一"**：这两个能力在 REST 侧本就没有实现，所以是
装或不装，而不是切换。未给地址时两能力缺席（``distance``/``poi`` 为
``None``），与"知识能力未装配"同一语义。

**按能力混合，不按链路二选一**：切到 MCP 并不会让地点解析/路线/天气改走
MCP——那三项经 MCP 拿到的是同一份数据，多写一份实现不增加能力，反而丢掉
两个已经在用的 REST 实现。

两点必须如实交代的边界（B07-D22 修订）：

1. **装配期握手与发现**（D-22 推翻 C36"装配期不建立会话"的旧口径）：
   本模块的工厂仍是同步函数，只构造客户端；握手与 ``list_tools`` 发现由
   :meth:`LocalTravelProviderBundle.discover_mcp_read_tools` 在 dev_server
   装配链（同步入口 ``asyncio.run`` / 异步入口 ``await``）显式触发。
   **发现失败降级为薄工具缺席**（固定 warning，进程照常启动）——"启动
   不依赖外部服务可达"保留为"失败不阻断启动"，而非"完全不试"。既有
   厚契约能力（distance/poi）的首次调用惰性握手语义不变。
2. **不存在静默回退**。薄工具清单来自远端发现，白名单过滤在工具实装层
   （``tools/amap_mcp_tools.py``）；清单缺席即工具缺席，"回退"无处可退，
   fail-closed 在这里是**结构性成立**的。MCP 会话关闭由能力包的
   ``aclose()`` 统一收口（会话 owner 是客户端，adapter 不持有它）。

fail-closed：任一必需项缺失或半配置 → 抛 :class:`TravelAssemblyError` 拒绝
装配，**不猜测、不降级、不静默退回测试替身**。错误消息只报键名，不回显值。

生命周期：能力包持有各 adapter 的 httpx client（惰性创建、每 adapter 一个、
进程内复用）与可选的 MCP 会话（同样惰性）。按 C11-E 的边界「工厂实现方
自行负责 provider 的显式装配与生命周期，组合根不接手工厂内部资源」，包内
提供 ``aclose()`` 显式关闭。创建它的组合根持有该包的关闭责任；不得依赖
进程退出回收连接或 MCP 会话。
"""

from __future__ import annotations

import os
import asyncio
import logging
from pathlib import Path
from typing import Mapping

from dotenv import dotenv_values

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
from Agent.infrastructure.travel.heritage_knowledge_fill_source import (
    MySqlHeritageKnowledgeFillSource,
)
from Agent.infrastructure.travel.heritage_location_source import (
    MySqlHeritageLocationReader,
)
from Agent.infrastructure.travel.heritage_profile_source import (
    MySqlHeritageProfileReader,
)
from Agent.infrastructure.travel.weather_adapter import OpenMeteoWeatherAdapter

__all__ = ["TravelAssemblyError", "LocalTravelProviderBundle", "RO_DB_KEYS",
           "build_local_travel_providers", "read_ro_db_config"]

RO_DB_KEYS = (
    "AGENT_CORPUS_DB_HOST",
    "AGENT_CORPUS_DB_PORT",
    "AGENT_CORPUS_DB_NAME",
    "AGENT_CORPUS_DB_USER",
    "AGENT_CORPUS_DB_PASSWORD",
)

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


def read_ro_db_config(env: Mapping[str, str]) -> dict:
    """读取 heritage_db 只读凭据；缺任一键即 fail-closed（不报值）。

    公开（B07-C33）：模型侧只读查询工具的装配也要同一份凭据解析，凭据
    口径只能有一处（键名、端口解析、缺键即拒绝）。
    """
    missing = [key for key in RO_DB_KEYS if not (env.get(key) or "").strip()]
    if missing:
        raise TravelAssemblyError(
            "heritage_db 只读凭据不完整，缺少：" + "、".join(missing)
            + "（B07-C25 起本机配置于 Agent/.env 的 RO 五键）"
        )
    raw_port = env["AGENT_CORPUS_DB_PORT"].strip()
    try:
        port = int(raw_port)
    except ValueError as exc:
        raise TravelAssemblyError(
            "AGENT_CORPUS_DB_PORT 不是合法端口"
        ) from exc
    return {
        "host": env["AGENT_CORPUS_DB_HOST"].strip(),
        "port": port,
        "user": env["AGENT_CORPUS_DB_USER"].strip(),
        "password": env["AGENT_CORPUS_DB_PASSWORD"],
        "database": env["AGENT_CORPUS_DB_NAME"].strip(),
    }


_AGENT_DOTENV_DIR = Path(__file__).resolve().parents[2]
"""`Agent/` 根目录；与本工厂同源的 dotenv 文件所在。"""

_AGENT_DOTENV_FILES = (".env",)


def _dev_env_snapshot() -> dict[str, str]:
    """与 ``dev_server.load_local_dev_environment`` 同口径的简化快照。

    dev_server 以**无参**调用本工厂（``factory()``），它合并出的 env
    快照（含 ``Agent/.env``）传不进来；而 ``AMAP_API_KEY`` 等旅行键只在
    Agent dotenv 文件、不在进程环境里（快照设计：不改写进程环境），故
    这里自行做同口径合并：**进程环境优先，``Agent/.env`` 补缺**。

    简化点：不做 ``${NAME}`` 引用展开（B07-C25 起 dev_server 侧同样
    不再展开）；值保持字面量，非法值由下游配置校验拒绝，仍 fail-closed。
    """
    source = dict(os.environ)
    for name in _AGENT_DOTENV_FILES:
        path = _AGENT_DOTENV_DIR / name
        if not path.is_file():
            continue
        for key, raw_value in dotenv_values(path, interpolate=False).items():
            if raw_value is None or key in source:
                continue
            source[key] = raw_value
    return source


def build_local_travel_providers(env: Mapping[str, str] | None = None):
    """``AGENT_DEV_TRAVEL_PROVIDER_FACTORY`` 指向的装配入口（无参调用）。

    ``env=None``（dev_server 的无参工厂调用形态）时读「进程环境 +
    Agent dotenv」快照；可用 ``env`` 显式注入（便于测试，完全不读
    文件）。装配真实 provider 与 heritage_db 只读事实源，返回
    :class:`LocalTravelProviderBundle`。
    """
    source: Mapping[str, str] = _dev_env_snapshot() if env is None else env

    config = load_travel_provider_config(environ=dict(source))
    if config.amap is None:
        raise TravelAssemblyError(
            "高德地图服务未配置（AMAP_API_KEY 缺失）：无法装配地点解析与路线"
        )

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

    reader = MySqlHeritageLocationReader(**read_ro_db_config(source))
    profiles = MySqlHeritageProfileReader(**read_ro_db_config(source))
    fill_source = MySqlHeritageKnowledgeFillSource(**read_ro_db_config(source))

    planner = DeterministicItineraryPlanner(
        heritage_location_reader=reader,
        route_provider=route,
        weather_provider=weather,
        transit_provider=transit,
        geocoding_provider=geocoding,
        heritage_profile_reader=profiles,
        knowledge_fill_source=fill_source,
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
