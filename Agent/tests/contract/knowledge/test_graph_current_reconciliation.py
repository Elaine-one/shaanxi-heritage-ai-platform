"""Current-link repair is previewed, ownership bounded and transactional."""
import asyncio
from types import SimpleNamespace

import pytest

from Agent.infrastructure.knowledge_graph.sync_service import HeritageGraphSynchronizer, GraphSyncSummary
from Agent.scripts import sync_heritage_graph as command


class _Result(list):
    def consume(self): pass
    def single(self):
        return self[0] if self else None


class _Driver:
    def __init__(self, responses):
        self.responses, self.calls = list(responses), []
        self.closed = self.committed = self.rolled_back = False

    def session(self): return self
    def __enter__(self): return self
    def __exit__(self, *args): pass
    def close(self): self.closed = True
    def run(self, query, **params):
        self.calls.append((query, params))
        return _Result(self.responses.pop(0) if self.responses else [])
    def execute_write(self, work):
        try:
            result = work(self)
            self.committed = True
            return result
        except Exception:
            self.rolled_back = True
            raise


def _change(relation="HAS_LEVEL"):
    return {"relation": relation, "relation_id": "edge-1", "heritage_id": 1,
            "obsolete": "省级", "expected": "国家级", "properties": {}}


def test_preview_does_not_mutate_and_excludes_manual_or_history():
    driver = _Driver([[], [_change()], []])
    changes = HeritageGraphSynchronizer(driver).obsolete_current_relations([
        {"id": 1, "category": "传统音乐", "level": "国家级", "batch": "第一批"}])
    assert len(changes) == 1 and changes[0]["relation"] == "HAS_LEVEL"
    assert all("DELETE" not in query for query, _ in driver.calls)
    for query, params in driver.calls:
        assert "coalesce(r.managed_by, 'heritage_import') = 'heritage_import'" in query
        assert ("all(key IN keys(r) WHERE key IN "
                "['updated_at', 'managed_by', 'source', 'certainty'])") in query
        assert "properties(r) AS properties" in query  # 可恢复关系属性留在预览中。
        assert params["projects"][0]["id"] == 1


def test_apply_rechecks_preview_and_uses_one_write_transaction():
    driver = _Driver([[{"removed": 1}]])
    assert HeritageGraphSynchronizer(driver).remove_obsolete_current_relations([_change()]) == 1
    assert driver.committed and not driver.rolled_back
    query, params = driver.calls[0]
    assert "elementId(r) = change.relation_id" in query and "h.level = change.expected" in query
    assert "target.name = change.obsolete" in query
    assert "all(key IN keys(r)" in query and params["changes"] == [_change()]


def test_race_aborts_instead_of_reporting_partial_success():
    driver = _Driver([[{"removed": 1}], [{"removed": 0}]])
    with pytest.raises(ValueError, match="重新预览"):
        HeritageGraphSynchronizer(driver).remove_obsolete_current_relations([
            _change("BELONGS_TO"), _change("HAS_LEVEL")])
    assert driver.rolled_back and not driver.committed


def test_unknown_relation_is_rejected_before_io():
    driver = _Driver([])
    with pytest.raises(ValueError, match="类型"):
        HeritageGraphSynchronizer(driver).remove_obsolete_current_relations([_change("LOCATED_AT")])
    assert not driver.calls


def _install(monkeypatch):
    driver = _Driver([])
    monkeypatch.setattr(command, "load_local_dev_environment", lambda **kwargs: {})

    monkeypatch.setattr(command, "create_local_neo4j_driver", lambda env: driver)
    return driver


def test_log_failure_blocks_relation_deletion(monkeypatch, tmp_path):
    driver = _install(monkeypatch)
    monkeypatch.setattr(
        command, "load_local_dev_environment",
        lambda **kwargs: {"NEO4J_URI": "bolt://isolated:7687"},
    )
    class Sync:
        def __init__(self, driver): pass
        def obsolete_current_relations(self, rows): return [_change()]
        def remove_obsolete_current_relations(self, changes): pytest.fail("缺少预览记录时不应清理")
    monkeypatch.setattr(command, "HeritageGraphSynchronizer", Sync)
    monkeypatch.setattr(command, "record_ops_run", lambda *args, **kwargs: None)
    with pytest.raises(ValueError, match="保存"):
        asyncio.run(command._run(
            True, False, tmp_path, reconcile_current=True, audit_rows=({"id": 1},),
            confirm_target="bolt://isolated:7687",
        ))
    assert driver.closed


def test_reconcile_current_apply_requires_confirmed_target(monkeypatch, tmp_path):
    driver = _install(monkeypatch)
    class Sync:
        def __init__(self, driver): pass
        def obsolete_current_relations(self, rows): return [_change()]
        def remove_obsolete_current_relations(self, changes):
            pytest.fail("未确认目标时不应清理")
    monkeypatch.setattr(command, "HeritageGraphSynchronizer", Sync)
    monkeypatch.setattr(command, "record_ops_run", lambda *args, **kwargs: {})
    with pytest.raises(ValueError, match="confirm-target"):
        asyncio.run(command._run(True, False, tmp_path, reconcile_current=True, audit_rows=({"id": 1},)))
    assert driver.closed


def test_failed_projection_does_not_report_published(monkeypatch, tmp_path):
    driver = _install(monkeypatch)
    monkeypatch.setattr(command, "read_catalog", lambda _: {"projects": [], "news": [], "digest": "test"})
    monkeypatch.setattr(command, "publish_graph", lambda *a, **k: (_ for _ in ()).throw(ValueError("事务失败")))
    with pytest.raises(ValueError, match="事务失败"):
        command._publish_catalog({"NEO4J_URI": "bolt://test"}, True, False, tmp_path, "bolt://test")
    assert driver.closed


def test_stale_catalog_rolls_back_before_switching_release(monkeypatch):
    from Agent.infrastructure.knowledge_graph import catalog_graph
    from Agent.knowledge.ingestion import catalog_snapshot

    driver = _Driver([[], [], [{"digest": "earlier"}], [], [], []])
    monkeypatch.setattr(catalog_snapshot, "read_catalog", lambda _: {"digest": "new"})
    with pytest.raises(ValueError, match="目录已变更"):
        catalog_graph.publish_graph(
            driver, {"digest": "old"}, catalog_graph.Projection({}, {}), catalog_path="test",
        )
    assert driver.rolled_back and not driver.committed
    assert any("DETACH DELETE" in query for query, _ in driver.calls)
    assert not any("SET m.digest" in query for query, _ in driver.calls)


def test_teacher_reference_does_not_erase_existing_biography():
    driver = _Driver([])
    # 确认批量导入入口实际使用 name-only MERGE，而非带空值的通用节点写入。
    result = HeritageGraphSynchronizer(driver).upsert_inheritor_people({1: [{"name": "合成学生", "teacher": "合成老师"}]})
    assert result["failed_operations"] == 0
    query, params = next((q, p) for q, p in driver.calls if "ON CREATE" in q)
    assert "MERGE (n:Inheritor" in query and "n.bio" not in query and "n.level" not in query
    assert params == {"name": "合成老师"}
