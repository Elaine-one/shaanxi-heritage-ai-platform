# -*- coding: utf-8 -*-
"""Thread 历史列表分页 MySQL 集成测试（B07-C3.1）。

前置门：``AGENT_DB_*`` 齐备且库名精确为 ``heritage_agent_v1``
（缺环境变量时整体 skip，默认回归门不依赖 MySQL）。

安全边界（本文件内固化）：
- 启动后断言连接库名精确等于 ``heritage_agent_v1``；
- 每测试用随机 user/thread 标识，结束时定向 DELETE 本测试数据
  （绝不 TRUNCATE/DROP/ALTER schema）；
- 不读写业务库 heritage_db 的任何对象。

覆盖：keyset 分页（首页/中间页/末页、多页拼接零重复零遗漏）、稳定排序
``(updated_at, thread_id)`` 倒序、DELETED 过滤、owner 隔离、touch 真实
生效、InMemory 与 MySQL 同数据集对拍、非 UTC offset cursor 与 UTC cursor
分页一致（时间键规范化 UTC，B07-C3.1 缺陷反例）。
"""

from __future__ import annotations

import os
import uuid
from datetime import datetime, timedelta, timezone

import pytest

from Agent.core.contracts import ThreadStatus, new_thread_id, utc_now
from Agent.infrastructure.persistence import (
    build_persistence_components,
    load_persistence_config,
)
from Agent.infrastructure.persistence.thread_store import MySqlThreadStore
from Agent.threads.memory_repository import InMemoryThreadRepository
from Agent.threads.models import ThreadMetadata
from Agent.threads.thread_cursor import decode_thread_cursor


def _db_env_ready() -> tuple[bool, str]:
    required = [
        "AGENT_DB_HOST",
        "AGENT_DB_PORT",
        "AGENT_DB_NAME",
        "AGENT_DB_USER",
        "AGENT_DB_PASSWORD",
        "AGENT_DB_POOL_SIZE",
    ]
    missing = [key for key in required if not os.environ.get(key)]
    if missing:
        return False, "缺少环境变量: " + ", ".join(missing)
    if os.environ["AGENT_DB_NAME"].strip() != "heritage_agent_v1":
        return False, "AGENT_DB_NAME 不是授权库名 heritage_agent_v1"
    return True, "ok"


_GATE = _db_env_ready()
requires_mysql = pytest.mark.skipif(
    not _GATE[0], reason=f"MySQL 集成测试前置不满足: {_GATE[1]}"
)

pytestmark = [requires_mysql]


@pytest.fixture(scope="module")
def store() -> MySqlThreadStore:
    components = build_persistence_components(load_persistence_config())
    assert components.pool.database == "heritage_agent_v1"
    with components.pool.transaction() as cur:
        cur.execute("SELECT DATABASE()")
        row = cur.fetchone()
        assert row is not None and row[0] == "heritage_agent_v1", (
            f"连接数据库 {row[0] if row else None!r} 不是授权库 heritage_agent_v1"
        )
    yield MySqlThreadStore(components.pool)
    components.close()


@pytest.fixture
def cleanup(store):
    """定向清理：登记本测试创建的 thread 标识，结束逐一 DELETE；
    绝不 TRUNCATE/DROP/ALTER schema；未登记对象不触碰。"""
    created: list[str] = []
    yield created
    with store._pool.transaction() as cur:
        for tid in created:
            cur.execute(
                "DELETE FROM transcript_messages WHERE thread_id = %s", (tid,))
            cur.execute(
                "DELETE FROM runtime_events WHERE thread_id = %s", (tid,))
            from Agent.tests.fixtures.archive_cleanup import clear_fixture_archives
            clear_fixture_archives(cur, thread_id=tid)
            cur.execute("DELETE FROM runs WHERE thread_id = %s", (tid,))
            cur.execute("DELETE FROM threads WHERE thread_id = %s", (tid,))


_T0 = datetime(2026, 1, 1, tzinfo=timezone.utc)


def _meta(user_id: str, *, updated_at: datetime,
          status: ThreadStatus = ThreadStatus.ACTIVE) -> ThreadMetadata:
    return ThreadMetadata(
        thread_id=new_thread_id(), user_id=user_id, status=status,
        created_at=updated_at - timedelta(hours=1),
        updated_at=updated_at,
        deleted_at=utc_now() if status is ThreadStatus.DELETED else None,
    )


def _seed(store, cleanup, user_id: str, count: int, *,
          deleted_last: bool = False) -> list[ThreadMetadata]:
    metas = []
    for i in range(count):
        status = (
            ThreadStatus.DELETED if deleted_last and i == count - 1
            else ThreadStatus.ACTIVE
        )
        meta = _meta(user_id, updated_at=_T0 + timedelta(minutes=i),
                     status=status)
        store.create(meta)
        cleanup.append(meta.thread_id)
        metas.append(meta)
    return metas


def _expected_order(metas: list[ThreadMetadata]) -> list[str]:
    return [
        m.thread_id for m in sorted(
            metas, key=lambda m: (m.updated_at, m.thread_id), reverse=True,
        )
        if m.status is not ThreadStatus.DELETED
    ]


def _walk_all(store, user_id: str, limit: int) -> tuple[list[str], list]:
    """以 limit 翻完整页：返回 (thread_id 拼接序列, 逐页 next_cursor)。"""
    seen: list[str] = []
    cursors: list = []
    cursor = None
    for _ in range(20):
        page, cursor = store.list_page(user_id, limit=limit, cursor=cursor)
        seen.extend(m.thread_id for m in page)
        cursors.append(cursor)
        if cursor is None:
            break
    return seen, cursors


class TestDatabaseIsolation:
    def test_connected_to_authorized_database(self, store):
        assert store._pool.database == "heritage_agent_v1"


class TestSchemaVersionReadonly:
    """授权库 schema/迁移账本只读核验（账本与代码迁移全集一致；
    threads 表既有列即可承载列表分页与 touch）。"""

    def test_migration_ledger_untouched(self, store):
        from Agent.infrastructure.persistence.schema import MIGRATIONS

        with store._pool.connection() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT VERSION()")
                mysql_version = cur.fetchone()[0]
                cur.execute("SELECT DATABASE()")
                database = cur.fetchone()[0]
                cur.execute(
                    "SELECT version FROM schema_migrations ORDER BY version"
                )
                versions = [r[0] for r in cur.fetchall()]
        assert database == "heritage_agent_v1"
        assert mysql_version
        assert versions == [v for v, _ in MIGRATIONS]


class TestMySqlThreadListPagination:
    def test_pagination_walk_order_and_no_duplicate_no_miss(
        self, store, cleanup,
    ):
        user = f"ituser-{uuid.uuid4().hex[:12]}"
        metas = _seed(store, cleanup, user, 5)
        seen, cursors = _walk_all(store, user, limit=2)
        assert seen == _expected_order(metas)   # 排序 + 零重复 + 零遗漏
        assert cursors[-1] is None              # 末页无下一页
        assert len(cursors) == 3                # 5 条 / 每页 2 → 3 页

    def test_owner_isolation_across_users(self, store, cleanup):
        user_a = f"ituser-{uuid.uuid4().hex[:12]}"
        user_b = f"ituser-{uuid.uuid4().hex[:12]}"
        metas_a = _seed(store, cleanup, user_a, 3)
        _seed(store, cleanup, user_b, 2)
        seen, _ = _walk_all(store, user_a, limit=10)
        assert seen == _expected_order(metas_a)

    def test_deleted_threads_excluded_from_listing(self, store, cleanup):
        user = f"ituser-{uuid.uuid4().hex[:12]}"
        metas = _seed(store, cleanup, user, 3, deleted_last=True)
        seen, _ = _walk_all(store, user, limit=10)
        assert seen == _expected_order(metas)   # DELETED 行不可见

    def test_next_cursor_decodes_to_last_row_position(self, store, cleanup):
        user = f"ituser-{uuid.uuid4().hex[:12]}"
        metas = _seed(store, cleanup, user, 3)
        ordered = _expected_order(metas)
        page, cursor = store.list_page(user, limit=2)
        assert [m.thread_id for m in page] == ordered[:2]
        keyset = decode_thread_cursor(cursor)
        assert keyset[1] == ordered[1]          # 基于本页最后一条

    def test_touch_updates_row_reorders_and_guards(self, store, cleanup):
        user = f"ituser-{uuid.uuid4().hex[:12]}"
        metas = _seed(store, cleanup, user, 3)
        oldest = min(metas, key=lambda m: m.updated_at)
        before = store.get(oldest.thread_id)
        assert before.updated_at == oldest.updated_at
        assert store.touch(oldest.thread_id) is True
        after = store.get(oldest.thread_id)
        assert after.updated_at > oldest.updated_at
        # 其他字段不被 touch 改写（无第二真相源）
        assert after.user_id == before.user_id
        assert after.status is before.status
        assert after.created_at == before.created_at
        assert after.display_metadata == before.display_metadata
        # 最近活动排最前
        seen, _ = _walk_all(store, user, limit=10)
        assert seen[0] == oldest.thread_id
        # 不存在 / 已删除：False
        assert store.touch(new_thread_id()) is False
        deleted = _meta(user, updated_at=_T0 + timedelta(hours=9),
                        status=ThreadStatus.DELETED)
        store.create(deleted)
        cleanup.append(deleted.thread_id)
        assert store.touch(deleted.thread_id) is False

    def test_inmemory_mysql_parity_same_dataset(self, store, cleanup):
        """同数据集：InMemory 与 MySQL 逐页顺序与 next_cursor 完全一致。"""
        user = f"ituser-{uuid.uuid4().hex[:12]}"
        metas = _seed(store, cleanup, user, 4, deleted_last=True)
        memory_repo = InMemoryThreadRepository()
        for m in metas:
            memory_repo.create(m)
        mysql_seen, mysql_cursors = _walk_all(store, user, limit=2)
        mem_seen, mem_cursors = _walk_all(memory_repo, user, limit=2)
        assert mysql_seen == mem_seen == _expected_order(metas)
        assert mysql_cursors == mem_cursors      # 相同末行 → 相同 cursor

    def test_non_utc_offset_cursor_paginates_identically_on_real_db(
        self, store, cleanup,
    ):
        """真实库反例：同一瞬间 +08:00 cursor 与 UTC cursor 分页一致。

        MySQL 列存 UTC ISO 字符串；若 cursor 时间不规范化 UTC，字典序
        与时间序错乱会导致本测试翻页重复/遗漏（B07-C3.1 缺陷反例）。
        """
        import base64
        import json

        user = f"ituser-{uuid.uuid4().hex[:12]}"
        metas = _seed(store, cleanup, user, 5)
        ordered = _expected_order(metas)
        page, cursor = store.list_page(user, limit=2)
        assert [m.thread_id for m in page] == ordered[:2]
        updated_at, thread_id = decode_thread_cursor(cursor)
        payload = json.dumps({
            "updated_at": updated_at.astimezone(
                timezone(timedelta(hours=8))
            ).isoformat(),
            "thread_id": thread_id,
        })
        offset_cursor = base64.b64encode(payload.encode("utf-8")).decode("ascii")
        page_by_offset, next_by_offset = store.list_page(
            user, limit=2, cursor=offset_cursor,
        )
        page_by_utc, next_by_utc = store.list_page(user, limit=2, cursor=cursor)
        assert [m.thread_id for m in page_by_offset] == [
            m.thread_id for m in page_by_utc
        ] == ordered[2:4]
        assert next_by_offset == next_by_utc

    def test_offset_cursor_full_walk_no_duplicate_no_miss(self, store, cleanup):
        """真实库：首页后全程改走 +08:00 重编码 cursor，仍零重复零遗漏。"""
        import base64
        import json

        user = f"ituser-{uuid.uuid4().hex[:12]}"
        metas = _seed(store, cleanup, user, 5)
        ordered = _expected_order(metas)
        _, cursor = store.list_page(user, limit=2)
        updated_at, thread_id = decode_thread_cursor(cursor)
        payload = json.dumps({
            "updated_at": updated_at.astimezone(
                timezone(timedelta(hours=8))
            ).isoformat(),
            "thread_id": thread_id,
        })
        cursor = base64.b64encode(payload.encode("utf-8")).decode("ascii")
        seen: list[str] = []
        for _ in range(10):
            page, cursor = store.list_page(user, limit=2, cursor=cursor)
            seen.extend(m.thread_id for m in page)
            if cursor is None:
                break
        assert seen == ordered[2:]  # 首页 2 条 + 剩余 3 条，零重复零遗漏
