# -*- coding: utf-8 -*-
"""问答来源引用投影（B07-C17；``sources`` 事件 payload 唯一构造 owner）。

把 Run 期知识检索 evidence 的**来源引用安全子集**构造为 ``sources``
事件 payload（正式规格 §8"来源引用投影边界"）。安全模型：

- **具名字段构造**：只从 ``KnowledgeEvidence`` 具名字段与 provenance
  具名键逐一取值新建 dict——禁止"按键过滤 provenance"（键过滤在未来
  provenance 扩展下会静默放行新键，具名构造才是封闭白名单）；
- 每条仅含：``source_type`` / ``heritage_id``（None 省略）/ ``title``
  （无则省略）/ ``doc_id`` / ``chunk_id`` / ``score`` / ``corpus_id``
  （无则省略）/ ``revision_id``（无则省略）——缺席字段统一"键省略"；
- evidence 正文（content）、scope、source/license/language、
  chunk_index、explanation、provenance 其余一切键（含业务库源库/源表/
  主键/映射版本等内部字段）一律不进入 payload；
- ``heritage_id`` 值编码业务主键（``heritage-<pk>``），进白名单是刻意
  的可追溯锚点（路线侧 C12.1 同口径透出）；
- 条数上限 ``MAX_SOURCES_PER_EVENT``（防御纵深；常规由检索 top_k 有界）。

纯函数、无 I/O、无全局状态；调用方（执行循环）在上下文组装全部成功
后 emit，emit 失败沿既有异常路径落 Run FAILED（不吞）。
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, Sequence

from Agent.core.contracts.enums import EventType
from Agent.knowledge.protocols import KnowledgeEvidence

if TYPE_CHECKING:  # 循环导入防护：仅类型引用
    from Agent.runtime.events import RuntimeEventProjector

__all__ = [
    "MAX_SOURCES_PER_EVENT",
    "RAG_SEARCH_TOOL_NAME",
    "build_sources_payload",
    "emit_sources_event",
    "emit_sources_event_from_tool_content",
]

#: 检索工具名（与 ``Agent.tools.knowledge_tools.RAG_TOOL_NAME`` 对齐；
#: runtime 层不反向依赖 tools 层，两处一致由契约测试锁定）。
RAG_SEARCH_TOOL_NAME = "search_heritage_knowledge"

#: 单条 ``sources`` 事件的来源条数上限（防御纵深；常规由检索 top_k 有界）。
MAX_SOURCES_PER_EVENT = 8


def _source_item(evidence: KnowledgeEvidence) -> dict[str, Any]:
    """具名字段构造一条来源引用（封闭白名单；缺席键省略）。"""
    provenance = evidence.provenance
    item: dict[str, Any] = {
        "source_type": evidence.source_type,
        "doc_id": provenance.get("doc_id"),
        "chunk_id": provenance.get("chunk_id"),
        "score": evidence.score,
    }
    if evidence.heritage_id is not None:
        item["heritage_id"] = evidence.heritage_id
    title = provenance.get("title")
    if title:
        item["title"] = title
    corpus_id = provenance.get("corpus_id")
    if corpus_id:
        item["corpus_id"] = corpus_id
    revision_id = provenance.get("revision_id")
    if revision_id:
        item["revision_id"] = revision_id
    return item


def build_sources_payload(
    evidence: Sequence[KnowledgeEvidence],
) -> dict[str, Any] | None:
    """构造 ``sources`` 事件 payload；无 evidence 时返回 None（不投影）。

    输出形如 ``{"sources": [...]}``；条数超出 ``MAX_SOURCES_PER_EVENT``
    按原序截断。
    """
    items = [_source_item(ev) for ev in list(evidence)[:MAX_SOURCES_PER_EVENT]]
    if not items:
        return None
    return {"sources": items}


def emit_sources_event(
    projector: "RuntimeEventProjector",
    *,
    run_id: str,
    thread_id: str,
    evidence: Sequence[KnowledgeEvidence],
) -> Any | None:
    """投影至多一条 ``sources`` 事件（evidence 为空则不投影）。

    由执行循环调用方在上下文组装全部成功后调用（run_id/thread_id 在
    调用方作用域）；emit 失败沿既有异常路径落 Run FAILED——**不吞**。
    """
    payload = build_sources_payload(evidence)
    if payload is None:
        return None
    return projector.emit(
        run_id=run_id,
        thread_id=thread_id,
        type=EventType.SOURCES,
        payload=payload,
    )


def emit_sources_event_from_tool_content(
    projector: "RuntimeEventProjector",
    *,
    run_id: str,
    thread_id: str,
    content: Any,
) -> None:
    """从检索工具（``RAG_SEARCH_TOOL_NAME``）的返回内容投影 sources。

    P4 补账：模型自主检索的证据此前用户看不到（装配期检索曾"代打"遮住
    这个缺口，且其 query 与对话常不相关）。工具返回 ``{"evidence": [...]}``
    时逐条 ``KnowledgeEvidence.model_validate`` 后复用 :func:`emit_sources_event`；
    内容形态非法 / 校验失败一律静默跳过——投影是尽力而为，**绝不阻断工具轮**。
    """
    try:
        items = content.get("evidence") if isinstance(content, dict) else None
        if not isinstance(items, list):
            return
        evidence = [KnowledgeEvidence.model_validate(item) for item in items]
    except Exception:  # noqa: BLE001 — 投影尽力而为，形态非法静默跳过
        return
    emit_sources_event(projector, run_id=run_id, thread_id=thread_id, evidence=evidence)
