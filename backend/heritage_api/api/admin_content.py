"""Staff content CRUD: includes inactive records and never increments public view counts."""
from django.db.models import Q
from django.core.validators import URLValidator
from django.core.exceptions import ValidationError
from rest_framework import serializers, viewsets
from rest_framework.permissions import IsAdminUser

from ..models import Heritage, News, Policy
from ..serializers.heritage import HeritageSerializer, NewsSerializer, PolicySerializer
from .admin_api import AdminUserPagination, log_admin_operation


class AdminImageURLField(serializers.CharField):
    """Stored image references may be local media paths or external HTTP URLs."""
    def to_internal_value(self, data):
        value = super().to_internal_value(data)
        if any(char.isspace() for char in value) or '\\' in value:
            self.fail('invalid')
        if value.startswith('/') and not value.startswith('//'):
            return value
        try:
            URLValidator(schemes=['http', 'https'])(value)
        except ValidationError:
            raise serializers.ValidationError('请输入本地图片路径或 HTTP/HTTPS 地址。')
        return value


class AdminHeritageSerializer(HeritageSerializer):
    apply_fact_policy = False
    main_image_url = AdminImageURLField(max_length=500, required=False, allow_blank=True, allow_null=True)
    gallery_image_urls = serializers.ListField(child=AdminImageURLField(max_length=500), required=False, allow_empty=True)
    lat = serializers.FloatField(source='latitude', read_only=True)
    lng = serializers.FloatField(source='longitude', read_only=True)


class AdminNewsSerializer(NewsSerializer):
    class Meta(NewsSerializer.Meta):
        read_only_fields = [*NewsSerializer.Meta.read_only_fields, 'id', 'view_count']


class AdminPolicySerializer(PolicySerializer):
    class Meta(PolicySerializer.Meta):
        read_only_fields = [*PolicySerializer.Meta.read_only_fields, 'id', 'view_count']


class AdminContentViewSet(viewsets.ModelViewSet):
    permission_classes = [IsAdminUser]
    pagination_class = AdminUserPagination
    search_fields = ()
    exact_filters = ()
    boolean_filters = ()

    def get_queryset(self):
        queryset = super().get_queryset()
        search = self.request.query_params.get('search', '').strip()
        if search:
            query = Q()
            for field in self.search_fields:
                query |= Q(**{f'{field}__icontains': search})
            queryset = queryset.filter(query)
        for field in self.exact_filters:
            value = self.request.query_params.get(field)
            if value:
                queryset = queryset.filter(**{field: value})
        for field in self.boolean_filters:
            value = self.request.query_params.get(field)
            if value is not None:
                queryset = queryset.filter(**{field: value.lower() in ('true', '1')})
        return queryset

    def record_operation(self, action, instance):
        name = instance.name if isinstance(instance, Heritage) else instance.title
        log_admin_operation(self.request, action, self.resource_type, instance.pk, name)

    def perform_create(self, serializer):
        self.record_operation('create', serializer.save())

    def perform_update(self, serializer):
        self.record_operation('update', serializer.save())

    def perform_destroy(self, instance):
        self.record_operation('delete', instance)
        instance.delete()


class AdminHeritageViewSet(AdminContentViewSet):
    queryset = Heritage.objects.all().order_by('id')
    serializer_class = AdminHeritageSerializer
    resource_type = 'heritage'
    search_fields = ('name', 'description')
    exact_filters = ('category', 'level', 'region')


class AdminNewsViewSet(AdminContentViewSet):
    queryset = News.objects.all().order_by('-publish_date', '-id')
    serializer_class = AdminNewsSerializer
    resource_type = 'news'
    search_fields = ('title', 'summary', 'content', 'author', 'source', 'tags')
    boolean_filters = ('is_active', 'is_featured')


class AdminPolicyViewSet(AdminContentViewSet):
    queryset = Policy.objects.all().order_by('-publish_date', '-id')
    serializer_class = AdminPolicySerializer
    resource_type = 'policy'
    search_fields = ('title', 'summary', 'content', 'policy_number', 'issuing_authority', 'tags')
    exact_filters = ('policy_type',)
    boolean_filters = ('is_active',)
