"""Self-contained HTML projection of a C71 ReportDocument."""
from html import escape

TEMPLATE_VERSION = "activity-report-2"

_BASIS_TEXT = {
    "verified_city": "已核实地点归属",
    "structural_identity": "行程身份（地点归属未核实）",
    "mixed": "部分地点归属已核实",
    "unverified": "地点归属未核实",
}

#: 主张类型 → 这句引用到底在证明什么。计划事实与外部事实必须分开。
_CLAIM_BASIS = {
    "heritage_identity": "非遗项目身份",
    "knowledge": "知识性介绍",
    "performance": "演出场次",
    "opening": "开放信息",
    "ticket_price": "票价",
    "weather": "天气",
    "external_fact": "外部事实",
    "plan_date": "计划日期",
    "plan_time": "计划时刻",
    "plan_schedule": "活动安排",
    "plan_transport": "计划交通",
    "plan_return": "计划返程",
    "activity_change": "版本变更",
}
_CHANGE_TEXT = {"removed": "已移除", "added": "新增", "modified": "已修改",
                "moved": "已移动", "replaced": "已替换"}
_VERIFIED_TEXT = {
    "activity_present": "当前行程包含该活动",
    "planned_date": "计划日期",
    "planned_start_time": "计划开始时刻",
    "planned_minutes": "计划时长（分钟）",
    "planned_origin_destination": "计划起终点",
    "mode": "交通方式",
    "bound_route_measurement": "已绑定实测路线",
    "return_day": "返程日",
    "return_basis": "返程归属依据",
    "final_return_activity": "最终返程活动",
    "baseline.removed": "基线移除",
    "baseline.added": "基线新增",
    "baseline.modified": "基线修改",
    "baseline.moved": "基线移动",
    "field": "变更字段",
    "quote_field": "原文命中字段",
}
_PLAN_FACT_NOTE = "以上只证明当前行程中的计划安排，不代表外部现实已核实"
_EXTERNAL_NOTE = "以上原文仅支持所列结论，不扩大到其他事实"


def _verified_text(values):
    labels = []
    for value in values or ():
        head, _, tail = str(value).partition(":")
        labels.append(_VERIFIED_TEXT.get(head, head) + (f"：{tail}" if tail else ""))
    return "、".join(labels)


def _return_line(document, e):
    fact = document.get("return_fact") or {}
    status = fact.get("status")
    if not fact or status == "not_required":
        return ""
    target = e(fact.get("target") or "出发地")
    basis = e(_BASIS_TEXT.get(fact.get("basis"), "地点归属未核实"))
    if status == "known":
        return f'<p class="return-line">返程：第 {e(fact.get("day_index"))} 天返回{target}（依据：{basis}）</p>'
    if status == "ambiguous":
        places = "、".join(sorted({str(row.get("place") or "未知地点")
                                  for row in (fact.get("ambiguous_days")
                                              or fact.get("unverified_days")
                                              or ())}))[:160]
        return (f'<p class="return-line">返程：日期待核实（{e(places or "部分地点")}'
                '的城市归属未确认）</p>')
    if status == "unclosed":
        return f'<p class="return-line">返程：尚未返回{target}（最后一次行程仍在途中）</p>'
    return f'<p class="return-line">返程：尚未安排明确返程（目标：{target}）</p>'


def _evidence_section(document, e):
    titles = {item["activity_id"]: item["title"]
              for day in document["days"] for item in day["items"]}
    rows = []
    for claim in document.get("evidence") or ():
        title = (claim.get("activity_title") or titles.get(claim.get("activity_id"))
                 or claim.get("activity_id") or "相关安排")
        day_index = claim.get("day_index")
        where = f"第 {day_index} 天 · " if day_index is not None else ""
        header = f'<strong>{e(where)}{e(title)}</strong>'
        if claim.get("claim"):
            header += f'：{e(claim["claim"])}'
        basis = _CLAIM_BASIS.get(claim.get("basis"), "")
        proof = claim.get("proof")
        if proof == "quote":
            excerpt = claim.get("excerpt") or claim.get("quote") or ""
            source = claim.get("source") or "研究记录"
            record = claim.get("record_id")
            field = claim.get("field")
            meta = " · ".join(value for value in (
                f"来源：{e(source)}", f"记录：{e(record)}" if record else "",
                f"字段：{e(field)}" if field else "",
                f"结论类型：{e(basis)}" if basis else "") if value)
            rows.append(f'<li>{header}<blockquote>{e(excerpt)}</blockquote>'
                        f'<p class="muted">{meta}</p></li>')
        elif proof == "record":
            # 结构化记录事实：服务端已按记录字段核验（天气窗口/非遗身份）。
            excerpt = claim.get("excerpt") or ""
            source = claim.get("source") or "资料库"
            record = claim.get("record_id")
            status = claim.get("information_status")
            needs_confirm = bool(claim.get("needs_confirmation"))
            meta_bits = [f"依据：{e(source)}", f"记录：{e(record)}" if record else "",
                         f"结论类型：{e(basis)}" if basis else "",
                         "状态：待确认" if needs_confirm
                         else (f"状态：{e(status)}" if status else "")]
            meta = " · ".join(value for value in meta_bits if value)
            note = ("；该日期超出可靠预报期，只能作为待确认参考" if needs_confirm else "")
            rows.append(f'<li>{header}<blockquote>{e(excerpt)}</blockquote>'
                        f'<p class="muted">{meta}{e(note)}</p></li>')
        elif proof == "baseline":
            detected = claim.get("detected_change") or claim.get("change")
            label = _CHANGE_TEXT.get(detected, "已变更")
            related = claim.get("related_title") or claim.get("related_activity_id")
            extra = f'，替换为{e(related)}' if claim.get("change") == "replaced" and related else ""
            rows.append(f'<li>{header}<p class="muted">依据：服务端版本差异'
                        f'（{e(label)}{extra}；只证明版本变更，不证明演出或开放真实）</p></li>')
        else:
            verified = _verified_text(claim.get("verified"))
            detail = f'（{e(verified)}）' if verified else ''
            rows.append(f'<li>{header}<p class="muted">依据：行程计划事实{detail}；'
                        f'{e(_PLAN_FACT_NOTE)}</p></li>')
    if not rows:
        return ('<section><h2>资料依据</h2><p class="muted">本报告未附外部资料引用；'
                '知识性描述以现场、官方渠道或有效来源为准。</p></section>')
    footer = ""
    if any(claim.get("proof") == "quote" for claim in document.get("evidence") or ()):
        footer = f'<p class="muted">{e(_EXTERNAL_NOTE)}。</p>'
    return ('<section><h2>资料依据</h2><ol class="evidence">'
            + "".join(rows) + f'</ol>{footer}</section>')


def render_activity_report(document: dict, *, assessment: str) -> str:
    e = lambda value: escape(str(value or ""), quote=True)
    body = []
    for day in document["days"]:
        items = []
        for item in day["items"]:
            timing = "—".join(filter(None, (item["start_time"], item["end_time"]))) or "灵活安排"
            location = item["place"]["name"] if item["place"] else ""
            if item["kind"] == "transport":
                location = item["origin"]["name"] + " → " + item["destination"]["name"]
            route = item["route"]
            measurement = ""
            if route:
                distance = f'{route["distance_km"]} 公里' if route["distance_km"] is not None else "距离待核实"
                minutes = f'{route["measured_minutes"]} 分钟' if route["measured_minutes"] is not None else "时长待核实"
                measurement = f'<p class="muted">路线估算：{e(distance)} · {e(minutes)}</p>'
            elif item["kind"] == "transport":
                measurement = '<p class="muted">交通为计划建议，路线测量待补充。</p>'
            notes = ""
            if item["insight"]:
                notes += f'<p><strong>看点</strong>：{e(item["insight"])}</p>'
            if item["tips"]:
                notes += f'<p><strong>建议</strong>：{e(item["tips"])}</p>'
            items.append(f'<li><time>{e(timing)}</time><div><h3>{e(item["title"])}</h3>'
                         f'<p class="place">{e(location)}</p>{measurement}{notes}</div></li>')
        body.append(f'<section><h2>第 {day["day_index"]} 天 <small>{e(day["date"])}</small></h2>'
                    f'<p class="theme">{e(day["theme"])}</p><ol>{"".join(items)}</ol></section>')
    checklist = "".join(f'<li><strong>{e(item["timing"])}</strong> {e(item["action"])}'
                        f'<p>{e(item["channel"])}</p></li>' for item in document["checklist"])
    findings = "".join(f'<li>{e(item["message"])}</li>' for item in document["findings"])
    state = {"complete": "已保存", "partial": "已保存 · 部分安排待落实",
             "needs_decision": "已保存 · 需要讨论取舍"}[assessment]
    return_line = _return_line(document, e)
    evidence = _evidence_section(document, e)
    return f'''<!doctype html><html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1"><title>{e(document["title"])}</title>
<style>*{{box-sizing:border-box}}body{{margin:0;background:#f7f3e9;color:#302a24;font:16px/1.8 system-ui,sans-serif}}
main{{max-width:960px;margin:auto;padding:40px 24px}}header{{border-top:5px solid #a52b31;padding:24px 0 32px}}
h1{{font-size:34px;line-height:1.4;margin:12px 0}}h2{{font-size:23px}}h3{{font-size:18px;margin:0}}
small,.muted,time,footer{{color:#756958}}small{{font-size:14px;font-weight:400}}section{{background:#fffdf8;padding:24px 28px;margin:24px 0;border:1px solid #e5daca;border-radius:12px}}
ol{{padding:0;list-style:none}}ol>li{{display:flex;gap:24px;border-top:1px solid #eee5d9;padding:20px 0}}time{{flex:0 0 130px;font-size:14px}}
ol.evidence>li{{display:block}}blockquote{{margin:10px 0 4px;padding:10px 14px;border-left:3px solid #a52b31;background:#fbf6ec;white-space:pre-wrap}}
p{{margin:6px 0;white-space:pre-wrap}}.place,.theme{{color:#8e3d34}}.status{{color:#8e3d34;font-size:14px}}.return-line{{color:#5f5142;font-size:14px}}
footer{{font-size:12px;overflow-wrap:anywhere}}@media(max-width:600px){{main{{padding:20px 14px}}section{{padding:18px}}ol>li{{display:block}}h1{{font-size:28px}}}}
@media print{{body{{background:#fff}}main{{max-width:none}}section{{break-inside:avoid;border-radius:0}}}}</style></head>
<body><main><header><span class="status">{state}</span><h1>{e(document["title"])}</h1>
<p>{e(document["overview"])}</p>{return_line}<p class="muted">活动时间、驻留和交通安排为计划建议；预约与演出以有效来源确认为准。</p></header>
{"".join(body)}{evidence}<section><h2>出发前</h2><ul>{checklist or "<li>按实际出发日期核对预约及交通。</li>"}</ul></section>
<section><h2>待落实事项</h2><ul>{findings or "<li>请关注临时变更。</li>"}</ul></section>
<footer>行程版本 {e(document["source_revision_id"])} · 模板 {TEMPLATE_VERSION}</footer></main></body></html>'''
