# -*- coding: utf-8 -*-
"""C71 小规模实测的额度边界（合成用量，零真实费用）。

证明四件事：
1. 新增额度、历史累计、绝对上限分别明确，且 unknown 预留不被说成
   供应方确认消费；
2. 剩余额度不足时拒绝启动 Run（含在途预留）；
3. 主模型、provider 重试与审阅事件都进同一累计口径；
4. 达到边界后不得自动新建 Run、冷却重试或重新开始。
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "evaluation"))

from c71_spend_quota import (  # noqa: E402
    QuotaStop,
    SpendBreakdown,
    SpendQuota,
    summarize_receipts,
)

HISTORICAL = 2_088_803
ADDITIONAL = 600_000


def receipt(run_id, call_id, phase, *, actual=None, reserved=None, review=False):
    payload = {"phase": ("review:" if review else "") + phase, "call_id": call_id}
    if actual is not None:
        payload["actual_tokens"] = actual
    if reserved is not None:
        payload["reserved_tokens"] = reserved
    return run_id, payload


def test_three_numbers_are_explicit_and_unknown_is_not_called_confirmed():
    quota = SpendQuota(historical_tokens=HISTORICAL, authorized_additional_tokens=ADDITIONAL)
    breakdown = summarize_receipts([
        receipt("r1", "a", "reserved", reserved=9000),
        receipt("r1", "a", "settled", actual=8000),
        receipt("r1", "b", "reserved", reserved=7000),
        receipt("r1", "b", "unknown"),
    ])
    report = quota.report(breakdown)
    assert report["historical_tokens"] == HISTORICAL
    assert report["authorized_additional_tokens"] == ADDITIONAL
    assert report["absolute_cap_tokens"] == HISTORICAL + ADDITIONAL
    assert report["confirmed_tokens"] == 8000
    assert report["unknown_reserved_tokens"] == 7000
    assert report["spent_conservative_tokens"] == 15000
    assert "confirmed_tokens" in report and "unknown_reserved_tokens" in report


def test_insufficient_remaining_refuses_to_start_a_run_and_stays_stopped():
    # 历史 2,088,803 + 新增 10,000：剩余 10,000，远小于报告任务 400,000。
    quota = SpendQuota(historical_tokens=HISTORICAL, authorized_additional_tokens=10_000)
    breakdown = SpendBreakdown(confirmed_tokens=HISTORICAL)
    with pytest.raises(QuotaStop):
        quota.admit(breakdown=breakdown, run_budget_tokens=400_000)
    assert quota.stopped and quota.stop_reason == "insufficient_remaining"
    assert not quota.may_start_run() and not quota.may_retry()
    # 停止后不能靠"再试一次"重新开始。
    with pytest.raises(QuotaStop):
        quota.admit(breakdown=breakdown, run_budget_tokens=1)


def test_boundary_admits_exactly_once_then_requires_no_auto_restart():
    quota = SpendQuota(historical_tokens=0, authorized_additional_tokens=400_000,
                       overshoot_margin_tokens=0)
    quota.admit(breakdown=SpendBreakdown(), run_budget_tokens=400_000)
    # 运行中花费到上限（含在途 reserved）：observe 立即停止。
    quota.observe(breakdown=SpendBreakdown(confirmed_tokens=399_000,
                                           unknown_reserved_tokens=1_000))
    assert quota.stopped and quota.stop_reason == "absolute_cap_reached"
    assert not quota.may_retry() and not quota.may_start_run()


def test_inflight_reserved_and_retry_calls_count_toward_remaining():
    breakdown = summarize_receipts([
        receipt("r1", "main", "reserved", reserved=30_000),      # 在途
        receipt("r1", "retry-1", "reserved", reserved=20_000),   # 重试第 1 次
        receipt("r1", "retry-1", "unknown"),                     # 失败按预留保留
        receipt("r1", "retry-2", "settled", actual=18_000),      # 重试第 2 次成功
    ])
    quota = SpendQuota(historical_tokens=0, authorized_additional_tokens=100_000,
                       overshoot_margin_tokens=0)
    assert quota.remaining(breakdown) == 32_000
    with pytest.raises(QuotaStop):
        quota.admit(breakdown=breakdown, run_budget_tokens=50_000)


def test_review_calls_share_the_same_receipt_pool():
    breakdown = summarize_receipts([
        receipt("r1", "main", "settled", actual=12_000),
        receipt("r1", "review-1", "reserved", reserved=4_000, review=True),
        receipt("r1", "review-1", "settled", actual=3_500, review=True),
        receipt("r1", "review-1", "settled", actual=3_500, review=True),  # 重放不重复计
    ])
    assert breakdown.confirmed_tokens == 15_500
    assert breakdown.unknown_reserved_tokens == 0
    assert breakdown.conservative_total == 15_500


def test_authorization_zero_means_no_paid_run_can_start():
    quota = SpendQuota(historical_tokens=HISTORICAL, authorized_additional_tokens=0)
    with pytest.raises(QuotaStop):
        quota.admit(breakdown=SpendBreakdown(confirmed_tokens=HISTORICAL),
                    run_budget_tokens=1)
    assert quota.stopped


def test_invalid_numbers_fail_closed():
    with pytest.raises(ValueError):
        SpendQuota(historical_tokens=-1, authorized_additional_tokens=10)
    with pytest.raises(ValueError):
        SpendQuota(historical_tokens=1, authorized_additional_tokens=10,
                   overshoot_margin_tokens=-1)
