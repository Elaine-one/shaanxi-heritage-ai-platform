"""管理端内容 CRUD：包含未发布记录，且不增加公开浏览计数。"""
import hashlib

from django.core.exceptions import ValidationError
from django.core.files.storage import default_storage
from django.db import transaction
from django.db.models import F, Q
from rest_framework import serializers, viewsets
from rest_framework.decorators import action
from rest_framework.exceptions import APIException
from rest_framework.permissions import IsAdminUser
from rest_framework.response import Response

from ...models import CatalogRelease, Category, Heritage, News, Policy, PolicyAttachment, ProjectImage, Source
from ...models.catalog import HomepageFeature, new_key
from ...services import catalog
from ...serializers.fields import StrictPositiveIDRelatedField, StrictPositiveIntIDField
from ...serializers.heritage import HeritageSerializer, NewsSerializer, PolicySerializer
from ...services.catalog import (
    LEVELS, highest_level, image_map, invalidate_snapshot, projects, select_projects, validate_listing_year,
)
from ...services.catalog_media import receive_asset
from ...utils import parse_positive_int_id
from .common import AdminUserPagination, log_admin_operation
from .project_links import ProjectAdditions, add_links, check_sources, editor_choices, set_distribution


def order_images(project, urls):
    # 先移出最终顺位范围，避免交换位置时碰撞唯一键。
    existing = {x.asset.url: x for x in project.images.select_related('asset')}
    if not set(urls) <= existing.keys() or len(urls) != len(set(urls)):
        raise serializers.ValidationError('图片归属不正确或重复')
    project.images.exclude(pk__in=[existing[url].pk for url in urls]).delete()
    project.images.update(position=F('position') + len(existing) + 1)
    for pos, url in enumerate(urls):
        ProjectImage.objects.filter(pk=existing[url].pk).update(position=pos)


class RevisionConflict(APIException):
    status_code = 409
    default_detail = '该内容已修订，请刷新核对后再保存。'


def check_revision(data, instance):
    if parse_positive_int_id(data.get('revision')) != instance.revision:
        raise RevisionConflict()


def mark_edited(release, affects_public):
    release.edited = True
    release.save()
    # 与导出共用发布锁。仅草稿的改动不影响公开知识，仍需防止换包覆盖。
    if affects_public:
        invalidate_snapshot()


def project_relation(group, manager, key, row, allowed):
    """同一实体可以承担多种角色，精确定位时仍需核对项目和实体归属。"""
    if not isinstance(row, dict) or not isinstance(row.get('id'), str) or not row['id']:
        raise serializers.ValidationError({group: '关联标识错误'})
    identity = {key: row['id']}
    if 'relation_id' in row and group in ('people', 'organizations'):
        relation_id = row['relation_id']
        if group == 'organizations':
            relation_id = parse_positive_int_id(relation_id)
        elif not isinstance(relation_id, str):
            relation_id = None
        if not relation_id:
            raise serializers.ValidationError({group: '关系标识错误'})
        identity['pk'] = relation_id
    identifiers = {'id', 'relation_id'} if 'pk' in identity else {'id'}
    if set(row) - allowed - identifiers:
        raise serializers.ValidationError({group: '仅提交本项目可编辑字段的变更'})
    matches = list(manager.filter(**identity)[:2])
    if len(matches) != 1 or any(getattr(matches[0], k) != v for k, v in identity.items()):
        raise serializers.ValidationError({group: '无法唯一确定本项目关联'})
    return matches[0]


class AdminHeritageSerializer(HeritageSerializer):
    additions = ProjectAdditions(write_only=True, required=False)
    distribution_ids = serializers.ListField(child=serializers.CharField(max_length=96), required=False, write_only=True)
    introduction_sources = serializers.ListField(child=serializers.CharField(max_length=96), required=False)

    class Meta(HeritageSerializer.Meta):
        fields = [*HeritageSerializer.Meta.fields, 'additions', 'distribution_ids', 'introduction_sources']

    main_image_url = serializers.CharField(max_length=500, required=False, allow_blank=True, allow_null=True)
    gallery_image_urls = serializers.ListField(child=serializers.CharField(max_length=500), required=False)
    aliases = serializers.ListField(child=serializers.CharField(max_length=200), required=False)

    def to_representation(self, instance):
        self.context['admin'] = True
        result = super().to_representation(instance)
        result.update(is_active=instance.is_active, revision=instance.revision)
        if 'regions' in result:
            result['distribution_ids'] = [x.region_id for x in instance.areas.all()
                                          if x.details.get('editor_distribution')]
        return result

    def create(self, validated_data):
        validated_data.pop('main_image_url', None)
        validated_data.pop('gallery_image_urls', None)
        return self.save_project(validated_data)

    def save_project(self, attrs, instance=None):
        additions = attrs.pop('additions', {})
        regions = attrs.pop('distribution_ids', None)
        project = super().create(attrs) if instance is None else super().update(instance, attrs)
        if additions:
            add_links(project, additions)
        if regions is not None:
            set_distribution(project, regions)
        return project

    def validate_sections(self, sections):
        if not isinstance(sections, list):
            raise serializers.ValidationError('章节应为数组')
        groups = []
        for row in sections:
            if (not isinstance(row, dict) or set(row) - {'title', 'text', 'sources'}
                    or not all(isinstance(row.get(k), str) and row[k].strip() for k in ('title', 'text'))
                    or not isinstance(row.get('sources', []), list)
                    or not all(isinstance(k, str) for k in row.get('sources', []))):
                raise serializers.ValidationError('请核对章节标题、正文和资料标识')
            groups.append(row.get('sources', []))
        check_sources(groups, getattr(self.instance, 'public_id', None))
        return sections

    def validate_gallery_image_urls(self, urls):
        if not isinstance(self.initial_data.get("gallery_image_urls"), list):
            raise serializers.ValidationError("图集必须按顺序提供资源引用")
        return urls

    def validate(self, attrs):
        if {'latitude', 'longitude', 'lat', 'lng'} & self.initial_data.keys():
            raise serializers.ValidationError('项目不能直接保存无用途的经纬度，请关联已核实的地区或场所')
        if 'category' in attrs and Category.objects.exists() and not Category.objects.filter(name=attrs['category']).exists():
            raise serializers.ValidationError({'category': '请选择目录中的分类'})
        additions = attrs.get('additions', {})
        groups = [row.get('sources', []) for rows in additions.values() for row in rows]
        groups.append(attrs.get('introduction_sources', []))
        check_sources(groups, getattr(self.instance, 'public_id', None))
        if 'regions' in self.initial_data:
            raise serializers.ValidationError({'regions': '请使用流布地区选择器维护地区关联'})
        if self.instance is None and any(
                self.initial_data.get(k) for k in ('people', 'recognitions', 'places', 'organizations', 'images')):
            raise serializers.ValidationError('请使用新增关联或图片上传入口')
        p = self.instance
        if attrs.get('level') and attrs['level'] not in LEVELS:
            raise serializers.ValidationError({'level': '未知国内名录层级'})
        if p:
            if 'level' in attrs and attrs['level'] != p.level and p.recognitions.exists():
                raise serializers.ValidationError({'level': '由认定记录确定，不能直接覆盖'})
            if 'region' in attrs and attrs['region'] != p.region and (p.areas.exists() or p.recognitions.exists()):
                raise serializers.ValidationError({'region': '由关联记录确定，不能直接覆盖'})
        gallery = attrs.get('gallery_image_urls', getattr(p, 'gallery_image_urls', []))
        cover = attrs.get('main_image_url', getattr(p, 'main_image_url', None))
        if len(set(gallery)) != len(gallery) or cover in gallery:
            raise serializers.ValidationError('相同图片不能重复展示')
        owned = set(image_map(p)) if p else set()
        for url in [cover, *gallery]:
            if url and url not in owned:
                raise serializers.ValidationError('不能使用其他项目或未登记的目录资源')
        return attrs

    def update(self, instance, validated_data):
        if 'main_image_url' in validated_data or 'gallery_image_urls' in validated_data:
            cover = validated_data.pop('main_image_url', instance.main_image_url)
            gallery = validated_data.pop('gallery_image_urls', instance.gallery_image_urls)
            if gallery and not cover:
                raise serializers.ValidationError('保留附图时请选择封面')
            order_images(instance, ([cover] if cover else []) + gallery)
        edits = (
            ('recognitions', instance.recognitions, 'id',
             {'name', 'number', 'category', 'entry_type', 'batch', 'year', 'level', 'applicants', 'protection_units_at_source'}),
            ('people', instance.participants, 'person_id', {'relation_type'}),
            ('organizations', instance.organizations, 'organization_id', {'role', 'description'}),
            ('places', instance.places, 'id', {'kind', 'address', 'visit_status'}),
            ('images', instance.images, 'id', {'title', 'description'}),
        )
        for group, manager, key, allowed in edits:
            if group not in self.initial_data:
                continue
            rows = self.initial_data[group]
            if not isinstance(rows, list):
                raise serializers.ValidationError({group: '应为数组'})
            seen = set()
            for row in rows:
                obj = project_relation(group, manager, key, row, allowed)
                if group == 'recognitions' and 'level' in row and row['level'] not in (*LEVELS, '联合国教科文组织'):
                    raise serializers.ValidationError({group: '未知的认定层级'})
                if obj.pk in seen:
                    raise serializers.ValidationError({group: '不能重复修改同一关联'})
                seen.add(obj.pk)
                for field in allowed.intersection(row):
                    value = row[field]
                    if field in ('applicants', 'protection_units_at_source'):
                        if not isinstance(value, list) or not all(isinstance(v, str) and v.strip() for v in value):
                            raise serializers.ValidationError({field: '应为名称列表'})
                        if obj.particulars.get('protection_pairs') and value != getattr(obj, field):
                            raise serializers.ValidationError({field: '多地对应关系必须一起核实'})
                    elif field in ('year', 'batch'):
                        if value is not None and (type(value) is not int or not 0 < value <= 9999):
                            raise serializers.ValidationError({field: '需为正整数或空值'})
                    elif value is not None and not isinstance(value, str):
                        raise serializers.ValidationError({field: '内容必须为文本'})
                    elif isinstance(value, str):
                        value = value.strip()
                        if not value and obj._meta.get_field(field).null:
                            value = None
                    if field in ('applicants', 'protection_units_at_source') and not value:
                        raise serializers.ValidationError({field: '不得清空现有证据'})
                    if value != getattr(obj, field):
                        model_field = obj._meta.get_field(field)
                        optional = (value is None and model_field.null) or (
                            group == 'images' and field == 'description' and value == '')
                        if not optional:
                            try:
                                value = model_field.clean(value, obj)
                            except ValidationError as exc:
                                raise serializers.ValidationError({field: exc.messages}) from exc
                        setattr(obj, field, value)
                if group == 'recognitions' and not validate_listing_year(obj.level, obj.year, obj.batch):
                    raise serializers.ValidationError({group: '认定级别、公布年份和批次不一致'})
                obj.save()
        if instance.recognitions.exists():
            validated_data['level'] = highest_level(instance.recognitions.values_list('level', flat=True))
        return self.save_project(validated_data, instance)


class AdminNewsSerializer(NewsSerializer):
    clear_cover = serializers.BooleanField(write_only=True, required=False)

    def update(self, instance, validated_data):
        if validated_data.pop('clear_cover', False):
            instance.cover_asset = None
            instance.cover_credit = {}
        return super().update(instance, validated_data)

    def create(self, validated_data):
        validated_data.pop('clear_cover', None)
        return super().create(validated_data)

    project_ids = StrictPositiveIDRelatedField(source='projects', many=True, required=False,
                                               queryset=Heritage.objects.all())

    def validate_project_ids(self, projects):
        # DRF 的多对多字段会遍历字典的键，空对象因此可能被误当成清空关联。
        if not isinstance(self.initial_data.get('project_ids'), list):
            raise serializers.ValidationError('项目标识应为数组')
        existing = set(self.instance.projects.values_list('pk', flat=True)) if self.instance else set()
        if any(not x.is_active and x.pk not in existing for x in projects):
            raise serializers.ValidationError('不能新增已撤回的项目')
        if len(projects) != len({x.pk for x in projects}):
            raise serializers.ValidationError('项目关联重复')
        return projects

    class Meta(NewsSerializer.Meta):
        fields = [*NewsSerializer.Meta.fields, 'project_ids', 'clear_cover']
        read_only_fields = [*NewsSerializer.Meta.read_only_fields, 'id', 'view_count']


class AdminPolicySerializer(PolicySerializer):
    remove_attachment_ids = serializers.ListField(child=StrictPositiveIntIDField(),
                                                  write_only=True, required=False)

    def create(self, validated_data):
        validated_data.pop('remove_attachment_ids', None)
        return super().create(validated_data)

    class Meta(PolicySerializer.Meta):
        fields = [*PolicySerializer.Meta.fields, 'remove_attachment_ids']
        read_only_fields = [*PolicySerializer.Meta.read_only_fields, 'id', 'view_count']

    def update(self, instance, validated_data):
        removed = validated_data.pop('remove_attachment_ids', [])
        if removed:
            targets = instance.attachments.filter(pk__in=removed)
            if targets.count() != len(removed):
                raise serializers.ValidationError('附件标识错误')
            targets.delete()
        if 'content' in validated_data and validated_data['content'] != instance.content:
            instance.particulars['original_text_sha256'] = hashlib.sha256(validated_data['content'].encode()).hexdigest()
        return super().update(instance, validated_data)


class AdminContentViewSet(viewsets.ModelViewSet):
    permission_classes = [IsAdminUser]
    pagination_class = AdminUserPagination
    search_fields = ()
    exact_filters = ()
    boolean_filters = ()

    @action(detail=True, methods=['post'])
    @transaction.atomic
    def upload(self, request, pk=None):
        data = request.data
        if not isinstance(data, dict) or not request.FILES.get('file'):
            raise serializers.ValidationError('请选择上传文件')
        for key in ('title', 'creator', 'source_url', 'description', 'replace_id', 'role'):
            if key in data and not isinstance(data[key], str):
                raise serializers.ValidationError({key: '内容必须为文本'})
        release, _ = CatalogRelease.objects.select_for_update().get_or_create(pk=1)
        obj = self.get_object()
        check_revision(data, obj)
        title = data.get('title', '').strip()
        creator = data.get('creator', '').strip()
        link = data.get('source_url', '').strip()
        if link:
            serializers.URLField(max_length=1000).run_validation(link)
            if not link.startswith(('https://', 'http://')):
                raise serializers.ValidationError('仅支持网页来源')
        if not title and not isinstance(obj, News):
            raise serializers.ValidationError('请填写标题')
        replace = data.get('replace_id')
        if replace is not None and not replace.strip():
            raise serializers.ValidationError('替换标识无效')
        if isinstance(obj, Heritage):
            role = data.get('role')
            target = obj.images.filter(pk=replace).first() if replace else None
            if (role not in ('cover', 'gallery') or (replace and (not target or target.pk != replace))
                    or (target and (role == 'cover') != (target.position == 0))):
                raise serializers.ValidationError('图片位置或替换标识无效')
            if role == 'gallery' and not obj.main_image_url:
                raise serializers.ValidationError('请先上传封面')
            asset = receive_asset(request.FILES.get('file'), 'heritage_images', obj.public_id)
            if obj.images.filter(asset=asset).exclude(pk=replace).exists():
                raise serializers.ValidationError('项目已使用该图片')
            source = Source.objects.create(id=new_key(), title=title, url=link, publisher=creator)
            attrs = dict(title=title, source=source, asset=asset, description=data.get('description', '').strip(),
                         credits={'creator': creator})
            if target:
                ProjectImage.objects.filter(pk=target.pk).update(**attrs)
            else:
                old = [x.asset.url for x in obj.images.all()]
                ProjectImage.objects.create(id=new_key(), project=obj, position=len(old), **attrs)
                if role == 'cover':
                    order_images(obj, [asset.url, *old])
        elif isinstance(obj, Policy):
            target = None
            if replace:
                replace = parse_positive_int_id(replace)
                if replace is None:
                    raise serializers.ValidationError('附件标识错误')
                target = obj.attachments.filter(pk=replace).first()
                if not target:
                    raise serializers.ValidationError('附件不属于此政策')
            asset = receive_asset(request.FILES.get('file'), 'policy_attachments', obj.public_id)
            if obj.attachments.filter(asset=asset).exclude(pk=replace or None).exists():
                raise serializers.ValidationError('重复附件')
            if target:
                PolicyAttachment.objects.filter(pk=target.pk).update(asset=asset, title=title, original_url=link)
            else:
                PolicyAttachment.objects.create(policy=obj, asset=asset, title=title, original_url=link)
        else:
            obj.cover_asset = receive_asset(request.FILES.get('file'), 'news_images', obj.public_id)
            obj.cover_credit = dict(creator=creator, source_url=link)
        obj.revision += 1
        update = ['revision']
        if isinstance(obj, News):
            update += ['cover_asset', 'cover_credit', 'updated_at']
        obj.save(update_fields=update)
        self.record_operation('update', obj)
        mark_edited(release, obj.is_active)
        return Response(self.get_serializer(self.get_object()).data)

    @transaction.atomic
    def _write(self, action, request, *args, **kwargs):
        if not isinstance(request.data, dict):
            raise serializers.ValidationError('请提交单条内容')
        if any(request.data.get(k) for k in ('image_url', 'attachment_url')):
            raise serializers.ValidationError('请使用本地资源上传入口，不接受外部图片或附件链接')
        release, _ = CatalogRelease.objects.select_for_update().get_or_create(pk=1)
        instance = None
        was_public = False
        if action != 'create':
            instance = self.get_object()
            check_revision(request.data, instance)
            if action == 'update' and not request.data.keys() - {'revision'}:
                raise serializers.ValidationError('请提交修改内容')
            was_public = instance.is_active
        response = getattr(super(), action)(request, *args, **kwargs)
        if was_public and isinstance(instance, Heritage) and (
                action == 'destroy' or not response.data.get('is_active') or not response.data.get('main_image_url')):
            HomepageFeature.objects.filter(project=instance).delete()
        mark_edited(release, was_public or (response.data or {}).get('is_active', False))
        return response

    def create(self, request, *args, **kwargs):
        return self._write('create', request, *args, **kwargs)

    def update(self, request, *args, **kwargs):
        return self._write('update', request, *args, **kwargs)

    def destroy(self, request, *args, **kwargs):
        return self._write('destroy', request, *args, **kwargs)

    def get_queryset(self):
        queryset = super().get_queryset()
        # 后台保存正文时锁住同一行，避免全量保存覆盖并发增加的阅读量。
        if self.action in ('update', 'partial_update'):
            queryset = queryset.select_for_update()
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
        self.record_operation('update', serializer.save(revision=serializer.instance.revision + 1))

    def perform_destroy(self, instance):
        self.record_operation('delete', instance)
        instance.is_active = False
        instance.revision += 1
        instance.save(update_fields=['is_active', 'revision'])


class AdminHeritageViewSet(AdminContentViewSet):
    queryset = Heritage.objects.all().order_by('id')
    serializer_class = AdminHeritageSerializer
    resource_type = 'heritage'

    @action(detail=False, methods=['get'], url_path='editor-choices')
    def editor_choices(self, request):
        project_id = None
        if 'project' in request.query_params:
            pk = parse_positive_int_id(request.query_params['project'])
            project_id = Heritage.objects.filter(pk=pk).values_list('public_id', flat=True).first()
            if not project_id:
                raise serializers.ValidationError('项目不存在')
        return Response(editor_choices(project_id))

    @action(detail=False, methods=['get', 'put'])
    @transaction.atomic
    def homepage(self, request):
        if request.method in ('GET', 'HEAD'):
            options = catalog.homepage_choices().values('id', 'name', 'category', 'region', 'images__asset__path')
            rows = list(options)
            for row in rows:
                row['main_image_url'] = default_storage.url(row.pop('images__asset__path'))
            slots = catalog.homepage_slots()
            current = catalog.resolve_homepage({row['id']: row['category'] for row in rows}, slots)
            return Response({'slots': slots, 'options': rows, 'current': current})
        release, _ = CatalogRelease.objects.select_for_update().get_or_create(pk=1)
        if not isinstance(request.data, dict):
            raise serializers.ValidationError('请提交首页推荐位置')
        for key in ('slots', 'previous'):
            values = request.data.get(key)
            if (not isinstance(values, list) or len(values) != catalog.HOME_SLOTS
                    or any(pk is not None and (type(pk) is not int or not 0 < pk < 2**63) for pk in values)):
                raise serializers.ValidationError('请核对首页推荐位置')
        if request.data['previous'] != catalog.homepage_slots():
            raise RevisionConflict()
        slots = request.data['slots']
        ids = [pk for pk in slots if pk]
        if catalog.homepage_choices().filter(pk__in=ids).count() != len(ids):
            raise serializers.ValidationError('请选择不同的已发布项目，且项目须有封面')
        if slots != request.data['previous']:
            HomepageFeature.objects.all().delete()
            HomepageFeature.objects.bulk_create([
                HomepageFeature(position=i, project_id=pk) for i, pk in enumerate(slots, 1) if pk
            ])
            log_admin_operation(request, 'update', 'homepage', resource_name='首页推荐', detail={'slots': slots})
            mark_edited(release, False)
        return Response({'slots': slots})

    def get_queryset(self):
        return select_projects(projects(self.action != 'list'), self.request.query_params)


class AdminNewsViewSet(AdminContentViewSet):
    queryset = News.objects.prefetch_related('projects').order_by('-publish_date', '-id')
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
