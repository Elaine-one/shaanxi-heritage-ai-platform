# -*- coding: utf-8 -*-
"""高德 REST provider adapter（B07-C11-E；``infrastructure`` 层）。

实现领域契约 :class:`GeocodingProvider` 与 :class:`RouteProvider`。
边界：

- 领域不知厂商字段：高德响应结构只在本模块解析；对外一律返回领域
  值对象（``LocationResolution``/``RouteSummary``），失败统一抛
  ``provider_unavailable_error``（固定文案，不泄 key/URL/响应正文）；
- HTTP client 显式 owner：自有 client（惰性创建、``aclose`` 幂等）或
  显式注入（不关外部 client）；import 时零 client、零网络；
- 取消穿透：``CancelledError`` 原样抛出（不重试、不吞掉）；
- 有界重试：连接级错误 / 5xx / 429 重试 1 次；超时归属统一能力失败；
- 路线逐段求和：``get_route`` 对相邻地点逐段调用 driving/transit 接口
  并求和；``public_transport`` 走公交整合接口（无班次 → 不可达语义）；
  包车按驾车结果估算并标 ``estimated``；未支持方式 fail-closed。
"""

from __future__ import annotations

import asyncio
import logging
import time
import weakref
from typing import Sequence

import httpx

from Agent.core.contracts import ErrorCode
from Agent.domain.itinerary.travel_planning import (
    CapabilityState,
    CapabilityStatus,
    InformationStatus,
    LocationPrecision,
    LocationRef,
    LocationResolution,
    LocationSource,
    RouteSummary,
    provider_unavailable_error,
)
from Agent.runtime import HarnessRuntimeError

__all__ = ["AmapGeocodingAdapter", "AmapRouteAdapter"]

_LOG = logging.getLogger(__name__)

_GEOCODE_PATH = "/geocode/geo"
_DRIVING_PATH = "/direction/driving"
_TRANSIT_PATH = "/direction/transit/integrated"

_RETRYABLE_STATUS = frozenset({429, 500, 502, 503, 504})

# 个人开发者 key 的 QPS 很低（实测 CUQPS_HAS_EXCEEDED_THE_LIMIT / 10021）：
# 同一进程内对高德请求做最小间隔节流，避免模型一批并行调用瞬间打满配额。
_MIN_REQUEST_INTERVAL_SECONDS = 0.35
# QPS 类错误：短暂退避后重试一次通常即可恢复；日配额用尽（10003）重试无意义。
_RATE_LIMIT_INFOCODES = frozenset({"10019", "10020", "10021"})
_DAILY_QUOTA_INFOCODES = frozenset({"10003"})
_RATE_LIMIT_BACKOFF_SECONDS = 1.0

# 按键节流（geocoding/route/transit 共用同一个 key）。按事件循环保存，
# 避免模块级 asyncio.Lock 绑定到已关闭的 loop（测试大量使用 asyncio.run）。
_throttle_states: "weakref.WeakKeyDictionary[object, dict]" = weakref.WeakKeyDictionary()


def _throttle_state() -> dict:
    loop = asyncio.get_running_loop()
    state = _throttle_states.get(loop)
    if state is None:
        state = {"lock": asyncio.Lock(), "last": 0.0}
        _throttle_states[loop] = state
    return state


def _unavailable_from_payload(payload: object, capability: str):
    """业务错误 → 能力错误；日配额耗尽标记为不可重试（避免模型螺旋）。"""
    infocode = str(payload.get("infocode") or "") if isinstance(payload, dict) else ""
    return provider_unavailable_error(
        retryable=infocode not in _DAILY_QUOTA_INFOCODES,
        details={"capability": capability},
    )


def _capability(state: CapabilityState, provider: str, detail: str = ""):
    return CapabilityStatus(state=state, provider=provider, detail=detail)


class _AmapRestBase:
    """高德 REST 共享基类：client 生命周期 + 有界重试 + 参数编码。

    HTTP client 显式 owner 语义（自有 client 惰性创建、``aclose`` 幂等、
    不关闭外部注入 client）与有界重试（连接级/5xx/429 重试 1 次、取消
    穿透、非 200/畸形 JSON 归一统一能力错误）在此集中；各 adapter 只
    保留自己的接口路径、响应解析与领域值对象映射。
    """

    def __init__(
        self, *, api_key: str, base_url: str,
        client: httpx.AsyncClient | None = None,
        timeout: float = 10.0,
    ) -> None:
        self._api_key = api_key
        self._base_url = base_url.rstrip("/")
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

    async def _request_json(
        self, path: str, params: dict, *, capability: str,
    ) -> dict:
        client = await self._ensure_client()
        request_params = dict(params)
        request_params["key"] = self._api_key
        state = _throttle_state()
        # 有界重试：网络级/5xx/429 一次，QPS 业务限流再退避一次。
        for attempt in range(3):
            try:
                async with state["lock"]:
                    wait = _MIN_REQUEST_INTERVAL_SECONDS - (
                        time.monotonic() - state["last"])
                    if wait > 0:
                        await asyncio.sleep(wait)
                    try:
                        response = await client.get(
                            f"{self._base_url}{path}", params=request_params,
                        )
                    finally:
                        state["last"] = time.monotonic()
            except asyncio.CancelledError:
                raise
            except httpx.HTTPError as exc:
                # 日志只记异常类型，不记 URL（含 key）与响应正文。
                _LOG.warning(
                    "amap %s 请求异常（第 %d 次）：%s",
                    capability, attempt + 1, type(exc).__name__,
                )
                continue
            if response.status_code in _RETRYABLE_STATUS:
                _LOG.warning(
                    "amap %s 可重试状态码 %d（第 %d 次）",
                    capability, response.status_code, attempt + 1,
                )
                continue
            if response.status_code != 200:
                _LOG.warning(
                    "amap %s 非 200 状态码 %d", capability, response.status_code,
                )
                raise provider_unavailable_error(
                    details={"capability": capability},
                )
            try:
                payload = response.json()
            except ValueError:
                _LOG.warning("amap %s 响应非 JSON（第 %d 次）", capability, attempt + 1)
                continue
            # 高德 QPS 类限流以 HTTP 200 + status=0 返回：退避后重试一次。
            if (isinstance(payload, dict)
                    and payload.get("status") != "1"
                    and str(payload.get("infocode") or "") in _RATE_LIMIT_INFOCODES
                    and attempt < 2):
                _LOG.warning(
                    "amap %s QPS 限流（infocode=%s），退避后重试",
                    capability, payload.get("infocode"),
                )
                await asyncio.sleep(_RATE_LIMIT_BACKOFF_SECONDS)
                continue
            return payload
        _LOG.warning("amap %s 重试后仍失败", capability)
        raise provider_unavailable_error(details={"capability": capability})

    @staticmethod
    def _parse_int(value: object) -> int | None:
        if isinstance(value, int) and not isinstance(value, bool):
            return value
        if isinstance(value, str):
            try:
                return int(value)
            except ValueError:
                return None
        return None

    @staticmethod
    def _coord(location: LocationRef, *, capability: str) -> str:
        """领域地点 → 高德 "经度,纬度" 参数（缺坐标 fail-closed）。"""
        if location.longitude is None or location.latitude is None:
            raise provider_unavailable_error(details={"capability": capability})
        return f"{location.longitude},{location.latitude}"


class AmapGeocodingAdapter(_AmapRestBase):
    """地点解析 adapter（``/geocode/geo``；歧义返回可确认候选）。"""

    provider_name = "amap_geocoding"

    async def resolve_location(
        self, raw_text: str, *, admin_hint: str | None = None,
    ) -> LocationResolution:
        """文本地点 → 解析结果（0 结果 failed；>1 候选待确认；1 可用）。"""
        if not isinstance(raw_text, str) or not raw_text.strip():
            raise HarnessRuntimeError.from_error(
                code=ErrorCode.VALIDATION_ERROR, message="地点原文缺失",
            )
        params: dict = {"address": raw_text}
        if admin_hint:
            params["city"] = admin_hint
        payload = await self._request_json(
            _GEOCODE_PATH, params, capability="geocoding",
        )
        if not isinstance(payload, dict) or payload.get("status") != "1":
            # info/infocode 是高德的业务错误字段（不含 key），足以定位
            # 配额/权限类失败；正文与 URL 一律不落日志。
            infocode = payload.get("infocode") if isinstance(payload, dict) else None
            _LOG.warning(
                "amap geocoding status!=1：info=%s infocode=%s",
                payload.get("info") if isinstance(payload, dict) else "?",
                infocode,
            )
            if infocode == "30001":
                # 引擎对无法匹配的地址确定性返回 30001（真实探测：任意
                # hint 下均复现）——语义是「这份原文解析不出结果」，不是
                # 能力故障：如实归 FAILED（上层呈现「请检查后重新生成」，
                # 而非误导性的「能力暂不可用」）。QPS/配额/键问题仍归
                # 能力失败。
                return LocationResolution(
                    capability=_capability(
                        CapabilityState.FAILED, self.provider_name,
                        "未找到匹配地点",
                    ),
                )
            raise _unavailable_from_payload(payload, "geocoding")
        geocodes = payload.get("geocodes")
        if not isinstance(geocodes, list) or not geocodes:
            return LocationResolution(
                capability=_capability(
                    CapabilityState.FAILED, self.provider_name,
                    "未找到匹配地点",
                ),
            )
        candidates: list[LocationRef] = []
        for geocode in geocodes[:5]:  # 候选上限（确定性截断）
            ref = self._geocode_to_ref(raw_text, geocode)
            if ref is not None:
                candidates.append(ref)
        if not candidates:
            raise provider_unavailable_error(details={"capability": "geocoding"})
        if len(candidates) == 1:
            return LocationResolution(
                capability=_capability(
                    CapabilityState.AVAILABLE, self.provider_name,
                ),
                location=candidates[0],
            )
        return LocationResolution(
            capability=_capability(
                CapabilityState.PENDING_CONFIRMATION, self.provider_name,
            ),
            candidates=tuple(candidates),
        )

    def _geocode_to_ref(self, raw_text: str, geocode: object) -> LocationRef | None:
        """单条 geocode → LocationRef（坐标无效丢弃；不编造）。"""
        if not isinstance(geocode, dict):
            return None
        location = geocode.get("location")
        name = geocode.get("formatted_address")
        if not isinstance(location, str) or not isinstance(name, str) or not name:
            return None
        parts = location.split(",")
        if len(parts) != 2:
            return None
        longitude, latitude = parts[0].strip(), parts[1].strip()
        admin_region = "".join(
            part for part in (geocode.get("province"), geocode.get("city"), geocode.get("district"))
            if isinstance(part, str)
        )
        try:
            return LocationRef(
                raw_text=raw_text, name=name,
                longitude=longitude, latitude=latitude,
                admin_region=admin_region,
                precision=(LocationPrecision.REGION
                           if geocode.get("level") in {
                               "国家", "省", "市", "区县", "乡镇", "村庄", "街道"
                           } else LocationPrecision.EXACT),
                source=LocationSource.PROVIDER,
            )
        except Exception:
            # 坐标格式/范围无效：丢弃该候选（失败态由调用方据实呈现）。
            return None


class AmapRouteAdapter(_AmapRestBase):
    """路线 adapter（driving 逐段求和；公共交通走整合接口）。"""

    provider_name = "amap_route"

    async def get_route(
        self, origin: LocationRef, stops: Sequence[LocationRef], *,
        transport_mode: str,
    ) -> RouteSummary:
        """起点经停靠点序列的路线摘要（逐段调用 + 确定性求和）。"""
        if not stops:
            raise provider_unavailable_error(details={"capability": "route"})
        points = [origin, *stops]
        leg_estimates: list[tuple[int | None, int]] = []
        any_unreachable = False
        for index in range(len(points) - 1):
            meters, seconds, reachable = await self._leg_estimate(
                points[index], points[index + 1], transport_mode,
            )
            if not reachable:
                any_unreachable = True
                continue
            leg_estimates.append((meters, seconds))
        if any_unreachable:
            # 任一段不可达：整体不可达语义（无数值，不编造部分估算）。
            return RouteSummary(
                capability=_capability(
                    CapabilityState.AVAILABLE, self.provider_name,
                ),
                transport_mode=transport_mode,
                information_status=InformationStatus.UNAVAILABLE,
            )
        total_seconds = sum(seconds for _, seconds in leg_estimates)
        # 任一段无距离（如公交整合接口）→ 总距离不编造（None）。
        total_meters: int | None = None
        if all(meters is not None for meters, _ in leg_estimates):
            total_meters = sum(meters for meters, _ in leg_estimates)
        return RouteSummary(
            capability=_capability(
                CapabilityState.AVAILABLE, self.provider_name,
            ),
            transport_mode=transport_mode,
            distance_km=(
                total_meters / 1000 if total_meters is not None else None
            ),
            duration_minutes=round(total_seconds / 60),
            information_status=InformationStatus.ESTIMATED,
        )

    async def _leg_estimate(
        self, origin: LocationRef, destination: LocationRef,
        transport_mode: str,
    ) -> tuple[int | None, int, bool]:
        """单段估算 →（米或 None〔无距离数据〕, 秒, 是否可达）。"""
        if transport_mode == "self_driving":
            return await self._driving_leg(origin, destination)
        if transport_mode == "charter":
            # 包车按驾车路线估算（信息级 estimated；不编造包车专有数据）。
            return await self._driving_leg(origin, destination)
        if transport_mode == "public_transport":
            return await self._transit_leg(origin, destination)
        # 未支持方式（步行接驳/未来高铁等）fail-closed：统一能力失败。
        raise provider_unavailable_error(details={"capability": "route"})

    async def _driving_leg(
        self, origin: LocationRef, destination: LocationRef,
    ) -> tuple[int, int, bool]:
        payload = await self._request_json(_DRIVING_PATH, {
            "origin": self._coord(origin, capability="route"),
            "destination": self._coord(destination, capability="route"),
        }, capability="route")
        if not isinstance(payload, dict) or payload.get("status") != "1":
            raise _unavailable_from_payload(payload, "route")
        route = payload.get("route")
        paths = route.get("paths") if isinstance(route, dict) else None
        if not isinstance(paths, list) or not paths:
            return 0, 0, False  # 不可达（无驾车路径）
        path = paths[0]
        if not isinstance(path, dict):
            raise provider_unavailable_error(details={"capability": "route"})
        meters, seconds = self._parse_meters_seconds(path)
        return meters, seconds, True

    async def _transit_leg(
        self, origin: LocationRef, destination: LocationRef,
    ) -> tuple[int, int, bool]:
        payload = await self._request_json(_TRANSIT_PATH, {
            "origin": self._coord(origin, capability="route"),
            "destination": self._coord(destination, capability="route"),
            "city": origin.admin_region or "陕西省",
            "cityd": destination.admin_region or "陕西省",
        }, capability="route")
        if not isinstance(payload, dict) or payload.get("status") != "1":
            raise _unavailable_from_payload(payload, "route")
        route = payload.get("route")
        transits = route.get("transits") if isinstance(route, dict) else None
        if not isinstance(transits, list) or not transits:
            return 0, 0, False  # 暂无可达班次
        transit = transits[0]
        if not isinstance(transit, dict):
            raise provider_unavailable_error(details={"capability": "route"})
        seconds = self._parse_int(transit.get("duration"))
        if seconds is None:
            raise provider_unavailable_error(details={"capability": "route"})
        return None, seconds, True  # 公交整合接口不提供驾车式距离值

    def _parse_meters_seconds(self, path: dict) -> tuple[int, int]:
        meters = self._parse_int(path.get("distance"))
        seconds = self._parse_int(path.get("duration"))
        if meters is None or seconds is None:
            raise provider_unavailable_error(details={"capability": "route"})
        return meters, seconds
