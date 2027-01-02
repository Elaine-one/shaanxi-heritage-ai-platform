# -*- coding: utf-8 -*-
"""模型侧交互工具：``ask_user``、``update_draft`` 与 ``start_planning``。

职责与边界：
- ``ask_user``：**只提供描述符**——模型请求澄清的唯一入口。transport 层
  （``runtime/model_provider`` 的 ``ASK_USER_TOOL_NAME`` 拦截）把该
  调用转成结构化 interaction 并挂起 Run，**永不进入 tool_step**；executor
  中不注册实现，参数非法的调用会得到「工具不存在」结果由模型自我纠正。
- ``update_draft``：模型把对话中捕获的规划意图以**结构化命题**
  （``fields = {字段: {value, quote, kind?}}``）写入草稿。服务端按
  ``domain.planning_draft.propositions`` 验证面逐字段校验（quote 逐字
  命中、受控值域、时间字段日历重算、紧邻否定守卫），通过后经
  ``TravelPlanningCoordinator.apply_updates`` 落库（不复制第二套规则）；
  验证失败的字段不写任何来源，回执带 reason/server_value 供模型自纠；
  ``withdraw``/``defer`` 承载用户显式撤销与暂置。已通过命题验证的
  ``special_requests`` 用户需求按既有 profile 策略写入长期记忆（仅当
  模型标明稳定偏好且引用经核验的同字段 Ask 原话）；模型推断、
  暂置/撤销与自由消息不写入。owner 边界经
  ``planning_store.get(draft_id, actor)`` 强制（模型伪造 draft_id 一律
  403/404 语义失败）；版本乐观并发与状态派生规则原样保留。
- ``draft_id`` 由模型从规划引导文本（``render_planning_guidance``）中
  读取——引导文本只含当前 Thread 的草稿，越权尝试在 owner 校验时拒绝。
- ``start_planning``：模型在用户明确表达出行意愿时自发起建草稿（也支持
  用户从页面入口创建）。复用 PATCH 同一 ``create_draft`` 领域
  函数与幂等 ``create_or_get``（每 Thread 至多一份）；HTTP 认证后产生的
  公开收藏快照经执行器注入，不传递 Request、Cookie 或连接对象。

无全局状态；``update_draft`` 与 ``start_planning`` 的存储依赖经
``store_resolver`` 惰性解析（组合根构建 persistence 之后填充，工具调用
时才取值）。线程归属与收藏快照由执行器从当前 Run 注入，模型不能覆盖。
"""

from __future__ import annotations

import logging
from datetime import date
from typing import Any, Callable, Mapping

from Agent.core.contracts import ErrorCode, ToolDescriptor, new_draft_id
from Agent.core.contracts.tool_names import START_PLANNING_TOOL, UPDATE_DRAFT_TOOL
from Agent.core.contracts.clock import beijing_today
from Agent.domain.planning_draft import propositions
from Agent.domain.planning_draft.explicit_input import (
    evidence_quotes,
    normalize_user_evidence,
)
from Agent.domain.planning_draft.requirements_impact import (
    SOFT_REQUIREMENT_FIELDS,
    requirement_changes,
)
from Agent.domain.planning_draft.planning import (
    FIELD_CHOICE_OPTIONS,
    FIELD_LABELS,
    FIELD_INPUT_VALUES,
    FIELD_SOURCE_BASES,
    INTEREST_LABELS,
    PlanningRequirements,
    default_plan_date,
    planning_missing_labels,
    FieldSpecError,
    TravelPlanningCoordinator,
    compute_readiness,
    rebuild_preference_snapshot,
)
from Agent.domain.planning_draft.time_calc import TIME_KINDS
from Agent.core.contracts import HarnessRuntimeError
from Agent.personalization.profile_memory import put_profile_fact
from Agent.prompts.fragments import HERITAGE_INTERESTS_GUIDANCE, PROPOSITION_DISCIPLINE
from Agent.runtime.model_provider import ASK_USER_TOOL_NAME
from Agent.runtime.tooling.tools import AsyncTool
from Agent.tools.planning_context import execution_favorites

_LOGGER = logging.getLogger(__name__)


def _normalize_numeric_fields(fields):
    """模型工具层机械归一：数字字段接受精确数字串/单位后缀/单个中文数字。

    仅模型工具路径使用（API PATCH 保持严格 422 契约）；规则与
    ``resolve_field_answer`` 同源（声明后缀剥离，不猜测区间）。
    就地修改并返回 fields（入参可能是 frozen mappingproxy——复制后处理）。
    """
    fields = dict(fields)
    from Agent.domain.planning_draft.planning import _INT_UNIT_SUFFIXES
    cn = {"一": 1, "两": 2, "二": 2, "三": 3, "四": 4, "五": 5,
          "六": 6, "七": 7, "八": 8, "九": 9}
    for key, value in fields.items():
        suffixes = _INT_UNIT_SUFFIXES.get(key)
        if not suffixes:
            continue
        # JSON 数字归一：模型/网关常把整数发成 float（2.0）；JSON Schema
        # 视 2.0 为 integer，pydantic strict 拒绝——工具层归一为 int。
        if isinstance(value, float) and value.is_integer():
            fields[key] = int(value)
            continue
        if isinstance(value, str):
            digits = value.strip()
            for suffix in suffixes:
                if digits.endswith(suffix):
                    digits = digits[: -len(suffix)].strip()
                    break
            # isdecimal 而非 isdigit：上标数字（²）isdigit 为真但 int() 会抛。
            if digits.isdecimal():
                fields[key] = int(digits)
            elif digits in cn:
                fields[key] = cn[digits]
    return fields


def _normalize_proposition_values(fields: Mapping[str, Any]) -> Mapping[str, Any]:
    """对命题对象的 ``value`` 做同一套机械归一（数字字段单位/进制）。

    单位剥离只发生在工具层（propositions/time_calc 不猜单位）；quote
    与 kind 原样保留，交验证面按原话校验。
    """
    if not isinstance(fields, Mapping):
        return fields
    normalized: dict[str, Any] = {}
    for field, prop in fields.items():
        if isinstance(prop, Mapping) and "value" in prop:
            prop = dict(prop)
            prop["value"] = _normalize_numeric_fields(
                {field: prop["value"]}).get(field, prop["value"])
        normalized[str(field)] = prop
    return normalized


def _normalize_assumption_values(assumptions: Mapping[str, Any] | None) -> Mapping[str, Any] | None:
    """assumptions 项的 ``value`` 做同一套机械归一（与 fields 同尺）。"""
    if not isinstance(assumptions, Mapping):
        return assumptions
    normalized: dict[str, Any] = {}
    for field, declared in assumptions.items():
        if isinstance(declared, Mapping) and "value" in declared:
            declared = dict(declared)
            declared["value"] = _normalize_numeric_fields(
                {field: declared["value"]}).get(field, declared["value"])
        normalized[str(field)] = declared
    return normalized


def _execution_user_evidence(execution_context) -> list[dict[str, Any]]:
    """本轮用户证据记录（初始请求 + 历次 Ask 答案，按时间序）。

    生产执行上下文由门面注入结构化 ``_user_evidence``（Ask 记录带
    question_id/field/prompt/answer，题干只作上下文）；直接工具调用/受控
    测试可用 ``_original_user_input`` / ``_user_input`` 提供原话文本，
    按同一解析器归一为记录并按出现顺序去重。
    """
    if not isinstance(execution_context, Mapping):
        return []
    structured = execution_context.get("_user_evidence")
    if isinstance(structured, (list, tuple)) and structured:
        records = normalize_user_evidence(structured)
        if records:
            return records
    seen: set[str] = set()
    records: list[dict[str, Any]] = []
    for key in ("_original_user_input", "_user_input"):
        value = execution_context.get(key)
        values = value if isinstance(value, (list, tuple)) else (value,)
        for item in values:
            if not isinstance(item, str):
                continue
            text = item.strip()
            if not text or text in seen:
                continue
            seen.add(text)
            records.extend(normalize_user_evidence(text))
    return records


def _execution_today(execution_context) -> date:
    """基准日期：执行上下文可注入 ``_today``（受控调用/测试）；生产缺省今天。"""
    if isinstance(execution_context, Mapping):
        raw = execution_context.get("_today")
        if isinstance(raw, str) and raw.strip():
            try:
                return date.fromisoformat(raw.strip())
            except ValueError:
                pass
        if isinstance(raw, date):
            return raw
    return beijing_today()


async def _record_verified_ask_preference_memory(
    user_memory_resolver: Any, *, fields: Mapping[str, Any],
    proposal: propositions.ProposalResult, actor_user_id: str, thread_id: str,
) -> None:
    """仅保存选中证据中有明确长期属性、且已核实写入的原话片段。"""
    field = "special_requests"
    record = proposal.evidence.get(field)
    if (not record or record.get("kind") != "ask_answer"
            or record.get("field") != field or not record.get("interaction_id")
            or not record.get("answered_at") or user_memory_resolver is None):
        return
    claim = fields[field]
    if claim.get("remember") is not True or "confirm_version" in claim:
        return
    quote = str(claim["quote"]).strip()
    # 正文必须就是本次通过校验的有界字段值，不能把整段回答或模型改述带入记忆。
    if quote != claim["value"] or quote not in record["answer"]:
        return
    try:
        memory = user_memory_resolver() if callable(user_memory_resolver) else user_memory_resolver
        await put_profile_fact(
            memory, user_id=actor_user_id, field=field, label=FIELD_LABELS[field],
            display=quote, thread_id=thread_id,
            source_interaction_id=record["interaction_id"],
            answered_at=record["answered_at"],
        )
    except Exception as exc:  # 记忆依赖不可用不回滚已经提交的需求
        _LOGGER.warning("偏好记忆不可用：%s", type(exc).__name__)


def _prepare_field_updates(fields: Mapping[str, Any],
                           assumptions: Mapping[str, Any] | None,
                           withdraw: Mapping[str, Any] | None,
                           defer: Mapping[str, Any] | None,
                           execution_context, current
                           ) -> "propositions.ProposalResult":
    """fields 命题 + withdraw/defer + assumptions → 服务端验证结果。

    唯一证据源 = 用户原话（初始消息 + 历次 Ask 答案；题干不进入），
    由 ``explicit_input.evidence_quotes`` 归一为文本序列 + 字段绑定元数据
    后交 ``propositions.validate_field_updates``（Ask 答案仅支持同字段
    命题，自由消息不限字段——同字段作用域校验）：

    - fields 命题：quote 逐字命中 → ``user_input``；时间字段按原话日历
      重算权威校验（value_mismatch 附 server_value 供自纠）；非时间字段
      只验受控值域与专名证据，字段语义映射由模型负责；
    - 紧邻闭合否定标记的引用被守卫拦截（``negated_claim``，撤销走 withdraw）；
    - withdraw/defer：核对原话、字段绑定及预期旧值后返回，由调用方分别落
      ``with_field_cleared`` / ``with_deferred``；
    - assumptions（``{value, basis?}``）：模型显式推断 → ``inferred``；
      同批 fields/withdraw/defer 占用拒绝（``conflicting_claim``），
      用户既有明确值冲突拒绝，deferred 字段拒绝；
    - 验证失败的字段不写任何 source（不静默降级）；没有用户原话时同理
      fail-closed（命题按 quote_not_found 拒绝，推断请显式用 assumptions）。

    日历优先使用用户回答时的日期与需求快照。无快照时使用当前草稿参照。
    """
    requirements = getattr(current, "requirements", None)
    fresh = not isinstance(requirements, PlanningRequirements)
    if fresh:
        requirements = PlanningRequirements()
    today = _execution_today(execution_context)
    anchor = {
        "plan_date": requirements.value_of("plan_date"),
        "travel_days": requirements.value_of("travel_days"),
    }
    if fresh:
        # 尚无既有草稿（start_planning 新建路径）时，参照与
        # ``create_draft`` 落库后的默认明日 plan_date 对齐——月末边界的
        # 裸日/相对表达两工具同口径。
        anchor["plan_date"] = default_plan_date(today)
    records = _execution_user_evidence(execution_context)
    evidence_texts, evidence_fields = evidence_quotes(records)
    receipts = (execution_context or {}).get("_working_receipts") or {}
    return propositions.validate_field_updates(
        evidence_texts=evidence_texts,
        evidence_fields=evidence_fields,
        evidence_records=records,
        draft_version=getattr(current, "version", None),
        draft_updated_at=getattr(current, "updated_at", None),
        applied_offsets=receipts.get("applied_offsets"),
        fields=_normalize_proposition_values(fields),
        withdraw=withdraw,
        defer=defer,
        assumptions=_normalize_assumption_values(assumptions),
        current=requirements,
        today=today,
        anchor=anchor,
    )


def _proposal_actions(proposal) -> list[dict[str, Any]]:
    """ProposalResult → apply_updates 动作条目（withdraw/defer 先于写入）。"""
    actions: list[dict[str, Any]] = [
        {"field": str(item["field"]), "action": "withdraw"}
        for item in proposal.withdrawals
    ]
    actions.extend(
        {"field": str(item["field"]), "action": "defer"}
        for item in proposal.deferrals
    )
    return actions


def _effective_lifecycle(proposal, before, after
                         ) -> tuple[list[str], list[str]]:
    """回执 withdrawn/deferred 按 apply 前后实际差异生成。

    只报告**真实生效**的动作：withdraw 前有条目/暂置、后无；defer 后确实
    处于暂置且本操作前未暂置。对不存在字段的 withdraw 不宣称已撤回。
    """
    requested_withdraw = {str(item["field"]) for item in proposal.withdrawals}
    requested_defer = {str(item["field"]) for item in proposal.deferrals}
    withdrawn = [
        field for field in sorted(requested_withdraw)
        if (field in before.entries or field in before.deferred)
        and field not in after.entries and field not in after.deferred
    ]
    deferred = [
        field for field in sorted(requested_defer)
        if field in after.deferred and field not in before.deferred
    ]
    return withdrawn, deferred


def _proposal_receipt(proposal, submitted_fields: Mapping[str, Any]
                      ) -> tuple[list[dict[str, Any]], list[dict[str, Any]], str | None]:
    """验证结果 → 回执条目（rejected/needs_confirmation + 自纠 next_step）。"""
    rejected: list[dict[str, Any]] = []
    for item in proposal.rejected:
        entry = dict(item)
        field = str(entry.get("field"))
        entry["label"] = FIELD_LABELS.get(field, field)
        prop = submitted_fields.get(field) if isinstance(submitted_fields, Mapping) else None
        if isinstance(prop, Mapping) and "value" in prop:
            entry.setdefault("value", prop["value"])
        rejected.append(entry)
    needs_confirmation = [
        {**dict(item),
         "label": FIELD_LABELS.get(str(item.get("field")), str(item.get("field")))}
        for item in proposal.needs_confirmation
    ]
    return rejected, needs_confirmation, _correction_next_step(
        rejected, needs_confirmation)


def _correction_next_step(rejected: list[dict[str, Any]],
                          needs_confirmation: list[dict[str, Any]]) -> str | None:
    """逐字段自纠文案：陈述该改哪个字段、怎么改（不静默，不留死胡同）。"""
    steps: list[str] = []
    for item in rejected:
        label = str(item.get("label") or item.get("field"))
        reason = item.get("reason")
        if reason == "value_mismatch":
            steps.append(
                f"{label}：请以回执 server_value 重新提交（quote 仍须逐字引用原话）")
        elif reason == "quote_not_found":
            steps.append(
                f"{label}：quote 必须逐字摘自用户原话；无原话依据请改用 assumptions "
                "或先 ask_user")
        elif reason == "quote_field_mismatch":
            steps.append(
                f"{label}：该 quote 来自其他问题绑定的回答，不能作为本字段依据；"
                "请引用与该字段相关的用户原话或自由消息")
        elif reason == "negated_claim":
            steps.append(
                f"{label}：quote 紧邻否定标记；否定旧值/撤销请改用 withdraw，"
                "若是字段本身的限制表达请引用包含主语的完整原话片段或改用 assumptions")
        elif reason == "quote_superseded":
            steps.append(
                f"{label}：该字段已有更新的 Ask 答案；"
                "请引用最新 Ask 答案或本轮新原话重新提交")
        elif reason == "conflicting_claim":
            steps.append(
                f"{label}：同一字段不能同时出现在 fields/withdraw/defer 中，请拆开提交")
        elif reason == "deferred_locked":
            steps.append(
                f"{label}：用户已明确暂置该字段，请勿重复提交，等用户给出明确值")
        else:
            message = str(item.get("message") or "").strip()
            steps.append(f"{label}：{message}" if message else f"{label}：提交被拒绝")
    for item in needs_confirmation:
        label = str(item.get("label") or item.get("field"))
        candidates = item.get("candidates")
        reason = str(item.get("reason") or "").strip()
        if not candidates and reason:
            steps.append(
                f"{label}：{reason}；请用 ask_user 与用户确认后再提交")
            continue
        steps.append(
            f"{label}：服务端无法唯一确定（候选：{candidates}），"
            "请用 ask_user 与用户确认后再提交")
    return "；".join(steps) or None


__all__ = [
    "ASK_USER_TOOL_NAME",
    "START_PLANNING_TOOL_NAME",
    "UPDATE_DRAFT_TOOL_NAME",
    "build_ask_user_descriptor",
    "build_start_planning_descriptor",
    "build_start_planning_tool",
    "build_update_draft_descriptor",
    "build_update_draft_tool",
    "build_favorites_descriptor",
    "build_favorites_tool",
]

# 工具名单一常量（core 中立层；runtime 内核/注册表从这里导入，
# 不各写一份字面量，见 core/contracts/tool_names）。
UPDATE_DRAFT_TOOL_NAME = UPDATE_DRAFT_TOOL
START_PLANNING_TOOL_NAME = START_PLANNING_TOOL

# 受控字段菜单由 domain 词表唯一 owner 渲染（冒烟证据：模型在无清单
# 时会自造字段名如 departure_place，被拒绝后缺对照难以自我纠正）。
_FIELD_MENU = "、".join(
    f"{name}（{label}）" for name, label in FIELD_LABELS.items()
)

# 枚举字段的标准选项，供模型照抄。服务端按**同一份词表**反查用户答案
# （``domain.planning.resolve_field_answer``），故此处文案必须与词表逐字
# 一致——只渲染，不复制。
_FIELD_OPTION_MENU = "\n".join(
    f"- {field}（{FIELD_LABELS[field]}）："
    + " / ".join(label for _value, label in options)
    for field, options in FIELD_CHOICE_OPTIONS.items()
)

_ASK_USER_DESCRIPTION = (
    "需要用户补充关键信息时用提问卡；不要重复问已给出或已记录的条件。"
    "缺多个条件时用 questions 一次问 2-4 题；只缺一个用 question。"
    "两种形态二选一，不要同时给。选项具体可点，开放问题 options 留空；多选题答案以「、」拼接。\n"
    "规划字段用 field 声明字段名（字段与枚举词表见 field 参数说明）；"
    "仅自动记录受控枚举/整数/interests 和选项内的 heritage_interests（不声明 plan_date）；"
    "开放文本字段不自动写入，收到回答后由你按原话用 update_draft 写入或 defer；复合/未记录答案同理。"
    "interests（主题偏好，可多选）：" + " / ".join(INTEREST_LABELS.values()) + "。\n"
    "数字字段（travel_days/companion_count）的 options 用纯数字（如「3」「5」），"
    "不要带单位或「左右」；文本字段照用户原话自由输入，预算可记「暂不确定」。\n"
    "挑非遗项目可用 field=selected_heritage_ids、multi_select=true，选项取自 get_favorites 的真实数据，"
    "保持「名称 · 类别 · 地区」并另提供「按我的收藏推荐」；不能编造名称或 ID。\n"
    + HERITAGE_INTERESTS_GUIDANCE
)

# 字段词表/受控值清单渲染（词表 owner 是 domain 词表，此处只渲染一份）：
# 放在 input_schema 参数说明中——构造合法调用时模型读的是同一轮工具定义，
# schema 与 description 同样可见；工具描述统一以「fields 参数说明」指向词表。
_FIELD_WORDS = (
    "可用字段：" + _FIELD_MENU + "。\n"
    "destination 只按用户明确要去的地方填写，引用原文，勿混入出发地、否决地点或项目归属地。"
    "experience_request 逐字摘录本次想做的事（含动作），不能只存兴趣类别。"
    'time_windows 用字符串数组记录每天委托的起止，如 ["1@09:00-11:30","2@14:00-16:00"]，'
    "仅限整段委托（含交通）。局部游玩时段或单项预约带对象记入 special_requests。self_arranged 用数组列明确自理或排除项，可选往返、餐饮、住宿。"
    "均按用户语义填写并引用原文，变更时提交该字段仍有效的全部值，完全取消用 withdraw。"
    "金额连同人数与合计范围写入 budget_range，禁忌和无障碍等其他限制写 special_requests，勿重复抄录已有字段，改口同步清除旧值，"
    "改口时保留未撤销的限制。不要将推断的偏好当成原话。\n"
)
_FIELD_VALUES_MENU = "受控值（必须用值而非显示名）：\n" + "\n".join(
    f"- {key}: {', '.join(values)}" for key, values in FIELD_INPUT_VALUES.items()
)

# ask_user 单题与批量共用同一 field 词表（同一工具定义内同源，模型在
# 批量形态下也能看到合法字段名，不自造字段导致写入失败多一轮）。
# enum 用 domain 词表渲染：plan_date 不在自动记录范围（描述已声明不要
# 为它声明 field）；selected_heritage_ids 是项目选择卡专用字段。
_ASK_FIELD_ENUM = sorted(
    (set(FIELD_LABELS) - {"plan_date"}) | {"selected_heritage_ids"})
#: ask_user 可声明的字段菜单：与 enum 同源排除 plan_date（日期只能通过
#: update_draft 命题写入，声明 field 会被 schema enum 拒绝）。
_ASK_FIELD_WORDS = "可用字段：" + "、".join(
    f"{name}（{label}）" for name, label in FIELD_LABELS.items()
    if name != "plan_date"
) + "。\n"
_ASK_FIELD_SCHEMA: dict[str, Any] = {
    "type": "string",
    "enum": _ASK_FIELD_ENUM,
    "description": (
        "本问题对应的规划字段名（可选）——问题确实在收集某个"
        "规划条件时填；系统自动写入仅限受控枚举、整数、interests 与"
        "选项内的 heritage_interests，开放文本字段不自动写入（收到回答后用 "
        "update_draft 写入或 defer）；plan_date 不能声明 field（日期用 "
        "update_draft 写入）；开放问题留空。\n"
        + _ASK_FIELD_WORDS
        + "声明了 field 的枚举字段，options 照以下标准说法给"
          "（与服务端反查词表逐字一致）：\n"
        + _FIELD_OPTION_MENU
    ),
}
_BATCH_FIELD_SCHEMA: dict[str, Any] = {
    "type": "string",
    "enum": _ASK_FIELD_ENUM,
    "description": "该题对应的规划字段名（可选）：合法字段与枚举标准词"
                   "同 field 参数说明（同一工具定义内可见）；仅受控字段"
                   "自动记录，文本字段与 plan_date 不自动写入，收到回答后"
                   "用 update_draft 按命题写入（暂不定用 defer）。",
}

# 描述契约口径：只保留**未调用前构造合法且语义正确调用所必需**的信息；
# 多步推进 SOP 与"为什么"类理由由 travel-planning 技能承载
# （working_plan_sync 完整规则见 prompts.fragments.WORKING_PLAN_SYNC，
# 经技能 include 展开）。
_UPDATE_DRAFT_DESCRIPTION = (
    "用户明确表达规划条件变更时，把变更写入当前规划草稿。"
    "fields 是受控字段的部分更新；命题对象形态、词表与受控值见 fields 参数说明。\n"
    + PROPOSITION_DISCIPLINE
    + "时间字段（plan_date/travel_days）除 confirm_version 外须给 kind，"
    "value 填按 quote 原话日历计算的值；服务端重算；"
    "模糊/跨期表达返回 needs_confirmation 候选值，先 ask_user。\n"
    "companion_group 不能从人数推断，只按用户明确说出的关系填写（与 companion_count "
    "矛盾会被拒绝）。\n"
    + HERITAGE_INTERESTS_GUIDANCE
    + "\n验证失败的字段不会写入草稿：回执 rejected 给出 reason/message"
    "（value_mismatch 附 server_value），按 next_step 自纠后只重提出错字段；"
    "needs_confirmation 的候选值先 ask_user 再定。"
    "允许 fields={} 配合 selected_heritage_ids、assumptions、withdraw/defer 更新。"
    "draft_id 使用引导文本中的当前草稿编号。"
    "回执 working_plan_sync.status：reconciled＝已同步；"
    "needs_itinerary_review＝须先读取工作稿核对行程，推进规则见 travel-planning 技能。"
    "用户没有明确表达变更意图时不要调用。"
)

# 与 update_draft 同为常驻 schema（同轮发给模型，见 dev_server 工具目录，
# 契约测试锁定）：命题纪律在 update_draft 描述、字段词表/受控值在 update_draft
# 的 fields 参数说明，此处只声明差异，不手写第二份（避免跨载体重复维护）。
_START_PLANNING_DESCRIPTION = (
    "用户明确表达要规划行程的意愿时，为当前会话创建规划草稿。"
    "每个会话至多一份草稿：已存在时把 fields/assumptions 中尚未记录或有变化的字段合并进既有草稿，自动纳入授权收藏。"
    "fields 命题纪律与词表不在此重复：命题纪律（quote/withdraw/defer/kind）见 "
    "update_draft 描述，字段词表与受控值见 update_draft 的 fields 参数说明（同轮可见）。"
    "只写用户原话明确说过的条件；无原话依据的值不要写成 fields，放 assumptions 显式声明。"
    "用户没有明确日期时不要写 plan_date，保留默认日期。\n"
    + HERITAGE_INTERESTS_GUIDANCE
    + "\n纯咨询非遗知识、赏析、历史等且未表达出行意愿时不要调用。"
)


def build_ask_user_descriptor() -> ToolDescriptor:
    return ToolDescriptor(
        name=ASK_USER_TOOL_NAME,
        description=_ASK_USER_DESCRIPTION,
        input_schema={
            "type": "object",
            "properties": {
                "question": {
                    "type": "string",
                    "description": (
                        "单题形态的问题文本（与 questions 二选一）。"
                        "缺少多个条件时改用 questions 批量提问。"
                    ),
                },
                "questions": {
                    "type": "array",
                    "minItems": 1,
                    "maxItems": 4,
                    "description": (
                        "批量形态（与 question 二选一）：一次中断问 2-4 题，"
                        "用户逐题作答后统一提交。每项字段与单题同义，"
                        "但必须有唯一 id。"
                    ),
                    "items": {
                        "type": "object",
                        "properties": {
                            "id": {"type": "string", "minLength": 1, "maxLength": 64,
                                   "description": "题目标识（本批内唯一）"},
                            "prompt": {"type": "string", "minLength": 1,
                                       "description": "该题正文"},
                            "options": {"type": "array", "items": {"type": "string"},
                                        "maxItems": 6},
                            "multi_select": {"type": "boolean"},
                            "allow_free_text": {"type": "boolean"},
                            "field": _BATCH_FIELD_SCHEMA,
                        },
                        "required": ["id", "prompt"],
                        "additionalProperties": False,
                    },
                },
                "field": dict(_ASK_FIELD_SCHEMA),
                "options": {
                    "type": "array",
                    "items": {"type": "string"},
                    "maxItems": 6,
                    "description": "2~6 个可选项；开放问题给空数组",
                },
                "multi_select": {
                    "type": "boolean",
                    "description": "选项是否可多选",
                },
                "allow_free_text": {
                    "type": "boolean",
                    "description": "是否允许用户自定义输入",
                },
            },
            # 二选一形态：question（单题）或 questions（批量）。
            # provider 侧对"都没有/都非法"保留为普通工具调用，内核 fail-closed。
            "required": [],
        },
        # ask_user 在 transport 层拦截，永不执行；timeout 仅为契约必填项。
        timeout_seconds=5,
        idempotent=True,
    )


def _proposition_schema() -> dict[str, Any]:
    """fields 命题对象 schema（受控值词表见 fields 参数说明；时间字段 kind 必填）。"""
    return {
        "type": "object",
        "properties": {
            "value": {
                "description": "该字段的新值（受控词表值，见 fields 参数说明；"
                               "时间字段填按原话日历计算的值）",
            },
            "quote": {
                "type": "string",
                "maxLength": 200,
                "description": "用户原话的原文子串（逐字引用，服务端校验存在性）",
            },
            "remember": {
                "type": "boolean",
                "description": "仅 special_requests 的绑定问答，用户明确表达跨行程稳定偏好时设 true。"
                               "value 与 quote 填同一原话片段。本次限制或不确定时省略。",
            },
            "confirm_version": {
                "type": "integer", "minimum": 1,
                "description": "用户明确确认先前唯一建议时，填该 inferred 候选的草稿版本，"
                               "字段和值须匹配，quote 引用本次确认，不填 kind。歧义时先澄清。",
            },
            "kind": {
                "type": "string",
                "enum": list(TIME_KINDS),
                "description": "时间表达式类型；plan_date/travel_days 未指定 confirm_version 时必填",
            },
        },
        "required": ["value", "quote"],
        "additionalProperties": False,
    }


def _action_schema(action: str) -> dict[str, Any]:
    """动作命题同时声明原话和要操作的字段状态。"""
    return {
        "type": "object",
        "description": f"{action}。按用户意图选 fields 词表中的目标字段，逐字段提交动作。",
        "additionalProperties": {
            "type": "object",
            "properties": {
                "quote": {"type": "string", "minLength": 1, "maxLength": 200,
                          "description": "逐字引用用户针对目标条件所说的原话，不引用题干。"},
                "expected_value": {
                    "description": "目标字段在本次操作前的草稿值，使用受控值，未设置填 null。",
                    "type": ["string", "integer", "array", "null"],
                    "items": {"type": "string"},
                },
            },
            "required": ["quote", "expected_value"],
            "additionalProperties": False,
        },
    }


def build_update_draft_descriptor() -> ToolDescriptor:
    return ToolDescriptor(
        name=UPDATE_DRAFT_TOOL_NAME,
        description=_UPDATE_DRAFT_DESCRIPTION,
        input_schema={
            "type": "object",
            "properties": {
                "draft_id": {
                    "type": "string",
                    "description": "当前规划草稿编号（见系统引导文本）",
                },
                "selected_heritage_ids": {"type": "array", "items": {"type": "string"},
                    "description": "用户明确选择的收藏 ID；未提供不变，空数组退回其余收藏"},
                "fields": {
                    "type": "object",
                    "description": (
                        "受控字段 → 命题对象的部分更新，如 "
                        '{"plan_date": {"value": "2026-12-27", '
                        '"quote": "那就27号吧", "kind": "bare_day"}}。\n'
                        + _FIELD_WORDS
                        + _FIELD_VALUES_MENU
                    ),
                    "additionalProperties": _proposition_schema(),
                },
                "withdraw": _action_schema(
                    "撤销该字段当前记录（用户明确否定/不要了）"),
                "defer": _action_schema(
                    "标记该字段暂置（用户明确说先不定；系统不再追问）"),
                "assumptions": {
                    "type": "object",
                    "description": (
                        "模型推测、用户未明确条件的显式声明：字段名 → "
                        '{value, basis}。值词表同 fields；basis 取 '
                        "model_assumption / weekend_range / day_range / "
                        "relative_day。推测值以 inferred 来源保存并在摘要"
                        "标注“系统推测，可修改”，不会当成用户明确条件。"
                        "用户原话明确支持的值请放 fields。"
                    ),
                    "additionalProperties": {
                        "type": "object",
                        "properties": {
                            "value": {
                                "description": "推测的字段值（词表同 fields）",
                            },
                            "basis": {
                                "type": "string",
                                "enum": sorted(FIELD_SOURCE_BASES),
                                "description": "推测依据；缺省按 model_assumption 记录",
                            },
                        },
                        "required": ["value"],
                        "additionalProperties": False,
                    },
                },
                "confirm_itinerary": {
                    "type": "boolean",
                    "description": (
                        "读取当前工作稿核对后，确认现有行程仍符合最新需求条件、"
                        "无需修改时设为 true。必须单独调用（fields 传 {}），"
                        "不能与 fields/assumptions/selected_heritage_ids/"
                        "withdraw/defer 同批提交；"
                        "若行程需要调整，请改用局部编辑工具保存。"
                    ),
                },
            },
            "required": ["draft_id", "fields"],
        },
        timeout_seconds=10,
        mutation_scope="planning_draft",
        idempotent=False,
    )


def _requirement_sync(impact: Mapping[str, Any], *, previous_draft: Any,
                      draft: Any, actor_user_id: str,
                      working_plan_reconciler: Callable[..., Mapping[str, Any]] | None,
                      ) -> dict[str, Any] | None:
    """需求变化后统一生成工作稿同步结论（仅来源/等值自动同步，其余待核对）。"""
    if not impact.get("changed_fields") and not impact.get("auto_synced_fields"):
        return None
    if working_plan_reconciler is not None:
        try:
            return dict(working_plan_reconciler(
                thread_id=draft.thread_id, actor_user_id=actor_user_id,
                draft=draft, previous_draft=previous_draft))
        except Exception as exc:  # noqa: BLE001 — 草稿已保存，核对失败不得伪装成功
            return {
                "status": "needs_itinerary_review",
                **impact,
                "reason": type(exc).__name__,
                "message": "条件已保存，但当前行程尚未完成最新条件核对。",
                "next_step": "先读取当前工作稿核对/保存行程，再生成攻略。",
            }
    if impact.get("requires_itinerary_review"):
        fields = list(impact.get("review_fields") or ())
        structural = list(impact.get("structural_review_fields") or ())
        if not structural:
            structural = [field for field in fields
                          if field not in SOFT_REQUIREMENT_FIELDS]
        if not structural:
            return {
                "status": "needs_itinerary_review", "review_kind": "soft",
                **impact,
                "message": (
                    "最新条件变化（" + "、".join(fields)
                    + "）可能影响现有行程，需要先核对。"),
                "next_step": (
                    "读取当前工作稿核对现有安排是否仍符合最新条件：若无需修改，"
                    "调用 update_draft(confirm_itinerary=true, fields={}) 确认现有行程；"
                    "若需要调整，只修改受影响的活动或日期并保存，再生成攻略；"
                    "不要直接生成报告或声称行程已核对。"),
            }
        return {
            "status": "needs_itinerary_review", "review_kind": "structural",
            **impact,
            "message": (
                "最新条件影响了行程结构（" + "、".join(fields)
                + "），需要按最新条件重新核对/局部调整行程后再生成攻略。"),
            "next_step": (
                "读取当前工作稿，只调整受影响的日期/活动并保存，"
                "再提示用户生成攻略；不要直接生成报告或声称行程已核对。"),
        }
    return {
        "status": "not_checked",
        **impact,
        "message": "条件已保存，但当前行程尚未完成最新条件核对。",
        "next_step": "先读取当前工作稿核对/保存行程，再生成攻略。",
    }


def build_update_draft_tool(
    store_resolver: Callable[[], Any],
    *,
    working_plan_reconciler: Callable[..., Mapping[str, Any]] | None = None,
    user_memory_resolver: Callable[[], Any] | Any | None = None,
) -> AsyncTool:
    """构造 ``update_draft`` 可执行工具。

    ``store_resolver()`` 返回 planning store（``get``/``update`` 接口与
    PATCH 端点同源）；未就绪（组合根尚未构建 persistence）时调用会得到
    结构化错误——Run 执行必然发生在组合根就绪之后，此分支仅为纵深防御。
    """
    descriptor = build_update_draft_descriptor()

    async def _update_draft(
        draft_id: str, fields: Mapping[str, Any],
        thread_id: str | None = None,
        assumptions: Mapping[str, Any] | None = None,
        actor_user_id: str | None = None,
        selected_heritage_ids: list[str] | None = None,
        confirm_itinerary: bool | None = None,
        withdraw: Mapping[str, Any] | None = None,
        defer: Mapping[str, Any] | None = None,
        execution_context: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        store = store_resolver()
        if store is None:
            raise HarnessRuntimeError.from_error(
                code=ErrorCode.VALIDATION_ERROR, message="规划存储未就绪",
            )
        if not isinstance(draft_id, str) or not draft_id.strip():
            raise HarnessRuntimeError.from_error(
                code=ErrorCode.VALIDATION_ERROR, message="draft_id 不能为空",
            )
        confirm = confirm_itinerary is True
        if confirm and (fields or assumptions is not None
                        or selected_heritage_ids is not None
                        or withdraw or defer):
            raise HarnessRuntimeError.from_error(
                code=ErrorCode.VALIDATION_ERROR,
                message=("confirm_itinerary 仅用于单独确认现有行程，"
                         "不能与 fields/assumptions/selected_heritage_ids/"
                         "withdraw/defer 同批提交"),
            )
        if not isinstance(fields, Mapping) or (
                not fields and selected_heritage_ids is None
                and not isinstance(assumptions, Mapping)
                and not withdraw and not defer and not confirm):
            raise HarnessRuntimeError.from_error(
                code=ErrorCode.VALIDATION_ERROR,
                message=("fields 必须是非空对象"
                         "（确认现有行程时传 confirm_itinerary=true 且 fields={}）"),
            )
        if assumptions is not None and not isinstance(assumptions, Mapping):
            raise HarnessRuntimeError.from_error(
                code=ErrorCode.VALIDATION_ERROR, message="assumptions 必须是对象",
            )
        if withdraw is not None and not isinstance(withdraw, Mapping):
            raise HarnessRuntimeError.from_error(
                code=ErrorCode.VALIDATION_ERROR, message="withdraw 必须是对象",
            )
        if defer is not None and not isinstance(defer, Mapping):
            raise HarnessRuntimeError.from_error(
                code=ErrorCode.VALIDATION_ERROR, message="defer 必须是对象",
            )
        if actor_user_id is None:
            raise HarnessRuntimeError.from_error(
                code=ErrorCode.VALIDATION_ERROR, message="缺少执行身份，无法更新草稿",
            )
        current = store.get(draft_id, actor_user_id)
        if thread_id is not None and current.thread_id != thread_id:
            raise HarnessRuntimeError.from_error(
                code=ErrorCode.THREAD_FORBIDDEN,
                message="该草稿不属于本会话，请使用当前规划状态中的草稿编号")
        if confirm:
            readiness = compute_readiness(current)
            sync = None
            if working_plan_reconciler is None:
                sync = {
                    "status": "not_checked",
                    "message": "工作稿存储未装配，暂不能确认现有行程。",
                    "next_step": "读取当前工作稿核对后再保存，随后生成攻略。",
                }
            else:
                try:
                    sync = dict(working_plan_reconciler(
                        thread_id=current.thread_id, actor_user_id=actor_user_id,
                        draft=current, previous_draft=current, confirm=True))
                except Exception as exc:  # noqa: BLE001 — 核对失败不得伪装已确认
                    sync = {
                        "status": "needs_itinerary_review",
                        "reason": type(exc).__name__,
                        "message": "现有行程尚未完成最新条件核对。",
                        "next_step": "读取当前工作稿核对/局部调整并保存，随后生成攻略。",
                    }
            return {
                "ok": True,
                "draft_id": current.draft_id,
                "version": current.version,
                "changed": False,
                "status": getattr(current.status, "value", str(current.status)),
                "ready": readiness.ready,
                "readiness_stage": "requirements_collected" if readiness.ready else "collecting_requirements",
                "summary": list(readiness.summary_lines),
                "missing": list(planning_missing_labels(readiness)),
                "note": "本次未修改需求条件，仅核对并确认现有行程。",
                "working_plan_sync": sync,
            }
        proposal = _prepare_field_updates(
            fields, assumptions, withdraw, defer, execution_context, current)
        updates = list(proposal.updates) + _proposal_actions(proposal)
        rejected, needs_confirmation, next_step = _proposal_receipt(proposal, fields)
        before_requirements = current.requirements
        try:
            manual = rest = None
            if selected_heritage_ids is not None:
                manual, rest = rebuild_preference_snapshot(
                    execution_favorites(execution_context, actor_user_id), selected_heritage_ids,
                )
            # 仅勾选（fields={} + selected_heritage_ids）也必须走
            # apply_updates：偏好快照重建与幂等判定在同一入口。
            updated = (
                TravelPlanningCoordinator.apply_updates(
                    current, updates, manual_entries=manual,
                    favorite_entries=rest,
                )
                if (updates or manual is not None or rest is not None)
                else current
            )
        except FieldSpecError as error:
            # 与 PATCH 端点边界同语义：领域值错误归一化为结构化校验失败
            # （模型读到原因后可自我纠正，不 fail Run）。
            raise HarnessRuntimeError.from_error(
                code=ErrorCode.VALIDATION_ERROR, message=str(error),
            ) from None
        stored = store.update(updated, expected_version=current.version)
        await _record_verified_ask_preference_memory(
            user_memory_resolver, fields=fields, proposal=proposal,
            actor_user_id=actor_user_id, thread_id=stored.thread_id)
        withdrawn_fields, deferred_fields = _effective_lifecycle(
            proposal, before_requirements, stored.requirements)
        readiness = compute_readiness(stored)
        changed = stored.version != current.version
        impact = requirement_changes(current, stored) if changed else None
        sync = (_requirement_sync(
            impact, previous_draft=current, draft=stored,
            actor_user_id=actor_user_id,
            working_plan_reconciler=working_plan_reconciler,
        ) if impact is not None else None)
        result = {
            "ok": True,
            "draft_id": stored.draft_id,
            "version": stored.version,
            "changed": changed,
            "status": getattr(stored.status, "value", str(stored.status)),
            "ready": readiness.ready,
            "readiness_stage": "requirements_collected" if readiness.ready else "collecting_requirements",
            "summary": list(readiness.summary_lines),
            "missing": list(planning_missing_labels(readiness)),
            **({} if changed or rejected or needs_confirmation else {
                "note": "提交的字段值与当前草稿一致，内容未变化、版本未推进；无需重复提交相同字段。"
            }),
        }
        if impact is not None:
            result["requirements_impact"] = impact
        if sync is not None:
            result["working_plan_sync"] = sync
        if withdrawn_fields:
            result["withdrawn"] = withdrawn_fields
        if deferred_fields:
            result["deferred"] = deferred_fields
        if proposal.applied_offsets:
            result["applied_offsets"] = dict(proposal.applied_offsets)
        if proposal.provenance:
            result["provenance"] = dict(proposal.provenance)
        if rejected:
            result["rejected"] = rejected
        if needs_confirmation:
            result["needs_confirmation"] = needs_confirmation
        if next_step:
            result["next_step"] = next_step
        return result

    return AsyncTool(descriptor=descriptor, func=_update_draft)


def build_start_planning_descriptor() -> ToolDescriptor:
    return ToolDescriptor(
        name=START_PLANNING_TOOL_NAME,
        # 与 update_draft 同为常驻 schema（同轮可见）：命题纪律在 update_draft
        # 描述、字段词表/受控值在 update_draft 的 fields 参数说明；本描述与
        # schema 只声明差异，不手写第二份（避免跨载体重复维护）。
        description=_START_PLANNING_DESCRIPTION,
        # 业务 fields 可选；身份与收藏上下文只由执行器注入。
        input_schema={"type": "object", "properties": {
            "fields": {
                "type": "object",
                "description": "用户已明确的受控条件（字段 → 命题对象，形态同 "
                               "update_draft 的 fields）；字段词表与受控值见 "
                               "update_draft 的 fields 参数说明；不编造缺失值",
                "additionalProperties": _proposition_schema(),
            },
            "withdraw": _action_schema("撤销既有草稿中该字段记录（用户明确否定/不要了）"),
            "defer": _action_schema("标记该字段暂置（用户明确说先不定；系统不再追问）"),
            "assumptions": {
                "type": "object",
                "description": (
                    "模型推测、用户未明确条件的显式声明：字段名 → {value, basis}；"
                    "basis 取 model_assumption / weekend_range / day_range / "
                    "relative_day。推测值以 inferred 来源保存并在摘要标注可修改。"
                    "值词表见 update_draft 的 fields 参数说明；来源边界见 update_draft 描述。"
                ),
                "additionalProperties": {
                    "type": "object",
                    "properties": {
                        "value": {"description": "推测的字段值（词表同 fields）"},
                        "basis": {
                            "type": "string",
                            "enum": sorted(FIELD_SOURCE_BASES),
                            "description": "推测依据；缺省按 model_assumption 记录",
                        },
                    },
                    "required": ["value"],
                    "additionalProperties": False,
                },
            },
        }},
        timeout_seconds=10,
        mutation_scope="planning_draft",
        idempotent=True,
    )


def build_start_planning_tool(
    store_resolver: Callable[[], Any],
    *,
    working_plan_reconciler: Callable[..., Mapping[str, Any]] | None = None,
    user_memory_resolver: Callable[[], Any] | Any | None = None,
) -> AsyncTool:
    """构造 ``start_planning`` 可执行工具（模型自发起建草稿）。

    ``store_resolver()`` 语义同 ``build_update_draft_tool``。建草稿复用
    PATCH 端点同一 ``create_draft``（受控字段校验、默认日期、偏好快照规则
    一致）；生产路径使用认证请求的公开收藏快照。直接测试装配未提供上下文
    时保留空收藏语义；收藏不可用的生产上下文必须明确失败，不伪造空收藏。
    """
    descriptor = build_start_planning_descriptor()

    async def _start_planning(
        actor_user_id: str | None = None,
        thread_id: str | None = None,
        fields: Mapping[str, Any] | None = None,
        assumptions: Mapping[str, Any] | None = None,
        withdraw: Mapping[str, Any] | None = None,
        defer: Mapping[str, Any] | None = None,
        execution_context: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        store = store_resolver()
        if store is None:
            raise HarnessRuntimeError.from_error(
                code=ErrorCode.VALIDATION_ERROR, message="规划存储未就绪",
            )
        if actor_user_id is None:
            raise HarnessRuntimeError.from_error(
                code=ErrorCode.VALIDATION_ERROR, message="缺少执行身份，无法创建草稿",
            )
        if not isinstance(thread_id, str) or not thread_id.strip():
            raise HarnessRuntimeError.from_error(
                code=ErrorCode.VALIDATION_ERROR, message="缺少会话标识，无法创建草稿",
            )
        if fields is not None and not isinstance(fields, Mapping):
            raise HarnessRuntimeError.from_error(code=ErrorCode.VALIDATION_ERROR, message='fields 必须是对象')
        if assumptions is not None and not isinstance(assumptions, Mapping):
            raise HarnessRuntimeError.from_error(
                code=ErrorCode.VALIDATION_ERROR, message='assumptions 必须是对象')
        if withdraw is not None and not isinstance(withdraw, Mapping):
            raise HarnessRuntimeError.from_error(
                code=ErrorCode.VALIDATION_ERROR, message='withdraw 必须是对象')
        if defer is not None and not isinstance(defer, Mapping):
            raise HarnessRuntimeError.from_error(
                code=ErrorCode.VALIDATION_ERROR, message='defer 必须是对象')
        current = store.get_by_thread(thread_id, actor_user_id)
        # 命题验证与既有草稿分支看到同一份证据与参照（合并路径行为一致）。
        proposal = _prepare_field_updates(
            fields or {}, assumptions, withdraw, defer, execution_context, current)
        updates = list(proposal.updates) + _proposal_actions(proposal)
        rejected, needs_confirmation, next_step = _proposal_receipt(proposal, fields or {})
        draft = TravelPlanningCoordinator.create_draft(
            draft_id=new_draft_id(), thread_id=thread_id,
            actor_user_id=actor_user_id,
            favorites=(execution_favorites(execution_context, actor_user_id)
                       if execution_context is not None else ()),
            selected_ids=(), today=_execution_today(execution_context),
        )
        fresh_requirements = draft.requirements
        if updates:
            try:
                draft = TravelPlanningCoordinator.apply_updates(draft, updates)
            except FieldSpecError as error:
                raise HarnessRuntimeError.from_error(code=ErrorCode.VALIDATION_ERROR, message=str(error)) from None
        stored, created = store.create_or_get(draft, actor_user_id)
        impact = None
        sync = None
        before_requirements = fresh_requirements
        if not created and updates:
            if (current is None or current.draft_id != stored.draft_id
                    or current.version != stored.version):
                raise HarnessRuntimeError.from_error(
                    code=ErrorCode.PLANNING_DRAFT_CONFLICT,
                    message="验证期间草稿已变化，未应用本次更新，请读取最新草稿后重试。")
            # 既有草稿：create_or_get 返回旧稿，不能静默丢掉本次更新。
            # 值/来源/依据都没变化的字段经 apply_updates 幂等跳过（版本不推进）。
            previous = stored
            before_requirements = previous.requirements
            try:
                updated = TravelPlanningCoordinator.apply_updates(stored, updates)
            except FieldSpecError as error:
                raise HarnessRuntimeError.from_error(
                    code=ErrorCode.VALIDATION_ERROR, message=str(error)) from None
            if updated.version != stored.version:
                stored = store.update(updated, expected_version=stored.version)
                impact = requirement_changes(previous, stored)
                sync = _requirement_sync(
                    impact, previous_draft=previous, draft=stored,
                    actor_user_id=actor_user_id,
                    working_plan_reconciler=working_plan_reconciler,
                )
        await _record_verified_ask_preference_memory(
            user_memory_resolver, fields=fields or {}, proposal=proposal,
            actor_user_id=actor_user_id, thread_id=stored.thread_id)
        withdrawn_fields, deferred_fields = _effective_lifecycle(
            proposal, before_requirements, stored.requirements)
        readiness = compute_readiness(stored)
        result = {
            "ok": True,
            "created": created,
            "draft_id": stored.draft_id,
            "version": stored.version,
            "status": getattr(stored.status, "value", str(stored.status)),
            "ready": readiness.ready,
            "readiness_stage": "requirements_collected" if readiness.ready else "collecting_requirements",
            "summary": list(readiness.summary_lines),
            "missing": list(planning_missing_labels(readiness)),
        }
        if impact is not None:
            result["requirements_impact"] = impact
        if sync is not None:
            result["working_plan_sync"] = sync
        if withdrawn_fields:
            result["withdrawn"] = withdrawn_fields
        if deferred_fields:
            result["deferred"] = deferred_fields
        if proposal.applied_offsets:
            result["applied_offsets"] = dict(proposal.applied_offsets)
        if proposal.provenance:
            result["provenance"] = dict(proposal.provenance)
        if rejected:
            result["rejected"] = rejected
        if needs_confirmation:
            result["needs_confirmation"] = needs_confirmation
        if next_step:
            result["next_step"] = next_step
        return result

    return AsyncTool(descriptor=descriptor, func=_start_planning)



def build_favorites_descriptor() -> ToolDescriptor:
    return ToolDescriptor(
        name="get_favorites", description="读取当前用户的公开收藏项目，供推荐或选择。不能臆造收藏；不返回账户数据。",
        input_schema={"type": "object", "properties": {}}, timeout_seconds=10,
        idempotent=True,
        recovery_safe=True,  # 只读收藏快照，崩溃后未知回执可安全重读
    )


def build_favorites_tool() -> AsyncTool:
    async def read(actor_user_id=None, execution_context=None):
        rows = execution_favorites(execution_context, actor_user_id)
        return {"favorites": [{"heritage_id": r.heritage_id, "name": r.name,
                               "category": r.category, "region": r.region} for r in rows]}
    return AsyncTool(descriptor=build_favorites_descriptor(), func=read)
