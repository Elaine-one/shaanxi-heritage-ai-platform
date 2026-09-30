# -*- coding: utf-8 -*-
"""地点/交通事实编排与行程时间轴装配（B07-C11-E；C51 模型分日）。

定位：``ItineraryPlanner`` 协议的领域内实现。生产显式注入模型分日回调，
由模型决定顺序、分组、节奏与留白；未装配回调的直接调用保留旧策略。
模型失败不回落旧算法。全部交通和地点事实来自
注入端口（地点解析/路线 provider + 非遗地点事实源读取器 + 知识库补足
来源），引擎不读取环境变量、不调用 HTTP、不编造任何数据。

编排规则（对齐批次产品规则）：

1. 项目池（C44 校准）：手选项目优先；无手选时收藏作为自主推荐候选，
   不按每日目标密度从知识库补满项目。
2. 地点事实：先读 ``HeritageLocationReader``；有坐标直接进入路线计算
   （来源如实承载事实源 provenance，``LocationSource.HERITAGE_DB``）；
   无坐标（region 粒度）必须先经 ``GeocodingProvider``
   解析——歧义（pending_confirmation）不得任选，不可解析不得伪造，
   均落入 ``ItineraryPendingItem``（可见可确认）；
3. 先查询一种地理顺序作为参考，模型可重排，重排后重新查询真实交通；
4. 生产分日由模型提出并经一次实际负荷反馈修订；旧顺延/截断算法
   仅为无模型直接调用的兼容策略，不能暗中修改模型安排；
5. 行程段数值仅来自 ``RouteProvider``；能力缺席或失败时行程段以
   ``unavailable`` 承载（无数值）并生成待确认项——不得编造；
6. 天气：返程排程完成后逐日查询；游览日用首停靠，留白日参考上一
   停靠区域，无停靠的返程日用抵达地。窗口标注归属与参考含义；
   不可用生成待确认项，不影响行程结构；
7. 事实缺口不阻塞整体：可解析项目照常成行，缺口项目进入待确认项；
   全部项目受阻时返回 ``days=()`` 的 blocked 候选（调用方据实呈现，
   不得伪造成成功或失败）。

B07-C20 增补（让候选「像一份行程」）：

8. **内容事实**：``HeritageProfileReader`` 可用时批量读取项目公开内容
   （级别/批次/简介/价值/特色/历史/传承人/保护措施/相关作品/存续状况/
   站内媒体路径）挂到候选顶层 ``profiles``——内容属**呈现增强**：读取
   缺席或失败只使该项目无内容，不生成待确认项、不影响排程结构；
9. **C44 替代知识库补足**：不再按每日目标密度增加项目；兼容装配参数
   暂保留，生成路径不读取其数据。
10. **模型分日**：消费真实交通参考，不采用 ``MAX_STOPS_PER_DAY`` 配额；
11. **单日时间轴**：由模型出发时刻/建议体验时长 + 真实行车时长
    装配 ``ItineraryDay.blocks``，模型每日说明进入 ``ItineraryDay.theme``；
    无模型直接调用才使用旧固定时刻/类别参考——计划性时段一律标注
    ``needs_confirmation``（是排程建议，不是现场事实）。

**不得编造的红线不变**：开放时间、门票、展演场次、预约要求、住宿
在事实源中不存在，一律不进候选与报告（以固定文案的待确认项如实呈现）。

B07-C37 增补（用餐落点：把"编造"换成"检索"）：

13. **用餐落点**：``PoiSearchProvider`` 可用时，在**当日排程经过的地点**
    附近按固定半径检索餐饮 POI，把命中的**店名**写进午餐时段块的
    ``label``，让模型与用户拿到的是**检索到的真实店名**而不是凭记忆编的
    名字。三条纪律（缺一条即越线）：
    - **照单全收**：检索结果不含距离（见 C34 契约），故**不排序、不声称
      "最近"、不写距离**——只按提供方返回顺序取前 N 个并如实列出；
    - **无命中即保持原样**：不写"附近没有餐厅"（无命中 ≠ 附近无餐厅）；
      POI 能力缺席或失败同样退回原占位文案，**不生成待确认项**（餐饮食宿
      本就在红线之外，它只是"锦上添花"，不是缺口）；
    - 仍然标 ``needs_confirmation`` 且措辞带"检索所得、请自行确认"——
      **检索得到 ≠ 推荐**，与 ``narration.unverified`` 的语义一致。
    住宿**仍然不做**：本项只覆盖当日可达的用餐落点，不给"住哪"任何建议。

B07-C33 增补（查询面复用同一份距离口径）：

12. **邻近排序**：``rank_by_distance`` 把候选地点按球面距离排成
    ``NearbyRanking``——种子必须有精确坐标（否则 fail-closed），缺坐标的
    候选单列 ``unrankable``，由调用方如实交代"无法计算"而不是"很远"。
    本函数不改变规划器行为，只是把同一 haversine 口径公开给模型侧只读
    查询面，避免出现第二套距离实现。

取消语义：``cancel_check`` 在外部调用点之间触发（协作式取消）；
``CancelledError`` 原样穿透（不重试、不吞掉）。
"""

from __future__ import annotations

import dataclasses
import math
import uuid
from Agent.domain.itinerary.meal_context import meal_search_center
from Agent.domain.itinerary.day_allocation import DayAllocationPolicy, allocate_by_workload
from Agent.domain.itinerary.return_planning import query_return_leg, needs_return_day
from Agent.domain.itinerary.return_planning import attach_supported_return
from Agent.domain.itinerary.route_focus import validate_focus_ids
from Agent.domain.itinerary.travel_load import (
    MAX_TRAVEL_MINUTES_PER_DAY, daily_travel_minutes, travel_load_problems,
)
from dataclasses import dataclass, replace
from datetime import date, timedelta
from typing import Callable, Mapping, Protocol, Sequence, runtime_checkable

from Agent.core.contracts import ErrorCode, utc_now
from Agent.domain.planning_draft.planning import PlanningDraft, validate_heritage_id
from Agent.domain.itinerary.travel_planning import (
    CandidateItinerary,
    CapabilityState,
    HeritageLocationReader,
    HeritageProfileReader,
    HeritageProjectLocation,
    InformationStatus,
    ItineraryDay,
    ItineraryLeg,
    ItineraryPendingItem,
    ItineraryStop,
    ItineraryTimeBlock,
    LocationPrecision,
    LocationRef,
    RouteProvider,
    TradeOffNote,
    TransitOption,
    TransitProvider,
    WeatherProvider,
    WeatherWindow,
    provider_unavailable_error,
    validate_transport_mode,
    items_from_stops_and_blocks,
)
from Agent.core.contracts import HarnessRuntimeError

__all__ = [
    "KnowledgeFillSource",
    "MAX_STOPS_PER_DAY",
    "MAX_TRAVEL_MINUTES_PER_DAY",
    "DAY_START_TIME",
    "DeterministicItineraryPlanner",
    "NearbyRanking",
    "rank_by_distance",
]


# ── 知识库补足来源协议（已发布非遗项目 ID；实现方属 infrastructure） ──────

@runtime_checkable
class KnowledgeFillSource(Protocol):
    """知识库补足来源：提供可补足的已发布 heritage_id 列表（确定性序）。"""

    async def list_published_heritage_ids(self) -> tuple[str, ...]:
        """返回已发布项目稳定 ID（升序；实现方保证只读）。"""
        ...  # pragma: no cover


#: 每日负荷上限（确定性常数；不做环境变量配置）。
MAX_STOPS_PER_DAY = 4

#: 单日行程的起始时刻假设（排程参考值；写入候选假设说明）。
DAY_START_TIME = "09:00"
_DAY_START_MINUTES = 9 * 60

#: 午餐时段（计划性时段）。B07-C37 起：店名**不再由平台编造**，而是由
#: ``PoiSearchProvider`` 检索当日途经地点附近的真实 POI 填入；能力缺席时
#: 退回纯时段（见模块 docstring 第 13 条的三条纪律）。
_LUNCH_START_MINUTES = 12 * 60
_LUNCH_MINUTES = 60

#: 用餐 POI 检索参数（B07-C37；确定性常数，不做环境变量配置）。
#: 半径与条数取 ``PoiSearchProvider`` 契约的默认值；条数同时受"照单全收"
#: 约束——超出这个数的其余命中一律丢弃，**不排序**（检索结果无距离）。
_MEAL_POI_RADIUS_METERS = 3000
_MEAL_POI_LIMIT = 3
#: 检索关键词（契约上限 32 字符；留空会退化成泛景点，故必须给）。
#:
#: 选 ``地方菜`` 是**真机实测逐词比对后**的结论（咸阳市区同一坐标
#: 108.706/34.329、同半径同条数）：
#:
#: ============== ====================================================
#: 关键词         命中质量
#: ============== ====================================================
#: ``餐厅``       国贸大酒店宴会中餐厅、希尔顿酒店自助餐厅、…
#: ``中餐``       国贸大酒店宴会中餐厅、时代王朝大酒店-御宴厅、…
#: ``地方菜``     老米家泡馍、胖虎烧烤·江湖菜、渔匠重庆麻辣烤鱼
#: ``非遗美食``   命中带"非遗"标记的门店，但**可能静默降级**
#: ============== ====================================================
#:
#: 两个要点：
#:
#: 1. ``餐厅``/``中餐`` 这类**宽泛词**在市中心商圈会大量命中**酒店宴会厅与
#:    自助餐厅**——对游客没有参考价值。这不是坐标问题（同一坐标下换词即
#:    消失），是分类目下酒店餐饮权重高。
#: 2. ``非遗美食`` 命中最贴题，但**不采用**：``search_keyword`` 命中不了时
#:    高德会**静默退化成同城泛景点**（C34 契约已记实测），一个"贴题但可能
#:    悄悄变成景点列表"的关键词，风险高于收益。
#:
#: 残余风险如实交代：``地方菜`` 在某些以酒店为主的商圈仍可能混进酒店餐饮，
#: 本引擎**不做二次过滤**（见 :meth:`_attach_meal_pois` 的照单全收纪律），
#: 命中内容一律标"未经核实"。
_MEAL_POI_KEYWORD = "地方菜"

#: 午餐块的两种 ``label``（B07-C37）。能力缺席用前者（**不声称**附近有或
#: 没有餐厅）；检索有命中用后者，明说"检索所得、请自行确认"——检索得到
#: 不等于推荐，与 ``narration.unverified`` 的语义口径一致。
_MEAL_LABEL_PLAIN = "午餐时段（建议在行程沿线自行安排）"
_MEAL_LABEL_TEMPLATE = "午餐时段 · 附近检索所得（未经核实，请自行确认）：{}"

#: 平台建议停留时长（按项目类别推导的**排程参考值**，非现场事实）。
#: 未命中类别即 ``_DEFAULT_VISIT_MINUTES``。
_VISIT_MINUTES_BY_CATEGORY = {
    "传统技艺": 90,
    "传统美术": 75,
    "传统戏剧": 75,
    "传统音乐": 60,
    "传统舞蹈": 60,
    "曲艺": 60,
    "民俗": 60,
    "民间文学": 45,
}
_DEFAULT_VISIT_MINUTES = 60


# ── 内部中间态 ───────────────────────────────────────────────────────────

class _PlannedStop:
    """排程中间态：停靠点 + 坐标 + 聚类键（引擎内部；不持久化）。"""

    __slots__ = ("stop", "longitude", "latitude", "cluster")

    def __init__(self, stop: ItineraryStop, longitude: float,
                 latitude: float, cluster: str) -> None:
        self.stop = stop
        self.longitude = longitude
        self.latitude = latitude
        self.cluster = cluster


# ── 固定文案（确定性；不含 provider 名/URL/异常正文） ────────────────────

_ASSUMPTION_DATE = "出发日期为规划基准（默认次日），可随时修改后重新生成"
_ASSUMPTION_ROUTE = "行程距离与时长为地图服务估算，实际以出行当日路况为准"
_ASSUMPTION_UNDECIDED = "出行方式未确定，路线与时长暂按自驾估算，可确定后重新生成"
_ASSUMPTION_SCHEDULE = (
    "每日时刻为排程参考：由固定出发时刻（" + DAY_START_TIME + "）+ 地图服务"
    "行车时长 + 平台建议停留时长推导，不是现场公示的开放时间或场次"
)
_PENDING_FIELD_NOTICE = (
    "项目开放时间、门票与展演场次不在平台事实范围内，"
    "出行前请以官方渠道公示为准"
)
_TRADEOFF_DROPPED = "「{name}」与行程天数或每日负荷限制冲突，本次未纳入"
_TRADEOFF_REORDERED = "为减少绕行，已按路线方向调整「{cluster}」内停靠顺序"
_PENDING_MISSING = "「{name}」暂缺地点事实，本次未安排进行程"
_PENDING_AMBIGUOUS = (
    "「{name}」的地点存在 {count} 个候选位置，"
    "请在对话中进一步说明后再重新生成"
)
_PENDING_UNRESOLVABLE = "「{name}」的地点暂未能解析为确切位置，本次未安排进行程"
_PENDING_GEO_UNAVAILABLE = "地点解析能力暂不可用，部分项目未能安排进行程"
_PENDING_ROUTE_UNAVAILABLE = "路线估算能力暂不可用，行程段暂无距离与时长数据"
_PENDING_WEATHER_UNAVAILABLE = "天气信息暂不可用，无法提供行程期间天气参考"
_PENDING_TRANSIT_UNAVAILABLE = "交通可达性信息暂不可用，无法提供出发交通方式参考"
_TRADEOFF_TRANSPORT_UNREACHABLE = (
    "所选出行方式在出发段暂未查询到可行方案，"
    "可核实后调整出行方式或重新生成"
)


# ── 几何辅助（纯函数；不依赖任何 SDK） ───────────────────────────────────

_EARTH_RADIUS_KM = 6371.0


def _dedupe(values: Sequence[str]) -> list[str]:
    """保持首次出现顺序去重（确定性）。"""
    seen: set[str] = set()
    result: list[str] = []
    for value in values:
        if value not in seen:
            seen.add(value)
            result.append(value)
    return result


def _format_time(minutes: int) -> str:
    """当日分钟偏移 → ``HH:MM``（跨零点按 24:xx 续排写法，不伪造日期）。"""
    return f"{minutes // 60:02d}:{minutes % 60:02d}"


def _parse_time(value: str) -> int:
    hours, minutes = value.split(":")
    return int(hours) * 60 + int(minutes)


def _distance_km(lon1: float, lat1: float, lon2: float, lat2: float) -> float:
    """两坐标球面距离（km；haversine，仅用于确定性排序，不作为展示数据）。"""
    lon1_r, lat1_r = math.radians(lon1), math.radians(lat1)
    lon2_r, lat2_r = math.radians(lon2), math.radians(lat2)
    dlat, dlon = lat2_r - lat1_r, lon2_r - lon1_r
    a = (
        math.sin(dlat / 2) ** 2
        + math.cos(lat1_r) * math.cos(lat2_r) * math.sin(dlon / 2) ** 2
    )
    return 2 * _EARTH_RADIUS_KM * math.asin(math.sqrt(a))


# ── 邻近排序（B07-C33：模型侧只读查询面复用同一份距离口径） ──────────────

@dataclass(frozen=True)
class NearbyRanking:
    """邻近排序结果：可计算距离的候选 + 因缺坐标无法参与排序的候选。

    ``unrankable`` 必须由调用方如实交代：缺坐标不是「很远」。把这类候选
    并按距离呈现，等于把未知伪装成已知。
    """

    ranked: tuple[tuple[HeritageProjectLocation, float], ...] = ()
    unrankable: tuple[HeritageProjectLocation, ...] = ()


def rank_by_distance(
    seed: HeritageProjectLocation,
    candidates: Sequence[HeritageProjectLocation],
    *,
    limit: int,
    max_distance_km: float | None = None,
) -> NearbyRanking:
    """把候选地点按球面距离排在种子之后（确定性；不编造距离）。

    前置条件：``seed`` 必须带精确坐标。种子只有地区粒度时**无从计算
    距离**——本函数 fail-closed（而不是返回空结果冒充"附近没有"），
    调用方须先如实回答"该项目只有地区信息，给不出距离"。

    排序键为 ``(距离 km, heritage_id)``：同输入必得同输出，距离并列
    （同坐标）时不依赖候选的传入顺序。``seed`` 自身不参与排序。
    ``max_distance_km`` 为筛选上限（含边界）。
    """
    if seed.precision is not LocationPrecision.EXACT \
            or seed.longitude is None or seed.latitude is None:
        raise HarnessRuntimeError.from_error(
            code=ErrorCode.VALIDATION_ERROR,
            message="缺少精确坐标，无法计算邻近距离",
        )
    seed_lon, seed_lat = float(seed.longitude), float(seed.latitude)
    pairs: list[tuple[HeritageProjectLocation, float]] = []
    unrankable: list[HeritageProjectLocation] = []
    for candidate in candidates:
        if candidate.heritage_id == seed.heritage_id:
            continue
        if candidate.precision is not LocationPrecision.EXACT \
                or candidate.longitude is None or candidate.latitude is None:
            unrankable.append(candidate)
            continue
        distance = _distance_km(
            seed_lon, seed_lat,
            float(candidate.longitude), float(candidate.latitude),
        )
        if max_distance_km is not None and distance > max_distance_km:
            continue
        pairs.append((candidate, distance))
    pairs.sort(key=lambda item: (item[1], item[0].heritage_id))
    return NearbyRanking(
        ranked=tuple(pairs[:max(limit, 0)]), unrankable=tuple(unrankable),
    )


# ── 规划引擎 ─────────────────────────────────────────────────────────────

class DeterministicItineraryPlanner:
    """事实编排器（名称保留兼容；生产分日回调由组合根显式注入）。

    依赖缺席不静默切换、不隐式 fallback：地点事实读取器缺席直接抛统一
    能力错误（无法诚实生成任何行程）；地点解析/路线/天气缺席以
    unavailable 标记 + 待确认项如实承载。
    """

    def __init__(
        self, *,
        heritage_location_reader: HeritageLocationReader | None,
        route_provider: RouteProvider | None = None,
        weather_provider: WeatherProvider | None = None,
        transit_provider: TransitProvider | None = None,
        geocoding_provider=None,
        knowledge_fill_source: KnowledgeFillSource | None = None,
        heritage_profile_reader: HeritageProfileReader | None = None,
        poi_provider=None,
    ) -> None:
        self._reader = heritage_location_reader
        self._routes = route_provider
        self._weather = weather_provider
        self._transit = transit_provider
        self._geocoding = geocoding_provider
        # 兼容已存在的组合根参数；不再用于自动填充（C44）。
        self._profiles = heritage_profile_reader
        # B07-C37：用餐 POI 检索（可选增量；未装配时午餐块保持纯时段）。
        # 刻意**不打类型注解**：``PoiSearchProvider`` 是 C34 新增的领域协议，
        # 引擎此前不引用它——用 duck typing 保持这两个模块的解耦，加注解
        # 会把"引擎依赖 C34 契约"变成硬耦合。
        self._poi = poi_provider

    async def plan_itinerary(
        self, draft: PlanningDraft, *, origin: LocationRef,
        transport_mode: str, itinerary_id: str | None = None,
        cancel_check: Callable[[], None] | None = None,
        origin_pending: Sequence[ItineraryPendingItem] = (),
        origin_note: str = "",
        focus_ids: Sequence[str] | None = None,
        day_planner=None,
    ) -> CandidateItinerary:
        """基于已就绪草稿生成候选行程（不写草稿、不推进状态）。

        ``origin_pending``：调用方解析出发地产生的待确认项（歧义/不可
        解析/能力不可用）——出发地无坐标时本方法落 blocked 候选
        （``days=()``），这些说明随候选如实呈现（不静默丢弃、不编造）。
        ``origin_note``：调用方对出发地做的判定说明（如「西安」按行政区
        层级与行程省份判定为「陕西省西安市」）——写入假设说明，让判定
        依据可见可复核，而不是静默替用户决定。
        ``transport_mode="undecided"`` 按自驾估算并在假设中显式声明。
        """
        validate_transport_mode(transport_mode)
        if cancel_check:
            cancel_check()
        if self._reader is None:
            raise provider_unavailable_error(details={"capability": "itinerary"})

        entries = draft.requirements.entries
        travel_days = self._travel_days(entries)
        has_coords = origin.longitude is not None and origin.latitude is not None
        # "undecided" 不编造用户未确认的选择：仅按自驾估算数值，
        # 候选假设中显式声明（用户确定方式后可重新生成）。
        estimate_mode = (
            "self_driving" if transport_mode == "undecided" else transport_mode
        )

        # 1) 项目池：手动勾选 > 其余收藏（确定性序）与地点事实。
        base_pool = await self._preference_pool(draft)
        if focus_ids is not None:
            selected = set(validate_focus_ids(draft, focus_ids))
            base_pool = tuple(item for item in base_pool if item[0] in selected)
        facts = await self._reader.read_locations([h for h, _ in base_pool])
        if cancel_check:
            cancel_check()

        # C44：候选供给与用户指定主线区分，不按天数从知识库补满。
        pool = base_pool

        # 2) 地点事实 → 可路由停靠点；缺口进待确认项。
        pending: list[ItineraryPendingItem] = []
        if not pool:
            pending.append(ItineraryPendingItem(
                kind="other",
                reason="尚无可路由的项目候选，请继续查找符合兴趣的真实到访地点，不必强制逐项勾选",
            ))
        planned: list[_PlannedStop] = []
        geo_pending_recorded = False
        for heritage_id, priority in pool:
            fact = facts.get(heritage_id)
            if fact is None:
                pending.append(ItineraryPendingItem(
                    kind="missing_location",
                    reason=_PENDING_MISSING.format(name=heritage_id),
                    heritage_id=heritage_id,
                ))
                continue
            if fact.longitude is not None and fact.latitude is not None:
                location = LocationRef(
                    raw_text=fact.name, name=fact.name,
                    longitude=fact.longitude, latitude=fact.latitude,
                    admin_region=fact.region,
                    precision=LocationPrecision.EXACT,
                    # provenance 如实承载事实源（不得默认 user_input）。
                    source=fact.source,
                )
            else:
                if self._geocoding is None:
                    if not geo_pending_recorded:
                        pending.append(ItineraryPendingItem(
                            kind="provider_unavailable",
                            reason=_PENDING_GEO_UNAVAILABLE,
                            heritage_id=heritage_id,
                        ))
                        geo_pending_recorded = True
                    continue
                location = await self._resolve_project_location(fact, pending)
                if location is None:
                    continue
            planned.append(_PlannedStop(
                stop=ItineraryStop(
                    heritage_id=heritage_id, location=location,
                    preference_priority=priority,
                    visit_note=(
                        "项目地点来自业务事实库" if fact.longitude is not None
                        else "项目地点经地图服务解析确认"
                    ),
                    information_status=InformationStatus.CONFIRMED,
                ),
                longitude=float(location.longitude),
                latitude=float(location.latitude),
                cluster=location.admin_region.strip() or fact.region,
            ))

        if not planned or not has_coords:
            # blocked 候选：无可成行项目（或出发地未解析）→ days=() + 待确认。
            # 无可成行行程即无出发交通查询对象，不发起 transit 调用。
            return self._assemble(
                draft, origin=origin, days=(), legs=(),
                pending=(*origin_pending, *pending),
                tradeoffs=(), weather=(), itinerary_id=itinerary_id,
                undecided=transport_mode == "undecided",
            origin_note=origin_note,
            )

        # 2.5) 项目内容事实（B07-C20；呈现增强，缺席/失败不阻塞排程）。
        profile_map = await self._read_profiles(
            [item.stop.heritage_id for item in planned],
        )

        # 3) 簇级方向贪婪最近邻 + 簇内贪心重排（取舍可见）。
        ordered, reorder_notes = self._order_stops(
            planned, origin_lon=float(origin.longitude),
            origin_lat=float(origin.latitude),
        )

        # 4) 行程段数值（全序列；能力缺席/失败 → unavailable + 待确认）。
        legs, route_pending = await self._build_legs(
            origin, ordered, estimate_mode, cancel_check,
        )
        pending.extend(route_pending)

        # 4.5) 出发段交通可达性（增强参考维度；缺席不查询、失败不阻塞）。
        transit_tradeoffs = []

        # 生产有模型时由模型决定分日；旧算法仅供未装配模型的直接调用。
        model_days = None
        if day_planner is not None:
            from Agent.domain.itinerary.model_day_plan import arrange_model_days
            model_days, ordered, daily_stops, legs, return_leg, model_pending = await arrange_model_days(
                day_planner, draft=draft, origin=origin, ordered=ordered, legs=legs,
                facts=facts, day_count=travel_days, mode=estimate_mode,
                routes=self._routes, build_legs=self._build_legs,
                visit_minutes=self._visit_minutes, cancel_check=cancel_check,
                initial_pending=route_pending,
            )
            # 初始路线只是输入参考；最终路线的状态才是持久化事实。
            pending = [item for item in pending if item not in route_pending]
            pending.extend(model_pending)
            kept = len(ordered)
            tradeoffs = list(transit_tradeoffs)
        else:
            kept, daily_stops, tradeoffs = self._allocate_days(
                ordered, travel_days, legs, cancel_check, entries=entries, facts=facts,
            )
            tradeoffs = reorder_notes + tradeoffs + transit_tradeoffs
            all_outbound_legs = legs
            legs = legs[:kept]
            return_leg = None
        if kept and model_days is None:
            return_leg = await query_return_leg(self._routes, ordered[kept - 1].stop.location,
                                               origin, estimate_mode, cancel_check)
            if travel_days > 1 and needs_return_day(daily_stops, legs, return_leg):
                kept, daily_stops, return_tradeoffs = self._allocate_days(
                    ordered, travel_days - 1, all_outbound_legs, cancel_check,
                    entries=entries, facts=facts,
                )
                daily_stops.append([])
                tradeoffs = reorder_notes + return_tradeoffs + transit_tradeoffs
                legs = all_outbound_legs[:kept]
                if kept:
                    return_leg = await query_return_leg(self._routes, ordered[kept - 1].stop.location,
                                                       origin, estimate_mode, cancel_check)

        # 首站由模型最终顺序决定，交通参考不得指向旧首站。
        transit_options, transit_pending, transit_tradeoffs = await self._origin_transit(
            origin, ordered[:kept], transport_mode, cancel_check,
        )
        pending.extend(transit_pending)
        tradeoffs += transit_tradeoffs

        # 6) 行程日期（缺省派生；无基准不伪称日期）。
        daily = self._daily_with_dates(daily_stops, entries)

        # 天气在返程落点确定后查询，覆盖留白日和返程日。

        # 7.5) 单日时间轴与当日主题（排程参考；非现场事实，见模块头注）。
        schedules = self._build_schedules(daily, legs, facts, model_days=model_days)

        # 7.6) 用餐落点（B07-C37）：把午餐块补上**检索所得**的真实店名。
        # 单独一轮，因为排程是同步的而 POI 检索是异步的；能力缺席/失败/
        # 无命中一律保持纯时段（不生成待确认项，见模块 docstring 第 13 条）。
        #
        # **刻意保持逐日串行**：各日之间本无依赖，用 `asyncio.gather` 并发
        # 可把 N 次 MCP 往返压成一次——但那要在领域层引入 `asyncio` 顶层
        # import，而领域层的 import 白名单
        # （`test_domain_imports_within_allowlist`）是刻意收紧到 12 个模块
        # 的架构边界，不该为了本项的性能优化去放宽它。串行的代价是 N 天
        # 行程叠加 N 次往返（典型 2–5 天，可接受）。若日后确需并发，应作为
        # 独立批次评估白名单调整，而不是在这里顺手改。
        schedules = [
            (theme, await self._attach_meal_pois(blocks, stops, cancel_check))
            for (theme, blocks), (stops, _plan_date) in zip(schedules, daily)
        ]

        days = tuple(
            ItineraryDay(
                day_index=index + 1,
                items=items_from_stops_and_blocks(
                    stops, blocks, id_seed=f"{draft.draft_id}:day:{index + 1}",
                ),
                plan_date=plan_date, theme=theme,
            )
            for index, ((stops, plan_date), (theme, blocks))
            in enumerate(zip(daily, schedules))
        )
        ordered_items = [
            item for day in days for item in day.items
            if item.kind == "heritage" and item.location_ref is not None
        ]
        # Route providers return equivalent LocationRef objects reconstructed
        # from their own response; object/value equality is too brittle as an
        # association key. Match the verified endpoint identity to the ordered
        # work-draft items and retain the activity IDs in the persisted leg.
        def location_key(location):
            if location is None:
                return None
            return (
                location.name.strip().casefold(),
                str(location.longitude or "").strip(),
                str(location.latitude or "").strip(),
            )

        location_to_ids = {}
        for item in ordered_items:
            location_to_ids.setdefault(location_key(item.location_ref), []).append(item.activity_id)
        adjacent_pairs = set()
        previous_id = None
        for item in ordered_items:
            adjacent_pairs.add((previous_id, item.activity_id))
            previous_id = item.activity_id
        linked_legs = []
        for leg in legs:
            source_key = location_key(leg.from_location)
            destination_key = location_key(leg.to_location)
            from_id = None if source_key == location_key(origin) else next(
                iter(location_to_ids.get(source_key, ())), None,
            )
            to_id = next(iter(location_to_ids.get(destination_key, ())), None)
            pair = (from_id, to_id)
            if to_id is not None and pair in adjacent_pairs:
                linked_legs.append(replace(
                    leg, from_activity_id=from_id, to_activity_id=to_id,
                ))
        legs = tuple(linked_legs)
        pending.extend(ItineraryPendingItem(kind="other", reason=reason)
                       for reason in travel_load_problems(daily_stops, legs))
        used_ids = [
            item.heritage_id for day in days for item in day.items
            if item.kind == "heritage" and item.heritage_id
        ]
        # 项目内容按停靠顺序去重后挂到候选（未成行的项目不携带内容）。
        profiles = tuple(
            profile_map[value] for value in _dedupe(used_ids)
            if value in profile_map
        )
        if days:
            pending.append(ItineraryPendingItem(
                kind="not_in_scope", reason=_PENDING_FIELD_NOTICE,
            ))
        candidate = self._assemble(
            draft, origin=origin, days=days, legs=legs,
            pending=(*origin_pending, *pending),
            tradeoffs=tradeoffs, weather=(), itinerary_id=itinerary_id,
            undecided=transport_mode == "undecided",
            origin_note=origin_note,
            transit_options=transit_options, profiles=profiles,
        )
        if model_days is not None:
            candidate = replace(candidate, assumptions=tuple(
                item for item in candidate.assumptions if item != _ASSUMPTION_SCHEDULE
            ) + ("每日顺序、分组、出发与体验时长由模型结合需求和交通参考提出；时间轴采用地图查询时长，非现场场次或预约事实",))
        candidate = (await attach_supported_return(
            candidate, return_leg, self._routes, self._poi, cancel_check,
            return_start_minutes=model_days[-1].start_minutes if model_days is not None else None,
        )
                     if return_leg is not None else candidate)
        weather, weather_pending = await self._weather_windows(
            [(day.stops, day.plan_date) for day in candidate.days],
            return_journey=candidate.return_journey, cancel_check=cancel_check,
        )
        return replace(candidate, weather=weather,
                       pending_items=candidate.pending_items + tuple(weather_pending))

    # ── 步骤 1：三级偏好项目池 ───────────────────────────────────────────

    async def _preference_pool(
        self, draft: PlanningDraft,
    ) -> tuple[tuple[str, str], ...]:
        """有指定项目时不扩充；未指定时以收藏作为自主推荐候选。"""
        seen: set[str] = set()
        pool: list[tuple[str, str]] = []

        def _add(items: Sequence, priority: str) -> None:
            for entry in items:
                heritage_id = entry.heritage_id
                validate_heritage_id(heritage_id)
                if heritage_id not in seen:
                    seen.add(heritage_id)
                    pool.append((heritage_id, priority))

        _add(draft.manual_preferences, "manual")
        if not draft.manual_preferences:
            _add(draft.favorite_preferences, "favorites")
        return tuple(pool)


    # ── 步骤 2：region 粒度项目地点解析 ─────────────────────────────────

    async def _resolve_project_location(
        self, fact, pending: list[ItineraryPendingItem],
    ) -> LocationRef | None:
        """region 粒度项目 → 地点解析；歧义/失败落待确认项（不任选）。"""
        try:
            resolution = await self._geocoding.resolve_location(
                f"{fact.region}{fact.name}", admin_hint=fact.region,
            )
        except Exception:
            raise provider_unavailable_error(details={"capability": "geocoding"})
        state = resolution.capability.state
        if state in (CapabilityState.AVAILABLE, CapabilityState.DEGRADED):
            return resolution.location
        if state is CapabilityState.PENDING_CONFIRMATION:
            pending.append(ItineraryPendingItem(
                kind="ambiguous_location",
                reason=_PENDING_AMBIGUOUS.format(
                    name=fact.name, count=len(resolution.candidates),
                ),
                heritage_id=fact.heritage_id,
            ))
            return None
        pending.append(ItineraryPendingItem(
            kind="unresolvable_location",
            reason=_PENDING_UNRESOLVABLE.format(name=fact.name),
            heritage_id=fact.heritage_id,
        ))
        return None

    # ── 步骤 3：方向排序（簇级最近邻 + 簇内重排） ────────────────────────

    def _order_stops(
        self, planned: Sequence[_PlannedStop], *, origin_lon: float,
        origin_lat: float,
    ) -> tuple[list[_PlannedStop], list[TradeOffNote]]:
        clusters: dict[str, list[_PlannedStop]] = {}
        for item in planned:
            clusters.setdefault(item.cluster, []).append(item)
        remaining = list(clusters.values())
        notes: list[TradeOffNote] = []
        ordered: list[_PlannedStop] = []
        cur_lon, cur_lat = origin_lon, origin_lat
        while remaining:
            nearest = min(
                remaining,
                key=lambda cluster: self._cluster_distance(cluster, cur_lon, cur_lat),
            )
            remaining.remove(nearest)
            reordered = self._reorder_within_cluster(nearest, cur_lon, cur_lat)
            if [s.stop.heritage_id for s in reordered] != [
                s.stop.heritage_id for s in nearest
            ]:
                notes.append(TradeOffNote(
                    kind="reordered",
                    reason=_TRADEOFF_REORDERED.format(cluster=nearest[0].cluster),
                    requires_confirmation=False,
                ))
            ordered.extend(reordered)
            cur_lon, cur_lat = reordered[-1].longitude, reordered[-1].latitude
        return ordered, notes

    def _cluster_distance(
        self, cluster: Sequence[_PlannedStop], lon: float, lat: float,
    ) -> float:
        """簇代表点距离（成员坐标平均；确定性）。"""
        mean_lon = sum(s.longitude for s in cluster) / len(cluster)
        mean_lat = sum(s.latitude for s in cluster) / len(cluster)
        return _distance_km(lon, lat, mean_lon, mean_lat)

    def _reorder_within_cluster(
        self, cluster: list[_PlannedStop], lon: float, lat: float,
    ) -> list[_PlannedStop]:
        """从到达点出发的贪心最近邻（确定性 tie-break：偏好序在前）。"""
        remaining = list(cluster)
        ordered: list[_PlannedStop] = []
        while remaining:
            best_index = min(
                range(len(remaining)),
                key=lambda i: (
                    _distance_km(lon, lat, remaining[i].longitude, remaining[i].latitude),
                    i,
                ),
            )
            chosen = remaining.pop(best_index)
            ordered.append(chosen)
            lon, lat = chosen.longitude, chosen.latitude
        return ordered

    # ── 步骤 4：行程段（仅 RouteProvider；无数值即 unavailable） ─────────

    async def _build_legs(
        self, origin: LocationRef, ordered: Sequence[_PlannedStop],
        transport_mode: str, cancel_check,
    ) -> tuple[tuple[ItineraryLeg, ...], list[ItineraryPendingItem]]:
        legs: list[ItineraryLeg] = []
        pending: list[ItineraryPendingItem] = []
        route_pending_recorded = False
        points: list[LocationRef] = [origin] + [
            item.stop.location for item in ordered
        ]
        for index in range(len(points) - 1):
            distance = duration = None
            status = InformationStatus.UNAVAILABLE
            if self._routes is None:
                # 能力未装配：行程段无数值 + 待确认项（不静默降级）。
                if not route_pending_recorded:
                    pending.append(ItineraryPendingItem(
                        kind="provider_unavailable",
                        reason=_PENDING_ROUTE_UNAVAILABLE,
                    ))
                    route_pending_recorded = True
            else:
                if cancel_check:
                    cancel_check()
                try:
                    summary = await self._routes.get_route(
                        points[index], [points[index + 1]],
                        transport_mode=transport_mode,
                    )
                except Exception:
                    summary = None
                if summary is not None and summary.capability.is_usable:
                    distance = summary.distance_km
                    duration = summary.duration_minutes
                    status = summary.information_status
                elif not route_pending_recorded:
                    pending.append(ItineraryPendingItem(
                        kind="provider_unavailable",
                        reason=_PENDING_ROUTE_UNAVAILABLE,
                    ))
                    route_pending_recorded = True
            legs.append(ItineraryLeg(
                from_location=points[index], to_location=points[index + 1],
                transport_mode=transport_mode, distance_km=distance,
                duration_minutes=duration, information_status=status,
                source="route_provider" if self._routes is not None else "",
            ))
        return tuple(legs), pending

    # ── 步骤 5：每日负荷分配与天数筛除 ───────────────────────────────────

    def _allocate_days(
        self, ordered: Sequence[_PlannedStop], travel_days: int,
        legs: Sequence[ItineraryLeg], cancel_check, *, entries=None, facts=None,
    ) -> tuple[int, list[list[ItineraryStop]], list[TradeOffNote]]:
        """按交通、体验和偏好留白分日，不按项目数除以天数。"""
        facts = facts or {}
        kept, daily, shifted, dropped = allocate_by_workload(
            ordered, travel_days, legs,
            [self._visit_minutes(facts.get(item.stop.heritage_id)) for item in ordered],
            DayAllocationPolicy.from_requirements(entries or {}, max_stops=MAX_STOPS_PER_DAY),
            MAX_TRAVEL_MINUTES_PER_DAY, cancel_check,
        )
        notes = [TradeOffNote(
            kind="time_constraint",
            reason="为保留交通、体验与休息时间，已将「" + ordered[i].stop.location.name + "」安排到后续日程",
            heritage_id=ordered[i].stop.heritage_id,
        ) for i in shifted]
        notes.extend(TradeOffNote(
            kind="dropped_conflict",
            reason=_TRADEOFF_DROPPED.format(name=ordered[i].stop.location.name),
            heritage_id=ordered[i].stop.heritage_id,
        ) for i in dropped)
        return kept, daily, notes

    # ── 步骤 6：行程日期 ─────────────────────────────────────────────────

    def _daily_with_dates(
        self, daily_stops: Sequence[Sequence], entries,
    ) -> list[tuple[list, str | None]]:
        base = self._base_date(entries)
        return [
            (
                list(stops),
                (base + timedelta(days=index)).isoformat()
                if base is not None else None,
            )
            for index, stops in enumerate(daily_stops)
        ]

    def _base_date(self, entries) -> date | None:
        payload = entries.get("plan_date")
        if not payload:
            return None
        try:
            return date.fromisoformat(str(payload["value"]))
        except (TypeError, ValueError):
            return None

    def _travel_days(self, entries) -> int:
        payload = entries.get("travel_days")
        value = payload["value"] if payload else None
        if isinstance(value, bool) or not isinstance(value, int) or value < 1:
            # 已就绪草稿经 start gate 必含合法天数；此处为防御性不变量。
            raise HarnessRuntimeError.from_error(
                code=ErrorCode.VALIDATION_ERROR, message="草稿行程天数不合法",
            )
        return value

    # ── 步骤 7：天气窗口（按当日目的地逐日查询；不阻塞行程结构） ─────────

    async def _weather_windows(
        self, daily: Sequence[tuple[Sequence[ItineraryStop], str | None]],
        *, return_journey=None, cancel_check=None,
    ) -> tuple[tuple[WeatherWindow, ...], list[ItineraryPendingItem]]:
        """逐日天气窗口：以当日首停靠地点为目的地查询并标注归属。

        跨城市多天行程逐日独立查询，窗口 ``location_name``/``admin_region``
        可追溯到对应行程日；留白日参考上一停靠区域，返程无停靠日使用
        已解析返程目的地；无日期基准或无可定位参考点时不查询、
        不编造归属（不产出无法判断城市的裸天气数据）；provider 缺席、
        调用失败或不可用归一为 ``weather_unavailable`` 待确认项，
        不阻塞行程结构。
        """
        if self._weather is None:
            return (), [ItineraryPendingItem(
                kind="weather_unavailable",
                reason=_PENDING_WEATHER_UNAVAILABLE,
            )]
        windows: list[WeatherWindow] = []
        pending: list[ItineraryPendingItem] = []
        last_location = None
        for day_index, (stops, plan_date) in enumerate(daily, 1):
            if cancel_check:
                cancel_check()
            # 留白日可参考上一停靠区域的天气；这不是确认酒店或驻留。
            anchor = stops[0].location if stops else last_location
            suffix = "（留白日参考区域）" if not stops else ""
            if not stops and return_journey is not None:
                segment = next((s for s in return_journey.segments
                                if s.day_index == day_index), None)
                if segment is not None:
                    anchor = segment.leg.to_location
                    suffix = "（返程目的地）"
                elif not return_journey.segments and return_journey.day_index == day_index:
                    anchor = return_journey.leg.to_location
                    suffix = "（返程目的地）"
            if stops:
                last_location = stops[-1].location
            elif suffix == "（返程目的地）":
                last_location = anchor
            if plan_date is None or anchor is None:
                continue  # 无日期基准/当日无目的地：不查（不编造日期与归属）
            try:
                snapshot = await self._weather.get_weather_window(
                    anchor, plan_date, plan_date,
                )
            except Exception:
                snapshot = None
            if snapshot is None or not snapshot.capability.is_usable:
                if not pending:
                    pending.append(ItineraryPendingItem(
                        kind="weather_unavailable",
                        reason=_PENDING_WEATHER_UNAVAILABLE,
                    ))
                continue
            windows.extend(
                WeatherWindow(
                    date_start=window.date_start,
                    date_end=window.date_end,
                    summary=window.summary,
                    information_status=window.information_status,
                    location_name=anchor.name + suffix,
                    admin_region=anchor.admin_region,
                )
                for window in snapshot.windows
            )
        return tuple(windows), pending

    # ── 步骤 4.5：出发段交通可达性（增强参考维度；不阻塞行程结构） ───────

    async def _origin_transit(
        self, origin: LocationRef, ordered: Sequence[_PlannedStop],
        transport_mode: str, cancel_check: Callable[[], None] | None,
    ) -> tuple[
        tuple[TransitOption, ...], list[ItineraryPendingItem],
        list[TradeOffNote],
    ]:
        """出发地 → 排序后首站的各交通方式可达性（增强参考，非结构必需）。

        provider 缺席：不查询、空维度、不落待确认项——交通为增强信息
        维度，与路线/天气的结构缺口语义不同（空元组即"无该维度"的
        如实表达）。已装配而调用失败或快照不可用：落固定文案的
        ``provider_unavailable`` 待确认项并保持空维度。快照可用时选项
        原样承载（不翻译、不重排、不过滤）。仅当草稿出行方式（非
        undecided）与快照中同名选项明确 ``reachable=False`` 时产出
        ``transport_unreachable`` 取舍说明；快照无同名选项不判定不可达
        （不编造），引擎不静默切换交通方式。
        """
        if self._transit is None:
            return (), [], []
        if cancel_check:
            cancel_check()
        try:
            snapshot = await self._transit.get_transit_options(
                origin, ordered[0].stop.location,
            )
        except Exception:
            snapshot = None
        if snapshot is None or not snapshot.capability.is_usable:
            return (), [ItineraryPendingItem(
                kind="provider_unavailable",
                reason=_PENDING_TRANSIT_UNAVAILABLE,
            )], []
        tradeoffs: list[TradeOffNote] = []
        if transport_mode != "undecided":
            for option in snapshot.options:
                if (option.transport_mode == transport_mode
                        and not option.reachable):
                    tradeoffs.append(TradeOffNote(
                        kind="transport_unreachable",
                        reason=_TRADEOFF_TRANSPORT_UNREACHABLE,
                    ))
                    break
        return snapshot.options, [], tradeoffs

    # ── 步骤 7.5：单日时间轴与当日主题（B07-C20） ─────────────────────────

    async def _read_profiles(self, heritage_ids: Sequence[str]):
        """批量读取项目内容事实（呈现增强；缺席/失败即无内容）。"""
        if self._profiles is None or not heritage_ids:
            return {}
        try:
            return dict(await self._profiles.read_profiles(
                list(_dedupe(list(heritage_ids))),
            ))
        except Exception:
            return {}

    @staticmethod
    def _visit_minutes(fact) -> int:
        """平台建议停留时长（按类别推导；未命中类别即默认值）。"""
        category = getattr(fact, "category", "") or ""
        for key, minutes in _VISIT_MINUTES_BY_CATEGORY.items():
            if category.startswith(key):
                return minutes
        return _DEFAULT_VISIT_MINUTES

    @staticmethod
    def _lunch_due(cursor: int) -> bool:
        """游标落在午餐窗口内即安排（不早于 12:00、不晚于 14:30）。"""
        return _LUNCH_START_MINUTES <= cursor <= _LUNCH_START_MINUTES + 150

    async def _attach_meal_pois(
        self, blocks: tuple[ItineraryTimeBlock, ...], stops, cancel_check,
    ) -> tuple[ItineraryTimeBlock, ...]:
        """给当日午餐块补上**检索所得**的店名（B07-C37）。

        返回值只是替换了午餐块的 ``label``，其余块**原样返回**（不重建、
        不改顺序、不改时长与状态）——排程结果不该被这一轮检索扰动。

        失败语义（全部退回纯时段，**不抛、不生成待确认项**）：

        - POI 能力未装配（``self._poi is None``）→ 直接返回，零调用；
        - 当日无午餐块 / 当日无可用坐标的站点 → 直接返回；
        - provider 抛错（含能力不可用）→ 捕获后返回原块；
        - 检索有请求但零命中 → 返回原块，**不写"附近没有餐厅"**
          （无命中 ≠ 附近无餐厅，见模块 docstring 第 13 条）。

        **照单全收**：命中按 provider 返回顺序取前 ``_MEAL_POI_LIMIT`` 个
        店名，**不排序、不声称最近、不写距离**（C34 契约：检索结果不含
        距离与坐标）。
        """
        if self._poi is None or not blocks:
            return blocks
        meal_indexes = [
            index for index, block in enumerate(blocks)
            if block.kind == "meal" and block.label == _MEAL_LABEL_PLAIN
        ]
        if not meal_indexes:
            return blocks
        # 根据计划到达点查询，不是实时定位；无明确锚点不换到另一站查询。
        centre = meal_search_center(blocks, stops, meal_indexes[0])
        if centre is None:
            return blocks
        if cancel_check is not None:
            cancel_check()
        try:
            result = await self._poi.search_around(
                centre,
                keywords=_MEAL_POI_KEYWORD,
                radius_meters=_MEAL_POI_RADIUS_METERS,
                limit=_MEAL_POI_LIMIT,
            )
        except Exception:
            # 能力失败不阻塞排程（与路线/天气同一纪律），也不留待确认项。
            return blocks
        names = tuple(
            hit.name.strip() + ("（" + hit.address.strip() + "）" if hit.address.strip() else "")
            for hit in result.hits[:_MEAL_POI_LIMIT]
            if hit.name and hit.name.strip()
        )
        if not names:
            return blocks
        label = _MEAL_LABEL_TEMPLATE.format("、".join(names))
        return tuple(
            dataclasses.replace(block, label=label)
            if index in meal_indexes else block
            for index, block in enumerate(blocks)
        )

    def _build_schedules(self, daily, legs, facts, *, model_days=None):
        """逐日推导时间轴与主题（确定性；返回 (theme, blocks) 列表）。

        时刻 = 固定出发时刻假设 + 真实行车时长 + **平台建议停留时长**：
        行车段来自 ``RouteProvider``（时长缺失即不排该段，不编造），
        停留段与午餐段为计划性参考，一律 ``needs_confirmation``。

        午餐块的**店名**不由此处产出（POI 检索是异步的，见
        :meth:`_attach_meal_pois`）：本方法只给纯时段，用餐检索在排程
        之后由 :meth:`plan_itinerary` 单独一轮补上。分两轮是为了保持
        排程本身的同步与确定性——同一草稿必得同一时间轴。
        """
        schedules: list[tuple[str, tuple[ItineraryTimeBlock, ...]]] = []
        leg_cursor = 0
        loads = daily_travel_minutes([stops for stops, _ in daily], legs)
        for day_index, (stops, _plan_date) in enumerate(daily):
            suggestion = model_days[day_index] if model_days is not None else None
            theme = suggestion.theme if suggestion is not None else self._day_theme(stops, facts)
            if not stops:
                schedules.append((suggestion.theme if suggestion is not None else "", ()))
                continue
            day_legs = legs[leg_cursor:leg_cursor + len(stops)]
            missing_transport = len(day_legs) != len(stops) or any(
                leg.duration_minutes is None or leg.distance_km is None
                or leg.information_status not in (
                    InformationStatus.CONFIRMED, InformationStatus.ESTIMATED)
                for leg in day_legs
            )
            if missing_transport or loads[day_index] > MAX_TRAVEL_MINUTES_PER_DAY:
                # 保留候选供讨论，不生成跨午夜/超负荷的假精确时间轴。
                leg_cursor += len(stops)
                schedules.append((theme, ()))
                continue
            blocks: list[ItineraryTimeBlock] = []
            cursor = suggestion.start_minutes if suggestion is not None else _DAY_START_MINUTES
            lunch_done = False

            def _maybe_lunch() -> None:
                nonlocal cursor, lunch_done
                if lunch_done or not self._lunch_due(cursor):
                    return
                blocks.append(ItineraryTimeBlock(
                    kind="meal", start_time=_format_time(cursor),
                    end_time=_format_time(cursor + _LUNCH_MINUTES),
                    label=_MEAL_LABEL_PLAIN,
                    duration_minutes=_LUNCH_MINUTES,
                    information_status=InformationStatus.NEEDS_CONFIRMATION,
                ))
                cursor += _LUNCH_MINUTES
                lunch_done = True

            for stop in stops:
                leg = legs[leg_cursor] if leg_cursor < len(legs) else None
                leg_cursor += 1
                _maybe_lunch()
                minutes = None if leg is None else leg.duration_minutes
                if minutes:
                    blocks.append(ItineraryTimeBlock(
                        kind="travel", start_time=_format_time(cursor),
                        end_time=_format_time(cursor + minutes),
                        label="前往 " + stop.location.name,
                        heritage_id=stop.heritage_id,
                        duration_minutes=minutes,
                        distance_km=leg.distance_km,
                        information_status=leg.information_status,
                    ))
                    cursor += minutes
                    _maybe_lunch()
                visit_minutes = (suggestion.visit_minutes[stop.heritage_id] if suggestion is not None
                                 else self._visit_minutes(facts.get(stop.heritage_id)))
                blocks.append(ItineraryTimeBlock(
                    kind="visit", start_time=_format_time(cursor),
                    end_time=_format_time(cursor + visit_minutes),
                    label=stop.location.name,
                    duration_minutes=visit_minutes,
                    heritage_id=stop.heritage_id,
                    information_status=InformationStatus.NEEDS_CONFIRMATION,
                ))
                cursor += visit_minutes
            schedules.append((theme, tuple(blocks)))
        return schedules

    @staticmethod
    def _day_theme(stops, facts) -> str:
        """当日主题句：由当日停靠的类别/地区**归纳**（非事实断言）。"""
        categories: list[str] = []
        for stop in stops:
            fact = facts.get(stop.heritage_id)
            category = (getattr(fact, "category", "") or "").strip()
            if category:
                categories.append(category)
        categories = _dedupe(categories)
        if not categories:
            focus = "非遗体验"
        elif len(categories) == 1:
            focus = f"以{categories[0]}为主线"
        elif len(categories) == 2:
            focus = f"以{categories[0]}、{categories[1]}为主线"
        else:
            focus = f"以{categories[0]}等 {len(categories)} 类非遗为主线"
        regions = _dedupe([
            stop.location.admin_region.strip()
            for stop in stops if stop.location.admin_region.strip()
        ])
        prefix = regions[0] + "，" if len(regions) == 1 else ""
        return f"{prefix}{focus}，安排 {len(stops)} 个项目"

    # ── 组装（固定假设说明；created_at 单一来源） ────────────────────────

    def _assemble(
        self, draft: PlanningDraft, *, origin: LocationRef,
        days: tuple[ItineraryDay, ...], legs: tuple[ItineraryLeg, ...],
        pending: Sequence[ItineraryPendingItem],
        tradeoffs: Sequence[TradeOffNote],
        weather: Sequence[WeatherWindow], itinerary_id: str | None,
        undecided: bool = False,
        transit_options: Sequence[TransitOption] = (),
        profiles: Sequence = (),
        origin_note: str = "",
    ) -> CandidateItinerary:
        assumptions = (_ASSUMPTION_DATE, _ASSUMPTION_ROUTE)
        if origin_note:
            assumptions += (origin_note,)
        if undecided:
            assumptions += (_ASSUMPTION_UNDECIDED,)
        if any(day.blocks for day in days):
            assumptions += (_ASSUMPTION_SCHEDULE,)
        return CandidateItinerary(
            itinerary_id=itinerary_id or uuid.uuid4().hex,
            draft_id=draft.draft_id,
            origin=origin,
            days=days,
            legs=legs,
            tradeoffs=tuple(tradeoffs),
            pending_items=tuple(pending),
            weather=tuple(weather),
            transit_options=tuple(transit_options),
            profiles=tuple(profiles),
            assumptions=assumptions,
            created_at=utc_now().isoformat(),
        )
