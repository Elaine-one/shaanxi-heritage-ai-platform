"""统一图谱工具替代两个业务库工具；保持缺席/无结果/缺坐标三态。"""
import asyncio

import pytest

from Agent.core.contracts import ErrorCode
from Agent.runtime import HarnessRuntimeError
from Agent.tools.knowledge_tools import build_graph_tool, build_graph_read_tools
from Agent.tools import ReadToolBundle


class _Graph:
    def __init__(self):
        self.calls = []
        self.rows = [
            {"id": 1, "name": "安塞腰鼓", "category": "传统舞蹈", "region": "延安", "description": "长" * 400, "longitude": 109.32, "precision": "exact", "coordinate_system": "GCJ-02", "navigation": True, "latitude": 36.86},
            {"id": 2, "name": "延安剪纸", "category": "传统美术", "region": "延安", "longitude": 109.40, "precision": "exact", "coordinate_system": "GCJ-02", "navigation": True, "latitude": 36.90},
            {"id": 3, "name": "秦腔", "category": "传统戏剧", "region": "西安", "longitude": 108.94, "precision": "exact", "coordinate_system": "GCJ-02", "navigation": True, "latitude": 34.34},
            {"id": 4, "name": "陕北民歌", "category": "传统音乐", "region": "延安", "longitude": 110.50, "precision": "exact", "coordinate_system": "GCJ-02", "navigation": True, "latitude": 37.50},
            {"id": 9, "name": "无坐标项目", "category": "传统音乐", "region": "延安"},
        ]

    def project_ids(self):
        return tuple(f"heritage-{row['id']}" for row in self.rows)

    def read_projects(self, **filters):
        self.calls.append(filters)
        rows = self.rows
        if filters.get("ids") is not None:
            rows = [row for row in rows if row["id"] in filters["ids"]]
        for key in ("name", "category", "region"):
            if filters.get(key):
                rows = [row for row in rows if filters[key] in row.get(key, "")]
        return [{"project": row} for row in rows[:filters["limit"]]]


def _call(graph=None, mode="projects", **kwargs):
    return asyncio.run(build_graph_tool(graph).func(mode=mode, **kwargs))


class TestQueryHeritage:
    def test_name_query_clips_display_but_retains_full_observation(self):
        result = _call(_Graph(), name="腰鼓")
        assert result["ok"] and result["count"] == 1
        item = result["items"][0]
        assert item["heritage_id"] == "heritage-1" and item["level"] == ""
        assert len(item["introduction"]) == 300
        assert item["truncated_fields"] == ["introduction"]
        assert len(result["_full_result"]["items"][0]["introduction"]) == 400

    def test_empty_result_is_success(self):
        result = _call(_Graph(), name="查无此项目")
        assert result["ok"] and result["count"] == 0 and result["items"] == []

    def test_combined_filters_reach_reader(self):
        graph = _Graph()
        result = _call(graph, name="剪纸", region="延安", category="传统美术", limit=2)
        assert result["items"][0]["heritage_id"] == "heritage-2"
        assert graph.calls[0] == {"ids": None, "name": "剪纸", "region": "延安", "category": "传统美术",
                                  "limit": 2, "offset": 0, "lookahead": True}

    def test_capability_absent_is_structured_error(self):
        with pytest.raises(HarnessRuntimeError) as exc:
            _call(name="腰鼓")
        assert exc.value.code is ErrorCode.KNOWLEDGE_DEGRADED

    def test_empty_graph_reports_not_synced_and_points_to_rag(self):
        class EmptyGraph(_Graph):
            def read_projects(self, **filters):
                return []

            def project_ids(self):
                return ()

        result = _call(EmptyGraph(), name="秦腔")
        assert result["ok"] and result["count"] == 0
        assert "search_heritage_knowledge" in result["note"]
        assert "尚未同步" in result["note"]

    @pytest.mark.parametrize("limit", [0, -1, 21, "3", True])
    def test_invalid_limit_rejected(self, limit):
        with pytest.raises(HarnessRuntimeError) as exc:
            _call(_Graph(), limit=limit)
        assert exc.value.code is ErrorCode.VALIDATION_ERROR

    @pytest.mark.parametrize("heritage_id", ["heritage-0", "heritage-x", "anything"])
    def test_invalid_id_rejected(self, heritage_id):
        with pytest.raises(HarnessRuntimeError) as exc:
            _call(_Graph(), heritage_id=heritage_id)
        assert exc.value.code is ErrorCode.VALIDATION_ERROR


class TestQueryNearby:
    def test_ranked_by_straight_line_distance_and_missing_coords_disclosed(self):
        result = _call(_Graph(), "nearby", heritage_id="heritage-1")
        assert result["distance_available"] and result["distance_kind"] == "straight_line_km"
        assert [item["name"] for item in result["items"]] == ["延安剪纸", "陕北民歌"]
        distances = [item["distance_km"] for item in result["items"]]
        assert distances == sorted(distances) and distances[0] < 10 and distances[1] > 100
        assert result["unrankable_count"] == 1 and result["candidates_considered"] == 4
        assert "200" in result["candidates_scope"] and "延安" in result["candidates_scope"]

    def test_max_distance_filters(self):
        result = _call(_Graph(), "nearby", heritage_id="heritage-1", max_distance_km=50)
        assert [item["name"] for item in result["items"]] == ["延安剪纸"]
        assert result["max_distance_km"] == 50

    def test_seed_filter_is_not_applied_to_candidate_pool(self):
        graph = _Graph()
        _call(graph, "nearby", name="安塞腰鼓")
        assert graph.calls[-1]["ids"] is None and graph.calls[-1]["name"] is None
        assert graph.calls[-1]["region"] == "延安"
        assert graph.calls[-1]["region_scope"] == "display"

    def test_nearby_offset_beyond_result_is_not_an_empty_search(self):
        page = _call(_Graph(), "nearby", heritage_id="heritage-1", offset=2)
        assert page["status"] == "page_empty" and not page["has_more"]

    def test_seed_without_coords_never_fabricates_distance(self):
        result = _call(_Graph(), "nearby", heritage_id="heritage-9")
        assert not result["distance_available"] and result["count"] == 3
        assert all(item["distance_km"] is None for item in result["items"])
        assert "heritage-9" not in [item["heritage_id"] for item in result["items"]]

    def test_region_candidates_never_pass_a_requested_radius(self):
        result = _call(_Graph(), "nearby", heritage_id="heritage-9", max_distance_km=10)
        assert not result["distance_available"] and result["items"] == []

    def test_seed_not_found_is_honest_empty(self):
        assert _call(_Graph(), "nearby", name="查无此项目")["count"] == 0

    def test_ambiguous_name_requires_identity(self):
        graph = _Graph()
        graph.rows.append({"id": 10, "name": "延安民歌", "region": "延安"})
        with pytest.raises(HarnessRuntimeError) as exc:
            _call(graph, "nearby", name="延安")
        assert exc.value.code is ErrorCode.VALIDATION_ERROR

    @pytest.mark.parametrize("value", [0, -3, "5", True, float("nan"), float("inf")])
    def test_invalid_max_distance_rejected(self, value):
        with pytest.raises(HarnessRuntimeError) as exc:
            _call(_Graph(), "nearby", heritage_id="heritage-1", max_distance_km=value)
        assert exc.value.code is ErrorCode.VALIDATION_ERROR

    def test_missing_seed_argument_rejected(self):
        with pytest.raises(HarnessRuntimeError) as exc:
            _call(_Graph(), "nearby")
        assert exc.value.code is ErrorCode.VALIDATION_ERROR

    def test_missing_region_does_not_query_entire_corpus_as_nearby(self):
        graph = _Graph()
        graph.rows[0]["region"] = ""
        result = _call(graph, "nearby", heritage_id="heritage-1")
        assert result["count"] == 0 and "地区" in result["note"]
        assert result["status"] == "insufficient_data"
        assert len(graph.calls) == 1

    def test_missing_location_cannot_disambiguate_a_name(self):
        graph = _Graph()
        graph.rows[0].update(name="延安鼓舞", region="")
        with pytest.raises(HarnessRuntimeError) as exc:
            _call(graph, "nearby", name="延安")
        assert exc.value.code is ErrorCode.VALIDATION_ERROR
        assert len(graph.calls) == 1


class TestHeritageReadToolsBundle:
    def test_descriptors_and_tools_share_the_same_names(self):
        bundle = build_graph_read_tools(_Graph())
        assert [d.name for d in bundle.descriptors] == [t.descriptor.name for t in bundle.tools] == ["query_heritage_graph"]
        schema = bundle.descriptors[0].input_schema
        assert schema["required"] == ["mode"]
        assert schema["properties"]["limit"]["maximum"] == 20

    def test_empty_bundle_has_no_half_assembly(self):
        assert ReadToolBundle().descriptors == ReadToolBundle().tools == ()
