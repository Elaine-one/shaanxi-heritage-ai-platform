# -*- coding: utf-8 -*-
"""高德 MCP adapter。

实现领域契约 :class:`RouteDistanceProvider` 与 :class:`PoiSearchProvider`。
厂商字段解析只在本模块发生；对外一律返回领域值对象，失败统一抛
:func:`provider_unavailable_error`（固定文案，不泄 key/URL/响应正文）。

**为什么不实现全部四个契约**：MCP 只补 REST 给不出的两件事——星形路网
测距、POI 检索。逆地理编码与天气经 MCP 拿到的是同一份数据，多写一份实现
不增加任何能力，故仍走既有 REST adapter（``amap_adapter``/
``weather_adapter``）。装配时按能力各取所长，不做"整条链路二选一"。
会话归属由装配方持有：本模块**不拥有、不关闭** ``AmapMcpClient``。

两条容易写错的地方（合起来是本模块存在的主要理由）：

1. **方向被迫反了**。``maps_distance`` 是"多起点 → 单终点"，而我们要的是
   "单起点 → 多终点"。塞进一次批量调用只能把候选放进 ``origins``、起点放进
   ``destination``，测出来是**回程**距离。路网距离不对称（单行线/匝道），
   故每条测量逐条标 ``DistanceDirection.REVERSE``，不冒充去程。要真去程就
   得按候选逐个调用，配额代价另算。
2. **按输入序号回填**。``maps_distance`` 只返回 ``origin_id``/``dest_id``
   （输入坐标的 1 基下标），**不返回坐标**。因此结果必须按该下标认回候选，
   测不出的那一条以 ``unavailable`` **占位**而不得省略——省略会让其后所有
   距离静默错位到另一个项目上，且没有任何可见症状。凡下标越界/重复/无法
   归属，整次调用 fail-closed：宁可报"测不了"，也不给一个看着合理的错数字。

**实测约束（高德 MCP 探针）**：

- ``maps_distance``：距离单位**米**、时长**秒**，且都是**字符串**；同一起终点
  上与 ``maps_direction_driving`` 相差约 0.7%（后端算法不同），故测距口径
  **只认 ``maps_distance`` 一个来源**，不混用。
- 检索面（``maps_around_search``/``maps_text_search``）每条结果只有
  ``id``/``name``/``address``/``typecode``/``photo``——**不带坐标、不带距离、
  不带行政区**，即使给了圆心和半径也一样。故检索结果无法排序远近。
- ``typecode`` 是**编码**且**可以是竖线分隔的多码**（如 ``110210|110204``），
  原样进 ``category_code``，与可读 ``category`` 分开存放。
- 详情面（``maps_search_detail``）才给出 ``location``（"经度,纬度"）、
  ``city``（行政区）与可读 ``type``（分号分隔），坐标与行政区从这里来。
  它同时返回 ``cost``/``rating``/``opentime2``/``open_time`` 等
  **平台事实范围外**的字段，契约无对应槽位，一律丢弃（写进来就会有机会被
  模型当平台已确认的事实复述）。
- **关键词检索会静默降级**：实测以非遗相关词在延安检索，返回的是人民公园、
  宝塔山一类泛景点，**没有一条是所要的非遗项目**——高德 POI 库里本就没有
  非遗项目（非遗由 heritage_db 承载）。本 adapter 无法修复该行为，调用方
  （工具层）必须如实告知"这是地图库的普通地点，不等于非遗项目"。

**验证状态**：``maps_distance`` 三种 ``type``、``maps_around_search``、
``maps_text_search``、``maps_search_detail``（含查无此 ID）均已实际调用过，
本模块没有"取自 schema、未实测"的分支。

三处实测形态值得单独记住：

- **直线口径的 ``duration`` 是 ``"0"`` 而不是缺席**。提供方对 ``type="0"``
  返回 ``{"distance":"32676","duration":"0"}``——若照驾车那套映射，就会得到
  "耗时 0 分钟"并被标成 ``confirmed``。契约里"直线不得携带时长"那条守卫
  正是为它准备的，故本模块对 ``straight_line`` **整体丢弃** ``duration``。
- **查无此 ID 是"成功 + 全空串"**，不是错误：``isError`` 为假，``id``/
  ``name``/``location`` 等全为 ``""``，且 ``cost``/``opentime2``/``rating``/
  ``open_time`` 四个键**直接缺席**（找到时有 13 键，查无时只有 9 键）。本模块
  的判据"顶层无有效 ``id`` 即视为查无"与该形态吻合。
- **单次 12 个 ``origins`` 可全量返回**（序号 1–12 齐全）。上限究竟多少未知，
  故 ``MAX_ORIGINS_PER_CALL`` 只取已实测通过的值——截断是静默的，赌大值会
  让尾部候选变成"测不出"而它们其实可测。
"""

from __future__ import annotations

import logging
from typing import Any, Sequence

from Agent.core.contracts import ErrorCode
from Agent.domain.itinerary.travel_planning import (
    DEFAULT_POI_LIMIT,
    DEFAULT_POI_RADIUS_METERS,
    CapabilityState,
    CapabilityStatus,
    DistanceBatch,
    DistanceDirection,
    DistanceMeasurement,
    InformationStatus,
    LocationRef,
    PoiDetail,
    PoiHit,
    PoiSearchResult,
    provider_unavailable_error,
    validate_poi_keywords,
    validate_poi_limit,
    validate_poi_radius,
    validate_transport_mode,
)
from Agent.infrastructure.travel.amap_mcp_client import AmapMcpClient
from Agent.core.contracts import HarnessRuntimeError

__all__ = [
    "AmapMcpDistanceAdapter",
    "AmapMcpPoiAdapter",
    "DISTANCE_TYPE_BY_MODE",
    "MAX_ORIGINS_PER_CALL",
]

_LOG = logging.getLogger(__name__)

#: 交通方式 → (``maps_distance`` 的 ``type``, 契约的测距口径 ``kind``)。
#:
#: 公共交通/高铁没有"路网距离"这一说，给球面直线并如实标 ``straight_line``：
#: 契约的两条守卫（直线不得带时长 + ``confirmed`` 必须同时有距离与时长）
#: 叠加后，直线**不可能**被标成已确认的路网距离，所以这个降级不会伪装成
#: 精确值。未列出的方式 fail-closed，不猜。
DISTANCE_TYPE_BY_MODE: dict[str, tuple[str, str]] = {
    "self_driving": ("1", "driving"),
    "charter": ("1", "driving"),
    "walking_transfer": ("3", "walking"),
    "public_transport": ("0", "straight_line"),
    "high_speed_rail": ("0", "straight_line"),
}

#: 单次 ``maps_distance`` 最多塞几个起点。取**已实测通过**的值（探针一次送
#: 12 个，12 条结果全回、序号齐全），不取"猜着更大更省调用"的值：上限究竟
#: 多少未知，而截断是静默的——超出被丢掉的那些会变成"测不出"，可它们其实
#: 可测，且没有任何报错提示。
MAX_ORIGINS_PER_CALL = 12


def _capability(provider: str) -> CapabilityStatus:
    """本模块只产出 ``available``：失败一律抛能力错误，不用返回值表态。"""
    return CapabilityStatus(state=CapabilityState.AVAILABLE, provider=provider)


def _parse_non_negative_int(value: object) -> int | None:
    """厂商数值字段解析（实测为字符串；非数值返回 None，不猜）。"""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if value >= 0 else None
    if isinstance(value, str):
        try:
            parsed = int(value.strip())
        except ValueError:
            return None
        return parsed if parsed >= 0 else None
    return None


def _non_blank(value: object) -> str:
    """厂商文本字段归一（非字符串/空白 → 空串，不编造占位）。"""
    return value.strip() if isinstance(value, str) else ""


def _coordinates(location: object) -> tuple[str, str] | None:
    """``"经度,纬度"`` → 坐标对；不合法返回 None。

    在构造 ``PoiHit`` **之前**自行校验，是为了不让提供方的数据问题变成我们的
    ``VALIDATION_ERROR``：``PoiHit`` 的守卫会抛"经纬度格式不合法"，那是把
    上游脏数据错报成调用方参数错。不合法就降级成"无坐标"——该 POI 的名称与
    地址仍然可用，只是测不了距。
    """
    if not isinstance(location, str):
        return None
    parts = location.split(",")
    if len(parts) != 2:
        return None
    longitude, latitude = parts[0].strip(), parts[1].strip()
    if not longitude or not latitude:
        return None
    try:
        lng_value, lat_value = float(longitude), float(latitude)
    except ValueError:
        return None
    if not (-180.0 <= lng_value <= 180.0 and -90.0 <= lat_value <= 90.0):
        return None
    return longitude, latitude


def _chunks(items: Sequence, size: int):
    for start in range(0, len(items), size):
        yield items[start:start + size]


class _AmapMcpAdapterBase:
    """共享底座：client 引用 + provenance。

    client 由装配方持有与关闭（见模块 docstring），本类不提供 ``aclose``
    ——提供它就会让人以为 adapter 拥有会话。
    """

    def __init__(self, client: AmapMcpClient) -> None:
        if not isinstance(client, AmapMcpClient):
            raise HarnessRuntimeError.from_error(
                code=ErrorCode.VALIDATION_ERROR, message="地图服务客户端缺失",
            )
        self._client = client

    @property
    def provider_name(self) -> str:
        """provenance 取自 client，与传输方式同源（不在 adapter 里另造一个）。"""
        return self._client.provider_name


class AmapMcpDistanceAdapter(_AmapMcpAdapterBase):
    """一对多真实路网测距（实现 :class:`RouteDistanceProvider`）。"""

    async def measure_distances(
        self, origin: LocationRef, destinations: Sequence[LocationRef], *,
        transport_mode: str,
    ) -> DistanceBatch:
        """测量起点到每个终点各自的距离（星形独立，不排程、不导航）。

        返回的 ``measurements`` 与 ``destinations`` **同序等长**：无坐标的
        终点、提供方没给出结果的终点，都以 ``unavailable`` 占位。
        """
        validate_transport_mode(transport_mode)
        mapping = DISTANCE_TYPE_BY_MODE.get(transport_mode)
        if mapping is None:
            # 未支持方式 fail-closed（与 REST 路线 adapter 同纪律），不猜口径。
            raise provider_unavailable_error(details={"capability": "distance"})
        type_code, kind = mapping

        candidates = tuple(destinations)
        if not candidates:
            # 空批量不碰网络，也不要求起点有坐标（没有要测的东西）。
            return DistanceBatch(
                capability=_capability(self.provider_name),
                origin=origin, transport_mode=transport_mode,
            )

        # 起点无坐标 → 整批无从测起（契约：起点未解析坐标时不得给出测量）。
        origin_coord = self._require_coord(origin)

        # 无坐标的候选直接留占位，不进请求——它们的下标仍要占住位置。
        measurements: list[DistanceMeasurement | None] = [None] * len(candidates)
        measurable: list[tuple[int, str]] = []
        for index, candidate in enumerate(candidates):
            coord = _location_coord(candidate)
            if coord is None:
                measurements[index] = _unavailable(candidate, kind)
                continue
            measurable.append((index, coord))

        for chunk in _chunks(measurable, MAX_ORIGINS_PER_CALL):
            results = await self._call_batch(
                [coord for _, coord in chunk], origin_coord, type_code,
            )
            for entry in results:
                index = self._resolve_index(entry, chunk)
                measurements[index] = _measurement(candidates[index], entry, kind)

        return DistanceBatch(
            capability=_capability(self.provider_name),
            origin=origin, transport_mode=transport_mode,
            measurements=tuple(
                item if item is not None else _unavailable(candidates[index], kind)
                for index, item in enumerate(measurements)
            ),
        )

    async def _call_batch(
        self, origins: Sequence[str], destination: str, type_code: str,
    ) -> list:
        """一次批量测距 → ``results`` 列表（形态偏差 fail-closed）。"""
        payload = await self._client.call_tool(
            "maps_distance",
            {
                # 参数是反的：候选当起点、起点当终点（见模块 docstring 第 1 条）。
                "origins": "|".join(origins),
                "destination": destination,
                "type": type_code,
            },
            capability="distance",
        )
        results = payload.get("results")
        if not isinstance(results, list):
            _LOG.warning("maps_distance 未返回 results 列表")
            raise provider_unavailable_error(details={"capability": "distance"})
        return results

    @staticmethod
    def _resolve_index(entry: object, chunk: Sequence[tuple[int, str]]) -> int:
        """把一条结果按 ``origin_id`` 认回**全局**候选下标。

        ``origin_id``/``dest_id`` 是输入坐标的 1 基下标而非坐标本身，这是唯一
        能把距离认回候选的凭据。**必须回查 ``chunk`` 取原下标**，不能拿
        ``下标 - 1`` 去索引本批坐标：无坐标的候选已被提前剔除，两者会错位
        ——而这正是整条链路要防的静默错位。

        下标越界、缺 ``dest_id``、``dest_id`` 不是 1（本次只送了一个终点）、
        无法归属，都 fail-closed：这类偏差意味着批量结果与我送出的候选已经
        不是一一对应，继续用就会把距离安到另一个项目上。
        """
        if not isinstance(entry, dict):
            _LOG.warning("maps_distance 结果项非对象")
            raise provider_unavailable_error(details={"capability": "distance"})
        if str(entry.get("dest_id", "")).strip() != "1":
            _LOG.warning("maps_distance 结果 dest_id 非 1")
            raise provider_unavailable_error(details={"capability": "distance"})
        raw = _parse_non_negative_int(entry.get("origin_id"))
        if raw is None or not 1 <= raw <= len(chunk):
            _LOG.warning("maps_distance 结果 origin_id 越界或缺失")
            raise provider_unavailable_error(details={"capability": "distance"})
        return chunk[raw - 1][0]

    @staticmethod
    def _require_coord(location: LocationRef) -> str:
        coord = _location_coord(location)
        if coord is None:
            raise provider_unavailable_error(details={"capability": "distance"})
        return coord


def _location_coord(location: object) -> str | None:
    """领域地点 → ``"经度,纬度"``；缺坐标返回 None（调用方决定占位还是失败）。"""
    if not isinstance(location, LocationRef):
        return None
    if location.longitude is None or location.latitude is None:
        return None
    return f"{location.longitude},{location.latitude}"


def _unavailable(destination: LocationRef, kind: str) -> DistanceMeasurement:
    """测不出的那一条：占位，且**不带任何数值**（契约硬约束）。"""
    return DistanceMeasurement(
        destination=destination, kind=kind,
        information_status=InformationStatus.UNAVAILABLE,
    )


def _measurement(
    destination: LocationRef, entry: dict, kind: str,
) -> DistanceMeasurement:
    """单条结果 → 契约测量（口径与方向逐条标明）。

    距离缺失/为 0 一律判为不可测：真实路网上一对**不同**地点之间不可能是
    0 米，把 0 报成"距离 0 公里"比报"测不出"更容易被当成事实。时长缺失但
    距离在 → ``estimated``（不能标 ``confirmed``：契约要求两者齐备）。
    ``straight_line`` 口径**丢弃时长**——球面直线推不出行车时间，契约也不
    允许它携带时长（提供方若给了也不采信）。
    """
    meters = _parse_non_negative_int(entry.get("distance"))
    if meters is None or meters <= 0:
        return _unavailable(destination, kind)
    seconds = _parse_non_negative_int(entry.get("duration"))
    if kind == "straight_line":
        # 球面直线对称，参数对调不影响结果，故如实标 FORWARD。
        return DistanceMeasurement(
            destination=destination, kind=kind,
            direction=DistanceDirection.FORWARD,
            distance_km=meters / 1000,
            information_status=InformationStatus.ESTIMATED,
        )
    if seconds is None:
        return DistanceMeasurement(
            destination=destination, kind=kind,
            direction=DistanceDirection.REVERSE,
            distance_km=meters / 1000,
            information_status=InformationStatus.ESTIMATED,
        )
    return DistanceMeasurement(
        destination=destination, kind=kind,
        direction=DistanceDirection.REVERSE,
        distance_km=meters / 1000,
        duration_minutes=round(seconds / 60),
        information_status=InformationStatus.CONFIRMED,
    )


class AmapMcpPoiAdapter(_AmapMcpAdapterBase):
    """POI 检索（实现 :class:`PoiSearchProvider`；周边/关键词/详情三件套）。

    检索面与详情面的字段面不同，这是本 adapter 最重要的行为约定：

    - ``search_around``/``search_keyword`` 返回的命中**没有坐标、没有行政区、
      没有距离**，且 ``maps_around_search`` 即使给了圆心和半径也不给距离——
      所以结果**不能按远近排序**，返回的只是提供方自己那份顺序里截断的前 N 条
      （``limit`` 是本地截断，不是"最近 N 个"）。工具层必须如实这么说。
    - 坐标/行政区/可读类别名从 ``get_poi_detail`` 取，**不自动回填**：一次检索
      放大成 N+1 次调用在免费版配额下代价过大，而"没坐标"本身就是提供方事实。
    """

    async def search_around(
        self, center: LocationRef, *, keywords: str = "",
        radius_meters: int = DEFAULT_POI_RADIUS_METERS,
        limit: int = DEFAULT_POI_LIMIT,
    ) -> PoiSearchResult:
        """以某点为圆心检索周边 POI（``keywords`` 为空即不限关键词）。"""
        keyword = validate_poi_keywords(keywords)
        radius = validate_poi_radius(radius_meters)
        capped = validate_poi_limit(limit)
        center_coord = _location_coord(center)
        if center_coord is None:
            # 无圆心谈不上"周边"；缺坐标归能力失败（与 REST _coord 同纪律）。
            raise provider_unavailable_error(details={"capability": "poi"})
        arguments: dict[str, Any] = {
            "location": center_coord, "radius": str(radius),
        }
        if keyword:
            # 空关键词就不带该参数：提供方是否接受空串无样本，不带最稳。
            arguments["keywords"] = keyword
        payload = await self._client.call_tool(
            "maps_around_search", arguments, capability="poi",
        )
        return PoiSearchResult(
            capability=_capability(self.provider_name),
            hits=self._hits(payload, capped),
        )

    async def search_keyword(
        self, keywords: str, *, city: str = "", limit: int = DEFAULT_POI_LIMIT,
    ) -> PoiSearchResult:
        """按关键词检索 POI（``city`` 为可选行政区限定，不替代关键词）。

        注意提供方行为：关键词命中不了时它会**静默退化成同城的泛景点**
        （实测以非遗相关词在延安检索，返回的全是普通景区）。本方法无从分辨
        "精确命中"与"降级泛化"，调用方不得把结果当作所要对象的确认。
        """
        keyword = validate_poi_keywords(keywords, required=True)
        capped = validate_poi_limit(limit)
        arguments: dict[str, Any] = {"keywords": keyword}
        admin = city.strip() if isinstance(city, str) else ""
        if admin:
            arguments["city"] = admin
            # 带城市就同时限定，否则"延安"只是个排序偏好而不是范围。
            arguments["citylimit"] = True
        payload = await self._client.call_tool(
            "maps_text_search", arguments, capability="poi",
        )
        return PoiSearchResult(
            capability=_capability(self.provider_name),
            hits=self._hits(payload, capped),
        )

    async def get_poi_detail(self, poi_id: str) -> PoiDetail:
        """按稳定 POI ID 取详情（查无此 ID 返回可用能力 + 空 ``hit``）。"""
        if not isinstance(poi_id, str) or not poi_id.strip():
            raise HarnessRuntimeError.from_error(
                code=ErrorCode.VALIDATION_ERROR, message="检索结果标识缺失",
            )
        payload = await self._client.call_tool(
            "maps_search_detail", {"id": poi_id.strip()}, capability="poi",
        )
        return PoiDetail(
            capability=_capability(self.provider_name),
            hit=self._detail_hit(payload),
        )

    def _hits(self, payload: dict, limit: int) -> tuple[PoiHit, ...]:
        """``{"pois":[...]}`` → 命中元组（按本地上限截断）。

        缺 ``pois`` 键是形态偏差（实测空结果也是 ``{"pois":[]}``）→ fail-closed；
        单条缺 ``id`` 或 ``name`` 则该条**无法被引用也无从展示**，跳过并记数
        ——整次检索不该因为其中一条残项而失败，但跳过的事实要留痕可查。
        """
        pois = payload.get("pois")
        if not isinstance(pois, list):
            _LOG.warning("地图检索未返回 pois 列表")
            raise provider_unavailable_error(details={"capability": "poi"})
        hits: list[PoiHit] = []
        skipped = 0
        for entry in pois:
            hit = self._search_hit(entry)
            if hit is None:
                skipped += 1
                continue
            hits.append(hit)
        if skipped:
            _LOG.warning("地图检索跳过 %d 条无标识或无名结果", skipped)
        return tuple(hits[:limit])

    @staticmethod
    def _search_hit(entry: object) -> PoiHit | None:
        """检索项 → 契约命中（无坐标/无行政区/无距离，如实留空）。"""
        if not isinstance(entry, dict):
            return None
        poi_id, name = _non_blank(entry.get("id")), _non_blank(entry.get("name"))
        if not poi_id or not name:
            return None
        return PoiHit(
            poi_id=poi_id, name=name,
            category_code=_non_blank(entry.get("typecode")),
            address=_non_blank(entry.get("address")),
        )

    @staticmethod
    def _detail_hit(payload: dict) -> PoiHit | None:
        """详情 → 契约命中；顶层无有效 ``id`` 视为"查无此 POI"。

        查无此 ID 的返回形态**无样本**，此处按"没有 id 就是没有这条"处理。
        有 id 却无 name 是形态偏差（不是"查无"），fail-closed 而非谎报查无。

        ``cost``/``rating``/``photo`` 等字段仍丢弃；营业时间接住原文进
        ``opening_hours``（优先 ``opentime2`` 全文，缺失时用 ``open_time``
        简写），仅供落稿时排程核对，不作平台已确认事实。
        """
        poi_id = _non_blank(payload.get("id"))
        if not poi_id:
            return None
        name = _non_blank(payload.get("name"))
        if not name:
            _LOG.warning("地图详情有 id 但无名称")
            raise provider_unavailable_error(details={"capability": "poi"})
        coords = _coordinates(payload.get("location"))
        longitude, latitude = coords if coords is not None else (None, None)
        return PoiHit(
            poi_id=poi_id, name=name,
            category=_non_blank(payload.get("type")),
            address=_non_blank(payload.get("address")),
            admin_region=_non_blank(payload.get("city")),
            opening_hours=(
                _non_blank(payload.get("opentime2"))
                or _non_blank(payload.get("open_time"))),
            longitude=longitude, latitude=latitude,
        )
