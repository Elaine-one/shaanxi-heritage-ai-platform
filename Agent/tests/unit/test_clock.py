# -*- coding: utf-8 -*-
"""业务时钟单一来源：北京日历日从 UTC 锚点推导（含跨日边界）。

monkeypatch 点是 ``Agent.core.contracts.clock.utc_now``——clock 模块自己
的名字空间引用，替换后 ``beijing_now``/``beijing_today`` 在调用时取新值。
"""

from datetime import date, datetime, timedelta, timezone

import pytest

from Agent.core.contracts import clock


def _freeze_utc(now: datetime, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(clock, "utc_now", lambda: now)


def test_beijing_today_crosses_day_before_utc_midnight(monkeypatch):
    # UTC 2026-12-27 16:30 = 北京 2026-12-28 00:30：date.today() 会偏一天。
    _freeze_utc(datetime(2026, 12, 27, 16, 30, tzinfo=timezone.utc), monkeypatch)
    assert clock.beijing_today() == date(2026, 12, 28)


def test_beijing_today_same_day_early_utc_morning(monkeypatch):
    # UTC 2026-12-28 01:00 = 北京 2026-12-28 09:00：同一北京日历日。
    _freeze_utc(datetime(2026, 12, 28, 1, 0, tzinfo=timezone.utc), monkeypatch)
    assert clock.beijing_today() == date(2026, 12, 28)


def test_beijing_now_has_utc_plus_8_offset(monkeypatch):
    utc_now_value = datetime(2026, 12, 27, 16, 30, tzinfo=timezone.utc)
    _freeze_utc(utc_now_value, monkeypatch)
    now = clock.beijing_now()
    assert now.tzinfo is not None
    assert now.utcoffset() == timedelta(hours=8)
    assert now == datetime(2026, 12, 28, 0, 30, tzinfo=clock.BEIJING_TZ)
    assert now.astimezone(timezone.utc) == utc_now_value
