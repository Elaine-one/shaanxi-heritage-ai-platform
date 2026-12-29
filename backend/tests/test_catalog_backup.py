"""目录包只备份正式业务与本机媒体，恢复测试只在 Django 测试库和临时目录进行。"""
import hashlib
import json
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from zipfile import ZipFile

from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import TestCase

from heritage_api import models as m


class CatalogBackupTests(TestCase):
    def setUp(self):
        workspace = TemporaryDirectory()
        self.addCleanup(workspace.cleanup)
        self.root = Path(workspace.name)
        self.media = self.root / 'media'
        self.path = self.root / 'bundle.zip'
        self.settings_override = self.settings(MEDIA_ROOT=self.media)
        self.settings_override.enable()
        self.addCleanup(self.settings_override.disable)
        self.patch_env = patch.dict('os.environ', AGENT_CATALOG_SNAPSHOT='')
        self.patch_env.start()
        self.addCleanup(self.patch_env.stop)

        self.media.mkdir()
        (self.media / 'private.txt').write_text('private')
        self.files = {}
        asset = self.add_asset('policy_attachments/policy_8', 'xlsx', b'attachment bytes')
        self.key = asset.path
        m.CatalogRelease.objects.create(pk=1, digest='1' * 64, edited=True)
        policy = m.Policy.objects.create(public_id='policy_8', title='测试文件', content='正文', issuing_authority='甲',
                                         publish_date='2025-03-01', view_count=75)
        m.PolicyAttachment.objects.create(asset=asset, policy=policy, title='附件')
        project = m.Heritage.objects.create(pk=711, name='项目', public_id='stable-key', category='音乐',
                                             revision=4, is_active=False, sections=[{'title': '说明', 'text': '正文'}])
        image = self.add_asset('heritage_images/stable-key', 'jpg', b'project image')
        source = m.Source.objects.create(pk='source', title='图片来源', url='https://example.org/')
        m.ProjectImage.objects.create(pk='photo', project=project, asset=image, source=source, position=0)
        cover = self.add_asset('news_images/news-3', 'png', b'news image')
        news = m.News.objects.create(public_id='news-3', title='新闻', content='内容', publish_date='2025-03-02',
                                     view_count=42, cover_asset=cover)
        news.projects.add(project)
        user = get_user_model().objects.create(username='private-user')
        m.UserFavorite.objects.create(heritage=project, user=user)

    def add_asset(self, folder, extension, data):
        digest = hashlib.sha256(data).hexdigest()
        name = f'{folder}/{digest}.{extension}'
        (self.media / name).parent.mkdir(parents=True, exist_ok=True)
        (self.media / name).write_bytes(data)
        self.files[name] = data
        return m.Asset.objects.create(sha256=digest, path=name, size=len(data))

    def empty_catalog(self):
        for model in (m.News, m.Heritage, m.Source, m.Policy, m.Asset, m.CatalogRelease):
            model.objects.all().delete()

    def command(self, action, digest=None):
        return call_command('catalog_backup', action, str(self.path), apply=digest, stdout=StringIO())

    def test_ignore_replaced_files_without_losing_unpublished_media(self):
        orphan = self.add_asset('news_images/news-3', 'jpg', b'old cover')
        self.command('dump')
        with ZipFile(self.path) as bundle:
            self.assertNotIn(orphan.path, bundle.namelist())
            self.assertIn(m.ProjectImage.objects.get().asset.path, bundle.namelist())
        self.assertTrue((self.media / orphan.path).is_file())

    def test_restore_rejects_wrong_ownership_and_broken_references_before_writing(self):
        other = m.Heritage.objects.create(public_id='other', name='另一个项目', is_active=True)
        self.command('dump')
        with ZipFile(self.path) as bundle:
            original = bundle.read('catalog.json')
        for model, key, value, reason in (
            (m.ProjectImage, 'project', other.pk, '资源归属'),
            (m.PolicyAttachment, 'asset', m.ProjectImage.objects.get().asset_id, '资源归属'),
            (m.News, 'cover_asset', m.ProjectImage.objects.get().asset_id, '资源归属'),
            (m.News, 'projects', [9999], '关联缺失'),
            (m.Heritage, 'sections', [{'title': '标题', 'text': '正文', 'sources': ['unknown']}], '资料引用'),
        ):
            with self.subTest(model=model, field=key):
                data = json.loads(original)
                row = next(x for x in data['rows'] if x['model'] == model._meta.label_lower)
                row['fields'][key] = value
                with ZipFile(self.path, 'w') as bundle:
                    bundle.writestr('catalog.json', json.dumps(data))
                    for name, content in self.files.items():
                        bundle.writestr(name, content)
                with self.assertRaisesRegex(CommandError, reason):
                    self.command('restore')

    def test_restore_reordered_associations_keep_the_public_snapshot(self):
        project = m.Heritage.objects.get()
        project.is_active = True
        project.save()
        for key in ('z', 'a'):
            person = m.Person.objects.create(pk=key, name=key)
            project.participants.create(pk=key, person=person, relation_type='表演者')
            project.recognitions.create(pk=key, name=key, level='国家级' if key == 'a' else '省级')
            project.places.create(pk=key, name=key, kind='展馆', visit_status='未知')
        snapshot = self.root / 'snapshot.json'
        with patch.dict('os.environ', AGENT_CATALOG_SNAPSHOT=str(snapshot)):
            call_command('export_catalog', stdout=StringIO())
            original = json.loads(snapshot.read_bytes())
            digest = self.command('dump')
            self.empty_catalog()
            m.Person.objects.all().delete()
            with self.settings(MEDIA_ROOT=self.root / 'restore'):
                self.command('restore', digest)
                call_command('export_catalog', stdout=StringIO())
            self.assertEqual(json.loads(snapshot.read_bytes()), original)

    def test_round_trip(self):
        digest = self.command('dump')
        self.assertEqual(digest, self.command('restore'))
        with ZipFile(self.path) as bundle:
            self.assertEqual(set(bundle.namelist()), {'catalog.json', *self.files})
            fixture = bundle.read('catalog.json').decode()
            for forbidden in ('private-user', 'userfavorite', 'view_count', 'auth.user'):
                self.assertNotIn(forbidden, fixture)
        with self.assertRaisesRegex(CommandError, '独立空目录库'):
            self.command('restore', digest)
        with self.assertRaisesRegex(CommandError, '确认摘要'):
            self.command('restore', '0' * 64)
        self.assertEqual(m.News.objects.get().view_count, 42)
        self.empty_catalog()
        with self.assertRaisesRegex(CommandError, '已占用'):
            self.command('restore', digest)
        target = self.root / 'restore'
        (target / 'policy_attachments').mkdir(parents=True)
        (target / 'avatars').mkdir()
        (target / 'avatars/me.jpg').write_bytes(b'private')
        with self.settings(MEDIA_ROOT=target):
            self.command('restore')
            self.assertFalse(m.Heritage.objects.exists())
            self.command('restore', digest)
        item = m.Heritage.objects.get(public_id='stable-key')
        self.assertEqual(item.pk, 711)
        self.assertEqual(item.revision, 4)
        self.assertFalse(item.is_active)
        self.assertEqual(item.sections[0]['text'], '正文')
        self.assertEqual(m.News.objects.get().projects.get(), item)
        self.assertEqual((target / 'avatars/me.jpg').read_bytes(), b'private')
        self.assertEqual((target / item.images.get(position=0).asset.path).read_bytes(), b'project image')
        self.assertEqual((target / m.News.objects.get().cover_asset.path).read_bytes(), b'news image')
        self.assertEqual(m.News.objects.get().view_count, 0)
        self.assertEqual(m.Policy.objects.get().view_count, 0)
        self.assertTrue(m.CatalogRelease.objects.get().edited)
        self.assertFalse(m.UserFavorite.objects.exists())
        self.assertEqual((target / m.PolicyAttachment.objects.get().asset.path).read_bytes(), b'attachment bytes')

    def test_partial_media_failure_rolls_back(self):
        digest = self.command('dump')
        self.empty_catalog()
        target = self.root / 'restore'
        (target / 'heritage_images').mkdir(parents=True)
        rename = Path.rename

        def fail_second_folder(source, dest):
            if dest == target / 'news_images':
                raise OSError('模拟重命名失败')
            return rename(source, dest)

        snapshot = self.root / 'snapshot.json'
        snapshot.write_bytes(b'original')
        with (self.settings(MEDIA_ROOT=target), patch.object(Path, 'rename', fail_second_folder),
              patch.dict('os.environ', AGENT_CATALOG_SNAPSHOT=str(snapshot))):
            with self.assertRaisesRegex(CommandError, '模拟重命名失败'):
                self.command('restore', digest)
        self.assertEqual(snapshot.read_bytes(), b'original')
        self.assertFalse(m.CatalogRelease.objects.exists())
        self.assertFalse(m.Asset.objects.exists())
        self.assertEqual(list(target.iterdir()), [target / 'heritage_images'])
        self.assertFalse(any((target / 'heritage_images').iterdir()))

    def test_refuse_invalid_media_folder_or_type(self):
        asset = m.PolicyAttachment.objects.get().asset
        for folder in ('avatars/policy_8', 'heritage_images/policy_8', 'policy_attachments/..'):
            asset.path = f'{folder}/{asset.pk}.xlsx'
            asset.save()
            with self.assertRaisesRegex(CommandError, '资源键或路径无效'):
                self.command('dump')

    def test_refuse_incomplete_or_wrong_media(self):
        (self.media / self.key).write_bytes(b'wrong')
        with self.assertRaisesRegex(CommandError, '资源长度'):
            self.command('dump')
        self.assertFalse(self.path.exists())

    def test_refuse_unlisted_models(self):
        with ZipFile(self.path, 'w') as bundle:
            bundle.writestr('catalog.json', json.dumps({'version': 1, 'rows': [
                {'model': 'auth.user', 'pk': 1, 'fields': {}}
            ]}))
        with self.assertRaisesRegex(CommandError, '非法内容'):
            self.command('restore')
