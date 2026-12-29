# -*- coding: utf-8 -*-
"""Django 测试专用设置。

覆盖数据库为 sqlite 内存库，避免连接真实 MySQL；其余继承项目 settings。
运行方式（从 backend/ 目录）：

    DJANGO_SETTINGS_MODULE=heritage_project.test_settings \
        python manage.py test tests

测试配置不设置 legacy Agent 上游（旧 /api/agent/ 代理已退役，
路由中仅保留显式 404 端点，防止开发服务器 SPA fallback 返回 200）。
"""

import os
from pathlib import Path
from tempfile import TemporaryDirectory

from .settings import *  # noqa: F401,F403

# 数据库回滚不会恢复磁盘文件。测试上传和目录发布必须与宿主机挂载分开。
_test_files = TemporaryDirectory()
MEDIA_ROOT = Path(_test_files.name) / 'media'
os.environ['AGENT_CATALOG_SNAPSHOT'] = str(Path(_test_files.name) / 'published.json')

# 仅供 Django 网关单元测试 override；不会连接此地址。
CANONICAL_AGENT_SERVICE_URL = "http://canonical.test"

DATABASES = {
    "default": {
        "ENGINE": "django.db.backends.sqlite3",
        "NAME": ":memory:",
    }
}

# 测试加速：弱哈希仅用于内存测试用户，不涉及被测行为
PASSWORD_HASHERS = ["django.contrib.auth.hashers.MD5PasswordHasher"]

# 单元测试不依赖 Redis；生产/容器配置见 settings.py 的 RedisCache。
CACHES = {
    "default": {
        "BACKEND": "django.core.cache.backends.locmem.LocMemCache",
        "LOCATION": "heritage-test",
    }
}
