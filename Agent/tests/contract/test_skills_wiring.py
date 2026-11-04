# -*- coding: utf-8 -*-
"""技能（skills）撰写与加载守卫（正式规格 §7.2 / 决策 D-20）。

规范见 ``Agent/skills/README.md``：**技能是文件系统资产**——每个技能一个目录，
内含 ``SKILL.md``（YAML frontmatter + markdown 正文），可选 ``references/``、
``assets/``。三级渐进加载：目录（name+description）常驻供**模型**选择；正文由
``load_skill`` 按需取回；资源再按需读。

本文件钉三件事：

1. **撰写约束**——description 要同时写"做什么"和"何时用"（含用户真实说法），
   ``allowed-tools`` 必须是**真实工具名**（曾发生：工具改名后技能仍写旧名，
   声明变成空话）；
2. **加载语义**——目录稳定排序、正文按名取、资源只在登记清单内可读（防越界）；
3. **渐进披露**——常驻上下文里的只有目录，**正文不得**预先进入；模型经
   ``load_skill`` 才拿到正文；未装配技能时不伪造。
"""

from __future__ import annotations

import ast
import asyncio
import re
from pathlib import Path

import pytest

from Agent.core.contracts import ErrorCode, for_testing, new_thread_id
from Agent.core.contracts.context import ContextSource
from Agent.prompts.skill_loader import (
    SKILLS_ROOT,
    FileSystemSkillLoader,
    SkillError,
)
from Agent.runtime import (
    HarnessRuntimeError,
    build_context_request,
    default_context_assembler,
    default_transcript_resolver,
)
from Agent.threads import (
    InMemoryThreadRepository,
    InMemoryTranscriptRepository,
    ThreadMetadata,
)
from Agent.tools.skill_tools import build_load_skill_tool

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
    **实现层**（排除 ``tests/`` 与 ``skills/``——否则技能里写什么都会"自我
    满足"）：``ask_user`` 的常量就在 ``runtime/model_provider``（transport 层
    拦截它），只扫 ``tools/`` 会误判为不存在。

    **刻意过近似**：宁可漏判一个伪造的名字，也不要把真实存在的名字误判为
    不存在——本守卫要抓的是"工具改名后技能仍写旧名"，那种名字在实现层任何
    地方都不会出现。
    """
    names: set[str] = set()
    for path in sorted(_AGENT_DIR.rglob("*.py")):
        if "tests" in path.parts or "skills" in path.parts:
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
    # Travel descriptors are generated from capability tuples, not name= AST
    # literals. Include the actual catalog, with inert installed providers.
    from types import SimpleNamespace
    from Agent.tools.travel_read_tools import build_travel_read_tools
    names.update(descriptor.name for descriptor in build_travel_read_tools(SimpleNamespace(
        geocoding=object(), weather=object(), route=object(), transit=object())).descriptors)
    return names


class TestSkillAuthoring:
    """撰写约束：目录形态、description 可路由、工具名真实。"""

    def test_covers_exactly_the_four_spec_skills(self):
        loader = FileSystemSkillLoader()
        assert {meta.name for meta in loader.catalogue()} == _SPEC_SKILLS

    def test_catalogue_is_deterministic(self):
        names = [meta.name for meta in FileSystemSkillLoader().catalogue()]
        assert names == sorted(names), "目录必须稳定排序（同一请求给同一次序）"

    def test_every_description_says_what_and_when(self):
        """description 是**唯一进上下文做路由**的部分：只写"做什么"会永远选不中。

        规范要求写清"做什么 + 何时用"，且用用户真实会说的说法。互斥关系不在此
        重复（收敛为 skills/README.md 的目录段头一行，见该文件）。
        """
        for meta in FileSystemSkillLoader().catalogue():
            assert len(meta.description) >= 32, (
                f"{meta.name} 的 description 太短（{len(meta.description)} 字）——"
                "模型无法据此判断何时该用"
            )
            # 必须能让模型区分"该用它"与"不该用它"：要么点名触发说法，
            # 要么（对通用技能）明确说明它覆盖的范围。
            assert any(
                marker in meta.description
                for marker in ("攻略", "行程", "非遗", "问答", "规划", "修改")
            ), f"{meta.name} 的 description 缺少可路由的语义标记"

    def test_allowed_tools_are_real_tool_names(self):
        """``allowed-tools`` 必须逐名存在于工具层——改名即红。

        这条针对真实发生过的缺陷：工具早已改名，技能里仍写着旧名，
        "本技能会用到这些工具"变成空话。
        """
        declared = _declared_tool_names()
        assert declared, "工具名扫描为空——守卫本身失效，不是技能定义正确"
        for meta in FileSystemSkillLoader().catalogue():
            unknown = [name for name in meta.allowed_tools if name not in declared]
            assert not unknown, (
                f"{meta.name} 声明了不存在的工具：{unknown}；工具改名时必须同步技能"
            )

    def test_skill_directory_matches_name(self):
        for meta in FileSystemSkillLoader().catalogue():
            assert (SKILLS_ROOT / meta.name / "SKILL.md").is_file()

    def test_surfacing_skills_document_controlled_blocks(self):
        """P4/P6：受控块语法必须写进技能——模型产出的唯一入口是技能指引。

        ``timeline / compare / steps / flow / choice`` 由前端渲染成组件
        （``lib/assistant-markdown.js`` 的 ``BLOCK_DEFINITIONS`` 注册表）。
        技能里不写清楚格式，模型无从输出；写错格式会回落普通文本（不吞内容）。
        新增块时必须同步两处：注册表 + 对用户可见的技能。
        """
        expected = {
            "heritage-knowledge": ("```timeline", "```compare", "```steps", "```flow"),
            "travel-planning": (
                "```timeline", "```compare", "```steps", "```flow", "```choice"),
        }
        loader = FileSystemSkillLoader()
        for name, phrases in expected.items():
            skill = loader.load(name)
            assert skill is not None, name
            for phrase in phrases:
                assert phrase in skill.body, f"{name} 未写明受控块语法：{phrase}"
        # 代码块 chrome（语言标签/高亮）依赖围栏标注语言。
        planning = loader.load("travel-planning")
        assert "```bash" in planning.body, "规划技能未引导标注代码语言"
        # P6：引导用户操作的关键动作使用 ==动作== 重点标记。
        assert "==" in planning.body, "规划技能未写明 ==动作== 重点标记"
        assert "==" in loader.load("heritage-knowledge").body, (
            "知识技能未写明 ==关键内容== 重点标记")
        # 2026-10-19 真机：模型因演出场次未核实而连续两轮跳过制作。
        report = loader.load("export-preview")
        assert "begin_report_task" in report.body and "save_travel_report" in report.body
        assert "待核实" in loader.read_resource("export-preview", "references/report-writing-spec.md")
        assert "自动保存" in report.body and "assessment" in report.body


class TestSkillLoading:
    """加载语义：正文按名取、资源受登记清单约束。"""

    def test_body_is_loaded_on_demand_and_mentions_real_tools(self):
        loader = FileSystemSkillLoader()
        declared = _declared_tool_names()
        for meta in loader.catalogue():
            skill = loader.load(meta.name)
            assert skill is not None and skill.body.strip()
            mentioned = [
                name for name in declared if name in skill.body
            ]
            assert mentioned, (
                f"{meta.name} 正文没有点名任何真实工具——技能应当组合调用既有工具"
            )

    def test_report_skill_ships_its_writing_spec_as_a_resource(self):
        skill = FileSystemSkillLoader().load("export-preview")
        assert "references/report-writing-spec.md" in skill.resources

    def test_unknown_skill_returns_none_instead_of_raising(self):
        assert FileSystemSkillLoader().load("no-such-skill") is None

    def test_resource_read_is_confined_to_the_skill_directory(self):
        """路径不得越出技能目录：这些内容会喂给模型，边界要收紧。"""
        loader = FileSystemSkillLoader()
        assert loader.read_resource("export-preview", "../SKILL.md") is None
        assert loader.read_resource("export-preview", "no/such.md") is None

    def test_malformed_skill_fails_at_load_not_at_request(self, tmp_path):
        """技能写坏了要在装配期就失败，而不是某次对话才发现目录少一条。"""
        broken = tmp_path / "broken"
        broken.mkdir()
        (broken / "SKILL.md").write_text("没有 frontmatter", encoding="utf-8")
        with pytest.raises(SkillError, match="frontmatter"):
            FileSystemSkillLoader(tmp_path)

    def test_name_must_match_its_directory(self, tmp_path):
        skill_dir = tmp_path / "mismatch"
        skill_dir.mkdir()
        (skill_dir / "SKILL.md").write_text(
            "---\nname: other\ndescription: 说明足够长足够长足够长足够长足够长"
            "足够长足够长足够长\n---\n正文\n",
            encoding="utf-8",
        )
        with pytest.raises(SkillError, match="目录名一致"):
            FileSystemSkillLoader(tmp_path)


class TestLoadSkillTool:
    """``load_skill``：模型取技能正文与资源的唯一入口，只读。"""

    def _tool(self, loader=None):
        return build_load_skill_tool(
            FileSystemSkillLoader() if loader is None else loader
        )

    def test_returns_the_body_by_name(self):
        tool = self._tool()
        result = asyncio.run(tool.func(name="travel-planning"))
        assert result["name"] == "travel-planning"
        assert result["body"] == FileSystemSkillLoader().load(
            "travel-planning").body

    def test_returns_a_registered_resource(self):
        tool = self._tool()
        result = asyncio.run(tool.func(
            name="export-preview", resource="references/report-writing-spec.md",
        ))
        assert "事实与冲突" in result["content"]

    def test_unknown_skill_reports_the_catalogue_for_self_correction(self):
        with pytest.raises(HarnessRuntimeError) as exc:
            asyncio.run(self._tool().func(name="no-such-skill"))
        assert exc.value.code is ErrorCode.VALIDATION_ERROR
        assert set(exc.value.error.details["available"]) == _SPEC_SKILLS

    def test_unregistered_resource_is_rejected(self):
        with pytest.raises(HarnessRuntimeError) as exc:
            asyncio.run(self._tool().func(
                name="export-preview", resource="../SKILL.md",
            ))
        assert exc.value.code is ErrorCode.VALIDATION_ERROR

    def test_tool_is_read_only(self):
        """只读：同名调用两次结果一致，且没有第二套写路径。"""
        tool = self._tool()
        first = asyncio.run(tool.func(name="plan-revision"))
        second = asyncio.run(tool.func(name="plan-revision"))
        assert first == second
        assert tool.descriptor.idempotent is True


class TestProgressiveDisclosure:
    """§7.2：常驻的只有目录，正文不得预先进入模型输入。"""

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
        output = default_context_assembler(
            transcript_resolver=default_transcript_resolver(
                thread_repo=thread_repo, transcript_repo=transcript_repo,
            )
        ).assemble(request)
        text = ""
        for section in output.sections:
            if section["source"] == ContextSource.SKILL_CATALOGUE.value:
                text = section["text"]
        return request, text

    def test_catalogue_is_present_for_model_selection(self):
        request, text = self._assemble("随便说点什么", FileSystemSkillLoader())
        for name in _SPEC_SKILLS:
            assert name in text, "目录里必须列出技能名，否则模型无从选择"
        assert request.skill_catalogue == text

    def test_skill_bodies_are_not_in_the_context(self):
        """正文只经 load_skill 的工具结果进入上下文——不预先塞进目录段。"""
        loader = FileSystemSkillLoader()
        _, text = self._assemble("帮我安排3天西安非遗行程", loader)
        for meta in loader.catalogue():
            body_head = loader.load(meta.name).body.strip()[:20]
            assert body_head not in text, (
                f"{meta.name} 的正文预先进入了模型输入（渐进披露被破坏）"
            )

    def test_missing_loader_means_no_catalogue(self):
        request, text = self._assemble("帮我安排3天西安非遗行程", None)
        assert request.skill_catalogue == ""
        assert text == ""


class TestReportSpecSingleSource:
    """报告撰写规格的唯一来源是技能资源（D-20：属 workflow Skill + template）。

    这是"技能真的被使用"的**确定性**一例：叙述器不是靠模型选中技能，而是必然
    在执行报告撰写——该流程的规格就该来自技能资源，而不是在提示词模块里另存
    一份（两份文本必然漂移）。
    """

    def test_report_prompt_renders_the_skill_resource(self):
        from Agent.prompts.travel_report_v1 import build_report_prompt

        spec = FileSystemSkillLoader().read_resource(
            "export-preview", "references/report-writing-spec.md",
        )
        assert spec.strip()
        assert spec.strip() in build_report_prompt("骨架"), (
            "报告提示词必须由技能资源渲染；此处若失败，说明文本又被复制回了提示词模块"
        )

    def test_missing_spec_fails_closed(self, tmp_path):
        """技能缺撰写规格 = 报告规格不可知：宁可失败，不静默降级。"""
        from Agent.prompts import travel_report_v1

        empty_root = tmp_path
        skill_dir = empty_root / "export-preview"
        skill_dir.mkdir()
        (skill_dir / "SKILL.md").write_text(
            "---\nname: export-preview\ndescription: 说明足够长足够长足够长足够长"
            "足够长足够长足够长足够长\n---\n正文\n",
            encoding="utf-8",
        )
        original = travel_report_v1.FileSystemSkillLoader
        travel_report_v1.FileSystemSkillLoader = lambda: FileSystemSkillLoader(empty_root)
        try:
            with pytest.raises(RuntimeError, match="撰写规格缺失"):
                travel_report_v1._writing_spec()
        finally:
            travel_report_v1.FileSystemSkillLoader = original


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

    def test_core_tells_the_model_how_to_get_workflow_sop(self):
        """常驻提示词必须说明技能正文的取用方式。

        真机教训（2026-10-04）：常驻提示词写着"按本轮注入的对应流程说明执行"，
        但技能正文**没有任何自动注入路径**——唯一入口是模型主动调 `load_skill`，
        而常驻提示词**零次提到它**。模型据此可能认为 SOP 已在上下文而不去取，
        或以为无事可做。
        """
        from Agent.prompts.travel_assistant_v1 import travel_assistant_instruction

        core = travel_assistant_instruction()
        assert "load_skill" in core, (
            "常驻提示词未提及 load_skill——模型无从知道技能正文要自己取"
        )
        assert "本轮注入" not in core, (
            "残留关键词激活时代的承诺：技能正文没有自动注入路径"
        )

    def test_core_pins_the_answer_language(self):
        """回复语言必须显式约束：真机里模型用英文回中间说明。

        提示词全程中文但**从未要求用中文回复**，模型（DeepSeek）在工具调用前
        的说明句用了英文，用户在对话流里直接看到 "I'll start by reviewing..."。
        这不是模型自选风格的小事——产品面向中文用户，语言是交互契约。
        """
        from Agent.prompts.travel_assistant_v1 import travel_assistant_instruction

        core = travel_assistant_instruction()
        assert "简体中文" in core, "常驻提示词未约束回复语言"

    def test_core_bans_internal_identifiers_in_user_facing_text(self):
        """P-C：常驻提示词必须禁止正文复述内部编号/系统词汇。

        真机里模型把 heritage-22、草稿编号、"知识库/图谱"写进了面向用户的
        回复——内部定位词汇不该让用户看到（来源明细由界面"参考来源"承载）。
        """
        from Agent.prompts.travel_assistant_v1 import travel_assistant_instruction

        core = travel_assistant_instruction()
        assert "heritage-" in core and "不得出现" in core, (
            "常驻提示词未约束内部标识复述"
        )

    def test_core_pins_answer_structure_rules(self):
        """P4/P6：常驻提示词须约束"标题独立成行 / 过程不进正文 / 受控块入口"。

        真机缺陷：模型把标题粘在句尾（"……我重试一次。## 陕西皮影戏"），"##"
        以字面显示；并把"我先读取……接口超时了我重试一次"这类过程叙述写进
        正文。前端已有兜底修复，但根因侧要靠这里压住。
        """
        from Agent.prompts.travel_assistant_v1 import travel_assistant_instruction

        core = travel_assistant_instruction()
        for phrase in ("独立成行", "不要写进正文", "受控块",
                       "流程图", "选择卡", "代码围栏",
                       "导语", "==动作==", "技能",
                       "辅助资料未知", "核心未知", "begin_report_task"):
            assert phrase in core, f"结构纪律缺失：{phrase}"

    def test_core_carries_no_workflow_sop(self):
        from Agent.prompts.travel_assistant_v1 import travel_assistant_instruction

        core = travel_assistant_instruction()
        for tool_name in ("refresh_working_itinerary", "prepare_travel_report",
                          "save_travel_report", "edit_working_draft"):
            assert tool_name not in core, (
                f"工作流 SOP 又写回了常驻提示词（{tool_name}）——"
                "按 D-20 它属于按需加载的技能"
            )


def test_descriptions_stay_bounded():
    """description 必须有长度上限——它是**每轮都付费**的常驻段。

    四条 description 此前共 767 字符，其中 8 处是互相指向的互斥清单（同一
    排除关系出现两次）。Claude Code 把 description + when_to_use 截断在
    1536 字符；本仓只有 4 条，用更严的 256 字符/条，把成本从"每轮固定"
    压到"按需加载正文"。互斥关系收敛为目录段头一行（见 skills/README.md）。
    """
    catalogue = FileSystemSkillLoader().catalogue()
    assert catalogue, "技能目录为空"
    for meta in catalogue:
        assert len(meta.description) <= 256, (
            f"{meta.name} 的 description 为 {len(meta.description)} 字符，"
            "超过 256 上限——常驻段必须短，细节放正文按需加载"
        )
