"""公开输出的展示投影：按真实工具边界折叠过程，正文和审计记录不改写。"""
from Agent.core.contracts import EventType


def output_presentation(events, content, *, offset=0, length=None, status="completed"):
    events = list(events)
    stream = "".join(str(event.payload.get("text") or "")
                     for event in events if event.type is EventType.CONTENT_DELTA)
    # 无法逐字对齐时不猜范围：保留全部正文，仅展示可证实的工具活动。
    aligned = stream == content
    limit = len(content) if length is None else min(len(content), offset + length)
    position = boundary = 0
    ranges, tools, thinking = [], {}, []
    for event in events:
        payload = event.payload or {}
        if event.type is EventType.CONTENT_DELTA:
            position += len(str(payload.get("text") or ""))
        elif event.type is EventType.INTERACTION_REQUEST:
            boundary = position  # 实际提问不放进工具过程。
        elif event.type is EventType.TOOL_CALL:
            if aligned and position > boundary:
                start, end = max(offset, boundary), min(position, limit)
                if end > start:
                    ranges.append({"start": start - offset, "end": end - offset})
            boundary = position
            if offset <= position <= limit:
                identity = str(payload.get("tool_call_id") or event.event_id)
                tools[identity] = {"id": identity, "name": str(payload.get("name") or ""), "status": "running"}
        elif event.type is EventType.TOOL_RESULT:
            item = tools.get(str(payload.get("tool_call_id") or ""))
            if item is not None:
                item["status"] = "completed" if payload.get("ok") else "failed"
        elif event.type is EventType.THINKING_DELTA and offset <= position <= limit:
            # 只使用展示开关已经公开投影的事件，不读取私有 continuation。
            thinking.append(str(payload.get("text") or ""))
    if not ranges and not tools and not thinking:
        return None
    duration = 0
    if len(events) > 1:
        duration = max(0, int((events[-1].timestamp - events[0].timestamp).total_seconds() * 1000))
    text = "".join(thinking)
    return {"version": 1, "commentary": ranges, "tools": list(tools.values()),
            "thinking": text[:32000], "thinking_truncated": len(text) > 32000,
            "elapsed_ms": duration, "status": status}
