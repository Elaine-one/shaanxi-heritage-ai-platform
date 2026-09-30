# -*- coding: utf-8 -*-
"""heritage_db 非遗项目内容事实源 adapter（B07-C20）。

实现领域契约 :class:`HeritageProfileReader`：按稳定 heritage ID 批量读取
**业务库中已有的公开内容字段**（级别/批次、类别、地区、简介、价值、特色、
历史、代表性传承人、保护措施、相关作品、站内媒体路径），供候选行程与
HTML 报告呈现。边界与 :mod:`heritage_location_source` 同纪律：

- **独立只读 allow-list**：显式列清单（禁 ``SELECT *``）；经既有
  ``open_read_only_heritage_connection`` 建连（session 级只读 + 服务器
  强制）；本模块零 env 读取、禁写业务库；
- **只承载公开字段**：不含任何非公开列、不含用户数据；
- **列核对 fail-closed**：实际列集与期望不符立即终止（防列漂移静默错读）；
- **空值即空串**：源字段为 NULL 即空串（呈现层整段省略，不渲染占位）；
- **媒体路径白名单**：图片路径经 :func:`validate_media_path` 收紧为
  ``/media/`` 前缀的站内相对路径——该值最终会写入 ``img`` 属性，
  非法形态在**进领域层时**即被拒绝（不是等到渲染时过滤）；
- 单行数据不合法不炸整体：该行缺席处理（呈现层退化为无内容，
  排程结构不受影响——内容属呈现增强，非排程必需）。

同步 pymysql 经 ``asyncio.to_thread`` 包装，不阻塞事件循环。
"""

from __future__ import annotations

import asyncio
import json
from typing import Callable, Mapping, Sequence

from Agent.domain.itinerary.travel_planning import (
    HeritageProjectProfile,
    validate_media_path,
)
from Agent.knowledge.heritage_source import (
    SOURCE_DATABASE,
    SOURCE_TABLE,
    open_read_only_heritage_connection,
)

__all__ = [
    "HeritageProfileReaderError",
    "MySqlHeritageProfileReader",
    "PROFILE_SELECT_COLUMNS",
    "profile_from_row",
]

#: 显式列清单（独立 allow-list；全部为公开内容字段）。
PROFILE_SELECT_COLUMNS = (
    "id", "name", "category", "level", "batch", "region", "description",
    "value", "features", "history", "inheritors", "protection_measures",
    "related_works", "status", "main_image_url", "gallery_image_urls",
)

#: 数据库列 → 领域字段（文本类；NULL 即空串）。
_TEXT_COLUMN_MAP = (
    ("category", "category"),
    ("level", "level"),
    ("batch", "batch"),
    ("region", "region"),
    ("description", "introduction"),
    ("value", "value"),
    ("features", "features"),
    ("history", "history"),
    ("inheritors", "inheritors"),
    ("protection_measures", "protection"),
    ("related_works", "related_works"),
    # ``status`` 在业务库承载的是「存续状况」叙述文本（非发布开关）。
    ("status", "transmission_status"),
)

#: 图集上限（超出部分不进入候选/报告；仅截断展示，不改事实源）。
MAX_IMAGE_PATHS = 6


class HeritageProfileReaderError(Exception):
    """项目内容读取失败（固定文案；不含凭据/连接串/SQL 正文）。"""


def _text(value: object) -> str:
    """文本列 → 领域字符串（NULL 与非字符串一律空串）。"""
    if value is None:
        return ""
    if isinstance(value, bytes):
        return value.decode("utf-8", errors="replace")
    return value if isinstance(value, str) else str(value)


def _image_path(value: object) -> str:
    """单图路径：非法形态返回空串（该项无图），不炸整行。"""
    path = _text(value)
    if not path:
        return ""
    try:
        return validate_media_path(path, "项目主图路径")
    except Exception:
        return ""


def _image_paths(value: object) -> tuple[str, ...]:
    """JSON 图集列 → 站内路径元组（非法项跳过；保持源序、去重）。"""
    if value is None:
        return ()
    if isinstance(value, (bytes, bytearray)):
        value = value.decode("utf-8", errors="replace")
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except (TypeError, ValueError):
            return ()
    if not isinstance(value, (list, tuple)):
        return ()
    paths: list[str] = []
    seen: set[str] = set()
    for item in value:
        path = _image_path(item)
        if path and path not in seen:
            seen.add(path)
            paths.append(path)
        if len(paths) >= MAX_IMAGE_PATHS:
            break
    return tuple(paths)


def profile_from_row(row: Mapping) -> HeritageProjectProfile | None:
    """行 → 项目内容事实；单行不合法即缺席（不阻塞其余项目）。

    提为模块级函数是为了让条件查询面（``heritage_query_source``）复用
    **同一份**映射：列→字段对照、NULL 即空串、``status`` 承载存续状况、
    站内媒体路径白名单这几处最容易在第二份实现里走样。
    """
    values: dict[str, str] = {}
    try:
        for column, field in _TEXT_COLUMN_MAP:
            values[field] = _text(row.get(column))
        return HeritageProjectProfile(
            heritage_id=f"heritage-{row['id']}",
            name=_text(row.get("name")),
            main_image_path=_image_path(row.get("main_image_url")),
            image_paths=_image_paths(row.get("gallery_image_urls")),
            **values,
        )
    except Exception:
        return None


class MySqlHeritageProfileReader:
    """heritage_db 项目内容读取器（只读；连接工厂可注入测试）。"""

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

    async def read_profiles(
        self, heritage_ids: Sequence[str],
    ) -> Mapping[str, HeritageProjectProfile]:
        """按稳定 ID 批量读取公开内容事实（缺失 ID 不在返回映射中）。"""
        db_ids = sorted({
            int(value.rsplit("-", 1)[1])
            for value in heritage_ids
            if value and value.rsplit("-", 1)[-1].isdigit()
        })
        if not db_ids:
            return {}
        rows = await asyncio.to_thread(self._fetch_rows, db_ids)
        profiles: dict[str, HeritageProjectProfile] = {}
        for row in rows:
            profile = profile_from_row(row)
            if profile is not None:
                profiles[profile.heritage_id] = profile
        return profiles

    # ── 读取 ────────────────────────────────────────────────────────────

    def _fetch_rows(self, db_ids: Sequence[int]) -> list[dict]:
        placeholders = ", ".join(["%s"] * len(db_ids))
        query = (
            f"SELECT {', '.join(PROFILE_SELECT_COLUMNS)} "
            f"FROM {SOURCE_TABLE} WHERE id IN ({placeholders})"
        )
        try:
            connection = self._connection_factory(
                host=self._host, port=self._port, user=self._user,
                password=self._password, database=self._database,
                connect_timeout=self._connect_timeout,
            )
        except Exception as exc:
            raise HeritageProfileReaderError(
                "项目内容连接失败（安全终止）",
            ) from exc
        try:
            cursor = None
            try:
                cursor = connection.cursor()
                cursor.execute(query, tuple(db_ids))
                columns = [item[0] for item in cursor.description or ()]
                if set(columns) != set(PROFILE_SELECT_COLUMNS):
                    # 列漂移 fail-closed：绝不按错位列静默错读事实。
                    raise HeritageProfileReaderError(
                        "项目内容列结构不匹配（安全终止）",
                    )
                raw_rows = cursor.fetchall()
            finally:
                if cursor is not None:
                    try:
                        cursor.close()
                    except Exception:
                        pass
        except HeritageProfileReaderError:
            raise
        except Exception as exc:
            raise HeritageProfileReaderError(
                "项目内容读取失败（安全终止）",
            ) from exc
        finally:
            try:
                connection.close()
            except Exception:
                pass
        if not isinstance(raw_rows, tuple):
            raise HeritageProfileReaderError("项目内容读取失败（安全终止）")
        return [
            dict(zip(PROFILE_SELECT_COLUMNS, row)) for row in raw_rows
        ]
