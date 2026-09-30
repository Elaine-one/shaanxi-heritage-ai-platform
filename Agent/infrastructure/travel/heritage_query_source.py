# -*- coding: utf-8 -*-
"""heritage_db 非遗项目条件查询源 adapter（B07-C33）。

实现领域契约 :class:`HeritageQueryReader`：按**条件**（主键 / 名称包含 /
类别包含 / 地区包含）查询公开非遗事实，供模型侧只读工具使用。与同包两个
按 ID 批量读取的事实源同纪律（独立只读 allow-list、session 级只读建连、
列核对 fail-closed、零 env 读取、禁写业务库），并在此基础上再收紧两点：

- **行数硬上限**：``spec.limit`` 由 :class:`HeritageQuerySpec` 在构造期
  校验（1~``MAX_QUERY_LIMIT``），SQL 一律带 ``LIMIT``——模型侧查询面不能
  退化成业务库导出接口；
- **LIKE 元字符拒收**：同样在 domain 构造期完成。本模块只把已净化的文本
  拼成 ``%文本%`` 作参数绑定，**不做二次转义**：转义是否成立取决于服务器
  ``sql_mode`` 是否含 ``NO_BACKSLASH_ESCAPES``，同一段 SQL 在不同实例语义
  不同，拒收才是确定性的。

为什么另起一个 adapter，而不是往既有两个读取器上加方法：既有实现供
**排程与呈现**按 ID 精确批量读取，本实现供**模型查询**按条件过滤——消费者、
边界、演进节奏都不同，且往既有 ``runtime_checkable`` 协议上加方法会让全部
既有测试替身一夜之间不再满足协议。行 → 领域对象的映射则**复用**
（:func:`location_from_row` / :func:`profile_from_row`），不写第二份。

排序：一律 ``ORDER BY id ASC``。模型提问的"最相关"不由数据库猜——需要
按空间距离排序的场景（邻近查询）在 domain 侧用 ``rank_by_distance`` 显式
计算，距离口径只有一份。

同步 pymysql 经 ``asyncio.to_thread`` 包装，不阻塞事件循环。
"""

from __future__ import annotations

import asyncio
from typing import Callable, Mapping, Sequence

from Agent.domain.itinerary.travel_planning import (
    HeritageProjectLocation,
    HeritageProjectProfile,
    HeritageQuerySpec,
)
from Agent.infrastructure.travel.heritage_location_source import (
    LOCATION_SELECT_COLUMNS,
    location_from_row,
)
from Agent.infrastructure.travel.heritage_profile_source import (
    PROFILE_SELECT_COLUMNS,
    profile_from_row,
)
from Agent.knowledge.heritage_source import (
    SOURCE_DATABASE,
    SOURCE_TABLE,
    open_read_only_heritage_connection,
)

__all__ = ["HeritageQuerySourceError", "MySqlHeritageQuerySource"]


class HeritageQuerySourceError(Exception):
    """条件查询失败（固定文案；不含凭据/连接串/SQL 正文）。"""


#: 条件 → (SQL 片段, 参数值)。顺序固定，保证同 spec 生成同一条 SQL。
def _where_clause(spec: HeritageQuerySpec) -> tuple[str, list[object]]:
    clauses: list[str] = []
    params: list[object] = []
    if spec.heritage_id is not None:
        clauses.append("id = %s")
        params.append(int(spec.heritage_id.rsplit("-", 1)[1]))
    if spec.name_contains is not None:
        clauses.append("name LIKE %s")
        params.append(f"%{spec.name_contains}%")
    if spec.category is not None:
        clauses.append("category LIKE %s")
        params.append(f"%{spec.category}%")
    if spec.region is not None:
        clauses.append("region LIKE %s")
        params.append(f"%{spec.region}%")
    # spec 构造期已拒绝零条件；此处断言式兜底（不经用户输入，静态成立）。
    return " AND ".join(clauses) or "1 = 0", params


class MySqlHeritageQuerySource:
    """heritage_db 条件查询源（只读；连接工厂可注入测试）。"""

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

    async def query_profiles(
        self, spec: HeritageQuerySpec,
    ) -> tuple[HeritageProjectProfile, ...]:
        """按条件查询公开内容事实（至多 ``spec.limit`` 条）。"""
        rows = await asyncio.to_thread(
            self._fetch_rows, spec, PROFILE_SELECT_COLUMNS,
        )
        profiles: list[HeritageProjectProfile] = []
        for row in rows:
            profile = profile_from_row(row)
            if profile is not None:  # 单行不合法即缺席，不炸整体
                profiles.append(profile)
        return tuple(profiles)

    async def query_locations(
        self, spec: HeritageQuerySpec,
    ) -> tuple[HeritageProjectLocation, ...]:
        """按条件查询公开地点事实（坐标缺失即 ``region`` 精度）。"""
        rows = await asyncio.to_thread(
            self._fetch_rows, spec, LOCATION_SELECT_COLUMNS,
        )
        locations: list[HeritageProjectLocation] = []
        for row in rows:
            fact = location_from_row(row)
            if fact is not None:
                locations.append(fact)
        return tuple(locations)

    # ── 读取 ────────────────────────────────────────────────────────────

    def _fetch_rows(
        self, spec: HeritageQuerySpec, columns: Sequence[str],
    ) -> list[dict]:
        where, params = _where_clause(spec)
        query = (
            f"SELECT {', '.join(columns)} FROM {SOURCE_TABLE} "
            f"WHERE {where} ORDER BY id ASC LIMIT %s"
        )
        bound = tuple(params) + (spec.limit,)
        try:
            connection = self._connection_factory(
                host=self._host, port=self._port, user=self._user,
                password=self._password, database=self._database,
                connect_timeout=self._connect_timeout,
            )
        except Exception as exc:
            raise HeritageQuerySourceError(
                "非遗查询连接失败（安全终止）",
            ) from exc
        try:
            cursor = None
            try:
                cursor = connection.cursor()
                cursor.execute(query, bound)
                actual = [item[0] for item in cursor.description or ()]
                if set(actual) != set(columns):
                    # 列漂移 fail-closed：绝不按错位列静默错读事实。
                    raise HeritageQuerySourceError(
                        "非遗查询列结构不匹配（安全终止）",
                    )
                raw_rows = cursor.fetchall()
            finally:
                if cursor is not None:
                    try:
                        cursor.close()
                    except Exception:
                        pass
        except HeritageQuerySourceError:
            raise
        except Exception as exc:
            raise HeritageQuerySourceError(
                "非遗查询失败（安全终止）",
            ) from exc
        finally:
            try:
                connection.close()
            except Exception:
                pass
        if not isinstance(raw_rows, tuple):  # pymysql 返回 tuple
            raise HeritageQuerySourceError("非遗查询失败（安全终止）")
        return [dict(zip(columns, row)) for row in raw_rows]
