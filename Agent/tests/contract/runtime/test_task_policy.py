"""运行期任务策略，覆盖目标声明、预算预留、收尾和恢复。"""
import asyncio
import json
from dataclasses import replace

from Agent.core.contracts import ErrorCode, EventType, InMemoryRuntimeEventStore, RunStatus, for_testing
from Agent.runtime import AsyncTool, ControlledLoop, ModelResponse, RuntimeEventProjector, ToolExecutor
from Agent.runtime.models.model import ToolCallRequest
from Agent.runtime.execution.task_policy import TaskContract
from Agent.tests.contract._runtime_fakes import FakeModel as BaseFakeModel, make_tool, tool_call


class FakeModel(BaseFakeModel):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.requests = []

    async def step(self, request):
        self.requests.append(request)
        return await super().step(request)


def contract(**overrides):
    return replace(TaskContract(key="test-task", token_budget=500, model_steps=12, tool_rounds=10,
        wall_seconds=900, reserve_tokens=50, reserve_steps=2, reserve_seconds=60,
        output_tokens=50, pending_instruction="请完成发布", summary="尚未保存",
        operation_id="op-test", input_state={"source_revision_id": "rev-test",
        "result_artifact_id": "artifact-test"}), **overrides)


class Policy:
    def __init__(self, current=None):
        self.value = current
        self.settled = []

    def current(self, **kwargs):
        return self.value

    def settle(self, **kwargs):
        self.settled.append(kwargs)


class MappingPolicy(Policy):
    """Records the loop's call and runs the production settlement mapping."""

    def settle(self, **kwargs):
        super().settle(**kwargs)
        from Agent.domain.plan_artifacts.report_operation import settlement_operation_outcome
        settlement_operation_outcome(kwargs["status"], kwargs["error_code"])


def build_loop(model, policy, tools=(), **limits):
    store = InMemoryRuntimeEventStore()
    loop = ControlledLoop(model=model, task_policy=policy,
        executor=ToolExecutor(list(tools), default_timeout_seconds=10),
        projector=RuntimeEventProjector(store), is_cancelled=lambda: False,
        limits=for_testing().model_copy(update={"model_token_budget": 100, **limits}))
    return loop, store


def run(loop, **kwargs):
    return asyncio.run(loop.run(run_id="run", thread_id="thread", user_input="生成攻略", **kwargs))


def test_activation_precedes_parallel_research_and_upgrades_before_next_model_step():
    policy, order, budgets = Policy(), [], []

    async def declare():
        policy.value = contract()
        order.append("activation")

    async def research():
        assert policy.value is not None
        order.append("research")

    async def publish():
        policy.value = contract(status="complete", summary="已保存")

    activation = make_tool("opaque-declaration", declare)
    activation = replace(activation, descriptor=activation.descriptor.model_copy(update={"task_activation": True}))
    model = FakeModel([
        ModelResponse(tool_calls=[tool_call("search", "research"), tool_call("activate", "opaque-declaration")], token_usage=120),
        ModelResponse(tool_calls=[tool_call("publish", "publish")], token_usage=100),
        ModelResponse(content="模型成功宣言", done=True, token_usage=5),
    ], on_step=lambda request: budgets.append(request.budget.remaining_tokens))
    loop, events = build_loop(model, policy, [activation, make_tool("research", research), make_tool("publish", publish)])
    result = run(loop)
    # 保存态保留模型自然终答；任务状态由 terminal_payload 承载，不被正文改写。
    assert result.status is RunStatus.COMPLETED and result.content == "模型成功宣言"
    assert result.terminal_payload == {"operation_id": "op-test",
                                       "business_outcome": "complete",
                                       "assessment": "complete"}
    assert order == ["activation", "research"] and budgets == [100, 380, 280]


def test_model_done_without_saved_result_gets_one_nudge_then_truthful_summary():
    policy = Policy(contract())
    model = FakeModel([ModelResponse(content="已全部生成", done=True), ModelResponse(content="已经保存", done=True)])
    loop, events = build_loop(model, policy)
    result = run(loop)
    assert result.content == "已经保存\n\n尚未保存" and model.steps_taken == 2
    # 任务状态每步注入（请求尾部的激活注），持久历史中是完成提示
    # （一次 nudge）——两者文本同源但角色不同：激活注是临时投影，
    # nudge 是 checkpoint 内的可重放历史。
    assert "请完成发布" in model.requests[1].model_history[-1]["content"]
    assert any(entry.get("content") == "请完成发布"
               for entry in model.requests[1].model_history)
    assert [e.payload.get("text") for e in events.list_events("run") if e.type is EventType.CONTENT_DELTA] == ["已经保存\n\n尚未保存"]


def test_saved_partial_never_becomes_complete_from_model_prose():
    policy = Policy(contract(status="partial", summary="已保存，核心场次待核实"))
    loop, _ = build_loop(FakeModel([ModelResponse(content="场次全部查实", done=True)]), policy)
    content = run(loop).content
    # 模型正文保留在前，真实状态摘要补充在后：正文不能把 partial 说成 complete。
    assert content.startswith("场次全部查实")
    assert "已保存，核心场次待核实" in content


def test_task_input_state_is_immutable_and_refreshed_on_every_step():
    original = {"goal": {"core_requirements": [{"statement": "第六天返程"}]}, "revision": "v1"}
    policy = Policy(contract(input_state=original))
    original["goal"]["core_requirements"][0]["statement"] = "外部篡改"

    async def edit():
        policy.value = contract(input_state={"goal": {"core_requirements": [
            {"statement": "第六天返程"}]}, "revision": "v2"})

    model = FakeModel([ModelResponse(tool_calls=[tool_call("edit", "edit")]),
                       ModelResponse(request_interaction=True, interaction_prompt="确认？")])
    loop, _ = build_loop(model, policy, [make_tool("edit", edit)])
    result = run(loop)
    assert result.status is RunStatus.WAITING_FOR_USER
    for index, request in enumerate(model.requests):
        note = next(note for note in _system_notes(request) if "当前任务状态：" in note)
        data = json.loads(note.split("当前任务状态：", 1)[1])
        assert data["revision"] == f"v{index + 1}"
        assert data["goal"]["core_requirements"][0]["statement"] == "第六天返程"


def test_resume_keeps_total_budget_and_does_not_repeat_completed_tools():
    policy, seen = MappingPolicy(contract(token_budget=200, reserve_tokens=10)), []

    async def lookup():
        seen.append(1)

    model = FakeModel([
        ModelResponse(tool_calls=[tool_call("one", "lookup")], token_usage=130),
        ModelResponse(request_interaction=True, interaction_prompt="选择？", token_usage=80),
        ModelResponse(content="不应再调用", done=True),
    ])
    loop, _ = build_loop(model, policy, [make_tool("lookup", lookup)])
    first = run(loop)
    assert first.status is RunStatus.WAITING_FOR_USER
    second = run(loop, resume_answer="A")
    assert second.total_tokens == 210 and model.steps_taken == 2 and seen == [1]
    assert policy.settled[-1]["error_code"] == "RUN_LIMIT_EXCEEDED"
    assert "执行上限" in second.content


def test_reserve_refuses_expansion_but_permits_publish():
    from Agent.orchestration.report.report_task_policy import (
        REPORT_STAGE_TOOLS,
        _finalization_instruction,
    )

    policy = Policy(contract(reserve_tokens=500,
        finalization_instruction=_finalization_instruction(
            allowed_tools=REPORT_STAGE_TOOLS, local_edit=False)))
    called = []

    async def expand():
        called.append("expand")

    async def publish():
        called.append("publish")
        policy.value = contract(status="complete", summary="已保存")

    tool = make_tool("commit", publish)
    tool = replace(tool, descriptor=tool.descriptor.model_copy(update={"finalization": True}))
    model = FakeModel([
        ModelResponse(tool_calls=[tool_call("x", "expand"), tool_call("c", "commit")]),
        ModelResponse(done=True),
    ])
    loop, _ = build_loop(model, policy, [make_tool("expand", expand), tool])
    assert run(loop).content == "已保存" and called == ["publish"]
    note = model.requests[0].model_history[-1]["content"]
    assert "收尾预留" in note
    assert "save_travel_report" in note


def test_finalization_nudge_matches_report_save_contract_shape():
    """收尾注记的保存要求必须与 save_travel_report 契约一致。

    - 局部编辑任务（begin 指定 edit_sections）：保存契约禁止传 content
      （report_preparation），注记不得再要求"保存完整攻略"；
    - 全文形态：保持"保存完整攻略"；
    - 字段 ``repair_feedback``/``notes`` 不得出现在收尾文案里。
    """
    from Agent.orchestration.report.report_task_policy import (
        REPORT_STAGE_TOOLS,
        _finalization_instruction,
    )

    def _nudge(task):
        policy = Policy(task)
        model = FakeModel([ModelResponse(content="完成", done=True)])
        loop, _ = build_loop(model, policy, [])
        run(loop)
        return model.requests[0].model_history[-1]["content"]

    local = contract(reserve_tokens=500,
                     input_state={"goal": {"edit_sections": ["title", "overview"]}})
    # 收尾注记由任务声明：端到端断言内核逐字消费声明。
    local_declared = replace(local, finalization_instruction=_finalization_instruction(
        allowed_tools=REPORT_STAGE_TOOLS, local_edit=True))
    note = _nudge(local_declared)
    assert "保存完整攻略" not in note
    assert "禁止传 content" in note and "edits" in note
    assert "repair_feedback" not in note

    full_declared = replace(contract(reserve_tokens=500),
        finalization_instruction=_finalization_instruction(
            allowed_tools=REPORT_STAGE_TOOLS, local_edit=False))
    note_full = _nudge(full_declared)
    assert "保存完整攻略" in note_full
    assert "repair_feedback" not in note_full and "notes 表达" not in note_full


def test_task_activation_note_prefix_is_declared():
    """任务激活注记前缀由任务声明（TaskContract.activation_note_prefix）。

    报告任务声明领域前缀；未声明（缺省或未配置该属性的任务替身）回退任务
    无关通用前缀，内核不硬编码领域词。非 pending 任务不产生注记。
    """
    from types import SimpleNamespace

    from Agent.runtime.loop.support import _current_task_note

    declared = SimpleNamespace(status="pending", pending_instruction="继续完成保存。",
                               activation_note_prefix="本次报告任务已激活：",
                               input_state=None)
    entries = _current_task_note(declared)
    assert len(entries) == 1
    assert entries[0]["content"] == "本次报告任务已激活：继续完成保存。"

    undeclared = SimpleNamespace(status="pending", pending_instruction="继续完成保存。",
                                 input_state=None)
    text = _current_task_note(undeclared)[0]["content"]
    assert text == "本次任务已激活：继续完成保存。"
    assert "报告" not in text and "攻略" not in text

    assert _current_task_note(SimpleNamespace(
        status="complete", pending_instruction="x",
        activation_note_prefix="p", input_state=None)) == []


def test_task_note_prefix_flows_into_model_history():
    """端到端：内核任务注记 = 声明前缀 + pending_instruction。"""
    policy = Policy(contract(activation_note_prefix="本次报告任务已激活："))
    model = FakeModel([ModelResponse(content="完成", done=True)])
    loop, _ = build_loop(model, policy, [])
    run(loop)
    history = model.requests[0].model_history
    assert any(entry["content"].startswith("本次报告任务已激活：请完成发布")
               for entry in history)


def test_wall_clock_gate_note_consumes_task_declaration():
    """墙钟收尾文案优先取任务声明（TaskContract.wall_clock_note）。

    声明非空逐字消费；空声明回退任务无关通用口径（不含报告领域词）。
    """
    from types import SimpleNamespace

    from Agent.runtime.loop.policies.notes import _wall_clock_gate_note

    declared = SimpleNamespace(status="pending", summary="",
                               wall_clock_note="声明的墙钟文案：以任务卡状态为准。")
    assert _wall_clock_gate_note(declared, {}) == "声明的墙钟文案：以任务卡状态为准。"

    generic = _wall_clock_gate_note(
        SimpleNamespace(status="pending", summary="", wall_clock_note=""), {})
    assert "时间上限前剩余时间不足" in generic and "继续" in generic
    assert "攻略" not in generic and "报告" not in generic


def test_report_policy_declares_guidance_wallclock_and_prefix():
    """报告任务声明族：引导抑制/墙钟收尾/激活前缀。"""
    from types import SimpleNamespace

    from Agent.orchestration.report.report_task_policy import (
        REPORT_WALL_CLOCK_NOTE,
        ReportTaskPolicy,
    )

    operation = {"operation_id": "op-1", "thread_id": "thread", "status": "open",
                 "goal_state": "pending", "goal": {}, "source_revision_id": "rev",
                 "requirements_version": 1, "result_artifact_id": None,
                 "expected_latest_report_id": None}
    service = SimpleNamespace(operations=SimpleNamespace(
        latest_for_run=lambda run_id, actor: operation))
    task = ReportTaskPolicy(service).current(run_id="run", thread_id="thread",
                                            actor_user_id="u")
    assert task.guidance_mode == "none"
    assert task.wall_clock_note == REPORT_WALL_CLOCK_NOTE
    assert task.activation_note_prefix == "本次报告任务已激活："


def test_finalization_permits_local_read_tools_and_still_blocks_research():
    """收尾预留只暂停对外研究：本地只读工具（load_skill/search_tools，
    finalization=True）不被误拒，非收尾工具仍被拒。
    """
    from Agent.tools.skill_tools import (
        build_load_skill_descriptor, build_search_tools_descriptor,
    )

    # 描述符必须显式声明 finalization=True，收尾阶段才可用。
    assert build_load_skill_descriptor().finalization is True
    assert build_search_tools_descriptor().finalization is True

    policy, loaded, researched = Policy(contract(reserve_tokens=500)), [], []

    async def load_skill(name, **kwargs):
        loaded.append(name)
        return {"name": name, "body": "技能正文"}

    async def research(**kwargs):
        researched.append(1)
        return {}

    load_tool = AsyncTool(descriptor=build_load_skill_descriptor(), func=load_skill)
    load_call = ToolCallRequest(tool_call_id="s", name="load_skill",
                                arguments={"name": "export-preview"})
    model = FakeModel([
        ModelResponse(tool_calls=[load_call,
                                  tool_call("r", "internet_search", query="场馆开放时间")]),
        ModelResponse(content="按技能完成", done=True),
    ])
    loop, _ = build_loop(model, policy, [load_tool, make_tool("internet_search", research)])
    run(loop)
    assert loaded == ["export-preview"], "收尾期加载技能不得被拒"
    assert not researched
    rejected = [r for r in model.requests[1].pending_tool_results if not r.ok]
    assert len(rejected) == 1 and rejected[0].name == "internet_search"


def test_activation_failure_prevents_same_batch_research():
    policy, called = Policy(), []

    async def declare():
        raise ValueError("invalid goal")

    async def research():
        called.append(1)

    tool = make_tool("declare", declare)
    tool = replace(tool, descriptor=tool.descriptor.model_copy(update={"task_activation": True}))
    model = FakeModel([ModelResponse(tool_calls=[tool_call("a", "declare"), tool_call("b", "research")]), ModelResponse(content="声明失败", done=True)])
    loop, _ = build_loop(model, policy, [tool, make_tool("research", research)])
    run(loop)
    assert not called
    assert all(not result.ok for result in model.requests[1].pending_tool_results)


def test_mutation_scope_guards_are_generic_and_do_not_run_conflicting_writes():
    called = []

    async def write():
        called.append(1)

    tool = make_tool("opaque-write", write)
    tool = replace(tool, descriptor=tool.descriptor.model_copy(update={"mutation_scope": "resource"}))
    model = FakeModel([ModelResponse(tool_calls=[tool_call("a", "opaque-write"), tool_call("b", "opaque-write")]), ModelResponse(content="结束", done=True)])
    loop, _ = build_loop(model, Policy(), [tool])
    run(loop)
    assert not called and len(model.requests[1].pending_tool_results) == 2


# ── 真实失败场景回归：反复研究不生成报告 ─────────────────────────────────
#
# 典型失控形态：400,000 预算、17 个模型步、60 次工具调用中 53 次为相同参数
# 重复检索、0 次工作稿修改、0 次发布；或普通段 12 万预算在报告任务激活前耗尽。
# 用例锁定预算与工具面约束本身，而不是让假模型照固定顺序返回成功。

_RECORD = {"research_record_status": {"status": "persisted",
                                      "record_id": "7c9e6679-7425-40de-944b-e07fc1f90ae7"}}


def _system_notes(request):
    return [entry.get("content") for entry in (request.model_history or ())
            if entry.get("kind") == "system_note"]


def test_identical_tool_repeat_gets_one_bounded_progress_note():
    policy, seen = Policy(contract(token_budget=5000, reserve_tokens=10)), []

    async def research(region=None):
        seen.append(region)
        return dict(_RECORD)

    model = FakeModel([
        ModelResponse(tool_calls=[tool_call("a", "research", region="宝鸡")]),
        ModelResponse(tool_calls=[tool_call("b", "research", region="宝鸡")]),
        ModelResponse(tool_calls=[tool_call("c", "research", region="宝鸡")]),
        ModelResponse(tool_calls=[tool_call("d", "research", region="宝鸡")]),
        ModelResponse(content="完成", done=True),
    ])
    loop, _ = build_loop(model, policy, [make_tool("research", research)])
    run(loop)
    notes = [note for request in model.requests[1:] for note in _system_notes(request)
             if "已用相同参数" in note]
    assert len(notes) == 1, notes
    assert "7c9e6679-7425-40de-944b-e07fc1f90ae7" in notes[0]
    assert "read_thread_research" in notes[0]
    # 有界处理 ≠ 硬禁：重复调用仍被真实执行（模型可能有意重试），只提示。
    assert seen == ["宝鸡"] * 4


def test_task_without_draft_or_publish_progress_gets_one_sterile_round_note():
    policy, seen = Policy(contract(token_budget=5000, reserve_tokens=10)), []

    async def research(region=None):
        seen.append(region)
        return dict(_RECORD)

    model = FakeModel([
        ModelResponse(tool_calls=[tool_call(f"s{i}", "research", region=f"城{i}")])
        for i in range(6)
    ] + [ModelResponse(content="完成", done=True)])
    loop, _ = build_loop(model, policy, [make_tool("research", research)])
    run(loop)
    notes = [note for request in model.requests[1:] for note in _system_notes(request)
             if "只有检索" in note]
    assert notes == []
    assert len(seen) == 6


def test_planning_turn_without_task_gets_sterile_note_after_research_only():
    """真实失败场景：普通规划轮没有报告任务，模型只查不落稿直到预算耗尽。

    规划工具（读/改工作稿）成功用过之后，本轮已有工作稿交付义务，
    「连续只有检索」提示必须同样生效；提示不要求生成报告。
    """
    policy, seen = Policy(None), []

    async def research(region=None):
        seen.append(region)
        return dict(_RECORD)

    async def read_draft():
        return {"stage": "empty_working_draft", "days": []}

    model = FakeModel([
        ModelResponse(tool_calls=[tool_call("d0", "read_working_draft")]),
    ] + [
        ModelResponse(tool_calls=[tool_call(f"s{i}", "research", region=f"城{i}")])
        for i in range(6)
    ] + [ModelResponse(content="完成", done=True)])
    loop, _ = build_loop(
        model, policy,
        [make_tool("research", research), make_tool("read_working_draft", read_draft)])
    run(loop)
    notes = [note for request in model.requests[1:] for note in _system_notes(request)
             if "只有检索" in note]
    assert notes == []
    assert len(seen) == 6


def test_planning_turn_without_revision_is_pushed_to_draft_before_more_research():
    """真实失败场景：模型查完所有候选详情才想起落稿，预算已耗尽。

    工作稿读出的真实返回没有 working_revision_id 时，应在第 2 轮之后
    提示「先落稿、再补细节」，每 Run 一次；已有版本时不再提示。
    """
    policy, seen = Policy(None), []

    async def research(region=None):
        seen.append(region)
        return dict(_RECORD)

    async def read_draft():
        return {"stage": "empty_working_draft", "days": [],
                "working_revision_id": None}

    model = FakeModel([
        ModelResponse(tool_calls=[tool_call("d0", "read_working_draft")]),
    ] + [
        ModelResponse(tool_calls=[tool_call(f"s{i}", "research", region=f"城{i}")])
        for i in range(4)
    ] + [ModelResponse(content="完成", done=True)])
    loop, _ = build_loop(
        model, policy,
        [make_tool("research", research), make_tool("read_working_draft", read_draft)])
    run(loop)
    notes = [note for request in model.requests[1:] for note in _system_notes(request)
             if "还没有任何行程活动" in note]
    assert notes == []


def test_planning_turn_with_existing_revision_is_not_pushed_to_redraft():
    policy, seen = Policy(None), []

    async def research(region=None):
        seen.append(region)
        return dict(_RECORD)

    async def read_draft():
        return {"stage": "working_draft", "days": [{"day_index": 1}],
                "working_revision_id": "rev-1"}

    model = FakeModel([
        ModelResponse(tool_calls=[tool_call("d0", "read_working_draft")]),
    ] + [
        ModelResponse(tool_calls=[tool_call(f"s{i}", "research", region=f"城{i}")])
        for i in range(4)
    ] + [ModelResponse(content="完成", done=True)])
    loop, _ = build_loop(
        model, policy,
        [make_tool("research", research), make_tool("read_working_draft", read_draft)])
    run(loop)
    notes = [note for request in model.requests[1:] for note in _system_notes(request)
             if "还没有任何行程活动" in note]
    assert not notes


def test_planning_turn_switches_to_planning_token_budget():
    """真实现场：新会话规划请求在落稿前用尽普通问答段额度。

    limits 契约声明「出现规划/攻略工具调用后本段改用 planning_token_budget」；
    规划工具成功执行后，下一次模型请求必须看到更高预算，而不是沿用普通
    问答段额度直到耗尽。
    """
    policy = Policy(None)

    async def read_draft():
        return {"stage": "working_draft", "working_revision_id": "rev-1"}

    model = FakeModel([
        ModelResponse(tool_calls=[tool_call("d0", "read_working_draft")]),
        ModelResponse(content="好的", done=True),
    ])
    loop, _ = build_loop(
        model, policy, [make_tool("read_working_draft", read_draft)],
        model_token_budget=100, planning_token_budget=1000)
    run(loop)
    assert model.requests[0].budget.remaining_tokens == 100
    assert model.requests[1].budget.remaining_tokens >= 900


def test_plain_turn_without_planning_keeps_model_token_budget():
    policy = Policy(None)

    async def research(region=None):
        return dict(_RECORD)

    model = FakeModel([
        ModelResponse(tool_calls=[tool_call("s0", "research", region="西安")]),
        ModelResponse(content="回答", done=True),
    ])
    loop, _ = build_loop(
        model, policy, [make_tool("research", research)],
        model_token_budget=100, planning_token_budget=1000)
    run(loop)
    assert all(request.budget.remaining_tokens <= 100 for request in model.requests)


def test_ordinary_chat_without_task_is_not_pushed_toward_delivery():
    policy, seen = Policy(None), []

    async def research(region=None):
        seen.append(region)
        return dict(_RECORD)

    model = FakeModel([
        ModelResponse(tool_calls=[tool_call(f"s{i}", "research", region=f"城{i}")])
        for i in range(6)
    ] + [ModelResponse(content="回答", done=True)])
    loop, _ = build_loop(model, policy, [make_tool("research", research)])
    run(loop)
    assert not [note for request in model.requests[1:] for note in _system_notes(request)
                if "只有检索" in note]


def test_finalization_rejection_is_state_error_not_revision_conflict():
    policy, called = Policy(contract(reserve_tokens=500)), []

    async def expand():
        called.append("expand")

    async def publish():
        called.append("publish")
        policy.value = contract(status="complete", summary="已保存")

    tool = make_tool("commit", publish)
    tool = replace(tool, descriptor=tool.descriptor.model_copy(update={"finalization": True}))
    model = FakeModel([
        ModelResponse(tool_calls=[tool_call("x", "expand"), tool_call("c", "commit")]),
        ModelResponse(done=True),
    ])
    loop, _ = build_loop(model, policy, [make_tool("expand", expand), tool])
    run(loop)
    assert called == ["publish"]
    rejected = [r for r in model.requests[1].pending_tool_results if not r.ok]
    assert rejected and rejected[0].error_code is ErrorCode.VALIDATION_ERROR
    assert rejected[0].error_code is not ErrorCode.PLAN_REVISION_CONFLICT
    assert "read_thread_research" in rejected[0].error_message


class _ReservingModel(BaseFakeModel):
    """模拟 provider 边界的预扣：预留不足时按真实实现抛 RUN_LIMIT_EXCEEDED。"""

    def __init__(self, *args, input_estimate=600, **kwargs):
        super().__init__(*args, **kwargs)
        self.input_estimate = input_estimate

    async def step(self, request):
        from Agent.runtime.models.model_accounting import AttemptAccounting
        AttemptAccounting(request.budget, self.input_estimate).reserve()
        return await super().step(request)


def test_budget_reservation_shortfall_ends_gracefully_and_settles_incomplete():
    policy = MappingPolicy(contract(token_budget=500, reserve_tokens=10))
    model = _ReservingModel([ModelResponse(content="不会到达", done=True)])
    loop, events = build_loop(model, policy)
    result = run(loop)
    # 体面收束：不把"单次预扣失败"升级成 Run 失败；用户看到可继续的说明。
    assert result.status is RunStatus.COMPLETED
    assert "执行上限" in result.content
    assert "未生效" not in result.content
    # 预算耗尽未交付新稿时，文案不得附带“仍可查看”的旧报告承诺。
    assert "仍可查看" not in result.content
    assert model.steps_taken == 0
    assert policy.settled[-1]["status"] == "incomplete"
    assert policy.settled[-1]["error_code"] == "RUN_LIMIT_EXCEEDED"
    assert any(event.type is EventType.DONE for event in events.list_events("run"))


def test_task_terminal_content_preserves_model_explanation():
    from Agent.runtime.execution.task_policy import TaskContract, task_terminal_content

    pending = TaskContract(
        key="report", token_budget=1, model_steps=1, tool_rounds=1,
        wall_seconds=1, reserve_tokens=0, reserve_steps=0,
        reserve_seconds=0, output_tokens=1, pending_instruction="",
        status="pending", summary="报告任务已激活；尚未保存。")
    assert task_terminal_content(pending, "报告阶段不能改工作稿。") == (
        "报告阶段不能改工作稿。\n\n报告任务已激活；尚未保存。")
    assert task_terminal_content(pending, "") == "报告任务已激活；尚未保存。"
    assert task_terminal_content(pending, "已经保存好了") == (
        "已经保存好了\n\n报告任务已激活；尚未保存。")
    assert task_terminal_content(pending, "已经完成初稿但尚未保存。") == (
        "已经完成初稿但尚未保存。\n\n报告任务已激活；尚未保存。")
    saved = TaskContract(
        key="report", token_budget=1, model_steps=1, tool_rounds=1,
        wall_seconds=1, reserve_tokens=0, reserve_steps=0,
        reserve_seconds=0, output_tokens=1, pending_instruction="",
        status="complete", summary="攻略已生成并保存。")
    assert task_terminal_content(saved, "攻略已保存。") == "攻略已保存。"
    # 非完整状态只按真实任务摘要补事实，不因正文提到其他操作或否定词
    # 跳过/误判：行程保存与报告生成各自独立。
    for text in ("行程已保存，但报告生成失败。", "行程已保存，但还没生成报告。",
                 "报告已生成。"):
        assert task_terminal_content(pending, text) == (
            text + "\n\n报告任务已激活；尚未保存。")
    failed = TaskContract(
        key="report", token_budget=1, model_steps=1, tool_rounds=1,
        wall_seconds=1, reserve_tokens=0, reserve_steps=0,
        reserve_seconds=0, output_tokens=1, pending_instruction="",
        status="failed", summary="本次攻略未完成保存。")
    assert task_terminal_content(failed, "报告已生成。") == (
        "报告已生成。\n\n本次攻略未完成保存。")


def test_visible_claim_guard_is_receipt_driven_and_ignores_prose_claims():
    from Agent.runtime.execution.task_policy import visible_claim_correction

    # 无行程写入回执：不解析模型措辞猜测操作结果（报告/其它操作独立，
    # 不因一句成功或否定触发行程未保存提示）。
    for text in (
            "行程已保存。",
            "行程已保存，但报告生成失败。",
            "行程已保存，但还没生成报告。",
            "报告已生成。",
            "已按上一版建议帮你改好了，已保存。",
            "已经完成初稿但尚未保存。",
            "无法保存，缺少活动编号。",
            "已为你整理了以下修改建议："):
        assert visible_claim_correction(text, {}) is None, text
    # 失败/未消解回执是权威事实：正文夹带“尚未保存”等词也追加事实说明。
    receipts = {
        "write_status": "failed",
        "unresolved_edit_failures": [
            {"tool": "update_activity", "targets": ["activity:a1"], "error": "冲突"}],
    }
    note = visible_claim_correction("已按原稿改好，但尚未保存成功。", receipts)
    assert note is not None and "未成功保存" in note
    assert "仅指已成功落稿的部分" in note
    # 回执优先：模型如实说明失败时同样能看到权威状态说明。
    honest = visible_claim_correction("无法保存，缺少活动编号。", receipts)
    assert honest is not None and "未成功保存" in honest
    # 最后写入失败但无未消解目标：仅追加最后一次失败说明。
    failed = visible_claim_correction("报告已生成。", {"write_status": "failed"})
    assert failed is not None and "最后一次行程修改未保存成功" in failed
    mixed = visible_claim_correction(
        "行程已保存，但报告生成失败。", {"write_status": "failed"})
    assert mixed is not None and "最后一次行程修改未保存成功" in mixed
    # 成功回执/无失败目标：不追加纠正。
    assert visible_claim_correction("行程已保存。", {
        "write_status": "ok", "write": {"revision_id": "rev-1"}}) is None


def test_provider_failure_after_saved_task_keeps_business_outcome():
    from types import SimpleNamespace

    from Agent.core.contracts import ErrorCode
    from Agent.runtime.execution.task_policy import (
        TaskContract, task_saved_before_provider_failure,
    )

    saved = TaskContract(
        key="report", token_budget=1, model_steps=1, tool_rounds=1,
        wall_seconds=1, reserve_tokens=0, reserve_steps=0,
        reserve_seconds=0, output_tokens=1, pending_instruction="",
        operation_id="op-1", input_state={"source_revision_id": "rev-1",
        "result_artifact_id": "artifact-1"},
        status="complete", summary="攻略已生成并保存。")
    pending = TaskContract(
        key="report", token_budget=1, model_steps=1, tool_rounds=1,
        wall_seconds=1, reserve_tokens=0, reserve_steps=0,
        reserve_seconds=0, output_tokens=1, pending_instruction="",
        operation_id="op-1", input_state={"source_revision_id": "rev-1",
        "result_artifact_id": "artifact-1"},
        status="pending", summary="尚未保存。")
    unavailable = SimpleNamespace(code=ErrorCode.MODEL_PROVIDER_UNAVAILABLE)
    assert task_saved_before_provider_failure(saved, unavailable) is True
    assert task_saved_before_provider_failure(pending, unavailable) is False
    assert task_saved_before_provider_failure(saved, SimpleNamespace(
        code=ErrorCode.RUN_LIMIT_EXCEEDED)) is False
    deadline_error = SimpleNamespace(
        code=ErrorCode.RUN_LIMIT_EXCEEDED,
        error=SimpleNamespace(details={"reason": "wall_clock_deadline"}))
    assert task_saved_before_provider_failure(saved, deadline_error) is True
    assert task_saved_before_provider_failure(pending, deadline_error) is False
    assert task_saved_before_provider_failure(
        replace(saved, operation_id=None), unavailable) is False
    assert task_saved_before_provider_failure(
        replace(saved, input_state={"source_revision_id": ""}), unavailable) is False
    assert task_saved_before_provider_failure(
        replace(saved, input_state={"source_revision_id": "rev-1",
                                  "result_artifact_id": ""}), unavailable) is False
    assert task_saved_before_provider_failure(
        saved, unavailable, has_pending_work=True) is False


def test_provider_failure_after_report_save_does_not_fail_the_run():
    from Agent.runtime import HarnessRuntimeError

    class FailAfterSave(FakeModel):
        async def step(self, request):
            if self.steps_taken >= 1:
                raise HarnessRuntimeError.from_error(
                    code=ErrorCode.MODEL_PROVIDER_UNAVAILABLE,
                    message="模型服务暂时不可用")
            return await super().step(request)

    policy = Policy(contract())

    async def publish():
        policy.value = contract(status="complete", summary="攻略已生成并保存。")

    tool = make_tool("publish", publish)
    tool = replace(tool, descriptor=tool.descriptor.model_copy(
        update={"finalization": True}))
    model = FailAfterSave([
        ModelResponse(tool_calls=[tool_call("c", "publish")], token_usage=10),
    ])
    loop, _ = build_loop(model, policy, [tool])
    result = run(loop)
    assert result.status is RunStatus.COMPLETED
    assert result.content == "攻略已生成并保存。"
    assert result.terminal_payload["business_outcome"] == "complete"


def test_planning_update_note_prompts_incremental_edit_before_more_research():
    """已有工作稿后连续只检索：提示先增量更新，不强制落稿或固定检索轮次。"""
    from Agent.runtime.loop.support import _progress_notes

    state = {
        "tool_call_signatures": {},
        "tool_signature_record_ids": {},
        "no_progress_nudged": [],
        "no_progress_rounds": 2,
        "planning_active": True,
        "planning_has_revision": True,
    }
    notes, nudged = _progress_notes(state, None)
    assert notes == [] and nudged == []
    # 只有相同参数重复/同工具高频这类事实性提示，不再注入"先增量更新"指令
    repeated = {**state, "tool_call_signatures": {"research(region=城1)#h": 3}}
    notes2, nudged2 = _progress_notes(repeated, None)
    text2 = "\n".join(str(note.get("content") or "") for note in notes2)
    assert "相同参数调用" in text2
    assert "update_activity" not in text2 and "增量" not in text2


def test_report_task_never_receives_apply_findings_edit_nudge():
    """报告任务不能编辑工作稿，规划轮的增量更新提示不得注入报告上下文。"""
    from Agent.runtime.loop.support import _progress_notes

    state = {
        "tool_call_signatures": {},
        "tool_signature_record_ids": {},
        "no_progress_nudged": [],
        "no_progress_rounds": 2,
        "planning_active": True,
        "planning_has_revision": True,
    }
    notes, nudged = _progress_notes(state, object())
    texts = [str(note.get("content") or "") for note in notes]
    assert not any("增量写入当前工作稿" in text for text in texts)
    assert "apply_findings" not in nudged


def test_guidance_mode_declaration_reaches_model_request():
    """内核随 ModelRequest 传入任务声明的 guidance_mode。

    steps 两处请求构造（prepare 与 wrap）都以 getattr 口径读
    TaskContract.guidance_mode；本断言锁住"声明 → 请求字段"的写入链。
    """
    policy = Policy(contract(guidance_mode="none"))
    model = FakeModel([ModelResponse(content="完成", done=True)])
    loop, _ = build_loop(model, policy, [])
    run(loop)
    assert model.requests, "至少一次模型请求"
    assert all(request.guidance_mode == "none" for request in model.requests)


def test_save_window_keeps_discovery_entries_with_edit_tools():
    """保存窗口收起研究工具时仍须保留技能/工具发现入口，避免死路。"""
    from Agent.runtime.loop.policies.tool_schedule import (
        SAVE_WINDOW_TOOLS, narrow_to_save_window,
    )
    from Agent.runtime.tooling.tool_names import EDIT_TOOL_NAMES

    assert set(EDIT_TOOL_NAMES) <= SAVE_WINDOW_TOOLS
    assert {"load_skill", "search_tools"} <= SAVE_WINDOW_TOOLS
    narrowed = narrow_to_save_window(
        tuple(SAVE_WINDOW_TOOLS) + ("lookup_travel_route",), active=True)
    assert "load_skill" in narrowed and "search_tools" in narrowed
    assert "lookup_travel_route" not in narrowed
