"""报告叙述提示词组装；**撰写规格的唯一来源是技能，本模块不复制文本**。

按 D-20 的资产分类，这里的三段各有归属：

- **角色句**（``REPORT_SYSTEM``）：本次模型调用的身份声明，属 core rules；
- **撰写规格**（任务 + 事实与建议边界）：报告正文怎么写、事实边界在哪——
  属 workflow Skill，由 ``export-preview`` 技能的 ``authoring_rule`` 单一持有，
  本模块只取用不复制（原先它写死在这里，与对话指令混在一起常驻）；
- **输出契约**（JSON 字段 + 数据骨架）：属传输契约，与叙述器的解析器成对，
  改字段必须同步改解析器，故不放进可复用的工作流知识里。

技能缺失时在**导入期**即失败：报告能力要装配不上，应当在启动时就知道，
而不是等到某次报告撰写才静默降级。
"""

from Agent.prompts.skill_loader import FileSystemSkillLoader

REPORT_SYSTEM = (
    "你是陕西非遗旅行顾问，为已经规划的路线撰写能拿着出门的简明攻略。"
    "优先帮助读者决定怎么走、体验什么、在哪休息及注意什么。"
    "按行程的实际需要取舍信息，篇幅服务于实用性，不追求项目数量或文字数量。"
)

#: 撰写规格取自 export-preview 技能的资源文件（单一来源；此处不做任何文本复制）。
#: 报告是**确定性**用技能的场合：叙述器被调用时必然在做报告，不需要模型选技能，
#: 也不需要 ``load_skill`` 工具（那是给对话模型选技能用的）。
_REPORT_SKILL_NAME = "export-preview"
_REPORT_SPEC_RESOURCE = "references/report-writing-spec.md"


def _writing_spec() -> str:
    """Level 3 按需读取：只有真要写报告时才读这份规格（整篇文档原样使用）。"""
    spec = FileSystemSkillLoader().read_resource(
        _REPORT_SKILL_NAME, _REPORT_SPEC_RESOURCE,
    )
    if not spec or not spec.strip():
        raise RuntimeError(
            f"报告撰写规格缺失：技能 {_REPORT_SKILL_NAME!r} 的 "
            f"{_REPORT_SPEC_RESOURCE} 不存在或为空"
        )
    return spec.strip()

_OUTPUT_CONTRACT = """只返回 JSON，不加围栏。days 数组必须逐一覆盖输入中实际存在的每个 day_index，
每个已存在日恰好一项；不得只写第一天、不得发明缺失日期。输入中本来留白的日子，
可以如实说明休息/自由安排，不要为覆盖日期而新增景点、餐饮或固定活动。
以下是字段说明，不是内容示例：
{
  "overview": "简短路线导读",
  "days": [每个输入中已有 day_index 对应一个 {"day_index": 现有日序, "title": "当日简短主题", "note": "实用导读"}],
  "stops": [{"heritage_id": "输入中的项目标识", "highlight": "有依据的看点", "tip": "必要时的提示，可空"}],
  "lodging": [{"area": "住宿区域锚点（含夜次，如 华阴市区 D1–D2）", "note": "选址理由与提示，可空"}],
  "food": [{"area": "一带/街区", "note": "吃什么、什么时段去"}],
  "budget_notes": [{"key": "费用类别", "note": "估算区间与依据，不是报价"}],
  "checklist": [{"phase": "出发前 7 天 / 出发前 3 天 / 当天", "text": "要办的事", "how": "办理或核实渠道"}],
  "unverified": ["可选的其他通用建议，明确区别于已核实安排"]
}
day_index 和 heritage_id 只引用输入中存在的值。无需补足不存在的数据；
四个建议段没有有用内容就返回空数组，不要硬凑。
留白日也可有简短 title/note；把建议写清楚，保持自由选择，不编造固定时刻或预订。"""


def build_report_prompt(skeleton: str) -> str:
    """组装叙述提示词（撰写规格来自技能资源，契约与骨架来自本模块）。"""
    return (
        _writing_spec()
        + "\n\n# 输出契约\n" + _OUTPUT_CONTRACT
        + "\n\n# 行程数据\n" + skeleton + "\n"
    )
