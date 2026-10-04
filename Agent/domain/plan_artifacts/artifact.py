# -*- coding: utf-8 -*-
"""Artifact 领域模型（正式规格 §3.3 / P-API-03）。

- ``Artifact`` 绑定不可变 Revision（revision_id），不绑定可变 Plan 当前内容；
- 状态机与 B01 ``ArtifactStatus`` 一致：requested → generating → ready /
  failed / expired；非法转换显式失败；
- 同一 revision+format 重复请求幂等（返回已有 Artifact）；
- 不实现真实 PDF/HTML 渲染、MinIO 上传、文件写入或下载 URL；
- 不把 Artifact 正文/二进制/密钥/绝对路径写入领域对象。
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
    ArtifactStatus,
    ErrorCode,
    new_artifact_id,
    utc_now,
    validate_id,
)
from Agent.core.contracts.immutable import freeze_immutable_value, unfreeze_json
from Agent.core.contracts import HarnessRuntimeError

from .plan import InMemoryPlanRepository, PlanRevision, RevisionStatus

__all__ = ["Artifact", "ArtifactStateMachine", "ArtifactService", "InMemoryArtifactService"]


class Artifact(BaseModel):
    """一个不可变 Revision 所属的生成产物（§3.3）。"""

    model_config = ConfigDict(frozen=True, extra="forbid")

    artifact_id: str = Field(min_length=1)
    revision_id: str = Field(min_length=1, description="必须绑定不可变 Revision")
    plan_id: str = Field(min_length=1)
    thread_id: str = Field(min_length=1)
    owner_user_id: str = Field(min_length=1)
    format: str = Field(default="pdf", description="v1.0 仅 pdf/html")
    status: ArtifactStatus = Field(default=ArtifactStatus.REQUESTED)
    request_parameters: dict[str, Any] = Field(
        default_factory=dict, description="生成请求参数的受控快照"
    )
    metadata: dict[str, Any] = Field(
        default_factory=dict, description="可展示 metadata"
    )
    error_summary: str | None = Field(
        default=None, description="失败原因的安全摘要（不含内部对象/路径）"
    )
    created_at: str = Field(default_factory=lambda: utc_now().isoformat())
    updated_at: str = Field(default_factory=lambda: utc_now().isoformat())

    @field_validator("artifact_id")
    @classmethod
    def _artifact_canonical(cls, value: str) -> str:
        return validate_id("artifact_id", value)

    @field_validator("revision_id")
    @classmethod
    def _revision_canonical(cls, value: str) -> str:
        return validate_id("revision_id", value)

    @field_validator("plan_id")
    @classmethod
    def _plan_canonical(cls, value: str) -> str:
        return validate_id("plan_id", value)

    @field_validator("thread_id")
    @classmethod
    def _thread_canonical(cls, value: str) -> str:
        return validate_id("thread_id", value)

    @model_validator(mode="after")
    def _freeze_nested(self) -> "Artifact":
        object.__setattr__(self, "request_parameters",
                           freeze_immutable_value(self.request_parameters))
        object.__setattr__(self, "metadata",
                           freeze_immutable_value(self.metadata))
        return self

    @field_serializer("request_parameters", "metadata", when_used="json")
    def _ser_nested(self, value: Any) -> Any:
        return unfreeze_json(value)

    def with_status(self, status: ArtifactStatus) -> "Artifact":
        return self.model_copy(
            update={"status": status, "updated_at": utc_now().isoformat()},
        )

    def fail(self, safe_summary: str) -> "Artifact":
        return self.model_copy(
            update={"status": ArtifactStatus.FAILED,
                    "error_summary": safe_summary,
                    "updated_at": utc_now().isoformat()},
        )


class ArtifactStateMachine:
    """Artifact 状态机（复用 B01 ArtifactStatus；terminal 不回退）。"""

    _ALLOWED: dict[ArtifactStatus, frozenset[ArtifactStatus]] = {
        ArtifactStatus.REQUESTED: frozenset({
            ArtifactStatus.GENERATING, ArtifactStatus.FAILED, ArtifactStatus.EXPIRED,
        }),
        ArtifactStatus.GENERATING: frozenset({
            ArtifactStatus.READY, ArtifactStatus.FAILED, ArtifactStatus.EXPIRED,
        }),
        ArtifactStatus.READY: frozenset({ArtifactStatus.EXPIRED}),
        ArtifactStatus.FAILED: frozenset(),
        ArtifactStatus.EXPIRED: frozenset(),
    }

    @classmethod
    def transition(cls, current: ArtifactStatus, target: ArtifactStatus) -> ArtifactStatus:
        if current == target:
            return current
        if target not in cls._ALLOWED[current]:
            raise HarnessRuntimeError.from_error(
                code=ErrorCode.TOOL_ERROR,
                message=f"非法 Artifact 状态转换: {current.value} -> {target.value}",
            )
        return target


@runtime_checkable
class ArtifactService(Protocol):
    """Artifact 生命周期协议（生成/查询；不实现真实渲染/存储）。"""

    def request(
        self, revision: PlanRevision, format: str, actor_user_id: str,
    ) -> Artifact:
        """从不可变 Revision 请求 Artifact；同 revision+format 幂等返回已有。"""
        ...  # pragma: no cover

    def get(self, artifact_id: str, actor_user_id: str) -> Artifact:
        """读取 Artifact；不存在/无权限抛错误。"""
        ...  # pragma: no cover

    def get_content(
        self, artifact_id: str, actor_user_id: str,
    ) -> tuple[str, str]:
        """读取报告正文（B07-C14）；owner 语义与 ``get`` 一致。

        不存在 / 无正文占位抛错误（同码同文案）；返回 ``(format, content)``。
        """
        ...  # pragma: no cover

    def find_for_revision(
        self, revision_id: str, format: str, actor_user_id: str,
    ) -> Artifact | None:
        """按 (revision, format) 查找 actor 可见的 Artifact（B07-C14 投影用）。

        不存在 / 不可见（owner 不符）返回 ``None``（列表聚合读不泄露
        存在性）；与 ``request`` 不同——只读投影，不创建、无副作用。
        """
        ...  # pragma: no cover


class InMemoryArtifactService:
    """内存 Artifact 服务（测试替身）：绑定不可变 Revision，幂等去重。

    B07-C14：正文存 side-map（不进入 Artifact 域对象——域边界与 MySQL
    content 列等价）；``record_finalized_report``/``discard_for_revision``
    仅限候选协调器**联合锁原子域内**调用（互斥由联合锁保证，本类锁不
    参与 finalize 路径，避免与 ``request`` 的既有锁序成环）。
    """

    def __init__(self, plan_repo: InMemoryPlanRepository) -> None:
        self._plan_repo = plan_repo
        self._lock = threading.Lock()
        self._artifacts: dict[str, Artifact] = {}
        self._by_revision_format: dict[tuple[str, str], str] = {}
        self._content_by_artifact_id: dict[str, str] = {}
        # finalize 联动"待定"键：补偿只允许回滚本次联动写入/升级的记录，
        # 不得误删既有已渲染 artifact（真·防覆盖对象）。
        self._pending_finalize_keys: set[tuple[str, str]] = set()

    def _require_owner(self, artifact_owner: str, actor_user_id: str) -> None:
        if artifact_owner != actor_user_id:
            raise HarnessRuntimeError.from_error(
                code=ErrorCode.THREAD_FORBIDDEN,
                message="无权访问该 Artifact",
            )

    def request(
        self, revision: PlanRevision, format: str, actor_user_id: str,
    ) -> Artifact:
        """从不可变 Revision 请求 Artifact；同 revision+format 幂等返回已有。"""
        with self._lock:
            # Artifact 必须从不可变 Revision 生成：revision 须已存在且绑定 owner
            stored = self._plan_repo.get_revision(revision.revision_id, actor_user_id)
            if stored.thread_id != revision.thread_id or stored.plan_id != revision.plan_id:
                raise HarnessRuntimeError.from_error(
                    code=ErrorCode.PLAN_REVISION_CONFLICT,
                    message="Revision owner/thread 不一致，Artifact 拒绝生成",
                )
            key = (revision.revision_id, format)
            existing_id = self._by_revision_format.get(key)
            if existing_id is not None:
                existing = self._artifacts[existing_id]
                self._require_owner(existing.owner_user_id, actor_user_id)
                return existing  # 幂等去重：同 revision+format 返回已有
            artifact = Artifact(
                artifact_id=validate_id("artifact_id", _new_artifact_id()),
                revision_id=revision.revision_id,
                plan_id=revision.plan_id,
                thread_id=revision.thread_id,
                owner_user_id=actor_user_id,
                format=format,
                status=ArtifactStatus.REQUESTED,
            )
            self._artifacts[artifact.artifact_id] = artifact
            self._by_revision_format[key] = artifact.artifact_id
            return artifact

    def get(self, artifact_id: str, actor_user_id: str) -> Artifact:
        with self._lock:
            artifact = self._artifacts.get(artifact_id)
            if artifact is None:
                raise HarnessRuntimeError.from_error(
                    code=ErrorCode.PLAN_REVISION_NOT_FOUND,
                    message=f"Artifact 不存在: {artifact_id}",
                )
            self._require_owner(artifact.owner_user_id, actor_user_id)
            return artifact

    def get_content(
        self, artifact_id: str, actor_user_id: str,
    ) -> tuple[str, str]:
        """读取报告正文（B07-C14）；owner 语义与 ``get`` 一致。

        无正文占位 → 固定文案"报告内容不存在"；返回 ``(format, content)``。
        """
        with self._lock:
            artifact = self._artifacts.get(artifact_id)
            if artifact is None:
                raise HarnessRuntimeError.from_error(
                    code=ErrorCode.PLAN_REVISION_NOT_FOUND,
                    message=f"Artifact 不存在: {artifact_id}",
                )
            self._require_owner(artifact.owner_user_id, actor_user_id)
            content = self._content_by_artifact_id.get(artifact_id)
        if not content:
            raise HarnessRuntimeError.from_error(
                code=ErrorCode.PLAN_REVISION_NOT_FOUND, message="报告内容不存在",
            )
        return artifact.format, content

    # ---- finalize 联动（仅限候选协调器联合锁原子域内调用） -----------------

    def record_finalized_report(
        self, revision: PlanRevision, *, format: str, content: str,
        metadata: dict | None,
    ) -> Artifact:
        """最终确认同步渲染产出落库（B07-C14；D-9 三分支）。

        无行 → 直写 ready（同步渲染无 generating 阶段，REQUESTED 跳态）；
        命中占位（无正文）→ 升级为 ready（不构成对已渲染 artifact 的
        覆盖）；已 ready 且有正文 → 原样复用（C14.1 防覆盖语义）。
        """
        key = (revision.revision_id, format)
        existing_id = self._by_revision_format.get(key)
        if existing_id is not None:
            existing = self._artifacts[existing_id]
            if self._content_by_artifact_id.get(existing_id):
                return existing  # 真·防覆盖：已渲染 artifact 原样复用
            upgraded = existing.with_status(ArtifactStatus.READY)
            if metadata is not None:
                upgraded = upgraded.model_copy(update={"metadata": metadata})
            self._artifacts[existing_id] = upgraded
            self._content_by_artifact_id[existing_id] = content
            self._pending_finalize_keys.add(key)
            return upgraded
        artifact = Artifact(
            artifact_id=validate_id("artifact_id", _new_artifact_id()),
            revision_id=revision.revision_id,
            plan_id=revision.plan_id,
            thread_id=revision.thread_id,
            owner_user_id=revision.created_by_user_id,
            format=format,
            status=ArtifactStatus.READY,
            metadata=metadata,
        )
        self._artifacts[artifact.artifact_id] = artifact
        self._by_revision_format[key] = artifact.artifact_id
        self._content_by_artifact_id[artifact.artifact_id] = content
        self._pending_finalize_keys.add(key)
        return artifact

    def discard_for_revision(self, revision_id: str, format: str) -> None:
        """finalize 失败补偿：移除本次联动写入/升级的记录（联合锁域内）。

        仅 ``_pending_finalize_keys`` 内的键会被移除（含升级前的无正文
        占位——占位无用户可见内容，移除后重试 finalize 经 D-9 重新产
        ready，状态等价）；既有已渲染 artifact 不受补偿影响。
        """
        key = (revision_id, format)
        if key not in self._pending_finalize_keys:
            return
        self._pending_finalize_keys.discard(key)
        artifact_id = self._by_revision_format.get(key)
        if artifact_id is None:
            return
        self._artifacts.pop(artifact_id, None)
        self._content_by_artifact_id.pop(artifact_id, None)
        self._by_revision_format.pop(key, None)

    def confirm_for_revision(self, revision_id: str, format: str) -> None:
        """finalize 成功后解除待定（补偿不再可能触碰该 artifact）。"""
        self._pending_finalize_keys.discard((revision_id, format))

    def find_for_revision(
        self, revision_id: str, format: str, actor_user_id: str,
    ) -> Artifact | None:
        """按 (revision, format) 查找 actor 可见的 Artifact（B07-C14）。

        不存在 / owner 不符返回 None（列表聚合读不泄露存在性）；只读
        投影，不创建。
        """
        with self._lock:
            artifact_id = self._by_revision_format.get((revision_id, format))
            if artifact_id is None:
                return None
            artifact = self._artifacts[artifact_id]
            if artifact.owner_user_id != actor_user_id:
                return None
            return artifact

    def mark_generating(self, artifact_id: str, actor_user_id: str) -> Artifact:
        """requested → generating（内部/测试用：模拟生成开始）。"""
        return self._transition(artifact_id, ArtifactStatus.GENERATING, actor_user_id)

    def mark_ready(self, artifact_id: str, actor_user_id: str) -> Artifact:
        """generating → ready。"""
        return self._transition(artifact_id, ArtifactStatus.READY, actor_user_id)

    def mark_failed(self, artifact_id: str, actor_user_id: str, safe_summary: str) -> Artifact:
        """generating → failed（安全摘要，不含内部对象/路径）。"""
        with self._lock:
            artifact = self._artifacts[artifact_id]
            self._require_owner(artifact.owner_user_id, actor_user_id)
            ArtifactStateMachine.transition(artifact.status, ArtifactStatus.FAILED)
            updated = artifact.fail(safe_summary)
            self._artifacts[artifact_id] = updated
            return updated

    def _transition(self, artifact_id: str, target: ArtifactStatus, actor_user_id: str) -> Artifact:
        with self._lock:
            artifact = self._artifacts[artifact_id]
            self._require_owner(artifact.owner_user_id, actor_user_id)
            new_status = ArtifactStateMachine.transition(artifact.status, target)
            updated = artifact.with_status(new_status)
            self._artifacts[artifact_id] = updated
            return updated


def _new_artifact_id() -> str:
    """本地别名：ID 生成的唯一入口是 ``core.contracts.new_artifact_id``。

    保留别名而非直接改三处调用，是为了让"这里用的是规范 ID 工厂"这件事在
    调用点可读；规范工厂自带 ``validate_id`` 形态校验，本地另写一份就会绕过。
    """
    return new_artifact_id()
