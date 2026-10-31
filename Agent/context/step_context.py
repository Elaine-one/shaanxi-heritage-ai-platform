"""One step-context projection owner; raw native exchanges remain in checkpoints.

省略注的职责：保留"查过什么、成败如何、去哪读回"，而不是保留原始正文。
2026-10-24 真机失败（run 24fe22df）证明只给 `record_id: null` 的引用等于
让模型丢失已查事实：17 个模型步里 53/60 次工具调用是相同参数重查，最终
预算耗尽且从未进入工作稿与交付。因此省略注必须给出可执行的回读入口。
"""
import json
from dataclasses import replace

from Agent.core.contracts import ContextOutput
from Agent.core.contracts.context import ContextSource
from Agent.core.contracts.immutable import unfreeze_json
from Agent.runtime.token_estimation import estimate_text_tokens
from Agent.runtime.loop.model_history import research_record_id, tool_call_signature
from Agent.domain.research.projection import project_record, encoded
from Agent.runtime.tool_catalog import discovered_tools

#: 单条省略注的字符上限（保留调用签名与**完整**回读引用，不保留工具正文）。
_NOTE_MAX_CHARS = 600
#: 合并注（轮次过多时）的字符上限。
_MERGED_NOTE_MAX_CHARS = 1200
#: 省略轮数超过该值才合并为一条，避免省略注本身累积成新的输入雪球。
_MERGE_THRESHOLD = 10
#: 研究记录回读工具名（正式规格 §5 的默认过滤读取器）。
_RESEARCH_READER = "read_thread_research"
#: 单条/合并省略注最多直接列出的记录数；超出的必须写明数量与后续读取方式。
_MAX_CITED_RECORDS = 6
_MAX_MERGED_CITED_RECORDS = 12
_OMITTED_HINT = f"其余记录用 {_RESEARCH_READER}(limit=20) 按当前需求读取"


def _size(values) -> int:
    return len(json.dumps(values, ensure_ascii=False, separators=(",", ":")))


def _outcome(result):
    if result.get("ok"):
        return "已完成"
    code = result.get("error_code")
    return "失败" + (f"（{code}）" if code else "")


def _reader_call(record_ids):
    """完整、可执行的读取引用（绝不截断 ID 或参数；limit 与列出的条数一致）。"""
    return (f"{_RESEARCH_READER}(record_ids="
            f"{json.dumps(record_ids, ensure_ascii=False)}, limit={len(record_ids)})")


def _reading_tail(cited, omitted):
    """单轮省略注的尾部：引用完整优先，再说明未列出的数量与后续读法。"""
    if not cited:
        return "。该轮调用没有可回读的研究记录；需要时换一种查法或重试一次。"
    tail = f"。需要原文时用 {_reader_call(cited)} 读取。"
    if omitted:
        tail += f"同轮另有 {omitted} 条记录未列出；{_OMITTED_HINT}。"
    return tail


def _elided_note(entry):
    """省略的工具轮 → 有界的"调用已发生"事实 + 完整可执行的回读入口。

    预算顺序是**尾巴优先**：先构造完整的 reader 引用（ID/参数一律不截断），
    再给查询描述分配剩余空间；放不下的调用只写数量，绝不把引用切成半个 ID。
    """
    calls = [call for call in (entry.get("calls") or []) if isinstance(call, dict)]
    results = {result.get("tool_call_id"): result
               for result in (entry.get("results") or []) if isinstance(result, dict)}
    pairs = []
    for call in calls:
        result = results.get(call.get("tool_call_id")) or {}
        pairs.append((f"{tool_call_signature(call)} → {_outcome(result)}",
                      research_record_id(result)))
    head = "较早工具轮已从本次输入省略（调用均已执行，不是未查，也不要重复相同查询）"
    all_ids = [record_id for _line, record_id in pairs if record_id]
    cited = all_ids[:_MAX_CITED_RECORDS]

    def compose(kept, cited_ids, dropped):
        body = "；".join(line for line, _record_id in kept)
        parts = [head]
        if body:
            parts.append("：" + body)
        if dropped:
            parts.append(f"；另有 {dropped} 项调用未列出")
        parts.append(_reading_tail(cited_ids, max(0, len(all_ids) - len(cited_ids))))
        return "".join(parts)

    kept = []
    for pair in pairs:
        candidate = kept + [pair]
        if len(compose(candidate, cited, 0)) > _NOTE_MAX_CHARS:
            break
        kept = candidate
    # 正文放不下时先减调用的描述；引用保持完整，不被字符串截断。
    while kept and len(compose(kept, cited, len(pairs) - len(kept))) > _NOTE_MAX_CHARS:
        kept.pop()
    dropped = len(pairs) - len(kept)
    note = compose(kept, cited, dropped)
    while len(note) > _NOTE_MAX_CHARS and cited:
        cited = cited[:-1]
        note = compose(kept, cited, dropped)
    if len(note) > _NOTE_MAX_CHARS:  # head + 最短引用仍超限：只保留事实与读法
        note = head + "。" + _reading_tail([], 0)
    return note, all_ids


def _merged_tail(cited, omitted):
    if cited:
        tail = f"。需要原文时用 {_reader_call(cited)} 分批读取。"
    else:
        tail = f"。需要原文时用 {_RESEARCH_READER} 按关键词读取。"
    if omitted:
        tail += f"另有 {omitted} 条记录未列出；{_OMITTED_HINT}。"
    return tail


def _merged_note(items):
    """合并省略注：完整引用优先，未列出的记录写明数量与后续读法。"""
    record_ids = []
    for _position, _note, ids in items:
        record_ids.extend(ids)
    unique_ids = list(dict.fromkeys(record_ids))
    cited = unique_ids[:_MAX_MERGED_CITED_RECORDS]
    head = f"较早 {len(items)} 轮工具调用已从本次输入省略（均已执行，不是未查）。不要重复相同查询"
    note = head + _merged_tail(cited, len(unique_ids) - len(cited))
    while len(note) > _MERGED_NOTE_MAX_CHARS and cited:
        cited = cited[:-1]
        note = head + _merged_tail(cited, len(unique_ids) - len(cited))
    return note


def _active_skill_calls(entries):
    """执行指令与可回读资料分层；每个技能只固定最后一次成功加载。"""
    active = {}
    for index, entry in enumerate(entries):
        if entry.get("kind") != "tool_exchange":
            continue
        results = {result.get("tool_call_id"): result
                   for result in entry.get("results", []) if isinstance(result, dict)}
        for call in entry.get("calls", []):
            if call.get("name") != "load_skill":
                continue
            result = results.get(call.get("tool_call_id"), {})
            content = result.get("content")
            name = (call.get("arguments") or {}).get("name")
            document = (content.get("body") or content.get("content")) if isinstance(content, dict) else None
            if name and result.get("ok") and isinstance(document, str) and document:
                active[(name, (call.get("arguments") or {}).get("resource"))] = (index, call["tool_call_id"])
    return set(active.values())


def _subset_exchange(entry, call_ids):
    return {**entry,
            "calls": [call for call in entry["calls"] if call["tool_call_id"] in call_ids],
            "results": [result for result in entry["results"] if result["tool_call_id"] in call_ids]}


def _observation_view(call, result):
    content = result.get("content")
    record_id = research_record_id(result)
    if not result.get("ok") or not record_id or not isinstance(content, dict):
        return None
    if content.get("record_id") == record_id and content.get("source") == call["name"]:
        return content
    payload = {key: value for key, value in content.items()
               if key not in {"research_record_status", "observation_binding"}}
    return project_record({"record_id": record_id, "source": call["name"],
                          "query": call["arguments"], "result": payload})


def _bound_live_observations(entries):
    """刚返回的大结果也必须有界，不能只修剪两轮以前的数据。"""
    bounded = []
    for entry in entries:
        if entry.get("kind") != "tool_exchange":
            bounded.append(entry)
            continue
        calls = {call["tool_call_id"]: call for call in entry["calls"]}
        results = []
        for result in entry["results"]:
            view = _observation_view(calls[result["tool_call_id"]], result)
            results.append({**result, "content": view} if view is not None
                           and len(encoded(result.get("content"))) > 2000 else result)
        bounded.append({**entry, "results": results})
    return bounded


def _research_working_set(entries, *, preserve, character_limit):
    """从已发生的观察派生事实工作集；回读更新访问顺序，不新建记忆状态。"""
    latest, calls_by_position = {}, {}
    for index, entry in enumerate(entries):
        if entry.get("kind") != "tool_exchange":
            continue
        calls = {call["tool_call_id"]: call for call in entry["calls"]}
        calls_by_position.update({(index, call_id): call for call_id, call in calls.items()})
        for result in entry["results"]:
            if not result.get("ok"):
                continue
            call = calls[result["tool_call_id"]]
            content = result.get("content")
            rows = []
            observation = _observation_view(call, result)
            if observation is not None:
                rows = [observation]
            elif call["name"] == _RESEARCH_READER and isinstance(content, dict):
                rows = [row for row in content.get("records", [])
                        if isinstance(row, dict) and isinstance(row.get("record_id"), str)]
            for row in rows:
                latest[row["record_id"]] = (index, call["tool_call_id"], row)
    chosen, used = {}, 0
    for index, call_id, row in sorted(latest.values(), key=lambda item: item[0], reverse=True):
        if index in preserve:
            continue  # 原生最近轮中已经完整可见，不重复占用旧事实的预算。
        size = len(encoded(row))
        overhead = 0 if (index, call_id) in chosen else len(encoded(calls_by_position[(index, call_id)])) + 200
        if size > 2000 or used + size + overhead > character_limit:
            continue
        chosen.setdefault((index, call_id), []).append(row)
        used += size + overhead
    return chosen


def project_history(entries, *, character_limit=24000, keep_recent_exchanges=2,
                    working_set_character_limit=12000, pin_skills=True):
    entries = _bound_live_observations([unfreeze_json(entry) for entry in entries])
    if _size(entries) <= character_limit:
        return entries
    indices = [i for i, entry in enumerate(entries) if entry.get("kind") == "tool_exchange"]
    # ``indices[-0:]`` 等于整个列表（-0 == 0）：keep=0 必须显式处理，
    # 否则"不保留最近轮"会静默变成"全部保留"。
    preserve = (set(indices[len(indices) - keep_recent_exchanges:])
                if keep_recent_exchanges > 0 else set())
    active_skills = _active_skill_calls(entries) if pin_skills else set()
    facts = _research_working_set(entries, preserve=preserve,
        character_limit=min(working_set_character_limit, character_limit // 2))
    projected, elided = [], []
    for index, entry in enumerate(entries):
        if index in preserve or entry.get("kind") != "tool_exchange":
            projected.append(entry)
            continue
        pinned = {call["tool_call_id"] for call in entry["calls"]
                  if (index, call["tool_call_id"]) in active_skills}
        pinned |= {call["tool_call_id"] for call in entry["calls"] if (index, call["tool_call_id"]) in facts}
        if pinned:
            retained = _subset_exchange(entry, pinned)
            retained["results"] = [{**result, "content": (
                {"records": facts[(index, result["tool_call_id"])],
                 "projection": {"view": "working_set", "full_observations_preserved": True}}
                if result["name"] == _RESEARCH_READER else facts[(index, result["tool_call_id"])][0])}
                if (index, result["tool_call_id"]) in facts else result
                for result in retained["results"]]
            projected.append(retained)
            remaining = {call["tool_call_id"] for call in entry["calls"]} - pinned
            if not remaining:
                continue
            entry = _subset_exchange(entry, remaining)
        elif entry.get("content"):
            # Public decisions accompanying a tool call are not disposable tool
            # output. Retain them until the semantic lifecycle covers this span.
            projected.append({"kind": "assistant", "content": entry["content"],
                **({"continuation": entry["continuation"]} if entry.get("continuation") is not None else {})})
        note, ids = _elided_note(entry)
        elided.append((len(projected), note, ids))
        projected.append({"kind": "system_note", "content": note})
    if len(elided) > _MERGE_THRESHOLD:
        positions = {position for position, _note, _ids in elided}
        first = elided[0][0]
        projected = [entry for index, entry in enumerate(projected) if index not in positions]
        projected.insert(first, {"kind": "system_note", "content": _merged_note(elided)})
    return projected


def assemble_step(request, guidance, *, reminders=(), project_execution=True):
    sections = [dict(section) for section in request.context.sections
        if section.get("provenance", {}).get("planning_draft") is not True]
    if guidance:
        sections.insert(0, {"source": ContextSource.SYSTEM_INSTRUCTION, "text": guidance,
            "provenance": {"planning_draft": True, "prompt_kind": "system_core"}})
    # T2-4 reminder 通道：稳定次序紧跟静态核（provider 前缀缓存覆盖到第一
    # 个变化点；reminder 原位替换不破坏 core 前缀）。
    for index, reminder in enumerate(reminders):
        if reminder:
            sections.insert(1 + index, {"source": ContextSource.SYSTEM_INSTRUCTION,
                "text": str(reminder),
                "provenance": {"planning_draft": True, "prompt_kind": "dynamic_reminder"}})
    context = ContextOutput(thread_id=request.context.thread_id, sections=sections,
        total_tokens=sum(estimate_text_tokens(section.get("text", "")) for section in sections),
        trimmed_sources=list(request.context.trimmed_sources), dropped_sources=list(request.context.dropped_sources))
    history = (tuple(project_history(request.model_history)) if project_execution and request.model_history is not None
               else request.model_history)
    discovered = tuple(sorted(set(request.discovered_tool_names) | set(discovered_tools(request.model_history))))
    return replace(request, context=context, model_history=history, discovered_tool_names=discovered)
