# -*- coding: utf-8 -*-
"""NEAR 邻近关系、源指纹与图谱同步状态（B07 数据面规整批次）。

覆盖四组不变量：

1. **距离与配对规则**：Haversine（R=6371）、``<= 100 km`` 含边界、小 id →
   大 id 单向、缺坐标跳过、结果与输入顺序无关；
2. **源指纹**：字段集合覆盖 16 个同步字段（含 ``pinyin_name``）、去空白、
   行序无关、任一字段变化即变；
3. **写入器不破坏**：NEAR 走 ``MERGE``/``SET``，全量语句中不出现
   ``DELETE``/``DETACH DELETE``（旧栈"先删后建"的写法不得回归）；
4. **指纹短路与失效边清理的判定**：``decide_sync``、``plan_prune`` 的纯逻辑。
"""

from __future__ import annotations

import pytest

from Agent.scripts import prune_graph_stale_near_relations as prune_near
from Agent.scripts import sync_heritage_graph as graph_sync
from Agent.infrastructure.knowledge_graph.near_relations import (
    FINGERPRINT_VERSION,
    SYNCED_FIELDS,
    haversine_km,
    iter_near_pairs,
    source_fingerprint,
)
from Agent.infrastructure.knowledge_graph.mysql_sync_source import SYNC_COLUMNS
from Agent.infrastructure.knowledge_graph.sync_service import HeritageGraphSynchronizer
from Agent.infrastructure.knowledge_graph.sync_state import GraphSyncState

_XIAN = (34.3416, 108.9398)
_BEIJING = (39.9042, 116.4074)


def _row(row_id, latitude=None, longitude=None, **overrides):
    row = {"id": row_id, "latitude": latitude, "longitude": longitude}
    row.update(overrides)
    return row


class _FakeResult:
    def __init__(self, rows):
        self._rows = list(rows)

    def single(self):
        return self._rows[0] if self._rows else None

    def consume(self):
        return None

    def __iter__(self):
        return iter(self._rows)


class _FakeSession:
    def __init__(self, driver):
        self._driver = driver

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        return False

    def run(self, query, **params):
        self._driver.calls.append((query, params))
        queued = self._driver.responses.pop(0) if self._driver.responses else []
        return _FakeResult(queued)


class _FakeDriver:
    def __init__(self, responses=None):
        self.calls: list[tuple[str, dict]] = []
        self.responses = list(responses or [])

    def session(self):
        return _FakeSession(self)

    @property
    def queries(self):
        return [query for query, _ in self.calls]


class TestHaversine:
    def test_identical_points_are_zero(self):
        assert haversine_km(*_XIAN, *_XIAN) == 0

    def test_known_city_distance(self):
        """西安 → 北京约 911 km（大圆距离常识值）。"""
        distance = haversine_km(*_XIAN, *_BEIJING)
        assert 900 < distance < 925

    def test_symmetry(self):
        assert haversine_km(*_XIAN, *_BEIJING) == pytest.approx(
            haversine_km(*_BEIJING, *_XIAN)
        )

    def test_missing_component_is_infinite(self):
        assert haversine_km(None, 1.0, 2.0, 3.0) == float("inf")


class TestIterNearPairs:
    def test_single_pair_within_threshold(self):
        pairs = iter_near_pairs([_row(1, *_XIAN), _row(2, *_XIAN)])
        assert len(pairs) == 1
        assert (pairs[0].from_id, pairs[0].to_id) == (1, 2)
        assert pairs[0].distance_km == 0.0

    def test_direction_is_smaller_id_first_regardless_of_input_order(self):
        rows = [_row(9, *_XIAN), _row(3, *_XIAN)]
        assert iter_near_pairs(rows) == iter_near_pairs(list(reversed(rows)))
        assert iter_near_pairs(rows)[0].from_id == 3

    def test_beyond_threshold_yields_nothing(self):
        assert iter_near_pairs([_row(1, *_XIAN), _row(2, *_BEIJING)]) == ()

    def test_threshold_is_inclusive(self):
        """边界取 ``<=``：距离恰等于阈值时仍建边。"""
        pairs = iter_near_pairs([_row(1, *_XIAN), _row(2, *_XIAN)], max_distance_km=0.0)
        assert len(pairs) == 1

    def test_rows_without_coordinates_are_skipped(self):
        rows = [_row(1, None, None), _row(2, *_XIAN), _row(3, "", "")]
        assert iter_near_pairs(rows) == ()

    def test_unparsable_coordinates_are_skipped(self):
        rows = [_row(1, "not-a-number", "108.9398"), _row(2, *_XIAN)]
        assert iter_near_pairs(rows) == ()

    def test_distance_is_rounded_to_two_decimals(self):
        pairs = iter_near_pairs([_row(1, 34.3416, 108.9398), _row(2, 34.4416, 108.9398)])
        assert pairs and round(pairs[0].distance_km, 2) == pairs[0].distance_km


class TestSourceFingerprint:
    def test_is_independent_of_row_order(self):
        rows = [_row(1, *_XIAN, name="甲"), _row(2, *_BEIJING, name="乙")]
        assert source_fingerprint(rows) == source_fingerprint(list(reversed(rows)))

    def test_normalizes_whitespace_and_none(self):
        left = [_row(1, "1.0", "2.0", name=" 甲 ", pinyin_name=None)]
        right = [_row(1, "1.0", "2.0", name="甲", pinyin_name="")]
        assert source_fingerprint(left) == source_fingerprint(right)

    def test_changes_when_coordinates_move(self):
        before = source_fingerprint([_row(1, *_XIAN)])
        after = source_fingerprint([_row(1, 34.3417, 108.9398)])
        assert before != after

    def test_changes_when_pinyin_changes(self):
        """pinyin_name 必须参与指纹——它是"源变了就同步"的判定依据之一。"""
        before = source_fingerprint([_row(1, *_XIAN, pinyin_name="Ansai Yaogu")])
        after = source_fingerprint([_row(1, *_XIAN, pinyin_name="")])
        assert before != after

    def test_synced_fields_are_all_read_from_source(self):
        """写入器要写的字段必须全部由同步源读出（否则会被写成空值）。"""
        missing = sorted(set(SYNCED_FIELDS) - set(SYNC_COLUMNS))
        assert not missing, f"同步源未读取: {missing}"

    def test_version_tag_is_pinned(self):
        """指纹版本是兼容契约：字段集合/规范化规则变更时必须显式递增。"""
        assert FINGERPRINT_VERSION == "heritage-facts-v2"

    def test_fields_outside_synced_set_do_not_affect_fingerprint(self):
        """指纹只覆盖同步字段：源表的额外列（如内部备注）不参与判定。"""
        plain = source_fingerprint([_row(1, *_XIAN, name="甲")])
        extra = source_fingerprint([_row(1, *_XIAN, name="甲", unpublished_admin_note="not-public")])
        assert plain == extra


class TestNearWriterUpsert:
    def test_writes_merges_and_never_deletes(self):
        driver = _FakeDriver()
        rows = [_row(1, *_XIAN, name="甲"), _row(2, *_XIAN, name="乙")]
        summary = HeritageGraphSynchronizer(driver).sync(rows)
        assert summary.near_relations == 1
        near_queries = [query for query in driver.queries if "NEAR" in query]
        assert len(near_queries) == 1
        assert "MERGE" in near_queries[0]
        assert "distance_km" in near_queries[0]
        for query in driver.queries:
            upper = query.upper()
            assert "DELETE" not in upper, f"同步写入器不得删除任何东西: {query}"
            assert "DETACH" not in upper, f"同步写入器不得 DETACH DELETE: {query}"

    def test_near_pair_distance_is_parameterized(self):
        driver = _FakeDriver()
        rows = [_row(1, 34.3416, 108.9398, name="甲"), _row(2, 34.4416, 108.9398, name="乙")]
        HeritageGraphSynchronizer(driver).sync(rows)
        _, params = next(call for call in driver.calls if "NEAR" in call[0])
        assert params["from_id"] == 1 and params["to_id"] == 2
        assert round(params["distance_km"], 2) == params["distance_km"]

    def test_rows_without_coordinates_do_not_emit_near_queries(self):
        driver = _FakeDriver()
        HeritageGraphSynchronizer(driver).sync([_row(1, None, None, name="甲")])
        assert not [query for query in driver.queries if "NEAR" in query]


class TestGraphSyncState:
    def test_read_returns_empty_record_when_meta_node_missing(self):
        state = GraphSyncState(_FakeDriver()).read()
        assert (state.data_hash, state.row_count, state.synced_at) == (None, None, None)

    def test_read_coerces_row_count(self):
        driver = _FakeDriver(responses=[[
            {"data_hash": "abc", "row_count": "32", "synced_at": "2026-09-30T00:00:00Z"}
        ]])
        state = GraphSyncState(driver).read()
        assert state.data_hash == "abc" and state.row_count == 32

    def test_write_merges_only_meta_node(self):
        driver = _FakeDriver()
        GraphSyncState(driver).write(data_hash="abc", row_count=32)
        query, params = driver.calls[0]
        assert "MERGE" in query and "GraphSyncMeta" in query
        assert "Heritage" not in query
        assert params == {"key": "heritage_facts", "data_hash": "abc", "row_count": 32}

    def test_write_rejects_empty_hash(self):
        with pytest.raises(ValueError):
            GraphSyncState(_FakeDriver()).write(data_hash="", row_count=1)


class TestDecideSync:
    def test_first_sync_when_nothing_stored(self):
        assert graph_sync.decide_sync(None, "fp", force=False) == "sync"

    def test_skip_when_fingerprint_matches(self):
        assert graph_sync.decide_sync("fp", "fp", force=False) == "skip"

    def test_sync_when_fingerprint_differs(self):
        assert graph_sync.decide_sync("old", "new", force=False) == "sync"

    def test_force_overrides_skip(self):
        assert graph_sync.decide_sync("fp", "fp", force=True) == "sync"


class TestPlanPrune:
    def test_stale_edges_are_those_missing_from_expected(self):
        stale, missing, mismatched = prune_near.plan_prune({(1, 2): 5.0}, {(1, 2): 5.0, (1, 3): 9.0})
        assert stale == [(1, 3)] and missing == [] and mismatched == []

    def test_missing_edges_are_left_to_sync(self):
        stale, missing, mismatched = prune_near.plan_prune({(1, 2): 5.0}, {})
        assert stale == [] and missing == [(1, 2)] and mismatched == []

    def test_distance_mismatch_is_reported_not_pruned(self):
        stale, missing, mismatched = prune_near.plan_prune({(1, 2): 5.0}, {(1, 2): 7.5})
        assert (stale, missing) == ([], [])
        assert mismatched == [(1, 2)]

    def test_missing_distance_property_counts_as_mismatch(self):
        _, _, mismatched = prune_near.plan_prune({(1, 2): 5.0}, {(1, 2): None})
        assert mismatched == [(1, 2)]
