# -*- coding: utf-8 -*-
"""heritage_api 模型聚合面。

按域组织的模型定义（core/user/forum/creation）在此统一注册；消费方
一律 ``from heritage_api.models import <Model>``，保持与迁移注册表
一致（见 tests/test_models_registry.py）。
"""
from .catalog import (  # noqa: F401
    Asset, CatalogRelease, Category, Designation, HomepageFeature, Organization, Person,
    Place, PolicyAttachment, ProjectImage, ProjectOrganization, ProjectPerson,
    ProjectRegion, Recognition, Region, Source,
)
from .core import (  # noqa: F401 - 聚合注册，模型与迁移保持一致
    AdminOperationLog,
    Heritage,
    News,
    Policy,
    UserFavorite,
    UserHistory,
)
from .creation import (  # noqa: F401 - 显式注册创作模型，避免依赖 admin/API 导入顺序
    CreationComment,
    CreationFavorite,
    CreationLike,
    CreationViewHistory,
    UserCreation,
)
from .forum import *  # noqa: F401,F403 - 注册论坛模型
from .user import UserProfile  # noqa: F401 - 注册 UserProfile 模型
