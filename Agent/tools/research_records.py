"""Capture actual read-tool results and expose owner-scoped cross-Run lookup."""
import json
import logging
import re
import uuid
from collections.abc import Callable, Mapping
from inspect import signature

from Agent.core.contracts import ErrorCode, ToolDescriptor
from Agent.runtime.tooling.tools import AsyncTool
from Agent.core.contracts import HarnessRuntimeError
from Agent.domain.research.projection import encoded, heritage_ids, project_observation, project_record

RESEARCH_TOOL = "read_thread_research"

_LOG = logging.getLogger(__name__)


def research_descriptor():
    return ToolDescriptor(
        name=RESEARCH_TOOL,
        description="读取本会话真实研究记录（按时间倒序，不按出发地/日期隐藏过滤）。先 view=\"index\" 看目录，再按 record_ids 取正文；可按 tool_name/query_text/targets/target_date 过滤；next_offset 非空时按该值续页，不要用重叠 offset。每条最多2000字、总计约11600字（编码结果上限，含少量结构开销），原始记录保留。单条完整原文用 view=\"fields\"+fields（字段名见 projection.available_fields）或 view=\"text\"+text_offset 续读。同一 Run 内记录未新增时重复相同读取只返回紧凑说明；先前结果被折叠且确需正文时传 force=true。",
        input_schema={"type": "object", "properties": {
            "limit": {"type": "integer", "minimum": 1, "maximum": 20},
            "force": {"type": "boolean", "description": "为 true 时忽略本次运行内的不变缓存，重新返回所选视图的完整记录内容。"},
            "tool_name": {"type": "string", "minLength": 1, "maxLength": 128},
            "record_ids": {"type": "array", "items": {"type": "string", "format": "uuid"}, "minItems": 1, "maxItems": 20, "uniqueItems": True,
                "description": "按记录精确定位。view=summary/fields 可批量（fields 多条时每条约 4000 字、总量 11600 字内）；view=text 只能单个（正文按 text_offset 单条分页）"},
            "query_text": {"type": "string", "maxLength": 200,
                "description": "空格/逗号分隔的关键词；按任一关键词匹配"},
            "targets": {"type": "array", "items": {"type": "string", "minLength": 1, "maxLength": 300},
                "minItems": 1, "maxItems": 8, "uniqueItems": True,
                "description": "显式多关键词 OR 过滤；与 query_text 合并"},
            "target_date": {"type": "string", "format": "date"},
            "offset": {"type": "integer", "minimum": 0, "maximum": 10000},
            "text_offset": {"type": "integer", "minimum": 0, "maximum": 1000000},
            "fields": {"type": "string", "maxLength": 200,
            "description": "view=fields 时要取的字段名（逗号分隔，如 introduction,features）；先用 view=summary 看记录字段"},
            "view": {"type": "string", "enum": ["index", "summary", "text", "fields"],
                "description": "index=轻量目录（record_id/工具/查询/短摘要）；先用 index 发现，再用 record_ids 取 summary/fields"},
        }, "additionalProperties": False},
        timeout_seconds=10, idempotent=True, finalization=True, recovery_safe=True,
    )


def build_research_reader(composition_resolver: Callable) -> AsyncTool:
    def _previous_text_offset(reader, *, run_id, thread_id, actor_user_id, record_id) -> int:
        """本 Run 执行归档里该记录已读到的最大 text_offset。

        正文分页进度在 projection 里，但回退检测需要服务端事实。只读当前
        Run 的执行归档（既有 capability），不新增持久化；读不到就按 0
        处理（不阻断）。
        """
        best = 0
        from Agent.runtime.execution.run_context import iter_history_entries
        try:
            for _index, body in iter_history_entries(
                    reader, run_id=run_id, thread_id=thread_id,
                    actor_user_id=actor_user_id):
                if not isinstance(body, dict):
                    continue
                for call in body.get("calls") or []:
                    if call.get("name") != "read_thread_research":
                        continue
                    arguments = call.get("arguments") or {}
                    ids = arguments.get("record_ids")
                    if not isinstance(ids, list) or ids != [record_id]:
                        continue
                    try:
                        best = max(best, int(arguments.get("text_offset") or 0))
                    except (TypeError, ValueError):
                        continue
        except Exception:  # noqa: BLE001 — 归档读取失败不阻断正文读取
            return 0
        return best

    async def read(limit=20, tool_name=None, record_ids=None, query_text=None, targets=None,
                   target_date=None, offset=0, text_offset=0, view="summary", fields=None,
                   force=False, *,
                   actor_user_id=None, thread_id=None, run_id=None,
                   execution_context=None):
        if not actor_user_id or not thread_id:
            raise HarnessRuntimeError.from_error(code=ErrorCode.VALIDATION_ERROR,
                                                  message="缺少可信的会话执行上下文")
        persistence = composition_resolver().persistence
        if view == "text" and (not record_ids or len(record_ids) != 1):
            raise HarnessRuntimeError.from_error(code=ErrorCode.VALIDATION_ERROR,
                message="正文分页按单条记录：view=text 时 record_ids 只能一个，"
                        "先 view=summary/index 定位，再用 text_offset 递增续读")
        if view == "fields" and (text_offset or not record_ids):
            raise HarnessRuntimeError.from_error(code=ErrorCode.VALIDATION_ERROR,
                message="view=fields 需要 record_ids（可批量；字段名先用 view=summary 查看），"
                        "不支持 text_offset 分页")
        terms = []
        for value in (targets or ())[:8]:
            text = str(value or "").strip()
            if text:
                terms.append(text)
        if query_text:
            terms.extend(part for part in re.split(r"[\s,，、|]+", str(query_text)) if part)
        terms = tuple(dict.fromkeys(terms))[:8]
        filters = {key: value for key, value in dict(record_ids=record_ids,
            target_date=target_date, offset=offset).items() if value}
        if terms:
            filters["targets"] = terms
        rows = persistence.research_store.list_for_thread(thread_id=thread_id,
            actor_user_id=actor_user_id, limit=min(20, limit + 1), tool_name=tool_name, **filters)
        records = []
        # fields 批量时收紧单条预算（多条 ×4000，总量仍受 11600 编码上限
        # 约束），避免第一条就吃满总量、后面记录被整体截掉。
        multi_fields = view == "fields" and bool(record_ids) and len(record_ids) > 1
        for row in rows[:limit]:
            # fields 输出曾被默认 2000 总截断（per_field 3000 永远达不到）
            projected = project_record(row, text_offset=text_offset, view=view,
                                       fields=fields,
                                       character_limit=4000 if multi_fields
                                       else (12000 if view == "fields" else 2000))
            if len(encoded({"records": [*records, projected], "applied_filters": filters})) > 11600:
                break
            records.append(projected)
        has_more = len(rows) > len(records)
        if not has_more and len(rows) == 20 and len(records) == 20:
            probe_filters = {**filters, "offset": offset + len(records)}
            has_more = bool(persistence.research_store.list_for_thread(thread_id=thread_id,
                actor_user_id=actor_user_id, limit=1, tool_name=tool_name, **probe_filters))
        next_offset = offset + len(records) if has_more else None
        result = {"records": records, "applied_filters": filters,
            "next_offset": next_offset,
            "projection": {"max_record_characters": 2000, "max_total_characters": 11600,
                "full_observations_preserved": True,
                "pagination": "next_offset 非空时按该值继续；null 表示没有更多匹配记录"}}
        # 回退检测：同一条记录此前已读到 N 字符、本次又从 text_offset=0
        # 开始——正常分页（offset>0）不拦；这里只给明确提示，让模型知道已读
        # 位置，避免重复读近 20k 字符。
        if view == "text" and text_offset == 0 and record_ids:
            reader = (execution_context or {}).get("_execution_history_reader")
            if reader is not None:
                previous = _previous_text_offset(
                    reader, run_id=run_id, thread_id=thread_id,
                    actor_user_id=actor_user_id, record_id=record_ids[0])
                if previous > 0:
                    result["resume_hint"] = (
                        f"该记录此前已读到 {previous} 字符；本次从 0 重读会重复已读内容，"
                        f"续读请用 text_offset={previous}。")
        return result
    return AsyncTool(research_descriptor(), read)


def _bind_json_page(store, captured, *, thread_id, actor_user_id, name, query):
    """只为需要 JSON 续读的结果固定存档首屏，原始工具结果仍供业务和审计使用。"""
    if len(encoded(captured)) <= 2000:
        return
    status = captured["research_record_status"]
    record_id = status["record_id"]
    _, needs_page = project_observation(captured, record_id=record_id,
                                        source=name, query=query)
    if not needs_page:
        return
    # JSON 列可能改变键序与数值拼写，重复调用也可能命中先前已提交的记录。
    # 与 read_thread_research 同一 owner、同一读取路径，不能靠排序还原原串。
    rows = store.list_for_thread(thread_id=thread_id, actor_user_id=actor_user_id,
                                 record_ids=[record_id], limit=1)
    if rows and rows[0]["record_id"] == record_id and rows[0]["source"] == name:
        status["first_page"] = project_record(rows[0])


def capture_research_tool(tool: AsyncTool, composition_resolver: Callable) -> AsyncTool:
    """Persist actual results from an explicitly registered read-only tool.

    Persistence proves which tool ran and when; it does not independently prove
    the provider's returned claims true.

    幂等：journal 执行上下文携带 ``_tool_call_id`` 时按
    ``uuid5`` 生成确定性 record_id 落库——同一 tool_call_id 的未知回执重试
    只产生一条研究记录；无该上下文的调用保持随机 UUID（行为不变）。
    """
    original = tool.func
    parameters = signature(original).parameters

    async def captured(*, actor_user_id=None, thread_id=None, run_id=None,
                       is_cancelled=None, execution_context=None, **kwargs):
        forwarded = dict(kwargs)
        for name, value in (("actor_user_id", actor_user_id), ("thread_id", thread_id),
                            ("run_id", run_id), ("is_cancelled", is_cancelled),
                            ("execution_context", execution_context)):
            if name in parameters:
                forwarded[name] = value
        result = await original(**forwarded)
        # 截断投影只面向模型；完整上游结果仍进研究 owner 的审计记录。
        stored_result = result
        private_full = None
        if isinstance(result, dict) and "_full_result" in result:
            public = {key: value for key, value in result.items() if key != "_full_result"}
            private_full = result["_full_result"]
            try:
                oversized = len(json.dumps(private_full, ensure_ascii=False, default=str)) > 200_000
            except (TypeError, ValueError):
                oversized = True
            stored_result = ({**public, "full_result": (
                {"truncated_at_source": True, "reason": "provider_payload_oversize"}
                if oversized else private_full)})
            result = public
        if actor_user_id and thread_id and run_id:
            # 幂等键：journal 执行路径在 execution_context 注入本调用
            # 的 tool_call_id；崩溃后未知回执重试时同一 tool_call_id 生成同一
            # 确定性 record_id，store 侧 ON DUPLICATE KEY 保证只落一条记录。
            context = execution_context if isinstance(execution_context, Mapping) else {}
            tool_call_id = context.get("_tool_call_id")
            query_key = json.dumps(
                kwargs, ensure_ascii=False, sort_keys=True, default=str)
            deterministic_id = (
                str(uuid.uuid5(uuid.NAMESPACE_URL,
                               f"{thread_id}|{actor_user_id}|{run_id}"
                               f"|{tool_call_id}|{tool.descriptor.name}|{query_key}"))
                if tool_call_id else None)
            try:
                store = composition_resolver().persistence.research_store
                if (deterministic_id is not None
                        and "record_id" in signature(store.record).parameters):
                    record_id = store.record(
                        thread_id=thread_id, actor_user_id=actor_user_id,
                        run_id=run_id, tool_name=tool.descriptor.name,
                        query=kwargs, result=stored_result,
                        record_id=deterministic_id,
                    )
                else:
                    # 旧契约/测试替身：store 不接受 record_id，保持原调用形态。
                    record_id = store.record(
                        thread_id=thread_id, actor_user_id=actor_user_id,
                        run_id=run_id, tool_name=tool.descriptor.name,
                        query=kwargs, result=stored_result,
                    )
            except Exception as exc:
                # The live provider answer remains usable; make loss of durable
                # continuity explicit without returning storage exception text.
                _LOG.warning(
                    "研究记录落库失败(按未持久化继续): run=%s thread=%s tool=%s err=%s",
                    run_id, thread_id, tool.descriptor.name, type(exc).__name__)
                status = {"status": "not_persisted", "reason": "research_store_unavailable"}
            else:
                status = {"status": "persisted", "record_id": record_id}
            if isinstance(result, dict):
                captured = {**result, "research_record_status": status}
                if (tool.descriptor.name in {"query_heritage_graph", "search_heritage_knowledge"}
                        and status.get("status") == "persisted"
                        and result.get("match_status") != "no_match"):
                    identities = heritage_ids(stored_result)
                    if identities:
                        payload = stored_result.get("result", stored_result)
                        is_rag = tool.descriptor.name == "search_heritage_knowledge"
                        entries = payload.get("evidence" if is_rag else "items") if isinstance(payload, dict) else None
                        captured["observation_binding"] = {
                            "field": "observation_ids",
                            "record_id": status["record_id"],
                            "heritage_ids": identities[:20],
                            "items": [{key: item.get(key) for key in
                                       ("heritage_id", "name", "category", "region") if item.get(key)}
                                      for item in (entries or [])[:10] if isinstance(item, dict)],
                            "quote_fields": ["content"] if is_rag else ["introduction", "features", "history", "value",
                                                                        "inheritors", "protection"],
                            "quote_hint": ("逐字引用同一项目 evidence.content，并保留 provenance 的原文定位；"
                                           "需要重读时用 read_thread_research 的 view=text 按 text_offset 分页读取整条记录。"
                                           if is_rag else "quote 必须逐字来自该记录中同一项目的字段；"
                                           "模型视图截断时用 read_thread_research("
                                           "record_ids=[\"<单条记录>\"], view=\"fields\", "
                                           "fields=\"introduction,features\") 对单条记录"
                                           "一次取字段全文，不要改写、拼接或跨项目引用。"),
                            "note": "把该记录写入引用这些项目的 heritage 活动的 observation_ids",
                        }
            else:
                captured = {"result": result, "research_record_status": status}
            if status["status"] == "persisted":
                try:
                    _bind_json_page(store, captured, thread_id=thread_id,
                                    actor_user_id=actor_user_id, name=tool.descriptor.name,
                                    query=kwargs)
                except Exception as exc:
                    # 读回失败不撤销已完成的写入，也不能用另一份正文发放游标。
                    _LOG.warning("研究首屏不可用: tool=%s err=%s",
                                 tool.descriptor.name, type(exc).__name__)
            return captured
        return result
    # 显式声明该包装会落研究记录：同批合并/跳过重复执行的资格判定以本字段
    # 为准（原描述符的 recovery_safe 只表达崩溃恢复可重试，不表达研究生产）。
    return AsyncTool(tool.descriptor.model_copy(update={"persists_research": True}),
                     captured, reconcile=tool.reconcile)
