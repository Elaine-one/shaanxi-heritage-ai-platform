# -*- coding: utf-8 -*-
"""真实路网测距与 POI 检索契约测试（B07-C34）。

覆盖（对应批次验证要求）：

- ``DistanceMeasurement``：测距口径受控词表、方向口径显式、数值形态与
  非负、``confirmed``/``unavailable`` 的互斥守卫、直线口径不得带时长；
- ``DistanceBatch``：起点必须有坐标、能力不可用不得带测量、**顺序契约**
  （测不出的那一对以 ``unavailable`` 占位而不得省略——批量测距接口按输入
  位置序号回填，省略会让其后所有距离静默错位）；
- POI 校验器：关键词长度/必填语义、条数上限、半径上下限、布尔值不算整数、
  以及"地图接口不继承业务库 LIKE 元字符规则"这一条边界；
- ``PoiHit``/``PoiSearchResult``/``PoiDetail``：身份字段、坐标成对与范围、
  能力不可用不得携带结果、**契约面收敛**（营业时间/电话/评分/价格不进
  字段，模型就没有复述的机会）、"搜到 0 条"与"查无此 ID"两种可用态；
- **协议隔离静态验证**：测距必须是新增协议，不得把方法塞进既有
  ``RouteProvider``（会一夜之间废掉所有只实现 ``get_route`` 的替身）。

全部测试离线运行：无真实网络、无真实密钥、无真实地图调用。
"""

from dataclasses import FrozenInstanceError

import pytest

from Agent.domain.itinerary.travel_planning import (
    DEFAULT_POI_LIMIT,
    DEFAULT_POI_RADIUS_METERS,
    DISTANCE_KINDS,
    MAX_POI_LIMIT,
    MAX_POI_RADIUS_METERS,
    MIN_POI_RADIUS_METERS,
    POI_KEYWORD_MAX_LENGTH,
    CapabilityState,
    CapabilityStatus,
    DistanceBatch,
    DistanceDirection,
    DistanceMeasurement,
    InformationStatus,
    LocationPrecision,
    LocationRef,
    PoiDetail,
    PoiHit,
    PoiSearchProvider,
    PoiSearchResult,
    RouteDistanceProvider,
    RouteProvider,
    RouteSummary,
    validate_poi_keywords,
    validate_poi_limit,
    validate_poi_radius,
    validate_unavailable_capability,
    provider_unavailable_error,
)
from Agent.runtime import HarnessRuntimeError

from _travel_planning_fakes import FakeRouteProvider, make_location


def _capability(
    state: CapabilityState = CapabilityState.AVAILABLE,
) -> CapabilityStatus:
    return CapabilityStatus(state=state, provider="fake_distance")


def _point(name: str, longitude: str = "109.32",
           latitude: str = "36.86") -> LocationRef:
    """带精确坐标的测试地点（测距起点/终点都必须先解析出坐标）。"""
    return make_location(
        name, precision=LocationPrecision.EXACT,
        longitude=longitude, latitude=latitude, admin_region="陕西省延安市",
    )


# ── 单条测距 ─────────────────────────────────────────────────────────────

class TestDistanceMeasurement:

    def test_kind_must_be_known(self):
        with pytest.raises(HarnessRuntimeError, match="测距口径不合法"):
            DistanceMeasurement(destination=_point("延安"), kind="flying")

    def test_kind_is_required(self):
        """口径必须由调用方声明：给个默认值会让"没量过"伪装成"量过"。"""
        with pytest.raises(TypeError):
            DistanceMeasurement(destination=_point("延安"))

    def test_direction_defaults_to_forward(self):
        measurement = DistanceMeasurement(
            destination=_point("延安"), kind="driving",
            distance_km=38.18, duration_minutes=40,
        )
        assert measurement.direction is DistanceDirection.FORWARD

    def test_reverse_direction_is_expressible(self):
        """路网距离不对称；反向测出来的数必须能被如实标注。"""
        measurement = DistanceMeasurement(
            destination=_point("延安"), kind="driving",
            direction=DistanceDirection.REVERSE,
            distance_km=38.47, duration_minutes=41,
        )
        assert measurement.direction is DistanceDirection.REVERSE

    def test_direction_must_be_enum_member(self):
        with pytest.raises(HarnessRuntimeError, match="测距方向不合法"):
            DistanceMeasurement(
                destination=_point("延安"), kind="driving",
                direction="backwards",
            )

    @pytest.mark.parametrize("bad", ["38", True, [38.18]])
    def test_distance_must_be_number(self, bad):
        with pytest.raises(HarnessRuntimeError, match="距离数值不合法"):
            DistanceMeasurement(
                destination=_point("延安"), kind="driving", distance_km=bad,
            )

    @pytest.mark.parametrize("bad", ["40", True, 40.5])
    def test_duration_must_be_int(self, bad):
        with pytest.raises(HarnessRuntimeError, match="时长数值不合法"):
            DistanceMeasurement(
                destination=_point("延安"), kind="driving",
                duration_minutes=bad,
            )

    def test_negative_values_rejected(self):
        with pytest.raises(HarnessRuntimeError, match="距离不得为负"):
            DistanceMeasurement(
                destination=_point("延安"), kind="driving", distance_km=-1.0,
            )
        with pytest.raises(HarnessRuntimeError, match="时长不得为负"):
            DistanceMeasurement(
                destination=_point("延安"), kind="driving", duration_minutes=-1,
            )

    def test_confirmed_requires_both_values(self):
        with pytest.raises(HarnessRuntimeError, match="已确认距离"):
            DistanceMeasurement(
                destination=_point("延安"), kind="driving", distance_km=38.18,
                information_status=InformationStatus.CONFIRMED,
            )

    def test_unavailable_must_not_carry_values(self):
        with pytest.raises(HarnessRuntimeError, match="不可用距离"):
            DistanceMeasurement(
                destination=_point("延安"), kind="driving", distance_km=38.18,
                information_status=InformationStatus.UNAVAILABLE,
            )

    def test_straight_line_must_not_carry_duration(self):
        """直线推不出行车时长；带时长就是把球面距离包装成一段行程。"""
        with pytest.raises(HarnessRuntimeError, match="直线距离不得携带时长"):
            DistanceMeasurement(
                destination=_point("延安"), kind="straight_line",
                distance_km=38.0, duration_minutes=40,
            )

    def test_straight_line_can_never_be_confirmed(self):
        """两条守卫的推论，不必再写第三条规则。

        "confirmed 必须同时有距离与时长" + "直线不得带时长" ⇒ 直线口径
        不可能被标成已确认路网距离。这正好封住那类误导：把直线数字当成
        已确认行车距离写进报告。
        """
        with pytest.raises(HarnessRuntimeError):
            DistanceMeasurement(
                destination=_point("延安"), kind="straight_line",
                distance_km=38.0,
                information_status=InformationStatus.CONFIRMED,
            )

    def test_straight_line_keeps_distance_without_duration(self):
        measurement = DistanceMeasurement(
            destination=_point("延安"), kind="straight_line", distance_km=38.0,
        )
        assert measurement.distance_km == 38.0
        assert measurement.duration_minutes is None

    def test_unavailable_placeholder_for_unmeasurable_pair(self):
        """测不出的那一对以 unavailable 占位——不是省略（见 DistanceBatch）。"""
        measurement = DistanceMeasurement(
            destination=_point("无坐标项目"), kind="driving",
            information_status=InformationStatus.UNAVAILABLE,
        )
        assert measurement.distance_km is None
        assert measurement.duration_minutes is None

    def test_kind_set_is_exactly_three(self):
        assert DISTANCE_KINDS == {"driving", "walking", "straight_line"}

    def test_measurement_is_frozen(self):
        measurement = DistanceMeasurement(
            destination=_point("延安"), kind="driving", distance_km=38.18,
        )
        with pytest.raises(FrozenInstanceError):
            measurement.distance_km = 1.0


# ── 一对多测距批次 ───────────────────────────────────────────────────────

class TestDistanceBatch:

    def _batch(self, **overrides):
        params = dict(
            capability=_capability(),
            origin=_point("安塞腰鼓"),
            transport_mode="self_driving",
            measurements=(
                DistanceMeasurement(
                    destination=_point("延安剪纸"), kind="driving",
                    distance_km=38.18, duration_minutes=40,
                ),
            ),
        )
        params.update(overrides)
        return DistanceBatch(**params)

    def test_empty_measurements_allowed(self):
        """能力可用但一条都测不出：空值是合法形态（0 条 ≠ 查不了）。"""
        batch = DistanceBatch(
            capability=_capability(), origin=_point("安塞腰鼓"),
            transport_mode="self_driving",
        )
        assert batch.measurements == ()

    def test_measurements_require_resolved_origin(self):
        """起点没坐标就无从测距——不许给出看起来有数的结果。"""
        with pytest.raises(HarnessRuntimeError, match="起点未解析坐标"):
            self._batch(origin=LocationRef(raw_text="延安", name="延安"))

    def test_unusable_capability_must_not_carry_measurements(self):
        with pytest.raises(
            HarnessRuntimeError, match="能力不可用时不得携带距离测量",
        ):
            self._batch(capability=_capability(CapabilityState.FAILED))

    def test_origin_must_be_location_ref(self):
        with pytest.raises(HarnessRuntimeError, match="测距起点缺失"):
            self._batch(origin="安塞腰鼓")

    def test_transport_mode_is_validated(self):
        with pytest.raises(HarnessRuntimeError, match="交通方式格式不合法"):
            self._batch(transport_mode="Self Driving")

    def test_measurement_structure_guard(self):
        with pytest.raises(HarnessRuntimeError, match="距离测量结构不合法"):
            self._batch(measurements=("x",))

    def test_unavailable_placeholder_keeps_position(self):
        """回归：占位项必须留在原位。

        批量测距接口按**输入位置序号**回填结果（不返回坐标）。省略中间
        那条会让其后所有距离整体前移一格——静默错位到另一个项目上，而且
        没有任何可见症状：报告里只会出现一个看着合理的错数字。
        """
        batch = self._batch(measurements=(
            DistanceMeasurement(
                destination=_point("延安剪纸"), kind="driving",
                distance_km=38.18, duration_minutes=40,
            ),
            DistanceMeasurement(
                destination=_point("华阴老腔"), kind="driving",
                information_status=InformationStatus.UNAVAILABLE,
            ),
            DistanceMeasurement(
                destination=_point("秦腔", "108.94", "34.34"), kind="driving",
                distance_km=210.0, duration_minutes=190,
            ),
        ))

        assert [m.destination.name for m in batch.measurements] == [
            "延安剪纸", "华阴老腔", "秦腔",
        ]
        assert batch.measurements[1].distance_km is None
        assert batch.measurements[2].distance_km == 210.0

    def test_measurements_are_tuple_normalized(self):
        batch = self._batch(measurements=[
            DistanceMeasurement(
                destination=_point("延安剪纸"), kind="driving",
                distance_km=38.18, duration_minutes=40,
            ),
        ])
        assert isinstance(batch.measurements, tuple)

    def test_batch_is_frozen(self):
        batch = self._batch()
        with pytest.raises(FrozenInstanceError):
            batch.transport_mode = "walking_transfer"


# ── POI 校验器 ───────────────────────────────────────────────────────────

class TestPoiValidators:

    def test_blank_keywords_allowed_when_optional(self):
        """周边检索可以不带关键词（"这一带有什么"是合法问法）。"""
        assert validate_poi_keywords("   ") == ""

    def test_blank_keywords_rejected_when_required(self):
        with pytest.raises(HarnessRuntimeError, match="检索关键词缺失"):
            validate_poi_keywords("   ", required=True)

    def test_keywords_are_stripped(self):
        assert validate_poi_keywords("  停车场 ") == "停车场"

    def test_keywords_length_boundary(self):
        longest = "非" * POI_KEYWORD_MAX_LENGTH
        assert validate_poi_keywords(longest) == longest
        with pytest.raises(HarnessRuntimeError, match="过长"):
            validate_poi_keywords(longest + "遗")

    def test_keywords_do_not_inherit_query_metacharacter_rule(self):
        """回归：地图接口不吃业务库 LIKE 元字符那套，别把无关限制强加给用户。"""
        assert validate_poi_keywords("50%_off") == "50%_off"

    @pytest.mark.parametrize("bad", [12, ["停车场"], None])
    def test_non_text_keywords_rejected(self, bad):
        with pytest.raises(HarnessRuntimeError, match="必须为文本"):
            validate_poi_keywords(bad)

    def test_limit_bounds(self):
        assert validate_poi_limit(1) == 1
        assert validate_poi_limit(MAX_POI_LIMIT) == MAX_POI_LIMIT
        for bad in (0, MAX_POI_LIMIT + 1):
            with pytest.raises(HarnessRuntimeError, match="1~"):
                validate_poi_limit(bad)

    @pytest.mark.parametrize("bad", [True, "10", 10.0])
    def test_limit_must_be_int(self, bad):
        with pytest.raises(HarnessRuntimeError, match="必须为整数"):
            validate_poi_limit(bad)

    def test_radius_bounds(self):
        assert validate_poi_radius(MIN_POI_RADIUS_METERS) == MIN_POI_RADIUS_METERS
        assert validate_poi_radius(MAX_POI_RADIUS_METERS) == MAX_POI_RADIUS_METERS
        for bad in (MIN_POI_RADIUS_METERS - 1, MAX_POI_RADIUS_METERS + 1):
            with pytest.raises(HarnessRuntimeError, match="检索半径必须在"):
                validate_poi_radius(bad)

    @pytest.mark.parametrize("bad", [True, "3000", 3000.0])
    def test_radius_must_be_int(self, bad):
        with pytest.raises(HarnessRuntimeError, match="必须为整数米"):
            validate_poi_radius(bad)

    def test_defaults_are_within_bounds(self):
        assert MIN_POI_RADIUS_METERS <= DEFAULT_POI_RADIUS_METERS \
            <= MAX_POI_RADIUS_METERS
        assert 1 <= DEFAULT_POI_LIMIT <= MAX_POI_LIMIT


# ── POI 结果值对象 ───────────────────────────────────────────────────────

class TestPoiHit:

    def test_minimal_hit(self):
        hit = PoiHit(poi_id="B0001", name="安塞区停车场")
        assert hit.longitude is None
        assert hit.straight_line_distance_meters is None

    @pytest.mark.parametrize("field", ["poi_id", "name"])
    def test_identity_fields_required(self, field):
        params = {"poi_id": "B0001", "name": "停车场"}
        params[field] = "   "
        with pytest.raises(HarnessRuntimeError, match="缺失"):
            PoiHit(**params)

    def test_coordinates_must_be_paired(self):
        with pytest.raises(HarnessRuntimeError, match="经纬度必须成对提供"):
            PoiHit(poi_id="B0001", name="停车场", longitude="109.32")

    def test_coordinates_are_range_checked(self):
        with pytest.raises(HarnessRuntimeError, match="经度超出范围"):
            PoiHit(
                poi_id="B0001", name="停车场",
                longitude="209.32", latitude="36.86",
            )

    def test_distance_must_be_int_and_non_negative(self):
        with pytest.raises(HarnessRuntimeError, match="距离数值不合法"):
            PoiHit(
                poi_id="B0001", name="停车场",
                straight_line_distance_meters="300",
            )
        with pytest.raises(HarnessRuntimeError, match="距离不得为负"):
            PoiHit(
                poi_id="B0001", name="停车场",
                straight_line_distance_meters=-1,
            )

    def test_hit_carries_no_out_of_scope_facts(self):
        """契约面收敛：字段不进契约，模型就没有复述的机会。

        营业时间/电话/评分/价格早被划为平台事实范围外（见
        ``PENDING_ITEM_KINDS`` 的 ``not_in_scope``）。让它们出现在检索结果
        上，等于把它们重新放回模型的可引用事实池里。``photo`` 同样排除：
        地图检索给的是**外站图片直链**，进不了本站 ``/media/`` 白名单。
        """
        assert set(PoiHit.__dataclass_fields__) == {
            "poi_id", "name", "category", "category_code", "address",
            "admin_region", "longitude", "latitude",
            "straight_line_distance_meters",
        }

    def test_category_code_is_not_the_readable_category(self):
        """回归：类别编码与可读类别名必须分开两个字段。

        高德检索面只给 ``typecode``（如 ``110202``），没有类别名。把编码
        填进 ``category`` 会让渲染层原样念给用户听——"类别：110202"。
        """
        hit = PoiHit(poi_id="B0001", name="华山", category_code="110202")
        assert hit.category == ""
        assert hit.category_code == "110202"

    def test_missing_coordinates_are_expressible_not_fabricated(self):
        """坐标是"有则填、无则空"：高德 MCP 检索面不返回坐标。

        拿不到坐标就无从路网测距、无从邻近排序——契约必须允许"没有"，
        而不是逼适配器补一个看起来合理的数。
        """
        hit = PoiHit(poi_id="B0001", name="华山", address="集灵路")
        assert hit.longitude is None
        assert hit.latitude is None
        assert hit.straight_line_distance_meters is None

    def test_hit_is_frozen(self):
        hit = PoiHit(poi_id="B0001", name="停车场")
        with pytest.raises(FrozenInstanceError):
            hit.name = "别处"


class TestPoiSearchResultAndDetail:

    def test_empty_hits_with_usable_capability_is_honest_zero(self):
        """搜到 0 条 = "这一带确实没有"，与"我们查不了"是两件事。"""
        result = PoiSearchResult(capability=_capability())
        assert result.hits == ()
        assert result.capability.is_usable

    def test_unusable_capability_must_not_carry_hits(self):
        with pytest.raises(
            HarnessRuntimeError, match="能力不可用时不得携带检索结果",
        ):
            PoiSearchResult(
                capability=_capability(CapabilityState.FAILED),
                hits=(PoiHit(poi_id="B0001", name="停车场"),),
            )

    def test_hit_structure_guard(self):
        with pytest.raises(HarnessRuntimeError, match="检索结果结构不合法"):
            PoiSearchResult(capability=_capability(), hits=("x",))

    def test_hits_are_tuple_normalized(self):
        result = PoiSearchResult(
            capability=_capability(),
            hits=[PoiHit(poi_id="B0001", name="停车场")],
        )
        assert isinstance(result.hits, tuple)

    def test_detail_missing_id_is_usable_capability_without_hit(self):
        """查无此 ID 是"提供方明确答复没有这个 POI"，不是能力缺失。"""
        detail = PoiDetail(capability=_capability())
        assert detail.hit is None
        assert detail.capability.is_usable

    def test_detail_unusable_capability_must_not_carry_hit(self):
        with pytest.raises(
            HarnessRuntimeError, match="能力不可用时不得携带检索详情",
        ):
            PoiDetail(
                capability=_capability(CapabilityState.NOT_CONFIGURED),
                hit=PoiHit(poi_id="B0001", name="停车场"),
            )

    def test_detail_structure_guard(self):
        with pytest.raises(HarnessRuntimeError, match="检索详情结构不合法"):
            PoiDetail(capability=_capability(), hit="B0001")


# ── 协议隔离 ─────────────────────────────────────────────────────────────

class TestDistanceAndPoiProtocols:

    def test_distance_provider_is_new_protocol_not_a_widened_route_provider(self):
        """回归：测距必须是**新增**协议，不能把方法塞进既有 RouteProvider。

        既有测试替身只实现 ``get_route``。往 ``RouteProvider`` 上加方法会让
        它们一夜之间不再满足协议——这正是分协议的理由（先例：C33 的
        ``HeritageQueryReader``）。
        """
        class _RouteOnly:
            async def get_route(self, origin, stops, *, transport_mode):
                return RouteSummary(
                    capability=_capability(), transport_mode=transport_mode,
                )

        assert isinstance(_RouteOnly(), RouteProvider)
        assert not isinstance(_RouteOnly(), RouteDistanceProvider)
        assert isinstance(FakeRouteProvider(), RouteProvider)
        assert not isinstance(FakeRouteProvider(), RouteDistanceProvider)

    def test_distance_provider_protocol_conformance(self):
        class _Provider:
            async def measure_distances(self, origin, destinations, *,
                                        transport_mode):
                return DistanceBatch(
                    capability=_capability(), origin=origin,
                    transport_mode=transport_mode,
                )

        assert isinstance(_Provider(), RouteDistanceProvider)

        class _HalfProvider:
            async def get_route(self, origin, stops, *, transport_mode):
                return None

        assert not isinstance(_HalfProvider(), RouteDistanceProvider)

    def test_poi_provider_protocol_conformance(self):
        class _Provider:
            async def search_around(
                self, center, *, keywords="",
                radius_meters=DEFAULT_POI_RADIUS_METERS,
                limit=DEFAULT_POI_LIMIT,
            ):
                return PoiSearchResult(capability=_capability())

            async def search_keyword(
                self, keywords, *, city="", limit=DEFAULT_POI_LIMIT,
            ):
                return PoiSearchResult(capability=_capability())

            async def get_poi_detail(self, poi_id):
                return PoiDetail(capability=_capability())

        assert isinstance(_Provider(), PoiSearchProvider)

        class _HalfProvider:
            async def search_around(self, center, *, keywords=""):
                return PoiSearchResult(capability=_capability())

        assert not isinstance(_HalfProvider(), PoiSearchProvider)

    def test_route_provider_does_not_require_poi_methods(self):
        assert not isinstance(FakeRouteProvider(), PoiSearchProvider)

    @pytest.mark.parametrize("capability", [
        "geocoding", "route", "distance", "poi", "weather", "transit",
        "itinerary", "report",
    ])
    def test_controlled_capability_names_accepted_eagerly(self, capability):
        """入口处可提前校验能力名（避免把上游故障延迟误报成参数不合法）。"""
        assert validate_unavailable_capability(capability) == capability

    @pytest.mark.parametrize("bad", ["poi_search", "Distance", "", None, 7])
    def test_unknown_capability_name_rejected_eagerly(self, bad):
        with pytest.raises(HarnessRuntimeError, match="规划能力名不合法"):
            validate_unavailable_capability(bad)

    def test_eager_and_lazy_capability_checks_agree(self):
        """回归：入口校验与错误工厂的守卫必须认同一个集合。

        两处若漂移，会出现"入口放行、失败时才炸"的组合——正好是最难查的
        那一类：平时全绿，上游一出问题就报错码错位。
        """
        for name in ("geocoding", "route", "distance", "poi", "weather",
                     "transit", "itinerary", "report"):
            validate_unavailable_capability(name)
            assert provider_unavailable_error(
                details={"capability": name},
            ).error.details == {"capability": name}
        for name in ("poi_search", "unknown"):
            with pytest.raises(HarnessRuntimeError):
                validate_unavailable_capability(name)
            with pytest.raises(HarnessRuntimeError):
                provider_unavailable_error(details={"capability": name})
