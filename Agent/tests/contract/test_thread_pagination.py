# -*- coding: utf-8 -*-
"""Thread 历史列表分页与 touch 契约测试（B07-C3.1）。

- ``InMemoryThreadRepository.list_page/touch``：owner 隔离、DELETED 排除、
  ``(updated_at, thread_id)`` 倒序稳定排序、keyset 分页（首页/中间页/末页、
  多页拼接零重复零遗漏）、next_cursor 编解码往返、非法 limit/cursor 拒绝；
- ``MySqlThreadStore.list_page/touch``：SQL 形状契约（过滤/排序/cursor 条件
  全部下推参数化 SQL；每页 LIMIT limit+1；cursor 内容绝不拼进 SQL 文本）；
  使用记录型 FakePool，不连 MySQL（真实库行为见 integration 层对拍）。
"""

from datetime import datetime, timedelta, timezone

import pytest

from Agent.core.contracts import ThreadStatus, new_thread_id, utc_now
from Agent.infrastructure.persistence.thread_store import MySqlThreadStore
from Agent.threads.memory_repository import InMemoryThreadRepository
from Agent.threads.models import ThreadMetadata
from Agent.threads.thread_cursor import decode_thread_cursor, encode_thread_cursor

_T0 = datetime(2026, 1, 1, tzinfo=timezone.utc)


def _reencode_at_offset(cursor: str, hours: int) -> str:
    """把 cursor 重编码为同一瞬间的非 UTC offset 表示（B07-C3.1 修复反例工具）。

    cursor 解码后时间已规范化 UTC；这里取出同一瞬间改用其他 offset 手工
    编码，验证分页行为不因 offset 表示而变。
    """
    import base64
    import json

    updated_at, thread_id = decode_thread_cursor(cursor)
    payload = json.dumps({
        "updated_at": updated_at.astimezone(timezone(timedelta(hours=hours))).isoformat(),
        "thread_id": thread_id,
    })
    return base64.b64encode(payload.encode("utf-8")).decode("ascii")


def _meta(
    user_id: str,
    *,
    updated_at: datetime,
    thread_id: str | None = None,
    status: ThreadStatus = ThreadStatus.ACTIVE,
) -> ThreadMetadata:
    return ThreadMetadata(
        thread_id=thread_id or new_thread_id(),
        user_id=user_id,
        created_at=updated_at - timedelta(hours=1),
        updated_at=updated_at,
        status=status,
    )


def _seed(repo: InMemoryThreadRepository, user_id: str, n: int) -> list[ThreadMetadata]:
    """seed n 个 Thread：updated_at 依次递增、thread_id 随机（canonical）。"""
    metas = [_meta(user_id, updated_at=_T0 + timedelta(minutes=i)) for i in range(n)]
    for m in metas:
        repo.create(m)
    return metas


class TestInMemoryListPageSemantics:
    def test_empty_user_returns_empty_page_without_cursor(self):
        repo = InMemoryThreadRepository()
        page, next_cursor = repo.list_page("u1", limit=20)
        assert page == []
        assert next_cursor is None

    def test_owner_isolation(self):
        repo = InMemoryThreadRepository()
        own = _seed(repo, "u1", 3)
        _seed(repo, "u2", 2)
        page, _ = repo.list_page("u1", limit=10)
        assert {m.thread_id for m in page} == {m.thread_id for m in own}

    def test_deleted_threads_excluded(self):
        repo = InMemoryThreadRepository()
        keep = _meta("u1", updated_at=_T0)
        gone = _meta("u1", updated_at=_T0 + timedelta(minutes=1))
        repo.create(keep)
        repo.create(gone)
        repo.update(gone.model_copy(update={
            "status": ThreadStatus.DELETED,
            "deleted_at": utc_now(),
        }))
        page, _ = repo.list_page("u1", limit=10)
        assert [m.thread_id for m in page] == [keep.thread_id]

    def test_stable_order_updated_at_desc_then_thread_id_desc(self):
        repo = InMemoryThreadRepository()
        # 并列 updated_at：thread_id 倒序固定次序
        ids = [
            "00000000-0000-0000-0000-000000000001",
            "00000000-0000-0000-0000-000000000002",
            "00000000-0000-0000-0000-000000000003",
        ]
        for tid in ids:
            repo.create(_meta("u1", updated_at=_T0, thread_id=tid))
        page, _ = repo.list_page("u1", limit=10)
        assert [m.thread_id for m in page] == list(reversed(ids))

    def test_recent_activity_first(self):
        repo = InMemoryThreadRepository()
        metas = _seed(repo, "u1", 4)
        expected = [m.thread_id for m in sorted(
            metas, key=lambda m: (m.updated_at, m.thread_id), reverse=True,
        )]
        page, _ = repo.list_page("u1", limit=10)
        assert [m.thread_id for m in page] == expected

    def test_pagination_walk_zero_duplicate_zero_miss(self):
        repo = InMemoryThreadRepository()
        metas = _seed(repo, "u1", 7)
        expected = [m.thread_id for m in sorted(
            metas, key=lambda m: (m.updated_at, m.thread_id), reverse=True,
        )]
        seen: list[str] = []
        cursor = None
        for _ in range(10):  # 上限远大于页数，末页 next_cursor=None 退出
            page, cursor = repo.list_page("u1", limit=3, cursor=cursor)
            seen.extend(m.thread_id for m in page)
            if cursor is None:
                break
        assert seen == expected          # 不重复、不遗漏
        assert len(seen) == len(set(seen))

    def test_next_cursor_round_trips_through_page_boundaries(self):
        repo = InMemoryThreadRepository()
        metas = _seed(repo, "u1", 5)
        ordered = sorted(
            metas, key=lambda m: (m.updated_at, m.thread_id), reverse=True,
        )
        page, cursor = repo.list_page("u1", limit=2)
        assert [m.thread_id for m in page] == [
            ordered[0].thread_id, ordered[1].thread_id,
        ]
        keyset = decode_thread_cursor(cursor)
        assert keyset[1] == ordered[1].thread_id  # cursor 基于本页最后一条
        page2, cursor2 = repo.list_page("u1", limit=2, cursor=cursor)
        assert [m.thread_id for m in page2] == [
            ordered[2].thread_id, ordered[3].thread_id,
        ]
        page3, cursor3 = repo.list_page("u1", limit=2, cursor=cursor2)
        assert [m.thread_id for m in page3] == [ordered[4].thread_id]
        assert cursor3 is None                  # 末页无下一页

    def test_exact_multiple_pages_last_page_has_no_cursor(self):
        repo = InMemoryThreadRepository()
        _seed(repo, "u1", 6)
        page, cursor = repo.list_page("u1", limit=3)
        assert len(page) == 3
        assert cursor is not None
        page2, cursor2 = repo.list_page("u1", limit=3, cursor=cursor)
        assert len(page2) == 3
        assert cursor2 is None

    def test_non_utc_offset_cursor_paginates_identically(self):
        """同一瞬间的 +08:00/-05:00 cursor 必须与 UTC cursor 分页结果一致。"""
        repo = InMemoryThreadRepository()
        metas = _seed(repo, "u1", 5)
        expected = [m.thread_id for m in sorted(
            metas, key=lambda m: (m.updated_at, m.thread_id), reverse=True,
        )]
        _, cursor = repo.list_page("u1", limit=2)
        for hours in (8, -5):
            offset_cursor = _reencode_at_offset(cursor, hours)
            page_by_offset, next_by_offset = repo.list_page(
                "u1", limit=2, cursor=offset_cursor,
            )
            page_by_utc, next_by_utc = repo.list_page("u1", limit=2, cursor=cursor)
            assert [m.thread_id for m in page_by_offset] == [
                m.thread_id for m in page_by_utc
            ]
            assert next_by_offset == next_by_utc  # 下一页位置也收敛

    def test_full_walk_with_offset_cursor_no_duplicate_no_miss(self):
        repo = InMemoryThreadRepository()
        metas = _seed(repo, "u1", 7)
        expected = [m.thread_id for m in sorted(
            metas, key=lambda m: (m.updated_at, m.thread_id), reverse=True,
        )]
        _, cursor = repo.list_page("u1", limit=2)
        cursor = _reencode_at_offset(cursor, 8)  # 首页后改走 +08:00 cursor
        seen: list[str] = []
        for _ in range(10):
            page, cursor = repo.list_page("u1", limit=2, cursor=cursor)
            seen.extend(m.thread_id for m in page)
            if cursor is None:
                break
        # 首页 2 条 + 剩余 5 条，零重复零遗漏
        assert seen == expected[2:]

    @pytest.mark.parametrize("bad_limit", [0, -1, 1.5, "3", True])
    def test_invalid_limit_rejected(self, bad_limit):
        repo = InMemoryThreadRepository()
        with pytest.raises(ValueError):
            repo.list_page("u1", limit=bad_limit)

    @pytest.mark.parametrize(
        "bad_cursor", ["", "   ", "not-base64!!", "AAAA", "e30"],
    )
    def test_invalid_cursor_rejected(self, bad_cursor):
        repo = InMemoryThreadRepository()
        _seed(repo, "u1", 2)
        with pytest.raises(ValueError):
            repo.list_page("u1", limit=2, cursor=bad_cursor)

    def test_touch_reorders_thread_to_front(self):
        repo = InMemoryThreadRepository()
        metas = _seed(repo, "u1", 3)
        ordered = sorted(
            metas, key=lambda m: (m.updated_at, m.thread_id), reverse=True,
        )
        oldest = ordered[-1]
        assert repo.touch(oldest.thread_id) is True
        page, _ = repo.list_page("u1", limit=10)
        assert page[0].thread_id == oldest.thread_id  # 最近活动排最前

    def test_touch_only_updates_updated_at(self):
        repo = InMemoryThreadRepository()
        meta = _meta("u1", updated_at=_T0)
        repo.create(meta)
        before = meta.model_dump()
        assert repo.touch(meta.thread_id) is True
        after = meta.model_dump()
        assert after["updated_at"] > before["updated_at"]
        for field in before:
            if field != "updated_at":
                assert after[field] == before[field]  # 不制造第二真相源

    def test_touch_missing_or_deleted_returns_false(self):
        repo = InMemoryThreadRepository()
        meta = _meta("u1", updated_at=_T0)
        repo.create(meta)
        repo.update(meta.model_copy(update={
            "status": ThreadStatus.DELETED, "deleted_at": utc_now(),
        }))
        assert repo.touch(meta.thread_id) is False   # 已删除不可 touch
        assert repo.touch(new_thread_id()) is False  # 不存在不可 touch

    def test_touch_does_not_leak_across_owner_listing(self):
        """touch 后 list_page 仍只含本人 Thread（无跨用户泄漏）。"""
        repo = InMemoryThreadRepository()
        _seed(repo, "u1", 2)
        other = _meta("u2", updated_at=_T0)
        repo.create(other)
        repo.touch(other.thread_id)
        page, _ = repo.list_page("u1", limit=10)
        assert all(m.user_id == "u1" for m in page)


# ── MySqlThreadStore SQL 形状契约（FakePool，不连 MySQL） ─────────────────


class _RecordingCursor:
    def __init__(self, state):
        self._state = state

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def execute(self, sql, params=None):
        self._state["statements"].append((" ".join(sql.split()), params))

    def fetchall(self):
        return list(self._state["rows"])

    @property
    def rowcount(self):
        return self._state.get("rowcount", 0)

    def close(self):
        pass


class _RecordingConn:
    def __init__(self, state):
        self._state = state

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def cursor(self):
        return _RecordingCursor(self._state)


class _RecordingTxn:
    """事务上下文：``__enter__`` 直接产出游标（对齐 pool.transaction()）。"""

    def __init__(self, state):
        self._state = state

    def __enter__(self):
        return _RecordingCursor(self._state)

    def __exit__(self, *exc):
        return False


class _RecordingPool:
    """记录型连接池替身：记录 (SQL, params)，fetchall 返回预置行。

    形态对齐 MySqlThreadStore 用法：``connection()`` 上下文产出连接、
    连接 ``cursor()`` 上下文产出游标（读路径）；``transaction()``
    上下文直接产出游标（写路径）。"""

    def __init__(self, rows=(), rowcount=0):
        self._state = {"statements": [], "rows": list(rows), "rowcount": rowcount}

    def connection(self):
        return _RecordingConn(self._state)

    def transaction(self):
        return _RecordingTxn(self._state)

    @property
    def statements(self):
        return self._state["statements"]


def _row(meta: ThreadMetadata):
    return (
        meta.thread_id, meta.user_id,
        meta.created_at.isoformat(), meta.updated_at.isoformat(),
        meta.status.value,
        meta.deleted_at.isoformat() if meta.deleted_at else None,
        "{}", None,
    )


class TestMySqlListPageSqlShape:
    def test_first_page_pushes_filter_order_limit_down(self):
        pool = _RecordingPool()
        store = MySqlThreadStore(pool)
        page, next_cursor = store.list_page("u1", limit=20)
        assert page == [] and next_cursor is None
        (sql, params), = pool.statements
        assert "user_id = %s" in sql
        assert "status <> %s" in sql
        assert "ORDER BY updated_at DESC, thread_id DESC" in sql
        assert "LIMIT %s" in sql
        assert params == ("u1", "deleted", 21)  # 每页读 limit+1 判断下一页

    def test_cursor_condition_is_parameterized_never_concatenated(self):
        pool = _RecordingPool()
        store = MySqlThreadStore(pool)
        cursor_at = _T0 + timedelta(minutes=5)
        from Agent.threads.thread_cursor import encode_thread_cursor

        cursor = encode_thread_cursor(cursor_at, new_thread_id())
        store.list_page("u1", limit=20, cursor=cursor)
        (sql, params), = pool.statements
        assert "(updated_at < %s OR (updated_at = %s AND thread_id < %s))" in sql
        # cursor 原文与解码内容均不拼进 SQL 文本
        assert cursor not in sql
        assert params[2] == cursor_at.isoformat()
        assert params[3] == cursor_at.isoformat()
        assert params[4] == decode_thread_cursor(cursor)[1]

    def test_non_utc_offset_cursor_down_params_are_utc_normalized(self):
        """非 UTC offset cursor 下发的 keyset 比较参数必须是 UTC 形态。

        MySQL 列存 UTC ISO 字符串；若把 ``+08:00`` 形态的 isoformat 直接
        下发做字典序比较，同一瞬间的行会被错误包含/排除（B07-C3.1 缺陷）。
        """
        pool = _RecordingPool()
        store = MySqlThreadStore(pool)
        cursor_at = datetime(2026, 1, 1, 13, 0, tzinfo=timezone(timedelta(hours=8)))
        # encode 自动规范化 UTC；再重编码为 +08:00 表示，模拟客户端回传
        cursor = _reencode_at_offset(encode_thread_cursor(cursor_at, new_thread_id()), 8)
        store.list_page("u1", limit=20, cursor=cursor)
        (sql, params), = pool.statements
        utc_iso = cursor_at.astimezone(timezone.utc).isoformat()
        assert params[2] == utc_iso
        assert params[3] == utc_iso
        assert "+08:00" not in str(params[2]) and "+08:00" not in str(params[3])

    def test_next_cursor_built_from_limit_th_row(self):
        metas = [_meta("u1", updated_at=_T0 + timedelta(minutes=i)) for i in range(3)]
        ordered = sorted(
            metas, key=lambda m: (m.updated_at, m.thread_id), reverse=True,
        )
        pool = _RecordingPool(rows=[_row(m) for m in ordered])
        store = MySqlThreadStore(pool)
        page, next_cursor = store.list_page("u1", limit=2)
        assert [m.thread_id for m in page] == [
            ordered[0].thread_id, ordered[1].thread_id,
        ]
        assert next_cursor is not None
        assert decode_thread_cursor(next_cursor)[1] == ordered[1].thread_id

    def test_short_page_has_no_next_cursor(self):
        metas = [_meta("u1", updated_at=_T0)]
        pool = _RecordingPool(rows=[_row(m) for m in metas])
        page, next_cursor = MySqlThreadStore(pool).list_page("u1", limit=20)
        assert len(page) == 1 and next_cursor is None

    @pytest.mark.parametrize("bad_limit", [0, -1, 1.5, "3", True])
    def test_invalid_limit_rejected_before_sql(self, bad_limit):
        pool = _RecordingPool()
        with pytest.raises(ValueError):
            MySqlThreadStore(pool).list_page("u1", limit=bad_limit)
        assert pool.statements == []  # 非法参数不下发 SQL

    @pytest.mark.parametrize(
        "bad_cursor", ["", "   ", "not-base64!!", "AAAA", "e30"],
    )
    def test_invalid_cursor_rejected_before_sql(self, bad_cursor):
        pool = _RecordingPool()
        with pytest.raises(ValueError):
            MySqlThreadStore(pool).list_page("u1", limit=5, cursor=bad_cursor)
        assert pool.statements == []

    def test_touch_uses_parameterized_update(self):
        pool = _RecordingPool(rowcount=1)
        tid = new_thread_id()
        assert MySqlThreadStore(pool).touch(tid) is True
        (sql, params), = pool.statements
        assert sql.startswith("UPDATE threads SET updated_at = %s")
        assert "WHERE thread_id = %s AND status <> %s" in sql
        assert params[1] == tid
        assert params[2] == "deleted"

    def test_touch_missing_or_deleted_returns_false(self):
        pool = _RecordingPool(rowcount=0)
        assert MySqlThreadStore(pool).touch(new_thread_id()) is False
