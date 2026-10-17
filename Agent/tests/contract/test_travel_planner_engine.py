# -*- coding: utf-8 -*-
"""确定性候选行程规划引擎契约测试（B07-C11-E）。

覆盖：三级偏好池与确定性序、跨地区方向排序（簇级最近邻 + 簇内重排
取舍）、地点解析三路（坐标事实/region 解析/歧义不得任选/不可解析）、
每日负荷与天数不足的可见取舍、行程段 unavailable 语义、天气窗口、
blocked 候选、取消穿透、依赖缺席 fail-closed、确定性（同输入同输出）。

全部测试离线运行：无真实网络、无真实密钥、无真实地图/天气调用。
"""

import asyncio
from pathlib import Path

import pytest

from Agent.core.contracts import ErrorCode
from Agent.domain.planning_draft.planning import (
    FavoritePreference,
    PlanningDraft,
    PlanningDraftStatus,
    PlanningRequirements,
)
from Agent.domain.itinerary.travel_planning import (
    CapabilityState,
    CapabilityStatus,
    HeritageProjectLocation,
    InformationStatus,
    LocationPrecision,
    LocationRef,
    LocationSource,
    PoiHit,
    PoiSearchResult,
    RouteSummary,
    TransitOption,
    TransitSnapshot,
    candidate_to_payload,
)
from Agent.domain.itinerary.model_day_plan import parse_day_plan
from Agent.domain.itinerary.travel_planner_engine import (
    MAX_STOPS_PER_DAY,
    MAX_TRAVEL_MINUTES_PER_DAY,
    DeterministicItineraryPlanner,
    rank_by_distance,
)
from Agent.runtime import HarnessRuntimeError

from _travel_planning_fakes import (
    FakeGeocodingProvider,
    FakeHeritageLocationReader,
    FakeKnowledgeFillSource,
)

# 固定城市坐标（公开地理常识；测试数据，非 provider 返回）。
CITY = {
    "西安": ("108.94", "34.34", "陕西省西安市"),
    "延安": ("109.49", "36.59", "陕西省延安市"),
    "宝鸡": ("107.14", "34.36", "陕西省宝鸡市"),
    "咸阳": ("108.71", "34.33", "陕西省咸阳市"),
}

_BEIJING = LocationRef(
    raw_text="北京市", name="北京市", longitude="116.407", latitude="39.904",
    admin_region="北京市", precision=LocationPrecision.EXACT,
    source=LocationSource.PROVIDER,
)


def _fact(heritage_id: str, name: str, city: str) -> HeritageProjectLocation:
    lon, lat, region = CITY[city]
    return HeritageProjectLocation(
        heritage_id=heritage_id, name=name, region=region,
        longitude=lon, latitude=lat,
        precision=LocationPrecision.EXACT,
    )


def _region_fact(heritage_id: str, name: str, region: str) -> HeritageProjectLocation:
    return HeritageProjectLocation(
        heritage_id=heritage_id, name=name, region=region,
        precision=LocationPrecision.REGION,
    )


def _pref(heritage_id: str, name: str, priority: str, position: int) -> FavoritePreference:
    return FavoritePreference(
        heritage_id=heritage_id, name=name, category="传统音乐",
        region="陕西省", image_ref=None, priority=priority, position=position,
    )


def _draft(
    manual=(), favorites=(), *, travel_days: int = 2,
    plan_date: str = "2026-09-20",
) -> PlanningDraft:
    """测试草稿（favorites 由服务层按 heritage_id 升序构建——测试同序传入）。"""
    requirements = PlanningRequirements({
        "travel_days": {"value": travel_days, "source": "user_input"},
    })
    if plan_date:
        requirements = PlanningRequirements({
            "travel_days": {"value": travel_days, "source": "user_input"},
            "plan_date": {"value": plan_date, "source": "user_input"},
        })
    return PlanningDraft(
        draft_id="draft-engine", thread_id="thread-engine", actor_user_id="u1",
        status=PlanningDraftStatus.READY, requirements=requirements,
        manual_preferences=tuple(manual), favorite_preferences=tuple(favorites),
        version=1, created_at="now", updated_at="now",
    )


def _route_provider(*, minutes: int = 60) -> object:
    class _Routes:
        async def get_route(self, origin, stops, *, transport_mode):
            return RouteSummary(
                capability=CapabilityStatus(
                    state=CapabilityState.AVAILABLE, provider="fake_route",
                ),
                transport_mode=transport_mode, distance_km=50.0,
                duration_minutes=minutes,
                information_status=InformationStatus.ESTIMATED,
            )
    return _Routes()


def _planner(facts, *, routes="ok", geocoding=None, weather=None,
             knowledge_ids=(), transit=None,
             poi=None, poi_lookup=None) -> DeterministicItineraryPlanner:
    route = None if routes is None else (
        _route_provider() if routes == "ok" else routes
    )
    return DeterministicItineraryPlanner(
        heritage_location_reader=FakeHeritageLocationReader(facts),
        route_provider=route,
        weather_provider=weather,
        geocoding_provider=geocoding,
        knowledge_fill_source=FakeKnowledgeFillSource(knowledge_ids),
        transit_provider=transit,
        poi_provider=poi,
        poi_lookup=poi_lookup,
    )


def _run(planner, draft, *, origin=_BEIJING, transport_mode="self_driving",
         cancel_check=None, itinerary_id: str | None = None, **kwargs):
    return asyncio.run(planner.plan_itinerary(
        draft, origin=origin, transport_mode=transport_mode,
        cancel_check=cancel_check, itinerary_id=itinerary_id, **kwargs,
    ))


# ── 项目池与偏好优先级 ───────────────────────────────────────────────────

class TestPreferencePool:

    def test_manual_selection_excludes_other_favorites(self):
        """C44：其余收藏是推荐参考，不是用户选择。"""
        facts = {
            f"heritage-{i}": _fact(f"heritage-{i}", f"项目{i}", "西安")
            for i in range(1, 5)
        }
        draft = _draft(
            manual=(_pref("heritage-3", "项目3", "manual", 0),),
            favorites=(
                _pref("heritage-1", "项目1", "favorites", 0),
                _pref("heritage-2", "项目2", "favorites", 1),
            ),
            travel_days=1,
        )
        planner = _planner(facts, knowledge_ids=["heritage-4"])
        itinerary = _run(planner, draft)
        by_id = {
            s.heritage_id: s.preference_priority
            for d in itinerary.days for s in d.stops
        }
        # 手动勾选优先于其余收藏；候选 heritage-4 未被补足（密度已满足）。
        assert set(by_id) == {"heritage-3"}
        assert by_id["heritage-3"] == "manual"

    def test_knowledge_source_cannot_silently_add_projects(self):
        """补足按地理就近（距出发地或已选项目最近者优先），并如实标注层级。

        出发地北京；已选手动项目在西安。候选按
        ``min(距北京, 距西安)`` 排序：咸阳（邻西安，约 21km）＜ 宝鸡
        （距西安约 165km）＜ 延安（约 260km）。1 天目标 3 个 - 已选 1 个
        = 补足 2 个，故取咸阳与宝鸡，更远的延安不补。
        """
        facts = {
            "heritage-1": _fact("heritage-1", "项目1", "西安"),
            "heritage-2": _fact("heritage-2", "项目2", "延安"),
            "heritage-3": _fact("heritage-3", "项目3", "宝鸡"),
            "heritage-4": _fact("heritage-4", "项目4", "咸阳"),
        }
        draft = _draft(
            manual=(_pref("heritage-1", "项目1", "manual", 0),),
            travel_days=1,
        )
        planner = _planner(
            facts, knowledge_ids=["heritage-1", "heritage-2",
                                  "heritage-3", "heritage-4"],
        )
        itinerary = _run(planner, draft)
        by_id = {
            s.heritage_id: s.preference_priority
            for d in itinerary.days for s in d.stops
        }
        assert set(by_id) == {"heritage-1"}
        assert by_id["heritage-1"] == "manual"

    def test_favorites_without_selection_can_supply_autonomous_candidates(self):
        draft = _draft(favorites=(_pref("heritage-1", "项目1", "favorites", 0),))
        itinerary = _run(_planner({"heritage-1": _fact("heritage-1", "项目1", "西安")}), draft)
        assert [stop.heritage_id for day in itinerary.days for stop in day.stops] == ["heritage-1"]
        assert itinerary.days[0].stops[0].preference_priority == "favorites"


# ── 方向排序与取舍 ───────────────────────────────────────────────────────

class TestDirectionalOrdering:

    def test_cluster_level_nearest_neighbor_from_origin(self):
        """跨地区路线：从出发地起簇级最近邻（延安 → 西安 → 宝鸡）。"""
        facts = {
            "heritage-1": _fact("heritage-1", "宝鸡项目", "宝鸡"),
            "heritage-2": _fact("heritage-2", "西安项目", "西安"),
            "heritage-3": _fact("heritage-3", "延安项目", "延安"),
        }
        draft = _draft(
            manual=tuple(
                _pref(f"heritage-{i}", f"项目{i}", "manual", i - 1)
                for i in (1, 2, 3)
            ),
            travel_days=3,
        )
        planner = _planner(facts)
        itinerary = _run(planner, draft)
        ordered = [s.heritage_id for d in itinerary.days for s in d.stops]
        assert ordered == ["heritage-3", "heritage-2", "heritage-1"]

    def test_intra_cluster_reorder_produces_visible_tradeoff(self):
        """同簇内从到达点贪心重排：顺序变化生成 reordered 可见取舍。"""
        lon_base = 108.70
        facts = {
            heritage_id: HeritageProjectLocation(
                heritage_id=heritage_id, name=f"项目{index + 1}",
                region="陕西省西安市",
                longitude=str(lon_base + index * 0.3), latitude="34.34",
                precision=LocationPrecision.EXACT,
            )
            for index, heritage_id in enumerate(
                ("heritage-1", "heritage-2", "heritage-3")
            )
        }
        draft = _draft(
            manual=tuple(
                _pref(h, f"项目{i + 1}", "manual", i)
                for i, h in enumerate(("heritage-1", "heritage-2", "heritage-3"))
            ),
            travel_days=1,
        )
        planner = _planner(facts)
        itinerary = _run(planner, draft)
        reordered = [t for t in itinerary.tradeoffs if t.kind == "reordered"]
        assert reordered, "同簇重排必须生成可见取舍"
        assert all(not t.requires_confirmation for t in reordered)


# ── 地点 provenance（业务事实源） ────────────────────────────────────────

class TestLocationProvenance:

    def test_reader_fact_coordinates_carry_heritage_db_source(self):
        """事实源坐标 → 候选停靠点 source 必须如实为 heritage_db（B07-C12.1）。

        不得默认 user_input，也不得依赖 visit_note 文本承载 provenance。
        """
        facts = {"heritage-1": _fact("heritage-1", "项目1", "西安")}
        draft = _draft(manual=(_pref("heritage-1", "项目1", "manual", 0),),
                       travel_days=1)
        planner = _planner(facts)
        itinerary = _run(planner, draft)
        stop = itinerary.days[0].stops[0]
        assert stop.location.source is LocationSource.HERITAGE_DB
        assert stop.location.longitude == CITY["西安"][0]
        assert stop.location.latitude == CITY["西安"][1]

    def test_region_resolved_stop_keeps_provider_source(self):
        """region 粒度项目经地点解析：source 仍为 provider（既有语义不回退）。"""
        facts = {"heritage-9": _region_fact("heritage-9", "安塞腰鼓", "陕西省延安市")}
        planner = _planner(facts, geocoding=FakeGeocodingProvider())
        itinerary = _run(planner, self._region_draft())
        stop = itinerary.days[0].stops[0]
        assert stop.location.source is LocationSource.PROVIDER

    def _region_draft(self):
        return _draft(
            manual=(_pref("heritage-9", "安塞腰鼓", "manual", 0),),
            travel_days=1,
        )


# ── 地点解析（region 粒度项目） ──────────────────────────────────────────

class TestProjectLocationResolution:

    def _region_draft(self):
        return _draft(
            manual=(_pref("heritage-9", "安塞腰鼓", "manual", 0),),
            travel_days=1,
        )

    def test_region_fact_resolved_via_geocoding(self):
        facts = {"heritage-9": _region_fact("heritage-9", "安塞腰鼓", "陕西省延安市")}
        geocoding = FakeGeocodingProvider()
        planner = _planner(facts, geocoding=geocoding)
        itinerary = _run(planner, self._region_draft())
        assert len(itinerary.days[0].stops) == 1
        stop = itinerary.days[0].stops[0]
        assert stop.location.source is LocationSource.PROVIDER
        assert geocoding.calls[0][1] == "陕西省延安市"  # admin_hint 传入

    def test_ambiguous_resolution_never_autoselects(self):
        """歧义解析：不得任选候选——项目进待确认项，不进行程日。"""
        facts = {"heritage-9": _region_fact("heritage-9", "安塞腰鼓", "陕西省延安市")}
        planner = _planner(facts, geocoding=FakeGeocodingProvider("ambiguous"))
        itinerary = _run(planner, self._region_draft())
        assert itinerary.days == ()
        kinds = {item.kind for item in itinerary.pending_items}
        assert "ambiguous_location" in kinds
        blocked = [i for i in itinerary.pending_items if i.kind == "ambiguous_location"]
        assert "存在 2 个候选位置" in blocked[0].reason
        assert blocked[0].heritage_id == "heritage-9"

    def test_unresolvable_resolution_recorded_not_fabricated(self):
        facts = {"heritage-9": _region_fact("heritage-9", "安塞腰鼓", "陕西省延安市")}
        planner = _planner(facts, geocoding=FakeGeocodingProvider("unavailable"))
        itinerary = _run(planner, self._region_draft())
        assert itinerary.days == ()
        assert any(
            item.kind == "unresolvable_location" for item in itinerary.pending_items
        )

    def test_missing_fact_recorded_and_project_not_silently_dropped(self):
        """事实源缺席项目 → missing_location 待确认项（不静默消失）。"""
        draft = _draft(manual=(_pref("heritage-404", "不存在项目", "manual", 0),),
                       travel_days=1)
        planner = _planner({})
        itinerary = _run(planner, draft)
        assert itinerary.days == ()
        assert any(
            item.kind == "missing_location"
            and item.heritage_id == "heritage-404"
            for item in itinerary.pending_items
        )


# ── 每日负荷与天数不足 ───────────────────────────────────────────────────

class TestDailyLoad:

    def _facts(self, count: int):
        return {
            f"heritage-{i + 1}": _fact(
                f"heritage-{i + 1}", f"项目{i + 1}", "西安",
            )
            for i in range(count)
        }

    def test_short_nearby_visits_are_not_split_by_count_ratio(self):
        """低负荷同城项目允许同日安排，不按 ceil(项目数/天数) 分配。"""
        draft = _draft(
            manual=tuple(
                _pref(f"heritage-{i + 1}", f"项目{i + 1}", "manual", i)
                for i in range(MAX_STOPS_PER_DAY + 1)
            ),
            travel_days=2,
        )
        planner = _planner(self._facts(MAX_STOPS_PER_DAY + 1))
        itinerary = _run(planner, draft)
        assert [len(d.stops) for d in itinerary.days] == [4, 1]

    def test_max_stops_per_day_still_caps_even_spread(self):
        """均摊不得超过 MAX_STOPS_PER_DAY；超出的尾部落 dropped_conflict。"""
        draft = _draft(
            manual=tuple(
                _pref(f"heritage-{i + 1}", f"项目{i + 1}", "manual", i)
                for i in range(MAX_STOPS_PER_DAY * 2 + 1)
            ),
            travel_days=2,
        )
        planner = _planner(self._facts(MAX_STOPS_PER_DAY * 2 + 1))
        itinerary = _run(planner, draft)
        assert [len(d.stops) for d in itinerary.days] == [
            MAX_STOPS_PER_DAY, MAX_STOPS_PER_DAY,
        ]
        assert len([
            t for t in itinerary.tradeoffs if t.kind == "dropped_conflict"
        ]) == 1

    def test_days_shortfall_drops_tail_with_visible_tradeoff(self):
        """天数不足：方向尾部的项目被筛除且取舍可见（不静默丢弃）。"""
        draft = _draft(
            manual=tuple(
                _pref(f"heritage-{i + 1}", f"项目{i + 1}", "manual", i)
                for i in range(MAX_STOPS_PER_DAY + 2)
            ),
            travel_days=1,
        )
        planner = _planner(self._facts(MAX_STOPS_PER_DAY + 2))
        itinerary = _run(planner, draft)
        kept = [s.heritage_id for s in itinerary.days[0].stops]
        assert len(kept) == MAX_STOPS_PER_DAY
        dropped = [t for t in itinerary.tradeoffs if t.kind == "dropped_conflict"]
        assert len(dropped) == 2
        assert all(t.requires_confirmation for t in dropped)

    def test_travel_minutes_over_limit_postpones_to_next_day(self):
        """行车时长上限迫使的顺延留 time_constraint（区别于均摊的静默分布）。

        4 个项目 / 3 天 → 均摊容量 ceil(4/3)=2；每段 300 分钟使第二站起
        当日累计即超 480 分钟上限——顺延由**时长**迫使而非容量，故记取舍。
        """
        class _SlowRoutes:
            async def get_route(self, origin, stops, *, transport_mode):
                return RouteSummary(
                    capability=CapabilityStatus(
                        state=CapabilityState.AVAILABLE, provider="fake_route",
                    ),
                    transport_mode=transport_mode, distance_km=300.0,
                    duration_minutes=300,
                    information_status=InformationStatus.ESTIMATED,
                )

        draft = _draft(
            manual=tuple(
                _pref(f"heritage-{i}", f"项目{i}", "manual", i - 1)
                for i in range(1, 5)
            ),
            travel_days=3,
        )
        planner = _planner(self._facts(4), routes=_SlowRoutes())
        itinerary = _run(planner, draft)
        # C54 no longer reserves a day by code for direct return; three
        # requested days remain available for model/user placement.
        assert [len(d.stops) for d in itinerary.days] == [1, 1, 1]
        assert itinerary.return_journey.day_index == 3
        # 第 4 个因已无后续日而筛除；前两次顺延均留下时长上限取舍。
        assert len([
            t for t in itinerary.tradeoffs if t.kind == "time_constraint"
        ]) >= 1
        assert any(
            t.kind == "dropped_conflict" for t in itinerary.tradeoffs
        )


# ── 行程段与天气（unavailable 语义） ─────────────────────────────────────

class TestLegsAndWeather:

    def test_route_provider_missing_yields_unavailable_legs(self):
        facts = {"heritage-1": _fact("heritage-1", "项目1", "西安")}
        draft = _draft(manual=(_pref("heritage-1", "项目1", "manual", 0),),
                       travel_days=1)
        planner = _planner(facts, routes=None)
        itinerary = _run(planner, draft)
        assert itinerary.legs
        for leg in itinerary.legs:
            assert leg.information_status is InformationStatus.UNAVAILABLE
            assert leg.distance_km is None and leg.duration_minutes is None
        assert any(
            item.kind == "provider_unavailable" for item in itinerary.pending_items
        )

    def test_weather_provider_missing_adds_pending_item(self):
        facts = {"heritage-1": _fact("heritage-1", "项目1", "西安")}
        draft = _draft(manual=(_pref("heritage-1", "项目1", "manual", 0),),
                       travel_days=1)
        planner = _planner(facts)
        itinerary = _run(planner, draft)
        assert any(
            item.kind == "weather_unavailable" for item in itinerary.pending_items
        )

    def test_weather_windows_attached_when_available(self):
        from Agent.domain.itinerary.travel_planning import WeatherSnapshot, WeatherWindow

        class _Weather:
            async def get_weather_window(self, location, date_start, date_end):
                return WeatherSnapshot(
                    capability=CapabilityStatus(
                        state=CapabilityState.AVAILABLE, provider="fake_weather",
                    ),
                    windows=(WeatherWindow(
                        date_start=date_start, date_end=date_end,
                        summary="以出行当日实际预报为准",
                        information_status=InformationStatus.NEEDS_CONFIRMATION,
                    ),),
                )

        facts = {"heritage-1": _fact("heritage-1", "项目1", "西安")}
        draft = _draft(manual=(_pref("heritage-1", "项目1", "manual", 0),),
                       travel_days=1)
        planner = _planner(facts, weather=_Weather())
        itinerary = _run(planner, draft)
        # 单日行程 → 一个单日窗口，归属为当日目的地（不是出发地）。
        assert [w.date_start for w in itinerary.weather] == ["2026-09-20"]
        assert all(
            w.date_start == w.date_end for w in itinerary.weather
        )
        assert all(
            w.location_name == "项目1" and w.admin_region == "陕西省西安市"
            for w in itinerary.weather
        )

    def test_no_plan_date_means_no_weather_query(self):
        from Agent.domain.itinerary.travel_planning import WeatherSnapshot

        class _Weather:
            def __init__(self):
                self.calls = 0

            async def get_weather_window(self, location, date_start, date_end):
                self.calls += 1
                return WeatherSnapshot(
                    capability=CapabilityStatus(
                        state=CapabilityState.AVAILABLE, provider="fake_weather",
                    ),
                )

        facts = {"heritage-1": _fact("heritage-1", "项目1", "西安")}
        draft = _draft(manual=(_pref("heritage-1", "项目1", "manual", 0),),
                       travel_days=1, plan_date="")
        weather = _Weather()
        planner = _planner(facts, weather=weather)
        itinerary = _run(planner, draft)
        assert weather.calls == 0
        assert itinerary.days[0].plan_date is None  # 缺省即缺省，不伪称日期


# ── 天气按目的地查询（B07-C12.1） ────────────────────────────────────────

class TestDestinationWeather:
    """天气必须按实际行程目的地查询，且窗口可追溯到地点/行程日。"""

    class _RecordingWeather:
        """记录每次调用地点与日期区间的天气替身（单窗口单日语义）。"""

        def __init__(self, *, fail_on_call=None):
            self.calls = []
            self._fail_on_call = fail_on_call

        async def get_weather_window(self, location, date_start, date_end):
            self.calls.append((location.name, location.admin_region,
                               date_start, date_end))
            if self._fail_on_call is not None \
                    and len(self.calls) == self._fail_on_call:
                # 模拟 provider 下游异常（引擎须将其归一为待确认项）。
                raise RuntimeError("weather downstream failure")
            from Agent.domain.itinerary.travel_planning import WeatherSnapshot, WeatherWindow

            return WeatherSnapshot(
                capability=CapabilityStatus(
                    state=CapabilityState.AVAILABLE, provider="fake_weather",
                ),
                windows=(WeatherWindow(
                    date_start=date_start, date_end=date_end,
                    summary="以出行当日实际预报为准",
                    information_status=InformationStatus.ESTIMATED,
                ),),
            )

    def test_weather_queried_at_destination_not_origin(self):
        """北京出发、陕西西安游览：provider 实际收到的是西安坐标地点。"""
        facts = {"heritage-1": _fact("heritage-1", "安塞腰鼓", "西安")}
        draft = _draft(manual=(_pref("heritage-1", "安塞腰鼓", "manual", 0),),
                       travel_days=1)
        weather = self._RecordingWeather()
        planner = _planner(facts, weather=weather)
        itinerary = _run(planner, draft)  # origin=_BEIJING
        assert len(weather.calls) == 1
        name, region, date_start, date_end = weather.calls[0]
        assert name == "安塞腰鼓"
        assert region == "陕西省西安市"
        assert (date_start, date_end) == ("2026-09-20", "2026-09-20")
        assert all(call[0] != "北京市" for call in weather.calls)

    def test_multi_city_windows_traceable_to_their_day_location(self):
        """跨城市多天：每窗口归属与对应行程日首停靠地点一致。

        （每日负荷分配对近距离项目不强制分天，多天分布直接以
        ``_weather_windows`` 的 daily 输入形态构造——被测对象是
        逐日查询与归属，不是分配器。）
        """
        from Agent.domain.itinerary.travel_planning import ItineraryStop

        def _stop(name: str, city: str) -> ItineraryStop:
            lon, lat, region = CITY[city]
            return ItineraryStop(
                heritage_id="heritage-1",
                location=LocationRef(
                    raw_text=name, name=name, longitude=lon, latitude=lat,
                    admin_region=region, precision=LocationPrecision.EXACT,
                ),
                preference_priority="manual",
            )

        day1 = _stop("延安项目", "延安")
        day2 = _stop("宝鸡项目", "宝鸡")
        daily = [([day1], "2026-09-20"), ([day2], "2026-09-21")]
        weather = self._RecordingWeather()
        planner = _planner({}, weather=weather)
        windows, pending = asyncio.run(planner._weather_windows(daily))
        assert pending == []
        day_anchors = [(day1.location.name, day1.location.admin_region),
                       (day2.location.name, day2.location.admin_region)]
        # 每次调用地点 = 对应行程日首停靠（day1 → 延安，day2 → 宝鸡）。
        assert [call[:2] for call in weather.calls] == day_anchors
        assert [call[2] for call in weather.calls] == [
            "2026-09-20", "2026-09-21",
        ]
        assert day_anchors[0][1] == "陕西省延安市"
        assert day_anchors[1][1] == "陕西省宝鸡市"
        # 窗口携带归属（不存在无法判断城市的裸天气数据）。
        assert [(w.location_name, w.admin_region) for w in windows] \
            == day_anchors

    def test_one_day_failure_records_pending_keeps_other_days(self):
        """某日查询失败：该日无窗口 + weather_unavailable 待确认；其余日保留。"""
        from Agent.domain.itinerary.travel_planning import ItineraryStop

        def _stop(name: str, city: str) -> ItineraryStop:
            lon, lat, region = CITY[city]
            return ItineraryStop(
                heritage_id="heritage-1",
                location=LocationRef(
                    raw_text=name, name=name, longitude=lon, latitude=lat,
                    admin_region=region, precision=LocationPrecision.EXACT,
                ),
                preference_priority="manual",
            )

        day1 = _stop("延安项目", "延安")
        day2 = _stop("宝鸡项目", "宝鸡")
        daily = [([day1], "2026-09-20"), ([day2], "2026-09-21")]
        weather = self._RecordingWeather(fail_on_call=2)  # 第二天失败
        planner = _planner({}, weather=weather)
        windows, pending = asyncio.run(planner._weather_windows(daily))
        assert len(windows) == 1
        assert windows[0].location_name == "延安项目"
        assert [item.kind for item in pending] == ["weather_unavailable"]

    def test_flexible_days_have_weather_reference_without_extra_stops(self):
        """留白查已知区域，返程查抵达地；不增加行程项目。"""
        facts = {"heritage-1": _fact("heritage-1", "项目1", "西安")}
        draft = _draft(manual=(_pref("heritage-1", "项目1", "manual", 0),),
                       travel_days=3)
        weather = self._RecordingWeather()
        planner = _planner(facts, weather=weather)
        itinerary = _run(planner, draft)
        assert len(weather.calls) == 3
        assert len(itinerary.weather) == 3
        assert sum(len(day.stops) for day in itinerary.days) == 1
        assert "留白日参考区域" in itinerary.weather[1].location_name
        assert "返程目的地" in itinerary.weather[2].location_name

    def test_no_known_location_makes_no_weather_query(self):
        weather = self._RecordingWeather()
        planner = _planner({}, weather=weather)
        windows, _ = asyncio.run(planner._weather_windows([([], "2026-09-20")]))
        assert not weather.calls and not windows


# ── 出发段交通可达性（B07-C15；TransitProvider 受控消费） ────────────────

def _usable_transit_snapshot(
    *, options, state: CapabilityState = CapabilityState.AVAILABLE,
) -> TransitSnapshot:
    return TransitSnapshot(
        capability=CapabilityStatus(state=state, provider="fake_transit"),
        options=options,
    )


class _StubTransit:
    """交通可达性替身：记录 (origin, destination) 调用并可配置快照/异常。"""

    def __init__(self, *, snapshot=None, error=None):
        self.calls = []
        self._snapshot = snapshot
        self._error = error

    async def get_transit_options(self, origin, destination):
        self.calls.append((origin.name, destination.name))
        if self._error is not None:
            raise self._error
        return self._snapshot


_UNREACHABLE_PUBLIC = TransitOption(
    transport_mode="public_transport", reachable=False,
    information_status=InformationStatus.UNAVAILABLE,
    note="暂无可达公共交通方案",
)


class TestOriginTransitOptions:
    """出发段交通可达性：增强参考维度——缺席不查询，失败可见，如实承载。"""

    def _single_stop_draft(self):
        facts = {"heritage-1": _fact("heritage-1", "安塞腰鼓", "西安")}
        draft = _draft(manual=(_pref("heritage-1", "安塞腰鼓", "manual", 0),),
                       travel_days=1)
        return facts, draft

    def test_transit_absent_no_query_no_pending_shape_unchanged(self):
        """能力缺席（默认）：不查询、无该维度、不新增待确认项（既有形状）。"""
        facts, draft = self._single_stop_draft()
        planner = _planner(facts)  # transit_provider 缺省 None
        itinerary = _run(planner, draft)
        assert itinerary.transit_options == ()
        assert all(
            item.kind != "provider_unavailable"
            for item in itinerary.pending_items
        )

    def test_usable_snapshot_carried_verbatim_at_origin_leg(self):
        """可用快照原样承载（不翻译不重排不过滤）；查询点 = 出发地→排序后首站。"""
        facts, draft = self._single_stop_draft()
        options = (
            TransitOption(
                transport_mode="public_transport", reachable=True,
                estimated_minutes=90,
                information_status=InformationStatus.ESTIMATED,
            ),
            TransitOption(
                transport_mode="high_speed_rail", reachable=True,
                estimated_minutes=60,
                information_status=InformationStatus.ESTIMATED,
            ),
        )
        transit = _StubTransit(snapshot=_usable_transit_snapshot(options=options))
        planner = _planner(facts, transit=transit)
        itinerary = _run(planner, draft)  # origin=_BEIJING, mode=self_driving
        assert itinerary.transit_options == options
        assert transit.calls == [("北京市", "安塞腰鼓")]
        # 自驾不在公共交通族快照中：不判定不可达（不伪造）。
        assert all(
            tradeoff.kind != "transport_unreachable"
            for tradeoff in itinerary.tradeoffs
        )

    def test_provider_failure_records_pending_keeps_structure(self):
        """已装配而调用失败：provider_unavailable 待确认 + 空维度 + 不阻塞行程。"""
        facts, draft = self._single_stop_draft()
        transit = _StubTransit(error=RuntimeError("transit downstream"))
        planner = _planner(facts, transit=transit)
        itinerary = _run(planner, draft)
        assert itinerary.transit_options == ()
        items = [item for item in itinerary.pending_items
                 if item.kind == "provider_unavailable"]
        assert len(items) == 1
        assert "交通可达性信息暂不可用" in items[0].reason
        assert len(itinerary.days) == 1  # 行程结构不受影响

    def test_unusable_snapshot_records_pending(self):
        facts, draft = self._single_stop_draft()
        transit = _StubTransit(snapshot=_usable_transit_snapshot(
            options=(), state=CapabilityState.FAILED,
        ))
        planner = _planner(facts, transit=transit)
        itinerary = _run(planner, draft)
        assert itinerary.transit_options == ()
        assert any(
            item.kind == "provider_unavailable"
            for item in itinerary.pending_items
        )

    def test_blocked_candidate_makes_no_transit_query(self):
        """blocked 候选（days=()）：无可成行行程，不发起交通查询。"""
        transit = _StubTransit(snapshot=_usable_transit_snapshot(options=()))
        planner = _planner({}, transit=transit)  # 全部项目缺地点事实
        draft = _draft(manual=(_pref("heritage-9", "缺事实项目", "manual", 0),),
                       travel_days=1)
        itinerary = _run(planner, draft)
        assert itinerary.days == ()
        assert transit.calls == []

    def test_unreachable_selected_mode_produces_tradeoff(self):
        """所选方式在快照中不可达：取舍显式可见（接受门要求知悉）。"""
        facts, draft = self._single_stop_draft()
        transit = _StubTransit(snapshot=_usable_transit_snapshot(
            options=(_UNREACHABLE_PUBLIC,),
        ))
        planner = _planner(facts, transit=transit)
        itinerary = _run(planner, draft, transport_mode="public_transport")
        notes = [t for t in itinerary.tradeoffs
                 if t.kind == "transport_unreachable"]
        assert len(notes) == 1
        assert notes[0].requires_confirmation is True
        assert "所选出行方式" in notes[0].reason

    def test_undecided_mode_produces_no_transport_tradeoff(self):
        """undecided：无所选方式（假设声明已覆盖），不产出方式取舍。"""
        facts, draft = self._single_stop_draft()
        transit = _StubTransit(snapshot=_usable_transit_snapshot(
            options=(_UNREACHABLE_PUBLIC,),
        ))
        planner = _planner(facts, transit=transit)
        itinerary = _run(planner, draft, transport_mode="undecided")
        assert all(
            tradeoff.kind != "transport_unreachable"
            for tradeoff in itinerary.tradeoffs
        )

    def test_mode_absent_from_snapshot_not_judged_unreachable(self):
        """快照中无同名选项（如自驾）：不判定该方式不可达（不伪造）。"""
        facts, draft = self._single_stop_draft()
        options = (TransitOption(
            transport_mode="public_transport", reachable=True,
            estimated_minutes=90,
            information_status=InformationStatus.ESTIMATED,
        ),)
        transit = _StubTransit(snapshot=_usable_transit_snapshot(options=options))
        planner = _planner(facts, transit=transit)
        itinerary = _run(planner, draft, transport_mode="self_driving")
        assert itinerary.transit_options == options
        assert all(
            tradeoff.kind != "transport_unreachable"
            for tradeoff in itinerary.tradeoffs
        )

    def test_transit_options_deterministic(self):
        facts, draft = self._single_stop_draft()
        options = (
            TransitOption(
                transport_mode="public_transport", reachable=True,
                estimated_minutes=90,
                information_status=InformationStatus.ESTIMATED,
            ),
        )
        transit = _StubTransit(snapshot=_usable_transit_snapshot(options=options))
        first = _run(
            _planner(facts, transit=transit), draft, itinerary_id="itin-fix",
        )
        second = _run(
            _planner(facts, transit=transit), draft, itinerary_id="itin-fix",
        )
        # created_at 为生成时刻（既有惯例）：逐字段比较确定性行为。
        for field in ("itinerary_id", "draft_id", "origin", "days", "legs",
                      "tradeoffs", "pending_items", "weather",
                      "transit_options", "assumptions"):
            assert getattr(first, field) == getattr(second, field), field


# ── 日期派生 / blocked 候选 / 取消 / fail-closed / 确定性 ────────────────

class TestEngineBoundaries:

    def test_plan_date_derives_daily_dates(self):
        facts = {
            "heritage-1": _fact("heritage-1", "项目1", "西安"),
            "heritage-2": _fact("heritage-2", "项目2", "西安"),
        }
        draft = _draft(
            manual=(
                _pref("heritage-1", "项目1", "manual", 0),
                _pref("heritage-2", "项目2", "manual", 1),
            ),
            travel_days=2, plan_date="2026-10-01",
        )
        planner = _planner(facts)
        itinerary = _run(planner, draft)
        assert itinerary.days[0].plan_date == "2026-10-01"
        assert itinerary.days[1].plan_date == "2026-10-02"

    def test_all_projects_blocked_yields_blocked_candidate(self):
        draft = _draft(manual=(_pref("heritage-404", "不存在项目", "manual", 0),),
                       travel_days=1)
        planner = _planner({})
        itinerary = _run(planner, draft)
        assert itinerary.days == ()
        assert itinerary.pending_items  # blocked 候选必须说明缺口
        # blocked 候选同样可持久化（payload 往返）。
        payload = candidate_to_payload(itinerary)
        assert payload["days"] == []

    def test_reader_missing_raises_unavailable(self):
        draft = _draft(manual=(_pref("heritage-1", "项目1", "manual", 0),),
                       travel_days=1)
        planner = DeterministicItineraryPlanner(heritage_location_reader=None)
        with pytest.raises(HarnessRuntimeError) as exc_info:
            _run(planner, draft)
        assert "旅行规划能力暂不可用" in str(exc_info.value)

    def test_cancel_check_called_and_exception_propagates(self):
        facts = {
            f"heritage-{i + 1}": _fact(f"heritage-{i + 1}", f"项目{i + 1}", "西安")
            for i in range(3)
        }
        draft = _draft(
            manual=tuple(
                _pref(f"heritage-{i + 1}", f"项目{i + 1}", "manual", i)
                for i in range(3)
            ),
            travel_days=1,
        )

        class _Cancelled(Exception):
            pass

        calls = {"n": 0}

        def cancel_check():
            calls["n"] += 1
            raise _Cancelled()

        planner = _planner(facts)
        with pytest.raises(_Cancelled):
            _run(planner, draft, cancel_check=cancel_check)
        assert calls["n"] >= 1

    def test_deterministic_same_input_same_output(self):
        facts = {
            f"heritage-{i + 1}": _fact(f"heritage-{i + 1}", f"项目{i + 1}", "西安")
            for i in range(5)
        }
        draft = _draft(
            manual=tuple(
                _pref(f"heritage-{i + 1}", f"项目{i + 1}", "manual", i)
                for i in range(3)
            ),
            favorites=(_pref("heritage-4", "项目4", "favorites", 0),),
            travel_days=2,
        )
        planner = _planner(facts, knowledge_ids=["heritage-5"])
        # itinerary_id 由调用方供给；供给后同输入同输出（created_at 为生成时刻）。
        first = _run(planner, draft, itinerary_id="itin-det")
        second = _run(planner, draft, itinerary_id="itin-det")
        for field in ("itinerary_id", "draft_id", "origin", "days", "legs",
                      "tradeoffs", "pending_items", "weather",
                      "transit_options", "assumptions"):
            assert getattr(first, field) == getattr(second, field), field


# ── 邻近排序（B07-C33） ───────────────────────────────────────────────────

class TestRankByDistance:
    """``rank_by_distance``：距离口径唯一，未知不被伪装成「很远」。"""

    def _seed(self):
        return _fact("heritage-1", "安塞腰鼓", "西安")

    def test_sorted_ascending_and_seed_excluded(self):
        ranking = rank_by_distance(
            self._seed(),
            [_fact("heritage-9", "无坐标", "延安"), self._seed(),
             _fact("heritage-3", "宝鸡项目", "宝鸡"),
             _fact("heritage-2", "咸阳项目", "咸阳")],
            limit=10,
        )

        names = [location.heritage_id for location, _ in ranking.ranked]
        assert names == ["heritage-2", "heritage-3", "heritage-9"]
        distances = [distance for _, distance in ranking.ranked]
        assert distances == sorted(distances)

    def test_seed_without_coords_fails_closed(self):
        with pytest.raises(HarnessRuntimeError) as excinfo:
            rank_by_distance(
                _region_fact("heritage-1", "安塞腰鼓", "陕西省延安市"),
                [_fact("heritage-2", "咸阳项目", "咸阳")],
                limit=5,
            )

        assert excinfo.value.error.code is ErrorCode.VALIDATION_ERROR

    def test_candidates_without_coords_are_unrankable_not_far(self):
        ranking = rank_by_distance(
            self._seed(),
            [_region_fact("heritage-7", "只有地区", "陕西省延安市"),
             _fact("heritage-2", "咸阳项目", "咸阳")],
            limit=5,
        )

        assert [location.heritage_id for location, _ in ranking.ranked] == [
            "heritage-2",
        ]
        assert [location.heritage_id for location in ranking.unrankable] == [
            "heritage-7",
        ]

    def test_max_distance_is_inclusive(self):
        candidates = [_fact("heritage-2", "咸阳项目", "咸阳")]
        exact = rank_by_distance(self._seed(), candidates, limit=5)

        boundary = exact.ranked[0][1]
        at_boundary = rank_by_distance(
            self._seed(), candidates, limit=5, max_distance_km=boundary,
        )
        just_under = rank_by_distance(
            self._seed(), candidates, limit=5,
            max_distance_km=boundary - 0.001,
        )

        assert len(at_boundary.ranked) == 1
        assert just_under.ranked == ()

    def test_limit_caps_ranked_but_not_the_unrankable_report(self):
        ranking = rank_by_distance(
            self._seed(),
            [_fact("heritage-2", "咸阳项目", "咸阳"),
             _fact("heritage-3", "宝鸡项目", "宝鸡"),
             _region_fact("heritage-7", "只有地区", "陕西省延安市")],
            limit=1,
        )

        assert len(ranking.ranked) == 1
        assert len(ranking.unrankable) == 1

    def test_zero_limit_yields_no_ranked_but_keeps_unrankable(self):
        ranking = rank_by_distance(
            self._seed(),
            [_fact("heritage-2", "咸阳项目", "咸阳"),
             _region_fact("heritage-7", "只有地区", "陕西省延安市")],
            limit=0,
        )

        assert ranking.ranked == ()
        assert len(ranking.unrankable) == 1

    def test_ties_break_by_heritage_id_not_input_order(self):
        first = _fact("heritage-3", "同名项目甲", "咸阳")
        second = _fact("heritage-2", "同名项目乙", "咸阳")

        forward = rank_by_distance(self._seed(), [first, second], limit=5)
        backward = rank_by_distance(self._seed(), [second, first], limit=5)

        assert [location.heritage_id for location, _ in forward.ranked] == [
            "heritage-2", "heritage-3",
        ]
        assert forward == backward

    def test_empty_candidates_yield_empty_ranking(self):
        ranking = rank_by_distance(self._seed(), [], limit=5)

        assert ranking.ranked == ()
        assert ranking.unrankable == ()



# ── E1（D-22）：餐饮事实供给进分日 context，决策归模型 ────────────────

def _poi_provider(*names, error=None, calls=None):
    """可观测的 POI 替身：记录调用参数，按给定店名返回命中。"""
    class _Poi:
        async def search_around(self, center, *, keywords="",
                                radius_meters=0, limit=0):
            if calls is not None:
                calls.append({
                    "center": center, "keywords": keywords,
                    "radius_meters": radius_meters, "limit": limit,
                })
            if error is not None:
                raise error
            return PoiSearchResult(
                capability=CapabilityStatus(
                    state=CapabilityState.AVAILABLE, provider="fake_poi",
                ),
                hits=tuple(
                    PoiHit(poi_id="p" + str(i), name=name, address="测试地址")
                    for i, name in enumerate(names)
                ),
            )
    return _Poi()


def _meal_fixture(poi=None, *, days: int = 1, day_planner=None, poi_lookup=None):
    """一个必然排出午餐块的单日行程（E1：分日路径/回退路径皆可）。

    三个西安项目 + 每段 60 分钟车程：09:00 出发 → 10:00 到第一站 →
    11:00 看完 → 12:00 到第二站时游标正好落进午餐窗口（12:00–14:30），
    故必然排出一个午餐块。少于三个站走不到那个窗口。
    ``day_planner``（分日路径）与 ``poi_lookup``（事实前供给）经
    :func:`_run` 透传给 :meth:`plan_itinerary`。
    """
    facts = {
        f"heritage-{i}": _fact(f"heritage-{i}", f"项目{i}", "西安")
        for i in (1, 2, 3)
    }
    draft = _draft(
        manual=tuple(
            _pref(f"heritage-{i}", f"项目{i}", "manual", i - 1)
            for i in (1, 2, 3)
        ),
        travel_days=days,
    )
    return _run(_planner(facts, poi=poi, poi_lookup=poi_lookup), draft,
                day_planner=day_planner)


def _meal_labels(candidate) -> list[str]:
    return [
        block.label for day in candidate.days for block in day.blocks
        if block.kind == "meal"
    ]


class _ScriptedDayPlanner:
    """记录 context、返回预编排分日（E1 事实前供给的行为锚点）。"""

    def __init__(self, meal_note=""):
        self.meal_note = meal_note
        self.contexts = []

    async def arrange(self, context, **_kwargs):
        self.contexts.append(context)
        ids = [item["heritage_id"] for item in context["stops"]]
        days = [{
            "stop_ids": ids, "start_time": "09:00",
            "theme": "当日安排", "visit_minutes": {value: 60 for value in ids},
        }]
        if self.meal_note:
            days[0]["meal_note"] = self.meal_note
        return parse_day_plan({"days": days}, allowed_ids=ids,
                              day_count=context["day_count"])


class TestMealFactSupply:
    """E1/D-22：餐饮事实由供给服务进分日 context，决策（meal_note）归模型。

    旧 ``TestMealPoiWiring``（引擎检索注入午餐 label）随
    ``_attach_meal_pois`` 退役；"照单全收/截断/检索词"的参数纪律移到
    装配层闭包（``LocalTravelProviderBundle.build_meal_poi_lookup``）。
    """

    def test_supply_reaches_day_context_by_stop(self):
        calls = []

        async def lookup(location):
            calls.append(location)
            return ("老孙家泡馍（西大街）",)

        scripted = _ScriptedDayPlanner()
        candidate = _meal_fixture(day_planner=scripted.arrange, poi_lookup=lookup)
        assert calls, "供给服务应按停靠点被调用"
        stops = scripted.contexts[0]["stops"]
        assert all("nearby_food" in item for item in stops)
        assert stops[0]["nearby_food"] == ["老孙家泡馍（西大街）"]
        assert candidate.days, "供给本身不得影响排程"

    def test_model_meal_note_lands_in_lunch_block_with_reference_wording(self):
        candidate = _meal_fixture(
            day_planner=_ScriptedDayPlanner(meal_note="老孙家泡馍").arrange)
        labels = _meal_labels(candidate)
        assert labels, "需要真的排出午餐块"
        for label in labels:
            assert "老孙家泡馍" in label
            # P5-c：模型给的仍是建议，以「参考」标记——免责口径统一收在
            # 报告尾注，不再逐条堆"未核实/请自行确认"。
            assert "（参考）" in label
            assert "最近" not in label
            assert not any(unit in label for unit in ("米", "km", "公里"))

    def test_meal_note_absent_keeps_plain_label(self):
        candidate = _meal_fixture(day_planner=_ScriptedDayPlanner().arrange)
        assert _meal_labels(candidate)
        for label in _meal_labels(candidate):
            assert label == "午餐时段（建议在行程沿线自行安排）"
            assert "没有" not in label and "暂无" not in label

    def test_supply_failure_degrades_without_blocking(self):
        async def broken(location):
            raise RuntimeError("poi down")

        scripted = _ScriptedDayPlanner(meal_note="自带干粮更稳妥")
        candidate = _meal_fixture(day_planner=scripted.arrange, poi_lookup=broken)
        assert candidate.days and candidate.days[0].stops
        assert all(
            item["nearby_food"] == [] for item in scripted.contexts[0]["stops"]
        )
        assert not [item for item in candidate.pending_items if "餐" in item.reason]

    def test_meal_block_stays_needs_confirmation(self):
        candidate = _meal_fixture(
            day_planner=_ScriptedDayPlanner(meal_note="某店").arrange)
        meals = [block for day in candidate.days for block in day.blocks
                 if block.kind == "meal"]
        assert meals
        for block in meals:
            assert block.information_status is InformationStatus.NEEDS_CONFIRMATION

    def test_meal_note_survives_payload_roundtrip(self):
        """落点写进 ``label``（既有字段）⇒ 序列化天然承载（不升版不迁移）。"""
        from Agent.domain.itinerary.travel_planning import (
            candidate_from_payload, candidate_to_payload,
        )
        candidate = _meal_fixture(
            day_planner=_ScriptedDayPlanner(meal_note="德发长饺子").arrange)
        restored = candidate_from_payload(candidate_to_payload(candidate))
        assert any(
            "德发长饺子" in block.label
            for day in restored.days for block in day.blocks
        )

    def test_meal_lookup_is_assembly_side_service(self):
        """照单全收的检索纪律在装配层闭包：顺序保留、截断取前 N、不排序。"""
        from Agent.infrastructure.travel.local_assembly import (
            build_local_travel_providers,
        )
        env = {
            "AMAP_API_KEY": "fake-key",
            "AMAP_API_URL": "https://restapi.amap.com",
            "AGENT_CORPUS_DB_PORT": "3306",
            **{key: "x" for key in (
                "AGENT_CORPUS_DB_HOST", "AGENT_CORPUS_DB_NAME", "AGENT_CORPUS_DB_USER",
                "AGENT_CORPUS_DB_PASSWORD")},
        }
        bundle = build_local_travel_providers(env=env)
        bundle.poi = _poi_provider("zzz_最后", "aaa_最前", "mmm_中间", "店四", "店五")
        lookup = bundle.build_meal_poi_lookup()
        assert lookup is not None
        names = asyncio.run(lookup(_BEIJING))
        # provider 返回顺序原样保留（不排序）；前 3 之外按装配条数截断。
        assert names == ["zzz_最后（测试地址）", "aaa_最前（测试地址）",
                         "mmm_中间（测试地址）"]

    def test_domain_keeps_no_meal_decision_hardcode(self):
        """E1 守卫：domain 引擎零写死餐饮检索词/参数/注入逻辑（fail-not-skip）。"""
        source = (Path(__file__).resolve().parents[2]
                  / "domain" / "itinerary" / "travel_planner_engine.py"
                  ).read_text(encoding="utf-8")
        assert "地方菜" not in source
        assert "_MEAL_POI" not in source
        assert "def _attach_meal_pois" not in source
        assert "_VISIT_MINUTES_BY_CATEGORY" not in source
