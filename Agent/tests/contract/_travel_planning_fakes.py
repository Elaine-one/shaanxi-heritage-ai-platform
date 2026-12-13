# -*- coding: utf-8 -*-
"""旅行规划契约测试替身（-D）：fake provider / planner / renderer。

仅测试使用；不含任何真实网络、真实密钥、真实地图/天气/交通厂商 SDK。
行为由 ``behavior`` 参数确定性驱动（成功/超时/降级/不可用窗口），用于
契约测试的六类覆盖（成功/未配置/超时失败/降级/来源字段/错误不泄漏）。

fake 的失败路径与生产 adapter 的未来约束一致：抛
``HarnessRuntimeError``（``PLANNING_CAPABILITY_UNAVAILABLE``，固定文案，
可重试），绝不返回编造的数据。
"""

from __future__ import annotations

from Agent.domain.itinerary.travel_planning import (
    CapabilityState,
    CapabilityStatus,
    InformationStatus,
    LocationResolution,
    LocationPrecision,
    LocationRef,
    LocationSource,
    RouteSummary,
    TransitOption,
    TransitSnapshot,
    WeatherSnapshot,
    WeatherWindow,
    provider_unavailable_error,
)


def make_location(
    name: str = "西安市区", *, precision: LocationPrecision = LocationPrecision.TEXT_ONLY,
    longitude: str | None = None, latitude: str | None = None,
    admin_region: str = "陕西省西安市",
) -> LocationRef:
    """测试用地点引用（text_only 默认；坐标成对提供）。"""
    return LocationRef(
        raw_text=name, name=name, longitude=longitude, latitude=latitude,
        admin_region=admin_region, precision=precision,
    )


class FakeRouteProvider:
    """路线 provider 测试替身（behavior 确定性驱动）。"""

    def __init__(self, behavior: str = "ok", *, provider_name: str = "fake_route") -> None:
        if behavior not in ("ok", "timeout", "degraded"):
            raise ValueError(f"未知 behavior: {behavior}")
        self.behavior = behavior
        self.provider_name = provider_name
        self.calls: list[tuple[str, int, str]] = []

    async def get_route(self, origin: LocationRef, stops, *, transport_mode: str):
        self.calls.append((origin.name, len(list(stops)), transport_mode))
        if self.behavior == "timeout":
            raise provider_unavailable_error()
        if self.behavior == "degraded":
            return RouteSummary(
                capability=CapabilityStatus(
                    state=CapabilityState.DEGRADED, provider=self.provider_name,
                    detail="路线估算已降级（行政区级精度）",
                ),
                transport_mode=transport_mode,
                information_status=InformationStatus.ESTIMATED,
            )
        return RouteSummary(
            capability=CapabilityStatus(
                state=CapabilityState.AVAILABLE, provider=self.provider_name,
            ),
            transport_mode=transport_mode,
            distance_km=120.5, duration_minutes=150,
            information_status=InformationStatus.CONFIRMED,
        )


class FakeGeocodingProvider:
    """地点解析测试替身：仅返回明确标记为 provider 的坐标结果。

 ``behavior="ambiguous"`` 返回多个可确认候选（pending_confirmation，
 location 为空）——歧义不得任选的领域守卫验证入口。
 """

    def __init__(
        self, behavior: str = "ok", *, provider_name: str = "fake_geocoding",
        candidate_count: int = 2,
    ) -> None:
        if behavior not in ("ok", "unavailable", "ambiguous"):
            raise ValueError(f"未知 behavior: {behavior}")
        self.behavior = behavior
        self.provider_name = provider_name
        self.candidate_count = candidate_count
        self.calls: list[tuple[str, str | None]] = []

    async def resolve_location(self, raw_text: str, *, admin_hint: str | None = None):
        self.calls.append((raw_text, admin_hint))
        if self.behavior == "unavailable":
            return LocationResolution(
                capability=CapabilityStatus(
                    state=CapabilityState.FAILED, provider=self.provider_name,
                    detail="地点解析能力暂不可用",
                ),
            )
        if self.behavior == "ambiguous":
            return LocationResolution(
                capability=CapabilityStatus(
                    state=CapabilityState.PENDING_CONFIRMATION,
                    provider=self.provider_name,
                ),
                candidates=tuple(
                    LocationRef(
                        raw_text=raw_text, name=f"{raw_text}候选{i + 1}",
                        longitude=f"10{i}.0", latitude="34.0",
                        admin_region=admin_hint or "陕西省",
                        precision=LocationPrecision.EXACT,
                        source=LocationSource.PROVIDER,
                    )
                    for i in range(self.candidate_count)
                ),
            )
        return LocationResolution(
            capability=CapabilityStatus(
                state=CapabilityState.AVAILABLE, provider=self.provider_name,
            ),
            location=LocationRef(
                raw_text=raw_text, name=raw_text,
                longitude="108.9398", latitude="34.3416",
                admin_region=admin_hint or "陕西省西安市",
                precision=LocationPrecision.EXACT,
                source=LocationSource.PROVIDER,
            ),
        )


class FakeHeritageLocationReader:
    """非遗地点事实读取测试替身（memory 事实表；缺坐标项目以 region 承载）。"""

    def __init__(self, facts) -> None:
        # facts: Mapping[heritage_id, HeritageProjectLocation | None]；None = 缺席。
        self._facts = dict(facts)

    async def read_locations(self, heritage_ids):
        return {
            heritage_id: self._facts[heritage_id]
            for heritage_id in heritage_ids
            if self._facts.get(heritage_id) is not None
        }


class FakeKnowledgeFillSource:
    """知识库补足来源测试替身（固定已发布 ID 列表）。"""

    def __init__(self, heritage_ids) -> None:
        self._ids = tuple(heritage_ids)

    async def list_published_heritage_ids(self):
        return self._ids


class FakeWeatherProvider:
    """天气 provider 测试替身（degraded 返回待确认窗口；不可用返回空）。"""

    def __init__(
        self, behavior: str = "ok", *, provider_name: str = "fake_weather",
    ) -> None:
        if behavior not in ("ok", "degraded", "unavailable"):
            raise ValueError(f"未知 behavior: {behavior}")
        self.behavior = behavior
        self.provider_name = provider_name
        self.calls = 0

    async def get_weather_window(self, location: LocationRef, date_start: str, date_end: str):
        self.calls += 1
        if self.behavior == "unavailable":
            return WeatherSnapshot(
                capability=CapabilityStatus(
                    state=CapabilityState.FAILED, provider=self.provider_name,
                    detail="天气能力暂不可用",
                ),
            )
        status = (
            InformationStatus.CONFIRMED if self.behavior == "ok"
            else InformationStatus.NEEDS_CONFIRMATION
        )
        return WeatherSnapshot(
            capability=CapabilityStatus(
                state=(
                    CapabilityState.AVAILABLE if self.behavior == "ok"
                    else CapabilityState.PENDING_CONFIRMATION
                ),
                provider=self.provider_name,
            ),
            windows=(
                WeatherWindow(
                    date_start=date_start, date_end=date_end,
                    summary="以出行当日实际预报为准", information_status=status,
                ),
            ),
        )


class FakeTransitProvider:
    """交通 provider 测试替身（含不可达选项与空结果路径）。"""

    def __init__(self, *, provider_name: str = "fake_transit") -> None:
        self.provider_name = provider_name
        self.calls = 0

    async def get_transit_options(self, origin: LocationRef, destination: LocationRef):
        self.calls += 1
        return TransitSnapshot(
            capability=CapabilityStatus(
                state=CapabilityState.AVAILABLE, provider=self.provider_name,
            ),
            options=(
                TransitOption(
                    transport_mode="public_transport", reachable=True,
                    estimated_minutes=90,
                    information_status=InformationStatus.ESTIMATED,
                ),
                TransitOption(
                    transport_mode="walking_transfer", reachable=False,
                    information_status=InformationStatus.UNAVAILABLE,
                    note="暂无可靠步行接驳估算",
                ),
            ),
        )


