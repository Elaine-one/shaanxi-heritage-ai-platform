# -*- coding: utf-8 -*-
"""模型侧交互工具：``ask_user``、``update_draft`` 与 ``start_planning``。

职责与边界：
- ``ask_user``：**只提供描述符**——模型请求澄清的唯一入口。transport 层
  （``runtime/model_provider.py`` 的 ``ASK_USER_TOOL_NAME`` 拦截）把该
  调用转成结构化 interaction 并挂起 Run，**永不进入 tool_step**；executor
  中不注册实现，参数非法的调用会得到「工具不存在」结果由模型自我纠正。
- ``update_draft``：模型把对话中捕获的规划意图写入草稿。字段集与值校验
  **完全复用** PATCH 端点同一段领域校验
  （``TravelPlanningCoordinator.apply_updates``，不复制第二套规则）；
  owner 边界经 ``planning_store.get(draft_id, actor)`` 强制（模型伪造
  draft_id 一律 403/404 语义失败）；版本乐观并发与状态派生规则原样
  保留。
- ``draft_id`` 由模型从规划引导文本（``render_planning_guidance``）中
  读取——引导文本只含当前 Thread 的草稿，越权尝试在 owner 校验处收口。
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
from Agent.domain.planning_draft.explicit_input import unsupported_explicit_updates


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

def _execution_user_text(execution_context) -> str:
    """本轮用户原话（含 Ask 回答与最初请求），用于校验字段是否明确。"""
    if not isinstance(execution_context, Mapping):
        return ""
    parts: list[str] = []
    for key in ("_original_user_input", "_user_input"):
        value = execution_context.get(key)
        if isinstance(value, str) and value.strip() and value.strip() not in parts:
            parts.append(value.strip())
    return "\n".join(parts)


def _validate_explicit_fields(fields: Mapping[str, Any], execution_context,
                              current=None) -> None:
    """拒绝把模型推断的关系/日期/方式写成用户明确输入。

    执行上下文没有用户原话（纯单测/内部调用）时不阻断；生产 Run 始终由
    执行器注入原话，边界在工具写库前生效。多轮会话里重发当前草稿已经由
    用户明确确认（source=user_input/choice_card）且值未变化的字段是幂等的，
    不要求本轮原话再次提及；但若本轮原话明确否定该值，仍然拒绝。
    """
    user_text = _execution_user_text(execution_context)
    if not user_text:
        return
    issues = unsupported_explicit_updates(fields, user_text)
    if current is not None and issues:
        requirements = getattr(current, "requirements", None)
        if requirements is not None:
            remaining = []
            for issue in issues:
                field = str(issue.get("field") or "")
                if (not issue.get("negated")
                        and requirements.source_of(field) in {"user_input", "choice_card"}
                        and requirements.value_of(field) == issue.get("value")):
                    continue
                remaining.append(issue)
            issues = remaining
    if not issues:
        return
    labels = "、".join(str(item.get("label") or item.get("field")) for item in issues)
    raise HarnessRuntimeError.from_error(
        code=ErrorCode.VALIDATION_ERROR,
        message=f"以下条件未在用户原话中明确，不能记录为用户明确输入：{labels}",
        details={
            "kind": "requirement_source_unconfirmed",
            "unsupported_fields": issues,
            "next_step": (
                "只写入用户原话明确支持的值：用户只说人数时只写 companion_count；"
                "同行关系（companion_group）仅在明确提到情侣/夫妻、朋友、家人、"
                "独自等关系时填写；出发日期仅在用户给出具体日期或明确某一天时"
                "写 plan_date，否则保留默认日期（来源 default，用户可见处会标明"
                "建议性质）；出行方式同理。缺少时用 ask_user 询问，不要自行推断。"
                "本次未修改草稿。"),
        },
    )


from Agent.domain.planning_draft.planning import (
    FIELD_ANSWER_FIELDS,
    FIELD_CHOICE_OPTIONS,
    FIELD_LABELS,
    FIELD_INPUT_VALUES,
    INTEREST_LABELS,
    planning_missing_labels,
    validate_controlled_field_value,
    FieldSpecError,
    TravelPlanningCoordinator,
    compute_readiness,
)
from Agent.runtime.errors import HarnessRuntimeError
from Agent.runtime.model_provider import ASK_USER_TOOL_NAME
from Agent.runtime.tools import AsyncTool
from Agent.tools.planning_context import execution_favorites
from Agent.domain.planning_draft.planning import rebuild_preference_snapshot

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
    + "\n允许 fields={} 配合 selected_heritage_ids 更新用户明确选中的收藏；"
    "companion_group 为 solo/couple 时同步 companion_count 1/2，两者矛盾会被拒绝；"
    "companion_group 只在用户明确说出关系（情侣/夫妻、朋友、家人、独自等）时填写，"
    "用户只说“两个人同行”时只写 companion_count=2，不能推断为 couple；"
    "plan_date 只在用户明确给出具体日期或某一天时填写，不要用推断日期覆盖默认日期；"
    "travel_mode 同理只在用户明确说明出行方式时填写。"
    "预算等文本字段照用户原话记录（暂不确定、不限制等），不要自行推断档位。\n"
    + _HERITAGE_INTERESTS_GUIDANCE
    + "draft_id 使用引导文本中的当前草稿编号；非法更新会返回原因。"
    "用户没有明确表达变更意图时不要调用。"
)

_START_PLANNING_DESCRIPTION = (
    "用户明确表达要规划行程的意愿时（如「帮我规划三天行程」「想去西安玩几天」），为当前会话创建规划草稿。"
    "每个会话至多一份草稿：已存在时把 fields 中尚未记录或有变化的字段合并进既有草稿。"
    "用 fields 一次写入用户已明确的受控条件，自动纳入授权收藏。字段及取值："
    + _FIELD_MENU + "。\n受控值：\n"
    + "\n".join(f"- {key}: {', '.join(values)}" for key, values in FIELD_INPUT_VALUES.items())
    + "\n明确提供的日期用 plan_date（YYYY-MM-DD），优先于默认日期；用户没有明确日期时不要写 plan_date，保留默认日期（界面会标明建议性质）。"
    "只写用户原话明确说过的条件：同行关系只在明确提到情侣/夫妻、朋友、家人、独自等关系时写 companion_group，只说人数时只写 companion_count。\n"
    + _HERITAGE_INTERESTS_GUIDANCE
    + "纯咨询非遗知识、赏鉴、历史等且未表达出行意愿时不要调用。"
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
            },
            "required": ["draft_id", "fields"],
        },
        timeout_seconds=10,
        # 幂等语义：同参数重复提交结果一致（版本推进除外），重试安全。
        idempotent=False,
    )


def build_update_draft_tool(
    store_resolver: Callable[[], Any],
) -> AsyncTool:
    """构造 ``update_draft`` 可执行工具。

    ``store_resolver()`` 返回 planning store（``get``/``update`` 接口与
    PATCH 端点同源）；未就绪（组合根尚未构建 persistence）时调用会得到
    结构化错误——Run 执行必然发生在组合根就绪之后，此分支仅为纵深防御。
    """
    descriptor = build_update_draft_descriptor()

    async def _update_draft(
        draft_id: str, fields: Mapping[str, Any],
        actor_user_id: str | None = None,
        selected_heritage_ids: list[str] | None = None,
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
        if not isinstance(fields, Mapping) or (not fields and selected_heritage_ids is None):
            raise HarnessRuntimeError.from_error(
                code=ErrorCode.VALIDATION_ERROR, message="fields 必须是非空对象",
            )
        if actor_user_id is None:
            raise HarnessRuntimeError.from_error(
                code=ErrorCode.VALIDATION_ERROR, message="缺少执行身份，无法更新草稿",
            )
        current = store.get(draft_id, actor_user_id)
        fields = _normalize_numeric_fields(fields)
        _validate_explicit_fields(fields, execution_context, current=current)
        updates = [
            {"field": field, "value": value, "source": "user_input"}
            for field, value in fields.items()
        ]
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
        return {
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
        }},
        timeout_seconds=10,
        # create-or-get 幂等：同会话重复调用返回同一草稿。
        idempotent=True,
    )


def build_start_planning_tool(
    store_resolver: Callable[[], Any],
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
        if fields:
            # 两个分支（新建/既有草稿）必须看到同一份归一化值：否则
            # `2人` 在新草稿可用、在既有草稿被领域严格校验拒绝。
            fields = _normalize_numeric_fields(fields)
            current = None
            get_by_thread = getattr(store, "get_by_thread", None)
            if callable(get_by_thread):
                try:
                    current = get_by_thread(thread_id, actor_user_id)
                except Exception:  # noqa: BLE001 — 既有稿查询失败时按新建严格校验
                    current = None
            _validate_explicit_fields(fields, execution_context, current=current)
        draft = TravelPlanningCoordinator.create_draft(
            draft_id=new_draft_id(), thread_id=thread_id,
            actor_user_id=actor_user_id,
            favorites=(execution_favorites(execution_context, actor_user_id)
                       if execution_context is not None else ()),
            selected_ids=(), today=date.today(),
        )
        if fields:
            try:
                draft = TravelPlanningCoordinator.apply_updates(draft, [
                    {'field': key, 'value': value, 'source': 'user_input'}
                    for key, value in fields.items()
                ])
            except FieldSpecError as error:
                raise HarnessRuntimeError.from_error(code=ErrorCode.VALIDATION_ERROR, message=str(error)) from None
        stored, created = store.create_or_get(draft, actor_user_id)
        if not created and fields:
            # 既有草稿：create_or_get 返回旧稿，不能静默丢掉本次 fields。
            # 只把值确实变化的字段写回；值相同则保持幂等（不白增版本）。
            pending = []
            for key, value in fields.items():
                try:
                    normalized = validate_controlled_field_value(key, value, "user_input")
                except FieldSpecError as error:
                    raise HarnessRuntimeError.from_error(
                        code=ErrorCode.VALIDATION_ERROR, message=str(error)) from None
                same_value = stored.requirements.value_of(key) == normalized
                needs_derived_count = (
                    key == "companion_group"
                    and stored.requirements.value_of("companion_count") is None
                )
                if same_value and not needs_derived_count:
                    continue
                pending.append({'field': key, 'value': value, 'source': 'user_input'})
            if pending:
                try:
                    updated = TravelPlanningCoordinator.apply_updates(stored, pending)
                except FieldSpecError as error:
                    raise HarnessRuntimeError.from_error(
                        code=ErrorCode.VALIDATION_ERROR, message=str(error)) from None
                stored = store.update(updated, expected_version=stored.version)
        readiness = compute_readiness(stored)
        return {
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

    return AsyncTool(descriptor=descriptor, func=_start_planning)



def build_favorites_descriptor() -> ToolDescriptor:
    return ToolDescriptor(
        name="get_favorites", description="读取当前用户的公开收藏项目，供推荐或选择。不能臆造收藏；不返回账户数据。",
        input_schema={"type": "object", "properties": {}}, timeout_seconds=10,
        idempotent=True,
    )


def build_favorites_tool() -> AsyncTool:
    async def read(actor_user_id=None, execution_context=None):
        rows = execution_favorites(execution_context, actor_user_id)
        return {"favorites": [{"heritage_id": r.heritage_id, "name": r.name,
                               "category": r.category, "region": r.region} for r in rows]}
    return AsyncTool(descriptor=build_favorites_descriptor(), func=read)
