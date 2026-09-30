# -*- coding: utf-8 -*-
"""高德交通可达性 adapter（B07-C15；``infrastructure`` 层）。

实现领域契约 :class:`TransitProvider`（``/direction/transit/integrated``
整合公交接口——与路线 adapter 同一高德 REST 服务族、同配置域，零新增
env 键/Provider/授权面）。边界：

- 领域不知厂商字段：``route.transits[]`` 只在本模块解析；对外一律返回
  领域值对象 :class:`TransitSnapshot`；含铁路段方案 → ``high_speed_rail``，
  否则 ``public_transport``；同方式多方案取时长最短（并列取先出现，
  确定性）；不解析班次时刻/票价/车厢等未承载字段；
- 无方案 ≠ 编造：``transits`` 为空 → 单个显式不可达选项（无时长 +
  固定说明），可达性裁决来自上游，不预判地理范围；
- 失败统一 ``provider_unavailable_error``（固定文案，不泄 key/URL/
  响应正文）；连接级/5xx/429 有界重试 1 次；取消穿透；HTTP client
  生命周期与重试语义见基类。
"""

from __future__ import annotations

from Agent.domain.itinerary.travel_planning import (
    CapabilityState,
    InformationStatus,
    LocationRef,
    TransitOption,
    TransitSnapshot,
    provider_unavailable_error,
)
# 同一 REST 服务族：接口路径与状态 helper 复用路线 adapter 模块内定义。
from Agent.infrastructure.travel.amap_adapter import (
    _TRANSIT_PATH,
    _AmapRestBase,
    _capability,
)

__all__ = ["AmapTransitAdapter"]

_UNREACHABLE_NOTE = "暂无可达公共交通方案"


class AmapTransitAdapter(_AmapRestBase):
    """交通可达性 adapter（整合公交接口；含铁路段方案映射高铁方式）。"""

    provider_name = "amap_transit"

    async def get_transit_options(
        self, origin: LocationRef, destination: LocationRef,
    ) -> TransitSnapshot:
        """两地各交通方式可达性估算（无数据显式不可达，不编造班次）。"""
        payload = await self._request_json(_TRANSIT_PATH, {
            "origin": self._coord(origin, capability="transit"),
            "destination": self._coord(destination, capability="transit"),
            "city": origin.admin_region or "陕西省",
            "cityd": destination.admin_region or "陕西省",
        }, capability="transit")
        if not isinstance(payload, dict) or payload.get("status") != "1":
            raise provider_unavailable_error(details={"capability": "transit"})
        route = payload.get("route")
        transits = route.get("transits") if isinstance(route, dict) else None
        if not isinstance(transits, list):
            raise provider_unavailable_error(details={"capability": "transit"})
        return TransitSnapshot(
            capability=_capability(
                CapabilityState.AVAILABLE, self.provider_name,
            ),
            options=self._transits_to_options(transits),
        )

    def _transits_to_options(
        self, transits: list,
    ) -> tuple[TransitOption, ...]:
        """方案列表 → 按方式去重的可达选项（同方式时长最短，首现序）。"""
        best: dict[str, int] = {}  # 方式 → 最短时长（分钟）
        order: list[str] = []      # 方式首次出现序（确定性输出）
        for transit in transits:
            if not isinstance(transit, dict):
                raise provider_unavailable_error(
                    details={"capability": "transit"},
                )
            seconds = self._parse_int(transit.get("duration"))
            if seconds is None or seconds < 0:
                raise provider_unavailable_error(
                    details={"capability": "transit"},
                )
            mode = (
                "high_speed_rail" if self._has_railway_segment(transit)
                else "public_transport"
            )
            minutes = round(seconds / 60)
            if mode not in best:
                order.append(mode)
                best[mode] = minutes
            elif minutes < best[mode]:
                best[mode] = minutes
        if not order:
            # 上游明确无方案：显式不可达选项（不编造时长与班次）。
            return (TransitOption(
                transport_mode="public_transport", reachable=False,
                information_status=InformationStatus.UNAVAILABLE,
                note=_UNREACHABLE_NOTE,
            ),)
        return tuple(
            TransitOption(
                transport_mode=mode, reachable=True,
                estimated_minutes=best[mode],
                information_status=InformationStatus.ESTIMATED,
            )
            for mode in order
        )

    @staticmethod
    def _has_railway_segment(transit: dict) -> bool:
        """浅检方案分段是否含铁路段（方式映射判据；不深入解析）。"""
        segments = transit.get("segments")
        if not isinstance(segments, list):
            return False
        return any(
            isinstance(segment, dict) and "railway" in segment
            for segment in segments
        )
