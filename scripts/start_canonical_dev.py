# -*- coding: utf-8 -*-
"""本机 canonical 服务（8010）启动器：后台驻留 + 日志落文件。

本脚本的价值是**进程管理**，不是配置加载——``python -m
Agent.bootstrap.dev_server`` 本身就会读 ``Agent/.env`` 并以
127.0.0.1:8010 启动。本脚本在此之上多做三件事：

1. **分离启动**：父脚本退出后进程仍存活，stdout/stderr 落到
   ``logs/dev_canonical_8010.{out,err}.log``；
2. **幂等与重启**：已在监听则不重启（``--restart`` 先停旧进程再起）；
3. **兜底注入**：把 heritage_db 只读五键、``AGENT_DEV_PORT`` 与真实旅行
   能力所需的 ``AGENT_DEV_TRAVEL_PROVIDER_FACTORY`` 放进进程环境。五键是
   **Agent 侧**凭据（Django 自己不读），真相源为 ``Agent/.env``，
   ``backend/.env`` 仅作兜底——按模板配置好时，这三项注入都是幂等的
   no-op。

**凭据零回显**：脚本只读取、只注入，任何输出都不含键值。

用法::

    python scripts/start_canonical_dev.py            # 已在监听则不重启
    python scripts/start_canonical_dev.py --restart  # 先停掉旧进程再起
"""

from __future__ import annotations

import argparse
import os
import subprocess
import sys
import time
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
PORT = "8010"
TRAVEL_FACTORY = (
    "Agent.infrastructure.travel.local_assembly:build_local_travel_providers"
)
RO_DB_KEYS = (
    "AGENT_CORPUS_DB_HOST",
    "AGENT_CORPUS_DB_PORT",
    "AGENT_CORPUS_DB_NAME",
    "AGENT_CORPUS_DB_USER",
    "AGENT_CORPUS_DB_PASSWORD",
)

AGENT_ENV = REPO_ROOT / "Agent" / ".env"
BACKEND_ENV = REPO_ROOT / "backend" / ".env"


def _dotenv_subset(path: Path, keys) -> dict[str, str]:
    """取 dotenv 文件中的指定键（文件不存在返回空；不回显任何值）。"""
    values: dict[str, str] = {}
    if not path.is_file():
        return values
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        if key.strip() in keys and value.strip():
            values[key.strip()] = value.strip()
    return values


def read_ro_db_env() -> dict[str, str]:
    """读取只读五键：``Agent/.env`` 为唯一来源，``backend/.env`` 仅兜底。

    五键是 **Agent 侧**的只读凭据（Django 自己不读它们）；真相源固定在
    ``Agent/.env``（``.env.example`` 同样把它登记在 Agent 侧），只有 Agent
    侧缺项时才回落到 ``backend/.env`` 的历史副本。缺任一即失败，且任何
    输出都不回显键值。
    """
    values = _dotenv_subset(AGENT_ENV, RO_DB_KEYS)
    missing = [key for key in RO_DB_KEYS if key not in values]
    if missing:
        values.update(_dotenv_subset(BACKEND_ENV, missing))
    missing = [key for key in RO_DB_KEYS if not values.get(key)]
    if missing:
        raise SystemExit(
            "只读语料凭据缺失（已查 Agent/.env，后端副本 backend/.env 亦无）："
            + "、".join(missing)
        )
    return values


def listening_pid() -> int | None:
    """返回占用 8010 的进程号（无监听即 None）。"""
    completed = subprocess.run(
        ["powershell", "-NoProfile", "-Command",
         "(Get-NetTCPConnection -LocalPort %s -State Listen "
         "-ErrorAction SilentlyContinue | "
         "Select-Object -First 1 -ExpandProperty OwningProcess)" % PORT],
        capture_output=True, text=True,
    )
    text = (completed.stdout or "").strip()
    return int(text) if text.isdigit() else None


def stop_process(pid: int) -> None:
    subprocess.run(["powershell", "-NoProfile", "-Command",
                    f"Stop-Process -Id {pid} -Force"],
                   capture_output=True, text=True)
    for _ in range(20):
        if listening_pid() is None:
            return
        time.sleep(0.25)
    raise SystemExit(f"端口 {PORT} 仍被占用（PID {pid} 未退出）")


def wait_until_listening(proc: subprocess.Popen, timeout: float = 90.0) -> None:
    """等端口就绪；进程提前退出即以其退出码报错（启动失败不静默）。"""
    deadline = time.time() + timeout
    while time.time() < deadline:
        if proc.poll() is not None:
            raise SystemExit(
                f"canonical 启动失败（退出码 {proc.returncode}）；"
                "详见 logs/dev_canonical_8010.err.log"
            )
        if listening_pid() is not None:
            return
        time.sleep(0.5)
    raise SystemExit(f"等待 {PORT} 监听超时；详见 logs/dev_canonical_8010.err.log")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--restart", action="store_true",
                        help="若端口已占用则先停掉旧进程")
    args = parser.parse_args()

    current = listening_pid()
    if current is not None:
        if not args.restart:
            print(f"{PORT} 已在监听（PID {current}）；如需换用新代码请加 --restart")
            return 0
        stop_process(current)
        print(f"已停止旧进程 PID {current}")

    env = dict(os.environ)
    env.update(read_ro_db_env())
    env["AGENT_DEV_PORT"] = PORT
    env["AGENT_DEV_TRAVEL_PROVIDER_FACTORY"] = TRAVEL_FACTORY
    # 不注入 AGENT_DEV_MODEL_FACTORY：走 Agent/.env 的真实 canonical
    # 模型配置（本机开发组合根，不是测试替身；B07-C25 起单文件管理）。

    log_dir = REPO_ROOT / "logs"
    log_dir.mkdir(exist_ok=True)
    out = open(log_dir / "dev_canonical_8010.out.log", "w", encoding="utf-8")
    err = open(log_dir / "dev_canonical_8010.err.log", "w", encoding="utf-8")

    creationflags = 0
    if os.name == "nt":  # 分离进程：父脚本退出后 canonical 继续存活
        creationflags = (subprocess.DETACHED_PROCESS
                         | subprocess.CREATE_NEW_PROCESS_GROUP)
    proc = subprocess.Popen(
        [sys.executable, "-m", "Agent.bootstrap.dev_server"],
        cwd=str(REPO_ROOT), env=env,
        stdout=out, stderr=err, creationflags=creationflags,
    )
    wait_until_listening(proc)
    print(f"canonical 已启动：http://127.0.0.1:{PORT}"
          f"（PID {proc.pid}；真实旅行能力已装配）")
    print("日志：logs/dev_canonical_8010.{out,err}.log")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
