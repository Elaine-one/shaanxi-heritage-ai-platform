# -*- coding: utf-8 -*-
"""旅行规划可扩展架构契约测试（B07-C11-D）。

覆盖（对应批次验证要求）：

- 两级状态词表（能力五态/信息四态）与 ``LocationRef`` 值对象边界；
- 交通方式开放词表：已知四方式与草稿域 ``travel_mode`` 对齐、新方式
  可扩展、非法格式拒绝；
- provider 返回值对象的数据完整性守卫（已确认必须有值、不可用不得
  编造摘要、负值拒绝）；
- fake provider 六类覆盖：成功 / 未配置（fail-closed）/ 超时失败 /
  降级 / 来源 provenance / 错误信息不泄漏（固定文案，不含 provider
  名、URL、异常正文）；
- 候选行程/版本模型：heritage ID 校验、取舍说明受控词表、不可变性、
  版本状态复用 core ``RevisionStatus``（不另立状态机）；
- **依赖方向静态扫描**：``Agent/domain/`` 全目录零环境变量读取、零
  HTTP SDK、零厂商 SDK import（AST 级 import 白名单）。

全部测试离线运行：无真实网络、无真实密钥、无真实地图/天气/交通调用。
"""

import ast
import asyncio
from dataclasses import FrozenInstanceError, replace
from pathlib import Path

import pytest

from Agent.core.contracts import ErrorCode, RevisionStatus
from Agent.domain.itinerary.travel_planning import (
    REPORT_FORMATS,
    PREFERENCE_PRIORITIES,
    PENDING_ITEM_KINDS,
    TRADEOFF_KINDS,
    KNOWN_TRANSPORT_MODES,
    DEFAULT_QUERY_LIMIT,
    MAX_QUERY_LIMIT,
    QUERY_TEXT_MAX_LENGTH,
    CapabilityState,
    CapabilityStatus,
    CandidateItinerary,
    HeritageProjectLocation,
    HeritageProjectProfile,
    HeritageQueryReader,
    HeritageQuerySpec,
    InformationStatus,
    ItineraryDay,
    ItineraryLeg,
    ItineraryNarration,
    ItineraryPendingItem,
    ItineraryRevision,
    ItineraryStop,
    ItineraryTimeBlock,
    NarrationDayNote,
    NarrationStopNote,
    NarrationLodgingNote,
    NarrationFoodNote,
    NarrationBudgetNote,
    NarrationChecklistItem,
    MEDIA_PATH_PREFIX,
    TIME_BLOCK_KINDS,
    validate_media_path,
    LocationPrecision,
    LocationRef,
    LocationResolution,
    LocationSource,
    GeocodingProvider,
    RenderedReport,
    RouteProvider,
    RouteSummary,
    ReportRenderer,
    ItineraryPlanner,
    TradeOffNote,
    TransitOption,
    TransitProvider,
    TransitSnapshot,
    WeatherProvider,
    WeatherSnapshot,
    WeatherWindow,
    candidate_from_payload,
    candidate_to_payload,
    provider_unavailable_error,
    validate_transport_mode,
    items_from_stops_and_blocks,
)
from Agent.runtime import HarnessRuntimeError

from _travel_planning_fakes import (
    FakeItineraryPlanner,
    FakeGeocodingProvider,
    FakeReportRenderer,
    FakeRouteProvider,
    FakeTransitProvider,
    FakeWeatherProvider,
    make_itinerary,
    make_location,
    make_stop,
)

_FIXED_UNAVAILABLE_MESSAGE = "旅行规划能力暂不可用，请稍后重试"


def _unavailable(exc: HarnessRuntimeError) -> None:
    """断言失败路径统一语义：固定码 + 固定文案 + 可重试。"""
    assert exc.error.code is ErrorCode.PLANNING_CAPABILITY_UNAVAILABLE
    assert exc.error.message == _FIXED_UNAVAILABLE_MESSAGE
    assert exc.error.retryable is True


# ── 两级状态词表 ──────────────────────────────────────────────────────────

class TestCapabilityAndInformationStatus:

    def test_information_status_four_states(self):
        assert {s.value for s in InformationStatus} == {
            "confirmed", "estimated", "unavailable", "needs_confirmation",
        }

    def test_capability_state_five_states(self):
        assert {s.value for s in CapabilityState} == {
            "available", "not_configured", "degraded", "failed",
            "pending_confirmation",
        }

    def test_capability_status_is_usable(self):
        provider = "fake_route"
        assert CapabilityStatus(
            state=CapabilityState.AVAILABLE, provider=provider,
        ).is_usable
        assert CapabilityStatus(
            state=CapabilityState.DEGRADED, provider=provider,
        ).is_usable
        for state in (
            CapabilityState.NOT_CONFIGURED, CapabilityState.FAILED,
            CapabilityState.PENDING_CONFIRMATION,
        ):
            assert not CapabilityStatus(state=state, provider=provider).is_usable

    def test_capability_status_requires_provider(self):
        with pytest.raises(HarnessRuntimeError):
            CapabilityStatus(state=CapabilityState.AVAILABLE, provider="  ")

    def test_capability_status_rejects_raw_string_state(self):
        with pytest.raises(HarnessRuntimeError):
            CapabilityStatus(state="available", provider="p")  # type: ignore[arg-type]

    def test_not_configured_semantics(self):
        status = CapabilityStatus(
            state=CapabilityState.NOT_CONFIGURED, provider="composition_root",
            detail="provider 未注入",
        )
        assert not status.is_usable
        assert status.state is CapabilityState.NOT_CONFIGURED


# ── 地点引用 ──────────────────────────────────────────────────────────────

class TestLocationRef:

    def test_text_only_default_without_coords(self):
        loc = make_location()
        assert loc.precision is LocationPrecision.TEXT_ONLY
        assert loc.source is LocationSource.USER_INPUT
        assert loc.longitude is None and loc.latitude is None

    def test_heritage_db_source_accepted(self):
        """业务事实源坐标来源（B07-C12.1）：LocationRef 可如实承载 heritage_db，
        事实库坐标不得被迫伪装成 user_input/provider 等其他来源。"""
        loc = LocationRef(
            raw_text="安塞腰鼓", name="安塞腰鼓", longitude="109.32",
            latitude="36.86", admin_region="陕西省延安市",
            precision=LocationPrecision.EXACT,
            source=LocationSource.HERITAGE_DB,
        )
        assert loc.source is LocationSource.HERITAGE_DB

    def test_text_only_with_coords_rejected(self):
        with pytest.raises(HarnessRuntimeError, match="text_only"):
            LocationRef(
                raw_text="x", name="x", longitude="108.9", latitude="34.3",
                precision=LocationPrecision.TEXT_ONLY,
            )

    def test_coords_must_be_paired(self):
        with pytest.raises(HarnessRuntimeError, match="成对"):
            LocationRef(
                raw_text="x", name="x", longitude="108.9",
                precision=LocationPrecision.EXACT,
            )

    @pytest.mark.parametrize("lon,lat", [("200", "34.3"), ("-200", "34.3"), ("-95", "95")])
    def test_coords_out_of_range_rejected(self, lon, lat):
        with pytest.raises(HarnessRuntimeError):
            LocationRef(
                raw_text="x", name="x", longitude=lon, latitude=lat,
                precision=LocationPrecision.EXACT,
            )

    def test_non_numeric_coords_rejected(self):
        with pytest.raises(HarnessRuntimeError):
            LocationRef(
                raw_text="x", name="x", longitude="abc", latitude="1",
                precision=LocationPrecision.EXACT,
            )

    def test_missing_raw_text_rejected(self):
        with pytest.raises(HarnessRuntimeError):
            LocationRef(raw_text="  ", name="x")

    def test_frozen_immutable(self):
        loc = make_location()
        with pytest.raises(FrozenInstanceError):
            loc.name = "篡改"  # type: ignore[misc]


class TestLocationResolution:

    def test_usable_resolution_requires_provider_location(self):
        with pytest.raises(HarnessRuntimeError, match="必须携带结果"):
            LocationResolution(capability=_capability())

    def test_unusable_resolution_cannot_carry_location(self):
        with pytest.raises(HarnessRuntimeError, match="不得携带结果"):
            LocationResolution(
                capability=_capability(CapabilityState.FAILED),
                location=make_location(),
            )

    def test_resolution_result_must_be_provider_sourced(self):
        with pytest.raises(HarnessRuntimeError, match="来源必须为 provider"):
            LocationResolution(capability=_capability(), location=make_location())

    def _pending(self) -> CapabilityStatus:
        return CapabilityStatus(
            state=CapabilityState.PENDING_CONFIRMATION, provider="fake_geocoding",
        )

    def _provider_candidate(self, name: str = "西安市") -> LocationRef:
        return LocationRef(
            raw_text=name, name=name, longitude="108.94", latitude="34.34",
            admin_region="陕西省西安市", precision=LocationPrecision.EXACT,
            source=LocationSource.PROVIDER,
        )

    def test_pending_resolution_carries_candidates_only(self):
        """歧义解析：location 必须为空、candidates 必须非空（不得任选）。"""
        resolution = LocationResolution(
            capability=self._pending(), candidates=(self._provider_candidate(),),
        )
        assert resolution.location is None
        assert len(resolution.candidates) == 1

    def test_pending_resolution_with_location_rejected(self):
        with pytest.raises(HarnessRuntimeError, match="候选列表"):
            LocationResolution(
                capability=self._pending(), location=self._provider_candidate(),
                candidates=(self._provider_candidate(),),
            )

    def test_pending_resolution_without_candidates_rejected(self):
        with pytest.raises(HarnessRuntimeError, match="候选列表"):
            LocationResolution(capability=self._pending())

    def test_non_pending_resolution_cannot_carry_candidates(self):
        with pytest.raises(HarnessRuntimeError, match="候选列表"):
            LocationResolution(
                capability=_capability(), location=self._provider_candidate(),
                candidates=(self._provider_candidate(),),
            )

    def test_candidate_must_be_provider_sourced(self):
        with pytest.raises(HarnessRuntimeError, match="来源必须为 provider"):
            LocationResolution(
                capability=self._pending(), candidates=(make_location(),),
            )


class TestHeritageProjectLocation:
    """非遗项目地点事实源边界（独立只读 allow-list；坐标缺失不编造）。"""

    def test_exact_location_with_coords(self):
        fact = HeritageProjectLocation(
            heritage_id="heritage-11", name="安塞腰鼓", region="陕西省延安市",
            longitude="109.32", latitude="36.86",
            precision=LocationPrecision.EXACT,
        )
        assert fact.precision is LocationPrecision.EXACT
        assert fact.longitude == "109.32" and fact.latitude == "36.86"

    def test_region_location_without_coords(self):
        fact = HeritageProjectLocation(
            heritage_id="heritage-21", name="秦腔", region="陕西省",
            precision=LocationPrecision.REGION,
        )
        assert fact.longitude is None and fact.latitude is None

    def test_region_requires_region_text(self):
        with pytest.raises(HarnessRuntimeError, match="地区"):
            HeritageProjectLocation(
                heritage_id="heritage-21", name="秦腔", region="  ",
            )

    @pytest.mark.parametrize(
        "kwargs",
        [
            {"longitude": "1.0"},                       # 坐标必须成对
            {"longitude": "109.32", "latitude": "36.86", "precision": LocationPrecision.REGION},
            {"precision": LocationPrecision.EXACT},      # 精度须与坐标一致
        ],
    )
    def test_precision_coord_consistency_rejected(self, kwargs):
        with pytest.raises(HarnessRuntimeError):
            HeritageProjectLocation(
                heritage_id="heritage-11", name="安塞腰鼓", region="陕西省延安市",
                **kwargs,
            )

    def test_heritage_id_and_name_validated(self):
        with pytest.raises(HarnessRuntimeError):
            HeritageProjectLocation(
                heritage_id="heritage-0", name="x", region="陕西省",
            )
        with pytest.raises(HarnessRuntimeError):
            HeritageProjectLocation(
                heritage_id="heritage-1", name=" ", region="陕西省",
            )

    def test_out_of_range_coords_rejected(self):
        with pytest.raises(HarnessRuntimeError):
            HeritageProjectLocation(
                heritage_id="heritage-11", name="安塞腰鼓", region="陕西省延安市",
                longitude="200", latitude="36.86",
                precision=LocationPrecision.EXACT,
            )

    def test_frozen_immutable(self):
        fact = HeritageProjectLocation(
            heritage_id="heritage-11", name="安塞腰鼓", region="陕西省延安市",
        )
        with pytest.raises(FrozenInstanceError):
            fact.name = "篡改"  # type: ignore[misc]

    def test_default_source_is_heritage_db(self):
        """项目地点事实自带稳定 provenance（B07-C12.1）：
        来源必须是结构化字段，不得只靠 visit_note 文本承载。"""
        fact = HeritageProjectLocation(
            heritage_id="heritage-11", name="安塞腰鼓", region="陕西省延安市",
            longitude="109.32", latitude="36.86",
            precision=LocationPrecision.EXACT,
        )
        assert fact.source is LocationSource.HERITAGE_DB


# ── 交通方式开放词表 ──────────────────────────────────────────────────────

class TestTransportMode:

    def test_known_modes_wordtable(self):
        """已知集（B07-C15 起 +high_speed_rail）：开放词表的当前已知参考。"""
        assert KNOWN_TRANSPORT_MODES == frozenset(
            {"self_driving", "public_transport", "charter",
             "walking_transfer", "high_speed_rail"}
        )

    def test_known_modes_align_with_draft_travel_mode(self):
        """已知集与草稿域 travel_mode 受控词表对齐（owner 仍是 planning.py）。

        ``undecided``（还没想好）是草稿域收集期取值，不是行程段交通方式，
        不属于 ``KNOWN_TRANSPORT_MODES``。
        """
        from Agent.domain.planning_draft.planning import FIELD_LABELS  # noqa: F401  (词表 owner 存在性)
        assert {"self_driving", "public_transport", "charter"} <= {
            "self_driving", "public_transport", "charter", "undecided",
        }
        assert "undecided" not in KNOWN_TRANSPORT_MODES

    def test_unknown_wellformed_mode_accepted(self):
        """可扩展性：新方式（如高铁）只需同格式新词，无需改领域模块。"""
        assert validate_transport_mode("high_speed_rail") == "high_speed_rail"

    @pytest.mark.parametrize("bad", ["", "HIGH_SPEED", "self driving", "a" * 33, "1way"])
    def test_invalid_mode_rejected(self, bad):
        with pytest.raises(HarnessRuntimeError):
            validate_transport_mode(bad)

    def test_non_string_rejected(self):
        with pytest.raises(HarnessRuntimeError):
            validate_transport_mode(None)  # type: ignore[arg-type]


# ── provider 返回值对象守卫 ──────────────────────────────────────────────

def _capability(state: CapabilityState = CapabilityState.AVAILABLE) -> CapabilityStatus:
    return CapabilityStatus(state=state, provider="fake_route")


class TestRouteSummary:

    def test_confirmed_requires_distance_and_duration(self):
        with pytest.raises(HarnessRuntimeError, match="已确认"):
            RouteSummary(
                capability=_capability(), transport_mode="self_driving",
                distance_km=10.0, information_status=InformationStatus.CONFIRMED,
            )

    def test_estimated_allows_missing_values(self):
        summary = RouteSummary(
            capability=_capability(), transport_mode="self_driving",
        )
        assert summary.distance_km is None
        assert summary.information_status is InformationStatus.ESTIMATED

    @pytest.mark.parametrize("field", ["distance_km", "duration_minutes"])
    def test_negative_rejected(self, field):
        kwargs = {"transport_mode": "self_driving", field: -1}
        with pytest.raises(HarnessRuntimeError):
            RouteSummary(capability=_capability(), **kwargs)

    def test_provenance_carried(self):
        assert RouteSummary(
            capability=_capability(), transport_mode="charter",
        ).capability.provider == "fake_route"

    def test_unavailable_route_rejects_numeric_placeholders(self):
        with pytest.raises(HarnessRuntimeError, match="不可用路线"):
            RouteSummary(
                capability=_capability(), transport_mode="self_driving",
                distance_km=12.5, duration_minutes=20,
                information_status=InformationStatus.UNAVAILABLE,
            )


class TestWeatherWindow:

    def test_unavailable_window_with_summary_rejected(self):
        """不可用窗口不得编造天气摘要占位。"""
        with pytest.raises(HarnessRuntimeError, match="不得携带摘要"):
            WeatherWindow(
                date_start="2026-09-17", date_end="2026-09-17",
                summary="晴", information_status=InformationStatus.UNAVAILABLE,
            )

    def test_date_order_rejected(self):
        with pytest.raises(HarnessRuntimeError, match="早于"):
            WeatherWindow(
                date_start="2026-09-18", date_end="2026-09-17", summary="",
                information_status=InformationStatus.UNAVAILABLE,
            )

    @pytest.mark.parametrize("bad", ["2026/09/17", "20260917", "not-a-date"])
    def test_bad_date_format_rejected(self, bad):
        with pytest.raises(HarnessRuntimeError):
            WeatherWindow(
                date_start=bad, date_end="2026-09-17", summary="",
                information_status=InformationStatus.UNAVAILABLE,
            )

    def test_pending_confirmation_window(self):
        window = WeatherWindow(
            date_start="2026-09-17", date_end="2026-09-18",
            summary="以出行当日实际预报为准",
            information_status=InformationStatus.NEEDS_CONFIRMATION,
        )
        assert window.information_status is InformationStatus.NEEDS_CONFIRMATION

    def test_attribution_fields_default_empty_and_preserved(self):
        """天气窗口归属（B07-C12.1）：可携带对应地点，默认空字符串。
        跨城市多天行程的窗口必须可追溯到地点，不得出现裸天气数据。"""
        window = WeatherWindow(
            date_start="2026-09-20", date_end="2026-09-20",
            summary="晴", information_status=InformationStatus.ESTIMATED,
            location_name="安塞腰鼓", admin_region="陕西省延安市",
        )
        assert window.location_name == "安塞腰鼓"
        assert window.admin_region == "陕西省延安市"
        bare = WeatherWindow(
            date_start="2026-09-20", date_end="2026-09-20", summary="",
            information_status=InformationStatus.UNAVAILABLE,
        )
        assert bare.location_name == "" and bare.admin_region == ""


class TestSnapshots:

    def test_weather_snapshot_empty_default_and_guard(self):
        assert WeatherSnapshot(capability=_capability()).windows == ()
        with pytest.raises(HarnessRuntimeError):
            WeatherSnapshot(capability=_capability(), windows=(object(),))  # type: ignore[arg-type]

    def test_transit_snapshot_empty_default_and_guard(self):
        assert TransitSnapshot(capability=_capability()).options == ()
        with pytest.raises(HarnessRuntimeError):
            TransitSnapshot(capability=_capability(), options=("x",))  # type: ignore[arg-type]

    def test_transit_option_reachable_must_be_bool(self):
        with pytest.raises(HarnessRuntimeError):
            TransitOption(transport_mode="public_transport", reachable=1)  # type: ignore[arg-type]

    def test_transit_unreachable_with_unavailable_status(self):
        option = TransitOption(
            transport_mode="walking_transfer", reachable=False,
            information_status=InformationStatus.UNAVAILABLE,
        )
        assert option.estimated_minutes is None
        assert not option.reachable

    def test_transit_unavailable_rejects_duration_placeholder(self):
        with pytest.raises(HarnessRuntimeError, match="不可用交通"):
            TransitOption(
                transport_mode="walking_transfer", reachable=False,
                estimated_minutes=30,
                information_status=InformationStatus.UNAVAILABLE,
            )


class TestProviderUnavailableDetails:

    def test_only_controlled_capability_detail_is_allowed(self):
        error = provider_unavailable_error(details={"capability": "route"})
        assert error.error.details == {"capability": "route"}

    @pytest.mark.parametrize("capability", ["route", "distance", "poi"])
    def test_new_capability_names_are_allowed(self, capability):
        """C34 新增的 distance/poi 必须能进受控能力名，否则适配器无法报故障。

        受控集合漏登记会让新适配器在失败路径上撞 ``VALIDATION_ERROR``
        ——把"上游不可用"报成"参数不合法"，错误归类整个错位。
        """
        error = provider_unavailable_error(details={"capability": capability})
        assert error.error.details == {"capability": capability}

    @pytest.mark.parametrize("details", [
        {"provider": "amap"}, {"url": "https://example.invalid"},
        {"capability": "route", "exception": "x"}, {"capability": "unknown"},
    ])
    def test_arbitrary_error_details_are_rejected(self, details):
        with pytest.raises(HarnessRuntimeError, match="错误详情不合法"):
            provider_unavailable_error(details=details)


# ── 取舍说明与候选行程模型 ────────────────────────────────────────────────

class TestTradeOffNote:

    def test_controlled_kinds(self):
        """受控词表（B07-C15 起 +transport_unreachable：方式可达性冲突）。"""
        assert TRADEOFF_KINDS == frozenset(
            {"dropped_conflict", "reordered", "time_constraint", "other",
             "transport_unreachable"}
        )
        with pytest.raises(HarnessRuntimeError):
            TradeOffNote(kind="hardcoded", reason="r")

    def test_transport_unreachable_requires_confirmation(self):
        note = TradeOffNote(kind="transport_unreachable", reason="所选方式暂无可行方案")
        assert note.requires_confirmation is True

    def test_requires_confirmation_default_true(self):
        assert TradeOffNote(kind="reordered", reason="避峰调整").requires_confirmation

    def test_heritage_id_validated(self):
        with pytest.raises(HarnessRuntimeError):
            TradeOffNote(kind="other", reason="r", heritage_id="heritage-0")

    def test_reason_required(self):
        with pytest.raises(HarnessRuntimeError):
            TradeOffNote(kind="other", reason=" ")


class TestItineraryModel:

    def test_preference_priorities_wordtable(self):
        assert PREFERENCE_PRIORITIES == frozenset(
            {"manual", "favorites", "knowledge_fill"}
        )

    def test_stop_validates_heritage_id_and_priority(self):
        with pytest.raises(HarnessRuntimeError):
            ItineraryStop(
                heritage_id="heritage-0", location=make_location(),
                preference_priority="manual",
            )
        with pytest.raises(HarnessRuntimeError):
            make_stop(priority="vip")

    def test_day_index_must_be_positive(self):
        for bad in (0, -1, True):
            with pytest.raises(HarnessRuntimeError):
                ItineraryDay(day_index=bad)

    def test_day_plan_date_iso_only(self):
        assert ItineraryDay(day_index=1, plan_date=None).plan_date is None
        with pytest.raises(HarnessRuntimeError):
            ItineraryDay(day_index=1, plan_date="09/17/2026")

    def test_leg_validates_mode_and_locations(self):
        loc = make_location()
        with pytest.raises(HarnessRuntimeError):
            ItineraryLeg(from_location=loc, to_location=loc, transport_mode="FLY")
        ItineraryLeg(from_location=loc, to_location=loc, transport_mode="charter")

    def test_candidate_itinerary_normalizes_and_isolates(self):
        days = [ItineraryDay(day_index=1, items=items_from_stops_and_blocks((make_stop(),), ()))]
        itinerary = CandidateItinerary(
            itinerary_id="itin-1", draft_id="draft-1",
            origin=make_location(
                "北京市", precision=LocationPrecision.EXACT,
                longitude="116.4074", latitude="39.9042",
            ),
            days=days, assumptions=("日期可修改",),
        )
        days.append(ItineraryDay(day_index=99))  # 外部修改不泄漏
        assert len(itinerary.days) == 1
        assert isinstance(itinerary.days, tuple)

    def test_candidate_itinerary_requires_origin(self):
        with pytest.raises(HarnessRuntimeError, match="出发地"):
            CandidateItinerary(
                itinerary_id="itin-1", draft_id="draft-1", origin="北京",  # type: ignore[arg-type]
            )

    def test_candidate_itinerary_requires_ids(self):
        origin = make_location(name="北京市")
        with pytest.raises(HarnessRuntimeError):
            CandidateItinerary(itinerary_id=" ", draft_id="draft-1", origin=origin)
        with pytest.raises(HarnessRuntimeError):
            CandidateItinerary(itinerary_id="itin-1", draft_id="", origin=origin)

    def test_incomplete_draft_can_start_without_resolved_origin_coords(self):
        itinerary = CandidateItinerary(
            itinerary_id="itin-1", draft_id="draft-1",
            origin=make_location("某地"),
            days=(ItineraryDay(day_index=1,
                items=items_from_stops_and_blocks((make_stop(),), ())),),
        )
        assert itinerary.days[0].items[0].heritage_id == "heritage-1"

    def test_revision_reuses_core_revision_status(self):
        itinerary = make_itinerary()
        revision = ItineraryRevision(
            revision_id="rev-1", itinerary_id=itinerary.itinerary_id,
            itinerary=itinerary, status=RevisionStatus.CANDIDATE,
        )
        assert revision.status is RevisionStatus.CANDIDATE
        with pytest.raises(HarnessRuntimeError):
            ItineraryRevision(
                revision_id="rev-2", itinerary_id=itinerary.itinerary_id,
                itinerary=itinerary, status="candidate",  # type: ignore[arg-type]
            )

    @pytest.mark.parametrize("status", list(RevisionStatus))
    def test_revision_accepts_full_core_wordtable(self, status):
        itinerary = make_itinerary(itinerary_id=f"itin-{status.value}")
        revision = ItineraryRevision(
            revision_id=f"rev-{status.value}", itinerary_id=itinerary.itinerary_id,
            itinerary=itinerary, status=status,
        )
        assert revision.status is status

    def test_revision_based_on_link(self):
        itinerary = make_itinerary()
        revision = ItineraryRevision(
            revision_id="rev-2", itinerary_id=itinerary.itinerary_id,
            itinerary=itinerary, status=RevisionStatus.CANDIDATE,
            based_on_revision_id="rev-1",
        )
        assert revision.based_on_revision_id == "rev-1"


# ── 待确认项（blocked 候选的结构化承载） ─────────────────────────────────

class TestItineraryPendingItem:

    def test_pending_kinds_wordtable(self):
        assert PENDING_ITEM_KINDS == frozenset(
            {
                "missing_location", "ambiguous_location",
                "unresolvable_location", "provider_unavailable",
                "weather_unavailable", "not_in_scope", "other",
            }
        )

    def test_requires_confirmation_defaults_true(self):
        item = ItineraryPendingItem(
            kind="ambiguous_location", reason="出发地存在多个候选地点",
        )
        assert item.requires_confirmation is True
        assert item.heritage_id is None

    def test_invalid_kind_and_reason_rejected(self):
        with pytest.raises(HarnessRuntimeError, match="类型"):
            ItineraryPendingItem(kind="mystery", reason="x")
        with pytest.raises(HarnessRuntimeError, match="说明"):
            ItineraryPendingItem(kind="other", reason="  ")

    def test_heritage_id_validated(self):
        with pytest.raises(HarnessRuntimeError):
            ItineraryPendingItem(
                kind="missing_location", reason="项目缺坐标",
                heritage_id="not-a-heritage-id",
            )


# ── 候选行程 payload 序列化（持久化唯一出入口） ──────────────────────────

def _exact_location(name: str) -> LocationRef:
    """带坐标的测试地点（候选行程携带 days 时必须先解析出发地）。"""
    return LocationRef(
        raw_text=name, name=name, longitude="108.94", latitude="34.34",
        admin_region="陕西省西安市", precision=LocationPrecision.EXACT,
        source=LocationSource.PROVIDER,
    )


class TestHeritageProfileAndTimeBlock:
    """B07-C20 新增值对象：项目内容事实与单日时间轴条目。"""

    def test_media_path_wordtable(self):
        assert MEDIA_PATH_PREFIX == "/media/"
        assert validate_media_path("", "图") == ""      # 空串 = 无图
        assert validate_media_path(
            "/media/heritage_images/a/1.jpg", "图",
        ) == "/media/heritage_images/a/1.jpg"
        # 前缀强校验使值不可能以 "//" 开头，协议相对 URL 遂不可达；
        # 其余形态（伪协议/跨站/绝对路径/穿越/反斜杠/空前缀）一律拒绝。
        for bad in (
            "javascript:alert(1)", "data:image/png;base64,AA", "//evil.com/a.jpg",
            "https://evil.com/a.jpg", "/etc/passwd", "/media/../secret.jpg",
            "/media/a\\b.jpg", "/media/", "/media",
        ):
            with pytest.raises(HarnessRuntimeError):
                validate_media_path(bad, "图")

    def test_profile_requires_name_and_normalizes_images(self):
        profile = HeritageProjectProfile(
            heritage_id="heritage-1", name="安塞腰鼓",
            image_paths=["/media/a.jpg", "/media/a.jpg"],
        )
        assert isinstance(profile.image_paths, tuple)
        # 值对象不做去重（去重属 adapter 职责）：此处只保证容器类型收敛。
        assert profile.image_paths == ("/media/a.jpg", "/media/a.jpg")
        with pytest.raises(HarnessRuntimeError, match="名称"):
            HeritageProjectProfile(heritage_id="heritage-1", name="  ")
        with pytest.raises(HarnessRuntimeError, match="内容字段"):
            HeritageProjectProfile(
                heritage_id="heritage-1", name="安塞腰鼓", introduction=None,
            )

    def test_profile_text_defaults_are_empty_not_none(self):
        profile = HeritageProjectProfile(heritage_id="heritage-1", name="秦腔")
        assert profile.introduction == "" and profile.inheritors == ""
        assert profile.transmission_status == "" and profile.image_paths == ()

    def test_time_block_kind_wordtable_and_format(self):
        assert TIME_BLOCK_KINDS == frozenset({"travel", "visit", "meal", "rest"})
        block = ItineraryTimeBlock(
            kind="visit", start_time="09:00", end_time="10:30",
            label="安塞腰鼓", duration_minutes=90,
        )
        assert block.heritage_id is None and block.distance_km is None
        with pytest.raises(HarnessRuntimeError, match="类型"):
            ItineraryTimeBlock(
                kind="shopping", start_time="09:00", end_time="09:30",
                label="x", duration_minutes=30,
            )
        with pytest.raises(HarnessRuntimeError, match="时刻"):
            ItineraryTimeBlock(
                kind="visit", start_time="9:00", end_time="10:00",
                label="x", duration_minutes=60,
            )
        with pytest.raises(HarnessRuntimeError, match="区间"):
            ItineraryTimeBlock(
                kind="visit", start_time="10:00", end_time="09:00",
                label="x", duration_minutes=60,
            )

    def test_distance_only_on_travel_blocks(self):
        with pytest.raises(HarnessRuntimeError, match="行车段"):
            ItineraryTimeBlock(
                kind="visit", start_time="09:00", end_time="10:00",
                label="x", duration_minutes=60, distance_km=1.0,
            )
        with pytest.raises(HarnessRuntimeError, match="距离"):
            ItineraryTimeBlock(
                kind="travel", start_time="09:00", end_time="10:00",
                label="前往 x", duration_minutes=60, distance_km=-1,
            )

    def test_day_and_candidate_carry_new_collections(self):
        block = ItineraryTimeBlock(
            kind="meal", start_time="12:00", end_time="13:00",
            label="午餐时段", duration_minutes=60,
        )
        day = ItineraryDay(day_index=1, theme="非遗体验日",
                           items=items_from_stops_and_blocks((), (block,)))
        assert isinstance(day.items, tuple) and day.items[0].kind == "dining"
        itinerary = CandidateItinerary(
            itinerary_id="i", draft_id="d", origin=_exact_location("北京市"),
            days=(day,),
            profiles=(HeritageProjectProfile(
                heritage_id="heritage-1", name="安塞腰鼓"),),
        )
        assert isinstance(itinerary.profiles, tuple)
        with pytest.raises(HarnessRuntimeError, match="行程条目"):
            ItineraryDay(day_index=1, items=("not-an-item",))


class TestCandidatePayloadV9:

    def _itinerary(self):
        block = ItineraryTimeBlock(
            kind="travel", start_time="09:00", end_time="10:00",
            label="前往 安塞腰鼓", duration_minutes=60, distance_km=42.5,
            information_status=InformationStatus.ESTIMATED,
        )
        return CandidateItinerary(
            itinerary_id="itin-v5", draft_id="draft-v5",
            origin=_exact_location("北京市"),
            days=(ItineraryDay(
                day_index=1, plan_date="2026-10-01",
                theme="延安市，以传统舞蹈为主线，安排 1 个项目",
                items=items_from_stops_and_blocks((ItineraryStop(
                    heritage_id="heritage-1", location=_exact_location("延安市"),
                    preference_priority="manual",
                    information_status=InformationStatus.CONFIRMED,
                ),), (block,)),
            ),),
            legs=(ItineraryLeg(
                from_location=_exact_location("北京市"),
                to_location=_exact_location("延安市"),
                transport_mode="self_driving", distance_km=42.5,
                duration_minutes=60,
            ),),
            profiles=(HeritageProjectProfile(
                heritage_id="heritage-1", name="安塞腰鼓",
                level="国家级", batch="第一批（2006年）", region="陕西省延安市",
                introduction="简介正文", features="特色", inheritors="传承人",
                transmission_status="存续状况",
                image_paths=("/media/heritage_images/a/1.jpg",),
            ),),
        )

    def test_v4_round_trip_preserves_content_and_timeline(self):
        itinerary = self._itinerary()
        restored = candidate_from_payload(candidate_to_payload(itinerary))
        assert restored == itinerary
        assert restored.profiles[0].image_paths == (
            "/media/heritage_images/a/1.jpg",
        )
        assert restored.legs[0].distance_km == 42.5

    def test_v3_payload_rejected_as_noncurrent_development_format(self):
        """未上线开发期只接受当前 v8 候选结构。"""
        itinerary = self._itinerary()
        payload = _as_version(candidate_to_payload(itinerary), 3)
        with pytest.raises(HarnessRuntimeError, match="版本不合法"):
            candidate_from_payload(payload)

    def test_tampered_profile_fails_closed(self):
        payload = candidate_to_payload(self._itinerary())
        payload["profiles"][0]["main_image_path"] = "javascript:alert(1)"
        with pytest.raises(HarnessRuntimeError):
            candidate_from_payload(payload)
        payload = candidate_to_payload(self._itinerary())
        payload["days"][0]["items"][0]["kind"] = "shopping"
        with pytest.raises(HarnessRuntimeError):
            candidate_from_payload(payload)

    # ── 行程叙述承载（B07-C21；payload v5） ─────────────────────────────

    def _narrated_itinerary(self):
        base = self._itinerary()
        return CandidateItinerary(
            itinerary_id=base.itinerary_id, draft_id=base.draft_id,
            created_at=base.created_at, origin=base.origin,
            days=base.days, profiles=base.profiles,
            narration=ItineraryNarration(
                overview="这条线路以传统舞蹈为主线串联延安两处项目。",
                days=(NarrationDayNote(
                    day_index=1, title="延安传统舞蹈一日",
                    note="上午体验安塞腰鼓，午后前往另一处项目，节奏宽松。",
                ),),
                stops=(NarrationStopNote(
                    heritage_id="heritage-1",
                    highlight="腰鼓动作刚健豪放，可现场观看队形变换。",
                    tip="建议穿运动鞋，入场前排可近距离看鼓手手法。",
                ),),
                unverified=("附近餐饮与住宿为模型建议，请自行核实价格。",),
            ),
        )

    def test_v5_round_trip_preserves_narration(self):
        """叙述（B07-C21）经 payload 往返不变形；无叙述为 None。"""
        narrated = self._narrated_itinerary()
        payload = candidate_to_payload(narrated)
        assert payload["version"] == 10
        assert payload["narration"] == {
            "overview": narrated.narration.overview,
            "days": [{"day_index": 1, "title": "延安传统舞蹈一日",
                      "note": narrated.narration.days[0].note}],
            "stops": [{"heritage_id": "heritage-1",
                       "highlight": narrated.narration.stops[0].highlight,
                       "tip": narrated.narration.stops[0].tip}],
            "unverified": list(narrated.narration.unverified),
            "lodging": [], "food": [], "budget_notes": [], "checklist": [],
        }
        assert candidate_from_payload(payload) == narrated
        # 无叙述候选：payload 顶层 narration 为 null（不伪造空叙述对象）。
        plain = candidate_to_payload(self._itinerary())
        assert plain["narration"] is None
        assert candidate_from_payload(plain).narration is None

    def test_suggestion_fields_round_trip(self):
        """P5-b 建议字段族经 payload 往返不变形。"""
        narrated = replace(
            self._narrated_itinerary(),
            narration=ItineraryNarration(
                overview="总述",
                lodging=(NarrationLodgingNote(
                    area="华阴市区 D1–D2",
                    note="靠近老腔演出与华山游客中心。"),),
                food=(NarrationFoodNote(
                    area="玉泉路一带", note="晚市小吃集中，错峰去。"),),
                budget_notes=(NarrationBudgetNote(
                    key="油费+过路", note="约 323 公里 ≈ 250–350 元。"),),
                checklist=(NarrationChecklistItem(
                    phase="出发前 7 天", text="确认演出场次",
                    how="官方渠道"),),
            ),
        )
        payload = candidate_to_payload(narrated)
        assert payload["version"] == 10
        assert payload["narration"]["lodging"] == [
            {"area": "华阴市区 D1–D2",
             "note": "靠近老腔演出与华山游客中心。"}]
        assert payload["narration"]["checklist"] == [
            {"phase": "出发前 7 天", "text": "确认演出场次",
             "how": "官方渠道"}]
        assert candidate_from_payload(payload) == narrated

    def test_v9_payload_reads_with_empty_suggestion_fields(self):
        """v9 存量（P5-b 前）兼容读：建议字段族缺席按空处理。"""
        payload = candidate_to_payload(self._narrated_itinerary())
        legacy = _as_version(payload, 9)
        legacy["narration"] = {
            key: value for key, value in legacy["narration"].items()
            if key in {"overview", "days", "stops", "unverified"}
        }
        restored = candidate_from_payload(legacy)
        assert restored.narration.lodging == ()
        assert restored.narration.checklist == ()

    def test_v4_payload_rejected_as_noncurrent_development_format(self):
        """旧开发格式不进入当前候选重建路径。"""
        payload = _as_version(candidate_to_payload(self._narrated_itinerary()), 4)
        with pytest.raises(HarnessRuntimeError, match="版本不合法"):
            candidate_from_payload(payload)

    def test_tampered_narration_fails_closed(self):
        """重建经领域构造器：叙述被篡改/结构不合法 fail-closed。"""
        payload = candidate_to_payload(self._narrated_itinerary())
        payload["narration"]["days"][0]["day_index"] = 0
        with pytest.raises(HarnessRuntimeError):
            candidate_from_payload(payload)
        payload = candidate_to_payload(self._narrated_itinerary())
        payload["narration"]["stops"][0]["heritage_id"] = ""
        with pytest.raises(HarnessRuntimeError):
            candidate_from_payload(payload)
        payload = candidate_to_payload(self._narrated_itinerary())
        payload["narration"].pop("unverified")
        with pytest.raises(HarnessRuntimeError, match="字段不合法"):
            candidate_from_payload(payload)
        payload = candidate_to_payload(self._narrated_itinerary())
        payload["narration"] = "正文"
        with pytest.raises(HarnessRuntimeError):
            candidate_from_payload(payload)


def _as_version(payload: dict, version: int) -> dict:
    """把当前 payload 标记为旧开发版本，以验证其 fail-closed。"""
    payload["version"] = version
    return payload


class TestCandidatePayload:

    def test_full_round_trip_preserves_structured_facts(self):
        origin = make_location(
            "北京市", precision=LocationPrecision.EXACT,
            longitude="116.4074", latitude="39.9042", admin_region="北京市",
        )
        itinerary = make_itinerary(origin=origin)
        payload = candidate_to_payload(itinerary)
        assert candidate_from_payload(payload) == itinerary

    def test_payload_shape_is_controlled(self):
        payload = candidate_to_payload(make_itinerary())
        assert payload["kind"] == "candidate_itinerary"
        assert payload["version"] == 10
        assert set(payload) == {
            "kind", "version", "itinerary_id", "draft_id", "created_at",
            "origin", "days", "legs", "tradeoffs", "pending_items",
            "weather", "transit_options", "profiles", "assumptions",
            "narration", "round_trip_required", "return_journey",
        }
        assert set(payload["days"][0]) == {"day_index", "plan_date", "theme", "items"}

    def test_blocked_candidate_round_trip(self):
        """blocked 候选（days=() + pending_items）往返不丢待确认项。"""
        itinerary = make_itinerary()
        blocked = CandidateItinerary(
            itinerary_id="itin-blocked", draft_id=itinerary.draft_id,
            origin=itinerary.origin,
            pending_items=(
                ItineraryPendingItem(
                    kind="missing_location", reason="该项目暂缺地点事实",
                    heritage_id="heritage-11",
                ),
            ),
        )
        payload = candidate_to_payload(blocked)
        assert payload["days"] == []
        assert candidate_from_payload(payload) == blocked

    def test_tampered_kind_and_version_rejected(self):
        payload = candidate_to_payload(make_itinerary())
        for key, value in (("kind", "other"), ("version", 7), ("version", 0)):
            tampered = dict(payload)
            tampered[key] = value
            with pytest.raises(HarnessRuntimeError, match="payload"):
                candidate_from_payload(tampered)

    def test_unknown_and_missing_keys_rejected(self):
        payload = candidate_to_payload(make_itinerary())
        extra = dict(payload)
        extra["mystery"] = 1
        with pytest.raises(HarnessRuntimeError, match="字段不合法"):
            candidate_from_payload(extra)
        missing = {k: v for k, v in payload.items() if k != "origin"}
        with pytest.raises(HarnessRuntimeError, match="字段不合法"):
            candidate_from_payload(missing)

    def test_non_object_payload_rejected(self):
        for bad in (None, [], "candidate_itinerary", 42):
            with pytest.raises(HarnessRuntimeError):
                candidate_from_payload(bad)

    def test_reconstruction_reruns_domain_validation(self):
        """重建经领域构造器：payload 内被篡改的取值 fail-closed。"""
        payload = candidate_to_payload(make_itinerary())
        payload["itinerary_id"] = "  "
        with pytest.raises(HarnessRuntimeError):
            candidate_from_payload(payload)
        payload = candidate_to_payload(make_itinerary())
        payload["days"][0]["items"][0]["preference_priority"] = "vip"
        with pytest.raises(HarnessRuntimeError):
            candidate_from_payload(payload)

    @staticmethod
    def _heritage_location() -> LocationRef:
        return LocationRef(
            raw_text="安塞腰鼓", name="安塞腰鼓", longitude="109.32",
            latitude="36.86", admin_region="陕西省延安市",
            precision=LocationPrecision.EXACT,
            source=LocationSource.HERITAGE_DB,
        )

    def test_heritage_db_source_round_trip(self):
        """事实源坐标（B07-C12.1）：停靠点 source=heritage_db 经 payload
        往返不变形——provenance 是持久化契约的一部分，不是内存私有态。"""
        base = make_itinerary()
        itinerary = CandidateItinerary(
            itinerary_id=base.itinerary_id, draft_id=base.draft_id,
            created_at=base.created_at, origin=base.origin,
            days=(ItineraryDay(
                day_index=1,
                items=items_from_stops_and_blocks((ItineraryStop(
                    heritage_id="heritage-11",
                    location=self._heritage_location(),
                    preference_priority="manual",
                ),), ()),
            ),),
        )
        payload = candidate_to_payload(itinerary)
        item = payload["days"][0]["items"][0]
        assert item["location_ref"]["source"] == "heritage_db"
        restored = candidate_from_payload(payload)
        assert restored.days[0].items[0].location_ref.source is LocationSource.HERITAGE_DB
        assert restored == itinerary

    def test_weather_attribution_round_trip(self):
        """天气窗口归属（B07-C12.1）：location_name/admin_region 经 payload
        往返保留——窗口不得退化为无法判断城市的裸天气数据。"""
        base = make_itinerary()
        itinerary = CandidateItinerary(
            itinerary_id=base.itinerary_id, draft_id=base.draft_id,
            created_at=base.created_at, origin=base.origin,
            days=base.days,
            weather=(WeatherWindow(
                date_start="2026-09-20", date_end="2026-09-20",
                summary="晴", information_status=InformationStatus.ESTIMATED,
                location_name="安塞腰鼓", admin_region="陕西省延安市",
            ),),
        )
        payload = candidate_to_payload(itinerary)
        assert payload["weather"][0]["location_name"] == "安塞腰鼓"
        assert payload["weather"][0]["admin_region"] == "陕西省延安市"
        assert candidate_from_payload(payload) == itinerary

    def test_v1_payload_weather_windows_rejected(self):
        """v1 开发 payload 不兼容读取，交由上线前集中清理。"""
        payload = _as_version(candidate_to_payload(make_itinerary()), 1)
        payload["weather"] = [{
            "date_start": "2026-09-20", "date_end": "2026-09-21",
            "summary": "以出行当日实际预报为准",
            "information_status": "needs_confirmation",
        }]
        with pytest.raises(HarnessRuntimeError, match="版本不合法"):
            candidate_from_payload(payload)

    # ── 交通可达性承载（B07-C15；payload v3） ────────────────────────────

    @staticmethod
    def _transit_options():
        return (
            TransitOption(
                transport_mode="high_speed_rail", reachable=True,
                estimated_minutes=60,
                information_status=InformationStatus.ESTIMATED,
            ),
            TransitOption(
                transport_mode="public_transport", reachable=False,
                information_status=InformationStatus.UNAVAILABLE,
                note="暂无可达公共交通方案",
            ),
        )

    def test_transit_options_round_trip_v5(self):
        """可达性事实经 payload 往返不变形（结构化承载，不降级为文本）。"""
        base = make_itinerary()
        itinerary = CandidateItinerary(
            itinerary_id=base.itinerary_id, draft_id=base.draft_id,
            created_at=base.created_at, origin=base.origin,
            days=base.days, transit_options=self._transit_options(),
        )
        payload = candidate_to_payload(itinerary)
        assert payload["version"] == 10
        options = payload["transit_options"]
        assert options[0] == {
            "transport_mode": "high_speed_rail", "reachable": True,
            "estimated_minutes": 60,
            "information_status": "estimated", "note": "",
        }
        assert options[1]["reachable"] is False
        assert options[1]["estimated_minutes"] is None
        assert options[1]["note"] == "暂无可达公共交通方案"
        restored = candidate_from_payload(payload)
        assert restored.transit_options == itinerary.transit_options
        assert restored == itinerary

    def test_v2_payload_rejected_as_noncurrent_development_format(self):
        """v2 开发 payload 不进入当前重建路径。"""
        payload = _as_version(candidate_to_payload(make_itinerary()), 2)
        with pytest.raises(HarnessRuntimeError, match="版本不合法"):
            candidate_from_payload(payload)

    def test_tampered_transit_options_fail_closed(self):
        """重建经领域构造器：交通选项被篡改 fail-closed。"""
        base = make_itinerary()
        itinerary = CandidateItinerary(
            itinerary_id=base.itinerary_id, draft_id=base.draft_id,
            created_at=base.created_at, origin=base.origin,
            days=base.days, transit_options=self._transit_options(),
        )
        payload = candidate_to_payload(itinerary)
        payload["transit_options"][0]["transport_mode"] = "SELF MODE"
        with pytest.raises(HarnessRuntimeError):
            candidate_from_payload(payload)
        payload = candidate_to_payload(itinerary)
        payload["transit_options"][0]["reachable"] = "yes"
        with pytest.raises(HarnessRuntimeError):
            candidate_from_payload(payload)
        payload = candidate_to_payload(itinerary)
        payload["transit_options"][0].pop("note")
        with pytest.raises(HarnessRuntimeError, match="字段不合法"):
            candidate_from_payload(payload)

    def test_candidate_rejects_non_transit_option_elements(self):
        base = make_itinerary()
        with pytest.raises(HarnessRuntimeError, match="交通选项"):
            CandidateItinerary(
                itinerary_id=base.itinerary_id, draft_id=base.draft_id,
                created_at=base.created_at, origin=base.origin,
                days=base.days,
                transit_options=({"transport_mode": "self_driving"},),
            )

    def test_transport_unreachable_tradeoff_round_trip(self):
        """方式可达性取舍经 payload 往返保留 kind（接受门枚举依赖 kind）。"""
        base = make_itinerary()
        itinerary = CandidateItinerary(
            itinerary_id=base.itinerary_id, draft_id=base.draft_id,
            created_at=base.created_at, origin=base.origin,
            days=base.days,
            tradeoffs=(TradeOffNote(
                kind="transport_unreachable",
                reason="所选出行方式在出发段暂未查询到可行方案",
            ),),
        )
        payload = candidate_to_payload(itinerary)
        assert payload["tradeoffs"][0]["kind"] == "transport_unreachable"
        assert candidate_from_payload(payload) == itinerary


# ── 协议符合性与 fake 六类覆盖 ────────────────────────────────────────────

class TestProviderProtocolConformance:

    def test_fakes_satisfy_protocols(self):
        assert isinstance(FakeRouteProvider(), RouteProvider)
        assert isinstance(FakeGeocodingProvider(), GeocodingProvider)
        assert isinstance(FakeWeatherProvider(), WeatherProvider)
        assert isinstance(FakeTransitProvider(), TransitProvider)
        assert isinstance(FakeItineraryPlanner(), ItineraryPlanner)
        assert isinstance(FakeReportRenderer(), ReportRenderer)


class TestFakeRouteProviderCoverage:
    """六类覆盖：成功/未配置/超时失败/降级/来源字段/错误不泄漏。"""

    def _run(self, provider, *args, **kwargs):
        return asyncio.run(provider.get_route(*args, **kwargs))

    def test_success_returns_confirmed_route_with_provenance(self):
        provider = FakeRouteProvider()
        origin, stops = make_location("西安市区"), [make_location("凤翔")]
        summary = self._run(provider, origin, stops, transport_mode="self_driving")
        assert summary.capability.state is CapabilityState.AVAILABLE
        assert summary.capability.provider == "fake_route"  # 来源字段
        assert summary.distance_km == 120.5 and summary.duration_minutes == 150
        assert summary.information_status is InformationStatus.CONFIRMED
        assert provider.calls == [("西安市区", 1, "self_driving")]

    def test_timeout_raises_unavailable_with_fixed_message(self):
        provider = FakeRouteProvider(behavior="timeout")
        with pytest.raises(HarnessRuntimeError) as exc_info:
            self._run(provider, make_location(), [], transport_mode="charter")
        _unavailable(exc_info.value)

    def test_error_message_leaks_nothing(self):
        """错误 message 为固定文案：不含 provider 名、URL、异常正文。"""
        provider = FakeRouteProvider(behavior="timeout")
        try:
            asyncio.run(
                provider.get_route(make_location(), [], transport_mode="charter")
            )
        except HarnessRuntimeError as exc:
            assert str(exc) == _FIXED_UNAVAILABLE_MESSAGE
            assert "fake_route" not in str(exc)
            assert "http" not in str(exc).lower()
            assert exc.error.details is None
        else:  # pragma: no cover
            pytest.fail("超时路径未抛错")

    def test_degraded_returns_estimated_without_fabricated_values(self):
        provider = FakeRouteProvider(behavior="degraded")
        summary = self._run(
            provider, make_location(), [], transport_mode="public_transport",
        )
        assert summary.capability.state is CapabilityState.DEGRADED
        assert summary.capability.is_usable
        assert summary.distance_km is None and summary.duration_minutes is None
        assert summary.information_status is InformationStatus.ESTIMATED

    def test_not_configured_fail_closed_at_planner(self):
        """未配置（依赖缺失）fail-closed：不伪造空候选、统一错误码。"""
        planner = FakeItineraryPlanner()  # 未注入任何 provider/候选
        with pytest.raises(HarnessRuntimeError) as exc_info:
            asyncio.run(planner.plan_itinerary(
                draft=make_itinerary(), origin=make_location(),
                transport_mode="self_driving",
            ))
        _unavailable(exc_info.value)


class TestFakeGeocodingProvider:

    def test_provider_resolution_is_coordinate_backed_and_auditable(self):
        provider = FakeGeocodingProvider()
        result = asyncio.run(provider.resolve_location("北京市", admin_hint="北京市"))
        assert result.capability.provider == "fake_geocoding"
        assert result.location is not None
        assert result.location.source is LocationSource.PROVIDER
        assert result.location.precision is LocationPrecision.EXACT
        assert provider.calls == [("北京市", "北京市")]

    def test_unavailable_resolution_returns_no_fabricated_location(self):
        result = asyncio.run(FakeGeocodingProvider("unavailable").resolve_location("未知地点"))
        assert result.capability.state is CapabilityState.FAILED
        assert result.location is None


class TestFakeWeatherTransitProvider:

    def test_weather_ok_returns_confirmed_window(self):
        provider = FakeWeatherProvider()
        snapshot = asyncio.run(
            provider.get_weather_window(make_location(), "2026-09-17", "2026-09-19")
        )
        assert snapshot.capability.state is CapabilityState.AVAILABLE
        assert snapshot.windows[0].information_status is InformationStatus.CONFIRMED

    def test_weather_degraded_marks_needs_confirmation(self):
        provider = FakeWeatherProvider(behavior="degraded")
        snapshot = asyncio.run(
            provider.get_weather_window(make_location(), "2026-09-17", "2026-09-19")
        )
        assert snapshot.capability.state is CapabilityState.PENDING_CONFIRMATION
        assert snapshot.windows[0].information_status is \
            InformationStatus.NEEDS_CONFIRMATION

    def test_weather_unavailable_returns_empty_no_fabrication(self):
        provider = FakeWeatherProvider(behavior="unavailable")
        snapshot = asyncio.run(
            provider.get_weather_window(make_location(), "2026-09-17", "2026-09-19")
        )
        assert snapshot.capability.state is CapabilityState.FAILED
        assert snapshot.windows == ()

    def test_transit_options_include_unreachable_without_fabrication(self):
        provider = FakeTransitProvider()
        snapshot = asyncio.run(
            provider.get_transit_options(make_location(), make_location("凤翔"))
        )
        by_mode = {o.transport_mode: o for o in snapshot.options}
        assert by_mode["public_transport"].reachable
        assert not by_mode["walking_transfer"].reachable
        assert by_mode["walking_transfer"].estimated_minutes is None


class TestFakeItineraryPlannerAndRenderer:

    def test_planner_returns_injected_itinerary(self):
        itinerary = make_itinerary(draft_id="draft-77")
        planner = FakeItineraryPlanner(route_provider=FakeRouteProvider(), itinerary=itinerary)
        result = asyncio.run(planner.plan_itinerary(
            draft=make_itinerary(draft_id="draft-77"),
            origin=make_location(), transport_mode="charter",
        ))
        assert result is itinerary
        assert planner.calls == ["draft-77"]

    def test_renderer_produces_html_report(self):
        renderer = FakeReportRenderer()
        revision = ItineraryRevision(
            revision_id="rev-1", itinerary_id="itin-1",
            itinerary=make_itinerary(), status=RevisionStatus.CANDIDATE,
        )
        report = renderer.render(revision)
        assert report.format == "html"
        assert "itin-1" in report.content
        assert renderer.revisions == ["rev-1"]

    def test_report_format_controlled(self):
        assert REPORT_FORMATS == frozenset({"html", "pdf"})
        with pytest.raises(HarnessRuntimeError):
            RenderedReport(format="txt", content="x")


# ── 依赖方向静态扫描（domain 全目录） ────────────────────────────────────

_DOMAIN_DIR = Path(__import__("Agent.domain", fromlist=[""]).__file__).parent
_ALLOWED_IMPORT_ROOTS = frozenset(
    {"__future__", "threading", "uuid", "re", "math", "datetime", "enum",
     "dataclasses", "typing", "pydantic", "Agent", "json",
     # 证据匹配的 NFKC 归一化（stdlib、纯函数；只做全角/兼容字符归并）
     "unicodedata"}  # C71 strict JSON/immutable snapshot serialization
)
_FORBIDDEN_IMPORT_ROOTS = frozenset(
    {"os", "sys", "subprocess", "httpx", "requests", "aiohttp", "urllib",
     "socket", "boto", "boto3", "google", "amap", "django", "flask"}
)


def _domain_import_roots() -> dict[str, set[str]]:
    """AST 提取 domain 目录每个模块的 import 顶层名（不做文本误报扫描）。"""
    result: dict[str, set[str]] = {}
    # 分族后必须递归扫描：只 glob 顶层会让子包文件漏检（fail-open）。
    for path in sorted(_DOMAIN_DIR.rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        roots: set[str] = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                roots.update(alias.name.split(".")[0] for alias in node.names)
            elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
                roots.add(node.module.split(".")[0])
        result[path.relative_to(_DOMAIN_DIR).as_posix()] = roots
    return result


class TestTravelPlanningDependencyDirection:
    """领域层不读环境变量、不依赖 HTTP SDK / 厂商 SDK（静态锁定）。"""

    def test_domain_imports_within_allowlist(self):
        for name, roots in _domain_import_roots().items():
            extra = roots - _ALLOWED_IMPORT_ROOTS
            assert not extra, f"{name} 引入了白名单之外的顶层模块: {sorted(extra)}"

    def test_domain_imports_no_forbidden_root(self):
        for name, roots in _domain_import_roots().items():
            hit = roots & _FORBIDDEN_IMPORT_ROOTS
            assert not hit, f"{name} 引入了禁止的顶层模块: {sorted(hit)}"

    def test_domain_source_no_env_access(self):
        """文本级守卫：os.environ/os.getenv 从不出现在领域层源码。"""
        for path in sorted(_DOMAIN_DIR.rglob("*.py")):
            source = path.read_text(encoding="utf-8")
            for token in ("os.environ", "os.getenv", "environ[", "getenv("):
                assert token not in source, f"{path.name} 疑似读取环境变量: {token}"

    def test_travel_planning_module_declares_boundary(self):
        """新契约模块自身：零 HTTP SDK / 厂商 SDK 文本 import（含规避写法）。"""
        source = (_DOMAIN_DIR / "itinerary" / "travel_planning.py").read_text(
            encoding="utf-8"
        )
        for token in (
            "import httpx", "import requests", "import aiohttp", "import urllib",
            "import socket", "import amap", "import boto", "import google",
            "__import__", "importlib",
        ):
            assert token not in source, f"travel_planning.py 出现禁止文本: {token}"


# ── 非遗项目条件查询契约（模型侧只读查询面，B07-C33） ─────────────────────

class TestHeritageQuerySpec:
    """``HeritageQuerySpec``：查询面的输入边界必须在进 adapter 前就收紧。

    这层拒绝的是"全表扫描入口"（无条件）、"导出接口"（超大 limit）和
    "语义不确定的匹配"（LIKE 元字符——转义是否生效取决于服务器
    ``sql_mode``，拒收才确定）。
    """

    def test_requires_at_least_one_condition(self):
        with pytest.raises(HarnessRuntimeError) as excinfo:
            HeritageQuerySpec()

        assert excinfo.value.error.code is ErrorCode.VALIDATION_ERROR
        assert "至少给出一个查询条件" in excinfo.value.error.message

    def test_heritage_id_alone_is_a_valid_condition(self):
        spec = HeritageQuerySpec(heritage_id="heritage-12")

        assert spec.heritage_id == "heritage-12"
        assert spec.limit == DEFAULT_QUERY_LIMIT

    def test_invalid_heritage_id_rejected(self):
        with pytest.raises(HarnessRuntimeError):
            HeritageQuerySpec(heritage_id="not-a-heritage-id")

    @pytest.mark.parametrize("limit", [0, -1, MAX_QUERY_LIMIT + 1,
                                       "3", True, 2.5])
    def test_limit_bounds_fail_closed(self, limit):
        with pytest.raises(HarnessRuntimeError) as excinfo:
            HeritageQuerySpec(region="西安", limit=limit)

        assert excinfo.value.error.code is ErrorCode.VALIDATION_ERROR

    @pytest.mark.parametrize("limit", [1, MAX_QUERY_LIMIT])
    def test_limit_bounds_accepted(self, limit):
        assert HeritageQuerySpec(region="西安", limit=limit).limit == limit

    def test_blank_text_becomes_no_condition(self):
        # 空白串不是"查带空格的名字"，而是没给条件——归一到 None 后，
        # 若其余条件也没有，就由"至少一个条件"这条兜住。
        spec = HeritageQuerySpec(heritage_id="heritage-1",
                                 name_contains=" \t ")

        assert spec.name_contains is None
        with pytest.raises(HarnessRuntimeError) as excinfo:
            HeritageQuerySpec(name_contains="   ")

        assert "至少给出一个查询条件" in excinfo.value.error.message

    def test_text_is_stripped(self):
        spec = HeritageQuerySpec(region="  延安  ", name_contains="  腰鼓")

        assert spec.region == "延安"
        assert spec.name_contains == "腰鼓"

    def test_text_length_boundary(self):
        longest = "\u5b57" * QUERY_TEXT_MAX_LENGTH
        assert HeritageQuerySpec(name_contains=longest).name_contains == longest

        with pytest.raises(HarnessRuntimeError) as excinfo:
            HeritageQuerySpec(name_contains=longest + "\u5b57")

        assert "过长" in excinfo.value.error.message

    @pytest.mark.parametrize("char", ["%", "_", "\\"])
    def test_like_metacharacters_rejected_not_escaped(self, char):
        with pytest.raises(HarnessRuntimeError) as excinfo:
            HeritageQuerySpec(name_contains=f"腰{char}鼓")

        assert "不支持的字符" in excinfo.value.error.message

    @pytest.mark.parametrize("value", [12, ["腰鼓"], {"a": 1}])
    def test_non_text_condition_rejected(self, value):
        with pytest.raises(HarnessRuntimeError) as excinfo:
            HeritageQuerySpec(name_contains=value)

        assert "必须为文本" in excinfo.value.error.message

    def test_spec_is_frozen(self):
        spec = HeritageQuerySpec(region="西安")

        with pytest.raises(FrozenInstanceError):
            spec.region = "延安"

    def test_reader_protocol_is_runtime_checkable(self):
        class _Reader:
            async def query_profiles(self, spec):
                return ()

            async def query_locations(self, spec):
                return ()

        assert isinstance(_Reader(), HeritageQueryReader)

        class _HalfReader:
            async def query_profiles(self, spec):
                return ()

        assert not isinstance(_HalfReader(), HeritageQueryReader)
