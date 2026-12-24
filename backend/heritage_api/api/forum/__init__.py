# -*- coding: utf-8 -*-
"""论坛 API 域包。

子模块职责：
- ``posts``：帖子/评论列表与创建、标签、活跃统计、图片上传
- ``interactions``：点赞/收藏/举报/浏览/评论删除/置顶精华
- ``users``：关注、用户搜索、活跃用户、我的列表、通知
- ``config``：公告/版规/热标签

路由仍集中在 ``heritage_api/forum_urls.py``，URL 路径不变。
"""
