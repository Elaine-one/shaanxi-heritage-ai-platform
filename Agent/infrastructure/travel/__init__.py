# -*- coding: utf-8 -*-
"""真实旅行 Provider adapter（B07-C11-E；``infrastructure`` 层）。

组合根经 :func:`load_travel_provider_config` 读取既有环境键并显式构造
adapter（零默认隐式启用；全缺 = 能力未装配）。import 本包零副作用：
不创建 client、不读 env、不发起网络请求。
"""

from Agent.infrastructure.travel.amap_adapter import (
    AmapGeocodingAdapter,
    AmapRouteAdapter,
)
from Agent.infrastructure.travel.amap_mcp_adapter import (
    AmapMcpDistanceAdapter,
    AmapMcpPoiAdapter,
)
from Agent.infrastructure.travel.amap_mcp_client import AmapMcpClient
from Agent.infrastructure.travel.amap_transit_adapter import (
    AmapTransitAdapter,
)
from Agent.infrastructure.travel.config import (
    DEFAULT_MCP_TRANSPORT,
    AmapConfig,
    McpConfig,
    PROVIDER_TIMEOUT_SECONDS,
    TravelProviderConfig,
    TravelProviderConfigError,
    WeatherConfig,
    load_travel_provider_config,
)
from Agent.infrastructure.travel.heritage_location_source import (
    HeritageLocationReaderError,
    MySqlHeritageLocationReader,
)
from Agent.infrastructure.travel.heritage_query_source import (
    HeritageQuerySourceError,
    MySqlHeritageQuerySource,
)
from Agent.infrastructure.travel.weather_adapter import OpenMeteoWeatherAdapter

__all__ = [
    "AmapGeocodingAdapter",
    "AmapRouteAdapter",
    "AmapTransitAdapter",
    "AmapMcpClient",
    "AmapMcpDistanceAdapter",
    "AmapMcpPoiAdapter",
    "OpenMeteoWeatherAdapter",
    "MySqlHeritageLocationReader",
    "MySqlHeritageQuerySource",
    "AmapConfig",
    "McpConfig",
    "WeatherConfig",
    "TravelProviderConfig",
    "TravelProviderConfigError",
    "DEFAULT_MCP_TRANSPORT",
    "HeritageLocationReaderError",
    "HeritageQuerySourceError",
    "load_travel_provider_config",
    "PROVIDER_TIMEOUT_SECONDS",
]
