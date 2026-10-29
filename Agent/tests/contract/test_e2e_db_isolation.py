# -*- coding: utf-8 -*-
"""C71 e2e 数据隔离门拒绝矩阵（对抗 2026-10-24 数据库事件的防复发锁）。

固化：显式 env 文件**不构成**隔离证明——身份核验（UUID+marker）必须发生在
任何组件构建/迁移之前；缺文件、缺键、错库名、开发库指向、UUID 不匹配、
伪造 marker、端口被占都必须被拒绝；真实隔离实例端到端放行恰一次。
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from Agent.tests.e2e import browser_e2e_support as support  # noqa: E402


class _FakeCursor:
    def __init__(self, rows):
        self._rows = rows
        self.calls = []
        self._pending = None

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def execute(self, sql, params=None):
        self.calls.append(sql)
        if sql.startswith("SELECT @@server_uuid"):
            self._pending = self._rows.get("identity")
        elif sql.startswith("SELECT marker"):
            self._pending = self._rows.get("marker")

    def fetchone(self):
        return self._pending


class _FakeConnection:
    def __init__(self, rows):
        self._rows = rows
        self.closed = False

    def cursor(self):
        return _FakeCursor(self._rows)

    def close(self):
        self.closed = True


def _db_env(*, uuid="uuid-ok", marker="marker-ok", name="heritage_agent_v1", **extra):
    values = {
        "AGENT_DB_HOST": "127.0.0.1", "AGENT_DB_PORT": "33307",
        "AGENT_DB_NAME": name, "AGENT_DB_USER": "harness_test",
        "AGENT_DB_PASSWORD": "secret-not-logged",
        "AGENT_TEST_MYSQL_UUID": uuid, "AGENT_TEST_MYSQL_MARKER": marker,
    }
    values.update(extra)
    return values


class TestVerifyDbIdentity:
    def test_matching_identity_passes_and_closes_connection(self):
        connection = _FakeConnection({"identity": ("uuid-ok", "heritage_agent_v1"),
                                      "marker": ("marker-ok",)})
        assert support.verify_db_identity(_db_env(), connect=lambda **kw: connection) is True
        assert connection.closed, "身份核验后必须关闭连接（不留悬挂连接）"

    @pytest.mark.parametrize("rows,label", [
        ({"identity": ("uuid-other", "heritage_agent_v1"), "marker": ("marker-ok",)}, "uuid 不匹配（指错实例）"),
        ({"identity": ("uuid-ok", "other_db"), "marker": ("marker-ok",)}, "库名不是授权库"),
        ({"identity": ("uuid-ok", "heritage_agent_v1"), "marker": ("forged-marker",)}, "伪造 marker"),
    ])
    def test_mismatched_identity_is_refused(self, rows, label):
        with pytest.raises(RuntimeError, match="identity|marker|Refusing"):
            support.verify_db_identity(_db_env(), connect=lambda **kw: _FakeConnection(rows))

    def test_marker_table_missing_dev_db_is_refused(self):
        class Cursor(_FakeCursor):
            def execute(self, sql, params=None):
                if sql.startswith("SELECT marker"):
                    raise RuntimeError("(1146, Table 'heritage_agent_v1.harness_test_control' doesn't exist)")

        class Connection(_FakeConnection):
            def cursor(self):
                cursor = Cursor(self._rows)
                cursor._rows = self._rows
                return cursor

        connection = Connection({"identity": ("uuid-ok", "heritage_agent_v1")})
        with pytest.raises(RuntimeError):
            support.verify_db_identity(_db_env(), connect=lambda **kw: connection)


class TestIsolatedDbEnv:
    def _write(self, tmp_path, lines):
        env_file = tmp_path / "test.env"
        env_file.write_text("\n".join(lines) + "\n", encoding="utf-8")
        return env_file

    def test_missing_file_and_unset_variable_are_refused(self, tmp_path, monkeypatch):
        monkeypatch.delenv("AGENT_E2E_DB_ENV_FILE", raising=False)
        with pytest.raises(RuntimeError, match="AGENT_E2E_DB_ENV_FILE"):
            support.isolated_db_env()
        monkeypatch.setenv("AGENT_E2E_DB_ENV_FILE", str(tmp_path / "absent.env"))
        with pytest.raises(RuntimeError, match="不存在"):
            support.isolated_db_env()

    def test_partial_configuration_is_refused(self, tmp_path, monkeypatch):
        env_file = self._write(tmp_path, ["AGENT_DB_HOST=127.0.0.1", "AGENT_DB_PORT=33307"])
        monkeypatch.setenv("AGENT_E2E_DB_ENV_FILE", str(env_file))
        with pytest.raises(RuntimeError, match="缺少必需配置"):
            support.isolated_db_env()

    def test_non_canonical_database_name_is_refused(self, tmp_path, monkeypatch):
        env_file = self._write(tmp_path, [
            "AGENT_DB_HOST=127.0.0.1", "AGENT_DB_PORT=3306",
            "AGENT_DB_NAME=production", "AGENT_DB_USER=u", "AGENT_DB_PASSWORD=p",
            "AGENT_TEST_MYSQL_UUID=uuid", "AGENT_TEST_MYSQL_MARKER=m"])
        monkeypatch.setenv("AGENT_E2E_DB_ENV_FILE", str(env_file))
        with pytest.raises(RuntimeError, match="heritage_agent_v1"):
            support.isolated_db_env()

    def test_agent_env_style_file_lacks_isolation_keys(self, tmp_path, monkeypatch):
        # 开发 Agent/.env 没有 AGENT_TEST_MYSQL_*：即使被误指也过不了键检查。
        env_file = self._write(tmp_path, [
            "AGENT_DB_HOST=localhost", "AGENT_DB_PORT=3306",
            "AGENT_DB_NAME=heritage_agent_v1", "AGENT_DB_USER=root",
            "AGENT_DB_PASSWORD=dev-secret"])
        monkeypatch.setenv("AGENT_E2E_DB_ENV_FILE", str(env_file))
        with pytest.raises(RuntimeError, match="缺少必需配置.*MARKER|缺少必需配置"):
            support.isolated_db_env()

    def test_valid_file_parses_only_isolation_keys(self, tmp_path, monkeypatch):
        env_file = self._write(tmp_path, [
            "# 注释行", "AGENT_DB_HOST=127.0.0.1", "AGENT_DB_PORT=33307",
            "AGENT_DB_NAME=heritage_agent_v1", "AGENT_DB_USER=harness_test",
            "AGENT_DB_PASSWORD=x", "AGENT_TEST_MYSQL_UUID=u", "AGENT_TEST_MYSQL_MARKER=m",
            "UNRELATED_KEY=ignored"])
        monkeypatch.setenv("AGENT_E2E_DB_ENV_FILE", str(env_file))
        values = support.isolated_db_env()
        assert "UNRELATED_KEY" not in values
        assert values["AGENT_TEST_MYSQL_UUID"] == "u"


class TestAuthorizedComponentsGate:
    def test_requires_explicit_env(self):
        with pytest.raises(RuntimeError, match="显式指定隔离库"):
            support.authorized_components(None)

    def test_identity_verification_precedes_component_build(self, monkeypatch):
        """迁移入口（build_persistence_components）之前必须先做身份核验。"""
        order = []
        monkeypatch.setattr(support, "verify_db_identity",
                            lambda env: order.append("verify"))
        import Agent.infrastructure.persistence as persistence

        monkeypatch.setattr(persistence, "load_persistence_config",
                            lambda env: order.append("load-config"))
        monkeypatch.setattr(persistence, "build_persistence_components",
                            lambda config, **kw: order.append("build"))
        support.authorized_components(_db_env())
        assert order == ["verify", "load-config", "build"], (
            "身份核验必须先于组件构建/迁移：" + str(order))


class TestPortIdentity:
    def test_occupied_port_is_refused(self, monkeypatch):
        import socket as socket_module

        listening = socket_module.socket()
        listening.bind(("127.0.0.1", 0))
        listening.listen(1)
        try:
            port = listening.getsockname()[1]
            with pytest.raises(RuntimeError, match="已被其他进程占用"):
                support.ensure_port_free(port)
        finally:
            listening.close()

    def test_free_port_passes(self):
        import socket as socket_module

        probe = socket_module.socket()
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
        probe.close()
        support.ensure_port_free(port)  # 不抛即通过


class TestCleanupCoversC71ReportTables:
    def test_report_chain_tables_are_registered(self):
        registered = {table for table, _ in support._THREAD_CHILD_TABLES}
        for required in ("report_operations", "artifacts", "plan_revisions",
                         "plans", "thread_research_records"):
            assert required in registered, f"清理清单缺少 {required}（会留 orphan）"


def test_spawn_isolates_checkpoint_and_receipts_from_developer_environment(tmp_path, monkeypatch):
    captured = []
    monkeypatch.setenv("AGENT_CHECKPOINT_DB", "developer-execution.db")
    monkeypatch.setattr(support.subprocess, "Popen", lambda *a, **kw: captured.append(kw) or object())
    for _ in range(2):
        _, log = support.spawn_canonical(tmp_path / "canonical.log", db_env=_db_env())
        log.close()
    paths = [Path(value["env"]["AGENT_CHECKPOINT_DB"]) for value in captured]
    assert paths[0] != paths[1]
    assert all(path.parent == tmp_path and path.suffix == ".db" for path in paths)
    assert all(str(path) != "developer-execution.db" for path in paths)


@pytest.mark.skipif(not os.environ.get("AGENT_E2E_DB_ENV_FILE"),
                    reason="仅在实际指定隔离实例时执行端到端身份核验")
class TestRealIsolatedInstance:
    def test_configured_instance_passes_identity_verification(self):
        support.verify_db_identity(support.isolated_db_env())
