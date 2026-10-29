# -*- coding: utf-8 -*-
"""Plan 与 PlanRevision 领域模型（正式规格 §3.3 / 决策 D-03/D-19）。

- ``Plan`` 是聚合入口：持有 committed/candidate revision 引用，**不保存
  可变内容真相**；
- ``PlanRevision`` 是不可变历史：revision_id/plan_id/thread_id/基于版本/
  受控 payload/状态/创建者/时间；payload 递归不可变（复用 core 冻结规则）；
- 状态机与 B01 ``RevisionStatus`` 一致：candidate → preview → approved /
  edit_requested / rejected；approved → committed；cancelled / rejected →
  discarded；不新增平行枚举；
- 所有关联 ID 使用 B01 ``validate_id``/``new_*_id``，不接受任意文本；
- owner/thread 归属不一致必须拒绝，不得自动修正。
"""

from __future__ import annotations

import threading
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Protocol, runtime_checkable

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    field_serializer,
    field_validator,
    model_validator,
)

from Agent.core.contracts import (
    ErrorCode,
    RevisionStatus,
    utc_now,
    validate_id,
)
from Agent.core.contracts.immutable import freeze_immutable_value, unfreeze_json
from Agent.core.contracts import HarnessRuntimeError
from Agent.threads.keyset_cursor import decode_keyset_cursor, encode_keyset_cursor

__all__ = [
    "Plan",
    "PlanRevision",
    "RevisionStateMachine",
    "PlanRepository",
    "InMemoryPlanRepository",
]

# 哨兵：Plan.copy_with 区分"未更新"与"显式置 None"。
_UNSET = object()


class PlanRevision(BaseModel):
    """一条不可变的 Plan Revision（§3.3；D-19 draft-commit 语义）。"""

    model_config = ConfigDict(frozen=True, extra="forbid")

    revision_id: str = Field(min_length=1)
    plan_id: str = Field(min_length=1)
    thread_id: str = Field(min_length=1)
    based_on_revision_id: str | None = Field(
        default=None, description="candidate 基于的 committed revision（base）"
    )
    payload: dict[str, Any] = Field(
        description="受控领域内容快照（递归不可变，禁止敏感对象）"
    )
    status: RevisionStatus = Field(default=RevisionStatus.CANDIDATE)
    created_by_user_id: str = Field(min_length=1)
    created_at: str = Field(default_factory=lambda: utc_now().isoformat())
    committed_at: str | None = Field(default=None)

    @field_validator("revision_id")
    @classmethod
    def _rev_canonical(cls, value: str) -> str:
        return validate_id("revision_id", value)

    @field_validator("plan_id")
    @classmethod
    def _plan_canonical(cls, value: str) -> str:
        return validate_id("plan_id", value)

    @field_validator("thread_id")
    @classmethod
    def _thread_canonical(cls, value: str) -> str:
        return validate_id("thread_id", value)

    @field_validator("based_on_revision_id")
    @classmethod
    def _base_canonical(cls, value: str | None) -> str | None:
        return validate_id("revision_id", value) if value is not None else None

    @model_validator(mode="after")
    def _freeze_payload(self) -> "PlanRevision":
        object.__setattr__(self, "payload",
                           freeze_immutable_value(self.payload))
        return self

    @field_serializer("payload", when_used="json")
    def _ser_payload(self, value: Any) -> Any:
        return unfreeze_json(value)

    def with_status(self, status: RevisionStatus) -> "PlanRevision":
        """返回新状态副本（保持不可变历史；状态推进由状态机执行）。"""
        return self.model_copy(update={"status": status})


class Plan(BaseModel):
    """Plan 聚合入口（§3.3）：只引用 committed/candidate revision，不保存内容真相。"""

    model_config = ConfigDict(frozen=True, extra="forbid")

    plan_id: str = Field(min_length=1)
    thread_id: str = Field(min_length=1)
    owner_user_id: str = Field(min_length=1)
    committed_revision_id: str | None = Field(default=None)
    candidate_revision_id: str | None = Field(default=None)
    working_revision_id: str | None = Field(default=None)
    latest_report_id: str | None = Field(default=None)
    created_at: str = Field(default_factory=lambda: utc_now().isoformat())
    updated_at: str = Field(default_factory=lambda: utc_now().isoformat())

    @field_validator("plan_id")
    @classmethod
    def _plan_canonical(cls, value: str) -> str:
        return validate_id("plan_id", value)

    @field_validator("thread_id")
    @classmethod
    def _thread_canonical(cls, value: str) -> str:
        return validate_id("thread_id", value)

    @field_validator("committed_revision_id", "candidate_revision_id", "working_revision_id")
    @classmethod
    def _revision_canonical(cls, value: str | None) -> str | None:
        return validate_id("revision_id", value) if value is not None else None

    def copy_with(
        self, *, committed_revision_id: object = _UNSET,
        candidate_revision_id: object = _UNSET,
        working_revision_id: object = _UNSET,
        latest_report_id: object = _UNSET,
    ) -> "Plan":
        """更新指定引用；未传入的字段保持不变（默认参数不覆盖现有值）。"""
        update: dict[str, Any] = {"updated_at": utc_now().isoformat()}
        if committed_revision_id is not _UNSET:
            update["committed_revision_id"] = committed_revision_id
        if candidate_revision_id is not _UNSET:
            update["candidate_revision_id"] = candidate_revision_id
        if working_revision_id is not _UNSET:
            update["working_revision_id"] = working_revision_id
        if latest_report_id is not _UNSET:
            update["latest_report_id"] = latest_report_id
        return self.model_copy(update=update)


class RevisionStateMachine:
    """PlanRevision 状态机（合法转换表；terminal 不回退；复用 B01 RevisionStatus）。"""

    _ALLOWED: dict[RevisionStatus, frozenset[RevisionStatus]] = {
        RevisionStatus.WORKING: frozenset(),
        RevisionStatus.CANDIDATE: frozenset({
            RevisionStatus.PREVIEW, RevisionStatus.DISCARDED,
        }),
        RevisionStatus.PREVIEW: frozenset({
            RevisionStatus.APPROVED, RevisionStatus.EDIT_REQUESTED,
            RevisionStatus.REJECTED, RevisionStatus.DISCARDED,
        }),
        RevisionStatus.EDIT_REQUESTED: frozenset({
            RevisionStatus.PREVIEW, RevisionStatus.DISCARDED,
        }),
        RevisionStatus.APPROVED: frozenset({
            RevisionStatus.COMMITTED, RevisionStatus.DISCARDED,
        }),
        RevisionStatus.REJECTED: frozenset({RevisionStatus.DISCARDED}),
        RevisionStatus.COMMITTED: frozenset(),
        RevisionStatus.DISCARDED: frozenset(),
    }

    @classmethod
    def transition(cls, current: RevisionStatus, target: RevisionStatus) -> RevisionStatus:
        if current == target:
            return current  # 同态幂等
        if target not in cls._ALLOWED[current]:
            raise HarnessRuntimeError.from_error(
                code=ErrorCode.PLAN_REVISION_CONFLICT,
                message=(
                    f"非法 Revision 状态转换: {current.value} -> {target.value}"
                ),
            )
        return target


@runtime_checkable
class PlanRepository(Protocol):
    """Plan/Revision 仓储协议（owner/thread 归属校验、乐观并发）。"""

    def get_plan(self, plan_id: str, actor_user_id: str) -> Plan:
        """读取 Plan；不存在/无权限抛 HarnessRuntimeError。"""
        ...  # pragma: no cover

    def create_plan(self, plan_id: str, thread_id: str, owner_user_id: str) -> Plan:
        """创建空 Plan（无 committed/candidate）。"""
        ...  # pragma: no cover

    def append_working_revision(self, revision: PlanRevision, actor_user_id: str,
                                *, expected_revision_id: str | None,
                                expected_requirements_version: int | None = None) -> PlanRevision:
        """CAS append; old snapshots and approval references remain unchanged."""
        ...  # pragma: no cover

    def add_revision(self, revision: PlanRevision, actor_user_id: str) -> PlanRevision:
        """登记一条 revision（须为当前 owner、初始 CANDIDATE、base 同 Plan/Thread）。

        不提供公开 ``update_plan``：Plan 引用只能经 add_revision/commit/
        transition_status 的内部私有路径变更，避免调用方绕过状态机直接覆盖。
        """
        ...  # pragma: no cover

    def replace_candidate_revision(self, expected_revision_id: str,
                                   revision: PlanRevision,
                                   actor_user_id: str) -> PlanRevision:
        """CAS 替换当前未保存候选；历史 revision 保留为 DISCARDED。"""
        ...  # pragma: no cover

    def get_revision(self, revision_id: str, actor_user_id: str) -> PlanRevision:
        """读取 revision；不存在/无权限抛错误。"""
        ...  # pragma: no cover

    def list_plans_by_thread(self, thread_id: str, actor_user_id: str) -> list[Plan]:
        """列出归属指定 Thread 且 owner 一致的 Plan（B07-C4 上下文引用来源）。

        仅返回 ``thread_id`` 与 ``owner_user_id`` 都匹配的 Plan——owner 不一致
        或归属其他 Thread 的 Plan 不出现于结果；无匹配返回空列表（Thread
        尚无 Plan 是正常状态，不是错误）。
        """
        ...  # pragma: no cover


class InMemoryPlanRepository:
    """内存 Plan/Revision 仓储（测试替身）。

    命令面收紧：
    - ``add_revision`` 必须经 owner/author/Plan-Thread/base/初始状态校验；
    - ``commit`` 只接受当前 candidate、status=APPROVED、base 匹配的 Revision；
    - 不提供公开 ``update_plan``（无新架构消费者，移除以防绕过状态机覆盖）。

    乐观并发：``commit`` 要求 ``expected_base_revision_id ==
    revision.based_on_revision_id == 当前 committed_revision_id``，否则
    ``PLAN_REVISION_CONFLICT``；重复 commit/非当前 candidate/过期 base 均冲突。
    """

    def __init__(self, *, requirements_reader=None) -> None:
        # RLock：协调器联合锁域内（同线程）重入各方法自身的锁安全。
        self._lock = threading.RLock()
        self._plans: dict[str, Plan] = {}
        self._revisions: dict[str, PlanRevision] = {}
        self._requirements_reader = requirements_reader

    def _require_owner(self, plan: Plan, actor_user_id: str) -> None:
        if plan.owner_user_id != actor_user_id:
            raise HarnessRuntimeError.from_error(
                code=ErrorCode.THREAD_FORBIDDEN,
                message="无权访问该 Plan",
                details={"plan_id": plan.plan_id},
            )

    def append_working_revision(self, revision: PlanRevision, actor_user_id: str,
                                *, expected_revision_id: str | None,
                                expected_requirements_version: int | None = None) -> PlanRevision:
        with self._lock:
            plan = self.get_plan(revision.plan_id, actor_user_id)
            if expected_requirements_version is not None:
                if self._requirements_reader is None:
                    raise HarnessRuntimeError.from_error(code=ErrorCode.PLANNING_CAPABILITY_UNAVAILABLE,
                                                         message="工作稿需求版本守卫未装配")
                if self._requirements_reader(plan.thread_id, actor_user_id).version != expected_requirements_version:
                    raise HarnessRuntimeError.from_error(code=ErrorCode.PLANNING_DRAFT_CONFLICT,
                                                         message="需求版本已变化")
            if revision.created_by_user_id != actor_user_id:
                raise HarnessRuntimeError.from_error(code=ErrorCode.THREAD_FORBIDDEN,
                                                     message="工作版本作者与执行身份不一致")
            if (revision.thread_id != plan.thread_id
                    or revision.status is not RevisionStatus.WORKING
                    or revision.based_on_revision_id != expected_revision_id
                    or plan.working_revision_id != expected_revision_id
                    or revision.revision_id in self._revisions):
                raise HarnessRuntimeError.from_error(code=ErrorCode.PLAN_REVISION_CONFLICT,
                                                     message="工作稿版本已变化或版本归属不合法")
            self._revisions[revision.revision_id] = revision
            self._plans[plan.plan_id] = plan.copy_with(working_revision_id=revision.revision_id)
            return revision

    def get_plan(self, plan_id: str, actor_user_id: str) -> Plan:
        with self._lock:
            plan = self._plans.get(plan_id)
            if plan is None:
                raise HarnessRuntimeError.from_error(
                    code=ErrorCode.PLAN_REVISION_NOT_FOUND,
                    message=f"Plan 不存在: {plan_id}",
                    details={"plan_id": plan_id},
                )
            self._require_owner(plan, actor_user_id)
            return plan

    def create_plan(self, plan_id: str, thread_id: str, owner_user_id: str) -> Plan:
        with self._lock:
            if plan_id in self._plans:
                raise HarnessRuntimeError.from_error(
                    code=ErrorCode.PLAN_REVISION_CONFLICT,
                    message=f"Plan 已存在: {plan_id}",
                )
            plan = Plan(
                plan_id=plan_id, thread_id=thread_id, owner_user_id=owner_user_id,
            )
            self._plans[plan_id] = plan
            return plan

    def add_revision(self, revision: PlanRevision, actor_user_id: str) -> PlanRevision:
        """登记一条 revision（校验 owner/author/Plan-Thread/base/初始状态）。

        校验失败不写入、不改 candidate；成功则把 Plan.candidate_revision_id
        指向该 revision（Plan 聚合维护 active candidate）。不提供公开
        ``update_plan``，Plan 引用只经本方法与 commit/transition 内部变更。
        """
        with self._lock:
            plan = self._plans.get(revision.plan_id)
            if plan is None:
                raise HarnessRuntimeError.from_error(
                    code=ErrorCode.PLAN_REVISION_NOT_FOUND,
                    message=f"Plan 不存在: {revision.plan_id}",
                )
            # 1. actor 必须是 owner
            if plan.owner_user_id != actor_user_id:
                raise HarnessRuntimeError.from_error(
                    code=ErrorCode.THREAD_FORBIDDEN,
                    message="无权在该 Plan 登记 Revision",
                    details={"plan_id": plan.plan_id},
                )
            # 2. author 必须等于 actor（不得以他人身份登记）
            if revision.created_by_user_id != actor_user_id:
                raise HarnessRuntimeError.from_error(
                    code=ErrorCode.THREAD_FORBIDDEN,
                    message="Revision.author 与 actor 不一致",
                )
            # 3. Plan/Thread 归属完全一致
            if plan.thread_id != revision.thread_id:
                raise HarnessRuntimeError.from_error(
                    code=ErrorCode.PLAN_REVISION_CONFLICT,
                    message="Revision.thread_id 与 Plan.thread_id 不一致",
                )
            # 4. base 必须真实存在且属于同一 Plan/Thread（禁止跨 Plan/Thread base）
            if revision.based_on_revision_id is not None:
                base = self._revisions.get(revision.based_on_revision_id)
                if base is None:
                    raise HarnessRuntimeError.from_error(
                        code=ErrorCode.PLAN_REVISION_NOT_FOUND,
                        message=f"base Revision 不存在: {revision.based_on_revision_id}",
                    )
                if base.plan_id != revision.plan_id or base.thread_id != revision.thread_id:
                    raise HarnessRuntimeError.from_error(
                        code=ErrorCode.PLAN_REVISION_CONFLICT,
                        message="base Revision 不属于同一 Plan/Thread（跨 Plan/Thread base 被拒绝）",
                    )
            # 5. 初始状态只允许 CANDIDATE（禁止绕过状态机注入终态）
            if revision.status is not RevisionStatus.CANDIDATE:
                raise HarnessRuntimeError.from_error(
                    code=ErrorCode.PLAN_REVISION_CONFLICT,
                    message=f"Revision 初始状态必须 CANDIDATE，收到 {revision.status.value}",
                )
            # 6. revision_id 不得重复
            if revision.revision_id in self._revisions:
                raise HarnessRuntimeError.from_error(
                    code=ErrorCode.PLAN_REVISION_CONFLICT,
                    message=f"Revision 已存在: {revision.revision_id}",
                )
            # 7. active candidate 单活：存在未终态 candidate 时拒绝新增（须先 discard/edit）
            if plan.candidate_revision_id is not None:
                existing = self._revisions.get(plan.candidate_revision_id)
                if existing is not None and existing.status not in {
                    RevisionStatus.COMMITTED, RevisionStatus.DISCARDED,
                }:
                    raise HarnessRuntimeError.from_error(
                        code=ErrorCode.PLAN_REVISION_CONFLICT,
                        message=(
                            "已有 active candidate，须先 discard/edit 后才能新增"
                        ),
                    )
            self._revisions[revision.revision_id] = revision
            self._plans[revision.plan_id] = plan.copy_with(
                candidate_revision_id=revision.revision_id,
            )
            return revision

    def replace_candidate_revision(self, expected_revision_id: str,
                                   revision: PlanRevision,
                                   actor_user_id: str) -> PlanRevision:
        with self._lock:
            plan = self.get_plan(revision.plan_id, actor_user_id)
            if plan.candidate_revision_id != expected_revision_id:
                raise HarnessRuntimeError.from_error(
                    code=ErrorCode.PLAN_REVISION_CONFLICT,
                    message="工作稿版本已变化，请读取最新候选后再编辑",
                )
            current = self._revisions.get(expected_revision_id)
            if current is None or current.status not in {RevisionStatus.CANDIDATE, RevisionStatus.PREVIEW, RevisionStatus.EDIT_REQUESTED}:
                raise HarnessRuntimeError.from_error(
                    code=ErrorCode.PLAN_REVISION_CONFLICT,
                    message="当前候选状态不允许编辑",
                )
            self._revisions[expected_revision_id] = current.with_status(RevisionStatus.DISCARDED)
            self._plans[plan.plan_id] = plan.copy_with(candidate_revision_id=None)
            try:
                return self.add_revision(revision, actor_user_id)
            except Exception:
                self._revisions[expected_revision_id] = current
                self._plans[plan.plan_id] = plan
                raise

    def get_revision(self, revision_id: str, actor_user_id: str) -> PlanRevision:
        with self._lock:
            revision = self._revisions.get(revision_id)
            if revision is None:
                raise HarnessRuntimeError.from_error(
                    code=ErrorCode.PLAN_REVISION_NOT_FOUND,
                    message=f"Revision 不存在: {revision_id}",
                    details={"revision_id": revision_id},
                )
            plan = self._plans[revision.plan_id]
            self._require_owner(plan, actor_user_id)
            return revision

    def list_plans(self, actor_user_id: str) -> list[Plan]:
        """列出 actor 拥有的 Plan（读取 seam，B06 canonical API 使用）。"""
        with self._lock:
            return [
                plan for plan in self._plans.values()
                if plan.owner_user_id == actor_user_id
            ]

    def list_plans_by_thread(self, thread_id: str, actor_user_id: str) -> list[Plan]:
        """列出归属指定 Thread 且 owner 一致的 Plan（B07-C4 上下文引用来源）。"""
        with self._lock:
            return [
                plan for plan in self._plans.values()
                if plan.thread_id == thread_id
                and plan.owner_user_id == actor_user_id
            ]

    def list_saved_plans(
        self, actor_user_id: str, *, limit: int, cursor: str | None = None,
    ) -> tuple[list[PlanRevision], str | None]:
        """已保存规划列表（B07-C14 GET /plans 数据源）。

        仅 committed 指针非空且指向的 revision 为 COMMITTED 的 plan（被
        新 revision 取代的历史 committed 行不入列）；owner 过滤在本层；
        稳定排序 ``(committed_at, plan_id)`` 倒序 + keyset 分页
        （``limit + 1`` 探页）。返回 ``(revisions, next_cursor)``。
        thread 删除过滤在端点层（本仓储不感知 Thread 生命周期）；
        artifact/draft 引用由端点层经各自仓储投影（避免跨仓储依赖）。
        非法 cursor/limit → ValueError（API 层 422，与 threads list_page
        同一模式）。
        """
        if not isinstance(limit, int) or isinstance(limit, bool) or limit < 1:
            raise ValueError("limit 必须是不小于 1 的整数")
        keyset = decode_keyset_cursor(cursor) if cursor is not None else None
        with self._lock:
            rows = []
            for plan in self._plans.values():
                if (
                    plan.owner_user_id != actor_user_id
                    or plan.committed_revision_id is None
                ):
                    continue
                revision = self._revisions.get(plan.committed_revision_id)
                if revision is None or revision.status is not RevisionStatus.COMMITTED:
                    continue
                rows.append(revision)
        if keyset is not None:
            # committed_at 同为 UTC aware ISO 字符串：字典序 = 时间序。
            key_ts, key_plan_id = keyset[0].isoformat(), keyset[1]
            rows = [
                r for r in rows
                if ((r.committed_at or ""), r.plan_id) < (key_ts, key_plan_id)
            ]
        rows.sort(key=lambda r: ((r.committed_at or ""), r.plan_id), reverse=True)
        has_more = len(rows) > limit
        page = rows[:limit]
        next_cursor = None
        if has_more and page:
            last = page[-1]
            next_cursor = encode_keyset_cursor(
                datetime.fromisoformat(last.committed_at), last.plan_id,
            )
        return page, next_cursor

    def list_revisions(self, plan_id: str, actor_user_id: str) -> list[PlanRevision]:
        """按 plan 列出 revision（owner 校验后，B06 canonical API 使用）。"""
        with self._lock:
            plan = self._plans.get(plan_id)
            if plan is None:
                raise HarnessRuntimeError.from_error(
                    code=ErrorCode.PLAN_REVISION_NOT_FOUND,
                    message=f"Plan 不存在: {plan_id}",
                )
            self._require_owner(plan, actor_user_id)
            return [
                r for r in self._revisions.values() if r.plan_id == plan_id
            ]

    def commit(
        self,
        plan_id: str,
        revision_id: str,
        expected_base_revision_id: str | None,
        actor_user_id: str,
    ) -> PlanRevision:
        """提交当前 candidate revision；验证 owner/candidate/base/status/并发。"""
        with self._lock:
            plan = self._plans.get(plan_id)
            if plan is None:
                raise HarnessRuntimeError.from_error(
                    code=ErrorCode.PLAN_REVISION_NOT_FOUND,
                    message=f"Plan 不存在: {plan_id}",
                )
            self._require_owner(plan, actor_user_id)
            revision = self._revisions.get(revision_id)
            if revision is None or revision.plan_id != plan_id:
                raise HarnessRuntimeError.from_error(
                    code=ErrorCode.PLAN_REVISION_NOT_FOUND,
                    message=f"Revision 不存在或不属于该 Plan: {revision_id}",
                )
            # 只允许提交当前 candidate（不得提交任意同 Plan Revision）
            if plan.candidate_revision_id != revision_id:
                raise HarnessRuntimeError.from_error(
                    code=ErrorCode.PLAN_REVISION_CONFLICT,
                    message=(
                        f"Revision 不是当前 candidate（candidate="
                        f"{plan.candidate_revision_id!r}）"
                    ),
                )
            # base 双重校验：expected base == revision.based_on == 当前 committed
            if revision.based_on_revision_id != expected_base_revision_id:
                raise HarnessRuntimeError.from_error(
                    code=ErrorCode.PLAN_REVISION_CONFLICT,
                    message="expected base 与 Revision.based_on_revision_id 不一致",
                )
            if plan.committed_revision_id != expected_base_revision_id:
                raise HarnessRuntimeError.from_error(
                    code=ErrorCode.PLAN_REVISION_CONFLICT,
                    message=(
                        f"乐观并发冲突：expected base {expected_base_revision_id!r}，"
                        f"当前 committed {plan.committed_revision_id!r}"
                    ),
                )
            if revision.status is RevisionStatus.COMMITTED:
                raise HarnessRuntimeError.from_error(
                    code=ErrorCode.PLAN_REVISION_CONFLICT,
                    message=f"Revision 已提交，禁止重复 commit: {revision_id}",
                )
            if revision.status is not RevisionStatus.APPROVED:
                raise HarnessRuntimeError.from_error(
                    code=ErrorCode.PLAN_REVISION_CONFLICT,
                    message=f"Revision 必须 APPROVED 才能 commit，当前 {revision.status.value}",
                )
            committed = revision.with_status(RevisionStatus.COMMITTED).model_copy(
                update={"committed_at": utc_now().isoformat()},
            )
            self._revisions[revision_id] = committed
            self._plans[plan_id] = plan.copy_with(
                committed_revision_id=revision_id,
                candidate_revision_id=None,
            )
            return committed

    def transition_status(
        self,
        plan_id: str,
        revision_id: str,
        target: RevisionStatus,
        actor_user_id: str,
    ) -> PlanRevision:
        """按状态机推进 revision 状态（preview/approve/reject/discard/cancel/edit_requested）。

        只允许推进**当前 candidate**；discard/reject 只清除与该 revision 匹配的
        candidate 引用，绝不触碰 committed_revision_id；terminal 不回退。
        """
        with self._lock:
            plan = self._plans.get(plan_id)
            if plan is None:
                raise HarnessRuntimeError.from_error(
                    code=ErrorCode.PLAN_REVISION_NOT_FOUND,
                    message=f"Plan 不存在: {plan_id}",
                )
            self._require_owner(plan, actor_user_id)
            revision = self._revisions.get(revision_id)
            if revision is None or revision.plan_id != plan_id:
                raise HarnessRuntimeError.from_error(
                    code=ErrorCode.PLAN_REVISION_NOT_FOUND,
                    message=f"Revision 不存在或不属于该 Plan: {revision_id}",
                )
            # 只推进当前 candidate（防止对已 committed/旧 candidate 操作）
            if plan.candidate_revision_id != revision_id:
                raise HarnessRuntimeError.from_error(
                    code=ErrorCode.PLAN_REVISION_CONFLICT,
                    message=f"Revision 不是当前 candidate: {revision_id}",
                )
            new_status = RevisionStateMachine.transition(revision.status, target)
            updated = revision.with_status(new_status)
            self._revisions[revision_id] = updated
            # discard（含 reject→discard / cancel）：仅清除匹配的 candidate 引用
            if new_status is RevisionStatus.DISCARDED:
                self._plans[plan_id] = plan.copy_with(candidate_revision_id=None)
            return updated

    @property
    def lock(self) -> threading.RLock:
        """仓储锁（跨仓储协调器以联合锁构成单一原子域，B07-C12.1）。

        RLock：协调器持锁调用本仓储方法时同线程重入不死锁。
        """
        return self._lock

    def rollback_report_registration(self, new_revision_id, *, plan, revision):
        """联合锁内回滚本次未提交登记；不触碰历史或已保存版本。"""
        registered = self._revisions.get(new_revision_id)
        if registered is not None:
            if registered.status is not RevisionStatus.CANDIDATE or registered.plan_id != plan.plan_id:
                raise ValueError("只能回滚本次未提交的报告工作稿")
            del self._revisions[new_revision_id]
        self.restore_candidate_state(plan.plan_id, revision.revision_id, plan=plan, revision=revision)

    def restore_candidate_state(
        self, plan_id: str, revision_id: str, *, revision: PlanRevision,
        plan: Plan,
    ) -> None:
        """恢复 plan/revision 原引用（跨仓储协调器的同步补偿 seam）。

        仅当调用方已持有 ``lock``（联合锁域内）且传入的是变更前捕获的
        原对象时语义正确：本仓储全部变更为替换式（``with_status``/
        ``copy_with`` 新对象），放回原引用即回到变更前状态。
        """
        self._revisions[revision_id] = revision
        self._plans[plan_id] = plan
