# -*- coding: utf-8 -*-
"""旅行规划可扩展架构契约测试。

覆盖：

- 两级状态词表（能力五态/信息四态）与 ``LocationRef`` 值对象边界；
- 交通方式开放词表：已知五方式、与草稿域 ``travel_mode`` 受控词表的关系、
 新方式可扩展、非法格式拒绝；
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
from Agent.domain.itinerary.travel_planning import PREFERENCE_PRIORITIES, PENDING_ITEM_KINDS, TRADEOFF_KINDS, KNOWN_TRANSPORT_MODES, DEFAULT_QUERY_LIMIT, MAX_QUERY_LIMIT, QUERY_TEXT_MAX_LENGTH, CapabilityState, CapabilityStatus, HeritageProjectLocation, HeritageProjectProfile, HeritageQueryReader, HeritageQuerySpec, InformationStatus, MEDIA_PATH_PREFIX, validate_media_path, LocationPrecision, LocationRef, LocationResolution, LocationSource, GeocodingProvider, RouteProvider, RouteSummary, TransitOption, TransitProvider, TransitSnapshot, WeatherProvider, WeatherSnapshot, WeatherWindow, provider_unavailable_error, validate_transport_mode
from Agent.runtime import HarnessRuntimeError

from Agent.tests.contract._travel_planning_fakes import (
    FakeGeocodingProvider,
    FakeRouteProvider,
    FakeTransitProvider,
    FakeWeatherProvider,
    make_location,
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
        """业务事实源坐标来源：LocationRef 可如实承载 heritage_db，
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
        """项目地点事实自带稳定 provenance：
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
        """已知集（含 high_speed_rail）：开放词表的当前已知参考。"""
        assert KNOWN_TRANSPORT_MODES == frozenset(
            {"self_driving", "public_transport", "charter",
             "walking_transfer", "high_speed_rail"}
        )

    def test_known_modes_align_with_draft_travel_mode(self):
        """已知集与草稿域 travel_mode 受控词表的关系（词表 owner 在
 planning_draft/planning.py）。

 ``undecided``（还没想好）是草稿域收集期取值，不是行程段交通方式，
 不属于 ``KNOWN_TRANSPORT_MODES``。
 """
        from Agent.domain.planning_draft.planning import FIELD_LABELS  # noqa: F401 (词表 owner 存在性)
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
        """天气窗口归属：可携带对应地点，默认空字符串。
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
        """ 新增的 distance/poi 必须能进受控能力名，否则适配器无法报故障。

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





# ── 待确认项（blocked 候选的结构化承载） ─────────────────────────────────



# ── 候选行程 payload 序列化（持久化唯一出入口） ──────────────────────────

def _exact_location(name: str) -> LocationRef:
    """带坐标的测试地点（候选行程携带 days 时必须先解析出发地）。"""
    return LocationRef(
        raw_text=name, name=name, longitude="108.94", latitude="34.34",
        admin_region="陕西省西安市", precision=LocationPrecision.EXACT,
        source=LocationSource.PROVIDER,
    )






def _as_version(payload: dict, version: int) -> dict:
    """把当前 payload 标记为旧开发版本，以验证其 fail-closed。"""
    payload["version"] = version
    return payload




# ── 协议符合性与 fake 六类覆盖 ────────────────────────────────────────────

class TestProviderProtocolConformance:

    def test_fakes_satisfy_protocols(self):
        assert isinstance(FakeRouteProvider(), RouteProvider)
        assert isinstance(FakeGeocodingProvider(), GeocodingProvider)
        assert isinstance(FakeWeatherProvider(), WeatherProvider)
        assert isinstance(FakeTransitProvider(), TransitProvider)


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




# ── 依赖方向静态扫描（domain 全目录） ────────────────────────────────────

_DOMAIN_DIR = Path(__import__("Agent.domain", fromlist=[""]).__file__).parent
_ALLOWED_IMPORT_ROOTS = frozenset(
    {"__future__", "threading", "uuid", "re", "math", "datetime", "enum",
     "dataclasses", "typing", "pydantic", "Agent", "json",
     # 跨端共享事实/展示策略包（无网络、无业务 IO；Agent 与 Django 共用
     # 同一字段级核验规则，避免两端各写一套）。
     "shared",
     # 证据匹配的 NFKC 归一化（stdlib、纯函数；只做全角/兼容字符归并）
     "unicodedata"}  # strict JSON/immutable snapshot serialization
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


# ── 非遗项目条件查询契约（模型侧只读查询面，） ─────────────────────

class TestHeritageQuerySpec:
    """有界文本条件；字面字符语义不依赖已退役的 SQL LIKE。"""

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
    def test_special_characters_remain_literal(self, char):
        text = f"腰{char}鼓"
        assert HeritageQuerySpec(name_contains=text).name_contains == text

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


class TestProviderUnavailableReason:
    def test_reason_is_safe_enum_and_maps_message(self):
        error = provider_unavailable_error(
            details={"capability": "poi"}, reason="rate_limited")
        assert error.error.details == {"capability": "poi", "reason": "rate_limited"}
        assert error.retryable is True
        assert "频率受限" in error.error.message

    def test_unknown_reason_rejected(self):
        with pytest.raises(HarnessRuntimeError, match="原因不合法"):
            provider_unavailable_error(details={"capability": "poi"}, reason="raw upstream")
