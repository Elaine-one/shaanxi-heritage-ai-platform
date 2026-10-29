# -*- coding: utf-8 -*-
"""D-42 返程事实：日期、活动、目标与可信度来自同一份推导。

先红后绿；这些用例直接复现离线审核的两组反例：

- 不同 POI 的市内交通不得把返程日从第 5 天改成第 6 天；
- 多次离开/返回时，日期与 ``return_activity_id`` 必须指向同一旅程段。
"""
from __future__ import annotations

import pytest

from Agent.domain.itinerary.activity_plan import ActivityPlan
from Agent.domain.itinerary.location_disambiguation import city_of
from Agent.domain.itinerary.return_facts import (
    PlaceRegion,
    PlaceScope,
    derive_return_fact,
)
from Agent.domain.plan_artifacts.report_document import ReportContentConflict
from Agent.domain.plan_artifacts.report_operation import CoreRequirement, ReportGoal
from Agent.orchestration.report_delivery import assess_delivery, verify_goal_against_plan


def place(name, place_id=None):
    return {"place_id": place_id or name, "name": name}


def activity(kind="rest", title="休息", **fields):
    return {"activity_id": fields.pop("activity_id", None) or f"a-{title}-{kind}",
            "kind": kind, "title": title, "provenance": {"source": "model"}, **fields}


def transport(activity_id, origin, destination, **fields):
    return activity("transport", f"{origin['name']} → {destination['name']}",
                    activity_id=activity_id, origin=origin, destination=destination,
                    mode="driving", **fields)


def plan(days, *, departure="西安市"):
    return ActivityPlan.from_payload({
        "schema_version": 10, "requested_days": max(index for index, _ in days),
        "departure": place(departure) if departure else None,
        "days": [{"day_index": index, "items": items}
                 for index, items in days],
    })


def scope(cities, *, departure="西安市", fallback="unknown"):
    regions = {name: PlaceRegion(city=city, province="陕西省" if city else "",
                                 source="provider_location",
                                 confidence="verified" if city else "unknown")
               for name, city in cities.items()}
    dep = regions.get(departure)
    return PlaceScope(regions=regions,
                      departure_city=dep.city if dep else None,
                      departure_province=dep.province if dep else "",
                      fallback=fallback)


XIAN = "西安市"
BAOJI = "宝鸡市"
TONGCHUAN = "铜川市"


def _base_cities():
    return {"西安市": XIAN, "宝鸡市": BAOJI, "铜川市": TONGCHUAN}


def _goal(day_index=6, *, kind="return"):
    return ReportGoal(purpose="draft", source_message_id="msg-run-u",
        core_requirements=(CoreRequirement(statement=f"第 {day_index} 天返回西安",
            kind=kind, day_index=day_index),))


class TestCityParsing:
    @pytest.mark.parametrize("region,expected", [
        ("陕西省西安市雁塔区", XIAN),
        ("陕西省宝鸡市凤翔区", BAOJI),
        ("宝鸡市", BAOJI),
        ("宝鸡市凤翔区", BAOJI),
        ("北京市朝阳区", "北京市"),
        ("新疆维吾尔自治区乌鲁木齐市天山区", "乌鲁木齐市"),
        ("陕西省", None),
        ("", None),
    ])
    def test_city_identity_is_parsed_from_provider_admin_region(self, region, expected):
        assert city_of(region) == expected


class TestDifferentPoiIntraCity:
    """反例 A：第 5 天回城，第 6 天不同 POI 的市内往返。"""

    def test_city_poi_round_trip_does_not_move_return_day(self):
        hotel = place("西安市内酒店", "poi-hotel-1")
        return_trip = transport("t-home", place("西安市"), hotel)
        home_again = transport("t-home-2", hotel, place("西安市"))
        value = plan([
            (1, [transport("t-out", place("西安市"), place("宝鸡市"))]),
            (5, [transport("t-return", place("宝鸡市"), place("西安市"))]),
            (6, [return_trip, home_again]),
        ])
        cities = {**_base_cities(), "西安市内酒店": XIAN}
        fact = derive_return_fact(value, scope(cities))
        assert fact.status == "known"
        assert fact.day_index == 5
        assert fact.activity_id == "t-return"
        assert [(row["leave_day"], row["return_day"]) for row in fact.segments] == [(1, 5)]
        assert fact.basis == "verified_city"

    def test_day_can_end_at_same_city_hotel_without_becoming_a_new_departure(self):
        hotel = place("西安市内酒店", "poi-hotel-1")
        value = plan([
            (1, [transport("t-out", place("西安市"), place("宝鸡市"))]),
            (5, [transport("t-return", place("宝鸡市"), place("西安市"))]),
            (6, [transport("t-hotel", place("西安市"), hotel),
                 activity("rest", "入住休息", place=hotel)]),
        ])
        cities = {**_base_cities(), "西安市内酒店": XIAN}
        fact = derive_return_fact(value, scope(cities))
        assert fact.status == "known"
        assert fact.day_index == 5
        assert fact.activity_id == "t-return"
        assert fact.open_since is None

    def test_unknown_hotel_region_is_not_treated_as_same_or_different_city(self):
        hotel = place("西安市内酒店", "poi-hotel-1")
        value = plan([
            (1, [transport("t-out", place("西安市"), place("宝鸡市"))]),
            (5, [transport("t-return", place("宝鸡市"), place("西安市"))]),
            (6, [transport("t-hotel", place("西安市"), hotel)]),
        ])
        fact = derive_return_fact(value, scope(_base_cities()))
        assert fact.status == "ambiguous"
        assert fact.day_index == 5  # 已确认的最终返程仍如实保留
        assert [row["day_index"] for row in fact.ambiguous_days] == [6]
        assert fact.basis == "mixed"


class TestMultipleJourneySegments:
    def test_final_return_and_activity_point_to_the_same_segment(self):
        value = plan([
            (1, [transport("t-out-1", place("西安市"), place("宝鸡市"))]),
            (3, [transport("t-return-1", place("宝鸡市"), place("西安市"))]),
            (4, [transport("t-out-2", place("西安市"), place("宝鸡市"))]),
            (5, [transport("t-return-2", place("宝鸡市"), place("西安市"))]),
        ])
        fact = derive_return_fact(value, scope(_base_cities()))
        assert fact.status == "known"
        assert fact.day_index == 5
        assert fact.activity_id == "t-return-2"
        assert [(row["leave_day"], row["return_day"]) for row in fact.segments] == [(1, 3), (4, 5)]

    def test_declared_return_day_error_names_the_final_return_activity(self):
        value = plan([
            (1, [transport("t-out-1", place("西安市"), place("宝鸡市"))]),
            (3, [transport("t-return-1", place("宝鸡市"), place("西安市"))]),
            (4, [transport("t-out-2", place("西安市"), place("宝鸡市"))]),
            (5, [transport("t-return-2", place("宝鸡市"), place("西安市"))]),
        ])
        fact = derive_return_fact(value, scope(_base_cities()))
        with pytest.raises(ReportContentConflict) as error:
            verify_goal_against_plan(value, _goal(6), return_fact=fact)
        details = error.value.details
        assert details["return_day"] == 5
        assert details["required_day"] == 6
        assert details["return_activity_id"] == "t-return-2"
        assert details["return_status"] == "known"
        assert "t-return-2" in details["next_step"]
        assert "t-return-1" not in details["next_step"]

    def test_declared_day_matching_final_return_passes(self):
        value = plan([
            (1, [transport("t-out", place("西安市"), place("宝鸡市"))]),
            (5, [transport("t-return", place("宝鸡市"), place("西安市"))]),
        ])
        fact = derive_return_fact(value, scope(_base_cities()))
        verify_goal_against_plan(value, _goal(5), return_fact=fact)

    def test_leaving_again_after_return_updates_the_final_return(self):
        value = plan([
            (1, [transport("t-out", place("西安市"), place("宝鸡市"))]),
            (5, [transport("t-return", place("宝鸡市"), place("西安市"))]),
            (7, [transport("t-out-2", place("西安市"), place("铜川市"))]),
            (9, [transport("t-return-2", place("铜川市"), place("西安市"))]),
        ])
        fact = derive_return_fact(value, scope(_base_cities()))
        assert fact.day_index == 9
        assert fact.activity_id == "t-return-2"


class TestAmbiguityAndUnknown:
    def test_unknown_departure_city_cannot_confirm_return(self):
        value = plan([
            (1, [transport("t-out", place("西安市"), place("宝鸡市"))]),
            (5, [transport("t-return", place("宝鸡市"), place("西安市"))]),
        ])
        fact = derive_return_fact(value, scope({"宝鸡市": BAOJI}, departure="西安市"))
        assert fact.status == "ambiguous"
        assert fact.basis == "unverified"
        with pytest.raises(ReportContentConflict) as error:
            verify_goal_against_plan(value, _goal(5), return_fact=fact)
        assert error.value.details["return_status"] == "ambiguous"
        assert error.value.details["field"] == "activity_facts.return_day"
        assert "lookup_travel_location" in error.value.details["next_step"]

    def test_same_name_in_different_regions_is_not_same_city(self):
        value = plan([
            (1, [transport("t-out", place("西安市"), place("西安区", "poi-xian-district"))]),
            (2, [transport("t-return", place("西安区", "poi-xian-district"), place("西安市"))]),
        ])
        ambiguous_region = PlaceRegion(
            city=None, source="provider_location", confidence="ambiguous",
            city_candidates=("黑龙江省牡丹江市", XIAN))
        fact = derive_return_fact(value, PlaceScope(
            regions={"西安市": PlaceRegion(city=XIAN, province="陕西省",
                                           source="provider_location",
                                           confidence="verified"),
                     "西安区": ambiguous_region},
            departure_city=XIAN, departure_province="陕西省", fallback="unknown"))
        assert fact.status != "known"
        assert fact.day_index is None

    def test_structural_fallback_is_explicitly_marked(self):
        value = plan([
            (1, [transport("t-out", place("西安市"), place("宝鸡市"))]),
            (5, [transport("t-return", place("宝鸡市"), place("西安市"))]),
        ])
        fact = derive_return_fact(value, PlaceScope.structural())
        assert fact.status == "known"
        assert fact.day_index == 5
        assert fact.basis == "structural_identity"


class TestTripShapes:
    def test_same_day_round_trip_is_the_return_of_that_day(self):
        value = plan([
            (1, [transport("t-out", place("西安市"), place("宝鸡市")),
                 transport("t-return", place("宝鸡市"), place("西安市"))]),
        ])
        fact = derive_return_fact(value, scope(_base_cities()))
        assert fact.status == "known"
        assert fact.day_index == 1
        assert fact.activity_id == "t-return"
        assert fact.segments[0]["leave_day"] == 1

    def test_one_way_trip_is_unclosed_not_a_return(self):
        value = plan([
            (1, [transport("t-out", place("西安市"), place("宝鸡市"))]),
            (2, [activity("rest", "住宿", place=place("宝鸡市"))]),
        ])
        fact = derive_return_fact(value, scope(_base_cities()))
        assert fact.status == "unclosed"
        assert fact.day_index is None
        assert fact.open_since == 1

    def test_missing_return_transport_is_not_invented(self):
        value = plan([
            (1, [transport("t-out", place("西安市"), place("宝鸡市"))]),
        ])
        fact = derive_return_fact(value, scope(_base_cities()))
        with pytest.raises(ReportContentConflict) as error:
            verify_goal_against_plan(value, _goal(1), return_fact=fact)
        assert error.value.details["return_status"] == "unclosed"
        assert "尚未" in str(error.value) or "未" in str(error.value)

    def test_plan_without_departure_cannot_verify_return(self):
        value = plan([
            (1, [activity("rest", "休息")]),
        ], departure=None)
        fact = derive_return_fact(value)
        assert fact.status == "not_required"
        with pytest.raises(ReportContentConflict) as error:
            verify_goal_against_plan(value, _goal(1), return_fact=fact)
        assert error.value.details["return_status"] == "not_required"
        assert error.value.details["field"] == "activity_facts.return_day"


class TestConsumersShareOneFact:
    def test_assessment_uses_the_same_fact_as_verification(self):
        value = plan([
            (1, [transport("t-out", place("西安市"), place("宝鸡市"))]),
            (2, [activity("rest", "停留", activity_id="rest-2", place=place("宝鸡市"))]),
            (3, [activity("rest", "停留", activity_id="rest-3", place=place("宝鸡市"))]),
            (4, [activity("rest", "停留", activity_id="rest-4", place=place("宝鸡市"))]),
            (5, [transport("t-return", place("宝鸡市"), place("西安市"))]),
        ])
        fact = derive_return_fact(value, scope(_base_cities()))
        from Agent.domain.plan_artifacts.report_document import ReportNotes, RequirementBinding
        notes = ReportNotes(title="攻略", requirement_bindings=(
            RequirementBinding(core_index=0, activity_ids=("t-return",)),))
        assert assess_delivery(value, _goal(5), notes, {},
                               return_fact=fact) == "complete"
        with pytest.raises(ReportContentConflict):
            assess_delivery(value, _goal(6), notes, {}, return_fact=fact)

    def test_ambiguous_fact_caps_assessment_even_if_day_matches(self):
        value = plan([
            (1, [transport("t-out", place("西安市"), place("宝鸡市"))]),
            (5, [transport("t-return", place("宝鸡市"), place("西安市"))]),
            (6, [transport("t-unknown", place("西安市"), place("未知酒店"))]),
        ])
        fact = derive_return_fact(value, scope(_base_cities()))
        from Agent.domain.plan_artifacts.report_document import ReportNotes
        with pytest.raises(ReportContentConflict) as error:
            assess_delivery(value, _goal(5), ReportNotes(title="攻略"), {},
                            return_fact=fact)
        assert error.value.details["return_status"] == "ambiguous"


class TestPlaceSparseDays:
    """真实工作稿常有「只写了标题/建议」的活动：它们不携带位置事实。

    旧实现把这类活动当作「位置未知」，抹掉已核实的日终城市，让返程日退化成
    ambiguous，报告因此被 compose 拒绝（真实尝试连续两次 0 保存）。
    """

    def test_placeless_tail_keeps_the_known_day_end(self):
        value = plan([
            (1, [transport("t-out", place("西安市"), place("宝鸡市")),
                 activity("dining", "宝鸡市区午餐"),
                 activity("poi", "宝鸡市区入住与休整"),
                 activity("optional", "市区自由漫游")]),
            (6, [transport("t-return", place("宝鸡市"), place("西安市")),
                 activity("dining", "西安午餐"),
                 activity("lodging", "入住西安市内酒店"),
                 activity("poi", "返城后的市内移动")]),
        ])
        fact = derive_return_fact(value, scope(_base_cities()))
        assert fact.status == "known"
        assert (fact.day_index, fact.basis) == (6, "verified_city")
        assert fact.activity_id == "t-return"
        assert fact.ambiguous_days == () and fact.unverified_days == ()

    def test_placeless_activity_does_not_create_a_false_away_day(self):
        value = plan([
            (1, [activity("dining", "西安市内午餐"), activity("poi", "西安市内散步")]),
            (2, [activity("dining", "西安早餐")]),
        ], departure="西安市")
        fact = derive_return_fact(value, scope(_base_cities()))
        # 全程都在出发城市：没有任何地点变更，也不该因「没写地点」变成歧义。
        assert fact.status in {"absent", "not_required"}
        assert fact.ambiguous_days == ()

    def test_unknown_place_name_is_still_unknown(self):
        value = plan([
            (1, [transport("t-out", place("西安市"), place("宝鸡市"))]),
            (2, [transport("t-move", place("宝鸡市"), place("某古镇")),
                 activity("poi", "某个没核实的地点", place=place("某古镇"))]),
        ])
        fact = derive_return_fact(value, scope(_base_cities()))
        # 真写了地点但归属无法核实：仍然如实记未知，不因为宽容空地点而放行。
        assert any(row["day_index"] == 2 for row in fact.unverified_days)
