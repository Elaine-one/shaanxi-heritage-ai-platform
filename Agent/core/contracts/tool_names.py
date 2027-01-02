# -*- coding: utf-8 -*-
"""跨层共享的工具名常量。

在 descriptor ``domain``/``stages`` 声明统一承载前，内核与领域需要
按名识别的工具在这里集中为常量：runtime 与 domain 从本模块导入，不在
各自层内重复字面量；工具定义侧（``Agent/tools``）的
``ToolDescriptor(name=...)`` 是注册的唯一来源，同样引用本模块。

AST 守卫（``test_architecture_boundaries.KERNEL_FORBIDDEN_LITERALS``）
防止内核重新出现工具名字面量。本模块只收跨层共用名称，完整注册表仍在
``runtime/tooling/tool_names.py``。
"""

START_PLANNING_TOOL = "start_planning"
UPDATE_DRAFT_TOOL = "update_draft"
PREVIEW_TIMELINE = "preview_timeline"
APPLY_TIMELINE = "apply_timeline"
