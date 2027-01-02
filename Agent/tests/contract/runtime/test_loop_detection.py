# -*- coding: utf-8 -*-
"""循环检测契约（，借鉴 deer-flow loop_detection + dsh repeat-tool-reminder）。

锁定：
1. 指纹按真实工具 schema 取显著字段（lookup_travel_route origin+destination；
 query_heritage 六键；edit_working_draft 操作+版本）——不同查询不折叠；
2. 指纹层：同一调用集滑窗内恰达 warn(3) 触发一次警告、达 hard(5) 硬停；
 窗口老化后不再累计；
3. 频率层：同工具名恰达 freq_warn(30) 警告一次、达 freq_hard(50) 硬停；
4. 编辑/报告更新类只警告不硬停（合法重试历史）；
5. ``AGENT_LOOP_DETECT_OVERRIDES`` fail-closed：非法 JSON/未知工具名/负数/
 hard<warn/非对象条目 → 忽略该条目并计数（E-3）；
6. 内核集成：批规划期硬停拒绝整批调度（不执行工具），警告经请求级注在
 下一次模型调用前进入（配对安全）；同轮崩溃重入不重复计数。
"""

from __future__ import annotations

import asyncio
import json

import pytest

from Agent.runtime.loop.agent_kernel.steps import _loop_config
from Agent.runtime.middlewares.loop_detection import (
    LOOP_HARD_NOTE,
    LOOP_WARN_NOTE,
    LoopDetectionConfig,
    evaluate_loop,
    extract_fingerprint,
    parse_overrides,
)


class TestFingerprint:
    def test_travel_route_uses_origin_destination(self):
        fp1 = extract_fingerprint("lookup_travel_route",
                                  {"origin": "西安", "destination": "华山"})
        fp2 = extract_fingerprint("lookup_travel_route",
                                  {"origin": "西安", "destination": "华山"})
        fp3 = extract_fingerprint("lookup_travel_route",
                                  {"origin": "西安", "destination": "延安"})
        assert fp1 == fp2
        assert fp1 != fp3
        # 交通方式参与指纹（不同方式是合法的不同查询）
        fp4 = extract_fingerprint("lookup_travel_route",
                                  {"origin": "西安", "destination": "华山",
                                   "transport_mode": "train"})
        assert fp1 != fp4

    def test_knowledge_query_keeps_context_boundary(self):
        name = "search_heritage_knowledge"
        follow_up = extract_fingerprint(name, {"query": "甲项目\n乙项目"})
        comparison = extract_fingerprint(name, {"query": "甲项目 乙项目"})
        assert follow_up != comparison

    def test_graph_project_filter_fields(self):
        fp1 = extract_fingerprint("query_heritage_graph", {
            "name": "皮影", "region": "西安", "limit": 5,
            "session_meta": "噪声字段不进指纹"})
        fp2 = extract_fingerprint("query_heritage_graph", {
            "name": "皮影", "region": "西安", "limit": 5})
        assert fp1 == fp2
        fp3 = extract_fingerprint("query_heritage_graph", {"name": "皮影", "limit": 5})
        assert fp1 != fp3  # region 参与指纹

    def test_edit_draft_uses_operation_and_versions(self):
        fp1 = extract_fingerprint("update_activity", {
            "operation": "update", "expected_draft_version": 3,
            "expected_revision_id": "rev-9", "day_index": 2, "payload": {"x": 1}})
        fp2 = extract_fingerprint("update_activity", {
            "operation": "update", "expected_draft_version": 4,
            "expected_revision_id": "rev-10", "day_index": 2, "payload": {"x": 1}})
        assert fp1 != fp2  # 版本推进区分合法重试

    def test_place_aliases_share_fingerprint(self):
        """同一地点的不同写法必须是同一指纹。"""
        variants = [
            {"city": "渭南", "keywords": "华阴老腔"},
            {"city": "渭南市", "keywords": "华阴老腔"},
            {"city": "渭南", "keywords": " 华阴 老腔 "},
        ]
        fingerprints = {extract_fingerprint("amap_maps_text_search", args)
                        for args in variants}
        # 省级前缀/空白差异仍折叠；但末尾 "市" 不再折叠，避免把 "西安"
        # 与 "西安市" 误判为同一查询而阻断纠错。
        assert len(fingerprints) == 2, fingerprints
        # 不同关键词仍是不同查询（不得误折叠）
        other = extract_fingerprint("amap_maps_text_search",
                                    {"city": "渭南", "keywords": "合阳提线木偶"})
        assert other not in fingerprints
        # 跨城市同名关键词是**合法不同查询**：7 天行程查 7 个城市的"文化馆"
        # 不能被折叠成一次并触发 hard-stop。
        xian = extract_fingerprint("amap_maps_text_search",
                                   {"city": "西安", "keywords": "文化馆"})
        baoji = extract_fingerprint("amap_maps_text_search",
                                    {"city": "宝鸡", "keywords": "文化馆"})
        assert xian != baoji

    def test_route_prefix_normalization_is_conservative(self):
        """只做安全归一化：去省级前缀 + 尾部"市"；不做启发式剥离。

 启发式剥离脱离省级前缀链会把"韩城市文庙"和"泾阳县文庙"
 都剥成"文庙"（不同真实地点折叠 → 缓存假命中 + 假循环）。宁可
 漏判重复（假阴性），也不能把不同地点判成同一个。
 """
        same = extract_fingerprint("lookup_travel_route", {
            "origin": "陕西省渭南市华州区", "destination": "韩城古城",
            "transport_mode": "self_driving"})
        bare = extract_fingerprint("lookup_travel_route", {
            "origin": "渭南市华州区", "destination": "韩城古城",
            "transport_mode": "self_driving"})
        assert same == bare                      # 去"陕西省"前缀
        city = extract_fingerprint("lookup_travel_route", {
            "origin": "渭南市", "destination": "韩城古城",
            "transport_mode": "self_driving"})
        bare_city = extract_fingerprint("lookup_travel_route", {
            "origin": "渭南", "destination": "韩城古城",
            "transport_mode": "self_driving"})
        assert city != bare_city                 # 末尾"市"不再折叠（避免西安/西安市误判重复）
        # 不同真实地点（含市/区/县字）不得折叠
        han = extract_fingerprint("lookup_travel_route", {
            "origin": "韩城市文庙", "destination": "韩城古城",
            "transport_mode": "self_driving"})
        jing = extract_fingerprint("lookup_travel_route", {
            "origin": "泾阳县文庙", "destination": "韩城古城",
            "transport_mode": "self_driving"})
        assert han != jing
        # 区/县不归一成裸名（华州区 ≠ 华州 有歧义）
        district = extract_fingerprint("lookup_travel_route", {
            "origin": "渭南市华州区", "destination": "韩城古城",
            "transport_mode": "self_driving"})
        county = extract_fingerprint("lookup_travel_route", {
            "origin": "渭南市华州", "destination": "韩城古城",
            "transport_mode": "self_driving"})
        assert district != county

    def test_generic_fallback_for_unknown_tool(self):
        fp = extract_fingerprint("unknown_tool", {"query": "皮影历史"})
        assert "unknown_tool" in fp and "皮影历史" in fp

    def test_non_mapping_arguments_do_not_raise(self):
        fp = extract_fingerprint("weird_tool", "raw-string-args")
        assert fp.startswith("weird_tool")


class TestEvaluate:
    CONFIG = LoopDetectionConfig()

    def _calls(self, name="query_heritage_graph", **arguments):
        return [{"name": name, "arguments": dict(arguments or {"name": "皮影"})}]

    def test_identical_calls_warn_at_three_then_hard_at_five(self):
        window: list[str] = []
        freq: dict[str, int] = {}
        verdicts = []
        for _ in range(5):
            for call in self._calls():  # 调用方先记录（内核同序）
                window.append(extract_fingerprint(call["name"], call["arguments"]))
                freq[call["name"]] = freq.get(call["name"], 0) + 1
            verdict = evaluate_loop(window=window, tool_freq=freq,
                                    calls=self._calls(), config=self.CONFIG)
            verdicts.append(verdict)
        assert verdicts[0].warning is None and verdicts[0].hard_stop_tool is None
        assert verdicts[1].warning is None
        assert verdicts[2].warning == LOOP_WARN_NOTE and verdicts[2].hard_stop_tool is None
        assert verdicts[3].warning is None  # 恰达语义：只警告一次
        assert verdicts[4].hard_stop_tool is not None

    def test_window_aging_stops_accumulation(self):
        # 2 次重复 → 插入 20 轮其他调用把窗口挤掉 → 再重复不累计为硬停
        window: list[str] = []
        freq: dict[str, int] = {}
        for _ in range(2):
            for call in self._calls():
                window.append(extract_fingerprint(call["name"], call["arguments"]))
            evaluate_loop(window=window, tool_freq=freq,
                          calls=self._calls(), config=self.CONFIG)
        filler = [{"name": "query_heritage_graph", "arguments": {"name": f"项{i}"}} for i in range(20)]
        for i in range(20):
            window.append(extract_fingerprint("query_heritage_graph", {"name": f"项{i}"}))
            evaluate_loop(window=window, tool_freq=freq, calls=filler[:1], config=self.CONFIG)
        verdict = evaluate_loop(window=window, tool_freq=freq,
                                calls=self._calls(), config=self.CONFIG)
        assert verdict.hard_stop_tool is None

    def test_edit_tools_warn_only_never_hard_stop(self):
        window: list[str] = []
        freq: dict[str, int] = {}
        verdict = None
        for _ in range(6):
            window.append(extract_fingerprint(
                "update_activity", {"operation": "update", "expected_draft_version": 9}))
            verdict = evaluate_loop(window=window, tool_freq=freq,
                                    calls=[{"name": "update_activity", "arguments": {
                                        "operation": "update", "expected_draft_version": 9}}],
                                    config=self.CONFIG)
        assert verdict is not None and verdict.hard_stop_tool is None

    def test_frequency_layer_warn_at_30_hard_at_50(self):
        window: list[str] = []
        freq: dict[str, int] = {# 每次参数不同（跨参数变体），指纹层不命中
        }
        verdict_warn = verdict_hard = None
        for i in range(50):
            calls = [{"name": "query_heritage_graph", "arguments": {"name": f"项{i}"}}]
            window.append(extract_fingerprint("query_heritage_graph", {"name": f"项{i}"}))
            freq["query_heritage_graph"] = freq.get("query_heritage_graph", 0) + 1
            verdict = evaluate_loop(window=window, tool_freq=freq, calls=calls,
                                    config=self.CONFIG)
            if verdict.warning and "30" in (verdict.warning or ""):
                verdict_warn = verdict
            if verdict.hard_stop_tool:
                verdict_hard = verdict
        assert verdict_warn is not None
        assert verdict_hard is not None

    def test_overrides_raise_thresholds(self):
        config = LoopDetectionConfig(overrides={"query_heritage_graph": {
            "warn": 10, "hard": 20, "freq_warn": 100, "freq_hard": 200}})
        window: list[str] = []
        verdict = None
        for _ in range(5):
            window.append(extract_fingerprint("query_heritage_graph", {"name": "皮影"}))
            verdict = evaluate_loop(window=window, tool_freq={},
                                    calls=self._calls(), config=config)
        assert verdict.warning is None and verdict.hard_stop_tool is None


class TestOverridesParsing:
    def test_valid_overrides_parse(self):
        raw = json.dumps({"query_heritage_graph": {"warn": 6, "hard": 9}})
        overrides, ignored = parse_overrides(raw)
        assert ignored == 0
        assert overrides["query_heritage_graph"]["warn"] == 6

    def test_invalid_json_ignored_with_count(self):
        overrides, ignored = parse_overrides("{not json")
        assert overrides == {} and ignored == 1

    def test_non_object_ignored(self):
        overrides, ignored = parse_overrides("[1,2]")
        assert overrides == {} and ignored == 1

    def test_unknown_tool_name_ignored(self):
        overrides, ignored = parse_overrides(json.dumps(
            {"nonexistent_tool": {"warn": 2}}))
        assert overrides == {} and ignored == 1

    def test_read_tools_are_configurable_known_names(self):
        """读取/无参工具（WARN_ONLY 类）是已知名，可配置。"""
        overrides, ignored = parse_overrides(json.dumps(
            {"read_working_draft": {"warn": 8, "hard": 12}}))
        assert ignored == 0 and overrides["read_working_draft"]["warn"] == 8

    def test_negative_and_bool_values_ignored(self):
        overrides, ignored = parse_overrides(json.dumps(
            {"query_heritage_graph": {"warn": -1}}))
        assert overrides == {} and ignored == 1
        overrides, ignored = parse_overrides(json.dumps(
            {"query_heritage_graph": {"warn": True}}))
        assert overrides == {} and ignored == 1

    def test_hard_below_warn_ignored(self):
        overrides, ignored = parse_overrides(json.dumps(
            {"query_heritage_graph": {"warn": 5, "hard": 3}}))
        assert overrides == {} and ignored == 1

    def test_empty_and_none_are_noop(self):
        assert parse_overrides("") == ({}, 0)
        assert parse_overrides(None) == ({}, 0)

    def test_partial_keys_fall_back_to_defaults(self):
        overrides, _ = parse_overrides(json.dumps(
            {"query_heritage_graph": {"warn": 6}}))
        assert overrides["query_heritage_graph"]["warn"] == 6
        # 缺键不写入条目；生效阈值经 thresholds_for 回落全局默认
        config = LoopDetectionConfig(overrides=overrides)
        warn, hard, _fw, _fh = config.thresholds_for(("query_heritage_graph",))
        assert warn == 6 and hard == 5


class TestKernelIntegration:
    def _make_loop(self, model, tools):
        from langgraph.checkpoint.memory import InMemorySaver

        from Agent.core.contracts import (
            InMemoryRuntimeEventStore,
            for_testing,
        )
        from Agent.runtime import RuntimeEventProjector, ToolExecutor
        from Agent.runtime.loop.agent_kernel import KernelContext, build_agent_loop_graph
        from Agent.runtime.loop.agent_state import initial_agent_state
        from Agent.runtime.loop.support import LoopRuntimeContext
        from Agent.tests.contract._runtime_fakes import FakeModel

        store = InMemoryRuntimeEventStore()
        rt = LoopRuntimeContext(model=model,
            executor=ToolExecutor(tools, default_timeout_seconds=10),
            projector=RuntimeEventProjector(store), limits=for_testing(),
            is_cancelled=lambda: False)
        ctx = KernelContext(rt=rt, run_id="r1", thread_id="t1")
        graph, adapter = build_agent_loop_graph(checkpointer=InMemorySaver())
        adapter.kernel = ctx
        return graph, ctx, store

    def test_hard_stop_rejects_batch_without_execution(self):
        """同一指纹达硬停阈值：整批调度拒绝（工具零执行），模型收尾。"""
        from Agent.core.contracts import RunStatus
        from Agent.runtime import ModelResponse, ToolExecutor
        from Agent.runtime.loop.agent_state import initial_agent_state
        from Agent.tests.contract._runtime_fakes import FakeModel, make_tool, tool_call

        executed = []

        async def search(**kwargs):
            executed.append(kwargs)
            return {"answer": "x"}

        responses = [
            ModelResponse(content="", tool_calls=[
                tool_call(f"c{i}", "query_heritage_graph", name_="皮影")], token_usage=1)
            for i in range(5)
        ]
        responses.append(ModelResponse(content="基于已有结果收尾", done=True, token_usage=2))
        model = FakeModel(responses)
        graph, ctx, store = self._make_loop(
            model, [make_tool("query_heritage_graph", search)])
        final = asyncio.run(graph.ainvoke(
            initial_agent_state(user_input="查", deadline_seconds=600),
            {"configurable": {"thread_id": "ckpt:r1"}}, context=ctx))
        # warn=3（第 3 批提醒）、第 4 批仍执行，第 5 批硬停零执行
        assert len(executed) == 4
        # 模型最终收到拒绝结果并收尾
        assert final["content_parts"][-1] == "基于已有结果收尾"
        assert final["tool_rounds"] >= 1

    def test_warning_injected_before_next_model_call(self):
        """恰达 warn：工具执行，下一次模型调用收到循环提醒（请求级注）。"""
        from Agent.runtime import ModelResponse
        from Agent.runtime.loop.agent_state import initial_agent_state
        from Agent.tests.contract._runtime_fakes import FakeModel, make_tool, tool_call

        seen_notes = []

        def _capture(req):
            seen_notes.append([
                e.get("content") for e in (req.model_history or ())
                if e.get("kind") == "system_note" and "循环提醒" in str(e.get("content"))
            ])

        executed = []

        async def search(**kwargs):
            executed.append(kwargs)
            return {"answer": "x"}

        model = FakeModel([
            ModelResponse(content="", tool_calls=[
                tool_call("c1", "query_heritage_graph", name_="皮影")], token_usage=1),
            ModelResponse(content="", tool_calls=[
                tool_call("c2", "query_heritage_graph", name_="皮影")], token_usage=1),
            ModelResponse(content="", tool_calls=[
                tool_call("c3", "query_heritage_graph", name_="皮影")], token_usage=1),
            ModelResponse(content="", tool_calls=[
                tool_call("c4", "query_heritage_graph", name_="皮影")], token_usage=1),
            ModelResponse(content="完成", done=True, token_usage=1),
        ], on_step=_capture)
        graph, ctx, store = self._make_loop(model, [make_tool("query_heritage_graph", search)])
        asyncio.run(graph.ainvoke(
            initial_agent_state(user_input="查", deadline_seconds=600),
            {"configurable": {"thread_id": "ckpt:r1"}}, context=ctx))
        assert len(executed) == 4
        # 第 3 批恰达 warn=3 → 第 4 步模型输入恰好一条；第 4 批执行后
        # **不再重复注入**（警告一次性）
        assert all(notes == [] for notes in seen_notes[:3])
        assert len(seen_notes[3]) == 1
        assert seen_notes[4] == []

    def test_crash_reentry_does_not_double_count(self):
        """崩溃重入同轮：loop_recorded_round 幂等键防重复计数。"""
        from langgraph.checkpoint.memory import InMemorySaver

        from Agent.core.contracts import InMemoryRuntimeEventStore, for_testing
        from Agent.runtime import ModelResponse, RuntimeEventProjector, ToolExecutor
        from Agent.runtime.loop.agent_kernel import KernelContext, build_agent_loop_graph
        from Agent.runtime.loop.agent_state import initial_agent_state
        from Agent.runtime.loop.support import LoopRuntimeContext
        from Agent.tests.contract._runtime_fakes import FakeModel

        calls = [{"name": "query_heritage_graph", "arguments": {"name": "皮影"}}]
        model = FakeModel([])
        rt = LoopRuntimeContext(model=model, executor=ToolExecutor([], default_timeout_seconds=10),
            projector=__import__("Agent.core.contracts", fromlist=["InMemoryRuntimeEventStore"]).InMemoryRuntimeEventStore(),
            limits=__import__("Agent.core.contracts", fromlist=["for_testing"]).for_testing(),
            is_cancelled=lambda: False)
        graph, adapter = build_agent_loop_graph(checkpointer=InMemorySaver())
        ctx = KernelContext(rt=rt, run_id="r", thread_id="t")
        state = initial_agent_state(user_input="x", deadline_seconds=60)
        from Agent.runtime.loop.agent_kernel.steps import AgentStepsMiddleware

        mw = AgentStepsMiddleware()
        updates1 = mw._record_and_detect_loop(state, ctx, calls)
        state.update(updates1)
        updates2 = mw._record_and_detect_loop(state, ctx, calls)  # 同轮重入
        assert updates1["loop_tool_freq"]["query_heritage_graph"] == 1
        assert "loop_tool_freq" not in updates2  # 幂等：不重复记录
        assert updates2.get("loop_recorded_round", -1) == -1 or updates1["loop_recorded_round"] == updates2.get("loop_recorded_round", updates1["loop_recorded_round"])


class TestDanglingToolCallFailFast:
    """悬空工具调用在模型步入口 fail-fast（不喂回模型）。"""

    def test_dangling_tool_calls_stop_run(self):
        import pytest

        from Agent.core.contracts import ErrorCode, InMemoryRuntimeEventStore, for_testing
        from Agent.runtime import ModelResponse, RuntimeEventProjector, ToolExecutor
        from Agent.runtime.execution.errors import HarnessRuntimeError
        from Agent.runtime.loop.agent_kernel import KernelContext, build_agent_loop_graph
        from Agent.runtime.loop.agent_state import initial_agent_state
        from Agent.runtime.loop.support import LoopRuntimeContext
        from langchain_core.messages import AIMessage
        from langgraph.checkpoint.memory import InMemorySaver
        from Agent.tests.contract._runtime_fakes import FakeModel

        calls = []
        model = FakeModel([ModelResponse(content="不应被调用", done=True)])
        rt = LoopRuntimeContext(model=model,
            executor=ToolExecutor([], default_timeout_seconds=10),
            projector=RuntimeEventProjector(InMemoryRuntimeEventStore()),
            limits=for_testing(), is_cancelled=lambda: False)
        graph, adapter = build_agent_loop_graph(checkpointer=InMemorySaver())
        ctx = KernelContext(rt=rt, run_id="r-dang", thread_id="t-dang")
        adapter.kernel = ctx
        seed = initial_agent_state(user_input="x", deadline_seconds=300)
        # 构造悬空现场：AIMessage 带 tool_calls，但没有 ToolMessage 跟随
        seed["messages"] = [
            AIMessage(content="", tool_calls=[
                {"name": "search", "args": {}, "id": "dangling-1"}]),
        ]
        with pytest.raises(HarnessRuntimeError) as exc_info:
            import asyncio

            asyncio.run(graph.ainvoke(
                seed, {"configurable": {"thread_id": "ckpt:r-dang"}},
                context=ctx, durability="sync"))
        assert exc_info.value.code is ErrorCode.VALIDATION_ERROR
        assert exc_info.value.error.details["tool_call_ids"] == ["dangling-1"]
        assert model.steps_taken == 0  # 模型确实零调用


class TestMultiCallBatch:
    """多调用批的指纹层与频率层契约。

 窗口按"轮"存批指纹（batch_fingerprint 与评估侧同源）；本批同工具
 跨越 freq_warn 的跳变鲁棒（恰发一次）。
 """

    def test_identical_pair_warns_at_three_rounds_and_hard_stops_at_five(self):
        from Agent.runtime.middlewares.loop_detection import (
            LOOP_HARD_NOTE,
            LOOP_WARN_NOTE,
            batch_fingerprint,
        )

        calls = [{"name": "query_heritage_graph", "arguments": {"name": "皮影"}},
                 {"name": "query_heritage_graph", "arguments": {"name": "皮影"}}]
        window: list[str] = []
        freq: dict[str, int] = {}
        verdicts = []
        for _round in range(5):
            for call in calls:
                freq[call["name"]] = freq.get(call["name"], 0) + 1
            window.append(batch_fingerprint(calls))
            verdicts.append(evaluate_loop(window=window, tool_freq=freq,
                                          calls=calls, config=LoopDetectionConfig()))
        assert verdicts[0].warning is None and verdicts[0].hard_stop_tool is None
        assert verdicts[1].warning is None
        assert verdicts[2].warning == LOOP_WARN_NOTE
        assert verdicts[3].warning is None  # 恰达一次性
        assert verdicts[4].hard_stop_tool is not None

    def test_kernel_multi_call_batch_reaches_hard_stop(self):
        """内核：每轮 2 个相同调用，第 5 轮硬停整批拒绝（此前全程不触发）。"""
        from Agent.core.contracts import RunStatus
        from Agent.runtime import ModelResponse
        from Agent.runtime.loop.agent_state import initial_agent_state
        from Agent.tests.contract._runtime_fakes import FakeModel, make_tool, tool_call

        executed = []

        async def search(**kwargs):
            executed.append(kwargs)
            return {"answer": "x"}

        responses = [
            ModelResponse(content="", tool_calls=[
                tool_call(f"c{round}_{i}", "query_heritage_graph", name_="皮影")
                for i in range(2)], token_usage=1)
            for round in range(5)
        ]
        responses.append(ModelResponse(content="收尾", done=True, token_usage=2))
        model = FakeModel(responses)
        graph, ctx, store = TestKernelIntegration()._make_loop(
            model, [make_tool("query_heritage_graph", search)])
        final = asyncio.run(graph.ainvoke(
            initial_agent_state(user_input="查", deadline_seconds=600),
            {"configurable": {"thread_id": "ckpt:r1"}}, context=ctx))
        # 4 轮各 2 次 = 8 次执行；第 5 轮整批拒绝（零执行）
        assert len(executed) == 8
        assert final["content_parts"][-1] == "收尾"

    def test_frequency_warn_crossing_fires_once_under_multi_call_jump(self):
        from Agent.runtime.middlewares.loop_detection import batch_fingerprint

        # 每轮 3 个同名调用、参数逐轮不同（指纹层不命中）：第 10 轮累计
        # 30 跨越 freq_warn=30（恰发一次，跳变鲁棒）
        window: list[str] = []
        freq: dict[str, int] = {}
        warnings = []
        for round in range(12):
            calls = [{"name": "query_heritage_graph",
                      "arguments": {"name": f"项{round}-{i}"}} for i in range(3)]
            for _call in calls:
                freq["query_heritage_graph"] = freq.get("query_heritage_graph", 0) + 1
            window.append(batch_fingerprint(calls))
            verdict = evaluate_loop(window=window, tool_freq=freq, calls=calls,
                                    config=LoopDetectionConfig())
            if verdict.warning:
                warnings.append((round, verdict.warning))
        assert len(warnings) == 1 and warnings[0][0] == 9  # 0 基第 10 轮
        assert "30" in warnings[0][1]


class TestRound2Remediation:
    """overrides 生效阈值对校验剔除 / 内核级读取工具豁免 / 已知工具名单豁免。"""

    def test_partial_override_hard_below_effective_warn_dropped(self):
        from Agent.runtime.middlewares.loop_detection import drop_invalid_overrides

        config = LoopDetectionConfig(overrides={
            "search_heritage_knowledge": {"hard": 1},          # 回落 warn=3 → (3,1) 非法
            "query_heritage_graph": {"warn": 2, "hard": 4},  # 合法保留
        })
        sanitized = drop_invalid_overrides(config)
        assert "search_heritage_knowledge" not in sanitized.overrides
        assert "query_heritage_graph" in sanitized.overrides
        # 首次调用不再即硬停
        verdict = evaluate_loop(window=[], tool_freq={}, calls=[
            {"name": "query_heritage_graph", "arguments": {"name": "皮影"}}],
            config=sanitized)
        assert verdict.hard_stop_tool is None

    def test_kernel_read_tool_repeated_calls_never_hard_stop(self):
        """内核级：read_working_draft 连续 6 次全部执行
 （读-改-读是收尾预留的官方工作流，不得硬停）。"""
        import asyncio

        from langgraph.checkpoint.memory import InMemorySaver

        from Agent.core.contracts import InMemoryRuntimeEventStore, for_testing
        from Agent.runtime import ModelResponse, RuntimeEventProjector, ToolExecutor
        from Agent.runtime.loop.agent_kernel import KernelContext, build_agent_loop_graph
        from Agent.runtime.loop.agent_state import initial_agent_state
        from Agent.runtime.loop.support import LoopRuntimeContext
        from Agent.tests.contract._runtime_fakes import FakeModel, make_tool, tool_call

        executed = []

        async def read_draft(**kwargs):
            executed.append(kwargs)
            return {"draft": "x"}

        responses = [
            ModelResponse(content="", tool_calls=[
                tool_call(f"c{i}", "read_working_draft")], token_usage=1)
            for i in range(6)
        ]
        responses.append(ModelResponse(content="完成", done=True, token_usage=2))
        model = FakeModel(responses)
        store = InMemoryRuntimeEventStore()
        rt = LoopRuntimeContext(model=model,
            executor=ToolExecutor([make_tool("read_working_draft", read_draft)],
                                  default_timeout_seconds=10),
            projector=RuntimeEventProjector(store), limits=for_testing(),
            is_cancelled=lambda: False)
        ctx = KernelContext(rt=rt, run_id="r-read", thread_id="t-read")
        graph, adapter = build_agent_loop_graph(checkpointer=InMemorySaver())
        adapter.kernel = ctx
        final = asyncio.run(graph.ainvoke(
            initial_agent_state(user_input="读", deadline_seconds=600),
            {"configurable": {"thread_id": "ckpt:r-read"}},
            context=ctx, durability="sync"))
        assert len(executed) == 6
        assert final["content_parts"][-1] == "完成"

    def test_weather_and_web_tools_are_configurable_names(self):
        from Agent.runtime.middlewares.loop_detection import self_known

        for name in ("lookup_travel_weather", "lookup_travel_transit",
                     "query_heritage_graph", "internet_search", "fetch_webpage",
                     "amap_maps_weather"):
            assert self_known(name), name
        assert not self_known("totally_bogus_tool")
