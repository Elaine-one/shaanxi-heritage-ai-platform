# -*- coding: utf-8 -*-
"""工具名单一来源（内核回执识别与工具注册共用）。

内核与领域共用的规划草稿工具名常量集中在
``core/contracts/tool_names.py``，本注册表引用这些常量、不重复字面量。
编辑工具名在本注册表与领域常量（如
``domain.planning_draft.edit_outcome.REPLACE_DAYS_TOOL``）中分别承担
调度和领域锚点职责，后续可由 descriptor ``domain``/``stages`` 声明统一承载。
"""
from Agent.core.contracts.tool_names import (
    APPLY_TIMELINE, PREVIEW_TIMELINE, START_PLANNING_TOOL, UPDATE_DRAFT_TOOL,
)

READ_WORKING_DRAFT = "read_working_draft"

#: 工作稿编辑工具集，共用版本和写入检查。
EDIT_TOOL_NAMES = frozenset({
    APPLY_TIMELINE,
    "replace_itinerary_days",
    "add_activities",
    "update_activity",
    "remove_activities",
    "reorder_activities",
    "move_activity",
})

#: 编辑工具及会改变工作稿读模型（revision/需求版本/最新报告）的成功工具。
WORKING_VIEW_MUTATION_TOOLS = EDIT_TOOL_NAMES | frozenset({
    START_PLANNING_TOOL, UPDATE_DRAFT_TOOL, "save_travel_report",
})

#: 内部编辑操作与对外工具名的绑定（工具层装配与测试翻译共用）。
EDIT_TOOL_BY_OPERATION = {
    "retime": APPLY_TIMELINE,
    "replace_days": "replace_itinerary_days",
    "add": "add_activities",
    "add_many": "add_activities",
    "update": "update_activity",
    "remove": "remove_activities",
    "reorder": "reorder_activities",
    "move": "move_activity",
}
