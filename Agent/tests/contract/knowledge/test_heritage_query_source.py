"""人工维护图谱的项目事实接口：替代旧 SQL 源的读取边界与映射契约。"""
import asyncio

import pytest

from Agent.domain.itinerary.travel_planning import HeritageQuerySpec, LocationPrecision
from Agent.infrastructure.knowledge_graph.neo4j_reader import GraphReadError, Neo4jHeritageGraphReader
from Agent.infrastructure.knowledge_graph.project_reader import GraphHeritageProjectReader
from Agent.runtime import HarnessRuntimeError


class _Driver:
    def __init__(self, rows=(), error=None):
        self.rows, self.error = rows, error
        self.calls = []
        self.closed = False

    def session(self, **kwargs):
        self.access = kwargs
        return self

    def __enter__(self):
        return self

    def __exit__(self, *args):
        pass

    def execute_read(self, work):
        return work(self)

    def run(self, query, **params):
        self.calls.append((query, params))
        if self.error:
            raise self.error
        return self.rows

    def close(self):
        self.closed = True


def _source(driver):
    graph = Neo4jHeritageGraphReader(uri="bolt://test", username="reader", password="test-secret",
                                   driver_factory=lambda *args, **kwargs: driver)
    return GraphHeritageProjectReader(graph)


def _row(**overrides):
    return {"project": {"id": 11, "name": "安塞腰鼓", "category": "传统舞蹈",
        "level": "国家级", "region": "陕西省延安市", "description": "简介正文",
        "status": "存续状况", "precision": "exact", "coordinate_system": "GCJ-02", "navigation": True, "latitude": 36.86, "longitude": 109.32,
        "main_image_url": "/media/heritage/11/main.jpg",
        "gallery_image_urls": '["/media/heritage/11/a.jpg", "/etc/passwd"]', **overrides}}


class TestQueryShape:
    def test_filters_are_bound_and_limit_and_order_are_fixed(self):
        driver = _Driver([_row()])
        asyncio.run(_source(driver).query_profiles(HeritageQuerySpec(
            heritage_id="heritage-11", name_contains="腰鼓", category="传统舞蹈", region="延安", limit=3)))
        query, params = driver.calls[0]
        assert params == {"ids": [11], "name": "腰鼓", "category": "传统舞蹈", "region": "延安", "limit": 3}
        assert "腰鼓" not in query
        assert "ORDER BY h.id LIMIT $limit" in query
        assert driver.access == {"default_access_mode": "READ"}
        assert driver.closed

    def test_special_characters_and_query_text_remain_bound_data(self):
        driver = _Driver([])
        text = "a_%' MATCH (n)"
        asyncio.run(_source(driver).query_profiles(HeritageQuerySpec(name_contains=text)))
        query, params = driver.calls[0]
        assert params["name"] == text and text not in query
        assert "h.name CONTAINS $name" in query

    def test_batch_ids_are_validated_before_io(self):
        driver = _Driver()
        with pytest.raises(HarnessRuntimeError):
            asyncio.run(_source(driver).read_profiles(["not-an-id"]))
        assert not driver.calls

    def test_empty_ids_short_circuit(self):
        driver = _Driver()
        assert asyncio.run(_source(driver).read_locations([])) == {}
        assert not driver.calls

    def test_large_id_batch_does_not_silently_drop_projects(self):
        class Graph:
            calls = []
            def read_projects(self, **filters):
                self.calls.append(filters)
                return [_row(id=key) for key in filters["ids"]]
        graph = Graph()
        result = asyncio.run(GraphHeritageProjectReader(graph).read_profiles(
            [f"heritage-{key}" for key in range(1, 2002)]))
        assert len(result) == 2001
        assert [call["limit"] for call in graph.calls] == [2000, 1]


class TestRowMapping:
    def test_profile_mapping_and_media_boundary(self):
        profile = asyncio.run(_source(_Driver([_row()])).query_profiles(HeritageQuerySpec(region="延安")))[0]
        assert profile.heritage_id == "heritage-11"
        assert profile.introduction == "简介正文"
        assert profile.transmission_status == "存续状况"
        assert profile.main_image_path == "/media/heritage/11/main.jpg"
        assert profile.image_paths == ("/media/heritage/11/a.jpg",)

    def test_null_text_is_empty_and_invalid_row_is_absent(self):
        rows = [_row(description=None, status=None, level=None), _row(id=12, name=" ")]
        profiles = asyncio.run(_source(_Driver(rows)).query_profiles(HeritageQuerySpec(region="延安")))
        assert len(profiles) == 1
        assert profiles[0].introduction == profiles[0].transmission_status == profiles[0].level == ""

    def test_location_precision_and_row_order(self):
        rows = [_row(), _row(id=21, name="秦腔", latitude=None, longitude=None)]
        locations = asyncio.run(_source(_Driver(rows)).query_locations(HeritageQuerySpec(region="延安")))
        assert [p.heritage_id for p in locations] == ["heritage-11", "heritage-21"]
        assert locations[0].precision is LocationPrecision.EXACT
        assert locations[0].longitude == "109.32"
        assert locations[1].precision is LocationPrecision.REGION
        assert locations[1].longitude is None


class TestFailClosed:
    def test_concurrent_graph_release_discards_results(self, monkeypatch):
        from types import SimpleNamespace
        from Agent.infrastructure.knowledge_graph import neo4j_reader

        class SwitchingDriver(_Driver):
            digest = "old"

            def run(self, query, **params):
                if "CatalogRelease" in query:
                    return SimpleNamespace(single=lambda: {"digest": self.digest})
                self.digest = "new"
                return [_row()]

        driver = SwitchingDriver()
        monkeypatch.setattr(neo4j_reader, "read_catalog", lambda _: {"digest": "old"})
        graph = Neo4jHeritageGraphReader(
            uri="bolt://test", username="reader", password="test-secret",
            catalog_path="test", driver_factory=lambda *args, **kwargs: driver,
        )
        with pytest.raises(GraphReadError):
            graph.read_projects()
        assert driver.closed

    def test_column_drift_is_not_mapped_to_wrong_fields(self):
        with pytest.raises(GraphReadError, match="结构"):
            asyncio.run(_source(_Driver([{"wrong": _row()}])).query_profiles(HeritageQuerySpec(region="延安")))

    @pytest.mark.parametrize("error_type", [RuntimeError, ValueError])
    def test_error_text_never_contains_credentials(self, error_type):
        driver = _Driver(error=error_type("auth failed: test-secret"))
        with pytest.raises(GraphReadError) as exc:
            asyncio.run(_source(driver).query_profiles(HeritageQuerySpec(region="延安")))
        assert str(exc.value) == "知识图谱暂时无法查询"
        assert "test-secret" not in str(exc.value)
        assert driver.closed

    def test_absent_graph_is_unavailable_not_empty(self):
        with pytest.raises(GraphReadError):
            asyncio.run(GraphHeritageProjectReader(None).query_profiles(HeritageQuerySpec(region="延安")))


@pytest.mark.parametrize("relation,facet", [("category", "category"), ("level", "level")])
def test_related_queries_exclude_contradicted_scalar_relations(relation, facet):
    driver = _Driver()
    graph = _source(driver)._graph
    graph.query(mode="related", heritage_id=11, relation=relation)
    query, params = driver.calls[0]
    if relation == "level":
        # 项目最高级别可能不同，但同为省级认定项目，必须给出实际交集。
        assert "collect(DISTINCT l.name) AS common_levels" in query
        assert "l.name = h1.level" not in query and "l.name = h2.level" not in query
    else:
        assert f"= h1.{facet}" in query and f"= h2.{facet}" in query
    assert "h1 <> h2" in query
    assert params["heritage_id"] == 11
