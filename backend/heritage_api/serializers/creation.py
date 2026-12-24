# -*- coding: utf-8 -*-
"""用户创作与互动序列化器（作品/点赞/评论/浏览历史/收藏）。

自 ``serializers/heritage.py`` 拆出；字段、输出与校验行为保持不变。
like_count/comment_count 在本文件与 ``api.creation`` 内以 ``F()`` 原子
更新；view_count 经 ``utils.handle_view_count_increase``（Redis 计数，失败
回退 ``F()``）；favorite/share 计数当前无自动维护路径；``services.counters``
仅承担论坛域计数。
"""
from rest_framework import serializers
from django.db.models import F

from ..models.creation import (
    UserCreation, CreationLike, CreationComment,
    CreationViewHistory, CreationFavorite,
)
from ..utils import format_datetime
from .fields import StrictPositiveIDRelatedField, StrictPositiveIntIDField
from .user import PublicUserSerializer


class UserCreationSerializer(serializers.ModelSerializer):
    """用户创作序列化器"""
    user = PublicUserSerializer(source='author', read_only=True)
    tags = serializers.JSONField()

    # 统计字段
    like_count = serializers.IntegerField(read_only=True)
    comment_count = serializers.IntegerField(read_only=True)
    view_count = serializers.IntegerField(read_only=True)
    favorite_count = serializers.IntegerField(read_only=True)
    share_count = serializers.IntegerField(read_only=True)

    # 格式化时间
    created_at_formatted = serializers.SerializerMethodField()
    updated_at_formatted = serializers.SerializerMethodField()
    published_at_formatted = serializers.SerializerMethodField()

    # 媒体文件URL
    image_url = serializers.SerializerMethodField()
    video_url = serializers.SerializerMethodField()
    audio_url = serializers.SerializerMethodField()

    class Meta:
        model = UserCreation
        fields = [
            'id', 'user', 'title', 'description', 'type', 'status',
            'media_file', 'thumbnail', 'image_url', 'video_url', 'audio_url',
            'tags', 'like_count', 'comment_count', 'view_count',
            'favorite_count', 'share_count', 'is_featured', 'is_recommended', 'is_public',
            'created_at', 'created_at_formatted', 'updated_at', 'updated_at_formatted',
            'published_at', 'published_at_formatted'
        ]
        read_only_fields = [
            'user', 'like_count', 'comment_count', 'view_count', 'favorite_count',
            'share_count', 'is_recommended', 'created_at', 'updated_at', 'published_at'
        ]

    def get_created_at_formatted(self, obj):
        """返回格式化的创建时间"""
        return format_datetime(obj.created_at)

    def get_updated_at_formatted(self, obj):
        """返回格式化的更新时间"""
        return format_datetime(obj.updated_at)

    def get_published_at_formatted(self, obj):
        """返回格式化的发布时间"""
        return format_datetime(obj.published_at)

    def get_image_url(self, obj):
        """返回图片的完整URL"""
        # 对于照片类型，使用media_file；对于其他类型，使用thumbnail
        if obj.type == 'photo' and obj.media_file:
            request = self.context.get('request')
            if request:
                return request.build_absolute_uri(obj.media_file.url)
            return obj.media_file.url
        elif obj.thumbnail:
            request = self.context.get('request')
            if request:
                return request.build_absolute_uri(obj.thumbnail.url)
            return obj.thumbnail.url
        return None

    def get_video_url(self, obj):
        """返回视频的完整URL"""
        if obj.media_file and obj.type == 'video':
            request = self.context.get('request')
            if request:
                return request.build_absolute_uri(obj.media_file.url)
            return obj.media_file.url
        return None

    def get_audio_url(self, obj):
        """返回音频的完整URL"""
        if obj.media_file and obj.type == 'music':
            request = self.context.get('request')
            if request:
                return request.build_absolute_uri(obj.media_file.url)
            return obj.media_file.url
        return None

    def create(self, validated_data):
        """创建创作，处理文件重命名"""
        # 处理从视图传递的额外参数（如user）
        # 这些参数不会在validated_data中，但可以通过self.context获取
        request = self.context.get('request')
        if request and request.user:
            validated_data['author'] = request.user

        # 未指定状态时仍自动发布；尊重创作者明确选择的草稿状态。
        validated_data['status'] = 'draft' if validated_data.get('status') == 'draft' else 'published'

        # 处理文件重命名
        if 'media_file' in validated_data and validated_data['media_file']:
            media_file = validated_data['media_file']

            # 验证文件大小（50MB限制）
            if hasattr(media_file, 'size') and media_file.size > 50 * 1024 * 1024:
                raise serializers.ValidationError('文件大小不能超过50MB')

            # 验证文件类型
            allowed_extensions = {
                'video': ['mp4', 'avi', 'mov'],
                'photo': ['jpg', 'jpeg', 'png', 'gif'],
                'music': ['mp3', 'wav']
            }

            # 根据创作类型确定允许的文件扩展名
            creation_type = validated_data.get('type', 'article')
            if creation_type in allowed_extensions:
                file_extension = media_file.name.split('.')[-1].lower()
                if file_extension not in allowed_extensions[creation_type]:
                    raise serializers.ValidationError(
                        f'不支持的文件格式。{creation_type}类型支持: {", ".join(allowed_extensions[creation_type])}'
                    )

            # 生成唯一文件名：用户ID_时间戳_随机数.扩展名
            import uuid
            from django.utils import timezone

            user_id = request.user.id if request and request.user else 0
            timestamp = timezone.now().strftime('%Y%m%d_%H%M%S')
            random_str = str(uuid.uuid4())[:8]
            file_extension = media_file.name.split('.')[-1].lower()

            new_filename = f"{user_id}_{timestamp}_{random_str}.{file_extension}"
            media_file.name = new_filename

        creation = UserCreation.objects.create(**validated_data)

        return creation

    def update(self, instance, validated_data):
        """更新创作"""
        # 更新基本字段
        for attr, value in validated_data.items():
            setattr(instance, attr, value)
        instance.save()

        return instance


class CreationLikeSerializer(serializers.ModelSerializer):
    """创作点赞序列化器"""
    user = PublicUserSerializer(read_only=True)
    creation = UserCreationSerializer(read_only=True)
    # 点赞身份以 request.user 为唯一权威；user_id 仅作旧调用兼容的
    # 可选字段，显式传入他人 user_id 一律拒绝（防历史代建漏洞）。
    user_id = StrictPositiveIntIDField(write_only=True, required=False)
    creation_id = StrictPositiveIntIDField(write_only=True)

    class Meta:
        model = CreationLike
        fields = ['id', 'user', 'creation', 'user_id', 'creation_id', 'created_at']
        read_only_fields = ['user', 'creation', 'created_at']

    def create(self, validated_data):
        # 视图通过 serializer.save(user=当前用户) 注入 user。
        user = validated_data.pop('user', None)
        if user is None:
            request = self.context.get('request')
            user = request.user if request is not None else None
        explicit_user_id = validated_data.pop('user_id', None)
        if explicit_user_id is not None and (user is None
                                             or explicit_user_id != user.id):
            raise serializers.ValidationError('不能为其他用户点赞')
        if user is None or not getattr(user, 'is_authenticated', False):
            # 视图层 IsAuthenticated + save(user=) 恒注入当前用户；此分支
            # 为防御性兜底，直调序列化器时不落半截数据。
            raise serializers.ValidationError('缺少点赞用户')
        creation_id = validated_data.pop('creation_id')
        creation = UserCreation.objects.get(id=creation_id)
        like, _created = CreationLike.objects.get_or_create(user=user, creation=creation)
        if _created:
            UserCreation.objects.filter(pk=creation.pk).update(like_count=F('like_count') + 1)
        return like


class CreationCommentSerializer(serializers.ModelSerializer):
    """创作评论序列化器"""
    user = PublicUserSerializer(read_only=True)
    creation = UserCreationSerializer(read_only=True)

    # 回复相关字段
    parent_comment = StrictPositiveIDRelatedField(
        source='parent', queryset=CreationComment.objects.all(), required=False, allow_null=True)
    reply_to_user = serializers.SerializerMethodField()

    # 格式化时间
    created_at_formatted = serializers.SerializerMethodField()

    class Meta:
        model = CreationComment
        fields = [
            'id', 'user', 'creation', 'content',
            'parent_comment', 'reply_to_user', 'like_count', 'created_at',
            'created_at_formatted', 'is_active'
        ]
        read_only_fields = ['user', 'creation', 'like_count', 'created_at', 'is_active']

    def get_created_at_formatted(self, obj):
        """返回格式化的评论时间"""
        return format_datetime(obj.created_at)

    def get_reply_to_user(self, obj):
        parent = getattr(obj, 'parent', None)
        if parent is not None and parent.user_id:
            return PublicUserSerializer(parent.user, context=self.context).data
        return None

    def create(self, validated_data):
        # 视图已经通过serializer.save(user=self.request.user, creation=creation)传入了user和creation
        comment = CreationComment.objects.create(**validated_data)
        return comment


class CreationViewHistorySerializer(serializers.ModelSerializer):
    """创作浏览历史序列化器"""
    user = PublicUserSerializer(read_only=True)
    creation = UserCreationSerializer(read_only=True)
    user_id = StrictPositiveIntIDField(write_only=True)
    creation_id = StrictPositiveIntIDField(write_only=True)

    class Meta:
        model = CreationViewHistory
        fields = ['id', 'user', 'creation', 'user_id', 'creation_id', 'viewed_at']
        read_only_fields = ['user', 'creation', 'viewed_at']

    def create(self, validated_data):
        # 从视图中获取用户和创作实例，而不是从validated_data中
        # 因为视图已经通过serializer.save(user=self.request.user)传入了user
        creation_id = validated_data.pop('creation_id', None)
        validated_data.pop('user_id', None)  # 移除user_id，因为user来自视图

        if creation_id:
            creation = UserCreation.objects.get(id=creation_id)
            validated_data['creation'] = creation

        # user已经在validated_data中（来自视图），不需要额外处理
        view_history = CreationViewHistory.objects.create(**validated_data)
        return view_history


class CreationFavoriteSerializer(serializers.ModelSerializer):
    """创作收藏序列化器"""
    user = PublicUserSerializer(read_only=True)
    creation = UserCreationSerializer(read_only=True)
    user_id = StrictPositiveIntIDField(write_only=True)
    creation_id = StrictPositiveIntIDField(write_only=True)

    class Meta:
        model = CreationFavorite
        fields = ['id', 'user', 'creation', 'user_id', 'creation_id', 'created_at']
        read_only_fields = ['user', 'creation', 'created_at']

    def create(self, validated_data):
        # 从视图中获取用户和创作实例，而不是从validated_data中
        # 因为视图已经通过serializer.save(user=self.request.user)传入了user
        creation_id = validated_data.pop('creation_id', None)
        validated_data.pop('user_id', None)  # 移除user_id，因为user来自视图

        if creation_id:
            creation = UserCreation.objects.get(id=creation_id)
            validated_data['creation'] = creation

        # user已经在validated_data中（来自视图），不需要额外处理
        favorite = CreationFavorite.objects.create(**validated_data)
        return favorite
