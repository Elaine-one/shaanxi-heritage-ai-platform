# -*- coding: utf-8 -*-
"""坐标与地点身份的关联判定（路线端点 ↔ POI 详情/地点解析）。"""
import json

from Agent.domain.itinerary.place_identity import place_relation
from Agent.domain.research.usability import (
    coordinate_for_name, place_coordinate_index, route_endpoint_compatible,
)


def _detail(name, location):
    return {"tool_name": "amap_maps_search_detail",
            "result": {"name": name, "location": location}}


def _location(place, name, longitude, latitude):
    return {"tool_name": "lookup_travel_location", "query": {"place": place},
            "result": {"result": {"name": name, "longitude": longitude,
                                  "latitude": latitude}}}


def test_place_relation_coordinates_exact_only():
    assert place_relation("108.872525,34.890975", "108.872525,34.890975") == "same"
    assert place_relation("108.872525,34.890975", "108.900000,34.900000") == "different"
    assert place_relation("108.872525,34.890975", "陇县社火广场") == "unknown"


def test_place_relation_coordinate_precision_variants_are_same_point():
    assert place_relation("108.9,34.3", "108.900000,34.300000") == "same"
    assert place_relation("108.9400001,34.2600001", "108.94,34.26") == "same"


def test_place_coordinate_index_ambiguous_excluded():
    records = [
        {"tool_name": "amap_maps_search_detail",
         "result": {"name": "钟楼", "location": "108.948,34.260"}},
        {"tool_name": "amap_maps_search_detail",
         "result": {"name": "钟楼", "location": "108.710,34.330"}},
    ]
    index = place_coordinate_index(records)
    assert "钟楼" not in index


def test_place_coordinate_index_same_point_different_precision_not_ambiguous():
    """同一物理点用不同小数位表达（详情 4 位、解析 6 位）不是两个坐标。"""
    index = place_coordinate_index([
        _detail("陇县社火广场", "106.8725,34.8910"),
        _location("陇县社火广场", "陇县社火广场", "106.872500", "34.891000"),
    ])
    assert index == {"陇县社火广场": "106.872500,34.891000"}


def test_place_coordinate_index_single_coord():
    records = [
        {"tool_name": "amap_maps_search_detail",
         "result": {"name": "陇县社火广场", "location": "106.872525,34.890975"}},
    ]
    index = place_coordinate_index(records)
    assert index["陇县社火广场"] == "106.872525,34.890975"


def test_place_coordinate_index_reads_real_detail_shape():
    """真实 POI 详情记录：result 顶层就是 name/location（无 result 嵌套）。"""
    index = place_coordinate_index([
        {"record_id": "d1", "source": "amap_maps_search_detail",
         "result": {"id": "B0MRZX5G4M", "name": "社火博物馆", "city": "宝鸡市",
                    "location": "107.386532,34.355989"}},
    ])
    assert index == {"社火博物馆": "107.386532,34.355989"}


def test_route_endpoint_compatible_coord_to_verified_name():
    records = [_detail("陇县社火广场", "106.872525,34.890975")]
    assert route_endpoint_compatible("106.872525,34.890975", "陇县社火广场", records) is True
    assert route_endpoint_compatible("106.872525,34.890975", "宝鸡青铜器博物院", records) is False


def test_route_endpoint_compatible_name_to_coord():
    records = [_detail("陇县社火广场", "106.872525,34.890975")]
    assert route_endpoint_compatible("陇县社火广场", "106.872525,34.890975", records) is True


def test_route_endpoint_compatible_no_records_false():
    assert route_endpoint_compatible("106.872525,34.890975", "陇县社火广场", None) is False


def test_route_endpoint_compatible_cross_city_same_name_rejected():
    """同名地点在两座城市都有坐标：歧义，不得任选一个。"""
    records = [_detail("钟楼", "108.948000,34.260000"),
               _detail("钟楼", "108.710000,34.330000")]
    assert route_endpoint_compatible("108.948000,34.260000", "钟楼", records) is False


def test_route_endpoint_compatible_admin_prefix_is_same_identity():
    records = [_detail("陕西省宝鸡市渭滨区宝鸡青铜器博物院", "107.195212,34.347405")]
    assert route_endpoint_compatible("107.195212,34.347405", "宝鸡青铜器博物院", records) is True


def test_route_endpoint_compatible_city_name_not_bound_to_poi_coordinate():
    """上下级范围（城市名 vs 城内 POI）不是同一端点，不能借坐标绑定。"""
    records = [_detail("宝鸡青铜器博物院", "107.195212,34.347405")]
    assert route_endpoint_compatible("107.195212,34.347405", "宝鸡", records) is False


def test_route_endpoint_compatible_branch_hall_not_bound():
    """不同馆区（秦汉馆 vs 主馆）即使名称相似也不得借坐标关联。"""
    records = [_detail("陕西历史博物馆", "108.953000,34.220000")]
    assert route_endpoint_compatible("108.953000,34.220000", "陕西历史博物馆(秦汉馆)", records) is False


def test_route_endpoint_compatible_accepts_prebuilt_index():
    index = {"陇县社火广场": "106.872525,34.890975"}
    assert route_endpoint_compatible("106.872525,34.890975", "陇县社火广场", index=index) is True
    assert route_endpoint_compatible("106.872525,34.890975", "宝鸡", index=index) is False


def test_route_endpoint_compatible_alias_conflict_not_bound():
    """逐字同名与带行政区前缀的别名指向不同坐标：仍是歧义，不任选。"""
    records = [_detail("钟楼", "108.948000,34.260000"),
               _detail("洛阳市钟楼", "112.454000,34.619000")]
    index = place_coordinate_index(records)
    assert route_endpoint_compatible("108.948000,34.260000", "钟楼", index=index) is False


def test_ambiguous_name_does_not_leak_through_consistent_alias():
    """同名歧义被排除后，不能经一个恰好指向其中一方的别名绕回绑定。"""
    records = [_detail("钟楼", "108.948000,34.260000"),
               _detail("钟楼", "108.710000,34.330000"),
               _detail("西安市钟楼", "108.948000,34.260000")]
    index = place_coordinate_index(records)
    assert "西安市钟楼" not in index and "钟楼" not in index
    assert route_endpoint_compatible("108.948000,34.260000", "钟楼", index=index) is False


def test_route_endpoint_compatible_admin_prefix_agrees():
    """行政前缀别名与短名指向同一坐标时正常关联。"""
    records = [_detail("宝鸡青铜器博物院", "107.195212,34.347405"),
               _detail("陕西省宝鸡市渭滨区宝鸡青铜器博物院", "107.195212,34.347405")]
    index = place_coordinate_index(records)
    assert route_endpoint_compatible("107.195212,34.347405", "宝鸡青铜器博物院", index=index) is True


def test_route_endpoint_compatible_shared_suffix_museum_not_bound():
    """共享通名「博物馆」的不同场馆不是同一身份，不得借坐标关联。"""
    records = [_detail("宝鸡民俗博物馆", "107.148419,34.353612")]
    assert route_endpoint_compatible("107.148419,34.353612", "社火博物馆", records) is False


class _PagedLister:
    """模拟研究存储：newest-first、单页上限、tool_name/query_text 过滤、offset 分页。"""

    def __init__(self, rows):
        self.rows = list(rows)
        self.calls = []

    def __call__(self, *, tool_name=None, query_text=None, limit=20, offset=0):
        self.calls.append((tool_name, query_text, limit, offset))
        rows = [row for row in self.rows
                if tool_name is None or (row.get("tool_name") or row.get("source")) == tool_name]
        if query_text:
            rows = [row for row in rows if query_text in json.dumps(
                [row.get("query"), row.get("result")], ensure_ascii=False, default=str)]
        return rows[offset:offset + limit]


def _detail_rows(name, location, count):
    return [_detail(name, location) for _ in range(count)]


def test_coordinate_evidence_pages_past_first_page_to_prove_ambiguity():
    """首页只有一个坐标时，必须继续翻页：第二页的同名异地记录决定歧义。"""
    lister = _PagedLister(_detail_rows("钟楼", "108.948000,34.260000", 20)
                          + [_detail("钟楼", "108.710000,34.330000")])
    # 只看首页会误以为唯一（这正是修复前的错误结论）。
    assert place_coordinate_index(lister.rows[:20]) == {"钟楼": "108.948000,34.260000"}
    assert coordinate_for_name(lister, "钟楼") is None
    assert [call[3] for call in lister.calls
            if call[0] == "amap_maps_search_detail"] == [0, 20]


def test_coordinate_evidence_pages_to_exhaustion_when_unique():
    lister = _PagedLister(_detail_rows("社火博物馆", "107.386532,34.355989", 25))
    assert coordinate_for_name(lister, "社火博物馆") == "107.386532,34.355989"
    assert [call[3] for call in lister.calls
            if call[0] == "amap_maps_search_detail"] == [0, 20]


def test_coordinate_evidence_truncation_is_not_treated_as_unique():
    """达到扫描上限仍有更多匹配：不能凭已读页认定唯一。"""
    lister = _PagedLister(_detail_rows("钟楼", "108.948000,34.260000", 60))
    assert coordinate_for_name(lister, "钟楼", max_records=40) is None


def test_coordinate_evidence_keep_filter_does_not_fake_exhaustion():
    """整页被 keep 过滤时仍按原始页长度推进分页。"""
    lister = _PagedLister(_detail_rows("钟楼", "108.948000,34.260000", 39))
    state = {"seen": 0}

    def keep(_row):
        state["seen"] += 1
        return state["seen"] > 20

    assert coordinate_for_name(lister, "钟楼", keep=keep) == "108.948000,34.260000"
    assert [call[3] for call in lister.calls
            if call[0] == "amap_maps_search_detail"] == [0, 20]


def test_place_coordinate_index_indexes_query_and_resolved_names():
    """查询原文与 provider 解析名都进入索引（工作稿可能用其中任一写法）。"""
    records = [{"tool_name": "lookup_travel_location", "query": {"place": "青铜器博物院"},
                "result": {"result": {"location": {
                    "name": "陕西省宝鸡市渭滨区宝鸡青铜器博物院",
                    "longitude": "107.195212", "latitude": "34.347405"}}}}]
    index = place_coordinate_index(records)
    assert index == {"青铜器博物院": "107.195212,34.347405",
                     "陕西省宝鸡市渭滨区宝鸡青铜器博物院": "107.195212,34.347405"}


def test_place_coordinate_index_uses_detail_name_for_id_query():
    """POI 详情按 ID 查询：关联依据是结果里的自然名称，不是查询 ID。"""
    records = [{"tool_name": "amap_maps_search_detail", "query": {"id": "B0MRZX5G4M"},
                "result": {"id": "B0MRZX5G4M", "name": "社火博物馆",
                           "location": "107.386532,34.355989"}}]
    assert place_coordinate_index(records) == {"社火博物馆": "107.386532,34.355989"}


def _exact_location(name="戏楼", longitude="107.1", query="宝鸡市金台区戏楼"):
    return {"source": "lookup_travel_location", "query": {"place": query},
            "result": {"result": {"location": {
                "name": "陕西省宝鸡市金台区" + name, "admin_region": "陕西省宝鸡市金台区",
                "precision": "exact", "source": "provider", "longitude": longitude,
                "latitude": "34.3"}, "capability": {"state": "available"}}}}


def test_compact_city_name_requires_exact_provider_identity():
    row = _exact_location()
    assert coordinate_for_name(_PagedLister([row]), "宝鸡戏楼") == "107.100000,34.300000"
    for name in ("汉中戏楼", "宝鸡戏楼南门", "戏楼广场", "宝鸡", "汉中市宝鸡戏楼",
                 "宝鸡市渭滨区宝鸡戏楼"):
        assert coordinate_for_name(_PagedLister([row]), name) is None
    # 即便查询原文一致，也不能把地铁站、分店或异地查询借给主体。
    for candidate in (_exact_location("戏楼(地铁站)", query="宝鸡戏楼"),
                      _exact_location("戏楼南门", query="宝鸡戏楼"),
                      _exact_location(query="汉中戏楼")):
        expected = candidate["query"]["place"]
        assert coordinate_for_name(_PagedLister([candidate]), expected) is None
    row["provider_verified"] = False
    assert coordinate_for_name(_PagedLister([row]), "宝鸡戏楼") is None


def test_compact_city_name_cannot_bypass_conflict_or_truncation():
    rows = [_exact_location()] * 20
    assert coordinate_for_name(_PagedLister(rows), "宝鸡戏楼", max_records=20) is None
    for conflict in (_exact_location(longitude="107.2"),
                     _detail("宝鸡戏楼", "107.2,34.3"), _detail("戏楼", "107.2,34.3")):
        assert coordinate_for_name(_PagedLister([*rows, conflict]), "宝鸡戏楼") is None

def test_route_address_requires_unique_detail_and_exact_city_and_number():
    name = "民艺展馆"
    address = "陕西省西安市碑林区文艺路25号"
    row = _detail(name, "108.951,34.25")
    row["result"].update(id="A", city="西安市", address="文艺路25号")
    assert route_endpoint_compatible(address, name, [row])
    assert not route_endpoint_compatible(address, name, [])
    assert not route_endpoint_compatible(address, address.replace("25号", "26号"), [row])
    assert route_endpoint_compatible("108.9510,34.2500", "108.951,34.25")
    assert not route_endpoint_compatible(address, name, [dict(row, provider_verified=False)])
    for key, value in (("id", "B"), ("address", "文艺路2号"), ("city", "宝鸡市")):
        other = dict(row, result={**row["result"], key: value})
        assert not route_endpoint_compatible(address, name, [row, other])
    assert not route_endpoint_compatible(address, "陕西省西安市碑林区华山公园", [row])
    assert not route_endpoint_compatible("陕西省宝鸡市渭滨区陈仓老街", "旅馆(宝鸡陈仓老街店)")
