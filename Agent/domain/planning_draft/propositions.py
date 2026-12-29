# -*- coding: utf-8 -*-
"""结构化命题服务端验证流水。

模型把字段更新表达为**命题对象**（``{value, quote, kind?}``）：``value``
为受控词表值，``quote`` 为用户原话的原文子串；服务端只验证可独立核实的
事实，产出 :class:`ProposalResult`（accepted updates / rejected /
needs_confirmation / withdraw 与 defer 动作 / provenance）。

职责边界：字段语义映射、同义表达、否定与改口对象、上下文归属由模型结合
对话负责，并通过提示词与独立评估约束；本模块不维护开放语义词表，也不
判断 quote 与字段值的语义相关性。流水顺序（单字段）：

1. 结构：字段合法、value 合法（受控词值域，复用 ``_validate_field_value``
   同一标尺；整数字段接受精确数字串/整值 float 的机械类型归一）、quote
   非空（≤200）、时间字段 kind ∈ TIME_KINDS；
2. quote 存在性：NFKC + 空白折叠后在证据文本中找完整数字/日期词边界
   子串；未命中 → ``quote_not_found``。quote 仅命中绑定到其他字段的 Ask
   答案时 → ``quote_field_mismatch``（自由消息与未绑定文本不受限）；
3. 否定守卫：只拦截紧邻闭合式否定标记（``不要/不用/无需``）的引用——
   按时间序最新命中证据判定，quote 自身以标记开头或其起点左侧至多 2 个
   字符紧邻标记 → 拒绝 ``negated_claim``（文本偏好字段 special_requests/
   pace 的“不要辣/不要太赶”豁免开头标记，左侧紧邻仍检查）。守卫不是
   极性分类器，不扫描后缀、窗口或 quote 之外的上下文；其余开放否定/改口
   由模型自纠与评估兜底；
4. 时间字段（plan_date/travel_days）：日历重算
   （:mod:`Agent.domain.planning_draft.time_calc`）——计算失败 →
   ``invalid_expression``（quote 含多个不同候选 → ``ambiguous_quote``）；
   needs_confirmation → 不写、回执候选值（模型应 ask_user）；服务端值
   ≠ 模型 value → ``value_mismatch`` + server_value（模型自纠）；自由
   消息中的裸数字 quote 缺少时间上下文 → ``quote_needs_context``；
5. 非时间字段：quote 存在性（硬）+ 受控词值域 + 归一，不做字面或同义词
   校验。``heritage_interests`` 额外要求每个项目名出现在 quote 原话中
   （专名逐字证据），否则 ``quote_not_relevant``；
6. 受控回答必须与命题一致，不允许以同一选择清除字段。来源、日历基准和
   偏好写入使用同一命中记录。确认已有推断须匹配字段、值、版本与回答时序。

生命周期：``withdraw`` → :attr:`ProposalResult.withdrawals`
（上层调 ``PlanningRequirements.with_field_cleared``，任意 source 可清并
移出 deferred）；``defer`` → :attr:`ProposalResult.deferrals`（上层调
``with_deferred``：清条目 + 暂置，inferred/default 不得再写入）；显式
写入（user_input/choice_card）自动移出 deferred（``with_update`` 不变量）。
withdraw/defer 的 quote 走同一存在性校验，但**不套否定守卫**——撤销/
暂置本身即否定语义（「日期先不要了」类引用若再套守卫必然自拒）。非 Ask
同字段绑定的动作 quote 还须表达目标字段（受控字段名/短名，或时间字段的
封闭时间表达式），防止模型误配字段时静默清除错字段。

冲突与推断：同字段同时出现于 fields/withdraw/defer → 整字段拒绝
``conflicting_claim``。``assumptions``（模型显式推断，无 quote 要求）落
``inferred`` + 受控 basis；同批已占用字段拒绝（``conflicting_claim``）；
与用户既有明确值不同拒绝（``assumption_conflict``），相同值幂等跳过；
不进入 deferred 字段（``deferred_locked``）；假设日期早于 today 拒绝
``invalid_value``。用户原话语义与推断值的冲突由模型负责，不在此做文本
语义解析。验证失败的字段不写任何 source（不静默降级）。

依赖方向：``propositions → planning``（受控字段值域/标签复用）+
``time_calc``（日历求值）；不 import 工具层，无 I/O、无模型调用，
``today`` 由调用方传入（生产 ``beijing_today``）。
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass, field as _dataclass_field
from datetime import date, datetime
from typing import Any, Mapping, Sequence

from Agent.core.contracts.clock import BEIJING_TZ
from Agent.core.contracts.immutable import freeze_immutable_value
from Agent.domain.planning_draft.planning import (
    FIELD_CHOICE_OPTIONS,
    FIELD_LABELS,
    FIELD_SHORT_LABELS,
    FIELD_SOURCE_BASES,
    INTEREST_LABELS,
    FieldSpecError,
    PlanningRequirements,
    resolve_field_answer,
    validate_controlled_field_value,
)
from Agent.domain.planning_draft.time_calc import (
    TIME_KINDS,
    ComputeResult,
    compute,
    computed_value,
    value_agrees,
)

__all__ = [
    "TIME_PROPOSITION_FIELDS",
    "NEGATION_MARKERS",
    "MAX_QUOTE_LENGTH",
    "PROPOSITION_UPDATE_SOURCES",
    "ProposalResult",
    "normalize_evidence_text",
    "validate_field_updates",
]


# ── 受控常量 ─────────────────────────────────────────────────────────────

#: 日历重算可权威校验的时间字段（其余字段不做语义校验）。
TIME_PROPOSITION_FIELDS: frozenset[str] = frozenset({"plan_date", "travel_days"})

#: 否定标记闭合小集：仅多字标记，且只检查 quote 开头/紧邻左侧。
#: 单字标记（非/别/不/勿）误伤「非遗/特别」等高频率词，已移除；其余否定
#: 表达交模型自纠与评估兜底——守卫不构成极性分类器。
NEGATION_MARKERS: tuple[str, ...] = ("不要", "不用", "无需")

#: quote 长度上限。
MAX_QUOTE_LENGTH = 200

#: 命题更新允许的用户来源（Ask 自动写入按点选/自由输入区分；缺省
#: ``user_input``）。工具从命中的受控选项确定点选来源。
PROPOSITION_UPDATE_SOURCES: frozenset[str] = frozenset(
    {"user_input", "choice_card"})

#: 裸数字 quote（纯阿拉伯数字/纯中文数词）：自由消息中缺少上下文，
#: 不能单独作为时间字段证据；绑定到本字段的 Ask 答案不受此限。
_BARE_QUANTITY_QUOTE = re.compile(r"(?:\d{1,2}|[一二两三四五六七八九十]{1,3})")

#: 文本偏好字段可合法以否定标记开头（“不要辣”“不要太赶”），
#: 否定守卫只约束其左侧紧邻而非 quote 自身开头。
_LEADING_NEGATION_ALLOWED_FIELDS: frozenset[str] = frozenset(
    {"special_requests", "pace"})

#: withdraw/defer 动作 quote 的时间字段表达检测（确定性封闭时间表达式）。
_ACTION_TIME_KINDS: Mapping[str, tuple[str, ...]] = {
    "plan_date": (
        "iso_date", "ymd", "month_day", "bare_day", "relative_day",
        "weekday", "weekend", "month_name", "month_relative", "month_end",
        "holiday", "date_range", "month_span",
    ),
    "travel_days": ("day_count", "day_range", "relative_offset"),
}


# ── 证据归一与守卫 ───────────────────────────────────────────────────────

def normalize_evidence_text(text: str) -> str:
    """证据与 quote 的统一归一域：NFKC 全半角折叠 + 删除全部空白。

    只折叠空白、保留标点：quote 是证据原文子串，两侧同源，标点一致；
    折叠后子串命中即证明原文存在。否定守卫在同一归一域上判断「紧邻」，
    空白不再隔断相邻关系（「不要 12月25日」仍命中）。
    """
    normalized = unicodedata.normalize("NFKC", str(text or ""))
    return "".join(ch for ch in normalized if not ch.isspace())


#: 数字/日期词边界字符：quote 两端若为这些字符，命中位置两侧不得紧邻
#: 同类字符，避免「13天」被截成「3天」、「13000」被截成「3000」。
_NUMERIC_BOUNDARY_CHARS = frozenset(
    "0123456789一二两三四五六七八九十百千万零")


def _quote_boundary_ok(normalized_text: str, start: int,
                       quote: str) -> bool:
    """命中片段是否落在完整数字/日期 token 边界上。"""
    if not quote:
        return False
    end = start + len(quote)
    if (quote[0] in _NUMERIC_BOUNDARY_CHARS and start > 0
            and normalized_text[start - 1] in _NUMERIC_BOUNDARY_CHARS):
        return False
    if (quote[-1] in _NUMERIC_BOUNDARY_CHARS and end < len(normalized_text)
            and normalized_text[end] in _NUMERIC_BOUNDARY_CHARS):
        return False
    return True


def _scoped_hits(normalized_quote: str, normalized_evidence: Sequence[str],
                 bound: Sequence[str],
                 field: str) -> tuple[list[tuple[int, int]], list[tuple[int, int]]]:
    """按字段作用域拆分 quote 命中（只保留完整数字/日期 token 边界）。

    Ask 答案记录带题目字段元数据（``answer_records``），绑定到其他字段
    的回答不能支持本字段命题；自由消息（``message``）与未绑定文本
    （``field=""``）对所有字段开放。返回 ``(compatible, foreign)``。
    """
    compatible: list[tuple[int, int]] = []
    foreign: list[tuple[int, int]] = []
    for index, text in enumerate(normalized_evidence):
        bound_field = bound[index] if index < len(bound) else ""
        scope = (foreign if bound_field and bound_field != field
                 else compatible)
        start = text.find(normalized_quote)
        while start != -1:
            if _quote_boundary_ok(text, start, normalized_quote):
                scope.append((index, start))
            start = text.find(normalized_quote, start + 1)
    return compatible, foreign


def _superseded_by_latest_answer(field: str, compatible: Sequence[tuple[int, int]],
                                 bound: Sequence[str]) -> bool:
    """字段存在更新的同字段 Ask 答案时，旧答案/更早自由原话不能再覆盖当前值。

    时间序在后的同字段 Ask 答案代表用户最近一次明确回答；若 quote 只命中
    更早证据而未命中最新答案，视为已被后续回答取代（防旧值复活）。
    """
    bound_indices = [index for index, value in enumerate(bound)
                     if value == field]
    if not bound_indices:
        return False
    latest = bound_indices[-1]
    return compatible[-1][0] < latest


def _negation_hit(normalized_quote: str, normalized_text: str,
                  start: int, *, allow_leading: bool = False) -> bool:
    """紧邻否定守卫：quote 开头带标记，或起点左侧 ≤2 字符紧邻标记。

    仅此两个条件；不做窗口扫描/后缀扫描/角色推断。标点隔断即不紧邻
    （「不要，12月25日」不命中——语义交模型自纠与评估兜底）。
    ``allow_leading`` 仅豁免文本偏好字段自身以否定词开头的正向限制表达
    （“不要辣/不要太赶”），左侧紧邻检查仍生效。
    """
    if not allow_leading:
        for marker in NEGATION_MARKERS:
            if normalized_quote.startswith(marker):
                return True
    left = normalized_text[max(0, start - 2):start]
    for marker in NEGATION_MARKERS:
        if left.endswith(marker):
            return True
    return False


# ── 结果结构 ─────────────────────────────────────────────────────────────

@dataclass(frozen=True)
class ProposalResult:
    """命题验证结果（冻结值对象；全部条目为 JSON 兼容 dict）。

    - ``updates``：可写更新 ``{field, value, source, basis?}``，source 仅
      ``user_input``/``choice_card``（quote 验证通过的明确输入，Ask 自动
      写入按点选/自由输入区分）或 ``inferred``（assumptions，带受控
      basis）；由上层经 ``apply_field_updates``/``with_update`` 落库；
    - ``rejected``：拒绝回执 ``{field, reason, message, server_value?}``，
      reason 为封闭词表（quote_not_found/quote_field_mismatch/
      quote_superseded/quote_not_relevant/quote_needs_context/negated_claim/
      ambiguous_quote/invalid_expression/value_mismatch/conflicting_claim/
      assumption_conflict/deferred_locked/invalid_value/invalid_field），
      ``value_mismatch`` 附 ``server_value`` 供自纠；
    - ``needs_confirmation``：``{field, candidates, reason?}``，模糊/顺延/
      区间形态，不写入，模型应 ask_user 或显式确认；无候选时附可行动
      ``reason``（如缺少偏移基准）；
    - ``withdrawals``/``deferrals``：``{field, evidence_index}`` 动作条目，
      上层分别调 ``with_field_cleared``/``with_deferred``；
    - ``provenance``：``field -> evidence_index``（accepted 命中的证据序号，
      供审计）。
    """

    updates: tuple[dict[str, Any], ...] = ()
    rejected: tuple[dict[str, Any], ...] = ()
    needs_confirmation: tuple[dict[str, Any], ...] = ()
    withdrawals: tuple[dict[str, Any], ...] = ()
    deferrals: tuple[dict[str, Any], ...] = ()
    provenance: Mapping[str, int] = _dataclass_field(default_factory=dict)
    # 与 provenance 指向同一条实际采用的原始记录，不向工具回执暴露原文。
    evidence: Mapping[str, Mapping[str, Any]] = _dataclass_field(default_factory=dict)
    applied_offsets: Mapping[str, Any] = _dataclass_field(default_factory=dict)


# ── 内部流水步骤 ─────────────────────────────────────────────────────────

def _coerce_integer(value: Any) -> int | None:
    """机械类型归一：整值 float / 精确数字串 → int（不猜测、不剥单位）。"""
    if isinstance(value, bool):
        return None
    if isinstance(value, float) and value.is_integer():
        return int(value)
    if isinstance(value, str) and value.strip().isdecimal():
        return int(value.strip())
    return None


def _checked_value(field: str, value: Any) -> Any:
    """受控词值域校验（复用 planning 唯一标尺）+ 整数字段机械类型归一。

    归一仅限「整值 float/精确数字串 → int」这一步机械类型转换（模型/网关
    常把整数发成 ``2.0``/``"3"``）；失败时仍按原始值报错，不做单位剥离或
    区间猜测。
    """
    try:
        return validate_controlled_field_value(field, value, "user_input")
    except FieldSpecError:
        coerced = _coerce_integer(value)
        if coerced is None:
            raise
        return validate_controlled_field_value(field, coerced, "user_input")


def _reject(field: str, reason: str, message: str,
            **extra: Any) -> dict[str, Any]:
    entry: dict[str, Any] = {"field": field, "reason": reason, "message": message}
    entry.update(extra)
    return entry


def _validate_quote_structure(field: str, quote: Any) -> str | None:
    """quote 结构校验：非空字符串、≤200 字；返回归一前的原文或 None。"""
    if not isinstance(quote, str):
        return None
    quote = quote.strip()
    if not quote or len(quote) > MAX_QUOTE_LENGTH:
        return None
    return quote


def _heritage_items_in_quote(value: Any, normalized_quote: str) -> bool:
    """具体非遗项目名须逐字出现在 quote 原话中（专名证据，不做语义映射）。"""
    items = value if isinstance(value, (list, tuple)) else (value,)
    normalized_items = [normalize_evidence_text(str(item)) for item in items]
    return bool(normalized_items) and all(
        item and item in normalized_quote for item in normalized_items)


def _evidence_day(record: Mapping[str, Any], fallback: date) -> date:
    timestamp = record.get("answered_at")
    return (datetime.fromisoformat(timestamp).astimezone(BEIJING_TZ).date()
            if timestamp else fallback)


def _bound_answer(field: str, record: Mapping[str, Any], text: str) -> tuple[bool, Any]:
    return resolve_field_answer(field, record.get("answer", text),
                                options=record.get("options", ()))


def _verify_fields(fields: Mapping[str, Any], *, conflicts: Mapping[str, Any],
                   normalized_evidence: list[str], bound: Sequence[str],
                   today: date,
                   anchor: Mapping[str, Any] | None,
                   update_sources: Mapping[str, str],
                   evidence: Sequence[str], records: Sequence[Mapping[str, Any]],
                   current: PlanningRequirements, draft_version: int | None,
                   draft_updated_at: str | None, applied_offsets: Mapping[str, Any],
                   ) -> tuple[list[dict[str, Any]], list[dict[str, Any]],
                              list[dict[str, Any]], dict[str, int]]:
    """fields 命题逐字段验证（结构、quote、紧邻否定、日历/受控值域）。"""
    updates: list[dict[str, Any]] = []
    rejected: list[dict[str, Any]] = []
    needs_confirmation: list[dict[str, Any]] = []
    provenance: dict[str, int] = {}
    for raw_field, prop in fields.items():
        field = str(raw_field)
        if field in conflicts:
            rejected.append(_reject(
                field, "conflicting_claim",
                "同一字段同时出现在 fields/withdraw/defer 中，指令含糊；"
                "请拆开或只保留一种操作"))
            continue
        if field not in FIELD_LABELS:
            rejected.append(_reject(field, "invalid_field",
                                    f"未知字段: {field}"))
            continue
        if not isinstance(prop, Mapping):
            rejected.append(_reject(field, "invalid_expression",
                                    "命题须为 {value, quote, kind?} 对象"))
            continue
        value = prop.get("value")
        if value is None:
            rejected.append(_reject(field, "invalid_value",
                                    "命题缺少 value（受控词表值必填）"))
            continue
        try:
            checked_value = _checked_value(field, value)
        except FieldSpecError as exc:
            rejected.append(_reject(field, "invalid_value", str(exc)))
            continue
        quote = _validate_quote_structure(field, prop.get("quote"))
        if quote is None:
            rejected.append(_reject(
                field, "invalid_expression",
                f"quote 缺失、为空或超过 {MAX_QUOTE_LENGTH} 字；"
                "quote 必须是用户原话的原文子串"))
            continue
        kind = str(prop.get("kind") or "").strip()
        is_time = field in TIME_PROPOSITION_FIELDS
        confirming = "confirm_version" in prop
        if is_time and not confirming and kind not in TIME_KINDS:
            rejected.append(_reject(
                field, "invalid_expression",
                f"时间字段必须提供 kind（TIME_KINDS 词表）: {kind or '(缺失)'}"))
            continue
        normalized_quote = normalize_evidence_text(quote)
        if not normalized_quote:
            rejected.append(_reject(field, "invalid_expression",
                                    "quote 折叠后为空"))
            continue
        compatible, foreign = _scoped_hits(
            normalized_quote, normalized_evidence, bound, field)
        if not compatible:
            if foreign:
                # Ask 答案带题目字段元数据：他题回答不能支持本字段命题
                # （自由消息不受限）。
                rejected.append(_reject(
                    field, "quote_field_mismatch",
                    "quote 命中的是其他问题绑定的回答，不能作为本字段依据；"
                    "请引用与该字段相关的用户原话或自由消息"))
            else:
                rejected.append(_reject(
                    field, "quote_not_found",
                    "quote 未命中用户原话（须为证据原文子串且不得截断数字/"
                    "日期片段）；请逐字引用完整原话，无证据的推断改用 assumptions"))
            continue
        if _superseded_by_latest_answer(field, compatible, bound):
            rejected.append(_reject(
                field, "quote_superseded",
                "该字段已有更新的 Ask 答案，quote 来自更早原话，不能覆盖当前"
                "回答；请引用最新 Ask 答案或本轮新原话"))
            continue
        latest_index, latest_start = compatible[-1]
        bound_hit = latest_index < len(bound) and bound[latest_index] == field
        # 否定语境按时间序最新命中判定：早期否定可被后续明确改口覆盖，
        # 近期否定也不会被更早的肯定引用绕过。
        if _negation_hit(
                normalized_quote, normalized_evidence[latest_index],
                latest_start,
                allow_leading=field in _LEADING_NEGATION_ALLOWED_FIELDS):
            rejected.append(_reject(
                field, "negated_claim",
                "quote 紧邻否定标记（如「不要/不用/无需」），不能作为正向断言提交；"
                "否定旧值或撤销请用 withdraw；若是用户对字段本身的限制表达"
                "（如特殊限制“不要…”），请引用包含主语的完整原话片段，"
                "无原话依据改用 assumptions"))
            continue
        record = records[latest_index] if records else {}
        raw = record.get("answer", evidence[latest_index])
        options = record.get("options", ())
        controlled, selected = (_bound_answer(field, record, evidence[latest_index])
                                if bound_hit else (False, None))
        if controlled and checked_value != selected:
            rejected.append(_reject(
                field, "answer_mismatch", "提交值与该题已确定的答案矛盾。保留原答案，"
                "只有用户给出新证据时才能改写", selected_value=selected))
            continue
        source = update_sources.get(field, "user_input")
        if controlled and (raw in options or (
                field not in update_sources and not options
                and current.source_of(field) == "choice_card"
                and current.value_of(field) == selected)):
            source = "choice_card"
        day = _evidence_day(record, today)
        if confirming:
            # 确认只提升已存在的这一个推断。提议必须先于用户答复且版本仍有效。
            version = prop.get("confirm_version")
            answered = record.get("answered_at")
            valid = (
                type(version) is int and version == draft_version
                and (record.get("anchor") or {}).get("version", version) == version
                and current.source_of(field) == "inferred"
                and current.value_of(field) == checked_value
                and answered and draft_updated_at
                and datetime.fromisoformat(answered) >= datetime.fromisoformat(draft_updated_at)
                and latest_index == len(evidence) - 1
                and sum(1 for p in fields.values() if isinstance(p, Mapping)
                        and "confirm_version" in p) == 1
                and (field != "plan_date" or checked_value >= today.isoformat()))
            if not valid:
                rejected.append(_reject(
                    field, "stale_confirmation", "未找到与回答匹配的唯一有效建议，"
                    "请核对当前草稿和提议，有歧义时用 ask_user 给出具体选项"))
                continue
        elif is_time and not (controlled and field == "travel_days" and kind == "day_count"):
            # 裸数字（「3」「25」「三」）在自由消息里指代不明：人数/预算/
            # 日期都可能；只有绑定到本字段的 Ask 答案可作时间命题证据。
            if (not bound_hit
                    and _BARE_QUANTITY_QUOTE.fullmatch(normalized_quote)):
                rejected.append(_reject(
                    field, "quote_needs_context",
                    "quote 只是裸数字，缺少单位/日期上下文，无法确认它表达"
                    f"{FIELD_LABELS[field]}；请引用带单位或日期的原话片段，"
                    "或改用 ask_user 收集"))
                continue
            # 键在本 Run 的不可变证据序列内有效。新回答即使同文也有新的序号。
            previous = applied_offsets.get(f"{latest_index}:{field}")
            if previous is not None and kind == "relative_offset":
                if previous["value"] != current.value_of(field) or checked_value != previous["value"]:
                    rejected.append(_reject(
                        field, "offset_already_applied", "该次调整已经生效，勿再次累计。"
                        "请以当前草稿为准，后续变更须引用新的用户回答"))
                continue
            reference = record.get("anchor") or anchor
            if (kind == "relative_offset" and reference
                    and reference.get(field) != current.value_of(field)):
                rejected.append(_reject(
                    field, "offset_base_changed", "原话所指的时间条件已变化，"
                    "请核对当前值，不能按新的基准再次调整"))
                continue
            computed = compute({"kind": kind, "quote": quote}, day,
                               anchor=reference, field=field)
            if not computed.ok:
                rejected.append(_reject(
                    field, computed.code or "invalid_expression",
                    computed.reason or "时间表达无法解析"))
                continue
            if computed.needs_confirmation:
                entry: dict[str, Any] = {
                    "field": field, "candidates": _candidates(computed)}
                if computed.reason:
                    entry["reason"] = computed.reason
                needs_confirmation.append(entry)
                continue
            # 跨日恢复时按原话日期计算，写入仍须满足当前可出行日期下界。
            if field == "plan_date" and computed.value < today.isoformat():
                rejected.append(_reject(
                    field, "expired_date", "原话对应日期已经过去，请确认新的出行日期"))
                continue
            if not value_agrees(checked_value, computed, field=field):
                rejected.append(_reject(
                    field, "value_mismatch",
                    "提交值与服务端按原话重算结果不一致；请以 server_value "
                    "重提或用 ask_user 确认",
                    server_value=computed_value(computed)))
                continue
        elif (field == "heritage_interests"
              and not _heritage_items_in_quote(
                  checked_value, normalized_quote)):
            rejected.append(_reject(
                field, "quote_not_relevant",
                "具体非遗项目名必须逐字出现在 quote 原话中；请引用包含这些"
                "项目名的原话片段，无原话依据改用 assumptions 或先 ask_user"))
            continue
        updates.append({"field": field, "value": checked_value,
                        "source": source})
        provenance[field] = latest_index
    return updates, rejected, needs_confirmation, provenance


def _candidates(computed: ComputeResult) -> list[Any]:
    """needs_confirmation 回执的候选值（区间给两端，范围给结构本身）。

    缺少基准等情形没有候选值，返回空列表并附 reason，避免回执出现
    ``[None]`` 这种模型无法向用户提问的候选。
    """
    if computed.value is None:
        return []
    if computed.end and isinstance(computed.value, str):
        if computed.end == computed.value:
            return [computed.value]
        return [computed.value, computed.end]
    if isinstance(computed.value, dict):
        return [dict(computed.value)]
    return [computed.value]


def _current_value_terms(field: str, value: Any) -> tuple[str, ...]:
    """当前字段值的受控文本形态（值本身、枚举标签、兴趣标签）用于动作引用。"""
    terms: list[str] = []
    values = value if isinstance(value, (list, tuple)) else (value,)
    for item in values:
        if isinstance(item, str) and item:
            terms.append(item)
    if isinstance(value, str) and field in FIELD_CHOICE_OPTIONS:
        for controlled, label in FIELD_CHOICE_OPTIONS[field]:
            if controlled == value:
                terms.append(label)
    if field == "interests":
        for item in values:
            label = INTEREST_LABELS.get(str(item))
            if label:
                terms.append(label)
    return tuple(dict.fromkeys(
        normalize_evidence_text(term) for term in terms if term))


def _action_quote_relevant(field: str, normalized_quote: str,
                           today: date,
                           current: PlanningRequirements | None = None) -> bool:
    """撤销/暂置 quote 是否表达目标字段（受控字段名/封闭时间表达/当前值）。

    这是破坏性动作的确定性字段归属约束，不是开放语义分类：非时间字段
    只认规范字段名/短名；时间字段另认可解析的封闭时间表达；当前字段
    值（如「自驾」「3000元」）也构成该字段的直接引用。
    """
    terms = (FIELD_LABELS.get(field, ""),
             *FIELD_SHORT_LABELS.get(field, ()))
    if any(term and term in normalized_quote for term in terms):
        return True
    if current is not None:
        value = current.value_of(field)
        for term in _current_value_terms(field, value):
            if term and term in normalized_quote:
                return True
    for kind in _ACTION_TIME_KINDS.get(field, ()):
        computed = compute({"kind": kind, "quote": normalized_quote}, today,
                           field=field)
        if computed.ok:
            return True
    return False


def _verify_actions(action: str, mapping: Mapping[str, Any], *,
                    conflicts: Mapping[str, Any],
                    normalized_evidence: list[str], bound: Sequence[str],
                    today: date, evidence: Sequence[str],
                    records: Sequence[Mapping[str, Any]], current: PlanningRequirements,
                    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """withdraw/defer quote 校验（存在性、字段作用域与字段相关性）。"""
    accepted: list[dict[str, Any]] = []
    rejected: list[dict[str, Any]] = []
    for raw_field, quote in mapping.items():
        field = str(raw_field)
        if field in conflicts:
            rejected.append(_reject(
                field, "conflicting_claim",
                "同一字段同时出现在 fields/withdraw/defer 中，指令含糊；"
                "请拆开或只保留一种操作"))
            continue
        if field not in FIELD_LABELS:
            rejected.append(_reject(field, "invalid_field",
                                    f"未知字段: {field}"))
            continue
        valid_quote = _validate_quote_structure(field, quote)
        if valid_quote is None:
            rejected.append(_reject(
                field, "quote_not_found",
                f"{action} 必须提供用户原话引用 quote（非空、"
                f"≤{MAX_QUOTE_LENGTH} 字）"))
            continue
        normalized_quote = normalize_evidence_text(valid_quote)
        compatible, foreign = _scoped_hits(
            normalized_quote, normalized_evidence, bound, field)
        if not compatible:
            reason = ("quote_field_mismatch" if foreign else "quote_not_found")
            rejected.append(_reject(
                field, reason,
                f"{action} 的 quote 未命中与该字段相关的用户原话"
                "（不得截断数字/日期片段）；请逐字引用完整原话"))
            continue
        if _superseded_by_latest_answer(field, compatible, bound):
            rejected.append(_reject(
                field, "quote_superseded",
                f"{action} 的 quote 来自更早原话，该字段已有更新的 Ask 答案；"
                "请引用最新 Ask 答案"))
            continue
        latest_index = compatible[-1][0]
        bound_hit = latest_index < len(bound) and bound[latest_index] == field
        if bound_hit and _bound_answer(
                field, records[latest_index] if records else {}, evidence[latest_index])[0]:
            rejected.append(_reject(
                field, "answer_mismatch", "该回答已确定字段值，不能用它撤回或暂置。"
                "保留原答案，如有变更请引用新原话"))
            continue
        if not bound_hit and field in TIME_PROPOSITION_FIELDS and (
                _BARE_QUANTITY_QUOTE.fullmatch(normalized_quote)):
            rejected.append(_reject(field, "quote_needs_context",
                                    "裸数字不能证明要清除哪个时间字段，请引用完整原话"))
            continue
        if not bound_hit and not _action_quote_relevant(
                field, normalized_quote, today, current):
            rejected.append(_reject(
                field, "quote_not_relevant",
                f"{action} 的 quote 未表达{FIELD_LABELS[field]}；"
                "请引用包含该字段名或该字段时间表达的原话片段，"
                "批量操作请分别引用包含各字段的原话"))
            continue
        # 撤销/暂置本身即否定语义：不套否定守卫（「日期先不要了」类
        # 引用是合法撤销证据）。
        accepted.append({"field": field, "evidence_index": compatible[-1][0]})
    return accepted, rejected


def _assumption_updates(assumptions: Mapping[str, Any], *,
                        occupied: Mapping[str, Any],
                        current: PlanningRequirements,
                        today: date,
                        ) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """模型显式推断 → inferred 更新（无 quote 要求；只做状态/值域不变量）。

    - 同批 fields/withdraw/defer 已覆盖该字段 → ``conflicting_claim``；
    - 用户明确值（user_input/choice_card）已记录且与假设不同 →
      ``assumption_conflict``（以用户明确值为准）；相同值幂等跳过；
    - 字段处于用户暂置 → ``deferred_locked``；
    - 假设日期早于 ``today`` → ``invalid_value``。
    用户原话中的语义矛盾由模型负责，不在此做文本语义解析。
    """
    updates: list[dict[str, Any]] = []
    rejected: list[dict[str, Any]] = []
    for raw_field, declared in assumptions.items():
        field = str(raw_field)
        if field not in FIELD_LABELS:
            rejected.append(_reject(field, "invalid_field",
                                    f"未知字段: {field}"))
            continue
        if not isinstance(declared, Mapping) or "value" not in declared:
            rejected.append(_reject(field, "invalid_value",
                                    "assumptions 项须为 {value, basis?} 对象"))
            continue
        if field in occupied:
            rejected.append(_reject(
                field, "conflicting_claim",
                "该字段已在本批 fields/withdraw/defer 中明确操作，"
                "不要再用 assumptions 重复提交"))
            continue
        if field in current.deferred:
            rejected.append(_reject(
                field, "deferred_locked",
                "该字段已被用户明确暂置（defer），推断值不得写入；"
                "请勿重复提交，或先请用户给出明确值"))
            continue
        try:
            checked_value = _checked_value(field, declared["value"])
        except FieldSpecError as exc:
            rejected.append(_reject(field, "invalid_value", str(exc)))
            continue
        if field == "plan_date" and isinstance(checked_value, str):
            try:
                assumed_date = date.fromisoformat(checked_value)
            except ValueError:
                assumed_date = None
            if assumed_date is not None and assumed_date < today:
                rejected.append(_reject(
                    field, "invalid_value",
                    "假设出发日期早于今天，不能作为出行日期"))
                continue
        existing = current.entries.get(field)
        if existing is not None and existing.get("source") in (
                "user_input", "choice_card"):
            if existing.get("value") == checked_value:
                # 与用户明确值一致：幂等无操作（不重复落 inferred）。
                continue
            rejected.append(_reject(
                field, "assumption_conflict",
                "用户已明确记录该字段的值，与本次推测不一致；"
                "以用户明确值为准，不要用 assumptions 覆盖或重复提交"))
            continue
        basis = declared.get("basis")
        if basis not in FIELD_SOURCE_BASES:
            basis = "model_assumption"
        updates.append({"field": field, "value": checked_value,
                        "source": "inferred", "basis": basis})
    return updates, rejected


# ── 公开入口 ─────────────────────────────────────────────────────────────

def validate_field_updates(
    *,
    evidence_texts: Sequence[str],
    fields: Mapping[str, Any],
    withdraw: Mapping[str, Any] | None = None,
    defer: Mapping[str, Any] | None = None,
    assumptions: Mapping[str, Any] | None = None,
    current: PlanningRequirements,
    today: date,
    anchor: Mapping[str, Any] | None = None,
    evidence_fields: Sequence[str] | None = None,
    update_sources: Mapping[str, str] | None = None,
    evidence_records: Sequence[Mapping[str, Any]] = (),
    draft_version: int | None = None,
    draft_updated_at: str | None = None,
    applied_offsets: Mapping[str, Any] | None = None,
) -> ProposalResult:
    """命题验证流水（纯函数、无 I/O、无模型调用）。

    - ``evidence_texts``：用户原话证据文本序列（Ask 答案/消息按时间序，
      题干不进入）；quote 存在性与紧邻否定守卫在其 NFKC+空白折叠域上判定；
    - ``evidence_fields``：与 ``evidence_texts`` 等长的字段绑定元数据
      （Ask 答案绑定的题目字段；自由消息/未绑定文本为 ``""``）。绑定到
      其他字段的回答不能支持本字段命题（``quote_field_mismatch``）；
      绑定到本字段的回答免于裸数字时间引用限制；缺省/长度不足按未绑定
      处理（不收紧既有调用方）；
    - ``fields``：受控字段 → 命题对象 ``{value, quote, kind?}``；时间字段
      （plan_date/travel_days）kind 必填且 ∈ TIME_KINDS；
    - ``withdraw``/``defer``：受控字段 → quote（撤销/暂置动作）；
    - ``assumptions``：受控字段 → ``{value, basis?}``（inferred）；与同批
      明确操作/用户既有明确值/暂置状态冲突时显式拒绝
      （``conflicting_claim``/``assumption_conflict``/``deferred_locked``）；
    - ``current``：当前需求（deferred 与 inferred 保护不变量依赖它）；
    - ``today``：服务端基准日（生产传 ``beijing_today``）；``anchor``：日历
      参照（缺省从 ``current`` 的 plan_date/travel_days 派生）；
    - ``update_sources``：受控字段 → 用户来源（仅 ``user_input``/
      ``choice_card``；缺省 ``user_input``）。供 Ask 受控字段自动写入区分
      点选/自由输入；工具根据命中证据的选项判定来源。

    本函数只产出 :class:`ProposalResult`，不直接改草稿；生命周期动作由
    上层分别应用（``with_field_cleared``/``with_deferred``/``with_update``）。
    """
    sources: dict[str, str] = {}
    if update_sources is not None:
        for raw_field, source in update_sources.items():
            if source not in PROPOSITION_UPDATE_SOURCES:
                raise ValueError(
                    f"命题更新来源不合法（仅允许 user_input/choice_card）: "
                    f"{source}")
            sources[str(raw_field)] = source
    evidence = [str(text or "") for text in (evidence_texts or ())]
    bound = ([str(field or "").strip() for field in evidence_fields]
             if evidence_fields is not None else [])
    if evidence_records and len(evidence_records) != len(evidence):
        raise ValueError("证据序列与来源记录必须逐项对应")
    normalized_evidence = [normalize_evidence_text(text) for text in evidence]
    # 日历参照：缺省从当前草稿派生（plan_date/travel_days）。
    anchor_ctx = anchor if isinstance(anchor, Mapping) else {
        "plan_date": current.value_of("plan_date"),
        "travel_days": current.value_of("travel_days"),
    }
    fields_map = fields if isinstance(fields, Mapping) else {}
    withdraw_map = withdraw if isinstance(withdraw, Mapping) else {}
    defer_map = defer if isinstance(defer, Mapping) else {}
    assumptions_map = (assumptions if isinstance(assumptions, Mapping) else {})

    channel_counts: dict[str, int] = {}
    for mapping in (fields_map, withdraw_map, defer_map):
        for raw_field in mapping:
            channel_counts[str(raw_field)] = (
                channel_counts.get(str(raw_field), 0) + 1)
    conflicts = {field for field, count in channel_counts.items() if count > 1}

    updates, rejected, needs_confirmation, provenance = _verify_fields(
        fields_map, conflicts=conflicts,
        normalized_evidence=normalized_evidence, bound=bound, today=today,
        anchor=anchor_ctx, update_sources=sources, evidence=evidence,
        records=evidence_records, current=current, draft_version=draft_version,
        draft_updated_at=draft_updated_at, applied_offsets=applied_offsets or {})
    withdrawals, action_rejected = _verify_actions(
        "withdraw", withdraw_map, conflicts=conflicts,
        normalized_evidence=normalized_evidence, bound=bound, today=today,
        evidence=evidence, records=evidence_records, current=current)
    rejected.extend(action_rejected)
    deferrals, action_rejected = _verify_actions(
        "defer", defer_map, conflicts=conflicts,
        normalized_evidence=normalized_evidence, bound=bound, today=today,
        evidence=evidence, records=evidence_records, current=current)
    rejected.extend(action_rejected)

    occupied = dict(fields_map)
    for mapping in (withdraw_map, defer_map):
        occupied.update(mapping)
    assumption_updates, assumption_rejected = _assumption_updates(
        assumptions_map, occupied=occupied, current=current, today=today)
    # 用户输入在前、推断在后：with_update 的来源优先级保证 inferred 永不
    # 覆盖本批或既有的用户明确值。
    updates.extend(assumption_updates)
    rejected.extend(assumption_rejected)
    # 同字段跨通道冲突在 fields / withdraw / defer 校验两侧都会生成
    # 回执，按 (字段, 原因, 文案) 去重，避免模型收到重复的纠错提示。
    deduped: list[dict[str, Any]] = []
    seen_rejections: set[tuple[Any, Any, Any]] = set()
    for item in rejected:
        key = (item.get("field"), item.get("reason"), item.get("message"))
        if key in seen_rejections:
            continue
        seen_rejections.add(key)
        deduped.append(item)

    return ProposalResult(
        updates=tuple(updates),
        rejected=tuple(deduped),
        needs_confirmation=tuple(needs_confirmation),
        withdrawals=tuple(withdrawals),
        deferrals=tuple(deferrals),
        provenance=freeze_immutable_value(provenance),
        evidence=freeze_immutable_value({
            field: evidence_records[index] for field, index in provenance.items()
        } if evidence_records else {}),
        applied_offsets={
            f"{provenance[item['field']]}:{item['field']}": {
                "value": item["value"], "base_version": draft_version}
            for item in updates
            if item["field"] in provenance and item["field"] in TIME_PROPOSITION_FIELDS
            and fields_map[item["field"]].get("kind") == "relative_offset"
        },
    )
