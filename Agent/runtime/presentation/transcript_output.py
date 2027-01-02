"""Persist user-visible run output across interruptions, without replay duplicates."""
from Agent.core.contracts import EventType, RunStatus
from Agent.threads.models import MessageRole, TranscriptMessage
from Agent.runtime.presentation.public_process import output_presentation
from Agent.runtime.presentation.write_progress import interrupted_progress

# 通知只讲游客能理解的话——停了、什么还在、下一步；执行轮次、模型错误码、
# 内部对象名留在诊断记录，不进用户可见文案。
_FAILURE_NOTICES = {
    "RUN_LIMIT_EXCEEDED": (
        "这次处理到本轮的执行上限就停了，还没有完成；"
        "已保存的内容都会保留，可以发「继续」接着处理。"
    ),
    "MODEL_PROVIDER_REJECTED": (
        "这次处理因对话服务暂时无法响应而停止；"
        "已记录的内容不会丢失，请先核对进度，再继续未完成的部分。"
    ),
    "MODEL_PROVIDER_UNAVAILABLE": (
        "这次处理因对话服务暂时不可用而停止；"
        "已记录的内容不会丢失，请先核对进度，再继续未完成的部分。"
    ),
    "CHECKPOINT_FAILURE": (
        "这次处理没有完成：无法从中断处继续；"
        "已记录的内容不会丢失，可以重新发起。"
    ),
    "REPORT_DRAFT_INVALID": (
        "这份攻略没有生成：行程里还有报告阶段无法补齐的信息缺口"
        "（日期、时间、交通或返程等）。请先补充行程再重新生成；"
        "已记录的内容不会丢失。"
    ),
}
_FAILURE_FALLBACK = "这次处理没有完成；已记录的内容不会丢失，可以重新发起。"


def failure_notice_text(error_code: str | None) -> str:
    """失败通知只使用固定文案，不回显错误码或内部异常消息。"""
    code = str(error_code or "").strip()
    return _FAILURE_NOTICES.get(code, _FAILURE_FALLBACK)


def failure_phase_presentation(events, run_id: str) -> dict | None:
    """失败阶段的公开过程摘要（工具活动/思考/阶段耗时）。

    同一 Run 可能在 Ask 挂起后恢复：只取最后一次 INTERACTION_REQUEST 之后
    的事件，避免把暂停前的过程或整轮时长混进失败阶段。只保留过程摘要，
    失败通知不承载模型正文（正文另由 persist_visible_output 保存）。
    """
    try:
        rows = list(events.list_events(run_id))
    except Exception:  # noqa: BLE001 — 展示投影失败不能阻断失败通知落库
        return None
    return _phase_presentation(rows)


def _phase_presentation(rows):
    last_interaction = -1
    for index, event in enumerate(rows):
        if event.type is EventType.INTERACTION_REQUEST:
            last_interaction = index
    phase = rows[last_interaction + 1:] if last_interaction >= 0 else rows
    if not phase:
        return None
    stream = "".join(str(event.payload.get("text") or "")
                     for event in phase if event.type is EventType.CONTENT_DELTA)
    try:
        presentation = output_presentation(phase, stream, status="failed")
    except Exception:  # noqa: BLE001
        return None
    if presentation is None:
        return None
    presentation["commentary"] = []
    return presentation


def persist_failure_notice(*, transcript, run, status: RunStatus,
                           error_code: str | None = None, events=None) -> None:
    """终态失败在 Transcript 留下可见痕迹，刷新后仍能看到本轮未完成。

    ``message_id`` 固定，重复终结或崩溃恢复重放不会产生第二条；通知是
    system 消息而不是模型正文，避免被当成助手输出或模型承诺。传入
    ``events`` 时附带失败阶段的公开过程摘要（刷新后仍可看到做过哪些查询
    以及处理时长），与在线时的“处理已停止”过程保持一致。
    """
    if status is not RunStatus.FAILED:
        return
    message_id = f"msg-{run.run_id}-failure"
    messages = transcript.list_messages(run.thread_id)
    if any(message.message_id == message_id for message in messages):
        return
    code = str(error_code or "").strip()
    provenance: dict = {"kind": "run_failure", "run_status": status.value,
                        "error_code": code or None}
    notice = failure_notice_text(code)
    if events is not None:
        try:
            rows = list(events.list_events(run.run_id))
            progress = interrupted_progress(rows)
        except Exception:  # 投影不可用时保留失败事实，不能据此断定业务未执行。
            rows = []
            progress = "本次处理已中断，暂时未能确认进度。请先核对当前记录，避免重复提交。"
        if progress:
            notice = progress
        presentation = _phase_presentation(rows)
        if presentation is not None:
            provenance["presentation"] = presentation
    transcript.append(TranscriptMessage(
        message_id=message_id,
        thread_id=run.thread_id,
        sequence=len(messages) + 1,
        role=MessageRole.SYSTEM,
        content=notice,
        run_id=run.run_id,
        provenance=provenance,
    ))


def persist_visible_output(*, transcript, events, run, status, content: str) -> None:
    # A cancelled streaming step may not have returned its partial content yet.
    # Events contain public text only, never private model reasoning.
    public_events = list(events.list_events(run.run_id))
    streamed = "".join(
        str(event.payload.get("text") or "")
        for event in public_events
        if event.type is EventType.CONTENT_DELTA
    )
    content = str(content or "")
    if len(streamed) > len(content) and (not content or streamed.startswith(content)):
        content = streamed
    if not content:
        return
    messages = transcript.list_messages(run.thread_id)
    offset = max((
        int((message.provenance or {}).get("output_end", 0))
        for message in messages if message.run_id == run.run_id
    ), default=0)
    if len(content) <= offset:
        return
    presentation = output_presentation(public_events, content, offset=offset, status=status.value)
    transcript.append(TranscriptMessage(
        message_id=f"msg-{run.run_id}-a{len(content)}",
        thread_id=run.thread_id,
        sequence=len(messages) + 1,
        role=MessageRole.ASSISTANT,
        content=content[offset:],
        run_id=run.run_id,
        provenance={"kind": "visible_output", "output_end": len(content),
                    "run_status": status.value,
                    **({"presentation": presentation} if presentation else {})},
    ))
