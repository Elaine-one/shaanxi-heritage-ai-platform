# -*- coding: utf-8 -*-
"""连接池总连接上限/等待/关闭回归（不连真实 MySQL）。"""
import threading
import time

import pytest

from Agent.infrastructure.persistence.config import PersistenceConfig
from Agent.infrastructure.persistence.connection import (
    PersistenceConnectionError,
    PersistenceConnectionPool,
)


class _FakeConn:
    def __init__(self, index):
        self.index = index
        self.closed = False
        self.rolled_back = 0

    def ping(self, reconnect=True):
        if self.closed:
            raise RuntimeError("closed")

    def rollback(self):
        self.rolled_back += 1

    def close(self):
        self.closed = True

    def cursor(self):
        raise AssertionError("not used")


def _pool(size=2, timeout=0.2):
    config = PersistenceConfig(
        host="127.0.0.1", port=3306, user="u", password="p",
        database="d", pool_size=size,
    )
    pool = PersistenceConnectionPool(config)
    created = []
    lock = threading.Lock()

    def fake_connect():
        with lock:
            conn = _FakeConn(len(created))
            created.append(conn)
        return conn

    pool._connect = fake_connect
    pool._ACQUIRE_TIMEOUT_SECONDS = timeout
    return pool, created


def test_total_active_connections_are_bounded_and_waiter_unblocks():
    pool, created = _pool(size=2, timeout=2.0)
    acquired = []

    def worker(name):
        with pool.connection() as conn:
            acquired.append((name, conn.index))
            time.sleep(0.15)

    t1 = threading.Thread(target=worker, args=("a",))
    t2 = threading.Thread(target=worker, args=("b",))
    t3 = threading.Thread(target=worker, args=("c",))
    t1.start(); t2.start()
    time.sleep(0.03)
    assert pool.active == 2
    t3.start()
    time.sleep(0.03)
    # 第 3 个线程必须等待，不得新建第 3 条连接
    assert len(created) == 2
    t1.join(timeout=3); t2.join(timeout=3); t3.join(timeout=3)
    assert len(acquired) == 3
    assert pool.active == 0
    assert len(created) == 2


def test_waiter_times_out_with_closed_error_when_saturated():
    pool, _created = _pool(size=1, timeout=0.05)
    with pool.connection():
        with pytest.raises(PersistenceConnectionError, match="连接池繁忙"):
            with pool.connection():
                pass
    assert pool.active == 0


def test_connect_failure_releases_slot_and_close_unblocks_waiter():
    pool, _created = _pool(size=1, timeout=0.2)

    def boom():
        raise PersistenceConnectionError("MySQL 建连失败")

    pool._connect = boom
    with pytest.raises(PersistenceConnectionError):
        with pool.connection():
            pass
    assert pool.active == 0
    pool.close()
    with pytest.raises(PersistenceConnectionError, match="连接池已关闭"):
        with pool.connection():
            pass
