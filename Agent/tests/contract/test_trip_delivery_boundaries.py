"""跨日程、工作稿和报告的交付契约。只使用合成数据与内存替身。"""
from copy import deepcopy
from types import SimpleNamespace

import pytest

from Agent.domain.itinerary.activity_plan import ActivityPlan
from Agent.domain.itinerary.working_plan import delivery_status
from Agent.domain.planning_draft.planning import PlanningRequirements
from Agent.orchestration.report_delivery import ReportDeliveryService
from Agent.orchestration.report_readiness import predict_report_readiness
from Agent.orchestration.simplified_report import assess_report, build_report_days, build_trip_facts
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


_TEXT = """## 总览
沿江慢行。

### 第 1 天
看展。看展。

**第二段**与[链接](https://example.org/)。

## 预算
预留交通费。
"""


def _service():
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
    save(title="江畔", content=_TEXT)
    first = writes[0]
    base = SimpleNamespace(artifact_id="a", plan_id="p", thread_id="t", owner_user_id="u",
        revision_id="r", request_parameters=deepcopy(first["request_parameters"]),
        metadata={**first["metadata"], "requirements_version": 1})
    op.update(expected_latest_report_id="a", operation_id="two")
    persistence.artifact_store.get = lambda key, actor: base
    return service, op, base, save, writes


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


@pytest.mark.asyncio
async def test_scoped_tool_round_trip_with_frozen_inputs_and_retry(monkeypatch):
    from Agent.core.contracts.immutable import freeze_immutable_value
    from Agent.orchestration.report_task_policy import ReportTaskPolicy
    from Agent.tools.report_preparation import build_report_task_tool, build_simplified_report_tool

    service, op, base, _, writes = _service()
    base.request_parameters = freeze_immutable_value(base.request_parameters)
    base.metadata["style"] = "travel-magazine"
    op.update(assessment=None, reason_code=None, updated_at=op["created_at"], result_artifact_id=None)
    plan = ActivityPlan.from_payload(service.persistence.plan_store.get_revision("r", "u").payload)
    monkeypatch.setattr("Agent.orchestration.report_delivery.working_snapshot", lambda *args: (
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
    def resolver():
        return SimpleNamespace(deps=SimpleNamespace(report_service=service))
    context = dict(actor_user_id="u", thread_id="t", run_id="run", is_cancelled=lambda: False,
                   execution_context={"_run_execution_token": "token"})
    activation = build_report_task_tool(resolver)
    receipt = await activation.func("r", 1, "draft", edit_sections=["overview"], **context)
    assert receipt["edit_sections"] == {"overview": {"text": "沿江慢行。", "truncated": False}}
    assert "第二段" not in str(receipt)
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


def test_publication_binds_edit_input_to_the_artifact_and_checks_latest():
    import json
    from contextlib import nullcontext
    from unittest.mock import Mock
    from Agent.infrastructure.persistence.report_store import MySqlReportStore

    _, op, _, _, writes = _service()
    cursor = Mock()
    store = MySqlReportStore(SimpleNamespace(transaction=lambda: nullcontext(cursor)))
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
