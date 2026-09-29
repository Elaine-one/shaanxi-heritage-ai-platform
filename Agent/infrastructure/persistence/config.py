# -*- coding: utf-8 -*-
"""canonical 持久化配置（B07-C2）。

只读专用前缀 ``HERITAGE_AGENT_V1_DB_*``，不读旧业务 ``Config``/``backend/.env``；
全部键必填、无默认值（fail-closed），缺失或非法即抛
``PersistenceConfigError``，错误信息不含密码或连接串。

边界：
- 数据库名必须精确等于 ``heritage_agent_v1``（B07-C2 用户授权边界，
  防误连业务库/其他库）；
- 字符集固定 ``utf8mb4``（与服务器默认一致），不作为可配置项；
- 本模块只解析与校验环境变量，不建立连接。
"""

from __future__ import annotations

import os

__all__ = [
    "PERSISTENCE_DB_ENV_KEYS",
    "REQUIRED_DATABASE_NAME",
    "MYSQL_CHARSET",
    "PersistenceConfig",
    "PersistenceConfigError",
    "load_persistence_config",
]

# 必填环境变量键（全部无默认值，缺失即 fail-closed）
PERSISTENCE_DB_ENV_KEYS: dict[str, str] = {
    "HERITAGE_AGENT_V1_DB_HOST": "host",
    "HERITAGE_AGENT_V1_DB_PORT": "port",
    "HERITAGE_AGENT_V1_DB_NAME": "database",
    "HERITAGE_AGENT_V1_DB_USER": "user",
    "HERITAGE_AGENT_V1_DB_PASSWORD": "password",
    "HERITAGE_AGENT_V1_DB_POOL_SIZE": "pool_size",
}

# B07-C2 用户授权的唯一数据库名
REQUIRED_DATABASE_NAME = "heritage_agent_v1"

# 连接字符集固定（与 MySQL 服务器默认 utf8mb4_0900_ai_ci 匹配）
MYSQL_CHARSET = "utf8mb4"

_ERROR_HINT = (
    "配置缺失或非法；请检查 HERITAGE_AGENT_V1_DB_* 环境变量"
    "（变量名清单见 PERSISTENCE_DB_ENV_KEYS）。"
)


class PersistenceConfigError(Exception):
    """持久化配置缺失/非法（fail-closed；错误信息不含密码）。"""


class PersistenceConfig:
    """已校验的持久化连接配置（不可变值对象）。"""

    __slots__ = ("host", "port", "database", "user", "password", "pool_size")

    def __init__(
        self,
        host: str,
        port: int,
        database: str,
        user: str,
        password: str,
        pool_size: int,
    ) -> None:
        self.host = host
        self.port = port
        self.database = database
        self.user = user
        self.password = password
        self.pool_size = pool_size

    def __repr__(self) -> str:  # 防泄漏：repr 不含密码
        return (
            "PersistenceConfig(host=%r, port=%r, database=%r, "
            "user=%r, password=***, pool_size=%r)"
            % (self.host, self.port, self.database, self.user, self.pool_size)
        )


def load_persistence_config(env: dict[str, str] | None = None) -> PersistenceConfig:
    """从环境变量加载并校验持久化配置（fail-closed）。

    - 任一键缺失 → ``PersistenceConfigError``（收集全部缺失键，不逐个抛）；
    - port/pool_size 必须为正整数；
    - database 必须精确等于 ``heritage_agent_v1``；
    - 错误信息只含键名与原因，绝不含密码值。
    """
    source = dict(os.environ if env is None else env)
    missing = [key for key in PERSISTENCE_DB_ENV_KEYS if not source.get(key)]
    if missing:
        raise PersistenceConfigError(
            "缺少必填环境变量: " + ", ".join(sorted(missing)) + "；" + _ERROR_HINT
        )

    def _int_field(key: str, field: str) -> int:
        raw = source[key].strip()
        try:
            value = int(raw)
        except ValueError:
            raise PersistenceConfigError(
                f"{key} 必须是整数，收到非整数值；{_ERROR_HINT}"
            ) from None
        if value <= 0:
            raise PersistenceConfigError(
                f"{key} 必须为正整数；{_ERROR_HINT}"
            )
        return value

    port = _int_field("HERITAGE_AGENT_V1_DB_PORT", "port")
    pool_size = _int_field("HERITAGE_AGENT_V1_DB_POOL_SIZE", "pool_size")

    # 库名精确匹配，不做 strip 等宽松化（防尾随空白等侥幸通过）
    database = source["HERITAGE_AGENT_V1_DB_NAME"]
    if database != REQUIRED_DATABASE_NAME:
        raise PersistenceConfigError(
            f"HERITAGE_AGENT_V1_DB_NAME 必须精确等于 {REQUIRED_DATABASE_NAME!r}，"
            f"收到其他值（禁止连接业务库或未授权数据库）；{_ERROR_HINT}"
        )

    host = source["HERITAGE_AGENT_V1_DB_HOST"].strip()
    user = source["HERITAGE_AGENT_V1_DB_USER"].strip()
    password = source["HERITAGE_AGENT_V1_DB_PASSWORD"]
    if not host or not user:
        raise PersistenceConfigError(
            "HERITAGE_AGENT_V1_DB_HOST / HERITAGE_AGENT_V1_DB_USER 不得为空白；"
            + _ERROR_HINT
        )

    return PersistenceConfig(
        host=host,
        port=port,
        database=database,
        user=user,
        password=password,
        pool_size=pool_size,
    )
