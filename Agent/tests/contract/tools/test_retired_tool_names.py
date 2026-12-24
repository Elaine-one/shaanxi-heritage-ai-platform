# -*- coding: utf-8 -*-
"""退役工具名守卫：模型可见文案、生产名单与前端工具映射不得再引用退役工具名。

内部函数名（如 ``build_edit_working_draft_tools``）不在守卫范围——
只禁止以引号工具名形式出现（或出现在具名名单里）的模型/前端可见引用。
"""
from __future__ import annotations

import re
from pathlib import Path

_REPO = Path(__file__).resolve().parents[4]
_RETIRED = ("edit_working_draft", "refresh_working_itinerary")

# 产品目录（不含 tests；tests 可有意保留旧名做反向断言）
_SCAN_FILES = (
    "Agent/tools/working_draft.py",
    "Agent/runtime/loop/support.py",
)
_SCAN_DIRS = (
    "frontend/js",
    "Agent/prompts",
    "Agent/skills",
)


def _read(rel: str) -> str:
    return (_REPO / rel).read_text(encoding="utf-8")


def _quoted(name: str) -> re.Pattern[str]:
    return re.compile(r"""['"]%s['"]""" % re.escape(name))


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


def test_scan_scope_has_no_quoted_retired_names():
    """产品代码(前端脚本/提示词/技能与具名名单)不得以引号形式引用退役名。"""
    hits: list[str] = []
    files = [_REPO / rel for rel in _SCAN_FILES]
    for base in _SCAN_DIRS:
        root = _REPO / base
        if root.is_dir():
            files.extend(p for p in root.rglob("*") if p.suffix in (".js", ".py", ".md", ".json"))
    for path in files:
        if not path.is_file():
            continue
        text = path.read_text(encoding="utf-8", errors="ignore")
        for name in _RETIRED:
            if _quoted(name).search(text):
                hits.append(f"{path.relative_to(_REPO)} :: {name}")
    assert hits == [], f"退役工具名仍出现在产品代码: {hits}"
