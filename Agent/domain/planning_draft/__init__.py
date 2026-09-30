# -*- coding: utf-8 -*-
"""规划草稿领域（受控字段 schema、就绪判定、确认建议与交互选择绑定）。

B07 结构批次：本包由 ``Agent.domain`` 分族而来。``heritage_selection`` 已
迁入；``planning`` 与 ``planning_proposal`` 随同族文件在 B3b 迁入后，本门面
再补齐完整 re-export（届时改回 sibling 相对导入）。
"""

from .heritage_selection import selection_entries

__all__ = ["selection_entries"]
