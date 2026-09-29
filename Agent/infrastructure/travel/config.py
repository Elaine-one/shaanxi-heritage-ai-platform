# -*- coding: utf-8 -*-
"""真实旅行 Provider adapter 配置（B07-C11-E / B07-C36；fail-closed）。

配置来源：

- ``AMAP_API_KEY``/``AMAP_API_URL``——高德 REST（默认 v3 根路径）；
- ``WEATHER_API_URL``（``WEATHER_API_KEY`` 存在性参与半配置校验；
  Open-Meteo 无鉴权）；
- ``HERITAGE_TRAVEL_MCP_ENDPOINT``/``HERITAGE_TRAVEL_MCP_TRANSPORT``——
  高德 MCP（B07-C36；**纯增量**能力：测距与 POI 在 REST 侧没有对应实现，
  故没有"二选一"，只有"装或不装"）。凭据沿用 ``AMAP_API_KEY``，不另设键。

**为什么不复用 ``AMAP_MCP_URL``**：那是旧栈（``Agent/services/
amap_mcp_service.py``）的键，且默认值指向 ``/sse``——实测那是**旧版、
参数面更小**的端点（``/mcp`` 是其超集）。复用键名等于把规范路径钉死在
较差的传输上，还会让旧部署的遗留键**隐式开启**规范路径（与"不因 env
存在与否隐式启用"相反）。旧键保持零接触，仍只由旧栈读取。

fail-closed 规则：

- **全缺**：各能力的关键键均不存在 → 返回空配置（能力未装配，
  组合根据此不注入真实 adapter——不因 env 存在与否隐式启用）；
- **半配置**：仅存在次级键（如 ``AMAP_API_URL`` 无 key、
  ``WEATHER_API_KEY`` 无 URL、给了 MCP 传输方式却无 MCP 地址、
  有 MCP 地址却无地图凭据）→ 配置错误（不猜测、不降级）；
- **URL 非法**：非 http(s)、缺主机 → 配置错误；**MCP 地址必须为 https**
  （明文 http 会把凭据暴露在链路上）；
- **传输方式非法**：必须在 ``MCP_TRANSPORTS`` 内（与客户端同一份词表，
  不在此另立一套）；
- 超时为模块常量（不提供环境变量配置面）；密钥值仅经 adapter 请求
  使用，不进入日志/错误/文档。
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from urllib.parse import urlparse

from Agent.infrastructure.travel.amap_mcp_client import MCP_TRANSPORTS

__all__ = [
    "TravelProviderConfig",
    "AmapConfig",
    "McpConfig",
    "WeatherConfig",
    "TravelProviderConfigError",
    "load_travel_provider_config",
    "DEFAULT_AMAP_API_URL",
    "DEFAULT_MCP_TRANSPORT",
    "PROVIDER_TIMEOUT_SECONDS",
]

DEFAULT_AMAP_API_URL = "https://restapi.amap.com/v3"

#: MCP 缺省传输（实测 ``/mcp`` 是 ``/sse`` 的超集，故缺省不必再指定）。
DEFAULT_MCP_TRANSPORT = "streamable_http"

#: Provider 请求超时（秒；模块常量，不设环境变量配置面）。
PROVIDER_TIMEOUT_SECONDS = 10.0

_AMAP_KEY_ENV = "AMAP_API_KEY"
_AMAP_URL_ENV = "AMAP_API_URL"
_WEATHER_URL_ENV = "WEATHER_API_URL"
_WEATHER_KEY_ENV = "WEATHER_API_KEY"
_MCP_ENDPOINT_ENV = "HERITAGE_TRAVEL_MCP_ENDPOINT"
_MCP_TRANSPORT_ENV = "HERITAGE_TRAVEL_MCP_TRANSPORT"


class TravelProviderConfigError(Exception):
    """旅行 provider 配置不合法（fail-closed；不含键值/URL 值回显）。"""


@dataclass(frozen=True)
class AmapConfig:
    """高德 REST 配置（key 仅经 adapter 使用，不进入日志/错误）。"""

    api_key: str
    base_url: str


@dataclass(frozen=True)
class McpConfig:
    """高德 MCP 配置（凭据沿用 ``AMAP_API_KEY``，本对象不持 key）。

    不含 key 是有意的：MCP 与 REST 用的是同一把高德凭据，多存一份就多一处
    可能被日志或 repr 带出来的地方。
    """

    endpoint: str
    transport: str


@dataclass(frozen=True)
class WeatherConfig:
    """天气 provider 配置（Open-Meteo；无鉴权）。"""

    base_url: str


@dataclass(frozen=True)
class TravelProviderConfig:
    """装配结果（``None`` = 该能力未装配；组合根据此注入或缺席）。"""

    amap: AmapConfig | None
    weather: WeatherConfig | None
    mcp: McpConfig | None = None

    @property
    def any_configured(self) -> bool:
        return (self.amap is not None or self.weather is not None
                or self.mcp is not None)


def _validate_base_url(url: str, label: str) -> str:
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise TravelProviderConfigError(f"{label}配置不合法")
    return url.rstrip("/")


def _validate_mcp_endpoint(url: str) -> str:
    """MCP 地址只收 https（明文 http 会把凭据暴露在链路上）。"""
    parsed = urlparse(url)
    if parsed.scheme != "https" or not parsed.netloc:
        raise TravelProviderConfigError("地图 MCP 地址必须为 https")
    return url.rstrip("/")


def load_travel_provider_config(
    *, environ: dict | None = None,
) -> TravelProviderConfig:
    """读取旅行 provider 配置（fail-closed；零默认隐式启用）。

    ``environ`` 仅测试注入使用；缺省读真实进程环境。任何半配置或非法
    URL 直接抛 :class:`TravelProviderConfigError`——绝不猜测、不静默
    降级、不编造能力。
    """
    env = os.environ if environ is None else environ
    amap_key = env.get(_AMAP_KEY_ENV) or ""
    amap_url_raw = env.get(_AMAP_URL_ENV) or ""
    weather_url_raw = env.get(_WEATHER_URL_ENV) or ""
    weather_key = env.get(_WEATHER_KEY_ENV) or ""
    mcp_endpoint_raw = env.get(_MCP_ENDPOINT_ENV) or ""
    mcp_transport_raw = env.get(_MCP_TRANSPORT_ENV) or ""

    amap: AmapConfig | None = None
    weather: WeatherConfig | None = None
    mcp: McpConfig | None = None

    if amap_key.strip():
        base_url = _validate_base_url(
            amap_url_raw.strip() or DEFAULT_AMAP_API_URL, "地图服务地址",
        )
        amap = AmapConfig(api_key=amap_key, base_url=base_url)
    elif amap_url_raw.strip():
        # 半配置：存在 URL 但缺 key——不猜测，配置错误。
        raise TravelProviderConfigError("地图服务配置不完整")

    if weather_url_raw.strip():
        base_url = _validate_base_url(weather_url_raw.strip(), "天气服务地址")
        weather = WeatherConfig(base_url=base_url)
    elif weather_key.strip():
        # 半配置：存在 key 但缺 URL——不猜测，配置错误。
        raise TravelProviderConfigError("天气服务配置不完整")

    # MCP 是纯增量能力：只有**显式给出地址**才装配，不因别处存在凭据而自动
    # 开启（那会让既有部署在没人察觉的情况下开始往一个新端点发请求）。
    if mcp_endpoint_raw.strip():
        if amap is None:
            # 同一把高德凭据；没有它，MCP 也谈不上装配。
            raise TravelProviderConfigError("地图 MCP 配置不完整（缺少地图服务凭据）")
        transport = mcp_transport_raw.strip() or DEFAULT_MCP_TRANSPORT
        if transport not in MCP_TRANSPORTS:
            raise TravelProviderConfigError("地图 MCP 传输方式不合法")
        mcp = McpConfig(
            endpoint=_validate_mcp_endpoint(mcp_endpoint_raw.strip()),
            transport=transport,
        )
    elif mcp_transport_raw.strip():
        # 半配置：给了传输方式却没有地址——不猜测，配置错误。
        raise TravelProviderConfigError("地图 MCP 配置不完整（缺少地址）")

    return TravelProviderConfig(amap=amap, weather=weather, mcp=mcp)
