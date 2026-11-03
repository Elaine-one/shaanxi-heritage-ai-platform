"""Review feedback survives context elision without becoming business authority."""
import asyncio
from types import SimpleNamespace

from Agent.domain.plan_artifacts.report_operation import review_repair_feedback
from Agent.orchestration.report_task_policy import ReportTaskPolicy
from Agent.core.contracts import InMemoryRuntimeEventStore, for_testing
from Agent.runtime import ControlledLoop, RuntimeEventProjector, ToolExecutor, ModelResponse
from Agent.runtime.task_policy import TaskContract


def operation(state=None):
    return dict(operation_id="op", thread_id="thread", status="open", goal_state="formed",
        goal={"purpose": "draft", "core_requirements": []}, source_revision_id="r2",
        requirements_version=1, review_state=state)


def test_task_projection_reloads_diagnostics_and_marks_old_revision():
    row = operation({"conflicts": 1, "source_revision_id": "r1", "issues": [{
        "aspect": "schedule", "detail": "下午还有已安排交通", "activity_id": "transport-1"}]})
    policy = ReportTaskPolicy(SimpleNamespace(operations=SimpleNamespace(latest_for_run=lambda *args: row)))
    task = policy.current(run_id="run", thread_id="thread", actor_user_id="owner")
    repair = task.input_state["repair_feedback"]
    assert repair["remaining_repairs"] == 1
    # D-41：诊断针对旧 revision 时只保留为历史，不能再投影成当前问题。
    assert repair["diagnostics_apply_to_current_revision"] is False
    assert not repair["issues"]
    row["review_state"]["source_revision_id"] = "r2"
    current = ReportTaskPolicy(SimpleNamespace(
        operations=SimpleNamespace(latest_for_run=lambda *args: row))).current(
        run_id="run", thread_id="thread", actor_user_id="owner")
    assert current.input_state["repair_feedback"]["issues"][0]["detail"] == "下午还有已安排交通"
    assert "修正" in task.pending_instruction
    row["review_state"]["conflicts"] = 2
    assert policy.current(run_id="run", thread_id="thread", actor_user_id="owner").status == "blocked"


def test_feedback_is_bounded_and_legacy_counter_still_blocks():
    row = operation({"conflicts": 2, "aspects": ["schedule"]})
    assert review_repair_feedback(row)["exhausted"] is True
    row["review_state"] = {"conflicts": 1, "source_revision_id": "r2",
        "issues": [{"aspect": "schedule", "detail": "长"*5000,
        "activity_id": "a"*1000} for _ in range(20)]}
    data = review_repair_feedback(row)
    assert len(data["issues"]) == 5
    assert all(len(item["detail"]) <= 500 and len(item["activity_id"]) <= 128 for item in data["issues"])


def test_blocked_task_ends_without_another_model_call():
    class Model:
        async def step(self, request):
            raise AssertionError("blocked work must not spend another model step")
    class Policy:
        def current(self, **kwargs):
            return TaskContract(key="work", token_budget=400000, model_steps=35, tool_rounds=30,
                wall_seconds=900, reserve_tokens=64000, reserve_steps=3, reserve_seconds=90,
                output_tokens=8192, pending_instruction="不得继续发布", status="blocked",
                summary="报告存在未解决冲突，旧版本已保留。", operation_id="op")
    events = InMemoryRuntimeEventStore()
    loop = ControlledLoop(model=Model(), executor=ToolExecutor([], default_timeout_seconds=10),
        projector=RuntimeEventProjector(events), limits=for_testing(),
        task_policy=Policy(), is_cancelled=lambda: False)
    result = asyncio.run(loop.run(run_id="run", thread_id="thread", user_input="生成"))
    assert result.content == "报告存在未解决冲突，旧版本已保留。"
    assert result.total_tokens == 0 and result.model_steps == 0
    assert result.status.value == "completed"


def test_reloaded_feedback_reaches_model_when_no_old_tool_result_is_available():
    import json
    from Agent.core.contracts import ContextOutput
    from Agent.runtime.planning_model import PlanningStateModel
    row = operation({"conflicts": 1, "source_revision_id": "r2", "issues": [{
        "aspect": "schedule", "detail": "下午留白与固定交通不一致", "activity_id": "a1"}]})
    policy = ReportTaskPolicy(SimpleNamespace(operations=SimpleNamespace(latest_for_run=lambda *args: row)))
    class Model:
        async def step(self, request):
            task_note = next(entry["content"] for entry in request.model_history
                             if "当前任务状态：" in entry.get("content", ""))
            data = json.loads(task_note.split("当前任务状态：", 1)[1])
            assert data["repair_feedback"]["issues"][0]["activity_id"] == "a1"
            assert data["repair_feedback"]["remaining_repairs"] == 1
            assert not any(entry.get("kind") == "tool_exchange" for entry in request.model_history)
            return ModelResponse(request_interaction=True, interaction_prompt="确认这处安排？")
    loop = ControlledLoop(model=PlanningStateModel(Model(), lambda *args: "当前权威状态"),
        executor=ToolExecutor([], default_timeout_seconds=10),
        projector=RuntimeEventProjector(InMemoryRuntimeEventStore()), limits=for_testing(),
        task_policy=policy, actor_user_id="owner", is_cancelled=lambda: False)
    result = asyncio.run(loop.run(run_id="run", thread_id="thread", user_input="继续",
        context=ContextOutput(thread_id="thread", sections=[], total_tokens=0)))
    assert result.status.value == "waiting_for_user"


def test_update_task_tells_model_not_to_reask_a_stated_change():
    row = operation({"conflicts": 0})
    row["expected_latest_report_id"] = "artifact-1"
    policy = ReportTaskPolicy(SimpleNamespace(
        operations=SimpleNamespace(latest_for_run=lambda *args: row)))
    task = policy.current(run_id="run", thread_id="thread", actor_user_id="owner")
    assert "不要为同一改动再发起交互" in task.pending_instruction
    # 去具体题面（O3）：不再以"如自由休息"举例，改为按用户点名的改动落实。
    assert "按用户点名的改动" in task.pending_instruction
