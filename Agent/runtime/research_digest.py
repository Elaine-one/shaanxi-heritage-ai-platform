# -*- coding: utf-8 -*-
"""本会话已查资料摘要（C-a 机制化）。

真机 2026-11-02（S01，14 天行程 2.09M token）：跨 Run 重查 28 次——模型
不知道"这些已经查过"。根修不是提示"别查"，而是把已查资料的结构化摘要
注入到每个 Run 的前几个模型步（规划决策发生处），让模型引用 record_id
而不是凭印象重查。

数据与失败语义：只读 research_store（limit=20 为 store 上限）；查询失败
返回 None（不阻断任务），由调用方决定是否记日志。
"""

from __future__ import annotations

import json
import logging

__all__ = ["build_research_digest"]

_LOG = logging.getLogger(__name__)

#: dict 查询按工具语义抽取的可读字段优先级。真机 2026-11-07：digest 把
#: ``{"origin": "太平国家森林公园", "destination": ...}`` 整体 JSON dump
#: 再截 60 字符，模型看到的是碎片（``{"origin": "太平国家森林公园", "de…``），
#: 无法识别"太平→西安路线已查过"，恢复 Run 里逐字重查同批路线。
#: 抽关键端点拼成 ``origin→destination`` 才是模型能对上的形态。
_QUERY_FIELDS = (
    ("origin", "destination"),  # 路线：起点→终点
    ("keywords",),              # 地图检索
    ("place",),                 # 地点详情
    ("name", "limit"),
    ("query",),
)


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


def build_research_digest(research_store, thread_id: str, actor_user_id: str,
                          *, limit: int = 20, max_chars: int = 600) -> str | None:
    """返回注入用的摘要文本；无资料/无 store/查询失败返回 None。"""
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
    terms = []
    for row in rows:
        text = _query_text(row)[:60]
        if text:
            terms.append(text)
    if not terms:
        return None
    shown = "；".join(dict.fromkeys(terms).keys())[:max_chars]
    return (f"本会话已查资料 {len(rows)} 条（{shown}）。引用前先用 "
            "read_thread_research(view=summary) 核对 record_id，"
            "不要凭印象重新查询同一内容。若用户要求修改行程：先用 "
            "read_working_draft 读取当前版本与要改的活动，再按返回的 "
            "expected_revision_id 逐项提交修改——恢复/继续场景不要带着"
            "模糊记忆直接发起检索或改稿。")
