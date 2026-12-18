# -*- coding: utf-8 -*-
"""坐标与地点身份的关联判定（路线端点 ↔ POI 详情/地点解析）。"""
from Agent.domain.itinerary.place_identity import place_relation
from Agent.domain.research.usability import place_coordinate_index, route_endpoint_compatible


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
