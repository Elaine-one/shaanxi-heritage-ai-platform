"""Start/stop a dedicated local MySQL instance without reading developer credentials.

The directory is deliberately retained for migration/recovery inspection. Never
delete a computed datadir or stop a server without verifying its identity.
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import secrets
import socket
import subprocess
import time

import pymysql


def start(binary: Path, root: Path, port: int) -> None:
    root = root.resolve()
    root.mkdir(mode=0o700, parents=True, exist_ok=False)
    # The caller chooses the location. Keep credentials and database files private
    # even if the new instance lives inside a checkout.
    (root / ".gitignore").write_text("*\n", encoding="utf-8")
    data = root / "data"
    data.mkdir()
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", port))
    hidden = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    args = [str(binary.resolve()), "--no-defaults", f"--basedir={binary.parent.parent}",
            f"--datadir={data}"]
    log_path = root / "mysql.log"
    with log_path.open("ab") as log:
        subprocess.run(args + ["--initialize-insecure", "--console"],
                       stdout=log, stderr=log, check=True, timeout=90, creationflags=hidden)
        process = subprocess.Popen(args + [f"--port={port}", "--bind-address=127.0.0.1",
                    "--mysqlx=OFF", "--console", "--innodb-buffer-pool-size=64M"],
                    stdout=log, stderr=log, creationflags=hidden)
    connection = None
    deadline = time.monotonic() + 45
    while time.monotonic() < deadline:
        if process.poll() is not None:
            raise RuntimeError(f"Isolated MySQL exited; inspect {log_path}")
        try:
            connection = pymysql.connect(host="127.0.0.1", port=port, user="root",
                                         password="", connect_timeout=2)
            break
        except pymysql.Error:
            time.sleep(0.25)
    if connection is None:
        raise RuntimeError(f"Isolated MySQL not ready; inspect {log_path}")
    password, admin_password, marker = (secrets.token_urlsafe(32) for _ in range(3))
    with connection:
        with connection.cursor() as cursor:
            cursor.execute("SELECT @@server_uuid")
            server_uuid = cursor.fetchone()[0]
            cursor.execute("CREATE DATABASE heritage_agent_v1 CHARACTER SET utf8mb4 COLLATE utf8mb4_0900_ai_ci")
            cursor.execute("CREATE DATABASE harness_test_control")
            cursor.execute("CREATE TABLE harness_test_control.instance_identity (marker VARCHAR(128) PRIMARY KEY)")
            cursor.execute("INSERT INTO harness_test_control.instance_identity VALUES (%s)", (marker,))
            cursor.execute("CREATE USER 'harness_test'@'localhost' IDENTIFIED BY %s", (password,))
            cursor.execute("GRANT ALL ON heritage_agent_v1.* TO 'harness_test'@'localhost'")
            cursor.execute("GRANT SELECT ON harness_test_control.* TO 'harness_test'@'localhost'")
            cursor.execute("ALTER USER 'root'@'localhost' IDENTIFIED BY %s", (admin_password,))
        connection.commit()
    values = dict(AGENT_DB_HOST="127.0.0.1", AGENT_DB_PORT=str(port),
                  AGENT_DB_NAME="heritage_agent_v1", AGENT_DB_USER="harness_test",
                  AGENT_DB_PASSWORD=password, AGENT_DB_POOL_SIZE="8",
                  # 集成测试与独立 MySQL 实例配套的 SQLite 路径：必须位于本实例
                  # 根目录，禁止继承开发者真实 Agent/data/runtime 文件。
                  AGENT_CHECKPOINT_DB=str((root / "checkpoint.db").resolve()),
                  AGENT_USER_MEMORY_DB=str((root / "user-memory.db").resolve()),
                  AGENT_TEST_MYSQL_UUID=server_uuid, AGENT_TEST_MYSQL_MARKER=marker)
    env_file = root / "test.env"
    env_file.write_text("\n".join(f"{key}={value}" for key, value in values.items()) + "\n", encoding="utf-8")
    (root / "admin.json").write_text(json.dumps(dict(port=port, password=admin_password,
                server_uuid=server_uuid, marker=marker, pid=process.pid)), encoding="utf-8")
    print(f"Isolated MySQL ready on 127.0.0.1:{port}; pid={process.pid}")
    print(f"Test env: {env_file}")


def stop(root: Path) -> None:
    state = json.loads((root.resolve() / "admin.json").read_text(encoding="utf-8"))
    with pymysql.connect(host="127.0.0.1", port=state["port"], user="root",
                         password=state["password"], connect_timeout=3) as connection:
        with connection.cursor() as cursor:
            cursor.execute("SELECT @@server_uuid")
            if cursor.fetchone()[0] != state["server_uuid"]:
                raise RuntimeError("Refusing shutdown: server identity mismatch")
            cursor.execute("SELECT marker FROM harness_test_control.instance_identity")
            if cursor.fetchone() != (state["marker"],):
                raise RuntimeError("Refusing shutdown: test marker mismatch")
            cursor.execute("SHUTDOWN")
    print("Isolated MySQL shutdown requested; data retained")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("start", "stop"),
                        help="start：初始化并启动隔离实例，生成 test.env 与管理员凭据；"
                             "stop：校验实例身份后安全关停（数据目录保留，供迁移/恢复检查）")
    parser.add_argument("--root", type=Path, required=True,
                        help="实例根目录，存放数据目录、日志、test.env 与 admin.json；"
                             "start 时必须是不存在的新目录")
    parser.add_argument("--mysqld", type=Path,
                        help="mysqld 可执行文件路径（仅 start 需要）")
    parser.add_argument("--port", type=int, default=33307,
                        help="监听端口，仅绑定 127.0.0.1（默认 33307）")
    options = parser.parse_args()
    if options.action == "start":
        if not options.mysqld or not options.mysqld.is_file():
            parser.error("start requires --mysqld pointing to an installed server")
        start(options.mysqld, options.root, options.port)
    else:
        stop(options.root)
