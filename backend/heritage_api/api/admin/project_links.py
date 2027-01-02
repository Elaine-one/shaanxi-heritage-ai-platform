"""管理端新增项目关联。共享实体只按目录主键引用，不覆盖其他项目的档案。"""
from rest_framework import serializers

from ... import models as m
from ...models.catalog import new_key
from ...services.catalog import LEVELS, cities_for, directory, highest_level, validate_listing_year


def available(source, project_id):
    return 'source_projects' not in source.details or project_id in source.details['source_projects']


def editor_choices(project_id):
    sources = [dict(id=x.pk, title=x.title, publisher=x.publisher, url=x.url)
               for x in m.Source.objects.order_by('title', 'pk') if available(x, project_id)]
    allowed = {row['id'] for row in sources}
    return {
        'sources': sources,
        'regions': list(m.Region.objects.order_by('name').values('id', 'name', 'parent_name')),
        'people': [dict(id=x.pk, name=x.name, description=x.description)
                   for x in m.Person.objects.defer('biography').order_by('name') if allowed.issuperset(x.sources)],
        'organizations': list(m.Organization.objects.order_by('name').values('id', 'name', 'kind')),
    }


class NewRelationSerializer(serializers.Serializer):
    def to_internal_value(self, data):
        # 项目允许 PATCH，但新增的每条关系都必须完整提交。
        if isinstance(data, dict):
            errors = {key: '未知字段' for key in data.keys() - self.fields.keys()}
            errors.update({key: '此项为必填项' for key, field in self.fields.items()
                           if field.required and key not in data})
            if errors:
                raise serializers.ValidationError(errors)
        return super().to_internal_value(data)


class ListingSerializer(NewRelationSerializer):
    name = serializers.CharField(max_length=255)
    level = serializers.ChoiceField(choices=(*LEVELS, '联合国教科文组织'))
    year = serializers.IntegerField(min_value=1, max_value=9999, required=False, allow_null=True)
    batch = serializers.IntegerField(min_value=1, max_value=9999, required=False, allow_null=True)
    category = serializers.CharField(max_length=255, required=False, allow_blank=True)
    number = serializers.CharField(max_length=120, required=False, allow_blank=True)
    entry_type = serializers.CharField(max_length=120, required=False, allow_blank=True)
    applicants = serializers.ListField(child=serializers.CharField(), required=False)
    protection_units_at_source = serializers.ListField(child=serializers.CharField(), required=False)
    sources = serializers.ListField(child=serializers.CharField(), required=False)

    def validate(self, attrs):
        if not validate_listing_year(attrs['level'], attrs.get('year'), attrs.get('batch')):
            raise serializers.ValidationError('公布年份和批次不一致')
        return attrs


class LinkSerializer(NewRelationSerializer):
    id = serializers.CharField(max_length=96)
    role = serializers.CharField()
    sources = serializers.ListField(child=serializers.CharField(), required=False)


class ProjectAdditions(NewRelationSerializer):
    recognitions = ListingSerializer(many=True, required=False)
    people = LinkSerializer(many=True, required=False)
    organizations = LinkSerializer(many=True, required=False)


def check_sources(groups, project_id):
    keys = set()
    for ids in groups:
        if len(ids) != len(set(ids)):
            raise serializers.ValidationError('请勿重复引用同一资料')
        keys.update(ids)
    sources = m.Source.objects.in_bulk(keys)
    if sources.keys() != keys or any(not available(x, project_id) for x in sources.values()):
        raise serializers.ValidationError('引用资料不存在或不适用于当前项目')


def add_links(project, additions):
    for row in additions.get('recognitions', []):
        identity = {key: row.get(key) for key in ('level', 'name', 'year', 'batch')}
        if project.recognitions.filter(**identity, number=row.get('number') or None,
                                       applicants=row.get('applicants', [])).exists():
            raise serializers.ValidationError('相同的名录认定已存在')
        project.recognitions.create(id=new_key(), **dict(row, number=row.get('number') or None))
    if additions.get('recognitions'):
        project.level = highest_level(project.recognitions.values_list('level', flat=True))
        project.save(update_fields=['level'])
    for key, model, manager, field, role in (
        ('people', m.Person, project.participants, 'person_id', 'relation_type'),
        ('organizations', m.Organization, project.organizations, 'organization_id', 'role'),
    ):
        rows = additions.get(key, [])
        known = model.objects.in_bulk([row['id'] for row in rows])
        if key == 'people':
            # 关联后人物自身的资料也会出现在项目详情中。
            check_sources((person.sources for person in known.values()), project.public_id)
        for row in rows:
            if row['id'] not in known:
                raise serializers.ValidationError('关联人物或机构不存在')
            link = {field: row['id'], role: row['role']}
            if manager.filter(**link).exists():
                raise serializers.ValidationError('该角色已关联到当前项目')
            if key == 'people':
                link['id'] = new_key()
            manager.create(**link, sources=row.get('sources', []))


def set_distribution(project, ids):
    # 多角色、带机构的地区关系独立保留，只维护编辑器中明确选择的流布地区。
    regions = m.Region.objects.in_bulk(ids)
    if len(regions) != len(ids) or set(regions) != set(ids):
        raise serializers.ValidationError('流布地区重复或不存在')
    existing = list(project.areas.all())
    managed = {x.region_id: x for x in existing if x.details.get('editor_distribution')}
    for key, link in managed.items():
        if key not in regions:
            link.delete()
    for key in ids:
        if key not in managed:
            if any(x.region_id == key and x.details.get('is_distribution') and x.map_visible for x in existing):
                raise serializers.ValidationError('该地区已经是流布地区')
            project.areas.create(region=regions[key], role='流布地区',
                                 details={'is_distribution': True, 'editor_distribution': True})
    areas = list(project.areas.filter(map_visible=True).values('region__id', 'region__parent_name', 'region__name'))
    cities = cities_for([dict(id=x['region__id'], parent_name=x['region__parent_name']) for x in areas],
                        directory()['cities'])
    names = [x.name for x in cities] or [x['region__name'] for x in areas]
    project.region = '、'.join(dict.fromkeys(names))
    if len(project.region) > 255:
        raise serializers.ValidationError('地区名称过长，请检查所选范围')
    if project.overview_key in managed and project.overview_key not in regions:
        project.overview_key = ''
    project.save(update_fields=['region', 'overview_key'])
