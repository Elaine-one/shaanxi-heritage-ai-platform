"""Canonical read tools for published RAG evidence and heritage graph facts."""

from __future__ import annotations

import asyncio
from dataclasses import asdict
from typing import Any, Callable

from Agent.core.contracts import ErrorCode, ToolDescriptor
from Agent.infrastructure.knowledge_graph import Neo4jHeritageGraphReader, load_graph_reader  # noqa: F401 - re-exported for callers
from Agent.infrastructure.knowledge_graph.project_reader import GraphHeritageProjectReader, profile_from_row
from Agent.infrastructure.knowledge_graph.neo4j_reader import GraphReadError
from Agent.infrastructure.knowledge_graph.query_contract import (
    ENUMS, MODE_FIELDS, NUMBERS, PROJECT_QUERIES, TEXT_LIMITS, validate_query,
)
from Agent.domain.itinerary.travel_planning import HeritageQuerySpec, rank_by_distance, validate_heritage_id
from Agent.knowledge.protocols import RetrievalMode, RetrievalRequest
from Agent.core.contracts import HarnessRuntimeError
from Agent.runtime.tooling.tools import AsyncTool
from Agent.tools import ReadToolBundle

GRAPH_TOOL_NAME = "query_heritage_graph"
RAG_TOOL_NAME = "search_heritage_knowledge"


def graph_descriptor() -> ToolDescriptor:
    labels = {
        "subject": "region 必填地区，dynasty 必填朝代名",
        "name": "projects/nearby 的项目名、别名或完整认定名",
        "category": "projects 的项目类别",
        "region": "projects 的地区，多项用顿号分隔",
        "person": "仅知姓名先用 projects 反查。people 和 inheritors 必须同时传 heritage_id",
        "organization": "仅知机构名先用 projects 反查。organizations 必须同时传 heritage_id",
        "place": "projects/places 的场所名称",
        "role": "people/organizations 中的完整角色原文，精确匹配",
        "applicant": "recognitions 的申报地或单位原文",
        "protection_unit": "projects/recognitions 的名录所载保护单位名称",
        "level": "projects/recognitions 的认定级别，inheritors 的个人级别",
    }
    properties = {
        "mode": {"type": "string", "enum": list(MODE_FIELDS),
                 "description": "无项目编号时先用 projects 反查。people 查项目下全部角色，inheritors 只查获认定的传承人"},
        "heritage_id": {"type": "string", "maxLength": 32, "description": "项目编号 heritage-数字"},
        "has_protection_unit": {"type": "boolean", "description": "projects/recognitions 筛选该次认定是否记载保护单位"},
        "max_distance_km": {"type": "number", "exclusiveMinimum": 0, "description": "仅 nearby，须有精确坐标"},
        **{key: {"type": "string", "minLength": 1, "maxLength": size,
                 "description": labels[key]} for key, size in TEXT_LIMITS.items()},
        **{key: {"type": "string", "enum": list(values)} for key, values in ENUMS.items()},
        **{key: {"type": "integer", "minimum": 0 if key == "offset" else 1,
                 "maximum": maximum} for key, maximum in NUMBERS.items()},
    }
    return ToolDescriptor(
        name=GRAPH_TOOL_NAME,
        description=(
            "只读查询平台公开图谱。projects 至少传一个条件，可按名称、人物、机构、场所或认定反查。"
            "region 传 subject。两种地区查询 region_scope 可选 display 展示城市、distribution 流布、"
            "applicant 申报地区或单位原文、related 相关地区、place 场所辖区。默认 any 合并前四种，"
            "按 region_matches 分辨角色。查申报原文用 region_scope=applicant，"
            "recognitions 用 applicant，不自动换算新旧地名。"
            "多地用顿号，region_match 默认 all，可选 any。nearby 传名称或编号，仅同城线索。"
            "以下需 heritage_id：related 还需 relation，people 查所有角色，inheritors 仅个人认定，"
            "organizations 查机构职责，places 查地点不可直接导航，recognitions 查名录及保护单位。"
            "projects/recognitions 的 level、batch、year、protection_unit 同条匹配。"
            "同查保护单位与地区须指定口径，申报方与保护单位仅按明确配对查。"
            "inheritors 的 batch 指个人批次。朝代 dynasty、timeline、project_dynasties 与师承 lineage "
            "在目录未收录时返回未收录，后两者需项目编号。"
            "默认每页 10，people/organizations 默认 20，has_more 时按 next_offset 续查。references 按序标示身份与出处。"
        ),
        input_schema={"type": "object", "properties": properties, "required": ["mode"],
                      "additionalProperties": False},
        timeout_seconds=15, idempotent=True, retryable=True, recovery_safe=True,
    )


def _knowledge_unavailable() -> HarnessRuntimeError:
    return HarnessRuntimeError.from_error(
        code=ErrorCode.KNOWLEDGE_DEGRADED,
        message="知识查询能力暂不可用",
    )


def build_graph_tool(reader: Neo4jHeritageGraphReader, *, breaker=None) -> AsyncTool:
    """Validate the complete request before occupying a circuit breaker probe."""
    async def query_heritage_graph(mode: str | None = None, **filters):
        if "heritage_id" in filters:
            raw = validate_heritage_id(filters["heritage_id"])
            filters["heritage_id"] = int(raw.removeprefix("heritage-"))
        try:
            args = validate_query(mode, filters)
        except ValueError as exc:
            raise HarnessRuntimeError.from_error(
                code=ErrorCode.VALIDATION_ERROR, message=str(exc),
            ) from None
        if breaker is not None and not breaker.allow_probe():
            raise _knowledge_unavailable()
        try:
            limit = args.pop("limit", 20 if mode in ("people", "organizations") else 10)
            offset = args.pop("offset", 0)
            if mode == "nearby":
                result = await _nearby(GraphHeritageProjectReader(reader), limit=limit, offset=offset, **args)
            else:
                result = await _graph_page(reader, mode, args, limit, offset)
        except HarnessRuntimeError:
            if breaker is not None:
                breaker.record_success()
            raise
        except ValueError:
            if breaker is not None:
                breaker.record_success()
            raise HarnessRuntimeError.from_error(
                code=ErrorCode.VALIDATION_ERROR, message="图谱筛选条件无效",
            ) from None
        except Exception:
            if breaker is not None:
                breaker.record_failure("graph_unavailable")
            raise _knowledge_unavailable() from None
        except BaseException:
            if breaker is not None:
                breaker.abandon_probe()
            raise
        if breaker is not None:
            breaker.record_success()
        return result

    return AsyncTool(graph_descriptor(), query_heritage_graph)


def _page(mode, items, limit, offset, **extra):
    more = len(items) > limit
    status = "truncated" if more else "matched"
    if not items:
        status = "page_empty" if offset else "no_match"
    return {"ok": True, "source": "heritage_knowledge_graph", "mode": mode,
            "count": min(len(items), limit), "items": items[:limit], "offset": offset, "limit": limit,
            "has_more": more, "next_offset": offset + limit if more else None,
            "status": status, **extra}


async def _graph_page(reader, mode, args, limit, offset):
    if mode == "projects":
        identity = args.pop("heritage_id", None)
        rows = await asyncio.to_thread(
            reader.read_projects, ids=[identity] if identity else None,
            limit=limit, offset=offset, lookahead=True, **args,
        )
    else:
        rows = await asyncio.to_thread(
            reader.query, mode=mode, limit=limit, offset=offset, lookahead=True, **args,
        )
    refs, items, full = [], [], []
    for row in rows:
        item = dict(row)
        ref = item.pop("_reference", {})
        if mode == "projects":
            profile = profile_from_row(item["project"])
            if profile is None:
                raise GraphReadError("公开项目格式无效")
            raw = asdict(profile)
            full.append(raw)
            item = {k: v for k, v in raw.items() if k not in {"image_paths", "main_image_path"}
                    and (v or k in {"region", "level", "category", "inheritors", "introduction"})}
            clipped = [k for k, v in item.items() if isinstance(v, str) and len(v) > 300]
            for field in clipped:
                item[field] = item[field][:300]
            if clipped:
                item["truncated_fields"] = clipped
        elif item.get("id") is not None:
            item["heritage_id"] = f"heritage-{item['id']}"
        refs.append(ref)
        items.append(item)

    result = _page(mode, items, limit, offset)
    # Research records treat heritage_id as evidence. An empty page only
    # establishes the search conditions, which are already stored in the query.
    if items and mode in PROJECT_QUERIES:
        result["heritage_id"] = f"heritage-{args['heritage_id']}"
    if any(refs):
        result["catalog_digest"] = refs[0].get("digest")
        result["references"] = [{k: v for k, v in ref.items() if k != "digest"} for ref in refs[:limit]]
    if mode in ("dynasty", "timeline", "project_dynasties"):
        result["relation_semantics"] = "historical_association"
        result["note"] = "朝代关联不能替代具体起源的原始依据。"
    if not items:
        if offset:
            result.update(status="page_empty", note="当前偏移没有更多记录，不能据此否定此前结果。")
        elif mode in ("lineage", "dynasty", "timeline", "project_dynasties"):
            result.update(status="unrecorded_relation", note="公开图谱未收录相应师承或朝代关系，请核对有来源的原文。")
        elif mode == "projects" and not await asyncio.to_thread(reader.project_ids):
            result.update(status="empty_graph", note="图谱暂无项目（可能尚未同步），可查 search_heritage_knowledge。")
        else:
            result["note"] = "公开图谱未查到匹配记录，不能推断事实不存在。可用 search_heritage_knowledge 核对原文。"
    if mode == "recognitions":
        result["scope"] = "申报地区或单位与保护单位分别列示。仅 protection_pairs 明示的配对可直接采用。"
    elif mode == "places" or args.get("region_scope") == "place":
        result["scope"] = "只含已关联场所。按地区查场所需有可解析的地区节点，不保证开放或可导航。"
    elif mode == "region" or args.get("region"):
        scope = args.get("region_scope", "any")
        if scope == "any":
            result["scope"] = "综合地区只筛候选。按 region_matches 区分关系，查申报原文用 region_scope=applicant 或按项目查 recognitions。"
        elif scope == "applicant":
            result["scope"] = "按申报地区或单位原文包含匹配，不换算新旧地名。单位名称含地名不能证明该地区申报。"
    important = {"recognitions": ("year", "number", "batch"), "places": ("address",),
                 "inheritors": ("level", "number", "batch")}.get(mode, ())
    missing = [{"row": index, "fields": [k for k in important if not item.get(k)]}
               for index, item in enumerate(items[:limit], 1) if any(not item.get(k) for k in important)]
    if missing:
        result["missing_fields"] = missing
        result["note"] = "部分记录缺少字段，按行号列出。请保留未知项，不猜测补值。"
    if mode == "projects" and full:
        result["_full_result"] = {**result, "items": full[:limit]}
    return result


async def _nearby(reader, *, limit, offset, heritage_id=None, name=None, max_distance_km=None):
    seed_id = f"heritage-{heritage_id}" if heritage_id else None
    seeds = await reader.query_location_seeds(HeritageQuerySpec(
        heritage_id=seed_id, name_contains=name, limit=2))
    if not seeds:
        return _page("nearby", [], limit, offset, note="未找到包含地区信息的项目。")
    if len(seeds) > 1:
        raise HarnessRuntimeError.from_error(
            code=ErrorCode.VALIDATION_ERROR, message="名称匹配多个项目，请先查询 projects 确认项目编号",
        )
    seed = seeds[0]
    if seed is None:
        return _page("nearby", [], limit, offset, status="insufficient_data", note="起点地区信息不完整，无法确定同城范围。")
    available = seed.latitude is not None and seed.longitude is not None
    if max_distance_km is not None and not available:
        return _page("nearby", [], limit, offset, status="insufficient_data", seed=seed.heritage_id,
                     max_distance_km=max_distance_km, distance_available=False,
                     note="起点缺少精确坐标，无法按距离筛选。")
    pool = await reader.query_city_locations(seed.region)
    ranking = rank_by_distance(seed, pool, limit=len(pool), max_distance_km=max_distance_km) if available else None
    items = [{**asdict(place), "distance_km": round(distance, 1)}
             for place, distance in ranking.ranked] if ranking else [
        {**asdict(place), "distance_km": None} for place in pool if place.heritage_id != seed.heritage_id]
    return _page("nearby", items[offset:], limit, offset, seed=seed.heritage_id,
                 distance_available=available, distance_kind="straight_line_km",
                 candidates_considered=len(pool), candidate_limit_reached=len(pool) == 200,
                 unrankable_count=len(ranking.unrankable) if ranking else len(items),
                 max_distance_km=max_distance_km, candidates_scope=f"共享展示城市（{seed.region}）前 200 个项目",
                 note="距离是球面直线距离，不是行车距离或耗时。缺坐标时仅提供同城线索。")


def rag_descriptor() -> ToolDescriptor:
    return ToolDescriptor(
        name=RAG_TOOL_NAME,
        description=(
            "从已发布的陕西非遗知识库按语义检索资料，用于历史、技艺、传承等问题；"
            "结果是带来源的证据片段，不等于联网搜索或最新营业信息。没有证据时"
            "如实说明。引用资料时按项目和来源说明，不把推断或常识补成资料里的具体值；"
            "有可用证据就直接回答，只有需要最新信息或官方口径时才用公开来源核对。"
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
        # 启用目录后保留多义、部分匹配等状态和对应主体。
        payload = {
            "status": result.status.value,
            "degraded_backends": list(result.degraded_backends),
            "count": len(raw_evidence),
            "match_status": match_status,
            "matched_subjects": list(result.matched_subjects),
            "missing_subjects": list(result.missing_subjects),
            "ambiguous_subjects": list(result.ambiguous_subjects),
            "evidence": raw_evidence,
        }
        if result.feedback:
            payload["feedback"] = result.feedback
        if matched:
            payload["source_note"] = (
                "以上是平台已发布的非遗资料片段；引用时注明资料出处，"
                "区分平台资料与官方公开资料，不把推测补成资料中的具体值。")
        else:
            payload["note"] = (
                "未检索到可靠匹配的非遗资料证据（no_match）。不要据此编造项目名称、"
                "级别、批次、编号或归属。请说明本次未查到可靠证据并保留不确定性，"
                "不要换措辞反复查询同一项目。如项目名明确或用户需要权威信息，可用 "
                "internet_search/fetch_webpage 优先查 ihchina.cn、政府/文旅官方做一次补充核实，"
                "注明来源与查询日期，区分平台资料与官方资料；仍查不到就收尾说明缺口。")
        # missing_subjects 同时包含本页放不下、缺少证据和待确认的对象。
        if match_status == "partial":
            missing = "、".join(result.missing_subjects)
            scope = f"本次未提供{missing}的证据。" if missing else "本次资料只能部分支持查询。"
            payload["note"] = (
                f"{scope}请按 feedback 区分返回容量不足、暂无证据和主体尚未确认。"
                "原因不明时只说明本次结果的范围，不推断目录缺失，也不要借用其他项目的资料作答。")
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
