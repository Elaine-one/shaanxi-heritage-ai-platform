# -*- coding: utf-8 -*-
"""浏览器真实多轮验收（T5 §8.2 主体；显式 opt-in，不进 CI 门禁）。

**与 tests/e2e 的区别**：E2E 用假模型 + 临时 SQLite（隔离、可重复、进 CI）；
本脚本用**真实 provider + 真实库**（真实留痕），验证"用户真的能走通"，并
把证据（截图/请求记录/控制台错误）落盘。用户已授权真实库留痕。

**数据边界（硬约束）**：

- **不跑 migrate**（真实库 schema 由运维负责；跑 migrate 会改业务库结构）；
- 只读检查/查询非遗项目表（``Heritage``），**绝不新建或修改项目行**；
- 新建的测试数据只有：1 个唯一用户 + 其 session + 2 条收藏（指向**已存在**的
  heritage 行）+ 会话及其 Run/工作稿/事件（Agent 侧 ``heritage_agent_v1``）；
- 收尾按**精确 id** 删除本次创建的用户/session/收藏/会话（不碰任何历史数据）。

用法（CWD=仓库根；三服务已起）::

    python -m Agent.tests.acceptance.live_browser_journey --probe   # 只读探针
    python -m Agent.tests.acceptance.live_browser_journey           # 跑多轮
    python -m Agent.tests.acceptance.live_browser_journey --keep    # 保留数据备查
"""

from __future__ import annotations

import argparse
import json
import secrets
import sys
import time
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path

__all__ = ["probe", "main"]

REPO_ROOT = Path(__file__).resolve().parents[3]
BACKEND_DIR = REPO_ROOT / "backend"
EVIDENCE_DIR = REPO_ROOT / "temp" / "live-browser"

_TEST_USER_FLOOR = 900_000_000
_TEST_USER_SPAN = 9_000_000


def _django_setup():
    """初始化 Django（**真实库**：backend/.env 的 DB_*；不 migrate）。

    纯同步脚本：Playwright sync API 会在同线程留下 asyncio 状态标记，使
    Django 误判为"异步上下文"并拒绝同步 ORM。这里显式声明同步使用
    （``DJANGO_ALLOW_ASYNC_UNSAFE`` 是官方逃生门；本进程确无并发 async
    ORM 调用）。
    """
    if str(BACKEND_DIR) not in sys.path:
        sys.path.insert(0, str(BACKEND_DIR))
    import os

    os.environ.setdefault("DJANGO_ALLOW_ASYNC_UNSAFE", "1")
    os.environ.setdefault("DJANGO_SETTINGS_MODULE", "heritage_project.settings")
    import django

    django.setup()


def probe() -> dict:
    """只读探针：确认表存在、非遗项目数、库里用户数、服务健康。"""
    _django_setup()
    from django.contrib.auth.models import User
    from django.db import connection

    from heritage_api.models import Heritage

    tables = set(connection.introspection.table_names())
    result = {
        "tables_present": {
            name: name in tables for name in (
                "auth_user", "django_session", "heritage_api_heritage",
                "heritage_api_userfavorite", "heritage_api_userprofile")
        },
        "heritage_rows": Heritage.objects.count(),
        "users": User.objects.count(),
        "services": {},
    }
    for name, url in (
        ("nginx", "http://127.0.0.1/"),
        ("django_health", "http://127.0.0.1/health"),
    ):
        try:
            with urllib.request.urlopen(url, timeout=5) as response:
                result["services"][name] = response.status
        except Exception as error:  # noqa: BLE001
            result["services"][name] = type(error).__name__
    # Agent 服务：无 /health、用无凭据的 401 预期探活
    try:
        request = urllib.request.Request("http://127.0.0.1:8010/api/v1/threads")
        urllib.request.urlopen(request, timeout=5)
        result["services"]["agent"] = 200
    except urllib.error.HTTPError as error:
        result["services"]["agent"] = error.code  # 401 = 活着且拒绝匿名
    except Exception as error:  # noqa: BLE001
        result["services"]["agent"] = type(error).__name__
    return result


def _create_fixture_user() -> dict:
    """建唯一测试用户 + session + 2 条收藏（指向已存在 heritage 行）。"""
    _django_setup()
    from importlib import import_module

    from django.conf import settings
    from django.contrib.auth import login
    from django.contrib.auth.models import User
    from django.http import HttpRequest

    from heritage_api.models import Heritage, UserFavorite
    from heritage_api.user_models import UserProfile

    heritages = list(Heritage.objects.order_by("id")[:2])
    if len(heritages) < 2:
        raise RuntimeError("库里非遗项目不足 2 条，拒绝造数据（本脚本不新建 heritage 行）")
    user_id = _TEST_USER_FLOOR + secrets.randbelow(_TEST_USER_SPAN)
    username = f"live-e2e-{int(time.time())}-{secrets.token_hex(3)}"
    user = User.objects.create_user(id=user_id, username=username,
                                    email=f"{username}@example.invalid",
                                    password=secrets.token_urlsafe(16))
    UserProfile.objects.get_or_create(user=user)
    favorites = [UserFavorite.objects.create(user=user, heritage=item)
                 for item in heritages]
    engine = import_module(settings.SESSION_ENGINE)
    request = HttpRequest()
    request.session = engine.SessionStore()
    request.session.create()
    login(request, user)
    request.session.save()
    return {
        "user_id": user.pk,
        "username": username,
        "session_key": request.session.session_key,
        "favorite_ids": [item.pk for item in favorites],
        "heritage_ids": [item.pk for item in heritages],
    }


def _cleanup_user(fixture: dict) -> dict:
    """按精确 id 删除本次创建的用户及其从属行（不碰历史数据）。"""
    _django_setup()
    from django.contrib.auth.models import User
    from django.contrib.sessions.models import Session

    from heritage_api.models import UserFavorite
    from heritage_api.user_models import UserProfile

    removed = {}
    removed["favorites"] = UserFavorite.objects.filter(
        id__in=fixture["favorite_ids"]).delete()[0]
    removed["profiles"] = UserProfile.objects.filter(
        user_id=fixture["user_id"]).delete()[0]
    if fixture.get("session_key"):
        removed["sessions"] = Session.objects.filter(
            session_key=fixture["session_key"]).delete()[0]
    removed["users"] = User.objects.filter(
        id=fixture["user_id"], username=fixture["username"]).delete()[0]
    return removed


@dataclass
class JourneyStep:
    name: str
    ok: bool
    detail: str = ""
    screenshot: str | None = None
    extra: dict = field(default_factory=dict)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="浏览器真实多轮验收")
    parser.add_argument("--probe", action="store_true", help="只读探针后退出")
    parser.add_argument("--keep", action="store_true", help="保留测试数据备查")
    parser.add_argument("--with-report", action="store_true",
                        help="额外跑报告闭环（真实模型多轮工具调用，耗 token）")
    parser.add_argument("--quick", action="store_true",
                        help="只走知识问答 + 出行意图两轮（录制夹具/冒烟用）")
    parser.add_argument("--extended", action="store_true",
                        help="额外跑切后台/长会话场景（独立新会话）")
    parser.add_argument("--base-url", default="http://127.0.0.1")
    args = parser.parse_args(argv)

    if args.probe:
        print(json.dumps(probe(), ensure_ascii=False, indent=2))
        return 0

    EVIDENCE_DIR.mkdir(parents=True, exist_ok=True)
    from Agent.tests.acceptance.live_browser_scripts import run_journey

    fixture = _create_fixture_user()
    print(f"测试用户 id={fixture['user_id']} username={fixture['username']}")
    try:
        steps = run_journey(base_url=args.base_url, session_key=fixture["session_key"],
                            evidence_dir=EVIDENCE_DIR, with_report=args.with_report,
                            extended=args.extended, quick=args.quick)
    finally:
        if args.keep:
            print(f"保留测试数据：user_id={fixture['user_id']}")
        else:
            try:
                print("清理：", json.dumps(_cleanup_user(fixture), ensure_ascii=False))
            except Exception as clean_error:  # noqa: BLE001 — 清理失败不吞结果
                print(f"清理失败（需手工处理 user_id={fixture['user_id']}）："
                      f"{type(clean_error).__name__}: {clean_error}")
    failures = [step for step in steps if not step.ok]
    print("\n=== 多轮验收结果 ===")
    for step in steps:
        print(f"{'PASS' if step.ok else 'FAIL'}  {step.name}"
              + (f"  [{step.detail}]" if step.detail else ""))
    print(f"\n{len(steps) - len(failures)}/{len(steps)} 通过；证据：{EVIDENCE_DIR}")
    return 0 if not failures else 1


if __name__ == "__main__":  # pragma: no cover - CLI
    raise SystemExit(main())
