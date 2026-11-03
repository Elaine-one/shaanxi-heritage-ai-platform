"""Structured report expression over one immutable itinerary; no second schedule."""
from __future__ import annotations

from datetime import date, timedelta
import math
import re
import unicodedata
from typing import Literal

from pydantic import Field, field_validator, model_validator

from Agent.core.contracts.immutable import compact_json
from Agent.domain.itinerary.place_identity import same_route_place
from Agent.domain.itinerary.activity_plan import ActivityPlan, Value


class ReportContentConflict(ValueError):
    """可修复的领域拒绝；诊断只定位字段，不携带报告/观察全文。"""

    def __init__(self, message, *, field, next_step, activity_id=None, record_id=None,
                 draft_issue=False):
        super().__init__(message)
        self.details = {"kind": "report_content_conflict", "field": field,
                        "next_step": next_step}
        if activity_id is not None:
            self.details["activity_id"] = activity_id
        if record_id is not None:
            self.details["record_id"] = record_id
        #: 计划事实冲突（日期/时刻/交通/返程/路线测量）：报告阶段改不了工作稿，
        #: 必须交给同一 Run 的 draft-issue 守卫计数并终止，而不是让模型反复重试。
        if draft_issue:
            self.details["draft_issue"] = True


class ActivityNote(Value):
    activity_id: str
    insight: str = Field(default="", max_length=1000)
    tips: str = Field(default="", max_length=1000)


class ChecklistItem(Value):
    action: str = Field(min_length=1, max_length=300)
    channel: str = Field(default="", max_length=300)
    days_before: int = Field(default=0, ge=0, le=365)


ClaimProof = Literal["quote", "baseline", "activity_fact", "record"]
ClaimBasis = Literal[
    "plan_date", "plan_time", "plan_schedule", "plan_transport", "plan_return",
    "activity_change",
    "heritage_identity", "knowledge", "performance", "opening", "ticket_price",
    "weather", "external_fact"]
ClaimChange = Literal["removed", "added", "modified", "moved", "replaced"]

#: 计划事实只由工作稿结构证明；外部事实只由真实原文证明。两者不可互相顶替。
PLAN_FACT_BASES = frozenset({"plan_date", "plan_time", "plan_schedule",
                             "plan_transport", "plan_return"})
EXTERNAL_FACT_BASES = frozenset({"heritage_identity", "knowledge", "performance",
                                 "opening", "ticket_price", "weather", "external_fact"})
#: 结构化记录事实：服务端按记录字段核验，模型只给 record_id，**不复述值**。
#: 2026-11-01 裁定：天气窗口/非遗身份是记录里的并列结构化字段，让模型逐字
#: 复述必然漂移（真机 quote_unmatched 的主因）；这两类改由服务端取值核验。
RECORD_FACT_BASES = frozenset({"weather", "heritage_identity"})
#: 封闭表：主张类型 → 允许的证明来源。没有 other/兜底分支。
#: 结构化记录可按 basis 用 ``record``（服务端核验）或旧 ``quote``（兼容已存
#: 报告）；自由文本仍只允许 ``quote``。
CLAIM_PROOF_MATRIX = {
    **{basis: frozenset({"activity_fact"}) for basis in PLAN_FACT_BASES},
    "activity_change": frozenset({"baseline"}),
    **{basis: frozenset({"record", "quote"}) if basis in RECORD_FACT_BASES
       else frozenset({"quote"}) for basis in EXTERNAL_FACT_BASES},
}
#: 只有这些主张的原文必须同时含计划日期、活动名称与计划时刻。
_DATE_BOUND_BASES = frozenset({"performance", "opening"})
_PRICE_PATTERN = re.compile(r"\d+\s*(?:元|块|人民币)|\d+\s*rmb|免票|免费", re.IGNORECASE)


class ClaimSupport(Value):
    """一条核心证据；``proof`` 只证明它所对应的对象域。

    ``basis`` 决定这条主张在证明什么，因而也决定唯一合法的 ``proof``：
    计划事实只能由工作稿证明，版本变更只能由服务端基线差异证明，外部事实
    只能由同项目逐字原文证明。主张类型不是标签，不能用来把未经支持的
    外部事实包装成结构化事实。
    """

    core_index: int = Field(ge=0)
    activity_id: str = Field(description="该证据支持的活动 ID（版本变更可为上一版已删除的活动）")
    record_id: str = Field(default="", max_length=200, description=(
        "proof=quote 时必填：本会话 read_thread_research/query_heritage 返回的真实 record_id。"))
    quote: str = Field(default="", max_length=2000, description=(
        "proof=quote 时必填：逐字来自 record_id 同一项目字段的原文；"
        "不得改写、拼接或跨项目引用。"))
    claim: str = Field(default="", max_length=300, description="这条证据支持的具体结论（一句话）")
    proof: ClaimProof = Field(default="quote", description=(
        "quote=原文证据；baseline=本次版本变更（服务端按基线差异核对）；"
        "activity_fact=工作稿计划事实（计划日期/时刻/安排/交通/返程）；"
        "record=结构化记录事实（天气窗口/非遗身份：只给 record_id，服务端取值核验）。"))
    basis: ClaimBasis = Field(default="knowledge", description=(
        "主张类型：plan_date/plan_time/plan_schedule/plan_transport/plan_return（只配 "
        "activity_fact）；activity_change（只配 baseline）；heritage_identity/weather（可配 "
        "record：只给 record_id，服务端按记录取值核验，不要复述）；knowledge/performance/"
        "opening/ticket_price/external_fact（只配 quote）。"))
    change: ClaimChange | None = Field(default=None, description=(
        "proof=baseline 时必填：removed/added/modified/moved/replaced，必须与服务端基线差异一致。"))
    related_activity_id: str = Field(default="", max_length=100, description=(
        "change=replaced 时必填：替换后新增的活动 ID；旧活动放 activity_id。"))

    @model_validator(mode="after")
    def claim_shape(self):
        allowed = CLAIM_PROOF_MATRIX[self.basis]
        if self.proof not in allowed:
            raise ValueError(
                f"{self.basis} 主张只能用 proof={'/'.join(sorted(allowed))} 证明："
                "计划事实由工作稿（activity_fact）证明，版本变更由服务端差异"
                "（baseline）证明，外部事实（开放/演出/票价/天气/非遗知识）必须提供"
                "逐字原文（quote）；activity_fact 不能证明外部现实")
        if self.proof == "quote":
            if not self.record_id.strip() or not self.quote.strip():
                raise ValueError("quote 证据必须提供 record_id 与逐字原文 quote")
        elif self.proof == "record":
            # 结构化记录事实：只给 record_id，服务端按记录字段核验；quote 必须
            # 留空（模型不复述值）。天气窗口/非遗身份是并列字段，逐字复述必然漂移。
            if not self.record_id.strip():
                raise ValueError("record 证据必须提供 record_id（服务端按记录字段核验）")
            if self.quote.strip():
                raise ValueError(
                    "record 证据不要填写 quote：等级/批次/天气等由服务端从记录取值渲染")
        elif self.record_id.strip() or self.quote.strip():
            raise ValueError("baseline/activity_fact 证据不填写 record_id 或 quote")
        if self.proof == "baseline":
            if self.change is None:
                raise ValueError(
                    "baseline 证据必须声明 change=removed|added|modified|moved|replaced，"
                    "服务端据此核对基线差异中的同一对象")
            if self.change == "replaced" and not self.related_activity_id.strip():
                raise ValueError("change=replaced 必须同时给出 related_activity_id（替换后的新活动）")
            if self.change != "replaced" and self.related_activity_id.strip():
                raise ValueError("只有 change=replaced 才填写 related_activity_id")
        elif self.change is not None or self.related_activity_id.strip():
            raise ValueError("change/related_activity_id 只能用于 proof=baseline 的版本变更主张")
        return self


class RetiredNote(Value):
    """更新时主动停用的上一版内容；必须写明理由，供审阅判断是否成立。"""

    activity_id: str
    field: Literal["insight", "tips", "evidence"]
    reason: str = Field(min_length=1, max_length=200)


class RequirementBinding(Value):
    """一条核心要求由哪一类事实成立；对象域由 ``change`` 决定。

    - 未声明 ``change``（旧格式）：绑定当前工作稿里支持该要求的活动；
    - ``change`` 为版本变更：对象在**上一版**或变更后的当前稿，规则与
      :class:`ClaimSupport` 的 baseline 证据完全一致——被真正删除的活动
      不需要出现在当前稿，也不能用任何存续活动顶替。
    """

    core_index: int = Field(ge=0)
    activity_ids: tuple[str, ...] = ()
    change: ClaimChange | None = Field(default=None, description=(
        "版本变更类要求：removed/added/modified/moved/replaced；不填表示由当前活动事实支持。"))
    baseline_activity_id: str = Field(default="", max_length=100, description=(
        "change 非空时的对象身份：removed/modified/moved 为上一版活动 ID，replaced 为被替换的旧活动。"))
    related_activity_id: str = Field(default="", max_length=100, description=(
        "change=replaced 时替换后的当前活动 ID。"))

    @model_validator(mode="after")
    def binding_shape(self):
        if len(set(self.activity_ids)) != len(self.activity_ids):
            raise ValueError("核心要求绑定不能重复引用同一活动")
        if self.change is None:
            if not self.activity_ids:
                raise ValueError("当前活动绑定必须至少引用一个活动")
            if self.baseline_activity_id.strip() or self.related_activity_id.strip():
                raise ValueError("baseline_activity_id/related_activity_id 只在版本变更绑定里填写")
            return self
        if self.change != "added" and not self.baseline_activity_id.strip():
            raise ValueError(f"change={self.change} 必须给出 baseline_activity_id（上一版对象）")
        if self.change == "added":
            if self.baseline_activity_id.strip():
                raise ValueError("change=added 的 baseline_activity_id 必须留空：新增对象上一版不存在")
            if not self.activity_ids:
                raise ValueError("change=added 必须用 activity_ids 指向新增的当前活动")
            if self.related_activity_id.strip():
                raise ValueError("change=added 用 activity_ids 指向新增的当前活动，不填 related_activity_id")
        if self.change in {"modified", "moved"}:
            if set(self.activity_ids) != {self.baseline_activity_id}:
                raise ValueError(f"change={self.change} 的 activity_ids 必须就是该活动本身")
            if self.related_activity_id.strip():
                raise ValueError("change=modified/moved 不填写 related_activity_id")
        if self.change == "removed":
            if self.activity_ids:
                raise ValueError("change=removed 只指向上一版被删除的活动，不绑定任何当前活动")
            if self.related_activity_id.strip():
                raise ValueError("change=removed 不填写 related_activity_id；替换用 change=replaced")
        if self.change == "replaced":
            if not self.related_activity_id.strip():
                raise ValueError("change=replaced 必须给出 related_activity_id（替换后的当前活动）")
            if self.activity_ids and set(self.activity_ids) != {self.related_activity_id}:
                raise ValueError("change=replaced 的 activity_ids 只能等于替换后的活动")
        return self

    def current_activity_ids(self) -> tuple[str, ...]:
        """该绑定在**当前稿**里可定位的对象（删除类没有）。"""
        if self.change is None:
            return self.activity_ids
        if self.change == "added":
            return self.activity_ids
        if self.change in {"modified", "moved"}:
            return (self.baseline_activity_id,)
        if self.change == "replaced":
            return (self.related_activity_id,)
        return ()


class ReportNotes(Value):
    title: str = Field(min_length=1, max_length=120)
    overview: str = Field(default="", max_length=2000)
    activity_notes: tuple[ActivityNote, ...] = ()
    checklist: tuple[ChecklistItem, ...] = ()
    core_evidence: tuple[ClaimSupport, ...] = ()
    requirement_bindings: tuple[RequirementBinding, ...] = ()
    retired: tuple[RetiredNote, ...] = ()

    @field_validator("overview")
    @classmethod
    def expression_is_not_a_timetable(cls, value):
        # This is an expression schema boundary, not an attempt to infer truth
        # from prose. All clock values must use the existing activity fields.
        if re.search(r"\d{1,2}[:：]\d{2}", value):
            raise ValueError("具体时刻写入工作稿，报告解释不另写时间表")
        return value


def unwrapped_result(row):
    result = row.get("result") if isinstance(row, dict) else None
    if isinstance(result, dict) and "result" in result:
        result = result["result"]
    if isinstance(result, dict) and isinstance(result.get("full_result"), (dict, list)):
        full = result["full_result"]
        # 超大结果（>200KB）在持久化处被替换为截断标记而不是内容：
        # {"truncated_at_source": True, ...}。它**不是**可引用的原文——
        # 若当内容返回，身份/天气/quote/正文续读会全部静默落空。
        if isinstance(full, dict) and full.get("truncated_at_source") is True:
            return {}
        # 引用匹配使用研究 owner 保存的完整原文；模型摘要的 160 字截断
        # 不代表原文缺失。
        return full
    return result if isinstance(result, (dict, list)) else {}


#: 自由文本事实的近似定位阈值：归一化后仍不连续时，允许"最长公共子串 ≥ 8 字"
#: 视为同一片段（真机：网页"11月1日 小雨" vs 模型引"11月1日有小雨"）。低于
#: 阈值不通过——否则两字片段可以绕过"必须能定位"的防伪造底线。
_APPROX_MIN_CHARS = 8


def _normalized_text(value) -> str:
    """匹配用归一化：NFKC（全半角）+ 去空白 + 统一引号/破折号。"""
    text = unicodedata.normalize("NFKC", str(value or ""))
    for source, target in (("‘", "'"), ("’", "'"), ("“", '"'),
                           ("”", '"'), ("—", "-"), ("–", "-")):
        text = text.replace(source, target)
    return re.sub(r"\s+", "", text)


def _longest_common_substring(left: str, right: str) -> str:
    best_start, best_len = 0, 0
    previous = [0] * (len(right) + 1)
    for i in range(1, len(left) + 1):
        current = [0] * (len(right) + 1)
        for j in range(1, len(right) + 1):
            if left[i - 1] == right[j - 1]:
                current[j] = previous[j - 1] + 1
                if current[j] > best_len:
                    best_len, best_start = current[j], i - current[j]
        previous = current
    return left[best_start:best_start + best_len]


def _approx_quote(text: str, quote: str) -> str:
    """归一化/最长公共子串定位；返回命中的原文片段（空=定位不到）。"""
    if not text or not quote:
        return ""
    if quote in text:
        return quote
    compact_text, compact_quote = _normalized_text(text), _normalized_text(quote)
    if compact_quote and compact_quote in compact_text:
        return quote  # 仅排版差异：按原 quote 记录
    common = _longest_common_substring(compact_quote, compact_text)
    if len(common) >= _APPROX_MIN_CHARS:
        return common
    return ""


def _quote_value(value, quote):
    if not isinstance(value, str) or not quote:
        return -1
    return value.find(quote)


def quote_field(item, quote):
    if not isinstance(item, dict) or not quote:
        return None
    preferred = ("introduction", "features", "description", "text", "summary",
                 "name", "category", "region", "value", "history")
    for key in preferred:
        if _quote_value(item.get(key), quote) >= 0:
            return key
    for key, value in item.items():
        if isinstance(value, str) and _quote_value(value, quote) >= 0:
            return key
    return None


def quote_window(text, quote, radius=160):
    position = text.find(quote)
    start = max(0, position - radius)
    return text[start:position + len(quote) + radius]


def _source_label(record):
    tool_name = record.get("tool_name") or record.get("source")
    if tool_name == "query_heritage":
        return "资料库"
    if tool_name == "fetch_webpage":
        return "外部资料"
    return "研究记录"


def _is_truncated_at_source(record) -> bool:
    """记录是否是"超过保存上限、只留了截断标记"的状态。"""
    result = record.get("result") if isinstance(record, dict) else None
    if not isinstance(result, dict):
        return False
    if result.get("truncated_at_source") is True:
        return True
    full = result.get("full_result")
    return isinstance(full, dict) and full.get("truncated_at_source") is True


def _match_quote(record, quote, item):
    """原文匹配：列表型结果按项目身份/字段，网页按正文，其余按结构。"""
    if _is_truncated_at_source(record):
        # 归因必须准确：这不是"原文里没有这句话"，而是结果太大没保存全文。
        # 否则模型会去删主张/换措辞，而不是用更窄条件重查。
        return {"status": "record_truncated",
                "reason": ("该记录超过保存上限，只保留了摘要字段，不能当作原文引用；"
                           "请用更窄的条件重新查询后再引用")}
    payload = unwrapped_result(record)
    tool_name = record.get("tool_name") or record.get("source")
    # 只有 query_heritage 的结果承载"项目身份绑定"语义；query_nearby 的
    # items 形状相同（也含 heritage_id），但语义是"地点附近的候选"，
    # 按身份语义拒绝会误报 project_unbound。
    if tool_name == "query_heritage" and isinstance(payload, dict) \
            and isinstance(payload.get("items"), list):
        items = [value for value in payload["items"] if isinstance(value, dict)]
        if not items:
            return {"status": "empty_result", "reason": "查询返回 0 条项目"}
        target = item.heritage_id if item.kind == "heritage" else None
        if target is None and any(value.get("heritage_id") for value in items):
            return {"status": "project_unbound",
                    "reason": "非遗项目资料只能支持同项目的非遗活动，不能落到其他活动上"}
        candidates = items
        if target:
            candidates = [value for value in items if value.get("heritage_id") == target]
            if not candidates:
                return {"status": "wrong_project",
                        "available_heritage_ids": [value.get("heritage_id")
                                                   for value in items[:8] if value.get("heritage_id")]}
        for candidate in candidates:
            field = quote_field(candidate, quote)
            if field:
                return {"status": "matched", "field": field,
                        "heritage_id": candidate.get("heritage_id"),
                        "item_name": candidate.get("name"),
                        "excerpt": quote_window(candidate[field], quote)}
            # 自由文本近似定位：NFKC/去空白后包含，或最长公共子串 ≥ 8 字。
            for key, value in candidate.items():
                if not isinstance(value, str) or not value:
                    continue
                approx = _approx_quote(value, quote)
                if approx:
                    return {"status": "matched", "field": key, "match_kind": "approx",
                            "heritage_id": candidate.get("heritage_id"),
                            "item_name": candidate.get("name"),
                            "excerpt": quote_window(value, approx)}
        if target:
            # 原文属于同一记录里的另一个项目：不是“没匹配”，而是引错项目。
            for candidate in items:
                field = quote_field(candidate, quote)
                if field:
                    return {"status": "wrong_project",
                            "matched_heritage_id": candidate.get("heritage_id"),
                            "available_heritage_ids": [value.get("heritage_id")
                                                       for value in items[:8]
                                                       if value.get("heritage_id")]}
        return {"status": "quote_unmatched",
                "available_fields": [key for key in candidates[0]
                                     if isinstance(candidates[0].get(key), str)][:12]}
    if isinstance(payload, dict) and isinstance(payload.get("text"), str):
        text = payload["text"]
        if quote and quote in text:
            return {"status": "matched", "field": "text", "excerpt": quote_window(text, quote)}
        approx = _approx_quote(text, quote)
        if approx:
            return {"status": "matched", "field": "text", "match_kind": "approx",
                    "excerpt": quote_window(text, approx)}
        return {"status": "quote_unmatched", "reason": "引用原文未出现在网页正文"}
    serialized = compact_json(payload)
    if quote and quote in serialized:
        position = serialized.find(quote)
        return {"status": "matched", "field": "result",
                "excerpt": serialized[max(0, position - 160): position + len(quote) + 160]}
    return {"status": "quote_unmatched", "reason": "引用原文未出现在该记录结果中"}


def _date_forms(plan_date):
    target = date.fromisoformat(plan_date)
    return (target.isoformat(), f"{target.year}年{target.month}月{target.day}日")


def _performance_status(quote, day, item):
    if item.kind not in {"heritage", "poi"}:
        return "unsupported", "该活动不是可核对演出/开放信息的活动"
    if not day.plan_date:
        return "date_mismatch", "活动没有计划日期，无法核对演出日期"
    if not any(value in quote for value in _date_forms(day.plan_date)):
        return "date_mismatch", "引用原文没有活动计划日期"
    if item.title not in quote:
        return "title_mismatch", "引用原文没有活动名称"
    if item.start_time and item.start_time not in quote:
        return "time_mismatch", "引用原文没有活动开始时间"
    return "matched", ""


def plan_fact_status(claim, day, item, return_fact):
    """``activity_fact`` 究竟证明了什么：只限工作稿里的计划事实。

    返回 ``(status, reason, verified)``；``verified`` 是确定性层**实际**
    核对过的字段，供审阅与成品如实标注，绝不代表整句主张已被证明。
    """
    basis = claim.basis
    if basis == "plan_schedule":
        return "matched", "", ["activity_present"]
    if basis == "plan_date":
        if not day.plan_date:
            return "plan_fact_missing", "该活动所在日没有计划日期，无法证明日期安排", []
        return "matched", "", [f"planned_date:{day.plan_date}"]
    if basis == "plan_time":
        if not item.start_time:
            return "plan_fact_missing", "该活动没有计划开始时刻，无法证明时间安排", []
        verified = [f"planned_start_time:{item.start_time}"]
        if item.duration_minutes is not None:
            verified.append(f"planned_minutes:{item.duration_minutes}")
        return "matched", "", verified
    if basis == "plan_transport":
        if item.kind != "transport" or not (item.origin and item.destination and item.mode):
            return "plan_fact_missing", "该活动不是带起点、终点与方式的交通安排", []
        verified = ["planned_origin_destination", f"mode:{item.mode}"]
        if item.route_record_id:
            # 实测路线是绑定在活动上的真实 provider 测量，不是模型自报。
            verified.append("bound_route_measurement")
        return "matched", "", verified
    if basis == "plan_return":
        if return_fact is None or return_fact.status != "known":
            status = return_fact.status if return_fact is not None else "unknown"
            hint = {
                "unclosed": "最后一天没有回到出发地的交通",
                "absent": "工作稿没有返程交通",
                "ambiguous": "返程日落点跨城市、归属未核实",
            }.get(status, "返程事实未知")
            return ("plan_fact_missing",
                    f"返程未闭环（{hint}；status={status}）", [])
        if return_fact.activity_id:
            matched = return_fact.activity_id == item.activity_id
        else:
            # 段内缺少进入出发城市的交通活动时只按日落点判定，必须仍是交通活动。
            matched = return_fact.day_index == day.day_index and item.kind == "transport"
        if not matched:
            return ("plan_fact_missing",
                    f"该活动不是已确认的最终返程（第 {return_fact.day_index} 天，"
                    f"{return_fact.activity_id}）", [])
        verified = [f"return_day:{return_fact.day_index}", f"return_basis:{return_fact.basis}"]
        if return_fact.activity_id == item.activity_id:
            verified.append("final_return_activity")
        return "matched", "", verified
    return "plan_fact_missing", "未知的计划事实类型", []


def external_fact_status(claim, record, quote, day, item):
    """``quote`` 证明的外部事实：核对对象与主张类型的额外确定性条件。"""
    basis = claim.basis
    tool_name = record.get("tool_name") or record.get("source")
    if basis in _DATE_BOUND_BASES:
        return _performance_status(quote, day, item)
    if basis == "weather":
        if tool_name != "lookup_travel_weather":
            return "wrong_source", "天气主张必须来自本会话真实的天气查询记录"
        if not day.plan_date or not any(value in quote for value in _date_forms(day.plan_date)):
            return "date_mismatch", "引用原文没有行程日期，不能证明该日天气"
        return "matched", ""
    if basis == "ticket_price" and not _PRICE_PATTERN.search(quote):
        return "price_missing", "引用原文没有票价信息，不能证明票价"
    return "matched", ""


def _baseline_index(baseline):
    """基线差异 → 每个变更对象的中性事实；删除的对象只存在于基线域。"""
    diff = (baseline or {}).get("diff") or {}
    index = {}
    for row in diff.get("removed") or ():
        if not isinstance(row, dict) or not row.get("activity_id"):
            continue
        index[row["activity_id"]] = {"detected_change": "removed", "fields": {},
                                     "fact": row}
    for row in diff.get("added") or ():
        if not isinstance(row, dict) or not row.get("activity_id"):
            continue
        index[row["activity_id"]] = {"detected_change": "added", "fields": {},
                                     "fact": row, "new": True}
    for row in diff.get("changed") or ():
        if not isinstance(row, dict) or not row.get("activity_id"):
            continue
        field = row.get("field")
        entry = index.setdefault(row["activity_id"], {
            "detected_change": "modified", "fields": {}, "fact": row})
        entry["fields"][field] = {"before": row.get("before"), "after": row.get("after")}
        # 只有“日序/日期”这种位置变化才算移动到另一天；其余字段是原地修改。
        moved = set(entry["fields"]) <= {"day_index", "date"}
        entry["detected_change"] = "moved" if moved else "modified"
    return index


def _change_matches(declared, detected, fields):
    if declared in {"removed", "added"}:
        return declared == detected
    if declared == "modified":
        return detected == "modified"
    if declared == "moved":
        # 移动默认指换到另一天；只改日期字段（同日改期）也算换到另一日。
        return detected == "moved" or (detected == "modified" and "date" in fields)
    return False


#: 绑定对象域的状态词表（与 claim_audit 同名同义，便于审阅与排障）。
_BINDING_GAP_REASONS = {
    "binding_baseline_unavailable": "更新基线不可用，无法核对版本变更类要求",
    "binding_baseline_unproven": "基线差异里没有该对象的这类变更",
    "binding_change_mismatch": "声明的要求变更种类与服务端差异不一致",
    "binding_target_present": "要求声明删除，但该活动仍在当前工作稿里",
    "binding_current_missing": "绑定的当前活动不在工作稿里",
    "binding_related_unproven": "替换后的活动不在当前工作稿或不在新增项中",
    "binding_evidence_mismatch": "同一核心要求的绑定对象与变更证据不是同一事实",
    "requirement_evidence_missing": "版本变更类要求缺少同对象的基线证据",
}


def requirement_binding_status(binding, *, activities, baseline_index, baseline_available):
    """绑定对象域的唯一判定：这条要求由哪一类事实成立。

    ``activities`` 是当前稿活动 id 集合；``baseline_index`` 是
    :func:`_baseline_index` 的结果。返回 ``(status, reason, verified)``，
    ``verified`` 只列真正核对过的对象事实。删除类要求不得借助任何存续活动。
    """
    if binding.change is None:
        missing = [key for key in binding.activity_ids if key not in activities]
        if missing:
            return ("binding_current_missing",
                    f"绑定的活动不在当前工作稿：{', '.join(missing[:5])}", [])
        return "ok", "", [f"current_activity:{key}" for key in binding.activity_ids]
    if not baseline_available:
        return "binding_baseline_unavailable", _BINDING_GAP_REASONS[
            "binding_baseline_unavailable"], []
    if binding.change == "added":
        new_ids = [key for key in binding.activity_ids
                   if baseline_index.get(key, {}).get("detected_change") == "added"]
        if not new_ids:
            return ("binding_baseline_unproven",
                    _BINDING_GAP_REASONS["binding_baseline_unproven"] + "（新增项）", [])
        if any(key not in activities for key in new_ids):
            return ("binding_current_missing",
                    _BINDING_GAP_REASONS["binding_current_missing"], [])
        return "ok", "", [f"baseline.added:{key}" for key in new_ids]
    entry = baseline_index.get(binding.baseline_activity_id)
    if binding.change == "replaced":
        related = binding.related_activity_id
        if entry is None or entry["detected_change"] != "removed":
            return ("binding_baseline_unproven",
                    _BINDING_GAP_REASONS["binding_baseline_unproven"] + "（被替换对象应被移除）", [])
        if baseline_index.get(related, {}).get("detected_change") != "added":
            return ("binding_related_unproven",
                    _BINDING_GAP_REASONS["binding_related_unproven"], [])
        if related not in activities:
            return ("binding_related_unproven",
                    _BINDING_GAP_REASONS["binding_related_unproven"], [])
        return "ok", "", [f"baseline.removed:{binding.baseline_activity_id}",
                          f"baseline.added:{related}"]
    if entry is None:
        return ("binding_baseline_unproven",
                _BINDING_GAP_REASONS["binding_baseline_unproven"], [])
    detected = entry["detected_change"]
    if binding.change == "removed":
        if binding.baseline_activity_id in activities:
            return ("binding_target_present",
                    _BINDING_GAP_REASONS["binding_target_present"], [])
        if detected != "removed":
            return ("binding_change_mismatch",
                    _BINDING_GAP_REASONS["binding_change_mismatch"] + f"（实际 {detected}）", [])
        return "ok", "", [f"baseline.removed:{binding.baseline_activity_id}"]
    if not _change_matches(binding.change, detected, entry["fields"]):
        return ("binding_change_mismatch",
                _BINDING_GAP_REASONS["binding_change_mismatch"] + f"（实际 {detected}）", [])
    if binding.baseline_activity_id not in activities:
        return ("binding_current_missing", _BINDING_GAP_REASONS["binding_current_missing"], [])
    return "ok", "", [f"baseline.{detected}:{binding.baseline_activity_id}"] + [
        f"field:{name}" for name in sorted(entry["fields"])]


def _previous_quote(baseline_notes, activity_id):
    """上一版同一活动的逐字引用（有界）：更新时直接沿用，不要另找一句。"""
    if baseline_notes is None or not activity_id:
        return None
    for claim in baseline_notes.core_evidence:
        if claim.proof == "quote" and claim.activity_id == activity_id and claim.quote:
            return {"record_id": claim.record_id, "quote": claim.quote[:400]}
    return None


def _baseline_quotes(baseline_notes, activity_id):
    if baseline_notes is None:
        return []
    return [{"record_id": claim.record_id, "quote": claim.quote[:400]}
            for claim in baseline_notes.core_evidence
            if claim.proof == "quote" and claim.activity_id == activity_id and claim.quote][:2]


def _change_claim_key(claim):
    """变更证据的对象指纹：对象 + 变更种类 + 替换对象。"""
    return (claim.activity_id, claim.change, claim.related_activity_id or "")


def _binding_claim_key(binding):
    if binding.change == "added":
        # 新增对象在上一版不存在，对象身份就是新增后的当前活动。
        return (binding.activity_ids[0] if binding.activity_ids else "",
                binding.change, "")
    # 替换的对象身份是「被替换的旧活动」，与 ClaimSupport 的 activity_id 同义；
    # 替换后的活动作为第二身份参与比对。
    return (binding.baseline_activity_id, binding.change,
            binding.related_activity_id or "")


def audit_requirement_bindings(plan, notes: ReportNotes, baseline=None, *, claim_audit=None):
    """核验每条要求的绑定对象，并要求它与同 core_index 的变更证据同源。

    返回 ``checks``（每条绑定一项，含 ``current_activity_ids`` 供成品与审阅
    共用）、``errors``（不得保存的项）与 ``by_core_index``。
    """
    activities = {item.activity_id for day in plan.days for item in day.items}
    baseline = baseline or {}
    baseline_available = bool(baseline.get("available"))
    baseline_index = _baseline_index(baseline) if baseline_available else {}
    claims_by_core = {}
    for claim in notes.core_evidence:
        claims_by_core.setdefault(claim.core_index, []).append(claim)
    checks, errors = [], []
    seen = set()
    for binding in notes.requirement_bindings:
        status, reason, verified = requirement_binding_status(
            binding, activities=activities, baseline_index=baseline_index,
            baseline_available=baseline_available)
        row = {"core_index": binding.core_index, "status": status, "reason": reason,
               "verified": verified, "change": binding.change,
               "baseline_activity_id": binding.baseline_activity_id or None,
               "related_activity_id": binding.related_activity_id or None,
               "declared_activity_ids": list(binding.activity_ids),
               "current_activity_ids": list(binding.current_activity_ids())}
        if binding.core_index in seen:
            status, reason = "requirement_binding_duplicate", "同一核心要求只能有一条绑定"
            row.update(status=status, reason=reason)
        seen.add(binding.core_index)
        changes = [claim for claim in claims_by_core.get(binding.core_index, ())
                   if claim.proof == "baseline"]
        if status == "ok" and binding.change is not None:
            wanted = _binding_claim_key(binding)
            matched = [index for index, claim in enumerate(notes.core_evidence)
                       if claim.proof == "baseline"
                       and claim.core_index == binding.core_index
                       and _change_claim_key(claim) == wanted]
            row["evidence_claim_indexes"] = matched[:8]
            if not matched:
                if changes:
                    status = "binding_evidence_mismatch"
                    reason = (_BINDING_GAP_REASONS["binding_evidence_mismatch"]
                              + "：变更证据指向 "
                              + "、".join(sorted({str(claim.activity_id) for claim in changes})[:3]))
                else:
                    status = "requirement_evidence_missing"
                    reason = _BINDING_GAP_REASONS["requirement_evidence_missing"]
                row.update(status=status, reason=reason)
        elif status == "ok" and binding.change is None and changes:
            # 存续活动不能代表一次版本变更：同一 core_index 已有变更证据时，
            # 绑定必须是同对象的变更绑定（真实 v2 的缺陷形状）。
            status = "binding_evidence_mismatch"
            row.update(status=status, reason=(
                _BINDING_GAP_REASONS["binding_evidence_mismatch"]
                + "：当前活动绑定与基线变更证据同时存在；删除/修改类要求请用 change= 绑定同一对象"),
                conflicting_activity_ids=sorted({str(claim.activity_id) for claim in changes})[:5])
        checks.append(row)
        if row["status"] != "ok":
            errors.append(row)
    # 反向：变更证据必须被同对象的变更绑定承认（避免证据无人认领）。
    bindings_by_core = {binding.core_index: binding for binding in notes.requirement_bindings}
    for index, claim in enumerate(notes.core_evidence):
        if claim.proof != "baseline":
            continue
        binding = bindings_by_core.get(claim.core_index)
        if binding is None:
            continue
        if binding.change is None:
            continue  # 已在上面报 binding_evidence_mismatch
        if _binding_claim_key(binding) != _change_claim_key(claim):
            row = {"core_index": claim.core_index, "status": "binding_evidence_mismatch",
                   "reason": (_BINDING_GAP_REASONS["binding_evidence_mismatch"]
                              + f"：证据 {claim.activity_id}/{claim.change} 与绑定 "
                                f"{binding.baseline_activity_id}/{binding.change} 不同"),
                   "verified": [], "change": claim.change,
                   "baseline_activity_id": claim.activity_id,
                   "related_activity_id": claim.related_activity_id or None,
                   "declared_activity_ids": [], "current_activity_ids": [],
                   "evidence_claim_indexes": [index]}
            if not any(existing["core_index"] == row["core_index"]
                       and existing["status"] == row["status"] for existing in errors):
                errors.append(row)
                checks.append(row)
    return {"checks": checks, "errors": errors,
            "by_core_index": {row["core_index"]: row for row in checks
                              if row["status"] == "ok"}}


def _date_covers(window, plan_date):
    start = str(window.get("date_start") or "")
    end = str(window.get("date_end") or start)
    return bool(start and end and start <= plan_date <= end)


#: 具体天气现象（用于识别"把待确认天气写成已知事实"）。不包含"天气"这个词本身：
#: "天气以室内为主"这类安排建议是允许的。
_WEATHER_PHENOMENA = re.compile(r"雨|雪|晴|阴天|降温|大风|高温|寒潮|气温|℃|°C")
#: 条件/不确定措辞：出现任一即视为"没有冒充已知"。
_WEATHER_CONDITIONAL = re.compile(
    r"若|如果|如遇|万一|以防|出发前|待确认|待核实|可能|预计|预报|以.{0,8}为准")
#: 时间/温度语境：只有和具体天气现象同句出现，才说明是在描述**当天**的天气。
#: 审核 2026-11-01：缺少这一层会把"雨岔大峡谷"（地名）、"关中秋季多雨"（气候常识）、
#: "晴天适合户外拍照"这类合法文案误拒——而 needs_confirmation 是出行日期的常态。
_WEATHER_TENSE = re.compile(r"当天|今天|今日|明天|明日|那天|当日|气温|最高|最低|℃|°C|度")


def _claims_weather_as_fact(text: str) -> bool:
    """insight/tips 是否把具体天气现象写成了"当天已知"的陈述句。"""
    value = str(text or "")
    if not _WEATHER_PHENOMENA.search(value):
        return False
    if not _WEATHER_TENSE.search(value):
        return False
    return not _WEATHER_CONDITIONAL.search(value)


def record_fact_status(claim, record, day, item):
    """``proof=record`` 的服务端核验：按记录字段取值，不解析模型措辞。

    - 天气：记录是 ``windows[]``（date_start/date_end/summary/information_status）。
      只判"窗口覆盖计划日期 + 有可用摘要"，**先看 information_status**：超预报期
      的 ``needs_confirmation`` 渲染为待确认，不当成已核实事实（新假阳性通道）。
    - 非遗身份：按活动绑定的 heritage_id 在同一记录的 items 里取值
      （name/level/batch/category/region），多字段并列返回。

    返回 ``(status, reason, verified, extra)``；``status == "ok_structured"`` 表示通过。
    """
    tool_name = str((record or {}).get("tool_name") or (record or {}).get("source") or "")
    payload = unwrapped_result(record)
    if claim.basis == "weather":
        if tool_name != "lookup_travel_weather":
            return "wrong_source", "天气主张必须引用本会话真实的天气查询记录", [], {}
        if day is None or not day.plan_date:
            return "plan_date_missing", "活动没有计划日期，无法核验天气窗口", [], {}
        windows = payload.get("windows") if isinstance(payload, dict) else None
        if not isinstance(windows, list) or not windows:
            return "weather_window_missing", "天气记录没有可用窗口", [], {}
        for window in windows:
            if not isinstance(window, dict) or not _date_covers(window, day.plan_date):
                continue
            status = str(window.get("information_status") or "available")
            summary = str(window.get("summary") or "")
            if status == "unavailable" or not summary.strip():
                return ("weather_unavailable",
                        "该日期天气记录不可用（超预报期或能力不可用）", [], {})
            verified = [f"weather:{day.plan_date}:{status}",
                        f"window:{window.get('date_start')}~{window.get('date_end')}"]
            return "ok_structured", "weather_window_covers_plan_date", verified, {
                "field": "weather_window",
                "excerpt": summary[:200],
                "source": "天气记录",
                "information_status": status,
                "needs_confirmation": status == "needs_confirmation",
            }
        return "weather_window_missing", "天气记录没有覆盖该活动日期的窗口", [], {}
    if claim.basis == "heritage_identity":
        if item is None or item.kind != "heritage" or not item.heritage_id:
            return ("heritage_identity_unbound",
                    "该活动不是非遗项目活动（缺少 heritage_id），不能主张项目身份", [], {})
        if tool_name != "query_heritage":
            return "wrong_source", "非遗身份必须引用本会话真实的 query_heritage 记录", [], {}
        items = payload.get("items") if isinstance(payload, dict) else None
        if not isinstance(items, list):
            return "items_missing", "记录没有结构化项目列表", [], {}
        for candidate in items:
            if isinstance(candidate, dict) and candidate.get("heritage_id") == item.heritage_id:
                fields = [f"{key}={candidate[key]}" for key in
                          ("name", "level", "batch", "category", "region")
                          if isinstance(candidate.get(key), str) and candidate[key].strip()]
                return "ok_structured", "heritage_identity_fields", (
                    [f"heritage_identity:{item.heritage_id}"] + fields), {
                    "field": "identity",
                    "excerpt": " · ".join(fields)[:200],
                    "source": "资料库",
                    "heritage_id": item.heritage_id,
                }
        return "wrong_project", "该记录不含此活动的非遗项目", [], {}
    return "record_basis_unsupported", "该主张类型不支持 record 证明", [], {}


def audit_claims(plan, notes: ReportNotes, observations: dict, *, baseline=None,
                 core_count=None, return_fact=None) -> dict:
    """确定性引用审计：对象域、字段、项目身份与结构化证明来源。

    对象域由证明来源决定：``activity_fact``/``quote`` 的对象必须在当前工作稿；
    ``baseline`` 的对象在**上一版**，已删除的活动不得因“当前稿没有”被判失效。
    返回 ``checks``（每条主张一项）、``errors``（不得保存的项）与 ``summary``。
    语义上“原文是否支持具体主张”仍由审阅判断；这里只证明对象存在、原文/
    差异对应，以及哪些主张由哪一类结构化事实证明。
    """
    activities = {item.activity_id: (day, item)
                  for day in plan.days for item in day.items}
    notes_by_activity = {note.activity_id: note for note in notes.activity_notes}
    fact = return_fact if return_fact is not None else plan.return_fact()
    baseline = baseline or {}
    baseline_available = bool(baseline.get("available"))
    baseline_index = _baseline_index(baseline) if baseline_available else {}
    added_ids = {key for key, entry in baseline_index.items()
                 if entry["detected_change"] == "added"}
    checks, errors = [], []
    for index, claim in enumerate(notes.core_evidence):
        day, item = activities.get(claim.activity_id, (None, None))
        check = {"claim_index": index, "core_index": claim.core_index,
                 "claim": claim.claim, "activity_id": claim.activity_id,
                 "proof": claim.proof, "basis": claim.basis,
                 "scope": "plan" if claim.proof == "activity_fact" else
                          ("baseline" if claim.proof == "baseline" else "external"),
                 "record_id": claim.record_id or None, "quote": claim.quote,
                 "change": claim.change, "related_activity_id": claim.related_activity_id or None,
                 "status": "matched", "reason": "", "field": None,
                 "heritage_id": None, "excerpt": "", "source": None,
                 "verified": [], "performance_ok": False,
                 "detected_change": None, "related_title": None,
                 "day_index": day.day_index if day is not None else None,
                 "activity_title": item.title if item is not None else None}

        def fail(status, reason, **extra):
            check.update({"status": status, "reason": reason, **extra})

        if core_count is not None and not 0 <= claim.core_index < core_count:
            fail("core_index_out_of_range", "核心要求索引超出冻结目标")
        elif claim.proof == "baseline":
            if not baseline_available:
                fail("baseline_unavailable",
                     "更新基线不可用（缺失/不属于当前 owner/已被更新），无法证明版本变更")
            else:
                entry = baseline_index.get(claim.activity_id)
                if entry is None:
                    fail("baseline_unproven", "基线差异中没有该活动变更，不能声称本次删改")
                else:
                    detected = entry["detected_change"]
                    check.update({"detected_change": detected,
                                  "day_index": entry["fact"].get("day_index", check["day_index"]),
                                  "activity_title": (entry["fact"].get("title")
                                                     or check["activity_title"]),
                                  "source": "版本差异"})
                    if claim.change == "replaced":
                        related = claim.related_activity_id
                        if not related:
                            fail("related_activity_missing", "替换主张必须给出替换后的活动")
                        elif related not in added_ids:
                            fail("related_activity_unproven",
                                 "替换后的活动没有出现在基线差异的新增项中")
                        elif detected != "removed":
                            fail("change_mismatch",
                                 f"替换要求旧活动在基线中被移除，实际为 {detected}")
                        elif related not in activities:
                            fail("activity_missing", "替换后的活动不在当前工作稿")
                        else:
                            check.update({"related_title": activities[related][1].title,
                                          "verified": [f"baseline.removed:{claim.activity_id}",
                                                       f"baseline.added:{related}"],
                                          "status": "ok_structured",
                                          "reason": "server_baseline_replacement"})
                    elif not _change_matches(claim.change, detected, entry["fields"]):
                        fail("change_mismatch",
                             f"声明 {claim.change}，基线差异显示 {detected}"
                             + (f"（字段 {', '.join(sorted(entry['fields']))}）"
                                if entry["fields"] else ""))
                    elif detected == "removed" and claim.activity_id in activities:
                        # 差异说已删除，当前稿却仍有该活动：声明与工作稿矛盾。
                        fail("change_mismatch",
                             "声明已删除，但该活动仍在当前工作稿里")
                    elif detected != "removed" and claim.activity_id not in activities:
                        fail("activity_missing",
                             "该活动不在当前工作稿，无法证明修改/移动后的对象")
                    else:
                        check.update({
                            "verified": [f"baseline.{detected}:{claim.activity_id}"]
                                        + [f"field:{name}" for name in sorted(entry["fields"])],
                            "status": "ok_structured", "reason": "server_baseline_diff"})
        elif item is None:
            fail("activity_missing", "引用的活动不在当前工作稿")
        elif claim.proof == "activity_fact":
            status, reason, verified = plan_fact_status(claim, day, item, fact)
            if status != "matched":
                fail(status, reason)
            else:
                check.update({"status": "ok_structured", "verified": verified,
                              "source": "行程计划事实",
                              "reason": "structured_plan_fact"})
        elif claim.proof == "record":
            record = observations.get(claim.record_id) if claim.record_id else None
            if record is None:
                fail("record_missing", "引用记录不存在或不属于当前会话")
            else:
                status, reason, verified, extra = record_fact_status(
                    claim, record, day, item)
                if status != "ok_structured":
                    fail(status, reason)
                else:
                    check.update({**extra, "status": "ok_structured",
                                  "verified": verified, "reason": "structured_record_fact"})
        else:
            record = observations.get(claim.record_id) if claim.record_id else None
            if record is None:
                fail("record_missing", "引用记录不存在或不属于当前会话")
            else:
                matched = _match_quote(record, claim.quote, item)
                if matched["status"] != "matched":
                    fail(matched["status"], matched.get("reason", ""),
                         **{key: value for key, value in matched.items()
                            if key not in {"status", "reason"}})
                else:
                    status, reason = external_fact_status(claim, record, claim.quote,
                                                          day, item)
                    check.update({"field": matched.get("field"),
                                  "heritage_id": matched.get("heritage_id"),
                                  "excerpt": matched.get("excerpt", ""),
                                  "source": _source_label(record)})
                    check["performance_ok"] = (claim.basis == "performance"
                                               and status == "matched")
                    if status != "matched":
                        fail(status, reason)
                    else:
                        check["verified"] = [f"quote_field:{matched.get('field')}"]
        checks.append(check)
        if check["status"] not in {"matched", "ok_structured"}:
            errors.append(check)

    # 非遗说明的"可核对依据"：逐字 quote 或服务端身份核验（record）都算。
    quoted_activities = {check["activity_id"] for check in checks
                         if (check["status"] == "matched" and check["proof"] == "quote")
                         or (check["status"] == "ok_structured"
                             and check["proof"] == "record"
                             and check["basis"] == "heritage_identity")}
    without_evidence = []
    for day in plan.days:
        for item in day.items:
            note = notes_by_activity.get(item.activity_id)
            if (item.kind == "heritage" and note is not None
                    and note.insight.strip() and item.activity_id not in quoted_activities):
                without_evidence.append(item.activity_id)
    summary = {
        "total": len(checks),
        "quote": sum(1 for check in checks if check["proof"] == "quote"),
        "structured": sum(1 for check in checks if check["proof"] != "quote"),
        "plan_facts": sum(1 for check in checks if check["proof"] == "activity_fact"),
        "changes": sum(1 for check in checks if check["proof"] == "baseline"),
        "external_facts": sum(1 for check in checks if check["proof"] == "quote"),
        "matched": sum(1 for check in checks if check["status"] == "matched"),
        "ok_structured": sum(1 for check in checks if check["status"] == "ok_structured"),
        "errors": len(errors),
        "error_statuses": sorted({check["status"] for check in errors}),
        "heritage_notes_without_evidence": without_evidence,
    }
    return {"checks": checks, "errors": errors, "summary": summary}


def audit_update_preservation(baseline_notes, notes: ReportNotes, plan, diff, *,
                              is_update=False):
    """更新时的内容保留规则：默认继承，受影响才失效，删除必须说明理由。

    ``preservation`` 为 ``not_update``（首次生成）/``unavailable``（上一版没有
    可核对的表达或基线不可用）/``enforced``。``errors`` 由 compose 拒绝保存；
    ``retired`` 带上模型给出的理由，交给审阅判断是否成立。
    """
    if not is_update:
        return {"preservation": "not_update", "preserved": [], "preserved_evidence": [],
                "retired": [], "errors": []}
    if diff is None or baseline_notes is None:
        # 无法核对上一版内容时如实标注，不假装“未变内容已保留”。
        return {"preservation": "unavailable", "preserved": [], "preserved_evidence": [],
                "retired": [], "errors": []}
    diff = diff.get("diff") if isinstance(diff, dict) and "diff" in diff else (diff or {})
    current = {item.activity_id: (day, item)
               for day in plan.days for item in day.items}
    current_notes = {note.activity_id: note for note in notes.activity_notes}
    retired = {(item.activity_id, item.field): item for item in notes.retired}
    removed = {row.get("activity_id") for row in diff.get("removed") or ()
               if isinstance(row, dict)}
    added = {row.get("activity_id") for row in diff.get("added") or ()
             if isinstance(row, dict)}
    changed_fields = {}
    for row in diff.get("changed") or ():
        if isinstance(row, dict):
            changed_fields.setdefault(row.get("activity_id"), set()).add(row.get("field"))
    # 身份/类型变了，旧说明的对象已经不同（如 heritage → rest），不能沿用。
    identity_changed = {key for key, fields in changed_fields.items()
                        if fields & {"kind", "heritage_id"}}
    affected = removed | added | set(changed_fields)
    # 证据保留统计按**通道**算：text(quote) 与结构化 record（天气/身份）
    # 都算"这条活动有可核对依据"。只认 proof=="quote" 会让改用 record
    # 通道的更新报告被误判 unchanged_evidence_dropped（对抗审核 P0-2）。
    def _evidence_key(item):
        if item.proof == "quote":
            return ("quote", item.record_id)
        if item.proof == "record":
            return ("record", item.record_id, item.basis)
        return None

    baseline_quotes, new_quotes = {}, {}
    for check in baseline_notes.core_evidence:
        if _evidence_key(check) is not None:
            baseline_quotes.setdefault(check.activity_id, 0)
            baseline_quotes[check.activity_id] += 1
    for claim in notes.core_evidence:
        if _evidence_key(claim) is not None:
            new_quotes[claim.activity_id] = new_quotes.get(claim.activity_id, 0) + 1

    def locate(activity_id):
        day, item = current.get(activity_id, (None, None))
        return {"day_index": day.day_index if day is not None else None,
                "activity_title": item.title if item is not None else None}

    errors, preserved, preserved_evidence, retired_rows = [], [], [], []
    for old in baseline_notes.activity_notes:
        activity_id = old.activity_id
        if activity_id in removed or activity_id not in current:
            continue  # 活动已删除：说明随对象消失，不需要理由
        new_note = current_notes.get(activity_id)
        for field in ("insight", "tips"):
            before = getattr(old, field).strip()
            if not before:
                continue
            after = getattr(new_note, field).strip() if new_note is not None else ""
            key = (activity_id, field)
            if activity_id in identity_changed:
                if after == before:
                    errors.append({"status": "stale_content_inherited",
                                   "activity_id": activity_id, "field": field,
                                   "before": before[:160],
                                   "reason": "活动类型/非遗身份已变化，旧说明不能机械继承",
                                   "reason_hint": "按新活动重写该说明；不再适用就删掉并说明",
                                   **locate(activity_id)})
                continue
            if activity_id in affected:
                continue  # 受影响：允许重新生成或失效
            if after:
                preserved.append({"activity_id": activity_id, "field": field,
                                  **locate(activity_id)})
                continue
            entry = retired.get(key)
            if entry is None:
                errors.append({"status": "unchanged_content_dropped",
                               "activity_id": activity_id, "field": field,
                               "before": before[:160],
                               "reason": "未受影响的上一版说明被删除且没有说明理由",
                               "reason_hint": ("保留该说明；确实不再适用时在 retired 写明理由"
                                               "（activity_id/field/reason）"),
                               **locate(activity_id)})
            else:
                retired_rows.append({"activity_id": activity_id, "field": field,
                                     "reason": entry.reason, **locate(activity_id)})
        if activity_id in identity_changed or activity_id in affected:
            continue
        if baseline_quotes.get(activity_id) and not new_quotes.get(activity_id):
            entry = retired.get((activity_id, "evidence"))
            row = {"activity_id": activity_id, "field": "evidence",
                   "reason": "未受影响活动的原文依据被删除",
                   **locate(activity_id)}
            if entry is None:
                errors.append({"status": "unchanged_evidence_dropped",
                               **row, "before_quotes": _baseline_quotes(
                                   baseline_notes, activity_id),
                               "reason_hint": "逐字沿用上一版该活动的 quote（原文见 before_quotes）；"
                                              "确实失效时在 retired 写明理由"})
            else:
                retired_rows.append({**row, "reason": entry.reason})
        elif new_quotes.get(activity_id):
            preserved_evidence.append(activity_id)
    baseline_note_ids = {note.activity_id for note in baseline_notes.activity_notes}
    removed_ids = {row.get("activity_id") for row in diff.get("removed") or ()
                   if isinstance(row, dict)}
    for entry in notes.retired:
        if entry.activity_id not in current:
            # 本次更新真正删除的活动：其说明随对象消失，声明停用是合法的显式
            # 说明（真实更新正是这样写，旧规则把它当成「未知活动」并拒绝了）。
            if entry.activity_id in removed_ids and entry.activity_id in baseline_note_ids:
                retired_rows.append({"activity_id": entry.activity_id,
                                     "field": entry.field, "reason": entry.reason,
                                     "removed_with_activity": True})
                continue
            errors.append({"status": "retired_unknown_activity",
                           "activity_id": entry.activity_id, "field": entry.field,
                           "reason": "retired 引用了当前工作稿不存在、也不是本次删除的上一版活动",
                           "reason_hint": "只为当前活动，或本次真正删除的上一版活动声明停用"})
            continue
        note = current_notes.get(entry.activity_id)
        if note is not None and getattr(note, entry.field, "").strip():
            errors.append({"status": "retired_not_dropped",
                           "activity_id": entry.activity_id, "field": entry.field,
                           "reason": "retired 声明的内容仍然存在",
                           "reason_hint": "删掉该内容，或撤销对应 retired 条目",
                           **locate(entry.activity_id)})
    return {"preservation": "enforced", "preserved": preserved,
            "preserved_evidence": sorted(set(preserved_evidence)),
            "retired": retired_rows, "errors": errors}


def _evidence_next_step(status):
    """证据失败的可执行下一步：计划事实类指回工作稿，引用类才讲 quote。

    真机 2026-11-01：返程未闭环时报错仍让模型"补 quote"，方向错误，模型
    重绑定两次后放弃。计划事实缺失只能靠 edit_working_draft 修。
    """
    if status in {"plan_fact_missing", "plan_fact_mismatch"}:
        return ("计划事实不成立：先按当前工作稿核对日期/时刻/交通/返程。返程未闭环时在第 N 天"
                "补一条 origin=最后一站、destination=出发地的交通活动；交通时长不足时按实测"
                "（返回 details 里的 measured_minutes）延长 duration_minutes；改完重新提交工作稿"
                "并传最新 expected_revision_id 重绑定来源。计划事实不需要 quote。")
    if status in {"record_missing", "record_fact_unsupported", "wrong_source",
                  "weather_window_missing", "weather_unavailable",
                  "heritage_identity_unbound", "wrong_project"}:
        return ("结构化事实不成立：核对 record_id 是否来自本会话真实查询、是否覆盖该活动"
                "（天气要覆盖活动日期；非遗身份要同一 heritage_id）。库外体验改用 poi，"
                "不要标 heritage；没有可用记录时删除该主张。")
    return ("逐条核对 core_evidence：quote 必须逐字来自 record_id 的真实返回且属于同一项目/活动；"
            "需要全文时用 read_thread_research(record_ids=['单条记录'], view=\"fields\")。"
            "无法取得原文时删除无依据细节；计划事实用 proof=activity_fact+basis=plan_*，"
            "版本变更用 proof=baseline+change=*，自由文本外部事实（开放/演出/票价/知识）必须有 quote。")


def build_report_document(revision, notes: ReportNotes, *, observations: dict, today: date,
                          return_fact=None, claim_audit=None, core_count=None,
                          preservation=None, baseline=None, baseline_notes=None) -> dict:
    plan = ActivityPlan.from_payload(revision.payload)
    if not any(day.items for day in plan.days):
        raise ReportContentConflict("尚无有效行程，不能生成报告", field="days.items",
            next_step="先按规划技能形成工作稿，再重绑定报告来源。", draft_issue=True)
    known = {item.activity_id for day in plan.days for item in day.items}
    note_map = {item.activity_id: item for item in notes.activity_notes}
    if len(note_map) != len(notes.activity_notes) or not set(note_map) <= known:
        raise ReportContentConflict("报告解释引用了不存在或重复的活动", field="activity_notes.activity_id",
            next_step="从 read_working_draft 的当前活动取 activity_id，每个活动最多一条解释。")
    for index, note in enumerate(notes.activity_notes):
        for field in ("insight", "tips"):
            if re.search(r"\d{1,2}[:：]\d{2}", getattr(note, field)):
                raise ReportContentConflict("具体时刻只能由统一活动事实渲染",
                    field=f"activity_notes.{index}.{field}", activity_id=note.activity_id,
                    next_step="解释只保留看点和建议；具体时刻由活动字段承载，不要写进 insight/tips。")
    audit = claim_audit if claim_audit is not None else audit_claims(
        plan, notes, observations, core_count=core_count)
    if audit["errors"]:
        first = audit["errors"][0]
        error = ReportContentConflict(
            f"报告证据引用不成立（{first['status']}）：{first.get('reason') or '引用与主张不匹配'}",
            field="core_evidence", activity_id=first.get("activity_id"),
            record_id=first.get("record_id"),
            next_step=_evidence_next_step(first["status"]))
        error.details.update(evidence_status=first["status"],
                             claim_index=first["claim_index"],
                             activity_index=first.get("activity_title"),
                             detected_change=first.get("detected_change"),
                             # project_unbound/wrong_project 的自修需要"可用清单"：
                             # 把同记录里的其他项目 id 透传给模型，一次改对
                             # （真机 S02：project_unbound 重试 5 次全引错项目）。
                             available_heritage_ids=first.get("available_heritage_ids"),
                             matched_heritage_id=first.get("matched_heritage_id"),
                             verified=list(first.get("verified") or ())[:8],
                             available_fields=first.get("available_fields"),
                             # 原文命中了同一次查询里的另一个项目：说清它属于谁。
                             matched_item_name=first.get("item_name"),
                             previous_quote=_previous_quote(baseline_notes,
                                                            first.get("activity_id")))
        raise error
    bound_indices = [binding.core_index for binding in notes.requirement_bindings]
    binding_audit = audit_requirement_bindings(plan, notes, baseline, claim_audit=claim_audit)
    if (len(set(bound_indices)) != len(bound_indices)
            or binding_audit["errors"]):
        first = (binding_audit["errors"][0] if binding_audit["errors"]
                 else {"status": "requirement_binding_duplicate",
                       "reason": "同一核心要求只能有一条绑定", "core_index": None})
        status = first.get("status")
        next_step = ("删除/替换类要求用 change=removed|replaced + baseline_activity_id 指向上一版对象；"
                     "新增用 change=added + activity_ids 指向新增的当前活动；"
                     "修改/移动用 change=modified|moved + 同一活动 ID。删除活动不需要出现在当前稿，"
                     "也不能用仍存在的其他活动顶替；同一对象还要有一条同 core_index 的 proof=baseline 证据。")
        if status == "binding_current_missing":
            next_step = "从 read_working_draft 的当前活动取 activity_id，每项要求绑定真实且不重复的活动。"
        error = ReportContentConflict(
            f"报告核心要求绑定不成立（{status}）：{first.get('reason') or '绑定与要求不符'}",
            field="requirement_bindings",
            activity_id=(first.get("baseline_activity_id")
                         or next(iter(first.get("conflicting_activity_ids") or ()), None)
                         or first.get("related_activity_id")),
            next_step=next_step)
        error.details.update(evidence_status=status,
                             core_index=first.get("core_index"),
                             binding=first,
                             next_step=next_step)
        raise error
    # 2026-11-01 v3：非遗身份不再要求模型提交 quote——活动绑定 heritage_id +
    # observation_ids 已由工作稿校验，报告直接按记录字段渲染身份（见下方
    # 服务端证据行）。旧硬门要求每个 insight 配 quote，是 quote_unmatched 的
    # 主要来源，已移除；知识性长文仍按 quote 通道校验。
    if preservation and preservation.get("errors"):
        first = preservation["errors"][0]
        lost = [row for row in preservation["errors"]
                if row["status"] in {"unchanged_content_dropped", "unchanged_evidence_dropped"}]
        message = (f"本次更新没有保留未受影响的内容（{first['status']}）："
                   f"{first.get('activity_title') or first.get('activity_id')}"
                   + (f" 丢失 {len(lost)} 处说明/依据" if lost else ""))
        error = ReportContentConflict(message, field="activity_notes",
            activity_id=first.get("activity_id"),
            next_step=(first.get("reason_hint")
                       or "保留未变活动的说明与引用，或在 retired 里逐条写明停用理由"))
        error.details.update({
            "evidence_status": first["status"],
            "activity_index": first.get("activity_title"),
            "day_index": first.get("day_index"),
            "lost": [{key: row.get(key) for key in
                      ("activity_id", "activity_title", "day_index", "field",
                       "before", "reason_hint")} for row in (lost or [first])[:6]],
            "preservation": preservation.get("preservation"),
            "lost_quotes": [quote for row in (lost or [first])
                            for quote in (row.get("before_quotes") or ())],
            "next_step": first.get("reason_hint")
                         or "保留未变活动的说明与引用，或在 retired 里逐条写明停用理由"})
        raise error
    evidence = [{
        "index": check["claim_index"],
        "claim": check["claim"],
        "activity_id": check["activity_id"],
        "activity_title": check.get("activity_title"),
        "day_index": check.get("day_index"),
        "proof": check["proof"],
        "basis": check["basis"],
        "scope": check.get("scope"),
        "status": check["status"],
        "record_id": check["record_id"],
        "source": check["source"],
        "field": check["field"],
        "heritage_id": check["heritage_id"],
        "quote": (check["quote"][:300] if check["proof"] == "quote" else ""),
        "excerpt": (check["excerpt"] or "")[:400],
        "verified": list(check.get("verified") or ())[:8],
        "change": check.get("change"),
        "detected_change": check.get("detected_change"),
        "related_activity_id": check.get("related_activity_id"),
        "related_title": check.get("related_title"),
        # 结构化记录的时效状态（天气窗口是否超预报期）；下游用它判断文案
        # 能不能把该事实写成陈述句。
        "information_status": check.get("information_status"),
        "needs_confirmation": bool(check.get("needs_confirmation")),
    } for check in audit["checks"]]
    # ── 服务端结构化证据（2026-11-01 v3）──────────────────────────────
    # 身份与天气不经过模型：按活动绑定记录取值，进入审阅与持久化（用户正文不渲染）。
    # 模型提交的同类 record 断言优先（去重），保证同一活动只有一行。
    claimed = {(row["activity_id"], row["basis"]) for row in evidence
               if row.get("proof") == "record"}
    for day in plan.days:
        for item in day.items:
            for record_id in item.observation_ids:
                record = observations.get(record_id)
                if record is None:
                    continue
                tool = str(record.get("tool_name") or "")
                payload = unwrapped_result(record)
                if (tool == "query_heritage" and item.kind == "heritage"
                        and item.heritage_id
                        and (item.activity_id, "heritage_identity") not in claimed):
                    items = payload.get("items") if isinstance(payload, dict) else None
                    match = next((value for value in items or ()
                                  if isinstance(value, dict)
                                  and value.get("heritage_id") == item.heritage_id), None)
                    if match is None:
                        continue
                    fields = [f"{key}={match[key]}" for key in
                              ("name", "level", "batch", "category", "region")
                              if isinstance(match.get(key), str) and match[key].strip()]
                    evidence.append({
                        "index": None, "claim": item.title, "activity_id": item.activity_id,
                        "activity_title": item.title, "day_index": day.day_index,
                        "proof": "record", "basis": "heritage_identity",
                        "scope": "external", "status": "ok_structured",
                        "record_id": record_id, "source": "资料库", "field": "identity",
                        "heritage_id": item.heritage_id, "quote": "",
                        "excerpt": " · ".join(fields)[:400],
                        "verified": [f"heritage_identity:{item.heritage_id}"],
                        "change": None, "detected_change": None,
                        "related_activity_id": None, "related_title": None})
                    claimed.add((item.activity_id, "heritage_identity"))
                if (tool == "lookup_travel_weather"
                        and day.plan_date
                        and (day.day_index, "weather") not in claimed):
                    windows = payload.get("windows") if isinstance(payload, dict) else None
                    window = next((value for value in windows or ()
                                   if isinstance(value, dict)
                                   and _date_covers(value, day.plan_date)), None)
                    if window is None:
                        continue
                    status = str(window.get("information_status") or "available")
                    summary = str(window.get("summary") or "")
                    if status == "unavailable" or not summary.strip():
                        continue
                    evidence.append({
                        "index": None, "claim": f"{day.plan_date} 天气", "activity_id": None,
                        "activity_title": None, "day_index": day.day_index,
                        "proof": "record", "basis": "weather",
                        "scope": "external", "status": "ok_structured",
                        "record_id": record_id, "source": "天气记录",
                        "field": "weather_window", "heritage_id": None, "quote": "",
                        "excerpt": summary[:400],
                        "verified": [f"weather:{day.plan_date}:{status}"],
                        "change": None, "detected_change": None,
                        "related_activity_id": None, "related_title": None,
                        "information_status": status,
                        "needs_confirmation": status == "needs_confirmation"})
                    claimed.add((day.day_index, "weather"))
                    break
    # 超出可靠预报期的天气（needs_confirmation）只能在文案里写成条件句。
    # 真机 2026-11-01：模型把"当天有毛毛雨"写进 tips，用户会据此带伞/改行程，
    # 而系统侧明确标注该日期还未核实 —— 属于"把待确认事实写成已知"。
    uncertain_weather_days = {
        row["day_index"] for row in evidence
        if row.get("basis") == "weather" and row.get("needs_confirmation")}
    days = []
    used_observations = set()
    for day in plan.days:
        items = []
        previous_end = None
        for item in day.items:
            note = note_map.get(item.activity_id)
            if note and day.day_index in uncertain_weather_days:
                for field_name, text in (("insight", note.insight),
                                         ("tips", note.tips)):
                    if _claims_weather_as_fact(text):
                        raise ReportContentConflict(
                            f"第 {day.day_index} 天天气超出可靠预报期，不能写成已知事实",
                            field=field_name, activity_id=item.activity_id,
                            next_step=("改成条件句（如「若遇雨改室内」）或「出发前再确认天气」；"
                                       "不要把具体天气现象写成陈述句。"))
            facts = dict(activity_id=item.activity_id, kind=item.kind, title=item.title,
                         start_time=item.start_time, end_time=item.end_time,
                         planned_minutes=item.duration_minutes,
                         place=item.place.model_dump() if item.place else None,
                         origin=item.origin.model_dump() if item.origin else None,
                         destination=item.destination.model_dump() if item.destination else None,
                         mode=item.mode, route=None,
                         insight=note.insight if note else "", tips=note.tips if note else "")
            end = item.end_minute
            if item.route_record_id:
                record = observations.get(item.route_record_id)
                if record is None or record.get("tool_name") != "lookup_travel_route":
                    raise ReportContentConflict("报告缺少绑定路线观察", field="route_record_id",
                        activity_id=item.activity_id, record_id=item.route_record_id,
                        next_step="用 read_thread_research 核对本会话真实路线记录，再修正活动绑定。",
                        draft_issue=True)
                query = record["query"]
                # 与工作稿侧同一个语义判定（行政区前缀/别名/分支守卫）：逐字相等
                # 会让"编辑能通过的合法工作稿，报告永远发不出去"（真机 2026-11-01）。
                if (not same_route_place(query.get("origin"), item.origin.name)
                        or not same_route_place(query.get("destination"),
                                                item.destination.name)):
                    raise ReportContentConflict("路线观察与活动两端不一致", field="route_record_id",
                        activity_id=item.activity_id, record_id=item.route_record_id,
                        next_step="核对当前起终点的真实路线与活动绑定。", draft_issue=True)
                data = record["result"].get("result", {})
                distance, measured = data.get("distance_km"), data.get("duration_minutes")
                for value in (distance, measured):
                    if value is not None and (isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value < 0):
                        raise ReportContentConflict("路线测量结构不合法", field="route_record_id",
                            activity_id=item.activity_id, record_id=item.route_record_id,
                            next_step="该路线观察没有有效测量；不把异常数值作为交通依据。",
                            draft_issue=True)
                if measured is not None and item.duration_minutes is not None and measured > item.duration_minutes:
                    raise ReportContentConflict(
                        f"计划交通时长 {item.duration_minutes} 分钟小于已绑定实测 "
                        f"{int(math.ceil(measured))} 分钟", field="duration_minutes",
                        activity_id=item.activity_id, record_id=item.route_record_id,
                        next_step=(f"该交通 duration_minutes 需 ≥{int(math.ceil(measured))} 分钟，"
                                   "并顺延后续活动。"),
                        draft_issue=True)
                if item.start_minute is not None and measured is not None and item.duration_minutes is None:
                    end = item.start_minute + math.ceil(measured)
                    if end > 1440:
                        raise ReportContentConflict("路线估算跨过午夜，需要拆分活动", field="start_time",
                            activity_id=item.activity_id, record_id=item.route_record_id,
                            next_step="跨日交通需要拆成对应日期的活动。", draft_issue=True)
                    facts["end_time"] = f"{int(end) // 60:02d}:{int(end) % 60:02d}"
                facts["route"] = dict(record_id=item.route_record_id, distance_km=distance,
                                      measured_minutes=measured, queried_at=record["queried_at"],
                                      information_status=data.get("information_status", "estimated"))
            if item.start_minute is not None and previous_end is not None and item.start_minute < previous_end:
                raise ReportContentConflict("路线观察对应的到达时间与下一活动重叠", field="start_time",
                    activity_id=item.activity_id,
                    next_step="该活动及后续活动需要预留实际交通时间。", draft_issue=True)
            if end is not None:
                previous_end = end
            used_observations.update(item.observation_ids)
            items.append(facts)
        days.append(dict(day_index=day.day_index, date=day.plan_date, theme=day.theme, items=items))
    departure = date.fromisoformat(plan.departure_date) if plan.departure_date else None
    checklist = []
    for item in notes.checklist:
        due = departure - timedelta(days=item.days_before) if departure else None
        checklist.append(dict(action=item.action, channel=item.channel,
                              due_date=max(today, due).isoformat() if due else None,
                              timing="现在/出发前" if due is None or due <= today else due.isoformat()))
    fact = return_fact if return_fact is not None else plan.return_fact()
    update = None
    if preservation:
        update = {"preservation": preservation.get("preservation"),
                  "preserved": list(preservation.get("preserved") or ())[:40],
                  "preserved_evidence": list(preservation.get("preserved_evidence") or ())[:40],
                  "retired": list(preservation.get("retired") or ())[:20]}
    return dict(schema_version=1, source_revision_id=revision.revision_id,
                title=notes.title, overview=notes.overview, days=days,
                checklist=checklist, return_day=fact.day_index,
                return_fact=fact.to_payload(), evidence=evidence,
                evidence_summary=audit["summary"], update=update,
                # 成品诊断与审阅材料共用同一份绑定对象域（删除类指向上一版对象）。
                requirement_bindings=[{key: row.get(key) for key in (
                    "core_index", "change", "baseline_activity_id",
                    "related_activity_id", "current_activity_ids", "status", "verified")}
                    for row in binding_audit["checks"]],
                findings=[x.model_dump() for x in plan.findings(fact)],
                observation_ids=sorted(used_observations), positions=list(plan.position_chain()))
