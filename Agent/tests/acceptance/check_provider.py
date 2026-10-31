# -*- coding: utf-8 -*-
"""8.2 环境自检（真实验收前置；只读，不发起模型调用除非 --minimal）。

用途：确认真实 provider 配置存在、关键隔离项正确、回放模式关闭。
**不打印任何密钥值**（只显示是否设置）。

用法（CWD=仓库根）::

    python -m Agent.tests.acceptance.check_provider            # 只查配置
    python -m Agent.tests.acceptance.check_provider --minimal  # 额外做最小真实调用

退出码：0=全部通过；1=有阻塞项。
"""

from __future__ import annotations

import argparse
import os
import sys

__all__ = ["check", "main"]

_REQUIRED_LLM = ("LLM_PROVIDER", "LLM_BASE_URL", "LLM_API_KEY", "LLM_MODEL")
_PLACEHOLDERS = {"", "changeme", "your-key", "sk-xxx", "test", "dummy"}


def _load_env() -> dict[str, str]:
    """读取 Agent/.env（不存在则用进程环境）；不依赖 dotenv 包。"""
    env = dict(os.environ)
    path = os.path.join("Agent", ".env")
    if os.path.exists(path):
        with open(path, encoding="utf-8") as handle:
            for line in handle:
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                key, _, value = line.partition("=")
                env.setdefault(key.strip(), value.strip())
    return env


def check(env: dict[str, str], *, minimal: bool = False) -> list[tuple[str, bool, str]]:
    """返回 [(检查项, 通过?, 说明)]；说明中不含任何密钥值。"""
    results: list[tuple[str, bool, str]] = []
    for key in _REQUIRED_LLM:
        value = str(env.get(key, "") or "").strip()
        ok = bool(value) and value.lower() not in _PLACEHOLDERS
        shown = ("已设置" if key == "LLM_API_KEY" and ok
                 else (value if ok else "未设置/占位"))
        results.append((f"provider 配置 {key}", ok, shown))

    replay_mode = str(env.get("AGENT_REPLAY_MODE", "") or "").strip().lower()
    results.append(("回放模式关闭（真实验收不得回放）", replay_mode in ("", "off"),
                    replay_mode or "未设置(=off)"))

    db_name = str(env.get("AGENT_DB_NAME", "") or "").strip()
    results.append(("运行库名已配置（非空）", bool(db_name), db_name or "未设置"))

    if str(env.get("AGENT_STARTUP_RECONCILE", "")).strip().lower() == "enforce":
        results.append(("启动扫描模式（真实验收前确认）", True,
                        "enforce：启动时会清理孤儿 Run"))
    if str(env.get("AGENT_AUTO_RETIREMENT_ENABLED", "")).strip() == "1":
        results.append(("自动退休开关（真实验收前确认）", True,
                        "已启用：会后台批量退休超龄 Run"))

    if minimal:
        ok, detail = _minimal_call(env)
        results.append(("最小真实调用", ok, detail))
    return results


def _minimal_call(env: dict[str, str]) -> tuple[bool, str]:
    """一次最小真实模型调用（验证凭据与连通性；失败只报类别）。"""
    try:
        from Agent.core.contracts import for_testing
        from Agent.runtime.model_provider import (
            build_canonical_production_model,
        )
        from Agent.runtime.model import ModelRequest

        import asyncio

        model = build_canonical_production_model(env, limits=for_testing())
        request = ModelRequest(thread_id="check", run_id="check",
                               user_input="回复 OK 两个字符即可。")
        response = asyncio.run(model.step(request))
        text = str(getattr(response, "content", "") or "").strip()
        return (bool(text), f"返回 {len(text)} 字符")
    except Exception as error:  # noqa: BLE001 — 只报类别，不泄露正文/密钥
        return (False, f"{type(error).__name__}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="8.2 真实验收环境自检")
    parser.add_argument("--minimal", action="store_true",
                        help="额外做一次最小真实模型调用")
    args = parser.parse_args(argv)
    results = check(_load_env(), minimal=args.minimal)
    failures = 0
    for name, ok, detail in results:
        print(f"{'PASS' if ok else 'FAIL'}  {name}  [{detail}]")
        if not ok:
            failures += 1
    print(f"\n{len(results) - failures}/{len(results)} 通过")
    return 0 if failures == 0 else 1


if __name__ == "__main__":  # pragma: no cover - CLI
    raise SystemExit(main())
