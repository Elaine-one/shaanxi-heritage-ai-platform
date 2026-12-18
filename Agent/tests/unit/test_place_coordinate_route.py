# -*- coding: utf-8 -*-
import pytest

from Agent.domain.itinerary.place_identity import place_relation, same_route_endpoint
from Agent.domain.research.usability import place_coordinate_index, route_endpoint_compatible


def test_place_relation_coordinates_exact_only():
    assert place_relation("108.872525,34.890975", "108.872525,34.890975") == "same"
    assert place_relation("108.872525,34.890975", "108.900000,34.900000") == "different"
    assert place_relation("108.872525,34.890975", "陇县社火广场") == "unknown"


def test_place_coordinate_index_ambiguous_excluded():
    records = [
        {"tool_name": "amap_maps_search_detail",
         "result": {"name": "钟楼", "location": "108.948,34.260"}},
        {"tool_name": "amap_maps_search_detail",
         "result": {"name": "钟楼", "location": "108.710,34.330"}},
    ]
    index = place_coordinate_index(records)
    assert "钟楼" not in index


def test_place_coordinate_index_single_coord():
    records = [
        {"tool_name": "amap_maps_search_detail",
         "result": {"name": "陇县社火广场", "location": "106.872525,34.890975"}},
    ]
    index = place_coordinate_index(records)
    assert index["陇县社火广场"] == "106.872525,34.890975"


def test_route_endpoint_compatible_coord_to_verified_name():
    records = [
        {"tool_name": "amap_maps_search_detail",
         "result": {"name": "陇县社火广场", "location": "106.872525,34.890975"}},
    ]
    assert route_endpoint_compatible("106.872525,34.890975", "陇县社火广场", records) is True
    assert route_endpoint_compatible("106.872525,34.890975", "宝鸡青铜器博物院", records) is False


def test_route_endpoint_compatible_name_to_coord():
    records = [
        {"tool_name": "amap_maps_search_detail",
         "result": {"name": "陇县社火广场", "location": "106.872525,34.890975"}},
    ]
    assert route_endpoint_compatible("陇县社火广场", "106.872525,34.890975", records) is True


def test_route_endpoint_compatible_no_records_false():
    assert route_endpoint_compatible("106.872525,34.890975", "陇县社火广场", None) is False
