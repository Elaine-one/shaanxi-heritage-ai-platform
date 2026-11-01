"""Canonical read tools for published RAG evidence and heritage graph facts."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from typing import Any, Callable

from Agent.core.contracts import ErrorCode, ToolDescriptor
from Agent.infrastructure.knowledge_graph import Neo4jHeritageGraphReader
from Agent.knowledge.protocols import RetrievalMode, RetrievalRequest
from Agent.runtime import HarnessRuntimeError
from Agent.runtime.tools import AsyncTool

GRAPH_TOOL_NAME = "query_heritage_graph"
RAG_TOOL_NAME = "search_heritage_knowledge"


@dataclass(frozen=True)
class KnowledgeReadTools:
    descriptors: tuple[ToolDescriptor, ...] = ()
    tools: tuple[AsyncTool, ...] = ()


def graph_descriptor() -> ToolDescriptor:
    return ToolDescriptor(
        name=GRAPH_TOOL_NAME,
        description=(
            "查询陕西非遗知识图谱：按朝代查项目、查看起源时间轴、查询某项目的"
            "关联朝代/同类别/同地区/同级别项目，或按地区层级检索。只读；图谱"
            "没有数据时会如实返回空结果。heritage_id 使用 heritage-数字。"
        ),
        input_schema={"type": "object", "properties": {
            "mode": {"type": "string", "enum": [
                "dynasty", "timeline", "project_dynasties", "related", "region",
            ]},
            "subject": {"type": "string", "maxLength": 100,
                        "description": "朝代名或地区名；对应 dynasty/region 模式"},
            "heritage_id": {"type": "string", "maxLength": 32,
                            "description": "项目稳定编号，如 heritage-12"},
            "relation": {"type": "string", "enum": ["category", "region", "level"]},
            "limit": {"type": "integer", "minimum": 1, "maximum": 20},
        }, "required": ["mode"], "additionalProperties": False},
        timeout_seconds=15, idempotent=True, retryable=True,
    )


def _numeric_id(raw: str | None) -> int | None:
    if not isinstance(raw, str) or not raw.startswith("heritage-"):
        return None
    suffix = raw.removeprefix("heritage-")
    return int(suffix) if suffix.isdecimal() else None


def _knowledge_unavailable() -> HarnessRuntimeError:
    return HarnessRuntimeError.from_error(
        code=ErrorCode.KNOWLEDGE_DEGRADED,
        message="知识查询能力暂不可用",
    )


def build_graph_tool(reader: Neo4jHeritageGraphReader, *, breaker=None) -> AsyncTool:
    """构建图谱查询工具（T4-2：可注入熔断器 fast-fail）。

    ``breaker`` 为 :class:`ProviderCircuitBreaker`（T2-3 同一状态机）：
    连续失败达 ``AGENT_KG_BREAKER_THRESHOLD`` → open ``AGENT_KG_BREAKER_OPEN_SECONDS``
    秒，open 期**不发起任何网络调用**、直接返回 ``KNOWLEDGE_DEGRADED``；
    恢复窗口后半开单探针。参数错误（ValueError）不计入熔断——那不是
    图谱不可达。
    """
    descriptor = graph_descriptor()

    async def query_heritage_graph(mode: str, subject: str = "",
                                   heritage_id: str | None = None,
                                   relation: str = "", limit: int = 10):
        parsed_id = _numeric_id(heritage_id)
        if mode in {"project_dynasties", "related"} and parsed_id is None:
            raise HarnessRuntimeError.from_error(
                code=ErrorCode.VALIDATION_ERROR,
                message="该查询需要有效 heritage_id（如 heritage-12）",
            )
        if breaker is not None and not breaker.allow_probe():
            # 断路 open（或半开探针已被占用）：零网络调用 fast-fail。
            raise _knowledge_unavailable()
        try:
            rows = await asyncio.to_thread(
                reader.query, mode=mode, subject=subject,
                heritage_id=parsed_id, relation=relation, limit=limit,
            )
        except ValueError as exc:
            # 参数错误：图谱可达，不熔断。
            if breaker is not None:
                breaker.record_success()
            raise HarnessRuntimeError.from_error(
                code=ErrorCode.VALIDATION_ERROR, message=str(exc),
            ) from None
        except Exception:
            if breaker is not None:
                breaker.record_failure("graph_unavailable")
            raise _knowledge_unavailable() from None
        except BaseException:
            # P1-N1（T4 审核）：超时/取消（asyncio.timeout 抛 CancelledError，
            # BaseException）不计为 provider 失败，但**必须释放半开探针**——
            # 否则 _probe_taken 永久 True、断路器永久 half_open，此后全部查询
            # fast-fail KNOWLEDGE_DEGRADED 且进程级不可自愈（与组三 P1-1
            # provider 侧同型）。
            if breaker is not None:
                breaker.abandon_probe()
            raise
        if breaker is not None:
            breaker.record_success()
        # 图谱行身份键是 `id`（Neo4j 查询 `h.id AS id`），而报告/评审侧统一按
        # `heritage_id`（形如 heritage-12）读。这里在工具出口标准化，避免
        # "消费方读的键工具不产出"：引用图谱记录的证据会恒判 wrong_project，
        # 且审阅投影的 identities 永远缺 heritage_id。
        items = []
        for row in rows:
            item = dict(row) if isinstance(row, dict) else {"value": row}
            if item.get("heritage_id") is None and item.get("id") is not None:
                item["heritage_id"] = f"heritage-{item['id']}"
            items.append(item)
        return {"ok": True, "count": len(items), "items": items,
                "source": "heritage_knowledge_graph"}

    return AsyncTool(descriptor, query_heritage_graph)


def rag_descriptor() -> ToolDescriptor:
    return ToolDescriptor(
        name=RAG_TOOL_NAME,
        description=(
            "从已发布的陕西非遗知识库按语义检索资料，用于历史、技艺、传承等问题；"
            "结果是带来源的证据片段，不等于联网搜索或最新营业信息。没有证据时"
            "如实说明。"
        ),
        input_schema={"type": "object", "properties": {
            "query": {"type": "string", "minLength": 1, "maxLength": 500},
            "top_k": {"type": "integer", "minimum": 1, "maximum": 8},
        }, "required": ["query"], "additionalProperties": False},
        timeout_seconds=30, idempotent=True, retryable=True,
    )


def build_rag_tool(composition_resolver: Callable[[], Any]) -> AsyncTool:
    descriptor = rag_descriptor()

    async def search_heritage_knowledge(query: str, top_k: int = 5, *,
                                        actor_user_id=None, thread_id=None):
        if not isinstance(query, str) or not query.strip() or len(query) > 500:
            raise HarnessRuntimeError.from_error(
                code=ErrorCode.VALIDATION_ERROR, message="检索问题无效",
            )
        if isinstance(top_k, bool) or not isinstance(top_k, int) or not 1 <= top_k <= 8:
            raise HarnessRuntimeError.from_error(
                code=ErrorCode.VALIDATION_ERROR, message="top_k 必须在 1 到 8 之间",
            )
        composition = composition_resolver()
        retrieval = getattr(composition.deps, "knowledge_retrieval", None)
        if retrieval is None:
            raise _knowledge_unavailable()
        if not actor_user_id or not thread_id:
            raise HarnessRuntimeError.from_error(
                code=ErrorCode.VALIDATION_ERROR, message="缺少可信的会话执行上下文",
            )
        try:
            result = await retrieval.retrieve(RetrievalRequest(
                query=query.strip(), mode=RetrievalMode.VECTOR,
                thread_id=thread_id, user_id=str(actor_user_id), top_k=top_k,
            ))
        except Exception:
            raise _knowledge_unavailable() from None
        return {
            "status": result.status.value,
            "degraded_backends": list(result.degraded_backends),
            "count": len(result.evidence),
            "evidence": [item.model_dump(mode="json") for item in result.evidence],
        }

    return AsyncTool(descriptor, search_heritage_knowledge)


def build_graph_read_tools(reader: Neo4jHeritageGraphReader, *,
                           breaker=None) -> KnowledgeReadTools:
    tool = build_graph_tool(reader, breaker=breaker)
    return KnowledgeReadTools((tool.descriptor,), (tool,))


def build_rag_read_tools(composition_resolver: Callable[[], Any]) -> KnowledgeReadTools:
    tool = build_rag_tool(composition_resolver)
    return KnowledgeReadTools((tool.descriptor,), (tool,))


def load_graph_reader(env: dict[str, str]) -> Neo4jHeritageGraphReader | None:
    names = ("NEO4J_URI", "NEO4J_USER", "NEO4J_PASSWORD")
    values = {name: (env.get(name) or "").strip() for name in names}
    configured = [value for value in values.values() if value]
    if not configured:
        return None
    if len(configured) != len(names):
        raise ValueError("Neo4j 图谱配置必须三项同时提供")
    return Neo4jHeritageGraphReader(
        uri=values["NEO4J_URI"], username=values["NEO4J_USER"],
        password=values["NEO4J_PASSWORD"],
    )
