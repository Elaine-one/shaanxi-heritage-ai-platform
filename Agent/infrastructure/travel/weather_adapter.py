# -*- coding: utf-8 -*-
"""Open-Meteo 天气 provider adapter（B07-C11-E；``infrastructure`` 层）。

实现领域契约 :class:`WeatherProvider`。边界：

- Open-Meteo 无鉴权（``WEATHER_API_KEY`` 不使用；其存在性仅参与配置
  半配置校验）；每日窗口经 daily 预报字段转写为固定中文摘要；
- 数据不可靠不是异常：超出预报期 → ``needs_confirmation`` 窗口；请求
  /响应级失败 → 统一能力错误（固定文案，不泄 URL/响应正文）；
- HTTP client 显式 owner（自有/注入；``aclose`` 幂等；不关外部 client）；
  import 时零 client、零网络；``CancelledError`` 穿透。
"""

from __future__ import annotations

import asyncio
from datetime import date

import httpx

from Agent.core.contracts import ErrorCode
from Agent.domain.itinerary.travel_planning import (
    CapabilityState,
    CapabilityStatus,
    InformationStatus,
    LocationRef,
    WeatherSnapshot,
    WeatherWindow,
    provider_unavailable_error,
)
from Agent.runtime import HarnessRuntimeError

__all__ = ["OpenMeteoWeatherAdapter"]

_FORECAST_PATH = "/forecast"

#: WMO weathercode → 固定中文描述（公开标准词表；未知码 → 待确认文案）。
_WEATHERCODE_TEXT = {
    0: "晴", 1: "大致晴朗", 2: "局部多云", 3: "阴",
    45: "雾", 48: "雾凇",
    51: "小毛毛雨", 53: "毛毛雨", 55: "大毛毛雨",
    56: "冻毛毛雨", 57: "强冻毛毛雨",
    61: "小雨", 63: "中雨", 65: "大雨",
    66: "冻雨", 67: "强冻雨",
    71: "小雪", 73: "中雪", 75: "大雪", 77: "雪粒",
    80: "小阵雨", 81: "阵雨", 82: "强阵雨",
    85: "小阵雪", 86: "大阵雪",
    95: "雷阵雨", 96: "雷阵雨伴冰雹", 99: "强雷阵雨伴冰雹",
}

_UNKNOWN_WEATHERCODE_TEXT = "天气现象待确认"
_BEYOND_FORECAST_TEXT = "行程日期超出可预报范围，出发前请再次确认天气"


def _capability(state: CapabilityState, provider: str, detail: str = ""):
    return CapabilityStatus(state=state, provider=provider, detail=detail)


def _format_temp(value: object) -> str | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return f"{round(value, 1)}"


def _format_precip(value: object) -> str | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return f"{round(value, 1)}"


class OpenMeteoWeatherAdapter:
    """天气 adapter（``/forecast``；逐日窗口 + 固定中文摘要）。"""

    provider_name = "open_meteo_weather"

    def __init__(
        self, *, base_url: str,
        client: httpx.AsyncClient | None = None,
        timeout: float = 10.0,
    ) -> None:
        self._base_url = base_url.rstrip("/")
        # 两种既有配置形态都合法：版本根（自动拼接 /forecast）与完整
        # 端点（已以 /forecast 结尾，不再重复拼接）。
        if self._base_url.endswith(_FORECAST_PATH):
            self._endpoint = self._base_url
        else:
            self._endpoint = self._base_url + _FORECAST_PATH
        self._external_client = client
        self._client = client
        self._timeout = timeout
        self._closed = False

    async def _ensure_client(self) -> httpx.AsyncClient:
        if self._client is None:
            self._client = httpx.AsyncClient(timeout=self._timeout)
        return self._client

    async def aclose(self) -> None:
        """关闭自有 client（幂等；不关闭外部注入 client）。"""
        if self._closed:
            return
        self._closed = True
        if self._external_client is None and self._client is not None:
            await self._client.aclose()
            self._client = None

    async def get_weather_window(
        self, location: LocationRef, date_start: str, date_end: str,
    ) -> WeatherSnapshot:
        """地点 + 日期区间 → 逐日天气窗口（无数值不编造摘要）。"""
        if location.longitude is None or location.latitude is None:
            raise HarnessRuntimeError.from_error(
                code=ErrorCode.VALIDATION_ERROR, message="天气查询需要已解析坐标",
            )
        try:
            start = date.fromisoformat(date_start)
            end = date.fromisoformat(date_end)
        except (TypeError, ValueError):
            raise HarnessRuntimeError.from_error(
                code=ErrorCode.VALIDATION_ERROR, message="天气查询日期不合法",
            ) from None
        if end < start:
            raise HarnessRuntimeError.from_error(
                code=ErrorCode.VALIDATION_ERROR, message="天气查询日期区间不合法",
            )
        payload = await self._request_json(
            latitude=location.latitude, longitude=location.longitude,
            date_start=start.isoformat(), date_end=end.isoformat(),
        )
        daily = payload.get("daily")
        if not isinstance(daily, dict):
            raise provider_unavailable_error(details={"capability": "weather"})
        times = daily.get("time")
        if not isinstance(times, list):
            raise provider_unavailable_error(details={"capability": "weather"})
        if not times:
            # 超出可预报范围：needs_confirmation 窗口（不编造逐日预报）。
            return WeatherSnapshot(
                capability=_capability(
                    CapabilityState.AVAILABLE, self.provider_name,
                ),
                windows=(WeatherWindow(
                    date_start=start.isoformat(), date_end=end.isoformat(),
                    summary=_BEYOND_FORECAST_TEXT,
                    information_status=InformationStatus.NEEDS_CONFIRMATION,
                ),),
            )
        tmax = daily.get("temperature_2m_max")
        tmin = daily.get("temperature_2m_min")
        precip = daily.get("precipitation_sum")
        codes = daily.get("weathercode")
        if not isinstance(tmax, list) or not isinstance(tmin, list) \
                or not isinstance(codes, list):
            raise provider_unavailable_error(details={"capability": "weather"})
        if not (len(times) == len(tmax) == len(tmin) == len(codes)):
            raise provider_unavailable_error(details={"capability": "weather"})
        precip = precip if isinstance(precip, list) else [None] * len(times)
        if len(precip) != len(times):
            raise provider_unavailable_error(details={"capability": "weather"})
        windows = []
        for index, day in enumerate(times):
            if not isinstance(day, str) or len(day) != 10:
                raise provider_unavailable_error(
                    details={"capability": "weather"},
                )
            windows.append(WeatherWindow(
                date_start=day, date_end=day,
                summary=self._daily_summary(
                    code=codes[index],
                    tmax=tmax[index], tmin=tmin[index],
                    precip=precip[index],
                ),
                information_status=InformationStatus.ESTIMATED,
            ))
        return WeatherSnapshot(
            capability=_capability(
                CapabilityState.AVAILABLE, self.provider_name,
            ),
            windows=tuple(windows),
        )

    def _daily_summary(
        self, *, code: object, tmax: object, tmin: object, precip: object,
    ) -> str:
        """单日固定格式摘要（数值来自 provider；缺失项不编造）。"""
        if isinstance(code, bool) or not isinstance(code, int):
            raise provider_unavailable_error(details={"capability": "weather"})
        text = _WEATHERCODE_TEXT.get(code, _UNKNOWN_WEATHERCODE_TEXT)
        tmax_text = _format_temp(tmax)
        tmin_text = _format_temp(tmin)
        if tmax_text is None or tmin_text is None:
            return text
        summary = f"{text}，最高{tmax_text}°C，最低{tmin_text}°C"
        precip_text = _format_precip(precip)
        if precip_text is not None:
            summary += f"，降水约{precip_text}毫米"
        return summary

    async def _request_json(
        self, *, latitude: str, longitude: str,
        date_start: str, date_end: str,
    ) -> dict:
        client = await self._ensure_client()
        params = {
            "latitude": latitude,
            "longitude": longitude,
            "daily": (
                "temperature_2m_max,temperature_2m_min,"
                "precipitation_sum,weathercode"
            ),
            "timezone": "auto",
            "start_date": date_start,
            "end_date": date_end,
        }
        for attempt in range(2):  # 有界重试 1 次（网络级/5xx/429）
            try:
                response = await client.get(self._endpoint, params=params)
            except asyncio.CancelledError:
                raise
            except httpx.HTTPError:
                continue
            if response.status_code in {429, 500, 502, 503, 504}:
                continue
            if response.status_code != 200:
                raise provider_unavailable_error(
                    details={"capability": "weather"},
                )
            try:
                payload = response.json()
            except ValueError:
                continue
            if isinstance(payload, dict):
                return payload
            continue
        raise provider_unavailable_error(details={"capability": "weather"})
