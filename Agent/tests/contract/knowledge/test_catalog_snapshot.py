"""Public catalog integration contracts. Fixtures here are synthetic."""
import pytest

from Agent.infrastructure.knowledge_graph.project_reader import location_from_row
from Agent.orchestration.report.professional_report import _amap_marker_url, _amap_navigation_url


@pytest.mark.parametrize("unsafe", [
    {"precision": "approximate"}, {"navigation": False}, {"coordinate_system": "WGS84"},
    {"longitude": True}, {"latitude": False}, {"longitude": 10 ** 400},
])
def test_reference_points_do_not_create_navigation_or_project_distance(unsafe):
    exact = dict(id=4, name="示例", region="甲地", longitude=108.3, latitude=34.6,
                 navigation=True, precision="exact", coordinate_system="GCJ-02")
    reference = {**exact, **unsafe}
    assert location_from_row(exact).longitude == "108.3"
    assert location_from_row(reference).longitude is None
    assert not _amap_navigation_url(reference, exact, "walking")
    assert not _amap_marker_url(reference)
    assert _amap_navigation_url(exact, exact, "walking")


def test_report_navigation_requires_known_coordinate_origin():
    from types import SimpleNamespace

    from Agent.orchestration.report.simplified_report import _place_coordinates

    site = SimpleNamespace(name="样例展馆")
    day = SimpleNamespace(items=[SimpleNamespace(kind="poi", place=site)])
    plan = SimpleNamespace(days=[day])

    def points(provider, **fields):
        location = dict(name=site.name, longitude=108.3, latitude=34.6, precision="exact")
        record = {"source": "lookup_travel_location",
                  "result": {"location": {**location, **fields}, "capability": {"provider": provider}}}
        return _place_coordinates(plan, {"r": record}, {})

    assert not points("other")
    assert not points("amap_geocoding", coordinate_system="WGS84")
    assert not points("amap_geocoding", navigation=False)
    assert not points("amap_geocoding", precision="region")
    assert not points("amap_geocoding", longitude=True)
    assert not points("amap_geocoding", latitude=10 ** 400)
    assert points("amap_geocoding")[site.name]["coordinate_system"] == "GCJ-02"
    assert points("other", coordinate_system="GCJ-02", navigation=True)[site.name]["navigation"]
