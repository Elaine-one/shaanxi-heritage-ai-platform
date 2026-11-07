"""C71 independent time/position oracles, including the actual audit failures."""
from concurrent.futures import ThreadPoolExecutor
from uuid import uuid4

import pytest
from pydantic import ValidationError

from Agent.core.contracts import RevisionStatus
from Agent.domain.itinerary.activity_plan import ActivityPlan
from Agent.domain.plan_artifacts.plan import InMemoryPlanRepository, PlanRevision
from Agent.runtime import HarnessRuntimeError


def place(name):
    return {"place_id": name, "name": name}


def activity(kind="rest", title="休息", **fields):
    return dict(activity_id=str(uuid4()), kind=kind, title=title,
                provenance={"source": "model"}, **fields)


def transport(origin, destination, **fields):
    return activity("transport", "移动", origin=place(origin), destination=place(destination), mode="driving", **fields)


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
    """硬冲突只剩**交通起点不符**；POI 换点按隐式移动推进（2026-11-01 放宽）。

    真机：要求每个 POI 前补"从城市出发"的交通，一轮 7 处冲突、4 次提交
    失败、工作稿落不了库。证据保证改为：声明的交通起点必须等于前一落点。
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


def test_district_and_prefecture_city_are_the_same_position():
    """行政区上下级是同一落点；其余前缀巧合不放宽（真机 2026-11-07 复核）。

    放宽只认「行政区包含」：短名是长名前缀**且**剩余部分是行政区名
    （以区/县/市/旗等后缀结尾）。地点名前缀巧合（西安站/西安站北广场）、
    ID 前缀巧合（poi-1/poi-10）、同城不同地点（西安市/西安市钟楼）都是
    不同语义，硬冲突保留。
    """
    # 行政区上下级：区县 vs 所属地级市，方向无关
    plan = parse([dict(day_index=1, items=[
        transport("西安市", "宝鸡市凤翔区"),
        activity("lodging", place=place("宝鸡市凤翔区")),
    ]), dict(day_index=2, items=[
        transport("宝鸡市", "渭南市华阴市"),
    ])], departure=place("西安市"))
    from Agent.domain.itinerary.activity_plan import analyze_position_chain
    conflicts, count, _implicit, _omitted = analyze_position_chain(plan.days, plan.departure)
    assert count == 0 and conflicts == []
    plan = parse([dict(day_index=1, items=[
        transport("宝鸡市", "渭南市华阴市"),
    ])], departure=place("宝鸡市凤翔区"))
    conflicts, count, _implicit, _omitted = analyze_position_chain(plan.days, plan.departure)
    assert count == 0 and conflicts == []
    # 省级 → 市级同样是行政区包含
    plan = parse([dict(day_index=1, items=[
        transport("陕西省西安市", "渭南市"),
    ])], departure=place("陕西省"))
    conflicts, count, _implicit, _omitted = analyze_position_chain(plan.days, plan.departure)
    assert count == 0 and conflicts == []


@pytest.mark.parametrize("departure,origin", [
    # 站点与其广场/出入口：地点名前缀巧合，不是行政区
    ("西安站", "西安站北广场"),
    # ID 前缀巧合：剩余部分 "0" 不是行政区名
    ("poi-1", "poi-10"),
    # 同城不同地点：剩余部分 "钟楼" 不是行政区名
    ("西安市", "西安市钟楼"),
    # 同级不同区县：互不为前缀，本就不适用
    ("宝鸡市凤翔区", "宝鸡市陈仓区"),
])
def test_prefix_coincidences_are_not_administrative_containment(departure, origin):
    """非行政区的前缀关系不得放宽位置链硬冲突。"""
    with pytest.raises(ValidationError):
        parse([dict(day_index=1, items=[transport(origin, "乙城")])],
              departure=place(departure))


def test_real_distinct_cities_are_still_rejected():
    """真不同点不受放宽影响。"""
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
    assert final.committed_revision_id is final.candidate_revision_id is final.latest_report_id is None


def test_return_day_is_not_moved_by_intra_city_trips_after_arriving_home():
    """真实 v1 回归：第 5 天已回西安，第 5/6 天市内交通不得把返程日改成第 6 天。"""
    plan = parse([
        dict(day_index=1, items=[transport("甲城", "乙城")]),
        dict(day_index=4, items=[transport("乙城", "甲城")]),
        dict(day_index=5, items=[transport("甲城", "甲城"), activity("rest", place=place("甲城"))]),
        dict(day_index=6, items=[transport("甲城", "甲城")]),
    ], departure=place("甲城"), requested_days=7)
    assert plan.return_day == 4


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
