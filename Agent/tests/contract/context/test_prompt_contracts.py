# -*- coding: utf-8 -*-
"""提示词单一来源契约。

锁定五件事：

1. **fragments 单一来源**——``prompts.fragments`` 注册的规则块不得在任何
   生产提示词载体（工具描述/schema 字面量、常驻核、技能 SKILL.md）里存在
   第二份字面拷贝（归一化 24 字符滑窗，限定在这些规则块上）；每个片段
   至少被 1 个生产载体**渲染结果**包含（防死片段）；runtime/orchestration
   流程文案（report_task_policy/steps/support/knowledge_answer）做
   **只读监测**，与片段的字面重叠必须为零（防止同一规则在流程文案中
   再次出现重复手写维护）；报告保存工具描述与其宿主技能的重叠以基线防增长
   （剩余重叠 = 参数/返回状态契约，写作规范归技能）；
2. **技能 include 展开**——``{{fragment:名称}}`` 在装配期展开；未知名/坏
   语法 fail-closed；全部技能加载后无残留 ``{{``；各片段按注册文本
   钉住（``TestVerbatimRestoration``），片段文本被改写时测试失败；
3. **描述 token 预算**——工具 description 是每轮付费的常驻段，按
   ``estimate_wire_tokens`` 断言上限。上限取当前实测基线：update_draft /
   ask_user / start_planning 分别为 775 / 510 / 350 tok——禁止以删契约
   信息换达标；
4. **常驻前提**——start_planning 描述指向 update_draft 的前提是三工具
   （ask_user/update_draft/start_planning）常驻且同轮可见：装配源码
   （``_DEFERRED_TOOLS``）与 StaticToolCatalog 实际面双重锁定；
5. **关键契约关键词**——quote/withdraw/defer/assumptions/预算原话 等调用
   契约词必须仍在（瘦身不得丢契约必需信息）。
"""

from __future__ import annotations

import ast
import re
from pathlib import Path

import pytest

from Agent.prompts import fragments
from Agent.prompts.skill_loader import FileSystemSkillLoader, SkillError
from Agent.prompts.travel_assistant_v1 import travel_assistant_core_instruction
from Agent.runtime.models.token_estimation import estimate_wire_tokens
from Agent.tools.agent_tools import (
    _ASK_USER_DESCRIPTION,
    _START_PLANNING_DESCRIPTION,
    _UPDATE_DRAFT_DESCRIPTION,
)

AGENT_DIR = Path(__file__).resolve().parents[3]
SKILLS_ROOT = AGENT_DIR / "skills"

#: 片段字面拷贝检测窗口（与实测脚本同口径）。
_SHINGLE = 24

#: 参与单一来源检测的提示词载体**源文件**（原始文本，未渲染）。
#: agent_tools.py 不进全文件扫描——工具描述经 AST 提取的描述/schema
#: 字面量单独检测（见 ``_prompt_carrier_texts``），避免把运行时回执
#: next_step 文案误计为提示词拷贝。
_CARRIER_SOURCES = (
    AGENT_DIR / "prompts" / "travel_assistant_v1.py",
    *(SKILLS_ROOT / name / "SKILL.md" for name in (
        "travel-planning", "plan-revision", "heritage-knowledge", "export-preview",
    )),
)

#: 只读监测的 runtime/orchestration 流程文案源：与任何片段的字面重叠
#: 必须为零——流程注记需要复用规则文本时引用 ``prompts.fragments``。
_RUNTIME_SOURCES = (
    "orchestration/report/report_task_policy.py",
    "runtime/loop/agent_kernel/steps.py",
    "runtime/loop/support.py",
    "orchestration/knowledge_answer.py",
)

#: 报告保存工具描述与其宿主技能允许的最大重叠窗口数（实测基线）。
#: 工具描述只保留参数/返回状态契约，写作规范归 export-preview 技能；
#: 剩余重叠是返回状态/标题表述的最小契约，此处只防增长。
_REPORT_TOOL_SKILL_OVERLAP_BASELINE = 123

#: 被收拢规则 → 承载它的技能（include 占位符应在这些文件里）。
_FRAGMENT_SKILL_HOSTS = {
    "PROPOSITION_DISCIPLINE_SKILL": "travel-planning",
    "WORKING_PLAN_SYNC": "travel-planning",
    "REPORT_LOCAL_EDIT_SKILL": "export-preview",
}


#: 工具名是跨载体**通用词汇**（提示词里合法地到处点名工具），不是规则块
#: 信号——归一化时掩掉，避免 "start_planning / update_draft 的" 这类工具
#: 名共现被误计为拷贝；规则块的主体是中文行文，真实拷贝仍会被其余窗口
#: 命中。键为**归一化后**的形态（下划线已被去除）。
_GENERIC_TOOL_NAMES = ("startplanning", "updatedraft", "askuser")


def _normalize(text: str) -> str:
    """与实测同口径的归一化：去空白/加粗/反引号等 Markdown 修饰。"""
    normalized = re.sub(r"[\s`*_]+", "", text)
    for tool in _GENERIC_TOOL_NAMES:
        normalized = normalized.replace(tool, "#")
    return normalized


def _shingles(text: str, k: int = _SHINGLE) -> set[str]:
    """规则文本窗口：仅保留**含中文**的窗口（工具名已掩码，见 _normalize）。"""
    return {
        text[i:i + k] for i in range(len(text) - k + 1)
        if re.search(r"[\u4e00-\u9fff]", text[i:i + k])
    }


def _prompt_carrier_texts() -> dict[str, str]:
    """参与单一来源检测的载体文本（**提示词字面量**，不含运行时回执文案）。

    - 4 个 SKILL.md 原文（占位符形态）；
    - 常驻静态核源文件全文（单一模板字符串）；
    - agent_tools 三条工具描述常量与描述符 builder 的 schema 说明字面量
      （AST 提取 str 常量）——工具的运行时回执 next_step 文案不属提示词
      载体，不在本契约范围；
    - report_preparation 两个报告工具描述符 builder 的描述/schema 字面量
      （同一提取口径；工具与技能的剩余重叠由专用基线测试防增长）。
    """
    carriers: dict[str, str] = {
        path.name: path.read_text(encoding="utf-8") for path in _CARRIER_SOURCES
    }
    targets = {
        "_ASK_USER_DESCRIPTION", "_UPDATE_DRAFT_DESCRIPTION",
        "_START_PLANNING_DESCRIPTION",
    }
    builders = {
        "build_ask_user_descriptor", "build_update_draft_descriptor",
        "build_start_planning_descriptor", "_proposition_schema", "_action_schema",
    }
    source = (AGENT_DIR / "tools" / "agent_tools.py").read_text(encoding="utf-8")
    literals: list[str] = []
    for node in ast.walk(ast.parse(source)):
        if (isinstance(node, ast.Assign) and any(
                getattr(t, "id", None) in targets for t in node.targets)):
            scope = node
        elif (isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
                and node.name in builders):
            scope = node
        else:
            continue
        literals.extend(
            item.value for item in ast.walk(scope)
            if isinstance(item, ast.Constant) and isinstance(item.value, str)
        )
    carriers["agent_tools 描述/schema 字面量"] = "\n".join(literals)

    report_literals: list[str] = []
    report_source = (AGENT_DIR / "tools" / "report_preparation.py").read_text(
        encoding="utf-8")
    for node in ast.walk(ast.parse(report_source)):
        if (isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
                and node.name in {"report_task_descriptor",
                                  "simplified_report_descriptor"}):
            report_literals.extend(
                item.value for item in ast.walk(node)
                if isinstance(item, ast.Constant) and isinstance(item.value, str)
            )
    carriers["report_preparation 描述/schema 字面量"] = "\n".join(report_literals)
    return carriers


class TestFragmentRegistry:
    """片段注册表完整性。"""

    def test_registry_covers_module_constants(self):
        assert set(fragments.FRAGMENTS) == {
            "PROPOSITION_DISCIPLINE", "PROPOSITION_DISCIPLINE_SKILL",
            "WORKING_PLAN_SYNC", "HERITAGE_INTERESTS_GUIDANCE",
            "REPORT_LOCAL_EDIT", "REPORT_LOCAL_EDIT_SKILL",
        }

    @pytest.mark.parametrize("name", sorted(fragments.FRAGMENTS))
    def test_fragment_is_a_substantive_rule_block(self, name):
        assert len(_normalize(fragments.FRAGMENTS[name])) >= 40, (
            f"{name} 太短，不构成值得单一来源的规则块"
        )

    def test_render_fragment_fails_closed_on_unknown(self):
        with pytest.raises(KeyError, match="未知提示词片段"):
            fragments.render_fragment("NO_SUCH_FRAGMENT")


class TestFragmentSingleSource:
    """片段文本不得在任何提示词载体里存在第二份字面拷贝。"""

    @pytest.mark.parametrize("name", sorted(fragments.FRAGMENTS))
    def test_no_second_literal_copy_in_prompt_carriers(self, name):
        fragment_windows = _shingles(_normalize(fragments.FRAGMENTS[name]))
        for carrier, raw in _prompt_carrier_texts().items():
            overlap = sorted(fragment_windows & _shingles(_normalize(raw)))
            assert not overlap, (
                f"片段 {name} 的规则文本在载体「{carrier}」出现字面拷贝"
                f"（{len(overlap)} 个 {_SHINGLE} 字符窗口，如：{overlap[0]!r}）；"
                "跨载体规则只能经 prompts.fragments 引用（Python 拼常量/"
                "技能写 {{fragment:}} 占位符）"
            )

    def test_every_fragment_reaches_a_production_carrier(self):
        """每个片段至少被 1 个生产载体的**渲染结果**包含（防死片段）。"""
        loader = FileSystemSkillLoader()
        rendered = {
            "update_draft": _UPDATE_DRAFT_DESCRIPTION,
            "ask_user": _ASK_USER_DESCRIPTION,
            "start_planning": _START_PLANNING_DESCRIPTION,
            "core": travel_assistant_core_instruction(),
            **{f"skill:{meta.name}": loader.load(meta.name).body
               for meta in loader.catalogue()},
        }
        rendered_norm = {k: _normalize(v) for k, v in rendered.items()}
        for name, text in fragments.FRAGMENTS.items():
            hosts = [k for k, v in rendered_norm.items()
                     if _normalize(text) in v]
            assert hosts, f"片段 {name} 没有任何生产载体引用（死片段）"

    def test_declared_host_skills_expand_their_fragments(self):
        loader = FileSystemSkillLoader()
        for name, skill_name in _FRAGMENT_SKILL_HOSTS.items():
            body = loader.load(skill_name).body
            assert _normalize(fragments.FRAGMENTS[name]) in _normalize(body), (
                f"片段 {name} 应由技能 {skill_name} 经 include 承载"
            )

    def test_runtime_copy_sources_stay_fragment_free(self):
        """runtime/orchestration 流程文案不得手写片段的第二份字面拷贝。

        需要复用规则文本时引用 ``prompts.fragments`` 渲染；出现任何滑窗
        重叠即失败（防止已收拢的近似句回潮）。
        """
        for relative in _RUNTIME_SOURCES:
            raw = _normalize(
                (AGENT_DIR / relative).read_text(encoding="utf-8"))
            for name, text in fragments.FRAGMENTS.items():
                overlap = len(
                    _shingles(_normalize(text)) & _shingles(raw))
                assert overlap == 0, (
                    f"{relative} 与片段 {name} 的字面重叠（{overlap} 个窗口）——"
                    "规则文本必须引用 prompts.fragments，不得手写拷贝"
                )

    def test_report_save_tool_description_does_not_grow_into_skill(self):
        """报告保存工具描述与 export-preview 技能的重叠不增长。

        工具描述只保留参数/返回状态契约；流程、写作规范、查证与冲突处理
        归技能。剩余重叠（章节结构清单、assessment 状态语义、标题表述）
        是调用必需的最小契约，以实测基线防增长。
        """
        raw = _prompt_carrier_texts()["report_preparation 描述/schema 字面量"]
        skill = (SKILLS_ROOT / "export-preview" / "SKILL.md").read_text(
            encoding="utf-8")
        overlap = len(_shingles(_normalize(raw)) & _shingles(_normalize(skill)))
        assert overlap <= _REPORT_TOOL_SKILL_OVERLAP_BASELINE, (
            f"报告工具描述与 export-preview 技能的字面重叠（{overlap} 个窗口）"
            f"超过基线（{_REPORT_TOOL_SKILL_OVERLAP_BASELINE}）——"
            "写作规范与流程请写入技能，工具描述只留调用契约"
        )


class TestVerbatimRestoration:
    """被片段承载的规则行按当前文本钉住。

    占位符只替换被片段承载的子段，展开后必须还原出**整行正文**（正文不得
    改字）。片段文本若被改写（哪怕是同义改写），此处立即红——改片段必须
    同步改这里的钉住文本，保证改动是有意识的。
    """

    _TP_PROPOSITION_LINE = (
        "- **区分用户明确输入与模型推断（命题提交）**：`start_planning` / "
        "`update_draft` 的 `fields` 是受控字段 → 命题对象 `{value, quote, kind?}`："
        "`quote` 必须逐字摘自用户原话，只引当前用户消息或本轮 Ask 答案中表达该字段值"
        "的原话片段（不得转述自造；不混入被否定旧值、备选或多表达，历史原话/助手建议"
        "不作证据），`value` 用受控词表值；服务端只验 quote 存在性、受控值域、时间日历"
        "重算与状态/来源不变量；字段语义映射、否定/改口对象、上下文归属由你判断；"
        "验证失败的字段不落库，回执 `rejected` 给出原因、按 `next_step` 只重提出错字段。"
        "改口＝直接重提新命题（新值+新 quote）；"
        "否定/改口先辨对象：被否定旧值不得用 `fields` 重提或记作其他字段；"
        "撤销用 `withdraw`，明确先不定用 `defer`，均按字段提交 `{quote, expected_value}`。"
        "先核对所指条件，引用该动作原话，expected_value 填草稿当前受控值，未设置填 null。"
        "天数问题绑定 travel_days，引用原始答案，不补写单位。"
        "暂置字段系统不再追问，也不要在对话中重复询问已暂置条件，用户给出明确值后"
        "自动解除。自由消息中的数字/日期仅确属该字段时才引用，不把人数、预算等数字"
        "当天数/日期证据；预算等文本照原话记录（含“暂不确定/不限制”），不推断档位，"
        "“不设限/无所谓”是值不是 defer；相对增减（提前/推迟/多玩或少玩 N 天、"
        "再多一天）用 `relative_offset`，绝对天数用 `day_count`；无原话依据的推断"
        "放 `assumptions`（`{value, basis}`）声明，不写成用户输入，无法引用当前"
        "原话又需推断时同理；仅 withdraw/defer/assumptions 时 `fields={}`；"
        "用户只说“两个人同行”时只写 `companion_count=2`，不要推断 "
        "`companion_group=couple`（情侣/夫妻关系必须由用户明确说出）；"
        "用户没有明确具体日期时不要写 `plan_date`，保留服务端默认日期"
        "（界面与报告封面会标明建议性质）。"
    )
    _TP_SYNC_LINE = (
        "- **条件更新后按回执推进**：`start_planning` / `update_draft` 回执的 "
        "`working_plan_sync` 是服务端影响核对。`reconciled` 表示仅来源/等值表达变化"
        "已同步到现有行程，可直接生成或更新攻略；`needs_itinerary_review` 表示需求值变化"
        "（预算、节奏、同行人数等软条件也可能影响行程取舍；出发地/天数/出行方式/日期/"
        "特殊限制/具体非遗兴趣等还可能影响结构），必须先读取当前工作稿核对："
        "若现有行程仍符合最新条件、无需修改，单独调用 "
        "`update_draft(confirm_itinerary=true, fields={})` 确认现有行程；"
        "若受影响，只局部调整受影响的日期或活动并保存，再提示用户生成攻略。"
        "未核对不得直接生成或声称行程已完成核对。"
    )
    _EP_LOCAL_EDIT_LINE = (
        "2. 同一行程只改文案时，在 `begin_report_task` 用 `edit_sections` 指定修改范围，"
        "例如 `[\"title\",\"overview\"]`。指定日用 `day:2`。回执只提供相关旧文片段，"
        "视为编辑资料。首次生成、行程事实已修改或用户要求整体重写时省略。"
        "调用 `begin_report_task` 声明 `purpose`（`draft` 意向建议 / `executable` "
        "要落实核心安排）与 `core_requirements`（来自真实用户消息与需求快照；"
        "如第 N 天返回/某安排）。`purpose=executable` 时至少填一条用户明确提出的目标"
        "（日期/天数用 `date`、实际项目活动用 `include_heritage`、必看现场演出用 `performance`、"
        "指定到访用 `visit`、必须安排返程用 `return`，仅解说或自行解决的事项用 `other`，"
        "`statement` 写用户原话），不可传 `[]`；"
        "仅 `draft` 在没有额外核心要求时可传 `[]`。若回执提示核心目标缺失，按其 "
        "`next_step` 从用户消息/需求快照补全后重试，不要反复原样提交空列表。"
        "用户未指定版式时不传 `style`（默认专业手册）；明确说“旅行杂志风/杂志感”时传 "
        "`style=travel-magazine`。`begin_report_task` 成功后直接使用返回的 `operation_id`，"
        "不要重复声明或改写核心目标；工作稿来源变化时传 `supersedes_operation_id` "
        "重新绑定（版本参数可省略，服务端按本 Run 最近读取/保存的版本对齐；"
        "显式传入需用当前版本），`purpose` 与核心目标不变。"
    )

    @staticmethod
    def _body_line(body: str, prefix: str) -> str:
        matches = [line for line in body.splitlines()
                   if line.startswith(prefix)]
        assert len(matches) == 1, f"未能在技能正文定位唯一行：{prefix!r}"
        return matches[0]

    #: ``update_draft`` 描述的「命题纪律」片段文本（钉住：预算原话/否定对象/
    #: fields={} 等常驻口径不得在压缩描述时悄悄丢失）。
    _UPDATE_DRAFT_PROPOSITION_FRAGMENT = (
        "命题纪律：value 必填（受控词表值）；quote 必填且必须逐字摘自用户原话，"
        "只引当前消息或本轮 Ask 答案中表达该字段值的原话片段"
        "（服务端只验原文存在/值域/时间重算，字段语义、否定改口与归属由你判断；"
        "不得转述自造或混入被否定旧值/备选/旧话）；"
        "否定/改口先辨对象，被否定旧值不得用 fields 重提或记作其他字段；"
        "改口＝直接重提新命题（新值+新 quote）。"
        "撤销用 withdraw，先不定用 defer，字段 → {quote, expected_value}。"
        "expected_value 填当前值，未设填 null。"
        "暂置不追问，赋值后解除。天数题绑定 travel_days，原话不补单位。"
        "预算等文本照原话记录（含“暂不确定/不限制”），不推断档位；"
        "“不设限/无所谓”是值不是 defer。无原话依据的推断放 assumptions"
        "（{value, basis}），不得写成用户输入；仅 withdraw/defer/assumptions 时 fields={}。"
    )

    def test_update_draft_proposition_fragment_is_head_verbatim(self):
        assert fragments.PROPOSITION_DISCIPLINE == self._UPDATE_DRAFT_PROPOSITION_FRAGMENT

    def test_travel_planning_proposition_line_is_head_verbatim(self):
        body = FileSystemSkillLoader().load("travel-planning").body
        line = self._body_line(body, "- **区分用户明确输入与模型推断（命题提交）**：")
        assert line == self._TP_PROPOSITION_LINE

    def test_travel_planning_sync_line_is_head_verbatim(self):
        body = FileSystemSkillLoader().load("travel-planning").body
        line = self._body_line(body, "- **条件更新后按回执推进**：")
        assert line == self._TP_SYNC_LINE

    def test_export_preview_local_edit_line_is_head_verbatim(self):
        body = FileSystemSkillLoader().load("export-preview").body
        line = self._body_line(body, "2. 同一行程只改文案时")
        assert line == self._EP_LOCAL_EDIT_LINE


class TestSkillInclude:
    """``{{fragment:名称}}`` 占位符：装配期展开，未知名 fail-closed。"""

    def test_skill_sources_use_placeholders_not_literals(self):
        for name, skill_name in _FRAGMENT_SKILL_HOSTS.items():
            raw = (SKILLS_ROOT / skill_name / "SKILL.md").read_text(encoding="utf-8")
            assert f"{{{{fragment:{name}}}}}" in raw, (
                f"{skill_name}/SKILL.md 应写 {{{{fragment:{name}}}}} 占位符"
            )

    def test_loaded_body_contains_expanded_original_text(self):
        """正文注入内容最终含原文（渐进披露语义不变）。"""
        loader = FileSystemSkillLoader()
        body = loader.load("travel-planning").body
        assert "working_plan_sync" in body
        assert "confirm_itinerary=true, fields={}" in body
        assert "逐字摘自用户原话" in body

    def test_no_placeholder_residue_in_any_skill_body(self):
        """全部技能（不止 travel-planning）加载后不得残留占位符语法。"""
        loader = FileSystemSkillLoader()
        for meta in loader.catalogue():
            body = loader.load(meta.name).body
            assert "{{" not in body and "}}" not in body, (
                f"{meta.name} 正文残留未展开占位符"
            )

    @staticmethod
    def _write_skill(tmp_path: Path, body: str) -> None:
        skill_dir = tmp_path / "broken-include"
        skill_dir.mkdir()
        (skill_dir / "SKILL.md").write_text(
            "---\nname: broken-include\n"
            "description: 占位符写坏要在装配期发现而不是喂给模型"
            "占位符写坏要在装配期发现\n---\n" + body,
            encoding="utf-8",
        )

    def test_unknown_fragment_name_fails_closed(self, tmp_path):
        self._write_skill(tmp_path, "规则行：{{fragment:NO_SUCH_FRAGMENT}}\n")
        with pytest.raises(SkillError, match="未知片段占位符"):
            FileSystemSkillLoader(tmp_path)

    def test_malformed_placeholder_fails_closed(self, tmp_path):
        """占位符名称带非法字符未被匹配 → 残留占位符同样装配期报错。"""
        self._write_skill(tmp_path, "规则行：{{fragment:BAD-NAME}}\n")
        with pytest.raises(SkillError, match="未展开的片段占位符"):
            FileSystemSkillLoader(tmp_path)


class TestDescriptionBudgets:
    """工具 description token 预算（``estimate_wire_tokens``）。

    上限取当前实测基线：update_draft 775、ask_user 510、start_planning
    350 tok。描述只收未调用前构造合法调用所必需的契约块；新增篇幅优先
    复用 fragments 或放入技能正文，不以删减契约信息换达标。
    """

    @pytest.mark.parametrize(
        "description,limit",
        [
            (_UPDATE_DRAFT_DESCRIPTION, 775),
            (_ASK_USER_DESCRIPTION, 510),
            (_START_PLANNING_DESCRIPTION, 350),
        ],
    )
    def test_description_token_budget(self, description, limit):
        tokens = estimate_wire_tokens(description)
        assert tokens <= limit, (
            f"工具描述 {tokens} tok 超过预算 {limit}"
            "——常驻 schema 每轮付费，新增内容应进技能或复用 fragments"
        )

    def test_start_planning_word_tables_live_in_update_draft_fields(self):
        """start_planning 不再手写字段词表/受控值（指向 fields 参数说明）。"""
        assert "fields 参数说明" in _START_PLANNING_DESCRIPTION
        assert "departure_location（出发地）" not in _START_PLANNING_DESCRIPTION

    def test_planning_tools_are_always_on_surface(self):
        """前提锁定：ask_user/update_draft/start_planning 常驻、同轮可见。

        start_planning 描述指向 update_draft 描述/fields 参数说明的前提是
        两描述同一轮发给模型。双重锁定：① dev_server 的 ``_DEFERRED_TOOLS``
        装配源码不含三工具（AST）；② 以同一 deferred 集构造
        ``StaticToolCatalog``，三工具在常驻面返回**描述符**（而非仅名字）。
        """
        from Agent.core.contracts import ToolDescriptor
        from Agent.runtime.tooling.tool_catalog import StaticToolCatalog
        from Agent.tools.agent_tools import (
            build_ask_user_descriptor,
            build_favorites_descriptor,
            build_start_planning_descriptor,
            build_update_draft_descriptor,
        )

        source = (AGENT_DIR / "bootstrap" / "dev_server.py").read_text(
            encoding="utf-8")
        deferred: set[str] | None = None
        for node in ast.walk(ast.parse(source)):
            if (isinstance(node, ast.Assign)
                    and any(getattr(t, "id", None) == "_DEFERRED_TOOLS"
                            for t in node.targets)):
                deferred = {
                    elt.value for elt in node.value.args[0].elts
                    if isinstance(elt, ast.Constant)
                }
        assert deferred is not None, "dev_server 未找到 _DEFERRED_TOOLS 定义"
        always_on = {"ask_user", "update_draft", "start_planning"}
        assert deferred.isdisjoint(always_on), (
            "提问/建稿/改稿工具必须常驻（start_planning 描述引用 update_draft "
            "的前提是两者同轮可见）"
        )
        catalog = StaticToolCatalog([
            build_ask_user_descriptor(),
            build_favorites_descriptor(),
            build_start_planning_descriptor(),
            build_update_draft_descriptor(),
        ], deferred=deferred)
        listed = list(catalog.list_tools())
        for name in always_on:
            descriptors = [item for item in listed
                           if isinstance(item, ToolDescriptor)]
            assert any(d.name == name for d in descriptors), (
                f"{name} 未以完整描述符出现在常驻工具面"
            )


class TestContractKeywords:
    """瘦身不丢契约必需信息：构造合法且语义正确的调用所需关键词仍在。"""

    def test_update_draft_keeps_call_contract_keywords(self):
        description = _UPDATE_DRAFT_DESCRIPTION
        for keyword in (
            "quote", "withdraw", "defer", "assumptions", "kind",
            "needs_confirmation", "server_value", "reconciled",
            "needs_itinerary_review", "fields={}", "heritage_interests",
            # 常驻命题纪律的预算/证据边界（技能未加载时也必须可见）。
            "预算", "不推断档位", "不设限",
        ):
            assert keyword in description, (
                f"update_draft 描述丢失契约关键词：{keyword}"
            )

    def test_ask_user_keeps_batch_and_field_semantics(self):
        description = _ASK_USER_DESCRIPTION
        for keyword in ("questions", "2-4 题", "field", "「、」拼接"):
            assert keyword in description, (
                f"ask_user 描述丢失参数语义关键词：{keyword}"
            )
        # 非规划对话不需要多步规划 SOP，放进 ask_user 描述会引入无关噪声。
        assert "departure_windows" not in description

    def test_core_keeps_report_local_edit_boundary(self):
        core = travel_assistant_core_instruction()
        assert "edit_sections" in core
