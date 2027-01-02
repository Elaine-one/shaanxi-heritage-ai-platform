# -*- coding: utf-8 -*-
"""跨载体复用的规则文本片段（单一来源）。

同一句规则在工具描述、常驻静态核、技能 SKILL.md 等多个载体消费；
若各自手写维护，容易出现措辞漂移导致模型按不同口径行动。本模块是
这些规则块的**唯一字面来源**：

- Python 载体（常驻核 ``travel_assistant_v1``、工具描述 ``agent_tools``）
  直接 import 常量拼接；
- 技能载体（``skills/*/SKILL.md``）写占位行 ``{{fragment:名称}}``，由
  ``prompts.skill_loader`` 在装配期展开（未知名 fail-closed 报错，
  见 ``skill_loader._expand_fragments``）。

**逐字一致约定**：片段文本按目标载体的原文措辞注册，不做隐式改写；
同一规则在不同载体的措辞不同时，按载体各注册一个变体（``*_SKILL``
后缀 = 技能正文措辞），并在片段注释里说明适用范围——不同载体措辞
是否合并属产品文案决策，不在片段装配层隐式合并。

约束：

- **零依赖**：本模块不 import 任何 Agent 包（prompts 是叶子；需要
  领域词表渲染的文本——如字段菜单——由消费方从词表 owner 渲染，
  不进这里，避免把 domain 拉进 prompts）；
- 只收**规则句**（来源边界、回执契约、受控词表说明），不收叙述性
  正文；新增片段必须至少被 1 个生产载体引用并由
  ``tests/contract/context/test_prompt_contracts.py`` 锁定（提示词
  载体内无第二份字面拷贝）。
"""

from __future__ import annotations

from typing import Mapping

__all__ = [
    "FRAGMENTS",
    "HERITAGE_INTERESTS_GUIDANCE",
    "PROPOSITION_DISCIPLINE",
    "PROPOSITION_DISCIPLINE_SKILL",
    "REPORT_LOCAL_EDIT",
    "REPORT_LOCAL_EDIT_SKILL",
    "WORKING_PLAN_SYNC",
    "render_fragment",
]

#: fields 命题提交纪律（quote 逐字且只引当前轮原话 / 否定对象 / withdraw /
#: defer / 预算原话边界 / assumptions / fields={}），**工具描述措辞**（精简
#: 契约形态：未加载技能时模型也必须看到的最小纪律集；工作流细节由技能
#: 变体承载）。载体：``update_draft`` 描述。
PROPOSITION_DISCIPLINE = (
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

#: 同上一规则的**技能正文措辞**变体（技能承载完整提交/验证/时间 kind 语义；
#: 单段包含证据与否定约束，避免技能内出现两份长文重复）。尾部以"；"结束，
#: 衔接技能内保留的 companion_group / plan_date 推断边界句。
#: 载体：``travel-planning`` 技能（include）。
PROPOSITION_DISCIPLINE_SKILL = (
    "`start_planning` / `update_draft` 的 `fields` 是受控字段 → 命题对象 "
    "`{value, quote, kind?}`：`quote` 必须逐字摘自用户原话，只引当前用户消息"
    "或本轮 Ask 答案中表达该字段值的原话片段（不得转述自造；不混入被否定"
    "旧值、备选或多表达，历史原话/助手建议不作证据），`value` 用受控词表值；"
    "服务端只验 quote 存在性、受控值域、时间日历重算与状态/来源不变量；"
    "字段语义映射、否定/改口对象、上下文归属由你判断；验证失败的字段不落库，"
    "回执 `rejected` 给出原因、按 `next_step` 只重提出错字段。"
    "改口＝直接重提新命题（新值+新 quote）；"
    "否定/改口先辨对象：被否定旧值不得用 `fields` 重提或记作其他字段；"
    "撤销用 `withdraw`，明确先不定用 `defer`，均按字段提交 `{quote, expected_value}`。"
    "先核对所指条件，引用该动作原话，expected_value 填草稿当前受控值，未设置填 null。"
    "天数问题绑定 travel_days，引用原始答案，不补写单位。暂置字段系统不再追问，"
    "也不要在对话中重复询问已暂置条件，用户给出明确值后自动解除。"
    "自由消息中的数字/日期仅确属该字段时才引用，不把人数、预算等数字当天数/"
    "日期证据；预算等文本照原话记录（含“暂不确定/不限制”），不推断档位，"
    "“不设限/无所谓”是值不是 defer；相对增减（提前/推迟/多玩或少玩 N 天、"
    "再多一天）用 `relative_offset`，绝对天数用 `day_count`；无原话依据的推断"
    "放 `assumptions`（`{value, basis}`）声明，不写成用户输入，无法引用当前"
    "原话又需推断时同理；仅 withdraw/defer/assumptions 时 `fields={}`；"
)

#: 回执 ``working_plan_sync`` 两态影响核对规则，采用 ``travel-planning``
#: SKILL.md「条件更新后按回执推进」条原文（涵盖软条件取舍、结构字段枚举与
#: start_planning 回执主体）；工具侧描述只保留两态一行摘要，完整推进规则
#: 由本片段在技能侧承载。
#: 载体：``travel-planning`` 技能（include）。
WORKING_PLAN_SYNC = (
    "`start_planning` / `update_draft` 回执的 `working_plan_sync` 是服务端"
    "影响核对。`reconciled` 表示仅来源/等值表达变化已同步到现有行程，"
    "可直接生成或更新攻略；`needs_itinerary_review` 表示需求值变化（预算、"
    "节奏、同行人数等软条件也可能影响行程取舍；出发地/天数/出行方式/日期/"
    "特殊限制/具体非遗兴趣等还可能影响结构），必须先读取当前工作稿核对："
    "若现有行程仍符合最新条件、无需修改，单独调用 "
    "`update_draft(confirm_itinerary=true, fields={})` 确认现有行程；"
    "若受影响，只局部调整受影响的日期或活动并保存，再提示用户生成攻略。"
    "未核对不得直接生成或声称行程已完成核对。"
)

#: 具体非遗项目兴趣（开放文本数组）与收藏 ID 的写入边界。
#: 载体：``ask_user`` / ``update_draft`` / ``start_planning`` 三条工具描述。
HERITAGE_INTERESTS_GUIDANCE = (
    "用户明确说出具体非遗项目名称（如「安塞腰鼓」「陕北说书」）时，"
    "用 heritage_interests（具体非遗项目兴趣）写入项目名数组（最多 10 项、每项 1-40 字），"
    "每个项目名须逐字出现在 quote 原话中；不要编造项目 ID，也不要把项目名塞进 "
    "selected_heritage_ids（收藏 ID 仍用 selected_heritage_ids）。"
)

#: 报告局部编辑的常驻提示，说明何时声明编辑范围。
#: 载体：``travel_assistant_v1`` 静态核。
REPORT_LOCAL_EDIT = (
    "行程未变且只修标题或局部文案时，在 begin_report_task 指定 edit_sections，仅提交修改。"
)

#: 技能正文使用与操作步骤对应的表述。
#: 载体：``export-preview`` 技能（include）。
REPORT_LOCAL_EDIT_SKILL = (
    "同一行程只改文案时，在 `begin_report_task` 用 `edit_sections` 指定修改范围"
)

#: 片段注册表（占位符名称 → 文本）。``skill_loader`` 按此展开
#: ``{{fragment:名称}}``；未知名在装配期报错（fail-closed）。
FRAGMENTS: Mapping[str, str] = {
    "PROPOSITION_DISCIPLINE": PROPOSITION_DISCIPLINE,
    "PROPOSITION_DISCIPLINE_SKILL": PROPOSITION_DISCIPLINE_SKILL,
    "WORKING_PLAN_SYNC": WORKING_PLAN_SYNC,
    "HERITAGE_INTERESTS_GUIDANCE": HERITAGE_INTERESTS_GUIDANCE,
    "REPORT_LOCAL_EDIT": REPORT_LOCAL_EDIT,
    "REPORT_LOCAL_EDIT_SKILL": REPORT_LOCAL_EDIT_SKILL,
}


def render_fragment(name: str) -> str:
    """按名称取片段文本；未知名抛 ``KeyError``（调用方转成装配期错误）。"""
    try:
        return FRAGMENTS[name]
    except KeyError:
        raise KeyError(f"未知提示词片段：{name}") from None
