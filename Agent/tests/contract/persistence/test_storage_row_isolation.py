# -*- coding: utf-8 -*-
"""仓储行级数据反序列化隔离契约测试。

背景：候选审批流程移除后，存量库中可能残留旧词表状态（``candidate`` 等）
或损坏 JSON 列。仓储读取必须满足：

- 列表读取（drafts/plans/revisions）行级隔离：坏行告警（含行标识与
  原始状态）后跳过，单条坏数据不阻断整个列表/历史/Bootstrap；
- 单行读取（get/get_by_thread/get_revision）遇坏行按
  ``StorageDataError`` 整读失败；
- ``StorageDataError`` 是存储数据错误通道（500 ``TOOL_ERROR`` 固定安全
  文案），不是请求校验（不得伪装成 422 ``VALIDATION_ERROR``）；
- 编程错误（SELECT 列数与解包不匹配等结构性错误）不被吞掉。

使用 FakePool 替身（不连 MySQL），镜像 test_persistence_schema 的替身风格。
"""

import logging

import pytest

from Agent.core.contracts import ErrorCode
from Agent.infrastructure.persistence.plan_store import MySqlPlanStore
from Agent.infrastructure.persistence.planning_store import (
    MySqlPlanningDraftStore,
    StorageDataError,
)
from Agent.infrastructure.persistence.report_store import MySqlReportStore

# 行值使用合法小写 UUID 形态（Plan/PlanRevision 经 validate_id 校验）。
_PLAN_ID = "00000000-0000-0000-0000-00000000000a"
_THREAD_ID = "00000000-0000-0000-0000-00000000000b"
_REVISION_ID = "00000000-0000-0000-0000-00000000000c"
_REVISION_ID_2 = "00000000-0000-0000-0000-00000000000d"
_OPERATION_ID = "00000000-0000-0000-0000-00000000000e"


def _good_draft_row(draft_id: str, status: str = "collecting") -> tuple:
    return (draft_id, "thread-x", "u1", status, "{}", "[]", "[]", 1,
            "2026-01-01T00:00:00", "2026-01-02T00:00:00")


def _good_plan_row() -> tuple:
    return (_PLAN_ID, _THREAD_ID, "u1", None, None)


def _good_operation_row(operation_id: str = _OPERATION_ID) -> tuple:
    """report_operations 行（与 report_store._FIELDS 顺序一致）。"""
    return (operation_id, "u1", _THREAD_ID, _PLAN_ID, "req-key",
            None, 1, None, "fp", "{}", "pending", "run-x", "tok",
            "open", None, None, None, None,
            "2026-01-01T00:00:00", "2026-01-01T00:00:00", None, None)


def _good_revision_row(revision_id: str = _REVISION_ID) -> tuple:
    return (revision_id, _PLAN_ID, _THREAD_ID, None, "{}", "working",
            "u1", "2026-01-01T00:00:00")


class _ScriptedCursor:
    """按查询目标表分发预置行集的最小游标替身。"""

    def __init__(self, *, draft_rows=(), plan_rows=(), revision_rows=(),
                 operation_rows=()):
        self._rows = {
            "PLANNING_DRAFTS": list(draft_rows),
            "PLANS": list(plan_rows),
            "PLAN_REVISIONS": list(revision_rows),
            "REPORT_OPERATIONS": list(operation_rows),
        }
        self._current: list = []

    def execute(self, sql, params=None):
        normalized = " ".join(sql.split()).upper()
        for table, rows in self._rows.items():
            if f"FROM {table}" in normalized:
                self._current = list(rows)
                return
        self._current = []

    def fetchone(self):
        return self._current[0] if self._current else None

    def fetchall(self):
        return list(self._current)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class _FakeConnection:
    def __init__(self, cursor):
        self._cursor = cursor

    def cursor(self):
        return self._cursor

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class _FakePool:
    def __init__(self, **row_sets):
        self._cursor = _ScriptedCursor(**row_sets)

    def connection(self):
        return _FakeConnection(self._cursor)

    def transaction(self):
        return self._FakeTxn(self._cursor)

    class _FakeTxn:
        def __init__(self, cursor):
            self._cursor = cursor

        def __enter__(self):
            return self._cursor

        def __exit__(self, *exc):
            return False


class TestPlanningDraftRowIsolation:
    """坏草稿行不阻断列表/Bootstrap；单行读取整读失败。"""

    def test_bad_draft_row_skipped_in_list_by_actor(self, caplog):
        """旧词表状态行（candidate）告警后跳过，好行照常返回。"""
        store = MySqlPlanningDraftStore(_FakePool(
            draft_rows=[
                _good_draft_row("draft-1"),
                _good_draft_row("draft-2", status="candidate"),
                _good_draft_row("draft-3", status="ready"),
            ],
        ))
        with caplog.at_level(logging.WARNING,
                             logger="Agent.infrastructure.persistence.planning_store"):
            drafts = store.list_by_actor("u1")
        assert [d.draft_id for d in drafts] == ["draft-1", "draft-3"]
        # 告警含行标识与原始状态（仅入日志，不回显给客户端）
        assert "draft-2" in caplog.text
        assert "candidate" in caplog.text

    def test_broken_json_row_skipped_in_list_by_actor(self, caplog):
        """requirements 列损坏（非法 JSON）同样按坏行跳过。"""
        store = MySqlPlanningDraftStore(_FakePool(
            draft_rows=[
                _good_draft_row("draft-1"),
                ("draft-2", "thread-x", "u1", "collecting", "{broken",
                 "[]", "[]", 1, "t1", "t2"),
            ],
        ))
        with caplog.at_level(logging.WARNING):
            drafts = store.list_by_actor("u1")
        assert [d.draft_id for d in drafts] == ["draft-1"]
        assert "draft-2" in caplog.text

    def test_single_bad_row_get_raises_storage_data_error(self):
        """单行读取（get）遇坏行：StorageDataError 整读失败，非 ValueError。"""
        store = MySqlPlanningDraftStore(_FakePool(
            draft_rows=[_good_draft_row("draft-bad", status="candidate")],
        ))
        with pytest.raises(StorageDataError) as excinfo:
            store.get("draft-bad", "u1")
        assert excinfo.value.error.code is ErrorCode.TOOL_ERROR
        assert not isinstance(excinfo.value, ValueError)

    def test_single_bad_row_get_by_thread_raises_storage_data_error(self):
        store = MySqlPlanningDraftStore(_FakePool(
            draft_rows=[_good_draft_row("draft-bad", status="confirmed")],
        ))
        with pytest.raises(StorageDataError):
            store.get_by_thread("thread-x", "u1")

    def test_structural_mismatch_not_swallowed_in_list(self):
        """SELECT 列数与解包不匹配是编程/部署错误：不得被隔离吞掉。"""
        store = MySqlPlanningDraftStore(_FakePool(
            draft_rows=[tuple(_good_draft_row("draft-1")[:9])],  # 少一列
        ))
        with pytest.raises(ValueError):
            store.list_by_actor("u1")


class TestPlanRowIsolation:
    """坏 Plan/Revision 行不阻断列表/历史；单行读取整读失败。"""

    def test_bad_revision_row_skipped_in_list_revisions(self, caplog):
        store = MySqlPlanStore(_FakePool(
            plan_rows=[_good_plan_row()],
            revision_rows=[
                _good_revision_row(_REVISION_ID),
                (_REVISION_ID_2, _PLAN_ID, _THREAD_ID, None, "{}",
                 "candidate", "u1", "t"),
            ],
        ))
        with caplog.at_level(logging.WARNING):
            revisions = store.list_revisions(_PLAN_ID, "u1")
        assert [r.revision_id for r in revisions] == [_REVISION_ID]
        assert _REVISION_ID_2 in caplog.text
        assert "candidate" in caplog.text

    def test_broken_payload_row_skipped_in_list_revisions(self):
        store = MySqlPlanStore(_FakePool(
            plan_rows=[_good_plan_row()],
            revision_rows=[
                _good_revision_row(_REVISION_ID),
                (_REVISION_ID_2, _PLAN_ID, _THREAD_ID, None, "{broken",
                 "working", "u1", "t"),
            ],
        ))
        revisions = store.list_revisions(_PLAN_ID, "u1")
        assert [r.revision_id for r in revisions] == [_REVISION_ID]

    def test_bad_revision_row_get_revision_raises_storage_data_error(self):
        store = MySqlPlanStore(_FakePool(
            plan_rows=[_good_plan_row()],
            revision_rows=[
                (_REVISION_ID, _PLAN_ID, _THREAD_ID, None, "{}",
                 "candidate", "u1", "t"),
            ],
        ))
        with pytest.raises(StorageDataError):
            store.get_revision(_REVISION_ID, "u1")

    def test_bad_plan_row_skipped_in_list_plans(self, caplog):
        """坏 Plan 行（规范 ID 校验失败）告警后跳过。"""
        store = MySqlPlanStore(_FakePool(
            plan_rows=[
                _good_plan_row(),
                ("not-a-uuid", _THREAD_ID, "u1", None, None),
            ],
        ))
        with caplog.at_level(logging.WARNING):
            plans = store.list_plans("u1")
        assert [p.plan_id for p in plans] == [_PLAN_ID]
        assert "not-a-uuid" in caplog.text

    def test_bad_plan_row_skipped_in_list_plans_by_thread(self):
        store = MySqlPlanStore(_FakePool(
            plan_rows=[
                ("not-a-uuid", _THREAD_ID, "u1", None, None),
                _good_plan_row(),
            ],
        ))
        plans = store.list_plans_by_thread(_THREAD_ID, "u1")
        assert [p.plan_id for p in plans] == [_PLAN_ID]

    def test_bad_plan_row_get_plan_raises_storage_data_error(self):
        store = MySqlPlanStore(_FakePool(
            plan_rows=[("not-a-uuid", _THREAD_ID, "u1", None, None)],
        ))
        with pytest.raises(StorageDataError):
            store.get_plan("not-a-uuid", "u1")

    def test_structural_mismatch_not_swallowed_in_revision_list(self):
        """revision 行少一列（结构性错误）：原样抛 ValueError，不吞。"""
        store = MySqlPlanStore(_FakePool(
            plan_rows=[_good_plan_row()],
            revision_rows=[tuple(_good_revision_row()[:7])],
        ))
        with pytest.raises(ValueError):
            store.list_revisions(_PLAN_ID, "u1")


class TestReportRowIsolation:
    """报告操作行 JSON 列损坏：列表读行级隔离跳过，单行读整读失败。

    ``_record`` 直接 ``json.loads`` goal 等 JSON 列，``JSONDecodeError`` 是
    ``ValueError`` 子类，全局 ValueError handler 会把它映射成 422（像请求
    参数错）。行转换点统一走 ``storage_row``
    边界，与 planning/plan store 同一存储数据错误通道（500）；列表读
    同用 ``rows_with_isolation`` 行级隔离（坏行告警后跳过）。
    """

    @staticmethod
    def _broken_operation_row():
        return (lambda r: r[:9] + ("{broken",) + r[10:])(_good_operation_row())

    def test_bad_row_skipped_in_list_open_for_run(self, caplog):
        """列表读：坏行告警（含行标识）后跳过，好行照常返回。"""
        store = MySqlReportStore(_FakePool(
            operation_rows=[
                _good_operation_row(),
                self._broken_operation_row(),
            ],
        ))
        with caplog.at_level(logging.WARNING,
                             logger="Agent.infrastructure.persistence.planning_store"):
            records = store.list_open_for_run("run-x", "u1")
        assert [r["operation_id"] for r in records] == [_OPERATION_ID]
        assert records[0]["goal"] == {}
        # 告警含行标识与原始状态（仅入日志，不回显给客户端）
        assert "report_operations" in caplog.text
        assert _OPERATION_ID in caplog.text

    def test_broken_goal_json_raises_storage_data_error_on_single_read(self):
        """单行读（latest_for_run）：坏行 StorageDataError 整读失败，非 ValueError。"""
        store = MySqlReportStore(_FakePool(
            operation_rows=[self._broken_operation_row()],
        ))
        with pytest.raises(StorageDataError) as excinfo:
            store.latest_for_run("run-x", "u1")
        assert excinfo.value.error.code is ErrorCode.TOOL_ERROR
        assert not isinstance(excinfo.value, ValueError)
