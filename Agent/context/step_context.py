"""把完整的执行历史投影为本次模型调用的上下文。

保留近期工具轮、已加载的技能和有预算上限的研究事实。较早工具轮可缩成
调用摘要，有研究记录时附上能交给 read_thread_research 的完整引用。原始
工具调用和结果仍保存在执行检查点中。
"""
import json
from typing import Mapping
from dataclasses import replace
from uuid import UUID

from Agent.core.contracts import ContextOutput
from Agent.core.contracts.context import ContextSource
from Agent.core.contracts.immutable import unfreeze_json
from Agent.runtime.models.token_estimation import estimate_text_tokens
from Agent.runtime.loop.model_history import research_record_id, tool_call_signature
from Agent.domain.research.projection import project_observation, encoded
from Agent.runtime.tooling.tool_catalog import discovered_tools
from Agent.runtime.tooling.tool_names import WORKING_VIEW_MUTATION_TOOLS

#: 单条省略注的字符上限（保留调用签名与**完整**回读引用，不保留工具正文）。
_NOTE_MAX_CHARS = 600
#: 合并注（轮次过多时）的字符上限。
_MERGED_NOTE_MAX_CHARS = 1200
#: 超过该轮数后合并省略注，限制摘要数量。
_MERGE_THRESHOLD = 10
#: 研究记录回读工具名（默认过滤读取器）。
_RESEARCH_READER = "read_thread_research"
#: 工作稿读取工具名：最新完整读模型是后续步骤的权威事实，保留一次。
_WORKING_DRAFT_READER = "read_working_draft"
#: 单条/合并省略注最多直接列出的记录数；超出的必须写明数量与后续读取方式。
_MAX_CITED_RECORDS = 6
_MAX_MERGED_CITED_RECORDS = 12
_OMITTED_HINT = "确有需要时再按需检索"


def _size(values) -> int:
    return len(json.dumps(values, ensure_ascii=False, separators=(",", ":")))


def _outcome(result):
    if result.get("ok"):
        return "已完成"
    code = result.get("error_code")
    return "失败" + (f"（{code}）" if code else "")


def _reader_call(record_ids):
    """构造可按记录 ID 批量读取原文的工具调用。"""
    return (f"{_RESEARCH_READER}(record_ids="
            f"{json.dumps(record_ids, ensure_ascii=False)}, limit={len(record_ids)})")


def _reading_tail(cited, omitted):
    """单轮省略注的尾部：引用完整优先，再说明未列出的数量与后续读法。"""
    if not cited:
        return "。该轮没有可回读的研究记录；需要时换一种查法或重试一次。"
    tail = f"。确需原文时按记录 ID 回读：{_reader_call(cited)}；不要整批读回。"
    if omitted:
        tail += f"同轮另有 {omitted} 条记录未列出；{_OMITTED_HINT}。"
    return tail


def _reader_result_ids(result):
    """回读工具返回的是记录列表。只引用实际返回的 ID，不能从查询条件推断命中。"""
    content = result.get("content")
    if not result.get("ok") or not isinstance(content, Mapping):
        return
    rows = content.get("records")
    if not isinstance(rows, (list, tuple)):
        return
    for row in rows:
        rid = row.get("record_id") if isinstance(row, Mapping) else None
        if isinstance(rid, str) and len(rid) == 36:
            try:
                if str(UUID(rid)) == rid.lower():
                    yield rid
            except ValueError:
                continue


def _elided_note(entry):
    """摘要优先保留完整回读引用，其余空间用于查询描述和未列出数量。"""
    calls = [call for call in (entry.get("calls") or []) if isinstance(call, dict)]
    results = {result.get("tool_call_id"): result
               for result in (entry.get("results") or []) if isinstance(result, dict)}
    lines, ids = [], []
    for call in calls:
        result = results.get(call.get("tool_call_id")) or {}
        record_id = research_record_id(result)
        if record_id:
            ids.append(record_id)
        if call.get("name") == _RESEARCH_READER:
            ids.extend(_reader_result_ids(result))
            # 参数可能含未命中的 ID，且签名会截断长数组。完整可读引用统一列在尾部。
            args = call.get("arguments")
            if isinstance(args, Mapping):
                call = {**call, "arguments": {k: v for k, v in args.items() if k != "record_ids"}}
        lines.append(f"{tool_call_signature(call).split('#', 1)[0]} → {_outcome(result)}")
    head = "较早工具轮已从本次输入省略（均已执行，不是未查，勿重复）"
    all_ids = list(dict.fromkeys(ids))
    cited = all_ids[:_MAX_CITED_RECORDS]

    def compose(kept, cited_ids, dropped):
        body = "；".join(kept)
        parts = [head]
        if body:
            parts.append("：" + body)
        if dropped:
            parts.append(f"；另有 {dropped} 项调用未列出")
        parts.append(_reading_tail(cited_ids, max(0, len(all_ids) - len(cited_ids))))
        return "".join(parts)

    kept = []
    for line in lines:
        candidate = kept + [line]
        if len(compose(candidate, cited, 0)) > _NOTE_MAX_CHARS:
            break
        kept = candidate
    # 正文放不下时先减调用的描述；引用保持完整，不被字符串截断。
    while kept and len(compose(kept, cited, len(lines) - len(kept))) > _NOTE_MAX_CHARS:
        kept.pop()
    dropped = len(lines) - len(kept)
    note = compose(kept, cited, dropped)
    while len(note) > _NOTE_MAX_CHARS and cited:
        cited = cited[:-1]
        note = compose(kept, cited, dropped)
    if len(note) > _NOTE_MAX_CHARS:  # head + 最短引用仍超限：只保留事实与读法
        note = head + "。" + _reading_tail([], 0)
    return note, all_ids


def _merged_tail(cited, omitted):
    if cited:
        tail = f"。确需原文时按记录 ID 回读：{_reader_call(cited)}；不要整批读回。"
    else:
        tail = f"。需要原文时用 {_RESEARCH_READER} 按关键词读取，但不要整批读回。"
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
    head = f"较早 {len(items)} 轮工具调用已从本次输入省略（均已执行）；勿重复相同查询"
    note = head + _merged_tail(cited, len(unique_ids) - len(cited))
    while len(note) > _MERGED_NOTE_MAX_CHARS and cited:
        cited = cited[:-1]
        note = head + _merged_tail(cited, len(unique_ids) - len(cited))
    return note


def _active_skill_calls(entries):
    """执行指令与可回读资料分层；每个技能只固定最后一次成功加载。"""
    active = {}
    for index, entry in enumerate(entries):
        if not isinstance(entry, Mapping) or entry.get("kind") != "tool_exchange":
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
    view, _ = project_observation(content, record_id=record_id,
                                  source=call["name"], query=call["arguments"])
    return view


def _bound_live_observations(entries):
    """刚返回的大结果也必须有界，不能只修剪两轮以前的数据。

    恢复的历史可能包含纯文本，保留原文，只裁剪有结构的工具结果。
    """
    bounded = []
    for entry in entries:
        if not isinstance(entry, Mapping):
            bounded.append(entry)
            continue
        if entry.get("kind") != "tool_exchange":
            bounded.append(entry)
            continue
        calls = {call["tool_call_id"]: call for call in entry["calls"]}
        results = []
        for result in entry["results"]:
            call = calls[result["tool_call_id"]]
            # 当前轮与旧轮固定稿同样省略缺省空字段。保留 False、0、空列表，
            # 顶层的版本和保存状态仍须完整，供首次写入与恢复判断。
            content = result.get("content")
            if (call["name"] == _WORKING_DRAFT_READER and result.get("ok")
                    and isinstance(content, dict) and isinstance(content.get("days"), list)):
                result = {**result, "content": {**content, "days": _without_nulls(content["days"])}}
            view = _observation_view(call, result)
            results.append({**result, "content": view} if view is not None
                           and len(encoded(result.get("content"))) > 2000 else result)
        bounded.append({**entry, "results": results})
    return bounded


def _research_working_set(entries, *, preserve, character_limit):
    """从已发生的观察派生事实工作集；回读更新访问顺序，不新建记忆状态。"""
    latest, calls_by_position = {}, {}
    for index, entry in enumerate(entries):
        if not isinstance(entry, Mapping) or entry.get("kind") != "tool_exchange":
            continue
        calls = {call["tool_call_id"]: call for call in entry.get("calls", [])}
        calls_by_position.update({(index, call_id): call for call_id, call in calls.items()})
        for result in entry.get("results", []):
            if not result.get("ok"):
                continue
            call = calls[result["tool_call_id"]]
            content = result.get("content")
            rows = []
            observation = _observation_view(call, result)
            if observation is not None:
                rows = [observation]
            elif call["name"] == _RESEARCH_READER and isinstance(content, dict):
                arguments = (calls_by_position.get((index, result["tool_call_id"]), {}) or {}).get("arguments") or {}
                if str(arguments.get("view") or "summary") != "index":
                    # index 只是目录定位信息，不是事实；钉进工作集会把整页
                    # 索引在后续每步重复注入（且常未被消费）。需要时目录可由
                    # 省略注中的 record_id 重新读取。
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


def _without_nulls(value):
    """钉住副本去掉 null 字段（与缺省等价），减少每步重复注入的上下文。"""
    if isinstance(value, Mapping):
        return {key: _without_nulls(item) for key, item in value.items()
                if item is not None}
    if isinstance(value, list):
        return [_without_nulls(item) for item in value]
    if isinstance(value, tuple):
        return [_without_nulls(item) for item in value]
    return value


def _latest_working_draft_pin(entries, *, preserve, character_limit):
    """保留最近一次完整 read_working_draft 结果（只一份），避免内容被折叠后
    模型以相同调用反复重读整份工作稿。该读取之后若已有成功的工作稿/需求/
    报告指针变更，旧读取不再是当前状态，不钉住（也不向前回退到更旧读取）。

    只去掉 null 字段并把去空后的完整视图限制在本次投影预算内：真实三日/
    四日工作稿的 null 字段占比不低，去空后可在既有 24k 预算内保留完整
    活动与交付状态，不需要抬高全局裁剪上限。
    """
    stale = False
    for index in range(len(entries) - 1, -1, -1):
        entry = entries[index]
        if not isinstance(entry, Mapping) or entry.get("kind") != "tool_exchange":
            continue
        results = entry.get("results") or []
        # 同一工具批也可能并行混有编辑与读取，保守视为读取可能早于变更。
        if any(isinstance(result, dict) and result.get("ok") is True
               and str(result.get("name") or "") in WORKING_VIEW_MUTATION_TOOLS
               for result in results):
            stale = True
        calls = {call.get("tool_call_id"): call
                 for call in (entry.get("calls") or []) if isinstance(call, dict)}
        for result in results:
            if not isinstance(result, dict) or not result.get("ok"):
                continue
            call = calls.get(result.get("tool_call_id"))
            if not call or call.get("name") != _WORKING_DRAFT_READER:
                continue
            content = result.get("content")
            if not isinstance(content, dict) or "days" not in content:
                continue
            if stale:
                return None  # 之后已有成功变更：旧完整读取不能当当前工作稿。
            if index in preserve:
                return None  # 原生最近轮已完整保留，不需要重复钉一份。
            compact = _without_nulls(content)
            if len(encoded(compact)) > character_limit:
                return None
            return index, result.get("tool_call_id"), compact
    return None


def _default_project_characters() -> int:
    """投影字符上限缺省与窗口派生同源（唯一预算来源；AST 守卫禁字面量）。"""
    from Agent.runtime.models.token_estimation import resolve_context_budgets

    return resolve_context_budgets(None).project_characters


def project_history(entries, *, character_limit=None, keep_recent_exchanges=2,
                    working_set_character_limit=12000, pin_skills=True):
    if character_limit is None:
        character_limit = _default_project_characters()
    entries = _bound_live_observations([unfreeze_json(entry) for entry in entries])
    if _size(entries) <= character_limit:
        return entries
    indices = [i for i, entry in enumerate(entries)
               if isinstance(entry, Mapping) and entry.get("kind") == "tool_exchange"]
    # ``indices[-0:]`` 等于整个列表（-0 == 0）：keep=0 必须显式处理，
    # 否则"不保留最近轮"会静默变成"全部保留"。
    preserve = (set(indices[len(indices) - keep_recent_exchanges:])
                if keep_recent_exchanges > 0 else set())
    active_skills = _active_skill_calls(entries) if pin_skills else set()
    facts = _research_working_set(entries, preserve=preserve,
        character_limit=min(working_set_character_limit, character_limit // 2))
    # 最新完整工作稿只用「本次投影总预算」钉住一份，不再叠加固定的
    # 一半/双倍阈值：真实三日稿约 22k 字符（完整读取在默认 24k 预算内），
    # 旧 min(12k, limit//2) 必然把它折叠掉；超过总预算的长稿仍按原机制
    # 省略，不扩大整体上下文上限。
    draft_pin = _latest_working_draft_pin(
        entries, preserve=preserve, character_limit=character_limit)
    projected, elided = [], []
    for index, entry in enumerate(entries):
        if index in preserve or not isinstance(entry, Mapping) or entry.get("kind") != "tool_exchange":
            projected.append(entry)
            continue
        pinned = {call["tool_call_id"] for call in entry["calls"]
                  if (index, call["tool_call_id"]) in active_skills}
        pinned |= {call["tool_call_id"] for call in entry["calls"] if (index, call["tool_call_id"]) in facts}
        if draft_pin is not None and draft_pin[0] == index:
            pinned.add(draft_pin[1])
        if pinned:
            retained = _subset_exchange(entry, pinned)

            def _pinned_result(result):
                if draft_pin is not None and result.get("tool_call_id") == draft_pin[1]:
                    return {**result, "content": draft_pin[2]}
                if (index, result["tool_call_id"]) in facts:
                    return {**result, "content": (
                        {"records": facts[(index, result["tool_call_id"])],
                         "projection": {"view": "working_set",
                                        "full_observations_preserved": True}}
                        if result["name"] == _RESEARCH_READER
                        else facts[(index, result["tool_call_id"])][0])}
                return result

            retained["results"] = [_pinned_result(result) for result in retained["results"]]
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


def assemble_step(request, guidance, *, reminders=(), project_execution=True,
                  character_limit=None):
    # 每步投影始终从 Run 初装配（rt.context）出发；初装配不含引导段，
    # guidance 由 PlanningStateModel 每步注入一次，传入的 sections 原样保留。
    sections = [dict(section) for section in request.context.sections]
    if guidance:
        sections.insert(0, {"source": ContextSource.SYSTEM_INSTRUCTION, "text": guidance,
            "provenance": {"prompt_kind": "system_core"}})
    # 把动态提醒放在静态指令之后，供供应方复用稳定前缀。
    for index, reminder in enumerate(reminders):
        if reminder:
            sections.insert(1 + index, {"source": ContextSource.SYSTEM_INSTRUCTION,
                "text": str(reminder),
                "provenance": {"prompt_kind": "dynamic_reminder"}})
    context = ContextOutput(thread_id=request.context.thread_id, sections=sections, selected=request.context.selected,
        total_tokens=sum(estimate_text_tokens(section.get("text", "")) for section in sections),
        trimmed_sources=list(request.context.trimmed_sources), dropped_sources=list(request.context.dropped_sources))
    history = (tuple(project_history(
        request.model_history,
        **({"character_limit": character_limit} if character_limit else {})))
        if project_execution and request.model_history is not None
        else request.model_history)
    discovered = tuple(sorted(set(request.discovered_tool_names) | set(discovered_tools(request.model_history))))
    return replace(request, context=context, model_history=history, discovered_tool_names=discovered)
