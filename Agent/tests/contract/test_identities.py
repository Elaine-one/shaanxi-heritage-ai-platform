# -*- coding: utf-8 -*-
"""Canonical ID 契约测试（正式规格 §2）。"""

import pytest

from Agent.core.contracts import (
    ID_PATTERN,
    new_artifact_id,
    new_interaction_id,
    new_message_id,
    new_plan_id,
    new_revision_id,
    new_run_id,
    new_thread_id,
    validate_id,
)


class TestIdGeneration:
    """每类 ID 生成器：形态、唯一性与不复用。"""

    @pytest.mark.parametrize(
        "factory,kind",
        [
            (new_thread_id, "thread_id"),
            (new_run_id, "run_id"),
            (new_interaction_id, "interaction_id"),
            (new_plan_id, "plan_id"),
            (new_revision_id, "revision_id"),
            (new_artifact_id, "artifact_id"),
            (new_message_id, "message_id"),
        ],
    )
    def test_factory_produces_valid_unique_ids(self, factory, kind):
        first = factory()
        second = factory()
        assert first == validate_id(kind, first)
        assert ID_PATTERN.match(first)
        assert first != second, f"{kind} 必须不可复用"

    def test_unknown_kind_rejected(self):
        with pytest.raises(ValueError, match="未知 ID 种类"):
            validate_id("session_id", "x")


class TestIdValidation:
    """validate_id：合法形态接受，非法形态拒绝。"""

    def test_accepts_lowercase_uuid(self):
        assert validate_id("run_id", "0b7f8a2e-1c3d-4e5f-6a7b-8c9d0e1f2a3b")

    @pytest.mark.parametrize(
        "bad",
        [
            "",                       # 空串
            "plan_123",               # 旧 plan_ 前缀形态不是 canonical ID
            "ABCDEF01-2345-6789-ABCD-EF0123456789".lower().replace("abcdef01", "ABCDEF01"),  # 大写
            "0b7f8a2e1c3d4e5f6a7b8c9d0e1f2a3b",  # 无连字符
            "0b7f8a2e-1c3d-4e5f-6a7b-8c9d0e1f2a3",  # 缺位
        ],
    )
    def test_rejects_invalid_shapes(self, bad):
        with pytest.raises(ValueError):
            validate_id("thread_id", bad)
