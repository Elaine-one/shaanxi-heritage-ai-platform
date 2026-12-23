"""Read the currently authorized Run archive through its runtime-owned capability."""
from Agent.core.contracts import ToolDescriptor, ErrorCode
from Agent.core.contracts.errors import HarnessRuntimeError
from Agent.runtime.tooling.tools import AsyncTool


def execution_history_descriptor():
    return ToolDescriptor(name="read_execution_history",
        description="回读当前运行已完成的执行原文，核对压缩摘要。entry_index为0基索引；支持正文续读。只读公开调用/结果/用户交互，不含私有续传。使用返回的next_start_index与next_text_offset续读；正文每条2000字、总输出有界。",
        input_schema={"type": "object", "properties": {
            "start_index": {"type": "integer", "minimum": 0},
            "text_offset": {"type": "integer", "minimum": 0, "maximum": 1000000},
            "limit": {"type": "integer", "minimum": 1, "maximum": 10}}, "additionalProperties": False},
        timeout_seconds=10, idempotent=True, finalization=True, recovery_safe=True)


def build_execution_history_reader():
    async def read(start_index=0, text_offset=0, limit=3, *, actor_user_id=None, thread_id=None,
                   run_id=None, execution_context=None):
        from Agent.runtime.execution.run_context import ExecutionHistoryReader
        reader = (execution_context or {}).get("_execution_history_reader")
        if not isinstance(reader, ExecutionHistoryReader):
            raise HarnessRuntimeError.from_error(code=ErrorCode.VALIDATION_ERROR,
                                                 message="执行归档读取能力未装配")
        return reader.read(run_id=run_id, thread_id=thread_id, actor_user_id=actor_user_id,
                           start_index=start_index, text_offset=text_offset, limit=limit)
    return AsyncTool(execution_history_descriptor(), read)
