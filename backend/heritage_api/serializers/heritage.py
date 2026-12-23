from rest_framework import serializers
from shared.fact_policy import sanitize_heritage_record
from ..models import Heritage, UserFavorite, UserHistory, News, Policy
from django.contrib.auth.models import User
from ..utils import format_datetime
from .user import PublicUserSerializer

class HeritageSerializer(serializers.ModelSerializer):
    """非遗项目序列化器"""
    # 为列表视图添加主图片 URL 字段
    main_image_url = serializers.SerializerMethodField()
    gallery_image_urls = serializers.JSONField()
    # level, category, and region are CharFields in the model and will be serialized by default
    # when included in Meta.fields. Explicit StringRelatedField is not necessary for them.
    # 添加别名字段，保持与前端代码一致
    lat = serializers.FloatField(source='latitude')
    lng = serializers.FloatField(source='longitude')

    #: 后台编辑接口继承本序列化器但关闭展示策略，避免把占位符写回数据库。
    apply_fact_policy = True

    class Meta:
        model = Heritage
        # 更新字段列表以匹配 models.py 中的 Heritage 模型
        fields = [
            'id', 'name', 'pinyin_name', 'level', 'category', 'region', 'batch',
            'description', 'history', 'features', 'value', 'status',
            'protection_measures', 'inheritors', 'related_works',
            'lat', 'lng',  # 添加别名
            'latitude', 'longitude',  # 保留原字段
            'main_image_url',  # 添加主图片 URL
            'gallery_image_urls'  # 添加图库图片URL列表
        ]

    def to_representation(self, instance):
        data = super().to_representation(instance)
        if not self.apply_fact_policy:
            return data
        return sanitize_heritage_record(data, heritage_id=f'heritage-{instance.pk}')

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
    user_id = serializers.IntegerField(write_only=True, required=False)
    heritage_id = serializers.IntegerField(write_only=True)

    class Meta:
        model = UserFavorite
        fields = ['id', 'user', 'heritage', 'user_id', 'heritage_id', 'created_at']
        read_only_fields = ['user', 'heritage', 'created_at']

    def create(self, validated_data):
        # 视图 perform_create 会传入请求用户；兼容显式 user_id 的旧调用。
        user = validated_data.pop('user', None)
        user_id = validated_data.pop('user_id', None)
        if user is None:
            user = User.objects.get(id=user_id)
        heritage = Heritage.objects.get(id=validated_data.pop('heritage_id'))
        return UserFavorite.objects.create(user=user, heritage=heritage, **validated_data)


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
        """返回格式化的发布时间"""
        return obj.publish_date.strftime('%Y-%m-%d %H:%M')

    def get_tag_list(self, obj):
        """返回标签列表"""
        if obj.tags:
            return [tag.strip() for tag in obj.tags.split(',') if tag.strip()]
        return []


class UserHistorySerializer(serializers.ModelSerializer):
    """用户浏览历史序列化器"""
    user = PublicUserSerializer(read_only=True)
    heritage = HeritageSerializer(read_only=True)
    user_id = serializers.IntegerField(write_only=True)
    heritage_id = serializers.IntegerField(write_only=True)

    class Meta:
        model = UserHistory
        fields = ['id', 'user', 'heritage', 'user_id', 'heritage_id', 'visit_time']
        read_only_fields = ['user', 'heritage', 'visit_time']

    def create(self, validated_data):
        # 从视图中获取用户和非遗实例，而不是从validated_data中
        # 因为视图已经通过serializer.save(user=self.request.user)传入了user
        heritage_id = validated_data.pop('heritage_id', None)
        validated_data.pop('user_id', None)  # 移除user_id，因为user来自视图

        if heritage_id:
            heritage = Heritage.objects.get(id=heritage_id)
            validated_data['heritage'] = heritage

        # user已经在validated_data中（来自视图），不需要额外处理
        history = UserHistory.objects.create(**validated_data)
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
