# -*- coding: utf-8 -*-
"""工具名单一来源（内核回执识别与工具注册共用）。"""

READ_WORKING_DRAFT = "read_working_draft"

#: 工作稿编辑工具集（六个小工具共用同一内部编辑核心）。
EDIT_TOOL_NAMES = frozenset({
    "replace_itinerary_days",
    "add_activities",
    "update_activity",
    "remove_activities",
    "reorder_activities",
    "move_activity",
})

#: 编辑工具及会改变工作稿读模型（revision/需求版本/最新报告）的成功工具。
WORKING_VIEW_MUTATION_TOOLS = EDIT_TOOL_NAMES | frozenset({
    "start_planning", "update_draft", "save_travel_report",
})

#: 内部编辑操作与对外工具名的绑定（工具层装配与测试翻译共用）。
EDIT_TOOL_BY_OPERATION = {
    "replace_days": "replace_itinerary_days",
    "add": "add_activities",
    "add_many": "add_activities",
    "update": "update_activity",
    "remove": "remove_activities",
    "reorder": "reorder_activities",
    "move": "move_activity",
}
