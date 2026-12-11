from datetime import datetime, timedelta, timezone
from Agent.core.contracts import RuntimeEvent
from Agent.runtime.public_process import output_presentation


def events(rows):
    return [RuntimeEvent(run_id='run', thread_id='thread', event_id=i+1, type=kind,
        timestamp=datetime(2026, 12, 5, tzinfo=timezone.utc) + timedelta(seconds=i), payload=payload)
        for i, (kind, payload) in enumerate(rows)]


def test_process_ranges_follow_tool_boundaries_and_keep_full_final_answer():
    rows = events([
        ('content_delta', {'text': '查询🙂完成。'}),
        ('tool_call', {'tool_call_id': 'one', 'name': 'query_heritage'}),
        ('tool_result', {'tool_call_id': 'one', 'ok': True}),
        ('content_delta', {'text': '最终回答。'}),
    ])
    result = output_presentation(rows, '查询🙂完成。最终回答。')
    assert result['commentary'] == [{'start': 0, 'end': 6}]
    assert result['tools'][0]['status'] == 'completed'
    assert result['elapsed_ms'] == 3000


def test_no_keyword_guessing_or_reclassification_when_event_text_differs():
    rows = events([('content_delta', {'text': '其他文字'}),
                   ('tool_call', {'tool_call_id': 'one', 'name': 'query_heritage'})])
    assert output_presentation(rows, '用户看到的原始回答')['commentary'] == []
    assert output_presentation(events([('content_delta', {'text': '让我介绍历史'})]), '让我介绍历史') is None


def test_questions_stay_visible_and_suffix_ranges_are_local_to_the_message():
    rows = events([('content_delta', {'text': '问题。'}), ('interaction_request', {}),
        ('content_delta', {'text': '查询。'}), ('tool_call', {'tool_call_id': 'one', 'name': 'lookup_travel_weather'}),
        ('content_delta', {'text': '回答。'})])
    assert output_presentation(rows, '问题。查询。回答。', offset=3)['commentary'] == [{'start': 0, 'end': 3}]
    assert output_presentation(rows, '问题。查询。回答。', offset=0, length=3) is None


def test_only_already_public_thinking_events_are_used_and_display_is_bounded():
    rows = events([('thinking_delta', {'text': '公开思考' * 10000}),
        ('content_delta', {'text': '回答'}), ('done', {})])
    result = output_presentation(rows, '回答')
    assert len(result['thinking']) == 32000 and result['thinking_truncated']
    assert result['commentary'] == []


def test_presentation_is_persisted_without_rewriting_audited_text_or_duplicating_it():
    from types import SimpleNamespace
    from Agent.runtime.transcript_output import persist_visible_output
    from Agent.core.contracts import RunStatus
    from Agent.threads.memory_repository import InMemoryTranscriptRepository
    rows = events([('content_delta', {'text': '公开过程。'}),
        ('tool_call', {'tool_call_id': 'one', 'name': 'query_heritage'}),
        ('tool_result', {'tool_call_id': 'one', 'ok': True}),
        ('content_delta', {'text': '最终答案。'})])
    transcript = InMemoryTranscriptRepository()
    store = SimpleNamespace(list_events=lambda _: rows)
    run = SimpleNamespace(thread_id='thread', run_id='run')
    for _ in range(2):
        persist_visible_output(transcript=transcript, events=store, run=run,
            status=RunStatus.COMPLETED, content='公开过程。最终答案。')
    messages = transcript.list_messages('thread')
    assert len(messages) == 1
    assert messages[0].content == '公开过程。最终答案。'
    assert messages[0].model_dump(mode='json')['provenance']['presentation']['commentary'] == [{'start': 0, 'end': 5}]
