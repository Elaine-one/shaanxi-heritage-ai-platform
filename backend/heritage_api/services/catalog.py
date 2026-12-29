"""Published directory projections shared by API and knowledge export."""
import os
from pathlib import Path

from django.db.models import Prefetch, Q
from .. import models as m

LEVELS = ('国家级', '省级', '市级', '县级')


def validate_listing_year(level, year, batch):
    """批次按公布年份筛选，扩展名录的原始名称单独保留。"""
    if any(x is not None and (type(x) is not int or x <= 0) for x in (year, batch)):
        return False
    if level != '国家级' or year is None or batch is None:
        return True
    published = {2006: 1, 2008: 2, 2011: 3, 2014: 4, 2021: 5}
    if year in published:
        return published[year] == batch
    return batch not in published.values()


def highest_level(levels):
    return next((level for level in LEVELS if level in levels), None)


def _city_prefixes(city):
    # 部分地区只记直接父级，完整地址则以省市连写开头。
    return city.name, city.parent_name + city.name


def cities_for(areas, regions):
    return [x for x in regions if x.parent_name == '陕西省' and any(
        a['id'] == x.pk or (a.get('parent_name') or '').startswith(_city_prefixes(x))
        for a in areas)]


def invalidate_snapshot():
    path = os.environ.get('AGENT_CATALOG_SNAPSHOT')
    if path:
        Path(path).unlink(missing_ok=True)


def directory():
    return {
        'categories': {x.name: x.pk for x in m.Category.objects.all()},
        'cities': list(m.Region.objects.filter(parent_name='陕西省').order_by('id')),
    }


def projects(detail=False):
    """关联按稳定顺序预取，确保导入与备份恢复生成一致的公开快照。"""
    qs = m.Heritage.objects.order_by('id').prefetch_related(
        Prefetch('images', m.ProjectImage.objects.select_related('asset', 'source')),
        Prefetch('recognitions', m.Recognition.objects.order_by('pk')),
        Prefetch('areas', m.ProjectRegion.objects.select_related('region', 'group').order_by('pk')))
    if detail:
        qs = qs.prefetch_related(
            Prefetch('participants', m.ProjectPerson.objects.select_related('person').order_by('pk').prefetch_related(
                Prefetch('designations', m.Designation.objects.order_by('pk')))),
            Prefetch('organizations', m.ProjectOrganization.objects.select_related('organization').order_by('pk')),
            Prefetch('places', m.Place.objects.order_by('pk')),
            Prefetch('news', m.News.objects.filter(is_active=True).order_by('-publish_date', 'id')))
    return qs


HOME_SLOTS = 3


def homepage_choices():
    return m.Heritage.objects.filter(is_active=True, images__position=0).order_by('pk')


def homepage_slots():
    pins = dict(m.HomepageFeature.objects.values_list('position', 'project_id'))
    return [pins.get(i) for i in range(1, HOME_SLOTS + 1)]


def resolve_homepage(eligible, pins):
    # 手选优先。自动位尽量覆盖不同类别，撤回或移除封面的项目不再参与推荐。
    slots = [pk if pk in eligible else None for pk in pins]
    used = {eligible[pk] for pk in slots if pk}
    for i, pk in enumerate(slots):
        if pk is None:
            available = [key for key in eligible if key not in slots]
            if not available:
                break
            chosen = next((key for key in available if eligible[key] not in used), available[0])
            slots[i] = chosen
            used.add(eligible[chosen])
    return slots


def homepage_projects():
    eligible = dict(homepage_choices().values_list('pk', 'category'))
    slots = resolve_homepage(eligible, homepage_slots())
    selected = projects().filter(is_active=True, pk__in=slots).in_bulk()
    return [selected[pk] for pk in slots if pk in selected and selected[pk].main_image_url]


def select_projects(qs, params):
    category = params.get('category')
    region = params.get('region')
    keyword = params.get('search') or params.get('keyword')
    if category:
        qs = qs.filter(Q(category=category) | Q(category__in=m.Category.objects.filter(pk=category).values('name')))
    if region:
        area = m.Region.objects.filter(Q(pk=region) | Q(name=region)).first()
        if area:
            matches = Q(pk=area.pk)
            if area.parent_name == '陕西省':
                for prefix in _city_prefixes(area):
                    matches |= Q(parent_name__startswith=prefix)
            qs = qs.filter(areas__map_visible=True, areas__region__in=m.Region.objects.filter(matches))
        else:
            qs = qs.filter(region=region)
    if params.get('highest_level'):
        qs = qs.filter(level=params['highest_level'])
    if params.get('level') or params.get('batch'):
        listings = m.Recognition.objects.all()
        if params.get('level'):
            listings = listings.filter(level=params['level'])
        if params.get('batch'):
            batch = params['batch']
            if not batch.isascii() or not batch.isdigit() or len(batch) > 5:
                return qs.none()
            listings = listings.filter(batch=int(batch))
        fallback = Q(level=params['level'], recognitions__isnull=True) if not params.get('batch') else Q()
        qs = qs.filter(Q(pk__in=listings.values('project_id')) | fallback)
    if keyword:
        qs = qs.filter(Q(name__icontains=keyword) | Q(canonical_name__icontains=keyword)
                       | Q(aliases__icontains=keyword) | Q(recognitions__name__icontains=keyword)
                       | Q(recognitions__number__icontains=keyword)
                       | Q(participants__person__name__icontains=keyword))
    return qs.distinct()


def _region_ids(areas, cities):
    ids = dict.fromkeys(area.pk for area in areas)
    for city in cities:
        if any(area.parent_name.startswith(_city_prefixes(city)) for area in areas):
            ids[city.pk] = None
    return list(ids)


def card(p, refs):
    levels = list(dict.fromkeys(x.level for x in p.recognitions.all()))
    areas = [r.region for r in p.areas.all() if r.map_visible]
    ids = _region_ids(areas, refs['cities'])
    return dict(id=p.id, public_id=p.public_id, name=p.name, canonical_name=p.canonical_name or p.name,
                category=p.category, category_id=refs['categories'].get(p.category, p.category),
                region=p.region, region_ids=ids, level=p.level, levels=levels or ([p.level] if p.level else []),
                international='联合国教科文组织' in levels, description=p.description,
                main_image_url=p.main_image_url or '')


# 公开图片元数据仅包含署名、许可、拍摄信息和明确的改动声明。
IMAGE_CREDITS = ('creator', 'license', 'license_url', 'attribution', 'credit_line',
                 'captured_on', 'modification', 'image_photographer', 'institution')


def image_map(p):
    return {x.asset.url: dict(
        id=x.pk, title=x.title, description=x.description, source_url=x.source.url,
        width=x.asset.width, height=x.asset.height,
        **{key: x.credits[key] for key in IMAGE_CREDITS if key in x.credits})
        for x in p.images.all()}


def detail(p, refs, *, admin=False):
    ids = dict.fromkeys(p.introduction_sources)
    for section in p.sections:
        ids.update(dict.fromkeys(section.get('sources', [])))
    recs, people, orgs, areas, places = [], [], [], [], []
    for x in p.recognitions.all():
        ids.update(dict.fromkeys(x.sources))
        recs.append(dict(id=x.id, name=x.name, level=x.level, batch=x.batch, year=x.year,
                         number=x.number, category=x.category, entry_type=x.entry_type, sources=x.sources,
                         applicants=x.applicants, protection_units_at_source=x.protection_units_at_source,
                         **x.particulars))
    for x in p.participants.all():
        ids.update(dict.fromkeys(x.sources + x.person.sources))
        designations = []
        for d in x.designations.all():
            ids.update(dict.fromkeys(d.sources))
            designations.append(dict(level=d.level, batch=d.batch, number=d.number,
                                     project_recognition_id=d.recognition_id, sources=d.sources))
        people.append(dict(id=x.person_id, relation_id=x.id, name=x.person.name, relation_type=x.relation_type,
                           description=x.person.description, designations=designations, sources=x.sources,
                           person_sources=x.person.sources))
    for x in p.organizations.all():
        ids.update(dict.fromkeys(x.sources))
        orgs.append(dict(id=x.organization_id, name=x.organization.name, role=x.role,
                         description=x.description, sources=x.sources, **x.context))
        if admin:
            orgs[-1]['relation_id'] = x.pk
    for x in p.areas.all():
        ids.update(dict.fromkeys(x.sources))
        distribution = x.map_visible and x.details.get('is_distribution', False)
        areas.append(dict(id=x.region_id, name=x.region.name, role=x.role, is_distribution=distribution,
                          group_id=x.group_id, sources=x.sources))
    for x in p.places.all():
        ids.update(dict.fromkeys(x.sources))
        places.append(dict(id=x.id, name=x.name, kind=x.kind, region_id=x.region_id, organization_id=x.organization_id,
                           address=x.address, visit_status=x.visit_status, navigation=False, sources=x.sources,
                           **x.details))
    if 'sources' not in refs:
        refs['sources'] = m.Source.objects.in_bulk()
    sources = [dict(id=s.id, title=s.title, publisher=s.publisher, url=s.url)
               for s in (refs['sources'][key] for key in ids)]
    images = image_map(p)
    return dict(**card(p, refs), aliases=p.aliases, sections=p.sections,
                introduction_sources=p.introduction_sources, recognitions=recs, people=people,
                organizations=orgs, regions=areas, places=places, sources=sources,
                cover=dict(url=p.main_image_url, **images.get(p.main_image_url, {})) if p.main_image_url else None,
                gallery=[dict(url=url, **images.get(url, {})) for url in p.gallery_image_urls],
                gallery_image_urls=p.gallery_image_urls,
                related_news=[dict(id=n.id, title=n.title) for n in p.news.all()])


def map_points(p, cities):
    # 一个坐标可以服务多个项目。仅在同一项目内按坐标合并，保留概览选择。
    points = {}
    selected = p.overview_key
    rows = [(x, x.kind, x.region) for x in p.places.all()]
    rows += [(x.region, '文化关联区域', x.region) for x in p.areas.all() if x.map_visible]
    for obj, kind, region in rows:
        pt = obj.reference_point
        if not pt:
            continue
        pair = (pt['longitude'], pt['latitude'])
        # 同点的多个地区都可命中筛选，概览标志只决定采用哪个地点的显示信息。
        ids = points[pair]['region_ids'] if pair in points else []
        if region:
            ids.extend(key for key in _region_ids([region], cities) if key not in ids)
        if pair in points and obj.pk != selected:
            continue
        points[pair] = dict(id=f'{p.pk}/{obj.pk}', project_id=p.pk, name=obj.name,
                            lng=pair[0], lat=pair[1], crs=pt['coordinate_system'], precision=pt['precision'],
                            kind=kind, reference_object=pt['reference_object'], source=pt['source'],
                            region_ids=ids, overview=obj.pk == selected, navigation=False)
    if points and not any(v['overview'] for v in points.values()):
        next(iter(points.values()))['overview'] = True
    return list(points.values())


def public_asset(path, *, include_inactive=False):
    policies = m.PolicyAttachment.objects.filter(asset__path=path)
    news = m.News.objects.filter(cover_asset__path=path)
    images = m.ProjectImage.objects.filter(asset__path=path)
    if not include_inactive:
        policies = policies.filter(policy__is_active=True)
        news = news.filter(is_active=True)
        images = images.filter(project__is_active=True)
    return policies.exists() or news.exists() or images.exists()
