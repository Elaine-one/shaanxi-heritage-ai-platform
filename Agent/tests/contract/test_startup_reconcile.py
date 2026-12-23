# -*- coding: utf-8 -*-
""" 启动扫描契约。

锁定：
1. 模式解析：缺省/空 = **report**（只读）；``enforce`` 才清理；非法值
 fail-closed 退回 report（清理不可逆，配置拼错不得当 enforce）；
2. report 模式：只列孤儿清单、**零状态改写**（``fail_orphaned_executing_runs``
 不被调用）、写报告文件（含 mode/清单/note）；
3. enforce 模式：调用既有孤儿策略并记录 affected；
4. harness 缺能力时各模式安全空操作；
5. 报告写失败不阻断启动。
"""

from __future__ import annotations

import json
from datetime import datetime, timezone

import pytest

from Agent.runtime.execution.startup_reconcile import (
    STARTUP_RECONCILE_ENV,
    StartupReconcileResult,
    reconcile_startup,
    resolve_startup_mode,
    write_reconcile_report,
)


class _Harness:
    def __init__(self, inflight=("r1", "r2")):
        self.inflight = list(inflight)
        self.swept = 0
        self.listed = 0

    def list_inflight_runs(self):
        self.listed += 1
        return list(self.inflight)

    def fail_orphaned_executing_runs(self):
        self.swept += 1
        affected, self.inflight = list(self.inflight), []
        return affected


class TestModeResolution:
    def test_default_is_report(self):
        assert resolve_startup_mode(None) == "report"
        assert resolve_startup_mode({}) == "report"
        assert resolve_startup_mode({STARTUP_RECONCILE_ENV: ""}) == "report"
        assert resolve_startup_mode({STARTUP_RECONCILE_ENV: "  "}) == "report"

    def test_explicit_enforce(self):
        assert resolve_startup_mode({STARTUP_RECONCILE_ENV: "enforce"}) == "enforce"
        assert resolve_startup_mode({STARTUP_RECONCILE_ENV: "ENFORCE"}) == "enforce"

    def test_invalid_fails_closed_to_report(self):
        for raw in ("1", "true", "yes", "cleanup", "enforced"):
            assert resolve_startup_mode({STARTUP_RECONCILE_ENV: raw}) == "report"


class TestReportMode:
    def test_report_lists_without_any_mutation(self, tmp_path):
        harness = _Harness(("run-a", "run-b"))
        result = reconcile_startup(harness, mode="report",
                                   report_dir=tmp_path)
        assert isinstance(result, StartupReconcileResult)
        assert result.inflight_run_ids == ("run-a", "run-b")
        assert result.affected_run_ids == ()
        assert harness.swept == 0  # 零状态改写
        assert harness.inflight == ["run-a", "run-b"]  # 现场保留

    def test_report_file_contains_manifest_and_note(self, tmp_path):
        harness = _Harness(("run-a",))
        result = reconcile_startup(harness, mode="report", report_dir=tmp_path,
                                   now=datetime(2026, 10, 31, 12, 0, 0,
                                                tzinfo=timezone.utc))
        assert result.report_path is not None
        payload = json.loads(open(result.report_path, encoding="utf-8").read())
        assert payload["mode"] == "report"
        assert payload["inflight_run_ids"] == ["run-a"]
        assert payload["affected_run_ids"] == []
        assert "report 模式只读" in payload["note"]
        assert "20261031T120000Z" in result.report_path  # 时间戳文件名

    def test_report_mode_survives_missing_lister(self, tmp_path):
        class Bare:
            pass

        result = reconcile_startup(Bare(), mode="report", report_dir=tmp_path)
        assert result.inflight_run_ids == () and result.affected_run_ids == ()


class TestEnforceMode:
    def test_enforce_sweeps_and_records(self, tmp_path):
        harness = _Harness(("run-a", "run-b"))
        result = reconcile_startup(harness, mode="enforce",
                                   report_dir=tmp_path)
        assert harness.swept == 1
        assert result.affected_run_ids == ("run-a", "run-b")
        assert harness.inflight == []
        payload = json.loads(open(result.report_path, encoding="utf-8").read())
        assert payload["mode"] == "enforce"
        assert payload["affected_run_ids"] == ["run-a", "run-b"]
        assert "enforce 模式" in payload["note"]

    def test_enforce_without_inflight_skips_sweep(self, tmp_path):
        harness = _Harness(())
        result = reconcile_startup(harness, mode="enforce", report_dir=tmp_path)
        assert harness.swept == 0 and result.affected_run_ids == ()

    def test_enforce_without_sweeper_does_not_crash(self, tmp_path, caplog):
        class OnlyList:
            def list_inflight_runs(self):
                return ["run-x"]

        result = reconcile_startup(OnlyList(), mode="enforce",
                                   report_dir=tmp_path)
        assert result.inflight_run_ids == ("run-x",)
        assert result.affected_run_ids == ()

    def test_unknown_mode_rejected(self, tmp_path):
        with pytest.raises(ValueError):
            reconcile_startup(_Harness(), mode="cleanup", report_dir=tmp_path)


class TestReportWriteFailure:
    def test_write_failure_returns_none_and_does_not_raise(self, tmp_path):
        blocker = tmp_path / "logs"
        blocker.write_text("not a directory", encoding="utf-8")
        path = write_reconcile_report(mode="report", inflight=["a"],
                                      affected=[], report_dir=blocker)
        assert path is None
