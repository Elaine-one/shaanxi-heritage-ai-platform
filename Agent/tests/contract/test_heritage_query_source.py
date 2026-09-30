# -*- coding: utf-8 -*-
"""heritage_db 条件查询源 adapter 契约（B07-C33）。

固化 ``heritage_query_source.py`` 的边界——这是模型侧唯一能触达业务库的
入口，因此断言集中在"防线"而非"功能"：

- **只读 allow-list**：SQL 用显式列名（无 ``SELECT *``）、一律带 ``LIMIT``、
  排序固定 ``ORDER BY id ASC``（"最相关"不由数据库猜）。
- **条件绑定**：条件只生成 ``AND`` 连接的参数化子句，值走参数绑定；
  文本一律绑成 ``%文本%``，本层**不做** LIKE 转义（元字符在 domain 构造期
  已拒收）。
- **列漂移 fail-closed**：实际返回列与 allow-list 不一致即报错，绝不按
  错位列静默错读事实。
- **错误文案不含凭据**：连接失败/查询失败/列不匹配三类固定文案，不带
  连接串、SQL 正文或键值。
- **行映射复用同一份**：``status`` 承载存续状况、``description`` 即
  ``introduction``、媒体路径走白名单、单行不合法即缺席不炸整体。
"""

from __future__ import annotations

import asyncio

import pytest

from Agent.domain.itinerary.travel_planning import (
    HeritageQuerySpec,
    LocationPrecision,
)
from Agent.infrastructure.travel.heritage_location_source import (
    LOCATION_SELECT_COLUMNS,
)
from Agent.infrastructure.travel.heritage_profile_source import (
    PROFILE_SELECT_COLUMNS,
)
from Agent.infrastructure.travel.heritage_query_source import (
    HeritageQuerySourceError,
    MySqlHeritageQuerySource,
)

_PASSWORD = "test-password-placeholder"  # 测试占位值，非真实凭据


class _FakeCursor:

    def __init__(self, rows, columns):
        self._rows = rows
        self.description = [(c,) for c in columns]
        self.executed = None
        self.closed = False

    def execute(self, query, params=None):
        self.executed = (query, params)

    def fetchall(self):
        return tuple(self._rows)

    def close(self):
        self.closed = True


class _FakeConnection:

    def __init__(self, rows, columns):
        self._cursor = _FakeCursor(rows, columns)
        self.closed = False

    def cursor(self):
        return self._cursor

    def close(self):
        self.closed = True


def _source(connection):
    return MySqlHeritageQuerySource(
        host="db", port=3306, user="ro", password=_PASSWORD,
        connection_factory=lambda **kwargs: connection,
    )


def _profile_row(**overrides):
    """按 ``PROFILE_SELECT_COLUMNS`` 列序构造一行（默认值可覆盖）。"""
    values = {
        "id": 11, "name": "安塞腰鼓", "category": "传统舞蹈", "level": "国家级",
        "batch": "第一批", "region": "陕西省延安市", "description": "简介正文",
        "value": "价值正文", "features": "特色正文", "history": "历史正文",
        "inheritors": "传承人正文", "protection_measures": "保护措施正文",
        "related_works": "相关作品正文", "status": "存续状况正文",
        "main_image_url": "/media/heritage/11/main.jpg",
        "gallery_image_urls": '["/media/heritage/11/a.jpg", "/etc/passwd"]',
    }
    values.update(overrides)
    return tuple(values[column] for column in PROFILE_SELECT_COLUMNS)


def _location_row(**overrides):
    values = {
        "id": 11, "name": "安塞腰鼓", "category": "传统舞蹈",
        "region": "陕西省延安市", "latitude": 36.86, "longitude": 109.32,
    }
    values.update(overrides)
    return tuple(values[column] for column in LOCATION_SELECT_COLUMNS)


def _run(coro_factory):
    return asyncio.run(coro_factory())


# ── SQL 形态 ─────────────────────────────────────────────────────────────

class TestQueryShape:

    def _executed(self, connection):
        return connection._cursor.executed

    def test_explicit_columns_limit_and_order(self):
        connection = _FakeConnection([_profile_row()], list(PROFILE_SELECT_COLUMNS))
        spec = HeritageQuerySpec(name_contains="腰鼓", limit=3)

        _run(lambda: _source(connection).query_profiles(spec))

        query, params = self._executed(connection)
        assert query.startswith(
            "SELECT " + ", ".join(PROFILE_SELECT_COLUMNS) + " FROM ",
        )
        assert "*" not in query
        assert "ORDER BY id ASC" in query
        assert query.endswith("LIMIT %s")
        # limit 是最后一个绑定参数，由 spec 在构造期约束，不由模型直传 SQL。
        assert params == ("%腰鼓%", 3)

    def test_heritage_id_binds_integer_not_text(self):
        connection = _FakeConnection([_profile_row()], list(PROFILE_SELECT_COLUMNS))
        spec = HeritageQuerySpec(heritage_id="heritage-11")

        _run(lambda: _source(connection).query_profiles(spec))

        query, params = self._executed(connection)
        assert "id = %s" in query
        assert params[0] == 11  # 主键走整数，避免字符串比较走不上索引
        assert "LIKE" not in query

    def test_multiple_conditions_are_anded_in_fixed_order(self):
        connection = _FakeConnection([_profile_row()], list(PROFILE_SELECT_COLUMNS))
        spec = HeritageQuerySpec(
            name_contains="腰鼓", category="传统舞蹈", region="延安",
        )

        _run(lambda: _source(connection).query_profiles(spec))

        query, params = self._executed(connection)
        assert query.count("AND") == 2
        assert query.index("name LIKE %s") < query.index("category LIKE %s")
        assert query.index("category LIKE %s") < query.index("region LIKE %s")
        assert params == ("%腰鼓%", "%传统舞蹈%", "%延安%", spec.limit)

    def test_same_spec_produces_same_sql(self):
        first = _FakeConnection([_profile_row()], list(PROFILE_SELECT_COLUMNS))
        second = _FakeConnection(
            [_location_row()], list(LOCATION_SELECT_COLUMNS),
        )

        _run(lambda: _source(first).query_profiles(
            HeritageQuerySpec(region="延安"),
        ))
        _run(lambda: _source(second).query_locations(
            HeritageQuerySpec(region="延安"),
        ))

        # 条件子句与列无关地稳定（列不同、where 相同）。
        assert self._executed(first)[0].split(" WHERE ")[1] == (
            self._executed(second)[0].split(" WHERE ")[1]
        )

    def test_locations_use_the_location_allow_list(self):
        connection = _FakeConnection([_location_row()], list(LOCATION_SELECT_COLUMNS))

        _run(lambda: _source(connection).query_locations(
            HeritageQuerySpec(region="延安"),
        ))

        query = self._executed(connection)[0]
        assert "SELECT " + ", ".join(LOCATION_SELECT_COLUMNS) + " FROM " in query
        assert "description" not in query


# ── 行 → 领域对象 ────────────────────────────────────────────────────────

class TestRowMapping:

    def test_profile_mapping_reuses_the_shared_one(self):
        connection = _FakeConnection([_profile_row()], list(PROFILE_SELECT_COLUMNS))

        profiles = _run(lambda: _source(connection).query_profiles(
            HeritageQuerySpec(heritage_id="heritage-11"),
        ))

        profile = profiles[0]
        assert profile.heritage_id == "heritage-11"
        assert profile.introduction == "简介正文"          # description 列
        assert profile.transmission_status == "存续状况正文"  # status 列
        assert profile.main_image_path == "/media/heritage/11/main.jpg"
        # 站内媒体白名单：非法路径被丢弃而不是原样带出。
        assert profile.image_paths == ("/media/heritage/11/a.jpg",)

    def test_null_text_columns_become_empty_strings(self):
        row = _profile_row(description=None, status=None, level=None)
        connection = _FakeConnection([row], list(PROFILE_SELECT_COLUMNS))

        profiles = _run(lambda: _source(connection).query_profiles(
            HeritageQuerySpec(name_contains="腰鼓"),
        ))

        assert profiles[0].introduction == ""
        assert profiles[0].transmission_status == ""
        assert profiles[0].level == ""

    def test_invalid_row_is_absent_not_fatal(self):
        rows = [_profile_row(id=11), _profile_row(id=12, name="   ")]
        connection = _FakeConnection(rows, list(PROFILE_SELECT_COLUMNS))

        profiles = _run(lambda: _source(connection).query_profiles(
            HeritageQuerySpec(region="延安"),
        ))

        assert [p.heritage_id for p in profiles] == ["heritage-11"]

    def test_location_precision_follows_coordinates(self):
        rows = [_location_row(), _location_row(id=21, latitude=None,
                                               longitude=None)]
        connection = _FakeConnection(rows, list(LOCATION_SELECT_COLUMNS))

        locations = _run(lambda: _source(connection).query_locations(
            HeritageQuerySpec(region="延安"),
        ))

        assert locations[0].precision is LocationPrecision.EXACT
        assert locations[0].longitude == "109.32"
        assert locations[1].precision is LocationPrecision.REGION
        assert locations[1].longitude is None

    def test_rows_keep_database_order(self):
        rows = [_profile_row(id=11), _profile_row(id=21, name="秦腔")]
        connection = _FakeConnection(rows, list(PROFILE_SELECT_COLUMNS))

        profiles = _run(lambda: _source(connection).query_profiles(
            HeritageQuerySpec(region="陕西"),
        ))

        assert [p.heritage_id for p in profiles] == [
            "heritage-11", "heritage-21",
        ]


# ── fail-closed ──────────────────────────────────────────────────────────

class TestFailClosed:

    def test_column_drift_fails_closed(self):
        drifted = list(LOCATION_SELECT_COLUMNS)
        drifted[-1] = "lng"
        connection = _FakeConnection([_location_row()], drifted)

        with pytest.raises(HeritageQuerySourceError) as excinfo:
            _run(lambda: _source(connection).query_locations(
                HeritageQuerySpec(region="延安"),
            ))

        assert "列结构" in str(excinfo.value)

    def test_connect_failure_raises_source_error(self):
        def factory(**kwargs):
            raise RuntimeError("connection refused for user ro")

        source = MySqlHeritageQuerySource(
            host="db", port=3306, user="ro", password=_PASSWORD,
            connection_factory=factory,
        )

        with pytest.raises(HeritageQuerySourceError) as excinfo:
            _run(lambda: source.query_profiles(
                HeritageQuerySpec(region="延安"),
            ))

        assert str(excinfo.value) == "非遗查询连接失败（安全终止）"

    def test_execute_failure_raises_source_error(self):
        class _BrokenCursor(_FakeCursor):
            def execute(self, query, params=None):
                raise RuntimeError("syntax error near 'SELECT secret'")

        connection = _FakeConnection([], list(PROFILE_SELECT_COLUMNS))
        connection._cursor = _BrokenCursor([], list(PROFILE_SELECT_COLUMNS))

        with pytest.raises(HeritageQuerySourceError) as excinfo:
            _run(lambda: _source(connection).query_profiles(
                HeritageQuerySpec(region="延安"),
            ))

        assert str(excinfo.value) == "非遗查询失败（安全终止）"

    def test_error_text_never_contains_credentials(self):
        def factory(**kwargs):
            raise RuntimeError(f"auth failed: {kwargs}")

        source = MySqlHeritageQuerySource(
            host="db", port=3306, user="ro", password=_PASSWORD,
            connection_factory=factory,
        )

        with pytest.raises(HeritageQuerySourceError) as excinfo:
            _run(lambda: source.query_profiles(
                HeritageQuerySpec(region="延安"),
            ))

        text = str(excinfo.value)
        assert _PASSWORD not in text
        assert "ro" not in text.replace("（安全终止）", "")

    def test_non_tuple_fetchall_is_rejected(self):
        class _ListCursor(_FakeCursor):
            def fetchall(self):
                return list(self._rows)

        connection = _FakeConnection([], list(PROFILE_SELECT_COLUMNS))
        connection._cursor = _ListCursor(
            [_profile_row()], list(PROFILE_SELECT_COLUMNS),
        )

        with pytest.raises(HeritageQuerySourceError):
            _run(lambda: _source(connection).query_profiles(
                HeritageQuerySpec(region="延安"),
            ))

    def test_connection_and_cursor_closed_on_success(self):
        connection = _FakeConnection(
            [_profile_row()], list(PROFILE_SELECT_COLUMNS),
        )

        _run(lambda: _source(connection).query_profiles(
            HeritageQuerySpec(region="延安"),
        ))

        assert connection.closed is True
        assert connection._cursor.closed is True

    def test_connection_closed_even_when_mapping_fails(self):
        connection = _FakeConnection([_profile_row()], ["id", "name"])

        with pytest.raises(HeritageQuerySourceError):
            _run(lambda: _source(connection).query_profiles(
                HeritageQuerySpec(region="延安"),
            ))

        assert connection.closed is True
