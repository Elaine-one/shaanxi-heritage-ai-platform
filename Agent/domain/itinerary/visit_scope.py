"""从已确认的需求生成可随行程版本回放的委托边界。"""
from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator


class VisitWindow(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid", strict=True)
    day: int = Field(ge=1, le=15)
    start: int = Field(ge=0, lt=1440)
    end: int = Field(gt=0, le=1440)

    @model_validator(mode="after")
    def ordered(self):
        if self.start >= self.end:
            raise ValueError("结束时间须晚于开始时间")
        return self

    @classmethod
    def parse(cls, value: str):
        def minutes(clock):
            hour, minute = clock.split(":")
            if (len(hour) != 2 or len(minute) != 2 or not (hour + minute).isdecimal()
                    or int(minute) >= 60):
                raise ValueError("时间须为 HH:MM")
            return int(hour) * 60 + int(minute)

        day, interval = value.split("@")
        start, end = interval.split("-")
        return cls(day=int(day), start=minutes(start), end=minutes(end))

    def label(self):
        return (f"{self.day}@{self.start // 60:02d}:{self.start % 60:02d}-"
                f"{self.end // 60:02d}:{self.end % 60:02d}")


class VisitScope(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid", strict=True)
    self_arranged: tuple[Literal["往返", "餐饮", "住宿"], ...] = ()
    windows: tuple[VisitWindow, ...] = ()

    @classmethod
    def from_requirements(cls, requirements):
        def confirmed(field):
            if requirements.source_of(field) in {"user_input", "choice_card"}:
                return requirements.value_of(field) or ()
            return ()

        return cls(self_arranged=tuple(confirmed("self_arranged")),
                   windows=tuple(VisitWindow.parse(v) for v in confirmed("time_windows")))

    def apply(self, payload):
        """按需求版本整体替换，撤销限制时清掉旧快照。"""
        if self.self_arranged or self.windows:
            payload["visit_scope"] = self.model_dump(mode="json")
        else:
            payload.pop("visit_scope", None)
        if "往返" in self.self_arranged:
            payload["round_trip_required"] = False

