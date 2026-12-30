""" independent time/position oracles, including the actual audit failures."""
from concurrent.futures import ThreadPoolExecutor
from uuid import uuid4

import pytest
from pydantic import ValidationError

from Agent.core.contracts import RevisionStatus
from Agent.domain.itinerary.activity_plan import ActivityPlan
from Agent.domain.plan_artifacts.plan import InMemoryPlanRepository, PlanRevision
from Agent.runtime import HarnessRuntimeError


def place(name):
    # 与 Place 序列化形状一致（opening_hours 缺省空串，P1 时段核对字段）
    return {"place_id": name, "name": name, "opening_hours": ""}


def activity(kind="rest", title="休息", **fields):
    return dict(activity_id=str(uuid4()), kind=kind, title=title,
                provenance={"source": "model"}, **fields)


def transport(origin, destination, **fields):
    fields.setdefault("mode", "driving")
    return activity("transport", "移动", origin=place(origin), destination=place(destination), **fields)


def parse(days, **fields):
    return ActivityPlan.from_payload(dict(schema_version=10, days=days, **fields))


def test_seventh_day_rest_does_not_move_sixth_day_return():
    plan = parse([
        dict(day_index=1, items=[transport("甲城", "乙城"), activity("lodging", place=place("乙城"))]),
        dict(day_index=2, items=[transport("乙城", "丙城")]),
        dict(day_index=6, items=[transport("丙城", "甲城")]),
        dict(day_index=7, items=[activity()]),
    ], departure=place("甲城"), requested_days=7, round_trip_required=True)
    assert plan.return_day == 6
    assert plan.position_chain()[-1]["start"] == place("甲城")
    assert not any(x.code == "return_missing" for x in plan.findings())
    assert set(plan.to_payload()) == {"schema_version", "requirements_version", "departure", "departure_date", "requested_days", "round_trip_required", "days"}
    assert not {"stops", "blocks", "legs", "return_journey"} & plan.to_payload().keys()


def test_return_without_explicit_transport_is_not_known():
    plan = parse([
        dict(day_index=1, items=[transport("甲城", "乙城")]),
        dict(day_index=2, items=[activity("poi", "回到甲城参观", place=place("甲城"))]),
    ], departure=place("甲城"), requested_days=2, round_trip_required=True)
    fact = plan.return_fact()
    assert fact.status == "unclosed"
    assert fact.reason == "return_activity_missing"
    assert any(x.code == "return_missing" for x in plan.findings())


def test_trip_unclosed_with_return_attempt_is_unverified_not_missing():
    """已有返程铁路但终点城市归属未核实：不再误报“尚未安排返程”。"""
    from Agent.domain.itinerary.return_facts import PlaceScope, derive_return_fact
    plan = parse([
        dict(day_index=1, items=[transport("西安", "延安站", mode="rail")]),
        dict(day_index=2, items=[
            activity("poi", "延安市区游览", place=place("延安市区")),
            transport("延安站", "西安北站", mode="rail"),
        ]),
    ], departure=place("西安"), requested_days=2, round_trip_required=True)
    fact = derive_return_fact(plan, PlaceScope.structural(departure_city="西安"))
    assert fact.status == "unclosed" and fact.reason == "trip_unclosed"
    findings = plan.findings(return_fact=fact)
    missing = [f for f in findings if f.code == "return_missing"]
    assert not missing
    unverified = next(f for f in findings if f.code == "return_unverified")
    assert "返程交通已安排" in unverified.message
    assert "西安北站" in unverified.message
    assert "归属尚未核实" in unverified.message
    assert "尚未安排返回出发地的明确交通" not in unverified.message


def test_structural_fallback_destination_station_is_return_unverified():
    """验收现场：departure=西安市、终点=西安北站、无归属记录（structural）。"""
    from Agent.domain.itinerary.return_facts import PlaceScope, derive_return_fact
    plan = parse([
        dict(day_index=1, items=[transport("西安市", "延安站", mode="rail")]),
        dict(day_index=2, items=[transport("延安站", "西安北站", mode="rail")]),
    ], departure=place("西安市"), requested_days=2, round_trip_required=True)
    fact = derive_return_fact(plan, PlaceScope.structural(departure_city="西安市"))
    assert fact.status == "unclosed" and fact.reason == "trip_unclosed"
    messages = [f.message for f in plan.findings(return_fact=fact)]
    assert not any("尚未安排返回出发地的明确交通" in m for m in messages)
    assert any(f.code == "return_unverified" and "西安北站" in f.message
               for f in plan.findings(return_fact=fact))


def test_same_name_return_with_unresolved_place_identity_is_not_missing():
    outward = transport("钟楼", "博物馆")
    back = transport("博物馆", "钟楼")
    outward["origin"]["place_id"] = back["destination"]["place_id"] = "poi-clock"
    plan = parse([dict(day_index=1, items=[outward, back])], departure=place("钟楼"),
                 requested_days=1, round_trip_required=True)
    assert plan.return_fact().status == "unclosed"
    codes = {finding.code for finding in plan.findings()}
    assert "return_unverified" in codes and "return_missing" not in codes


def test_truly_missing_return_keeps_return_missing_wording():
    plan = parse([
        dict(day_index=1, items=[transport("西安", "延安站")]),
        dict(day_index=2, items=[activity("rest", "住宿延安", place=place("延安市区"))]),
    ], departure=place("西安"), requested_days=2, round_trip_required=True)
    fact = plan.return_fact()
    assert fact.status == "unclosed" and fact.reason == "trip_unclosed"
    missing = next(f for f in plan.findings(return_fact=fact)
                   if f.code == "return_missing")
    assert "尚未安排返回出发地的明确交通" in missing.message


def test_departure_station_transfer_mid_trip_is_not_a_return_attempt():
    """出发城市站内换乘后继续去异地结束，不能误报“返程已安排”。

    反例：西安市区→西安北站→汉中，最后停在汉中；最后一段交通目的地
    不是出发城市，必须报 return_missing，而不是 return_unverified。
    """
    from Agent.domain.itinerary.return_facts import PlaceScope, derive_return_fact
    plan = parse([
        dict(day_index=1, items=[
            transport("西安市区", "西安北站", mode="rail"),
            transport("西安北站", "汉中", mode="rail"),
            activity("poi", "汉中市区游览", place=place("汉中市区")),
        ]),
        dict(day_index=2, items=[
            activity("rest", "住宿汉中", place=place("汉中市区")),
        ]),
    ], departure=place("西安"), requested_days=2, round_trip_required=True)
    fact = derive_return_fact(plan, PlaceScope.structural(departure_city="西安"))
    assert fact.status == "unclosed" and fact.reason == "trip_unclosed"
    findings = plan.findings(return_fact=fact)
    assert any(f.code == "return_missing" for f in findings)
    assert not any(f.code == "return_unverified" for f in findings)


def test_verified_return_endpoint_is_known_without_finding():
    from Agent.domain.itinerary.return_facts import PlaceRegion, PlaceScope, derive_return_fact
    plan = parse([
        dict(day_index=1, items=[transport("西安", "延安站", mode="rail")]),
        dict(day_index=2, items=[transport("延安站", "西安北站", mode="rail")]),
    ], departure=place("西安"), requested_days=2, round_trip_required=True)
    scope = PlaceScope(
        regions={
            "西安": PlaceRegion(city="西安", province="陕西省", confidence="verified"),
            "延安站": PlaceRegion(city="延安", province="陕西省", confidence="verified"),
            "西安北站": PlaceRegion(city="西安", province="陕西省", confidence="verified"),
        },
        departure_city="西安", departure_province="陕西省", fallback="unknown")
    fact = derive_return_fact(plan, scope)
    assert fact.status == "known"
    assert not [f for f in plan.findings(return_fact=fact)
                if f.code in {"return_missing", "return_unverified"}]


def test_free_dining_without_place_is_not_a_place_finding():
    plan = parse([dict(day_index=1, items=[
        activity("dining", "午餐：自由用餐/区域候选"),
        activity("rest", "午后休息"),
    ])], departure=place("甲城"))
    assert not [f for f in plan.findings() if f.code == "place_unknown"]


def test_actionable_findings_count_only_user_actionable_codes():
    # pending_count 口径：时段冲突/缺地点/缺返程计入；路线未测量不计。
    museum = {**place("博物馆"), "opening_hours": "周一至周日 09:00-12:00,15:00-18:00"}
    plan = parse([dict(day_index=1, plan_date="2026-12-14", items=[
        transport("甲城", "乙城"),
        activity("poi", "参观博物馆", place=museum, start_time="13:30", duration_minutes=120),
        activity("poi", "待定参观"),
    ])], departure=place("甲城"))
    codes = [f.code for f in plan.findings()]
    assert "route_unmeasured" in codes
    assert [f.code for f in plan.actionable_findings()] == [
        "opening_hours_conflict", "place_unknown"]


def test_route_87_minutes_then_60_minute_visit_has_one_clock():
    plan = parse([dict(day_index=1, items=[
        transport("甲城", "乙城", start_time="09:30", duration_minutes=87),
        activity("poi", "体验", place=place("乙城"), start_time="10:57", duration_minutes=60),
    ])], departure=place("甲城"))
    assert plan.days[0].items[0].end_time == "10:57"
    assert plan.days[0].items[1].end_time == "11:57"


@pytest.mark.parametrize("items", [
    [transport("甲城", "乙城", start_time="09:30", duration_minutes=87),
     activity("poi", place=place("乙城"), start_time="09:30", duration_minutes=60)],
    [activity("transport")],
    [activity(start_time="23:30", duration_minutes=120)],
    [activity(start_time="24:00")],
    [activity(duration_minutes=True)],
    [activity(start_time="10:00"), activity(start_time="09:00")],
    [transport("乙城", "丙城")],
])
def test_structural_counterexamples_are_rejected(items):
    with pytest.raises(ValidationError):
        parse([dict(day_index=1, items=items)], departure=place("甲城"))


def test_unknown_place_is_not_claimed_as_known_and_rest_carries_known_position():
    plan = parse([dict(day_index=1, items=[activity("poi")]),
                  dict(day_index=2, items=[activity()])], departure=place("甲城"))
    assert plan.position_chain()[0]["end"] is None
    assert plan.position_chain()[1]["start"] is None
    assert plan.findings()[0].code == "place_unknown"


def test_position_rejection_locates_all_gaps_instead_of_serial_guessing():
    """硬冲突只剩**交通起点不符**；POI 换点按隐式移动推进（放宽）。

 各段交通的起点应与上一站衔接，不能为每个地点重复添加从出发城市到达的路段。
 """
    with pytest.raises(ValidationError) as caught:
        parse([dict(day_index=1, items=[transport("错误起点", "乙城"),
            activity("poi", "参观", place=place("博物馆"))]),
            dict(day_index=2, items=[transport("乙城", "甲城")])], departure=place("甲城"))
    error = caught.value.errors(include_input=False)[0]
    details = error["ctx"]["error"].details
    assert details["kind"] == "position_chain_conflict"
    assert details["conflict_count"] == 2
    conflicts = details["conflicts"]
    # (1,1) 起点错误；(2,1) 起点须是隐式移动后的落点「博物馆」
    assert [(item["day_index"], item["position"]) for item in conflicts] == [(1, 1), (2, 1)]
    assert conflicts[0]["expected_place"] == place("甲城")
    assert conflicts[1]["expected_place"] == place("博物馆")


def test_poi_place_changes_become_implicit_moves_not_conflicts():
    plan = parse([dict(day_index=1, items=[
        activity("poi", "甲", place=place("甲馆")),
        activity("poi", "乙", place=place("乙馆")),
    ])], departure=place("甲城"))
    from Agent.domain.itinerary.activity_plan import analyze_position_chain
    conflicts, count, implicit, omitted = analyze_position_chain(plan.days, plan.departure)
    assert count == 0 and conflicts == []
    assert [(row["position"], row["to"]["place_id"]) for row in implicit] == [
        (1, "甲馆"), (2, "乙馆")]
    assert omitted == 0
    # 声明交通但起点不是隐式落点 → 仍硬拒
    with pytest.raises(ValidationError):
        parse([dict(day_index=1, items=[
            activity("poi", "甲", place=place("甲馆")),
            transport("甲城", "乙馆"),
        ])], departure=place("甲城"))


@pytest.mark.parametrize("departure,origin", [
    # 行政区层级不同的写法（区县名 vs 地级市名）：字符串无法证明是同一
    # 落点（行政区包含/同一地点/同城不同地点是不同语义），不得推断同点；
    # 模型按 expected_place 逐字一致地改写即可通过
    ("宝鸡市凤翔区", "宝鸡市"),
    ("宝鸡市", "宝鸡市凤翔区"),
    # 站点与其分支/区域：地点名前缀巧合
    ("西安站", "西安站东区"),
    ("西安站", "西安站北广场"),
    # ID 前缀巧合
    ("poi-1", "poi-10"),
    # 同城不同地点（含"景区"等 POI 通名）：以"区"结尾不构成行政区依据
    ("西安市", "西安市钟楼景区"),
    ("西安市", "西安市钟楼"),
    # 同级不同区县
    ("宝鸡市凤翔区", "宝鸡市陈仓区"),
    # 真不同城市
    ("渭南市华阴市", "宝鸡市"),
])
def test_place_id_writes_must_match_exactly(departure, origin):
    """位置链落点判定只认 place_id 逐字一致。

 此前的行政区包含放行（前缀+行政区后缀结构）仍有边界漏洞：
 "西安站/西安站东区"、"西安市/西安市钟楼景区"都会以"区"结尾误判同点；
 且纯字符串无法区分"凤翔区"（行政区）与"钟楼景区"（POI 通名）——
 没有足够依据时不得推断为同一点，落点链回到逐字一致。
 """
    with pytest.raises(ValidationError):
        parse([dict(day_index=1, items=[transport(origin, "乙城")])],
              departure=place(departure))


def test_real_distinct_cities_are_still_rejected():
    """真不同城市保持硬冲突。"""
    with pytest.raises(ValidationError):
        parse([dict(day_index=1, items=[transport("宝鸡市", "渭南市华阴市")])],
              departure=place("渭南市华阴市"))


@pytest.mark.parametrize("payload", [
    dict(days=[dict(day_index=1, plan_date="2026-12-31"), dict(day_index=2, plan_date="2026-12-31")]),
    dict(days=[dict(day_index=2), dict(day_index=1)]),
    dict(requested_days=1, days=[dict(day_index=2)]),
    dict(departure_date="2026-12-31", days=[dict(day_index=2, plan_date="2027-01-02")]),
])
def test_date_and_day_constraints_have_no_silent_normalization(payload):
    with pytest.raises(ValidationError):
        ActivityPlan.from_payload(dict(schema_version=10, **payload))


def test_working_revisions_are_immutable_cas_without_approval():
    store = InMemoryPlanRepository()
    plan = store.create_plan(str(uuid4()), str(uuid4()), "test-owner")
    first = PlanRevision(revision_id=str(uuid4()), plan_id=plan.plan_id, thread_id=plan.thread_id,
                         payload=parse([dict(day_index=1, items=[activity()])]).to_payload(),
                         status=RevisionStatus.WORKING, created_by_user_id="test-owner")
    store.append_working_revision(first, "test-owner", expected_revision_id=None)

    def append():
        revision = first.model_copy(update={"revision_id": str(uuid4()), "based_on_revision_id": first.revision_id})
        try:
            return store.append_working_revision(revision, "test-owner", expected_revision_id=first.revision_id)
        except HarnessRuntimeError:
            return None

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _: append(), range(2)))
    assert sum(result is not None for result in results) == 1
    assert store.get_revision(first.revision_id, "test-owner") == first
    final = store.get_plan(plan.plan_id, "test-owner")
    assert final.working_revision_id != first.revision_id
    assert final.latest_report_id is None


def test_return_day_is_not_moved_by_intra_city_trips_after_arriving_home():
    """真实 v1 回归：第 5 天已回西安，第 5/6 天市内交通不得把返程日改成第 6 天。"""
    plan = parse([
        dict(day_index=1, items=[transport("甲城", "乙城")]),
        dict(day_index=4, items=[transport("乙城", "甲城")]),
        dict(day_index=5, items=[transport("甲城", "甲城"), activity("rest", place=place("甲城"))]),
        dict(day_index=6, items=[transport("甲城", "甲城")]),
    ], departure=place("甲城"), requested_days=7)
    assert plan.return_day == 4


def test_day_can_end_at_same_city_hotel_without_becoming_a_new_departure():
    """日终同城酒店不构成再次离城：已确认返程日不被后续同城住宿改写。"""
    from Agent.domain.itinerary.return_facts import (
        PlaceRegion, PlaceScope, derive_return_fact,
    )

    def verified(city):
        return PlaceRegion(city=city, province="陕西省",
                           source="provider_location", confidence="verified")

    inbound = transport("宝鸡市", "西安市")
    plan = parse([
        dict(day_index=1, items=[transport("西安市", "宝鸡市")]),
        dict(day_index=5, items=[inbound]),
        dict(day_index=6, items=[
            transport("西安市", "西安市内酒店"),
            activity("rest", "入住休息", place=place("西安市内酒店")),
        ]),
    ], departure=place("西安市"), requested_days=6, round_trip_required=True)
    scope = PlaceScope(
        regions={
            "西安市": verified("西安市"),
            "宝鸡市": verified("宝鸡市"),
            "西安市内酒店": verified("西安市"),
        },
        departure_city="西安市", departure_province="陕西省", fallback="unknown",
    )
    fact = derive_return_fact(plan, scope)
    assert fact.status == "known"
    assert fact.day_index == 5
    assert fact.return_day == 5
    assert fact.activity_id == inbound["activity_id"]
    assert fact.open_since is None
    assert [(row["leave_day"], row["return_day"]) for row in fact.segments] == [(1, 5)]
    assert fact.ambiguous_days == ()


def test_unknown_hotel_region_is_not_treated_as_same_or_different_city():
    """酒店区域未知：不得判成同城或跨城，保留已确认返程但整体 ambiguous。"""
    from Agent.domain.itinerary.return_facts import (
        PlaceRegion, PlaceScope, derive_return_fact,
    )

    def verified(city):
        return PlaceRegion(city=city, province="陕西省",
                           source="provider_location", confidence="verified")

    inbound = transport("宝鸡市", "西安市")
    plan = parse([
        dict(day_index=1, items=[transport("西安市", "宝鸡市")]),
        dict(day_index=5, items=[inbound]),
        dict(day_index=6, items=[transport("西安市", "西安市内酒店")]),
    ], departure=place("西安市"), requested_days=6, round_trip_required=True)
    scope = PlaceScope(
        regions={
            "西安市": verified("西安市"),
            "宝鸡市": verified("宝鸡市"),
        },
        departure_city="西安市", departure_province="陕西省", fallback="unknown",
    )
    fact = derive_return_fact(plan, scope)
    assert fact.status == "ambiguous"
    assert fact.reason == "return_place_unknown"
    assert fact.day_index == 5  # 已确认的最终返程仍如实保留
    assert fact.activity_id == inbound["activity_id"]
    assert [row["day_index"] for row in fact.ambiguous_days] == [6]
    assert fact.ambiguous_days[0]["place"] == "西安市内酒店"
    assert fact.ambiguous_days[0]["reason"] == "place_region_unknown"
    assert fact.basis == "mixed"


def test_return_day_updates_when_traveler_leaves_again():
    plan = parse([
        dict(day_index=1, items=[transport("甲城", "乙城")]),
        dict(day_index=3, items=[transport("乙城", "甲城")]),
        dict(day_index=4, items=[transport("甲城", "乙城")]),
        dict(day_index=6, items=[transport("乙城", "甲城"), transport("甲城", "甲城")]),
    ], departure=place("甲城"), requested_days=7)
    assert plan.return_day == 6


def test_out_of_order_time_error_names_previous_activity_and_start():
    with pytest.raises(ValidationError) as error:
        parse([dict(day_index=1, items=[
            activity("poi", "上午活动", place=place("甲城"), start_time="09:30", duration_minutes=60),
            activity("rest", "后面的休息", place=place("甲城"), start_time="09:00"),
        ])], departure=place("甲城"))
    message = str(error.value)
    assert "09:00" in message and "09:30" in message and "上午活动" in message


def test_lodging_area_without_place_and_nights_span_cover_expected_nights():
    from Agent.domain.itinerary.activity_plan import lodging_coverage
    plan = parse([
        {"day_index": 1, "items": [activity(
            "lodging", title="住宿区域待定", lodging_arrangement="area", nights=2)]},
        {"day_index": 3, "items": [transport("西安", "西安")]},
    ], requested_days=3, round_trip_required=True, departure=place("西安"))
    cov = lodging_coverage(plan, 2)
    assert cov["expected_nights"] == 2
    assert cov["area_nights"] == 2
    assert cov["unresolved_nights"] == 0
    assert cov["status"] == "confirmed"
    assert cov["stays"][0]["nights"] == 2


def test_lodging_night_span_anchor_wins_and_overlap_is_reported():
    from Agent.domain.itinerary.activity_plan import lodging_coverage
    first = activity("lodging", title="区域两晚", lodging_arrangement="area", nights=2)
    second = activity("lodging", title="第二晚酒店", lodging_arrangement="hotel",
                      place=place("西安"))
    plan = parse([
        {"day_index": 1, "items": [first]},
        {"day_index": 2, "items": [second]},
        {"day_index": 3, "items": [transport("西安", "西安")]},
    ], requested_days=3, round_trip_required=True, departure=place("西安"))
    cov = lodging_coverage(plan, 2)
    # 第二晚有当晚锚定的酒店，不能被前一日 nights=2 跨夜条目静默覆盖。
    assert cov["area_nights"] == 1
    assert cov["hotel_nights"] == 1
    assert cov["overlap_nights"] == 1
    assert cov["overlaps"][0]["night"] == 2
    assert cov["overlaps"][0]["chosen_activity_id"] == second["activity_id"]
    assert cov["stays"][0]["status"] == "area"
    assert cov["stays"][1]["status"] == "hotel"


def test_lodging_hotel_without_place_remains_unplaced_and_nights_only_for_lodging():
    from Agent.domain.itinerary.activity_plan import lodging_coverage
    plan = parse([{"day_index": 1, "items": [activity(
        "lodging", title="酒店待定", lodging_arrangement="hotel")]}],
        requested_days=2, round_trip_required=False, departure=place("西安"))
    cov = lodging_coverage(plan, 1)
    assert cov["unplaced_nights"] == 1
    with pytest.raises(ValidationError):
        parse([{"day_index": 1, "items": [activity("rest", title="休息", nights=2)]}])


@pytest.mark.parametrize("left,right,expected", [
    # 同一地点的不同行政区写法（真实冲突案例）
    ("西安", "西安市", "same"),
    ("西安市雁塔区", "陕西省西安市雁塔区", "same"),
    ("宝鸡市陇县", "陕西省宝鸡市陇县", "same"),
    ("西安市", "陕西省西安市", "same"),
    ("咸阳市", "咸阳", "same"),
    # 行政区前缀 + 自然名（匹配过严的回归案例）
    ("陕西省西安市碑林区城墙", "西安城墙", "same"),
    ("陕西省渭南市韩城市韩城古城", "韩城古城", "same"),
    # 上下级范围：城市 ⊃ 区县/POI，省 ⊃ 市
    ("陕西省西安市雁塔区", "西安", "contains"),
    ("宝鸡市", "宝鸡青铜器博物院", "contains"),
    # 省名与市名之间没有显式行政归属：不猜测（由 provider 行政区证据判定）
    ("陕西省", "西安市", "unknown"),
    # 同名异地的行政区（匹配过宽的回归案例）
    ("北京市朝阳区", "长春市朝阳区", "different"),
    ("兰州市城关区", "拉萨市城关区", "different"),
    ("宝鸡市凤翔区", "宝鸡市陈仓区", "different"),
    ("苏州市姑苏区", "苏州市吴中区", "different"),
    # 分支/站点限定词
    ("陕西历史博物馆", "陕西历史博物馆(秦汉馆)", "different"),
    ("南京博物院", "南京博物院民国馆", "different"),
    ("大雁塔南广场", "大雁塔北广场", "different"),
    ("西安", "西安北站", "different"),
    # 名称修饰（括号内只是行政/方位修饰）不是分支
    ("宝鸡民俗博物馆", "宝鸡民俗博物馆（市区）", "same"),
    ("宝鸡市区人民街一带（社火博物馆）", "社火博物馆", "same"),
])
def test_place_relation_classifies_identity_containment_and_conflicts(left, right, expected):
    from Agent.domain.itinerary.place_identity import place_relation
    assert place_relation(left, right) == expected
    assert place_relation(right, left) == expected


def test_route_endpoint_accepts_containment_but_not_province_scope():
    from Agent.domain.itinerary.place_identity import same_route_endpoint
    # 到区县的测量可以用于以城市为端点的活动（返程绑定真实场景）
    assert same_route_endpoint("陕西省西安市雁塔区", "西安") is True
    # 省级范围太粗，不能把「陕西省」的测量安到「西安市」
    assert same_route_endpoint("陕西省", "西安市") is False
    assert same_route_endpoint("陕西省", "陕西省西安市") is False
    assert same_route_endpoint("陕西省", "陕西省西安市雁塔区") is False
    # 分支与同名区县仍拒绝
    assert same_route_endpoint("陕西历史博物馆", "陕西历史博物馆秦汉馆") is False
    assert same_route_endpoint("北京市朝阳区", "长春市朝阳区") is False


def test_position_chain_accepts_admin_equivalent_landing_and_rejects_branch():
    # 西安 → 西安市：同一城市的不同写法不再阻断位置链
    plan = parse([dict(day_index=1, items=[transport("西安市", "宝鸡市")])],
                 departure=place("西安"))
    assert plan.days[0].items[0].origin.name == "西安市"
    # 同名的馆区分支仍是硬冲突
    with pytest.raises(ValidationError):
        parse([dict(day_index=1, items=[transport("陕西历史博物馆秦汉馆", "宝鸡市")])],
              departure=place("陕西历史博物馆"))


def test_position_chain_allows_poi_within_city_but_not_admin_containment():
    # 同城内的具体点（车站）可作为前一落点（城市）的细化
    plan = parse([dict(day_index=1, items=[transport("西安北站", "宝鸡南站")])],
                 departure=place("西安市"))
    assert plan.days[0].items[0].origin.name == "西安北站"
    # 行政区之间的包含不是同一个落点（仍有 30 公里级差异）
    with pytest.raises(ValidationError):
        parse([dict(day_index=1, items=[transport("宝鸡市凤翔区", "陇县")])],
              departure=place("宝鸡市"))


def test_location_disambiguation_never_picks_on_tie_or_zero_score():
    from Agent.domain.itinerary.location_disambiguation import disambiguate_candidates
    from Agent.domain.itinerary.travel_planning import (
        LocationRef, LocationPrecision, LocationSource)
    def ref(name, region):
        return LocationRef(raw_text=name, name=name, admin_region=region,
                           precision=LocationPrecision.REGION,
                           source=LocationSource.PROVIDER)
    # 并列：两个同省同级别的区县 → 不定
    tie = [ref("陕西省西安市雁塔区", "陕西省西安市雁塔区"),
           ref("陕西省西安市碑林区", "陕西省西安市碑林区")]
    assert disambiguate_candidates(tie).resolved is False
    # 全零分：都没有结构化信号 → 不定
    zero = [ref("甲地", "未知地区"), ref("乙地", "未知地区二")]
    assert disambiguate_candidates(zero).resolved is False
    # 唯一可判定：地级市 vs 同名市辖区
    city = [ref("陕西省西安市", "陕西省西安市"),
            ref("黑龙江省牡丹江市西安区", "黑龙江省牡丹江市西安区")]
    decision = disambiguate_candidates(city)
    assert decision.resolved and decision.location.admin_region == "陕西省西安市"


def test_place_scope_semantic_fallback_accepts_city_suffix_variants_both_ways():
    """归属键「西安」与计划写法「西安市」是同一城市；否则已核实的返程会退化成未知。"""
    from Agent.domain.itinerary.activity_plan import Place
    from Agent.domain.itinerary.return_facts import PlaceRegion, PlaceScope

    region = PlaceRegion(city="西安市", province="陕西省", confidence="verified",
                         source="verified_research")
    departure = Place(name="西安", place_id="西安")
    destination = Place(name="西安市", place_id="xian")
    scope = PlaceScope(regions={"西安": region})
    assert scope.membership(destination, departure) == "departure"
    assert scope.confidence_of(destination, departure) == "verified"
    # 反向包含仍不得把城内具体地点误配到城市归属。
    reverse = PlaceScope(regions={"西安市": region})
    assert reverse.region_of(Place(name="西安市内酒店", place_id="hotel")) is None


def test_route_duration_feeds_transfer_buffer_advisory():
    from Agent.domain.itinerary.activity_plan import continuity_findings
    plan = parse([dict(day_index=1, items=[
        transport("甲城", "乙城", start_time="15:45", duration_minutes=None,
                  route_record_id="r1", observation_ids=["r1"]),
        activity("dining", "晚餐", start_time="16:55", duration_minutes=40,
                 place=place("乙城")),
    ])])
    assert not [row for row in continuity_findings(plan)
                if row.code == "transfer_buffer_short"]
    findings = continuity_findings(plan, {"r1": 65})
    buffer = next(row for row in findings if row.code == "transfer_buffer_short")
    assert "仅 5 分钟" in buffer.message


def test_time_note_resolves_delivery_time_gap_without_fabricating_start_time():
    """无具体时刻但已说明建议时段/待核实原因：不算漏填，也不伪造 HH:MM。"""
    plan = parse([dict(day_index=1, items=[
        transport("甲城", "乙城", time_note="建议上午出发，班次以 12306 为准"),
        activity("poi", "博物馆", place=place("乙城"), time_note="建议午后，开放时间待核实"),
    ])])
    assert plan.days[0].items[0].start_time is None
    assert plan.days[0].items[0].time_note
    assert plan.delivery_gaps() == ()
    # 未写 start_time 也没有 time_note 时仍如实计入缺口。
    missing = parse([dict(day_index=1, items=[transport("甲城", "乙城")])])
    assert missing.delivery_gaps()[0]["missing"] == ["start_time"]
