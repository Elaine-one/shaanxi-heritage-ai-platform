# -*- coding: utf-8 -*-
"""canonical 持久化配置契约测试（B07-C2）。

覆盖：专用前缀键清单、全部必填无默认（fail-closed）、库名精确锁定
``heritage_agent_v1``、正整数端口/池、错误信息不含密码、frozen/防泄漏 repr。
本文件不连接 MySQL。
"""

import pytest

from Agent.infrastructure.persistence import (
    PERSISTENCE_DB_ENV_KEYS,
    REQUIRED_DATABASE_NAME,
    MYSQL_CHARSET,
    PersistenceConfigError,
    load_persistence_config,
)


def _env(**overrides) -> dict[str, str]:
    base = {
        "HERITAGE_AGENT_V1_DB_HOST": "127.0.0.1",
        "HERITAGE_AGENT_V1_DB_PORT": "3306",
        "HERITAGE_AGENT_V1_DB_NAME": "heritage_agent_v1",
        "HERITAGE_AGENT_V1_DB_USER": "u",
        "HERITAGE_AGENT_V1_DB_PASSWORD": "secret-password",
        "HERITAGE_AGENT_V1_DB_POOL_SIZE": "4",
    }
    for key, value in overrides.items():
        if value is None:
            base.pop(key, None)
        else:
            base[key] = value
    return base


class TestEnvKeyContract:
    def test_prefix_locked(self):
        """键前缀必须全部为 HERITAGE_AGENT_V1_DB_*（不读旧 Config/DB_*）。"""
        assert PERSISTENCE_DB_ENV_KEYS, "键清单不得为空"
        for key in PERSISTENCE_DB_ENV_KEYS:
            assert key.startswith("HERITAGE_AGENT_V1_DB_"), key

    def test_six_required_keys(self):
        assert set(PERSISTENCE_DB_ENV_KEYS) == {
            "HERITAGE_AGENT_V1_DB_HOST",
            "HERITAGE_AGENT_V1_DB_PORT",
            "HERITAGE_AGENT_V1_DB_NAME",
            "HERITAGE_AGENT_V1_DB_USER",
            "HERITAGE_AGENT_V1_DB_PASSWORD",
            "HERITAGE_AGENT_V1_DB_POOL_SIZE",
        }

    def test_database_name_authorization_locked(self):
        assert REQUIRED_DATABASE_NAME == "heritage_agent_v1"
        assert MYSQL_CHARSET == "utf8mb4"


class TestFailClosed:
    def test_missing_all_keys_reports_each(self):
        with pytest.raises(PersistenceConfigError) as exc:
            load_persistence_config({})
        message = str(exc.value)
        for key in PERSISTENCE_DB_ENV_KEYS:
            assert key in message, f"缺失键 {key} 未在错误中报告"

    def test_missing_single_key(self):
        with pytest.raises(PersistenceConfigError) as exc:
            load_persistence_config(_env(HERITAGE_AGENT_V1_DB_PASSWORD=None))
        assert "HERITAGE_AGENT_V1_DB_PASSWORD" in str(exc.value)

    def test_wrong_database_name_rejected(self):
        """库名必须精确等于授权库名（防误连业务库/其他库）。"""
        for bad in ("heritage_db", "heritage_agent", "Heritage_Agent_V1",
                    "heritage_agent_v1 ", "mysql"):
            with pytest.raises(PersistenceConfigError) as exc:
                load_persistence_config(_env(HERITAGE_AGENT_V1_DB_NAME=bad))
            assert "heritage_agent_v1" in str(exc.value)

    def test_non_positive_port_rejected(self):
        for bad in ("0", "-1", "abc", ""):
            with pytest.raises(PersistenceConfigError):
                load_persistence_config(_env(HERITAGE_AGENT_V1_DB_PORT=bad))

    def test_non_positive_pool_size_rejected(self):
        for bad in ("0", "-3", "x"):
            with pytest.raises(PersistenceConfigError):
                load_persistence_config(_env(HERITAGE_AGENT_V1_DB_POOL_SIZE=bad))

    def test_blank_host_or_user_rejected(self):
        with pytest.raises(PersistenceConfigError):
            load_persistence_config(_env(HERITAGE_AGENT_V1_DB_HOST="  "))
        with pytest.raises(PersistenceConfigError):
            load_persistence_config(_env(HERITAGE_AGENT_V1_DB_USER=""))


class TestNoSecretLeakage:
    def test_error_message_never_contains_password(self):
        with pytest.raises(PersistenceConfigError) as exc:
            load_persistence_config(_env(HERITAGE_AGENT_V1_DB_PORT="abc"))
        assert "secret-password" not in str(exc.value)

    def test_repr_masks_password(self):
        config = load_persistence_config(_env())
        assert "secret-password" not in repr(config)
        assert "***" in repr(config)

    def test_valid_config_loads(self):
        config = load_persistence_config(_env())
        assert config.host == "127.0.0.1"
        assert config.port == 3306
        assert config.database == "heritage_agent_v1"
        assert config.pool_size == 4
