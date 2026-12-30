"""跨日程、工作稿和报告的交付契约。只使用合成数据与内存替身。"""
from copy import deepcopy
from types import SimpleNamespace

import pytest

from Agent.domain.itinerary.activity_plan import ActivityPlan
from Agent.domain.itinerary.working_plan import delivery_status
from Agent.domain.planning_draft.planning import PlanningRequirements
from Agent.orchestration.report.report_delivery import ReportDeliveryService
from Agent.orchestration.report.report_readiness import predict_report_readiness
from Agent.orchestration.report.simplified_report import assess_report, build_report_days, build_trip_facts
from Agent.runtime import HarnessRuntimeError


def _item(key, kind, **fields):
    return dict(activity_id=key, title=key, kind=kind, provenance={"source": "model"}, **fields)


def _place(name):
    return {"place_id": name, "name": name}


def _trip(*items):
    return {"schema_version": 10, "requested_days": 1,
            "days": [{"day_index": 1, "plan_date": "2026-12-26", "items": list(items)}]}


def _departure(origin="甲北站", mode="rail"):
    return _item("返程", "transport", origin=_place(origin), destination=_place("乙站"),
                 start_time="17:00", mode=mode, duration_minutes=90)


def _draft():
    return SimpleNamespace(version=1, requirements=PlanningRequirements(),
                           manual_preferences=(), favorite_preferences=())


def _check(payload, status, code):
    plan = ActivityPlan.from_payload(payload)
    assert code in {row.code for row in plan.findings()}
    facts = build_trip_facts(payload, [])
    days = build_report_days(payload, [], facts)
    result, details = assess_report(plan, days, facts=facts)
    assert result == status and details["reason"] == code
    assert predict_report_readiness(payload, [])["readiness"] == status
    assert days[0]["items"][-1]["warning"]
    view = delivery_status(_draft(), SimpleNamespace(revision_id="r"), plan)
    assert view["can_generate_report"] and view["report_readiness"] == status
    assert view["issue_counts"]["pending_count"] == int(status == "needs_decision")


def test_flexible_break_does_not_erase_previous_end_or_require_a_fake_clock():
    payload = _trip(_item("站内用餐", "dining", start_time="16:15", duration_minutes=35,
                          place=_place("甲北站")), _item("休息", "rest"), _departure())
    _check(payload, "needs_decision", "transfer_buffer_short")
    assert "start_time" not in payload["days"][0]["items"][1]


@pytest.mark.parametrize("mode", ["rail", "flight"])
def test_city_endpoint_after_flexible_activity_is_not_a_verified_connection(mode):
    payload = _trip(_item("散步", "rest"), _departure("甲市", mode))
    _check(payload, "partial", "departure_access_unverified")


def test_measured_arrival_takes_priority_and_sufficient_wait_is_allowed():
    ride = _item("去车站", "transport", origin=_place("展馆"), destination=_place("甲北站"),
                 mode="driving", start_time="16:00", route_record_id="r", observation_ids=["r"])
    plan = ActivityPlan.from_payload(_trip(ride, _item("候车", "rest"), _departure()))
    assert any(f.code == "transfer_buffer_short" for f in plan.findings(route_durations={"r": 52}))
    assert not any(f.code in {"transfer_buffer_short", "departure_access_unverified"}
                   for f in plan.findings(route_durations={"r": 20}))
    assert not any(f.code == "departure_access_unverified"
                   for f in ActivityPlan.from_payload(_trip(_departure())).findings())


def _connection(start="15:40", wait=True):
    items = [_item("接驳", "transport", origin=_place("工坊"), destination=_place("甲北站"),
                   mode="driving", start_time=start, route_record_id="r", observation_ids=["r"])]
    if wait:
        items.append(_item("候车", "rest", place=_place("甲北站"),
                           start_time="16:12", duration_minutes=43))
    return _trip(*items, _departure())


def test_station_wait_counts_toward_buffer_and_keeps_measured_arrival():
    from Agent.domain.itinerary.activity_plan import departure_findings
    plan = ActivityPlan.from_payload(_connection())
    assert not departure_findings(plan, {"r": 31})
    assert not any(f.code == "transfer_buffer_short" for f in plan.findings(route_durations={"r": 31}))
    assert "仅 24 分钟" in departure_findings(plan, {"r": 56})[0].message
    assert departure_findings(plan)[0].code == "departure_access_unverified"
    late = _connection()
    late["days"][0]["items"][1]["duration_minutes"] = 55
    with pytest.raises(ValueError, match="活动时间重叠"):
        ActivityPlan.from_payload(late)


@pytest.mark.parametrize("start,slack", [("15:40", 19), ("15:59", 0), ("16:11", -12)])
def test_read_and_edit_receipts_show_latest_start_even_when_plan_is_feasible(start, slack):
    from Agent.domain.itinerary.working_plan import working_view
    payload = _connection(start, wait=False)
    plan = ActivityPlan.from_payload(payload)
    draft = _draft()
    draft.draft_id = "d"
    view = working_view(draft, SimpleNamespace(plan_id="p", latest_report_id=None),
                        SimpleNamespace(revision_id="r", payload=payload), plan,
                        report_prediction={"route_durations": {"接驳": 31}})
    window, = view["delivery"]["departure_windows"]
    assert window["latest_leave"] == "15:59" and window["slack_minutes"] == slack
    assert window["latest_arrival"] == "16:30"
    assert window["from"] == "工坊"
    assert window["status"] == ("tight" if slack < 0 else "within_window")


@pytest.mark.parametrize("side", ["origin", "destination"])
def test_region_measurement_never_sets_a_point_deadline(side):
    from Agent.domain.itinerary.activity_plan import departure_windows
    payload = _connection(wait=False)
    items = payload["days"][0]["items"]
    items.insert(0, _item("手作", "poi", place=_place("工坊"), start_time="15:00", duration_minutes=40))
    endpoints = {"origin": {"name": "工坊", "precision": "exact"},
                 "destination": {"name": "甲北站", "precision": "exact"}}
    record = dict(record_id="r", tool_name="lookup_travel_route", provider_verified=True,
                  query={"origin": "工坊", "destination": "甲北站"},
                  result={"result": {"endpoints": endpoints, "duration_minutes": 31,
                                     "capability": {"state": "available", "provider": "amap_route"}}})
    plan = ActivityPlan.from_payload(payload)
    exact = predict_report_readiness(payload, [record])
    w, = departure_windows(plan, exact["route_durations"])
    assert w["latest_leave"] == "15:59" and w["previous_end"] == "15:40"
    assert w["gap_before_transfer_minutes"] == 0
    unverified = predict_report_readiness(payload, [{**record, "provider_verified": False}])
    assert not unverified["route_durations"]
    endpoints[side].pop("precision")
    assert not predict_report_readiness(payload, [record])["route_durations"]
    endpoints[side] = {"name": "甲市", "precision": "region"}
    facts = build_trip_facts(payload, [record])
    assert facts["route"]["unverified"][0]["reason"] == "route_endpoint_too_coarse"
    assert not facts["route"]["rows"]
    prediction = predict_report_readiness(payload, [record])
    w, = departure_windows(plan, prediction["route_durations"])
    assert "latest_leave" not in w and w["status"] == "unverified"
    assert w["previous_end"] == "15:40" and w["previous_activity"] == "手作"


@pytest.mark.asyncio
async def test_route_tool_declines_region_for_poi_before_requesting_distance():
    from Agent.domain.itinerary.travel_planning import LocationPrecision, LocationRef, LocationSource
    from Agent.tools.travel_read_tools import build_travel_read_tools

    class Provider:
        calls = 0

        async def resolve_location(self, text, admin_hint=None):
            return SimpleNamespace(location=LocationRef(
                raw_text=text, name="甲市", admin_region="甲市",
                precision=LocationPrecision.REGION, source=LocationSource.PROVIDER))

        async def get_route(self, *args, **kwargs):
            self.calls += 1
            return {"duration_minutes": 20}

    provider = Provider()
    tools = build_travel_read_tools(SimpleNamespace(geocoding=provider, route=provider))
    lookup = next(t.func for t in tools.tools if t.descriptor.name == "lookup_travel_route")
    result = (await lookup(origin="甲市", destination="甲市美术馆"))["result"]
    assert result["status"] == "needs_clarification" and result["endpoint"] == "destination"
    assert "duration_minutes" not in result and provider.calls == 0
    await lookup(origin="甲市", destination="甲市")
    assert provider.calls == 1


def test_regional_location_cannot_supply_coordinate_alias():
    from Agent.domain.research.usability import place_coordinate_index
    record = {"tool_name": "lookup_travel_location", "query": {"place": "甲市美术馆"},
              "result": {"location": {"name": "甲市", "precision": "region",
                                      "longitude": "110.123", "latitude": "32.456"}}}
    assert "甲市美术馆" not in place_coordinate_index([record])


def test_unmeasured_or_changed_endpoint_cannot_supply_latest_leave():
    from Agent.domain.itinerary.activity_plan import departure_windows
    payload = _connection(wait=False)
    for durations in ({}, {"unrelated": 20}):
        w, = departure_windows(ActivityPlan.from_payload(payload), durations)
        assert "latest_leave" not in w and w["status"] == "unverified"
    payload["days"][0]["items"].insert(1, _item(
        "用餐", "dining", place=_place("甲北站"), start_time="16:30", duration_minutes=20))
    w, = departure_windows(ActivityPlan.from_payload(payload), {"r": 31})
    assert "latest_leave" not in w and w["status"] == "tight"


def test_changed_stop_and_unmeasured_clock_do_not_authorize_a_recommendation():
    from Agent.domain.itinerary.activity_plan import departure_windows
    payload = _connection(wait=False)
    ride, train = payload["days"][0]["items"]
    ride["duration_minutes"] = 30
    w, = departure_windows(ActivityPlan.from_payload(payload))
    assert w["status"] == "unverified" and "latest_leave" not in w
    ride["destination"] = train["origin"] = _place("甲市")
    w, = departure_windows(ActivityPlan.from_payload(payload), {"r": 31})
    assert w["status"] == "unverified" and "latest_leave" not in w


_TEXT = """## 总览
沿江慢行。

### 第 1 天
看展。看展。

**第二段**与[链接](https://example.org/)。

## 预算
预留交通费。
"""


def _service(**options):
    plan = _trip(_item("参观", "poi", place=_place("展馆"), start_time="09:00", duration_minutes=60))
    op = dict(operation_id="one", thread_id="t", owner_user_id="u", plan_id="p", status="open",
              source_revision_id="r", requirements_version=1, run_id="run", execution_token="token",
              goal_state="formed", goal={"purpose": "draft", "source_message_id": "m"},
              created_at="2026-12-20T00:00:00+00:00", expected_latest_report_id=None)
    writes = []
    def publish(**values):
        writes.append(values)
        return {"status": "saved"}
    persistence = SimpleNamespace(
        report_store=SimpleNamespace(get=lambda key, actor: op, publish=publish),
        planning_store=SimpleNamespace(),
        plan_store=SimpleNamespace(get_revision=lambda key, actor: SimpleNamespace(payload=plan)),
        artifact_store=SimpleNamespace())
    service = ReportDeliveryService(persistence)
    service._project_saved = lambda result: None
    service.result = lambda result: {"saved": True}
    def save(**params):
        return service.save_simplified(operation_id=op["operation_id"], actor="u", thread_id="t",
            run_id="run", execution_token="token", is_cancelled=lambda: False, **params)
    save(title="江畔", content=_TEXT, **options)
    first = writes[0]
    base = SimpleNamespace(artifact_id="a", plan_id="p", thread_id="t", owner_user_id="u",
        revision_id="r", request_parameters=deepcopy(first["request_parameters"]),
        metadata={**first["metadata"], "requirements_version": 1})
    op.update(expected_latest_report_id="a", operation_id="two")
    persistence.artifact_store.get = lambda key, actor: base
    return service, op, base, save, writes


def test_full_regeneration_and_title_edit_share_a_revision_without_mutating_the_base():
    from Agent.orchestration.report.report_task_policy import ReportTaskPolicy

    service, op, base, save, writes = _service()
    service.operations.latest_for_run = lambda *args: op
    op.update(assessment=None, reason_code=None, updated_at=op["created_at"],
              result_artifact_id=None)
    policy = ReportTaskPolicy(service)
    task = policy.current(run_id="run", thread_id="t", actor_user_id="u")
    assert "不提交全文" not in task.pending_instruction
    assert "保存完整攻略" in task.finalization_instruction
    old = deepcopy(base.request_parameters)
    assert save(title="再游江畔", content=_TEXT.replace("沿江慢行。", "走访展馆。"))["saved"]
    assert base.request_parameters == old
    regenerated = writes[-1]
    assert regenerated["request_parameters"]["commentary"]["overview"] == "走访展馆。"
    base.artifact_id = "b"
    base.request_parameters = deepcopy(regenerated["request_parameters"])
    base.metadata = {**regenerated["metadata"], "requirements_version": 1}
    op.update(operation_id="three", expected_latest_report_id="b")
    op["goal"]["edit_sections"] = ["title"]
    task = policy.current(run_id="run", thread_id="t", actor_user_id="u")
    assert "不传 content" in task.pending_instruction
    assert save(title="江畔一日")["saved"]
    assert writes[-1]["request_parameters"] == regenerated["request_parameters"]
    assert [w["metadata"]["title"] for w in writes] == ["江畔", "再游江畔", "江畔一日"]


def test_budget_edit_recalculates_costs_and_preserves_other_sections():
    import json
    from Agent.core.contracts.immutable import freeze_immutable_value, unfreeze_json

    rows = [{"item": "车费", "quantity": 3, "low": 10, "high": 15},
            {"item": "票", "quantity": 2, "low": 12}]
    service, op, base, save, writes = _service(expenses=rows)
    original = deepcopy(base.request_parameters)
    base.request_parameters = freeze_immutable_value(base.request_parameters)
    assert "合计 54–69 元" in writes[0]["content"]
    assert original["commentary"]["budget"] == "预留交通费。"
    op["goal"]["edit_sections"] = ["budget"]
    op.update(assessment=None, result_artifact_id=None, reason_code=None, updated_at=op["created_at"])
    view = service._operation_view(op, base=base)
    assert json.loads(json.dumps(view["expenses"])) == rows
    updated = [rows[0], dict(rows[1], low=16)]
    save(expenses=updated)
    assert writes[-1]["request_parameters"] == {**original, "expenses": updated}
    assert "合计 62–77 元" in writes[-1]["content"] and "54–69" not in writes[-1]["content"]
    assert "预留交通费" in writes[-1]["content"]
    save(expenses=[])
    assert "估算合计" not in writes[-1]["content"]
    op["goal"]["edit_sections"] = ["title"]
    save(title="江畔一日")
    assert json.loads(json.dumps(writes[-1]["request_parameters"])) == original
    assert "合计 54–69 元" in writes[-1]["content"]
    with pytest.raises(HarnessRuntimeError):
        save(title="江畔一日", expenses=updated)
    assert len(writes) == 4 and unfreeze_json(base.request_parameters) == original


def test_patch_keeps_unselected_sections_exact_and_old_version_immutable():
    service, op, base, save, writes = _service()
    op["goal"]["edit_sections"] = ["title", "overview"]
    original = deepcopy(base.request_parameters)
    result = save(title="沿江散记", edits=[{"section": "overview", "text": "午后留白。"}])
    assert result["saved"] and writes[-1]["metadata"]["title"] == "沿江散记"
    sections = writes[-1]["request_parameters"]["commentary"]
    assert sections["overview"] == "沿江慢行。\n\n午后留白。"
    assert sections["day:1"] == original["commentary"]["day:1"]
    assert sections["budget"] == original["commentary"]["budget"]
    assert base.request_parameters == original
    assert "午后留白" not in writes[0]["content"] and "午后留白" in writes[1]["content"]


def test_title_only_and_exact_text_replacement_do_not_need_a_full_rewrite():
    _, op, base, save, writes = _service()
    op["goal"]["edit_sections"] = ["title"]
    save(title="河畔一日")
    assert writes[-1]["request_parameters"] == base.request_parameters
    op["goal"]["edit_sections"] = ["day:1"]
    save(edits=[{"section": "day:1", "find": "第二段", "text": "看点"}])
    assert writes[-1]["metadata"]["title"] == "江畔"
    assert writes[-1]["request_parameters"]["commentary"]["day:1"] == (
        base.request_parameters["commentary"]["day:1"].replace("第二段", "看点"))


@pytest.mark.parametrize("case", ["wrong_thread", "wrong_revision", "old_requirements", "legacy",
                                  "ambiguous", "missing", "outside", "full", "unscoped"])
def test_unsafe_patch_never_publishes(case):
    _, op, base, save, writes = _service()
    op["goal"]["edit_sections"] = ["day:1"]
    params = {"edits": [{"section": "day:1", "find": "第二段", "text": "补充"}]}
    if case == "wrong_thread":
        base.thread_id = "another"
    elif case == "wrong_revision":
        base.revision_id = "old"
    elif case == "old_requirements":
        base.metadata["requirements_version"] = 0
    elif case == "legacy":
        base.request_parameters = {}
    elif case in {"ambiguous", "missing"}:
        params["edits"][0]["find"] = "看展" if case == "ambiguous" else "不存在"
    elif case == "outside":
        params["edits"][0]["section"] = "budget"
    elif case == "full":
        params = {"title": "全改", "content": _TEXT}
    elif case == "unscoped":
        op["goal"].pop("edit_sections")
    with pytest.raises(HarnessRuntimeError):
        save(**params)
    assert len(writes) == 1


def test_scoped_edit_rejects_unrelated_publishing_operation():
    service, op, base, _, writes = _service()
    base.metadata["operation_id"] = "one"
    op.update(operation_id="one", status="saved", result_artifact_id="other",
              goal={"core_requirements": []})
    with pytest.raises(HarnessRuntimeError, match="核心要求"):
        service._edit_requirements(base, "u")
    assert len(writes) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("pending", [False, True])
async def test_scoped_tool_round_trip_with_frozen_inputs_and_retry(monkeypatch, pending):
    from Agent.core.contracts.immutable import freeze_immutable_value
    from Agent.orchestration.report.report_task_policy import ReportTaskPolicy
    from Agent.tools.report_preparation import build_report_task_tool, build_simplified_report_tool

    service, op, base, _, writes = _service()
    base.request_parameters = freeze_immutable_value(base.request_parameters)
    base.metadata["style"] = "travel-magazine"
    base.metadata["operation_id"] = "one"
    original = [{"kind": "visit", "statement": "去展馆", "day_index": 1},
                {"kind": "other", "statement": "与朋友会面"}]
    previous = {**op, "status": "saved", "result_artifact_id": "a", "operation_id": "one",
                "goal": {**op["goal"], "core_requirements": original}}
    service.operations.get = lambda key, actor: previous if key == "one" else op
    op.update(assessment=None, reason_code=None, updated_at=op["created_at"], result_artifact_id=None)
    plan = ActivityPlan.from_payload(service.persistence.plan_store.get_revision("r", "u").payload)
    monkeypatch.setattr("Agent.orchestration.report.report_delivery.working_snapshot", lambda *args: (
        _draft(), SimpleNamespace(plan_id="p", latest_report_id="a"),
        SimpleNamespace(revision_id="r"), plan))
    service.operations.find_request = lambda *args: None
    service.operations.find_open_for_run = lambda *args: None
    service.operations.latest_for_run = lambda *args: op
    def begin(**kwargs):
        assert kwargs["expected_latest_report_id"] == "a"
        op["goal"] = kwargs["goal"].model_dump(mode="json", exclude_none=True)
        return op
    service.operations.begin = begin
    if pending:
        op.update(goal_state="pending", goal={"purpose": "draft"})
        service.operations.find_request = lambda *args: op
        def form_goal(key, **kwargs):
            op.update(goal_state="formed", goal=dict(
                purpose=kwargs["purpose"], source_message_id="msg-run-u",
                core_requirements=kwargs["core_requirements"], edit_sections=kwargs["edit_sections"],
                style=kwargs["style"]))
            return op
        service.operations.form_goal = form_goal
    def resolver():
        return SimpleNamespace(deps=SimpleNamespace(report_service=service))
    context = dict(actor_user_id="u", thread_id="t", run_id="run", is_cancelled=lambda: False,
                   execution_context={"_run_execution_token": "token"})
    activation = build_report_task_tool(resolver)
    receipt = await activation.func("r", 1, "draft", edit_sections=["overview"], **context)
    assert op["goal"]["core_requirements"] == original
    assert op["goal"]["source_message_id"] == "msg-run-u"
    assert receipt["edit_sections"] == {"overview": {"text": "沿江慢行。", "truncated": False}}
    assert "第二段" not in str(receipt)
    service.operations.find_request = lambda *args: op
    retry = await activation.func("r", 1, "draft", edit_sections=["overview"],
                                  core_requirements=original[:1], **context)
    assert retry == receipt and op["goal"]["core_requirements"] == original
    task = ReportTaskPolicy(service).current(run_id="run", thread_id="t", actor_user_id="u")
    assert "overview" in task.pending_instruction and "不传 content" in task.pending_instruction
    tool = build_simplified_report_tool(resolver)
    changes = [{"section": "overview", "text": "游览时注意休息。"}]
    result = await tool.func("two", edits=changes, **context)
    assert result["saved"] and writes[-1]["metadata"]["style"] == "travel-magazine"
    assert "commentary" not in result and "commentary" not in writes[-1]["metadata"]
    op["status"] = "saved"
    assert (await tool.reconcile("two", edits=changes, **context)).content["saved"]
    assert len(writes) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("ui_style,expected", [
    ("travel-magazine", "travel-magazine"),
    (None, "professional-handbook"),
])
async def test_ui_style_freezes_goal_and_survives_model_begin(monkeypatch, ui_style, expected):
    """C：UI report action 的 style 经 ReportTaskPolicy.activate_run 透传，
    目标形成时 UI style 优先；未声明时默认 professional-handbook；且模型
    begin 未声明 style 时不覆盖 UI 已冻结的风格（模型声明仅在 UI 未选择
    时生效）。"""
    from Agent.orchestration.report.report_task_policy import ReportTaskPolicy
    from Agent.tools.report_preparation import build_report_task_tool

    service, op, _, _, _ = _service()
    op.update(assessment=None, reason_code=None, updated_at=op["created_at"],
              result_artifact_id=None)
    plan = ActivityPlan.from_payload(service.persistence.plan_store.get_revision("r", "u").payload)
    monkeypatch.setattr("Agent.orchestration.report.report_delivery.working_snapshot", lambda *args: (
        _draft(), SimpleNamespace(plan_id="p", latest_report_id=None),
        SimpleNamespace(revision_id="r"), plan))
    state = {"activated": False}

    def find_request(*args):
        # UI 首次激活时尚无请求键；模型 begin 在同一请求键上命中 pending 操作。
        return op if state["activated"] else None

    service.operations.find_request = find_request
    service.operations.find_open_for_run = lambda *args: None
    service.operations.latest_for_run = lambda *args: op

    def begin(**kwargs):
        op["goal_state"] = "pending"
        op["goal"] = kwargs["goal"].model_dump(mode="json", exclude_none=True)
        return op

    service.operations.begin = begin

    def form_goal(key, **kwargs):
        op.update(goal_state="formed", goal=dict(
            purpose=kwargs["purpose"], source_message_id="msg-run-u",
            core_requirements=kwargs["core_requirements"],
            edit_sections=kwargs.get("edit_sections"), style=kwargs["style"]))
        return op

    service.operations.form_goal = form_goal

    action = {"purpose": "draft", "expected_revision_id": "r",
              "expected_draft_version": 1}
    if ui_style is not None:
        action["style"] = ui_style
    ReportTaskPolicy(service).activate_run(
        run_id="run", thread_id="t", actor_user_id="u", execution_token="token",
        execution_context={"report_action": action, "report_request_key": "k1"})
    state["activated"] = True
    # UI 风格已冻结进激活目标（UI 未声明时默认 professional-handbook）
    assert op["goal_state"] == "pending"
    assert op["goal"]["style"] == expected

    # 模型 begin（style 省略）在同一请求上形成目标：不覆盖 UI 风格
    def resolver():
        return SimpleNamespace(deps=SimpleNamespace(report_service=service))

    context = dict(actor_user_id="u", thread_id="t", run_id="run",
                   is_cancelled=lambda: False,
                   execution_context={"_run_execution_token": "token",
                                      "report_request_key": "k1"})
    receipt = await build_report_task_tool(resolver).func(
        "r", 1, "draft", **context)
    assert op["goal_state"] == "formed"
    assert op["goal"]["style"] == expected
    assert receipt["operation_id"] == op["operation_id"]


@pytest.mark.asyncio
async def test_model_may_declare_style_only_when_ui_did_not_choose(monkeypatch):
    """UI 未选择风格时，模型显式声明 style=travel-magazine 生效（激活目标
    直接携带）；与默认 professional-handbook 形成对照。"""
    from Agent.orchestration.report.report_task_policy import ReportTaskPolicy
    from Agent.tools.report_preparation import build_report_task_tool

    service, op, _, _, _ = _service()
    op.update(assessment=None, reason_code=None, updated_at=op["created_at"],
              result_artifact_id=None)
    plan = ActivityPlan.from_payload(service.persistence.plan_store.get_revision("r", "u").payload)
    monkeypatch.setattr("Agent.orchestration.report.report_delivery.working_snapshot", lambda *args: (
        _draft(), SimpleNamespace(plan_id="p", latest_report_id=None),
        SimpleNamespace(revision_id="r"), plan))
    service.operations.find_request = lambda *args: None
    service.operations.find_open_for_run = lambda *args: None
    service.operations.latest_for_run = lambda *args: op

    def begin(**kwargs):
        op["goal_state"] = "formed"
        op["goal"] = kwargs["goal"].model_dump(mode="json", exclude_none=True)
        return op

    service.operations.begin = begin

    def resolver():
        return SimpleNamespace(deps=SimpleNamespace(report_service=service))

    context = dict(actor_user_id="u", thread_id="t", run_id="run",
                   is_cancelled=lambda: False,
                   execution_context={"_run_execution_token": "token"})
    await build_report_task_tool(resolver).func(
        "r", 1, "draft", style="travel-magazine", **context)
    assert op["goal"]["style"] == "travel-magazine"


def test_publication_binds_edit_input_to_the_artifact_and_checks_latest():
    import json
    from contextlib import nullcontext
    from unittest.mock import Mock
    from Agent.infrastructure.object_store import InMemoryReportObjectStore
    from Agent.infrastructure.persistence.report_store import MySqlReportStore

    _, op, _, _, writes = _service()
    cursor = Mock()
    store = MySqlReportStore(
        SimpleNamespace(transaction=lambda: nullcontext(cursor)),
        objects=InMemoryReportObjectStore(),
    )
    store.get = Mock(return_value=op)
    store._operation = Mock(return_value=op)
    store._lock_active_thread = Mock()
    store._run = Mock()
    cursor.fetchone.side_effect = [("r", "a"), (1,), (2,)]
    assert store.publish(**writes[0])["status"] == "saved"
    sql, params = next(call.args for call in cursor.execute.call_args_list
                       if call.args[0].startswith("INSERT INTO artifacts"))
    assert sql.count("%s") == len(params)
    assert json.loads(params[5]) == writes[0]["request_parameters"]
    assert "commentary" not in json.loads(params[6])
    cursor.reset_mock()
    cursor.fetchone.side_effect = [("r", "newer"), (1,)]
    assert store.publish(**writes[0])["status"] == "superseded"
    assert not any(call.args[0].startswith("INSERT") for call in cursor.execute.call_args_list)
