# -*- coding: utf-8 -*-
"""canonical 持久化连接池。

- 基于 ``queue.Queue`` 的线程安全懒建连连接池（pymysql 同步驱动）；
- 每条连接建连时用 ``init_command`` 固定 UTC 会话时区，时间语义不依赖
  服务器或进程默认时区；``ping(reconnect=True)`` 在借出前恢复断连；
- ``transaction()`` 提供显式事务边界（正常提交、异常回滚）；
- 池生命周期显式：``close()`` 关闭空闲连接，不依赖进程退出；已借出的
  连接在归还时关闭；
- 只使用已校验的 ``PersistenceConfig``；错误信息不打印/记录任何凭据。
"""

from __future__ import annotations

import queue
import threading
import time
from contextlib import contextmanager
from types import TracebackType
from typing import Iterator

import pymysql
import pymysql.cursors

from .config import MYSQL_CHARSET, PersistenceConfig

__all__ = ["PersistenceConnectionPool", "PersistenceConnectionError"]


class PersistenceConnectionError(Exception):
    """连接池获取/建连失败（不携带密码）。"""


class PersistenceConnectionPool:
    """显式生命周期的 MySQL 连接池。

    用法::

        pool = PersistenceConnectionPool(config)
        try:
            with pool.transaction() as cur:
                cur.execute(...)
        finally:
            pool.close()
    """

    _ACQUIRE_TIMEOUT_SECONDS = 30.0

    def __init__(self, config: PersistenceConfig) -> None:
        self._config = config
        self._max_total = max(1, int(config.pool_size))
        self._queue: queue.Queue = queue.Queue(maxsize=self._max_total)
        self._lock = threading.Lock()
        self._condition = threading.Condition(self._lock)
        self._active = 0
        self._closed = False

    # ---- 内部 ----------------------------------------------------------

    def _connect(self):
        try:
            return pymysql.connect(
                host=self._config.host,
                port=self._config.port,
                user=self._config.user,
                password=self._config.password,
                database=self._config.database,
                charset=MYSQL_CHARSET,
                autocommit=False,
                init_command="SET time_zone = '+00:00'",
                connect_timeout=10,
                cursorclass=pymysql.cursors.Cursor,
            )
        except Exception as exc:  # noqa: BLE001 统一转换，不带凭据
            raise PersistenceConnectionError(
                f"MySQL 建连失败（host={self._config.host!r}, "
                f"port={self._config.port}, database={self._config.database!r}）: "
                f"{type(exc).__name__}"
            ) from exc

    def _acquire(self):
        deadline = time.monotonic() + self._ACQUIRE_TIMEOUT_SECONDS
        conn = None
        with self._condition:
            while True:
                if self._closed:
                    raise PersistenceConnectionError("连接池已关闭")
                try:
                    conn = self._queue.get_nowait()
                except queue.Empty:
                    if self._active >= self._max_total:
                        remaining = deadline - time.monotonic()
                        if remaining <= 0:
                            raise PersistenceConnectionError("连接池繁忙，获取连接超时")
                        self._condition.wait(remaining)
                        continue
                    self._active += 1
                    break
                self._active += 1
                break
        try:
            if conn is not None:
                try:
                    conn.ping(reconnect=True)
                    return conn
                except Exception:
                    try:
                        conn.close()
                    except Exception:
                        pass
                    conn = None
            return self._connect()
        except Exception:
            with self._condition:
                self._active = max(0, self._active - 1)
                self._condition.notify()
            raise

    def _release(self, conn) -> None:
        queued = False
        try:
            if not self._closed:
                # 归还前确保事务状态干净（回滚悬挂事务，防止跨使用者污染）
                try:
                    conn.rollback()
                    self._queue.put_nowait(conn)
                    queued = True
                except Exception:
                    pass
        finally:
            if not queued:
                try:
                    conn.close()
                except Exception:
                    pass
            with self._condition:
                self._active = max(0, self._active - 1)
                self._condition.notify()

    # ---- 公开接口 -------------------------------------------------------

    @contextmanager
    def connection(self) -> Iterator:
        """借出一条连接（自动归还）。"""
        conn = self._acquire()
        try:
            yield conn
        finally:
            self._release(conn)

    @contextmanager
    def transaction(self) -> Iterator:
        """事务边界：正常退出 commit，异常回滚并重新抛出。

        yield 的是 cursor；游标随连接归还一起废弃。
        """
        with self.connection() as conn:
            cur = conn.cursor()
            try:
                yield cur
                conn.commit()
            except Exception:
                try:
                    conn.rollback()
                except Exception:
                    pass
                raise
            finally:
                try:
                    cur.close()
                except Exception:
                    pass

    @contextmanager
    def transaction_conn(self) -> Iterator:
        """事务边界（返回连接而非游标，供需要多游标的实现使用）。"""
        with self.connection() as conn:
            try:
                yield conn
                conn.commit()
            except Exception:
                try:
                    conn.rollback()
                except Exception:
                    pass
                raise

    def close(self) -> None:
        """关闭池并断开全部空闲连接（显式生命周期）。"""
        with self._condition:
            self._closed = True
            self._condition.notify_all()
        while True:
            try:
                conn = self._queue.get_nowait()
            except queue.Empty:
                break
            try:
                conn.close()
            except Exception:
                pass

    @property
    def closed(self) -> bool:
        return self._closed

    @property
    def active(self) -> int:
        with self._condition:
            return self._active

    @property
    def max_total(self) -> int:
        return self._max_total

    @property
    def database(self) -> str:
        return self._config.database
