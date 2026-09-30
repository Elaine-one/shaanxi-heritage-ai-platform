"""负荷排程采用合成路线；不访问网络与数据库。"""
from types import SimpleNamespace
from dataclasses import replace

import pytest

from Agent.domain.itinerary.day_allocation import DayAllocationPolicy, allocate_by_workload
from Agent.domain.itinerary.itinerary_quality import require_transport_complete
from Agent.domain.itinerary.return_planning import attach_return
from Agent.domain.itinerary.travel_planning import ItineraryDay
from Agent.runtime import HarnessRuntimeError
from test_return_planning import base, return_leg


def allocate(count=9, days=15, *, minutes=20, visit=90, entries=None):
    return allocate_by_workload(
        [SimpleNamespace(stop=i) for i in range(count)], days,
        [SimpleNamespace(duration_minutes=minutes) for _ in range(count)],
        [visit] * count, DayAllocationPolicy.from_requirements(entries or {}), 480,
    )


def test_long_trip_does_not_force_one_favorite_per_day():
    kept, days, _, _ = allocate()
    assert kept == 9
    assert [len(day) for day in days[:3]] == [4, 4, 1]


def test_food_and_relaxed_pace_reserve_more_flexible_time():
    ordinary = allocate(4, 2)[1]
    food = allocate(4, 2, entries={"interests": {"value": ["food"]}})[1]
    relaxed = allocate(4, 2, entries={"pace": {"value": "relaxed"}})[1]
    assert list(map(len, ordinary)) == [4, 0]
    assert list(map(len, food)) == [3, 1]
    assert list(map(len, relaxed)) == [3, 1]


def test_unknown_leg_is_not_treated_as_zero_for_combining_stops():
    assert list(map(len, allocate(2, 2, minutes=None)[1])) == [1, 1]


def test_shortfall_keeps_contiguous_route_prefix():
    kept, days, _, dropped = allocate(8, 1, minutes=100)
    assert kept == 2 and days == [[0, 1]] and dropped == list(range(2, 8))


def test_flexible_days_do_not_require_extra_projects_or_fake_time_blocks():
    value = base()
    value = replace(value, days=(value.days[0], ItineraryDay(day_index=2), ItineraryDay(day_index=3)))
    value = attach_return(value, return_leg(value))
    require_transport_complete(value)
    assert not value.days[1].stops and not value.days[1].blocks


def test_flexible_days_do_not_hide_missing_return():
    value = replace(base(), days=(base().days[0], ItineraryDay(day_index=2)), round_trip_required=True)
    require_transport_complete(value)
    from Agent.domain.itinerary.itinerary_quality import transport_quality_blockers
    assert "往返交通尚待查询与关联" in transport_quality_blockers(value)


def test_cancellation_is_checked_during_allocation():
    def cancel():
        raise RuntimeError("cancel")
    with pytest.raises(RuntimeError, match="cancel"):
        allocate_by_workload([SimpleNamespace(stop=0)], 1,
                             [SimpleNamespace(duration_minutes=20)], [60],
                             DayAllocationPolicy.from_requirements({}), 480, cancel)
