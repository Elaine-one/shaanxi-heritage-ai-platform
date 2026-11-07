# -*- coding: utf-8 -*-
"""交互式非遗旅行规划领域边界（B07-C10；正式规格 §7.5）。

职责边界：
- ``PlanningDraft``：属于单一 actor + Thread 的结构化规划草稿（不可变值
  对象；全部嵌套值递归冻结）；持久化 owner 是 ``heritage_agent_v1``
  ``planning_drafts`` 表（v6），每 Thread 至多一份草稿（UNIQUE）；
- ``TravelPlanningCoordinator``：草稿状态机与受控值校验的唯一领域门面；
  **不做路线生成、不调用模型、不读取账户/邮箱/Session/Cookie**；
- 偏好优先级：手动勾选（``manual``，提交序）> 其余收藏（``favorites``，
  heritage_id 升序）> 已发布知识库补足（仅记录语义，本批不实现推荐）；
  路线可行性高于项目偏好——本批以契约占位（引导文本要求生成阶段说明
  取舍并经用户确认），实际取舍逻辑属后续路线生成批次；
- 状态机九态全部启用（B07-C13 七态扩展：+EDIT_REQUESTED/+APPROVED）：
  合法转移表见 ``validate_status_transition``——READY→GENERATING 由
  "开始生成路线"发起；GENERATING 只能到达 CANDIDATE_READY/FAILED/CANCELLED
  （重启孤儿恢复 READY）；候选期三态（CANDIDATE_READY/EDIT_REQUESTED/
  APPROVED）中字段修改一律派生 EDIT_REQUESTED（原候选保留可读），接受
  候选到 APPROVED、最终确认到 CONFIRMED（接受与最终确认拆开）；
  GENERATING 期间拒绝字段修改；
- ``READY`` 最小条件：出发地、行程天数、出行方式、同行人群、预算档位
  五项必需字段 + 至少一个偏好来源（手动勾选、其余收藏或明确主题）；
  日期非硬门槛（默认"明日"来源为 ``default``，可被对话覆盖）；
- 收藏数据只接受 allow-list 投影（``UserFavoriteEntry``）：稳定
  ``heritage-<非零整数>`` ID + 展示元数据；**不接受**用户名、邮箱、
  Cookie、完整业务行或任意客户端自报 ID。

依赖方向：``domain → core.contracts + runtime``（错误契约），不 import
Django ORM、旧 Agent 业务模块或 HTTP 层。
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
    "CANDIDATE_PHASE_STATUSES",
    "START_ENTRY_STATUSES",
    "UserFavoriteEntry",
    "FavoritePreference",
    "PlanningRequirements",
    "PlanningReadiness",
    "PlanningChoiceCard",
    "PlanningDraft",
    "TravelPlanningCoordinator",
    "REQUIRED_FIELD_NAMES",
    "FIELD_LABELS",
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
"""知识库稳定 heritage identity（``heritage-<业务主键>``；B07-B/C6 派生
格式）。不属于 canonical ``validate_id`` UUID 词表，规划域专用校验。"""


def validate_heritage_id(value: str) -> str:
    """校验 heritage identity 格式（fail-closed；不泄露具体失败原因细节）。"""
    if not isinstance(value, str) or not HERITAGE_ID_PATTERN.match(value):
        raise HarnessRuntimeError.from_error(
            code=ErrorCode.VALIDATION_ERROR,
            message="非遗项目 ID 格式不合法",
        )
    return value


class PlanningDraftStatus(str, Enum):
    """规划草稿状态机词表（九态；B07-C13 起全部启用）。

    合法转移见 :func:`validate_status_transition`：READY→GENERATING 由
    "开始生成路线"发起；GENERATING 只能到达 CANDIDATE_READY/FAILED/
    CANCELLED（或重启孤儿恢复 READY）；候选期三态修改派生
    EDIT_REQUESTED（原候选保留），接受候选到 APPROVED、最终确认到
    CONFIRMED（接受与最终确认拆开，B07-C13）；编辑使收集期外非候选态
    回到 COLLECTING/READY 或直接再次 GENERATING。
    """

    COLLECTING = "collecting"
    READY = "ready"
    GENERATING = "generating"
    CANDIDATE_READY = "candidate_ready"
    EDIT_REQUESTED = "edit_requested"
    APPROVED = "approved"
    CONFIRMED = "confirmed"
    CANCELLED = "cancelled"
    FAILED = "failed"


# 候选期三态（B07-C13）：候选已生成、等待用户裁决/修改/重新生成的阶段。
CANDIDATE_PHASE_STATUSES: frozenset[PlanningDraftStatus] = frozenset({
    PlanningDraftStatus.CANDIDATE_READY,
    PlanningDraftStatus.EDIT_REQUESTED,
    PlanningDraftStatus.APPROVED,
})

# 生成入口共享词表（B07-C13 起 start 端点白名单与 runner 入口词表同源，
# 防漂移；COLLECTING 未就绪、GENERATING 进行中不入列）。
START_ENTRY_STATUSES: frozenset[PlanningDraftStatus] = frozenset({
    PlanningDraftStatus.READY,
    PlanningDraftStatus.CANDIDATE_READY,
    PlanningDraftStatus.EDIT_REQUESTED,
    PlanningDraftStatus.APPROVED,
    PlanningDraftStatus.FAILED,
    PlanningDraftStatus.CANCELLED,
    PlanningDraftStatus.CONFIRMED,
})



# 合法状态转移表（fail-closed；未列出的转移一律拒绝）。
_ALLOWED_STATUS_TRANSITIONS: Mapping[PlanningDraftStatus,
                                     frozenset[PlanningDraftStatus]] = {
    PlanningDraftStatus.COLLECTING: frozenset(
        {PlanningDraftStatus.READY, PlanningDraftStatus.CANDIDATE_READY},
    ),
    PlanningDraftStatus.READY: frozenset(
        {PlanningDraftStatus.COLLECTING, PlanningDraftStatus.GENERATING,
         PlanningDraftStatus.CANDIDATE_READY},
    ),
    # 重启孤儿恢复（GENERATING→READY）是 GENERATING 的唯一额外出口：
    # 服务重启后不再有非终止 Run 持有时，下次 start 以 CAS 恢复 READY。
    PlanningDraftStatus.GENERATING: frozenset(
        {
            PlanningDraftStatus.CANDIDATE_READY,
            PlanningDraftStatus.FAILED,
            PlanningDraftStatus.CANCELLED,
            PlanningDraftStatus.READY,
        },
    ),
    PlanningDraftStatus.CANDIDATE_READY: frozenset(
        {
            # B07-C13：候选期动作 = 重新生成 / 废弃 / 确认修改 / 接受候选。
            # 兼容接受/最终确认；C50 单事务报告保存可直接进入 CONFIRMED。
            # （→COLLECTING 移除，未就绪停留 EDIT_REQUESTED 由 start gate 拦）。
            PlanningDraftStatus.READY,
            PlanningDraftStatus.GENERATING,
            PlanningDraftStatus.EDIT_REQUESTED,
            PlanningDraftStatus.APPROVED,
            # C50：显式一次保存，接受/提交/Artifact 在联合原子域完成。
            PlanningDraftStatus.CONFIRMED,
            PlanningDraftStatus.CANDIDATE_READY,
        },
    ),
    # EDIT_REQUESTED（B07-C13）：修改已确认、待重新生成；原候选 revision
    # 保留可读。继续修改 = 自环；放弃修改 = 废弃候选（按就绪派生 READY/
    # COLLECTING，故两态都在出口）。
    PlanningDraftStatus.EDIT_REQUESTED: frozenset(
        {
            PlanningDraftStatus.EDIT_REQUESTED,
            PlanningDraftStatus.GENERATING,
            PlanningDraftStatus.READY,
            PlanningDraftStatus.COLLECTING,
            PlanningDraftStatus.CANDIDATE_READY,
        },
    ),
    # APPROVED（B07-C13）：候选已接受、待最终确认（尚未保存）。
    PlanningDraftStatus.APPROVED: frozenset(
        {
            PlanningDraftStatus.CONFIRMED,
            PlanningDraftStatus.GENERATING,
            PlanningDraftStatus.READY,
            PlanningDraftStatus.COLLECTING,
            PlanningDraftStatus.EDIT_REQUESTED,
            PlanningDraftStatus.CANDIDATE_READY,
        },
    ),
    # CONFIRMED 后编辑/重新生成 = 修改约束形成新候选 revision；既有
    # committed revision 不被覆盖（revision 语义 owner 是 plan_revisions）。
    PlanningDraftStatus.CONFIRMED: frozenset(
        {
            PlanningDraftStatus.COLLECTING,
            PlanningDraftStatus.READY,
            PlanningDraftStatus.GENERATING,
            PlanningDraftStatus.CANDIDATE_READY,
        },
    ),
    PlanningDraftStatus.FAILED: frozenset(
        {
            PlanningDraftStatus.COLLECTING,
            PlanningDraftStatus.READY,
            PlanningDraftStatus.GENERATING,
            PlanningDraftStatus.CANDIDATE_READY,
        },
    ),
    PlanningDraftStatus.CANCELLED: frozenset(
        {
            PlanningDraftStatus.COLLECTING,
            PlanningDraftStatus.READY,
            PlanningDraftStatus.GENERATING,
            PlanningDraftStatus.CANDIDATE_READY,
        },
    ),
}


def validate_status_transition(
    current: PlanningDraftStatus, target: PlanningDraftStatus,
) -> None:
    """校验草稿状态转移（fail-closed；非法转移一律拒绝，不静默纠正）。"""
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
    "departure_location": "出发地",
    "travel_days": "行程天数",
    "travel_mode": "出行方式",
    "budget_range": "全程总预算范围",
    "companion_group": "同行人群",
    "budget_tier": "预算档位",
    "companion_count": "同行人数",
    "pace": "节奏偏好",
    "interests": "主题偏好",
    "special_requests": "特殊限制",
    "plan_date": "出发日期",
}

_ENUM_FIELDS: Mapping[str, frozenset[str]] = {
    "travel_mode": frozenset(
        {"self_driving", "public_transport", "charter", "undecided"}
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

#: interests 值 → 展示标签（真机 2026-10-16：摘要行直接漏出 raw 值 "food"）。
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

FIELD_INPUT_VALUES = freeze_immutable_value({
    **{field: tuple(sorted(values)) for field, values in _ENUM_FIELDS.items()},
    'interests': tuple(sorted(_INTEREST_VALUES)),
})

#: 开始生成前的最低必要事实：出发地、天数、出行方式、同行人数和全程总预算范围。
#: 日期仍可默认次日；偏好可来自收藏或用户主题，不强制手选项目。
#: 预算“不确定”也是有效回答；只记录预期，不代表引擎已核算费用。
_REQUIRED_FIELD_NAMES: tuple[str, ...] = (
    "departure_location", "travel_days", "travel_mode", "companion_count",
    "budget_range",
)

#: 决定**具体路线与排程**的关键条件（真机 2026-11-07：c272829f 在问出发地/
#: 交通之前先做了 7 次路线查询与 2 次完整行程提交，全部基于假定值；用户答案
#: 随后推翻假定，工具轮被烧完且未落稿）。缺失时必须先确认，不能用默认假设
#: 批量测路线或先交完整稿；人数/预算等软条件不阻塞。
_CRITICAL_ROUTE_FIELDS: tuple[str, ...] = (
    "departure_location", "travel_days", "travel_mode",
)


def critical_missing_labels(readiness: PlanningReadiness) -> tuple[str, ...]:
    """缺失的**关键**条件标签（出发地/天数/出行方式）；其余按软条件处理。"""
    return tuple(label for label in readiness.missing_labels
                 if label in {FIELD_LABELS[field] for field in _CRITICAL_ROUTE_FIELDS})

#: 摘要行顺序（含非必填字段）：非必填字段一旦有值仍应出现在摘要里，
#: 不因「不再前置提问」而从摘要中消失。
_SUMMARY_FIELD_ORDER: tuple[str, ...] = _REQUIRED_FIELD_NAMES + (
    "companion_group", "budget_tier", "pace", "interests",
    "special_requests", "plan_date",
)

REQUIRED_FIELD_NAMES = _REQUIRED_FIELD_NAMES

_TEXT_MAX_LENGTHS: Mapping[str, int] = {
    "departure_location": 50,
    "budget_range": 80,
    "special_requests": 200,
}

_INT_RANGES: Mapping[str, tuple[int, int]] = {
    "travel_days": (1, 15),
    "companion_count": (1, 50),
}

_FIELD_SOURCES = frozenset({"user_input", "choice_card", "default"})

_DATE_PATTERN = re.compile(r"^\d{4}-\d{2}-\d{2}$")


class FieldSpecError(ValueError):
    """受控字段值不合法（value 类/枚举/范围/长度/来源越界）。"""


def _validate_field_value(field: str, value: Any, source: str) -> Any:
    """按字段 spec 校验单个受控值（确定性；不清洗不猜测）。

    ``plan_date`` 接受 ISO ``yyyy-mm-dd``（``default`` 来源只能由服务端
    在创建草稿时写入，客户端提交一律拒绝）。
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

    if field in _INT_RANGES:
        if isinstance(value, bool) or not isinstance(value, int):
            raise FieldSpecError(f"字段值类型不合法: {field}")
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
    if field == "departure_location" and not cleaned:
        raise FieldSpecError(f"字段取值不能为空: {field}")
    if len(cleaned) > _TEXT_MAX_LENGTHS[field]:
        raise FieldSpecError(f"字段文本超长: {field}")
    return cleaned


def default_plan_date(today: date) -> str:
    """默认出发日期 = 明日（ISO）。可追踪：草稿记录来源 ``default``。"""
    return (today + timedelta(days=1)).isoformat()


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
    default}}``；更新即产生新实例，不改原对象（草稿版本链语义）。
    """

    __slots__ = ("_entries",)

    def __init__(self, entries: Mapping[str, Any] | None = None) -> None:
        checked: dict[str, dict[str, Any]] = {}
        for field, payload in (entries or {}).items():
            if not isinstance(payload, Mapping) or set(payload) != {"value", "source"}:
                raise HarnessRuntimeError.from_error(
                    code=ErrorCode.VALIDATION_ERROR,
                    message="字段记录结构不合法",
                )
            value = _validate_field_value(field, payload["value"], payload["source"])
            checked[field] = {"value": value, "source": payload["source"]}
        object.__setattr__(self, "_entries", freeze_immutable_value(checked))

    def __setattr__(self, name: str, value: Any) -> None:  # noqa: D105
        raise AttributeError("PlanningRequirements 是不可变值对象")

    def __delattr__(self, name: str) -> None:  # noqa: D105
        raise AttributeError("PlanningRequirements 是不可变值对象")

    @property
    def entries(self) -> Mapping[str, Any]:
        return self._entries  # type: ignore[return-value]

    def value_of(self, field: str) -> Any:
        payload = self._entries.get(field)
        return payload["value"] if payload else None

    def source_of(self, field: str) -> str | None:
        payload = self._entries.get(field)
        return payload["source"] if payload else None

    def with_update(self, field: str, value: Any, source: str) -> "PlanningRequirements":
        checked = _validate_field_value(field, value, source)
        merged = dict(self._entries)
        merged[field] = {"value": checked, "source": source}
        return PlanningRequirements(merged)

    def as_storage_dict(self) -> dict[str, Any]:
        """持久化投影（JSON 安全；unfreeze 后的结构）。"""
        return {
            field: {"value": payload["value"], "source": payload["source"]}
            for field, payload in self._entries.items()
        }

    @classmethod
    def from_storage(cls, data: Mapping[str, Any]) -> "PlanningRequirements":
        if not isinstance(data, Mapping):
            raise HarnessRuntimeError.from_error(
                code=ErrorCode.VALIDATION_ERROR, message="字段记录结构不合法",
            )
        return cls(dict(data))

    def __eq__(self, other: Any) -> bool:
        return isinstance(other, PlanningRequirements) and (
            self._entries == other._entries
        )

    def __hash__(self) -> int:  # pragma: no cover - 语义完整性
        return hash(tuple(sorted(self._entries)))

    def __repr__(self) -> str:
        return f"PlanningRequirements(fields={sorted(self._entries)})"


class PlanningReadiness:
    """就绪判定结果（不可变；用户可见摘要不含内部细节）。"""

    __slots__ = ("ready", "missing_fields", "missing_labels",
                 "has_preference_source", "summary_lines")

    def __init__(self, *, ready: bool, missing_fields: Sequence[str],
                 missing_labels: Sequence[str], has_preference_source: bool,
                 summary_lines: Sequence[str]) -> None:
        object.__setattr__(self, "ready", bool(ready))
        object.__setattr__(self, "missing_fields", tuple(missing_fields))
        object.__setattr__(self, "missing_labels", tuple(missing_labels))
        object.__setattr__(self, "has_preference_source", bool(has_preference_source))
        object.__setattr__(self, "summary_lines", tuple(summary_lines))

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
        ("undecided", "还没想好"),
    ),
    "companion_group": (
        ("solo", "一个人"),
        ("couple", "两人同行"),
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

# B07-C28：受控选项表的公开别名。``ask_user`` 的字段清单渲染与服务端
# 答案反查共用同一份词表，不复制第二套。
FIELD_CHOICE_OPTIONS: Mapping[str, tuple[tuple[str, str], ...]] = _CARD_ENUM_OPTIONS

# B07-C28：``resolve_field_answer`` 能自动落库的字段集合。由三张既有的
# 受控表推导，不手工维护——``interests``（多值词表无中文标签）与
# ``plan_date``（日期格式）不在其中。``ask_user`` 描述符据此如实告知
# 模型「哪些字段可以只提问不自己写」，避免模型声明了 field 却写不进草稿。
FIELD_ANSWER_FIELDS: frozenset[str] = frozenset(
    set(_ENUM_FIELDS) | set(_INT_RANGES) | set(_TEXT_MAX_LENGTHS)
)

# B07-C28：整数字段的单位后缀白名单。模型给天数/人数选项时习惯带单位
# （真实模型实测：天数问题 3/3 次给的都是「3天」这类），不带单位反而少见。
# 剥掉**这里声明的**单位后仍要求纯数字：带限定词的（「3天左右」
# 「7天及以上」）剥完不是数字，照旧拒绝——这是去单位，不是猜测区间。
_INT_UNIT_SUFFIXES: Mapping[str, tuple[str, ...]] = {
    "travel_days": ("天", "日"),
    "companion_count": ("人", "位", "名", "个"),
}


def resolve_field_answer(field: str, answer: str) -> tuple[bool, Any]:
    """用户对受控字段提问的回答 → 可写入草稿的受控值（确定性，不猜测）。

    B07-C28：``ask_user`` 声明 ``field`` 时，服务端在 resume 之前用本函数
    把答案映射为受控值并写入草稿，使草稿写入不再依赖模型自行调用
    ``update_draft``（C26 §9 遗留的直接处置）。

    **只做无歧义的转换**：枚举字段接受受控值本身或其标准中文说法，
    整数字段接受纯数字串或「数字+声明单位」；无法唯一确定时返回
    ``(False, None)``，调用方按「本次不写」降级——答复仍照常回给模型，
    不阻断对话。

    文本字段原样返回：长度与控制字符由 ``_validate_field_value`` 把关，
    本函数不做清洗（该函数的「不清洗不猜测」原则不回退）。
    多值字段（``interests``）与日期不做转换（非必填，且需词表反查，
    本版不覆盖）。
    """
    if field not in FIELD_ANSWER_FIELDS:
        return False, None
    if not isinstance(answer, str) or not answer.strip():
        return False, None
    raw = answer.strip()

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
        if not digits.isdigit():
            return False, None
        value = int(digits)
        low, high = _INT_RANGES[field]
        return (True, value) if low <= value <= high else (False, None)

    if field in _TEXT_MAX_LENGTHS:
        return True, raw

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
    的路径都必须先过就绪判定，否则就退到 COLLECTING。废弃候选与孤儿恢复
    共用本派生，避免一处检查、一处直写 READY 造成漂移。
    """
    return (
        PlanningDraftStatus.READY if compute_readiness(draft).ready
        else PlanningDraftStatus.COLLECTING
    )


def compute_readiness(draft: PlanningDraft) -> PlanningReadiness:
    """READY 最小条件判定（缺失清单按固定字段序）。

    偏好来源可来自收藏或主题，不强制逐项勾选。
    日期不参与就绪门槛；来源为 ``default`` 时在
    摘要中明确标注"暂按明日安排，可随时修改"。
    """
    entries = draft.requirements.entries
    missing = [f for f in _REQUIRED_FIELD_NAMES if f not in entries]
    missing_labels = [FIELD_LABELS[f] for f in missing]
    has_preference_source = bool(
        draft.manual_preferences
        or draft.favorite_preferences
        or entries.get("interests")
    )
    ready = not missing and has_preference_source

    summary_lines: list[str] = []
    for field in _SUMMARY_FIELD_ORDER:
        payload = entries.get(field)
        if not payload:
            continue
        value = payload["value"]
        if field == "plan_date":
            note = "（暂按默认安排，可随时修改）" if payload["source"] == "default" else ""
            summary_lines.append(f"出发日期：{value}{note}")
        elif field == "travel_mode":
            label_map = dict(_CARD_ENUM_OPTIONS["travel_mode"])
            summary_lines.append(f"出行方式：{label_map.get(value, value)}")
        elif field == "companion_group":
            label_map = dict(_CARD_ENUM_OPTIONS["companion_group"])
            summary_lines.append(f"同行人群：{label_map.get(value, value)}")
        elif field == "budget_tier":
            label_map = dict(_CARD_ENUM_OPTIONS["budget_tier"])
            summary_lines.append(f"预算档位：{label_map.get(value, value)}")
        elif field == "budget_range":
            summary_lines.append(f"全程总预算范围：{value}")
        elif field == "pace":
            label_map = dict(_CARD_ENUM_OPTIONS["pace"])
            summary_lines.append(f"节奏偏好：{label_map.get(value, value)}")
        elif field == "interests":
            summary_lines.append(
                "主题偏好：" + "、".join(
                    _INTEREST_LABELS.get(item, item) for item in value
                )
            )
        else:
            summary_lines.append(f"{FIELD_LABELS[field]}：{value}")

    if draft.manual_preferences:
        names = "、".join(p.name for p in draft.manual_preferences)
        summary_lines.append(f"本次希望尽量纳入：{names}")
    if draft.favorite_preferences:
        summary_lines.append(
            f"另有 {len(draft.favorite_preferences)} 项收藏将作为偏好参考"
        )
    if not has_preference_source:
        summary_lines.append("还没有任何偏好来源：可勾选收藏或说明感兴趣的主题")
    if not draft.manual_preferences and has_preference_source:
        summary_lines.append("未指定必去项目：可按偏好推荐安排，不要求逐项勾选")

    return PlanningReadiness(
        ready=ready,
        missing_fields=tuple(missing),
        missing_labels=tuple(missing_labels),
        has_preference_source=has_preference_source,
        summary_lines=tuple(summary_lines),
    )


def build_choice_cards(
    draft: PlanningDraft,
    favorites: Sequence[UserFavoriteEntry],
) -> tuple[PlanningChoiceCard, ...]:
    """按缺失字段 + 收藏生成下一轮受控卡片（确定性目录；缺什么问什么）。

    ``favorites`` 卡始终提供（可反复调整勾选）；必需的自由字段出 custom
    提示卡，出行方式出枚举卡；已填写字段不再出卡。出发日期仍允许默认。
    """
    cards: list[PlanningChoiceCard] = []
    entries = draft.requirements.entries
    for field in _REQUIRED_FIELD_NAMES:
        if field in entries:
            continue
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


def apply_field_updates(
    draft: PlanningDraft,
    updates: Sequence[Mapping[str, Any]],
    *,
    manual_entries: Sequence[UserFavoriteEntry] | None = None,
    favorite_entries: Sequence[UserFavoriteEntry] | None = None,
) -> PlanningDraft:
    """应用受控字段更新与偏好快照重建（返回新草稿；原对象不变）。

    - ``updates``：``[{field, value, source}]``，逐项按 spec 校验；
    - ``manual_entries``/``favorite_entries``：由服务层从实时 allow-list
      构建（勾选 + 其余收藏）。三态语义（B07-C10.1 修正）：
      ``None`` = 本次请求未更新勾选（保留草稿现值）；空序列 = 用户明确
      提交空勾选，全量清空（原手动项目回到其余收藏层）；非空序列 =
      全量替换。禁止以序列真假值代替业务语义；
    - ``GENERATING`` 期间拒绝修改（路线生成进行中，约束须等待本次候选
      落定后再改）；**候选期三态（CANDIDATE_READY/EDIT_REQUESTED/APPROVED，
      B07-C13）修改一律派生 ``EDIT_REQUESTED``**——修改可积累、原候选
      revision 保留可读；修改后未就绪停留该态（由 start gate 422 拦截），
      不重置回收集期；其余状态按就绪判定派生（ready → READY，否则
      COLLECTING），并经 :func:`validate_status_transition` 校验（编辑
      使 CONFIRMED/FAILED/CANCELLED 回到 COLLECTING/READY——既有
      committed revision 不因此被覆盖或删除）；
    - 版本 +1（B07-C13：字段更新与状态推进共用 version 乐观并发凭据）。
    """
    if draft.status is PlanningDraftStatus.GENERATING:
        raise HarnessRuntimeError.from_error(
            code=ErrorCode.VALIDATION_ERROR,
            message="路线生成进行中，暂不能修改规划条件",
        )
    requirements = draft.requirements
    for update in updates:
        field = update.get("field")
        if not isinstance(field, str):
            raise HarnessRuntimeError.from_error(
                code=ErrorCode.VALIDATION_ERROR, message="字段更新结构不合法",
            )
        source = update.get("source")
        if not isinstance(source, str):
            raise HarnessRuntimeError.from_error(
                code=ErrorCode.VALIDATION_ERROR, message="字段更新结构不合法",
            )
        requirements = requirements.with_update(
            field, update.get("value"), source
        )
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
    if draft.status in CANDIDATE_PHASE_STATUSES:
        # B07-C13：候选期修改一律派生 EDIT_REQUESTED（修改积累、原候选
        # 保留可读）；未就绪也停留该态，start gate 422 拦截。
        status = PlanningDraftStatus.EDIT_REQUESTED
    else:
        readiness = compute_readiness(candidate)
        status = (
            PlanningDraftStatus.READY if readiness.ready
            else PlanningDraftStatus.COLLECTING
        )
    if status is not draft.status:  # 同态幂等（如 READY 内微调）不经转移表
        validate_status_transition(draft.status, status)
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


_GUIDANCE_HEADER = (
    "以下是当前用户的规划草稿状态。以服务端最新记录为准；"
    "结合当前对话帮助用户，不把草稿当作固定问卷。"
)

#: 工作台上的可点入口名称（B07-C29）。引导文本要用**这些确切的字面量**
#: 指路，否则模型会说出页面上并不存在的按钮名，用户找不到对应的东西。
#: 前端在 ``planning-draft.js`` / ``planning-reports.js`` /
#: ``agent-workbench.js`` 里维护同名文案，契约测试
#: ``test_planning_ui_affordance_names_match_frontend`` 逐个核对，
#: 改一处必须同步另一处。
START_BUTTON_NAME = "生成攻略"
REPORTS_PANEL_NAME = "我的规划"
#: B07-C32：草稿界面从对话面板顶部的「规划草稿」条整体迁入右栏快照态，
#: 面板标题由 agent-workbench.js 的 showSnapshot 写为下面这个字面量。
#: 旧名沿用会让模型让用户去找一个已经不存在的横条。
DRAFT_PANEL_NAME = "规划快照"

#: 工作台可点入口（模型据此指路；字面量与前端同源，契约测试逐个核对）。
#: 刻意只保留**名称 + 一句语义**：解释性长句已移交 travel-planning 技能
#: （按需加载），常驻段每轮都付费，不应重复支付。
_UI_AFFORDANCE_BLOCK = (
    "工作台可点入口（可直接用这些名称指路）：\n"
    "- 「" + START_BUTTON_NAME + "」：工作稿至少有一个行程日后制作并自动保存攻略；报告只做表达、审阅和保存，不重新排程。\n"
    "- 选项卡片：可点选项用于回答提问，选项字面即用户的回答。\n"
    "- 「" + DRAFT_PANEL_NAME + "」：右栏面板，列出已记录的规划条件与还缺的条件。\n"
    "- 「" + REPORTS_PANEL_NAME + "」：已确认的行程报告在此查看与下载。\n"
    "指路要落到具体动作（例：「就按『自驾』来」「把行程改成三天」），不要只说「你可以开始了」。"
)

# 工作流 SOP（草稿协作约定、无草稿引导）已移交 travel-planning 技能
# （Agent/skills/travel-planning/SKILL.md）。domain 只保留状态事实与 UI 事实。
# 行为指引由模型经 load_skill 按需取回，避免与技能文本漂移。


def render_no_draft_guidance() -> str:
    """无草稿会话的确定性引导文本（``render_planning_guidance`` 的零草稿
    对照）：告知模型当前无草稿、可自发起创建，并划定「仅咨询不建草稿」
    的边界。此前该场景返回 ``None``（模型对规划链路完全无感知）。

    工作流细节（何时调 start_planning、如何记录条件、如何提问）已移交
    travel-planning 技能；此处只保留状态事实与 UI 事实。
    """
    # UI 块与 render_planning_guidance 共用同一常量：此前此处整段复制，
    # 改一处忘另一处就会让两个场景的指路口径分叉。
    return (
        "当前会话**还没有**规划草稿，系统未记录任何规划条件。\n"
        + _UI_AFFORDANCE_BLOCK
    )


def planning_missing_labels(readiness: PlanningReadiness) -> tuple[str, ...]:
    labels = tuple(readiness.missing_labels)
    return labels if readiness.has_preference_source else labels + ('至少一项偏好来源',)


def render_planning_guidance(
    draft: PlanningDraft, readiness: PlanningReadiness,
) -> str:
    """生成注入模型上下文的确定性引导文本（无模型参与；可审计）。"""
    lines = [_GUIDANCE_HEADER]
    # B07-C22 二期：draft_id 供 update_draft 工具定位当前草稿（越权在
    # owner 校验处收口；id 为系统生成 UUID，不含敏感信息）。
    lines.append(f"当前草稿编号（update_draft 工具的 draft_id）：{draft.draft_id}")
    lines.append(f"当前草稿版本（工作稿工具 expected_version）：{draft.version}")
    if readiness.summary_lines:
        lines.append("当前规划摘要：")
        lines.extend(f"- {line}" for line in readiness.summary_lines)
    lines.append("条件收集：" + ("主要条件已记录" if readiness.ready else "仍有建议补充项"))
    missing = planning_missing_labels(readiness)
    critical = critical_missing_labels(readiness)
    if critical:
        # 真机 2026-11-07：这些条件决定具体路线与排程，晚问会先做出假定
        # 方案（批量测路线/提交完整行程），随后被用户答案推翻并烧完工具轮。
        lines.append(
            f"关键条件未确认（影响具体路线与排程）：{'、'.join(critical)}。"
            "先用 ask_user 向用户确认；得到回答前不要批量查询具体路线/天气/地点，"
            "也不要先提交完整行程——不要用假定值排好行程再等用户纠正。")
    soft_missing = [label for label in missing if label not in critical]
    if soft_missing:
        lines.append(
            f"建议补充（不阻塞）：{'、'.join(soft_missing)}。不要为了补齐字段而阻塞用户；"
            "可按合理假设先形成工作稿，预算等未定项在报告中如实标注。")
    if not missing:
        lines.append("当前统一工作稿可从空白开始；规划阶段用 read_working_draft 查看、用 edit_working_draft 局部添加、改动、移动或排序，不重排未指定日期（报告任务内不改稿）。路线距离/时长需查询后关联，活动顺序与建议时间可由模型安排。")
    lines.append(
        "生成报告的前提是工作稿至少有一个行程日与活动；没有活动时先按规划技能形成工作稿，"
        "再 begin_report_task。报告任务只做表达、渲染和保存，不在报告任务里重新排行程，"
        "也不能在报告任务里改稿。")
    lines.append(_UI_AFFORDANCE_BLOCK)
    preferences = tuple(draft.manual_preferences) + tuple(draft.favorite_preferences)
    if preferences:
        # 只给数量与手选标记，不逐条列全量：收藏清单随用户收藏数线性增长，
        # 而多数 Run 只会用到其中少数几项。完整清单由 get_favorites 按需取回
        # （技能已教模型在用户想挑选时调用它生成多选卡）。
        manual = {entry.heritage_id for entry in draft.manual_preferences}
        lines.append(
            f"当前收藏 {len(preferences)} 项"
            f"（其中手选 {len(manual)} 项，是主线）；"
            "完整清单用 get_favorites 取回，收藏参考不等于必去。"
        )
    # 工作流 SOP（草稿协作约定）已移交 travel-planning 技能，此处不再重复。
    return "\n".join(lines)


def assert_start_allowed(draft: PlanningDraft) -> PlanningReadiness:
    """start gate：未就绪即拒绝（稳定缺失项；不创建任何生成资源）。"""
    readiness = compute_readiness(draft)
    if not readiness.ready:
        details: dict[str, Any] = {
            "missing_fields": list(readiness.missing_fields),
            "missing_labels": list(readiness.missing_labels),
        }
        if not readiness.has_preference_source:
            details["missing_fields"] = list(readiness.missing_fields) + [
                "preference_source",
            ]
            details["missing_labels"] = list(readiness.missing_labels) + ["偏好来源"]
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
