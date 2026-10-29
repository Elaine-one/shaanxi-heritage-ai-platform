"""C71 immutable working itinerary; activities are the only writable schedule.

Provider measurements enter through verified observations, never through model
proposals. Position and return-day projections are derived from this sequence.
"""
from __future__ import annotations

from datetime import date, timedelta
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator


class PositionChainConflict(ValueError):
    """结构化领域诊断；保持标准异常，不让领域依赖校验器内部实现。"""
    def __init__(self, count, conflicts):
        self.details = {"kind": "position_chain_conflict", "conflict_count": count,
                        "conflicts": conflicts, "omitted_conflicts": count - len(conflicts)}
        super().__init__(f"位置链有 {count} 处冲突：交通起点须等于前一落点，地点改变需要显式交通活动")


class Value(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid", strict=True)


class Place(Value):
    place_id: str = Field(min_length=1, max_length=200)
    name: str = Field(min_length=1, max_length=300)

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


class Activity(Value):
    activity_id: str = Field(min_length=1, max_length=100)
    kind: Literal["heritage", "poi", "dining", "transport", "lodging", "rest", "optional"]
    title: str = Field(min_length=1, max_length=200)
    description: str = Field(default="", max_length=1000)
    place: Place | None = None
    start_time: str | None = None
    duration_minutes: int | None = Field(default=None, ge=0)
    provenance: Provenance
    heritage_id: str | None = None
    observation_ids: tuple[str, ...] = ()
    origin: Place | None = None
    destination: Place | None = None
    mode: Literal["driving", "walking", "bicycling", "public_transit", "rail", "flight"] | None = None
    route_record_id: str | None = None

    @field_validator("start_time")
    @classmethod
    def valid_clock(cls, value):
        if value is not None:
            if (len(value) != 5 or value[2] != ":" or not value[:2].isascii()
                    or not value[3:].isascii() or not value[:2].isdigit() or not value[3:].isdigit()
                    or not 0 <= int(value[:2]) < 24 or not 0 <= int(value[3:]) < 60):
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
            raise ValueError("非遗活动需要真实项目引用")
        if self.kind != "heritage" and self.heritage_id is not None:
            raise ValueError("非遗身份只能用于非遗活动")
        if self.kind == "transport":
            if self.origin is None or self.destination is None or self.mode is None:
                raise ValueError("交通活动需要起点、终点和方式")
            if self.place is not None:
                raise ValueError("交通位置由两端派生，不另写 place")
        elif any(value is not None for value in (self.origin, self.destination, self.mode, self.route_record_id)):
            raise ValueError("只有交通活动可以持有交通两端和路线引用")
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
                        f"「{latest_title}」结束 {end_text} 重叠；请调整 start_time/"
                        f"duration，或把移动拆成显式交通活动")
                last_start, previous_title = start, activity.title
            if activity.end_minute is not None:
                latest_end, latest_title = activity.end_minute, activity.title
        return self


class Finding(Value):
    code: str
    day_index: int | None = None
    activity_id: str | None = None
    message: str


class ActivityPlan(Value):
    schema_version: Literal[10] = 10
    requirements_version: int | None = Field(default=None, ge=1)
    departure: Place | None = None
    departure_date: str | None = None
    requested_days: int | None = Field(default=None, ge=1, le=366)
    round_trip_required: bool = False
    days: tuple[Day, ...] = ()

    @model_validator(mode="after")
    def structural_integrity(self):
        places = [place for day in self.days for item in day.items
                  for place in (item.place, item.origin, item.destination) if place is not None]
        if self.departure is not None:
            places.append(self.departure)
        names = {}
        for place in places:
            if place.place_id in names and names[place.place_id] != place.name:
                raise ValueError("相同地点身份不能指向不同名称")
            names[place.place_id] = place.name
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
        # Known positions are continuous even across empty/rest days. Unknown
        # activity positions invalidate certainty until an explicit arrival.
        current = self.departure
        conflicts, conflict_count = [], 0
        for day in self.days:
            for position, item in enumerate(day.items, start=1):
                proposed = item.origin if item.kind == "transport" else item.place
                if current is not None and proposed is not None and current.place_id != proposed.place_id:
                    conflict_count += 1
                    if len(conflicts) < 20:
                        conflicts.append({"day_index": day.day_index, "position": position,
                            "activity_id": item.activity_id, "title": item.title,
                            "kind": "origin_mismatch" if item.kind == "transport" else "transport_missing",
                            "expected_place": current.model_dump(), "proposed_place": proposed.model_dump(),
                            "next_step": ("同一地点复用 expected_place 的 place_id；不同地点须在"
                                          "此前显式补交通活动（origin=前一落点, destination=新落点, "
                                          "mode=...），不能只改名称；行政区/城市名不是具体活动地点，"
                                          "不能替代 POI 的 place_id/name。")})
                if item.kind == "transport":
                    current = item.destination
                elif item.place is not None:
                    current = item.place
                elif item.kind not in {"rest", "lodging", "optional"}:
                    current = None
        if conflict_count:
            raise PositionChainConflict(conflict_count, conflicts)
        return self

    def findings(self, return_fact=None) -> tuple[Finding, ...]:
        findings = []
        if not any(day.items for day in self.days):
            findings.append(Finding(code="empty_itinerary", message="尚无有效行程活动"))
        if self.round_trip_required and self.departure is None:
            findings.append(Finding(code="return_missing", message="尚未记录出发地，无法核对返程"))
        elif self.round_trip_required:
            fact = return_fact if return_fact is not None else self.return_fact()
            if fact.status in {"absent", "unclosed"}:
                findings.append(Finding(code="return_missing",
                    message="尚未安排返回出发地的明确交通"))
            elif fact.status == "ambiguous":
                places = "、".join(sorted({str(row.get("place") or "未知地点")
                                          for row in fact.ambiguous_days or fact.unverified_days}))[:200]
                findings.append(Finding(code="return_unverified",
                    message=f"返程日无法确认：{places or '部分地点'}的城市归属尚未核实"))
            elif fact.basis != "verified_city":
                findings.append(Finding(code="return_place_unverified",
                    message="返程日期按工作稿身份推导，地点归属尚未全部核实"))
        for day in self.days:
            for item in day.items:
                if item.kind == "transport" and item.route_record_id is None:
                    findings.append(Finding(code="route_unmeasured", day_index=day.day_index,
                                            activity_id=item.activity_id, message="计划交通尚无路线测量依据"))
                elif item.place is None and item.kind not in {"transport", "rest", "lodging"}:
                    findings.append(Finding(code="place_unknown", day_index=day.day_index,
                                            activity_id=item.activity_id, message="活动地点尚待落实"))
        return tuple(findings)

    def return_fact(self, scope=None):
        """统一返程推导；旧调用默认字符串身份假设，结果显式标记。"""
        from Agent.domain.itinerary.return_facts import derive_return_fact
        return derive_return_fact(self, scope)

    @property
    def return_day(self) -> int | None:
        return self.return_fact().day_index

    def position_chain(self) -> tuple[dict, ...]:
        current = self.departure
        rows = []
        for day in self.days:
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
        return cls.model_validate_json(json.dumps(unfreeze_json(payload), ensure_ascii=False))

    def to_payload(self):
        return self.model_dump(mode="json")
