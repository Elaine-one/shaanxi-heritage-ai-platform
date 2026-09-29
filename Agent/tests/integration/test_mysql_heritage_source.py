# -*- coding: utf-8 -*-
"""B07-C6：heritage_db 只读 integration 检查（真实库；只读；零写入）。

边界与口径（批次验收条件）：

- 仅通过 ``open_read_only_heritage_connection`` 建立连接：连接即设置并
  校验 session 只读事务模式（服务器强制，该连接任何写入/DDL 均报错）；
- 仅执行参数化 information_schema / COUNT(*) 查询与被测 adapter 自身的
  显式列清单 SELECT；不执行任何 DDL/DML/写探测；输出仅脱敏聚合
  （分布计数、空值率、chunk 估算），不打印任何正文/URL/凭据；
- 抽取前后对业务库做证据对比：表数量、``heritage_api_heritage`` 行数、
  可用的更新时间证据（information_schema TABLES UPDATE_TIME，可能为
  NULL）——本批不修改业务库，证据必须前后一致；
- 环境门控要求独立的 ``HERITAGE_CORPUS_RO_DB_*``；该账号不得从 Django
  ``DB_*`` 或 ``HERITAGE_AGENT_V1_DB_*`` 回退推导，且仅有
  ``heritage_db`` 的 ``SELECT`` 权限。
"""

from __future__ import annotations

import os

import pytest

from Agent.knowledge.heritage_source import (
    HERITAGE_CORPUS_SCOPE,
    MAX_CONTENT_CHARS,
    SOURCE_DATABASE,
    SOURCE_TABLE,
    HeritageCorpusSource,
    MySqlHeritageCorpusSource,
    build_heritage_corpus_preview,
    open_read_only_heritage_connection,
    validate_registered_columns,
)


def _source_env_ready() -> bool:
    required = (
        "HERITAGE_CORPUS_RO_DB_HOST",
        "HERITAGE_CORPUS_RO_DB_PORT",
        "HERITAGE_CORPUS_RO_DB_NAME",
        "HERITAGE_CORPUS_RO_DB_USER",
        "HERITAGE_CORPUS_RO_DB_PASSWORD",
    )
    return all(os.environ.get(key) for key in required)


requires_mysql = pytest.mark.skipif(
    not _source_env_ready(),
    reason=(
        "HERITAGE_CORPUS_RO_DB_* 未配置（必须是独立 least-privilege 只读"
        "账号）；heritage_db 只读检查跳过"
    ),
)

CORPUS_ID = "heritage-c6-preview"


def _connect():
    return open_read_only_heritage_connection(
        host=os.environ["HERITAGE_CORPUS_RO_DB_HOST"],
        port=int(os.environ["HERITAGE_CORPUS_RO_DB_PORT"]),
        user=os.environ["HERITAGE_CORPUS_RO_DB_USER"],
        password=os.environ["HERITAGE_CORPUS_RO_DB_PASSWORD"],
        database=os.environ["HERITAGE_CORPUS_RO_DB_NAME"],
    )


def _fingerprint() -> dict:
    """业务库只读证据指纹（表数、源表行数、可用 UPDATE_TIME 证据）。"""
    conn = _connect()
    try:
        with conn.cursor() as cursor:
            cursor.execute(
                "SELECT COUNT(*) FROM information_schema.TABLES "
                "WHERE TABLE_SCHEMA = %s",
                (SOURCE_DATABASE,),
            )
            table_count = cursor.fetchone()[0]
            cursor.execute(
                "SELECT COUNT(*) FROM information_schema.COLUMNS "
                "WHERE TABLE_SCHEMA = %s AND TABLE_NAME = %s",
                (SOURCE_DATABASE, SOURCE_TABLE),
            )
            column_count = cursor.fetchone()[0]
            cursor.execute(f"SELECT COUNT(*) FROM {SOURCE_TABLE}")
            row_count = cursor.fetchone()[0]
            cursor.execute(
                "SELECT COUNT(*) FROM information_schema.TABLES "
                "WHERE TABLE_SCHEMA = %s AND UPDATE_TIME IS NOT NULL",
                (SOURCE_DATABASE,),
            )
            updated_tables = cursor.fetchone()[0]
    finally:
        conn.close()
    return {
        "table_count": table_count,
        "column_count": column_count,
        "row_count": row_count,
        "tables_with_update_time": updated_tables,
    }


@requires_mysql
class TestHeritageDbReadOnlyInspection:
    def test_account_has_only_registered_read_scope(self):
        conn = _connect()
        try:
            with conn.cursor() as cursor:
                cursor.execute("SHOW GRANTS")
                grants = tuple(row[0] for row in cursor.fetchall())
        finally:
            conn.close()
        assert len(grants) == 2
        assert any(grant.startswith("GRANT USAGE ON *.*") for grant in grants)
        assert any(
            grant.startswith("GRANT SELECT ON `heritage_db`.*")
            for grant in grants
        )

    def test_connection_enforces_session_read_only(self):
        conn = _connect()
        try:
            with conn.cursor() as cursor:
                cursor.execute("SELECT DATABASE()")
                assert cursor.fetchone()[0] == SOURCE_DATABASE
                cursor.execute("SELECT @@SESSION.TRANSACTION_READ_ONLY")
                assert cursor.fetchone()[0] == 1
        finally:
            conn.close()

    def test_table_structure_matches_registered_mapping(self):
        conn = _connect()
        try:
            with conn.cursor() as cursor:
                cursor.execute(
                    "SELECT COLUMN_NAME FROM information_schema.COLUMNS "
                    "WHERE TABLE_SCHEMA = %s AND TABLE_NAME = %s "
                    "ORDER BY ORDINAL_POSITION",
                    (SOURCE_DATABASE, SOURCE_TABLE),
                )
                columns = [row[0] for row in cursor.fetchall()]
        finally:
            conn.close()
        # 已登记映射与真实表结构一致（缺列/保留发布状态列都会拒绝）
        validate_registered_columns(set(columns))
        print(f"[盘点] {SOURCE_TABLE} 列数: {len(columns)}")

    def test_extract_and_preview_aggregates(self):
        before = _fingerprint()
        source: HeritageCorpusSource = MySqlHeritageCorpusSource(_connect)
        extraction = source.extract()
        preview = build_heritage_corpus_preview(CORPUS_ID, extraction)

        # 抽取行数与业务库行数一致（独立 COUNT 证据）
        assert extraction.row_count == before["row_count"]
        assert preview.candidate_count + preview.rejected_count == (
            extraction.row_count
        )
        # 候选 identity 唯一且稳定
        assert len(set(preview.doc_ids)) == preview.candidate_count
        assert preview.doc_ids == preview.heritage_ids
        for doc in preview.documents:
            assert doc.content.strip()
            assert len(doc.content) <= MAX_CONTENT_CHARS
            assert doc.scope == HERITAGE_CORPUS_SCOPE
        # 未确认许可：不产出可导入清单字节（fail-closed）
        assert preview.manifest_bytes is None
        assert preview.chunk_count >= preview.candidate_count

        # 抽取后业务库证据不变（零写入证据）
        after = _fingerprint()
        assert after == before

        print(
            "[盘点] 行数/候选/拒绝: "
            f"{preview.row_count}/{preview.candidate_count}/"
            f"{preview.rejected_count}"
        )
        print(f"[盘点] 类别分布: {preview.stats.by_category}")
        print(f"[盘点] 地域分布(前10): {preview.stats.by_region[:10]}")
        print(f"[盘点] 级别分布: {preview.stats.by_level}")
        print(f"[盘点] 预计 chunk 数: {preview.chunk_count}")
        print(f"[盘点] 空值统计: {preview.stats.empty_field_counts}")
        print(f"[盘点] 富文本清洗字段统计: {preview.stats.sanitized_field_counts}")
        print(
            "[盘点] 图片计数: "
            f"主图 {preview.stats.main_image_count} / "
            f"图集 {preview.stats.gallery_image_total}"
        )
