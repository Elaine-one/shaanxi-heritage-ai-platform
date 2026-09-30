"""C50 发布/一次保存的 MySQL 原子性；仅随机合成行，复用精准清理。"""
import json
from dataclasses import replace
from concurrent.futures import ThreadPoolExecutor

import pytest

from Agent.core.contracts import RevisionStatus
from Agent.domain.itinerary.travel_planning import ItineraryNarration, candidate_to_payload
from Agent.runtime import HarnessRuntimeError
from Agent.tests.contract.test_return_planning import base
from Agent.tests.integration.test_candidate_transitions import (
    components, cleanup, requires_mysql, _seed_candidate, _make_coordinator,
)

pytestmark = [requires_mysql]


def prepared_work(components, cleanup):
    seed = _seed_candidate(components, cleanup)
    with components.pool.transaction() as cur:
        cur.execute("UPDATE plan_revisions SET payload=%s WHERE revision_id=%s",
            (json.dumps(candidate_to_payload(replace(base(), draft_id=seed.draft_id)), ensure_ascii=False), seed.revision_id))
    coordinator = _make_coordinator(components)
    draft = coordinator._planning_store.get(seed.draft_id, seed.actor)
    return seed, coordinator, draft


def publish(seed, coordinator, draft):
    return coordinator.publish_report(draft_id=seed.draft_id, actor_user_id=seed.actor,
        expected_version=draft.version, expected_revision_id=seed.revision_id,
        narration=ItineraryNarration(overview="合成攻略"))


def test_mysql_publish_and_save_are_version_bound_single_final_action(components, cleanup):
    seed, coordinator, draft = prepared_work(components, cleanup)
    prepared = publish(seed, coordinator, draft)
    current = coordinator._planning_store.get(seed.draft_id, seed.actor)
    assert current.version == draft.version + 1
    assert coordinator._plan_store.get_plan(seed.plan_id, seed.actor).committed_revision_id is None
    saved = coordinator.save_report(draft_id=seed.draft_id, actor_user_id=seed.actor,
        expected_version=current.version, expected_revision_id=prepared.revision_id)
    assert saved.status is RevisionStatus.COMMITTED
    assert coordinator._planning_store.get(seed.draft_id, seed.actor).status.value == "confirmed"
    with components.pool.transaction() as cur:
        cur.execute("SELECT COUNT(*) FROM artifacts WHERE thread_id=%s", (seed.thread_id,))
        assert cur.fetchone()[0] == 1


def test_mysql_publication_insert_failure_rolls_back_old_pointer(components, cleanup, monkeypatch):
    seed, coordinator, draft = prepared_work(components, cleanup)
    original_plan = coordinator._plan_store.get_plan(seed.plan_id, seed.actor)
    def fail(*args, **kwargs):
        raise RuntimeError("injected insert failure")
    monkeypatch.setattr(coordinator._plan_store, "_add_revision_in", fail)
    with pytest.raises(RuntimeError):
        publish(seed, coordinator, draft)
    restored = coordinator._plan_store.get_plan(seed.plan_id, seed.actor)
    assert restored.plan_id == original_plan.plan_id
    assert restored.candidate_revision_id == original_plan.candidate_revision_id
    assert restored.committed_revision_id == original_plan.committed_revision_id
    assert coordinator._plan_store.get_revision(seed.revision_id, seed.actor).status is RevisionStatus.CANDIDATE
    assert coordinator._planning_store.get(seed.draft_id, seed.actor).version == draft.version


def test_mysql_save_final_cas_failure_rolls_back_commit_and_artifact(components, cleanup, monkeypatch):
    seed, coordinator, draft = prepared_work(components, cleanup)
    prepared = publish(seed, coordinator, draft)
    current = coordinator._planning_store.get(seed.draft_id, seed.actor)
    def fail(*args, **kwargs):
        raise RuntimeError("injected final CAS failure")
    monkeypatch.setattr(coordinator, "_cas_draft", fail)
    with pytest.raises(RuntimeError):
        coordinator.save_report(draft_id=seed.draft_id, actor_user_id=seed.actor,
            expected_version=current.version, expected_revision_id=prepared.revision_id)
    assert coordinator._plan_store.get_revision(prepared.revision_id, seed.actor).status is RevisionStatus.CANDIDATE
    assert coordinator._plan_store.get_plan(seed.plan_id, seed.actor).committed_revision_id is None
    assert coordinator._planning_store.get(seed.draft_id, seed.actor).version == current.version
    with components.pool.transaction() as cur:
        cur.execute("SELECT COUNT(*) FROM artifacts WHERE thread_id=%s", (seed.thread_id,))
        assert cur.fetchone()[0] == 0


def test_mysql_parallel_save_has_exactly_one_success(components, cleanup):
    seed, coordinator, draft = prepared_work(components, cleanup)
    prepared = publish(seed, coordinator, draft)
    current = coordinator._planning_store.get(seed.draft_id, seed.actor)
    def save():
        try:
            coordinator.save_report(draft_id=seed.draft_id, actor_user_id=seed.actor,
                expected_version=current.version, expected_revision_id=prepared.revision_id)
            return "saved"
        except HarnessRuntimeError:
            return "conflict"
    with ThreadPoolExecutor(max_workers=2) as executor:
        results = list(executor.map(lambda _: save(), range(2)))
    assert sorted(results) == ["conflict", "saved"]
