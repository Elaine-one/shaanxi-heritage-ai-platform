# -*- coding: utf-8 -*-
"""ArtifactService 的 MySQL 实现。

与 ``InMemoryArtifactService`` 保持同一语义：
- ``request``：revision 须经 plan_repo.get_revision 存在且 owner 一致；
  thread/plan 不一致 → PLAN_REVISION_CONFLICT；同 revision+format 幂等：
  请求与 finalize 用 Plan 行锁串行，后到者回读已提交记录；
- ``get``：不存在 → PLAN_REVISION_NOT_FOUND；owner 不符 → THREAD_FORBIDDEN；
- ``get_content``：owner 语义与 ``get`` 一致；新正文来自私有对象存储，旧版兼容 ``content`` 列，
  不进入 Artifact 域对象；无正文占位统一"报告内容不存在"；
- ``mark_generating``/``mark_ready``/``mark_failed``：状态机校验
  （ArtifactStateMachine），failed 写安全摘要；
- Artifact 只绑定不可变 Revision，不改变 Revision 或 Plan（无此类写路径）。
"""

from __future__ import annotations

import json
import uuid

import pymysql

from Agent.core.contracts import ArtifactStatus, ErrorCode, utc_now, validate_id
from Agent.core.contracts.protocols import unfreeze_json
from Agent.domain.plan_artifacts.artifact import Artifact, ArtifactStateMachine
from Agent.domain.plan_artifacts.plan import PlanRevision
from Agent.runtime import HarnessRuntimeError

from .connection import PersistenceConnectionPool
from .plan_store import MySqlPlanStore

__all__ = ["MySqlArtifactStore"]

_COLUMNS = (
    "artifact_id, revision_id, plan_id, thread_id, owner_user_id, format, "
    "status, request_parameters, metadata, error_summary, created_at, "
    "updated_at, content"
)


def _err(code: ErrorCode, message: str) -> HarnessRuntimeError:
    return HarnessRuntimeError.from_error(code=code, message=message)


def _dump(value) -> str:
    return json.dumps(unfreeze_json(value), ensure_ascii=False)


def _row_to_artifact(row) -> Artifact:
    (artifact_id, revision_id, plan_id, thread_id, owner_user_id, format_,
     status, request_parameters, metadata, error_summary,
     created_at, updated_at, _content) = row
    # content 正文不进入 Artifact 域对象（域边界：正文只在读取端点承载）。
    return Artifact(
        artifact_id=artifact_id,
        revision_id=revision_id,
        plan_id=plan_id,
        thread_id=thread_id,
        owner_user_id=owner_user_id,
        format=format_,
        status=ArtifactStatus(status),
        request_parameters=(
            json.loads(request_parameters) if request_parameters else {}
        ),
        metadata=json.loads(metadata) if metadata else None,
        error_summary=error_summary,
        created_at=created_at,
        updated_at=updated_at,
    )


class MySqlArtifactStore:
    """Artifact 持久化（绑定不可变 Revision；幂等去重经唯一键）。"""

    def __init__(self, pool: PersistenceConnectionPool,
                 plan_repo: MySqlPlanStore, objects=None) -> None:
        self._pool = pool
        self._plan_repo = plan_repo
        # 对象标识在 metadata 中；历史 SQL 正文只用于兼容读取。
        self._objects = objects

    @staticmethod
    def _require_owner(artifact_owner: str, actor_user_id: str) -> None:
        if artifact_owner != actor_user_id:
            raise HarnessRuntimeError.from_error(
                code=ErrorCode.THREAD_FORBIDDEN,
                message="无权访问该 Artifact",
            )

    @staticmethod
    def _lock_active_thread_in(cur, thread_id: str, actor_user_id: str) -> None:
        """Thread shared lock before Plan/Artifact writes (global lock order)."""
        cur.execute("SELECT user_id,status FROM threads WHERE thread_id=%s "
                    "LOCK IN SHARE MODE", (thread_id,))
        row = cur.fetchone()
        if row is not None and (row[0] != actor_user_id or row[1] != "active"):
            raise _err(ErrorCode.THREAD_FORBIDDEN, "无权访问该报告")

    @staticmethod
    def _artifact_scope(cur, artifact_id: str):
        cur.execute("SELECT thread_id FROM artifacts WHERE artifact_id=%s",
                    (artifact_id,))
        return cur.fetchone()

    @staticmethod
    def _fetch(cur, artifact_id: str) -> Artifact | None:
        cur.execute(
            f"SELECT {_COLUMNS} FROM artifacts WHERE artifact_id = %s",
            (artifact_id,),
        )
        row = cur.fetchone()
        return _row_to_artifact(row) if row else None

    def request(self, revision: PlanRevision, format: str,
                actor_user_id: str) -> Artifact:
        # Artifact 必须从不可变 Revision 生成：revision 须已存在且绑定 owner
        # （plan_repo.get_revision 内部完成 owner 校验：403/404 语义保留）
        stored = self._plan_repo.get_revision(revision.revision_id, actor_user_id)
        if stored.thread_id != revision.thread_id \
                or stored.plan_id != revision.plan_id:
            raise _err(
                ErrorCode.PLAN_REVISION_CONFLICT,
                "Revision owner/thread 不一致，Artifact 拒绝生成",
            )
        now = utc_now().isoformat()
        with self._pool.transaction() as cur:
            # A request that starts after revocation must not create a row;
            # one already inside this transaction commits before the revoke.
            self._lock_active_thread_in(cur, revision.thread_id, actor_user_id)
            # 当前 schema 没有 (revision_id, format) 唯一键，不能靠"先查后插"
            # 撞键去重。与 finalize 一样先锁 Plan 行，让两条写路径串行：后到者
            # 读取已提交的 ready/placeholder，不会各插一行。
            cur.execute(
                "SELECT 1 FROM plans WHERE plan_id = %s AND owner_user_id = %s FOR UPDATE",
                (revision.plan_id, actor_user_id),
            )
            if cur.fetchone() is None:
                raise _err(ErrorCode.THREAD_FORBIDDEN, "无权为该计划生成 Artifact")
            cur.execute(
                "SELECT artifact_id FROM artifacts "
                "WHERE revision_id = %s AND format = %s",
                (revision.revision_id, format),
            )
            row = cur.fetchone()
            if row:
                existing = self._fetch(cur, row[0])
                self._require_owner(existing.owner_user_id, actor_user_id)
                return existing  # 幂等去重
            artifact = Artifact(
                artifact_id=validate_id("artifact_id", str(uuid.uuid4())),
                revision_id=revision.revision_id,
                plan_id=revision.plan_id,
                thread_id=revision.thread_id,
                owner_user_id=actor_user_id,
                format=format,
                status=ArtifactStatus.REQUESTED,
                created_at=now,
                updated_at=now,
            )
            try:
                cur.execute(
                    f"INSERT INTO artifacts ({_COLUMNS}) "
                    "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
                    (
                        artifact.artifact_id, artifact.revision_id,
                        artifact.plan_id, artifact.thread_id,
                        artifact.owner_user_id, artifact.format,
                        artifact.status.value,
                        _dump(artifact.request_parameters),
                        _dump(artifact.metadata)
                        if artifact.metadata is not None else None,
                        artifact.error_summary,
                        artifact.created_at, artifact.updated_at,
                        None,  # content：占位请求无正文（v8 列；finalize 同步写入）
                    ),
                )
            except pymysql.err.IntegrityError:
                # 约束冲突只回滚当前语句：同事务 locking-read 重读并幂等返回
                # 已有记录；重读不到则按冲突返回，禁止裸 IntegrityError 出
                # POST /artifacts。
                cur.execute(
                    "SELECT artifact_id FROM artifacts "
                    "WHERE revision_id = %s AND format = %s FOR UPDATE",
                    (revision.revision_id, format),
                )
                winner = cur.fetchone()
                if winner is None:
                    raise _err(
                        ErrorCode.PLAN_REVISION_CONFLICT,
                        "Artifact 并发写入冲突，请重试",
                    ) from None
                existing = self._fetch(cur, winner[0])
                self._require_owner(existing.owner_user_id, actor_user_id)
                return existing
        return artifact

    def _require_active_thread(self, thread_id, actor_user_id):
        with self._pool.connection() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT user_id,status FROM threads WHERE thread_id=%s",
                            (thread_id,))
                row = cur.fetchone()
        # Missing Thread rows are legacy store-level fixtures; the API pair
        # check remains the authority. An explicit deletion always denies.
        if row is not None and (row[0] != actor_user_id or row[1] != "active"):
            raise _err(ErrorCode.THREAD_FORBIDDEN, "无权访问该报告")

    def get(self, artifact_id: str, actor_user_id: str) -> Artifact:
        with self._pool.connection() as conn:
            with conn.cursor() as cur:
                artifact = self._fetch(cur, artifact_id)
        if artifact is None:
            raise _err(
                ErrorCode.PLAN_REVISION_NOT_FOUND,
                f"Artifact 不存在: {artifact_id}",
            )
        self._require_owner(artifact.owner_user_id, actor_user_id)
        self._require_active_thread(artifact.thread_id, actor_user_id)
        return artifact

    def find_for_revision(
        self, revision_id: str, format: str, actor_user_id: str,
    ) -> Artifact | None:
        """按 (revision, format) 查找 actor 可见的 Artifact。

        不存在 / owner 不符返回 None（列表聚合读不泄露存在性）；普通
        快照读（投影查询不参与写竞争）；只读投影，不创建。
        """
        with self._pool.connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    f"SELECT {_COLUMNS} FROM artifacts "
                    "WHERE revision_id = %s AND format = %s",
                    (revision_id, format),
                )
                row = cur.fetchone()
        if row is None:
            return None
        artifact = _row_to_artifact(row)
        if artifact.owner_user_id != actor_user_id:
            return None
        return artifact

    def get_content(
        self, artifact_id: str, actor_user_id: str,
    ) -> tuple[str, str]:
        """读取报告正文：owner 语义与 ``get`` 一致。

        不存在 → PLAN_REVISION_NOT_FOUND（不泄露存在性）；跨 owner →
        THREAD_FORBIDDEN（同码同文案）；无正文占位（历史占位行 /
        POST artifacts 请求行）→ 固定文案"报告内容不存在"。
        返回 ``(format, content)``。
        """
        with self._pool.connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT owner_user_id, format, content, thread_id, metadata "
                    "FROM artifacts WHERE artifact_id = %s",
                    (artifact_id,),
                )
                row = cur.fetchone()
        if row is None:
            raise _err(
                ErrorCode.PLAN_REVISION_NOT_FOUND,
                f"Artifact 不存在: {artifact_id}",
            )
        owner_user_id, format_, content, thread_id, metadata = row
        self._require_owner(owner_user_id, actor_user_id)
        self._require_active_thread(thread_id, actor_user_id)
        storage = (json.loads(metadata) if isinstance(metadata, str) else metadata or {}).get("body_storage")
        if storage:
            import hashlib
            try:
                if storage["backend"] != "minio" or self._objects is None:
                    raise ValueError("object storage unavailable")
                data = self._objects.get(storage["key"])
                if len(data) != storage["size"] or hashlib.sha256(data).hexdigest() != storage["sha256"]:
                    raise ValueError("object integrity mismatch")
                content = data.decode("utf-8")
            except Exception as exc:
                raise _err(ErrorCode.TOOL_ERROR, "报告文件暂不可读取，请稍后重试") from exc
        if not content:
            raise _err(ErrorCode.PLAN_REVISION_NOT_FOUND, "报告内容不存在")
        return format_, content

    def mark_generating(self, artifact_id: str, actor_user_id: str) -> Artifact:
        return self._transition(
            artifact_id, ArtifactStatus.GENERATING, actor_user_id
        )

    def mark_ready(self, artifact_id: str, actor_user_id: str) -> Artifact:
        return self._transition(artifact_id, ArtifactStatus.READY, actor_user_id)

    def mark_failed(self, artifact_id: str, actor_user_id: str,
                    safe_summary: str) -> Artifact:
        with self._pool.transaction() as cur:
            scope = self._artifact_scope(cur, artifact_id)
            if scope is None:
                raise _err(ErrorCode.PLAN_REVISION_NOT_FOUND,
                           f"Artifact 不存在: {artifact_id}")
            self._lock_active_thread_in(cur, scope[0], actor_user_id)
            artifact = self._fetch_for_update(cur, artifact_id)
            self._require_owner(artifact.owner_user_id, actor_user_id)
            ArtifactStateMachine.transition(artifact.status, ArtifactStatus.FAILED)
            updated = artifact.fail(safe_summary)
            cur.execute(
                "UPDATE artifacts SET status = %s, error_summary = %s, "
                "updated_at = %s WHERE artifact_id = %s",
                (updated.status.value, updated.error_summary,
                 updated.updated_at, artifact_id),
            )
        return updated

    @staticmethod
    def _fetch_for_update(cur, artifact_id: str) -> Artifact:
        cur.execute(
            f"SELECT {_COLUMNS} FROM artifacts WHERE artifact_id = %s FOR UPDATE",
            (artifact_id,),
        )
        row = cur.fetchone()
        if row is None:
            raise _err(
                ErrorCode.PLAN_REVISION_NOT_FOUND,
                f"Artifact 不存在: {artifact_id}",
            )
        return _row_to_artifact(row)

    def _transition(self, artifact_id: str, target: ArtifactStatus,
                    actor_user_id: str) -> Artifact:
        with self._pool.transaction() as cur:
            scope = self._artifact_scope(cur, artifact_id)
            if scope is None:
                raise _err(ErrorCode.PLAN_REVISION_NOT_FOUND,
                           f"Artifact 不存在: {artifact_id}")
            self._lock_active_thread_in(cur, scope[0], actor_user_id)
            artifact = self._fetch_for_update(cur, artifact_id)
            self._require_owner(artifact.owner_user_id, actor_user_id)
            new_status = ArtifactStateMachine.transition(artifact.status, target)
            updated_at = utc_now().isoformat()
            cur.execute(
                "UPDATE artifacts SET status = %s, updated_at = %s "
                "WHERE artifact_id = %s",
                (new_status.value, updated_at, artifact_id),
            )
        return artifact.with_status(new_status).model_copy(
            update={"updated_at": updated_at},
        )
