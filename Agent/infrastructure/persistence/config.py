# -*- coding: utf-8 -*-
"""持久化连接配置（``AGENT_DB_*`` 专用）。

只读 ``AGENT_DB_*`` 前缀，不读取业务 ``Config`` 或 ``backend/.env``；
凭据（``AGENT_DB_USER``/``AGENT_DB_PASSWORD``）必填、无默认值，
连接位置（host/port/库名/池大小）采用本机惯例默认；缺失凭据或非法值
即抛 ``PersistenceConfigError``，错误信息不含密码或连接串。

边界：
- 数据库名必须精确等于 ``heritage_agent_v1``（部署授权的唯一库名，
  防误连业务库或其他库）；未配置时默认即该唯一授权库；
- 字符集固定 ``utf8mb4``（与服务器默认一致），不作为可配置项；
- 本模块只解析与校验环境变量，不建立连接。
"""

from __future__ import annotations

import os

__all__ = [
    "PERSISTENCE_DB_ENV_KEYS",
    "REQUIRED_DB_ENV_KEYS",
    "DEFAULT_DB_HOST",
    "DEFAULT_DB_PORT",
    "DEFAULT_DB_POOL_SIZE",
    "REQUIRED_DATABASE_NAME",
    "MYSQL_CHARSET",
    "PersistenceConfig",
    "PersistenceConfigError",
    "load_persistence_config",
]

# 连接键清单（凭据必填；连接位置缺省用下方惯例默认）
PERSISTENCE_DB_ENV_KEYS: dict[str, str] = {
    "AGENT_DB_HOST": "host",
    "AGENT_DB_PORT": "port",
    "AGENT_DB_NAME": "database",
    "AGENT_DB_USER": "user",
    "AGENT_DB_PASSWORD": "password",
    "AGENT_DB_POOL_SIZE": "pool_size",
}

#: 必须显式提供的键（凭据不回退默认）。
REQUIRED_DB_ENV_KEYS: tuple[str, ...] = (
    "AGENT_DB_USER",
    "AGENT_DB_PASSWORD",
)

#: 本机惯例默认：连接位置可省略，凭据不可省略。
DEFAULT_DB_HOST = "localhost"
DEFAULT_DB_PORT = 3306
DEFAULT_DB_POOL_SIZE = 4

# Agent 运行期唯一允许连接的持久化库
REQUIRED_DATABASE_NAME = "heritage_agent_v1"

# 连接字符集固定（与 MySQL 服务器默认 utf8mb4_0900_ai_ci 匹配）
MYSQL_CHARSET = "utf8mb4"

_ERROR_HINT = (
    "配置缺失或非法；请检查 AGENT_DB_* 环境变量"
    "（变量名与默认值清单见 PERSISTENCE_DB_ENV_KEYS）。"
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
    """从环境变量加载并校验持久化配置（凭据 fail-closed）。

    - ``AGENT_DB_USER``/``AGENT_DB_PASSWORD`` 缺失 → ``PersistenceConfigError``
      （收集全部缺失凭据键，不逐个抛）；
    - host/port/库名/池大小缺省时用本机惯例默认（localhost:3306、
      ``heritage_agent_v1``、4）；
    - port/pool_size 必须为正整数；
    - database 必须精确等于 ``heritage_agent_v1``；
    - 错误信息只含键名与原因，绝不含密码值。
    """
    source = dict(os.environ if env is None else env)
    missing = [key for key in REQUIRED_DB_ENV_KEYS if not source.get(key)]
    if missing:
        raise PersistenceConfigError(
            "缺少必填环境变量: " + ", ".join(sorted(missing)) + "；" + _ERROR_HINT
        )

    def _int_field(key: str, field: str, default: int) -> int:
        raw = (source.get(key) or "").strip()
        if not raw:
            return default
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

    port = _int_field("AGENT_DB_PORT", "port", DEFAULT_DB_PORT)
    pool_size = _int_field("AGENT_DB_POOL_SIZE", "pool_size", DEFAULT_DB_POOL_SIZE)

    # 库名精确匹配，不做 strip 等宽松化（防尾随空白等侥幸通过）
    database = source.get("AGENT_DB_NAME") or REQUIRED_DATABASE_NAME
    if database != REQUIRED_DATABASE_NAME:
        raise PersistenceConfigError(
            f"AGENT_DB_NAME 必须精确等于 {REQUIRED_DATABASE_NAME!r}，"
            f"收到其他值（禁止连接业务库或未授权数据库）；{_ERROR_HINT}"
        )

    host = (source.get("AGENT_DB_HOST") or DEFAULT_DB_HOST).strip()
    user = source["AGENT_DB_USER"].strip()
    password = source["AGENT_DB_PASSWORD"]
    if not host or not user:
        raise PersistenceConfigError(
            "AGENT_DB_HOST / AGENT_DB_USER 不得为空白；"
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
