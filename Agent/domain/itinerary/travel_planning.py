# -*- coding: utf-8 -*-
"""非遗旅行规划可扩展架构：地图/路线/天气提供方契约与值对象。

定位：**最小可扩展领域契约层**——只定义接口与不可变值对象，不调用任何
真实外部服务（地图/路线/天气/交通），不生成真实路线，不接生产入口。
真实 provider adapter 位于 ``infrastructure/``（provider adapter 职责，见
《目标架构》包边界），由组合根显式注入（先例：
``build_canonical_persistent_composition`` 的 ``favorites_provider``
——缺省 None 时端点 fail-closed 503，不伪造空能力）。

契约清单（词表/值对象/协议）：

- ``LocationRef``/``LocationResolution``：地点引用及受控解析结果（文本/坐标/
  行政区/精度/来源）；
- ``CapabilityStatus``（能力级五态：available/not_configured/degraded/
  failed/pending_confirmation）与 ``InformationStatus``（信息级四态：
  confirmed/estimated/unavailable/needs_confirmation）——两级状态词表，
  前者表达"能力是否可用"，后者表达"单条数据是否可靠"；
- ``GeocodingProvider``/``RouteProvider``/``WeatherProvider``/``TransitProvider``：外部数据
  provider 协议（返回值对象携带 provenance 与可靠性标记）；
- ``DistanceMeasurement``/``DistanceBatch``/``RouteDistanceProvider``：一对多
  **真实路网测距**（起点 → 每个终点各自独立），与 ``RouteProvider`` 的累计链语义
  分开；每条测量标明测距口径（``kind``）与方向（``direction``），因为路网距离不对称、
  直线距离不是行车距离；
- ``PoiHit``/``PoiSearchResult``/``PoiDetail``/``PoiSearchProvider``：POI 周边/
  关键词/详情检索；只承载地图提供方能证实的地理事实，营业时间/电话/评分等平台事实
  范围外的字段不进契约，也不暴露唤起地图 App 的外向动作；
- ``HeritageProjectLocation``/``HeritageLocationReader``：非遗项目地点事实
  源边界（独立只读 allow-list；坐标缺失即 None，不得编造）；
- ``ItineraryPendingItem``/``PENDING_ITEM_KINDS``：候选行程待确认项（地点
  歧义/不可解析/能力不可用等事实缺口的可见承载——不硬塞也不静默丢弃）；
- ``TradeOffNote``：偏好与路线可行性冲突的取舍说明（强制可审计；
  ``requires_confirmation`` 默认 True——取舍必须经用户确认）；
（行程的规划与编辑由主 Agent 经工作稿模型 ``activity_plan`` 承担，
本模块只保留地图/路线/天气等提供方契约，不再包含候选行程模型。）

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

import math
import re
from dataclasses import dataclass, replace
from enum import Enum
from typing import Mapping, Protocol, Sequence, runtime_checkable
from uuid import NAMESPACE_URL, uuid4, uuid5

from Agent.core.contracts import ErrorCode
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
    "TRADEOFF_KINDS",
    "PENDING_ITEM_KINDS",
    "PREFERENCE_PRIORITIES",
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

    实现方属 ``infrastructure/``（读取人工维护的公开知识）；
    事实源中缺失或无坐标的项目直接缺席/以 ``region`` 精度返回，调用方
    据此生成待确认项——不得编造地点，也不得让手动勾选项目静默消失。
    """

    async def read_locations(
        self, heritage_ids: Sequence[str],
    ) -> Mapping[str, HeritageProjectLocation]:
        """按稳定 ID 批量读取公开地点事实（缺失 ID 不在返回映射中）。"""
        ...  # pragma: no cover


# ── 非遗项目内容事实源（候选与报告的内容来源） ──────────────────────────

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

    承载人工维护知识中已有的公开文本字段：级别/批次、类别、地区、简介、价值、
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
    ``infrastructure/``，只读人工维护的项目知识。
    """

    async def read_profiles(
        self, heritage_ids: Sequence[str],
    ) -> Mapping[str, HeritageProjectProfile]:
        """按稳定 ID 批量读取公开内容事实（缺失 ID 不在返回映射中）。"""
        ...  # pragma: no cover


# ── 非遗项目条件查询（模型侧只读查询面） ─────────────────────────────────

#: 单次查询返回行数上限（数据暴露硬边界）：查询面不能退化成整库导出
#: 接口，任何条件都必须带 ``LIMIT``。**这不是面向模型的可见上限**——模型
#: 一次能看到多少条由工具层（``heritage_tools.TOOL_ITEM_LIMIT``）另行收口；
#: 两个数分开，是因为约束的东西不同：这里是"一次从库里取出多少行"，
#: 那里是"一次塞进模型上下文多少条"。
MAX_QUERY_LIMIT = 200
DEFAULT_QUERY_LIMIT = 5

#: 单个文本条件（名称/类别/地区）的字符上限；超长即拒绝，**不静默截断**
#: ——截断会让「确实没有」与「条件被系统改过」在结果里无法区分。
QUERY_TEXT_MAX_LENGTH = 32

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
    return text


@dataclass(frozen=True)
class HeritageQuerySpec:
    """非遗项目条件查询（只读；至少给出一个条件）。

    条件语义：``heritage_id`` 为精确主键；``name_contains``/``category``/
    ``region`` 均为**包含匹配**——公开知识的 ``region`` 存"陕西省西安市"这类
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
    """Bounded public-project queries, separate from exact-ID batch fact reads.

    Infrastructure owns parameter binding and storage access; domain consumers
    share the same profile/location value objects regardless of the backend.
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


# ── 真实路网距离（一对多） ───────────────────────────────────────────────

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


# ── POI 检索（周边/关键词/详情） ─────────────────────────────────────────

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

    不含电话/评分/价格等平台事实范围外字段（见 ``PENDING_ITEM_KINDS`` 的
    ``not_in_scope``）。营业时间以 ``opening_hours`` **原文**携带（仅详情
    面有值，检索面为空）：它只供排程核对（发现项会注明地图资料来源），
    不作平台已确认事实复述；解析不出确定时段时按未知处理。同理不含图片：
    地图检索给的是**外站图片直链**，既进不了本站 ``/media/``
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
    opening_hours: str = ""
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
            ("检索结果营业时间", self.opening_hours),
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


# ── 取舍与待确认词表（提供方结果分类共用） ────────────────────────────────

#: 取舍类型受控词表（偏好与可行性冲突的说明分类；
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


@runtime_checkable
class RouteProvider(Protocol):
    """路线 provider 协议：起点 → 停靠点序列的距离/时长/方式。

    实现方约束：超时/上游失败抛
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
       测试替身一夜之间不再满足协议（先例：把查询面拆成
       ``HeritageQueryReader`` 独立协议）。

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


# ── 失败语义（固定文案；复用既有错误码，不新增） ─────────────────────────

_PROVIDER_UNAVAILABLE_MESSAGE = "旅行规划能力暂不可用，请稍后重试"
_SAFE_UNAVAILABLE_CAPABILITIES = frozenset(
    {"geocoding", "route", "distance", "poi", "weather", "transit",
     "itinerary", "report"}
)
#: 受控失败原因（只允许稳定枚举，不透传上游正文/异常信息）。
_SAFE_UNAVAILABLE_REASONS = frozenset({
    "rate_limited", "quota_exhausted", "timeout", "transport_error",
    "upstream_error", "invalid_response",
})
_REASON_MESSAGES = {
    "rate_limited": "地图查询频率受限：先复用已有资料，不要立即重复同一查询，稍后再试",
    "quota_exhausted": "地图查询额度已用尽：先复用已有资料，稍后或联系管理员处理",
    "timeout": "地图查询超时，请先复用已有资料，稍后再试",
}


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
    reason: str | None = None,
) -> HarnessRuntimeError:
    """provider 未配置/超时/失败的统一错误（安全文案）。

    ``details`` 仅允许 ``{"capability": <受控能力名>}`` 以及可选的原因
    枚举 ``reason``；禁止 provider 名、URL、密钥、headers、异常正文、
    完整请求体及任意自定义键。守卫在工厂内执行，不能只依赖 adapter
    调用方自觉脱敏。
    """
    if reason is not None and reason not in _SAFE_UNAVAILABLE_REASONS:
        raise HarnessRuntimeError.from_error(
            code=ErrorCode.VALIDATION_ERROR, message="规划能力错误原因不合法",
        )
    if details is not None:
        if (
            not isinstance(details, dict)
            or not {"capability"} <= set(details) <= {"capability", "reason"}
            or details["capability"] not in _SAFE_UNAVAILABLE_CAPABILITIES
            or ("reason" in details and details["reason"] not in _SAFE_UNAVAILABLE_REASONS)
        ):
            raise HarnessRuntimeError.from_error(
                code=ErrorCode.VALIDATION_ERROR, message="规划能力错误详情不合法",
            )
    final_details = dict(details) if details is not None else None
    if reason is not None:
        final_details = {**(final_details or {}), "reason": reason}
    return HarnessRuntimeError.from_error(
        code=ErrorCode.PLANNING_CAPABILITY_UNAVAILABLE,
        message=_REASON_MESSAGES.get(reason, _PROVIDER_UNAVAILABLE_MESSAGE),
        retryable=retryable,
        details=final_details,
    )


# ── 邻近排序（模型侧只读查询面与规划共用同一距离口径） ─────────────────────

_EARTH_RADIUS_KM = 6371.0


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
