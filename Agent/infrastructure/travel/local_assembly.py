# -*- coding: utf-8 -*-
"""本机开发用的旅行生成能力装配（B07-C19.1）——**真实 provider，非测试替身**。

用途：把 ``HERITAGE_DEV_TRAVEL_PROVIDER_FACTORY`` 指向本模块的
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
- ``HERITAGE_CORPUS_RO_DB_{HOST,PORT,NAME,USER,PASSWORD}``——heritage_db
  只读账号，交给 :class:`MySqlHeritageLocationReader`。

B07-C36 起另有一组**可选的纯增量**键 ``HERITAGE_TRAVEL_MCP_ENDPOINT`` /
``HERITAGE_TRAVEL_MCP_TRANSPORT``——高德 MCP，补 REST 给不出的星形路网测距
与 POI 检索。**没有"二选一"**：这两个能力在 REST 侧本就没有实现，所以是
装或不装，而不是切换。未给地址时两能力缺席（``distance``/``poi`` 为
``None``），与"知识能力未装配"同一语义。

**按能力混合，不按链路二选一**：切到 MCP 并不会让地点解析/路线/天气改走
MCP——那三项经 MCP 拿到的是同一份数据，多写一份实现不增加能力，反而丢掉
两个已经在用的 REST 实现。

两点必须如实交代的边界：

1. **装配期不建立 MCP 会话**。本模块是同步函数，而握手是异步的；故第一个
   用到测距/POI 的调用才握手，握手失败按能力失败抛出。启动因此不依赖外部
   服务可达——这是有意的，不是遗漏。
2. **不存在静默回退**。这两个能力没有 REST 对应实现，"回退"无处可退，
   fail-closed 在这里是**结构性成立**的，不是靠某一条 ``if`` 挡住的。
   MCP 会话关闭由能力包的 ``aclose()`` 统一收口（会话 owner 是客户端，
   adapter 不持有它）。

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
    "HERITAGE_CORPUS_RO_DB_HOST",
    "HERITAGE_CORPUS_RO_DB_PORT",
    "HERITAGE_CORPUS_RO_DB_NAME",
    "HERITAGE_CORPUS_RO_DB_USER",
    "HERITAGE_CORPUS_RO_DB_PASSWORD",
)


class TravelAssemblyError(Exception):
    """本机旅行能力装配失败（只含缺失键名；不含任何键值）。"""


class LocalTravelProviderBundle:
    """``HERITAGE_DEV_TRAVEL_PROVIDER_FACTORY`` 返回的能力包。

    ``planner`` 为组合根消费的必备项；``geocoding`` 供出发地解析；
    ``distance``/``poi`` 为 B07-C36 的 MCP 增量能力（未配置时为 ``None``）。

    三个 provider 属性都可能为 ``None``——消费方必须自己判空，不能假定
    装配成功（"未装配"是正常状态，不是异常）。
    """

    def __init__(self, planner, geocoding, closables, *,
                 distance=None, poi=None, route=None, weather=None, transit=None) -> None:
        self.planner = planner
        self.geocoding = geocoding
        self.distance = distance
        self.poi = poi
        self.route = route
        self.weather = weather
        self.transit = transit
        self._closables = tuple(closables)
        self._close_task: asyncio.Task | None = None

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
    raw_port = env["HERITAGE_CORPUS_RO_DB_PORT"].strip()
    try:
        port = int(raw_port)
    except ValueError as exc:
        raise TravelAssemblyError(
            "HERITAGE_CORPUS_RO_DB_PORT 不是合法端口"
        ) from exc
    return {
        "host": env["HERITAGE_CORPUS_RO_DB_HOST"].strip(),
        "port": port,
        "user": env["HERITAGE_CORPUS_RO_DB_USER"].strip(),
        "password": env["HERITAGE_CORPUS_RO_DB_PASSWORD"],
        "database": env["HERITAGE_CORPUS_RO_DB_NAME"].strip(),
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
    """``HERITAGE_DEV_TRAVEL_PROVIDER_FACTORY`` 指向的装配入口（无参调用）。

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
        # B07-C37：把 POI 能力接进规划器，用餐落点因此是**检索所得**的
        # 真实店名而非编造（未配置 MCP 时为 None，午餐块退回纯时段）。
        poi_provider=poi,
    )
    return LocalTravelProviderBundle(
        planner, geocoding, closables, distance=distance, poi=poi,
        route=route, weather=weather, transit=transit,
    )
