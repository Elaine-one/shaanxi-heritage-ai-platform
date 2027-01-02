"""目录资源只存相对键。内容摘要保证替换不会覆盖缓存中的旧文件。"""
from hashlib import sha256
from io import BytesIO
import os
from pathlib import Path
import re
from tempfile import NamedTemporaryFile
from xml.etree import ElementTree
from zipfile import ZipFile, BadZipFile
from zlib import error as DecompressionError

from django.conf import settings
from PIL import Image
from rest_framework import serializers

from ..models import Asset

ROOTS = {'heritage_images', 'news_images', 'policy_attachments'}
OFFICE_MAIN = {
    'xl/workbook.xml': ('xlsx', 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml'),
    'word/document.xml': ('docx', 'application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml'),
}


def office_type(data):
    # 只根据成员名称判断会把普通 ZIP 或启用宏的文档当作普通附件。
    try:
        with ZipFile(BytesIO(data)) as bundle:
            names = set(bundle.namelist())
            files = bundle.infolist()
            main = names.intersection(OFFICE_MAIN)
            manifest = '[Content_Types].xml'
            if (manifest not in names or len(main) != 1 or len(files) != len(names) or len(files) > 4096
                    or sum(f.file_size for f in files) > 128 * 1024 * 1024
                    or bundle.getinfo(manifest).file_size > 2 * 1024 * 1024
                    or any('vbaproject' in name.lower() for name in names) or bundle.testzip()):
                raise ValueError('附件结构无效')
            document = main.pop()
            ext, expected = OFFICE_MAIN[document]
            types = ElementTree.fromstring(bundle.read(manifest))
            declarations = [part.get('ContentType') for part in types
                            if part.get('PartName') == '/' + document]
            if (declarations != [expected] or not bundle.getinfo(document).file_size
                    or any('macroenabled' in part.get('ContentType', '').lower()
                           or 'vbaproject' in part.get('ContentType', '').lower() for part in types)):
                raise ValueError('附件类型无效')
            return ext
    except (BadZipFile, ElementTree.ParseError, DecompressionError, LookupError, RuntimeError, EOFError) as exc:
        raise ValueError('附件无法解析') from exc


def asset_from_bytes(data, folder, owner):
    if folder not in ROOTS or not re.fullmatch('[a-z0-9_-]{1,96}', owner):
        raise ValueError('目录资源归属无效')
    digest = sha256(data).hexdigest()
    width = height = None
    if folder == 'policy_attachments':
        if data.startswith(b'%PDF-') and b'%%EOF' in data[-1024:]:
            ext = 'pdf'
        else:
            ext = office_type(data)
    else:
        with Image.open(BytesIO(data)) as im:
            if im.format not in ('PNG', 'JPEG') or im.width * im.height > 40_000_000:
                raise ValueError('图片仅支持 JPEG 或 PNG，最多 4000 万像素')
            im.load()
            width, height = im.size
            ext = 'png' if im.format == 'PNG' else 'jpg'
    return Asset(sha256=digest, size=len(data), path=f'{folder}/{owner}/{digest}.{ext}',
                 width=width, height=height)


def store_asset(asset, data):
    root = Path(settings.MEDIA_ROOT).resolve()
    dst = root / asset.path
    if (dst.resolve() != dst or not dst.is_relative_to(root) or dst.is_symlink()
            or sha256(data).hexdigest() != asset.sha256):
        raise ValueError('资源路径或摘要异常')
    dst.parent.mkdir(parents=True, exist_ok=True)
    if dst.exists():
        if sha256(dst.read_bytes()).hexdigest() != asset.sha256:
            raise ValueError('现存资源与登记摘要不符')
        if os.name == 'posix' and not dst.stat().st_mode & 0o004:
            dst.chmod(0o644)
        return
    with NamedTemporaryFile(dir=dst.parent, delete=False) as tmp:
        tmp.write(data)
    stage = Path(tmp.name)
    try:
        stage.chmod(0o644)
        os.replace(stage, dst)
    finally:
        stage.unlink(missing_ok=True)


def receive_asset(upload, folder, owner):
    if not upload or upload.size > 8 * 1024 * 1024:
        raise serializers.ValidationError('请上传不超过 8 MiB 的文件')
    try:
        data = upload.read()
        asset = asset_from_bytes(data, folder, owner)
        existing = Asset.objects.filter(pk=asset.pk).first()
        if existing and existing.path != asset.path:
            raise serializers.ValidationError('此文件已有其他业务归属，请核对主体')
        store_asset(asset, data)
        if not existing:
            asset.save(force_insert=True)
        return existing or asset
    except (OSError, ValueError, SyntaxError, RuntimeError, Image.DecompressionBombError) as exc:
        raise serializers.ValidationError('资源无法保存，请检查文件内容与格式') from exc
