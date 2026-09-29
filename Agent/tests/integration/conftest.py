# -*- coding: utf-8 -*-
"""integration 层 conftest（B07-C2 起建立）。

- 目录内全部测试自动打 ``integration`` 标记（与 unit/component/api/contract
  各层 conftest 同模式）；
- MySQL 集成测试门：环境变量 ``HERITAGE_AGENT_V1_DB_*`` 齐备且
  ``HERITAGE_AGENT_V1_DB_NAME == heritage_agent_v1`` 才运行，否则整目录
  skip 并说明原因（默认回归门不依赖 MySQL）；
- 启动前断言连接的数据库名精确匹配；每测试用唯一 ID 天然隔离 + 结束后
  定向 DELETE 清理本测试前缀数据；绝不 drop/truncate schema。
"""

from __future__ import annotations

import os

import pytest


def _load_test_db_env() -> None:
    """测试专用 env 装载（仅本目录；生产代码路径不读 backend/.env）。

    显式 opt-in：设置 ``HERITAGE_AGENT_V1_DB_ENV_FILE`` 指向一个 dotenv 格式
    文件（如 backend/.env），从中映射 ``DB_HOST/DB_PORT/DB_USER/DB_PASSWORD``
    → ``HERITAGE_AGENT_V1_DB_*``。另外，仅当 dotenv 文件显式提供
    ``HERITAGE_CORPUS_RO_DB_*`` 时才映射该五项只读语料源凭据；绝不从
    ``DB_USER``/``DB_PASSWORD`` 或 canonical 持久化凭据回退推导。安全边界：
    - 库名**强制**为 ``heritage_agent_v1``，不读文件中的任何库名；
    - 已显式设置的 HERITAGE_AGENT_V1_DB_* 不覆盖；
    - POOL_SIZE 未设置时默认 4。
    """
    path = os.environ.get("HERITAGE_AGENT_V1_DB_ENV_FILE")
    if not path:
        # 本机开发便利回退：固定位置指针文件（内容仅路径，不含凭据）
        pointer = os.path.join(os.path.dirname(__file__), ".db_env_file")
        if os.path.isfile(pointer):
            with open(pointer, "r", encoding="utf-8") as fh:
                path = fh.read().strip()
    if not path:
        return
    base = os.path.dirname(__file__)
    resolved = path if os.path.isabs(path) else os.path.normpath(
        os.path.join(base, path)
    )
    if not os.path.isfile(resolved):
        raise RuntimeError(
            f"HERITAGE_AGENT_V1_DB_ENV_FILE 指向的文件不存在: {resolved}"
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
        "DB_HOST": "HERITAGE_AGENT_V1_DB_HOST",
        "DB_PORT": "HERITAGE_AGENT_V1_DB_PORT",
        "DB_USER": "HERITAGE_AGENT_V1_DB_USER",
        "DB_PASSWORD": "HERITAGE_AGENT_V1_DB_PASSWORD",
    }
    for src, dst in mapping.items():
        if not os.environ.get(dst) and values.get(src):
            os.environ[dst] = values[src]
    corpus_source_keys = (
        "HERITAGE_CORPUS_RO_DB_HOST",
        "HERITAGE_CORPUS_RO_DB_PORT",
        "HERITAGE_CORPUS_RO_DB_NAME",
        "HERITAGE_CORPUS_RO_DB_USER",
        "HERITAGE_CORPUS_RO_DB_PASSWORD",
    )
    for key in corpus_source_keys:
        if not os.environ.get(key) and values.get(key):
            os.environ[key] = values[key]
    os.environ.setdefault("HERITAGE_AGENT_V1_DB_NAME", "heritage_agent_v1")
    os.environ.setdefault("HERITAGE_AGENT_V1_DB_POOL_SIZE", "4")


def pytest_addoption(parser):
    parser.addoption(
        "--db-env-file", action="store", default=None,
        help="测试专用 dotenv 文件路径（仅 integration 目录 env 装载使用）",
    )


def pytest_configure(config):
    path = config.getoption("db_env_file")
    if path:
        os.environ["HERITAGE_AGENT_V1_DB_ENV_FILE"] = path


_load_test_db_env()


def pytest_collection_modifyitems(config, items):
    for item in items:
        item.add_marker(pytest.mark.integration)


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
        return False, (
            "缺少环境变量: " + ", ".join(missing)
            + "（HERITAGE_AGENT_V1_DB_* 未配置时 MySQL 集成测试整体 skip，"
              "默认回归门不依赖 MySQL）"
        )
    name = os.environ["HERITAGE_AGENT_V1_DB_NAME"].strip()
    if name != "heritage_agent_v1":
        return False, (
            f"HERITAGE_AGENT_V1_DB_NAME={name!r} 不是授权库名 "
            "heritage_agent_v1（安全门：拒绝连接未授权数据库）"
        )
    return True, "ok"


_DB_READY = _db_env_ready()

requires_mysql = pytest.mark.skipif(
    not _DB_READY[0], reason=f"MySQL 集成测试前置不满足: {_DB_READY[1]}"
)
