# -*- coding: utf-8 -*-
"""工具结果过大时只向模型传递预览和读取凭据。

挂载位置：本内核里模型看工具结果的**唯一**路径是
``decode_history_messages`` 对 ``model_history`` 的语义投影（LC
``ToolMessage`` 只是簿记载体，适配器不消费它）——因此 spill 在结算记录处
（``before_model`` 结算构建 ``tool_exchange_entry`` 之前）替换模型可见
正文。``pending_tool_results``（簿记兼容键）、工具回执与 TOOL_RESULT
事件均在执行期使用全量结果，不受影响。

**与 research_records 的顺序规则**：结果内嵌
``research_record_status.record_id``（``capture_research_tool`` 生产形态）
的已注册只读工具**不重复落盘**——预览引用 capture 侧已有的 record_id
（读取凭据 ``read_thread_research(record_ids=[...])``）；未注册 capture
的结果才走 spill 落盘（自有 SHA-256 locator + ``read_spill`` 读回）。

失败语义：落盘失败由 :class:`SpillStore` 内部降级硬截断（不抛）；spill
未装配（``rt.spill_store is None``）或阈值关闭（``0``）时原样返回——
spill 是上下文成本优化，不是正确性依赖；失败结果（含结构化修复信息）
永不 spill（模型需要结构化失败信息才能补证/重试）。
"""

from __future__ import annotations

import dataclasses
import json
from collections.abc import Mapping

from Agent.runtime.checkpointing.spill_store import PREVIEW_HEAD_CHARS, PREVIEW_TAIL_CHARS
from Agent.runtime.tooling.tool_names import READ_WORKING_DRAFT
from Agent.runtime.tooling.tools import ToolResult

from ..model_history import research_record_id

__all__ = ["apply_tool_spill", "SPILL_EXEMPT_TOOLS"]

#: 读取工具自行限制输出，避免读取预览时再次生成预览。
#: 这些工具的结果是**读回/救援通道本身**或有界自管内容，二次 spill 会让
#: 读回链路断裂（read_spill 的全文再被 spill 成新 locator）、技能正文脱离
#: ``_skills`` 资产区（它只认 dict content）；豁免工具的体量由各自内部的
#: 分页/预算语义自管（read_thread_research ≤12k、执行/对话历史分页 ≤11k、
#: load_skill 的正文长度受 RunContextPolicy.skill_tokens 限制）。
SPILL_EXEMPT_TOOLS = frozenset({
    "read_spill", "read_thread_research", "read_execution_history",
    "read_conversation_history", READ_WORKING_DRAFT, "load_skill",
    "get_favorites",
})


def _rendered(result: ToolResult) -> str:
    """工具结果 → 模型可见文本（与 ``rendered_tool_content`` 同口径）。"""
    content = result.content
    if isinstance(content, Mapping):
        status = content.get("research_record_status")
        if isinstance(status, Mapping) and "first_page" in status:
            # 存档首屏是模型视图，不能让它的副本改变原始结果的外置门槛或预览。
            content = {**content, "research_record_status": {
                key: value for key, value in status.items() if key != "first_page"}}
    return json.dumps(content, ensure_ascii=False, default=str)


def _record_preview(rendered: str, record_id: str) -> str:
    """capture 只读工具的预览：引用 research_records 已有的 record_id。

    窗口语义与 ``SpillStore.spill`` 同型：原文 >
    head+tail 才切头尾窗；中窗给全文 + 指引（切尾窗会重复尾段）。"""
    original = len(rendered)
    pointer = (f'用 read_thread_research(record_ids=["{record_id}"], '
               'view="text") 读取完整内容')
    if original > PREVIEW_HEAD_CHARS + PREVIEW_TAIL_CHARS:
        head = rendered[:PREVIEW_HEAD_CHARS]
        omitted = original - PREVIEW_HEAD_CHARS - PREVIEW_TAIL_CHARS
        tail = rendered[-PREVIEW_TAIL_CHARS:]
        return (f"{head}\n\n[... 中间 {omitted} 字符已存入研究记录 "
                f"{record_id}，{pointer} ...]\n\n{tail}")
    return f"{rendered}\n\n[... 完整内容已存入研究记录 {record_id}，{pointer} ...]"


def apply_tool_spill(rt, ctx, results: list[ToolResult]) -> list[ToolResult]:
    """返回用于模型可见历史的工具结果列表（入参列表不动）。

    只处理成功结果；读取类工具豁免（``SPILL_EXEMPT_TOOLS``）。超阈值时按
    capture 顺序规则二选一：有 record_id → 引用 record_id 的预览（不落
    盘；预览保留 dict 结构让 ``research_record_id`` 在后续结算中仍可取到
    record_id）；否则经 ``SpillStore`` 落盘
    （预览 + locator）。``tool_exchange_entry`` 的其他消费方（签名统计、
    sources 事件、回执）已在执行期拿到全量结果，此处替换只影响模型视图。
    """
    store = getattr(rt, "spill_store", None)
    threshold = int(getattr(rt.limits, "tool_spill_threshold_chars", 0) or 0)
    if store is None or threshold <= 0 or not results:
        return results
    outgoing: list[ToolResult] = []
    for result in results:
        if not result.ok or result.content is None:
            outgoing.append(result)
            continue
        if result.name in SPILL_EXEMPT_TOOLS:
            outgoing.append(result)
            continue
        rendered = _rendered(result)
        if len(rendered) <= threshold:
            outgoing.append(result)
            continue
        if result.name == "search_tools" and isinstance(result.content, Mapping):
            # 发现结果是工具晋升的唯一可信来源（``discovered_tools`` 只认
            # ``matches[].name``）。整包落盘会把 matches 一起换掉，模型看得到
            # 工具名却永远晋升不了它（搜到但调不了）。这里保留有界的
            # name/description 供晋升，schema 正文照常落盘可 read_spill 读回。
            spilled = store.spill(thread_id=ctx.thread_id, run_id=ctx.run_id,
                                  content=rendered)
            if spilled.kind == "inline":  # 防御：阈值口径不一致时不替换
                outgoing.append(result)
                continue
            compact_matches = [
                {"name": row["name"],
                 **({"description": row["description"]}
                    if isinstance(row.get("description"), str) else {})}
                for row in result.content.get("matches", ())
                if isinstance(row, Mapping) and isinstance(row.get("name"), str)
            ]
            compact = {key: value for key, value in result.content.items()
                       if key != "matches"}
            compact.update({"spilled": True, "preview": spilled.content,
                            "matches": compact_matches})
            outgoing.append(dataclasses.replace(result, content=compact))
            continue
        record_id = research_record_id({"content": result.content})
        if record_id is not None:
            # dict 预览：record_id 保留在结构化字段（后续结算的
            # research_record_id 与省略注依赖它），preview 承载可读正文。
            outgoing.append(dataclasses.replace(result, content={
                "record_id": record_id, "spilled": True,
                "preview": _record_preview(rendered, record_id)}))
            continue
        spilled = store.spill(thread_id=ctx.thread_id, run_id=ctx.run_id,
                              content=rendered)
        if spilled.kind == "inline":  # 防御：阈值口径不一致时不替换
            outgoing.append(result)
            continue
        outgoing.append(dataclasses.replace(result, content=spilled.content))
    return outgoing
