# -*- coding: utf-8 -*-
"""非遗旅行规划可扩展架构：provider 契约与候选行程模型（B07-C11-D）。

定位：**最小可扩展领域契约层**——只定义接口与不可变值对象，不调用任何
真实外部服务（地图/路线/天气/交通），不生成真实路线，不接生产入口。
真实 provider adapter 属后续批次，按目标架构落位 ``infrastructure/``
（provider adapter 职责，见《目标架构》包边界），由组合根显式注入
（先例：``build_canonical_persistent_composition`` 的 ``favorites_provider``
——缺省 None 时端点 fail-closed 503，绝不伪造空能力）。

契约清单（本批全部为词表/值对象/协议，无生产实现）：

- ``LocationRef``/``LocationResolution``：地点引用及受控解析结果（文本/坐标/
  行政区/精度/来源）；
- ``CapabilityStatus``（能力级五态：available/not_configured/degraded/
  failed/pending_confirmation）与 ``InformationStatus``（信息级四态：
  confirmed/estimated/unavailable/needs_confirmation）——两级状态词表，
  前者表达"能力是否可用"，后者表达"单条数据是否可靠"；
- ``GeocodingProvider``/``RouteProvider``/``WeatherProvider``/``TransitProvider``：外部数据
  provider 协议（返回值对象携带 provenance 与可靠性标记）；
- ``DistanceMeasurement``/``DistanceBatch``/``RouteDistanceProvider``（C34）：一对多
  **真实路网测距**（起点 → 每个终点各自独立），与 ``RouteProvider`` 的累计链语义
  分开；每条测量标明测距口径（``kind``）与方向（``direction``），因为路网距离不对称、
  直线距离不是行车距离；
- ``PoiHit``/``PoiSearchResult``/``PoiDetail``/``PoiSearchProvider``（C34）：POI 周边/
  关键词/详情检索；只承载地图提供方能证实的地理事实，营业时间/电话/评分等平台事实
  范围外的字段不进契约，也不暴露唤起地图 App 的外向动作；
- ``HeritageProjectLocation``/``HeritageLocationReader``：非遗项目地点事实
  源边界（独立只读 allow-list；坐标缺失即 None，不得编造）；
- ``ItineraryPendingItem``/``PENDING_ITEM_KINDS``：候选行程待确认项（地点
  歧义/不可解析/能力不可用等事实缺口的可见承载——不硬塞也不静默丢弃）；
- ``TradeOffNote``：偏好与路线可行性冲突的取舍说明（强制可审计；
  ``requires_confirmation`` 默认 True——取舍必须经用户确认）；
- ``ItineraryStop``/``ItineraryDay``/``ItineraryLeg``/``CandidateItinerary``/
  ``ItineraryRevision``：候选行程结构化模型（PDF 与 HTML 未来双渲染的
  统一数据模型边界：renderer 输入是同一 ``ItineraryRevision``）；
- ``candidate_to_payload``/``candidate_from_payload``：候选行程 ↔ JSON
  payload 的唯一序列化 owner（持久化层唯一出入口；重建走领域构造器
  fail-closed）；
- ``ItineraryPlanner``：已确认 ``PlanningDraft`` → 候选行程的领域协议；
- ``ReportRenderer``：已确认 revision → 渲染报告的协议（本批只定义
  边界，无生产 renderer，不生成任何正式报告文件）。

依赖方向（静态测试锁定）：

- ``domain → core.contracts + runtime + domain.planning``；本模块不读
  环境变量、不 import HTTP SDK（httpx/requests 等）、不依赖任何具体
  地图/天气/交通厂商 SDK；
- 交通方式为**开放格式词表**：``validate_transport_mode`` 只校验格式
  （小写下划线短词），不封闭取值——新增"高铁/航班"等模式不需改本模块；
  ``KNOWN_TRANSPORT_MODES`` 仅是当前已知集（展示/对齐用途），不是校验
  封闭词表；草稿域"出行方式"受控字段词表 owner 仍是
  :mod:`Agent.domain.planning`，两者不混同。

失败语义（复用既有错误码，不新增）：provider 未配置/超时/失败统一
``PLANNING_CAPABILITY_UNAVAILABLE``（503，retryable，固定文案，不含
provider 名、URL、异常正文）；输入不合法 ``VALIDATION_ERROR``；数据
不可靠不是异常——以 ``InformationStatus`` 标记（needs_confirmation/
unavailable），不得编造路线、天气、开放时间或费用。
"""

from __future__ import annotations

import re
from dataclasses import dataclass, replace
from enum import Enum
from typing import Mapping, Protocol, Sequence, runtime_checkable
from uuid import NAMESPACE_URL, uuid4, uuid5

from Agent.core.contracts import ErrorCode, RevisionStatus
from Agent.domain.planning_draft.planning import PlanningDraft, PlanningRequirements, validate_heritage_id
from Agent.core.contracts import HarnessRuntimeError

__all__ = [
    "InformationStatus",
    "CapabilityState",
    "CapabilityStatus",
    "LocationPrecision",
    "LocationSource",
    "LocationRef",
    "LocationResolution",
    "HeritageProjectLocation",
    "HeritageLocationReader",
    "HeritageProjectProfile",
    "HeritageProfileReader",
    "HeritageQuerySpec",
    "HeritageQueryReader",
    "MAX_QUERY_LIMIT",
    "DEFAULT_QUERY_LIMIT",
    "QUERY_TEXT_MAX_LENGTH",
    "MEDIA_PATH_PREFIX",
    "validate_media_path",
    "KNOWN_TRANSPORT_MODES",
    "validate_transport_mode",
    "WeatherWindow",
    "WeatherSnapshot",
    "RouteSummary",
    "TransitOption",
    "TransitSnapshot",
    "DISTANCE_KINDS",
    "DistanceDirection",
    "DistanceMeasurement",
    "DistanceBatch",
    "POI_KEYWORD_MAX_LENGTH",
    "DEFAULT_POI_LIMIT",
    "MAX_POI_LIMIT",
    "DEFAULT_POI_RADIUS_METERS",
    "MIN_POI_RADIUS_METERS",
    "MAX_POI_RADIUS_METERS",
    "validate_poi_keywords",
    "validate_poi_limit",
    "validate_poi_radius",
    "PoiHit",
    "PoiSearchResult",
    "PoiDetail",
    "TradeOffNote",
    "TRADEOFF_KINDS",
    "PENDING_ITEM_KINDS",
    "ItineraryPendingItem",
    "PREFERENCE_PRIORITIES",
    "ItineraryStop",
    "ItineraryActivity",
    "ItineraryTimeBlock",
    "TIME_BLOCK_KINDS",
    "ItineraryDay",
    "ReturnJourney",
    "ReturnSegment",
    "ItineraryLeg",
    "CandidateItinerary",
    "ItineraryNarration",
    "ItineraryNarrator",
    "NarrationDayNote",
    "NarrationStopNote",
    "NarrationLodgingNote",
    "NarrationFoodNote",
    "NarrationBudgetNote",
    "NarrationChecklistItem",
    "ItineraryRevision",
    "candidate_to_payload",
    "candidate_from_payload",
    "REPORT_FORMATS",
    "RenderedReport",
    "RouteProvider",
    "RouteDistanceProvider",
    "PoiSearchProvider",
    "GeocodingProvider",
    "WeatherProvider",
    "TransitProvider",
    "ItineraryPlanner",
    "ReportRenderer",
    "provider_unavailable_error",
    "validate_unavailable_capability",
]


# ── 两级状态词表（能力级 / 信息级） ──────────────────────────────────────

class InformationStatus(str, Enum):
    """信息级可靠性四态：单条数据是否可靠（不是能力是否可用）。

    - ``confirmed``：provider 确认的事实（如实来源返回值）；
    - ``estimated``：估算值（距离/时长/价格档位等），展示时必须可辨；
    - ``unavailable``：不可用（无数据；不得编造占位）；
    - ``needs_confirmation``：待确认（数据可能过期/不稳定，须用户或
      服务端确认后才可作为事实使用）。
    """

    CONFIRMED = "confirmed"
    ESTIMATED = "estimated"
    UNAVAILABLE = "unavailable"
    NEEDS_CONFIRMATION = "needs_confirmation"


class CapabilityState(str, Enum):
    """能力级五态：一次能力调用的统一状态（含 provider 自身健康）。

    - ``available``：能力可用，返回值可按其 ``InformationStatus`` 使用；
    - ``not_configured``：能力未装配（组合根未注入 provider；fail-closed）；
    - ``degraded``：能力部分可用（如仅行政区级精度、部分窗口缺失）；
    - ``failed``：本次调用失败（超时/上游异常；调用方可重试）；
    - ``pending_confirmation``：provider 返回了候选结果，但需用户或服务端
      确认后才可作为事实使用（与信息级 ``needs_confirmation`` 联动）。
    """

    AVAILABLE = "available"
    NOT_CONFIGURED = "not_configured"
    DEGRADED = "degraded"
    FAILED = "failed"
    PENDING_CONFIRMATION = "pending_confirmation"


@dataclass(frozen=True)
class CapabilityStatus:
    """能力调用状态快照（provenance 必填；detail 只允许固定安全文案）。

    ``provider`` 是 provenance 标识（如 ``"fake_route"``/未来
    ``"amap_route"``），供内部审计与测试断言；不得进入面向用户的错误
    message。``detail`` 为固定描述性文本（不含 URL/密钥/异常正文/
    堆栈/请求体）。
    """

    state: CapabilityState
    provider: str
    detail: str = ""

    def __post_init__(self) -> None:
        if not isinstance(self.state, CapabilityState):
            raise HarnessRuntimeError.from_error(
                code=ErrorCode.VALIDATION_ERROR, message="能力状态不合法",
            )
        if not isinstance(self.provider, str) or not self.provider.strip():
            raise HarnessRuntimeError.from_error(
                code=ErrorCode.VALIDATION_ERROR, message="能力来源标识缺失",
            )
        if not isinstance(self.detail, str):
            raise HarnessRuntimeError.from_error(
                code=ErrorCode.VALIDATION_ERROR, message="能力说明不合法",
            )

    @property
    def is_usable(self) -> bool:
        """结果是否可按其信息级标记继续使用（available/degraded）。"""
        return self.state in (CapabilityState.AVAILABLE, CapabilityState.DEGRADED)


# ── 地点引用 ─────────────────────────────────────────────────────────────

class LocationPrecision(str, Enum):
    """地点精度三态（不得伪称更高精度）。"""

    EXACT = "exact"          # 坐标精确（provider geocoding 确认）
    REGION = "region"        # 行政区级（城市/区县）
    TEXT_ONLY = "text_only"  # 仅文本描述（未解析坐标）


class LocationSource(str, Enum):
    """地点来源；derived_search 仅用于搜索，不能作为真实到访事实。"""

    USER_INPUT = "user_input"        # 用户输入（草稿 departure_location 等）
    DRAFT = "draft"                  # 规划草稿快照
    KNOWLEDGE_BASE = "knowledge_base"  # 已发布非遗知识库项目
    PROVIDER = "provider"            # provider 解析/补全结果
    HERITAGE_DB = "heritage_db"      # heritage_db 业务事实源只读读取结果
    DERIVED_SEARCH = "derived_search"  # 仅用于搜索范围，不是实际地点事实


_COORD_PATTERN = re.compile(r"^-?\d+(\.\d+)?$")


def _validate_coordinate_pair(longitude: object, latitude: object) -> None:
    """成对坐标的数值合法性（经度 [-180,180]、纬度 [-90,90]）。

    地点引用 / 项目地点 / POI 检索结果三处值对象共用同一口径：同一条边界
    与同一句文案抄三份，只会在后续维护里各自漂移。调用方须先确认两个值
    成对存在（``None`` 不在此处报错）。
    """
    for label, raw, low, high in (
        ("经度", longitude, -180.0, 180.0),
        ("纬度", latitude, -90.0, 90.0),
    ):
        if not isinstance(raw, str) or not _COORD_PATTERN.match(raw):
            raise HarnessRuntimeError.from_error(
                code=ErrorCode.VALIDATION_ERROR,
                message=f"{label}格式不合法",
            )
        value = float(raw)
        if not low <= value <= high:
            raise HarnessRuntimeError.from_error(
                code=ErrorCode.VALIDATION_ERROR,
                message=f"{label}超出范围",
            )


@dataclass(frozen=True)
class LocationRef:
    """地点引用（不可变；精度与来源必须如实，禁止编造坐标）。

    校验规则：``precision=text_only`` 时坐标必须为 None；给出坐标时
    必须是合法数值文本（经度 [-180,180]、纬度 [-90,90]）。坐标以字符串
    承载（provider 原始返回精度保留；不做静默舍入）。
    """

    raw_text: str
    name: str
    longitude: str | None = None
    latitude: str | None = None
    admin_region: str = ""
    precision: LocationPrecision = LocationPrecision.TEXT_ONLY
    source: LocationSource = LocationSource.USER_INPUT

    def __post_init__(self) -> None:
        if not isinstance(self.raw_text, str) or not self.raw_text.strip():
            raise HarnessRuntimeError.from_error(
                code=ErrorCode.VALIDATION_ERROR, message="地点原文缺失",
            )
        if not isinstance(self.name, str) or not self.name.strip():
            raise HarnessRuntimeError.from_error(
                code=ErrorCode.VALIDATION_ERROR, message="地点名称缺失",
            )
        if not isinstance(self.precision, LocationPrecision):
            raise HarnessRuntimeError.from_error(
                code=ErrorCode.VALIDATION_ERROR, message="地点精度不合法",
            )
        if not isinstance(self.source, LocationSource):
            raise HarnessRuntimeError.from_error(
                code=ErrorCode.VALIDATION_ERROR, message="地点来源不合法",
            )
        has_lon = self.longitude is not None
        has_lat = self.latitude is not None
        if has_lon != has_lat:
            raise HarnessRuntimeError.from_error(
                code=ErrorCode.VALIDATION_ERROR, message="经纬度必须成对提供",
            )
        if has_lon:
            if self.precision == LocationPrecision.TEXT_ONLY:
                raise HarnessRuntimeError.from_error(
                    code=ErrorCode.VALIDATION_ERROR,
                    message="text_only 精度不得携带坐标",
                )
            _validate_coordinate_pair(self.longitude, self.latitude)


@dataclass(frozen=True)
class LocationResolution:
    """一次地点解析结果（能力状态 + 已解析地点 + 可选歧义候选）。

    任意城市出发的文本地点不能被路线层猜测为坐标：只有解析能力可用时
    才能携带 ``location``，且解析结果必须标记为 ``LocationSource.PROVIDER``。
    不能解析或能力不可用时以空地点和能力状态如实表达。

    歧义语义：provider 返回多个可确认候选时状态为
    ``pending_confirmation``——此时 ``location`` 必须为空、``candidates``
    必须非空（每项均为 ``provider`` 来源），由用户确认后方可进入精确
    路线计算；不得任选其一，也不得丢弃候选。
    """

    capability: CapabilityStatus
    location: LocationRef | None = None
    candidates: tuple[LocationRef, ...] = ()

    def __post_init__(self) -> None:
        if not isinstance(self.capability, CapabilityStatus):
            raise HarnessRuntimeError.from_error(
                code=ErrorCode.VALIDATION_ERROR, message="地点解析能力状态不合法",
            )
        if self.location is not None and not isinstance(self.location, LocationRef):
            raise HarnessRuntimeError.from_error(
                code=ErrorCode.VALIDATION_ERROR, message="地点解析结果不合法",
            )
        object.__setattr__(self, "candidates", tuple(self.candidates or ()))
        for candidate in self.candidates:
            if not isinstance(candidate, LocationRef):
                raise HarnessRuntimeError.from_error(
                    code=ErrorCode.VALIDATION_ERROR, message="地点解析候选不合法",
                )
            if candidate.source is not LocationSource.PROVIDER:
                raise HarnessRuntimeError.from_error(
                    code=ErrorCode.VALIDATION_ERROR,
                    message="地点解析候选来源必须为 provider",
                )
        pending = self.capability.state is CapabilityState.PENDING_CONFIRMATION
        if pending and (self.location is not None or not self.candidates):
            raise HarnessRuntimeError.from_error(
                code=ErrorCode.VALIDATION_ERROR,
                message="歧义地点解析必须仅携带候选列表",
            )
        if not pending and self.candidates:
            raise HarnessRuntimeError.from_error(
                code=ErrorCode.VALIDATION_ERROR,
                message="仅歧义解析结果可携带候选列表",
            )
        if self.capability.is_usable and self.location is None:
            raise HarnessRuntimeError.from_error(
                code=ErrorCode.VALIDATION_ERROR, message="可用地点解析必须携带结果",
            )
        if not self.capability.is_usable and self.location is not None:
            raise HarnessRuntimeError.from_error(
                code=ErrorCode.VALIDATION_ERROR, message="不可用地点解析不得携带结果",
            )
        if self.location is not None and self.location.source is not LocationSource.PROVIDER:
            raise HarnessRuntimeError.from_error(
                code=ErrorCode.VALIDATION_ERROR, message="地点解析结果来源必须为 provider",
            )


# ── 非遗项目地点事实源（独立只读 allow-list 边界） ───────────────────────

@dataclass(frozen=True)
class HeritageProjectLocation:
    """非遗项目地点事实（只读事实源返回；坐标缺失即 None，不编造）。

    仅承载公开地点字段（稳定 ID/名称/类别/地区/坐标）；不含 heritage_db
    非公开字段。``precision=exact`` 时经纬度必须成对存在；``region`` 表示
    仅有行政区粒度（须先经 :class:`GeocodingProvider` 解析，方可进入精确
    路线计算）。``source`` 为稳定结构化 provenance（默认 ``heritage_db``）：
    来源归属由字段承载，不依赖任何展示文本。
    """

    heritage_id: str
    name: str
    region: str
    category: str = ""
    longitude: str | None = None
    latitude: str | None = None
    precision: LocationPrecision = LocationPrecision.REGION
    source: LocationSource = LocationSource.HERITAGE_DB

    def __post_init__(self) -> None:
        validate_heritage_id(self.heritage_id)
        if not isinstance(self.source, LocationSource):
            raise HarnessRuntimeError.from_error(
                code=ErrorCode.VALIDATION_ERROR, message="项目地点来源不合法",
            )
        if not isinstance(self.name, str) or not self.name.strip():
            raise HarnessRuntimeError.from_error(
                code=ErrorCode.VALIDATION_ERROR, message="项目名称缺失",
            )
        if not isinstance(self.region, str) or not self.region.strip():
            raise HarnessRuntimeError.from_error(
                code=ErrorCode.VALIDATION_ERROR, message="项目地区缺失",
            )
        if not isinstance(self.category, str):
            raise HarnessRuntimeError.from_error(
                code=ErrorCode.VALIDATION_ERROR, message="项目类别不合法",
            )
        has_lon = self.longitude is not None
        has_lat = self.latitude is not None
        if has_lon != has_lat:
            raise HarnessRuntimeError.from_error(
                code=ErrorCode.VALIDATION_ERROR, message="经纬度必须成对提供",
            )
        if not isinstance(self.precision, LocationPrecision):
            raise HarnessRuntimeError.from_error(
                code=ErrorCode.VALIDATION_ERROR, message="项目地点精度不合法",
            )
        if has_lon:
            if self.precision is not LocationPrecision.EXACT:
                raise HarnessRuntimeError.from_error(
                    code=ErrorCode.VALIDATION_ERROR,
                    message="携带坐标的项目地点精度必须为 exact",
                )
            _validate_coordinate_pair(self.longitude, self.latitude)
        elif self.precision is not LocationPrecision.REGION:
            raise HarnessRuntimeError.from_error(
                code=ErrorCode.VALIDATION_ERROR,
                message="无坐标的项目地点精度必须为 region",
            )


@runtime_checkable
class HeritageLocationReader(Protocol):
    """非遗项目地点事实读取协议（独立只读 allow-list；domain 只定边界）。

    实现方属 ``infrastructure/``（复用既有只读连接模式，禁写业务库）；
    事实源中缺失或无坐标的项目直接缺席/以 ``region`` 精度返回，调用方
    据此生成待确认项——不得编造地点，也不得让手动勾选项目静默消失。
    """

    async def read_locations(
        self, heritage_ids: Sequence[str],
    ) -> Mapping[str, HeritageProjectLocation]:
        """按稳定 ID 批量读取公开地点事实（缺失 ID 不在返回映射中）。"""
        ...  # pragma: no cover


# ── 非遗项目内容事实源（B07-C20：候选与报告的「内容」来源） ──────────────

#: 站内媒体路径前缀（图片写入 img 属性的唯一放行形态）。
MEDIA_PATH_PREFIX = "/media/"

_PROFILE_TEXT_FIELDS = (
    "category", "level", "batch", "region", "introduction", "value",
    "features", "history", "inheritors", "protection", "related_works",
    "transmission_status",
)


def validate_media_path(value: str, label: str) -> str:
    """校验站内媒体相对路径（空串 = 无图，放行）。

    只放行 ``/media/`` 前缀的站内相对路径：封死 ``javascript:``/
    ``data:``/``//host`` 等跨站或伪协议注入面——报告模板与前端渲染都会
    把该值写入 ``img`` 属性，取值必须在进领域层时就被收紧。
    """
    if value == "":
        return value
    if not isinstance(value, str) or not value.startswith(MEDIA_PATH_PREFIX):
        raise HarnessRuntimeError.from_error(
            code=ErrorCode.VALIDATION_ERROR,
            message=f"{label}必须为站内媒体路径",
        )
    tail = value[len(MEDIA_PATH_PREFIX):]
    if not tail or ".." in tail or ":" in tail \
            or "//" in tail or "\\" in tail:
        raise HarnessRuntimeError.from_error(
            code=ErrorCode.VALIDATION_ERROR,
            message=f"{label}格式不合法",
        )
    return value


@dataclass(frozen=True)
class HeritageProjectProfile:
    """非遗项目的公开内容事实（只读事实源返回；缺失即空串，不编造）。

    承载业务库中已有的公开文本字段：级别/批次、类别、地区、简介、价值、
    特色、历史、代表性传承人、保护措施（常含传习所/工坊等载体信息）、
    相关作品、存续状况，以及站内媒体路径。**只承载公开字段**，不含任何
    非公开列。

    空值语义：源字段为空即空串——呈现层据此整段省略，不得渲染占位
    假数据；``image_paths`` 为空即无图。字段内容原样承载（不做摘要、
    不做改写），摘取长度由呈现层决定。
    """

    heritage_id: str
    name: str
    category: str = ""
    level: str = ""
    batch: str = ""
    region: str = ""
    introduction: str = ""
    value: str = ""
    features: str = ""
    history: str = ""
    inheritors: str = ""
    protection: str = ""
    related_works: str = ""
    transmission_status: str = ""
    main_image_path: str = ""
    image_paths: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        validate_heritage_id(self.heritage_id)
        if not isinstance(self.name, str) or not self.name.strip():
            raise HarnessRuntimeError.from_error(
                code=ErrorCode.VALIDATION_ERROR, message="项目名称缺失",
            )
        for field_name in _PROFILE_TEXT_FIELDS:
            if not isinstance(getattr(self, field_name), str):
                raise HarnessRuntimeError.from_error(
                    code=ErrorCode.VALIDATION_ERROR,
                    message="项目内容字段不合法",
                )
        validate_media_path(self.main_image_path, "项目主图路径")
        object.__setattr__(self, "image_paths", tuple(self.image_paths or ()))
        for path in self.image_paths:
            validate_media_path(path, "项目图集路径")


@runtime_checkable
class HeritageProfileReader(Protocol):
    """非遗项目内容事实读取协议（独立只读 allow-list；domain 只定边界）。

    与 :class:`HeritageLocationReader` 分离：地点事实是**排程必需**
    （缺席 → 待确认项），内容事实是**呈现增强**（缺席 → 该站只呈现已有的
    排程信息，不阻塞行程结构、不生成待确认项）。实现方属
    ``infrastructure/``，复用既有只读连接模式，禁写业务库。
    """

    async def read_profiles(
        self, heritage_ids: Sequence[str],
    ) -> Mapping[str, HeritageProjectProfile]:
        """按稳定 ID 批量读取公开内容事实（缺失 ID 不在返回映射中）。"""
        ...  # pragma: no cover


# ── 非遗项目条件查询（模型侧只读查询面，B07-C33） ─────────────────────────

#: 单次查询返回行数上限（数据暴露硬边界）：查询面不能退化成业务库导出
#: 接口，任何条件都必须带 ``LIMIT``。**这不是面向模型的可见上限**——模型
#: 一次能看到多少条由工具层（``heritage_tools.TOOL_ITEM_LIMIT``）另行收口；
#: 两个数分开，是因为约束的东西不同：这里是"一次从库里取出多少行"，
#: 那里是"一次塞进模型上下文多少条"。
MAX_QUERY_LIMIT = 200
DEFAULT_QUERY_LIMIT = 5

#: 单个文本条件（名称/类别/地区）的字符上限；超长即拒绝，**不静默截断**
#: ——截断会让「确实没有」与「条件被系统改过」在结果里无法区分。
QUERY_TEXT_MAX_LENGTH = 32

#: LIKE 元字符拒收（不做转义）。转义是否成立取决于服务器 ``sql_mode``
#: 是否含 ``NO_BACKSLASH_ESCAPES``，同一段 SQL 在不同实例语义不同；拒收
#: 是确定性的，且非遗名称/类别/地区不含这些字符。
_QUERY_FORBIDDEN_CHARS = ("%", "_", "\\")


def _validate_query_text(value: str | None, label: str) -> str | None:
    """查询文本条件：空白串归一为「无条件」；非法形态 fail-closed。"""
    if value is None:
        return None
    if not isinstance(value, str):
        raise HarnessRuntimeError.from_error(
            code=ErrorCode.VALIDATION_ERROR, message=f"{label}必须为文本",
        )
    text = value.strip()
    if not text:
        return None
    if len(text) > QUERY_TEXT_MAX_LENGTH:
        raise HarnessRuntimeError.from_error(
            code=ErrorCode.VALIDATION_ERROR,
            message=f"{label}过长（最多 {QUERY_TEXT_MAX_LENGTH} 字）",
        )
    if any(char in text for char in _QUERY_FORBIDDEN_CHARS):
        raise HarnessRuntimeError.from_error(
            code=ErrorCode.VALIDATION_ERROR,
            message=f"{label}含不支持的字符（% _ \\ 不接受）",
        )
    return text


@dataclass(frozen=True)
class HeritageQuerySpec:
    """非遗项目条件查询（只读；至少给出一个条件）。

    条件语义：``heritage_id`` 为精确主键；``name_contains``/``category``/
    ``region`` 均为**包含匹配**——业务库 ``region`` 存"陕西省西安市"这类
    全称，且用户与模型说得出的是"西安"这种简称，只有包含匹配才对得上。

    本值对象只描述**查询条件**，不承载结果：结果复用既有事实值对象
    （:class:`HeritageProjectProfile` / :class:`HeritageProjectLocation`），
    不为查询另造一套投影。
    """

    heritage_id: str | None = None
    name_contains: str | None = None
    category: str | None = None
    region: str | None = None
    limit: int = DEFAULT_QUERY_LIMIT

    def __post_init__(self) -> None:
        if self.heritage_id is not None:
            validate_heritage_id(self.heritage_id)
        object.__setattr__(
            self, "name_contains",
            _validate_query_text(self.name_contains, "名称条件"),
        )
        object.__setattr__(
            self, "category", _validate_query_text(self.category, "类别条件"),
        )
        object.__setattr__(
            self, "region", _validate_query_text(self.region, "地区条件"),
        )
        if isinstance(self.limit, bool) or not isinstance(self.limit, int):
            raise HarnessRuntimeError.from_error(
                code=ErrorCode.VALIDATION_ERROR, message="行数上限必须为整数",
            )
        if not 1 <= self.limit <= MAX_QUERY_LIMIT:
            raise HarnessRuntimeError.from_error(
                code=ErrorCode.VALIDATION_ERROR,
                message=f"行数上限必须在 1~{MAX_QUERY_LIMIT} 之间",
            )
        if self.heritage_id is None and not (
            self.name_contains or self.category or self.region
        ):
            # 无条件即全表扫描的入口：拒绝，而不是替调用方补一个条件。
            raise HarnessRuntimeError.from_error(
                code=ErrorCode.VALIDATION_ERROR, message="至少给出一个查询条件",
            )


@runtime_checkable
class HeritageQueryReader(Protocol):
    """非遗项目条件查询协议（独立只读 allow-list；domain 只定边界）。

    与按 ID 批量读取的两个事实源分离，理由有三：消费者不同（本协议供
    模型侧只读查询，前者供排程与呈现）、边界不同（本协议有行数上限与
    条件过滤，前者是按 ID 精确批量）、以及**演进隔离**——往既有
    ``runtime_checkable`` 协议上加方法会让所有既有测试替身一夜之间不再
    满足协议，两类能力不应被绑在同一份契约上。

    实现方属 ``infrastructure/``，复用既有只读连接模式（session 级只读 +
    列核对 fail-closed），禁写业务库、禁 ``SELECT *``。
    """

    async def query_profiles(
        self, spec: HeritageQuerySpec,
    ) -> tuple[HeritageProjectProfile, ...]:
        """按条件查询公开内容事实（返回至多 ``spec.limit`` 条）。"""
        ...  # pragma: no cover

    async def query_locations(
        self, spec: HeritageQuerySpec,
    ) -> tuple[HeritageProjectLocation, ...]:
        """按条件查询公开地点事实（坐标缺失即 ``region`` 精度）。"""
        ...  # pragma: no cover


# ── 交通方式：开放格式词表 ───────────────────────────────────────────────

#: 当前已知交通方式（展示/与草稿域 travel_mode 对齐用途；**不是**校验
#: 封闭词表）。草稿域出行方式受控字段 owner 是 ``Agent.domain.planning``。
KNOWN_TRANSPORT_MODES: frozenset[str] = frozenset(
    {"self_driving", "public_transport", "charter", "walking_transfer",
     "high_speed_rail"}
)

_TRANSPORT_MODE_PATTERN = re.compile(r"^[a-z][a-z0-9_]{0,31}$")


def validate_transport_mode(value: str) -> str:
    """交通方式开放词表校验：仅校验格式，不封闭取值（可扩展）。

    已知四方式（自驾/公共交通/包车/步行接驳）∈ ``KNOWN_TRANSPORT_MODES``；
    未来"高铁/航班/渡轮"等新方式只需提供同格式新词，无需修改本模块——
    新增能力走"新 provider 协议/新值对象"扩展点，不污染既有领域模型。
    """
    if not isinstance(value, str) or not _TRANSPORT_MODE_PATTERN.match(value):
        raise HarnessRuntimeError.from_error(
            code=ErrorCode.VALIDATION_ERROR, message="交通方式格式不合法",
        )
    return value


# ── Provider 返回值对象（携带 provenance 与可靠性标记） ─────────────────

_DATE_ISO_PATTERN = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def _validate_iso_date(value: str, label: str) -> None:
    if not isinstance(value, str) or not _DATE_ISO_PATTERN.match(value):
        raise HarnessRuntimeError.from_error(
            code=ErrorCode.VALIDATION_ERROR, message=f"{label}格式须为 yyyy-mm-dd",
        )


@dataclass(frozen=True)
class WeatherWindow:
    """一个天气窗口（时间范围 + 安全摘要 + 信息级可靠性 + 地点归属）。

    ``summary`` 只允许 provider 的固定安全摘要文本（不含异常正文）；
    ``information_status=unavailable`` 时 ``summary`` 必须为空字符串
    （不编造"晴"占位）。``location_name``/``admin_region`` 标注窗口对应
    的行程地点（跨城市多天行程的窗口必须可追溯到地点；无归属信息时
    明确存空值，不编造归属）。
    """

    date_start: str
    date_end: str
    summary: str
    information_status: InformationStatus
    location_name: str = ""
    admin_region: str = ""

    def __post_init__(self) -> None:
        _validate_iso_date(self.date_start, "窗口开始日期")
        _validate_iso_date(self.date_end, "窗口结束日期")
        if self.date_end < self.date_start:
            raise HarnessRuntimeError.from_error(
                code=ErrorCode.VALIDATION_ERROR, message="窗口结束日期早于开始日期",
            )
        if not isinstance(self.summary, str):
            raise HarnessRuntimeError.from_error(
                code=ErrorCode.VALIDATION_ERROR, message="天气摘要不合法",
            )
        if not isinstance(self.location_name, str) or not isinstance(
            self.admin_region, str
        ):
            raise HarnessRuntimeError.from_error(
                code=ErrorCode.VALIDATION_ERROR, message="天气窗口归属不合法",
            )
        if not isinstance(self.information_status, InformationStatus):
            raise HarnessRuntimeError.from_error(
                code=ErrorCode.VALIDATION_ERROR, message="天气信息状态不合法",
            )
        if (self.information_status is InformationStatus.UNAVAILABLE
                and self.summary):
            raise HarnessRuntimeError.from_error(
                code=ErrorCode.VALIDATION_ERROR,
                message="不可用窗口不得携带摘要文本",
            )


@dataclass(frozen=True)
class WeatherSnapshot:
    """一次天气能力调用的返回（能力状态 + 窗口列表；可为空列表）。"""

    capability: CapabilityStatus
    windows: tuple[WeatherWindow, ...] = ()

    def __post_init__(self) -> None:
        if not isinstance(self.capability, CapabilityStatus):
            raise HarnessRuntimeError.from_error(
                code=ErrorCode.VALIDATION_ERROR, message="能力状态不合法",
            )
        object.__setattr__(
            self, "windows", tuple(self.windows or ())
        )
        for window in self.windows:
            if not isinstance(window, WeatherWindow):
                raise HarnessRuntimeError.from_error(
                    code=ErrorCode.VALIDATION_ERROR, message="天气窗口结构不合法",
                )


@dataclass(frozen=True)
class RouteSummary:
    """一次路线能力调用的返回（距离/时长/方式 + 可靠性标记）。

    ``information_status=confirmed`` 时距离与时长必须非 None（已确认却
    无数据即矛盾，fail-closed）；``estimated`` 允许缺失单项。
    """

    capability: CapabilityStatus
    transport_mode: str
    distance_km: float | None = None
    duration_minutes: int | None = None
    information_status: InformationStatus = InformationStatus.ESTIMATED

    def __post_init__(self) -> None:
        if not isinstance(self.capability, CapabilityStatus):
            raise HarnessRuntimeError.from_error(
                code=ErrorCode.VALIDATION_ERROR, message="能力状态不合法",
            )
        validate_transport_mode(self.transport_mode)
        if not isinstance(self.information_status, InformationStatus):
            raise HarnessRuntimeError.from_error(
                code=ErrorCode.VALIDATION_ERROR, message="路线信息状态不合法",
            )
        if isinstance(self.distance_km, bool) or (
            self.distance_km is not None
            and not isinstance(self.distance_km, (int, float))
        ):
            raise HarnessRuntimeError.from_error(
                code=ErrorCode.VALIDATION_ERROR, message="距离数值不合法",
            )
        if isinstance(self.duration_minutes, bool) or (
            self.duration_minutes is not None
            and not isinstance(self.duration_minutes, int)
        ):
            raise HarnessRuntimeError.from_error(
                code=ErrorCode.VALIDATION_ERROR, message="时长数值不合法",
            )
        if (self.information_status is InformationStatus.CONFIRMED
                and (self.distance_km is None or self.duration_minutes is None)):
            raise HarnessRuntimeError.from_error(
                code=ErrorCode.VALIDATION_ERROR,
                message="已确认路线必须携带距离与时长",
            )
        if (self.information_status is InformationStatus.UNAVAILABLE
                and (self.distance_km is not None or self.duration_minutes is not None)):
            raise HarnessRuntimeError.from_error(
                code=ErrorCode.VALIDATION_ERROR,
                message="不可用路线不得携带距离或时长",
            )
        if self.distance_km is not None and self.distance_km < 0:
            raise HarnessRuntimeError.from_error(
                code=ErrorCode.VALIDATION_ERROR, message="距离不得为负",
            )
        if self.duration_minutes is not None and self.duration_minutes < 0:
            raise HarnessRuntimeError.from_error(
                code=ErrorCode.VALIDATION_ERROR, message="时长不得为负",
            )


@dataclass(frozen=True)
class TransitOption:
    """一种交通方式下的可达性估算（无数据即 None，不编造）。"""

    transport_mode: str
    reachable: bool
    estimated_minutes: int | None = None
    information_status: InformationStatus = InformationStatus.ESTIMATED
    note: str = ""

    def __post_init__(self) -> None:
        validate_transport_mode(self.transport_mode)
        if not isinstance(self.reachable, bool):
            raise HarnessRuntimeError.from_error(
                code=ErrorCode.VALIDATION_ERROR, message="可达性不合法",
            )
        if isinstance(self.estimated_minutes, bool) or (
            self.estimated_minutes is not None
            and not isinstance(self.estimated_minutes, int)
        ):
            raise HarnessRuntimeError.from_error(
                code=ErrorCode.VALIDATION_ERROR, message="时长数值不合法",
            )
        if self.estimated_minutes is not None and self.estimated_minutes < 0:
            raise HarnessRuntimeError.from_error(
                code=ErrorCode.VALIDATION_ERROR, message="时长不得为负",
            )
        if not isinstance(self.information_status, InformationStatus):
            raise HarnessRuntimeError.from_error(
                code=ErrorCode.VALIDATION_ERROR, message="交通信息状态不合法",
            )
        if (self.information_status is InformationStatus.UNAVAILABLE
                and self.estimated_minutes is not None):
            raise HarnessRuntimeError.from_error(
                code=ErrorCode.VALIDATION_ERROR,
                message="不可用交通不得携带时长",
            )
        if not isinstance(self.note, str):
            raise HarnessRuntimeError.from_error(
                code=ErrorCode.VALIDATION_ERROR, message="交通说明不合法",
            )


@dataclass(frozen=True)
class TransitSnapshot:
    """一次交通能力调用的返回（能力状态 + 方式可达性列表）。"""

    capability: CapabilityStatus
    options: tuple[TransitOption, ...] = ()

    def __post_init__(self) -> None:
        if not isinstance(self.capability, CapabilityStatus):
            raise HarnessRuntimeError.from_error(
                code=ErrorCode.VALIDATION_ERROR, message="能力状态不合法",
            )
        object.__setattr__(self, "options", tuple(self.options or ()))
        for option in self.options:
            if not isinstance(option, TransitOption):
                raise HarnessRuntimeError.from_error(
                    code=ErrorCode.VALIDATION_ERROR, message="交通选项结构不合法",
                )


# ── 真实路网距离（一对多；B07-C34） ──────────────────────────────────────

#: 测距口径三态（**不是**交通方式）：``driving`` 驾车路网 / ``walking``
#: 步行路网 / ``straight_line`` 球面直线。直线不是路网距离，展示时必须
#: 与行车距离可辨——把它塞进 ``transport_mode`` 是范畴错误：直线是一种
#: "怎么量"，不是一种"怎么走"。
DISTANCE_KINDS: frozenset[str] = frozenset(
    {"driving", "walking", "straight_line"}
)


class DistanceDirection(str, Enum):
    """一次距离测量的方向口径（路网距离**不对称**，必须如实标注）。

    ``A→B`` 与 ``B→A`` 在有单行线/匝道/单向环岛的地方不相等，陕西山区
    路网尤其明显。批量测距接口常只提供"多起点 → 单终点"形态，要回答
    "一个起点到多个终点"就必须把两者对调，测出来的实际是**回程**距离。
    把它标出来，调用方才能如实说明或改按单点正向重测；不标就等于把回程
    数字当成去程事实写进报告。
    """

    FORWARD = "forward"  # origin → destination（契约要求的方向）
    REVERSE = "reverse"  # destination → origin（批量接口只能反向时的实际口径）


@dataclass(frozen=True)
class DistanceMeasurement:
    """一条 origin → destination 的距离测量（口径逐条标明）。

    ``kind`` 逐条携带而非由整批统一，是为了容纳"这一对退化成直线估算"
    这种混合情形；``information_status`` 与既有 ``RouteSummary`` 同口径：
    ``confirmed`` 必须同时有距离与时长，``unavailable`` 两者必须都无。

    直线口径**不得携带时长**：球面直线推不出行车时间。该约束与"confirmed
    必须有距离与时长"叠加后，自动排除了"直线距离被标成已确认路网距离"
    这一自相矛盾的状态，无需额外规则。
    """

    destination: LocationRef
    kind: str
    direction: DistanceDirection = DistanceDirection.FORWARD
    distance_km: float | None = None
    duration_minutes: int | None = None
    information_status: InformationStatus = InformationStatus.ESTIMATED

    def __post_init__(self) -> None:
        if not isinstance(self.destination, LocationRef):
            raise HarnessRuntimeError.from_error(
                code=ErrorCode.VALIDATION_ERROR, message="距离测量终点缺失",
            )
        if self.kind not in DISTANCE_KINDS:
            raise HarnessRuntimeError.from_error(
                code=ErrorCode.VALIDATION_ERROR, message="测距口径不合法",
            )
        if not isinstance(self.direction, DistanceDirection):
            raise HarnessRuntimeError.from_error(
                code=ErrorCode.VALIDATION_ERROR, message="测距方向不合法",
            )
        if not isinstance(self.information_status, InformationStatus):
            raise HarnessRuntimeError.from_error(
                code=ErrorCode.VALIDATION_ERROR, message="距离信息状态不合法",
            )
        if isinstance(self.distance_km, bool) or (
            self.distance_km is not None
            and not isinstance(self.distance_km, (int, float))
        ):
            raise HarnessRuntimeError.from_error(
                code=ErrorCode.VALIDATION_ERROR, message="距离数值不合法",
            )
        if isinstance(self.duration_minutes, bool) or (
            self.duration_minutes is not None
            and not isinstance(self.duration_minutes, int)
        ):
            raise HarnessRuntimeError.from_error(
                code=ErrorCode.VALIDATION_ERROR, message="时长数值不合法",
            )
        if self.distance_km is not None and self.distance_km < 0:
            raise HarnessRuntimeError.from_error(
                code=ErrorCode.VALIDATION_ERROR, message="距离不得为负",
            )
        if self.duration_minutes is not None and self.duration_minutes < 0:
            raise HarnessRuntimeError.from_error(
                code=ErrorCode.VALIDATION_ERROR, message="时长不得为负",
            )
        if (self.information_status is InformationStatus.CONFIRMED
                and (self.distance_km is None or self.duration_minutes is None)):
            raise HarnessRuntimeError.from_error(
                code=ErrorCode.VALIDATION_ERROR,
                message="已确认距离必须携带距离与时长",
            )
        if (self.information_status is InformationStatus.UNAVAILABLE
                and (self.distance_km is not None
                     or self.duration_minutes is not None)):
            raise HarnessRuntimeError.from_error(
                code=ErrorCode.VALIDATION_ERROR,
                message="不可用距离不得携带距离或时长",
            )
        if self.kind == "straight_line" and self.duration_minutes is not None:
            raise HarnessRuntimeError.from_error(
                code=ErrorCode.VALIDATION_ERROR,
                message="直线距离不得携带时长",
            )


@dataclass(frozen=True)
class DistanceBatch:
    """一次一对多测距的返回（能力状态 + 逐条测量）。

    顺序契约（硬约束）：``measurements`` 与调用方传入的 ``destinations``
    **同序等长**——测不出来的那一条以 ``unavailable`` **占位**，不得省略。
    多数批量测距接口按**输入位置序号**回填结果（不返回坐标），省略任意
    一条都会让其后所有距离静默错位到另一个项目上；而错位的距离没有任何
    可见症状，只会让报告里出现一个看着合理的错数字。

    失败语义与既有 provider 一致：能力未装配/上游失败抛
    :func:`provider_unavailable_error`；``capability`` 表达可用/降级。
    """

    capability: CapabilityStatus
    origin: LocationRef
    transport_mode: str
    measurements: tuple[DistanceMeasurement, ...] = ()

    def __post_init__(self) -> None:
        if not isinstance(self.capability, CapabilityStatus):
            raise HarnessRuntimeError.from_error(
                code=ErrorCode.VALIDATION_ERROR, message="能力状态不合法",
            )
        if not isinstance(self.origin, LocationRef):
            raise HarnessRuntimeError.from_error(
                code=ErrorCode.VALIDATION_ERROR, message="测距起点缺失",
            )
        validate_transport_mode(self.transport_mode)
        object.__setattr__(
            self, "measurements", tuple(self.measurements or ())
        )
        for measurement in self.measurements:
            if not isinstance(measurement, DistanceMeasurement):
                raise HarnessRuntimeError.from_error(
                    code=ErrorCode.VALIDATION_ERROR,
                    message="距离测量结构不合法",
                )
        if self.measurements and self.origin.longitude is None:
            raise HarnessRuntimeError.from_error(
                code=ErrorCode.VALIDATION_ERROR,
                message="起点未解析坐标时不得给出距离测量",
            )
        if self.measurements and not self.capability.is_usable:
            raise HarnessRuntimeError.from_error(
                code=ErrorCode.VALIDATION_ERROR,
                message="能力不可用时不得携带距离测量",
            )


# ── POI 检索（周边/关键词/详情；B07-C34） ────────────────────────────────

#: 关键词长度上限（**不**沿用查询面的 LIKE 元字符拒收规则——那条规则是
#: 业务库方言的约束，地图接口不吃这一套，照搬只是把无关限制强加给用户）。
#: 这里只防模型把一整段话塞进关键词。
POI_KEYWORD_MAX_LENGTH = 32

#: 单次检索返回条数上限（模型上下文边界，与"一次从库里取多少行"分开）。
MAX_POI_LIMIT = 20
DEFAULT_POI_LIMIT = 10

#: 周边检索半径（米）。低于下限谈不上"周边"，高于上限越界到另一个地市。
MIN_POI_RADIUS_METERS = 100
MAX_POI_RADIUS_METERS = 50000
DEFAULT_POI_RADIUS_METERS = 3000


def validate_poi_keywords(value: str, *, required: bool = False) -> str:
    """检索关键词：去空白；``required`` 为真时空白即拒绝。

    周边检索可以不带关键词（"这一带有什么"是合法问法），关键词检索不行
    ——同一个字段在两种用法下合法集不同，所以由调用方声明 ``required``，
    而不是在校验器里替它猜。
    """
    if not isinstance(value, str):
        raise HarnessRuntimeError.from_error(
            code=ErrorCode.VALIDATION_ERROR, message="检索关键词必须为文本",
        )
    text = value.strip()
    if not text:
        if required:
            raise HarnessRuntimeError.from_error(
                code=ErrorCode.VALIDATION_ERROR, message="检索关键词缺失",
            )
        return ""
    if len(text) > POI_KEYWORD_MAX_LENGTH:
        raise HarnessRuntimeError.from_error(
            code=ErrorCode.VALIDATION_ERROR,
            message=f"检索关键词过长（最多 {POI_KEYWORD_MAX_LENGTH} 字）",
        )
    return text


def validate_poi_limit(value: int) -> int:
    """检索条数上限（1~``MAX_POI_LIMIT``；布尔值不算整数）。"""
    if isinstance(value, bool) or not isinstance(value, int):
        raise HarnessRuntimeError.from_error(
            code=ErrorCode.VALIDATION_ERROR, message="检索条数上限必须为整数",
        )
    if not 1 <= value <= MAX_POI_LIMIT:
        raise HarnessRuntimeError.from_error(
            code=ErrorCode.VALIDATION_ERROR,
            message=f"检索条数上限必须在 1~{MAX_POI_LIMIT} 之间",
        )
    return value


def validate_poi_radius(value: int) -> int:
    """周边检索半径（``MIN_POI_RADIUS_METERS``~``MAX_POI_RADIUS_METERS``）。"""
    if isinstance(value, bool) or not isinstance(value, int):
        raise HarnessRuntimeError.from_error(
            code=ErrorCode.VALIDATION_ERROR, message="检索半径必须为整数米",
        )
    if not MIN_POI_RADIUS_METERS <= value <= MAX_POI_RADIUS_METERS:
        raise HarnessRuntimeError.from_error(
            code=ErrorCode.VALIDATION_ERROR,
            message=(f"检索半径必须在 {MIN_POI_RADIUS_METERS}~"
                     f"{MAX_POI_RADIUS_METERS} 米之间"),
        )
    return value


@dataclass(frozen=True)
class PoiHit:
    """一条 POI 检索结果（只承载地图提供方能证实的地理事实）。

    刻意**不含**营业时间/电话/评分/价格：平台已把这类字段划为事实范围外
    （见 ``PENDING_ITEM_KINDS`` 的 ``not_in_scope``）。带进来只会让模型把
    它们当成平台已确认的事实复述——字段不进契约，就没有被复述的机会。
    同理不含图片：地图检索给的是**外站图片直链**，既进不了本站 ``/media/``
    白名单，也不该由我们代为热链。

    **实测约束（高德 MCP 检索面）**：它的检索结果每条只有
    ``id``/``name``/``address``/``typecode``/``photo`` 五项——**不带坐标、
    不带距离、不带行政区**。因此坐标与距离字段在本契约里是"有则填、无则
    空"，不是"必然有"：拿不到坐标的检索结果**无法参与路网测距，也无法按
    邻近排序**，调用方必须如实交代"只能给出名单、给不出远近"，不得用旁路
    自算的数字冒充提供方数据。

    ``category`` 是**可读类别名**（可能为空），``category_code`` 是提供方
    的类别编码（如高德的 ``typecode``）。两者分开，是因为编码不是类别名：
    把 ``110202`` 填进 ``category`` 只会被渲染层当成类别原样念给用户。
    编码**可以是多值的**（实测高德会返回 ``110210|110204`` 这种分隔串），
    原样保留、不拆不译——拆分只是把"看不懂"换成"看错了"。
    ``straight_line_distance_meters`` 若存在**只可能是直线**，故命名里显式
    带 ``straight_line``——它不得被当作路网行车距离引用；需要行车距离时走
    :class:`RouteDistanceProvider`。
    """

    poi_id: str
    name: str
    category: str = ""
    category_code: str = ""
    address: str = ""
    admin_region: str = ""
    longitude: str | None = None
    latitude: str | None = None
    straight_line_distance_meters: int | None = None

    def __post_init__(self) -> None:
        for label, value in (
            ("检索结果标识", self.poi_id), ("检索结果名称", self.name),
        ):
            if not isinstance(value, str) or not value.strip():
                raise HarnessRuntimeError.from_error(
                    code=ErrorCode.VALIDATION_ERROR, message=f"{label}缺失",
                )
        for label, value in (
            ("检索结果类别", self.category),
            ("检索结果类别编码", self.category_code),
            ("检索结果地址", self.address),
            ("检索结果行政区", self.admin_region),
        ):
            if not isinstance(value, str):
                raise HarnessRuntimeError.from_error(
                    code=ErrorCode.VALIDATION_ERROR, message=f"{label}不合法",
                )
        has_lon = self.longitude is not None
        has_lat = self.latitude is not None
        if has_lon != has_lat:
            raise HarnessRuntimeError.from_error(
                code=ErrorCode.VALIDATION_ERROR, message="经纬度必须成对提供",
            )
        if has_lon:
            _validate_coordinate_pair(self.longitude, self.latitude)
        if isinstance(self.straight_line_distance_meters, bool) or (
            self.straight_line_distance_meters is not None
            and not isinstance(self.straight_line_distance_meters, int)
        ):
            raise HarnessRuntimeError.from_error(
                code=ErrorCode.VALIDATION_ERROR, message="检索结果距离数值不合法",
            )
        if (self.straight_line_distance_meters is not None
                and self.straight_line_distance_meters < 0):
            raise HarnessRuntimeError.from_error(
                code=ErrorCode.VALIDATION_ERROR, message="检索结果距离不得为负",
            )


@dataclass(frozen=True)
class PoiSearchResult:
    """一次 POI 检索的返回（能力状态 + 结果列表；可为空）。

    三种缺席互不等价，必须可区分：能力未装配/失败 → 抛
    :func:`provider_unavailable_error`；能力可用但**搜到 0 条** → 可用能力
    + 空 ``hits``（这是"这一带确实没有"，不是"我们查不了"）。
    """

    capability: CapabilityStatus
    hits: tuple[PoiHit, ...] = ()

    def __post_init__(self) -> None:
        if not isinstance(self.capability, CapabilityStatus):
            raise HarnessRuntimeError.from_error(
                code=ErrorCode.VALIDATION_ERROR, message="能力状态不合法",
            )
        object.__setattr__(self, "hits", tuple(self.hits or ()))
        for hit in self.hits:
            if not isinstance(hit, PoiHit):
                raise HarnessRuntimeError.from_error(
                    code=ErrorCode.VALIDATION_ERROR, message="检索结果结构不合法",
                )
        if self.hits and not self.capability.is_usable:
            raise HarnessRuntimeError.from_error(
                code=ErrorCode.VALIDATION_ERROR,
                message="能力不可用时不得携带检索结果",
            )


@dataclass(frozen=True)
class PoiDetail:
    """一次 POI 详情查询的返回（两种缺席可区分）。

    - 能力未装配/失败：抛 :func:`provider_unavailable_error`（与其它
      provider 一致，不靠返回值里的状态码表达硬失败）；
    - 能力可用但**查无此 ID**：可用能力 + 空 ``hit``——这是"提供方明确
      答复没有这个 POI"，与"我们查不了"是两件事，也不能编造占位。
    """

    capability: CapabilityStatus
    hit: PoiHit | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.capability, CapabilityStatus):
            raise HarnessRuntimeError.from_error(
                code=ErrorCode.VALIDATION_ERROR, message="能力状态不合法",
            )
        if self.hit is not None and not isinstance(self.hit, PoiHit):
            raise HarnessRuntimeError.from_error(
                code=ErrorCode.VALIDATION_ERROR, message="检索详情结构不合法",
            )
        if self.hit is not None and not self.capability.is_usable:
            raise HarnessRuntimeError.from_error(
                code=ErrorCode.VALIDATION_ERROR,
                message="能力不可用时不得携带检索详情",
            )


# ── 取舍说明与候选行程结构化模型 ─────────────────────────────────────────

#: 取舍类型受控词表（偏好与可行性冲突的说明分类；B07-C15 起
#: ``transport_unreachable`` 承载"所选交通方式可达性冲突"）。
TRADEOFF_KINDS: frozenset[str] = frozenset(
    {"dropped_conflict", "reordered", "time_constraint", "other",
     "transport_unreachable"}
)

#: 偏好三级（与草稿域三级偏好语义对齐；知识库补足为第三级）。
PREFERENCE_PRIORITIES: frozenset[str] = frozenset(
    {"manual", "favorites", "knowledge_fill"}
)

#: 候选行程待确认项类型词表（事实缺口的结构化承载：地点缺失/歧义/
#: 不可解析、能力不可用、天气不可用等——不硬塞也不静默丢弃）。
PENDING_ITEM_KINDS: frozenset[str] = frozenset(
    {
        "missing_location",       # 项目在事实源缺坐标/地点事实
        "ambiguous_location",     # 地点解析返回多个候选（须用户确认）
        "unresolvable_location",  # 地点解析失败（无候选）
        "provider_unavailable",   # 地点解析/路线/交通能力未装配或失败
        "weather_unavailable",    # 天气窗口不可用（超出预报期等）
        "not_in_scope",           # 平台事实范围外（开放时间/门票/场次等）
        "other",
    }
)


@dataclass(frozen=True)
class ItineraryPendingItem:
    """候选行程待确认项（blocked 候选的可见承载；requires_confirmation 默认 True）。

    ``reason`` 为确定性固定文案（不含 provider 名、URL、异常正文）；
    ``heritage_id`` 仅在缺口指向具体项目时非空。
    """

    kind: str
    reason: str
    heritage_id: str | None = None
    requires_confirmation: bool = True

    def __post_init__(self) -> None:
        if self.kind not in PENDING_ITEM_KINDS:
            raise HarnessRuntimeError.from_error(
                code=ErrorCode.VALIDATION_ERROR, message="待确认项类型不合法",
            )
        if not isinstance(self.reason, str) or not self.reason.strip():
            raise HarnessRuntimeError.from_error(
                code=ErrorCode.VALIDATION_ERROR, message="待确认项说明缺失",
            )
        if self.heritage_id is not None:
            validate_heritage_id(self.heritage_id)


@dataclass(frozen=True)
class TradeOffNote:
    """一条取舍说明（偏好让位于路线可行性时必须记录，可审计）。

    ``requires_confirmation`` 默认 True：取舍必须经用户确认，不得静默
    硬塞或静默丢弃（正式规格 §7.5 引导规则 2 的结构化承载）。
    """

    kind: str
    reason: str
    heritage_id: str | None = None
    requires_confirmation: bool = True

    def __post_init__(self) -> None:
        if self.kind not in TRADEOFF_KINDS:
            raise HarnessRuntimeError.from_error(
                code=ErrorCode.VALIDATION_ERROR, message="取舍类型不合法",
            )
        if not isinstance(self.reason, str) or not self.reason.strip():
            raise HarnessRuntimeError.from_error(
                code=ErrorCode.VALIDATION_ERROR, message="取舍说明缺失",
            )
        if self.heritage_id is not None:
            validate_heritage_id(self.heritage_id)


@dataclass(frozen=True)
class ItineraryStop:
    """候选行程停靠点（稳定 heritage identity + 地点 + 偏好层级）。"""

    heritage_id: str
    location: LocationRef
    preference_priority: str
    visit_note: str = ""
    information_status: InformationStatus = InformationStatus.NEEDS_CONFIRMATION

    def __post_init__(self) -> None:
        validate_heritage_id(self.heritage_id)
        if not isinstance(self.location, LocationRef):
            raise HarnessRuntimeError.from_error(
                code=ErrorCode.VALIDATION_ERROR, message="停靠点地点缺失",
            )
        if self.preference_priority not in PREFERENCE_PRIORITIES:
            raise HarnessRuntimeError.from_error(
                code=ErrorCode.VALIDATION_ERROR, message="停靠点偏好层级不合法",
            )
        if not isinstance(self.visit_note, str):
            raise HarnessRuntimeError.from_error(
                code=ErrorCode.VALIDATION_ERROR, message="停靠点说明不合法",
            )
        if not isinstance(self.information_status, InformationStatus):
            raise HarnessRuntimeError.from_error(
                code=ErrorCode.VALIDATION_ERROR, message="停靠点信息状态不合法",
            )


#: 单日时间轴条目类型（B07-C20）：行车段 / 项目停留 / 用餐时段。
TIME_BLOCK_KINDS: frozenset[str] = frozenset({"travel", "visit", "meal", "rest"})

#: ``HH:MM``（小时 00–29：跨零点游程按 24:30 之类的续排写法承载，不伪造日期）。
_TIME_OF_DAY_PATTERN = re.compile(r"^([0-2]\d):([0-5]\d)$")


def _validate_time_of_day(value: str, label: str) -> None:
    if not isinstance(value, str) or not _TIME_OF_DAY_PATTERN.match(value):
        raise HarnessRuntimeError.from_error(
            code=ErrorCode.VALIDATION_ERROR, message=f"{label}格式不合法",
        )


@dataclass(frozen=True)
class ItineraryTimeBlock:
    """单日时间轴条目（B07-C20：让「这一天怎么过」可读）。

    ``kind`` 三态：``travel``（行车段）/ ``visit``（项目停留）/
    ``meal``（用餐时段）。时刻为**排程参考值**：由固定出发时刻假设 +
    真实行车时长（``RouteProvider``）+ 平台建议停留时长推导，
    ``information_status`` 如实标注可靠度——计划性时段（用餐）为
    ``needs_confirmation``，里程/时长来自 provider 的为 ``estimated``。

    ``distance_km`` 仅 ``travel`` 携带（来自行程段；缺失即 None，不编造）。
    """

    kind: str
    start_time: str
    end_time: str
    label: str
    duration_minutes: int
    heritage_id: str | None = None
    distance_km: float | None = None
    information_status: InformationStatus = InformationStatus.NEEDS_CONFIRMATION

    def __post_init__(self) -> None:
        if self.kind not in TIME_BLOCK_KINDS:
            raise HarnessRuntimeError.from_error(
                code=ErrorCode.VALIDATION_ERROR, message="时间轴条目类型不合法",
            )
        _validate_time_of_day(self.start_time, "时间轴起始时刻")
        _validate_time_of_day(self.end_time, "时间轴结束时刻")
        if self.end_time < self.start_time:
            raise HarnessRuntimeError.from_error(
                code=ErrorCode.VALIDATION_ERROR, message="时间轴时刻区间不合法",
            )
        if not isinstance(self.label, str) or not self.label.strip():
            raise HarnessRuntimeError.from_error(
                code=ErrorCode.VALIDATION_ERROR, message="时间轴条目名称缺失",
            )
        if isinstance(self.duration_minutes, bool) or not isinstance(
            self.duration_minutes, int
        ) or self.duration_minutes < 0:
            raise HarnessRuntimeError.from_error(
                code=ErrorCode.VALIDATION_ERROR, message="时间轴条目时长不合法",
            )
        if self.heritage_id is not None:
            validate_heritage_id(self.heritage_id)
        if self.distance_km is not None:
            if self.kind != "travel":
                raise HarnessRuntimeError.from_error(
                    code=ErrorCode.VALIDATION_ERROR,
                    message="仅行车段可携带距离",
                )
            if isinstance(self.distance_km, bool) or not isinstance(
                self.distance_km, (int, float)
            ) or self.distance_km < 0:
                raise HarnessRuntimeError.from_error(
                    code=ErrorCode.VALIDATION_ERROR, message="行车段距离不合法",
                )
        if not isinstance(self.information_status, InformationStatus):
            raise HarnessRuntimeError.from_error(
                code=ErrorCode.VALIDATION_ERROR, message="时间轴条目信息状态不合法",
            )


@dataclass(frozen=True)
class ItineraryActivity:
    """统一、有序的行程条目；所有日期安排都只存为此值对象。"""

    activity_id: str
    kind: str
    title: str
    description: str = ""
    location: str = ""
    information_status: InformationStatus = InformationStatus.NEEDS_CONFIRMATION
    heritage_id: str | None = None
    research_record_ids: tuple[str, ...] = ()
    location_ref: LocationRef | None = None
    preference_priority: str | None = None
    visit_note: str = ""
    start_time: str | None = None
    duration_minutes: int | None = None
    source: str = "model"

    def __post_init__(self) -> None:
        if not isinstance(self.activity_id, str) or not self.activity_id.strip():
            raise HarnessRuntimeError.from_error(code=ErrorCode.VALIDATION_ERROR, message="活动标识缺失")
        if self.kind not in {"heritage", "dining", "poi", "transport", "lodging", "rest", "optional"}:
            raise HarnessRuntimeError.from_error(code=ErrorCode.VALIDATION_ERROR, message="活动类型不合法")
        if not isinstance(self.title, str) or not self.title.strip():
            raise HarnessRuntimeError.from_error(code=ErrorCode.VALIDATION_ERROR, message="活动名称缺失")
        if not all(isinstance(value, str) for value in (self.description, self.location, self.visit_note)):
            raise HarnessRuntimeError.from_error(code=ErrorCode.VALIDATION_ERROR, message="活动说明不合法")
        if self.heritage_id is not None:
            validate_heritage_id(self.heritage_id)
        elif self.kind == "heritage":
            raise HarnessRuntimeError.from_error(code=ErrorCode.VALIDATION_ERROR, message="非遗活动缺少 heritage_id")
        if not isinstance(self.information_status, InformationStatus):
            raise HarnessRuntimeError.from_error(code=ErrorCode.VALIDATION_ERROR, message="活动信息状态不合法")
        if self.location_ref is not None and not isinstance(self.location_ref, LocationRef):
            raise HarnessRuntimeError.from_error(code=ErrorCode.VALIDATION_ERROR, message="活动地点来源不合法")
        if self.preference_priority is not None and self.preference_priority not in PREFERENCE_PRIORITIES:
            raise HarnessRuntimeError.from_error(code=ErrorCode.VALIDATION_ERROR, message="活动偏好层级不合法")
        if self.start_time is not None:
            _validate_time_of_day(self.start_time, "建议开始时刻")
        if self.duration_minutes is not None and (
            isinstance(self.duration_minutes, bool)
            or not isinstance(self.duration_minutes, int)
            or self.duration_minutes < 0
        ):
            raise HarnessRuntimeError.from_error(code=ErrorCode.VALIDATION_ERROR, message="建议停留时长不合法")
        if self.source not in {"model", "user_selected", "planner", "provider"}:
            raise HarnessRuntimeError.from_error(code=ErrorCode.VALIDATION_ERROR, message="活动来源不合法")
        object.__setattr__(self, "research_record_ids", tuple(self.research_record_ids or ()))
        if any(not isinstance(item, str) or not item for item in self.research_record_ids):
            raise HarnessRuntimeError.from_error(code=ErrorCode.VALIDATION_ERROR, message="研究记录引用不合法")

    @property
    def end_time(self) -> str | None:
        if self.start_time is None or self.duration_minutes is None:
            return None
        start = int(self.start_time[:2]) * 60 + int(self.start_time[3:])
        end = start + self.duration_minutes
        return f"{end // 60:02d}:{end % 60:02d}"


@dataclass(frozen=True)
class ItineraryDay:
    """候选行程单日（日序 1 起；日期可缺省，缺省时不得伪称具体日期）。

    ``items``：唯一有序行程真相，序列顺序即模型提出的当日安排；所有
    停靠点/用餐/交通/休息均映射到同一个活动值对象。时间是建议。
    """

    day_index: int
    items: tuple[ItineraryActivity, ...] = ()
    plan_date: str | None = None
    theme: str = ""

    def __post_init__(self) -> None:
        if isinstance(self.day_index, bool) or not isinstance(self.day_index, int) \
                or self.day_index < 1:
            raise HarnessRuntimeError.from_error(
                code=ErrorCode.VALIDATION_ERROR, message="日序不合法",
            )
        if self.plan_date is not None:
            _validate_iso_date(self.plan_date, "行程日期")
        if not isinstance(self.theme, str):
            raise HarnessRuntimeError.from_error(
                code=ErrorCode.VALIDATION_ERROR, message="当日主题不合法",
            )
        object.__setattr__(self, "items", tuple(self.items or ()))
        for activity in self.items:
            if not isinstance(activity, ItineraryActivity):
                raise HarnessRuntimeError.from_error(code=ErrorCode.VALIDATION_ERROR, message="行程条目结构不合法")

    @property
    def stops(self) -> tuple[ItineraryStop, ...]:
        """排程算法内部对非遗条目的派生视图；不独立持久化。"""
        return tuple(ItineraryStop(
            heritage_id=item.heritage_id, location=item.location_ref,
            preference_priority=item.preference_priority or "knowledge_fill",
            visit_note=item.visit_note, information_status=item.information_status,
        ) for item in self.items if item.kind == "heritage" and item.heritage_id
        and item.location_ref is not None)

    @property
    def blocks(self) -> tuple[ItineraryTimeBlock, ...]:
        """报告/旧质量算法临时派生的时间视图；payload 只保存 items。"""
        kinds = {"heritage": "visit", "dining": "meal", "transport": "travel", "rest": "rest"}
        result = []
        for item in self.items:
            if item.start_time is None or item.duration_minutes is None:
                continue
            start = int(item.start_time[:2]) * 60 + int(item.start_time[3:])
            end = start + item.duration_minutes
            result.append(ItineraryTimeBlock(
                kind=kinds.get(item.kind, "visit"), start_time=item.start_time,
                end_time=f"{end // 60:02d}:{end % 60:02d}",
                label=item.title, duration_minutes=item.duration_minutes,
                heritage_id=item.heritage_id,
                information_status=item.information_status,
            ))
        return tuple(result)


def items_from_stops_and_blocks(stops, blocks, *, id_seed=None) -> tuple[ItineraryActivity, ...]:
    """One-time planner projection into the sole persisted day-item sequence.

    Visit blocks enrich their matching heritage item with proposed schedule;
    meal/rest/travel blocks become items in timeline order. Measured distance
    remains exclusively in provider-backed itinerary legs.
    """
    heritage_items = {}
    def activity_id(key):
        return (str(uuid5(NAMESPACE_URL, f"itinerary-item:{id_seed}:{key}"))
                if id_seed is not None else str(uuid4()))

    for stop in stops:
        heritage_items[stop.heritage_id] = ItineraryActivity(
            activity_id=activity_id(f"heritage:{stop.heritage_id}"), kind="heritage", title=stop.location.name,
            description=stop.visit_note, location=stop.location.name,
            information_status=stop.information_status,
            heritage_id=stop.heritage_id, location_ref=stop.location,
            preference_priority=stop.preference_priority,
            visit_note=stop.visit_note,
            source="user_selected" if stop.preference_priority == "manual" else "planner",
        )
    result: list[ItineraryActivity] = []
    visited: set[str] = set()
    for block_index, block in enumerate(blocks):
        if block.kind == "visit" and block.heritage_id in heritage_items:
            old = heritage_items[block.heritage_id]
            result.append(replace(
                old, start_time=block.start_time,
                duration_minutes=block.duration_minutes,
            ))
            visited.add(block.heritage_id)
            continue
        kind = {"meal": "dining", "rest": "rest", "travel": "transport"}.get(
            block.kind, "optional",
        )
        result.append(ItineraryActivity(
            activity_id=activity_id(f"block:{block_index}:{kind}:{block.heritage_id or ''}:{block.label}"), kind=kind, title=block.label,
            description="", location=block.label,
            information_status=block.information_status,
            heritage_id=block.heritage_id,
            location_ref=(heritage_items[block.heritage_id].location_ref
                          if block.heritage_id in heritage_items else None),
            start_time=block.start_time,
            duration_minutes=block.duration_minutes, source="planner",
        ))
    result.extend(item for heritage_id, item in heritage_items.items()
                  if heritage_id not in visited)
    return tuple(result)


@dataclass(frozen=True)
class ItineraryLeg:
    """候选行程段（两个地点之间的交通；数据缺失即 None，不编造）。"""

    from_location: LocationRef
    to_location: LocationRef
    transport_mode: str
    distance_km: float | None = None
    duration_minutes: int | None = None
    information_status: InformationStatus = InformationStatus.ESTIMATED
    source: str = ""
    from_activity_id: str | None = None
    to_activity_id: str | None = None
    research_record_id: str | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.from_location, LocationRef) or not isinstance(
            self.to_location, LocationRef
        ):
            raise HarnessRuntimeError.from_error(
                code=ErrorCode.VALIDATION_ERROR, message="行程段地点缺失",
            )
        validate_transport_mode(self.transport_mode)
        if isinstance(self.distance_km, bool) or (
            self.distance_km is not None
            and not isinstance(self.distance_km, (int, float))
        ):
            raise HarnessRuntimeError.from_error(
                code=ErrorCode.VALIDATION_ERROR, message="距离数值不合法",
            )
        if isinstance(self.duration_minutes, bool) or (
            self.duration_minutes is not None
            and not isinstance(self.duration_minutes, int)
        ):
            raise HarnessRuntimeError.from_error(
                code=ErrorCode.VALIDATION_ERROR, message="时长数值不合法",
            )
        if self.distance_km is not None and self.distance_km < 0:
            raise HarnessRuntimeError.from_error(
                code=ErrorCode.VALIDATION_ERROR, message="距离不得为负",
            )
        if self.duration_minutes is not None and self.duration_minutes < 0:
            raise HarnessRuntimeError.from_error(
                code=ErrorCode.VALIDATION_ERROR, message="时长不得为负",
            )
        if not isinstance(self.information_status, InformationStatus):
            raise HarnessRuntimeError.from_error(
                code=ErrorCode.VALIDATION_ERROR, message="行程段信息状态不合法",
            )
        if not isinstance(self.source, str):
            raise HarnessRuntimeError.from_error(
                code=ErrorCode.VALIDATION_ERROR, message="行程段来源不合法",
            )
        for value in (self.from_activity_id, self.to_activity_id, self.research_record_id):
            if value is not None and (not isinstance(value, str) or not value.strip()):
                raise HarnessRuntimeError.from_error(
                    code=ErrorCode.VALIDATION_ERROR, message="行程段事实引用不合法",
                )


@dataclass(frozen=True)
class ReturnSegment:
    """某一行程日实际查询的返程段；终点可为真实中途住宿候选。"""
    day_index: int
    leg: ItineraryLeg

    def __post_init__(self):
        if isinstance(self.day_index, bool) or not isinstance(self.day_index, int) or self.day_index < 1 \
                or not isinstance(self.leg, ItineraryLeg):
            raise HarnessRuntimeError.from_error(
                code=ErrorCode.VALIDATION_ERROR, message="返程分段结构不合法",
            )


@dataclass(frozen=True)
class ReturnJourney:
    """直接路线依据与最终返程日；segments 存在时代表实际分日路线。"""

    day_index: int
    leg: ItineraryLeg
    segments: tuple[ReturnSegment, ...] = ()

    def __post_init__(self):
        if isinstance(self.day_index, bool) or not isinstance(self.day_index, int) or self.day_index < 1 \
                or not isinstance(self.leg, ItineraryLeg):
            raise HarnessRuntimeError.from_error(
                code=ErrorCode.VALIDATION_ERROR, message="返程结构不合法",
            )
        if not isinstance(self.segments, tuple) or any(not isinstance(s, ReturnSegment) for s in self.segments):
            raise HarnessRuntimeError.from_error(code=ErrorCode.VALIDATION_ERROR, message="返程分段不合法")


@dataclass(frozen=True)
class CandidateItinerary:
    """候选行程聚合（不可变；结构化事实 + 取舍说明 + 待确认项）。

    ``itinerary_id``/``draft_id`` 为不透明标识（非空即可；由路线生成批次
    绑定既有 Plan/Revision identity，本契约不另立 ID 生成器）。``origin``
    为显式出发地（任意城市出发的承载）。字段仅承载结构化数据：不含
    账户、Cookie、Session、原始 provider 响应正文。

    ``origin`` 的坐标可缺省：模型可在地点/路线尚待核查时先形成不完整草稿；
    真实路线事实必须由具备来源的路线查询关联。
    """

    itinerary_id: str
    draft_id: str
    origin: LocationRef
    days: tuple[ItineraryDay, ...] = ()
    legs: tuple[ItineraryLeg, ...] = ()
    tradeoffs: tuple[TradeOffNote, ...] = ()
    pending_items: tuple[ItineraryPendingItem, ...] = ()
    weather: tuple[WeatherWindow, ...] = ()
    transit_options: tuple[TransitOption, ...] = ()
    profiles: tuple[HeritageProjectProfile, ...] = ()
    narration: ItineraryNarration | None = None
    assumptions: tuple[str, ...] = ()
    created_at: str = ""
    round_trip_required: bool = False
    return_journey: ReturnJourney | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.round_trip_required, bool):
            raise HarnessRuntimeError.from_error(
                code=ErrorCode.VALIDATION_ERROR, message="往返标记不合法",
            )
        if self.return_journey is not None and (
            not isinstance(self.return_journey, ReturnJourney)
            or self.return_journey.day_index not in {day.day_index for day in self.days}
            or any(s.day_index not in {day.day_index for day in self.days}
                   for s in self.return_journey.segments)
        ):
            raise HarnessRuntimeError.from_error(
                code=ErrorCode.VALIDATION_ERROR, message="返程日期不属于行程",
            )
        if not isinstance(self.itinerary_id, str) or not self.itinerary_id.strip():
            raise HarnessRuntimeError.from_error(
                code=ErrorCode.VALIDATION_ERROR, message="候选行程标识缺失",
            )
        if not isinstance(self.draft_id, str) or not self.draft_id.strip():
            raise HarnessRuntimeError.from_error(
                code=ErrorCode.VALIDATION_ERROR, message="草稿标识缺失",
            )
        if not isinstance(self.origin, LocationRef):
            raise HarnessRuntimeError.from_error(
                code=ErrorCode.VALIDATION_ERROR, message="出发地缺失",
            )
        object.__setattr__(self, "days", tuple(self.days or ()))
        object.__setattr__(self, "legs", tuple(self.legs or ()))
        object.__setattr__(self, "tradeoffs", tuple(self.tradeoffs or ()))
        object.__setattr__(
            self, "pending_items", tuple(self.pending_items or ())
        )
        object.__setattr__(self, "weather", tuple(self.weather or ()))
        object.__setattr__(
            self, "transit_options", tuple(self.transit_options or ())
        )
        object.__setattr__(self, "profiles", tuple(self.profiles or ()))
        object.__setattr__(self, "assumptions", tuple(self.assumptions or ()))
        for day in self.days:
            if not isinstance(day, ItineraryDay):
                raise HarnessRuntimeError.from_error(
                    code=ErrorCode.VALIDATION_ERROR, message="行程日结构不合法",
                )
        for leg in self.legs:
            if not isinstance(leg, ItineraryLeg):
                raise HarnessRuntimeError.from_error(
                    code=ErrorCode.VALIDATION_ERROR, message="行程段结构不合法",
                )
        for tradeoff in self.tradeoffs:
            if not isinstance(tradeoff, TradeOffNote):
                raise HarnessRuntimeError.from_error(
                    code=ErrorCode.VALIDATION_ERROR, message="取舍说明结构不合法",
                )
        for item in self.pending_items:
            if not isinstance(item, ItineraryPendingItem):
                raise HarnessRuntimeError.from_error(
                    code=ErrorCode.VALIDATION_ERROR, message="待确认项结构不合法",
                )
        for window in self.weather:
            if not isinstance(window, WeatherWindow):
                raise HarnessRuntimeError.from_error(
                    code=ErrorCode.VALIDATION_ERROR, message="天气窗口结构不合法",
                )
        for option in self.transit_options:
            if not isinstance(option, TransitOption):
                raise HarnessRuntimeError.from_error(
                    code=ErrorCode.VALIDATION_ERROR, message="交通选项结构不合法",
                )
        for profile in self.profiles:
            if not isinstance(profile, HeritageProjectProfile):
                raise HarnessRuntimeError.from_error(
                    code=ErrorCode.VALIDATION_ERROR, message="项目内容结构不合法",
                )
        if self.narration is not None and not isinstance(
            self.narration, ItineraryNarration
        ):
            raise HarnessRuntimeError.from_error(
                code=ErrorCode.VALIDATION_ERROR, message="行程叙述结构不合法",
            )
        for assumption in self.assumptions:
            if not isinstance(assumption, str) or not assumption.strip():
                raise HarnessRuntimeError.from_error(
                    code=ErrorCode.VALIDATION_ERROR, message="行程假设说明不合法",
                )


    @property
    def all_legs(self):
        """用于呈现的完整路段；legs 仍保持逐站交通链的既有语义。"""
        if not self.return_journey:
            return self.legs
        return self.legs + (tuple(s.leg for s in self.return_journey.segments)
                            or (self.return_journey.leg,))


@dataclass(frozen=True)
class NarrationStopNote:
    """单站叙述（B07-C21）：看点与提示。"""

    heritage_id: str
    highlight: str = ""
    tip: str = ""

    def __post_init__(self) -> None:
        validate_heritage_id(self.heritage_id)
        for value in (self.highlight, self.tip):
            if not isinstance(value, str):
                raise HarnessRuntimeError.from_error(
                    code=ErrorCode.VALIDATION_ERROR, message="项目叙述文本不合法",
                )


@dataclass(frozen=True)
class NarrationDayNote:
    """单日叙述（B07-C21）：当日标题与导读。"""

    day_index: int
    title: str = ""
    note: str = ""

    def __post_init__(self) -> None:
        if isinstance(self.day_index, bool) or not isinstance(self.day_index, int) \
                or self.day_index < 1:
            raise HarnessRuntimeError.from_error(
                code=ErrorCode.VALIDATION_ERROR, message="叙述日序不合法",
            )
        for value in (self.title, self.note):
            if not isinstance(value, str):
                raise HarnessRuntimeError.from_error(
                    code=ErrorCode.VALIDATION_ERROR, message="当日叙述文本不合法",
                )


@dataclass(frozen=True)
class NarrationLodgingNote:
    """住宿锚点（P5-b）：**区域级**住宿建议与理由。

    刻意不含具体酒店/价格/房态——平台不掌握实时房态，写了就是编造；
    预订由用户自行完成。
    """

    area: str
    note: str = ""

    def __post_init__(self) -> None:
        for value in (self.area, self.note):
            if not isinstance(value, str):
                raise HarnessRuntimeError.from_error(
                    code=ErrorCode.VALIDATION_ERROR, message="住宿锚点文本不合法",
                )


@dataclass(frozen=True)
class NarrationFoodNote:
    """美食建议（P5-b）：区域/街区 + 吃什么、何时去。"""

    area: str
    note: str = ""

    def __post_init__(self) -> None:
        for value in (self.area, self.note):
            if not isinstance(value, str):
                raise HarnessRuntimeError.from_error(
                    code=ErrorCode.VALIDATION_ERROR, message="美食建议文本不合法",
                )


@dataclass(frozen=True)
class NarrationBudgetNote:
    """预算视野（P5-b）：类别 + 估算说明。

    ``note`` 只承载**估算区间与依据**，不是报价；类别来自模型归纳
    （油费/门票/住宿/餐饮等）。
    """

    key: str
    note: str = ""

    def __post_init__(self) -> None:
        for value in (self.key, self.note):
            if not isinstance(value, str):
                raise HarnessRuntimeError.from_error(
                    code=ErrorCode.VALIDATION_ERROR, message="预算条目不合法",
                )


@dataclass(frozen=True)
class NarrationChecklistItem:
    """出发前清单（P5-b）：阶段 + 要办的事 + 办理/核实渠道。

    ``phase`` 是自由短语（如"出发前 7 天"/"当天"），渲染按**连续出现**
    分组；``how`` 告诉读者去哪核实/办理，不编造预约结果。
    """

    phase: str
    text: str
    how: str = ""

    def __post_init__(self) -> None:
        for value in (self.phase, self.text, self.how):
            if not isinstance(value, str):
                raise HarnessRuntimeError.from_error(
                    code=ErrorCode.VALIDATION_ERROR, message="出发前清单条目不合法",
                )


@dataclass(frozen=True)
class ItineraryNarration:
    """行程叙述（B07-C21）：模型的**撰写层**输出，不改写任何事实。

    与确定性骨架（距离/时长/时刻/项目/级别/传承人）严格分层：骨架由引擎
    算、事实来自 provider 与业务库；本对象只承载可读性文本（总述/每日导读/
    单站看点与提示），以及**平台无事实来源**的建议条目
    （``unverified``——餐厅/住宿/费用/电话等）。

    ``unverified`` 的语义是硬约束：这些条目**不得**混入事实区，呈现层必须
    与已确认事实物理隔开并显式标注「未核实」。
    """

    overview: str = ""
    days: tuple[NarrationDayNote, ...] = ()
    stops: tuple[NarrationStopNote, ...] = ()
    unverified: tuple[str, ...] = ()
    # P5-b：建议字段族（住宿锚点/美食/预算视野/出发前清单）。全部是**建议**
    # 语义，缺席合法（模型没有有用建议就留空）；住宿与预算刻意不含具体
    # 酒店/报价（平台无实时事实）。
    lodging: tuple[NarrationLodgingNote, ...] = ()
    food: tuple[NarrationFoodNote, ...] = ()
    budget_notes: tuple[NarrationBudgetNote, ...] = ()
    checklist: tuple[NarrationChecklistItem, ...] = ()

    def __post_init__(self) -> None:
        if not isinstance(self.overview, str):
            raise HarnessRuntimeError.from_error(
                code=ErrorCode.VALIDATION_ERROR, message="行程总述不合法",
            )
        object.__setattr__(self, "days", tuple(self.days or ()))
        object.__setattr__(self, "stops", tuple(self.stops or ()))
        object.__setattr__(self, "unverified", tuple(self.unverified or ()))
        object.__setattr__(self, "lodging", tuple(self.lodging or ()))
        object.__setattr__(self, "food", tuple(self.food or ()))
        object.__setattr__(self, "budget_notes", tuple(self.budget_notes or ()))
        object.__setattr__(self, "checklist", tuple(self.checklist or ()))
        for note in self.days:
            if not isinstance(note, NarrationDayNote):
                raise HarnessRuntimeError.from_error(
                    code=ErrorCode.VALIDATION_ERROR, message="当日叙述结构不合法",
                )
        for note in self.stops:
            if not isinstance(note, NarrationStopNote):
                raise HarnessRuntimeError.from_error(
                    code=ErrorCode.VALIDATION_ERROR, message="项目叙述结构不合法",
                )
        for item in self.unverified:
            if not isinstance(item, str):
                raise HarnessRuntimeError.from_error(
                    code=ErrorCode.VALIDATION_ERROR, message="未核实建议条目不合法",
                )
        for note in self.lodging:
            if not isinstance(note, NarrationLodgingNote):
                raise HarnessRuntimeError.from_error(
                    code=ErrorCode.VALIDATION_ERROR, message="住宿锚点结构不合法",
                )
        for note in self.food:
            if not isinstance(note, NarrationFoodNote):
                raise HarnessRuntimeError.from_error(
                    code=ErrorCode.VALIDATION_ERROR, message="美食建议结构不合法",
                )
        for note in self.budget_notes:
            if not isinstance(note, NarrationBudgetNote):
                raise HarnessRuntimeError.from_error(
                    code=ErrorCode.VALIDATION_ERROR, message="预算条目结构不合法",
                )
        for item in self.checklist:
            if not isinstance(item, NarrationChecklistItem):
                raise HarnessRuntimeError.from_error(
                    code=ErrorCode.VALIDATION_ERROR, message="出发前清单结构不合法",
                )

    def is_empty(self) -> bool:
        return not (self.overview or self.days or self.stops
                    or self.unverified or self.lodging or self.food
                    or self.budget_notes or self.checklist)


@runtime_checkable
class ItineraryNarrator(Protocol):
    """行程叙述撰写协议（B07-C21；实现方属 ``infrastructure``，可调用模型）。

    契约：

    - **只写叙述，不改事实**：不得改写/新增/删除行程结构、距离、时长、
      时刻、项目清单与信息状态；实现方只返回文本；
    - 通用建议进入 :attr:`ItineraryNarration.unverified`；缺乏来源的具体
      店名、价格等不得编造，不能用未核实标签绕过事实边界；
    - 失败/超时返回 ``None``（叙述是增强步骤，不阻塞生成）。
    """

    async def narrate(
        self, itinerary: CandidateItinerary,
        *, requirements: PlanningRequirements | None = None,
    ) -> ItineraryNarration | None:
        """按可选的已收集需求撰写叙述；不改需求或路线，无法撰写返回 None。"""
        ...  # pragma: no cover


@dataclass(frozen=True)
class ItineraryRevision:
    """候选行程版本（状态词表复用 core ``RevisionStatus``，不另立状态机）。

    ``status`` 接受该词表全部值；状态流转（candidate → preview →
    approved → committed 等）由路线生成批次经既有 revision 生命周期语义
    执行，本契约不推进任何状态。``based_on_revision_id`` 支撑修订链
    （用户修改候选后生成新版本并指向旧版本）。
    """

    revision_id: str
    itinerary_id: str
    itinerary: CandidateItinerary
    status: RevisionStatus
    based_on_revision_id: str | None = None
    created_at: str = ""

    def __post_init__(self) -> None:
        if not isinstance(self.revision_id, str) or not self.revision_id.strip():
            raise HarnessRuntimeError.from_error(
                code=ErrorCode.VALIDATION_ERROR, message="版本标识缺失",
            )
        if not isinstance(self.itinerary_id, str) or not self.itinerary_id.strip():
            raise HarnessRuntimeError.from_error(
                code=ErrorCode.VALIDATION_ERROR, message="候选行程标识缺失",
            )
        if not isinstance(self.itinerary, CandidateItinerary):
            raise HarnessRuntimeError.from_error(
                code=ErrorCode.VALIDATION_ERROR, message="候选行程结构不合法",
            )
        if not isinstance(self.status, RevisionStatus):
            raise HarnessRuntimeError.from_error(
                code=ErrorCode.VALIDATION_ERROR, message="版本状态不合法",
            )


# ── 候选行程 payload 序列化（plan_revisions 承载的唯一出入口） ───────────

_CANDIDATE_PAYLOAD_KIND = "candidate_itinerary"
# 当前开发主路径 v10（P5-b：叙述扩四段建议字段）。读取兼容 v9 存量 payload
# （新字段缺席按空处理）；写入一律 v10。
_CANDIDATE_PAYLOAD_VERSION = 10
_CANDIDATE_PAYLOAD_VERSIONS_READ = (9, 10)

_LOCATION_KEYS = frozenset(
    {"raw_text", "name", "longitude", "latitude", "admin_region",
     "precision", "source"}
)
_TRADEOFF_KEYS = frozenset(
    {"kind", "reason", "heritage_id", "requires_confirmation"}
)
_PENDING_KEYS = _TRADEOFF_KEYS
_WEATHER_KEYS = frozenset(
    {"date_start", "date_end", "summary", "information_status",
     "location_name", "admin_region"}
)
_STOP_KEYS = frozenset(
    {"heritage_id", "location", "preference_priority", "visit_note",
     "information_status"}
)
_DAY_KEYS_V9 = frozenset({"day_index", "plan_date", "theme", "items"})
_ACTIVITY_KEYS = frozenset({
    "activity_id", "kind", "title", "description", "location",
    "information_status", "heritage_id", "research_record_ids",
    "location_ref", "preference_priority", "visit_note", "start_time",
    "duration_minutes", "source",
})
_TIME_BLOCK_KEYS = frozenset(
    {"kind", "start_time", "end_time", "label", "duration_minutes",
     "heritage_id", "distance_km", "information_status"}
)
_NARRATION_DAY_KEYS = frozenset({"day_index", "title", "note"})
_NARRATION_STOP_KEYS = frozenset({"heritage_id", "highlight", "tip"})
_NARRATION_LODGING_KEYS = frozenset({"area", "note"})
_NARRATION_FOOD_KEYS = frozenset({"area", "note"})
_NARRATION_BUDGET_KEYS = frozenset({"key", "note"})
_NARRATION_CHECKLIST_KEYS = frozenset({"phase", "text", "how"})
_NARRATION_KEYS = frozenset({"overview", "days", "stops", "unverified"})
# v10（P5-b）：叙述扩四段建议字段；v9 = P5-b 之前的存量 payload（只读兼容）。
_NARRATION_KEYS_V10 = _NARRATION_KEYS | {
    "lodging", "food", "budget_notes", "checklist",
}
_PROFILE_KEYS = frozenset(
    {"heritage_id", "name", "category", "level", "batch", "region",
     "introduction", "value", "features", "history", "inheritors",
     "protection", "related_works", "transmission_status",
     "main_image_path", "image_paths"}
)
_LEG_KEYS = frozenset(
    {"from_location", "to_location", "transport_mode", "distance_km",
     "duration_minutes", "information_status", "source",
     "from_activity_id", "to_activity_id", "research_record_id"}
)
_TRANSIT_OPTION_KEYS = frozenset(
    {"transport_mode", "reachable", "estimated_minutes",
     "information_status", "note"}
)
_RETURN_JOURNEY_KEYS = frozenset({"day_index", "leg", "segments"})
_RETURN_SEGMENT_KEYS = frozenset({"day_index", "leg"})
_CANDIDATE_KEYS = frozenset(
    {"kind", "version", "itinerary_id", "draft_id", "created_at", "origin",
     "days", "legs", "tradeoffs", "pending_items", "weather",
     "transit_options", "profiles", "narration", "assumptions"}
)
_CANDIDATE_KEYS_V9 = _CANDIDATE_KEYS | {"round_trip_required", "return_journey"}


def _payload_object(value: object, label: str) -> Mapping[str, object]:
    # 合法读入口两种形态：dict = MySQL JSON 往返后的普通映射；
    # mappingproxy = 冻结 payload 的内存形态（revision payload 递归不可变）。
    if not isinstance(value, Mapping):
        raise HarnessRuntimeError.from_error(
            code=ErrorCode.VALIDATION_ERROR, message=f"{label}结构不合法",
        )
    return value


def _payload_keys(data: Mapping[str, object], keys: frozenset[str],
                  label: str) -> None:
    if set(data) != set(keys):
        raise HarnessRuntimeError.from_error(
            code=ErrorCode.VALIDATION_ERROR, message=f"{label}字段不合法",
        )


def _location_ref_payload(location: LocationRef) -> dict:
    return {
        "raw_text": location.raw_text,
        "name": location.name,
        "longitude": location.longitude,
        "latitude": location.latitude,
        "admin_region": location.admin_region,
        "precision": location.precision.value,
        "source": location.source.value,
    }


def _leg_payload(leg):
    return {
        "from_location": _location_ref_payload(leg.from_location),
        "to_location": _location_ref_payload(leg.to_location),
        "transport_mode": leg.transport_mode, "distance_km": leg.distance_km,
        "duration_minutes": leg.duration_minutes,
        "information_status": leg.information_status.value, "source": leg.source,
        "from_activity_id": leg.from_activity_id,
        "to_activity_id": leg.to_activity_id,
        "research_record_id": leg.research_record_id,
    }


def _leg_from_payload(value):
    data = _payload_object(value, "返程路段")
    _payload_keys(data, _LEG_KEYS, "返程路段")
    return ItineraryLeg(
        from_location=_location_ref_from_payload(data["from_location"], "返程起点"),
        to_location=_location_ref_from_payload(data["to_location"], "返程终点"),
        transport_mode=validate_transport_mode(data["transport_mode"]),
        distance_km=data["distance_km"], duration_minutes=data["duration_minutes"],
        information_status=InformationStatus(data["information_status"]), source=data["source"],
        from_activity_id=data["from_activity_id"], to_activity_id=data["to_activity_id"],
        research_record_id=data["research_record_id"],
    )


def _location_ref_from_payload(value: object, label: str) -> LocationRef:
    data = _payload_object(value, label)
    _payload_keys(data, _LOCATION_KEYS, label)
    return LocationRef(
        raw_text=data["raw_text"], name=data["name"],
        longitude=data["longitude"], latitude=data["latitude"],
        admin_region=data["admin_region"],
        precision=LocationPrecision(data["precision"]),
        source=LocationSource(data["source"]),
    )


def candidate_to_payload(itinerary: CandidateItinerary) -> dict:
    """候选行程 → 可持久化 payload（``plan_revisions.payload`` 唯一形态）。

    仅结构化事实进入 payload：不含账户、原始 provider 响应正文或任何
    凭据。反序列化经 :func:`candidate_from_payload` 走领域构造器
    fail-closed 重建，不绕过任何校验。
    """
    if not isinstance(itinerary, CandidateItinerary):
        raise HarnessRuntimeError.from_error(
            code=ErrorCode.VALIDATION_ERROR, message="候选行程结构不合法",
        )
    return {
        "kind": _CANDIDATE_PAYLOAD_KIND,
        "version": _CANDIDATE_PAYLOAD_VERSION,
        "round_trip_required": itinerary.round_trip_required,
        "return_journey": ({"day_index": itinerary.return_journey.day_index,
                            "leg": _leg_payload(itinerary.return_journey.leg),
                            "segments": [{"day_index": s.day_index, "leg": _leg_payload(s.leg)}
                                         for s in itinerary.return_journey.segments]}
                           if itinerary.return_journey else None),
        "itinerary_id": itinerary.itinerary_id,
        "draft_id": itinerary.draft_id,
        "created_at": itinerary.created_at,
        "origin": _location_ref_payload(itinerary.origin),
        "days": [
            {
                "day_index": day.day_index,
                "plan_date": day.plan_date,
                "theme": day.theme,
                "items": [
                    {"activity_id": item.activity_id, "kind": item.kind,
                     "title": item.title, "description": item.description,
                     "location": item.location,
                     "information_status": item.information_status.value,
                     "heritage_id": item.heritage_id,
                     "research_record_ids": list(item.research_record_ids),
                     "location_ref": (_location_ref_payload(item.location_ref)
                                      if item.location_ref is not None else None),
                     "preference_priority": item.preference_priority,
                     "visit_note": item.visit_note,
                     "start_time": item.start_time,
                     "duration_minutes": item.duration_minutes,
                     "source": item.source}
                    for item in day.items
                ],
            }
            for day in itinerary.days
        ],
        "legs": [
            {
                "from_location": _location_ref_payload(leg.from_location),
                "to_location": _location_ref_payload(leg.to_location),
                "transport_mode": leg.transport_mode,
                "distance_km": leg.distance_km,
                "duration_minutes": leg.duration_minutes,
                "information_status": leg.information_status.value,
                "source": leg.source,
                "from_activity_id": leg.from_activity_id,
                "to_activity_id": leg.to_activity_id,
                "research_record_id": leg.research_record_id,
            }
            for leg in itinerary.legs
        ],
        "tradeoffs": [
            {
                "kind": tradeoff.kind,
                "reason": tradeoff.reason,
                "heritage_id": tradeoff.heritage_id,
                "requires_confirmation": tradeoff.requires_confirmation,
            }
            for tradeoff in itinerary.tradeoffs
        ],
        "pending_items": [
            {
                "kind": item.kind,
                "reason": item.reason,
                "heritage_id": item.heritage_id,
                "requires_confirmation": item.requires_confirmation,
            }
            for item in itinerary.pending_items
        ],
        "weather": [
            {
                "date_start": window.date_start,
                "date_end": window.date_end,
                "summary": window.summary,
                "information_status": window.information_status.value,
                "location_name": window.location_name,
                "admin_region": window.admin_region,
            }
            for window in itinerary.weather
        ],
        "transit_options": [
            {
                "transport_mode": option.transport_mode,
                "reachable": option.reachable,
                "estimated_minutes": option.estimated_minutes,
                "information_status": option.information_status.value,
                "note": option.note,
            }
            for option in itinerary.transit_options
        ],
        "profiles": [
            {
                "heritage_id": profile.heritage_id,
                "name": profile.name,
                "category": profile.category,
                "level": profile.level,
                "batch": profile.batch,
                "region": profile.region,
                "introduction": profile.introduction,
                "value": profile.value,
                "features": profile.features,
                "history": profile.history,
                "inheritors": profile.inheritors,
                "protection": profile.protection,
                "related_works": profile.related_works,
                "transmission_status": profile.transmission_status,
                "main_image_path": profile.main_image_path,
                "image_paths": list(profile.image_paths),
            }
            for profile in itinerary.profiles
        ],
        "narration": _narration_payload(itinerary.narration),
        "assumptions": list(itinerary.assumptions),
    }


def _narration_payload(narration: ItineraryNarration | None) -> dict | None:
    """叙述 → payload（None 表示本候选无叙述；不伪造空叙述对象）。"""
    if narration is None:
        return None
    return {
        "overview": narration.overview,
        "days": [
            {"day_index": note.day_index, "title": note.title,
             "note": note.note}
            for note in narration.days
        ],
        "stops": [
            {"heritage_id": note.heritage_id, "highlight": note.highlight,
             "tip": note.tip}
            for note in narration.stops
        ],
        "unverified": list(narration.unverified),
        "lodging": [
            {"area": note.area, "note": note.note}
            for note in narration.lodging
        ],
        "food": [
            {"area": note.area, "note": note.note}
            for note in narration.food
        ],
        "budget_notes": [
            {"key": note.key, "note": note.note}
            for note in narration.budget_notes
        ],
        "checklist": [
            {"phase": item.phase, "text": item.text, "how": item.how}
            for item in narration.checklist
        ],
    }


def candidate_from_payload(payload: object) -> CandidateItinerary:
    """payload → 候选行程（fail-closed 重建；形态/字段/取值全部校验）。

    当前开发数据只接受 v9（有序 items）统一结构；本产品尚未上线，不维护
    旧开发 payload 兼容层。旧本地数据不在此处改写或清理。
    """
    data = _payload_object(payload, "候选行程 payload")
    if data["kind"] != _CANDIDATE_PAYLOAD_KIND:
        raise HarnessRuntimeError.from_error(
            code=ErrorCode.VALIDATION_ERROR, message="候选行程 payload 类型不合法",
        )
    version = data["version"]
    if isinstance(version, bool) or not isinstance(version, int) \
            or version not in _CANDIDATE_PAYLOAD_VERSIONS_READ:
        raise HarnessRuntimeError.from_error(
            code=ErrorCode.VALIDATION_ERROR, message="候选行程 payload 版本不合法",
        )
    _payload_keys(data, _CANDIDATE_KEYS_V9, "候选行程 payload")
    days: list[ItineraryDay] = []
    for day_value in _payload_object_list(data["days"], "行程日"):
        day_data = _payload_object(day_value, "行程日")
        _payload_keys(day_data, _DAY_KEYS_V9, "行程日")
        items: list[ItineraryActivity] = []
        for item_value in _payload_object_list(day_data["items"], "行程活动"):
            activity_data = _payload_object(item_value, "行程活动")
            _payload_keys(activity_data, _ACTIVITY_KEYS, "通用活动")
            items.append(ItineraryActivity(
                activity_id=activity_data["activity_id"], kind=activity_data["kind"],
                title=activity_data["title"], description=activity_data["description"],
                location=activity_data["location"],
                information_status=InformationStatus(activity_data["information_status"]),
                heritage_id=activity_data["heritage_id"],
                research_record_ids=tuple(activity_data["research_record_ids"]),
                location_ref=(_location_ref_from_payload(activity_data["location_ref"], "活动地点")
                              if activity_data["location_ref"] is not None else None),
                preference_priority=activity_data["preference_priority"],
                visit_note=activity_data["visit_note"],
                start_time=activity_data["start_time"],
                duration_minutes=activity_data["duration_minutes"],
                source=activity_data["source"],
            ))
        days.append(ItineraryDay(
            day_index=day_data["day_index"], items=tuple(items),
            plan_date=day_data["plan_date"],
            theme=day_data["theme"],
        ))
    legs: list[ItineraryLeg] = []
    for leg_value in _payload_object_list(data["legs"], "行程段"):
        leg_data = _payload_object(leg_value, "行程段")
        _payload_keys(leg_data, _LEG_KEYS, "行程段")
        legs.append(ItineraryLeg(
            from_location=_location_ref_from_payload(
                leg_data["from_location"], "行程段起点"),
            to_location=_location_ref_from_payload(
                leg_data["to_location"], "行程段终点"),
            transport_mode=validate_transport_mode(leg_data["transport_mode"]),
            distance_km=leg_data["distance_km"],
            duration_minutes=leg_data["duration_minutes"],
            information_status=InformationStatus(
                leg_data["information_status"]),
            source=leg_data["source"],
            from_activity_id=leg_data["from_activity_id"],
            to_activity_id=leg_data["to_activity_id"],
            research_record_id=leg_data["research_record_id"],
        ))
    tradeoffs: list[TradeOffNote] = []
    for tradeoff_value in _payload_object_list(data["tradeoffs"], "取舍说明"):
        tradeoff_data = _payload_object(tradeoff_value, "取舍说明")
        _payload_keys(tradeoff_data, _TRADEOFF_KEYS, "取舍说明")
        tradeoffs.append(TradeOffNote(
            kind=tradeoff_data["kind"], reason=tradeoff_data["reason"],
            heritage_id=tradeoff_data["heritage_id"],
            requires_confirmation=tradeoff_data["requires_confirmation"],
        ))
    pending: list[ItineraryPendingItem] = []
    for item_value in _payload_object_list(data["pending_items"], "待确认项"):
        item_data = _payload_object(item_value, "待确认项")
        _payload_keys(item_data, _PENDING_KEYS, "待确认项")
        pending.append(ItineraryPendingItem(
            kind=item_data["kind"], reason=item_data["reason"],
            heritage_id=item_data["heritage_id"],
            requires_confirmation=item_data["requires_confirmation"],
        ))
    weather: list[WeatherWindow] = []
    for window_value in _payload_object_list(data["weather"], "天气窗口"):
        window_data = _payload_object(window_value, "天气窗口")
        _payload_keys(window_data, _WEATHER_KEYS, "天气窗口")
        weather.append(WeatherWindow(
            date_start=window_data["date_start"],
            date_end=window_data["date_end"],
            summary=window_data["summary"],
            information_status=InformationStatus(
                window_data["information_status"]),
            location_name=window_data["location_name"],
            admin_region=window_data["admin_region"],
        ))
    transit_options: list[TransitOption] = []
    for option_value in _payload_object_list(
        data["transit_options"], "交通选项",
    ):
        option_data = _payload_object(option_value, "交通选项")
        _payload_keys(option_data, _TRANSIT_OPTION_KEYS, "交通选项")
        transit_options.append(TransitOption(
            transport_mode=validate_transport_mode(option_data["transport_mode"]),
            reachable=option_data["reachable"],
            estimated_minutes=option_data["estimated_minutes"],
            information_status=InformationStatus(option_data["information_status"]),
            note=option_data["note"],
        ))
    assumptions = data["assumptions"]
    if (
        not isinstance(assumptions, (list, tuple)) or any(
            not isinstance(item, str) for item in assumptions
        )
    ):
        raise HarnessRuntimeError.from_error(
            code=ErrorCode.VALIDATION_ERROR, message="行程假设说明不合法",
        )
    profiles: list[HeritageProjectProfile] = []
    for profile_value in _payload_object_list(data["profiles"], "项目内容"):
        profile_data = _payload_object(profile_value, "项目内容")
        _payload_keys(profile_data, _PROFILE_KEYS, "项目内容")
        images = _payload_object_list(profile_data["image_paths"], "项目图集")
        profiles.append(HeritageProjectProfile(
            heritage_id=profile_data["heritage_id"],
            name=profile_data["name"],
            category=profile_data["category"],
            level=profile_data["level"],
            batch=profile_data["batch"],
            region=profile_data["region"],
            introduction=profile_data["introduction"],
            value=profile_data["value"],
            features=profile_data["features"],
            history=profile_data["history"],
            inheritors=profile_data["inheritors"],
            protection=profile_data["protection"],
            related_works=profile_data["related_works"],
            transmission_status=profile_data["transmission_status"],
            main_image_path=profile_data["main_image_path"],
            image_paths=tuple(images),
        ))
    narration = _narration_from_payload(data["narration"], legacy=version == 9)
    return_journey = None
    if data["return_journey"] is not None:
        journey = _payload_object(data["return_journey"], "返程")
        _payload_keys(journey, _RETURN_JOURNEY_KEYS, "返程")
        segments = []
        for item in _payload_object_list(journey["segments"], "返程分段"):
            segment = _payload_object(item, "返程分段")
            _payload_keys(segment, _RETURN_SEGMENT_KEYS, "返程分段")
            segments.append(ReturnSegment(segment["day_index"], _leg_from_payload(segment["leg"])))
        return_journey = ReturnJourney(day_index=journey["day_index"],
                                      leg=_leg_from_payload(journey["leg"]), segments=tuple(segments))
    return CandidateItinerary(
        itinerary_id=data["itinerary_id"], draft_id=data["draft_id"],
        origin=_location_ref_from_payload(data["origin"], "出发地"),
        days=days, legs=legs, tradeoffs=tradeoffs, pending_items=pending,
        weather=weather, transit_options=tuple(transit_options),
        profiles=tuple(profiles), narration=narration,
        assumptions=data["assumptions"],
        created_at=data["created_at"],
        round_trip_required=data["round_trip_required"],
        return_journey=return_journey,
    )


def _narration_from_payload(value: object, *, legacy: bool = False) \
        -> ItineraryNarration | None:
    """payload → 叙述（None 表示无叙述；结构不合法 fail-closed）。

    ``legacy=True``（v9 存量）：叙述只有四键，建议字段族按缺席处理。
    """
    if value is None:
        return None
    data = _payload_object(value, "行程叙述")
    _payload_keys(data, _NARRATION_KEYS_V10 if not legacy else _NARRATION_KEYS,
                  "行程叙述")
    days: list[NarrationDayNote] = []
    for item in _payload_object_list(data["days"], "当日叙述"):
        note = _payload_object(item, "当日叙述")
        _payload_keys(note, _NARRATION_DAY_KEYS, "当日叙述")
        days.append(NarrationDayNote(
            day_index=note["day_index"], title=note["title"],
            note=note["note"],
        ))
    stops: list[NarrationStopNote] = []
    for item in _payload_object_list(data["stops"], "项目叙述"):
        note = _payload_object(item, "项目叙述")
        _payload_keys(note, _NARRATION_STOP_KEYS, "项目叙述")
        stops.append(NarrationStopNote(
            heritage_id=note["heritage_id"],
            highlight=note["highlight"], tip=note["tip"],
        ))
    overview = data["overview"]
    unverified = data["unverified"]
    if not isinstance(overview, str):
        raise HarnessRuntimeError.from_error(
            code=ErrorCode.VALIDATION_ERROR, message="行程总述不合法",
        )
    if isinstance(unverified, (str, bytes)) or not isinstance(
        unverified, Sequence
    ) or any(not isinstance(item, str) for item in unverified):
        raise HarnessRuntimeError.from_error(
            code=ErrorCode.VALIDATION_ERROR, message="未核实建议条目不合法",
        )
    lodging: list[NarrationLodgingNote] = []
    food: list[NarrationFoodNote] = []
    budget: list[NarrationBudgetNote] = []
    checklist: list[NarrationChecklistItem] = []
    if not legacy:
        for item in _payload_object_list(data["lodging"], "住宿锚点"):
            note_data = _payload_object(item, "住宿锚点")
            _payload_keys(note_data, _NARRATION_LODGING_KEYS, "住宿锚点")
            lodging.append(NarrationLodgingNote(
                area=note_data["area"], note=note_data["note"]))
        for item in _payload_object_list(data["food"], "美食建议"):
            note_data = _payload_object(item, "美食建议")
            _payload_keys(note_data, _NARRATION_FOOD_KEYS, "美食建议")
            food.append(NarrationFoodNote(
                area=note_data["area"], note=note_data["note"]))
        for item in _payload_object_list(data["budget_notes"], "预算条目"):
            note_data = _payload_object(item, "预算条目")
            _payload_keys(note_data, _NARRATION_BUDGET_KEYS, "预算条目")
            budget.append(NarrationBudgetNote(
                key=note_data["key"], note=note_data["note"]))
        for item in _payload_object_list(data["checklist"], "出发前清单"):
            item_data = _payload_object(item, "出发前清单")
            _payload_keys(item_data, _NARRATION_CHECKLIST_KEYS, "出发前清单")
            checklist.append(NarrationChecklistItem(
                phase=item_data["phase"], text=item_data["text"],
                how=item_data["how"]))
    return ItineraryNarration(
        overview=overview, days=tuple(days), stops=tuple(stops),
        unverified=tuple(unverified), lodging=tuple(lodging),
        food=tuple(food), budget_notes=tuple(budget),
        checklist=tuple(checklist),
    )


def _payload_object_list(value: object, label: str) -> Sequence[object]:
    # list = JSON 往返形态；tuple = 冻结 payload 形态（list 被冻结为 tuple）。
    if isinstance(value, (str, bytes)) or not isinstance(value, Sequence):
        raise HarnessRuntimeError.from_error(
            code=ErrorCode.VALIDATION_ERROR, message=f"{label}结构不合法",
        )
    return value


# ── 报告渲染统一数据模型边界 ─────────────────────────────────────────────

#: 渲染输出格式词表（HTML 本批仅协议边界；PDF 暂不实现，共用同一输入模型）。
REPORT_FORMATS: frozenset[str] = frozenset({"html", "pdf"})


@dataclass(frozen=True)
class RenderedReport:
    """渲染结果（format 受控；content 为渲染正文，无生产实现前仅测试替身）。

    PDF 批次扩展输出承载（如二进制内容）时只扩展本值对象字段，不改
    ``ReportRenderer`` 输入契约——输入始终是同一 ``ItineraryRevision``
    （统一数据模型边界）。
    """

    format: str
    content: str

    def __post_init__(self) -> None:
        if self.format not in REPORT_FORMATS:
            raise HarnessRuntimeError.from_error(
                code=ErrorCode.VALIDATION_ERROR, message="报告格式不合法",
            )
        if not isinstance(self.content, str) or not self.content:
            raise HarnessRuntimeError.from_error(
                code=ErrorCode.VALIDATION_ERROR, message="报告内容缺失",
            )


# ── Provider 协议（最小方法面；生产 adapter 属后续批次 infrastructure） ──

@runtime_checkable
class RouteProvider(Protocol):
    """路线 provider 协议：起点 → 停靠点序列的距离/时长/方式。

    实现方约束（本批以 fake 验证语义）：超时/上游失败抛
    :class:`HarnessRuntimeError`（``PLANNING_CAPABILITY_UNAVAILABLE``，
    固定文案，可重试）；返回值必须携带 provenance（``CapabilityStatus.
    provider``）与可靠性标记，不得编造数据。
    """

    async def get_route(
        self, origin: LocationRef, stops: Sequence[LocationRef], *,
        transport_mode: str,
    ) -> RouteSummary:
        """估算起点经停靠点序列的路线摘要（不导航、不下单）。"""
        ...  # pragma: no cover


@runtime_checkable
class RouteDistanceProvider(Protocol):
    """一对多真实路网测距协议：一个起点 → 多个终点**各自独立**的距离。

    与 :class:`RouteProvider` 分开，而不是往它上面加方法，理由有三：

    1. **语义不同**——``RouteProvider.get_route`` 的 ``stops`` 是**序列**，
       算的是 origin→A→B→C 的**累计链**；拿它回答"起点到每个候选分别多远"
       得到的是累计里程，会随候选顺序越滚越大。本协议要求星形**独立**测距。
    2. **消费者不同**——本协议供模型侧邻近查询用（种子 + 一批候选），
       ``RouteProvider`` 供行程排程用（一段路一条腿）。
    3. **演进隔离**——往既有 ``runtime_checkable`` 协议加方法会让所有既有
       测试替身一夜之间不再满足协议（先例：C33 分出 ``HeritageQueryReader``）。

    实现方约束：``origin`` 必须有精确坐标（无坐标即无从测距）；返回的
    ``measurements`` 必须与 ``destinations`` 同序等长，测不出的以
    ``unavailable`` 占位而**不得省略**（见 :class:`DistanceBatch`）；距离
    口径逐条标明 ``kind`` 与 ``direction``，不得把回程距离或直线距离伪装
    成去程路网距离；超时/上游失败抛 :func:`provider_unavailable_error`。
    """

    async def measure_distances(
        self, origin: LocationRef, destinations: Sequence[LocationRef], *,
        transport_mode: str,
    ) -> DistanceBatch:
        """测量起点到每个终点各自的距离（不排程、不导航、不下单）。"""
        ...  # pragma: no cover


@runtime_checkable
class PoiSearchProvider(Protocol):
    """POI 检索协议（周边/关键词/详情三件套；实现方属 ``infrastructure``）。

    结果只承载地图提供方能证实的地理事实；营业时间/电话/评分/价格等平台
    事实范围外的字段**不进本契约**（见 :class:`PoiHit`）。

    实现方约束：``search_around`` 的 ``center`` 必须有精确坐标（无坐标即
    无从谈"周边"）；关键词/条数/半径经 :func:`validate_poi_keywords`/
    :func:`validate_poi_limit`/:func:`validate_poi_radius` 收口；超时/上游
    失败抛 :func:`provider_unavailable_error`。

    注意本协议**不暴露**"唤起地图 App 打开某 POI/发起导航"这类外向动作
    ——那是把用户交出去的写操作，不属只读检索面。
    """

    async def search_around(
        self, center: LocationRef, *, keywords: str = "",
        radius_meters: int = DEFAULT_POI_RADIUS_METERS,
        limit: int = DEFAULT_POI_LIMIT,
    ) -> PoiSearchResult:
        """以某点为圆心检索周边 POI（``keywords`` 为空即不限关键词）。"""
        ...  # pragma: no cover

    async def search_keyword(
        self, keywords: str, *, city: str = "", limit: int = DEFAULT_POI_LIMIT,
    ) -> PoiSearchResult:
        """按关键词检索 POI（``city`` 为可选行政区限定，不替代关键词）。"""
        ...  # pragma: no cover

    async def get_poi_detail(self, poi_id: str) -> PoiDetail:
        """按稳定 POI ID 取详情（查无此 ID 返回可用能力 + 空 ``hit``）。"""
        ...  # pragma: no cover


@runtime_checkable
class GeocodingProvider(Protocol):
    """地点解析协议：用户文本地点 → 可审计的可路由地点引用。

    必须先经此协议解析任意出发地或项目地点；路线层不得自行把文本猜成
    坐标。解析失败/未配置按统一能力失败语义处理，不能返回伪造坐标。
    """

    async def resolve_location(
        self, raw_text: str, *, admin_hint: str | None = None,
    ) -> LocationResolution:
        """解析地点文本；行政区提示仅用于消歧，不替代用户原始输入。"""
        ...  # pragma: no cover


@runtime_checkable
class WeatherProvider(Protocol):
    """天气 provider 协议：地点 + 日期区间 → 天气窗口。"""

    async def get_weather_window(
        self, location: LocationRef, date_start: str, date_end: str,
    ) -> WeatherSnapshot:
        """查询天气窗口（数据不可靠以 ``InformationStatus`` 标记）。"""
        ...  # pragma: no cover


@runtime_checkable
class TransitProvider(Protocol):
    """交通 provider 协议：两地之间各交通方式可达性/时长估算。"""

    async def get_transit_options(
        self, origin: LocationRef, destination: LocationRef,
    ) -> TransitSnapshot:
        """估算两地交通选项（无数据返回空 options，不编造班次）。"""
        ...  # pragma: no cover


@runtime_checkable
class ItineraryPlanner(Protocol):
    """候选行程规划协议：已确认 ``PlanningDraft`` → 候选行程。

    实现方在构造期显式持有 provider 依赖（组合根注入）；规划语义
    （地理优先于偏好、取舍必须说明、知识库补足）属路线生成批次实现，
    本协议只固定输入输出边界。
    """

    async def plan_itinerary(
        self, draft: PlanningDraft, *, origin: LocationRef,
        transport_mode: str,
        focus_ids: Sequence[str] | None = None,
    ) -> CandidateItinerary:
        """基于草稿生成候选；focus_ids 仅为受校验单次输入，不写偏好。"""
        ...  # pragma: no cover


@runtime_checkable
class ReportRenderer(Protocol):
    """报告渲染协议：已确认 revision → 渲染报告（HTML/PDF 统一输入）。

    本批只定义边界：无生产 renderer，不生成任何正式报告文件；用户
    保存 HTML 报告属后续批次，经同一 ``ItineraryRevision`` 输入模型。
    """

    def render(
        self, revision: ItineraryRevision, *, output_format: str = "html",
    ) -> RenderedReport:
        """渲染报告（纯函数语义；不落库、不产生 Artifact）。"""
        ...  # pragma: no cover


# ── 失败语义（固定文案；复用既有错误码，不新增） ─────────────────────────

_PROVIDER_UNAVAILABLE_MESSAGE = "旅行规划能力暂不可用，请稍后重试"
_SAFE_UNAVAILABLE_CAPABILITIES = frozenset(
    {"geocoding", "route", "distance", "poi", "weather", "transit",
     "itinerary", "report"}
)


def validate_unavailable_capability(value: str) -> str:
    """受控能力名校验（错误详情只允许这些名字）。

    为什么要能**提前**调：``provider_unavailable_error`` 只在失败路径上
    执行它的详情守卫，所以一个拼错的能力名平时毫无症状，**直到上游真的
    故障时才抛出**——把"上游不可用"错报成"参数不合法"，而那恰好是最需要
    正确归因的一刻。适配器在入口处先校验，就把这个延迟误报变成即时失败。
    """
    if not isinstance(value, str) or value not in _SAFE_UNAVAILABLE_CAPABILITIES:
        raise HarnessRuntimeError.from_error(
            code=ErrorCode.VALIDATION_ERROR, message="规划能力名不合法",
        )
    return value


def provider_unavailable_error(
    *, retryable: bool = True, details: dict | None = None,
) -> HarnessRuntimeError:
    """provider 未配置/超时/失败的统一错误（固定安全文案）。

    ``details`` 仅允许 ``{"capability": <受控能力名>}``；禁止 provider
    名、URL、密钥、headers、异常正文、完整请求体及任意自定义键。守卫在
    工厂内执行，不能只依赖 adapter 调用方自觉脱敏。
    """
    if details is not None:
        if (
            not isinstance(details, dict)
            or set(details) != {"capability"}
            or details["capability"] not in _SAFE_UNAVAILABLE_CAPABILITIES
        ):
            raise HarnessRuntimeError.from_error(
                code=ErrorCode.VALIDATION_ERROR, message="规划能力错误详情不合法",
            )
    return HarnessRuntimeError.from_error(
        code=ErrorCode.PLANNING_CAPABILITY_UNAVAILABLE,
        message=_PROVIDER_UNAVAILABLE_MESSAGE,
        retryable=retryable,
        details=details,
    )
