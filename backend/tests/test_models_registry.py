# -*- coding: utf-8 -*-
"""模型注册表守卫测试。

拆分后 heritage_api 的模型必须与迁移保持一致：
- 应用注册的模型集合精确匹配预期（防止拆分引入模型漂移）；
- ``models/__init__.py`` 显式再导出创作模型且与定义模块为同一类对象；
- MigrationAutodetector 对 heritage_api 检测不到任何待生成迁移。
"""
from django.apps import apps
from django.db import connection
from django.db.migrations.autodetector import MigrationAutodetector
from django.db.migrations.loader import MigrationLoader
from django.db.migrations.state import ProjectState
from django.test import TestCase

from heritage_api import models as heritage_models
from heritage_api.models import creation as creation_models


EXPECTED_MODEL_NAMES = frozenset({
    # models/core.py（经 models/__init__.py 显式导入注册）
    "AdminOperationLog", "Heritage", "UserFavorite", "UserHistory", "News", "Policy",
    # models/user.py（经 models/__init__.py 显式导入注册）
    "UserProfile",
    # models/forum.py（经 models/__init__.py 星号导入注册）
    "ForumPost", "ForumComment", "ForumTag", "ForumPostLike", "ForumCommentLike",
    "ForumPostFavorite", "ForumUserFollow", "ForumReport", "ForumUserStats",
    "ForumAnnouncement", "ForumRule",
    # models/creation.py（经 models/__init__.py 显式导入注册）
    "UserCreation", "CreationLike", "CreationComment", "CreationViewHistory",
    "CreationFavorite",
    "Asset", "CatalogRelease", "Category", "Organization", "Person", "Region", "Source",
    "Recognition", "ProjectRegion", "ProjectPerson", "ProjectOrganization",
    "PolicyAttachment", "Place", "Designation", "ProjectImage", "HomepageFeature",
})


class ModelRegistryTests(TestCase):
    def test_app_registry_matches_expected_model_set(self):
        registered = apps.get_app_config("heritage_api").get_models()
        registered_names = frozenset(model.__name__ for model in registered)
        self.assertEqual(registered_names, EXPECTED_MODEL_NAMES)

    def test_models_module_reexports_creation_models_as_singletons(self):
        for name in ("UserCreation", "CreationLike", "CreationComment",
                     "CreationViewHistory", "CreationFavorite"):
            with self.subTest(model=name):
                self.assertIs(getattr(heritage_models, name), getattr(creation_models, name))
                self.assertIs(apps.get_model("heritage_api", name), getattr(creation_models, name))

    def test_no_pending_migrations_for_heritage_api(self):
        loader = MigrationLoader(connection)
        autodetector = MigrationAutodetector(
            loader.project_state(),
            ProjectState.from_apps(apps),
        )
        changes = autodetector.changes(graph=loader.graph)
        # 无待生成迁移时 heritage_api 键不会出现在 changes 中
        self.assertEqual(changes.get("heritage_api") or [], [])

    def test_split_api_packages_import_view_surface(self):
        """拆分后的 admin/auth/forum 包可导入且导出视图对象。"""
        from heritage_api.api import admin as admin_pkg
        from heritage_api.api.admin import content as admin_content
        from heritage_api.api.auth import account, captcha, password_reset  # noqa: F401
        from heritage_api.api.forum import config, interactions, posts, users  # noqa: F401

        self.assertIsNotNone(admin_pkg.__doc__)

        for viewset in ("AdminHeritageViewSet", "AdminNewsViewSet", "AdminPolicyViewSet"):
            self.assertTrue(hasattr(admin_content, viewset))
        for view in ("register_user", "login_user", "logout_user", "get_user_info",
                     "get_security_status"):
            self.assertTrue(hasattr(account, view))
        for view in ("request_password_reset", "reset_password"):
            self.assertTrue(hasattr(password_reset, view))
        for view in ("get_csrf_token", "generate_captcha_view", "verify_captcha"):
            self.assertTrue(hasattr(captcha, view))
        self.assertTrue(hasattr(config, "forum_announcements"))
        self.assertTrue(hasattr(interactions, "toggle_post_like"))
        self.assertTrue(hasattr(posts, "ForumPostListView"))
        self.assertTrue(hasattr(users, "toggle_user_follow"))
