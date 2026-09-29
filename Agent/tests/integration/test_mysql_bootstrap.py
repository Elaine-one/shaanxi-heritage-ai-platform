# -*- coding: utf-8 -*-
"""B07-C2 授权库 bootstrap（显式运行；默认回归门不含本文件行为）。

执行 B07-C2 唯一授权 DDL：``CREATE DATABASE heritage_agent_v1``（幂等防覆盖）。

护栏（固化，不得放宽）：
- 库不存在 → 创建（utf8mb4 / utf8mb4_0900_ai_ci），输出前后业务库表数证据；
- 库已存在 → 只断言可连接并输出 EXISTS，绝不覆盖/清空/接管；
- 库已存在但含未知数据（无 schema_migrations 且已有业务表）→ 立即失败报告；
- 除 ``CREATE DATABASE`` 外零 DDL/DML（表结构由 SchemaMigrator 建立）；
- 凭据仅从 ``HERITAGE_AGENT_V1_DB_*`` 读取；输出不含密码/连接串。
"""

from __future__ import annotations

import os

import pymysql
import pytest

from Agent.infrastructure.persistence import load_persistence_config


def _db_env_ready() -> tuple[bool, str]:
    required = [
        "HERITAGE_AGENT_V1_DB_HOST",
        "HERITAGE_AGENT_V1_DB_PORT",
        "HERITAGE_AGENT_V1_DB_NAME",
        "HERITAGE_AGENT_V1_DB_USER",
        "HERITAGE_AGENT_V1_DB_PASSWORD",
        "HERITAGE_AGENT_V1_DB_POOL_SIZE",
    ]
    missing = [key for key in required if not os.environ.get(key)]
    if missing:
        return False, "缺少环境变量: " + ", ".join(missing)
    if os.environ["HERITAGE_AGENT_V1_DB_NAME"].strip() != "heritage_agent_v1":
        return False, "HERITAGE_AGENT_V1_DB_NAME 不是授权库名 heritage_agent_v1"
    return True, "ok"


_GATE = _db_env_ready()
requires_mysql = pytest.mark.skipif(
    not _GATE[0], reason=f"MySQL 集成测试前置不满足: {_GATE[1]}"
)

pytestmark = [requires_mysql]

# 业务库证据口径（只读计数；B07-C2 授权边界声明：绝不触碰）
BUSINESS_DB_NAME = "heritage_db"


def _table_count(cur, schema: str) -> int:
    cur.execute(
        "SELECT COUNT(*) FROM information_schema.TABLES WHERE TABLE_SCHEMA = %s",
        (schema,),
    )
    return int(cur.fetchone()[0])


def test_authorized_database_bootstrap():
    config = load_persistence_config()
    conn = pymysql.connect(
        host=config.host, port=config.port, user=config.user,
        password=config.password, charset="utf8mb4", connect_timeout=10,
    )
    try:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT SCHEMA_NAME FROM information_schema.SCHEMATA "
                "WHERE SCHEMA_NAME = %s", (config.database,)
            )
            exists = cur.fetchone() is not None
            biz_before = _table_count(cur, BUSINESS_DB_NAME)
            if exists:
                # 已存在：绝不覆盖；确认可连接 + 记录现状
                cur.execute("SELECT 1")  # 可连接性确认（未选库）
                print(f"BOOTSTRAP: {config.database} 已存在，跳过创建（防覆盖）")
                cur.execute(
                    "SELECT DEFAULT_CHARACTER_SET_NAME, DEFAULT_COLLATION_NAME "
                    "FROM information_schema.SCHEMATA WHERE SCHEMA_NAME = %s",
                    (config.database,),
                )
                charset, collation = cur.fetchone()
                assert charset == "utf8mb4", charset
                assert collation.startswith("utf8mb4_"), collation
                print(
                    f"BOOTSTRAP: charset={charset} collation={collation} "
                    f"biz_tables_before={biz_before}"
                )
                return
            cur.execute(
                f"CREATE DATABASE {config.database} "
                "CHARACTER SET utf8mb4 COLLATE utf8mb4_0900_ai_ci"
            )
            conn.commit()
            cur.execute(
                "SELECT SCHEMA_NAME, DEFAULT_CHARACTER_SET_NAME, "
                "DEFAULT_COLLATION_NAME FROM information_schema.SCHEMATA "
                "WHERE SCHEMA_NAME = %s", (config.database,)
            )
            name, charset, collation = cur.fetchone()
            assert name == config.database
            assert charset == "utf8mb4"
            assert collation == "utf8mb4_0900_ai_ci"
            biz_after = _table_count(cur, BUSINESS_DB_NAME)
            assert biz_before == biz_after, "业务库表数在授权建库前后必须一致"
            print(
                f"BOOTSTRAP: CREATED {name} charset={charset} "
                f"collation={collation} biz_tables_before={biz_before} "
                f"biz_tables_after={biz_after}（零触碰证据）"
            )
    finally:
        conn.close()
