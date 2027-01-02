"""不可变工作行程：活动序列是唯一可写排期。

供方测量只能经已核实的观察进入，绝不来自模型提议；位置与返程日
投影均由该序列推导。
"""
from __future__ import annotations

from datetime import date, timedelta
from typing import Literal, Mapping

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

import re

from .opening_hours import opening_conflict
from .visit_scope import VisitScope
from .place_identity import same_landing_point, same_route_place


class PositionChainConflict(ValueError):
    """结构化领域诊断；保持标准异常，不让领域依赖校验器内部实现。"""
    def __init__(self, count, conflicts):
        self.details = {"kind": "position_chain_conflict", "conflict_count": count,
                        "conflicts": conflicts, "omitted_conflicts": count - len(conflicts),
                        "next_step": (
                            "只改冲突的那条交通或前一项地点：交通 origin 必须等于前一落点；"
                            "rest/lodging 无 place 不会改变落点。住宿未定时不要编造酒店 POI；"
                            "可用已知城市/区域名作为 rest/lodging 的 place，或保持该项无 place，"
                            "把下一条交通的 origin 写成前一落点。若班次实际从车站/机场出发而"
                            "前一落点不是该站，请新增一段接驳交通（前一落点→车站/机场），"
                            "再把班次所在交通段的端点与 schedule.origin/destination 写成实际"
                            "站点；不要为了通过位置链校验把班次起点改回前一落点而丢弃 schedule。"
                            "不要重发整份行程，先局部修正。")}
        first = conflicts[0] if conflicts else None
        detail = ""
        if isinstance(first, dict):
            expected = (first.get("expected_place") or {}).get("name")
            proposed = (first.get("proposed_place") or {}).get("name")
            if expected or proposed:
                detail = (f"；第 {first.get('day_index')} 天「{first.get('title')}」"
                          f"起点是「{proposed or '未填'}」，前一落点是「{expected or '未知'}」")
        super().__init__(
            f"位置链有 {count} 处冲突{detail}：交通活动的起点必须等于前一落点"
            "（非交通活动的地点变化按顺序停留推进，不再要求补交通）")


class PlaceIdentityConflict(ValueError):
    """同一 place_id 被写成两个不同地点名称。"""
    def __init__(self, place_id, names, conflicts=None):
        conflict_rows = list(conflicts or ())
        self.details = {
            "kind": "place_identity_conflict",
            "place_id": place_id,
            "names": list(names)[:4],
            "conflict_count": len(conflict_rows) or 1,
            "conflicts": conflict_rows[:8],
            "next_step": (
                "同一 place_id 只能对应一个地点。两个地点不同就使用各自的真实 place_id；"
                "同一地点的行政区层级写法差异（如 西安/西安市/陕西省西安市）不算冲突。"
                "不要把一个 POI 的 place_id 复用到另一个地点或其不同分支（如南广场/北广场）。"
                "若同一 place_id 只是同一地点的站名/简称差异（如「榆林」与「榆林站」），"
                "按本次已查询/研究记录中的正式名称统一全稿引用（含交通 origin/destination），"
                "一次改完并保留接驳/交通活动，不要删除活动绕过。一次修正所有列出的冲突活动，"
                "不要重发整份行程。"),
        }
        super().__init__(
            f"地点身份 {place_id} 同时指向「{'」「'.join(list(names)[:4])}」；"
            "同一 place_id 只能对应一个名称")


class Value(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid", strict=True)


class Place(Value):
    place_id: str = Field(min_length=1, max_length=200)
    name: str = Field(min_length=1, max_length=300)
    # 地图提供方营业时间原文（如 "周二至周日 09:00–17:00开放；周一全天不开放"）；
    # 仅供排程核对（opening_hours_conflict 发现项），不是平台已确认事实。
    # 无详情数据时为空（按未知处理，不猜测）。
    opening_hours: str = Field(default="", max_length=500)

    @field_validator("place_id", "name")
    @classmethod
    def nonblank(cls, value):
        if not value.strip():
            raise ValueError("地点标识和名称不得为空白")
        return value


class Provenance(Value):
    source: Literal["model", "user", "default", "legacy"]
    message_id: str | None = None
    legacy_revision_id: str | None = None

    @model_validator(mode="after")
    def has_source_reference(self):
        if self.source == "user" and not self.message_id:
            raise ValueError("用户事实必须有真实消息引用")
        if self.source == "legacy" and not self.legacy_revision_id:
            raise ValueError("历史转换必须有来源版本")
        return self


def _validate_clock_value(value: str) -> bool:
    if len(value) != 5 or value[2] != ":" or not value[:2].isascii() \
            or not value[3:].isascii() or not value[:2].isdigit() \
            or not value[3:].isdigit() or not 0 <= int(value[:2]) < 24 \
            or not 0 <= int(value[3:]) < 60:
        return False
    return True


def _schedule_stop_base(value: str) -> str:
    """班次站点/端点比较基准：去空白标点、站点别名与常见后缀。"""
    text = re.sub(r"[\s·•,，:：()（）\[\]【】「」『』\"'“”‘’]", "", str(value or ""))
    text = text.replace("客站", "站")
    for suffix in ("火车站", "高铁站", "汽车客运站", "汽车站", "客运站",
                   "机场", "站"):
        if text.endswith(suffix) and len(text) > len(suffix):
            text = text[:-len(suffix)]
            if suffix == "机场":
                text = text.replace("国际", "")
            break
    if len(text) > 1 and text[-1] in {"市", "县", "区"}:
        text = text[:-1]
    return text


def _schedule_stop_compatible(left: str, right: str) -> bool:
    """活动端点与班次站点是否指同一地点（同站/同城；不同站不混同）。"""
    a, b = _schedule_stop_base(left), _schedule_stop_base(right)
    if not a or not b:
        return False
    if a == b:
        return True
    # 机场常见“城市+机场名”与“城市+机场”变体（如西安咸阳国际机场/咸阳机场）；
    # 火车站不做包含匹配，避免把“西安站”和“西安北站”混成同一站。
    left_is_airport = str(left or "").strip().endswith("机场")
    right_is_airport = str(right or "").strip().endswith("机场")
    if left_is_airport and right_is_airport:
        return a.endswith(b) or b.endswith(a) or a.startswith(b) or b.startswith(a)
    return False


class TransportSchedule(Value):
    """固定班次的结构化时刻证据（车次/班次、站点、时刻、适用日期与依据）。

    综合公交路线估算（``route_record_id``）与班次证据用途不同：班次证据
    独立于估算，必须是研究记录中真实出现的班次、站点与时刻；样本日期
    不是出行日时只能记为 ``reference``，不能把参考班次写成目标日或已确认
    班次。班次起终点必须与该交通活动两端一致；从市区到车站的接驳应单独
    成段，不能把市区出发时刻直接当成班次发车时刻。
    """

    service: str = Field(min_length=1, max_length=60)
    origin: str = Field(min_length=1, max_length=80, description=(
        "班次实际出发站/城市（如「西安站」「西安」），须与交通活动 origin 一致。"))
    destination: str = Field(min_length=1, max_length=80, description=(
        "班次实际到达站/城市（如「榆林站」「榆林」），须与交通活动 destination 一致。"))
    departure_time: str
    arrival_time: str
    basis: Literal["reference", "target_date", "confirmed"] = "reference"
    service_date: str | None = Field(default=None, description=(
        "来源显示的适用日期 YYYY-MM-DD。参考班次可填样本日；目标日期班次"
        "必须等于行程日。"))
    record_id: str = Field(min_length=1, max_length=100, description=(
        "包含该班次与时刻的研究记录 ID；须同时列入 observation_ids。"))

    @field_validator("service", "origin", "destination", "record_id")
    @classmethod
    def nonblank(cls, value):
        if not value.strip():
            raise ValueError("班次名、班次起终点与研究记录引用不得为空白")
        return value.strip()

    @field_validator("departure_time", "arrival_time")
    @classmethod
    def valid_clock(cls, value):
        if not _validate_clock_value(value):
            raise ValueError("班次时刻须为合法 HH:MM")
        return value

    @field_validator("service_date")
    @classmethod
    def valid_date(cls, value):
        if value is not None and date.fromisoformat(value).isoformat() != value:
            raise ValueError("班次适用日期须为 YYYY-MM-DD")
        return value

    @model_validator(mode="after")
    def consistent(self):
        if self.arrival_minute <= self.departure_minute:
            raise ValueError("到达时刻必须晚于出发时刻；跨午夜班次请拆分")
        if self.basis in {"target_date", "confirmed"} and not self.service_date:
            raise ValueError("目标日期班次或已确认班次必须填写 service_date")
        return self

    @property
    def departure_minute(self) -> int:
        return int(self.departure_time[:2]) * 60 + int(self.departure_time[3:])

    @property
    def arrival_minute(self) -> int:
        return int(self.arrival_time[:2]) * 60 + int(self.arrival_time[3:])

    @property
    def duration_minutes(self) -> int:
        return self.arrival_minute - self.departure_minute


class Activity(Value):
    activity_id: str = Field(min_length=1, max_length=100)
    kind: Literal["heritage", "poi", "dining", "transport", "lodging", "rest", "optional"]
    title: str = Field(min_length=1, max_length=200)
    description: str = Field(default="", max_length=1000)
    place: Place | None = None
    start_time: str | None = Field(default=None, description=(
        "建议开始时刻 HH:MM（24 小时制）。与已确认场次/班次区分：用户未定日期时"
        "可写合理建议时段，但不得把推测写成已确认演出、开放或班次时间；"
        "无法给出具体时刻时用 time_note 说明建议时段或待核实原因。"))
    time_note: str | None = Field(default=None, max_length=160, description=(
        "无具体 start_time 时的时间说明：建议时段（如“建议上午出发，班次待查”）、"
        "证据不足（如“演出场次未公布，待核实”）或有意灵活安排；"
        "与 start_time 二选一即可，不得虚构已确认场次/班次/开放时间。"))
    duration_minutes: int | None = Field(default=None, ge=0)
    provenance: Provenance
    heritage_id: str | None = None
    observation_ids: tuple[str, ...] = ()
    origin: Place | None = Field(default=None, description=(
        "交通起点 {place_id, name}。kind=transport 时必填；place_id 必须等于"
        "前一个落点的 place_id（含隐式移动后的落点）。"))
    destination: Place | None = Field(default=None, description=(
        "交通终点 {place_id, name}。kind=transport 时必填。"))
    mode: Literal["driving", "walking", "bicycling", "public_transit", "rail", "flight"] | None = Field(
        default=None, description=(
            "交通方式，kind=transport 时必填：driving|walking|bicycling|"
            "public_transit|rail|flight。自驾写 driving（勿写 self_driving）、"
            "公共交通写 public_transit；兼容别名 self_driving/public_transport，"
            "服务端自动归一。"))
    route_record_id: str | None = Field(default=None, description=(
        "驾车或公交的 lookup_travel_route 记录。省略可自动匹配，显式 null 不绑定。"))
    schedule: TransportSchedule | None = Field(default=None, description=(
        "固定班次结构化时刻证据 {service, origin, destination, departure_time, "
        "arrival_time, basis, service_date, record_id}。origin/destination 为班次"
        "实际发到站点，须与活动两端一致（市区到车站的接驳请单独成段）。"
        "basis=reference（来源显示日期非出行日，仅参考）/target_date（来源明确"
        "覆盖出行日）；confirmed 需用户确认/购票的服务端依据，模型不得自填。"
        "填 schedule 时不得再保留 route_record_id；start_time 与班次出发时刻一致。"))
    # 仅 lodging 使用：显式区分具体酒店/住宿区域/用户自行安排/无需住宿
    # （夜间交通等）；未声明时由地点证据与保守规则派生，不猜已确认酒店。
    lodging_arrangement: Literal["hotel", "area", "self_arranged", "none"] | None = None
    # 仅 lodging 使用：本条住宿连续覆盖的晚数（默认 1）。连续同地点住宿
    # 可一次写 nights=2，不必逐晚重复条目；起算夜仍是该活动所在日。
    nights: int | None = Field(default=None, ge=1, le=60)

    @field_validator("start_time")
    @classmethod
    def valid_clock(cls, value):
        if value is not None and not _validate_clock_value(value):
            raise ValueError("计划时刻须为合法 HH:MM")
        return value

    @field_validator("title")
    @classmethod
    def nonblank_title(cls, value):
        if not value.strip():
            raise ValueError("活动名称不得为空白")
        return value

    @model_validator(mode="after")
    def valid_activity(self):
        if self.kind == "heritage" and not self.heritage_id:
            raise ValueError("非遗活动需要真实项目引用（只有 query_heritage_graph 返回过的项目才能标 heritage；库外体验请用 poi）")
        if self.kind != "heritage" and self.heritage_id is not None:
            raise ValueError("非遗身份只能用于非遗活动")
        if self.lodging_arrangement is not None and self.kind != "lodging":
            raise ValueError("只有住宿活动可以声明住宿方式")
        if self.nights is not None and self.kind != "lodging":
            raise ValueError("只有住宿活动可以声明连续晚数 nights")
        if self.kind == "transport":
            if self.origin is None or self.destination is None or self.mode is None:
                missing = "、".join(name for name, value in (
                    ("origin(起点)", self.origin),
                    ("destination(终点)", self.destination),
                    ("mode(方式)", self.mode)) if value is None)
                raise ValueError(
                    f"交通活动缺少必填字段：{missing}；mode 合法取值 "
                    "driving|walking|bicycling|public_transit|rail|flight")
            if self.place is not None:
                raise ValueError("交通位置由两端派生，不另写 place")
            if self.schedule is not None:
                if self.mode not in {"rail", "public_transit", "flight"}:
                    raise ValueError(
                        "schedule 班次证据只适用于 rail/public_transit/flight；"
                        "驾车、步行、骑行不是固定班次，不填写 schedule")
                if self.route_record_id is not None:
                    raise ValueError(
                        "班次证据与综合路线估算用途不同，不能同时作为同一交通段的权威证据："
                        "填写 schedule 时请清除 route_record_id")
                if self.start_time is None:
                    raise ValueError(
                        "填写班次证据时须同时给出 start_time（等于班次出发时刻）")
                if self.start_time != self.schedule.departure_time:
                    raise ValueError(
                        f"start_time（{self.start_time}）应与班次出发时刻 "
                        f"{self.schedule.departure_time} 一致")
                if (self.duration_minutes is not None
                        and self.duration_minutes != self.schedule.duration_minutes):
                    raise ValueError(
                        f"duration_minutes 应与班次运行时长 "
                        f"{self.schedule.duration_minutes} 分钟一致（或省略）")
                if self.schedule.record_id not in self.observation_ids:
                    raise ValueError("班次证据引用必须属于已绑定的观察集合")
                if (not _schedule_stop_compatible(
                        self.schedule.origin, self.origin.name)
                        or not _schedule_stop_compatible(
                            self.schedule.destination, self.destination.name)):
                    raise ValueError(
                        "schedule 的班次起终点必须与该交通活动 origin/destination 一致"
                        f"（班次 {self.schedule.origin}→{self.schedule.destination}；"
                        f"活动 {self.origin.name}→{self.destination.name}）；"
                        "从市区到车站的接驳请先单独安排交通段")
        elif any(value is not None for value in (
                self.origin, self.destination, self.mode, self.route_record_id, self.schedule)):
            raise ValueError("只有交通活动可以持有交通两端、路线引用或班次证据")
        if self.route_record_id and self.route_record_id not in self.observation_ids:
            raise ValueError("路线引用必须属于已绑定的观察集合")
        if self.end_minute is not None and self.end_minute > 1440:
            raise ValueError("活动跨过午夜，请显式拆分到下一日")
        return self

    @property
    def start_minute(self) -> int | None:
        return None if self.start_time is None else int(self.start_time[:2]) * 60 + int(self.start_time[3:])

    @property
    def end_minute(self) -> int | None:
        if self.schedule is not None and self.start_minute is not None:
            return self.schedule.arrival_minute
        if self.start_minute is None or self.duration_minutes is None:
            return None
        return self.start_minute + self.duration_minutes

    @property
    def end_time(self) -> str | None:
        value = self.end_minute
        return None if value is None else f"{value // 60:02d}:{value % 60:02d}"


class Day(Value):
    day_index: int = Field(ge=1, le=366)
    plan_date: str | None = None
    theme: str = Field(default="", max_length=300)
    items: tuple[Activity, ...] = ()

    @field_validator("plan_date")
    @classmethod
    def valid_date(cls, value):
        if value is not None and date.fromisoformat(value).isoformat() != value:
            raise ValueError("日期须为 YYYY-MM-DD")
        return value

    @model_validator(mode="after")
    def ordered_intervals(self):
        last_start, latest_end, latest_title = None, None, ""
        previous_title = ""
        for index, activity in enumerate(self.items, start=1):
            start = activity.start_minute
            if start is not None:
                if last_start is not None and start < last_start:
                    previous = f"{last_start // 60:02d}:{last_start % 60:02d}"
                    raise ValueError(
                        f"活动顺序与计划时间不一致：第 {self.day_index} 天第 {index} 个"
                        f"活动「{activity.title}」{activity.start_time} 早于前一个活动"
                        f"「{previous_title}」开始 {previous}；请把 start_time 调到 "
                        f"{previous} 之后，或调整前一活动时长")
                if latest_end is not None and start < latest_end:
                    end_text = f"{latest_end // 60:02d}:{latest_end % 60:02d}"
                    raise ValueError(
                        f"活动时间重叠：第 {self.day_index} 天第 {index} 个活动"
                        f"「{activity.title}」{activity.start_time} 与前一个活动"
                        f"「{latest_title}」结束 {end_text} 重叠；请把 start_time "
                        f"改为 {end_text}（或之后），或缩短前一活动时长")
                last_start, previous_title = start, activity.title
            if activity.end_minute is not None:
                latest_end, latest_title = activity.end_minute, activity.title
        return self


class Finding(Value):
    code: str
    day_index: int | None = None
    activity_id: str | None = None
    message: str


def _as_mapping(value) -> dict:
    if isinstance(value, dict):
        return value
    dump = getattr(value, "model_dump", None)
    result = dump(mode="json") if callable(dump) else None
    return result if isinstance(result, dict) else {}


def day_display_title(day) -> str:
    """日展示标题：只从当前活动 items 派生，编辑性 theme 不覆盖活动事实。

    历史实现把模型整日替换时写下的 ``Day.theme`` 当作日标题；局部修改活动
    后 theme 不会更新，真实会话出现“活动已换东湖、标题/路线图仍写博物馆”。
    展示标题与报告/前端统一由本函数从当前 items 派生；theme 仅在没有任何
    活动可派生时作为空日占位，不再代表已发生安排。
    """
    data = _as_mapping(day)
    projected = str(data.get("display_title") or "").strip()
    if projected:
        return projected
    items = data.get("items") or ()
    core: list[str] = []
    transport_labels: list[str] = []
    lodging_labels: list[str] = []
    dining_labels: list[str] = []
    optional_labels: list[str] = []
    rest_labels: list[str] = []
    other_labels: list[str] = []
    last_destination = ""

    def add(target: list[str], text: str) -> None:
        text = str(text or "").strip()
        if text and text not in target:
            target.append(text)

    for raw in items:
        item = _as_mapping(raw)
        kind = item.get("kind")
        title = str(item.get("title") or "")
        if kind == "transport":
            origin = _as_mapping(item.get("origin")).get("name")
            destination = _as_mapping(item.get("destination")).get("name")
            add(transport_labels, title
                or (f"{origin} → {destination}" if origin and destination else ""))
            if destination:
                last_destination = str(destination)
        elif kind == "lodging":
            add(lodging_labels, title)
        elif kind == "rest":
            add(rest_labels, title)
        elif kind == "dining":
            # 餐饮不是一天的标题性内容：有展馆/景点/体验时优先它们。
            add(dining_labels, title)
        elif kind == "optional":
            # 可选项目不能无条件成为整天主标题（到达/住宿/休息日尤其如此）。
            add(optional_labels, title)
        elif kind in {"heritage", "poi"}:
            add(core, title)
        else:
            add(other_labels, title)
    if core:
        return " · ".join(core[:2])
    # 到达/住宿日：交通与住宿是当天主体，优先据此派生标题。
    if transport_labels and lodging_labels and last_destination:
        return f"抵达{last_destination} · {lodging_labels[0]}"
    for labels in (transport_labels, lodging_labels, optional_labels,
                   dining_labels, other_labels, rest_labels):
        if labels:
            return " · ".join(labels[:2])
    # 有活动但都不可作为标题（例如整日只有休息/住宿）：不再用可能陈旧的
    # 编辑性 theme 冒充当前安排；无任何活动时才允许 theme 占位。
    if not items:
        theme = str(data.get("theme") or "").strip()
        if theme:
            return theme
    index = data.get("day_index") or data.get("day")
    return f"第 {index} 天" if index else ""


#: 需用户动作（改期/补地点/补返程）才能消除的发现项代码。
#: 路线未测量（route_unmeasured）与归属未核实（return_*_unverified）
#: 是服务端核实状态，由报告如实标注，不计入待确认数量。
_ACTIONABLE_FINDING_CODES = frozenset({
    "opening_hours_conflict", "place_unknown", "return_missing",
})


#: 报告与工作稿共同口径：只有这两类交通方式有 provider 路线测量契约。
REQUIRED_ROUTE_MEASUREMENT_MODES = frozenset({"driving", "public_transit"})


def _place_core_name(name) -> str:
    """轻量地名核心：只去掉末尾的 市/区/县，不做联网归属解析。"""
    value = str(name or "").strip()
    for suffix in ("市", "区", "县"):
        if value.endswith(suffix) and len(value) > len(suffix):
            return value[:-len(suffix)]
    return value


def _return_attempt_destination(plan: "ActivityPlan", departure: Place | None) -> str | None:
    """识别“返程交通已安排、终点归属未核实”的终点名。

    结构性归属回退把未知归属按地点身份当异地，返程段因此不会进入
    ``segments``，相关记录落在 ``structural_days`` 而非 ``unverified_days``。
    这里只识别“存在一条以出发地城市为意图终点的交通段”，不把城市归属
    当作已知；没有这种交通段时保持 ``None``，让调用方继续报“尚未安排返程”。

    判定只用地名本身：去掉末尾 市/区/县 后，目的地核心名以出发地核心名
    开头（如「西安北站」以「西安」开头），或与出发地同名但标识不同，视为返程意图
    终点。这不依赖 provider 归属记录，也不宣称终点已核实属于出发地城市。

    只看整条行程最后一段交通：返程是旅程的终点动作。中途经过「西安北站」
    再换乘去汉中的站内换乘不是返程；若最后一笔移动的目的地不是出发城市，
    必须继续报 ``return_missing``，让用户补返程。
    """
    if departure is None:
        return None
    dep_name = str(departure.name or "").strip()
    dep_id = str(departure.place_id or "").strip()
    if not dep_name:
        return None
    dep_core = _place_core_name(dep_name)
    from Agent.domain.itinerary.place_identity import place_relation

    last_transport = None
    for day in reversed(plan.days):
        for item in reversed(day.items):
            if item.kind == "transport" and item.destination is not None:
                last_transport = item
                break
        if last_transport is not None:
            break
    if last_transport is None:
        return None
    name = str(last_transport.destination.name or "").strip()
    if not name or (dep_id and str(last_transport.destination.place_id or "").strip() == dep_id):
        return None
    dest_core = _place_core_name(name)
    starts_with = bool(dep_core and dest_core.startswith(dep_core))
    if starts_with or place_relation(dep_name, name) in {"same", "contains"}:
        return name
    return None


def _return_unverified_place(plan: "ActivityPlan", fact, departure: Place | None) -> str | None:
    """返程终点名：最后一段 return_place → 未核实/歧义日 place → 返程尝试终点。"""
    for row in reversed(tuple(getattr(fact, "segments", ()) or ())):
        place = str(row.get("return_place") or "").strip()
        if place:
            return place
    for group in (getattr(fact, "ambiguous_days", ()) or (),
                  getattr(fact, "unverified_days", ()) or ()):
        for row in reversed(tuple(group)):
            place = str(row.get("place") or "").strip()
            if place:
                return place
    attempt = _return_attempt_destination(plan, departure)
    if attempt:
        return attempt
    for row in reversed(tuple(getattr(fact, "structural_days", ()) or ())):
        place = str(row.get("place") or "").strip()
        if place:
            return place
    return None

#: 正式交付的核心结构化缺口口径（框架阶段允许保留，报告与就绪据此降级预览）：
#: - 需要具体地点：heritage/poi/dining/lodging；optional 是可跳过候选，rest 无需地点；
#:   dining 允许自由用餐/区域候选（不强制具体 POI），故不列为硬性地点缺口；
#: - 需要建议时间：heritage/poi/transport；dining/lodging/rest 可灵活安排。
_DELIVERABLE_PLACE_KINDS = frozenset({"heritage", "poi", "lodging"})
_DELIVERABLE_TIME_KINDS = frozenset({"heritage", "poi", "transport"})
DELIVERY_GAP_LABELS = {"place": "具体地点", "start_time": "建议时间"}


def expected_trip_nights(plan, return_fact=None) -> int:
    """行程实际需要住宿的夜数：返程日之前每一晚；未知时按已排天数估计。"""
    if return_fact is not None and getattr(return_fact, "status", None) == "known":
        day = getattr(return_fact, "day_index", None)
        if day is not None:
            return max(0, int(day) - 1)
    return max(0, len(plan.days) - 1) if plan.days else 0


def lodging_coverage(plan, expected_nights: int, *,
                     hotel_place_keys=frozenset()) -> dict:
    """按实际夜次派生住宿覆盖；区分酒店/区域/未定地点/未安排/自行安排。

    第 i 天的 lodging 活动默认覆盖第 i 晚；声明 ``nights=N`` 时连续覆盖
    i..i+N-1 晚（连续同地点住宿可一次表达，不必逐晚重复）。显式声明
    ``lodging_arrangement=area`` 即视为已声明住宿区域——只写城市/区域
    或暂未填具体地点都不再计为“未定地点”；``hotel`` 需要具体地点否则
    仍记 unplaced。``hotel_place_keys`` 为外部证据已确认的酒店地点身份
    集合；无证据一律按“区域/地点（酒店未定）”保守展示。
    """
    expected = max(0, int(expected_nights or 0))
    explicit = []
    # 每晚候选保留（来源日, 活动）；来源日等于当晚的条目是“当晚锚定”。
    by_night: dict[int, list[tuple[int, object]]] = {}
    for day in plan.days:
        for item in day.items:
            if item.kind != "lodging":
                continue
            explicit.append(item)
            span = int(item.nights or 1)
            for offset in range(span):
                night = day.day_index + offset
                if 1 <= night <= expected:
                    by_night.setdefault(night, []).append((day.day_index, item))

    def classify(items):
        if not items:
            return "missing", None
        for item in items:
            arrangement = item.lodging_arrangement
            if arrangement in {"self_arranged", "none"}:
                return arrangement, item
            has_place = (item.place is not None
                         and bool(str(item.place.name or "").strip()))
            if arrangement == "area":
                return "area", item
            if arrangement == "hotel":
                return ("hotel", item) if has_place else ("unplaced", item)
            if has_place:
                if (item.place.place_id in hotel_place_keys
                        or item.place.name.strip() in hotel_place_keys):
                    return "hotel", item
                return "area", item
        return "unplaced", items[0]

    def identity(item):
        place = item.place
        return (item.activity_id, item.lodging_arrangement,
                place.place_id if place is not None else None,
                (place.name or "").strip() if place is not None else None)

    slots = []
    overlaps = []
    for night_day in range(1, expected + 1):
        candidates = by_night.get(night_day, [])
        # 当晚明确写下的住宿优先于前一日跨夜住宿；不因插入顺序被跨夜条目覆盖。
        anchored = [item for day_index, item in candidates
                    if day_index == night_day]
        selected = anchored or [item for _, item in candidates]
        distinct = []
        for _, item in candidates:
            if identity(item) not in [identity(row) for row in distinct]:
                distinct.append(item)
        if len(distinct) > 1:
            overlaps.append({
                "night": night_day,
                "activity_ids": [item.activity_id for item in distinct],
                "chosen_activity_id": selected[0].activity_id,
            })
        status, item = classify(selected)
        if status == "missing" and "住宿" in plan.visit_scope.self_arranged:
            status = "self_arranged"
        place = item.place if item is not None else None
        slots.append({
            "night": night_day,
            "day_index": night_day,
            "status": status,
            "activity_id": item.activity_id if item is not None else None,
            "title": item.title if item is not None else None,
            "place": place.name if place is not None else None,
            "place_id": place.place_id if place is not None else None,
        })

    counts = {key: sum(1 for slot in slots if slot["status"] == key)
              for key in ("hotel", "area", "unplaced", "missing",
                          "self_arranged", "none")}
    placed = counts["hotel"] + counts["area"]
    covered = placed + counts["self_arranged"] + counts["none"]
    unresolved = counts["unplaced"] + counts["missing"]
    by_city = []
    for slot in slots:
        if slot["status"] not in {"hotel", "area"} or not slot["place"]:
            continue
        city = slot["place"].strip()
        row = next((entry for entry in by_city if entry["city"] == city), None)
        if row is None:
            row = {"city": city, "nights": 0, "kind": slot["status"]}
            by_city.append(row)
        row["nights"] += 1
        if slot["status"] == "hotel":
            row["kind"] = "hotel"

    stays = []
    for slot in slots:
        if slot["status"] not in {"hotel", "area", "self_arranged", "none"}:
            continue
        identity = (slot["status"], slot["place_id"], slot["place"])
        if (stays and stays[-1]["identity"] == identity
                and stays[-1]["days"][-1] + 1 == slot["day_index"]):
            stays[-1]["days"].append(slot["day_index"])
        else:
            stays.append({"identity": identity, "status": slot["status"],
                          "place": slot["place"], "place_id": slot["place_id"],
                          "title": slot["title"], "days": [slot["day_index"]]})
    for stay in stays:
        stay["nights"] = len(stay["days"])
        stay.pop("identity", None)

    if expected == 0:
        # 单日/当日往返通常无需住宿；但行程里若有明确的非"无需住宿"住宿活动，
        # 不得反过来说"无需住宿"（尊重显式安排）。
        status = ("not_needed" if not explicit or all(
            item.lodging_arrangement == "none" for item in explicit)
            else "arranged")
    elif not explicit and unresolved:
        status = "unconfirmed"
    elif unresolved == 0 and placed == expected:
        status = "confirmed"
    elif unresolved == 0:
        status = "arranged"
    else:
        status = "partial"
    return {
        "status": status,
        "expected_nights": expected,
        "explicit_count": len(explicit),
        "covered_nights": covered,
        "confirmed_nights": placed,
        "hotel_nights": counts["hotel"],
        "area_nights": counts["area"],
        "unassigned_nights": counts["unplaced"],
        "unplaced_nights": counts["unplaced"],
        "missing_nights": counts["missing"],
        "unresolved_nights": unresolved,
        "self_arranged_nights": counts["self_arranged"],
        "no_lodging_nights": counts["none"],
        "by_city": by_city,
        "area_only": placed > 0 and counts["hotel"] == 0,
        "stays": stays,
        "night_slots": slots,
        "overlaps": overlaps,
        "overlap_nights": len(overlaps),
        "coverage_complete": expected == 0 or unresolved == 0,
    }


def delivery_gap_fields(kind: str | None) -> tuple[str, ...]:
    """某一活动类型需要哪些交付结构化字段（地点/建议时间）。"""
    fields = []
    if kind in _DELIVERABLE_PLACE_KINDS:
        fields.append("place")
    if kind in _DELIVERABLE_TIME_KINDS:
        fields.append("start_time")
    return tuple(fields)

_IMPLICIT_MOVE_LIMIT = 20

#: 不透明地点标识（provider POI id、geo:坐标）：纯 ASCII 数字/字母/分隔符。
#: 两个**不同**的不透明标识代表两个不同地点，名称只是标签，不能据此合并。
_OPAQUE_PLACE_ID = re.compile(r"^[A-Za-z0-9:_.-]{4,}$")


def same_place_reference(left: Place, right: Place) -> bool:
    """同一地点的引用判定（位置链/落点比较用）。

    逐字 place_id 相同 → 同一地点；两个不同的不透明 provider 标识 →
    不同地点（同名的两个 POI 不能互相顶替）；其余（自然名/行政区名/
    geo 坐标与名称混用）按名称的领域语义判定**同一地点**（``西安``/
    ``西安市``/``陕西省西安市`` 等价；行政区上下级、分支限定词、
    跨城市同名区县都不算同一点）。
    """
    if left.place_id == right.place_id:
        return True
    if _OPAQUE_PLACE_ID.match(left.place_id) and _OPAQUE_PLACE_ID.match(right.place_id):
        return False
    return same_landing_point(left.name, right.name)


def analyze_position_chain(days, departure):
    """位置链分析：硬冲突（交通起点不符）与隐式移动分开返回。

    **硬冲突只保留交通活动**：已声明的交通起点必须等于前一落点，否则路线
    测量会绑错路段。非交通活动的地点变化不报错——它按"顺序停留"推进
    落点，并作为 **隐式移动** 供模型/视图提示。要求每个 POI 前补一条
    "从城市出发"的交通，会把正常地点变化变成大量假冲突。

    返回 ``(conflicts, conflict_count, implicit_moves, omitted_implicit)``。
    纯函数、不写模型字段：隐式移动是派生视图，不能进 ``ActivityPlan``
    payload（payload schema 冻结，新增键不在既有读取契约内）。
    """
    current = departure
    prior_day = 0
    conflicts, conflict_count = [], 0
    implicit_moves, implicit_count = [], 0
    for day in days:
        if day.day_index != prior_day + 1 or not day.items:
            current = None
        prior_day = day.day_index
        for position, item in enumerate(day.items, start=1):
            if item.kind == "transport":
                origin = item.origin
                if (current is not None and origin is not None
                        and not same_place_reference(current, origin)):
                    conflict_count += 1
                    if len(conflicts) < 20:
                        conflicts.append({
                            "day_index": day.day_index, "position": position,
                            "activity_id": item.activity_id, "title": item.title,
                            "kind": "origin_mismatch",
                            "expected_place": current.model_dump(),
                            "proposed_place": origin.model_dump(),
                            "next_step": (
                                "把这条交通的 origin 改成 expected_place（前一个落点，"
                                "含隐式移动后的落点）：同一地点可用 西安/西安市/"
                                "陕西省西安市 等等价写法；具体点落在城市内也允许"
                                "（如 西安市 → 西安北站）。区县与城市之间的行政包含"
                                "不是同一落点；需要从别处出发时，先在该活动之前按顺序"
                                "补一条起点正确的交通。")})
                current = item.destination
                continue
            place = item.place
            if place is not None:
                if current is not None and not same_place_reference(current, place):
                    implicit_count += 1
                    if len(implicit_moves) < _IMPLICIT_MOVE_LIMIT:
                        implicit_moves.append({
                            "day_index": day.day_index, "position": position,
                            "activity_id": item.activity_id, "title": item.title,
                            "from": current.model_dump(), "to": place.model_dump()})
                current = place
            elif item.kind not in {"rest", "lodging", "optional"}:
                current = None
    omitted = max(0, implicit_count - len(implicit_moves))
    return conflicts, conflict_count, implicit_moves, omitted


def implicit_moves_with_scope(plan, place_scope=None) -> tuple[dict, ...]:
    """附带跨城判定的隐式移动（普通短距离移动保留为提示，不阻断）。

    只有两端归属都经已核实 scope 解析到不同城市时才标 ``cross_city``；
    归属未知时不猜测跨城，交由报告标注未核实。
    """
    _, _, moves, _ = analyze_position_chain(plan.days, plan.route_start)
    rows = []
    for move in moves:
        row = dict(move)
        row["cross_city"] = False
        row["from_city"] = None
        row["to_city"] = None
        if place_scope is not None and hasattr(place_scope, "region_of"):
            try:
                from_region = place_scope.region_of(Place.model_validate(move["from"]))
                to_region = place_scope.region_of(Place.model_validate(move["to"]))
            except Exception:  # noqa: BLE001 — 判定失败只保留未知，不误报
                from_region = to_region = None
            from_city = (from_region.city if from_region is not None and from_region.known else None)
            to_city = (to_region.city if to_region is not None and to_region.known else None)
            row["from_city"], row["to_city"] = from_city, to_city
            row["cross_city"] = bool(from_city and to_city and from_city != to_city)
        rows.append(row)
    return tuple(rows)


#: 行程连续性与换乘余量的提示阈值（仅作 advisory，不阻断保存）。
# 规划提示下限，不能据此宣称班次一定赶得上。
_FIXED_DEPARTURE_BUFFER_MINUTES = 30
_TRANSIT_ENTRY_BUFFER_MINUTES = 10
_ARRIVAL_BUFFER_MINUTES = 20
#: 休息项里写成餐食的标题也按餐饮核对地点，避免用改 kind 规避提示。
_MEAL_TITLE_HINT = re.compile(r"(早餐|午餐|晚餐|早饭|午饭|晚饭)")
#: 明确写“自由用餐/区域候选/自行解决”的餐饮不要求具体 POI（与交付缺口同口径）。
_FREE_MEAL_HINT = re.compile(r"(自由用餐|自由解决|自行解决|随意吃|随便吃|区域候选)")


def _known_place_lookup(plan) -> dict[str, Place]:
    known: dict[str, Place] = {}
    if plan.departure is not None and plan.departure.name.strip():
        known[plan.departure.name.strip()] = plan.departure
    for day in plan.days:
        for item in day.items:
            for place in (item.place, item.origin, item.destination):
                if place is not None and place.name.strip():
                    known.setdefault(place.name.strip(), place)
    return known


def _longest_common_cjk(left: str, right: str) -> str:
    best = ""
    previous = [0] * (len(right) + 1)
    for i, char in enumerate(left, start=1):
        current = [0] * (len(right) + 1)
        for j, other in enumerate(right, start=1):
            if char == other:
                current[j] = previous[j - 1] + 1
                if current[j] > len(best):
                    best = left[i - current[j]:i]
        previous = current
    return best


def _resolve_activity_place(item, known: dict[str, Place]) -> Place | None:
    """餐饮未写 place 时，若标题明确提到已知地点名，用它核对衔接（不写回 payload）。

    支持完整地点名包含或至少 3 个连续汉字的共同片段（如“金延安”），
    避免把仅共享 2 字地名（“安塞”）的城区餐饮误当成具体景点。
    """
    if item.place is not None:
        return item.place
    if item.kind != "dining":
        return None
    title = str(item.title or "")
    best: Place | None = None
    for name, place in known.items():
        if len(name) < 2:
            continue
        matched = name in title
        if not matched and len(name) >= 3:
            shared = _longest_common_cjk(title, name)
            matched = len(shared) >= 3
        if matched and (best is None or len(name) > len(best.name)):
            best = place
    return best


def fixed_departure(item: Activity) -> bool:
    return (item.kind == "transport" and item.start_minute is not None
            and (item.mode in {"rail", "flight"} or item.schedule is not None))


def _measured_end(item, route_durations):
    if (item.kind == "transport" and item.route_record_id
            and item.start_minute is not None and route_durations):
        duration = route_durations.get(item.activity_id)
        if duration is None:
            duration = route_durations.get(item.route_record_id)
        if duration is not None and not isinstance(duration, bool):
            try:
                minutes = int(round(float(duration)))
                if minutes > 0:
                    return item.start_minute + minutes
            except (TypeError, ValueError, OverflowError):
                pass
    return None


def _effective_end(item, route_durations):
    return _measured_end(item, route_durations) or item.end_minute


def _station_wait(item, location):
    return (item.kind == "rest" and location is not None and item.place is not None
            and location.name.strip().endswith(("站", "机场", "航站楼", "码头"))
            and same_place_reference(location, item.place)
            and not _MEAL_TITLE_HINT.search(item.title) and "用餐" not in item.title
            and any(word in item.title for word in ("候车", "候机", "候船", "候乘", "安检", "等车")))


def _deadline(minutes):
    hours, minute = divmod(minutes % 1440, 60)
    return ("前日 " if minutes < 0 else "") + f"{hours:02d}:{minute:02d}"


def _departure_checks(plan, route_durations):
    """核对当日活动与定时出发的衔接。留白不消耗假定时长，也不能抹掉已知时间下界。"""
    findings, windows = [], []
    for day in plan.days:
        access = previous = None
        approach = {}
        last_end = None
        location = None
        has_previous = False
        arrival_known = False
        for item in day.items:
            if item.kind == "optional":
                continue
            # 同站安检、候乘就是到站余量的一部分，保留到站依据。
            if _station_wait(item, location):
                continue
            if (has_previous and item.kind == "rest"
                    and item.place is None and item.start_minute is None):
                continue
            if fixed_departure(item) and has_previous:
                gap = item.start_minute - last_end if last_end is not None else None
                stop = item.origin
                station_suffixes = {"rail": ("站",), "flight": ("机场", "航站楼")}.get(
                    item.mode, ("站", "码头"))
                at_stop = (location is not None and stop is not None and same_place_reference(location, stop)
                           and location.name.strip().endswith(station_suffixes))
                buffer = {"rail": "铁路或高铁进站、安检", "flight": "值机、安检与登机"}.get(
                    item.mode, "进站与换乘")
                label = f"第 {day.day_index} 天「{item.title}」{item.start_time} 出发"
                latest = item.start_minute - _FIXED_DEPARTURE_BUFFER_MINUTES
                window = dict(day_index=day.day_index, departure=item.start_time,
                              stop=stop.name if stop else None, latest_arrival=_deadline(latest),
                              buffer_minutes=_FIXED_DEPARTURE_BUFFER_MINUTES, status="unverified")
                window.update(approach)
                windows.append(window)
                limit = ""
                if at_stop and access is not None:
                    arrival = _measured_end(access, route_durations)
                    if arrival is not None:
                        minutes = arrival - access.start_minute
                        leave = _deadline(latest - minutes)
                        window.update({"transfer_minutes": minutes,
                                       "latest_leave": leave, "slack_minutes": latest - arrival})
                        limit = (f"按当前路线从「{access.origin.name}」最迟 {leave} 动身，"
                                 "另留步行、等车时间。")
                # 班次仅给出城市时无法从同城关系推出人已经在车站。
                if gap is not None and gap < _FIXED_DEPARTURE_BUFFER_MINUTES:
                    window["status"] = "tight"
                    timing = f"最多仅 {gap} 分钟" if gap >= 0 else f"已重叠 {-gap} 分钟"
                    findings.append(Finding(
                        code="transfer_buffer_short", day_index=day.day_index,
                        activity_id=item.activity_id,
                        message=f"{label}，与前段安排衔接{timing}。{limit}请提前结束前段活动或调整班次，预留接驳及{buffer}时间。"))
                elif not at_stop or not arrival_known or (access is not None and "latest_leave" not in window):
                    findings.append(Finding(
                        code="departure_access_unverified", day_index=day.day_index,
                        activity_id=item.activity_id,
                        message=f"{label}，到达出发地点的时间待核实。请核对接驳耗时，预留{buffer}时间，再确定前一项的结束时间。"))
                else:
                    window["status"] = "within_window"
            access = (item if item.kind == "transport" and item.origin is not None
                      and item.mode in REQUIRED_ROUTE_MEASUREMENT_MODES and not fixed_departure(item)
                      else None)
            # 提供接驳之前的实际占用区间，改班次也不会消除前段重叠。
            approach = {}
            if access is not None:
                approach = {"from": access.origin.name, "transfer_start": access.start_time}
                if previous is not None:
                    approach["previous_activity"] = previous.title
                    prior_end = _effective_end(previous, route_durations)
                    if prior_end is not None and prior_end < 1440:
                        approach["previous_end"] = _deadline(prior_end)
                        if access.start_minute is not None:
                            approach["gap_before_transfer_minutes"] = access.start_minute - prior_end
            previous = item
            end = _effective_end(item, route_durations)
            if end is not None:
                last_end = max(last_end or 0, end)
            elif item.start_minute is not None:
                last_end = max(last_end or 0, item.start_minute)
            location = item.destination if item.kind == "transport" else item.place
            arrival_known = end is not None
            has_previous = True
    return tuple(findings), tuple(windows)


def departure_findings(plan, route_durations=None) -> tuple[Finding, ...]:
    return _departure_checks(plan, route_durations)[0]


def departure_windows(plan, route_durations=None):
    return _departure_checks(plan, route_durations)[1]


def continuity_findings(plan, route_durations: Mapping[str, object] | None = None) -> tuple[Finding, ...]:
    """通用行程连续性提示：折返、餐饮无地点、住宿后外出、换乘余量与跨日衔接。

    全部是派生 advisory（不修改 payload、不阻断保存）；用于编辑回执和
    工作稿读模型提示模型自行调整，不针对具体目的地硬编码。绑定路线的
    有效耗时以路线估算为准，供到达后的换乘余量提示使用。
    """
    known = _known_place_lookup(plan)
    findings = list(departure_findings(plan, route_durations))
    prev_day_last: Place | None = None

    for day in plan.days:
        items = list(day.items)
        current = prev_day_last
        day_last = prev_day_last
        prev_item_end: int | None = None
        sequence: list[tuple[int, object, Place]] = []
        lodging_entry: tuple[int, object, Place] | None = None
        before_lodging_places: list[Place] = []
        lodging_return_reported = False
        has_day_activity_place = False
        for index, item in enumerate(items, start=1):
            place = _resolve_activity_place(item, known)
            is_meal = (item.kind == "dining"
                       or (item.kind == "rest" and bool(_MEAL_TITLE_HINT.search(item.title))))
            is_free_meal = bool(_FREE_MEAL_HINT.search(
                f"{item.title} {getattr(item, 'description', '') or ''}"))
            if is_meal and not is_free_meal and item.place is None and place is None:
                findings.append(Finding(
                    code="meal_place_unconfirmed", day_index=day.day_index,
                    activity_id=item.activity_id,
                    message=(f"第 {day.day_index} 天「{item.title}」未写具体地点或片区，"
                             "无法核对与前后行程的衔接；请补充地点/片区，"
                             "或把后续交通起点写成用餐后所在位置")))
            if item.kind == "transport":
                if (current is not None and item.origin is not None
                        and not same_place_reference(current, item.origin)):
                    boundary = prev_day_last is not None and not has_day_activity_place
                    findings.append(Finding(
                        code="day_boundary_gap" if boundary else "route_continuity_mismatch",
                        day_index=day.day_index, activity_id=item.activity_id,
                        message=(
                            f"第 {day.day_index} 天「{item.title}」从「{item.origin.name}」出发，"
                            f"但{'前一日最后位置' if boundary else '前一项位置'}为"
                            f"「{current.name}」；请核对前一晚落脚点，"
                            "或把交通起点改为实际出发位置")))
                if item.start_minute is not None and prev_item_end is not None:
                    gap = item.start_minute - prev_item_end
                    threshold = (_TRANSIT_ENTRY_BUFFER_MINUTES
                                 if item.mode == "public_transit" and not fixed_departure(item) else None)
                    if threshold is not None and 0 <= gap < threshold:
                        findings.append(Finding(
                            code="transfer_buffer_short", day_index=day.day_index,
                            activity_id=item.activity_id,
                            message=(f"第 {day.day_index} 天「{item.title}」距上一项结束仅 "
                                     f"{gap} 分钟，"
                                     "进站、安检与换乘"
                                     f"余量偏紧；建议提前 {threshold}–45 分钟到站/候车或调整前一项时间；"
                                     "请用已有资料或路线查询核实后直接调整到可行安排，不要只在回复承认紧张")))
                next_item = items[index] if index < len(items) else None
                item_end = _effective_end(item, route_durations)
                if (item_end is not None and next_item is not None
                        and next_item.start_minute is not None and not fixed_departure(next_item)
                        and not _station_wait(next_item, item.destination)):
                    gap = next_item.start_minute - item_end
                    if 0 <= gap < _ARRIVAL_BUFFER_MINUTES:
                        findings.append(Finding(
                            code="transfer_buffer_short", day_index=day.day_index,
                            activity_id=next_item.activity_id,
                            message=(f"第 {day.day_index} 天「{item.title}」到达后距"
                                     f"「{next_item.title}」开始仅 {gap} 分钟，"
                                     "出站/步行/换乘衔接偏紧；建议留出至少 20 分钟余量，"
                                     "按已有距离/路线资料直接调整到达或下一项时间")))
                current = item.destination
                day_last = item.destination
                prev_item_end = item_end
                continue
            if item.kind in {"rest", "optional"}:
                prev_item_end = _effective_end(item, route_durations)
                continue
            if place is not None:
                has_day_activity_place = True
                if item.kind == "lodging":
                    lodging_entry = (index, item, place)
                    before_lodging_places = [row[2] for row in sequence]
                else:
                    sequence.append((index, item, place))
                    # 只有回到入住前已经去过的地点才算“入住后折返”；
                    # 入住后去一个新地点吃晚饭/看演出是正常安排。
                    if (lodging_entry is not None and not lodging_return_reported
                            and any(same_place_reference(prev, place)
                                    for prev in before_lodging_places)):
                        lodging_return_reported = True
                        findings.append(Finding(
                            code="lodging_return_trip", day_index=day.day_index,
                            activity_id=item.activity_id,
                            message=(f"第 {day.day_index} 天入住「{lodging_entry[2].name}」后还安排了"
                                     f"「{item.title}」（{place.name}），当天可能需要往返；"
                                     "建议把该活动调整到入住前，或改在住宿附近安排")))
                current = place
                day_last = place
            prev_item_end = _effective_end(item, route_durations)
        # 同日折返：同一对地点往返 >=3 次，或同一地点出现 >=3 次。
        dedup: list[tuple[int, object, Place]] = []
        for row in sequence:
            if dedup and same_place_reference(dedup[-1][2], row[2]):
                continue
            dedup.append(row)
        pair_counts: dict[tuple[str, str], int] = {}
        for left, right in zip(dedup, dedup[1:]):
            names = tuple(sorted((left[2].name.strip(), right[2].name.strip())))
            pair_counts[names] = pair_counts.get(names, 0) + 1
        reported = False
        for (name_a, name_b), count in pair_counts.items():
            if count >= 3:
                reported = True
                findings.append(Finding(
                    code="route_backtracking", day_index=day.day_index,
                    message=(f"第 {day.day_index} 天在「{name_a}」与「{name_b}」之间往返 "
                             f"{count} 次，存在折返；建议把同一片区活动排在一起，减少来回移动")))
                break
        if not reported:
            name_counts: dict[str, int] = {}
            for _index, _item, place in dedup:
                name_counts[place.name.strip()] = name_counts.get(place.name.strip(), 0) + 1
            for name, count in name_counts.items():
                if count >= 3:
                    findings.append(Finding(
                        code="route_backtracking", day_index=day.day_index,
                        message=(f"第 {day.day_index} 天多次回到「{name}」（{count} 次），"
                                 "路线可能折返；建议按片区顺序重排")))
                    break
        prev_day_last = day_last if items else None
    # 同一活动同一代码只保留一条提示（例如连续交通边界同时命中出发与到达余量），
    # 避免模型收到重复回执后反复改稿。
    unique: list[Finding] = []
    seen: set[tuple[str, int | None, str | None]] = set()
    for finding in findings:
        if finding.activity_id is not None:
            key = (finding.code, finding.day_index, finding.activity_id)
            if key in seen:
                continue
            seen.add(key)
        unique.append(finding)
    return tuple(unique)


class ActivityPlan(Value):
    schema_version: Literal[10] = 10
    requirements_version: int | None = Field(default=None, ge=1)
    departure: Place | None = None
    departure_date: str | None = None
    requested_days: int | None = Field(default=None, ge=1, le=366)
    round_trip_required: bool = False
    visit_scope: VisitScope = VisitScope()
    days: tuple[Day, ...] = ()

    @model_validator(mode="after")
    def structural_integrity(self):
        places = [place for day in self.days for item in day.items
                  for place in (item.place, item.origin, item.destination) if place is not None]
        if self.departure is not None:
            places.append(self.departure)
        names = {}
        identity_conflicts = []
        for place in places:
            registered = names.get(place.place_id)
            if registered is not None:
                # 同一 place_id 的名称按领域语义等价判定（西安/西安市/陕西省
                # 西安市是同一地点的不同写法；用户原表达保留在各条目里，不做
                # 字符串改写）。带分支限定词（大雁塔南/北广场、陕历博/秦汉馆）
                # 或跨城市同名区县（北京朝阳区/长春朝阳区）仍判冲突——
                # place_id 相同而地点不同说明有一处用错了地点。
                if registered != place.name and not same_route_place(
                        registered, place.name):
                    row = next((item for item in identity_conflicts
                                if item["place_id"] == place.place_id), None)
                    if row is None:
                        row = {"place_id": place.place_id,
                               "names": [registered]}
                        identity_conflicts.append(row)
                    if place.name not in row["names"]:
                        row["names"].append(place.name)
                continue
            names[place.place_id] = place.name
        if identity_conflicts:
            first = identity_conflicts[0]
            raise PlaceIdentityConflict(first["place_id"], first["names"],
                                        identity_conflicts)
        indices = [day.day_index for day in self.days]
        if indices != sorted(set(indices)):
            raise ValueError("行程日必须唯一且按日序排列")
        if self.requested_days is not None and indices and indices[-1] > self.requested_days:
            raise ValueError("安排超出用户行程天数")
        ids = [item.activity_id for day in self.days for item in day.items]
        if len(ids) != len(set(ids)):
            raise ValueError("活动标识全稿必须唯一")
        dates = [day.plan_date for day in self.days if day.plan_date]
        if dates != sorted(set(dates)):
            raise ValueError("行程日期必须唯一且递增")
        if self.departure_date is not None:
            first_date = date.fromisoformat(self.departure_date)
            if first_date.isoformat() != self.departure_date:
                raise ValueError("出发日期须为 YYYY-MM-DD")
            for day in self.days:
                if day.plan_date and day.plan_date != (first_date + timedelta(days=day.day_index - 1)).isoformat():
                    raise ValueError("日期与出发日、日序冲突")
        # 已登记的休息可承接前一落点；尚未安排的日期不推定其落点。
        # 硬冲突只校验**已声明的交通起点**；非交通地点变化按隐式移动推进
        # （见 analyze_position_chain 的说明）。
        conflicts, conflict_count, _implicit, _omitted = analyze_position_chain(
            self.days, self.route_start)
        if conflict_count:
            raise PositionChainConflict(conflict_count, conflicts)
        return self

    @property
    def route_start(self):
        return None if "往返" in self.visit_scope.self_arranged else self.departure

    def meal_gap_days(self):
        if "餐饮" in self.visit_scope.self_arranged:
            return []
        limited = {window.day for window in self.visit_scope.windows}
        return [day.day_index for day in self.days if day.items and day.day_index not in limited
                and not any(item.kind == "dining" for item in day.items)]

    def scope_findings(self, route_durations=None):
        """查证过的车程优先于提案。缺时刻只能说明尚未证实，不能断言已越界。"""
        excluded = self.visit_scope.self_arranged
        for window in self.visit_scope.windows:
            if self.requested_days and window.day > self.requested_days:
                yield Finding(code="outside_visit_window", day_index=window.day,
                              message=f"第{window.day}天的限定时段超出当前行程天数，请核对需求")
                continue
            starts = [item.start_minute for day in self.days if day.day_index == window.day
                      for item in day.items]
            if not any(t is not None and window.start <= t < window.end for t in starts):
                yield Finding(code="visit_time_unknown", day_index=window.day,
                              message=f"第{window.day}天限定时段内尚无明确安排")
        for day in self.days:
            for item in day.items:
                if ((item.kind == "dining" and "餐饮" in excluded)
                        or (item.kind == "lodging" and "住宿" in excluded
                            and item.lodging_arrangement not in {"none", "self_arranged"})):
                    yield Finding(code="self_arranged_conflict", day_index=day.day_index,
                                  activity_id=item.activity_id,
                                  message=f"第{day.day_index}天「{item.title}」属于用户自理事项")
            windows = [w for w in self.visit_scope.windows if w.day == day.day_index]
            if not windows:
                continue
            limits = "、".join(w.label().split("@")[1] for w in windows)
            for item in day.items:
                start = item.start_minute
                end = _effective_end(item, route_durations)
                if start is not None and not any(
                        w.start <= start < w.end and (end is None or end <= w.end)
                        for w in windows):
                    code, reason = "outside_visit_window", "超出委托时段"
                elif start is None or end is None:
                    code, reason = "visit_time_unknown", "缺少起止依据，无法核对委托时段"
                else:
                    continue
                yield Finding(code=code, day_index=day.day_index, activity_id=item.activity_id,
                              message=f"第{day.day_index}天「{item.title}」{reason} {limits}")

    def findings(self, return_fact=None, route_durations=None) -> tuple[Finding, ...]:
        findings = list(self.scope_findings(route_durations))
        if not any(day.items for day in self.days):
            findings.append(Finding(code="empty_itinerary", message="尚无有效行程活动"))
        if self.round_trip_required and self.departure is None:
            findings.append(Finding(code="return_missing", message="尚未记录出发地，无法核对返程"))
        elif self.round_trip_required:
            fact = return_fact if return_fact is not None else self.return_fact()
            if fact.status in {"absent", "unclosed"}:
                # 有返程交通/到达尝试但终点归属未核实，与真正没有返程安排
                # 是两回事：前者是 verification，后者才是需要用户动作的 decision。
                unverified_endpoint = (
                    fact.status == "unclosed"
                    and fact.reason == "trip_unclosed"
                    and bool(fact.ambiguous_days or fact.unverified_days
                             or _return_attempt_destination(self, self.departure)))
                if unverified_endpoint:
                    place = _return_unverified_place(self, fact, self.departure)
                    findings.append(Finding(
                        code="return_unverified",
                        message=(f"返程交通已安排，但返程终点「{place or '目的地'}」"
                                 "的城市归属尚未核实；报告会如实标注")))
                else:
                    findings.append(Finding(code="return_missing",
                        message="尚未安排返回出发地的明确交通"))
            elif fact.status == "ambiguous":
                places = "、".join(sorted({str(row.get("place") or "未知地点")
                                          for row in fact.ambiguous_days or fact.unverified_days}))[:200]
                findings.append(Finding(code="return_unverified",
                    message=f"返程日无法确认：{places or '部分地点'}的城市归属尚未核实"))
            elif fact.basis != "verified_city":
                findings.append(Finding(code="return_place_unverified",
                    message="返程日期按当前行程安排推导，返程地点归属尚未全部核实"))
        for day in self.days:
            for item in day.items:
                if (item.kind == "transport"
                        and item.mode in REQUIRED_ROUTE_MEASUREMENT_MODES
                        and item.route_record_id is None
                        and item.schedule is None):
                    findings.append(Finding(code="route_unmeasured", day_index=day.day_index,
                                            activity_id=item.activity_id, message="计划交通尚无路线测量依据"))
                elif (item.place is None and item.kind not in
                      {"transport", "rest", "lodging", "dining"}):
                    # 餐饮允许自由用餐/区域候选，不强制具体 POI（与
                    # _DELIVERABLE_PLACE_KINDS 同一口径）。
                    # 同一句话重复三条时用户不知道该补哪一项：
                    # 待落实项必须能定位到具体一天、一个活动。
                    findings.append(Finding(code="place_unknown", day_index=day.day_index,
                                            activity_id=item.activity_id,
                                            message=f"第 {day.day_index} 天「{item.title}」还缺具体地点"))
                if (item.place is not None and item.place.opening_hours
                        and item.kind in {"heritage", "poi", "dining", "optional"}
                        and item.start_time):
                    conflict = opening_conflict(
                        item.place.opening_hours, day.plan_date,
                        item.start_time, item.duration_minutes)
                    if conflict:
                        findings.append(Finding(
                            code="opening_hours_conflict", day_index=day.day_index,
                            activity_id=item.activity_id,
                            message=f"第 {day.day_index} 天「{item.title}」{conflict}"))
        for dep in self.optional_dependencies():
            findings.append(Finding(
                code="optional_dependency", day_index=dep["day"],
                activity_id=dep["activity_id"],
                message=(f"第 {dep['day']} 天「{dep['title']}」的起点是备选活动"
                         f"「{dep['optional_title']}」的地点；备选未成行时该段不成立，"
                         "请改为从上一项确定安排出发")))
        findings.extend(continuity_findings(self, route_durations))
        return tuple(findings)

    def actionable_findings(self, return_fact=None) -> tuple[Finding, ...]:
        """需用户动作才能消除的发现项（报告卡 pending_count 的唯一口径）。"""
        return tuple(f for f in self.findings(return_fact=return_fact)
                     if f.code in _ACTIONABLE_FINDING_CODES)

    def optional_dependencies(self) -> tuple[dict, ...]:
        """后续正式交通以同日前序备选（optional）活动地点为起点时的依赖行。

        备选活动未确定是否参加；transport 起点引用它的地点意味着：一旦备选
        被跳过，后续路线起点就不成立。这里只做派生提示，不改变既有位置链
        校验（历史已保存 payload 仍可读）。
        """
        rows = []
        for day in self.days:
            current_place_id = None
            current_optional = None
            for position, item in enumerate(day.items, start=1):
                if item.kind == "transport":
                    if (item.origin is not None and current_optional is not None
                            and item.origin.place_id == current_place_id):
                        rows.append({
                            "day": day.day_index, "position": position,
                            "activity_id": item.activity_id, "title": item.title,
                            "optional_title": current_optional.title,
                            "origin": item.origin.model_dump(),
                        })
                    if item.destination is not None:
                        current_place_id = item.destination.place_id
                        current_optional = None
                elif item.place is not None:
                    if item.kind == "optional":
                        # 同一地点已由确定活动建立时，跳过备选仍在该处，不构成依赖；
                        # 只有备选把当前落点带到一个尚未确定的位置时才记录依赖。
                        if not (current_place_id == item.place.place_id
                                and current_optional is None):
                            current_place_id = item.place.place_id
                            current_optional = item
                    else:
                        current_place_id = item.place.place_id
                        current_optional = None
        return tuple(rows)

    def delivery_gaps(self) -> tuple[dict, ...]:
        """正式交付前仍需补齐的核心结构化缺口（只读派生，不改 schema）。

        与 ``findings`` 的区别：``findings`` 面向工作稿/用户待核实（含可选/餐饮等
        宽口径）；这里只回答“现在能否称为完整可执行攻略”，供报告评估、工作稿
        就绪与规划完成缺口共用同一口径。框架阶段允许这些缺口存在并可保存；
        真实未知只保留提示，不逼模型虚构地点/时间。
        """
        gaps = []
        for day in self.days:
            for item in day.items:
                missing = []
                fields = delivery_gap_fields(item.kind)
                if "place" in fields and item.place is None:
                    lodging_region = (item.kind == "lodging"
                                      and item.lodging_arrangement in {"area", "self_arranged", "none"})
                    if not lodging_region:
                        missing.append("place")
                if ("start_time" in fields and item.start_time is None
                        and not str(item.time_note or "").strip()):
                    missing.append("start_time")
                if missing:
                    gaps.append({"day": day.day_index, "activity_id": item.activity_id,
                                 "title": item.title, "kind": item.kind,
                                 "missing": missing})
        return tuple(gaps)

    def return_fact(self, scope=None):
        """统一返程推导；未注入 scope 时按结构性身份假设，结果显式标记。"""
        from Agent.domain.itinerary.return_facts import derive_return_fact
        return derive_return_fact(self, scope)

    @property
    def return_day(self) -> int | None:
        return self.return_fact().day_index

    def position_chain(self) -> tuple[dict, ...]:
        current = self.route_start
        prior_day = 0
        rows = []
        for day in self.days:
            if day.day_index != prior_day + 1 or not day.items:
                current = None
            prior_day = day.day_index
            start = current
            for item in day.items:
                if item.kind == "transport":
                    current = item.destination
                elif item.place is not None:
                    current = item.place
                elif item.kind not in {"rest", "lodging", "optional"}:
                    current = None
            rows.append({"day_index": day.day_index,
                         "start": start.model_dump() if start else None,
                         "end": current.model_dump() if current else None})
        return tuple(rows)

    @classmethod
    def from_payload(cls, payload):
        # JSON mode accepts arrays for immutable tuples, while preserving strict
        # scalar validation (not Pydantic's permissive Python coercion).
        import json
        from Agent.core.contracts.immutable import unfreeze_json
        raw = unfreeze_json(payload)
        # 兼容本字段引入前的历史 revision：旧 schedule 没有 origin/destination，
        # 读取时按活动端点补齐；新写入仍由编辑工具要求显式提供班次起终点。
        if isinstance(raw, Mapping):
            for day in raw.get("days") or ():
                if not isinstance(day, Mapping):
                    continue
                for item in day.get("items") or ():
                    if not isinstance(item, Mapping):
                        continue
                    schedule = item.get("schedule")
                    if not isinstance(schedule, dict):
                        continue
                    for field in ("origin", "destination"):
                        if str(schedule.get(field) or "").strip():
                            continue
                        endpoint = item.get(field)
                        name = (endpoint.get("name")
                                if isinstance(endpoint, Mapping) else endpoint)
                        if isinstance(name, str) and name.strip():
                            schedule[field] = name.strip()
        return cls.model_validate_json(json.dumps(raw, ensure_ascii=False))

    def to_payload(self):
        # 未声明范围的历史工作稿保持原有序列化形状。
        return self.model_dump(mode="json", exclude={"visit_scope"} if self.visit_scope == VisitScope() else set())
