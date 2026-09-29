# -*- coding: utf-8 -*-
"""非遗项目知识库补足来源 adapter（B07-C20）。

实现领域契约 :class:`Agent.domain.travel_planner_engine.KnowledgeFillSource`：
枚举业务库中可补足的非遗项目稳定 ID。用途是把用户已选项目不足时的
行程补足到合理密度——三级偏好「手动勾选 ＞ 其余收藏 ＞ 知识库补足」的
第三级在生产环境的实现。

**「已发布」口径**：``heritage_api_heritage`` 全表即平台已发布的非遗项目
语料（该表无发布开关列；``status`` 列承载的是**存续状况**叙述文本，不是
状态机字段——勿按字面误读为发布状态）。本 adapter 因此以全表为已发布集。

边界：独立只读 allow-list（单列 ``id``，禁 ``SELECT *``）；复用既有
``open_read_only_heritage_connection``（session 级只读 + 服务器强制）；
本模块零 env 读取、禁写业务库；**排序与上限不在本模块**——本模块只如实
枚举候选集合，按地理就近选谁、补几个由规划引擎决定（确定性策略归属
领域层，不散落在 adapter）。

同步 pymysql 经 ``asyncio.to_thread`` 包装，不阻塞事件循环。
"""

from __future__ import annotations

import asyncio
from typing import Callable, Sequence

from Agent.knowledge.heritage_source import (
    SOURCE_DATABASE,
    SOURCE_TABLE,
    open_read_only_heritage_connection,
)

__all__ = [
    "HeritageFillSourceError",
    "MySqlHeritageKnowledgeFillSource",
]

#: 显式列清单（单列 allow-list）。
_FILL_SELECT_COLUMNS = ("id",)


class HeritageFillSourceError(Exception):
    """补足来源读取失败（固定文案；不含凭据/连接串/SQL 正文）。"""


class MySqlHeritageKnowledgeFillSource:
    """已发布非遗项目 ID 枚举（只读；连接工厂可注入测试）。"""

    def __init__(
        self, *,
        host: str, port: int, user: str, password: str,
        database: str = SOURCE_DATABASE,
        connect_timeout: int = 10,
        connection_factory: Callable[..., object] | None = None,
    ) -> None:
        self._host = host
        self._port = port
        self._user = user
        self._password = password
        self._database = database
        self._connect_timeout = connect_timeout
        self._connection_factory = (
            connection_factory or open_read_only_heritage_connection
        )

    async def list_published_heritage_ids(self) -> tuple[str, ...]:
        """返回已发布项目稳定 ID（升序；实现方保证只读）。"""
        db_ids = await asyncio.to_thread(self._fetch_ids)
        return tuple(f"heritage-{value}" for value in db_ids)

    def _fetch_ids(self) -> Sequence[int]:
        query = (
            f"SELECT {', '.join(_FILL_SELECT_COLUMNS)} "
            f"FROM {SOURCE_TABLE} ORDER BY id"
        )
        try:
            connection = self._connection_factory(
                host=self._host, port=self._port, user=self._user,
                password=self._password, database=self._database,
                connect_timeout=self._connect_timeout,
            )
        except Exception as exc:
            raise HeritageFillSourceError(
                "补足来源连接失败（安全终止）",
            ) from exc
        try:
            cursor = None
            try:
                cursor = connection.cursor()
                cursor.execute(query)
                columns = [item[0] for item in cursor.description or ()]
                if set(columns) != set(_FILL_SELECT_COLUMNS):
                    raise HeritageFillSourceError(
                        "补足来源列结构不匹配（安全终止）",
                    )
                raw_rows = cursor.fetchall()
            finally:
                if cursor is not None:
                    try:
                        cursor.close()
                    except Exception:
                        pass
        except HeritageFillSourceError:
            raise
        except Exception as exc:
            raise HeritageFillSourceError(
                "补足来源读取失败（安全终止）",
            ) from exc
        finally:
            try:
                connection.close()
            except Exception:
                pass
        if not isinstance(raw_rows, tuple):
            raise HeritageFillSourceError("补足来源读取失败（安全终止）")
        return [
            int(row[0]) for row in raw_rows
            if isinstance(row[0], int) and not isinstance(row[0], bool)
        ]
