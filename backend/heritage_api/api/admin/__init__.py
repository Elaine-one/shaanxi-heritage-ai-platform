# -*- coding: utf-8 -*-
"""管理端 API 域包。

按职责拆分：
- ``common``：分页器与操作日志记录等共享能力
- ``auth_stats``：管理后台登录与统计
- ``operation_logs``：双源操作日志有界合并分页
- ``users``：用户管理与重置密码
- ``forum``：论坛标签/公告/版规/举报/帖子管理
- ``creations``：创作管理
- ``content``：原 ``api/admin_content.py`` 的后台内容 CRUD

路由仍集中在 ``heritage_api/urls.py``，URL 路径不变。
"""
