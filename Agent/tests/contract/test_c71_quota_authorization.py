# -*- coding: utf-8 -*-
"""C71 固定授权记录与单实例锁（合成用量，零真实费用）。

缺陷回归：历史基线若在每次启动时取“最新累计”，同一新增授权会在重启或
切换脚本后重复叠加。这里证明：上限在授权时固定、重启/切脚本复用同一
上限、最新账本只用于算剩余、第二个并发实例被拒绝。
"""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "evaluation"))

from c71_spend_quota import (  # noqa: E402
    AuthorizationError,
    QuotaStop,
    SpendBreakdown,
    authorization_lock,
    create_authorization,
    execution_evidence_paths,
    load_authorization,
    quota_from_authorization,
)

BASELINE = 2_088_803
ADDITIONAL = 900_000
CAP = BASELINE + ADDITIONAL


def test_cap_is_fixed_and_restart_or_other_script_never_regrants(tmp_path):
    path = tmp_path / "authorization.json"
    record = create_authorization(path, authorization_id="c71-test-01",
                                  historical_baseline_tokens=BASELINE,
                                  additional_tokens=ADDITIONAL,
                                  measured_spend_tokens=BASELINE)
    assert record.absolute_cap_tokens == CAP == 2_988_803

    quota = quota_from_authorization(record)
    assert quota.historical_tokens == BASELINE
    assert quota.absolute_cap == CAP

    # 消耗 200,000（确认 + 未知预留）后：剩余 700,000，上限不变。
    spent = SpendBreakdown(confirmed_tokens=BASELINE + 150_000,
                           unknown_reserved_tokens=50_000)
    assert quota.remaining(spent) == 700_000
    assert quota.report(spent)["absolute_cap_tokens"] == CAP

    # 重启：重新加载同一条记录，基线仍是授权时的固定值，不是“最新累计”。
    restarted = load_authorization(path)
    assert restarted.historical_baseline_tokens == BASELINE
    assert quota_from_authorization(restarted).remaining(spent) == 700_000
    assert quota_from_authorization(restarted).absolute_cap == CAP

    # 切换脚本：两个入口读取同一记录、调用同一构造器，得到同一上限。
    for _script in ("_live_accept", "_live_card_recovery"):
        other = quota_from_authorization(load_authorization(path))
        assert other.absolute_cap == CAP
        assert other.remaining(spent) == 700_000


def test_conflicting_or_misdeclared_authorization_records_are_rejected(tmp_path):
    path = tmp_path / "authorization.json"
    create_authorization(path, authorization_id="c71-test-02",
                         historical_baseline_tokens=BASELINE,
                         additional_tokens=ADDITIONAL, measured_spend_tokens=BASELINE)
    # 同参数重复写入：幂等，不重置上限。
    again = create_authorization(path, authorization_id="c71-test-02",
                                 historical_baseline_tokens=BASELINE,
                                 additional_tokens=ADDITIONAL,
                                 measured_spend_tokens=BASELINE + 200_000)
    assert again.absolute_cap_tokens == CAP
    # 任何差异都是冲突。
    with pytest.raises(AuthorizationError):
        create_authorization(path, authorization_id="c71-test-02",
                             historical_baseline_tokens=BASELINE,
                             additional_tokens=ADDITIONAL + 1,
                             measured_spend_tokens=BASELINE)
    with pytest.raises(AuthorizationError):
        create_authorization(path, authorization_id="c71-test-02",
                             historical_baseline_tokens=BASELINE + 1,
                             additional_tokens=ADDITIONAL,
                             measured_spend_tokens=BASELINE + 1)
    # 实测累计低于基线：不得高估剩余。
    with pytest.raises(AuthorizationError):
        create_authorization(tmp_path / "other.json", authorization_id="c71-test-03",
                             historical_baseline_tokens=BASELINE,
                             additional_tokens=ADDITIONAL,
                             measured_spend_tokens=BASELINE - 1)
    # 手写篡改上限的记录也不接受。
    tampered = tmp_path / "tampered.json"
    tampered.write_text(json.dumps({
        "schema": 1, "authorization_id": "c71-test-04",
        "historical_baseline_tokens": BASELINE, "additional_tokens": ADDITIONAL,
        "absolute_cap_tokens": CAP + 1, "created_at": "2026-10-25T00:00:00Z"}),
        encoding="utf-8")
    with pytest.raises(AuthorizationError):
        load_authorization(tampered)


def test_second_instance_is_rejected_and_stale_lock_is_recovered(tmp_path):
    lock = tmp_path / "quota.lock"
    with authorization_lock(lock, authorization_id="c71-test-05", script_name="one"):
        with pytest.raises(AuthorizationError):
            with authorization_lock(lock, authorization_id="c71-test-05", script_name="two"):
                pass
        # 属于另一个授权的锁不能被抢占。
        with pytest.raises(AuthorizationError):
            with authorization_lock(lock, authorization_id="c71-other", script_name="two"):
                pass
    # 正常释放后可以再次取得。
    with authorization_lock(lock, authorization_id="c71-test-05", script_name="again"):
        pass

    # 持有者已退出的遗留锁可接管；存活 PID 的锁不能。
    lock.write_text(json.dumps({"authorization_id": "c71-test-05", "pid": os.getpid()}),
                    encoding="utf-8")
    with pytest.raises(AuthorizationError):
        with authorization_lock(lock, authorization_id="c71-test-05", script_name="live"):
            pass
    lock.write_text(json.dumps({"authorization_id": "c71-test-05", "pid": 2_000_000_000}),
                    encoding="utf-8")
    with authorization_lock(lock, authorization_id="c71-test-05", script_name="stale"):
        pass
    assert not lock.exists()


def test_unauthorized_missing_record_or_insufficient_remaining_blocks_runs(tmp_path):
    with pytest.raises(AuthorizationError):
        load_authorization(tmp_path / "missing.json")

    path = tmp_path / "authorization.json"
    record = create_authorization(path, authorization_id="c71-test-06",
                                  historical_baseline_tokens=BASELINE,
                                  additional_tokens=ADDITIONAL,
                                  measured_spend_tokens=BASELINE)
    quota = quota_from_authorization(record, overshoot_margin_tokens=0)
    almost_spent = SpendBreakdown(confirmed_tokens=CAP - 1)
    with pytest.raises(QuotaStop):
        quota.admit(breakdown=almost_spent, run_budget_tokens=400_000)
    assert quota.stopped and not quota.may_start_run() and not quota.may_retry()


def test_each_execution_gets_independent_evidence_paths(tmp_path):
    first = execution_evidence_paths(tmp_path, "c71-test-07")
    second = execution_evidence_paths(tmp_path, "c71-test-07")
    assert first["tag"] != second["tag"]
    assert first["summary"] != second["summary"]
    assert "c71-test-07" in first["summary"].name
    assert "c71-live-accept-v2-summary" not in first["summary"].name
