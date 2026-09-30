# -*- coding: utf-8 -*-
"""heritage_db 非遗项目地点事实源 adapter（B07-C11-E）。

实现领域契约 :class:`HeritageLocationReader`：按稳定 heritage ID 批量
读取公开地点事实（稳定 ID/名称/类别/地区/坐标），供确定性规划引擎
排程使用。边界：

- **独立只读 allow-list**：显式列清单（禁 ``SELECT *``）；经既有
  ``open_read_only_heritage_connection`` 建连（session 级只读 + 服务器
  强制），凭据由组合根显式传入，本模块零 env 读取；禁写业务库；
- 坐标缺失即 ``region`` 精度（不编造坐标）；缺席 ID 不进入返回映射
  （调用方据此生成待确认项）；
- 同步 pymysql 经 ``asyncio.to_thread`` 包装，不阻塞事件循环；
- 列核对 fail-closed：实际列集与期望不符立即终止（防列漂移静默错读）。
"""

from __future__ import annotations

import asyncio
from typing import Callable, Mapping, Sequence

from Agent.core.contracts import ErrorCode
from Agent.domain.planning_draft.planning import validate_heritage_id
from Agent.domain.itinerary.travel_planning import (
    HeritageProjectLocation,
    LocationPrecision,
)
from Agent.knowledge.heritage_source import (
    SOURCE_DATABASE,
    SOURCE_TABLE,
    open_read_only_heritage_connection,
)
from Agent.runtime import HarnessRuntimeError

__all__ = [
    "HeritageLocationReaderError",
    "LOCATION_SELECT_COLUMNS",
    "MySqlHeritageLocationReader",
    "location_from_row",
]

#: 显式列清单（独立 allow-list；不含任何非公开字段）。
LOCATION_SELECT_COLUMNS = (
    "id", "name", "category", "region", "latitude", "longitude",
)


class HeritageLocationReaderError(Exception):
    """地点事实读取失败（固定文案；不含凭据/连接串/SQL 正文）。"""


def _reader_error() -> HarnessRuntimeError:
    return HarnessRuntimeError.from_error(
        code=ErrorCode.VALIDATION_ERROR,
        message="非遗项目地点事实读取失败",
    )


def _format_coord(value) -> str:
    """坐标 → 领域字符串（原值浮点化；不做静默舍入）。"""
    return str(float(value))


def location_from_row(row: Mapping) -> HeritageProjectLocation | None:
    """行 → 领域地点事实（坐标缺失即 region 精度；不编造）。

    单行不合法即返回 ``None``（该行缺席，不炸整体）。提为模块级函数是
    为了让条件查询面（``heritage_query_source``）复用**同一份**映射：
    坐标成对性、精度推理、缺坐标即 region 这几处最易漂移，两份实现迟早
    会对不上。
    """
    heritage_id = f"heritage-{row['id']}"
    longitude = row.get("longitude")
    latitude = row.get("latitude")
    has_coords = longitude is not None and latitude is not None
    try:
        return HeritageProjectLocation(
            heritage_id=heritage_id,
            name=str(row.get("name") or ""),
            region=str(row.get("region") or ""),
            category=str(row.get("category") or ""),
            longitude=_format_coord(longitude) if has_coords else None,
            latitude=_format_coord(latitude) if has_coords else None,
            precision=(
                LocationPrecision.EXACT if has_coords
                else LocationPrecision.REGION
            ),
        )
    except Exception:
        # 单行数据不合法不炸整体：缺席处理（调用方生成待确认项）。
        return None


class MySqlHeritageLocationReader:
    """heritage_db 地点事实读取器（只读；连接工厂可注入测试）。"""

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

    async def read_locations(
        self, heritage_ids: Sequence[str],
    ) -> Mapping[str, HeritageProjectLocation]:
        """按稳定 ID 批量读取公开地点事实（缺席 ID 不在返回映射中）。"""
        # 稳定 ID "heritage-<n>"（校验先行）→ 数据库整数主键。
        db_ids = sorted({
            int(validate_heritage_id(value).rsplit("-", 1)[1])
            for value in heritage_ids
        })
        if not db_ids:
            return {}
        rows = await asyncio.to_thread(self._fetch_rows, db_ids)
        facts: dict[str, HeritageProjectLocation] = {}
        for row in rows:
            fact = location_from_row(row)
            if fact is not None:
                facts[fact.heritage_id] = fact
        return facts

    def _fetch_rows(self, db_ids: Sequence[int]) -> list[dict]:
        placeholders = ", ".join(["%s"] * len(db_ids))
        query = (
            f"SELECT {', '.join(LOCATION_SELECT_COLUMNS)} "
            f"FROM {SOURCE_TABLE} WHERE id IN ({placeholders})"
        )
        try:
            connection = self._connection_factory(
                host=self._host, port=self._port, user=self._user,
                password=self._password, database=self._database,
                connect_timeout=self._connect_timeout,
            )
        except Exception as exc:
            raise HeritageLocationReaderError(
                "地点事实连接失败（安全终止）",
            ) from exc
        try:
            cursor = None
            try:
                cursor = connection.cursor()
                cursor.execute(query, tuple(db_ids))
                columns = [item[0] for item in cursor.description or ()]
                if set(columns) != set(LOCATION_SELECT_COLUMNS):
                    # 列漂移 fail-closed：绝不按错位列静默错读事实。
                    raise HeritageLocationReaderError(
                        "地点事实列结构不匹配（安全终止）",
                    )
                raw_rows = cursor.fetchall()
            finally:
                if cursor is not None:
                    try:
                        cursor.close()
                    except Exception:
                        pass
        except HeritageLocationReaderError:
            raise
        except Exception as exc:
            raise HeritageLocationReaderError(
                "地点事实读取失败（安全终止）",
            ) from exc
        finally:
            try:
                connection.close()
            except Exception:
                pass
        if not isinstance(raw_rows, tuple):  # pymysql 返回 tuple
            raise HeritageLocationReaderError("地点事实读取失败（安全终止）")
        return [
            dict(zip(LOCATION_SELECT_COLUMNS, row)) for row in raw_rows
        ]
