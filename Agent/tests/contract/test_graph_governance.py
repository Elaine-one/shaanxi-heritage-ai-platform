# -*- coding: utf-8 -*-
"""图谱治理契约（第六阶段）：起源停推、来源确定性、约束、下架/孤儿对账。

覆盖不变量（全部基于 fake driver，不触碰真实 Neo4j）：

1. **文本词面不再产生 ORIGINATED_IN**：sync 只写 ``MENTIONS_DYNASTY``
   （certainty='mention_only'）；ORIGINATED_IN 只能来自显式审核记录
   （heritage_id/dynasty/source/verified_at/certainty='verified'）；
2. **来源与确定性**：导入写入的节点/关系统一携带
   source/managed_by/certainty；继承/师承 = unverified_source_text；
3. **约束/索引幂等 DDL**：IF NOT EXISTS、失败安全、SHOW 对账只读；
4. **下架生命周期**：sync 恢复在架、对账标记 delisted 并只清导入派生关系；
   读取默认排除 delisted；
5. **孤儿清理**：只删无关系且导入管理的派生节点，Heritage 永不在候选之列；
6. **NEAR 对账**：只针对导入管理的边、精确端点删除（nearby 工具用
   Haversine 现算，不消费 NEAR）；
7. **幂等与 CLI 目标保护**：连续 sync 计划一致；清理类 --apply 必须逐字
   复述 NEO4J_URI。
"""

from __future__ import annotations

import asyncio
import json

import pytest

from Agent.scripts import sync_heritage_graph as command
from Agent.infrastructure.knowledge_graph.near_relations import plan_prune
from Agent.infrastructure.knowledge_graph.neo4j_reader import Neo4jHeritageGraphReader
from Agent.infrastructure.knowledge_graph.schema_constraints import (
    SCHEMA_OBJECTS,
    ensure_schema,
    preview_schema,
    statement_for,
)
from Agent.infrastructure.knowledge_graph.sync_service import (
    AUDIT_SOURCE,
    MANAGED_BY,
    GraphSyncSummary,
    HeritageGraphSynchronizer,
    ORPHAN_NODE_POLICIES,
)


# ---------------------------------------------------------------------------
# fake driver（写入型：session.run 顺序消费 responses；execute_write 事务语义）
# ---------------------------------------------------------------------------
class _Result:
    def __init__(self, rows):
        self._rows = list(rows)

    def single(self):
        return self._rows[0] if self._rows else None

    def consume(self):
        return None

    def __iter__(self):
        return iter(self._rows)


class _Session:
    def __init__(self, driver):
        self._driver = driver

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        return False

    def run(self, query, **params):
        self._driver.calls.append((query, params))
        queued = self._driver.responses.pop(0) if self._driver.responses else []
        if isinstance(queued, Exception):
            raise queued
        return _Result(queued)

    def execute_write(self, work):
        try:
            result = work(self)
            self._driver.committed = True
            return result
        except Exception:
            self._driver.rolled_back = True
            raise


class _Driver:
    def __init__(self, responses=None):
        self.calls: list[tuple[str, dict]] = []
        self.responses = list(responses or [])
        self.committed = False
        self.rolled_back = False
        self.closed = False

    def session(self):
        return _Session(self)

    def close(self):
        self.closed = True

    @property
    def queries(self):
        return [query for query, _ in self.calls]


# 读取型 fake（Neo4jHeritageGraphReader 的 session(default_access_mode=...) 形态）
class _ReadSession:
    def __init__(self, driver):
        self._driver = driver

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        return False

    def execute_read(self, callback):
        return callback(self)

    def run(self, query, **params):
        self._driver.calls.append((query, params))
        return iter(self._driver.responses.pop(0) if self._driver.responses else [])


class _ReadDriver:
    def __init__(self, responses=None):
        self.calls: list[tuple[str, dict]] = []
        self.responses = list(responses or [])

    def session(self, *, default_access_mode):
        self.access_mode = default_access_mode
        return _ReadSession(self)

    def close(self):
        pass


def _reader(driver) -> Neo4jHeritageGraphReader:
    return Neo4jHeritageGraphReader(
        uri="bolt://graph", username="reader", password="secret",
        driver_factory=lambda *args, **kwargs: driver,
    )


def _gov_row(row_id=4, **overrides):
    row = {
        "id": row_id, "name": "项目甲", "pinyin_name": "Xiangmu Jia", "level": "国家级",
        "category": "传统音乐", "region": "延安市", "batch": "第一批",
        "description": "合成描述", "history": "唐代起源，明清时期盛行",
        "features": "特征", "value": "价值", "status": "存续",
        "protection_measures": "保护", "inheritors": "刘延河(1960—,男,国家级代表性传承人,师从张师傅)",
        "related_works": "作品", "latitude": 34.3416, "longitude": 108.9398,
        "main_image_url": "", "gallery_image_urls": "[]",
    }
    row.update(overrides)
    return row


def _verified_origin(row_id=4, dynasty="唐", **overrides):
    record = {"heritage_id": row_id, "dynasty": dynasty, "source": "registry#12",
              "verified_at": "2026-12-20T00:00:00+00:00", "certainty": "verified"}
    record.update(overrides)
    return record


# ---------------------------------------------------------------------------
# 1. 文本词面不再产生 ORIGINATED_IN
# ---------------------------------------------------------------------------
class TestTextMentionsNeverBecomeOrigins:
    def test_sync_writes_mentions_instead_of_origins(self):
        driver = _Driver()
        summary = HeritageGraphSynchronizer(driver).sync([_gov_row()])
        assert summary.originated_in_relations == 0
        assert summary.mentions_relations == 3  # 唐代 + 明清 → {唐, 明, 清}
        assert not any("ORIGINATED_IN" in query for query in driver.queries)
        mention = next(query for query in driver.queries if "MENTIONS_DYNASTY" in query)
        assert "mention_only" in mention and "MERGE (a)-[r:MENTIONS_DYNASTY]->(b)" in mention

    def test_mention_parameters_stay_endpoints_only(self):
        driver = _Driver()
        HeritageGraphSynchronizer(driver).sync([_gov_row()])
        query, params = next(call for call in driver.calls if "MENTIONS_DYNASTY" in call[0])
        assert params["from_value"] == 4 and params["to_value"] == "唐"

    def test_match_dynasties_remains_pure_text_extractor(self):
        from Agent.infrastructure.knowledge_graph.sync_service import match_dynasties
        assert match_dynasties("该技艺兴于唐宋时期") == {"唐", "宋"}


# ---------------------------------------------------------------------------
# 2. 来源与确定性
# ---------------------------------------------------------------------------
class TestAuditProvenance:
    def test_every_merge_write_carries_provenance(self):
        driver = _Driver()
        summary = HeritageGraphSynchronizer(driver).sync([_gov_row()])
        assert summary.heritage_nodes_written == 1
        assert driver.queries, "同步必须产生写入"
        for query in driver.queries:
            assert "MERGE" in query
            assert (f"source = '{AUDIT_SOURCE}'" in query
                    or f"source = coalesce(" in query), query
            assert ("managed_by = coalesce(" in query
                    or f"managed_by = '{MANAGED_BY}'" in query), query
            assert "certainty" in query, query

    def test_heritage_upsert_restores_delisted_flag(self):
        driver = _Driver()
        HeritageGraphSynchronizer(driver).sync([_gov_row()])
        heritage_query = next(query for query in driver.queries
                              if query.startswith("MERGE (h:Heritage"))
        assert "h.delisted = false, h.delisted_at = null" in heritage_query

    def test_inheritor_and_teacher_edges_are_unverified_source_text(self):
        driver = _Driver()
        HeritageGraphSynchronizer(driver).sync([_gov_row()])
        for token in ("HAS_INHERITOR", "STUDIED_UNDER"):
            edge = next(query for query in driver.queries if token in query)
            assert ("certainty = 'unverified_source_text'" in edge
                    or "certainty = coalesce(" in edge)

    def test_near_edges_are_derived(self):
        driver = _Driver()
        HeritageGraphSynchronizer(driver).sync([_gov_row(), _gov_row(5, latitude=34.44)])
        near = next(query for query in driver.queries if "NEAR" in query)
        assert "certainty = 'derived'" in near
        assert "distance_km = $distance_km" in near

    def test_summary_accepts_legacy_positional_construction(self):
        summary = GraphSyncSummary(1, 1, (), 0, 0, 0, 0, 0, 0, 0, 0,
                                   failed_operations=("x",))
        assert summary.failed_operations == ("x",) and summary.mentions_relations == 0


# ---------------------------------------------------------------------------
# 3. 审核起源记录（ORIGINATED_IN 唯一入口）
# ---------------------------------------------------------------------------
class TestVerifiedOriginRecords:
    def test_verified_record_writes_origin_with_audit_attributes(self):
        driver = _Driver([[], [{"relation_id": "edge-1"}]])
        result = HeritageGraphSynchronizer(driver).sync_verified_dynasties([_verified_origin()])
        assert result == {"dynasty_nodes": 1, "originated_in_relations": 1,
                          "failed_operations": 0}
        query, params = next(call for call in driver.calls if "ORIGINATED_IN" in call[0])
        assert "certainty = 'verified'" in query
        assert "r.verified_at = $verified_at" in query
        assert "r.source = $origin_source" in query
        assert params["origin_source"] == "registry#12"
        assert params["verified_at"] == "2026-12-20T00:00:00+00:00"
        assert params["heritage_id"] == 4 and params["dynasty"] == "唐"

    def test_bare_name_lists_are_rejected(self):
        with pytest.raises(ValueError, match="审核记录"):
            HeritageGraphSynchronizer(_Driver()).sync_verified_dynasties({4: ["唐"]})

    def test_grouped_registry_shape_is_accepted(self):
        driver = _Driver([[], [{"relation_id": "e1"}]])
        result = HeritageGraphSynchronizer(driver).sync_verified_dynasties({4: [_verified_origin()]})
        assert result["originated_in_relations"] == 1

    def test_unverified_certainty_is_rejected(self):
        with pytest.raises(ValueError, match="verified"):
            HeritageGraphSynchronizer(_Driver()).sync_verified_dynasties(
                [_verified_origin(certainty="mention_only")])

    def test_missing_source_or_review_time_is_rejected(self):
        for field in ("source", "verified_at"):
            record = _verified_origin()
            record.pop(field)
            with pytest.raises(ValueError, match="审核记录"):
                HeritageGraphSynchronizer(_Driver()).sync_verified_dynasties([record])

    def test_unknown_dynasty_is_rejected(self):
        with pytest.raises(ValueError, match="未知朝代"):
            HeritageGraphSynchronizer(_Driver()).sync_verified_dynasties(
                [_verified_origin(dynasty="伪造朝代")])

    def test_missing_endpoint_is_reported_not_silent(self):
        driver = _Driver([[], []])  # Dynasty MERGE 成功；关系 MATCH 未命中 → 无返回行
        result = HeritageGraphSynchronizer(driver).sync_verified_dynasties([_verified_origin()])
        assert result["originated_in_relations"] == 0
        assert result["failed_operations"] == 1


# ---------------------------------------------------------------------------
# 4. reconcile-origins：只清无审核来源的导入关系
# ---------------------------------------------------------------------------
class TestOriginReconciliation:
    def test_preview_selects_only_unverified_import_owned(self):
        driver = _Driver([[{"relation_id": "e1", "heritage_id": 4, "heritage_name": "旧",
                            "dynasty": "唐", "properties": {}}]])
        changes = HeritageGraphSynchronizer(driver).obsolete_origin_relations()
        assert len(changes) == 1 and changes[0]["relation"] == "ORIGINATED_IN"
        query = driver.calls[0][0]
        assert "DELETE" not in query
        assert "coalesce(r.managed_by, 'heritage_import') = 'heritage_import'" in query
        assert "coalesce(r.certainty, '') <> 'verified'" in query
        assert ("all(key IN keys(r) WHERE key IN "
                "['updated_at', 'managed_by', 'source', 'certainty'])") in query

    def test_apply_rechecks_in_one_transaction(self):
        driver = _Driver([[{"removed": 1}]])
        change = {"relation": "ORIGINATED_IN", "relation_id": "e1", "heritage_id": 4,
                  "dynasty": "唐", "properties": {}}
        assert HeritageGraphSynchronizer(driver).remove_obsolete_origin_relations([change]) == 1
        assert driver.committed and not driver.rolled_back
        query, params = driver.calls[0]
        assert "elementId(r) = change.relation_id" in query
        assert "Dynasty {name: change.dynasty}" in query
        assert "coalesce(r.certainty, '') <> 'verified'" in query
        assert params["changes"] == [change]

    def test_apply_aborts_on_race_instead_of_partial_success(self):
        driver = _Driver([[{"removed": 1}], [{"removed": 0}]])
        change = {"relation": "ORIGINATED_IN", "relation_id": "e1", "heritage_id": 4,
                  "dynasty": "唐", "properties": {}}
        with pytest.raises(ValueError, match="重新预览"):
            HeritageGraphSynchronizer(driver).remove_obsolete_origin_relations([change, change])
        assert driver.rolled_back

    def test_apply_rejects_foreign_relation_types(self):
        with pytest.raises(ValueError, match="类型"):
            HeritageGraphSynchronizer(_Driver()).remove_obsolete_origin_relations(
                [{"relation": "BELONGS_TO", "relation_id": "e1", "heritage_id": 4,
                  "dynasty": "唐", "properties": {}}])


# ---------------------------------------------------------------------------
# 5. 下架生命周期
# ---------------------------------------------------------------------------
class TestDelistedLifecycle:
    def test_preview_lists_only_absent_and_active_nodes(self):
        driver = _Driver([[{"heritage_id": 7, "name": "旧项目"}]])
        changes = HeritageGraphSynchronizer(driver).delisted_heritage_nodes(
            [{"id": 1}, {"id": 2}])
        query, params = driver.calls[0]
        assert "DELETE" not in query
        assert "NOT h.id IN $ids" in query
        assert "coalesce(h.delisted, false) = false" in query
        assert params["ids"] == [1, 2]
        assert changes == [{"heritage_id": 7, "name": "旧项目"}]

    def test_mark_delisted_rechecks_and_cleans_only_imported_derived_relations(self):
        driver = _Driver([[{"removed": 3}]])
        result = HeritageGraphSynchronizer(driver).mark_delisted_heritage_nodes([7], [1, 2])
        assert result == {"delisted": [7], "removed_relations": 3}
        assert driver.committed and not driver.rolled_back
        query, params = driver.calls[0]
        assert "SET h.delisted = true, h.delisted_at = datetime()" in query
        # 真实 Neo4j 要求 SET 与 MATCH 之间有 WITH（真库验证曾因此报 SyntaxError）。
        assert query.index("WITH h, hid") > query.index("SET h.delisted = true")
        assert query.index("WITH h, hid") < query.index("OPTIONAL MATCH")
        assert "NOT h.id IN $current_ids" in query
        assert "type(r) IN $derived_types" in query
        assert "coalesce(r.managed_by, 'heritage_import') = 'heritage_import'" in query
        assert "coalesce(r.certainty, '') <> 'verified'" in query
        assert "DELETE r" in query and "DETACH" not in query
        for relation in ("NEAR", "MENTIONS_DYNASTY", "HAS_INHERITOR", "ORIGINATED_IN"):
            assert relation in params["derived_types"]
        assert "PART_OF" not in params["derived_types"]
        assert "distance_km" in params["allowed_keys"]
        assert params["current_ids"] == [1, 2]

    def test_empty_selection_is_a_noop(self):
        driver = _Driver()
        result = HeritageGraphSynchronizer(driver).mark_delisted_heritage_nodes([], [1])
        assert result == {"delisted": [], "removed_relations": 0}
        assert not driver.calls


# ---------------------------------------------------------------------------
# 6. 孤儿派生节点清理
# ---------------------------------------------------------------------------
class TestOrphanCleanup:
    def test_preview_covers_all_derived_labels_and_never_deletes(self):
        driver = _Driver([[] for _ in ORPHAN_NODE_POLICIES])
        assert HeritageGraphSynchronizer(driver).orphan_derived_nodes() == []
        assert len(driver.queries) == len(ORPHAN_NODE_POLICIES)
        for label, query in zip(ORPHAN_NODE_POLICIES, driver.queries):
            assert f"MATCH (n:{label})" in query
            assert "NOT (n)--()" in query
            assert "DELETE" not in query
        assert not any("Heritage" in query for query in driver.queries)

    def test_preview_parametrizes_allowed_keys_per_label(self):
        driver = _Driver([[{"name": "殷", "properties": {}}]] + [[] for _ in range(6)])
        changes = HeritageGraphSynchronizer(driver).orphan_derived_nodes()
        assert changes == [{"label": "Dynasty", "name": "殷", "properties": {}}]
        by_label = {}
        for query, params in driver.calls:
            for label in ORPHAN_NODE_POLICIES:
                if f"(n:{label})" in query:
                    by_label[label] = params
        assert "start_year" in by_label["Dynasty"]["allowed"]
        assert "bio" in by_label["Inheritor"]["allowed"]
        assert "note" not in by_label["Inheritor"]["allowed"]
        # 键属性必须进入允许集合，否则节点必有 name 导致孤儿永远检不出（真库验证发现）。
        assert "name" in by_label["Dynasty"]["allowed"]
        assert "name" in by_label["Inheritor"]["allowed"]

    def test_apply_rechecks_orphan_state_in_transaction(self):
        driver = _Driver([[{"removed": 1}]])
        removed = HeritageGraphSynchronizer(driver).remove_orphan_derived_nodes(
            [{"label": "Dynasty", "name": "殷", "properties": {}}])
        assert removed == 1 and driver.committed
        query, params = driver.calls[0]
        assert "DELETE n" in query and "NOT (n)--()" in query
        assert "coalesce(n.managed_by, 'heritage_import') = 'heritage_import'" in query
        assert params["changes"] == [{"label": "Dynasty", "name": "殷", "properties": {}}]

    def test_apply_rejects_labels_outside_policy(self):
        with pytest.raises(ValueError, match="类型"):
            HeritageGraphSynchronizer(_Driver()).remove_orphan_derived_nodes(
                [{"label": "Heritage", "name": "x", "properties": {}}])


# ---------------------------------------------------------------------------
# 7. 约束与索引
# ---------------------------------------------------------------------------
class TestSchemaConstraints:
    def test_statement_list_is_pinned_and_idempotent(self):
        names = [obj["name"] for obj in SCHEMA_OBJECTS]
        assert names == [
            "heritage_id_unique", "category_name_unique", "region_name_unique",
            "level_name_unique", "batch_name_unique", "dynasty_name_unique",
            "inheritor_name_index", "location_name_index",
        ]
        for obj in SCHEMA_OBJECTS:
            statement = statement_for(obj)
            assert "IF NOT EXISTS" in statement
        assert "REQUIRE n.id IS UNIQUE" in statement_for(SCHEMA_OBJECTS[0])
        inheritor = statement_for(SCHEMA_OBJECTS[-2])
        assert inheritor.startswith("CREATE INDEX inheritor_name_index IF NOT EXISTS")
        assert "UNIQUE" not in inheritor  # 同名不同人不得用唯一约束合并

    def test_ensure_schema_runs_all_and_survives_partial_failure(self):
        driver = _Driver([[], [], RuntimeError("dup data"), [], [], [], [], []])
        result = ensure_schema(driver)
        assert len(result["applied"]) == 7
        assert result["failed"] == ["region_name_unique"]
        assert "region_name_unique" in driver.calls[2][0]

    def test_ensure_schema_is_repeatable(self):
        driver = _Driver()
        ensure_schema(driver)
        ensure_schema(driver)
        assert len(driver.queries) == 2 * len(SCHEMA_OBJECTS)
        assert driver.queries[:len(SCHEMA_OBJECTS)] == driver.queries[len(SCHEMA_OBJECTS):]

    def test_preview_schema_is_read_only_and_reports_missing(self):
        driver = _Driver([[{"name": "heritage_id_unique"}], []])
        preview = preview_schema(driver)
        assert "heritage_id_unique" in preview["present"]
        assert "dynasty_name_unique" in preview["missing"]
        assert not any("CREATE" in query for query in driver.queries)


# ---------------------------------------------------------------------------
# 8. 读取默认排除下架项目
# ---------------------------------------------------------------------------
class TestDelistedReads:
    def test_read_projects_excludes_delisted_by_default(self):
        driver = _ReadDriver([[]])
        _reader(driver).read_projects()
        query, params = driver.calls[0]
        assert "coalesce(h.delisted, false) = false" in query
        assert params == {"ids": None, "name": None, "category": None,
                          "region": None, "limit": 200}

    def test_read_projects_can_include_delisted_explicitly(self):
        driver = _ReadDriver([[]])
        _reader(driver).read_projects(include_delisted=True)
        assert "delisted" not in driver.calls[0][0]

    def test_read_projects_rejects_non_bool_include_delisted(self):
        with pytest.raises(ValueError):
            _reader(_ReadDriver()).read_projects(include_delisted=1)

    def test_project_ids_exclude_delisted(self):
        driver = _ReadDriver([[{"id": 3}]])
        assert _reader(driver).project_ids() == ("heritage-3",)
        assert "coalesce(h.delisted, false) = false" in driver.calls[0][0]


# ---------------------------------------------------------------------------
# 9. NEAR 对账（导入管理的边；nearby 工具不消费 NEAR）
# ---------------------------------------------------------------------------
class TestNearReconciliation:
    def test_plan_prune_reports_stale_missing_and_mismatch(self):
        stale, missing, mismatched = plan_prune({(1, 2): 5.0}, {(1, 2): 5.0, (1, 3): 9.0})
        assert stale == [(1, 3)] and missing == [] and mismatched == []

    def test_imported_view_filters_manual_edges(self):
        from Agent.infrastructure.knowledge_graph.near_reader import read_imported_near_relations
        driver = _Driver([[{"from_id": 1, "to_id": 2, "distance_km": 5.0}]])
        pairs = read_imported_near_relations(driver)
        assert pairs == {(1, 2): 5.0}
        query = driver.calls[0][0]
        assert "coalesce(r.managed_by, 'heritage_import') = 'heritage_import'" in query

    def test_exact_endpoint_delete_keeps_neighbors(self):
        from Agent.infrastructure.knowledge_graph.near_reader import delete_near_relation
        driver = _Driver([[{"deleted": 1}]])
        assert delete_near_relation(driver, 1, 3) is True
        query, params = driver.calls[0]
        assert "DELETE r" in query
        assert params == {"from_id": 1, "to_id": 3}


# ---------------------------------------------------------------------------
# 10. CLI：目标保护与各对账动作
# ---------------------------------------------------------------------------
def _install_cli(monkeypatch, driver, rows=None, uri="bolt://isolated:7687"):
    state = {"rows": rows if rows is not None else [{"id": 1, "name": "合成项目"}]}

    class Source:
        def __init__(self, **kwargs): pass
        async def read_all(self): return tuple(state["rows"])

    monkeypatch.setattr(command, "load_local_dev_environment", lambda **kwargs: {"NEO4J_URI": uri})
    monkeypatch.setattr(command, "read_ro_db_config", lambda env: {})
    monkeypatch.setattr(command, "MySqlHeritageGraphSource", Source)
    monkeypatch.setattr(command, "create_local_neo4j_driver", lambda env: driver)
    monkeypatch.setattr(command, "_read_state", lambda env: (None, True))
    return driver


class TestCliTargetGuard:
    def test_guard_requires_exact_uri_echo(self):
        with pytest.raises(ValueError, match="confirm-target"):
            command.ensure_confirmed_target({"NEO4J_URI": "bolt://a"}, None)
        with pytest.raises(ValueError):
            command.ensure_confirmed_target({"NEO4J_URI": "bolt://a"}, "bolt://b")
        with pytest.raises(ValueError):
            command.ensure_confirmed_target({}, "bolt://a")
        command.ensure_confirmed_target({"NEO4J_URI": "bolt://a"}, " bolt://a ")

    def test_origins_apply_blocked_without_confirmation(self, monkeypatch, tmp_path):
        driver = _Driver([[{"relation_id": "e1", "heritage_id": 4, "heritage_name": "旧",
                            "dynasty": "唐", "properties": {}}]])
        _install_cli(monkeypatch, driver)
        with pytest.raises(ValueError, match="confirm-target"):
            asyncio.run(command._run(True, False, tmp_path, reconcile_origins=True))
        assert not any("DELETE" in query for query in driver.queries)
        assert driver.closed


class TestReconcileOriginsCommand:
    _preview_row = {"relation_id": "e1", "heritage_id": 4, "heritage_name": "旧",
                    "dynasty": "唐", "properties": {}}

    def test_preview_is_read_only(self, monkeypatch, tmp_path, capsys):
        driver = _Driver([[self._preview_row]])
        _install_cli(monkeypatch, driver)
        assert asyncio.run(command._run(False, False, tmp_path, reconcile_origins=True)) == 0
        assert not any("DELETE" in query for query in driver.queries)
        payload = json.loads(capsys.readouterr().out)
        assert payload["applied"] is False
        assert payload["changes"][0]["dynasty"] == "唐"

    def test_apply_rechecks_and_reports_removed(self, monkeypatch, tmp_path, capsys):
        driver = _Driver([[self._preview_row], [{"removed": 1}]])
        _install_cli(monkeypatch, driver)
        rc = asyncio.run(command._run(True, False, tmp_path, reconcile_origins=True,
                                      confirm_target="bolt://isolated:7687"))
        assert rc == 0 and driver.committed
        payload = json.loads(capsys.readouterr().out)
        assert payload["applied"] is True and payload["removed"] == 1


class TestReconcileDelistedCommand:
    def test_preview_then_apply_marks_and_cleans(self, monkeypatch, tmp_path, capsys):
        driver = _Driver([[{"heritage_id": 7, "name": "旧项目"}], [{"removed": 2}]])
        _install_cli(monkeypatch, driver)
        rc = asyncio.run(command._run(True, False, tmp_path, reconcile_delisted=True,
                                      confirm_target="bolt://isolated:7687"))
        assert rc == 0 and driver.committed
        payload = json.loads(capsys.readouterr().out)
        assert payload["applied"] is True
        assert payload["delisted"] == [7] and payload["removed_relations"] == 2

    def test_empty_source_refuses_reconciliation(self, monkeypatch, tmp_path, capsys):
        driver = _Driver()
        _install_cli(monkeypatch, driver, rows=[])
        assert asyncio.run(command._run(True, False, tmp_path, reconcile_delisted=True,
                                        confirm_target="bolt://isolated:7687")) == 0
        payload = json.loads(capsys.readouterr().out)
        assert payload["applied"] is False and "拒绝" in payload["message"]
        assert not driver.calls  # 未触碰图谱


class TestReconcileNearCommand:
    _rows = [{"id": 1, "name": "甲", "latitude": 34.3416, "longitude": 108.9398},
             {"id": 2, "name": "乙", "latitude": 34.4416, "longitude": 108.9398}]

    def test_preview_reports_stale_without_deleting(self, monkeypatch, tmp_path, capsys):
        driver = _Driver([[{"from_id": 1, "to_id": 2, "distance_km": 11.1},
                           {"from_id": 1, "to_id": 3, "distance_km": 9.0}]])
        _install_cli(monkeypatch, driver, rows=self._rows)
        assert asyncio.run(command._run(False, False, tmp_path, reconcile_near=True)) == 0
        assert not any("DELETE" in query for query in driver.queries)
        payload = json.loads(capsys.readouterr().out)
        assert payload["stale_near"] == 1 and payload["stale_sample"] == ["1->3"]
        assert "Haversine" in payload["note"]

    def test_apply_deletes_exact_stale_endpoints_only(self, monkeypatch, tmp_path, capsys):
        driver = _Driver([[{"from_id": 1, "to_id": 2, "distance_km": 11.1},
                           {"from_id": 1, "to_id": 3, "distance_km": 9.0}],
                          [{"deleted": 1}]])
        _install_cli(monkeypatch, driver, rows=self._rows)
        rc = asyncio.run(command._run(True, False, tmp_path, reconcile_near=True,
                                      confirm_target="bolt://isolated:7687"))
        assert rc == 0
        payload = json.loads(capsys.readouterr().out)
        assert payload["deleted"] == 1 and payload["undeleted"] == 0
        delete_calls = [(q, p) for q, p in driver.calls if "DELETE" in q]
        assert len(delete_calls) == 1
        assert delete_calls[0][1] == {"from_id": 1, "to_id": 3}  # 精确端点，不动 (1,2)


class TestEnsureSchemaCommand:
    def test_preview_uses_show_only(self, monkeypatch, tmp_path, capsys):
        driver = _Driver([[{"name": "heritage_id_unique"}], []])
        _install_cli(monkeypatch, driver)
        assert asyncio.run(command._run(False, False, tmp_path, ensure_schema_flag=True)) == 0
        payload = json.loads(capsys.readouterr().out)
        assert payload["applied"] is False and "heritage_id_unique" in payload["present"]
        assert not any("CREATE" in query for query in driver.queries)

    def test_apply_creates_missing_objects(self, monkeypatch, tmp_path, capsys):
        driver = _Driver([[] for _ in SCHEMA_OBJECTS])
        _install_cli(monkeypatch, driver)
        assert asyncio.run(command._run(True, False, tmp_path, ensure_schema_flag=True)) == 0
        payload = json.loads(capsys.readouterr().out)
        assert payload["applied"] is True
        assert payload["statements_applied"] == [obj["name"] for obj in SCHEMA_OBJECTS]
        assert payload["failed"] == []
        create_queries = [query for query in driver.queries if "CREATE" in query]
        assert len(create_queries) == len(SCHEMA_OBJECTS)
        assert all("IF NOT EXISTS" in query for query in create_queries)


# ---------------------------------------------------------------------------
# 11. 幂等
# ---------------------------------------------------------------------------
class TestSyncIdempotency:
    def test_consecutive_syncs_emit_identical_merge_plans(self):
        rows = [_gov_row(), _gov_row(5, latitude=34.44)]
        first, second = _Driver(), _Driver()
        HeritageGraphSynchronizer(first).sync(rows)
        HeritageGraphSynchronizer(second).sync(rows)
        assert first.queries == second.queries
        assert not any("DELETE" in query.upper() for query in first.queries)
        assert not any("DETACH" in query.upper() for query in first.queries)
