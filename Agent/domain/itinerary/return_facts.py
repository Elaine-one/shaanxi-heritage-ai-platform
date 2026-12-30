"""返程事实推导：日期、对应交通活动、返程目标与可信度来自同一份结果。

业务语义：

- 返程以**出发地**为目标；``departure`` 为空时没有可核对的返程。
- 地点归属按 provider 返回的 ``admin_region`` 解析为地级市身份。只有
  已核实的同城/异城才能判定；归属未知时不得当作同城或跨城。
- 一次“离开”以**日终位置**为准，而不是逐条交通：当天从出发城市往返
  一个市内 POI 不构成新的旅程段，也不会覆盖已确认的返程日。
- 多次离开/返回时，``return_day`` 指向**最后一次已确认的返程**（旅程
  结束时的返程），``activity_id`` 是同一旅程段进入出发城市的交通活动。
- 未返回、归属未知、没有出发地分别用 ``unclosed``/``ambiguous``/
  ``not_required`` 表达，不编造日期。

领域层只消费注入的 :class:`PlaceScope`；联网解析与持久化在 orchestration
的 place scope owner 完成。默认的 ``PlaceScope.structural()`` 保留未注入
地点归属时的字符串身份假设，并显式标记 ``basis=structural_identity``，
不得当成已核实地点归属。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Mapping

from Agent.domain.itinerary.activity_plan import ActivityPlan, Place
from Agent.domain.itinerary.location_disambiguation import (
    city_of, is_province_name, province_of)

__all__ = [
    "PlaceRegion",
    "PlaceScope",
    "ReturnFact",
    "derive_return_fact",
    "region_from_admin_region",
]

_VERIFIED = "verified"
_AMBIGUOUS = "ambiguous"
_UNKNOWN = "unknown"
_STRUCTURAL = "structural"

_DAY_CONFIDENCE_RANK = {_VERIFIED: 2, _STRUCTURAL: 1, _UNKNOWN: 0}


def region_from_admin_region(admin_region: str, *, source: str, record_id: str | None = None,
                             queried_at: str | None = None, raw_text: str = "",
                             resolved_name: str = "") -> PlaceRegion:
    """provider 行政区划 → 地点归属；省级/无法解析时保留未知。"""
    city = city_of(admin_region)
    province = province_of(admin_region)
    if not is_province_name(province):
        province = ""  # 裸市名不是省份；不把「宝鸡市」当省级前缀。
    return PlaceRegion(city=city, province=province if city else "",
                       source=source, record_id=record_id, queried_at=queried_at,
                       raw_text=raw_text, resolved_name=resolved_name,
                       confidence=_VERIFIED if city else _UNKNOWN)


@dataclass(frozen=True)
class PlaceRegion:
    """一个地点名的已核实归属（同一地点名出现冲突时 ``city`` 为空）。"""

    city: str | None = None
    province: str = ""
    source: str = _UNKNOWN
    confidence: str = _UNKNOWN
    record_id: str | None = None
    queried_at: str | None = None
    raw_text: str = ""
    resolved_name: str = ""
    city_candidates: tuple[str, ...] = ()

    @property
    def known(self) -> bool:
        return self.confidence == _VERIFIED and bool(self.city)


@dataclass(frozen=True)
class PlaceScope:
    """地点名 → 已核实城市；``fallback`` 只影响未注入核实地点的调用，不改变“未知”语义。"""

    regions: Mapping[str, PlaceRegion] = field(default_factory=dict)
    departure_city: str | None = None
    departure_province: str = ""
    fallback: str = "unknown"  # "unknown" | "structural"
    source: str = "verified_research"

    def __post_init__(self):
        if self.fallback not in {"unknown", "structural"}:
            raise ValueError("地点归属回退模式不合法")

    @classmethod
    def structural(cls, *, departure_city: str | None = None,
                   departure_province: str = "") -> "PlaceScope":
        """未注入地点归属的兼容路径：不同 place_id 视为异地，结果标记为结构性假设。"""
        return cls(regions={}, departure_city=departure_city,
                   departure_province=departure_province, fallback="structural",
                   source="structural_identity")

    @staticmethod
    def _key(place: Place | None) -> str | None:
        if place is None:
            return None
        name = (place.name or "").strip()
        if name:
            return name
        identity = (place.place_id or "").strip()
        return identity or None

    @staticmethod
    def _identity_key(place: Place | None) -> str | None:
        if place is None:
            return None
        identity = (place.place_id or "").strip()
        return identity or None

    def region_of(self, place: Place | None) -> PlaceRegion | None:
        if place is None:
            return None
        for key in (self._key(place), self._identity_key(place)):
            if key and key in self.regions:
                return self.regions[key]
        # 语义回退：provider 常带省市前缀/别名（"西安北站" vs
        # "陕西省西安市碑林区西安北站"），逐字键查不到时按同一地点判定；
        # 命中多个不同归属时仍返回 None（不制造确定性）。
        name = self._key(place)
        if not name:
            return None
        from Agent.domain.itinerary.place_identity import (
            place_relation, same_route_place)
        # 只允许"provider 键更长/以计划名结尾"的方向：反向包含会把
        # 「西安市内酒店」误配到「西安市」，等于替用户猜归属。但同一地点
        # 的「西安」/「西安市」是 same 关系，两个方向都应命中（否则计划写
        # 「西安市」、归属键写「西安」时会把已核实的返程判成未知）。
        matched = [region for key, region in self.regions.items()
                   if same_route_place(key, name)
                   and (place_relation(key, name) == "same"
                        or len(str(key)) >= len(name) or str(key).endswith(name))]
        cities = {region.city for region in matched}
        return matched[0] if len(matched) == 1 and len(cities) == 1 else None

    def _departure_region(self, departure: Place | None) -> tuple[str | None, str]:
        city, province = self.departure_city, self.departure_province
        if city:
            return city, province
        region = self.region_of(departure)
        if region is not None and region.known:
            return region.city, region.province
        return None, ""

    def _same_city(self, region: PlaceRegion, departure: Place | None) -> str:
        """``departure`` / ``away`` / ``unknown``：同名跨省必须靠省份区分。"""
        departure_city, departure_province = self._departure_region(departure)
        if not departure_city:
            return "unknown"
        if region.city != departure_city:
            return "away"
        if region.province and departure_province:
            return "departure" if region.province == departure_province else "away"
        # 城市名相同但省份信息不完整：不能确认同城，也不能判成异地。
        return "unknown"

    def membership(self, place: Place | None, departure: Place | None) -> str:
        """``departure`` / ``away`` / ``unknown``；未知永不冒充同城或跨城。"""
        if place is None:
            return "unknown"
        if departure is not None and place.place_id == departure.place_id:
            return "departure"
        region = self.region_of(place)
        if region is not None and region.known:
            # 已核实地点只在能确定同城/异地时给结论；省份不完整时保持未知。
            return self._same_city(region, departure)
        if self.fallback == "structural":
            return "away"
        return "unknown"

    def confidence_of(self, place: Place | None, departure: Place | None) -> str:
        """本次判定的依据：``verified`` / ``structural`` / ``unknown``。"""
        if place is None:
            return _UNKNOWN
        if self.fallback == "structural":
            return _STRUCTURAL
        if departure is not None and place.place_id == departure.place_id:
            return _VERIFIED
        region = self.region_of(place)
        if region is not None and region.known:
            return _VERIFIED if self._same_city(region, departure) != "unknown" else _UNKNOWN
        if self.fallback == "structural":
            return _STRUCTURAL
        return _UNKNOWN


@dataclass(frozen=True)
class ReturnFact:
    """一次推导的封闭结果；所有消费者只看这一份。"""

    status: str  # known | absent | unclosed | ambiguous | not_required
    day_index: int | None = None
    activity_id: str | None = None
    target: str | None = None
    basis: str = "unverified"
    departure_city: str | None = None
    departure_province: str = ""
    segments: tuple[dict, ...] = ()
    ambiguous_days: tuple[dict, ...] = ()
    unverified_days: tuple[dict, ...] = ()
    structural_days: tuple[dict, ...] = ()
    open_since: int | None = None
    reason: str = "no_return"

    @property
    def return_day(self) -> int | None:
        return self.day_index

    def to_payload(self) -> dict:
        return {
            "status": self.status,
            "day_index": self.day_index,
            "activity_id": self.activity_id,
            "target": self.target,
            "basis": self.basis,
            "departure_city": self.departure_city,
            "departure_province": self.departure_province,
            "segments": list(self.segments[-5:]),
            "ambiguous_days": list(self.ambiguous_days[:10]),
            "unverified_days": list(self.unverified_days[:10]),
            "structural_days": list(self.structural_days[:10]),
            "open_since": self.open_since,
            "reason": self.reason,
        }


def _day_record(day, place: Place | None, reason: str) -> dict:
    return {"day_index": day.day_index,
            "place": place.name if place is not None else None,
            "place_id": place.place_id if place is not None else None,
            "reason": reason}


def derive_return_fact(plan: ActivityPlan, scope: PlaceScope | None = None) -> ReturnFact:
    """从统一活动序列推导最终返程；不读写存储，不做网络调用。"""
    scope = scope or PlaceScope.structural()
    if "往返" in plan.visit_scope.self_arranged and not plan.round_trip_required:
        return ReturnFact(status="not_required", target=None, basis="unverified",
                          reason="self_arranged")
    departure = plan.departure
    if departure is None:
        return ReturnFact(status="not_required", target=None, basis="unverified",
                          reason="work_draft_has_no_departure")

    departure_city, departure_province = scope._departure_region(departure)
    current: Place | None = departure
    away_since: int | None = None
    segments: list[dict] = []
    ambiguous_days: list[dict] = []
    unverified_days: list[dict] = []
    structural_days: list[dict] = []
    used_confidence: set[str] = set()

    for day in plan.days:
        day_away = False
        return_activity = None
        for item in day.items:
            if item.kind == "transport":
                target: Place | None = item.destination
            elif item.place is not None:
                target = item.place
            else:
                # 没有地点信息的活动（只写了标题/建议的餐饮、参观等）不携带
                # 位置事实：既不能凭它推断异地，也不能因此抹掉已知的日终位置。
                # 真实工作稿里这类活动很常见；若把它当成「位置未知」，
                # 已核实的日终城市会退化成 ambiguous，报告因此无法交付。
                continue
            membership = scope.membership(target, departure)
            confidence = scope.confidence_of(target, departure)
            used_confidence.add(confidence)
            if membership == "away":
                day_away = True
            elif (membership == "departure" and item.kind == "transport"
                  and (away_since is not None or day_away) and return_activity is None):
                # 同一旅程段首次进入出发城市即为返程；到达后的同城移动不再改变它。
                return_activity = item
            current = target

        end_membership = scope.membership(current, departure)
        end_confidence = scope.confidence_of(current, departure)
        used_confidence.add(end_confidence)
        if end_confidence == _UNKNOWN:
            record = _day_record(day, current, "place_region_unknown")
            if not any(row["day_index"] == day.day_index for row in unverified_days):
                unverified_days.append(record)
            # 在已离开或已确认返程之后，未知的日终位置可能改变最终返程。
            if away_since is not None or segments or day_away:
                if not any(row["day_index"] == day.day_index for row in ambiguous_days):
                    ambiguous_days.append(record)
        elif end_confidence == _STRUCTURAL:
            record = _day_record(day, current, "place_region_unverified_structural")
            if not any(row["day_index"] == day.day_index for row in structural_days):
                structural_days.append(record)

        if end_membership == "away":
            if away_since is None:
                away_since = day.day_index
        elif end_membership == "departure":
            if away_since is not None or day_away:
                segments.append({
                    "leave_day": away_since if away_since is not None else day.day_index,
                    "return_day": day.day_index,
                    "return_activity_id": (return_activity.activity_id
                                           if return_activity is not None else None),
                    "return_place": current.name if current is not None else None,
                    "return_place_id": current.place_id if current is not None else None,
                    "status": "known" if return_activity is not None else "activity_missing",
                    "confidence": end_confidence,
                })
                away_since = None

    last = segments[-1] if segments else None
    if away_since is not None:
        status = "unclosed"
        reason = "trip_unclosed"
    elif ambiguous_days or (unverified_days and not segments):
        status = "ambiguous"
        reason = "return_place_unknown"
    elif segments:
        if last.get("status") == "activity_missing":
            # 日终回到出发城市但没有任何一条进入出发城市的显式交通：
            # 不满足“往返须有显式返程交通”，按未闭环进入交付评估。
            status = "unclosed"
            reason = "return_activity_missing"
        else:
            status = "known"
            reason = "final_return"
    else:
        status = "absent"
        reason = "no_return"

    if unverified_days:
        # 没有任何已确认旅程段时，未知不能借“出发地身份”包装成混合依据。
        basis = "mixed" if segments and _VERIFIED in used_confidence else "unverified"
    elif _UNKNOWN in used_confidence:
        basis = "mixed" if _VERIFIED in used_confidence else "unverified"
    elif _STRUCTURAL in used_confidence and _VERIFIED in used_confidence:
        basis = "mixed"
    elif _STRUCTURAL in used_confidence:
        basis = "structural_identity"
    else:
        basis = "verified_city" if departure_city else "unverified"

    return ReturnFact(
        status=status,
        day_index=last["return_day"] if last is not None else None,
        activity_id=last["return_activity_id"] if last is not None else None,
        target=departure.name,
        basis=basis,
        departure_city=departure_city,
        departure_province=departure_province,
        segments=tuple(segments),
        ambiguous_days=tuple(ambiguous_days),
        unverified_days=tuple(unverified_days),
        structural_days=tuple(structural_days),
        open_since=away_since,
        reason=reason,
    )
