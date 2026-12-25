# -*- coding: utf-8 -*-
"""integration 层 conftest。

- 目录内全部测试由本 conftest 自动打 ``integration`` 标记（其余层的
 目录 marker 由根 ``Agent/tests/conftest.py`` 统一映射）；
- MySQL 集成测试门：环境变量 ``AGENT_DB_*`` 齐备且
 ``AGENT_DB_NAME == heritage_agent_v1`` 才运行，否则整目录
 skip 并说明原因（默认回归门不依赖 MySQL）；
- 启动前断言连接的数据库名精确匹配；每测试用唯一 ID 天然隔离 + 结束后
 定向 DELETE 清理本测试前缀数据；绝不 drop/truncate schema。
"""

from __future__ import annotations

import os

import pytest


def _load_test_db_env() -> None:
    """测试专用 env 装载（仅本目录；生产代码路径不读 backend/.env）。

    显式 opt-in：设置 ``AGENT_DB_ENV_FILE`` 指向隔离实例的 dotenv 文件
    （由 ``scripts/harness_test_mysql.py`` 生成）。文件支持两种形态：
    Django 形态的 ``DB_HOST/DB_PORT/DB_USER/DB_PASSWORD`` 映射为
    ``AGENT_DB_*``；Agent 形态的 ``AGENT_DB_*`` 同义键直接采用
    （同名已存在时不覆盖）。仅当 dotenv 文件显式提供
    ``AGENT_CORPUS_DB_*`` 时才映射该五项只读语料源凭据；绝不从
    ``DB_USER``/``DB_PASSWORD`` 或 canonical 持久化凭据回退推导。安全边界：
    - 库名**强制**为 ``heritage_agent_v1``，不读文件中的任何库名；
    - 已显式设置的 AGENT_DB_* 不覆盖；
    - POOL_SIZE 未设置时默认 4。
 """
    path = os.environ.get("AGENT_DB_ENV_FILE")
    if not path:
        return
    base = os.path.dirname(__file__)
    resolved = path if os.path.isabs(path) else os.path.normpath(
        os.path.join(base, path)
    )
    if not os.path.isfile(resolved):
        raise RuntimeError(
            f"AGENT_DB_ENV_FILE 指向的文件不存在: {resolved}"
        )
    path = resolved
    values: dict[str, str] = {}
    with open(path, "r", encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, value = line.split("=", 1)
            values[key.strip()] = value.strip()
    mapping = {
        # Django 形态的 dotenv（如 backend/.env）：DB_* → AGENT_DB_*
        "DB_HOST": "AGENT_DB_HOST",
        "DB_PORT": "AGENT_DB_PORT",
        "DB_USER": "AGENT_DB_USER",
        "DB_PASSWORD": "AGENT_DB_PASSWORD",
        # Agent 形态的 dotenv：已按 Agent 命名写好的同义键直接采用；
        # 两种形态都支持，同名键已存在时不覆盖（见下方 guard）。
        "AGENT_DB_HOST": "AGENT_DB_HOST",
        "AGENT_DB_PORT": "AGENT_DB_PORT",
        "AGENT_DB_USER": "AGENT_DB_USER",
        "AGENT_DB_PASSWORD": "AGENT_DB_PASSWORD",
        # 持久化组合与长期记忆的隔离 SQLite 路径（由 harness_test_mysql.py
        # 生成在实例根目录；不继承开发者真实 Agent/data/runtime）。
        "AGENT_CHECKPOINT_DB": "AGENT_CHECKPOINT_DB",
        "AGENT_USER_MEMORY_DB": "AGENT_USER_MEMORY_DB",
        "AGENT_TEST_MYSQL_UUID": "AGENT_TEST_MYSQL_UUID",
        "AGENT_TEST_MYSQL_MARKER": "AGENT_TEST_MYSQL_MARKER",
    }
    for src, dst in mapping.items():
        if not os.environ.get(dst) and values.get(src):
            os.environ[dst] = values[src]
    corpus_source_keys = (
        "AGENT_CORPUS_DB_HOST",
        "AGENT_CORPUS_DB_PORT",
        "AGENT_CORPUS_DB_NAME",
        "AGENT_CORPUS_DB_USER",
        "AGENT_CORPUS_DB_PASSWORD",
    )
    for key in corpus_source_keys:
        if not os.environ.get(key) and values.get(key):
            os.environ[key] = values[key]
    os.environ.setdefault("AGENT_DB_NAME", "heritage_agent_v1")
    os.environ.setdefault("AGENT_DB_POOL_SIZE", "4")


def pytest_addoption(parser):
    parser.addoption(
        "--db-env-file", action="store", default=None,
        help="测试专用 dotenv 文件路径（仅 integration 目录 env 装载使用）",
    )


def pytest_configure(config):
    global _DB_READY, requires_mysql
    path = config.getoption("db_env_file")
    if path:
        os.environ["AGENT_DB_ENV_FILE"] = path
    _load_test_db_env()
    _DB_READY = _db_env_ready()
    requires_mysql = pytest.mark.skipif(not _DB_READY[0], reason=_DB_READY[1])


_load_test_db_env()


@pytest.fixture(scope="session", autouse=True)
def isolated_mysql_guard():
    """Runs before module/function fixtures, including their schema migrations."""
    ready, _ = _db_env_ready()
    if not ready:
        return
    from Agent.infrastructure.persistence import load_persistence_config
    from Agent.infrastructure.persistence.connection import PersistenceConnectionPool
    from Agent.tests.integration.mysql_safety import verify_isolated_mysql

    expected_uuid = os.environ.get("AGENT_TEST_MYSQL_UUID", "")
    expected_marker = os.environ.get("AGENT_TEST_MYSQL_MARKER", "")
    if not expected_uuid or not expected_marker:
        pytest.fail("Refusing MySQL integration: use an explicit isolated instance, not Agent/.env")
    pool = PersistenceConnectionPool(load_persistence_config())
    try:
        with pool.transaction() as cursor:
            verify_isolated_mysql(cursor, expected_uuid=expected_uuid, expected_marker=expected_marker)
    finally:
        pool.close()


def pytest_collection_modifyitems(config, items):
    for item in items:
        item.add_marker(pytest.mark.integration)


def _db_env_ready() -> tuple[bool, str]:
    required = [
        "AGENT_DB_HOST",
        "AGENT_DB_PORT",
        "AGENT_DB_NAME",
        "AGENT_DB_USER",
        "AGENT_DB_PASSWORD",
        "AGENT_DB_POOL_SIZE",
    ]
    missing = [key for key in required if not os.environ.get(key)]
    if missing:
        return False, (
            "缺少环境变量: " + ", ".join(missing)
            + "（AGENT_DB_* 未配置时 MySQL 集成测试整体 skip，"
              "默认回归门不依赖 MySQL）"
        )
    name = os.environ["AGENT_DB_NAME"].strip()
    if name != "heritage_agent_v1":
        return False, (
            f"AGENT_DB_NAME={name!r} 不是授权库名 "
            "heritage_agent_v1（安全门：拒绝连接未授权数据库）"
        )
    return True, "ok"


_DB_READY = _db_env_ready()

requires_mysql = pytest.mark.skipif(
    not _DB_READY[0], reason=f"MySQL 集成测试前置不满足: {_DB_READY[1]}"
)
