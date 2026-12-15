# -*- coding: utf-8 -*-
"""退役工具名守卫：模型可见文案与前端工具映射不得再引用已退役工具名。

内部函数名（如 ``build_edit_working_draft_tools``）不在守卫范围——
只禁止以引号工具名形式出现的模型/前端可见引用。
"""
from __future__ import annotations

from pathlib import Path

_REPO = Path(__file__).resolve().parents[3]
_RETIRED = ("edit_working_draft", "refresh_working_itinerary")


def _read(rel: str) -> str:
    return (_REPO / rel).read_text(encoding="utf-8")


def test_model_visible_guidance_has_no_retired_tool_name():
    source = _read("Agent/tools/working_draft.py")
    for name in _RETIRED:
        assert f'"{name}"' not in source
        assert f"'{name}'" not in source


def test_frontend_tool_mapping_uses_current_edit_tools():
    source = _read("frontend/js/shared/report-session.js")
    for name in _RETIRED:
        assert f"'{name}'" not in source
    for current in ("replace_itinerary_days", "add_activities",
                    "update_activity", "remove_activities",
                    "reorder_activities", "move_activity"):
        assert current in source
