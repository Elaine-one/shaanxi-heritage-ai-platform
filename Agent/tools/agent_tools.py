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
from Agent.domain.planning_draft.planning import (
    FIELD_ANSWER_FIELDS,
    FIELD_CHOICE_OPTIONS,
    FIELD_LABELS,
    FIELD_INPUT_VALUES,
    INTEREST_LABELS,
    critical_missing_labels,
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

_ASK_USER_DESCRIPTION = (
    "当你缺少继续推进所必需的信息（如出发地、行程天数、二选一的偏好）时，"
    "向用户提出结构化问题。**缺多个条件时用 questions 一次问 2-4 题**"
    "（一次中断、用户逐题作答后统一提交，比反复追问省时）；只缺一个条件时"
    "用 question。两种形态**二选一**，不要同时给。用户对话里已经给出的"
    "信息不得重复问。选项必须具体可点（如「西安市」「宝鸡市」，不是"
    "「A 地」）；开放问题给空 options 列表。多选题的答案将以「、」拼接"
    "返回给你。\n"
    "挑选非遗项目时可用 field=selected_heritage_ids、multi_select=true，"
    "选项从 get_favorites 的真实数据生成，严格使用『名称 · 类别 · 地区』，"
    "另提供『按我的收藏推荐』。系统仅绑定当前用户草稿里的真实项目，"
    "默认推荐与具体项目不可混选，不能用编造名称或 ID。\n"
    "选择『按我的收藏推荐』允许按偏好合理安排，不表示全部必去；"
    "不要求逐项勾选，也不按天数机械凑项目。\n"
    "**提问若对应某个规划字段，请用 field 参数声明该字段名**（取自："
    + _FIELD_MENU
    + "）——系统只自动记录能无歧义解析的单字段；须查看最新摘要，复合回答"
    "或未记录字段用 update_draft 补齐，不重复写已有值。\n"
    "系统能自动记录的字段："
    + "、".join(sorted(FIELD_ANSWER_FIELDS))
    + "。只有 plan_date 出发日期没有中文反查表，声明 field 也写不进草稿——"
    "**不要为它声明 field**；其余复合或未记录的答案由你解析后用 update_draft 写入。\n"
    "声明了 field 的枚举字段，options 请照下列标准说法给（用户点选后"
    "系统才对应得到受控取值）：\n"
    + _FIELD_OPTION_MENU
    + "\n- interests（主题偏好，可多选）："
    + " / ".join(INTEREST_LABELS.values())
    + "\n声明了 field 的数字字段（travel_days 行程天数 / companion_count "
    "同行人数），options 请用**纯数字**（如「3」「5」，不要写成「3天」"
    "「3 天左右」这类带单位或带不确定说法的形式）——非纯数字系统读不出"
    "具体值；用户提供复合回答时由你解析并调用 update_draft，不要重复追问。\n"
    "声明了 field 的文本字段（如 departure_location 出发地、budget_range"
    " 全程总预算范围），用户自由输入即可，options 可给常见取值或留空；"
    "预算「暂不确定」「不限制」「不安排预算」等照原话记录，不推断预算档位。\n"
    "同行人群与同行人数保留各自语义并做一致性约束：「一个人」「两人同行」"
    "选项会自动同步同行人数 1/2；用户已说清人数或人群时不要重复询问，"
    "两者矛盾会被拒绝并要求一并更正。"
)

_UPDATE_DRAFT_DESCRIPTION = (
    "当用户在对话中明确了规划条件的变更意图（如改出发地、改天数、"
    "换出行方式）时，把变更写入当前规划草稿。fields 是受控字段到新值的"
    "部分更新（一次可含多个字段）；字段名只能取自以下受控词表，不得"
    "自造同义字段：\n" + _FIELD_MENU + "\n"
    "受控值（必须使用值而非显示名）：\n"
    + "\n".join(f"- {key}: {', '.join(values)}" for key, values in FIELD_INPUT_VALUES.items())
    + "\n允许 fields={} 配合 selected_heritage_ids 更新用户明确选中的收藏。"
    "同行人群 companion_group 为 solo/couple（「一个人」「两人同行」）时会"
    "同步写入 companion_count 1/2；两个字段矛盾会被拒绝。预算等文本字段"
    "照用户原话记录（暂不确定、不限制等），不要自行推断档位。"
    "非法更新会被拒绝并返回原因。draft_id 使用系统引导文本中给出的当前草稿编号。"
    "不要在用户没有明确表达变更意图时调用本工具。"
)

_START_PLANNING_DESCRIPTION = (
    "当用户在对话中明确表达了要规划一段行程的意愿（如「帮我规划三天"
    "陕西非遗之旅」「想去西安玩几天」）时，为当前会话创建规划草稿。"
    "每个会话至多一份草稿：已存在时不重复创建，并把本次 fields 中尚未记录或"
    "有变化的字段合并进既有草稿（不新建会话）。用 fields 一次写入用户已明确的"
    "受控条件，自动纳入授权收藏；成功后询问尚缺的关键条件，条件齐备且用户要求"
    "排行程时继续查询、排稿并保存。后续对已有条件的修改优先用 update_draft。"
    "字段及取值词表：\n"
    + _FIELD_MENU + "\n受控值：\n"
    + "\n".join(f"- {key}: {', '.join(values)}" for key, values in FIELD_INPUT_VALUES.items())
    + "\n明确提供的日期用 plan_date（YYYY-MM-DD），优先于默认日期。"
    "用户只是在咨询非遗知识、赏鉴、历史等，并未"
    "表达出行意愿时，**不要**调用本工具。"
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
        critical_missing = critical_missing_labels(readiness)
        return {
            "ok": True,
            "draft_id": stored.draft_id,
            "version": stored.version,
            "status": getattr(stored.status, "value", str(stored.status)),
            "ready": readiness.ready,
            "critical_ready": not critical_missing,
            "critical_missing": list(critical_missing),
            "readiness_stage": "requirements_collected" if readiness.ready else "collecting_requirements",
            "summary": list(readiness.summary_lines),
            "missing": list(planning_missing_labels(readiness)),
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
        critical_missing = critical_missing_labels(readiness)
        return {
            "ok": True,
            "created": created,
            "draft_id": stored.draft_id,
            "version": stored.version,
            "status": getattr(stored.status, "value", str(stored.status)),
            "ready": readiness.ready,
            "critical_ready": not critical_missing,
            "critical_missing": list(critical_missing),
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
