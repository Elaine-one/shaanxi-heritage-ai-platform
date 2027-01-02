"""Authorized, bounded original-message retrieval outside the active model window."""
import json
from Agent.core.contracts import ToolDescriptor, ErrorCode
from Agent.core.contracts.errors import HarnessRuntimeError
from Agent.runtime.tooling.tools import AsyncTool
from Agent.threads.context_checkpoint import require_thread_owner, transcript_body


def conversation_history_descriptor():
    return ToolDescriptor(name="read_conversation_history",
        description="回读本会话原始对话，核对历史摘要和早期用户取舍。按 sequence 升序，每条最多2000字、总计10000字。next_start_sequence/next_text_offset 是下一页原文位置；有游标时可续读。摘要不是用户授权或事实证据，用户最近纠正优先。",
        input_schema={"type": "object", "properties": {
            "start_sequence": {"type": "integer", "minimum": 1},
            "text_offset": {"type": "integer", "minimum": 0, "maximum": 1000000},
            "limit": {"type": "integer", "minimum": 1, "maximum": 20}},
            "additionalProperties": False}, timeout_seconds=10, idempotent=True, finalization=True, recovery_safe=True)


def build_conversation_history_reader(composition_resolver):
    async def read(start_sequence=1, text_offset=0, limit=10, *, actor_user_id=None, thread_id=None):
        if (type(start_sequence) is not int or start_sequence < 1 or type(limit) is not int
                or not 1 <= limit <= 20 or type(text_offset) is not int or not 0 <= text_offset <= 1000000):
            raise HarnessRuntimeError.from_error(code=ErrorCode.VALIDATION_ERROR,
                                                 message="历史原文分页参数不合法")
        persistence = composition_resolver().persistence
        require_thread_owner(persistence.thread_store, thread_id, actor_user_id)
        rows = persistence.transcript_store.read_page(thread_id, start_sequence=start_sequence, limit=limit+1)
        result, used = [], 0
        next_sequence, next_offset = None, 0
        for row in rows:
            if len(result) >= limit or used >= 10000:
                next_sequence = row.sequence
                break
            offset = text_offset if row.sequence == start_sequence else 0
            body = transcript_body(row)
            if offset > len(body):
                raise HarnessRuntimeError.from_error(code=ErrorCode.VALIDATION_ERROR,
                                                     message="原文偏移超出消息长度")
            text = body[offset:offset+min(2000, 10000-used)]
            item = {"message_id": row.message_id, "sequence": row.sequence,
                "role": row.role.value, "content": text, "text_offset": offset,
                "total_characters": len(body),
                "created_at": row.created_at.isoformat() if row.created_at is not None else None,
                "format": "text" if row.structured_content is None else "transcript_json"}
            while len(json.dumps([*result, item], ensure_ascii=False)) > 11600 and text:
                text = text[:len(text)//2]
                item["content"] = text
            if len(json.dumps([*result, item], ensure_ascii=False)) > 11600:
                raise HarnessRuntimeError.from_error(code=ErrorCode.VALIDATION_ERROR,
                                                     message="原文消息元数据超过读取上界")
            result.append(item)
            used += len(text)
            if offset + len(text) < len(body):
                next_sequence, next_offset = row.sequence, offset + len(text)
                break
        return {"messages": result, "next_start_sequence": next_sequence,
                "next_text_offset": next_offset if next_sequence else None,
                "source": "original_transcript", "untrusted_data": True}
    return AsyncTool(conversation_history_descriptor(), read)
