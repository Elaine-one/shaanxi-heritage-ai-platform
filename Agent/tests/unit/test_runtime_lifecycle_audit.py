# -*- coding: utf-8 -*-
from Agent.scripts.audit_runtime_lifecycle import classify_checkpoint_references


def test_classify_checkpoint_references_distinguishes_resumable_and_terminal():
    runs = {
        "run-waiting": "waiting_for_user",
        "run-running-no-checkpoint": "running",
        "run-completed": "completed",
    }
    result = classify_checkpoint_references(
        ["ckpt:run-waiting", "ckpt:run-completed", "ckpt:orphan-run"], runs
    )
    assert result["checkpoint_threads"] == 3
    assert result["orphan_checkpoint_threads"] == 1
    assert result["resumable_runs"] == 2
    assert result["resumable_without_checkpoint"] == 1
    assert result["terminal_runs_with_checkpoint"] == 1


def test_classify_checkpoint_references_empty_is_stable():
    assert classify_checkpoint_references([], {}) == {
        "checkpoint_threads": 0,
        "orphan_checkpoint_threads": 0,
        "resumable_runs": 0,
        "resumable_without_checkpoint": 0,
        "terminal_runs_with_checkpoint": 0,
    }
