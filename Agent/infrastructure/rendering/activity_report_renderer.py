"""Self-contained HTML projection of a C71 ReportDocument."""

from html import escape

#: 报告模板版本。2026-11-01 起用户可见报告不再渲染「资料依据」内部证据区
#: （证据仍由域层产出并随 artifact 持久化，供审阅/追溯），只保留底部 AI 声明。
TEMPLATE_VERSION = "activity-report-3"

_BASIS_TEXT = {
    "verified_city": "已核实地点归属",
    "structural_identity": "行程身份（地点归属未核实）",
    "mixed": "部分地点归属已核实",
    "unverified": "地点归属未核实",
}

#: 底部声明（用户可见的唯一 AI 提示）。
_DISCLAIMER = "以上内容由 AI 生成，仅供参考；出行前请以官方渠道的最新信息为准。"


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
    return f'''<!doctype html><html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1"><title>{e(document["title"])}</title>
<style>*{{box-sizing:border-box}}body{{margin:0;background:#f7f3e9;color:#302a24;font:16px/1.8 system-ui,sans-serif}}
main{{max-width:960px;margin:auto;padding:40px 24px}}header{{border-top:5px solid #a52b31;padding:24px 0 32px}}
h1{{font-size:34px;line-height:1.4;margin:12px 0}}h2{{font-size:23px}}h3{{font-size:18px;margin:0}}
small,.muted,time,footer{{color:#756958}}small{{font-size:14px;font-weight:400}}section{{background:#fffdf8;padding:24px 28px;margin:24px 0;border:1px solid #e5daca;border-radius:12px}}
ol{{padding:0;list-style:none}}ol>li{{display:flex;gap:24px;border-top:1px solid #eee5d9;padding:20px 0}}time{{flex:0 0 130px;font-size:14px}}
p{{margin:6px 0;white-space:pre-wrap}}.place,.theme{{color:#8e3d34}}.status{{color:#8e3d34;font-size:14px}}.return-line{{color:#5f5142;font-size:14px}}
footer{{font-size:12px;overflow-wrap:anywhere}}@media(max-width:600px){{main{{padding:20px 14px}}section{{padding:18px}}ol>li{{display:block}}h1{{font-size:28px}}}}
@media print{{body{{background:#fff}}main{{max-width:none}}section{{break-inside:avoid;border-radius:0}}}}</style></head>
<body><main><header><span class="status">{state}</span><h1>{e(document["title"])}</h1>
<p>{e(document["overview"])}</p>{return_line}<p class="muted">活动时间、驻留和交通安排为计划建议；预约与演出以有效来源确认为准。</p></header>
{"".join(body)}<section><h2>出发前</h2><ul>{checklist or "<li>按实际出发日期核对预约及交通。</li>"}</ul></section>
<section><h2>待落实事项</h2><ul>{findings or "<li>请关注临时变更。</li>"}</ul></section>
<footer><p>{e(_DISCLAIMER)}</p>行程版本 {e(document["source_revision_id"])} · 模板 {TEMPLATE_VERSION}</footer></main></body></html>'''
