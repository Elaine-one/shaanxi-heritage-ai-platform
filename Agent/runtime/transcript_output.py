"""Persist user-visible run output across interruptions, without replay duplicates."""
from Agent.core.contracts import EventType
from Agent.threads.models import MessageRole, TranscriptMessage


def persist_visible_output(*, transcript, events, run, status, content: str) -> None:
    # A cancelled streaming step may not have returned its partial content yet.
    # Events contain public text only, never private model reasoning.
    streamed = "".join(
        str(event.payload.get("text") or "")
        for event in events.list_events(run.run_id)
        if event.type is EventType.CONTENT_DELTA
    )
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
