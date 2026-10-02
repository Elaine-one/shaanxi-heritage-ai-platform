# -*- coding: utf-8 -*-
"""Built-in Skill 撰写与接线守卫（正式规格 §7.2 / 决策 D-20）。

三层，各钉一类缺陷：

1. **撰写约束**——``applicability`` 是路由字段而不是简介（触发词非空、
   可被 ``select`` 命中）；``permitted_tools`` 必须是**真实工具名**。
   后者针对已发生的真实缺陷：工具改名后 manifest 仍写着旧名
   （``route_preview``/``plan_edit``/``heritage_search``），交集为空，
   接线即空转。
2. **选择语义**——最小 active set、确定性排序；空/纯空白触发词不得
   恒定命中（``"" in text`` 恒真会让技能指令常驻模型输入）。
3. **渐进披露**——只有本次选中的技能其 instruction/output_rule 进入模型
   输入，**未选中技能的指令不得出现**；loader 缺席时不选也不伪造。
"""

from __future__ import annotations

import ast
import re
from pathlib import Path

import pytest

from Agent.core.contracts.context import ContextSource
from Agent.core.contracts import for_testing, new_thread_id
from Agent.prompts.skills_v1 import BuiltinSkill, InMemorySkillLoader
from Agent.runtime import (
    build_context_request,
    default_context_assembler,
    default_transcript_resolver,
)
from Agent.threads import (
    InMemoryThreadRepository,
    InMemoryTranscriptRepository,
    ThreadMetadata,
)

#: 规格 §7.2 固定的四类技能（不做 marketplace，不得增删）。
_SPEC_SKILLS = {
    "travel-planning", "plan-revision", "heritage-knowledge", "export-preview",
}

_AGENT_DIR = Path(__file__).resolve().parents[2]

#: 模块级全大写常量名（``XXX_TOOL``、``XXX_TOOL_NAME``、``READ_WORKING_DRAFT``、
#: ``ASK_USER_TOOL_NAME`` 等命名风格并存，不做后缀白名单）。
_UPPER_CONSTANT = re.compile(r"^[A-Z][A-Z0-9_]*$")


def _declared_tool_names() -> set[str]:
    """实现层声明过的工具名（名称产地不止 ``tools/``）。

    扫描三类来源：``ToolDescriptor(name="…")`` 之类的关键字实参、模块级
    全大写字符串常量、``register("…", …)`` 注册调用。范围是整个 ``Agent/``
    **实现层**（排除 ``tests/`` 与本清单自身所在的 ``prompts/``——否则清单里
    写什么都会"自我满足"）：``ask_user`` 的常量就在 ``runtime/model_provider``
    （transport 层拦截它），只扫 ``tools/`` 会误判为不存在。

    **刻意过近似**：宁可漏判一个伪造的名字，也不要把真实存在的名字误判为
    不存在——本守卫要抓的是"工具改名后 manifest 仍写旧名"，那种名字在实现
    层任何地方都不会出现。
    """
    names: set[str] = set()
    for path in sorted(_AGENT_DIR.rglob("*.py")):
        if "tests" in path.parts or "prompts" in path.parts:
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.Call):
                for keyword in node.keywords:
                    value = keyword.value
                    if (keyword.arg == "name"
                            and isinstance(value, ast.Constant)
                            and isinstance(value.value, str)):
                        names.add(value.value)
                if (isinstance(node.func, ast.Name) and node.func.id == "register"
                        and node.args
                        and isinstance(node.args[0], ast.Constant)
                        and isinstance(node.args[0].value, str)):
                    names.add(node.args[0].value)
            elif isinstance(node, ast.Assign):
                value = node.value
                if not (isinstance(value, ast.Constant)
                        and isinstance(value.value, str)):
                    continue
                for target in node.targets:
                    if (isinstance(target, ast.Name)
                            and _UPPER_CONSTANT.match(target.id)):
                        names.add(value.value)
    return names


def _assembler(thread_repo, transcript_repo):
    return default_context_assembler(
        transcript_resolver=default_transcript_resolver(
            thread_repo=thread_repo, transcript_repo=transcript_repo,
        )
    )


def _section_text(output, source: ContextSource) -> str:
    for section in output.sections:
        if section["source"] == source.value:
            return section["text"]
    return ""


class TestManifestAuthoring:
    """撰写约束：字段可路由、工具名真实。"""

    def test_covers_exactly_the_four_spec_skills(self):
        loader = InMemorySkillLoader()
        assert {skill.name for skill in loader.list_skills()} == _SPEC_SKILLS

    def test_every_skill_is_routable_and_complete(self):
        """``applicability`` 必须能真的被路由命中，instruction/output_rule 非空。"""
        for skill in InMemorySkillLoader().list_skills():
            triggers = [
                word.strip() for word in skill.applicability.split("/")
                if word.strip()
            ]
            assert triggers, f"{skill.name} 没有可用触发词——永远选不中它"
            assert all(len(word) >= 2 for word in triggers), (
                f"{skill.name} 存在单字触发词：{triggers}——过短会误触发"
            )
            assert skill.instruction.strip(), f"{skill.name} 指令为空"
            assert skill.output_rule.strip(), f"{skill.name} 输出规则为空"
            assert skill.version.count(".") == 2, f"{skill.name} 版本非语义化"

    def test_permitted_tools_are_real_tool_names(self):
        """``permitted_tools`` 必须逐名存在于工具层——改名即红。

        这条针对真实发生过的缺陷：工具早已改名，manifest 仍写
        ``route_preview``/``plan_edit``/``heritage_search``，三个名字全仓
        只存在于 manifest 自身，"技能声明可用工具"变成空话。
        """
        declared = _declared_tool_names()
        assert declared, "工具名扫描为空——守卫本身失效，不是 manifest 正确"
        for skill in InMemorySkillLoader().list_skills():
            unknown = [name for name in skill.permitted_tools
                       if name not in declared]
            assert not unknown, (
                f"{skill.name} 声明了不存在的工具：{unknown}；"
                "工具改名时必须同步 manifest"
            )

    def test_permitted_tools_have_no_duplicates(self):
        for skill in InMemorySkillLoader().list_skills():
            names = list(skill.permitted_tools)
            assert len(names) == len(set(names)), f"{skill.name} 工具有重复项"


class TestSelectionSemantics:
    """选择语义：最小、确定、空触发词不得恒定命中。"""

    def test_unrelated_input_selects_nothing(self):
        assert InMemorySkillLoader().select("你好").refs == []

    def test_relevant_input_selects_a_minimal_deterministic_set(self):
        loader = InMemorySkillLoader()
        first = loader.select("帮我安排3天西安非遗行程").refs
        assert first == sorted(first), "active set 必须稳定排序"
        assert first == loader.select("帮我安排3天西安非遗行程").refs
        assert set(first) <= _SPEC_SKILLS

    def test_blank_trigger_never_matches(self):
        """空/纯空白触发词必须被忽略：``"" in text`` 恒真会使命令常驻。

        用一个合成 manifest 直接钉住匹配器本身——真实 manifest 不该出现
        空触发词，但匹配器不能依赖"上游没写错"。
        """
        loader = InMemorySkillLoader(manifest=(
            BuiltinSkill(
                name="broken", version="1.0.0",
                applicability="行程//  /",  # 含空段与纯空白段
                instruction="不该被选中",
            ),
        ))
        assert loader.select("完全没有关键词的输入").refs == []


class TestCorePromptSplit:
    """常驻与技能的边界（D-20：core = 身份/安全/状态与交互/**工具使用**/边界）。

    这一对守卫防的是两个方向的漂移：工具使用规则被搬进技能（未命中技能时
    就丢了），或工作流 SOP 又长回常驻提示词（回到"每个请求都为无关指令付费"）。
    """

    def test_core_keeps_tool_use_rules(self):
        from Agent.prompts.travel_assistant_v1 import travel_assistant_instruction

        core = travel_assistant_instruction()
        for phrase in (
            "天气查游览地点与对应行程日期",   # 单独问天气也适用
            "internet_search",               # 联网查询规则
            "不可信资料",                     # 资料≠指令
            "不虚构调用",                     # 工具缺席的边界
        ):
            assert phrase in core, f"工具使用规则被搬出了常驻提示词：{phrase}"

    def test_core_carries_no_workflow_sop(self):
        from Agent.prompts.travel_assistant_v1 import travel_assistant_instruction

        core = travel_assistant_instruction()
        for tool_name in ("refresh_working_itinerary", "prepare_travel_report",
                          "edit_working_draft"):
            assert tool_name not in core, (
                f"工作流 SOP 又写回了常驻提示词（{tool_name}）——"
                "按 D-20 它属于按需注入的技能"
            )


class TestReportSkillSingleSource:
    """报告撰写规格的唯一来源是 ``export-preview`` 技能（D-20 资产分类）。

    这是"技能真的被使用"的**确定性**一例：报告叙述器不是靠关键词选中技能，
    而是**必然**在执行报告撰写——该流程的规格就该来自技能，而不是在提示词
    模块里另存一份（两份文本必然漂移）。
    """

    def test_report_prompt_renders_the_skill_authoring_rule(self):
        from Agent.prompts.travel_report_v1 import build_report_prompt

        rule = InMemorySkillLoader().load("export-preview").authoring_rule
        assert rule.strip(), "export-preview 必须定义撰写规格"
        assert rule in build_report_prompt("骨架"), (
            "报告提示词必须由技能渲染；此处若失败，说明文本又被复制回了提示词模块"
        )

    def test_missing_authoring_rule_fails_closed(self):
        """技能缺撰写规格 = 报告规格不可知：宁可导入期失败，不静默降级。"""
        from Agent.prompts import travel_report_v1

        class _EmptyLoader:
            def __init__(self, *args, **kwargs) -> None:
                pass

            def load(self, name: str):
                return None

        original = travel_report_v1.InMemorySkillLoader
        travel_report_v1.InMemorySkillLoader = _EmptyLoader
        try:
            with pytest.raises(RuntimeError, match="撰写规格缺失"):
                travel_report_v1._authoring_rule()
        finally:
            travel_report_v1.InMemorySkillLoader = original


class TestProgressiveDisclosure:
    """§7.2：inactive skill instruction 不得进入 model prompt。"""

    def _assemble(self, user_input, skill_loader):
        thread_repo = InMemoryThreadRepository()
        transcript_repo = InMemoryTranscriptRepository()
        thread_id = new_thread_id()
        thread_repo.create(ThreadMetadata(thread_id=thread_id, user_id="u1"))
        request = build_context_request(
            thread_id=thread_id, actor_user_id="u1", user_input=user_input,
            transcript_repo=transcript_repo, plan_repo=None,
            limits=for_testing(), skill_loader=skill_loader,
        )
        output = _assembler(thread_repo, transcript_repo).assemble(request)
        return request, _section_text(output, ContextSource.ACTIVE_SKILL)

    def test_active_skill_instruction_reaches_the_model_input(self):
        loader = InMemorySkillLoader()
        marker = loader.load("travel-planning").instruction[:30]
        request, text = self._assemble("帮我安排3天西安非遗行程", loader)
        assert "travel-planning" in request.active_skill_refs
        assert marker in text, "选中的技能其指令必须进入模型输入"

    def test_inactive_skill_instruction_never_reaches_the_model_input(self):
        loader = InMemorySkillLoader()
        other = loader.load("export-preview").instruction[:30]
        request, text = self._assemble("帮我安排3天西安非遗行程", loader)
        assert "export-preview" not in request.active_skill_refs
        assert other not in text, "未选中技能的指令不得进入模型输入"

    def test_output_rule_is_injected_with_the_instruction(self):
        loader = InMemorySkillLoader()
        rule = loader.load("heritage-knowledge").output_rule[:20]
        _, text = self._assemble("这个项目的传承人是谁", loader)
        assert rule in text, "输出/交互规则必须与指令一同注入"

    def test_writing_spec_is_not_injected_into_the_chat_model(self):
        """产出撰写规格只给**产出模型**，不进对话模型——D-20：不为无关指令付费。"""
        rule = InMemorySkillLoader().load("export-preview").authoring_rule
        request, text = self._assemble("帮我出一份攻略预览", InMemorySkillLoader())
        assert "export-preview" in request.active_skill_refs
        assert rule[:20] not in text, "撰写规格被注入到了对话模型"

    def test_missing_loader_selects_nothing_and_fabricates_nothing(self):
        """loader 缺席 = 能力未装配：不选、不注入，也不报错。"""
        request, text = self._assemble("帮我安排3天西安非遗行程", None)
        assert tuple(request.active_skill_refs) == ()
        assert tuple(request.active_skill_instructions) == ()
        assert text == ""
