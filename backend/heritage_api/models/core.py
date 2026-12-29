from django.db import models
from .catalog import Content
from django.contrib.auth.models import User

from .user import UserProfile  # noqa: F401 - 注册 UserProfile 模型
from .forum import *  # noqa: F401,F403 - 注册论坛模型
from .creation import (  # noqa: F401 - 显式注册创作模型，避免依赖 admin/API 导入顺序
    UserCreation, CreationLike, CreationComment, CreationViewHistory, CreationFavorite,
)

class AdminOperationLog(models.Model):
    ACTION_CHOICES = [
        ('create', '创建'),
        ('update', '更新'),
        ('delete', '删除'),
        ('login', '登录'),
        ('logout', '登出'),
    ]
    user = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, verbose_name="操作用户")
    action = models.CharField(max_length=20, choices=ACTION_CHOICES, verbose_name="操作类型")
    resource_type = models.CharField(max_length=50, verbose_name="资源类型")
    resource_id = models.IntegerField(null=True, blank=True, verbose_name="资源ID")
    resource_name = models.CharField(max_length=200, blank=True, default='', verbose_name="资源名称")
    detail = models.JSONField(default=dict, blank=True, verbose_name="操作详情")
    ip_address = models.GenericIPAddressField(null=True, blank=True, verbose_name="IP地址")
    created_at = models.DateTimeField(auto_now_add=True, verbose_name="操作时间")

    class Meta:
        ordering = ['-created_at']
        verbose_name = "管理操作日志"
        verbose_name_plural = "管理操作日志"
        indexes = [
            models.Index(fields=['-created_at']),
            models.Index(fields=['resource_type', 'resource_id']),
            models.Index(fields=['user', '-created_at']),
        ]

    def __str__(self):
        return f"{self.user} {self.action} {self.resource_type}:{self.resource_id}"



class Heritage(Content):
    # 名称、级别、地区和首图是卡片读取所需的展示摘要。名录过滤以关联行为准。
    name = models.CharField(max_length=200, verbose_name="展示名称")
    canonical_name = models.CharField(max_length=200, blank=True)
    aliases = models.JSONField(default=list, blank=True)
    category = models.CharField(max_length=100, db_index=True)
    level = models.CharField(max_length=50, null=True, blank=True, db_index=True)
    region = models.CharField(max_length=255, blank=True)
    description = models.TextField()
    introduction_sources = models.JSONField(default=list, blank=True)
    sections = models.JSONField(default=list, blank=True)
    overview_key = models.CharField(max_length=96, blank=True)
    is_active = models.BooleanField(default=True, db_index=True)

    @property
    def main_image_url(self):
        return next((image.asset.url for image in self.images.all() if image.position == 0), '')

    @property
    def gallery_image_urls(self):
        return [image.asset.url for image in self.images.all() if image.position > 0]

    class Meta:
        ordering = ['id']
        verbose_name = "非物质文化遗产"
        verbose_name_plural = "非物质文化遗产"

    def __str__(self):
        return self.name

class UserFavorite(models.Model):
    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name='favorites', verbose_name="用户")
    heritage = models.ForeignKey(Heritage, on_delete=models.CASCADE, related_name='favorited_by', verbose_name="非遗项目")
    created_at = models.DateTimeField(auto_now_add=True, verbose_name="收藏时间")

    class Meta:
        unique_together = ('user', 'heritage') #确保每个用户对每个项目只能收藏一次
        ordering = ['-created_at']
        verbose_name = "用户收藏"
        verbose_name_plural = "用户收藏"

    def __str__(self):
        return f"{self.user.username} favorites {self.heritage.name}"


class UserHistory(models.Model):
    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name='browsing_history', verbose_name="用户")
    heritage = models.ForeignKey(Heritage, on_delete=models.CASCADE, related_name='viewed_by', verbose_name="非遗项目")
    visit_time = models.DateTimeField(auto_now_add=True, verbose_name="浏览时间")

    class Meta:
        unique_together = ('user', 'heritage')
        ordering = ['-visit_time']
        verbose_name = "浏览历史"
        verbose_name_plural = "浏览历史"

    def __str__(self):
        return f"{self.user.username} viewed {self.heritage.name} at {self.visit_time}"


class News(Content):
    """非遗资讯模型"""
    projects = models.ManyToManyField(Heritage, related_name='news', blank=True)
    original_publisher = models.CharField(max_length=255, blank=True)
    source_key = models.CharField(max_length=96, blank=True)

    title = models.CharField(max_length=200, verbose_name="标题")
    summary = models.TextField(max_length=500, verbose_name="摘要", blank=True, null=True)
    content = models.TextField(verbose_name="内容")
    author = models.CharField(max_length=100, verbose_name="作者", blank=True, null=True)
    source = models.CharField(max_length=200, verbose_name="来源", blank=True, null=True)
    source_url = models.URLField(max_length=500, verbose_name="来源链接", blank=True, null=True)
    cover_asset = models.ForeignKey('Asset', models.PROTECT, null=True, blank=True)
    cover_credit = models.JSONField(default=dict, blank=True)

    @property
    def image_url(self):
        return self.cover_asset.url if self.cover_asset_id else ''

    publish_date = models.DateField(verbose_name="发布时间")
    created_at = models.DateTimeField(auto_now_add=True, verbose_name="创建时间")
    updated_at = models.DateTimeField(auto_now=True, verbose_name="更新时间")
    is_active = models.BooleanField(default=True, verbose_name="是否启用")
    is_featured = models.BooleanField(default=False, verbose_name="是否精选", help_text="标记为精选资讯，将在首页精选区展示")
    view_count = models.PositiveIntegerField(default=0, verbose_name="浏览次数")
    tags = models.CharField(max_length=200, verbose_name="标签", blank=True, null=True, help_text="多个标签用逗号分隔")
    
    class Meta:
        ordering = ['-publish_date']
        verbose_name = "新闻资讯"
        verbose_name_plural = "新闻资讯"
    
    def __str__(self):
        return self.title


class Policy(Content):
    kind_raw = models.CharField(max_length=255, blank=True)
    source_key = models.CharField(max_length=96, blank=True)
    legal_status_evidence = models.JSONField(default=dict, blank=True)
    signed_on = models.DateField(null=True, blank=True)
    adopted_on = models.DateField(null=True, blank=True)
    approved_on = models.DateField(null=True, blank=True)
    particulars = models.JSONField(default=dict, blank=True)

    @property
    def attachment_url(self):
        return next((item.asset.url for item in self.attachments.all()), '')

    POLICY_TYPE_CHOICES = [
        ('law', '法律法规'),
        ('regulation', '部门规章'),
        ('notice', '通知公告'),
        ('standard', '标准规范'),
        ('guidance', '指导意见'),
        ('plan', '规划计划'),
        ('other', '其他'),
    ]
    
    title = models.CharField(max_length=200, verbose_name="标题")
    summary = models.TextField(max_length=500, blank=True, null=True, verbose_name="摘要")
    content = models.TextField(verbose_name="内容")
    policy_number = models.CharField(max_length=100, blank=True, null=True, verbose_name="政策编号")
    issuing_authority = models.CharField(max_length=100, verbose_name="发布机构")
    policy_type = models.CharField(max_length=20, choices=POLICY_TYPE_CHOICES, default='other', verbose_name="政策类型")
    publish_date = models.DateField(verbose_name="发布日期")
    effective_date = models.DateField(blank=True, null=True, verbose_name="生效日期")
    source_url = models.URLField(max_length=500, blank=True, null=True, verbose_name="来源链接")
    tags = models.CharField(max_length=200, blank=True, null=True, verbose_name="标签")
    view_count = models.PositiveIntegerField(default=0, verbose_name="浏览量")
    is_active = models.BooleanField(default=True, verbose_name="是否激活")
    created_at = models.DateTimeField(auto_now_add=True, verbose_name="创建时间")
    updated_at = models.DateTimeField(auto_now=True, verbose_name="更新时间")

    class Meta:
        ordering = ['-publish_date']
        verbose_name = "政策法规"
        verbose_name_plural = "政策法规"

    def __str__(self):
        return self.title
