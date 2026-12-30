# -*- coding: utf-8 -*-
"""交互式非遗旅行规划领域边界。

职责边界：
- ``PlanningDraft``：属于单一 actor + Thread 的结构化规划草稿（不可变值
  对象；全部嵌套值递归冻结）；持久化 owner 是 ``heritage_agent_v1``
  ``planning_drafts`` 表，每 Thread 至多一份草稿（UNIQUE）；
- ``TravelPlanningCoordinator``：草稿状态机与受控值校验的唯一领域门面；
  **不做路线生成、不调用模型、不读取账户/邮箱/Session/Cookie**；
- 偏好优先级：手动勾选（``manual``，提交序）> 其余收藏（``favorites``，
  heritage_id 升序）；``knowledge_fill`` 只作为候选层偏好词表，本模块
  不生成该类条目；路线可行性高于项目偏好，具体取舍由对话中的路线
  核查说明并经用户确认；
- 状态机二态：COLLECTING（信息收集）与 READY（关键条件齐备）互转，
  由字段修改后 readiness 派生（见 ``validate_status_transition``）；
  行程生成本身在对话工具内完成，草稿状态不承载生成生命周期；
- ``READY`` 最小条件：用户已明确出发地、行程天数、出行方式；
  同行人数、预算、偏好来源是建议项；
  日期非硬门槛（默认"明日"来源为 ``default``，可被对话覆盖）；
- 收藏数据只接受 allow-list 投影（``UserFavoriteEntry``）：稳定
  ``heritage-<非零整数>`` ID + 展示元数据；**不接受**用户名、邮箱、
  Cookie、完整业务行或任意客户端自报 ID。

依赖方向：``domain → core.contracts``（错误契约），不 import
Django ORM、业务数据访问层或 HTTP 层。
"""

from __future__ import annotations

import re
from datetime import date, timedelta
from enum import Enum
from typing import Any, Mapping, Sequence

from Agent.core.contracts import ErrorCode, utc_now
from Agent.core.contracts.immutable import freeze_immutable_value
from Agent.core.contracts import HarnessRuntimeError

__all__ = [
    "PlanningDraftStatus",
    "UserFavoriteEntry",
    "FavoritePreference",
    "PlanningRequirements",
    "PlanningReadiness",
    "PlanningChoiceCard",
    "PlanningDraft",
    "TravelPlanningCoordinator",
    "REQUIRED_FIELD_NAMES",
    "FIELD_LABELS",
    "FIELD_SOURCE_BASES",
    "INTEREST_LABELS",
    "HERITAGE_ID_PATTERN",
    "validate_heritage_id",
    "validate_status_transition",
    "validate_selection_input",
    "compute_readiness",
    "critical_missing_labels",
    "ready_or_collecting",
    "rebuild_preference_snapshot",
    "build_choice_cards",
    "render_planning_guidance",
    "render_no_draft_guidance",
    "default_plan_date",
]


# ── 稳定 heritage identity 与词表 ────────────────────────────────────────

HERITAGE_ID_PATTERN = re.compile(r"^heritage-[1-9][0-9]{0,9}$")
"""知识库稳定 heritage identity（``heritage-<业务主键>`` 派生格式）。
不属于 canonical ``validate_id`` UUID 词表，规划域专用校验。"""


def validate_heritage_id(value: str) -> str:
    """校验 heritage identity 格式（fail-closed；不泄露具体失败原因细节）。"""
    if not isinstance(value, str) or not HERITAGE_ID_PATTERN.match(value):
        raise HarnessRuntimeError.from_error(
            code=ErrorCode.VALIDATION_ERROR,
            message="非遗项目 ID 格式不合法",
        )
    return value


class PlanningDraftStatus(str, Enum):
    """规划草稿状态机词表（二态）。

    COLLECTING（关键条件未齐）与 READY（关键条件齐备）互转，由字段
    修改后的 readiness 派生；行程生成在对话内完成，不再有独立的
    生成/候选生命周期状态。
    """

    COLLECTING = "collecting"
    READY = "ready"



# 合法状态转移表（fail-closed；未列出的转移均拒绝）。
_ALLOWED_STATUS_TRANSITIONS: Mapping[PlanningDraftStatus,
                                     frozenset[PlanningDraftStatus]] = {
    PlanningDraftStatus.COLLECTING: frozenset({PlanningDraftStatus.READY}),
    PlanningDraftStatus.READY: frozenset({PlanningDraftStatus.COLLECTING}),
}


def validate_status_transition(
    current: PlanningDraftStatus, target: PlanningDraftStatus,
) -> None:
    """校验草稿状态转移（fail-closed；非法转移均拒绝，不静默纠正）。"""
    if not isinstance(current, PlanningDraftStatus) or not isinstance(
        target, PlanningDraftStatus
    ):
        raise HarnessRuntimeError.from_error(
            code=ErrorCode.VALIDATION_ERROR, message="草稿状态不合法",
        )
    if target not in _ALLOWED_STATUS_TRANSITIONS[current]:
        raise HarnessRuntimeError.from_error(
            code=ErrorCode.VALIDATION_ERROR, message="草稿状态转移不合法",
        )


# ── 受控字段词表（服务端唯一 schema owner） ──────────────────────────────

FIELD_LABELS: Mapping[str, str] = {
    "time_windows": "每日限定时段",
    "self_arranged": "自行解决事项",
    "experience_request": "具体体验意向",
    "departure_location": "出发地",
    "destination": "目的地",
    "travel_days": "行程天数",
    "travel_mode": "出行方式",
    "budget_range": "全程总预算范围",
    "companion_group": "同行人群",
    "budget_tier": "预算档位",
    "companion_count": "同行人数",
    "pace": "节奏偏好",
    "interests": "主题偏好",
    "heritage_interests": "具体非遗项目兴趣",
    "special_requests": "特殊限制",
    "plan_date": "出发日期",
}

#: budget_range 的受控「暂不确定」说法（ask_user 提示词约定值）。
BUDGET_UNSPECIFIED_VALUES = frozenset({
    "暂不确定", "不确定", "未定", "待定", "还没想好", "未知",
})


def budget_value_is_unspecified(value: Any) -> bool:
    """预算文本字段是否没有具体取值（缺失或受控的未定说法）。"""
    text = str(value or "").strip()
    return not text or text in BUDGET_UNSPECIFIED_VALUES


_ENUM_FIELDS: Mapping[str, frozenset[str]] = {
    "travel_mode": frozenset(
        {"self_driving", "public_transport", "charter", "taxi", "undecided"}
    ),
    "companion_group": frozenset(
        {"solo", "couple", "family", "friends", "group"}
    ),
    "budget_tier": frozenset(
        {"economy", "standard", "comfort", "premium"}
    ),
    "pace": frozenset({"relaxed", "balanced", "intensive"}),
}

_INTEREST_VALUES = frozenset(
    {
        "deep_experience", "family_friendly", "photography", "food",
        "crafts", "performance", "history",
    }
)

#: interests 值 → 展示标签（摘要行必须显示中文标签，不能漏出 raw 值 "food"）。
#: 仅用于展示；词表本身（FIELD_INPUT_VALUES）保持英文稳定键。
_INTEREST_LABELS: Mapping[str, str] = {
    "deep_experience": "深度体验",
    "family_friendly": "亲子出行",
    "photography": "摄影",
    "food": "美食",
    "crafts": "手作工艺",
    "performance": "演艺演出",
    "history": "历史人文",
}

#: 公开只读别名：工具描述渲染选项标签时复用唯一词表，不复制第二份文案。
INTEREST_LABELS: Mapping[str, str] = _INTEREST_LABELS

#: 答案反查：受控值本身与标准中文标签都映射到稳定值。
_INTEREST_VALUE_BY_LABEL: Mapping[str, str] = {
    **{value: value for value in _INTEREST_VALUES},
    **{label: value for value, label in _INTEREST_LABELS.items()},
}

#: 「一个人」明确人数；「情侣/夫妻」表示同行关系（对应 2 人），
#: 「两人同行」只是人数描述，不能自动当成情侣关系。
_COMPANION_GROUP_COUNTS: Mapping[str, int] = {"solo": 1, "couple": 2}

FIELD_INPUT_VALUES = freeze_immutable_value({
    **{field: tuple(sorted(values)) for field, values in _ENUM_FIELDS.items()},
    'interests': tuple(sorted(_INTEREST_VALUES)),
})


#: 建议收集的规划条件（固定展示/缺失顺序）。其中仅 _CRITICAL_ROUTE_FIELDS
#: 阻塞就绪；同行人数、预算范围、偏好来源是非关键项，未定不阻塞规划推进。
#: 预算“不确定/不限制/暂不想提供”等按用户原话记录，不代表引擎已核算费用。
_REQUIRED_FIELD_NAMES: tuple[str, ...] = (
    "departure_location", "travel_days", "travel_mode", "companion_count",
    "budget_range",
)

#: 决定**具体路线与排程**的关键条件。缺失时必须先确认，不能用默认假设
#: 批量测路线或先交完整稿；人数/预算等软条件不阻塞。
_CRITICAL_ROUTE_FIELDS: tuple[str, ...] = (
    "departure_location", "travel_days", "travel_mode",
)


def critical_missing_labels(readiness: PlanningReadiness) -> tuple[str, ...]:
    """可继续询问的关键条件标签（出发地/天数/出行方式）。"""
    return tuple(FIELD_LABELS[field] for field in readiness.pending_fields
                 if field in _CRITICAL_ROUTE_FIELDS)

#: 摘要行顺序（含非必填字段）：非必填字段一旦有值仍应出现在摘要里，
#: 不因改为按需补充而从摘要中消失。
_SUMMARY_FIELD_ORDER: tuple[str, ...] = _REQUIRED_FIELD_NAMES + (
    "companion_group", "budget_tier", "pace", "interests",
    "destination", "heritage_interests", "experience_request", "time_windows",
    "self_arranged", "special_requests", "plan_date",
)

REQUIRED_FIELD_NAMES = _REQUIRED_FIELD_NAMES

_TEXT_MAX_LENGTHS: Mapping[str, int] = {
    "departure_location": 50,
    "destination": 100,
    "budget_range": 80,
    "special_requests": 200,
    "experience_request": 200,
}

#: 具体非遗项目兴趣是开放文本数组：不复制固定词表（项目名由用户说出），
#: 但条目数、逐项长度与去重必须受控，避免把整段话塞进一个字段。
_HERITAGE_INTERESTS_MAX_ITEMS = 10
_HERITAGE_INTERESTS_ITEM_MAX_LENGTH = 40

_INT_RANGES: Mapping[str, tuple[int, int]] = {
    "travel_days": (1, 15),
    "companion_count": (1, 50),
}

#: 字段来源词表。``inferred`` 只能由服务端/工具内部产生（模型工具层把
#: 无用户明确证据的值自动降级为 inferred，并在摘要标注"系统推测"）；
#: API 客户端仍只能提交 ``user_input`` / ``choice_card``。
_FIELD_SOURCES = frozenset(
    {"user_input", "choice_card", "default", "inferred"})

#: 用户明确来源：只有这两类代表"用户决定"；低来源（default/inferred）
#: 永不覆盖它们。
_CONFIRMED_SOURCES = frozenset({"user_input", "choice_card"})
#: 服务端产生来源：优先级低于用户明确来源（见 ``with_update``）。
_SERVER_SOURCES = frozenset({"default", "inferred"})

#: ``inferred`` 条目可选 ``basis`` 的受控词表（短字符串；仅 inferred 使用，
#: 记录推测依据，供摘要与否定清除按依据定位）。API 客户端不能提交
#: inferred；模型经工具 ``assumptions`` 显式声明推测时也受此词表约束。
FIELD_SOURCE_BASES = frozenset({
    "weekend_range",     # 按"找个周末"类周末意图推断（下一完整周末）
    "relative_day",      # 按今天/明天/周X 等相对日期推断
    "day_range",         # 按"3到5天"类天数范围推断
    "model_assumption",  # 模型常识假设（用户原话无对应证据）
})

_DATE_PATTERN = re.compile(r"^\d{4}-\d{2}-\d{2}$")


class FieldSpecError(ValueError):
    """受控字段值不合法（value 类/枚举/范围/长度/来源越界）。"""


def _validate_field_value(field: str, value: Any, source: str) -> Any:
    """按字段 spec 校验单个受控值（确定性；不清洗不猜测）。

    ``plan_date`` 接受 ISO ``yyyy-mm-dd``（``default`` 来源只能由服务端
    在创建草稿时写入，客户端提交均拒绝）。
    """
    if field not in FIELD_LABELS:
        raise FieldSpecError(f"未知字段: {field}")
    if source not in _FIELD_SOURCES:
        raise FieldSpecError(f"字段来源不合法: {field}")
    if source == "default" and field != "plan_date":
        raise FieldSpecError(f"default 来源仅适用于 plan_date: {field}")

    if field in _ENUM_FIELDS:
        if not isinstance(value, str) or value not in _ENUM_FIELDS[field]:
            raise FieldSpecError(f"字段取值不在受控词表内: {field}")
        return value

    if field in {"time_windows", "self_arranged"}:
        from Agent.domain.itinerary.visit_scope import VisitScope, VisitWindow

        values = (value,) if isinstance(value, str) else value
        if (not isinstance(values, (list, tuple)) or not 1 <= len(values) <= 30
                or any(not isinstance(v, str) or len(v) > 20 for v in values)):
            raise FieldSpecError(f"{field} 需要非空短文本列表")
        if field == "self_arranged":
            try:
                return VisitScope(self_arranged=tuple(dict.fromkeys(values))).self_arranged
            except ValueError:
                raise FieldSpecError("自理项仅可选往返、餐饮、住宿") from None
        try:
            windows = sorted((VisitWindow.parse(v) for v in values),
                             key=lambda w: (w.day, w.start))
        except ValueError:
            raise FieldSpecError("限定时段须如 1@09:00-12:30，按行程第几天编号") from None
        if any(a.day == b.day and a.end > b.start for a, b in zip(windows, windows[1:])):
            raise FieldSpecError("同日限定时段不能重叠")
        return tuple(w.label() for w in windows)

    if field == "interests":
        if isinstance(value, str):
            values: tuple[str, ...] = (value,)
        elif isinstance(value, (list, tuple)):
            values = tuple(value)
        else:
            raise FieldSpecError(f"字段值类型不合法: {field}")
        if not values:
            raise FieldSpecError(f"字段取值不能为空: {field}")
        if len(values) != len(set(values)):
            raise FieldSpecError(f"字段取值重复: {field}")
        for item in values:
            if not isinstance(item, str) or item not in _INTEREST_VALUES:
                raise FieldSpecError(f"字段取值不在受控词表内: {field}")
        return values

    if field == "heritage_interests":
        # 开放文本数组：用户明确说出的项目名原样记录（strip 后），不映射到
        # 枚举 ID，也不凭收藏补全；字符串按单项归一，其余走数组校验。
        if isinstance(value, str):
            values: tuple[Any, ...] = (value,)
        elif isinstance(value, (list, tuple)):
            values = tuple(value)
        else:
            raise FieldSpecError(f"字段值类型不合法: {field}")
        if not values:
            raise FieldSpecError(f"字段取值不能为空: {field}")
        if len(values) > _HERITAGE_INTERESTS_MAX_ITEMS:
            raise FieldSpecError(
                f"字段取值超过 {_HERITAGE_INTERESTS_MAX_ITEMS} 项: {field}")
        cleaned: list[str] = []
        for item in values:
            if not isinstance(item, str):
                raise FieldSpecError(f"字段值类型不合法: {field}")
            name = item.strip()
            if not name or len(name) > _HERITAGE_INTERESTS_ITEM_MAX_LENGTH:
                raise FieldSpecError(f"字段取值长度不合法: {field}")
            if name in cleaned:
                raise FieldSpecError(f"字段取值重复: {field}")
            cleaned.append(name)
        return tuple(cleaned)

    if field in _INT_RANGES:
        # 严格 int（API 契约：非法类型走 422 不静默）；模型工具层的
        # 数字/单位/中文数字归一在 agent_tools 归一后写入。
        if isinstance(value, bool) or not isinstance(value, int):
            raise FieldSpecError(f"字段值类型不合法: {field}（{field} 为数字字段，"
                                 "请传数字，例如 2 或 2人）")
        low, high = _INT_RANGES[field]
        if not low <= value <= high:
            raise FieldSpecError(f"字段取值超出范围: {field}")
        return value

    if field == "plan_date":
        if not isinstance(value, str) or not _DATE_PATTERN.match(value):
            raise FieldSpecError(f"日期格式须为 yyyy-mm-dd: {field}")
        try:
            date.fromisoformat(value)
        except ValueError as exc:
            raise FieldSpecError(f"日期不合法: {field}") from exc
        return value

    # 文本字段：strip 后非空、长度受限、剥离控制字符。
    if not isinstance(value, str):
        raise FieldSpecError(f"字段值类型不合法: {field}")
    cleaned = "".join(ch for ch in value if ch.isprintable()).strip()
    if field in {"departure_location", "destination", "experience_request"} and not cleaned:
        raise FieldSpecError(f"字段取值不能为空: {field}")
    if len(cleaned) > _TEXT_MAX_LENGTHS[field]:
        raise FieldSpecError(f"字段文本超长: {field}")
    return cleaned


def default_plan_date(today: date) -> str:
    """默认出发日期 = 明日（ISO）。可追踪：草稿记录来源 ``default``。"""
    return (today + timedelta(days=1)).isoformat()


def _validate_basis(source: str, basis: Any) -> str:
    """``basis`` 仅允许出现在 ``inferred`` 条目且取值受控。"""
    if source != "inferred":
        raise FieldSpecError("basis 仅适用于 inferred 来源")
    if (not isinstance(basis, str) or not basis
            or len(basis) > 40 or not re.fullmatch(r"[a-z][a-z0-9_]*", basis)
            or basis not in FIELD_SOURCE_BASES):
        raise FieldSpecError("推测依据（basis）不在受控词表内")
    return basis


def validate_controlled_field_value(field: str, value: Any, source: str) -> Any:
    """受控字段值校验（唯一 schema owner 的公共入口）。

    供对话建议解析等模块复用，避免旁路自建第二套词表；校验语义与
    ``PlanningRequirements.with_update`` 完全一致。
    """
    return _validate_field_value(field, value, source)


# ── 收藏投影与偏好 ───────────────────────────────────────────────────────

class UserFavoriteEntry:
    """收藏 allow-list 投影（provider 返回；冻结语义）。

    字段仅限：稳定 heritage identity、展示元数据、可公开状态；不含
    用户资料、账户、完整业务行。``is_public=False`` 的条目不得进入
    手动勾选验证（fail-closed）。
    """

    __slots__ = ("heritage_id", "name", "category", "region",
                 "image_ref", "is_public")

    def __init__(self, *, heritage_id: str, name: str, category: str,
                 region: str, image_ref: str | None, is_public: bool) -> None:
        validate_heritage_id(heritage_id)
        if not isinstance(name, str) or not name.strip():
            raise HarnessRuntimeError.from_error(
                code=ErrorCode.VALIDATION_ERROR, message="收藏项目名称缺失",
            )
        object.__setattr__(self, "heritage_id", heritage_id)
        object.__setattr__(self, "name", name.strip())
        object.__setattr__(self, "category", category if isinstance(category, str) else "")
        object.__setattr__(self, "region", region if isinstance(region, str) else "")
        object.__setattr__(self, "image_ref",
                           image_ref if isinstance(image_ref, str) and image_ref else None)
        object.__setattr__(self, "is_public", bool(is_public))

    def __setattr__(self, name: str, value: Any) -> None:  # noqa: D105
        raise AttributeError("UserFavoriteEntry 是不可变值对象")

    def __delattr__(self, name: str) -> None:  # noqa: D105
        raise AttributeError("UserFavoriteEntry 是不可变值对象")

    def __eq__(self, other: Any) -> bool:
        return isinstance(other, UserFavoriteEntry) and all(
            getattr(self, slot) == getattr(other, slot)
            for slot in self.__slots__
        )

    def __hash__(self) -> int:
        return hash((self.heritage_id, self.name, self.category,
                     self.region, self.image_ref, self.is_public))

    def __repr__(self) -> str:
        return (f"UserFavoriteEntry(heritage_id={self.heritage_id!r}, "
                f"name={self.name!r})")


class FavoritePreference:
    """草稿内偏好条目（不可变；``manual`` 优先级高于 ``favorites``）。

    ``position``：manual = 用户提交序（0 起）；favorites = heritage_id
    升序位次。展示排序：manual 先、同级按 position。
    """

    __slots__ = ("heritage_id", "name", "category", "region", "image_ref",
                 "priority", "position")

    def __init__(self, *, heritage_id: str, name: str, category: str,
                 region: str, image_ref: str | None, priority: str,
                 position: int) -> None:
        validate_heritage_id(heritage_id)
        if priority not in ("manual", "favorites"):
            raise HarnessRuntimeError.from_error(
                code=ErrorCode.VALIDATION_ERROR, message="偏好优先级不合法",
            )
        if isinstance(position, bool) or not isinstance(position, int) or position < 0:
            raise HarnessRuntimeError.from_error(
                code=ErrorCode.VALIDATION_ERROR, message="偏好位次不合法",
            )
        object.__setattr__(self, "heritage_id", heritage_id)
        object.__setattr__(self, "name", name)
        object.__setattr__(self, "category", category)
        object.__setattr__(self, "region", region)
        object.__setattr__(self, "image_ref", image_ref)
        object.__setattr__(self, "priority", priority)
        object.__setattr__(self, "position", position)

    def __setattr__(self, name: str, value: Any) -> None:  # noqa: D105
        raise AttributeError("FavoritePreference 是不可变值对象")

    def __delattr__(self, name: str) -> None:  # noqa: D105
        raise AttributeError("FavoritePreference 是不可变值对象")

    def as_public_dict(self) -> dict[str, Any]:
        """前端展示投影（allow-list；不含任何账户/会话信息）。"""
        return {
            "heritage_id": self.heritage_id,
            "name": self.name,
            "category": self.category,
            "region": self.region,
            "image_ref": self.image_ref,
            "priority": self.priority,
            "position": self.position,
        }

    def __eq__(self, other: Any) -> bool:
        return isinstance(other, FavoritePreference) and all(
            getattr(self, slot) == getattr(other, slot)
            for slot in self.__slots__
        )

    def __hash__(self) -> int:
        return hash((self.heritage_id, self.priority, self.position))

    def __repr__(self) -> str:
        return (f"FavoritePreference(heritage_id={self.heritage_id!r}, "
                f"priority={self.priority!r})")


def _sorted_preferences(
    entries: Sequence[UserFavoriteEntry], *, priority: str,
) -> tuple[FavoritePreference, ...]:
    """从 allow-list 投影构造偏好列表（确定性稳定排序）。

    manual = 投影给定顺序（提交序）；favorites = heritage_id 升序。
    """
    if priority == "manual":
        ordered = list(entries)
    else:
        ordered = sorted(entries, key=lambda e: e.heritage_id)
    return tuple(
        FavoritePreference(
            heritage_id=e.heritage_id, name=e.name, category=e.category,
            region=e.region, image_ref=e.image_ref, priority=priority,
            position=index,
        )
        for index, e in enumerate(ordered)
    )


def validate_selection_input(
    selected_ids: Sequence[str],
    favorites: Sequence[UserFavoriteEntry],
) -> tuple[UserFavoriteEntry, ...]:
    """逐项验证手动勾选：格式 → 属于当前用户收藏 → 公开可用 → 去重保序。

    任何一项失败整体拒绝（fail-closed，不部分接受）；错误文案固定，
    不泄露收藏库其他条目或内部细节。
    """
    by_id: dict[str, UserFavoriteEntry] = {}
    for entry in favorites:
        if entry.heritage_id not in by_id:
            by_id[entry.heritage_id] = entry
    seen: list[str] = []
    result: list[UserFavoriteEntry] = []
    for raw in selected_ids:
        heritage_id = validate_heritage_id(raw)
        if heritage_id in seen:
            raise HarnessRuntimeError.from_error(
                code=ErrorCode.VALIDATION_ERROR,
                message="手动选择存在重复项",
            )
        entry = by_id.get(heritage_id)
        if entry is None:
            raise HarnessRuntimeError.from_error(
                code=ErrorCode.VALIDATION_ERROR,
                message="所选项目不在当前用户收藏中",
            )
        if not entry.is_public:
            raise HarnessRuntimeError.from_error(
                code=ErrorCode.VALIDATION_ERROR,
                message="所选项目当前不可用",
            )
        seen.append(heritage_id)
        result.append(entry)
    return tuple(result)


# ── PlanningRequirements / Readiness / ChoiceCard / Draft ────────────────

class PlanningRequirements:
    """已收集字段及其来源（不可变值对象；仅存已设置字段）。

    ``entries``：``{field: {"value": …, "source": user_input|choice_card|
    default|inferred}}``；``inferred`` 条目可附带可选 ``basis``（推测依据，
    见 ``FIELD_SOURCE_BASES``）；更新即产生新实例，不改原对象（草稿版本
    链语义）。存量存储条目可能没有 ``basis``（``from_storage`` 兼容读取）。

    ``deferred``：用户明确「暂不定」的字段集合（单一状态源存于此）。不变量：deferred 字段**无** entries
    条目（defer 时清除既有条目）；inferred/default 不得写入 deferred
    字段（``with_update`` 拦截）；任何显式来源（user_input/choice_card）
    写入自动移出 deferred；``withdraw`` 经 ``with_field_cleared`` 移除
    条目并移出 deferred（任意 source 均可清——这是显式用户撤回）。
    就绪判定无需感知 deferred：暂置字段无条目，自然按 missing 计入
    阻塞；摘要与引导文案在各自呈现层读取该集合，不在本类注入。
    """

    __slots__ = ("_entries", "_deferred")

    def __init__(self, entries: Mapping[str, Any] | None = None,
                 deferred: frozenset[str] | None = None) -> None:
        checked: dict[str, dict[str, Any]] = {}
        for field, payload in (entries or {}).items():
            if not isinstance(payload, Mapping):
                raise HarnessRuntimeError.from_error(
                    code=ErrorCode.VALIDATION_ERROR,
                    message="字段记录结构不合法",
                )
            keys = set(payload)
            if (not {"value", "source"} <= keys
                    or keys - {"value", "source", "basis"}):
                raise HarnessRuntimeError.from_error(
                    code=ErrorCode.VALIDATION_ERROR,
                    message="字段记录结构不合法",
                )
            value = _validate_field_value(field, payload["value"], payload["source"])
            entry: dict[str, Any] = {"value": value, "source": payload["source"]}
            basis = payload.get("basis")
            if basis is not None:
                _validate_basis(payload["source"], basis)
                entry["basis"] = basis
            checked[field] = entry
        deferred_set = self._checked_deferred(deferred, checked)
        object.__setattr__(self, "_entries", freeze_immutable_value(checked))
        object.__setattr__(self, "_deferred", deferred_set)

    @staticmethod
    def _checked_deferred(deferred: frozenset[str] | None,
                          entries: Mapping[str, Any]) -> frozenset[str]:
        """校验 deferred 形态（fail-closed；存储形状违规同既有风格）。"""
        if deferred is None:
            return frozenset()
        if isinstance(deferred, str) or not isinstance(
                deferred, (set, frozenset, list, tuple)):
            raise HarnessRuntimeError.from_error(
                code=ErrorCode.VALIDATION_ERROR,
                message="暂置字段集合结构不合法",
            )
        for field in deferred:
            if not isinstance(field, str) or field not in FIELD_LABELS:
                raise HarnessRuntimeError.from_error(
                    code=ErrorCode.VALIDATION_ERROR,
                    message="暂置字段名不合法",
                )
            if field in entries:
                raise HarnessRuntimeError.from_error(
                    code=ErrorCode.VALIDATION_ERROR,
                    message="暂置字段不得同时存在条目",
                )
        return frozenset(deferred)

    def __setattr__(self, name: str, value: Any) -> None:  # noqa: D105
        raise AttributeError("PlanningRequirements 是不可变值对象")

    def __delattr__(self, name: str) -> None:  # noqa: D105
        raise AttributeError("PlanningRequirements 是不可变值对象")

    @property
    def entries(self) -> Mapping[str, Any]:
        return self._entries  # type: ignore[return-value]

    @property
    def deferred(self) -> frozenset[str]:
        """用户明确「暂不定」的字段集合（只读）。"""
        return self._deferred

    def value_of(self, field: str) -> Any:
        payload = self._entries.get(field)
        return payload["value"] if payload else None

    def source_of(self, field: str) -> str | None:
        payload = self._entries.get(field)
        return payload["source"] if payload else None

    def with_update(self, field: str, value: Any, source: str,
                    basis: str | None = None) -> "PlanningRequirements":
        """单字段更新（返回新实例；低来源永不覆盖用户明确来源/暂置）。

        覆盖优先级：``user_input`` / ``choice_card`` 是用户决定，
        ``default`` / ``inferred``（系统建议/推测）永不覆盖它们，也永不
        写入 deferred 字段（用户明确「暂不定」）——用户新
        的明确值可覆盖推断并自动移出 deferred，系统推测只能在无用户
        明确值且未暂置时补充。
        """
        if basis is not None:
            _validate_basis(source, basis)
        existing = self._entries.get(field)
        if (existing is not None and source in _SERVER_SOURCES
                and existing["source"] in _CONFIRMED_SOURCES):
            return self
        if source in _SERVER_SOURCES and field in self._deferred:
            return self  # 推断/默认不得进入暂置字段（非法状态转换=0）
        checked = _validate_field_value(field, value, source)
        merged = dict(self._entries)
        entry: dict[str, Any] = {"value": checked, "source": source}
        if basis is not None:
            entry["basis"] = basis
        merged[field] = entry
        if source in _CONFIRMED_SOURCES and field in self._deferred:
            # 用户给出明确值 = 改主意了：写入并移出 deferred。
            return PlanningRequirements(
                merged, deferred=self._deferred - {field})
        # 其余字段的更新不得丢失既有暂置集合（暂置只随字段条目变化）。
        return PlanningRequirements(merged, deferred=self._deferred)

    def without_field(self, field: str) -> "PlanningRequirements":
        """移除字段记录（返回新实例；字段不存在时返回原对象）。

        供"用户否定推断"路径清除 ``inferred`` 条目（如否定周末建议后
        清掉 inferred 的 plan_date/travel_days）；不删除用户明确输入。
        用户显式撤回（含任意 source 与移出 deferred）走
        :meth:`with_field_cleared`。
        """
        if field not in self._entries:
            return self
        if self._entries[field].get("source") != "inferred":
            return self  # 用户明确输入/默认值不能经内部清除路径删除
        merged = dict(self._entries)
        del merged[field]
        return PlanningRequirements(merged, deferred=self._deferred)

    def with_field_cleared(self, field: str) -> "PlanningRequirements":
        """用户显式撤回：移除条目（任意 source）并移出 deferred。

        与 :meth:`without_field` 的差异：这是用户明确撤回路径（withdraw
        命题 quote 命中后由上层调用），不受「仅 inferred 可清」限制，
        同时清 deferred 标记；字段既无条目也未暂置时幂等返回原对象。
        """
        if field not in FIELD_LABELS:
            raise FieldSpecError(f"未知字段: {field}")
        if field not in self._entries and field not in self._deferred:
            return self
        merged = dict(self._entries)
        merged.pop(field, None)
        return PlanningRequirements(merged, deferred=self._deferred - {field})

    def with_deferred(self, field: str) -> "PlanningRequirements":
        """标记字段暂置（用户明确「先不定」）：清除既有条目并加入集合。

        不变量：deferred 字段无 entries 条目；inferred/
        default 后续不得写入（``with_update`` 拦截）；显式写入自动移出。
        已暂置时幂等返回原对象。
        """
        if field not in FIELD_LABELS:
            raise FieldSpecError(f"未知字段: {field}")
        if field in self._deferred:
            return self
        merged = dict(self._entries)
        merged.pop(field, None)
        return PlanningRequirements(merged, deferred=self._deferred | {field})

    def as_storage_dict(self) -> dict[str, Any]:
        """持久化投影（JSON 安全；unfreeze 后的结构；basis 仅 inferred 有）。

        deferred 为空时写 ``{field: entry}`` 平铺形（与存量草稿同形）；
        非空时写 ``{"entries": {field: entry}, "deferred": [field…]}``
        （字段名排序稳定）。``from_storage`` 兼容读取两种存储格式，
        避免存量草稿丢失字段或暂置状态。
        """
        projected: dict[str, Any] = {}
        for field, payload in self._entries.items():
            entry = {"value": payload["value"], "source": payload["source"]}
            if payload.get("basis") is not None:
                entry["basis"] = payload["basis"]
            projected[field] = entry
        if not self._deferred:
            return projected
        return {"entries": projected, "deferred": sorted(self._deferred)}

    @classmethod
    def from_storage(cls, data: Mapping[str, Any]) -> "PlanningRequirements":
        if not isinstance(data, Mapping):
            raise HarnessRuntimeError.from_error(
                code=ErrorCode.VALIDATION_ERROR, message="字段记录结构不合法",
            )
        if "entries" in data:
            # 新形：{"entries": {...}, "deferred": [...]}；deferred 键可缺省。
            entries = data.get("entries")
            if not isinstance(entries, Mapping):
                raise HarnessRuntimeError.from_error(
                    code=ErrorCode.VALIDATION_ERROR,
                    message="字段记录结构不合法",
                )
            deferred = data.get("deferred")
            if deferred is None:
                deferred = ()
            if isinstance(deferred, str) or not isinstance(
                    deferred, (list, tuple, set, frozenset)):
                raise HarnessRuntimeError.from_error(
                    code=ErrorCode.VALIDATION_ERROR,
                    message="暂置字段集合结构不合法",
                )
            return cls(dict(entries), deferred=frozenset(deferred))
        # 旧形（存量草稿为纯 entries 映射）：照旧解析。
        return cls(dict(data))

    def __eq__(self, other: Any) -> bool:
        return isinstance(other, PlanningRequirements) and (
            self._entries == other._entries
            and self._deferred == other._deferred
        )

    def __hash__(self) -> int:  # pragma: no cover - 语义完整性
        return hash((tuple(sorted(self._entries)),
                     tuple(sorted(self._deferred))))

    def __repr__(self) -> str:
        suffix = f", deferred={sorted(self._deferred)}" if self._deferred else ""
        return f"PlanningRequirements(fields={sorted(self._entries)}{suffix})"


class PlanningReadiness:
    """就绪判定结果（不可变；用户可见摘要不含内部细节）。"""

    __slots__ = ("ready", "missing_fields", "missing_labels", "deferred",
                 "has_preference_source", "summary_lines")

    def __init__(self, *, ready: bool, missing_fields: Sequence[str],
                 missing_labels: Sequence[str], has_preference_source: bool,
                 summary_lines: Sequence[str], deferred: frozenset[str] = frozenset()) -> None:
        object.__setattr__(self, "ready", bool(ready))
        object.__setattr__(self, "missing_fields", tuple(missing_fields))
        object.__setattr__(self, "missing_labels", tuple(missing_labels))
        object.__setattr__(self, "deferred", frozenset(deferred))
        object.__setattr__(self, "has_preference_source", bool(has_preference_source))
        object.__setattr__(self, "summary_lines", tuple(summary_lines))

    @property
    def pending_fields(self) -> tuple[str, ...]:
        """可提示补充的字段。暂置不解除关键条件的就绪限制。"""
        return tuple(field for field in self.missing_fields if field not in self.deferred)

    def __setattr__(self, name: str, value: Any) -> None:  # noqa: D105
        raise AttributeError("PlanningReadiness 是不可变值对象")

    def __delattr__(self, name: str) -> None:  # noqa: D105
        raise AttributeError("PlanningReadiness 是不可变值对象")

    def __eq__(self, other: Any) -> bool:
        return isinstance(other, PlanningReadiness) and all(
            getattr(self, slot) == getattr(other, slot)
            for slot in self.__slots__
        )

    def __hash__(self) -> int:
        return hash((self.ready, self.missing_fields, self.has_preference_source))

    def __repr__(self) -> str:
        return f"PlanningReadiness(ready={self.ready})"


class PlanningChoiceCard:
    """受控前端选择卡（服务端目录生成；前端只提交受控值）。"""

    __slots__ = ("card_id", "kind", "field", "prompt", "options",
                 "allow_multiple")

    def __init__(self, *, card_id: str, kind: str, field: str | None,
                 prompt: str, options: Sequence[Mapping[str, str]],
                 allow_multiple: bool = False) -> None:
        if kind not in ("enum", "favorites", "custom"):
            raise HarnessRuntimeError.from_error(
                code=ErrorCode.VALIDATION_ERROR, message="卡片类型不合法",
            )
        object.__setattr__(self, "card_id", card_id)
        object.__setattr__(self, "kind", kind)
        object.__setattr__(self, "field", field)
        object.__setattr__(self, "prompt", prompt)
        object.__setattr__(self, "options", tuple(
            {"value": str(o["value"]), "label": str(o["label"])}
            for o in options
        ))
        object.__setattr__(self, "allow_multiple", bool(allow_multiple))

    def __setattr__(self, name: str, value: Any) -> None:  # noqa: D105
        raise AttributeError("PlanningChoiceCard 是不可变值对象")

    def __delattr__(self, name: str) -> None:  # noqa: D105
        raise AttributeError("PlanningChoiceCard 是不可变值对象")

    def as_public_dict(self) -> dict[str, Any]:
        return {
            "card_id": self.card_id,
            "kind": self.kind,
            "field": self.field,
            "prompt": self.prompt,
            "options": list(self.options),
            "allow_multiple": self.allow_multiple,
        }

    def __eq__(self, other: Any) -> bool:
        return isinstance(other, PlanningChoiceCard) and all(
            getattr(self, slot) == getattr(other, slot)
            for slot in self.__slots__
        )

    def __hash__(self) -> int:  # pragma: no cover - 语义完整性
        return hash(self.card_id)

    def __repr__(self) -> str:
        return f"PlanningChoiceCard(card_id={self.card_id!r})"


_CARD_ENUM_OPTIONS: Mapping[str, tuple[tuple[str, str], ...]] = {
    "travel_mode": (
        ("self_driving", "自驾"),
        ("public_transport", "公共交通"),
        ("charter", "包车"),
        ("taxi", "打车"),
        ("undecided", "还没想好"),
    ),
    "companion_group": (
        ("solo", "一个人"),
        ("couple", "情侣/夫妻"),
        ("family", "家庭出行"),
        ("friends", "朋友结伴"),
        ("group", "团体"),
    ),
    "budget_tier": (
        ("economy", "经济实惠"),
        ("standard", "标准"),
        ("comfort", "舒适"),
        ("premium", "品质优先"),
    ),
    "pace": (
        ("relaxed", "轻松悠闲"),
        ("balanced", "劳逸结合"),
        ("intensive", "深度紧凑"),
    ),
}

_CUSTOM_CARD_FIELDS: tuple[tuple[str, str], ...] = (
    ("departure_location", "你从哪里出发？（例如：西安市区）"),
    ("travel_days", "计划出行几天？（1 到 15 天）"),
    ("companion_count", "这次大约几位同行？（例如：2 人）"),
    ("budget_range", "全程总预算大约多少？可说一个范围；暂时不确定也可以直接说。"),
)

# 受控选项表的公开别名。``ask_user`` 的字段清单渲染与服务端
# 答案反查共用同一份词表，不复制第二套。
FIELD_CHOICE_OPTIONS: Mapping[str, tuple[tuple[str, str], ...]] = _CARD_ENUM_OPTIONS

# ``resolve_field_answer`` 能自动落库的字段集合：仅受控枚举/整数、标准
# 标签可反查的 ``interests`` 与本题给定选项中的 ``heritage_interests``。开放文本
# 字段（出发地/预算/特殊限制）与 ``plan_date`` 不自动写入——语义映射由
# 模型按命题调用 ``update_draft`` 完成，服务端不把自由文本猜成字段值。
FIELD_ANSWER_FIELDS: frozenset[str] = frozenset(
    set(_ENUM_FIELDS) | set(_INT_RANGES)
    | {"interests", "heritage_interests"}
)

# 整数字段的单位后缀白名单。模型给天数/人数选项时习惯带单位
# （如「3天」）。剥掉**这里声明的**单位后仍要求纯数字：带限定词的
# （「3天左右」「7天及以上」）剥完不是数字，照旧拒绝——这是去单位，
# 不是猜测区间。
_INT_UNIT_SUFFIXES: Mapping[str, tuple[str, ...]] = {
    "travel_days": ("天", "日"),
    "companion_count": ("人", "位", "名", "个"),
}


def resolve_field_answer(field: str, answer: str, *,
                         options: Sequence[str] = ()) -> tuple[bool, Any]:
    """用户对受控字段提问的回答 → 可写入草稿的受控值（确定性，不猜测）。

    ``ask_user`` 声明 ``field`` 时，服务端在 resume 之前只在**受控字段**
    上自动落库：枚举字段接受受控值本身或其标准中文说法，整数字段接受
    纯数字串或「数字+声明单位」，``interests`` 按标准中文标签或受控值
    逐项反查，``heritage_interests`` 只接受本题选项中的项目名。
    任一项无法无歧义确定即返回 ``(False, None)``，调用方按「本次不写」
    降级——答复仍照常回给模型，不阻断对话。

    开放文本字段（出发地/预算/特殊限制）与 ``plan_date`` 不自动转换：
    自由文本的字段映射、否定/改口与暂置判断由模型结合上下文负责，再用
    ``update_draft`` 按命题写入或 ``defer``；服务端不猜测自然语言语义。
    """
    if field not in FIELD_ANSWER_FIELDS:
        return False, None
    if not isinstance(answer, str) or not answer.strip():
        return False, None
    raw = answer.strip()

    if field == "interests":
        parts = [part.strip() for part in re.split(r"[、,，/;；\s]+", raw) if part.strip()]
        values: list[str] = []
        for part in parts:
            value = _INTEREST_VALUE_BY_LABEL.get(part)
            if value is None or value in values:
                return False, None
            values.append(value)
        return (True, tuple(values)) if values else (False, None)

    if field == "heritage_interests":
        # 任意自由文本都能通过项目名长度检查。只自动保存有选项依据的答案，
        # 未匹配的原话留给模型判断其表达的是项目名、偏好变更还是暂置。
        if not options or isinstance(options, str):
            return False, None
        parts = [raw] if raw in options else re.split(r"[、,，/;；\s]+", raw)
        if not all(item in options for item in parts):
            return False, None
        try:
            return True, validate_controlled_field_value(
                field, parts, "user_input")
        except FieldSpecError:
            return False, None

    if field in _ENUM_FIELDS:
        if raw in _ENUM_FIELDS[field]:
            return True, raw
        for value, label in _CARD_ENUM_OPTIONS.get(field, ()):
            if raw == label:
                return True, value
        return False, None

    if field in _INT_RANGES:
        digits = raw
        for suffix in _INT_UNIT_SUFFIXES.get(field, ()):
            if digits.endswith(suffix):
                digits = digits[: -len(suffix)].strip()
                break
        if not digits.isdecimal():  # 上标数字 isdigit 为真但 int() 会抛
            return False, None
        value = int(digits)
        low, high = _INT_RANGES[field]
        return (True, value) if low <= value <= high else (False, None)

    return False, None


class PlanningDraft:
    """规划草稿聚合（不可变值对象；每 Thread 至多一份）。

    偏好快照语义：``manual_preferences``（勾选，提交序）与
    ``favorite_preferences``（其余收藏，heritage_id 升序）都在草稿
    写入时由服务端从 allow-list 实时数据构建并随草稿持久化；前端刷新
    恢复读到的是同一份快照（幂等恢复一致性）。
    """

    __slots__ = ("draft_id", "thread_id", "actor_user_id", "status",
                 "requirements", "manual_preferences", "favorite_preferences",
                 "version", "created_at", "updated_at")

    def __init__(self, *, draft_id: str, thread_id: str, actor_user_id: str,
                 status: PlanningDraftStatus, requirements: PlanningRequirements,
                 manual_preferences: Sequence[FavoritePreference],
                 favorite_preferences: Sequence[FavoritePreference],
                 version: int, created_at: str, updated_at: str) -> None:
        if not isinstance(status, PlanningDraftStatus):
            raise HarnessRuntimeError.from_error(
                code=ErrorCode.VALIDATION_ERROR, message="草稿状态不合法",
            )
        object.__setattr__(self, "draft_id", draft_id)
        object.__setattr__(self, "thread_id", thread_id)
        object.__setattr__(self, "actor_user_id", actor_user_id)
        object.__setattr__(self, "status", status)
        object.__setattr__(self, "requirements", requirements)
        object.__setattr__(self, "manual_preferences", tuple(manual_preferences))
        object.__setattr__(self, "favorite_preferences", tuple(favorite_preferences))
        if isinstance(version, bool) or not isinstance(version, int) or version < 1:
            raise HarnessRuntimeError.from_error(
                code=ErrorCode.VALIDATION_ERROR, message="草稿版本不合法",
            )
        object.__setattr__(self, "version", version)
        object.__setattr__(self, "created_at", created_at)
        object.__setattr__(self, "updated_at", updated_at)

    def __setattr__(self, name: str, value: Any) -> None:  # noqa: D105
        raise AttributeError("PlanningDraft 是不可变值对象")

    def __delattr__(self, name: str) -> None:  # noqa: D105
        raise AttributeError("PlanningDraft 是不可变值对象")

    def __eq__(self, other: Any) -> bool:
        return isinstance(other, PlanningDraft) and (
            self.draft_id == other.draft_id and self.version == other.version
        )

    def __hash__(self) -> int:
        return hash((self.draft_id, self.version))

    def __repr__(self) -> str:
        return (f"PlanningDraft(draft_id={self.draft_id!r}, "
                f"status={self.status.value!r}, v{self.version})")


# ── 就绪判定 / 卡片 / 引导文本（确定性、可审计） ─────────────────────────

def ready_or_collecting(draft: PlanningDraft) -> PlanningDraftStatus:
    """按当前草稿内容派生"回到可继续状态"的目标态（READY 不变量）。

    规格的 READY 不变量是"**落库 READY 必满足就绪**"：任何把草稿写回 READY
    的路径都必须先过就绪判定，否则就退到 COLLECTING。所有写回路径共用
    本派生，避免一处检查、一处直写 READY 造成漂移。
    """
    return (
        PlanningDraftStatus.READY if compute_readiness(draft).ready
        else PlanningDraftStatus.COLLECTING
    )


#: 摘要中 ``inferred`` 条目的统一标注：来源诚实（推测非用户决定）且提示
#: 可修改，避免"系统推测"被当成"用户已确认条件"。
_INFERRED_NOTE = "（系统推测，尚未确认，可修改）"


def _suggest_preference(has_source: bool, deferred: frozenset[str]) -> bool:
    return not has_source and deferred.isdisjoint({"interests", "heritage_interests"})


def compute_readiness(draft: PlanningDraft) -> PlanningReadiness:
    """规划就绪判定（缺失清单仍按固定字段序列出全部未填项）。

    ``ready`` 只取决于影响路线与排程的关键条件（出发地、行程天数、
    出行方式）。同行人数/预算/偏好等是非关键建议项：照常列入
    ``missing_fields``/``missing_labels``，但不阻塞规划推进或草稿进入 READY。
    追问和界面只展示 ``pending_fields``，排除暂置项。
    ``inferred`` 条目在摘要中明确标注"系统推测/尚未确认，可修改"；
    日期默认次日（来源 ``default``）仍标注"建议日期，可随时修改"。
    """
    entries = draft.requirements.entries
    # 关键路线条件只有用户明确来源（user_input/choice_card）才算已确认；
    # 系统推测（inferred）保留在摘要里但不得让草稿进入 READY，也不得
    # 让选卡把它当作已答完跳过。
    unconfirmed_critical = {
        f for f in _CRITICAL_ROUTE_FIELDS
        if f in entries and entries[f].get("source") not in _CONFIRMED_SOURCES
    }
    # 委托范围从现场开始时，不追问用户如何抵达。场内及多站之间的衔接仍须检查。
    excluded = set()
    arranged = entries.get("self_arranged") or {}
    if arranged.get("source") in _CONFIRMED_SOURCES and "往返" in arranged["value"]:
        excluded.update(("departure_location", "travel_mode"))
    missing = [f for f in _REQUIRED_FIELD_NAMES
               if f not in excluded and (f not in entries or f in unconfirmed_critical)]
    missing_labels = [FIELD_LABELS[f] for f in missing]
    has_preference_source = bool(
        draft.manual_preferences
        or draft.favorite_preferences
        or entries.get("interests")
        or entries.get("heritage_interests")
        or entries.get("experience_request")
    )
    ready = not any(field in _CRITICAL_ROUTE_FIELDS for field in missing)

    summary_lines: list[str] = []
    for field in _SUMMARY_FIELD_ORDER:
        payload = entries.get(field)
        if not payload:
            continue
        value = payload["value"]
        source = payload["source"]
        inferred_note = _INFERRED_NOTE if source == "inferred" else ""
        if field == "plan_date":
            if source == "default":
                note = "（暂按默认安排，可随时修改）"
            elif source == "inferred":
                note = _INFERRED_NOTE
            else:
                note = ""
            summary_lines.append(f"出发日期：{value}{note}")
        elif field == "travel_mode":
            label_map = dict(_CARD_ENUM_OPTIONS["travel_mode"])
            summary_lines.append(
                f"出行方式：{label_map.get(value, value)}{inferred_note}")
        elif field == "companion_group":
            label_map = dict(_CARD_ENUM_OPTIONS["companion_group"])
            summary_lines.append(
                f"同行人群：{label_map.get(value, value)}{inferred_note}")
        elif field == "budget_tier":
            label_map = dict(_CARD_ENUM_OPTIONS["budget_tier"])
            summary_lines.append(
                f"预算档位：{label_map.get(value, value)}{inferred_note}")
        elif field == "budget_range":
            summary_lines.append(f"全程总预算范围：{value}{inferred_note}")
        elif field == "pace":
            label_map = dict(_CARD_ENUM_OPTIONS["pace"])
            summary_lines.append(
                f"节奏偏好：{label_map.get(value, value)}{inferred_note}")
        elif field == "interests":
            summary_lines.append(
                "主题偏好：" + "、".join(
                    _INTEREST_LABELS.get(item, item) for item in value
                ) + inferred_note
            )
        elif field == "time_windows":
            spans = [f"第{day}天 {times}" for day, times in (v.split("@") for v in value)]
            summary_lines.append(FIELD_LABELS[field] + "：" + "、".join(spans) + inferred_note)
        elif field in {"heritage_interests", "self_arranged"}:
            summary_lines.append(
                FIELD_LABELS[field] + "：" + "、".join(value) + inferred_note)
        else:
            summary_lines.append(f"{FIELD_LABELS[field]}：{value}{inferred_note}")

    if draft.manual_preferences:
        names = "、".join(p.name for p in draft.manual_preferences)
        summary_lines.append(f"本次希望尽量纳入：{names}")
    if draft.favorite_preferences:
        summary_lines.append(
            f"另有 {len(draft.favorite_preferences)} 项收藏将作为偏好参考"
        )
    if _suggest_preference(has_preference_source, draft.requirements.deferred):
        summary_lines.append("还没有出行偏好：可以勾选收藏，或直接说你感兴趣的主题")
    if not draft.manual_preferences and has_preference_source:
        summary_lines.append("未指定必去项目：可按偏好推荐安排，不要求逐项勾选")

    return PlanningReadiness(
        ready=ready,
        missing_fields=tuple(missing),
        missing_labels=tuple(missing_labels),
        deferred=draft.requirements.deferred,
        has_preference_source=has_preference_source,
        summary_lines=tuple(summary_lines),
    )


def build_choice_cards(
    draft: PlanningDraft,
    favorites: Sequence[UserFavoriteEntry],
) -> tuple[PlanningChoiceCard, ...]:
    """按缺失字段 + 收藏生成下一轮受控卡片（确定性目录；缺什么问什么）。

    ``favorites`` 卡始终提供（可反复调整勾选）；必需的自由字段出 custom
    提示卡，出行方式出枚举卡；已填写或暂置字段不再出卡。出发日期仍允许默认。
    """
    cards: list[PlanningChoiceCard] = []
    for field in compute_readiness(draft).pending_fields:
        options = _CARD_ENUM_OPTIONS.get(field)
        if options:
            cards.append(PlanningChoiceCard(
                card_id=f"card_{field}", kind="enum", field=field,
                prompt=f"请选择{FIELD_LABELS[field]}：",
                options=({"value": v, "label": label} for v, label in options),
            ))
        else:
            prompt = dict(_CUSTOM_CARD_FIELDS).get(field)
            if prompt:
                cards.append(PlanningChoiceCard(
                    card_id=f"card_{field}", kind="custom", field=field,
                    prompt=prompt, options=(),
                ))
        # 交互保持“一次解决一个问题”，不把多个条件铺成待填写表单。
        break
    favorite_options = tuple(
        {"value": e.heritage_id, "label": e.name} for e in favorites
    )
    cards.append(PlanningChoiceCard(
        card_id="card_favorites", kind="favorites", field=None,
        prompt="勾选本次特别想纳入的收藏项目（也可不选，其余收藏仍会作为偏好参考）：",
        options=favorite_options, allow_multiple=True,
    ))
    return tuple(cards)


def _normalize_companion_requirements(
    requirements: PlanningRequirements,
    updated_fields: frozenset[str] = frozenset(),
) -> PlanningRequirements:
    """同行人群/人数一致性：无歧义时同步派生，明确矛盾时拒绝。

    - ``solo``/``couple`` 对应选项文案「一个人」「情侣/夫妻」，本身就给出人数；
      本次明确选择或改选了人群时，按同源补齐/更新人数，
      避免已答「情侣/夫妻」仍提示待确认，也允许用户改人设时直接切换；
      但人数被本次 withdraw/defer 显式撤回/暂置、或处于用户暂置状态时
      **不派生**（用户决定不被派生覆盖回写）；
    - 同一次更新同时给出矛盾的两个值，或只改人数导致与现有人群矛盾时拒绝；
      但**模型推测**（``inferred``）的人群不得与用户明确人数对抗：矛盾时
      保留用户人数、跳过派生（推测条目在摘要标注，可修改）；
    - 其余人群（family/friends/group）不推断人数；只有 1 人时人群应为 solo。
    """
    group = requirements.value_of("companion_group")
    count = requirements.value_of("companion_count")
    expected = _COMPANION_GROUP_COUNTS.get(group)
    companion_touched = bool(
        updated_fields & {"companion_group", "companion_count"})
    # 推测人群不派生、不对抗：人数冲突时保留用户明确值，不静默改写。
    group_inferred = requirements.source_of("companion_group") == "inferred"

    def _group_source() -> str:
        source = requirements.source_of("companion_group") or "user_input"
        if source not in _FIELD_SOURCES or source == "default":
            return "user_input"
        return source

    if expected is not None:
        if count is None:
            if ("companion_group" not in updated_fields
                    or "companion_count" in updated_fields
                    or "companion_count" in requirements.deferred):
                # 仅在新的人群决定到达时派生人数，避免后续无关更新或
                # 重复撤回从保留的人群标签恢复已撤回的人数。
                return requirements
            return requirements.with_update("companion_count", expected, _group_source())
        if count != expected:
            if not companion_touched:
                # 历史草稿可能已带矛盾（早期版本未做交叉校验）：仅改其它字段或
                # 收藏时不得因此被永久卡死；真正触碰同行字段时再要求更正。
                return requirements
            if group_inferred:
                # 推测人群不与用户明确人数对抗：保留用户人数，推测照实落库
                # （摘要可见、可修改），不要求用户改人数、也不改写用户值。
                return requirements
            if ("companion_group" in updated_fields
                    and "companion_count" not in updated_fields):
                # 用户改选「一个人/情侣夫妻」：人群标签已给出新的人数语义，
                # 同步人数而不是要求再改一次（避免从两人切一人被旧值拒绝）。
                return requirements.with_update(
                    "companion_count", expected, _group_source())
            group_label = dict(_CARD_ENUM_OPTIONS["companion_group"]).get(group, group)
            raise FieldSpecError(
                f"同行人群与同行人数不一致：{group_label}对应 {expected} 人，"
                f"当前同行人数为 {count}；请一并更正"
            )
    elif count == 1 and group is not None and group != "solo":
        if not companion_touched:
            return requirements
        if group_inferred:
            return requirements
        raise FieldSpecError(
            "同行人数为 1 时同行人群应为「一个人」；请一并更正"
        )
    return requirements


def apply_field_updates(
    draft: PlanningDraft,
    updates: Sequence[Mapping[str, Any]],
    *,
    manual_entries: Sequence[UserFavoriteEntry] | None = None,
    favorite_entries: Sequence[UserFavoriteEntry] | None = None,
) -> PlanningDraft:
    """应用受控字段更新与偏好快照重建（返回新草稿；原对象不变）。

    - ``updates``：``[{field, value, source, basis?}]``，逐项按 spec 校验
      （``basis`` 仅 ``inferred`` 来源可用，见 ``FIELD_SOURCE_BASES``）；
      同行人群/人数做一致性归一（见 :func:`_normalize_companion_requirements`）；
    - ``{"field": …, "clear": True}`` 记录移除该字段（服务端在用户否定
      推断时清除对应 ``inferred`` 条目；API 客户端经 schema 无法提交）；
    - ``{"field": …, "action": "withdraw"}`` 用户显式撤回：经
      :meth:`PlanningRequirements.with_field_cleared` 移除条目（任意
      source）并移出 deferred；``{"field": …, "action": "defer"}`` 用户
      显式暂置：经 :meth:`PlanningRequirements.with_deferred` 清除条目并
      加入 deferred（命题验证面 quote 命中后由工具层下发，本层不再重复
      验证来源）；
    - ``manual_entries``/``favorite_entries``：由服务层从实时 allow-list
      构建（勾选 + 其余收藏）。三态语义：``None`` = 本次请求未更新勾选
      （保留草稿现值）；空序列 = 用户明确提交空勾选，全量清空（原手动
      项目回到其余收藏层）；非空序列 = 全量替换。禁止以序列真假值代替
      业务语义；
    - 状态按更新后的就绪判定派生（ready → READY，否则 COLLECTING），
      并经 :func:`validate_status_transition` 校验；
    - 版本 +1（字段更新与状态推进共用 version 乐观并发凭据）。
    """
    requirements = draft.requirements
    updated_fields: set[str] = set()
    # 先动作后写：清除/撤回/暂置先执行，同批明确的新写入必须赢，不能被
    # 后执行的动作删掉（如「不要周末了，改1月5日」）。
    ordered = sorted(
        enumerate(updates),
        key=lambda item: (
            0 if (item[1].get("clear") is True
                  or item[1].get("action") in ("withdraw", "defer")) else 1,
            item[0],
        ),
    )
    for _index, update in ordered:
        field = update.get("field")
        if not isinstance(field, str):
            raise HarnessRuntimeError.from_error(
                code=ErrorCode.VALIDATION_ERROR, message="字段更新结构不合法",
            )
        action = update.get("action")
        if action in ("withdraw", "defer"):
            before_requirements = requirements
            requirements = (
                requirements.with_field_cleared(field) if action == "withdraw"
                else requirements.with_deferred(field)
            )
            if requirements is not before_requirements or field == "companion_count":
                updated_fields.add(field)
            continue
        if update.get("clear") is True:
            before_requirements = requirements
            requirements = requirements.without_field(field)
            if requirements is not before_requirements:
                updated_fields.add(field)
            continue
        source = update.get("source")
        if not isinstance(source, str):
            raise HarnessRuntimeError.from_error(
                code=ErrorCode.VALIDATION_ERROR, message="字段更新结构不合法",
            )
        before_entry = requirements.entries.get(field)
        requirements = requirements.with_update(
            field, update.get("value"), source, update.get("basis"),
        )
        # 低来源被 with_update 静默忽略时不算“真实改动”：否则后续同行
        # 一致性归一/冲突校验会把被忽略的推测值当作已触碰字段，改写用户
        # 已确认值或误报错。
        if requirements.entries.get(field) != before_entry:
            updated_fields.add(field)
    requirements = _normalize_companion_requirements(
        requirements, frozenset(updated_fields))
    manual = (
        _sorted_preferences(manual_entries, priority="manual")
        if manual_entries is not None else draft.manual_preferences
    )
    favorite = (
        _sorted_preferences(favorite_entries, priority="favorites")
        if favorite_entries is not None else draft.favorite_preferences
    )
    now = utc_now().isoformat()
    candidate = PlanningDraft(
        draft_id=draft.draft_id, thread_id=draft.thread_id,
        actor_user_id=draft.actor_user_id,
        status=PlanningDraftStatus.COLLECTING,
        requirements=requirements, manual_preferences=manual,
        favorite_preferences=favorite, version=draft.version + 1,
        created_at=draft.created_at, updated_at=now,
    )
    readiness = compute_readiness(candidate)
    status = (
        PlanningDraftStatus.READY if readiness.ready
        else PlanningDraftStatus.COLLECTING
    )
    if status is not draft.status:  # 同态幂等（如 READY 内微调）不经转移表
        validate_status_transition(draft.status, status)
    # 同值更新语义：值、来源、推断依据、偏好与就绪态都没有变化时返回原
    # 草稿（版本不推进）。版本是乐观并发与“需求已变更”判定凭据，无意义
    # 的 +1 会让依赖版本变化的记录（如未消解编辑失败的 stale 标记、报告
    # 来源校验）误判。
    def _entry_key(payload: Mapping[str, Any]) -> tuple[Any, Any, Any]:
        return (payload.get("value"), payload.get("source"), payload.get("basis"))

    old_entries = {field: _entry_key(payload)
                   for field, payload in draft.requirements.entries.items()}
    new_entries = {field: _entry_key(payload)
                   for field, payload in requirements.entries.items()}
    if (status == draft.status and old_entries == new_entries
            and requirements.deferred == draft.requirements.deferred
            and manual == draft.manual_preferences
            and favorite == draft.favorite_preferences):
        return draft
    if status == candidate.status:
        return candidate
    return PlanningDraft(
        draft_id=candidate.draft_id, thread_id=candidate.thread_id,
        actor_user_id=candidate.actor_user_id, status=status,
        requirements=candidate.requirements,
        manual_preferences=candidate.manual_preferences,
        favorite_preferences=candidate.favorite_preferences,
        version=candidate.version, created_at=candidate.created_at,
        updated_at=candidate.updated_at,
    )


_GUIDANCE_HEADER = "当前规划状态（服务端最新记录）："

#: 工作台上的可点入口名称。引导文本要用**这些确切的字面量**指路，否则
#: 模型会说出页面上并不存在的按钮名。前端维护同名文案，契约测试
#: ``test_planning_ui_affordance_names_match_frontend`` 逐个核对。
START_BUTTON_NAME = "生成攻略"
REPORTS_PANEL_NAME = "我的规划"
DRAFT_PANEL_NAME = "规划快照"

#: 工作台可点入口（名称 + 一句语义，避免每轮重复长解释）。
_UI_AFFORDANCE_BLOCK = (
    "工作台入口：右侧「" + DRAFT_PANEL_NAME + "」显示已记录条件；「"
    + REPORTS_PANEL_NAME + "」查看已保存攻略；「" + START_BUTTON_NAME
    + "」可按当前范围生成攻略并自动保存（只渲染工作稿，不重新排程；"
    "行程未排完时是标注缺口的预览稿）。选项卡片上选项字面即用户回答。"
)


def render_no_draft_guidance() -> str:
    """无草稿会话的确定性状态文本（无模型参与；可审计）。"""
    return (
        "当前会话还没有规划草稿，系统未记录任何规划条件。\n"
        + _UI_AFFORDANCE_BLOCK
    )


def planning_missing_labels(readiness: PlanningReadiness) -> tuple[str, ...]:
    """可继续补充的条件。暂置仍影响就绪判定，但不进入追问提示。"""
    labels = tuple(FIELD_LABELS[field] for field in readiness.pending_fields)
    if _suggest_preference(readiness.has_preference_source, readiness.deferred):
        return labels + ("出行偏好",)
    return labels


def render_planning_guidance(
    draft: PlanningDraft, readiness: PlanningReadiness,
    *, working: Sequence[str] = (),
) -> str:
    """生成注入模型上下文的确定性状态文本（无模型参与；可审计）。

    只陈述服务端事实（需求/版本/工作稿/就绪度/收藏/界面入口），不替模型
    规定提问、检索或编辑顺序；工作流方法由技能按需加载。
    """
    lines = [_GUIDANCE_HEADER]
    lines.append(f"草稿 {draft.draft_id}，需求版本 {draft.version}")
    if readiness.summary_lines:
        lines.append("已记录：" + "；".join(readiness.summary_lines))
    deferred = draft.requirements.deferred
    if deferred:
        # 用户明确「暂不定」的字段：单一状态源在 requirements.deferred；
        # 引导文本显式告知模型勿重复追问。
        labels = "、".join(FIELD_LABELS[field] for field in sorted(deferred))
        lines.append(f"用户已暂置：{labels}（勿重复询问，仅暂停依赖该条件的操作）")
    missing = planning_missing_labels(readiness)
    critical = critical_missing_labels(readiness)
    if critical:
        lines.append("关键条件未确认：" + "、".join(critical))
    soft_missing = [label for label in missing if label not in critical]
    if soft_missing:
        lines.append("建议补充（不阻塞）：" + "、".join(soft_missing))
    lines.extend(str(line) for line in working if str(line).strip())
    preferences = tuple(draft.manual_preferences) + tuple(draft.favorite_preferences)
    if preferences:
        manual = len(draft.manual_preferences)
        lines.append(f"收藏 {len(preferences)} 项（手选 {manual} 项）；"
                     "完整清单可用 get_favorites 取回，收藏是偏好参考。")
    lines.append(_UI_AFFORDANCE_BLOCK)
    return "\n".join(lines)


def assert_start_allowed(draft: PlanningDraft) -> PlanningReadiness:
    """start gate：未就绪即拒绝（稳定缺失项；不创建任何生成资源）。"""
    readiness = compute_readiness(draft)
    if not readiness.ready:
        details: dict[str, Any] = {
            "missing_fields": list(readiness.pending_fields),
            "missing_labels": list(planning_missing_labels(readiness)),
        }
        if _suggest_preference(readiness.has_preference_source, readiness.deferred):
            details["missing_fields"].append("preference_source")
        if readiness.deferred:
            details["deferred_fields"] = sorted(readiness.deferred)
        raise HarnessRuntimeError.from_error(
            code=ErrorCode.VALIDATION_ERROR,
            message="规划信息尚未齐备，暂时无法开始生成路线",
            details=details,
        )
    return readiness


class TravelPlanningCoordinator:
    """草稿状态机门面（无状态；不直接做路线生成、不调用模型）。"""

    @staticmethod
    def create_draft(*, draft_id: str, thread_id: str, actor_user_id: str,
                     favorites: Sequence[UserFavoriteEntry],
                     selected_ids: Sequence[str],
                     today: date) -> PlanningDraft:
        """创建草稿：手动勾选逐项验证 + 其余收藏强偏好 + 明日默认日期。

        空收藏正常继续（不伪造偏好）；收藏读取失败由服务层 fail-closed
        （不会以空数据伪造成"无偏好"写入）。
        """
        selected = validate_selection_input(selected_ids, favorites)
        selected_ids_set = {e.heritage_id for e in selected}
        rest = [
            e for e in favorites
            if e.heritage_id not in selected_ids_set
        ]
        # 时间戳约定与 thread_store 一致：aware datetime 的 ISO 字符串。
        now = utc_now().isoformat()
        requirements = PlanningRequirements({
            "plan_date": {"value": default_plan_date(today), "source": "default"},
        })
        draft = PlanningDraft(
            draft_id=draft_id, thread_id=thread_id, actor_user_id=actor_user_id,
            status=PlanningDraftStatus.COLLECTING, requirements=requirements,
            manual_preferences=_sorted_preferences(selected, priority="manual"),
            favorite_preferences=_sorted_preferences(rest, priority="favorites"),
            version=1, created_at=now, updated_at=now,
        )
        # 创建即派生状态（勾选 + 完整收藏可能直接满足偏好来源条件，
        # 但字段未齐，实际仍为 COLLECTING；此处仅为统一路径）。
        return draft

    @staticmethod
    def apply_updates(
        draft: PlanningDraft, updates: Sequence[Mapping[str, Any]],
        *, manual_entries: Sequence[UserFavoriteEntry] | None = None,
        favorite_entries: Sequence[UserFavoriteEntry] | None = None,
    ) -> PlanningDraft:
        return apply_field_updates(
            draft, updates, manual_entries=manual_entries,
            favorite_entries=favorite_entries,
        )

    @staticmethod
    def readiness(draft: PlanningDraft) -> PlanningReadiness:
        return compute_readiness(draft)

    @staticmethod
    def choice_cards(
        draft: PlanningDraft,
        favorites: Sequence[UserFavoriteEntry],
    ) -> tuple[PlanningChoiceCard, ...]:
        return build_choice_cards(draft, favorites)

    @staticmethod
    def guidance(draft: PlanningDraft, readiness: PlanningReadiness) -> str:
        return render_planning_guidance(draft, readiness)

    @staticmethod
    def start_gate(draft: PlanningDraft) -> PlanningReadiness:
        return assert_start_allowed(draft)


def rebuild_preference_snapshot(
    favorites, selected_ids,
):
    """由实时 allow-list 构建两级优先级快照（manual 勾选 + 其余收藏）。

    勾选项逐项验证（格式/属于当前用户收藏/公开/去重保序）；其余收藏按
    ``heritage_id`` 升序进入 favorites 优先级。纯领域变换，无 IO。
    """
    selected = validate_selection_input(selected_ids, favorites)
    selected_set = {e.heritage_id for e in selected}
    rest = tuple(e for e in favorites if e.heritage_id not in selected_set)
    return selected, rest
