"""本机内容备份。与公开知识快照不同，此包保留后台修订和已撤回记录。"""
import hashlib
import json
import re
from pathlib import Path
from tempfile import TemporaryDirectory
from zipfile import BadZipFile, ZipFile

from django.conf import settings
from django.core import serializers
from django.core.exceptions import ValidationError
from django.core.management.base import BaseCommand, CommandError
from django.core.serializers.base import DeserializationError
from django.db import transaction

from heritage_api import models as m
from heritage_api.services.catalog import invalidate_snapshot


# 恢复时按依赖顺序写入。News.projects 由 Django 的多对多序列化处理。
MODELS = (
    m.CatalogRelease, m.Source, m.Category, m.Region, m.Person, m.Organization, m.Asset,
    m.Heritage, m.Policy, m.News, m.Recognition, m.ProjectPerson, m.Designation,
    m.ProjectOrganization, m.ProjectRegion, m.Place, m.ProjectImage, m.PolicyAttachment, m.HomepageFeature,
)
MEDIA_DIRS = {
    'heritage_images': {'.jpg', '.png'},
    'news_images': {'.jpg', '.png'},
    'policy_attachments': {'.xlsx', '.pdf', '.docx'},
}
FIELDS = {
    model._meta.label_lower: {
        field.name for field in (*model._meta.local_fields, *model._meta.local_many_to_many)
        if field.serialize and field.name != 'view_count'
    } for model in MODELS
}


def require(check, message):
    if not check:
        raise CommandError(message)


def checksum(stream):
    digest = hashlib.sha256()
    for chunk in iter(lambda: stream.read(1024 * 1024), b''):
        digest.update(chunk)
    return digest.hexdigest()


def validate_rows(rows):
    """在 Django 解析任何模型之前，拒绝非目录记录和不匹配的字段。"""
    require(isinstance(rows, list), '目录清单格式错误')
    records = {model._meta.label_lower: {} for model in MODELS}
    for row in rows:
        model = row['model']
        key = row['pk']
        require(model in FIELDS and isinstance(row['fields'], dict) and set(row['fields']) == FIELDS[model],
                f'非法内容或字段 {model}')
        require(key is not None and key not in records[model], f'无效或重复标识 {model} {key}')
        records[model][key] = row['fields']
    require(records[m.CatalogRelease._meta.label_lower].keys() == {1}, '缺少唯一目录发布基线')
    assets = {}
    for row in rows:
        if row['model'] != m.Asset._meta.label_lower:
            continue
        key, name = row['pk'], row['fields']['path']
        require(isinstance(name, str), '资源路径无效')
        folder, _, relative = name.partition('/')
        require(folder in MEDIA_DIRS and Path(name).suffix in MEDIA_DIRS[folder]
                and re.fullmatch(r'[a-z0-9_-]{1,96}/[0-9a-f]{64}\.[a-z]+', relative)
                and Path(name).stem == key, '资源键或路径无效')
        assets[name] = row['fields']['size']
    validate_relations(records)
    return assets


def validate_relations(records):
    """在预检时核对包内引用，包含 ORM 外键以外的资料和媒体归属。"""
    for model in MODELS:
        fields = [f for f in (*model._meta.local_fields, *model._meta.local_many_to_many) if f.is_relation]
        for row in records[model._meta.label_lower].values():
            for field in fields:
                value = row[field.name]
                if field.null and value is None:
                    continue
                keys = value if field.many_to_many else [value]
                require(isinstance(keys, list) and set(keys) <= records[field.related_model._meta.label_lower].keys(),
                        f'关联缺失 {model.__name__}.{field.name}')
            for item in (row, *row.get('sections', [])):
                require(isinstance(item, dict), '章节格式无效')
                refs = item.get('sources', item.get('introduction_sources', []))
                require(isinstance(refs, list) and set(refs) <= records[m.Source._meta.label_lower].keys(),
                        f'资料引用无效 {model.__name__}')

    # 文件名的摘要不能证明它属于当前发布的内容，须同时验证所属业务类型和主体。
    assets = records[m.Asset._meta.label_lower]
    linked = set()

    def check_asset(key, folder, owner):
        path = assets[key]['path']
        require(isinstance(path, str) and path.startswith(f"{folder}/{owner['public_id']}/"), '资源归属不符')
        linked.add(key)

    for image in records[m.ProjectImage._meta.label_lower].values():
        check_asset(image['asset'], 'heritage_images', records[m.Heritage._meta.label_lower][image['project']])
    for attachment in records[m.PolicyAttachment._meta.label_lower].values():
        check_asset(attachment['asset'], 'policy_attachments', records[m.Policy._meta.label_lower][attachment['policy']])
    for news in records[m.News._meta.label_lower].values():
        if news['cover_asset'] is not None:
            check_asset(news['cover_asset'], 'news_images', news)
    require(linked == assets.keys(), '存在未关联资源')


@transaction.atomic
def snapshot():
    # 与导入和后台写入共用同一行锁。媒体按哈希不可变，离开事务后再复制。
    require(m.CatalogRelease.objects.select_for_update().filter(pk=1).first(), '未找到内容发布基线')
    rows = []
    for model in MODELS:
        queryset = model.objects.order_by('pk')
        if model is m.Asset:
            # 保留已撤回内容的引用，排除被替换或解除关联的旧文件。
            linked = set(m.ProjectImage.objects.values_list('asset_id', flat=True))
            linked.update(m.PolicyAttachment.objects.values_list('asset_id', flat=True))
            linked.update(m.News.objects.exclude(cover_asset=None).values_list('cover_asset_id', flat=True))
            queryset = queryset.filter(pk__in=linked)
        if model is m.News:
            queryset = queryset.prefetch_related('projects')
        rows.extend(json.loads(serializers.serialize('json', queryset, fields=FIELDS[model._meta.label_lower])))
    return rows


def dump(path, media):
    require(not path.is_relative_to(media), '请将备份保存至非公开本机目录')
    rows = snapshot()
    assets = validate_rows(rows)
    require(not path.exists(), '目标备份已经存在')
    with TemporaryDirectory(dir=path.parent) as directory:
        tmp = Path(directory) / 'catalog.zip'
        with ZipFile(tmp, 'w') as bundle:
            bundle.writestr('catalog.json', json.dumps({'version': 1, 'rows': rows}, ensure_ascii=False))
            for name in assets:
                source = (media / name).resolve(strict=True)
                require(source == media / name, '资源路径越界')
                bundle.write(source, name)
        with ZipFile(tmp) as bundle:
            verify_media(bundle, assets)
        with tmp.open('rb') as stream:
            digest = checksum(stream)
        tmp.rename(path)
    return digest


def verify_media(bundle, assets):
    names = bundle.namelist()
    require(len(names) == len(assets) + 1 and set(names) == {'catalog.json', *assets}, '资源清单不匹配')
    for name, size in assets.items():
        require(bundle.getinfo(name).file_size == size, f'资源长度不符 {name}')
        with bundle.open(name) as stream:
            require(checksum(stream) == Path(name).stem, f'资源摘要不符 {name}')


def restore(bundle, rows, assets, media):
    require(not any(model.objects.exists() for model in MODELS), '仅可恢复到独立空目录库')
    for folder in MEDIA_DIRS:
        target = media / folder
        require(not target.is_symlink() and (not target.exists() or
                (target.is_dir() and not any(target.iterdir()))), f'目录媒体位置已占用 {folder}')

    order = {model._meta.label_lower: index for index, model in enumerate(MODELS)}
    rows.sort(key=lambda row: order[row['model']])
    media.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=media) as directory:
        stage = Path(directory)
        for folder in MEDIA_DIRS:
            (stage / folder).mkdir()
        for name in assets:
            dest = stage / name
            dest.parent.mkdir(exist_ok=True)
            dest.write_bytes(bundle.read(name))
            dest.chmod(0o644)

        # 先插入发布锁；任何并发导入、重复键或外键错误均回滚，不替换现有行。
        moved = []
        try:
            with transaction.atomic():
                for obj in serializers.deserialize('python', rows):
                    obj.save(force_insert=True)
                for folder in MEDIA_DIRS:
                    target = media / folder
                    exists = target.exists()
                    if exists:
                        target.rmdir()  # 仅允许空目录
                    moved.append((target, exists))
                    (stage / folder).rename(target)
                invalidate_snapshot()
        except Exception:
            # 若移动中途出错，仅收回本次发布的目录，保留原空目录与用户资源。
            for target, existed in reversed(moved):
                if not (stage / target.name).exists():
                    target.rename(stage / target.name)
                if existed:
                    target.mkdir(exist_ok=True)
            raise


class Command(BaseCommand):
    help = '本机目录 ZIP 备份与预检。restore 需 --apply 备份摘要才写入独立空库'

    def add_arguments(self, parser):
        parser.add_argument('action', choices=['dump', 'restore'])
        parser.add_argument('archive', type=Path)
        parser.add_argument('--apply', metavar='SHA256')

    def handle(self, *args, **options):
        path = Path(options['archive']).resolve()
        media = Path(settings.MEDIA_ROOT).resolve()
        require(path.suffix.lower() == '.zip', '请使用 .zip 后缀')
        try:
            if options['action'] == 'dump':
                require(not options['apply'], 'dump 不接受 --apply')
                return dump(path, media)
            with path.open('rb') as stream:
                digest = checksum(stream)
                if options['apply']:
                    require(options['apply'] == digest, '备份与确认摘要不同')
                with ZipFile(stream) as bundle:
                    package = json.loads(bundle.read('catalog.json'))
                    require(package['version'] == 1, '备份版本不支持')
                    rows = package['rows']
                    assets = validate_rows(rows)
                    verify_media(bundle, assets)
                    if options['apply']:
                        restore(bundle, rows, assets, media)
            self.stdout.write(('已恢复' if options['apply'] else '仅预检') +
                              f'，目录记录 {len(rows)}，媒体 {len(assets)}')
            return digest
        except (BadZipFile, DeserializationError, KeyError, TypeError, ValueError, ValidationError, OSError) as exc:
            raise CommandError(f'目录备份校验或写入失败 {exc}') from exc
