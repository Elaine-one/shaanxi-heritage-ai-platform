from rest_framework import serializers
from rest_framework.exceptions import NotFound
from ..models import Heritage, UserFavorite, UserHistory, News, Policy
from ..utils import format_datetime
from .fields import StrictPositiveIntIDField
from .user import PublicUserSerializer

class HeritageSerializer(serializers.ModelSerializer):
    """非遗项目序列化器"""
    # 为列表视图添加主图片 URL 字段
    main_image_url = serializers.SerializerMethodField()
    gallery_image_urls = serializers.JSONField()
    # level/category/region 为模型 CharField，纳入 Meta.fields 即默认序列化，无需显式 StringRelatedField
    # 添加别名字段，保持与前端代码一致
    lat = serializers.FloatField(source='latitude')
    lng = serializers.FloatField(source='longitude')

    class Meta:
        model = Heritage
        fields = [
            'id', 'name', 'pinyin_name', 'level', 'category', 'region', 'batch',
            'description', 'history', 'features', 'value', 'status',
            'protection_measures', 'inheritors', 'related_works',
            'lat', 'lng',  # 添加别名
            'latitude', 'longitude',  # 保留原字段
            'main_image_url',  # 添加主图片 URL
            'gallery_image_urls'  # 添加图库图片URL列表
        ]

    def get_main_image_url(self, obj):
        """获取主图片的完整 URL，如果不存在则返回默认图片 URL"""
        if obj.main_image_url:
            return obj.main_image_url
        # 如果没有主图，返回默认图片路径
        # 确保 settings.py 中配置了 STATIC_URL
        from django.conf import settings
        return f'{settings.STATIC_URL}common/default-heritage.jpg'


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
        # 身份以 request.user 为唯一权威；显式他人 user_id 一律拒绝。
        user = validated_data.pop('user', None)
        if user is None:
            request = self.context.get('request')
            user = request.user if request is not None else None
        explicit_user_id = validated_data.pop('user_id', None)
        if explicit_user_id is not None and (user is None or explicit_user_id != user.id):
            raise serializers.ValidationError('不能为其他用户收藏')
        if user is None or not getattr(user, 'is_authenticated', False):
            raise serializers.ValidationError('缺少收藏用户')
        heritage = Heritage.objects.filter(id=validated_data.pop('heritage_id')).first()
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
            'updated_at', 'is_active', 'is_featured', 'view_count', 'tags', 'tag_list'
        ]
        read_only_fields = ['created_at', 'updated_at']

    def get_publish_date_formatted(self, obj):
        """返回格式化的发布时间（经 format_datetime 统一时区口径）"""
        return format_datetime(obj.publish_date)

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
        heritage = Heritage.objects.filter(id=validated_data.pop('heritage_id')).first()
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
            'policy_type', 'policy_type_display', 'effective_date', 'effective_date_formatted',
            'publish_date', 'publish_date_formatted', 'source_url', 'attachment_url',
            'created_at', 'updated_at', 'is_active', 'view_count', 'tags', 'tag_list'
        ]
        read_only_fields = ['created_at', 'updated_at']

    def get_publish_date_formatted(self, obj):
        """返回格式化的发布时间"""
        return format_datetime(obj.publish_date)

    def get_effective_date_formatted(self, obj):
        """返回格式化的生效日期"""
        return format_datetime(obj.effective_date, '%Y-%m-%d')

    def get_tag_list(self, obj):
        """返回标签列表"""
        if obj.tags:
            return [tag.strip() for tag in obj.tags.split(',') if tag.strip()]
        return []
