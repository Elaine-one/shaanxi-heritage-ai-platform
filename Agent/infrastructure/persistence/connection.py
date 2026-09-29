# -*- coding: utf-8 -*-
"""canonical 持久化连接池（B07-C2）。

- 基于 ``queue.Queue`` 的线程安全懒建连连接池（pymysql 同步驱动）；
- 每条连接建连时 ``init_command`` 固定 UTC 会话时区；``ping(reconnect=True)``
  恢复断连；
- ``transaction()`` 提供显式事务边界（commit/rollback）；
- 池生命周期显式：``close()`` 关闭全部连接，不依赖进程退出；
- 只使用已校验的 ``PersistenceConfig``；不打印/记录任何凭据。
"""

from __future__ import annotations

import queue
import threading
from contextlib import contextmanager
from types import TracebackType
from typing import Iterator

import pymysql
import pymysql.cursors

from .config import MYSQL_CHARSET, PersistenceConfig

__all__ = ["PersistenceConnectionPool", "PersistenceConnectionError"]


class PersistenceConnectionError(Exception):
    """连接池获取/建连失败（不携带密码）。"""


class _PooledConnection:
    """池内连接包装：归还时回到队列。"""

    __slots__ = ("conn", "pool")

    def __init__(self, conn, pool: "PersistenceConnectionPool") -> None:
        self.conn = conn
        self.pool = pool

    def release(self) -> None:
        self.pool._release(self.conn)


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

    def __init__(self, config: PersistenceConfig) -> None:
        self._config = config
        self._queue: queue.Queue = queue.Queue(maxsize=config.pool_size)
        self._lock = threading.Lock()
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
        if self._closed:
            raise PersistenceConnectionError("连接池已关闭")
        try:
            conn = self._queue.get_nowait()
        except queue.Empty:
            with self._lock:
                # 懒建连：并发场景允许按需超出初始空池，上限由使用者约束
                conn = self._connect()
            return conn
        try:
            conn.ping(reconnect=True)
        except Exception:
            try:
                conn.close()
            except Exception:
                pass
            conn = self._connect()
        return conn

    def _release(self, conn) -> None:
        if self._closed:
            try:
                conn.close()
            except Exception:
                pass
            return
        # 归还前确保事务状态干净（回滚悬挂事务，防止跨使用者污染）
        try:
            conn.rollback()
        except Exception:
            try:
                conn.close()
            except Exception:
                pass
            return
        try:
            self._queue.put_nowait(conn)
        except queue.Full:
            try:
                conn.close()
            except Exception:
                pass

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
        self._closed = True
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
    def database(self) -> str:
        return self._config.database
