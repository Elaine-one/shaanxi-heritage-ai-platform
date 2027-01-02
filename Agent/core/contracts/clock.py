# -*- coding: utf-8 -*-
"""业务时钟单一来源：北京日历日统一从 UTC 锚点推导。

不用 ``date.today()``：生产容器未设置 ``TZ=Asia/Shanghai``，本地时区是
UTC，北京时间 0-8 点期间 ``date.today()`` 会落在前一个北京日历日。
"""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone

from Agent.core.contracts.events import utc_now

__all__ = ["BEIJING_TZ", "beijing_now", "beijing_today"]

BEIJING_TZ = timezone(timedelta(hours=8), name="Asia/Shanghai")


def beijing_now() -> datetime:
    """当前北京时间（UTC+8，带时区）。测试可 monkeypatch 本模块的 ``utc_now``。"""
    return utc_now().astimezone(BEIJING_TZ)


def beijing_today() -> date:
    """当前北京日历日（对话中"今天"的唯一口径）。"""
    return beijing_now().date()
