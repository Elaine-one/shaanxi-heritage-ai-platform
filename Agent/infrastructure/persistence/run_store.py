# -*- coding: utf-8 -*-
"""RunLifecycleStore 的 MySQL 实现（B07-C2 持久化 Harness）。

Run 生命周期的持久化 owner（v3 ``runs`` 表 + v4 ``execution_token`` 执行
租约列）：
- ``create_if_thread_free``：一个事务内完成"同 Thread 占用 Run 检查
  （``SELECT ... FOR UPDATE`` 串行化并发窗口；谓词 = nonterminal 状态
  **或** 仍持有执行租约）+ INSERT（含执行租约令牌原子写入）"——跨进程/
  跨实例的单 Thread 单 Run 守卫由数据库锁承担，不依赖进程内存；并发双
  INSERT 触发 InnoDB 死锁检测（1213）时按有界重试收敛（败者稳定得到
  busy 行）。执行租约与 Run 业务状态是不同维度：Run 行被取消落 terminal
  后业务状态不再占用，但原执行 task 未收敛（租约仍在）时 Thread 不放行；
- ``transition``：乐观并发状态推进（``UPDATE ... WHERE run_id=%s AND
  status=%s``），terminal 状态不可被改写；pending interaction / 错误摘要随
  状态推进原子写入；**不改写执行租约**（租约只经持有者 CAS 或孤儿回收
  变更）；
- ``acquire_resume``：resume 准入单事务原子（waiting→running + 清
  pending interaction + 取得新生命周期执行租约）；
- ``release_execution_lease``：持有者唯一释放路径（run_id + token 条件
  CAS；不可能误释放同 Run 新生命周期或其他 Run 的占用）；
- ``fail_orphaned_executing``：孤儿终态与租约回收策略（queued→cancelled、
  running→failed 并清空租约；terminal 残留租约清扫；
  waiting_for_user 合法停放不触碰）；**调用时机由部署方显式决定**（如
  进程重启后、启动任何执行者之前），本层不自动判定归属；
- ``clear_thread``：按 Thread 定向删除（Thread 删除协调语义的内部组成）；
  **不提供全表清空方法**；
- 全部查询参数化；跨库外键不存在（Thread/User 关联由 repository 层校验）。
"""

from __future__ import annotations

import json
from dataclasses import asdict
from datetime import datetime

import pymysql

from Agent.core.contracts import ErrorCode, RunStatus, utc_now
from Agent.core.contracts.errors import HarnessRuntimeError
from Agent.runtime.run_lifecycle import (
    RUN_KIND_GENERATION,
    PersistedRun,
    RunLifecycleStore,
    ThreadCounters,
)
from Agent.runtime.types import InteractionRequest

from .connection import PersistenceConnectionPool

__all__ = ["MySqlRunStore"]

_COLUMNS = (
    "run_id, thread_id, user_id, status, created_at, updated_at, "
    "pending_interaction, error_code, error_message, execution_token, "
    "run_kind, completion_event"
)

# §5 非 terminal 状态词表（同 Thread 单 nonterminal Run 守卫的检查范围）。
_NONTERMINAL = ("queued", "running", "waiting_for_user")
# §5 终态：terminal 行不可再转换（从 terminal 出发的任何 expected 均拒绝）。
_TERMINAL = ("completed", "failed", "cancelled")

# transition 可选字段的"未提供"哨兵（区别于显式 None=清除）。
_UNSET = object()


def _dump_interaction(interaction: InteractionRequest | None) -> str | None:
    """InteractionRequest（frozen dataclass）→ JSON 列文本。

    datetime 字段写 aware UTC ISO 字符串（与各 owner store 的时间戳列
    惯例一致）；读侧 ``_load_interaction`` 逆构造。
    """
    if interaction is None:
        return None
    payload = asdict(interaction)
    payload["created_at"] = interaction.created_at.isoformat()
    payload["expiry_at"] = (
        interaction.expiry_at.isoformat()
        if interaction.expiry_at is not None
        else None
    )
    return json.dumps(payload, ensure_ascii=False)


def _load_interaction(pending_interaction: str) -> InteractionRequest:
    payload = json.loads(pending_interaction)
    payload["created_at"] = datetime.fromisoformat(payload["created_at"])
    if payload["expiry_at"] is not None:
        payload["expiry_at"] = datetime.fromisoformat(payload["expiry_at"])
    return InteractionRequest(**payload)


def _row_to_run(row) -> PersistedRun:
    (run_id, thread_id, user_id, status, created_at, updated_at,
     pending_interaction, error_code, error_message,
     execution_token, run_kind, completion_event) = row
    interaction = None
    if pending_interaction:
        interaction = _load_interaction(pending_interaction)
    return PersistedRun(
        run_id=run_id,
        thread_id=thread_id,
        user_id=user_id,
        status=RunStatus(status),
        created_at=created_at,
        updated_at=updated_at,
        interaction=interaction,
        error_code=error_code,
        error_message=error_message,
        execution_token=execution_token,
        run_kind=run_kind,
        completion_event=completion_event,
    )


def _insert(cur, run: PersistedRun) -> None:
    if run.completion_event is not None:
        from Agent.runtime.completion import decode_completion
        if run.status is not RunStatus.COMPLETED:
            raise ValueError("Completion intent requires completed state")
        decode_completion(run.completion_event)
    cur.execute(
        f"INSERT INTO runs ({_COLUMNS}) "
        "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
        (
            run.run_id,
            run.thread_id,
            run.user_id,
            run.status.value,
            run.created_at,
            run.updated_at,
            _dump_interaction(run.interaction),
            run.error_code,
            run.error_message,
            run.execution_token,
            run.run_kind,
            run.completion_event,
        ),
    )


class MySqlRunStore:
    """Run 生命周期持久化（v3 ``runs`` 表；乐观并发状态推进）。"""

    def __init__(self, pool: PersistenceConnectionPool) -> None:
        self._pool = pool

    def create(self, run: PersistedRun) -> None:
        with self._pool.transaction() as cur:
            cur.execute(
                "SELECT run_id FROM runs WHERE run_id = %s", (run.run_id,)
            )
            if cur.fetchone():
                raise ValueError(f"Run 已存在: {run.run_id}")
            # Same tombstone fence as the guarded entry: a direct store create
            # must not insert into a Thread whose access was already revoked.
            cur.execute("SELECT status FROM threads WHERE thread_id=%s LOCK IN SHARE MODE",
                        (run.thread_id,))
            thread = cur.fetchone()
            if thread is not None and thread[0] != "active":
                raise HarnessRuntimeError.from_error(
                    code=ErrorCode.THREAD_NOT_FOUND, message="Thread 已删除")
            _insert(cur, run)

    def create_if_thread_free(
        self, run: PersistedRun
    ) -> PersistedRun | None:
        # 并发窗口说明：两个事务同时对该 Thread 的空区间 SELECT ... FOR
        # UPDATE（gap lock 相互兼容）后各自 INSERT，会触发 InnoDB 死锁检测
        # （错误 1213，败者事务被回滚）——此时另一事务必然正在提交同
        # Thread 的 Run。此处对 1213 有界重试：重试的 SELECT 在胜者提交后
        # 读到 busy 行，按 THREAD_BUSY 语义返回；无 busy 行才重试创建。
        # 非死锁错误原样抛出；超出重试次数抛最后一次异常，不静默吞没。
        last_exc: Exception | None = None
        for _ in range(3):
            try:
                return self._create_if_thread_free_once(run)
            except pymysql.err.OperationalError as exc:
                if not exc.args or exc.args[0] != 1213:
                    raise
                last_exc = exc
        assert last_exc is not None
        raise last_exc

    def _create_if_thread_free_once(
        self, run: PersistedRun
    ) -> PersistedRun | None:
        with self._pool.transaction() as cur:
            # Thread 删除在同一个 threads 行上 CAS；先锁 Thread 再锁 Run，
            # 阻止“删除已提交后仍新建 Run”的窗口。
            # Shared lock: concurrent starts do not serialize on the Thread row
            # (the Run guard below remains the single-winner gate), while a
            # deletion's exclusive UPDATE waits for this create to commit.
            cur.execute("SELECT status FROM threads WHERE thread_id=%s LOCK IN SHARE MODE",
                        (run.thread_id,))
            thread = cur.fetchone()
            # A missing row is rejected by the Harness owner before this store;
            # only an explicit DELETED row must block a racing create here.
            if thread is not None and thread[0] != "active":
                raise HarnessRuntimeError.from_error(
                    code=ErrorCode.THREAD_NOT_FOUND, message="Thread 已删除")
            # 占用谓词 = nonterminal 业务状态 OR 仍持有执行租约（原执行
            # task 未收敛的已取消 Run 同样不放行——B03 guard 语义在
            # "Run 行落 terminal"之后仍由租约维度延续，直至持有者 CAS
            # 释放或显式孤儿回收）。
            cur.execute(
                f"SELECT {_COLUMNS} FROM runs "
                f"WHERE thread_id = %s AND (status IN "
                f"({', '.join(['%s'] * len(_NONTERMINAL))}) "
                "OR execution_token IS NOT NULL) "
                # 多占用行并存（合法持久状态：running+租约 与 terminal 前崩
                # 溃残留的 terminal+租约 共存）时优先报告 nonterminal 行——
                # 真正阻塞 Thread 的 Run；选择仍需打破平局时 run_id 主键作
                # 唯一 tiebreaker（created_at 微秒时钟平局下仍确定性）。
                f"ORDER BY CASE WHEN status IN "
                f"({', '.join(['%s'] * len(_NONTERMINAL))}) THEN 0 ELSE 1 END, "
                "created_at, run_id LIMIT 1 FOR UPDATE",
                (run.thread_id, *_NONTERMINAL, *_NONTERMINAL),
            )
            busy_row = cur.fetchone()
            if busy_row is not None:
                return _row_to_run(busy_row)  # 调用方翻译为 THREAD_BUSY
            _insert(cur, run)
        return None

    def get(self, run_id: str) -> PersistedRun | None:
        with self._pool.connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    f"SELECT {_COLUMNS} FROM runs WHERE run_id = %s",
                    (run_id,),
                )
                row = cur.fetchone()
        return _row_to_run(row) if row else None

    def find_nonterminal_by_thread(
        self, thread_id: str
    ) -> PersistedRun | None:
        with self._pool.connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    f"SELECT {_COLUMNS} FROM runs "
                    f"WHERE thread_id = %s AND status IN ({', '.join(['%s'] * len(_NONTERMINAL))}) "
                    "ORDER BY created_at, run_id LIMIT 1",
                    (thread_id, *_NONTERMINAL),
                )
                row = cur.fetchone()
        return _row_to_run(row) if row else None

    def find_by_interaction(self, interaction_id: str) -> PersistedRun | None:
        with self._pool.connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    f"SELECT {_COLUMNS} FROM runs "
                    "WHERE pending_interaction IS NOT NULL "
                    "AND CONVERT(JSON_UNQUOTE(JSON_EXTRACT("
                    "pending_interaction, '$.interaction_id')) USING utf8mb4) = %s "
                    "LIMIT 1",
                    (interaction_id,),
                )
                row = cur.fetchone()
        return _row_to_run(row) if row else None

    def latest_by_thread(self, thread_id: str) -> PersistedRun | None:
        with self._pool.connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    f"SELECT {_COLUMNS} FROM runs "
                    "WHERE thread_id = %s ORDER BY created_at DESC, run_id DESC "
                    "LIMIT 1",
                    (thread_id,),
                )
                row = cur.fetchone()
        return _row_to_run(row) if row else None

    def list_by_thread(self, thread_id: str) -> list[PersistedRun]:
        with self._pool.connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    f"SELECT {_COLUMNS} FROM runs WHERE thread_id = %s "
                    "ORDER BY created_at, run_id", (thread_id,))
                rows = cur.fetchall()
        return [_row_to_run(row) for row in rows]

    def latest_generation_by_thread(self, thread_id: str) -> PersistedRun | None:
        """该 Thread 最近一次旅行候选生成 Run（v7 ``run_kind`` 词表过滤）。

        供"刷新/切换入口后状态恢复"查询生成进度（不含普通对话 Run）；
        无生成 Run 返回 ``None``。
        """
        with self._pool.connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    f"SELECT {_COLUMNS} FROM runs "
                    "WHERE thread_id = %s AND run_kind = %s "
                    "ORDER BY created_at DESC, run_id DESC LIMIT 1",
                    (thread_id, RUN_KIND_GENERATION),
                )
                row = cur.fetchone()
        return _row_to_run(row) if row else None

    def latest_active_by_thread(self, thread_id: str) -> PersistedRun | None:
        """该 Thread 最近一个非终态 Run（B07-C16 活动 Run 发现）。

        供前端刷新后重建事件订阅；终态 Run 不入结果（活动判定与
        Thread 占用同口径：queued/running/waiting_for_user）。
        """
        active = ("queued", "running", "waiting_for_user")
        placeholders = ", ".join(["%s"] * len(active))
        with self._pool.connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    f"SELECT {_COLUMNS} FROM runs "
                    f"WHERE thread_id = %s AND status IN ({placeholders}) "
                    "ORDER BY created_at DESC, run_id DESC LIMIT 1",
                    (thread_id, *active),
                )
                row = cur.fetchone()
        return _row_to_run(row) if row else None

    def transition(
        self,
        run_id: str,
        *,
        expected_status: RunStatus,
        target_status: RunStatus,
        pending_interaction: InteractionRequest | None = _UNSET,  # type: ignore[assignment]
        error_code: str | None = _UNSET,  # type: ignore[assignment]
        error_message: str | None = _UNSET,  # type: ignore[assignment]
        execution_token: str | None = None,
        completion_event: str | None = _UNSET,
        counters: "ThreadCounters | None" = None,
    ) -> bool:
        """状态转换（含终态）。``counters`` 非 None 时**同一事务内**累加
        Thread 级执行计数（T2-9）——状态与计数不可分裂（转换失败则计数不落；
        计数失败则状态回滚）。挂起分支传 None（不结算）。"""
        if expected_status.value in _TERMINAL:
            return False  # terminal 不可改写（不匹配任何合法转换）
        sets = ["status = %s", "updated_at = %s"]
        params: list = [target_status.value, utc_now().isoformat()]
        if completion_event is not _UNSET:
            from Agent.runtime.completion import decode_completion
            if target_status is not RunStatus.COMPLETED or completion_event is None:
                raise ValueError("Completion intent requires completed state")
            decode_completion(completion_event)
            sets.append("completion_event = %s")
            params.append(completion_event)
        if pending_interaction is not _UNSET:
            sets.append("pending_interaction = %s")
            params.append(_dump_interaction(pending_interaction))
        if error_code is not _UNSET:
            sets.append("error_code = %s")
            params.append(error_code)
        if error_message is not _UNSET:
            sets.append("error_message = %s")
            params.append(error_message)
        params.extend([run_id, expected_status.value])
        fence = ""
        if execution_token is not None:
            fence = " AND execution_token = %s"
            params.append(execution_token)
        with self._pool.transaction() as cur:
            cur.execute(
                f"UPDATE runs SET {', '.join(sets)} "
                "WHERE run_id = %s AND status = %s" + fence,
                params,
            )
            if cur.rowcount <= 0:
                return False
            if counters is not None:
                # T2-9：同事务累加（INSERT ... ON DUPLICATE KEY UPDATE 原子
                # 递增；updated_at 同事务刷新）。thread_id 取本 Run 行——
                # 不信任调用方传入的 thread（避免跨 Thread 串账）。
                cur.execute(
                    "SELECT thread_id FROM runs WHERE run_id = %s", (run_id,))
                row = cur.fetchone()
                if not row:
                    raise HarnessRuntimeError.from_error(
                        code=ErrorCode.RUN_NOT_FOUND,
                        message="Run 不存在（计数结算无法定位 Thread）")
                cur.execute(
                    "INSERT INTO thread_execution_counters "
                    "(thread_id, model_steps, tool_rounds, interaction_rounds, "
                    " question_count, updated_at) "
                    "VALUES (%s, %s, %s, %s, %s, %s) "
                    "ON DUPLICATE KEY UPDATE "
                    " model_steps = model_steps + VALUES(model_steps), "
                    " tool_rounds = tool_rounds + VALUES(tool_rounds), "
                    " interaction_rounds = interaction_rounds + VALUES(interaction_rounds), "
                    " question_count = question_count + VALUES(question_count), "
                    " updated_at = VALUES(updated_at)",
                    (row[0], counters.model_steps, counters.tool_rounds,
                     counters.interaction_rounds, counters.question_count,
                     utc_now().isoformat()))
            return True

    def thread_counters(self, thread_id: str) -> ThreadCounters | None:
        """读取 Thread 级执行计数（T2-9）；无行返回 None（从未结算）。"""
        with self._pool.transaction() as cur:
            cur.execute(
                "SELECT model_steps, tool_rounds, interaction_rounds, "
                "question_count FROM thread_execution_counters WHERE thread_id = %s",
                (thread_id,))
            row = cur.fetchone()
        if not row:
            return None
        return ThreadCounters(model_steps=int(row[0]), tool_rounds=int(row[1]),
                              interaction_rounds=int(row[2]),
                              question_count=int(row[3]))

    def clear_thread_counters(self, thread_id: str) -> int:
        """Thread 删除时清理计数行（owner 清单）；返回删除行数。"""
        with self._pool.transaction() as cur:
            return self.clear_thread_counters_in(cur, thread_id)

    def clear_thread_counters_in(self, cur, thread_id: str) -> int:
        """同一删除在调用方事务内执行（删除回执与计数证明原子）。"""
        cur.execute(
            "DELETE FROM thread_execution_counters WHERE thread_id = %s",
            (thread_id,))
        return int(cur.rowcount or 0)

    def acquire_recovery(self, run_id: str, *, actor_user_id: str,
                         expected_token: str | None, execution_token: str) -> bool:
        with self._pool.transaction() as cursor:
            cursor.execute("UPDATE runs SET execution_token=%s,updated_at=%s "
                "WHERE run_id=%s AND user_id=%s AND status='running' AND run_kind IS NULL "
                "AND execution_token <=> %s", (execution_token, utc_now().isoformat(),
                                               run_id, actor_user_id, expected_token))
            return cursor.rowcount == 1

    def acquire_resume(
        self, run_id: str, *, execution_token: str
    ) -> bool:
        """resume 准入（单事务原子）：waiting→running + 清 interaction +
        取得新生命周期执行租约（乐观并发 gate：状态已被并发改写即失败）。"""
        with self._pool.transaction() as cur:
            cur.execute(
                "UPDATE runs SET status = %s, updated_at = %s, "
                "pending_interaction = NULL, execution_token = %s "
                "WHERE run_id = %s AND status = %s AND execution_token IS NULL",
                (
                    RunStatus.RUNNING.value,
                    utc_now().isoformat(),
                    execution_token,
                    run_id,
                    RunStatus.WAITING_FOR_USER.value,
                ),
            )
            return cur.rowcount > 0

    def release_execution_lease(
        self, run_id: str, execution_token: str
    ) -> bool:
        """释放执行租约（持有者唯一释放路径；run_id + token 条件 CAS）。"""
        with self._pool.transaction() as cur:
            cur.execute(
                "UPDATE runs SET execution_token = NULL, updated_at = %s "
                "WHERE run_id = %s AND execution_token = %s",
                (utc_now().isoformat(), run_id, execution_token),
            )
            return cur.rowcount > 0

    def list_retireable_runs(self, *, cutoff, limit: int) -> list[PersistedRun]:
        """**只读**列候选自动退休 Run（T4-3）：terminal 且 updated_at < cutoff。

        不触碰 waiting_for_user（合法停放可恢复）与在途 Run；按 updated_at
        升序取前 ``limit`` 条（最老的先退休）。
        """
        if limit < 1:
            return []
        stamp = cutoff.isoformat() if hasattr(cutoff, "isoformat") else str(cutoff)
        with self._pool.transaction() as cur:
            cur.execute(
                f"SELECT {_COLUMNS} FROM runs "
                "WHERE status IN (%s, %s, %s) AND updated_at < %s "
                "ORDER BY updated_at, run_id LIMIT %s",
                (RunStatus.COMPLETED.value, RunStatus.FAILED.value,
                 RunStatus.CANCELLED.value, stamp, int(limit)),
            )
            return [_row_to_run(row) for row in cur.fetchall()]

    def list_inflight_runs(self) -> list[str]:
        """**只读**列出 queued/running 的 run_id（T4-1 启动扫描 report 模式）。

        不改变任何状态、不加锁、不触碰 waiting/terminal；按 created_at 排序
        便于报告核对。
        """
        with self._pool.transaction() as cur:
            cur.execute(
                "SELECT run_id FROM runs WHERE status IN (%s, %s) "
                "ORDER BY created_at, run_id",
                (RunStatus.QUEUED.value, RunStatus.RUNNING.value),
            )
            return [str(row[0]) for row in cur.fetchall()]

    def fail_orphaned_executing(
        self, *, error_code: str, error_message: str
    ) -> list[str]:
        """孤儿终态与执行租约回收策略（显式调用）：queued→cancelled、
        running→failed 并在同一 UPDATE 内清空执行租约；随后清扫 terminal
        但仍残留租约的行（执行者崩溃于 terminal 转换与租约释放之间）。

        waiting_for_user（合法停放）不触碰；同一事务内 ``FOR UPDATE``
        锁定后按 expected 状态逐行推进。启动窗口内（任何执行者开始工作
        之前）任何租约均为孤儿，清扫不改变业务状态、不计入返回值。
        """
        affected: list[str] = []
        now = utc_now().isoformat()
        with self._pool.transaction() as cur:
            cur.execute(
                f"SELECT {_COLUMNS} FROM runs "
                f"WHERE status IN ({', '.join(['%s'] * len(_NONTERMINAL[:2]))}) "
                # run_id tiebreaker：多实例并发回收时锁定顺序一致，避免
                # 交叉加锁死锁；行集相同，选择顺序不影响处理结果。
                "ORDER BY created_at, run_id FOR UPDATE",
                (*_NONTERMINAL[:2],),
            )
            rows = cur.fetchall()
            for row in rows:
                run = _row_to_run(row)
                target = (
                    RunStatus.CANCELLED
                    if run.status is RunStatus.QUEUED
                    else RunStatus.FAILED
                )
                cur.execute(
                    "UPDATE runs SET status = %s, updated_at = %s, "
                    "error_code = %s, error_message = %s, "
                    "execution_token = NULL "
                    "WHERE run_id = %s AND status = %s",
                    (target.value, now, error_code, error_message,
                     run.run_id, run.status.value),
                )
                if cur.rowcount > 0:
                    affected.append(run.run_id)
            # terminal 残留租约清扫：Run 已 terminal 即不存在活动执行者，
            # 残留租约必然为孤儿（不自动改写状态、不计入 affected）。
            cur.execute(
                "UPDATE runs SET execution_token = NULL, updated_at = %s "
                f"WHERE execution_token IS NOT NULL AND status IN "
                f"({', '.join(['%s'] * len(_TERMINAL))})",
                (now, *_TERMINAL),
            )
        return affected

    def cancel_thread_nonterminal(self, thread_id: str) -> int:
        """Bulk revocation for a deleted Thread (one statement, no Run loop).

        Access is already revoked by the Thread tombstone; this only settles
        the business status of every nonterminal Run so the site drain can
        proceed. Terminal Runs and execution leases are untouched.
        """
        now = utc_now().isoformat()
        with self._pool.transaction() as cur:
            cur.execute(
                "UPDATE runs SET status=%s,error_code=%s,error_message=%s,"
                "updated_at=%s WHERE thread_id=%s AND status IN "
                "('queued','running','waiting_for_user')",
                (RunStatus.CANCELLED.value, ErrorCode.RUN_CANCELLED.value,
                 "会话已删除", now, thread_id))
            return int(cur.rowcount or 0)

    def clear_thread(self, thread_id: str) -> int:
        with self._pool.transaction() as cur:
            cur.execute("DELETE FROM runs WHERE thread_id = %s", (thread_id,))
            return int(cur.rowcount or 0)
