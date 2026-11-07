"""Persist user-visible run output across interruptions, without replay duplicates."""
from Agent.core.contracts import EventType, RunStatus
from Agent.threads.models import MessageRole, TranscriptMessage
from .visible_text import redact_visible_text

_FAILURE_NOTICES = {
    "RUN_LIMIT_EXCEEDED": (
        "本次运行达到单次执行上限（步数/工具轮/时长），任务尚未完成；"
        "已保存内容以当前需求草稿、工作稿和报告卡的实际状态为准，"
        "未保存的修改需要继续处理。"
    ),
    "MODEL_PROVIDER_REJECTED": (
        "本次运行因模型服务拒绝而停止；已记录的内容不会丢失，可稍后重新发起。"
    ),
    "MODEL_PROVIDER_UNAVAILABLE": (
        "本次运行因模型服务不可用而停止；已记录的内容不会丢失，可稍后重新发起。"
    ),
    "CHECKPOINT_FAILURE": (
        "本次运行未能恢复执行现场；已记录的内容不会丢失，可重新发起。"
    ),
    "REPORT_DRAFT_INVALID": (
        "本次攻略未生成：工作稿存在报告阶段无法修复的事实缺口（日期/时刻/交通/返程等）。"
        "请修改工作稿后重新生成；已记录的内容不会丢失。"
    ),
}
_FAILURE_FALLBACK = "本次运行未能完成（{code}）；已记录的内容不会丢失，可重新发起。"


def failure_notice_text(error_code: str | None) -> str:
    """失败通知只使用固定文案与公开错误码，不回显内部异常消息。"""
    code = str(error_code or "").strip()
    return _FAILURE_NOTICES.get(code) or _FAILURE_FALLBACK.format(
        code=code or "未提供错误码")


def persist_failure_notice(*, transcript, run, status: RunStatus,
                           error_code: str | None = None) -> None:
    """终态失败在 Transcript 留下可见痕迹，刷新后仍能看到本轮未完成。

    ``message_id`` 固定，重复终结或崩溃恢复重放不会产生第二条；通知是
    system 消息而不是模型正文，避免被当成助手输出或模型承诺。
    """
    if status is not RunStatus.FAILED:
        return
    message_id = f"msg-{run.run_id}-failure"
    messages = transcript.list_messages(run.thread_id)
    if any(message.message_id == message_id for message in messages):
        return
    code = str(error_code or "").strip()
    transcript.append(TranscriptMessage(
        message_id=message_id,
        thread_id=run.thread_id,
        sequence=len(messages) + 1,
        role=MessageRole.SYSTEM,
        content=failure_notice_text(code),
        run_id=run.run_id,
        provenance={"kind": "run_failure", "run_status": status.value,
                    "error_code": code or None},
    ))


def persist_visible_output(*, transcript, events, run, status, content: str) -> None:
    # A cancelled streaming step may not have returned its partial content yet.
    # Events contain public text only, never private model reasoning.
    streamed = redact_visible_text("".join(
        str(event.payload.get("text") or "")
        for event in events.list_events(run.run_id)
        if event.type is EventType.CONTENT_DELTA
    ))
    content = redact_visible_text(content)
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
    transcript.append(TranscriptMessage(
        message_id=f"msg-{run.run_id}-a{len(content)}",
        thread_id=run.thread_id,
        sequence=len(messages) + 1,
        role=MessageRole.ASSISTANT,
        content=content[offset:],
        run_id=run.run_id,
        provenance={"kind": "visible_output", "output_end": len(content),
                    "run_status": status.value},
    ))
