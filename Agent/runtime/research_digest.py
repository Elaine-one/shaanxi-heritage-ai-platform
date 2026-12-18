# -*- coding: utf-8 -*-
"""本会话已查资料摘要。

跨 Run 重复查询同一资料是常见浪费：模型不记得"这些已经查过"，甚至反复
read_thread_research 只为找回 record_id。本模块把已查资料的结构化摘要
（含 record_id 短标识与可用性标记）注入模型步，让它直接引用或按需回读，
而不是凭印象重查、也不是为了定位记录再扫一遍目录。

数据与失败语义：只读 research_store（按时间倒序，limit 为 store 上限）；
查询失败返回 None（不阻断任务），由调用方决定是否记日志。
"""

from __future__ import annotations

import json
import logging

from Agent.domain.research.usability import route_capability_state

__all__ = ["build_research_digest"]

_LOG = logging.getLogger(__name__)

#: dict 查询按工具语义抽取的可读字段优先级。整体 JSON dump 再截断会把
#: 参数切成碎片，模型无法识别"太平→西安路线已查过"；抽关键端点拼成
#: ``origin→destination`` 才是模型能对上的形态。
_QUERY_FIELDS = (
    ("origin", "destination"),  # 路线：起点→终点
    ("keywords",),              # 地图检索
    ("place",),                 # 地点详情
    ("name", "limit"),
    ("query",),
)

#: 路线记录的可用性标记：不可用（needs_clarification/能力缺失）的记录
#: 在摘要里显式标出，模型不会再把它当成可用测量，也不会重新绑定失败。
_USABLE_STATES = {"available", "degraded"}


def _query_text(row) -> str:
    tool = str(row.get("source") or row.get("tool_name") or "")
    query = row.get("query")
    if isinstance(query, str):
        return query.strip()
    if not isinstance(query, dict):
        if query is None:
            return ""
        try:
            return json.dumps(query, ensure_ascii=False)
        except (TypeError, ValueError):
            return str(query)
    for fields in _QUERY_FIELDS:
        values = [str(query[key]) for key in fields
                  if query.get(key) not in (None, "")]
        if values:
            text = "→".join(values)
            return f"{text}（{tool}）" if tool else text
    try:
        return json.dumps(query, ensure_ascii=False)
    except (TypeError, ValueError):
        return str(query)


def _entry(row) -> str | None:
    text = _query_text(row)[:44]
    if not text:
        return None
    record_id = str(row.get("record_id") or "")
    marker = ""
    if (row.get("tool_name") or row.get("source")) == "lookup_travel_route":
        state = route_capability_state(row)
        marker = "" if state in _USABLE_STATES else "〔不可用〕"
    if not record_id:
        return f"{marker}{text}"
    return f"{marker}{text} ⇢ {record_id}"


def build_research_digest(research_store, thread_id: str, actor_user_id: str,
                          *, limit: int = 20, max_chars: int = 1100) -> str | None:
    """返回注入用的摘要文本；无资料/无 store/查询失败返回 None。

    每条带 record_id 前 8 位（模型可直接写 record_ids 前缀匹配或按需
    read_thread_research 精确取用），路线记录标注可用性；条目按时间倒序
    （最新优先），去重后整体截断到 max_chars。
    """
    if research_store is None or not thread_id or not actor_user_id:
        return None
    try:
        rows = research_store.list_for_thread(
            thread_id=thread_id, actor_user_id=actor_user_id, limit=limit)
    except Exception as error:  # noqa: BLE001 — 摘要失败不阻断任务，但不静默
        _LOG.warning("research digest skipped: %s", type(error).__name__)
        return None
    if not rows:
        return None
    entries = [entry for entry in (_entry(row) for row in rows) if entry]
    if not entries:
        return None
    shown = "；".join(dict.fromkeys(entries).keys())[:max_chars]
    return (f"本会话已查资料 {len(rows)} 条（{shown}）。〔不可用〕= 查询未成功"
            "（如地名歧义），不要引用其数字也不要再绑定；其余已有结果可引用，"
            "确需原文时用 record_id 定位后 read_thread_research 取回，"
            "不要凭印象重新查询同一内容。")
