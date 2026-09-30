# -*- coding: utf-8 -*-
"""``MySqlPlanningDraftStore`` MySQL 集成测试（B07-C10；v6 表）。

前置门：``HERITAGE_AGENT_V1_DB_*`` 齐备且库名精确为 ``heritage_agent_v1``
（缺环境变量时整体 skip，默认回归门不依赖 MySQL）。

安全边界（本文件内固化）：
- 启动后断言连接库名精确等于 ``heritage_agent_v1``；
- 每测试用随机 draft/thread 标识，结束时定向 DELETE 本测试创建的
  ``planning_drafts`` 行（绝不 TRUNCATE/DROP/ALTER schema）；
- 迁移账本断言为只读；既有 v1-v5 表（threads 等）核心列不变的轻断言；
- 不读写业务库 heritage_db 的任何对象。

覆盖：v6 建表与账本、``create_or_get`` 幂等（UNIQUE 约束路径）与跨用户
拒绝、``get``/``get_by_thread`` owner 隔离与 404、``list_by_actor`` 排序、
``update`` 乐观并发（stale 版本 → ``PLANNING_DRAFT_CONFLICT``）、JSON 列
unicode 偏好快照往返。
"""

from __future__ import annotations

import os
from datetime import datetime, timedelta, timezone

import pytest

from Agent.core.contracts import (
    ErrorCode,
    new_draft_id,
    new_thread_id,
    utc_now,
)
from Agent.domain.planning_draft.planning import (
    FavoritePreference,
    PlanningDraft,
    PlanningDraftStatus,
    PlanningRequirements,
    UserFavoriteEntry,
    apply_field_updates,
)
from Agent.infrastructure.persistence import (
    build_persistence_components,
    load_persistence_config,
)
from Agent.infrastructure.persistence.planning_store import (
    MySqlPlanningDraftStore,
)
from Agent.runtime import HarnessRuntimeError


def _db_env_ready() -> tuple[bool, str]:
    required = [
        "HERITAGE_AGENT_V1_DB_HOST",
        "HERITAGE_AGENT_V1_DB_PORT",
        "HERITAGE_AGENT_V1_DB_NAME",
        "HERITAGE_AGENT_V1_DB_USER",
        "HERITAGE_AGENT_V1_DB_PASSWORD",
        "HERITAGE_AGENT_V1_DB_POOL_SIZE",
    ]
    missing = [key for key in required if not os.environ.get(key)]
    if missing:
        return False, "缺少环境变量: " + ", ".join(missing)
    if os.environ["HERITAGE_AGENT_V1_DB_NAME"].strip() != "heritage_agent_v1":
        return False, "HERITAGE_AGENT_V1_DB_NAME 不是授权库名 heritage_agent_v1"
    return True, "ok"


_GATE = _db_env_ready()
requires_mysql = pytest.mark.skipif(
    not _GATE[0], reason=f"MySQL 集成测试前置不满足: {_GATE[1]}"
)

pytestmark = [requires_mysql]


@pytest.fixture(scope="module")
def store() -> MySqlPlanningDraftStore:
    components = build_persistence_components(load_persistence_config())
    assert components.pool.database == "heritage_agent_v1"
    with components.pool.transaction() as cur:
        cur.execute("SELECT DATABASE()")
        row = cur.fetchone()
        assert row is not None and row[0] == "heritage_agent_v1", (
            f"连接数据库 {row[0] if row else None!r} 不是授权库 heritage_agent_v1"
        )
    yield MySqlPlanningDraftStore(components.pool)
    components.close()


@pytest.fixture
def cleanup(store):
    """定向清理：登记本测试的 draft/thread 标识，结束逐一 DELETE；
    绝不 TRUNCATE/DROP/ALTER schema；未登记对象不触碰。"""
    draft_ids: list[str] = []
    thread_ids: list[str] = []
    yield draft_ids, thread_ids
    with store._pool.transaction() as cur:
        for tid in thread_ids:
            cur.execute(
                "DELETE FROM planning_drafts WHERE thread_id = %s", (tid,))
        for did in draft_ids:
            cur.execute(
                "DELETE FROM planning_drafts WHERE draft_id = %s", (did,))


_T0 = datetime(2026, 3, 1, tzinfo=timezone.utc)

_MANUAL = (
    FavoritePreference(
        heritage_id="heritage-12", name="西安鼓乐·专项", category="传统音乐",
        region="陕西", image_ref="/media/guyue.png", priority="manual",
        position=0,
    ),
)
_FAVORITES = (
    FavoritePreference(
        heritage_id="heritage-3", name="凤翔泥塑·北方的泥巴", category="传统美术",
        region="宝鸡", image_ref=None, priority="favorites", position=0,
    ),
)
_READY_ENTRIES = {
    "departure_location": {"value": "西安钟楼", "source": "user_input"},
    "travel_days": {"value": 3, "source": "choice_card"},
    "travel_mode": {"value": "self_driving", "source": "user_input"},
    "companion_group": {"value": "family", "source": "user_input"},
    "budget_tier": {"value": "standard", "source": "choice_card"},
}


def _draft(actor: str, *, thread_id: str | None = None,
           status: PlanningDraftStatus = PlanningDraftStatus.COLLECTING,
           requirements: PlanningRequirements | None = None,
           manual: tuple = (), favorites: tuple = (), version: int = 1,
           updated_at: datetime | None = None) -> PlanningDraft:
    ts = (updated_at or utc_now()).isoformat()
    return PlanningDraft(
        draft_id=new_draft_id(), thread_id=thread_id or new_thread_id(),
        actor_user_id=actor, status=status,
        requirements=requirements or PlanningRequirements(),
        manual_preferences=manual, favorite_preferences=favorites,
        version=version, created_at=ts, updated_at=ts,
    )


def _register(draft: PlanningDraft, cleanup) -> None:
    cleanup[0].append(draft.draft_id)
    cleanup[1].append(draft.thread_id)


def _code(exc_info) -> ErrorCode:
    return exc_info.value.code


class TestDatabaseIsolation:
    def test_connected_to_authorized_database(self, store):
        assert store._pool.database == "heritage_agent_v1"


class TestSchemaLedgerReadonly:
    """迁移账本只读核验：账本与代码迁移全集一致、v6 已落账、
    planning_drafts 表存在、既有 threads 表核心列未被 v6 改写。"""

    def test_ledger_and_v6_table_present(self, store):
        from Agent.infrastructure.persistence.schema import MIGRATIONS

        with store._pool.connection() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT DATABASE()")
                database = cur.fetchone()[0]
                cur.execute(
                    "SELECT version FROM schema_migrations ORDER BY version"
                )
                versions = [r[0] for r in cur.fetchall()]
                cur.execute(
                    "SELECT COUNT(*) FROM information_schema.tables "
                    "WHERE table_schema = %s AND table_name = %s",
                    (database, "planning_drafts"),
                )
                v6_table = cur.fetchone()[0]
                cur.execute(
                    "SELECT column_name FROM information_schema.columns "
                    "WHERE table_schema = %s AND table_name = 'threads' "
                    "AND column_name IN ('thread_id','user_id','status',"
                    "'created_at','updated_at')",
                    (database,),
                )
                thread_columns = {r[0] for r in cur.fetchall()}
        assert database == "heritage_agent_v1"
        assert versions == [v for v, _ in MIGRATIONS]
        assert MIGRATIONS[-1][0] == len(MIGRATIONS)  # 迁移版本连续且账本为最新
        assert v6_table == 1
        assert thread_columns == {               # v1-v5 既有列未被改写
            "thread_id", "user_id", "status", "created_at", "updated_at",
        }


class TestCreateOrGet:
    def test_first_insert_then_idempotent_reget(self, store, cleanup):
        actor = f"ituser-{new_thread_id()[:8]}"
        draft = _draft(actor)
        _register(draft, cleanup)
        created, created_flag = store.create_or_get(draft, actor)
        assert created_flag is True
        assert created.draft_id == draft.draft_id
        # 同 Thread 再次 create-or-get → 返回既有草稿（不新建）。
        second = _draft(actor, thread_id=draft.thread_id)
        existing, created_flag = store.create_or_get(second, actor)
        assert created_flag is False
        assert existing.draft_id == draft.draft_id

    def test_cross_user_create_or_get_forbidden(self, store, cleanup):
        owner = f"ituser-{new_thread_id()[:8]}"
        draft = _draft(owner)
        _register(draft, cleanup)
        store.create_or_get(draft, owner)
        intruder = f"ituser-{new_thread_id()[:8]}"
        intruder_draft = _draft(intruder, thread_id=draft.thread_id)
        _register(intruder_draft, cleanup)
        with pytest.raises(HarnessRuntimeError) as exc_info:
            store.create_or_get(intruder_draft, intruder)
        assert _code(exc_info) is ErrorCode.THREAD_FORBIDDEN
        # 侵入者的草稿未插入：该 Thread 仍只有 owner 一行。
        with store._pool.connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT COUNT(*) FROM planning_drafts WHERE thread_id = %s",
                    (draft.thread_id,),
                )
                assert cur.fetchone()[0] == 1


class TestGetAndGetByThread:
    def test_get_roundtrip(self, store, cleanup):
        actor = f"ituser-{new_thread_id()[:8]}"
        draft = _draft(
            actor, requirements=PlanningRequirements(_READY_ENTRIES),
            manual=_MANUAL, favorites=_FAVORITES,
        )
        _register(draft, cleanup)
        store.create_or_get(draft, actor)
        loaded = store.get(draft.draft_id, actor)
        assert loaded.draft_id == draft.draft_id
        assert loaded.status is PlanningDraftStatus.COLLECTING
        assert loaded.version == 1
        assert loaded.requirements.value_of("departure_location") == "西安钟楼"
        assert loaded.requirements.value_of("travel_days") == 3
        assert (loaded.manual_preferences[0].name
                == "西安鼓乐·专项")          # JSON 列 unicode 往返
        assert (loaded.favorite_preferences[0].heritage_id == "heritage-3")
        assert loaded.favorite_preferences[0].image_ref is None

    def test_get_unknown_is_not_found(self, store):
        with pytest.raises(HarnessRuntimeError) as exc_info:
            store.get(new_draft_id(), "nobody")
        assert _code(exc_info) is ErrorCode.PLANNING_DRAFT_NOT_FOUND

    def test_get_wrong_owner_is_forbidden(self, store, cleanup):
        actor = f"ituser-{new_thread_id()[:8]}"
        draft = _draft(actor)
        _register(draft, cleanup)
        store.create_or_get(draft, actor)
        with pytest.raises(HarnessRuntimeError) as exc_info:
            store.get(draft.draft_id, f"ituser-{new_thread_id()[:8]}")
        assert _code(exc_info) is ErrorCode.THREAD_FORBIDDEN

    def test_get_by_thread_hit_miss_and_owner(self, store, cleanup):
        actor = f"ituser-{new_thread_id()[:8]}"
        draft = _draft(actor)
        _register(draft, cleanup)
        store.create_or_get(draft, actor)
        found = store.get_by_thread(draft.thread_id, actor)
        assert found is not None and found.draft_id == draft.draft_id
        assert store.get_by_thread(new_thread_id(), actor) is None
        with pytest.raises(HarnessRuntimeError) as exc_info:
            store.get_by_thread(draft.thread_id, "intruder")
        assert _code(exc_info) is ErrorCode.THREAD_FORBIDDEN


class TestListByActor:
    def test_ordering_desc_and_owner_isolation(self, store, cleanup):
        actor = f"ituser-{new_thread_id()[:8]}"
        drafts = [
            _draft(actor, updated_at=_T0 + timedelta(minutes=i))
            for i in range(3)
        ]
        for d in drafts:
            _register(d, cleanup)
            store.create_or_get(d, actor)
        other = _draft(f"ituser-{new_thread_id()[:8]}")
        _register(other, cleanup)
        store.create_or_get(other, other.actor_user_id)
        listed = store.list_by_actor(actor)
        mine = {d.draft_id for d in drafts}
        assert mine <= {d.draft_id for d in listed}
        assert other.draft_id not in {d.draft_id for d in listed}
        # updated_at DESC：本测试三条按时间倒序出现在自身相对次序。
        ids = [d.draft_id for d in listed]
        positions = [ids.index(d.draft_id) for d in drafts]
        assert positions == sorted(positions, reverse=True)
        # 末位（最早更新）是本测试最早那条。
        assert ids[-1] == drafts[0].draft_id


class TestUpdate:
    def test_update_bumps_version_and_persists_state(self, store, cleanup):
        actor = f"ituser-{new_thread_id()[:8]}"
        draft = _draft(actor, manual=_MANUAL, favorites=_FAVORITES)
        _register(draft, cleanup)
        store.create_or_get(draft, actor)
        updated = PlanningDraft(
            draft_id=draft.draft_id, thread_id=draft.thread_id,
            actor_user_id=actor, status=PlanningDraftStatus.READY,
            requirements=PlanningRequirements(_READY_ENTRIES),
            manual_preferences=draft.manual_preferences,
            favorite_preferences=draft.favorite_preferences,
            version=2, created_at=draft.created_at,
            updated_at=utc_now().isoformat(),
        )
        stored = store.update(updated, expected_version=1)
        assert stored.version == 2
        loaded = store.get(draft.draft_id, actor)
        assert loaded.version == 2
        assert loaded.status is PlanningDraftStatus.READY
        assert loaded.requirements.value_of("budget_tier") == "standard"
        assert loaded.manual_preferences[0].position == 0

    def test_update_stale_version_conflicts(self, store, cleanup):
        actor = f"ituser-{new_thread_id()[:8]}"
        draft = _draft(actor)
        _register(draft, cleanup)
        store.create_or_get(draft, actor)
        v2 = PlanningDraft(
            draft_id=draft.draft_id, thread_id=draft.thread_id,
            actor_user_id=actor, status=PlanningDraftStatus.COLLECTING,
            requirements=PlanningRequirements(), manual_preferences=(),
            favorite_preferences=(), version=2,
            created_at=draft.created_at, updated_at=utc_now().isoformat(),
        )
        store.update(v2, expected_version=1)   # 先合法推进到 v2
        v3 = PlanningDraft(
            draft_id=draft.draft_id, thread_id=draft.thread_id,
            actor_user_id=actor, status=PlanningDraftStatus.COLLECTING,
            requirements=PlanningRequirements(), manual_preferences=(),
            favorite_preferences=(), version=3,
            created_at=draft.created_at, updated_at=utc_now().isoformat(),
        )
        # stale expected_version：行已 v2，仍按 v1 提交 → 冲突。
        with pytest.raises(HarnessRuntimeError) as exc_info:
            store.update(v3, expected_version=1)
        assert _code(exc_info) is ErrorCode.PLANNING_DRAFT_CONFLICT
        # 冲突后行未被改写（仍是 v2、COLLECTING）。
        loaded = store.get(draft.draft_id, actor)
        assert loaded.version == 2
        assert loaded.status is PlanningDraftStatus.COLLECTING

    def test_update_unknown_is_not_found(self, store, cleanup):
        actor = f"ituser-{new_thread_id()[:8]}"
        draft = _draft(actor)
        _register(draft, cleanup)
        with pytest.raises(HarnessRuntimeError) as exc_info:
            store.update(draft, expected_version=1)
        assert _code(exc_info) is ErrorCode.PLANNING_DRAFT_NOT_FOUND

    def test_update_wrong_owner_is_forbidden(self, store, cleanup):
        actor = f"ituser-{new_thread_id()[:8]}"
        draft = _draft(actor)
        _register(draft, cleanup)
        store.create_or_get(draft, actor)
        forged = PlanningDraft(
            draft_id=draft.draft_id, thread_id=draft.thread_id,
            actor_user_id="attacker", status=PlanningDraftStatus.COLLECTING,
            requirements=PlanningRequirements(), manual_preferences=(),
            favorite_preferences=(), version=2,
            created_at=draft.created_at, updated_at=utc_now().isoformat(),
        )
        with pytest.raises(HarnessRuntimeError) as exc_info:
            store.update(forged, expected_version=1)
        assert _code(exc_info) is ErrorCode.THREAD_FORBIDDEN


class TestSelectionClearingPersistence:
    """B07-C10.1 回归：取消全部手动勾选（提交空数组）经真实 MySQL
    持久化后，刷新回读快照/优先级/版本一致；原手动项目只回到其余
    收藏层（priority=favorites），不残留手动优先级。"""

    @staticmethod
    def _entries() -> tuple[UserFavoriteEntry, ...]:
        return tuple(
            UserFavoriteEntry(
                heritage_id=hid, name=f"集成收藏·{hid}", category="传统音乐",
                region="陕西", image_ref=None, is_public=True,
            )
            for hid in ("heritage-12", "heritage-3")
        )

    def test_clear_selection_survives_reload(self, store, cleanup):
        actor = f"ituser-{new_thread_id()[:8]}"
        e12, e3 = self._entries()
        draft = _draft(actor)
        _register(draft, cleanup)
        store.create_or_get(draft, actor)

        # 第一步：勾选 heritage-12（非空全量替换，其余收藏层仅 heritage-3）。
        picked = apply_field_updates(
            draft, [],
            manual_entries=(e12,), favorite_entries=(e3,),
        )
        stored = store.update(picked, expected_version=1)
        assert stored.version == 2
        loaded = store.get(draft.draft_id, actor)
        assert [m.heritage_id for m in loaded.manual_preferences] == ["heritage-12"]
        assert loaded.manual_preferences[0].priority == "manual"
        assert [f.heritage_id for f in loaded.favorite_preferences] == ["heritage-3"]

        # 第二步：提交空勾选（明确清空）——原手动项目回到其余收藏层。
        cleared = apply_field_updates(
            loaded, [],
            manual_entries=(), favorite_entries=(e12, e3),
        )
        store.update(cleared, expected_version=2)
        cleared_loaded = store.get(draft.draft_id, actor)
        assert cleared_loaded.version == 3
        assert cleared_loaded.manual_preferences == ()
        assert cleared_loaded.status is PlanningDraftStatus.COLLECTING
        assert [f.heritage_id for f in cleared_loaded.favorite_preferences] == [
            "heritage-12", "heritage-3",
        ]                                  # 按 heritage_id 稳定排序
        assert all(f.priority == "favorites"
                   for f in cleared_loaded.favorite_preferences)

        # 刷新（再次回读）：快照与上一次完全一致，无隐式变化。
        refreshed = store.get(draft.draft_id, actor)
        assert refreshed.version == cleared_loaded.version
        assert refreshed.manual_preferences == ()
        assert refreshed.favorite_preferences == cleared_loaded.favorite_preferences
        assert (refreshed.requirements.as_storage_dict()
                == cleared_loaded.requirements.as_storage_dict())
