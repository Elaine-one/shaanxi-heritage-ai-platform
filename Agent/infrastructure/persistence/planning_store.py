# -*- coding: utf-8 -*-
"""PlanningDraft 持久化的 MySQL 实现（``planning_drafts`` 表）。

语义边界（镜像 :mod:`Agent.domain.planning`）：
- ``create_or_get``：每 Thread 至多一份草稿（``uq_planning_draft_thread``
  UNIQUE）；写事务先锁 Thread 与既有草稿行，已有草稿时返回既有行并
  校验 actor——跨用户访问统一按 ``THREAD_FORBIDDEN`` 拒绝（不泄露
  存在性差异）；
- ``get``/``get_by_thread``：owner 不符 → ``THREAD_FORBIDDEN``；
- ``update``：乐观并发（``WHERE version = %s``），版本不匹配 →
  ``PLANNING_DRAFT_CONFLICT``（409），由调用方重新读取后重试；
- 偏好快照（manual/favorite）是服务端在写入时从 allow-list 实时数据
  构建的投影 JSON：不含用户名、邮箱、Cookie、会话或完整收藏业务行；
- 无跨库外键：Thread 归属与 owner 校验在本层完成（与 plan_store 一致）。

并发：Thread 共享锁用于阻止删除期间继续写入；草稿行锁
（``SELECT ... FOR UPDATE``）与版本 CAS 约束并发更新。读取路径只读连接，
连接池为同步 pymysql 池（与其他 owner store 一致）。
"""

from __future__ import annotations

import json
import logging
from contextlib import contextmanager

from pydantic import ValidationError

from Agent.core.contracts import ErrorCode, utc_now
from Agent.domain.planning_draft.planning import (
    FavoritePreference,
    PlanningDraft,
    PlanningDraftStatus,
    PlanningRequirements,
    validate_status_transition,
)
from Agent.runtime import HarnessRuntimeError

from .connection import PersistenceConnectionPool

__all__ = [
    "MySqlPlanningDraftStore", "StorageDataError", "storage_row",
    "rows_with_isolation",
]

_LOG = logging.getLogger(__name__)

_DRAFT_COLUMNS = (
    "draft_id, thread_id, actor_user_id, status, requirements, "
    "manual_preferences, favorite_snapshot, version, created_at, updated_at"
)


class StorageDataError(HarnessRuntimeError):
    """仓储存量行数据反序列化失败（存储数据损坏/旧词表残留）。

    这是**存储数据错误**通道，不是请求校验：payload 恒为 500 ``TOOL_ERROR``
    固定安全文案（见 ``api_v1.errors`` 专属 handler），不得伪装成 422
    ``VALIDATION_ERROR``。列表读取逐行隔离跳过坏行；单行读取按本错误
    整读失败。
    """


@contextmanager
def storage_row(kind: str, row_id, raw_status=None):
    """仓储行反序列化边界：可识别数据错误 → ``StorageDataError``。

    只隔离**可识别的存储数据错误**（JSON/枚举词表/键缺失/域值对象校验），
    并记录含行标识与原始状态的告警；结构性错误（如 SELECT 列数与解包
    不匹配）是代码/部署错误，原样抛出，绝不吞掉。供本层各
    ``_row_to_*`` 行转换函数统一使用。
    """
    try:
        yield
    except (ValueError, KeyError, ValidationError) as exc:
        _raise_storage_data_error(kind, row_id, raw_status, exc)
    except HarnessRuntimeError as exc:
        if exc.error.code is not ErrorCode.VALIDATION_ERROR:
            raise
        _raise_storage_data_error(kind, row_id, raw_status, exc)


def _raise_storage_data_error(kind: str, row_id, raw_status, exc: Exception) -> None:
    """记录坏行告警（draft/revision 标识 + 原始状态，仅入日志不回显）并抛
    ``StorageDataError``。"""
    _LOG.warning(
        "存储行反序列化失败（列表读取将跳过该行，单行读取整读拒绝）: "
        "table=%s id=%r status=%r cause=%r",
        kind, row_id, raw_status, exc,
    )
    raise StorageDataError.from_error(
        code=ErrorCode.TOOL_ERROR, message="服务器内部错误", retryable=True,
    ) from exc


def rows_with_isolation(rows, convert):
    """行级异常隔离列表装配：坏行（``StorageDataError``）跳过——告警已在
    ``storage_row`` 边界记录；结构性/编程错误原样抛出，不吞。"""
    models: list = []
    for row in rows:
        try:
            models.append(convert(row))
        except StorageDataError:
            continue
    return models


def _err(code: ErrorCode, message: str, **details) -> HarnessRuntimeError:
    return HarnessRuntimeError.from_error(
        code=code, message=message, details=details or None
    )


def _dump(value) -> str:
    return json.dumps(value, ensure_ascii=False)


def _iso(value):
    """时间戳列归一化：驱动可能返回 datetime，统一为 ISO 字符串
    （与 thread_store 读侧约定一致）。"""
    return value.isoformat() if hasattr(value, "isoformat") else value


def _preferences_from_storage(data, *, priority: str):
    entries: list[FavoritePreference] = []
    for item in data or []:
        if not isinstance(item, dict):
            raise _err(ErrorCode.VALIDATION_ERROR, "草稿偏好快照结构不合法")
        entries.append(FavoritePreference(
            heritage_id=item["heritage_id"], name=item["name"],
            category=item.get("category", ""), region=item.get("region", ""),
            image_ref=item.get("image_ref"), priority=priority,
            position=item["position"],
        ))
    return tuple(entries)


def _row_to_draft(row) -> PlanningDraft:
    # 结构投影（列数/顺序）在边界外：与 SELECT 不匹配是代码错误，不隔离。
    (draft_id, thread_id, actor_user_id, status, requirements,
     manual_preferences, favorite_snapshot, version, created_at,
     updated_at) = row
    with storage_row("planning_drafts", draft_id, status):
        return PlanningDraft(
            draft_id=draft_id,
            thread_id=thread_id,
            actor_user_id=actor_user_id,
            status=PlanningDraftStatus(status),
            requirements=PlanningRequirements.from_storage(json.loads(requirements)),
            manual_preferences=_preferences_from_storage(
                json.loads(manual_preferences), priority="manual"
            ),
            favorite_preferences=_preferences_from_storage(
                json.loads(favorite_snapshot), priority="favorites"
            ),
            version=version,
            created_at=_iso(created_at),
            updated_at=_iso(updated_at),
        )


def _draft_row_values(draft: PlanningDraft) -> tuple:
    return (
        draft.draft_id, draft.thread_id, draft.actor_user_id,
        draft.status.value, _dump(draft.requirements.as_storage_dict()),
        _dump([p.as_public_dict() for p in draft.manual_preferences]),
        _dump([p.as_public_dict() for p in draft.favorite_preferences]),
        draft.version, draft.created_at, draft.updated_at,
    )


class MySqlPlanningDraftStore:
    """PlanningDraft 持久化 owner（满足规划草稿仓储协议 + list seam）。"""

    def __init__(self, pool: PersistenceConnectionPool) -> None:
        self._pool = pool

    # ---- 内部读取（须在已持有的事务/连接中调用） --------------------------

    @staticmethod
    def _fetch_draft(cur, draft_id: str, *, for_update: bool) -> PlanningDraft | None:
        sql = f"SELECT {_DRAFT_COLUMNS} FROM planning_drafts WHERE draft_id = %s"
        if for_update:
            sql += " FOR UPDATE"
        cur.execute(sql, (draft_id,))
        row = cur.fetchone()
        return _row_to_draft(row) if row else None

    @staticmethod
    def _fetch_draft_by_thread(
        cur, thread_id: str, *, for_update: bool
    ) -> PlanningDraft | None:
        sql = f"SELECT {_DRAFT_COLUMNS} FROM planning_drafts WHERE thread_id = %s"
        if for_update:
            sql += " FOR UPDATE"
        cur.execute(sql, (thread_id,))
        row = cur.fetchone()
        return _row_to_draft(row) if row else None

    @staticmethod
    def _lock_active_thread(cur, thread_id: str) -> None:
        """Shared Thread lock held to commit: deletion's UPDATE must wait."""
        cur.execute("SELECT status FROM threads WHERE thread_id=%s LOCK IN SHARE MODE",
                    (thread_id,))
        row = cur.fetchone()
        if row is not None and row[0] != "active":
            raise _err(ErrorCode.THREAD_FORBIDDEN, "会话已删除，不能写入规划草稿")

    @staticmethod
    def _require_owner(draft: PlanningDraft, actor_user_id: str) -> None:
        if draft.actor_user_id != actor_user_id:
            raise _err(
                ErrorCode.THREAD_FORBIDDEN,
                "无权访问该规划草稿", draft_id=draft.draft_id,
            )

    # ---- 协议方法 ---------------------------------------------------------

    def create_or_get(
        self, draft: PlanningDraft, actor_user_id: str
    ) -> tuple[PlanningDraft, bool]:
        """插入新草稿；thread 已有草稿时返回既有草稿（幂等 create-or-get）。

        返回 ``(draft, created)``。既有草稿 owner 与请求 actor 不符时按
        ``THREAD_FORBIDDEN`` 拒绝（不区分"不存在"与"非本人"）。
        """
        with self._pool.transaction() as cur:
            self._lock_active_thread(cur, draft.thread_id)
            existing = self._fetch_draft_by_thread(cur, draft.thread_id, for_update=True)
            if existing is not None:
                self._require_owner(existing, actor_user_id)
                return existing, False
            cur.execute(
                f"INSERT INTO planning_drafts ({_DRAFT_COLUMNS}) "
                "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
                _draft_row_values(draft),
            )
            return draft, True

    def get(self, draft_id: str, actor_user_id: str) -> PlanningDraft:
        with self._pool.connection() as conn:
            with conn.cursor() as cur:
                draft = self._fetch_draft(cur, draft_id, for_update=False)
        if draft is None:
            raise _err(
                ErrorCode.PLANNING_DRAFT_NOT_FOUND,
                f"规划草稿不存在: {draft_id}", draft_id=draft_id,
            )
        self._require_owner(draft, actor_user_id)
        return draft

    def clear_thread(self, thread_id: str) -> int:
        with self._pool.transaction() as cur:
            return self.clear_thread_in(cur, thread_id)

    def clear_thread_in(self, cur, thread_id: str) -> int:
        """Same deletion on the caller's transaction (receipt stays atomic)."""
        cur.execute("DELETE FROM planning_drafts WHERE thread_id=%s", (thread_id,))
        return int(cur.rowcount or 0)

    def get_by_thread(
        self, thread_id: str, actor_user_id: str
    ) -> PlanningDraft | None:
        with self._pool.connection() as conn:
            with conn.cursor() as cur:
                draft = self._fetch_draft_by_thread(
                    cur, thread_id, for_update=False
                )
        if draft is None:
            return None
        self._require_owner(draft, actor_user_id)
        return draft

    def list_by_actor(self, actor_user_id: str) -> list[PlanningDraft]:
        """当前用户全部草稿（更新时间倒序；bootstrap 摘要用）。

        行级异常隔离：单条无法反序列化的坏行（如旧状态词表残留）记录
        告警后跳过，不阻断整个列表/Bootstrap；编程错误（结构性不匹配）
        不在此隔离范围，原样抛出。
        """
        with self._pool.connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    f"SELECT {_DRAFT_COLUMNS} FROM planning_drafts "
                    "WHERE actor_user_id = %s ORDER BY updated_at DESC, draft_id DESC",
                    (actor_user_id,),
                )
                rows = cur.fetchall()
        return rows_with_isolation(rows, _row_to_draft)

    def update(
        self, draft: PlanningDraft, *, expected_version: int
    ) -> PlanningDraft:
        """乐观并发更新（版本不匹配 → ``PLANNING_DRAFT_CONFLICT``）。

        写事务内再次锁定并复核版本（跨连接 stale 写必然失败），成功后
        写入新版本行。
        """
        with self._pool.transaction() as cur:
            self._lock_active_thread(cur, draft.thread_id)
            current = self._fetch_draft(cur, draft.draft_id, for_update=True)
            if current is None:
                raise _err(
                    ErrorCode.PLANNING_DRAFT_NOT_FOUND,
                    f"规划草稿不存在: {draft.draft_id}", draft_id=draft.draft_id,
                )
            self._require_owner(current, draft.actor_user_id)
            if current.version != expected_version:
                raise _err(
                    ErrorCode.PLANNING_DRAFT_CONFLICT,
                    "规划草稿已被更新，请刷新后重试",
                    draft_id=draft.draft_id,
                    current_version=current.version,
                )
            cur.execute(
                "UPDATE planning_drafts SET status = %s, requirements = %s, "
                "manual_preferences = %s, favorite_snapshot = %s, "
                "version = %s, updated_at = %s WHERE draft_id = %s "
                "AND version = %s",
                (
                    draft.status.value,
                    _dump(draft.requirements.as_storage_dict()),
                    _dump([p.as_public_dict() for p in draft.manual_preferences]),
                    _dump([p.as_public_dict() for p in draft.favorite_preferences]),
                    draft.version, draft.updated_at,
                    draft.draft_id, expected_version,
                ),
            )
        return draft

    def transition_status(
        self, draft_id: str, actor_user_id: str, *,
        expected_status: PlanningDraftStatus,
        target_status: PlanningDraftStatus,
        expected_version: int | None = None,
    ) -> PlanningDraft | None:
        """CAS 状态推进；与字段更新共用递增 ``version``。

        ``expected_version`` 可选，用于对话工具在行锁内验证需求快照。
        ``updated_at`` 随状态推进刷新。仅当当前状态等于 ``expected_status`` 时经领域
        状态机校验后推进，返回推进后的草稿；不匹配（并发已改写）返回
        ``None``，由调用方按冲突如实处理（不静默重写状态）。
        """
        with self._pool.transaction() as cur:
            cur.execute("SELECT thread_id FROM planning_drafts WHERE draft_id=%s", (draft_id,))
            row = cur.fetchone()
            if row is not None:
                self._lock_active_thread(cur, row[0])
            return self._transition_status_in(
                cur, draft_id, actor_user_id,
                expected_status=expected_status, target_status=target_status,
                expected_version=expected_version,
            )

    def _transition_status_in(
        self, cur, draft_id: str, actor_user_id: str, *,
        expected_status: PlanningDraftStatus,
        target_status: PlanningDraftStatus,
        expected_version: int | None = None,
    ) -> PlanningDraft | None:
        """cursor 级 CAS 状态推进（供本类与跨仓储协调器在同一事务内复用）。

        语义与公开方法一致：FOR UPDATE 读取 + owner 校验 + CAS 命中后
        经领域状态机推进；**状态推进递增 version**（字段更新与状态推进
        共用同一乐观并发凭据——并发 stale 编辑/状态动作在下次写入时
        得到 409，不静默改写已推进状态）；调用方负责事务边界。
        """
        current = self._fetch_draft(cur, draft_id, for_update=True)
        if current is None:
            raise _err(
                ErrorCode.PLANNING_DRAFT_NOT_FOUND,
                f"规划草稿不存在: {draft_id}", draft_id=draft_id,
            )
        self._require_owner(current, actor_user_id)
        if current.status is not expected_status or (
            expected_version is not None and current.version != expected_version
        ):
            return None
        validate_status_transition(expected_status, target_status)
        cur.execute(
            "UPDATE planning_drafts SET status = %s, version = %s, "
            "updated_at = %s WHERE draft_id = %s AND status = %s",
            (
                target_status.value, current.version + 1,
                utc_now().isoformat(),
                draft_id, expected_status.value,
            ),
        )
        return PlanningDraft(
            draft_id=current.draft_id,
            thread_id=current.thread_id,
            actor_user_id=current.actor_user_id,
            status=target_status,
            requirements=current.requirements,
            manual_preferences=current.manual_preferences,
            favorite_preferences=current.favorite_preferences,
            version=current.version + 1,
            created_at=current.created_at,
            updated_at=utc_now().isoformat(),
        )
