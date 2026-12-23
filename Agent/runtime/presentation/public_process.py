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
    used_events = []
    for event in events:
        payload = event.payload or {}
        if event.type is EventType.CONTENT_DELTA:
            position += len(str(payload.get("text") or ""))
            used_events.append(event)
        elif event.type is EventType.INTERACTION_REQUEST:
            boundary = position  # 实际提问不放进工具过程。
            used_events.append(event)
            # 本条消息的内容已在此次提问处结束：之后的事件属于 Ask 恢复后
            # 的新阶段，不能并入这条消息的过程摘要/耗时。
            if position >= limit:
                break
        elif event.type is EventType.TOOL_CALL:
            used_events.append(event)
            if aligned and position > boundary:
                start, end = max(offset, boundary), min(position, limit)
                if end > start:
                    ranges.append({"start": start - offset, "end": end - offset})
            boundary = position
            if offset <= position <= limit:
                identity = str(payload.get("tool_call_id") or event.event_id)
                tools[identity] = {"id": identity, "name": str(payload.get("name") or ""), "status": "running"}
        elif event.type is EventType.TOOL_RESULT:
            used_events.append(event)
            item = tools.get(str(payload.get("tool_call_id") or ""))
            if item is not None:
                item["status"] = "completed" if payload.get("ok") else "failed"
                if payload.get("cached") is True:
                    item["cached"] = True
        elif event.type is EventType.THINKING_DELTA:
            if offset <= position <= limit:
                # 只使用展示开关已经公开投影的事件，不读取私有 continuation。
                thinking.append(str(payload.get("text") or ""))
            used_events.append(event)
        else:
            used_events.append(event)
    if not ranges and not tools and not thinking:
        return None
    duration = 0
    for previous, current in zip(used_events, used_events[1:]):
        if previous.type is EventType.INTERACTION_REQUEST:
            # 挂起等用户回答不属于处理耗时：跳过提问到恢复首帧之间的间隔。
            continue
        duration += max(0, int(
            (current.timestamp - previous.timestamp).total_seconds() * 1000))
    # 思考时长与 elapsed_ms 同口径：思考帧之间的净活跃累计，Ask 挂起
    # 间隔不计入（挂起前后的思考帧不跨挂起相加）。工具帧不清累计锚点，
    # 思考与工具交替阶段的间隔照常计入（与前端流式累计一致）。
    thinking_duration = 0
    last_thinking_at = None
    for event in used_events:
        if event.type is EventType.INTERACTION_REQUEST:
            last_thinking_at = None
            continue
        if event.type is EventType.THINKING_DELTA:
            if last_thinking_at is not None:
                thinking_duration += max(0, int(
                    (event.timestamp - last_thinking_at).total_seconds() * 1000))
            last_thinking_at = event.timestamp
    text = "".join(thinking)
    return {"version": 1, "commentary": ranges, "tools": list(tools.values()),
            "thinking": text[:32000], "thinking_truncated": len(text) > 32000,
            "thinking_duration_ms": thinking_duration,
            "elapsed_ms": duration, "status": status}
