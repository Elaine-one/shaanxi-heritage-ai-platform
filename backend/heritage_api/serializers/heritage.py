from django.core.files.storage import default_storage
from rest_framework import serializers
from rest_framework.exceptions import NotFound
from ..models import Heritage, UserFavorite, UserHistory, News, Policy
from ..utils import format_datetime
from .fields import StrictPositiveIntIDField
from .user import PublicUserSerializer

from ..services import catalog


class HeritageSerializer(serializers.ModelSerializer):
    """详情、名录卡片和用户关系使用同一已发布投影。"""
    class Meta:
        model = Heritage
        fields = ['id', 'name', 'canonical_name', 'category', 'region', 'level', 'description',
                  'aliases', 'sections', 'main_image_url', 'gallery_image_urls', 'is_active', 'revision']

    def to_representation(self, instance):
        if not instance.is_active and not self.context.get('admin'):
            return {'id': instance.pk, 'name': '项目已撤回', 'is_active': False}
        if 'directory' not in self.context:
            self.context['directory'] = catalog.directory()
        view = self.context.get('view')
        compact = self.parent is not None or self.context.get('compact') or getattr(view, 'action', '') == 'list'
        if compact:
            return catalog.card(instance, self.context['directory'])
        return catalog.detail(instance, self.context['directory'], admin=self.context.get('admin', False))


class UserFavoriteSerializer(serializers.ModelSerializer):
    user = PublicUserSerializer(read_only=True)
    heritage = HeritageSerializer(read_only=True)
    user_id = StrictPositiveIntIDField(write_only=True, required=False)
    heritage_id = StrictPositiveIntIDField(write_only=True)

    class Meta:
        model = UserFavorite
        fields = ['id', 'user', 'heritage', 'user_id', 'heritage_id', 'created_at']
        read_only_fields = ['user', 'heritage', 'created_at']

    def create(self, validated_data):
        # 身份以 request.user 为唯一权威；显式他人 user_id 均拒绝。
        user = validated_data.pop('user', None)
        if user is None:
            request = self.context.get('request')
            user = request.user if request is not None else None
        explicit_user_id = validated_data.pop('user_id', None)
        if explicit_user_id is not None and (user is None or explicit_user_id != user.id):
            raise serializers.ValidationError('不能为其他用户收藏')
        if user is None or not getattr(user, 'is_authenticated', False):
            raise serializers.ValidationError('缺少收藏用户')
        heritage = Heritage.objects.filter(is_active=True, id=validated_data.pop('heritage_id')).first()
        if heritage is None:
            raise NotFound('非遗项目不存在')
        favorite, _created = UserFavorite.objects.get_or_create(
            user=user, heritage=heritage, defaults=validated_data)
        return favorite


class NewsSerializer(serializers.ModelSerializer):
    """非遗资讯序列化器"""
    # 格式化发布时间
    publish_date_formatted = serializers.SerializerMethodField()
    # 标签列表
    tag_list = serializers.SerializerMethodField()
    # 浏览量直接读取数据库，与详情写入和列表排序保持一致。
    view_count = serializers.IntegerField(read_only=True)

    class Meta:
        model = News
        fields = [
            'id', 'title', 'summary', 'content', 'author', 'source', 'source_url',
            'image_url', 'publish_date', 'publish_date_formatted', 'created_at',
            'updated_at', 'original_publisher', 'revision', 'is_active', 'is_featured', 'view_count', 'tags', 'tag_list'
        ]
        read_only_fields = ['created_at', 'updated_at']

    def to_representation(self, instance):
        data = super().to_representation(instance)
        candidates = getattr(instance, 'illustrated_projects', ())
        if not data['image_url'] and len(candidates) == 1:
            project = candidates[0]
            data['illustration'] = {'url': default_storage.url(project.cover_path), 'project': project.name}
        if getattr(self.context.get('view'), 'action', '') != 'list':
            data['cover_credit'] = instance.cover_credit
            data['related_projects'] = HeritageSerializer(
                instance.projects.filter(is_active=True).prefetch_related('recognitions', 'areas__region', 'images__asset'),
                many=True, context={'compact': True}).data
        return data

    def get_publish_date_formatted(self, obj):
        """发布日期按日历日期输出。"""
        return obj.publish_date.isoformat() if hasattr(obj.publish_date, 'isoformat') else obj.publish_date

    def get_tag_list(self, obj):
        """返回标签列表"""
        if obj.tags:
            return [tag.strip() for tag in obj.tags.split(',') if tag.strip()]
        return []


class UserHistorySerializer(serializers.ModelSerializer):
    """用户浏览历史序列化器"""
    user = PublicUserSerializer(read_only=True)
    heritage = HeritageSerializer(read_only=True)
    user_id = StrictPositiveIntIDField(write_only=True, required=False)
    heritage_id = StrictPositiveIntIDField(write_only=True)

    class Meta:
        model = UserHistory
        fields = ['id', 'user', 'heritage', 'user_id', 'heritage_id', 'visit_time']
        read_only_fields = ['user', 'heritage', 'visit_time']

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
        heritage = Heritage.objects.filter(is_active=True, id=validated_data.pop('heritage_id')).first()
        if heritage is None:
            raise NotFound('非遗项目不存在')
        from django.utils import timezone
        history, created = UserHistory.objects.get_or_create(
            user=user, heritage=heritage)
        if not created:
            UserHistory.objects.filter(pk=history.pk).update(visit_time=timezone.now())
            history.refresh_from_db(fields=['visit_time'])
        return history


class PolicySerializer(serializers.ModelSerializer):
    """相关政策序列化器"""
    # 格式化发布时间
    publish_date_formatted = serializers.SerializerMethodField()
    # 格式化生效日期
    effective_date_formatted = serializers.SerializerMethodField()
    # 政策类型显示名称
    policy_type_display = serializers.CharField(source='get_policy_type_display', read_only=True)
    # 标签列表
    tag_list = serializers.SerializerMethodField()
    # 浏览量直接读取数据库，与详情写入和列表排序保持一致。
    view_count = serializers.IntegerField(read_only=True)

    class Meta:
        model = Policy
        fields = [
            'id', 'title', 'summary', 'content', 'policy_number', 'issuing_authority',
            'revision', 'kind_raw', 'adopted_on', 'approved_on', 'signed_on', 'policy_type', 'policy_type_display', 'effective_date', 'effective_date_formatted',
            'publish_date', 'publish_date_formatted', 'source_url', 'attachment_url',
            'created_at', 'updated_at', 'is_active', 'view_count', 'tags', 'tag_list'
        ]
        read_only_fields = ['created_at', 'updated_at']

    def to_representation(self, instance):
        data = super().to_representation(instance)
        data['legal_status_evidence'] = {
            k: instance.legal_status_evidence[k] for k in ('status', 'as_of') if k in instance.legal_status_evidence
        }
        if getattr(self.context.get('view'), 'action', '') != 'list':
            data['attachments'] = [dict(id=a.pk, title=a.title, url=a.asset.url)
                                   for a in instance.attachments.select_related('asset').order_by('pk')]
            data.update({k: instance.particulars[k] for k in ('approved_by', 'promulgation_text')
                         if k in instance.particulars})
        return data

    def get_publish_date_formatted(self, obj):
        """返回格式化的发布时间"""
        return obj.publish_date.isoformat() if hasattr(obj.publish_date, 'isoformat') else obj.publish_date

    def get_effective_date_formatted(self, obj):
        """返回格式化的生效日期"""
        return format_datetime(obj.effective_date, '%Y-%m-%d')

    def get_tag_list(self, obj):
        """返回标签列表"""
        if obj.tags:
            return [tag.strip() for tag in obj.tags.split(',') if tag.strip()]
        return []
