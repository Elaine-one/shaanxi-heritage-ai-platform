"""Read-only keyset reader for rebuilding the derived graph from heritage_db."""

from __future__ import annotations

import asyncio
from typing import Callable

from Agent.knowledge.ingestion.heritage_source import (
    SOURCE_DATABASE,
    SOURCE_TABLE,
    open_read_only_heritage_connection,
)

SYNC_COLUMNS = (
    "id", "name", "pinyin_name", "category", "level", "batch", "region", "description",
    "history", "features", "value", "status", "protection_measures",
    "inheritors", "related_works", "latitude", "longitude",
    "main_image_url", "gallery_image_urls",
)


class HeritageGraphSourceError(RuntimeError):
    """Source read failed; no SQL/credentials are exposed to callers."""


class MySqlHeritageGraphSource:
    """Read public source rows in stable ID order; this adapter never writes MySQL."""

    def __init__(self, *, host: str, port: int, user: str, password: str,
                 database: str = SOURCE_DATABASE, page_size: int = 500,
                 connection_factory: Callable[..., object] | None = None):
        if isinstance(page_size, bool) or not isinstance(page_size, int) or not 1 <= page_size <= 2000:
            raise ValueError("page_size 必须在 1 到 2000 之间")
        self._connection = connection_factory or open_read_only_heritage_connection
        self._connect = dict(host=host, port=port, user=user, password=password,
                             database=database, connect_timeout=10)
        self._page_size = page_size

    async def read_all(self) -> tuple[dict, ...]:
        return tuple(await asyncio.to_thread(self._read_all_sync))

    def _read_all_sync(self) -> list[dict]:
        query = (
            f"SELECT {', '.join(SYNC_COLUMNS)} FROM {SOURCE_TABLE} "
            "WHERE id > %s ORDER BY id ASC LIMIT %s"
        )
        try:
            connection = self._connection(**self._connect)
        except Exception as exc:
            raise HeritageGraphSourceError("非遗图谱源数据库连接失败") from exc
        rows: list[dict] = []
        last_id = 0
        try:
            cursor = connection.cursor()
            try:
                while True:
                    cursor.execute(query, (last_id, self._page_size))
                    columns = [column[0] for column in cursor.description or ()]
                    if tuple(columns) != SYNC_COLUMNS:
                        raise HeritageGraphSourceError("非遗图谱源列结构不匹配")
                    page = cursor.fetchall()
                    if not isinstance(page, (tuple, list)):
                        raise HeritageGraphSourceError("非遗图谱源返回结构无效")
                    if not page:
                        break
                    mapped = [dict(zip(SYNC_COLUMNS, row)) for row in page]
                    rows.extend(mapped)
                    last_id = int(mapped[-1]["id"])
                    if len(page) < self._page_size:
                        break
            finally:
                cursor.close()
        except HeritageGraphSourceError:
            raise
        except Exception as exc:
            raise HeritageGraphSourceError("非遗图谱源读取失败") from exc
        finally:
            try:
                connection.close()
            except Exception:
                pass
        return rows
