# -*- coding: utf-8 -*-
"""Plan 与 PlanRevision 领域模型。

- ``Plan`` 是聚合入口：持有当前工作版本（``working_revision_id``）与最新
  报告（``latest_report_id``）引用，**不保存可变内容真相**；
- ``PlanRevision`` 是不可变工作快照：revision_id/plan_id/thread_id/基于版本/
  受控 payload/状态（恒 ``WORKING``）/创建者/时间；payload 递归不可变
  （复用 core 冻结规则）；新版本经仓储 CAS append 产生，旧快照不被改写；
- plan_id/thread_id/revision_id/based_on_revision_id 使用 core canonical
  校验；owner/author 只做非空校验，归属一致性由仓储拒绝。
- owner/thread 归属不一致必须拒绝，不得自动修正。
"""

from __future__ import annotations

import threading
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

__all__ = [
    "Plan",
    "PlanRevision",
    "PlanRepository",
    "InMemoryPlanRepository",
]

# 哨兵：Plan.copy_with 区分"未更新"与"显式置 None"。
_UNSET = object()


class PlanRevision(BaseModel):
    """一条不可变的工作稿快照。"""

    model_config = ConfigDict(frozen=True, extra="forbid")

    revision_id: str = Field(min_length=1)
    plan_id: str = Field(min_length=1)
    thread_id: str = Field(min_length=1)
    based_on_revision_id: str | None = Field(
        default=None, description="上一工作版本（base）"
    )
    payload: dict[str, Any] = Field(
        description="受控领域内容快照（递归不可变，禁止敏感对象）"
    )
    status: RevisionStatus = Field(default=RevisionStatus.WORKING)
    created_by_user_id: str = Field(min_length=1)
    created_at: str = Field(default_factory=lambda: utc_now().isoformat())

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


class Plan(BaseModel):
    """Plan 聚合入口：只引用工作版本与最新报告，不保存内容真相。"""

    model_config = ConfigDict(frozen=True, extra="forbid")

    plan_id: str = Field(min_length=1)
    thread_id: str = Field(min_length=1)
    owner_user_id: str = Field(min_length=1)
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

    @field_validator("working_revision_id")
    @classmethod
    def _revision_canonical(cls, value: str | None) -> str | None:
        return validate_id("revision_id", value) if value is not None else None

    def copy_with(
        self, *, working_revision_id: object = _UNSET,
        latest_report_id: object = _UNSET,
    ) -> "Plan":
        """更新指定引用；未传入的字段保持不变（默认参数不覆盖现有值）。"""
        update: dict[str, Any] = {"updated_at": utc_now().isoformat()}
        if working_revision_id is not _UNSET:
            update["working_revision_id"] = working_revision_id
        if latest_report_id is not _UNSET:
            update["latest_report_id"] = latest_report_id
        return self.model_copy(update=update)


@runtime_checkable
class PlanRepository(Protocol):
    """Plan/Revision 仓储协议（owner/thread 归属校验、乐观并发）。"""

    def get_plan(self, plan_id: str, actor_user_id: str) -> Plan:
        """读取 Plan；不存在/无权限抛 HarnessRuntimeError。"""
        ...  # pragma: no cover

    def create_plan(self, plan_id: str, thread_id: str, owner_user_id: str) -> Plan:
        """创建空 Plan（尚无工作版本）。"""
        ...  # pragma: no cover

    def append_working_revision(self, revision: PlanRevision, actor_user_id: str,
                                *, expected_revision_id: str | None,
                                expected_requirements_version: int | None = None) -> PlanRevision:
        """CAS append; old snapshots and approval references remain unchanged."""
        ...  # pragma: no cover


    def get_revision(self, revision_id: str, actor_user_id: str) -> PlanRevision:
        """读取 revision；不存在/无权限抛错误。"""
        ...  # pragma: no cover

    def list_plans_by_thread(self, thread_id: str, actor_user_id: str) -> list[Plan]:
        """列出归属指定 Thread 且 owner 一致的 Plan。

        仅返回 ``thread_id`` 与 ``owner_user_id`` 都匹配的 Plan——owner 不一致
        或归属其他 Thread 的 Plan 不出现于结果；无匹配返回空列表（Thread
        尚无 Plan 是正常状态，不是错误）。
        """
        ...  # pragma: no cover


class InMemoryPlanRepository:
    """内存 Plan/Revision 仓储（测试替身）。

    工作版本只经 ``append_working_revision`` 的 CAS 追加：校验 owner/
    author/Thread 归属、状态恒 ``WORKING``、base 与当前工作版本一致、
    revision_id 未占用；不提供公开 ``update_plan``。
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
        """列出 actor 拥有的 Plan（读取 seam，canonical API 使用）。"""
        with self._lock:
            return [
                plan for plan in self._plans.values()
                if plan.owner_user_id == actor_user_id
            ]

    def list_plans_by_thread(self, thread_id: str, actor_user_id: str) -> list[Plan]:
        """列出归属指定 Thread 且 owner 一致的 Plan。"""
        with self._lock:
            return [
                plan for plan in self._plans.values()
                if plan.thread_id == thread_id
                and plan.owner_user_id == actor_user_id
            ]


    def list_revisions(self, plan_id: str, actor_user_id: str) -> list[PlanRevision]:
        """按 plan 列出 revision（owner 校验后，canonical API 使用）。"""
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


    @property
    def lock(self) -> threading.RLock:
        """仓储锁（跨仓储协调器以联合锁构成单一原子域）。

        RLock：协调器持锁调用本仓储方法时同线程重入不死锁。
        """
        return self._lock


