# -*- coding: utf-8 -*-
"""模型侧交互工具：``ask_user``、``update_draft`` 与 ``start_planning``。

职责与边界：
- ``ask_user``：**只提供描述符**——模型请求澄清的唯一入口。transport 层
  （``runtime/model_provider`` 的 ``ASK_USER_TOOL_NAME`` 拦截）把该
  调用转成结构化 interaction 并挂起 Run，**永不进入 tool_step**；executor
  中不注册实现，参数非法的调用会得到「工具不存在」结果由模型自我纠正。
- ``update_draft``：模型把对话中捕获的规划意图写入草稿。字段集与值校验
  **完全复用** PATCH 端点同一段领域校验
  （``TravelPlanningCoordinator.apply_updates``，不复制第二套规则）；
  owner 边界经 ``planning_store.get(draft_id, actor)`` 强制（模型伪造
  draft_id 一律 403/404 语义失败）；版本乐观并发与状态派生规则原样
  保留。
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

from datetime import date
from typing import Any, Callable, Mapping

from Agent.core.contracts import ErrorCode, ToolDescriptor, new_draft_id
from Agent.domain.planning_draft.explicit_input import (
    field_evidence_state,
    normalize_user_evidence,
    parse_evidence_intent,
    parse_evidence_negations,
    unsupported_field_reason,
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
    planning_missing_labels,
    FieldSpecError,
    TravelPlanningCoordinator,
    compute_readiness,
    rebuild_preference_snapshot,
)
from Agent.domain.planning_draft.time_intent import TimeIntentKind
from Agent.core.contracts import HarnessRuntimeError
from Agent.runtime.model_provider import ASK_USER_TOOL_NAME
from Agent.runtime.tooling.tools import AsyncTool
from Agent.tools.planning_context import execution_favorites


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
    return date.today()


def _assumption_updates(assumptions: Mapping[str, Any] | None,
                        submitted: Mapping[str, Any]) -> list[dict[str, Any]]:
    """模型显式声明的推测（``assumptions``）→ ``inferred`` 更新记录。

    仅接受结构完整的 ``{value, basis?}``；``fields`` 已包含的字段不重复
    写（其来源判定走 fields 路径，声明 basis 在该路径内生效）。basis
    不在受控词表时按 ``model_assumption`` 落库，不拒绝——降级宁可诚实
    也不阻断。
    """
    if not isinstance(assumptions, Mapping):
        return []
    updates: list[dict[str, Any]] = []
    for field, declared in assumptions.items():
        if not isinstance(field, str) or field in submitted:
            continue
        if not isinstance(declared, Mapping) or "value" not in declared:
            continue
        value = _normalize_numeric_fields({field: declared["value"]}).get(field)
        if value is None:
            continue
        basis = declared.get("basis")
        if basis not in FIELD_SOURCE_BASES:
            basis = "model_assumption"
        updates.append({"field": field, "value": value,
                        "source": "inferred", "basis": basis})
    return updates


def _resolve_inferred_basis(field: str, value: Any,
                            assumptions: Mapping[str, Any] | None,
                            intent) -> str:
    """降级落库时的推测依据：模型显式声明 > 时间意图派生 > 常识假设。"""
    declared = assumptions.get(field) if isinstance(assumptions, Mapping) else None
    if (isinstance(declared, Mapping) and declared.get("value") == value
            and declared.get("basis") in FIELD_SOURCE_BASES):
        return str(declared["basis"])
    if intent is not None:
        if (field == "plan_date" and intent.kind is TimeIntentKind.WEEKEND
                and intent.needs_confirmation and intent.start_date == value):
            return "weekend_range"
        if field == "travel_days":
            if (intent.kind is TimeIntentKind.WEEKEND and intent.needs_confirmation
                    and intent.day_count == value):
                return "weekend_range"
            if intent.covers_day_count(value):
                return "day_range"
    return "model_assumption"


def _time_intent_suggestions(intent, current, submitted_fields: set[str]) -> list[dict[str, Any]]:
    """泛化周末意图（「找个周末」）→ inferred 的 plan_date/travel_days 建议。

    只在证据是**模糊**周末表达时产生；明确日期/带前缀周末由 fields 证据
    判定走 user_input，不在此生成。建议永不覆盖用户明确来源
    （``with_update`` 兜底），这里先按现值来源预过滤，避免无谓版本推进。
    """
    if intent is None or intent.kind is not TimeIntentKind.WEEKEND:
        return []
    if not intent.needs_confirmation or not intent.start_date:
        return []
    suggestions: list[dict[str, Any]] = []
    sources = getattr(getattr(current, "requirements", None), "entries", None) or {}
    if "plan_date" not in submitted_fields:
        source = (sources.get("plan_date") or {}).get("source")
        if source in (None, "default", "inferred"):
            suggestions.append({
                "field": "plan_date", "value": intent.start_date,
                "source": "inferred", "basis": "weekend_range",
            })
    if intent.day_count and "travel_days" not in submitted_fields:
        source = (sources.get("travel_days") or {}).get("source")
        if source in (None, "default", "inferred"):
            suggestions.append({
                "field": "travel_days", "value": intent.day_count,
                "source": "inferred", "basis": "weekend_range",
            })
    return suggestions


def _explicit_time_fill(intent, current, submitted_fields: set[str],
                        today: date) -> list[dict[str, Any]]:
    """用户明确锚定日期而模型漏写 plan_date 时，服务端按原话落库。

    口径与「明确相对日期=user_input」一致（``intent.pins_date`` 成立：
    明确相对日/周X/带前缀周末，泛化周末不算）；仅当本轮未提交 plan_date、
    锚定日期不早于今天、且草稿现值不是用户明确来源时补写，不与用户既有
    决定冲突（``with_update`` 再兜底一次）。
    """
    if intent is None or "plan_date" in submitted_fields:
        return []
    value = intent.start_date
    if not value or not intent.pins_date(value) or value < today.isoformat():
        return []
    entries = getattr(getattr(current, "requirements", None), "entries", None) or {}
    source = (entries.get("plan_date") or {}).get("source")
    if source in ("user_input", "choice_card"):
        return []
    return [{"field": "plan_date", "value": value, "source": "user_input"}]


def _negated_inferred_clears(current, negated,
                             submitted_fields: set[str]) -> list[dict[str, Any]]:
    """用户否定的时间推断 → 清除对应 ``inferred`` 条目（日期/天数）。

    只清 ``inferred``（用户明确输入即使被否定也由拒绝路径处理，不静默
    删除）；本轮正在写入的字段交给写入判定，不重复清除。
    """
    if current is None or not negated:
        return []
    entries = getattr(current.requirements, "entries", None) or {}
    clears: list[dict[str, Any]] = []
    for field in ("plan_date", "travel_days"):
        if field in submitted_fields:
            continue
        payload = entries.get(field)
        if not payload or payload.get("source") != "inferred":
            continue
        basis = payload.get("basis")
        value = payload.get("value")
        hit = (
            (basis == "weekend_range" and bool(negated.get("weekend")))
            or (field == "plan_date" and value in negated.get("dates", frozenset()))
            or (field == "travel_days"
                and value in negated.get("day_counts", frozenset()))
        )
        if hit:
            clears.append({"field": field, "clear": True})
    return clears


def _is_weekend_date(value: Any) -> bool:
    """ISO 日期是否落在周六/周日（用于用户明确否定周末后的推测拦截）。"""
    if not isinstance(value, str):
        return False
    try:
        return date.fromisoformat(value).weekday() >= 5
    except ValueError:
        return False


def _prepare_field_updates(fields: Mapping[str, Any],
                           assumptions: Mapping[str, Any] | None,
                           execution_context, current) -> list[dict[str, Any]]:
    """fields + assumptions → 带来源的受控更新记录（唯一证据源=用户原话）。

    - 用户原话明确支持 → ``user_input``；
    - 原话明确否定 → 整体拒绝（``requirement_source_unconfirmed``）；
    - 无证据但草稿已有同值用户明确来源 → 幂等保持 ``user_input``；
    - 其余 → 安全降级 ``inferred``（basis 见
      :func:`_resolve_inferred_basis`），绝不冒名 ``user_input``；
    - 追加泛化周末的 ``inferred`` 建议与被否定推断的清除记录；
      用户明确锚定日期而模型漏写 plan_date 时由服务端补写
      （:func:`_explicit_time_fill`，user_input）。

    执行上下文没有用户原话（纯单测/内部调用）时保持既有 ``user_input``
    语义；生产 Run 始终由执行器注入原话。
    """
    evidence = _execution_user_evidence(execution_context)
    submitted = dict(fields)
    if not evidence:
        updates = [
            {"field": field, "value": value, "source": "user_input"}
            for field, value in submitted.items()
        ]
        updates.extend(_assumption_updates(assumptions, submitted))
        return updates
    today = _execution_today(execution_context)
    intent = parse_evidence_intent(evidence, today)
    negated = parse_evidence_negations(evidence, today) or {}
    rejected: list[dict[str, Any]] = []
    updates: list[dict[str, Any]] = []
    requirements = getattr(current, "requirements", None)
    entries = getattr(requirements, "entries", None) or {}
    for field, value in submitted.items():
        state = field_evidence_state(
            field, value, evidence, intent=intent, negated=negated)
        if state == "explicit":
            updates.append({"field": field, "value": value, "source": "user_input"})
            continue
        payload = entries.get(field)
        if (bool(negated.get("weekend")) and field == "plan_date"
                and _is_weekend_date(value)):
            # 用户明确否定周末后，模型仍提交周末日期（无论 basis 写什么）
            # 都不能降级为 inferred 重新写入。
            rejected.append({
                "field": field,
                "label": FIELD_LABELS.get(field, field),
                "value": value,
                "reason": "用户原话已否定周末安排，不能写入落在周六/周日的日期",
                "negated": True,
            })
            continue
        if state == "negated":
            rejected.append({
                "field": field,
                "label": FIELD_LABELS.get(field, field),
                "value": value,
                "reason": (
                    f"用户原话明确否定了该值，不能写入（含 inferred）："
                    f"{unsupported_field_reason(field)}"),
                "negated": True,
            })
            continue
        # unsupported：已确认同值幂等重发保持 user_input；否则降级 inferred。
        if (payload is not None
                and payload.get("source") in ("user_input", "choice_card")
                and payload.get("value") == value):
            updates.append({"field": field, "value": value, "source": "user_input"})
            continue
        if (payload is not None and payload.get("source") == "inferred"
                and payload.get("basis") == "weekend_range"
                and payload.get("value") == value
                and bool(negated.get("weekend"))):
            # 用户刚否定周末，模型原样重发该周末推断值：拒绝。
            rejected.append({
                "field": field,
                "label": FIELD_LABELS.get(field, field),
                "value": value,
                "reason": "用户原话已否定按周末安排的推测，不能重复写入该值",
                "negated": True,
            })
            continue
        updates.append({
            "field": field, "value": value, "source": "inferred",
            "basis": _resolve_inferred_basis(field, value, assumptions, intent),
        })
    if rejected:
        labels = "、".join(str(item.get("label") or item.get("field"))
                           for item in rejected)
        raise HarnessRuntimeError.from_error(
            code=ErrorCode.VALIDATION_ERROR,
            message=f"以下条件被用户原话明确否定或与已否定推测冲突，不能写入：{labels}",
            details={
                "kind": "requirement_source_unconfirmed",
                "unsupported_fields": rejected,
                "next_step": (
                    "用户明确否定过的值不要再提交；推断值请放入 assumptions "
                    "声明（服务端按 inferred 保存并在摘要标注可修改），"
                    "或先用 ask_user 确认。本次未修改草稿。"),
            },
        )
    submitted_fields = set(submitted)
    for item in _assumption_updates(assumptions, submitted):
        # 用户已明确否定的时间推测（周末/具体日期/天数）不得经 assumptions
        # 再次写回，避免清除与写入互相抵消。
        if item.get("source") == "inferred":
            field, value = item.get("field"), item.get("value")
            if ((item.get("basis") == "weekend_range" and bool(negated.get("weekend")))
                    or (field == "plan_date"
                        and bool(negated.get("weekend"))
                        and _is_weekend_date(value))
                    or (field == "plan_date"
                        and value in negated.get("dates", frozenset()))
                    or (field == "travel_days"
                        and value in negated.get("day_counts", frozenset()))):
                continue
        updates.append(item)
    updates.extend(_time_intent_suggestions(intent, current, submitted_fields))
    updates.extend(_explicit_time_fill(intent, current, submitted_fields, today))
    # 同一批已有明确写入（用户原话支持的字段或服务端补写的明确日期）时，
    # 不得再为同一字段追加清除记录，否则会删掉刚写入的用户决定。
    confirmed_written = {
        str(item.get("field")) for item in updates
        if item.get("source") in ("user_input", "choice_card")
    }
    updates.extend(_negated_inferred_clears(
        current, negated, submitted_fields | confirmed_written))
    return updates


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

UPDATE_DRAFT_TOOL_NAME = "update_draft"
START_PLANNING_TOOL_NAME = "start_planning"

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

# 具体非遗项目兴趣是开放文本数组：不进 FIELD_INPUT_VALUES（没有固定词表），
# 由字段菜单展示字段名，并在此明确写入边界，避免模型自造 ID 或塞进收藏字段。
_HERITAGE_INTERESTS_GUIDANCE = (
    "用户明确说出具体非遗项目名称（如「安塞腰鼓」「陕北说书」）时，"
    "用 heritage_interests（具体非遗项目兴趣）写入这些项目名（字符串数组，最多 10 项，"
    "每项 1-40 字）；不要编造项目 ID，也不要把项目名塞进 selected_heritage_ids。"
    "具体项目名用文本写 heritage_interests，收藏 ID 仍用 selected_heritage_ids。"
)

_ASK_USER_DESCRIPTION = (
    "需要用户补充关键信息时用提问卡；不要重复问已给出或已记录的条件。"
    "涉及定时出发时，按工作稿 delivery.departure_windows 逐项核对新方案；"
    "先看 previous_end 能否赶上新增活动，再按 latest_leave 倒推结束时间，另扣步行和等车。不能推荐超时或未核实的选项。"
    "缺多个条件时用 questions 一次问 2-4 题（一次提交全部答案）；只缺一个用 question。"
    "两种形态二选一，不要同时给。选项具体可点，开放问题 options 留空；多选题答案以「、」拼接。\n"
    "若问题对应规划字段，用 field 声明该字段名；系统自动记录能无歧义解析的单字段"
    "（plan_date 不在自动记录范围，不要为它声明 field），复合或未记录答案由你解析后用 update_draft 写入。"
    "可用字段：" + _FIELD_MENU + "。\n"
    "声明了 field 的枚举字段，options 照以下标准说法给（与服务端反查词表逐字一致）：\n"
    + _FIELD_OPTION_MENU + "\n"
    "interests（主题偏好，可多选）：" + " / ".join(INTEREST_LABELS.values()) + "。\n"
    "数字字段（travel_days 行程天数 / companion_count 同行人数）的 options 用纯数字（如「3」「5」），"
    "不要带单位或「左右」；文本字段（departure_location / budget_range / special_requests）自由输入即可，"
    "预算可照原话记「暂不确定」。\n"
    "挑非遗项目可用 field=selected_heritage_ids、multi_select=true，选项取自 get_favorites 的真实数据，"
    "保持「名称 · 类别 · 地区」并另提供「按我的收藏推荐」；不能编造名称或 ID。\n"
    + _HERITAGE_INTERESTS_GUIDANCE
)

_UPDATE_DRAFT_DESCRIPTION = (
    "用户明确表达规划条件变更意图时（如改出发地、天数、出行方式），把变更写入当前规划草稿。"
    "fields 是受控字段到新值的部分更新（一次可含多个字段），字段名只能取自："
    + _FIELD_MENU + "。\n"
    "受控值（必须用值而非显示名）：\n"
    + "\n".join(f"- {key}: {', '.join(values)}" for key, values in FIELD_INPUT_VALUES.items())
    + "\n允许 fields={} 配合 selected_heritage_ids 或 assumptions 更新；"
    "companion_group 为 solo/couple 时同步 companion_count 1/2，两者矛盾会被拒绝；"
    "companion_group 只在用户明确说出关系（情侣/夫妻、朋友、家人、独自等）时填写，"
    "用户只说“两个人同行”时只写 companion_count=2，不能推断为 couple；"
    "plan_date 只在用户明确给出具体日期或某一天时填写，不要用推断日期覆盖默认日期；"
    "travel_mode 同理只在用户明确说明出行方式时填写。"
    "预算等文本字段照用户原话记录（暂不确定、不限制等），不要自行推断档位。\n"
    + _HERITAGE_INTERESTS_GUIDANCE
    + "\n来源边界：fields 中的值只有用户原话明确支持才记为用户输入；无依据的值会被"
    "服务端自动降级为 inferred（系统推测，摘要标注可修改），不会当成用户条件；被用户明确"
    "否定的值提交会被拒绝。确需按推测推进时，用 assumptions（字段名 → {value, basis}）"
    "显式声明：basis 取 model_assumption（常识假设）/ weekend_range（按周末安排）/ "
    "day_range（按天数范围）/ relative_day（按相对日期）。"
    "draft_id 使用引导文本中的当前草稿编号；非法更新会返回原因。"
    "回执中的 working_plan_sync 是服务端对既有行程的影响核对："
    "status=reconciled 表示仅需求来源/等值表达变化已同步，可直接生成或更新攻略；"
    "status=needs_itinerary_review 表示需求值变化（含预算、节奏、同行人数等可能影响"
    "行程取舍的条件，及出发地/天数/出行方式/日期/特殊限制/具体非遗兴趣等结构条件），"
    "必须先读取当前工作稿核对：若现有行程仍符合最新条件、无需修改，单独调用"
    " update_draft(confirm_itinerary=true, fields={}) 确认现有行程；若受影响，只局部调整"
    "并保存受影响的内容，再提示用户生成攻略。不得直接生成或声称行程已按最新条件核对。"
    "用户没有明确表达变更意图时不要调用。"
)

_START_PLANNING_DESCRIPTION = (
    "用户明确表达要规划行程的意愿时（如「帮我规划三天行程」「想去西安玩几天」），为当前会话创建规划草稿。"
    "每个会话至多一份草稿：已存在时把 fields/assumptions 中尚未记录或有变化的字段合并进既有草稿。"
    "用 fields 一次写入用户已明确的受控条件，自动纳入授权收藏。字段及取值："
    + _FIELD_MENU + "。\n受控值：\n"
    + "\n".join(f"- {key}: {', '.join(values)}" for key, values in FIELD_INPUT_VALUES.items())
    + "\n明确提供的日期用 plan_date（YYYY-MM-DD），优先于默认日期；用户没有明确日期时不要写 plan_date，保留默认日期（界面会标明建议性质）。"
    "只写用户原话明确说过的条件：同行关系只在明确提到情侣/夫妻、朋友、家人、独自等关系时写 companion_group，只说人数时只写 companion_count。\n"
    + _HERITAGE_INTERESTS_GUIDANCE
    + "\n来源边界与 update_draft 一致：无用户依据的 fields 值自动降级为 inferred（摘要标注"
    "可修改）；按推测推进的值放 assumptions（字段 → {value, basis}）显式声明。"
    "纯咨询非遗知识、赏析、历史等且未表达出行意愿时不要调用。"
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
                            "field": {"type": "string",
                                      "description": "该题对应的规划字段名（可选）"},
                        },
                        "required": ["id", "prompt"],
                        "additionalProperties": False,
                    },
                },
                "field": {
                    "type": "string",
                    "description": (
                        "本问题对应的规划字段名（可选）——问题确实在收集某个"
                        "规划条件时填，系统据此自动把回答写入草稿；开放问题"
                        "留空。"
                    ),
                },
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
                        "受控字段 → 新值的部分更新，如 "
                        '{"departure_location": "宝鸡市", "travel_days": 5}'
                        "；字段名必须取自工具说明中列出的受控词表"
                    ),
                },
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
                        "不能与 fields/assumptions/selected_heritage_ids 同批提交；"
                        "若行程需要调整，请改用局部编辑工具保存。"
                    ),
                },
            },
            "required": ["draft_id", "fields"],
        },
        timeout_seconds=10,
        # 幂等语义：同参数重复提交结果一致（版本推进除外），重试安全。
        idempotent=False,
    )


def _requirement_sync(impact: Mapping[str, Any], *, previous_draft: Any,
                      draft: Any, actor_user_id: str,
                      working_plan_reconciler: Callable[..., Mapping[str, Any]] | None,
                      ) -> dict[str, Any] | None:
    """需求变化后统一生成工作稿同步结论（仅来源/等值自动同步，其余待核对）。"""
    if not impact.get("changed_fields") and not impact.get("source_only_fields"):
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
) -> AsyncTool:
    """构造 ``update_draft`` 可执行工具。

    ``store_resolver()`` 返回 planning store（``get``/``update`` 接口与
    PATCH 端点同源）；未就绪（组合根尚未构建 persistence）时调用会得到
    结构化错误——Run 执行必然发生在组合根就绪之后，此分支仅为纵深防御。
    """
    descriptor = build_update_draft_descriptor()

    async def _update_draft(
        draft_id: str, fields: Mapping[str, Any],
        assumptions: Mapping[str, Any] | None = None,
        actor_user_id: str | None = None,
        selected_heritage_ids: list[str] | None = None,
        confirm_itinerary: bool | None = None,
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
                        or selected_heritage_ids is not None):
            raise HarnessRuntimeError.from_error(
                code=ErrorCode.VALIDATION_ERROR,
                message=("confirm_itinerary 仅用于单独确认现有行程，"
                         "不能与 fields/assumptions/selected_heritage_ids 同批提交"),
            )
        if not isinstance(fields, Mapping) or (
                not fields and selected_heritage_ids is None
                and not isinstance(assumptions, Mapping) and not confirm):
            raise HarnessRuntimeError.from_error(
                code=ErrorCode.VALIDATION_ERROR,
                message=("fields 必须是非空对象"
                         "（确认现有行程时传 confirm_itinerary=true 且 fields={}）"),
            )
        if assumptions is not None and not isinstance(assumptions, Mapping):
            raise HarnessRuntimeError.from_error(
                code=ErrorCode.VALIDATION_ERROR, message="assumptions 必须是对象",
            )
        if actor_user_id is None:
            raise HarnessRuntimeError.from_error(
                code=ErrorCode.VALIDATION_ERROR, message="缺少执行身份，无法更新草稿",
            )
        current = store.get(draft_id, actor_user_id)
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
        fields = _normalize_numeric_fields(fields)
        updates = _prepare_field_updates(fields, assumptions, execution_context, current)
        try:
            manual = rest = None
            if selected_heritage_ids is not None:
                manual, rest = rebuild_preference_snapshot(
                    execution_favorites(execution_context, actor_user_id), selected_heritage_ids,
                )
            updated = TravelPlanningCoordinator.apply_updates(
                current, updates, manual_entries=manual, favorite_entries=rest,
            )
        except FieldSpecError as error:
            # 与 PATCH 端点边界同语义：领域值错误归一化为结构化校验失败
            # （模型读到原因后可自我纠正，不 fail Run）。
            raise HarnessRuntimeError.from_error(
                code=ErrorCode.VALIDATION_ERROR, message=str(error),
            ) from None
        stored = store.update(updated, expected_version=current.version)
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
            **({} if changed else {
                "note": "提交的字段值与当前草稿一致，内容未变化、版本未推进；无需重复提交相同字段。"
            }),
        }
        if impact is not None:
            result["requirements_impact"] = impact
        if sync is not None:
            result["working_plan_sync"] = sync
        return result

    return AsyncTool(descriptor=descriptor, func=_update_draft)


def build_start_planning_descriptor() -> ToolDescriptor:
    return ToolDescriptor(
        name=START_PLANNING_TOOL_NAME,
        # 不拼接 _UPDATE_DRAFT_DESCRIPTION 全文（约 346 est tokens 的纯重复）：
        # 字段词表与取值规则的唯一来源是 update_draft 的描述，抄一份就有两处
        # 要同步。这里只声明差异，公共部分让模型去读 update_draft。
        description=_START_PLANNING_DESCRIPTION,
        # 业务 fields 可选；身份与收藏上下文只由执行器注入。
        input_schema={"type": "object", "properties": {
            "fields": {"type": "object", "description": "用户已明确的受控条件，一次写入多个字段；明确日期写 plan_date（YYYY-MM-DD）；不编造缺失值"},
            "assumptions": {
                "type": "object",
                "description": (
                    "模型推测、用户未明确条件的显式声明：字段名 → {value, basis}；"
                    "basis 取 model_assumption / weekend_range / day_range / "
                    "relative_day。推测值以 inferred 来源保存并在摘要标注可修改。"
                    "词表与来源边界见 update_draft 描述。"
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
        # create-or-get 幂等：同会话重复调用返回同一草稿。
        idempotent=True,
    )


def build_start_planning_tool(
    store_resolver: Callable[[], Any],
    *,
    working_plan_reconciler: Callable[..., Mapping[str, Any]] | None = None,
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
        fields = _normalize_numeric_fields(fields or {})
        current = None
        get_by_thread = getattr(store, "get_by_thread", None)
        if callable(get_by_thread):
            try:
                current = get_by_thread(thread_id, actor_user_id)
            except Exception:  # noqa: BLE001 — 既有稿查询失败时按新建严格校验
                current = None
        # 来源判定与既有草稿分支看到同一份证据（含"找个周末"类建议与
        # 否定清除），新建/合并两条路径行为一致。
        updates = _prepare_field_updates(fields, assumptions, execution_context, current)
        draft = TravelPlanningCoordinator.create_draft(
            draft_id=new_draft_id(), thread_id=thread_id,
            actor_user_id=actor_user_id,
            favorites=(execution_favorites(execution_context, actor_user_id)
                       if execution_context is not None else ()),
            selected_ids=(), today=_execution_today(execution_context),
        )
        if updates:
            try:
                draft = TravelPlanningCoordinator.apply_updates(draft, updates)
            except FieldSpecError as error:
                raise HarnessRuntimeError.from_error(code=ErrorCode.VALIDATION_ERROR, message=str(error)) from None
        stored, created = store.create_or_get(draft, actor_user_id)
        impact = None
        sync = None
        if not created and updates:
            # 既有草稿：create_or_get 返回旧稿，不能静默丢掉本次更新。
            # 值/来源/依据都没变化的字段经 apply_updates 幂等跳过（版本不推进）。
            previous = stored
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
