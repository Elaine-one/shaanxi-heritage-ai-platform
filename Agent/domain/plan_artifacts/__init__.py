# -*- coding: utf-8 -*-
"""计划与产物领域（B05 聚合族）。

- ``plan``：Plan 聚合入口、不可变 Revision 历史与状态机、仓储协议；
- ``artifact``：绑定 revision 的 Artifact（请求→生成→就绪/失败/过期）；
- ``report_workflow``：报告快照校验与发布/保存的前置条件（不访问网络与仓储）。
"""
