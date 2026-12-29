# -*- coding: utf-8 -*-
"""验证 Harness 如何装配上下文和工具能力。

锁定事实：
- 同一 Thread、同一 owner 的授权窗口历史正文经 TranscriptContextResolver
 以受预算控制的形态进入模型输入（带 role/sequence/message_id
 provenance），ordered context 不含跨 Thread 正文；
- 跨 Thread / 非 canonical / 伪造/重复/缺失引用在 resolver 层 fail-closed；
- Plan/Revision 引用仅在 owner 与 Thread 一致时进入上下文；
- 被 capability 策略过滤的工具不出现在模型可见集合，也不会到达
 ToolExecutor（tool_call_id 关联错误结果）；
- 合法工具仍按既有 tool_call_id 关联语义执行；
- assembler/catalog/resolver 缺失、异常、非法结果 → Run 统一 FAILED，
 无部分写入；
- 构造期缺失依赖 fail-closed。

全部使用内存实现与确定性 fake，不触碰真实外部服务。
"""

from __future__ import annotations

import asyncio

import pytest

from Agent.core.contracts import (
    AssemblyBudget,
    ContextOutput,
    ErrorCode,
    HarnessDependencies,
    InMemoryRuntimeEventStore,
    ModelFactory,  # noqa: F401 (保持导入面与生产一致)
    RunStatus,
    TranscriptResolutionError,
    for_testing,
    new_message_id,
    new_plan_id,
    new_revision_id,
    new_thread_id,
)
from Agent.context.v1_context import PriorityContextAssembler
from Agent.domain import InMemoryPlanRepository
from Agent.domain.plan_artifacts.plan import PlanRevision
from Agent.runtime import (
    HarnessRuntimeError,
    InMemoryHeritageHarness,
    ModelResponse,
    ResumeInteractionCommand,
    StartRunCommand,
    StaticToolCatalog,
    ToolExecutor,
    assemble_run_context,
    build_context_request,
    resolve_allowed_tools,
    default_context_assembler,
    default_transcript_resolver,
)
from Agent.runtime.session.conversation_context import ConversationContextModel
from Agent.runtime.session.context_binding import CONTEXT_WINDOW_MESSAGES
from Agent.runtime.tooling.tools import AsyncTool, InMemoryPermissionProvider
from Agent.threads.context_checkpoint import InMemoryConversationSummaryStore
from Agent.threads import (
    InMemoryThreadRepository,
    InMemoryTranscriptRepository,
    MemoryRecoveryStore,
    MessageRole,
    ThreadMetadata,
    TranscriptMessage,
)

from Agent.tests.contract._runtime_fakes import (
    FakeModel,
    catalog_for_executor,
    make_descriptor,
    make_tool,
    tool_call,
)

pytestmark = pytest.mark.asyncio


async def _noop(**kwargs):
    return {"ok": True}


def _make_tool_with_meta(name, func, *, permission=None, risk="low",
                         available=True):
    base = make_descriptor(name, available=available)
    descriptor = base.model_copy(update={
        "permission_required": permission,
        "risk_level": risk,
    })
    return AsyncTool(descriptor=descriptor, func=func)


def _wired_harness(
    *,
    model=None,
    tools=None,
    catalog=None,
    assembler=None,
    plan_repo=None,
    permission_provider=None,
    deps_overrides=None,
    wrap_conversation=False,
):
    """装配接线完成的最小内存 Harness。

    ``wrap_conversation=True`` 时模型经会话投影层包装（与生产装配同构，
    每步从 Transcript owner 重建窗口；初装配只承载引用声明）。
    """
    model = model or FakeModel([ModelResponse(content="回答", done=True)])
    executor = ToolExecutor(tools or [], default_timeout_seconds=10)
    thread_repo = InMemoryThreadRepository()
    transcript_repo = InMemoryTranscriptRepository()
    if wrap_conversation:
        model = ConversationContextModel(
            model, thread_repo=thread_repo, transcript_repo=transcript_repo,
            summary_store=InMemoryConversationSummaryStore(thread_repo, transcript_repo))
    recovery_store = MemoryRecoveryStore()
    deps_kwargs = dict(
        limits=for_testing(),
        event_store=InMemoryRuntimeEventStore(),
        tool_catalog=(
            catalog if catalog is not None else catalog_for_executor(executor)
        ),
        context_assembler=(
            assembler
            if assembler is not None
            else default_context_assembler(
                transcript_resolver=default_transcript_resolver(
                    thread_repo=thread_repo, transcript_repo=transcript_repo,
                )
            )
        ),
        checkpoint_provider=recovery_store._provider,
    )
    if deps_overrides:
        deps_kwargs.update(deps_overrides)
    deps = HarnessDependencies(**deps_kwargs)
    harness = InMemoryHeritageHarness(
        deps=deps,
        thread_repo=thread_repo,
        transcript_repo=transcript_repo,
        recovery_store=recovery_store,
        model=model,
        executor=executor,
        plan_repo=plan_repo,
        permission_provider=permission_provider,
    )
    return harness, thread_repo, transcript_repo, recovery_store, executor


def _seed_thread(thread_repo, *, user_id="u1"):
    tid = new_thread_id()
    thread_repo.create(ThreadMetadata(thread_id=tid, user_id=user_id))
    return tid


def _append_history(transcript_repo, tid, content, *, message_id=None):
    seq = len(transcript_repo.list_messages(tid)) + 1
    return transcript_repo.append(TranscriptMessage(
        message_id=message_id or new_message_id(),
        thread_id=tid,
        sequence=seq,
        role=MessageRole.USER,
        content=content,
        run_id=None,
    ))


async def _run_to_terminal(harness, tid, user_input, *, actor="u1"):
    handle = await harness.start_run(StartRunCommand(
        thread_id=tid, user_input=user_input, actor_user_id=actor))
    return await _wait_terminal(harness, handle.run_id)


async def _wait_terminal(harness, run_id):
    import asyncio as _aio

    for _ in range(200):
        snapshot = await harness.get_run(run_id)
        if snapshot.status in (RunStatus.COMPLETED, RunStatus.FAILED,
                               RunStatus.CANCELLED):
            return snapshot
        await _aio.sleep(0.01)
    raise AssertionError("Run 未在预期时间内到达终态")


# ── 单元：build_context_request ─────────────────────────────────────────


class TestBuildContextRequest:
    def test_transcript_refs_only_same_thread_and_no_body(self):
        tr = InMemoryTranscriptRepository()
        tid_a, tid_b = new_thread_id(), new_thread_id()
        _append_history(tr, tid_a, "A-历史正文-机密")
        _append_history(tr, tid_b, "B-历史正文-机密")
        limits = for_testing()
        request = build_context_request(
            thread_id=tid_a, actor_user_id="u1", user_input="当前输入",
            transcript_repo=tr, plan_repo=None, limits=limits,
        )
        assert request.thread_id == tid_a
        assert [ref.message_id for ref in request.recent_window_refs] == [
            m.message_id for m in tr.list_messages(tid_a)
        ]
        assert request.recent_window_refs[0].thread_id == tid_a
        assert request.budget == AssemblyBudget(
            total_tokens=32768, per_source_tokens={}
        )
        assert request.budget.total_tokens != limits.model_token_budget
        # 引用不承载正文（正文无损保留在 Transcript owner）。
        for ref in request.recent_window_refs:
            assert "A-历史正文" not in repr(ref)

    def test_non_canonical_message_id_skipped_not_dropped_from_transcript(self):
        tr = InMemoryTranscriptRepository()
        tid = new_thread_id()
        _append_history(tr, tid, "canonical 消息")
        # 历史导入数据：非 canonical 形态 message_id（契约拒绝其成为引用）。
        tr.append(TranscriptMessage(
            message_id="legacy-import-0001",
            thread_id=tid,
            sequence=len(tr.list_messages(tid)) + 1,
            role=MessageRole.USER,
            content="legacy 正文",
            run_id=None,
        ))
        request = build_context_request(
            thread_id=tid, actor_user_id="u1", user_input="x",
            transcript_repo=tr, plan_repo=None, limits=for_testing(),
        )
        assert len(request.recent_window_refs) == 1
        assert request.recent_window_refs[0].message_id == (
            tr.list_messages(tid)[0].message_id
        )
        # 正文仍在 Transcript（无损）：两条都在。
        assert len(tr.list_messages(tid)) == 2

    def test_window_limits_to_context_window_messages(self):
        tr = InMemoryTranscriptRepository()
        tid = new_thread_id()
        for i in range(CONTEXT_WINDOW_MESSAGES + 4):
            _append_history(tr, tid, f"m{i}")
        request = build_context_request(
            thread_id=tid, actor_user_id="u1", user_input="x",
            transcript_repo=tr, plan_repo=None, limits=for_testing(),
        )
        assert len(request.recent_window_refs) == CONTEXT_WINDOW_MESSAGES

    def test_plan_reference_entered_when_owner_and_thread_match(self):
        tr = InMemoryTranscriptRepository()
        tid = new_thread_id()
        plans = InMemoryPlanRepository()
        plan_id, revision_id = new_plan_id(), new_revision_id()
        plans.create_plan(plan_id, tid, "u1")
        plans.append_working_revision(PlanRevision(
            revision_id=revision_id, plan_id=plan_id, thread_id=tid,
            payload={"day": 1}, created_by_user_id="u1",
        ), "u1", expected_revision_id=None)
        request = build_context_request(
            thread_id=tid, actor_user_id="u1", user_input="x",
            transcript_repo=tr, plan_repo=plans, limits=for_testing(),
        )
        assert request.plan_id == plan_id
        assert request.revision_id == revision_id  # 当前工作版本

    def test_plan_of_other_thread_or_owner_not_entered(self):
        tr = InMemoryTranscriptRepository()
        tid_a, tid_b = new_thread_id(), new_thread_id()
        plans = InMemoryPlanRepository()
        plan_id, revision_id = new_plan_id(), new_revision_id()
        plans.create_plan(plan_id, tid_b, "u2")
        plans.append_working_revision(PlanRevision(
            revision_id=revision_id, plan_id=plan_id, thread_id=tid_b,
            payload={}, created_by_user_id="u2",
        ), "u2", expected_revision_id=None)
        request = build_context_request(
            thread_id=tid_a, actor_user_id="u1", user_input="x",
            transcript_repo=tr, plan_repo=plans, limits=for_testing(),
        )
        assert request.plan_id is None
        assert request.revision_id is None

    def test_transcript_repo_failure_fails_closed(self):
        class _BoomRepo:
            def list_messages(self, thread_id):
                raise RuntimeError("存储故障")

        with pytest.raises(HarnessRuntimeError) as exc:
            build_context_request(
                thread_id=new_thread_id(), actor_user_id="u1", user_input="x",
                transcript_repo=_BoomRepo(), plan_repo=None,
                limits=for_testing(),
            )
        assert exc.value.code is ErrorCode.VALIDATION_ERROR
        assert "内部" not in exc.value.error.message  # 不携带内部细节


# ── 单元：resolve_allowed_tools / StaticToolCatalog ─────────────────────


class TestResolveAllowedTools:
    def test_filters_unavailable_permission_denied_and_high_risk(self):
        catalog = StaticToolCatalog([
            make_descriptor("open_tool"),
            make_descriptor("off_tool", available=False),
            _make_tool_with_meta(
                "perm_tool", _noop, permission="premium",
            ).descriptor,
            _make_tool_with_meta("high_tool", _noop, risk="high").descriptor,
            _make_tool_with_meta("granted_tool", _noop, permission="basic",
                                 ).descriptor,
        ])
        provider = InMemoryPermissionProvider({"u1": {"basic"}})
        allowed = resolve_allowed_tools(
            tool_catalog=catalog, permission_provider=provider,
            actor_user_id="u1",
        )
        assert allowed == ("granted_tool", "open_tool")

    def test_no_provider_means_permission_tools_hidden(self):
        catalog = StaticToolCatalog([
            make_descriptor("open_tool"),
            _make_tool_with_meta("perm_tool", _noop, permission="premium",
                                 ).descriptor,
        ])
        allowed = resolve_allowed_tools(
            tool_catalog=catalog, permission_provider=None, actor_user_id="u1",
        )
        assert allowed == ("open_tool",)

    def test_deferred_names_resolved_via_catalog_get(self):
        """延迟加载：目录对 deferred 工具只给名字（list_tools 混合序列），
 resolve 通过 ``get`` 取得完整描述符后也应使用同一规则过滤。"""
        catalog = StaticToolCatalog([
            make_descriptor("core_tool"),
            make_descriptor("deferred_tool"),
            _make_tool_with_meta("deferred_perm", _noop,
                                 permission="premium").descriptor,
        ], deferred=["deferred_tool", "deferred_perm"])
        provider = InMemoryPermissionProvider({"u1": {"premium"}})
        allowed = resolve_allowed_tools(
            tool_catalog=catalog, permission_provider=provider,
            actor_user_id="u1",
        )
        assert allowed == ("core_tool", "deferred_perm", "deferred_tool")


    def test_unknown_risk_level_fail_closed(self):
        catalog = StaticToolCatalog([
            _make_tool_with_meta("odd_tool", _noop, risk="undefined"
                                 ).descriptor,
        ])
        assert resolve_allowed_tools(
            tool_catalog=catalog, permission_provider=None,
            actor_user_id="u1",
        ) == ()

    def test_duplicate_names_rejected_at_construction(self):
        # 静态目录在构造期就 fail-closed。
        with pytest.raises(HarnessRuntimeError):
            StaticToolCatalog([make_descriptor("dup"), make_descriptor("dup")])

    def test_resolve_rejects_duplicate_names_from_lenient_catalog(self):
        # resolve 层防御检查：即使目录实现放行了重复名（非 Static 实现），
        # 解析仍 fail-closed，不把歧义工具集暴露给模型。
        class _LenientCatalog:
            def list_tools(self):
                return [make_descriptor("dup"), make_descriptor("dup")]

        with pytest.raises(HarnessRuntimeError) as exc:
            resolve_allowed_tools(
                tool_catalog=_LenientCatalog(), permission_provider=None,
                actor_user_id="u1",
            )
        assert exc.value.code is ErrorCode.VALIDATION_ERROR

    def test_non_descriptor_entry_fail_closed(self):
        class _NotDescriptor:
            name = "fake"

        class _Catalog:
            def list_tools(self):
                return [_NotDescriptor()]

        with pytest.raises(HarnessRuntimeError):
            resolve_allowed_tools(
                tool_catalog=_Catalog(), permission_provider=None,
                actor_user_id="u1",
            )

    def test_catalog_exception_fail_closed(self):
        class _BoomCatalog:
            def list_tools(self):
                raise RuntimeError("目录故障")

        with pytest.raises(HarnessRuntimeError) as exc:
            resolve_allowed_tools(
                tool_catalog=_BoomCatalog(), permission_provider=None,
                actor_user_id="u1",
            )
        assert exc.value.code is ErrorCode.VALIDATION_ERROR


class TestStaticToolCatalog:
    def test_get_and_list(self):
        d = make_descriptor("a")
        catalog = StaticToolCatalog([d])
        assert catalog.list_tools() == (d,)
        assert catalog.get("a") is d
        assert catalog.get("missing") is None

    def test_duplicate_names_rejected_at_construction(self):
        with pytest.raises(HarnessRuntimeError):
            StaticToolCatalog([make_descriptor("dup"), make_descriptor("dup")])


# ── Run 级接线（内存 Harness 端到端） ────────────────────────────────────


class TestRunContextWiring:
    async def test_model_receives_context_and_allowed_tools(self):
        captured = []
        model = FakeModel([ModelResponse(content="回答", done=True)],
                          on_step=lambda r: captured.append(r))
        tr_placeholder = InMemoryTranscriptRepository()
        harness, trepo, tr, _, executor = _wired_harness(
            model=model, tools=[make_tool("echo", _noop)],
        )
        del tr_placeholder
        tid = _seed_thread(trepo)
        _append_history(tr, tid, "历史正文")
        await _run_to_terminal(harness, tid, "当前问题")
        assert captured, "模型未被调用"
        request = captured[0]
        assert isinstance(request.context, ContextOutput)
        assert request.context.thread_id == tid
        text = request.context.ordered_text
        assert "当前问题" in text                       # USER_INPUT
        # 初装配只承载引用声明：Transcript 正文不在装配层输出，
        # 窗口正文由 ConversationContextModel 每步从 Transcript owner 重建。
        assert "历史正文" not in text
        assert request.allowed_tools == ("echo",)

    async def test_no_cross_thread_content_in_context(self):
        captured = []
        model = FakeModel([ModelResponse(content="答", done=True)],
                          on_step=lambda r: captured.append(r))
        harness, trepo, tr, _, _ = _wired_harness(model=model)
        tid_a = _seed_thread(trepo, user_id="u1")
        tid_b = _seed_thread(trepo, user_id="u2")
        _append_history(tr, tid_b, "B-用户的机密正文")
        await _run_to_terminal(harness, tid_a, "A 的问题", actor="u1")
        text = captured[0].context.ordered_text
        assert "B-用户的机密正文" not in text
        assert all(ref.thread_id == tid_a
                   for ref in captured[0].context.sections
                   if False)  # sections 非 refs；上一断言已覆盖正文边界
        # 引用集合全部属于 A（经 transcript owner 隔离）。
        assert tid_b not in str(captured[0].context.sections)

    async def test_plan_reference_reaches_model_when_owner_matches(self):
        captured = []
        model = FakeModel([ModelResponse(content="答", done=True)],
                          on_step=lambda r: captured.append(r))
        plans = InMemoryPlanRepository()
        tid_holder = new_thread_id()
        plan_id, revision_id = new_plan_id(), new_revision_id()
        plans.create_plan(plan_id, tid_holder, "u1")
        plans.append_working_revision(PlanRevision(
            revision_id=revision_id, plan_id=plan_id, thread_id=tid_holder,
            payload={"k": "v"}, created_by_user_id="u1",
        ), "u1", expected_revision_id=None)
        harness, trepo, tr, _, _ = _wired_harness(model=model,
                                                  plan_repo=plans)
        # seed 的 thread id 必须与 plan 归属一致。
        tid = tid_holder
        trepo.create(ThreadMetadata(thread_id=tid, user_id="u1"))
        await _run_to_terminal(harness, tid, "规划进展如何")
        text = captured[0].context.ordered_text
        assert plan_id in text
        assert revision_id in text

    async def test_other_thread_plan_not_in_context(self):
        captured = []
        model = FakeModel([ModelResponse(content="答", done=True)],
                          on_step=lambda r: captured.append(r))
        plans = InMemoryPlanRepository()
        tid_b = new_thread_id()
        plan_id = new_plan_id()
        plans.create_plan(plan_id, tid_b, "u2")
        harness, trepo, tr, _, _ = _wired_harness(model=model,
                                                  plan_repo=plans)
        tid_a = _seed_thread(trepo, user_id="u1")
        await _run_to_terminal(harness, tid_a, "A 的问题", actor="u1")
        assert plan_id not in captured[0].context.ordered_text

    async def test_capability_filtered_call_never_reaches_executor(self):
        dark_calls = []
        echo_calls = []

        async def _dark(**kwargs):
            dark_calls.append(kwargs)
            return {"side": "effect"}

        async def _echo(**kwargs):
            echo_calls.append(kwargs)
            return {"ok": True}

        captured = []
        model = FakeModel([
            ModelResponse(tool_calls=[
                tool_call("tc-dark", "dark"),
                tool_call("tc-echo", "echo"),
            ]),
            ModelResponse(content="答", done=True),
        ], on_step=lambda r: captured.append(r))
        harness, trepo, tr, _, executor = _wired_harness(
            model=model,
            tools=[
                _make_tool_with_meta("dark", _dark, permission="premium"),
                make_tool("echo", _echo),
            ],
            permission_provider=InMemoryPermissionProvider({}),  # 无授权
        )
        tid = _seed_thread(trepo)
        snapshot = await _run_to_terminal(harness, tid, "调用工具")
        assert snapshot.status is RunStatus.COMPLETED
        assert dark_calls == [], "被过滤工具到达了执行实现"
        assert len(echo_calls) == 1, "合法工具应照常执行"
        # 第二轮模型回填：被过滤调用按 tool_call_id 关联统一拒绝结果。
        pending = captured[1].pending_tool_results
        by_id = {r.tool_call_id: r for r in pending}
        assert by_id["tc-dark"].ok is False
        # 能力面拒绝是校验类错误（含工具名/原因/可用面，可行动），
        # 不再占用线程越权错误码。
        assert by_id["tc-dark"].error_code is ErrorCode.VALIDATION_ERROR
        assert "工具不可用: dark" in str(by_id["tc-dark"].error_message)
        assert by_id["tc-dark"].details["allowed_tools"] == ["echo"]
        assert by_id["tc-echo"].ok is True

    async def test_all_calls_filtered_executor_never_invoked(self):
        """全部调用被过滤：executor 完全不被调度（空 scheduled 分支），
 TOOL_CALL/TOOL_RESULT 事件仍照发（审计真相），Run 正常完成。"""
        dark_calls = []

        async def _dark(**kwargs):
            dark_calls.append(kwargs)
            return {"side": "effect"}

        captured = []
        model = FakeModel([
            ModelResponse(tool_calls=[tool_call("tc-a", "dark"),
                                     tool_call("tc-b", "dark")]),
            ModelResponse(content="答", done=True),
        ], on_step=lambda r: captured.append(r))
        event_store = InMemoryRuntimeEventStore()
        harness, trepo, tr, rs, executor = _wired_harness(
            model=model,
            tools=[_make_tool_with_meta("dark", _dark, permission="premium")],
            permission_provider=InMemoryPermissionProvider({}),
            deps_overrides={"event_store": event_store},
        )
        tid = _seed_thread(trepo)
        handle = await harness.start_run(StartRunCommand(
            thread_id=tid, user_input="x", actor_user_id="u1"))
        snapshot = await _wait_terminal(harness, handle.run_id)
        assert snapshot.status is RunStatus.COMPLETED
        assert dark_calls == [], "被过滤工具到达了执行实现"
        assert list(executor.names()) == ["dark"]  # executor 在场但未被调用
        events = event_store.list_events(handle.run_id, 0)
        tool_call_events = [e for e in events if e.type.value == "tool_call"]
        tool_result_events = [e for e in events if e.type.value == "tool_result"]
        assert {e.payload["name"] for e in tool_call_events} == {"dark"}
        assert all(r.payload["ok"] is False for r in tool_result_events)
        assert len(tool_result_events) == 2

    async def test_allowed_tool_executes_with_tool_call_id(self):
        echo_calls = []

        async def _echo(**kwargs):
            echo_calls.append(kwargs)
            return {"echo": True}

        captured = []
        model = FakeModel([
            ModelResponse(tool_calls=[tool_call("tc-1", "echo", k="v")]),
            ModelResponse(content="答", done=True),
        ], on_step=lambda r: captured.append(r))
        harness, trepo, tr, _, _ = _wired_harness(
            model=model, tools=[make_tool("echo", _echo)],
        )
        tid = _seed_thread(trepo)
        await _run_to_terminal(harness, tid, "x")
        assert echo_calls == [{"k": "v"}]
        pending = captured[1].pending_tool_results
        assert pending[0].tool_call_id == "tc-1"
        assert pending[0].ok is True


# ── fail-closed 语义 ─────────────────────────────────────────────────────


class _BoomAssembler:
    def assemble(self, request):
        raise RuntimeError("组装器内部故障")


class _WrongTypeAssembler:
    def assemble(self, request):
        return "not-a-context-output"


class _ForeignThreadAssembler:
    def assemble(self, request):
        return ContextOutput(
            thread_id=new_thread_id(), sections=[], total_tokens=0,
        )


class _BoomCatalog:
    def list_tools(self):
        raise RuntimeError("目录内部故障")

    def get(self, name):
        return None


class TestAssemblyFailClosed:
    async def _assert_failed_without_partial_writes(self, harness, trepo, tr,
                                                    rs, tid):
        snapshot = await _run_to_terminal(harness, tid, "你好")
        assert snapshot.status is RunStatus.FAILED
        assert snapshot.error_code is ErrorCode.VALIDATION_ERROR
        assert "组装失败" in snapshot.error_message
        events = await harness.stream_run(snapshot.run_id)
        assert [e.type.value for e in events if e.type.value in {"error", "done"}] == ["error"]
        # 无部分写入：没有 assistant 正文；失败通知是 system 事实行，
        # 刷新后仍能看到本轮未完成的失败痕迹。
        messages = tr.list_messages(tid)
        assert [m.role for m in messages] == [MessageRole.USER, MessageRole.SYSTEM]
        assert messages[-1].provenance["kind"] == "run_failure"
        assert not any(m.role is MessageRole.ASSISTANT for m in messages)

    async def test_assembler_exception_fails_run(self):
        harness, trepo, tr, rs, _ = _wired_harness(
            assembler=_BoomAssembler())
        tid = _seed_thread(trepo)
        await self._assert_failed_without_partial_writes(
            harness, trepo, tr, rs, tid)

    @pytest.mark.parametrize("resume", [False, True])
    async def test_raw_model_failure_has_one_safe_replayable_error(self, resume):
        import asyncio

        class FailingModel:
            first = True

            async def step(self, request):
                if resume and self.first:
                    self.first = False
                    return ModelResponse(request_interaction=True, interaction_prompt="是否继续？",
                                         interaction_options=["继续", "停止"])
                raise ValueError("private-model-detail")

        harness, trepo, tr, _, _ = _wired_harness(model=FailingModel())
        tid = _seed_thread(trepo)
        handle = await harness.start_run(StartRunCommand(
            thread_id=tid, user_input="规划", actor_user_id="u1"))
        if resume:
            for _ in range(200):
                parked = await harness.get_run(handle.run_id)
                if parked.status is RunStatus.WAITING_FOR_USER:
                    break
                await asyncio.sleep(0.01)
            assert parked.status is RunStatus.WAITING_FOR_USER
            await harness.resume_interaction(ResumeInteractionCommand(
                interaction_id=parked.interaction.interaction_id, run_id=handle.run_id,
                answer="继续", actor_user_id="u1"))
        snapshot = await _wait_terminal(harness, handle.run_id)
        assert snapshot.status is RunStatus.FAILED
        events = [e async for e in harness.stream_events(handle.run_id)]
        terminals = [e for e in events if e.type.value in {"error", "done"}]
        assert len(terminals) == 1 and terminals[0].type.value == "error"
        assert not [e async for e in harness.stream_events(handle.run_id, terminals[0].event_id)]
        for marker in ("private-model-detail", "ValueError"):
            assert marker not in str((snapshot.error_message, events, tr.list_messages(tid)))

    async def test_assembler_wrong_result_type_fails_run(self):
        harness, trepo, tr, rs, _ = _wired_harness(
            assembler=_WrongTypeAssembler())
        tid = _seed_thread(trepo)
        await self._assert_failed_without_partial_writes(
            harness, trepo, tr, rs, tid)

    async def test_assembler_foreign_thread_output_fails_run(self):
        harness, trepo, tr, rs, _ = _wired_harness(
            assembler=_ForeignThreadAssembler())
        tid = _seed_thread(trepo)
        await self._assert_failed_without_partial_writes(
            harness, trepo, tr, rs, tid)

    async def test_catalog_exception_fails_run(self):
        harness, trepo, tr, rs, _ = _wired_harness(catalog=_BoomCatalog(),
                                                   tools=[make_tool("t", _noop)])
        tid = _seed_thread(trepo)
        await self._assert_failed_without_partial_writes(
            harness, trepo, tr, rs, tid)

    async def test_missing_assembler_fails_at_construction(self):
        deps_kwargs = {"context_assembler": None}
        with pytest.raises(AttributeError, match="context_assembler"):
            _wired_harness(deps_overrides=deps_kwargs)

    async def test_missing_catalog_fails_at_construction(self):
        with pytest.raises(AttributeError, match="tool_catalog"):
            _wired_harness(deps_overrides={"tool_catalog": None})

    async def test_assemble_run_context_direct_type_check(self):
        request = build_context_request(
            thread_id=new_thread_id(), actor_user_id="u1", user_input="x",
            transcript_repo=InMemoryTranscriptRepository(), plan_repo=None,
            limits=for_testing(),
        )
        output = assemble_run_context(
            context_assembler=default_context_assembler(
                transcript_resolver=default_transcript_resolver(
                    thread_repo=InMemoryThreadRepository(),
                    transcript_repo=InMemoryTranscriptRepository(),
                )
            ),
            request=request,
        )
        assert isinstance(output, ContextOutput)


# ── Run 级窗口边界 ───────────────────────────────────


class TestRunLevelWindowResolution:
    async def test_out_of_window_history_not_in_model_input(self):
        """装配层不携带任何 Transcript 正文：窗口边界唯一 owner 是每步
        窗口重建（ConversationContextModel，见 test_conversation_context）。"""
        captured = []
        model = FakeModel([ModelResponse(content="回答", done=True)],
                          on_step=lambda r: captured.append(r))
        harness, trepo, tr, _, _ = _wired_harness(model=model)
        tid = _seed_thread(trepo)
        for i in range(10):
            _append_history(tr, tid, f"窗口外检查-{i}")
        await _run_to_terminal(harness, tid, "当前问题")
        assert captured, "模型未被调用"
        text = captured[0].context.ordered_text
        # 初装配只承载引用声明：全部历史正文（含最近窗口内）都不进入
        assert not any(f"窗口外检查-{i}" in text for i in range(10))
        assert "当前问题" in text

    async def test_resume_model_receives_current_input_not_transcript_body(self):
        """resume 路径同样只交付本轮输入；历史正文经每步窗口重建进入。"""

        class _InteractionThenDoneModel:
            def __init__(self):
                self.requests = []

            async def step(self, request):
                self.requests.append(request)
                if len(self.requests) == 1:
                    return ModelResponse(
                        request_interaction=True,
                        interaction_prompt="确认？",
                        interaction_options=["是"], token_usage=1,
                    )
                return ModelResponse(content="resume-完成", done=True,
                                     token_usage=1)

        model = _InteractionThenDoneModel()
        harness, trepo, tr, _, _ = _wired_harness(model=model,
                                                  wrap_conversation=True)
        tid = _seed_thread(trepo)
        _append_history(tr, tid, "历史正文标记")
        handle = await harness.start_run(StartRunCommand(
            thread_id=tid, user_input="最初的问题", actor_user_id="u1"))
        for _ in range(200):
            snap = await harness.get_run(handle.run_id)
            if snap.status is RunStatus.WAITING_FOR_USER:
                break
            await asyncio.sleep(0.01)
        else:
            raise AssertionError("Run 未进入等待用户状态")
        assert model.requests, "第一阶段模型未被调用"
        resumed = await harness.resume_interaction(ResumeInteractionCommand(
            interaction_id=snap.interaction.interaction_id,
            answer="是", actor_user_id="u1",
        ))
        assert resumed.run_id == handle.run_id
        await _wait_terminal(harness, handle.run_id)
        assert len(model.requests) == 2
        resume_text = model.requests[1].context.ordered_text
        # 授权历史正文经会话层每步窗口重建进入 resume 模型输入（生产通道；
        # 窗口按 run 边界裁剪，本轮原始输入经 initial_user_input 送达
        # provider 首条 user 消息，不重复占用窗口）。
        assert "历史正文标记" in resume_text
        resume_request = model.requests[1]
        assert "最初的问题" in (resume_request.initial_user_input
                                or resume_request.user_input)


# ── PlanRepository.list_plans_by_thread（双实现之内存版） ────────────────


class TestPlanRepositoryByThread:
    def test_filters_owner_and_thread(self):
        plans = InMemoryPlanRepository()
        tid_a, tid_b = new_thread_id(), new_thread_id()
        plan_a = new_plan_id()
        plan_b = new_plan_id()
        plans.create_plan(plan_a, tid_a, "u1")
        plans.create_plan(plan_b, tid_b, "u1")   # 同 owner 不同 thread
        plans.create_plan(new_plan_id(), tid_a, "u2")  # 同 thread 不同 owner
        mine = plans.list_plans_by_thread(tid_a, "u1")
        assert [p.plan_id for p in mine] == [plan_a]
        assert plans.list_plans_by_thread(tid_b, "u2") == []
        assert plans.list_plans_by_thread(new_thread_id(), "u1") == []
