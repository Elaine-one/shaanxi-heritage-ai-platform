"""Import an audited, offline heritage package into a dedicated catalog."""
import hashlib
import json
import re
from collections import defaultdict
from pathlib import Path
from zipfile import BadZipFile

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from heritage_api.services.catalog_media import asset_from_bytes, store_asset

from heritage_api import models as m
from heritage_api.services.catalog import (
    IMAGE_CREDITS, LEVELS, cities_for, highest_level, invalidate_snapshot, validate_listing_year,
)


def require(condition, message):
    if not condition:
        raise CommandError(message)


def unique_object(pairs):
    obj = dict(pairs)
    require(len(obj) == len(pairs), 'JSON 对象存在同名字段')
    return obj


def read(path):
    return json.loads(path.read_text(encoding='utf-8-sig'), object_pairs_hook=unique_object)


def indexed(rows):
    result = {}
    for row in rows:
        key = row['id']
        require(re.fullmatch('[a-zA-Z0-9_-]{1,96}', key) and key.lower() not in result,
                f'无效或重复的业务标识 {key}')
        require(key == key.lower(), f'业务标识应为小写 {key}')
        result[key] = row
    return result


def numeric_id(key):
    # 数字链接独立于文件顺序。碰撞时整包拒绝，绝不重新分配已有键。
    return 100000000 + int(hashlib.sha256(key.encode()).hexdigest(), 16) % 900000000


def fields(row, keys):
    return {k: row[k] for k in keys.split() if k in row}


def policy_type(kind):
    for token, code in [('法律', 'law'), ('法规', 'law'), ('规章', 'regulation'),
                        ('通知', 'notice'), ('公告', 'notice'), ('意见', 'guidance'),
                        ('规划', 'plan'), ('标准', 'standard')]:
        if token in kind:
            return code
    return 'other'


class Package:
    def __init__(self, root, decisions):
        self.root = root.resolve(strict=True)
        self.decisions = decisions
        self.rows = defaultdict(list)
        self.files = {}
        self.assets = {}
        data = {k: read(root / (k + '.json')) for k in (
            'categories', 'regions', 'people', 'person-relations', 'recognitions',
            'sources', 'media', 'news')}
        for name in ('projects', 'policies'):
            data[name] = [read(p) for p in sorted((root / name).glob('*.json'))]
        require(data['projects'] and data['policies'], '缺少项目或政策目录')
        self.data = {k: indexed(v) for k, v in data.items()}
        self.digest = hashlib.sha256(json.dumps(
            [data, decisions], ensure_ascii=False, sort_keys=True).encode()).hexdigest()
        require(decisions.get('overview', {}).keys() <= self.data['projects'].keys()
                and decisions.get('recognitions', {}).keys() <= self.data['recognitions'].keys(),
                '核准清单引用了未知项目或认定')
        # 公告、公示等限定名单的文件，不能因查阅过就成为任意项目的依据。
        self.source_projects = decisions.get('source_projects', {})
        for source, project_ids in self.source_projects.items():
            require(source in self.data['sources'] and isinstance(project_ids, list)
                    and set(project_ids) <= self.data['projects'].keys(), f'来源范围无效 {source}')
        self.prepare()

    def add(self, obj):
        self.rows[type(obj)].append(obj)
        return obj

    def evidence(self, row):
        refs = row.get('sources', [])
        require(isinstance(refs, list) and len(refs) == len(set(refs))
                and set(refs) <= self.data['sources'].keys(),
                f'资料引用无效 {row.get("id", "")}')
        return refs

    def project_evidence(self, project_id, row):
        refs = self.evidence(row)
        for source in refs:
            if source in self.source_projects:
                require(project_id in self.source_projects[source], f'来源不适用于该项目 {project_id} {source}')
        return refs

    def point(self, row):
        point = row.get('reference_point')
        if point is not None:
            require(isinstance(point, dict) and point.get('coordinate_system') == 'WGS84'
                    and all(type(point.get(k)) in (float, int) for k in ('longitude', 'latitude'))
                    and -180 <= point['longitude'] <= 180 and -90 <= point['latitude'] <= 90
                    and (point['longitude'] or point['latitude'])
                    and all(isinstance(point.get(k), str) and point[k].strip()
                            for k in ('precision', 'reference_object'))
                    and point.get('source') in self.data['sources'], f'地图参考点无效 {row["id"]}')
        return point

    def asset(self, row, folder, owner):
        path = (self.root / row['path']).resolve(strict=True)
        allowed = self.root.parent / folder
        require(path.is_relative_to(allowed) and path.is_file(), f'资源越界 {path.name}')
        content = path.read_bytes()
        checksum = hashlib.sha256(content).hexdigest()
        require(checksum == row['sha256'], f'摘要不符 {path.name}')
        scope = 'heritage_images' if folder == 'media' else 'policy_attachments'
        asset = asset_from_bytes(content, scope, owner)
        if folder == 'media':
            require((asset.width, asset.height) == (row['width'], row['height']), f'尺寸不符 {path.name}')
        if checksum not in self.assets:
            self.assets[checksum] = self.add(asset)
            self.files[checksum] = path
        require(self.assets[checksum].path == asset.path, f'重复资源归属不同 {path.name}')
        return self.assets[checksum]

    def prepare(self):
        data = self.data
        for row in data['sources'].values():
            require(row['url'].startswith(('https://', 'http://')), row['id'])
            details = fields(row, 'type document_number author published published_at license license_url')
            if row['id'] in self.source_projects:
                details['source_projects'] = self.source_projects[row['id']]
            self.add(m.Source(**fields(row, 'id title url'), publisher=row.get('publisher') or '',
                              details=details))
        for row in data['categories'].values():
            self.add(m.Category(**fields(row, 'id name'), sources=self.evidence(row)))
        for row in data['regions'].values():
            self.add(m.Region(**fields(row, 'id name'), parent_name=row.get('parent_name') or '',
                              reference_point=self.point(row), sources=self.evidence(row)))
        for row in data['people'].values():
            self.add(m.Person(**fields(row, 'id name'), sources=self.evidence(row),
                              biography=fields(row, 'gender birth_date death_date native_place ethnicity'),
                              description=row.get('description') or ''))

        self.orgs = {}
        self.used_images = set()
        self.used_recognitions = set()
        for p in data['projects'].values():
            self.project(p)
        require(self.used_images == data['media'].keys(), '存在无归属的媒体记录')
        require(self.used_recognitions == data['recognitions'].keys(), '存在无归属的认定')
        for row in data['person-relations'].values():
            pid = row['project_id']
            require(row['person_id'] in data['people'] and pid in data['projects'], row['id'])
            self.project_evidence(pid, data['people'][row['person_id']])
            link = self.add(m.ProjectPerson(**fields(row, 'id person_id relation_type'),
                                           project_id=numeric_id(pid), sources=self.project_evidence(pid, row)))
            for item in row.get('designations', []):
                rid = item.get('project_recognition_id')
                require(not rid or data['recognitions'][rid]['project_id'] == pid, f'跨项目个人认定 {rid}')
                self.add(m.Designation(participant=link, recognition_id=rid,
                                       sources=self.project_evidence(pid, item), **fields(item, 'level batch number')))
        for row in data['policies'].values():
            require(hashlib.sha256(row['original_text'].encode()).hexdigest()
                    == row['original_text_sha256'], f'原文摘要错误 {row["id"]}')
            policy = self.add(m.Policy(
                public_id=row['id'], id=numeric_id(row['id']), content=row['original_text'],
                kind_raw=row['kind'], policy_type=policy_type(row['kind']),
                source_key=row['source'], source_url=data['sources'][row['source']]['url'],
                policy_number=row.get('document_number'), publish_date=row['published_on'],
                effective_date=row.get('effective_on'),
                particulars=fields(row, 'approved_by promulgation_text reference_source original_text_sha256'),
                **fields(row, 'title summary issuing_authority adopted_on approved_on signed_on legal_status_evidence')))
            for att in row.get('attachments', []):
                asset = self.asset(att, 'attachments', row['id'])
                self.add(m.PolicyAttachment(policy=policy, asset=asset, title=att['title'], original_url=att['url']))
        for row in data['news'].values():
            news = self.add(m.News(public_id=row['id'], id=numeric_id(row['id']),
                                   source_key=row['source'], source_url=data['sources'][row['source']]['url'],
                                   source=row['publisher'], publish_date=row['published_on'],
                                   original_publisher=row.get('original_publisher') or '',
                                   **fields(row, 'title summary content')))
            related = row['related_project_ids']
            require(isinstance(related, list) and len(set(related)) == len(related), f'资讯项目关联无效 {row["id"]}')
            for pid in related:
                require(pid in data['projects'], f'资讯引用无效 {pid}')
                self.add(m.News.projects.through(news_id=news.pk, heritage_id=numeric_id(pid)))
        for model, rows in self.rows.items():
            keys = [x.pk for x in rows if x.pk is not None]
            require(len(keys) == len(set(keys)), f'{model.__name__} 主键冲突')
            for item in rows:
                for field in model._meta.concrete_fields:
                    val = getattr(item, field.attname)
                    if val is not None and field.max_length:
                        require(len(str(val)) <= field.max_length, f'{model.__name__}.{field.name} 超长 {item.pk}')

    def project(self, p):
        key = p['id']
        pid = numeric_id(key)
        rows = self.data
        levels = []
        for rid in p['recognition_ids']:
            r = rows['recognitions'][rid]
            require(rid not in self.used_recognitions and r['project_id'] == key, f'名录归属错误 {rid}')
            self.used_recognitions.add(rid)
            require(r['level'] in (*LEVELS, '联合国教科文组织'), f'认定级别无效 {rid}')
            levels.append(r['level'])
            decision = self.decisions.get('recognitions', {}).get(rid, {})
            require('excluded_sources' not in decision, f'请在数据源修正认定引用，并在 source_projects 中限定范围 {rid}')
            refs = self.project_evidence(key, r)
            require(refs, f'认定缺少来源 {rid}')
            require(validate_listing_year(r['level'], r.get('year'), r.get('batch')),
                    f'公布年份与批次不符 {rid}')
            extra = fields(r, 'notice_signed_on document_number list_name submission_type applicants_as_published')
            if r.get('project_sequence') is not None:
                extra['project_sequence'] = str(r['project_sequence'])
            for applicant, unit in decision.get('protection_pairs', {}).items():
                require(applicant in r['applicants'] and unit in r['protection_units_at_source'], rid)
            extra.update(fields(decision, 'protection_pairs'))
            self.add(m.Recognition(project_id=pid, sources=refs, particulars=extra,
                                   **fields(r, 'id name level year batch number category entry_type applicants protection_units_at_source')))
        groups = {}
        project_organizations = set()
        place_ids = {place['id'] for place in p['places']}
        for kind in ('organizations', 'groups'):
            for row in p.get(kind, []):
                oid = row['id']
                require(not row.get('region_id') or row['region_id'] in rows['regions'], f'机构地区无效 {oid}')
                require(not row.get('place_id') or row['place_id'] in place_ids, f'机构场所归属错误 {oid}')
                project_organizations.add(oid)
                if oid not in self.orgs:
                    self.orgs[oid] = self.add(m.Organization(id=oid, name=row['name'], kind=kind))
                org = self.orgs[oid]
                require((org.name, org.kind) == (row['name'], kind), f'机构本体冲突 {oid}')
                if kind == 'groups':
                    require(org.name not in groups, f'团体名称不唯一 {key}')
                    groups[org.name] = oid
                self.add(m.ProjectOrganization(project_id=pid, organization=org, role=row.get("role") or row["kind"],
                                               context=fields(row, "aliases region region_id place_id"),
                                               description=row.get('description') or '', sources=self.project_evidence(key, row)))
        areas = []
        point_ids = set()
        for row in p['region_relations']:
            area = rows['regions'][row['region_id']]
            visible = row.get('map_visible', True)
            require(type(visible) is bool and type(row.get('is_distribution')) is bool,
                    f'请明确地图与流布语义 {key} {area["id"]}')
            require(visible or not row['is_distribution'], f'流布区域不能排除在地图外 {key}')
            if visible:
                areas.append(area)
                if area.get('reference_point'):
                    point_ids.add(area['id'])
            self.add(m.ProjectRegion(project_id=pid, region_id=area['id'], role=row['role'],
                                     map_visible=visible, sources=self.project_evidence(key, row),
                                     group_id=groups[row['related_group']] if row.get('related_group') else None,
                                     details=fields(row, 'as_of is_distribution')))
        for row in p['places']:
            point = self.point(row)
            if point:
                point_ids.add(row['id'])
            require(not row.get('organization_id') or row['organization_id'] in project_organizations, row['id'])
            require(not row.get('region_id') or row['region_id'] in rows['regions'], row['id'])
            self.add(m.Place(project_id=pid, sources=self.project_evidence(key, row), reference_point=point,
                             address=row.get('address') or '',
                             details=fields(row, 'site_name address_precision opening_status_as_of opening_hours reservation'),
                             **fields(row, 'id name kind visit_status region_id organization_id')))
        images = []
        require(p.get('cover_media_id') or not p.get('gallery_media_ids'), f'图集缺少明确封面 {key}')
        for mid in [p['cover_media_id'], *p['gallery_media_ids']]:
            if not mid:
                continue
            row = rows['media'][mid]
            require(row['project_id'] == key and mid not in self.used_images, f'图片归属错误 {mid}')
            self.used_images.add(mid)
            asset = self.asset(row, 'media', key)
            self.project_evidence(key, {'sources': [row['source']]})
            self.add(m.ProjectImage(project_id=pid, asset=asset, position=len(images), source_id=row['source'],
                                    **fields(row, 'id title description'),
                                    credits={k: row[k] for k in IMAGE_CREDITS if k in row}))
            images.append(settings.MEDIA_URL + asset.path)
        require(len(images) == len(set(images)), f'项目内存在重复图片 {key}')
        overview = self.decisions.get('overview', {}).get(key, '')
        require(not overview or overview in point_ids, f'概览点归属错误 {key}')
        require(p['introduction'].strip() and p['sections'] and levels, f'项目内容不全 {key}')
        for section in p['sections']:
            require(section['title'] and section['text'] and self.project_evidence(key, section), key)
        cities = cities_for(areas, self.rows[m.Region])
        self.add(m.Heritage(
            id=pid, public_id=key, name=p['display_name'], canonical_name=p['name'],
            aliases=p.get('aliases', []), category=rows['categories'][p['category_id']]['name'],
            level=highest_level(levels), description=p['introduction'], overview_key=overview,
            region='、'.join(x.name for x in cities) or '陕西省',
            introduction_sources=self.project_evidence(key, {'sources': p['introduction_sources']}),
            sections=[fields(section, 'title text sources') for section in p['sections']]))

    def stage(self):
        media = Path(settings.MEDIA_ROOT).resolve()
        require(not media.is_relative_to(self.root.parent), '媒体目录与导入源重叠')
        for checksum, src in self.files.items():
            store_asset(self.assets[checksum], src.read_bytes())

    @transaction.atomic
    def publish(self):
        release, _ = m.CatalogRelease.objects.select_for_update().get_or_create(pk=1)
        roots = (m.Heritage, m.News, m.Policy)
        for model in roots:
            previous = dict(model.objects.values_list('pk', 'public_id'))
            proposed = {obj.pk: obj.public_id for obj in self.rows[model]}
            # 同包只核对包内身份，允许线上独立新增。换包时禁止移除或改绑已有身份。
            if release.digest == self.digest:
                require(proposed.items() <= previous.items(), f'{model.__name__} 基线身份不一致')
            else:
                require(previous.items() <= proposed.items(), f'{model.__name__} 删除或标识冲突，须先人工合并')
        if release.digest == self.digest:
            if not release.edited:
                self.stage()
            return '包未变化，保留线上修订' if release.edited else '包未变化'
        require(not release.edited, '管理端已修改，请先导出并合并差异，禁止覆盖')
        require(release.digest or not any(x.objects.exists() for x in roots), '非空库且无已知基线')
        # 基线和独占锁已确认，文件先于引用落位。失败时未引用对象由访问闸门拦截。
        self.stage()
        # 仅替换包独占的从属关系，根实体和用户引用始终原位保留。
        for model in (m.Designation, m.ProjectPerson, m.Recognition, m.ProjectOrganization,
                      m.ProjectRegion, m.Place, m.ProjectImage, m.PolicyAttachment, m.News.projects.through):
            model.objects.all().delete()
        for model in (m.Source, m.Category, m.Region, m.Person, m.Organization, m.Asset, *roots,
                      m.Recognition, m.ProjectPerson, m.Designation, m.ProjectOrganization, m.ProjectRegion,
                      m.Place, m.ProjectImage, m.PolicyAttachment, m.News.projects.through):
            items = self.rows[model]
            if model in roots or model in (m.Source, m.Category, m.Region, m.Person, m.Organization, m.Asset):
                existing = model.objects.in_bulk(x.pk for x in items)
                changes, additions = [], []
                for obj in items:
                    if obj.pk in existing:
                        if model in roots:
                            obj.revision = existing[obj.pk].revision + 1
                        changes.append(obj)
                    else:
                        additions.append(obj)
                editable = [f.name for f in model._meta.fields
                            if not f.primary_key and f.name not in ('view_count', 'created_at', 'updated_at')]
                model.objects.bulk_update(changes, editable, batch_size=100)
                items = additions
            model.objects.bulk_create(items, batch_size=200)
        release.digest = self.digest
        release.save()
        invalidate_snapshot()
        return '已发布'


class Command(BaseCommand):
    help = '预检本地业务包。用 --apply 加预检摘要确认写入独立业务库'

    def add_arguments(self, parser):
        parser.add_argument('dataset', type=Path)
        parser.add_argument('--decisions', type=Path)
        parser.add_argument('--apply', metavar='SHA256')

    def handle(self, *args, **options):
        decisions = options['decisions']
        try:
            pack = Package(options['dataset'], read(decisions) if decisions else {})
        except (KeyError, TypeError, ValueError, OSError, BadZipFile) as exc:
            raise CommandError(f'业务包校验失败 {exc}') from exc
        self.stdout.write(' '.join(f'{k.__name__}={len(v)}' for k, v in pack.rows.items()))
        if options['apply']:
            require(options['apply'] == pack.digest, '输入与预演不一致')
            try:
                self.stdout.write(pack.publish())
            except (OSError, ValueError) as exc:
                raise CommandError(f'业务包发布失败 {exc}') from exc
        self.stdout.write(pack.digest)
