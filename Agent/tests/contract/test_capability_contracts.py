# -*- coding: utf-8 -*-
"""Capability 契约测试：ToolDescriptor 权限/风险扩展、HarnessDependencies
capability 依赖注入（递归不可变、外部引用不泄漏）、新模块不 import 旧业务。
"""

import asyncio
import importlib
import inspect
import re

import pytest
from pydantic import ValidationError

from Agent.core.contracts import (
    ContextAssembler,
    ErrorCode,
    HarnessDependencies,
    MessageReference,
    SummaryReference,
    ToolDescriptor,
    for_testing,
    new_plan_id,
    new_run_id,
    new_thread_id,
    new_artifact_id,
)
from Agent.core.contracts.context import (
    AssemblyBudget,
    ContextOutput,
    ContextRequest,
)
from Agent.context.v1_context import PriorityContextAssembler
from Agent.knowledge import (
    InMemoryKnowledgeRetrieval,
    KnowledgeEvidence,
    RetrievalRequest,
)
from Agent.observability import NoopObservability
from Agent.personalization import InMemoryUserMemory, UserMemoryFact
from Agent.prompts.skills_v1 import (
    BuiltinSkill,
    InMemorySkillLoader,
    SkillSelection,
)
from Agent.runtime import (
    AsyncTool,
    InMemoryPermissionProvider,
    ToolCallRequest,
    ToolExecutor,
)

from _runtime_fakes import SeededTranscriptContext


class TestToolDescriptorExtended:
    """B04 向后兼容扩展：permission_required / risk_level（可选）。"""

    def test_default_values_backward_compatible(self):
        desc = ToolDescriptor(
            name="weather", description="天气", input_schema={}, timeout_seconds=10,
        )
        assert desc.permission_required is None
        assert desc.risk_level == "low"

    def test_explicit_values(self):
        desc = ToolDescriptor(
            name="export_pdf", description="导出", input_schema={},
            timeout_seconds=30, permission_required="export",
            risk_level="medium",
        )
        assert desc.permission_required == "export"
        assert desc.risk_level == "medium"

    def test_immutable_after_extension(self):
        desc = ToolDescriptor(
            name="t", description="t", input_schema={}, timeout_seconds=1,
            permission_required="p", risk_level="high",
        )
        with pytest.raises(ValidationError):
            desc.risk_level = "low"


class TestHarnessDependenciesCapabilities:
    """HarnessDependencies 新增 capability 依赖：递归不可变、describe 更新。"""

    def _deps(self, **kwargs):
        base = dict(limits=for_testing())
        base.update(kwargs)
        return HarnessDependencies(**base)

    def test_capability_fields_optional(self):
        deps = self._deps()
        state = deps.describe()
        assert state["skill_loader"] is False
        assert state["knowledge_retrieval"] is False
        assert state["user_memory"] is False
        assert state["observability"] is False

    def test_inject_capabilities(self):
        deps = self._deps(
            skill_loader=InMemorySkillLoader(),
            knowledge_retrieval=InMemoryKnowledgeRetrieval(),
            user_memory=InMemoryUserMemory(),
            observability=NoopObservability(),
        )
        state = deps.describe()
        assert state["skill_loader"] is True
        assert state["knowledge_retrieval"] is True
        assert state["user_memory"] is True
        assert state["observability"] is True
        assert deps.require("skill_loader") is not None

    def test_require_missing_capability_fails(self):
        deps = self._deps()
        with pytest.raises(AttributeError, match="knowledge_retrieval"):
            deps.require("knowledge_retrieval")

    def test_extras_still_deeply_immutable(self):
        source = {"nested": {"x": 1}}
        deps = self._deps(extras=source)
        source["nested"]["x"] = 99  # 外部修改不泄漏
        assert deps.extras["nested"]["x"] == 1
        with pytest.raises(TypeError):
            deps.extras["nested"]["x"] = 2

    def test_container_frozen_still_holds(self):
        import dataclasses
        deps = self._deps()
        with pytest.raises(dataclasses.FrozenInstanceError):
            deps.limits = for_testing()


class TestNoLegacyImport:
    """新架构模块不得 import 旧业务模块（隔离检查）。"""

    #: 已退役的旧栈包前缀；``Agent.tools`` 自 B07 结构批次起是正式工具包，
    #: 不再是禁区（其依赖边界由本文件 test_tools_package_boundary 单独锁定）。
    _LEGACY_PREFIXES = ("Agent.agent", "Agent.api", "Agent.memory",
                        "Agent.services")

    @pytest.mark.parametrize(
        "module_path",
        [
            "Agent.knowledge",
            "Agent.personalization",
            "Agent.observability",
            "Agent.context.v1_context",
            "Agent.core.contracts.context",
            "Agent.prompts.skills_v1",
        ],
    )
    def test_new_modules_do_not_import_legacy(self, module_path):
        mod = importlib.import_module(module_path)
        # 遍历模块代码，确认源码不含旧业务 import
        source = inspect.getsource(mod)
        # 边界断言：``Agent.api`` 不得误匹配现行的 ``Agent.api_v1``，故用词边界。
        forbidden = re.compile(
            r"^\s*(?:from|import)\s+(?:"
            + "|".join(re.escape(p) for p in self._LEGACY_PREFIXES)
            + r")(?![\w_])",
            re.M,
        )
        match = forbidden.search(source)
        assert match is None, f"{module_path} 引用了旧业务模块: {match.group(0) if match else ''}"


class TestUniqueContextProtocol:
    """唯一 Context 协议：核心注入边界使用 ContextRequest -> ContextOutput。"""

    def test_no_mapping_any_context_assembler_in_core(self):
        import Agent.core.contracts.protocols as P
        sig = str(inspect.signature(ContextAssembler.assemble))
        assert "ContextRequest" in sig and "ContextOutput" in sig
        assert "Mapping" not in sig, "不得再保留 Mapping[str, Any] -> Any 占位"
        assert P.ContextAssembler is ContextAssembler

    def test_harness_dependencies_uses_unique_context_protocol(self):
        import Agent.core.contracts.protocols as P
        # context_assembler 字段类型必须是唯一协议
        from dataclasses import fields
        deps_fields = {f.name: f.type for f in fields(HarnessDependencies)}
        assert "context_assembler" in deps_fields
        assert P.ContextAssembler is ContextAssembler

    def test_context_protocol_in_core_not_import_agent_context(self):
        import Agent.core.contracts.context as cc
        source = inspect.getsource(cc)
        assert "import Agent.context" not in source
        assert "from Agent.context" not in source

    def test_priority_assembler_conforms_to_unique_protocol(self):
        seeded = SeededTranscriptContext(thread_id=new_thread_id())
        asm = PriorityContextAssembler(
            system_instruction="sys", transcript_resolver=seeded.resolver(),
        )
        assert isinstance(asm, ContextAssembler)


def _cmsg(tid: str, suffix: str = "u") -> MessageReference:
    return MessageReference(thread_id=tid, message_id=f"msg-{new_run_id()}-{suffix}")


def _csref(tid: str) -> SummaryReference:
    return SummaryReference(thread_id=tid, from_sequence=1,
                            to_sequence=20, summary_id=new_artifact_id())


class TestB04RecursiveImmutability:
    """B04 公共对象递归不可变：外部修改不泄漏、嵌套不可写、JSON roundtrip。"""

    def _budget(self):
        return AssemblyBudget(total_tokens=10000, per_source_tokens={})

    def test_context_output_sections_immutable(self):
        seeded = SeededTranscriptContext(thread_id=new_thread_id())
        ref = seeded.append("user", "窗口正文")
        req = ContextRequest(
            thread_id=seeded.thread_id, user_input="你好",
            actor_user_id=seeded.actor_user_id,
            recent_window_refs=[ref], budget=self._budget(),
        )
        out = PriorityContextAssembler(
            system_instruction="sys", transcript_resolver=seeded.resolver(),
        ).assemble(req)
        # 外部修改不泄漏：sections 是 tuple[mappingproxy]
        assert isinstance(out.sections, tuple)
        with pytest.raises(TypeError):
            out.sections[0]["text"] = "tampered"  # mappingproxy 不可写
        dumped = out.model_dump(mode="json")
        assert isinstance(dumped["sections"], list)  # JSON 逆转换可用

    def test_evidence_provenance_recursive_immutable(self):
        prov = {"collection": "c", "meta": {"seq": 1}}
        ev = KnowledgeEvidence(source_type="vector", content="x", score=0.5,
                               provenance=prov)
        prov["meta"]["seq"] = 2  # 外部修改不泄漏
        assert ev.provenance["meta"]["seq"] == 1
        with pytest.raises(TypeError):
            ev.provenance["meta"]["seq"] = 3
        dumped = ev.model_dump(mode="json")
        assert dumped["provenance"]["meta"]["seq"] == 1

    def test_skill_permitted_tools_immutable(self):
        tools = ["a"]
        skill = BuiltinSkill(name="s", version="1.0.0", applicability="x",
                             instruction="i", permitted_tools=tools)
        tools.append("injected")  # 外部修改不泄漏
        assert skill.permitted_tools == ("a",)
        with pytest.raises((AttributeError, TypeError)):  # tuple 无 append 且不可变
            skill.permitted_tools.append("b")  # type: ignore[attr-defined]

    def test_skill_selection_active_immutable(self):
        sel = SkillSelection(active=["b", "a"])
        assert sel.active == ("b", "a")
        with pytest.raises(AttributeError):
            sel.active.append("c")  # type: ignore[attr-defined]

    def test_context_request_lists_immutable(self):
        tid = new_thread_id()
        refs = [_cmsg(tid, "1")]
        req = ContextRequest(
            thread_id=tid, user_input="x", recent_window_refs=refs,
            budget=self._budget(),
        )
        refs.append(_cmsg(tid, "2"))  # 外部修改不泄漏（MessageReference 冻结）
        assert len(req.recent_window_refs) == 1
        assert req.recent_window_refs[0] is refs[0]


class TestContextAnyBypassGuard:
    """Context 禁止对象防绕过：object()/敏感对象不能进入 memory/knowledge。"""

    def _budget(self):
        return AssemblyBudget(total_tokens=10000, per_source_tokens={})

    def test_object_rejected_in_memory_facts(self):
        with pytest.raises(ValidationError, match="只接受 UserMemoryFact"):
            ContextRequest(
                thread_id=new_thread_id(), user_input="x",
                memory_facts=[object()], budget=self._budget(),
            )

    def test_service_client_rejected_in_memory_facts(self):
        class ServiceClient:
            pass
        with pytest.raises(ValidationError, match="只接受 UserMemoryFact"):
            ContextRequest(
                thread_id=new_thread_id(), user_input="x",
                memory_facts=[ServiceClient()], budget=self._budget(),
            )

    def test_object_rejected_in_knowledge_evidence(self):
        with pytest.raises(ValidationError, match="只接受 KnowledgeEvidence"):
            ContextRequest(
                thread_id=new_thread_id(), user_input="x",
                knowledge_evidence=[object()], budget=self._budget(),
            )

    def test_legit_fact_and_evidence_accepted(self):
        fact = UserMemoryFact(fact_id="f1", user_id="u1", content="偏好自驾",
                              source_message_id="m1", source_thread_id="t1")
        ev = KnowledgeEvidence(source_type="vector", content="皮影戏", score=0.9)
        tid = new_thread_id()
        req = ContextRequest(
            thread_id=tid, user_input="x",
            memory_facts=[fact], knowledge_evidence=[ev],
            recent_window_refs=[_cmsg(tid)], plan_id=new_plan_id(),
            summary_reference=_csref(tid),
            budget=self._budget(),
        )
        assert req.memory_facts[0] is fact
        assert req.knowledge_evidence[0] is ev


class TestToolAuthorizationBoundary:
    """工具执行前授权：无权限不调用实现、统一错误、tool_call_id 关联。"""

    async def _noop(self, **kwargs):
        return {"ok": True}

    def _executor(self, tools, provider):
        return ToolExecutor(tools, default_timeout_seconds=10,
                            permission_provider=provider)

    def test_no_permission_tool_executes(self):
        async def echo(**kwargs):
            return {"echo": kwargs.get("value")}
        ex = self._executor(
            [AsyncTool(ToolDescriptor(name="echo", description="echo",
                                      input_schema={}, timeout_seconds=10), echo)],
            provider=None,
        )
        result = asyncio.run(ex.execute_one(
            ToolCallRequest(tool_call_id="c1", name="echo", arguments={"value": 1}),
            actor_user_id="u1",
        ))
        assert result.ok is True

    def test_permission_missing_not_called(self):
        called = {"n": 0}

        async def guarded(**kwargs):
            called["n"] += 1
            return {"ok": True}

        desc = ToolDescriptor(name="guarded", description="g",
                              input_schema={}, timeout_seconds=10,
                              permission_required="export")
        ex = self._executor(
            [AsyncTool(desc, guarded)],
            provider=InMemoryPermissionProvider({"u1": {"other"}}),  # 无 export 权限
        )
        result = asyncio.run(ex.execute_one(
            ToolCallRequest(tool_call_id="c1", name="guarded"),
            actor_user_id="u1",
        ))
        assert called["n"] == 0, "无权限时不得调用工具实现"
        assert result.ok is False
        assert result.error_code is ErrorCode.THREAD_FORBIDDEN
        assert "无权调用" in result.error_message

    def test_permission_granted_executes(self):
        called = {"n": 0}

        async def guarded(**kwargs):
            called["n"] += 1
            return {"ok": True}

        desc = ToolDescriptor(name="guarded", description="g",
                              input_schema={}, timeout_seconds=10,
                              permission_required="export")
        ex = self._executor(
            [AsyncTool(desc, guarded)],
            provider=InMemoryPermissionProvider({"u1": {"export"}}),
        )
        result = asyncio.run(ex.execute_one(
            ToolCallRequest(tool_call_id="c1", name="guarded"),
            actor_user_id="u1",
        ))
        assert called["n"] == 1
        assert result.ok is True

    def test_parallel_mixed_permission_keeps_call_id(self):
        async def ok_tool(**kwargs):
            return {"r": 1}

        async def guarded(**kwargs):
            return {"r": 2}

        desc = ToolDescriptor(name="guarded", description="g",
                              input_schema={}, timeout_seconds=10,
                              permission_required="export")
        ex = self._executor(
            [
                AsyncTool(ToolDescriptor(name="ok", description="o",
                                         input_schema={}, timeout_seconds=10), ok_tool),
                AsyncTool(desc, guarded),
            ],
            provider=InMemoryPermissionProvider({"u1": {"export"}}),
        )
        results = asyncio.run(ex.execute_parallel(
            [ToolCallRequest(tool_call_id="c_ok", name="ok"),
             ToolCallRequest(tool_call_id="c_guard", name="guarded")],
            actor_user_id="u1",
        ))
        by_id = {r.tool_call_id: r for r in results}
        assert by_id["c_ok"].ok is True
        assert by_id["c_guard"].ok is True
        assert by_id["c_guard"].tool_call_id == "c_guard"

    def test_parallel_missing_permission_denied_only_for_guarded(self):
        async def ok_tool(**kwargs):
            return {"r": 1}

        async def guarded(**kwargs):
            return {"r": 2}

        desc = ToolDescriptor(name="guarded", description="g",
                              input_schema={}, timeout_seconds=10,
                              permission_required="export")
        ex = self._executor(
            [
                AsyncTool(ToolDescriptor(name="ok", description="o",
                                         input_schema={}, timeout_seconds=10), ok_tool),
                AsyncTool(desc, guarded),
            ],
            provider=InMemoryPermissionProvider({"u1": {"other"}}),  # 无 export
        )
        results = asyncio.run(ex.execute_parallel(
            [ToolCallRequest(tool_call_id="c_ok", name="ok"),
             ToolCallRequest(tool_call_id="c_guard", name="guarded")],
            actor_user_id="u1",
        ))
        by_id = {r.tool_call_id: r for r in results}
        assert by_id["c_ok"].ok is True
        assert by_id["c_guard"].ok is False
        assert by_id["c_guard"].error_code is ErrorCode.THREAD_FORBIDDEN


class TestToolsPackageBoundary:
    """``Agent.tools`` 是正式工具包，其依赖边界必须干净（B07 结构批次）。"""

    def test_tools_do_not_import_transport_or_orchestration(self):
        """工具实装不得 import 传输层与编排层（否则等于把 API/用例揉进工具）。"""
        import pathlib
        tools_dir = pathlib.Path(inspect.getfile(
            importlib.import_module("Agent.tools")
        )).parent
        forbidden = re.compile(r"^\s*(?:from|import)\s+Agent\.(?:api_v1|orchestration)(?![\w_])", re.M)
        for src in tools_dir.glob("*.py"):
            text = src.read_text(encoding="utf-8")
            match = forbidden.search(text)
            assert match is None, f"{src.name} 引用了 {match.group(0).strip() if match else ''}"
