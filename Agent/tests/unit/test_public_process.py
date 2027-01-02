from datetime import datetime, timedelta, timezone
from Agent.core.contracts import RuntimeEvent
from Agent.runtime.presentation.public_process import output_presentation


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


def test_cached_tool_result_is_flagged_without_removing_audit_event():
    rows = events([
        ('content_delta', {'text': '先看行程。'}),
        ('tool_call', {'tool_call_id': 'one', 'name': 'read_working_draft'}),
        ('tool_result', {'tool_call_id': 'one', 'ok': True, 'cached': True}),
        ('content_delta', {'text': '继续。'}),
    ])
    result = output_presentation(rows, '先看行程。继续。')
    assert result['tools'][0]['status'] == 'completed'
    assert result['tools'][0]['cached'] is True


def test_record_tool_result_marks_cache_hit_from_versioned_read_content():
    from types import SimpleNamespace
    from Agent.runtime.loop.agent_kernel.execution import record_tool_result
    from Agent.runtime.tooling.tools import ToolResult

    emitted = []

    class _Projector:
        def emit(self, **payload):
            emitted.append(payload)

    ctx = SimpleNamespace(
        rt=SimpleNamespace(projector=_Projector()),
        run_id='run', thread_id='thread',
    )
    record_tool_result(
        ctx,
        ToolResult(tool_call_id='one', name='read_working_draft', ok=True,
                   content={'cache_hit': True, 'unchanged': True}),
        round_index=1, emitted=set(),
    )
    assert emitted[0]['payload']['cached'] is True
    emitted.clear()
    record_tool_result(
        ctx,
        ToolResult(tool_call_id='two', name='read_working_draft', ok=True,
                   content={'days': []}),
        round_index=2, emitted=set(),
    )
    assert 'cached' not in emitted[0]['payload']


def test_elapsed_excludes_user_waiting_gap_after_interaction_request():
    base = datetime(2026, 12, 5, tzinfo=timezone.utc)
    rows = [
        RuntimeEvent(run_id='run', thread_id='thread', event_id=1, type='context_status',
                     timestamp=base, payload={}),
        RuntimeEvent(run_id='run', thread_id='thread', event_id=2, type='interaction_request',
                     timestamp=base + timedelta(seconds=5), payload={}),
        RuntimeEvent(run_id='run', thread_id='thread', event_id=3, type='content_delta',
                     timestamp=base + timedelta(seconds=75), payload={'text': '回答'}),
        RuntimeEvent(run_id='run', thread_id='thread', event_id=4, type='tool_call',
                     timestamp=base + timedelta(seconds=78),
                     payload={'tool_call_id': 'one', 'name': 'lookup_travel_weather'}),
        RuntimeEvent(run_id='run', thread_id='thread', event_id=5, type='content_delta',
                     timestamp=base + timedelta(seconds=85), payload={'text': '完成'}),
    ]
    result = output_presentation(rows, '回答完成')
    # 5s（提问前）+ 3s（恢复后工具前）+ 7s = 15s，不含 70s 等用户回答。
    assert result['elapsed_ms'] == 15000


def test_only_already_public_thinking_events_are_used_and_display_is_bounded():
    rows = events([('thinking_delta', {'text': '公开思考' * 10000}),
        ('content_delta', {'text': '回答'}), ('done', {})])
    result = output_presentation(rows, '回答')
    assert len(result['thinking']) == 32000 and result['thinking_truncated']
    assert result['commentary'] == []


def test_thinking_duration_accumulates_active_frames_and_skips_user_waiting():
    base = datetime(2026, 12, 5, tzinfo=timezone.utc)

    def stamped(rows):
        return [RuntimeEvent(run_id='run', thread_id='thread', event_id=i + 1,
            type=kind, timestamp=base + timedelta(seconds=offset), payload=payload)
            for i, (kind, offset, payload) in enumerate(rows)]

    rows = stamped([
        ('thinking_delta', 0, {'text': '思考一'}),
        ('thinking_delta', 8, {'text': '思考二'}),
        ('interaction_request', 10, {}),           # 挂起等答 60s 不计入。
        ('thinking_delta', 70, {'text': '思考三'}),
        ('tool_call', 72, {'tool_call_id': 'one', 'name': 'lookup_travel_weather'}),
        ('thinking_delta', 80, {'text': '思考四'}),  # 工具帧不清锚点：10s 计入。
        ('content_delta', 82, {'text': '回答'}),
    ])
    result = output_presentation(rows, '回答')
    # 8s（帧1→帧2）+ 0（挂起后首帧重新起算）+ 10s（跨工具间隔）= 18s。
    assert result['thinking_duration_ms'] == 18000
    assert result['thinking'] == '思考一思考二思考三思考四'


def test_thinking_duration_is_zero_without_thinking_events():
    rows = events([('content_delta', {'text': '回答'}),
        ('tool_call', {'tool_call_id': 'one', 'name': 'query_heritage'}),
        ('tool_result', {'tool_call_id': 'one', 'ok': True})])
    result = output_presentation(rows, '回答')
    assert result['thinking'] == '' and result['thinking_duration_ms'] == 0


def test_presentation_is_persisted_without_rewriting_audited_text_or_duplicating_it():
    from types import SimpleNamespace
    from Agent.runtime.presentation.transcript_output import persist_visible_output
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
