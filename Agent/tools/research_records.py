"""Capture actual read-tool results and expose owner-scoped cross-Run lookup."""
from collections.abc import Callable
from inspect import signature

from Agent.core.contracts import ErrorCode, ToolDescriptor
from Agent.runtime.tools import AsyncTool
from Agent.runtime.errors import HarnessRuntimeError

RESEARCH_TOOL = "read_thread_research"


def research_descriptor():
    return ToolDescriptor(
        name=RESEARCH_TOOL,
        description="按需读取当前会话以前 Run 的真实查询结果；来源与时间由服务端记录，不使用模型自报引用。",
        input_schema={"type": "object", "properties": {
            "limit": {"type": "integer", "minimum": 1, "maximum": 20},
            "tool_name": {"type": "string", "minLength": 1, "maxLength": 128},
        }, "additionalProperties": False},
        timeout_seconds=10, idempotent=True,
    )


def build_research_reader(composition_resolver: Callable) -> AsyncTool:
    async def read(limit=5, tool_name=None, *, actor_user_id=None, thread_id=None):
        if not actor_user_id or not thread_id:
            raise HarnessRuntimeError.from_error(code=ErrorCode.VALIDATION_ERROR,
                                                  message="缺少可信的会话执行上下文")
        store = composition_resolver().persistence.research_store
        return {"records": store.list_for_thread(thread_id=thread_id,
                                                  actor_user_id=actor_user_id,
                                                  limit=limit, tool_name=tool_name)}
    return AsyncTool(research_descriptor(), read)


def capture_research_tool(tool: AsyncTool, composition_resolver: Callable) -> AsyncTool:
    """Persist actual results from an explicitly registered read-only tool.

    Persistence proves which tool ran and when; it does not independently prove
    the provider's returned claims true.
    """
    original = tool.func
    parameters = signature(original).parameters

    async def captured(*, actor_user_id=None, thread_id=None, run_id=None,
                       is_cancelled=None, **kwargs):
        forwarded = dict(kwargs)
        for name, value in (("actor_user_id", actor_user_id), ("thread_id", thread_id),
                            ("run_id", run_id), ("is_cancelled", is_cancelled)):
            if name in parameters:
                forwarded[name] = value
        result = await original(**forwarded)
        if actor_user_id and thread_id and run_id:
            try:
                record_id = composition_resolver().persistence.research_store.record(
                    thread_id=thread_id, actor_user_id=actor_user_id,
                    run_id=run_id, tool_name=tool.descriptor.name,
                    query=kwargs, result=result,
                )
            except Exception:
                # The live provider answer remains usable; make loss of durable
                # continuity explicit without returning storage exception text.
                status = {"status": "not_persisted", "reason": "research_store_unavailable"}
            else:
                status = {"status": "persisted", "record_id": record_id}
            if isinstance(result, dict):
                return {**result, "research_record_status": status}
            return {"result": result, "research_record_status": status}
        return result
    return AsyncTool(tool.descriptor, captured)
