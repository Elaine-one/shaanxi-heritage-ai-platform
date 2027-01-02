"""Bounded model view, separate from immutable full research observations."""
import json
from Agent.core.contracts.immutable import unfreeze_json
from Agent.domain.research.freshness import record_freshness

IMAGE_FIELDS = {"photos", "images", "image", "image_urls", "photo", "pictures", "icon", "image_ref"}
# 完整上游原文只供审计，进模型视图会让投影预算失效。
_PRIVATE_FIELDS = IMAGE_FIELDS | {"full_result"}
#: 非遗项目查询/图谱来源名（历史记录仍可能携带 query_heritage）。
_HERITAGE_SOURCE_NAMES = frozenset({
    "query_heritage_graph", "search_heritage_knowledge", "query_heritage",
})


def encoded(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), default=str)


def heritage_ids(value):
    """项目身份集合（仅用于理解"这条查询覆盖哪些 heritage_id"）。

    不改变来源语义：记录仍然只是查询证据，不因出现在这里变成已核实结论。
    """
    found = []
    if isinstance(value, dict):
        identity = value.get("heritage_id")
        if isinstance(identity, str) and identity and identity not in found:
            found.append(identity)
        for item in value.values():
            for key in heritage_ids(item):
                if key not in found:
                    found.append(key)
    elif isinstance(value, (list, tuple)):
        for item in value:
            for key in heritage_ids(item):
                if key not in found:
                    found.append(key)
    return found


def _without_images(value, omitted):
    if isinstance(value, dict):
        result = {}
        for key, item in value.items():
            if key.lower() in _PRIVATE_FIELDS:
                omitted.add(key)
            else:
                result[key] = _without_images(item, omitted)
        return result
    if isinstance(value, list):
        return [_without_images(item, omitted) for item in value]
    return value


def _heritage_summary(view, result, character_limit, omitted, *, full_text_available=False):
    payload = result.get("result", result) if isinstance(result, dict) else None
    if not isinstance(payload, dict) or not isinstance(payload.get("items"), list):
        return None
    original_items = [item for item in payload["items"] if isinstance(item, dict)]
    # 可请求的字段名（view="fields" 的合法输入）：模型不必猜字段名。
    # 字段名清单很短，不截断；截断会把 name/region 排除，误导模型
    # 以为这些字段不可读（它们实际仍可传名读取）。
    available_fields = sorted({
        key for item in original_items for key, value in item.items()
        if isinstance(value, str) and value.strip()
        and key.lower() not in _PRIVATE_FIELDS})
    identity_fields = ("heritage_id", "name", "category", "region", "level", "batch")
    for text_limit in (120, 60, 0):
        items = []
        for item in original_items:
            compact = {key: item[key] for key in identity_fields if key in item}
            for key in ("introduction", "features"):
                if text_limit and isinstance(item.get(key), str) and item[key]:
                    compact[key] = item[key][:text_limit] + ("…" if len(item[key]) > text_limit else "")
            items.append(compact)
        summary = {**view, "result": {"items": items, "count": payload.get("count", len(original_items))},
                   "projection": {"view": "summary", "truncated": True,
                       "omitted_fields": sorted(omitted), "detail_view": "fields",
                       "available_fields": available_fields,
                       "detail_text_offset": 0, "omitted_items": 0,
                       "full_text_available": full_text_available}}
        if "ok" in payload:
            summary["result"]["ok"] = payload["ok"]
        if len(encoded(summary)) <= character_limit:
            return summary
    # 极长名称/元数据也必须保持结构完整；不能切断最后一个项目的 JSON。
    while items and len(encoded(summary)) > character_limit:
        items.pop()
        summary["projection"]["omitted_items"] += 1
    return summary if len(encoded(summary)) <= character_limit else None


def _payload(result):
    if isinstance(result, dict) and isinstance(result.get("result"), dict):
        return result["result"]
    return result


def _index_summary(source, result):
    """目录视图：只给“这条记录能回答什么”，不返回正文。"""
    payload = _payload(result)
    if isinstance(payload, dict) and isinstance(payload.get("items"), list):
        items = [item for item in payload["items"] if isinstance(item, dict)]
        return {"count": payload.get("count", len(items)),
                "items": [{key: item.get(key) for key in
                           ("heritage_id", "name", "category", "region", "level", "batch")
                           if item.get(key)} for item in items[:10]]}
    if source == "amap_maps_search_detail" and isinstance(payload, dict):
        # 目录视图是“还能追问什么”的索引：id/city/location 是后续
        # search_detail/around_search/路线查询的可用句柄，不能在这里丢。
        return {key: payload.get(key) for key in
                ("id", "name", "city", "address", "location", "typecode",
                 "open_time", "opentime2", "rating")
                if payload.get(key)}
    if source == "amap_maps_text_search" and isinstance(payload, dict):
        pois = [item for item in (payload.get("pois") or []) if isinstance(item, dict)]
        return {"count": len(pois),
                "pois": [{key: item.get(key) for key in
                          ("id", "name", "address", "city", "typecode")
                          if item.get(key)} for item in pois[:10]]}
    if source == "lookup_travel_route" and isinstance(payload, dict):
        return {key: payload.get(key) for key in
                ("origin", "destination", "distance_km", "duration_minutes",
                 "transport_mode", "information_status", "endpoints")
                if payload.get(key) is not None}
    if source == "lookup_travel_weather" and isinstance(payload, dict):
        windows = [row for row in (payload.get("windows") or []) if isinstance(row, dict)]
        return {"location": payload.get("location"),
                "windows": [{key: row.get(key) for key in
                             ("date_start", "date_end", "summary", "information_status")
                             if row.get(key)} for row in windows[:7]]}
    if source == "fetch_webpage" and isinstance(payload, dict):
        return {"url": payload.get("url"), "title": payload.get("title"),
                "text_characters": len(str(payload.get("text") or ""))}
    text = encoded(payload)
    return {"keys": sorted(payload.keys())[:12] if isinstance(payload, dict) else [],
            "excerpt": text[:180]}


def project_observation(content, *, record_id, source, query):
    """即时回包与已存档正文的字符坐标不可互换。返回视图及是否需要绑定存档首屏。"""
    status = content.get("research_record_status")
    page = status.get("first_page") if isinstance(status, dict) else None
    if (isinstance(page, dict) and page.get("record_id") == record_id
            and page.get("source") == source):
        return page, False
    payload = {k: v for k, v in content.items()
               if k not in {"research_record_status", "observation_binding"}}
    view = project_record({"record_id": record_id, "source": source,
                           "query": query, "result": payload})
    projection = view.get("projection", {})
    if (projection.get("next_text_offset") is None
            or view["result"].get("excerpt_format") != "partial_json"):
        return view, False
    # 未绑定的旧历史或写后读失败时，保留摘录，不发放无法验证的续读坐标。
    for key in ("text_offset", "next_text_offset", "total_text_characters"):
        projection.pop(key, None)
    projection.update(detail_view="text", detail_text_offset=0,
                      pagination_note="即时摘录与存档顺序可能不同，完整正文从存档起点读取。")
    return view, True


def project_record(row, *, character_limit=2000, text_offset=0, view="summary",
                   fields=None):
    """``view="fields"`` + ``fields`` 参数：按字段一次性取全文。

    fields 模式直接返回指定字段的全文（各截 3000 字符），模型可在少量
    调用内取得所需原文，替代逐页 offset 翻页。
    """
    raw = unfreeze_json(row)
    omitted = set()
    raw_result = raw.get("result")
    raw_full = (raw_result.get("full_result")
                if isinstance(raw_result, dict) and isinstance(raw_result.get("full_result"), (dict, list))
                else None)
    # 超限结果在持久化处被替换为截断标记（不是原文）。标记当原文用会让
    # view="text" 返回一段标记 JSON，且引用匹配把它当"完整原文"。
    source_truncated = (isinstance(raw_full, dict)
                        and raw_full.get("truncated_at_source") is True)
    full_text = None if source_truncated else raw_full
    result = _without_images(raw_result, omitted)
    if source_truncated and isinstance(result, dict) and "full_result" in result:
        # 标记不是内容：不向模型暴露 full_result 键，避免被当成可用原文。
        result = {key: value for key, value in result.items() if key != "full_result"}
    output_view = view
    view = {key: raw[key] for key in ("record_id", "run_id", "queried_at", "query") if key in raw}
    view["source"] = raw.get("source", raw.get("tool_name"))
    # 新鲜度元数据在所有视图一致可见（index/summary/text/fields 同源）：
    # 只提示"需重查"，不删记录、不判假，让模型不把旧测量当最新事实。
    freshness = record_freshness(raw)
    if freshness is not None:
        view["freshness"] = freshness
    if output_view == "index":
        query = view.get("query")
        if len(encoded(query)) > 240:
            query = {"excerpt": encoded(query)[:220], "truncated": True}
        view["query"] = query
        view["result_summary"] = _index_summary(view["source"], result)
        view["projection"] = {"view": "index", "detail_views": ["summary", "fields"],
                              "note": "目录只给定位信息；按 record_id 读取正文"}
        return view
    if view["source"] in _HERITAGE_SOURCE_NAMES:
        identities = heritage_ids(result)
        if identities:
            view["heritage_ids"] = identities[:20]
    view["result"] = result
    if source_truncated:
        view["projection"] = {
            "source_truncated": True,
            "note": ("原始结果超过保存上限，只保留了摘要字段；"
                     "不能当作原文引用，需要原文请重新查询更窄的条件"),
        }
    if omitted:
        view["projection"] = {"omitted_fields": sorted(omitted), "truncated": True,
                              **({"source_truncated": True} if source_truncated else {})}
        if full_text is not None:
            view["projection"]["full_text_available"] = True
    if output_view == "fields" and fields:
        # 精确字段全文：先看 summary 的 available_fields，再按名取，不翻页。
        wanted = tuple(dict.fromkeys(
            name.strip() for name in str(fields).split(",") if name.strip()))
        collected: dict[str, str] = {}

        def _collect(obj):
            if isinstance(obj, dict):
                for key, value in obj.items():
                    if key in wanted and isinstance(value, str) and value.strip():
                        collected.setdefault(key, value)
                    elif isinstance(value, (dict, list)):
                        _collect(value)
            elif isinstance(obj, list):
                for item in obj:
                    _collect(item)

        _collect(raw_full if full_text is not None else result)
        text = "\n\n".join(f"【{key}】\n{value[:3000]}"
                           for key, value in collected.items())
        view["result"] = {"fields": sorted(collected),
                          "text": text[:max(1000, character_limit)],
                          "missing_fields": [name for name in wanted
                                             if name not in collected]}
        view["projection"] = {"view": "fields", "truncated": True,
                              "per_field_limit": 3000}
        return view
    if not text_offset and output_view != "text" and len(encoded(view)) <= character_limit:
        return view
    if source_truncated:
        # 没有可续读的原文：直接说明，不把标记分页成"正文"。
        view["result"] = {"note": "原始结果超过保存上限，只保留了摘要字段；"
                                  "不能当作原文引用，需要原文请重新查询更窄的条件"}
        view["projection"] = {"source_truncated": True, "truncated": True}
        return view
    if len(encoded(view.get("query"))) > 400:
        view["query"] = {"excerpt": encoded(view["query"])[:300], "truncated": True}
    if not text_offset and output_view != "text" and view["source"] in _HERITAGE_SOURCE_NAMES:
        summary = _heritage_summary(view, result, character_limit, omitted,
                                    full_text_available=full_text is not None)
        if summary is not None:
            return summary
    page = (full_text if full_text is not None
            else (result.get("result", result) if isinstance(result, dict) else None))
    is_page = isinstance(page, dict) and isinstance(page.get("text"), str)
    text = page["text"] if is_page else encoded(page)
    available = max(0, character_limit - len(encoded({**view, "result": None})) - 240)
    while True:
        excerpt = text[text_offset:text_offset + available]
        next_offset = text_offset + len(excerpt)
        end_inclusive = text_offset + len(excerpt)
        view["result"] = ({"url": page.get("url", ""), "text": excerpt} if is_page and len(page.get("url", "")) <= 300
            else {"excerpt": excerpt, "excerpt_format": "partial_json"})
        view["projection"] = dict(truncated=True, omitted_fields=sorted(omitted), text_offset=text_offset,
            next_text_offset=next_offset if next_offset < len(text) else None, total_text_characters=len(text),
            text_source="full_result" if full_text is not None else "model_projection",
            # 分页进度的人类可读提示：next_text_offset=null 即到末尾；
            # 不要回到 text_offset=0 重读已读部分。
            pagination_note=(
                f"本页正文 {text_offset}–{end_inclusive} 字符，共 {len(text)} 字符；"
                + ("已到末尾，不要继续翻页。"
                   if end_inclusive >= len(text) else
                   f"续读请用 text_offset={end_inclusive}（不要回到 0 重读已读部分）。")))
        excess = len(encoded(view)) - character_limit
        if excess <= 0 and (excerpt or text_offset >= len(text)):
            return view
        if not available:
            return {"record_id": raw.get("record_id"), "source": view["source"],
                    "projection": {"truncated": True, "next_text_offset": None,
                                   "note": "当前字符预算不足以展示正文，请增大读取上限。"}}
        available = max(0, available - max(1, excess))
