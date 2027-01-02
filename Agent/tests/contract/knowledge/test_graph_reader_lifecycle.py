"""共享驱动仅归一个读取器所有，每次读仍有自己的只读会话。"""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
from threading import Barrier, Event
from unittest.mock import Mock

import pytest

from Agent.infrastructure.knowledge_graph import GraphReadError, Neo4jHeritageGraphReader


def reader(factory, *, reuse=True):
    return Neo4jHeritageGraphReader(uri="bolt://graph", username="reader", password="fixture",
                                    driver_factory=factory, reuse_driver=reuse)


def read(instance):
    return instance.query(mode="dynasty", subject="唐", limit=1)


def test_close_before_use_does_not_connect_or_reopen():
    factory = Mock()
    instance = reader(factory)
    instance.close()
    with pytest.raises(GraphReadError):
        read(instance)
    factory.assert_not_called()


def test_concurrent_first_use_and_close_drain_distinct_sessions():
    entered = Barrier(3, timeout=5)
    resume = Event()
    sessions = []

    @contextmanager
    def session(*, default_access_mode):
        assert default_access_mode == "READ"
        handle = Mock()
        handle.execute_read.return_value = []
        sessions.append(handle)
        entered.wait()
        assert resume.wait(5)
        yield handle

    driver = Mock(session=session)
    factory = Mock(return_value=driver)
    instance = reader(factory)
    with ThreadPoolExecutor(2) as executor:
        pending = [executor.submit(read, instance) for _ in range(2)]
        try:
            entered.wait()
            instance.close()
            driver.close.assert_not_called()
            with pytest.raises(GraphReadError):
                read(instance)
        finally:
            resume.set()
        assert [f.result() for f in pending] == [[], []]
    instance.close()
    factory.assert_called_once()
    assert len(set(sessions)) == 2
    driver.close.assert_called_once()


def test_failed_creation_is_retryable_and_session_error_does_not_leak():
    driver = Mock()
    factory = Mock(side_effect=[RuntimeError("private"), driver])

    @contextmanager
    def session():
        yield Mock(execute_read=Mock(return_value=[]))

    driver.session.side_effect = [RuntimeError("private"), session()]
    with closing(reader(factory)) as instance:
        for _ in range(2):
            with pytest.raises(GraphReadError) as exc:
                read(instance)
            assert "private" not in str(exc.value)
        assert read(instance) == []
    assert factory.call_count == 2
    driver.close.assert_called_once()


def test_close_failure_is_sanitized_and_terminal():
    driver = Mock()
    driver.session.side_effect = RuntimeError("private")
    driver.close.side_effect = RuntimeError("private")
    instance = reader(Mock(return_value=driver))
    with pytest.raises(GraphReadError):
        read(instance)
    with pytest.raises(GraphReadError) as exc:
        instance.close()
    assert "private" not in str(exc.value)
    instance.close()
    driver.close.assert_called_once()


def test_default_per_read_and_reader_isolation():
    drivers = [Mock() for _ in range(4)]
    for d in drivers:
        d.session.side_effect = RuntimeError
    factory = Mock(side_effect=drivers)
    with closing(reader(factory, reuse=False)) as single, closing(reader(factory)) as first, \
            closing(reader(factory)) as second:
        for instance in (single, single, first, first, second):
            with pytest.raises(GraphReadError):
                read(instance)
        assert [d.close.call_count for d in drivers] == [1, 1, 0, 0]
    assert [d.close.call_count for d in drivers] == [1, 1, 1, 1]
