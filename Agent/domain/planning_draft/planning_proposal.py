# -*- coding: utf-8 -*-
"""规划草稿更新建议：自然语言 → 受控结构化候选（B07-C10.1）。

安全边界（与批次约束逐条对应）：

- 本模块是**确定性、可审计、离线可测**的最小解析边界：不调用任何
  模型、不读数据库、无网络；输入只有当前草稿与用户本轮文本；
- 解析结果仅是**建议**（``source=conversation_proposal``、
  ``requires_confirmation=True``）：不写草稿、不推进状态、不产生
  Run/Artifact。用户在界面明确确认后，仍经既有受控 PATCH 路径提交，
  由服务端按同一字段 spec（:func:`validate_controlled_field_value`）
  重新校验——建议不等于写入；
- 字段词表完全复用 :mod:`Agent.domain.planning` 的唯一 schema owner，
  不另造第二套字段、枚举或长度限制；
- 无法可靠解析、冲突或多义的输入输出澄清问题，绝不猜测；
- 默认日期仍只由服务端创建草稿时写入（``source=default`` 不可伪造），
  本解析器不解析日期；
- 不从文本中提取账户、联系方式等规划无关信息；文本长度受限，非法
  输入按 ``FieldSpecError`` 拒绝（API 层统一映射 422）。

支持的表达为少量常见中文说法（"西安出发""三天""自驾""两个人"
"亲子""预算中等"等）；未覆盖的表达返回零建议（前端继续以选项卡片
或 Agent 澄清承接），不为了"聪明"而引入云模型解析。
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

from Agent.domain.planning_draft.planning import (
    FIELD_LABELS,
    FieldSpecError,
    PlanningDraft,
    enum_display_label,
    validate_controlled_field_value,
)

__all__ = [
    "PlanningUpdateProposal",
    "PlanningProposalResult",
    "parse_update_proposals",
    "MAX_PROPOSAL_TEXT_LENGTH",
]

#: 用户单轮建议输入的长度上限（超长拒绝，不静默截断）。
MAX_PROPOSAL_TEXT_LENGTH = 500

#: 建议来源标记（区别于字段来源 user_input/choice_card/default）。
_PROPOSAL_SOURCE = "conversation_proposal"

_CN_DIGITS: dict[str, int] = {
    "一": 1, "二": 2, "两": 2, "三": 3, "四": 4, "五": 5,
    "六": 6, "七": 7, "八": 8, "九": 9, "十": 10,
}


@dataclass(frozen=True)
class PlanningUpdateProposal:
    """一条草稿字段更新建议（仅建议；确认后才经受控 PATCH 写入）。

    ``proposed_value`` 已通过字段 spec 校验（类型/枚举/范围/长度合法）；
    ``display_value`` 为前端可直接展示的中文文本；``reason`` 说明识别
    依据与是否覆盖当前值；``requires_confirmation`` 恒为 ``True``——
    本解析器不允许任何"高确定性免确认"路径。
    """

    field: str
    label: str
    proposed_value: Any
    display_value: str
    reason: str
    source: str = _PROPOSAL_SOURCE
    requires_confirmation: bool = True


@dataclass(frozen=True)
class PlanningProposalResult:
    """一轮建议解析的结果（零个或多个建议 + 可选澄清问题）。"""

    proposals: tuple[PlanningUpdateProposal, ...]
    clarifying_question: str | None = None


# ── 抽取规则（确定性；每字段独立，命中收集为候选列表） ──────────────────

_DEPARTURE_RE_FROM = re.compile(r"从([^，。,.\s！!？?；;]{1,20}?)出发")
_DEPARTURE_RE_BARE = re.compile(r"([一-龥]{2,12}?)(?:出发|启程)")
#: 疑问/泛指语不作为出发地（"什么时候出发""哪里出发"是提问，不是地名）。
_DEPARTURE_STOPWORDS = frozenset({
    "什么时候", "啥时候", "何时", "几点", "几号", "哪天", "哪里", "哪儿",
})
_DAY_RE = re.compile(r"(?<!第)\s*([0-9]{1,2}|[一二两三四五六七八九十])\s*天")
_PEOPLE_RE = re.compile(r"(?<!第)\s*([0-9]{1,2}|[一二两三四五六七八九十])\s*个?\s*人")
_BUDGET_RE = re.compile(
    r"预算[^，。,.;；！!？?]{0,6}?(经济实惠|经济|中等|标准|舒适|品质|豪华|高端|充足)"
)
_TRAVEL_MODE_KEYWORDS: tuple[tuple[str, str, str | None], ...] = (
    ("自驾游", "self_driving", None),
    ("自驾", "self_driving", None),
    ("开车", "self_driving", None),
    ("包车", "charter", None),
    ("公共交通", "public_transport", None),
    ("高铁", "public_transport", "高铁/火车/飞机/大巴等按「公共交通」归并"),
    ("火车", "public_transport", "高铁/火车/飞机/大巴等按「公共交通」归并"),
    ("飞机", "public_transport", "高铁/火车/飞机/大巴等按「公共交通」归并"),
    ("大巴", "public_transport", "高铁/火车/飞机/大巴等按「公共交通」归并"),
    ("公交", "public_transport", None),
    ("还没想好", "undecided", None),
    ("没想好", "undecided", None),
    ("未定", "undecided", None),
)
_COMPANION_GROUP_KEYWORDS: tuple[tuple[str, str], ...] = (
    ("带孩子", "family"), ("带小孩", "family"), ("带着孩子", "family"),
    ("全家", "family"), ("家庭出行", "family"),
    ("情侣", "couple"), ("夫妻", "couple"),
    ("朋友", "friends"),
    ("团队", "group"), ("团体", "group"),
    ("独自", "solo"), ("自己一个人", "solo"),
)
_PACE_KEYWORDS: tuple[tuple[str, str], ...] = (
    ("轻松", "relaxed"), ("悠闲", "relaxed"), ("慢节奏", "relaxed"),
    ("劳逸结合", "balanced"), ("节奏适中", "balanced"),
    ("紧凑", "intensive"), ("深度", "intensive"),
)
_INTEREST_KEYWORDS: tuple[tuple[str, str], ...] = (
    ("深度体验", "deep_experience"),
    ("亲子", "family_friendly"),
    ("摄影", "photography"),
    ("美食", "food"),
    ("手工艺", "crafts"), ("非遗技艺", "crafts"),
    ("演出", "performance"), ("表演", "performance"),
    ("历史", "history"),
)


def _to_int(raw: str) -> int | None:
    """阿拉伯数字或简单中文数字 → int（"十一"等组合不支持，返回 None）。"""
    if raw.isdigit():
        return int(raw)
    return _CN_DIGITS.get(raw)


def _collect(keyword_rules, text: str):
    """按规则表收集候选值（按文本首次命中位置排序；保序去重）。"""
    hits: list[tuple[int, str]] = []
    for keyword, value in keyword_rules:
        position = text.find(keyword)
        if position >= 0:
            hits.append((position, value))
    hits.sort()
    values: list[str] = []
    for _, value in hits:
        if value not in values:
            values.append(value)
    return values


def _clean_departure(raw: str) -> str:
    """剥除口语前缀（我/我们/俺/从），循环剥除处理"我从西安"叠加形态。"""
    changed = True
    while changed:
        changed = False
        for prefix in ("我们", "我", "俺", "从"):
            if raw.startswith(prefix) and len(raw) > len(prefix):
                raw = raw[len(prefix):]
                changed = True
    return raw.strip()


def _parse_departure(text: str) -> list[str]:
    locations: list[str] = []
    for match in _DEPARTURE_RE_FROM.finditer(text):
        raw = _clean_departure(match.group(1))
        if raw and raw not in _DEPARTURE_STOPWORDS and raw not in locations:
            locations.append(raw)
    for match in _DEPARTURE_RE_BARE.finditer(text):
        raw = _clean_departure(match.group(1))
        if raw and raw not in _DEPARTURE_STOPWORDS and raw not in locations:
            locations.append(raw)
    return locations


def _parse_days(text: str) -> list[int]:
    days: list[int] = []
    for match in _DAY_RE.finditer(text):
        value = _to_int(match.group(1))
        if value is not None and value not in days:
            days.append(value)
    return days


def _parse_people(text: str) -> list[int]:
    counts: list[int] = []
    for match in _PEOPLE_RE.finditer(text):
        value = _to_int(match.group(1))
        if value is not None and value not in counts:
            counts.append(value)
    return counts


def _parse_travel_mode(text: str) -> tuple[list[str], str | None]:
    """出行方式关键词收集（命中归并词时返回可审计的归并说明）。"""
    values: list[str] = []
    note: str | None = None
    for keyword, value, keyword_note in _TRAVEL_MODE_KEYWORDS:
        if keyword not in text:
            continue
        if value not in values:
            values.append(value)
        if keyword_note and note is None:
            note = keyword_note
    return values, note


def _parse_budget(text: str) -> list[str]:
    budget_values: list[str] = []
    for match in _BUDGET_RE.finditer(text):
        word = match.group(1)
        value = {
            "经济实惠": "economy", "经济": "economy",
            "中等": "standard", "标准": "standard",
            "舒适": "comfort",
            "品质": "premium", "豪华": "premium",
            "高端": "premium", "充足": "premium",
        }[word]
        if value not in budget_values:
            budget_values.append(value)
    if "穷游" in text and "economy" not in budget_values:
        budget_values.append("economy")
    return budget_values


def _display_value(field: str, value: Any) -> str:
    if isinstance(value, tuple):
        return "、".join(str(item) for item in value)
    label = enum_display_label(field, value)
    return label if label else str(value)


def _reason_for(field: str, draft: PlanningDraft, display: str,
                note: str | None = None) -> str:
    """确定性理由文本：说明识别来源，覆盖已有值时如实提示。"""
    payload = draft.requirements.entries.get(field)
    if payload is None:
        reason = f"从您的输入中识别到{FIELD_LABELS[field]}（当前尚未填写）"
    else:
        current = _display_value(field, payload["value"])
        reason = f"从您的输入中识别到{FIELD_LABELS[field]}（将覆盖当前值：{current}）"
    if note:
        reason = f"{reason}；{note}"
    return reason


def parse_update_proposals(text: str, draft: PlanningDraft) -> PlanningProposalResult:
    """解析用户自然语言为受控更新建议（纯函数；不写草稿、不调用模型）。

    - 候选值一律过 :func:`validate_controlled_field_value`（与 PATCH
      同一校验）：越界候选丢弃并转入澄清，不猜测修正；
    - 同一字段出现多个不同候选 → 该字段不出建议，输出针对性澄清；
    - 零建议且零识别时返回默认引导语（指向选项卡片与示例说法）。
    """
    cleaned = (text or "").strip()
    if not cleaned:
        raise FieldSpecError("输入不能为空")
    if len(cleaned) > MAX_PROPOSAL_TEXT_LENGTH:
        raise FieldSpecError("输入文本超长")

    # 候选收集：field → 候选值列表（保序）；字段级备注（如归并说明）。
    candidates: dict[str, list[Any]] = {}
    notes: dict[str, str] = {}
    locations = _parse_departure(cleaned)
    if locations:
        candidates["departure_location"] = locations
    days = _parse_days(cleaned)
    if days:
        candidates["travel_days"] = days
    modes, mode_note = _parse_travel_mode(cleaned)
    if modes:
        candidates["travel_mode"] = modes
        if mode_note:
            notes["travel_mode"] = mode_note
    groups = _collect(_COMPANION_GROUP_KEYWORDS, cleaned)
    if groups:
        candidates["companion_group"] = groups
    counts = _parse_people(cleaned)
    if counts:
        candidates["companion_count"] = counts
    budgets = _parse_budget(cleaned)
    if budgets:
        candidates["budget_tier"] = budgets
    paces = _collect(_PACE_KEYWORDS, cleaned)
    if paces:
        candidates["pace"] = paces
    interests = _collect(_INTEREST_KEYWORDS, cleaned)
    if interests:
        candidates["interests"] = interests

    # 字段处理顺序固定（可审计）：必需字段在前，其余按词表序。
    field_order = [
        "departure_location", "travel_days", "travel_mode",
        "companion_group", "budget_tier", "companion_count", "pace",
        "interests",
    ]
    proposals: list[PlanningUpdateProposal] = []
    clarifications: list[str] = []
    for field in field_order:
        values = candidates.get(field)
        if not values:
            continue
        distinct = []
        for value in values:  # 保序去重（同值多关键词只出一条建议）
            if value not in distinct:
                distinct.append(value)
        if len(distinct) > 1 and field != "interests":
            shown = "、".join(_display_value(field, v) for v in distinct)
            clarifications.append(
                f"关于「{FIELD_LABELS[field]}」，您的输入中有多种可能"
                f"（{shown}），请直接在下方卡片选择或修改后再确认。"
            )
            continue
        if field == "interests":
            # 主题偏好是多值字段：多个命中合并为一个列表建议（非冲突）。
            value: Any = tuple(distinct)
        else:
            value = distinct[0]
        try:
            checked = validate_controlled_field_value(field, value, "user_input")
        except FieldSpecError:
            # 解析候选越界（如 20 天）：如实转澄清，不静默也不猜测修正。
            clarifications.append(
                f"关于「{FIELD_LABELS[field]}」，您输入的取值不在支持范围内，"
                "请直接在下方卡片选择或填写。"
            )
            continue
        proposals.append(PlanningUpdateProposal(
            field=field, label=FIELD_LABELS[field], proposed_value=checked,
            display_value=_display_value(field, checked),
            reason=_reason_for(
                field, draft, _display_value(field, checked),
                note=notes.get(field),
            ),
        ))

    clarifying_question = None
    if clarifications:
        clarifying_question = " ".join(clarifications)
    elif not proposals:
        clarifying_question = (
            "还没有从您的输入中识别出可以直接确认的规划信息。"
            "您可以用页面上的选项卡片选择，或更明确地说明，例如："
            "「我从西安出发，玩三天，自驾，两个人，预算中等」。"
        )
    return PlanningProposalResult(
        proposals=tuple(proposals), clarifying_question=clarifying_question,
    )
