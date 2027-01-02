# -*- coding: utf-8 -*-
""" TTL 自动退休契约。

锁定：
1. **默认关**（``enabled=False`` 时 scheduler.start() 零任务、scan 不执行）；
2. 参数 fail-closed（enabled 只接受 0/1；天数/间隔/批量必须为正）；
3. 候选筛选：只 terminal 且 updated_at < cutoff（SQL 层不含 waiting/在途）；
4. 批量上限生效；逐条走**既有** ``retire_run``（不新增删除语义）；
5. 单条失败不阻断整批，失败原因可审计；
6. 无退休能力的 harness 安全空操作。
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone

import pytest

from Agent.runtime.lifecycle.auto_retirement import (
    AutoRetirementConfig,
    AutoRetirementScheduler,
    load_auto_retirement_config,
    scan_once,
)


class _Run:
    def __init__(self, run_id, user_id="u1"):
        self.run_id = run_id
        self.user_id = user_id


class _Harness:
    def __init__(self, candidates, *, fail_on=()):
        self.candidates = list(candidates)
        self.fail_on = set(fail_on)
        self.listed = []
        self.retired = []

    def list_retireable_runs(self, *, cutoff, limit):
        self.listed.append((cutoff, limit))
        return self.candidates[:limit]

    async def retire_run(self, run_id, actor_user_id):
        if run_id in self.fail_on:
            class _Err(Exception):
                error = type("E", (), {"details": {"reason": "site_missing"}})()

            raise _Err("boom")
        self.retired.append((run_id, actor_user_id))
        return {"run_id": run_id}


class TestConfig:
    def test_defaults_off(self):
        config = AutoRetirementConfig()
        assert config.enabled is False
        assert config.max_age_days == 30
        assert config.scan_interval_hours == 24.0
        assert config.batch_limit == 64

    def test_env_parsing(self):
        config = load_auto_retirement_config({
            "AGENT_AUTO_RETIREMENT_ENABLED": "1",
            "AGENT_AUTO_RETIREMENT_MAX_AGE_DAYS": "7",
            "AGENT_AUTO_RETIREMENT_SCAN_INTERVAL_HOURS": "6",
            "AGENT_AUTO_RETIREMENT_BATCH_LIMIT": "8",
        })
        assert config.enabled is True
        assert config.max_age_days == 7
        assert config.scan_interval_hours == 6.0
        assert config.batch_limit == 8

    @pytest.mark.parametrize("env", [
        {"AGENT_AUTO_RETIREMENT_ENABLED": "true"},
        {"AGENT_AUTO_RETIREMENT_MAX_AGE_DAYS": "0"},
        {"AGENT_AUTO_RETIREMENT_SCAN_INTERVAL_HOURS": "0"},
        {"AGENT_AUTO_RETIREMENT_BATCH_LIMIT": "0"},
        {"AGENT_AUTO_RETIREMENT_MAX_AGE_DAYS": "abc"},
    ])
    def test_invalid_fails_closed(self, env):
        with pytest.raises(ValueError):
            load_auto_retirement_config(env)

    def test_cutoff_is_now_minus_max_age(self):
        config = AutoRetirementConfig(max_age_days=10)
        delta = datetime.now(timezone.utc) - config.cutoff
        assert timedelta(days=9, hours=23) < delta < timedelta(days=10, minutes=1)


class TestScan:
    def test_retires_candidates_through_existing_path(self):
        harness = _Harness([_Run("r1"), _Run("r2", "u2")])
        config = AutoRetirementConfig(enabled=True, batch_limit=10)
        result = asyncio.run(scan_once(harness, config))
        assert result["candidates"] == 2
        assert result["retired"] == ["r1", "r2"]
        assert harness.retired == [("r1", "u1"), ("r2", "u2")]
        # 候选筛选参数：cutoff + batch_limit
        assert harness.listed[0][1] == 10

    def test_batch_limit_truncates(self):
        harness = _Harness([_Run(f"r{i}") for i in range(5)])
        config = AutoRetirementConfig(enabled=True, batch_limit=2)
        result = asyncio.run(scan_once(harness, config))
        assert result["candidates"] == 2
        assert len(harness.retired) == 2

    def test_single_failure_does_not_abort_batch(self):
        harness = _Harness([_Run("r1"), _Run("r2"), _Run("r3")],
                           fail_on={"r2"})
        config = AutoRetirementConfig(enabled=True)
        result = asyncio.run(scan_once(harness, config))
        assert result["retired"] == ["r1", "r3"]
        assert result["failed"] == [{"run_id": "r2", "reason": "site_missing"}]

    def test_harness_without_support_is_noop(self):
        class Bare:
            pass

        result = asyncio.run(scan_once(
            Bare(), AutoRetirementConfig(enabled=True)))
        assert result["candidates"] == 0
        assert result["skipped"] == "harness_without_retirement_support"


class TestScheduler:
    def test_disabled_start_is_noop(self):
        scheduler = AutoRetirementScheduler(
            _Harness([]), AutoRetirementConfig(enabled=False))
        assert scheduler.enabled is False

        async def scenario():
            await scheduler.start()
            assert scheduler._task is None
            await scheduler.stop()

        asyncio.run(scenario())

    def test_enabled_start_creates_and_stop_cancels_task(self):
        scheduler = AutoRetirementScheduler(
            _Harness([]),
            AutoRetirementConfig(enabled=True,
                                 scan_interval_hours=0.001))

        async def scenario():
            await scheduler.start()
            assert scheduler._task is not None
            await scheduler.stop()
            assert scheduler._task is None

        asyncio.run(scenario())


class TestStoreQuery:
    """SQL 层语义（不连库：以语句文本断言筛选条件）。"""

    def test_query_filters_completed_unleased_and_age(self):
        import inspect

        from Agent.infrastructure.persistence.run_store import MySqlRunStore

        source = inspect.getsource(MySqlRunStore.list_retireable_runs)
        assert "status = %s" in source
        assert "execution_token IS NULL" in source
        assert "pending_interaction IS NULL" in source
        assert "updated_at < %s" in source
        assert "LIMIT %s" in source
        # 不自动回收 failed/cancelled 或 waiting（不能仅按年龄回收）
        assert "FAILED" not in source and "CANCELLED" not in source
        assert "WAITING" not in source
