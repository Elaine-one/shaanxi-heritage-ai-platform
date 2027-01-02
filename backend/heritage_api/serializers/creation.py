# -*- coding: utf-8 -*-
"""用户创作与互动序列化器（作品/点赞/评论/浏览历史/收藏）。

点赞与评论使用 F() 表达式更新，浏览量由 handle_view_count_increase
直接在数据库中递增。论坛计数由 services.counters 单独维护。
"""
import uuid

from rest_framework import serializers
from rest_framework.exceptions import NotFound
from rest_framework.fields import empty
from django.core.files.base import ContentFile
from django.db import transaction
from django.db.models import F
from django.utils import timezone

from ..models import Heritage
from .fields import StrictPositiveIDRelatedField
from ..models.creation import (
    UserCreation, CreationLike, CreationComment,
    CreationViewHistory, CreationFavorite,
)
from ..utils import format_datetime
from ..services.media_cleanup import delete_media_names_if_unreferenced
from ..services.visibility import visible_creations
from ..validators import reencode_image_upload
from .fields import StrictPositiveIDRelatedField, StrictPositiveIntIDField
from .user import PublicUserSerializer

# 各创作类型允许的媒体扩展名（create/update 共用；article 无附件）。
CREATION_MEDIA_EXTENSIONS = {
    'video': ['mp4', 'avi', 'mov'],
    'photo': ['jpg', 'jpeg', 'png', 'gif'],
    'music': ['mp3', 'wav'],
}
# 图片扩展名：无论创作类型为何，上传时一律强制真实解码重编码。
CREATION_IMAGE_EXTENSIONS = frozenset({'jpg', 'jpeg', 'png', 'gif'})


class MultipartBooleanField(serializers.BooleanField):
    """multipart/HTML 表单创建时缺失布尔不用 DRF 的 False 兜底。

    DRF 对 HTML 形态输入的非 partial 创建，缺失字段一律返回
    ``default_empty_html``，而 ``BooleanField`` 固定为 ``False``——
    multipart 上传里未提交的 ``is_public`` 会被静默写成私密，覆盖模型
    默认值。此回退到字段 ``default``（缺省即跳过、沿用模型默认）；
    显式提交的 ``true/false`` 行为不变。
    """

    default_empty_html = empty


class UserCreationSerializer(serializers.ModelSerializer):
    """用户创作序列化器"""
    user = PublicUserSerializer(source='author', read_only=True)
    heritage_id = StrictPositiveIDRelatedField(source='heritage', queryset=Heritage.objects.filter(is_active=True),
                                               allow_null=True, required=False)
    heritage_name = serializers.SerializerMethodField()

    def get_heritage_name(self, obj):
        return obj.heritage.name if obj.heritage_id and obj.heritage.is_active else None

    tags = serializers.JSONField()

    # 可写布尔显式声明为 MultipartBooleanField：multipart 创建缺省时不落 False。
    # is_featured 只读：精选/取消精选是管理员动作（feature/unfeature），
    # 作者不得经 create/PATCH 自设（此前可越权自荐精选）。
    is_featured = MultipartBooleanField(required=False, read_only=True)
    is_public = MultipartBooleanField(required=False)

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
            'id', 'user', 'title', 'description', 'type', 'status', 'heritage_id', 'heritage_name',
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

    def _prepare_media(self, validated_data, creation_type, actor_id):
        """create/update 共用的媒体处理（原地修改 validated_data）。

        缩略图与照片强制真实解码重编码，视频/音乐校验扩展名与大小并按
        服务端命名改名；任何校验失败直接 400，不落盘。
        """
        thumbnail = validated_data.get('thumbnail')
        if thumbnail:
            try:
                data, ext = reencode_image_upload(
                    thumbnail,
                    allowed_extensions={'jpg', 'jpeg', 'png', 'webp'},
                    allowed_formats={'JPEG', 'PNG', 'WEBP'},
                    max_bytes=5 * 1024 * 1024,
                    max_pixels=4096 * 4096,
                    keep_animation=False,
                )
            except ValueError as exc:
                raise serializers.ValidationError({'thumbnail': str(exc)}) from exc
            validated_data['thumbnail'] = ContentFile(
                data, name=f"{uuid.uuid4().hex}.{ext}")

        media_file = validated_data.get('media_file')
        if media_file:
            if hasattr(media_file, 'size') and media_file.size > 50 * 1024 * 1024:
                raise serializers.ValidationError('文件大小不能超过50MB')
            file_extension = media_file.name.split('.')[-1].lower()
            if creation_type in CREATION_MEDIA_EXTENSIONS:
                if file_extension not in CREATION_MEDIA_EXTENSIONS[creation_type]:
                    raise serializers.ValidationError(
                        f'不支持的文件格式。{creation_type}类型支持: '
                        f'{", ".join(CREATION_MEDIA_EXTENSIONS[creation_type])}'
                    )
            if file_extension in CREATION_IMAGE_EXTENSIONS:
                # 图片扩展名一律真实解码重编码，与创作类型无关：防止把 type
                # 改成 article/video 绕过图片校验落盘任意内容（假图冒充 .jpg）。
                try:
                    data, ext = reencode_image_upload(
                        media_file,
                        allowed_extensions={'jpg', 'jpeg', 'png', 'gif'},
                        allowed_formats={'JPEG', 'PNG', 'GIF'},
                        max_bytes=50 * 1024 * 1024,
                        max_pixels=4096 * 4096,
                        keep_animation=True,
                        max_size_label='50MB',
                    )
                except ValueError as exc:
                    raise serializers.ValidationError({'media_file': str(exc)}) from exc
                validated_data['media_file'] = ContentFile(
                    data, name=f"{uuid.uuid4().hex}.{ext}")
            else:
                timestamp = timezone.localtime().strftime('%Y%m%d_%H%M%S')
                media_file.name = (
                    f"{actor_id}_{timestamp}_{str(uuid.uuid4())[:8]}.{file_extension}")

    def create(self, validated_data):
        """创建创作：媒体与缩略图强制真实解码重编码（见 ``_prepare_media``）。"""
        request = self.context.get('request')
        if request and request.user:
            validated_data['author'] = request.user
        validated_data['status'] = 'draft' if validated_data.get('status') == 'draft' else 'published'
        self._prepare_media(
            validated_data,
            creation_type=validated_data.get('type', 'article'),
            actor_id=request.user.id if request and request.user else 0,
        )
        return UserCreation.objects.create(**validated_data)

    # 作者可自行迁移的发布状态；reviewing/rejected/archived 属审核/管理语义，
    # 仅管理员路径（管理 API、Django admin、feature 类动作）可设置。
    AUTHOR_STATUS_TRANSITIONS = frozenset({'draft', 'published'})

    def update(self, instance, validated_data):
        """更新创作：媒体字段与 create 同一校验/重编码口径。

        被替换或置空的旧文件在保存成功后按引用检查清理，不产生孤儿文件。
        """
        requested_status = validated_data.get('status')
        if requested_status is not None and requested_status != instance.status:
            request = self.context.get('request')
            is_staff = bool(request and getattr(request.user, 'is_staff', False))
            if not is_staff and requested_status not in self.AUTHOR_STATUS_TRANSITIONS:
                raise serializers.ValidationError(
                    {'status': '仅管理员可设置该状态'})
        self._prepare_media(
            validated_data,
            creation_type=validated_data.get('type', instance.type),
            actor_id=instance.author_id or 0,
        )
        replaced_names = []
        for field in ('media_file', 'thumbnail'):
            if field not in validated_data:
                continue
            old = getattr(instance, field, None)
            old_name = getattr(old, 'name', '') if old else ''
            if old_name and old_name != getattr(validated_data[field], 'name', None):
                replaced_names.append(old_name)
        for attr, value in validated_data.items():
            setattr(instance, attr, value)
        instance.save()
        # 文件清理必须在事务提交后执行：与 perform_destroy / L4 一致性约定
        # 一致。直接调用在 rollback 场景下会删掉仍被 DB 引用的文件，造成
        # 悬空引用；on_commit 下失败模式统一为遗留孤儿文件。
        if replaced_names:
            transaction.on_commit(
                lambda names=list(replaced_names), pk=instance.pk:
                    delete_media_names_if_unreferenced(names, exclude_pk=pk))
        return instance


class CreationLikeSerializer(serializers.ModelSerializer):
    """创作点赞序列化器"""
    user = PublicUserSerializer(read_only=True)
    creation = UserCreationSerializer(read_only=True)
    # 点赞身份以 request.user 为唯一权威；user_id 仅作旧调用兼容的
    # 可选字段，显式传入他人 user_id 均拒绝（防历史代建漏洞）。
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
        creation = visible_creations(user).filter(id=creation_id).first()
        if creation is None:
            raise NotFound('创作不存在')
        with transaction.atomic():
            locked = UserCreation.objects.select_for_update().get(pk=creation.pk)
            like, created = CreationLike.objects.get_or_create(user=user, creation=locked)
            if created:
                UserCreation.objects.filter(pk=locked.pk).update(like_count=F('like_count') + 1)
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
        if (parent is not None and parent.user_id
                and getattr(parent.user, 'is_active', False)):
            return PublicUserSerializer(parent.user, context=self.context).data
        return None

    def validate_parent_comment(self, value):
        """禁止更新评论时把父评论改到其他作品或指向自身。"""
        if value is None or self.instance is None:
            return value
        if value.pk == self.instance.pk:
            raise serializers.ValidationError('评论不能回复自身')
        if value.creation_id != self.instance.creation_id:
            raise serializers.ValidationError('父评论不属于该创作')
        return value

    def create(self, validated_data):
        # 视图已经通过serializer.save(user=self.request.user, creation=creation)传入了user和creation
        comment = CreationComment.objects.create(**validated_data)
        return comment


class CreationViewHistorySerializer(serializers.ModelSerializer):
    """创作浏览历史序列化器"""
    user = PublicUserSerializer(read_only=True)
    creation = UserCreationSerializer(read_only=True)
    user_id = StrictPositiveIntIDField(write_only=True, required=False)
    creation_id = StrictPositiveIntIDField(write_only=True)

    class Meta:
        model = CreationViewHistory
        fields = ['id', 'user', 'creation', 'user_id', 'creation_id', 'viewed_at']
        read_only_fields = ['user', 'creation', 'viewed_at']

    def create(self, validated_data):
        user = validated_data.pop('user', None)
        if user is None:
            request = self.context.get('request')
            user = request.user if request is not None else None
        explicit_user_id = validated_data.pop('user_id', None)
        if explicit_user_id is not None and (user is None or explicit_user_id != user.id):
            raise serializers.ValidationError('不能为其他用户记录浏览历史')
        if user is None or not getattr(user, 'is_authenticated', False):
            raise serializers.ValidationError('缺少浏览用户')
        creation_id = validated_data.pop('creation_id')
        creation = visible_creations(user).filter(id=creation_id).first()
        if creation is None:
            raise NotFound('创作不存在')
        view_history, created = CreationViewHistory.objects.get_or_create(
            user=user, creation=creation)
        if not created:
            CreationViewHistory.objects.filter(pk=view_history.pk).update(
                viewed_at=timezone.now())
            view_history.refresh_from_db(fields=['viewed_at'])
        return view_history


class CreationFavoriteSerializer(serializers.ModelSerializer):
    """创作收藏序列化器"""
    user = PublicUserSerializer(read_only=True)
    creation = UserCreationSerializer(read_only=True)
    user_id = StrictPositiveIntIDField(write_only=True, required=False)
    creation_id = StrictPositiveIntIDField(write_only=True)

    class Meta:
        model = CreationFavorite
        fields = ['id', 'user', 'creation', 'user_id', 'creation_id', 'created_at']
        read_only_fields = ['user', 'creation', 'created_at']

    def create(self, validated_data):
        user = validated_data.pop('user', None)
        if user is None:
            request = self.context.get('request')
            user = request.user if request is not None else None
        explicit_user_id = validated_data.pop('user_id', None)
        if explicit_user_id is not None and (user is None or explicit_user_id != user.id):
            raise serializers.ValidationError('不能为其他用户收藏')
        if user is None or not getattr(user, 'is_authenticated', False):
            raise serializers.ValidationError('缺少收藏用户')
        creation_id = validated_data.pop('creation_id')
        creation = visible_creations(user).filter(id=creation_id).first()
        if creation is None:
            raise NotFound('创作不存在')
        favorite, _created = CreationFavorite.objects.get_or_create(
            user=user, creation=creation)
        return favorite
