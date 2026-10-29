# -*- coding: utf-8 -*-
"""Runtime Event 契约测试（正式规格 §8）。

验证事件 schema、词表完备性、时间戳约束与内存 store 的
event_id 单调分配 / after_event_id 续传语义。
"""

from datetime import datetime

import pytest
from pydantic import ValidationError

from Agent.core.contracts import (
    EventType,
    InMemoryRuntimeEventStore,
    RuntimeEvent,
    new_run_id,
    new_thread_id,
)


class TestEventTypeVocabulary:
    """事件词表必须与正式规格 §8 逐字一致（12 种；B07-C17 增 sources、
    B07-D22 增 thinking_delta）。"""

    EXPECTED = {
        "content_delta", "thinking_delta", "status", "progress", "tool_call",
        "tool_result", "interaction_request", "plan_preview", "plan_committed", "report_saved",
        "sources", "error", "done", "model_usage", "context_status",
    }

    def test_vocabulary_exact_match(self):
        assert {t.value for t in EventType} == self.EXPECTED

    def test_no_hidden_reasoning_semantics(self):
        """progress 是安全 action summary；词表中不得出现思维链类事件。

        ``thinking_delta``（B07-D22）是**显式**过程通道（独立类型、投影受
        ``AGENT_STREAM_THINKING`` 控制），不属于本禁令针对的"伪装进 progress
        的隐藏推理"；禁止的是把推理命名为 reasoning/thought 等混入语义事件。
        """
        forbidden = {"reasoning", "thought", "chain_of_thought", "raw_llm"}
        assert not forbidden & {t.value for t in EventType}


class TestRuntimeEventSchema:
    """事件必填字段与约束。"""

    def _event(self, **overrides):
        base = dict(
            run_id=new_run_id(),
            thread_id=new_thread_id(),
            type=EventType.CONTENT_DELTA,
            payload={"text": "你好"},
        )
        base.update(overrides)
        return RuntimeEvent(**base)

    def test_required_fields_present(self):
        event = self._event()
        assert event.run_id and event.thread_id
        assert event.type is EventType.CONTENT_DELTA
        assert isinstance(event.timestamp, datetime)
        assert event.timestamp.tzinfo is not None, "时间戳必须带时区（UTC）"

    def test_naive_timestamp_rejected(self):
        with pytest.raises(ValidationError):
            self._event(timestamp=datetime(2026, 1, 1))

    def test_missing_run_id_rejected(self):
        with pytest.raises(ValidationError):
            RuntimeEvent(thread_id=new_thread_id(), type=EventType.DONE)

    def test_unknown_type_rejected(self):
        with pytest.raises(ValidationError):
            self._event(type="not_in_vocabulary")

    def test_frozen_immutability(self):
        event = self._event()
        with pytest.raises(ValidationError):
            event.run_id = new_run_id()

    def test_with_event_id_returns_copy(self):
        event = self._event()
        stamped = event.with_event_id(7)
        assert stamped.event_id == 7
        assert event.event_id == 0, "原事件不可变"


class TestInMemoryEventStore:
    """内存替身：单调 event_id、游标续传、隔离性。"""

    def test_event_ids_monotonic_per_run(self):
        store = InMemoryRuntimeEventStore()
        run_id, thread_id = new_run_id(), new_thread_id()
        ids = [
            store.append(
                RuntimeEvent(run_id=run_id, thread_id=thread_id, type=EventType.STATUS)
            ).event_id
            for _ in range(5)
        ]
        assert ids == [1, 2, 3, 4, 5], "event_id 必须在同一 Run 内单调递增"

    def test_counters_isolated_between_runs(self):
        store = InMemoryRuntimeEventStore()
        first = store.append(
            RuntimeEvent(run_id=new_run_id(), thread_id=new_thread_id(), type=EventType.DONE)
        )
        second = store.append(
            RuntimeEvent(run_id=new_run_id(), thread_id=new_thread_id(), type=EventType.DONE)
        )
        assert first.event_id == 1 and second.event_id == 1, "不同 Run 的 event_id 相互独立"

    def test_list_events_after_cursor(self):
        """D-09 Clarification：retention 窗口内按 event_id 续传，不重复不遗漏。"""
        store = InMemoryRuntimeEventStore()
        run_id, thread_id = new_run_id(), new_thread_id()
        for event_type in (EventType.STATUS, EventType.CONTENT_DELTA,
                           EventType.CONTENT_DELTA, EventType.DONE):
            store.append(RuntimeEvent(run_id=run_id, thread_id=thread_id, type=event_type))

        replay = store.list_events(run_id, after_event_id=2)
        assert [e.event_id for e in replay] == [3, 4]
        assert replay[0].type is EventType.CONTENT_DELTA
        assert replay[1].type is EventType.DONE

    def test_list_events_unknown_run_empty(self):
        store = InMemoryRuntimeEventStore()
        assert store.list_events(new_run_id()) == []

    def test_list_events_returns_in_order(self):
        store = InMemoryRuntimeEventStore()
        run_id, thread_id = new_run_id(), new_thread_id()
        appended = [
            store.append(
                RuntimeEvent(run_id=run_id, thread_id=thread_id, type=EventType.PROGRESS)
            )
            for _ in range(4)
        ]
        listed = store.list_events(run_id)
        assert [e.event_id for e in listed] == [e.event_id for e in appended]
