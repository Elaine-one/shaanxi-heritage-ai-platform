"""正式目录的身份、重复导入和冲突保护。"""
from collections import defaultdict
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

from django.core.management import get_commands
from django.core.management.base import CommandError
from django.test import TestCase

from heritage_api import models as m
from heritage_api.services.catalog import validate_listing_year
from heritage_api.management.commands.import_catalog import Package, indexed, numeric_id, unique_object


class CatalogImportTests(TestCase):
    def setUp(self):
        self.package = Package.__new__(Package)
        self.package.digest = 'a' * 64
        self.package.stage = Mock()
        key = 'project_a'
        self.pk = numeric_id(key)
        self.package.rows = defaultdict(list)
        self.package.rows[m.Heritage].append(m.Heritage(id=self.pk, public_id=key, name='初版'))
        m.CatalogRelease.objects.create(pk=1, digest=self.package.digest, edited=True)
        m.Heritage.objects.create(id=self.pk, public_id=key, name='已修订', revision=2)

    def test_reimport_keeps_edits_and_new_entries(self):
        m.Heritage.objects.create(name='后台新增')
        self.assertIn('保留线上修订', self.package.publish())
        self.assertEqual(m.Heritage.objects.count(), 2)
        self.assertEqual(m.Heritage.objects.get(pk=self.pk).name, '已修订')
        self.package.stage.assert_not_called()

    def test_reject_changed_package_and_corrupt_baseline_before_copy(self):
        self.package.digest = 'b' * 64
        with self.assertRaisesRegex(CommandError, '禁止覆盖'):
            self.package.publish()
        self.package.digest = 'a' * 64
        m.Heritage.objects.filter(pk=self.pk).update(public_id='project_b')
        with self.assertRaisesRegex(CommandError, '基线身份'):
            self.package.publish()
        self.package.stage.assert_not_called()

    def test_restricted_notice_is_not_generic_project_evidence(self):
        self.package.data = {'sources': {'notice': {}, 'public': {}}}
        self.package.source_projects = {'notice': ['item_a']}
        data = {'sources': ['notice', 'public']}
        self.assertEqual(self.package.project_evidence('item_a', data), data['sources'])
        with self.assertRaisesRegex(CommandError, '来源不适用'):
            self.package.project_evidence('item_b', data)

    def test_import_enforces_asset_ownership_digest_and_rechecks_before_copy(self):
        with TemporaryDirectory() as workspace:
            path = Path(workspace)
            self.package.root = path / 'package' / 'dataset'
            self.package.root.mkdir(parents=True)
            source = path / 'package' / 'attachments' / 'notice.pdf'
            source.parent.mkdir()
            content = b'%PDF-1.4\n%%EOF'
            source.write_bytes(content)
            self.package.assets = {}
            self.package.files = {}
            ref = dict(path='../attachments/notice.pdf', sha256=sha256(content).hexdigest())
            asset = self.package.asset(ref, 'attachments', 'policy_a')
            with self.assertRaisesRegex(CommandError, '归属不同'):
                self.package.asset(ref, 'attachments', 'policy_b')
            with self.settings(MEDIA_ROOT=path / 'media'):
                Package.stage(self.package)
                source.write_bytes(content + b'changed')
                with self.assertRaisesRegex(ValueError, '摘要异常'):
                    Package.stage(self.package)
                self.assertEqual((path / 'media' / asset.path).read_bytes(), content)

    def test_snapshot_is_preserved_when_publication_rolls_back(self):
        self.package.digest = 'b' * 64
        m.CatalogRelease.objects.update(edited=False)
        with TemporaryDirectory() as workspace:
            snapshot = Path(workspace) / 'snapshot.json'
            snapshot.write_bytes(b'original')
            with patch.dict('os.environ', AGENT_CATALOG_SNAPSHOT=str(snapshot)):
                with patch.object(m.CatalogRelease, 'save', side_effect=RuntimeError('写入失败')):
                    with self.assertRaisesRegex(RuntimeError, '写入失败'):
                        self.package.publish()
                self.assertEqual(snapshot.read_bytes(), b'original')
                self.assertEqual(m.Heritage.objects.get(pk=self.pk).name, '已修订')
                self.assertEqual(self.package.publish(), '已发布')
                self.assertFalse(snapshot.exists())

    def test_point_must_be_renderable_and_have_numeric_coordinates(self):
        self.package.data = {'sources': {'s': {}}}
        point = dict(coordinate_system='WGS84', longitude=108, latitude=34, source='s',
                     precision='区县', reference_object='地区')
        self.assertEqual(self.package.point(dict(id='a', reference_point=point)), point)
        self.assertIsNone(self.package.point(dict(id='b')))
        for field, value in (('reference_object', ''), ('longitude', True), ('latitude', 91)):
            with self.assertRaisesRegex(CommandError, '地图参考点无效'):
                self.package.point(dict(id='a', reference_point={**point, field: value}))
        del point['reference_object']
        with self.assertRaisesRegex(CommandError, '地图参考点无效'):
            self.package.point(dict(id='a', reference_point=point))

    def test_known_national_batch_cannot_be_reassigned_to_unknown_year(self):
        self.assertTrue(validate_listing_year('国家级', 2008, 2))
        self.assertFalse(validate_listing_year('国家级', 2009, 2))
        self.assertTrue(validate_listing_year('省级', 2009, 2))
        self.assertTrue(validate_listing_year('国家级', None, 2))

    def test_unique_source_keys(self):
        self.assertNotIn('import_heritage_data', get_commands())
        with self.assertRaises(CommandError):
            unique_object([('name', '甲'), ('name', '乙')])
        with self.assertRaises(CommandError):
            indexed([{'id': 'project_a'}, {'id': 'project_a'}])
