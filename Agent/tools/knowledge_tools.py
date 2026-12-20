"""Canonical read tools for published RAG evidence and heritage graph facts."""

from __future__ import annotations

import asyncio
from dataclasses import asdict
import math
from typing import Any, Callable

from Agent.core.contracts import ErrorCode, ToolDescriptor
from Agent.infrastructure.knowledge_graph import Neo4jHeritageGraphReader, load_graph_reader
from Agent.infrastructure.knowledge_graph.project_reader import GraphHeritageProjectReader
from Agent.domain.itinerary.travel_planning import HeritageQuerySpec
from Agent.domain.itinerary.travel_planning import rank_by_distance
from Agent.domain.research.fact_credibility import (
    FACT_CREDIBILITY_NOTE,
    credibility_metadata_for_payload,
    sanitize_heritage_payload,
)
from Agent.knowledge.protocols import RetrievalMode, RetrievalRequest
from Agent.runtime import HarnessRuntimeError
from Agent.runtime.tools import AsyncTool
from Agent.tools import ReadToolBundle

GRAPH_TOOL_NAME = "query_heritage_graph"
RAG_TOOL_NAME = "search_heritage_knowledge"


def graph_descriptor() -> ToolDescriptor:
    return ToolDescriptor(
        name=GRAPH_TOOL_NAME,
        description=(
            "查询人工维护的陕西非遗知识图谱。projects：按编号、名称、类别、地区取项目详情；"
            "nearby：查询项目的同地区邻近项目（直线距离，不是车程）；"
            "inheritors/lineage：查传承人/师承路径；其余模式查历史朝代及地域关联。"
            "朝代关联源于历史资料提及，不直接证明起源年代。只读；图谱"
            "没有数据时会如实返回空结果。heritage_id 使用 heritage-数字。"
            "图谱是平台维护的未独立核验资料；引用名称/级别/批次/归属时必须写明“平台资料记录为…、尚未与官方名录独立核验”，不得直接断言为确定事实或官方认证，并优先用官方来源复核。"
            "项目编号、保护单位、代表性传承人的未核验具体值在返回中已隐去；不要猜测或补全，用户追问时请查官方来源并注明查询日期。"
        ),
        input_schema={"type": "object", "properties": {
            "mode": {"type": "string", "enum": [
                "projects", "nearby", "dynasty", "timeline", "project_dynasties",
                "related", "region", "inheritors", "lineage",
            ]},
            "subject": {"type": "string", "maxLength": 100,
                        "description": "朝代名或地区名；对应 dynasty/region 模式"},
            "heritage_id": {"type": "string", "maxLength": 32,
                            "description": "项目稳定编号，如 heritage-12"},
            "relation": {"type": "string", "enum": ["category", "region", "level"]},
            "name": {"type": "string", "maxLength": 32},
            "category": {"type": "string", "maxLength": 32},
            "region": {"type": "string", "maxLength": 32},
            "max_distance_km": {"type": "number", "exclusiveMinimum": 0},
            "limit": {"type": "integer", "minimum": 1, "maximum": 20},
        }, "required": ["mode"], "additionalProperties": False},
        timeout_seconds=15, idempotent=True, retryable=True,
        recovery_safe=True,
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
    """Wrap graph reads with validation and the shared provider circuit breaker."""
    descriptor = graph_descriptor()

    async def query_heritage_graph(mode: str, subject: str = "",
                                   heritage_id: str | None = None,
                                   relation: str = "", limit: int = 10,
                                   name: str | None = None, category: str | None = None,
                                   region: str | None = None, max_distance_km: float | None = None):
        invalid_filters = (
            (mode not in {"projects", "nearby"} and any(value is not None for value in (name, category, region, max_distance_km)))
            or (mode in {"projects", "nearby"} and (subject or relation))
            or (mode == "projects" and max_distance_km is not None)
            or (mode == "nearby" and (category is not None or region is not None))
        )
        if invalid_filters:
            raise HarnessRuntimeError.from_error(code=ErrorCode.VALIDATION_ERROR,
                                                  message="筛选字段与查询模式不匹配，请按工具字段说明查询")
        parsed_id = _numeric_id(heritage_id)
        if mode in {"project_dynasties", "related", "inheritors", "lineage"} and parsed_id is None:
            raise HarnessRuntimeError.from_error(
                code=ErrorCode.VALIDATION_ERROR,
                message="该查询需要有效 heritage_id（如 heritage-12）",
            )
        if breaker is not None and not breaker.allow_probe():
            # 断路 open（或半开探针已被占用）：零网络调用 fast-fail。
            raise _knowledge_unavailable()
        try:
            if mode in {"projects", "nearby"}:
                result = await _query_projects(GraphHeritageProjectReader(reader), mode=mode,
                    heritage_id=heritage_id, name=name, category=category, region=region,
                    limit=limit, max_distance_km=max_distance_km)
                if breaker is not None:
                    breaker.record_success()
                return result
            rows = await asyncio.to_thread(reader.query, mode=mode, subject=subject,
                heritage_id=parsed_id, relation=relation, limit=limit)
        except HarnessRuntimeError:
            if breaker is not None:
                breaker.record_success()
            raise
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
            # 取消/超时不计为图谱失败，但必须释放半开探针。
            if breaker is not None:
                breaker.abandon_probe()
            raise
        if breaker is not None:
            breaker.record_success()
        # 图谱整数 ID 在工具出口统一为领域稳定身份。
        raw_items = []
        for row in rows:
            item = dict(row) if isinstance(row, dict) else {"value": row}
            if item.get("heritage_id") is None and item.get("id") is not None:
                item["heritage_id"] = f"heritage-{item['id']}"
            raw_items.append(item)
        items = [sanitize_heritage_payload(item, include_metadata=False)
                 for item in raw_items]
        result = {"ok": True, "count": len(items), "items": items,
                  "source": "heritage_knowledge_graph",
                  "fact_credibility": credibility_metadata_for_payload(raw_items)}
        if mode in {"dynasty", "timeline", "project_dynasties"}:
            result["relation_semantics"] = "historical_association"
            result["note"] = "历史资料关联的朝代不等于项目起源年代；具体起源须结合原文与来源判读。"
        return result

    return AsyncTool(descriptor, query_heritage_graph)


async def _query_projects(reader, *, mode, heritage_id, name, category, region,
                          limit, max_distance_km):
    if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 20:
        raise ValueError("返回条数必须在 1 到 20 之间")
    spec = HeritageQuerySpec(heritage_id=heritage_id, name_contains=name,
                            category=category, region=region, limit=limit)
    if mode == "projects":
        profiles = await reader.query_profiles(spec)
        if not profiles:
            empty_graph = False
            try:
                empty_graph = len(await reader.list_published_heritage_ids()) == 0
            except Exception:  # 探测失败不改变原有空结果语义
                empty_graph = False
            result = {"ok": True, "source": "heritage_knowledge_graph",
                      "count": 0, "items": []}
            if empty_graph:
                result["note"] = (
                    "图谱暂无项目数据（可能尚未同步）；请改用 "
                    "search_heritage_knowledge 查询已发布的非遗资料；"
                    "如本地资料也未覆盖，可用 internet_search/fetch_webpage 优先查 "
                    "ihchina.cn、政府/文旅官方做一次权威公开资料核实，并注明来源与查询日期；"
                    "不要用不同条件反复查询图谱。")
            else:
                result["note"] = (
                    "图谱未查到匹配项目（count=0），这不表示该项目不存在或未列入名录；"
                    "如用户提供了具体项目名，可改用 search_heritage_knowledge 查已发布资料；"
                    "若本地知识库也未覆盖，可用 internet_search/fetch_webpage 优先查 "
                    "ihchina.cn、政府/文旅官方做一次权威公开资料核实，记录来源与查询日期，"
                    "并区分平台资料与官方资料；"
                    "不要反复更换名称/条件空查图谱或循环检索；未核实前不要编造项目编号、级别或批次。")
            return result
        # 平台名录事实未独立核验：进入模型/研究记录前统一降级（原始库不改）。
        raw_profiles = [asdict(profile) for profile in profiles]
        credibility = credibility_metadata_for_payload(raw_profiles)
        full = [sanitize_heritage_payload(profile, include_metadata=False)
                for profile in raw_profiles]
        items = []
        for profile in full:
            item = {key: value for key, value in profile.items()
                    if key not in {"image_paths", "main_image_path"}}
            clipped = [key for key, value in item.items() if isinstance(value, str) and len(value) > 300]
            for key in clipped:
                item[key] = item[key][:300]
            if clipped:
                item["truncated_fields"] = clipped
            items.append(item)
        return {"ok": True, "source": "heritage_knowledge_graph", "count": len(items),
                "items": items,
                "fact_credibility": credibility,
                "verification_note": ("图谱是平台维护的未独立核验资料；引用名称/级别/批次/归属时"
                                      "必须写明“平台资料记录为…、尚未与官方名录独立核验”，不得直接断言为确定事实"
                                      "或官方认证；本地资料缺少关键信息（如项目编号、保护单位、官方名录级别/批次）"
                                      "或用户要求官方核实时，可用 internet_search/fetch_webpage 优先查 "
                                      "ihchina.cn、政府/文旅官方做一次必要核对并注明来源与查询日期；"
                                      "不要为每个细节反复联网核查。"
                                      + FACT_CREDIBILITY_NOTE),
                "_full_result": {"ok": True, "source": "heritage_knowledge_graph",
                                 "count": len(full), "items": full}}
    if not heritage_id and not name:
        raise ValueError("邻近查询需要项目编号或名称")
    if max_distance_km is not None and (isinstance(max_distance_km, bool)
            or not isinstance(max_distance_km, (int, float))
            or not math.isfinite(max_distance_km) or max_distance_km <= 0):
        raise ValueError("max_distance_km 必须为正数")
    seeds = await reader.query_locations(HeritageQuerySpec(
        heritage_id=heritage_id, name_contains=name, limit=2))
    if not seeds:
        return {"ok": True, "count": 0, "items": [], "source": "heritage_knowledge_graph",
                "note": "没有找到包含有效地区信息的项目地点。"}
    if len(seeds) > 1:
        raise ValueError("名称匹配多个项目，请先查询 projects 并使用准确的 heritage_id")
    seed = seeds[0]
    if not seed.region:
        return {"ok": True, "count": 0, "items": [], "source": "heritage_knowledge_graph",
                "note": "起点项目缺少地区，无法确定邻近查询的候选范围。"}
    pool = await reader.query_locations(HeritageQuerySpec(region=seed.region, limit=200))
    available = seed.latitude is not None and seed.longitude is not None
    ranking = rank_by_distance(seed, pool, limit=limit, max_distance_km=max_distance_km) if available else None
    items = [{**asdict(place), "distance_km": round(distance, 1)}
             for place, distance in ranking.ranked] if ranking else [
        {**asdict(place), "distance_km": None} for place in pool
        if place.heritage_id != seed.heritage_id][:limit]
    return {"ok": True, "source": "heritage_knowledge_graph", "seed": seed.heritage_id,
            "count": len(items), "items": items, "distance_available": available,
            "distance_kind": "straight_line_km", "candidates_considered": len(pool),
            "unrankable_count": len(ranking.unrankable) if ranking else sum(place.heritage_id != seed.heritage_id for place in pool),
            "max_distance_km": max_distance_km,
            "candidates_scope": f"同地区（{seed.region}）前 200 个项目",
            "note": "距离是球面直线距离，不是行车距离或耗时；缺坐标时不提供距离。"}


def rag_descriptor() -> ToolDescriptor:
    return ToolDescriptor(
        name=RAG_TOOL_NAME,
        description=(
            "从已发布的陕西非遗知识库按语义检索资料，用于历史、技艺、传承等问题；"
            "结果是带来源的证据片段，不等于联网搜索或最新营业信息。没有证据时"
            "如实说明。知识库为平台已发布但未独立核验的资料；引用名称/级别/批次/归属时"
            "必须注明资料口径、不得直接断言为确定事实或官方认证；有可用证据就直接回答，"
            "只有用户要求官方核实或问题涉及时效/最新名录时才用公开来源核对。"
            "项目编号、保护单位、代表性传承人的未核验具体值在返回中已隐去；不要猜测或补全，"
            "用户追问时请查官方来源并注明查询日期。"
        ),
        input_schema={"type": "object", "properties": {
            "query": {"type": "string", "minLength": 1, "maxLength": 500},
            "top_k": {"type": "integer", "minimum": 1, "maximum": 8},
        }, "required": ["query"], "additionalProperties": False},
        timeout_seconds=30, idempotent=True, retryable=True,
        recovery_safe=True,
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
        matched = bool(result.evidence) and not result.no_match
        match_status = result.match_status or ("matched" if matched else "no_match")
        if not matched and match_status == "matched":
            match_status = "no_match"
        raw_evidence = [item.model_dump(mode="json")
                        for item in result.evidence] if matched else []
        credibility = credibility_metadata_for_payload(raw_evidence)
        evidence = [sanitize_heritage_payload(item, include_metadata=False)
                    for item in raw_evidence]
        payload = {
            "status": result.status.value,
            "degraded_backends": list(result.degraded_backends),
            "count": len(evidence),
            "match_status": match_status,
            "matched_subjects": list(result.matched_subjects),
            "missing_subjects": list(result.missing_subjects),
            "ambiguous_subjects": list(result.ambiguous_subjects),
            "evidence": evidence,
            "fact_credibility": credibility,
        }
        if result.feedback:
            payload["feedback"] = result.feedback
        if matched:
            payload["verification_note"] = (
                "知识库为平台已发布资料；名称/级别/批次/归属等字段若在核验注册表中已核验，"
                "按核验值展示并保留来源；未核验字段已隐去，不得直接断言为确定事实或官方认证。"
                "拿到可用证据就直接回答；本地资料缺少关键信息（如项目编号、保护单位、官方名录"
                "级别/批次）或问题涉及时效/最新官方口径时，可用 internet_search/fetch_webpage 优先查 "
                "ihchina.cn、政府/文旅官方做一次必要核对，并注明来源与查询日期；"
                "不要为补齐细节反复检索。" + FACT_CREDIBILITY_NOTE)
        else:
            payload["note"] = (
                "未检索到可靠匹配的非遗资料证据（no_match）。不要据此编造项目名称、"
                "级别、批次、编号或归属；请直接说明本地资料库未覆盖/未查到并保留不确定性，"
                "不要换措辞反复查询同一项目。如项目名明确或用户需要权威信息，可用 "
                "internet_search/fetch_webpage 优先查 ihchina.cn、政府/文旅官方做一次补充核实，"
                "注明来源与查询日期，区分平台资料与官方资料；仍查不到就收尾说明缺口。")
        if match_status == "partial":
            missing = "、".join(result.missing_subjects) or "部分主体"
            payload["note"] = (
                f"本次只检索到部分主体的证据，未覆盖：{missing}。请明确说明哪些主体已查到、"
                "哪些本地资料库未覆盖，不要用已查到项目的资料代替缺失主体作答，也不要编造缺失主体信息。")
        elif match_status == "ambiguous":
            ambiguous = "、".join(result.ambiguous_subjects) or "该名称"
            payload["note"] = (
                f"检索到主体存在歧义：{ambiguous}。请列出可能对应的项目并请用户确认具体项目，"
                "不要默认选择其中一个。")
        return payload

    return AsyncTool(descriptor, search_heritage_knowledge)


def build_graph_read_tools(reader: Neo4jHeritageGraphReader, *,
                           breaker=None) -> ReadToolBundle:
    tool = build_graph_tool(reader, breaker=breaker)
    return ReadToolBundle((tool.descriptor,), (tool,))


def build_rag_read_tools(composition_resolver: Callable[[], Any]) -> ReadToolBundle:
    tool = build_rag_tool(composition_resolver)
    return ReadToolBundle((tool.descriptor,), (tool,))
