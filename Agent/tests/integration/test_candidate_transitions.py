# -*- coding: utf-8 -*-
"""候选 accept/finalize/discard 跨仓储单事务协调器 MySQL 集成测试
（B07-C12.1 确立；B07-C13 扩展：confirm 拆分 accept+finalize；
B07-C14 扩展：finalize 联动渲染 + artifact 落库 R4/R6/R8/R18）。

前置门：``HERITAGE_AGENT_V1_DB_*`` 齐备且库名精确为 ``heritage_agent_v1``
（缺环境变量时整体 skip，默认回归门不依赖 MySQL）。

安全边界（本文件内固化）：
- 启动后断言连接库名精确等于 ``heritage_agent_v1``；
- 每测试随机 thread/plan/draft 标识，结束定向 DELETE 本测试创建的
  ``artifacts``/``plan_revisions``/``plans``/``planning_drafts`` 行（绝不
  TRUNCATE/DROP/ALTER schema）；
- 不读写业务库 heritage_db 的任何对象。

覆盖（单事务原子性 / 故障注入 / 幂等恢复 / 并发恰一 / 遗留 fail-closed）：
- accept：revision CANDIDATE→PREVIEW→APPROVED + 草稿 CANDIDATE_READY→
  APPROVED（接受≠保存，committed 指针未动）；
- finalize：revision APPROVED→COMMITTED（乐观并发 base 三方一致）+
  committed 指针落位 + candidate 指针清空 + 草稿 APPROVED→CONFIRMED；
- discard：revision DISCARDED 清指针 + 草稿按就绪派生回 READY；
- 第二阶段（草稿 CAS）注入异常/未命中 → 整体回滚（含 finalize 已执行的
  commit 一并回滚），零半成功残留；失败后重试成功（不卡死）；
- 双线程并发 accept/finalize 恰一成功（FOR UPDATE + CAS 串行化）；
- C11-E 遗留形态（CONFIRMED + committed 空）三动作全部 fail-closed 409，
  遗留数据零改写（决策 D-1：只读兼容 shim，不做 DML 迁移）；
- C14 finalize 联动：渲染失败 → commit/artifact 全回滚零残留（R4）；
  占位 artifact 行同事务升级 ready + 正文（R6）；并发 artifact 请求与
  finalize 同键收敛（R8）；真实渲染产物落库全链路凭据（R18）。
"""

from __future__ import annotations

import json
import threading
import uuid
from dataclasses import replace as dataclasses_replace
from datetime import datetime, timezone

import pytest

from Agent.core.contracts import (
    ErrorCode,
    RevisionStatus,
    new_draft_id,
    new_plan_id,
    new_revision_id,
    new_thread_id,
    utc_now,
)
from Agent.domain.plan_artifacts.plan import PlanRevision
from Agent.domain.planning_draft.planning import (
    FavoritePreference,
    PlanningDraft,
    PlanningDraftStatus,
    PlanningRequirements,
)
from Agent.domain.itinerary.travel_planning import (
    CandidateItinerary,
    InformationStatus,
    ItineraryDay,
    ItineraryStop,
    LocationPrecision,
    LocationRef,
    LocationSource,
    TransitOption,
    candidate_from_payload,
    candidate_to_payload,
    items_from_stops_and_blocks,
)
from Agent.infrastructure.persistence import (
    build_persistence_components,
    load_persistence_config,
)
from Agent.infrastructure.persistence.candidate_transitions import (
    MySqlCandidateTransitions,
)
from Agent.infrastructure.persistence.plan_store import MySqlPlanStore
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
    missing = [key for key in required if not os_environ_get(key)]
    if missing:
        return False, "缺少环境变量: " + ", ".join(missing)
    if environ_db_name() != "heritage_agent_v1":
        return False, "HERITAGE_AGENT_V1_DB_NAME 不是授权库名 heritage_agent_v1"
    return True, "ok"


def os_environ_get(key: str) -> str | None:
    import os

    return os.environ.get(key)


def environ_db_name() -> str:
    import os

    return os.environ.get("HERITAGE_AGENT_V1_DB_NAME", "").strip()


_GATE = _db_env_ready()
requires_mysql = pytest.mark.skipif(
    not _GATE[0], reason=f"MySQL 集成测试前置不满足: {_GATE[1]}"
)

pytestmark = [requires_mysql]


@pytest.fixture(scope="module")
def components():
    comps = build_persistence_components(load_persistence_config())
    assert comps.pool.database == "heritage_agent_v1"
    with comps.pool.transaction() as cur:
        cur.execute("SELECT DATABASE()")
        row = cur.fetchone()
        assert row is not None and row[0] == "heritage_agent_v1", (
            f"连接数据库 {row[0] if row else None!r} 不是授权库 heritage_agent_v1"
        )
    yield comps
    comps.close()


@pytest.fixture
def cleanup(components):
    """定向清理：按 thread_id 删除本测试创建的 artifacts/revisions/plans/
    drafts（artifacts 先删——C14 finalize 联动行与 revisions 同事务关联）。"""
    thread_ids: list[str] = []
    yield thread_ids
    with components.pool.transaction() as cur:
        for tid in thread_ids:
            cur.execute(
                "DELETE FROM artifacts WHERE thread_id = %s", (tid,))
            cur.execute(
                "DELETE FROM plan_revisions WHERE thread_id = %s", (tid,))
            cur.execute("DELETE FROM plans WHERE thread_id = %s", (tid,))
            cur.execute(
                "DELETE FROM planning_drafts WHERE thread_id = %s", (tid,))


_READY_FIELDS = {
    "departure_location": {"value": "西安市", "source": "user_input"},
    "travel_days": {"value": 2, "source": "choice_card"},
    "travel_mode": {"value": "self_driving", "source": "user_input"},
    "companion_count": {"value": 2, "source": "user_input"},
    "budget_range": {"value": "暂不确定", "source": "user_input"},
    "companion_group": {"value": "family", "source": "user_input"},
    "budget_tier": {"value": "standard", "source": "choice_card"},
}


def _candidate_payload(draft_id: str) -> dict:
    """最小候选行程 payload（1 日 1 停靠；仅状态测试载体）。"""
    origin = LocationRef(
        raw_text="北京市", name="北京市", longitude="116.407",
        latitude="39.904", admin_region="北京市",
        precision=LocationPrecision.EXACT, source=LocationSource.PROVIDER,
    )
    stop_location = LocationRef(
        raw_text="安塞腰鼓", name="安塞腰鼓", longitude="109.32",
        latitude="36.86", admin_region="陕西省延安市",
        precision=LocationPrecision.EXACT, source=LocationSource.HERITAGE_DB,
    )
    itinerary = CandidateItinerary(
        itinerary_id=f"itin-{new_thread_id()}",
        draft_id=draft_id, origin=origin,
        days=(ItineraryDay(day_index=1, items=items_from_stops_and_blocks((ItineraryStop(
            heritage_id="heritage-11", location=stop_location,
            preference_priority="manual",
        ),), (), id_seed="candidate-transition-day")),),
        weather=(),
    )
    return candidate_to_payload(itinerary)


class _Seed:
    """一个已就绪候选场景（draft CANDIDATE_READY + plan + candidate）。"""

    def __init__(self, draft_id, thread_id, plan_id, revision_id, actor):
        self.draft_id = draft_id
        self.thread_id = thread_id
        self.plan_id = plan_id
        self.revision_id = revision_id
        self.actor = actor


def _seed_candidate(components, cleanup, *, actor: str | None = None) -> _Seed:
    """创建并推进到 candidate_ready 的完整候选场景。"""
    actor = actor or f"ituser-{new_thread_id()[:8]}"
    thread_id = new_thread_id()
    cleanup.append(thread_id)
    pool = components.pool
    planning = MySqlPlanningDraftStore(pool)
    plan_store = MySqlPlanStore(pool)
    now = utc_now().isoformat()
    # 真实路径到 CANDIDATE_READY 必经 READY 就绪不变量：新版要求五项必填
    # 条件完整，手选项目作为明确偏好来源。
    draft = PlanningDraft(
        draft_id=new_draft_id(), thread_id=thread_id, actor_user_id=actor,
        status=PlanningDraftStatus.READY,
        requirements=PlanningRequirements(_READY_FIELDS),
        manual_preferences=(FavoritePreference(
            heritage_id="heritage-11", name="安塞腰鼓", category="传统音乐",
            region="陕西省延安市", image_ref=None, priority="manual",
            position=0,
        ),),
        favorite_preferences=(),
        version=1, created_at=now, updated_at=now,
    )
    planning.create_or_get(draft, actor)
    # READY → GENERATING → CANDIDATE_READY（runner 同款路径）
    planning.transition_status(
        draft.draft_id, actor,
        expected_status=PlanningDraftStatus.READY,
        target_status=PlanningDraftStatus.GENERATING,
    )
    plan_id = new_plan_id()
    plan_store.create_plan(plan_id, thread_id, actor)
    revision = PlanRevision(
        revision_id=new_revision_id(), plan_id=plan_id, thread_id=thread_id,
        based_on_revision_id=None, payload=_candidate_payload(draft.draft_id),
        status=RevisionStatus.CANDIDATE, created_by_user_id=actor,
        created_at=datetime.now(timezone.utc).isoformat(),
    )
    plan_store.add_revision(revision, actor)
    planning.transition_status(
        draft.draft_id, actor,
        expected_status=PlanningDraftStatus.GENERATING,
        target_status=PlanningDraftStatus.CANDIDATE_READY,
    )
    return _Seed(draft.draft_id, thread_id, plan_id, revision.revision_id, actor)


def _make_coordinator(components) -> MySqlCandidateTransitions:
    pool = components.pool
    return MySqlCandidateTransitions(
        pool, MySqlPlanStore(pool), MySqlPlanningDraftStore(pool),
    )


def _revision_status(components, seed: _Seed) -> str:
    with components.pool.connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT status FROM plan_revisions WHERE revision_id = %s",
                (seed.revision_id,),
            )
            return cur.fetchone()[0]


def _candidate_pointer(components, seed: _Seed):
    with components.pool.connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT candidate_revision_id FROM plans WHERE plan_id = %s",
                (seed.plan_id,),
            )
            return cur.fetchone()[0]


def _committed_pointer(components, seed: _Seed):
    with components.pool.connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT committed_revision_id FROM plans WHERE plan_id = %s",
                (seed.plan_id,),
            )
            return cur.fetchone()[0]


def _draft_status(components, seed: _Seed) -> str:
    with components.pool.connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT status FROM planning_drafts WHERE draft_id = %s",
                (seed.draft_id,),
            )
            return cur.fetchone()[0]


def _inject_planning_failure(planning_store, *, mode: str):
    """把草稿 CAS 替换为注入点（'failure' 抛一次异常；'conflict' 返回
    None 一次），之后放行真实实现——用于验证失败后可重试恢复。"""
    original = planning_store._transition_status_in
    calls = {"n": 0}

    def _injected(cur, draft_id, actor_user_id, *, expected_status,
                  target_status):
        calls["n"] += 1
        if calls["n"] == 1:
            if mode == "failure":
                raise RuntimeError("injected draft store failure")
            return None  # 模拟 CAS 未命中（草稿已被并发改写）
        return original(cur, draft_id, actor_user_id,
                        expected_status=expected_status,
                        target_status=target_status)

    planning_store._transition_status_in = _injected
    return original


class TestAcceptAtomicity:
    def test_accept_reaches_approved_keeps_committed_untouched(
        self, components, cleanup,
    ):
        """接受≠保存：revision APPROVED、草稿 APPROVED、committed 未动。"""
        seed = _seed_candidate(components, cleanup)
        coordinator = _make_coordinator(components)
        revision = coordinator.accept_candidate(
            draft_id=seed.draft_id, actor_user_id=seed.actor,
        )
        assert revision.revision_id == seed.revision_id
        assert _revision_status(components, seed) == "approved"
        assert _draft_status(components, seed) == "approved"
        assert _candidate_pointer(components, seed) == seed.revision_id
        assert _committed_pointer(components, seed) is None

    def test_second_stage_failure_rolls_back_all(self, components, cleanup):
        """accept 第二阶段异常 → 整体回滚：revision/指针/草稿零残留。"""
        seed = _seed_candidate(components, cleanup)
        planning = MySqlPlanningDraftStore(components.pool)
        coordinator = MySqlCandidateTransitions(
            components.pool, MySqlPlanStore(components.pool), planning,
        )
        _inject_planning_failure(planning, mode="failure")
        with pytest.raises(RuntimeError, match="injected"):
            coordinator.accept_candidate(
                draft_id=seed.draft_id, actor_user_id=seed.actor,
            )
        assert _revision_status(components, seed) == "candidate"
        assert _candidate_pointer(components, seed) == seed.revision_id
        assert _draft_status(components, seed) == "candidate_ready"
        # 失败后重试成功（可继续操作）
        coordinator.accept_candidate(
            draft_id=seed.draft_id, actor_user_id=seed.actor,
        )
        assert _revision_status(components, seed) == "approved"
        assert _draft_status(components, seed) == "approved"

    def test_cas_none_conflict_rolls_back_and_retry_succeeds(
        self, components, cleanup,
    ):
        """CAS 未命中 → 409 + 零残留；注入撤销后重试成功（不卡死）。"""
        seed = _seed_candidate(components, cleanup)
        planning = MySqlPlanningDraftStore(components.pool)
        coordinator = MySqlCandidateTransitions(
            components.pool, MySqlPlanStore(components.pool), planning,
        )
        _inject_planning_failure(planning, mode="conflict")
        with pytest.raises(HarnessRuntimeError) as exc_info:
            coordinator.accept_candidate(
                draft_id=seed.draft_id, actor_user_id=seed.actor,
            )
        assert exc_info.value.code is ErrorCode.PLANNING_DRAFT_CONFLICT
        assert _revision_status(components, seed) == "candidate"
        assert _candidate_pointer(components, seed) == seed.revision_id
        assert _draft_status(components, seed) == "candidate_ready"
        # 第二次调用走真实实现 → 整体成功
        coordinator.accept_candidate(
            draft_id=seed.draft_id, actor_user_id=seed.actor,
        )
        assert _revision_status(components, seed) == "approved"
        assert _draft_status(components, seed) == "approved"

    def test_concurrent_accept_exactly_one_wins(self, components, cleanup):
        """双线程并发 accept：恰一成功，另一方 409；终态一致。"""
        seed = _seed_candidate(components, cleanup)
        coordinator = _make_coordinator(components)
        barrier = threading.Barrier(2)
        results: dict[str, object] = {}

        def worker(name: str) -> None:
            barrier.wait()
            try:
                coordinator.accept_candidate(
                    draft_id=seed.draft_id, actor_user_id=seed.actor,
                )
                results[name] = "ok"
            except HarnessRuntimeError as exc:
                results[name] = exc.code

        threads = [
            threading.Thread(target=worker, args=(name,)) for name in ("a", "b")
        ]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=30)
        outcomes = sorted(
            (v if isinstance(v, str) else v.value) for v in results.values()
        )
        assert outcomes == ["PLANNING_DRAFT_CONFLICT", "ok"]
        assert _revision_status(components, seed) == "approved"
        assert _draft_status(components, seed) == "approved"


class TestFinalizeAtomicity:
    def test_finalize_commits_and_clears_candidate_pointer(
        self, components, cleanup,
    ):
        """最终确认：revision COMMITTED + committed 指针落位 +
        candidate 指针清空 + 草稿 CONFIRMED（单事务原子语义）。"""
        seed = _seed_candidate(components, cleanup)
        coordinator = _make_coordinator(components)
        coordinator.accept_candidate(
            draft_id=seed.draft_id, actor_user_id=seed.actor,
        )
        revision = coordinator.finalize_candidate(
            draft_id=seed.draft_id, actor_user_id=seed.actor,
        )
        assert revision.revision_id == seed.revision_id
        assert _revision_status(components, seed) == "committed"
        assert _draft_status(components, seed) == "confirmed"
        assert _candidate_pointer(components, seed) is None
        assert _committed_pointer(components, seed) == seed.revision_id

    def test_second_stage_failure_rolls_back_commit(self, components, cleanup):
        """finalize 第二阶段异常 → 已执行的 commit（revision→COMMITTED +
        committed 指针）一并回滚：零半成功残留。"""
        seed = _seed_candidate(components, cleanup)
        coordinator = _make_coordinator(components)
        coordinator.accept_candidate(
            draft_id=seed.draft_id, actor_user_id=seed.actor,
        )
        planning = MySqlPlanningDraftStore(components.pool)
        failing = MySqlCandidateTransitions(
            components.pool, MySqlPlanStore(components.pool), planning,
        )
        _inject_planning_failure(planning, mode="failure")
        with pytest.raises(RuntimeError, match="injected"):
            failing.finalize_candidate(
                draft_id=seed.draft_id, actor_user_id=seed.actor,
            )
        # commit 随整体回滚：revision 回 APPROVED、committed 指针回空
        assert _revision_status(components, seed) == "approved"
        assert _committed_pointer(components, seed) is None
        assert _candidate_pointer(components, seed) == seed.revision_id
        assert _draft_status(components, seed) == "approved"
        # 撤销注入后（新协调器）重试成功
        _make_coordinator(components).finalize_candidate(
            draft_id=seed.draft_id, actor_user_id=seed.actor,
        )
        assert _revision_status(components, seed) == "committed"
        assert _draft_status(components, seed) == "confirmed"

    def test_concurrent_finalize_exactly_one_wins(self, components, cleanup):
        """双线程并发 finalize：恰一成功，另一方 409（APPROVED 门 +
        FOR UPDATE 串行化）。"""
        seed = _seed_candidate(components, cleanup)
        coordinator = _make_coordinator(components)
        coordinator.accept_candidate(
            draft_id=seed.draft_id, actor_user_id=seed.actor,
        )
        barrier = threading.Barrier(2)
        results: dict[str, object] = {}

        def worker(name: str) -> None:
            barrier.wait()
            try:
                coordinator.finalize_candidate(
                    draft_id=seed.draft_id, actor_user_id=seed.actor,
                )
                results[name] = "ok"
            except HarnessRuntimeError as exc:
                results[name] = exc.code

        threads = [
            threading.Thread(target=worker, args=(name,)) for name in ("a", "b")
        ]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=30)
        outcomes = sorted(
            (v if isinstance(v, str) else v.value) for v in results.values()
        )
        assert outcomes == ["PLANNING_DRAFT_CONFLICT", "ok"]
        assert _revision_status(components, seed) == "committed"
        assert _draft_status(components, seed) == "confirmed"


class TestDiscardAtomicity:
    def test_discard_clears_pointer_and_returns_ready(
        self, components, cleanup,
    ):
        seed = _seed_candidate(components, cleanup)
        coordinator = _make_coordinator(components)
        revision = coordinator.discard_candidate(
            draft_id=seed.draft_id, actor_user_id=seed.actor,
        )
        assert revision.revision_id == seed.revision_id
        assert _revision_status(components, seed) == "discarded"
        assert _candidate_pointer(components, seed) is None
        assert _draft_status(components, seed) == "ready"

    def test_second_stage_failure_rolls_back_all(self, components, cleanup):
        """discard 第二阶段异常 → 回滚：revision 仍 CANDIDATE、指针未清。"""
        seed = _seed_candidate(components, cleanup)
        planning = MySqlPlanningDraftStore(components.pool)
        coordinator = MySqlCandidateTransitions(
            components.pool, MySqlPlanStore(components.pool), planning,
        )
        _inject_planning_failure(planning, mode="failure")
        with pytest.raises(RuntimeError, match="injected"):
            coordinator.discard_candidate(
                draft_id=seed.draft_id, actor_user_id=seed.actor,
            )
        assert _revision_status(components, seed) == "candidate"
        assert _candidate_pointer(components, seed) == seed.revision_id
        assert _draft_status(components, seed) == "candidate_ready"
        # 失败后重试成功（可继续操作）
        coordinator.discard_candidate(
            draft_id=seed.draft_id, actor_user_id=seed.actor,
        )
        assert _revision_status(components, seed) == "discarded"
        assert _draft_status(components, seed) == "ready"


class TestRepeatAndSequenceConflicts:
    def test_repeat_accept_after_success_conflicts(self, components, cleanup):
        seed = _seed_candidate(components, cleanup)
        coordinator = _make_coordinator(components)
        coordinator.accept_candidate(
            draft_id=seed.draft_id, actor_user_id=seed.actor,
        )
        # 已接受后重复 accept：草稿已离开 CANDIDATE_READY → 409
        with pytest.raises(HarnessRuntimeError) as exc_info:
            coordinator.accept_candidate(
                draft_id=seed.draft_id, actor_user_id=seed.actor,
            )
        assert exc_info.value.code is ErrorCode.PLANNING_DRAFT_CONFLICT
        # 已接受（APPROVED）候选可直接废弃（候选期三态）
        coordinator.discard_candidate(
            draft_id=seed.draft_id, actor_user_id=seed.actor,
        )
        assert _revision_status(components, seed) == "discarded"
        assert _draft_status(components, seed) == "ready"

    def test_repeat_finalize_after_success_conflicts(
        self, components, cleanup,
    ):
        seed = _seed_candidate(components, cleanup)
        coordinator = _make_coordinator(components)
        coordinator.accept_candidate(
            draft_id=seed.draft_id, actor_user_id=seed.actor,
        )
        coordinator.finalize_candidate(
            draft_id=seed.draft_id, actor_user_id=seed.actor,
        )
        # 已确认后重复 finalize：草稿已 CONFIRMED（不在 APPROVED 门内）→ 409
        with pytest.raises(HarnessRuntimeError) as exc_info:
            coordinator.finalize_candidate(
                draft_id=seed.draft_id, actor_user_id=seed.actor,
            )
        assert exc_info.value.code is ErrorCode.PLANNING_DRAFT_CONFLICT
        # 已确认行程不可废弃（CONFIRMED 不在候选期三态）
        with pytest.raises(HarnessRuntimeError) as exc_info:
            coordinator.discard_candidate(
                draft_id=seed.draft_id, actor_user_id=seed.actor,
            )
        assert exc_info.value.code is ErrorCode.PLANNING_DRAFT_CONFLICT
        assert _revision_status(components, seed) == "committed"
        assert _draft_status(components, seed) == "confirmed"

    def test_accept_after_discard_conflicts(self, components, cleanup):
        seed = _seed_candidate(components, cleanup)
        coordinator = _make_coordinator(components)
        coordinator.discard_candidate(
            draft_id=seed.draft_id, actor_user_id=seed.actor,
        )
        for action in (coordinator.accept_candidate,
                       coordinator.finalize_candidate):
            with pytest.raises(HarnessRuntimeError) as exc_info:
                action(draft_id=seed.draft_id, actor_user_id=seed.actor)
            assert exc_info.value.code is ErrorCode.PLANNING_DRAFT_CONFLICT
        assert _draft_status(components, seed) == "ready"
        # 废弃后草稿回 READY，可重新生成（不再有活跃 candidate）
        assert _candidate_pointer(components, seed) is None


class TestLegacyConfirmedDataFailClosed:
    """C11-E 遗留形态 fail-closed（T15 集成面；决策 D-1）。"""

    def test_legacy_confirmed_rejects_all_actions_and_keeps_data(
        self, components, cleanup,
    ):
        """遗留形态（CONFIRMED + committed 空 + candidate 指针指向
        APPROVED revision）：三动作全部 409，遗留数据零改写——兼容读由
        API 读取矩阵承载（CONFIRMED 回读 candidate 指针），本层不做
        DML 迁移。"""
        seed = _seed_candidate(components, cleanup)
        pool = components.pool
        # 手工构造 C11-E 遗留形态（C11-E confirm：不 commit、不清指针）
        with pool.transaction() as cur:
            cur.execute(
                "UPDATE planning_drafts SET status = 'confirmed' "
                "WHERE draft_id = %s",
                (seed.draft_id,),
            )
            cur.execute(
                "UPDATE plan_revisions SET status = 'approved' "
                "WHERE revision_id = %s",
                (seed.revision_id,),
            )
        coordinator = _make_coordinator(components)
        for action in (coordinator.accept_candidate,
                       coordinator.finalize_candidate,
                       coordinator.discard_candidate):
            with pytest.raises(HarnessRuntimeError) as exc_info:
                action(draft_id=seed.draft_id, actor_user_id=seed.actor)
            assert exc_info.value.code is ErrorCode.PLANNING_DRAFT_CONFLICT
        # 遗留数据原样保留（零改写）
        assert _draft_status(components, seed) == "confirmed"
        assert _revision_status(components, seed) == "approved"
        assert _candidate_pointer(components, seed) == seed.revision_id
        assert _committed_pointer(components, seed) is None


class TestWeatherAttributionPersisted:
    def test_candidate_payload_round_trip_keeps_attribution(
        self, components, cleanup,
    ):
        """v2 payload 落库往返：停靠 source 与天气归属经 MySQL 不丢失。"""
        seed = _seed_candidate(components, cleanup)
        with components.pool.connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT payload FROM plan_revisions "
                    "WHERE revision_id = %s",
                    (seed.revision_id,),
                )
                stored = cur.fetchone()[0]
        assert isinstance(stored, str)
        assert '"source": "heritage_db"' in stored or \
            '"source":"heritage_db"' in stored
        from Agent.domain.itinerary.travel_planning import candidate_from_payload

        itinerary = candidate_from_payload(json.loads(stored))
        stop = itinerary.days[0].stops[0]
        assert stop.location.source is LocationSource.HERITAGE_DB


# ── B07-C15：出发段交通可达性持久化（R29/R30）────────────────────────────


def _stored_payload(components, revision_id: str) -> dict:
    with components.pool.connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT payload FROM plan_revisions "
                "WHERE revision_id = %s",
                (revision_id,),
            )
            stored = cur.fetchone()[0]
    assert isinstance(stored, str)
    return json.loads(stored)


def _overwrite_payload(components, revision_id: str, payload: dict) -> None:
    with components.pool.transaction() as cur:
        cur.execute(
            "UPDATE plan_revisions SET payload = %s WHERE revision_id = %s",
            (json.dumps(payload, ensure_ascii=False), revision_id),
        )


class TestTransitOptionsPersisted:

    def test_candidate_payload_v3_round_trip_keeps_transit_options(
        self, components, cleanup,
    ):
        """v3 payload 落库往返：可达性事实（含不可达项）经 MySQL 不丢失。"""
        seed = _seed_candidate(components, cleanup)
        with components.pool.connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT payload FROM plan_revisions "
                    "WHERE revision_id = %s",
                    (seed.revision_id,),
                )
                stored = cur.fetchone()[0]
        itinerary = candidate_from_payload(json.loads(stored))
        assert itinerary.transit_options == ()
        # 以 v3 形态（含交通选项）覆写该候选 payload（模拟生成端新形态）。
        enriched = dataclasses_replace(itinerary, transit_options=(
            TransitOption(
                transport_mode="high_speed_rail", reachable=True,
                estimated_minutes=60,
                information_status=InformationStatus.ESTIMATED,
            ),
            TransitOption(
                transport_mode="public_transport", reachable=False,
                information_status=InformationStatus.UNAVAILABLE,
                note="暂无可达公共交通方案",
            ),
        ))
        _overwrite_payload(
            components, seed.revision_id, candidate_to_payload(enriched),
        )
        payload = _stored_payload(components, seed.revision_id)
        assert payload["version"] == 9
        restored = candidate_from_payload(payload)
        assert restored.transit_options == enriched.transit_options
        assert restored.transit_options[1].estimated_minutes is None
        assert restored.transit_options[1].note == "暂无可达公共交通方案"

    def test_current_payload_row_reads_with_empty_transit(
        self, components, cleanup,
    ):
        """当前版本 payload 的数据库往返保留未设置的交通可达性维度。"""
        seed = _seed_candidate(components, cleanup)
        payload = _stored_payload(components, seed.revision_id)
        restored = candidate_from_payload(
            _stored_payload(components, seed.revision_id),
        )
        assert restored.transit_options == ()
        assert restored.days[0].stops[0].location.source is (
            LocationSource.HERITAGE_DB
        )
        assert restored.draft_id == seed.draft_id


# ── B07-C14：finalize 联动渲染 + artifact 落库（R4/R6/R8/R18）────────────


class _FailingRenderer:
    """渲染失败替身：finalize 渲染步骤注入确定性异常（补偿路径验证）。"""

    def render(self, revision):
        raise RuntimeError("渲染失败（测试注入）")


def _artifact_rows(components, revision_id: str, fmt: str = "html"):
    """该 revision+format 的 artifact 行（只读快照）。"""
    with components.pool.connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT artifact_id, status, content, metadata FROM artifacts "
                "WHERE revision_id = %s AND format = %s",
                (revision_id, fmt),
            )
            return cur.fetchall()


def _insert_placeholder_artifact(components, seed: _Seed) -> str:
    """预置 REQUESTED 无正文占位行（模拟 finalize 前外部 artifact 请求）。"""
    artifact_id = str(uuid.uuid4())
    now = utc_now().isoformat()
    with components.pool.transaction() as cur:
        cur.execute(
            "INSERT INTO artifacts (artifact_id, revision_id, plan_id, "
            "thread_id, owner_user_id, format, status, request_parameters, "
            "metadata, error_summary, created_at, updated_at, content) "
            "VALUES (%s, %s, %s, %s, %s, 'html', 'requested', '{}', NULL, "
            "NULL, %s, %s, NULL)",
            (artifact_id, seed.revision_id, seed.plan_id, seed.thread_id,
             seed.actor, now, now),
        )
    return artifact_id


class TestFinalizeReportLinkage:
    """finalize 联动渲染/artifact 落库（B07-C14 批次文档 §4 反例）。

    MySQL 侧语义：渲染在 commit 同事务内、artifact 落库走
    ``_record_finalized_artifact``（D-9 三分支 + 撞键 locking-read 裁决）；
    失败由事务边界整体回滚。
    """

    def test_r4_render_failure_rolls_back_commit_and_artifact(
        self, components, cleanup,
    ):
        """渲染失败 → commit（COMMITTED + 指针）与 artifact 全回滚，
        零半成功残留；异常归一 503 capability=report；重试可恢复。"""
        seed = _seed_candidate(components, cleanup)
        coordinator = MySqlCandidateTransitions(
            components.pool, MySqlPlanStore(components.pool),
            MySqlPlanningDraftStore(components.pool),
            report_renderer=_FailingRenderer(),
        )
        coordinator.accept_candidate(
            draft_id=seed.draft_id, actor_user_id=seed.actor,
        )
        with pytest.raises(HarnessRuntimeError) as exc_info:
            coordinator.finalize_candidate(
                draft_id=seed.draft_id, actor_user_id=seed.actor,
            )
        assert exc_info.value.code is ErrorCode.PLANNING_CAPABILITY_UNAVAILABLE
        # commit 一并回滚 + artifact 零行
        assert _revision_status(components, seed) == "approved"
        assert _committed_pointer(components, seed) is None
        assert _candidate_pointer(components, seed) == seed.revision_id
        assert _draft_status(components, seed) == "approved"
        assert _artifact_rows(components, seed.revision_id) == ()
        # 重试（真实渲染器）成功
        _make_coordinator(components).finalize_candidate(
            draft_id=seed.draft_id, actor_user_id=seed.actor,
        )
        assert _revision_status(components, seed) == "committed"
        assert len(_artifact_rows(components, seed.revision_id)) == 1

    def test_r6_placeholder_row_upgrades_in_transaction(
        self, components, cleanup,
    ):
        """占位 artifact 行（REQUESTED 无正文）→ finalize 同事务升级
        ready + 正文落库（D-9 升级分支：行 id 不变、不新建行）。"""
        seed = _seed_candidate(components, cleanup)
        coordinator = _make_coordinator(components)
        coordinator.accept_candidate(
            draft_id=seed.draft_id, actor_user_id=seed.actor,
        )
        placeholder_id = _insert_placeholder_artifact(components, seed)
        coordinator.finalize_candidate(
            draft_id=seed.draft_id, actor_user_id=seed.actor,
        )
        rows = _artifact_rows(components, seed.revision_id)
        assert len(rows) == 1
        artifact_id, status, content, _metadata = rows[0]
        assert artifact_id == placeholder_id  # 升级而非新建
        assert status == "ready"
        assert content

    def test_r8_concurrent_artifact_request_and_finalize_converge(
        self, components, cleanup,
    ):
        """并发 artifact 请求（POST /artifacts 同键写路径）与 finalize
        竞态：finalize 不裸 IntegrityError；终态恰一行 ready + 正文。"""
        seed = _seed_candidate(components, cleanup)
        coordinator = _make_coordinator(components)
        coordinator.accept_candidate(
            draft_id=seed.draft_id, actor_user_id=seed.actor,
        )
        revision = MySqlPlanStore(components.pool).get_revision(
            seed.revision_id, seed.actor,
        )
        barrier = threading.Barrier(2)
        results: dict[str, object] = {}

        def _request() -> None:
            barrier.wait()
            try:
                components.artifact_store.request(revision, "html", seed.actor)
                results["request"] = "ok"
            except HarnessRuntimeError as exc:
                results["request"] = exc.code

        def _finalize() -> None:
            barrier.wait()
            try:
                coordinator.finalize_candidate(
                    draft_id=seed.draft_id, actor_user_id=seed.actor,
                )
                results["finalize"] = "ok"
            except HarnessRuntimeError as exc:
                results["finalize"] = exc.code

        threads = [
            threading.Thread(target=_request),
            threading.Thread(target=_finalize),
        ]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=30)
        # finalize 必须成功（撞键捕获后 locking-read 裁决，禁止兜底 500）
        assert results["finalize"] == "ok", results
        # 终态收敛：恰一行、ready、正文非空
        rows = _artifact_rows(components, seed.revision_id)
        assert len(rows) == 1
        assert rows[0][1] == "ready" and rows[0][2]
        assert _draft_status(components, seed) == "confirmed"

    def test_r18_finalize_full_chain_persists_report(
        self, components, cleanup,
    ):
        """真实库 finalize 全链路：COMMITTED + committed_at + 指针 +
        artifact 正文非空 + metadata 渲染凭据 + 草稿 CONFIRMED。"""
        seed = _seed_candidate(components, cleanup)
        coordinator = _make_coordinator(components)
        coordinator.accept_candidate(
            draft_id=seed.draft_id, actor_user_id=seed.actor,
        )
        committed = coordinator.finalize_candidate(
            draft_id=seed.draft_id, actor_user_id=seed.actor,
        )
        assert committed.revision_id == seed.revision_id
        assert committed.status is RevisionStatus.COMMITTED
        assert committed.committed_at
        assert _revision_status(components, seed) == "committed"
        assert _committed_pointer(components, seed) == seed.revision_id
        assert _candidate_pointer(components, seed) is None
        assert _draft_status(components, seed) == "confirmed"
        rows = _artifact_rows(components, seed.revision_id)
        assert len(rows) == 1
        _artifact_id, status, content, metadata = rows[0]
        assert status == "ready" and content
        # 渲染凭据（版本追溯）：metadata 记录 renderer 与模板版本
        assert json.loads(metadata) == {
            "renderer": "html_report_renderer",
            "template_version": "c14-base",
        }
