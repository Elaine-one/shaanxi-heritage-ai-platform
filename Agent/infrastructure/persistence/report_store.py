"""Durable report identity and atomic publish, fenced by the Run execution token."""
from __future__ import annotations

import base64
import hashlib
import json
import logging
from uuid import uuid4

from Agent.core.contracts import ErrorCode, utc_now
from Agent.core.contracts.identities import new_report_operation_id
from Agent.domain.itinerary.activity_plan import ActivityPlan
from Agent.domain.plan_artifacts.report_operation import (
    ReportGoal, REPORT_TERMINATION_REASONS, terminal_operation_outcome)
from Agent.runtime import HarnessRuntimeError

_LOG = logging.getLogger(__name__)

_FIELDS = ("operation_id", "owner_user_id", "thread_id", "plan_id", "request_key",
           "source_revision_id", "requirements_version", "expected_latest_report_id", "input_fingerprint",
           "goal", "goal_state", "run_id", "execution_token", "status", "assessment",
           "result_artifact_id", "reason_code",
           "supersedes_operation_id", "created_at", "updated_at", "requirements_snapshot", "review_state")
GOAL_STATES = {"pending", "formed"}
_COLUMNS = ", ".join(_FIELDS)



def _error(code, message, details=None):
    return HarnessRuntimeError.from_error(code=code, message=message,
                                          details=details)


def _core_requirements_required():
    """可执行报告必须有来自用户的明确核心目标；返回可执行的修正指引。

    自然语言请求没有 UI 预建目标时，模型需要从真实用户消息/需求快照
    抽取明确目标，而不是反复提交空 core_requirements。
    """
    return _error(
        ErrorCode.VALIDATION_ERROR, "可执行攻略必须声明来自用户的核心目标",
        details={
            "kind": "report_core_requirements_required",
            "purpose": "executable",
            "next_step": (
                "读取真实用户消息与需求快照，至少在 core_requirements 填入一条"
                "用户明确提出的目标：日期/天数用 kind=date，必看非遗或体验用 "
                "kind=include_heritage，指定到访用 kind=visit，返程用 kind=return，"
                "其他明确安排用 kind=other，并填写用户原话 statement；不要把文风/"
                "格式当核心要求，也不要只传 []。若用户没有明确可执行核心目标、只想看"
                "意向预览，改为 purpose=draft。本次未创建或形成报告操作。")})


def _dump(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)


def _metadata(value):
    if not value:
        return {}
    try:
        return json.loads(value) if isinstance(value, str) else dict(value)
    except (TypeError, ValueError):
        return {}


def _record(row):
    if row is None:
        return None
    result = dict(zip(_FIELDS, row))
    result["goal"] = json.loads(result["goal"])
    result["requirements_snapshot"] = json.loads(result["requirements_snapshot"]) if result["requirements_snapshot"] else None
    result["review_state"] = json.loads(result["review_state"]) if result["review_state"] else None
    return result


class MySqlReportStore:
    def __init__(self, pool, objects=None):
        self._pool = pool
        # 报告正文的对象存储（MinIO）；None 时正文留在 MySQL content 列。
        self._objects = objects

    @staticmethod
    def _owned_thread(cursor, thread_id, actor):
        cursor.execute("SELECT user_id, status FROM threads WHERE thread_id=%s", (thread_id,))
        row = cursor.fetchone()
        if not row or row[0] != actor or row[1] != "active":
            raise _error(ErrorCode.THREAD_FORBIDDEN, "无权访问该会话报告")

    def _after_thread_lock(self):
        """No production effect; deterministic ordering tests override this."""
        return None

    def _lock_active_thread(self, cursor, thread_id, actor):
        """Shared Thread lock held to commit: deletion's exclusive revoke waits.

        The begin/publish/form_goal/bind_attempt/finish write paths start here,
        before the Run/Plan/Draft locks: a report either commits before access
        is revoked (order A) or sees the tombstone and is refused (order B).
        ``settle_orphaned`` and offline backfill use their own explicit scope
        and do not take this lock; the ordering guarantee above applies only
        to write paths that call this method.
        """
        cursor.execute("SELECT user_id, status FROM threads WHERE thread_id=%s "
                       "LOCK IN SHARE MODE", (thread_id,))
        row = cursor.fetchone()
        self._after_thread_lock()
        # 显式非 active 或 owner 不符一律拒绝；Thread 行缺失时本层不拦截，
        # 其存在性依赖上层 owner 校验。
        if row is not None and (row[0] != actor or row[1] != "active"):
            raise _error(ErrorCode.THREAD_FORBIDDEN, "无权访问该会话报告")

    @staticmethod
    def _run(cursor, run_id, token, thread_id, actor, *, allow_terminal=False):
        cursor.execute("SELECT thread_id,user_id,status,execution_token FROM runs WHERE run_id=%s FOR UPDATE", (run_id,))
        row = cursor.fetchone()
        if not row or row[0] != thread_id or row[1] != actor or not token or row[3] != token:
            raise _error(ErrorCode.PLAN_REVISION_CONFLICT, "报告执行尝试已失效")
        if not allow_terminal and row[2] != "running":
            raise _error(ErrorCode.RUN_CANCELLED, "报告执行已停止")
        return row[2]

    @staticmethod
    def _operation(cursor, operation_id, actor, *, lock=False):
        cursor.execute(f"SELECT {_COLUMNS} FROM report_operations WHERE operation_id=%s" + (" FOR UPDATE" if lock else ""), (operation_id,))
        result = _record(cursor.fetchone())
        if not result or result["owner_user_id"] != actor:
            raise _error(ErrorCode.PLAN_REVISION_NOT_FOUND, "报告操作不存在")
        return result

    def get(self, operation_id, actor):
        with self._pool.transaction() as cursor:
            record = self._operation(cursor, operation_id, actor)
            self._owned_thread(cursor, record["thread_id"], actor)
            return record

    def latest_for_thread(self, thread_id, actor):
        with self._pool.transaction() as cursor:
            self._owned_thread(cursor, thread_id, actor)
            cursor.execute(f"SELECT {_COLUMNS} FROM report_operations WHERE thread_id=%s AND owner_user_id=%s "
                           "ORDER BY created_at DESC,operation_id DESC LIMIT 1", (thread_id, actor))
            return _record(cursor.fetchone())

    def find_request(self, thread_id, actor, request_key):
        with self._pool.transaction() as cursor:
            self._owned_thread(cursor, thread_id, actor)
            cursor.execute(f"SELECT {_COLUMNS} FROM report_operations WHERE thread_id=%s AND owner_user_id=%s AND request_key=%s",
                           (thread_id, actor, request_key))
            return _record(cursor.fetchone())

    def find_open_for_run(self, thread_id, actor, run_id):
        """同 Run 的 open 操作（最新一条），供请求键丢失时复用同一操作。"""
        with self._pool.transaction() as cursor:
            self._owned_thread(cursor, thread_id, actor)
            cursor.execute(
                f"SELECT {_COLUMNS} FROM report_operations WHERE thread_id=%s "
                "AND owner_user_id=%s AND run_id=%s AND status='open' "
                "ORDER BY created_at DESC,operation_id DESC LIMIT 1",
                (thread_id, actor, run_id))
            return _record(cursor.fetchone())

    def list_open_for_run(self, run_id, actor):
        """同 Run 全部 open 操作的 id/视图（令牌重绑用，不限窗口）。"""
        with self._pool.transaction() as cursor:
            cursor.execute(
                f"SELECT {_COLUMNS} FROM report_operations WHERE run_id=%s "
                "AND owner_user_id=%s AND status='open' "
                "ORDER BY created_at DESC,operation_id DESC",
                (run_id, actor))
            return [_record(row) for row in cursor.fetchall()]

    def has_open_for_run(self, run_id, actor):
        """Exact open-operation check for retirement; never limited or cached."""
        with self._pool.transaction() as cursor:
            cursor.execute(
                "SELECT 1 FROM report_operations o JOIN threads t "
                "ON t.thread_id=o.thread_id AND t.user_id=o.owner_user_id "
                "AND t.status='active' WHERE o.run_id=%s AND o.owner_user_id=%s "
                "AND o.status='open' LIMIT 1", (run_id, actor))
            return cursor.fetchone() is not None

    def list_for_run(self, run_id, actor, *, limit=8):
        """Bounded read used by retirement proof; never mutates an operation.

        The store does not enforce one ``open`` operation per Run: callers can
        create several if they omit the supersedes chain. This window is
        newest-first; ``has_open_for_run`` is the exact open check.
        """
        with self._pool.transaction() as cursor:
            cursor.execute(f"SELECT {_COLUMNS} FROM report_operations WHERE run_id=%s "
                           "AND owner_user_id=%s ORDER BY created_at DESC,operation_id DESC LIMIT %s",
                           (run_id, actor, limit))
            records = [row for row in (_record(item) for item in cursor.fetchall()) if row]
            if records:
                self._owned_thread(cursor, records[0]["thread_id"], actor)
            return records

    def latest_for_run(self, run_id, actor):
        with self._pool.transaction() as cursor:
            cursor.execute(f"SELECT {_COLUMNS} FROM report_operations WHERE run_id=%s AND owner_user_id=%s "
                           "ORDER BY created_at DESC,operation_id DESC LIMIT 1", (run_id, actor))
            record = _record(cursor.fetchone())
            if record:
                self._owned_thread(cursor, record["thread_id"], actor)
            return record

    def settle_orphaned(self, *, thread_id=None, run_id=None):
        """Explicit reconciliation after terminal execution leases are gone.

        This is never called from GET or by a live worker's periodic timer.
        Lock the Run first; a valid parked interaction remains untouched.
        Startup, Thread deletion and cancellation may narrow the scope by
        ``thread_id`` or ``run_id``. Never deletes reports or changes a saved assessment.
        """
        with self._pool.transaction() as cursor:
            params = []
            scope = ""
            if thread_id is not None:
                scope = " AND o.thread_id=%s"
                params.append(thread_id)
            if run_id is not None:
                scope += " AND o.run_id=%s"
                params.append(run_id)
            cursor.execute("SELECT o.operation_id,o.run_id,o.owner_user_id FROM report_operations o "
                "JOIN runs r ON r.run_id=o.run_id WHERE o.status='open' AND "
                "r.status IN ('completed','failed','cancelled') AND r.execution_token IS NULL"
                + scope + " ORDER BY o.run_id,o.operation_id", tuple(params))
            candidates = cursor.fetchall()
        affected = []
        for operation_id, run_id, actor in candidates:
            with self._pool.transaction() as cursor:
                cursor.execute("SELECT status,execution_token,error_code FROM runs WHERE run_id=%s AND user_id=%s FOR UPDATE", (run_id, actor))
                run = cursor.fetchone()
                if not run or run[0] not in {"completed", "failed", "cancelled"} or run[1] is not None:
                    continue
                operation = self._operation(cursor, operation_id, actor, lock=True)
                if operation["status"] != "open":
                    continue
                status, reason = terminal_operation_outcome(run[0], run[2])
                cursor.execute("UPDATE report_operations SET status=%s,reason_code=%s,updated_at=%s WHERE operation_id=%s",
                    (status, reason, utc_now().isoformat(), operation_id))
                affected.append(operation_id)
        return affected

    def settle_thread(self, thread_id):
        return self.settle_orphaned(thread_id=thread_id)

    def retention_counts(self, thread_id):
        """Bounded counts of user outcomes retained by Thread deletion."""
        with self._pool.transaction() as cursor:
            cursor.execute(
                "SELECT (SELECT COUNT(*) FROM plans WHERE thread_id=%s),"
                "(SELECT COUNT(*) FROM plan_revisions WHERE thread_id=%s),"
                "(SELECT COUNT(*) FROM artifacts WHERE thread_id=%s),"
                "(SELECT COUNT(*) FROM report_operations WHERE thread_id=%s),"
                "(SELECT COUNT(*) FROM report_operations WHERE thread_id=%s AND status='open')",
                (thread_id, thread_id, thread_id, thread_id, thread_id))
            row = cursor.fetchone()
        return {"plans": int(row[0]), "revisions": int(row[1]),
                "artifacts": int(row[2]), "operations": int(row[3]),
                "open": int(row[4])}


    @staticmethod
    def _fingerprint(*, source_revision_id, requirements_version, expected_latest_report_id, goal, plan_id):
        return hashlib.sha256(_dump(dict(source_revision_id=source_revision_id,
            requirements_version=requirements_version, expected_latest_report_id=expected_latest_report_id,
            goal=goal, plan_id=plan_id)).encode()).hexdigest()

    def begin(self, *, actor, thread_id, plan_id, request_key, source_revision_id,
              requirements_version, expected_latest_report_id, goal: ReportGoal,
              run_id, execution_token, supersedes_operation_id=None, goal_state="formed"):
        if (not isinstance(request_key, str) or not 1 <= len(request_key) <= 128
                or not request_key.isascii() or any(ord(char) < 33 for char in request_key)):
            raise _error(ErrorCode.VALIDATION_ERROR, "报告请求键不合法")
        if isinstance(requirements_version, bool) or not isinstance(requirements_version, int):
            raise _error(ErrorCode.VALIDATION_ERROR, "需求版本不合法")
        if goal_state not in GOAL_STATES:
            raise _error(ErrorCode.VALIDATION_ERROR, "报告目标状态不合法")
        if goal_state == "formed" and goal.purpose == "executable" and not goal.core_requirements:
            raise _core_requirements_required()
        goal_dump = goal.model_dump(mode="json", exclude_none=True)
        input_fingerprint = self._fingerprint(source_revision_id=source_revision_id,
            requirements_version=requirements_version, expected_latest_report_id=expected_latest_report_id,
            goal=goal_dump, plan_id=plan_id)
        with self._pool.transaction() as cursor:
            # Replay a committed result before asking whether its original Run
            # is still active. Lost-response retries must survive Run completion
            # but never a revoked Thread.
            self._lock_active_thread(cursor, thread_id, actor)
            cursor.execute(f"SELECT {_COLUMNS} FROM report_operations WHERE owner_user_id=%s AND thread_id=%s AND request_key=%s",
                           (actor, thread_id, request_key))
            existing = _record(cursor.fetchone())
            if existing:
                if existing["input_fingerprint"] != input_fingerprint:
                    raise _error(ErrorCode.PLAN_REVISION_CONFLICT, "同一报告请求键绑定了不同输入")
                return existing
            self._run(cursor, run_id, execution_token, thread_id, actor)
            cursor.execute("SELECT thread_id,owner_user_id,working_revision_id,latest_report_id FROM plans WHERE plan_id=%s FOR UPDATE", (plan_id,))
            plan = cursor.fetchone()
            if not plan or plan[:2] != (thread_id, actor):
                raise _error(ErrorCode.THREAD_FORBIDDEN, "无权生成该计划的报告")
            cursor.execute("SELECT version,requirements,manual_preferences,favorite_snapshot FROM planning_drafts WHERE thread_id=%s AND actor_user_id=%s FOR UPDATE", (thread_id, actor))
            draft = cursor.fetchone()
            if plan[2] != source_revision_id or plan[3] != expected_latest_report_id or not draft or draft[0] != requirements_version:
                raise _error(ErrorCode.PLAN_REVISION_CONFLICT, "报告来源已变化，请读取最新工作稿")
            cursor.execute("SELECT payload FROM plan_revisions WHERE revision_id=%s AND plan_id=%s AND thread_id=%s",
                           (source_revision_id, plan_id, thread_id))
            source = cursor.fetchone()
            if not source or ActivityPlan.from_payload(json.loads(source[0])).requirements_version != requirements_version:
                raise _error(ErrorCode.PLANNING_DRAFT_CONFLICT, "工作稿尚未按最新需求重新校验")
            cursor.execute("SELECT message_id FROM transcript_messages WHERE message_id=%s AND thread_id=%s AND role='user'",
                           (goal.source_message_id, thread_id))
            if cursor.fetchone() is None:
                raise _error(ErrorCode.VALIDATION_ERROR, "报告目标缺少真实用户消息来源")
            if supersedes_operation_id:
                parent = self._operation(cursor, supersedes_operation_id, actor, lock=True)
                if (parent["thread_id"] != thread_id or parent["plan_id"] != plan_id
                        or parent["run_id"] != run_id):
                    raise _error(ErrorCode.VALIDATION_ERROR, "原报告操作不属于当前计划")
                # pending 父操作尚未形成目标，本次调用是"首次形成 + 来源
                # 重绑定"，只需保持用户选定的用途；formed 父操作则必须保持
                # 完整目标不变。终态 pending 不得借 rebase 补形成。
                if parent["goal"] != goal_dump:
                    if not (parent["goal_state"] == "pending" and parent["status"] == "open"
                            and parent["goal"].get("purpose") == goal.purpose):
                        raise _error(ErrorCode.VALIDATION_ERROR, "原报告操作不属于当前计划")
            now = utc_now().isoformat()
            result = dict(operation_id=new_report_operation_id(), owner_user_id=actor, thread_id=thread_id, plan_id=plan_id,
                request_key=request_key, source_revision_id=source_revision_id, requirements_version=requirements_version,
                expected_latest_report_id=expected_latest_report_id, input_fingerprint=input_fingerprint,
                goal=goal_dump, goal_state=goal_state, run_id=run_id, execution_token=execution_token,
                status="open", assessment=None, result_artifact_id=None, reason_code=None,
                supersedes_operation_id=supersedes_operation_id, created_at=now, updated_at=now, review_state=None)
            result["requirements_snapshot"] = dict(requirements=json.loads(draft[1]),
                manual_preferences=json.loads(draft[2]), favorite_preferences=json.loads(draft[3]))
            # The Plan lock serializes same-Plan creators; recheck after waiting
            # so concurrent identical requests return the winning operation.
            cursor.execute(f"SELECT {_COLUMNS} FROM report_operations WHERE owner_user_id=%s AND thread_id=%s AND request_key=%s FOR UPDATE",
                           (actor, thread_id, request_key))
            winner = _record(cursor.fetchone())
            if winner:
                if winner["input_fingerprint"] != input_fingerprint:
                    raise _error(ErrorCode.PLAN_REVISION_CONFLICT, "同一报告请求键绑定了不同输入")
                return winner
            values = {**result, "goal": _dump(result["goal"]), "requirements_snapshot": _dump(result["requirements_snapshot"]),
                      "review_state": None}
            cursor.execute(f"INSERT INTO report_operations ({_COLUMNS}) VALUES ({','.join(['%s'] * len(_FIELDS))})",
                           tuple(values[key] for key in _FIELDS))
            if supersedes_operation_id and parent["status"] == "open":
                cursor.execute("UPDATE report_operations SET status='superseded',reason_code='source_changed',updated_at=%s WHERE operation_id=%s",
                               (now, supersedes_operation_id))
            return result

    def form_goal(self, operation_id, *, actor, run_id, execution_token, purpose,
                  core_requirements=(), style=None, edit_outcome=None, edit_sections=None):
        """把 UI 预激活的 pending 目标一次性形成并冻结。

        只允许同一 Run/执行尝试、同一来源指针与需求版本。工作稿在激活后
        变化时拒绝并提示显式 rebase，不静默替换输入。重复同一声明幂等；
        不同声明在目标形成后返回冲突。审阅冲突计数不在本方法内重置。
        锁序与 publish 一致：Thread -> Run -> Plan -> Draft -> Operation。
        """
        payload = list(core_requirements)
        scope = self.get(operation_id, actor)
        if scope["status"] != "open":
            return scope
        current_goal = scope["goal"]
        if current_goal.get("purpose") != purpose:
            raise _error(ErrorCode.PLAN_REVISION_CONFLICT, "报告用途已由用户请求固定，不能改换")
        try:
            goal_kwargs = dict(
                purpose=purpose, source_message_id=current_goal["source_message_id"],
                core_requirements=payload, edit_sections=edit_sections,
                style=style or current_goal.get("style") or "professional-handbook")
            if edit_outcome is not None:
                goal_kwargs["edit_outcome"] = edit_outcome
            goal = ReportGoal.model_validate_json(json.dumps(goal_kwargs, ensure_ascii=False))
        except ValueError:
            raise _error(ErrorCode.VALIDATION_ERROR, "报告目标契约不合法") from None
        if purpose == "executable" and not goal.core_requirements:
            raise _core_requirements_required()
        goal_dump = goal.model_dump(mode="json", exclude_none=True)
        if scope["goal_state"] == "formed":
            if scope["goal"] == goal_dump:
                return scope
            raise _error(ErrorCode.PLAN_REVISION_CONFLICT, "报告目标已形成，不能改写用户要求")
        with self._pool.transaction() as cursor:
            self._lock_active_thread(cursor, scope["thread_id"], actor)
            self._run(cursor, run_id, execution_token, scope["thread_id"], actor)
            cursor.execute("SELECT thread_id,owner_user_id,working_revision_id,latest_report_id "
                           "FROM plans WHERE plan_id=%s FOR UPDATE", (scope["plan_id"],))
            plan = cursor.fetchone()
            cursor.execute("SELECT version FROM planning_drafts WHERE thread_id=%s AND actor_user_id=%s FOR UPDATE",
                           (scope["thread_id"], actor))
            draft = cursor.fetchone()
            operation = self._operation(cursor, operation_id, actor, lock=True)
            if operation["status"] != "open":
                return operation
            if operation["goal"].get("purpose") != purpose:
                raise _error(ErrorCode.PLAN_REVISION_CONFLICT, "报告用途已由用户请求固定，不能改换")
            if operation["goal_state"] == "formed":
                if operation["goal"] == goal_dump:
                    return operation
                raise _error(ErrorCode.PLAN_REVISION_CONFLICT, "报告目标已形成，不能改写用户要求")
            if operation["run_id"] != run_id:
                raise _error(ErrorCode.PLAN_REVISION_CONFLICT, "报告执行尝试已失效")
            # _run 已在 Run 锁内核对当前 execution_token；恢复后的新尝试可以
            # 完成首次目标形成（与 bind_attempt 同一 fencing 语义），并把
            # 操作绑定到当前尝试，旧尝试之后不能发布。
            cursor.execute("SELECT payload FROM plan_revisions WHERE revision_id=%s AND plan_id=%s AND thread_id=%s",
                           (operation["source_revision_id"], operation["plan_id"], operation["thread_id"]))
            source = cursor.fetchone()
            if (not plan or plan[:2] != (operation["thread_id"], actor)
                    or plan[2] != operation["source_revision_id"]
                    or plan[3] != operation["expected_latest_report_id"]
                    or not draft or draft[0] != operation["requirements_version"]
                    or not source
                    or ActivityPlan.from_payload(json.loads(source[0])).requirements_version
                    != operation["requirements_version"]):
                raise _error(ErrorCode.PLAN_REVISION_CONFLICT,
                    "激活后工作稿已变化，不能静默替换来源；请用当前 expected_revision_id 与 "
                    f"supersedes_operation_id={operation_id} 形成目标并重新绑定")
            now = utc_now().isoformat()
            fingerprint = self._fingerprint(
                source_revision_id=operation["source_revision_id"],
                requirements_version=operation["requirements_version"],
                expected_latest_report_id=operation["expected_latest_report_id"],
                goal=goal_dump, plan_id=operation["plan_id"])
            cursor.execute("UPDATE report_operations SET goal=%s,goal_state='formed',"
                           "input_fingerprint=%s,execution_token=%s,updated_at=%s "
                           "WHERE operation_id=%s",
                           (_dump(goal_dump), fingerprint, execution_token, now, operation_id))
            return {**operation, "goal": goal_dump, "goal_state": "formed",
                    "input_fingerprint": fingerprint, "execution_token": execution_token,
                    "updated_at": now}

    def publish(self, *, operation_id, actor, run_id, execution_token, content, metadata,
                assessment, request_parameters=None, actor_display_name=None):
        if not isinstance(content, str) or not content.strip() or assessment not in {"complete", "partial", "needs_decision"}:
            raise _error(ErrorCode.VALIDATION_ERROR, "报告正文或业务评估不合法")
        # Read scope without a lock; all mutating checks are repeated under the
        # single Thread -> Run -> Plan -> Draft -> Operation lock order below.
        scope = self.get(operation_id, actor)
        if scope["status"] == "saved":
            return scope
        with self._pool.transaction() as cursor:
            self._lock_active_thread(cursor, scope["thread_id"], actor)
            self._run(cursor, run_id, execution_token, scope["thread_id"], actor)
            cursor.execute("SELECT working_revision_id,latest_report_id FROM plans WHERE plan_id=%s AND owner_user_id=%s FOR UPDATE",
                           (scope["plan_id"], actor))
            plan = cursor.fetchone()
            cursor.execute("SELECT version FROM planning_drafts WHERE thread_id=%s AND actor_user_id=%s FOR UPDATE",
                           (scope["thread_id"], actor))
            draft = cursor.fetchone()
            operation = self._operation(cursor, operation_id, actor, lock=True)
            if operation["status"] == "saved":
                return operation
            if operation["status"] != "open":
                raise _error(ErrorCode.PLAN_REVISION_CONFLICT, "报告操作或执行尝试已失效")
            if operation["goal_state"] != "formed":
                raise _error(ErrorCode.VALIDATION_ERROR,
                    "报告目标尚未形成，不能发布；先调用 begin_report_task 声明核心目标")
            if operation["run_id"] != run_id or operation["execution_token"] != execution_token:
                raise _error(ErrorCode.PLAN_REVISION_CONFLICT, "报告操作或执行尝试已失效")
            if (not plan or plan[0] != operation["source_revision_id"] or plan[1] != operation["expected_latest_report_id"]
                    or not draft or draft[0] != operation["requirements_version"]):
                now = utc_now().isoformat()
                cursor.execute("UPDATE report_operations SET status='superseded',reason_code='source_changed',updated_at=%s WHERE operation_id=%s",
                               (now, operation_id))
                return {**operation, "status": "superseded", "reason_code": "source_changed", "updated_at": now}
            cursor.execute("SELECT COALESCE(MAX(report_version),0)+1 FROM artifacts WHERE plan_id=%s", (operation["plan_id"],))
            version = int(cursor.fetchone()[0])
            artifact_id, now = str(uuid4()), utc_now().isoformat()
            bound_metadata = {**metadata, "operation_id": operation_id, "report_version": version,
                              "source_revision_id": operation["source_revision_id"],
                              "requirements_version": operation["requirements_version"], "assessment": assessment}
            cursor.execute("INSERT INTO artifacts (artifact_id,revision_id,plan_id,thread_id,owner_user_id,format,status,request_parameters,metadata,error_summary,created_at,updated_at,content,operation_id,report_version) "
                           "VALUES (%s,%s,%s,%s,%s,'html','ready',%s,%s,NULL,%s,%s,%s,%s,%s)",
                           (artifact_id, operation["source_revision_id"], operation["plan_id"], operation["thread_id"], actor,
                            _dump(request_parameters or {}), _dump(bound_metadata), now, now, content, operation_id, version))
            cursor.execute("UPDATE report_operations SET status='saved',assessment=%s,result_artifact_id=%s,"
                           "updated_at=%s WHERE operation_id=%s",
                           (assessment, artifact_id, now, operation_id))
            cursor.execute("UPDATE plans SET latest_report_id=%s WHERE plan_id=%s", (artifact_id, operation["plan_id"]))
            result = {**operation, "status": "saved", "assessment": assessment,
                      "result_artifact_id": artifact_id, "updated_at": now}
        # 发布已提交：旁路归档到对象存储（审计用，静默；失败不影响发布）。
        self._archive_report(owner=actor, created_at=now, plan_id=operation["plan_id"],
                             report_version=version, content=content,
                             artifact_id=artifact_id,
                             title=(metadata or {}).get("title") or "",
                             display_name=str(actor_display_name or ""))
        return result

    def _archive_report(self, *, owner, created_at, plan_id, report_version, content,
                        artifact_id="", title="", display_name=""):
        """静默归档：只记日志，绝不向发布路径抛错（审计副本非业务真相）。

        现行键 ``出行报告/<用户名>_<用户ID>/<日期>/<标题_日期_V版本>.html``；
        同名键已存在（另一份报告同用户同日同标题同版本）或探测失败时，
        追加 artifact 短标识后缀——宁可键名加尾也不覆盖既有对象。归档
        失败不阻断发布，仅记日志。
        """
        if self._objects is None:
            return
        from Agent.infrastructure.object_store import (
            ObjectStoreError,
            report_archive_object_key,
        )

        try:
            key = report_archive_object_key(
                owner_user_id=owner, display_name=display_name,
                created_at=created_at, title=title,
                report_version=report_version, artifact_id=artifact_id)
            try:
                taken = self._objects.exists(key)
            except (AttributeError, ObjectStoreError):
                # 探测不可用/失败：按"可能已被占用"保守处理，加区分后缀。
                taken = True
            if taken:
                key = report_archive_object_key(
                    owner_user_id=owner, display_name=display_name,
                    created_at=created_at, title=title,
                    report_version=report_version, artifact_id=artifact_id,
                    suffix=str(artifact_id)[:8])
            self._objects.put(key, content.encode("utf-8"),
                              content_type="text/html; charset=utf-8")
        except Exception as exc:  # noqa: BLE001 — 归档失败不阻断发布
            _LOG.warning("report archive skipped (%s)", type(exc).__name__)

    def bind_attempt(self, operation_id, *, actor, run_id, execution_token, allow_terminal=False):
        scope = self.get(operation_id, actor)
        if scope["status"] != "open":
            return scope
        with self._pool.transaction() as cursor:
            self._lock_active_thread(cursor, scope["thread_id"], actor)
            self._run(cursor, run_id, execution_token, scope["thread_id"], actor, allow_terminal=allow_terminal)
            operation = self._operation(cursor, operation_id, actor, lock=True)
            if operation["run_id"] != run_id:
                raise _error(ErrorCode.PLAN_REVISION_CONFLICT, "不能把另一请求的操作绑定到当前 Run")
            if operation["status"] == "open":
                cursor.execute("UPDATE report_operations SET execution_token=%s,updated_at=%s WHERE operation_id=%s",
                               (execution_token, utc_now().isoformat(), operation_id))
        return self.get(operation_id, actor)

    def finish(self, operation_id, *, actor, run_id, execution_token, status, reason_code):
        if status not in {"incomplete", "failed", "cancelled", "superseded"} or reason_code not in REPORT_TERMINATION_REASONS:
            raise _error(ErrorCode.VALIDATION_ERROR, "报告终止原因不合法")
        scope = self.get(operation_id, actor)
        if scope["status"] != "open":
            return scope
        with self._pool.transaction() as cursor:
            self._lock_active_thread(cursor, scope["thread_id"], actor)
            self._run(cursor, run_id, execution_token, scope["thread_id"], actor, allow_terminal=True)
            operation = self._operation(cursor, operation_id, actor, lock=True)
            if operation["status"] != "open":
                return operation
            if operation["run_id"] != run_id or operation["execution_token"] != execution_token:
                raise _error(ErrorCode.PLAN_REVISION_CONFLICT, "报告执行尝试已失效")
            cursor.execute("UPDATE report_operations SET status=%s,reason_code=%s,updated_at=%s WHERE operation_id=%s",
                           (status, reason_code, utc_now().isoformat(), operation_id))
        return self.get(operation_id, actor)

    # ── 报告读取面：每 Plan 最新报告列表与版本历史 ────────────────────────
    # 读取以 plans.latest_report_id 为唯一入口（新写链保存即推进该指针），
    # 不依赖 committed/candidate 审批指针；历史 Artifact（report_version
    # 为 NULL）如实标 legacy_unassessed，不追认、不重写正文。

    @staticmethod
    def _report_cursor(cursor):
        try:
            raw = base64.urlsafe_b64decode(cursor.encode("ascii"))
            created_at, plan_id = json.loads(raw.decode("utf-8"))
            # created_at 允许空串：无报告 Plan 行以空 created_at 参与排序，
            # 其游标为 ["", plan_id]；旧游标（有报告行）created_at 恒非空，
            # 两段式格式不变、互相兼容。
            if (not isinstance(created_at, str) or isinstance(plan_id, bool)
                    or not isinstance(plan_id, str) or not plan_id):
                raise ValueError
            return created_at, plan_id
        except Exception:
            raise _error(ErrorCode.VALIDATION_ERROR, "分页参数不合法") from None

    @staticmethod
    def _encode_report_cursor(created_at, plan_id):
        return base64.urlsafe_b64encode(json.dumps([created_at, plan_id]).encode("utf-8")).decode("ascii")

    @staticmethod
    def _decode_versions_cursor(cursor):
        """版本历史游标：(report_version, created_at, artifact_id) 键集。

        旧客户端可能仍持有历史 ``str(report_version)`` 数值游标：继续按
        “版本严格小于该值”解释（下一轮响应返回新格式），避免升级瞬间翻页失败。
        """
        if not isinstance(cursor, str) or not cursor:
            raise _error(ErrorCode.VALIDATION_ERROR, "分页参数不合法")
        if cursor.isascii() and cursor.isdecimal():
            version = int(cursor)
            if version <= 0:
                raise _error(ErrorCode.VALIDATION_ERROR, "分页参数不合法")
            return None, version
        try:
            raw = base64.urlsafe_b64decode(cursor.encode("ascii"))
            payload = json.loads(raw.decode("utf-8"))
            if not isinstance(payload, list) or len(payload) != 3:
                raise ValueError
            version, created_at, artifact_id = payload
            if (isinstance(version, bool) or not isinstance(version, int) or version < 0
                    or not isinstance(created_at, str) or not created_at
                    or not isinstance(artifact_id, str) or not artifact_id):
                raise ValueError
            return (version, created_at, artifact_id), None
        except Exception:
            raise _error(ErrorCode.VALIDATION_ERROR, "分页参数不合法") from None

    @staticmethod
    def _encode_versions_cursor(report_version, created_at, artifact_id):
        raw = json.dumps([int(report_version or 0), str(created_at or ""),
                          str(artifact_id or "")], ensure_ascii=False)
        return base64.urlsafe_b64encode(raw.encode("utf-8")).decode("ascii")

    def list_latest_reports(self, actor, *, limit=20, cursor=None):
        """「我的规划」列表：每个有工作稿的 Plan 一行（无报告 Plan 也入列）。

        入口以 ``plans.working_revision_id`` 为准——已持久化的规划即入列
        （无报告行 artifact 相关字段为 NULL、created_at 为空，排序落在
        有报告行之后）；有报告行仍以 ``plans.latest_report_id`` 为唯一
        报告入口，语义不变（``report_outdated`` 表示工作稿在报告之后又有
        修改，旧报告仍可查看）。keyset 分页键为 (created_at, plan_id)。
        """
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 50:
            raise _error(ErrorCode.VALIDATION_ERROR, "分页参数不合法")
        where = ["p.owner_user_id=%s", "p.working_revision_id IS NOT NULL",
                 "t.user_id=%s", "t.status='active'",
                 # 无报告行放行（artifact 整行为 NULL）；有报告行保持原
                 # ready/html/非空正文门槛，不放宽任何报告可见性条件。
                 "(a.artifact_id IS NULL OR (a.owner_user_id=%s AND a.status='ready'"
                 " AND a.format='html' AND LENGTH(COALESCE(a.content,''))>0))"]
        params = [actor, actor, actor]
        if cursor is not None:
            created_at, plan_id = self._report_cursor(cursor)
            where.append("(COALESCE(a.created_at,'') < %s"
                         " OR (COALESCE(a.created_at,'') = %s AND p.plan_id < %s))")
            params.extend([created_at, created_at, plan_id])
        params.append(limit + 1)
        with self._pool.transaction() as db:
            db.execute("SELECT p.plan_id,p.thread_id,p.working_revision_id,a.artifact_id,a.revision_id,"
                       "a.report_version,a.created_at,a.metadata FROM plans p "
                       "LEFT JOIN artifacts a ON a.artifact_id=p.latest_report_id "
                       "JOIN threads t ON t.thread_id=p.thread_id "
                       f"WHERE {' AND '.join(where)} "
                       "ORDER BY COALESCE(a.created_at,'') DESC,p.plan_id DESC LIMIT %s", tuple(params))
            rows = db.fetchall()
        has_more = len(rows) > limit
        rows = rows[:limit]
        next_cursor = (self._encode_report_cursor(rows[-1][6] or "", rows[-1][0])
                       if has_more and rows else None)
        records = []
        for row in rows:
            metadata = _metadata(row[7])
            records.append(dict(plan_id=row[0], thread_id=row[1], working_revision_id=row[2],
                artifact_id=row[3], source_revision_id=row[4], report_version=row[5],
                assessment=metadata.get("assessment"), created_at=row[6], metadata=metadata,
                # 无报告行不存在"报告过期"语义；报告行保持原判定。
                report_outdated=row[3] is not None and row[2] != row[4]))
        return records, next_cursor

    def list_report_versions(self, plan_id, actor, *, limit=20, cursor=None):
        """指定 Plan 的报告版本历史（report_version 倒序；历史行标未评估）。

        每行随附来源 ``thread_id``/``thread_title``（plan↔thread 关联 +
        threads.display_metadata.title）与报告 ``style``（artifact metadata），
        供历史列表展示；无权/不存在 Plan 仍按原契约拒绝。
        """
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 50:
            raise _error(ErrorCode.VALIDATION_ERROR, "分页参数不合法")
        with self._pool.transaction() as db:
            db.execute("SELECT p.plan_id,p.thread_id,th.display_metadata FROM plans p "
                       "JOIN threads th ON th.thread_id=p.thread_id "
                       "WHERE p.plan_id=%s AND p.owner_user_id=%s", (plan_id, actor))
            scope = db.fetchone()
            if not scope:
                raise _error(ErrorCode.PLAN_REVISION_NOT_FOUND, "计划不存在")
            self._owned_thread(db, scope[1], actor)
            thread_title = (_metadata(scope[2]) or {}).get("title")
            params = [plan_id, actor]
            where = ["plan_id=%s", "owner_user_id=%s", "format='html'", "status='ready'"]
            if cursor is not None:
                key, legacy_below = self._decode_versions_cursor(cursor)
                if legacy_below is not None:
                    where.append("COALESCE(report_version,0) < %s")
                    params.append(legacy_below)
                else:
                    version, boundary_at, boundary_id = key
                    # 同版本/legacy(NULL→0) 多行按 created_at + artifact_id 继续翻页，
                    # 不再用“版本严格小于”丢失同版本行或提前结束。
                    where.append(
                        "(COALESCE(report_version,0) < %s OR "
                        "(COALESCE(report_version,0) = %s AND "
                        "(created_at < %s OR (created_at = %s AND artifact_id < %s))))")
                    params.extend([version, version, boundary_at, boundary_at, boundary_id])
            params.append(limit + 1)
            db.execute("SELECT artifact_id,revision_id,report_version,created_at,metadata,"
                       "COALESCE(report_version,0) FROM artifacts "
                       f"WHERE {' AND '.join(where)} "
                       "ORDER BY COALESCE(report_version,0) DESC,created_at DESC,artifact_id DESC LIMIT %s",
                       tuple(params))
            rows = db.fetchall()
        has_more = len(rows) > limit
        rows = rows[:limit]
        next_cursor = (self._encode_versions_cursor(rows[-1][5], rows[-1][3], rows[-1][0])
                       if has_more and rows else None)
        records = []
        for row in rows:
            metadata = _metadata(row[4])
            records.append(dict(artifact_id=row[0], source_revision_id=row[1],
                     report_version=row[2], assessment=metadata.get("assessment"),
                     legacy_unassessed=row[2] is None, created_at=row[3],
                     metadata=metadata, style=metadata.get("style"),
                     thread_id=scope[1], thread_title=thread_title))
        return records, next_cursor
