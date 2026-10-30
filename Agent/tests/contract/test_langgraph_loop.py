# -*- coding: utf-8 -*-
"""受控循环的 LangGraph 承载契约（B07-C23）。

固化「执行现场」语义：interaction 挂起即随 durable checkpoint 固化；resume
从挂起点恢复**同一轮执行**——挂起前的模型步/工具轮不重放、计数与活动墙钟
跨恢复连续；现场缺失/已终结时 resume fail-closed。使用确定性 fake
model/tool，绝不调用真实模型或外部服务。
"""

from __future__ import annotations

import asyncio

import pytest
from langgraph.checkpoint.memory import InMemorySaver

from Agent.core.contracts import (
    ErrorCode,
    EventType,
    InMemoryRuntimeEventStore,
    RunStatus,
    for_testing,
)
from Agent.runtime import (
    ControlledLoop,
    HarnessRuntimeError,
    ModelResponse,
    RuntimeEventProjector,
    ToolExecutor,
)

from _runtime_fakes import FakeModel, make_tool, tool_call
from Agent.runtime.loop.graph_loop import interaction_from_value


def _make_loop(
    model,
    tools=None,
    *,
    limits=None,
    is_cancelled=None,
    checkpointer=None,
):
    store = InMemoryRuntimeEventStore()
    projector = RuntimeEventProjector(store)
    executor = ToolExecutor(tools or [], default_timeout_seconds=10)
    loop = ControlledLoop(
        model=model,
        executor=executor,
        projector=projector,
        limits=limits or for_testing(),
        is_cancelled=is_cancelled or (lambda: False),
        checkpointer=checkpointer or InMemorySaver(),
    )
    return loop, store


def _types(store, run_id="r1"):
    return [e.type for e in store.list_events(run_id)]


class TestInteractionSuspendResume:
    def test_suspend_then_resume_continues_same_execution(self):
        seen: list[str] = []
        model = FakeModel(
            [
                ModelResponse(
                    request_interaction=True,
                    interaction_prompt="出发地？",
                    interaction_options=["西安", "其他"],
                    token_usage=3,
                ),
                ModelResponse(content="已按西安安排", done=True, token_usage=4),
            ],
            on_step=lambda req: seen.append(req.user_input),
        )
        loop, store = _make_loop(model)

        first = asyncio.run(
            loop.run(run_id="r1", thread_id="t1", user_input="帮我规划")
        )
        assert first.status is RunStatus.WAITING_FOR_USER
        assert first.interaction is not None
        assert first.interaction.prompt == "出发地？"
        assert first.interaction.options == ["西安", "其他"]
        assert first.model_steps == 1
        assert first.total_tokens == 3

        second = asyncio.run(
            loop.run(run_id="r1", thread_id="t1", user_input="", resume_answer="西安")
        )
        assert second.status is RunStatus.COMPLETED
        assert second.content == "已按西安安排"
        # 现场延续：计数跨恢复累计；挂起前的模型步不重放（答案作为下一
        # 模型步输入，而非「新一轮执行」）。
        assert second.model_steps == 2
        assert second.total_tokens == 7
        assert model.steps_taken == 2
        assert seen == ["帮我规划", "西安"]
        # 挂起请求只投影一次：恢复不重发交互事件，终态为 done。
        types = _types(store)
        assert types.count(EventType.INTERACTION_REQUEST) == 1
        assert types[-1] is EventType.DONE

    def test_resume_keeps_tool_round_site(self):
        executed: list[dict] = []

        async def _weather(**kwargs):
            executed.append(kwargs)
            return {"city": "西安", "temp": 20}

        captured = []
        model = FakeModel(
            [
                ModelResponse(
                    tool_calls=[tool_call("c1", "weather", city="西安")],
                    token_usage=2,
                ),
                ModelResponse(
                    request_interaction=True,
                    interaction_prompt="确认行程？",
                    token_usage=1,
                ),
                ModelResponse(content="完成", done=True, token_usage=1),
            ],
            on_step=lambda req: captured.append(req),
        )
        loop, store = _make_loop(model, [make_tool("weather", _weather)])

        first = asyncio.run(
            loop.run(run_id="r1", thread_id="t1", user_input="查天气")
        )
        assert first.status is RunStatus.WAITING_FOR_USER
        assert first.tool_rounds == 1
        assert first.model_steps == 2

        second = asyncio.run(
            loop.run(run_id="r1", thread_id="t1", user_input="", resume_answer="确认")
        )
        assert second.status is RunStatus.COMPLETED
        # 工具轮跨恢复连续：未重置、未重放（工具只执行一次）。
        assert second.tool_rounds == 1
        assert second.model_steps == 3
        assert executed == [{"city": "西安"}]
        # 恢复轮仍携带挂起前那一轮的精确调用信封与结果（现场不丢）。
        resumed = captured[2]
        assert resumed.user_input == "确认"
        assert [r.tool_call_id for r in resumed.pending_tool_results] == ["c1"]
        assert [c.tool_call_id for c in resumed.prior_tool_calls] == ["c1"]

    def test_checkpoint_site_is_run_scoped(self):
        """执行现场按 Run 隔离：另一个 Run 不能借用别人的挂起现场。"""
        model = FakeModel(
            [
                ModelResponse(request_interaction=True, interaction_prompt="问1"),
                ModelResponse(content="答1", done=True),
            ]
        )
        loop, _ = _make_loop(model)
        first = asyncio.run(
            loop.run(run_id="r1", thread_id="t1", user_input="a")
        )
        assert first.status is RunStatus.WAITING_FOR_USER
        with pytest.raises(HarnessRuntimeError) as exc:
            asyncio.run(
                loop.run(run_id="r2", thread_id="t1", user_input="b", resume_answer="答")
            )
        assert exc.value.code is ErrorCode.CHECKPOINT_FAILURE

    def test_resume_preserves_prior_qa_history(self):
        """B07-C26：多轮条件收集时，此前问答必须随 resume 保留在模型上下文。

        缺陷实证（B07-C26 真实测量，两处独立缺陷）：
        ① ``ask_user`` 节点把 resume 答案写进 ``user_input`` **覆盖**原
           输入，而 provider 只把 ``user_input`` 拼成单条 user 消息——
           第 2 轮起模型看不到此前答案，重复追问同一问题（实测 3 轮全在
           问「出发城市」，最终撞 ``max_model_steps`` 失败）；
        ② 首版修复把问答对角色写反（question 标成 user、answer 标成
           assistant）且把 ``user_input`` 排在历史之前——模型以为「用户
           在问我」，仍然重复追问（实测修复后第 3 轮重复问天数）。

        本条契约同时锁死两处：历史按时间序透传，且原始输入不丢。
        """
        captured = []
        model = FakeModel(
            [
                ModelResponse(
                    request_interaction=True, interaction_prompt="出发地？",
                    token_usage=1,
                ),
                ModelResponse(
                    request_interaction=True, interaction_prompt="几天？",
                    token_usage=1,
                ),
                ModelResponse(content="完成", done=True, token_usage=1),
            ],
            on_step=lambda req: captured.append(req),
        )
        loop, _ = _make_loop(model)

        asyncio.run(loop.run(run_id="r1", thread_id="t1", user_input="帮我规划"))
        asyncio.run(loop.run(run_id="r1", thread_id="t1", user_input="",
                             resume_answer="西安"))
        asyncio.run(loop.run(run_id="r1", thread_id="t1", user_input="",
                             resume_answer="3天"))

        # 首轮：尚无历史。
        assert captured[0].interaction_history == ()
        # 第 2 轮：带第 1 轮问答。
        assert captured[1].interaction_history == (("出发地？", "西安"),)
        # 第 3 轮：两轮问答都在，且按时间序。
        assert captured[2].interaction_history == (
            ("出发地？", "西安"),
            ("几天？", "3天"),
        )
        # 当前输入仍是最近一次答案（不被历史挤掉）。
        assert captured[2].user_input == "3天"
        # 原始输入全程保留：``user_input`` 被答案改写后，首条 user 消息
        # 仍要靠它还原（provider 侧据此拼装）。
        assert [c.initial_user_input for c in captured] == ["帮我规划"] * 3
        assert captured[0].user_input == "帮我规划"


class TestResumeFailClosed:
    def test_resume_without_execution_site_fails_closed(self):
        model = FakeModel([ModelResponse(content="x", done=True)])
        loop, _ = _make_loop(model)
        with pytest.raises(HarnessRuntimeError) as exc:
            asyncio.run(
                loop.run(run_id="r1", thread_id="t1", user_input="x", resume_answer="确认")
            )
        assert exc.value.code is ErrorCode.CHECKPOINT_FAILURE

    def test_resume_after_terminal_fails_closed(self):
        model = FakeModel([ModelResponse(content="x", done=True)])
        loop, _ = _make_loop(model)
        done = asyncio.run(loop.run(run_id="r1", thread_id="t1", user_input="x"))
        assert done.status is RunStatus.COMPLETED
        with pytest.raises(HarnessRuntimeError) as exc:
            asyncio.run(
                loop.run(run_id="r1", thread_id="t1", user_input="x", resume_answer="确认")
            )
        assert exc.value.code is ErrorCode.CHECKPOINT_FAILURE


class TestWallClockAcrossPause:
    def test_human_pause_does_not_consume_wall_clock_budget(self):
        """Run 墙钟衡量活动执行时间：等用户思考的时长在 resume 时顺延。

        若把挂起等待计入 Run 预算，用户点选答超过墙钟即会让 Run 在恢复的
        第一步直接失败——与「agent 主动问、用户点选答」的交互语义冲突。
        """
        limits = for_testing().model_copy(
            update={"wall_clock_deadline_seconds": 1}
        )
        model = FakeModel(
            [
                ModelResponse(request_interaction=True, interaction_prompt="确认？"),
                ModelResponse(content="好", done=True),
            ]
        )
        loop, _ = _make_loop(model, limits=limits)

        async def _scenario():
            first = await loop.run(run_id="r1", thread_id="t1", user_input="规划")
            assert first.status is RunStatus.WAITING_FOR_USER
            await asyncio.sleep(1.4)  # 超过 1s 墙钟预算的「人类思考」时间
            return await loop.run(
                run_id="r1", thread_id="t1", user_input="", resume_answer="确认"
            )

        assert asyncio.run(_scenario()).status is RunStatus.COMPLETED

    def test_limits_still_apply_after_resume(self):
        """限制跨恢复生效（不因现场延续而失效，也不被重置）。"""
        limits = for_testing().model_copy(update={"max_model_steps": 2})
        model = FakeModel(
            [
                ModelResponse(request_interaction=True, interaction_prompt="确认？"),
                ModelResponse(content="还没完", done=False, token_usage=1),
                ModelResponse(done=True, token_usage=1),
            ]
        )
        loop, _ = _make_loop(model, limits=limits)

        async def _scenario():
            first = await loop.run(run_id="r1", thread_id="t1", user_input="规划")
            assert first.status is RunStatus.WAITING_FOR_USER
            return await loop.run(
                run_id="r1", thread_id="t1", user_input="", resume_answer="确认"
            )

        result = asyncio.run(_scenario())
        assert result.status is RunStatus.FAILED
        # 模型步数是**执行上限**，不是"Run 已结束"——真机诊断曾被旧码误导
        assert result.error.code is ErrorCode.RUN_LIMIT_EXCEEDED
        assert model.steps_taken == 2  # 上限在恢复后的第 3 步生效


class TestCancellationThroughGraph:
    def test_cancel_before_first_step_wins(self):
        model = FakeModel([ModelResponse(content="x", done=True)])
        loop, store = _make_loop(model, is_cancelled=lambda: True)
        result = asyncio.run(loop.run(run_id="r1", thread_id="t1", user_input="x"))
        assert result.status is RunStatus.CANCELLED
        assert result.error.code is ErrorCode.RUN_CANCELLED
        assert model.steps_taken == 0  # 取消优先于模型调用
        assert EventType.ERROR in _types(store)

    def test_cancel_after_suspend_wins_over_resume(self):
        flags = {"cancelled": False}
        model = FakeModel(
            [
                ModelResponse(request_interaction=True, interaction_prompt="确认？"),
                ModelResponse(content="好", done=True),
            ]
        )
        loop, _ = _make_loop(model, is_cancelled=lambda: flags["cancelled"])
        first = asyncio.run(loop.run(run_id="r1", thread_id="t1", user_input="a"))
        assert first.status is RunStatus.WAITING_FOR_USER

        flags["cancelled"] = True
        second = asyncio.run(
            loop.run(run_id="r1", thread_id="t1", user_input="", resume_answer="确认")
        )
        assert second.status is RunStatus.CANCELLED
        assert second.error.code is ErrorCode.RUN_CANCELLED
        # 取消在恢复后的第一个模型步之前生效：模型未被再次调用。
        assert model.steps_taken == 1

    # ── B07-C22 二期：ask_user 呈现元数据与交互轮数上限 ────────────────

    def test_interaction_metadata_roundtrip_and_event_payload(self):
        model = FakeModel([
            ModelResponse(
                request_interaction=True,
                interaction_prompt="想覆盖哪些主题？",
                interaction_options=["民俗", "戏曲"],
                interaction_multi_select=True,
                interaction_allow_free_text=False,
                # B07-C28：规划字段声明须随挂起现场一并保存——resume 端点
                # 正是从 Run 快照读它来决定把答案写进草稿的哪一栏。
                interaction_field="interests",
            ),
            ModelResponse(content="已记录", done=True),
        ])
        loop, store = _make_loop(model)

        first = asyncio.run(
            loop.run(run_id="r1", thread_id="t1", user_input="规划")
        )
        assert first.status is RunStatus.WAITING_FOR_USER
        assert first.interaction.multi_select is True
        assert first.interaction.allow_free_text is False
        assert first.interaction.field == "interests"
        payload = next(
            e.payload for e in store.list_events("r1")
            if e.type is EventType.INTERACTION_REQUEST
        )
        assert payload["multi_select"] is True
        assert payload["allow_free_text"] is False
        assert payload["field"] == "interests"

        second = asyncio.run(
            loop.run(run_id="r1", thread_id="t1", user_input="", resume_answer="民俗")
        )
        assert second.status is RunStatus.COMPLETED

    # ── B07-C28：交互现场新增 field 的还原（含存量现场） ────────────────

    def test_interaction_field_survives_dict_roundtrip(self):
        rebuilt = interaction_from_value({
            "interaction_id": "i1", "run_id": "r1", "thread_id": "t1",
            "type": "clarification", "prompt": "问", "options": [],
            "field": "travel_mode",
        })
        assert rebuilt.field == "travel_mode"

    def test_interaction_field_absent_in_legacy_payload_reads_empty(self):
        """B07-C28 之前挂起的 Run，其 ``pending_interaction`` JSON 无
        ``field`` 键——须按「未声明」读出，不得 KeyError 丢现场。"""
        rebuilt = interaction_from_value({
            "interaction_id": "i1", "run_id": "r1", "thread_id": "t1",
            "type": "clarification", "prompt": "问", "options": ["a"],
        })
        assert rebuilt.field == ""

    def test_interaction_per_run_limit_blocks_ninth_request(self):
        # 上限 8：第 1~8 次挂起成功；第 9 次请求在挂起前被拦截（不产生
        # 半挂起状态），Run 落 FAILED。计数随 checkpoint 跨恢复延续。
        model = FakeModel(
            [ModelResponse(
                request_interaction=True, interaction_prompt=f"问{i}",
            ) for i in range(9)]
            + [ModelResponse(content="完成", done=True)]
        )
        loop, store = _make_loop(
            model,
            # 默认测试限制 max_model_steps=8 会先于交互上限触发——放大
            # 模型步上限，专测交互轮数上限本身。
            limits=for_testing().model_copy(update={"max_model_steps": 32}),
        )

        # 第 1 次：普通输入发起；第 2~8 次：resume 后模型再次请求交互。
        for i in range(8):
            first = asyncio.run(loop.run(
                run_id="r1", thread_id="t1",
                user_input="a" if i == 0 else "",
                resume_answer=None if i == 0 else "答",
            ))
            assert first.status is RunStatus.WAITING_FOR_USER, i
        # 第 9 次交互请求：model_step 挂起分支上限拦截。
        ninth = asyncio.run(
            loop.run(run_id="r1", thread_id="t1", user_input="", resume_answer="答")
        )
        assert ninth.status is RunStatus.FAILED
        assert "交互轮数上限" in ninth.error.error.message
        # 第 9 次请求未挂起：交互事件恰好 8 个。
        types = _types(store, "r1")
        assert types.count(EventType.INTERACTION_REQUEST) == 8


class TestGraphProjectionSemantics:
    def test_streaming_sink_deltas_are_not_duplicated(self):
        def _emit(request):
            assert request.stream_sink is not None
            request.stream_sink("第一段")
            request.stream_sink("第二段")

        model = FakeModel(
            [ModelResponse(content="第一段第二段", done=True, streamed=True)],
            on_step=_emit,
        )
        loop, store = _make_loop(model)
        result = asyncio.run(loop.run(run_id="r1", thread_id="t1", user_input="x"))
        assert result.status is RunStatus.COMPLETED
        assert result.content == "第一段第二段"
        deltas = [
            e.payload["text"]
            for e in store.list_events("r1")
            if e.type is EventType.CONTENT_DELTA
        ]
        assert deltas == ["第一段", "第二段"]  # streamed=True 不重复投影整块

    def test_allowed_tools_filtering_through_graph(self):
        executed: list[dict] = []

        async def _blocked(**kwargs):
            executed.append(kwargs)
            return {"ok": True}

        model = FakeModel(
            [
                ModelResponse(tool_calls=[tool_call("c1", "blocked")], token_usage=1),
                ModelResponse(content="继续", done=True),
            ]
        )
        loop, store = _make_loop(model, [make_tool("blocked", _blocked)])
        result = asyncio.run(
            loop.run(run_id="r1", thread_id="t1", user_input="x", allowed_tools=())
        )
        assert result.status is RunStatus.COMPLETED
        assert executed == []  # 未授权调用不到达 executor
        results = [
            e for e in store.list_events("r1") if e.type is EventType.TOOL_RESULT
        ]
        assert results and results[0].payload["ok"] is False


class TestRagToolSourcesProjection:
    """P4 补账：检索工具命中的证据投影 sources 事件（模型自主检索的
    来源此前用户看不到；装配期检索已被 Profile 策略门控收闸）。"""

    def test_rag_tool_hit_projects_sources_event(self):
        # 与工具真实返回同构：KnowledgeEvidence.model_dump（title 在 provenance）
        evidence_item = {
            "source_type": "vector",
            "heritage_id": "h-1",
            "content": "影人" * 50,
            "score": 0.87,
            "provenance": {"doc_id": "doc-1", "chunk_id": "doc-1::c0",
                           "title": "皮影戏概述"},
        }

        async def _search(**kwargs):
            return {"status": "ok", "count": 1, "evidence": [evidence_item]}

        model = FakeModel([
            ModelResponse(tool_calls=[
                tool_call("c1", "search_heritage_knowledge", query="皮影戏")
            ], token_usage=1),
            ModelResponse(content="来源已给出。", done=True),
        ])
        loop, store = _make_loop(
            model, [make_tool("search_heritage_knowledge", _search)])
        result = asyncio.run(
            loop.run(run_id="r1", thread_id="t1", user_input="皮影戏"))
        assert result.status is RunStatus.COMPLETED
        sources = [e for e in store.list_events("r1") if e.type is EventType.SOURCES]
        assert len(sources) == 1
        items = sources[0].payload["sources"]
        assert items[0]["title"] == "皮影戏概述"
        assert items[0]["heritage_id"] == "h-1"
        # 安全子集：工具返回的正文与 provenance 内部字段不进 payload
        assert "content" not in items[0]
        assert "provenance" not in items[0]

    def test_non_rag_tool_does_not_project_sources(self):
        async def _other(**kwargs):
            return {"evidence": [{"source_type": "vector", "content": "x", "score": 1.0}]}

        model = FakeModel([
            ModelResponse(tool_calls=[tool_call("c1", "other_tool")], token_usage=1),
            ModelResponse(content="完成", done=True),
        ])
        loop, store = _make_loop(model, [make_tool("other_tool", _other)])
        asyncio.run(loop.run(run_id="r1", thread_id="t1", user_input="x"))
        assert [e for e in store.list_events("r1") if e.type is EventType.SOURCES] == []

    def test_rag_tool_malformed_content_skips_projection(self):
        """投影是尽力而为：evidence 形态非法时静默跳过，不阻断工具轮。"""

        async def _search(**kwargs):
            return {"evidence": [{"bogus": "shape"}]}  # 缺必填字段 → 校验失败

        model = FakeModel([
            ModelResponse(tool_calls=[
                tool_call("c1", "search_heritage_knowledge", query="x")
            ], token_usage=1),
            ModelResponse(content="完成", done=True),
        ])
        loop, store = _make_loop(
            model, [make_tool("search_heritage_knowledge", _search)])
        result = asyncio.run(
            loop.run(run_id="r1", thread_id="t1", user_input="x"))
        assert result.status is RunStatus.COMPLETED
        assert [e for e in store.list_events("r1") if e.type is EventType.SOURCES] == []


class TestSilentDoneGuard:
    """静默收尾护栏（2026-10-17 真机 ×2）：悬置/零正文的 done 不再直接收尾。

    模型宣布完成却以冒号/破折号悬置（"先问同行的情况："）或零正文收尾时，
    用户面对的是无声卡住。护栏每 Run 注入一次系统提示让模型继续；第二次
    仍收尾则如实放行（有界，防死循环）。
    """

    def test_hanging_colon_done_is_nudged_to_continue(self):
        import json

        requests = []
        model = FakeModel(
            [
                ModelResponse(
                    content="自驾记下了。再确认两件事，先问同行的情况：",
                    done=True, token_usage=2,
                ),
                ModelResponse(
                    request_interaction=True,
                    interaction_prompt="几个人一起去？",
                    token_usage=1,
                ),
            ],
            on_step=lambda req: requests.append(req),
        )
        loop, store = _make_loop(model)
        result = asyncio.run(
            loop.run(run_id="r1", thread_id="t1", user_input="帮我规划")
        )
        assert result.status is RunStatus.WAITING_FOR_USER
        assert result.interaction.prompt == "几个人一起去？"
        # 悬置的 done 没有被当成终态：无 done 事件，模型被推了第二步。
        assert EventType.DONE not in _types(store)
        assert model.steps_taken == 2
        # 第二步的模型历史带着悬置正文与系统提示（先话后令，顺序保留）。
        history = requests[1].model_history
        kinds = [entry.get("kind") for entry in (history or ())]
        assert kinds[-2:] == ["assistant", "system_note"]


    def test_empty_done_is_nudged_then_second_done_honored(self):
        model = FakeModel([
            ModelResponse(done=True, token_usage=1),
            ModelResponse(content="这是完整回应。", done=True, token_usage=1),
        ])
        loop, store = _make_loop(model)
        result = asyncio.run(
            loop.run(run_id="r1", thread_id="t1", user_input="你好")
        )
        assert result.status is RunStatus.COMPLETED
        assert result.content == "这是完整回应。"
        assert model.steps_taken == 2
        assert _types(store).count(EventType.DONE) == 1

    def test_second_hanging_done_is_honored(self):
        """护栏有界：同一 Run 内只注入一次提示，再次收尾如实放行。"""
        model = FakeModel([
            ModelResponse(content="先问一件事：", done=True, token_usage=1),
            ModelResponse(content="还是先问一件事：", done=True, token_usage=1),
        ])
        loop, store = _make_loop(model)
        result = asyncio.run(
            loop.run(run_id="r1", thread_id="t1", user_input="帮我规划")
        )
        assert result.status is RunStatus.COMPLETED
        assert model.steps_taken == 2
        assert _types(store).count(EventType.DONE) == 1

    def test_proper_done_is_not_nudged(self):
        model = FakeModel([ModelResponse(content="已完成规划。", done=True)])
        loop, store = _make_loop(model)
        result = asyncio.run(
            loop.run(run_id="r1", thread_id="t1", user_input="帮我规划")
        )
        assert result.status is RunStatus.COMPLETED
        assert result.content == "已完成规划。"
        assert model.steps_taken == 1

    def test_nudge_works_after_resume(self):
        """挂起-恢复后同样受护栏保护（恢复生命周期的第一次悬置即被推回）。"""
        model = FakeModel([
            ModelResponse(
                request_interaction=True,
                interaction_prompt="出发地？",
                token_usage=1,
            ),
            ModelResponse(content="先问天数：", done=True, token_usage=1),
            ModelResponse(content="好，天数记下了。", done=True, token_usage=1),
        ])
        loop, store = _make_loop(model)
        first = asyncio.run(
            loop.run(run_id="r1", thread_id="t1", user_input="帮我规划")
        )
        assert first.status is RunStatus.WAITING_FOR_USER
        second = asyncio.run(
            loop.run(run_id="r1", thread_id="t1", user_input="",
                     resume_answer="西安")
        )
        assert second.status is RunStatus.COMPLETED
        # content 是流式累计：悬置文本用户已看到，护栏后模型补完剩余回应。
        assert second.content == "先问天数：好，天数记下了。"
        assert model.steps_taken == 3
        assert _types(store).count(EventType.DONE) == 1


class TestSegmentBudget:
    """分段预算（2026-10-18）：token 预算语义为「每段」——用户回答 ask_user
    即新段授权（段基线在恢复分支重置）；>80% 注入收尾提示；>100% 体面落地
    （completed + 系统说明）而非硬杀；Run 总顶仍是硬失败兜底。
    数据依据（temp/analyze_budget.py）：失败 run 每步增量 8K→40K 雪球，
    历史重读占大头，一刀切轮预算让跨多次问答的长规划回合必死。"""

    def _limits(self, budget):
        return for_testing().model_copy(update={"model_token_budget": budget})

    def test_segment_exhausted_ends_gracefully_not_failed(self):
        model = FakeModel([
            ModelResponse(request_interaction=True,
                          interaction_prompt="出发地？", token_usage=60),
            ModelResponse(content="第一步", token_usage=60),
            ModelResponse(content="第二步", token_usage=60),
        ])
        loop, store = _make_loop(model, limits=self._limits(100))
        first = asyncio.run(
            loop.run(run_id="r1", thread_id="t1", user_input="规划")
        )
        assert first.status is RunStatus.WAITING_FOR_USER
        second = asyncio.run(
            loop.run(run_id="r1", thread_id="t1", user_input="",
                     resume_answer="西安")
        )
        # 段基线恢复时重置：第二步仍可执行；第三步前段内 120>100 → 体面
        # 落地（completed + 系统说明），不 failed、用户输入不蒸发。
        assert second.status is RunStatus.COMPLETED
        assert "第二步" in second.content
        assert "本轮处理额度已用完" in second.content

    def test_wrapup_note_injected_past_eighty_percent(self):
        requests = []
        model = FakeModel([
            ModelResponse(content="分析中", token_usage=85),
            ModelResponse(content="收尾。", done=True, token_usage=5),
        ], on_step=lambda req: requests.append(req))
        loop, store = _make_loop(model, limits=self._limits(100))
        result = asyncio.run(
            loop.run(run_id="r1", thread_id="t1", user_input="x")
        )
        assert result.status is RunStatus.COMPLETED
        first_kinds = [e.get("kind") for e in (requests[0].model_history or ())]
        assert "system_note" not in first_kinds
        second_kinds = [e.get("kind") for e in (requests[1].model_history or ())]
        assert second_kinds[-1] == "system_note"



class TestToolFailureNudge:
    """P6 工具失败止损（2026-10-19）：同一工具连续失败 3 次才提示换方式。

    真机事故：高德 QPS 被打满后模型并行重试 6 次，整轮拖到 92 秒被
    provider 拒绝。工具本身允许多次调用（路线按段查），所以不硬禁，
    只在连续失败达到阈值时注入一次系统提示，成功一次即清零。
    """

    def test_three_consecutive_failures_nudge_model_once(self):
        seen: list[str] = []

        def observe(request):
            for entry in request.model_history or ():
                if isinstance(entry, dict):
                    content = str(entry.get("content") or "")
                    if "已连续失败" in content:
                        seen.append(content)

        async def _fail(**kwargs):
            raise RuntimeError("upstream down")

        model = FakeModel([
            ModelResponse(tool_calls=[
                tool_call(f"c{i}", "flaky") for i in range(3)
            ], token_usage=1),
            ModelResponse(content="改用已有信息继续。", done=True),
        ], on_step=observe)
        loop, _store = _make_loop(model, [make_tool("flaky", _fail)])
        result = asyncio.run(
            loop.run(run_id="r1", thread_id="t1", user_input="x"))
        assert result.status is RunStatus.COMPLETED
        assert len(seen) == 1, seen
        assert "flaky" in seen[0] and "3 次" in seen[0]

    def test_success_resets_streak_without_nudge(self):
        seen: list[str] = []
        attempts = {"n": 0}

        def observe(request):
            for entry in request.model_history or ():
                if isinstance(entry, dict) and "已连续失败" in str(entry.get("content") or ""):
                    seen.append(str(entry["content"]))

        async def _flaky(**kwargs):
            attempts["n"] += 1
            if attempts["n"] == 3:
                return {"ok": True}
            raise RuntimeError("boom")

        model = FakeModel([
            ModelResponse(tool_calls=[tool_call("c1", "flaky")], token_usage=1),
            ModelResponse(tool_calls=[tool_call("c2", "flaky")], token_usage=1),
            ModelResponse(tool_calls=[tool_call("c3", "flaky")], token_usage=1),
            ModelResponse(content="完成", done=True),
        ], on_step=observe)
        loop, _store = _make_loop(model, [make_tool("flaky", _flaky)])
        result = asyncio.run(
            loop.run(run_id="r1", thread_id="t1", user_input="x"))
        assert result.status is RunStatus.COMPLETED
        assert seen == []


class TestPlanningTokenBudget:
    """分档预算（2026-10-19）：普通对话段用低预算，规划/攻略工具出现后
    切换到 planning_token_budget。

    数据依据（checkpoint total_tokens）：普通问答 0.7 万～5 万；攻略生成
    36 万～38 万；长规划 13 万～17 万。一刀切 40 万会让普通对话的上限
    失去约束，一刀切 12 万会把攻略生成砍断。"""

    def _limits(self, base, planning):
        return for_testing().model_copy(update={
            "model_token_budget": base,
            "planning_token_budget": planning,
        })

    @staticmethod
    async def _report(**kwargs):
        return {"stage": "report_preview", "report_ready": True}

    def test_tool_name_alone_cannot_switch_budget(self):
        model = FakeModel([
            ModelResponse(tool_calls=[tool_call("c1", "prepare_travel_report")],
                          token_usage=120),
            ModelResponse(content="攻略已生成。", done=True, token_usage=100),
        ])
        loop, _store = _make_loop(
            model, [make_tool("prepare_travel_report", self._report)],
            limits=self._limits(100, 300))
        result = asyncio.run(
            loop.run(run_id="r1", thread_id="t1", user_input="x"))
        assert result.status is RunStatus.COMPLETED
        # C71 retires name-based classification. The positive policy-injection
        # and early-activation cases live in test_task_policy.py.
        assert "攻略已生成" not in result.content
        assert "本轮处理额度已用完" in result.content
        assert model.steps_taken == 1

    def test_same_run_without_planning_budget_stops_at_base(self):
        model = FakeModel([
            ModelResponse(tool_calls=[tool_call("c1", "prepare_travel_report")],
                          token_usage=120),
            ModelResponse(content="攻略已生成。", done=True, token_usage=100),
        ])
        loop, _store = _make_loop(
            model, [make_tool("prepare_travel_report", self._report)],
            limits=self._limits(100, None))
        result = asyncio.run(
            loop.run(run_id="r1", thread_id="t1", user_input="x"))
        assert result.status is RunStatus.COMPLETED
        assert "本轮处理额度已用完" in result.content


class TestLegacyWaitingMigrationViaFacade:
    """P0 条件 2 的门面级守卫：旧图 waiting 现场经 ControlledLoop 恢复。

    锁定（组一第三轮审核要求）：legacy waiting → run(resume_answer) →
    COMPLETED、migration_version=1、答案进入下一模型步、问答历史 1:1、
    提问步不重跑。此路径曾在全绿门禁下静默回归（第二轮审核 P0），必须
    有自动化守卫。
    """

    def test_legacy_waiting_site_recovers_via_facade(self):
        import asyncio

        from Agent.runtime.loop.agent_kernel import KernelContext, build_agent_loop_graph
        from Agent.runtime.loop.checkpoint_migration import MIGRATION_VERSION
        from Agent.runtime.loop.graph_loop import LoopRuntimeContext

        model = FakeModel([
            ModelResponse(request_interaction=True,
                          interaction_prompt="确认出行天数？",
                          interaction_options=["3", "5"], token_usage=3),
            ModelResponse(content="已按 3 天安排", done=True, token_usage=4),
        ])
        seen_inputs = []

        async def _drive():
            store = InMemoryRuntimeEventStore()
            projector = RuntimeEventProjector(store)
            saver = InMemorySaver()
            # 1) 用旧图产生 waiting 现场（T2A 起门面已是新图，旧现场须经
            #    build_loop_graph 生成——与 P0-3 样本生成器同法）。
            from Agent.runtime.loop.graph_loop import build_loop_graph, initial_state

            rt = LoopRuntimeContext(model=model,
                executor=ToolExecutor([], default_timeout_seconds=10),
                projector=projector, limits=for_testing(), is_cancelled=lambda: False)
            legacy = build_loop_graph(checkpointer=saver)
            initial = initial_state(user_input="帮我规划", deadline_seconds=600)
            from Agent.runtime.checkpoint import execution_scope as _scope_fn

            initial["execution_scope"] = dict(_scope_fn(
                run_id="r-legacy", thread_id="t-legacy", actor_user_id=None, journal=None))
            config = {"configurable": {"thread_id": "ckpt:r-legacy",
                                       "heritage_runtime": rt,
                                       "heritage_run_id": "r-legacy",
                                       "heritage_thread_id": "t-legacy"}}
            final = await legacy.ainvoke(initial, config, durability="sync")
            assert final.get("__interrupt__")
            # 2) 新门面 resume：迁移应自动发生，答案被消费。
            rt2 = LoopRuntimeContext(model=model,
                executor=rt.executor, projector=projector, limits=rt.limits,
                is_cancelled=lambda: False)
            kernel_ctx = KernelContext(rt=rt2, run_id="r-legacy",
                                       thread_id="t-legacy", resume_answer="3")
            graph, adapter = build_agent_loop_graph(checkpointer=saver)
            adapter.kernel = kernel_ctx
            loop = ControlledLoop(model=model, executor=rt.executor,
                projector=projector, limits=rt.limits, is_cancelled=lambda: False,
                checkpointer=saver)
            loop._graph, loop._adapter = graph, adapter
            result = await loop.run(run_id="r-legacy", thread_id="t-legacy",
                                    user_input="", resume_answer="3")
            return result, saver

        result, saver = asyncio.run(_drive())
        assert result.status is RunStatus.COMPLETED
        assert result.content == "已按 3 天安排"
        assert result.model_steps == 2  # 提问步不重跑（1 ask + 1 收尾）
        assert model.steps_taken == 2
        from Agent.runtime.loop.agent_kernel import build_agent_loop_graph

        graph, _adapter = build_agent_loop_graph(checkpointer=saver)
        snap = asyncio.run(graph.aget_state(
            {"configurable": {"thread_id": "ckpt:r-legacy"}}))
        assert snap.values["migration_version"] == MIGRATION_VERSION
        assert snap.values["interaction_history"] == [
            {"prompt": "确认出行天数？", "answer": "3"}]


