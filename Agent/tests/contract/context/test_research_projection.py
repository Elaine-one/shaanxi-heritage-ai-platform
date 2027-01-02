""" bounded research views keep the raw observation and honest omission metadata."""
from copy import deepcopy
from Agent.domain.research.projection import project_record, encoded


def record(result):
    return dict(record_id="r" * 36, run_id="u" * 36, source="fetch_webpage", queried_at="2026-10-24T01:00:00Z",
        query={"url": "https://example.org/primary"}, result=result)


def test_short_observation_is_preserved_exactly():
    value = record({"text": "短原文", "url": "https://example.org/primary"})
    assert project_record(value) == value


def test_large_page_can_be_read_completely_in_bounded_non_overlapping_pages():
    text = "甲乙丙丁，正文日期与场次。" * 900
    raw = record({"text": text, "url": "https://example.org/primary"})
    original, recovered, offset, pages = deepcopy(raw), "", 0, []
    while True:
        page = project_record(raw, text_offset=offset)
        pages.append(page)
        assert len(encoded(page)) <= 2000
        recovered += page["result"]["text"]
        next_offset = page["projection"]["next_text_offset"]
        # 分页进度的人类可读提示：说明本页范围与总数，
        # 末尾明确"不要继续翻页"；续读页说明"不要回到 0 重读"。
        note = page["projection"]["pagination_note"]
        assert str(offset) in note and str(len(text)) in note
        if next_offset is None:
            assert "已到末尾" in note
            break
        assert "不要回到 0 重读" in note
        assert str(next_offset) in note
        assert next_offset > offset
        offset = next_offset
    assert recovered == text and raw == original and len(pages) > 2


def test_poi_images_never_consume_model_projection_but_stay_in_raw_record():
    raw = record({"items": [{"name": "测试场馆", "address": "公开地址", "photos": ["https://example.org/photo.jpg?" + "x" * 9000]}]})
    result = project_record(raw)
    assert "photo.jpg" not in encoded(result)
    assert result["result"]["items"][0]["name"] == "测试场馆"
    assert result["projection"] == {"omitted_fields": ["photos"], "truncated": True}
    assert raw["result"]["items"][0]["photos"]


def test_large_generic_result_is_labelled_as_an_excerpt_not_a_complete_json_answer():
    result = project_record(record({"items": [{"name": "场馆" * 900} for _ in range(20)]}))
    assert len(encoded(result)) <= 2000
    assert result["projection"]["truncated"]
    assert result["result"]["excerpt_format"] == "partial_json"


def test_heritage_query_projection_keeps_project_ids_when_json_is_truncated():
    """D1：即使查询正文被截断，回读仍能看到该记录覆盖哪些 heritage_id。"""
    raw = record({"ok": True, "count": 2, "items": [
        {"heritage_id": "heritage-19", "name": "凤翔木版年画传习场所",
         "description": "公开介绍" * 1200},
        {"heritage_id": "heritage-2", "name": "宝鸡民间社火博物馆",
         "description": "公开介绍" * 1200},
    ]})
    raw["source"] = "query_heritage"
    result = project_record(raw)
    assert result["heritage_ids"] == ["heritage-19", "heritage-2"]
    assert result["projection"]["truncated"]
    assert len(encoded(result)) <= 2000
    assert raw["result"]["items"][0]["description"].startswith("公开介绍")


def test_large_heritage_query_is_a_structured_index_of_all_projects_not_partial_json():
    raw = record({"ok": True, "count": 3, "items": [
        {"heritage_id": f"heritage-{index}", "name": f"项目{index}",
         "region": "宝鸡市", "category": "传统美术",
         "history": "历史" * 3000, "introduction": "项目介绍" * 3000}
        for index in range(1, 4)]})
    raw["source"] = "query_heritage"
    original = deepcopy(raw)
    result = project_record(raw)
    assert [(item["heritage_id"], item["name"], item["region"])
            for item in result["result"]["items"]] == [
                (f"heritage-{index}", f"项目{index}", "宝鸡市") for index in range(1, 4)]
    assert result["projection"]["view"] == "summary"
    assert "excerpt_format" not in result["result"]
    assert len(encoded(result)) <= 2000 and raw == original


def test_summary_exposes_available_fields_for_one_shot_field_reads():
    """技能让模型先看 summary 的 available_fields 再按名取全文（B2a）。

 该字段必须由投影真实产出；否则模型只能猜字段名，view="fields" 会
 静默返回 missing_fields。图片等私有大字段不得出现在清单里。
 """
    raw = record({"ok": True, "count": 1, "items": [
        {"heritage_id": "heritage-19", "name": "项目", "region": "宝鸡市",
         "introduction": "介绍" * 2000, "features": "特点" * 2000,
         "photos": ["https://example.org/photo.jpg"]},
    ]})
    raw["source"] = "query_heritage"
    projection = project_record(raw)["projection"]
    assert projection["available_fields"] == [
        "features", "heritage_id", "introduction", "name", "region"]
    assert "photos" not in projection["available_fields"]


def test_summary_available_fields_keeps_all_readable_fields():
    """不截断：截断会把 name/region 等排除，误导模型认为不可读。"""
    item = {"heritage_id": "heritage-19", "name": "项目", "region": "宝鸡市",
            "introduction": "介绍" * 1200}
    item.update({f"field{index}": f"内容{index}" for index in range(8)})
    raw = record({"ok": True, "count": 1, "items": [item]})
    raw["source"] = "query_heritage"
    projection = project_record(raw)["projection"]
    assert len(projection["available_fields"]) == 12
    assert {"name", "region", "heritage_id"} <= set(projection["available_fields"])


def test_nested_webpage_can_be_read_as_text_instead_of_json_fragments():
    text = "原始网页正文与联系方式。" * 400
    raw = record({"ok": True, "result": {"text": text, "url": "https://example.org/primary"}})
    recovered, offset = "", 0
    while True:
        page = project_record(raw, text_offset=offset)
        recovered += page["result"]["text"]
        next_offset = page["projection"]["next_text_offset"]
        if next_offset is None:
            break
        assert next_offset > offset
        offset = next_offset
    assert recovered == text


def test_heritage_details_remain_explicitly_readable_from_the_start():
    payload = {"count": 1, "items": [{"heritage_id": "heritage-19", "name": "木版年画",
        "introduction": "项目介绍" * 1000, "history": "完整历史" * 1000}]}
    raw = record(payload)
    raw["source"] = "query_heritage"
    recovered, offset = "", 0
    while True:
        page = project_record(raw, view="text", text_offset=offset)
        recovered += page["result"]["excerpt"]
        offset = page["projection"]["next_text_offset"]
        if offset is None:
            break
    assert __import__("json").loads(recovered) == payload


def test_index_view_is_a_compact_directory_not_full_text():
    raw = record({"text": "正文" * 3000, "url": "https://example.org/primary"})
    result = project_record(raw, view="index")
    assert result["record_id"] == raw["record_id"]
    assert result["source"] == "fetch_webpage"
    assert "正文正文" not in encoded(result)
    assert result["result_summary"]["text_characters"] == 6000
    assert len(encoded(result)) <= 2000


def test_index_view_keeps_amap_open_hours_for_discovery():
    raw = record({"name": "社火博物馆", "address": "人民街",
                  "open_time": "08:30-12:00 14:00-18:00"})
    raw["source"] = "amap_maps_search_detail"
    result = project_record(raw, view="index")
    assert result["result_summary"]["name"] == "社火博物馆"
    assert "08:30-12:00" in result["result_summary"]["open_time"]


def test_index_view_does_not_expose_map_reference_cost():
    """目录视图不能把地图参考消费当成可信价格事实暴露给模型。"""
    raw = record({"name": "社火博物馆", "address": "人民街", "cost": "80",
                  "rating": "4.5", "open_time": "08:30-12:00"})
    raw["source"] = "amap_maps_search_detail"
    result = project_record(raw, view="index")
    assert "cost" not in result["result_summary"]
    assert result["result_summary"]["rating"] == "4.5"
