# -*- coding: utf-8 -*-
"""高德 MCP adapter 契约测试（B07-C35）。

覆盖（对应批次验证要求）：

- **测距方向**：批量接口是"多起点 → 单终点"，要回答"一个种子 → 多个候选"
  必须对调参数，测出来是回程；每条测量逐条标 ``REVERSE``，不冒充去程；
- **按输入序号回填**：结果按 ``origin_id`` 认回**全局**候选下标——结果乱序、
  无坐标候选占位、分片调用三处都要正确，错一处就会把距离安到另一个项目上
  且没有任何可见症状；
- 测不出的那一条以 ``unavailable`` **占位**，与 ``destinations`` 同序等长；
- 口径守卫：直线不携带时长、直线永不为 ``confirmed``、0 米判为不可测、
  缺时长降级为 ``estimated``；
- POI 检索面只给名单（无坐标/无行政区/无距离），坐标与行政区从详情面来；
  多值 ``typecode`` 原样保留；平台事实范围外的字段一律不进契约；
- 形态偏差（``results``/``pois`` 非列表、下标越界、``dest_id`` 非 1、
  详情有 id 无名称）一律 fail-closed。

全部离线：``call_tool`` 在桩客户端上整体替换，无网络、无真实密钥。
真实样本（``REAL_DETAIL``/``REAL_DETAIL_NOT_FOUND``/``REAL_SEARCH_POIS``）
取自 2026-09-27 实探；``type="3"`` 步行样本 37216 米/32543 秒、``type="0"``
直线样本 32676 米/时长 ``"0"`` 同批取得。
"""

import asyncio

import pytest

from Agent.core.contracts import ErrorCode
from Agent.domain.itinerary.travel_planning import (
    DistanceDirection,
    InformationStatus,
    LocationPrecision,
    LocationRef,
    LocationSource,
    PoiSearchProvider,
    RouteDistanceProvider,
    RouteProvider,
)
from Agent.infrastructure.travel.amap_mcp_adapter import (
    DISTANCE_TYPE_BY_MODE,
    MAX_ORIGINS_PER_CALL,
    AmapMcpDistanceAdapter,
    AmapMcpPoiAdapter,
)
from Agent.infrastructure.travel.amap_mcp_client import AmapMcpClient
from Agent.runtime import HarnessRuntimeError

_FAKE_KEY = "fake-amap-key-for-tests"
_PROVIDER = "amap_mcp_streamable_http"

#: 2026-09-27 实探 ``maps_search_detail(B0FFHP9G4M)`` 的**原始**返回（逐字段照抄）。
REAL_DETAIL = {
    "id": "B0FFHP9G4M",
    "name": "停车场(安塞区道路运输管理所东南)",
    "location": "109.324372,36.863463",
    "address": "环城路与龙凤路交叉口西北100米",
    "business_area": "",
    "city": "延安市",
    "type": "交通设施服务;停车场;路边停车场",
    "alias": "",
    "photo": None,
    "cost": "",
    "opentime2": "周一至周日 00:00-24:00",
    "rating": "",
    "open_time": "24小时营业",
}

#: 同一次实探里查一个**不存在**的 id 的原始返回：成功 + 核心字段全空串，
#: 且 ``cost``/``opentime2``/``rating``/``open_time`` 四个键**直接缺席**
#: （找到时有 13 键，查无时只有 9 键）。
REAL_DETAIL_NOT_FOUND = {
    "id": "", "name": "", "location": "", "address": "", "business_area": "",
    "city": "", "type": "", "alias": "", "photo": None,
}

#: 实探 ``maps_around_search``/``maps_text_search`` 的**原始** POI 项（逐字段照抄），
#: 含 ``typecode`` 为竖线多值的那一条。
REAL_SEARCH_POIS = [
    {"id": "B0FFHP9G4M", "name": "停车场(安塞区道路运输管理所东南)",
     "address": "环城路与龙凤路交叉口西北100米", "typecode": "150906",
     "photo": None},
    {"id": "B038F00SLU", "name": "杨家岭革命旧址", "address": "杨家岭路1号",
     "typecode": "110210|110204",
     "photo": "http://store.is.autonavi.com/showpic/bbb20b.pg"},
]


# ── 桩客户端 ─────────────────────────────────────────────────────────────

class _StubClient(AmapMcpClient):
    """真客户端 + 替换 ``call_tool``：``isinstance`` 守卫照常生效。"""

    def __init__(self, reply=None):
        super().__init__(api_key=_FAKE_KEY)
        self.calls: list[tuple[str, dict, str]] = []
        self._reply = reply or (lambda name, arguments: {})

    async def call_tool(self, name, arguments, *, capability):
        self.calls.append((name, dict(arguments), capability))
        return self._reply(name, dict(arguments))

    @property
    def sent(self) -> dict:
        """最近一次调用的入参（单调用用例读起来干净些）。"""
        assert len(self.calls) == 1, f"期望一次调用，实际 {len(self.calls)}"
        return self.calls[0][1]


def _ref(name: str, coord: str | None = "109.32,36.86", admin: str = "延安市"):
    longitude, latitude = (coord.split(",") if coord else (None, None))
    return LocationRef(
        raw_text=name, name=name, longitude=longitude, latitude=latitude,
        admin_region=admin, precision=LocationPrecision.EXACT,
        source=LocationSource.PROVIDER,
    )


def _unavailable(exc: HarnessRuntimeError, capability: str) -> None:
    assert exc.error.code is ErrorCode.PLANNING_CAPABILITY_UNAVAILABLE
    assert exc.error.retryable is True
    assert exc.error.details == {"capability": capability}


def _distances(*values, dest_id="1"):
    """``maps_distance`` 响应生成器：按**请求内**位置给出结果。

    每个 ``value`` 是 ``(米, 秒)``；``None`` 表示该位置不给结果。秒为 ``None``
    则整个 ``duration`` 字段都不出现（对齐缺时长的真实形态）。
    """
    def _reply(name, arguments):
        origins = arguments["origins"].split("|")
        results = []
        for index, _ in enumerate(origins, start=1):
            if index > len(values) or values[index - 1] is None:
                continue
            meters, seconds = values[index - 1]
            entry = {
                "origin_id": str(index), "dest_id": dest_id,
                "distance": str(meters),
            }
            if seconds is not None:
                entry["duration"] = str(seconds)
            results.append(entry)
        return {"results": results}
    return _reply


def _pois(*entries):
    return lambda name, arguments: {"pois": list(entries)}


def _distance_adapter(client) -> AmapMcpDistanceAdapter:
    return AmapMcpDistanceAdapter(client)


def _poi_adapter(client) -> AmapMcpPoiAdapter:
    return AmapMcpPoiAdapter(client)


# ── 协议归属与所有权 ─────────────────────────────────────────────────────

class TestProtocolConformance:

    def test_distance_adapter_satisfies_distance_protocol(self):
        adapter = _distance_adapter(_StubClient())
        assert isinstance(adapter, RouteDistanceProvider)

    def test_poi_adapter_satisfies_poi_protocol(self):
        adapter = _poi_adapter(_StubClient())
        assert isinstance(adapter, PoiSearchProvider)

    def test_distance_adapter_is_not_a_route_provider(self):
        """测距与排程仍分属两个协议（合同是星形，链式是累计）。"""
        adapter = _distance_adapter(_StubClient())
        assert not isinstance(adapter, RouteProvider)

    @pytest.mark.parametrize("factory", [_distance_adapter, _poi_adapter])
    def test_adapter_exposes_no_aclose(self, factory):
        """会话归装配方持有：adapter 提供 ``aclose`` 会让人以为它拥有会话。"""
        assert not hasattr(factory(_StubClient()), "aclose")

    def test_client_is_required(self):
        with pytest.raises(HarnessRuntimeError, match="地图服务客户端缺失"):
            AmapMcpDistanceAdapter(None)

    def test_provenance_comes_from_client(self):
        assert _distance_adapter(_StubClient()).provider_name == _PROVIDER


# ── 交通方式 → (type, 口径) ──────────────────────────────────────────────

class TestTransportModeMapping:

    @pytest.mark.parametrize("mode,expected", [
        ("self_driving", ("1", "driving")),
        ("charter", ("1", "driving")),
        ("walking_transfer", ("3", "walking")),
        ("public_transport", ("0", "straight_line")),
        ("high_speed_rail", ("0", "straight_line")),
    ])
    def test_known_modes_map_to_type_and_kind(self, mode, expected):
        client = _StubClient(_distances((1000, 600)))
        adapter = _distance_adapter(client)
        batch = asyncio.run(adapter.measure_distances(
            _ref("起点"), [_ref("终点")], transport_mode=mode,
        ))
        assert client.sent["type"] == expected[0]
        assert batch.measurements[0].kind == expected[1]

    def test_unknown_mode_fails_closed_without_calling(self):
        client = _StubClient(_distances((1000, 600)))
        with pytest.raises(HarnessRuntimeError) as excinfo:
            asyncio.run(_distance_adapter(client).measure_distances(
                _ref("起点"), [_ref("终点")], transport_mode="teleport",
            ))
        _unavailable(excinfo.value, "distance")
        assert client.calls == []

    def test_mapping_table_only_covers_known_modes(self):
        from Agent.domain.itinerary.travel_planning import KNOWN_TRANSPORT_MODES

        assert set(DISTANCE_TYPE_BY_MODE) == set(KNOWN_TRANSPORT_MODES)

    def test_transport_mode_format_is_still_validated(self):
        client = _StubClient()
        with pytest.raises(HarnessRuntimeError) as excinfo:
            asyncio.run(_distance_adapter(client).measure_distances(
                _ref("起点"), [_ref("终点")], transport_mode="Not A Mode",
            ))
        assert excinfo.value.error.code is ErrorCode.VALIDATION_ERROR


# ── 测距：参数方向与批量形态 ─────────────────────────────────────────────

class TestDistanceRequestShape:

    def test_arguments_are_swapped(self):
        """候选进 ``origins``、种子进 ``destination``（否则方向就反了）。"""
        client = _StubClient(_distances((1000, 600)))
        asyncio.run(_distance_adapter(client).measure_distances(
            _ref("种子", "109.32,36.86"),
            [_ref("甲", "110.10,37.10"), _ref("乙", "111.20,38.20")],
            transport_mode="self_driving",
        ))
        assert client.sent["origins"] == "110.10,37.10|111.20,38.20"
        assert client.sent["destination"] == "109.32,36.86"

    def test_capability_is_the_distance_capability(self):
        client = _StubClient(_distances((1000, 600)))
        asyncio.run(_distance_adapter(client).measure_distances(
            _ref("种子"), [_ref("甲")], transport_mode="self_driving",
        ))
        assert client.calls[0][0] == "maps_distance"
        assert client.calls[0][2] == "distance"

    def test_batch_carries_origin_mode_and_provenance(self):
        client = _StubClient(_distances((1000, 600)))
        origin = _ref("种子")
        batch = asyncio.run(_distance_adapter(client).measure_distances(
            origin, [_ref("甲")], transport_mode="walking_transfer",
        ))
        assert batch.origin is origin
        assert batch.transport_mode == "walking_transfer"
        assert batch.capability.provider == _PROVIDER
        assert batch.capability.is_usable

    def test_empty_destinations_returns_empty_batch_without_calling(self):
        """没有要测的东西时，起点没有坐标也不该失败。"""
        client = _StubClient()
        batch = asyncio.run(_distance_adapter(client).measure_distances(
            _ref("种子", coord=None), [], transport_mode="self_driving",
        ))
        assert batch.measurements == ()
        assert client.calls == []

    def test_coordless_origin_fails_closed(self):
        client = _StubClient(_distances((1000, 600)))
        with pytest.raises(HarnessRuntimeError) as excinfo:
            asyncio.run(_distance_adapter(client).measure_distances(
                _ref("种子", coord=None), [_ref("甲")],
                transport_mode="self_driving",
            ))
        _unavailable(excinfo.value, "distance")
        assert client.calls == []


# ── 测距：结果回填（本模块最要紧的一组） ─────────────────────────────────

class TestDistancePlacement:

    def test_length_always_matches_destinations(self):
        client = _StubClient(_distances((1000, 600)))
        destinations = [_ref("甲"), _ref("乙"), _ref("丙"), _ref("丁")]
        batch = asyncio.run(_distance_adapter(client).measure_distances(
            _ref("种子"), destinations, transport_mode="self_driving",
        ))
        assert len(batch.measurements) == len(destinations)
        for measurement, destination in zip(batch.measurements, destinations):
            assert measurement.destination is destination

    def test_results_are_placed_by_origin_id_not_by_order(self):
        """提供方乱序返回时，距离必须仍落在对的候选上。"""
        def _reply(name, arguments):
            return {"results": [
                {"origin_id": "2", "dest_id": "1",
                 "distance": "2000", "duration": "120"},
                {"origin_id": "1", "dest_id": "1",
                 "distance": "1000", "duration": "60"},
            ]}

        batch = asyncio.run(_distance_adapter(_StubClient(_reply))
                            .measure_distances(
            _ref("种子"), [_ref("甲"), _ref("乙")],
            transport_mode="self_driving",
        ))
        assert batch.measurements[0].distance_km == 1.0
        assert batch.measurements[1].distance_km == 2.0

    def test_missing_result_becomes_unavailable_placeholder(self):
        client = _StubClient(_distances((1000, 60), None, (3000, 180)))
        batch = asyncio.run(_distance_adapter(client).measure_distances(
            _ref("种子"), [_ref("甲"), _ref("乙"), _ref("丙")],
            transport_mode="self_driving",
        ))
        assert [m.distance_km for m in batch.measurements] == [1.0, None, 3.0]
        assert (batch.measurements[1].information_status
                is InformationStatus.UNAVAILABLE)
        assert batch.measurements[1].duration_minutes is None

    def test_coordless_destination_keeps_its_slot(self):
        """无坐标的候选不进请求，但**下标必须占住**。

        回归：若把"请求内下标"当成"候选下标"，乙之后的所有距离都会挪前一位
        落到另一个项目上——报告里看不出任何异常。
        """
        client = _StubClient(_distances((1000, 60), (3000, 180)))
        destinations = [_ref("甲"), _ref("乙", coord=None), _ref("丙")]
        batch = asyncio.run(_distance_adapter(client).measure_distances(
            _ref("种子"), destinations, transport_mode="self_driving",
        ))
        assert client.sent["origins"] == "109.32,36.86|109.32,36.86"
        assert [m.distance_km for m in batch.measurements] == [1.0, None, 3.0]
        assert batch.measurements[1].destination is destinations[1]
        assert batch.measurements[2].destination is destinations[2]

    def test_all_coordless_makes_no_call(self):
        client = _StubClient()
        batch = asyncio.run(_distance_adapter(client).measure_distances(
            _ref("种子"), [_ref("甲", coord=None), _ref("乙", coord=None)],
            transport_mode="self_driving",
        ))
        assert client.calls == []
        assert len(batch.measurements) == 2

    def test_batching_reindexes_into_global_positions(self):
        """超过一片时，第二片的 ``origin_id`` 必须映回**全局**下标。"""
        total = MAX_ORIGINS_PER_CALL + 2
        destinations = [_ref(f"候选{i}", f"109.{i:02d},36.86")
                        for i in range(total)]
        client = _StubClient(_distances((1000, 60), (2000, 120)))
        batch = asyncio.run(_distance_adapter(client).measure_distances(
            _ref("种子"), destinations, transport_mode="self_driving",
        ))
        assert len(client.calls) == 2
        assert len(batch.measurements) == total
        # 第二片的第一条（origin_id="1"）落在全局第 MAX_ORIGINS_PER_CALL 位。
        assert batch.measurements[MAX_ORIGINS_PER_CALL].distance_km == 1.0
        assert batch.measurements[MAX_ORIGINS_PER_CALL + 1].distance_km == 2.0
        # 第一片里没给出结果的尾部候选留占位，不当成"没有这个候选"。
        assert batch.measurements[MAX_ORIGINS_PER_CALL - 1].distance_km is None

    def test_single_chunk_when_within_limit(self):
        client = _StubClient(_distances((1000, 60)))
        asyncio.run(_distance_adapter(client).measure_distances(
            _ref("种子"),
            [_ref(f"候选{i}") for i in range(MAX_ORIGINS_PER_CALL)],
            transport_mode="self_driving",
        ))
        assert len(client.calls) == 1

    def test_chunk_size_is_the_verified_value(self):
        """分片上限必须**取已实测通过的值**，不能凭"更大更省调用"往上抬。

        实测单次送 12 个 ``origins`` 能全量返回；上限究竟多少未知，而超出被
        静默丢掉的那些会变成"测不出"（它们其实可测）且没有任何报错。哪天要
        调大这个常量，请先用探针实测新值——这条测试就是那个提醒。
        """
        assert MAX_ORIGINS_PER_CALL == 12


# ── 测距：形态偏差一律 fail-closed ───────────────────────────────────────

class TestDistanceShapeDeviations:

    @pytest.mark.parametrize("payload", [
        {}, {"results": None}, {"results": {}}, {"results": "x"},
    ])
    def test_missing_results_list_fails_closed(self, payload):
        client = _StubClient(lambda name, arguments: payload)
        with pytest.raises(HarnessRuntimeError) as excinfo:
            asyncio.run(_distance_adapter(client).measure_distances(
                _ref("种子"), [_ref("甲")], transport_mode="self_driving",
            ))
        _unavailable(excinfo.value, "distance")

    @pytest.mark.parametrize("origin_id", ["3", "0", "-1", None, "abc", ""])
    def test_unattributable_origin_id_fails_closed(self, origin_id):
        """认不回候选的结果不能猜着放——猜错就是把距离安到别的项目上。"""
        def _reply(name, arguments):
            return {"results": [{
                "origin_id": origin_id, "dest_id": "1",
                "distance": "1000", "duration": "60",
            }]}

        client = _StubClient(_reply)
        with pytest.raises(HarnessRuntimeError) as excinfo:
            asyncio.run(_distance_adapter(client).measure_distances(
                _ref("种子"), [_ref("甲"), _ref("乙")],
                transport_mode="self_driving",
            ))
        _unavailable(excinfo.value, "distance")

    @pytest.mark.parametrize("dest_id", ["2", "", None, "0"])
    def test_dest_id_other_than_one_fails_closed(self, dest_id):
        """本次只送一个终点，结果却标着别的终点 → 批量已不对应，不敢用。"""
        client = _StubClient(_distances((1000, 60), dest_id=dest_id))
        with pytest.raises(HarnessRuntimeError) as excinfo:
            asyncio.run(_distance_adapter(client).measure_distances(
                _ref("种子"), [_ref("甲")], transport_mode="self_driving",
            ))
        _unavailable(excinfo.value, "distance")

    def test_non_object_result_entry_fails_closed(self):
        client = _StubClient(lambda name, arguments: {"results": ["nope"]})
        with pytest.raises(HarnessRuntimeError) as excinfo:
            asyncio.run(_distance_adapter(client).measure_distances(
                _ref("种子"), [_ref("甲")], transport_mode="self_driving",
            ))
        _unavailable(excinfo.value, "distance")


# ── 测距：口径与状态 ─────────────────────────────────────────────────────

class TestDistanceSemantics:

    def test_complete_result_is_confirmed(self):
        """真实样本：安塞 → 延安 38184 米 / 2377 秒。"""
        client = _StubClient(_distances((38184, 2377)))
        batch = asyncio.run(_distance_adapter(client).measure_distances(
            _ref("安塞"), [_ref("延安")], transport_mode="self_driving",
        ))
        measurement = batch.measurements[0]
        assert measurement.distance_km == pytest.approx(38.184)
        assert measurement.duration_minutes == round(2377 / 60)
        assert measurement.information_status is InformationStatus.CONFIRMED
        assert measurement.direction is DistanceDirection.REVERSE

    def test_missing_duration_degrades_to_estimated(self):
        client = _StubClient(_distances((1000, None)))
        measurement = asyncio.run(
            _distance_adapter(client).measure_distances(
                _ref("种子"), [_ref("甲")], transport_mode="self_driving",
            )
        ).measurements[0]
        assert measurement.distance_km == 1.0
        assert measurement.duration_minutes is None
        assert measurement.information_status is InformationStatus.ESTIMATED

    @pytest.mark.parametrize("meters", ["0", "-5", "abc", None, "", "1.5"])
    def test_unusable_distance_is_unavailable(self, meters):
        """0 米在真实路网的一对不同地点之间不可能，报 0 比报"测不出"更误导。"""
        def _reply(name, arguments):
            return {"results": [{
                "origin_id": "1", "dest_id": "1",
                "distance": meters, "duration": "60",
            }]}

        measurement = asyncio.run(
            _distance_adapter(_StubClient(_reply)).measure_distances(
                _ref("种子"), [_ref("甲")], transport_mode="self_driving",
            )
        ).measurements[0]
        assert measurement.distance_km is None
        assert measurement.information_status is InformationStatus.UNAVAILABLE

    def test_straight_line_drops_duration(self):
        """提供方对直线返回 ``duration="0"``——照搬就会得到"耗时 0 分钟"。

        实测 ``maps_distance`` ``type="0"``：✅ 32676 米 / 时长 ``"0"``。若按驾车
        那套映射，``round(0/60)`` 就是 0，且距离与时长齐备还会被标成
        ``confirmed``，渲染出来是"直线距离 32.7 公里，耗时 0 分钟"。契约里
        "直线不得携带时长"那条守卫正是为此设的。
        """
        client = _StubClient(_distances((32676, 0)))
        measurement = asyncio.run(
            _distance_adapter(client).measure_distances(
                _ref("种子"), [_ref("甲")], transport_mode="public_transport",
            )
        ).measurements[0]
        assert measurement.kind == "straight_line"
        assert measurement.distance_km == pytest.approx(32.676)
        assert measurement.duration_minutes is None
        assert measurement.information_status is InformationStatus.ESTIMATED

    def test_real_walking_sample_is_confirmed(self):
        """实测 ``type="3"``：37216 米 / 32543 秒（安塞 → 延安，约 9 小时）。"""
        client = _StubClient(_distances((37216, 32543)))
        measurement = asyncio.run(
            _distance_adapter(client).measure_distances(
                _ref("安塞"), [_ref("延安")], transport_mode="walking_transfer",
            )
        ).measurements[0]
        assert measurement.kind == "walking"
        assert measurement.distance_km == pytest.approx(37.216)
        assert measurement.duration_minutes == round(32543 / 60)
        assert measurement.information_status is InformationStatus.CONFIRMED

    def test_straight_line_is_forward_because_the_metric_is_symmetric(self):
        client = _StubClient(_distances((32676, 0)))
        measurement = asyncio.run(
            _distance_adapter(client).measure_distances(
                _ref("种子"), [_ref("甲")], transport_mode="high_speed_rail",
            )
        ).measurements[0]
        assert measurement.direction is DistanceDirection.FORWARD

    def test_straight_line_can_never_be_confirmed(self):
        """回归：两条守卫叠加后直线**不可能**被标成已确认路网距离。"""
        client = _StubClient(_distances((32676, 0), (1000, 60)))
        batch = asyncio.run(_distance_adapter(client).measure_distances(
            _ref("种子"), [_ref("甲"), _ref("乙", coord="1.0,1.0")],
            transport_mode="public_transport",
        ))
        for measurement in batch.measurements:
            if measurement.information_status is InformationStatus.CONFIRMED:
                assert measurement.kind != "straight_line"


# ── POI：检索请求形态 ───────────────────────────────────────────────────

class TestPoiRequestShape:

    def test_around_search_arguments(self):
        client = _StubClient(_pois())
        asyncio.run(_poi_adapter(client).search_around(
            _ref("安塞腰鼓", "109.32,36.86"), keywords="停车场",
            radius_meters=3000, limit=10,
        ))
        assert client.calls[0][0] == "maps_around_search"
        assert client.calls[0][2] == "poi"
        assert client.sent == {
            "location": "109.32,36.86", "radius": "3000", "keywords": "停车场",
        }

    def test_around_search_omits_blank_keywords(self):
        """不带关键词就不发该参数（提供方是否吃空串无样本）。"""
        client = _StubClient(_pois())
        asyncio.run(_poi_adapter(client).search_around(_ref("安塞腰鼓")))
        assert "keywords" not in client.sent

    def test_around_search_requires_center_coordinates(self):
        client = _StubClient(_pois())
        with pytest.raises(HarnessRuntimeError) as excinfo:
            asyncio.run(_poi_adapter(client).search_around(_ref("安塞", coord=None)))
        _unavailable(excinfo.value, "poi")
        assert client.calls == []

    @pytest.mark.parametrize("radius", [0, 99, 50_001, "3000", True])
    def test_around_search_validates_radius(self, radius):
        client = _StubClient(_pois())
        with pytest.raises(HarnessRuntimeError) as excinfo:
            asyncio.run(_poi_adapter(client).search_around(
                _ref("安塞"), radius_meters=radius,
            ))
        assert excinfo.value.error.code is ErrorCode.VALIDATION_ERROR

    @pytest.mark.parametrize("limit", [0, 21, "10", True])
    def test_search_validates_limit(self, limit):
        client = _StubClient(_pois())
        with pytest.raises(HarnessRuntimeError) as excinfo:
            asyncio.run(_poi_adapter(client).search_keyword("停车场", limit=limit))
        assert excinfo.value.error.code is ErrorCode.VALIDATION_ERROR

    def test_keyword_search_arguments(self):
        client = _StubClient(_pois())
        asyncio.run(_poi_adapter(client).search_keyword("景区", city="延安"))
        assert client.calls[0][0] == "maps_text_search"
        assert client.sent == {
            "keywords": "景区", "city": "延安", "citylimit": True,
        }

    def test_keyword_search_without_city_omits_citylimit(self):
        """没有城市却限定城市，只会把结果限成空。"""
        client = _StubClient(_pois())
        asyncio.run(_poi_adapter(client).search_keyword("停车场"))
        assert client.sent == {"keywords": "停车场"}

    @pytest.mark.parametrize("keywords", ["", "   ", None, 7])
    def test_keyword_search_requires_keywords(self, keywords):
        client = _StubClient(_pois())
        with pytest.raises(HarnessRuntimeError) as excinfo:
            asyncio.run(_poi_adapter(client).search_keyword(keywords))
        assert excinfo.value.error.code is ErrorCode.VALIDATION_ERROR
        assert client.calls == []


# ── POI：检索结果映射 ───────────────────────────────────────────────────

class TestPoiSearchMapping:

    def test_real_search_sample_is_parsed(self):
        client = _StubClient(_pois(*REAL_SEARCH_POIS))
        result = asyncio.run(_poi_adapter(client).search_around(_ref("安塞")))
        assert result.capability.provider == _PROVIDER
        first, second = result.hits
        assert first.poi_id == "B0FFHP9G4M"
        assert first.name == "停车场(安塞区道路运输管理所东南)"
        assert first.address == "环城路与龙凤路交叉口西北100米"
        assert second.name == "杨家岭革命旧址"

    def test_hits_carry_no_coordinates_admin_or_distance(self):
        """检索面只给名单：坐标/行政区/距离**一律留空**，不得旁路自算。"""
        client = _StubClient(_pois(*REAL_SEARCH_POIS))
        result = asyncio.run(_poi_adapter(client).search_around(_ref("安塞")))
        for hit in result.hits:
            assert hit.longitude is None
            assert hit.latitude is None
            assert hit.admin_region == ""
            assert hit.straight_line_distance_meters is None

    def test_typecode_goes_to_category_code_not_category(self):
        client = _StubClient(_pois(*REAL_SEARCH_POIS))
        result = asyncio.run(_poi_adapter(client).search_around(_ref("安塞")))
        assert result.hits[0].category_code == "150906"
        assert result.hits[0].category == ""

    def test_multi_value_typecode_is_preserved_verbatim(self):
        """实测 ``110210|110204``：多值编码原样保留，不拆不译。"""
        client = _StubClient(_pois(*REAL_SEARCH_POIS))
        result = asyncio.run(_poi_adapter(client).search_around(_ref("安塞")))
        assert result.hits[1].category_code == "110210|110204"

    def test_photo_is_not_carried_into_the_contract(self):
        from Agent.domain.itinerary.travel_planning import PoiHit

        client = _StubClient(_pois(*REAL_SEARCH_POIS))
        result = asyncio.run(_poi_adapter(client).search_around(_ref("安塞")))
        assert "photo" not in PoiHit.__dataclass_fields__
        for hit in result.hits:
            assert "autonavi" not in repr(hit)

    def test_limit_truncates_locally_and_is_not_a_provider_parameter(self):
        """``limit`` 是本地截断，提供方没有该参数——不能宣称"最近的 N 个"。"""
        entries = [
            {"id": f"B{i}", "name": f"地点{i}", "address": "", "typecode": ""}
            for i in range(5)
        ]
        client = _StubClient(_pois(*entries))
        result = asyncio.run(_poi_adapter(client).search_around(
            _ref("安塞"), limit=2,
        ))
        assert len(result.hits) == 2
        assert "limit" not in client.sent

    def test_empty_pois_is_usable_with_no_hits(self):
        """搜到 0 条是"这一带确实没有"，不是"我们查不了"。"""
        client = _StubClient(_pois())
        result = asyncio.run(_poi_adapter(client).search_around(_ref("安塞")))
        assert result.hits == ()
        assert result.capability.is_usable

    @pytest.mark.parametrize("payload", [{}, {"pois": None}, {"pois": {}}])
    def test_missing_pois_list_fails_closed(self, payload):
        client = _StubClient(lambda name, arguments: payload)
        with pytest.raises(HarnessRuntimeError) as excinfo:
            asyncio.run(_poi_adapter(client).search_around(_ref("安塞")))
        _unavailable(excinfo.value, "poi")

    def test_malformed_entries_are_skipped_not_fatal(self):
        """残项无法被引用也无从展示，跳过——但不该拖垮整次检索。"""
        client = _StubClient(_pois(
            {"id": "", "name": "无标识"},
            {"id": "B1", "name": "  "},
            "not a dict",
            {"id": "B2", "name": "可用地点", "address": "某路1号"},
        ))
        result = asyncio.run(_poi_adapter(client).search_around(_ref("安塞")))
        assert [hit.poi_id for hit in result.hits] == ["B2"]

    def test_missing_optional_fields_degrade_to_empty(self):
        client = _StubClient(_pois({"id": "B1", "name": "只有名字"}))
        hit = asyncio.run(
            _poi_adapter(client).search_around(_ref("安塞"))
        ).hits[0]
        assert hit.address == ""
        assert hit.category_code == ""


# ── POI：详情映射 ───────────────────────────────────────────────────────

class TestPoiDetailMapping:

    def test_real_detail_sample_is_parsed(self):
        client = _StubClient(lambda name, arguments: dict(REAL_DETAIL))
        detail = asyncio.run(_poi_adapter(client).get_poi_detail("B0FFHP9G4M"))
        assert client.calls[0][0] == "maps_search_detail"
        assert client.sent == {"id": "B0FFHP9G4M"}
        hit = detail.hit
        assert hit.poi_id == "B0FFHP9G4M"
        assert (hit.longitude, hit.latitude) == ("109.324372", "36.863463")
        assert hit.admin_region == "延安市"
        assert hit.category == "交通设施服务;停车场;路边停车场"
        assert hit.address == "环城路与龙凤路交叉口西北100米"

    def test_detail_is_where_coordinates_come_from(self):
        """检索面查不到坐标、详情面有——这是"按需回填"设计的依据。"""
        adapter = _poi_adapter(_StubClient(lambda name, arguments: (
            {"pois": REAL_SEARCH_POIS} if name == "maps_text_search"
            else dict(REAL_DETAIL)
        )))
        search = asyncio.run(adapter.search_keyword("停车场"))
        detail = asyncio.run(adapter.get_poi_detail(search.hits[0].poi_id))
        assert search.hits[0].longitude is None
        assert detail.hit.longitude == "109.324372"

    def test_out_of_scope_fields_never_reach_the_contract(self):
        """价格/评分/营业时间/图片属平台事实范围外，提供方给了也不进契约。"""
        from Agent.domain.itinerary.travel_planning import PoiHit

        client = _StubClient(lambda name, arguments: dict(REAL_DETAIL))
        hit = asyncio.run(_poi_adapter(client).get_poi_detail("B"))
        assert hit.hit is not None
        for excluded in ("cost", "rating", "opentime2", "open_time", "photo",
                         "business_area", "alias"):
            assert excluded not in PoiHit.__dataclass_fields__

    @pytest.mark.parametrize("payload", [{}, REAL_DETAIL_NOT_FOUND],
                             ids=["empty-object", "real-not-found-sample"])
    def test_unknown_id_returns_usable_capability_with_no_hit(self, payload):
        """查无此 ID 是"提供方答复没有这条"，与"我们查不了"是两件事。

        实测形态是**成功返回 + 核心字段全空串**（不是错误），正好落在本模块
        "顶层无有效 ``id`` 即视为查无"的判据上。
        """
        client = _StubClient(lambda name, arguments: dict(payload))
        detail = asyncio.run(_poi_adapter(client).get_poi_detail("B_nope"))
        assert detail.hit is None
        assert detail.capability.is_usable

    @pytest.mark.parametrize("location", [
        None, "", "abc", "1,2,3", "109.32", "abc,36.86", "999,36.86",
        "109.32,91.0", 12345,
    ])
    def test_bad_location_degrades_to_no_coordinates(self, location):
        """提供方的脏坐标降级为"无坐标"，不报成我们的参数错误。"""
        payload = dict(REAL_DETAIL)
        payload["location"] = location
        client = _StubClient(lambda name, arguments: payload)
        hit = asyncio.run(_poi_adapter(client).get_poi_detail("B")).hit
        assert (hit.longitude, hit.latitude) == (None, None)
        assert hit.name == REAL_DETAIL["name"]

    def test_id_without_name_fails_closed_rather_than_claiming_not_found(self):
        """有 id 无名称是形态偏差，不能谎报"查无此 POI"。"""
        payload = dict(REAL_DETAIL)
        payload["name"] = "   "
        client = _StubClient(lambda name, arguments: payload)
        with pytest.raises(HarnessRuntimeError) as excinfo:
            asyncio.run(_poi_adapter(client).get_poi_detail("B"))
        _unavailable(excinfo.value, "poi")

    @pytest.mark.parametrize("poi_id", ["", "   ", None, 7])
    def test_blank_poi_id_is_a_validation_error(self, poi_id):
        client = _StubClient()
        with pytest.raises(HarnessRuntimeError) as excinfo:
            asyncio.run(_poi_adapter(client).get_poi_detail(poi_id))
        assert excinfo.value.error.code is ErrorCode.VALIDATION_ERROR
        assert client.calls == []

    def test_detail_without_typecode_has_empty_category_code(self):
        """详情面只给可读 ``type``，不给 ``typecode``——如实留空。"""
        client = _StubClient(lambda name, arguments: dict(REAL_DETAIL))
        hit = asyncio.run(_poi_adapter(client).get_poi_detail("B")).hit
        assert hit.category_code == ""
