# -*- coding: utf-8 -*-
"""报告对象只读对账的纯分类回归（无网络/无存储读写）。"""
from datetime import datetime, timedelta, timezone

from Agent.scripts.reconcile_report_objects import (
    _counts_only,
    classify_report_objects,
)


def _artifact(artifact_id, key, size=100, sha="a" * 64):
    return {
        "artifact_id": artifact_id,
        "metadata": {"body_storage": {
            "backend": "minio", "key": key, "size": size, "sha256": sha,
        }},
    }


def test_classification_distinguishes_missing_mismatch_inflight_and_history():
    now = datetime(2026, 12, 25, tzinfo=timezone.utc)
    artifacts = [
        _artifact("current", "k/current", size=3, sha="a" * 64),
        _artifact("history", "k/history", size=4, sha="b" * 64),
        _artifact("missing", "k/missing", size=5, sha="c" * 64),
        _artifact("size", "k/size", size=10, sha="d" * 64),
        _artifact("hash", "k/hash", size=3, sha="e" * 64),
    ]
    objects = {
        "k/current": {"size": 3, "sha256": "a" * 64,
                      "last_modified": now - timedelta(days=30)},
        "k/history": {"size": 4, "sha256": "b" * 64,
                      "last_modified": now - timedelta(days=20)},
        "k/size": {"size": 9, "sha256": "d" * 64,
                   "last_modified": now - timedelta(days=10)},
        "k/hash": {"size": 3, "sha256": "f" * 64,
                   "last_modified": now - timedelta(days=10)},
        "k/recent": {"size": 1, "last_modified": now - timedelta(minutes=2)},
        "k/orphan": {"size": 1, "last_modified": now - timedelta(days=1)},
    }
    result = classify_report_objects(
        artifacts, objects, latest_artifact_ids={"current"}, now=now,
        in_flight_minutes=15,
    )
    assert result["referenced_keys"] == 5
    assert result["current_referenced_keys"] == 1
    assert result["historical_referenced_keys"] == 4
    assert result["missing_keys"] == ["k/missing"]
    assert result["size_mismatch_keys"] == ["k/size"]
    assert result["hash_mismatch_keys"] == ["k/hash"]
    assert result["in_flight_keys"] == ["k/recent"]
    assert result["suspected_orphan_keys"] == ["k/orphan"]
    # 历史报告（不在 latest_report_id）仍被 artifacts 行引用，不得判为孤立
    assert "k/history" not in result["suspected_orphan_keys"]
    summary = _counts_only(result)
    assert summary["suspected_orphan_count"] == 1
    assert all(not key.endswith("_keys") for key in summary)


def test_no_objects_referenced_means_latest_does_not_define_orphans():
    now = datetime(2026, 12, 25, tzinfo=timezone.utc)
    result = classify_report_objects(
        [_artifact("old", "k/old")],
        {"k/old": {"size": 100, "sha256": "a" * 64,
                   "last_modified": now - timedelta(days=100)}},
        latest_artifact_ids=(), now=now,
    )
    assert result["referenced_keys"] == 1
    assert result["suspected_orphan_keys"] == []
    assert result["current_referenced_keys"] == 0
    assert result["historical_referenced_keys"] == 1
