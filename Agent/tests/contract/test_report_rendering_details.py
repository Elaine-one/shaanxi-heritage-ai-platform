# -*- coding: utf-8 -*-
"""报告交付细节契约：时间状态、文本动线、非遗资料边界、Markdown 列表与裸 URL。

覆盖第五阶段收尾的展示层行为约定；不改动事实、assessment 或规划模型。
"""
from __future__ import annotations

from pathlib import Path

from Agent.domain.research.fact_credibility import (
    UNVERIFIED_INHERITORS_PLACEHOLDER,
    UNVERIFIED_NUMBER_PLACEHOLDER,
    UNVERIFIED_PROTECTION_PLACEHOLDER,
)
from Agent.orchestration.magazine_report import render_magazine_report_html
from Agent.orchestration.professional_report import (
    _movement_list_html,
    _public_markdown,
    render_professional_report_html,
)
from Agent.orchestration.simplified_report import (
    _dedupe_heritage_notes,
    _smart_excerpt,
    build_report_days,
    build_trip_facts,
    parse_commentary,
)

TEMPLATES = (Path(__file__).resolve().parents[2]
             / "infrastructure" / "rendering" / "templates")


def _day_payload(items):
    return {
        "schema_version": 10,
        "requested_days": 1,
        "departure": {"place_id": "西安市", "name": "西安市"},
        "days": [{"day_index": 1, "plan_date": "2026-11-04",
                  "theme": "手作", "items": items}],
    }


def _visit_item(**overrides):
    item = {
        "activity_id": "a1", "kind": "poi", "title": "皮影博物馆",
        "start_time": None, "duration_minutes": 60,
        "place": {"name": "渭南皮影博物馆", "place_id": "p1"},
        "provenance": {"source": "model"},
        "heritage_id": None, "observation_ids": [],
        "route_record_id": None, "origin": None, "destination": None,
        "mode": None,
    }
    item.update(overrides)
    return item


def _transport_item(**overrides):
    item = {
        "activity_id": "t1", "kind": "transport", "title": "前往华州",
        "start_time": None, "duration_minutes": 60,
        "place": None, "provenance": {"source": "model"},
        "heritage_id": None, "observation_ids": [],
        "route_record_id": None,
        "origin": {"name": "西安北站", "place_id": "o1"},
        "destination": {"name": "渭南站", "place_id": "d1"},
        "mode": "rail",
    }
    item.update(overrides)
    return item


def _sections():
    return parse_commentary("## 总览\n概述\n### 第 1 天\n内容", required_days=1)


# ---------------------------------------------------------------------------
# 时间状态四态：scheduled / flex / suggested(time_note) / missing
# ---------------------------------------------------------------------------


def test_time_status_four_states_are_distinguishable():
    payload = _day_payload([
        _transport_item(activity_id="t1", start_time="09:00"),
        _visit_item(activity_id="a1", kind="dining", title="午餐",
                    place={"name": "华州老街面馆", "place_id": "p2"}),
        _transport_item(activity_id="t2",
                        time_note="出发前确认集合时间与上车点"),
        _visit_item(activity_id="a3", title="皮影工坊"),
    ])
    days = build_report_days(payload, [])
    shown = {item["activity_id"]: item for item in days[0]["items"]}
    assert shown["t1"]["time_status"] == "scheduled"
    assert shown["t1"]["time"] == "09:00"
    assert shown["a1"]["time_status"] == "flex"
    assert shown["a1"]["time"] == "灵活"
    assert shown["a1"]["time_label"] == ""
    assert shown["t2"]["time_status"] == "suggested"
    # 时间列只放短标记；完整 time_note 进入条目正文（time_note 字段），
    # 不再塞进窄时间列，也不与「建议」标签叠加成“建议 建议”。
    assert shown["t2"]["time"] == "建议时段"
    assert shown["t2"]["time_label"] == ""
    assert shown["t2"]["time_note"] == "出发前确认集合时间与上车点"
    assert shown["a3"]["time_status"] == "missing"
    assert shown["a3"]["time"] == "时间待补"
    assert shown["a3"]["time_label"] == ""
    for item in days[0]["items"]:
        # 时间缺失只由 time_status/time 呈现一次，warning 不再重复时间状态。
        assert "建议时间未定" not in item["warning"]
        assert "时间未定" not in item["warning"]


def test_time_gap_shown_once_in_rendered_reports():
    payload = _day_payload([
        _transport_item(activity_id="t1", mode="driving"),
        _visit_item(activity_id="a1", title="皮影工坊"),
    ])
    days = build_report_days(payload, [])
    assert any(item["time_status"] == "missing" for item in days[0]["items"])
    html = render_professional_report_html(days, _sections(), title="手册",
                                           meta="", assessment="partial")
    assert "时间待补" in html
    assert "建议时间未定" not in html
    magazine = render_magazine_report_html(days, _sections(), title="杂志",
                                           meta="", assessment="partial")
    assert "时间待补" in magazine
    assert "建议时间未定" not in magazine


def test_long_time_note_renders_in_item_body_not_time_column():
    """超长 time_note（120+ 字）必须整体进入条目正文；时间列只留短标记，
    两套模板都不得出现“建议 建议”，备选区不重复“时间未定”。"""
    note = ("该段为西安北站至华州的城际接驳，建议上午九点前后从西安北站乘高铁出发，"
            "具体车次与座席以 12306 当日放票为准；若改到下午出发，需要同步顺延"
            "皮影工坊与晚餐安排，并预留约一小时缓冲时间，避免当天后续行程整体后移；"
            "返程建议预留半小时取票与安检余量。")
    assert len(note) >= 120
    payload = _day_payload([
        _transport_item(activity_id="t1", time_note=note),
        _visit_item(activity_id="opt1", kind="optional", title="晚间老腔演出",
                    start_time="20:00"),
    ])
    days = build_report_days(payload, [])
    shown = {item["activity_id"]: item for item in days[0]["items"]}
    assert shown["t1"]["time"] == "建议时段"
    assert shown["t1"]["time_note"] == note
    # 备选（inactive）条目不重复时间状态：演出场次未确认只由
    # schedule_note/时间标签表达，不出现“时间未定/建议时间未定”。
    inactive = days[0]["inactive_items"][0]
    assert inactive["time"] == "20:00"
    assert inactive["time_label"] == "建议"
    sections = _sections()
    html = render_professional_report_html(days, sections, title="手册",
                                           meta="", assessment="partial")
    assert '<time>建议时段</time>' in html
    assert f'<p class="schedule-note">{note}</p>' in html
    assert "原计划时间：建议 20:00–21:00（不排入正式时间线）" in html
    magazine = render_magazine_report_html(days, sections, title="杂志",
                                           meta="", assessment="partial")
    assert '<span class="item-time">建议时段</span>' in magazine
    assert f'<span class="item-note">{note}</span>' in magazine
    assert "不排入正式时间线" in magazine
    for rendered in (html, magazine):
        assert "建议 建议" not in rendered
        assert "时间未定" not in rendered
        assert note in rendered


# ---------------------------------------------------------------------------
# 精确坐标不足：不再画装饰性路线 SVG，改为文本动线
# ---------------------------------------------------------------------------


def _movement_days():
    return [{
        "day": 1, "date": "2026-11-04",
        "display_title": "西安出发 · 抵达华州", "theme": "手作",
        "items": [
            {"kind": "poi", "kind_cn": "地点", "title": "皮影博物馆",
             "place": "渭南皮影博物馆", "time": "09:00", "time_label": "",
             "time_status": "scheduled", "end_time": "", "route": "",
             "warning": "", "schedule_note": "", "optional": False,
             "executable": True},
            {"kind": "dining", "kind_cn": "餐饮", "title": "午餐",
             "place": "华州老街面馆", "time": "灵活", "time_label": "",
             "time_status": "flex", "end_time": "", "route": "",
             "warning": "", "schedule_note": "", "optional": False,
             "executable": True},
        ],
        "inactive_items": [],
    }]


def _single_place_facts():
    return {"places": {"渭南皮影博物馆": {
        "name": "渭南皮影博物馆", "longitude": 109.77, "latitude": 34.51,
        "precision": "exact"}}}


def test_single_coordinate_falls_back_to_text_movement_not_svg():
    facts = _single_place_facts()
    html = render_professional_report_html(
        _movement_days(), _sections(), title="手册", meta="",
        assessment="complete", facts=facts)
    assert "<svg" not in html
    assert "movement-list" in html
    assert "华州老街面馆" in html
    assert "坐标/位置待核实，出发前用地图确认" in html
    # 已定位的地点仍保留地图跳转链接。
    assert "uri.amap.com/marker" in html
    magazine = render_magazine_report_html(
        _movement_days(), _sections(), title="杂志", meta="",
        assessment="complete", facts=facts)
    assert magazine.count("<svg") == 1  # 仅封面装饰保留 SVG
    assert "movement-list" in magazine
    assert "坐标/位置待核实，出发前用地图确认" in magazine


def test_movement_list_marks_unmeasured_legs_and_avoids_fixed_width():
    movement = _movement_list_html(_movement_days(),
                                   _single_place_facts()["places"])
    assert "movement-list" in movement
    assert "华州老街面馆" in movement
    assert "坐标/位置待核实，出发前用地图确认" in movement
    assert "uri.amap.com/marker" in movement
    # 390px 端不靠固定像素宽度排版，也不引入外部图片资源。
    assert "width:" not in movement
    assert "<img" not in movement


def test_project_profiles_are_excluded_from_both_travel_styles():
    facts = {"heritage": [{
        "heritage_id": "h1", "name": "华州皮影", "level": "国家级",
        "batch": "第一批", "category": "传统戏剧", "region": "渭南市",
        "protection_unit": "", "source": "knowledge_graph",
        "notes": [{"label": "项目简介",
                   "text": "https://example.com/very/long/unbroken/evidence/path"
                           "用于验证无空格长文本的换行口径"}],
    }]}
    for render in (render_professional_report_html, render_magazine_report_html):
        html = render([{"day": 1, "date": "2026-12-26", "items": [], "inactive_items": []}],
                      _sections(), title="手册", meta="", assessment="complete", facts=facts)
        assert "非遗项目资料" not in html and "heritage-card" not in html
        assert "项目简介" not in html and "example.com/very/long" not in html
        assert "国家级" not in html and "第一批" not in html


# ---------------------------------------------------------------------------
# 非遗资料边界：去重、摘录安全边界
# ---------------------------------------------------------------------------


def test_heritage_note_dedupe_keeps_longer_variant_across_labels():
    notes = [
        {"label": "历史渊源",
         "text": "相传华州皮影起源于汉代，成熟于明清，流行于关中东部。"},
        {"label": "基本内容与特征",
         "text": "相传华州皮影起源于汉代，成熟于明清，"},
    ]
    kept = _dedupe_heritage_notes(notes)
    assert len(kept) == 1
    assert kept[0]["label"] == "历史渊源"
    assert kept[0]["text"].endswith("关中东部。")


def test_heritage_facts_dedupe_cross_label_without_exporting_background():
    graph_record = {
        "record_id": "rg1", "source": "heritage_knowledge_graph",
        "result": {"items": [{
            "heritage_id": "h1", "name": "华州皮影", "level": "国家级",
            "batch": "第一批", "category": "传统戏剧", "region": "渭南市",
            "introduction": "华州皮影是陕西东部的传统皮影戏。",
            "features": "雕刻精细，推皮走刀，一动连台，影人结构分十一大件。",
            "history": "相传起源于汉代，成熟于明清。",
        }]},
    }
    rag_record = {
        "record_id": "rr1", "source": "rag_retrieval",
        "result": {"evidence": [{
            "heritage_id": "h1", "title": "华州皮影",
            "content": "《华州皮影》【基本内容与特征】"
                       "雕刻精细，推皮走刀，一动连台，影人结构分十一大件。",
        }]},
    }
    payload = _day_payload([
        _visit_item(activity_id="a1", kind="heritage", heritage_id="h1",
                    place={"name": "华州皮影传习所", "place_id": "p1"})])
    facts = build_trip_facts(payload, [graph_record, rag_record])
    rows = facts["heritage"]
    assert len(rows) == 1 and rows[0]["name"] == "华州皮影"
    labels = [note["label"] for note in rows[0]["notes"]]
    texts = [note["text"] for note in rows[0]["notes"]]
    # 图谱与 RAG 的同一段正文换标签也不重复展示。
    assert texts.count("雕刻精细，推皮走刀，一动连台，影人结构分十一大件。") == 1
    assert "基本内容与特征" not in labels
    html = render_professional_report_html(
        build_report_days(payload, [graph_record, rag_record]), _sections(),
        title="手册", meta="", assessment="complete", facts=facts)
    assert "非遗项目资料" not in html and "雕刻精细" not in html
    assert "华州皮影传习所" in html
    assert "heritage-eyebrow" not in html
    magazine = render_magazine_report_html(
        build_report_days(payload, [graph_record, rag_record]), _sections(),
        title="杂志", meta="", assessment="complete", facts=facts)
    assert "非遗项目资料" not in magazine and "雕刻精细" not in magazine
    assert "华州皮影传习所" in magazine
    assert "heritage-eyebrow" not in magazine


def test_smart_excerpt_keeps_sentence_boundaries_and_never_splits_words():
    long_chinese = "第一句。" * 60
    cut = _smart_excerpt(long_chinese, 140)
    assert len(cut) == 141
    assert cut.endswith("。…")
    # 句号边界紧邻长英文连续段（URL）：URL 内部的句点不算合法截点，
    # 只能在段首之前截断，绝不切出半个 URL。
    prefix = "前半段说明。" * 12
    url_text = prefix + "详见https://example.com/" + "p" * 300
    cut_before_url = _smart_excerpt(url_text, 140)
    assert cut_before_url == prefix + "详见…"
    assert "https" not in cut_before_url
    # 整段超长 URL 且段前无句读边界：退化为段首之前的安全截断，输出有界，
    # 不切出半个 URL，也不再把远超 limit 的全文当作摘录返回。
    url_only = "参考 https://example.com/" + "p" * 300
    bounded = _smart_excerpt(url_only, 140)
    assert bounded == "参考…"
    assert "https" not in bounded
    # 无标点时按空格边界回退，英文单词保持完整。
    word_text = ("说明文字。" * 8 + " antidisestablishmentarianism "
                 + "后续内容" * 40)
    word_cut = _smart_excerpt(word_text, 140)
    assert word_cut.startswith("说明文字。")
    assert word_cut.endswith("antidisestablishmentarianism…")


def test_smart_excerpt_stays_bounded_without_safe_boundary():
    """窗口内不存在完全平衡的安全边界（未闭合引号/括号、整段超长 URL）
    时，摘录也必须有界（≤ limit + 省略号），不得返回全文。"""
    # 未闭合引号贯穿整段：退化到窗口内最后的句号边界，仍在引号内但不在
    # 词句中间截断，且长度有界。
    unclosed_quote = "“" + "第一段说明。" * 60
    cut_quote = _smart_excerpt(unclosed_quote, 140)
    assert cut_quote.startswith("“")
    assert cut_quote.endswith("…")
    assert len(cut_quote) <= 141
    assert cut_quote.count("第一段说明。") >= 10
    # 未闭合括号同理。
    unclosed_paren = "（详见" + "补充说明内容。" * 60
    cut_paren = _smart_excerpt(unclosed_paren, 140)
    assert cut_paren.startswith("（详见")
    assert cut_paren.endswith("…")
    assert len(cut_paren) <= 141
    # 从头就是超长无空格 URL：无法在段前截断，按 limit 硬截并加省略号，
    # 长度仍有界。
    url_from_start = "https://example.com/" + "p" * 300 + "尾"
    cut_url = _smart_excerpt(url_from_start, 140)
    assert cut_url.startswith("https://example.com/")
    assert len(cut_url) <= 141
    # 正常长句不受退化路径影响：仍在句号边界截断，输出不超过 limit+1。
    normal = "这一句完全正常。" * 60
    cut_normal = _smart_excerpt(normal, 140)
    assert cut_normal.endswith("。…")
    assert len(cut_normal) <= 141


# ---------------------------------------------------------------------------
# Markdown 列表空行与裸 URL 链接化
# ---------------------------------------------------------------------------


def test_markdown_breaks_lists_after_bold_titles_and_keeps_tables_fences():
    listed = _public_markdown("**目前可估算的支出**\n- 门票 60 元\n- 餐饮 30 元")
    assert "<ul>" in listed
    assert "<li>门票 60 元</li>" in listed
    ordered = _public_markdown("出发前：\n1. 核对预约\n2. 查天气")
    assert "<ol>" in ordered and "<li>核对预约</li>" in ordered
    table = _public_markdown(
        "| 项 | 价 |\n| --- | --- |\n| 门票 | 60 |\n- 待确认项")
    assert "<table>" in table
    # 表格后紧跟的列表也要生成 <ul>，不能被吸进表格单元格。
    assert "<li>待确认项</li>" in table
    fenced = _public_markdown("说明：\n```\n- 不是列表\n```")
    assert "<li>" not in fenced and "- 不是列表" in fenced
    spaced = _public_markdown("**标题**\n\n- 项")
    assert "<li>项</li>" in spaced


def test_bare_urls_become_links_without_trailing_punct_or_fake_targets():
    linked = _public_markdown("详情见 https://example.com/page?utm=1。")
    assert 'href="https://example.com/page?utm=1"' in linked
    assert "</a>。" in linked
    amp = _public_markdown("预约 https://example.com/a?x=1&y=2 完成")
    assert 'href="https://example.com/a?x=1&amp;y=2"' in amp
    cjk = _public_markdown("详见https://example.com/x，仅供参考。")
    assert 'href="https://example.com/x"' in cjk
    assert "</a>，仅供参考。" in cjk
    # 以省略号结尾的截断 URL 无法还原完整地址：保留原文，不伪造链接目标。
    truncated = _public_markdown("来源 https://example.com/art...（完整地址待补）")
    assert "<a " not in truncated
    assert "https://example.com/art..." in truncated
    # 代码块内不做链接化。
    code = _public_markdown("示例：\n\n    https://example.com/in-code\n")
    assert "href=" not in code
    assert "https://example.com/in-code" in code


# ---------------------------------------------------------------------------
# 非遗未核验字段降级（fact_credibility 接入）
# ---------------------------------------------------------------------------


def test_unverified_heritage_values_redacted_inside_note_texts():
    graph_record = {
        "record_id": "rg1", "source": "heritage_knowledge_graph",
        "result": {"items": [{
            "heritage_id": "h9", "name": "某皮影戏", "level": "省级",
            "features": "该剧种编号 Ⅷ-42，保护单位：某县文化馆，"
                        "代表性传承人：张三。",
        }]},
    }
    payload = _day_payload([
        _visit_item(activity_id="a1", kind="heritage", heritage_id="h9",
                    place={"name": "某传习所", "place_id": "p1"})])
    facts = build_trip_facts(payload, [graph_record])
    notes_text = "".join(note["text"] for note in facts["heritage"][0]["notes"])
    assert "Ⅷ-42" not in notes_text
    assert "某县文化馆" not in notes_text
    assert "张三" not in notes_text
    assert UNVERIFIED_NUMBER_PLACEHOLDER in notes_text
    assert UNVERIFIED_PROTECTION_PLACEHOLDER in notes_text
    assert UNVERIFIED_INHERITORS_PLACEHOLDER in notes_text
    html = render_professional_report_html(
        build_report_days(payload, [graph_record]), _sections(),
        title="手册", meta="", assessment="complete", facts=facts)
    assert "张三" not in html
    assert "heritage-caveat" not in html and "非遗项目资料" not in html


def test_rag_protection_unit_placeholder_keeps_field_empty():
    rag_record = {
        "record_id": "rr1", "source": "rag_retrieval",
        "result": {"evidence": [{
            "heritage_id": "h9", "title": "某皮影戏",
            "content": "《某皮影戏》 级别：省级｜保护单位：某县文化馆｜批次：第一批",
        }]},
    }
    payload = _day_payload([
        _visit_item(activity_id="a1", kind="heritage", heritage_id="h9",
                    place={"name": "某传习所", "place_id": "p1"})])
    facts = build_trip_facts(payload, [rag_record])
    row = facts["heritage"][0]
    assert row["level"] == "省级"
    # 未核验占位不当真实单位展示；说明保留在摘录里。
    assert row["protection_unit"] == ""
    notes_text = "".join(note["text"] for note in row["notes"])
    assert UNVERIFIED_PROTECTION_PLACEHOLDER in notes_text
    html = render_professional_report_html(
        build_report_days(payload, [rag_record]), _sections(),
        title="手册", meta="", assessment="complete", facts=facts)
    assert "某县文化馆" not in html


def test_graph_protection_unit_placeholder_is_blank_and_profile_not_exported():
    graph_record = {
        "record_id": "rg1", "source": "heritage_knowledge_graph",
        "result": {"items": [{
            "heritage_id": "h9", "name": "某皮影戏", "level": "省级",
            "protection_unit": UNVERIFIED_PROTECTION_PLACEHOLDER,
        }]},
    }
    payload = _day_payload([
        _visit_item(activity_id="a1", kind="heritage", heritage_id="h9",
                    place={"name": "某传习所", "place_id": "p1"})])
    facts = build_trip_facts(payload, [graph_record])
    assert facts["heritage"][0]["protection_unit"] == ""
    html = render_professional_report_html(
        build_report_days(payload, [graph_record]), _sections(),
        title="手册", meta="", assessment="complete", facts=facts)
    assert UNVERIFIED_PROTECTION_PLACEHOLDER not in html
    assert "heritage-caveat" not in html and "非遗项目资料" not in html


def test_legacy_graph_bare_values_redacted_by_field_name():
    """旧研究记录的整值字段可能是裸值（无「保护单位：」前缀）：
    文本正则识别不到，必须按字段名直接降级，报告不复述旧记录值。"""
    graph_record = {
        "record_id": "rg1", "source": "query_heritage_graph",
        "result": {"items": [{
            "heritage_id": "h9", "name": "某皮影戏", "level": "省级",
            "protection_unit": "某市文化馆",
            "inheritors": "张三、李四",
        }]},
    }
    payload = _day_payload([
        _visit_item(activity_id="a1", kind="heritage", heritage_id="h9",
                    place={"name": "某传习所", "place_id": "p1"})])
    facts = build_trip_facts(payload, [graph_record])
    row = facts["heritage"][0]
    assert row["protection_unit"] == ""
    notes_text = "".join(note["text"] for note in row["notes"])
    assert "张三、李四" not in notes_text
    assert UNVERIFIED_INHERITORS_PLACEHOLDER in notes_text
    html = render_professional_report_html(
        build_report_days(payload, [graph_record]), _sections(),
        title="手册", meta="", assessment="complete", facts=facts)
    assert "某市文化馆" not in html
    assert "张三" not in html
    assert "heritage-caveat" not in html and "非遗项目资料" not in html


# ---------------------------------------------------------------------------
# 移动端/打印 CSS 登记（390px 断言级检查；浏览器实测未覆盖）
# ---------------------------------------------------------------------------


def test_magazine_heritage_and_movement_css_support_mobile_and_print():
    template = (TEMPLATES / "magazine_report.html").read_text(encoding="utf-8")
    assert ".heritage-card" not in template and ".heritage-notes" not in template
    name_rule = template.split(".movement-list .atlas-name{", 1)[1].split("}", 1)[0]
    assert "overflow-wrap:anywhere" in name_rule
    # 动线日期头的圆点与日期必须有样式，且不引用未定义的 CSS 变量。
    dot_rule = template.split(".movement-list .atlas-day-dot{", 1)[1].split("}", 1)[0]
    assert "border-radius:50%" in dot_rule and "var(--atlas-color" in dot_rule
    date_rule = template.split(
        ".movement-list .atlas-day-date{", 1)[1].split("}", 1)[0]
    assert "margin-left:auto" in date_rule and "white-space:nowrap" in date_rule
    assert "var(--ink-soft)" not in template
    print_block = template.split("@media print{", 1)[1]
    assert ".heritage-card" not in print_block
    movement_print = print_block.split(
        ".movement-list .atlas-day{", 1)[1].split("}", 1)[0]
    assert "break-inside:avoid" in movement_print
    assert "page-break-inside:avoid" in movement_print
    # 打印样式同步收缩圆点与日期字号，保持 A4 版面不溢出。
    dot_print = print_block.split(
        ".movement-list .atlas-day-dot{", 1)[1].split("}", 1)[0]
    assert "mm" in dot_print
    date_print = print_block.split(
        ".movement-list .atlas-day-date{", 1)[1].split("}", 1)[0]
    assert "pt" in date_print


def test_professional_print_keeps_footer_with_preparation():
    css = (TEMPLATES / "professional_report.html").read_text(encoding="utf-8").split("@media print{")[1]
    assert ".system-note,.footer{break-before:avoid}" in css
    assert "#prepare,.system-note{break-after:avoid}" in css


def test_professional_movement_css_supports_mobile_and_print():
    template = (TEMPLATES / "professional_report.html").read_text(
        encoding="utf-8")
    hint = template.split(".movement-list .atlas-hint{", 1)[1].split("}", 1)[0]
    assert "white-space:normal" in hint and "overflow-wrap:anywhere" in hint
    assert ".heritage-card" not in template and ".heritage-facts" not in template
    print_block = template.split("@media print{", 1)[1]
    movement_print = print_block.split(
        ".movement-list .atlas-day{", 1)[1].split("}", 1)[0]
    assert "break-inside:avoid" in movement_print
    assert "page-break-inside:avoid" in movement_print
